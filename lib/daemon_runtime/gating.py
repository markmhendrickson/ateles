"""
lib/daemon_runtime/gating.py — Confidence × blast-radius execution gate.

Implements the swarm execution-gating doctrine (see Neotoma execution_policy
ent_dfce6edecefe3eb7fc9e0337 and confidence_rubric ent_22fd6f25159f1f2689726780)
as enforceable code for daemons that dispatch or execute tasks.

The gate is two-axis:

    confidence (0..1, agent self-scored)  ×  blast_radius (low | high | never)

    high confidence + low blast   → AUTO_EXECUTE
    everything else               → CHECKPOINT (blocking PLAN; await operator)

``BlastRadius.NEVER`` is a third tier, not a louder HIGH. HIGH means "risky
enough that a human should look"; a HIGH action can still auto-execute once a
recurring series clears ``auto_execute_after_n_successful_recurrences``. NEVER
means **an agent structurally cannot do this** — the swarm does not hold the
credential, the consent, or the standing to act. No number of prior successes
changes that, so NEVER bypasses the recurrence path entirely rather than
scoring above a threshold (ateles#715).

Two action types resolve to NEVER:

  * ``operator_only`` — the task schema's own marking for consent-gated and
    irreversible-outward work.
  * any action type present in neither ``low_blast_action_types`` nor
    ``high_blast_action_types``, when the policy's ``blast_radius_default``
    has not been widened. An unclassified action type is a missing
    classification, not a safe one; it logs a warning naming the value.

Per-agent overrides (e.g. Monedula-strict ent_c7f81385afbd993db3dd11ff) pin
financial actions to always-checkpoint by setting confidence_threshold=1.0 and
blast_radius_default=high.

Recurring tasks earn autonomy: after `auto_execute_after_n_successful_recurrences`
clean cycles of the same recurrence series, a below-threshold confidence may still
auto-execute (the prior_executions_successful rubric signal).

This module is intentionally dependency-light: it reuses the httpx + bearer-token
pattern from agent_loader and never raises on Neotoma being unreachable — it
fails CLOSED (defaults to CHECKPOINT) so a missing policy never lets a high-blast
action through unreviewed.
"""

from __future__ import annotations

import logging
import os
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable

import httpx

from .neotoma_transient import call_with_transient_retry

log = logging.getLogger(__name__)

NEOTOMA_BASE_URL = os.environ.get(
    "NEOTOMA_BASE_URL", "https://neotoma.markmhendrickson.com"
)
NEOTOMA_BEARER_TOKEN = os.environ.get("NEOTOMA_BEARER_TOKEN", "")

# Canonical default policy + rubric (overridable via env for tests / forks)
DEFAULT_POLICY_ID = os.environ.get(
    "EXECUTION_POLICY_DEFAULT_ID", "ent_dfce6edecefe3eb7fc9e0337"
)
CONFIDENCE_RUBRIC_ID = os.environ.get(
    "CONFIDENCE_RUBRIC_ID", "ent_22fd6f25159f1f2689726780"
)

# Conservative fallbacks used only when the policy entity can't be loaded.
_FALLBACK_THRESHOLD = 0.85
# Action types treated as high blast radius when a policy doesn't say otherwise.
_FALLBACK_HIGH_BLAST = frozenset(
    {
        "git_push",
        "open_or_merge_pr",
        "open_pr",
        "merge_pr",
        "payment",
        "transfer",
        "wage",
        "invoice_pay",
        "send_external_comms",
        "publish",
        "release",
        "delete_entity_or_data",
        "external_api_write",
        # Defense in depth (ateles#715). `operator_only` is resolved to
        # BlastRadius.NEVER before these sets are consulted, so this entry is
        # unreachable in normal operation. It is here so that a future refactor
        # which loses the NEVER tier degrades this action type to HIGH rather
        # than back to the LOW default that caused the original fail-open.
        "operator_only",
    }
)

# Action types treated as LOW blast when a policy can't be loaded. Mirrors the
# default execution_policy entity's `low_blast_action_types`.
#
# Before ateles#715 this set did not exist: the fallback policy carried an
# EMPTY low set and relied on `blast_radius_default` = LOW to wave everything
# through. Once an unclassified action type stopped defaulting to LOW, that
# emptiness would have failed *every* action closed whenever Neotoma was
# unreachable — turning a policy-fetch blip into a swarm-wide halt. Naming the
# genuinely-low actions keeps the fallback conservative about the unknown
# without being useless about the known.
_FALLBACK_LOW_BLAST = frozenset(
    {
        "local_edit",
        "draft",
        "neotoma_read",
        "neotoma_internal_entity_update",
        "compute_only_analysis",
    }
)


# Action types that an agent structurally cannot perform, regardless of
# confidence or prior successes. These resolve to BlastRadius.NEVER, which the
# gate refuses to auto-execute on every path including recurrence graduation.
#
# `operator_only` is the task schema's marking for consent-gated and
# irreversible-outward work (credential handling, payments, external comms).
# Before ateles#715 it was in neither blast set, so `blast_radius_for()` fell
# through to `blast_radius_default` = LOW and the field contributed nothing —
# the more confident an authoring agent was that a task needed a human, the
# more certainly it auto-executed.
NEVER_AUTO_EXECUTE_ACTION_TYPES = frozenset({"operator_only"})

# Reason prefixes the gate writes on a NEVER-tier hold (ateles#1599). A type in
# NEVER_AUTO_EXECUTE_ACTION_TYPES is reserved to the operator; any other NEVER
# decision comes from a gap in the policy (an unclassified or missing action
# type under a fail-closed default), which needs a classification, not a person
# doing the work. `execution/scripts/decision_queue.py` reads both prefixes.
OPERATOR_ONLY_REASON = (
    "operator-only action — never auto-executable at any "
    "confidence or recurrence count"
)
UNCLASSIFIED_REASON_PREFIX = "unclassified action type"


def never_tier_reason(action_type: str | None) -> str:
    """One-line reason for a NEVER-tier hold, telling reserved from unclassified."""
    at = (action_type or "").strip().lower()
    if at in NEVER_AUTO_EXECUTE_ACTION_TYPES:
        return OPERATOR_ONLY_REASON
    named = repr(at) if at else "(none declared)"
    return (
        f"{UNCLASSIFIED_REASON_PREFIX} {named} — the execution policy does not "
        "classify it, so it is held until the policy classifies it"
    )


class BlastRadius(str, Enum):
    LOW = "low"
    HIGH = "high"
    #: Never auto-executable. Not "very high" — a distinct tier that no
    #: confidence score and no number of clean recurrences can clear.
    NEVER = "never"


class CheckpointPosture(str, Enum):
    """Per-boundary posture when a checkpoint's *check itself* errors out
    (exception, timeout, unloadable policy/deps, malformed response) — NOT
    the same as the check running cleanly and returning "blocked".

    OPEN   — proceed, but always log (never a silent degrade).
    CLOSED — block, file a checkpoint_brief, notify, and wait for an
             operator verdict (never a silent hang, never a silent proceed).

    Absent from a policy's ``checkpoint_postures`` map == OPEN (additive;
    matches today's behavior with zero config, per ateles#350).
    """

    OPEN = "open"
    CLOSED = "closed"


# Boundaries that are fail-closed by default when a policy doesn't override
# them via ``checkpoint_postures``. Per ateles#350 (PM ent_9fad4e409e3fe3ed48e0b599,
# arch ADR ent_7ea55d51d88553f358bc29f0): pre_merge is included because
# `_required_ci_state`'s live call site (execution/daemons/apis/swarm_dispatch.py
# — the pre-merge CI-status check) reaches merged code under
# APIS_AUTONOMY_AUTO_MERGE=1, so fail-open there is unacceptable.
# Session-integrity hooks are deliberately NOT in this set — they stay open.
DEFAULT_CLOSED_BOUNDARIES = frozenset(
    {
        "pre_payment",
        "pre_release",
        "pre_comms",
        "pre_irreversible",
        "pre_merge",
    }
)


class GateAction(str, Enum):
    AUTO_EXECUTE = "auto_execute"
    CHECKPOINT = "checkpoint_plan_approval"
    CHECKPOINT_WITH_ALTERNATIVES = "checkpoint_plan_approval_with_alternatives"


@dataclass
class ExecutionPolicy:
    """Subset of an execution_policy entity relevant to the runtime gate."""

    entity_id: str = ""
    title: str = ""
    confidence_threshold: float = _FALLBACK_THRESHOLD
    blast_radius_default: BlastRadius = BlastRadius.LOW
    auto_execute_after_n_successful_recurrences: int | None = None
    high_blast_action_types: frozenset[str] = field(
        default_factory=lambda: frozenset(_FALLBACK_HIGH_BLAST)
    )
    low_blast_action_types: frozenset[str] = field(
        default_factory=lambda: frozenset(_FALLBACK_LOW_BLAST)
    )
    checkpoint_postures: dict[str, CheckpointPosture] = field(default_factory=dict)
    loaded: bool = False  # False = using fallbacks (Neotoma unreachable)
    # Canonical content/revision fingerprint of the entity record used to make
    # the gate decision.  Checkpoint release re-reads the policy and requires
    # this exact value so a same-id policy edit cannot inherit old authority.
    authorization_revision: str = ""

    def blast_radius_for(self, action_type: str | None) -> BlastRadius:
        """Classify an action type's blast radius under this policy.

        Resolution order (ateles#715):

        1. ``NEVER_AUTO_EXECUTE_ACTION_TYPES`` wins over every policy set. A
           policy cannot demote ``operator_only`` by listing it as low blast —
           that is not a tuning knob, it is the marking that says an agent
           structurally cannot do the work.
        2. Explicit ``low_blast_action_types`` / ``high_blast_action_types``.
        3. An action type in *neither* set is **unrecognized**: it logs a
           warning naming the value and resolves to NEVER — never silently to
           LOW, and not to ``blast_radius_default`` either, since that default
           is what produced the ateles#715 fail-open. A missing classification
           is a gap in the policy, and the safe reading of a gap is that
           nobody has vouched for this action being agent-executable.
        4. Absent/empty ``action_type`` keeps the policy default — that is the
           "nothing was declared" case the default exists for, distinct from
           "something was declared and nobody classified it".
        """
        if action_type:
            at = action_type.strip().lower()
            if at in NEVER_AUTO_EXECUTE_ACTION_TYPES:
                return BlastRadius.NEVER
            if at in self.low_blast_action_types:
                return BlastRadius.LOW
            if at in self.high_blast_action_types:
                return BlastRadius.HIGH
            # Declared, but classified by neither set. Fail closed and say so.
            log.warning(
                "[gating] unrecognized action_type %r under policy %r — "
                "present in neither low_blast_action_types nor "
                "high_blast_action_types; treating as never-auto-executable. "
                "Add it to one of the policy's action-type sets to classify it.",
                at,
                self.entity_id or "(fallback)",
            )
            return BlastRadius.NEVER
        # No action type declared at all → the policy's default.
        return self.blast_radius_default

    def posture_for(self, boundary: str | None) -> CheckpointPosture:
        """Resolve a checkpoint boundary's on-check-failure posture.

        Explicit ``checkpoint_postures[boundary]`` wins. Otherwise a
        boundary in ``DEFAULT_CLOSED_BOUNDARIES`` is CLOSED; every other
        (including unrecognized/absent) boundary is OPEN — additive, no
        behavior change for boundaries nobody has configured (ateles#350).
        """
        if boundary:
            b = boundary.strip().lower()
            if b in self.checkpoint_postures:
                return self.checkpoint_postures[b]
            if b in DEFAULT_CLOSED_BOUNDARIES:
                return CheckpointPosture.CLOSED
        return CheckpointPosture.OPEN


