#!/usr/bin/env python3
"""
ateles — MCP server for Ateles swarm routing and checkpoint management.

Provides ten tools that wrap multi-step Neotoma/GitHub query patterns into
single calls, so any connected agent gets reliable swarm interaction without
re-deriving the roster/policy/checkpoint dance — or the entity-read plus
log-grep dance — each session.

Tools:
  get_swarm_roster    — full roster (roles → agent names)
  route_task          — resolve owning agent + definition + execution policy
  list_checkpoints    — pending checkpoint_briefs awaiting operator
  resolve_checkpoint  — approve/reject a checkpoint with validation
                        (the ONLY mutating tool)
  get_gate_status     — an issue's gate_status, owner, blocking gates, history,
                        and pipeline state                        [read-only]
  list_pipeline_queue — who holds the issue-pipeline slot, who is queued, and
                        how long each has waited                  [read-only]
  get_dispatch_health — dispatcher liveness, recent activity, failures
                                                                  [read-only]
  get_task_timeline   — one task's history, merged and time-ordered from the
                        records the swarm writes, with sources and gaps
                                                                  [read-only]
  watch_swarm         — bounded long-poll: what changed since a cursor for the
                        given tasks and checkpoints               [read-only]

  get_session_workboard — one session digest’s derived task/plan view [read-only]

The observability tools never write gate state — see the SELF-CERTIFICATION
BOUNDARY note above their implementations. Their reads fail CLOSED: a failed
read reports "unknown" with a reason, never an empty all-clear.

Environment (see README.md for the full operator-provisioning table):
  NEOTOMA_BASE_URL          (default: https://neotoma.markmhendrickson.com)
  NEOTOMA_BEARER_TOKEN      (required)
  NEOTOMA_BEARER_TOKEN_PROD (promoted over the local token for a remote URL)
  GITHUB_TOKEN              (required for queue visibility; also accepts
                             APIS_GITHUB_TOKEN / GH_TOKEN)
  SWARM_ROSTER_KEY          (default: default)
  APIS_CHECKPOINT_REQUIRED_APPROVER_SUB
                            (default: ateles@ateles-swarm)
  APIS_CHECKPOINT_REQUIRED_APPROVER_JKT
                            (required RFC 7638 key thumbprint; no default)
  APIS_CHECKPOINT_PRODUCER_JKT
                            (required RFC 7638 Apis key thumbprint; no default)

Transport: stdio (launched by Claude Code as an MCP server subprocess).
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hmac
import hashlib
import inspect
import json
import logging
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.types import (
    CallToolResult,
    Resource,
    TextContent,
    Tool,
)

# This server is intentionally launched as a file (``python server.py``) by
# both the production wrapper and its blocking CI lane.  In that call shape
# Python places only this directory on ``sys.path``; repository packages such
# as ``lib.daemon_runtime`` are otherwise unavailable.  Approval signing now
# reuses the shared AAuth implementation, so make the repository root explicit
# before any checkpoint action can import it.
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from execution.mcp.ateles.workboard_planning import (  # noqa: E402
    planning_declaration,
    planning_record_findings,
    session_planning_tree,
)

from lib.daemon_runtime.action_type import (  # noqa: E402
    AGENT_ACTION_TYPE_PRIOR,
    resolve_gate_action_type,
)

from lib.daemon_runtime.gating import MAX_QUERY_OFFSET, _parse_policy  # noqa: E402

log = logging.getLogger("ateles")

# Keep release-acceptance work alive if the MCP caller times out or cancels.
# Once a checkpoint is approved, cancelling the transport must not cancel the
# consumer that owns its durable dispatch claim.
_release_acceptance_tasks: set[asyncio.Task[bool]] = set()


def _release_acceptance_done(task: asyncio.Task[bool]) -> None:
    _release_acceptance_tasks.discard(task)
    if task.cancelled():
        return
    try:
        task.result()
    except Exception:
        log.exception("checkpoint release acceptance failed after caller detached")

NEOTOMA_BASE_URL = os.environ.get(
    "NEOTOMA_BASE_URL", "https://neotoma.markmhendrickson.com"
)
NEOTOMA_BEARER_TOKEN = os.environ.get("NEOTOMA_BEARER_TOKEN", "")
ROSTER_KEY = os.environ.get("SWARM_ROSTER_KEY", "default")

DEFAULT_POLICY_ID = os.environ.get(
    "EXECUTION_POLICY_DEFAULT_ID", "ent_dfce6edecefe3eb7fc9e0337"
)

AGENT_POLICY_OVERRIDES: dict[str, str] = {
    "monedula": os.environ.get(
        "MONEDULA_POLICY_ID", "ent_c7f81385afbd993db3dd11ff"
    ),
}

CHECKPOINT_RESOLVER_ISSUER = os.environ.get(
    "APIS_CHECKPOINT_REQUIRED_APPROVER_ISS", "https://markmhendrickson.com"
).strip()
_CHECKPOINT_RESOLUTION_MAX_TTL_SECONDS = 300
_RESOLVER_SIGNATURE_HEADERS = frozenset(
    {
        "signature-key",
        "signature-input",
        "signature",
        "content-digest",
        "content-type",
    }
)

SERVER_INSTRUCTIONS = """\
You are connected to Ateles. Follow these operating rules:

