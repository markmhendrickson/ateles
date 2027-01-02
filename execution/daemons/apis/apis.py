#!/usr/bin/env python3
"""
Apis — Ateles universal task dispatcher daemon.

Apis genus: honeybees. T3 daemon in the Ateles swarm.

Subscribes to Neotoma task events and dispatches to appropriate T4 agents
based on domain tags. Replaces Monedula's task-dispatch scope; Monedula
retains its payment-execution and calendar-detection logic.

Dispatch routing:
  task.created   → tag inference + subprocess dispatch to domain handler
  task.updated   → check for status transitions (e.g. approved → execute)
  task.due_today → remind operator; auto-execute if APIS_AUTO_EXECUTE=1

AAuth sub: apis@ateles-swarm
Startup sequence (T3 daemon pattern):
  1. Load env from ~/.config/neotoma/.env
  2. Load agent_definition from Neotoma via lib/daemon_runtime
  3. Load AAuth signer
  4. Load priority_rubric from Neotoma via lib/notify
  5. Subscribe to Neotoma SSE and dispatch events

Environment variables:
  NEOTOMA_BEARER_TOKEN        Neotoma API auth token (local-scoped)
  NEOTOMA_BEARER_TOKEN_PROD   Prod-scoped token; auto-promoted to
                              NEOTOMA_BEARER_TOKEN when NEOTOMA_BASE_URL is remote
  NEOTOMA_BASE_URL            Neotoma API base URL
  TELEGRAM_BOT_TOKEN          Telegram bot token
  TELEGRAM_CHAT_ID            Telegram chat ID
  TELEGRAM_TOPIC_APIS         Telegram topic ID for Apis notifications (optional)
  APIS_AGENT_DEFINITION_ID    Neotoma entity ID for Apis's agent_definition (optional)
  APIS_DRY_RUN                Set to "1" to log events without dispatching agents
  APIS_AUTO_EXECUTE           Set to "1" to auto-execute due tasks (default: notify only)
  APIS_HARNESS_PROVIDERS      Ordered subscription-backed CLIs to balance across
                              (default: claude,codex,cursor).
  APIS_HARNESS_HEADROOM       JSON estimates of remaining bundled-plan capacity,
                              e.g. {"claude":0.2,"codex":0.8,"cursor":0.6}.
  APIS_HARNESS_HEADROOM_FILE  Live JSON override read before every dispatch
                              (default: ~/.config/ateles/harness-headroom.json).
  APIS_HARNESS_MIN_HEADROOM   Hold out providers at/below this score (default: .05).
  APIS_HARNESS_COOLDOWN_SECONDS
                              Hold-out after quota/auth/launch failure (default: 3600).
  APIS_USAGE_GATE             "off" disables the usage gate (default on): a Claude
                              reading that is missing, malformed or older than
                              APIS_USAGE_STALE_SECONDS (1800) refuses new frontier
                              dispatch, as does weekly use at/above the pace line
                              (APIS_USAGE_WEEKLY_CEILING_PERCENT=60 x elapsed
                              fraction of the week + APIS_USAGE_PACE_BURST_PERCENT=10).
                              Local/mechanical work is never gated.
  APIS_USAGE_REFRESH_SECONDS  Age at which a dispatch first refreshes Claude's
                              reading via a minimal probe run (default: 600).
  APIS_USAGE_PROBE_BACKOFF_SECONDS
                              No automatic probe for this long after a failed one
                              (default: 300).
  APIS_USAGE_PROBE            "off" disables that probe (then keep the reading fed
                              with `harness_usage.py refresh`).
  APIS_CLAUDE_BIN             Claude CLI path (default: autodetect on PATH).
  APIS_CODEX_BIN              Codex CLI path (defaults to ChatGPT app, then PATH).
  APIS_CURSOR_BIN             Cursor Agent CLI path (default: cursor-agent on PATH).
  APIS_ALLOW_METERED_HARNESS  "1" permits usage-based API-key fallback. Default 0:
                              API keys are removed and capped plans fail over/queue.
  APIS_DISPATCH_TIMEOUT       Per-dispatch timeout in seconds (default: 1800)
  APIS_CHECKPOINT_DENIAL_DIR  Required absolute shared-state directory for
                              durable replay-denial markers
  APIS_CHECKPOINT_REQUIRED_APPROVER_SUB
                              AAuth subject whose signed status observation may
                              release a checkpoint (default: ateles@ateles-swarm)
  APIS_CHECKPOINT_REQUIRED_APPROVER_JKT
                              Required RFC 7638 thumbprint for that resolver;
                              missing configuration mints no release authority
  APIS_CHECKPOINT_PRODUCER_JKT
                              Required RFC 7638 thumbprint of apis.jwk.json;
                              missing or mismatched configuration mints no
                              checkpoint authority
  APIS_CHECKPOINT_PRODUCER_ISS
                              Issuer for Apis's RFC 9421 checkpoint-creation
                              proof (default: https://markmhendrickson.com)
  ATELES_REPO_PATH            Local path to ateles clone (default: ~/repos/ateles)

Task reconciliation sweep (ateles#586 — see task_reconciler.py):
  APIS_RECONCILE_ENABLED      "1" runs the level-triggered sweep that dispatches
                              `pending` tasks the SSE create path never saw.
                              Default 0 (off) — the first pass meets a backlog.
  APIS_RECONCILE_INTERVAL_SECONDS  Sweep cadence (default: 900)
  APIS_RECONCILE_MAX_PER_SWEEP     Max dispatches per pass (default: 5)
  APIS_RECONCILE_GRACE_SECONDS     Min task age before eligible (default: 900)
  APIS_RECONCILE_QUERY_LIMIT       Rows fetched per page (default: 500)
  APIS_RECONCILE_PAGES_PER_SWEEP   Pages walked per pass (default: 5)

GitHub trigger layer (ateles#80 — see github_gateway.py / swarm_dispatch.py):
  APIS_GITHUB_WEBHOOK_SECRET       HMAC secret for the GitHub webhook
  APIS_GITHUB_WEBHOOK_SECRET_NEXT  Incoming value during a staged rotation
                                   (rotate_swarm_secret.py) — admitted
                                   alongside the current secret; empty
                                   outside a rotation
  APIS_GITHUB_WEBHOOK_PORT    Webhook listen port (default: 8742)
  APIS_PANEL_MAX              Max review panelists per PR (default: 6)
  APIS_PANEL_SWEEP_INTERVAL_S Seconds between repeating sweeps that re-drive
                              stranded labelled-PR review panels while Apis
                              runs (default: 600). 0 turns the repeating sweep
                              off; a value that is not a whole number (or is
                              negative) also turns it off, with a warning
  APIS_AUTONOMY_AUTO_MERGE    "1" lets the dispatcher merge after verified
                              review receipt + CI (default: 0 — checkpoint)
  APIS_CLOUD_ONLY             Cloud-only mode (cloud_only.py). Unset, "", "0"
                              or "false" is off; any other value is on. On: no
                              model, agent or release process starts on this
                              host (Fly launches are unchanged). Only Fly orphan
                              settlement runs at start-up; other catch-up and
                              clean-up stays off. Live events
                              are still handled. See docs/cloud_hosting.md
  GITHUB_TOKEN                Token for changed-files / issue-comment reads
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
from datetime import datetime, timedelta, timezone
from enum import Enum
import functools
import hashlib
import logging
import math
import os
import re
import stat
import sys
import threading
import time
import traceback
import weakref
from pathlib import Path


# ── Env bootstrap (launchd does not source shell profiles) ───────────────────
# Skipped under pytest (ateles#1285): this module is imported directly by
# several test_*.py in this directory, and the operator's materialized dotenv
# carries operator-behaviour switches (e.g. ATELES_SWARM_REQUIRE_LABEL) as
# well as credentials — loading it unconditionally at import time silently
# turned those switches on for any test importing `apis`, on a machine where
# the file happens to exist, while CI (no such file) stayed green.
def _dotenv_should_load() -> bool:
    if (os.environ.get("ATELES_SKIP_DOTENV") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        return False
    if "pytest" in sys.modules or os.environ.get("PYTEST_CURRENT_TEST") is not None:
        return False
    return True


_NEOTOMA_ENV_FILE = Path.home() / ".config" / "neotoma" / ".env"
if _dotenv_should_load() and _NEOTOMA_ENV_FILE.exists():
    for _line in _NEOTOMA_ENV_FILE.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            _v = _v.strip()
            # Strip an inline ` # comment` from UNQUOTED values only. Without
            # this, a line like `FLAG=1  # note` yields the value "1  # note",
            # which silently breaks exact-match checks (e.g. `== "1"`). Quoted
            # values keep any `#` verbatim (it may be part of a token/secret).
            if _v[:1] not in ('"', "'") and " #" in _v:
                _v = _v.split(" #", 1)[0].strip()
            os.environ.setdefault(_k.strip(), _v.strip('"').strip("'"))


# Pick the bearer token that matches the instance we actually target. The shared
# ~/.config/neotoma/.env carries a LOCAL-scoped NEOTOMA_BEARER_TOKEN (the local
# server runs open / accepts that token), but the apis launchd plist overrides
# NEOTOMA_BASE_URL to prod — and the local token 401s against prod entity reads.
# When the effective base URL is a remote (non-local) host and a prod-scoped
# token is materialized, promote it to NEOTOMA_BEARER_TOKEN so every downstream
# module (which reads NEOTOMA_BEARER_TOKEN directly) authenticates against prod.
#
# Host classification fails SAFE: only a host we can positively identify as
# remote triggers promotion. Anything local, loopback, link-local, *.local, an
# unparseable URL, or an empty base URL is treated as local and left untouched —
# so the failure mode is "don't promote" rather than "promote a prod token at
# the wrong instance".
def _looks_local(base_url: str) -> bool:
    from urllib.parse import urlparse

    if not base_url:
        return True
    host = (urlparse(base_url).hostname or "").lower()
    if not host:
        return True  # unparseable → fail safe
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return True
    if host.endswith(".local") or host.endswith(".localhost"):
        return True
    # RFC1918 / link-local private ranges
    if host.startswith(("10.", "192.168.", "169.254.")):
        return True
    if host.startswith("172."):
        try:
            second = int(host.split(".")[1])
            if 16 <= second <= 31:
                return True
        except (IndexError, ValueError):
            pass
    return False


_base_url = os.environ.get("NEOTOMA_BASE_URL", "")
_prod_token = os.environ.get("NEOTOMA_BEARER_TOKEN_PROD", "").strip()
if not _looks_local(_base_url):
    if _prod_token:
        os.environ["NEOTOMA_BEARER_TOKEN"] = _prod_token
        # NB: logging is configured below; emit via print to stderr so the
        # promotion is visible even at import time (redacted — name only).
        print(
            f"[apis] promoting NEOTOMA_BEARER_TOKEN_PROD for remote base URL "
            f"{_base_url}",
            file=sys.stderr,
        )
    else:
        print(
            f"[apis] WARNING: NEOTOMA_BASE_URL={_base_url} is remote but "
            f"NEOTOMA_BEARER_TOKEN_PROD is unset — using local-scoped token, "
            f"which will likely 401 against prod entity reads",
            file=sys.stderr,
        )

# ── Path bootstrap ────────────────────────────────────────────────────────────
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Daemons run as standalone scripts (`python apis.py`), so there is no parent
# package for relative imports. Add this daemon's own directory to sys.path so
# sibling modules (routing, a2a_executor, a2a_gateway) import as top-level.
_DAEMON_DIR = Path(__file__).resolve().parent
if str(_DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(_DAEMON_DIR))

from checkpoint_denial_store import (  # noqa: E402
    checkpoint_denial_marker_with_reason as _checkpoint_denial_marker_with_reason,
    require_checkpoint_denial_store as _require_checkpoint_denial_store,
    valid_checkpoint_denial_marker as _shared_valid_checkpoint_denial_marker,
)
from lib.daemon_runtime import (  # noqa: E402
    AAuthSigner,
    load_agent_definition_or_exit,
    enforce_status_or_exit,
    append_turn,
    assess_readiness,
    create_run_session,
    missing_request,
    score_confidence,
    send_run_email,
    update_run_session_status,
    write_assessment,
    BlastRadius,
    GateAction,
    GateDecision,
    NeotomaEvent,
    SSEClient,
    evaluate_gate,
    hydrate_snapshot,
    resolve_policy_for_agent,
    write_checkpoint_brief,
)
from lib.daemon_runtime import label_gate as _label_gate  # noqa: E402
from lib.daemon_runtime.action_type import (  # noqa: E402
    AGENT_ACTION_TYPE_PRIOR,
    SOURCE_AGENT_PRIOR,
    ResolvedActionType,
    infer_action_type_from_text,
    instruction_fields_for_gate,
    infer_dispatch_action_type,
    quoted_records_analysis,
    resolve_gate_action_type,
)
from lib.daemon_runtime.gating import (  # noqa: E402
    _fetch_entity,
    _snapshot_with_tenant,
    ExecutionPolicy,
    checkpoint_already_dispatched,
    checkpoint_effect_scope_with_reason,
    checkpoint_scope_permits_ordinary_effects,
    checkpoints_for_task,
    close_checkpoint_without_release,
    entity_record_digest,
    execution_policy_revision,
    fetch_checkpoint_record,
    fetch_entity_observations_strict,
    fetch_entity_user_id,
    fetch_task_record,
    fetch_task_snapshot,
    fetch_task_snapshot_and_version,
    mark_task_declined,
    read_authenticated_checkpoint_authorization,
    read_authenticated_checkpoint_resolution,
    read_verified_entity_owner,
    write_producer_assessment,
    read_checkpoint_resolution,
    query_all_entities,
    query_entities,
    require_fresh_checkpoint_approval,
    stamp_checkpoint_dispatched,
    CHECKPOINT_APPROVED_NO_RELEASE,
    CHECKPOINT_WRITE_ATTEMPT_TIMEOUT_SECONDS,
    CHECKPOINT_APPROVED_STATES,
    CHECKPOINT_AWAITING_OPERATOR,
    CHECKPOINT_REJECTED_STATES,
    CHECKPOINT_REQUIRES_FRESH_APPROVAL,
    CHECKPOINT_SUPERSEDED,
    supersede_checkpoint,
)
from lib.daemon_runtime.task_lifecycle import (  # noqa: E402
    CompletionOutcome,
    TaskStatus,
    complete_task_with_result,
    is_terminal,
    normalize as normalize_status,
    set_task_field_if_version,
    set_task_status,
)
from lib.daemon_runtime.artifact_contract import (  # noqa: E402
    InvalidRef,
    ParsedRef,
    artifact_gate_reason,
    body_shape_for_dispatch,
    classify_artifact_body,
    classify_gh_ref_failure,
    complete_reference_url,
    eng_spec_has_content,
    pr_url,
    alert_text,
    sanitize_text,
    infer_body_shape,
    parse_artifact_header,
    parse_github_ref,
    role_required_artifact,
    stdout_tail_for_reason,
    without_automatic_retry,
)
from lib import github_app_token  # noqa: E402
from lib.notify import Notifier, Priority  # noqa: E402
from lib.activity import ActivityLogger  # noqa: E402
from lib.daemon_runtime.neotoma_transient import RETRY_PAUSES_SECONDS  # noqa: E402

# ── Activity-log channel (CyphorhinusBot observation feed) ──────────────────
_activity = ActivityLogger(agent="apis")

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("apis")

# A checkpoint release only needs to wait until the task transition that
# authorizes execution is durably read back.  The harness run itself can last
# much longer than an MCP request, so detached runs need a strong reference and
# an exception-draining callback for the rest of the daemon process lifetime.
_background_dispatch_tasks: set[asyncio.Task[None]] = set()
_background_checkpoint_tasks: set[asyncio.Task[None]] = set()

# A timed-out lifecycle correction can still land after the HTTP client gives
# up. Keep the event loop free while waiting for its task record to catch up.
GATE_HOLD_PROOF_SECONDS = 60
GATE_HOLD_PROOF_INTERVAL_SECONDS = 12
GATE_HOLD_PROOF_MAX_READS = 5
_gate_holds_in_flight: set[str] = set()
_gate_holds_lock = threading.Lock()


@contextlib.contextmanager
def _gate_hold_proving(task_id: str):
    """Keep the recovery thread out until the gate finishes its hold write."""
    with _gate_holds_lock:
        _gate_holds_in_flight.add(task_id)
    try:
        yield
    finally:
        with _gate_holds_lock:
            _gate_holds_in_flight.discard(task_id)


def _gate_hold_is_in_flight(task_id: str) -> bool:
    with _gate_holds_lock:
        return task_id in _gate_holds_in_flight


def _gate_hold_write_details(snapshot: dict, skill: str | None, action_type: str | None, decision: GateDecision) -> tuple[str, str, list[str] | None]:
    """Describe a gate hold when recovery cannot reconstruct its scoring details."""
    title = str(snapshot.get("title") or "Held task")
    summary = (
        f"Gate hold for {skill or 'unassigned'}. Action: {action_type or 'unknown'}. "
        f"{decision.reason}. Confidence drivers: {_confidence_drivers_text(snapshot)}"
    )
    alternatives = (
        ["Re-scope to a lower-blast action", "Provide missing inputs", "Decline"]
        if decision.action == GateAction.CHECKPOINT_WITH_ALTERNATIVES else None
    )
    return title, summary, alternatives


async def _prove_gate_hold(
    task_id: str,
    reason: str,
    *,
    clock=time.monotonic,
    sleep=asyncio.sleep,
) -> dict | None:
    """Return the complete held record, or deny after a bounded read-back."""
    deadline = clock() + GATE_HOLD_PROOF_SECONDS
    for attempt in range(GATE_HOLD_PROOF_MAX_READS):
        remaining = deadline - clock()
        if remaining <= 0:
            break
        try:
            record = await asyncio.wait_for(
                asyncio.to_thread(fetch_task_record, task_id), timeout=remaining
            )
        except Exception as exc:  # noqa: BLE001 — an unreadable hold denies
            log.warning("[%s] gate hold read-back failed for %s: %s", DAEMON_NAME, task_id, type(exc).__name__)
            record = None
        snapshot = _record_snapshot(record)
        if (
            snapshot is not None
            and normalize_status(snapshot.get("status")) == TaskStatus.AWAITING_APPROVAL.value
            and snapshot.get("blocked_reason") == reason
        ):
            return record
        # A different, readable status is evidence of a concurrent transition.
        # Waiting for an old hold to land would risk creating authority for it.
        if snapshot is not None and normalize_status(snapshot.get("status")) not in (
            TaskStatus.ROUTED.value, TaskStatus.AWAITING_APPROVAL.value
        ):
            break
        if attempt + 1 < GATE_HOLD_PROOF_MAX_READS:
            await sleep(min(GATE_HOLD_PROOF_INTERVAL_SECONDS, max(0, deadline - clock())))
    return None
# Task ids whose detached run is still in progress. `_seen_created` evicts old
# ids, so a `task.created` redelivered after eviction would otherwise start a
# second run alongside the first. Removed when the run ends, however it ends.
_detached_runs_in_progress: set[str] = set()


def _background_dispatch_done(task: asyncio.Task[None]) -> None:
    _background_dispatch_tasks.discard(task)
    try:
        task.result()
    except asyncio.CancelledError:
        log.warning(
            "[%s] detached dispatch %s was cancelled", DAEMON_NAME, task.get_name()
        )
    except Exception:
        # The task name carries the task id (apis-dispatch-<id>-<trigger>).
        log.exception("[%s] detached dispatch %s failed", DAEMON_NAME, task.get_name())


def _background_checkpoint_done(task: asyncio.Task[None]) -> None:
    _background_checkpoint_tasks.discard(task)
    try:
        task.result()
    except asyncio.CancelledError:
        log.warning("[%s] fresh-checkpoint creation was cancelled", DAEMON_NAME)
    except Exception:
        log.exception("[%s] fresh-checkpoint creation failed", DAEMON_NAME)


# ── Config ────────────────────────────────────────────────────────────────────
DAEMON_NAME = "apis"

SUBSCRIBE_ENTITY_TYPES = ["task", "checkpoint_brief"]

# Coarse action_type per resolved skill — feeds the execution gate's blast-radius
# classification. Conservative: anything that opens PRs, releases, pays, or posts
# publicly is high blast. An explicit task.action_type field overrides this.
# The map itself lives in lib.daemon_runtime.action_type (ateles#682) so the MCP
# `route_task` preview reads the SAME prior the gate does; this name is the same
# dict object, kept because tests and the vocabulary check address it here.
# Values MUST match the execution_policy's high/low_blast_action_types vocabulary
# (default policy ent_dfce6edecefe3eb7fc9e0337) or the gate mis-classifies blast
# radius. PR open and merge both map to the policy's "open_or_merge_pr"; "release"
# is treated as high blast via blast_radius_default + the policy's publish set.
_AGENT_ACTION_TYPE: dict[str, str] = AGENT_ACTION_TYPE_PRIOR


def _infer_action_type(skill: str | None, snapshot: dict) -> str | None:
    """Best-effort action_type for the gate. Explicit task field wins.

    A declared value is passed through verbatim — including one the policy
    classifies in neither blast set. That is deliberate (ateles#715): the gate
    now treats an unrecognized declared action type as never-auto-executable
    and logs it by name, so passing it through is what makes the missing
    classification visible. Swallowing it here would restore the per-agent
    fallback and hide the gap.

    In particular `operator_only` must reach the gate intact. It is the one
    value whose entire purpose is to stop dispatch, and it is not in any
    policy's action-type sets.
    """
    return infer_dispatch_action_type(skill, snapshot)


def _resolve_gate_action_type(
    skill: str | None, snapshot: dict, policy: ExecutionPolicy
) -> ResolvedActionType:
    """The action_type the GATE classifies blast radius from (ateles#682).

    Declared value (passed through untouched) -> per-agent prior -> escalation by
    what the task's own text says it does, and ONLY escalation: the text's
    high-blast type replaces the prior only when it is strictly stricter than the
    prior under `policy`, the effective policy the gate will evaluate with, and a
    never-auto-executable prior is never replaced. Task text can never lower
    anything. See lib.daemon_runtime.action_type.

    The policy is a required argument so the dispatch gate, the checkpoint
    re-issue path and the release re-check cannot each quietly compare under a
    different one.

    Deliberately NOT what `_infer_action_type` returns, and deliberately not
    used where that one is: model-tier selection (`_dispatch_action_class`) and
    the build-delivery grant key on the agent's class and must not move when the
    gate's reading of a task's text does.
    """
    return resolve_gate_action_type(
        skill,
        snapshot,
        _AGENT_ACTION_TYPE,
        verdict=lambda at: policy.blast_radius_for(at).value,
        # The task dispatch below forces this exact class onto a confined Fly
        # runner. A refusal there cannot fall back to a local harness.
        confined_analysis=quoted_records_analysis(snapshot),
    )


def _dispatch_action_class(skill: str | None, snapshot: dict) -> str:
    """The action class model-tier selection and the delivery grant key on.

    Unchanged from before ateles#682: `_infer_action_type`, falling back to the
    task-dispatch class. Named so the decoupling from the gate's resolver is a
    visible seam with a test on it, not an accident of which function a line
    happens to call.
    """
    return _infer_action_type(skill, snapshot) or model_tiering.ACTION_TASK_DISPATCH_FALLBACK


async def _approved_session_pr_build(
    task_id: str, snapshot: dict, skill: str | None,
    action_type: str | None, policy: ExecutionPolicy,
) -> tuple[bool, str | None]:
    """Prove the narrow PR-only build path; return a safe held reason on failure."""
    if (
        not build_delivery.is_delivery_dispatch(skill, action_type)
        or snapshot.get("action_type") != build_delivery.DELIVERY_ACTION_TYPE
        or snapshot.get("task_type") == "existing_pr_correction"
    ):
        return False, None
    if not names_a_session(snapshot.get("owner")):
        return False, "missing session owner"
    if not policy.loaded or policy.blast_radius_for(action_type) != BlastRadius.HIGH:
        return False, "PR-only policy not proven"
    parent_id = snapshot.get("plan_id")
    if (
        not isinstance(parent_id, str)
        or re.fullmatch(r"ent_[A-Za-z0-9_]+", parent_id) is None
        or parent_id == task_id
    ):
        return False, "missing or malformed parent id"
    try:
        task_user = await asyncio.to_thread(fetch_entity_user_id, task_id)
        parent_user = await asyncio.to_thread(fetch_entity_user_id, parent_id)
    except Exception as exc:  # noqa: BLE001 — no tenant proof means no exception
        log.warning("[%s] PR-only tenant read failed: %s", DAEMON_NAME, type(exc).__name__)
        return False, "tenant not proven"
    if (
        not isinstance(task_user, str) or not task_user.strip()
        or not isinstance(parent_user, str) or not parent_user.strip()
        or task_user != parent_user
    ):
        return False, "tenant not proven"
    try:
        parent = await asyncio.to_thread(_fetch_entity, parent_id)
        if not isinstance(parent, dict) or parent.get("entity_type") not in {"plan", "task"}:
            return False, "parent unreadable"
        fields = parent.get("snapshot")
        if not isinstance(fields, dict):
            return False, "parent unreadable"
        if fields.get("status") != "approved":
            return False, "parent not approved"
        return True, None
    except Exception as exc:  # noqa: BLE001 — no approval proof means no exception
        log.warning("[%s] PR-only approval read failed: %s", DAEMON_NAME, type(exc).__name__)
        return False, "parent unreadable"


def _confidence_is_explicit(snapshot: dict) -> bool:
    """True when the snapshot carries a `confidence`/`confidence_score` value
    that parses as a number. This alone does not prove producer provenance.
    """
    raw = snapshot.get("confidence", snapshot.get("confidence_score"))
    if raw is None:
        return False
    try:
        float(raw)
    except (TypeError, ValueError, OverflowError):
        return False
    return True


def _read_confidence(snapshot: dict) -> float:
    """
    Read the agent-supplied confidence (0..1) from the task snapshot. Absent an
    explicit score, return 0.0 so the gate fails CLOSED (checkpoint) for any
    non-low-blast action — the operator is asked rather than the swarm guessing.

    Kept exactly as before (ateles#902 changes nothing about this function or
    its behavior): still fails to 0.0 on a truly absent/unparseable value.
    `dispatch_task` calls this only indirectly, through `_resolve_confidence`,
    and only on the branch where the snapshot ALREADY carries an explicit
    score (`_confidence_is_explicit` is True) — an unscored snapshot never
    reaches this function at all; `_resolve_confidence` routes it to
    `score_confidence` instead and returns that value directly.
    """
    raw = snapshot.get("confidence", snapshot.get("confidence_score"))
    try:
        return max(0.0, min(1.0, float(raw)))
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _successful_recurrences(snapshot: dict) -> int:
    try:
        return max(0, int(snapshot.get("successful_recurrences", 0)))
    except (TypeError, ValueError):
        return 0


def _resolve_confidence(
    snapshot: dict,
    *,
    has_owner: bool,
    action_type_recognized: bool,
    relationship_count: int = 0,
) -> tuple[float, bool]:
    """
    Confidence for the gate, populated ahead of the read (ateles#902 Part 2).

    Returns (confidence, unscored). When the snapshot already carries an
    explicit score, that score is used verbatim and `unscored` is False — a
    producer's own judgment (e.g. Cicada's full-rubric self-score) always
    wins over the mechanical approximation here. Only when NO producer ever
    scored the task does this fall through to `score_confidence` — a
    deterministic, fields-based approximation of the same confidence_rubric
    (ent_22fd6f25159f1f2689726780), mirroring how `readiness.py` approximates
    its own rubric for the sibling pre-execution gate.

    `unscored=True` is what lets the gate's reason text say "never scored"
    instead of "low confidence" when the decision is a CHECKPOINT* — it does
    NOT force a checkpoint by itself. The mechanical score returned here is a
    real value the gate's confidence axis consults like any other: a
    well-specified, unscored, LOW-blast task can score high enough to clear
    `confidence_threshold` and AUTO_EXECUTE, same as a task an agent scored
    itself. That is intentional (ateles#902) — it is what lets the swarm's
    low-blast drain path move again for tasks nobody explicitly scored,
    instead of every one of them stalling at a checkpoint nobody can clear.
    """
    if _confidence_is_explicit(snapshot):
        return _read_confidence(snapshot), False

    result = score_confidence(
        snapshot,
        has_owner=has_owner,
        action_type_recognized=action_type_recognized,
        relationship_count=relationship_count,
        successful_recurrences=_successful_recurrences(snapshot),
    )
    log.info(
        f"[{DAEMON_NAME}] confidence: unscored task — mechanical score "
        f"{result.value:.2f} ({result.rationale})"
    )
    return result.value, True


ATELES_REPO = Path(
    os.environ.get("ATELES_REPO_PATH", str(Path.home() / "repos" / "ateles"))
)

DRY_RUN = os.environ.get("APIS_DRY_RUN", "0") == "1"
AUTO_EXECUTE = os.environ.get("APIS_AUTO_EXECUTE", "0") == "1"


def _session_capture_enabled(value: str | None) -> bool:
    """Capture provenance by default; only an explicit ``0`` opts out."""
    return value != "0"


# E1 (docs/task_execution_loop.md): persist every execution run as an
# agent_session plus its turn conversation. Explicit 0 is the emergency opt-out;
# provenance is normal dispatch, not an experiment callers must remember.
RUN_CONVERSATIONS = _session_capture_enabled(os.environ.get("APIS_RUN_CONVERSATIONS"))
# E2 (docs/task_execution_loop.md): send run kickoff/outcome on a Gmail thread via
# the dedicated swarm address. Default off; needs the swarm mailbox provisioned
# (ATELES_SWARM_EMAIL + OPERATOR_EMAIL + ATELES_GMAIL_SEND_CMD). Fail-open.
RUN_EMAIL = os.environ.get("APIS_RUN_EMAIL", "0") == "1"
# E4 (docs/task_execution_loop.md): pre-execution readiness gate. When a task is
# under-specified (no clear goal/constraints/tooling), park it in awaiting_input
# and email the operator the specific gaps instead of executing. Default off.
READINESS_GATE = os.environ.get("APIS_READINESS_GATE", "0") == "1"

# Dispatch timeout per agent invocation (seconds).
DISPATCH_TIMEOUT_SECONDS = int(os.environ.get("APIS_DISPATCH_TIMEOUT", "1800"))

# GitHub webhook gateway (ateles#80). Port 8742 — Apus owns 8741.
GITHUB_WEBHOOK_PORT = int(os.environ.get("APIS_GITHUB_WEBHOOK_PORT", "8742"))
GITHUB_WEBHOOK_SECRET = os.environ.get("APIS_GITHUB_WEBHOOK_SECRET", "")
# Rotation overlap window (rotate_swarm_secret.py, authority_model.md#grants):
# the incoming value, admitted alongside the current one until the rotator
# retires the old value and clears this. Empty outside a rotation.
GITHUB_WEBHOOK_SECRET_NEXT = os.environ.get("APIS_GITHUB_WEBHOOK_SECRET_NEXT", "")


# ── Domain routing ─────────────────────────────────────────────────────────────
#
# Domain tags → T4 skill mappings live in routing.py, shared with the A2A
# gateway (a2a_executor.py) so inbound A2A tasks and SSE-sourced tasks route
# through one source of truth. Tags are inferred from the task title/body
# (neotoma-agent's due-date hygiene may set them first; Apis falls back to
# local inference). Each tag maps to a T4 skill dispatched through the
# quota-aware Claude/Codex/Cursor runner (see _spawn_harness_skill).
# Set APIS_DRY_RUN=1 to log intent without spawning.

from routing import (  # noqa: E402
    DOMAIN_ROUTES as _DOMAIN_ROUTES,
    HUMAN_OWNED as _HUMAN_OWNED,
    OperatorIdentityUnavailable,
    SESSION_OWNED as _SESSION_OWNED,
    canonical_assignee as _canonical_assignee,
    deciding_assignee as _deciding_assignee,
    infer_tags_from_text as _infer_tags_from_text,
    resolve_role as _resolve_role,
    resolve_skill as _resolve_skill,
)

from harness_router import ProviderPinRefused, task_provider_pin  # noqa: E402

import github_gateway  # noqa: E402
import audit_queue  # noqa: E402

import build_delivery  # noqa: E402
import fly_machine_status  # noqa: E402
from lib.daemon_runtime.task_ownership import names_a_session  # noqa: E402
import fly_queue_report  # noqa: E402
import fly_runner  # noqa: E402
import cloud_only  # noqa: E402
import model_tiering  # noqa: E402
import producer_confidence  # noqa: E402
from red_conditions import ApisNotifier  # noqa: E402
from skill_runner import (  # noqa: E402
    SkillResult,
    _redact_output_text,
    run_skill,
    write_dispatch_failure_log,
)
from swarm_dispatch import SwarmDispatcher, _token_for_agent_on_repo  # noqa: E402
from task_reconciler import TaskReconciler  # noqa: E402
from unroutable_ledger import shared_ledger  # noqa: E402

# Dedup + aggregation for no-owner escalations. Disk-backed so a restart does
# not re-page the operator about the whole standing backlog (ateles#636's
# lesson: state that looks recorded but is not).
#
# MUST be the shared instance: skill_runner writes undefined-role records to the
# same file, and two instances each saving their own stale view silently drop
# each other's records.
_unroutable = shared_ledger()

# Event-level idempotency for `task.created`. Bounded so a long-lived dispatcher
# cannot grow it without limit; the ledger above is what makes escalation dedup
# survive a restart, so this set only needs to cover redelivery bursts.
_CREATED_SEEN_MAX = 2000
_created_seen: dict[str, float] = {}


# entity_id -> (timestamp, announced_with_a_readable_snapshot?)
_announced: dict[str, tuple] = {}


def _should_announce(entity_id: str, hydrated: bool) -> bool:
    """Whether to send the INFO 'Task created' notice for this task.

    At most two notices ever, and only when the second carries real information:
    a provisional "(untitled)" announce from an unreadable delivery may be
    upgraded ONCE by the first readable copy. A readable announce is final.
    """
    prior = _announced.get(entity_id)
    if prior is not None:
        was_hydrated = prior[1]
        if was_hydrated or not hydrated:
            return False  # already final, or nothing new to say
    if len(_announced) >= _CREATED_SEEN_MAX:
        for eid in sorted(_announced, key=lambda e: _announced[e][0])[
            : _CREATED_SEEN_MAX // 2
        ]:
            _announced.pop(eid, None)
    _announced[entity_id] = (time.time(), hydrated)
    return True


def _seen_created(entity_id: str) -> bool:
    """True when this process already handled a `task.created` for `entity_id`."""
    if entity_id in _created_seen:
        return True
    if len(_created_seen) >= _CREATED_SEEN_MAX:
        # Drop the oldest half rather than clearing: clearing would let the
        # entire recent burst through again in one go.
        for eid in sorted(_created_seen, key=_created_seen.get)[
            : _CREATED_SEEN_MAX // 2
        ]:
            _created_seen.pop(eid, None)
    _created_seen[entity_id] = time.time()
    return False


from task_watchdog import TaskWatchdog  # noqa: E402


# ── Artifact completion gate (ateles#1155) ─────────────────────────────────────


# Every reason built for an operator passes agent-controlled text (the offered
# ref, the retained BLOCKED words, the record value) through the secret redactor.
def _redact_agent_text(text: str) -> str:
    """Redact secrets from agent-controlled text, then neutralize it for display.

    The redactor itself removes terminal escapes and invisible characters before it compares, so it must see
    the RAW text: `sanitize_text` turns an escape byte into a space, which would split a token the redactor
    could otherwise recognise. Redact first, sanitize after.
    """
    return sanitize_text(_redact_output_text(text))


_gate_reason = functools.partial(artifact_gate_reason, redact=_redact_agent_text)


# A rate limit or a network blip is often gone a second later, so an
# "unavailable" answer is retried once in-call before the task is BLOCKED.
_RESOLVE_ATTEMPTS = 2

# The most an operator alert carries; a recovery command block is kept whole or
# dropped whole to fit (see `alert_text`).
_ALERT_LIMIT = 1800
_RESOLVE_RETRY_DELAY_SECONDS = 1.0


def _text_identity(text: str) -> str:
    """A short stable identity for a text deliverable: a hash, never the text."""
    return "text-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class RefCheckVerdict(str):
    """Tri-state verdict with the identity kind for a visibility failure."""

    def __new__(cls, value: str, *, identity_kind: str):
        verdict = super().__new__(cls, value)
        verdict.identity_kind = identity_kind
        return verdict


def resolve_artifact_ref(
    parsed: ParsedRef, *, repo: str | None = None, token_provider=None
) -> str:
    """Ask GitHub whether a parsed PR/commit exists, via argv ``gh``.

    Never ``shell=True`` and never an HTTP probe. Returns a TRI-STATE string:
    ``"exists"``, ``"absent"`` (GitHub answered that it is not there), or
    ``"unavailable"`` (a rate limit, 5xx, auth error, timeout, OSError or any
    non-zero exit that is not a clear not-found). "Unavailable" is not "absent":
    it says nothing about the ref, and calling it absent would mark a task that
    has a real PR FAILED, which the stall watchdog re-runs (a second PR).

    Injectable: tests monkeypatch this to avoid live GitHub calls; a bool return
    from a stub is read as exists / absent (see `_normalize_ref_check`).
    """
    import subprocess

    owner = parsed.owner or ""
    name = parsed.repo or ""
    if repo and "/" in repo and (not owner or not name):
        owner, name = repo.split("/", 1)
    if parsed.kind == "pr":
        if not owner or not name or parsed.number is None:
            return "unavailable"
        cmd = [
            "gh", "pr", "view", str(parsed.number),
            "--repo", f"{owner}/{name}", "--json", "number",
        ]
    elif parsed.kind == "sha":
        if not owner or not name or not parsed.sha:
            return "unavailable"
        cmd = [
            "gh", "api", f"repos/{owner}/{name}/commits/{parsed.sha}",
            "--jq", ".sha",
        ]
    else:
        return "unavailable"
    repository = f"{owner}/{name}"
    provider = token_provider or (
        lambda target: github_app_token.identity_token("pr_opener", target)
    )
    try:
        token = provider(repository)
    except Exception:  # noqa: BLE001 - token mint failure is unknown, never ambient fallback
        return "unavailable"
    if token is not None and (
        not isinstance(token, str)
        or (token and re.fullmatch(r"[A-Za-z0-9_.-]{1,1024}", token) is None)
    ):
        return "unavailable"
    identity_kind = "pr_opener" if token else "ambient"
    child_env = (
        {**os.environ, "GH_TOKEN": token, "GITHUB_TOKEN": token}
        if token else None
    )
    verdict = "unavailable"
    for attempt in range(_RESOLVE_ATTEMPTS):
        stderr = ""
        try:
            kwargs = {"env": child_env} if child_env is not None else {}
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=30, check=False, **kwargs
            )
            stderr = proc.stderr or ""
            verdict = classify_gh_ref_failure(proc.returncode, stderr)
        except (OSError, subprocess.TimeoutExpired):
            verdict = "unavailable"
        if verdict != "unavailable":
            break
        # A 404 means the repository is missing or not visible to this identity;
        # asking again a second later cannot change that.
        invisible = (
            "http 404" in stderr.lower()
            or "could not resolve to a repository" in stderr.lower()
        )
        if invisible:
            verdict = RefCheckVerdict("unavailable", identity_kind=identity_kind)
            break
        if attempt + 1 < _RESOLVE_ATTEMPTS:
            time.sleep(_RESOLVE_RETRY_DELAY_SECONDS)
    return verdict


def _normalize_ref_check(value) -> str:
    """Accept the tri-state string, or a bool from a stub (True exists, False absent)."""
    if value is True:
        return "exists"
    if value is False:
        return "absent"
    return value if value in {"exists", "absent", "unavailable"} else "unavailable"


def _dispatch_repo_from_snapshot(snapshot: dict) -> str | None:
    """The `owner/name` a bare `#N` or SHA is anchored to, first key present.

    Absence is meaningful, not a default: with no repo in the snapshot an
    ambiguous ref is refused rather than guessed against whatever checkout the
    dispatcher happens to be running in.
    """
    for key in ("repo", "dispatch_repo", "github_repo", "repository"):
        val = snapshot.get(key)
        if isinstance(val, str) and "/" in val.strip():
            return val.strip()
    return None


def _dispatch_mode_from_snapshot(snapshot: dict) -> str | None:
    """How this task was framed, which decides which body shapes satisfy it.

    Checked on explicit fields first, then tags, because `ordered_spec` /
    `eng_lens` dispatches are sometimes only marked by a tag.
    """
    for key in ("dispatch_mode", "spawn_mode", "artifact_dispatch_mode"):
        val = snapshot.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    tags = snapshot.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    for tag in tags:
        t = str(tag).strip().lower()
        if t in {"ordered_spec", "eng_lens"}:
            return t
    return None


# ── T4 dispatch ────────────────────────────────────────────────────────────────



_MISSING_DELIVERY_REPOSITORY_REASON = (
    "names no repository: set the repository field (owner/name) and release it again"
)


def _correction_not_started(skill: str, reason: str):
    return SkillResult(skill, False, None, "", "", error=reason,
                       fly_delivery_not_launched=True, fly_delivery_cleanup="not_reserved")

_ignored_claude_pin_warned: dict[str, None] = {}
_IGNORED_CLAUDE_PIN_WARNING_LIMIT = 1024


_IGNORED_CLAUDE_PIN_MESSAGES = {
    "missing": "no claude-reason tag",
    "empty": "empty claude-reason tag",
    "duplicate": "duplicate claude-reason tags",
    "overlong": "claude-reason tag exceeds 200 characters",
    "invalid_characters": "claude-reason tag contains invalid characters",
}


def _warn_ignored_claude_pin(task_id: str, category: str) -> None:
    if task_id in _ignored_claude_pin_warned:
        return
    if len(_ignored_claude_pin_warned) >= _IGNORED_CLAUDE_PIN_WARNING_LIMIT:
        _ignored_claude_pin_warned.pop(next(iter(_ignored_claude_pin_warned)))
    _ignored_claude_pin_warned[task_id] = None
    log.warning("[%s] task %s: claude pin ignored (%s): %s",
                DAEMON_NAME, task_id, category,
                _IGNORED_CLAUDE_PIN_MESSAGES[category])


async def _spawn_harness_skill(
    skill: str,
    entity_id: str,
    snapshot: dict,
    trigger: str,
    notifier: Notifier,
    *,
    role: str | None = None,
    run_conversation_id: str | None = None,
    run_agent_session_id: str | None = None,
    _lifecycle_version: str | None = None,
    _lifecycle_provenance: _ApprovedCorrectionLifecycle | None = None,
) -> "object":
    """
    Spawn a T4 agent for a task event. The subprocess mechanics live in
    skill_runner.run_skill (shared with the GitHub trigger pipelines).

    `role` is the agent_definition name to load (defaults to skill — in this
    codebase the two are the same string). Passing it explicitly keeps the
    caller's routing decision traceable and lets skill_runner load the correct
    definition even if skill/role names ever diverge.

    Returns the run result (ok / error / returncode); the caller records the
    task's lifecycle status and escalates. Never crashes Apis — one bad task
    must not take down the dispatcher.
    """
    title = snapshot.get("title", "(untitled)")
    body = snapshot.get("body", "") or snapshot.get("description", "")
    if quoted_records_analysis(snapshot) and snapshot.get("body"):
        body = f"{snapshot['body']}\n\n{snapshot['description']}"
    prompt = (
        f"Invoke the {skill} agent per the supplied system and skill instructions.\n\n"
        f"Task {entity_id} (trigger={trigger}): {title}\n\n"
        f"{body}".strip()
    )
    if run_conversation_id:
        # E1: bind this run's turns to the conversation Apis opened at dispatch,
        # so progress + finalize append to one task-linked thread (not a new one).
        prompt += (
            f"\n\nThis execution is tracked as Neotoma conversation "
            f"{run_conversation_id} (REFERS_TO task {entity_id}). When you finalize "
            f"via /end, store your turns PART_OF this conversation "
            f"(conversation_id={run_conversation_id}) rather than creating a new one. "
            f"Every entity or artifact you create during this run must carry a REFERS_TO edge to "
            f"agent_session {run_agent_session_id}; tasks keep exactly one PART_OF "
            f"edge to their planning parent."
        )

    # The task's action class, by the same inference the execution gate uses
    # (explicit `action_type` wins, else the per-agent default). A class the
    # live action_policy does not map resolves to `top`, so a task with no
    # recognizable class never silently runs cheap.
    action_class = _dispatch_action_class(skill, snapshot)
    confined_analysis = quoted_records_analysis(snapshot)

    # A task may require one harness provider (`harness-provider:<name>` tag).
    # Read here, on every attempt: this is the one spawn every task dispatch
    # goes through. Other pins that cannot be honoured refuse before any effect.
    # A Claude pin without one valid reason is treated as unpinned only after
    # the task is confirmed eligible for provider pins. Configured rotation
    # may still select Claude.
    ignored_claude_pin: str | None = None

    def mark_ignored_claude_pin(category: str) -> None:
        nonlocal ignored_claude_pin
        ignored_claude_pin = category

    try:
        pin = task_provider_pin(
            snapshot.get("tags"),
            on_ignored_claude=mark_ignored_claude_pin,
        )
        if (pin or ignored_claude_pin) and not build_delivery.is_delivery_dispatch(
                skill, action_class):
            raise ProviderPinRefused(
                "a harness provider pin is supported only on a PR-delivery task")
    except ProviderPinRefused as exc:
        reason = f"build not started: harness provider pin refused: {exc}"
        log.error(f"[{DAEMON_NAME}] {skill} task {entity_id}: {reason}")
        if snapshot.get("task_type") == "existing_pr_correction":
            return _correction_not_started(skill, reason)
        return SkillResult(skill, False, None, "", "", error=reason)
    if ignored_claude_pin:
        _warn_ignored_claude_pin(entity_id, ignored_claude_pin)
    # Passed to every run_skill call below, only when the task pins a provider.
    pinned: dict[str, str] = {"required_provider": pin} if pin else {}

    # A builder task cleared to deliver (the `open_or_merge_pr` class — the one
    # the gate holds for the operator) gets what delivery needs, exactly as the
    # swarm build handoff does: a dedicated worktree as cwd (git-root grants on
    # Codex are derived from it) and a scoped network grant. A task of any other
    # class runs as before with neither — the sandbox is widened for a dispatch
    # that delivers and for nothing else
    # (ateles#590). Without this, a task-routed build wrote correct code and
    # then failed with "sandbox denied network access" (ateles#1448).
    delivery: dict[str, object] = {}
    # The ONE repository resolver the dispatcher already has: the explicit field,
    # never a reference found in the task's prose.
    repository = _dispatch_repo_from_snapshot(snapshot)
    key = build_delivery.issue_key(snapshot, repository)
    try:
        target = (build_delivery.existing_pr_target(snapshot, repository)
                  if build_delivery.is_delivery_dispatch(skill, action_class)
                  or snapshot.get("task_type") == "existing_pr_correction" else None)
        if target and not build_delivery.is_delivery_dispatch(skill, action_class):
            raise build_delivery.BuildWorktreeError("existing PR correction is not a permitted delivery dispatch")
    except build_delivery.BuildWorktreeError as exc:
        if snapshot.get("task_type") == "existing_pr_correction":
            return _correction_not_started(skill, f"build not started: {exc.reason}")
        return SkillResult(skill, False, None, "", "", error=f"build not started: {exc.reason}")
    if target:
        if key and build_delivery.active_build(*key):
            return _correction_not_started(skill, "the correction source already has an active builder")
    if build_delivery.is_delivery_dispatch(skill, action_class):
        if not repository:
            if cloud_only.enabled():
                return SkillResult(
                    skill, False, None, "", "",
                    error=_MISSING_DELIVERY_REPOSITORY_REASON,
                    local_launch_refused=True,
                )
            log.warning(
                f"[{DAEMON_NAME}] {skill} task {entity_id} is a delivery task but "
                "names no repository — running without worktree or network"
            )
        else:
            # A further correction whose settled receipt qualifies proceeds to
            # run_fly_delivery, which supersedes it; every other receipt refuses
            # here, with no local fallback (the same supersedable_correction).
            blocker = build_delivery.fly_delivery_entrance_blocker(
                build_delivery.fly_delivery_key(
                    repository, key[1] if key else None, entity_id
                ),
                receipt_key=(build_delivery.fly_delivery_key(repository, target.number)
                             if target else ""),
                target=target,
            )
            if blocker:
                return SkillResult(skill, False, None, "", "", error=blocker,
                                   fly_delivery_status="unknown")
            # Opted onto Fly (APIS_FLY_RUNNER_CLASSES lists the delivery class):
            # the job runner clones, builds and delivers on a Fly machine, and
            # no local worktree is made. Not eligible before launch (including
            # a refused token mint): the local path below runs, as without Fly.
            fly_result = await _run_fly_delivery_task(
                skill, prompt, entity_id=entity_id, role=role, repository=repository,
                key=key, run_agent_session_id=run_agent_session_id, notifier=notifier,
                action_class=action_class, target=target, task_snapshot=snapshot,
                task_lifecycle_version=_lifecycle_version,
                task_lifecycle_provenance=_lifecycle_provenance, **pinned,
            )  # fmt: skip
            if fly_result is not None:
                return fly_result
            if cloud_only.enabled():
                # Refused before a worktree is prepared for a build that
                # cannot start here.
                return SkillResult(
                    skill, False, None, "", "",
                    error=cloud_only.refusal_reason(f"The local build by {skill}"),
                    local_launch_refused=True,
                )
            try:
                worktree = await build_delivery.prepare_build_worktree(
                    repository, f"task-{entity_id[-8:]}"
                )
            except build_delivery.BuildWorktreeError as exc:
                # Says what the operator needs: nothing ran, and what to fix first.
                msg = f"build not started: {exc.reason}." + (
                    f" Before retrying: {exc.fix}" if exc.fix else ""
                )
                log.error(f"[{DAEMON_NAME}] {skill} task {entity_id} not started — {msg}")
                return SkillResult(skill, False, None, "", "", error=msg)
            delivery = {
                "cwd": worktree.path,
                "include_github_contract": True,
                # Resolved only now: the clone's identity has been verified.
                "github_token": _token_for_agent_on_repo(skill, repository),
            }

    with contextlib.ExitStack() as stack:
        if delivery and key:
            try:
                claim = stack.enter_context(
                    build_delivery.claim_build(*key, f"task:{entity_id}"))
            except build_delivery.BuildWorktreeError as exc:
                return SkillResult(skill, False, None, "", "", error=exc.reason)
            prompt = (
                f"{prompt}\n\n{build_delivery.worktree_instructions(worktree)}"
                f"\n\n{build_delivery.tracking_instructions(claim)}"
            )
        elif delivery:
            prompt = f"{prompt}\n\n{build_delivery.worktree_instructions(worktree)}"
        result = await run_skill(
            skill,
            prompt,
            role=role or skill,
            task_entity_id=entity_id,
            agent_session_id=run_agent_session_id or "",
            notifier=notifier,
            action_class=action_class,
            confined_analysis=confined_analysis,
            **delivery,
            **pinned,
        )
    return result


def _fly_receipt_key(snapshot: dict, entity_id: str) -> str:
    """The delivery receipt key of a task: the same derivation the spawn uses."""
    repository = _dispatch_repo_from_snapshot(snapshot)
    if not repository:
        return ""
    try:
        target = build_delivery.existing_pr_target(snapshot, repository)
    except build_delivery.BuildWorktreeError:
        target = None  # The spawn refuses malformed placement before any effects.
    issue = ((repository.lower(), target.number) if target
             else build_delivery.issue_key(snapshot, repository))
    return build_delivery.fly_delivery_key(repository, issue[1] if issue else None, entity_id)


def _fly_run_in_flight(snapshot: dict, entity_id: str) -> bool | None:
    """Whether the Fly ledger shows a delivery run in flight for this task.

    True: the task's delivery receipt is still ``launching`` (held for the
    whole run) or names a run whose reservation is still in flight. False: the
    ledger was read and no live receipt is, or could be, this task's. None:
    whether a run is in flight for this task is unknown, either because the
    ledger could not be read, or because a live issue- or PR-keyed receipt
    records no task id, so it could be this task's run under a key the task no
    longer derives. A task with no delivery key (its repository field is gone)
    is still checked by task id below, so losing the repository mid-run cannot
    hide the run. Reads the ledger once, through ``FlyLedger.snapshot``; never
    settles or writes anything."""
    return _fly_run_state(snapshot, entity_id)[0]


def _fly_run_state(snapshot: dict, entity_id: str) -> tuple[bool | None, str]:
    """``(in_flight, unowned_key)``: ``in_flight`` as ``_fly_run_in_flight``
    returns it, and, when it is None because of a live receipt that records no
    task id, that receipt's stored key (else ``""``). The key is only for the
    refusal's wording; the receipt's contents are never logged. Any failure to
    derive the key or read the ledger and its receipts is unknown (None), never
    raised: every caller refuses on unknown."""
    try:
        return _read_fly_run_state(snapshot, entity_id)
    except Exception as exc:  # noqa: BLE001 — unreadable is unknown, and callers refuse
        log.warning(f"[{DAEMON_NAME}] Fly ledger state for {entity_id} could not be read "
                    f"({type(exc).__name__}) — treating a run in flight as unknown")
        return None, ""


def _read_fly_run_state(snapshot: dict, entity_id: str) -> tuple[bool | None, str]:
    """``_fly_run_state`` without its guard: may raise on a malformed ledger."""
    import fly_runner

    key = _fly_receipt_key(snapshot, entity_id)
    try:
        doc = build_delivery._delivery_ledger().snapshot()
    except (OSError, fly_runner.FlyLedgerError):
        return None, ""
    receipts = doc.get("deliveries", {})

    def _live(entry: dict) -> bool:
        run_id = entry.get("run_id")
        return entry.get("status") == "launching" or bool(run_id and run_id in doc["in_flight"])

    entry = build_delivery._receipt_for(build_delivery.canonical_key(key), receipts) if key else None
    if entry is not None and _live(entry):
        return True, ""
    # The key is derived from the task as it is now, so a task whose repository
    # changed mid-run, or was cleared (no key at all), misses its own receipt
    # above. A receipt reserved for a task records that task's id
    # (``task_id``), and a task-keyed receipt ("owner/name#task:<id>") names it
    # in its key, so any live receipt naming this task's id is this task's run
    # whatever repository it was launched against.
    task_id = str(entity_id).strip()
    task_suffix = f"#task:{task_id}"

    def _names_task(stored: object, other: dict) -> bool:
        return (str(other.get("task_id") or "").strip() == task_id
                or str(stored).strip().endswith(task_suffix))

    live = [(stored, other) for stored, other in receipts.items()
            if isinstance(other, dict) and _live(other)]
    if task_id and any(_names_task(stored, other) for stored, other in live):
        return True, ""
    # A live issue- or PR-keyed receipt with no task id (reserved before task
    # ids were recorded) names no task, so it could be this task's run under a
    # key the task no longer derives. Whose run it is cannot be told, so this
    # is unknown, and callers refuse as they do for an unreadable ledger. The
    # cost: while such a receipt is live, every task dispatch is refused until
    # it settles. A settled receipt with no task id changes nothing. Lens
    # review receipts ("lens:..." keys, kind "lens") are review runs on a pull
    # request, never a task's delivery run, so they are not counted here.
    for stored, other in live:
        if (str(other.get("task_id") or "").strip()
                or build_delivery._TASK_KEY_MARK in str(stored)
                or other.get("kind") == "lens" or str(stored).startswith("lens:")):
            continue
        return None, str(stored)
    return False, ""


def _fly_run_held_by_other_task(snapshot: dict, entity_id: str) -> "build_delivery.BuildClaim | None":
    """The in-process build claim on this task's issue when ANOTHER task holds it.

    Distinguishes a Fly run in flight for a different task sharing this task's
    delivery key (a correction holding the source issue as an alias) from this
    task's own run. Uses the same key and registry as the deferral path below,
    whose holder names its task as ``task:<id>``. None when no claim is held, or
    the claim is this task's own: either way the caller cannot defer and refuses."""
    key = build_delivery.issue_key(snapshot, _dispatch_repo_from_snapshot(snapshot))
    holder = build_delivery.active_build(*key) if key else None
    if holder is None or holder.holder == f"task:{entity_id}":
        return None
    return holder


def _fly_defer_holder(snapshot: dict, entity_id: str) -> "build_delivery.BuildClaim | None":
    """The other task's claim this task must be deferred behind, or None.

    Set only when the Fly ledger shows a run in flight on this task's key AND
    a DIFFERENT task holds this task's issue in the build registry. The one
    test both entrances (``handle_event``'s early task.created check and
    ``dispatch_task``) use to let such a task through to the deferral path, so
    they cannot disagree. An unreadable ledger (None) or this task's own run
    gives None, and the caller refuses as before.
    So does an unknown answer (None), whatever its cause."""
    if _fly_run_in_flight(snapshot, entity_id) is not True:
        return None
    return _fly_run_held_by_other_task(snapshot, entity_id)


def _fly_run_refuses_dispatch(snapshot: dict, entity_id: str, trigger: str) -> bool:
    """True when a task must not be dispatched because a Fly run is in flight
    for it, or that is unknown (the ledger could not be read, or a live receipt
    records no task id). Logs why, naming such a receipt by its key only."""
    why = _fly_run_refusal_reason(snapshot, entity_id)
    if not why:
        return False
    log.warning(f"[{DAEMON_NAME}] {trigger} for {entity_id}: {why} — not routing")
    return True


def _fly_run_refusal_reason(snapshot: dict, entity_id: str) -> str:
    """Why ``_fly_run_refuses_dispatch`` refuses this task, or "" when it does not.
    Never raises: a failure while deciding is a refusal on an unknown state."""
    in_flight, unowned_key = _fly_run_state(snapshot, entity_id)
    if in_flight is False:
        return ""
    uncertain = ("a Fly run is in flight on this task's delivery key, but its receipt names "
                 "another task and that task's build claim is unavailable, so whose run it "
                 "is is uncertain")
    if in_flight is None and unowned_key:
        return (f"a live Fly receipt with no task id ({unowned_key!r}) could be this task's "
                "run, so whether a run is in flight for it is unknown")
    if in_flight is None:
        return "the Fly ledger could not be read, so whether a run is in flight is unknown"
    try:
        other_owner = (_fly_receipt_names_other_task(snapshot, entity_id)
                       and _fly_run_held_by_other_task(snapshot, entity_id) is None)
    except Exception as exc:  # noqa: BLE001 — wording only; the refusal stands
        log.warning(f"[{DAEMON_NAME}] owner of the Fly run in flight for {entity_id} could "
                    f"not be read ({type(exc).__name__})")
        return uncertain
    return uncertain if other_owner else "a Fly run is in flight for this task"


def _fly_live_receipt_names_task(entity_id: str) -> bool | None:
    """Whether a live Fly receipt records this task as its own (``task_id`` or a
    ``#task:<id>`` key). None (unknown) when the ledger cannot be read, when it
    or any receipt in it is malformed (a receipt that is not a mapping, or a
    ``status``, ``run_id`` or ``task_id`` that is present and not a string), or
    when reading it fails in any other way. Never raises."""
    try:
        return _read_live_receipt_names_task(entity_id)
    except Exception as exc:  # noqa: BLE001 — unreadable is unknown, never raised
        log.warning(f"[{DAEMON_NAME}] Fly ledger receipts for {entity_id} could not be read "
                    f"({type(exc).__name__}) — whether it has a live run is unknown")
        return None


def _read_live_receipt_names_task(entity_id: str) -> bool | None:
    """``_fly_live_receipt_names_task`` without its guard: may raise."""
    import fly_runner

    try:
        doc = build_delivery._delivery_ledger().snapshot()
    except (OSError, fly_runner.FlyLedgerError):
        return None
    receipts = doc.get("deliveries", {}) if isinstance(doc, dict) else None
    in_flight = doc.get("in_flight", {}) if isinstance(doc, dict) else None
    if not isinstance(receipts, dict) or not isinstance(in_flight, dict):
        log.warning(f"[{DAEMON_NAME}] Fly ledger for {entity_id} is malformed — whether it "
                    "has a live run is unknown")
        return None
    task_id = str(entity_id).strip()
    for stored, entry in receipts.items():
        if not isinstance(stored, str) or not isinstance(entry, dict) or any(
                entry.get(field) is not None and not isinstance(entry.get(field), str)
                for field in ("status", "run_id", "task_id")):
            log.warning(f"[{DAEMON_NAME}] a Fly receipt is malformed — whether {entity_id} "
                        "has a live run is unknown")
            return None
        run_id = entry.get("run_id")
        live = entry.get("status") == "launching" or bool(run_id and run_id in in_flight)
        if live and task_id and ((entry.get("task_id") or "").strip() == task_id
                                 or stored.strip().endswith(f"#task:{task_id}")):
            return True
    return False


# Conflicts tolerated while the task still reads awaiting_approval (an unrelated
# field edit landed between the read and the write); each attempt re-reads first.
_HOLD_WRITE_ATTEMPTS = 3


def _hold_refused_release(entity_id: str, why: str, trigger: str, notifier,
                          release_key: str | None = None) -> None:
    """``_write_refused_release_hold``, guarded: it runs after the checkpoint is
    consumed, so nothing it raises may escape. A failure is logged and noticed
    with the refusal, since the task may still read awaiting_approval."""
    try:
        _write_refused_release_hold(entity_id, why, trigger, notifier, release_key)
    except Exception as exc:  # noqa: BLE001 — the release is held or noticed, never dropped
        log.warning(f"[{DAEMON_NAME}] refused release of {entity_id}: writing the hold "
                    f"failed ({type(exc).__name__})")
        try:
            notifier.send(
                f"{entity_id}: approved release not started: {why}. Writing the BLOCKED hold "
                f"failed ({type(exc).__name__}); the task may still read awaiting_approval "
                "behind a consumed checkpoint. Reconcile the record.",
                priority=Priority.OPERATOR_DECISION, handler=DAEMON_NAME,
            )
        except Exception as send_exc:  # noqa: BLE001 — the log above is the remaining record
            log.error(f"[{DAEMON_NAME}] refused release of {entity_id}: the notice could not "
                      f"be sent ({type(send_exc).__name__})")


def _write_refused_release_hold(entity_id: str, why: str, trigger: str, notifier,
                                release_key: str | None = None) -> None:
    """An approved release that the Fly in-flight check refused must not leave
    the task at ``awaiting_approval`` behind a checkpoint that is already
    approved and consumed: nothing would ever release it again, and nothing on
    the task says why (16 Dec 2026). Write it BLOCKED with the reason and how
    to retry. Nothing is launched and no delivery receipt is reserved here.

    ``why`` is the reason the caller refused on, from that ONE evaluation: it is
    not recomputed here, so a run that settles after the refusal cannot leave
    the refused release written nowhere (the task stranded at awaiting_approval).

    The task is re-read with its version immediately before the write, and the
    write is CONDITIONAL on that version: only a task still at
    ``awaiting_approval`` is written, and one that moved on (done, executing,
    anything) in between is refused by Neotoma and left as it is. Never written
    either: a task whose own run a live receipt names (that run is this task's,
    and its outcome writes the task). The reason is then written conditionally
    too, retried up to ``_HOLD_WRITE_ATTEMPTS`` times: a status write that
    returned no version, or a reason write that failed or conflicted, re-reads
    the task and writes only while it is still BLOCKED with the reason it had
    before (never over a newer state). Both writes are read back; a failed
    read-back, an unreadable task or a write that did not land is logged and
    reported with the state that actually persisted."""
    own = _fly_live_receipt_names_task(entity_id)
    if own is True:
        return
    # With an unreadable ledger whether this task has a run cannot be told, so
    # the reason does not claim that nothing ran.
    known = ("Nothing was launched for this task by this release and no Fly delivery "
             "was reserved for it." if own is False else
             "This release launched nothing; whether any earlier Fly run of this task "
             "exists is unknown until the ledger reads, and a retry is refused until then.")
    reason = (
        f"approved release not started: {why}. {known} To retry once that run has settled (or "
        f"its receipt is cleared with {build_delivery.FLY_RECEIPT_COMMAND}): set this "
        "task back to awaiting_approval, file a fresh checkpoint with "
        f"python3 execution/daemons/apis/reissue_held_checkpoints.py --task {entity_id} "
        "--apply, and approve it. A delivery already recorded for this task still "
        "refuses the retry."
    )
    # Per release, as the dispatcher's own writes: a refusal of a later
    # approval must not be dropped as a replay of this one.
    suffix = f"{trigger}-{release_key}-fly-refused" if release_key else f"{trigger}-fly-refused"
    unwritten = (f"{entity_id}: {reason} The BLOCKED write did not land ({{}}); the task "
                 "may still read awaiting_approval behind a consumed checkpoint. Reconcile "
                 "the record.")
    write = None
    for attempt in range(_HOLD_WRITE_ATTEMPTS):
        try:
            fresh, version = fetch_task_snapshot_and_version(entity_id)
        except Exception:  # noqa: BLE001 — cannot tell what the task is: write nothing
            fresh, version = None, None
        if not isinstance(fresh, dict) or not version:
            notifier.send(unwritten.format("the task could not be read with its version"),
                          priority=Priority.OPERATOR_DECISION, handler=DAEMON_NAME)
            return
        status = normalize_status(fresh.get("status"))
        if status != TaskStatus.AWAITING_APPROVAL.value:
            log.warning(f"[{DAEMON_NAME}] refused release of {entity_id}: the task now reads "
                        f"{status or 'no status'!r}, not awaiting_approval — not writing BLOCKED over it")
            return
        write = set_task_field_if_version(
            entity_id, "status", TaskStatus.BLOCKED.value, expected_version=version,
            handler=DAEMON_NAME, key_suffix=suffix + (f"-retry{attempt}" if attempt else ""),
        )
        if not write.conflict:
            break
        log.warning(f"[{DAEMON_NAME}] refused release of {entity_id}: the task changed under "
                    "the BLOCKED write — re-reading")
    if write is None or not write.ok:
        notifier.send(unwritten.format("the task kept changing under it" if write is not None
                                       and write.conflict else "the status write failed"),
                      priority=Priority.OPERATOR_DECISION, handler=DAEMON_NAME)
        return
    # The reason is conditioned on the version the status write left, so it
    # never lands on a task someone else moved after that write. When no
    # version came back, or the reason write failed or conflicted, the task is
    # re-read and the reason is written against that fresh version only while
    # the task is still in the state this code set: BLOCKED, with the reason it
    # read before the status write (or this reason already). Anything newer is
    # left as it is.
    prior_reason = fresh.get("blocked_reason") or ""
    version = write.version
    for attempt in range(_HOLD_WRITE_ATTEMPTS):
        if not version:
            try:
                now, version = fetch_task_snapshot_and_version(entity_id)
            except Exception:  # noqa: BLE001 — unreadable: the read-back below reports
                now, version = None, None
            if not isinstance(now, dict) or not version:
                break
            current = now.get("blocked_reason") or ""
            if current == reason and normalize_status(now.get("status")) == TaskStatus.BLOCKED.value:
                break
            if (normalize_status(now.get("status")) != TaskStatus.BLOCKED.value
                    or current != prior_reason):
                log.warning(f"[{DAEMON_NAME}] refused release of {entity_id}: the task changed "
                            "after the BLOCKED write — not writing its reason over a newer state")
                break
        reason_write = set_task_field_if_version(
            entity_id, "blocked_reason", reason, expected_version=version,
            handler=DAEMON_NAME, key_suffix=suffix + (f"-retry{attempt}" if attempt else ""),
        )
        if reason_write.ok:
            break
        version = None  # conflict or failure: re-read before any further write
    saved = None
    try:
        saved = fetch_task_snapshot(entity_id)
        held = (isinstance(saved, dict)
                and normalize_status(saved.get("status")) == TaskStatus.BLOCKED.value
                and saved.get("blocked_reason") == reason)
    except Exception:  # noqa: BLE001 — an unread write is reported, never assumed
        held = False
    if held:
        notifier.send(f"{entity_id}: {reason}",
                      priority=Priority.OPERATOR_DECISION, handler=DAEMON_NAME)
        return
    if isinstance(saved, dict):
        persisted = (f"the task reads status {normalize_status(saved.get('status')) or 'none'!r} "
                     f"with blocked_reason {(saved.get('blocked_reason') or 'unset')!r}")
    else:
        persisted = "the task could not be read back, so what persisted is unknown"
    log.warning(f"[{DAEMON_NAME}] refused release of {entity_id}: the hold with its reason "
                f"did not read back; {persisted}")
    notifier.send(
        f"{entity_id}: {reason} The BLOCKED hold with this reason could not be read back; "
        f"{persisted}. Reconcile the record.",
        priority=Priority.OPERATOR_DECISION, handler=DAEMON_NAME,
    )


def _fly_receipt_names_other_task(snapshot: dict, entity_id: str) -> bool:
    """Whether the receipt on this task's delivery key records a different
    task's id. Only chooses warning wording; False when it cannot tell."""
    try:
        key = _fly_receipt_key(snapshot, entity_id)
        if not key:
            return False
        receipts = build_delivery._delivery_ledger().snapshot().get("deliveries", {})
        entry = build_delivery._receipt_for(build_delivery.canonical_key(key), receipts)
        owner = str((entry or {}).get("task_id") or "").strip()
    except Exception:  # noqa: BLE001 — wording only; never changes the refusal
        return False
    return bool(owner) and owner != str(entity_id).strip()


def _watchdog_fly_guard(entity_id: str, snapshot: dict) -> bool:
    """The watchdog's guard: refuse to touch a task whose Fly run is in flight
    or unknown (an unreadable ledger), before any watchdog state write."""
    return _fly_run_refuses_dispatch(snapshot, entity_id, "watchdog")


def _correction_policy_reader(entity_id, snapshot, repository, target, claim, *, lifecycle_version=None,
                              lifecycle_provenance=None):
    """Bind the explicit owner policy read to this current exclusive invocation.

    Upstream normal task/checkpoint admission remains authoritative. A fresh
    version/scope read here detects changes while the separate control read is
    awaited; its result is never a reusable approval or task-supplied proof.
    """
    import copy
    import json
    from lib.github_account import validate_login
    from lib.github_policy_control import read_owner_policy
    from lib.daemon_runtime.artifact_resolver import qualify_default_protection

    bound = {}

    async def current_record():
        if lifecycle_version is not None:
            if (not isinstance(lifecycle_provenance, _ApprovedCorrectionLifecycle)
                    or lifecycle_provenance.task_id != entity_id
                    or lifecycle_provenance.version != lifecycle_version):
                return None, None
            return await asyncio.to_thread(_read_correction_lifecycle_record, lifecycle_provenance)
        return await asyncio.to_thread(fetch_task_snapshot_and_version, entity_id)

    def context_shape(row, *, lifecycle_transition=False):
        # Compare the complete JSON task shape, including key presence and
        # JSON types. Only the existing dispatch->executing lifecycle fields
        # may differ initially; unknown/new scope keys must not be adopted.
        ignored = {"status", "updated_at", "updated_date", "result"} if lifecycle_transition else set()
        return json.dumps({key: value for key, value in row.items() if key not in ignored},
                          sort_keys=True, allow_nan=False, separators=(",", ":"))

    async def current():
        try:
            if not bound or os.environ.get("APIS_OPERATOR_LOGIN", "") != bound["login"]:
                return "the explicit owner policy context changed or is missing"
            fresh, version = await current_record()
            if version != bound["version"] or context_shape(fresh) != context_shape(bound["snapshot"]):
                return "the current task changed during the owner policy read"
            for repo, number in ((claim.repository, claim.number), *claim.aliases):
                held = build_delivery.active_build(repo, number)
                if not held or held.run_id != claim.run_id or held.holder != claim.holder:
                    return "the correction no longer owns its source/PR exclusion"
        except Exception:
            return "the current owner policy invocation could not be revalidated"
        return None

    async def read():
        try:
            configured_login = os.environ.get("APIS_OPERATOR_LOGIN", "")
            if not configured_login.strip():
                return ("control configuration is missing APIS_OPERATOR_LOGIN for the existing account; "
                        "verify that binding before normal re-admission; all other gates remain held")
            login = validate_login(configured_login)
            fresh, version = await current_record()
            if not isinstance(snapshot, dict) or not isinstance(fresh, dict) or not version:
                return "the current correction task could not be bound for the policy read"
            # Executing is the existing normal admission/lifecycle entrance;
            # this reader cannot turn a held/pending checkpoint into execution.
            if normalize_status(fresh.get("status")) != TaskStatus.EXECUTING.value:
                return "the correction task is not in its admitted executing state"
            if lifecycle_version is not None:
                context_matches = (version == lifecycle_version
                                   and context_shape(snapshot) == context_shape(fresh))
            else:
                context_matches = (context_shape(snapshot, lifecycle_transition=True)
                                   == context_shape(fresh, lifecycle_transition=True))
            if not context_matches:
                return ("the correction scope/actor/source/attempt/history changed before the policy read; "
                        "normal re-admission is required")
            if (build_delivery.existing_pr_target(fresh, repository) != target
                    or _dispatch_repo_from_snapshot(fresh) != repository):
                return "the current correction target changed before the policy read"
            bound.update(login=login, version=version, snapshot=copy.deepcopy(fresh))
            reason = await current()
            if reason:
                return reason
            # Explicit selection for this predicate only. PR/source and job
            # delivery continue under their normal App, never this credential.
            evidence = await asyncio.to_thread(read_owner_policy, repository, login)
            if (evidence.get("principal") != login or evidence.get("host") != "github.com"
                    or isinstance(evidence.get("principal_id"), bool)
                    or not isinstance(evidence.get("principal_id"), int) or evidence["principal_id"] <= 0
                    or str(evidence.get("repository", "")).lower() != repository.lower()):
                return "the explicit owner policy response does not match the current invocation"
            if evidence["default_branch"] == target.branch:
                return "the correction target became the repository default branch"
            details = evidence["details"]
            ids = [row.get("id") for row in details if isinstance(row, dict)]
            if len(ids) != len(details) or len(set(ids)) != len(ids):
                return "the explicit owner policy details are malformed"
            by_id = {row["id"]: row for row in details}
            reason = qualify_default_protection(repository, evidence["rulesets"], by_id.get)
            if reason:
                return reason
            reason = await current()
            if reason:
                return reason
            log.info("[%s] selected explicit owner policy read for correction: principal=%s principal_id=%s repo=%s; delivery remains App-owned",
                     DAEMON_NAME, evidence["principal"], evidence["principal_id"], repository)
            return None
        except Exception:
            return "the explicit owner policy read was not qualified; no delivery started"

    return read, current


async def _run_fly_delivery_task(skill: str, prompt: str, *, entity_id: str, role: str | None,
                                 repository: str, key, run_agent_session_id: str | None,
                                 notifier, action_class: str, target=None, task_snapshot=None,
                                 task_lifecycle_version=None, task_lifecycle_provenance=None,
                                 required_provider: str | None = None):  # fmt: skip
    """A task-routed build delivered on Fly, or None to run it locally."""
    try:
        receipt_key = build_delivery.fly_delivery_key(
            repository, target.number if target else key[1] if key else None, entity_id)
        source_key = (build_delivery.fly_delivery_key(repository, key[1])
                      if target and key and key[1] != target.number else "")
        plan = build_delivery.plan_fly_delivery(
            repository, f"task-{entity_id[-8:]}", key=receipt_key,
            issue_number=key[1] if key else None, target=target, source_key=source_key,
            task_id=entity_id,
        )
    except build_delivery.BuildWorktreeError as exc:
        if target:
            return _correction_not_started(skill, f"build not started: {exc.reason}")
        return SkillResult(skill, False, None, "", "", error=f"build not started: {exc.reason}")
    if plan is None:
        return None
    with contextlib.ExitStack() as stack:
        fly_prompt = f"{prompt}\n\n{build_delivery.fly_delivery_instructions(plan)}"
        claim_key = (repository, target.number) if target else key
        if claim_key:
            try:
                claim = stack.enter_context(build_delivery.claim_build(
                    *claim_key, f"task:{entity_id}", exclusive=bool(target),
                    aliases=(key,) if target and key and key != claim_key else ()))
            except build_delivery.BuildWorktreeError as exc:
                return (_correction_not_started(skill, exc.reason) if target
                        else SkillResult(skill, False, None, "", "", error=exc.reason))
            fly_prompt += f"\n\n{build_delivery.tracking_instructions(claim)}"

        async def verify_correction():
            # The task's authorization, its owner policy and the PR target, read
            # fresh each time: before the first attempt and before every further one.
            try:
                binding = ({"lifecycle_version": task_lifecycle_version,
                            "lifecycle_provenance": task_lifecycle_provenance}
                           if task_lifecycle_version is not None else {})
                policy_read, policy_current = _correction_policy_reader(
                    entity_id, task_snapshot, repository, target, claim, **binding)
                return await build_delivery.verify_existing_pr_target(
                    repository, target, lambda repo: _token_for_agent_on_repo(skill, repo),
                    policy_reader=policy_read, policy_current=policy_current)
            except build_delivery.BuildWorktreeError as exc:
                return exc.reason

        if target:
            reason = await verify_correction()
            if reason:
                return _correction_not_started(skill, f"existing PR correction not started: {reason}")

        # Providers Fly refused for this correction before anything launched.
        refused_providers: tuple[str, ...] = ()

        async def launch():
            extra = {"exclude_providers": refused_providers} if refused_providers else {}
            if required_provider:
                extra["required_provider"] = required_provider
            return await run_skill(
                skill, fly_prompt, role=role or skill, task_entity_id=entity_id,
                agent_session_id=run_agent_session_id or "", notifier=notifier,
                action_class=action_class, repository=repository, runner="fly",
                fly_delivery=plan.spec(), queue_task_snapshot=task_snapshot, **extra,
            )  # fmt: skip

        refusals: list[str] = []

        def refused(reason):
            refusals.append(reason)
            return SkillResult(skill, False, None, "", "", error=reason,
                               fly_delivery_status="unknown")  # fmt: skip

        result = await build_delivery.run_fly_delivery(plan, launch, refused)
        # A correction is dispatched to one provider at a time. When Fly refused
        # that provider before anything launched, for a reason that is the
        # provider alone, and this attempt's own prelaunch receipt was proven
        # removed, the next Fly candidate runs in a fresh dispatch under its
        # own receipt, as a first delivery's provider loop would try it. Any
        # other outcome (a launch, an unknown launch, an unproven cleanup,
        # another refusal, no candidate left) keeps the result as it is.
        while (target and not refusals and result is not None
               and result.fly_delivery_not_launched
               and result.fly_delivery_cleanup == "released"
               and result.fly_provider_ineligible and result.fly_next_providers):
            newly = tuple(dict.fromkeys(
                p for p in (*result.attempted_providers, result.provider)
                if p and p not in refused_providers))
            if not newly:
                break  # nothing new to exclude: another try could only repeat it
            reason = await verify_correction()
            if reason:
                # The task, its policy or the PR changed during the refused
                # attempt. Its receipt was already released (checked above), so
                # stopping here leaves nothing behind and launches nothing.
                return _correction_not_started(skill, f"existing PR correction not started: {reason}")
            refused_providers = (*refused_providers, *newly)
            log.warning(f"[{DAEMON_NAME}] {skill} task {entity_id}: Fly cannot run "
                        f"{result.provider} for this correction ({result.error}); "
                        f"trying {result.fly_next_providers[0]} on Fly")
            result = await build_delivery.run_fly_delivery(plan, launch, refused)
            if result is not None:
                result.attempted_providers = (
                    *refused_providers,
                    *(p for p in result.attempted_providers if p not in refused_providers))
    if refusals:
        # Nothing was launched here: keep the refusal's own text (the recorded
        # delivery's status, run, branch and the recovery steps).
        log.info(f"[{DAEMON_NAME}] {skill} task {entity_id}: {refusals[0]}")
        return result
    if result is not None and result.fly_delivery_status:
        summary = build_delivery.fly_delivery_summary(result, plan.key)
        # The runner's record is its own report. run_fly_delivery read the real
        # PR back; it counts only when it is exactly what was reported.
        unverified = ""
        if result.fly_delivery_status in {"opened", "updated"} and result.fly_pr_url:
            unverified = ("" if result.fly_delivery_readback == "passed"
                          else result.fly_delivery_readback_reason or "the read-back did not run")
        if (result.fly_delivery_status in {"opened", "updated"} and result.fly_pr_url
                and not unverified):
            # The runner opens the PR after the model exits. Its read-back
            # supplies the artifact header the existing resolving gate verifies.
            result.stdout = (
                f"{result.stdout.rstrip()}\n{summary}\n"
                f"[{role or skill}] pull_request_link: {result.fly_pr_url}\n"
            )
            result.ok = True
        else:
            result.ok = False
            if not (target and result.fly_delivery_not_launched):
                result.error = (f"Fly delivery not verified: {unverified}. {summary}"
                                if unverified else summary)
        if result.fly_delivery_readback == "passed":
            log.info(f"[{DAEMON_NAME}] {skill} task {entity_id}: {summary} Read-back: passed.")
        elif result.fly_delivery_readback == "failed":
            log.info(f"[{DAEMON_NAME}] {skill} task {entity_id}: {summary} "
                     f"Read-back FAILED: {result.fly_delivery_readback_reason}.")
        else:
            log.info(f"[{DAEMON_NAME}] {skill} task {entity_id}: {summary}")
        if (not target and result.ok and result.fly_delivery_status == "opened"
                and result.fly_pr_number):
            await _label_canary_pull_request(skill, entity_id, repository,
                                             result.fly_pr_number, task_snapshot)
    return result


def _canary_label_for_task(task_snapshot) -> str:
    """The configured canary label when this task declares itself canary-lane
    work, else "".

    The declaration is the task's own ``tags`` list carrying exactly the label
    the swarm label gate is configured with. Nothing about the pull request
    (title, body, branch, author, repository) counts: adding the label opts the
    pull request into automatic swarm work. A gate that is off labels nothing."""
    label = _label_gate.required_label()
    if not label or not isinstance(task_snapshot, dict):
        return ""
    tags = task_snapshot.get("tags")
    if not isinstance(tags, (list, tuple)):
        return ""
    return label if _label_gate.carries_label(label, tags) else ""


def _gh_pr_labels(repo: str, number: int, token: str, label: str | None = None) -> tuple[int, str]:
    """Add *label* to the pull request (or, with no label, read its labels) as
    (returncode, stdout). Argv only, never a shell; the token is passed in the
    environment and never logged. The one place the canary labelling talks to
    GitHub; tests replace it."""
    import subprocess

    argv = ["gh", "api", f"repos/{repo}/issues/{number}/labels"]
    if label is not None:
        argv += ["-X", "POST", "-f", f"labels[]={label}"]
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False,
                          env={**os.environ, "GH_TOKEN": token, "GITHUB_TOKEN": token})
    return proc.returncode, proc.stdout or ""


async def _label_canary_pull_request(skill: str, entity_id: str, repository: str,
                                     number: int, task_snapshot) -> str:
    """Add the canary label to a pull request Fly just opened for a canary-lane
    task, then read the labels back. One attempt, never a retry, never a
    removal. Returns the label state it can actually show, and logs it in one
    line naming the pull request:

    * ``"confirmed"``: the read-back lists the label.
    * ``"absent"``: no request was sent, GitHub refused it with a 4xx, or the
      read-back succeeded and does not list the label.
    * ``"unknown"``: the request timed out, raised, or failed without a 4xx;
      or it succeeded and the read-back failed, was empty or was malformed.
      The label may or may not be on the pull request, and the label is what
      admits it to automatic review, so this is never reported as unlabelled.
    * ``""``: the task is not canary-lane work and nothing was attempted.

    Never raises, so the delivery result is unchanged in every case."""
    import json

    label = _canary_label_for_task(task_snapshot)
    if not label:
        return ""
    where = f"{repository}#{number}"
    head = f"[{DAEMON_NAME}] {skill} task {entity_id}:"

    def absent(why: str) -> str:
        log.warning(f"{head} canary label {label!r} is absent from pull request {where} "
                    f"({why}); this run did not place it in the canary lane")
        return "absent"

    def unknown(why: str) -> str:
        log.warning(f"{head} canary label {label!r} state is UNKNOWN on pull request {where} "
                    f"({why}); it may or may not be in the canary lane. Check its labels")
        return "unknown"

    def refusal_status(out: str) -> int | None:
        # gh api prints GitHub's error body on stdout; its "status" is the
        # only evidence of a definite refusal. Anything else is not one.
        try:
            status = int(json.loads(out).get("status"))
        except Exception:  # noqa: BLE001 - no readable status means no refusal shown
            return None
        return status if 400 <= status < 500 else None

    try:
        token = _token_for_agent_on_repo(skill, repository)
    except Exception as exc:  # noqa: BLE001 - labelling must never fail the delivery
        return absent(f"no label request was sent: credential lookup failed ({exc})")
    if not token:
        return absent("no label request was sent: no GitHub write credential for this repository")
    try:
        code, out = await asyncio.to_thread(_gh_pr_labels, repository, number, token, label)
    except Exception as exc:  # noqa: BLE001 - timeout or no response
        return unknown(f"label request raised without a response: {exc!r}")
    if code != 0:
        status = refusal_status(out)
        if status is not None:
            return absent(f"label request refused with HTTP {status}")
        return unknown(f"label request exited {code} without a refusal status")
    try:
        code, out = await asyncio.to_thread(_gh_pr_labels, repository, number, token)
    except Exception as exc:  # noqa: BLE001 - labelling must never fail the delivery
        return unknown(f"label request succeeded but the read-back raised: {exc!r}")
    if code != 0:
        return unknown(f"label request succeeded but the read-back exited {code}")
    if not (out or "").strip():
        return unknown("label request succeeded but the read-back was empty")
    try:
        raw = json.loads(out)
    except ValueError:
        raw = None
    if not (isinstance(raw, list) and all(
            isinstance(lbl, dict) and isinstance(lbl.get("name"), str) for lbl in raw)):
        return unknown("label request succeeded but the read-back was malformed")
    if not _label_gate.carries_label(label, [lbl["name"] for lbl in raw]):
        return absent("the read-back succeeded and does not list the label")
    log.info(f"{head} canary label {label!r} confirmed on pull request {where}. "
             f"Read-back: present.")
    return "confirmed"


CONFIDENCE_DRIVERS_MISSING = (
    "[COPY: confidence not supplied; inspect task spec or ask creator to add "
    "confidence_drivers]"
)
_CONFIDENCE_DRIVERS_MAX = 600


def _confidence_drivers_text(snapshot: dict) -> str:
    """The creator's own statement of what limits confidence, for the operator.

    A held task says "low confidence" or "never scored"; the creator may already
    have written WHY in `confidence_drivers`. The operator deciding the
    checkpoint should read it on the brief or the notification, not go digging
    in the task. Absent or blank, the line says so explicitly instead of
    vanishing, so a missing explanation is visible as missing. Collapsed to one
    line and bounded: this is rendered into a notification.
    """
    raw = snapshot.get("confidence_drivers")
    if isinstance(raw, (list, tuple)):
        raw = "; ".join(str(item) for item in raw if str(item).strip())
    text = " ".join(str(raw).split()) if raw is not None else ""
    if not text:
        return CONFIDENCE_DRIVERS_MISSING
    if len(text) > _CONFIDENCE_DRIVERS_MAX:
        text = text[: _CONFIDENCE_DRIVERS_MAX - 1].rstrip() + "…"
    return text


def _shown_confidence(confidence: float, source: str) -> str:
    """Confidence for humans. A producer score is truncated, never rounded, so
    a figure shown beside a below-threshold decision cannot read as meeting it."""
    if source:
        return producer_confidence.display_confidence(confidence)
    return f"{confidence:.2f}"


def _scoring_summary(
    source: str,
    confidence: float,
    rationale: str,
    note: str,
    capped_from: float | None = None,
) -> str:
    """What the operator is told about the score, appended to the checkpoint
    summary and notification. A producer score carries its source and the
    scorer's own explanation, or says plainly that none was given; a task the
    scorer did not score says why when that is known."""
    if source:
        capped = (
            f" The scorer reported {producer_confidence.display_confidence(capped_from)}; "
            "the rubric's hard floor (a missing input or an unresolved conflict) "
            "capped it."
            if capped_from is not None
            else ""
        )
        return (
            f" Scored {_shown_confidence(confidence, source)} by {source}.{capped} "
            "Scorer's assessment: "
            f"{rationale or 'no explanation was supplied'}."
        )
    if note:
        return f" Producer scoring was not applied: {note}."
    return ""


# ── Deferral behind an in-flight build: durable record + recovery sweep ──────
#
# A cicada task about an issue that is being built right now is independent work:
# it waits, and runs when the build ends. `task.created` arrives once per entity
# per process, so the wait cannot live in memory — a restart would drop it with
# no trace. The deferral is therefore written on the task itself (existing task
# fields, see build_delivery) and a bounded sweep, run at startup and whenever a
# build's claim is released, re-dispatches exactly the tasks this mechanism marked
# whose build is no longer running. General reconciliation stays off and the
# historical backlog is never read for dispatch.

# Bounds on the recovery sweep. Every marked task is examined in every run; a run
# is a trigger (startup or a build release) plus its continuations:
#   * _RECOVERY_BATCH tasks are examined per pass;
#   * while unexamined tasks remain, the next pass is scheduled
#     _RECOVERY_PASS_DELAY_S later (so N marked tasks take ceil(N/batch) passes,
#     about 2 s apart, with no other event needed);
#   * at most _RECOVERY_CONCURRENCY deferred dispatches run at once;
#   * a failed listing is retried _RECOVERY_LIST_RETRIES times,
#     _RECOVERY_LIST_RETRY_DELAY_S apart, then left to the next trigger.
_RECOVERY_BATCH = 25
_RECOVERY_PASS_DELAY_S = 2.0
_RECOVERY_CONCURRENCY = 3
_RECOVERY_LIST_RETRIES = 3
_RECOVERY_LIST_RETRY_DELAY_S = 30.0


def _per_loop(registry: "weakref.WeakKeyDictionary", make):
    """One primitive per event loop: an asyncio lock or semaphore binds to the loop
    it first contends on, and the daemon has one loop but its tests start many."""
    loop = asyncio.get_running_loop()
    item = registry.get(loop)
    if item is None:
        item = registry[loop] = make()
    return item


_recovery_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_recovery_slots: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _recovery_lock() -> asyncio.Lock:
    return _per_loop(_recovery_locks, asyncio.Lock)


def _recovery_slot() -> asyncio.Semaphore:
    return _per_loop(_recovery_slots, lambda: asyncio.Semaphore(_RECOVERY_CONCURRENCY))


_recovering: set[str] = set()
# Problems already put in front of the operator, by (task or "list", kind): each is
# reported once per process, so a record that stays broken is not re-announced by
# every sweep, and the sweep still moves past it every time.
_surfaced: set[tuple[str, str]] = set()
_recovery_notifier: "Notifier | None" = None


def _expected_deferral(claim: "build_delivery.BuildClaim") -> dict:
    return {
        "status": TaskStatus.PENDING.value,
        "disposition": build_delivery.DEFERRED_DISPOSITION,
        "dispatch_context": build_delivery.deferral_context(claim),
        "blocked_reason": build_delivery.deferral_reason(claim),
    }


def _write_deferral(entity_id: str, claim: "build_delivery.BuildClaim", attempt: int) -> str:
    """Write the deferral record in commit order, each write CONDITIONAL on the
    version the previous step left: disposition, dispatch_context, status, then
    blocked_reason LAST (the commit marker). Stops at the first failed write, so the
    marker is never written after a failure.

    Returns "ok", "failed" (a write was refused for any reason other than a version
    conflict, or no version token was available, so nothing could be conditioned),
    "unversioned" (a write committed but returned no version: the chain STOPS there
    rather than adopt a version it did not validate) or "conflict" (the task changed
    since it was read: NOTHING further is written and the caller re-reads; a task
    that moved on is never stamped with a deferral).
    """
    expected = _expected_deferral(claim)
    # A retry uses its own idempotency keys: a write the server dropped but
    # acknowledged would otherwise be answered "already done" and never applied.
    suffix = f"deferred-{claim.run_id}" + (f"-retry{attempt}" if attempt else "")
    snap, version = fetch_task_snapshot_and_version(entity_id)
    if snap is None or not version:
        return "failed"
    if normalize_status(snap.get("status")) not in ("", TaskStatus.PENDING.value):
        return "conflict"
    for field in ("disposition", "dispatch_context", "status", "blocked_reason"):
        write = set_task_field_if_version(
            entity_id, field, expected[field],
            expected_version=version, handler=DAEMON_NAME, key_suffix=suffix,
        )
        if write.conflict:
            return "conflict"
        if not write.ok:
            return "failed"
        version = write.version
        if not version:
            # Committed, but there is nothing to condition the next write on. Do NOT
            # fetch a replacement version and carry on: that version belongs to a
            # state this chain never validated, so a hold that landed in between
            # would pass the check and be replaced. Stop; the bounded retry re-reads
            # the task from the beginning and revalidates it (pending, expected
            # state), and the partial record is left to the reason-last rule.
            return "unversioned"
    return "ok"


def _deferral_persisted(entity_id: str, claim: "build_delivery.BuildClaim") -> list[str]:
    """What the task does NOT hold of the deferral record, read back (empty = all held)."""
    try:
        snap = fetch_task_snapshot(entity_id)
    except Exception as exc:  # noqa: BLE001 — an unreadable task is unproven
        return [f"read-back failed ({type(exc).__name__})"]
    if not isinstance(snap, dict):
        return ["read-back returned nothing"]
    missing = []
    for field, want in _expected_deferral(claim).items():
        got = snap.get(field)
        if field == "status":
            got = normalize_status(got)
        if got != want:
            missing.append(field)
    return missing


class DeferralOutcome(str, Enum):
    """What `_record_deferral` leaves behind, which decides what the caller must do.

    RECORDED       the deferral is on the task and read back: the sweep owns it.
    INTACT_MARKER  the deferral could not be confirmed, but a COMPLETE marker is
                   (or may be) on the task, so the sweep WILL act on it. The
                   operator was told exactly that; the caller must give it the same
                   catch-up as a recorded deferral, or the promise is empty.
    NOT_HELD       the marker is gone or does not qualify: nothing will dispatch it.
    MOVED_ON       the task was dispatched, finished or cancelled (by a release
                   sweep or someone else) while the deferral was being recorded;
                   nothing is left to do for it.
    MOVED_TO_GATE  the task is now held at a gate or waiting on a person; it may
                   need the operator's decision, and Apis did not touch it.
    STATE_UNKNOWN  the task is in a state Apis cannot classify; it was not touched.
    """

    RECORDED = "recorded"
    INTACT_MARKER = "intact_marker"
    NOT_HELD = "not_held"
    MOVED_ON = "moved_on"
    MOVED_TO_GATE = "moved_to_gate"
    STATE_UNKNOWN = "state_unknown"

    @property
    def sweep_owns_it(self) -> bool:
        return self in (DeferralOutcome.RECORDED, DeferralOutcome.INTACT_MARKER)


# What a task's status means for a deferral that was being recorded. Each status
# is read, never explained: the notice states the status that was OBSERVED and when,
# and says what to check; it makes no claim about how the task got there.
#
# status (after `normalize_status`, which folds completed->done and
# cancelled->declined; plus `in_progress`, which agents write for a running task)
#
#   routed, executing, in_progress, verified   active    MOVED_ON       check it is running
#   failed                                     failed    MOVED_ON       watchdog may retry; check
#   done, declined, superseded                 terminal  MOVED_ON       "no action needed" only if
#                                                                       no marker remains AND
#                                                                       nothing is queued for it
#   awaiting_approval, awaiting_input, blocked gate      MOVED_TO_GATE  may need the operator
#   pending / absent                           (not moved)              judged by the marker
#   anything else                              unknown   STATE_UNKNOWN  check it
_STATUS_KINDS: dict[str, tuple[str, "DeferralOutcome"]] = {
    "routed": ("active", DeferralOutcome.MOVED_ON),
    "executing": ("active", DeferralOutcome.MOVED_ON),
    "in_progress": ("active", DeferralOutcome.MOVED_ON),
    "verified": ("active", DeferralOutcome.MOVED_ON),
    "failed": ("failed", DeferralOutcome.MOVED_ON),
    "done": ("terminal", DeferralOutcome.MOVED_ON),
    "declined": ("terminal", DeferralOutcome.MOVED_ON),
    "superseded": ("terminal", DeferralOutcome.MOVED_ON),
    "awaiting_approval": ("gate", DeferralOutcome.MOVED_TO_GATE),
    "awaiting_input": ("gate", DeferralOutcome.MOVED_TO_GATE),
    "blocked": ("gate", DeferralOutcome.MOVED_TO_GATE),
}


def _read_stamp() -> str:
    """When a task was read, for notices that state an observation."""
    return datetime.now(timezone.utc).strftime("%H:%M:%SZ")


def _moved_notice(head: str, entity_id: str, state: dict) -> str:
    """The notice for a task that is no longer pending: what was OBSERVED, not why."""
    status, kind, stamp = state["status"], state["kind"], state["read_at"]
    base = f"{head}; the task's status is now {status} (read at {stamp})"
    left = state["left"]
    if kind == "active":
        return (
            f"{base}. Apis did not change it. Check that it is running as expected; "
            "this read does not show what moved it there."
        )
    if kind == "failed":
        return (
            f"{base}. Apis did not change it. The watchdog may retry a failed task; "
            "check it if it does not recover."
        )
    if kind == "terminal":
        queued = entity_id in _recovering
        if not left and not queued:
            return (
                f"{base}. It is in a terminal state, no deferral marker remains on it "
                "and Apis has nothing queued for it: no action needed."
            )
        extra = (
            f" A deferral marker remains on it ({', '.join(left)}); Apis will not "
            "act on a task in this state, so clear it if you do not want it there."
            if left else ""
        )
        extra += " Apis still has it queued; check it." if queued else ""
        return f"{base}. Apis did not change it.{extra}"
    # gate
    detail = f" ({state['detail']})" if state["detail"] else ""
    return (
        f"{base}. It is waiting at a gate{detail} and may need your decision. "
        "Apis did not change it."
    )


async def _record_deferral(
    entity_id: str, snapshot: dict, claim: "build_delivery.BuildClaim", notifier: Notifier
) -> "DeferralOutcome":
    """Mark the task deferred behind ``claim`` and PROVE it by reading it back.

    A write's success status is not persistence (failure_posture.md, rule 6): the
    deferral is acknowledged only when the task read back holds the expected
    status, disposition, dispatch_context and reason. A missing or mismatched
    field is a failed write: it is written once more.

    If it still does not hold, nothing is kept in memory and the task is NOT
    dispatched: the deferral fields are put back to what the task read before
    (best effort, so a half-written marker cannot get it picked up later) and the
    operator is told, once per task, which fields did not persist and what to do.
    A deferral either has a durable record or visibly does not exist; there is no
    third, hidden state.
    """

    def _attempt() -> list[str]:
        problems: list[str] = []
        for attempt in (0, 1):
            wrote = _write_deferral(entity_id, claim, attempt)
            problems = _deferral_persisted(entity_id, claim)
            if wrote == "ok" and not problems:
                return []
            if wrote == "conflict":
                problems = ["the task changed while it was being recorded (version conflict)"]
            elif wrote == "unversioned":
                problems = [
                    "a write committed but returned no version token, so the chain "
                    "stopped to be re-read"
                ]
            elif wrote == "failed" and not problems:
                problems = ["a write was refused or could not be made conditional"]
            log.warning(
                f"[{DAEMON_NAME}] deferral of task {entity_id} did not persist "
                f"(attempt {attempt + 1}/2): {', '.join(problems)}"
            )
        return problems

    problems = await asyncio.to_thread(_attempt)
    if not problems:
        return DeferralOutcome.RECORDED
    state = await asyncio.to_thread(_roll_back_deferral, entity_id, snapshot, claim)
    fields = ", ".join(problems)
    where = f"{claim.repository}#{claim.number}"
    head = f"Apis could not record a deferral for {entity_id}"
    outcome = state["outcome"]
    if state["verdict"] == "cleared":
        left = f" Fields left behind: {', '.join(state['left'])}." if state["left"] else ""
        text = (
            f"{head}; it was NOT held and NOT dispatched (did not persist: "
            f"{fields}).{left} Re-dispatch it by hand when the build of {where} ends."
        )
    elif state["verdict"] == "moved":
        text = _moved_notice(head, entity_id, state)
    elif state["verdict"] == "unknown_state":
        text = (
            f"{head}; the task's status is now {state['status']!r} (read at "
            f"{state['read_at']}), which Apis does not recognise. Apis did not "
            "change it. Check it."
        )
    elif state["verdict"] == "intact":
        text = (
            f"{head} and could not clear its marker; Apis WILL re-dispatch it when "
            f"the build of {where} ends unless you cancel the task (did not persist: "
            f"{fields}; marker fields still present: {', '.join(state['left'])})."
        )
    else:
        text = (
            f"{head} and could not verify the task's state afterwards (did not "
            f"persist: {fields}). If its deferral marker is intact Apis may "
            f"re-dispatch it when the build of {where} ends; check the task and "
            "cancel it if that is not wanted."
        )
    log.error(f"[{DAEMON_NAME}] could not record the deferral of task {entity_id}: {text}")
    _surface_once(
        notifier, (entity_id, "unrecorded"), text, {"surfaced": 0, "already_surfaced": 0}
    )
    return outcome


_DEFERRAL_FIELDS = ("disposition", "dispatch_context", "blocked_reason")


def _roll_back_deferral(entity_id: str, snapshot: dict, claim: "build_delivery.BuildClaim") -> dict:
    """Undo a deferral that did not persist, compare-and-set, and say what is true.

    The reason (the commit marker) is cleared first, then dispatch_context, then
    disposition. Before EACH clear the task is read again and the clear is made only
    if the task is still as this attempt left it: status pending, and every
    deferral field either ours, unchanged from before, or already cleared. If
    anything else has changed (a newer gate hold, a dispatch, a cancellation, a
    value someone else wrote) the rollback stops with nothing further written and
    classifies from what is there: a newer status or hold is never overwritten.
    It also stops at the first failed clear, so only a failure to clear the reason
    itself can leave a complete marker.

    Then ONE read decides what the operator is told, from what the task holds:
    ``cleared`` (the marker does not qualify), ``intact`` (it still qualifies, so the
    sweep WILL dispatch it), ``moved`` (the task is past pending: see
    ``_STATUS_KINDS``), ``unknown_state`` (a status that maps to nothing) or
    ``unknown`` (it cannot be read).
    """
    suffix = f"deferral-rollback-{claim.run_id}"
    expected = _expected_deferral(claim)
    before = {f: snapshot.get(f) or "" for f in _DEFERRAL_FIELDS}
    done: set[str] = set()

    def _still_as_left(fresh: dict) -> bool:
        if normalize_status(fresh.get("status")) not in ("", TaskStatus.PENDING.value):
            return False
        for f in _DEFERRAL_FIELDS:
            allowed = {before[f], ""} | (set() if f in done else {expected[f]})
            if (fresh.get(f) or "") not in allowed:
                return False
        return True

    for field in ("blocked_reason", "dispatch_context", "disposition"):
        try:
            fresh, version = fetch_task_snapshot_and_version(entity_id)
        except Exception:  # noqa: BLE001 — cannot tell what the task is: write nothing
            fresh, version = None, None
        if not isinstance(fresh, dict) or not version or not _still_as_left(fresh):
            break
        if (fresh.get(field) or "") != expected[field]:
            done.add(field)  # nothing of ours to clear here
            continue
        # CONDITIONAL on the version just read: if anything lands between that read
        # and this write (a gate hold, a dispatch, anyone's edit) Neotoma refuses it
        # and writes nothing. The loop then stops and the task is classified from
        # what is now there; there is no unconditional clear anywhere.
        write = set_task_field_if_version(
            entity_id, field, before[field],
            expected_version=version, handler=DAEMON_NAME, key_suffix=suffix,
        )
        if not write.ok:
            log.warning(
                f"[{DAEMON_NAME}] rollback of {field} on task {entity_id} "
                f"{'conflicted — the task changed' if write.conflict else 'failed'}"
            )
            break
        done.add(field)

    return _classify_deferral_state(entity_id, claim)


def _classify_deferral_state(entity_id: str, claim: "build_delivery.BuildClaim") -> dict:
    """One read of the task, classified by its ACTUAL status and marker."""
    expected = _expected_deferral(claim)
    try:
        fresh = fetch_task_snapshot(entity_id)
    except Exception:  # noqa: BLE001 — unknown, said as such
        fresh = None
    if not isinstance(fresh, dict):
        return {"verdict": "unknown", "left": [], "outcome": DeferralOutcome.INTACT_MARKER}
    status = normalize_status(fresh.get("status"))
    left_now = [f for f in _DEFERRAL_FIELDS if fresh.get(f) == expected[f]]
    if status not in ("", TaskStatus.PENDING.value):
        stamp = _read_stamp()
        mapped = _STATUS_KINDS.get(status)
        if mapped is None:
            return {
                "verdict": "unknown_state", "status": fresh.get("status"),
                "read_at": stamp, "left": left_now,
                "outcome": DeferralOutcome.STATE_UNKNOWN,
            }
        kind, outcome = mapped
        detail = str(fresh.get("blocked_reason") or "")[:140]
        if detail.startswith("Deferred:"):
            detail = ""
        return {
            "verdict": "moved", "status": fresh.get("status") or status, "kind": kind,
            "read_at": stamp, "detail": detail, "left": left_now, "outcome": outcome,
        }
    left = [f for f in _DEFERRAL_FIELDS if fresh.get(f) == expected[f]]
    _, verdict = _qualify_deferred(entity_id, fresh)
    if verdict == "":
        return {"verdict": "intact", "left": left, "outcome": DeferralOutcome.INTACT_MARKER}
    return {"verdict": "cleared", "left": left, "outcome": DeferralOutcome.NOT_HELD}


def install_build_release_hook(notifier: Notifier) -> None:
    """Sweep for deferred tasks whenever a build's claim is released."""
    global _recovery_notifier
    _recovery_notifier = notifier

    def _released(key: tuple[str, int]) -> None:
        schedule_deferred_recovery()

    build_delivery.set_release_hook(_released)


async def start_deferred_recovery(notifier: Notifier) -> dict:
    """What Apis does at startup for deferred tasks: arm the release hook, then sweep.

    The hook goes in first so a build that ends while the sweep runs is not missed.
    """
    install_build_release_hook(notifier)
    return await recover_deferred_tasks(notifier)


def _spawn_background(coro, name: str) -> None:
    task = asyncio.get_running_loop().create_task(coro, name=name)
    _background_dispatch_tasks.add(task)
    task.add_done_callback(_background_dispatch_done)


def schedule_deferred_recovery() -> None:
    """Start a recovery run in the background (no-op without a loop/notifier)."""
    if _recovery_notifier is None or cloud_only.skip_catch_up(
        "deferred-build recovery on build release", log
    ):
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        log.error(
            f"[{DAEMON_NAME}] build released outside an event loop — deferred "
            "tasks will be picked up at the next startup sweep"
        )
        return
    _spawn_background(
        recover_deferred_tasks(_recovery_notifier), "apis-deferred-recovery"
    )


def _surface_once(notifier: Notifier, key: tuple[str, str], message: str, counts: dict) -> None:
    """Tell the operator about one problem, once per process; the sweep moves on."""
    if key in _surfaced:
        counts["already_surfaced"] += 1
        return
    _surfaced.add(key)
    counts["surfaced"] += 1
    notifier.send(message, priority=Priority.WARN, handler=DAEMON_NAME)


async def recover_deferred_tasks(
    notifier: Notifier, *, visited: set[str] | None = None, list_attempt: int = 0
) -> dict:
    """Re-dispatch the tasks deferred behind a build that is no longer running.

    Selects ONLY tasks this mechanism marked (`pending` + the deferral
    disposition). A run examines EVERY one of them: it works through them in
    batches and schedules its own continuation until none is left unexamined, so
    nothing depends on a later event, on earlier records becoming runnable, or on
    another build ending. A task that cannot be read or resolved is surfaced to
    the operator once and the run moves past it. Each runnable task goes through
    ``dispatch_task``, so the readiness and execution gates apply. Never raises.
    """
    visited = visited if visited is not None else set()
    counts = {
        "found": 0, "examined": 0, "redispatched": 0, "still_building": 0,
        "no_longer_deferred": 0, "surfaced": 0, "already_surfaced": 0, "remaining": 0,
    }
    async with _recovery_lock():
        try:
            rows = await asyncio.to_thread(
                query_all_entities,
                "task",
                snapshot_filters={
                    "status": {"op": "eq", "value": TaskStatus.PENDING.value},
                    "disposition": {"op": "eq", "value": build_delivery.DEFERRED_DISPOSITION},
                },
            )
            reason = "the task query failed"
        except Exception as exc:  # noqa: BLE001 — never raise out of the sweep
            log.exception(f"[{DAEMON_NAME}] deferred-task query crashed")
            rows = None
            reason = f"{type(exc).__name__}: {exc}"
        if rows is None:
            _surface_once(
                notifier,
                ("list", "query"),
                "Apis could not list the tasks deferred behind a build "
                f"({reason}). Deferred tasks stay pending and are not lost; Apis "
                "retries shortly, and if it keeps failing, find tasks whose reason "
                "starts 'Deferred:' and re-dispatch them once the build has ended.",
                counts,
            )
            if list_attempt < _RECOVERY_LIST_RETRIES:
                _continue_later(
                    notifier, visited, _RECOVERY_LIST_RETRY_DELAY_S, list_attempt + 1
                )
            return counts
        ids = [str(r.get("entity_id") or "") for r in rows if r.get("entity_id")]
        counts["found"] = len(ids)
        unexamined = [i for i in ids if i not in visited]
        batch = unexamined[:_RECOVERY_BATCH]
        visited.update(batch)
        counts["remaining"] = len(unexamined) - len(batch)

        for entity_id in batch:
            counts["examined"] += 1
            await _examine_deferred(entity_id, notifier, counts)

    if counts["remaining"]:
        _continue_later(notifier, visited, _RECOVERY_PASS_DELAY_S, 0)
    if counts["found"]:
        log.info(f"[{DAEMON_NAME}] deferred-task recovery pass: {counts}")
    return counts


def _continue_later(
    notifier: Notifier, visited: set[str], delay: float, list_attempt: int
) -> None:
    async def _go() -> None:
        await asyncio.sleep(delay)
        await recover_deferred_tasks(notifier, visited=visited, list_attempt=list_attempt)

    _spawn_background(_go(), "apis-deferred-recovery-continue")


def _qualify_deferred(entity_id: str, fresh: dict) -> "tuple[tuple[str, int] | None, str]":
    """Judge a task as it reads NOW: (build it waits for, verdict).

    Verdict is "" when the task is still deferred and resolvable, else why not:
    ``no_longer_deferred`` (not pending, or no longer marked) or ``unresolvable``
    (marked, but its dispatch_context is missing or malformed, or its reason is not
    the recorded form for that context). Pure: no I/O, so
    it is applied to every fresh read, at examination and again just before
    dispatch. Every deferral has a durable record, so there is nothing else to
    consult.
    """
    marked = fresh.get("disposition") == build_delivery.DEFERRED_DISPOSITION
    if normalize_status(fresh.get("status")) != TaskStatus.PENDING.value or not marked:
        return None, "no_longer_deferred"
    context = build_delivery.parse_deferral_context(fresh.get("dispatch_context"))
    # The reason is the commit marker: a record without the exact reason for THIS
    # context is a half-written or half-removed one, never a deferral to act on.
    if not context or not build_delivery.reason_matches_context(
        fresh.get("blocked_reason"), context
    ):
        return None, "unresolvable"
    return (context[0], context[1]), ""


def _unresolvable_notice(entity_id: str, notifier: Notifier, counts: dict) -> None:
    _surface_once(
        notifier, (entity_id, "unresolvable"),
        f"Deferred task {entity_id} does not say which build it waits for, "
        "so it was not re-dispatched. Check that no build of its issue is "
        "running, then re-dispatch it by hand.",
        counts,
    )


async def _examine_deferred(entity_id: str, notifier: Notifier, counts: dict) -> None:
    """Decide one marked task: run it, leave it, or surface it. Never raises."""
    try:
        if entity_id in _recovering:
            return
        fresh = await asyncio.to_thread(fetch_task_snapshot, entity_id)
        if fresh is None:
            _surface_once(
                notifier, (entity_id, "unreadable"),
                f"Deferred task {entity_id} could not be re-read, so it was not "
                "re-dispatched. Open it in Neotoma and re-dispatch it by hand once "
                "its build has ended.",
                counts,
            )
            return
        waiting_for, verdict = _qualify_deferred(entity_id, fresh)
        if verdict == "no_longer_deferred":
            counts["no_longer_deferred"] += 1
            log.info(
                f"[{DAEMON_NAME}] deferred task {entity_id!r} is no longer "
                f"deferred (status={fresh.get('status')!r}) — not re-dispatching"
            )
            return
        if verdict == "unresolvable":
            _unresolvable_notice(entity_id, notifier, counts)
            return
        if build_delivery.active_build(*waiting_for):
            counts["still_building"] += 1
            return
        approved_context = fresh.get("dispatch_context")
        if not approved_context:  # unreachable: a resolvable task has one
            raise AssertionError("refusing to enqueue a deferred dispatch with no approved context")
        _recovering.add(entity_id)
        counts["redispatched"] += 1
        _spawn_background(
            _redispatch_deferred(entity_id, approved_context, notifier),
            f"apis-deferred-{entity_id}",
        )
    except Exception as exc:  # noqa: BLE001 — one task must never stop the batch
        log.exception(f"[{DAEMON_NAME}] examining deferred task {entity_id} crashed")
        _surface_once(
            notifier, (entity_id, "crashed"),
            f"Deferred task {entity_id} could not be examined ({type(exc).__name__}); "
            "Apis moved on to the others. Re-dispatch it by hand once its build "
            "has ended.",
            counts,
        )


async def _redispatch_deferred(
    entity_id: str, approved_context: str, notifier: Notifier
) -> None:
    """Dispatch a deferred task from a FRESH read taken after its slot is won.

    A task can wait a long time for a slot (a dispatch awaits a whole agent run),
    and may be completed, cancelled, superseded or re-marked in the meantime; a
    read taken before the wait says nothing about that. So after the slot is
    acquired, and immediately before dispatch, the task is read again and must
    still be pending, marked deferred, with EXACTLY the dispatch_context it was
    approved with (always compared; an empty approved context is refused), and its
    build not running again. If it no longer qualifies nothing is dispatched or
    written (a quiet log line); a context that is now missing or malformed is
    reported through the same once-only `unresolvable` notice as at examination.
    If the task cannot be read the operator is told once. What is dispatched is
    that fresh read.
    """
    counts = {"surfaced": 0, "already_surfaced": 0}
    try:
        if not approved_context:
            log.error(
                f"[{DAEMON_NAME}] refusing to dispatch deferred task {entity_id!r}: "
                "no approved dispatch_context to compare against"
            )
            return
        async with _recovery_slot():
            fresh = await asyncio.to_thread(fetch_task_snapshot, entity_id)
            if fresh is None:
                _surface_once(
                    notifier, (entity_id, "unreadable"),
                    f"Deferred task {entity_id} could not be re-read when its turn "
                    "came, so it was not re-dispatched. Open it in Neotoma and "
                    "re-dispatch it by hand once its build has ended.",
                    counts,
                )
                return
            waiting_for, verdict = _qualify_deferred(entity_id, fresh)
            reason = ""
            if verdict == "unresolvable":
                _unresolvable_notice(entity_id, notifier, counts)
                reason = "its dispatch_context is missing or malformed"
            elif verdict:
                reason = f"it is no longer deferred (status={fresh.get('status')!r})"
            elif fresh.get("dispatch_context") != approved_context:
                reason = "it was re-marked behind a different build while it waited"
            elif build_delivery.active_build(*waiting_for):
                reason = "its build is running again"
            if reason:
                log.info(
                    f"[{DAEMON_NAME}] deferred task {entity_id!r} not dispatched "
                    f"after waiting for a slot: {reason}"
                )
                return
            await dispatch_task(
                entity_id,
                fresh,
                trigger="build_released",
                notifier=notifier,
                snapshot_hydrated=True,
            )
    finally:
        _recovering.discard(entity_id)


# ── Restart before launch: a Fly delivery left executing with no record ──────
#
# A Fly delivery task becomes EXECUTING well before its delivery receipt is
# reserved: the run session is opened, the build claim taken and (for a
# correction) the PR re-read first. An Apis restart in that window (the
# redeploy after a merge to main is the usual cause, and its wait reads only
# the Fly ledger) leaves the task EXECUTING with no receipt, no run and nobody
# awaiting it. Seen on 2026-11-06: approved, dispatched, restarted 12 s later,
# and no run followed.
#
# The startup sweep below finds exactly those tasks, once per process, and
# names each to the operator. It never relaunches one: whether a stranded run
# launched or finished is not confirmed (the sweep does not take a Fly receipt
# as proof of a run), and resuming would reuse an approval the dispatcher
# already consumed. It runs at every startup whatever the current Fly opt-in,
# reports every task of a Fly delivery class (or whose routing it cannot
# determine) and writes nothing; the operator checks for an earlier run and,
# if none ran, files a new task with a different title for the same work and
# releases its checkpoint.

# Task ids inside ``dispatch_task`` in this process: the sweep leaves them to
# the dispatch already running (an event can arrive while the sweep runs).
_tasks_in_dispatch: dict[str, int] = {}

# Executing-task recovery after a restart or network loss. A task left
# EXECUTING whose Fly run for exactly this task has settled in the ledger has
# exactly two outcomes: it is marked done only on a receipt that proves its
# delivery (a read-back pull request, or a pushed branch whose ref GitHub reads
# back with the recorded commit), and otherwise it is blocked as needing
# reconciliation, with the evidence that was read written into its reason.
# Recovery never routes a task for another run: a retry would need a ledger
# transition that keeps the settled receipt as evidence and reserves a new
# attempt, which this code does not have; automatic retry and that transition
# are deferred to markmhendrickson/ateles#1967. A task with no settled, owned receipt
# is left alone and reported. Every status write is conditioned on the version
# read with the expected status, so a task another worker moved meanwhile is
# never overwritten, and a terminal task is never written at all.
_RECOVERY_INTERVAL_S = 300


# [COPY: startup settlement left a launching receipt alone; says why and where to look]
_STARTUP_RECEIPT_SKIPPED = (
    "[%s] Fly startup settlement: receipt %s left unchanged because %s. "
    "Inspect it with `fly_delivery_receipt.py list`; do not clear it unless its task is closed.")
# [COPY: the receipt was settled but the closing audit line could not be written]
_STARTUP_RECEIPT_AUDIT_LOST = (
    "[%s] Fly startup settlement: receipt %s is settled in the ledger but its closing "
    "audit line was not written (%s). Check that the receipt and the audit file agree.")


def _record_dropped_fly_task(task_id: str, marker: str, reason: str) -> bool:
    """Leave a dated task note and block a stranded executing task, with read-back."""
    try:
        fresh = fetch_task_snapshot(task_id)
        if not isinstance(fresh, dict):
            return False
        status = normalize_status(fresh.get("status"))
        if status == TaskStatus.BLOCKED.value:
            return marker in (fresh.get("notes") or "")
        if status not in {state.value for state in TaskStatus}:
            return False
        if status != TaskStatus.EXECUTING.value:
            return False  # another worker has already moved this task
        previous = fresh.get("notes")
        if previous is None:
            previous = ""
        if not isinstance(previous, str):
            return False
        line = (f"Fly build interrupted by dispatcher restart ({marker}): {reason}. "
                "No automatic retry was started; inspect the receipt and branch before refiling.")
        dated = datetime.now(timezone.utc).isoformat(timespec="seconds") + ": " + line
        notes = previous if marker in previous else previous + ("\n" if previous else "") + dated
        outcome = _conditional_recovery_write(
            task_id, TaskStatus.EXECUTING.value,
            [("notes", notes), ("blocked_reason", line),
             ("status", TaskStatus.BLOCKED.value)],
            f"startup-dropped-{marker}", evidence=_recovery_evidence(fresh))
        return bool(outcome)
    except Exception:  # noqa: BLE001 — task read/write failure must reach the alert
        log.exception("[%s] Fly startup task %s could not be recorded", DAEMON_NAME, task_id)
        return False


def _startup_task_evidence(doc: dict, task_id: str, machines: dict) -> str:
    """Return why startup cannot prove this task has no surviving work."""
    try:
        fly_machine_status._check_envelope(machines)
        if (machines.get("complete") is not True or machines.get("errors")
                or {row["provider"] for row in machines["machines"]}
                != set(fly_machine_status.PROVIDERS)):
            return "machine state unknown"
        run_owners: dict[str, set[str]] = {}
        for run_id, row in doc["queue_waiters"].items():
            run_owners.setdefault(run_id, set()).add(row["task_id"])
        for run_id, row in doc["in_flight"].items():
            run_owners.setdefault(run_id, set()).add(row.get("task_id") or "")
        for row in doc.get("deliveries", {}).values():
            if row.get("run_id"):
                run_owners.setdefault(row["run_id"], set()).add(row.get("task_id") or "")
        for row in machines["machines"]:
            active = (row["machine_state"] != "absent" or row["run_id"] is not None
                      or row["job_run_id"] is not None or row["run_marker_present"] is True
                      or row["job_config_present"] is True)
            if not active:
                continue
            ids = {run_id for run_id in (row["run_id"], row["job_run_id"]) if run_id}
            owners = set().union(*(run_owners.get(run_id, set()) for run_id in ids))
            if (not ids or any(run_id not in run_owners for run_id in ids)
                    or not owners or "" in owners or len(owners) != 1):
                return "machine run owner unknown"
            if task_id in owners:
                return "live machine run"
        waiters = [row for row in doc["queue_waiters"].values()
                   if row["task_id"] == task_id]
        if any(row.get("review") for row in waiters):
            return "review waiter has no separate recovery record"
        if any(not fly_runner.owner_provably_dead(doc["owners"].get(row["owner"]))
               for row in waiters):
            return "later attempt has a live or unknown waiter"
        if any(row.get("task_id") == task_id for row in doc["in_flight"].values()):
            return "in-flight run"
        receipts = [row for row in doc.get("deliveries", {}).values()
                    if row.get("task_id") == task_id]
        if any(row.get("status") in {"opened", "updated", "pr_failed"}
               or row.get("run_id") not in (None, "")
               or row.get("commit") not in (None, "") for row in receipts):
            return "delivered or changed receipt"
    except (KeyError, TypeError, ValueError):
        return "ledger evidence unknown"
    return ""


async def settle_orphaned_fly_startup(notifier: Notifier | None = None,
                                     reported_unknown: set[str] | None = None) -> dict[str, int]:
    """Settle only a Fly launch receipt whose pre-start owner or launch is no longer live.

    This runs once before the dispatcher accepts events, including in cloud-only
    mode. Dead queued work is blocked for operator reconciliation, not retried.
    """
    import fly_delivery_receipt

    counts = {"receipts": 0}
    started_at = time.time()
    try:
        ledger = build_delivery._delivery_ledger()
        if not ledger.path.exists():
            raise fly_runner.FlyLedgerError("missing ledger")
        doc = await asyncio.to_thread(ledger.snapshot)
        waiters = doc.get("queue_waiters", {})
        owners = doc["owners"]
        if any(row["owner"] not in owners for row in waiters.values()):
            raise fly_runner.FlyLedgerError("queue owner record missing")
    except Exception as exc:  # noqa: BLE001 — no partial ledger read is proof
        log.error("[%s] Fly startup settlement: ledger unknown (%s)",
                  DAEMON_NAME, type(exc).__name__)
        if notifier is not None:
            try:
                sent = notifier.send("Fly dispatcher restart: tasks confirmed blocked (0): none; "
                              "task updates unconfirmed (0): none; waiters removed (0): none; "
                              "cleanup unknown: True; not touched: ledger state unknown.",
                              priority=Priority.BLOCKER, handler=DAEMON_NAME,
                              dedupe_key=f"fly-startup-unknown:{started_at}", retryable=True)
                if sent and reported_unknown is not None:
                    reported_unknown.add("ledger")
            except Exception:  # noqa: BLE001 — local report remains
                log.exception("[%s] Fly startup alert could not be sent", DAEMON_NAME)
        log.info("[%s] Fly startup settlement: receipts=0", DAEMON_NAME)
        return counts

    dead = [(run_id, row) for run_id, row in waiters.items()
            if not row.get("review", False)
            and fly_runner.owner_provably_dead(owners.get(row["owner"]))]
    receipt_candidates = any(
        entry.get("status") == "launching" and entry.get("run_id") == ""
        for entry in doc.get("deliveries", {}).values())
    machines = None
    machines_known = not dead and not receipt_candidates
    if dead or receipt_candidates:
        try:
            # An unidentified run on any provider can own a task in this
            # ledger. A partial provider read cannot prove recovery safe.
            machines = await fly_machine_status.collect(fly_machine_status.PROVIDERS)
            fly_machine_status._check_envelope(machines)
            if not machines["complete"]:
                raise ValueError("incomplete Fly machine read")
            machines_known = True
        except Exception as exc:  # noqa: BLE001 — machine state is unknown
            log.error("[%s] Fly startup settlement: machine state unknown (%s)",
                      DAEMON_NAME, type(exc).__name__)

    for key, entry in doc.get("deliveries", {}).items():
        if entry.get("status") != "launching":
            continue  # only a launching receipt is this function's business
        task_id = entry.get("task_id")
        if (not _exact_text(task_id) or not isinstance(entry.get("branch"), str)
                or not isinstance(entry.get("recorded_at"), (int, float))):
            skipped = "its evidence is incomplete or malformed"
        elif entry.get("run_id") != "" or entry.get("commit") not in (None, ""):
            skipped = "a run was already launched, so the run's own settlement owns it"
        elif entry["recorded_at"] >= started_at:
            skipped = "it was recorded after this daemon started"
        elif any(row.get("task_id") == task_id for row in doc["in_flight"].values()):
            skipped = "its task is still in flight"
        else:
            skipped = ""
        if skipped:
            log.info(_STARTUP_RECEIPT_SKIPPED, DAEMON_NAME, key, skipped)
            continue
        identity = {"by": "apis", "action": "settle_delivery_receipt", "key": key,
                    "status": "launching", "run_id": "", "branch": entry.get("branch"),
                    "commit": entry.get("commit"), "recorded_at": entry["recorded_at"],
                    "source_task": task_id}
        try:
            def audit_intent() -> None:
                fly_delivery_receipt._append_audit(
                    ledger, {**identity, "stage": "settling", "at": datetime.now(timezone.utc).isoformat()})

            changed = await asyncio.to_thread(
                ledger.settle_orphaned_delivery, key, entry, task_id, started_at,
                machine_status=machines if machines_known else None,
                before=audit_intent)
            if not changed:
                log.info("[%s] Fly startup settlement: receipt %s left unchanged; "
                         "live or unknown work or changed evidence", DAEMON_NAME, key)
                continue
            counts["receipts"] += 1
            log.info("[%s] Fly startup settlement: receipt %s not_delivered (task %s)",
                     DAEMON_NAME, key, task_id)
            try:
                fly_delivery_receipt._append_audit(
                    ledger, {**identity, "stage": "settled", "at": datetime.now(timezone.utc).isoformat()})
            except Exception as exc:  # noqa: BLE001 — the receipt is already settled
                log.error(_STARTUP_RECEIPT_AUDIT_LOST, DAEMON_NAME, key, type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 — uncertain writes stay visible for inspection
            log.error("[%s] Fly startup settlement: receipt %s uncertain (%s)",
                      DAEMON_NAME, key, type(exc).__name__)
    # Include receipts settled on a previous startup whose task write was lost
    # to a crash. A receipt without the startup marker is another run's result.
    untouched: dict[str, str] = {}
    blocked: list[str] = []
    unconfirmed: list[str] = []
    removed: list[str] = []
    cleanup_unknown = not machines_known
    try:
        current = await asyncio.to_thread(ledger.snapshot)
    except Exception as exc:  # noqa: BLE001 — alert an unknown cleanup outcome
        log.error("[%s] Fly startup queue cleanup unknown (%s)",
                  DAEMON_NAME, type(exc).__name__)
        current = None
        cleanup_unknown = True
        untouched["all queued work"] = "current ledger read incomplete"
    affected: dict[str, tuple[str, str]] = {}
    if current is not None:
        for key, entry in current.get("deliveries", {}).items():
            if (entry.get("status") == "not_delivered" and "orphaned_at" in entry
                    and _exact_text(entry.get("task_id")) and entry.get("run_id") == ""
                    and entry.get("commit") in (None, "")):
                affected[entry["task_id"]] = (
                    key, "startup receipt says not_delivered and push not started; "
                    "the remote branch state was not independently verified")
        for run_id, row in current.get("queue_waiters", {}).items():
            if not fly_runner.owner_provably_dead(current["owners"].get(row["owner"])):
                untouched[row["task_id"]] = "waiter owner live or unknown"
                continue
            task_id = row["task_id"]
            if row.get("review", False):
                untouched[task_id] = "review waiter has no separate recovery record"
                continue
            if task_id not in affected:
                affected[task_id] = (
                    run_id, "the former dispatcher owned a queued waiter; delivery evidence "
                    "is incomplete and the remote branch state is unknown")
    safe_waiters: dict[str, dict] = {}
    for task_id, (marker, reason) in affected.items():
        if current is None or not machines_known:
            untouched[task_id] = "machine or ledger state unknown"
            continue
        try:
            # A prior restart may have orphaned this receipt before a new
            # attempt reserved its waiter or entered in-flight state.
            fresh = await asyncio.to_thread(ledger.snapshot)
            fresh_machines = await fly_machine_status.collect(fly_machine_status.PROVIDERS)
            skip = _startup_task_evidence(fresh, task_id, fresh_machines)
        except Exception as exc:  # noqa: BLE001 — partial reads prove nothing
            skip = f"current evidence unknown ({type(exc).__name__})"
        if skip:
            untouched[task_id] = skip
            if "unknown" in skip:
                cleanup_unknown = True
            continue
        def fenced_write(locked: dict, claim) -> tuple[str, bool, dict]:
            # Every attempt enters through queue_enter or reserve under this lock.
            changed = _startup_task_evidence(locked, task_id, fresh_machines)
            if changed:
                return changed, False, locked
            claim(reason)
            return "", _record_dropped_fly_task(task_id, marker, reason), locked

        try:
            changed, saved, locked = await asyncio.to_thread(
                ledger.with_task_recovery_fence, task_id, fenced_write)
        except Exception as exc:  # noqa: BLE001 — no task write is assumed successful
            changed, saved, locked = f"fenced evidence unknown ({type(exc).__name__})", False, {}
        if changed:
            untouched[task_id] = changed
            if "unknown" in changed:
                cleanup_unknown = True
            continue
        if not saved:
            unconfirmed.append(task_id)
            continue
        blocked.append(task_id)
        safe_waiters.update({run_id: row for run_id, row in locked["queue_waiters"].items()
                             if row["task_id"] == task_id and not row.get("review")})
    if safe_waiters:
        try:
            removed_rows = await asyncio.to_thread(
                ledger.remove_dead_waiters, expected=safe_waiters,
                keep_tasks=frozenset(unconfirmed))
            removed = [run_id for run_id, _ in removed_rows]
            if len(removed) != len(safe_waiters):
                cleanup_unknown = True
                for run_id in safe_waiters.keys() - set(removed):
                    untouched[run_id] = "waiter changed before cleanup"
        except Exception as exc:  # noqa: BLE001 — read-back or write is uncertain
            log.error("[%s] Fly startup queue cleanup unknown (%s)",
                      DAEMON_NAME, type(exc).__name__)
            cleanup_unknown = True
            for run_id in safe_waiters:
                untouched[run_id] = "waiter cleanup outcome unknown"
    if notifier is not None and (affected or untouched or cleanup_unknown):
        message = (f"Fly dispatcher restart: tasks confirmed blocked ({len(blocked)}): "
                   f"{', '.join(sorted(blocked)) or 'none'}; "
                   f"task updates unconfirmed ({len(unconfirmed)}): "
                   f"{', '.join(sorted(unconfirmed)) or 'none'}; "
                   f"waiters removed ({len(removed)}): {', '.join(sorted(removed)) or 'none'}; "
                   f"cleanup unknown: {cleanup_unknown}; "
                   "not touched: " + ("; ".join(f"{task_id}: {why}"
                                                  for task_id, why in sorted(untouched.items()))
                                      or "none") + ".")
        try:
            sent = notifier.send(message, priority=Priority.BLOCKER, handler=DAEMON_NAME,
                                 dedupe_key=f"fly-startup-dropped:{started_at}", retryable=True)
            if not sent:
                log.error("[%s] Fly startup alert was not accepted", DAEMON_NAME)
            elif reported_unknown is not None:
                if not machines_known or any("machine" in why and "unknown" in why
                                             for why in untouched.values()):
                    reported_unknown.add("machine")
                if current is None or any(why == "ledger evidence unknown"
                                          for why in untouched.values()):
                    reported_unknown.add("ledger")
        except Exception:  # noqa: BLE001 — startup must still report locally
            log.exception("[%s] Fly startup alert could not be sent", DAEMON_NAME)
    log.info("[%s] Fly startup settlement: receipts=%d", DAEMON_NAME, counts["receipts"])
    return counts
# [COPY: blocked-for-reconciliation reason, naming the receipt status and what the operator should check or do]
_RECOVERY_RECONCILE_NOTE = (
    "Fly run {run_id} settled without proof that the branch was delivered "
    "(receipt: {status}; commit recorded: {commit}; {evidence}; branch read-back: "
    "{readback}). Check the remote branch and the delivery receipt, then reconcile "
    "the task or file it again.")

# Every task field the evidence decision in ``_recover_one`` reads: routing
# (repository, assignee, owner, action type, tags and the text tags are
# inferred from), correction placement (task type, pull request, head, the
# context carrying its branch) and issue identifiers. A recovery write is
# refused when any of them reads differently at write time than when the
# receipt was judged, so an old receipt never settles a changed task.
_RECOVERY_EVIDENCE_FIELDS = (
    "repo", "dispatch_repo", "github_repo", "repository", "assigned_to", "owner",
    "action_type", "tags", "task_type", "pr_number", "head_sha", "context",
    "issue_number", "title", "description", "body")


class _RecoveryEvidenceChanged(Exception):
    """A field the evidence decision used changed before the recovery write."""


def _recovery_evidence(snapshot: dict) -> dict:
    """The evidence-bearing fields of ``snapshot``, as read (absence is ``None``)."""
    return {field: copy.deepcopy(snapshot.get(field)) for field in _RECOVERY_EVIDENCE_FIELDS}

# The outcome identity of the last recovery notice this process delivered:
# the sorted (task id, outcome kind) pairs behind it, never its text, so two
# different tasks with equal counts each get a notice while an unchanged
# outcome set is not re-sent every pass. Recorded only after Notifier.send
# returned a truthy result; a failed or raising send leaves it as it was, so
# the next pass retries.
_last_recovery_notice: list[tuple] = [()]


def _conditional_recovery_write(task_id: str, expected_status: str,
                                writes: list[tuple[str, str]], key_suffix: str,
                                *, evidence: dict) -> CompletionOutcome:
    """Write ``writes`` only while the task still reads ``expected_status``
    and every field in ``evidence`` (``_recovery_evidence`` of the snapshot the
    decision was made on) still holds the value it had then.

    A changed evidence field raises ``_RecoveryEvidenceChanged`` before any
    write, so the caller can name the task as changed.

    ``writes`` ends with exactly one ``status`` write; every field before it
    is a companion (``result``, ``blocked_reason``). The order is the one
    ``complete_task_with_result`` keeps for ``done`` (companions read back
    BEFORE the status is written), with every write also version-conditioned:

    1. each companion is written, conditioned on the version the previous
       write returned (the first on the version read with the expected status);
    2. the task is read back: it must still read ``expected_status``, its
       version must be the one the last companion write returned, the evidence
       must be unchanged, and every companion must hold the value written;
    3. only then is the status written, conditioned on the version read in 2;
    4. the task is read back again and the status and every companion checked.

    A write reported successful is not proof that it persisted, so a failure
    at 2 writes no status: the task keeps its status and the outcome is
    unknown. A committed write that returns no version stops the sequence. A
    terminal or unreadable task is never written. The outcome is truthy only
    when 4 shows every written value; ``stage`` names the first step that did
    not hold, and a ``status_readback`` failure carries the observed values.
    """
    if is_terminal(expected_status):
        return CompletionOutcome(False, "refused", "expected status is terminal")
    if not writes or writes[-1][0] != "status" or any(
            field == "status" for field, _ in writes[:-1]):
        return CompletionOutcome(False, "refused", "status must be the single last write")
    companions, status_value = writes[:-1], writes[-1][1]
    try:
        snap, version = fetch_task_snapshot_and_version(task_id)
    except Exception:  # noqa: BLE001 — unreadable: write nothing
        return CompletionOutcome(False, "refused", "task unreadable")
    if (not isinstance(snap, dict) or not version
            or normalize_status(snap.get("status")) != expected_status):
        return CompletionOutcome(False, "refused", "task no longer reads as expected")
    if not isinstance(evidence, dict) or not evidence:
        # No recorded evidence: nothing to bind the write to.
        return CompletionOutcome(False, "refused", "no evidence recorded")
    changed = sorted(field for field, value in evidence.items() if snap.get(field) != value)
    if changed:
        log.warning("[%s] recovery write on %s refused: %s changed since the receipt "
                    "was judged", DAEMON_NAME, task_id, ", ".join(changed))
        raise _RecoveryEvidenceChanged(task_id)

    def write(field: str, value: str, expected: str) -> str | None:
        """The version the committed write returned, or None (stop)."""
        outcome = set_task_field_if_version(
            task_id, field, value, expected_version=expected, handler=DAEMON_NAME,
            key_suffix=f"{key_suffix}-{field}")
        if not outcome.ok:
            log.warning("[%s] recovery write of %s to %s refused or failed (conflict=%s)",
                        DAEMON_NAME, field, task_id, outcome.conflict)
            return None
        if not outcome.version:
            log.warning("[%s] recovery write on %s stopped: a committed write "
                        "returned no version", DAEMON_NAME, task_id)
            return None
        return outcome.version

    def unwritten(held: dict) -> list[str]:
        return [field for field, value in companions if (held.get(field) or "") != value]

    # 1. Companions, each conditioned on the version the previous one returned.
    for field, value in companions:
        version = write(field, value, version)
        if version is None:
            return CompletionOutcome(False, "companion_write", f"{field} write not accepted")
    # 2. Companions read back before any status write.
    try:
        fresh, read_version = fetch_task_snapshot_and_version(task_id)
    except Exception:  # noqa: BLE001
        fresh, read_version = None, None
    if not isinstance(fresh, dict):
        return CompletionOutcome(False, "companion_readback", "task unreadable")
    problems = unwritten(fresh)
    if normalize_status(fresh.get("status")) != expected_status:
        problems.append("status")
    if read_version != version:
        problems.append("version")
    problems += sorted(field for field, value in evidence.items()
                       if fresh.get(field) != value)
    if problems:
        log.warning("[%s] recovery on %s: no status written; %s did not read back "
                    "as expected", DAEMON_NAME, task_id, ", ".join(problems))
        return CompletionOutcome(False, "companion_readback",
                                 "did not read back: " + ", ".join(problems))
    # 3. Status, conditioned on the version the read-back returned.
    if write("status", status_value, read_version) is None:
        return CompletionOutcome(False, "status_write", "status write not accepted")
    # 4. Status and every companion read back.
    try:
        final = fetch_task_snapshot(task_id)
    except Exception:  # noqa: BLE001
        final = None
    if not isinstance(final, dict):
        return CompletionOutcome(False, "status_readback", "observed: task unreadable")
    observed = normalize_status(final.get("status"))
    missing = unwritten(final)
    if observed != status_value or missing:
        detail = f"observed: status={observed!r}" + "".join(
            f", {field}={_clip_observed(final.get(field))}" for field in missing)
        log.warning("[%s] recovery on %s: the %s status did not read back (%s)",
                    DAEMON_NAME, task_id, status_value, detail)
        return CompletionOutcome(False, "status_readback", detail)
    return CompletionOutcome(True, "done")


def _clip_observed(value: object, limit: int = 80) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + "..."


def _full_sha(value: object) -> bool:
    return (isinstance(value, str) and len(value) == 40
            and all(c in "0123456789abcdef" for c in value))


def _commit_recorded(receipt: dict) -> str:
    """``yes``, ``no`` or ``unknown``, as ``_recorded_commit_evidence`` judges it."""
    evidence = _recorded_commit_evidence(receipt)
    return ("unknown" if evidence.startswith("commit unknown")
            else "no" if evidence == "no commit recorded" else "yes")


def _recorded_commit_evidence(receipt: dict) -> str:
    """What the receipt proves about a commit. Only a present ``commit`` field
    holding the empty value the ledger writes (None or "") is a recorded "no
    commit"; an absent field or any other value is not proof of either."""
    if "commit" not in receipt:
        return "commit unknown (the receipt has no commit field)"
    commit = receipt["commit"]
    if commit in (None, ""):
        return "no commit recorded"
    if _full_sha(commit):
        return f"commit {commit} recorded"
    return "commit unknown (the receipt's commit field is malformed)"


async def _block_for_reconciliation(task_id: str, run_id: str, status: str,
                                    receipt: dict, branch_readback: str,
                                    evidence: dict) -> CompletionOutcome:
    """Block an executing task whose settled run did not prove its delivery,
    recording the evidence that was read. Conditional on ``executing`` and on
    ``evidence`` being unchanged."""
    reason = _RECOVERY_RECONCILE_NOTE.format(
        run_id=run_id, status=status, commit=_commit_recorded(receipt),
        evidence=_recorded_commit_evidence(receipt), readback=branch_readback)
    return await asyncio.to_thread(
        _conditional_recovery_write, task_id, TaskStatus.EXECUTING.value,
        [("blocked_reason", reason), ("status", TaskStatus.BLOCKED.value)],
        f"recovery-reconcile-{run_id}", evidence=evidence)


def _task_receipts(doc: dict, task_id: str) -> list[tuple[str, dict]]:
    """All delivery receipts whose key or ``task_id`` names this task.

    Either identifier is enough to be FOUND; only ``_receipt_owned`` makes
    one PROOF.
    """
    return [(key, entry) for key, entry in doc["deliveries"].items()
            if (isinstance(entry, dict) and entry.get("task_id") == task_id)
            or str(key).endswith(f"{build_delivery._TASK_KEY_MARK}{task_id}")]


def _receipt_owned(key: str, entry: dict, task_id: str, snapshot: dict) -> bool:
    """A receipt is this task's only when every identifier it records agrees.

    Its ``task_id`` must be exactly the task, and its key must be exactly the
    key the spawn derives for this task (which carries the task's repository
    and, for a correction, its pull request). A missing, malformed or
    disagreeing identifier is not proof of anything. A task that declares
    correction placement which does not validate is never matched: the
    spawn-side key derivation falls back to an issue key there, which is not
    this task's placement.
    """
    if not isinstance(entry, dict) or entry.get("task_id") != task_id:
        return False
    if _declared_placement_invalid(snapshot):
        log.warning("[%s] %s declares correction placement that does not validate; "
                    "its receipt is not proof", DAEMON_NAME, task_id)
        return False
    try:
        expected = _fly_receipt_key(snapshot, task_id)
        return bool(expected) and (build_delivery.canonical_key(str(key))
                                   == build_delivery.canonical_key(expected))
    except Exception:  # noqa: BLE001 — underivable key: not proof
        return False


def _declared_placement_invalid(snapshot: dict) -> bool:
    """True when the task declares existing-PR correction placement (its task
    type, or a present ``pr_number`` or ``head_sha``) and that placement does
    not validate, or validity cannot be judged."""
    if not (snapshot.get("task_type") == "existing_pr_correction"
            or any(snapshot.get(k) is not None for k in ("pr_number", "head_sha"))):
        return False
    try:
        return build_delivery.existing_pr_target(
            snapshot, _dispatch_repo_from_snapshot(snapshot)) is None
    except Exception:  # noqa: BLE001 — malformed or unjudgeable placement
        return True


async def _recover_one(task_id: str, doc: dict) -> str:
    """Judge one listed executing task: ``done`` (delivery proven), ``blocked``
    (settled without proof; needs reconciliation), ``skipped`` (not recovery's),
    ``changed`` (an evidence field changed before the write; left alone),
    ``failed`` (a status was written but did not read back with its result or
    reason) or ``unknown`` (no status written)."""
    try:
        return await _judge_recovery(task_id, doc)
    except _RecoveryEvidenceChanged:
        return "changed"


async def _judge_recovery(task_id: str, doc: dict) -> str:
    """``_recover_one`` without the changed-evidence translation."""
    import fly_runner

    try:
        fresh = await asyncio.to_thread(fetch_task_snapshot, task_id)
    except Exception:  # noqa: BLE001
        return "unknown"
    if (not isinstance(fresh, dict)
            or normalize_status(fresh.get("status")) != TaskStatus.EXECUTING.value):
        return "unknown"
    try:
        skill = _resolve_skill(_routing_tags(fresh),
                               assigned_to=_canonical_assignee(fresh.get("assigned_to")),
                               owner=fresh.get("owner"))
    except Exception:  # noqa: BLE001
        return "unknown"
    if skill not in set(_DOMAIN_ROUTES.values()):
        return "skipped"
    evidence = _recovery_evidence(fresh)
    receipts = _task_receipts(doc, task_id)
    # No receipt is not evidence that a run never started, and two receipts
    # cannot be told apart: both are unknown.
    if len(receipts) != 1:
        return "unknown"
    key, receipt = receipts[0]
    if not _receipt_owned(key, receipt, task_id, fresh):
        log.warning("[%s] receipt for %s has disagreeing identifiers; left as unknown",
                    DAEMON_NAME, task_id)
        return "unknown"
    run_id = receipt.get("run_id")
    if not _exact_text(run_id):
        return "unknown"
    if run_id in doc["in_flight"]:
        # A reservation still in flight is a run whose settlement the reaper
        # has not confirmed. A dead dispatcher owner proves the process ended,
        # not that its Fly machine stopped, so the task stays executing.
        try:
            entry = doc["in_flight"][run_id]
            owner = doc["owners"].get(entry.get("owner"))
            dead = fly_runner.owner_provably_dead(owner)
        except Exception:  # noqa: BLE001
            return "unknown"
        return "unknown" if dead else "skipped"
    # Only a settled status is judged; a missing, unsettled or unrecognized
    # one may belong to a run whose effects are still landing.
    status = receipt.get("status")
    if not (isinstance(status, str) and status in build_delivery._SETTLED_RECEIPT_STATUSES):
        return "unknown"
    repo = _dispatch_repo_from_snapshot(fresh)
    pr_number = receipt.get("pr_number")
    expected_url = (f"https://github.com/{repo}/pull/{pr_number}"
                    if _well_formed_repository(repo) and type(pr_number) is int
                    and pr_number > 0 else "")
    if (status in {"opened", "updated"} and expected_url
            and receipt.get("pr_url") == expected_url and receipt.get("readback") == "passed"):
        done = await asyncio.to_thread(
            _conditional_recovery_write, task_id, TaskStatus.EXECUTING.value,
            [("result", expected_url), ("blocked_reason", ""),
             ("status", TaskStatus.DONE.value)], f"recovery-delivered-{run_id}",
            evidence=evidence)
        return _recovery_kind(done, "done")
    branch_readback = "not performed (the receipt does not report a pushed branch)"
    branch, commit = receipt.get("branch"), receipt.get("commit")
    if status == "pr_failed":
        if not (_exact_text(branch) and _full_sha(commit)):
            branch_readback = "not performed (branch or commit absent or malformed)"
        else:
            from lib import github_app_token
            from lib.daemon_runtime.artifact_resolver import read_back_delivered_branch
            verified = await asyncio.to_thread(
                read_back_delivered_branch, repo=repo, branch=branch, commit=commit,
                token_provider=lambda target: github_app_token.identity_token("pr_opener", target))
            if verified is True:
                done = await asyncio.to_thread(
                    _conditional_recovery_write, task_id, TaskStatus.EXECUTING.value,
                    [("result", f"https://github.com/{repo}/commit/{commit}"),
                     ("blocked_reason", ""), ("status", TaskStatus.DONE.value)],
                    f"recovery-branch-{run_id}", evidence=evidence)
                return _recovery_kind(done, "done")
            branch_readback = f"not proven (refs/heads/{branch} at {commit} was not read back)"
    return _recovery_kind(await _block_for_reconciliation(
        task_id, run_id, status, receipt, branch_readback, evidence), "blocked")


def _recovery_kind(outcome: CompletionOutcome, success: str) -> str:
    """``success`` when the write read back; ``failed`` when the status was
    written but did not read back with its companions; otherwise ``unknown``
    (no status was written, or a write was refused)."""
    if outcome:
        return success
    return "failed" if outcome.stage == "status_readback" else "unknown"


def _recovery_notice(notifier: Notifier, outcome: tuple, message: str) -> None:
    """Send ``message`` once per changed ``outcome`` (sorted task/kind pairs).

    The outcome is recorded as sent only when ``Notifier.send`` returned a
    truthy result. A False return or an exception leaves the record unchanged
    so the next pass retries; neither stops the recovery pass.
    """
    if outcome == _last_recovery_notice[0]:
        return
    try:
        delivered = notifier.send(message, priority=Priority.WARN, handler=DAEMON_NAME)
    except Exception as exc:  # noqa: BLE001 — a notice must never stop the pass
        log.error("[%s] executing-task recovery notice failed (%s)", DAEMON_NAME,
                  type(exc).__name__)
        return
    if delivered:
        _last_recovery_notice[0] = outcome


async def recover_stranded_tasks(notifier: Notifier) -> dict:
    """Read all executing tasks and the Fly ledger; recover only proven runs.

    Never launches a child or writes to Fly. An unreadable inventory or ledger,
    or a ledger section present with the wrong type, is unknown, not an empty
    set of runs: nothing is written and one notice says so. A section the
    ledger's own snapshot omits is empty: ``FlyLedger.document`` writes
    ``deliveries`` only when it holds a receipt.
    """
    counts = {"scanned": 0, "done": 0, "blocked": 0, "changed": 0, "failed": 0,
              "unknown": 0}
    try:
        rows = await asyncio.to_thread(
            query_all_entities, "task",
            snapshot_filters={"status": {"op": "eq", "value": TaskStatus.EXECUTING.value}},
            strict=True)
        doc = await asyncio.to_thread(build_delivery._delivery_ledger().snapshot)
        if not isinstance(rows, list) or not isinstance(doc, dict):
            raise ValueError("incomplete inventory or ledger")
        doc = dict(doc)
        for section in ("deliveries", "in_flight", "owners"):
            doc.setdefault(section, {})
            if not isinstance(doc[section], dict):
                raise ValueError(f"ledger section {section} is not a map")
    except Exception as exc:  # noqa: BLE001
        log.error("[%s] executing-task recovery: inventory unknown (%s)",
                  DAEMON_NAME, type(exc).__name__)
        counts["unknown"] += 1
        _recovery_notice(notifier, (("(inventory)", "unknown"),),
                         "Executing-task recovery could not read the full task "
                         "inventory and Fly ledger; nothing was changed and outcomes "
                         "remain unknown.")
        return counts
    unknown_ids: list[str] = []
    blocked_ids: list[str] = []
    changed_ids: list[str] = []
    failed_ids: list[str] = []
    outcomes: list[tuple[str, str]] = []
    for row in rows:
        counts["scanned"] += 1
        task_id = row.get("entity_id") if isinstance(row, dict) else None
        if not _exact_text(task_id):
            counts["unknown"] += 1
            unknown_ids.append("(unreadable row)")
            outcomes.append(("(unreadable row)", "unknown"))
            continue
        if task_id in _tasks_in_dispatch or task_id in _detached_runs_in_progress:
            continue
        try:
            outcome = await _recover_one(task_id, doc)
        except Exception:  # noqa: BLE001 — one task must never stop the pass
            log.exception("[%s] recovery of %s crashed", DAEMON_NAME, task_id)
            outcome = "unknown"
        if outcome in counts:
            counts[outcome] += 1
        if outcome in ("done", "blocked", "changed", "failed", "unknown"):
            outcomes.append((task_id, outcome))
        if outcome == "unknown":
            unknown_ids.append(task_id)
        elif outcome == "blocked":
            blocked_ids.append(task_id)
        elif outcome == "changed":
            changed_ids.append(task_id)
        elif outcome == "failed":
            failed_ids.append(task_id)
    if counts["done"] or blocked_ids or changed_ids or failed_ids or unknown_ids:
        _recovery_notice(
            notifier, tuple(sorted(outcomes)),
            f"Executing-task recovery: {counts['done']} confirmed delivered; "
            f"{len(blocked_ids)} blocked for reconciliation (each task's reason "
            f"says what to check){_named(blocked_ids)}; "
            f"{len(changed_ids)} left unchanged because the task changed after its "
            f"receipt was read{_named(changed_ids)}; "
            f"{len(failed_ids)} failed because the status written did not read back "
            f"with its result or reason{_named(failed_ids)}; "
            f"{counts['unknown']} left unchanged because their run's outcome is not "
            f"proven{_named(unknown_ids)}. No run was started by this pass.")
    else:
        # Nothing to report is itself an outcome: a later recurrence of an
        # earlier outcome set is a change and is notified again.
        _last_recovery_notice[0] = ()
    return counts


def _named(ids: list[str]) -> str:
    """``": a, b"`` for up to ten ids, ``" and N more"`` past that, else ``""``."""
    if not ids:
        return ""
    more = len(ids) - 10
    return ": " + ", ".join(ids[:10]) + (f" and {more} more" if more > 0 else "")


_REPO_ROUTING_FIELDS = ("repo", "dispatch_repo", "github_repo", "repository")
# Routing fields a task may omit, but that the routing reads when present.
_OPTIONAL_ROUTING_FIELDS = ("owner", "action_type")


def _exact_text(value: object) -> bool:
    """A non-empty string equal to its own ``.strip()``: the only shape a
    field may have to count toward a silent-case proof (nothing is stripped)."""
    return isinstance(value, str) and bool(value) and value == value.strip()


_REPO_PART = re.compile(r"[A-Za-z0-9._-]+")


def _well_formed_repository(value: object) -> bool:
    """Exactly ``owner/name``: one ``/``, each side non-empty and made only of
    ``[A-Za-z0-9._-]``, and neither side ``.`` or ``..``. Nothing is stripped,
    so a padded value is not well formed."""
    if not isinstance(value, str) or value.count("/") != 1:
        return False
    return all(_REPO_PART.fullmatch(part) and part not in (".", "..")
               for part in value.split("/"))


def _fly_routed_delivery(snapshot: object) -> tuple[bool | None, str]:
    """``(routed, why)``: whether this task's row names a Fly delivery, judged
    only on code-defined facts.

    ``routed`` is False only on proof: the row is an object, its ``assigned_to``
    and repository routing fields are present and well formed (a repository is
    exactly ``owner/name``), and the action class ``dispatch_task`` computes
    from the row is not in ``fly_runner.DELIVERY_ONLY_CLASSES``. The current
    opt-in (``APIS_FLY_RUNNER_CLASSES``) is never read: a task sent to Fly
    under an earlier configuration must not look non-Fly after a restart
    without it. A missing, empty or malformed routing field, or a check that
    raises, gives None with ``why`` naming the cause (an exception by type
    only, never its message, which can carry values). True: a delivery-class
    task. Never raises."""
    if not isinstance(snapshot, dict):
        return None, "its task record could not be read"
    assignee = snapshot.get("assigned_to")
    if not _exact_text(assignee):
        return None, "its assigned_to field is missing, empty or malformed"
    present = [key for key in _REPO_ROUTING_FIELDS if key in snapshot]
    if not present:
        return None, "it has no repository field, so its routing cannot be confirmed"
    for key in present:
        if not _well_formed_repository(snapshot.get(key)):
            return None, f"its {key} field is not exactly owner/name"
    # Read by the routing below when present: each must then be exact too.
    for key in _OPTIONAL_ROUTING_FIELDS:
        if key in snapshot and not _exact_text(snapshot.get(key)):
            return None, f"its {key} field is empty or malformed"
    # DECISION: an unreadable stored tag makes Fly classification unknown.
    if _noowner_tags(snapshot) is None:
        return None, "its stored tags are unreadable; ownership unknown"
    try:
        import fly_runner

        tags = _routing_tags(snapshot)  # DECISION: strict stored tags.
        assigned = _canonical_assignee(assignee)
        # dispatch_task ignores ``owner`` for some lifecycles (a correction, a
        # released build), so the class is judged both ways and the task is a
        # delivery if either is. A person or session owner gives no agent
        # prior, so the operator-login setting cannot change the class.
        for owner in {snapshot.get("owner"), None}:
            skill = _resolve_skill(tags, assigned_to=assigned, owner=owner)
            if skill in (_HUMAN_OWNED, _SESSION_OWNED):
                skill = None
            action_class = _dispatch_action_class(skill, snapshot)
            if action_class in fly_runner.DELIVERY_ONLY_CLASSES:
                return True, ""
        return False, ""
    except Exception as exc:  # noqa: BLE001 — unknown, and reported as unknown
        return None, ("whether it routes to Fly could not be determined (the routing "
                      f"check raised {type(exc).__name__})")


def _unlaunched_silence(entity_id: str, snapshot: object) -> tuple[str, str]:
    """``(silent_count, why)`` for one EXECUTING task: the counter to bump when
    the sweep may stay silent, else ``""`` and the reason for the notice.

    Silent ONLY on one of these proofs; every other case is reported:
      (a) the readable row's routing fields are well formed and give an
          action class that is not a Fly delivery class
          (``_fly_routed_delivery`` False);
      (b) a Fly run for exactly this task id is live in this process.
    A Fly ledger receipt, settled or not, is never taken as proof that this
    task's run happened: tying a receipt to exactly one task needs ownership
    checks across several key formats, so a task with a receipt is reported.
    """
    # (b) a dispatch of this task, by its exact id, is running in this process.
    if _exact_text(entity_id) and (entity_id in _tasks_in_dispatch
                                   or entity_id in _detached_runs_in_progress):
        return "recorded", ""
    routed, why = _fly_routed_delivery(snapshot)
    # (a) positively routed away from Fly.
    if routed is False:
        return "not_fly", ""
    if routed is None:
        return "", why
    return "", "no Fly run of it is live in this process"


def _unrecovered_notice(notifier: Notifier, entity_id: str, title: str, why: str) -> None:
    """Name one task the restart sweep left executing and did not relaunch.

    The sweep does not read the Fly ledger, so no notice claims a run never
    launched or never finished; each asks the operator to look for an earlier
    run and its pull request before refiling."""
    notifier.send(
        f"Executing task may be stranded after an Apis restart: {title[:70]}\n"
        f"  task={entity_id} is executing, and whether its Fly run launched or finished "
        f"is not confirmed. It was not relaunched because {why}. Nothing was dispatched; "
        "check for an earlier Fly run of this task and its pull request before refiling. "
        "If none ran, file a new task with a different title for the same work and "
        "release its checkpoint.",
        priority=Priority.WARN, handler=DAEMON_NAME,
    )


async def recover_unlaunched_fly_tasks(notifier: Notifier) -> dict:
    """Report Fly delivery tasks a restart left EXECUTING before launch.

    Every EXECUTING task is named to the operator once unless one of the
    proofs in ``_unlaunched_silence`` holds; nothing is written and nothing is
    dispatched. ``complete`` is False when the executing-task inventory could
    not be fully read, in which case one notice says so and no task is judged.
    Never raises."""
    counts = {"complete": False, "examined": 0, "not_fly": 0, "recorded": 0,
              "unrecovered": 0}
    try:
        # Runs whatever the current Fly opt-in: a task sent to Fly under an
        # earlier configuration is stranded all the same.
        # strict: a dropped row, a malformed page, a short count or an id that
        # is not exactly itself could be the stranded task, so the inventory
        # is unknown rather than smaller.
        rows = await asyncio.to_thread(
            query_all_entities, "task",
            snapshot_filters={"status": {"op": "eq", "value": TaskStatus.EXECUTING.value}},
            strict=True)
    except Exception as exc:  # noqa: BLE001 — never raise out of the sweep
        rows, reason = None, f"{type(exc).__name__}: {exc}"
    else:
        reason = "the task query failed or returned rows it could not read"
    if not isinstance(rows, list):
        log.error(f"[{DAEMON_NAME}] unlaunched Fly task recovery: {reason}")
        notifier.send(
            "Apis could not fully read the executing-task inventory after a restart, so "
            f"a Fly delivery cut off before launch may be stranded ({reason}). To find "
            "them, query Neotoma for entities of type task with status executing assigned "
            f"to the builder ({', '.join(sorted(build_delivery.BUILDER_SKILLS))}), and "
            "check each for a Fly run.",
            priority=Priority.WARN, handler=DAEMON_NAME)
        return counts
    for row in rows:
        entity_id = row.get("entity_id") if isinstance(row, dict) else None
        # The id is used exactly as listed, never normalized, so two listed
        # ids can never be judged as one task.
        if not isinstance(entity_id, str) or not entity_id or entity_id != entity_id.strip():
            # An unreadable row could be a stranded task: name it, never skip it.
            counts["examined"] += 1
            counts["unrecovered"] += 1
            _unrecovered_notice(notifier, "(unknown)", "(unreadable task row)",
                                "its task record could not be read")
            continue
        try:
            await _recover_unlaunched_fly_task(entity_id, _record_snapshot(row) or row,
                                               notifier, counts)
        except Exception:  # noqa: BLE001 — one task must never stop the sweep
            log.exception(f"[{DAEMON_NAME}] examining task {entity_id} crashed")
            counts["unrecovered"] += 1
            _unrecovered_notice(notifier, entity_id, "(untitled)",
                                "examining it after the restart failed")
    counts["complete"] = True
    if counts["examined"]:
        log.info(f"[{DAEMON_NAME}] unlaunched Fly task recovery: {counts}")
    return counts


async def _recover_unlaunched_fly_task(entity_id: str, listed: dict, notifier: Notifier,
                                       counts: dict) -> None:
    """Judge one listed EXECUTING task and report it unless a proof clears it
    (``_unlaunched_silence``). Reads only."""
    counts["examined"] += 1
    silent, why = _unlaunched_silence(entity_id, listed)
    if silent:
        counts[silent] += 1
        return
    title = str(listed.get("title") or "(untitled)") if isinstance(listed, dict) else "(untitled)"
    # Not cleared by the listing's view: re-read, so a task that moved on since
    # the listing (or started dispatching) is not reported.
    fresh = await asyncio.to_thread(fetch_task_snapshot, entity_id)
    if not isinstance(fresh, dict):
        counts["unrecovered"] += 1
        _unrecovered_notice(notifier, entity_id, title, "it could not be re-read")
        return
    title = str(fresh.get("title") or title)
    status = fresh.get("status")
    # The re-read row names a recognized status other than executing: it is no
    # longer this sweep's task. A missing or unrecognized status proves nothing.
    if (isinstance(status, str)
            and normalize_status(status) in {s.value for s in TaskStatus}
            and normalize_status(status) != TaskStatus.EXECUTING.value):
        counts["recorded"] += 1
        return
    silent, why = _unlaunched_silence(entity_id, fresh)
    if silent:
        counts[silent] += 1
        return
    counts["unrecovered"] += 1
    _unrecovered_notice(notifier, entity_id, title, why)


@dataclasses.dataclass(frozen=True)
class _ApprovedCorrectionLifecycle:
    """Invocation-local input from the authenticated checkpoint consumer.

    JSON retains exact presence/types without aliasing the admitted task. This
    is never loaded from task fields and is not a persisted approval or permit.
    """

    task_id: str
    snapshot_json: str
    version: str
    release_key: str
    principal: str
    provenance_json: str


def _correction_lifecycle_shape(snapshot):
    import json

    return json.dumps(snapshot, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _correction_provenance_shape(record):
    """Retain raw tenant presence and JSON types before any snapshot projection."""
    layers = []
    current = record
    while isinstance(current, dict):
        layers.append({"user_id": current["user_id"]} if "user_id" in current else {})
        current = current.get("snapshot")
    return _correction_lifecycle_shape(layers)


def _read_correction_lifecycle_record(binding):
    """Verify the current raw record, then project that SAME record for this run."""
    record = fetch_task_record(binding.task_id)
    if (not isinstance(record, dict)
            or _correction_provenance_shape(record) != binding.provenance_json
            or read_verified_entity_owner(binding.task_id, record,
                                          expected_user_id=binding.principal) != binding.principal):
        return None, None
    version = record.get("entity_version")
    if not isinstance(version, str) or not version:
        return None, None
    return _snapshot_with_tenant(record), version


def _advance_correction_lifecycle(binding, status, *, clear_reason=False):
    """Condition each controller write on the exact admitted/previous state.

    A conflict, ambiguous reply or missing next token ends the sequence. A fresh
    token is never fetched to resume after failure, and no new hold is erased.
    """
    import json

    try:
        expected = json.loads(binding.snapshot_json)
        fresh, version = _read_correction_lifecycle_record(binding)
        if (not isinstance(fresh, dict) or version != binding.version
                or _correction_lifecycle_shape(fresh) != binding.snapshot_json):
            return None
        changes = [("status", status.value)]
        if clear_reason:
            changes.append(("blocked_reason", ""))
        for field, value in changes:
            committed = set_task_field_if_version(
                binding.task_id, field, value, expected_version=version,
                handler=DAEMON_NAME,
                key_suffix=f"{status.value}-approved-{binding.release_key}",
            )
            if not committed or not committed.version:
                return None
            expected[field] = value
            expected_shape = _correction_lifecycle_shape(expected)
            fresh, version = _read_correction_lifecycle_record(binding)
            if (not isinstance(fresh, dict) or version != committed.version
                    or _correction_lifecycle_shape(fresh) != expected_shape):
                return None
        return dataclasses.replace(binding, snapshot_json=expected_shape, version=version)
    except Exception:
        return None


# Statuses that mean "filed, nothing has happened to it yet". An allow-list: a
# status the lifecycle does not know, or any started one (routed, executing,
# failed, blocked, ...), keeps its normal dispatch path. `open` is what some
# producers write for a new task.
_NOT_STARTED_STATUSES = frozenset({"", TaskStatus.PENDING.value, "open"})


def _never_started(status) -> bool:
    """True only for a task that has not entered the lifecycle yet."""
    return normalize_status(status) in _NOT_STARTED_STATUSES


def _no_existing_block_reason(snapshot: dict) -> bool:
    """Only absence or an empty string permits a first no-owner reason."""
    value = snapshot.get("blocked_reason")
    return value is None or value == ""


# The text fields the no-owner path decides on. Each is read the same way on
# the decision snapshot, the pre-write re-read and the read-back.
_NOOWNER_TEXT_FIELDS = ("blocked_reason", "owner", "assigned_to")


def _text_field_state(value) -> str:
    """'absent', 'present' or 'unreadable' for a text field of a task record.

    Only None or an empty string is absent and only a string with visible text
    is present. Anything else (0, False, a list, an object, whitespace alone) is
    unreadable: it is neither a reason or owner nor their absence.
    """
    if value is None or value == "":
        return "absent"
    if isinstance(value, str) and value.strip():
        return "present"
    return "unreadable"


def _unreadable_noowner_fields(snapshot: dict) -> list[str]:
    """The no-owner text fields whose value is neither present nor absent."""
    return [f for f in _NOOWNER_TEXT_FIELDS
            if _text_field_state(snapshot.get(f)) == "unreadable"]


def _stored_tags(snapshot: dict) -> list:
    """Permissive tags for display/noise only; never use for a decision."""
    tags = snapshot.get("tags", []) or []
    if isinstance(tags, str):
        import json as _json

        try:
            tags = _json.loads(tags)
        except (ValueError, TypeError):
            return []
    return tags if isinstance(tags, list) else []


def _noowner_tags(snapshot: dict) -> list[str] | None:
    """Strict stored tags for every decision; None means unreadable."""
    tags = snapshot.get("tags")
    if tags is None or tags == "":
        return []
    if isinstance(tags, str):
        import json as _json

        try:
            tags = _json.loads(tags)
        except (ValueError, TypeError):
            return None
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        return None
    return tags


def _routing_tags(snapshot: dict) -> list:
    """The tags that route a task: stored, plus inferred when those cannot route.

    `dispatch_task` routes on this and the readings after a hold judge on it, so
    they name the same skill.

    Inference used to run only when the stored tags were EMPTY, which made tags
    that are present but unmapped strictly worse than no tags at all: they
    suppressed inference entirely and the task went straight to BLOCKED. That
    is not hypothetical — a well-formed task carrying
    ['apis','swarm','gates','observability','ateles-682'] (action_type=fix,
    confidence=0.9) blocked on exactly this, because none of those five is a
    DOMAIN_ROUTES key. Tags a human or agent wrote for their own bookkeeping
    are not a routing decision; asking the text is what we already do when the
    field is blank, and an unroutable tag set is the same state of knowledge.

    Inference AUGMENTS rather than replaces: the stored tags are kept ahead of
    the inferred ones so an explicit routable tag always keeps precedence, and
    so the escalation reason still reports what the task actually carried.
    """
    # DECISION: malformed stored tags cannot be replaced by inferred tags.
    tags = _noowner_tags(snapshot)
    if tags is None:
        raise ValueError("stored tags are unreadable")
    if any(tag in _DOMAIN_ROUTES for tag in tags):
        return tags
    title = snapshot.get("title", "(untitled)")
    body = snapshot.get("body", "") or snapshot.get("description", "")
    inferred = _infer_tags_from_text(title, body)
    return tags + [tag for tag in inferred if tag not in tags]


def _guessed_owner_is_low_stakes(skill: str, snapshot: dict) -> bool:
    """True only when leaving a guessed-owner task as filed is safe.

    An allow-list on the gate's own verdict, not a list of actions to refuse:
    the policy resolved here is the one the execution gate resolves for this
    skill, and the action is the gate's resolved action, so the two cannot
    disagree about what is reserved. Two things qualify:

      1. The gate classifies the action LOW blast.
      2. The guessed owner is the builder, the task declares no action and its
         text escalates nothing, so the action is only the builder's own prior
         (`open_or_merge_pr`) and nothing about this task. That label comes from
         the guess alone, so holding on it asks the operator to approve work
         nobody owns. A declared `open_or_merge_pr`, a text-escalated action and
         every other specialist's prior (payment, send, publish) do not qualify.

    Anything else (HIGH, NEVER, unrecognised), an empty action, a policy that
    cannot be read, or any exception returns False and keeps today's hold.
    """
    try:
        policy = resolve_policy_for_agent(skill)
        resolved = _resolve_gate_action_type(skill, snapshot, policy)
        action = (resolved.value or "").strip().lower()
        if not action:
            return False
        if policy.blast_radius_for(action) == BlastRadius.LOW:
            return True
        key = (skill or "").strip().lower()
        if not (
            key in build_delivery.BUILDER_SKILLS
            and resolved.source == SOURCE_AGENT_PRIOR
            and action == (_AGENT_ACTION_TYPE.get(key) or "").strip().lower()
        ):
            return False
        # The resolver only escalates text that is STRICTER than the prior, and
        # the builder's prior is already high blast, so it never reports text
        # naming a payment, send or publish. Ask the text directly: any outward
        # action named there means this is not just the builder's default.
        return (
            infer_action_type_from_text(
                *instruction_fields_for_gate(
                    snapshot, confined_analysis=quoted_records_analysis(snapshot)),
                verdict=lambda at: policy.blast_radius_for(at).value,
            )
            is None
        )
    except Exception:  # noqa: BLE001 — undeterminable means keep today's hold
        return False


_OWNERSHIP_SETTLE_S = 3.0
# Tests switch the re-check off so orphan-path tests judge the snapshot they pass.
_OWNERSHIP_RECHECK_ENABLED = True
# Entity id -> "pending" (a re-check is in flight) or "done" (re-read once
# already). One re-check per entity: duplicate deliveries neither wait again
# nor re-read, and a "done" entity that is still ownerless is blocked at once.
_ownership_rechecks: dict[str, str] = {}
_ownership_race_counts = {"found": 0, "still_empty": 0, "unreadable": 0}


def _ownership_signal(snapshot: dict) -> bool:
    """Whether the snapshot carries any ownership information at all.

    Assignee is read in its canonical form, so the "unassigned" placeholder
    family counts as absence, exactly as the router reads it."""
    # DECISION: a malformed stored tag is never evidence of ownership; the
    # settled snapshot is validated by dispatch before it can route.
    return bool(
        _canonical_assignee(snapshot.get("assigned_to"))
        or snapshot.get("owner")
        or _noowner_tags(snapshot)
    )


async def _ownership_sleep() -> None:
    await asyncio.sleep(_OWNERSHIP_SETTLE_S)


async def _recheck_ownership(
    entity_id: str, snapshot: dict, trigger: str, notifier: Notifier,
    gate_override: bool, release_key: str,
) -> None:
    """Re-read a task that arrived with no ownership signal, off the stream.

    A task stored with an assignee, owner and tags can be dispatched before those
    fields are visible in its snapshot, and the empty snapshot reads as "no
    route/owner" (a session-owned task was written BLOCKED within seconds). This
    waits, reads once, and dispatches on what it finds. It runs as a tracked
    background task because the SSE client awaits each handler inline: a sleep
    in the handler would stall every other event.
    """
    try:
        await _ownership_sleep()
        fresh = await asyncio.to_thread(fetch_task_snapshot, entity_id)
    finally:
        _ownership_rechecks[entity_id] = "done"
    if not isinstance(fresh, dict):
        _ownership_race_counts["unreadable"] += 1
        log.warning(
            f"[{DAEMON_NAME}] task {entity_id!r}: no ownership in the snapshot and "
            "the re-read failed — not blocking; recorded as unread and paged once "
            "if it never becomes readable (no automatic retry)"
        )
        if _unroutable.note_unreadable(entity_id):
            report = _unroutable.drain_unreadable()
            if report:
                notifier.send(report, priority=Priority.WARN, handler=DAEMON_NAME)
        return
    if _ownership_signal(fresh):
        _ownership_race_counts["found"] += 1
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r}: ownership appeared on re-read "
            f"— dispatching on the settled snapshot (races seen: {_ownership_race_counts})"
        )
    else:
        _ownership_race_counts["still_empty"] += 1
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r}: re-read after "
            f"{_OWNERSHIP_SETTLE_S}s still shows no owner — treating as ownerless "
            f"(races seen: {_ownership_race_counts})"
        )
    await dispatch_task(
        entity_id, fresh, trigger, notifier, gate_override=gate_override,
        snapshot_hydrated=True, release_key=release_key,
    )


_OWNERSHIP_FIELDS = ("assigned_to", "owner", "tags")


def _tags_readable(snapshot: dict) -> bool:
    """Whether the strict stored-tag decision reader can read every tag."""
    # DECISION: use the same reader as routing, re-read and read-back.
    return _noowner_tags(snapshot) is not None


def _unreadable_field_phrase(fields: list[str]) -> str:
    """Describe one or more unreadable no-owner fields with correct agreement."""
    verb = "are" if len(fields) > 1 or fields == ["tags"] else "is"
    return f"{', '.join(fields)} {verb} unreadable"


def _unreadable_noowner_decision_fields(snapshot: dict) -> list[str]:
    """Validate fields before lifecycle normalization or routing reads them."""
    unreadable = []
    status = snapshot.get("status")
    if status is not None and not isinstance(status, str):
        unreadable.append("status")
    unreadable.extend(_unreadable_noowner_fields(snapshot))
    if not _tags_readable(snapshot):
        unreadable.append("tags")
    return unreadable


# The status values a routing decision may rest on, derived (never copied) from
# the lifecycle vocabulary: every `TaskStatus` value, matched after
# `normalize_status`, which strips, lowercases and folds the terminal synonyms
# the lifecycle module already maps ("completed" -> done, "cancelled" ->
# declined, ...). Legacy policy: the only other accepted spelling is the
# not-started legacy value `_NOT_STARTED_STATUSES` already maps ("open"), which
# is read through that mapping exactly as before. An absent status (None) is a
# newly filed task. Anything else -- an empty or whitespace-only string, or a
# value nobody maps -- is UNKNOWN: the transition helper treats an unknown
# origin as permissive, so it must never reach a routing write or the gate.
_RECOGNISED_DECISION_STATUSES = frozenset(
    {s.value for s in TaskStatus} | (_NOT_STARTED_STATUSES - {""})
)


def _status_recognised(status) -> bool:
    """Whether a stored status names a lifecycle state the decision knows."""
    if status is None:
        return True
    return isinstance(status, str) and normalize_status(status) in _RECOGNISED_DECISION_STATUSES


# Free-text and open-vocabulary fields the routing decision reads. Each must be
# absent (None or "") or a string with visible text; its value is then judged
# downstream (an unknown assignee or task_type has no route; an unknown
# action_type is unrecognised by the gate, which fails closed).
_DECISION_OPEN_TEXT_FIELDS = (
    "task_type", "disposition", "action_type", "plan_id",
    *_REPO_ROUTING_FIELDS,
)
# Free text the gate's action inference reads: absent or any string.
_DECISION_FREE_TEXT_FIELDS = ("title", "body", "description")
# Counters the decision reads: absent or a non-negative integer (never a bool).
_DECISION_COUNT_FIELDS = (
    "relationship_count", "attempt", "attempt_count", "successful_recurrences",
)
# Confidence scores: absent or a finite real number. The gate clamps a value
# outside 0..1 to the range, as before; that clamp is the recognised mapping.
_DECISION_SCORE_FIELDS = ("confidence", "confidence_score")


def _finite_number(value) -> bool:
    """Whether a stored score converts to a finite float without raising.

    `math.isfinite` raises OverflowError on an int too large for a float
    (10**1000), so the value is converted first and every conversion failure
    is a refusal, never an exception.
    """
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError, TypeError):
        return False


def _decision_field_problem(snapshot: dict) -> str | None:
    """Why the routing decision cannot rest on this snapshot, or None.

    The ONE place every task field the routing decision reads is checked for
    presence, type and a recognised (or, for an open vocabulary, well-formed)
    value. Called before any owner resolution, routing write or execution
    gate; a problem makes the decision UNKNOWN and takes the ownership-unknown
    alert path. Values are never echoed, only field names.

    No stored value may make this raise: an exception inside any validator is
    itself an unreadable snapshot (refusal and one alert), and only its type
    is logged, never the value.
    """
    try:
        return _decision_field_problem_checked(snapshot)
    except Exception as exc:  # noqa: BLE001 - any failure is "unreadable"
        log.warning("[%s] decision-field validation raised %s; treating the "
                    "task's fields as unreadable", DAEMON_NAME, type(exc).__name__)
        return "the task's decision fields are unreadable"


def _decision_field_problem_checked(snapshot: dict) -> str | None:
    """`_decision_field_problem` without the exception guard."""
    unreadable = _unreadable_noowner_decision_fields(snapshot)
    for field in _DECISION_OPEN_TEXT_FIELDS:
        if field in snapshot and _text_field_state(snapshot.get(field)) == "unreadable":
            unreadable.append(field)
    for field in _DECISION_FREE_TEXT_FIELDS:
        value = snapshot.get(field)
        if value is not None and not isinstance(value, str):
            unreadable.append(field)
    for field in _DECISION_COUNT_FIELDS:
        value = snapshot.get(field)
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            unreadable.append(field)
    for field in _DECISION_SCORE_FIELDS:
        value = snapshot.get(field)
        if value is not None and not _finite_number(value):
            unreadable.append(field)
    if unreadable:
        return f"the task's {_unreadable_field_phrase(unreadable)}"
    if not _status_recognised(snapshot.get("status")):
        return "the task's status is unrecognised"
    return None


def _has_value(snapshot: dict, field: str) -> bool:
    if field == "tags":
        tags = _noowner_tags(snapshot)
        return "tags" in snapshot and (tags is None or bool(tags))
    return snapshot.get(field) not in (None, "", [])


def _ownership_reread_problem(fresh: dict, expected: dict) -> str | None:
    """Why the re-read cannot confirm the ownership the decision rested on.

    A field carrying a value in the decision snapshot is needed: a fresh read
    without that key cannot show it unchanged, so it refuses rather than
    reading absence as "same". A field absent or empty in both reads is the
    recorded no-owner state itself and is compared as such. Unreadable tags
    cannot confirm either state.
    """
    missing = [f for f in _OWNERSHIP_FIELDS if _has_value(expected, f) and f not in fresh]
    if missing:
        return f"re-read is missing {', '.join(missing)}"
    # DECISION: a re-read cannot confirm ownership with unreadable tags.
    fresh_tags = _noowner_tags(fresh)
    expected_tags = _noowner_tags(expected)
    if fresh_tags is None or expected_tags is None:
        return "tags are unreadable"
    if any(fresh.get(f) != expected.get(f) for f in ("assigned_to", "owner")) or (
        fresh_tags != expected_tags
    ):
        return "ownership changed"
    return None


async def _task_status_still(
    entity_id: str, expected_status, step: str, *, require_new_unblocked: bool = False,
    expected_ownership: dict | None = None, snapshot: dict | None = None,
) -> bool:
    """Re-read the task and say whether a gate write may still land.

    A create/dispatch decision is drawn from a snapshot read before it writes;
    a closure or other status write can land in between (13 Nov 2026: a bulk
    correction of old tasks had closures reverted and statuses flipped to
    blocked / awaiting_approval from a stale snapshot). True only when the
    re-read succeeds, the task is not terminal, and its status is still the one
    the decision was based on. An unreadable task is False (fail closed): no
    overwrite on an unread state. With ``require_new_unblocked``, a status past
    pending or a blocked reason already present is False. With
    ``expected_ownership``, a changed, missing or unreadable ownership field is
    False too (see `_ownership_reread_problem`), as is a status that is not a
    string. Skips are logged, never silent. A ``snapshot`` the caller already
    re-read (for its version token) is judged instead of reading again.
    """
    fresh = (snapshot if snapshot is not None
             else await asyncio.to_thread(fetch_task_snapshot, entity_id))
    if not isinstance(fresh, dict):
        log.warning(
            f"[{DAEMON_NAME}] task {entity_id!r}: could not re-read before {step} "
            "— not writing on a state that could not be confirmed"
        )
        return False
    now = fresh.get("status")
    if (require_new_unblocked or expected_ownership is not None) and (
        now is not None and not isinstance(now, str)
    ):
        log.warning(
            f"[{DAEMON_NAME}] task {entity_id!r}: unreadable status {now!r} on "
            f"re-read before {step} — not writing on a state that could not be confirmed"
        )
        return False
    if require_new_unblocked and (
        not _never_started(now) or not _no_existing_block_reason(fresh)
    ):
        log.info(
            "[%s] task %s is no longer new and unblocked before %s — leaving as filed",
            DAEMON_NAME, entity_id, step,
        )
        return False
    problem = (
        _ownership_reread_problem(fresh, expected_ownership)
        if expected_ownership is not None else None
    )
    if problem:
        log.info(
            "[%s] task %s: %s before %s — leaving as filed",
            DAEMON_NAME, entity_id, problem, step,
        )
        return False
    if is_terminal(now):
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r} became terminal "
            f"(status={normalize_status(now)!r}) before {step} — not overwriting"
        )
        return False
    expected = getattr(expected_status, "value", expected_status)
    if normalize_status(now) != normalize_status(expected):
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r} changed under the decision "
            f"(status {normalize_status(expected)!r} -> {normalize_status(now)!r}) "
            f"before {step} — not overwriting"
        )
        return False
    return True


def _describe_noowner_readback(fresh, intended_reason: str) -> str:
    """What the read-back after an unconfirmed no-owner write shows, as alert detail.

    Says only what the read shows. A read that failed, returned no dict, or
    returned a status that is present but not a string, a blocked_reason, owner
    or assigned_to that is unreadable (see `_text_field_state`), or a malformed
    tag value, shows nothing reliable: no status or reason is named then.
    """
    # The raw values' types are checked before an absent value is read as
    # empty: a falsy non-string (0, False, [], {}) is malformed, not absent.
    raw_status = fresh.get("status") if isinstance(fresh, dict) else None
    raw_reason = fresh.get("blocked_reason") if isinstance(fresh, dict) else None
    if (
        not isinstance(fresh, dict)
        or not (raw_status is None or isinstance(raw_status, str))
        or _unreadable_noowner_fields(fresh)
        or _noowner_tags(fresh) is None  # DECISION: read-back must be reliable.
    ):
        return ("the task could not be read back reliably, so neither its status "
                "nor its blocked_reason is known")
    status = (raw_status or "").strip().lower()
    reason = (raw_reason or "").strip()
    if not reason:
        reason_state = "no blocked_reason recorded"
    elif reason == intended_reason:
        reason_state = "blocked_reason is the no-owner reason"
    else:
        reason_state = f"blocked_reason was set by another writer ({reason!r})"
    if status == TaskStatus.BLOCKED.value:
        status_state = "status is blocked"
    else:
        status_state = f"status is {status or '(empty)'!r}, not blocked"
    return f"read-back shows {status_state}; {reason_state}"


async def _report_unknown_noowner_outcome(
    entity_id: str, what: str, intended_reason: str, notifier,
) -> None:
    """Alert that a no-owner write did not confirm: the task's ownership is unknown.

    The write may still have committed (an ambiguous response) or another writer
    may have changed the task, so the next dispatch could skip this path and
    nothing else would report it. The task is read back for the alert's detail
    only; the unroutable ledger is never touched, because an unconfirmed outcome
    is not a verified unroutable task. Nothing in the read can stop the alert.
    """
    try:
        fresh, _version = await asyncio.to_thread(fetch_task_snapshot_and_version, entity_id)
    except Exception:  # noqa: BLE001 — an unreadable task is reported as unknown
        fresh = None
    try:
        shown = _describe_noowner_readback(fresh, intended_reason)
    except Exception:  # noqa: BLE001 — a malformed read must not lose the alert
        shown = "the read-back could not be interpreted"
    log.warning("[%s] task %s: no-owner %s — ownership unknown; %s",
                DAEMON_NAME, entity_id, what, shown)
    notifier.send(
        f"{entity_id}: ownership unknown — no-owner block not confirmed ({what}); {shown}. "
        f"Intended reason: {intended_reason}. Not listed as unroutable; reconcile the record.",
        priority=Priority.BLOCKER, handler=DAEMON_NAME,
    )


def _noowner_reread_unreadable(fresh, version, expected: dict) -> str | None:
    """Why the versioned re-read before a no-owner block shows nothing reliable.

    None when the re-read is usable. A failed read, a missing version, a status
    present but not a string, a blocked_reason, owner or assigned_to that is
    unreadable (see `_text_field_state`), or unreadable tags leave the task's
    state unknown, which is a different outcome from a task that is readably
    changed (`_task_status_still` leaves that one as filed).
    """
    if not isinstance(fresh, dict):
        return "the re-read failed"
    if not version:
        return "the re-read carried no version"
    status = fresh.get("status")
    if status is not None and not isinstance(status, str):
        return "the re-read's status is unreadable"
    unreadable = _unreadable_noowner_fields(fresh)
    if unreadable:
        return f"the re-read's {_unreadable_field_phrase(unreadable)}"
    if _noowner_tags(fresh) is None or _noowner_tags(expected) is None:
        return "the re-read's tags are unreadable"
    # The re-read is held to the same field rules as the decision snapshot.
    problem = _decision_field_problem(fresh)
    if problem:
        return problem.replace("the task's", "the re-read's", 1)
    return None


def _report_unreadable_noowner_reread(
    entity_id: str, why: str, intended_reason: str, notifier,
) -> None:
    """Alert that a no-owner block was refused on a snapshot or re-read that could not be read.

    Nothing was written, so the task stays as filed; `task.created` is delivered
    once and the reconciler sweep is default-off, so without this alert nothing
    would re-examine it. The outcome is unknown, not unroutable: the unroutable
    ledger is not touched.
    """
    log.warning("[%s] task %s: %s before the no-owner block — not writing; "
                "ownership unknown", DAEMON_NAME, entity_id, why)
    notifier.send(
        f"{entity_id}: ownership unknown — no-owner block not written ({why}); "
        "the task stays as filed and nothing else will re-examine it. "
        f"Intended reason: {intended_reason}. Not listed as unroutable; reconcile the record.",
        priority=Priority.BLOCKER, handler=DAEMON_NAME,
    )


def _report_unrecognised_status(entity_id: str, status: object, notifier) -> None:
    """Report an unknown lifecycle value once per task per UTC day."""
    day = datetime.now(timezone.utc).date().isoformat()
    status_text = str(status)[:80]
    notifier.send(
        f"{entity_id}: task status is unrecognised: {status_text!r}. "
        "Dispatch is held for this task; reconcile its status.",
        priority=Priority.WARN, handler=DAEMON_NAME,
        dedupe_key=f"{DAEMON_NAME}:unrecognised-status:{entity_id}:{day}",
    )


async def dispatch_task(entity_id: str, *args, **kwargs) -> bool | None:
    """``_dispatch_task`` (its docstring has the contract), with the task held
    in ``_tasks_in_dispatch`` until it returns, so the restart-recovery sweep
    never reports a task this process is dispatching right now."""
    _tasks_in_dispatch[entity_id] = _tasks_in_dispatch.get(entity_id, 0) + 1
    try:
        return await _dispatch_task(entity_id, *args, **kwargs)
    finally:
        left = _tasks_in_dispatch.get(entity_id, 1) - 1
        if left > 0:
            _tasks_in_dispatch[entity_id] = left
        else:
            _tasks_in_dispatch.pop(entity_id, None)


async def _dispatch_task(
    entity_id: str,
    snapshot: dict,
    trigger: str,
    notifier: Notifier,
    gate_override: bool = False,
    snapshot_hydrated: bool | None = None,
    detach_after_accept: bool = False,
    _approved_correction_lifecycle: _ApprovedCorrectionLifecycle | None = None,
    release_key: str = "",
) -> bool | None:
    """
    Route a task to the appropriate T4 skill and spawn it via a bundled-plan CLI.

    Applies the confidence × blast-radius execution gate before spawning: a
    non-auto-execute decision writes a blocking checkpoint_brief and notifies the
    operator instead of executing. `gate_override=True` skips the gate — used when
    re-dispatching a task whose checkpoint the operator has explicitly approved.

    Args:
        entity_id:     Neotoma entity ID of the task
        snapshot:      Current task snapshot
        trigger:       Event that triggered dispatch ("created", "due_today", "approved")
        notifier:      Notifier for dispatch-failure + checkpoint alerts
        gate_override: When True, bypass the gate (operator already approved)
        snapshot_hydrated: Whether `snapshot` is known to reflect what Neotoma
            holds. False means the read FAILED and the snapshot is unknown — an
            unroutable verdict drawn from it would be an artifact of the failed
            read, so the escalation is deferred. None means "not applicable"
            (callers that fetched the snapshot themselves, e.g. the reconciler
            and the watchdog, which only ever hold real query results).
        detach_after_accept: Return after the approved task has durably entered
            EXECUTING, while completing the harness run in the background.
            Used by the request/response checkpoint-release path so client
            cancellation cannot abort work that the operator already released.
        release_key:   The checkpoint whose approval releases this task. Keys the
            routed/executing writes to that release, so a task released, failed,
            re-held and released again through a NEW checkpoint really writes
            instead of replaying the first release's idempotency key, while a
            replay of the SAME checkpoint stays idempotent.
    """
    title = snapshot.get("title", "(untitled)")
    current_status = snapshot.get("status")
    # Keep the existing guards ahead of decision-field validation. A malformed
    # status cannot be normalized, and is reported after those guards run.
    guard_status = current_status if isinstance(current_status, str) else None
    correction_lifecycle = None
    lifecycle_key = f"{trigger}-{release_key}" if release_key else trigger
    if gate_override and snapshot.get("task_type") == "existing_pr_correction":
        try:
            binding = _approved_correction_lifecycle
            if (not isinstance(binding, _ApprovedCorrectionLifecycle)
                    or trigger != "approved" or binding.task_id != entity_id
                    or not binding.version
                    or binding.snapshot_json != _correction_lifecycle_shape(snapshot)):
                raise ValueError("missing authenticated lifecycle input")
            correction_lifecycle = binding
        except (TypeError, ValueError):
            log.warning("[%s] correction %s lacks its checkpoint lifecycle binding — not dispatching",
                        DAEMON_NAME, entity_id)
            return

    # ── Terminal guard: a finished task is not dispatchable (ateles#1038) ────
    #
    # MUST come before every other path — before the ROUTED write, before the
    # readiness gate, and before the execution gate. This used to be absent
    # entirely: `current_status` was read on the line above and then passed to
    # `set_task_status(..., from_status=...)` as a LABEL only, never tested. So
    # a `task.created` event — including an SSE redelivery or a replay — re-ran
    # finished work, and the gate's AWAITING_APPROVAL write landed on top of
    # `done`/`completed`, manufacturing an operator decision about work that was
    # already done.
    #
    # `gate_override` does NOT bypass this. That flag means "the operator
    # approved this checkpoint", which is consent to skip the gate, not an
    # instruction to re-run a task that has since finished — and a stale
    # approval replaying is exactly the path where this matters most.
    #
    # `is_terminal` rather than `current_status in TERMINAL`: the set holds
    # canonical values, and agents write synonyms. Testing the raw snapshot
    # string would let every task spelled `completed` straight through
    # (ateles#1039) — a guard that misses the most common spelling of the state
    # it guards against is not a control.
    #
    # Deliberately NOT terminal: BLOCKED (operator remediation reopens it) and
    # absent/empty (an unset status is a new task, not a finished one). Reading
    # either as terminal would stop the dispatcher dispatching live work, which
    # is a larger outage than the queue noise this closes.
    #
    if is_terminal(guard_status):
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r} is already terminal "
            f"(status={normalize_status(current_status)!r}, trigger={trigger}) "
            "— not dispatching; finished work is not re-opened"
        )
        return

    # VERIFIED means the executor already returned successfully and only the
    # run's terminal provenance remains unresolved. Re-entering normal dispatch
    # here would repeat the completed effect; the watchdog owns reconciliation
    # of this state and never calls the executor for it.
    if normalize_status(guard_status) == TaskStatus.VERIFIED.value:
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r} has a completed effect with "
            f"pending provenance (trigger={trigger}) — not dispatching"
        )
        return

    # A release with an unreadable status cannot establish that the task is
    # still held. Report the unknown state before the Fly refusal path can
    # attempt a BLOCKED write based on its separate ledger reading.
    if current_status is not None and not isinstance(current_status, str):
        _report_unreadable_noowner_reread(
            entity_id, "the task's status is unreadable", "no route/owner", notifier,
        )
        return

    # A task whose Fly run is still in flight is not dispatched again, from ANY
    # entrance: SSE events, checkpoint release, deferred recovery, the watchdog
    # and the reconciler all reach here. Before every state write, so a
    # re-dispatch can never move such a task to ROUTED (seen 2026-11-06: a
    # replay after an Apis restart moved a running task back to routed). An
    # unreadable ledger leaves the same doubt and refuses the same way.
    #
    # One exception: the in-flight run belongs to a DIFFERENT task that holds
    # this task's issue in the build registry (a correction holding its source
    # issue). Then this task is independent work that must resume when that run
    # ends, so it falls through to the deferral path below, which records the
    # deferral and returns without spawning. `fly_defer_holder` makes sure it
    # never gets further than that path.
    fly_defer_holder = None if gate_override else _fly_defer_holder(snapshot, entity_id)
    # The reason is computed ONCE and the hold below is written from it: were it
    # recomputed there, a run settling in between would leave an approved release
    # refused here and written nowhere, stranded behind its consumed checkpoint.
    fly_refusal = "" if fly_defer_holder is not None else _fly_run_refusal_reason(snapshot, entity_id)
    if fly_refusal:
        log.warning(f"[{DAEMON_NAME}] dispatch (trigger={trigger}) for {entity_id}: "
                    f"{fly_refusal} — not routing")
        if gate_override:
            _hold_refused_release(entity_id, fly_refusal, trigger, notifier, release_key)
        return

    # A task the deferral mechanism marked is owned by its recovery sweep: nothing
    # else may dispatch it (an SSE redelivery, the reconciler, the watchdog), or it
    # would run twice. Only the sweep's own re-dispatch (`build_released`) and an
    # operator-approved release pass.
    if (
        trigger != "build_released"
        and not gate_override
        and snapshot.get("disposition") == build_delivery.DEFERRED_DISPOSITION
        and normalize_status(guard_status) == TaskStatus.PENDING.value
    ):
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r} is deferred behind a build and "
            f"owned by the recovery sweep — not dispatching it here (trigger={trigger})"
        )
        return

    # ── Already held: a held task is not gated a second time ─────────────────
    # `task.created` is redelivered by Neotoma (including after corrections) and
    # `_seen_created` dedupes only within one process. Without this guard a task
    # already at AWAITING_APPROVAL was re-routed, re-held and re-briefed on every
    # redelivery: the previous signed envelope went stale and the operator's
    # queue gained another brief for a decision already waiting on them (about
    # half of 2,030 gate decisions over 974 tasks, 22 Oct to 5 Nov 2026).
    #
    # `gate_override` DOES pass: that flag is the operator's approval releasing
    # this very hold, the one path that must still reach the ROUTED write below.
    # Nothing is written here — no status, no brief, no notification — because
    # the existing hold and its checkpoint are already the record. Re-issuing a
    # lost or stale checkpoint is the job of `reissue_held_task_checkpoint`,
    # which does not enter dispatch_task.
    if (
        not gate_override
        and normalize_status(guard_status) == TaskStatus.AWAITING_APPROVAL.value
    ):
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r} is already held for operator "
            f"approval (trigger={trigger}) — not gating it again"
        )
        return

    if entity_id in _detached_runs_in_progress:
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r} already has a detached run in "
            f"progress (trigger={trigger}) — not starting a second run"
        )
        return

    # The decision point: every field the routing decision reads is checked
    # here, before owner resolution, any routing write or the execution gate.
    field_problem = _decision_field_problem(snapshot)
    if field_problem:
        if field_problem == "the task's status is unrecognised":
            _report_unrecognised_status(entity_id, current_status, notifier)
        else:
            _report_unreadable_noowner_reread(
                entity_id, field_problem, "no route/owner", notifier,
            )
        return

    # The snapshot read fine, so any prior unreadable streak for this task is
    # over; forget it so a later blip starts counting from zero rather than
    # inheriting an old streak and reporting prematurely.
    if snapshot_hydrated:
        _unroutable.clear_unreadable(entity_id)

    # What the task itself carried, before inference adds guesses (guard B below).
    # DECISION: the readability guard above has already checked these tags.
    stored_routable_tag = any(tag in _DOMAIN_ROUTES for tag in _noowner_tags(snapshot))
    existing_tags = _routing_tags(snapshot)  # DECISION: strict routing tags.

    # An explicit assigned_to (set by Sylvia/Turdus) wins over tag inference.
    # Canonicalize first: a stored value may carry capitalization, whitespace,
    # or an AAuth-subject suffix, and the "unassigned" sentinel family must read
    # as absence rather than as an owner. `assigned_to` is what this function
    # reports, so it keeps the name the task carries.
    assigned_to = _canonical_assignee(snapshot.get("assigned_to"))
    # Whether anybody owns the task is a different question, and every reader of
    # task ownership takes it from `deciding_assignee`: a task assigned to the
    # dispatcher names no owner, because the dispatcher is what is asking.
    deciding_assignee = _deciding_assignee(snapshot.get("assigned_to"))
    # `owner` is read only to recognise a session (see the session-owned block
    # below). The `build_released` re-dispatch and `existing_pr_correction`
    # lifecycles own their own handling, so for them it is not consulted.
    owner_for_routing = (
        None
        if trigger == "build_released"
        or snapshot.get("task_type") == "existing_pr_correction"
        else snapshot.get("owner")
    )
    ownership_read_condition = f"{DAEMON_NAME}:ownership-read-unavailable:{entity_id}"
    try:
        skill = _resolve_skill(
            existing_tags, assigned_to=assigned_to, owner=owner_for_routing
        )
        # A non-agent ownership answer is one read, not two possibly
        # contradictory profile reads. Real agents keep role resolution.
        role = skill if skill in (None, _HUMAN_OWNED, _SESSION_OWNED) else _resolve_role(
            existing_tags, assigned_to=assigned_to, owner=owner_for_routing
        )
    except OperatorIdentityUnavailable:
        # An unread identity source is not evidence that a named assignee
        # has no owner. Keep its state and effects untouched until a real
        # routing answer is available; never guess another agent from tags.
        log.warning(
            "[%s] task %s operator identity is unreadable; leaving as filed, "
            "not routing, gating or marking no route/owner", DAEMON_NAME, entity_id,
        )
        # Created events may already be deduped, so a log alone would leave
        # no recovery signal. Use the notifier's existing deduped warning
        # path; neither task content nor the server's error text is echoed.
        notifier.send(
            f"Task ownership could not be verified: {entity_id}\n"
            "  The operator profile is unreadable. The task was left as filed; "
            "its dispatch needs rechecking when that read recovers.",
            priority=Priority.WARN,
            handler=DAEMON_NAME,
            dedupe_key=ownership_read_condition,
        )
        return

    # A qualified ownership answer closes this condition, including a known
    # person/agent/session or a complete negative read. An unread task is not
    # recovery evidence. Clearing the existing notifier key permits a later
    # genuine recurrence without another notification ledger.
    if snapshot_hydrated is not False:
        notifier.clear_dedupe(ownership_read_condition)

    # ── Human-owned: a routing ANSWER, not a routing failure ─────────────────
    # Must come before EVERY truthy-skill path (activity, ROUTED, readiness,
    # execution gate, spawn) and before the `skill is None` escalation, because
    # it is neither: the task has an owner, that owner is a person. Its state
    # belongs to that person — spawning an agent onto
    # work the operator deliberately reserved (merge approvals, auth-path
    # changes) is the failure this closes. `gate_override` does NOT bypass this:
    # operator approval of some earlier checkpoint is not consent to hand a
    # human-owned task to an agent.
    if skill == _HUMAN_OWNED:
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r} is human-owned "
            f"(assigned_to={assigned_to}) — leaving as filed, not spawning"
        )
        _unroutable.forget(entity_id)
        return

    # ── Session-owned: an interactive session owns this, so leave it alone ───
    # Interactive sessions own many tasks and no dispatcher can spawn one. Such
    # a task used to fall to the `skill is None` escalation below (an
    # `assigned_to` naming a session) or to be read as no-owner (an `owner` that
    # nothing read), and was written BLOCKED "no route/owner" with live work
    # underway; or, when its words matched tag inference, a route was guessed
    # and the task gated or held for an agent, risking a second worker on
    # session-owned work. The owning session writes its own state, so nothing is
    # written here: no status, no blocked_reason, no ROUTED, no gate, no brief,
    # no ledger entry, no spawn. The task stays exactly as filed.
    #
    # `gate_override` does NOT bypass this, the same stance as human-owned: an
    # approval is not consent to put a second worker on a session's task. It
    # only earns one INFO line so the approval does not look silently ignored.
    # A forgotten ledger entry keeps the standing-backlog re-report from
    # repeating a task that is no longer unroutable.
    if skill == _SESSION_OWNED:
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r} is session-owned "
            f"(trigger={trigger}) — leaving it as filed, not dispatching"
        )
        _unroutable.forget(entity_id)
        if gate_override:
            notifier.send(
                f"Approved task is session-owned and was not dispatched: "
                f"{title[:70]}\n  Its session continues it; message that session "
                f"to move it.\n  task={entity_id}",
                priority=Priority.INFO,
                handler=DAEMON_NAME,
            )
        return

    # ── A guessed owner is not an owner: leave the task as filed ─────────────
    # With no real `assigned_to` and no STORED tag that routes, the skill above
    # came only from `_infer_tags_from_text` — a guess from the task's words. Of
    # 974 first gate decisions (22 Oct to 5 Nov 2026) about 54% were such tasks,
    # nearly all held and a few run on that guess. Holding asks the operator to
    # approve work nobody owns; running it hands the task to an agent chosen by
    # keyword. Neither is warranted, so the task is left exactly as filed: no
    # status write, no ROUTED, no gate, no brief, no notification, no spawn.
    #
    # This only ever REDUCES what holds or runs. It applies where the gate's own
    # classification of the task's action is LOW blast, with one exception: a
    # guessed BUILDER whose only action is the builder's own default
    # (`open_or_merge_pr`, no declared action, nothing in the text escalating it)
    # is also left as filed, because that label comes from the guess and nothing
    # about the task. A declared or text-escalated action, and the payment, send
    # and publish defaults of the other specialists, keep today's hold, as does
    # every other tier and any action or tier that cannot be determined.
    #
    # Scoped to tasks that have not started (a task already routed, failed or
    # executing was dispatched on purpose and belongs to the watchdog), to
    # hydrated snapshots (an unread snapshot keeps its deferral below), and not
    # to `existing_pr_correction` tasks or a `build_released` re-dispatch, whose
    # lifecycles own their own handling. `gate_override` is not consulted: an
    # approved release is of a task that was already routed to a real owner and
    # held, and guard A has already let it through.
    if (
        skill is not None
        and not deciding_assignee
        and not stored_routable_tag
        and snapshot_hydrated is not False
        and trigger != "build_released"
        and snapshot.get("task_type") != "existing_pr_correction"
        and _never_started(current_status)
        and _guessed_owner_is_low_stakes(skill, snapshot)
    ):
        log.info(
            f"[{DAEMON_NAME}] task {entity_id!r} left as filed: no assignee that "
            f"owns it and no stored routable tag, so the owner {skill!r} would only be a "
            f"guess from its text (trigger={trigger}) — not routing, gating or "
            "notifying"
        )
        return

    if skill is None:
        # ── Guard: never escalate "no owner" on a snapshot we never read ─────
        # `snapshot_hydrated=False` means the GET failed (502 / read timeout),
        # not that the task has no tags. Those were spelled the same way, so a
        # transient Neotoma blip made a fully-tagged task look unroutable:
        # ent_c192afd8760fd9f3fbd3c08c has a title, a description and five tags
        # and was escalated three times — its real tags logged at 16:22:05, then
        # `tags=[]` at 16:25:25 right after a 502. Defer instead; the reconciler
        # sweep re-examines tasks left `pending`, so deferring loses nothing.
        if snapshot_hydrated is False:
            # Deferring must not mean dropping. The reconciler sweep that would
            # otherwise re-examine a `pending` task is DEFAULT-OFF
            # (APIS_RECONCILE_ENABLED, and it is off in production today), so
            # "leave it pending" would put the task on the floor — the silence
            # failure this whole change exists to avoid. Record it so the count
            # is reported, and page once if a task never becomes readable.
            log.warning(
                f"[{DAEMON_NAME}] task {entity_id!r} could not be hydrated "
                f"(trigger={trigger}) — NOT escalating 'no owner' on an unread "
                "snapshot; recording it as unread and retrying"
            )
            if _unroutable.note_unreadable(entity_id):
                report = _unroutable.drain_unreadable()
                if report:
                    notifier.send(report, priority=Priority.WARN, handler=DAEMON_NAME)
            return

        # ── Guard: a no-owner finding only changes a newly filed task ────────
        # A waiting, executing or already blocked task owns its lifecycle and
        # its reason; writing "no route/owner" over it erases that state. The
        # unroutable ledger is left as it is, so a task already reported keeps
        # its place in the standing-backlog re-report.
        no_owner_reason = f"no route/owner (tags={existing_tags}, assigned_to={assigned_to})"
        # A reason, owner or assignee of the wrong type on a newly filed task is
        # neither a hold nor an absence: the task's state is unknown, and
        # nothing else re-examines it, so it is alerted rather than left.
        unreadable_fields = (
            _unreadable_noowner_fields(snapshot) if _never_started(current_status) else []
        )
        # DECISION: keep the no-owner re-read on the shared strict reader.
        if _never_started(current_status) and _noowner_tags(snapshot) is None:
            unreadable_fields.append("tags")
        if unreadable_fields:
            _report_unreadable_noowner_reread(
                entity_id, f"the task's {_unreadable_field_phrase(unreadable_fields)}",
                no_owner_reason, notifier,
            )
            return
        if not _never_started(current_status) or not _no_existing_block_reason(snapshot):
            log.info(
                f"[{DAEMON_NAME}] task {entity_id!r} has no route but is not newly "
                f"filed (status={normalize_status(current_status)!r}, blocked_reason "
                f"present={not _no_existing_block_reason(snapshot)}) — leaving as filed"
            )
            return

        # ── Guard: a snapshot with no ownership signal may be a read that raced
        # the task's own write. Re-check once, in the background, instead of
        # blocking now; the handler returns at once.
        if _OWNERSHIP_RECHECK_ENABLED and not _ownership_signal(snapshot):
            state = _ownership_rechecks.get(entity_id)
            if state == "pending":
                log.info(
                    f"[{DAEMON_NAME}] task {entity_id!r}: ownership re-check "
                    "already in flight — duplicate delivery ignored"
                )
                return
            if state is None:
                _ownership_rechecks[entity_id] = "pending"
                # Hold the in-dispatch count across the wait so the restart
                # recovery sweep still sees the task as being dispatched.
                _tasks_in_dispatch[entity_id] = _tasks_in_dispatch.get(entity_id, 0) + 1

                async def _held() -> None:
                    try:
                        await _recheck_ownership(
                            entity_id, snapshot, trigger, notifier,
                            gate_override, release_key,
                        )
                    finally:
                        left = _tasks_in_dispatch.get(entity_id, 1) - 1
                        if left > 0:
                            _tasks_in_dispatch[entity_id] = left
                        else:
                            _tasks_in_dispatch.pop(entity_id, None)

                _spawn_background(_held(), f"ownership-recheck-{entity_id}")
                return
            # state == "done": already re-read once and still ownerless: block.

        # No inferable owner. Previously this was a silent log-and-skip — the task
        # fell on the floor. Then it escalated once per delivered event, which on
        # 6.2x duplicate delivery meant 123 pages for 35 tasks. Now it escalates
        # once per task, aggregated, and re-asserts on a timer so a standing
        # backlog cannot fade into apparent health (#583/#636).
        log.info(
            f"[{DAEMON_NAME}] No route for task {entity_id!r} "
            f"(trigger={trigger}, tags={existing_tags}, assigned_to={assigned_to}) "
            "— unroutable (no owner)"
        )
        # The re-read confirms the task is still new and unblocked and that its
        # status, assignee, owner and tags are the ones this decision rested on.
        # It carries the version token both writes are conditioned on, so a
        # change landing between the re-read and a write refuses that write.
        try:
            fresh, version = await asyncio.to_thread(
                fetch_task_snapshot_and_version, entity_id
            )
        except Exception:  # noqa: BLE001 — cannot tell what the task is: write nothing
            fresh, version = None, None
        # An unreadable re-read writes nothing and reports the outcome unknown;
        # a readable re-read showing the task changed is left as filed below.
        unreadable = _noowner_reread_unreadable(fresh, version, snapshot)
        if unreadable:
            if unreadable == "the re-read's status is unrecognised":
                _report_unrecognised_status(entity_id, fresh["status"], notifier)
            else:
                _report_unreadable_noowner_reread(
                    entity_id, unreadable, no_owner_reason, notifier,
                )
            return
        if not await _task_status_still(
            entity_id, current_status, "no-owner block", require_new_unblocked=True,
            expected_ownership=snapshot, snapshot=fresh,
        ):
            return
        status_write = set_task_field_if_version(
            entity_id, "status", TaskStatus.BLOCKED.value, expected_version=version,
            handler=DAEMON_NAME, key_suffix=f"{trigger}-no-owner",
        )
        # A write that did not confirm leaves the task's ownership unknown: it is
        # alerted (see `_report_unknown_noowner_outcome`) and never staged in the
        # unroutable ledger, which lists only blocks both writes confirmed.
        if not status_write.ok:
            outcome = "conflicted" if status_write.conflict else "failed"
            log.warning(
                "[%s] no-owner status write %s for task %s — reading it back",
                DAEMON_NAME, outcome, entity_id,
            )
            await _report_unknown_noowner_outcome(
                entity_id, f"status write {outcome}", no_owner_reason, notifier,
            )
            return
        else:
            reason_write = set_task_field_if_version(
                entity_id, "blocked_reason", no_owner_reason,
                expected_version=status_write.version,
                handler=DAEMON_NAME, key_suffix=f"{trigger}-no-owner",
            )
            if not reason_write.ok:
                outcome = "conflicted" if reason_write.conflict else "failed"
                log.warning(
                    "[%s] task %s: no-owner reason write %s after the status write "
                    "— reading it back", DAEMON_NAME, entity_id, outcome,
                )
                await _report_unknown_noowner_outcome(
                    entity_id, f"reason write {outcome}", no_owner_reason, notifier,
                )
                return
        # Both writes confirmed against the re-read that showed the task still
        # unowned. Stage it; the aggregated report goes out on the window boundary.
        if _unroutable.note(entity_id, title, existing_tags, assigned_to):
            report = _unroutable.drain()
            if report:
                notifier.send(report, priority=Priority.BLOCKER, handler=DAEMON_NAME)
        return

    # ── A task about an issue that is being built right now ──────────────────
    # A builder tracks its own work as a task, and that task's `created` event
    # reaches this dispatcher while the builder is still running: dispatching it
    # starts a second builder on the same issue (ateles#1448). But `task.created`
    # is delivered once per entity per process, so a task that is merely skipped
    # is never examined again. Hence two different outcomes:
    #   * a task carrying the running build's own run marker IS that build —
    #     leave it exactly as it is (the builder reports back on it);
    #   * any other task about the issue is independent work — defer it and
    #     re-dispatch it when the build's claim is released, however it ends.
    # An operator-approved release (`gate_override`) is the operator's explicit
    # decision and is not second-guessed here.
    if not gate_override and skill in build_delivery.BUILDER_SKILLS:
        run_id = build_delivery.tracking_run_id(snapshot)
        if run_id:
            log.info(
                f"[{DAEMON_NAME}] task {entity_id!r} is the tracking task of the "
                f"in-flight build {run_id} — not dispatching a duplicate {skill} "
                f"(trigger={trigger})"
            )
            return
        key = build_delivery.issue_key(snapshot, _dispatch_repo_from_snapshot(snapshot))
        holder = build_delivery.active_build(*key) if key else None
        if holder:
            # Recorded ON THE TASK before it is acknowledged: nothing in memory
            # carries this deferral, so a restart cannot strand it.
            outcome = await _record_deferral(entity_id, snapshot, holder, notifier)
            log.info(
                f"[{DAEMON_NAME}] task {entity_id!r} is about {key[0]}#{key[1]}, "
                f"which {holder.holder!r} is building — deferred until that "
                f"build ends (trigger={trigger})"
            )
            if outcome.sweep_owns_it and cloud_only.enabled():
                notifier.send(
                    f"Task {entity_id} is deferred behind a running build, and "
                    f"cloud-only mode ({cloud_only.ENV_VAR}) runs no deferred "
                    "recovery: dispatch it again by hand once that build ends.",
                    priority=Priority.OPERATOR_DECISION,
                    handler=DAEMON_NAME,
                )
            if outcome.sweep_owns_it and build_delivery.active_build(*key) is None:
                # The build ended while the deferral was being recorded, and its
                # release sweep may already have run without seeing a complete
                # marker. A recorded deferral and an intact marker (which the
                # operator was told Apis WILL act on) both need this catch-up.
                schedule_deferred_recovery()
            return

    # Let through the in-flight guard only to be deferred, and not deferred
    # above (not a builder, or the claim ended meanwhile): the Fly run is still
    # in flight, so refuse rather than spawn a second run on its key.
    if fly_defer_holder is not None:
        log.warning(
            f"[{DAEMON_NAME}] dispatch (trigger={trigger}) for {entity_id}: a Fly run "
            f"held by {fly_defer_holder.holder!r} is in flight on this task's key "
            "and the task was not deferred — not routing"
        )
        return

    job = _activity.started(f"routing task {entity_id} → {skill}: {title[:60]}")

    # A fresh checkpoint approval releases a recovery hold before a new launch.
    if gate_override and skill in build_delivery.BUILDER_SKILLS:
        try:
            await asyncio.to_thread(build_delivery._delivery_ledger().clear_recovery_claim,
                                    entity_id)
        except Exception as exc:  # noqa: BLE001 — no release on an unknown ledger write
            log.error("[%s] recovery claim release for %s unknown (%s)",
                      DAEMON_NAME, entity_id, type(exc).__name__)
            notifier.send(f"Approved task {entity_id} recovery claim could not be cleared; "
                          "this attempt was not started.", priority=Priority.BLOCKER,
                          handler=DAEMON_NAME)
            job.failed(f"task {entity_id} recovery claim release unknown")
            return

    # Lifecycle: the dispatcher resolved an owner — record ROUTED so the task can
    # never read "pending" while it is actually in flight.
    if correction_lifecycle is not None:
        correction_lifecycle = _advance_correction_lifecycle(
            correction_lifecycle, TaskStatus.ROUTED, clear_reason=True)
        if correction_lifecycle is None:
            log.warning("[%s] correction %s routed lifecycle release could not be verified — not spawning",
                        DAEMON_NAME, entity_id)
            notifier.send(f"Approved correction {entity_id} lifecycle release could not be verified; "
                          "this attempt was not started. Reconcile current task/admission state.",
                          priority=Priority.BLOCKER, handler=DAEMON_NAME)
            job.failed(f"task {entity_id} lifecycle release was not qualified")
            return
    else:
        if not await _task_status_still(entity_id, current_status, "routed write"):
            job.failed(f"task {entity_id} changed before routing — not routed")
            return
        set_task_status(
            entity_id, TaskStatus.ROUTED, handler=DAEMON_NAME,
            from_status=current_status, reason="" if gate_override else None,
            key_suffix=lifecycle_key,
        )
    if gate_override and not _release_lifecycle_proven(entity_id, TaskStatus.ROUTED):
        log.warning(
            f"[{DAEMON_NAME}] approved task {entity_id} did not read back as "
            "routed with its hold cleared — not spawning"
        )
        notifier.send(
            f"Approved task {entity_id} could not enter routed state — manual recovery needed",
            priority=Priority.BLOCKER,
            handler=DAEMON_NAME,
        )
        return

    # ── Readiness gate (E4) ───────────────────────────────────────────────────
    # Runs BEFORE the execution gate: is the task well-specified enough to start?
    # Under-specified → park in awaiting_input, record the assessment, and ask the
    # operator for the SPECIFIC missing context. Skipped on operator-approved
    # re-dispatch (gate_override) — the operator already willed it forward.
    if READINESS_GATE and not gate_override:
        assessment = assess_readiness(
            snapshot,
            has_owner=bool(deciding_assignee) or skill is not None,
            relationship_count=int(snapshot.get("relationship_count", 0) or 0),
        )
        if not assessment.ready:
            if correction_lifecycle is None and not await _task_status_still(
                    entity_id, TaskStatus.ROUTED, "readiness write"):
                job.failed(f"task {entity_id} changed before readiness write")
                return
            write_assessment(entity_id, assessment)
            ask = missing_request(assessment, title)
            set_task_status(
                entity_id,
                TaskStatus.AWAITING_INPUT,
                handler=DAEMON_NAME,
                from_status=TaskStatus.ROUTED.value,
                reason=f"readiness {assessment.score:.2f}<{assessment.threshold:.2f}: "
                f"missing {', '.join(assessment.missing)}",
                key_suffix=trigger,
            )
            if RUN_EMAIL:
                send_run_email(
                    task_id=entity_id,
                    run_key=f"{trigger}-readiness",
                    stage="kickoff",
                    title=title,
                    body=ask,
                )
            notifier.send(
                f"NOT READY — needs input: {title[:70]}\n{ask}\n  task={entity_id}",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
            )
            job.escalated(
                f"task {entity_id} → {skill} parked awaiting_input "
                f"(readiness={assessment.score:.2f}, missing={','.join(assessment.missing)})"
            )
            return
        log.info(
            f"[{DAEMON_NAME}] readiness: task={entity_id} ready "
            f"({assessment.score:.2f}/{assessment.threshold:.2f})"
        )

    # ── Execution gate ──────────────────────────────────────────────────────
    # Skipped when re-dispatching an operator-approved checkpoint.
    if not gate_override:
        policy = resolve_policy_for_agent(skill)
        resolved_action = _resolve_gate_action_type(skill, snapshot, policy)
        action_type = resolved_action.value
        gate_action_type = action_type
        gate_policy = policy
        pr_build_proven, pr_build_hold_reason = await _approved_session_pr_build(
            entity_id, snapshot, skill, action_type, policy
        )
        if pr_build_proven:
            gate_action_type = producer_confidence.PR_ONLY_BUILD_ACTION
            gate_policy = dataclasses.replace(
                policy,
                low_blast_action_types=(
                    policy.low_blast_action_types | {gate_action_type}
                ),
            )
        # ateles#902: populate confidence ahead of the read. When no producer
        # scored this task, this mechanically scores it (per confidence_rubric
        # ent_22fd6f25159f1f2689726780) instead of the gate reading an absent
        # field as a silent 0.0 — and marks it unscored so the checkpoint
        # reason says "never scored", not "low confidence".
        action_type_recognized = bool(gate_action_type) and (
            gate_action_type.strip().lower()
            in (gate_policy.low_blast_action_types | gate_policy.high_blast_action_types)
        )
        has_owner = bool(deciding_assignee) or skill is not None
        relationship_count = int(snapshot.get("relationship_count", 0) or 0)
        # A PR-only build always obtains a fresh producer score. Its stored
        # number has no provenance, so remove both score aliases before the
        # gate reads the snapshot. Other unscored tasks use the same scorer.
        confidence_source = ""
        confidence_rationale = ""
        confidence_capped_from = None
        scoring_note = ""
        produced_score = None
        gate_snapshot = (
            {key: value for key, value in snapshot.items()
             if key not in {"confidence", "confidence_score"}}
            if pr_build_proven else snapshot
        )
        if not _confidence_is_explicit(gate_snapshot):
            attempt = await producer_confidence.score_unscored_task(
                gate_snapshot,
                action_type=gate_action_type,
                policy=gate_policy,
                task_entity_id=entity_id,
                mechanical_value=score_confidence(
                    snapshot,
                    has_owner=has_owner,
                    action_type_recognized=action_type_recognized,
                    relationship_count=relationship_count,
                    successful_recurrences=_successful_recurrences(snapshot),
                ).value,
            )
            scoring_note = attempt.note
            produced = attempt.score
            produced_score = produced
            if produced is not None:
                # The validated value, unrounded: it is what the gate compares.
                gate_snapshot = {**gate_snapshot, "confidence": produced.value}
                confidence_source = produced.source
                confidence_rationale = produced.rationale
                confidence_capped_from = produced.capped_from
                log.info(
                    f"[{DAEMON_NAME}] confidence: task={entity_id} producer score "
                    f"{produced.value!r} from {produced.source} "
                    f"(tier={produced.tier}, provider={produced.provider or '?'}, "
                    f"run={produced.run_id}"
                    + (
                        f", capped from {produced.capped_from!r}"
                        if produced.capped_from is not None
                        else ""
                    )
                    + f") rationale={produced.rationale!r}"
                )
        confidence, confidence_unscored = _resolve_confidence(
            gate_snapshot,
            has_owner=has_owner,
            action_type_recognized=action_type_recognized,
            relationship_count=relationship_count,
        )
        decision = evaluate_gate(
            confidence=confidence,
            action_type=gate_action_type,
            policy=gate_policy,
            successful_recurrences=_successful_recurrences(snapshot),
            confidence_unscored=confidence_unscored,
        )
        decision.confidence_source = confidence_source
        if scoring_note and decision.action == GateAction.AUTO_EXECUTE:
            # The scorer was asked and gave no usable score (or the task was too
            # long to assess whole). A score that was missing or failed never
            # lets a task run, so a pass that rested on the mechanical estimate
            # alone is withheld. A recurrence-graduated pass does not depend on
            # the confidence at all, so it is left as the policy decided it.
            withheld = evaluate_gate(
                confidence=0.0,
                action_type=gate_action_type,
                policy=gate_policy,
                successful_recurrences=_successful_recurrences(snapshot),
                confidence_unscored=True,
            )
            if withheld.action != GateAction.AUTO_EXECUTE:
                decision = dataclasses.replace(withheld, confidence=confidence)
        if pr_build_proven and produced_score is None:
            decision = dataclasses.replace(
                decision,
                action=GateAction.CHECKPOINT,
                reason="PR-only build scorer refused",
            )
        if decision.action == GateAction.AUTO_EXECUTE and produced_score is not None:
            # A producer score is about to authorise a run. Record it durably
            # and prove it by read-back BEFORE the worker is dispatched; if that
            # cannot be proven, hold the task rather than run on a judgment
            # Neotoma cannot explain.
            assessment_id = await asyncio.to_thread(
                write_producer_assessment,
                task_entity_id=entity_id,
                value=produced_score.value,
                threshold=decision.threshold,
                source=produced_score.source,
                action_type=action_type or "",
                policy_id=decision.policy_id,
                tier=produced_score.tier,
                model=produced_score.model,
                run_id=produced_score.run_id,
                rationale=produced_score.rationale,
                gate_action=decision.action.value,
                handler=DAEMON_NAME,
                capped_from=produced_score.capped_from,
            )
            if assessment_id:
                log.info(
                    f"[{DAEMON_NAME}] confidence: task={entity_id} producer score "
                    f"recorded as {assessment_id} before dispatch"
                )
            else:
                log.error(
                    f"[{DAEMON_NAME}] task {entity_id}: producer score could not be "
                    "recorded and proven — holding instead of auto-executing"
                )
                decision = dataclasses.replace(
                    decision,
                    action=GateAction.CHECKPOINT,
                    reason=(
                        "producer score could not be recorded durably — held for "
                        "operator approval rather than run on an unrecorded judgment"
                    ),
                )
        if resolved_action.note and decision.action != GateAction.AUTO_EXECUTE:
            # The text, not the declared label, is why this task is held: say so
            # in the reason the operator reads. Applied after every other
            # rewrite of `decision` above so none of them can drop it.
            decision = dataclasses.replace(
                decision, reason=f"{decision.reason}; {resolved_action.note}"
            )
        log.info(
            f"[{DAEMON_NAME}] gate: task={entity_id} → {skill} "
            f"action={action_type} ({resolved_action.source}) "
            f"blast={decision.blast_radius.value} "
            f"conf={confidence:.2f}/{decision.threshold:.2f}"
            f"{' (unscored)' if confidence_unscored else ''} "
            f"→ {decision.action.value} ({decision.reason})"
        )
        if decision.action != GateAction.AUTO_EXECUTE:
            # Freeze the task before creating the authority the operator will
            # approve.  The authenticated checkpoint binds the complete
            # read-back record after this hold lands; creating it first would
            # make our own lifecycle writes invalidate it immediately.
            if correction_lifecycle is None and not await _task_status_still(
                    entity_id, TaskStatus.ROUTED, "gate hold and checkpoint"):
                job.failed(f"task {entity_id} changed before gate hold")
                return
            with _gate_hold_proving(entity_id):
                set_task_status(
                    entity_id,
                    TaskStatus.AWAITING_APPROVAL,
                    handler=DAEMON_NAME,
                    from_status=TaskStatus.ROUTED.value,
                    reason=decision.reason,
                    key_suffix=trigger,
                )
                task_record = await _prove_gate_hold(entity_id, decision.reason)
                held_snapshot = _record_snapshot(task_record)
                hold_proven = (
                    held_snapshot is not None
                    and normalize_status(held_snapshot.get("status"))
                    == TaskStatus.AWAITING_APPROVAL.value
                    and held_snapshot.get("blocked_reason") == decision.reason
                )
                tenant_id = str(fetch_entity_user_id(entity_id) or "").strip()
                brief_id = None
                if hold_proven and tenant_id and task_record is not None:
                    observation_id = (task_record.get("provenance") or {}).get("blocked_reason")
                    # Older records may lack field provenance. The revision
                    # digest is a stable fallback; the sweep refuses such a
                    # hold, so it cannot create a competing identity.
                    context = (
                        f"hold-{observation_id}"
                        if isinstance(observation_id, str) and observation_id
                        else f"hold-revision-{entity_record_digest(task_record)}"
                    )
                    alternatives = (
                        ["Re-scope to a lower-blast action", "Provide missing inputs", "Decline"]
                        if decision.action == GateAction.CHECKPOINT_WITH_ALTERNATIVES else None
                    )
                    brief_id = write_checkpoint_brief(
                        task_entity_id=entity_id,
                        decision=decision,
                        title=title,
                        plan_summary=(
                            f"Assigned to {skill}. Action: {action_type or 'unknown'}. "
                            f"Trigger: {trigger}. {decision.reason}."
                            + (f" PR-only proof: {pr_build_hold_reason}."
                               if pr_build_hold_reason else "")
                            + _scoring_summary(
                                decision.confidence_source,
                                confidence,
                                confidence_rationale,
                                scoring_note,
                                confidence_capped_from,
                            )
                            + f" Confidence drivers: {_confidence_drivers_text(snapshot)}"
                        ),
                        handler=DAEMON_NAME,
                        user_id=tenant_id,
                        action_type=action_type,
                        idempotency_context=context,
                        task_record=task_record,
                        policy=policy,
                        alternatives=alternatives,
                    )
                if not hold_proven or not tenant_id or not brief_id:
                    log.error(
                        f"[{DAEMON_NAME}] task {entity_id} was held but its "
                        "authenticated checkpoint could not be proven — refusing "
                        "execution"
                    )
                sweep_can_retry = (
                    hold_proven and tenant_id and task_record is not None
                    and isinstance((task_record.get("provenance") or {}).get("blocked_reason"), str)
                    and bool((task_record.get("provenance") or {}).get("blocked_reason"))
                    and (_confidence_is_explicit(held_snapshot or {})
                         or decision.reason.startswith("not scored by a producer"))
                )
                notifier.send(
                    f"PLAN checkpoint: {title[:70]}\n"
                    f"  agent={skill} blast={decision.blast_radius.value} "
                    f"conf={_shown_confidence(confidence, confidence_source)} — "
                    f"{decision.reason}\n"
                    + (
                        _scoring_summary(
                            confidence_source,
                            confidence,
                            confidence_rationale,
                            scoring_note,
                            confidence_capped_from,
                        ).strip()
                        + "\n"
                    ).lstrip("\n")
                    + f"  drivers={_confidence_drivers_text(snapshot)}\n"
                    + f"  task={entity_id} brief={brief_id or '(unpersisted)'}"
                    + (
                        ("\n  The periodic gate-hold sweep can retry this recent hold."
                         if sweep_can_retry else "")
                        + ("\n  Recover missing gate checkpoints: "
                           "reissue_held_checkpoints.py --gate-hold-only --apply "
                           "(default run is a dry run and writes nothing).")
                        if not hold_proven or not brief_id else ""
                    ),
                    priority=Priority.BLOCKER,
                    handler=DAEMON_NAME,
                )
                log.info(
                    f"[{DAEMON_NAME}] HELD task {entity_id} for operator approval "
                    f"(checkpoint_brief={brief_id})"
                )
                job.escalated(
                    f"task {entity_id} → {skill} held for operator "
                    f"(blast={decision.blast_radius.value}, conf={confidence:.2f})"
                )
                return

    log.info(
        f"[{DAEMON_NAME}] → {skill}: task={entity_id} trigger={trigger} "
        f"tags={existing_tags} title={title[:60]!r}"
        + (" (gate: override)" if gate_override else " (gate: auto-execute)")
    )

    _gate_label = "override" if gate_override else "auto-execute"
    if DRY_RUN:
        log.info(f"[{DAEMON_NAME}] DRY RUN — skipping {skill} dispatch for {entity_id}")
        job.finished(
            f"task {entity_id} → {skill} routed (dry-run, gate: {_gate_label})"
        )
        return True if correction_lifecycle is not None else None

    # Lifecycle: about to spawn the T4 agent.
    if correction_lifecycle is not None:
        correction_lifecycle = _advance_correction_lifecycle(
            correction_lifecycle, TaskStatus.EXECUTING)
        if correction_lifecycle is None:
            log.warning("[%s] correction %s executing lifecycle handoff could not be verified — not spawning",
                        DAEMON_NAME, entity_id)
            notifier.send(f"Approved correction {entity_id} lifecycle handoff could not be verified; "
                          "this attempt was not started. Reconcile current task/admission state.",
                          priority=Priority.BLOCKER, handler=DAEMON_NAME)
            job.failed(f"task {entity_id} executing handoff was not qualified")
            return
    else:
        set_task_status(
            entity_id, TaskStatus.EXECUTING, handler=DAEMON_NAME,
            from_status=TaskStatus.ROUTED.value, key_suffix=lifecycle_key,
        )
    if gate_override and not _release_lifecycle_proven(entity_id, TaskStatus.EXECUTING):
        log.warning(
            f"[{DAEMON_NAME}] approved task {entity_id} did not read back as "
            "executing — not spawning"
        )
        notifier.send(
            f"Approved task {entity_id} could not enter executing state — manual recovery needed",
            priority=Priority.BLOCKER,
            handler=DAEMON_NAME,
        )
        return

    completed = False

    async def _finish_dispatch() -> None:
        nonlocal completed
        # E1/E2: this run's thread. run_key keys it to the attempt so SSE
        # replays reuse it while a genuine retry opens a fresh run.
        run_key = (
            f"{trigger}-{snapshot.get('attempt', snapshot.get('attempt_count', 0))}"
        )

        # E1: open and verify one conversation + agent_session for this
        # execution run. When capture is required, the durable provenance is a
        # precondition of spawning rather than best-effort telemetry.
        run_conversation_id: str | None = None
        run_agent_session_id: str | None = None
        run_session = None
        if RUN_CONVERSATIONS:
            run_session = create_run_session(
                task_id=entity_id,
                plan_id=snapshot.get("plan_id") or None,
                agent=skill,
                run_key=run_key,
                title=f"{skill} run · {title[:60]}",
            )
            if run_session:
                run_conversation_id = run_session.conversation_id
                run_agent_session_id = run_session.agent_session_id
                log.info(
                    f"[{DAEMON_NAME}] run session {run_agent_session_id} and "
                    f"conversation {run_conversation_id} opened "
                    f"for task {entity_id} (run={run_key})"
                )
            else:
                reason = (
                    "required conversation/agent_session provenance could not be "
                    "persisted and verified"
                )
                log.error(
                    f"[{DAEMON_NAME}] task {entity_id} {reason} — not spawning"
                )
                set_task_status(
                    entity_id,
                    TaskStatus.FAILED,
                    handler=DAEMON_NAME,
                    from_status=TaskStatus.EXECUTING.value,
                    reason=reason,
                    key_suffix=trigger,
                )
                notifier.send(
                    f"{skill} not started on {entity_id}: {reason}",
                    priority=Priority.BLOCKER,
                    handler=DAEMON_NAME,
                )
                job.failed(f"task {entity_id} → {skill} not started: {reason}")
                return

        def _run_stage(role: str, content: str, stage: str) -> None:
            """Record one run-thread event in Neotoma and Gmail."""
            if run_conversation_id:
                append_turn(
                    conversation_id=run_conversation_id,
                    role=role,
                    content=content,
                    sender_kind="orchestrator",
                    idempotency_key=f"runturn-{entity_id}-{stage}-{trigger}",
                )
            if RUN_EMAIL:
                send_run_email(
                    task_id=entity_id,
                    run_key=run_key,
                    stage=stage,
                    title=title,
                    body=content,
                )

        _run_stage(
            "user",
            f"Dispatched {skill} for task {entity_id} (trigger={trigger}): {title}",
            stage="kickoff",
        )

        try:
            lifecycle_binding = {}
            dispatch_snapshot = snapshot
            if correction_lifecycle is not None:
                import json

                dispatch_snapshot = json.loads(correction_lifecycle.snapshot_json)
                lifecycle_binding["_lifecycle_version"] = correction_lifecycle.version
                lifecycle_binding["_lifecycle_provenance"] = correction_lifecycle
            result = await _spawn_harness_skill(
                skill,
                entity_id,
                dispatch_snapshot,
                trigger,
                notifier,
                role=role,
                run_conversation_id=run_conversation_id,
                run_agent_session_id=run_agent_session_id,
                **lifecycle_binding,
            )
        except Exception as exc:
            # Unexpected crash in the spawn machinery itself → record as a
            # failed run.
            _run_stage(
                "assistant",
                f"{skill} dispatch crashed: {type(exc).__name__}: {exc}",
                stage="crash",
            )
            if run_session:
                update_run_session_status(run_session, status="failed")
            set_task_status(
                entity_id,
                TaskStatus.FAILED,
                handler=DAEMON_NAME,
                from_status=TaskStatus.EXECUTING.value,
                reason=f"dispatch raised {type(exc).__name__}: {exc}",
                key_suffix=trigger,
            )
            job.failed(
                f"task {entity_id} → {skill} dispatch failed: {type(exc).__name__}"
            )
            raise

        if getattr(result, "fly_queue_skipped", False):
            # The fresh task read after the login wait found a different or
            # terminal task. The queue path already recorded the dated note;
            # this stale dispatch must not replace its current lifecycle state.
            _run_stage("assistant", result.error, stage="queue-skipped")
            if run_session:
                update_run_session_status(run_session, status="failed")
            job.finished(f"task {entity_id} queued Fly run skipped")
            return

        # ── Deliverable gate (ateles#1155) ───────────────────────────────────
        # A harness exiting 0 is process success, not deliverable success.
        # Cicada could exit 0 having written `[cicada] pull_request_link:
        # BLOCKED`, or no header at all, and the task still went DONE carrying
        # the manufactured result `cicada completed (trigger=created)` — a
        # completion Apis asserted about work it never saw, in the one field a
        # reader would look at for the PR. Roles carrying a declared artifact
        # contract must now name their deliverable; roles without one keep the
        # legacy behaviour verbatim.

        def _artifact_fail(
            status: TaskStatus,
            reason: str,
            *,
            stage: str,
            fail_session: bool = True,
            from_status: str = TaskStatus.EXECUTING.value,
            alert: str = "gate",
        ) -> None:
            """Record a gate refusal: run thread, session, task status + reason, page.

            ``alert`` picks the operator-facing wording so the situations never
            read alike: ``gate`` (a check failed; the task is FAILED and the
            watchdog will retry it), ``agent_blocked`` (the agent asked for
            something), ``held`` (the reference could not be checked, so the task
            is BLOCKED and NOT retried), ``record_not_saved`` (the deliverable
            was accepted, only the task record failed to save).

            The status write's key carries the attempt (`run_key`), not just the
            trigger: the watchdog re-dispatches with a constant trigger, so
            `trigger` alone would replay attempt 1's idempotency key on attempts
            2 and 3.
            """
            if cloud_only.enabled():
                reason = without_automatic_retry(reason, cloud_only.NO_RESUME_NOTE)
            result_text = None
            if alert == "held":
                final_text = (
                    getattr(result, "stdout", "")
                    or getattr(result, "stderr", "")
                    or ""
                )
                result_text = sanitize_text(
                    _redact_output_text(final_text), keep_newlines=True
                ).strip()
            _run_stage("assistant", reason, stage=stage)
            if run_session and fail_session:
                update_run_session_status(run_session, status="failed")
            set_task_status(
                entity_id, status, handler=DAEMON_NAME,
                from_status=from_status, reason=reason,
                result=result_text,
                key_suffix=run_key,
            )
            heads = {
                "gate": (
                    f"{skill} ARTIFACT GATE FAILED on {entity_id} "
                    + (
                        f"(task FAILED). {cloud_only.NO_RESUME_NOTE}"
                        if cloud_only.enabled()
                        else "(task FAILED; the watchdog will retry it automatically)"
                    )
                ),
                "agent_blocked": (
                    f"{skill} reports it is BLOCKED on {entity_id} "
                    "(the agent asking for something; not a gate failure)"
                ),
                "held": (
                    f"{skill} deliverable HELD on {entity_id}: its reference could "
                    "not be checked (task BLOCKED, NOT retried; do not re-dispatch)"
                ),
                "record_not_saved": (
                    f"{skill} deliverable ACCEPTED but the task record did NOT "
                    f"save on {entity_id}"
                ),
                "error": (
                    f"{skill} artifact gate ERROR on {entity_id} (task BLOCKED, NOT "
                    "retried; do not re-dispatch; the error is in the detail field)"
                ),
            }
            job_msgs = {
                "gate": f"task {entity_id} → {skill} artifact gate refused: {stage}",
                "agent_blocked": f"task {entity_id} → {skill} reported it is blocked",
                "held": f"task {entity_id} → {skill} reference could not be checked",
                "error": f"task {entity_id} → {skill} artifact gate raised an error",
                "record_not_saved": (
                    f"task {entity_id} → {skill} deliverable accepted, "
                    "task record not saved"
                ),
            }
            shown = alert_text(reason, _ALERT_LIMIT)
            notifier.send(
                f"{heads[alert]}\n{shown}",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
            job.failed(job_msgs[alert])

        async def _artifact_verdict(contract):
            """Judge one role's declared contract.

            Returns ``(header, identity, note)`` when the deliverable is
            accepted; otherwise records the refusal (see `_artifact_fail`) and
            returns None. Fails closed, in cause order.
            """
            # stdout is authoritative; stderr is consulted ONLY when stdout
            # carries no header, because some harnesses interleave their final
            # answer there.
            header = parse_artifact_header(
                getattr(result, "stdout", "") or "",
                agent=contract.role,
                artifact_kind=contract.artifact_kind,
            )
            if header is None:
                header = parse_artifact_header(
                    getattr(result, "stderr", "") or "",
                    agent=contract.role,
                    artifact_kind=contract.artifact_kind,
                )

            # Decisions (is it blocked, what shape, which reference) are taken on the ORIGINAL header:
            # redacting a line that holds a credential replaces the whole line, which must never change
            # how the agent's outcome is classified. Only what is stored or shown is redacted.
            header_original = header
            if header is not None:
                # Redact the agent-controlled header ONCE, here, so nothing
                # downstream (the reason, the alert, the run thread, a printed
                # command, the stored result) can carry a secret it printed.
                header = dataclasses.replace(
                    header,
                    body=_redact_agent_text(header.body),
                    matched_line=_redact_agent_text(header.matched_line),
                )

            if header is None:
                # Carry a bounded stdout tail so the operator can see what the
                # agent DID say. Redacted first: child output has held tokens.
                # Redacted (invisible characters first) and neutralized: child
                # output has held tokens, and it is agent-controlled text.
                tail = stdout_tail_for_reason(
                    sanitize_text(
                        _redact_output_text(getattr(result, "stdout", "") or ""),
                        keep_newlines=True,
                    ),
                    limit=2048,
                )
                reason = _gate_reason(
                    "missing_header", role=contract.role,
                    kind=contract.artifact_kind, task_id=entity_id,
                )
                _artifact_fail(
                    TaskStatus.FAILED,
                    reason + (f"\nStdout tail:\n{tail}" if tail else ""),
                    stage="failed",
                )
                return None

            body_class = classify_artifact_body(header_original.body)
            if body_class == "empty":
                _artifact_fail(
                    TaskStatus.FAILED,
                    _gate_reason(
                        "empty_body", role=contract.role,
                        kind=contract.artifact_kind, task_id=entity_id,
                    ),
                    stage="failed",
                )
                return None
            if body_class == "blocked":
                # BLOCKED is the agent reporting honestly, so it is not a
                # failure: BLOCKED is re-openable by operator remediation,
                # FAILED is the watchdog's retry lane, and retrying a stated
                # blocker is noise. Keep the complete output beside dispatch
                # failures so the agent's draft survives the task transition.
                output_path = await asyncio.to_thread(
                    write_dispatch_failure_log,
                    skill=skill,
                    role=contract.role,
                    returncode=result.returncode,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    task_entity_id=entity_id,
                    blocked_by_agent=True,
                    output_truncated=bool(getattr(result, "output_truncated", False)),
                    # A Fly run keeps only the tail of stderr and drops its truncation flag.
                    stderr_truncated=bool(getattr(result, "remote_run_id", "")),
                )
                _tail_only = bool(
                    getattr(result, "output_truncated", False) or getattr(result, "remote_run_id", "")
                )
                _what = (
                    "Run output (the runner kept only its tail)" if _tail_only else "Full run output"
                )
                output_note = (
                    f"\n{_what}: {output_path}"
                    if output_path else f"\n{_what} could not be kept."
                )
                if output_path:
                    log.info(
                        "[%s] agent-blocked output for %s: %s",
                        DAEMON_NAME, entity_id, output_path,
                    )
                else:
                    log.warning(
                        "[%s] agent-blocked output for %s could not be kept",
                        DAEMON_NAME, entity_id,
                    )
                _artifact_fail(
                    TaskStatus.BLOCKED,
                    _gate_reason(
                        "blocked", role=contract.role, kind=contract.artifact_kind,
                        task_id=entity_id,
                        verbatim_body=header.body[:800],
                    ) + output_note,
                    stage="blocked",
                    alert="agent_blocked",
                )
                return None

            accepted = body_shape_for_dispatch(
                role=contract.role,
                dispatch_mode=_dispatch_mode_from_snapshot(snapshot),
            )
            shape = infer_body_shape(header_original.body)
            if shape not in accepted:
                # Before any resolve: an eng-spec section on a direct impl
                # dispatch answered a different question, and there is nothing
                # to look up.
                _artifact_fail(
                    TaskStatus.FAILED,
                    _gate_reason(
                        "wrong_body_for_dispatch",
                        role=contract.role,
                        kind=contract.artifact_kind,
                        task_id=entity_id,
                        offered=header.body,
                        expected_repo=_dispatch_repo_from_snapshot(snapshot),
                        extra=f"shape={shape} expected={','.join(sorted(accepted))}",
                    ),
                    stage="failed",
                )
                return None

            # The stored result is the header line as redacted, and the read-back
            # compares against that same string.
            stored_line = header.matched_line
            if getattr(result, "fly_delivery_status", ""):
                # Reference parsing requires exactly one URL in the header.
                # Keep the runner metadata in the persisted result, alongside
                # that verified reference, without changing the header body.
                stored_line += "\n" + build_delivery.fly_delivery_summary(result)

            if shape == "eng_spec_section" and not eng_spec_has_content(header_original.body):
                # A bare token names no authored section.
                _artifact_fail(
                    TaskStatus.FAILED,
                    _gate_reason(
                        "empty_body", role=contract.role, kind=contract.artifact_kind,
                        task_id=entity_id,
                        extra="bare ENG_SPEC_SECTION with no content",
                    ),
                    stage="failed",
                )
                return None

            if contract.resolver_policy != "github_ref" or shape != "pr_or_commit":
                # prose / eng_spec_section, or a role with no resolver (every
                # contract but Cicada's): the header IS the deliverable, even if
                # it happens to contain a link. Nothing to look up.
                # The idempotency key embeds this identity, so agent TEXT is hashed
                # rather than embedded (up to 200 agent-chosen characters).
                return header, _text_identity(stored_line), f"{shape} ok", stored_line, shape

            dispatch_repo = _dispatch_repo_from_snapshot(snapshot)
            # No inner handler: anything `parse_github_ref` raises is an unexpected
            # gate error, and the catch-all at the call site turns it into BLOCKED
            # (`gate_error`), not a FAILED the watchdog would re-run.
            parsed = parse_github_ref(header_original.body, dispatch_repo=dispatch_repo)
            offered = header.body
            if isinstance(parsed, InvalidRef):
                # `ref_unverifiable` (no repo recorded on the task, a malformed
                # one, or an abbreviated SHA): the reference cannot be checked as
                # offered, so a real PR or commit may exist. BLOCKED, which
                # nothing retries. Every other InvalidRef is a reference the
                # agent got wrong (other repo/host, malformed): FAILED, retried.
                held = parsed.code == "ref_unverifiable"
                _artifact_fail(
                    TaskStatus.BLOCKED if held else TaskStatus.FAILED,
                    _gate_reason(
                        parsed.code,
                        role=contract.role,
                        kind=contract.artifact_kind,
                        task_id=entity_id,
                        offered=offered,
                        expected_repo=dispatch_repo,
                        extra=parsed.reason,
                        situation=parsed.situation,
                        record_value=complete_reference_url(offered) if held else None,
                    ),
                    stage="blocked" if held else "failed",
                    alert="held" if held else "gate",
                )
                return None
            # `gh` is a blocking subprocess (up to 30s, twice): keep it off the
            # event loop so the SSE loop and every other dispatch keep moving.
            check = _normalize_ref_check(
                await asyncio.to_thread(
                    resolve_artifact_ref, parsed, repo=dispatch_repo
                )
            )
            if check == "unavailable":
                # GitHub could not answer. That is not evidence the ref does not
                # exist, and FAILED is the watchdog's automatic re-run lane.
                _artifact_fail(
                    TaskStatus.BLOCKED,
                    _gate_reason(
                        "ref_check_unavailable",
                        role=contract.role,
                        kind=contract.artifact_kind,
                        task_id=entity_id,
                        offered=parsed.canonical or offered,
                        expected_repo=dispatch_repo,
                        record_value=pr_url(parsed),
                        extra=(
                            f"repository not visible to {check.identity_kind} identity "
                            "(or repository missing)"
                            if isinstance(check, RefCheckVerdict) else None
                        ),
                    ),
                    stage="blocked",
                    alert="held",
                )
                return None
            if check == "absent":
                _artifact_fail(
                    TaskStatus.FAILED,
                    _gate_reason(
                        "unresolvable_ref",
                        role=contract.role,
                        kind=contract.artifact_kind,
                        task_id=entity_id,
                        offered=parsed.canonical or offered,
                        expected_repo=dispatch_repo,
                    ),
                    stage="failed",
                )
                return None
            return (
                header,
                parsed.canonical or _text_identity(stored_line),
                "artifact ok",
                stored_line,
                shape,
            )

        artifact = None
        contract = role_required_artifact().get(skill) or role_required_artifact().get(
            role or ""
        )
        if result.ok and contract is not None:
            try:
                artifact = await _artifact_verdict(contract)
            except Exception as exc:  # noqa: BLE001 — never leave the task EXECUTING
                # Whatever raised, the agent's deliverable is neither accepted nor
                # judged wrong. BLOCKED, with an alert, so the task does not sit
                # in EXECUTING with no status and an unclosed run session.
                log.error(
                    "[%s] artifact gate raised for %s\n%s",
                    DAEMON_NAME, entity_id, _redact_agent_text(traceback.format_exc()),
                )
                _artifact_fail(
                    TaskStatus.BLOCKED,
                    _gate_reason(
                        "gate_error",
                        role=contract.role,
                        kind=contract.artifact_kind,
                        task_id=entity_id,
                        extra=f"{type(exc).__name__}: {exc}",
                    ),
                    stage="blocked",
                    alert="error",
                )
                return
            if artifact is None:
                return

        if result.ok:
            # A gated role's result is the agent's OWN header line — never a
            # manufactured string. A registry miss (no declared contract, so no
            # deliverable to check) keeps the legacy string verbatim: narrowing
            # completion for a role whose artifact nobody has declared would
            # stall live work.
            base_result = (
                artifact[3]
                if artifact is not None
                else f"{skill} completed (trigger={trigger})"
            )
            pending_result = (
                f"{base_result}; "
                f"run_session={run_session.native_session_id}; "
                "provenance=unverified"
                if run_session
                else base_result
            )
            if run_session:
                set_task_status(
                    entity_id,
                    TaskStatus.VERIFIED,
                    handler=DAEMON_NAME,
                    from_status=TaskStatus.EXECUTING.value,
                    result=pending_result,
                    key_suffix=trigger,
                )
            if run_session and not update_run_session_status(
                run_session, status="completed"
            ):
                reason = (
                    "terminal agent_session state could not be persisted and "
                    "verified"
                )
                _run_stage(
                    "assistant",
                    f"{skill} result withheld: {reason}.",
                    stage="terminal-state-failed",
                )
                set_task_status(
                    entity_id,
                    TaskStatus.VERIFIED,
                    handler=DAEMON_NAME,
                    from_status=TaskStatus.VERIFIED.value,
                    reason=reason,
                    result=pending_result,
                    key_suffix=trigger,
                )
                notifier.send(
                    f"{skill} returned successfully on {entity_id}, but {reason}; "
                    "task held VERIFIED for provenance reconciliation",
                    priority=Priority.BLOCKER,
                    handler=DAEMON_NAME,
                )
                job.failed(
                    f"task {entity_id} → {skill} completion withheld: {reason}"
                )
                return
            done_from = (
                TaskStatus.VERIFIED.value if run_session else TaskStatus.EXECUTING.value
            )
            if artifact is not None:
                header, identity, note, stored_line, shape = artifact
                # `complete_task_with_result` writes `result` before `status`
                # AND reads both back: the exact header line must be the stored
                # result before DONE is written, and the terminal status must
                # read back as done (with that result) before anything below
                # claims the task finished. A 2xx from `/correct` is not that
                # evidence.
                outcome = complete_task_with_result(
                    entity_id, handler=DAEMON_NAME, result=stored_line,
                    fetch_snapshot=fetch_task_snapshot,
                    from_status=done_from, key_suffix=run_key,
                    artifact_identity=identity,
                )
                saved = bool(outcome)
                if not saved:
                    # One more read before writing BLOCKED: the read-back that
                    # failed may have been stale. A task that is truly DONE with
                    # this result is done, and a BLOCKED write must never
                    # overwrite a DONE task.
                    try:
                        live = fetch_task_snapshot(entity_id) or {}
                    except Exception:  # noqa: BLE001 — a failed read changes nothing
                        live = {}
                    if normalize_status(live.get("status")) == TaskStatus.DONE.value:
                        if live.get("result") == stored_line:
                            log.warning(
                                f"[{DAEMON_NAME}] task {entity_id} read back stale "
                                f"at {outcome.stage} but is DONE with the result; "
                                "treating it as saved"
                            )
                            saved = True
                        else:
                            notifier.send(
                                f"{skill} deliverable ACCEPTED on {entity_id}, but the "
                                "task is already DONE with a different result; not "
                                "overwriting it. Check the task by hand.",
                                priority=Priority.BLOCKER,
                                handler=DAEMON_NAME,
                            )
                            job.failed(
                                f"task {entity_id} → {skill} task already DONE with "
                                "a different result"
                            )
                            return
                if not saved:
                    # BLOCKED, not FAILED: the deliverable itself was accepted
                    # (the ref resolved), only its durable record did not hold.
                    # FAILED is the watchdog's retry lane and would re-run the
                    # agent's whole job — a second PR — to repair a bookkeeping
                    # write. BLOCKED waits for operator remediation instead.
                    _artifact_fail(
                        TaskStatus.BLOCKED,
                        _gate_reason(
                            "record_not_saved",
                            role=skill or "unknown",
                            kind=contract.artifact_kind,
                            task_id=entity_id,
                            ref_based=shape == "pr_or_commit",
                            record_value=stored_line,
                            extra=(
                                (f"ref={identity} " if shape == "pr_or_commit" else "")
                                + f"failed_at={outcome.stage} ({outcome.detail})"
                            ),
                        ),
                        stage="blocked",
                        fail_session=False,
                        from_status=done_from,
                        alert="record_not_saved",
                    )
                    return
                _run_stage("assistant", stored_line, stage="done")
                job.finished(
                    f"task {entity_id} dispatched → {skill} "
                    f"(gate: {_gate_label}; {note})"
                )
                completed = True
                return
            _run_stage(
                "assistant", f"{skill} completed (trigger={trigger}).", stage="done"
            )
            set_task_status(
                entity_id,
                TaskStatus.DONE,
                handler=DAEMON_NAME,
                from_status=done_from,
                result=pending_result.replace(
                    "provenance=unverified", "provenance=verified"
                ),
                key_suffix=trigger,
            )
            if correction_lifecycle is not None:
                # A completed non-detached invocation cannot be acknowledged
                # from its earlier EXECUTING state after a failed terminal write.
                saved = fetch_task_snapshot(entity_id) or {}
                completed = (normalize_status(saved.get("status")) == TaskStatus.DONE.value
                             and saved.get("result") == pending_result.replace(
                                 "provenance=unverified", "provenance=verified"))
                if not completed:
                    notifier.send(
                        f"{skill} completion on {entity_id} could not be verified. "
                        "Reconcile current task/admission state before another dispatch.",
                        priority=Priority.BLOCKER, handler=DAEMON_NAME)
                    job.failed(f"task {entity_id} → {skill} completion was not verified")
                    return
            job.finished(f"task {entity_id} dispatched → {skill} (gate: {_gate_label})")
        elif getattr(result, "fly_delivery_status", ""):
            reason = build_delivery.fly_delivery_summary(result, _fly_receipt_key(snapshot, entity_id))
            if result.error and result.error not in reason:
                reason = result.error + "\n" + reason
            _run_stage("assistant", reason, stage="blocked")
            if run_session:
                update_run_session_status(run_session, status="failed")
            set_task_status(
                entity_id, TaskStatus.BLOCKED, handler=DAEMON_NAME,
                from_status=TaskStatus.EXECUTING.value, reason=reason,
                result=reason, key_suffix=trigger,
            )
            try:
                saved = fetch_task_snapshot(entity_id) or {}
                held = (normalize_status(saved.get("status")) == TaskStatus.BLOCKED.value
                        and saved.get("result") == reason)
            except Exception:
                held = False
            notice = reason if held else (
                f"{reason} Task result/status could not be verified; durable Fly receipt "
                "still refuses another delivery. Reconcile the record."
            )
            notifier.send(notice, priority=Priority.OPERATOR_DECISION, handler=DAEMON_NAME)
            job.failed(f"task {entity_id} → {skill} Fly delivery ended")
        elif getattr(result, "fly_role_blocked", False):
            # The Fly role block: nothing ran, here or on Fly, and it has no end
            # time. BLOCKED, not FAILED: the watchdog retries FAILED tasks.
            reason = (
                f"not started: {result.error}. Nothing ran, here or on Fly, and this "
                "task is not retried automatically: lift the block, then dispatch it again"
            )
            _run_stage("assistant", f"{skill}: {reason}", stage="blocked")
            if run_session:
                update_run_session_status(run_session, status="failed")
            set_task_status(
                entity_id, TaskStatus.BLOCKED, handler=DAEMON_NAME,
                from_status=TaskStatus.EXECUTING.value, reason=reason,
                result=reason, key_suffix=trigger,
            )
            notifier.send(
                f"{skill} on {entity_id}: {reason}",
                priority=Priority.OPERATOR_DECISION, handler=DAEMON_NAME,
            )
            job.failed(f"task {entity_id} → {skill} held by the Fly role block")
        elif (getattr(result, "fly_delivery_not_launched", False)
              and getattr(result, "fly_delivery_cleanup", "") in {"released", "not_reserved"}):
            reason = _redact_output_text(build_delivery.fly_prelaunch_failure_summary(result))
            _run_stage("assistant", reason, stage="blocked")
            if run_session:
                update_run_session_status(run_session, status="failed")
            set_task_status(
                entity_id, TaskStatus.BLOCKED, handler=DAEMON_NAME,
                from_status=TaskStatus.EXECUTING.value, reason=reason,
                result=reason, key_suffix=trigger)
            try:
                saved = fetch_task_snapshot(entity_id) or {}
                held = (normalize_status(saved.get("status")) == TaskStatus.BLOCKED.value
                        and saved.get("result") == reason)
            except Exception:
                held = False
            notice = reason if held else (
                "Known no launch; the technical hold could not be read back. "
                "Reconcile current task/admission before any later dispatch.\n" + reason)
            notifier.send(notice, priority=Priority.BLOCKER, handler=DAEMON_NAME)
            job.failed(f"task {entity_id} → {skill} prelaunch technical repair")
        elif getattr(result, "local_launch_refused", False):
            # Cloud-only mode stopped this dispatch: nothing ran. BLOCKED, not
            # FAILED: the watchdog retries FAILED tasks.
            if result.error == _MISSING_DELIVERY_REPOSITORY_REASON:
                reason = result.error
            else:
                reason = (
                    f"not started: {result.error}. Nothing ran, and this task is not "
                    "retried automatically: dispatch it again once it can run on Fly or "
                    "the mode is off (turning it off also restarts the catch-up sweeps)"
                )
            _run_stage("assistant", f"{skill}: {reason}", stage="blocked")
            if run_session:
                update_run_session_status(run_session, status="failed")
            set_task_status(
                entity_id, TaskStatus.BLOCKED, handler=DAEMON_NAME,
                from_status=TaskStatus.EXECUTING.value, reason=reason,
                result=reason, key_suffix=trigger,
            )
            notifier.send(
                f"{skill} on {entity_id}: {reason}",
                priority=Priority.OPERATOR_DECISION, handler=DAEMON_NAME,
            )
            failure = ("names no repository" if result.error == _MISSING_DELIVERY_REPOSITORY_REASON
                       else "refused by cloud-only mode")
            job.failed(f"task {entity_id} → {skill} {failure}")
        elif getattr(result, "remote_outcome_unknown", False):
            # ateles#1456: the remote run may have done its work. BLOCKED, not
            # FAILED: the watchdog retries FAILED tasks and leaves BLOCKED ones
            # to the operator, who must reconcile its effects first.
            reason = (
                f"remote run {result.remote_run_id} has an UNKNOWN outcome (machine "
                f"{result.remote_machine_state or 'unconfirmed'}); reconcile what it did "
                "before re-dispatching — not retried automatically"
            )
            _run_stage("assistant", f"{skill}: {reason}", stage="blocked")
            if run_session:
                update_run_session_status(run_session, status="failed")
            set_task_status(
                entity_id,
                TaskStatus.BLOCKED,
                handler=DAEMON_NAME,
                from_status=TaskStatus.EXECUTING.value,
                reason=reason,
                key_suffix=trigger,
            )
            notifier.send(
                f"{skill} on {entity_id}: {reason}",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
            )
            job.failed(f"task {entity_id} → {skill} outcome unknown: {result.remote_run_id}")
        else:
            reason = result.error or f"rc={result.returncode}"
            _run_stage(
                "assistant",
                f"{skill} failed (trigger={trigger}): {reason}",
                stage="failed",
            )
            if run_session:
                update_run_session_status(run_session, status="failed")
            # FAILED (not BLOCKED): the stall watchdog owns retry-with-backoff
            # and escalation-on-exhaustion out-of-band.
            set_task_status(
                entity_id,
                TaskStatus.FAILED,
                handler=DAEMON_NAME,
                from_status=TaskStatus.EXECUTING.value,
                reason=reason,
                key_suffix=trigger,
            )
            notifier.send(
                f"{skill} failed on {entity_id} ({reason}) — task marked FAILED",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
            job.failed(f"task {entity_id} → {skill} failed: {reason[:60]}")

    if detach_after_accept:
        # Re-checked here with no await since the create_task below, so two
        # dispatches that both passed the early check cannot both detach.
        if entity_id in _detached_runs_in_progress:
            log.info(
                f"[{DAEMON_NAME}] task {entity_id!r} already has a detached run "
                f"in progress (trigger={trigger}) — not starting a second run"
            )
            return None
        task = asyncio.create_task(
            _finish_dispatch(), name=f"apis-dispatch-{entity_id}-{trigger}"
        )
        _detached_runs_in_progress.add(entity_id)
        _background_dispatch_tasks.add(task)
        # Done callbacks run on success, failure and cancellation alike.
        task.add_done_callback(
            lambda _t: _detached_runs_in_progress.discard(entity_id)
        )
        task.add_done_callback(_background_dispatch_done)
        return True if correction_lifecycle is not None else None

    await _finish_dispatch()
    return completed if correction_lifecycle is not None else None


# ── Checkpoint resolution ───────────────────────────────────────────────────


def _record_snapshot(record: dict | None) -> dict | None:
    """Unwrap an entity record without treating a failed read as empty data."""
    if not isinstance(record, dict):
        return None
    snapshot = record.get("snapshot")
    if isinstance(snapshot, dict) and isinstance(snapshot.get("snapshot"), dict):
        return snapshot["snapshot"]
    if isinstance(snapshot, dict):
        return snapshot
    return None


def _release_lifecycle_proven(task_id: str, expected_status: TaskStatus) -> bool:
    """Read back the lifecycle fields that authorize an approved-task spawn."""
    snapshot = fetch_task_snapshot(task_id)
    if snapshot is None:
        return False
    return (
        normalize_status(snapshot.get("status")) == expected_status.value
        and snapshot.get("blocked_reason") == ""
    )


def _checkpoint_denial_marker(checkpoint_id: str) -> Path | None:
    marker, reason = _checkpoint_denial_marker_with_reason(checkpoint_id)
    if marker is None:
        log.critical("[%s] %s", DAEMON_NAME, reason)
    return marker


def _valid_checkpoint_denial_marker(marker: Path) -> bool:
    return _shared_valid_checkpoint_denial_marker(marker)


def _checkpoint_denial_persisted(checkpoint_id: str) -> bool:
    marker = _checkpoint_denial_marker(checkpoint_id)
    return marker is not None and _valid_checkpoint_denial_marker(marker)


def _original_checkpoint_scope_with_reason(
    checkpoint_id: str, checkpoint_record: dict | None = None
) -> tuple[str, str]:
    """The ORIGINAL authenticated effect scope of a checkpoint, read again, and why.

    Every consuming sink asks this itself rather than trusting what its caller
    passed, so an omitted or stale context cannot widen a restrictive scope.
    """
    return checkpoint_effect_scope_with_reason(
        checkpoint_id,
        checkpoint_record if isinstance(checkpoint_record, dict) else None,
        read_authorization=lambda cid, rec: read_authenticated_checkpoint_authorization(
            cid, rec
        ),
        read_observations=lambda cid: fetch_entity_observations_strict(cid),
    )


def _original_checkpoint_scope(
    checkpoint_id: str, checkpoint_record: dict | None = None
) -> str:
    return _original_checkpoint_scope_with_reason(checkpoint_id, checkpoint_record)[0]


# A held checkpoint's own record is exactly the untrusted one, so nothing read
# from it reaches an operator message or a log line unless it is an entity id.
_SAFE_ENTITY_ID = re.compile(r"ent_[0-9a-f]{24}")


def _safe_entity_id(value: object) -> str:
    """The id when it is a well-formed entity id, else ``unknown``."""
    if isinstance(value, str) and _SAFE_ENTITY_ID.fullmatch(value):
        return value
    return "unknown"


_HELD_CAUSES = {
    "authenticated_extension": (
        "it was issued with a restricted scope, so this approve/reject path "
        "cannot act on it"
    ),
    "history_unreadable": (
        "its change history could not be read, so whether it was restricted "
        "cannot be confirmed"
    ),
    "extension_in_history_envelope_changed": (
        "an earlier version of it carried a restriction and it was edited since"
    ),
    "extension_claim_unauthenticated": (
        "its text claims a restriction that could not be authenticated"
    ),
    "record_unavailable": "the checkpoint could not be read",
    "scope_reader_error": "its scope could not be read because the reader failed",
}


def _held_checkpoint_explanation(scope: str, reason: str) -> str:
    """Plain cause and next step for a held checkpoint (never changes a decision)."""
    cause = _HELD_CAUSES.get(reason, "its original scope could not be confirmed")
    reason = reason if reason in _HELD_CAUSES else "unrecognized"
    if scope == "restricted":
        step = (
            "Next step: resolve it through the review path that issued it; do "
            "not approve or reject it here"
        )
    else:
        step = (
            "Next step: re-read or re-file the checkpoint; if it stays held, "
            "escalate to the swarm operator, who owns clearing it"
        )
    return f"{cause} (reason: {reason}). {step}."


def _held_checkpoint_dedupe_key(raw_checkpoint_id: object) -> str:
    """Notifier dedupe key from the RAW id, so two malformed ids stay distinct.

    The message prints the sanitised id (``unknown`` for any malformed one);
    the key must not, or one malformed held checkpoint would hide the rest.
    """
    digest = hashlib.sha256(str(raw_checkpoint_id).encode("utf-8", "replace"))
    return f"{DAEMON_NAME}:held_checkpoint:{digest.hexdigest()[:16]}"


def _notify_held_checkpoint(
    notifier,
    checkpoint_id: str,
    *,
    task_id: str | None,
    scope: str,
    reason: str,
    effect: str,
    decision: str | None = None,
) -> bool:
    """The ONE notice every held outcome sends.  Notice only: no status write."""
    dedupe_key = _held_checkpoint_dedupe_key(checkpoint_id)
    checkpoint_id = _safe_entity_id(checkpoint_id)
    task_id = _safe_entity_id(task_id)
    decision = decision if decision in ("approved", "rejected") else None
    log.warning(
        "[%s] checkpoint %s held (scope=%s, reason=%s): %s not taken",
        DAEMON_NAME,
        checkpoint_id,
        scope,
        reason if reason in _HELD_CAUSES else "unrecognized",
        effect,
    )
    if notifier is None:
        return False
    applied = f"The {decision} decision" if decision else "The requested action"
    try:
        # The notifier's journal-backed dedupe: one notice per held checkpoint
        # until its key is cleared, across poll ticks AND restarts.  The key
        # is marked inside the notifier's send lock, so a send that raises
        # before routing is not recorded as told.
        notifier.send(
            f"Checkpoint {checkpoint_id} (task {task_id}) is held: "
            f"{applied} was NOT applied and nothing was closed, replaced, retired "
            f"or released ({effect}). "
            + _held_checkpoint_explanation(scope, reason),
            priority=Priority.WARN,
            handler=DAEMON_NAME,
            dedupe_key=dedupe_key,
        )
    except Exception:  # noqa: BLE001 - a failed notice never widens scope
        log.exception("[%s] could not send held-checkpoint notice", DAEMON_NAME)
        return False
    return True


def _checkpoint_may_take_ordinary_effects(
    checkpoint_id: str,
    checkpoint_record: dict | None = None,
    *,
    effect: str,
    notifier=None,
    task_id: str | None = None,
    decision: str | None = None,
) -> bool:
    """False, with ONE notice, unless the original scope is ordinary or legacy."""
    scope, reason = _original_checkpoint_scope_with_reason(
        checkpoint_id,
        checkpoint_record
        if isinstance(checkpoint_record, dict)
        else fetch_checkpoint_record(checkpoint_id),
    )
    if checkpoint_scope_permits_ordinary_effects(scope):
        return True
    _notify_held_checkpoint(
        notifier,
        checkpoint_id,
        task_id=task_id,
        scope=scope,
        reason=reason,
        effect=effect,
        decision=decision,
    )
    return False


def _persist_checkpoint_denial(checkpoint_id: str) -> bool:
    """Persist a cross-process replay deny when Neotoma writes both fail."""
    if not _checkpoint_may_take_ordinary_effects(
        checkpoint_id, effect="host denial marker"
    ):
        return False
    marker = _checkpoint_denial_marker(checkpoint_id)
    if marker is None:
        return False
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        parent_mode = os.lstat(marker.parent).st_mode
        if not stat.S_ISDIR(parent_mode) or stat.S_ISLNK(parent_mode):
            log.error("[%s] denial marker root is not a real directory", DAEMON_NAME)
            return False
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(marker, flags, 0o600)
    except FileExistsError:
        return _valid_checkpoint_denial_marker(marker)
    except OSError:
        log.exception(
            "[%s] could not create durable checkpoint denial marker", DAEMON_NAME
        )
        return False
    try:
        os.write(fd, b"denied\n")
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        dir_flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            dir_flags |= os.O_DIRECTORY
        dir_fd = os.open(marker.parent, dir_flags)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        log.exception("[%s] could not fsync denial marker directory", DAEMON_NAME)
        return False
    return _valid_checkpoint_denial_marker(marker)


def _deny_checkpoint_release(
    checkpoint_id: str, *, reason: str, notifier=None, task_id: str | None = None
) -> None:
    """Consume a denied approval with durable cross-process fallbacks."""
    if not _checkpoint_may_take_ordinary_effects(
        checkpoint_id,
        effect="close, fallback stamp or denial marker",
        notifier=notifier,
        task_id=task_id,
    ):
        # A restrictive (or unqualifiable) original scope stays held: no close,
        # no fallback stamp, no host marker.
        return
    if close_checkpoint_without_release(
        checkpoint_id, handler=DAEMON_NAME, reason=reason
    ):
        return

    # If the purpose-built terminal state cannot be proven, consume the replay
    # claim as a last-resort durable deny. This field normally means a dispatch
    # happened, so use it only on terminalization failure and log the degraded
    # representation loudly. If that write also fails, a host-persistent
    # marker blocks this approval across daemon restarts and consumer processes.
    if stamp_checkpoint_dispatched(
        checkpoint_id, handler=DAEMON_NAME, expected_version=None
    ):
        log.error(
            f"[{DAEMON_NAME}] checkpoint {checkpoint_id} denial could not be "
            "terminalized; consumed replay claim as a fail-closed fallback"
        )
    elif _persist_checkpoint_denial(checkpoint_id):
        log.critical(
            f"[{DAEMON_NAME}] checkpoint {checkpoint_id} denial could not be "
            "persisted in Neotoma; wrote a durable host denial marker"
        )
    else:
        raise RuntimeError(
            f"checkpoint {checkpoint_id} denial could not be persisted safely"
        )


def _bound_hold_confidence(authority: dict | None) -> float | None:
    """The hold-time confidence a signed checkpoint authorization carries, if any.

    Only a finite number in 0..1 that the hold marked as an UNSCORED estimate
    counts.  Anything else (an older brief that bound no confidence, a malformed
    value, a bound score the producer marked explicit) returns None and the
    caller recomputes the estimate the hold would have made.
    """
    if (
        not isinstance(authority, dict)
        or authority.get("confidence_unscored") is not True
    ):
        return None
    raw = authority.get("confidence")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        return None
    return value


def _gate_confidence(
    task_snapshot: dict,
    *,
    skill: str | None,
    action_type: str,
    policy,
    bound_confidence: float | None = None,
) -> tuple[float, bool]:
    """The confidence the gate judges a task on, the same way at every site.

    ``dispatch_task`` holds a task on ``_resolve_confidence``: an explicit score
    verbatim, else the mechanical estimate.  Every later site that re-judges the
    task (the release of an approved checkpoint, the currentness check, a
    replacement checkpoint) must read the confidence the same way.  Reading the
    raw field instead returns 0.0 for an unscored task, so the recomputed
    decision differs from the one the operator approved and a high-blast
    approval can never release.

    A task that carries an explicit confidence is always judged on its CURRENT
    value (a score lowered after approval re-gates).  Only a task nobody scored
    may use ``bound_confidence``, the estimate the hold signed into the
    authorization, which also reproduces a producer score the snapshot does not
    carry.  Without a bound value it falls back to the mechanical estimate,
    which is a pure function of the snapshot and the policy and so identical
    for an unchanged task.
    """
    if not _confidence_is_explicit(task_snapshot) and bound_confidence is not None:
        return bound_confidence, True
    normalized = (action_type or "").strip().lower()
    return _resolve_confidence(
        task_snapshot,
        has_owner=bool(skill),
        action_type_recognized=bool(normalized)
        and normalized
        in (policy.low_blast_action_types | policy.high_blast_action_types),
        relationship_count=int(task_snapshot.get("relationship_count", 0) or 0),
    )


def _gate_skill(task_snapshot: dict) -> str | None:
    """The skill a task is judged under after it was held.

    The hold was signed under the policy and action of the skill `dispatch_task`
    resolved, and an approved release goes back through `dispatch_task`, so the
    readings in between must name that same skill. Reading stored tags alone
    judged a task routed only by its words under no skill at all: the policy of
    the agent that would run it did not bind the re-check or the replacement
    checkpoint. A task assigned to the dispatcher names no owner, so its tags and
    words decide here as they do there.
    """
    # DECISION: even an explicit assignee cannot mask unreadable stored tags.
    if _noowner_tags(task_snapshot) is None:
        raise ValueError("stored tags are unreadable; ownership unknown")
    assignee = _deciding_assignee(task_snapshot.get("assigned_to"))
    return assignee or _resolve_skill(_routing_tags(task_snapshot))  # DECISION.


def _task_gate_context(task_snapshot: dict, *, bound_confidence: float | None = None):
    """The skill, action type, live policy and gate decision for a task as it is."""
    skill = _gate_skill(task_snapshot)
    policy = resolve_policy_for_agent(skill)
    action_type = _resolve_gate_action_type(skill or "", task_snapshot, policy).value
    confidence, confidence_unscored = _gate_confidence(
        task_snapshot,
        skill=skill,
        action_type=action_type,
        policy=policy,
        bound_confidence=bound_confidence,
    )
    decision = evaluate_gate(
        confidence=confidence,
        action_type=action_type,
        policy=policy,
        successful_recurrences=_successful_recurrences(task_snapshot),
        confidence_unscored=confidence_unscored,
    )
    return skill, action_type, policy, decision


def _approval_cannot_release(task_snapshot: dict) -> str | None:
    """Why approving a checkpoint for this task could never release it, if so.

    The release handler refuses an operator-only action and a never-tier blast
    radius whatever the approval says.  Returns ``"operator_only"`` (the work is
    reserved to the operator) or ``"unclassified"`` (the action type is not
    classified by the policy, which fails closed to never-tier and needs a
    classification repair), else ``None``.
    """
    _skill, action_type, _policy, decision = _task_gate_context(task_snapshot)
    if action_type == "operator_only":
        return "operator_only"
    if decision.blast_radius == BlastRadius.NEVER:
        return "unclassified"
    return None


def _file_fresh_checkpoint(
    *,
    prior_checkpoint_id: str,
    task_id: str,
    task_snapshot: dict,
    notifier: Notifier | None,
    plan_summary: str | None = None,
    reason: str = "task authorization context changed; fresh approval required",
    context_label: str = "fresh",
) -> str | None:
    """Create a replacement checkpoint under the current live policy.

    ``notifier=None`` files it silently (the bulk re-issue path sends one
    summary instead of one page per task).
    """
    skill, action_type, policy, decision = _task_gate_context(task_snapshot)
    if decision.action == GateAction.AUTO_EXECUTE:
        decision = GateDecision(
            action=GateAction.CHECKPOINT,
            blast_radius=decision.blast_radius,
            confidence=decision.confidence,
            threshold=decision.threshold,
            policy_id=decision.policy_id,
            reason=reason,
            confidence_unscored=decision.confidence_unscored,
        )
    task_record = fetch_task_record(task_id)
    tenant_id = str(fetch_entity_user_id(task_id) or "").strip()
    if task_record is None or not tenant_id:
        log.error(
            f"[{DAEMON_NAME}] cannot create fresh authority for {task_id}: "
            "task revision or tenant provenance is unavailable"
        )
        return None
    context = hashlib.sha256(
        (
            f"{prior_checkpoint_id}\0{action_type or ''}\0{policy.entity_id}\0"
            f"{entity_record_digest(task_record)}\0{execution_policy_revision(policy)}"
        ).encode()
    ).hexdigest()[:20]
    brief_id = write_checkpoint_brief(
        task_entity_id=task_id,
        decision=decision,
        title=str(task_snapshot.get("title") or "Re-approve changed task"),
        plan_summary=plan_summary
        or (
            "The task authorization context changed after the prior approval. "
            f"Current action: {action_type or 'unknown'}. {decision.reason}. "
            f"Confidence drivers: {_confidence_drivers_text(task_snapshot)}"
        ),
        handler=DAEMON_NAME,
        user_id=tenant_id,
        action_type=action_type,
        idempotency_context=f"{context_label}-{context}",
        task_record=task_record,
        policy=policy,
    )
    if brief_id and notifier is not None:
        notifier.send(
            f"Fresh approval required for changed task {task_id}\n  brief={brief_id}",
            priority=Priority.BLOCKER,
            handler=DAEMON_NAME,
        )
    return brief_id


def _require_fresh_release_authority(
    checkpoint_id: str,
    *,
    task_id: str,
    task_snapshot: dict,
    notifier: Notifier,
    reason: str,
) -> str | None:
    """Create replacement authority before retiring the stale approval."""
    # DECISION: a replacement must not be based on guessed routing tags.
    if _noowner_tags(task_snapshot) is None:
        _report_unreadable_noowner_reread(
            task_id, "the task's tags are unreadable", "checkpoint replacement", notifier,
        )
        return None
    if not _checkpoint_may_take_ordinary_effects(
        checkpoint_id,
        effect="ordinary replacement and retirement",
        notifier=notifier,
        task_id=task_id,
    ):
        return None
    replacement_id = _file_fresh_checkpoint(
        prior_checkpoint_id=checkpoint_id,
        task_id=task_id,
        task_snapshot=task_snapshot,
        notifier=notifier,
    )
    if replacement_id == checkpoint_id:
        # Never retire the brief that is itself the replacement: that would
        # leave the task with no resolvable checkpoint at all.
        log.error(
            f"[{DAEMON_NAME}] replacement for checkpoint {checkpoint_id} resolved "
            "to the same entity — not retiring it"
        )
        notifier.send(
            f"Fresh checkpoint for task {task_id} resolved to the checkpoint it "
            "was meant to replace; it was not retired and no work was released",
            priority=Priority.BLOCKER,
            handler=DAEMON_NAME,
        )
        return None
    if not replacement_id:
        notifier.send(
            f"Fresh checkpoint for changed task {task_id} could not be persisted; "
            "retry is required; the prior approval remains retriable and no work "
            "was released",
            priority=Priority.BLOCKER,
            handler=DAEMON_NAME,
        )
        return None
    retired = require_fresh_checkpoint_approval(
        checkpoint_id, handler=DAEMON_NAME, reason=reason
    )
    if not retired and not _persist_checkpoint_denial(checkpoint_id):
        raise RuntimeError(
            f"checkpoint {checkpoint_id} stale authority could not be retired safely"
        )
    return replacement_id


def migrate_checkpoint_authority(
    checkpoint_id: str, *, notifier: Notifier
) -> str | None:
    """Replace one approved unsigned brief with a fresh v2 approval request.

    This is deliberately a migration, not a release: the replacement binds the
    current complete task and policy revisions in an AAuth-backed observation
    and remains awaiting_operator until the operator approves that exact state.
    """
    checkpoint_record = fetch_checkpoint_record(checkpoint_id)
    snapshot = _record_snapshot(checkpoint_record)
    if snapshot is None or read_checkpoint_resolution(snapshot) != "approved":
        log.error(
            "[%s] checkpoint %s is not an approved checkpoint",
            DAEMON_NAME,
            checkpoint_id,
        )
        return None
    if checkpoint_already_dispatched(snapshot) or _checkpoint_denial_persisted(
        checkpoint_id
    ):
        log.error(
            "[%s] checkpoint %s is already consumed",
            DAEMON_NAME,
            checkpoint_id,
        )
        return None
    if not _checkpoint_may_take_ordinary_effects(
        checkpoint_id,
        checkpoint_record,
        effect="legacy migration",
        notifier=notifier,
        task_id=str(snapshot.get("task_entity_id") or "") or None,
    ):
        return None
    if read_authenticated_checkpoint_authorization(checkpoint_id, checkpoint_record):
        log.error(
            "[%s] checkpoint %s already has v2 authority",
            DAEMON_NAME,
            checkpoint_id,
        )
        return None
    task_id = str(snapshot.get("task_entity_id") or "").strip()
    task_record = fetch_task_record(task_id) if task_id else None
    task_snapshot = _record_snapshot(task_record)
    brief_user_id = fetch_entity_user_id(checkpoint_id)
    task_user_id = fetch_entity_user_id(task_id) if task_id else None
    if (
        task_snapshot is None
        or not brief_user_id
        or not task_user_id
        or brief_user_id != task_user_id
    ):
        log.error(
            "[%s] checkpoint %s lacks matching task and tenant provenance",
            DAEMON_NAME,
            checkpoint_id,
        )
        return None
    return _require_fresh_release_authority(
        checkpoint_id,
        task_id=task_id,
        task_snapshot=task_snapshot,
        notifier=notifier,
        reason="legacy approval migrated to v2 authority; fresh approval required",
    )


@dataclasses.dataclass
class ReissueResult:
    task_id: str
    outcome: str
    detail: str = ""
    checkpoint_id: str | None = None
    superseded: list[str] = dataclasses.field(default_factory=list)
    remaining: list[str] = dataclasses.field(default_factory=list)


def _checkpoint_authority_state(checkpoint_id: str, task_record: dict) -> str:
    """Classify a pending brief as ``current``, ``stale`` or ``unreadable``.

    ``current`` means the brief would still be accepted for release as things
    stand: its authenticated envelope binds the task as it is now AND the policy
    and action context as they are now, judged the way release judges them.  A
    task nobody touched can still hold an obsolete brief, because the policy it
    was filed under has since changed.

    ``stale`` is a positive finding: the brief was read and carries no authority
    envelope, or its authenticated envelope does not bind the task and policy as
    they are now.  ``unreadable`` means the checkpoint, its authorization
    observations, or the current policy could not be read at all.  A failed read
    is not evidence that authority is stale (docs/foundation/failure_posture.md),
    so callers must never retire or replace a brief on that basis.
    """
    record = fetch_checkpoint_record(checkpoint_id)
    if record is None:
        return "unreadable"
    snapshot = _record_snapshot(record) or {}
    if not isinstance(snapshot.get("body"), str):
        return "stale"  # a pre-signing brief: it has no envelope to read
    observations = fetch_entity_observations_strict(checkpoint_id)
    if observations is None:
        return "unreadable"
    authority = read_authenticated_checkpoint_authorization(
        checkpoint_id, record, observations=observations
    )
    if not authority:
        return "stale"
    if authority.get("task_revision") != entity_record_digest(task_record):
        return "stale"
    # The task is as it was.  Whether the brief is still current now depends on
    # the policy and action context release would judge it against.
    task_snapshot = _record_snapshot(task_record) or {}
    # DECISION: an unreadable task cannot prove a pending approval current.
    if _noowner_tags(task_snapshot) is None:
        return "unreadable"
    _skill, action_type, policy, decision = _task_gate_context(
        task_snapshot,
        bound_confidence=_bound_hold_confidence(authority),
    )
    if not policy.loaded:
        return "unreadable"
    bound = (
        authority.get("task_entity_id") == task_record.get("entity_id")
        and authority.get("task_observation_count")
        == task_record.get("observation_count")
        and authority.get("task_last_observation_at")
        == task_record.get("last_observation_at")
        and str(authority.get("action_type") or "").strip().lower() == action_type
        and authority.get("policy_entity_id") == policy.entity_id
        and authority.get("policy_revision") == execution_policy_revision(policy)
        and _decision_consistent_with_approval(
            decision,
            gate_action=str(authority.get("gate_action") or ""),
            blast_radius=str(authority.get("blast_radius") or ""),
        )
    )
    return "current" if bound else "stale"


_BLOCKER_OUTCOMES = {
    "operator_only": "needs_operator",
    "unclassified": "needs_classification",
}
_OUTCOME_ON_THE_TASK = (
    "set the task's status in Neotoma to done (or cancelled if you drop it); "
    "no checkpoint action records that outcome. "
    "Rejecting is not a way to close the work: rejecting declines the task."
)
_BLOCKER_SUMMARIES = {
    "operator_only": (
        "Operator action needed: this task is reserved to the operator, so "
        "approving this checkpoint will NOT release it to an agent; approving "
        "only closes the checkpoint and leaves the task as it is. Do the work "
        "yourself, then " + _OUTCOME_ON_THE_TASK
    ),
    "unclassified": (
        "Classification repair needed: this task's action type is not "
        "classified by the execution policy, so it is treated as never "
        "auto-executable and approving this checkpoint will NOT release it to "
        "an agent; approving only closes the checkpoint and leaves the task as "
        "it is. Add the classification (or correct the task's action type), "
        "then re-run recovery, which replaces this checkpoint with one that "
        "reflects the current policy. If you do the work yourself instead, "
        + _OUTCOME_ON_THE_TASK
    ),
}


def _checkpoint_created_at(item: dict) -> datetime | None:
    """A brief's creation time as an aware UTC datetime; ``None`` when unknown.

    Only an ISO 8601 stamp that carries an offset (``Z`` accepted) is a known
    time.  A missing, unparseable or naive stamp gives ``None``: its place in
    the order is unknown, never guessed from string comparison.
    """
    raw = item.get("created_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        return None
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        return None
    return stamp.astimezone(timezone.utc)


# Every status a checkpoint_brief is written with or read as, normalized
# (stripped, lower case).  A status outside this set is unrecognized: it is not
# evidence either way about whether a hold was retired.
_RECOGNIZED_CHECKPOINT_STATUSES = frozenset(
    {
        CHECKPOINT_AWAITING_OPERATOR,
        CHECKPOINT_SUPERSEDED,
        CHECKPOINT_APPROVED_NO_RELEASE,
        CHECKPOINT_REQUIRES_FRESH_APPROVAL,
    }
    | CHECKPOINT_APPROVED_STATES
    | CHECKPOINT_REJECTED_STATES
)


def _malformed_checkpoint_row(item: object, task_id: str) -> bool:
    """True when a checkpoint row cannot carry evidence about retirement.

    A row is malformed when it is not a record, has no string ``entity_id``,
    has no snapshot, names a task other than ``task_id`` (the read filters on
    the task, so a foreign row means the listing cannot be trusted), or has a
    status that is not a string or not one of the recognized checkpoint
    statuses.  A present but unrecognized value is unknown, never evidence.
    """
    if not isinstance(item, dict):
        return True
    checkpoint_id = item.get("entity_id")
    if not isinstance(checkpoint_id, str) or not checkpoint_id.strip():
        return True
    snapshot = _record_snapshot(item)
    if snapshot is None:
        return True
    linked_task = snapshot.get("task_entity_id")
    if not isinstance(linked_task, str) or linked_task.strip() != task_id:
        return True
    status = snapshot.get("status")
    if not isinstance(status, str):
        return True
    return status.strip().lower() not in _RECOGNIZED_CHECKPOINT_STATUSES


def _newest_checkpoint_superseded(
    checkpoints: list[dict],
) -> tuple[str, str | None]:
    """Whether the task's newest checkpoint was superseded on purpose.

    Returns ``("retired", id)`` when the newest brief is ``superseded``,
    ``("not_retired", None)`` when it is not (or there are no briefs), and
    ``("unknown", None)`` when retirement cannot be decided.

    A hold retired on purpose with ``supersede_checkpoint`` leaves its newest
    brief at ``superseded``.  Newest is judged by creation time, compared as
    UTC datetimes parsed from ISO 8601 stamps with an offset.  When any stamp
    is missing, unparseable or naive, or the newest time is shared by briefs
    of different status, the order is unknown: if any brief is superseded the
    result is ``unknown`` (fail closed, nothing is refiled); if none is, there
    is no retirement evidence and the result is ``not_retired``.  Callers must
    reject malformed rows (``_malformed_checkpoint_row``) before calling.
    """
    if not checkpoints:
        return ("not_retired", None)

    def _status(item: dict) -> str:
        return str((_record_snapshot(item) or {}).get("status") or "").strip().lower()

    any_superseded = any(_status(c) == CHECKPOINT_SUPERSEDED for c in checkpoints)
    if not any_superseded:
        return ("not_retired", None)
    stamped = [(_checkpoint_created_at(c), c) for c in checkpoints]
    if any(stamp is None for stamp, _ in stamped):
        return ("unknown", None)
    newest_at = max(stamp for stamp, _ in stamped)
    newest = [c for stamp, c in stamped if stamp == newest_at]
    newest_statuses = {_status(c) for c in newest}
    if len(newest_statuses) > 1:
        return ("unknown", None)
    if newest_statuses == {CHECKPOINT_SUPERSEDED}:
        return ("retired", str(max(str(c["entity_id"]) for c in newest)))
    return ("not_retired", None)


def _classify_checkpoints_for_hold(
    checkpoints: list[dict], task_record: dict, *, hold_time: datetime | None = None,
    hold_observation_id: str | None = None,
) -> tuple[list[dict], list[dict], list[dict], bool]:
    """Partition pending, answered and superseded briefs for a held task.

    The explicit reissue path passes no hold time and retains its historical
    semantics. Automatic recovery requires a brief to bind the current task
    revision or to have been created since the hold. Unknown provenance denies
    automatic recovery rather than treating an answer as absent.
    """
    pending: list[dict] = []
    answered: list[dict] = []
    superseded: list[dict] = []
    unknown = False
    revision = entity_record_digest(task_record) if hold_time is not None else None
    exact_hold_time: datetime | None = None
    hold_time_read = False
    for row in checkpoints:
        status = str((_record_snapshot(row) or {}).get("status") or "").strip().lower()
        if status == CHECKPOINT_AWAITING_OPERATOR:
            pending.append(row)
        elif status == CHECKPOINT_SUPERSEDED:
            superseded.append(row)
        else:
            if hold_time is None:
                answered.append(row)
                continue
            created_at = _checkpoint_created_at(row)
            if created_at is not None and created_at >= hold_time:
                answered.append(row)
                continue
            authority = read_authenticated_checkpoint_authorization(row["entity_id"], row)
            if authority and authority.get("task_revision") == revision:
                answered.append(row)
            elif created_at is None:
                unknown = True
            else:
                # last_observation_at is a safe age floor, but another task
                # observation can follow the hold and its answer. Resolve the
                # hold observation itself before calling an older answer stale.
                if not hold_time_read:
                    hold_time_read = True
                    observations = fetch_entity_observations_strict(task_record["entity_id"])
                    hold_observation = next(
                        (item for item in observations or []
                         if item.get("id") == hold_observation_id), None
                    )
                    if hold_observation is not None:
                        for field in ("ingested_at", "observed_at", "created_at"):
                            exact_hold_time = _checkpoint_created_at(
                                {"created_at": hold_observation.get(field)}
                            )
                            if exact_hold_time is not None:
                                break
                if exact_hold_time is None:
                    unknown = True
                elif created_at >= exact_hold_time:
                    answered.append(row)
    return pending, answered, superseded, unknown


def reissue_held_task_checkpoint(
    task_id: str, *, apply: bool, keep_retired: bool = False
) -> ReissueResult:
    """Give one still-held task a fresh, signed, resolvable checkpoint.

    The recovery for tasks that were left at ``awaiting_approval`` with no
    checkpoint the operator can act on: either none was ever persisted (the
    signed write was refused), or only a pre-signing one exists, which carries
    no authority envelope so ``resolve_checkpoint`` can never resolve it.

    Outcomes (the CLI exits non-zero for ``failed`` and ``incomplete``):
      * ``skipped`` - confirmed nothing to do: the task is not held, or it
        already has exactly one checkpoint that release would still accept (it
        binds the task, policy and action as they are now) and no stale pending
        one;
      * ``would_reissue`` / ``would_retire`` - dry run, nothing written;
      * ``reissued`` - a replacement persisted and proved, stale briefs retired;
      * ``retired_stale`` - a resolvable checkpoint already existed; stale
        pending briefs were retired (the retry that finishes a partial run);
      * ``needs_operator`` / ``needs_classification`` - the task now has its
        resolvable checkpoint, but approving it can never release the task
        (an operator-only action, or an action type the policy does not
        classify), so the checkpoint says so instead of inviting approval;
      * ``incomplete`` - a replacement exists but a step after it did not
        complete (a stale brief could not be retired, or the verification read
        after the replacement failed); ``checkpoint_id`` is the replacement,
        ``remaining`` the briefs still pending; rerun to finish;
      * ``failed`` - a read or the replacement write failed: the task could not
        be assessed or fixed.  A checkpoint or authorization read that fails is
        reported here and never treated as proof a brief is stale.

    With ``keep_retired`` (a blanket run that did not name the task):
      * ``retired`` - the task has no live checkpoint and its newest one was
        superseded on purpose; it is not refiled, so a clean-up stays done.
        ``checkpoint_id`` is that superseded checkpoint.  Naming the task
        (``keep_retired=False``) refiles it as before;
      * ``unknown`` - whether the hold was retired cannot be decided, so
        nothing is filed: the checkpoints could not be read (they are read
        strictly), a row is malformed (not a record, no ``entity_id``, a
        status that is missing, not a string or not a recognized checkpoint
        status, or a ``task_entity_id`` naming another task), or a checkpoint was superseded but the order is unknown (a
        creation time is missing, unparseable or has no offset, or the newest
        time is shared).  With no superseded checkpoint there is no retirement
        evidence and the task is refiled as before.

    Guarantees, each pinned by a test:
      * only a task at ``awaiting_approval`` right now is touched, so a done,
        declined, superseded, blocked, or running task is never re-issued;
      * idempotent: one resolvable checkpoint per task and policy state; a rerun
        reuses the proven replacement and only finishes retirement.  A policy
        repair alone (task untouched) makes the earlier checkpoint obsolete, so
        the rerun replaces it, retiring the old one only once the new one is
        proven;
      * fail closed: the replacement must persist and read back with its
        authenticated envelope before anything old is retired, the replacement
        is never retired, nothing is retired on an unreadable record, and
        nothing here releases or dispatches the task;
      * ``apply=False`` writes nothing.
    """
    record = fetch_task_record(task_id)
    snapshot = _record_snapshot(record)
    if record is None or snapshot is None:
        return ReissueResult(task_id, "failed", "task could not be read")
    status = normalize_status(snapshot.get("status"))
    if status != TaskStatus.AWAITING_APPROVAL.value:
        return ReissueResult(task_id, "skipped", f"not held (status={status or 'unset'})")
    # DECISION: do not retire or replace a brief when stored tags are unknown.
    if _noowner_tags(snapshot) is None:
        return ReissueResult(task_id, "failed", "task ownership unknown: tags unreadable")

    # A blanket run decides "retired or lost" from these rows, so it reads them
    # strictly: a malformed row fails the whole read instead of vanishing.
    existing = (
        checkpoints_for_task(task_id, strict=True)
        if keep_retired
        else checkpoints_for_task(task_id)
    )
    if existing is None:
        if keep_retired:
            # A failed read is never "no checkpoint": a retired hold would be
            # refiled.  Report it as unknown and file nothing.
            return ReissueResult(
                task_id,
                "unknown",
                "checkpoint list could not be read; whether the hold was "
                "retired is unknown, nothing was filed",
            )
        return ReissueResult(task_id, "failed", "checkpoint list could not be read")
    if keep_retired and any(
        _malformed_checkpoint_row(item, task_id) for item in existing
    ):
        # A row with no id, an unrecognized status or a foreign task link could
        # hide the superseded newest brief; counting it could refile a retired
        # hold.
        return ReissueResult(
            task_id,
            "unknown",
            "checkpoint list holds a malformed row (not a record, no id, a "
            "missing or unrecognized status, or a different task); whether the "
            "hold was retired is unknown, nothing was filed",
        )
    _pending_rows, answered_rows, _superseded_rows, _unknown_answer = (
        _classify_checkpoints_for_hold(existing, record)
    )
    approved_unreleased = {
        row.get("entity_id") for row in answered_rows
        if isinstance(row, dict) and row.get("entity_id")
        and read_checkpoint_resolution(_record_snapshot(row) or {}) == "approved"
        and not checkpoint_already_dispatched(_record_snapshot(row) or {})
    }
    current_id: str | None = None
    stale_pending: list[str] = []
    restricted_pending: list[tuple[str, str]] = []
    unknown_pending: list[tuple[str, str]] = []
    for item in existing:
        checkpoint_id = str(item.get("entity_id") or "")
        item_snapshot = _record_snapshot(item) or {}
        item_status = str(item_snapshot.get("status") or "").strip().lower()
        if not checkpoint_id:
            continue
        if item_status == CHECKPOINT_AWAITING_OPERATOR:
            scope, scope_reason = _original_checkpoint_scope_with_reason(
                checkpoint_id, item
            )
            if scope == "unknown":
                # Never replaced, retired or counted as authority; reported
                # separately so a separate ordinary checkpoint is not blocked.
                unknown_pending.append((checkpoint_id, scope_reason))
                continue
            if scope == "restricted":
                # Its original restrictive scope is preserved: never replaced
                # or retired as "stale", and never counted as ordinary authority.
                restricted_pending.append((checkpoint_id, scope_reason))
                continue
        if checkpoint_id in approved_unreleased:
            return ReissueResult(
                task_id,
                "skipped",
                f"approved checkpoint {checkpoint_id} is awaiting release",
            )
        if item_status != CHECKPOINT_AWAITING_OPERATOR:
            continue
        state = _checkpoint_authority_state(checkpoint_id, record)
        if state == "unreadable":
            # Nothing is created or retired on an unreadable record.
            return ReissueResult(
                task_id,
                "failed",
                f"checkpoint {checkpoint_id} or its authorization could not be "
                "read; nothing was replaced or retired",
                remaining=[checkpoint_id],
            )
        if state == "current" and current_id is None:
            current_id = checkpoint_id
        else:
            stale_pending.append(checkpoint_id)

    if keep_retired and current_id is None:
        retirement, retired_id = _newest_checkpoint_superseded(existing)
        if retirement == "unknown":
            return ReissueResult(
                task_id,
                "unknown",
                "a checkpoint was superseded but the order of the checkpoints "
                "is unknown (a creation time is missing, unparseable, has no "
                "offset, or is shared); whether the hold was retired is "
                "unknown, nothing was filed",
            )
        if retirement == "retired":
            return ReissueResult(
                task_id,
                "retired",
                f"newest checkpoint {retired_id} was superseded on purpose; "
                "not refiled (name the task with --task to refile it)",
                checkpoint_id=retired_id,
            )

    held_notes = [
        f"checkpoint {_safe_entity_id(held_id)} is held ({scope_name}): "
        + _held_checkpoint_explanation(scope_name, held_reason)
        for scope_name, group in (
            ("restricted", restricted_pending),
            ("unknown", unknown_pending),
        )
        for held_id, held_reason in group
    ]
    held_note = " ".join(held_notes)

    def _noted(detail: str) -> str:
        return " ".join(part for part in (detail, held_note) if part)

    if unknown_pending and current_id is None:
        # An unqualified checkpoint may be a restricted one: filing an ordinary
        # replacement beside it could widen its scope, so nothing is filed or
        # retired until it is cleared.  A separate ordinary checkpoint that is
        # already current is untouched by this and proceeds below.
        return ReissueResult(
            task_id,
            "failed",
            "no ordinary checkpoint exists and a held one could not be "
            "qualified; nothing was replaced or retired. " + held_note,
            remaining=[held_id for held_id, _ in unknown_pending],
        )
    if restricted_pending and current_id is None:
        return ReissueResult(
            task_id,
            "skipped",
            "no ordinary replacement was filed; " + held_note,
            checkpoint_id=restricted_pending[0][0],
        )

    blocker = _approval_cannot_release(snapshot)
    blocker_outcome = _BLOCKER_OUTCOMES.get(blocker or "")

    if current_id and not stale_pending:
        if blocker_outcome:
            return ReissueResult(
                task_id,
                blocker_outcome,
                _BLOCKER_SUMMARIES[blocker],
                checkpoint_id=current_id,
            )
        return ReissueResult(
            task_id,
            "skipped",
            _noted(f"already has a resolvable checkpoint {current_id}"),
            checkpoint_id=current_id,
        )

    if not apply:
        if current_id:
            return ReissueResult(
                task_id,
                "would_retire",
                f"resolvable checkpoint {current_id} exists; would retire "
                f"{len(stale_pending)} stale pending",
                checkpoint_id=current_id,
                remaining=stale_pending,
            )
        return ReissueResult(
            task_id,
            "would_reissue",
            "no resolvable checkpoint"
            + (
                f"; would retire {len(stale_pending)} obsolete pending"
                if stale_pending
                else ""
            )
            + (f"; {_BLOCKER_SUMMARIES[blocker]}" if blocker else ""),
            remaining=stale_pending,
        )

    reissued = current_id is None
    if reissued:
        replacement_id = _file_fresh_checkpoint(
            prior_checkpoint_id="reissue",
            task_id=task_id,
            task_snapshot=snapshot,
            notifier=None,
            plan_summary=(
                _BLOCKER_SUMMARIES[blocker]
                if blocker
                else (
                    "Re-issued: this task was held at the gate without a "
                    "checkpoint the operator could resolve. Approval releases "
                    "the task as it stands now; the original gate reason is "
                    "repeated below. Rejecting this checkpoint declines the task."
                )
            ),
            reason="re-issued checkpoint; operator approval required",
            context_label="reissue",
        )
        if not replacement_id:
            return ReissueResult(
                task_id,
                "failed",
                "replacement checkpoint did not persist and prove",
                remaining=stale_pending,
            )
        current_id = replacement_id
        # The replacement is proven. Re-read the task to confirm it is still
        # held. A failed read is not "the task moved on": report it as
        # incomplete verification and leave the stale briefs pending, so a rerun
        # (which reuses this replacement) finishes the job.
        after_record = fetch_task_record(task_id)
        after = _record_snapshot(after_record)
        if after is None:
            return ReissueResult(
                task_id,
                "incomplete",
                "replacement persisted, but the task could not be re-read to "
                "verify it is still held; retirement is pending, rerun to finish",
                checkpoint_id=current_id,
                remaining=stale_pending,
            )
        if normalize_status(after.get("status")) != TaskStatus.AWAITING_APPROVAL.value:
            return ReissueResult(
                task_id,
                "skipped",
                "task left awaiting_approval during re-issue",
                checkpoint_id=current_id,
            )
    retired: list[str] = []
    remaining: list[str] = []
    for checkpoint_id in stale_pending:
        # Never retire the checkpoint that is the task's resolvable authority,
        # even if the record hands the same id back under another name.
        if checkpoint_id == current_id:
            continue
        if supersede_checkpoint(
            checkpoint_id,
            handler=DAEMON_NAME,
            reason=f"replaced by signed checkpoint {current_id}",
        ):
            retired.append(checkpoint_id)
        else:
            remaining.append(checkpoint_id)
    if remaining:
        return ReissueResult(
            task_id,
            "incomplete",
            f"{len(remaining)} stale pending brief(s) could not be retired; rerun to finish",
            checkpoint_id=current_id,
            superseded=retired,
            remaining=remaining,
        )
    if blocker_outcome:
        return ReissueResult(
            task_id,
            blocker_outcome,
            _BLOCKER_SUMMARIES[blocker],
            checkpoint_id=current_id,
            superseded=retired,
        )
    return ReissueResult(
        task_id,
        "reissued" if reissued else "retired_stale",
        _noted(""),
        checkpoint_id=current_id,
        superseded=retired,
    )


def iter_held_task_ids(*, limit: int | None = None):
    """Yield the id of every task at ``awaiting_approval``, paging to the end.

    The whole list is read before the first id is yielded, so recovering one
    task cannot shift the pages still to be read.  Raises ``RuntimeError`` on a
    failed page: a truncated enumeration read as complete would report a partial
    recovery as a whole one.
    """
    if limit is not None and limit < 1:
        raise ValueError("limit must be a positive integer")
    held = query_all_entities(
        "task",
        snapshot_filters={
            "status": {"op": "eq", "value": TaskStatus.AWAITING_APPROVAL.value}
        },
        limit=limit,
    )
    if held is None:
        raise RuntimeError("could not read the held-task list from Neotoma")
    for item in held:
        task_id = str(item.get("entity_id") or "")
        if task_id:
            yield task_id


HELD_CHECKPOINT_SWEEP_INTERVAL_SECONDS = 600
HELD_CHECKPOINT_SWEEP_WINDOW_DAYS = 7
HELD_CHECKPOINT_SWEEP_PAGE_SIZE = 20
HELD_CHECKPOINT_SWEEP_BUDGET_SECONDS = 45
HELD_CHECKPOINT_SWEEP_SAFETY_MARGIN_SECONDS = 60
HELD_CHECKPOINT_WRITE_RETRY_BUDGET_SECONDS = (
    CHECKPOINT_WRITE_ATTEMPT_TIMEOUT_SECONDS * (len(RETRY_PAUSES_SECONDS) + 1)
    + sum(RETRY_PAUSES_SECONDS)
)
HELD_CHECKPOINT_SWEEP_MIN_AGE_SECONDS = max(
    120,
    GATE_HOLD_PROOF_SECONDS + HELD_CHECKPOINT_WRITE_RETRY_BUDGET_SECONDS
    + HELD_CHECKPOINT_SWEEP_SAFETY_MARGIN_SECONDS,
)
_held_checkpoint_sweep_offset = 0
_held_checkpoint_unreconstructable_warned: dict[tuple[str, str], None] = {}
HELD_CHECKPOINT_WARNING_CACHE_LIMIT = 1024


def _reconcile_missing_checkpoint(
    task_id: str, *, apply: bool, now: datetime | None = None,
    skip_reasons: dict[str, int] | None = None,
) -> str:
    """Recover one gate hold only when its present lifecycle decision is provable."""
    def unknown(reason: str) -> str:
        if skip_reasons is not None:
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
        return "unreconstructable"

    if _gate_hold_is_in_flight(task_id):
        return "skipped_in_flight"
    first = fetch_task_record(task_id)
    snapshot = _record_snapshot(first)
    if snapshot is None:
        return unknown("task_snapshot_unreadable")
    if normalize_status(snapshot.get("status")) != TaskStatus.AWAITING_APPROVAL.value:
        return "skipped_by_reason"
    # last_observation_at is at or after the hold observation. A later task
    # update can only delay recovery, never make a fresh hold look old.
    observed_at = first.get("last_observation_at")
    if not isinstance(observed_at, str):
        return unknown("hold_time_missing")
    try:
        hold_time = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    except ValueError:
        return unknown("hold_time_invalid")
    if hold_time.tzinfo is None:
        return unknown("hold_time_invalid")
    if ((now or datetime.now(timezone.utc)) - hold_time).total_seconds() < HELD_CHECKPOINT_SWEEP_MIN_AGE_SECONDS:
        return "skipped_fresh"
    existing = checkpoints_for_task(task_id, strict=True)
    if existing is None or any(_malformed_checkpoint_row(row, task_id) for row in existing):
        return unknown("checkpoint_collection_unreadable")
    pending, answered, _superseded, unknown_answer = _classify_checkpoints_for_hold(
        existing, first, hold_time=hold_time.astimezone(timezone.utc),
        hold_observation_id=(first.get("provenance") or {}).get("blocked_reason"),
    )
    if unknown_answer:
        return unknown("checkpoint_answer_unknown")
    if pending:
        if any(_checkpoint_authority_state(row["entity_id"], first) == "current" for row in pending):
            return "held_with_checkpoint"
        return unknown("pending_checkpoint_authority_unknown")
    if answered:
        return "skipped_by_reason"
    reason = snapshot.get("blocked_reason")
    observation_id = (first.get("provenance") or {}).get("blocked_reason")
    if not isinstance(reason, str) or not reason or not isinstance(observation_id, str) or not observation_id:
        return unknown("hold_observation_missing")
    # DECISION: an unreadable held task cannot reconstruct its gate context.
    if _noowner_tags(snapshot) is None:
        return unknown("task_tags_unreadable")
    skill, action_type, policy, decision = _task_gate_context(snapshot)
    action_resolution = _resolve_gate_action_type(skill or "", snapshot, policy)
    if action_resolution.note and decision.action != GateAction.AUTO_EXECUTE:
        decision = dataclasses.replace(
            decision, reason=f"{decision.reason}; {action_resolution.note}"
        )
    # The reason is the lifecycle marker left by the original gate write.
    # A producer score that was not persisted, an altered policy, or another
    # kind of hold cannot be reconstructed from this record and is reported.
    if (
        not policy.loaded
        or decision.action == GateAction.AUTO_EXECUTE
        or decision.reason != reason
    ):
        return "skipped_by_reason" if policy.loaded and decision.reason != reason else unknown("gate_context_unavailable")
    # A producer score used only in the dispatch process is absent from the
    # held task. Its numeric value cannot be recovered from a generic reason.
    # The explicit "not scored" reason is the one case that proves the gate
    # used the deterministic mechanical estimate instead.
    if not _confidence_is_explicit(snapshot) and not reason.startswith("not scored by a producer"):
        return unknown("producer_confidence_unavailable")
    if not apply:
        return "candidate"

    if _gate_hold_is_in_flight(task_id):
        return "skipped_in_flight"
    tenant_id = str(fetch_entity_user_id(task_id) or "").strip()
    if not tenant_id:
        return unknown("tenant_unavailable")
    # A desk may cancel or release this task while the checkpoint listing is
    # being read. Bind the signed brief to a fresh, still-held task revision.
    current = fetch_task_record(task_id)
    current_snapshot = _record_snapshot(current)
    if (
        current_snapshot is None
        or normalize_status(current_snapshot.get("status")) != TaskStatus.AWAITING_APPROVAL.value
        or current_snapshot.get("blocked_reason") != reason
        or (current.get("provenance") or {}).get("blocked_reason") != observation_id
        or entity_record_digest(current) != entity_record_digest(first)
    ):
        return "skipped_by_reason"
    if _gate_hold_is_in_flight(task_id):
        return "skipped_in_flight"
    # An answer may land while the task revision is being re-read. Never
    # restore a resolved checkpoint from a stale listing.
    refreshed = checkpoints_for_task(task_id, strict=True)
    if refreshed is None or any(_malformed_checkpoint_row(row, task_id) for row in refreshed):
        return unknown("checkpoint_collection_unreadable")
    refreshed_pending, refreshed_answered, _, refreshed_unknown = _classify_checkpoints_for_hold(
        refreshed, current, hold_time=hold_time.astimezone(timezone.utc),
        hold_observation_id=observation_id,
    )
    if refreshed_pending or refreshed_answered or refreshed_unknown:
        return "skipped_by_reason" if not refreshed_unknown else unknown("checkpoint_answer_unknown")
    held_title, summary, alternatives = _gate_hold_write_details(
        current_snapshot, skill, action_type, decision
    )
    brief_id = write_checkpoint_brief(
        task_entity_id=task_id,
        decision=decision,
        title=held_title,
        plan_summary=summary,
        handler=DAEMON_NAME,
        user_id=tenant_id,
        action_type=action_type,
        idempotency_context=f"hold-{observation_id}",
        task_record=current,
        policy=policy,
        alternatives=alternatives,
    )
    if not brief_id:
        return unknown("checkpoint_write_unproven")
    readback = fetch_checkpoint_record(brief_id)
    after_task = fetch_task_record(task_id)
    if (
        readback is None
        or (_record_snapshot(readback) or {}).get("task_entity_id") != task_id
        or after_task is None
        or normalize_status((_record_snapshot(after_task) or {}).get("status"))
        != TaskStatus.AWAITING_APPROVAL.value
        or _checkpoint_authority_state(brief_id, after_task) != "current"
    ):
        return unknown("checkpoint_readback_unproven")
    return "raised"


def sweep_missing_gate_checkpoints(
    *, apply: bool = False, offset: int = 0, clock=time.monotonic,
    now=lambda: datetime.now(timezone.utc),
    candidates: list[dict[str, str]] | None = None,
    skip_reasons: dict[str, int] | None = None,
) -> tuple[dict[str, int], int]:
    """One bounded page of recent held tasks; return counts and next offset."""
    counts = {key: 0 for key in (
        "scanned", "held_with_checkpoint", "candidates", "raised",
        "skipped_by_reason", "skipped_in_flight", "skipped_fresh",
        "unreconstructable", "candidate",
    )}
    deadline = clock() + HELD_CHECKPOINT_SWEEP_BUDGET_SECONDS
    since = (now() - timedelta(days=HELD_CHECKPOINT_SWEEP_WINDOW_DAYS)).isoformat()
    page = query_entities(
        "task",
        snapshot_filters={"status": {"op": "eq", "value": TaskStatus.AWAITING_APPROVAL.value}},
        updated_since=since,
        offset=offset,
        limit=HELD_CHECKPOINT_SWEEP_PAGE_SIZE,
    )
    if page is None or not isinstance(page.get("entities"), list):
        counts["unreconstructable"] += 1
        if skip_reasons is not None:
            skip_reasons["task_page_unreadable"] = skip_reasons.get("task_page_unreadable", 0) + 1
        return counts, offset
    rows = page["entities"]
    total = page.get("total")
    if isinstance(total, int) and not isinstance(total, bool) and total <= offset and not rows:
        return counts, 0
    if (
        not isinstance(total, int) or isinstance(total, bool) or total < offset + len(rows)
        or (not rows and offset < total)
        or any(not isinstance(row, dict) or not isinstance(row.get("entity_id"), str) for row in rows)
        or ("has_more" in page and page["has_more"] != (offset + len(rows) < total))
    ):
        counts["unreconstructable"] += 1
        if skip_reasons is not None:
            skip_reasons["task_page_incomplete_or_malformed"] = skip_reasons.get("task_page_incomplete_or_malformed", 0) + 1
        return counts, offset
    for row in rows:
        if clock() >= deadline:
            break
        counts["scanned"] += 1
        task_id = row.get("entity_id") if isinstance(row, dict) else None
        if not isinstance(task_id, str) or not task_id:
            counts["unreconstructable"] += 1
            if skip_reasons is not None:
                skip_reasons["task_id_missing"] = skip_reasons.get("task_id_missing", 0) + 1
            continue
        try:
            outcome = _reconcile_missing_checkpoint(
                task_id, apply=apply, now=now(), skip_reasons=skip_reasons
            )
        except Exception as exc:  # noqa: BLE001 — one task cannot stop recovery
            log.debug("[%s] held-checkpoint sweep read failed for %s: %s", DAEMON_NAME, task_id, type(exc).__name__)
            outcome = "unreconstructable"
            if skip_reasons is not None:
                skip_reasons["task_reconciliation_error"] = skip_reasons.get("task_reconciliation_error", 0) + 1
        counts[outcome] += 1
        if outcome.startswith("skipped_") and skip_reasons is not None:
            skip_reasons[outcome] = skip_reasons.get(outcome, 0) + 1
        if outcome == "unreconstructable":
            try:
                current_record = fetch_task_record(task_id)
            except Exception:  # noqa: BLE001 — reporting cannot abort the page
                current_record = None
            hold_observation = str(((current_record or {}).get("provenance") or {}).get("blocked_reason") or "")
            warning_key = (task_id, hold_observation)
            if warning_key not in _held_checkpoint_unreconstructable_warned:
                if len(_held_checkpoint_unreconstructable_warned) >= HELD_CHECKPOINT_WARNING_CACHE_LIMIT:
                    _held_checkpoint_unreconstructable_warned.pop(next(iter(_held_checkpoint_unreconstructable_warned)))
                _held_checkpoint_unreconstructable_warned[warning_key] = None
                log.warning("[%s] held-checkpoint sweep cannot reconstruct task %s hold %s", DAEMON_NAME, task_id, hold_observation or "unknown")
            else:
                log.debug("[%s] held-checkpoint sweep still cannot reconstruct task %s hold %s", DAEMON_NAME, task_id, hold_observation or "unknown")
        if outcome in ("candidate", "raised"):
            counts["candidates"] += 1
            if candidates is not None:
                candidates.append({
                    "task_id": task_id,
                    "action": "would_raise_checkpoint" if outcome == "candidate" else "raised_checkpoint",
                })
    next_offset = offset + counts["scanned"]
    if counts["scanned"] == len(rows) and next_offset >= total:
        next_offset = 0
    return counts, next_offset


def _decision_consistent_with_approval(
    current_decision: GateDecision, *, gate_action: str, blast_radius: str
) -> bool:
    """Whether the gate's decision NOW is compatible with an approved checkpoint.

    Blast radius must match exactly, and so must a checkpoint-requiring action.
    One case also matches: the gate now permits automatic execution of an action
    whose approval was requested.  That happens by construction when a
    replacement checkpoint is filed for a task the gate would let through
    (creation turns AUTO_EXECUTE into CHECKPOINT so the operator still decides),
    and an explicit, authenticated approval of the exact task revision, policy
    revision and action is stronger than the automatic permission, not weaker.
    A decision that is stricter now (NEVER, or a different blast radius) never
    matches, and every revision, tenant and approver check is unchanged.
    """
    if current_decision.blast_radius.value != blast_radius:
        return False
    return (
        current_decision.action.value == gate_action
        or current_decision.action == GateAction.AUTO_EXECUTE
    )


# Per-process claim guard: one lock per checkpoint_brief entity id.
_checkpoint_locks: dict[str, asyncio.Lock] = {}


async def handle_checkpoint_brief(
    entity_id: str,
    snapshot: dict,
    notifier: Notifier,
    detach_after_accept: bool = False,
) -> bool:
    """
    React to a checkpoint_brief the gate raised once the operator resolves it.

    approved → re-dispatch the referenced task with the gate bypassed (the
               operator IS the approval the gate was waiting for).
    rejected → mark the task declined; do not execute.
    pending/unknown → no-op (waiting on the operator).

    Idempotency: after deciding the resolution is actionable, the consumer must
    acquire the existing resolved_dispatched stamp before it dispatches. A
    replayed approved/rejected event whose brief carries that stamp is a no-op.
    Re-dispatch is also safe because the task skill owns its own idempotency, but
    the stamp avoids spawning the work twice on SSE redelivery.
    """
    # Two consumers in this process (the event loop and the MCP server's inline
    # consumer) can act on the same resolution. Serialize everything up to and
    # including the stamp per checkpoint; the version-checked stamp is what
    # closes the race across processes. Dispatch runs outside the lock.
    async with _checkpoint_locks.setdefault(entity_id, asyncio.Lock()):
        # SSE carries the snapshot from the status correction event. The inline MCP
        # consumer may already have stamped and dispatched after that event was
        # emitted, so the event snapshot is stale by construction. Refresh before
        # the replay guard; failure is unknown and therefore holds.
        checkpoint_record = fetch_checkpoint_record(entity_id)
        current_snapshot = _record_snapshot(checkpoint_record)
        if current_snapshot is None:
            log.warning(
                f"[{DAEMON_NAME}] checkpoint_brief {entity_id} could not be refreshed "
                "— not acting on a potentially stale resolution"
            )
            return False
        snapshot = current_snapshot
        # The version of the same read the snapshot came from. The claim stamp is
        # conditioned on it, so a consumer that read before another's stamp loses.
        version = checkpoint_record.get("entity_version")

        if _checkpoint_denial_persisted(entity_id):
            log.critical(
                f"[{DAEMON_NAME}] checkpoint {entity_id} has a durable denial marker "
                "— refusing replay"
            )
            return False

        resolution = read_checkpoint_resolution(snapshot)
        if resolution is None:
            log.info(
                f"[{DAEMON_NAME}] checkpoint_brief {entity_id} still pending "
                f"(status={snapshot.get('status')!r}) — no action"
            )
            return False

        if checkpoint_already_dispatched(snapshot):
            log.info(
                f"[{DAEMON_NAME}] checkpoint_brief {entity_id} already dispatched "
                f"(resolution={resolution}) — no-op on replay"
            )
            return False

        task_id = snapshot.get("task_entity_id")
        if not task_id:
            log.warning(
                f"[{DAEMON_NAME}] checkpoint_brief {entity_id} {resolution} but has no "
                "task_entity_id — cannot act"
            )
            return False

        # The checkpoint's ORIGINAL authenticated scope decides whether any
        # ordinary consuming effect (decline, close, replace, retire, stamp,
        # marker) may follow.  It is read from the checkpoint itself, never from
        # the current task, so a changed task kind, an invalid resolution or a
        # missing caller context cannot widen it.
        original_scope, original_reason = _original_checkpoint_scope_with_reason(
            entity_id, checkpoint_record
        )
        if not checkpoint_scope_permits_ordinary_effects(original_scope):
            _notify_held_checkpoint(
                notifier,
                entity_id,
                task_id=str(task_id),
                scope=original_scope,
                reason=original_reason,
                effect=f"{resolution} decision",
                decision=resolution,
            )
            return False

        title = snapshot.get("title", "(untitled)")

        if resolution == "rejected":
            authorization = read_authenticated_checkpoint_authorization(
                entity_id, checkpoint_record
            )
            expected_user_id = (authorization or {}).get("user_id")
            brief_user_id = read_verified_entity_owner(
                entity_id, checkpoint_record, expected_user_id=expected_user_id
            )
            task_user_id = read_verified_entity_owner(
                task_id, fetch_task_record(task_id), expected_user_id=expected_user_id
            )
            required_approver_sub = str(
                (authorization or {}).get("required_approver_sub") or ""
            ).strip()
            required_approver_jkt = str(
                (authorization or {}).get("required_approver_jkt") or ""
            ).strip()
            authenticated_rejection = read_authenticated_checkpoint_resolution(
                entity_id,
                checkpoint_record,
                required_approver_sub=required_approver_sub,
                required_approver_jkt=required_approver_jkt,
                expected_user_id=str(brief_user_id or ""),
                expected_resolution="rejected",
            )
            if (
                authorization is None
                or not brief_user_id
                or not task_user_id
                or brief_user_id != task_user_id
                or authenticated_rejection is None
            ):
                log.warning(
                    f"[{DAEMON_NAME}] checkpoint {entity_id} rejection lacks "
                    "authenticated resolver authority — task remains held"
                )
                _deny_checkpoint_release(
                    entity_id,
                    notifier=notifier,
                    task_id=task_id,
                    reason="rejection lacks authenticated required-resolver authority",
                )
                return False
            if not isinstance(version, str) or not version:
                log.error(
                    f"[{DAEMON_NAME}] checkpoint {entity_id} has no entity_version "
                    "— cannot claim the rejection with a version-checked stamp"
                )
                return False
            if not mark_task_declined(
                task_id,
                reason=f"operator rejected checkpoint {entity_id}",
                handler=DAEMON_NAME,
            ):
                return False
            if not stamp_checkpoint_dispatched(
                entity_id, handler=DAEMON_NAME, expected_version=version
            ):
                return False
            notifier.send(
                f"Checkpoint rejected: {title[:70]}\n  task={task_id} declined",
                priority=Priority.INFO,
                handler=DAEMON_NAME,
            )
            return True

        # approved → fetch the live task before deciding whether the old approval
        # still authorizes its current action.
        task_record = fetch_task_record(task_id)
        task_snapshot = _record_snapshot(task_record)
        if task_snapshot is None:
            log.warning(
                f"[{DAEMON_NAME}] checkpoint {entity_id} approved but task {task_id} "
                "could not be fetched — not dispatching"
            )
            notifier.send(
                f"Checkpoint approved but task {task_id} unreachable — manual dispatch needed",
                priority=Priority.WARN,
                handler=DAEMON_NAME,
            )
            return False

        brief_user_id = read_verified_entity_owner(entity_id, checkpoint_record)
        task_user_id = read_verified_entity_owner(task_id, task_record)
        if not brief_user_id or not task_user_id or brief_user_id != task_user_id:
            log.warning(
                f"[{DAEMON_NAME}] checkpoint {entity_id} and task {task_id} do not have "
                "matching present tenant provenance — closing without dispatch"
            )
            _deny_checkpoint_release(
                entity_id, reason="missing or mismatched tenant provenance"
            )
            return False

        gate_action = str(snapshot.get("gate_action", "")).strip().lower()
        blast_radius = str(snapshot.get("blast_radius", "")).strip().lower()
        releasable_actions = {
            GateAction.CHECKPOINT.value,
            GateAction.CHECKPOINT_WITH_ALTERNATIVES.value,
        }
        # DECISION: no gate skill or release action can be resolved from
        # unreadable stored tags, even when assigned_to names a valid agent.
        if _noowner_tags(task_snapshot) is None:
            _report_unreadable_noowner_reread(
                task_id, "the task's tags are unreadable", "checkpoint release", notifier,
            )
            return False
        # Judge the task under the skill and policy `dispatch_task` held it under.
        safety_skill = _gate_skill(task_snapshot)
        current_policy = resolve_policy_for_agent(safety_skill)
        current_action_type = _resolve_gate_action_type(
            safety_skill or "", task_snapshot, current_policy
        ).value
        if current_action_type == "operator_only":
            log.warning(
                f"[{DAEMON_NAME}] checkpoint {entity_id} references operator-only task "
                f"{task_id} — closing resolution without dispatch"
            )
            _deny_checkpoint_release(entity_id, reason="referenced task is operator_only")
            return False

        # A malformed safety classification is terminally non-releasable even if
        # the authorization envelope is also absent or stale.  Consume it through
        # the durable denial path before considering migration or replacement.
        if gate_action not in releasable_actions:
            log.info(
                f"[{DAEMON_NAME}] checkpoint {entity_id} approved with non-releasable "
                f"gate_action={gate_action!r} — closing resolution without dispatch"
            )
            _deny_checkpoint_release(
                entity_id, reason=f"non-releasable gate_action={gate_action!r}"
            )
            return False
        if blast_radius not in {"low", "high"}:
            log.info(
                f"[{DAEMON_NAME}] checkpoint {entity_id} approved with non-releasable "
                f"blast_radius={blast_radius!r} — closing resolution without dispatch"
            )
            _deny_checkpoint_release(
                entity_id, reason=f"non-releasable blast_radius={blast_radius!r}"
            )
            return False

        authorization = read_authenticated_checkpoint_authorization(
            entity_id, checkpoint_record
        )
        authorization_bound = authorization is not None
        if not authorization_bound:
            _require_fresh_release_authority(
                entity_id,
                task_id=task_id,
                task_snapshot=task_snapshot,
                notifier=notifier,
                reason=("checkpoint has no current AAuth-backed authorization observation"),
            )
            return False

        auth_action_type = str(authorization.get("action_type") or "").strip().lower()
        if not current_policy.loaded:
            _require_fresh_release_authority(
                entity_id,
                task_id=task_id,
                task_snapshot=task_snapshot,
                notifier=notifier,
                reason=(
                    "authoritative execution policy is unavailable; fallback policy "
                    "cannot release authority"
                ),
            )
            return False
        # Judge the task on the same confidence the hold used (explicit score, else
        # the estimate the hold signed in), never on the raw field: that reads 0.0
        # for an unscored task and made every approved high-blast one unreleasable.
        release_confidence, release_unscored = _gate_confidence(
            task_snapshot,
            skill=safety_skill,
            action_type=current_action_type,
            policy=current_policy,
            bound_confidence=_bound_hold_confidence(authorization),
        )
        current_decision = evaluate_gate(
            confidence=release_confidence,
            action_type=current_action_type,
            policy=current_policy,
            successful_recurrences=_successful_recurrences(task_snapshot),
            confidence_unscored=release_unscored,
        )
        exact_authority = (
            authorization.get("task_entity_id") == task_id
            and authorization.get("user_id") == brief_user_id == task_user_id
            and authorization.get("task_revision") == entity_record_digest(task_record)
            and authorization.get("task_observation_count")
            == task_record.get("observation_count")
            and authorization.get("task_last_observation_at")
            == task_record.get("last_observation_at")
            and auth_action_type == current_action_type
            and authorization.get("policy_entity_id") == current_policy.entity_id
            and authorization.get("policy_revision")
            == execution_policy_revision(current_policy)
            and authorization.get("gate_action") == gate_action
            and authorization.get("blast_radius") == blast_radius
            and _decision_consistent_with_approval(
                current_decision, gate_action=gate_action, blast_radius=blast_radius
            )
        )
        if not exact_authority:
            _require_fresh_release_authority(
                entity_id,
                task_id=task_id,
                task_snapshot=task_snapshot,
                notifier=notifier,
                reason="task or execution policy changed after approval",
            )
            return False

        required_approver_sub = str(
            authorization.get("required_approver_sub") or ""
        ).strip()
        required_approver_jkt = str(
            authorization.get("required_approver_jkt") or ""
        ).strip()
        approval = read_authenticated_checkpoint_resolution(
            entity_id,
            checkpoint_record,
            required_approver_sub=required_approver_sub,
            required_approver_jkt=required_approver_jkt,
            expected_user_id=brief_user_id,
        )
        if approval is None:
            _require_fresh_release_authority(
                entity_id,
                task_id=task_id,
                task_snapshot=task_snapshot,
                notifier=notifier,
                reason=(
                    "approval attribution is missing, unreadable, untrusted, or "
                    "does not match the required approver principal"
                ),
            )
            return False

        correction_lifecycle = None
        if task_snapshot.get("task_type") == "existing_pr_correction":
            task_version = task_record.get("entity_version")
            if (not isinstance(task_version, str) or not task_version
                    or not isinstance(task_snapshot.get("blocked_reason"), str)):
                log.warning("[%s] correction %s has no exact lifecycle reason/version binding",
                            DAEMON_NAME, task_id)
                return False
            # Use the SAME tenant-preserving view as the existing versioned
            # reader, derived from this already authenticated record. Raw
            # snapshots can omit provenance carried by the record envelope.
            # This is a copy; no fresh scope or task-supplied proof is adopted.
            lifecycle_snapshot = _snapshot_with_tenant(task_record)
            try:
                correction_lifecycle = _ApprovedCorrectionLifecycle(
                    task_id, _correction_lifecycle_shape(lifecycle_snapshot), task_version,
                    hashlib.sha256(f"{entity_id}:{version}:{task_version}".encode()).hexdigest()[:16],
                    task_user_id, _correction_provenance_shape(task_record))
            except (TypeError, ValueError):
                return False
            task_snapshot = lifecycle_snapshot

        log.info(
            f"[{DAEMON_NAME}] checkpoint {entity_id} APPROVED — re-dispatching task "
            f"{task_id} with gate override"
        )
        # The stamp is the existing replay claim. If it does not land, this attempt
        # owns nothing and must not dispatch; a later consumer delivery may retry.
        if not isinstance(version, str) or not version:
            log.error(
                f"[{DAEMON_NAME}] checkpoint {entity_id} has no entity_version "
                "— cannot claim the release with a version-checked stamp"
            )
            return False
        if not stamp_checkpoint_dispatched(
            entity_id, handler=DAEMON_NAME, expected_version=version
        ):
            log.warning(
                f"[{DAEMON_NAME}] checkpoint {entity_id} could not be stamped as "
                "dispatched — not releasing task"
            )
            return False
    lifecycle_binding = ({"_approved_correction_lifecycle": correction_lifecycle}
                         if correction_lifecycle is not None else {})
    dispatched = await dispatch_task(
        task_id,
        task_snapshot,
        trigger="approved",
        notifier=notifier,
        gate_override=True,
        detach_after_accept=detach_after_accept,
        release_key=entity_id,
        **lifecycle_binding,
    )
    if correction_lifecycle is not None and dispatched is not True:
        return False
    final_task = fetch_task_snapshot(task_id)
    if final_task is None or final_task.get("blocked_reason") != "":
        return False
    final_status = normalize_status(final_task.get("status"))
    if DRY_RUN:
        accepted = final_status == TaskStatus.ROUTED.value
    else:
        accepted = final_status in {
            TaskStatus.EXECUTING.value,
            TaskStatus.VERIFIED.value,
            TaskStatus.DONE.value,
        }
    if not accepted:
        return False

    # This message is an externally visible success claim. Emit it only after
    # both the replay claim and the released task lifecycle have been read back.
    notifier.send(
        f"Checkpoint approved: {title[:70]}\n  re-dispatching task {task_id}",
        priority=Priority.INFO,
        handler=DAEMON_NAME,
    )
    return True


# ── Event handler ─────────────────────────────────────────────────────────────


async def handle_event(event: NeotomaEvent, notifier: Notifier) -> None:
    """
    Handle a Neotoma SSE task event.

      task.created   → dispatch to domain handler
      task.updated   → check status transitions; notify on due-date changes
      task.due_today → remind operator; auto-execute if APIS_AUTO_EXECUTE=1
    """
    # SSE events carry only metadata; fetch the entity snapshot so routing
    # (tags, assigned_to) sees real fields instead of an empty dict.
    await hydrate_snapshot(event)

    entity_type = event.entity_type
    entity_id = event.entity_id
    action = event.action
    snapshot = event.snapshot or {}

    log.info(f"[{DAEMON_NAME}] Event: {entity_type}/{entity_id} action={action}")

    if entity_type == "checkpoint_brief":
        # Detach the released run: reading, the replay guard and the stamp stay
        # on the stream, one event at a time; only the agent run itself (up to
        # 30 minutes) leaves it, so the stream keeps hearing events meanwhile.
        await handle_checkpoint_brief(
            entity_id, snapshot, notifier, detach_after_accept=True
        )
        return

    if entity_type != "task":
        # Defensive: SSE client filters by entity type, but guard here too
        return

    title = snapshot.get("title", "(untitled)")
    status = snapshot.get("status", "")

    # dispatch_task itself refuses a task whose Fly run is in flight. This
    # earlier check stays for task.created only, because it also keeps a replay
    # from announcing "Task created" again and from claiming the created dedupe.
    # A task whose in-flight run is held by a DIFFERENT task carries on, so it
    # reaches dispatch_task's deferral path and resumes when that run ends; the
    # test is the one dispatch_task uses (`_fly_defer_holder`).
    if (action == "created" and _fly_defer_holder(snapshot, entity_id) is None
            and _fly_run_refuses_dispatch(snapshot, entity_id, "task.created")):
        return

    if action == "created":
        # Neotoma redelivers `task.created` for the same entity — measured
        # 2026-09-01 at 218 events for 35 distinct tasks (6.2x). The redelivery
        # itself is upstream, but re-running the whole create path per copy is
        # not: it re-notified, re-dispatched and re-escalated each time. Collapse
        # duplicates here so the create path runs once per entity per process.
        # Only a SUCCESSFULLY hydrated event may claim the entity. An event whose
        # snapshot could not be read was not really handled — claiming it would
        # make the later, readable redelivery a no-op and drop the task entirely.
        # Measured on the real trace: 14 of 37 tasks had their FIRST created
        # event fail hydration, so claiming on failure lost all 14.
        if event.hydrated and _seen_created(entity_id):
            log.debug(
                f"[{DAEMON_NAME}] duplicate task.created for {entity_id} — "
                "already handled this process; skipping"
            )
            return
        # The INFO notice is deduped SEPARATELY from the dispatch claim above.
        # An unhydrated event must not claim the dispatch (its redelivery still
        # needs handling), but it must not re-announce the task either: a task
        # whose early deliveries all 502 would otherwise emit several
        # "Task created: (untitled)" pages before a readable copy arrives.
        # Announce once, but let a readable delivery WIN over an unreadable one.
        # ~38% of tasks on the measured trace (14 of 37) had their first created
        # event fail hydration; announcing that copy and suppressing the rest
        # would pin the operator to a permanent "Task created: (untitled)" and
        # never show the real title. So an unhydrated announce is provisional:
        # it is claimed only weakly and can be upgraded exactly once by the
        # first readable copy.
        if _should_announce(entity_id, event.hydrated):
            notifier.send(
                f"Task created: {title[:80]}\n  {entity_id}",
                priority=Priority.INFO,
                handler=DAEMON_NAME,
            )
        # Reading, scoring, the gate and the hold path stay on the stream; only
        # the run after the task durably enters EXECUTING is detached.
        await dispatch_task(
            entity_id,
            snapshot,
            trigger="created",
            notifier=notifier,
            snapshot_hydrated=event.hydrated,
            detach_after_accept=True,
        )

    elif action == "updated":
        # Tasks dispatch on creation (and on due_today when AUTO_EXECUTE is set);
        # status transitions are logged for observability only to avoid
        # re-dispatching work already routed at creation.
        if status in ("approved", "ready"):
            log.info(f"[{DAEMON_NAME}] Task {entity_id} moved to status={status!r}")
        # Watch for due-date changes (raw payload may include a changed_fields list)
        changed = event.raw.get("changed_fields") or []
        if "due_date" in changed:
            new_due = snapshot.get("due_date", "")
            log.info(f"[{DAEMON_NAME}] Task {entity_id} due_date changed → {new_due}")

    elif action == "due_today":
        notifier.send(
            f"Task due today: {title[:80]}\n  {entity_id}",
            priority=Priority.BLOCKER,
            handler=DAEMON_NAME,
        )
        if AUTO_EXECUTE:
            log.info(
                f"[{DAEMON_NAME}] AUTO_EXECUTE=1 — dispatching due task {entity_id}"
            )
            await dispatch_task(
                entity_id,
                snapshot,
                trigger="due_today",
                notifier=notifier,
                snapshot_hydrated=event.hydrated,
            )
        else:
            log.info(
                f"[{DAEMON_NAME}] AUTO_EXECUTE off — operator notification sent for {entity_id}"
            )


# ── Main ──────────────────────────────────────────────────────────────────────


PANEL_SWEEP_INTERVAL_DEFAULT_S = 600


def panel_sweep_interval_s(environ=None) -> int:
    """Seconds between repeating labelled-panel sweeps; 0 means off.

    Read from ``APIS_PANEL_SWEEP_INTERVAL_S`` (default 600). A value that is
    not a whole number, or is negative, turns the sweep off with a warning
    rather than guessing a cadence.
    """
    env = os.environ if environ is None else environ
    raw = env.get("APIS_PANEL_SWEEP_INTERVAL_S")
    if raw is None or raw.strip() == "":
        return PANEL_SWEEP_INTERVAL_DEFAULT_S
    try:
        value = int(raw.strip())
    except ValueError:
        value = -1
    if value < 0:
        log.warning(
            f"[{DAEMON_NAME}] APIS_PANEL_SWEEP_INTERVAL_S={raw!r} is not a "
            "whole number of seconds — the repeating panel sweep is off"
        )
        return 0
    return value


async def repeating_panel_sweep(dispatcher: SwarmDispatcher, interval_s: int) -> None:
    """Re-drive stranded labelled-PR panels every `interval_s` seconds while running.

    The startup sweep covers what a restart drops; this covers a webhook GitHub
    timed out and never resent (a lost ``check_suite/completed`` strands a
    held panel). The first pass waits one interval, so it never overlaps the
    startup sweep's own pass, and the dispatcher's lock keeps two passes from
    running at once. A failed pass is logged and the loop waits for the next;
    it never stops Apis. ``interval_s <= 0`` returns at once.
    """
    if interval_s <= 0:
        log.info(f"[{DAEMON_NAME}] repeating panel sweep: off")
        return
    while True:
        await asyncio.sleep(interval_s)
        try:
            await dispatcher.repeat_labelled_panel_sweep(
                list(dispatcher.config.resume_repositories)
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — never stop the loop
            log.error(
                f"[{DAEMON_NAME}] repeating panel sweep failed: {exc} — "
                "will retry next interval",
                exc_info=True,
            )


async def deferred_review_sweep_pass(dispatcher: SwarmDispatcher) -> None:
    """One pass of Apis's periodic review sweep (``main``'s
    ``deferred_review_sweep`` runs it every APIS_DEFERRED_REVIEW_SWEEP_SECONDS).
    Each step is fail-open: a broken one is logged and the next still runs.

    The pass shares one open-PR list and parent-issue reads between its steps,
    and stops early (one log line, with the reset time) when GitHub reports
    fewer than APIS_SWEEP_MIN_REMAINING (default 1000) calls left, so panel
    approvals and lens posting keep headroom on the same installation token."""
    dispatcher.begin_sweep_pass()
    try:
        await _deferred_review_sweep_steps(dispatcher)
        log.info(
            f"[{DAEMON_NAME}] review sweep pass done: GitHub quota "
            f"{dispatcher.sweep_quota_status()}"
        )
    finally:
        dispatcher.end_sweep_pass()


async def _deferred_review_sweep_steps(dispatcher: SwarmDispatcher) -> None:
    def _stop_for_quota(next_step: str) -> bool:
        if not dispatcher.sweep_quota_low():
            return False
        dispatcher.log_quota_stop(f"before {next_step}")
        return True

    # 0. Fly reservations marked for the reaper. A run whose login
    #    machine clean-up Fly refused keeps its reservation, marked,
    #    and only a later launch's reaper would settle it, so
    #    fly_jobs_in_flight.py kept holding daemon deploys behind a job
    #    that had ended. Each pass retries the reaper's own recovery;
    #    a machine that is unreadable, running or not provably this
    #    run's keeps its reservation. Nothing to do without Fly.
    try:
        import fly_runner

        await fly_runner.settle_marked_reservations()
    except Exception as exc:  # noqa: BLE001 — never stop the loop
        log.error(
            f"[{DAEMON_NAME}] Fly marked-reservation step failed: {exc}",
            exc_info=True,
        )
    # Head-scoped review supersession (#507). Webhook synchronize and
    # reopen events retire stale verdicts synchronously; this pass is
    # the bounded backup for missed deliveries. It shares the review
    # sweep cadence, so secondary invalidation lag is at most
    # APIS_DEFERRED_REVIEW_SWEEP_SECONDS (600s by default).
    if _stop_for_quota("supersede_stale_review_verdicts"):
        return
    try:
        await dispatcher.supersede_stale_review_verdicts(
            list(dispatcher.config.resume_repositories)
        )
    except Exception as exc:
        log.error(
            f"[{DAEMON_NAME}] review-supersession sweep failed: {exc}",
            exc_info=True,
        )
    if _stop_for_quota("resume_deferred_reviews"):
        return
    try:
        await dispatcher.resume_deferred_reviews(
            list(dispatcher.config.resume_repositories)
        )
    except Exception as exc:
        log.error(
            f"[{DAEMON_NAME}] deferred-review sweep failed: {exc}",
            exc_info=True,
        )
    # 3. Stalled reviews. The deferred sweep only rescues PRs that got
    #    far enough to post a deferral marker. A review that dies
    #    earlier leaves NOTHING — no marker, no formal review, no error
    #    anyone reads — and with auto-merge keyed on a formal approval
    #    the PR just sits (ateles#408: two days, every check green,
    #    zero reviews, found by a human). Same cadence and the same
    #    fail-open discipline; runs after the deferred pass so a PR
    #    with a live deferral is never double-handled.
    if _stop_for_quota("resume_stalled_reviews"):
        return
    try:
        await dispatcher.resume_stalled_reviews(
            list(dispatcher.config.resume_repositories)
        )
    except Exception as exc:
        log.error(
            f"[{DAEMON_NAME}] stalled-review sweep failed: {exc}",
            exc_info=True,
        )
    # 4. Missing lens verdicts. The two sweeps above cover a review that
    #    never ran and one that died mid-flight. This covers a THIRD
    #    state neither can see: the panel ran, aggregated `Blocking: 0`,
    #    and merge is withheld only because one declared lens produced
    #    no verdict (neotoma#2153, security). The hold is correct — CI
    #    green is not a lens judgement — but nothing re-ran the absent
    #    lens, so a content-clear PR sat with no mechanism watching it.
    #    Re-dispatches ONLY that lens; same cadence, same fail-open
    #    discipline, runs last so a PR the earlier passes already
    #    re-dispatched is not handled twice in one tick.
    if _stop_for_quota("resume_missing_lens_reviews"):
        return
    try:
        await dispatcher.resume_missing_lens_reviews(
            list(dispatcher.config.resume_repositories)
        )
    except Exception as exc:
        log.error(
            f"[{DAEMON_NAME}] missing-lens sweep failed: {exc}",
            exc_info=True,
        )
    # 5. Unactioned revisions (ateles#511). The three sweeps above all
    #    carry a PR TOWARD a verdict. This is the first that carries one
    #    PAST a verdict: a PR at CHANGES_REQUESTED whose author pushed
    #    the fix and whose review never looked again. Measured
    #    2026-08-31: 23 of 47 open ateles PRs in that state, median 33d.
    #    `resume_stalled_reviews` excludes them by design (it requires
    #    ZERO reviews), so until now nothing watched this state at all.
    #    Same cadence, same fail-open discipline.
    if _stop_for_quota("resume_unactioned_revisions"):
        return
    try:
        await dispatcher.resume_unactioned_revisions(
            list(dispatcher.config.resume_repositories)
        )
    except Exception as exc:
        log.error(
            f"[{DAEMON_NAME}] revision sweep failed: {exc}",
            exc_info=True,
        )
    # 6. Approved-unmerged visibility (ateles#565). Reports only — it
    #    never merges. An APPROVED PR presents as done, so nothing was
    #    watching while three of them rotted CLEAN → DIRTY over 33-53
    #    days. Runs last: it reports on the state the sweeps above have
    #    already had their chance to change this tick.
    if _stop_for_quota("report_pr_review_queue"):
        return
    try:
        await dispatcher.report_pr_review_queue(
            list(dispatcher.config.resume_repositories)
        )
    except Exception as exc:
        log.error(
            f"[{DAEMON_NAME}] approved-unmerged report failed: {exc}",
            exc_info=True,
        )


async def main() -> None:
    denial_store = _require_checkpoint_denial_store()
    log.info(f"[{DAEMON_NAME}] Starting up...")
    cloud_only.log_startup(log, DAEMON_NAME)
    # Every dispatch this process makes is attributed to the daemon on the tier
    # ledger (provider spend attribution, ent_e5259618cae6cafd4be120e0).
    model_tiering.set_process_caller(model_tiering.CALLER_KIND_DAEMON, DAEMON_NAME)
    log.info(f"[{DAEMON_NAME}] checkpoint_denial_store={denial_store}")
    log.info(f"[{DAEMON_NAME}] ateles_repo={ATELES_REPO}")
    log.info(
        f"[{DAEMON_NAME}] dry_run={DRY_RUN} auto_execute={AUTO_EXECUTE} "
        f"harness_providers={os.environ.get('APIS_HARNESS_PROVIDERS', 'claude,codex,cursor')} "
        f"dispatch_timeout={DISPATCH_TIMEOUT_SECONDS}s"
    )
    # State this at boot either way: a reconciler that is off must say so, or its
    # absence looks identical to a reconciler that ran and found nothing — the
    # very ambiguity that hid the dead subscription for 88 days (ateles#589).
    import task_reconciler as _reconcile_cfg

    log.info(
        f"[{DAEMON_NAME}] task reconciliation sweep: "
        f"{'ENABLED' if _reconcile_cfg.ENABLED else 'DISABLED'} "
        f"(interval={_reconcile_cfg.INTERVAL_SECONDS}s "
        f"cap={_reconcile_cfg.MAX_PER_SWEEP}/sweep "
        f"grace={_reconcile_cfg.GRACE_SECONDS}s "
        f"page={_reconcile_cfg.QUERY_LIMIT} rows x "
        f"{_reconcile_cfg.PAGES_PER_SWEEP} pages/sweep)"
    )

    # harness_event audit stores go out one at a time, in the background, so a
    # Neotoma instance slow to accept writes neither delays the dispatch or
    # webhook being audited nor receives the rows as a burst.
    audit_queue.enable()
    log.info(
        f"[{DAEMON_NAME}] audit stores paced: one at a time, "
        f"{audit_queue.MIN_GAP_SECONDS:.0f}s apart, at most "
        f"{audit_queue.MAX_PENDING} waiting"
    )

    # 1. Load agent_definition from Neotoma
    agent_def = load_agent_definition_or_exit(DAEMON_NAME)
    log.info(
        f"[{DAEMON_NAME}] agent_definition: status={agent_def.status} "
        f"grant={agent_def.agent_grant} sub={agent_def.aauth_sub}"
    )

    # Enforce agent_definition.status (ateles#562). Previously this value was
    # logged and then ignored, so a "retired" agent ran normally.
    enforce_status_or_exit(agent_def, DAEMON_NAME)

    # 2. Load AAuth signer
    signer = AAuthSigner.from_key_file(DAEMON_NAME)
    if signer.is_stub:
        log.warning(
            f"[{DAEMON_NAME}] AAuth keypair not minted yet — "
            "observations attributed to operator token"
        )

    # 3. Load notification rubric
    notifier = ApisNotifier.from_neotoma()
    started = f"{DAEMON_NAME} started (task dispatch, dry_run={DRY_RUN})"
    if cloud_only.enabled():
        started += (
            f"; cloud-only mode ({cloud_only.ENV_VAR}) is on: no model or agent "
            "runs on this host; only Fly orphan settlement runs at start-up"
        )
    notifier.send(
        started,
        priority=Priority.INFO,
        handler=DAEMON_NAME,
    )

    # 4. GitHub webhook gateway (ateles#80): issue.opened → Lanius → Pavo;
    #    pull_request.* → Lanius → review panel → Vanellus. Runs alongside
    #    the SSE task loop.
    dispatcher = SwarmDispatcher(notifier)
    # Mint the App installation token before the gateway can accept a webhook,
    # so the first write of this process is already the App's (ateles#1381).
    # Bounded: a slow or failing mint never holds up boot; every dispatcher
    # entry point also awaits readiness, and the keep-warm loop refreshes it.
    await dispatcher.warm_github_app_token(
        list(dispatcher.config.resume_repositories), timeout_s=10.0
    )
    gateway_app = github_gateway.make_app(
        GITHUB_WEBHOOK_SECRET,
        dispatcher.handle_trigger,
        approve_email_secret=os.environ.get("APIS_APPROVE_EMAIL_SECRET", ""),
        secret_next=GITHUB_WEBHOOK_SECRET_NEXT,
        approve_email_secret_next=os.environ.get("APIS_APPROVE_EMAIL_SECRET_NEXT", ""),
    )

    # 5. Subscribe to SSE events
    sse = SSEClient(
        entity_types=SUBSCRIBE_ENTITY_TYPES,
        handler_name=DAEMON_NAME,
    )

    async def dispatch(event: NeotomaEvent) -> None:
        await handle_event(event, notifier)

    # 6. Stall watchdog (task #2): out-of-band sweeper that retries FAILED tasks
    #    with backoff, resumes tasks left mid-flight by a restart, and escalates
    #    once attempts are exhausted — without blocking the SSE loop.
    watchdog = TaskWatchdog(fly_in_flight_guard=_watchdog_fly_guard)

    async def watchdog_dispatch(task_id: str, snapshot: dict, trigger: str) -> None:
        await dispatch_task(task_id, snapshot, trigger, notifier=notifier)

    # 6b. Task reconciliation sweep (ateles#586/#589): the LEVEL-triggered
    #     backstop under the edge-triggered SSE create path. The watchdog above
    #     rescues work that started and stalled; it deliberately leaves
    #     `pending` alone because "the SSE create path owns it" — which held
    #     only while that path was alive. When the subscription is down (as it
    #     was for 88 days), a task created in the gap gets its one `task.created`
    #     event, nobody consumes it, and NOTHING ever looks at it again.
    #
    #     This sweep re-examines existing `pending` tasks and dispatches the
    #     stranded ones through dispatch_task — no gate_override, so the same
    #     confidence x blast-radius gate applies and high-blast work still holds
    #     for an operator checkpoint. Bounded per pass and default-OFF; see
    #     task_reconciler.py for the three-layer double-dispatch argument.
    reconciler = TaskReconciler()

    async def reconcile_dispatch(task_id: str, snapshot: dict, trigger: str) -> None:
        await dispatch_task(task_id, snapshot, trigger, notifier=notifier)

    # 6c. Deferred-task recovery (ateles#1448): tasks deferred behind a running
    #     build are marked on the task itself. Run the sweep for them now — a
    #     restart is exactly when no in-process state survives — and again on
    #     every build release. ON by default and narrow: it selects only tasks
    #     the deferral mechanism marked, never the general backlog (the
    #     reconciler above stays opt-in). Fire-and-forget, never blocks boot.
    async def deferred_recovery_sweep() -> None:
        if cloud_only.skip_catch_up(
            "deferred-build recovery sweep", log
        ):
            return
        try:
            await start_deferred_recovery(notifier)
        except Exception as exc:  # noqa: BLE001 — never let recovery kill startup
            log.error(
                f"[{DAEMON_NAME}] deferred-task recovery sweep failed: {exc}",
                exc_info=True,
            )

    # 6d. Fly deliveries cut off before launch: a task dispatched to Fly is
    #     EXECUTING before its ledger receipt exists, so a restart in that
    #     window strands it with nothing to resume it (2026-11-06). Report
    #     those once, at startup; see recover_unlaunched_fly_tasks. Then, every
    #     _RECOVERY_INTERVAL_S, recover executing tasks whose Fly run the
    #     ledger proves settled (recover_stranded_tasks): done on proven
    #     delivery, otherwise blocked for reconciliation. Nothing is relaunched.
    async def unlaunched_fly_recovery_sweep() -> None:
        if cloud_only.skip_catch_up(
            "report of Fly deliveries cut off before launch", log
        ):
            return
        try:
            await recover_unlaunched_fly_tasks(notifier)
        except Exception as exc:  # noqa: BLE001 — never let recovery kill startup
            log.error(
                f"[{DAEMON_NAME}] unlaunched Fly task recovery failed: {exc}",
                exc_info=True,
            )
        while True:
            try:
                await recover_stranded_tasks(notifier)
            except Exception as exc:  # noqa: BLE001 — never stop the loop
                log.error("[%s] recover_stranded_tasks failed (%s)", DAEMON_NAME,
                          type(exc).__name__)
            await asyncio.sleep(_RECOVERY_INTERVAL_S)

    async def fly_queue_report_sweep() -> None:
        # Reporting stays active in cloud-only mode; this never dispatches work.
        first_pass = True
        while True:
            try:
                if first_pass:
                    await fly_queue_report.report_dead_waiters(
                        notifier, suppress_unknown_causes=reported_fly_unknown)
                else:
                    await fly_queue_report.report_dead_waiters(notifier)
            except Exception as exc:  # noqa: BLE001 — preserve the dispatcher loop
                log.error("[%s] Fly queue report failed (%s)", DAEMON_NAME,
                          type(exc).__name__)
            first_pass = False
            await asyncio.sleep(_RECOVERY_INTERVAL_S)

    # 7. Issue-pipeline resume sweep: the task watchdog above resumes `task`
    #    work left mid-flight by a restart, but the GitHub issue pipeline
    #    creates no task entity, so it was invisible to that sweeper — a
    #    restart silently voided in-flight pipeline runs with no retry. This
    #    scans for the hidden in-flight marker and re-runs those pipelines.
    #    Fire-and-forget: it must never delay the SSE loop or the webhook
    #    gateway coming up, and never prevent boot on failure.
    async def resume_sweep() -> None:
        if cloud_only.skip_catch_up(
            "issue-pipeline resume", log
        ):
            return
        try:
            await dispatcher.resume_interrupted_pipelines(
                list(dispatcher.config.resume_repositories)
            )
        except Exception as exc:  # never let a resume failure kill startup
            log.error(
                f"[{DAEMON_NAME}] issue-pipeline resume sweep failed: {exc}",
                exc_info=True,
            )

    # 7a. Closed-issue marker housekeeping (ateles#446). Previously nested
    #     AFTER resume_interrupted_pipelines inside resume_sweep(); resume
    #     routinely outlives the daemon's restart interval (8–25 min), so the
    #     clear never ran in production even though #437's logic was correct.
    #     Scheduled as an independent gather sibling so housekeeping reaches
    #     completion regardless of whether resume is still hung. Fail-open and
    #     always logs completion (including cleared=0) — silence must not mean
    #     "did not run".
    async def clear_closed_issue_markers_sweep() -> None:
        if cloud_only.skip_catch_up(
            "closed-issue marker clean-up", log
        ):
            return
        try:
            cleared = await dispatcher._clear_closed_issue_markers(
                list(dispatcher.config.resume_repositories)
            )
            log.info(f"[{DAEMON_NAME}] closed-issue marker sweep: cleared={cleared}")
        except Exception as exc:  # housekeeping must never kill startup siblings
            log.error(
                f"[{DAEMON_NAME}] closed-issue marker sweep failed: {exc} "
                "— will retry next boot; housekeeping independent of resume",
                exc_info=True,
            )

    # 7a2. Labelled-PR panel restore. A restart forgets panels held until
    #    checks go green (in-memory holds), kills a panel mid-run and loses
    #    webhooks delivered while down. With the label gate set, this one pass
    #    re-enters review for each labelled open PR whose head has no finished
    #    panel; the normal readiness logic rebuilds the hold or runs it.
    #    Fire-and-forget and fail-open, like the sweeps around it.
    async def labelled_panel_sweep() -> None:
        if cloud_only.skip_catch_up(
            "labelled-PR review panel restore and repeating sweep", log
        ):
            return
        try:
            await dispatcher.resume_labelled_panels(
                list(dispatcher.config.resume_repositories)
            )
        except Exception as exc:  # never let a sweep failure kill startup
            log.error(
                f"[{DAEMON_NAME}] startup panel sweep failed: {exc}",
                exc_info=True,
            )
        # 7a3. The same sweep, repeated while running, for webhooks GitHub
        #      timed out and never resent (APIS_PANEL_SWEEP_INTERVAL_S).
        await repeating_panel_sweep(dispatcher, panel_sweep_interval_s())

    # 7b. Workflow gate-owner drift check (ateles#441). The workflow_definition
    #     entities name the agent owning each gate; dispatch picks agents from
    #     hardcoded rosters. Nothing compared them, so when two agents were
    #     renamed on 2026-06-12 the workflows kept naming the retired ones and
    #     their gates could never sign — silently, because `pending` is a valid
    #     state. One issue sat that way four days; the auto-build handoff stays
    #     blocked the whole time. Runs once at boot: config drift does not
    #     appear mid-run, and a loud error at startup is what was missing.
    #     Fire-and-forget and fail-open, like the sweeps around it.
    async def workflow_drift_check() -> None:
        try:
            await dispatcher.check_workflow_owner_drift()
        except Exception as exc:  # never let a config check kill startup
            log.error(
                f"[{DAEMON_NAME}] workflow-owner drift check failed: {exc}",
                exc_info=True,
            )

    # 7c. Swarm lens-comment identity check. Every lens verdict, the Vanellus
    #     aggregation and the notice markers are read only from comments a swarm
    #     identity wrote; with none resolvable they all read as absent, reviews
    #     never clear and auto-merge holds. Say so at boot, loudly, rather than
    #     leave a misconfigured deployment looking idle. Fire-and-forget and
    #     fail-open like the checks around it.
    async def lens_identity_check() -> None:
        try:
            await dispatcher.check_lens_comment_identities()
        except Exception as exc:  # never let a config check kill startup
            log.error(
                f"[{DAEMON_NAME}] lens-comment identity check failed: {exc}",
                exc_info=True,
            )

    # 7d. Fly runner limits (ateles#1456). With any class opted onto Fly,
    #     validate its cost, capacity and time settings once at boot and log
    #     the result. An invalid one disables Fly (every launch refuses, and
    #     admission checks again); this makes it visible before the first run.
    try:
        import fly_runner

        if fly_runner.runner_classes():
            fly_runner.log_limit_check()
    except Exception as exc:  # never let a config check kill startup
        log.error(f"[{DAEMON_NAME}] Fly limit check failed: {exc}", exc_info=True)

    # 8. Deferred-review resume sweep: a PR review throttled by a usage limit
    #    posts a `review-deferred-until:<ISO>` marker instead of a verdict. The
    #    reset is often hours out, so unlike the one-shot pipeline resume this
    #    must run PERIODICALLY — the daemon may never restart inside the window.
    #    Each pass re-dispatches PRs whose deferral has matured; if the limit is
    #    still active, the re-run just posts a fresh (later) deferral marker.
    #    Fire-and-forget and fail-open — a broken sweep must never stop the loop.
    deferred_interval = int(os.environ.get("APIS_DEFERRED_REVIEW_SWEEP_SECONDS", "600"))

    async def deferred_review_sweep() -> None:
        if cloud_only.skip_catch_up(
            "review sweep", log
        ):
            return
        while True:
            await deferred_review_sweep_pass(dispatcher)
            await asyncio.sleep(deferred_interval)

    async def held_checkpoint_sweep() -> None:
        if cloud_only.skip_catch_up("held-checkpoint sweep", log):
            return
        offset = 0
        while True:
            try:
                counts, offset = await asyncio.to_thread(
                    sweep_missing_gate_checkpoints, apply=True, offset=offset
                )
                log.info("[%s] held-checkpoint sweep counts=%s", DAEMON_NAME, counts)
            except Exception as exc:  # noqa: BLE001 — the SSE loop stays live
                log.warning("[%s] held-checkpoint sweep failed: %s", DAEMON_NAME, type(exc).__name__)
            await asyncio.sleep(HELD_CHECKPOINT_SWEEP_INTERVAL_SECONDS)

    # Keep the App installation token minted so GitHub writes never fall back to
    # the PAT (ateles#1381).
    async def github_app_token_keepalive() -> None:
        """Keep the swarm GitHub App installation token minted (ateles#1381)."""
        try:
            await dispatcher.keep_github_app_token_warm(
                list(dispatcher.config.resume_repositories)
            )
        except Exception as exc:  # noqa: BLE001 — never kill the daemon
            log.warning(f"[{DAEMON_NAME}] GitHub App token keep-warm stopped: {exc}")

    # Flush any aggregated unroutable report whose window has closed. Without
    # this the last report in a burst would wait for the NEXT unroutable task to
    # push it out — a report that exists and is never delivered is the silence
    # failure of #583/#636 arriving by a different route.
    async def unroutable_flush() -> None:
        while True:
            await asyncio.sleep(30)
            try:
                report = _unroutable.drain()
                if report:
                    notifier.send(
                        report, priority=Priority.BLOCKER, handler=DAEMON_NAME
                    )
                unread = _unroutable.drain_unreadable()
                if unread:
                    notifier.send(unread, priority=Priority.WARN, handler=DAEMON_NAME)
            except Exception as exc:  # noqa: BLE001 — never kill the daemon
                log.warning(f"[{DAEMON_NAME}] unroutable flush failed: {exc}")

    # One bounded settlement before the event loop accepts new work. This is
    # read/write housekeeping, so it also runs when catch-up is off.
    reported_fly_unknown: set[str] = set()
    await settle_orphaned_fly_startup(notifier, reported_fly_unknown)
    log.info(f"[{DAEMON_NAME}] Subscribing to SSE: {SUBSCRIBE_ENTITY_TYPES}")
    await asyncio.gather(
        sse.stream(dispatch),
        github_gateway.serve(gateway_app, GITHUB_WEBHOOK_PORT),
        watchdog.run(notifier, watchdog_dispatch),
        reconciler.run(reconcile_dispatch),
        deferred_recovery_sweep(),
        unlaunched_fly_recovery_sweep(),
        fly_queue_report_sweep(),
        resume_sweep(),
        labelled_panel_sweep(),
        clear_closed_issue_markers_sweep(),
        deferred_review_sweep(),
        held_checkpoint_sweep(),
        workflow_drift_check(),
        lens_identity_check(),
        unroutable_flush(),
        github_app_token_keepalive(),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info(f"[{DAEMON_NAME}] Stopped by operator.")