@dataclass
class GateDecision:
    action: GateAction
    blast_radius: BlastRadius
    confidence: float
    threshold: float
    policy_id: str
    reason: str
    # True when `confidence` is the fail-closed default because no producer
    # ever scored this task (ateles#902), as opposed to a real score that
    # happens to be low. Callers must not let the two read the same: an
    # unscored task says so; a scored-low task keeps saying "low confidence".
    confidence_unscored: bool = False
    # Who produced `confidence`, when a producer did: "" for a score the task
    # already carried or a mechanical estimate, the producer's name for a score
    # obtained ahead of the gate (apis producer_confidence, ateles#1142). Lets a
    # producer score be told apart from an estimate on the record.
    confidence_source: str = ""
    # A prior ruling may suppress another planning hold. It never grants the
    # external effect or changes the action to AUTO_EXECUTE.
    planning_hold_satisfied: bool = False
    ruling_outcome: str = ""
    ruling_reason: str = ""

    @property
    def may_auto_execute(self) -> bool:
        """Only an AUTO_EXECUTE decision outside the never tier can dispatch."""
        return (
            self.action == GateAction.AUTO_EXECUTE
            and self.blast_radius != BlastRadius.NEVER
        )


@dataclass(frozen=True)
class OperatorRuling:
    """A ruling extracted from an authenticated checkpoint resolution."""

    task_entity_id: str
    action_type: str
    task_revision: str
    expires_at: str
    permission_scope: str
    observation_id: str


@dataclass(frozen=True)
class RulingMatch:
    outcome: str
    reason: str


def match_operator_ruling(
    task_entity_id: str,
    action_type: str,
    task_revision: str,
    rulings: list[OperatorRuling] | None,
    *,
    now: datetime | None = None,
) -> RulingMatch:
    """Match a trusted ruling on exact task, action, revision, scope and time.

    ``None`` means the complete evidence set could not be read. A malformed
    row makes the whole set unknown, even if another row appears to match.
    This function never inspects task prose or grants execution permission.
    """
    if not isinstance(rulings, list):
        return RulingMatch("refused", "operator ruling list unreadable")
    if not all(isinstance(value, str) and value for value in (
        task_entity_id, action_type, task_revision
    )):
        return RulingMatch("refused", "task, action or revision missing")
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        return RulingMatch("refused", "comparison time has no timezone")
    matched = False
    for ruling in rulings:
        if not isinstance(ruling, OperatorRuling):
            return RulingMatch("refused", "operator ruling record malformed")
        if not all(isinstance(value, str) and value for value in (
            ruling.task_entity_id, ruling.action_type, ruling.task_revision,
            ruling.expires_at, ruling.permission_scope, ruling.observation_id,
        )):
            return RulingMatch("refused", "operator ruling field missing")
        if ruling.permission_scope not in {"prepare", "external_effect"}:
            return RulingMatch("refused", "operator ruling scope unrecognized")
        try:
            expires = datetime.fromisoformat(ruling.expires_at.replace("Z", "+00:00"))
        except ValueError:
            return RulingMatch("refused", "operator ruling expiry malformed")
        if expires.tzinfo is None:
            return RulingMatch("refused", "operator ruling expiry has no timezone")
        if (
            ruling.task_entity_id == task_entity_id
            and ruling.action_type == action_type
            and ruling.task_revision == task_revision
            and ruling.permission_scope == "prepare"
            and expires > instant
        ):
            matched = True
    if matched:
        return RulingMatch("matched", "authenticated preparation ruling matches")
    return RulingMatch("not_matched", "no applicable unexpired preparation ruling")

def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def entity_record_digest(record: dict) -> str:
    """Fingerprint a complete Neotoma entity revision deterministically."""
    return hashlib.sha256(_canonical_json(record).encode()).hexdigest()


def execution_policy_revision(policy: ExecutionPolicy) -> str:
    """Return the loaded entity revision, or a deterministic fallback revision."""
    if policy.authorization_revision:
        return policy.authorization_revision
    content = {
        "entity_id": policy.entity_id,
        "title": policy.title,
        "confidence_threshold": policy.confidence_threshold,
        "blast_radius_default": policy.blast_radius_default.value,
        "auto_execute_after_n_successful_recurrences": (
            policy.auto_execute_after_n_successful_recurrences
        ),
        "high_blast_action_types": sorted(policy.high_blast_action_types),
        "low_blast_action_types": sorted(policy.low_blast_action_types),
        "checkpoint_postures": {
            key: value.value
            for key, value in sorted(policy.checkpoint_postures.items())
        },
        "loaded": policy.loaded,
    }
    return hashlib.sha256(_canonical_json(content).encode()).hexdigest()


def _parse_policy(entity_id: str, data: dict) -> ExecutionPolicy:
    snap = (data.get("snapshot") or {}).get("snapshot") or data.get("snapshot") or data

    def _as_set(v) -> frozenset[str]:
        if isinstance(v, str):
            import json as _json

            try:
                v = _json.loads(v)
            except (ValueError, TypeError):
                return frozenset()
        if isinstance(v, list):
            return frozenset(str(x).strip().lower() for x in v if x)
        return frozenset()

    threshold = snap.get("confidence_threshold", _FALLBACK_THRESHOLD)
    try:
        threshold = float(threshold)
    except (TypeError, ValueError):
        threshold = _FALLBACK_THRESHOLD

    radius_default = str(snap.get("blast_radius_default", "low")).strip().lower()
    if radius_default == "never":
        default_br = BlastRadius.NEVER
    elif radius_default == "high":
        default_br = BlastRadius.HIGH
    else:
        default_br = BlastRadius.LOW

    n_recur = snap.get("auto_execute_after_n_successful_recurrences")
    try:
        n_recur = int(n_recur) if n_recur is not None else None
    except (TypeError, ValueError):
        n_recur = None

    high = _as_set(snap.get("high_blast_action_types")) or frozenset(
        _FALLBACK_HIGH_BLAST
    )
    low = _as_set(snap.get("low_blast_action_types")) or frozenset(_FALLBACK_LOW_BLAST)
    postures = _parse_checkpoint_postures(snap.get("checkpoint_postures"), entity_id)

    return ExecutionPolicy(
        entity_id=entity_id,
        title=str(snap.get("title", "")),
        confidence_threshold=threshold,
        blast_radius_default=default_br,
        auto_execute_after_n_successful_recurrences=n_recur,
        high_blast_action_types=high,
        low_blast_action_types=low,
        checkpoint_postures=postures,
        loaded=True,
        authorization_revision=entity_record_digest(data),
    )


class InvalidCheckpointPosture(ValueError):
    """Raised when an execution_policy declares a checkpoint posture outside
    {open, closed}. Fails HARD at policy-load time (per ateles#350 spec) —
    a typo'd posture must never silently resolve to a default, since that
    could turn an intended `closed` boundary into a silent `open`.
    """


def _parse_checkpoint_postures(
    raw: object, policy_entity_id: str
) -> dict[str, CheckpointPosture]:
    if raw is None:
        return {}
    if isinstance(raw, str):
        import json as _json

        try:
            raw = _json.loads(raw)
        except (ValueError, TypeError):
            return {}
    if not isinstance(raw, dict):
        return {}

    postures: dict[str, CheckpointPosture] = {}
    for boundary, value in raw.items():
        v = str(value).strip().lower()
        try:
            postures[str(boundary).strip().lower()] = CheckpointPosture(v)
        except ValueError:
            allowed = ", ".join(p.value for p in CheckpointPosture)
            raise InvalidCheckpointPosture(
                f"execution_policy {policy_entity_id!r}: checkpoint_postures"
                f"[{boundary!r}] = {value!r} is not a valid posture "
                f"(allowed: {allowed})"
            ) from None
    return postures


