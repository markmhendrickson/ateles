#!/usr/bin/env python3
"""
neotoma-agent — Neotoma-repo automation daemon.

Castor genus: beavers. T3 daemon in the Ateles swarm.

Subscribes to Neotoma issue/PR/task events and processes them:
  - task.created → due-date hygiene T4 skill (add due_date + domain tags)
  - issue.created (neotoma repo + triage label) → spawn Cicada
  - pull_request.created (neotoma repo + triage label) → spawn Vanellus

AAuth sub: neotoma-agent@ateles-swarm
Phase 5: due-date hygiene + T4 dispatch via `claude --print --skill`.

Startup sequence (T3 daemon pattern):
  1. Load env from ~/.config/neotoma/.env
  2. Load agent_definition from Neotoma via lib/daemon_runtime
  3. Load AAuth signer
  4. Load priority_rubric from Neotoma via lib/notify
  5. Subscribe to Neotoma SSE and process events

Environment variables:
  NEOTOMA_BEARER_TOKEN          Neotoma API auth token
  NEOTOMA_BASE_URL              Neotoma API base URL (default: https://neotoma.markmhendrickson.com)
  TELEGRAM_BOT_TOKEN            Telegram bot token
  TELEGRAM_CHAT_ID              Telegram chat ID
  TELEGRAM_TOPIC_NEOTOMA_AGENT  Telegram topic ID for neotoma-agent notifications (optional)
  NEOTOMA_AGENT_DEFINITION_ID   Neotoma entity ID for neotoma-agent's agent_definition (optional)
  NEOTOMA_AGENT_REPO            GitHub repo slug for automation (default: markmhendrickson/neotoma)
  NEOTOMA_AGENT_TRIAGE_LABEL    Label gating issue/PR dispatch (default: "triage:neotoma-agent")
  ATELES_SWARM_REQUIRE_LABEL    Label gate (bootstrap mode / canary lane). When set, an
                                issue/PR must ALSO carry this label, in addition to
                                NEOTOMA_AGENT_TRIAGE_LABEL, before Cicada/Vanellus is
                                spawned (same gate as Apis, Anthus and Formica;
                                lib/daemon_runtime/label_gate). Unset: unchanged.
                                Task due-date hygiene spawns no agent and is not gated.
  NEOTOMA_AGENT_CLAUDE_BIN      Absolute path to `claude` binary (default: auto-detect on PATH)
  NEOTOMA_AGENT_DISPATCH_TIMEOUT Per-dispatch timeout in seconds (default: 1800)
  NEOTOMA_AGENT_DRY_RUN         Set to "1" to log dispatch intent without spawning (default: 0)
  DUE_DATE_HYGIENE_ENABLED      Set to "0" to disable due-date hygiene (default: enabled)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import sys
from datetime import date, timedelta
from pathlib import Path

import httpx

# ── Path bootstrap ────────────────────────────────────────────────────────────
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from lib.daemon_runtime import (  # noqa: E402
    AAuthSigner,
    load_agent_definition_or_exit,
    enforce_status_or_exit,
    GrantChecker,
    NeotomaEvent,
    SSEClient,
    hydrate_snapshot,
    AgentDefinitionUnavailable,
    AgentLoader,
    admit_agent_definition,
)
from lib import claude_launch  # noqa: E402
from lib.daemon_runtime import label_gate  # noqa: E402
from lib.daemon_runtime.neotoma_correct import correct_field  # noqa: E402
from lib.daemon_runtime.task_lifecycle import is_backlog  # noqa: E402
from lib.daemon_runtime.task_ownership import (  # noqa: E402
    ExecutionEligibility, execution_eligibility,
)
from lib.notify import Notifier, Priority  # noqa: E402

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("neotoma-agent")

# ── Config ────────────────────────────────────────────────────────────────────
DAEMON_NAME = "neotoma-agent"
SUBSCRIBE_ENTITY_TYPES = ["issue", "pull_request", "task"]

NEOTOMA_BASE_URL = os.environ.get("NEOTOMA_BASE_URL", "").rstrip("/")
NEOTOMA_BEARER_TOKEN = os.environ.get("NEOTOMA_BEARER_TOKEN", "")

# Neotoma repo slug for GitHub automation (Phase 5)
NEOTOMA_REPO = os.environ.get("NEOTOMA_AGENT_REPO", "markmhendrickson/neotoma")

# Due-date hygiene feature flag
DUE_DATE_HYGIENE_ENABLED = os.environ.get("DUE_DATE_HYGIENE_ENABLED", "1") != "0"

# Triage label filtering for issue/PR dispatch.
# When set, neotoma-agent only acts on issues/PRs that carry this label.
# Format: "triage:neotoma-agent". Empty string = no filter (act on all).
NEOTOMA_AGENT_TRIAGE_LABEL = os.environ.get(
    "NEOTOMA_AGENT_TRIAGE_LABEL", "triage:neotoma-agent"
)

# T4 dispatch config
CICADA_SKILL = "cicada"
VANELLUS_SKILL = "vanellus"
CLAUDE_BIN = os.environ.get("NEOTOMA_AGENT_CLAUDE_BIN") or shutil.which("claude")
DISPATCH_TIMEOUT_SECONDS = int(os.environ.get("NEOTOMA_AGENT_DISPATCH_TIMEOUT", "1800"))
DRY_RUN = os.environ.get("NEOTOMA_AGENT_DRY_RUN", "0") == "1"


def _issue_has_triage_label(snapshot: dict) -> bool:
    """Return True if the snapshot's labels include NEOTOMA_AGENT_TRIAGE_LABEL."""
    if not NEOTOMA_AGENT_TRIAGE_LABEL:
        return True
    raw_labels = snapshot.get("labels", [])
    if isinstance(raw_labels, str):
        try:
            raw_labels = json.loads(raw_labels)
        except (ValueError, TypeError):
            raw_labels = [lbl.strip() for lbl in raw_labels.split(",") if lbl.strip()]
    labels_lower = {str(lbl).lower() for lbl in raw_labels}
    return NEOTOMA_AGENT_TRIAGE_LABEL.lower() in labels_lower