1. **Dispatch, don't do inline.** When route_task identifies an owning agent, \
delegate to that agent rather than doing the work yourself.
2. **Monitor dispatched work.** After dispatching a task via route_task, track \
its status in Neotoma (retrieve the task entity periodically). Report completion, \
failure, or checkpoint escalation back to the operator — do not fire-and-forget.
3. **Consent gate.** Never send anything public, email anyone, or take an \
irreversible external action without operator approval.
4. **Checkpoint protocol.** Pending checkpoints (list_checkpoints) are the \
operator's decision queue. Present each with its blast radius, confidence vs \
threshold, and reason. Act on the operator's decision via resolve_checkpoint — \
do NOT execute the held task yourself.
5. **Neotoma first.** Durable memory lives in Neotoma. Store, don't leave in \
conversation.
"""


# ── Rule delivery into the instructions block (foundation phase E2, task 3) ──
#
# The five rules above are STATIC — they ship with the code and say how to use
# this server. They are not the swarm's governing rules, which live on the
# record as `agent_policy` rows and change without a deploy.
#
# CORRECTED 2026-09-25 (ateles#1243, ateles#1254): the design below shipped
# under PR #1184 on the belief that MCP `instructions` was the channel with
# the most room. Measured evidence says the opposite:
#
#   * MCP `instructions` is capped at roughly 2,048 characters ACROSS ALL
#     CONNECTED SERVERS COMBINED, and the client truncates it SILENTLY. A
#     local Claude Code log reads `Server instructions truncated from 4989 to
#     2048 chars`; see also anthropics/claude-code#43474. This is real but
#     undocumented — it was not "no cap," it was an unmeasured one.
#   * The rendered rule corpus on `main` measured 17,996 characters — about
#     9x the shared budget — so nearly all of it was silently dropped before
#     ever reaching a session. What arrived was whatever survived truncation,
#     not the rules.
#   * "A SessionStart hook is SKIPPED at launch (including --continue/
#     --resume)" was FALSE: a resumed session received both
#     `SessionStart:resume` and `SessionStart:compact` hook output. Hooks do
#     cap below their full size — a 16.3 KB hook output was replaced with a
#     file pointer plus a 2 KB preview (ateles#1254) — but the exact
#     threshold is unmeasured, and it is a per-hook budget, not "skipped."
#
# So this field is no longer where the rule corpus is delivered. It carries
# only the static operating rules above plus a short pointer: standing rules
# live in Neotoma as `agent_policy` entities (each with an `applies_when`
# trigger) and should be retrieved from Neotoma before acting in a situation
# they cover. Real delivery of the corpus is moving to a SessionStart-hook-
# injected `applies_when` index — separate work, tracked under ateles#1254 —
# sized to that channel's own (unmeasured but real) budget instead of this
# one's ~2,048-character shared ceiling.
#
# The live resolve and edge-based scoping predicate (`policy_binds_agent_by_edge`,
# decision 114, 2026-09-25) stay in place below: `AgentLoader.render_policy_prompt`
# is still the dispatch-side renderer (ateles#1118) and other callers still use
# it. This function now only measures its output against a small fixed budget
# rather than forwarding it verbatim.
SESSION_PRINCIPAL = os.environ.get("ATELES_SESSION_PRINCIPAL", "ateles@ateles-swarm")

# Pointer sentence replacing the rendered rule corpus. Standing rules are
# retrieved from Neotoma on demand rather than pushed through this channel.
RULE_INDEX_POINTER = (
    "\n\nStanding rules live in Neotoma as `agent_policy` entities, each with "
    "an `applies_when` trigger condition. Retrieve them from Neotoma before "
    "acting in a situation one covers."
)

# Total budget for the rendered `instructions` field, measured in characters.
# Target ~1,200 to leave headroom under the ~2,048-character cap MCP clients
# apply across ALL connected servers combined (ateles#1243) — this server is
# never the only one connected.
INSTRUCTIONS_BUDGET_CHARS = 1200


def render_server_instructions(principal: str = "") -> str:
    """Static operating rules, plus a pointer to the live rule record.

    Fail-SOFT by design: an unreachable `agent_policy` resolve must not strip
    the static rules a session needs to use this server at all. It must not
    pass SILENTLY either — a resolve that raises is logged here, and the
    pointer sentence itself is what tells the session where the real rules
    live, since the corpus is no longer rendered inline (ateles#1243).

    The resolve below is a reachability probe ONLY, kept as a monitoring
    signal: its result — success, no rows, or exception — never affects the
    string this function returns. Both the success path and the `except`
    path fall through to the same `SERVER_INSTRUCTIONS + RULE_INDEX_POINTER`
    (or the budget fallback). Nothing here checks that the resolved record is
    bound to this principal, or even that it returned any rows — only that
    the call did not raise, which is logged on failure and otherwise
    discarded. That is deliberate: the whole point of this fix is that the
    corpus does not fit the channel, so nothing here should re-introduce a
    path where its TEXT could reach the instructions field and grow past the
    budget again.
    """
    sub = principal or SESSION_PRINCIPAL
    try:
        if str(_REPO_ROOT) not in sys.path:
            sys.path.insert(0, str(_REPO_ROOT))
        from lib.daemon_runtime.agent_loader import AgentLoader

        # Reachability probe only — kept as a monitoring signal (logged on
        # failure below). Its return value is intentionally discarded and
        # never gates or feeds the served string; do not delete this as
        # "dead code" without also removing the log line it feeds.
        AgentLoader(sub.split("@")[0]).render_policy_prompt()
    except Exception as exc:  # noqa: BLE001 — never block the server on this
        log.error(
            "[ateles-mcp] could not resolve agent_policy for %r: %s — serving "
            "the static operating rules and pointer without confirming the "
            "live record is reachable.",
            sub,
            exc,
        )

    rendered = SERVER_INSTRUCTIONS + RULE_INDEX_POINTER
    if len(rendered) > INSTRUCTIONS_BUDGET_CHARS:
        # Must never happen with the fixed static text above, but a future
        # edit to SERVER_INSTRUCTIONS or the pointer could push this over —
        # fail loudly rather than let the MCP client silently truncate
        # mid-rule the way ateles#1243 documented.
        log.warning(
            "[ateles-mcp] rendered instructions (%d chars) exceed the "
            "%d-char budget — serving the static rules alone rather than "
            "risk client-side truncation.",
            len(rendered),
            INSTRUCTIONS_BUDGET_CHARS,
        )
        return SERVER_INSTRUCTIONS
    return rendered


# ── Neotoma HTTP helpers ─────────────────────────────────────────────────────

def _headers() -> dict[str, str]:
    # An explicit User-Agent: the hosted instance sits behind Cloudflare, which
    # refuses some library-default agents (error 1010).
    return {
        "Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}",
        "User-Agent": "ateles-mcp/1.0",
    }


# Last transport failure, so callers can tell "Neotoma said no rows" apart from
# "the request never succeeded". Both still surface as None/[] from the helpers
# — this records WHY, and tools echo it back to the agent.
#
# Motivating bug: _retrieve_entities posted to a 404 path, got None, returned
# [], and get_swarm_roster reported "swarm_roster not found" — a data-absence
# message for a transport failure. The URL fix alone would leave the next wrong
# endpoint, expired token, or outage just as silent.
#
# Held in a ContextVar, not a module global. get_task_timeline and watch_swarm
# run in worker threads (asyncio.to_thread copies the caller's context), so
# their requests set and clear this concurrently with every other tool. With a
# shared global, a watch poll's successful request could clear the error a
# failed get_swarm_roster read had just recorded, and that tool would report
# "not found" for what was an unreachable Neotoma — the failed-read-as-absence
# case this exists to prevent. A ContextVar gives each asyncio task and each
# worker thread its own value, so one call's success cannot erase another's
# failure, and within one call it behaves exactly as the global did.
_last_transport_error: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "ateles_last_transport_error", default=None
)


def _clear_transport_error() -> None:
    _last_transport_error.set(None)


def _record_transport_error(kind: str, method: str, path: str, detail: str) -> None:
    """kind is the agent-actionable class: no_token | not_found | request_failed."""
    _last_transport_error.set(f"{kind}: {method} {path} — {detail}")
    log.warning("neotoma %s %s failed (%s): %s", method, path, kind, detail)


def _describe_transport_error() -> str | None:
    return _last_transport_error.get()


def _request(
    method: str,
    path: str,
    *,
    params: dict | None = None,
    body: dict | None = None,
    encoded_body: bytes | None = None,
    extra_headers: dict[str, str] | None = None,
) -> dict | None:
    if not NEOTOMA_BEARER_TOKEN:
        _record_transport_error(
            "no_token", method, path,
            "NEOTOMA_BEARER_TOKEN is unset — escalate to the operator, retrying will not help",
        )
        return None
    try:
        headers = _headers()
        if extra_headers:
            headers.update(extra_headers)
        request_kwargs: dict[str, Any] = {
            "headers": headers,
            "params": params,
            "timeout": 15,
        }
        if encoded_body is not None:
            request_kwargs["content"] = encoded_body
        else:
            request_kwargs["json"] = body
        resp = httpx.request(
            method,
            f"{NEOTOMA_BASE_URL}{path}",
            **request_kwargs,
        )
        resp.raise_for_status()
        _clear_transport_error()
        return resp.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        kind = "not_found" if status == 404 else "request_failed"
        hint = (
            " — endpoint does not exist on this Neotoma instance (entity lists are POST /entities/query)"
            if status == 404
            else ""
        )
        _record_transport_error(kind, method, path, f"HTTP {status}{hint}")
        return None
    except Exception as exc:
        _record_transport_error("request_failed", method, path, f"{type(exc).__name__}: {exc}")
        return None


def _get(path: str, params: dict | None = None) -> dict | None:
    return _request("GET", path, params=params)


def _post(
    path: str,
    body: dict,
    *,
    extra_headers: dict[str, str] | None = None,
    encoded_body: bytes | None = None,
) -> dict | None:
    return _request(
        "POST",
        path,
        body=body,
        encoded_body=encoded_body,
        extra_headers=extra_headers,
    )


def _retrieve_page(
    entity_type: str,
    search: str | None = None,
    snapshot_filters: dict | None = None,
    limit: int = 100,
    include_snapshots: bool = True,
    cursor: str | None = None,
    offset: int = 0,
) -> dict | None:
    """One page, WITH the response's own `total` and `next_cursor` preserved.

    `_retrieve_entities` throws both away and hands back a bare list, which is
    how `list_checkpoints` came to report a 50-item page as a 372-deep queue
    (ateles#1037). A caller that needs to know how much it did NOT receive must
    use this; a caller that genuinely wants "up to N" can keep using the list
    form.

    Returns None — distinct from an empty page — when the read FAILED. Those
    must not be spelled the same way: a failed read reported as an empty queue
    tells the operator they have nothing to decide.
    """
    body: dict[str, Any] = {
        "entity_type": entity_type,
        "limit": limit,
        "include_snapshots": include_snapshots,
    }
    if search:
        body["search"] = search
    if snapshot_filters:
        body["snapshot_filters"] = snapshot_filters
    if cursor:
        body["cursor"] = cursor
    if offset > 0:
        body["offset"] = offset
    # POST /entities/query — NOT /retrieve, which 404s. The GET /entities list
    # endpoint does not exist either; see lib/daemon_runtime/agent_loader.py.
    return _post("/entities/query", body)


def _retrieve_entities(
    entity_type: str,
    search: str | None = None,
    snapshot_filters: dict | None = None,
    limit: int = 100,
    include_snapshots: bool = True,
) -> list[dict]:
    data = _retrieve_page(
        entity_type,
        search=search,
        snapshot_filters=snapshot_filters,
        limit=limit,
        include_snapshots=include_snapshots,
    )
    if data is None:
        return []
    return data.get("entities", [])


def _snapshot_of(entity: dict) -> dict:
    snap = (entity.get("snapshot") or {}).get("snapshot")
    if isinstance(snap, dict):
        snapshot = dict(snap)
    elif isinstance(entity.get("snapshot"), dict):
        snapshot = dict(entity["snapshot"])
    else:
        snapshot = dict(entity)

    # Neotoma may return tenant provenance on the entity envelope while the
    # checkpoint consumer works from the inner snapshot. Preserve it, but make
    # conflicting sources fail closed instead of choosing one.
    envelope_user_id = entity.get("user_id")
    snapshot_user_id = snapshot.get("user_id")
    if envelope_user_id and snapshot_user_id and envelope_user_id != snapshot_user_id:
        snapshot["user_id"] = None
    elif envelope_user_id and not snapshot_user_id:
        snapshot["user_id"] = envelope_user_id
    return snapshot


def _correction_body(
    entity_id: str,
    entity_type: str,
    field: str,
    value: Any,
    idem_key: str,
) -> dict[str, Any]:
    return {
        "entity_id": entity_id,
        "entity_type": entity_type,
        "field": field,
        "value": value,
        "idempotency_key": idem_key,
    }


def _canonical_body_bytes(body: dict[str, Any]) -> bytes:
    from lib.daemon_runtime.checkpoint_protocol import canonical_json_bytes

    return canonical_json_bytes(body)


def _resolver_headers(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    headers = {
        str(key).strip().lower(): str(header_value).strip()
        for key, header_value in value.items()
        if isinstance(key, str) and isinstance(header_value, str)
    }
    if set(headers) != _RESOLVER_SIGNATURE_HEADERS or any(
        not headers[name] for name in _RESOLVER_SIGNATURE_HEADERS
    ):
        return None
    return headers


def _correct(
    entity_id: str,
    entity_type: str,
    field: str,
    value: Any,
    idem_key: str,
    *,
    resolver_aauth_headers: dict[str, str] | None = None,
) -> bool:
    body = _correction_body(entity_id, entity_type, field, value, idem_key)
    encoded_body: bytes | None = None
    signed_headers: dict[str, str] | None = None
    if resolver_aauth_headers is not None:
        signed_headers = _resolver_headers(resolver_aauth_headers)
        if signed_headers is None:
            return False
        # Preserve the exact canonical bytes the caller signed. Neotoma's
        # RFC 9421 verifier authenticates the body again before /correct runs.
        encoded_body = _canonical_body_bytes(body)
    result = _post(
        "/correct",
        body,
        extra_headers=signed_headers,
        encoded_body=encoded_body,
    )
    return result is not None


# ── Session workboard ───────────────────────────────────────────────────────

WORKBOARD_RESOURCE_MIME = "text/html;profile=mcp-app"
_WORKBOARD_HTML_PATH = Path(__file__).with_name("workboard.html")
_WORKBOARD_HTML = _WORKBOARD_HTML_PATH.read_text()
WORKBOARD_RESOURCE_URI = (
    "ui://ateles/workboard-"
    + hashlib.sha256(_WORKBOARD_HTML.encode()).hexdigest()[:16]
    + ".html"
)
_WORKBOARD_UI_META = {
    "csp": {"connectDomains": [], "resourceDomains": [], "frameDomains": []},
    "prefersBorder": True,
}


def _workboard_resource() -> Resource:
    return Resource(
        uri=WORKBOARD_RESOURCE_URI,
        name="ateles_workboard",
        title="Ateles workboard",
        description="Read-only derived work and session history",
        mimeType=WORKBOARD_RESOURCE_MIME,
        **{"_meta": {"ui": _WORKBOARD_UI_META}},
    )


# This is an on-demand derived read, deliberately not another record.  A
# session_digest is summarized history, never canonical live truth.  The
# workboard labels ordinary task/plan fields as recorded state; only separate
# live lease and activity evidence can support an ``active`` label.  A cached
# or separately-written board would go stale in exactly the direction an
# operator needs it to be current.
_TERMINAL_TASK_STATES = {
    "done",
    "completed",
    "verified",
    "closed",
    "failed",
    "declined",
    "superseded",
    "cancelled",
    "canceled",
}
_WORKBOARD_ORDER = {
    "display-plan": 0,
    "active": 1,
    "queued": 2,
    "blocked": 3,
    "operator-needed": 4,
    "recorded": 5,
}


def _text(value: Any) -> str | None:
    """Return a non-blank string, never coercing a structured value to prose."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def _as_snapshot(entity: dict | None) -> dict:
    """Tolerate both `/entities/:id` and `/entities/query` response shapes."""
    if not isinstance(entity, dict):
        return {}
    snap = entity.get("snapshot")
    if isinstance(snap, dict):
        nested = snap.get("snapshot")
        return nested if isinstance(nested, dict) else snap
    return entity


def _entity_type(entity: dict | None) -> str | None:
    return _text(entity.get("entity_type")) if isinstance(entity, dict) else None


def _evidence_entity_ids(claim: dict) -> list[str]:
    """Resolve only explicit entity locators; prose is not a live-state source."""
    raw = claim.get("evidence_pointers")
    raw = raw if isinstance(raw, list) else []
    explicit_task = claim.get("task_entity_id")
    if isinstance(explicit_task, str):
        raw = [explicit_task, *raw]
    return list(
        dict.fromkeys(
            pointer
            for pointer in raw
            if isinstance(pointer, str) and re.fullmatch(r"ent_[A-Za-z0-9_]+", pointer)
        )
    )


def _find_session_digest(session_key: str) -> dict | None:
    """Find by stored session_key, not by the current harness or worktree."""
    page = _retrieve_page(
        "session_digest",
        snapshot_filters={"session_key": {"op": "eq", "value": session_key}},
        limit=2,
    )
    if page is None:
        raise ValueError(
            _describe_transport_error() or "session_digest query could not be read"
        )
    rows = page.get("entities") if isinstance(page, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("session_digest query returned malformed records")
    total = page.get("total")
    if (
        not isinstance(total, int)
        or isinstance(total, bool)
        or total != len(rows)
        or page.get("next_cursor")
    ):
        raise ValueError("session_digest query coverage is incomplete or ambiguous")
    matches = [
        row
        for row in rows
        if isinstance(row, dict)
        and _entity_type(row) == "session_digest"
        and _as_snapshot(row).get("session_key") == session_key
    ]
    if len(matches) > 1:
        raise ValueError(
            "session_key identifies multiple digests; select an unambiguous lineage"
        )
    if len(matches) != len(rows):
        raise ValueError("session_digest query returned a different native lineage")
    return matches[0] if matches else None


def _claim_workboard(claim: dict) -> dict:
    """Read optional workboard metadata without requiring a schema expansion."""
    board = claim.get("workboard")
    return board if isinstance(board, dict) else {}


def _parse_timestamp(value: Any) -> datetime | None:
    text = _text(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _workboard_relationships(
    entity_id: str, cache: dict
) -> tuple[list[dict] | None, str | None]:
    path = f"/entities/{entity_id}/relationships?expand_entities=true"
    if path not in cache:
        cache[path] = _get(path)
    data = cache[path]
    if not isinstance(data, dict) or not isinstance(data.get("relationships"), list):
        return None, f"Relationships for {entity_id} could not be read"
    rels = data["relationships"]
    if any(not isinstance(r, dict) for r in rels):
        return None, f"Relationships for {entity_id} are malformed"
    # The owning REST endpoint returns complete outgoing/incoming arrays,
    # not a paginated collection with a `total` (Neotoma actions.ts).
    outgoing, incoming = data.get("outgoing"), data.get("incoming")
    full_arrays = (
        isinstance(outgoing, list)
        and isinstance(incoming, list)
        and outgoing + incoming == rels
    )
    total = data.get("total")
    counted_page = (
        isinstance(total, int)
        and not isinstance(total, bool)
        and total == len(rels)
        and not data.get("next_cursor")
    )
    contradictory = (
        data.get("next_cursor") is not None
        or ("total" in data and (type(total) is not int or total != len(rels)))
        or ("complete" in data and data["complete"] is not True)
        or ("has_more" in data and data["has_more"] is not False)
        or (
            "offset" in data
            and (type(data["offset"]) is not int or data["offset"] != 0)
        )
        or (("outgoing" in data or "incoming" in data) and not full_arrays)
    )
    if contradictory or not (full_arrays or counted_page):
        return None, f"Relationship coverage for {entity_id} is incomplete or unknown"
    if any(
        type(r.get("is_live")) not in (bool, int) or r.get("is_live") not in (0, 1)
        for r in rels
    ):
        return None, f"Relationship liveness for {entity_id} is unknown"
    return [r for r in rels if r["is_live"] == 1], None


def _live_execution_evidence(
    board: dict,
    task_id: str | None = None,
    cache: dict | None = None,
    read_gaps: list[str] | None = None,
) -> dict:
    """Join a held canonical LEASE to its producer-linked recent runner session."""

    def unknown(message):
        if read_gaps is not None:
            read_gaps.append(message + "; current execution is unknown")
        return {}

    if not task_id:
        return {}
    cache = cache if cache is not None else {}
    rels, error = _workboard_relationships(task_id, cache)
    if error or rels is None:
        return unknown(error or "Task relationships could not be read")
    now = datetime.now(timezone.utc)
    held = []
    for rel in rels:
        if (
            rel.get("relationship_type") != "LEASE"
            or rel.get("target_entity_id") != task_id
        ):
            continue
        fields = rel.get("snapshot")
        if not isinstance(fields, dict):
            return unknown("Lease fields are malformed")
        claimed = _parse_timestamp(fields.get("claimed_at"))
        expires = _parse_timestamp(fields.get("expires_at"))
        if not (claimed and expires and claimed <= now and claimed < expires):
            return unknown("Lease dates are malformed or inconsistent")
        returned = fields.get("returned_at")
        if returned is not None:
            ended = _parse_timestamp(returned)
            if not ended or not claimed <= ended <= now:
                return unknown("Lease return date is malformed")
            continue
        if expires > now:
            held.append((rel, fields, claimed))
    if not held:
        return {}
    if len(held) != 1:
        return unknown("More than one held task lease was returned")
    rel, lease, claimed = held[0]
    holder, runner = _text(rel.get("source_entity_id")), _text(lease.get("runner_id"))
    if not holder or not re.fullmatch(r"ent_[A-Za-z0-9_]+", holder) or not runner:
        return unknown("The held lease lacks its holder or runner")
    # session_finalize.build_run_session_payload emits REFERS_TO and trigger_ref,
    # not a task_id field on agent_session. Discover from that canonical join.
    candidates = list(
        dict.fromkeys(
            r.get("source_entity_id")
            for r in rels
            if r.get("relationship_type") == "REFERS_TO"
            and r.get("target_entity_id") == task_id
        )
    )
    refs = board.get("live_execution_evidence")
    locator = refs.get("activity_ref") if isinstance(refs, dict) else None
    if locator is not None and (
        not isinstance(locator, str)
        or not re.fullmatch(r"ent_[A-Za-z0-9_]+", locator)
        or locator not in candidates
    ):
        # Digest locators are history, never a veto on current canonical facts.
        warning = "Historical activity locator cannot be used; current execution is derived independently"
        if read_gaps is not None and warning not in read_gaps:
            read_gaps.append(warning)
    if (
        any(
            not isinstance(ref, str) or not re.fullmatch(r"ent_[A-Za-z0-9_]+", ref)
            for ref in candidates
        )
        or len(candidates) > 50
    ):
        return unknown(
            "Activity relationship coverage is malformed or exceeds the read bound"
        )
    matched = []
    incomplete = False
    for reference in candidates:
        path = f"/entities/{reference}"
        if path not in cache:
            cache[path] = _get(path)
        record = cache[path]
        if not isinstance(record, dict):
            incomplete = True
            continue
        if _entity_type(record) != "agent_session":
            continue
        activity = record.get("snapshot")
        if not isinstance(activity, dict):
            incomplete = True
            continue
        if activity.get("native_session_id") != runner:
            continue
        # Require the lifecycle emitted by the active run producer as well as
        # the independently qualified lease, task binding and recent activity.
        if activity.get("status") != "active":
            return unknown("The held runner's activity lifecycle is not qualified")
        now = datetime.now(timezone.utc)
        observed = _parse_timestamp(activity.get("last_activity_at"))
        if (
            activity.get("trigger_ref") != task_id
            or activity.get("kind") not in {"autonomous", "subagent"}
            or not observed
            or not max(claimed, now - timedelta(minutes=5)) <= observed <= now
        ):
            incomplete = True
            continue
        matched.append(reference)
    if incomplete or len(matched) != 1:
        return unknown(
            "A unique recent activity record for the held runner could not be verified"
        )
    if _parse_timestamp(lease.get("expires_at")) <= datetime.now(timezone.utc):
        return unknown("The lease expired during the read")
    return {
        "lease_holder": holder,
        "runner": runner,
        "lease_ref": rel.get("relationship_key") or rel.get("id"),
        "activity_ref": matched[0],
    }


def _open_operator_checkpoint(
    snapshot: dict,
    board: dict,
    task_id: str | None = None,
    read_gaps: list[str] | None = None,
) -> bool:
    """Validate every returned brief; a malformed read cannot prove absence."""
    from lib.daemon_runtime.gating import (
        CHECKPOINT_APPROVED_STATES,
        CHECKPOINT_REJECTED_STATES,
        CHECKPOINT_APPROVED_NO_RELEASE,
        CHECKPOINT_REQUIRES_FRESH_APPROVAL,
    )

    closed = (
        CHECKPOINT_APPROVED_STATES
        | CHECKPOINT_REJECTED_STATES
        | {
            CHECKPOINT_APPROVED_NO_RELEASE,
            CHECKPOINT_REQUIRES_FRESH_APPROVAL,
        }
    )

    def unknown(message):
        if read_gaps is not None:
            read_gaps.append(message + "; operator attention is unknown")

    def inspect_record(record, *, filtered=False, reference=None):
        if not isinstance(record, dict) or _entity_type(record) != "checkpoint_brief":
            unknown("A checkpoint record could not be read as a checkpoint brief")
            return False
        identity = record.get("entity_id") or record.get("id")
        if identity is not None and (not isinstance(identity, str) or not re.fullmatch(r"ent_[A-Za-z0-9_]+", identity) or (reference is not None and identity != reference)):
            unknown("A checkpoint identity is inconsistent with the requested record")
            return False
        fields = record.get("snapshot")
        if not isinstance(fields, dict):
            unknown("A checkpoint snapshot is malformed")
            return False
        bindings = [fields[k] for k in ("task_entity_id", "task_id") if k in fields]
        status = fields.get("status")
        dispatched = fields.get("resolved_dispatched")
        resolved = fields.get("resolved_at")
        if (
            not bindings
            or any(value != task_id for value in bindings)
            or not isinstance(status, str)
            or status not in closed | {"awaiting_operator"}
            or (dispatched is not None and type(dispatched) is not bool)
            or (resolved is not None and _parse_timestamp(resolved) is None)
            or (filtered and status != "awaiting_operator")
            or (
                status == "awaiting_operator"
                and (dispatched is True or resolved is not None)
            )
        ):
            unknown("A checkpoint has inconsistent task, state or resolution fields")
            return False
        return status == "awaiting_operator"

    found = False
    for reference in dict.fromkeys(
        value
        for value in (
            snapshot.get("operator_checkpoint_ref"),
            snapshot.get("checkpoint_ref"),
            snapshot.get("gate_ref"),
            board.get("operator_checkpoint_ref"),
        )
        if value is not None and isinstance(value, str)
    ):
        if not re.fullmatch(r"ent_[A-Za-z0-9_]+", reference):
            unknown("A checkpoint locator is malformed")
            continue
        found = inspect_record(_get(f"/entities/{reference}"), reference=reference) or found
    for source, keys in (
        (snapshot, ("operator_checkpoint_ref", "checkpoint_ref", "gate_ref")),
        (board, ("operator_checkpoint_ref",)),
    ):
        if any(
            k in source and source[k] is not None and not isinstance(source[k], str)
            for k in keys
        ):
            unknown("A checkpoint locator is malformed")
    if not task_id:
        return found
    page = _retrieve_page(
        "checkpoint_brief",
        snapshot_filters={
            "task_entity_id": {"op": "eq", "value": task_id},
            "status": {"op": "eq", "value": "awaiting_operator"},
        },
        limit=50,
    )
    malformed, partial = (
        _filtered_read_problem(page, "this task's open checkpoints", 50)
        if page is not None
        else ("unavailable", None)
    )
    if malformed:
        unknown(f"Checkpoints for {task_id} could not be read completely")
        return found
    if partial:
        unknown(partial)
    for checkpoint in page["entities"]:
        found = inspect_record(checkpoint, filtered=True) or found
    return found


def _is_explicitly_claimable(snapshot: dict) -> bool:
    """A stored flag is not the canonical claim predicate.

    The current adapter has no qualified predicate read. Keep recorded state
    until one is supplied by the owning record implementation; do not invent
    lease/checkpoint absence from missing task fields.
    """
    return False


def _bucket_for(
    snapshot: dict,
    board: dict,
    status: str,
    live_execution: dict,
    task_id: str | None = None,
    read_gaps: list[str] | None = None,
) -> str:
    if _open_operator_checkpoint(snapshot, board, task_id, read_gaps):
        return "operator-needed"
    if status == "blocked":
        return "blocked"
    if live_execution:
        return "active"
    if _is_explicitly_claimable(snapshot):
        return "queued"
    return "recorded"


def _next_action(
    snapshot: dict, claim: dict, bucket: str, has_live_record: bool
) -> str:
    board = _claim_workboard(claim)
    candidates = (
        snapshot.get("next_action"),
        snapshot.get("next_steps"),
        snapshot.get("blocked_reason"),
    )
    if not has_live_record:
        candidates += (board.get("next_action"),)
    for candidate in candidates:
        value = _text(candidate)
        if value:
            return value
    if bucket == "operator-needed":
        return "Operator decision or review required"
    if bucket == "blocked":
        return "Resolve the recorded blocker"
    if bucket == "active":
        return "Continue the live lease"
    if bucket == "queued":
        return "Claim the explicitly claimable work"
    return "Recorded next action unavailable"


def _planning_ascent(entity_id: str, cache: dict) -> tuple[list[dict], list[str]]:
    """Follow current outgoing PART_OF only, disclosing gaps and ambiguity."""
    ascent: list[dict] = []
    seen = {entity_id}
    current = entity_id

    def read(path):
        if path not in cache:
            cache[path] = _get(path)
        return cache[path]

    # This is a request resource budget, not a number of planning levels.
    # Cached reads do not consume it, and exhaustion remains explicit unknown
    # coverage instead of inventing a root at the last record returned.
    cache.setdefault("_planning_reads_remaining", 512)
    while True:
        relationship_path = f"/entities/{current}/relationships?expand_entities=true"
        if relationship_path not in cache:
            if cache["_planning_reads_remaining"] <= 0:
                return ascent, ["Planning read budget exhausted; ascent coverage is unknown"]
            cache["_planning_reads_remaining"] -= 1
        rels, error = _workboard_relationships(current, cache)
        if error or rels is None:
            return ascent, [error or "Planning relationships are unknown"]
        parents = list(
            dict.fromkeys(
                r.get("target_entity_id")
                for r in rels
                if isinstance(r, dict)
                and r.get("source_entity_id") == current
                and str(r.get("relationship_type", "")).upper() == "PART_OF"
            )
        )
        if not parents:
            return ascent, (
                [] if ascent else [f"No planning parent is recorded for {current}"]
            )
        if len(parents) != 1:
            return ascent, [
                f"Multiple planning parents are recorded for {current}; no parent was selected"
            ]
        parent = parents[0]
        if (
            not isinstance(parent, str)
            or not re.fullmatch(r"ent_[A-Za-z0-9_]+", parent)
            or parent in seen
        ):
            return ascent, ["The planning ascent has an invalid or repeated parent"]
        record_path = f"/entities/{parent}"
        if record_path not in cache:
            if cache["_planning_reads_remaining"] <= 0:
                return ascent, ["Planning read budget exhausted; ascent coverage is unknown"]
            cache["_planning_reads_remaining"] -= 1
        record = read(record_path)
        if not isinstance(record, dict) or not _entity_type(record):
            return ascent, [f"Planning parent {parent} could not be read"]
        returned_id = record.get("entity_id", record.get("id"))
        if returned_id is not None and returned_id != parent:
            return ascent, [f"Planning parent {parent} returned a contradictory identity"]
        ascent.append(
            {
                "entity_id": parent,
                "entity_type": _entity_type(record),
                "title": _text(_as_snapshot(record).get("title")) or parent,
            }
        )
        seen.add(parent)
        current = parent


def _planning_registry(cache: dict) -> tuple[dict, bool, list[str]]:
    """Read declared levels only when the registry qualifies full coverage.

    The compact summary projects SchemaDefinition.planning. An older server,
    code fallback, filtered page or malformed declaration cannot establish the
    highest level by omission. This cache lasts only for this one board read.
    """
    key = "_planning_registry_result"
    if key in cache:
        return cache[key]

    def unknown(reason):
        result = ({}, False, [reason])
        cache[key] = result
        return result

    limit = 5000
    page = _get(f"/schemas?summary=true&limit={limit}&offset=0")
    if not isinstance(page, dict) or not isinstance(page.get("schemas"), list):
        return unknown("The registry planning declarations could not be read")
    rows = page["schemas"]
    coverage = page.get("registry_coverage")
    if not isinstance(coverage, dict):
        return unknown("This registry read does not qualify planning-declaration coverage")
    scope = coverage.get("scope")
    if (
        coverage.get("version") != "1"
        or coverage.get("state") != "complete"
        or coverage.get("source") != "registry"
        or coverage.get("reasons") != []
        or coverage.get("exhausted") is not True
        or type(coverage.get("total")) is not int
        or type(coverage.get("returned_count")) is not int
        or coverage["total"] != len(rows)
        or coverage["returned_count"] != len(rows)
        or not isinstance(scope, dict)
        or scope.get("owner") != "authenticated"
        or "keyword" not in scope or scope["keyword"] is not None
        or "entity_type" not in scope or scope["entity_type"] is not None
        or type(page.get("total")) is not int or page["total"] != len(rows)
        or type(page.get("limit")) is not int or page["limit"] != limit
        or type(page.get("offset")) is not int or page["offset"] != 0
        or len(rows) > limit
    ):
        return unknown("The registry's complete, authenticated planning-level set is unknown")
    for field, expected in (("next_cursor", None), ("next_offset", None), ("cursor", None),
                            ("next_page", None), ("has_more", False), ("complete", True),
                            ("exhausted", True)):
        if field in page and (page[field] != expected or type(page[field]) is not type(expected)):
            return unknown("Registry continuation metadata contradicts complete coverage")
    declarations = {}
    seen = set()
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("entity_type"), str) or not row["entity_type"].strip()
            or row["entity_type"] in seen
            or not isinstance(row.get("schema_version"), str) or not row["schema_version"].strip()
            or type(row.get("field_count")) is not int or row["field_count"] < 0
            or "planning_error" in row
        ):
            return unknown("The registry contains an invalid or ambiguous planning declaration")
        seen.add(row["entity_type"])
        if "planning" in row:
            mark = planning_declaration(row["planning"])
            if mark is None:
                return unknown("The registry contains an invalid planning-level mark")
            if row["entity_type"] == "task":
                return unknown("The execution-task type cannot supply a planning-record level")
            declarations[row["entity_type"]] = mark
    result = declarations, True, []
    cache[key] = result
    return result


def _claim_row(claim: Any, planning_cache: dict | None = None) -> dict | None:
    """Build one derived row without promoting digest history to live truth."""
    # Older digests store membership as bare task ids, while newer writers
    # attach historical metadata. Both are locators, never execution evidence.
    if isinstance(claim, str) and re.fullmatch(r"ent_[A-Za-z0-9_]+", claim):
        claim = {"task_entity_id": claim}
    if not isinstance(claim, dict):
        return None
    evidence = _evidence_entity_ids(claim)
    title = _text(claim.get("claim")) or (evidence[0] if evidence else None)
    if not title:
        return None
    board = _claim_workboard(claim)
    live_record: dict | None = None
    read_gaps: list[str] = []
    if "task_entity_id" in claim and (
        not isinstance(claim["task_entity_id"], str)
        or not re.fullmatch(r"ent_[A-Za-z0-9_]+", claim["task_entity_id"])
    ):
        read_gaps.append(
            "The explicit task locator is malformed; current task state is unknown"
        )
        evidence = []
    if "evidence_pointers" in claim and (
        not isinstance(claim["evidence_pointers"], list)
        or any(
            not isinstance(v, str) or not re.fullmatch(r"ent_[A-Za-z0-9_]+", v)
            for v in claim["evidence_pointers"]
        )
    ):
        read_gaps.append(
            "Some evidence locators are malformed; evidence coverage is partial"
        )
    if "workboard" in claim and not isinstance(claim["workboard"], dict):
        read_gaps.append(
            "The historical workboard metadata is malformed; evidence coverage is partial"
        )
    refs = board.get("live_execution_evidence")
    if refs is not None and not isinstance(refs, dict):
        read_gaps.append(
            "Historical activity metadata is malformed; its recorded evidence cannot be verified"
        )
    elif (
        isinstance(refs, dict)
        and "activity_ref" in refs
        and (
            not isinstance(refs["activity_ref"], str)
            or not re.fullmatch(r"ent_[A-Za-z0-9_]+", refs["activity_ref"])
        )
    ):
        read_gaps.append(
            "Historical activity locator cannot be used; current execution is derived independently"
        )
    task_id: str | None = None
    for entity_id in evidence:
        candidate = _get(f"/entities/{entity_id}")
        if (
            entity_id == claim.get("task_entity_id")
            and _entity_type(candidate) != "task"
        ):
            read_gaps.append(
                f"Explicit task {entity_id} could not be read as a task; its current state is unknown"
            )
            break
        if _entity_type(candidate) in {"task", "plan"}:
            live_record = candidate
            task_id = entity_id
            break
        if candidate is None:
            read_gaps.append(
                f"Referenced record {entity_id} could not be read; its current state is unknown"
            )
    record_kind = _entity_type(live_record)
    snapshot = _as_snapshot(live_record)
    if live_record is not None and not isinstance(live_record.get("snapshot"), dict):
        read_gaps.append(
            "The current record snapshot is malformed; current state is unknown"
        )
        live_record = None
        snapshot = {}
    live_status = _text(snapshot.get("status"))
    status = (
        live_status
        or _text(claim.get("recorded_status"))
        or _text(claim.get("status_claimed"))
        or "unknown"
    )
    # Historical completion, send, and handoff flags cannot discharge today's
    # obligations. Keep the row until an owning verifier supplies actual
    # completion/recovery evidence. UI filters change visibility only.
    cache = planning_cache if planning_cache is not None else {}
    live_execution = (
        _live_execution_evidence(board, task_id, cache, read_gaps)
        if record_kind == "task"
        and snapshot.get("admission_class") == "workflow_entering"
        and status.lower() not in _TERMINAL_TASK_STATES
        else {}
    )
    bucket = (
        _bucket_for(snapshot, board, status.lower(), live_execution, task_id, read_gaps)
        if live_record is not None
        else "recorded"
    )
    state = "Working now" if live_execution else f"Recorded state: {status}"
    ascent, planning_gaps = _planning_ascent(task_id, cache) if task_id else ([], [])
    read_gaps.extend(planning_gaps)
    return {
        "kind": record_kind or "task",
        "priority": bucket,
        "work": _text(snapshot.get("title")) or title,
        "state": state,
        "assigned_principal": _text(snapshot.get("assigned_to")) or "unknown",
        "lease_holder": live_execution.get("lease_holder") or "unknown",
        "runner": live_execution.get("runner") or "unknown",
        "declared_step_owner": _text(snapshot.get("step_owner")) or "unknown",
        "record_owner": _text(snapshot.get("owner")) or "unknown",
        "recorded_executor": _text(snapshot.get("executor")) or "unknown",
        "recorded_status": live_status,
        "record_last_observation_at": live_record.get("last_observation_at")
        if isinstance(live_record, dict)
        else None,
        "next_steps_chars": len(snapshot["next_steps"])
        if record_kind == "plan" and isinstance(snapshot.get("next_steps"), str)
        else None,
        "recorded_session_next_action": _text(claim.get("next_action")),
        "next_action": _next_action(snapshot, claim, bucket, live_record is not None),
        "evidence": evidence,
        "state_source": "live_lease_and_activity"
        if live_execution
        else (f"recorded_{record_kind}" if live_record else "session_digest_history"),
        "entity_id": task_id,
        "read_gaps": read_gaps,
        "planning_ascent": ascent,
        "planning_read_gaps": planning_gaps,
    }


def _format_workboard(rows: list[dict]) -> str:
    """One compact, copyable table for every MCP-connected harness."""
    table = [
        "| Priority | Work | State | Assigned principal | Lease holder | Runner | Declared step owner | Next action |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        cells = [
            str(row["priority"]),
            str(row["work"]),
            str(row["state"]),
            str(row.get("assigned_principal", "unknown")),
            str(row.get("lease_holder", "unknown")),
            str(row.get("runner", "unknown")),
            str(row.get("declared_step_owner", "unknown")),
            str(row["next_action"]),
        ]
        table.append(
            "| "
            + " | ".join(cell.replace("|", "\\|").replace("\n", " ") for cell in cells)
            + " |"
        )
    return "\n".join(table)


def _workboard_session_rows() -> tuple[list[dict], list[str], dict]:
    """A bounded native-session read, never an ownership or liveness authority."""
    page = _retrieve_page("agent_session", limit=50)
    if not isinstance(page, dict) or not isinstance(page.get("entities"), list):
        return (
            [],
            ["Session registry could not be read; session coverage is unknown"],
            {"complete": False},
        )
    if len(page["entities"]) > 50:
        return (
            [],
            ["Session registry exceeded its read bound; session coverage is unknown"],
            {"complete": False},
        )
    rows = []
    gaps = []
    identities: set[tuple[str, str]] = set()
    for record in page["entities"]:
        fields = _as_snapshot(record)
        harness = _text(fields.get("harness"))
        native = _text(fields.get("native_session_id"))
        if not harness or not native or _entity_type(record) != "agent_session":
            gaps.append(
                "A session row lacks its native identity; it was not assigned a routing identity"
            )
            continue
        identity = (harness, native)
        if identity in identities:
            gaps.append(
                "The bounded registry read contains a repeated native session identity; routing is ambiguous"
            )
        identities.add(identity)
        rows.append(
            {
                "kind": "session",
                "priority": "recorded",
                "entity_id": record.get("entity_id") or record.get("id"),
                "work": _text(fields.get("title")) or f"{harness}: {native}",
                "state": "Native state: " + (_text(fields.get("status")) or "unknown"),
                "native_harness": harness,
                "native_session_id": native,
                "native_kind": fields.get("kind"),
                "native_holder": fields.get("holder"),
                "native_task_id": fields.get("task_id"),
                "native_last_activity_at": fields.get("last_activity_at"),
                "native_is_archived": fields.get("is_archived"),
                "routing_role": fields.get("coordination_role"),
                "routing_observed_at": fields.get("routing_observed_at"),
                "assigned_principal": "unknown",
                "lease_holder": "unknown",
                "runner": "unknown",
                "declared_step_owner": "unknown",
                "record_owner": "unknown",
                "state_source": "recorded_agent_session",
                "next_action": "Read the owning task and current routing evidence before a handoff.",
                "read_gaps": [],
                "evidence": [record.get("entity_id") or record.get("id")],
            }
        )
    total = page.get("total")
    complete = (
        not gaps
        and isinstance(total, int)
        and not isinstance(total, bool)
        and total == len(page["entities"])
        and total <= 50
        and not page.get("next_cursor")
    )
    if not complete:
        gaps.append(
            "Session rows are a bounded page; full registry coverage is not established"
        )
    return rows, gaps, {"complete": complete, "returned": len(rows), "limit": 50}


def _get_session_workboard(
    session_key: str,
    display_plan_id: str,
    include_history: bool = False,
    include_sessions: bool = False,
) -> dict:
    """Derive an on-demand session summary with one explicitly selected plan.

    `session_key` is deliberately harness-agnostic: a Codex session can inspect
    a Claude or Cursor digest through the same MCP server.  The display plan is
    explicit and affects table order only; it creates no authority or session
    binding and no hidden default plan is inferred.
    """
    if (
        not isinstance(session_key, str)
        or not session_key.strip()
        or len(session_key) > 256
    ):
        return {
            "error": "session_key must be a nonempty string of at most 256 characters"
        }
    if not isinstance(display_plan_id, str) or not re.fullmatch(
        r"ent_[A-Za-z0-9_]+", display_plan_id
    ):
        return {"error": "display_plan_id must be an entity id"}
    try:
        digest_entity = _find_session_digest(session_key)
    except ValueError as exc:
        return {"error": str(exc), "session_key": session_key}
    if digest_entity is None:
        detail = _describe_transport_error()
        return {
            "error": detail or "session_digest not found",
            "session_key": session_key,
        }
    plan_entity = _get(f"/entities/{display_plan_id}")
    if plan_entity is None:
        detail = _describe_transport_error()
        return {
            "error": detail or "display plan not found",
            "session_key": session_key,
            "display_plan_id": display_plan_id,
        }
    if _entity_type(plan_entity) != "plan":
        return {
            "error": "display_plan_id does not identify a plan",
            "session_key": session_key,
            "display_plan_id": display_plan_id,
        }

    digest = _as_snapshot(digest_entity)
    plan = _as_snapshot(plan_entity)
    rows: list[dict] = [
        {
            "kind": "plan",
            "priority": "display-plan",
            "work": _text(plan.get("title")) or display_plan_id,
            "state": f"Recorded state: {_text(plan.get('status')) or 'unknown'}",
            "assigned_principal": _text(plan.get("assigned_to")) or "unknown",
            "lease_holder": "unknown",
            "runner": "unknown",
            "declared_step_owner": _text(plan.get("step_owner")) or "unknown",
            "record_owner": _text(plan.get("owner")) or "unknown",
            "next_action": _text(plan.get("next_steps"))
            or "Read the current plan next steps",
            "next_steps_chars": len(plan["next_steps"])
            if isinstance(plan.get("next_steps"), str)
            else None,
            "evidence": [display_plan_id],
            "state_source": "recorded_plan",
            "entity_id": display_plan_id,
            "read_gaps": [],
        }
    ]
    claims = digest.get("tasks_claimed")
    digest_gaps = (
        []
        if isinstance(claims, list)
        else [
            "The digest has no valid tasks_claimed list; managed-work coverage is unknown"
        ]
    )
    planning_cache: dict = {}
    if isinstance(claims, list):
        invalid_claims: dict[str, int] = {}
        for claim in claims:
            row = _claim_row(claim, planning_cache)
            if row is None:
                reason = (
                    "invalid entity locator"
                    if isinstance(claim, str)
                    else "missing claim text or entity locator"
                    if isinstance(claim, dict)
                    else "unsupported claim shape"
                )
                invalid_claims[reason] = invalid_claims.get(reason, 0) + 1
            else:
                rows.append(row)
        if invalid_claims:
            counts = "; ".join(f"{reason}: {count}" for reason, count in invalid_claims.items())
            digest_gaps.append(
                f"{sum(invalid_claims.values())} digest claims could not be rendered "
                f"({counts}); managed-work coverage is partial"
            )
    session_gaps: list[str] = []
    session_coverage: dict = {"requested": False}
    if include_sessions:
        sessions, session_gaps, session_coverage = _workboard_session_rows()
        rows.extend(sessions)
    rows.sort(
        key=lambda row: _WORKBOARD_ORDER.get(
            str(row["priority"]), len(_WORKBOARD_ORDER)
        )
    )
    declarations, registry_complete, registry_gaps = _planning_registry(planning_cache)
    result: dict[str, Any] = {
        "session_key": session_key,
        "harness": _text(digest.get("harness")),
        "digest_id": digest_entity.get("entity_id"),
        "display_plan_id": display_plan_id,
        "rows": rows,
        "planning": session_planning_tree(
            rows, declarations, complete=registry_complete, gaps=registry_gaps
        ),
        "planning_record_findings": planning_record_findings(
            rows, now=datetime.now(timezone.utc)
        ),
        "table": _format_workboard(rows),
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "read_gaps": [gap for row in rows for gap in row.get("read_gaps", [])]
        + session_gaps
        + digest_gaps,
        "session_coverage": session_coverage,
        "capability_gaps": [
            "Canonical claimability is not qualified by this adapter; pending and open are recorded states.",
            "Session membership and native activity do not prove a held task lease.",
        ],
        "refresh_rule": "Refresh after a material task, agent, or decision change and before substantial new intake. This is an on-demand derived read, not a canonical projection.",
    }
    if include_history:
        # History remains unfiltered; this is the regular full-session digest,
        # while `rows` is intentionally the routine live view.
        result["history"] = {
            "tasks_claimed": claims if isinstance(claims, list) else [],
            "artifacts": digest.get("artifacts")
            if isinstance(digest.get("artifacts"), list)
            else [],
        }
    # Text-only hosts receive the same coverage, lineage and requested history.
    result["table"] = _format_workboard_result(result)
    return result


def _format_workboard_result(result: dict) -> str:
    if result.get("error"):
        return json.dumps(result, indent=2, default=str)
    sections = [
        _format_workboard(result["rows"])
        if "rows" in result
        else str(result.get("table", ""))
    ]
    sections.append(
        "Display context (not authority): session "
        + str(result.get("session_key", "unknown"))
        + "; Primary plan "
        + str(result.get("display_plan_id", "unknown"))
    )
    for key, label in (
        ("read_gaps", "Read coverage"),
        ("capability_gaps", "Adapter limits"),
    ):
        if result.get(key):
            sections.append(
                label + ":\n" + "\n".join("- " + str(gap) for gap in result[key])
            )
    for row in result.get("rows", []):
        if row.get("planning_ascent"):
            sections.append(
                "Planning context for "
                + str(row.get("work"))
                + ": "
                + " > ".join(
                    str(parent.get("entity_type")) + ": " + str(parent.get("title"))
                    for parent in row["planning_ascent"]
                )
            )
    planning = result.get("planning")
    if isinstance(planning, dict):
        qualification = (
            "no planning levels are declared"
            if planning["registry_complete"] and not planning["level_coverage"]
            else
            f"{planning['qualified_tasks']}/{planning['unique_tasks']} task ascents reach every declared level"
            if planning["registry_complete"]
            else f"planning-level coverage is unknown for {planning['membership_entries']} session entries"
        )
        sections.append(
            "Planning coverage (this session only): "
            + qualification + "; "
            f"{len(planning['unplanned'])} membership entries are under Unplanned. "
            + planning["scope"]
        )
        if planning["registry_gaps"]:
            sections.append("Planning registry limits:\n" + "\n".join(planning["registry_gaps"]))
        for node in planning["nodes"]:
            if node["parent_id"] is None:
                sections.append(
                    "Session subtree: " + node["title"] + " — "
                    + json.dumps(node["counts"], sort_keys=True)
                    + "; these counts do not establish whole-plan completion."
                )
    findings = result.get("planning_record_findings")
    if isinstance(findings, dict):
        lines = []
        for item in findings.get("oversized_next_steps", []):
            lines.append(
                f"- plan {item['entity_id']} ({item['title']}): next_steps is "
                f"{item['chars']} characters (cap about {findings['next_steps_cap_chars']}); "
                "rewrite it as a current-state summary"
            )
        for item in findings.get("stale_in_progress", []):
            lines.append(
                f"- task {item['entity_id']} ({item['title']}): in_progress, "
                f"untouched for {item['days_idle']} days"
            )
        for item in findings.get("ownerless_in_progress", []):
            lines.append(
                f"- task {item['entity_id']} ({item['title']}): in_progress with no owner"
            )
        if lines:
            sections.append(
                "Planning-record warnings (read-only, advisory):\n"
                + "\n".join(lines)
                + "\n"
                + "\n".join("Not covered: " + str(x) for x in findings.get("limits", []))
            )
    if "history" in result:
        sections.append(
            "Requested cumulative session history (not current status):\n"
            + json.dumps(result["history"], indent=2, default=str)
        )
    return "\n\n".join(sections)


def _checkpoint_resolver_authority(
    checkpoint_id: str, checkpoint_record: dict
) -> tuple[str, str, str] | None:
    """Return the authenticated resolver subject, key pin, and tenant."""
    from lib.daemon_runtime.gating import (
        read_authenticated_checkpoint_authorization,
        read_verified_entity_owner,
    )

    authority = read_authenticated_checkpoint_authorization(
        checkpoint_id, checkpoint_record
    )
    if not isinstance(authority, dict):
        return None
    required_sub = str(authority.get("required_approver_sub") or "").strip()
    required_jkt = str(authority.get("required_approver_jkt") or "").strip()
    tenant_id = authority.get("user_id")
    if (
        not required_sub
        or "@" not in required_sub
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", required_jkt)
        or not isinstance(tenant_id, str)
        or read_verified_entity_owner(
            checkpoint_id, checkpoint_record, expected_user_id=tenant_id
        ) is None
    ):
        return None
    return required_sub, required_jkt, tenant_id


def _authenticate_checkpoint_resolver(
    resolver_aauth_headers: object,
    *,
    body: bytes,
    required_principal_sub: str,
    required_principal_jkt: str,
) -> dict | None:
    """Verify the caller's body-bound RFC 9421 request before forwarding it.

    The authority pins both subject and RFC 7638 thumbprint. A self-generated
    key that merely claims the required subject is therefore rejected. The
    same headers are forwarded to Neotoma, which independently verifies them
    and persists the authenticated identity on the immutable observation.
    """
    headers = _resolver_headers(resolver_aauth_headers)
    required_sub = str(required_principal_sub or "").strip()
    required_jkt = str(required_principal_jkt or "").strip()
    if (
        headers is None
        or not body
        or not required_sub
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", required_jkt)
        or not CHECKPOINT_RESOLVER_ISSUER
    ):
        return None
    try:
        import jwt

        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        from lib.daemon_runtime.aauth_httpsig import content_digest, jwk_thumbprint

        key_match = re.fullmatch(r'aasig=jwt;jwt="([^"\s]+)"', headers["signature-key"])
        input_match = re.fullmatch(
            r'aasig=\("@method" "@authority" "@path" "content-type" '
            r'"content-digest" "signature-key"\);created=(\d+)',
            headers["signature-input"],
        )
        signature_match = re.fullmatch(
            r"aasig=:([A-Za-z0-9+/]+={0,2}):", headers["signature"]
        )
        if not key_match or not input_match or not signature_match:
            return None
        token = key_match.group(1)
        created = int(input_match.group(1))
        now = int(time.time())
        if created > now + 30 or now - created > _CHECKPOINT_RESOLUTION_MAX_TTL_SECONDS:
            return None
        expected_digest = content_digest(body)
        if headers["content-type"] != "application/json" or not hmac.compare_digest(
            headers["content-digest"], expected_digest
        ):
            return None

        header = jwt.get_unverified_header(token)
        unverified = jwt.decode(token, options={"verify_signature": False})
        cnf = unverified.get("cnf")
        public_jwk = cnf.get("jwk") if isinstance(cnf, dict) else None
        if header.get("typ") != "aa-agent+jwt" or not isinstance(public_jwk, dict):
            return None
        key = jwt.PyJWK.from_dict(public_jwk).key
        claims = jwt.decode(
            token,
            key,
            algorithms=["ES256"],
            issuer=CHECKPOINT_RESOLVER_ISSUER,
            options={
                "require": [
                    "sub",
                    "iss",
                    "iat",
                    "exp",
                    "jkt",
                    "cnf",
                ]
            },
        )
        issued_at = int(claims["iat"])
        expires_at = int(claims["exp"])
        if (
            issued_at > now + 30
            or expires_at - issued_at > _CHECKPOINT_RESOLUTION_MAX_TTL_SECONDS
            or issued_at != created
        ):
            return None
        actual_jkt = jwk_thumbprint(public_jwk)
        if claims.get("jkt") != actual_jkt or actual_jkt != required_jkt:
            return None
        if str(claims.get("sub") or "").strip() != required_sub:
            return None

        target = urlsplit(f"{NEOTOMA_BASE_URL.rstrip('/')}/correct")
        signature_params = headers["signature-input"].split("=", 1)[1]
        signature_base = "\n".join(
            (
                '"@method": POST',
                f'"@authority": {target.netloc}',
                f'"@path": {target.path or "/"}',
                f'"content-type": {headers["content-type"]}',
                f'"content-digest": {headers["content-digest"]}',
                f'"signature-key": {headers["signature-key"]}',
                f'"@signature-params": {signature_params}',
            )
        ).encode("utf-8")
        raw_signature = base64.b64decode(signature_match.group(1), validate=True)
        if len(raw_signature) != 64:
            return None
        r = int.from_bytes(raw_signature[:32], "big")
        s = int.from_bytes(raw_signature[32:], "big")
        key.verify(
            encode_dss_signature(r, s),
            signature_base,
            ec.ECDSA(hashes.SHA256()),
        )
        return claims
    except Exception as exc:  # noqa: BLE001 — invalid auth always denies
        log.warning(
            "checkpoint resolver authentication failed for required principal %s: %s",
            required_sub,
            type(exc).__name__,
        )
        return None


# Tie-break order for equal-length keyword matches, most specific first.
#
# Only consulted when two roles match a description with keywords of identical
# length; unequal lengths are always decided by length alone. Without this,
# equal-length ties fall to whichever role appears first in role_keywords —
# reintroducing the declaration-order dependence the length rule exists to
# remove (e.g. "payment" and "bug fix" are both 7 characters).
#
# Rationale for the order: money and irreversible external actions outrank
# generic implementation work, so an ambiguous description escalates toward the
# more consequential handler rather than silently landing on code.
ROLE_TIE_BREAK: tuple[str, ...] = (
    "payments",
    "tax",
    "release_manager",
    # `legal` outranks `compliance`: both can match a risk-flavoured
    # description, and misrouting a legal judgment to conformance review is the
    # more costly direction — compliance answers "does this meet the standard",
    # which is the wrong question when someone asks whether they may act at all.
    "legal",
    "compliance",
    "pr_steward",
    "issue_triage",
    # `architect` above `qa`/`code`: an interface or schema change wants the
    # arch judgment before implementation or coverage review, matching the gate
    # order the swarm already enforces (arch signs off before impl).
    "architect",
    "qa",
    "code",
)


def _role_priority(role: str) -> int:
    """Higher is more specific. Unlisted roles share the lowest priority."""
    try:
        return len(ROLE_TIE_BREAK) - ROLE_TIE_BREAK.index(role)
    except ValueError:
        return 0


# ── Tool implementations ─────────────────────────────────────────────────────

def _get_swarm_roster() -> dict:
    entities = _retrieve_entities(
        "swarm_roster",
        snapshot_filters={"roster_key": {"op": "eq", "value": ROSTER_KEY}},
        limit=1,
    )
    if not entities:
        # Distinguish "Neotoma has no such roster" from "the request failed" —
        # reporting the former for the latter is what hid the /retrieve 404.
        transport_error = _describe_transport_error()
        if transport_error:
            return {
                "error": f"could not reach Neotoma: {transport_error}",
                "roster_key": ROSTER_KEY,
                "transport_error": transport_error,
            }
        return {"error": "swarm_roster not found", "roster_key": ROSTER_KEY}

    snap = _snapshot_of(entities[0])
    roles_raw = snap.get("roles", "{}")
    if isinstance(roles_raw, str):
        try:
            roles = json.loads(roles_raw)
        except (json.JSONDecodeError, TypeError):
            roles = {}
    else:
        roles = roles_raw

    return {
        "entity_id": entities[0].get("entity_id", entities[0].get("id", "")),
        "roster_key": ROSTER_KEY,
        "swarm_domain": snap.get("swarm_domain", ""),
        "roles": roles,
    }


# Action types no agent may execute, whatever the policy sets say. Kept in
# sync with `lib.daemon_runtime.gating.NEVER_AUTO_EXECUTE_ACTION_TYPES`, which
# is the canonical definition and the enforcing one; duplicated here rather
# than imported so this MCP server keeps its zero-dependency-on-daemon-runtime
# posture. `test_route_task_blast_radius.py` asserts the two stay identical,
# so adding a member in one place and not the other fails CI (ateles#715).
NEVER_AUTO_EXECUTE_ACTION_TYPES = frozenset({"operator_only"})


def _route_task(task_description: str, action_type: str | None = None) -> dict:
    roster = _get_swarm_roster()
    if "error" in roster:
        return roster

    roles: dict[str, str] = roster.get("roles", {})

    best_role: str | None = None
    best_agent: str | None = None

    desc_lower = task_description.lower()
    # Declaration order is cosmetic — the longest matching keyword wins (see
    # the selection loop below), so specificity is decided by keyword length,
    # not by position in this table. Grouping here is for readability only.
    role_keywords: dict[str, list[str]] = {
        "pr_steward": ["review pr", "merge pr", "pull request review"],
        # `architect` (waxwing) had no entry at all, so every architecture
        # review fell through to the dispatcher — the most-trafficked review
        # path in the swarm silently unrouted. Keywords favour the review/design
        # framing over the bare word "architecture", which appears incidentally
        # in many descriptions that are not requests for an arch judgment.
        "architect": [
            "architectural",
            "architecture review",
            "arch review",
            "design review",
            "contract-first",
            "schema design",
            "interface change",
        ],
        "issue_triage": ["issue", "bug report", "github issue", "triage issue"],
        "email_triage": ["email", "inbox", "triage email", "mail"],
        "financial_analysis": ["financial analysis", "revenue", "forecast"],
        "customer_intelligence": ["customer", "lead", "prospect"],
        "strategy_adversary": ["strategy", "adversarial", "red team"],
        "release_manager": ["release", "deploy", "version"],
        "recurring_tasks": ["recurring", "scheduled task", "cron"],
        "neotoma_repo": ["neotoma", "neotoma repo"],
        # `legal` (buteo) and `compliance` (robin) are distinct roster roles and
        # were previously indistinguishable: compliance claimed "contract", so
        # "is this contract change legally risky" routed confidently to
        # compliance. A confident wrong match is worse than no match — a
        # fallback at least signals uncertainty via `matched_via`, while this
        # looked identical to a correct route. Legal owns the judgment calls
        # (is this risky, may we say this); compliance owns conformance to a
        # stated standard.
        "legal": ["legal", "legally", "liability", "licence", "license", "terms of service"],
        "compliance": ["compliance", "regulatory", "gdpr", "conformance"],
        # "contract" is deliberately claimed by neither: it is ambiguous across a
        # legal agreement, an API contract, and a contractor engagement. Left
        # unmatched it reaches the dispatcher, which is the honest answer.
        "screenshots": ["screenshot", "capture screen"],
        "designer": ["design", "mockup", "wireframe", "ui ", "ux "],
        "content": ["blog", "write post", "content", "article"],
        "briefings": ["meeting", "briefing", "agenda", "calendar"],
        "payments": ["payment", "invoice", "pay ", "transfer", "wage"],
        "health": ["workout", "exercise", "gym", "fitness", "health"],
        "tax": ["tax", "fiscal", "iva", "vat", "hacienda"],
        "mirror": ["mirror", "sync repo", "apus"],
        "gtm": ["go to market", "gtm", "launch"],
        "pm": ["product", "roadmap", "feature plan"],
        "crm": ["contact", "crm", "relationship"],
        "qa": ["test", "qa ", "quality"],
        "code": [
            "code", "implement", "build", "refactor",
            # Natural bug-fix phrasings. A rigid "fix bug" misses the far more
            # common "fix a bug" / "fix the bug", which then fell through to
            # the dispatcher fallback.
            "fix bug", "fix a bug", "fix the bug", "bugfix", "bug fix",
        ],
        "dispatcher": ["dispatch", "assign", "route"],
    }

    # Selection is (keyword length, role priority) — never dict order.
    #
    # Longest keyword wins: "refactor the payment module" must reach code via
    # "refactor" (8) rather than payments via "payment" (7).
    #
    # Ties are the subtle half. Length alone leaves equal-length matches to be
    # settled by whichever role is declared first, which is the same
    # order-dependence in a different disguise — e.g. "process payment for a
    # bug fix" matches payments' "payment" (7) and code's "bug fix" (7), and
    # silently resolved to payments purely by position. ROLE_TIE_BREAK states
    # the intent explicitly: when two roles match equally well, the more
    # consequential/specific handler wins. Roles absent from the list share the
    # lowest priority and then fall back to alphabetical order, so the result is
    # always deterministic and never depends on table position.
    best_key: tuple[int, int, str] | None = None
    matched_keyword: str | None = None
    for role, keywords in role_keywords.items():
        if role not in roles:
            continue
        for kw in keywords:
            if kw not in desc_lower:
                continue
            # Higher tuple sorts better: longer keyword, then higher priority,
            # then a stable alphabetical tiebreak (negated via reverse compare).
            priority = _role_priority(role)
            key = (len(kw), priority, role)
            if best_key is None or key > best_key:
                best_key = key
                matched_keyword = kw
                best_role = role
                best_agent = roles[role]

    # Fallback: nothing in the table matched this description at all.
    matched_via = "keyword" if matched_keyword else "fallback"
    if not best_agent:
        best_role = "dispatcher"
        best_agent = roles.get("dispatcher")

    agent_def = None
    if best_agent:
        agents = _retrieve_entities("agent_definition", search=best_agent, limit=1)
        if agents:
            snap = _snapshot_of(agents[0])
            agent_def = {
                "entity_id": agents[0].get("entity_id", agents[0].get("id", "")),
                "name": snap.get("name", ""),
                "description": snap.get("description", ""),
                "prompt_markdown": snap.get("prompt_markdown", ""),
                "context_entity_types": snap.get("context_entity_types", []),
                "operational_entity_types": snap.get("operational_entity_types", []),
                "tool_allowlist": snap.get("tool_allowlist", []),
                "tier": snap.get("tier", ""),
                "aauth_sub": snap.get("aauth_sub", ""),
            }

    policy_id = AGENT_POLICY_OVERRIDES.get(
        (best_agent or "").lower(), DEFAULT_POLICY_ID
    )
    policy_data = _get(f"/entities/{policy_id}")
    policy = None
    effective_policy = None
    if policy_data:
        effective_policy = _parse_policy(policy_id, policy_data)
        psnap = _snapshot_of(policy_data)
        policy = {
            "entity_id": policy_id,
            "title": psnap.get("title", ""),
            "confidence_threshold": psnap.get("confidence_threshold"),
            "blast_radius_default": psnap.get("blast_radius_default"),
            "high_blast_action_types": psnap.get("high_blast_action_types"),
            # Needed by _action_blast_radius: an action type must be checked
            # against BOTH sets, since "in neither" is now a distinct (and
            # never-auto-executable) verdict rather than a silent "low".
            "low_blast_action_types": psnap.get("low_blast_action_types"),
        }

    result: dict[str, Any] = {
        "matched_role": best_role,
        "matched_agent": best_agent,
        # Why this role won: the keyword that matched (longest match wins), or
        # "fallback" when nothing matched. Makes a misroute a one-field
        # diagnosis instead of a source dive through role_keywords.
        "matched_keyword": matched_keyword,
        "matched_via": matched_via,
        "swarm_domain": roster.get("swarm_domain", ""),
    }
    if agent_def:
        result["agent_definition"] = agent_def
    if policy:
        result["execution_policy"] = policy
    # Same resolution the dispatcher's gate applies (ateles#682): a declared
    # action_type is taken as given unless the policy calls it LOW and the
    # description names an outward action, in which case the text escalates it
    # (a high, never or unrecognized declaration is never changed); otherwise the
    # matched agent's prior, which the task description can only ESCALATE, and
    # only where that is strictly stricter under THIS policy. Before this, a
    # caller who omitted `action_type` got no blast classification at all.
    # `action_type_source` says which of declared / declared_escalated / content /
    # agent_prior the verdict rests on. With no policy to compare under there is
    # no escalation, only the prior.
    #
    # Limit: the preview reads the description only. The dispatcher reads the
    # task's title, body and description fields, so a phrase in a field this
    # call cannot see can make the gate stricter than the preview says.
    # Parse the original record through the enforcing path, including omitted
    # and empty action-set fallbacks and blast-default normalization. The
    # returned policy remains the raw advisory metadata for API compatibility.
    verdict = (
        (lambda at: effective_policy.blast_radius_for(at).value)
        if effective_policy is not None else None
    )
    resolved = resolve_gate_action_type(
        best_agent,
        {"action_type": action_type, "title": task_description},
        AGENT_ACTION_TYPE_PRIOR,
        verdict=verdict,
    )
    if resolved.value:
        # A declared value is echoed exactly as the caller wrote it, unless the
        # description's text escalated it (source "declared_escalated"), in which
        # case the escalated type is reported and action_type_note names the verb.
        result["action_type"] = (
            action_type if action_type and resolved.source == "declared" else resolved.value
        )
        result["action_type_source"] = resolved.source
        if resolved.note:
            result["action_type_note"] = resolved.note
        if policy:
            result["action_blast_radius"] = effective_policy.blast_radius_for(
                resolved.value
            ).value
    return result


def _action_blast_radius(action_type: str, policy: dict) -> str:
    """Use the dispatcher's effective-policy semantics for routing advice."""
    return _parse_policy("routing-advisory", policy).blast_radius_for(action_type).value


#: Briefs returned per call. The queue is 372 deep as of 2026-09-16, so a
#: single response cannot both carry every brief and stay a readable tool
#: result. The cap is therefore kept — what changed is that the response now
#: STATES what it left out and how to reach it, instead of reporting the page
#: as the queue.
CHECKPOINT_PAGE_SIZE = 50

# Neotoma refuses a `cursor` beside `snapshot_filters` (ERR_CURSOR_COMBINATION,
# HTTP 400) yet still returns a `next_cursor` on a full filtered page, so the
# filtered queue cannot be walked by a stable keyset cursor and is walked by
# `offset` instead (see `query_entities` in lib/daemon_runtime/gating.py). The
# `next_cursor` this tool hands out is its own opaque encoding, never the
# server's: it carries only the next offset and the filter it belongs to.
#
# Offset paging over a queue that can change between calls cannot prove that a
# walk across calls skipped nothing (one record resolved on a page already
# read and one appended at the end leave the total and page one unchanged), and
# a well-formed cursor the tool never issued can skip pages. So no page reached
# through a cursor ever claims the queue was read in full: only a read that
# fits on one page, with no cursor, may say `complete: true`.
_CHECKPOINT_CURSOR_PREFIX = "list_checkpoints:walk:"

_CHECKPOINT_QUEUE_FILTER = {"status": {"op": "eq", "value": "awaiting_operator"}}

_MULTI_PAGE_NOT_PROVEN = (
    "this listing was read across pages while the queue could change; offset "
    "paging cannot prove no record was skipped. List again without a cursor, "
    "with a larger limit if needed, to confirm"
)


def _encode_checkpoint_cursor(offset: int) -> str:
    state = {"offset": offset, "filter": _CHECKPOINT_QUEUE_FILTER}
    raw = (_CHECKPOINT_CURSOR_PREFIX + json.dumps(state, sort_keys=True)).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _is_count(value: Any) -> bool:
    """A non-negative int that is not a bool posing as one."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _decode_checkpoint_cursor(cursor: str) -> dict | None:
    """The walk state a well-formed cursor for this queue carries; None otherwise.

    A cursor whose filter is not this request's queue filter is rejected. A
    well-formed cursor cannot be told apart from one this tool issued; that is
    safe because a page read through any cursor reports `complete: false`.
    """
    text = str(cursor or "").strip()
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode()
    except Exception:
        return None
    if not raw.startswith(_CHECKPOINT_CURSOR_PREFIX):
        return None
    try:
        state = json.loads(raw[len(_CHECKPOINT_CURSOR_PREFIX):])
    except ValueError:
        return None
    if not isinstance(state, dict):
        return None
    if not _is_count(state.get("offset")) or state["offset"] < 1:
        return None
    if state.get("filter") != _CHECKPOINT_QUEUE_FILTER:
        return None
    return state


# The page rule. A page read at a requested `offset` with a requested `limit`
# is sound only when every signal it carries (the rows, their ids, `total`,
# `next_cursor`, `offset` and the requested `limit`) agrees with every other.
# It is malformed, and the read is reported as an error (never as empty, never
# as complete), when any of these holds:
#   a. the rows are not a list of objects;
#   b. a row lacks its id (checkpoint pages);
#   c. two rows on the page carry the same id (checkpoint: `entity_id` or `id`;
#      observation: `id`, among rows that carry a string `id`);
#   d. there are more rows than the requested `limit`;
#   e. `total` is not a count, or is smaller than `offset + rows`;
#   f. a short page (rows < `limit`) has a `total` reporting more;
#   g. `next_cursor` is present and not a string;
#   h. a short page carries a non-null `next_cursor`;
#   i. a non-null `next_cursor` sits on a page where `total` is present and
#      `offset + rows >= total`: the cursor says more and the total says none;
#   j. `offset` is present and is not the requested offset.
# Across pages: a reader that accumulates rows over several pages treats a row
# id already seen on an earlier page of the same read as a malformed read
# ("observations (id repeated across pages)"): the window shifted under it.


def _checkpoint_page_problem(data: Any, offset: int, limit: int) -> str | None:
    """Name the field that makes a page unusable for judging completeness.

    Applies the page rule stated above (a to j) to a checkpoint-style entity
    page read at *offset* with *limit*. A page missing `entities` or `total`
    must not read as an empty, complete queue: that is a malformed answer, not
    an all-clear.
    """
    if not isinstance(data, dict):
        return "response (not an object)"
    entities = data.get("entities")
    if not isinstance(entities, list):
        return "entities (missing or not a list)"
    seen: set[str] = set()
    for i, ent in enumerate(entities):
        if not isinstance(ent, dict):
            return f"entities[{i}] (not an object)"
        eid = ent.get("entity_id") or ent.get("id")
        if not isinstance(eid, str) or not eid.strip():
            return f"entities[{i}].entity_id (missing)"
        if eid in seen:
            return "entities (duplicate entity_id)"
        seen.add(eid)
    rows = len(entities)
    if rows > limit:
        return "entities (more rows than the limit)"
    if not _is_count(data.get("total")):
        return "total (missing, not an integer, or negative)"
    total = data["total"]
    if total < offset + rows:
        return "total (smaller than the rows returned)"
    if rows < limit and total > offset + rows:
        return "entities (short page while total reports more)"
    next_cursor = data.get("next_cursor")
    if next_cursor is not None and not isinstance(next_cursor, str):
        return "next_cursor (not a string)"
    if rows < limit and next_cursor is not None:
        return "next_cursor (present on a short page)"
    if next_cursor is not None and offset + rows >= total:
        return "next_cursor (present when total says the read ended)"
    if "offset" in data and data["offset"] is not None and (
        not _is_count(data["offset"]) or data["offset"] != offset
    ):
        return f"offset (not the requested {offset})"
    return None


def _filtered_read_problem(
    page: Any, read_what: str, limit: int
) -> tuple[str | None, str | None]:
    """Judge a single first-page filtered read: (malformed field, partial-read gap).

    The rule `list_checkpoints` follows applies to every filtered read: it may
    be presented as complete only when its page was well formed and it carried
    the whole filtered set. A malformed page returns its field (the read must be
    reported as an error, never as an empty set); a well-formed page with more
    after it returns a gap naming how much was read.
    """
    problem = _checkpoint_page_problem(page, 0, limit)
    if problem:
        return problem, None
    read = len(page["entities"])
    total = page["total"]
    if total > read or page.get("next_cursor"):
        shown_total = total if total > read else f"more than {read}"
        return None, f"only {read} of {shown_total} {read_what} were read"
    return None, None


def _malformed_checkpoint_page(field: str) -> dict:
    return {
        "error": (
            f"Neotoma returned a malformed checkpoint page: {field}; the queue "
            "could not be read, which is not the same as an empty queue"
        ),
        "malformed_field": field,
        "total": None,
        "checkpoints": [],
    }


def _read_checkpoint_page(offset: int, page_size: int) -> tuple[dict | None, dict | None]:
    """One validated page, or the error result that replaces the listing."""
    data = _retrieve_page(
        "checkpoint_brief",
        snapshot_filters=_CHECKPOINT_QUEUE_FILTER,
        limit=page_size,
        offset=offset,
    )
    # A failed read must NOT be spelled the same way as an empty queue. Reported
    # as `count: 0` it would tell the operator they have nothing to decide,
    # which is the most dangerous output this tool can produce.
    if data is None:
        return None, {
            "error": "could not read the checkpoint queue from Neotoma",
            "detail": _describe_transport_error(),
            "total": None,
            "checkpoints": [],
        }
    problem = _checkpoint_page_problem(data, offset, page_size)
    if problem:
        return None, _malformed_checkpoint_page(problem)
    return data, None


def _list_checkpoints(cursor: str | None = None, limit: int | None = None) -> dict:
    """Pending checkpoint briefs — the operator's decision queue.

    Reports the queue's TRUE depth (`total`) separately from what this page
    carries (`returned`), and hands back a `next_cursor` whenever there is more.

    The defect this closes (ateles#1037): the old version passed a hardcoded
    `limit=50`, never a cursor, and returned `{"count": len(checkpoints)}` —
    the page size under a name that reads as the queue size. Measured against
    prod on 2026-09-16 it reported `count: 50` against a real 372, and because
    entities come back by `entity_id` ascending and ids are immutable, the same
    50 reappeared on every call: 322 briefs were unreachable through this tool
    no matter how often it was called.

    A truncated list that cannot be distinguished from a complete one is worse
    than no list, because it is acted on with confidence. That is why
    `truncated` is stated explicitly rather than left to be inferred from
    comparing two numbers.

    `complete` is the only field that says the queue was read in full. It is
    true only when the call took no cursor and the whole filtered queue fit on
    that one page. Every page read through a cursor, and any first page with
    more after it, reports `complete: false`: offset paging over a queue that
    can change between calls cannot prove a walk skipped nothing, so a
    multi-page walk returns the records it read and says plainly that its
    completeness is not proven (`completeness_reason` on its last page). A
    queue larger than the largest allowed `limit` (500) therefore can never
    return `complete: true` from this tool.

    Every error response carries `error` and `checkpoints: []`, plus `detail`
    or `malformed_field` where they apply, and `total` is `None` in every
    error.
    """
    page_size = limit or CHECKPOINT_PAGE_SIZE
    offset = 0
    walk: dict | None = None
    if cursor:
        walk = _decode_checkpoint_cursor(cursor)
        if walk is None:
            # Read as page one, a foreign cursor would silently restart the
            # walk and repeat the first page as if it were the next one.
            return {
                "error": (
                    "cursor is not one list_checkpoints issued; call without a "
                    "cursor to start from the first page"
                ),
                "total": None,
                "checkpoints": [],
            }
        offset = walk["offset"]
    if offset > MAX_QUERY_OFFSET:
        # The server refuses this page (ERR_OFFSET_TOO_DEEP). Say so, rather
        # than report a short or empty page as the end of the queue.
        return {
            "error": (
                f"the next page starts at offset {offset}, past the "
                f"{MAX_QUERY_OFFSET} Neotoma accepts; the rest of the queue "
                "cannot be listed through this tool"
            ),
            "offset_limit": MAX_QUERY_OFFSET,
            "total": None,
            "checkpoints": [],
        }
    data, failure = _read_checkpoint_page(offset, page_size)
    if failure is not None:
        return failure

    entities = data["entities"]
    total = data["total"]
    next_cursor = data.get("next_cursor")
    ids = [str(ent.get("entity_id") or ent.get("id")) for ent in entities]

    checkpoints = []
    for ent, eid in zip(entities, ids):
        snap = _snapshot_of(ent)

        task_id = snap.get("task_entity_id")
        task_title = None
        if task_id:
            task_data = _get(f"/entities/{task_id}")
            if task_data:
                tsnap = _snapshot_of(task_data)
                task_title = tsnap.get("title", "")

        checkpoints.append({
            "checkpoint_id": eid,
            "title": snap.get("title", ""),
            "status": snap.get("status", ""),
            "handler": snap.get("handler", ""),
            "task_entity_id": task_id,
            "task_title": task_title,
            "confidence": snap.get("confidence"),
            "confidence_threshold": snap.get("confidence_threshold"),
            "blast_radius": snap.get("blast_radius", ""),
            "gate_action": snap.get("gate_action", ""),
            "reason": snap.get("reason", ""),
            "proposed_alternatives": snap.get("proposed_alternatives", []),
        })

    returned = len(checkpoints)
    # The server's `next_cursor` only signals that more exists; it cannot be
    # sent back beside the filter, so it is never passed to the caller.
    has_more = bool(next_cursor) or offset + returned < total

    result: dict[str, Any] = {
        # The queue's real depth. Named `total` so a caller reading one field
        # gets the alarming number, not the reassuring one.
        "total": total,
        # What THIS page carries. Never a synonym for the queue size.
        "returned": returned,
        # Retained so existing callers keep working, but aligned to `total`
        # rather than to the page: `count` read as the queue size for months,
        # and leaving it meaning the page would preserve the defect under its
        # original name.
        "count": total,
        "checkpoints": checkpoints,
    }

    # An empty page that claims more is a short page whose `total` or
    # `next_cursor` reports more rows, so the page rule has already refused it
    # as malformed: `has_more` here always comes with rows to move past.
    if has_more:
        result["truncated"] = True
        result["complete"] = False
        result["next_cursor"] = _encode_checkpoint_cursor(offset + returned)
        result["note"] = (
            f"Showing {returned} of {total} pending checkpoints. Pass `cursor` "
            "to retrieve the next page."
        )
    elif walk is not None:
        # The last page of a walk across calls, or a page reached through a
        # cursor the tool may never have issued: neither proves the walk saw
        # every record.
        result["complete"] = False
        result["completeness_reason"] = _MULTI_PAGE_NOT_PROVEN
    elif returned != total:
        result["complete"] = False
        result["completeness_reason"] = (
            f"Neotoma reported {total} pending checkpoints but returned "
            f"{returned} with no further page; list again to confirm"
        )
    else:
        # One page, no cursor, and it carries the whole filtered queue.
        result["complete"] = True
    return result


def _entity_type_of(data: dict) -> str:
    """Return the declared entity type, or empty when the read is ambiguous."""
    return str(data.get("entity_type") or data.get("type") or "").strip().lower()


_RELEASE_CONFIRMED_TASK_STATUSES = frozenset(
    {"routed", "executing", "verified", "done", "completed", "complete", "finished"}
)


def _load_apis_daemon():
    """Load the shared checkpoint consumer without duplicating its safety policy."""
    daemon_dir = Path(__file__).resolve().parents[2] / "daemons" / "apis"
    if str(daemon_dir) not in sys.path:
        sys.path.insert(0, str(daemon_dir))

    import apis as apis_daemon

    return apis_daemon


def _require_checkpoint_release_state() -> Path:
    """Fail MCP startup closed unless replay-denial state is durably bound."""
    daemon_dir = Path(__file__).resolve().parents[2] / "daemons" / "apis"
    if str(daemon_dir) not in sys.path:
        sys.path.insert(0, str(daemon_dir))
    from checkpoint_denial_store import require_checkpoint_denial_store

    return require_checkpoint_denial_store()


async def _consume_checkpoint_resolution(checkpoint_id: str, snapshot: dict) -> bool:
    """Run the existing Apis checkpoint consumer in-process."""
    apis_daemon = _load_apis_daemon()
    notifier = apis_daemon.Notifier.from_neotoma()
    return await apis_daemon.handle_checkpoint_brief(
        checkpoint_id,
        snapshot,
        notifier,
        detach_after_accept=True,
    )


async def _await_release_acceptance(checkpoint_id: str, snapshot: dict) -> bool:
    """Shield the durable release handshake from MCP transport cancellation."""
    task = asyncio.create_task(
        _consume_checkpoint_resolution(checkpoint_id, snapshot),
        name=f"checkpoint-release-{checkpoint_id}",
    )
    _release_acceptance_tasks.add(task)
    task.add_done_callback(_release_acceptance_done)
    return await asyncio.shield(task)


async def _resolve_checkpoint(
    checkpoint_id: str,
    action: str,
    resolver_aauth_headers: dict[str, str] | None = None,
) -> dict:
    action_lower = action.strip().lower()
    if action_lower not in ("approve", "reject"):
        return {"error": f"action must be 'approve' or 'reject', got '{action}'"}

    data = _get(f"/entities/{checkpoint_id}")
    if data is None:
        return {"error": f"checkpoint {checkpoint_id} not found or Neotoma unreachable"}
    if _entity_type_of(data) != "checkpoint_brief":
        return {
            "error": f"entity {checkpoint_id} is not a checkpoint_brief",
            "checkpoint_id": checkpoint_id,
        }

    snap = _snapshot_of(data)
    current_status = str(snap.get("status", "")).strip().lower()
    if current_status not in ("awaiting_operator",):
        return {
            "error": f"checkpoint is '{current_status}', not 'awaiting_operator' — cannot resolve",
            "checkpoint_id": checkpoint_id,
        }

    dispatched = snap.get("resolved_dispatched")
    if dispatched is True or str(dispatched).strip().lower() in {"true", "1", "yes"}:
        return {
            "error": "checkpoint already dispatched — this is a replay",
            "checkpoint_id": checkpoint_id,
        }

    headers = _resolver_headers(resolver_aauth_headers)
    if headers is None:
        return {
            "error": "authenticated resolver RFC 9421 headers are required",
            "checkpoint_id": checkpoint_id,
        }
    resolver_authority = _checkpoint_resolver_authority(checkpoint_id, data)
    if resolver_authority is None:
        return {
            "error": "checkpoint has no authenticated required-resolver authority",
            "checkpoint_id": checkpoint_id,
        }
    required_principal_sub, required_principal_jkt, checkpoint_user_id = (
        resolver_authority
    )
    new_status = "approved" if action_lower == "approve" else "rejected"
    idem_key = f"resolve-checkpoint-{checkpoint_id}-{new_status}"
    from lib.daemon_runtime.checkpoint_protocol import checkpoint_resolution_body

    correction_body = checkpoint_resolution_body(checkpoint_id, action_lower)
    resolver = _authenticate_checkpoint_resolver(
        headers,
        body=_canonical_body_bytes(correction_body),
        required_principal_sub=required_principal_sub,
        required_principal_jkt=required_principal_jkt,
    )
    if resolver is None:
        return {
            "error": "resolver authentication is missing, invalid, or mismatched",
            "checkpoint_id": checkpoint_id,
        }

    ok = _correct(
        checkpoint_id,
        "checkpoint_brief",
        "status",
        new_status,
        idem_key,
        resolver_aauth_headers=headers,
    )
    if not ok:
        return {"error": "failed to correct checkpoint status in Neotoma"}

    resolved_data = _get(f"/entities/{checkpoint_id}")
    resolved_snap = _snapshot_of(resolved_data or {})
    authenticated_resolution = None
    if resolved_data is not None and _entity_type_of(resolved_data) == "checkpoint_brief":
        from lib.daemon_runtime.gating import read_authenticated_checkpoint_resolution

        authenticated_resolution = read_authenticated_checkpoint_resolution(
            checkpoint_id,
            resolved_data,
            required_approver_sub=required_principal_sub,
            required_approver_jkt=required_principal_jkt,
            expected_user_id=checkpoint_user_id,
            expected_resolution=new_status,
        )
    if authenticated_resolution is None:
        return {
            "error": "checkpoint resolution attribution did not authenticate as the required resolver",
            "checkpoint_id": checkpoint_id,
        }

    task_id = snap.get("task_entity_id")
    action_taken = "rejected — task decline not confirmed by read-back"
    if action_lower == "reject":
        # The Apis consumer owns task decline as well as release. It verifies
        # the immutable rejected observation against the same pinned resolver
        # identity before changing the task, so no second, differently bound
        # signature is needed for the task correction.
        consumed = await _await_release_acceptance(checkpoint_id, resolved_snap)
        consumed_data = _get(f"/entities/{checkpoint_id}")
        consumed_snap = _snapshot_of(consumed_data or {})
        task_data = _get(f"/entities/{task_id}") if task_id else None
        task_snap = _snapshot_of(task_data or {})
        stamp_confirmed = (
            consumed_data is not None
            and _entity_type_of(consumed_data) == "checkpoint_brief"
            and (
                consumed_snap.get("resolved_dispatched") is True
                or str(consumed_snap.get("resolved_dispatched", "")).strip().lower()
                in {"true", "1", "yes"}
            )
        )
        if (
            consumed
            and stamp_confirmed
            and task_data is not None
            and _entity_type_of(task_data) == "task"
            and str(task_snap.get("status") or "").strip().lower() == "declined"
        ):
            action_taken = "rejected — task marked declined"

    if action_lower == "approve":
        # Read the write back before releasing anything. The original defect
        # returned success after the correction request even when no consumer
        # had acted on the approved brief.
        released = False
        if (
            resolved_data is not None
            and _entity_type_of(resolved_data) == "checkpoint_brief"
            and str(resolved_snap.get("status", "")).strip().lower() == "approved"
        ):
            released = await _await_release_acceptance(checkpoint_id, resolved_snap)

        # Claim a release only when BOTH the checkpoint claim and task lifecycle
        # read back. A 2xx from either correction is not that proof.
        consumed_data = _get(f"/entities/{checkpoint_id}")
        consumed_snap = _snapshot_of(consumed_data or {})
        stamp_confirmed = (
            consumed_data is not None
            and _entity_type_of(consumed_data) == "checkpoint_brief"
            and (
                consumed_snap.get("resolved_dispatched") is True
                or str(consumed_snap.get("resolved_dispatched", "")).strip().lower()
                in {"true", "1", "yes"}
            )
        )
        task_data = _get(f"/entities/{task_id}") if task_id else None
        task_snap = _snapshot_of(task_data or {})
        from lib.daemon_runtime.gating import read_verified_entity_owner

        brief_user_id = read_verified_entity_owner(
            checkpoint_id, consumed_data, expected_user_id=checkpoint_user_id
        )
        task_user_id = (
            read_verified_entity_owner(
                task_id, task_data, expected_user_id=checkpoint_user_id
            )
            if task_id
            else None
        )
        same_tenant = bool(
            brief_user_id
            and task_user_id
            and brief_user_id == task_user_id
        )
        if (
            released
            and stamp_confirmed
            and task_data is not None
            and _entity_type_of(task_data) == "task"
            and same_tenant
            and str(task_snap.get("status", "")).strip().lower()
            in _RELEASE_CONFIRMED_TASK_STATUSES
            and task_snap.get("blocked_reason") == ""
        ):
            action_taken = "approved — task re-dispatched"
        elif str(resolved_snap.get("blast_radius", "")).strip().lower() == "never":
            action_taken = (
                "approved — never-tier checkpoint recorded; no agent dispatch"
            )
        else:
            action_taken = "approved — task release not confirmed by read-back"

    return {
        "checkpoint_id": checkpoint_id,
        "new_status": new_status,
        "task_entity_id": task_id,
        "action_taken": action_taken,
    }


# ── Swarm observability (read-only) ──────────────────────────────────────────
#
# These three tools answer "is the swarm going to continue this?" — the question
# that on 2026-08-19 required hand-retrieving an issue entity, grepping
# apis.log, running launchctl, then grepping the log again to discover a queue
# of six pipelines behind one serialized slot.
#
# READ-ONLY BY CONSTRUCTION. None of them writes gate state. Advancing a gate
# from a session would let a session sign off its own work — precisely the
# SELF-CERTIFICATION BOUNDARY the dispatcher maintains (ateles#230 arch §4, and
# the boundary comment in execution/daemons/apis/swarm_dispatch.py, where even
# a re-review never writes a gate: only the lens agent that owns a gate flips
# it). Visibility is the safe half and is where nearly all the value is; if a
# mutating counterpart is ever added it belongs behind the operator-approval
# path resolve_checkpoint already uses, not as a free-form gate setter.

# Gate order used for reporting. Mirrors the pre-impl → impl → review ordering
# the dispatcher enforces; an absent gate is unsigned, not cleared.
_GATE_ORDER = ("pm", "ux", "arch", "impl", "pr_review")

# States that count as "this gate is not waiting on anyone".
_CLEARED_GATE_STATES = {"signed_off", "not_required", "waived"}


def _parse_issue_ref(issue_ref: str) -> tuple[str | None, int | None, str | None]:
    """Split "owner/repo#123" into (repo, number, entity_id).

    An "ent_..." value is returned as an entity id instead. Returns all-None
    components it cannot parse, so the caller reports a usable error rather
    than silently querying for nothing.
    """
    ref = (issue_ref or "").strip()
    if not ref:
        return None, None, None
    if ref.startswith("ent_"):
        return None, None, ref
    if "#" in ref:
        repo, _, num = ref.partition("#")
        repo = repo.strip()
        num = num.strip()
        if repo and num.isdigit():
            return repo, int(num), None
    return None, None, None


def _issue_snapshot_matches(snap: dict, repo: str, number: int) -> bool:
    """True when *snap* is the issue entity for ``repo#number``.

    Tolerates the duplicated field names seen in prod — ``repo``/``repository``
    and ``issue_number``/``github_number``/``number`` — the same tolerance
    execution/daemons/apis/gate_waive.py needs. Matching on only one spelling
    silently misses entities that use the other.
    """
    snap_repo = snap.get("repo") or snap.get("repository") or ""
    if str(snap_repo) != str(repo):
        return False
    for key in ("issue_number", "github_number", "number"):
        value = snap.get(key)
        if value is not None and str(value) == str(number):
            return True
    return False


def _parse_owner_history(raw: Any) -> list[dict]:
    """Normalize a stored ``owner_history`` into a list of dicts.

    Prod stores this as either a list or a JSON-encoded string; mirrors
    gate_waive.parse_owner_history.
    """
    if isinstance(raw, list):
        return [e for e in raw if isinstance(e, dict)]
    if isinstance(raw, str) and raw.strip():
        try:
            decoded = json.loads(raw)
        except (ValueError, TypeError):
            return []
        if isinstance(decoded, list):
            return [e for e in decoded if isinstance(e, dict)]
    return []


def _dedupe_history(entries: list[dict]) -> list[dict]:
    """Drop exact duplicate history entries, preserving order.

    Real entities carry them: ent_d03638842effc4f76ea05a1a (neotoma#2169) has
    its legacy_gate_init and pr_review sign-off recorded twice, so a naive
    "last 3" would report one event as three.
    """
    seen: set[str] = set()
    out: list[dict] = []
    for entry in entries:
        key = json.dumps(entry, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return out


def _blocking_gates(gate_status: dict) -> list[str]:
    """Gates that are not cleared, in gate order.

    A total function over _GATE_ORDER: a gate missing from *gate_status* is
    unsigned, not cleared. (The 2026-07-23 waive regression came from iterating
    the stored map instead of the full gate list.) Unknown extra gates are
    appended so a newly-added gate is never invisible here.
    """
    out = [g for g in _GATE_ORDER if str(gate_status.get(g, "")).strip().lower() not in _CLEARED_GATE_STATES]
    out += [
        g for g in sorted(gate_status)
        if g not in _GATE_ORDER
        and str(gate_status.get(g, "")).strip().lower() not in _CLEARED_GATE_STATES
    ]
    return out


def _get_gate_status(issue_ref: str, history_limit: int = 5) -> dict:
    repo, number, entity_id = _parse_issue_ref(issue_ref)
    if not entity_id and not repo:
        return {
            "error": (
                f"could not parse issue_ref '{issue_ref}' — expected "
                "'owner/repo#123' or an 'ent_...' entity id"
            )
        }

    entity: dict | None = None
    if entity_id:
        entity = _get(f"/entities/{entity_id}")
        if entity is None:
            return {
                "error": f"issue entity {entity_id} not found or Neotoma unreachable",
                "transport_error": _describe_transport_error(),
            }
    else:
        # Field names vary per entity (repo/repository, issue_number/
        # github_number), so the match is client-side. But an UNFILTERED scan is
        # not enough on its own: the issue set exceeds the page limit, and
        # neotoma#2169 sits past the first 500 rows — a plain scan reported
        # "no issue entity found" for an issue that plainly exists. Query by
        # number first (which does reach it), then fall back to the broad scan
        # for entities the search index does not surface.
        candidates = _retrieve_entities("issue", search=str(number), limit=100)
        for ent in candidates:
            if _issue_snapshot_matches(_snapshot_of(ent), repo or "", number or 0):
                entity = ent
                break
        if entity is None:
            for ent in _retrieve_entities("issue", limit=500):
                if _issue_snapshot_matches(_snapshot_of(ent), repo or "", number or 0):
                    entity = ent
                    break
        if entity is None:
            err = _describe_transport_error()
            return {
                "error": (
                    f"no issue entity found for {issue_ref}"
                    if not err
                    else f"could not read issue entities for {issue_ref}"
                ),
                # Distinguishing these matters: "no entity" invites creating
                # one, "transport failed" invites a retry or an escalation.
                "transport_error": err,
            }

    snap = _snapshot_of(entity)
    eid = entity.get("entity_id", entity.get("id", ""))

    gate_status = snap.get("gate_status") or {}
    if isinstance(gate_status, str):
        try:
            gate_status = json.loads(gate_status)
        except (ValueError, TypeError):
            gate_status = {}
    if not isinstance(gate_status, dict):
        gate_status = {}

    history = _dedupe_history(_parse_owner_history(snap.get("owner_history")))
    # Stored oldest-first; the recent entries are the ones that explain "who
    # has it now and why".
    recent = history[-history_limit:] if history_limit > 0 else history

    blocking = _blocking_gates(gate_status)
    repo_name = str(snap.get("repo") or snap.get("repository") or "")
    number_val = snap.get("github_number") or snap.get("issue_number") or snap.get("number")

    pipeline = _pipeline_state_for(repo_name, number_val)

    return {
        "entity_id": eid,
        "issue_ref": f"{repo_name}#{number_val}" if repo_name and number_val else issue_ref,
        "title": snap.get("title", ""),
        "status": snap.get("status", ""),
        "github_url": snap.get("github_url", ""),
        "current_owner": snap.get("current_owner", ""),
        "gate_status": gate_status,
        "blocking_gates": blocking,
        "all_gates_cleared": not blocking,
        "owner_history_recent": recent,
        "owner_history_total": len(history),
        "pipeline": pipeline,
        "interpretation": _gate_interpretation(snap, blocking, pipeline),
    }


def _gate_interpretation(snap: dict, blocking: list[str], pipeline: dict) -> str:
    """One line answering "is the swarm going to continue this?".

    Deliberately conservative: it reports what the records show and never
    promises the swarm will act.
    """
    owner = str(snap.get("current_owner") or "").strip()
    if str(snap.get("status", "")).strip().lower() == "closed":
        return "issue is closed"
    stage = pipeline.get("stage")
    if stage == "queued":
        return (
            "a pipeline is QUEUED for this issue — waiting on the issue-pipeline "
            "slot, not on a gate"
        )
    if stage == "inflight":
        return "a pipeline is INFLIGHT for this issue"
    if not blocking:
        return "all gates cleared — nothing gate-blocked here"
    gates = ", ".join(blocking)
    if owner:
        return f"waiting on {owner} for gate(s): {gates}"
    return f"waiting on gate(s): {gates} (no current_owner recorded)"


# Marker the dispatcher posts on the issue before/inside the pipeline slot.
# Format and regex mirror swarm_dispatch._PIPELINE_INFLIGHT_MARKER — the
# timestamp group must accept "+" and ":" because datetime.isoformat() emits
# "+00:00" rather than "Z". The stage group is optional so markers written by
# an older daemon build (no stage suffix) still parse, defaulting to inflight.
_PIPELINE_MARKER_RE = re.compile(
    r"<!-- apis-pipeline-inflight:([0-9T:.+\-]+Z?)(?::(queued|inflight))? -->"
)

GITHUB_API = os.environ.get("GITHUB_API_URL", "https://api.github.com")

# Bound + parallelism for the queue sweep: one GitHub request per candidate.
_PIPELINE_QUEUE_SCAN_LIMIT = int(os.environ.get("ATELES_PIPELINE_QUEUE_SCAN_LIMIT", "60"))
_PIPELINE_QUEUE_WORKERS = int(os.environ.get("ATELES_PIPELINE_QUEUE_WORKERS", "12"))

# Markers older than this are reported as stale rather than inflight. A real
# pipeline is minutes-to-hours; a marker surviving a day means its clear failed.
_PIPELINE_MARKER_STALE_SECONDS = float(
    os.environ.get("ATELES_PIPELINE_MARKER_STALE_SECONDS", str(6 * 3600))
)


def _github_headers() -> dict[str, str]:
    token = (
        os.environ.get("APIS_GITHUB_TOKEN")
        or os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
        or ""
    )
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _pipeline_markers(repo: str, number: Any) -> tuple[list[dict], str | None]:
    """Return (markers, error) for an issue, markers oldest first.

    Reads the durable GitHub marker rather than the daemon log: the log is
    local to the daemon host and rotates, while the marker is written before
    the semaphore is acquired specifically so a queued pipeline leaves a trace
    that survives a restart (ateles#323).

    The second element is the reason the read failed, or None on success. It
    exists because "no markers" and "I could not read the markers" are
    different answers and only one of them is safe to act on. Collapsing them
    into an empty list is the same fail-open shape this swarm's security work
    is about: a check that cannot tell absence from failure, reporting the
    permissive answer. An expired GitHub token would otherwise make every
    issue look idle.
    """
    # A bare repo name ("ateles") is not addressable on the GitHub API and only
    # yields 404 noise; require the owner/repo form.
    if not repo or not number or "/" not in str(repo):
        return [], None
    try:
        resp = httpx.get(
            f"{GITHUB_API}/repos/{repo}/issues/{number}/comments",
            headers=_github_headers(),
            params={"per_page": 100},
            timeout=15,
        )
        resp.raise_for_status()
        comments = resp.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 404:
            # Genuinely absent (or invisible to this token) — not a read failure
            # we can distinguish, but an issue we cannot see has no marker we
            # could act on either. Reported as a read failure to stay honest.
            detail = f"HTTP 404 for {repo}#{number} (missing, or not visible to this token)"
        elif status in (401, 403):
            detail = (
                f"HTTP {status} — GitHub token missing, expired, or lacking scope; "
                "pipeline state is UNKNOWN, not absent"
            )
        else:
            detail = f"HTTP {status}"
        log.warning("github comments read failed for %s#%s: %s", repo, number, detail)
        return [], detail
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        log.warning("github comments read failed for %s#%s: %s", repo, number, detail)
        return [], detail

    markers: list[dict] = []
    for comment in comments if isinstance(comments, list) else []:
        match = _PIPELINE_MARKER_RE.search(str(comment.get("body") or ""))
        if match:
            markers.append({
                "started_at": match.group(1),
                "stage": match.group(2) or "inflight",
                "comment_id": comment.get("id"),
            })
    return markers, None


def _pipeline_state_for(repo: str, number: Any) -> dict:
    """Latest pipeline marker state for one issue.

    The dispatcher DELETES the marker when the pipeline finishes, so a marker
    still present means queued or inflight. Absence is reported as "none"
    rather than "finished": we cannot distinguish "completed" from "never
    started" from this signal alone, and claiming the stronger reading would
    be exactly the kind of confident-but-wrong status this tool exists to stop.
    """
    markers, read_error = _pipeline_markers(repo, number)
    if read_error:
        # Never assert absence from a failed read.
        return {
            "stage": "unknown",
            "error": read_error,
            "detail": (
                "could not determine pipeline state — the marker read failed. "
                "This is NOT the same as 'no pipeline running'."
            ),
        }
    if not markers:
        return {"stage": None, "detail": "no pipeline marker present (not queued or inflight)"}
    latest = markers[-1]
    waited = _age_seconds(latest.get("started_at"))
    stage = latest.get("stage")

    # A marker the daemon failed to delete outlives its pipeline. Real cases
    # exist: markmhendrickson/neotoma#2073 carries a marker from 2026-08-04
    # whose clear failed ("could not clear in-flight pipeline marker"), so a
    # naive read reports a fortnight-old marker as a running pipeline. Age it
    # out instead of asserting a pipeline that is certainly gone — reporting
    # "inflight" for a dead run is worse than reporting nothing.
    if waited is not None and waited > _PIPELINE_MARKER_STALE_SECONDS:
        return {
            "stage": "stale",
            "reported_stage": stage,
            "marked_at": latest.get("started_at"),
            "seconds_since_marked": waited,
            "detail": (
                f"marker is {waited / 3600:.1f}h old (> "
                f"{_PIPELINE_MARKER_STALE_SECONDS / 3600:.0f}h) — treating as STALE, "
                "not as a running pipeline; the daemon likely failed to clear it"
            ),
        }
    return {
        "stage": stage,
        "marked_at": latest.get("started_at"),
        "seconds_since_marked": waited,
        "detail": (
            f"pipeline marker present at stage '{stage}'"
            + (f", {waited:.0f}s ago" if waited is not None else "")
        ),
    }


def _age_seconds(timestamp: str | None) -> float | None:
    if not timestamp:
        return None
    try:
        ts = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds()



def _swarm_repositories() -> list[str]:
    """Repos the dispatcher watches, as "owner/repo" strings.

    Mirrors the daemon's own configuration key so this tool follows the swarm
    rather than hardcoding a repo list that would silently rot.
    """
    raw = os.environ.get("APIS_SWARM_REPOSITORIES") or os.environ.get(
        "APIS_RESUME_REPOSITORIES", ""
    )
    repos = [r.strip() for r in raw.replace(",", " ").split() if "/" in r.strip()]
    if repos:
        return repos
    owner = os.environ.get("ATELES_GITHUB_OWNER", "markmhendrickson")
    return [f"{owner}/ateles", f"{owner}/neotoma"]


def _recent_open_issues(repo: str, limit: int) -> tuple[list[dict], bool, str | None]:
    """Most recently updated OPEN issues for *repo*, newest first.

    Returns (issues, more_available, error). Pull requests are filtered out:
    the GitHub issues endpoint returns both, and only issues carry pipeline
    markers. The error is non-None when the LISTING itself failed — without
    it, an unauthorized listing yields zero candidates and the sweep reports
    "nothing queued", which is the fail-open answer one level above the
    per-issue read.
    """
    try:
        resp = httpx.get(
            f"{GITHUB_API}/repos/{repo}/issues",
            headers=_github_headers(),
            params={
                "state": "open",
                "sort": "updated",
                "direction": "desc",
                "per_page": min(100, max(1, limit)),
            },
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        detail = f"HTTP {status}" if status else f"{type(exc).__name__}: {exc}"
        if status in (401, 403):
            detail += " — GitHub token missing, expired, or lacking scope"
        log.warning("github issue list failed for %s: %s", repo, detail)
        return [], False, f"{repo}: {detail}"
    issues = [
        i for i in (payload if isinstance(payload, list) else [])
        if isinstance(i, dict) and not i.get("pull_request") and i.get("number")
    ]
    return issues[:limit], len(issues) >= limit, None


def _list_pipeline_queue() -> dict:
    """What holds the issue-pipeline slot, and what is queued behind it.

    The signal that was previously only discoverable by grepping apis.log.
    Built from the durable per-issue markers across the open issue set, so it
    reflects state the daemon actually committed rather than log lines that
    may have rotated away.
    """
    # Candidate set comes from GITHUB, not from Neotoma issue entities.
    #
    # This is the correctness point of the whole tool. A newly-opened issue has
    # no Neotoma entity yet — the entity is created later in the pipeline — so
    # an entity-derived candidate list structurally misses the newest issues,
    # which are exactly the ones most likely to be sitting in the queue.
    # Observed directly: ateles#435 and #436 were both logged QUEUED by the
    # daemon and both carried queued markers, while neither had an issue entity
    # to be found by. GitHub is the authority on which issues are open.
    repos = _swarm_repositories()
    candidates: list[tuple[str, Any, dict]] = []
    truncated = False
    per_repo = max(1, _PIPELINE_QUEUE_SCAN_LIMIT // max(1, len(repos)))
    list_errors: list[str] = []
    for repo in repos:
        issues, more, list_error = _recent_open_issues(repo, per_repo)
        if list_error:
            list_errors.append(list_error)
        truncated = truncated or more
        candidates.extend((repo, i["number"], i) for i in issues)

    # Could not even enumerate the issues: report that, rather than an
    # all-clear derived from an empty candidate set.
    if list_errors and not candidates:
        return {
            "error": "could not list open issues — pipeline state is unknown, not idle",
            "detail": list_errors,
            "repositories": repos,
        }

    inflight: list[dict] = []
    queued: list[dict] = []
    stale: list[dict] = []
    unknown: list[dict] = []
    with ThreadPoolExecutor(max_workers=_PIPELINE_QUEUE_WORKERS) as pool:
        futures = {
            pool.submit(_pipeline_state_for, repo, number): (repo, number, issue)
            for repo, number, issue in candidates
        }
        for future in as_completed(futures):
            repo, number, issue = futures[future]
            try:
                state = future.result()
            except Exception as exc:  # a single bad issue must not sink the sweep
                log.warning("pipeline state read failed for %s#%s: %s", repo, number, exc)
                continue
            stage = state.get("stage")
            if stage == "unknown":
                unknown.append({
                    "issue_ref": f"{repo}#{number}",
                    "title": issue.get("title", ""),
                    "error": state.get("error"),
                })
                continue
            if stage not in ("queued", "inflight", "stale"):
                continue
            row = {
                "issue_ref": f"{repo}#{number}",
                "title": issue.get("title", ""),
                "html_url": issue.get("html_url", ""),
                "marked_at": state.get("marked_at"),
                "waited_seconds": state.get("seconds_since_marked"),
            }
            if stage == "stale":
                row["reported_stage"] = state.get("reported_stage")
                row["detail"] = state.get("detail")
                stale.append(row)
            elif stage == "inflight":
                inflight.append(row)
            else:
                queued.append(row)
    stale.sort(key=lambda r: r.get("waited_seconds") or 0, reverse=True)

    queued.sort(key=lambda r: r.get("waited_seconds") or 0, reverse=True)
    inflight.sort(key=lambda r: r.get("waited_seconds") or 0, reverse=True)

    # If every candidate failed to read, "no pipeline queued" is not a finding —
    # it is a total absence of evidence, and must not be reported as an
    # all-clear.
    if candidates and len(unknown) == len(candidates):
        return {
            "error": "could not read pipeline state for ANY issue — state is unknown, not idle",
            "detail": unknown[0].get("error") if unknown else None,
            "unreadable": unknown,
            "unreadable_count": len(unknown),
            "issues_scanned": len(candidates),
        }

    capacity = int(os.environ.get("APIS_MAX_CONCURRENT_ISSUE_PIPELINES", "3"))
    longest = queued[0]["waited_seconds"] if queued else None

    return {
        "slot_capacity": capacity,
        "inflight_count": len(inflight),
        "queued_count": len(queued),
        "inflight": inflight,
        "queued": queued,
        "stale_markers": stale,
        "unreadable": unknown,
        "unreadable_count": len(unknown),
        "listing_errors": list_errors,
        "longest_wait_seconds": longest,
        "issues_scanned": len(candidates),
        "scan_truncated": truncated,
        "interpretation": (
            (
                f"{len(inflight)} pipeline(s) holding the slot (capacity {capacity}), "
                f"{len(queued)} queued behind"
                + (f"; longest wait {longest:.0f}s" if longest else "")
                if (inflight or queued)
                else "no pipeline currently queued or inflight"
            )
            + (
                f"; {len(stale)} stale marker(s) ignored (daemon failed to clear them)"
                if stale
                else ""
            )
            + (
                f"; scan limited to the {len(candidates)} most recent open issues"
                if truncated
                else ""
            )
            + (
                f"; {len(unknown)} issue(s) UNREADABLE — their pipeline state is "
                "unknown, not idle"
                if unknown
                else ""
            )
        ),
        "note": (
            "Built from the durable apis-pipeline-inflight markers on each open "
            "issue. Reads FAIL CLOSED: if the GitHub token is missing or the "
            "issue listing/marker read fails, this returns an `error` (or lists "
            "the affected issues under `unreadable` / `listing_errors`) rather "
            "than an empty all-clear — an empty queue here means the queue is "
            "genuinely empty, never that state could not be read. Markers older "
            "than the staleness threshold are listed under stale_markers, NOT "
            "counted as running."
        ),
    }


def _get_dispatch_health() -> dict:
    """Is the dispatcher alive, when did it last dispatch, what recently failed."""
    log_dir = Path(
        os.environ.get(
            "ATELES_LOG_DIR", str(Path.home() / "Library" / "Logs" / "ateles")
        )
    )
    apis_log = log_dir / "apis.log"
    failure_dir = Path(
        os.environ.get("DISPATCH_FAILURE_LOG_DIR", str(log_dir / "dispatch-failures"))
    )

    result: dict[str, Any] = {"log_path": str(apis_log)}

    # launchd liveness. `launchctl list <label>` exits non-zero when unloaded.
    label = os.environ.get("ATELES_APIS_LAUNCHD_LABEL", "com.ateles.apis")
    result["launchd_label"] = label
    try:
        proc = subprocess.run(
            ["launchctl", "list", label],
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode == 0:
            pid = None
            last_exit = None
            for line in proc.stdout.splitlines():
                stripped = line.strip()
                if stripped.startswith('"PID"'):
                    pid = stripped.split("=")[-1].strip().rstrip(";").strip()
                elif stripped.startswith('"LastExitStatus"'):
                    last_exit = stripped.split("=")[-1].strip().rstrip(";").strip()
            result["loaded"] = True
            result["pid"] = pid
            result["last_exit_status"] = last_exit
            result["running"] = bool(pid and pid not in ("0", "-"))
        else:
            result["loaded"] = False
            result["running"] = False
            result["detail"] = f"launchctl list {label} exited {proc.returncode}"
    except Exception as exc:
        # Not fatal: the MCP may run on a host without this daemon.
        result["loaded"] = None
        result["running"] = None
        result["detail"] = f"launchctl unavailable: {type(exc).__name__}: {exc}"

    # Last log activity. Read the tail only — apis.log runs to hundreds of MB,
    # so reading it whole would stall the call.
    if apis_log.exists():
        try:
            size = apis_log.stat().st_size
            with apis_log.open("rb") as fh:
                fh.seek(max(0, size - 200_000))
                tail = fh.read().decode("utf-8", errors="replace").splitlines()
            result["log_size_bytes"] = size
            result["log_mtime_age_seconds"] = round(
                datetime.now(timezone.utc).timestamp() - apis_log.stat().st_mtime, 1
            )
            recent = [ln for ln in tail if "issue pipeline for" in ln]
            result["last_pipeline_log_lines"] = recent[-5:]
        except Exception as exc:
            result["log_read_error"] = f"{type(exc).__name__}: {exc}"
    else:
        result["log_size_bytes"] = None
        result["detail_log"] = "apis.log not present on this host"

    # Recent dispatch failures.
    failures: list[dict] = []
    if failure_dir.is_dir():
        try:
            entries = sorted(
                (p for p in failure_dir.iterdir() if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for path in entries[:10]:
                age = datetime.now(timezone.utc).timestamp() - path.stat().st_mtime
                failures.append({
                    "file": path.name,
                    "age_seconds": round(age, 1),
                    "size_bytes": path.stat().st_size,
                })
            result["dispatch_failure_total"] = len(entries)
            result["dispatch_failures_last_24h"] = sum(
                1
                for p in entries
                if datetime.now(timezone.utc).timestamp() - p.stat().st_mtime < 86400
            )
        except Exception as exc:
            result["dispatch_failure_read_error"] = f"{type(exc).__name__}: {exc}"
    else:
        result["dispatch_failure_total"] = 0
    result["dispatch_failure_dir"] = str(failure_dir)
    result["recent_dispatch_failures"] = failures

    # Label gate (bootstrap mode / canary lane): report whether the automatic
    # issue/PR pipelines are currently restricted to a single label, so
    # "nothing is being reviewed" reads as an active, deliberate posture
    # rather than a broken dispatcher. Read directly from the env var
    # swarm_dispatch.DispatchConfig also reads (ATELES_SWARM_REQUIRE_LABEL) —
    # this MCP does not import swarm_dispatch, so the env var is the single
    # source rather than a second copy of the default.
    require_label = os.environ.get("ATELES_SWARM_REQUIRE_LABEL", "").strip()
    result["label_gate_active"] = bool(require_label)
    result["label_gate_label"] = require_label or None

    running = result.get("running")
    if running is True:
        health = "dispatcher is loaded and running"
    elif running is False:
        health = "dispatcher is NOT running — nothing will be dispatched"
    else:
        health = "dispatcher liveness unknown (not launchd-managed on this host)"
    recent_failures = result.get("dispatch_failures_last_24h")
    if recent_failures:
        health += f"; {recent_failures} dispatch failure(s) logged in the last 24h"
    if require_label:
        health += (
            f"; label gate ACTIVE — automatic issue/PR pipelines run only for "
            f"work labelled {require_label!r} (operator overrides /swarm-run "
            "and /confirm-gates-clear still work regardless of label)"
        )
    result["interpretation"] = health
    return result



# ── Swarm watch: per-task timeline and change feed (read-only) ───────────────
#
# ateles#1275, slice 1. A session that starts a harness subagent gets a handle,
# a completion notice, readable output, and a way to follow up. A session that
# hands work to the swarm got none of these: the only way to learn what became
# of a task was to re-read the entity by hand. These two tools are the first
# half of that parity, and they are READ-ONLY like the observability tools
# above — nothing here writes, so nothing here needs authority.
#
#   get_task_timeline(task_entity_id)  one task's history, merged and
#                                      time-ordered from every record the swarm
#                                      writes today, each entry carrying its
#                                      source and timestamp
#   watch_swarm(cursor, task_ids, ...) a bounded long-poll: what changed since
#                                      the cursor for the given tasks (and,
#                                      optionally, every checkpoint), plus a new
#                                      cursor
#
# `watch.py` next to this file is the same watch code as a blocking CLI, so a
# Claude Code session can run it in the background and be told when it exits.
#
# What the record can and cannot show (measured 2026-09-25, design comment on
# ateles#1275). Every response states which sources it joined and names what it
# could not see under `gaps`, so an absence is never mistaken for a fact:
#
#   * Current runner events have one entity per event and a task id in their
#     snapshot, so a filtered entity query reads them directly. Older events
#     were observations of shared entities and still need a bounded scan.
#   * A runner's start and end carry no common id; they pair by agent and time.
#   * A runner's output is a host-local file, and a timed-out run keeps none.
#   * Most issue and PR runs carry no task reference at all, so PR and review
#     events join only when the task is related to an issue or pull_request
#     entity.
#
# Reads fail CLOSED: a failed read of the task itself is an `error`, never an
# empty timeline; a failed read of a secondary source is listed under
# `sources` with status "error" and named in `gaps`. A record of the wrong
# shape is a failed read too (see `_fields_problem` and its neighbours).

#: How far around a task's own history to scan shared runner events, at most.
TIMELINE_WINDOW_HOURS = float(os.environ.get("ATELES_TIMELINE_WINDOW_HOURS", "72"))
#: Upper bound on harness_event observations read for one timeline. The window
#: is scanned newest-first, so what a cap cuts off is the OLDEST part of it.
TIMELINE_MAX_SCAN = int(os.environ.get("ATELES_TIMELINE_MAX_SCAN", "2000"))
#: A runner start with no end, older than this, is reported as not live: the
#: runner's own timeout (1800 s by default) has passed and the end was lost.
RUNNER_LIVE_SECONDS = float(os.environ.get("ATELES_RUNNER_LIVE_SECONDS", "2100"))

_OBS_PAGE = 500
_TASK_HARNESS_PAGE = 100
_TASK_HARNESS_MAX = 2000
_ENTITY_OBS_PAGE = 200
_WINDOW_LEAD_SECONDS = 60
_WINDOW_TAIL_SECONDS = 300
# Observations that land between the count and the scan shift every offset by
# one; start this many rows early so none of the window is skipped.
_SCAN_OFFSET_MARGIN = 25
_TIMELINE_VALUE_CHARS = 240

WATCH_MAX_WAIT_SECONDS = 45
WATCH_POLL_SECONDS = float(os.environ.get("ATELES_WATCH_POLL_SECONDS", "5"))
WATCH_MAX_TASKS = 10
# The cursor re-reads this many seconds behind its own high-water mark and
# drops what it has already seen by observation id. Streams are read one after
# another, so a row written to an earlier stream while a later one was being
# read must not fall behind the cursor.
_CURSOR_OVERLAP_SECONDS = 30
_CURSOR_MAX_SEEN = 300
#: Oldest cursor a poll will resume from. A cursor far in the past makes the
#: first poll re-read up to the scan caps and issue one GET per checkpoint it
#: meets — hundreds of reads in one call against a hosted instance that has
#: fallen over under bulk reads before. A watch that old is a new watch.
WATCH_MAX_CURSOR_AGE_HOURS = float(os.environ.get("ATELES_WATCH_MAX_CURSOR_AGE_HOURS", str(24 * 7)))
_CURSOR_PREFIX = "w1."

# Injectable so tests can drive the long-poll without real waiting.
_watch_sleep = time.sleep
_watch_clock = time.monotonic
_watch_now = lambda: datetime.now(timezone.utc)  # noqa: E731 — wall clock, for cursor age

_TASK_ID_RE = re.compile(r"^ent_[A-Za-z0-9]{8,64}$")
# Apis writes task status as `taskstatus-<handler>-<task>-<status>-<trigger>`
# (lib/daemon_runtime/task_lifecycle), and the reason/result companions alike.
_IDEM_HANDLER_RE = re.compile(r"^task(?:status|reason|result)-([a-z0-9_]+)-")

_TASK_FIELD_KINDS = {
    "status": "status",
    "blocked_reason": "reason",
    "result": "result",
    "assigned_to": "assignment",
}
_CREATE_MARKER_FIELDS = ("title", "description")

#: The task fields these tools report. An allowlist, not a denylist: a task
#: observation can carry any field an agent or operator wrote, and the task
#: schema itself declares payment-, contact- and email-shaped ones (amount,
#: currency, payment_method, beneficiary_name, contact_entity_id,
#: linked_email_*), plus free text (description, notes, details, summary,
#: context) that can hold anything. Only lifecycle, ownership, scheduling and
#: routing fields are reported; every other field is withheld, value AND name.
_TASK_REPORTED_FIELDS = frozenset(
    {
        # lifecycle
        "status",
        "blocked_reason",
        "result",
        "phase",
        "attempt_count",
        "action_type",
        "confidence",
        # ownership
        "assigned_to",
        "owner",
        "executor",
        # what it is
        "title",
        "priority",
        "urgency",
        "domain",
        "area",
        "component",
        "parent_task_id",
        # scheduling and timestamps
        "due_date",
        "start_date",
        "created_at",
        "updated_at",
        "updated_date",
        "completed_at",
        "completed_date",
        # what it touches in the repos
        "repository",
        "repository_name",
        "repo",
        "issue_number",
        "pr_number",
        "run_id",
    }
)
_WITHHELD_FIELDS_GAP = (
    "only task lifecycle, ownership, scheduling and routing fields are reported; "
    "changes to any other task field (free text, payment, contact or email fields) are withheld"
)


def _lifecycle():
    """The task status vocabulary, from its one definition.

    Imported rather than copied: two copies of the terminal set are how
    finished tasks kept being re-dispatched (ateles#1038, #1039).
    """
    from lib.daemon_runtime import task_lifecycle

    return task_lifecycle


def _status_view(raw: Any) -> dict:
    tl = _lifecycle()
    raw_s = str(raw or "").strip()
    normalized = tl.normalize(raw_s) if raw_s else None
    known = {s.value for s in tl.TaskStatus}
    return {
        "status": raw_s or None,
        "status_normalized": normalized,
        # Live tasks carry `ready` and `in_progress`, which the lifecycle does
        # not declare. Say so rather than guess what they mean.
        "status_known": bool(normalized) and normalized in known,
        "terminal": tl.is_terminal(raw_s),
    }


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _clip(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _TIMELINE_VALUE_CHARS:
        return value[: _TIMELINE_VALUE_CHARS - 1] + "…"
    return value


def _truthy(value: Any) -> bool:
    return value is True or str(value).strip().lower() in {"true", "1", "yes"}


def _observation_actor(obs: dict) -> str | None:
    """Who wrote an observation, as far as the record says."""
    fields = obs.get("fields") or {}
    sub = fields.get("agent_sub")
    if sub:
        return str(sub).split("@")[0]
    match = _IDEM_HANDLER_RE.match(str(obs.get("idempotency_key") or ""))
    if match:
        return match.group(1)
    prov = obs.get("provenance")
    if isinstance(prov, dict):
        if prov.get("agent_sub"):
            return str(prov["agent_sub"]).split("@")[0]
        if prov.get("client_name"):
            return f"client:{prov['client_name']}"
    if fields.get("handler"):
        return str(fields["handler"])
    return None


def _obs_query(body: dict) -> dict | None:
    return _post("/observations/query", body)


def _read_error(what: str) -> str:
    return f"{what}: {_describe_transport_error() or 'request failed'}"


#: How many rows a SHORT final page of a window scan may hold beyond the page's `total`.
#: The server counts, then reads the page in a separate statement, and a busy event type
#: gains rows between the two, so the last page of a newest-first scan can carry a handful
#: more rows than `total` allows. That is a race at the end of the read, not a malformed
#: page; a larger shortfall, or one on a full page, is still a failed read.
_SCAN_COUNT_DRIFT = 50


def _observation_page_problem(
    data: Any, offset: int, limit: int, allow_drift: int = 0
) -> str | None:
    """The field that makes an observation page unreadable; None when it is sound.

    Applies the page rule stated above `_checkpoint_page_problem` (a and c to
    j) to an observation page read at *offset* with *limit*. `total`, `offset`
    and `next_cursor` are optional here: a page with none of them is still
    accepted, and the rules that compare one of them apply only when it is
    present. Callers treat a short page as the end of the read, so a short page
    claiming more rows would end it early and report an incomplete read as
    complete; anything malformed is a failed read, never an empty or final
    batch.
    """
    if not isinstance(data, dict):
        return "response"
    batch = data.get("observations")
    if not isinstance(batch, list) or any(not isinstance(o, dict) for o in batch):
        return "observations"
    ids = [o["id"] for o in batch if isinstance(o.get("id"), str)]
    if len(set(ids)) != len(ids):
        return "observations (duplicate id)"
    rows = len(batch)
    if rows > limit:
        return "observations (more rows than the limit)"
    total = data.get("total") if "total" in data else None
    if "total" in data:
        if not _is_count(total):
            return "total"
        if total < offset + rows:
            drift = offset + rows - total
            if not (allow_drift and rows < limit and drift <= allow_drift):
                return "total (smaller than the rows returned)"
        if rows < limit and total > offset + rows:
            return "observations (short page while total reports more)"
    next_cursor = data.get("next_cursor")
    if next_cursor is not None and not isinstance(next_cursor, str):
        return "next_cursor (not a string)"
    if rows < limit and next_cursor is not None:
        return "next_cursor (present on a short page)"
    if next_cursor is not None and total is not None and offset + rows >= total:
        return "next_cursor (present when total says the read ended)"
    if "offset" in data and data["offset"] is not None and (
        not _is_count(data["offset"]) or data["offset"] != offset
    ):
        return f"offset (not the requested {offset})"
    return None


_REPEATED_ACROSS_PAGES = "observations (id repeated across pages)"


def _repeats_seen_id(batch: list[dict], seen: set[str]) -> bool:
    """Whether *batch* repeats a row id seen on an earlier page; records its ids."""
    ids = {o["id"] for o in batch if isinstance(o.get("id"), str)}
    if ids & seen:
        return True
    seen.update(ids)
    return False


def _observation_read_ends(data: dict, offset: int, limit: int) -> bool:
    """Whether the sound page read at *offset* with *limit* ends the read.

    The one place an observation reader decides it has read everything; call it
    only after `_observation_page_problem` has passed. With `total`, the read
    ends exactly when `offset + len(observations) >= total`. Without it, the
    read ends only on a short page (fewer rows than *limit*) that carries no
    `next_cursor`. Rule (i) of the page rule guarantees it is never reached with
    a `total` and a `next_cursor` that contradict each other.
    """
    batch = data["observations"]
    total = data.get("total")
    if total is not None:
        return offset + len(batch) >= total
    return len(batch) < limit and data.get("next_cursor") is None


_PARTICIPATION_UNREAD_GAP = (
    "participation records could not be read; this task's gate steps may be missing"
)
_ESCALATION_UNREAD_GAP = (
    "escalations could not be read; an escalation about this task may be missing"
)


def _malformed_error(what: str, field: str) -> str:
    return f"{what}: malformed response ({field})"


# A page check vouches for each record's envelope, not for what is inside it.
# The timeline also converts snapshot and observation fields: it hashes, parses
# and stringifies them. A record whose field has the wrong shape must make its
# source a read error with a gap, never raise out of the tool and never be
# dropped or misread in silence. Each check below names every field its source
# converts; a field that is absent is not malformed.
_SCALAR_TYPES = (str, int, float, bool, type(None))

_HARNESS_SCALAR_FIELDS = (
    "task_entity_id", "event_type", "tool_name", "agent_sub", "success",
    "output_summary", "provider", "duration_ms", "subject_ref", "summary", "handler",
)
_HARNESS_TIME_FIELDS = ("event_at", "occurred_at")
_TASK_OBS_SCALAR_FIELDS = ("status", "agent_sub", "handler")
_CHECKPOINT_SCALAR_FIELDS = (
    "status", "checkpoint_name", "reason", "blast_radius", "resolved_dispatched",
    "agent_sub", "handler",
)
_PARTICIPATION_SCALAR_FIELDS = ("gate_name", "status", "agent")
_PARTICIPATION_TIME_FIELDS = ("dispatched_at", "satisfied_at", "skipped_at")
_ESCALATION_SCALAR_FIELDS = ("title", "source_agent")
_TASK_SCALAR_FIELDS = ("status", "title", "assigned_to", "priority", "result", "blocked_reason")


def _fields_problem(
    fields: Any, scalars: tuple[str, ...] = (), times: tuple[str, ...] = (), where: str = "fields"
) -> str | None:
    """The field of *fields* the timeline cannot convert; None when all convert."""
    if not isinstance(fields, dict):
        return f"{where} (not an object)"
    for name in scalars + times:
        if not isinstance(fields.get(name), _SCALAR_TYPES):
            return f"{where}.{name} (not a scalar)"
    for name in times:
        value = fields.get(name)
        if value not in (None, "") and _parse_ts(value) is None:
            return f"{where}.{name} (not a timestamp)"
    return None


def _snapshot_problem(entity: Any) -> str | None:
    """Whether `_snapshot_of` can read *entity*: an object whose snapshot, if any, is one."""
    if not isinstance(entity, dict):
        return "entity (not an object)"
    snapshot = entity.get("snapshot")
    if snapshot is None:
        return None
    if not isinstance(snapshot, dict):
        return "snapshot (not an object)"
    inner = snapshot.get("snapshot")
    if inner is not None and not isinstance(inner, dict):
        return "snapshot.snapshot (not an object)"
    return None


def _entity_problem(
    entity: Any,
    scalars: tuple[str, ...] = (),
    times: tuple[str, ...] = (),
    envelope_times: tuple[str, ...] = (),
) -> str | None:
    """Snapshot shape, then each converted snapshot field, then envelope timestamps."""
    problem = _snapshot_problem(entity)
    if problem:
        return problem
    problem = _fields_problem(_snapshot_of(entity), scalars, times, where="snapshot")
    if problem:
        return problem
    return _fields_problem(entity, (), envelope_times, where="entity")


def _observation_problem(
    obs: dict, scalars: tuple[str, ...] = (), times: tuple[str, ...] = ()
) -> str | None:
    """An observation the timeline cannot convert. `observed_at` must be a timestamp:
    it places the row in time, and a row with none would be dropped or misplaced."""
    problem = _fields_problem(obs, ("id", "entity_id", "idempotency_key"), where="observation")
    if problem:
        return problem
    if not isinstance(obs.get("observed_at"), str) or _parse_ts(obs["observed_at"]) is None:
        return "observation.observed_at (missing or not a timestamp)"
    fields = obs.get("fields")
    return _fields_problem({} if fields is None else fields, scalars, times)


def _relationships_problem(rels: Any) -> str | None:
    """The part of a relationships answer the timeline cannot read; None when sound."""
    if not isinstance(rels, dict):
        return "response (not an object)"
    relationships = rels.get("relationships")
    if relationships is not None and not isinstance(relationships, list):
        return "relationships (not a list)"
    related = rels.get("related_entities")
    if related is not None and not isinstance(related, dict):
        return "related_entities (not an object)"
    for i, rel in enumerate(relationships or []):
        problem = _fields_problem(
            rel,
            (
                "relationship_type", "source_entity_id", "target_entity_id",
                "source_entity_type", "target_entity_type",
            ),
            where=f"relationships[{i}]",
        )
        if problem:
            return problem
    for entity_id, entity in (related or {}).items():
        problem = _entity_problem(entity) if entity is not None else None
        if problem:
            return f"related_entities[{entity_id}].{problem}"
    return None


def _harness_observation_problem(obs: dict) -> str | None:
    return _observation_problem(obs, _HARNESS_SCALAR_FIELDS, _HARNESS_TIME_FIELDS)


def _task_observation_problem(obs: dict) -> str | None:
    return _observation_problem(obs, _TASK_OBS_SCALAR_FIELDS)


def _checkpoint_observation_problem(obs: dict) -> str | None:
    return _observation_problem(obs, _CHECKPOINT_SCALAR_FIELDS)


def _observations_of(
    entity_id: str, *, since: str | None = None, max_rows: int = 1000, row_problem=None
) -> tuple[list[dict] | None, str | None, bool]:
    """Observations of one entity. Returns (rows, error, truncated).

    *row_problem*, when given, judges each row; a row it rejects fails the read.
    """
    rows: list[dict] = []
    seen: set[str] = set()
    offset = 0
    while True:
        body: dict[str, Any] = {
            "entity_id": entity_id,
            "limit": _ENTITY_OBS_PAGE,
            "offset": offset,
        }
        if since:
            body["created_since"] = since
        data = _obs_query(body)
        if data is None:
            return None, _read_error(f"observations of {entity_id}"), False
        problem = _observation_page_problem(data, offset, _ENTITY_OBS_PAGE)
        if problem:
            return None, _malformed_error(f"observations of {entity_id}", problem), False
        batch = data["observations"]
        if _repeats_seen_id(batch, seen):
            return (
                None,
                _malformed_error(f"observations of {entity_id}", _REPEATED_ACROSS_PAGES),
                False,
            )
        if row_problem:
            for obs in batch:
                problem = row_problem(obs)
                if problem:
                    return None, _malformed_error(f"observation {obs.get('id')} of {entity_id}", problem), False
        rows.extend(batch)
        ended = _observation_read_ends(data, offset, _ENTITY_OBS_PAGE)
        offset += len(batch)
        if ended:
            return rows, None, False
        if len(rows) >= max_rows:
            return rows, None, True


def _obs_count(entity_type: str, since: str) -> int | None:
    data = _obs_query({"entity_type": entity_type, "created_since": since, "limit": 1})
    if data is None or _observation_page_problem(data, 0, 1):
        return None
    total = data.get("total")
    return total if _is_count(total) else None


def _scan_type_window(
    entity_type: str, start: datetime, end: datetime, max_scan: int, row_problem=None
) -> dict:
    """Every observation of *entity_type* with start <= observed_at <= end.

    `/observations/query` has a lower time bound and no upper one, and returns
    newest first. So count what is newer than `end`, skip that many rows, and
    read forward from there to the start of the window. That reads the window
    and not the days of traffic after it.

    A row whose `observed_at` is not a timestamp cannot be placed in or out of
    the window, so it fails the read rather than being dropped. *row_problem*,
    when given, judges each row inside the window the same way.
    """
    start_iso = _iso(start)
    n_start = _obs_count(entity_type, start_iso)
    if n_start is None:
        return {"rows": [], "error": _read_error(f"{entity_type} count since {start_iso}")}
    n_end = _obs_count(entity_type, _iso(end))
    if n_end is None:
        return {"rows": [], "error": _read_error(f"{entity_type} count since {_iso(end)}")}
    offset = max(0, n_end - _SCAN_OFFSET_MARGIN)
    rows: list[dict] = []
    seen: set[str] = set()
    scanned = 0
    complete = False
    while scanned < max_scan:
        limit = min(_OBS_PAGE, max_scan - scanned)
        data = _obs_query(
            {
                "entity_type": entity_type,
                "created_since": start_iso,
                "offset": offset,
                "limit": limit,
            }
        )
        if data is None:
            return {
                "rows": rows,
                "error": _read_error(f"{entity_type} scan at offset {offset}"),
            }
        problem = _observation_page_problem(data, offset, limit, _SCAN_COUNT_DRIFT)
        if problem:
            return {
                "rows": rows,
                "error": _malformed_error(f"{entity_type} scan at offset {offset}", problem),
            }
        batch = data["observations"]
        if _repeats_seen_id(batch, seen):
            return {
                "rows": rows,
                "error": _malformed_error(
                    f"{entity_type} scan at offset {offset}", _REPEATED_ACROSS_PAGES
                ),
            }
        ended = _observation_read_ends(data, offset, limit)
        page_offset = offset
        scanned += len(batch)
        offset += len(batch)
        for obs in batch:
            observed = obs.get("observed_at")
            at = _parse_ts(observed) if isinstance(observed, str) else None
            problem = (
                "observation.observed_at (missing or not a timestamp)" if at is None
                else row_problem(obs) if row_problem and start <= at <= end
                else None
            )
            if problem:
                return {
                    "rows": rows,
                    "error": _malformed_error(
                        f"{entity_type} observation {obs.get('id')} at offset {page_offset}", problem
                    ),
                }
            if start <= at <= end:
                rows.append(obs)
        if ended:
            complete = True
            break
    return {
        "rows": rows,
        "error": None,
        "in_window": max(0, n_start - n_end),
        "scanned": scanned,
        "complete": complete,
    }


def _task_harness_events(task_id: str) -> tuple[list[dict] | None, str | None]:
    """Read the current per-event harness entities for a task, page by page."""
    rows: list[dict] = []
    seen: set[str] = set()
    filters = {"task_entity_id": {"op": "eq", "value": task_id}}
    expected_total: int | None = None
    for offset in range(0, _TASK_HARNESS_MAX, _TASK_HARNESS_PAGE):
        page = _retrieve_page(
            "harness_event", snapshot_filters=filters,
            limit=_TASK_HARNESS_PAGE, offset=offset,
        )
        if page is None:
            return None, _read_error(f"harness_event entities for {task_id} at offset {offset}")
        problem = _checkpoint_page_problem(page, offset, _TASK_HARNESS_PAGE)
        if problem:
            return None, _malformed_error(f"harness_event entities at offset {offset}", problem)
        if expected_total is not None and page["total"] != expected_total:
            return None, "harness_event entities: total changed during paging"
        expected_total = page["total"]
        batch = page["entities"]
        for entity in batch:
            entity_id = entity.get("entity_id") or entity.get("id")
            if entity_id in seen:
                return None, "harness_event entities: id repeated across pages"
            seen.add(entity_id)
            problem = _entity_problem(
                entity, _HARNESS_SCALAR_FIELDS, _HARNESS_TIME_FIELDS, ("last_observation_at",)
            ) or _fields_problem(entity, ("last_observation_id",), where="entity")
            if problem:
                return None, _malformed_error(f"harness_event entity {entity_id}", problem)
            fields = _snapshot_of(entity)
            if fields.get("task_entity_id") != task_id:
                return None, f"harness_event entity {entity_id}: task filter mismatch"
            rows.append({
                "id": entity.get("last_observation_id"),
                "entity_id": entity_id,
                "entity_type": "harness_event",
                "observed_at": entity.get("last_observation_at") or fields.get("event_at"),
                "fields": fields,
            })
        if offset + len(batch) >= page["total"]:
            return rows, None
    return None, f"harness_event entities for {task_id}: more than {_TASK_HARNESS_MAX} rows"


def _runner_entry(obs: dict) -> dict:
    fields = obs.get("fields") or {}
    tool = str(fields.get("tool_name") or "")
    provider, _, agent = tool.partition(":")
    agent = agent or (str(fields.get("agent_sub") or "").split("@")[0] or None)
    at = _parse_ts(fields.get("event_at")) or _parse_ts(obs.get("observed_at"))
    success = str(fields.get("success") or "").strip().lower()
    entry: dict[str, Any] = {
        "at": _iso(at) if at else obs.get("observed_at"),
        "agent": agent,
        "provider": fields.get("provider") or provider or None,
        "by": agent,
        "source": {
            "type": "harness_event",
            "entity_id": obs.get("entity_id"),
            "observation_id": obs.get("id"),
        },
    }
    if success == "partial":
        entry.update(kind="runner_started", value=tool or None)
    else:
        summary = fields.get("output_summary")
        if success == "true":
            outcome = "ok"
        elif "timeout" in str(summary or "").lower():
            outcome = "timeout"
        else:
            outcome = "failed"
        entry.update(
            kind="runner_ended",
            value=_clip(summary) if summary else f"success={success or 'unknown'}",
            outcome=outcome,
            duration_ms=fields.get("duration_ms"),
        )
    return entry


def _is_runner_event(obs: dict, task_ids: set[str]) -> bool:
    fields = obs.get("fields") or {}
    return (
        str(fields.get("event_type") or "") == "subprocess"
        and str(fields.get("task_entity_id") or "") in task_ids
    )


def _task_obs_entries(
    observations: list[dict], task_id: str, *, detect_create: bool = True
) -> list[dict]:
    """Timeline entries from a task's own observations."""
    ordered = sorted(observations, key=lambda o: str(o.get("observed_at") or ""))
    entries: list[dict] = []
    for index, obs in enumerate(ordered):
        fields = obs.get("fields") or {}
        base = {
            "at": obs.get("observed_at"),
            "by": _observation_actor(obs),
            "source": {
                "type": "task",
                "entity_id": task_id,
                "observation_id": obs.get("id"),
            },
        }
        is_create = detect_create and index == 0 and any(f in fields for f in _CREATE_MARKER_FIELDS)
        if is_create:
            entries.append({**base, "kind": "created", "value": fields.get("status")})
            continue
        for name, value in fields.items():
            if name not in _TASK_REPORTED_FIELDS:
                continue
            kind = _TASK_FIELD_KINDS.get(name, "field")
            entry = {**base, "kind": kind, "value": _clip(value)}
            if kind == "field":
                entry["field"] = name
            if kind == "reason" and value in ("", None):
                entry["value"] = "(cleared)"
            if kind == "status":
                entry.update(
                    status_normalized=_status_view(value)["status_normalized"],
                )
            entries.append(entry)
    return entries


def _checkpoint_entries(checkpoint_id: str, observations: list[dict]) -> list[dict]:
    entries: list[dict] = []
    for obs in sorted(observations, key=lambda o: str(o.get("observed_at") or "")):
        fields = obs.get("fields") or {}
        base = {
            "at": obs.get("observed_at"),
            "by": _observation_actor(obs),
            "checkpoint_id": checkpoint_id,
            "source": {
                "type": "checkpoint_brief",
                "entity_id": checkpoint_id,
                "observation_id": obs.get("id"),
            },
        }
        status = str(fields.get("status") or "").strip().lower()
        if "task_entity_id" in fields or "checkpoint_name" in fields:
            entries.append(
                {
                    **base,
                    "kind": "checkpoint_raised",
                    "value": _clip(
                        f"{fields.get('checkpoint_name') or 'checkpoint'}: "
                        f"{fields.get('reason') or ''}".strip()
                    ),
                    "blast_radius": fields.get("blast_radius"),
                }
            )
        elif status in ("approved", "rejected"):
            entries.append({**base, "kind": "checkpoint_resolved", "value": status})
        elif status:
            entries.append({**base, "kind": "checkpoint_status", "value": status})
        if "resolved_dispatched" in fields and _truthy(fields.get("resolved_dispatched")):
            entries.append({**base, "kind": "checkpoint_released", "value": "resolved_dispatched"})
    return entries


def _subject_ref(snap: dict) -> str | None:
    repo = str(snap.get("repo") or snap.get("repository") or "").strip()
    number = None
    for key in ("pr_number", "issue_number", "github_number", "number"):
        if snap.get(key) not in (None, ""):
            number = snap.get(key)
            break
    if repo and "/" in repo and number is not None and str(number).isdigit():
        return f"{repo}#{number}"
    return None


def _history_time(entry: dict) -> str | None:
    for key in ("at", "timestamp", "ts", "changed_at", "time"):
        if entry.get(key):
            return str(entry[key])
    return None


class _TimelineBuilder:
    """Accumulates one task's timeline, source by source.

    Each `join_*` method reads one record, appends its entries to `timeline`,
    and records under `sources` whether it joined, found nothing, could not be
    joined, or failed — so the response can never present a failed read as an
    absence.
    """

    def __init__(self, task_id: str, task: dict, window_hours: float | None):
        self.task_id = task_id
        self.task = task
        self.snap = _snapshot_of(task)
        self.status = _status_view(self.snap.get("status"))
        self.now = datetime.now(timezone.utc)
        hours = float(window_hours) if window_hours else TIMELINE_WINDOW_HOURS
        self.hours = max(1.0, min(hours, 24 * 14))
        self.timeline: list[dict] = []
        self.sources: list[dict] = []
        self.gaps: list[str] = []
        self.related: list[dict] = []
        self.refs: dict[str, dict] = {}
        self.refs_known = True
        self.rel_checkpoint_ids: set[str] = set()
        self.checkpoints: list[dict] = []
        self.runner_entries: list[dict] = []
        self.github_rows: list[dict] = []
        self.steps: list[dict] = []
        self.window: dict[str, Any] = {}

    def source(self, name: str, status: str, count: int | None = None, detail: str | None = None) -> None:
        row: dict[str, Any] = {"source": name, "status": status}
        if count is not None:
            row["count"] = count
        if detail:
            row["detail"] = detail
        self.sources.append(row)

    @property
    def subject_refs(self) -> set[str]:
        refs = {r["ref"] for r in self.refs.values() if r.get("ref")}
        own = _subject_ref(self.snap)
        if own:
            refs.add(own)
        return refs

    def join_task_observations(self, observations: list[dict], truncated: bool) -> None:
        self.timeline.extend(_task_obs_entries(observations, self.task_id))
        self.source("task observations", "joined", len(observations))
        if truncated:
            self.gaps.append("the task has more observations than were read; the oldest are missing")

    def join_relationships(self) -> None:
        rels = _get(f"/entities/{self.task_id}/relationships?expand_entities=true")
        problem = None if rels is None else _relationships_problem(rels)
        if rels is None or problem:
            self.refs_known = False
            detail = (
                _read_error("relationships") if rels is None
                else _malformed_error("relationships", problem)
            )
            self.source("relationships", "error", detail=detail)
            self.gaps.append("relationships could not be read, so issue and PR refs are unknown")
            return
        related_entities = rels.get("related_entities") or {}
        for rel in rels.get("relationships") or []:
            outgoing = rel.get("source_entity_id") == self.task_id
            other = rel.get("target_entity_id") if outgoing else rel.get("source_entity_id")
            other_ent = related_entities.get(other) or {}
            other_type = (
                rel.get("target_entity_type") if outgoing else rel.get("source_entity_type")
            ) or other_ent.get("entity_type")
            self.related.append(
                {
                    "relationship": rel.get("relationship_type"),
                    "direction": "outgoing" if outgoing else "incoming",
                    "entity_id": other,
                    "entity_type": other_type,
                }
            )
            if other_type == "checkpoint_brief":
                self.rel_checkpoint_ids.add(other)
            if other_type in ("issue", "pull_request"):
                osnap = _snapshot_of(other_ent) if other_ent else {}
                self.refs[other] = {
                    "entity_id": other,
                    "kind": other_type,
                    "ref": _subject_ref(osnap),
                    "snapshot": osnap,
                }
        self.source("relationships", "joined", len(self.related))

    def join_checkpoints(self) -> None:
        page = _retrieve_page(
            "checkpoint_brief",
            snapshot_filters={"task_entity_id": {"op": "eq", "value": self.task_id}},
            limit=50,
        )
        if page is None:
            self.source("checkpoint_brief", "error", detail=_read_error("checkpoint_brief"))
            self.gaps.append("checkpoints could not be read; an open checkpoint may be holding this task")
            return
        malformed, partial = _filtered_read_problem(page, "this task's checkpoints", 50)
        if malformed:
            self.source(
                "checkpoint_brief", "error", detail=f"malformed checkpoint page: {malformed}"
            )
            self.gaps.append("checkpoints could not be read; an open checkpoint may be holding this task")
            return
        if partial:
            self.gaps.append(f"{partial}; an unread checkpoint may be holding this task")
        errors = 0
        entities = []
        for ent in page["entities"]:
            cid = ent.get("entity_id") or ent.get("id")
            problem = _entity_problem(ent, _CHECKPOINT_SCALAR_FIELDS)
            if problem:
                errors += 1
                self.gaps.append(
                    f"checkpoint {cid} could not be read ({_malformed_error('checkpoint_brief', problem)}); "
                    "it may be holding this task"
                )
                continue
            entities.append(ent)
        listed = {e.get("entity_id") or e.get("id") for e in page["entities"]}
        # A checkpoint linked by edge but missing its task_entity_id field.
        for cid in sorted(self.rel_checkpoint_ids - listed):
            ent = _get(f"/entities/{cid}")
            problem = (
                _read_error(f"checkpoint {cid}") if ent is None
                else _entity_problem(ent, _CHECKPOINT_SCALAR_FIELDS)
            )
            if problem:
                errors += 1
                self.gaps.append(
                    f"checkpoint {cid} could not be read ({problem}); it may be holding this task"
                )
                continue
            entities.append(ent)
        for ent in entities:
            cid = ent.get("entity_id") or ent.get("id") or ""
            csnap = _snapshot_of(ent)
            cobs, cerr, _ = _observations_of(
                cid, max_rows=200, row_problem=_checkpoint_observation_problem
            )
            if cobs is None:
                errors += 1
                self.gaps.append(f"checkpoint {cid} history could not be read ({cerr})")
                cobs = []
            entries = _checkpoint_entries(cid, cobs)
            self.timeline.extend(entries)
            self.checkpoints.append(
                {
                    "checkpoint_id": cid,
                    "status": csnap.get("status"),
                    "resolved_dispatched": _truthy(csnap.get("resolved_dispatched")),
                    "blast_radius": csnap.get("blast_radius"),
                    "reason": _clip(csnap.get("reason")),
                    "raised_at": next(
                        (e["at"] for e in entries if e["kind"] == "checkpoint_raised"), None
                    ),
                }
            )
        status = "error" if errors else ("joined" if self.checkpoints else "none_found")
        if partial and not errors:
            status = "partial"
        self.source("checkpoint_brief", status, len(self.checkpoints), detail=partial)

    def _scan_bounds(self) -> tuple[datetime, datetime] | None:
        created = _parse_ts(self.task.get("created_at")) or (
            _parse_ts(self.timeline[0]["at"]) if self.timeline else None
        )
        if created is None:
            return None
        last = _parse_ts(self.task.get("last_observation_at"))
        start = created - timedelta(seconds=_WINDOW_LEAD_SECONDS)
        # A task that is still moving may have a runner that started after its
        # last status write, so scan up to now. A settled task's runner events
        # precede its last write by seconds.
        settled = self.status["terminal"] or self.status["status_normalized"] in ("failed", "blocked")
        end = (
            min(self.now, (last or self.now) + timedelta(seconds=_WINDOW_TAIL_SECONDS))
            if settled
            else self.now
        )
        if end - start > timedelta(hours=self.hours):
            start = end - timedelta(hours=self.hours)
            self.gaps.append(
                f"runner events were looked for only from {_iso(start)} "
                f"(the last {self.hours:g} h of the task's history); earlier ones were not scanned"
            )
        return start, end

    def join_harness_events(self) -> None:
        current_rows, current_error = _task_harness_events(self.task_id)
        if current_error:
            self.source("harness_event entities", "error", detail=current_error)
            self.gaps.append("task-linked runner events could not be read; run history may be incomplete")
            current_rows = []
        elif len(current_rows) > _TASK_HARNESS_PAGE:
            self.gaps.append(
                "task-linked runner events crossed offset pages while the record could change; "
                "a fresh timeline read is needed to confirm completeness"
            )
        bounds = self._scan_bounds()
        if bounds is None:
            self.source("harness_event", "not_joinable", detail="task has no timestamps")
            scan = {"rows": [], "error": None}
        else:
            start, end = bounds
            scan = _scan_type_window(
                "harness_event", start, end, TIMELINE_MAX_SCAN, _harness_observation_problem
            )
            self.window = {
                "start": _iso(start),
                "end": _iso(end),
                "harness_event_observations_in_window": scan.get("in_window"),
                "scanned": scan.get("scanned"),
                "complete": bool(scan.get("complete")) and not scan.get("error"),
            }
            if scan.get("error"):
                self.source("harness_event", "error", detail=scan["error"])
                self.gaps.append("legacy runner events could not be read; older run history may be incomplete")
            elif not scan.get("complete"):
                self.gaps.append(
                    f"the window holds {scan.get('in_window')} harness_event observations and "
                    f"only the newest {scan.get('scanned')} were scanned; older runner events "
                    "in the window were not looked at"
                )
        refs = self.subject_refs
        runner_rows = []
        current_keys = {
            (row["entity_id"], (row.get("fields") or {}).get("event_at"))
            for row in current_rows
        }
        for obs in current_rows:
            if _is_runner_event(obs, {self.task_id}):
                runner_rows.append(obs)
        for obs in scan["rows"]:
            if (obs.get("entity_id"), (obs.get("fields") or {}).get("event_at")) in current_keys:
                continue
            if _is_runner_event(obs, {self.task_id}):
                runner_rows.append(obs)
            elif refs and str((obs.get("fields") or {}).get("subject_ref") or "") in refs:
                self.github_rows.append(obs)
        self.runner_entries = [_runner_entry(o) for o in runner_rows]
        self.runner_entries.sort(key=lambda entry: str(entry.get("at") or ""))
        self.timeline.extend(self.runner_entries)
        self.source(
            "harness_event runner events",
            "joined" if runner_rows else (
                "error" if current_error and (scan.get("error") or bounds is None) else "none_found"
            ),
            len(runner_rows),
            "current task-filtered entities plus legacy observations in the scanned window",
        )

    def join_github_events(self) -> None:
        refs = self.subject_refs
        if not refs:
            if not self.refs_known:
                self.source("PR and review events", "error", detail="relationships unreadable")
                return
            self.source(
                "PR and review events",
                "not_joinable",
                detail="the task is related to no issue or pull_request entity and names no repo#number",
            )
            self.gaps.append(
                "no issue or pull request is linked to this task, so PR, review and issue-gate "
                "events could not be joined"
            )
            return
        scan_failed = any(
            row["source"] == "harness_event" and row["status"] in ("error", "not_joinable")
            for row in self.sources
        )
        if scan_failed or not self.window:
            self.source("PR and review events", "error", detail="the harness_event scan did not run")
            return
        for obs in self.github_rows:
            fields = obs.get("fields") or {}
            event_type = str(fields.get("event_type") or "")
            self.timeline.append(
                {
                    "at": fields.get("occurred_at") or obs.get("observed_at"),
                    "kind": "review" if "review" in event_type else "github_event",
                    "value": _clip(f"{event_type}: {fields.get('summary') or ''}".strip()),
                    "subject_ref": fields.get("subject_ref"),
                    "by": _observation_actor(obs),
                    "source": {
                        "type": "harness_event",
                        "entity_id": obs.get("entity_id"),
                        "observation_id": obs.get("id"),
                    },
                }
            )
        self.source(
            "PR and review events",
            "joined" if self.github_rows else "none_found",
            len(self.github_rows),
            f"harness_event rows whose subject_ref is one of {sorted(refs)}",
        )

    def join_participation(self) -> None:
        page = _retrieve_page(
            "participation_record",
            snapshot_filters={"work_entity_id": {"op": "eq", "value": self.task_id}},
            limit=100,
        )
        if page is None:
            self.source("participation_record", "error", detail=_read_error("participation_record"))
            self.gaps.append(_PARTICIPATION_UNREAD_GAP)
            return
        malformed, partial = _filtered_read_problem(page, "this task's participation records", 100)
        if malformed:
            self.source(
                "participation_record", "error", detail=f"malformed participation page: {malformed}"
            )
            self.gaps.append(_PARTICIPATION_UNREAD_GAP)
            return
        if partial:
            self.gaps.append(f"{partial}; this task's gate steps may be missing")
        rows = page["entities"]
        for ent in rows:
            problem = _entity_problem(ent, _PARTICIPATION_SCALAR_FIELDS, _PARTICIPATION_TIME_FIELDS)
            if problem:
                self.source(
                    "participation_record", "error",
                    detail=_malformed_error(f"participation record {ent.get('entity_id')}", problem),
                )
                self.gaps.append(_PARTICIPATION_UNREAD_GAP)
                return
        for ent in rows:
            psnap = _snapshot_of(ent)
            gate = psnap.get("gate_name")
            self.steps.append(
                {
                    "gate": gate,
                    "status": psnap.get("status"),
                    "agent": psnap.get("agent"),
                    "source": "participation_record",
                    "entity_id": ent.get("entity_id"),
                }
            )
            for key, kind in (
                ("dispatched_at", "step_opened"),
                ("satisfied_at", "step_closed"),
                ("skipped_at", "step_closed"),
            ):
                if psnap.get(key):
                    self.timeline.append(
                        {
                            "at": psnap[key],
                            "kind": kind,
                            "value": f"{gate}: {key.removesuffix('_at')}",
                            "by": psnap.get("agent"),
                            "source": {"type": "participation_record", "entity_id": ent.get("entity_id")},
                        }
                    )
        status = "partial" if partial else ("joined" if rows else "none_found")
        self.source("participation_record", status, len(rows), detail=partial)

    def join_gate_status(self) -> None:
        if not self.refs:
            return
        joined = 0
        for ref in self.refs.values():
            rsnap = ref.get("snapshot") or {}
            gate_status = rsnap.get("gate_status")
            if isinstance(gate_status, str):
                try:
                    gate_status = json.loads(gate_status)
                except (ValueError, TypeError):
                    gate_status = None
            if not isinstance(gate_status, dict):
                continue
            joined += 1
            self.steps.append(
                {
                    "subject": ref.get("ref") or ref["entity_id"],
                    "gate_status": gate_status,
                    "blocking_gates": _blocking_gates(gate_status),
                    "current_owner": rsnap.get("current_owner"),
                    "source": f"{ref['kind']}.gate_status",
                    "entity_id": ref["entity_id"],
                }
            )
            for hist in _dedupe_history(_parse_owner_history(rsnap.get("owner_history"))):
                at = _history_time(hist)
                if at:
                    self.timeline.append(
                        {
                            "at": at,
                            "kind": "step",
                            "value": _clip(json.dumps(hist, sort_keys=True, default=str)),
                            "subject_ref": ref.get("ref"),
                            "source": {"type": f"{ref['kind']}.owner_history", "entity_id": ref["entity_id"]},
                        }
                    )
        self.source("issue / pull_request gate_status", "joined" if joined else "none_found", joined)

    def join_escalations(self) -> None:
        page = _retrieve_page(
            "escalation",
            snapshot_filters={"source_entity_id": {"op": "eq", "value": self.task_id}},
            limit=50,
        )
        if page is None:
            self.source("escalation", "error", detail=_read_error("escalation"))
            self.gaps.append(_ESCALATION_UNREAD_GAP)
            return
        malformed, partial = _filtered_read_problem(page, "this task's escalations", 50)
        if malformed:
            self.source("escalation", "error", detail=f"malformed escalation page: {malformed}")
            self.gaps.append(_ESCALATION_UNREAD_GAP)
            return
        if partial:
            self.gaps.append(f"{partial}; an unread escalation about this task may be missing")
        rows = page["entities"]
        for ent in rows:
            problem = _entity_problem(
                ent, _ESCALATION_SCALAR_FIELDS,
                envelope_times=("created_at", "last_observation_at"),
            )
            if problem:
                self.source(
                    "escalation", "error",
                    detail=_malformed_error(f"escalation {ent.get('entity_id')}", problem),
                )
                self.gaps.append(_ESCALATION_UNREAD_GAP)
                return
        for ent in rows:
            esnap = _snapshot_of(ent)
            self.timeline.append(
                {
                    "at": ent.get("created_at") or ent.get("last_observation_at"),
                    "kind": "escalation",
                    "value": _clip(esnap.get("title")),
                    "by": str(esnap.get("source_agent") or "").split("@")[0] or None,
                    "source": {"type": "escalation", "entity_id": ent.get("entity_id")},
                }
            )
        status = "partial" if partial else ("joined" if rows else "none_found")
        self.source("escalation", status, len(rows), detail=partial)

    def current(self) -> dict:
        """What is happening now, derived from the joined records."""
        starts = [e for e in self.runner_entries if e["kind"] == "runner_started"]
        ends = [e for e in self.runner_entries if e["kind"] == "runner_ended"]
        last_start = starts[-1] if starts else None
        last_end = ends[-1] if ends else None
        runner_open = bool(
            last_start and (last_end is None or str(last_end["at"]) < str(last_start["at"]))
        )
        open_cp = next(
            (c for c in self.checkpoints if str(c.get("status") or "").lower() == "awaiting_operator"),
            None,
        )
        norm = self.status["status_normalized"]
        current: dict[str, Any] = {"phase": "unknown", "agent": None, "since": None, "live": False}
        if open_cp:
            current.update(
                phase="held_at_checkpoint",
                since=open_cp.get("raised_at"),
                open_checkpoint={
                    "id": open_cp["checkpoint_id"],
                    "reason": open_cp.get("reason"),
                    "blast_radius": open_cp.get("blast_radius"),
                },
            )
        elif runner_open and last_start:
            started = _parse_ts(last_start["at"])
            live = bool(started and (self.now - started).total_seconds() <= RUNNER_LIVE_SECONDS)
            current.update(phase="executing", agent=last_start.get("agent"), since=last_start["at"], live=live)
            if not live:
                self.gaps.append(
                    "a runner start has no matching end and is older than the runner timeout; "
                    "its end event was probably lost, so whether it is still running is unknown"
                )
        elif self.status["terminal"] or norm in ("failed", "blocked", "declined"):
            current.update(
                phase="ended",
                agent=(last_end or last_start or {}).get("agent"),
                since=(last_end or {}).get("at") or self.task.get("last_observation_at"),
            )
        elif norm in ("pending", "routed", "ready"):
            current.update(phase="waiting_to_claim")
        elif norm == "awaiting_approval":
            current.update(phase="held_at_checkpoint")
            self.gaps.append("the task says awaiting_approval but no open checkpoint was found for it")
        elif norm == "executing":
            current.update(phase="executing")
            self.gaps.append(
                "the task says executing but no runner start was found in the scanned window; "
                "stored status alone does not show that anything is running"
            )
        if not self.status["status_known"]:
            self.gaps.append(
                f"status {self.status['status']!r} is not a value the task lifecycle declares; "
                "reported as stored, not interpreted"
            )
        return current

    def result(self) -> dict:
        self.timeline.sort(
            key=lambda e: (_parse_ts(e.get("at")) or self.now, e.get("kind") != "created")
        )
        current = self.current()
        last_end = next(
            (e for e in reversed(self.runner_entries) if e["kind"] == "runner_ended"), None
        )
        self.gaps.extend(
            [
                "legacy runner events on shared harness_event entities are found only inside the scanned window",
                "the runner's own output is a host-local file and is not in the record; a timed-out run keeps none",
                _WITHHELD_FIELDS_GAP,
            ]
        )
        return {
            "task": {
                "id": self.task_id,
                "title": self.snap.get("title"),
                **self.status,
                "assigned_to": self.snap.get("assigned_to") or None,
                "priority": self.snap.get("priority"),
                "created_at": self.task.get("created_at"),
                "last_observation_at": self.task.get("last_observation_at"),
            },
            "current": current,
            "timeline": self.timeline,
            "checkpoints": self.checkpoints,
            "steps": self.steps,
            "related": self.related,
            "output": {
                "result": _clip(self.snap.get("result")) or None,
                "blocked_reason": _clip(self.snap.get("blocked_reason")) or None,
                "runner_outcome": (last_end or {}).get("value"),
                "runner_output": None,
            },
            "window": self.window,
            "sources": self.sources,
            "gaps": self.gaps,
        }


def _not_a_task(entity_id: str, entity: dict) -> str | None:
    """Refusal text when *entity* is not a task, else None.

    Both tools read only tasks. Fails closed: an entity whose type the record
    does not state is refused too, since it cannot be shown to be a task —
    without this, either tool is a read-any-entity primitive.
    """
    etype = _entity_type_of(entity)
    if etype == "task":
        return None
    return f"entity {entity_id} is {('a ' + etype) if etype else 'of no stated type'}, not a task"


def _get_task_timeline(task_entity_id: str, window_hours: float | None = None) -> dict:
    task_id = str(task_entity_id or "").strip()
    if not _TASK_ID_RE.match(task_id):
        return {"error": f"task_entity_id must be an 'ent_…' id, got {task_entity_id!r}"}

    task = _get(f"/entities/{task_id}")
    if task is None:
        return {
            "error": f"task {task_id} not found or Neotoma unreachable",
            "transport_error": _describe_transport_error(),
        }
    if not isinstance(task, dict):
        return {"error": f"could not read task {task_id}: {_malformed_error('task', 'entity (not an object)')}"}
    refusal = _not_a_task(task_id, task)
    if refusal:
        return {"error": refusal}
    problem = _entity_problem(
        task, _TASK_SCALAR_FIELDS, envelope_times=("created_at", "last_observation_at")
    )
    if problem:
        return {"error": f"could not read task {task_id}: {_malformed_error('task', problem)}"}

    task_obs, err, truncated = _observations_of(task_id, row_problem=_task_observation_problem)
    if task_obs is None:
        # The task's own history is the spine of the timeline. Without it,
        # anything returned would be a partial picture presented as a whole.
        return {"error": f"could not read the task's observations: {err}"}

    builder = _TimelineBuilder(task_id, task, window_hours)
    builder.join_task_observations(task_obs, truncated)
    builder.join_relationships()
    builder.join_checkpoints()
    builder.join_harness_events()
    builder.join_github_events()
    builder.join_participation()
    builder.join_gate_status()
    builder.join_escalations()
    return builder.result()


# ── watch_swarm ──────────────────────────────────────────────────────────────


def _encode_cursor(since: str, seen: set[str] | list[str]) -> str:
    payload = json.dumps({"t": since, "s": sorted(seen)}, separators=(",", ":"))
    return _CURSOR_PREFIX + base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, set[str]] | None:
    raw = str(cursor or "").strip()
    if not raw.startswith(_CURSOR_PREFIX):
        return None
    body = raw[len(_CURSOR_PREFIX):]
    try:
        decoded = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, TypeError):
        return None
    if not isinstance(decoded, dict):
        return None
    since = decoded.get("t")
    seen = decoded.get("s") or []
    if not isinstance(since, str) or _parse_ts(since) is None or not isinstance(seen, list):
        return None
    return since, {str(s) for s in seen}


def _advance_cursor(since: str, seen: set[str], rows: list[dict]) -> str:
    """New cursor over every row read this poll, matched or not.

    Advancing over unmatched rows keeps each later poll short; the overlap and
    the seen-id set keep a row that landed mid-poll from being skipped.
    """
    stamped = [(_parse_ts(r.get("observed_at")), str(r.get("id") or "")) for r in rows]
    stamped = [(t, i) for t, i in stamped if t is not None and i]
    old = _parse_ts(since)
    if not stamped or old is None:
        return _encode_cursor(since, seen)
    high = max(t for t, _ in stamped)
    new_since = max(old, high - timedelta(seconds=_CURSOR_OVERLAP_SECONDS))
    new_seen = {i for t, i in stamped if t >= new_since}
    if new_since == old:
        new_seen |= seen
    if len(new_seen) > _CURSOR_MAX_SEEN:
        new_since = high
        new_seen = {i for t, i in stamped if t >= high}
    return _encode_cursor(_iso(new_since), new_seen)


def _scan_since(entity_type: str, since: str, max_scan: int) -> tuple[list[dict] | None, str | None, bool]:
    rows: list[dict] = []
    seen: set[str] = set()
    offset = 0
    while offset < max_scan:
        limit = min(_OBS_PAGE, max_scan - offset)
        data = _obs_query(
            {"entity_type": entity_type, "created_since": since, "offset": offset, "limit": limit}
        )
        if data is None:
            return None, _read_error(f"{entity_type} since {since}"), False
        problem = _observation_page_problem(data, offset, limit)
        if problem:
            return None, _malformed_error(f"{entity_type} since {since}", problem), False
        batch = data["observations"]
        if _repeats_seen_id(batch, seen):
            return (
                None,
                _malformed_error(f"{entity_type} since {since}", _REPEATED_ACROSS_PAGES),
                False,
            )
        rows.extend(batch)
        ended = _observation_read_ends(data, offset, limit)
        offset += len(batch)
        if ended:
            return rows, None, False
    return rows, None, True


def _watch_poll(
    since: str, seen: set[str], task_ids: list[str], include_checkpoints: bool
) -> dict:
    """One pass over every stream. Returns changes, the rows read, and errors."""
    all_rows: list[dict] = []
    changes: list[dict] = []
    checkpoint_changes: list[dict] = []
    errors: list[str] = []
    gaps: list[str] = []
    watched = set(task_ids)

    if task_ids:
        gaps.append(_WITHHELD_FIELDS_GAP)
    for tid in task_ids:
        obs, err, truncated = _observations_of(tid, since=since, max_rows=500)
        if obs is None:
            errors.append(err or f"observations of {tid}")
            continue
        all_rows.extend(obs)
        fresh = [o for o in obs if str(o.get("id")) not in seen]
        for entry in _task_obs_entries(fresh, tid, detect_create=False):
            entry["subject"] = {"task": tid}
            changes.append(entry)
        if truncated:
            gaps.append(f"more changes on {tid} than one poll reads; the oldest were skipped")

    if task_ids:
        rows, err, truncated = _scan_since("harness_event", since, TIMELINE_MAX_SCAN)
        if rows is None:
            errors.append(err or "harness_event")
        else:
            all_rows.extend(rows)
            for obs in rows:
                if str(obs.get("id")) in seen or not _is_runner_event(obs, watched):
                    continue
                entry = _runner_entry(obs)
                entry["subject"] = {"task": str((obs.get("fields") or {}).get("task_entity_id"))}
                changes.append(entry)
            if truncated:
                gaps.append(
                    "more runner events since the cursor than one poll scans; older ones were skipped"
                )

    if include_checkpoints or task_ids:
        rows, err, truncated = _scan_since("checkpoint_brief", since, 1000)
        if rows is None:
            errors.append(err or "checkpoint_brief")
        else:
            all_rows.extend(rows)
            entity_cache: dict[str, dict | None] = {}
            for obs in rows:
                if str(obs.get("id")) in seen:
                    continue
                cid = str(obs.get("entity_id") or "")
                fields = obs.get("fields") or {}
                task_ref = fields.get("task_entity_id")
                raised_at = obs.get("observed_at") if "task_entity_id" in fields else None
                if task_ref is None or raised_at is None:
                    if cid not in entity_cache:
                        entity_cache[cid] = _get(f"/entities/{cid}")
                    ent = entity_cache[cid]
                    if ent is None:
                        errors.append(_read_error(f"checkpoint {cid}"))
                        continue
                    task_ref = task_ref or _snapshot_of(ent).get("task_entity_id")
                    raised_at = raised_at or ent.get("created_at")
                    if not raised_at:
                        gaps.append(f"checkpoint {cid} has no creation time; ordered last")
                if not include_checkpoints and str(task_ref) not in watched:
                    continue
                for entry in _checkpoint_entries(cid, [obs]):
                    entry["subject"] = {"checkpoint": cid, "task": task_ref}
                    entry["raised_at"] = raised_at
                    checkpoint_changes.append(entry)
            if truncated:
                gaps.append("more checkpoint changes since the cursor than one poll reads")

    changes.sort(key=lambda e: str(e.get("at") or ""))
    # Raised time first, never entity id: ids are random, so id order is noise.
    checkpoint_changes.sort(
        key=lambda e: (e.get("raised_at") is None, str(e.get("raised_at") or ""), str(e.get("at") or ""))
    )
    terminal = sorted(
        {
            e["subject"]["task"]
            for e in changes
            if e.get("kind") == "status" and _status_view(e.get("value"))["terminal"]
        }
    )
    return {
        "changes": changes,
        "checkpoints": checkpoint_changes,
        "terminal_subjects": terminal,
        "rows": all_rows,
        "errors": errors,
        "gaps": gaps,
    }


def _watch_baseline(task_ids: list[str], include_checkpoints: bool) -> dict:
    """First call: current state and a cursor at the record's newest write.

    The cursor is taken from the newest observation Neotoma holds, so it is on
    the record's own clock rather than this host's.
    """
    newest = _obs_query({"limit": 1})
    if newest is None:
        return {"error": _read_error("could not read the record's newest observation")}
    problem = _observation_page_problem(newest, 0, 1)
    if problem:
        return {
            "error": _malformed_error("could not read the record's newest observation", problem)
        }
    rows = newest["observations"]
    if rows:
        cursor = _encode_cursor(str(rows[0].get("observed_at")), {str(rows[0].get("id"))})
    else:
        cursor = _encode_cursor(_iso(datetime.now(timezone.utc)), set())

    tasks: list[dict] = []
    pending: list[dict] = []
    errors: list[str] = []
    read_gaps: list[str] = []
    for tid in task_ids:
        ent = _get(f"/entities/{tid}")
        if ent is None:
            errors.append(_read_error(f"task {tid}"))
            continue
        refusal = _not_a_task(tid, ent)
        if refusal:
            return {"error": refusal, "refused": True}
        snap = _snapshot_of(ent)
        tasks.append(
            {
                "id": tid,
                "title": snap.get("title"),
                **_status_view(snap.get("status")),
                "last_observation_at": ent.get("last_observation_at"),
            }
        )
        page = _retrieve_page(
            "checkpoint_brief",
            snapshot_filters={
                "task_entity_id": {"op": "eq", "value": tid},
                "status": {"op": "eq", "value": "awaiting_operator"},
            },
            limit=20,
        )
        if page is None:
            errors.append(_read_error(f"checkpoints of {tid}"))
            continue
        malformed, partial = _filtered_read_problem(page, f"pending checkpoints of {tid}", 20)
        if malformed:
            # A malformed page is a failed read, never an empty pending list.
            errors.append(f"checkpoints of {tid}: malformed checkpoint page: {malformed}")
            continue
        if partial:
            read_gaps.append(f"{partial}; pending_checkpoints is incomplete for that task")
        for cp in page["entities"]:
            cid = cp.get("entity_id", "")
            full = _get(f"/entities/{cid}") or cp
            csnap = _snapshot_of(full)
            pending.append(
                {
                    "checkpoint_id": cid,
                    "task": tid,
                    "raised_at": full.get("created_at"),
                    "blast_radius": csnap.get("blast_radius"),
                    "reason": _clip(csnap.get("reason")),
                }
            )
    if errors:
        return {"error": "; ".join(errors)}
    pending.sort(key=lambda c: (c.get("raised_at") is None, str(c.get("raised_at") or "")))
    result: dict[str, Any] = {
        "baseline": True,
        "tasks": tasks,
        "pending_checkpoints": pending,
        "pending_checkpoints_order": "raised_at ascending",
        "changes": [],
        "checkpoints": [],
        "terminal_subjects": sorted(t["id"] for t in tasks if t["terminal"]),
        "cursor": cursor,
        "gaps": ([_WITHHELD_FIELDS_GAP] if tasks else []) + read_gaps,
    }
    if include_checkpoints:
        total_page = _retrieve_page(
            "checkpoint_brief",
            snapshot_filters={"status": {"op": "eq", "value": "awaiting_operator"}},
            limit=1,
            include_snapshots=False,
        )
        if total_page is not None and _checkpoint_page_problem(total_page, 0, 1) is None:
            result["pending_checkpoints_total"] = total_page["total"]
        else:
            # A failed or malformed count read must not be spelled as a count.
            result["pending_checkpoints_total"] = None
            result["gaps"].append(
                "the pending checkpoint count could not be read"
                + (f" ({_read_error('checkpoint count')})" if total_page is None else "")
                + "; pending_checkpoints_total is unknown, not zero"
            )
        result["note"] = (
            "Every checkpoint raised or resolved after this cursor is reported by the next "
            "call, ordered by when it was raised. The existing queue is list_checkpoints'."
        )
    return result


def _watch_swarm(
    cursor: str | None = None,
    task_ids: list[str] | None = None,
    include_checkpoints: bool = False,
    wait_seconds: float = 0,
) -> dict:
    ids = [str(t).strip() for t in (task_ids or []) if str(t).strip()]
    bad = [t for t in ids if not _TASK_ID_RE.match(t)]
    if bad:
        return {"error": f"task_ids must be 'ent_…' ids, got {bad}"}
    ids = list(dict.fromkeys(ids))
    if len(ids) > WATCH_MAX_TASKS:
        return {"error": f"watch at most {WATCH_MAX_TASKS} tasks per call, got {len(ids)}"}
    if not ids and not include_checkpoints:
        return {"error": "nothing to watch: pass task_ids, include_checkpoints, or both"}
    try:
        wait = float(wait_seconds or 0)
    except (TypeError, ValueError):
        return {"error": f"wait_seconds must be a number, got {wait_seconds!r}"}
    wait = max(0.0, min(wait, float(WATCH_MAX_WAIT_SECONDS)))

    if not cursor:
        return _watch_baseline(ids, include_checkpoints)
    decoded = _decode_cursor(cursor)
    if decoded is None:
        return {"error": "cursor is not one this server issued; call without a cursor to start"}
    since, seen = decoded
    since_ts = _parse_ts(since)
    max_age = timedelta(hours=WATCH_MAX_CURSOR_AGE_HOURS)
    if since_ts is None or _watch_now() - since_ts > max_age:
        return {
            "error": (
                f"cursor is from {since}, older than the {WATCH_MAX_CURSOR_AGE_HOURS:g} h a watch "
                "may resume from; call without a cursor to start a fresh watch"
            ),
            "cursor_expired": True,
            "refused": True,
        }

    # Re-check on every resumed call, not only at the baseline: a cursor call
    # names its task ids afresh, and any of them may not be a task.
    type_errors: list[str] = []
    for tid in ids:
        ent = _get(f"/entities/{tid}")
        if ent is None:
            type_errors.append(_read_error(f"task {tid}"))
            continue
        refusal = _not_a_task(tid, ent)
        if refusal:
            return {"error": refusal, "refused": True}
    if type_errors:
        return {
            "error": "could not read the record for this watch",
            "detail": type_errors,
            "cursor": cursor,
        }

    started = _watch_clock()
    deadline = started + wait
    polls = 0
    while True:
        poll = _watch_poll(since, seen, ids, include_checkpoints)
        polls += 1
        if poll["errors"]:
            # Fail closed, and keep the caller's cursor: nothing was consumed,
            # so a retry sees everything this call could not.
            return {
                "error": "could not read the record for this watch",
                "detail": poll["errors"],
                "cursor": cursor,
            }
        new_cursor = _advance_cursor(since, seen, poll["rows"])
        if poll["changes"] or poll["checkpoints"]:
            return {
                "changes": poll["changes"],
                "checkpoints": poll["checkpoints"],
                "checkpoints_order": "raised_at ascending",
                "terminal_subjects": poll["terminal_subjects"],
                "cursor": new_cursor,
                "polls": polls,
                "waited_seconds": round(_watch_clock() - started, 1),
                "gaps": poll["gaps"],
            }
        cursor = new_cursor
        since, seen = _decode_cursor(new_cursor) or (since, seen)
        remaining = deadline - _watch_clock()
        if remaining <= 0:
            return {
                "changes": [],
                "checkpoints": [],
                "terminal_subjects": [],
                "cursor": new_cursor,
                "polls": polls,
                "waited_seconds": round(_watch_clock() - started, 1),
                "timed_out": True,
                "gaps": poll["gaps"],
            }
        _watch_sleep(min(WATCH_POLL_SECONDS, remaining))


# ── MCP Server setup ─────────────────────────────────────────────────────────

TOOLS = [
    Tool(
        name="get_swarm_roster",
        description=(
            "Returns the full Ateles swarm roster: a map of roles to agent names, "
            "plus the swarm domain and roster entity ID. Use this to discover which "
            "agents exist and what roles they fill."
        ),
        inputSchema={
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    ),
    Tool(
        name="route_task",
        description=(
            "Given a task description, resolves the owning agent from the swarm "
            "roster by role, fetches its agent_definition (prompt, context types, "
            "tool allowlist), and the applicable execution_policy. Returns the "
            "complete dispatch context in one call. Returns the blast radius the "
            "dispatcher's gate would assign: from action_type when passed, else "
            "from the matched agent, which the description can only make "
            "stricter (action_type_source says which). A low declared type "
            "whose text names an outward action is reported as the escalated "
            "type, with action_type_source 'declared_escalated' and an "
            "action_type_note naming the action. A preview, not the "
            "decision: it reads only this description, while the dispatcher "
            "reads the task's title, body and description."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "task_description": {
                    "type": "string",
                    "description": "What the task is about — used for keyword-based role matching.",
                },
                "action_type": {
                    "type": "string",
                    "description": (
                        "Optional action type (e.g. 'git_push', 'payment', 'publish') "
                        "to classify blast radius under the resolved policy. "
                        "A low type is escalated when the description names an "
                        "outward action; a high type is never lowered."
                    ),
                },
            },
            "required": ["task_description"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="list_checkpoints",
        description=(
            "Returns a PAGE of pending checkpoint_briefs (status: awaiting_operator) "
            "with task title, assigned agent, blast radius, confidence vs threshold, "
            "and reason pre-joined. These are the operator's decision queue. "
            "`total` is the queue's real depth and `returned` is how many this page "
            "carries; when `truncated` is true, pass `next_cursor` back as `cursor` "
            "to reach the rest. Only `complete: true` means the queue was read in "
            "full; it is set only when a call without a cursor fits the whole queue "
            "on one page. Every page read through a cursor reports `complete: false`, "
            "because offset paging over a changing queue cannot prove no record was "
            "skipped (`completeness_reason` says so on the last page); to confirm, "
            "list again without a cursor and a larger `limit`. A queue larger than "
            "the largest allowed `limit` (500) can never return `complete: true` "
            "from this tool. Every error carries `error` and `checkpoints: []`; "
            "`total` is null in every error. Never treat one page as the whole queue — it "
            "used to say it returned 'all' while showing 50 of 372 (ateles#1037)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "cursor": {
                    "type": "string",
                    "description": (
                        "Opaque cursor from a previous response's `next_cursor`. "
                        "A page read through a cursor never reports `complete: true`."
                    ),
                },
                "limit": {
                    "type": "integer",
                    "description": f"Briefs per page (default {CHECKPOINT_PAGE_SIZE}).",
                    "minimum": 1,
                    "maximum": 500,
                },
            },
            "additionalProperties": False,
        },
    ),
    Tool(
        name="resolve_checkpoint",
        description=(
            "Approves or rejects a pending checkpoint_brief by entity ID. Validates "
            "that the checkpoint is awaiting_operator and has not already been "
            "dispatched. The caller must supply body-bound RFC 9421 AAuth headers "
            "signed by the subject and key thumbprint pinned in the checkpoint "
            "authority. The service forwards that proof without loading the "
            "resolver's key, and acts only when immutable attribution reads back "
            "as that exact identity. "
            "operator_only approvals "
            "record the decision without dispatching an agent. On rejection, also marks the "
            "referenced task as declined."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "checkpoint_id": {
                    "type": "string",
                    "description": "Entity ID of the checkpoint_brief to resolve.",
                },
                "action": {
                    "type": "string",
                    "enum": ["approve", "reject"],
                    "description": "Whether to approve or reject the checkpoint.",
                },
                "resolver_aauth_headers": {
                    "type": "object",
                    "description": (
                        "RFC 9421 headers from HttpSigSigner.sign_headers for the "
                        "canonical POST /correct body described in the runbook."
                    ),
                    "properties": {
                        name: {"type": "string"}
                        for name in sorted(_RESOLVER_SIGNATURE_HEADERS)
                    },
                    "required": sorted(_RESOLVER_SIGNATURE_HEADERS),
                    "additionalProperties": False,
                },
            },
            "required": ["checkpoint_id", "action", "resolver_aauth_headers"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="get_gate_status",
        description=(
            "Read-only. For an issue (an 'owner/repo#123' ref or an 'ent_...' entity id), "
            "return its gate_status, current_owner, which gates are still blocking, the "
            "most recent owner_history entries, and whether a pipeline is currently "
            "queued or inflight for it. Answers 'is the swarm going to continue this, "
            "and what is it waiting on?' in one call instead of a manual entity read. "
            "This tool never writes gate state: a session must not sign off its own gates."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "issue_ref": {
                    "type": "string",
                    "description": "'owner/repo#123' or an 'ent_...' issue entity id",
                },
                "history_limit": {
                    "type": "integer",
                    "description": "How many recent owner_history entries to return (default 5).",
                    "default": 5,
                },
            },
            "required": ["issue_ref"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="list_pipeline_queue",
        description=(
            "Read-only. Report what currently holds the issue-pipeline slot, what is "
            "queued behind it, and how long each has waited. This is otherwise only "
            "discoverable by grepping the apis daemon log. Use it when work seems "
            "stalled but no gate explains why — a queued pipeline is waiting on the "
            "serialized slot, not on a reviewer."
        ),
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    Tool(
        name="get_dispatch_health",
        description=(
            "Read-only. Report whether the apis dispatcher daemon is loaded and running, "
            "its recent issue-pipeline log activity, how many dispatch failures have "
            "been logged recently, and whether a label gate (ATELES_SWARM_REQUIRE_LABEL, "
            "bootstrap-mode canary lane) is currently restricting the automatic issue/PR "
            "pipelines to a single label. Use it to tell 'the swarm is working on it' apart "
            "from 'nothing is running at all', and 'nothing is being reviewed because the "
            "label gate is active by design' apart from a broken pipeline."
        ),
        inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
    ),
    Tool(
        name="get_task_timeline",
        description=(
            "Read-only. One swarm task's history, merged and time-ordered from what the "
            "swarm records: the task's own status/reason/result observations, its "
            "checkpoints (raised, resolved, released), runner start/end events, PR and "
            "review events for a linked issue or PR, workflow-step rows, and escalations. "
            "Current runner events are task-linked harness_event entities, read by task id "
            "whatever their age. Older runner events, and all PR and review events, come "
            "from a bounded scan of shared harness_event observations in a window around "
            "the task's history. "
            "Every entry carries its source and timestamp. `current` derives what is "
            "happening now; `sources` says which records were joined and `gaps` what the "
            "record could not show. A failed or malformed read of the task returns an "
            "error, never an empty timeline; a malformed record from any other source "
            "makes that source an error with a gap."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "task_entity_id": {
                    "type": "string",
                    "description": "The Neotoma task entity id (ent_...).",
                },
                "window_hours": {
                    "type": "number",
                    "description": (
                        "Most hours of the task's history the bounded legacy scan "
                        "covers for older runner events and PR and review events "
                        f"(default {TIMELINE_WINDOW_HOURS:g}). Current task-linked runner "
                        "events are read whatever this window."
                    ),
                    "minimum": 1,
                    "maximum": 336,
                },
            },
            "required": ["task_entity_id"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="watch_swarm",
        description=(
            "Read-only bounded long-poll. Call once without `cursor` to get the watched "
            "tasks' current state and a cursor; then call with that cursor and it waits up "
            f"to `wait_seconds` (max {WATCH_MAX_WAIT_SECONDS}) and returns what changed "
            "since: status, reason and result writes and runner start/end for `task_ids`, "
            "and checkpoint changes for those tasks (or for every checkpoint when "
            "`include_checkpoints` is true), ordered by when each checkpoint was raised. "
            "Always returns a new cursor; an empty `changes` with a cursor means nothing "
            "changed, and an `error` keeps your cursor so a retry loses nothing. Stateless: "
            "the cursor carries the position. Task ids only; a cursor older than "
            f"{WATCH_MAX_CURSOR_AGE_HOURS:g} h is refused (`cursor_expired`) and you start "
            "again without one."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "cursor": {
                    "type": "string",
                    "description": "Cursor from a previous watch_swarm or watch.py result.",
                },
                "task_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": WATCH_MAX_TASKS,
                    "description": "Task entity ids to watch.",
                },
                "include_checkpoints": {
                    "type": "boolean",
                    "description": "Also report every checkpoint raised or resolved (default false).",
                },
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": WATCH_MAX_WAIT_SECONDS,
                    "description": "How long to wait for a change before returning (default 0).",
                },
            },
            "additionalProperties": False,
        },
    ),
    Tool(
        name="get_session_workboard",
        **{"_meta": {"ui": {"resourceUri": WORKBOARD_RESOURCE_URI, "visibility": ["model", "app"]}}},
        description=(
            "Read-only. Derive an on-demand workboard from one stable session_digest. "
            "It labels task and plan fields as recorded state unless separately read "
            "live lease and activity evidence supports active execution. The compact "
            "table puts the selected display plan first, then active, queued, blocked, "
            "operator-needed, and recorded-state work. Pass include_history=true for the cumulative tasks_claimed and "
            "artifacts ledger used by a full /digest. session_key is harness-agnostic, "
            "so any MCP-connected harness can retrieve another supported harness's "
            "session without local configuration."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "session_key": {
                    "type": "string",
                    "description": "Stable session_digest session_key, e.g. codex:<root-session-id>.",
                },
                "display_plan_id": {
                    "type": "string",
                    "description": "Plan entity id to display first for this call; it does not bind the session or grant authority.",
                },
                "include_history": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include the unfiltered cumulative tasks_claimed and artifacts ledger.",
                },
                "include_sessions": {
                    "type": "boolean", "default": False,
                    "description": "Also read a bounded page of native agent_session registry rows; native state is not task execution or routing authority.",
                },
            },
            "required": ["session_key", "display_plan_id"],
            "additionalProperties": False,
        },
    ),

]

TOOL_HANDLERS = {
    "get_swarm_roster": lambda args: _get_swarm_roster(),
    "route_task": lambda args: _route_task(
        args["task_description"], args.get("action_type")
    ),
    "list_checkpoints": lambda args: _list_checkpoints(
        cursor=args.get("cursor"), limit=args.get("limit")
    ),
    "resolve_checkpoint": lambda args: _resolve_checkpoint(
        args["checkpoint_id"], args["action"], args.get("resolver_aauth_headers")
    ),
    "get_gate_status": lambda args: _get_gate_status(
        args["issue_ref"], int(args.get("history_limit", 5) or 5)
    ),
    "list_pipeline_queue": lambda args: _list_pipeline_queue(),
    "get_dispatch_health": lambda args: _get_dispatch_health(),
    # Both run in a worker thread: the timeline makes several reads and the
    # watch sleeps between polls, and neither may stall the stdio event loop.
    "get_task_timeline": lambda args: asyncio.to_thread(
        _get_task_timeline, args["task_entity_id"], args.get("window_hours")
    ),
    "watch_swarm": lambda args: asyncio.to_thread(
        _watch_swarm,
        args.get("cursor"),
        args.get("task_ids"),
        bool(args.get("include_checkpoints", False)),
        args.get("wait_seconds", 0),
    ),
    "get_session_workboard": lambda args: asyncio.to_thread(
        _get_session_workboard, args["session_key"], args["display_plan_id"], bool(args.get("include_history", False)), bool(args.get("include_sessions", False))
    ),
}


def create_server() -> Server:
    """Build the existing server; static UI discovery requires no data credentials."""
    server = Server("ateles", instructions=render_server_instructions())

    @server.list_tools()
    async def handle_list_tools() -> list[Tool]:
        return TOOLS

    @server.list_resources()
    async def handle_list_resources() -> list[Resource]:
        return [_workboard_resource()]

    @server.read_resource()
    async def handle_read_resource(uri):
        if str(uri) != WORKBOARD_RESOURCE_URI:
            raise ValueError("Unknown Ateles UI resource")
        return [ReadResourceContents(content=_WORKBOARD_HTML,
                                     mime_type=WORKBOARD_RESOURCE_MIME, meta={"ui": _WORKBOARD_UI_META})]

    @server.call_tool()
    async def handle_call_tool(name: str, arguments: dict):
        handler = TOOL_HANDLERS.get(name)
        if not handler:
            return [TextContent(type="text", text=json.dumps({"error": f"unknown tool: {name}"}))]
        result = handler(arguments or {})
        if inspect.isawaitable(result):
            result = await result
        if name == "get_session_workboard":
            return CallToolResult(content=[TextContent(type="text", text=_format_workboard_result(result))],
                                  structuredContent=result, isError=bool(result.get("error")),
                                  **{"_meta": {"ui": {"resourceUri": WORKBOARD_RESOURCE_URI}}})
        return [TextContent(type="text", text=json.dumps(result, indent=2, default=str))]

    return server


async def main():
    denial_store = _require_checkpoint_release_state()
    log.info("Checkpoint denial store ready at %s", denial_store)
    server = create_server()

    options = server.create_initialization_options()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, options)


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    import asyncio
    asyncio.run(main())