def _fetch_entity(entity_id: str) -> dict | None:
    if not NEOTOMA_BEARER_TOKEN:
        return None
    url = f"{NEOTOMA_BASE_URL}/entities/{entity_id}"
    def _read() -> dict:
        resp = httpx.get(
            url,
            headers={"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"},
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json()

    try:
        # Timeouts / connection errors get two bounded retries; an HTTP error
        # status is raised at once.  All attempts failing logs and returns None.
        return call_with_transient_retry(_read, label=f"read of entity {entity_id}")
    except Exception as exc:  # noqa: BLE001 — fail closed, never crash dispatch
        log.warning(f"[gating] could not fetch entity {entity_id}: {exc}")
        return None


def _fetch_entity_observations(entity_id: str, *, limit: int = 100) -> list[dict]:
    return fetch_entity_observations_strict(entity_id, limit=limit) or []


def fetch_entity_observations_strict(
    entity_id: str, *, limit: int = 100
) -> list[dict] | None:
    """Complete observations of an entity, or ``None`` on an uncertain read.

    Ownership decisions cannot trust one page of a paginated history. Validate
    every page against the same reported total and recheck the first page after
    a multi-page read so observed page drift denies rather than omits evidence.
    """
    if (
        not NEOTOMA_BEARER_TOKEN
        or not isinstance(limit, int)
        or isinstance(limit, bool)
        or limit <= 0
    ):
        return None

    def read_page(offset: int) -> tuple[list[dict], int]:
        # Only the request itself is retried, and only on a timeout or a
        # connection error; an HTTP status and every consistency check below
        # still fail closed at once.
        resp = call_with_transient_retry(
            lambda: httpx.get(
                f"{NEOTOMA_BASE_URL}/entities/{entity_id}/observations",
                headers={"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"},
                params={"limit": limit, "offset": offset},
                timeout=10,
            ),
            label=f"observations read of entity {entity_id} (offset {offset})",
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, dict):
            raise ValueError("observation response is not an object")
        rows = data.get("observations")
        total = data.get("total")
        if (
            not isinstance(rows, list)
            or not isinstance(total, int)
            or isinstance(total, bool)
            or total < 0
            or data.get("limit") != limit
            or data.get("offset") != offset
            or offset > total
            or len(rows) != min(limit, total - offset)
        ):
            raise ValueError("observation page metadata is incomplete or inconsistent")
        return rows, total

    try:
        observations: list[dict] = []
        seen_ids: set[str] = set()
        total: int | None = None
        first_page: list[dict] | None = None
        while total is None or len(observations) < total:
            page, reported_total = read_page(len(observations))
            if total is None:
                total = reported_total
                first_page = page
            elif reported_total != total:
                raise ValueError("observation count changed during pagination")
            for item in page:
                observation_id = item.get("id") if isinstance(item, dict) else None
                if (
                    not isinstance(observation_id, str)
                    or not observation_id
                    or observation_id in seen_ids
                ):
                    raise ValueError("observation row is malformed or repeated")
                seen_ids.add(observation_id)
            observations.extend(page)
        if total > limit and read_page(0) != (first_page, total):
            raise ValueError("observation first page changed during pagination")
        return observations
    except Exception as exc:  # noqa: BLE001
        log.warning("[gating] could not read observations for %s: %s", entity_id, exc)
        return None


def fetch_entity_user_id(entity_id: str) -> str | None:
    """Resolve exact tenant provenance from immutable observation ownership.

    Missing or malformed ownership on any returned observation is ambiguous;
    callers must not silently choose a different row's tenant.
    """
    observations = _fetch_entity_observations(entity_id)
    if not observations or any(
        not isinstance(item, dict)
        or not isinstance(item.get("user_id"), str)
        or not item["user_id"]
        for item in observations
    ):
        return None
    user_ids = {item["user_id"] for item in observations}
    return next(iter(user_ids)) if len(user_ids) == 1 else None


_OWNER_UUID_PATTERN = re.compile(
    r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
)


def read_verified_entity_owner(
    entity_id: str, record: dict | None, *, expected_user_id: str | None = None
) -> str | None:
    """Bind an entity to complete observation ownership and deny snapshot conflicts."""
    if not isinstance(record, dict):
        return None
    owner = fetch_entity_user_id(entity_id)
    if (
        not isinstance(owner, str)
        or not _OWNER_UUID_PATTERN.fullmatch(owner)
        or (expected_user_id is not None and owner != expected_user_id)
    ):
        return None
    current = record
    while isinstance(current, dict):
        if "user_id" in current and current["user_id"] != owner:
            return None
        current = current.get("snapshot")
    return owner


def load_policy(policy_id: str | None = None) -> ExecutionPolicy:
    """
    Load an execution_policy entity. Returns a fallback policy (loaded=False)
    when Neotoma is unreachable OR malformed, so the gate always functions
    (fails closed) and callers never need their own try/except around this.

    A policy with an invalid `checkpoint_postures` entry (see
    `InvalidCheckpointPosture`) is a config error the operator must fix, but
    it must not itself crash whatever daemon happened to call load_policy()
    next — that would turn a typo in an unrelated boundary's posture into an
    outage of the whole gate. We log it loudly (visible, with the
    allowed-values hint from `_parse_checkpoint_postures`) and degrade to the
    same conservative fallback used for an unreachable policy.
    """
    pid = policy_id or DEFAULT_POLICY_ID
    data = _fetch_entity(pid)
    if data is None:
        log.warning(
            f"[gating] policy {pid} unavailable — using conservative fallback "
            "(threshold=%.2f, default blast=low, unknown actions→default)",
            _FALLBACK_THRESHOLD,
        )
        return ExecutionPolicy(entity_id=pid, loaded=False)
    try:
        return _parse_policy(pid, data)
    except InvalidCheckpointPosture as exc:
        log.error(
            f"[gating] policy {pid} has an invalid checkpoint_postures entry "
            f"— using conservative fallback until fixed: {exc}"
        )
        return ExecutionPolicy(entity_id=pid, loaded=False)


def resolve_policy_for_agent(
    assigned_to: str | None,
    *,
    agent_policy_overrides: dict[str, str] | None = None,
) -> ExecutionPolicy:
    """
    Resolve the policy that governs a task assigned to `assigned_to`.

    `agent_policy_overrides` maps agent name → override execution_policy entity id.
    Monedula is wired by default to its strict override; callers may pass their
    own map (e.g. loaded from Neotoma) to avoid hardcoding.
    """
    overrides = {
        "monedula": os.environ.get(
            "MONEDULA_POLICY_ID", "ent_c7f81385afbd993db3dd11ff"
        ),
    }
    if agent_policy_overrides:
        overrides.update({k.lower(): v for k, v in agent_policy_overrides.items()})

    if assigned_to and assigned_to.strip().lower() in overrides:
        return load_policy(overrides[assigned_to.strip().lower()])
    return load_policy(DEFAULT_POLICY_ID)


def _evaluate_gate_matrix(
    *,
    confidence: float,
    action_type: str | None,
    policy: ExecutionPolicy,
    successful_recurrences: int = 0,
    confidence_unscored: bool = False,
) -> GateDecision:
    """
    Apply the gate matrix. Returns a GateDecision.

    Auto-execute requires high confidence AND low blast radius — UNLESS the task
    is a recurring series that has cleared the policy's recurrence-graduation
    count (and the policy enables graduation, i.e. n is not None).

    ``BlastRadius.NEVER`` short-circuits before any of that (ateles#715). It is
    checked first and returns unconditionally, so no confidence score, no
    threshold tuning, and no number of clean recurrences can produce
    AUTO_EXECUTE for it. That is the whole point of the tier: `operator_only`
    does not mean "risky", it means an agent cannot do this — and a hundred
    prior successes do not hand the swarm a credential it was designed not to
    hold.

    ``confidence_unscored`` (ateles#902): True when no producer ever scored
    this task, so `confidence` is either the fail-closed default (0.0) or a
    mechanical approximation (`confidence_scoring.score_confidence`) filled
    in ahead of this call — never an agent's own judgment. It changes ONLY
    the REASON text on a CHECKPOINT*/AUTO_EXECUTE decision, stamping
    `GateDecision.confidence_unscored` so "never scored" and "scored low"
    never again read identically to the operator. It does NOT gate the
    action axis: a well-specified, unscored, LOW-blast task can still clear
    `confidence_threshold` on its mechanical score and AUTO_EXECUTE exactly
    as it would if an agent had scored it — this flag does not force a
    checkpoint. Fail-closed is preserved by the blast-radius axis alone:
    ``NEVER`` never auto-executes regardless of this flag (see above), and a
    HIGH-blast unscored task still checkpoints because the fallback
    mechanical score does not clear HIGH's bar, not because of this flag.
    """
    blast = policy.blast_radius_for(action_type)
    threshold = policy.confidence_threshold
    high_conf = confidence >= threshold

    # Never-auto-executable: returns before the confidence axis and before
    # recurrence graduation are consulted at all.
    if blast == BlastRadius.NEVER:
        return GateDecision(
            action=GateAction.CHECKPOINT,
            blast_radius=blast,
            confidence=confidence,
            threshold=threshold,
            policy_id=policy.entity_id,
            reason=never_tier_reason(action_type),
            confidence_unscored=confidence_unscored,
        )

    # Recurrence graduation: a proven recurring series may auto-execute below
    # threshold, but ONLY when the policy enables it (n is not None) and the
    # action is not high blast (money/publish never graduate — those policies
    # set n=None).
    graduated = (
        policy.auto_execute_after_n_successful_recurrences is not None
        and successful_recurrences >= policy.auto_execute_after_n_successful_recurrences
        and blast == BlastRadius.LOW  # NEVER and HIGH never graduate
    )

    if blast == BlastRadius.LOW and (high_conf or graduated):
        reason = (
            "high confidence, low blast radius"
            if high_conf
            else f"recurrence-graduated ({successful_recurrences} clean cycles)"
        )
        return GateDecision(
            action=GateAction.AUTO_EXECUTE,
            blast_radius=blast,
            confidence=confidence,
            threshold=threshold,
            policy_id=policy.entity_id,
            reason=reason,
            confidence_unscored=confidence_unscored,
        )

    # Otherwise: checkpoint. Low-confidence + high-blast also proposes alternatives.
    # An unscored task gets a distinct reason (ateles#902): a producer never
    # judged it, and that must not read as the judgment "low confidence" claims
    # to be. The wording says what is true after Part 2 — a score is present and
    # it is mechanical — rather than claiming no confidence was recorded, which
    # the mechanical score contradicts.
    if not high_conf and blast == BlastRadius.HIGH:
        reason = (
            "not scored by a producer (score is a mechanical estimate) and "
            "high blast radius — propose alternatives"
            if confidence_unscored
            else "low confidence and high blast radius — propose alternatives"
        )
        return GateDecision(
            action=GateAction.CHECKPOINT_WITH_ALTERNATIVES,
            blast_radius=blast,
            confidence=confidence,
            threshold=threshold,
            policy_id=policy.entity_id,
            reason=reason,
            confidence_unscored=confidence_unscored,
        )

    if blast == BlastRadius.HIGH:
        reason = "high blast radius — operator approval required"
    elif confidence_unscored:
        reason = "not scored by a producer — score is a mechanical estimate"
    else:
        reason = "below confidence threshold"
    return GateDecision(
        action=GateAction.CHECKPOINT,
        blast_radius=blast,
        confidence=confidence,
        threshold=threshold,
        policy_id=policy.entity_id,
        reason=reason,
        confidence_unscored=confidence_unscored,
    )


def evaluate_gate(
    *,
    confidence: float,
    action_type: str | None,
    policy: ExecutionPolicy,
    successful_recurrences: int = 0,
    confidence_unscored: bool = False,
    task: dict | None = None,
    task_revision: str | None = None,
    operator_rulings: list[OperatorRuling] | None = None,
    now: datetime | None = None,
) -> GateDecision:
    """Evaluate the action, then check whether its planning hold was ruled on."""
    decision = _evaluate_gate_matrix(
        confidence=confidence,
        action_type=action_type,
        policy=policy,
        successful_recurrences=successful_recurrences,
        confidence_unscored=confidence_unscored,
    )
    if task is None:
        return decision
    result = match_operator_ruling(
        task.get("entity_id"), action_type, task_revision,
        operator_rulings, now=now,
    )
    decision.ruling_reason = result.reason
    decision.ruling_outcome = result.outcome
    decision.planning_hold_satisfied = (
        result.outcome == "matched" and decision.action != GateAction.AUTO_EXECUTE
    )
    return decision


CHECKPOINT_AUTHORIZATION_VERSION = 2
_TRUSTED_AAUTH_TIERS = frozenset({"software", "operator_attested", "hardware"})
CHECKPOINT_REQUIRED_APPROVER_SUB = os.environ.get(
    "APIS_CHECKPOINT_REQUIRED_APPROVER_SUB", "ateles@ateles-swarm"
).strip()
CHECKPOINT_REQUIRED_APPROVER_JKT = os.environ.get(
    "APIS_CHECKPOINT_REQUIRED_APPROVER_JKT", ""
).strip()
CHECKPOINT_PRODUCER_JKT = os.environ.get("APIS_CHECKPOINT_PRODUCER_JKT", "").strip()


def _checkpoint_producer_http_signer(handler: str):
    """Load only the checkpoint producer's existing RFC 9421 JWK."""
    from .aauth_httpsig import load_http_sig_signer

    keys_dir = Path(
        os.environ.get(
            "ATELES_PRIVATE_KEYS_DIR",
            str(Path(__file__).resolve().parents[3] / "ateles-private" / "keys"),
        )
    )
    producer_sub = f"{str(handler).strip().lower()}@ateles-swarm"
    return load_http_sig_signer(
        keys_dir / f"{str(handler).strip().lower()}.jwk.json",
        expected_sub=producer_sub,
        issuer=os.environ.get(
            "APIS_CHECKPOINT_PRODUCER_ISS", "https://markmhendrickson.com"
        ),
    )


def build_checkpoint_authorization_envelope(
    *,
    task_record: dict,
    policy: ExecutionPolicy,
    decision: GateDecision,
    action_type: str,
    user_id: str,
    required_approver_sub: str = CHECKPOINT_REQUIRED_APPROVER_SUB,
    required_approver_jkt: str = CHECKPOINT_REQUIRED_APPROVER_JKT,
    producer_jkt: str | None = None,
) -> str:
    """Serialize the exact task and policy revisions shown for approval."""
    resolved_producer_jkt = (
        CHECKPOINT_PRODUCER_JKT if producer_jkt is None else str(producer_jkt).strip()
    )
    payload = {
        "version": CHECKPOINT_AUTHORIZATION_VERSION,
        "producer": "apis@ateles-swarm",
        "producer_jkt": resolved_producer_jkt,
        "task_entity_id": str(task_record.get("entity_id") or ""),
        "task_revision": entity_record_digest(task_record),
        "task_observation_count": task_record.get("observation_count"),
        "task_last_observation_at": task_record.get("last_observation_at"),
        "user_id": str(user_id),
        "required_approver_sub": str(required_approver_sub).strip(),
        # A subject name alone is self-asserted by an AAuth agent token. Pin
        # the RFC 7638 thumbprint as well so a newly generated key cannot claim
        # the configured resolver's name and manufacture release authority.
        "required_approver_jkt": str(required_approver_jkt).strip(),
        "action_type": str(action_type).strip().lower(),
        "policy_entity_id": policy.entity_id,
        "policy_revision": execution_policy_revision(policy),
        "gate_action": decision.action.value,
        "blast_radius": decision.blast_radius.value,
    }
    if decision.confidence_unscored:
        # The hold judged a task nobody scored on an estimate the task snapshot
        # does not carry (a mechanical score, or a producer's).  Bind it so the
        # release re-judges the approval on the same number the operator was
        # shown.  An explicitly scored task binds nothing: its confidence is in
        # the task revision, and a lowered score must re-gate on its CURRENT
        # value.
        payload["confidence"] = decision.confidence
        payload["confidence_unscored"] = True
    return _canonical_json(payload)


def read_authenticated_checkpoint_authorization(
    checkpoint_id: str,
    checkpoint_record: dict,
    *,
    observations: list[dict] | None = None,
) -> dict | None:
    """Read an authorization envelope only from its AAuth-backed observation.

    The current snapshot fields are mutable reducer output.  Trust comes from
    the immutable creation observation named by per-field provenance, after
    Neotoma has verified and recorded Apis's AAuth identity.
    """
    snapshot = _snapshot_of(checkpoint_record)
    encoded = snapshot.get("body")
    provenance = checkpoint_record.get("provenance")
    if not isinstance(encoded, str) or not isinstance(provenance, dict):
        return None
    observation_id = provenance.get("body")
    if not isinstance(observation_id, str) or not observation_id:
        return None
    protected_fields = (
        "body",
        "task_entity_id",
        "policy_entity_id",
        "blast_radius",
        "gate_action",
        "handler",
    )
    if any(provenance.get(field) != observation_id for field in protected_fields):
        return None
    observation = next(
        (
            item
            for item in (
                observations
                if observations is not None
                else _fetch_entity_observations(checkpoint_id)
            )
            if isinstance(item, dict) and item.get("id") == observation_id
        ),
        None,
    )
    if not isinstance(observation, dict):
        return None
    fields = observation.get("fields")
    auth = observation.get("provenance")
    if not isinstance(fields, dict) or fields.get("body") != encoded:
        return None
    if not isinstance(auth, dict):
        return None
    expected_producer_jkt = str(CHECKPOINT_PRODUCER_JKT or "").strip()
    if (
        not re.fullmatch(r"[A-Za-z0-9_-]{43}", expected_producer_jkt)
        or auth.get("agent_sub") != "apis@ateles-swarm"
        or str(auth.get("agent_thumbprint") or "").strip() != expected_producer_jkt
        or auth.get("attribution_tier") not in _TRUSTED_AAUTH_TIERS
    ):
        return None
    try:
        payload = json.loads(encoded)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("version") != 2:
        return None
    if (
        payload.get("producer") != "apis@ateles-swarm"
        or str(payload.get("producer_jkt") or "").strip() != expected_producer_jkt
    ):
        return None
    required_sub = str(payload.get("required_approver_sub") or "").strip()
    required_jkt = str(payload.get("required_approver_jkt") or "").strip()
    if (
        not required_sub
        or "@" not in required_sub
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", required_jkt)
    ):
        return None
    return payload


# Every field the ordinary envelope builder emits.  An authenticated envelope
# that carries anything else is a restrictive extension: its producer narrowed
# what the approval may do, so none of the ordinary consuming effects (close,
# replace, retire, fallback stamp, denial marker) may be taken on it.
CHECKPOINT_ORDINARY_ENVELOPE_FIELDS = frozenset(
    {
        "version",
        "producer",
        "producer_jkt",
        "task_entity_id",
        "task_revision",
        "task_observation_count",
        "task_last_observation_at",
        "user_id",
        "required_approver_sub",
        "required_approver_jkt",
        "action_type",
        "policy_entity_id",
        "policy_revision",
        "gate_action",
        "blast_radius",
        "confidence",
        "confidence_unscored",
    }
)

SCOPE_ORDINARY = "ordinary"
SCOPE_LEGACY = "legacy"
SCOPE_RESTRICTED = "restricted"
SCOPE_UNKNOWN = "unknown"


def _body_extension_in_history(observations: list[dict]) -> bool:
    """True when ANY observation of ``body`` ever carried a non-ordinary field."""
    for item in observations:
        fields = item.get("fields") if isinstance(item, dict) else None
        body = fields.get("body") if isinstance(fields, dict) else None
        if not isinstance(body, str):
            continue
        try:
            payload = json.loads(body)
        except (TypeError, ValueError):
            continue
        if (
            isinstance(payload, dict)
            and set(payload) - CHECKPOINT_ORDINARY_ENVELOPE_FIELDS
        ):
            return True
    return False


# Why a scope is what it is.  Reason codes name the cause so a held checkpoint
# can say what happened and who clears it; they never change a decision.
REASON_AUTHENTICATED_ORDINARY = "authenticated_ordinary"
REASON_AUTHENTICATED_EXTENSION = "authenticated_extension"
REASON_NO_RESTRICTION_EVER = "no_restriction_in_history"
REASON_RECORD_UNAVAILABLE = "record_unavailable"
REASON_HISTORY_UNREADABLE = "history_unreadable"
REASON_EXTENSION_EDITED_AWAY = "extension_in_history_envelope_changed"
REASON_EXTENSION_UNAUTHENTICATED = "extension_claim_unauthenticated"
REASON_READER_ERROR = "scope_reader_error"


def classify_checkpoint_effect_scope_with_reason(
    checkpoint_record: dict | None,
    authority: dict | None,
    observations: list[dict] | None = None,
) -> tuple[str, str]:
    """Judge the ORIGINAL scope a checkpoint was authenticated with, and why.

    Returns ``(scope, reason_code)``.  Scopes: ``ordinary`` (authenticated
    envelope, no extension), ``legacy`` (no envelope was ever written, or no
    observation of ``body`` ever carried an extension: the supported
    migration/reissue population), ``restricted`` (authenticated envelope with
    a restrictive extension) or ``unknown`` (the record or its observation
    history cannot be read, or any observation of ``body`` ever carried an
    extension that does not authenticate now).

    When the envelope authenticates, the scope is the immutable creation
    observation's.  When it does not (a later observation edited ``body`` or
    another protected field), the mutable current snapshot is never trusted to
    say "no restriction": the whole observation history is, and an uncertain
    read (``observations is None``) is ``unknown``.
    """
    if not isinstance(checkpoint_record, dict):
        return SCOPE_UNKNOWN, REASON_RECORD_UNAVAILABLE
    if isinstance(authority, dict):
        if set(authority) - CHECKPOINT_ORDINARY_ENVELOPE_FIELDS:
            return SCOPE_RESTRICTED, REASON_AUTHENTICATED_EXTENSION
        return SCOPE_ORDINARY, REASON_AUTHENTICATED_ORDINARY
    if not isinstance(observations, list):
        return SCOPE_UNKNOWN, REASON_HISTORY_UNREADABLE
    if _body_extension_in_history(observations):
        return SCOPE_UNKNOWN, REASON_EXTENSION_EDITED_AWAY
    encoded = _snapshot_of(checkpoint_record).get("body")
    if isinstance(encoded, str):
        try:
            payload = json.loads(encoded)
        except (TypeError, ValueError):
            payload = None
        if (
            isinstance(payload, dict)
            and set(payload) - CHECKPOINT_ORDINARY_ENVELOPE_FIELDS
        ):
            return SCOPE_UNKNOWN, REASON_EXTENSION_UNAUTHENTICATED
    return SCOPE_LEGACY, REASON_NO_RESTRICTION_EVER


def classify_checkpoint_effect_scope(
    checkpoint_record: dict | None,
    authority: dict | None,
    observations: list[dict] | None = None,
) -> str:
    """The scope alone; see ``classify_checkpoint_effect_scope_with_reason``."""
    return classify_checkpoint_effect_scope_with_reason(
        checkpoint_record, authority, observations
    )[0]


def checkpoint_effect_scope_with_reason(
    checkpoint_id: str,
    checkpoint_record: dict | None = None,
    *,
    read_authorization=None,
    read_observations=None,
) -> tuple[str, str]:
    """Read a checkpoint and classify its original effect scope, with the cause."""
    record = (
        checkpoint_record
        if isinstance(checkpoint_record, dict)
        else fetch_checkpoint_record(checkpoint_id)
    )
    if not isinstance(record, dict):
        return SCOPE_UNKNOWN, REASON_RECORD_UNAVAILABLE
    reader = read_authorization or read_authenticated_checkpoint_authorization
    try:
        authority = reader(checkpoint_id, record)
        observations = None
        if not isinstance(authority, dict):
            observations = (read_observations or fetch_entity_observations_strict)(
                checkpoint_id
            )
    except Exception:  # noqa: BLE001 - an unreadable scope is an unknown one
        return SCOPE_UNKNOWN, REASON_READER_ERROR
    return classify_checkpoint_effect_scope_with_reason(
        record, authority, observations
    )


def checkpoint_effect_scope(
    checkpoint_id: str,
    checkpoint_record: dict | None = None,
    *,
    read_authorization=None,
    read_observations=None,
) -> str:
    """Read a checkpoint and classify its original effect scope."""
    return checkpoint_effect_scope_with_reason(
        checkpoint_id,
        checkpoint_record,
        read_authorization=read_authorization,
        read_observations=read_observations,
    )[0]


def checkpoint_scope_permits_ordinary_effects(scope: str) -> bool:
    return scope in (SCOPE_ORDINARY, SCOPE_LEGACY)


def _read_authenticated_field_observation(
    entity_id: str,
    record: dict,
    *,
    field: str,
    matches: Callable[[dict], bool],
    snapshot_value_must_equal_observation: bool,
    required_approver_sub: str,
    required_approver_jkt: str,
    expected_user_id: str,
    observations: list[dict] | None = None,
) -> dict | None:
    """Shared provenance verifier behind every authenticated field read.

    The snapshot value of ``field`` is reducer output and therefore says only
    what value won, not who supplied it.  Authority comes from the immutable
    observation named by that field's provenance.  ``matches`` is applied to
    both the snapshot and that observation's own fields.  Missing, unreadable,
    untrusted, cross-tenant, or wrong-principal attribution returns ``None``.
    On success returns the principal evidence plus the observation's fields
    under ``"observation_fields"``.
    """
    required_sub = str(required_approver_sub or "").strip()
    required_jkt = str(required_approver_jkt or "").strip()
    tenant_id = str(expected_user_id or "").strip()
    if (
        not required_sub
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", required_jkt)
        or not tenant_id
        or not field
    ):
        return None
    snapshot = _snapshot_of(record)
    if not matches(snapshot):
        return None
    provenance = record.get("provenance")
    if not isinstance(provenance, dict):
        return None
    observation_id = provenance.get(field)
    if not isinstance(observation_id, str) or not observation_id:
        return None
    observation = next(
        (
            item
            for item in (
                observations if observations is not None
                else _fetch_entity_observations(entity_id)
            )
            if isinstance(item, dict) and item.get("id") == observation_id
        ),
        None,
    )
    if not isinstance(observation, dict):
        return None
    fields = observation.get("fields")
    auth = observation.get("provenance")
    if not isinstance(fields, dict) or not matches(fields):
        return None
    if snapshot_value_must_equal_observation and snapshot.get(field) != fields.get(
        field
    ):
        return None
    if str(observation.get("user_id") or "").strip() != tenant_id:
        return None
    if not isinstance(auth, dict):
        return None
    if (
        str(auth.get("agent_sub") or "").strip() != required_sub
        or str(auth.get("agent_thumbprint") or "").strip() != required_jkt
        or auth.get("attribution_tier") not in _TRUSTED_AAUTH_TIERS
    ):
        return None
    return {
        "principal_sub": required_sub,
        "observation_id": observation_id,
        "attribution_tier": auth.get("attribution_tier"),
        "agent_thumbprint": required_jkt,
        "observation_fields": fields,
    }


def read_authenticated_checkpoint_resolution(
    checkpoint_id: str,
    checkpoint_record: dict,
    *,
    required_approver_sub: str,
    required_approver_jkt: str,
    expected_user_id: str,
    expected_resolution: str = "approved",
    observations: list[dict] | None = None,
) -> dict | None:
    """Read a resolution only from its authenticated principal observation.

    The checkpoint snapshot's ``status`` is reducer output and therefore says
    only what value won, not who supplied it.  Release authority comes from the
    immutable observation named by that field's provenance.  Missing,
    unreadable, untrusted, cross-tenant, or wrong-principal attribution is not
    an approval.
    """
    expected = str(expected_resolution or "").strip().lower()
    if expected not in {"approved", "rejected"}:
        return None
    verified = _read_authenticated_field_observation(
        checkpoint_id,
        checkpoint_record,
        field="status",
        matches=lambda data: read_checkpoint_resolution(data) == expected,
        snapshot_value_must_equal_observation=False,
        required_approver_sub=required_approver_sub,
        required_approver_jkt=required_approver_jkt,
        expected_user_id=expected_user_id,
        observations=observations,
    )
    if verified is None:
        return None
    verified.pop("observation_fields", None)
    return verified


def operator_rulings_for_task(task_entity_id: str) -> list[OperatorRuling] | None:
    """Read complete checkpoint evidence and extract preparation rulings.

    A failed or partial listing, an unreadable approval history, or any
    unauthenticated approved row makes the entire evidence set unknown.
    Ordinary pending checkpoints are not rulings.
    """
    rows = checkpoints_for_task(task_entity_id, strict=True)
    if not isinstance(rows, list):
        return None
    rulings: list[OperatorRuling] = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("snapshot"), dict):
            return None
        snapshot = _snapshot_of(row)
        if not isinstance(snapshot, dict):
            return None
        if snapshot.get("task_entity_id") != task_entity_id:
            return None
        status = snapshot.get("status")
        if not isinstance(status, str):
            return None
        if status in {
            CHECKPOINT_AWAITING_OPERATOR,
            CHECKPOINT_APPROVED_NO_RELEASE,
            CHECKPOINT_REQUIRES_FRESH_APPROVAL,
            "rejected", "reject", "declined", "denied",
        }:
            continue
        if read_checkpoint_resolution(snapshot) != "approved":
            return None
        checkpoint_id = row.get("entity_id") or row.get("id")
        if not isinstance(checkpoint_id, str) or not checkpoint_id:
            return None
        observations = fetch_entity_observations_strict(checkpoint_id)
        if not isinstance(observations, list):
            return None
        authority = read_authenticated_checkpoint_authorization(
            checkpoint_id, row, observations=observations,
        )
        if not isinstance(authority, dict):
            return None
        scope, _reason = classify_checkpoint_effect_scope_with_reason(
            row, authority, observations,
        )
        if scope != SCOPE_ORDINARY:
            return None
        resolution = read_authenticated_checkpoint_resolution(
            checkpoint_id, row,
            required_approver_sub=authority.get("required_approver_sub", ""),
            required_approver_jkt=authority.get("required_approver_jkt", ""),
            expected_user_id=authority.get("user_id", ""),
            observations=observations,
        )
        if not isinstance(resolution, dict):
            return None
        observation_id = resolution["observation_id"]
        observation = next(
            (item for item in observations
             if isinstance(item, dict) and item.get("id") == observation_id),
            None,
        )
        fields = observation.get("fields") if isinstance(observation, dict) else None
        provenance = row.get("provenance")
        if (
            not isinstance(fields, dict)
            or not isinstance(provenance, dict)
            or any(provenance.get(field) != observation_id for field in (
                "permission_scope", "expires_at"
            ))
            or any(snapshot.get(field) != fields.get(field) for field in (
                "permission_scope", "expires_at"
            ))
        ):
            return None
        rulings.append(OperatorRuling(
            task_entity_id=authority.get("task_entity_id"),
            action_type=authority.get("action_type"),
            task_revision=authority.get("task_revision"),
            expires_at=fields.get("expires_at"),
            permission_scope=fields.get("permission_scope"),
            observation_id=observation_id,
        ))
    return rulings