# ── Label gate (bootstrap mode / canary lane) ────────────────────────────────
#
# ateles#1269 added ATELES_SWARM_REQUIRE_LABEL so that, in bootstrap mode, the
# swarm starts agent work only on labelled (canary) items. Apis and Anthus read
# it; neotoma-agent did not, so an item carrying only `triage:neotoma-agent`
# still reached Cicada/Vanellus with the gate set (security review on #1269).
# It now requires BOTH labels while the gate is set.
#
# Labels are read from the Neotoma snapshot only, so the canary label must be on
# the item itself: a PR does NOT inherit it from a parent issue here, and
# anything unreadable counts as unlabelled. The gate fails closed.

# Work entities whose skip has already been logged at WARNING. neotoma-agent
# sees the same issue/PR again on every event, so later skips log at DEBUG.
_label_gate_warned: set[str] = set()


def _label_gate_log(entity_id: str, message: str) -> None:
    """WARNING once per work entity per process, DEBUG after that."""
    if entity_id in _label_gate_warned:
        log.debug(message)
        return
    _label_gate_warned.add(entity_id)
    log.warning(message + " (logged once per process; later events at DEBUG)")


def _label_gate_allows(entity_id: str, snapshot: dict, kind: str) -> bool:
    """True when the swarm label gate lets neotoma-agent act on this item.

    Gate unset -> True (behaviour unchanged). Gate set -> True only when the
    snapshot's labels carry the configured label exactly
    (`label_gate.carries_label`). Malformed or missing labels deny.
    """
    required = label_gate.required_label()
    if not required:
        return True
    raw = snapshot.get("labels") if isinstance(snapshot, dict) else None
    if label_gate.carries_label(required, label_gate.snapshot_label_names(raw)):
        return True
    _label_gate_log(
        entity_id,
        f"[{DAEMON_NAME}] label gate active (required={required!r}) — skipping "
        f"{kind} {entity_id}: label not present on the item (it needs both "
        f"{NEOTOMA_AGENT_TRIAGE_LABEL!r} and {required!r}; failing closed)",
    )
    return False


# ── Due-date hygiene ───────────────────────────────────────────────────────────


# Domain keyword → tag mapping for auto-tagging tasks
_DOMAIN_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"\b(payment|invoice|transfer|wage|salary|rent|yoga|therapy)\b", re.I
        ),
        "finance",
    ),
    (
        re.compile(
            r"\b(workout|gym|fitness|lift|squat|bench|deadlift|training|"
            r"reps|sets|cardio|gorilla)\b",
            re.I,
        ),
        "health",
    ),
    (
        re.compile(r"\b(deploy|release|build|ci|pipeline|docker|kubernetes)\b", re.I),
        "ops",
    ),
    (
        re.compile(r"\b(bug|fix|error|crash|exception|regression|test)\b", re.I),
        "engineering",
    ),
    (
        re.compile(r"\b(design|ux|ui|figma|wireframe|mockup|copy|content)\b", re.I),
        "product",
    ),
    (
        re.compile(r"\b(neotoma|schema|entity|migration|api|endpoint)\b", re.I),
        "neotoma",
    ),
    (
        re.compile(r"\b(agent|daemon|skill|swarm|formica|apus|tyto|anthus)\b", re.I),
        "agents",
    ),
    (re.compile(r"\b(email|newsletter|telegram|social|post|draft)\b", re.I), "comms"),
]


