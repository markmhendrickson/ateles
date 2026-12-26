#!/usr/bin/env python3
"""Shared helpers for the Ateles session-integrity hooks.

Implements layer 1 of docs/session_integrity.md (the Claude Code lifecycle
hooks). These hooks are MECHANICAL and FAIL-OPEN: any unexpected error, a
missing bearer token, or an unreachable Neotoma must never crash a session
or block a clean exit on a false negative. Enforcement (the Stop finalizer)
blocks ONLY when it can positively determine the session is write-bearing
and unlinked or without any conversation capture.

Design contract (see docs/session_integrity.md):
  - A session is "write-bearing" if it issued any non-bookkeeping Neotoma
    write. We approximate this from the transcript by detecting any Neotoma
    store/correct/create_relationship/submit_* tool use whose entity_type is
    not purely conversation/conversation_message bookkeeping.
  - An integral session has (a) >=1 bound plan or task and (b) conversation capture: at least one
    conversation / conversation_message / agent_message store alongside its
    domain writes. Written per state change, not per turn (operator ruling
    2026-10-27); no row is required for a turn that changed nothing.
  - Genuine no-op sessions (no writes) are exempt — never blocked (grace path).

State is kept in a per-session JSON file under the project .claude/.session_state/
keyed by session_id, so SessionStart / Stop share context without re-parsing.

No third-party imports — stdlib only (urllib), so the hook runs in any
environment without a venv.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from pathlib import Path

DEFAULT_PLAN_ID = "ent_99ace4dd6673aa36ed08b1fe"  # Ateles Agent Swarm Architecture plan
BOOKKEEPING_TYPES = {"conversation", "conversation_message", "agent_message"}
# Durable insight artifacts whose presence means the session captured a learning
# (used by the Stop hook's /end nudge — task #3 of the task-spine plan).
LEARNING_TYPES = {
    "learning", "note", "standing_rule", "architectural_decision",
    "strategy_drift_signal", "lesson", "recap_message",
}
BEARER_ENV = "NEOTOMA_BEARER_TOKEN"  # gitleaks:allow
_NEOTOMA_ENV_PATH = Path.home() / ".config" / "neotoma" / ".env"


def log(msg: str) -> None:
    """Diagnostic to stderr — never pollutes hook stdout (which is context/JSON)."""
    sys.stderr.write(f"[session-integrity] {msg}\n")


# ---------------------------------------------------------------------------
# Neotoma credentials (ateles#1261 follow-up, audit ent_b66293f0dcc8c887d4fdbeae)
# ---------------------------------------------------------------------------
#
# stop_finalizer.py skipped ALL 45 runs in the audited session with "no
# bearer token" — the Stop hook's environment simply never carries
# NEOTOMA_BEARER_TOKEN, so the session-integrity layer never ran at all for
# that session's whole lifetime. `emit_harness_event_raw` used to read only
# `os.environ.get(BEARER_ENV)` and silently return when it was empty.
#
# `neotoma_credentials()` is the ONE place that changes: a complete env pair
# first, then a complete pair from `~/.config/neotoma/.env` (same file, same two keys,
# `execution/scripts/sync_skills.py`'s `_load_env` and
# `execution/scripts/session_language.py`'s `_bearer_token` already read this
# way — reusing that shape rather than inventing a third). A partial source is
# never completed from another source: without an explicit verified binding,
# an endpoint and bearer are safe to use only as the pair they were configured
# as. Parses only NEOTOMA_BASE_URL / NEOTOMA_BEARER_TOKEN; never logs either
# value.
#
# Read at CALL time, not import time — a test (or a long-lived process) that
# changes the environment or the file between calls must see the change.


def _read_neotoma_env_file() -> dict[str, str]:
    """Parse `NEOTOMA_BASE_URL` / `NEOTOMA_BEARER_TOKEN` out of
    ~/.config/neotoma/.env, if it exists and is readable. Never raises —
    an absent, unreadable, malformed, or non-UTF-8 file yields {} (fail
    open; the caller falls back to the process environment, which may also
    be empty — that is the "still missing" case the warning covers, not a
    condition this function itself needs to distinguish).

    TWO independent layers make "never raises" true rather than merely
    documented (Loxia review + qa/security lenses on PR #1298, round 1: the
    original version caught only `OSError`, so a non-UTF-8-encoded `.env`
    raised an unhandled `UnicodeDecodeError` — a `ValueError` subclass, not
    an `OSError` — straight out of this function and every caller above it,
    including `emit_harness_event_raw`, the shared chokepoint the whole PR
    exists to make robust. Confirmed reproducible by both lenses, not
    hypothesized):

      1. `errors="replace"` on `read_text` — a decode error becomes U+FFFD
         replacement characters in the offending line rather than a raised
         exception, so malformed encoding degrades the SAME way a malformed
         line already does (skipped or read as best-effort garbage that
         fails the key check below), not a crash.
      2. `except Exception`, not `except OSError` — belt and suspenders for
         (1): this function's only job is "return a best-effort dict or
         empty," so nothing it can do file I/O or string processing over
         should ever propagate past it. A bug INSIDE this function is still
         a bug, but it must never be the reason a Stop hook crashes a
         session — that guarantee belongs at this boundary, not left to
         whichever caller happens to wrap it (today's callers both do, by
         a top-level `main()` guard and a local `try/except`, but neither
         is part of THIS function's contract and a future caller should not
         have to know that to trust "never raises").
    """
    found: dict[str, str] = {}
    try:
        if not _NEOTOMA_ENV_PATH.exists():
            return found
        text = _NEOTOMA_ENV_PATH.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key not in ("NEOTOMA_BASE_URL", BEARER_ENV):
                continue
            found[key] = value.strip().strip('"').strip("'")
    except Exception:  # noqa: BLE001 — this function's whole contract is "never raises"
        return {}
    return found


def neotoma_credentials() -> tuple[str, str]:
    """Return one complete, provenance-bound ``(base_url, token)`` pair.

    A complete environment pair wins. Otherwise a complete dotenv pair is
    used. Partial pairs are ignored rather than combined across sources; this
    module has no verified binding that proves an endpoint from one source and
    a bearer from another belong to the same Neotoma instance. When neither
    source is complete, return two empty strings so callers cannot accidentally
    issue a cross-source request.
    """
    env_pair = (
        os.environ.get("NEOTOMA_BASE_URL", "").strip(),
        os.environ.get(BEARER_ENV, "").strip(),
    )
    if all(env_pair):
        return env_pair

    from_file = _read_neotoma_env_file()
    file_pair = (
        from_file.get("NEOTOMA_BASE_URL", "").strip(),
        from_file.get(BEARER_ENV, "").strip(),
    )
    if all(file_pair):
        return file_pair

    return "", ""


def missing_credentials_warning_text(log_tag: str) -> str:
    """Pure text builder for the missing-credentials notice — no I/O, no
    dedup state. Shared by the stderr path (`_warn_missing_credentials_once`)
    and any caller that presents the notice on a different surface (e.g.
    `stop_finalizer.py`'s `systemMessage`, round-4 UX finding: the prior
    design marked the notice "delivered" the instant stderr was written,
    even though a normal successful Stop has no visible stderr and the
    harness never feeds stderr back into the session)."""
    return (
        f"[{log_tag}] WARNING: no complete NEOTOMA_BASE_URL / "
        "NEOTOMA_BEARER_TOKEN pair was found in either the environment or "
        "~/.config/neotoma/.env — harness_event audit emission is being "
        "skipped. Stop-hook enforcement still runs from local session "
        "evidence and may warn or block according to "
        "ATELES_SESSION_INTEGRITY_ENFORCE. Set both values in the same "
        "source to restore audit emission."
    )


def unusable_credentials_warning_text(log_tag: str) -> str:
    """Notice for a complete pair that contains a control character: audit
    emission is refused on every Stop until it is fixed. Names neither the
    token nor any part of it."""
    return (
        f"[{log_tag}] WARNING: the Neotoma bearer token or base URL contains a "
        "control character, so harness_event audit rows are NOT being written. "
        "Stop-hook enforcement still runs from local session evidence. Fix the "
        "value in its source (environment or ~/.config/neotoma/.env)."
    )


def credentials_warning_already_delivered(session_id: str) -> bool:
    """True once this session's missing-credentials notice has been
    delivered on ANY surface (stderr or a caller-owned presentation such as
    `systemMessage`). Read-only — does not mark anything delivered."""
    state = load_state(session_id) if session_id else {}
    return bool(state.get("warned_missing_neotoma_credentials"))


def mark_credentials_warning_delivered(session_id: str) -> None:
    """Record that this session's missing-credentials notice has been
    delivered. Callers must invoke this ONLY after the delivery itself
    succeeded (e.g. after `print()` for a `systemMessage` returns without
    raising) — marking it before a presentation attempt can fail is exactly
    the round-4 UX defect this split exists to close: a failed stdout write
    must not consume the one-shot notice, or the operator never sees it."""
    if not session_id:
        return
    state = load_state(session_id)
    state["warned_missing_neotoma_credentials"] = True
    save_state(session_id, state)


def _warn_missing_credentials_once(session_id: str, log_tag: str) -> None:
    """One VISIBLE stderr warning per session when no complete pair exists
    after checking both the environment and the dotenv fallback —
    replacing the silent per-invocation skip audit ent_b66293f0dcc8c887d4fdbeae
    found (45 skips, zero visible warnings, nothing stored or checked for the
    whole session). Tracked in this session's state file so a Stop hook that
    fires more than once (multiple sibling hooks, or a retried Stop) warns
    exactly once rather than once per hook per stop.

    This is the DEFAULT stderr presentation, used directly by
    `emit_harness_event_raw` (and so by `decision_shape_gate.py`, which has
    no `systemMessage`-capable surface). `stop_finalizer.py` presents the
    SAME text via `systemMessage` instead — see
    `missing_credentials_warning_text` / `mark_credentials_warning_delivered`
    — and marks delivery itself before calling into this function, so within
    ONE hook invocation the notice reaches only one surface.

    NOT an atomic cross-process guarantee: `stop_finalizer.py` and
    `decision_shape_gate.py` are two independent Stop-hook subprocesses
    (`.claude/settings.json`, same `Stop` matcher) that each do their own
    read-modify-write of the shared per-session state file with no lock. If
    both happen to run concurrently on the same missing-credentials session,
    both can read "not yet delivered" before either writes its mark, and the
    notice reaches both surfaces for that one session. This degrades to a
    harmless duplicate notice, never a lost one — the failure mode this
    dedup exists to prevent is silence, not a double print — so it is left
    unfixed rather than adding file locking for a cosmetic duplicate.
    """
    if credentials_warning_already_delivered(session_id):
        return
    sys.stderr.write(missing_credentials_warning_text(log_tag) + "\n")
    mark_credentials_warning_delivered(session_id)


def read_hook_input(*, strict: bool = False) -> dict:
    """Claude Code passes a JSON event object on stdin. Fail-open to {}.

    The harness contract is always a JSON object, but `json.loads` will
    happily parse a top-level array/string/number/null too — every caller
    immediately does `ev.get(...)`, so a non-dict result must be coerced to
    `{}` here rather than left to raise `AttributeError` in six different
    call sites. Found while adding `test_decision_shape_gate.py`: the fix
    was first patched locally into that one hook's own stdin-parsing inline
    copy, which is the "extend the mechanism that already generalizes, not a
    parallel one" mistake CLAUDE.md names — moved here so every caller of
    this shared helper gets it, not just one.

    When strict is true, reject missing, malformed, or non-object input so a
    caller guarding a specific tool can deny an event it cannot identify.
    """
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            if strict:
                raise ValueError("empty hook stdin")
            return {}
        ev = json.loads(raw)
        if not isinstance(ev, dict):
            if strict:
                raise ValueError("hook stdin must be a JSON object")
            return {}
        return ev
    except Exception as exc:  # noqa: BLE001 — strict callers fail closed
        if strict:
            raise ValueError("could not parse hook stdin") from exc
        log(f"could not parse hook stdin: {exc}")
        return {}


def state_dir() -> Path:
    # CLAUDE_PROJECT_DIR is set by Claude Code but by no other harness (Codex
    # sets neither it nor an equivalent). Falling back to cwd would key this
    # hook's state on whatever directory a Codex hook happened to run from —
    # unstable across invocations rather than tied to the checkout this file
    # ships in. Resolve from THIS FILE's own location instead, matching
    # session_rule_index.py's "never cwd/CLAUDE_PROJECT_DIR" rule, so a
    # harness that never sets the env var still gets one stable state root.
    root = os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).resolve().parent.parent.parent
    d = Path(root) / ".claude" / ".session_state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_path(session_id: str) -> Path:
    safe = "".join(c for c in (session_id or "unknown") if c.isalnum() or c in "-_")
    return state_dir() / f"{safe or 'unknown'}.json"


def load_state(session_id: str) -> dict:
    p = state_path(session_id)
    if p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:  # noqa: BLE001
            return {}
    return {}


def save_state(session_id: str, state: dict) -> None:
    try:
        state_path(session_id).write_text(json.dumps(state))
    except Exception as exc:  # noqa: BLE001
        log(f"could not persist state: {exc}")


# ---------------------------------------------------------------------------
# Transcript inspection — the source of truth for "did this session write?"
# ---------------------------------------------------------------------------
def scan_transcript(transcript_path: str | None) -> dict:
    """Walk the JSONL transcript and summarize integrity-relevant signals.

    Returns: {turns: int, wrote_domain: bool, bound_plan: bool, bound_task: bool,
    captured_learning: bool, captured_conversation: bool, write_types: set,
    last_event_uuid: str}
    `last_event_uuid` is the `uuid` of the last transcript row that carries
    one (sanitized; "" when none does). It identifies WHICH stop this is, so
    the harness_event idempotency key is stable for a retry of the same stop
    and distinct for the next one — see `harness_event_idempotency_key`.
    `turns` counts transcript user/assistant events (a liveness signal only).
    `captured_conversation` is the per-state-change capture signal: True when
    any Neotoma write stored a conversation / conversation_message /
    agent_message entity (alone or alongside the domain entities of the same
    store call). Operator ruling 2026-10-27 (agent_policy
    ent_cc109b186805de3d5e141eca): write per state change, not per turn, so
    the integrity test asks whether capture exists, never for a row per turn.
    Fail-open: an unreadable transcript yields a conservative no-op summary
    (turns=0, wrote_domain=False) so the finalizer does not block on it.
    """
    summary = {
        "turns": 0, "wrote_domain": False, "bound_plan": False,
        "bound_task": False, "captured_learning": False,
        "captured_conversation": False, "write_types": set(),
        "last_event_uuid": "",
    }
    if not transcript_path or not os.path.exists(transcript_path):
        return summary
    try:
        with open(transcript_path, "rb") as fh:
            for line in _iter_rows(fh):
                ev = _parse_row(line)
                if not isinstance(ev, dict):
                    continue
                row_uuid = _row_event_uuid(ev)
                if row_uuid:
                    summary["last_event_uuid"] = row_uuid
                _inspect_event(ev, summary)
    except Exception as exc:  # noqa: BLE001
        log(f"transcript scan failed (fail-open): {exc}")
    return summary


def _inspect_event(ev: dict, summary: dict) -> None:
    role = ev.get("role") or ev.get("type")
    if role in ("user", "assistant"):
        summary["turns"] += 1
    # Tool uses may be nested in message content blocks.
    for block in _iter_tool_uses(ev):
        name = (block.get("name") or "").lower()
        if not name:
            continue
        is_neotoma_write = (
            "store" in name or "correct" in name
            or "create_relationship" in name or "submit_" in name
        )
        if not is_neotoma_write:
            continue
        payload = block.get("input") or {}
        etypes = _entity_types_in(payload)
        # A write counts as domain (non-bookkeeping) if it touches any type
        # outside the bookkeeping set, OR it's a correct/relationship/submit
        # on a domain entity. Plan binding is detected from any plan touch.
        domain_types = etypes - BOOKKEEPING_TYPES
        if etypes & BOOKKEEPING_TYPES:
            summary["captured_conversation"] = True
        if "plan" in etypes or _mentions_plan(payload):
            summary["bound_plan"] = True
        # Plan-optionality (task-spine plan): a session may anchor to a TASK
        # instead of a plan. A PART_OF link alongside a task entity counts.
        if _mentions_task_binding(payload):
            summary["bound_task"] = True
        if etypes & LEARNING_TYPES:
            summary["captured_learning"] = True
        if domain_types or "correct" in name or "submit_" in name or "create_relationship" in name:
            # create_relationship between two bookkeeping msgs is itself
            # bookkeeping; only count it as domain if a non-bookkeeping id appears.
            if "create_relationship" in name and not domain_types and not _mentions_plan(payload):
                continue
            summary["wrote_domain"] = True
            summary["write_types"].update(domain_types)


def _iter_tool_uses(ev: dict):
    content = ev.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                yield block
    msg = ev.get("message")
    if isinstance(msg, dict):
        yield from _iter_tool_uses(msg)


def _entity_types_in(payload: dict) -> set:
    types: set = set()
    if not isinstance(payload, dict):
        return types
    if isinstance(payload.get("entity_type"), str):
        types.add(payload["entity_type"])
    for ent in payload.get("entities", []) or []:
        if isinstance(ent, dict) and isinstance(ent.get("entity_type"), str):
            types.add(ent["entity_type"])
    return types


def _mentions_plan(payload: dict) -> bool:
    blob = json.dumps(payload) if payload else ""
    return '"plan"' in blob or "plan_id" in blob or DEFAULT_PLAN_ID in blob


def _mentions_task_binding(payload: dict) -> bool:
    """True when a write anchors the session to a task: a PART_OF relationship
    alongside a task entity in the same payload (the 'self-contained task stands
    alone' case). Loose by design, mirroring _mentions_plan — the goal is not to
    flag a session that legitimately anchored its work to a task instead of a
    plan. Linking to a pre-existing task by id alone is not detected here."""
    if not isinstance(payload, dict):
        return False
    rels = payload.get("relationships") or []
    has_part_of = any(
        "part_of" in str(r.get("relationship_type", "")).lower()
        for r in rels
        if isinstance(r, dict)
    )
    return has_part_of and "task" in _entity_types_in(payload)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect rather than following it.

    Security/arch/QA finding on PR #1298 (round 4, confirmed with a live
    two-loopback-server reproduction): stdlib's default
    `HTTPRedirectHandler` follows 301/302/303 for a POST and forwards the
    original request's headers verbatim — including `Authorization` — to
    whatever origin the `Location` header names, with no same-origin check.
    `base_url` is trusted local config (env or ~/.config/neotoma/.env), but
    nothing upstream constrains where a *response* from that configured
    endpoint can redirect to: a compromised/misconfigured endpoint, an
    on-path proxy, or a hijacked DNS resolution is enough to exfiltrate the
    bearer token to an arbitrary third-party origin, silently.

    The `/store` endpoint this hook calls has no legitimate reason to
    redirect at all, so the fix is to refuse redirects outright rather than
    attempt a same-origin allowance (which would still need to get the
    origin comparison exactly right to avoid the same class of bug). Raising
    from every `redirect_request` override makes `urlopen` propagate the
    redirect as a normal `HTTPError`, caught by the existing best-effort
    `except Exception` below — so a redirecting endpoint degrades to "audit
    emission failed, non-fatal" exactly like any other transport failure,
    never a followed cross-origin request.

    Same fix, same bug class, as `_RefuseRedirect` in
    `lib/daemon_runtime/policy_skill_renderer.py` (ateles#1268 round 3,
    Falco security) — that module's own docstring cites it as precedent.
    Not imported from here: `.claude/hooks/*.py` is deliberately stdlib-only
    with no imports from `lib/` (see this file's module docstring), so the
    two Neotoma-bearer-token callers in this checkout each carry their own
    ~10-line copy rather than share a module across that boundary. If a
    third caller needs this, that is the trigger to extract a genuinely
    shared, dependency-free helper both sides can import.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802 - stdlib API
        raise _RedirectRefused(
            newurl, code, f"refusing to follow redirect ({msg})", headers, fp,
        )


class _RedirectRefused(urllib.error.HTTPError):
    """Raised ONLY by `_NoRedirectHandler`, so a refused redirect is told
    apart from a genuine 3xx by type rather than by message text."""


# Installed as the module-level default opener so the existing
# `urllib.request.urlopen(req, timeout=...)` call site — and every test that
# monkeypatches `si.urllib.request.urlopen` directly, the pre-existing
# convention throughout this suite — keeps working unchanged, while the
# redirect refusal applies whenever the REAL opener is used.
urllib.request.install_opener(urllib.request.build_opener(_NoRedirectHandler))


# ---------------------------------------------------------------------------
# harness_event audit emission (best-effort, fail-open, non-blocking)
# ---------------------------------------------------------------------------
#
# WHY A DETACHED SENDER. The POST used to run inline in the hook process with
# an 8 s timeout. When the Neotoma instance is slow to accept writes (its
# write lock can be held for most of a minute), that stalled every Stop by up
# to 8 s, then timed out anyway — and because the idempotency key carried a
# wall-clock timestamp, any later retry wrote a DUPLICATE row instead of
# being deduplicated. Two changes close both halves:
#
#   1. The key is stable per logical event (`harness_event_idempotency_key`):
#      a retry of the same stop reproduces it, the next stop does not.
#   2. The POST runs in a DETACHED child process (`_launch_sender`). A hook is
#      a short-lived process, so an in-process thread would die with it; the
#      child is started in its own session (`start_new_session=True`), holds
#      none of the hook's stdio (so the harness, which reads the hook's
#      stdout/stderr to EOF, is never kept waiting on it), and does the POST
#      with a 60 s per-attempt wall-clock deadline plus one same-key retry on
#      transient errors only. The child's whole lifetime is capped as well
#      (`sender_lifetime_s`), so a slow-drip response or a hung DNS lookup
#      cannot keep it alive.
#
# The hook's own enforcement decision never depends on the POST: it is made
# synchronously from the transcript before and regardless of emission.
#
# Credentials reach the child ONLY on its stdin, never on its argv (readable
# by every local user through the process table) and never in its
# environment (readable by the same user through process inspection). The
# child's environment is an allowlist (`_SENDER_ENV_ALLOWLIST`), so no other
# secret the hook happens to hold rides along into a process that can
# outlive it. A bearer containing a control character is refused before any
# child starts: http.client would echo it inside an exception message.
#
# Diagnostics go to a 0600 per-checkout log and carry the idempotency key, an
# exception TYPE and an HTTP status code — never an exception message, which
# can quote request headers.

HARNESS_EVENT_POST_TIMEOUT_S = 60  # per attempt, enforced as a wall-clock deadline
HARNESS_EVENT_POST_ATTEMPTS = 2  # first try + one retry with the SAME key
HARNESS_EVENT_RETRY_BACKOFF_S = 2
_SENDER_LIFETIME_SLACK_S = 10
HARNESS_EVENT_SENDER_MAX_LIFETIME_S = (
    HARNESS_EVENT_POST_ATTEMPTS * HARNESS_EVENT_POST_TIMEOUT_S
    + (HARNESS_EVENT_POST_ATTEMPTS - 1) * HARNESS_EVENT_RETRY_BACKOFF_S
    + _SENDER_LIFETIME_SLACK_S
)
_SENDER_PATH = Path(__file__).resolve().parent / "_harness_event_sender.py"
_SENDER_LOG_NAME = "harness_event_sender.log"
_SENDER_LOG_MAX_BYTES = 512 * 1024
_DISCRIMINATOR_MAX_LEN = 80
_TRANSCRIPT_TAIL_BYTES = 256 * 1024
# What the sender process needs: an interpreter search path, a home and
# temp dir, locale, CA-bundle overrides, and the proxy variables urllib
# already honoured when the POST ran inside the hook.
_SENDER_ENV_ALLOWLIST = (
    "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
    "NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy",
    "SYSTEMROOT",
)


def _safe_discriminator(value) -> str:
    """Reduce an untrusted transcript value to a key-safe token, or ""."""
    if not isinstance(value, str):
        return ""
    cleaned = "".join(c for c in value if c.isalnum() or c in "-_")
    return cleaned[:_DISCRIMINATOR_MAX_LEN]


def _iter_rows(binary_fh):
    """The single definition of "what is one transcript row": a run of bytes
    ending at b"\n", decoded as UTF-8 with replacement. Both
    `scan_transcript` (whole file) and `transcript_event_discriminator`
    (tail bytes, wrapped in `io.BytesIO`) iterate through it, so the two
    cannot disagree about where a row ends. Iterating a BINARY handle splits
    on b"\n" only; `str.splitlines()` and text-mode iteration would also
    split on U+2028, U+2029, U+0085 and a bare CR, all of which can appear
    raw inside a row (Node's JSON.stringify leaves U+2028 unescaped), cutting
    that row into fragments that do not parse."""
    for raw in binary_fh:
        yield raw.decode("utf-8", errors="replace")


def _row_event_uuid(row) -> str:
    """The sanitized `uuid` of one parsed transcript row, or "" when the row
    carries none. The single definition of "which rows identify a stop":
    `scan_transcript` (forward, last non-empty wins) and
    `transcript_event_discriminator` (backward, first non-empty wins) both
    call it, so the two can never disagree about a row."""
    if not isinstance(row, dict):
        return ""
    return _safe_discriminator(row.get("uuid"))


def _parse_row(line: str):
    line = line.strip()
    if not line:
        return None
    try:
        return json.loads(line)
    except Exception:  # noqa: BLE001
        return None


def transcript_event_discriminator(transcript_path: str | None) -> str:
    """The `uuid` of the last transcript row that carries one, sanitized —
    the same answer `scan_transcript(...)["last_event_uuid"]` gives.

    This is the per-stop discriminator for the harness_event idempotency key.
    At Stop time the transcript ends at the turn being stopped, so re-running
    the same stop reads the same last row (same key), while the next stop —
    including a stop after a blocked one, which appends the model's
    follow-up — ends at a newer row (new key).

    Reads only the last `_TRANSCRIPT_TAIL_BYTES` and walks it backwards, so a
    caller that does not already scan the transcript (`decision_shape_gate.py`)
    pays for one small read, not another full parse. Only when that tail holds
    no complete uuid row does it fall back to one forward pass. Never raises;
    "" when the transcript is absent, unreadable, or carries no uuid, in which
    case the caller falls back to the timestamp key shape.
    """
    if not transcript_path:
        return ""
    try:
        with open(transcript_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - _TRANSCRIPT_TAIL_BYTES)
            fh.seek(start)
            lines = list(_iter_rows(io.BytesIO(fh.read())))
        if start > 0 and lines:
            lines = lines[1:]  # the first line of a mid-file read may be partial
        for line in reversed(lines):
            found = _row_event_uuid(_parse_row(line))
            if found:
                return found
        if start == 0:
            return ""
        last = ""
        with open(transcript_path, "rb") as fh:
            for line in _iter_rows(fh):
                found = _row_event_uuid(_parse_row(line))
                if found:
                    last = found
        return last
    except Exception:  # noqa: BLE001 — fail open to the fallback key shape
        return ""


def harness_event_idempotency_key(idempotency_slug: str, discriminator: str = "") -> str:
    """`harness-event-{slug}-{discriminator}` when a stable discriminator is
    known — the same logical event always yields the same key, so a retried
    POST is deduplicated server-side rather than written twice. With no
    discriminator, the previous `harness-event-{slug}-{unix_seconds}` shape
    is kept unchanged."""
    disc = _safe_discriminator(discriminator)
    if disc:
        return f"harness-event-{idempotency_slug}-{disc}"
    return f"harness-event-{idempotency_slug}-{int(time.time())}"


def _has_control_char(value: str) -> bool:
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in value)


def credentials_have_control_char(base_url: str, token: str) -> bool:
    """True when a complete pair holds a control character and so would be
    refused before any sender starts (see `emit_harness_event_raw`)."""
    return _has_control_char(token) or _has_control_char(base_url)


def sender_lifetime_s(payload: dict) -> int:
    """Hard cap on the detached sender's whole lifetime, in seconds: every
    attempt's deadline plus the backoffs plus slack, never more than
    `HARNESS_EVENT_SENDER_MAX_LIFETIME_S`. Used by the sender as an alarm,
    a backstop to the per-attempt deadline in `_post_with_deadline`."""
    try:
        timeout = float(payload.get("timeout") or HARNESS_EVENT_POST_TIMEOUT_S)
        attempts = max(1, int(payload.get("attempts") or HARNESS_EVENT_POST_ATTEMPTS))
        backoff = float(payload.get("backoff", HARNESS_EVENT_RETRY_BACKOFF_S))
        total = attempts * timeout + (attempts - 1) * backoff + _SENDER_LIFETIME_SLACK_S
    except Exception:  # noqa: BLE001
        return HARNESS_EVENT_SENDER_MAX_LIFETIME_S
    return max(1, min(int(total) + 1, HARNESS_EVENT_SENDER_MAX_LIFETIME_S))


def _sender_log_path() -> str:
    try:
        return str(state_dir() / _SENDER_LOG_NAME)
    except Exception:  # noqa: BLE001
        return ""


def _sender_env() -> dict[str, str]:
    return {k: os.environ[k] for k in _SENDER_ENV_ALLOWLIST if k in os.environ}


def _launch_sender(payload: dict):
    """Start the detached sender and hand it `payload` on stdin. Returns the
    `Popen` (production callers ignore it; tests wait on it). Never blocks on
    the network; a failure to start raises to the caller, which swallows it.
    """
    proc = subprocess.Popen(  # noqa: S603 — fixed argv, no shell, no secrets
        [sys.executable or "python3", "-I", str(_SENDER_PATH)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
        env=_sender_env(),
        cwd=str(_SENDER_PATH.parent),
    )
    try:
        if proc.stdin is not None:
            proc.stdin.write(json.dumps(payload).encode())
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:  # noqa: BLE001
            pass
    return proc


def _append_sender_log(log_path: str, line: str) -> None:
    """Best-effort diagnostic for the detached sender, whose stderr is
    /dev/null. The file is created 0600 (and an existing file is tightened to
    0600) because it lives beside session state other users must not read.
    Past `_SENDER_LOG_MAX_BYTES` it is rotated to ONE `.1` file, so history
    survives exactly when failures are frequent. Callers pass fixed text,
    the idempotency key, exception type names and status codes only — never
    an exception message or a credential."""
    if not log_path:
        return
    try:
        p = Path(log_path)
        try:
            if p.stat().st_size > _SENDER_LOG_MAX_BYTES:
                rotated = p.with_name(p.name + ".1")
                os.replace(p, rotated)
                os.chmod(rotated, 0o600)
        except FileNotFoundError:
            pass
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(p), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            os.write(fd, f"{stamp} {line}\n".encode("utf-8", errors="replace"))
        finally:
            os.close(fd)
    except Exception:  # noqa: BLE001
        pass


def _describe_exc(exc: BaseException) -> str:
    """Exception type, plus the HTTP status or the wrapped reason's type.
    Deliberately never `str(exc)`: http.client quotes a rejected header value
    — `Bearer <token>` — inside its exception message."""
    name = type(exc).__name__
    if isinstance(exc, urllib.error.HTTPError):
        return f"{name} {exc.code}"
    reason = getattr(exc, "reason", None)
    if isinstance(exc, urllib.error.URLError) and isinstance(reason, BaseException):
        return f"{name}({type(reason).__name__})"
    return name


class HarnessEventDeadlineExceeded(TimeoutError):
    """One POST attempt outlived its wall-clock deadline."""


def _post_once(base_url: str, token: str, body: dict, timeout: float) -> None:
    req = urllib.request.Request(
        f"{base_url}/store",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
        method="POST",
    )
    # The module-level opener installed above refuses redirects rather than
    # following them with the Authorization header attached — see
    # _NoRedirectHandler. The sender imports this module, so the refusal
    # holds in the detached child too.
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()


def _post_with_deadline(base_url: str, token: str, body: dict, timeout: float) -> None:
    """One attempt, bounded by WALL-CLOCK time. urlopen's `timeout` is per
    socket operation, so a response trickled a byte at a time, or a DNS
    lookup (which it does not cover at all), can hold an attempt open far
    longer. The attempt runs in a daemon thread joined with `timeout`; if it
    is still running, the attempt is abandoned as a deadline failure. The
    abandoned thread cannot keep the process alive (daemon), and a retry
    reuses the same key and the IDENTICAL body, so a late success of the
    abandoned attempt is deduplicated server-side.

    ASSUMPTION worth knowing: that dedup rests on Neotoma's unique content
    hash on sources (`sources(content_hash, user_id)`), which identical bodies
    share; the `idempotency_key` alone is not guarded by a unique index
    server-side. A body that ever varied between attempts (a timestamp, a
    counter) would lose the protection, so the body is built once per stop
    and never rebuilt per attempt."""
    outcome: dict = {}

    def _run() -> None:
        try:
            _post_once(base_url, token, body, timeout)
            outcome["ok"] = True
        except BaseException as exc:  # noqa: BLE001 — re-raised in the caller
            outcome["exc"] = exc

    worker = threading.Thread(target=_run, name="harness-event-post", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise HarnessEventDeadlineExceeded()
    if "exc" in outcome:
        raise outcome["exc"]


def _is_retryable(exc: BaseException) -> bool:
    """Transient errors only: a 5xx, 408 or 429, a timeout (including the
    wall-clock deadline), or a transport failure. A 4xx, a malformed request
    (ValueError and friends) or anything unexpected is not retried. A
    refused redirect never reaches here — `deliver_harness_event` stops on
    it first."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500 or exc.code in (408, 429)
    return isinstance(exc, (OSError, http.client.HTTPException))


def deliver_harness_event(payload: dict) -> None:
    """Run in the detached sender: POST `payload["body"]` with a per-attempt
    wall-clock deadline and at most one retry, on transient errors only,
    carrying the SAME idempotency key. Never raises.

    The same body (and so the same key) is resent on retry, so a first
    attempt that timed out client-side but landed server-side is
    deduplicated rather than duplicated. A row that fails every attempt is
    dropped; the sender log line (with its key) is the only trace.
    """
    log_tag = str(payload.get("log_tag") or "harness-event")
    log_path = str(payload.get("log_path") or "")
    key = "?"
    try:
        body = payload.get("body")
        if isinstance(body, dict):
            key = str(body.get("idempotency_key") or "?")[:200]
        base_url = str(payload.get("base_url") or "")
        token = str(payload.get("token") or "")
        timeout = float(payload.get("timeout") or HARNESS_EVENT_POST_TIMEOUT_S)
        attempts = max(1, int(payload.get("attempts") or HARNESS_EVENT_POST_ATTEMPTS))
        backoff = float(payload.get("backoff", HARNESS_EVENT_RETRY_BACKOFF_S))
        if not base_url or not token or not isinstance(body, dict):
            _append_sender_log(
                log_path, f"[{log_tag}] sender got an incomplete payload; skipped; key={key}",
            )
            return
        last_exc: BaseException | None = None
        for attempt in range(1, attempts + 1):
            try:
                _post_with_deadline(base_url, token, body, timeout)
                return
            except _RedirectRefused as exc:
                _append_sender_log(
                    log_path,
                    f"[{log_tag}] harness_event emission failed (non-fatal): refused "
                    f"a redirect ({exc.code}) rather than forwarding credentials "
                    f"cross-origin; key={key}",
                )
                return
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
            if attempt >= attempts or not _is_retryable(last_exc):
                _append_sender_log(
                    log_path,
                    f"[{log_tag}] harness_event emission failed (non-fatal) after "
                    f"{attempt} attempt(s): {_describe_exc(last_exc)}; key={key}",
                )
                return
            time.sleep(backoff)
    except Exception as exc:  # noqa: BLE001 — the sender must never raise
        _append_sender_log(
            log_path,
            f"[{log_tag}] sender error (non-fatal): {_describe_exc(exc)}; key={key}",
        )


def emit_harness_event_raw(
    idempotency_slug: str, entity_fields: dict, log_tag: str = "harness-event",
    session_id: str = "", suppress_stderr_warning: bool = False,
    discriminator: str = "",
) -> None:
    """Hand one `harness_event` entity to a detached sender that POSTs it to
    Neotoma, and return immediately. Shared by every Stop hook in this
    checkout that emits an audit row — `emit_harness_event` below
    (session-integrity) and `decision_shape_gate.py`'s decision-shape check.

    The idempotency key is `harness_event_idempotency_key(idempotency_slug,
    discriminator)`: `harness-event-{slug}-{discriminator}` when the caller
    passes a stable per-event discriminator (both current callers pass the
    transcript's last row uuid), else the previous
    `harness-event-{slug}-{unix_seconds}` shape.
    `entity_fields` is merged onto the required `entity_type`/`harness` keys
    as-is, so each caller owns its own event vocabulary (e.g. `event_type`,
    `integrity_status`) rather than this function imposing one shape on all
    callers — the two current callers intentionally use different schemas for
    what "the outcome" means (a tri-state enum vs. a bool + finding list).
    `log_tag` names the caller in diagnostics, so a missing-token or
    network-failure line points at the hook that actually failed rather than
    always reading "[session-integrity]" regardless of which hook called in.
    Network diagnostics come from the detached sender and land in
    `.claude/.session_state/harness_event_sender.log`, since the sender has
    no stderr the harness reads.
    `session_id`, when given, scopes the once-per-session missing-credentials
    warning (see `_warn_missing_credentials_once`) — omitted, the warning is
    still printed but not deduplicated across calls. `suppress_stderr_warning`
    lets a caller that will present the SAME notice itself on a different
    surface (`stop_finalizer.py`'s `systemMessage`) skip this function's own
    stderr write entirely, rather than racing to be the first to mark
    delivery — the caller remains responsible for calling
    `mark_credentials_warning_delivered` itself, only after its own
    presentation actually succeeds.

    CREDENTIALS (ateles#1261 follow-up, audit ent_b66293f0dcc8c887d4fdbeae):
    `neotoma_credentials()` checks for a complete environment pair first,
    then a complete ~/.config/neotoma/.env pair — the same fallback file
    `sync_skills.py` / `session_language.py` already use. It never combines
    an endpoint and bearer from different sources without an explicit verified
    binding. When neither source is complete, this emits one VISIBLE warning
    per session (not a silent skip) and returns without starting a sender.
    A pair containing a control character is refused here, before any child
    starts, with one log line naming only the key. The pair reaches the
    sender only on its stdin (see the section comment).

    Schema 689230f4-cd83-49b6-baa7-a752cf70629d. Best-effort and non-blocking:
    a failure to start the sender is logged and swallowed, and the POST
    itself can never delay or fail the hook.
    """
    base_url, token = neotoma_credentials()
    if not base_url or not token:
        if not suppress_stderr_warning:
            _warn_missing_credentials_once(session_id, log_tag)
        return
    key = harness_event_idempotency_key(idempotency_slug, discriminator)
    if credentials_have_control_char(base_url, token):
        if not suppress_stderr_warning and not credentials_warning_already_delivered(session_id):
            sys.stderr.write(unusable_credentials_warning_text(log_tag) + "\n")
            mark_credentials_warning_delivered(session_id)
        _append_sender_log(
            _sender_log_path(),
            f"[{log_tag}] harness_event emission skipped (non-fatal): the Neotoma "
            f"credential pair contains a control character; key={key}",
        )
        return
    body = {
        "idempotency_key": key,
        "observation_source": "workflow_state",
        "entities": [{
            "entity_type": "harness_event",
            "harness": "claude_code",
            **entity_fields,
        }],
    }
    try:
        _launch_sender({
            "base_url": base_url,
            "token": token,
            "body": body,
            "log_tag": log_tag,
            "log_path": _sender_log_path(),
            "timeout": HARNESS_EVENT_POST_TIMEOUT_S,
            "attempts": HARNESS_EVENT_POST_ATTEMPTS,
            "backoff": HARNESS_EVENT_RETRY_BACKOFF_S,
        })
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(
            f"[{log_tag}] harness_event emission failed (non-fatal): could not "
            f"start the detached sender: {type(exc).__name__}; key={key}\n"
        )


def emit_harness_event(
    session_id: str, summary: dict, integrity_status: str,
    suppress_stderr_warning: bool = False,
) -> None:
    """Write one harness_event recording the session integrity outcome.

    Schema 689230f4-cd83-49b6-baa7-a752cf70629d. Best-effort: no token or a
    network error is logged and swallowed — never blocks the hook (enforced
    by emit_harness_event_raw). `suppress_stderr_warning` forwards to
    `emit_harness_event_raw` — see its docstring; used by `stop_finalizer.py`,
    which presents the missing-credentials notice itself via `systemMessage`.
    The idempotency discriminator is `summary["last_event_uuid"]` (set by
    `scan_transcript`), so a retry of the same stop reuses the same key.
    """
    emit_harness_event_raw(f"session-integrity-{session_id}", {
        "event_type": "session_integrity_check",
        "session_id": session_id,
        "integrity_status": integrity_status,  # integral | violated | exempt
        "turns": summary.get("turns", 0),
        "wrote_domain": summary.get("wrote_domain", False),
        "bound_plan": summary.get("bound_plan", False),
        "bound_task": summary.get("bound_task", False),
        "captured_learning": summary.get("captured_learning", False),
        "write_types": sorted(summary.get("write_types", []) or []),
    }, log_tag="session-integrity", session_id=session_id,
        suppress_stderr_warning=suppress_stderr_warning,
        discriminator=str(summary.get("last_event_uuid") or ""))