def read_authenticated_field_value(
    entity_id: str,
    record: dict,
    *,
    field: str,
    required_approver_sub: str,
    required_approver_jkt: str,
    expected_user_id: str,
) -> str | None:
    """The string value of ``field`` iff its provenance observation is
    authenticated as the required principal, else ``None``.

    Same verifier as :func:`read_authenticated_checkpoint_resolution`,
    parameterised by field name for entity types that carry a resolver-written
    value other than a checkpoint ``status`` (e.g. a Monedula
    ``payment_approval``).  The snapshot value must equal the value the
    authenticating observation itself carries, so a later write by another
    principal can never inherit an earlier approver's authority.
    """

    def _has_text(data: dict) -> bool:
        value = data.get(field)
        return isinstance(value, str) and bool(value.strip())

    verified = _read_authenticated_field_observation(
        entity_id,
        record,
        field=field,
        matches=_has_text,
        snapshot_value_must_equal_observation=True,
        required_approver_sub=required_approver_sub,
        required_approver_jkt=required_approver_jkt,
        expected_user_id=expected_user_id,
    )
    if verified is None:
        return None
    return verified["observation_fields"][field]


def _server_error_detail(exc: Exception) -> str:
    """The server's own error code and message, when it sent one.

    ``httpx`` renders an HTTP failure as status line plus URL only, which is why
    643 failed checkpoint writes read identically in the log for a week.  Only
    the two named fields are surfaced, never the body wholesale.
    """
    response = getattr(exc, "response", None)
    if response is None:
        return ""
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(payload, dict):
        return ""
    # The code and message sit at the root of the server's own envelope, but a
    # proxy or a wrapped error can nest them under ``error`` or ``details``.
    # Read the first place that names either one.
    containers = [payload]
    for key in ("error", "details"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            containers.append(nested)
    code = message = ""
    for container in containers:
        code = str(container.get("error_code") or container.get("code") or "")[:80]
        message = str(container.get("message") or "")[:300]
        if code or message:
            break
    else:
        if isinstance(payload.get("error"), str):
            message = payload["error"][:300]
    return f" [server: {code} {message}]" if code or message else ""


CHECKPOINT_WRITE_ATTEMPT_TIMEOUT_SECONDS = 15


def write_checkpoint_brief(
    *,
    task_entity_id: str,
    decision: GateDecision,
    title: str,
    plan_summary: str,
    handler: str,
    alternatives: list[str] | None = None,
    user_id: str | None = None,
    action_type: str | None = None,
    idempotency_context: str | None = None,
    task_record: dict | None = None,
    policy: ExecutionPolicy | None = None,
) -> str | None:
    """
    Store a blocking checkpoint_brief entity in Neotoma and link it to the task.

    Returns the new entity_id, or None if Neotoma is unreachable (caller should
    still NOT execute — the gate already decided CHECKPOINT).
    """
    if not NEOTOMA_BEARER_TOKEN:
        log.warning("[gating] no bearer token — checkpoint_brief not persisted")
        return None

    # The fallback policy keeps ordinary classification available; it is not
    # authoritative enough to mint an approval artifact.  Otherwise a stable
    # hash of ``loaded=False`` turns Indeterminate into approvable authority.
    if policy is not None and not policy.loaded:
        log.error(
            "[gating] execution policy %s is not loaded — refusing to create "
            "checkpoint authority",
            policy.entity_id or "(fallback)",
        )
        return None

    body = {
        "entities": [
            {
                "entity_type": "checkpoint_brief",
                "checkpoint_name": "PLAN",
                "blocking": True,
                "task_entity_id": task_entity_id,
                "title": f"PLAN checkpoint: {title} [{task_entity_id}]",
                "plan_summary": plan_summary,
                "confidence": decision.confidence,
                "confidence_threshold": decision.threshold,
                "confidence_unscored": decision.confidence_unscored,
                "blast_radius": decision.blast_radius.value,
                "gate_action": decision.action.value,
                "reason": decision.reason,
                "policy_entity_id": decision.policy_id,
                "proposed_alternatives": alternatives or [],
                "status": CHECKPOINT_AWAITING_OPERATOR,
                "handler": handler,
            }
        ],
        "idempotency_key": f"checkpoint-{handler}-{task_entity_id}-plan",
    }
    if decision.confidence_source:
        # Only when a producer scored it: an estimate carries no source, and a
        # field written as "" on every brief would be noise on the whole queue.
        body["entities"][0]["confidence_source"] = decision.confidence_source
    task_edge = {
        "relationship_type": "REFERS_TO",
        "source_index": 0,
        "target_entity_id": task_entity_id,
    }
    normalized_action = str(action_type or "").strip().lower()
    authorization_expected = task_record is not None and policy is not None
    expected_authorization: dict | None = None
    if authorization_expected:
        if (
            task_record.get("entity_id") != task_entity_id
            or str(task_record.get("entity_type", "")).strip().lower() != "task"
            or not user_id
            or not CHECKPOINT_REQUIRED_APPROVER_SUB
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", CHECKPOINT_REQUIRED_APPROVER_JKT)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", CHECKPOINT_PRODUCER_JKT)
        ):
            log.warning(
                "[gating] incomplete task, producer, or resolver provenance for "
                "checkpoint authority"
            )
            return None
        encoded_authorization = build_checkpoint_authorization_envelope(
            task_record=task_record,
            policy=policy,
            decision=decision,
            action_type=normalized_action,
            user_id=user_id,
            required_approver_sub=CHECKPOINT_REQUIRED_APPROVER_SUB,
            required_approver_jkt=CHECKPOINT_REQUIRED_APPROVER_JKT,
            producer_jkt=CHECKPOINT_PRODUCER_JKT,
        )
        body["entities"][0]["body"] = encoded_authorization
        expected_authorization = json.loads(encoded_authorization)
    if not authorization_expected:
        # Legacy bearer-only write: nothing capability-gates it, so the edge
        # rides in the same request as before.
        body["relationships"] = [task_edge]
    # A signed write is judged against the producer's AAuth grant, which covers
    # entity types and no edges, and the server refuses the whole store when a
    # relationship in it is outside the grant (every signed checkpoint failed
    # this way from 2026-09-28).  The signed write therefore carries no
    # relationship, and none is written by any other path: the checkpoint binds
    # its task through the signed ``task_entity_id`` field and the envelope, and
    # the relationship write stays within the producer's grant per security
    # review.  Only the legacy bearer-only path below still carries its edge, as
    # before.
    _entity = body["entities"][0]
    if idempotency_context:
        # A live gate and its recovery can describe one hold differently. The
        # observation context, not either description, names that hold.
        hold_identity = hashlib.sha256(_canonical_json({
            "handler": handler, "task": task_entity_id,
            "context": idempotency_context,
        }).encode()).hexdigest()[:16]
        body["idempotency_key"] += f"-{hold_identity}"
        _entity["title"] = f"{_entity['title']} #{hold_identity}"
    else:
        # Legacy callers have no hold observation. Retain content-based
        # identity so a changed task receives a distinct checkpoint.
        hold_identity = hashlib.sha256(_canonical_json({
            "entity": {k: v for k, v in _entity.items() if k != "title"},
            "context": "",
        }).encode()).hexdigest()[:12]
        _entity["title"] = f"{_entity['title']} #{hold_identity}"
        body["idempotency_key"] += "-" + hashlib.sha256(
            _canonical_json(body["entities"]).encode()
        ).hexdigest()[:16]
    try:
        signer = None
        encoded_request_body: bytes | None = None
        if authorization_expected:
            signer = _checkpoint_producer_http_signer(handler)
            if signer.thumbprint != CHECKPOINT_PRODUCER_JKT:
                log.error(
                    "[gating] checkpoint producer JWK does not match the configured "
                    "RFC 7638 thumbprint — refusing to create authority"
                )
                return None
            encoded_request_body = _canonical_json(body).encode("utf-8")
        store_url = f"{NEOTOMA_BASE_URL.rstrip('/')}/store"

        def _post_checkpoint():
            # Each attempt is signed afresh (a signature may carry its own
            # timestamp/nonce) but posts the same body and idempotency key.
            headers = {"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"}
            if signer is None:
                return httpx.post(
                    store_url, headers=headers, json=body,
                    timeout=CHECKPOINT_WRITE_ATTEMPT_TIMEOUT_SECONDS,
                )
            headers.update(
                signer.sign_headers(
                    method="POST",
                    url=store_url,
                    body=encoded_request_body,
                    content_type="application/json",
                )
            )
            return httpx.post(
                store_url,
                headers=headers,
                content=encoded_request_body,
                timeout=CHECKPOINT_WRITE_ATTEMPT_TIMEOUT_SECONDS,
            )

        resp = call_with_transient_retry(
            _post_checkpoint, label="checkpoint_brief store"
        )
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError:
            # A concurrent write for this hold may have won with a different
            # summary. Neotoma rejects the reused key; prove the existing
            # signed checkpoint before treating that rejection as a replay.
            if not (idempotency_context and authorization_expected
                    and "ERR_IDEMPOTENCY_MISMATCH" in resp.text):
                raise
            rows = checkpoints_for_task(task_entity_id, strict=True)
            valid_statuses = (
                {CHECKPOINT_AWAITING_OPERATOR, CHECKPOINT_SUPERSEDED,
                 CHECKPOINT_APPROVED_NO_RELEASE, CHECKPOINT_REQUIRES_FRESH_APPROVAL}
                | CHECKPOINT_APPROVED_STATES | CHECKPOINT_REJECTED_STATES
            )
            if rows is None or any(
                not isinstance(row, dict)
                or not isinstance(row.get("entity_id"), str)
                or not isinstance(row.get("snapshot"), dict)
                or row["snapshot"].get("task_entity_id") != task_entity_id
                or row["snapshot"].get("status") not in valid_statuses
                for row in rows
            ):
                return None
            # The descriptive title may change between the live write and a
            # recovery replay. The hold suffix, task, handler, and signed
            # authorization identify the same checkpoint without its wording.
            title_suffix = f" [{task_entity_id}] #{hold_identity}"
            matches = [row for row in rows if (
                isinstance(row["snapshot"].get("title"), str)
                and row["snapshot"]["title"].startswith("PLAN checkpoint: ")
                and row["snapshot"]["title"].endswith(title_suffix)
                and row["snapshot"].get("handler") == handler
            )]
            if len(matches) != 1:
                return None
            existing_id = matches[0].get("entity_id")
            existing = _fetch_entity(existing_id) if isinstance(existing_id, str) else None
            existing_snapshot = existing.get("snapshot") if isinstance(existing, dict) else None
            if (not isinstance(existing, dict)
                    or not isinstance(existing_snapshot, dict)
                    or not isinstance(existing_snapshot.get("title"), str)
                    or not existing_snapshot["title"].startswith("PLAN checkpoint: ")
                    or not existing_snapshot["title"].endswith(title_suffix)
                    or existing_snapshot.get("task_entity_id") != task_entity_id
                    or existing_snapshot.get("handler") != handler
                    or existing_snapshot.get("status") not in valid_statuses
                    or read_authenticated_checkpoint_authorization(existing_id, existing)
                    != expected_authorization):
                return None
            return existing_id
        data = resp.json()
        ents = data.get("entities") or []
        entity_id = ents[0].get("entity_id") if ents else None
        if entity_id and authorization_expected:
            readback = _fetch_entity(entity_id)
            authorization = (
                read_authenticated_checkpoint_authorization(entity_id, readback)
                if isinstance(readback, dict)
                else None
            )
            if authorization != expected_authorization:
                log.warning(
                    "[gating] checkpoint %s authenticated authorization did not "
                    "materialize exactly on read-back",
                    entity_id,
                )
                return None
        return entity_id
    except Exception as exc:  # noqa: BLE001
        log.warning(
            f"[gating] failed to persist checkpoint_brief: {exc}"
            f"{_server_error_detail(exc)}"
        )
        return None