def _infer_domain_tags(title: str, body: str = "") -> list[str]:
    """Infer domain tags from task title and body text."""
    text = f"{title} {body}"
    tags: list[str] = []
    for pattern, tag in _DOMAIN_PATTERNS:
        if pattern.search(text) and tag not in tags:
            tags.append(tag)
    return tags


def _default_due_date(title: str, domain_tags: list[str]) -> str:
    """
    Compute a sensible default due_date for a new task.

    Rules (in priority order):
    1. finance/payment tasks → next business day
    2. ops/engineering tasks → 3 days out
    3. everything else → 7 days out
    """
    today = date.today()

    if "finance" in domain_tags:
        # Next business day (skip weekends)
        delta = timedelta(days=1)
        candidate = today + delta
        while candidate.weekday() >= 5:  # 5=Sat, 6=Sun
            candidate += timedelta(days=1)
        return candidate.isoformat()

    if "ops" in domain_tags or "engineering" in domain_tags:
        return (today + timedelta(days=3)).isoformat()

    return (today + timedelta(days=7)).isoformat()


async def apply_due_date_hygiene(entity_id: str, snapshot: dict) -> None:
    """
    T4 skill: apply due-date and domain-tag hygiene to a newly created task.

    - If due_date is missing, set a sensible default.
    - Append any inferred domain tags not already present.
    - Uses Neotoma corrections API (field-level correction, audit-safe).
    """
    if execution_eligibility(snapshot) is not ExecutionEligibility.EXECUTABLE:
        return
    if not NEOTOMA_BEARER_TOKEN:
        log.debug(
            f"[{DAEMON_NAME}] NEOTOMA_BEARER_TOKEN not set — skipping due-date hygiene"
        )
        return

    title = snapshot.get("title", "")
    body = snapshot.get("body", "") or snapshot.get("description", "")
    existing_due = snapshot.get("due_date", "")
    existing_tags: list[str] = snapshot.get("tags", []) or []
    if isinstance(existing_tags, str):
        try:
            existing_tags = json.loads(existing_tags)
        except (ValueError, TypeError):
            existing_tags = []

    corrections: list[dict] = []

    # 1. Due date
    if not existing_due:
        domain_tags = _infer_domain_tags(title, body)
        due_date = _default_due_date(title, domain_tags)
        log.info(
            f"[{DAEMON_NAME}] Hygiene: setting due_date={due_date} for task {entity_id} "
            f"(domains={domain_tags})"
        )
        corrections.append(
            {
                "entity_id": entity_id,
                "field_name": "due_date",
                "corrected_value": due_date,
                "correction_note": f"neotoma-agent: auto due-date (domain={','.join(domain_tags) or 'general'})",
            }
        )

        # 2. Domain tags (only when we're also setting due_date to avoid double-tagging)
        new_tags = [t for t in domain_tags if t not in existing_tags]
        if new_tags:
            merged_tags = existing_tags + new_tags
            corrections.append(
                {
                    "entity_id": entity_id,
                    "field_name": "tags",
                    "corrected_value": merged_tags,
                    "correction_note": f"neotoma-agent: auto domain tags ({','.join(new_tags)})",
                }
            )

    if not corrections:
        log.debug(
            f"[{DAEMON_NAME}] Hygiene: task {entity_id} already has due_date — skipping"
        )
        return

    headers = {
        "Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}",
        "Content-Type": "application/json",
    }
    # POST /correct, one field per call (there is no /corrections route).
    with httpx.Client(headers=headers, timeout=15) as client:
        for correction in corrections:
            field = correction["field_name"]
            ok = await asyncio.to_thread(
                correct_field,
                client,
                NEOTOMA_BASE_URL,
                entity_id,
                "task",
                field,
                correction["corrected_value"],
                f"neotoma-agent-hygiene-{field}-{entity_id}",
            )
            if ok:
                log.info(
                    f"[{DAEMON_NAME}] Correction applied: {field}={correction['corrected_value']!r} "
                    f"→ {entity_id}"
                )
            else:
                log.error(
                    f"[{DAEMON_NAME}] Correction NOT applied for {entity_id} field={field}"
                )