# ── Producer-score assessment record ──────────────────────────────────────────
#
# A confidence score obtained from a producer (apis producer_confidence) can
# authorise an auto-execution. That judgment must be explainable from Neotoma
# alone, so before the worker is dispatched the dispatcher writes it as a
# `harness_event` (an existing, declared type) with the event type below, linked
# REFERS_TO the task, then reads it back. If it cannot be written AND proven,
# the caller must not auto-execute.
#
# The human-readable `output_summary` and `input_summary` are declared fields on
# harness_event and are what the read-back proves; the dedicated fields beside
# them (`confidence`, `confidence_source`, `confidence_threshold`, `action_type`,
# `policy_entity_id`, `requested_tier`, `scorer_model`, `scorer_run_id`,
# `rationale`, `gate_action`) are additive and are dropped server-side until the
# harness_event schema declares them. Declaring them there is the one piece of
# this that lives outside this repository.

PRODUCER_ASSESSMENT_EVENT_TYPE = "producer_confidence_assessment"


def producer_assessment_summary(
    *,
    value: float,
    threshold: float,
    source: str,
    action_type: str,
    policy_id: str,
    tier: str,
    model: str,
    run_id: str,
    capped_from: float | None = None,
) -> str:
    """The proven form of the assessment: exact (repr) values, one line.

    ``capped_from`` is the scorer's own value when a rubric floor lowered it, so
    the record shows both the number the scorer gave and the one that was used.
    """
    return (
        f"producer_confidence={value!r} threshold={threshold!r} source={source} "
        f"action_type={action_type} policy={policy_id or 'fallback'} "
        f"tier={tier} model={model or 'unrecorded'} run={run_id}"
        + (f" capped_from={capped_from!r}" if capped_from is not None else "")
    )[:500]