# ── T4 dispatch ───────────────────────────────────────────────────────────────


async def _spawn_claude_skill(
    skill: str,
    entity_id: str,
    snapshot: dict,
    notifier: Notifier,
) -> None:
    """
    Spawn a T4 agent via `claude --print --skill <name>` with the entity
    context piped on stdin as JSON.

    Mirrors Formica's _spawn_claude_skill — one daemon failure does not crash
    neotoma-agent; errors surface via lib/notify/.

    This is the only place neotoma-agent starts a process, so the label gate is
    checked here too: `handle_event` checks it first (so a gated item pages
    nobody), and this check makes every current and future caller bound by it.
    """
    if not _label_gate_allows(entity_id, snapshot, f"{skill} dispatch for"):
        return

    if CLAUDE_BIN is None:
        log.warning(
            f"[{DAEMON_NAME}] CLAUDE_BIN not configured and `claude` not on "
            f"PATH; skipping {skill} dispatch for {entity_id}."
        )
        notifier.send(
            f"{skill} dispatch skipped — claude binary unavailable",
            priority=Priority.WARN,
            handler=DAEMON_NAME,
        )
        return

    # Load SKILL.md — `claude --print` uses --append-system-prompt, not --skill
    # (confirmed in Tier 1 smoke test, 2026-05-25).
    ateles_root = Path(
        os.environ.get("ATELES_REPO_PATH", str(Path.home() / "repos" / "ateles"))
    )
    skill_path = ateles_root / ".claude" / "skills" / skill / "SKILL.md"
    if not skill_path.exists():
        log.error(f"[{DAEMON_NAME}] SKILL.md not found for {skill} at {skill_path}")
        notifier.send(
            f"{skill} dispatch skipped — SKILL.md not found",
            priority=Priority.WARN,
            handler=DAEMON_NAME,
        )
        return

    try:
        skill_md = skill_path.read_text(encoding="utf-8")
    except OSError as exc:
        log.error(f"[{DAEMON_NAME}] failed to read {skill_path}: {exc}")
        return

    title = snapshot.get("title", "")
    repo = snapshot.get("repository") or snapshot.get("repo") or NEOTOMA_REPO
    number = snapshot.get("number") or snapshot.get("issue_number") or ""
    prompt = (
        f"Invoke the {skill} agent per your appended system prompt.\n\n"
        f"GitHub issue {repo}#{number}: {title}\n\n"
        f"{snapshot.get('body', '')}\n\n"
        f"Work entity: {entity_id}. Target repo: {NEOTOMA_REPO}."
    )

    env_overrides = {"ATELES_PARTICIPATION_REF": entity_id}

    # The role's registered tool list sets what is loaded and pre-approved. No
    # admitted definition, or no safety hooks, means no launch.
    try:
        definition = admit_agent_definition(
            await asyncio.to_thread(AgentLoader(skill).load), skill
        )
        cmd, subprocess_env = claude_launch.job_launch(
            CLAUDE_BIN,
            allowed=definition.tools,
            system_prompt=skill_md,
            pass_env=claude_launch.ROLE_ENV_NAMES,
            env_overrides=env_overrides,
        )
    except (AgentDefinitionUnavailable, claude_launch.LaunchRefused) as exc:
        log.error(f"[{DAEMON_NAME}] {skill} launch refused for {entity_id}: {exc}")
        notifier.send(
            f"{skill} dispatch skipped — launch refused",
            priority=Priority.WARN,
            handler=DAEMON_NAME,
        )
        return

    log.info(
        f"[{DAEMON_NAME}] Spawning: claude --print --append-system-prompt <{skill}.SKILL.md> "
        f"timeout={DISPATCH_TIMEOUT_SECONDS}s entity={entity_id}"
    )

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=subprocess_env,
    )

    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(input=prompt.encode()),
            timeout=DISPATCH_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        log.error(
            f"[{DAEMON_NAME}] {skill} dispatch timed out after "
            f"{DISPATCH_TIMEOUT_SECONDS}s for {entity_id}"
        )
        notifier.send(
            f"{skill} timed out on {entity_id}",
            priority=Priority.WARN,
            handler=DAEMON_NAME,
        )
        return

    if proc.returncode == 0:
        log.info(
            f"[{DAEMON_NAME}] {skill} dispatch ok for {entity_id} "
            f"({len(stdout)}B stdout)"
        )
    else:
        stderr_text = stderr.decode("utf-8", errors="replace")[:500]
        log.error(
            f"[{DAEMON_NAME}] {skill} dispatch failed (rc={proc.returncode}) "
            f"for {entity_id}: {stderr_text}"
        )
        notifier.send(
            f"{skill} failed on {entity_id} (rc={proc.returncode})",
            priority=Priority.WARN,
            handler=DAEMON_NAME,
        )