def write_producer_assessment(
    *,
    task_entity_id: str,
    value: float,
    threshold: float,
    source: str,
    action_type: str,
    policy_id: str,
    tier: str,
    model: str,
    run_id: str,
    rationale: str,
    gate_action: str,
    handler: str,
    capped_from: float | None = None,
) -> str | None:
    """Record a producer score durably and prove it by read-back.

    Returns the harness_event entity id ONLY when the stored record reads back
    with the exact summary written (which carries the unrounded value) and the
    task link. Any other outcome returns None, and the caller must treat the
    score as not recorded.
    """
    if not NEOTOMA_BEARER_TOKEN or not task_entity_id:
        log.warning("[gating] producer assessment not persisted: no token or task id")
        return None
    event_at = datetime.now(timezone.utc).isoformat()
    summary = producer_assessment_summary(
        value=value, threshold=threshold, source=source, action_type=action_type,
        policy_id=policy_id, tier=tier, model=model, run_id=run_id,
        capped_from=capped_from,
    )
    input_summary = f"rationale: {rationale or 'none supplied'}"[:500]
    entity = {
        "entity_type": "harness_event",
        "event_type": PRODUCER_ASSESSMENT_EVENT_TYPE,
        "event_at": event_at,
        "tool_name": f"{handler}:producer_confidence",
        "agent_sub": f"{handler}@ateles-swarm",
        "success": "true",
        "task_entity_id": task_entity_id,
        "input_summary": input_summary,
        "output_summary": summary,
        # Additive; dropped until the schema declares them.
        "confidence": value,
        "confidence_source": source,
        "confidence_threshold": threshold,
        "action_type": action_type,
        "policy_entity_id": policy_id,
        "requested_tier": tier,
        "scorer_model": model,
        "scorer_run_id": run_id,
        "rationale": rationale,
        "gate_action": gate_action,
    }
    body = {
        "idempotency_key": f"producer-assessment-{task_entity_id}-{run_id}",
        "observation_source": "workflow_state",
        "entities": [entity],
        "relationships": [
            {
                "relationship_type": "REFERS_TO",
                "source_index": 0,
                "target_entity_id": task_entity_id,
            }
        ],
    }
    try:
        resp = httpx.post(
            f"{NEOTOMA_BASE_URL.rstrip('/')}/store",
            headers={"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"},
            json=body,
            timeout=15,
        )
        resp.raise_for_status()
        ents = resp.json().get("entities") or []
        event_id = ents[0].get("entity_id") if ents else None
        if not event_id:
            return None
        readback = _fetch_entity(event_id)
        snap = (readback or {}).get("snapshot") or {}
        if isinstance(snap.get("snapshot"), dict):
            snap = snap["snapshot"]
        if (
            snap.get("output_summary") != summary
            or snap.get("input_summary") != input_summary
            or snap.get("task_entity_id") != task_entity_id
            or snap.get("event_type") != PRODUCER_ASSESSMENT_EVENT_TYPE
        ):
            log.warning(
                "[gating] producer assessment %s did not read back as written",
                event_id,
            )
            return None
        return event_id
    except Exception as exc:  # noqa: BLE001 — unproven means not recorded
        log.warning(f"[gating] producer assessment not persisted: {exc}")
        return None