def _snapshot_targets_neotoma_repo(snapshot: dict) -> bool:
    """
    Return True if the issue/PR snapshot looks like it targets the neotoma repo.
    Checks `repository` and `repo` fields against NEOTOMA_REPO (e.g. "markmhendrickson/neotoma").
    """
    candidates = [
        str(snapshot.get("repository", "")),
        str(snapshot.get("repo", "")),
        str(snapshot.get("github_url", "")),
    ]
    target = NEOTOMA_REPO.lower()
    return any(target in c.lower() for c in candidates if c)


# ── Event handler ─────────────────────────────────────────────────────────────


async def _live_task_snapshot(event: NeotomaEvent) -> dict | None:
    """The task's live snapshot, or None when it cannot be read.

    A snapshot `hydrate_snapshot` fetched itself is the live record. One the
    stream embedded may predate a later correction (a reset to backlog), and
    an unhydrated one is unknown; both are re-read before anything writes.
    """
    embedded = (event.raw or {}).get("snapshot")
    if event.hydrated and not (isinstance(embedded, dict) and embedded):
        return event.snapshot or {}
    fresh = NeotomaEvent(
        event_type=event.event_type,
        entity_type=event.entity_type,
        entity_id=event.entity_id,
        action=event.action,
    )
    await hydrate_snapshot(fresh)
    return fresh.snapshot if fresh.hydrated else None


async def handle_event(event: NeotomaEvent, notifier: Notifier, grants: GrantChecker) -> None:
    """
    Handle a Neotoma SSE event.

    Phase 3:
      - task.created  → due-date hygiene T4 skill
      - issue.created → log + notify (Phase 5: spawn Cicada)
      - pull_request.created → log + notify (Phase 5: spawn Vanellus)
    """
    # SSE events carry only metadata; fetch the entity snapshot so routing
    # (labels, tags, repository) sees real fields instead of an empty dict.
    await hydrate_snapshot(event)

    entity_type = event.entity_type
    entity_id = event.entity_id
    action = event.action
    snapshot = event.snapshot or {}

    log.info(f"[{DAEMON_NAME}] Event: {entity_type}/{entity_id} action={action}")

    if entity_type == "task" and action == "created":
        title = snapshot.get("title", "(untitled)")
        log.info(f"[{DAEMON_NAME}] Task created: {title[:80]} ({entity_id})")
        if DUE_DATE_HYGIENE_ENABLED:
            # Hygiene writes, so it acts only on the live record. A snapshot
            # the stream embedded can predate a reset to backlog; an unread
            # one is {} — NOT "a task with no due date".
            live = await _live_task_snapshot(event)
            if live is None:
                log.warning(
                    f"[{DAEMON_NAME}] task {entity_id} live record could not be "
                    "read — skipping due-date hygiene rather than writing on "
                    "unknown fields"
                )
            elif (is_backlog(live.get("status"))
                  or execution_eligibility(live) is not ExecutionEligibility.EXECUTABLE):
                # Parked by planning: a default due date would turn a kept
                # task into due/overdue alerts, and inferred tags would decide
                # its route when it is moved back to pending.
                log.info(
                    f"[{DAEMON_NAME}] task {entity_id} is in the backlog "
                    "— skipping due-date hygiene"
                )
            else:
                await apply_due_date_hygiene(entity_id, live)

    elif entity_type == "issue" and action == "created":
        title = snapshot.get("title", "(untitled)")
        audience = snapshot.get("audience", "?")
        if not _issue_has_triage_label(snapshot):
            log.debug(
                f"[{DAEMON_NAME}] Issue {entity_id} skipped — "
                f"missing label {NEOTOMA_AGENT_TRIAGE_LABEL!r}"
            )
            return
        if not _label_gate_allows(entity_id, snapshot, "issue"):
            return
        notifier.send(
            f"New issue [{audience}]: {title[:80]}\n  {entity_id}",
            priority=Priority.INFO,
            handler=DAEMON_NAME,
        )
        if not _snapshot_targets_neotoma_repo(snapshot):
            log.debug(
                f"[{DAEMON_NAME}] Issue {entity_id} not in neotoma repo — "
                "skipping Cicada dispatch"
            )
            return
        if grants.is_suspended():
            log.warning(f"[{DAEMON_NAME}] Grant suspended — skipping Cicada for {entity_id}")
            return
        if DRY_RUN:
            log.info(
                f"[{DAEMON_NAME}] DRY RUN — skipping Cicada dispatch for {entity_id}"
            )
            return
        await _spawn_claude_skill(CICADA_SKILL, entity_id, snapshot, notifier)

    elif entity_type == "pull_request" and action == "created":
        title = snapshot.get("title", "(untitled)")
        if not _issue_has_triage_label(snapshot):
            log.debug(
                f"[{DAEMON_NAME}] PR {entity_id} skipped — "
                f"missing label {NEOTOMA_AGENT_TRIAGE_LABEL!r}"
            )
            return
        if not _label_gate_allows(entity_id, snapshot, "pull_request"):
            return
        notifier.send(
            f"New PR: {title[:80]}\n  {entity_id}",
            priority=Priority.INFO,
            handler=DAEMON_NAME,
        )
        if not _snapshot_targets_neotoma_repo(snapshot):
            log.debug(
                f"[{DAEMON_NAME}] PR {entity_id} not in neotoma repo — "
                "skipping Vanellus dispatch"
            )
            return
        if grants.is_suspended():
            log.warning(f"[{DAEMON_NAME}] Grant suspended — skipping Vanellus for {entity_id}")
            return
        if DRY_RUN:
            log.info(
                f"[{DAEMON_NAME}] DRY RUN — skipping Vanellus dispatch for {entity_id}"
            )
            return
        await _spawn_claude_skill(VANELLUS_SKILL, entity_id, snapshot, notifier)


# ── Main ──────────────────────────────────────────────────────────────────────


def _enforce_grant_status(grants: GrantChecker) -> None:
    """Exit when the grant cannot be read or is revoked; warn when suspended.

    An unreadable grant is reported as such, never as a revocation, so the
    operator is not sent to restore a grant that was never revoked.
    """
    problem = grants.read_problem()
    if problem:
        log.error(
            f"[{DAEMON_NAME}] Agent grant could not be read ({problem}); not starting. "
            "Check NEOTOMA_BEARER_TOKEN, Neotoma reachability and that an agent_grant "
            "exists for this sub."
        )
        sys.exit(1)
    if grants.is_revoked():
        log.error(f"[{DAEMON_NAME}] Agent grant is revoked — daemon cannot start.")
        sys.exit(1)
    if grants.is_suspended():
        log.warning(f"[{DAEMON_NAME}] Agent grant is suspended — dispatch disabled.")


async def main() -> None:
    log.info(f"[{DAEMON_NAME}] Starting up...")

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

    # 2b. Check agent_grant status
    grants = GrantChecker(agent_def.aauth_sub).load()
    _enforce_grant_status(grants)

    # 3. Load notification rubric
    notifier = Notifier.from_neotoma()

    log.info(
        f"[{DAEMON_NAME}] Due-date hygiene: {'enabled' if DUE_DATE_HYGIENE_ENABLED else 'disabled'}"
    )
    log.info(
        f"[{DAEMON_NAME}] Dispatch: dry_run={DRY_RUN} "
        f"claude_bin={CLAUDE_BIN or '<not-found>'} "
        f"timeout={DISPATCH_TIMEOUT_SECONDS}s"
    )
    log.info(
        f"[{DAEMON_NAME}] triage_label={NEOTOMA_AGENT_TRIAGE_LABEL!r} "
        f"swarm_require_label={label_gate.required_label() or '<unset>'!r}"
    )

    notifier.send(
        f"{DAEMON_NAME} started (Phase 3: due-date hygiene + issue/PR skeleton)",
        priority=Priority.INFO,
        handler=DAEMON_NAME,
    )

    # 4. Subscribe to SSE events
    sse = SSEClient(
        entity_types=SUBSCRIBE_ENTITY_TYPES,
        handler_name=DAEMON_NAME,
    )

    async def dispatch(event: NeotomaEvent) -> None:
        await handle_event(event, notifier, grants)

    log.info(f"[{DAEMON_NAME}] Subscribing to SSE: {SUBSCRIBE_ENTITY_TYPES}")
    await sse.stream(dispatch)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info(f"[{DAEMON_NAME}] Stopped by operator.")