# ── Checkpoint resolution ───────────────────────────────────────────────────
#
# A checkpoint_brief written by the gate sits at status="awaiting_operator"
# until the operator (via Ateles) flips it. The terminal states the dispatch
# daemon acts on:
#
#   approved  → operator override: re-dispatch the referenced task, bypassing
#               the gate (the human IS the approval the gate was waiting for).
#   rejected  → mark the task declined; do not execute.
#
# Any other status (awaiting_operator, or an unknown value) is a no-op.

# The status a brief carries while it waits for the operator.
CHECKPOINT_AWAITING_OPERATOR = "awaiting_operator"

# Statuses that resolve a checkpoint, and how the dispatcher should treat them.
CHECKPOINT_APPROVED_STATES = frozenset({"approved", "approve", "accepted"})
CHECKPOINT_REJECTED_STATES = frozenset({"rejected", "reject", "declined", "denied"})
CHECKPOINT_APPROVED_NO_RELEASE = "approved_no_release"
CHECKPOINT_REQUIRES_FRESH_APPROVAL = "approved_requires_fresh_approval"


def checkpoint_authorization_digest(
    *,
    task_entity_id: str,
    user_id: str,
    action_type: str,
    gate_action: str,
    blast_radius: str,
    policy_id: str,
) -> str:
    """Return the retired v1 sibling-field checksum for legacy detection."""
    canonical = json.dumps(
        {
            "action_type": str(action_type).strip().lower(),
            "blast_radius": str(blast_radius).strip().lower(),
            "gate_action": str(gate_action).strip().lower(),
            "policy_id": str(policy_id).strip(),
            "task_entity_id": str(task_entity_id).strip(),
            "user_id": str(user_id).strip(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _snapshot_of(data: dict) -> dict:
    """Unwrap the nested snapshot shape returned by /entities/{id}."""
    snap = (data.get("snapshot") or {}).get("snapshot")
    if isinstance(snap, dict):
        return snap
    if isinstance(data.get("snapshot"), dict):
        return data["snapshot"]
    return data


def _snapshot_with_tenant(data: dict) -> dict:
    """Return a snapshot without dropping tenant provenance on the envelope."""
    snapshot = dict(_snapshot_of(data))
    envelope_user_id = data.get("user_id")
    snapshot_user_id = snapshot.get("user_id")
    if envelope_user_id and snapshot_user_id and envelope_user_id != snapshot_user_id:
        # Preserve the conflict as absent authorization rather than choosing
        # either source. Checkpoint consumers require a truthy matching value.
        log.warning(
            "[gating] entity tenant provenance conflicts between envelope and snapshot"
        )
        snapshot["user_id"] = None
    elif envelope_user_id and not snapshot_user_id:
        snapshot["user_id"] = envelope_user_id
    return snapshot


def read_checkpoint_resolution(snapshot: dict) -> str | None:
    """
    Classify a checkpoint_brief snapshot's status into 'approved' | 'rejected' |
    None (still pending / unknown). Case-insensitive.
    """
    status = str(snapshot.get("status", "")).strip().lower()
    if status in CHECKPOINT_APPROVED_STATES:
        return "approved"
    if status in CHECKPOINT_REJECTED_STATES:
        return "rejected"
    return None


def fetch_task_record(task_entity_id: str) -> dict | None:
    """Fetch the complete typed task record, including revision provenance."""
    data = _fetch_entity(task_entity_id)
    if data is None:
        return None
    entity_type = str(data.get("entity_type") or data.get("type") or "").strip().lower()
    if entity_type != "task":
        log.warning(
            "[gating] entity %s is type %r, not task — refusing checkpoint release",
            task_entity_id,
            entity_type or "unknown",
        )
        return None
    return data


def fetch_task_snapshot(task_entity_id: str) -> dict | None:
    """Fetch the current typed task snapshot for dispatch."""
    data = fetch_task_record(task_entity_id)
    return _snapshot_with_tenant(data) if data is not None else None


def fetch_task_snapshot_and_version(task_entity_id: str) -> tuple[dict | None, str | None]:
    """The task snapshot and its `entity_version` token, from ONE read.

    The token is what a conditional write (`/correct` with `expected_version`) is
    made against. ``(None, None)`` when the task cannot be read; a snapshot with a
    ``None`` token when the server returned none.
    """
    data = fetch_task_record(task_entity_id)
    if data is None:
        return None, None
    version = data.get("entity_version")
    return _snapshot_with_tenant(data), version if isinstance(version, str) and version else None


def fetch_checkpoint_record(checkpoint_entity_id: str) -> dict | None:
    """Fetch a complete typed checkpoint record, including provenance."""
    data = _fetch_entity(checkpoint_entity_id)
    if data is None:
        return None
    entity_type = str(data.get("entity_type") or data.get("type") or "").strip().lower()
    if entity_type != "checkpoint_" + "brief":
        log.warning(
            "[gating] entity %s is type %r, not a checkpoint brief",
            checkpoint_entity_id,
            entity_type or "unknown",
        )
        return None
    return data


def fetch_checkpoint_snapshot(checkpoint_entity_id: str) -> dict | None:
    """Fetch a checkpoint snapshot, rejecting ambiguous types."""
    data = fetch_checkpoint_record(checkpoint_entity_id)
    return _snapshot_with_tenant(data) if data is not None else None


def checkpoint_already_dispatched(snapshot: dict) -> bool:
    """
    True if this checkpoint_brief has already been acted on by the dispatcher
    (resolved_dispatched stamped). Used to make SSE replays of the same
    approved/rejected event no-ops.
    """
    val = snapshot.get("resolved_dispatched")
    return val is True or str(val).strip().lower() in {"true", "1", "yes"}


def stamp_checkpoint_dispatched(
    checkpoint_entity_id: str, *, handler: str, expected_version: str | None
) -> bool:
    """
    Claim a checkpoint_brief resolution with `resolved_dispatched: true` once
    the consumer has decided it can act, so SSE replays are no-ops. The caller
    must not dispatch if this write fails. Best-effort; logs and returns False
    on failure.

    `expected_version` is the brief's `entity_version` from the read the caller
    decided on. The write is then version-checked: if another consumer stamped
    first, Neotoma refuses it with 409 ERR_FIELD_VERSION_CONFLICT and this
    returns False, so only one consumer can acquire the claim. None sends the
    unconditional write, which is for the deny fallback only: it consumes the
    claim without releasing anything.
    """
    if not NEOTOMA_BEARER_TOKEN:
        log.warning("[gating] no bearer token — cannot stamp checkpoint dispatched")
        return False
    body = {
        "entity_id": checkpoint_entity_id,
        "entity_type": "checkpoint_brief",
        "field": "resolved_dispatched",
        "value": True,
        "idempotency_key": f"checkpoint-dispatched-{handler}-{checkpoint_entity_id}",
    }
    if isinstance(expected_version, str) and expected_version:
        body["expected_version"] = expected_version
    try:
        resp = httpx.post(
            f"{NEOTOMA_BASE_URL}/correct",
            headers={"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"},
            json=body,
            timeout=15,
        )
        if "expected_version" in body and resp.status_code == 409:
            try:
                code = (resp.json() or {}).get("error_code")
            except ValueError:
                code = None
            if code == "ERR_FIELD_VERSION_CONFLICT":
                log.info(
                    "[gating] checkpoint %s changed since it was read — claim not acquired",
                    checkpoint_entity_id,
                )
                return False
        resp.raise_for_status()
        response_body = resp.json()
        if not isinstance(response_body, dict) or response_body.get("snapshot") is None:
            # Neotoma's idempotent duplicate path returns snapshot=null. The
            # field may read true because another consumer won, but this caller
            # did not acquire the claim and therefore must not dispatch.
            log.info(
                "[gating] checkpoint %s stamp was an idempotent replay — claim not acquired",
                checkpoint_entity_id,
            )
            return False
        # A successful correction response is not proof that the field landed:
        # Neotoma can accept a write that does not materialize on the entity.
        # Read the brief itself back before treating the stamp as a replay claim.
        data = _fetch_entity(checkpoint_entity_id)
        if data is None:
            log.warning(
                "[gating] checkpoint %s stamp could not be read back",
                checkpoint_entity_id,
            )
            return False
        entity_type = (
            str(data.get("entity_type") or data.get("type") or "").strip().lower()
        )
        snapshot = _snapshot_of(data)
        if entity_type != "checkpoint_" + "brief" or not checkpoint_already_dispatched(
            snapshot
        ):
            log.warning(
                "[gating] checkpoint %s stamp was not materialized on read-back",
                checkpoint_entity_id,
            )
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(
            f"[gating] failed to stamp checkpoint {checkpoint_entity_id} dispatched: {exc}"
        )
        return False


def _transition_checkpoint_status(
    checkpoint_entity_id: str,
    *,
    handler: str,
    reason: str,
    status: str,
    idempotency_label: str,
) -> bool:
    """Write and read back a terminal/non-releasable checkpoint status."""
    scope = checkpoint_effect_scope(checkpoint_entity_id)
    if not checkpoint_scope_permits_ordinary_effects(scope):
        log.warning(
            "[gating] checkpoint %s original scope is %s - not transitioning to %s",
            checkpoint_entity_id,
            scope,
            status,
        )
        return False
    if not NEOTOMA_BEARER_TOKEN:
        log.warning(
            "[gating] no bearer token — cannot transition checkpoint to %s", status
        )
        return False
    body = {
        "entity_id": checkpoint_entity_id,
        "entity_type": "checkpoint_brief",
        "field": "status",
        "value": status,
        "idempotency_key": f"checkpoint-{idempotency_label}-{handler}-{checkpoint_entity_id}",
    }
    try:
        resp = httpx.post(
            f"{NEOTOMA_BASE_URL}/correct",
            headers={"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"},
            json=body,
            timeout=15,
        )
        resp.raise_for_status()
        data = _fetch_entity(checkpoint_entity_id)
        if data is None:
            log.warning(
                "[gating] checkpoint %s transition to %s could not be read back",
                checkpoint_entity_id,
                status,
            )
            return False
        entity_type = (
            str(data.get("entity_type") or data.get("type") or "").strip().lower()
        )
        snapshot = _snapshot_of(data)
        if (
            entity_type != "checkpoint_" + "brief"
            or str(snapshot.get("status", "")).strip().lower() != status
        ):
            log.warning(
                "[gating] checkpoint %s transition to %s did not materialize",
                checkpoint_entity_id,
                status,
            )
            return False
        log.info(
            "[gating] checkpoint %s transitioned to %s (%s)",
            checkpoint_entity_id,
            status,
            reason,
        )
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(
            "[gating] failed to transition checkpoint %s to %s: %s",
            checkpoint_entity_id,
            status,
            exc,
        )
        return False


CHECKPOINT_SUPERSEDED = "superseded"


def supersede_checkpoint(
    checkpoint_entity_id: str, *, handler: str, reason: str
) -> bool:
    """Retire a pending checkpoint that a proven replacement has taken over.

    ``superseded`` is neither an approved nor a rejected state, so it releases
    nothing and drops the brief out of the ``awaiting_operator`` queue.
    """
    return _transition_checkpoint_status(
        checkpoint_entity_id,
        handler=handler,
        reason=reason,
        status=CHECKPOINT_SUPERSEDED,
        idempotency_label="superseded",
    )


# Neotoma refuses a ``cursor`` beside ``snapshot_filters`` (ERR_CURSOR_COMBINATION,
# HTTP 400) and an ``offset`` past 2000 (ERR_OFFSET_TOO_DEEP).  It still hands
# back a ``next_cursor`` on a full filtered page, which the next request cannot
# use, so a filtered listing is walked by ``offset`` and ``next_cursor`` is
# ignored.  The order is by entity id, so the walk is stable.
QUERY_PAGE_SIZE = 100
MAX_QUERY_OFFSET = 2000


def query_entities(
    entity_type: str,
    *,
    snapshot_filters: dict,
    offset: int = 0,
    limit: int | None = None,
    updated_since: str | None = None,
) -> dict | None:
    """One page of a filtered ``POST /entities/query``; ``None`` when it failed.

    A failed read must stay distinguishable from an empty page: callers that
    decide whether a task already has a checkpoint would otherwise read an
    outage as "no checkpoint" and file a duplicate.  A page the server would
    refuse as too deep is a failed read, never a silently short listing.
    """
    if not NEOTOMA_BEARER_TOKEN:
        return None
    if offset > MAX_QUERY_OFFSET:
        log.warning(
            f"[gating] entity query for {entity_type} needs offset {offset}, past "
            f"the {MAX_QUERY_OFFSET} the server accepts — listing is incomplete"
        )
        return None
    body: dict = {
        "entity_type": entity_type,
        "snapshot_filters": snapshot_filters,
        "limit": limit or QUERY_PAGE_SIZE,
        "include_snapshots": True,
    }
    if offset > 0:
        body["offset"] = offset
    if updated_since:
        body["updated_since"] = updated_since
    try:
        resp = httpx.post(
            f"{NEOTOMA_BASE_URL.rstrip('/')}/entities/query",
            headers={"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"},
            json=body,
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception as exc:  # noqa: BLE001
        log.warning(
            f"[gating] entity query for {entity_type} failed: {exc}"
            f"{_server_error_detail(exc)}"
        )
        return None


def query_all_entities(
    entity_type: str,
    *,
    snapshot_filters: dict,
    limit: int | None = None,
    strict: bool = False,
) -> list[dict] | None:
    """Every entity matching ``snapshot_filters``, or ``None`` if any page failed.

    Pages by offset until the server returns a short page, counting the rows the
    server returned rather than the ones kept, so a dropped row never ends paging
    early.  A partial list is never returned for a failed page.  ``limit`` stops
    early once that many are held.

    ``strict`` is for callers that choose among the rows for a safety decision,
    where a missing row could be the one that decides: any row that is not an
    object, a page whose ``entities`` is missing or not a list, a page without
    a non-negative integer ``total`` (or whose ``total`` differs from an
    earlier page's), a collected row count that does not equal ``total``, or a
    ``has_more`` that disagrees with the rows still outstanding makes the whole
    read failed (``None``) instead of silently smaller.  Every row must also
    carry a non-empty string ``entity_id``, equal to its own ``.strip()``,
    that no other row on any page repeats (distinctness is of that exact
    value), and a row that names an ``entity_type`` must name the requested
    one; the count compared with ``total`` is of distinct ids, so a repeated
    row can never stand in for an omitted one.  A short page alone is never
    taken as proof that the listing ended.
    """
    page_size = QUERY_PAGE_SIZE
    found: list[dict] = []
    seen_ids: set[str] = set()
    total: int | None = None
    offset = 0
    while True:
        page = query_entities(
            entity_type,
            snapshot_filters=snapshot_filters,
            offset=offset,
            limit=page_size,
        )
        if page is None:
            return None
        raw = page.get("entities")
        if strict:
            if not isinstance(raw, list) or not all(isinstance(e, dict) for e in raw):
                log.warning(
                    f"[gating] entity query for {entity_type} returned a malformed "
                    f"page at offset {offset} — listing is unknown"
                )
                return None
            page_total = page.get("total")
            if (
                not isinstance(page_total, int)
                or isinstance(page_total, bool)
                or page_total < 0
                or (total is not None and page_total != total)
            ):
                log.warning(
                    f"[gating] entity query for {entity_type} reported total "
                    f"{page_total!r} at offset {offset} (earlier pages: {total!r}) "
                    "— listing is unknown"
                )
                return None
            total = page_total
            for row in raw:
                row_id = row.get("entity_id")
                row_type = row.get("entity_type", entity_type)
                # One identity: the id exactly as listed, which must equal its
                # own strip, so no later normalization can merge two rows.
                if (
                    not isinstance(row_id, str)
                    or not row_id
                    or row_id != row_id.strip()
                    or row_id in seen_ids
                    or row_type != entity_type
                ):
                    log.warning(
                        f"[gating] entity query for {entity_type} returned a row "
                        f"with entity_id {row_id!r} and entity_type {row_type!r} "
                        f"at offset {offset} that is missing, padded, repeated or of the "
                        "wrong type — listing is unknown"
                    )
                    return None
                seen_ids.add(row_id)
            if "has_more" in page:
                has_more = page.get("has_more")
                if not isinstance(has_more, bool) or has_more != (
                    len(seen_ids) < total
                ):
                    log.warning(
                        f"[gating] entity query for {entity_type} reported "
                        f"has_more={has_more!r} at offset {offset} against a "
                        f"total of {total} — listing is unknown"
                    )
                    return None
        rows = raw if isinstance(raw, list) else []
        found.extend(e for e in rows if isinstance(e, dict))
        if limit is not None and len(found) >= limit:
            return found[:limit]
        if len(rows) < page_size:
            break
        offset += len(rows)
    if strict and total != len(seen_ids):
        log.warning(
            f"[gating] entity query for {entity_type} collected "
            f"{len(seen_ids)} distinct rows against a reported total of "
            f"{total!r} — listing is unknown"
        )
        return None
    return found


def checkpoints_for_task(
    task_entity_id: str, *, strict: bool = False
) -> list[dict] | None:
    """Every checkpoint_brief that names ``task_entity_id``; ``None`` on a failed read.

    ``strict`` reads the collection with ``query_all_entities(strict=True)``,
    so a malformed row or an inconsistent listing makes the whole read
    ``None`` rather than a silently smaller list.  The default keeps the
    lenient read for callers that do not decide safety from the rows.
    """
    return query_all_entities(
        "checkpoint_brief",
        snapshot_filters={"task_entity_id": {"op": "eq", "value": task_entity_id}},
        strict=strict,
    )


def close_checkpoint_without_release(
    checkpoint_entity_id: str, *, handler: str, reason: str
) -> bool:
    """Durably consume an approval that is not authorized to release work."""
    return _transition_checkpoint_status(
        checkpoint_entity_id,
        handler=handler,
        reason=reason,
        status=CHECKPOINT_APPROVED_NO_RELEASE,
        idempotency_label="no-release",
    )


def require_fresh_checkpoint_approval(
    checkpoint_entity_id: str, *, handler: str, reason: str
) -> bool:
    """Retire stale authority while preserving the task for a new approval."""
    return _transition_checkpoint_status(
        checkpoint_entity_id,
        handler=handler,
        reason=reason,
        status=CHECKPOINT_REQUIRES_FRESH_APPROVAL,
        idempotency_label="fresh-approval",
    )


def mark_task_declined(task_entity_id: str, *, reason: str, handler: str) -> bool:
    """
    Correct a task's status to 'declined' after an operator rejects its
    checkpoint. Returns True on success. Best-effort; logs and returns False on
    failure (never raises into the dispatch loop).
    """
    if not NEOTOMA_BEARER_TOKEN:
        log.warning("[gating] no bearer token — cannot mark task declined")
        return False
    body = {
        "entity_id": task_entity_id,
        "entity_type": "task",
        "field": "status",
        "value": "declined",
        "idempotency_key": f"decline-{handler}-{task_entity_id}",
    }
    try:
        resp = httpx.post(
            f"{NEOTOMA_BASE_URL}/correct",
            headers={"Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}"},
            json=body,
            timeout=15,
        )
        resp.raise_for_status()
        log.info(f"[gating] task {task_entity_id} marked declined ({reason})")
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning(f"[gating] failed to mark task {task_entity_id} declined: {exc}")
        return False
