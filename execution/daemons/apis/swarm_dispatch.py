"""
execution/daemons/apis/swarm_dispatch.py — GitHub-event dispatch pipelines.

The orchestration layer behind the GitHub webhook gateway (ateles#80):

  issue.opened     → harness_event → Lanius (new-issue protocol: init gates,
                     assign Pavo, label) → ORDERED ADDITIVE SPEC sequence:
                     PM (Pavo) → Design/UX (Accipiter) → Eng (Cicada) →
                     QA (Phoenicurus) → Security (Waxwing) → Legal (Buteo).
                     PM/Eng/QA always run; Design/Security/Legal run only when
                     their lens is selected. Each agent reads the accumulated
                     spec-so-far and adds/replaces ONLY its own section; the
                     spec lives in a Neotoma `issue_spec` entity (one per issue,
                     keyed `<repo>#<n>`) and is mirrored into the issue BODY
                     between managed markers. Comments carry verdicts only.
                     When ATELES_SWARM_AUTO_BUILD is ON and gates are green, the
                     sequence chains into an implementation PR (Cicada build) so
                     the PR pipeline takes over; OFF (default) = notify-and-wait.
  pull_request.*   → harness_event → Lanius (PR gate inheritance; stop if a
                     pre-impl gate is open) → review panel (neotoma#1640) →
                     learning pass (ateles#82) → Vanellus aggregation →
                     blocking checkpoint_brief before merge (autonomy
                     guardrail)

Mechanical state transitions are DISPATCHER-SIDE WRITES, not agent-prompt work
(ateles#285). A deterministic mutation with no judgement in it — the
`/confirm-gates-clear` gate waive being the canonical case — is performed
directly by the dispatcher and then VERIFIED by re-reading the entity, because
an LLM turn asked to persist a mechanical mutation can silently no-op or
partially apply (and did, three times, on ateles#241). See `gate_waive.py`.

Autonomy guardrail (ateles#80): read-only gates run unattended — they only
write Neotoma metadata and GitHub comments, both reversible. Side-effecting
steps stay operator-gated by default: Vanellus reviews and aggregates but
does NOT merge unless APIS_AUTONOMY_AUTO_MERGE=1; the merge boundary gets a
blocking checkpoint_brief plus an operator_decision notification instead.
The auto-build handoff (issue → implementation PR) is separately gated behind
ATELES_SWARM_AUTO_BUILD (default OFF); it NEVER auto-merges — merge stays
behind APIS_AUTONOMY_AUTO_MERGE regardless.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import httpx

from gate_waive import (
    CLEARED_GATE_STATES,
    uncleared_gates,
    GATE_SIGNING_CUTOFF_ENV,
    SIGN_OFF_ATTRIBUTION_FAILED,
    SIGN_OFF_OTHER_AUTHORITY,
    AggregateWaiveOutcome,
    IssueGateState,
    IssueGateStore,
    SignOffOutcome,
    format_waive_comment_multi,
)
from github_gateway import SwarmTrigger
from foundation import design_basis_block, reading_block
from issue_spec import (
    DESIGN_BASIS,
    SECTIONS,
    SPEC_MARKER_END,
    SPEC_MARKER_START,
    IssueSpecStore,
    SpecSection,
    SpecState,
    assemble_spec_markdown,
    extract_design_basis,
    splice_managed_block,
)
from review_learning import (
    DEFAULT_OWNER,
    OWNER_BY_LENS,
    ReviewFinding,
    parse_findings,
    propose_skill_updates,
)
import review_panel
from review_panel import (
    LENSES,
    Lens,
    lens_by_name,
    resolve_lens_provider,
    select_expectation_agents,
    select_panel,
)
import build_delivery
import cloud_only
import fly_pause
import fly_runner
import lens_authors
import lens_receipts
import model_tiering
import panel_check_gate
import release_review_approval
import review_carry
import review_rounds
import review_delta
import review_scope
import skill_runner
import audit_queue
from skill_runner import (
    ATELES_REPO,
    GATE_OWNER_TOOL_DENY_UNAVAILABLE,
    GATE_VERDICT_POSITION_RULE,
    NEOTOMA_IDENTITY_UNAVAILABLE,
    REVIEW_VERDICT_TOKENS,
    SkillResult,
    run_skill,
    usable_providers_async,
    write_dispatch_failure_log,
)

from lib.daemon_runtime.checkpoint_posture import PostureOutcome, evaluate_with_posture
from lib.daemon_runtime import label_gate as _label_gate
from lib.daemon_runtime import neotoma_transient as _neotoma_transient
from lib.daemon_runtime import private_review as _private_review
from lib.daemon_runtime.gating import load_policy
from lib.notify import Notifier, Priority
from lib import github_app_token as _github_app_token

log = logging.getLogger("apis.swarm_dispatch")


def _lens_return_only_on_fly(lens: Lens) -> bool:
    """Use the return-only prompt only once dispatcher publication is live.

    Until then Fly refuses the lens and the local prompt keeps its existing
    publication contract. The later publication slice enables both together.
    """
    return (
        skill_runner.DISPATCHER_LENS_PUBLICATION_READY
        and fly_runner.wants_fly(None, model_tiering.lens_review_class(lens.lens))
    )


DAEMON_NAME = "apis"
# The admission class a Fly fix-round correction task is filed with and read
# back with: a task a worker may take carries it (the claimable predicate in
# docs/foundation/work_model.md#parent-and-child-tasks).
CORRECTION_ADMISSION_CLASS = "workflow_entering"

# Time limit for one Neotoma ``/store`` attempt, for every store that does not
# name its own. A store the server is slow to accept (writes of several
# seconds, and pauses of most of a minute while it rebuilds) must not be cut
# off at 30s and reported lost when it would have landed.
NEOTOMA_STORE_ATTEMPT_TIMEOUT_SECONDS = 60.0
# A ``harness_event`` audit store gets one retry, with the same body and
# idempotency key, after a timeout or connection error: a timeout is an
# unknown outcome, Neotoma has no read-by-idempotency-key route to settle it,
# and a write that had landed is answered as a replay, not stored twice. The
# whole store is bounded by two attempts plus the one pause.
AUDIT_STORE_MAX_RETRIES = 1
AUDIT_STORE_TOTAL_SECONDS = (
    2 * NEOTOMA_STORE_ATTEMPT_TIMEOUT_SECONDS
    + _neotoma_transient.RETRY_PAUSES_SECONDS[0]
)

# The exact-head ``pr_review`` store carries the full text of every panel
# review, so one attempt can outlast the limit every other store gets. Each
# attempt may take this long; the whole store, retries and pauses included,
# never takes longer than the total (a panel must not wait without bound).
PR_REVIEW_STORE_ATTEMPT_TIMEOUT_SECONDS = 90.0
PR_REVIEW_STORE_TOTAL_SECONDS = 240.0

# Neotoma's error codes for a store whose idempotency key it already holds:
# 409 ERR_IDEMPOTENCY_COLLISION and 400 ERR_IDEMPOTENCY_MISMATCH. An audit
# retry carries the first attempt's exact body and key, so either one on the
# retry means the first attempt was stored.
NEOTOMA_KEY_ALREADY_USED_CODES = frozenset(
    {"ERR_IDEMPOTENCY_COLLISION", "ERR_IDEMPOTENCY_MISMATCH"}
)


def _neotoma_error_code(exc: httpx.HTTPStatusError) -> str:
    """The error code in a Neotoma error reply, or "" when there is none.

    Neotoma answers in two shapes: ``{"error_code": ...}`` and
    ``{"error": {"code": ...}}``.
    """
    try:
        body = exc.response.json()
    except Exception:  # noqa: BLE001 — a body that is not JSON has no code
        return ""
    if not isinstance(body, dict):
        return ""
    code = body.get("error_code")
    nested = body.get("error")
    if not code and isinstance(nested, dict):
        code = nested.get("code")
    return code if isinstance(code, str) else ""

# Parent-issue resolution (ateles#434, ateles#613, ateles#300).
#
# Two DISTINCT questions, deliberately not the same regex:
#
#   _CLOSURE_VERB  — "will GitHub auto-close the parent when this merges?"
#                    Exactly GitHub's own closing-keyword set, no more.
#   _PARENT_LINK   — "which issue is this PR's parent, for GATE INHERITANCE?"
#                    A superset: every closure verb PLUS non-closing parentage
#                    forms (`Part of`, `Refs`, `Parent`, `Related to`).
#
# Conflating them is ateles#300's finding in both directions: a partial-
# implementation PR must either falsely auto-close its parent or lose its
# parent entirely. Gate inheritance only ever needs to know the parent, so it
# reads the superset and nothing is forced to claim a closure it does not mean.
#
# The old pattern was `(?:closes|fixes|resolves)\s+#(\d+)`, which missed the
# `close/closed/fix/fixed/resolve/resolved` spellings GitHub itself honours
# and could not express a cross-repo parent. Measured 2026-09-02: 50 of 112
# open PRs across both repos had no parent detectable by it, while 22 of those
# named an existing issue by bare `#N`.
#
# Bare `#N` is STILL not a parent link. It is far too easy to write incidentally
# ("see #123 for background", "unlike #456"), and promoting it would attach
# parents that the author never asserted — a wrong parent is worse than none,
# because gate inheritance would then read the wrong issue's gates.
#
# The keyword sets, the ref shape and PARENT_LINK live in
# lib/daemon_runtime/label_gate.py (ateles#1269 round 4): the label gate's
# PR-inherits-parent rule reads the same parent link in Apis and in Anthus,
# so both import it from one place rather than keeping two regexes that can
# drift. The names below are re-exports, unchanged in value.
_CLOSING_KEYWORDS = _label_gate.CLOSING_KEYWORDS
_PARENTAGE_KEYWORDS = _label_gate.PARENTAGE_KEYWORDS

# Optional `owner/repo` qualifier so a cross-repo parent is expressible.
_ISSUE_REF = _label_gate.ISSUE_REF

# `(?:\s*:)?\s+` is the same language as `\s*:?\s+` without the two adjacent
# whitespace runs, which took quadratic time on a keyword followed by many spaces.
_CLOSURE_VERB = re.compile(rf"\b(?:{_CLOSING_KEYWORDS})(?:\s*:)?\s+{_ISSUE_REF}", re.I)
_PARENT_LINK = _label_gate.PARENT_LINK

# Back-compat alias: `_PARENT_ISSUE` was the single conflated pattern. It now
# names the parentage superset, which is what every one of its call sites
# actually wanted.
_PARENT_ISSUE = _PARENT_LINK
_GATE_VERDICT = re.compile(r"GATE_INHERITANCE:\s*(clear|blocked)", re.I)

# ateles#232 QA finding: `reopened` (github_gateway.py maps it to kind
# "pr_reopened", distinct from "pr_synchronize") re-enters the pipeline the
# same way a re-push does, so it must be eligible for the same auto-re-review
# treatment as a synchronize push against a gate-blocked PR.
#
# `pr_labeled` joins them: an admitted label add is meant to re-run the review
# (CLAUDE.md, "A plain comment does NOT re-dispatch a swarm review"). Without
# it a labelled PR with no parent issue and already-green checks was skipped as
# "pre-impl gates open", while the same PR labelled while checks were pending
# got its panel because the hold is released as a `pr_synchronize`. Only an
# admitted label add can arrive with this kind: `github_gateway.
# _labeled_event_admitted` drops every `labeled` delivery unless the gate is
# set and the label just added is exactly the configured one, before any
# trigger is built, and nothing in this module constructs a `pr_labeled`.
_AUTO_REREVIEW_TRIGGER_KINDS = ("pr_synchronize", "pr_reopened", "pr_labeled")

# Product-code path classifier (ateles: harden pipeline-bypass detection).
# A PR that touches these paths is a product change that SHOULD originate from a
# gated issue routed through Cicada. When such a PR has NO parent issue
# (`Closes #N`), it bypassed the pm/arch pre-impl gates: Lanius still fails open
# for review (merge stays operator-gated), but the bypass must be LOUD, not
# silent. Matches source/API/schema/migration/CLI surfaces across repos; excludes
# pure docs, tests, and config-only diffs (those are lower-stakes and legitimately
# land without the full pipeline).
_PRODUCT_CODE_RE = re.compile(
    r"(?:^|/)(?:src|packages|app|server|lib|execution)/"
    r"|(?:^|/)(?:schema|schemas|migrations)/"
    r"|(?:^|/)openapi\.ya?ml$"
    r"|\.(?:ts|tsx|js|jsx|py|go|rs)$",
    re.I,
)
# Paths that, even if they match above, are not product code on their own.
_NON_PRODUCT_CODE_RE = re.compile(
    r"(?:^|/)(?:docs|tests?|__tests__|\.github|\.claude)/"
    r"|\.(?:test|spec)\.(?:ts|tsx|js|jsx|py)$"
    r"|(?:^|/)test_[^/]+\.py$",
    re.I,
)


def touches_product_code(changed_files: list[str]) -> bool:
    """True when the diff includes at least one product-code file.

    A file counts as product code when it matches `_PRODUCT_CODE_RE` and is not
    excluded by `_NON_PRODUCT_CODE_RE` (docs/tests/CI/config). Used to decide
    whether a parent-issue-less PR is a pipeline bypass worth surfacing loudly.
    An empty/unknown file list returns False (fail-open: don't cry bypass when we
    could not even fetch the diff).
    """
    for path in changed_files:
        if _NON_PRODUCT_CODE_RE.search(path):
            continue
        if _PRODUCT_CODE_RE.search(path):
            return True
    return False

# Operator command that clears (waives) all unsigned pre-impl gates on a PR's
# parent issue so the PR pipeline can proceed.  Only the operator login may
# issue this command (ateles#112 guardrail).
_CONFIRM_GATES_CLEAR_CMD = "/confirm-gates-clear"

# Operator command that re-runs the issue pipeline (Lanius triage + expectation
# pre-registration + Pavo scoping) on an EXISTING issue.  Useful for the
# operator's iteration-test rhythm: after each design increment, comment
# /swarm-run on the issue to re-drive the pipeline without having to close and
# re-open the issue.  Only _OPERATOR_LOGIN may invoke this command.
#
# Re-runs rely on Lanius's idempotent triage and Pavo's idempotent scoping:
# they edit-not-duplicate their own comments and correct-not-recreate the
# Neotoma gate entities.  Review expectations are re-posted as new comments
# (not idempotent) — acceptable for iteration testing.
_SWARM_RUN_CMD = "/swarm-run"

# Phase H1 — HITL checkpoint verdict commands (docs/swarm_hitl_checkpoints_design.md).
# These are the uniform operator confirm/reject/hold verbs for any blocking checkpoint.
# For the pre-merge checkpoint specifically:
#   /approve — the operator approves the pending merge checkpoint.  The dispatcher
#              resolves the checkpoint_brief, posts a confirmation, removes the
#              operator from the PR reviewer list, and hands back to Vanellus.
#              Note: the dispatcher does NOT auto-merge (conservative choice — see
#              _handle_approve docstring).  The operator may then merge on GitHub.
#   /reject  — reject the pending checkpoint; record the reason (everything after
#              "/reject "); resolve the checkpoint_brief as rejected; remove the
#              operator from reviewers.  Does NOT proceed with the held action.
#   /hold    — acknowledge (parked); leave the checkpoint blocking and the operator
#              still requested as reviewer.  No state change beyond the ack.
#
# Priority among all commands: /confirm-gates-clear wins if also present (it is
# the gate-inheritance unblock, more time-sensitive than a merge verdict).
# Among H1 commands alone: /approve > /reject > /hold (first match dispatched).
_APPROVE_CMD = "/approve"
_REJECT_CMD = "/reject"
_HOLD_CMD = "/hold"

# Correlation token embedded in the "READY TO MERGE" notification email so an
# operator email REPLY carrying "APPROVE" can be matched back to a specific PR
# (approval loop). Turdus parses this token out of the reply and POSTs it to the
# Apis gateway's /approve-email route. Format: `swarm-approve: <owner/repo>#<n>`.
# NB: deliberately NOT a slash-command — it must never match the issue-comment
# command guards, and it is inert if it ever appears in a GitHub comment.
_APPROVE_EMAIL_TOKEN_PREFIX = "swarm-approve:"


def format_approve_token(repository: str, pr_number: int) -> str:
    """The correlation line placed in a merge-ready notification email."""
    return f"{_APPROVE_EMAIL_TOKEN_PREFIX} {repository}#{pr_number}"


def parse_approve_token(text: str) -> tuple[str, int] | None:
    """Extract (repository, pr_number) from a `swarm-approve: owner/repo#N` line.

    Returns None when no well-formed token is present. Tolerant of surrounding
    quoting/whitespace an email client may add. Repo must be `owner/name` shape.
    """
    m = re.search(
        rf"{re.escape(_APPROVE_EMAIL_TOKEN_PREFIX)}\s*"
        r"([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)#(\d+)",
        text,
    )
    if not m:
        return None
    return m.group(1), int(m.group(2))

# Pre-impl gates that must be signed off before the PR review panel runs.
# These are the gates Lanius checks for GATE_INHERITANCE.
#
# ateles#285: `ux` was MISSING from this tuple even though the Lanius skill,
# the workflow phase table (Phase 2 = Accipiter `ux` + Waxwing `arch`), and
# _lanius_pr_prompt ("If pm/ux/arch are all satisfied there …") all treat it as
# a pre-impl gate. That omission is the mechanical cause of the 2026-07-23
# PARTIAL waive on ateles#241: the sweep waived `arch`, left `ux` pending, and
# PR gate inheritance kept blocking on a gate the operator believed cleared.
PRE_IMPL_GATES = ("pm", "ux", "arch")

# Operator GitHub login — only this login may waive gates via the comment
# command.  Defaults to the repo owner; override with APIS_OPERATOR_LOGIN.
_OPERATOR_LOGIN = os.environ.get("APIS_OPERATOR_LOGIN", "markmhendrickson")


def compose_gate_block_comment(
    parent: int | None, pending: set[str], operator_login: str
) -> str:
    """Describe an unsigned parent gate without echoing untrusted gate names."""
    gates = sorted(pending.intersection(PRE_IMPL_GATES))
    rows = []
    for gate in gates:
        lens = lens_by_name(gate)
        rows.append(f"| `{gate}` | {lens.agent if lens else 'unknown'} |")
    gate_rows = "\n".join(rows)
    parent_text = (
        f"on parent issue #{parent}" if parent is not None else "— no parent issue found"
    )
    return (
        f"{attribution_header('lanius', 'PR gate inheritance')}\n\n"
        f"**BLOCKED**: pre-implementation gates are not signed off {parent_text}\n\n"
        "| gate | owner agent |\n|---|---|\n"
        f"{gate_rows}\n\n"
        "If no gates are listed, the check reported blocked without naming them.\n\n"
        f"`{_CONFIRM_GATES_CLEAR_CMD}`: Only @{operator_login} may issue it; "
        "it waives all unsigned pre-impl gates and re-triggers the PR pipeline.\n\n"
        "Normally, the gate owner signs off `gate_status.<gate>` in Neotoma, "
        "or the operator waives it.\n\n"
        "_Posted by the Apis dispatcher on behalf of lanius._"
    )

# Bot/machine-account identities whose comments must NEVER trigger swarm
# commands, regardless of comment content.  This is the structural guard
# against self-trigger feedback loops (neotoma#1686): a swarm confirmation
# comment that contains a command token (e.g. "swarm-run") would re-fire the
# handler via its own webhook if only the operator-login positive check were
# present.  Known bot patterns:
#   • Exact machine-account names (lowercase comparison)
#   • The <operator>-ateles-<agent> naming convention for per-agent accounts
#   • GitHub Apps / Actions suffixes
_BOT_EXACT_LOGINS: frozenset[str] = frozenset({
    "ateles-agent",
    "neotoma-agent",
    "github-actions",
})
_BOT_SUFFIX = "[bot]"
_BOT_INFIX_RE = re.compile(r"-ateles-")


# Label names from a GitHub issue/PR API object; malformed entries are
# dropped, never raised on. Shared with Anthus via lib/daemon_runtime/label_gate.
_label_names = _label_gate.label_names


def _is_bot_author(login: str) -> bool:
    """Return True when *login* is a known swarm/machine identity.

    Used to short-circuit command dispatch before any positive-allowlist check:
    a bot-authored comment must never trigger swarm commands even when it
    happens to contain a command token (neotoma#1686 self-trigger defence).

    Pattern coverage:
      - Exact known machine accounts (ateles-agent, neotoma-agent, github-actions)
      - Per-agent accounts: any login containing "-ateles-" (operator-fork-safe)
      - GitHub App/Actions suffix: any login ending in "[bot]"
    """
    lower = login.lower()
    if lower in _BOT_EXACT_LOGINS:
        return True
    if lower.endswith(_BOT_SUFFIX):
        return True
    if _BOT_INFIX_RE.search(lower):
        return True
    return False


# Marker the pre-registration pass embeds in issue comments so the PR
# pipeline can recover which agents pre-registered (and what they promised
# to check) straight from GitHub — no Neotoma query in the hot path.
EXPECTATION_MARKER = "review_expectation"


def content_digest(entities: list[dict]) -> str:
    """Stable digest of an entity payload, so the store idempotency key
    changes whenever the content does. A bare delivery-id key 400s
    (ERR_IDEMPOTENCY_MISMATCH) when the same delivery is re-dispatched with a
    fresh occurred_at — observed on the PR-87 self-dogfood run."""
    blob = json.dumps(entities, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def finding_id(lens: str, head_sha: str, summary: str) -> str:
    """Return a stable content-derived identifier for one review finding."""
    digest = content_digest([lens, head_sha[:12], summary])[:8]
    return f"{lens}-{digest}"


# Phrases that mark a line as the agent narrating ABOUT its section rather than
# being the section content. Matched case-insensitively at line start.
_NARRATION_PREFIXES: tuple[str, ...] = (
    "perfect.",
    "perfect,",
    "great.",
    "done.",
    "i have successfully",
    "i've successfully",
    "i have written",
    "i've written",
    "i have completed",
    "i've completed",
    "i have created",
    "i have drafted",
    "i have now",
    "i have added",
    "here is my",
    "here's my",
    "here is the",
    "here's the",
    "below is my",
    "the following is",
    "the section is ready",
    "this section is ready",
    "the section is complete",
    "in summary,",
    "to summarize",
)
_NARRATION_SUMMARY_HEADINGS: tuple[str, ...] = ("## summary", "### summary")


def _is_narration_line(line: str) -> bool:
    """True when a line is the agent narrating about its work, not spec content."""
    low = line.strip().lower()
    if not low:
        return False
    if low in _NARRATION_SUMMARY_HEADINGS:
        return True
    return any(low.startswith(p) for p in _NARRATION_PREFIXES)


def _is_only_narration(text: str) -> bool:
    """True when, after sanitizing, nothing but narration/meta remains.

    Used by _extract_section_text to reject a section that is a DESCRIPTION of a
    spec ("I have successfully completed the Engineering section…") rather than
    an actual spec, so the section is flagged not-produced instead of storing
    garbage the implementer can't build from (root cause of #1882's no-op build).
    """
    stripped = (text or "").strip()
    if not stripped:
        return True
    content_lines = [
        ln.strip()
        for ln in stripped.splitlines()
        if ln.strip() and not _is_narration_line(ln.strip())
    ]
    if not content_lines:
        return True
    joined = " ".join(content_lines)
    low = joined.lower()
    # A bare "[agent] pull_request_link: BLOCKED …" status is not a usable spec.
    if "pull_request_link" in low and len(content_lines) <= 2:
        return True
    # Minimum-substance floor: a real spec section is more than a stray fragment
    # left over after narration is stripped (e.g. a single dangling list item
    # "1. Specifies files to touch"). Require at least 2 content lines OR ~60
    # chars of substance. This is what catches the #1882 Engineering remnant.
    if len(content_lines) < 2 and len(joined) < 60:
        return True
    return False


_PR_URL_RE = re.compile(
    r"https://github\.com/([\w.\-]+/[\w.\-]+)/pull/(\d+)", re.IGNORECASE
)


def _extract_pr_url(stdout: str, repository: str) -> str | None:
    """Return a github.com PR URL for ``repository`` found in ``stdout``, else None.

    Cicada reports the PR it opened as a github.com/<repo>/pull/<n> link; we
    only accept one whose <repo> matches the target so a stray link to another
    repo isn't mistaken for the build PR.
    """
    for m in _PR_URL_RE.finditer(stdout or ""):
        if m.group(1).lower() == repository.lower():
            return m.group(0)
    return None


def _sanitize_section_body(text: str, section: SpecSection) -> str:
    """Clean an agent's raw section text before it is stored + mirrored.

    Agents sometimes echo (a) the managed spec markers and (b) their own
    section heading. The assembler re-adds the ``### <heading>`` and the mirror
    re-wraps the markers, so echoing them produces duplicated headings and
    nested markers in the issue body (observed on #180's first live run). Strip
    both defensively so the stored section is *content only*:

      * remove any ``SPEC_MARKER_START`` / ``SPEC_MARKER_END`` lines the agent
        pasted, plus the "## Swarm specification" preamble the assembler owns;
      * drop a leading heading line that matches this section's own heading
        (in ``#``/``##``/``###`` form) so the assembler's single ``###`` stands
        alone.

    Idempotent and conservative: only the agent's OWN leading heading is
    removed; body sub-headings and other content are preserved verbatim.
    """
    if not text:
        return ""
    cleaned_lines: list[str] = []
    heading = (section.heading or "").strip().lower()
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        # Drop echoed managed markers and the assembler-owned preamble line.
        if SPEC_MARKER_START in line or SPEC_MARKER_END in line:
            continue
        if stripped == "## Swarm specification":
            continue
        cleaned_lines.append(line)
    # Trim leading blank lines, then drop a leading heading that duplicates
    # this section's own heading (the assembler will add exactly one).
    while cleaned_lines and not cleaned_lines[0].strip():
        cleaned_lines.pop(0)
    if cleaned_lines:
        first = cleaned_lines[0].strip()
        if first.startswith("#"):
            first_text = first.lstrip("#").strip().lower()
            if heading and first_text == heading:
                cleaned_lines.pop(0)
                while cleaned_lines and not cleaned_lines[0].strip():
                    cleaned_lines.pop(0)
    # Drop leading conversational narration lines (the agent talking ABOUT its
    # work rather than the work itself). Only strips from the top so real spec
    # content and body sub-headings are preserved.
    while cleaned_lines:
        first = cleaned_lines[0].strip()
        if first and _is_narration_line(first):
            cleaned_lines.pop(0)
            while cleaned_lines and not cleaned_lines[0].strip():
                cleaned_lines.pop(0)
            continue
        break
    return "\n".join(cleaned_lines).strip()


def parse_gate_verdict(stdout: str) -> str | None:
    """Extract Lanius's GATE_INHERITANCE verdict; None when absent."""
    m = _GATE_VERDICT.search(stdout or "")
    return m.group(1).lower() if m else None


# Lanius names the still-unsigned pre-impl gates on a `blocked` verdict, e.g.
# `GATE_PENDING: arch,ux`. The dispatcher feeds these to select_panel so the
# owning lenses are guaranteed a panel seat under the cap (ateles#230 gap: a
# carried-over gate could never clear because its lens was never re-invoked).
_GATE_PENDING = re.compile(r"GATE_PENDING:\s*([a-z0-9_,\s]+)", re.I)


def parse_pending_gates(stdout: str) -> set[str]:
    """Extract the gates Lanius reported as still-pending; empty when absent."""
    m = _GATE_PENDING.search(stdout or "")
    if not m:
        return set()
    return {g.strip().lower() for g in m.group(1).split(",") if g.strip()}


_MISSING_PARENT_ISSUE_REASON = re.compile(
    r"^GATE_BLOCK_REASON: missing_parent_issue\s*$", re.I | re.M
)


def missing_parent_issue_block(stdout: str) -> bool:
    """Recognize only Lanius's explicit missing-parent-issue block reason."""
    return bool(_MISSING_PARENT_ISSUE_REASON.search(stdout or ""))


# Vanellus / panelist verdict token (SWARM_GITHUB_CONTRACT, skill_runner.py):
# a review comment carries exactly one of these bold verdict tokens.
#
# ateles#938: this regex is built from `skill_runner.REVIEW_VERDICT_TOKENS` —
# the SAME tuple that renders the "Verdict vocabulary" section of
# SWARM_GITHUB_CONTRACT (the text a dispatched agent actually reads) — rather
# than a second, hand-typed alternation. The bug this closes: the contract
# instructed `SIGNED_OFF` (skill_runner.SWARM_GITHUB_CONTRACT, and every
# Neotoma-mirrored SKILL.md that cites it) while this regex, maintained
# separately, stopped at four tokens. An agent that did exactly what the
# gate-writeback instruction requires — confirm its own `gate_status` write via
# read-back, then emit `**SIGNED_OFF**` — produced a token this regex could not
# see, so the verdict came back `None`, routed as "unparseable", and escalated
# to the operator. Deriving both sides from one tuple makes that drift
# structurally impossible: extend `REVIEW_VERDICT_TOKENS` and this regex gains
# the token for free. `test_instructed_review_verdict_tokens_subseteq_parser`
# plants the regression — remove a token from the tuple only and CI fails.
_REVIEW_VERDICT = re.compile(
    r"\*\*(" + "|".join(re.escape(tok) for tok in REVIEW_VERDICT_TOKENS) + r")\*\*",
    re.I,
)


# Vanellus writes this verbatim when a declared lens produced no verdict for a
# round. Shared by the parsers and the recovery sweep so the two cannot drift.
NOT_RECEIVED_TOKEN = "NOT RECEIVED"

# The steward writes this verbatim when a merge it was authorized to perform was
# refused by a control outside the autonomy model — a local tool-permission
# classifier, a missing grant, a branch-protection denial. ateles#565: on PR
# #452 that refusal was recorded only in a review body, so it reached nobody and
# the PR sat APPROVED and CLEAN for eleven days. Shared by the prompt and the
# parser so the two cannot drift.
MERGE_REFUSED_MARKER = "MERGE REFUSED:"

# ── Denied gate writeback (ateles#795) ────────────────────────────────────────
# A gate-owning lens whose `correct()` on the parent issue entity was refused
# leaves `gate_status.<lens>` at `pending`. From the outside that is
# INDISTINGUISHABLE from a review that never ran — which is precisely why PR
# #791 sat blocked with a clean panel and nobody could tell why. Both states
# read as "the gate is pending"; only one of them means the reviewer was
# silenced.
#
# HISTORY: the panelist prompt used to instruct a gate-owning lens to declare
# a refused `correct()` with THIS MARKER at the START OF A LINE via a
# `gate_writeback_block` in `_panelist_prompt`. The operator's amended ADR on
# ateles#795 removed that instruction (and the corresponding lens `correct()`
# pre-approval) entirely: the dispatcher's lens-signed `IssueGateStore.sign_off`
# is now the sole system-of-record write, so there is no longer an in-session
# lens `correct()` attempt for a lens to report as refused. The marker,
# detector, and `_surface_denied_gate_writebacks` below are kept rather than
# deleted — a lens may still volunteer this attestation on its own initiative,
# and detection failing open (never matching) is strictly safer than removing
# a working detector for a marker nothing currently emits by instruction.
# Marker, not prose signatures, for the reason MERGE_REFUSED_MARKER is a
# marker: a refusal is something the agent DECLARES, and a declaration needs a
# token reserved for declaring it.
#
# The first revision guessed at phrasings instead ("gate writeback ... denied",
# "correct() required approval", "unable to correct gate_status"). Per-line
# anchoring defeated the joined-blob trap for prose paragraphs, but not for a
# reviewer QUOTING a trigger phrase as its own standalone line — and the review
# most likely to quote those phrases is a review of this very change, where they
# appear as single lines in this module's own tests. A guard that misfires on
# text ABOUT the thing it guards is a known shape in this repo: ateles#768, where
# the Gmail send-gate blocked a `git commit` whose message quoted a Gmail helper.
#
# The marker cannot be reached by quotation the way a prose phrase can: quoting
# it means reproducing a reserved token at line start, which prose about the
# mechanism does not do (it writes `` `GATE WRITEBACK DENIED:` `` inline, in
# backticks, mid-sentence).
GATE_WRITEBACK_DENIED_ATTESTATION = "GATE WRITEBACK DENIED:"

# Anchored with `re.match` per line — the same discipline as
# `_delivery_failure_reason` in skill_runner, and for the same reason: an
# attestation is emitted at the start of its own line, so requiring that
# position is what separates "the agent declared this" from "someone wrote it
# down". A leading blockquote/list marker is tolerated (models format), but an
# inline mention mid-sentence is not an attestation.
_GATE_WRITEBACK_DENIED_RE = re.compile(
    r"(?:[>\-*]\s*|\*\*)?" + re.escape(GATE_WRITEBACK_DENIED_ATTESTATION),
    re.IGNORECASE,
)

# FALLBACK — a lens that reports its denial in its own words instead of the
# marker. The marker is the contract, but a prompt instruction is not a
# guarantee: models paraphrase, and a MISSED denial is the worse failure of the
# two here. It reverts to the ateles#795 bug exactly — the gate sticks `pending`
# and is once again indistinguishable from a review that never ran, which is the
# state that let PR #791 sit. A false positive, by contrast, posts one visible
# comment on a PR that is otherwise fine. So the prose net stays.
#
# What it requires that the first revision did not: a FIRST-PERSON SUBJECT. The
# quotation problem is that "gate writeback ... denied" describes the mechanism
# in the abstract, which is what a review of this change writes. "I could not
# correct gate_status" is a claim only the acting agent makes about itself. That
# is Loxia's "first-person/agent-attributed position" suggestion, kept as the
# net beneath the marker rather than as the primary signal.
_GATE_WRITEBACK_FIRST_PERSON_DENIAL: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:i|my|we|our)\b.{0,80}?"
        r"(?:could not|couldn't|cannot|can't|was|were|been)\b.{0,40}?"
        r"(?:denied|refused|blocked|unable)",
        re.I,
    ),
    re.compile(
        r"^(?:i|we)\b.{0,60}?(?:could not|couldn't|cannot|can't|unable to|"
        r"failed to)\b.{0,40}?"
        r"(?:correct|write|update|record|set)\b.{0,40}?gate_status",
        re.I,
    ),
)


def detect_gate_writeback_denial(*texts: str) -> bool:
    """Whether a panelist DECLARED that its own gate writeback was refused.

    Read-only over the agent's own words. Primary signal is the reserved
    attestation the prompt instructs a refused lens to emit; the fallback
    catches a lens that paraphrased, but only in a first-person position, so a
    review merely discussing or quoting the failure mode is not flagged. A lens
    that never owned a gate emits neither, so a non-gating review is never
    penalised.
    """
    for text in texts:
        if not text:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if _GATE_WRITEBACK_DENIED_RE.match(stripped):
                return True
            # Strip list/quote/bold formatting before the first-person test:
            # "- I could not ..." is still the agent speaking about itself.
            unformatted = re.sub(r"^(?:[>\-*+]\s*|\*\*|\d+[.)]\s*)+", "", stripped)
            for pattern in _GATE_WRITEBACK_FIRST_PERSON_DENIAL:
                if pattern.match(unformatted):
                    return True
    return False


# Posted to the PR when a gate-owning lens could not record its own verdict.
# The point is that the gate's `pending` state stops being ambiguous: this
# comment says the review RAN and was SILENCED, which is a different problem
# from a review that is merely outstanding, and needs a different fix.
GATE_WRITEBACK_DENIED_MARKER = "<!-- apis-gate-writeback-denied -->"
# ateles#795 amended ADR — distinct marker from the one above: this covers the
# DISPATCHER's own signed sign_off() write failing, not the lens's in-session
# correct() being refused. Different failure, different fix (the lens's AAuth
# key / the server allowlist vs. the lens's own MCP tool grant).
GATE_SIGN_OFF_FAILED_MARKER = "<!-- apis-gate-sign-off-failed -->"
# ateles#795 / #1181 ux review: a gate-owning lens that is REFUSED AT LAUNCH
# (never runs at all) is a third failure shape, distinct from both markers
# above — no verdict, no writeback attempt, nothing to sign off. Its own
# marker so `_surface_gate_launch_refusals` can dedupe per-PR the same way.
GATE_LAUNCH_REFUSED_MARKER = "<!-- apis-gate-launch-refused -->"
# PR #1181 ux review at bf97b1a4: a LATER run that finds a gate reading
# `signed_off` it cannot re-prove, and so treats it as pending again. A fourth
# shape: no lens ran and no write failed in this run. Keyed per gate and per
# head (`gate_cleared_unverified_marker`), so it is posted once for each, not
# on every re-check.
GATE_CLEARED_UNVERIFIED_MARKER = "<!-- apis-gate-cleared-unverified"


def gate_cleared_unverified_marker(gate: str, head: str) -> str:
    """The idempotency marker for one reverted gate at one head."""
    return f"{GATE_CLEARED_UNVERIFIED_MARKER} gate={gate} head={head or 'unknown'} -->"


# PR #1181 ux review at b76b1376: a gate-owning lens's reply refused ONLY
# because its verdict is not at the fixed position (`lens_own_verdict`), with
# no blocking token or finding in it. A fifth shape: the lens ran and said
# nothing blocking, but its verdict cannot be read. Keyed per gate and per
# head, like the reverted-gate notice above.
GATE_VERDICT_UNREADABLE_MARKER = "<!-- apis-gate-verdict-unreadable"
GATE_VERDICT_UNREADABLE_REASON = "gate_verdict_unreadable_format"


def gate_verdict_unreadable_marker(gate: str, head: str) -> str:
    """The idempotency marker for one unreadable gate verdict at one head."""
    return f"{GATE_VERDICT_UNREADABLE_MARKER} gate={gate} head={head or 'unknown'} -->"

# The durable outcomes of a merge attempt. `authorized_but_unable` is the state
# ateles#565 says is missing: the autonomy flag AUTHORIZED the merge and a
# separate control denied the mechanism. From the outside that was previously
# indistinguishable from the flag simply being off, which is why nobody noticed.
MERGE_STATE_AUTHORIZED_BUT_UNABLE = "authorized_but_unable"
MERGE_STATE_NOT_AUTHORIZED = "not_authorized"

# The lens labels a panel can actually produce. Bounding the prose parser to
# these means a malformed aggregation yields nothing rather than a fabricated
# lens name — absence of a verdict must never be inferred loosely.
_KNOWN_LENS_NAMES = frozenset(
    {"pm", "ux", "arch", "qa", "security", "legal", "content"}
)

_BLOCKING_COUNT_RE = re.compile(r"Blocking:\s*(\d+)", re.IGNORECASE)

# `pm: NOT RECEIVED`, `**security:** NOT RECEIVED`, `security = NOT RECEIVED`.
# Bounded to one line so a paragraph mentioning two lenses cannot pair the wrong
# name with the token.
_NOT_RECEIVED_RE = re.compile(
    r"\b(?P<lens>" + "|".join(sorted(_KNOWN_LENS_NAMES)) + r")\b"
    # `\s*(?:\*+\s*)?` is the same language as `\s*\**\s*` without the two
    # whitespace runs that were separated only by an optional star run.
    r"\s*(?:\*+\s*)?[:=]\s*(?:\*+\s*)?" + NOT_RECEIVED_TOKEN,
    re.IGNORECASE,
)

# Prose form Vanellus used on neotoma#2153: "the security lens verdict is
# missing for this round". Deliberately does NOT accept an arbitrary word before
# "lens": "every declared lens reported; no lens is missing" would otherwise
# yield a lens called `declared`, and a false positive here re-dispatches an
# agent that never needed running. Only names the panel actually has count, so
# the parser cannot invent a lens.
_MISSING_LENS_PROSE_RE = re.compile(
    r"\b(?P<lens>" + "|".join(sorted(_KNOWN_LENS_NAMES)) + r")\s+lens\b"
    r"[^.;\n]{0,60}?"
    r"\b(?:verdict\s+is\s+missing|is\s+missing|not\s+received)\b",
    re.IGNORECASE,
)


def parse_blocking_count(text: str) -> int | None:
    """The `Blocking: N` count from an aggregation, or None if absent."""
    m = _BLOCKING_COUNT_RE.search(text or "")
    return int(m.group(1)) if m else None


def parse_not_received_lenses(text: str) -> list[str]:
    """Lens names an aggregation marks as having produced no verdict.

    ateles#431. Order-preserving and deduplicated. Matches the structured
    `<lens>: NOT RECEIVED` forms and the prose form Vanellus used on
    neotoma#2153 ("the security lens verdict is missing for this round").
    """
    seen: list[str] = []
    body = text or ""
    for pattern in (_NOT_RECEIVED_RE, _MISSING_LENS_PROSE_RE):
        for m in pattern.finditer(body):
            lens = m.group("lens").strip().lower()
            # `the`/`this` etc. can precede "lens" in prose; ignore stop-words
            # rather than loosening the regex and inventing lens names.
            if lens in {"the", "a", "one", "this", "that", "any", "each", "no"}:
                continue
            if lens not in seen:
                seen.append(lens)
    return seen


def is_missing_lens_candidate(aggregation_body: str) -> bool:
    """True when an aggregation cleared on content but withheld for a lens.

    The exact neotoma#2153 shape: `Blocking: 0` from the lenses that DID
    report, merge withheld solely because a declared lens never answered.

    Both halves are required. A `Blocking: 0` with every lens present is simply
    clear; a missing lens alongside real blockers is the blockers' problem, and
    re-running the absent lens would not unblock it.
    """
    return (
        parse_blocking_count(aggregation_body) == 0
        and bool(parse_not_received_lenses(aggregation_body))
    )


def parse_review_verdict(stdout: str) -> str | None:
    """Extract the aggregated review verdict from Vanellus's output.

    Returns one of "approve" | "request_changes" | "comment" | "blocked", or
    None when no verdict token is present (treat None as not-clear — never
    silently proceed to a merge-ready signal on an unparseable verdict).

    Vanellus is instructed to repeat its full aggregated verdict inline in
    stdout (swarm_dispatch `_vanellus_prompt`), so the token is reliably here
    even when its `gh` comment post fails.
    """
    m = _REVIEW_VERDICT.search(stdout or "")
    return m.group(1).lower() if m else None


def review_verdict_is_clear(verdict: str | None) -> bool:
    """True only for an unambiguous non-blocking verdict.

    APPROVE, COMMENT, and (ateles#938) SIGNED_OFF are all clear: none of them
    carries a blocker, so none should route findings back for a fix. SIGNED_OFF
    is included here WITHOUT being conflated with APPROVE — this predicate only
    answers "does this verdict block the merge PATH" (fix-routing vs
    readiness-gating), which is a coarser question than "is this a merge
    authorisation". See `verdict_to_review_event` for the axis that keeps
    SIGNED_OFF from ever being read as an approval on GitHub itself.

    REQUEST_CHANGES / BLOCKED / None (unparseable) are all NOT clear — the PR is
    not merge-ready and blocking findings should route back for a fix.

    Reads the TOKEN ONLY. Callers deciding the merge path must use
    `review_blocks_merge`, which also consults the body — see its docstring.
    """
    return verdict in ("approve", "comment", "signed_off")


def review_blocks_merge(verdict: str | None, body: str | None = None) -> bool:
    """True when a review must route findings back instead of gating for merge.

    The single predicate the merge path branches on. Extracted because the two
    surfaces that act on the same review had drifted: `_emit_formal_review`
    adopted the ateles#595 body cross-check while the routing branch in
    `_handle_pr` still tested `review_verdict_is_clear(verdict)` alone. Since
    `review_verdict_is_clear("comment")` is True, a Vanellus `**COMMENT**` above
    a `[BLOCKING]` finding submitted REQUEST_CHANGES to GitHub — blocking the PR
    under branch protection — while the dispatcher filed the operator's
    merge-ready checkpoint and never routed the finding for a fix. Under
    APIS_AUTONOMY_AUTO_MERGE=1 it was worse than wrong, it was silent:
    `_gate_merge_readiness` early-returns, so the blocker produced no
    checkpoint, no fix round and no page.

    Blocks when EITHER input says so: the body carries a `[BLOCKING]` marker, or
    the token itself is not clear. The body half is the ateles#595 authority
    (a lens's own structured finding outranks its self-reported token); the token
    half preserves the pre-existing behaviour for REQUEST_CHANGES / BLOCKED /
    unparseable.

    Related to but deliberately NOT equal to
    `verdict_to_review_event(...) == REQUEST_CHANGES`. The ateles#241 asymmetry
    keeps `blocked` on a clean body mapped to the inert COMMENT — GitHub review
    state stays unescalated — yet such a review must still route findings back.
    So the invariant between the two surfaces is an IMPLICATION, not an
    equality: emitting REQUEST_CHANGES implies blocking the merge, never the
    converse. `test_request_changes_event_implies_blocking_the_merge_path`
    enforces it over every verdict x body-shape pair.
    """
    return body_has_blocking_findings(body) or not review_verdict_is_clear(verdict)


# The verdicts that clear a gate. `COMMENT` is deliberately absent: it means
# "observations only" (skill_runner._VERDICT_VOCABULARY_LINES) and names no gate
# decision, so it cannot stand in for one.
SIGN_OFF_CLEAR_VERDICTS: frozenset[str] = frozenset({"signed_off", "approve"})

# Verdict tokens that say "not clear" wherever they appear. `CHANGES_REQUESTED`
# is GitHub's review-state spelling of `REQUEST_CHANGES`; it is not in the
# contract vocabulary, but a lens that echoes it has still said "no".
_BLOCKING_VERDICT_WORDS: tuple[str, ...] = ("BLOCKED", "REQUEST_CHANGES", "CHANGES_REQUESTED")
_BLOCKING_VERDICT_BOLD_RE = re.compile(
    r"\*\*\s*(?:" + "|".join(_BLOCKING_VERDICT_WORDS) + r")\s*\*\*", re.I
)
_BLOCKING_VERDICT_BARE_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:" + "|".join(_BLOCKING_VERDICT_WORDS) + r")(?![A-Za-z0-9_])"
)

# The contract's attribution header (skill_runner.SWARM_GITHUB_CONTRACT,
# "Attribution header"): `**🤖 <Agent> — Ateles swarm, <role>**`. A gate
# verdict is read only from a reply whose FIRST line is this header.
# Each group starts and ends on a non-space character, so no whitespace run can
# be split between a `\s*` and a neighbouring group in more than one way: the
# earlier shape (`[^\n]*?\S` straight after `\s*`) took quadratic time on a long
# run of spaces.
_OWN_HEADER_RE = re.compile(
    r"^\*\*🤖\s*(?P<name>[^\s—–-](?:[^—–\-\n]*[^\s—–\-\n])?)\s*[—–-]+\s*Ateles swarm,"
    r"\s*(?P<role>\S(?:[^\n]*?\S)?)\s*\*\*\s*$"
)
# The header's emoji. More than one in a reply is an extra header.
_HEADER_EMOJI = "\U0001f916"
# The contract's verdict line: a bold verdict token alone on its line.
_VERDICT_TOKEN_ALT = "|".join(re.escape(tok) for tok in REVIEW_VERDICT_TOKENS)
_VERDICT_LINE_RE = re.compile(r"^\*\*(" + _VERDICT_TOKEN_ALT + r")\*\*\s*$", re.I)
# Anything else that reads as a verdict statement, in the forms lenses have
# actually written off-contract: `**COMMENT** — observations only`,
# `Verdict: COMMENT`, `__COMMENT__`, `**COMMENT.**`, `### COMMENT`,
# `** COMMENT **` (second security run at bf97b1a4). Upper-case tokens only, so
# prose that happens to start with "Approve" is not counted.
_VERDICT_LIKE_RE = re.compile(
    r"^[#*_\s]*(?:(?i:verdict)\s*[:=—–-][#*_\s]*)?(?:"
    + _VERDICT_TOKEN_ALT
    + r")(?![A-Za-z0-9]|_[A-Za-z0-9])"
)
# Every line break `str.splitlines()` honours. All of them end a line here,
# and only `\n`, `\r\n` and `\r` may end one of the lines up to and including
# the verdict: Markdown does not break a line at U+2028, U+2029, U+0085, a
# form feed or the other separators, so a header "line" ended by one is not a
# line a reader sees (independent security run at 8f51ffc2).
_LINE_BREAK_RE = re.compile(r"\r\n|[\n\r\x0b\x0c\x1c\x1d\x1e\x85  ]")
_PLAIN_LINE_BREAKS = frozenset({"\n", "\r\n", "\r"})
# The one marker line a reply may carry ahead of its header: the head-scoped
# lens marker every panel comment opens with (`compose_lens_review_marker`).
_LEADING_REVIEW_MARKER_RE = re.compile(
    r"^<!--\s*review:[a-z0-9_-]+\s+commit=[0-9a-f]{7,40}\s*-->$", re.I
)
# ateles#1247: a harness's own reply can prepend an acknowledgment line the
# lens never wrote and the posted comment never carries — e.g. the harness
# echoing "Posted: https://github.com/.../issuecomment-…" or "Posted. Reply
# below, reproducing the exact same content…" ahead of the marker/header the
# lens actually composed (confirmed on PR #1149's `pm`/`ux` rounds: the posted
# GitHub comment was the exact documented contract shape, but the harness
# stdout the dispatcher parsed carried one extra line first). This is
# deliberately NOT a blanket "skip any first line" — see `_skip_leading_ack_
# line`. Also deliberately narrow in ITS OWN match: this pattern matches the
# WHOLE candidate line (`\Z`-anchored at the end, `^` at the start), not a
# `Posted`-prefix on arbitrary prose. A genuine lens review is never, in
# full, a bare "Posted" sentence — only a harness-added acknowledgment is.
# Bounding to the two shapes actually observed (a GitHub PR-comment URL, or
# the fixed "Reply below…" sentence) is deliberately tighter than a prefix
# match: a differently-worded future harness echo needs its own alternative
# added here rather than matching by accident, and — the property that
# matters for fail-closed — a LENS'S OWN first line of prose that happens to
# start with the word "Posted" and continues into its own analysis can never
# satisfy `\Z` and so is never treated as an ack line (an earlier, looser
# `^Posted\b` PREFIX version of this pattern was confirmed, during this
# fix's own review, to false-clear exactly that case, since nothing then
# distinguished the lens's own sentence from a harness-injected one — see
# `test_a_lenses_own_prose_that_happens_to_start_with_posted_still_rejects`).
_POSTED_ACK_LINE_RE = re.compile(
    r"^Posted:\s*https://github\.com/\S+?issuecomment-\d+\s*\Z"
    r"|^Posted\.\s+Reply below,\s+reproducing the exact same content"
    r"\s+as returned per the gate-verdict contract\.\s*\Z",
    re.I,
)
# Decoration a copied verdict can sit behind on its line: whitespace, `>`
# quote markers, table pipes, HTML tags. Stripped only for the second-verdict
# veto, never to find the verdict itself.
_LINE_DECORATION_RE = re.compile(r"^(?:\s|>|\||<[^>\n]*>)*")

# ateles#1326: the harness's own standard attribution footer — appended AFTER
# a lens has already written its contract-shaped reply, by an instruction
# layer `SWARM_GITHUB_CONTRACT` does not control — repeats `_HEADER_EMOJI`
# and so reads as a second header to the count at the bottom of
# `lens_own_verdict`. `SWARM_GITHUB_CONTRACT` now tells a gate-verdict
# comment to omit this footer (composition is the primary fix); this pattern
# is the parser-side backstop for the harness round that still adds it
# anyway, per Waxwing's ADR (`ent_4db525509391992dfc5efc03`, PR #1320 comment
# 5856317530): bounded to the ONE real terminal shape, never a general
# "trailing content is fine" rule.
#
# `\Z`-anchored (whole-string end, never mid-body) so it strips ONLY the true
# tail: a footer-shaped string a lens typed into its own prose, or a forged
# second header placed BEFORE the real footer, both leave the header-emoji
# count untouched by this strip and still fail the check that follows it.
# The `Co-Authored-By:` line is optional (some sessions' harness footer is
# the "Generated with" line alone). Its label is bounded to "Claude
# <ModelName> <Version>" rather than arbitrary prose: the model name varies
# release to release (e.g. "Claude Sonnet 5", "Claude Opus 5.5") so the
# version token is left open, but the label may NOT itself contain the
# header emoji or another `**...**`-bold span — an unconstrained `[^\n<]+`
# would let a forged second header hide inside this one optional field and
# be stripped away along with the real footer, defeating the very
# exactly-once check this helper feeds (self-review finding on this PR).
#
# This pattern is applied to text ALREADY run through
# `_normalize_for_blocking_scan` (never to the raw reply): that pass's
# bracketed-spaced-run collapse (`_SPACED_LETTER_RUN_RE`) turns the real
# footer's `[Claude Code]` link text into `[ClaudeCode]` before this ever
# sees it, so the pattern must match the POST-normalization shape, not the
# literal characters a lens's harness appends.
_KNOWN_TERMINAL_FOOTER_RE = re.compile(
    r"\n{1,2}\U0001f916\s*Generated with \[ClaudeCode\]"
    r"\(https://claude\.com/claude-code\)"
    r"(?:\n{1,2}Co-Authored-By:\s*Claude\s+[A-Za-z]+(?:\s+[A-Za-z0-9.]+)?"
    r"\s*<noreply@anthropic\.com>)?"
    r"\n?\s*\Z"
)


def _strip_known_terminal_footer(normalized_text: str) -> str:
    """*normalized_text* with exactly one known, real, terminal attribution
    footer removed from its true end — otherwise *normalized_text* unchanged.

    Takes text already passed through `_normalize_for_blocking_scan` — see
    that pattern's comment for why. Used ONLY to compute the header-emoji
    count in `lens_own_verdict` (ateles#1326). Never applied to the header/
    verdict fixed-position reads, the blocking-token scan, or
    `_VERDICT_LIKE_RE` — those still see the reply exactly as posted.
    """
    return _KNOWN_TERMINAL_FOOTER_RE.sub("", normalized_text)


def _split_lines_keeping_breaks(text: str) -> list[tuple[str, str]]:
    """``(line, break)`` pairs, splitting on every `_LINE_BREAK_RE` break.

    The last pair's break is ``""``. Keeping the break lets the caller refuse
    a header or verdict line ended by anything but a plain newline.
    """
    out: list[tuple[str, str]] = []
    pos = 0
    for m in _LINE_BREAK_RE.finditer(text):
        out.append((text[pos:m.start()], m.group()))
        pos = m.end()
    out.append((text[pos:], ""))
    return out


def _starts_a_markdown_line(line: str) -> bool:
    """True when *line* is not an indented code block: its indentation is at
    most three plain spaces and no tab."""
    lead = line[: len(line) - len(line.lstrip())]
    return len(lead) <= 3 and lead == " " * len(lead)


def _is_marker_or_header(stripped_line: str) -> bool:
    """True when *stripped_line* (already `.strip()`-ed) is the leading
    review marker or a well-formed attribution header, for ANY lens.

    Shared by `_skip_leading_ack_line` and its two callers so the marker/
    header test is written once: `lens_own_verdict` and
    `describe_gate_verdict_position` still do their own `lens_agent`-scoped
    match afterwards (this only answers "is a header shape present here",
    not "is it THIS lens's header").
    """
    return bool(
        _LEADING_REVIEW_MARKER_RE.match(stripped_line)
        or _OWN_HEADER_RE.match(_normalize_for_blocking_scan(stripped_line).strip())
    )


def _skip_leading_ack_line(
    lines: list[tuple[str, str]],
    count: int,
    marker_at: int,
    next_non_blank,
) -> int:
    """Past a harness "Posted: …"-shaped line ONLY when doing so reveals the
    real marker/header the lens composed — never as a blanket skip.

    ateles#1247. `marker_at` is the position `lens_own_verdict` /
    `describe_gate_verdict_position` would otherwise treat as the header (or
    the marker, if one is already recognised there). This looks ONE position
    further only when ALL of these hold: the line at `marker_at` reads as an
    acknowledgment (`_POSTED_ACK_LINE_RE`, not itself a marker or a header),
    and the very next non-blank line IS a marker or a valid header. That
    second condition is what keeps this from broadening acceptance generally:
    a reply that is genuinely prose with no header anywhere still returns
    `marker_at` unchanged, and every existing rejection path (no header
    anywhere, second header, second verdict line, code-indented, non-newline
    break) still runs against whatever position this returns.

    `next_non_blank` is the caller's own blank-line-skip closure, passed in
    rather than reimplemented here, so the two can never silently diverge on
    what counts as blank.
    """
    if marker_at >= count:
        return marker_at
    candidate = lines[marker_at][0].strip()
    if not candidate or _is_marker_or_header(candidate):
        return marker_at
    if not _POSTED_ACK_LINE_RE.match(candidate):
        return marker_at
    nxt = next_non_blank(marker_at + 1)
    if nxt >= count:
        return marker_at
    if _is_marker_or_header(lines[nxt][0].strip()):
        return nxt
    return marker_at


def lens_own_verdict(stdout: str | None, *, lens_agent: str) -> str | None:
    """The lens's OWN verdict, read from a fixed position, or None.

    `skill_runner.SWARM_GITHUB_CONTRACT` and `gate_verdict_instruction` tell
    a gate-owning lens that the FIRST line of its reply is its attribution
    header and the second line its verdict. This reads the verdict from there
    and nowhere else. It returns the verdict when, and only when, all of
    these hold:

      - after any leading blank lines, and at most ONE leading marker line of
        the form `<!-- review:<lens> commit=<sha> -->` (and blank lines after
        it), the first line is a well-formed attribution header naming
        *lens_agent*, matched after `_normalize_for_blocking_scan`;
      - the next non-empty line is a verdict line (`**<TOKEN>**` alone);
      - neither line is indented as code (four spaces or a tab), and every
        line up to and including the verdict line ends in `\\n`, `\\r\\n` or
        `\\r`, never U+2028, U+2029, U+0085, a form feed or another separator;
      - the reply carries no other header (the header emoji appears exactly
        once, AFTER stripping the one known, real, terminal harness
        attribution footer if present — `_strip_known_terminal_footer`,
        ateles#1326) and no other line that reads as a verdict statement
        (`Verdict: COMMENT`, `**COMMENT** — …`, `__COMMENT__`,
        `<td>**APPROVE**</td>`, …).

    Anything else is None. `sign_off_is_warranted` adds the blocking-token
    and `[BLOCKING]` vetoes, which apply anywhere in the reply.

    History (Falco, PR #1181): the first version took the first verdict token
    anywhere; the second the FIRST header or first standalone verdict line;
    the third accepted a single verdict line with no header; the fourth
    required exactly one header outside quoted or copied text, and depended
    on a classifier of quoted text. Each round found a way of quoting the
    classifier missed, the last being HTML blocks (`<details>`, `<blockquote>`,
    `<pre>`, `<code>`, table cells), lazy blockquote continuation, mid-line or
    lower-case spec spans, and Unicode line separators (independent security
    run at 8f51ffc2, BLOCKING). Reading from a fixed position does not need
    to recognise quotes: copied text is never the first line of the reply
    unless the lens put it there.
    """
    lines = _split_lines_keeping_breaks(stdout or "")
    count = len(lines)

    def next_non_blank(i: int) -> int:
        while i < count and not lines[i][0].strip():
            i += 1
        return i

    header_at = next_non_blank(0)
    header_at = _skip_leading_ack_line(lines, count, header_at, next_non_blank)
    if header_at < count and _LEADING_REVIEW_MARKER_RE.match(lines[header_at][0].strip()):
        header_at = next_non_blank(header_at + 1)
    verdict_at = next_non_blank(header_at + 1)
    if verdict_at >= count:
        return None
    if any(brk not in _PLAIN_LINE_BREAKS for _, brk in lines[: verdict_at + 1] if brk):
        return None
    raw_header, raw_verdict = lines[header_at][0], lines[verdict_at][0]
    if not (_starts_a_markdown_line(raw_header) and _starts_a_markdown_line(raw_verdict)):
        return None
    header = _OWN_HEADER_RE.match(_normalize_for_blocking_scan(raw_header).strip())
    want = (lens_agent or "").strip().lower()
    if not want or not header or header.group("name").strip().lower() != want:
        return None
    verdict = _VERDICT_LINE_RE.match(_normalize_for_blocking_scan(raw_verdict).strip())
    if not verdict:
        return None
    scanned = _strip_known_terminal_footer(_normalize_for_blocking_scan(stdout or ""))
    if scanned.count(_HEADER_EMOJI) != 1:
        return None
    for i, (line, _) in enumerate(lines):
        if i == verdict_at:
            continue
        # A veto scan: a look-alike spelling of a verdict token still counts
        # as a second verdict line (the recognisers above stay narrow).
        if any(
            _VERDICT_LIKE_RE.match(_LINE_DECORATION_RE.sub("", form))
            for form in _veto_scan_forms_uncached(line)
        ):
            return None
    return verdict.group(1).lower()


def output_has_blocking_verdict(stdout: str | None) -> bool:
    """True when a blocking verdict token appears ANYWHERE in *stdout*.

    Bold in any case (`**blocked**`), or bare in upper case
    (`REQUEST_CHANGES`). A quotation of another lens's or an earlier round's
    blocking verdict counts: this predicate cannot tell a quote from a
    verdict, so it treats both as "not clear" (principles §§5 and 7). The text
    is scanned in every form `_veto_scan_forms` produces, widened by the
    look-alike fold, and then by `_wildcard_token_hit` for a token with up to
    two unknown characters in it.
    """
    if not stdout:
        return False
    forms = _veto_scan_forms(stdout)
    if any(
        _BLOCKING_VERDICT_BOLD_RE.search(text) or _BLOCKING_VERDICT_BARE_RE.search(text)
        for text in forms
    ):
        return True
    return any(
        _wildcard_token_hit(text, word) for text in forms for word in _BLOCKING_VERDICT_WORDS
    )


def sign_off_is_warranted(stdout: str | None, *, lens_agent: str) -> bool:
    """True only when *stdout* is an unambiguous clear verdict by *lens_agent*.

    The single predicate both dispatcher-side `sign_off` call sites use. It
    clears ONLY when all three hold:

      1. the lens's OWN verdict (`lens_own_verdict`: the reply's first line
         is the attribution header naming *lens_agent* and its next non-empty
         line the verdict) is `SIGNED_OFF` or `APPROVE`;
      2. no blocking verdict token appears anywhere in the output
         (`output_has_blocking_verdict`);
      3. no `[BLOCKING]` finding line appears (`body_has_blocking_findings`).

    History (Falco, PR #1181): the first version branched on `result.ok and
    not body_has_blocking_findings(stdout)`, which never looked for a verdict
    at all. The second took the FIRST verdict token in the output, so a lens
    that quoted an earlier `**SIGNED_OFF**` and then stated its own
    `**BLOCKED**` cleared the gate (second security run, BLOCKING B1). The
    third took the first header or first verdict line, so a quoted clear
    verdict before the lens's own `**COMMENT**` still cleared (second
    security run at e874537f). The fourth accepted a lone quoted or copied
    verdict line with no header (both security runs at bf97b1a4). The fifth
    needed one header outside quoted text, and a header quoted in a form the
    classifier did not know cleared (independent security run at 8f51ffc2); a
    verdict now counts only from a fixed position, the reply's first two
    lines. Mixed or ambiguous output now resolves to "not
    warranted" (`docs/foundation/principles.md` §§5 and 7): the gate stays
    pending and the next panel round asks again, which costs a round, never a
    false clear.
    """
    if lens_own_verdict(stdout, lens_agent=lens_agent) not in SIGN_OFF_CLEAR_VERDICTS:
        return False
    if output_has_blocking_verdict(stdout):
        return False
    return not body_has_blocking_findings(stdout)


def gate_verdict_format_rejected(stdout: str | None, *, lens_agent: str) -> bool:
    """True when *stdout* is refused ONLY because no verdict sits at the fixed
    position: `lens_own_verdict` reads nothing, and the reply carries no
    blocking verdict token and no `[BLOCKING]` finding.

    That reply is neither a pass nor a "no": the lens ran and blocked
    nothing, but its verdict cannot be read. PR #1181 ux review at b76b1376
    (BLOCKING): it used to leave the gate pending with nothing on the PR,
    looking exactly like a lens that objected. It decides only whether a
    notice is posted, never whether a gate clears; `sign_off_is_warranted`
    alone decides that.
    """
    if lens_own_verdict(stdout, lens_agent=lens_agent) is not None:
        return False
    if output_has_blocking_verdict(stdout):
        return False
    return not body_has_blocking_findings(stdout)


_PLAIN_REVIEW_LINE_RE = re.compile(r"^review:[a-z0-9_-]+$", re.I)


def describe_gate_verdict_position(stdout: str | None, *, lens_agent: str) -> str:
    """What stands where the header and verdict should be, as one fixed phrase.

    For the `observed` field of the unreadable-verdict notice. It returns one
    of a closed set of phrases and never any text from the reply, which the
    lens may have copied from author-controlled issue or PR text. Descriptive
    only: it walks the same positions `lens_own_verdict` reads, and nothing
    decides a gate from it.
    """
    text = stdout or ""
    if not text.strip():
        return "the reply is empty"
    lines = _split_lines_keeping_breaks(text)
    count = len(lines)

    def next_non_blank(i: int) -> int:
        while i < count and not lines[i][0].strip():
            i += 1
        return i

    header_at = next_non_blank(0)
    header_at = _skip_leading_ack_line(lines, count, header_at, next_non_blank)
    if header_at < count and _LEADING_REVIEW_MARKER_RE.match(lines[header_at][0].strip()):
        header_at = next_non_blank(header_at + 1)
    if header_at >= count:
        return "nothing follows the review marker"
    raw_header = lines[header_at][0]
    first = _normalize_for_blocking_scan(raw_header).strip()
    if _PLAIN_REVIEW_LINE_RE.match(first):
        return "a plain `review:` line comes before the lens header"
    header = _OWN_HEADER_RE.match(first)
    if not header:
        return "first line is not the lens header"
    if header.group("name").strip().lower() != (lens_agent or "").strip().lower():
        return "first line is another agent's header"
    verdict_at = next_non_blank(header_at + 1)
    if verdict_at >= count:
        return "no verdict line follows the header"
    if any(brk not in _PLAIN_LINE_BREAKS for _, brk in lines[: verdict_at + 1] if brk):
        return "the header or verdict line ends in a character other than a newline"
    raw_verdict = lines[verdict_at][0]
    if not (_starts_a_markdown_line(raw_header) and _starts_a_markdown_line(raw_verdict)):
        return "the header or verdict line is indented as code"
    if not _VERDICT_LINE_RE.match(_normalize_for_blocking_scan(raw_verdict).strip()):
        return "the line after the header is not a verdict line"
    return "the reply carries a second header or a second verdict line"


def gate_verdict_format_next_action(header: str) -> str:
    """`next_action` for `gate_verdict_unreadable_format`: the exact shape."""
    return (
        f"Reformat the reply: line 1 is the lens header `{header}` (only the "
        "`<!-- review:<lens> commit=<sha> -->` marker may come before it); "
        "line 2 is the verdict alone, `**SIGNED_OFF**` or `**APPROVE**` to "
        "pass, or `**BLOCKED**` / `**REQUEST_CHANGES**` plus a `[BLOCKING] "
        "<category>: <summary>` line to block; everything else goes after "
        "line 2 · re-dispatch the lens (on a PR, a push or a close and reopen "
        "re-runs the panel); the gate stays pending until then"
    )


# GitHub's Reviews API accepts exactly these three events.
_REVIEW_EVENT_APPROVE = "APPROVE"
_REVIEW_EVENT_REQUEST_CHANGES = "REQUEST_CHANGES"
_REVIEW_EVENT_COMMENT = "COMMENT"


def parse_merge_refusal(text: str | None) -> str | None:
    """The stated reason a merge was refused, or None when none was reported.

    ateles#565. The steward is instructed (see `merge_authorization_clause`) to
    lead the line with `MERGE REFUSED:` when a control outside the autonomy
    model denies the merge, so a refusal that previously died in a review body
    becomes a parseable signal the dispatcher can escalate.

    Bounded to one line: a refusal reason is a sentence, and letting it run to
    the end of a long aggregation would page the operator with the whole review.
    """
    if not text:
        return None
    m = _MERGE_REFUSED_RE.search(text)
    if not m:
        return None
    reason = m.group("reason").strip().strip("*`").strip()
    return reason or "no reason given"


_MERGE_REFUSED_RE = re.compile(
    re.escape(MERGE_REFUSED_MARKER) + r"\s*(?P<reason>[^\n]{0,300})",
    re.IGNORECASE,
)


def _normalize_for_blocking_scan(text: str) -> str:
    """Decompose *text* to strip combining marks, recompose, fold confusables,
    and collapse spaced-out letter runs (Falco's security review, PR #1181,
    NON-BLOCKING PLAUSIBLE-miss finding; hardened further in the provider-table
    round; hardened again — this docstring's "compose-before-strip" ordering
    bug — in the sign-off keying round, ateles#795 comment 5796296178).

    `_BLOCKING_MARKER_RE` matches the literal ASCII token `[BLOCKING]`. Falco's
    review flagged that a fullwidth, homoglyph, or zero-width-joiner-split
    encoding of that token (e.g. fullwidth `［ＢＬＯＣＫＩＮＧ］`, or an ASCII
    `[BLOCKING]` with a zero-width character spliced between letters) would NOT
    match the regex, so a lens verdict carrying a blocking finding written in
    one of those forms would read as CLEAN and reach `sign_off` — clearing the
    gate on a finding the dispatcher never actually saw as blocking.

    Five widening passes, in this order — DECOMPOSE, STRIP, RECOMPOSE, fold,
    collapse:

      1. NFKD (compatibility **decomposition**) splits every precomposed
         character into base letter + combining marks, and also covers the
         fullwidth/compatibility forms NFKC alone would fold (fullwidth `［` →
         `[`, etc.) — decomposition subsumes that half of NFKC's job.
      2. Every Unicode **format** (category Cf — zero-width joiners/non-joiners,
         BOM, soft hyphen U+00AD, bidi controls, …) and **combining** (category
         Mn, plus the rarer spacing-combining Mc and enclosing Me marks) code
         point is stripped from the now-decomposed text. Because step 1 already
         decomposed every precomposed accented letter (`Í` U+00CD, `Ḃ` U+1E02,
         `Ì`, `Ĩ`, …) into base + mark, this strips them too — not just marks an
         attacker spliced onto an already-ASCII letter, but marks that arrived
         pre-fused into a single code point. Ordering this BEFORE recomposition
         is the fix: doing it after (as the previous revision did, via NFKC
         then strip) let NFKC compose `I` + combining acute (U+0301) into `Í`
         (U+00CD) first, so by the time the strip ran there was no longer a
         separate Mn character to remove — `Í` has no confusables-table entry,
         so it read as clean.
      3. NFKC (compatibility **composition**) recomposes what step 2 left
         (now-bare base letters, since their marks are gone) into their
         canonical single-code-point form. Running this AFTER the strip cannot
         re-introduce a mark: there is nothing left for a base letter to
         recompose WITH — recomposition only rejoins a base with a combining
         character that still follows it, and step 2 already removed every
         such character. It only normalizes width/compatibility variants that
         survived decomposition unmarked.
      4. A small confusables table maps the Cyrillic/Greek look-alikes of the
         ASCII letters in `BLOCKING` (e.g. Cyrillic `І` U+0406, `В` U+0412) to
         their ASCII originals, closing the homoglyph form Falco's finding
         named as a PLAUSIBLE miss. Runs after recomposition so it sees single
         code points, matching the table's keys.
      5. Runs of plain spaces inside an otherwise-bracketed token are collapsed
         (`[ B L O C K I N G ]` -> `[BLOCKING]`) so a spaced-out rendering does
         not evade the marker either. This must run last: it operates on the
         fully-folded text, and nothing after it could re-split or re-mark a
         letter it joins.

    This is a WIDENING of what counts as `[BLOCKING]`, never a narrowing — it
    cannot turn a genuine `[NON-BLOCKING]` into a false block, because the same
    normalization is applied before the same lookbehind-guarded regex runs,
    and the negative lookbehind on `NON-` still applies to the normalized text
    (see `test_zero_width_joiner_split_non_blocking_still_not_flagged` and its
    confusable-form siblings in test_merge_path.py, which pin exactly this).
    """
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = _strip_marks_and_format(decomposed)
    recomposed = unicodedata.normalize("NFKC", stripped)
    folded = recomposed.translate(_CONFUSABLE_TRANSLATION)
    return _SPACED_LETTER_RUN_RE.sub(_collapse_spaced_run, folded)


_ZERO_WIDTH_CHARS = frozenset(
    "​‌‍﻿"  # ZWSP, ZWNJ, ZWJ, BOM/ZWNBSP
)

# Unicode general categories stripped wholesale, on top of the explicit
# `_ZERO_WIDTH_CHARS` set above (kept for the characters it already names
# rather than removed, so the change is additive):
#   Cf — "Format" — zero-width joiners/non-joiners, BOM, the soft hyphen
#        (U+00AD), bidi control characters, and any other invisible format
#        character a future evasion attempt might use. `_ZERO_WIDTH_CHARS`
#        only enumerated four of these by name; category-based stripping
#        closes the class, not just the instances already seen.
#   Mn — "Mark, nonspacing" — combining accents/diacritics, which can be
#        stacked onto an ASCII letter (e.g. "B" + combining acute) to change
#        its rendered/byte form without changing which base letter a human
#        reader perceives. Also what NFKD decomposition of a PRECOMPOSED
#        accented letter (`Í` U+00CD -> `I` + U+0301) leaves behind, which is
#        why this strip must run AFTER decomposition, not after composition —
#        see `_normalize_for_blocking_scan`'s docstring.
#   Mc — "Mark, spacing combining" — combining marks that occupy their own
#        advance width (e.g. some Devanagari vowel signs) rather than
#        overlaying the previous glyph. Included for the same reason as Mn:
#        NFKD can decompose a precomposed spacing-mark sequence into base +
#        Mc, and an Mc left behind after decomposition would be exactly as
#        undetected as an Mn left behind, by the same mechanism.
#   Me — "Mark, enclosing" — marks that draw an enclosure around the base
#        character (e.g. combining enclosing circle, U+20DD). Included for
#        completeness with Mn/Mc: nothing distinguishes an enclosing mark from
#        a nonspacing one for this guard's purpose — both are strippable marks
#        that could be spliced onto or decomposed out of a letter.
_STRIPPED_UNICODE_CATEGORIES = frozenset({"Cf", "Mn", "Mc", "Me"})

def _strip_marks_and_format(decomposed: str) -> str:
    """*decomposed* without its format and combining characters.

    ASCII has none, so text with no non-ASCII is returned as it is. Otherwise
    each DISTINCT character is classified once and the doomed ones are deleted
    in one pass, so the cost follows the number of distinct characters rather
    than the length of the text.
    """
    if decomposed.isascii():
        return decomposed
    doomed = {
        ord(ch): None
        for ch in set(decomposed)
        if not ch.isascii()
        and (ch in _ZERO_WIDTH_CHARS or unicodedata.category(ch) in _STRIPPED_UNICODE_CATEGORIES)
    }
    return decomposed.translate(doomed) if doomed else decomposed

# Common Cyrillic/Greek confusables of the ASCII letters appearing in
# "BLOCKING", mapped to their ASCII originals. Deliberately narrow — this is
# NOT a general confusables table (Unicode TR39 has thousands of entries);
# it covers exactly the letters `_BLOCKING_MARKER_RE` needs, both cases, so an
# attacker cannot swap one letter in the token for a visually-identical
# Cyrillic/Greek one and have it read as clean. Extend this table, never add a
# second one, if another marker needs the same treatment.
#
# This table is now FROZEN to the header and verdict-line RECOGNISERS (see
# `_normalize_for_blocking_scan`): widening it would let more look-alike
# spellings of a clearing token or an agent name read as the real thing. It is
# not a guarantee that no look-alike reads as real there: the letters listed
# here (for example Cyrillic O and Es, Greek iota and nu, Komi Sje) still fold
# to the Latin letter in a recogniser, as they did before the veto scans got
# their own wider table. The veto scans use `_VETO_CONFUSABLE_TO_ASCII` below;
# extend THAT one.
_CONFUSABLE_TO_ASCII: dict[str, str] = {
    # Cyrillic
    "В": "B", "в": "b",  # U+0412 / U+0432 (Cyrillic VE)
    "Ｂ": "B",  # defensive: NFKC already folds fullwidth, kept for clarity
    "О": "O", "о": "o",  # U+041E / U+043E (Cyrillic O) — visually identical to Latin O
    "С": "C", "с": "c",  # U+0421 / U+0441 (Cyrillic ES)
    "К": "K", "к": "k",  # U+041A / U+043A (Cyrillic KA)
    "І": "I", "і": "i",  # U+0406 / U+0456 (Ukrainian/Belarusian I) — Falco's named example
    "Ι": "I", "ι": "i",  # U+0399 / U+03B9 (Greek Iota)
    "Ⲛ": "N",  # U+2C9B (Coptic Capital N) — visually identical to Latin N
    "Ν": "N", "ν": "n",  # U+039D / U+03BD (Greek Nu) — visually identical to Latin N
    "Ԍ": "G",  # U+0524 (Cyrillic Komi Ge) — visually close to Latin G
    "Ꮐ": "G",  # U+13C8 (Cherokee Nah) — visually close to Latin G in some fonts
    # No entry for "L": no common single-codepoint Cyrillic/Greek confusable
    # reads as a bare Latin "L" (deliberately considered and excluded, not an
    # oversight).
}
_CONFUSABLE_TRANSLATION = str.maketrans(_CONFUSABLE_TO_ASCII)

# A run of single characters separated by plain ASCII spaces, inside brackets
# — `[B L O C K I N G]` or `[ BLOCKING ]`. Collapsing interior spaces (but
# never touching text outside a bracketed run) closes the "spaced letters"
# evasion Falco's finding raised as plausible, without turning unrelated
# bracketed prose into a false match (the collapsed text still has to satisfy
# `_BLOCKING_MARKER_RE` afterwards).
_SPACED_LETTER_RUN_RE = re.compile(r"\[\s*(?:[A-Za-z\-]\s*){2,}\]")


def _collapse_spaced_run(match: "re.Match[str]") -> str:
    return "[" + re.sub(r"\s+", "", match.group(0)[1:-1]) + "]"


# ── Scan-side fold: look-alike letters for the veto scans ────────────────────
#
# `_normalize_for_blocking_scan` above is the normalisation the header and
# verdict-line RECOGNISERS use, with the small frozen table above. It stays
# narrow on purpose: a recogniser that read a look-alike spelling of a clearing
# token or an agent name as the real thing would clear a gate on text no human
# wrote that way, so the set of look-alikes it accepts must not grow.
#
# The VETO scans (a blocking verdict token, the `[BLOCKING]` marker, a second
# verdict line) fail the other way: they must see a blocking token however it
# is spelled (principles.md, principle 5: fail closed on the field that carries
# the safety meaning). They therefore fold much more widely, using the table
# below, and look at several forms of the text, any one of which may match.
#
# The table is DERIVED at import time from Unicode character names, not typed
# as a list of characters: a hand list always misses a letter. What is written
# here is only the judgement of which NAMES look like which Latin letter; each
# name is resolved with `unicodedata.lookup`. Extend this table, never add a
# second one, if another marker needs the same treatment.
#
# Folding is by script, and only for letters genuinely drawn like a Latin
# letter. A Greek or Cyrillic letter with no Latin twin (`Δ`, `Ж`, ...) is left
# alone, so ordinary prose in those scripts contains no Latin token after the
# fold; this is not a general TR39 skeleton. What a table cannot know is caught
# by `_wildcard_token_hit`, the bounded backstop below.
#
# letter name -> (upper-case Latin letter or None, lower-case or None)
_GREEK_LOOK_ALIKES: dict[str, tuple[str | None, str | None]] = {
    "ALPHA": ("A", "a"),
    "BETA": ("B", None),
    "EPSILON": ("E", None),
    "ZETA": ("Z", None),
    "ETA": ("H", None),
    "IOTA": ("I", "i"),
    "KAPPA": ("K", "k"),
    "MU": ("M", None),
    "NU": ("N", "n"),
    "OMICRON": ("O", "o"),
    "RHO": ("P", "p"),
    "TAU": ("T", None),
    "UPSILON": ("Y", "u"),
    "CHI": ("X", "x"),
}
_CYRILLIC_LOOK_ALIKES: dict[str, tuple[str | None, str | None]] = {
    "A": ("A", "a"),
    "VE": ("B", "b"),
    "IE": ("E", "e"),
    "ES": ("C", "c"),
    "TE": ("T", None),
    "ER": ("P", "p"),
    "O": ("O", "o"),
    "KA": ("K", "k"),
    "EN": ("H", None),
    "HA": ("X", "x"),
    "EM": ("M", None),
    "U": ("Y", "y"),
    "BYELORUSSIAN-UKRAINIAN I": ("I", "i"),
    "JE": ("J", "j"),
    "DZE": ("S", "s"),
    "KOMI DE": ("D", "d"),
    "QA": ("Q", "q"),
    "WE": ("W", "w"),
    "SHHA": ("H", "h"),
}
# Whole character names with one obvious Latin twin. Reviewed by hand, because
# the names of these scripts' letters (Cherokee, Lisu and Coptic syllables, ...)
# say nothing about how they are drawn. Small capitals are folded to the
# UPPER-case letter they are drawn as, which is also what the bare verdict
# tokens are matched against. Letters of these scripts that are not listed are
# left to the bounded wildcard backstop.
_OTHER_LOOK_ALIKE_NAMES: dict[str, str] = {
    # Greek: the lunate sigma is drawn as `C`; NFKC rewrites it to sigma first,
    # so these are folded BEFORE NFKC (see `_derive_confusable_tables`).
    "GREEK CAPITAL LUNATE SIGMA SYMBOL": "C",
    "GREEK LUNATE SIGMA SYMBOL": "c",
    "GREEK CAPITAL LETTER YOT": "J",
    "GREEK LETTER YOT": "j",
    # Latin-script letters that no decomposition reaches.
    "LATIN SMALL LETTER SCRIPT G": "g",
    "LATIN SMALL LETTER DOTLESS I": "i",
    # Cyrillic / Coptic / Cherokee letters the old table already carried.
    "CYRILLIC CAPITAL LETTER KOMI SJE": "G",
    "COPTIC CAPITAL LETTER NI": "N",
    "CHEROKEE LETTER NAH": "G",
    # Armenian.
    "ARMENIAN CAPITAL LETTER SEH": "U",
    "ARMENIAN SMALL LETTER SEH": "u",
    "ARMENIAN CAPITAL LETTER OH": "O",
    "ARMENIAN SMALL LETTER OH": "o",
    "ARMENIAN SMALL LETTER VO": "n",
    "ARMENIAN SMALL LETTER HO": "h",
    # Cherokee.
    "CHEROKEE LETTER A": "D",
    "CHEROKEE LETTER E": "R",
    "CHEROKEE LETTER I": "T",
    "CHEROKEE LETTER GO": "A",
    "CHEROKEE LETTER GI": "Y",
    "CHEROKEE LETTER GV": "E",
    "CHEROKEE LETTER LA": "W",
    "CHEROKEE LETTER LU": "M",
    "CHEROKEE LETTER MI": "H",
    "CHEROKEE LETTER SV": "R",
    "CHEROKEE LETTER DU": "S",
    "CHEROKEE LETTER YV": "B",
    # Lisu.
    "LISU LETTER BA": "B",
    "LISU LETTER PA": "P",
    "LISU LETTER DA": "D",
    "LISU LETTER TA": "T",
    "LISU LETTER GA": "G",
    "LISU LETTER KA": "K",
    "LISU LETTER CA": "C",
    "LISU LETTER MA": "M",
    "LISU LETTER NA": "N",
    "LISU LETTER SA": "S",
    "LISU LETTER A": "A",
    "LISU LETTER E": "E",
    "LISU LETTER O": "O",
    "LISU LETTER U": "U",
    # Coptic.
    "COPTIC CAPITAL LETTER ALFA": "A",
    "COPTIC SMALL LETTER ALFA": "a",
    "COPTIC CAPITAL LETTER EIE": "E",
    "COPTIC CAPITAL LETTER ZATA": "Z",
    "COPTIC CAPITAL LETTER HATE": "H",
    "COPTIC CAPITAL LETTER KAPA": "K",
    "COPTIC CAPITAL LETTER MI": "M",
    "COPTIC CAPITAL LETTER O": "O",
    "COPTIC SMALL LETTER O": "o",
    "COPTIC CAPITAL LETTER RO": "P",
    "COPTIC SMALL LETTER RO": "p",
    "COPTIC CAPITAL LETTER SIMA": "C",
    "COPTIC SMALL LETTER SIMA": "c",
    "COPTIC CAPITAL LETTER TAU": "T",
    "COPTIC CAPITAL LETTER UA": "Y",
    "COPTIC CAPITAL LETTER KHI": "X",
    # Symbols drawn as a letter.
    "UNION": "U",
    "DOWN TACK": "T",
    "IDEOGRAPHIC NUMBER ZERO": "O",
    # Stand-ins for the underscore of `REQUEST_CHANGES`. DOUBLE LOW LINE is
    # rewritten by NFKC to a space plus a combining mark, so it is folded
    # before NFKC like the lunate sigma.
    "LOWER ONE EIGHTH BLOCK": "_",
    "HORIZONTAL SCAN LINE-9": "_",
    "MODIFIER LETTER LOW MACRON": "_",
    "DOUBLE LOW LINE": "_",
    "UNDERTIE": "_",
    "BOX DRAWINGS LIGHT LEFT": "_",
    # Stand-ins for the brackets of `[BLOCKING]`.
    "LEFT SQUARE BRACKET WITH QUILL": "[",
    "RIGHT SQUARE BRACKET WITH QUILL": "]",
    "MATHEMATICAL LEFT WHITE SQUARE BRACKET": "[",
    "MATHEMATICAL RIGHT WHITE SQUARE BRACKET": "]",
    "LEFT WHITE SQUARE BRACKET": "[",
    "RIGHT WHITE SQUARE BRACKET": "]",
}
# Characters drawn as a bare vertical stroke, which reads as `I` or as `L`
# depending on the font. Name -> (first reading, second reading). The scan
# looks at both readings, and a token that uses both in one word is caught by
# the bounded wildcard backstop.
_AMBIGUOUS_STROKE_NAMES: dict[str, tuple[str, str]] = {
    "CYRILLIC LETTER PALOCHKA": ("L", "I"),
    "CYRILLIC SMALL LETTER PALOCHKA": ("L", "I"),
    "LATIN CAPITAL LETTER IOTA": ("I", "L"),
    "LATIN LETTER DENTAL CLICK": ("I", "L"),
    "COPTIC CAPITAL LETTER IAUDA": ("I", "L"),
    "LISU LETTER I": ("I", "L"),
    "OLD ITALIC LETTER I": ("I", "L"),
    "TIFINAGH LETTER YAN": ("I", "L"),
    "LIGHT VERTICAL BAR": ("I", "L"),
}


@dataclass(frozen=True)
class _ConfusableTables:
    """The derived look-alike tables.

    `stable`: characters NFKC leaves alone, folded AFTER normalisation.
    `pre_nfkc`: characters NFKC would rewrite to something that is not the
    Latin letter, folded BEFORE normalisation.
    `alternates`: for the ambiguous strokes in `stable`, their second reading.
    """

    stable: dict[str, str]
    pre_nfkc: dict[str, str]
    alternates: dict[str, str]


def _derive_confusable_tables(extra_names: "dict[str, str] | None" = None) -> _ConfusableTables:
    """Build the look-alike fold tables from Unicode character names.

    A name this interpreter's Unicode data does not know is skipped and LOGGED,
    never raised: this runs at import in the dispatcher, and a daemon that
    cannot start is a worse outcome than a narrower fold. The tests pin the
    names that matter, so a skip cannot hide there either.
    """
    stable: dict[str, str] = {}
    pre_nfkc: dict[str, str] = {}
    alternates: dict[str, str] = {}

    def add(name: str, latin: str | None, alternate: str | None = None) -> None:
        if not latin:
            return
        try:
            ch = unicodedata.lookup(name)
        except KeyError:
            log.warning("confusable name %r is not in this Unicode data; skipped", name)
            return
        if ch.isascii():
            return
        if unicodedata.normalize("NFKC", ch) != ch:
            pre_nfkc[ch] = latin
        else:
            stable[ch] = latin
        if alternate:
            alternates[ch] = alternate

    for script, letters in (("GREEK", _GREEK_LOOK_ALIKES), ("CYRILLIC", _CYRILLIC_LOOK_ALIKES)):
        for letter_name, (upper, lower) in letters.items():
            add(f"{script} CAPITAL LETTER {letter_name}", upper)
            add(f"{script} SMALL LETTER {letter_name}", lower)
    # Unicode has a small capital for every letter but X.
    for latin in "ABCDEFGHIJKLMNOPQRSTUVWYZ":
        add(f"LATIN LETTER SMALL CAPITAL {latin}", latin)
    for name, latin in {**_OTHER_LOOK_ALIKE_NAMES, **(extra_names or {})}.items():
        add(name, latin)
    for name, (first, second) in _AMBIGUOUS_STROKE_NAMES.items():
        add(name, first, second)
    return _ConfusableTables(stable, pre_nfkc, alternates)


def _derive_confusable_table() -> dict[str, str]:
    return _derive_confusable_tables().stable


_CONFUSABLE_TABLES = _derive_confusable_tables()
_VETO_CONFUSABLE_TO_ASCII: dict[str, str] = _CONFUSABLE_TABLES.stable
# A floor, not a target: a little under the number of entries the derivation
# produces today (160), asserted by a test as well as logged here. Fewer means the Unicode data here lacks names, and the fold is
# narrower than intended (each skipped name was logged above).
_VETO_CONFUSABLE_FLOOR = 150
if len(_VETO_CONFUSABLE_TO_ASCII) < _VETO_CONFUSABLE_FLOOR:
    log.error(
        "look-alike fold table has %d entries, expected at least %d; "
        "the blocking-token scan is narrower than intended",
        len(_VETO_CONFUSABLE_TO_ASCII),
        _VETO_CONFUSABLE_FLOOR,
    )
_VETO_PRE_NFKC_TRANSLATION = str.maketrans(_CONFUSABLE_TABLES.pre_nfkc)
_VETO_TRANSLATIONS = {
    "primary": str.maketrans(_VETO_CONFUSABLE_TO_ASCII),
    "alternate": str.maketrans({**_VETO_CONFUSABLE_TO_ASCII, **_CONFUSABLE_TABLES.alternates}),
    "keep": str.maketrans(
        {k: v for k, v in _VETO_CONFUSABLE_TO_ASCII.items() if k not in _CONFUSABLE_TABLES.alternates}
    ),
}
# A space followed by a combining low line is how an underscore is drawn when
# the mark is stripped to nothing and a plain space is left behind.
_SPACE_THEN_LOW_LINE_RE = re.compile(r"[  ][̲̳]")


def _veto_base(text: str, underscores: bool) -> str:
    """*text* decomposed, stripped of marks and format characters, and
    recomposed: everything the veto folds share, before a table is applied."""
    if underscores:
        text = _SPACE_THEN_LOW_LINE_RE.sub("_", text)
    text = text.translate(_VETO_PRE_NFKC_TRANSLATION)
    return unicodedata.normalize("NFKC", _strip_marks_and_format(unicodedata.normalize("NFKD", text)))


def _fold_for_veto_scan(text: str, *, reading: str = "primary", underscores: bool = True) -> str:
    """*text* normalised for the veto scans.

    The same five passes as `_normalize_for_blocking_scan`, with the wide
    look-alike table. *reading* picks how an ambiguous stroke is read:
    ``primary``, ``alternate`` (its other reading) or ``keep`` (left as it is,
    which the bounded wildcard backstop then treats as an unknown character).
    *underscores* reads a space plus combining low line as ``_``.
    """
    folded = _veto_base(text, underscores).translate(_VETO_TRANSLATIONS[reading])
    return _SPACED_LETTER_RUN_RE.sub(_collapse_spaced_run, folded)


def _veto_scan_forms_uncached(text: str) -> tuple[str, ...]:
    """Every form of *text* a veto scan looks at; a match in ANY of them counts.

    More than one form because no single normalisation is right for all
    spellings: a character folded to a letter can also glue itself to a
    neighbouring word and break its boundary, an ambiguous stroke has two
    readings, and an underscore stand-in is sometimes a space. Looking at the
    previous recogniser form and the bare NFKC form as well means a spelling
    that was detected before this fold existed is still detected.

    Text that is pure ASCII once NFKC has run (the usual case, including
    ligatures and width variants) has nothing for the wide fold to do: every
    form is the NFKC text or its spaced-letter collapse, so only those two are
    built. Otherwise the shared decomposition is done once per underscore
    reading rather than once per form.
    """
    nfkc = unicodedata.normalize("NFKC", text)
    if nfkc.isascii():
        return tuple(dict.fromkeys((_SPACED_LETTER_RUN_RE.sub(_collapse_spaced_run, nfkc), nfkc)))
    forms = [_normalize_for_blocking_scan(text), nfkc]
    bases = [_veto_base(text, True)]
    if _SPACE_THEN_LOW_LINE_RE.search(text):
        bases.append(_veto_base(text, False))
    for base in bases:
        for reading in ("primary", "alternate", "keep"):
            forms.append(_SPACED_LETTER_RUN_RE.sub(_collapse_spaced_run, base.translate(_VETO_TRANSLATIONS[reading])))
    return tuple(dict.fromkeys(forms))


_VETO_FORMS_CACHE: dict[str, tuple[str, ...]] = {}
_VETO_FORMS_CACHE_SIZE = 4


def _veto_scan_forms(text: str) -> tuple[str, ...]:
    """`_veto_scan_forms_uncached`, remembered for the last few texts.

    One reply is scanned by several predicates in a row (the verdict token, the
    marker, the clearing check), each of which would otherwise normalise the
    same text again.
    """
    cached = _VETO_FORMS_CACHE.get(text)
    if cached is not None:
        return cached
    forms = _veto_scan_forms_uncached(text)
    while len(_VETO_FORMS_CACHE) >= _VETO_FORMS_CACHE_SIZE:
        try:
            _VETO_FORMS_CACHE.pop(next(iter(_VETO_FORMS_CACHE)))
        except (KeyError, StopIteration, RuntimeError):
            break
    _VETO_FORMS_CACHE[text] = forms
    return forms


_NON_ASCII_RE = re.compile(r"[^\x00-\x7f]")
_WILDCARD_LIMIT = 2


def _is_unknown_character(ch: str) -> bool:
    return not ch.isascii() and not ch.isspace()


def _bold_before(text: str, end: int) -> bool:
    """True when the text just before *end*, past any whitespace, is `**`."""
    while end > 0 and text[end - 1].isspace():
        end -= 1
    return text[max(0, end - 2) : end] == "**"


def _bold_after(text: str, start: int) -> bool:
    """True when the text from *start*, past any whitespace, begins `**`."""
    while start < len(text) and text[start].isspace():
        start += 1
    return text[start : start + 2] == "**"


def _wildcard_window_matches(text: str, start: int, token: str, *, marker: bool) -> bool:
    n = len(token)
    window = text[start : start + n]
    unknown = 0
    lower_case_letter = False
    for got, want in zip(window, token):
        if got == want:
            continue
        if got.isascii() and got.upper() == want and want.isalpha():
            lower_case_letter = True
            continue
        if _is_unknown_character(got):
            unknown += 1
            if unknown > _WILDCARD_LIMIT:
                return False
            continue
        return False
    if unknown == 0:
        return False  # exact spelling: the regexes' job, not this backstop's
    before = text[start - 1] if start else ""
    after = text[start + n] if start + n < len(text) else ""
    if marker:
        lead = text[max(0, start - 4) : start].upper()
        if lead in ("NON-", "NON_"):
            return False
        if _is_unknown_character(window[0]) and lead[-3:] == "NON":
            return False  # `NON` plus a dash-like character, then BLOCKING]
        # Lower case only counts when a real bracket anchors the token.
        return not lower_case_letter or window[0] == "[" or window[-1] == "]"
    if (before and (before.isalnum() or before == "_")) or (after and (after.isalnum() or after == "_")):
        return False
    if lower_case_letter:
        return _bold_before(text, start) and _bold_after(text, start + n)
    return True


def _wildcard_token_hit(text: str, token: str, *, marker: bool = False) -> bool:
    """True when *text* holds a word the length of *token* that is the token
    with at most two characters replaced by non-ASCII, non-space characters.

    The backstop under the look-alike table (principles.md, principle 5): the
    table cannot name every character that is drawn like a letter, but a
    verdict token with one or two unknown characters in it is still, for a
    scan that must not clear a blocked review, that token. It only fires when
    the rest of the word is the token's exact ASCII letters, so prose in
    another script, which has none, cannot match.
    """
    n = len(token)
    if len(text) < n or not _NON_ASCII_RE.search(text):
        return False
    # A hit needs at least n - 2 of the token's own ASCII characters in the
    # text; counting them is cheap and spares prose in other scripts the scan.
    token_chars = set(token.upper() + token.lower())
    if sum(text.count(ch) for ch in token_chars) < n - _WILDCARD_LIMIT:
        return False
    # A window has at most two unknown characters, so its n - 2 or more exact
    # letters form at most three runs and one of them is at least two letters
    # long: some aligned pair of the token's letters appears in the text. Only
    # windows around such a pair can match, which keeps the scan off the long
    # stretches of non-ASCII text that have no ASCII letters in them at all.
    pair_re, offsets = _wildcard_pairs(token)
    starts: set[int] = set()
    last = len(text) - n
    for hit in pair_re.finditer(text):
        for offset in offsets[hit.group(1).upper()]:
            start = hit.start() - offset
            if 0 <= start <= last:
                starts.add(start)
    return any(_wildcard_window_matches(text, start, token, marker=marker) for start in sorted(starts))


_WILDCARD_PAIRS: dict[str, tuple["re.Pattern[str]", dict[str, list[int]]]] = {}


def _wildcard_pairs(token: str) -> tuple["re.Pattern[str]", dict[str, list[int]]]:
    """A pattern finding every (overlapping) pair of adjacent token letters, and
    the offsets within *token* at which each pair occurs."""
    cached = _WILDCARD_PAIRS.get(token)
    if cached is None:
        offsets: dict[str, list[int]] = {}
        for k in range(len(token) - 1):
            offsets.setdefault(token[k : k + 2].upper(), []).append(k)
        pattern = re.compile("(?=(" + "|".join(re.escape(pair) for pair in offsets) + "))", re.I | re.A)
        cached = _WILDCARD_PAIRS[token] = (pattern, offsets)
    return cached


def body_has_blocking_findings(body: str | None) -> bool:
    """True when a review body carries at least one `[BLOCKING]` finding.

    ateles#595. `[BLOCKING] <category>: <summary>` is the structured field the
    review contract already defines (skill_runner.py) for exactly this purpose,
    so it — not the lens's self-reported verdict token — is the authority on
    whether a review blocks.

    Anchored to the marker rather than a substring search: `[NON-BLOCKING]`
    CONTAINS `BLOCKING`, so a naive `in` check would promote every advisory note
    into a merge-blocking REQUEST_CHANGES and jam the queue this fix exists to
    unjam. Reuses review_learning's marker shape so the two cannot drift.

    Normalizes via `_normalize_for_blocking_scan` before matching (Falco's
    security review, PR #1181) so a fullwidth/homoglyph/zero-width-joiner-split
    encoding of `[BLOCKING]` cannot slip past the guard and reach `sign_off` as
    a false-clean verdict — this is the SAME guard `body_has_blocking_findings`
    already is, this call is what feeds `sign_off`'s clean-verdict check in the
    panel loop (`swarm_dispatch`'s per-lens `sign_off` call site).

    A whole line that only says there are none (`- [x] No [BLOCKING]
    findings.`, the review steward's approval checklist) is not a finding and
    is dropped from each normalized form first (`is_clean_no_blocking_line`).
    Without that, every approval contradicted itself: REQUEST_CHANGES, a
    content-block stamp, an unparseable-verdict page and a fix round for a
    defect nobody reported.
    """
    if not body:
        return False
    forms = tuple(_without_clean_no_blocking_lines(text) for text in _veto_scan_forms(body))
    if any(_BLOCKING_MARKER_RE.search(text) for text in forms):
        return True
    return any(_wildcard_token_hit(text, "[BLOCKING]", marker=True) for text in forms)


# A whole line stating there are no blocking findings, as the review steward
# writes it in its approval checklist: `- [x] No [BLOCKING] findings.` It
# carries the marker without being a finding, so `body_has_blocking_findings`
# drops it before scanning. Deliberately narrow, because this check guards
# merges: an optional list bullet or number, an optional TICKED checkbox, then
# exactly "No [BLOCKING] finding(s)" and an optional full stop, filling the
# whole line. Anything else on the line ("... except the deadline gap", a
# second marker after the full stop) keeps the line, and so the block. It is
# matched against the already-normalized scan forms, so a disguised marker
# that normalizes to ASCII is judged like the ASCII one, and one that does not
# stays on the line for the wildcard backstop to catch.
_CLEAN_NO_BLOCKING_LINE_RE = re.compile(
    r"(?:(?:[-*+]|\d{1,3}[.)])[ \t]+)?(?:\[[xX]\][ \t]+)?"
    r"No[ \t]+\[BLOCKING\][ \t]+findings?\.?",
    re.IGNORECASE,
)


def is_clean_no_blocking_line(line: str) -> bool:
    """True when *line*, a normalized scan-form line, only states that there are
    no blocking findings (`_CLEAN_NO_BLOCKING_LINE_RE`). Surrounding spaces,
    tabs and a carriage return are stripped here rather than matched, so the
    pattern has no leading run to backtrack over."""
    return _CLEAN_NO_BLOCKING_LINE_RE.fullmatch(line.strip(" \t\r")) is not None


def _without_clean_no_blocking_lines(text: str) -> str:
    """*text* with every clean "No [BLOCKING] findings" line removed.

    Splits on `\n` only, so a line joined to a real finding by any other
    separator stays one line, fails the full-line match and still blocks.
    """
    return "\n".join(line for line in text.split("\n") if not is_clean_no_blocking_line(line))


# `[BLOCKING] category: summary`, optionally wrapped in markdown emphasis as
# lenses actually write it (`**[BLOCKING] credential-scope:**` on ateles#558).
# The negative lookbehind on `NON-` is the whole trick — see the docstring.
_BLOCKING_MARKER_RE = re.compile(
    r"(?<!NON-)(?<!NON_)\[BLOCKING\]", re.IGNORECASE
)


def verdict_to_review_event(verdict: str | None, body: str | None = None) -> str:
    """Map an aggregated panel verdict onto a native GitHub review event.

    This is the load-bearing half of ateles#241: it turns a parsed-prose verdict
    into a real review state that GitHub itself enforces (visible in the PR's
    Reviews section and honoured by branch protection), instead of a verdict that
    only the dispatcher can see.

    Mapping — deliberately conservative in one direction only:
      approve         -> APPROVE
      request_changes -> REQUEST_CHANGES
      comment         -> COMMENT
      blocked         -> COMMENT   (blocking is expressed by routing findings
                                    back for a fix, not by hard-blocking merge)
      signed_off      -> COMMENT   (ateles#938 — see below; NEVER APPROVE)
      None            -> COMMENT   (unparseable: never escalate on a guess)

    REQUEST_CHANGES is returned for EXACTLY ONE input. That asymmetry is the
    point: escalating on a mis-parse would block a good PR under branch
    protection, and de-escalating a real REQUEST_CHANGES would defeat the
    feature. Everything ambiguous lands on the inert COMMENT.

    ateles#938 — `signed_off` is deliberately excluded from the APPROVE branch,
    on purpose, forever. SIGNED_OFF certifies that a gate-owning lens's
    `gate_status` write landed and was read back — a claim about a durable
    write, not a judgement about the PR. APPROVE certifies the judgement.
    Mapping `signed_off` to GitHub's `APPROVE` review event would misrepresent
    a write-confirmation as a human/code-owner-equivalent merge authorisation
    on a public PR — exactly the alias Security/Arch rejected for this issue
    (see option C in the issue's swarm spec). `signed_off` is still
    `review_verdict_is_clear` (it does not block the merge path), it is simply
    never the input that produces GitHub's strongest review state.

    ateles#595 — body cross-check. When `body` is supplied and contains at least
    one `[BLOCKING]` marker, the body WINS and REQUEST_CHANGES is returned
    regardless of the token. On ateles#558 the legal lens posted `**COMMENT**`
    above a `[BLOCKING] credential-scope` finding; the token mapped to
    `--comment`, so a real blocker never reached `reviewDecision` and an
    aggregator trusting tokens over bodies counted that lens clear.

    The cross-check only ever ESCALATES, never de-escalates: a body with no
    blocking findings leaves every mapping above untouched, so the one-input
    asymmetry still holds everywhere the lens and its own findings agree.
    `body` is optional so ateles#241's existing callers are unaffected.
    """
    if body_has_blocking_findings(body):
        if verdict != "request_changes":
            log.warning(
                f"[{DAEMON_NAME}] lens verdict '{verdict or 'unparseable'}' "
                "contradicts its own [BLOCKING] findings — submitting "
                "REQUEST_CHANGES on the body (ateles#595)"
            )
        return _REVIEW_EVENT_REQUEST_CHANGES
    if verdict == "approve":
        return _REVIEW_EVENT_APPROVE
    if verdict == "request_changes":
        return _REVIEW_EVENT_REQUEST_CHANGES
    # `signed_off` (ateles#938) falls through here deliberately, alongside
    # `comment`/`blocked`/None — it is a write-confirmation, not a merge
    # judgement, and must never reach _REVIEW_EVENT_APPROVE. Do not add a
    # `verdict == "signed_off"` branch above that returns APPROVE.
    return _REVIEW_EVENT_COMMENT


# ── SIGNED_OFF backlog guard: head-pinning (ateles#938 ruling 2) ─────────────
# Teaching the parser SIGNED_OFF makes every historical `**SIGNED_OFF**`
# comment written before this fix retroactively parseable — including ones
# written against a PR head that has since moved. ateles#938 forbids treating
# that backlog as a blanket merge authorisation ("Do not let a parser fix
# silently convert 93 stale sign-offs into merge authorisations"). The chosen
# control (docs/foundation/data_model.md#record-conventions: "a verdict is
# pinned to the artifact state it judged") is HEAD-PINNING: a SIGNED_OFF only
# counts against the PR head it was actually written against.
#
# Historical SIGNED_OFF bodies often carried a prose `Reviewed commit:` line.
# That line is a reader aid only for merge-readiness / presence (HTML marker +
# formal-review commit_id are authoritative). This parser remains solely for
# the ateles#938 SIGNED_OFF backlog guard below, which still reads the prose
# pin when no marker-era signal exists on older comments.
_REVIEWED_COMMIT_RE = re.compile(
    r"Reviewed commit:\s*`?([0-9a-f]{7,40})`?", re.IGNORECASE
)


def parse_reviewed_commit(body: str | None) -> str | None:
    """The head SHA a review body claims to have judged, or None if absent.

    Bare hex, optionally backtick-wrapped, 7-40 characters (GitHub accepts
    abbreviated SHAs down to 7 hex digits). Absence is common on reviews
    written before this convention existed — callers must treat None as
    "cannot verify pinning", not as "pinned to nothing in particular".
    """
    if not body:
        return None
    m = _REVIEWED_COMMIT_RE.search(body)
    return m.group(1).lower() if m else None


def signed_off_is_head_pinned(body: str | None, current_head_sha: str | None) -> bool:
    """True only when a SIGNED_OFF verdict is pinned to the PR's CURRENT head.

    ateles#938 backlog guard. A SIGNED_OFF whose `Reviewed commit:` line is
    missing, or names a SHA that is not a prefix-match of (nor matched by)
    the current head, does NOT count — the caller must treat it the way a
    stale REQUEST_CHANGES is already treated: not clear, re-review required.
    Fails CLOSED in every ambiguous case (missing commit line, missing current
    head, mismatch) — the default for a newly-parseable historical token must
    be "not yet re-verified", never "clear by omission".

    Matching allows either side to be an abbreviated prefix of the other,
    since `Reviewed commit:` lines written by different agents/rounds are not
    guaranteed to carry the full 40-character SHA.
    """
    reviewed = parse_reviewed_commit(body)
    if not reviewed or not current_head_sha:
        return False
    current = current_head_sha.lower()
    return reviewed == current or current.startswith(reviewed) or reviewed.startswith(current)


def verified_parent_task_note(task_id: str) -> str:
    """The fact a lens is told about a PR delivered from a tracked task.

    Only ever built from ``build_delivery.verified_parent_task`` (Apis's own
    delivery ledger), never from PR body text."""
    return (
        f"VERIFIED PARENT TASK: Apis's own delivery record shows this exact "
        f"head was delivered from tracked task {task_id}. It has no parent issue."
    )


def checks_green_note(head: str) -> str:
    """The prompt line stating that the check gate read *head*'s checks green.

    Empty when *head* is empty: with no green reading for the reviewed head
    (the gate did not run, held, or read a different head) the prompt states
    nothing and the lenses read check status themselves as before. Evidence
    only — it relaxes no lens rule.
    """
    if not head:
        return ""
    return (
        "CURRENT-HEAD CI EVIDENCE: before seating this panel, Apis's check "
        f"gate read every gating check on head `{head}` as green (the same "
        "reading the panel-gated approval tool applies). This fact binds to "
        "that exact SHA: if the PR head you see is not that SHA, ignore it. "
        "It is evidence, not a waiver: it relaxes no lens rule — QA still "
        "judges test coverage — and a check you see failed or pending on "
        "this head is still reported. Do not withhold a verdict or record a "
        "process block only because you could not confirm current-head CI "
        "yourself.\n\n"
    )


def merge_authorization_clause(
    *, auto_merge: bool, pending_gates: set[str] | None = None
) -> str:
    """The merge-authorization paragraph handed to the PR steward.

    ateles#594 gap 3. Extracted from `_vanellus_prompt` so the autonomy clause
    is derived from BOTH inputs that govern it — the flag and the parent issue's
    gate state — in one testable place, rather than from the flag alone.

    The defect this closes: on ateles#592 the dispatch asserted
    "AUTONOMY — YOU MAY MERGE" while the parent issue #585 still had
    `pm: pending` and `impl: pending`. Lanius's fail-open-for-review path is
    correct and was not the bug; the bug is that a fail-open REVIEW state
    propagated into merge AUTHORIZATION language. Nothing stood between that
    clause and a bad merge except the steward re-deriving the gate itself.

    This is ateles#332 inverted: there the prompt forbade a merge the flag
    allowed, producing neither a merge nor an escalation. Authorization language
    must never contradict gate state in EITHER direction — so clear gates never
    upgrade a flag-off posture either.
    """
    pending = {g.strip().lower() for g in (pending_gates or set()) if g.strip()}

    if auto_merge and not pending:
        # Flag ON: the dispatcher deliberately files NO merge checkpoint (see
        # _gate_merge_readiness, which returns early on auto_merge), so if this
        # prompt still said "DO NOT MERGE" nothing would merge AND no checkpoint
        # would be raised — strictly worse than the flag being off. Authorize
        # the merge here, with the hard stops intact.
        return (
            "AUTONOMY — YOU MAY MERGE. Auto-merge is enabled "
            "(APIS_AUTONOMY_AUTO_MERGE=1). Merge via `gh pr merge --squash` "
            "ONLY when ALL hold: parent-issue gate inheritance passes (pm/ux/"
            "arch signed_off, waived, or not_required), every REQUIRED "
            "branch-protection check is green, the PR's base is the repository "
            "DEFAULT branch (never merge a stacked PR whose base is another "
            "open PR's head — state the required merge order instead), and a "
            "head-SHA-matched verdict is APPROVE with Blocking: 0. If any "
            "fails, do NOT merge — post the verdict naming the blocker and "
            "stop. Releases remain human-gated; merging to main is not a "
            "release.\n\n"
            "IF THE MERGE IS REFUSED by a tool-permission gate or any control "
            "outside this authorization, do NOT work around it and do NOT "
            "record the refusal only in your review body — say so explicitly "
            "and prominently in your reply, beginning the line with "
            f"`{MERGE_REFUSED_MARKER}`, so the dispatcher escalates it to the "
            "operator. A refusal nobody sees leaves the PR to rot into a merge "
            "conflict (ateles#565)."
        )

    if auto_merge and pending:
        # ateles#594 gap 3: authorization the gate forbids.
        return (
            "AUTONOMY — DO NOT MERGE. Auto-merge is enabled "
            "(APIS_AUTONOMY_AUTO_MERGE=1), but the parent issue still has "
            f"pre-impl gate(s) PENDING: {', '.join(sorted(pending))}. Gate "
            "inheritance outranks the autonomy flag, so authorization is "
            "withheld for this PR. Recommend and stop: post your aggregated "
            "verdict naming the pending gate(s) as the blocker."
        )

    return (
        "AUTONOMY GUARDRAIL — DO NOT MERGE. Merge is operator-gated: a "
        "blocking checkpoint_brief is filed at the merge boundary; the "
        "operator merges or instructs you to. This overrides any merge "
        "instruction in your standing protocol."
    )


# ── Per-agent GitHub account registry (#109) ─────────────────────────────────
# Canonical login for each of the 8 GitHub-facing agents.  Accounts are named
# `<APIS_OPERATOR_LOGIN>-ateles-<agent>` so that each fork of this public repo
# produces unique GitHub namespaces.  Ateles is forkable — hardcoding
# `ateles-<agent>` would collide for any other operator who forks the project.
# This map is only consulted when the agent's PAT exists (is_provisioned
# returns True); until then, the per-repo shared identity (#95) is used and
# native assignment is skipped.
GITHUB_FACING_AGENTS: frozenset[str] = frozenset({
    "lanius", "pavo", "vanellus", "waxwing",
    "accipiter", "buteo", "phoenicurus", "corvus",
})

# Built at module load from the operator handle so it stays consistent
# throughout a process lifetime.
AGENT_GITHUB_LOGIN: dict[str, str] = {
    a: f"{_OPERATOR_LOGIN}-ateles-{a}" for a in GITHUB_FACING_AGENTS
}


def dispatchable_agents() -> set[str]:
    """Every agent name the swarm can actually dispatch.

    Derived from the SAME structures dispatch uses — the review panel's lenses
    and the spec sections — plus the GitHub-facing roster and the release owner,
    rather than a fourth hand-maintained list. A guard that keeps its own copy of
    the roster drifts exactly like the thing it is guarding (ateles#441).
    """
    from issue_spec import SECTION_BY_AGENT
    from review_panel import LENSES

    agents = {lens.agent for lens in LENSES}
    agents |= set(SECTION_BY_AGENT)
    agents |= set(GITHUB_FACING_AGENTS)
    # Owners that appear in workflow definitions but run outside the panel and
    # spec paths: triage, PR stewardship, and release.
    agents |= {"lanius", "vanellus", "struthio", "cicada"}
    return agents


def workflow_owner_drift(
    workflows: list[dict], known_agents: set[str]
) -> list[tuple[str, str, str]]:
    """Gate owners a workflow names that no agent in the roster answers to.

    ateles#441. `workflow_definition` entities name the agent that owns each
    gate; dispatch picks agents from hardcoded rosters in `issue_spec.py` and
    `review_panel.py`. Nothing compared the two, so when Bombycilla was renamed  # roster-ok: the rename narrative this function exists to prevent
    Waxwing and Gryllus renamed Cicada on 2026-06-12, the workflows kept naming  # roster-ok: same rename narrative
    the old ones and no code noticed.

    The consequence is silent and slow: the renamed agent still runs, still
    returns ok, still writes its section — and the gate never signs, because the
    agent doing the work is not the owner the workflow expects. `pending` is a
    legitimate state, so nothing errors. ateles#416 sat that way for four days,
    and the auto-build handoff is gated on `_gates_green()`, so an unsignable
    gate stalls every downstream PR indefinitely.

    Returns ``(workflow_name, gate_name, owner_agent)`` per unknown owner. An
    empty list means every declared owner is someone the swarm can actually
    dispatch. Pure and side-effect free so the check is trivially testable.
    """
    drift: list[tuple[str, str, str]] = []
    for wf in workflows:
        snap = wf.get("snapshot") or wf
        # Decision 70 renames the scoping key on `workflow` and `batch` to
        # `declaration_scope`; the planning level keeps `project`. This reads
        # the retired `workflow_definition` type, whose 8 live rows all still
        # carry `project`, so the new name is read first and the old one is the
        # fallback. A hard cut here would blank the display name on every
        # existing row (`migration.md`, the `workflow_definition` -> `workflow`
        # re-type, is what removes the fallback).
        scope = snap.get("declaration_scope", snap.get("project", "?"))
        name = snap.get("canonical_name") or wf.get("canonical_name") or (
            f"{scope}|{snap.get('workflow_type', '?')}"
        )
        for gate in snap.get("gates") or []:
            owner = (gate.get("owner_agent") or "").strip()
            if owner and owner not in known_agents:
                drift.append((str(name), str(gate.get("gate_name") or "?"), owner))
    return drift


def declared_gate_names(workflow_snapshot: dict) -> frozenset[str] | None:
    """The gate names a `workflow_definition` snapshot declares, or None.

    ateles#1213. This is the AUTHORITY on which gates apply to an issue, and so
    on whether an absent `gate_status` key means "this workflow never runs that
    gate" (clears) or "the gate applies and nobody wrote it yet" (blocks).

    Returns None — meaning UNKNOWN, on which every caller must fail closed —
    rather than an empty set, whenever the snapshot cannot be read as a gate
    declaration: no `gates` key, a `gates` value that is not a list (after the
    JSON-string decode below), or a list that yields no usable gate name.
    Collapsing those to `frozenset()` would read as "this workflow declares NO
    gates", which clears EVERY gate and waves an unreviewed issue through to
    build — the precise inversion this function exists to prevent.

    `gates` round-trips as a JSON-encoded STRING on most live rows (schema
    inference typed the field as a string) and as a real list on others; both
    shapes are live in prod today, so both are decoded. Same gotcha as
    `parse_gate_status` in `gate_waive.py`.

    CLAUDE.md records that these entities have been wrong before (ateles#719:
    8 workflows carried gate sequences the dispatcher ignored, and disagreed
    with the hardcoded tuples). That is why this reads ONLY the gate NAMES —
    the set of gates that exist for this workflow — and never the owner, phase,
    or `required` flag. A stale owner name cannot mislead this function, and
    the roster drift it would cause is already caught by
    `workflow_owner_drift`.
    """
    raw = workflow_snapshot.get("gates")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return None
    if not isinstance(raw, list):
        return None
    names = {
        str(gate.get("gate_name")).strip()
        for gate in raw
        if isinstance(gate, dict) and gate.get("gate_name")
    }
    return frozenset(names) or None


def agent_github_login(agent: str) -> str:
    """Canonical GitHub login for *agent*, scoped to the current operator.

    Returns ``<APIS_OPERATOR_LOGIN>-ateles-<agent>`` so that each operator's
    fork of Ateles produces globally unique machine-account names (e.g.
    ``markmhendrickson-ateles-pavo``).  The operator handle is read once from
    ``APIS_OPERATOR_LOGIN`` at module load (``_OPERATOR_LOGIN``).

    Args:
        agent: lowercase agent genus name (e.g. "pavo", "lanius").
    """
    return f"{_OPERATOR_LOGIN}-ateles-{agent}"


def is_provisioned(agent: str) -> bool:
    """Return True when the agent's own GitHub PAT is set in the environment.

    Until `<AGENT>_AGENT_PAT` is provisioned this always returns False and the
    system behaves exactly as today (shared per-repo identity, attribution
    header in every comment).  This is the NO-OP guard for #109: with no
    per-agent PATs set, every call site behaves as before.

    Args:
        agent: lowercase agent genus name (e.g. "pavo", "lanius").
    """
    return bool(os.environ.get(f"{agent.upper()}_AGENT_PAT"))


def _token_for_agent_on_repo(agent: str, repo: str) -> str:
    """Four-tier GitHub token resolution for a specific agent + repo.

    Tier 0 — the agent's own GitHub App (operator ruling 2026-10-14): the
              PR-opener App for the builder, ``reviewer_<lens>``'s App for a
              review lens, whenever that App is declared in the environment
              (``lib/github_app_token.py``). A declared App that cannot mint
              answers ``""``; it never falls through to another identity.
    Tier 1 — ``<AGENT>_AGENT_PAT`` (e.g. ``PAVO_AGENT_PAT``): the agent's own
              account.  Present only when the machine account has been created
              and the PAT stored.
    Tier 2 — per-repo identity: ``NEOTOMA_AGENT_PAT`` for ``*/neotoma`` repos,
              else ``ATELES_AGENT_PAT``.  This is the existing #95 behaviour,
              delegated to ``_token_for_repo``.
    Tier 3 — ``GITHUB_TOKEN`` (daemon-level fallback).

    The fallback when Tier 1 is absent is the per-repo shared account (Tier 2),
    NOT a hardcoded ateles-agent.  This preserves the #95 contract exactly.

    Args:
        agent: lowercase agent genus name (e.g. "pavo").
        repo:  full repo slug (e.g. "markmhendrickson/ateles").
    """
    identity = _app_identity_for_agent(agent)
    if identity and identity.startswith(_github_app_token.REVIEWER_IDENTITY_PREFIX):
        lens_key = identity[len(_github_app_token.REVIEWER_IDENTITY_PREFIX):]
        if lens_key in _github_app_token.missing_expected_lens_apps():
            # The roster (ATELES_EXPECTED_LENS_APPS) says this lens has an App on
            # this host, but THIS process has none of its variables. Falling back
            # to a shared token would post as the wrong identity, so refuse.
            roster_problem = _github_app_token.expected_roster_problem()
            log.error(
                f"[{DAEMON_NAME}] the {lens_key} lens is expected to have an App "
                f"({_github_app_token.reviewer_prefix(lens_key)}_*) but this process "
                f"has none of its variables; the {agent} agent has no GitHub "
                "credential this turn"
                + (f" ({roster_problem})" if roster_problem else "")
            )
            return ""
    if identity and _github_app_token.identity_declared(identity):
        # Tier 0 (operator ruling 2026-10-14): the agent's own GitHub App. A
        # declared App that cannot mint answers "" — never a silent fall back
        # to another identity, which would put the wrong author on the record
        # (a lens verdict from the shared account is not read for a lens that
        # has an App of its own, see `lens_authors`).
        try:
            return _github_app_token.identity_token(identity, repo)
        except _github_app_token.AppTokenError as exc:
            log.error(
                f"[{DAEMON_NAME}] the {identity} App is declared but cannot mint a "
                f"token ({exc}); the {agent} agent has no GitHub credential this turn"
            )
            return ""
    agent_pat = os.environ.get(f"{agent.upper()}_AGENT_PAT", "")
    if agent_pat:
        return agent_pat
    # Tier 2 → 3 already implemented by _token_for_repo.
    return _token_for_repo(repo)


# Agents that open pull requests act as the PR-opener App (when configured).
# The opener must differ from every approving App: an App cannot approve a PR
# it opened, and each reviewer approves as its own App.
_PR_OPENER_AGENTS = frozenset({"cicada"})


def _app_identity_for_agent(agent: str) -> str:
    """The per-identity App an agent acts as, or "" when it has none by role."""
    name = (agent or "").strip().lower()
    if name in _PR_OPENER_AGENTS:
        return _github_app_token.PR_OPENER_IDENTITY
    for lens in LENSES:
        if lens.agent == name:
            return _github_app_token.reviewer_identity(lens.lens)
    return ""


def lens_comment_authors_resolution() -> lens_authors.Resolution:
    """The GitHub identities the swarm posts lens verdict comments as, and the
    identity sources that could not be read.

    The one source every reader of lens verdict comments uses (the dispatcher's
    own and `approve_pr_as_app.py`): see `lens_authors` for where each
    identity comes from. A lens agent's own `<AGENT>_AGENT_PAT` is resolved
    through `GET /user` like the shared tokens; its login is not derived from
    the agent's name, so a token that does not resolve admits nobody. May read
    from GitHub (cached): call from async code through `asyncio.to_thread`.
    """
    return lens_authors.resolve(
        extra_token_envs=[f"{lens.agent.upper()}_AGENT_PAT" for lens in LENSES]
    )


def lens_comment_authors() -> frozenset[str]:
    """Admitted authors only when every configured source resolved.

    Call `lens_comment_authors_resolution` where the reason for a failure is
    needed. A partial set must never shrink historical verdicts silently.
    """
    resolution = lens_comment_authors_resolution()
    return resolution.authors if resolution.complete else frozenset()


def lens_explicit_objection(body: str, *, lens_agent: str) -> str | None:
    """Why a lens comment EXPLICITLY objects, or None.

    Explicit means a parsed `REQUEST_CHANGES` / `BLOCKED` verdict, a
    `[BLOCKING]` finding, or a blocking verdict token in the body. An unreadable
    verdict is not an explicit objection here: this is the test applied to a
    comment from an account that is not an admitted swarm identity, where an
    objection can only delay (hold a merge or an approval) and never clear
    anything, so only a plain objection is worth a hold.
    """
    verdict = lens_own_verdict(body, lens_agent=lens_agent)
    if verdict in {"request_changes", "blocked"}:
        return verdict.upper()
    if body_has_blocking_findings(body):
        return "[BLOCKING] finding"
    if output_has_blocking_verdict(body):
        return "blocking verdict token in body"
    return None


# ── QE3: eval-authoring affordance — PR-branch worktree for the qa lens ───────
#
# The qa lens (Phoenicurus) must AUTHOR an eval fixture, run it, commit, and push
# to the PR branch (the eval-backed qa gate, QE2). That needs a writable checkout
# of the PR branch — which a diff-only review child does not have. These helpers
# prepare a throwaway `git worktree` off the local neotoma clone, set its push
# URL to authenticate as the agent's own account (#109), and clean it up after.
#
# Scope: neotoma PRs only (the eval harness lives there). Best-effort: any failure
# returns None and the qa child falls back to diff-only + records the harness as
# unavailable — the gate never stalls on worktree prep.

# Local clone the worktree is based on. neotoma-rc-src is the prod-server's
# checkout; we add a SEPARATE worktree off it (never mutate it in place — the
# shared-checkout/daemon-fragility hazard).
NEOTOMA_LOCAL_CHECKOUT = os.path.expanduser(
    os.environ.get("NEOTOMA_LOCAL_CHECKOUT", "~/neotoma-rc-src")
)

# Auto-release (push_main trigger): the only repo with a publishable release
# pipeline. A merge to any other repo's main does not prepare a release.
PHOENICURUS_RELEASE_REPO = os.environ.get(
    "PHOENICURUS_RELEASE_REPO", "markmhendrickson/neotoma"
)
# The release repo's default branch. A check_suite:completed on this branch is
# the signal that a merge's CI has settled — the retry that lets a push_main
# deferred on in-progress/red CI finally prepare (prepare.py leaves the SHA lock
# unstamped on those transient deferrals precisely so this retry can fire).
PHOENICURUS_RELEASE_BRANCH = os.environ.get("PHOENICURUS_RELEASE_BRANCH", "main")
# Cap on the synchronous half of prepare.py (preflight + spawning the detached
# prepare agent). Generous: it shells out to git and `gh run list`.
PHOENICURUS_PREPARE_TIMEOUT_S = int(
    os.environ.get("PHOENICURUS_PREPARE_TIMEOUT_S", "300")
)
# Cap on publish.py invoked from an email approval. Publish is the whole
# irreversible sequence (merge RC, tag, await npm, GitHub Release, deploys), so
# this is generous — well above the npm-publish wait.
PHOENICURUS_PUBLISH_TIMEOUT_S = int(
    os.environ.get("PHOENICURUS_PUBLISH_TIMEOUT_S", "1800")
)


async def _git(args: list[str], cwd: str, timeout: int = 60) -> tuple[int, str, str]:
    """Run a git command, returning (rc, stdout, stderr). Never raises."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            *args,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")
    except Exception as exc:  # noqa: BLE001 — best-effort
        return 1, "", str(exc)


async def prepare_pr_worktree(repo: str, pr_number: int, agent: str) -> str | None:
    """Prepare a writable worktree of a PR branch for the qa eval-authoring child.

    Returns the worktree path, or None on any failure (best-effort).

    Steps:
      1. Verify the local base clone exists (NEOTOMA_LOCAL_CHECKOUT).
      2. ``git fetch origin pull/<n>/head`` into a temp ref.
      3. ``git worktree add --detach <tmp> FETCH_HEAD`` — isolated from the base.
      4. Point the worktree's ``origin`` push URL at
         ``https://x-access-token:<token>@github.com/<repo>.git`` so the child's
         ``git push`` authenticates as the agent (#109), independent of the base
         clone's SSH remote.

    Only neotoma is supported (the eval harness lives there); other repos -> None.
    """
    if not repo.endswith("/neotoma"):
        return None
    base = NEOTOMA_LOCAL_CHECKOUT
    if not os.path.isdir(os.path.join(base, ".git")):
        log.warning(
            f"[{DAEMON_NAME}] QE3: local neotoma checkout absent at {base} — "
            "qa child falls back to diff-only (no eval authoring)"
        )
        return None

    # Fetch the PR head into FETCH_HEAD on the base clone (shared object store).
    rc, _, err = await _git(
        ["fetch", "origin", f"pull/{pr_number}/head"], cwd=base, timeout=120
    )
    if rc != 0:
        log.warning(
            f"[{DAEMON_NAME}] QE3: fetch pull/{pr_number}/head failed: {err.strip()}"
        )
        return None

    wt = tempfile.mkdtemp(prefix=f"qa_eval_pr{pr_number}_")
    rc, _, err = await _git(
        ["worktree", "add", "--detach", wt, "FETCH_HEAD"], cwd=base
    )
    if rc != 0:
        log.warning(f"[{DAEMON_NAME}] QE3: worktree add failed: {err.strip()}")
        shutil.rmtree(wt, ignore_errors=True)
        return None

    # Authenticate pushes as the agent's own account WITHOUT writing any token to
    # disk or into a remote URL.
    #
    # SECURITY (Loxia #134): embedding the token in remote.origin.url
    # (https://x-access-token:<token>@...) leaks it two ways — it persists in the
    # worktree's .git config on disk, AND git echoes the full remote URL (token
    # included) in error output when a push fails, which could surface in the
    # child's stderr → harness_event / GitHub comment / daemon log. Instead:
    #   1. set origin to a CLEAN HTTPS URL (no token) — push failures echo only
    #      https://github.com/<repo>.git, never a secret;
    #   2. configure `gh` as the credential helper for this worktree, which
    #      supplies the token from the child's GH_TOKEN/GITHUB_TOKEN env (injected
    #      by run_skill from the per-agent token) at push time. The token lives
    #      only in process env, never on disk.
    # extensions.worktreeConfig keeps both settings scoped to this throwaway
    # worktree, never the shared base-clone config (the prod-server's checkout).
    token = _token_for_agent_on_repo(agent, repo)
    if token:
        await _git(["config", "extensions.worktreeConfig", "true"], cwd=wt)
        await _git(
            ["config", "--worktree", "remote.origin.url",
             f"https://github.com/{repo}.git"],
            cwd=wt,
        )
        await _git(
            ["config", "--worktree",
             "credential.https://github.com.helper", "!gh auth git-credential"],
            cwd=wt,
        )
    else:
        log.info(
            f"[{DAEMON_NAME}] QE3: no token for {agent} on {repo} — qa child can "
            "write+run the eval locally for the QA report but cannot push "
            "(degraded-but-functional)"
        )

    log.info(f"[{DAEMON_NAME}] QE3: prepared PR worktree {wt} for {agent} on {repo}#{pr_number}")
    return wt


async def cleanup_pr_worktree(worktree: str | None) -> None:
    """Remove a worktree prepared by prepare_pr_worktree. Best-effort/idempotent."""
    if not worktree:
        return
    base = NEOTOMA_LOCAL_CHECKOUT
    if os.path.isdir(os.path.join(base, ".git")):
        await _git(["worktree", "remove", "--force", worktree], cwd=base)
    shutil.rmtree(worktree, ignore_errors=True)


def _agent_prompt_instruction(agent: str, role: str) -> str:
    """Return the prompt instruction block for GitHub comment identity.

    When the agent is provisioned (its own PAT exists) the agent posts AS
    ITSELF — no in-body attribution header is needed and the instruction tells
    it so.  When unprovisioned (current reality for all agents) it gets the
    existing "shared account — prepend the header" instruction.

    This helper centralises the conditional so every call site stays coherent
    in both states without scattered if/else branches.

    Args:
        agent: lowercase agent genus name.
        role:  human-readable role description for the header text.
    """
    if is_provisioned(agent):
        return (
            f"You are posting as your own GitHub account "
            f"(`{agent_github_login(agent)}`). "
            "Do NOT add an attribution header — your avatar and account name "
            "already identify you."
        )
    return (
        f"Begin any GitHub comment you post with "
        f"`{attribution_header(agent, role)}` — the GitHub "
        "account is shared, so the comment body is your identity."
    )


def attribution_header(agent: str, role: str) -> str:
    """First line of every swarm-authored GitHub comment posted under a SHARED account.

    PR-87 dogfood feedback: comments posted through a shared GitHub identity
    (or the operator's keyring) are indistinguishable from the operator
    without an in-body attribution line.  Until per-agent machine accounts
    are provisioned (#109), this line IS the agent identity on GitHub.

    When the agent has its own account (is_provisioned returns True) callers
    should use _agent_prompt_instruction instead, which omits the header so
    the agent does not redundantly label itself.  This function always returns
    the non-empty header string — gating on provisioning belongs at the call
    site via _agent_prompt_instruction.
    """
    return f"**\U0001f916 {agent.capitalize()} — Ateles swarm, {role}**"


def gate_verdict_instruction(agent: str, role: str) -> str:
    """The verdict format every gate-owning lens prompt asks for (ateles#795).

    `lens_own_verdict` reads a gate verdict ONLY from a fixed position: the
    reply's first line is the lens's attribution header and its second line
    the verdict. Every prompt whose verdict can clear a gate states that rule
    in the same words (`GATE_VERDICT_POSITION_RULE`, also in
    `skill_runner.SWARM_GITHUB_CONTRACT`). Unlike `_agent_prompt_instruction`,
    the header is required here on a provisioned account too: the dispatcher
    reads the reply, not the posted comment (both security runs at bf97b1a4).
    """
    return (
        "GATE VERDICT (ateles#795): the dispatcher records your gate result, "
        "signed with your own identity, ONLY from your own verdict in the "
        f"reply you return here, and {GATE_VERDICT_POSITION_RULE}. The header "
        f"is exactly `{attribution_header(agent, role)}`. The verdict line is "
        "`**SIGNED_OFF**` (or `**APPROVE**`) when the gate passes, or "
        "`**BLOCKED**` / `**REQUEST_CHANGES**` plus a "
        "`[BLOCKING] <category>: <summary>` line when it does not. Write the "
        "header first even if you post from your own GitHub account, and do "
        "not start the reply with the `review:` lines, any spec section, or "
        "any other text; everything else goes after the verdict line. Do not "
        "reproduce your header, another agent's header, or an earlier "
        "verdict line anywhere else in the reply, not even quoted or fenced. "
        "A reply whose first line is not your header, whose second line is "
        "not your verdict, or that carries a second header or verdict line is "
        "read as NOT passing, and the gate stays pending."
    )


def compose_fallback_comment(
    lens: str, agent: str, text: str, commit_sha: str = ""
) -> str:
    """Body for a dispatcher-posted review comment (panelist could not post).

    The approval tool reads a lens's posted comment with `lens_own_verdict`
    alone: at most one head marker, then the lens's header, then its verdict.
    So when the lens's own reply already reads that way (it opens with its
    header, optionally after its own marker for this head), the comment is the
    head marker followed by that reply, with nothing between them, and it must
    read the same as the reply did. The earlier shape put a plain
    `review:<lens>` line and a second, dispatcher-written header ahead of the
    lens's own, so the tool found no verdict at the fixed position and every
    fallback verdict, arch's included, read as missing. A reply with no
    readable verdict of its own keeps the dispatcher header, which reads as
    before (no verdict, never a pass).
    """
    marker = compose_lens_review_marker(lens, commit_sha)
    footer = (
        f"_Posted by the Apis dispatcher on behalf of {agent} — the "
        "panelist could not post its comment directly._"
    )
    reply = (text or "").lstrip("\r\n")
    own_marker = f"{marker}\n"
    if _normalise_full_sha(commit_sha) and reply.startswith(own_marker):
        reply = reply[len(own_marker):]
    if _normalise_full_sha(commit_sha) and lens_own_verdict(reply, lens_agent=agent):
        body = f"{marker}\n{reply.rstrip()}\n\n{footer}"
        if _reader_view(body, agent) == _reader_view(text, agent):
            return body
    return (
        f"{marker}\n"
        f"{attribution_header(agent, f'{lens} lens panelist')}\n\n"
        f"{text}\n\n"
        f"{footer}"
    )


# A lens run on Fly returns its review in delimited sections: it holds a
# read-only GitHub token and no Neotoma tools, so the dispatcher publishes.
DISPATCHER_REVIEW_BEGIN = "<<<DISPATCHER_REVIEW>>>"
DISPATCHER_REVIEW_END = "<<<END_DISPATCHER_REVIEW>>>"
DISPATCHER_EXPECTATION_BEGIN = "<<<DISPATCHER_EXPECTATION_UPDATE>>>"
DISPATCHER_EXPECTATION_END = "<<<END_DISPATCHER_EXPECTATION_UPDATE>>>"
_RETURNED_DELIM_RE = re.compile(
    r"^[ \t\r]*(?P<d><<<(?:END_)?DISPATCHER_(?:REVIEW|EXPECTATION_UPDATE)>>>)[ \t\r]*$",
    re.M,
)
_RETURNED_KINDS = {
    DISPATCHER_REVIEW_BEGIN: ("review", True),
    DISPATCHER_REVIEW_END: ("review", False),
    DISPATCHER_EXPECTATION_BEGIN: ("expectation", True),
    DISPATCHER_EXPECTATION_END: ("expectation", False),
}
# What the readers accept as swarm state is `lens_authors._VERDICT_SHAPED_RE`
# (any `review:<name>` form, aggregation, deferral and notice markers, found
# anywhere in a body). A returned response containing any of it is refused,
# never cleaned: the dispatcher adds the one marker itself.
_FOREIGN_MARKER_RE = lens_authors._VERDICT_SHAPED_RE
_MAX_RETURNED_TEXT = 60_000
_NO_NEOTOMA_NOTE = (
    "You have no Neotoma tools on this run: do not try to retrieve or store "
    "anything. Everything you need (your pre-registered expectations, the "
    "gate and verdict rules) is in this prompt, and the dispatcher records "
    "your review and any gate result."
)


def _no_neotoma_note_if_on_fly(lens: str) -> str:
    """The no-Neotoma-tools note, only for a run that will go to Fly."""
    if fly_runner.wants_fly(None, model_tiering.lens_review_class(lens)):
        return "\n\n" + _NO_NEOTOMA_NOTE
    return ""


def _returned_sections(text: str) -> tuple[dict[str, list[str]], str] | None:
    """Locate the delimited sections by offset, so no line is re-split or
    re-joined: each section is the exact substring between its delimiter lines.
    Returns (bodies by kind, the text outside every section), or None when a
    delimiter is unmatched, nested, or ends the wrong section."""
    found: dict[str, list[str]] = {"review": [], "expectation": []}
    outside: list[str] = []
    open_kind, body_start, cursor = "", 0, 0
    for m in _RETURNED_DELIM_RE.finditer(text):
        kind, is_begin = _RETURNED_KINDS[m.group("d")]
        if is_begin and not open_kind:
            outside.append(text[cursor:m.start()])
            open_kind, body_start = kind, m.end() + 1
        elif not is_begin and open_kind == kind:
            found[kind].append(text[body_start:m.start()])
            open_kind, cursor = "", m.end() + 1
        else:
            return None
    if open_kind:
        return None
    outside.append(text[cursor:])
    return found, "\n".join(outside)


def _has_veto(text: str) -> bool:
    return output_has_blocking_verdict(text) or body_has_blocking_findings(text)


def _reader_view(text: str, lens_agent: str) -> tuple:
    """Everything the gate reader decides about *text*, from its own readers."""
    return (
        lens_own_verdict(text, lens_agent=lens_agent),
        output_has_blocking_verdict(text),
        body_has_blocking_findings(text),
        sign_off_is_warranted(text, lens_agent=lens_agent),
    )


def _outside_is_ambiguous(outside: str) -> bool:
    """True when text outside the verdict section holds a header or any line
    that reads as a verdict statement (it would be a second verdict)."""
    if _HEADER_EMOJI in _normalize_for_blocking_scan(outside):
        return True
    return any(
        _VERDICT_LIKE_RE.match(_LINE_DECORATION_RE.sub("", form))
        for line in outside.splitlines()
        for form in _veto_scan_forms_uncached(line)
    )


def parse_returned_lens_review(
    stdout: str, lens_agent: str = ""
) -> tuple[str, str | None] | None:
    """The review and optional expectation update a return-only lens returned.

    Invariant: a response the gate reader would refuse never becomes one it
    accepts because a later step changed it. So the response is judged as it
    arrived, with the existing readers: it must carry no swarm marker at all,
    exactly one well-formed review section and at most one expectation section
    (never nested), nothing outside them that reads as a second verdict or
    header, and any veto in the whole response must be in the review itself.
    The review is the exact substring between its delimiter lines (outer
    newlines only are dropped), the reader must decide the same about it after
    that as before, and it must carry a readable own verdict. Anything else is
    None and the lens run is failed."""
    if _FOREIGN_MARKER_RE.search(stdout or ""):
        return None
    parsed = _returned_sections(stdout)
    if parsed is None:
        return None
    found, outside = parsed
    if len(found["review"]) != 1 or len(found["expectation"]) > 1:
        return None
    raw_review = found["review"][0]
    raw_update = found["expectation"][0] if found["expectation"] else ""
    if _outside_is_ambiguous(outside + "\n" + raw_update):
        return None
    if _has_veto(stdout) and not _has_veto(raw_review):
        return None
    review = raw_review.strip("\r\n")
    update = raw_update.strip("\r\n")
    if not review.strip() or len(review) > _MAX_RETURNED_TEXT or len(update) > _MAX_RETURNED_TEXT:
        return None
    if _reader_view(raw_review, lens_agent) != _reader_view(review, lens_agent):
        return None
    if lens_own_verdict(review, lens_agent=lens_agent) is None:
        return None  # agreeing on "unreadable" is not acceptance
    return review, (update if update.strip() else None)


def verified_remote_comment(lens: str, agent: str, review: str, head_sha: str) -> str | None:
    """The final comment body for a returned review, or None when the readers
    decide anything different about the body than about the judged review.
    Run when the review is accepted and again immediately before it is posted,
    on every publishing path."""
    body = compose_remote_lens_comment(lens, review, head_sha)
    return body if _reader_view(body, agent) == _reader_view(review, agent) else None


def unwrap_returned_review(
    result: SkillResult, lens_agent: str = "", lens: str = "", head_sha: str = ""
) -> tuple[SkillResult, str | None]:
    """A return-only lens's result with its stdout reduced to the extracted
    review text, plus its expectation update. A truncated output (the tail
    only, so an earlier objection may be lost) or one that does not parse is a
    failed run with no stdout: nothing is persisted, posted or signed."""
    if not result.ok:
        return result, None
    parsed = (
        None if getattr(result, "output_truncated", False)
        else parse_returned_lens_review(result.stdout, lens_agent)
    )
    if parsed is not None and lens and (
        verified_remote_comment(lens, lens_agent, parsed[0], head_sha) is None
    ):
        parsed = None  # the final comment would be read differently
    if parsed is None:
        return dataclasses.replace(
            result, ok=False, stdout="",
            error="the lens did not return exactly one well-formed review block",
        ), None
    return dataclasses.replace(result, stdout=parsed[0]), parsed[1]


class CombinedPassResults(dict):
    """The combined pass's accepted results (lens -> SkillResult, read as a
    plain dict), plus the lenses among them that ran return-only and the
    expectation updates those returned, so the panel loop publishes them the
    same as a single return-only lens's."""

    def __init__(
        self,
        results=(),
        *,
        remote_lenses=frozenset(),
        expectation_updates: dict[str, str] | None = None,
    ) -> None:
        super().__init__(results)
        self.remote_lenses: frozenset[str] = frozenset(remote_lenses)
        self.expectation_updates: dict[str, str] = dict(expectation_updates or {})


def compose_remote_lens_comment(lens: str, text: str, commit_sha: str) -> str:
    """The comment posted for a return-only lens: this lens's head marker, a
    newline, then the reviewed bytes unchanged (no normalising, no footer: any
    marker was refused before this point)."""
    return f"{compose_lens_review_marker(lens, commit_sha)}\n{text}"


# Stable marker embedded in every Vanellus aggregation comment so the
# dispatcher can detect whether the comment landed (dedup / missing-check).
_VANELLUS_COMMENT_MARKER = "<!-- vanellus-aggregation -->"
_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
_AGGREGATION_MARKER_RE = re.compile(
    r"<!--\s*vanellus-aggregation(?P<attrs>(?:\s[^>]*)?)-->", re.IGNORECASE
)
_AGGREGATION_SUPERSEDED_RE = re.compile(
    r"<!--\s*vanellus-aggregation-superseded\s+by=(?P<sha>[0-9a-f]{40})\s*-->",
    re.IGNORECASE,
)


def _normalise_full_sha(value: str) -> str:
    sha = (value or "").strip().lower()
    return sha if _FULL_SHA_RE.fullmatch(sha) else ""


# Check-run conclusions that make a head's CI "failing".
_FAILING_CHECK_CONCLUSIONS = ("failure", "timed_out", "cancelled", "action_required")

# Checks that read only the PR BODY, never the code: no push can fix them, and
# editing the body re-runs them. A head whose only failures are these is not a
# CI-fix round. Names are the check-run names GitHub reports (the job `name:`).
PR_BODY_ONLY_CHECKS = frozenset({"design basis line"})

# `_required_ci_state` value for a head whose only failing checks are in
# PR_BODY_ONLY_CHECKS. Not "green" (merge still holds) and not "failing" (no
# fix round is routed).
CI_STATE_PR_BODY_ONLY = "failing_pr_body_only"


_SUPERSEDING_CONCLUSIONS = frozenset(
    {"success", "neutral", "skipped", *_FAILING_CHECK_CONCLUSIONS}
)


def _latest_check_runs(runs: list[dict]) -> list[dict]:
    """Drop superseded re-runs of the PR-body checks only; keep every other run.

    Editing the PR body re-runs a check that reads it (PR_BODY_ONLY_CHECKS) and
    leaves the superseded run beside it on the commit. Only those checks are
    collapsed to their newest run, keyed by name and app. Every other check run
    is kept as it stands: two workflows can each carry a job of the same name
    (this repository has two `pytest` jobs), and a check-run carries no workflow
    identity here, so collapsing by name could hide one workflow's failure
    behind the other's success.

    Fail closed: a body-check run with no readable id is never superseded and
    never supersedes, and when the newest run of a body check is not completed
    with a known conclusion, every run of that check is kept.
    """
    groups: dict[tuple[str, str], list[dict]] = {}
    kept: list[dict] = []

    def _run_id(run: dict) -> int:
        value = run.get("id")
        if isinstance(value, bool):
            return 0
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    for run in runs:
        name = (run.get("name") or "").strip()
        if name not in PR_BODY_ONLY_CHECKS or _run_id(run) <= 0:
            kept.append(run)
            continue
        app = str((run.get("app") or {}).get("id") or "")
        groups.setdefault((name, app), []).append(run)

    for group in groups.values():
        newest = max(group, key=_run_id)
        if (
            newest.get("status") == "completed"
            and newest.get("conclusion") in _SUPERSEDING_CONCLUSIONS
        ):
            kept.append(newest)
        else:
            kept.extend(group)
    return kept


def _normalise_github_review_id(value: object) -> str:
    """Return a positive GitHub review id, or ``""`` when it is not valid."""
    if isinstance(value, bool):
        return ""
    try:
        review_id = int(str(value).strip())
    except (TypeError, ValueError):
        return ""
    return str(review_id) if review_id > 0 else ""


def compose_lens_review_marker(lens: str, commit_sha: str) -> str:
    """Head-scoped lens marker, or a detectable legacy line if head is unknown."""
    sha = _normalise_full_sha(commit_sha)
    if sha:
        return f"<!-- review:{lens} commit={sha} -->"
    return f"review:{lens}"


def compose_aggregation_marker(commit_sha: str, block_kind: str | None = None) -> str:
    """Authoritative Vanellus marker for one exact PR head."""
    sha = _normalise_full_sha(commit_sha)
    if not sha:
        return _VANELLUS_COMMENT_MARKER
    kind = block_kind if block_kind in {"content", "process"} else None
    suffix = f" block_kind={kind}" if kind else ""
    return f"<!-- vanellus-aggregation commit={sha}{suffix} -->"


def parse_aggregation_marker(body: str | None) -> dict[str, str | None]:
    """Parse authoritative aggregation metadata; prose SHA lines are ignored."""
    commit = block_kind = superseded_by = None
    match = _AGGREGATION_MARKER_RE.search(body or "")
    if match:
        attrs = match.group("attrs") or ""
        commit_match = re.search(r"(?:^|\s)commit=([0-9a-f]{40})(?:\s|$)", attrs, re.I)
        kind_match = re.search(r"(?:^|\s)block_kind=(content|process)(?:\s|$)", attrs, re.I)
        commit = commit_match.group(1).lower() if commit_match else None
        block_kind = kind_match.group(1).lower() if kind_match else None
    stale = _AGGREGATION_SUPERSEDED_RE.search(body or "")
    if stale:
        superseded_by = stale.group("sha").lower()
    return {
        "commit": commit,
        "block_kind": block_kind,
        "superseded_by": superseded_by,
    }


def compose_superseded_verdict(body: str, new_head_sha: str) -> str:
    """Visibly retire a stale verdict while preserving its original body."""
    sha = _normalise_full_sha(new_head_sha)
    if not sha or parse_aggregation_marker(body)["superseded_by"] or lens_authors.has_retired_verdict_marker(body):
        return body
    lens = lens_authors.verdict_marker(body)
    legacy_lens = re.search(r"(?m)^review:([a-z0-9_-]+)\s*$", body or "", re.I)
    lens_name = lens.lens if lens else (legacy_lens.group(1) if legacy_lens else "")
    marker = (
        f"<!-- review:{lens_name}-superseded by={sha} -->"
        if lens_name
        else f"<!-- vanellus-aggregation-superseded by={sha} -->"
    )
    return (
        f"> ⚠️ Superseded by commit `{sha[:7]}` — this verdict no longer reflects "
        "the current head. See the latest review below.\n"
        f"{marker}\n\n{body}"
    )


def _recognized_review_marker(body: str) -> tuple[str | None, str | None]:
    """Return (kind, commit) for an aggregation or lens verdict marker."""
    agg = parse_aggregation_marker(body)
    if _AGGREGATION_MARKER_RE.search(body or ""):
        return "aggregation", agg["commit"]
    lens = lens_authors.verdict_marker(body)
    if lens:
        return "lens", lens.head
    if re.search(r"(?m)^review:[a-z0-9_-]+\s*$", body or "", re.I):
        return "lens", None
    return None, None


def comment_verdict_matches_current_head(body: str | None, head_sha: str) -> bool:
    """True when an HTML head marker pins ``body`` to ``head_sha``.

    Merge-readiness / presence contract (PR #764): the non-superseded
    ``commit=<40-hex>`` marker is authoritative. A prose ``Reviewed commit:``
    line is ignored and cannot make a wrong-head, legacy, or superseded body
    count as current.
    """
    expected = _normalise_full_sha(head_sha)
    if not expected or not body:
        return False
    if parse_aggregation_marker(body)["superseded_by"] or lens_authors.has_retired_verdict_marker(body):
        return False
    kind, commit = _recognized_review_marker(body)
    return bool(kind and commit == expected)


def formal_review_matches_current_head(
    commit_id: str | None, head_sha: str
) -> bool:
    """True when GitHub's formal-review ``commit_id`` equals ``head_sha``.

    Formal reviews are pinned by ``commit_id``, not by any prose SHA in the
    review body. A matching ``Reviewed commit:`` line never overrides a
    mismatched or missing ``commit_id``.
    """
    expected = _normalise_full_sha(head_sha)
    return bool(expected) and _normalise_full_sha(commit_id or "") == expected

# Page cap for the comment scan (ateles#430). 50 pages = 5000 comments, far
# beyond any real PR; it exists so a pathological thread cannot spin the loop,
# and it logs when hit rather than truncating silently.
_MAX_COMMENT_PAGES = 50


def latest_aggregation_comment(
    comments: list[dict], head_sha: str = ""
) -> dict | None:
    """Return the NEWEST Vanellus aggregation comment, or None if there is none.

    ateles#430. GitHub's issue-comments endpoint SILENTLY IGNORES ``sort`` and
    ``direction`` — it always returns oldest-first. Two call sites here passed
    ``sort=created&direction=desc``, believed the response was newest-first, and
    ``return``ed on the first marker match. On any PR with more than one
    aggregation they therefore read the OLDEST verdict.

    On neotoma#2153 that republished a nine-day-old ``REQUEST_CHANGES`` over a
    current ``COMMENT / Blocking: 0``. The same bug in ``_pr_review_is_clear``
    is worse, because it gates merges and fails UNSAFE: an early ``APPROVE``
    superseded by a later ``REQUEST_CHANGES`` would read as clear and the PR
    would merge on a withdrawn approval.

    Selection uses the fetched list's creation order. Callers must page the
    full comment list before calling — with >100 comments the newest
    aggregation can sit on a later page.
    """
    expected = _normalise_full_sha(head_sha)
    candidates = []
    for comment in review_rounds.ordered_comments(comments):
        body = comment.get("body") or ""
        parsed = parse_aggregation_marker(body)
        if not _AGGREGATION_MARKER_RE.search(body) or parsed["superseded_by"]:
            continue
        # Once a current head is known, only the exact full-SHA marker stands.
        if expected and parsed["commit"] != expected:
            continue
        candidates.append(comment)
    if not candidates:
        return None
    return candidates[-1]


_WRAPPER_MARKER_RE = re.compile(
    r"^(?:<!--\s*review:[a-z0-9_-]+\s+commit=[0-9a-f]{7,40}\s*-->"
    r"|<!--\s*vanellus-aggregation(?:\s[^>]*)?-->"
    r"|review:[a-z0-9_-]+)$",
    re.IGNORECASE,
)


def posted_comment_own_verdict(body: str | None, *, lens_agent: str) -> str | None:
    """The fixed-position verdict of a POSTED swarm comment, or None.

    A posted comment can carry a wrapper `lens_own_verdict` alone refuses: a
    dispatcher fallback post (`compose_fallback_comment`,
    `compose_vanellus_fallback_comment`) prefixes a marker, for a lens a plain
    `review:<lens>` line, and its own attribution header to the agent's reply,
    which may itself begin with the same marker and header. So this peels the
    leading run of marker lines (lens, aggregation, or plain `review:<lens>`)
    and attribution headers naming *lens_agent*, keeps the LAST header of that
    run, and hands the rest to `lens_own_verdict` unchanged; every one of its
    rules (verdict line right after the header, one header emoji, no second
    verdict-like line) still applies to what follows. A wrapper line that is
    code-indented, ends in a non-newline break, or is a header naming another
    agent stops the peel, which then reads as not finished. A comment with no
    header at all (an aggregation posted from a provisioned account with the
    header omitted) also reads as None, deliberately: a false "not finished"
    re-runs a panel, the safe direction.
    """
    lines = _split_lines_keeping_breaks(body or "")
    count = len(lines)
    want = (lens_agent or "").strip().lower()
    i = 0
    last_header: int | None = None
    while i < count:
        raw, brk = lines[i]
        stripped = raw.strip()
        if not stripped:
            i += 1
            continue
        if brk and brk not in _PLAIN_LINE_BREAKS:
            break
        if not _starts_a_markdown_line(raw):
            break
        if _WRAPPER_MARKER_RE.match(stripped):
            i += 1
            continue
        header = _OWN_HEADER_RE.match(_normalize_for_blocking_scan(raw).strip())
        if header and header.group("name").strip().lower() == want:
            last_header = i
            i += 1
            continue
        break
    if last_header is None:
        return None
    rest = "".join(line + brk for line, brk in lines[last_header:])
    return lens_own_verdict(rest, lens_agent=lens_agent)


def panel_finished_at_head(
    comments: list[dict], head_sha: str, required_lenses: set[str] | frozenset[str]
) -> bool:
    """True when the review panel has already finished on exactly ``head_sha``.

    Finished means a non-superseded Vanellus aggregation pinned to the head
    whose verdict reads at the fixed position, or, for every lens in
    ``required_lenses``, a non-superseded ``review:<lens> commit=<head>``
    comment whose verdict reads at the fixed position. Both go through
    `posted_comment_own_verdict`, which is `lens_own_verdict` (the reader the
    panel-gated approval tool uses) after peeling the dispatcher's wrapper. A
    bold verdict token quoted anywhere else in the body does not count: an
    unanchored search let a marker followed by prose quoting `**APPROVE**`
    skip recovery (PR #1616 review).
    A marker alone is not a finished panel: a marker-only or malformed comment
    is exactly what a review that died mid-post leaves, and it must be
    recovered, not skipped. Any readable verdict is terminal, a blocking one
    included: a panel that finished with REQUEST_CHANGES is finished.
    ``comments`` must already be scoped to swarm identities
    (`_lens_scoped_comments`). An empty required set never counts as finished
    through the lens path: "no lens known to be required" is not "every
    required lens reported".
    """
    head = _normalise_full_sha(head_sha)
    if not head:
        return False
    # The NEWEST aggregation at the head decides: a newer marker-only one is a
    # later run that died, and an older verdict must not stand in for it.
    aggregation = latest_aggregation_comment(comments, head_sha=head)
    if aggregation is not None and posted_comment_own_verdict(
        aggregation.get("body") or "", lens_agent="vanellus"
    ):
        return True
    if not required_lenses:
        return False
    latest_by_lens: dict[str, dict] = {}
    for comment in review_rounds.ordered_comments(comments):
        body = comment.get("body") or ""
        match = lens_authors.verdict_marker(body)
        if not match or match.head != head or not comment_verdict_matches_current_head(body, head):
            continue
        latest_by_lens[match.lens] = comment
    reported = {
        lens for lens, comment in latest_by_lens.items()
        if (known := lens_by_name(lens)) is not None
        and posted_comment_own_verdict(comment.get("body") or "", lens_agent=known.agent) is not None
    }
    return {lens.lower() for lens in required_lenses} <= reported


def unseated_required_lenses(
    comments: list[dict], head_sha: str, required_lenses: set[str] | frozenset[str]
) -> list[str]:
    """Required lenses the panel on this PR never seated, sorted.

    A lens counts as seated when a swarm comment carries its `review:<lens>`
    head marker at ANY head (a lens carried from an earlier head was seated
    there), or when the newest aggregation at *head_sha* names it as not
    received (the missing-lens sweep re-runs that one). Anything else was left
    out of the panel altogether, which is what an Apis panel chosen without the
    repository's scope file did: the approval tool requires the lens and no
    verdict for it will ever arrive on its own. ``comments`` must already be
    scoped to swarm identities (`_lens_scoped_comments`).
    """
    seen = {
        match.lens
        for comment in comments
        for match in [lens_authors.verdict_marker(comment.get("body"))]
        if match
    }
    aggregation = latest_aggregation_comment(comments, head_sha=_normalise_full_sha(head_sha))
    if aggregation is not None:
        seen |= set(parse_not_received_lenses(aggregation.get("body") or ""))
    return sorted({lens.lower() for lens in required_lenses} - seen)


def vanellus_comment_missing(comment_bodies: list[str], head_sha: str = "") -> bool:
    """Return True when no Vanellus aggregation comment has landed on the PR.

    Detects the stable HTML marker ``_VANELLUS_COMMENT_MARKER`` that the
    dispatcher prefixes to every fallback comment it posts on Vanellus's
    behalf, and that the _vanellus_prompt instructs Vanellus to include when
    it posts its own comment directly.  A missing comment means neither
    Vanellus nor a prior fallback post succeeded."""
    comments = [
        {"body": body, "created_at": "", "id": i}
        for i, body in enumerate(comment_bodies)
    ]
    return latest_aggregation_comment(comments, head_sha=head_sha) is None



def reviewer_text_answer(repository: str, number: object) -> "_private_review.Answer":
    """The private-review answer for ``repository``#``number``; never raises.

    Every dispatcher write of captured or generated reviewer text asks this
    immediately before that write (`SwarmDispatcher._publish_reviewer_text`,
    and the formal review's payload builder), never reusing an earlier
    answer. Only PUBLIC allows reviewer text. PRIVATE, UNKNOWN, and an exception or a
    non-Answer from the lookup all withhold it: a PR flagged private-review gets
    its stub only from post_lens_verdict.py, which stores the full text first.
    """
    try:
        answer = _private_review.private_review_status(repository, number)
    except Exception as exc:  # noqa: BLE001 — an unreadable answer is UNKNOWN
        return _private_review.Answer(
            _private_review.UNKNOWN, f"flag lookup raised {type(exc).__name__}"
        )
    if not isinstance(answer, _private_review.Answer):
        return _private_review.Answer(_private_review.UNKNOWN, "flag lookup gave no answer")
    return answer


def neutral_review_body(verdict: str | None) -> str:
    """A formal-review body naming only the parsed verdict token: no reviewer
    text, no finding titles, no file paths."""
    token = verdict if verdict in ("approve", "request_changes", "comment", "blocked") else "unparseable"
    return (
        f"Aggregated swarm panel verdict: {token}. "
        f"{_private_review.PRIVATE_DETAILS_SENTENCE}"
    )

def compose_vanellus_fallback_comment(
    text: str, commit_sha: str = "", block_kind: str | None = None
) -> str:
    """Body for a dispatcher-posted Vanellus aggregation comment.

    Prefixed with the stable marker so future dedup checks can find it, and
    with the Vanellus attribution header so readers know which agent authored
    the verdict."""
    return (
        f"{compose_aggregation_marker(commit_sha, block_kind)}\n"
        f"{attribution_header('vanellus', 'PR steward')}\n\n"
        f"{text}\n\n"
        "_Posted by the Apis dispatcher on behalf of Vanellus — "
        "Vanellus could not post its aggregation comment directly._"
    )


# Signatures of a credential/auth failure in a spawned `claude --print` panelist
# (expired Anthropic OAuth session or missing/invalid ANTHROPIC_API_KEY). When a
# panelist hits this, its "verdict" is just the auth error — posting it as a
# review is misleading, and the real fix is operator re-auth. See
# detect_auth_failure + the credential-expiry resilience pattern.
_AUTH_FAILURE_SIGNATURES = (
    "401 invalid authentication credentials",
    "invalid authentication credentials",
    "could not resolve authentication",
    "oauth token has expired",
    "authentication_error",
    "please run /login",
    "invalid api key",
    "x-api-key header is required",
    # Billing exhaustion is an infra/credential-class failure too: the model
    # call cannot run, so its "verdict" is not a review. Reframe + page, don't
    # treat as a completed fix. (Seen live on a metered-API GHA reviewer.)
    "credit balance is too low",
)


# Signatures of a SESSION / USAGE-LIMIT failure — distinct from an auth failure.
# A 401 needs the operator to re-auth (page + wait for a human). A usage limit
# clears ON ITS OWN at a known reset time, so the right response is not "page and
# stop" but "wait for the reset, then resume the same work automatically". These
# are kept separate from _AUTH_FAILURE_SIGNATURES precisely because the
# remediation differs: re-auth vs. auto-resume. ("credit balance is too low"
# stays with auth — a metered-billing exhaustion needs an operator top-up, not a
# timed retry.)
_SESSION_LIMIT_SIGNATURES = (
    "hit your session limit",
    "you've hit your session limit",
    "session limit reached",
    "usage limit reached",
    "you've reached your usage limit",
    "rate limit",
    "resets at",
    "resets ",
)


def detect_session_limit(*texts: str) -> bool:
    """True when a panelist/aggregation failed on a self-clearing usage limit.

    Distinguished from :func:`detect_auth_failure` so the dispatcher can SCHEDULE
    A RESUME after the reset window rather than page-and-stop: a session/usage
    limit is transient and clears on its own, unlike an expired token."""
    blob = " ".join(t for t in texts if t).lower()
    # Require an explicit "limit" or "reset" cue, not just any of the softer
    # substrings, to avoid misfiring on prose that merely mentions "rate".
    if not any(sig in blob for sig in _SESSION_LIMIT_SIGNATURES):
        return False
    return "limit" in blob or "reset" in blob


def parse_limit_reset_delay(*texts: str, now: "datetime | None" = None) -> int:
    """Best-effort seconds until a usage limit resets, from the failure message.

    Parses shapes like "resets 7:30pm", "resets at 19:30", "resets 7pm
    (Europe/Madrid)". Returns a conservative default when no time is found, and
    always at least a small floor so a mis-parse can't busy-loop. The clock is
    injected for testability; timezone in the message is ignored.

    TZ ASSUMPTION (Loxia #264 review): `now` defaults to naive `datetime.now()`,
    so the "resume late, not early" guarantee holds only when the daemon's local
    clock is at or behind the reset time's zone. The Apis daemon runs
    `Europe/Madrid` (the plist sets TZ), which is the zone the Anthropic reset
    messages quote, so this holds in practice. Even if it did not, the
    still-limited re-defer path re-arms with a fresh reset, so an early resume
    self-corrects rather than failing."""
    import re

    default = int(os.environ.get("APIS_LIMIT_RESET_DEFAULT_SECONDS", str(3 * 3600)))
    floor = 300
    blob = " ".join(t for t in texts if t).lower()
    m = re.search(r"resets?(?:\s+at)?\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", blob)
    if not m:
        return default
    now = now or datetime.now()
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = m.group(3)
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return default
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    delay = int((target - now).total_seconds())
    # Pad past the reset boundary so we don't retry the instant it flips.
    return max(floor, delay + 120)


def detect_auth_failure(*texts: str) -> bool:
    """True when any text carries a Claude/Anthropic auth-failure signature.

    Checked against a panelist's stdout+stderr so the dispatcher can reframe an
    auth failure as an infra problem (and page the operator to re-auth) instead
    of posting the raw 401 as a review verdict."""
    blob = " ".join(t for t in texts if t).lower()
    return any(sig in blob for sig in _AUTH_FAILURE_SIGNATURES)


def review_detector_stderr(result: SkillResult, *, posted_verdict_this_run: bool) -> str:
    """The stderr the review-path limit and auth detectors may read.

    Empty for a successful run that posted its verdict for this head during
    this run (the review the detectors would protect already exists), and for
    a successful Codex run, whose stderr holds its prompt and session text
    rather than diagnostics. Every other run, including any failed run and a
    run whose provider is not named, is read as before.
    """
    if result.ok and posted_verdict_this_run:
        return ""
    if result.ok and (getattr(result, "provider", "") or "").strip().lower() == "codex":
        return ""
    return result.stderr


def _matched_streams(detector, stdout: str, stderr: str) -> str:
    """Name the streams *detector* matched ("stdout", "stderr"), never contents."""
    names = [name for name, text in (("stdout", stdout), ("stderr", stderr)) if detector(text)]
    return "+".join(names) or "combined"


# A lens or Vanellus refused at launch because its agent_definition or
# agent_policy could not be READ (Neotoma slow, unreachable or answering 5xx).
# The refusal itself is right — no agent runs without its policy — but the
# cause clears on its own, so the panel auto-resumes like a usage limit rather
# than stopping for operator attention. A policy that was read and refuses, or
# answered malformed, is not this class: it stays an execution failure.
NEOTOMA_TEMPORARILY_UNAVAILABLE = "Neotoma temporarily unavailable"
# The load-failure codes (`agent_loader.load_failure_code`) that mean "the read
# did not complete": a timeout, a connection error, a server 5xx.
_TRANSIENT_NEOTOMA_READ_CODES = frozenset({"timeout", "transport_error", "server_error"})
# The fixed refusal texts of `AgentPolicyUnavailable` and
# `AgentDefinitionUnavailable`; they carry only fixed stage/code tokens.
_POLICY_READ_FAILURE_RE = re.compile(
    r"agent_policy for .{1,80}? is unavailable \((?P<stage>[a-z_]+), (?P<code>[a-z_]+)\)"
)
_DEFINITION_READ_FAILURE_RE = re.compile(
    r"agent_definition for .{1,80}? is unavailable \((?P<code>[a-z_]+), \d+ attempt"
)


def neotoma_read_failure_is_transient(result: SkillResult) -> bool:
    """True when ``result`` is a launch refusal caused by an incomplete read.

    Only a dispatch refused for an unreadable agent_definition or agent_policy
    qualifies, and only for a timeout, transport error or server 5xx. Every
    other code (not_found, refused_status, bad_response, rejected, ...) is a
    real answer from Neotoma and stays fail-closed.
    """
    error = result.error or ""
    if not (
        getattr(result, "policy_unavailable", False)
        or getattr(result, "definition_unavailable", False)
        or error.startswith(("agent_policy unavailable", "agent_definition unavailable"))
    ):
        return False
    match = _POLICY_READ_FAILURE_RE.search(error) or _DEFINITION_READ_FAILURE_RE.search(error)
    return bool(match) and match.group("code") in _TRANSIENT_NEOTOMA_READ_CODES


FLY_ROLE_BLOCKED_FAILURE = "role blocked on Fly"


def _held_by_role_block(lenses: list[Lens]) -> dict[str, SkillResult]:
    """A not-run result for each of *lenses* whose agent is blocked on Fly."""
    held: dict[str, SkillResult] = {}
    for item in lenses:
        state = fly_pause.role_block_state(fly_pause.role_block_file(), item.agent)
        if state.paused:
            log.warning(f"[{DAEMON_NAME}] lens {item.lens} not run: {state.message()}")
            held[item.lens] = SkillResult(
                item.agent, False, None, "", "",
                error=f"fly runner refused: {state.summary()}",
                fly_nothing_launched=True, fly_paused=True, fly_role_blocked=True,
            )  # fmt: skip
    return held


def review_failure_class(result: SkillResult) -> str:
    """Return a public-safe reason for one incomplete review invocation."""
    if neotoma_read_failure_is_transient(result):
        return NEOTOMA_TEMPORARILY_UNAVAILABLE
    # The Fly role block: nothing ran, and it clears only when an operator
    # lifts it, so it is never a capacity wait that resumes by itself.
    if getattr(result, "fly_role_blocked", False):
        return FLY_ROLE_BLOCKED_FAILURE
    # Cloud-only mode: nothing ran, and it does not clear by itself.
    if getattr(result, "local_launch_refused", False):
        return cloud_only.FAILURE_CLASS
    if getattr(result, "cooled_until", "") or detect_session_limit(
        result.stdout, result.stderr, result.error
    ):
        return "usage limit"
    if "no subscription-backed harness provider" in (result.error or ""):
        return "provider exhaustion"
    # ateles#795 — checked BEFORE the auth-failure probe. Kept for any OTHER
    # caller of `gate_writeback_identity_error` (the amended ADR relaxed the
    # `skill_runner.run_skill` preflight refusal this class used to name, so
    # this branch is not reached from the panel launch path any more — see
    # `sign_off_failure_class` below for the write-time failure class that
    # replaces it).
    if NEOTOMA_IDENTITY_UNAVAILABLE in (result.error or ""):
        return "gate identity unavailable"
    # ateles#795, Falco's REQUEST_CHANGES on PR #1181: a gate-owning lens
    # routed to a provider that cannot deny a single MCP tool is refused at
    # launch (`skill_runner._run_skill_once`) rather than run unrestricted.
    # Checked before the generic auth-failure probe for the same reason as
    # the identity-unavailable branch above — this is a deliberate refusal,
    # not a credential problem, and must not be misreported as one.
    if GATE_OWNER_TOOL_DENY_UNAVAILABLE in (result.error or ""):
        return "gate-owner tool-deny unavailable on provider"
    if detect_auth_failure(result.stdout, result.stderr, result.error):
        return "credential failure"
    return "execution failure"


# Failure classes that clear without anyone acting: provider capacity returns,
# and a Neotoma read that timed out answers on a later attempt.
_CAPACITY_FAILURE_CLASSES = frozenset({"usage limit", "provider exhaustion"})
_SELF_CLEARING_FAILURE_CLASSES = _CAPACITY_FAILURE_CLASSES | {
    NEOTOMA_TEMPORARILY_UNAVAILABLE
}


# GitHub answered a PR read with a rate-limit 403/429 (one carrying
# `Retry-After`, or a body naming a secondary rate limit) and the short in-place
# retries below did not clear it. Self-clearing like a Neotoma read failure, so
# the panel is deferred with a resume marker instead of stopping for attention,
# bounded by the same consecutive-deferral limit (`_neotoma_retry_limit`).
GITHUB_TEMPORARILY_RATE_LIMITED = "GitHub temporarily rate limited"
# In-place retry bounds for a rate-limited PR read: how many reads in total,
# and the longest single wait, whatever `Retry-After` asks for.
_GITHUB_RATE_LIMIT_ATTEMPTS = 3
_GITHUB_RATE_LIMIT_MAX_WAIT_SECONDS = 120
# Resume delay for a panel deferred on a GitHub rate limit; the 600s deferred
# sweep picks it up.
_GITHUB_RATE_LIMIT_DEFER_SECONDS = 300
# The tests' seam for the in-place wait.
_rate_limit_sleep = asyncio.sleep


def github_rate_limit_wait(resp) -> int | None:
    """Seconds to wait when *resp* is a temporary GitHub rate-limit answer.

    A 403 or 429 counts as temporary only when it carries a `Retry-After`
    header or its body names a secondary rate limit; the wait is the header's
    value (60s when the body is the only sign), capped at
    `_GITHUB_RATE_LIMIT_MAX_WAIT_SECONDS`. None for every other response,
    including a plain 403, which stays a permanent failure.
    """
    if getattr(resp, "status_code", None) not in (403, 429):
        return None
    headers = getattr(resp, "headers", None) or {}
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is not None:
        try:
            wait = int(str(raw).strip())
        except ValueError:
            wait = 60
        return max(0, min(wait, _GITHUB_RATE_LIMIT_MAX_WAIT_SECONDS))
    try:
        body = (getattr(resp, "text", "") or "").lower()
    except Exception:  # noqa: BLE001 — an unreadable body is no signal
        body = ""
    if "secondary rate limit" in body:
        return 60
    return None


def _neotoma_retry_limit() -> int:
    """Consecutive Neotoma deferrals allowed at one head before an operator is asked.

    Unset means the default of 3. A malformed value fails closed to 0, so an
    unreadable safety limit allows no automatic retry and the panel stops for
    attention instead.
    """
    try:
        return max(0, int(os.environ.get("APIS_NEOTOMA_RETRY_LIMIT", "3")))
    except ValueError:
        log.warning(
            f"[{DAEMON_NAME}] APIS_NEOTOMA_RETRY_LIMIT is not an integer; "
            "allowing no automatic Neotoma retry"
        )
        return 0


# Ceiling for the Neotoma retry backoff below: however many consecutive
# deferrals one head has had, the next one is never scheduled further out.
_NEOTOMA_RETRY_MAX_DELAY_SECONDS = 3600


def _neotoma_retry_delay_seconds(attempt: int = 1) -> int:
    """How far out Neotoma deferral ``attempt`` (1-based) is scheduled.

    Backoff (failure_posture.md rule 5): the base delay doubles with each
    consecutive deferral recorded in the marker, capped at
    ``_NEOTOMA_RETRY_MAX_DELAY_SECONDS``. The 600s sweep picks it up.
    """
    try:
        base = max(60, int(os.environ.get("APIS_NEOTOMA_RETRY_DELAY_SECONDS", "120")))
    except ValueError:
        base = 120
    exponent = min(max(attempt, 1) - 1, 16)
    return min(base * (2 ** exponent), _NEOTOMA_RETRY_MAX_DELAY_SECONDS)


def incomplete_panel_reason(failures: list[str]) -> str:
    """The `_handle_panel_session_limit` reason for a panel's failed runs.

    Auto-resumes only when EVERY failure clears on its own; any other failure
    keeps the panel stopped for operator attention. A capacity failure wins over
    a Neotoma one: its reset time is the later of the two, so resuming sooner
    would only spend quota again and count against the Neotoma retry bound.
    """
    if not failures or not all(f in _SELF_CLEARING_FAILURE_CLASSES for f in failures):
        return "incomplete review panel"
    if any(f in _CAPACITY_FAILURE_CLASSES for f in failures):
        return "provider capacity exhausted"
    return NEOTOMA_TEMPORARILY_UNAVAILABLE


def sign_off_failure_class(error: str) -> str:
    """Return a public-safe reason for one failed `IssueGateStore.sign_off`.

    Mirrors `review_failure_class`'s shape: a short, stable token the
    dispatcher can surface on the PR/issue without leaking the underlying
    exception text, which can carry a signed-request body, an auth header, or
    a filesystem path (Buteo's review, ateles#795). `sign_off` itself already
    returns one of the ``gate_waive.SIGN_OFF_*`` class constants rather than a
    raw exception, so this is a thin, explicit map to the operator-facing
    vocabulary — kept separate from ``review_failure_class`` because a
    sign-off failure is a WRITE failure after a clean verdict, not a review
    that could not run.
    """
    from gate_waive import (
        SIGN_OFF_ATTRIBUTION_FAILED,
        SIGN_OFF_CLEARED_UNVERIFIED,
        SIGN_OFF_ENTITY_NOT_FOUND,
        SIGN_OFF_GATE_NOT_PENDING,
        SIGN_OFF_NO_HEAD,
        SIGN_OFF_NO_SIGNING_KEY,
        SIGN_OFF_SIGNING_FAILED,
        SIGN_OFF_UNREADABLE_STATE,
        SIGN_OFF_VERIFY_FAILED,
    )

    mapping = {
        SIGN_OFF_NO_SIGNING_KEY: "lens signing key unavailable",
        SIGN_OFF_SIGNING_FAILED: "signed write failed",
        SIGN_OFF_ENTITY_NOT_FOUND: "no issue entity",
        SIGN_OFF_NO_HEAD: "no reviewed head supplied",
        SIGN_OFF_VERIFY_FAILED: "sign-off did not read back",
        SIGN_OFF_GATE_NOT_PENDING: "gate not pending",
        SIGN_OFF_UNREADABLE_STATE: "gate state unreadable",
        SIGN_OFF_ATTRIBUTION_FAILED: "sign-off not attributed to the lens",
        SIGN_OFF_CLEARED_UNVERIFIED: "gate may read cleared without a verified sign-off",
    }
    return mapping.get(error, "sign-off failure")


# ── Design-token failure surface (ateles#795 Design/UX spec, PR #1181 Pavo review) ──
# The issue's Design/UX section names a stable "reason" TOKEN vocabulary
# (`gate_writeback_denied` / `gate_writeback_unconfirmed` / `gate_status_stale` /
# `gate_never_reviewed` / `gate_entity_missing`) and requires every failure
# surface to carry `reason` + `gate` + `attempted` + `observed` + `next_action`
# — never a bespoke prose-only failure message. `sign_off_failure_class` above
# is a DIFFERENT, more granular vocabulary (the `gate_waive.SIGN_OFF_*` classes
# `sign_off` itself returns); this maps that vocabulary onto the Design's
# reason tokens so `_surface_failed_sign_offs` can satisfy the spec's contract
# rather than inventing its own failure shape (Pavo's PM review, PR #1181:
# "denied/unconfirmed writeback surfaces ... with Design tokens ... — never
# indistinguishable from review never ran").
def sign_off_design_reason(error: str) -> str:
    """Map a `gate_waive.SIGN_OFF_*` class to the issue's Design reason token."""
    from gate_waive import (
        SIGN_OFF_ATTRIBUTION_FAILED,
        SIGN_OFF_CLEARED_UNVERIFIED,
        SIGN_OFF_ENTITY_NOT_FOUND,
        SIGN_OFF_GATE_NOT_PENDING,
        SIGN_OFF_NO_HEAD,
        SIGN_OFF_NO_SIGNING_KEY,
        SIGN_OFF_SIGNING_FAILED,
        SIGN_OFF_UNREADABLE_STATE,
        SIGN_OFF_VERIFY_FAILED,
    )

    mapping = {
        # No signing capability / the signed write itself failed: the write
        # never landed, which is the Design's "denied" shape.
        SIGN_OFF_NO_SIGNING_KEY: "gate_writeback_denied",
        SIGN_OFF_SIGNING_FAILED: "gate_writeback_denied",
        # A 2xx (or no exception) but the re-read didn't show the expected
        # value: the Design's "unconfirmed" shape (transport OK, state not
        # confirmed) — includes an undeclared/dropped-field write.
        SIGN_OFF_VERIFY_FAILED: "gate_writeback_unconfirmed",
        # The value landed but the observation behind it is not this lens's:
        # the same "unconfirmed" family, with its own next_action (wrong
        # signer or stale observation) via `_SIGN_OFF_NEXT_ACTION_BY_ERROR`.
        SIGN_OFF_ATTRIBUTION_FAILED: "gate_writeback_unconfirmed",
        # The stored gate_status/owner_history could not be parsed, so
        # nothing was written. Not a denial, since nothing was refused (ux
        # review, PR #1181, which named this token).
        SIGN_OFF_UNREADABLE_STATE: "gate_state_unreadable",
        # The one failure where the record reads CLEARED with no verified
        # sign-off behind it. It must never render as a pending gate.
        SIGN_OFF_CLEARED_UNVERIFIED: "gate_cleared_unverified",
        # No issue entity for (repo, issue): the Design's own named token.
        SIGN_OFF_ENTITY_NOT_FOUND: "gate_entity_missing",
        # Two failure modes this PR introduces that the issue's original
        # token set didn't anticipate (no per-gate head field existed when the
        # Design section was written). Neither is a review-never-ran or a
        # write-transport failure, so neither Design token fits; named
        # explicitly rather than forced into the nearest existing token.
        SIGN_OFF_NO_HEAD: "sign_off_no_head",
        SIGN_OFF_GATE_NOT_PENDING: "sign_off_gate_not_pending",
    }
    return mapping.get(error, "gate_writeback_denied")


# Design/UX section's own default `next_action` per reason token (issue #795,
# "Error / empty message contract" table) — copied verbatim where the token
# matches, extended for the two SIGN_OFF-only tokens above.
_SIGN_OFF_NEXT_ACTION: dict[str, str] = {
    "gate_writeback_denied": (
        "Retry Apis daemon sign_off / check the lens's AAuth key under "
        "ATELES_AAUTH_KEYS_DIR · escalate Anthus"
    ),
    "gate_writeback_unconfirmed": (
        "Confirm prod `issue` schema projects `gate_status` · re-read live · "
        "re-dispatch"
    ),
    "gate_entity_missing": "Materialize issue entity for (repo, issue) · re-dispatch",
    "sign_off_no_head": "Re-run the panel so a reviewed head is resolved · re-dispatch",
    "sign_off_gate_not_pending": (
        "Read the current gate_status value and reconcile manually — this "
        "lens's write does not apply over it"
    ),
    "gate_state_unreadable": (
        "The issue entity's stored gate_status or owner_history is corrupted "
        "(invalid JSON or the wrong type), so nothing was written · read the "
        "raw stored value, repair it with an operator correction that keeps "
        "every sibling gate's state · re-dispatch the lens panel"
    ),
    "gate_cleared_unverified": (
        "The gate reads cleared without a verified sign-off from this lens · "
        "this run holds it as NOT cleared; later runs re-check the gate's "
        "provenance and keep treating it as pending (and re-seat its owner) "
        "until an observation signed by the owning lens's own key is on "
        "record · to settle it sooner, correct this gate back to pending (or "
        "waive it deliberately) and re-dispatch the lens panel"
    ),
}

# Error-class-specific next_action, checked before the per-reason default. A
# Design reason token can cover more than one cause (`gate_writeback_unconfirmed`
# covers both "the value never read back" and "the value read back under the
# wrong signer"), and the operator needs the cause-specific remediation.
_SIGN_OFF_NEXT_ACTION_BY_ERROR: dict[str, str] = {
    SIGN_OFF_ATTRIBUTION_FAILED: (
        "Read the observation gate_status's provenance names: a wrong signer "
        "(a subject, key thumbprint, or attribution tier other than this "
        "lens's own key, e.g. the shared daemon bearer or a guest-tier write) "
        "or a stale observation (older than this sign-off) · check the lens "
        "subject is in the server's strict AAuth subject allowlist · "
        "re-dispatch the lens panel"
    ),
}


def sign_off_next_action(reason: str, error: str = "") -> str:
    """`next_action` for a Design reason token (issue #795 table).

    *error* (a `gate_waive.SIGN_OFF_*` class) selects a cause-specific
    remediation where one reason token covers several causes.
    """
    if error in _SIGN_OFF_NEXT_ACTION_BY_ERROR:
        return _SIGN_OFF_NEXT_ACTION_BY_ERROR[error]
    return _SIGN_OFF_NEXT_ACTION.get(
        reason, "Check the dispatcher log for the underlying error class · escalate Anthus"
    )


def describe_sign_off_success(ref: str, outcome: SignOffOutcome) -> str:
    """The log line for a sign_off that did not fail.

    Only a VERIFIED outcome credits the lens. A gate another authority already
    cleared (an operator waive, triage's `not_required`) returns `ok=True`
    with no lens write, and saying "signed off by <lens>, verified" about it
    would credit the lens with a clear it never made (Falco's second security
    run, non-blocking misattribution finding, PR #1181).
    """
    if outcome.verified:
        return (
            f"{ref}: gate {outcome.gate} signed off by {outcome.lens_agent} "
            f"(sub={outcome.lens_sub}), verified"
        )
    if outcome.error == SIGN_OFF_OTHER_AUTHORITY:
        return (
            f"{ref}: gate {outcome.gate} already reads "
            f"{outcome.observed_state!r}, set by another authority — no lens "
            f"write made, not a sign-off by {outcome.lens_agent}"
        )
    return (
        f"{ref}: gate {outcome.gate} sign_off returned without a verified "
        f"write ({outcome.error or 'no class'})"
    )


# The lens that owns each pre-implementation gate, derived from the panel
# registry rather than copied (CLAUDE.md: a copied set drifts). Used to
# re-prove a `signed_off` gate from provenance (`unverified_signed_off_gates`).
PRE_IMPL_GATE_OWNERS: dict[str, str] = {
    lens.gate: lens.agent for lens in LENSES if lens.gate in PRE_IMPL_GATES
}


def gate_owner_tool_deny(
    gate: str,
    live_gate_status: dict[str, str] | None,
    *,
    reported_pending: bool = False,
) -> bool:
    """Whether a lens run must be denied the Neotoma `correct` tool.

    True when the run's lens owns a pre-implementation gate the LIVE record
    shows is not cleared, or when the record could not be read
    (*live_gate_status* is None: no parent, a failed read, a missing entity, or
    an unreadable `gate_status`), which fails closed. *reported_pending*
    (Lanius's `GATE_PENDING:` line) can only widen the deny, never narrow it:
    Lanius's stdout was the sole input before, and it silently omitted the
    line on its documented fail-open-to-clear path (Falco's second security
    run, non-blocking finding, PR #1181). An absent gate reads as pending, the
    same default `_refresh_pending_gates` applies.
    """
    if reported_pending:
        return True
    gate = (gate or "").strip().lower()
    if gate not in PRE_IMPL_GATES:
        return False
    if live_gate_status is None:
        return True
    return (live_gate_status.get(gate) or "pending").strip().lower() not in CLEARED_GATE_STATES


def gate_awaits_sign_off(
    gate: str,
    live_gate_status: dict[str, str] | None,
    *,
    unproven: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Whether a seated lens's clean verdict should be signed for *gate*.

    Decided from the LIVE `gate_status` read, not from Lanius's report, for
    every gate a lens owns — `qa` and `legal` included, which Lanius never
    reports (#1181 known gap: with the lens's own `correct` denied, the
    dispatcher's signed write is their only path to clear). True when the
    record reads the gate `pending`, or when it reads `signed_off` but the
    re-proof could not tie that value to the owner (*unproven*), so the owner
    re-signs it. An ABSENT pre-impl gate reads as pending (the convention
    `gate_owner_tool_deny` applies); an absent `qa`/`legal` gate is not part of
    this issue's workflow and is not added. False with no gate, and when the
    record could not be read (*live_gate_status* is None): nothing is signed
    against an unknown record, the gate stays as it is, and the next round
    asks again.
    """
    gate = (gate or "").strip().lower()
    if not gate or live_gate_status is None:
        return False
    if gate in unproven:
        return True
    value = live_gate_status.get(gate)
    if value is None or not str(value).strip():
        return gate in PRE_IMPL_GATES
    return str(value).strip().lower() == "pending"


# ── Gate-owner launch-refusal surface (ateles#795, PR #1181 ux [BLOCKING]) ──
# `review_failure_class` already names two launch-time refusals with their own
# stable tokens ("gate identity unavailable" / "gate-owner tool-deny
# unavailable on provider"), but until this PR they reached the PR only
# through `_handle_panel_session_limit`'s generic "Review incomplete" prose,
# with no `next_action`. These map those two tokens onto the SAME Design
# `**BLOCKED**` shape `_surface_failed_sign_offs` already uses, rather than a
# third comment grammar. Kept separate from `_SIGN_OFF_NEXT_ACTION` above:
# these are LAUNCH refusals (the lens never ran) and the fix is provider/
# identity provisioning, not a retry of a write.
GATE_LAUNCH_REFUSAL_CLASSES = frozenset(
    {"gate identity unavailable", "gate-owner tool-deny unavailable on provider"}
)

# Whether the dispatcher retries this class on its own (auto_resume-style) or
# the PR stays blocked until an operator acts — the ux review's non-blocking
# finding: state this explicitly rather than leaving the reader to infer it.
_GATE_LAUNCH_REFUSAL_RETRY_STATUS: dict[str, str] = {
    "gate identity unavailable": (
        "The dispatcher does NOT retry this on its own — it stays blocked "
        "until an operator provisions the identity."
    ),
    "gate-owner tool-deny unavailable on provider": (
        "The dispatcher retries automatically: the next sweep re-attempts the "
        "panel, and this lens launches as soon as `claude` is an eligible "
        "provider again. No operator action is required unless `claude` "
        "stays ineligible."
    ),
}

_GATE_LAUNCH_REFUSAL_NEXT_ACTION: dict[str, str] = {
    "gate identity unavailable": (
        "Provision the lens's own Neotoma identity (the "
        "`<ROLE>_NEOTOMA_TOKEN` env var for this agent) and file the "
        "agent_grant carrying retrieve + correct on `issue` · escalate Anthus"
    ),
    "gate-owner tool-deny unavailable on provider": (
        "Ensure a `claude` binary is available and eligible to the dispatcher "
        "(not cooling down / not excluded) — the run will be retried "
        "automatically once `claude` is eligible again"
    ),
}


def gate_launch_refusal_next_action(reason: str) -> str:
    """Default `next_action` for a gate-owner launch-refusal class."""
    return _GATE_LAUNCH_REFUSAL_NEXT_ACTION.get(
        reason, "Check the dispatcher log for the underlying error class · escalate Anthus"
    )


def gate_launch_refusal_retry_status(reason: str) -> str:
    """Whether this launch-refusal class self-retries or stays blocked."""
    return _GATE_LAUNCH_REFUSAL_RETRY_STATUS.get(
        reason,
        "Retry behaviour for this class is not yet documented — treat it as "
        "blocked until an operator confirms otherwise.",
    )


def compose_auth_failure_comment(agent: str) -> str:
    """Body for the comment posted when a panel agent's Claude call fails auth.

    Reframes the 401 as an operational issue with a clear remediation, rather
    than a bare 'could not post' that reads like the agent's verdict."""
    return (
        f"{_VANELLUS_COMMENT_MARKER}\n"
        # Attribute to the dispatcher, not Vanellus: this is NOT a Vanellus
        # verdict, and its own body + footer say so. A vanellus/PR-steward header
        # on a "not a verdict" notice reads, at a skim, exactly like the verdict
        # it is disclaiming — the same "looked like a verdict" bug this PR's
        # deferral marker was written to avoid, at the header level (#264 ux).
        f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
        f"⚠️ **Panel review unavailable — agent credential failure.** The `{agent}` "
        "panel agent (spawned as `claude --print` by the Apis dispatcher) could "
        "not authenticate to the Anthropic API (401). This is an infrastructure "
        "issue, **not** a review verdict — the PR has not been assessed by the panel.\n\n"
        "**Fix (host-side):** set a long-lived `ANTHROPIC_API_KEY` in the Apis "
        "daemon environment (`com.ateles.apis` plist or `ateles-private/.env`) and "
        "reload, or re-authenticate the Claude CLI for the daemon user. Daemons "
        "should use an API key, not an interactive OAuth session that expires.\n\n"
        "_Posted by the Apis dispatcher; the operator has been paged to re-auth._"
    )


def _legacy_lens_prefix_present(body: str, lens: str) -> bool:
    """True when a body still uses the unstamped ``review:<lens>`` prefix line."""
    stripped = (body or "").lstrip()
    prefix = f"review:{lens}"
    if not stripped.startswith(prefix):
        return False
    rest = stripped[len(prefix) :]
    return (not rest) or rest[0] in "\r\n\t "


def lens_comment_satisfies_presence(
    body: str, lens: str, head_sha: str = ""
) -> bool:
    """True when ``body`` is a non-superseded comment for ``lens`` at ``head_sha``.

    Marker-first producer output (``<!-- review:<lens> commit=<sha> -->``) is the
    authoritative presence signal. Legacy unstamped ``review:<lens>`` prefixes
    still count only when no expected head is supplied — an unstamped line cannot
    prove the current head. Superseded and wrong-head stamps never suppress
    fallback.
    """
    text = body or ""
    lens_l = (lens or "").lower()
    if not lens_l:
        return False
    if lens_authors.has_retired_verdict_marker(text):
        return False
    expected = _normalise_full_sha(head_sha)
    match = lens_authors.verdict_marker(text)
    if match and match.lens == lens_l:
        return match.head == expected if expected else True
    if expected:
        return False
    return _legacy_lens_prefix_present(text, lens)


def security_named_in_review_text(text: str | None) -> bool:
    """True when a standing blocking review's text names the security lens.

    Deliberately coarse and fail-closed: a `review:security` marker or line, or
    the bare word "security" anywhere in the body. A formal aggregate review can
    carry a security blocker with no lens marker, and a miss here runs a
    security fix on the mid tier, while a false positive only runs a repair on
    `top`. (Security review of ateles#1358.)
    """
    return bool(re.search(r"\bsecurity\b", text or "", re.IGNORECASE))


def _finding_fingerprint(lens: str, finding) -> tuple[str, str, str]:
    return (
        lens.lower(),
        finding.category,
        " ".join(finding.summary.lower().split()),
    )


def _reviewed_head_blockers(
    comments: list[dict], exclude_head: str = ""
) -> tuple[list[str], dict[str, set[tuple[str, str, str]]]]:
    """Reviewed heads (in order of first lens comment) and each head's blockers.

    Lens comments carry `<!-- review:<lens> commit=<sha> -->` and keep their
    body when later superseded, so each head's blockers can be rebuilt from the
    thread. `exclude_head` drops the head being reviewed right now: a head is a
    REVIEWED round only once its review is done, and this dispatch is the
    review of that head, so lens comments already posted against it (an earlier
    attempt, another lens) are not an earlier round to compare with.
    """
    exclude = _normalise_full_sha(exclude_head)
    order: list[str] = []
    by_head: dict[str, set[tuple[str, str, str]]] = {}
    for comment in review_rounds.ordered_comments(comments):
        body = comment.get("body") or ""
        marker = lens_authors.verdict_marker(body)
        if not marker:
            continue
        sha = marker.head
        if exclude and sha == exclude:
            continue
        lens = marker.lens
        if sha not in by_head:
            order.append(sha)
            by_head[sha] = set()
        for finding in parse_findings(body, lens=lens):
            if finding.blocking:
                by_head[sha].add(_finding_fingerprint(lens, finding))
    return order, by_head


def last_reviewed_head(comments: list[dict], exclude_head: str = "") -> str:
    """The head SHA of the most recent completed review round, or "" when the
    thread holds none (a first round has nothing to have been reviewed yet)."""
    order, _ = _reviewed_head_blockers(comments, exclude_head)
    return order[-1] if order else ""


def _original_lens_body(body: str) -> str:
    """A lens comment as its lens wrote it. `compose_superseded_verdict` puts a
    note and a `review:<lens>-superseded` marker ahead of a retired verdict and
    keeps the rest verbatim; a fixed-position read needs the verbatim part."""
    marker = lens_authors.verdict_marker(body)
    return marker.body if marker else (body or "")


def lens_verdict_classification(body: str, *, lens_agent: str) -> tuple[str, bool]:
    """The counter's verdict kind and blocking state, also used by posters."""
    verdict = lens_own_verdict(body, lens_agent=lens_agent)
    cleared = sign_off_is_warranted(body, lens_agent=lens_agent)
    blocking = (not cleared and verdict != "comment") or bool(
        lens_explicit_objection(body, lens_agent=lens_agent)
    )
    if cleared:
        kind = "signed_off"
    elif verdict == "comment":
        kind = "comment"
    elif verdict is None:
        kind = "unreadable"
    else:
        kind = "blocked"
    return kind, blocking


def lens_records(comments: list[dict]) -> dict[str, list[review_carry.LensRecord]]:
    """Every lens verdict comment on the PR, per lens in comment order.

    Repeated lens/head pairs at different positions remain separate records;
    only the round counter groups contiguous records for one head.

    The one reader both the panel dispatch and the approval gate use to decide
    what an earlier head's sign-off is: `sign_off_is_warranted` for `cleared`
    (an explicit clear, nothing else) and `lens_own_verdict` for the token. A
    lens the registry does not know, or a comment whose head marker is not its
    actual first line (after the poster's explicit retirement banner), yields
    no record: there is nothing to carry from it.
    """
    out: dict[str, list[review_carry.LensRecord]] = {}
    for source_order, comment in enumerate(review_rounds.ordered_comments(comments)):
        raw = comment.get("body") or ""
        # A marker quoted in prose or indented as code is not a verdict.
        # The poster's explicit retirement banner is the only prefix admitted
        # for a historical verdict; its original marker still starts a line.
        marker = lens_authors.verdict_marker(raw)
        if not marker:
            continue
        body = marker.body
        lens = marker.lens
        known = lens_by_name(lens)
        if known is None:
            continue
        _, blocking = lens_verdict_classification(body, lens_agent=known.agent)
        out.setdefault(lens, []).append(
            review_carry.LensRecord(
                lens=lens,
                head=marker.head,
                cleared=sign_off_is_warranted(body, lens_agent=known.agent),
                verdict=lens_own_verdict(body, lens_agent=known.agent) or "",
                url=str(comment.get("html_url") or ""),
                created_at=str(comment.get("created_at") or ""),
                comment_id=comment.get("id"),
                source_order=source_order,
                blocking=blocking,
            )
        )
    return out


def has_new_blocking_finding(comments: list[dict], current_head: str = "") -> bool:
    """Whether the latest reviewed round raised a blocking finding no earlier
    round did (ruling `small_rereview_rounds_run_mid`).

    That needs at least two reviewed heads, so the first re-round can never be
    "new": its only earlier round is the one whose findings it is verifying.
    `current_head` is the head being reviewed now and is not itself a reviewed
    round (see `_reviewed_head_blockers`). Heads are ordered by first
    appearance. A reworded finding reads as new, which fails toward `top`.
    """
    order, by_head = _reviewed_head_blockers(comments, current_head)
    if len(order) < 2:
        return False
    earlier: set[tuple[str, str, str]] = set()
    for sha in order[:-1]:
        earlier |= by_head[sha]
    return bool(by_head[order[-1]] - earlier)


def lenses_missing_comments(
    comment_bodies: list[str],
    lenses: list[str],
    head_sha: str = "",
) -> list[str]:
    """Lenses whose current-head review comment never landed on the PR.

    Headless panelists post their own comment when they can; this identifies
    the ones that could not so the dispatcher can post the captured review
    itself (PR-87 self-dogfood finding: 3 of 4 panel reviews existed only on
    stdout). Presence uses the shared lens marker parser — the same contract
    ``_panelist_prompt`` / ``compose_fallback_comment`` produce — with
    current-head matching and supersession exclusion.
    """
    posted = {
        lens
        for lens in lenses
        for body in comment_bodies
        if lens_comment_satisfies_presence(body, lens, head_sha=head_sha)
    }
    return [lens for lens in lenses if lens not in posted]


def _token_for_repo(repo: str) -> str:
    """Return the GitHub token appropriate for the given repo slug.

    Per-repo identity (#95): comments and API calls on markmhendrickson/neotoma
    should use NEOTOMA_AGENT_PAT so they appear under the neotoma-agent machine
    account rather than the ateles-agent identity.  All other repos use
    ATELES_AGENT_PAT.  Both fall back to GITHUB_TOKEN when the per-repo PAT is
    unset, so nothing breaks if only the shared token is configured.

    This is the PAT fallback, not the dispatcher's first choice: for the
    dispatcher's own repo-scoped writes the swarm GitHub App installation token
    precedes it wherever the App is installed (`_resolve_github_write_token`,
    ateles#1381), so those writes — `*/neotoma` included — appear as the App
    bot, not as the per-repo agent account. The per-repo identity above applies
    only where the App is unconfigured, not installed, or a mint failed.
    """
    if repo.endswith("/neotoma"):
        return (
            os.environ.get("NEOTOMA_AGENT_PAT", "")
            or os.environ.get("GITHUB_TOKEN", "")
        )
    return (
        os.environ.get("ATELES_AGENT_PAT", "")
        or os.environ.get("GITHUB_TOKEN", "")
    )


# The swarm GitHub App's env prefix (ateles-agents). Named "reviewer" for
# history: it was introduced for binding reviews and now also mints the
# installation tokens that replace the agent PATs.
_REVIEWER_APP_ENV_PREFIX = _github_app_token.DEFAULT_APP_ENV_PREFIX


def _reviewer_app_private_key_pem() -> str:
    """Return the reviewer App's private key PEM, inline or from a file.

    A GitHub App key is a multi-line PEM, which is awkward to carry in a
    dotenv value — so an operator naturally stores the file and points at it.
    Reading only the inline variable made that configuration indistinguishable
    from no configuration at all: `_binding_review_credential_mode()` returned
    `unset`, every binding review was skipped as a forbidden shared-token
    fallback, and merge readiness was held closed across the whole repository
    (15 PRs over 22 hours) with the key sitting readable on disk. The inline
    variable still wins when both are set, so existing deployments are
    unaffected.
    """
    # Single source: lib/github_app_token.py loads every App key (inline wins,
    # `~` expanded, unreadable path logged at ERROR and answered "").
    return _github_app_token.app_private_key_pem(
        _REVIEWER_APP_ENV_PREFIX, logger=log, log_prefix=f"[{DAEMON_NAME}] "
    )


def _binding_review_credential_mode() -> str:
    """Return ``app``, ``pat``, or ``unset`` for binding review POST credentials."""
    app_id = (os.environ.get("ATELES_REVIEWER_APP_ID") or "").strip()
    if app_id and _reviewer_app_private_key_pem():
        return "app"
    if (os.environ.get("VANELLUS_AGENT_PAT") or "").strip():
        return "pat"
    return "unset"


_REVIEWER_APP_INSTALLATION_TOKEN_CACHE: tuple[str, datetime] | None = None


def _clear_reviewer_app_installation_token_cache() -> None:
    global _REVIEWER_APP_INSTALLATION_TOKEN_CACHE
    _REVIEWER_APP_INSTALLATION_TOKEN_CACHE = None


# ── dispatcher REST writes as the App installation (ateles#1381) ─────────────
#
# The dispatcher's own GitHub REST calls (in-flight markers, spec mirror, comment
# supersession, review dismissal, ...) used to authenticate with the
# `ATELES_AGENT_PAT` fine-grained PAT. A fine-grained PAT cannot write to a
# repository another user owns, so every one of those writes answered 403
# "Resource not accessible by personal access token". The swarm GitHub App is
# installed on the repository with issues / pull_requests / contents write, so
# the dispatcher now authenticates as the App installation and falls back to
# the PAT only when the App is unconfigured or a token cannot be minted.
#
# `lib.github_app_token` already caches one token per installation for about an
# hour and re-mints it ten minutes before expiry, but a mint is synchronous
# urllib. `_github_headers` is a plain method called from dozens of async
# paths, so it only ever READS this module's copy of the token (never touches
# the network from the event loop). The copy is filled off-loop, by
# `asyncio.to_thread`, from three places: an explicit `await
# _ensure_app_write_token(repo)` at the write paths that matter most, the
# background refresh `_github_headers` schedules when a token is missing or
# close to expiry, and the dispatcher's keep-warm loop. Code with no running
# event loop (a script, a plain test) mints inline: there is nothing to block.

# repo (lower-cased) -> (token, expires_at). Process-local, never written out.
_APP_WRITE_TOKENS: dict[str, tuple[str, datetime]] = {}
# repo -> do not retry the mint before this instant (a failed mint is retried
# soon, but not on every request).
_APP_WRITE_MINT_RETRY_AT: dict[str, datetime] = {}
_APP_WRITE_MINT_RETRY_AFTER = timedelta(seconds=60)
# Stop using a token this long before GitHub expires it. A refresh starts once
# the token has this long left, which is the library's own re-mint margin
# (`github_app_token.REFRESH_MARGIN`), so the refresh really gets a new token.
_APP_WRITE_TOKEN_SKEW = timedelta(minutes=2)
_APP_WRITE_TOKEN_REFRESH_AHEAD = timedelta(minutes=10)
_APP_WRITE_BACKGROUND_TASKS: set = set()
_APP_WRITE_REFRESHING: set[str] = set()
_APP_WRITE_FALLBACK_WARNED: dict[str, datetime] = {}
_APP_WRITE_FALLBACK_WARN_EVERY = timedelta(minutes=10)


def _clear_app_write_token_cache() -> None:
    """Drop every cached dispatcher App token and retry gate (tests)."""
    _APP_WRITE_TOKENS.clear()
    _APP_WRITE_MINT_RETRY_AT.clear()
    _APP_WRITE_FALLBACK_WARNED.clear()
    _APP_WRITE_REFRESHING.clear()


def _app_write_configured() -> bool:
    return _github_app_token.app_configured(_REVIEWER_APP_ENV_PREFIX)


def _app_write_token_cached(repo: str) -> tuple[str, datetime] | None:
    """The usable cached App token for *repo*, with its expiry; never networks."""
    entry = _APP_WRITE_TOKENS.get(repo.lower())
    if entry is None:
        return None
    if datetime.now(timezone.utc) >= entry[1] - _APP_WRITE_TOKEN_SKEW:
        return None
    return entry


def _warn_app_write_fallback(
    repo: str, reason: str, *, level: int = logging.WARNING, throttle_key: str = ""
) -> None:
    """Log (throttled per repo and key) that GitHub calls are using the PAT.

    A transient condition (a background mint just started) passes its own
    *throttle_key* and a lower *level*, so it can never occupy the repo's
    WARNING slot and hide a real mint failure for the throttle window.
    """
    now = datetime.now(timezone.utc)
    key = f"{repo.lower()}|{throttle_key}" if throttle_key else repo.lower()
    last = _APP_WRITE_FALLBACK_WARNED.get(key)
    if last is not None and now - last < _APP_WRITE_FALLBACK_WARN_EVERY:
        return
    _APP_WRITE_FALLBACK_WARNED[key] = now
    log.log(
        level,
        f"[{DAEMON_NAME}] {repo}: falling back to the agent PAT for GitHub "
        f"REST calls — {reason}. A fine-grained PAT cannot write to a "
        "repository another account owns, so writes may answer 403 "
        "(ateles#1381)."
    )


# `owner/name` exactly: the slug is placed in a URL path that is authenticated
# with the App's JWT, so nothing outside GitHub's own slug alphabet may reach it.
# Equivalent to `^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$` (without the trailing-newline
# quirk of `$`), written as a character-set check rather than a regex so the
# repository's regex-complexity sweep has nothing to flag.
_REPO_SLUG_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
)


def _is_repo_slug(repo: object) -> bool:
    """True only for a well-formed ``owner/name`` slug (no traversal segments)."""
    if not isinstance(repo, str):
        return False
    parts = repo.split("/")
    return len(parts) == 2 and all(
        part not in {"", ".", ".."} and all(ch in _REPO_SLUG_CHARS for ch in part)
        for part in parts
    )


def _drop_app_write_token(repo: str, stale_token: str) -> bool:
    """Forget *stale_token* for *repo* after GitHub answered it 401.

    Drops this module's copy only when it still IS the stale token (a concurrent
    refresh may already have replaced it), the mint library's copy of the same
    token (otherwise the next mint would hand the revoked token straight back),
    and the retry gate (a fresh mint must be allowed now). True when this
    module's copy was dropped.
    """
    if not stale_token:
        return False
    key = repo.lower()
    dropped = False
    entry = _APP_WRITE_TOKENS.get(key)
    if entry is not None and entry[0] == stale_token:
        del _APP_WRITE_TOKENS[key]
        dropped = True
    _github_app_token.forget_token(stale_token)
    _APP_WRITE_MINT_RETRY_AT.pop(key, None)
    return dropped


def _mint_app_write_token_blocking(repo: str) -> str | None:
    """Mint (or take the library's cached) installation token for *repo*.

    Synchronous and may use the network: call from a thread or with no event
    loop running. Returns None, and logs a WARNING naming the PAT fallback,
    when GitHub refuses; the message never carries a token. A *repo* that is
    not a well-formed ``owner/name`` slug is refused before any request is made
    (repository-scope hardening for the App write path): the caller falls back
    to the PAT exactly as for any other mint failure.
    """
    if not _app_write_configured():
        return None
    if not _is_repo_slug(repo):
        # A fixed label, never the value: it is attacker-shaped input, and it
        # would also key the throttle map with unbounded distinct strings.
        _warn_app_write_fallback(
            "<malformed repository>",
            "the repository is not a well-formed owner/name slug, so no App "
            "installation token was requested for it",
        )
        return None
    now = datetime.now(timezone.utc)
    retry_at = _APP_WRITE_MINT_RETRY_AT.get(repo.lower())
    if retry_at is not None and now < retry_at:
        return None
    try:
        info = _github_app_token.installation_token_info(
            repo, prefix=_REVIEWER_APP_ENV_PREFIX
        )
    except Exception as exc:  # noqa: BLE001 — any mint failure falls back to the PAT
        _APP_WRITE_MINT_RETRY_AT[repo.lower()] = now + _APP_WRITE_MINT_RETRY_AFTER
        _warn_app_write_fallback(
            repo, f"minting the GitHub App installation token failed ({exc})"
        )
        return None
    _APP_WRITE_TOKENS[repo.lower()] = (info.token, info.expires_at)
    _APP_WRITE_MINT_RETRY_AT.pop(repo.lower(), None)
    return info.token


async def _ensure_app_write_token(repo: str) -> str | None:
    """The App installation token for *repo*, minted off the event loop if needed.

    None means "use the PAT": the App is unconfigured or the mint failed (the
    failure is already logged). After this returns a token, the synchronous
    `SwarmDispatcher._github_headers(repo)` serves it from the cache.
    """
    if not repo or not _app_write_configured():
        return None
    if not _is_repo_slug(repo):
        _mint_app_write_token_blocking(repo)  # refuses, and logs why (throttled)
        return None
    cached = _app_write_token_cached(repo)
    if cached is not None and (
        cached[1] - datetime.now(timezone.utc) > _APP_WRITE_TOKEN_REFRESH_AHEAD
    ):
        return cached[0]
    token = await asyncio.to_thread(_mint_app_write_token_blocking, repo)
    if token is None and cached is not None:
        return cached[0]  # the old token still has time; keep using it
    return token


def _schedule_app_write_token_refresh(repo: str) -> None:
    """Fire-and-forget `_ensure_app_write_token` from sync code on a running loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    key = repo.lower()
    if key in _APP_WRITE_REFRESHING:
        return

    async def _refresh() -> None:
        try:
            await _ensure_app_write_token(repo)
        finally:
            _APP_WRITE_REFRESHING.discard(key)

    _APP_WRITE_REFRESHING.add(key)
    task = loop.create_task(_refresh())
    _APP_WRITE_BACKGROUND_TASKS.add(task)
    task.add_done_callback(_APP_WRITE_BACKGROUND_TASKS.discard)


def _app_write_token_for_sync(repo: str) -> str | None:
    """The App token for a SYNC caller, or None to fall back to the PAT.

    Never blocks a running event loop: with one running it serves the cache and
    schedules a background (re)mint. With no loop running it mints inline.
    """
    if not repo or not _app_write_configured():
        return None
    if not _is_repo_slug(repo):
        _mint_app_write_token_blocking(repo)  # refuses, and logs why (throttled)
        return None
    cached = _app_write_token_cached(repo)
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        if cached is not None:
            return cached[0]
        return _mint_app_write_token_blocking(repo)
    if cached is None:
        retry_at = _APP_WRITE_MINT_RETRY_AT.get(repo.lower())
        if retry_at is None or datetime.now(timezone.utc) >= retry_at:
            _schedule_app_write_token_refresh(repo)
            _warn_app_write_fallback(
                repo,
                "the App installation token is not minted yet "
                "(a background mint was started)",
                level=logging.INFO,
                throttle_key="pending-mint",
            )
        return None
    if cached[1] - datetime.now(timezone.utc) <= _APP_WRITE_TOKEN_REFRESH_AHEAD:
        _schedule_app_write_token_refresh(repo)
    return cached[0]


def _log_github_403_body(resp, what: str) -> None:
    """Log GitHub's explanation (first 300 chars of the body) on a 403.

    A bare ``403 Forbidden`` hides whether the credential lacks scope, the App
    lacks a permission, or a rate limit applies. The body is GitHub's JSON
    message and carries no credential.
    """
    if getattr(resp, "status_code", None) != 403:
        return
    try:
        body = (resp.text or "")[:300]
    except Exception:  # noqa: BLE001
        body = "<unreadable>"
    log.warning(f"[{DAEMON_NAME}] {what} answered 403: {body}")


def _resolve_github_write_token(repo: str, app_token: str | None) -> str:
    """THE credential a repo-scoped dispatcher write carries: the App
    installation token when there is one, else the per-repo agent PAT
    (`_token_for_repo`), else "". The one function both `_github_headers` (what
    is sent) and the write guards (whether to send at all) go through, so a
    guard can never pass for a credential the headers then drop and send the
    request bare. The instance-level `config.github_token` is not part of it:
    `_github_headers` has never sent it for a repo-scoped call.
    """
    return app_token or _token_for_repo(repo) or ""


def _app_bot_login_blocking() -> str:
    """The login the App's installation token acts as (``<slug>[bot]``), casefolded."""
    return _github_app_token.bot_login(_REVIEWER_APP_ENV_PREFIX).casefold()


def _mint_reviewer_app_jwt() -> str:
    return _github_app_token.mint_app_jwt(_REVIEWER_APP_ENV_PREFIX)


async def _mint_reviewer_app_installation_token(
    repository: str,
    client: httpx.AsyncClient,
) -> str | None:
    """Mint a short-lived installation token for the reviewer GitHub App."""
    global _REVIEWER_APP_INSTALLATION_TOKEN_CACHE
    if _REVIEWER_APP_INSTALLATION_TOKEN_CACHE is not None:
        token, expires_at = _REVIEWER_APP_INSTALLATION_TOKEN_CACHE
        if datetime.now(timezone.utc) < expires_at - timedelta(minutes=1):
            return token
        _REVIEWER_APP_INSTALLATION_TOKEN_CACHE = None

    try:
        app_jwt = _mint_reviewer_app_jwt()
    except Exception:
        return None
    jwt_headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {app_jwt}",
    }
    installation_id = (
        os.environ.get("ATELES_REVIEWER_APP_INSTALLATION_ID") or ""
    ).strip()
    if not installation_id:
        inst_resp = await client.get(
            f"https://api.github.com/repos/{repository}/installation",
            headers=jwt_headers,
        )
        if inst_resp.status_code >= 400:
            return None
        installation_id = str((inst_resp.json() or {}).get("id") or "")
    if not installation_id:
        return None
    tok_resp = await client.post(
        f"https://api.github.com/app/installations/{installation_id}/access_tokens",
        headers=jwt_headers,
    )
    if tok_resp.status_code >= 400:
        return None
    payload = tok_resp.json() or {}
    token = str(payload.get("token") or "")
    expires_raw = str(payload.get("expires_at") or "")
    if not token or not expires_raw:
        return None
    expires_at = datetime.fromisoformat(expires_raw.replace("Z", "+00:00"))
    _REVIEWER_APP_INSTALLATION_TOKEN_CACHE = (token, expires_at)
    return token


@dataclass(frozen=True)
class ReviewBindingReceipt:
    """Read-back proof that a binding GitHub review landed as intended."""

    review_id: str
    reviewer_login: str
    commit_id: str
    state: str
    principal: str = ""

    def proves_approval(self, *, head_sha: str, pr_author: str = "") -> bool:
        if not _normalise_github_review_id(self.review_id):
            return False
        if not self.reviewer_login:
            return False
        if self.commit_id != _normalise_full_sha(head_sha):
            return False
        if self.state != "APPROVED":
            return False
        if pr_author and self.reviewer_login.casefold() == pr_author.casefold():
            return False
        return True


@dataclass
class _CIHeadClaim:
    """One in-process delayed-CI leader and the outcome its waiters need."""

    completed: asyncio.Event
    conclusion: str
    delivery_id: str
    handled: bool = False


@dataclass
class _PanelCIHold:
    """A PR head the review panel is being held back from until its checks are green.

    Kept in memory only, keyed by (repository, PR number). It exists so the
    check-completion event that makes the head green can re-dispatch the panel
    it held; the periodic sweeps re-drive a PR with no review by themselves, so
    a hold lost to a restart is recovered on the next poll, never lost for good.
    """

    head: str
    reason: str


@dataclass
class DispatchConfig:
    neotoma_base_url: str = os.environ.get(
        "NEOTOMA_BASE_URL", "https://neotoma.markmhendrickson.com"
    )
    neotoma_token: str = os.environ.get("NEOTOMA_BEARER_TOKEN", "")
    github_token: str = os.environ.get("GITHUB_TOKEN", "") or os.environ.get(
        "ATELES_AGENT_PAT", ""
    )
    panel_max: int = int(os.environ.get("APIS_PANEL_MAX", "6"))
    auto_merge: bool = os.environ.get("APIS_AUTONOMY_AUTO_MERGE", "0") == "1"
    dry_run: bool = os.environ.get("APIS_DRY_RUN", "0") == "1"
    # Auto-build handoff (rollout safety): when ON, a fully-assembled spec whose
    # gates are green chains into an implementation PR (Cicada build) so the PR
    # gate pipeline takes over.  Default OFF/unset = spec-only, notify-and-wait
    # for the operator's `build` approval.  Never auto-MERGES — that boundary
    # stays operator-gated via APIS_AUTONOMY_AUTO_MERGE regardless.
    auto_build: bool = os.environ.get("ATELES_SWARM_AUTO_BUILD", "0") == "1"
    # Operator-approval-triggers-merge (approval loop). When ON, an explicit
    # operator approval — via the /approve issue comment, a GitHub PR review
    # "approved" event, or an email reply carrying APPROVE + the correlation
    # token — performs the actual `gh pr merge --squash`. Default OFF preserves
    # the conservative Phase-H1 behaviour (resolve the checkpoint, operator
    # merges by hand). This is DISTINCT from APIS_AUTONOMY_AUTO_MERGE: that flag
    # merges WITHOUT the operator once the panel is green; this flag merges ONLY
    # on an explicit operator approval. The merge boundary still requires a human
    # act — this just lets that act be the merge itself instead of a second click.
    approval_triggers_merge: bool = (
        os.environ.get("APIS_APPROVAL_TRIGGERS_MERGE", "0") == "1"
    )
    # Merge method used when approval_triggers_merge fires. Squash is the repo
    # default for swarm build PRs (one clean commit per issue).
    approval_merge_method: str = os.environ.get(
        "APIS_APPROVAL_MERGE_METHOD", "squash"
    ).strip().lower()
    # Concurrency cap for the ordered issue spec pipeline: a burst of many
    # issue.opened events must not stampede the daemon (each pipeline spawns a
    # chain of `claude --print` children).  Capped at 3 concurrent pipelines.
    max_concurrent_issue_pipelines: int = int(
        os.environ.get("APIS_MAX_CONCURRENT_ISSUE_PIPELINES", "3")
    )
    # Max automatic review→fix→re-review rounds before escalating to the operator.
    # Each round: lens agents propose fixes for their blocking findings, Cicada
    # implements + pushes, the push (synchronize) re-runs the panel. Bounds the
    # Cicada↔panel loop so a finding the swarm can't resolve doesn't spin forever.
    max_fix_rounds: int = int(os.environ.get("APIS_MAX_FIX_ROUNDS", "2"))
    # Auto re-review on push (ateles#230). When a PR's parent issue still has an
    # open pre-impl gate, Lanius returns `blocked` and `_handle_pr` skips the
    # panel — correct on the FIRST look (nothing has been reviewed yet), but on a
    # re-push it means an author can push exactly the fix a lens asked for and
    # nothing re-evaluates it: the PR waits for a human to manually re-invoke the
    # reviewer (`/swarm-run`). When ON, a `synchronize` push to a gate-blocked PR
    # re-invokes the lens agents that own the open gates against the new head, so
    # they re-affirm the block, raise a new finding, or sign off on their own.
    #
    # This does NOT weaken the self-certification boundary: the gate still flips
    # only on a LENS agent's own verdict — a push never clears a gate, and the
    # dispatcher never infers sign-off from the fact that code changed. Merge
    # stays behind APIS_AUTONOMY_AUTO_MERGE regardless. Default OFF preserves
    # today's notify-and-wait exactly.
    auto_rereview_on_push: bool = (
        os.environ.get("ATELES_SWARM_AUTO_REREVIEW", "0") == "1"
    )
    # Narrow re-review rounds (operator ruling `rereview_only_blockers_and_
    # touched_areas`, 2026-09-29): after a fix, re-run only the lenses that
    # blocked plus any lens whose area the fix touched; the rest carry forward
    # (`review_carry`). Fail-closed inside: an unmapped file, an unreadable
    # delta or a blocked lens re-runs. Default ON; `ATELES_SWARM_NARROW_REREVIEW=0`
    # restores the full panel every round.
    narrow_rereview: bool = (
        os.environ.get("ATELES_SWARM_NARROW_REREVIEW", "1") != "0"
    )
    # pm, qa and ux review in one mid-tier pass (ruling `combined_pm_qa_ux_pass`),
    # each still posting its own verdict comment. `=0` runs them one by one.
    combined_review_pass: bool = (
        os.environ.get("ATELES_SWARM_COMBINED_REVIEW_PASS", "1") != "0"
    )
    # Repos the startup resume sweep scans for issue pipelines left in flight by
    # a daemon restart. The daemon is otherwise webhook-driven and keeps no repo
    # list, so this is explicit. Comma-separated; empty disables the sweep.
    resume_repositories: tuple[str, ...] = tuple(
        r.strip()
        for r in os.environ.get(
            "APIS_RESUME_REPOSITORIES",
            f"{_OPERATOR_LOGIN}/ateles,{_OPERATOR_LOGIN}/neotoma",
        ).split(",")
        if r.strip()
    )
    # Label gate (bootstrap mode / canary lane, agent_policy ent_d0f1a840e549b3b299f62397).
    # UNSET (empty string, the default) means TODAY'S BEHAVIOUR EXACTLY: every
    # opened issue and every opened/reopened/synchronized/labeled PR enters the
    # automatic pipelines below, same as before this flag existed.
    #
    # SET (e.g. "swarm-canary"): the automatic issue pipeline
    # (_handle_issue_opened) and the automatic PR review panel (_handle_pr) run
    # ONLY for an issue or PR carrying this label. For a PR, the label may be on
    # the PR itself OR on its linked parent issue (`Closes #N` / `Part of #N` /
    # etc. — the same resolution _parent_issue_number already uses for gate
    # inheritance): a PR opened against an issue that carries the canary label
    # is canary work even before anyone remembers to label the PR too. Everything
    # that does NOT carry the label is skipped with one INFO log line naming the
    # skip reason, and posts no GitHub comments or reviews at all.
    #
    # The gate binds EVERY automatic entry into software work on an issue or PR
    # (ateles#1269 round 3 — Falco/Pavo found the sweeps bypassing it). Each
    # site below calls `_label_gate_allows(trigger, source=...)` before it
    # dispatches, and `test_label_gate_binds_every_automatic_entry` fails if a
    # new direct caller of `_handle_issue_opened` / `_handle_pr` appears
    # without being classified:
    #   - handle_trigger: issue_opened and PR (opened/reopened/synchronize/
    #     labeled) webhook deliveries;
    #   - resume_interrupted_pipelines (boot) -> _handle_issue_opened;
    #   - resume_labelled_panels (boot) -> _handle_pr;
    #   - resume_deferred_reviews, resume_stalled_reviews (600s sweep loop)
    #     -> _handle_pr;
    #   - resume_missing_lens_reviews (600s loop) -> one lens re-dispatch;
    #   - resume_unactioned_revisions (600s loop) -> Cicada revision;
    #   - _handle_ci_status_for_current_head: the CI-red route to Cicada and
    #     the CI-green auto-merge re-panel via _handle_pr.
    # It does not touch:
    #   - operator overrides (/swarm-run, /confirm-gates-clear) — routed via
    #     _handle_issue_comment, which calls _handle_issue_opened/_handle_pr
    #     DIRECTLY with no gate check, deliberately;
    #   - the approval loop (pr_review, email_approve), auto-release
    #     (push_main, release_approve, and the release-branch CI retry), the
    #     operator-gated merge-readiness signal on CI green, and the
    #     closed-issue-marker housekeeping sweep — none of those start
    #     software work;
    #   - the approved-unmerged report (`report_pr_review_queue`): it stays
    #     UNGATED because it is the only watcher for approved-but-unmerged
    #     session-route PRs, which carry no label. It reads the full open-PR
    #     list;
    #
    # Request budget: the periodic sweep applies this same gate BEFORE any
    # per-PR read (`_list_open_prs` / `_lane_filter`, from the labels in the
    # open-PR list response) in exactly these steps: resume_deferred_reviews,
    # resume_stalled_reviews, resume_missing_lens_reviews,
    # resume_unactioned_revisions and supersede_stale_review_verdicts. Verdict
    # supersession is gated because it loses nothing: a PR outside the lane
    # has no swarm verdict to supersede. The approved-unmerged report is the
    # one sweep step that is not gated.
    #   - any operational daemon (payments, email, Phoenicurus release, deploys).
    #
    # Outside this process, the Anthus workflow orchestrator
    # (execution/daemons/anthus/anthus.py, `_orchestrate_workflow_for`) starts
    # gate-owner agent runs from Neotoma issue/pull_request events. It reads
    # the SAME env var through the same helper
    # (lib/daemon_runtime/label_gate.required_label) and applies the same
    # match and PR-inherits-parent rule, so setting the gate binds both
    # daemons — provided both launchd environments carry the value.
    #
    # Deploying a change to this value only takes effect once the Apis launchd
    # environment is updated and the daemon restarted (see docs/foundation
    # deployment-checkout-freshness rule) — the running process, not this repo,
    # decides which lane a live event takes.
    require_label: str = _label_gate.required_label()


# Gate sources that run inside the periodic review sweep. Only these may share
# a parent-issue read across the pass; webhook sources always read fresh.
_SWEEP_GATE_SOURCES = frozenset(
    {
        "resume_deferred_reviews",
        "resume_stalled_reviews",
        "resume_missing_lens_reviews",
        "resume_unactioned_revisions",
        "supersede_stale_review_verdicts",
    }
)


class _SweepQuotaLow(Exception):
    """A sweep step stopped before calling GitHub because the quota is low."""


class SwarmDispatcher:
    """Routes normalized GitHub triggers into agent pipelines."""

    def __init__(self, notifier: Notifier, config: DispatchConfig | None = None):
        self.notifier = notifier
        self.config = config or DispatchConfig()
        # Concurrency-safety for the additive issue spec pipeline: a bounded
        # semaphore so a burst of issue.opened events runs at most
        # ``max_concurrent_issue_pipelines`` spec sequences at once (the rest
        # queue).  Created lazily so tests that construct a dispatcher without a
        # running loop still work; see ``_issue_pipeline_semaphore``.
        self._issue_semaphore: asyncio.Semaphore | None = None
        # Re-dispatch bookkeeping for the stalled-review sweep, keyed by
        # "owner/repo#N". In-memory on purpose: a daemon restart re-runs the
        # startup resume sweep anyway, and losing the counter costs at most a
        # few extra re-dispatches — strictly better than persisting a counter
        # that could permanently suppress a PR the swarm should retry.
        self._stall_retries: dict[str, int] = {}
        self._stall_escalated: dict[str, bool] = {}
        # ateles#431. Per-lens, not per-PR: a PR can be held on one absent lens,
        # recover, and later be held on a different one — a shared counter would
        # carry the first lens's exhaustion onto the second and silently skip it.
        self._missing_lens_retries: dict[str, dict[str, int]] = {}
        self._missing_lens_escalated: dict[str, set[str]] = {}
        # ateles#511. Keyed by "owner/repo#N@<head sha>", not by ref: a new push
        # is a new attempt and must reset the budget, or three failures on one
        # revision would permanently suppress every later revision of that PR.
        self._revision_retries: dict[str, int] = {}
        self._revision_escalated: dict[str, bool] = {}
        # ateles#565. Keyed by "owner/repo#N:<mergeable_state>" so a CLEAN PR
        # that later rots to DIRTY pages again — that transition changes what
        # the operator can actually do about it.
        self._approved_escalated: dict[str, bool] = {}
        # A check_suite completion can be delivered more than once, and one PR
        # head can have multiple suites complete together.  The delayed-CI
        # auto-merge path deliberately re-enters the full review panel, so two
        # overlapping deliveries would otherwise create two native reviews,
        # two notification streams, and competing durable supersession writes.
        #
        # The claim is per dispatcher process and exists only while work is in
        # flight.  Later delivery after completion is allowed to re-evaluate
        # the same head; this is coalescing, not permanent event consumption.
        # A waiter may suppress its equivalent delivery only when the leader
        # completed a conclusive handling path. Pending/unknown state and an
        # exception or cancellation leave ``handled`` false so the waiter
        # re-enters and re-fetches the live head and aggregate required-CI state.
        self._ci_head_claims: dict[tuple[str, int, str], _CIHeadClaim] = {}
        # PR heads the review panel is held back from until their checks are
        # green, keyed by (casefolded repository, PR number). Set and cleared by
        # `_hold_panel_until_checks_green`; read by `_handle_ci_status_for_current_head`
        # to re-dispatch a held panel when the head's checks complete.
        self._panel_ci_holds: dict[tuple[str, int], _PanelCIHold] = {}
        # The head SHA whose checks `_hold_panel_until_checks_green` last read
        # green, keyed like `_panel_ci_holds`. Cleared at the start of each
        # `_handle_pr` and on any hold, so it only ever names a reading taken
        # in the current panel run; see `_checks_green_head`.
        self._panel_checks_green: dict[tuple[str, int], str] = {}
        # (source, "owner/repo#N") pairs whose label-gate skip has already been
        # logged at WARNING by a periodic sweep — see `_label_gate_log`.
        self._label_gate_warned: set[tuple[str, str]] = set()
        # PRs `_handle_pr` is running a panel for right now, keyed like
        # `_panel_ci_holds`, valued by how many entries are in flight. The
        # repeating panel sweep never re-enters a PR listed here.
        self._panels_running: dict[tuple[str, int], int] = {}
        # (casefolded repository, PR number, head SHA) the labelled-panel
        # sweeps have already re-entered in this process. Each head is
        # re-entered at most once, so a panel that strands again waits for a
        # person or a new commit instead of looping. In memory only: a restart
        # forgets it, and the startup sweep is then the one re-entry.
        self._panel_sweep_entered: set[tuple[str, int, str]] = set()
        # Held by one labelled-panel sweep at a time, startup or repeating.
        self._panel_sweep_lock = asyncio.Lock()

    async def handle_trigger(self, trigger: SwarmTrigger) -> None:
        """Entry point handed to the webhook gateway. Never raises."""
        try:
            if self.config.dry_run:
                # Fully side-effect free: no harness_event store, no dispatch,
                # and no App token mint (that is a network call to GitHub).
                log.info(
                    f"[{DAEMON_NAME}] DRY RUN — skipping pipeline for "
                    f"{trigger.kind} {trigger.repository}#{trigger.number}"
                )
                return
            await self._await_github_app_ready([trigger.repository])
            await self._log_harness_event(trigger)
            if trigger.kind == "issue_opened":
                if not await self._label_gate_allows(trigger):
                    return
                await self._handle_issue_opened(trigger)
            elif trigger.kind == "pr_review":
                await self._handle_pr_review(trigger)
            elif trigger.kind == "email_approve":
                await self._handle_email_approve(trigger)
            elif trigger.kind == "ci_status":
                await self._handle_ci_status(trigger)
            elif trigger.kind == "push_main":
                await self._handle_push_main(trigger)
            elif trigger.kind == "release_approve":
                await self._handle_release_approve(trigger)
            elif trigger.is_pr:
                if not await self._label_gate_allows(trigger):
                    return
                await self._handle_pr(trigger)
            elif trigger.kind == "issue_comment":
                await self._handle_issue_comment(trigger)
        except Exception as exc:  # one bad delivery must not kill the daemon
            log.error(
                f"[{DAEMON_NAME}] pipeline error for {trigger.kind} "
                f"{trigger.repository}#{trigger.number}: {exc}",
                exc_info=True,
            )
            self.notifier.send(
                f"Swarm pipeline failed on {trigger.repository}#{trigger.number} "
                f"({trigger.kind}): {exc}",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )

    # ── label gate (bootstrap mode / canary lane) ───────────────────────────

    async def _label_gate_allows(
        self,
        trigger: SwarmTrigger,
        *,
        source: str = "webhook",
    ) -> bool:
        """Decide whether automatic software work may run for `trigger`.

        Called from EVERY automatic entry into issue/PR software work — the
        `handle_trigger` dispatch for `issue_opened` and PR (`is_pr`) kinds,
        and the boot resume sweep, the 600s review/revision/missing-lens
        sweeps, and the delayed-CI path (see the list on
        `DispatchConfig.require_label`). `source` names the entry for the skip
        log. Never called from the operator-override paths
        (_handle_swarm_run / _handle_confirm_gates_clear), which call
        _handle_issue_opened / _handle_pr directly. That is deliberate:
        "operator overrides still work regardless of label" per the
        bootstrap-mode design.

        Sweep sources re-find the same skipped PR every pass, so their skip
        is logged at WARNING once per (source, ref) per process and at DEBUG
        after that — loud enough to be seen, without one warning per open PR
        every ten minutes burying everything else. Webhook skips are one
        event each and always log at WARNING.

        TWO-LAYER design (ateles#1269 review round — Pavo/Waxwing/Loxia all
        flagged the same defect in round 1): a `labeled` GitHub action is
        filtered at the TRIGGER layer, in
        `github_gateway._labeled_event_admitted`, before a SwarmTrigger for it
        is even built — that layer drops every `labeled` delivery unless the
        gate is set AND the label just added matches. This method never sees
        a `labeled`-sourced trigger when the gate is unset, because one is
        never constructed. This method's OWN job is narrower: given a trigger
        that already exists (`opened`/`reopened`/`synchronize`, or a `labeled`
        one that already passed the trigger-layer filter), decide whether the
        gate lets that specific issue/PR through based on its labels —
        including the PR-inherits-from-parent-issue case the trigger layer
        cannot resolve (it has no gate-config-aware parent lookup).

        `config.require_label` unset (empty string, the default) always
        returns True — today's behaviour exactly, no extra GitHub calls. This
        is safe BECAUSE the trigger layer already guarantees no `labeled`
        event reaches here when unset; only `opened`/`reopened`/`synchronize`
        (the pre-existing, CLAUDE.md-documented triggers) can arrive with the
        gate off, and all of those passed through before this PR too.

        When set, an issue passes when the label is present on the issue
        itself (`trigger.labels`, already populated by
        github_gateway.parse_github_event from the webhook payload — no extra
        fetch). A PR passes when the label is on the PR itself OR on its
        linked parent issue (`_parent_issue_number` — the same `Closes #N` /
        `Part of #N` resolution gate inheritance already uses), so a PR opened
        against an already-labelled canary issue is recognised even before
        anyone remembers to label the PR too.

        On any failure to resolve the parent issue's labels, fails CLOSED
        (returns False) rather than guessing a PR into the automatic lane —
        the label gate's whole purpose is to keep bootstrap-mode PRs out of
        swarm review, so an unresolvable label must never default to "allow".
        """
        label = self.config.require_label
        if not label:
            return True

        ref = f"{trigger.repository}#{trigger.number}"

        if _label_gate.carries_label(label, trigger.labels):
            return True

        if trigger.is_pr:
            parent = self._parent_issue_number(trigger.body, trigger.repository)
            if parent is not None:
                try:
                    parent_issue = await self._gate_parent_issue(
                        trigger.repository, parent, source in _SWEEP_GATE_SOURCES
                    )
                except Exception:  # fail closed, never crash the dispatch
                    parent_issue = None
                if parent_issue is not None:
                    # `_label_names` drops malformed entries, so bad parent
                    # data reads as "not labelled" (a deny) rather than
                    # raising out of the gate and ending a sweep pass early
                    # (Falco, #1269 round 3 non-blocking note).
                    if _label_gate.carries_label(
                        label, _label_names(parent_issue)
                    ):
                        return True
                else:
                    # log.warning, not log.info (Falco security review on
                    # ateles#1269): a gate silently dropping review/pipeline
                    # work is a security-relevant suppression, same class as
                    # the pre-existing non-operator-command rejection in
                    # _handle_issue_comment, which already uses log.warning.
                    # get_dispatch_health is pull-only (no push notification),
                    # so an INFO-level skip in a busy daemon's log stream is
                    # easy to miss — "the label gate ate my review" must not
                    # be a silent failure mode.
                    # The PR is dropped for an unreadable label, not for being
                    # out of the lane: a scan must not read that as resolved.
                    self.__dict__.setdefault("_list_unreliable", set()).add(
                        trigger.repository
                    )
                    self._label_gate_log(
                        source,
                        ref,
                        f"[{DAEMON_NAME}] label gate ({source}): could not "
                        f"resolve parent issue #{parent} labels for PR {ref} — "
                        f"failing closed (required label {label!r} not confirmed)",
                    )
                    return False

        # log.warning, not log.info — see the comment on the sibling skip
        # branch above (Falco security review on ateles#1269): a suppressed
        # automatic review/pipeline run must be loud enough to be seen in a
        # log stream sized for a busy daemon, not merely present in it.
        self._label_gate_log(
            source,
            ref,
            f"[{DAEMON_NAME}] label gate active (required={label!r}) — "
            f"skipping {trigger.kind} for {ref} ({source}): label not present on "
            + ("the PR or its linked parent issue" if trigger.is_pr else "the issue"),
        )
        return False

    # ── sweep request budget (ateles task ent_7142b689ed7a24a51dc0e796) ─────
    #
    # The periodic review sweep used to read every open PR's comments and
    # reviews in every step and only then let the label gate drop the PR. The
    # helpers below move the gate in front of those reads, share the open-PR
    # list between back-to-back steps, and stop a pass when the installation's
    # remaining quota is low so approvals and lens posting keep headroom.

    # Class-level defaults: the pass cache exists only while a pass runs, and
    # the rate-limit reading is whatever the latest list response reported.
    _sweep_pass: dict | None = None
    _rate_remaining: int | None = None
    _rate_reset: float | None = None
    _rate_reset_is_default: bool = False

    def begin_sweep_pass(self) -> None:
        """Open a per-pass cache (shared open-PR lists, parent-issue reads)."""
        self._sweep_pass = {"lists": {}, "issues": {}}

    def end_sweep_pass(self) -> None:
        self._sweep_pass = None

    async def _gate_parent_issue(
        self, repository: str, parent: int, use_pass_cache: bool
    ) -> dict | None:
        """The linked parent issue for the label gate. Within one sweep pass a
        successful read is shared by every step; webhook callers never use the
        cache, so a label added a moment ago is always seen."""
        cache = self._sweep_pass if use_pass_cache else None
        key = (repository.casefold(), parent)
        if cache is not None and key in cache["issues"]:
            return cache["issues"][key]
        fields = await self._fetch_issue_fields(repository, parent)
        if cache is not None and fields is not None:
            cache["issues"][key] = fields
        return fields

    def _note_rate_limit(self, resp) -> None:
        """Remember `X-RateLimit-Remaining` / `-Reset` from a GitHub response.

        Called BEFORE `raise_for_status`, so an exhausted 403/429 response
        records remaining=0 and its reset time. A response with no rate-limit
        headers is an UNKNOWN reading: it changes nothing and is never reported
        as plenty (`sweep_quota_status`). When the reading is below the floor
        and carries no usable reset time, the pause is bounded to
        APIS_SWEEP_QUOTA_WAIT_SECONDS (default 900) instead of lasting until
        a restart.
        """
        headers = getattr(resp, "headers", None)
        if not headers:
            return
        remaining = None
        reset = None
        try:
            raw = headers.get("X-RateLimit-Remaining")
            if raw is not None:
                remaining = int(raw)
        except (TypeError, ValueError):
            remaining = None
        try:
            raw = headers.get("X-RateLimit-Reset")
            if raw is not None:
                reset = float(raw)
        except (TypeError, ValueError):
            reset = None
        if remaining is None:
            # No usable count. A 429 or a 403 carrying Retry-After still says
            # the budget is spent, so treat that as zero remaining.
            status = getattr(resp, "status_code", 200)
            if status in (403, 429) and headers.get("Retry-After") is not None:
                remaining = 0
                if reset is None:
                    try:
                        reset = time.time() + float(headers.get("Retry-After"))
                    except (TypeError, ValueError):
                        reset = None
            else:
                return
        self._rate_remaining = remaining
        floor = self._sweep_min_remaining()
        now = time.time()
        if remaining < floor and floor > 0 and (reset is None or reset <= now):
            try:
                wait = float(os.environ.get("APIS_SWEEP_QUOTA_WAIT_SECONDS", "900"))
            except ValueError:
                wait = 900.0
            reset = now + max(wait, 0.0)
            self._rate_reset_is_default = True
        else:
            self._rate_reset_is_default = False
        self._rate_reset = reset

    @staticmethod
    def _sweep_min_remaining() -> int:
        """Remaining-call floor below which a sweep pass stops (0 disables)."""
        try:
            return int(os.environ.get("APIS_SWEEP_MIN_REMAINING", "1000"))
        except ValueError:
            return 1000

    def sweep_quota_low(self) -> bool:
        """True while the last reading is below the floor and not yet reset."""
        floor = self._sweep_min_remaining()
        remaining = self._rate_remaining
        if floor <= 0 or remaining is None or remaining >= floor:
            return False
        reset = self._rate_reset
        return reset is None or time.time() < reset

    def sweep_quota_reset_iso(self) -> str:
        if self._rate_reset is None:
            return "unknown"
        text = datetime.fromtimestamp(self._rate_reset, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        if getattr(self, "_rate_reset_is_default", False):
            text += " (default wait; GitHub gave no reset time)"
        return text

    def sweep_quota_status(self) -> str:
        """`remaining=N` or `remaining=unknown` (no rate-limit header seen)."""
        if self._rate_remaining is None:
            return "remaining=unknown (no rate-limit header seen)"
        return f"remaining={self._rate_remaining}"

    def log_quota_stop(self, where: str) -> None:
        """Log a quota stop once per sweep pass, as a quota stop."""
        cache = self._sweep_pass
        if cache is not None:
            if cache.get("quota_logged"):
                return
            cache["quota_logged"] = True
        log.warning(
            f"[{DAEMON_NAME}] review sweep stopped at {where}: GitHub quota "
            f"{self.sweep_quota_status()} < {self._sweep_min_remaining()}; "
            f"resets at {self.sweep_quota_reset_iso()} — rest of pass skipped"
        )

    async def _list_open_prs(
        self,
        client: httpx.AsyncClient,
        repository: str,
        *,
        source: str,
        per_page: int = 100,
        gated: bool = True,
    ) -> list[dict]:
        """Open PRs for a sweep step, label-gated BEFORE any per-PR read.

        With the gate set, a PR is kept only when it is in the lane — the label
        on the PR itself (already in this list response, no extra call) or on
        its linked parent issue (one read, only for a PR that names a parent,
        shared across the pass). With the gate unset, or `gated=False` (the
        approved-unmerged report, which must see session-route PRs that carry
        no label), the list is returned unfiltered. Back-to-back steps of one pass share a single list read
        (APIS_SWEEP_LIST_SHARE_SECONDS, default 120). Raises on an HTTP error,
        and `_SweepQuotaLow` before any call while the quota floor is breached.
        """
        unreliable = self.__dict__.setdefault("_list_unreliable", set())
        unreliable.discard(repository)
        if self.sweep_quota_low():
            raise _SweepQuotaLow(f"{repository}: GitHub quota low")
        cache = self._sweep_pass
        prs: list[dict] | None = None
        if cache is not None:
            hit = cache["lists"].get(repository)
            try:
                share = float(os.environ.get("APIS_SWEEP_LIST_SHARE_SECONDS", "120"))
            except ValueError:
                share = 120.0
            if hit is not None and time.monotonic() - hit[0] <= share:
                prs = hit[1]
        if prs is None:
            resp = await client.get(
                f"https://api.github.com/repos/{repository}/pulls",
                params={"state": "open", "per_page": 100 if cache is not None else per_page},
                headers=self._github_headers(repository),
            )
            self._note_rate_limit(resp)
            resp.raise_for_status()
            if self.sweep_quota_low():
                raise _SweepQuotaLow(f"{repository}: GitHub quota low")
            prs = [p for p in (resp.json() or []) if isinstance(p, dict)]
            if cache is not None:
                cache["lists"][repository] = (time.monotonic(), prs)
        # A list that fills `per_page`, or the 100 the API returns at most, may
        # have been cut off: absence from it proves nothing.
        if len(prs) >= per_page or len(prs) >= 100:
            unreliable.add(repository)
        # Steps annotate PR dicts, so each gets its own shallow copies.
        copies = [dict(p) for p in prs[:per_page]]
        if not gated:
            return copies
        return await self._lane_filter(repository, copies, source)

    async def _lane_filter(
        self, repository: str, prs: list[dict], source: str
    ) -> list[dict]:
        """Keep only PRs the label gate lets through (all of them when unset)."""
        if not self.config.require_label:
            return prs
        kept: list[dict] = []
        for pr in prs:
            if await self._label_gate_allows(
                self._pr_trigger_from_api(repository, pr),
                source=source,
            ):
                kept.append(pr)
        skipped = len(prs) - len(kept)
        if skipped:
            log.debug(
                f"[{DAEMON_NAME}] {source}: label gate skipped {skipped} of "
                f"{len(prs)} open PRs in {repository} before any per-PR read"
            )
        return kept

    def _label_gate_log(self, source: str, ref: str, message: str) -> None:
        """WARNING for a webhook skip; WARNING once then DEBUG for a sweep skip."""
        if source == "webhook":
            log.warning(message)
            return
        key = (source, ref)
        if key in self._label_gate_warned:
            log.debug(message)
            return
        self._label_gate_warned.add(key)
        log.warning(message + " (logged once per process; later passes at DEBUG)")

    # ── issue.opened pipeline (ordered additive spec) ───────────────────────

    def _issue_pipeline_semaphore(self) -> asyncio.Semaphore:
        """Lazily construct the bounded semaphore for issue spec pipelines.

        Created on first use (inside the running loop) so a dispatcher can be
        constructed in a test without an active event loop.  A burst of many
        issue.opened events therefore runs at most
        ``config.max_concurrent_issue_pipelines`` spec sequences at once; the
        rest queue on ``acquire`` rather than stampeding the daemon.
        """
        if self._issue_semaphore is None:
            self._issue_semaphore = asyncio.Semaphore(
                max(1, self.config.max_concurrent_issue_pipelines)
            )
        return self._issue_semaphore

    def _selected_sections(self, trigger: SwarmTrigger) -> list[SpecSection]:
        """The ordered spec sections that run for this issue.

        PM, Eng, QA always run.  The conditional lenses (Design/UX, Security,
        Legal) run ONLY when ``select_expectation_agents`` — the SAME
        lens-selection logic used by the review panel — pulls their lens in for
        this issue's title/body/labels.  The result is always in canonical
        ``SECTIONS`` order.
        """
        selected_agents = {
            lens.agent
            for lens in select_expectation_agents(
                trigger.title, trigger.body, trigger.labels
            )
        }
        out: list[SpecSection] = []
        for section in SECTIONS:
            if not section.dispatched:
                # Authored inside another section's turn (the design basis is
                # written in the pm turn) — never its own dispatch.
                continue
            if section.always or section.agent in selected_agents:
                out.append(section)
        return out

    # ── in-flight pipeline marker (restart resume) ───────────────────────────
    #
    # The issue pipeline spawns `claude --print` children in-process and holds
    # its progress only in memory. A daemon restart (crash, KeepAlive bounce,
    # a deliberate `launchctl bootout` to pick up new code) therefore orphans
    # the children and silently voids the run: nothing retries it, and the
    # issue is left looking as though the pipeline simply never happened.
    # Observed 2026-07-17: two /swarm-run invocations were logged as started
    # and lost to a restart ~3 minutes later, with no trace and no retry.
    #
    # The `task` watchdog already implements resume-after-restart, but it
    # sweeps `task` entities and the issue pipeline creates none, so it cannot
    # see this work. Rather than force pipeline runs into the 82-field
    # operator-domain `task` schema (semantic abuse, and its re-dispatch goes
    # to the task executor, not here), mark the run on the ISSUE itself with a
    # hidden marker comment — the same durable primitive `_FIX_ROUND_MARKER`
    # already uses precisely because it "survives daemon restarts". It needs no
    # Neotoma round-trip, which matters: Neotoma was returning 530s during the
    # very outage window this fix addresses.
    # ateles#323: the marker now carries a `stage` so a restart between the
    # QUEUED log line and semaphore acquisition (previously unrecorded — see
    # _handle_issue_opened) is still durable and visible to the resume sweep.
    # `stage` defaults to "inflight" in the regex so markers written by an
    # older daemon build (no stage suffix) still round-trip as before.
    _PIPELINE_INFLIGHT_MARKER = (
        "<!-- apis-pipeline-inflight:{started_at}:{stage} -->"
    )
    # datetime.isoformat() emits "+00:00" (not "Z"), so the timestamp group must
    # accept "+"/":" — a regex that only allowed "Z" would write markers it could
    # never match back, silently breaking both the clear and the resume sweep.
    _PIPELINE_INFLIGHT_RE = re.compile(
        r"<!-- apis-pipeline-inflight:([0-9T:.+\-]+Z?)(?::(queued|inflight))? -->"
    )

    async def _handle_issue_opened(self, trigger: SwarmTrigger) -> None:
        """Ordered, additive spec pipeline for a newly-opened issue.

        Concurrency-safe: acquires the bounded issue-pipeline semaphore so a
        burst of issue.opened events cannot stampede the daemon.

        Restart-safe: records a "queued" marker BEFORE the semaphore is even
        attempted, transitions it to "inflight" once acquired, and clears it on
        completion — so a restart at ANY point (parked on the semaphore, or
        mid-run) leaves a durable trace the startup sweep can resume
        (ateles#230 follow-up; ateles#323 closed the gap where a restart while
        merely queued left no marker at all).

        Queue-visible: when the single-slot pipeline semaphore is already held,
        the acquire below can block for many minutes with no signal, so the
        issue looks acknowledged (its /swarm-run or open confirmation is posted)
        while it is actually parked (ateles#259). We emit a queued signal BEFORE
        blocking and a started signal once the slot is acquired, so the wait is
        visible in the log even absent any GitHub comment.
        """
        ref = f"{trigger.repository}#{trigger.number}"
        sem = self._issue_pipeline_semaphore()
        if sem.locked():
            log.info(
                f"[{DAEMON_NAME}] issue pipeline for {ref} QUEUED — waiting for "
                "the issue-pipeline slot (another pipeline is running)"
            )
            _queued_at = datetime.now(timezone.utc)
            # ateles#323: mark the pipeline BEFORE the semaphore is acquired,
            # in the SAME branch that already detects queuing. A restart while
            # parked here previously left NO durable trace at all, since the
            # only marker write happened after acquisition; the resume sweep
            # therefore never saw a queued-but-never-started pipeline. Gated
            # on the existing `sem.locked()` branch (not written
            # unconditionally) so the uncontended common case still pays for
            # exactly one marker write, same as before this fix.
            await self._mark_pipeline_inflight(trigger, stage="queued")
        else:
            _queued_at = None
        async with sem:
            if _queued_at is not None:
                waited_s = (datetime.now(timezone.utc) - _queued_at).total_seconds()
                log.info(
                    f"[{DAEMON_NAME}] issue pipeline for {ref} STARTED — "
                    f"acquired the issue-pipeline slot after {waited_s:.1f}s queued"
                )
            await self._mark_pipeline_inflight(trigger, stage="inflight")
            try:
                await self._run_issue_spec_pipeline(trigger)
            finally:
                # Clear on success AND on failure: a pipeline that ran to a
                # real error is not "interrupted" — it already reported itself
                # and must not be resurrected by the sweep on every boot.
                await self._clear_pipeline_inflight(trigger)

    async def _mark_pipeline_inflight(
        self, trigger: SwarmTrigger, *, stage: str = "inflight"
    ) -> None:
        """Post the hidden pipeline marker at the given stage ("queued" before
        the semaphore is acquired, "inflight" once inside it). Best-effort: a
        marker we cannot write only costs resumability, so it must never block
        the pipeline."""
        marker = self._PIPELINE_INFLIGHT_MARKER.format(
            started_at=datetime.now(timezone.utc).isoformat(), stage=stage
        )
        if not await self._require_github_write_credential(
            trigger.repository, "in-flight pipeline marker",
            detail=f"{trigger.repository}#{trigger.number}",
        ):
            return
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await self._github_write(
                    client,
                    "post",
                    f"https://api.github.com/repos/{trigger.repository}/issues/"
                    f"{trigger.number}/comments",
                    trigger.repository,
                    json={"body": marker},
                )
                _log_github_403_body(
                    resp, f"{trigger.repository}#{trigger.number}: in-flight marker POST"
                )
                resp.raise_for_status()
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: could "
                f"not record in-flight pipeline marker ({exc}) — the run "
                "proceeds but will not be resumable if the daemon restarts"
            )

    async def _clear_pipeline_inflight(self, trigger: SwarmTrigger) -> None:
        """Delete any in-flight markers on this issue. Best-effort."""
        ref = f"{trigger.repository}#{trigger.number}"
        if not await self._require_github_write_credential(
            trigger.repository, "in-flight marker clear", detail=ref
        ):
            return
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    f"https://api.github.com/repos/{trigger.repository}/issues/"
                    f"{trigger.number}/comments",
                    params={"per_page": 100},
                    headers=self._github_headers(trigger.repository),
                )
                resp.raise_for_status()
                # Only the dispatcher's OWN marker-only comments. The App
                # credential can delete any comment on the repository, so the
                # match is the same strict one the stale-marker sweep uses
                # (the whole body is the marker; a comment that merely QUOTES
                # one carries someone's reasoning) AND the author must be one
                # of the dispatcher's own logins. An unreadable own login
                # raises into the handler below: nothing is deleted.
                own_logins = await self._own_github_logins(client, trigger.repository)
                for comment in resp.json():
                    author = str((comment.get("user") or {}).get("login") or "").casefold()
                    if author not in own_logins:
                        continue
                    if self._PIPELINE_INFLIGHT_RE.fullmatch(
                        (comment.get("body") or "").strip()
                    ):
                        await self._github_write(
                            client,
                            "delete",
                            f"https://api.github.com/repos/{trigger.repository}"
                            f"/issues/comments/{comment.get('id')}",
                            trigger.repository,
                        )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {ref}: could not clear in-flight pipeline "
                f"marker ({exc}) — a stale marker may cause one redundant "
                "resume on the next daemon start"
            )

    async def resume_interrupted_pipelines(self, repositories: list[str]) -> dict:
        """Resume issue pipelines left in flight by a daemon restart.

        Called once at startup. Searches each repo for open issues carrying the
        hidden pipeline marker — in either the "queued" stage (parked on the
        issue-pipeline semaphore when the daemon died, ateles#323) or the
        "inflight" stage (a lens agent was mid-run) — and re-runs each one
        through the same `issue_opened` entry point a fresh trigger would use,
        so a resumed "queued" issue goes through triage exactly as normal
        rather than a special-cased resume path.

        Bounded and fail-open by construction:
          * only OPEN issues with the marker are candidates (a closed issue's
            pipeline is moot);
          * `_handle_issue_opened` clears the marker in its own `finally`, so a
            resumed run cannot re-trigger itself into a loop;
          * the existing issue-pipeline semaphore still applies, so a resume
            burst cannot stampede the daemon;
          * every failure path logs and returns — a broken resume must never
            stop the daemon from booting.

        Stall guard (ateles#323): after a resumed pipeline runs, we verify it
        advanced past triage by checking whether the issue's `updated_at`
        moved past the moment the resume began — `_mirror_spec_to_issue`
        PATCHes the issue body on every section including the first, so any
        real progress bumps this. (Checking for mere PRESENCE of the
        spec-mirror marker would be wrong: it is spliced in and never
        removed, so it would already be there from any prior completed run on
        the same issue, regardless of whether THIS resume made any progress.)
        A resume that completes without the issue being touched again is NOT
        silently re-queued for next boot — it is logged at error level and
        escalated to the operator, since a repeat failure on every restart
        would otherwise be invisible.

        Returns a summary dict for logging/tests.
        """
        await self._await_github_app_ready(repositories)
        summary = {"scanned": 0, "resumed": 0, "failed": 0, "stalled": 0}
        for repository in repositories:
            try:
                issues = await self._issues_with_inflight_marker(repository)
            except Exception as exc:
                log.warning(
                    f"[{DAEMON_NAME}] resume sweep: could not scan {repository} "
                    f"({exc}) — skipping"
                )
                continue
            summary["scanned"] += len(issues)
            for issue in issues:
                ref = f"{repository}#{issue.get('number')}"
                stage = issue.get("_marker_stage", "inflight")
                resume_trigger = SwarmTrigger(
                    kind="issue_opened",
                    repository=repository,
                    number=issue.get("number", 0),
                    title=issue.get("title", ""),
                    body=issue.get("body") or "",
                    author=(issue.get("user") or {}).get("login", ""),
                    html_url=issue.get("html_url", ""),
                    delivery_id=f"resume-{issue.get('number')}",
                    action="opened",
                    labels=_label_names(issue),
                )
                # Label gate (ateles#1269): a boot resume is an automatic
                # entry into the issue pipeline like any webhook, so it must
                # not carry unlabelled work past the gate. Checked before the
                # resume notification so a skipped issue pages nobody. The
                # marker is left in place: if the gate is later lifted, the
                # next boot resumes the issue as it would have.
                if not await self._label_gate_allows(
                    resume_trigger, source="resume_interrupted_pipelines"
                ):
                    summary["label_gated"] = summary.get("label_gated", 0) + 1
                    continue
                log.info(
                    f"[{DAEMON_NAME}] resume sweep: {ref} has a '{stage}' "
                    "pipeline marker — the daemon restarted mid-run; re-running"
                )
                self.notifier.send(
                    f"Resuming issue pipeline on {ref} — it was interrupted by "
                    "a daemon restart",
                    priority=Priority.INFO,
                    handler=DAEMON_NAME,
                )
                resume_started_at = datetime.now(timezone.utc)
                try:
                    await self._handle_issue_opened(resume_trigger)
                    summary["resumed"] += 1
                    if not await self._pipeline_advanced_past_triage(
                        repository, issue.get("number", 0), resume_started_at
                    ):
                        summary["stalled"] += 1
                        log.error(
                            f"[{DAEMON_NAME}] resume sweep: {ref} resumed but "
                            "never advanced past triage (the issue was not "
                            "touched again after the resume began) — this "
                            "will repeat on every restart; escalating instead "
                            "of re-queuing"
                        )
                        self.notifier.send(
                            f"Resumed issue pipeline on {ref} completed without "
                            "advancing past triage — needs manual investigation "
                            "(the pipeline may be stuck in a way that survives "
                            "restart).",
                            priority=Priority.OPERATOR_DECISION,
                            handler=DAEMON_NAME,
                        )
                except Exception as exc:
                    summary["failed"] += 1
                    log.error(
                        f"[{DAEMON_NAME}] resume sweep: {ref} failed to resume "
                        f"({exc})",
                        exc_info=True,
                    )
        if summary["scanned"]:
            log.info(f"[{DAEMON_NAME}] resume sweep: {summary}")
        return summary

    async def _clear_closed_issue_markers(self, repositories: list[str]) -> int:
        """Delete pipeline markers left behind on CLOSED issues.

        `_clear_pipeline_inflight` runs in a `finally`, but it is deliberately
        best-effort: any failure (a Neotoma/GitHub blip, a token expiry, or the
        daemon being killed between the last agent and the clear) only logs a
        warning. The marker then outlives its run.

        Nothing reclaimed those markers before this sweep. The resume sweep
        scans `state=open` only — correctly, since a closed issue's pipeline is
        moot — so a marker orphaned on an issue that later closed was never
        looked at again. It is invisible in the API but GitHub renders a
        marker-only comment as the "No description provided." placeholder, so
        each one shows up as a blank swarm comment on the thread forever.

        Bounded and fail-open, same discipline as the resume sweep: every
        failure logs and continues, and the count is returned for
        logging/tests. Open issues are untouched — a marker there may belong
        to a live run, and reaping it would strand that pipeline.

        The bound is best-effort, not exhaustive: this reads the first page of
        the 100 most-recently-updated closed issues, and the first page of each
        one's comments. A marker below either cut-off is not reaped on this
        pass. That is deliberate — the sweep runs on every boot, markers post
        early in a thread, and the cost is one lingering cosmetic comment, so
        an exhaustive crawl (N+1 requests per repo, unbounded) is not worth
        paying at startup. Revisit if closed-issue volume grows enough that
        orphans start surviving repeated boots.
        """
        await self._await_github_app_ready(repositories)
        cleared = 0
        for repository in repositories:
            if not await self._require_github_write_credential(
                repository, "stale-marker sweep"
            ):
                continue
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    resp = await client.get(
                        f"https://api.github.com/repos/{repository}/issues",
                        params={
                            "state": "closed",
                            "per_page": 100,
                            "sort": "updated",
                            "direction": "desc",
                        },
                        headers=self._github_headers(repository),
                    )
                    resp.raise_for_status()
                    for issue in resp.json():
                        # /issues returns PRs too; a PR never carries this marker.
                        if issue.get("pull_request"):
                            continue
                        number = issue.get("number")
                        comments = await client.get(
                            f"https://api.github.com/repos/{repository}/issues/"
                            f"{number}/comments",
                            params={"per_page": 100},
                            headers=self._github_headers(repository),
                        )
                        comments.raise_for_status()
                        for c in comments.json():
                            body = c.get("body", "")
                            # Only reap comments that are ONLY a marker. A real
                            # agent comment that merely QUOTES a marker (Lanius
                            # and Vanellus both do, when reporting gate drift)
                            # carries operator-visible reasoning — deleting it
                            # would destroy the audit trail.
                            if not self._PIPELINE_INFLIGHT_RE.fullmatch(
                                body.strip()
                            ):
                                continue
                            await self._github_write(
                                client,
                                "delete",
                                f"https://api.github.com/repos/{repository}"
                                f"/issues/comments/{c.get('id')}",
                                repository,
                            )
                            cleared += 1
                            log.info(
                                f"[{DAEMON_NAME}] cleared a stale pipeline "
                                f"marker on closed {repository}#{number}"
                            )
            except Exception as exc:
                log.warning(
                    f"[{DAEMON_NAME}] stale-marker sweep: could not scan "
                    f"{repository} ({exc}) — skipping {repository} — "
                    "will retry next boot"
                )
                continue
        return cleared

    async def _pipeline_advanced_past_triage(
        self, repository: str, number: int, resume_started_at: datetime
    ) -> bool:
        """True if the issue was updated AFTER `resume_started_at` — i.e. the
        resumed pipeline actually touched the issue again (the spec mirror
        PATCHes the issue body on every section, including the first, which
        bumps GitHub's `updated_at`).

        Checking for the mere PRESENCE of the spec-mirror marker
        (`SPEC_MARKER_START`) would be wrong: `_mirror_spec_to_issue` splices
        into a managed region it never deletes, so that marker is permanent
        on any issue that ever completed a single mirror in ANY prior run —
        it would read as "advanced" even when the CURRENT resumed run stalled
        immediately. Comparing `updated_at` against the moment this resume
        began is what actually detects "did this resume make an observable
        step" rather than "did some run, ever, make one."

        Fails OPEN (True) on a fetch/parse error: a stall guard that can't
        check must not itself manufacture a false escalation.
        """
        fields = await self._fetch_issue_fields(repository, number)
        if fields is None:
            log.warning(
                f"[{DAEMON_NAME}] resume sweep: could not verify triage "
                f"progress for {repository}#{number} (fetch failed) — "
                "assuming OK"
            )
            return True
        updated_at = fields.get("updated_at")
        if not updated_at:
            return True
        try:
            updated_dt = datetime.strptime(
                updated_at, "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc)
        except ValueError:
            return True
        return updated_dt > resume_started_at

    async def resume_deferred_reviews(self, repositories: list[str]) -> dict:
        """Re-run PR reviews that were deferred by a usage limit and have matured.

        A panel/aggregation throttled by a session limit posts a
        ``review-deferred-until:<ISO>`` marker instead of a verdict (see
        :meth:`_handle_panel_session_limit`). This sweep — run PERIODICALLY, since
        a reset is hours out and the daemon may not restart in that window — finds
        open PRs whose deferral time has passed and re-dispatches them through
        ``_handle_pr``, which re-runs the whole panel. If the limit has cleared,
        a real verdict lands; if not, a fresh (later) deferral marker replaces it.

        Bounded and fail-open, same discipline as resume_interrupted_pipelines:
          * only OPEN PRs with a MATURED marker are candidates;
          * the marker's timestamp gates re-dispatch, so an unmatured deferral is
            left alone (no busy-loop before the reset);
          * a re-run posts a new marker or a verdict, superseding the old one, so
            a still-limited PR can't thrash — it just re-defers to the next reset;
          * every failure path logs and continues.
        """
        await self._await_github_app_ready(repositories)
        summary = {"scanned": 0, "resumed": 0, "not_yet": 0, "failed": 0}
        now = datetime.now(timezone.utc)
        for repository in repositories:
            try:
                prs = await self._prs_with_matured_deferral(repository, now)
            except _SweepQuotaLow:
                self.log_quota_stop("deferred-review sweep")
                break
            except Exception as exc:
                log.warning(
                    f"[{DAEMON_NAME}] deferred-review sweep: could not scan "
                    f"{repository} ({exc}) — skipping"
                )
                continue
            summary["scanned"] += prs["scanned"]
            summary["not_yet"] += prs["not_yet"]
            for pr in prs["due"]:
                ref = f"{repository}#{pr.get('number')}"
                try:
                    trigger = SwarmTrigger(
                        kind="pr_synchronize",
                        repository=repository,
                        number=int(pr.get("number")),
                        title=pr.get("title", ""),
                        body=pr.get("body") or "",
                        author=(pr.get("user") or {}).get("login", ""),
                        html_url=pr.get("html_url", ""),
                        delivery_id=f"deferred-resume-{pr.get('number')}",
                        action="synchronize",
                        head_ref=(pr.get("head") or {}).get("ref", ""),
                        base_ref=(pr.get("base") or {}).get("ref", ""),
                        head_sha=(pr.get("head") or {}).get("sha", ""),
                        labels=_label_names(pr),
                    )
                    # Label gate (ateles#1269): this sweep re-enters the full
                    # review panel on a timer, so it passes the same gate a
                    # webhook delivery does.
                    if not await self._label_gate_allows(
                        trigger, source="resume_deferred_reviews"
                    ):
                        summary["label_gated"] = summary.get("label_gated", 0) + 1
                        continue
                    if self._panel_running(trigger):
                        summary["already_running"] = (
                            summary.get("already_running", 0) + 1
                        )
                        log.info(
                            f"[{DAEMON_NAME}] deferred-review sweep: {ref} "
                            "panel already running for this head — skipped"
                        )
                        continue
                    log.info(
                        f"[{DAEMON_NAME}] deferred-review sweep: {ref} deferral "
                        "has matured — re-running the panel"
                    )
                    await self._handle_pr(trigger)
                    summary["resumed"] += 1
                except Exception as exc:
                    summary["failed"] += 1
                    log.error(
                        f"[{DAEMON_NAME}] deferred-review sweep: {ref} failed to "
                        f"resume ({exc})",
                        exc_info=True,
                    )
        if summary["scanned"]:
            log.info(f"[{DAEMON_NAME}] deferred-review sweep: {summary}")
        return summary

    # At most this many labelled PRs are examined by one startup panel sweep.
    _STARTUP_PANEL_SWEEP_MAX = 20

    async def resume_labelled_panels(self, repositories: list[str]) -> dict:
        """Restore review panels a restart dropped, once, at startup.

        Apis restarts after every merge to main. Three kinds of pending review
        work die with it: a panel held until checks go green (the hold lives in
        the in-memory `_panel_ci_holds`, so the check completion finds nothing
        to release), a panel running at the moment of the restart, and a
        webhook delivered while the process was down. Each leaves a labelled PR
        whose current head has no finished panel and nothing to start one.

        This sweep rebuilds that state from GitHub, the system of record,
        rather than persisting holds. It runs only when the label gate is set
        and looks only at open, non-draft PRs that already carry the configured
        label on the PR itself. For each one whose current head has no finished
        panel (`panel_finished_at_head`), it drives the ordinary review
        entrance, `_handle_pr`, with a `pr_synchronize` trigger from
        `_pr_trigger_from_api`. The existing readiness logic decides the rest:
        a head with pending checks becomes held (rebuilding the hold), a head
        with green checks runs its panel.

        The PR list is read once, so each PR's current head is re-read just
        before it is judged: a PR reached minutes later must not be judged on
        the head it had when the list was read. A failed re-read leaves that
        PR alone.

        PRs are handled one at a time, at most `_STARTUP_PANEL_SWEEP_MAX` per
        sweep. It never adds a label and never admits a PR the gate would not:
        each candidate still passes `_label_gate_allows`. A GitHub read that
        fails leaves that repository or PR alone. Never raises: a failed sweep
        must not stop Apis from starting. `repeat_labelled_panel_sweep` runs
        the same sweep while Apis is running.
        """
        async with self._panel_sweep_lock:
            return await self._sweep_labelled_panels(repositories, repeating=False)

    async def repeat_labelled_panel_sweep(self, repositories: list[str]) -> dict | None:
        """One pass of the labelled-panel sweep while Apis is running.

        GitHub gives a webhook 10 seconds and does not resend one that timed
        out, so a lost `check_suite/completed` leaves a held panel with nothing
        to release it until the next restart. This repeats
        `resume_labelled_panels`' approach (GitHub is the system of record and
        `_handle_pr` decides the rest) with limits on its cost. A PR head is
        left alone when a panel is running on the PR now, when its hold is
        still in `_panel_ci_holds` with checks pending, when it was already
        re-entered once in this process and has no hold whose checks are now
        green, or when the PR carries a usage-limit
        deferral that has not expired.

        Returns None without sweeping while another sweep holds the lock, so
        two sweeps never run at once. Never raises on a per-PR failure.
        """
        if self._panel_sweep_lock.locked():
            log.info(
                f"[{DAEMON_NAME}] repeating panel sweep: a sweep is already "
                "running — skipping this pass"
            )
            return None
        async with self._panel_sweep_lock:
            return await self._sweep_labelled_panels(repositories, repeating=True)

    async def _sweep_labelled_panels(
        self, repositories: list[str], *, repeating: bool
    ) -> dict:
        name = "repeating panel sweep" if repeating else "startup panel sweep"
        summary = {
            "scanned": 0, "resumed": 0, "finished": 0, "unreadable": 0,
            "failed": 0, "capped": False,
        }
        if repeating:
            summary.update(running=0, held=0, already_entered=0, deferred=0)
        label = self.config.require_label
        if not label:
            return summary
        try:
            await self._await_github_app_ready(repositories)
        except Exception as exc:  # noqa: BLE001 — never block startup
            log.warning(
                f"[{DAEMON_NAME}] {name}: GitHub App readiness "
                f"failed ({exc}) — continuing with whatever token is available"
            )
        for repository in repositories:
            if summary["scanned"] >= self._STARTUP_PANEL_SWEEP_MAX:
                summary["capped"] = True
                break
            try:
                prs = await self._open_labelled_prs(repository, label)
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    f"[{DAEMON_NAME}] {name}: could not list open "
                    f"PRs in {repository} ({exc}) — leaving them alone"
                )
                continue
            for pr in prs:
                if summary["scanned"] >= self._STARTUP_PANEL_SWEEP_MAX:
                    summary["capped"] = True
                    log.warning(
                        f"[{DAEMON_NAME}] {name}: cap of "
                        f"{self._STARTUP_PANEL_SWEEP_MAX} PRs reached — the "
                        "rest wait for their next event or the review sweeps"
                    )
                    break
                summary["scanned"] += 1
                ref = f"{repository}#{pr.get('number')}"
                try:
                    await self._sweep_one_labelled_pr(
                        repository, pr, summary, repeating=repeating, name=name
                    )
                except Exception as exc:  # noqa: BLE001
                    summary["failed"] += 1
                    log.error(
                        f"[{DAEMON_NAME}] {name}: {ref} failed ({exc})",
                        exc_info=True,
                    )
        log.info(f"[{DAEMON_NAME}] {name}: {summary}")
        return summary

    async def _sweep_one_labelled_pr(
        self, repository: str, listed: dict, summary: dict, *, repeating: bool,
        name: str,
    ) -> None:
        """Judge one listed PR at its CURRENT head; re-enter review if stranded."""
        number = listed.get("number")
        ref = f"{repository}#{number}"
        # Re-read the head now: the list may be minutes old by the time this
        # PR is reached, and an old head reads as "check state unreadable".
        fresh = await self._fetch_pr(repository, number)
        if not isinstance(fresh, dict) or not fresh:
            summary["unreadable"] += 1
            log.warning(
                f"[{DAEMON_NAME}] {name}: could not re-read {ref} — leaving it "
                "alone until the next sweep"
            )
            return
        if fresh.get("state", "open") != "open" or fresh.get("draft"):
            return
        trigger = dataclasses.replace(
            self._pr_trigger_from_api(repository, {**fresh, "number": number}),
            delivery_id=(
                f"{'repeat' if repeating else 'startup'}-panel-resume-{number}"
            ),
        )
        head = _normalise_full_sha(trigger.head_sha or "")
        key = (repository.casefold(), int(number))
        if repeating:
            if self._panels_running.get(key):
                summary["running"] += 1
                return
            # The hold is looked at before the already-entered mark: an
            # earlier entry of this head may have ended in a hold (checks
            # pending), and if the checks-finished webhook was lost, the
            # hold's now-green checks are what this sweep exists to catch.
            # Only a head with no green hold stays suppressed once entered.
            held = self._panel_ci_holds.get(key)
            held_green = False
            if held is not None and held.head == head:
                gate = await self._read_head_check_gate(
                    repository, trigger.head_sha, trigger.base_ref
                )
                if gate.pending:
                    summary["held"] += 1
                    return
                held_green = bool(gate.green)
            if not held_green and head and (*key, head) in self._panel_sweep_entered:
                summary["already_entered"] += 1
                return
        if not await self._label_gate_allows(
            trigger, source="resume_labelled_panels"
        ):
            return
        if repeating and await self._unexpired_deferral(repository, int(number)):
            summary["deferred"] += 1
            return
        if await self._resume_stranded_lenses(trigger, fresh, summary, name=name):
            if head:
                self._panel_sweep_entered.add((*key, head))
            return
        finished = await self._panel_finished_for_pr(trigger)
        if finished is None:
            summary["unreadable"] += 1
            return
        if finished:
            summary["finished"] += 1
            return
        log.info(
            f"[{DAEMON_NAME}] {name}: {ref} head "
            f"{trigger.head_sha[:9]} has no finished panel — re-entering review"
        )
        # Recorded before entry, so a panel that fails again is not re-entered
        # on this head by a later sweep in this process.
        if head:
            self._panel_sweep_entered.add((*key, head))
        await self._handle_pr(trigger)
        summary["resumed"] += 1

    async def _resume_stranded_lenses(
        self, trigger: SwarmTrigger, pr: dict, summary: dict, *, name: str
    ) -> bool:
        """Re-run ONLY the lenses stranded by a refused carry; True when it did.

        Stranded (`review_carry.stranded_lenses`): a required lens seated at an
        earlier head, with no verdict at this head and an earlier verdict the
        approval gate will not carry. Taken here only when the rest of the
        required panel is settled at this head (a verdict here, or a carry the
        gate accepts), so a head nobody has reviewed yet still re-enters the
        full panel through `_handle_pr`. Under the missing-lens sweep's retry
        limit. Any unreadable input returns False and the normal path decides.
        """
        head = _normalise_full_sha(trigger.head_sha or "")
        if not head:
            return False
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                comments = await self._lens_scoped_comments(
                    trigger.repository, trigger.number, client
                )
        except Exception:  # noqa: BLE001 — the normal path reports it
            return False
        required = await self._path_required_lenses(trigger)
        if unseated_required_lenses(comments, head, required):
            return False
        stranded = await self._stranded_carry_lenses(trigger, comments, head, required)
        if not stranded or set(stranded) >= {r.lower() for r in required}:
            return False
        log.info(
            f"[{DAEMON_NAME}] {name}: {trigger.repository}#{trigger.number} head "
            f"{head[:9]}: {stranded} cannot carry to this head — re-running "
            "only those lenses"
        )
        await self._redispatch_lenses_bounded(
            trigger.repository, pr, stranded, summary,
            int(os.environ.get("APIS_MISSING_LENS_MAX_RETRIES", "3")),
            sweep=name,
        )
        return True

    async def _unexpired_deferral(self, repository: str, number: int) -> bool:
        """True if the PR's latest live `review-deferred-until:` marker is in the future.

        The same last-write-wins walk as `_has_live_deferral_marker`, plus the
        maturity check `_prs_with_matured_deferral` applies: an unmatured
        marker means a usage limit is still in force, and a matured one belongs
        to the deferred sweep. An unreadable thread or marker counts as
        unexpired, so a read failure leaves the PR alone. The whole thread is
        read through `_issue_comments_scan`, as those two do: the newest marker
        may lie past the first 100 comments, and a scan that could not reach
        the last page also counts as unexpired.
        """
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                comments, complete = await self._issue_comments_scan(
                    repository, number, client
                )
        except Exception:  # noqa: BLE001
            return True
        if not complete:
            return True
        latest_iso = None
        for c in await self._swarm_authored(repository, number, comments):
            body = c.get("body", "") if isinstance(c, dict) else ""
            m = self._REVIEW_DEFERRED_RE.search(body)
            if m:
                latest_iso = m.group(1)
            elif _VANELLUS_COMMENT_MARKER in body:
                latest_iso = None
        if latest_iso is None:
            return False
        try:
            due_at = datetime.strptime(latest_iso, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc
            )
        except ValueError:
            return True
        return due_at > datetime.now(timezone.utc)

    async def _open_labelled_prs(self, repository: str, label: str) -> list[dict]:
        """Open, non-draft PRs in `repository` carrying `label` on the PR itself.

        Bound: this reads only the FIRST page of open pull requests (100, no
        pagination), and `resume_labelled_panels` examines at most
        `_STARTUP_PANEL_SWEEP_MAX` (20) labelled PRs in one sweep. A labelled
        PR beyond either limit is not recovered by this sweep; it waits for its
        next event (a push, a reopen, an admitted label add) or the review
        sweeps. Raises on an HTTP error so the caller leaves the repository
        alone.
        """
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{repository}/pulls",
                params={"state": "open", "per_page": 100},
                headers=self._github_headers(repository),
            )
            resp.raise_for_status()
            prs = resp.json() or []
        return [
            pr
            for pr in prs
            if isinstance(pr, dict)
            and not pr.get("draft")
            and _label_gate.carries_label(label, _label_names(pr))
        ]

    async def _panel_finished_for_pr(self, trigger: SwarmTrigger) -> bool | None:
        """Whether `trigger`'s head already has a finished panel; None if unreadable.

        The required lenses are the ones `select_panel` seats for the PR's
        changed files, which include every lens the approval tool requires
        (`_path_required_lenses`); a panel missing one of those is not
        finished. `_changed_files` reports a failed read as an empty list; the
        required set is then the approval tool's alone (the full panel when the
        read failed there too).
        """
        head = _normalise_full_sha(trigger.head_sha or "")
        if not head:
            return None
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                comments = await self._lens_scoped_comments(
                    trigger.repository, trigger.number, client
                )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                f"[{DAEMON_NAME}] startup panel sweep: could not read comments "
                f"on {trigger.repository}#{trigger.number} ({exc}) — leaving it "
                "alone"
            )
            return None
        # The lenses the approval tool requires at this head. An aggregation at
        # the head settles the panel only when every one of them was seated on
        # this PR at some point (it has a lens comment, or the aggregation names
        # it as not received, which the missing-lens sweep recovers). An
        # aggregation over a panel that never seated a required lens is not a
        # finished panel: the approval tool can never pass it.
        path_required = await self._path_required_lenses(trigger)
        if unseated_required_lenses(comments, head, path_required):
            return False
        # Nor is it finished while a required lens has no verdict at this head
        # and an earlier verdict the approval gate will not carry here.
        stranded = await self._stranded_carry_lenses(
            trigger, comments, head, path_required
        )
        if stranded is None:
            return None
        if stranded:
            return False
        if panel_finished_at_head(comments, head, set()):
            return True
        try:
            changed_files = await self._changed_files(trigger)
        except Exception as exc:  # noqa: BLE001
            log.warning(
                f"[{DAEMON_NAME}] startup panel sweep: could not read changed "
                f"files on {trigger.repository}#{trigger.number} ({exc}) — "
                "leaving it alone"
            )
            return None
        required = (
            {
                lens.lens
                for lens in select_panel(
                    gate_contributors=set(),
                    changed_files=changed_files,
                    max_panel=self.config.panel_max,
                    required_lenses=path_required,
                )
            }
            if changed_files
            else set()
        ) | set(path_required)
        return panel_finished_at_head(comments, head, required)

    # Red alerts about a stuck pull request carry a persisted dedupe key, so a
    # restart does not announce them again. The in-process flags stay as the
    # cheap first check; the notifier's journal is what survives a restart.

    @staticmethod
    def _red_key(kind: str, memo_key: str) -> str:
        return f"red:{kind}:{memo_key}"

    # A red key is cleared only when the condition is POSITIVELY resolved by a
    # complete, successful read. A PR that drops out of a scan because a read
    # failed, was cut off by a list limit or could not be classified is not
    # resolved: clearing its key would announce a still-stuck PR again. Each
    # scan marks its repository incomplete for its own alert kind, and
    # `_resolve_red_alerts` clears nothing for a repository so marked.

    def _scan_begin(self, kind: str, repository: str) -> None:
        marks = self.__dict__.setdefault("_red_scan_incomplete", {})
        marks.setdefault(kind, set()).discard(repository)

    def _scan_note_incomplete(self, kind: str, repository: str) -> None:
        marks = self.__dict__.setdefault("_red_scan_incomplete", {})
        marks.setdefault(kind, set()).add(repository)

    def _scan_complete(self, kind: str, repository: str) -> bool:
        marks = self.__dict__.get("_red_scan_incomplete", {})
        return repository not in marks.get(kind, ())

    def _scan_note_list(self, kind: str, repository: str) -> None:
        """Fold the open-PR list's own reliability into this scan's mark."""
        if repository in self.__dict__.get("_list_unreliable", ()):
            self._scan_note_incomplete(kind, repository)

    def _red_alert_due(self, kind: str, memo_key: str, flagged: bool) -> bool:
        """True when this red condition still has to be reported.

        With a journal-backed notifier the persisted key is the single source:
        the in-process flag never stands in for a delivery, so an alert the
        hourly cap dropped (key released) is due again on the next sweep. A
        stand-in notifier without a journal falls back to the flag.
        """
        if getattr(self.notifier, "is_dedupe_open", None) is None:
            return not flagged
        return not self._red_alert_open(kind, memo_key)

    def _red_alert_settled(self, kind: str, memo_key: str) -> bool:
        """After a send: True when the condition now counts as reported."""
        if getattr(self.notifier, "is_dedupe_open", None) is None:
            return True
        return self._red_alert_open(kind, memo_key)

    def _red_alert_open(self, kind: str, memo_key: str) -> bool:
        """True when this red condition was already reported (journaled)."""
        check = getattr(self.notifier, "is_dedupe_open", None)
        if check is None:
            return False
        try:
            return check(self._red_key(kind, memo_key)) is True
        except Exception:  # noqa: BLE001 - a broken check must not stop a sweep
            return False

    def _resolve_red_alerts(
        self,
        kind: str,
        repository: str,
        active: set[str],
        known: list[str],
        forget,
        keep_prefixes: tuple[str, ...] = (),
    ) -> None:
        """Re-arm red conditions of ``repository`` that no longer hold.

        ``active`` are the conditions still present after a successful scan,
        ``known`` the in-process flags, ``forget`` drops one. A journaled key
        whose condition is gone is cleared, so a recurrence reports again.
        Keys under ``keep_prefixes`` are conditions whose state could not be
        read this pass: they are neither raised nor cleared. Nothing is cleared
        for a repository whose scan was marked incomplete.
        """
        if not self._scan_complete(kind, repository):
            log.info(
                f"[{DAEMON_NAME}] {kind} scan of {repository} was incomplete; "
                "leaving its alert keys untouched"
            )
            return
        scope = f"{repository}#"
        stale = {k for k in known if k.startswith(scope) and k not in active}
        listing = getattr(self.notifier, "dedupe_keys_with_prefix", None)
        head = self._red_key(kind, "")
        try:
            if listing is not None:
                stale |= {
                    k[len(head):]
                    for k in listing(self._red_key(kind, scope))
                    if k[len(head):] not in active
                }
            stale = {k for k in stale if not k.startswith(keep_prefixes)} \
                if keep_prefixes else stale
            for memo_key in stale:
                forget(memo_key)
                self.notifier.clear_dedupe(self._red_key(kind, memo_key))
        except Exception as exc:  # noqa: BLE001 - fail-open like the sweeps
            log.warning(
                f"[{DAEMON_NAME}] could not re-arm resolved {kind} alerts "
                f"for {repository} ({exc})"
            )

    async def resume_stalled_reviews(self, repositories: list[str]) -> dict:
        """Re-dispatch open PRs whose review died without leaving any marker.

        The deferred sweep above only rescues PRs that got far enough to post a
        ``review-deferred-until:`` marker. A review that dies EARLIER leaves
        nothing behind — no marker, no formal review, no error anyone reads —
        and with auto-merge keyed on a formal approval the PR simply sits.

        Observed 2026-08-09 on ateles#408: Lanius omitted its verdict line, the
        retry ran while Neotoma writes were failing (neotoma#2141), and no
        verdict came back. Every check was green, the PR was mergeable, and it
        sat for two days with zero formal approvals until a human went looking.
        Nothing in the swarm was watching for "reviewed nothing, said nothing".

        Candidate = an open PR that is
          * older than ``stall_after_seconds`` (default 45m — comfortably past a
            normal panel run, so an in-flight review is never re-dispatched),
          * has NO formal review from anyone, and
          * has no unmatured deferral marker (that is the other sweep's job).

        Re-dispatch is idempotent by construction: ``_handle_pr`` re-runs the
        panel, and a panel that succeeds posts the formal review whose absence
        made the PR a candidate. So a recovered PR stops being a candidate; a PR
        that keeps failing is re-tried each pass and, after
        ``max_stall_retries``, escalated to the operator instead of looping
        forever — an agent that cannot review a given PR will not start being
        able to on the twentieth attempt, and silent infinite retry is how a
        real defect stays invisible.

        Fail-open and bounded, same discipline as the sibling sweeps: every
        failure path logs and continues; a broken sweep must never stop the loop.
        """
        await self._await_github_app_ready(repositories)
        summary = {"scanned": 0, "resumed": 0, "escalated": 0, "failed": 0}
        stall_after = int(os.environ.get("APIS_REVIEW_STALL_SECONDS", "2700"))
        max_retries = int(os.environ.get("APIS_REVIEW_STALL_MAX_RETRIES", "3"))
        now = datetime.now(timezone.utc)

        for repository in repositories:
            try:
                candidates = await self._prs_with_stalled_review(
                    repository, now, stall_after
                )
            except _SweepQuotaLow:
                self.log_quota_stop("stalled-review sweep")
                break
            except Exception as exc:
                log.warning(
                    f"[{DAEMON_NAME}] stalled-review sweep: could not scan "
                    f"{repository} ({exc}) — skipping"
                )
                continue

            summary["scanned"] += len(candidates)
            self._resolve_red_alerts(
                "stalled-review", repository,
                {f"{repository}#{int(pr.get('number'))}" for pr in candidates},
                list(self._stall_escalated),
                lambda k: self._stall_escalated.pop(k, None),
            )
            for pr in candidates:
                number = int(pr.get("number"))
                ref = f"{repository}#{number}"
                # Label gate (ateles#1269), checked BEFORE the retry budget: a
                # PR the gate keeps out has no review BECAUSE of the gate, so
                # it must neither be re-dispatched nor count toward the
                # stalled-review escalation that would page the operator.
                if not await self._label_gate_allows(
                    self._pr_trigger_from_api(repository, pr),
                    source="resume_stalled_reviews",
                ):
                    summary["label_gated"] = summary.get("label_gated", 0) + 1
                    continue
                # Held for checks (checked BEFORE the retry budget): a PR whose
                # panel is being held until its checks are green has no review
                # BECAUSE of the hold, so it must neither be re-dispatched nor
                # count toward the stalled-review escalation that would page the
                # operator about a "failing review agent".
                if await self._hold_panel_until_checks_green(
                    self._pr_trigger_from_api(repository, pr),
                    source="resume_stalled_reviews",
                ):
                    summary["held_for_checks"] = summary.get("held_for_checks", 0) + 1
                    continue
                attempts = self._stall_retries.get(ref, 0)

                if attempts >= max_retries:
                    # Stop and tell the operator. Repeating a failing review
                    # forever burns agent budget and buries the cause.
                    if self._red_alert_due(
                        "stalled-review", ref, bool(self._stall_escalated.get(ref))
                    ):
                        log.error(
                            f"[{DAEMON_NAME}] stalled-review sweep: {ref} still has "
                            f"no formal review after {attempts} re-dispatches — "
                            "not retrying. Operator attention needed."
                        )
                        self.notifier.send(
                            f"🔴 {ref} has no formal review after {attempts} "
                            "automatic re-dispatches. The review agent is failing "
                            "on this PR — check the apis log for why. Merge is "
                            "blocked until a review lands.",
                            priority=Priority.BLOCKER,
                            dedupe_key=self._red_key("stalled-review", ref),
                        )
                        if self._red_alert_settled("stalled-review", ref):
                            self._stall_escalated[ref] = True
                            summary["escalated"] += 1
                    continue

                log.warning(
                    f"[{DAEMON_NAME}] stalled-review sweep: {ref} has no formal "
                    f"review and no pending deferral — re-dispatching "
                    f"(attempt {attempts + 1}/{max_retries})"
                )
                self._stall_retries[ref] = attempts + 1
                try:
                    trigger = SwarmTrigger(
                        kind="pr_synchronize",
                        repository=repository,
                        number=number,
                        title=pr.get("title", ""),
                        body=pr.get("body") or "",
                        author=(pr.get("user") or {}).get("login", ""),
                        html_url=pr.get("html_url", ""),
                        delivery_id=f"stall-resume-{number}-{attempts + 1}",
                        action="synchronize",
                        head_ref=(pr.get("head") or {}).get("ref", ""),
                        base_ref=(pr.get("base") or {}).get("ref", ""),
                        head_sha=(pr.get("head") or {}).get("sha", ""),
                        labels=_label_names(pr),
                    )
                    await self._handle_pr(trigger)
                    summary["resumed"] += 1
                except Exception as exc:
                    summary["failed"] += 1
                    log.error(
                        f"[{DAEMON_NAME}] stalled-review sweep: {ref} re-dispatch "
                        f"failed ({exc})",
                        exc_info=True,
                    )
        if summary["scanned"]:
            log.info(f"[{DAEMON_NAME}] stalled-review sweep: {summary}")
        return summary

    async def resume_unactioned_revisions(self, repositories: list[str]) -> dict:
        """Re-arm a PR whose CHANGES_REQUESTED feedback was addressed by a push.

        ateles#511, task ``ent_4f11684cbf315fcd03900b10``. The fourth recovery
        sweep, and the first that carries a PR PAST a verdict rather than toward
        one. Measured 2026-08-31: 23 of 47 open ateles PRs sit at
        CHANGES_REQUESTED, median 33 days, oldest 67. Over half the queue was
        reviewed successfully, received actionable feedback, and then nothing
        consumed it.

        Why the existing sweeps cannot see this state:
          * ``resume_stalled_reviews`` requires ZERO reviews — these have one.
          * ``resume_deferred_reviews`` needs a marker that was never written.
          * ``resume_missing_lens_reviews`` needs a clear aggregation naming an
            absent lens — here the aggregation is present and blocking.

        Candidate = open PR, standing CHANGES_REQUESTED, head commit NEWER than
        that review, revision settled for ``APIS_REVISION_STALE_SECONDS``.
        Re-dispatch hands the outstanding review body to Cicada via
        ``run_skill("cicada", ...)`` — deliberately NOT ``_handle_pr``. #511
        rules the re-panel out: the PR already has a verdict carrying actionable
        findings, so what is missing is someone acting on them rather than
        another opinion, and re-paneling would spend a full panel run per stuck
        PR across a 23-PR backlog. Cicada's push then re-runs the panel through
        the normal ``pr_synchronize`` path, so the PR leaves this candidate set
        either way (a fresh review is newer than the push).

        Bounded and escalate-once, mirroring ``resume_stalled_reviews``: a PR
        the panel cannot get through will not start working on the twentieth
        attempt, and silent infinite retry is how a real defect stays invisible.
        Fail-open throughout — a broken sweep must never stop the loop.
        """
        await self._await_github_app_ready(repositories)
        summary = {"scanned": 0, "resumed": 0, "escalated": 0, "failed": 0}
        stale_after = int(os.environ.get("APIS_REVISION_STALE_SECONDS", "2700"))
        max_retries = int(os.environ.get("APIS_REVISION_MAX_RETRIES", "3"))
        now = datetime.now(timezone.utc)

        for repository in repositories:
            try:
                candidates = await self._prs_with_unactioned_revisions(
                    repository, now, stale_after
                )
            except _SweepQuotaLow:
                self.log_quota_stop("revision sweep")
                break
            except Exception as exc:
                log.warning(
                    f"[{DAEMON_NAME}] revision sweep: could not scan "
                    f"{repository} ({exc}) — skipping"
                )
                continue

            summary["scanned"] += len(candidates)
            self._resolve_red_alerts(
                "revision", repository,
                {
                    f"{repository}#{int(pr.get('number'))}"
                    f"@{((pr.get('head') or {}).get('sha')) or ''}"
                    for pr in candidates
                },
                list(self._revision_escalated),
                lambda k: self._revision_escalated.pop(k, None),
            )
            for pr in candidates:
                number = int(pr.get("number"))
                ref = f"{repository}#{number}"
                # Label gate (ateles#1269): dispatching Cicada to revise a PR
                # is automatic software work, the thing bootstrap mode keeps
                # to the canary lane. Checked before the retry budget so a
                # gated PR never escalates as "stuck".
                if not await self._label_gate_allows(
                    self._pr_trigger_from_api(repository, pr),
                    source="resume_unactioned_revisions",
                ):
                    summary["label_gated"] = summary.get("label_gated", 0) + 1
                    continue
                # Keyed by head SHA, not by ref: a NEW push is a new attempt and
                # must reset the budget. Keying by ref alone would let three
                # failures on one revision permanently suppress every later
                # revision of the same PR — the PR would be silently dead while
                # its author kept pushing fixes nobody ever reviewed.
                head_sha = ((pr.get("head") or {}).get("sha")) or ""
                key = f"{ref}@{head_sha}"
                attempts = self._revision_retries.get(key, 0)

                if attempts >= max_retries:
                    if self._red_alert_due(
                        "revision", key, bool(self._revision_escalated.get(key))
                    ):
                        log.error(
                            f"[{DAEMON_NAME}] revision sweep: {ref} still blocked "
                            f"after {attempts} re-dispatches against {head_sha[:8]} "
                            "— not retrying. Operator attention needed."
                        )
                        self.notifier.send(
                            f"🔴 {ref}: the author pushed a revision answering the "
                            f"requested changes, but {attempts} automatic "
                            "re-reviews failed to produce a verdict. The PR is "
                            "stuck at CHANGES_REQUESTED with its feedback already "
                            "addressed — check the apis log for why the panel "
                            "cannot complete.",
                            priority=Priority.BLOCKER,
                            handler=DAEMON_NAME,
                            dedupe_key=self._red_key("revision", key),
                        )
                        if self._red_alert_settled("revision", key):
                            self._revision_escalated[key] = True
                            summary["escalated"] += 1
                    continue

                log.warning(
                    f"[{DAEMON_NAME}] revision sweep: {ref} has CHANGES_REQUESTED "
                    f"from {pr.get('_blocking_review_at')} and a revision pushed "
                    f"at {pr.get('_revision_pushed_at')} that nothing re-reviewed "
                    f"— re-arming (attempt {attempts + 1}/{max_retries})"
                )
                self._revision_retries[key] = attempts + 1
                try:
                    trigger = SwarmTrigger(
                        kind="pr_synchronize",
                        repository=repository,
                        number=number,
                        title=pr.get("title", ""),
                        body=pr.get("body") or "",
                        author=(pr.get("user") or {}).get("login", ""),
                        html_url=pr.get("html_url", ""),
                        delivery_id=(
                            f"revision-resume-{number}-{head_sha[:8]}-{attempts + 1}"
                        ),
                        action="synchronize",
                        head_ref=(pr.get("head") or {}).get("ref", ""),
                        base_ref=(pr.get("base") or {}).get("ref", ""),
                        head_sha=(pr.get("head") or {}).get("sha", ""),
                    )
                    # Re-dispatch CICADA against the outstanding feedback — NOT
                    # `_handle_pr`. #511 rules the re-panel out explicitly
                    # ("do not call _handle_pr or re-panel", and re-paneling CR
                    # PRs is listed as out of scope): the PR already HAS a
                    # verdict with actionable findings, so what is missing is
                    # someone acting on them, not another opinion. Re-paneling
                    # would also spend a full panel run per stuck PR across a
                    # 23-PR backlog.
                    # A repair of findings a lens already wrote: mid tier. The
                    # blocking finding is this dispatch's INPUT, not an
                    # escalation signal (that would pin every repair to top);
                    # a failed earlier attempt — a prior sweep retry or a
                    # recorded fix round — is.
                    prior_fix_rounds = await self._fix_round_count(trigger)
                    blocking_review = pr.get("_blocking_review_body") or ""
                    route, route_facts = self._fix_round_route(trigger)
                    if route == "hold":
                        self._hold_fix_round(
                            trigger, "resumed fix", attempts + 1, route_facts
                        )
                        raise RuntimeError(f"fix round held: {route_facts}")
                    if route == "fly":
                        # A Fly correction is a fix round like the review and
                        # CI routes': bounded by the same limit, and recorded
                        # only once its filing is confirmed.
                        if prior_fix_rounds >= self.config.max_fix_rounds:
                            head = _normalise_full_sha(head_sha) or head_sha
                            self.notifier.send(
                                f"PR {ref}: {self.config.max_fix_rounds} "
                                "auto-fix rounds did not clear review. "
                                "Escalating — needs your attention. "
                                f"{trigger.html_url} Merge held.",
                                priority=Priority.OPERATOR_DECISION,
                                handler=DAEMON_NAME,
                                dedupe_key=f"fix-exhausted:{ref}:{head}",
                            )
                            summary["fix_rounds_exhausted"] = (
                                summary.get("fix_rounds_exhausted", 0) + 1
                            )
                            continue
                        this_round = prior_fix_rounds + 1
                        if not await self._file_fly_correction(
                            trigger, kind="resumed fix", round_n=this_round,
                            body=blocking_review, facts=route_facts,
                        ):
                            raise RuntimeError("Fly correction was not filed")
                        await self._record_fix_round(trigger, this_round)
                        summary["resumed"] += 1
                        continue
                    result = await run_skill(
                        "cicada",
                        self._cicada_fix_prompt(
                            trigger,
                            self._parent_issue_number(
                                pr.get("body") or "", repository
                            ),
                            attempts + 1,
                            blocking_review,
                        ),
                        github_token=_token_for_agent_on_repo("cicada", repository),
                        include_github_contract=True,
                        notifier=self.notifier,
                        # Same classifier as the fix-round path, fed by what
                        # the outstanding review actually contains: a repair
                        # of a security finding is a `security_fix` (top).
                        action_class=model_tiering.repair_action_class(
                            await self._standing_blocking_lenses(
                                trigger, blocking_review
                            )
                        ),
                        escalation_signals=await self._tier_signals(
                            trigger,
                            prior_attempt_failed=attempts > 0 or prior_fix_rounds > 0,
                        ),
                        # A resumed fix round: commits as the agent, unsigned.
                        agent_git_identity=True,
                        task_free=True,  # an issue/PR dispatch, not a Neotoma task
                    )
                    if not result.ok:
                        raise RuntimeError(
                            f"cicada re-dispatch did not complete: "
                            f"{result.error or 'no reason given'}"
                        )
                    summary["resumed"] += 1
                except Exception as exc:
                    summary["failed"] += 1
                    log.error(
                        f"[{DAEMON_NAME}] revision sweep: {ref} re-dispatch failed "
                        f"({exc})",
                        exc_info=True,
                    )
        if summary["scanned"]:
            log.info(f"[{DAEMON_NAME}] revision sweep: {summary}")
        return summary

    async def report_pr_review_queue(self, repositories: list[str]) -> dict:
        """Surface APPROVED-unmerged PRs before they rot into a conflict.

        ateles#565. Three of the four APPROVED PRs found on 2026-08-31 had gone
        CLEAN → DIRTY purely through elapsed time (33, 47 and 53 days). Nothing
        in the swarm was watching, because an APPROVED PR *presents as done* —
        unlike CHANGES_REQUESTED, which at least presents as needing work. The
        only reason those four were found at all was an ad-hoc query.

        This sweep does NOT merge. Merging stays an operator act (see
        ``_merge_pr``'s two flag-gated callers); an approved PR going stale is
        reported, never landed. What it does is make the state visible and
        distinguish, durably, WHY a given approved PR is still open:

          ``clean``    → mergeable now; merge is the only remaining step
          ``dirty``    → already rotted; needs a rebase before it can merge
          ``blocked``  → a required check or branch protection is holding it
          ``behind``   → base moved; needs an update but no conflict yet
          ``unstable`` → non-required check failing
          ``unknown``  → GitHub had not finished computing mergeability

        Escalation is tiered so the report stays worth reading. A PR that just
        got approved is INFO. One that has been approved past
        ``APIS_APPROVED_STALE_DAYS`` (default 3) while still CLEAN is the
        actionable case — mergeable, nobody merging it, and every day it waits
        is a day it can rot — so it pages at BLOCKER. One already DIRTY pages at
        BLOCKER too, but says rebase rather than merge, because merge is no
        longer available to the operator without one.

        Escalate-once per (PR, state): a PR that is re-reported every ten
        minutes trains the operator to ignore the channel, which is the failure
        this sweep exists to fix. The state is part of the key so a CLEAN PR
        that later rots to DIRTY does page again — that transition is exactly
        the moment the operator's available action changed.

        Fail-open: a broken report must never stop the loop.
        """
        await self._await_github_app_ready(repositories)
        stale_days = int(os.environ.get("APIS_APPROVED_STALE_DAYS", "3"))
        report: dict = {
            "scanned": 0,
            "approved_unmerged": 0,
            "stale": 0,
            "rotted": 0,
            # ateles#599/#607: PRs no panel ever reviewed. Counted separately
            # from approved_unmerged on purpose — conflating "nobody objected"
            # with "someone approved" is the whole hazard.
            "unreviewed": 0,
            "escalated": 0,
            "prs": [],
        }
        now = datetime.now(timezone.utc)

        for repository in repositories:
            try:
                candidates = await self._approved_unmerged_prs(repository, now)
            except _SweepQuotaLow:
                self.log_quota_stop("approved-unmerged report")
                break
            except Exception as exc:
                log.warning(
                    f"[{DAEMON_NAME}] approved-unmerged report: could not scan "
                    f"{repository} ({exc}) — skipping"
                )
                continue

            report["scanned"] += 1
            active_alerts: set[str] = set()
            unreadable_refs: list[str] = []
            for pr in candidates:
                number = int(pr.get("number"))
                ref = f"{repository}#{number}"

                # Unreviewed is its own state, reported before the approved
                # branch so it can never be mistaken for one. Absence of a
                # blocking finding is NOT approval — nobody looked.
                if pr.get("_unreviewed"):
                    report["unreviewed"] += 1
                    report["prs"].append(
                        {
                            "ref": ref,
                            "number": number,
                            "repository": repository,
                            "title": pr.get("title", ""),
                            "html_url": pr.get("html_url", ""),
                            "approved_unmerged_age_days": 0,
                            "mergeable_state": "n/a",
                            "unreviewed": True,
                            "rotted": False,
                            "stale": False,
                            "blocker": "never_reviewed",
                        }
                    )
                    notify_key = f"{ref}:unreviewed"
                    active_alerts.add(notify_key)
                    if self._red_alert_due(
                        "approved", notify_key,
                        bool(self._approved_escalated.get(notify_key)),
                    ):
                        self.notifier.send(
                            f"🔴 {ref} has NO FORMAL REVIEW and an empty "
                            "reviewDecision. That is an absence of evidence, "
                            "not evidence of cleanliness: this PR presents as "
                            "the safest in the queue to anything that checks "
                            "for blocking findings, while being the least "
                            "verified. Two known causes, both observed on "
                            "2026-08-31 — (a) the body names no parent issue "
                            "with a closes/fixes/resolves keyword, so gate "
                            "inheritance blocks and no panel seats (#599, "
                            "#607); (b) a lens posted [BLOCKING] findings as a "
                            "plain PR comment, which never becomes a formal "
                            "review (#596, #602). Read the PR's actual "
                            f"comments before trusting it. {pr.get('html_url', '')}",
                            priority=Priority.BLOCKER,
                            handler=DAEMON_NAME,
                            dedupe_key=self._red_key("approved", notify_key),
                        )
                        if self._red_alert_settled("approved", notify_key):
                            self._approved_escalated[notify_key] = True
                            report["escalated"] += 1
                    continue

                age = int(pr.get("_approved_age_days") or 0)
                state = str(pr.get("_mergeable_state") or "unknown")
                rotted = state in ("dirty", "blocked")
                stale = age >= stale_days

                entry = {
                    "ref": ref,
                    "number": number,
                    "repository": repository,
                    "title": pr.get("title", ""),
                    "html_url": pr.get("html_url", ""),
                    "approved_at": pr.get("_approved_at"),
                    "approved_unmerged_age_days": age,
                    "mergeable_state": state,
                    "rotted": rotted,
                    "stale": stale,
                    # The operator-facing verdict: what THEY would have to do.
                    "blocker": (
                        "rebase_required"
                        if state == "dirty"
                        else "checks_or_protection"
                        if state == "blocked"
                        else "merge_pending_operator"
                        if state == "clean"
                        else "mergeability_unknown"
                    ),
                }
                report["prs"].append(entry)
                report["approved_unmerged"] += 1
                if stale:
                    report["stale"] += 1
                if rotted:
                    report["rotted"] += 1

                if state == "unknown":
                    # GitHub had not computed mergeability, or the detail read
                    # failed. That is no new condition: do not raise one, and do
                    # not clear what was already reported for this PR. Checked
                    # before the age test: a young PR already reported as
                    # conflicting is just as unknown this pass.
                    unreadable_refs.append(f"{ref}:")
                    continue
                if not (stale or rotted):
                    continue
                notify_key = f"{ref}:{state}"
                active_alerts.add(notify_key)
                if not self._red_alert_due(
                    "approved", notify_key,
                    bool(self._approved_escalated.get(notify_key)),
                ):
                    continue
                if state == "dirty":
                    message = (
                        f"🔴 {ref} was APPROVED {age}d ago and has since rotted to "
                        "CONFLICTING — it can no longer be merged without a rebase. "
                        f"{pr.get('html_url', '')}"
                    )
                elif state == "blocked":
                    message = (
                        f"🔴 {ref} has been APPROVED {age}d and is blocked by a "
                        "required check or branch protection — approval alone will "
                        f"not land it. {pr.get('html_url', '')}"
                    )
                else:
                    message = (
                        f"🔴 {ref} has been APPROVED and mergeable ({state}) for "
                        f"{age}d with nothing merging it. Merge is the only "
                        "remaining step and it needs you — every further day is a "
                        f"day it can rot into a conflict. {pr.get('html_url', '')}"
                    )
                self.notifier.send(
                    message,
                    priority=Priority.BLOCKER,
                    handler=DAEMON_NAME,
                    dedupe_key=self._red_key("approved", notify_key),
                )
                if self._red_alert_settled("approved", notify_key):
                    self._approved_escalated[notify_key] = True
                    report["escalated"] += 1
            # A PR that merged, closed, left the stale/rotted states, or changed
            # state no longer holds its old alert; a recurrence reports again.
            # A scan with a failed per-PR read is not evidence of resolution.
            self._resolve_red_alerts(
                "approved", repository, active_alerts,
                list(self._approved_escalated),
                lambda k: self._approved_escalated.pop(k, None),
                keep_prefixes=tuple(unreadable_refs),
            )

        if report["approved_unmerged"]:
            log.info(
                f"[{DAEMON_NAME}] approved-unmerged report: "
                f"{report['approved_unmerged']} approved and unmerged "
                f"({report['stale']} stale, {report['rotted']} rotted)"
            )
        return report

    async def _has_live_deferral_marker(
        self, client: httpx.AsyncClient, repository: str, number: int
    ) -> bool:
        """True if `number`'s issue-comment thread ends on an unmatured
        `review-deferred-until:` marker (no verdict or newer marker since).

        Shares the walk-comments-in-order logic `_prs_with_matured_deferral`
        uses to find matured deferrals, but only cares whether a LIVE deferral
        marker exists at all — maturity is irrelevant here, since the deferred
        sweep (`_prs_with_matured_deferral` / `resume_deferred_reviews`) already
        owns re-dispatching once it matures. This just needs to say "hands off,
        someone else's sweep is watching this one."
        """
        try:
            # Every page: the newest marker may lie past the first 100.
            raw, complete = await self._issue_comments_scan(
                repository, number, client
            )
        except Exception:
            # Cannot tell → assume a marker might be live so we don't double-
            # dispatch. Same "false negative costs a delay" bias as the caller.
            # An unreadable thread is not a resolved stall either.
            self._scan_note_incomplete("stalled-review", repository)
            return True
        if not complete:
            self._scan_note_incomplete("stalled-review", repository)
            return True
        latest_iso = None
        # ateles#430 audit: this scan is CORRECT and must stay last-write-wins.
        # GitHub returns issue comments oldest-first, so the final assignment is
        # the newest marker. Do NOT "optimise" this into an early return on the
        # first match — that is exactly the bug #430 fixed at the two sites that
        # did so. The ordering assumption is the same; the traversal is not.
        for c in await self._swarm_authored(repository, number, raw):
            body = c.get("body", "")
            m = self._REVIEW_DEFERRED_RE.search(body)
            if m:
                latest_iso = m.group(1)
            elif _VANELLUS_COMMENT_MARKER in body:
                latest_iso = None
        return latest_iso is not None

    async def _redispatch_missing_lens(
        self, repository: str, pr: dict, lens_name: str
    ) -> None:
        """Run ONE panel lens against the PR's current head and post its verdict.

        ateles#431. Deliberately not ``_handle_pr``: re-running the whole panel
        re-derives verdicts that already landed, costs four agent runs to obtain
        one, and (before #430) could republish a stale aggregation over a
        current one.

        Raises on failure so the caller counts it and the bounded retry applies.
        """
        lens = lens_by_name(lens_name)
        if lens is None:
            raise ValueError(
                f"no panel lens named '{lens_name}' — refusing to guess a "
                "dispatch target"
            )

        number = int(pr.get("number"))
        trigger = SwarmTrigger(
            kind="pr_synchronize",
            repository=repository,
            number=number,
            title=pr.get("title", ""),
            body=pr.get("body") or "",
            author=(pr.get("user") or {}).get("login", ""),
            html_url=pr.get("html_url", ""),
            delivery_id=f"missing-lens-{lens_name}-{number}",
            action="synchronize",
            head_ref=(pr.get("head") or {}).get("ref", ""),
            base_ref=(pr.get("base") or {}).get("ref", ""),
            head_sha=(pr.get("head") or {}).get("sha", ""),
        )
        if await self._hold_panel_until_checks_green(
            trigger, source="redispatch_missing_lens"
        ):
            return
        reviewed_head = _normalise_full_sha(trigger.head_sha or "")
        if not reviewed_head:
            raise RuntimeError(
                f"refusing to re-dispatch lens '{lens_name}' without a "
                "verified full PR head SHA"
            )

        # The qa lens authors and runs an eval, so it needs a writable checkout;
        # every other lens is diff-only. Same treatment as the panel loop.
        worktree: str | None = None
        if lens.agent == "phoenicurus":
            worktree = await prepare_pr_worktree(repository, number, lens.agent)
        # Same reading list the panel loop keys to the PR's paths (fail-open:
        # a fetch failure yields [] and the lens gets the kernel only).
        changed_files = await self._changed_files(trigger)
        # A gate owner re-run here gets the same `correct` deny the panel
        # gives it (Falco's second security run, non-blocking finding, PR
        # #1181: this entry point passed none). Read only when the lens owns a
        # pre-impl gate; an unreadable or absent parent denies.
        live_gates = (
            await self._live_gate_status(
                repository, self._parent_issue_number(trigger.body, repository)
            )
            if lens.gate in PRE_IMPL_GATES
            else {}
        )
        review_signals = await self._review_signals(
            trigger, changed_files=changed_files
        )
        return_only = _lens_return_only_on_fly(lens)
        try:
            result = await run_skill(
                lens.agent,
                self._panelist_prompt(
                    trigger,
                    lens,
                    "",
                    None,
                    has_worktree=bool(worktree),
                    changed_files=changed_files,
                    read_only=return_only,
                ),
                # Read-only on Fly: a lens reviews and never delivers.
                github_read_only=True,
                action_class=model_tiering.lens_review_class(lens.lens),
                escalation_signals=review_signals,
                github_token=_token_for_agent_on_repo(lens.agent, repository),
                include_github_contract=True,
                notifier=self.notifier,
                cwd=worktree,
                preferred_provider=resolve_lens_provider(
                    lens, available_providers=await usable_providers_async()
                ),
                owns_pending_gate=gate_owner_tool_deny(lens.gate, live_gates),
                # Every seated lens is denied `correct`, not only a gate
                # owner (dispatcher security run at e874537f, BLOCKING).
                seated_reviewer=True,
                # The PR's repository: a Fly job's read-only GitHub token is
                # scoped to it, and is refused without one.
                repository=repository,
                task_free=True,  # an issue/PR dispatch, not a Neotoma task
            )
        finally:
            await cleanup_pr_worktree(worktree)

        if return_only:
            result, _ = unwrap_returned_review(
                result, lens.agent, lens.lens, reviewed_head
            )
        if not result.ok:
            raise RuntimeError(
                f"lens '{lens_name}' run failed: "
                f"{result.error or f'rc={result.returncode}'}"
            )

        # Persist THEN post, exactly as the primary panel loop pairs them.
        # Omitting the persist (arch lens, #447) left a re-dispatched verdict
        # visible on GitHub but absent from Neotoma — so the recovered review
        # existed for the aggregation and not for the durable record, which is a
        # quieter version of the same "produced a result nothing consumes"
        # failure this sweep exists to fix.
        captured = [(lens.lens, result.stdout)]
        agents_by_lens = {lens.lens: lens.agent}
        await self._persist_panel_reviews(
            trigger,
            captured,
            agents_by_lens,
            reviewed_head=reviewed_head,
        )
        await self._post_missing_panel_comments(
            trigger,
            captured,
            agents_by_lens,
            reviewed_head=reviewed_head,
            remote_lenses=frozenset({lens.lens}) if return_only else frozenset(),
        )

    async def _redispatch_lenses_bounded(
        self,
        repository: str,
        pr: dict,
        lenses: list[str],
        summary: dict,
        max_retries: int,
        *,
        sweep: str,
    ) -> None:
        """Re-dispatch each of *lenses* alone, under the per-PR, per-lens retry
        limit the missing-lens sweep keeps (`APIS_MISSING_LENS_MAX_RETRIES`):
        past the limit the lens is escalated once and never retried. Shared by
        every sweep that re-runs single lenses, so one count bounds them all."""
        ref = f"{repository}#{int(pr.get('number'))}"
        escalated = self._missing_lens_escalated.setdefault(ref, set())
        per_lens = self._missing_lens_retries.setdefault(ref, {})
        for key in ("resumed", "escalated", "failed"):
            summary.setdefault(key, 0)

        for lens in lenses:
            if lens in escalated:
                continue
            attempts = per_lens.get(lens, 0)

            if attempts >= max_retries:
                log.error(
                    f"[{DAEMON_NAME}] {sweep}: {ref} lens "
                    f"'{lens}' still produced no verdict after "
                    f"{attempts} re-dispatches — not retrying."
                )
                self.notifier.send(
                    f"🔴 {ref}: the '{lens}' lens has produced no verdict "
                    f"after {attempts} automatic re-dispatches. The panel "
                    "is otherwise clear (Blocking: 0), so merge is held "
                    "only on this. A green CI gate is NOT a substitute — "
                    "the lens verdict is still required.",
                    priority=Priority.BLOCKER,
                )
                escalated.add(lens)
                summary["escalated"] += 1
                continue

            log.warning(
                f"[{DAEMON_NAME}] {sweep}: {ref} lens '{lens}' has no verdict "
                "at the current head the approval gate will accept — "
                f"re-dispatching it (attempt {attempts + 1}/{max_retries})"
            )
            per_lens[lens] = attempts + 1
            try:
                await self._redispatch_missing_lens(repository, pr, lens)
                summary["resumed"] += 1
            except Exception as exc:
                summary["failed"] += 1
                log.error(
                    f"[{DAEMON_NAME}] {sweep}: {ref} lens "
                    f"'{lens}' re-dispatch failed ({exc})",
                    exc_info=True,
                )

    async def resume_missing_lens_reviews(self, repositories: list[str]) -> dict:
        """Re-dispatch a lens that never answered on an otherwise-clear panel.

        ateles#431. The third recovery sweep, targeting a state the other two
        cannot see: the panel RAN, Vanellus aggregated ``Blocking: 0``, and merge
        is withheld solely because a declared lens produced no verdict.

        Observed on neotoma#2153 (2026-08-19): pm APPROVE, arch SIGNED_OFF, ux
        COMMENT, security NOT RECEIVED. The hold is correct — a green
        ``security_gates`` CI check is an automated gate, not the security
        lens's judgement, and absence must never be read as clear. But nothing
        re-ran the absent lens, so a content-clear PR sat with no mechanism
        watching it:

          * ``lenses_missing_comments`` reposts a CAPTURED verdict whose comment
            failed to land; there is nothing to repost when none was produced.
          * ``resume_stalled_reviews`` requires ZERO reviews — #2153 had four.
          * ``resume_deferred_reviews`` needs a marker the missing lens never
            wrote.
          * an author push is no help: the code is already clear.

        Re-dispatches ONLY the missing lens, never ``_handle_pr``. Re-running the
        whole panel would re-derive verdicts that already landed and, before
        #430, could republish a stale aggregation.

        Bounded and escalate-once, mirroring ``resume_stalled_reviews``: a lens
        that cannot run will not start working on the twentieth attempt, and
        silent infinite retry is how a real defect stays invisible. Fail-open
        throughout — a broken sweep must never stop the loop.
        """
        await self._await_github_app_ready(repositories)
        summary = {"scanned": 0, "resumed": 0, "escalated": 0, "failed": 0}
        max_retries = int(os.environ.get("APIS_MISSING_LENS_MAX_RETRIES", "3"))

        for repository in repositories:
            try:
                candidates = await self._prs_with_missing_lens(repository)
            except _SweepQuotaLow:
                self.log_quota_stop("missing-lens sweep")
                break
            except Exception as exc:
                log.warning(
                    f"[{DAEMON_NAME}] missing-lens sweep: could not scan "
                    f"{repository} ({exc}) — skipping"
                )
                continue

            for pr, lenses in candidates:
                number = int(pr.get("number"))
                ref = f"{repository}#{number}"
                # Label gate (ateles#1269): re-dispatching a lens is an
                # automatic review run; a gated PR gets none, and never
                # escalates as a lens that "produced no verdict".
                if not await self._label_gate_allows(
                    self._pr_trigger_from_api(repository, pr),
                    source="resume_missing_lens_reviews",
                ):
                    summary["label_gated"] = summary.get("label_gated", 0) + 1
                    continue
                # Held for checks, before any retry is counted: re-seating a
                # lens on a head whose checks are not green is the same wasted
                # work the panel hold prevents, and the missing verdict is not
                # the lens failing.
                if await self._hold_panel_until_checks_green(
                    self._pr_trigger_from_api(repository, pr),
                    source="resume_missing_lens_reviews",
                ):
                    summary["held_for_checks"] = summary.get("held_for_checks", 0) + 1
                    continue
                summary["scanned"] += len(lenses)
                await self._redispatch_lenses_bounded(
                    repository, pr, lenses, summary, max_retries,
                    sweep="missing-lens sweep",
                )
        return summary

    async def _prs_with_missing_lens(
        self, repository: str
    ) -> list[tuple[dict, list[str]]]:
        """Open PRs whose LATEST aggregation is clear but names an absent lens,
        or is clear at the current head while a lens the approval tool requires
        (`_path_required_lenses`) was never seated on the PR.

        Reads the newest aggregation via ``latest_aggregation_comment`` over the
        fully-paged comment list (#430) — reading the oldest would resurrect a
        long-settled hold and re-dispatch a lens that has since reported.
        """
        out: list[tuple[dict, list[str]]] = []
        async with httpx.AsyncClient(timeout=30) as client:
            for pr in await self._list_open_prs(
                client,
                repository,
                source="resume_missing_lens_reviews",
                per_page=50,
            ):
                if pr.get("draft"):
                    continue
                number = int(pr.get("number"))
                try:
                    comments = await self._lens_scoped_comments(
                        repository, number, client
                    )
                except Exception as exc:
                    log.warning(
                        f"[{DAEMON_NAME}] missing-lens sweep: could not read "
                        f"comments on {repository}#{number} ({exc}) — skipping"
                    )
                    continue
                latest = latest_aggregation_comment(comments)
                if not latest:
                    continue
                body = latest.get("body") or ""
                lenses = (
                    parse_not_received_lenses(body)
                    if is_missing_lens_candidate(body)
                    else []
                )
                # A clear aggregation at the current head over a panel that
                # never seated a lens the approval tool requires (one chosen
                # without the scope file) is the same hold with no NOT RECEIVED
                # line to say so: re-run each such lens too.
                head = _normalise_full_sha(str((pr.get("head") or {}).get("sha") or ""))
                if (
                    head
                    and parse_blocking_count(body) == 0
                    and parse_aggregation_marker(body).get("commit") == head
                ):
                    required = await self._path_required_lenses(
                        self._pr_trigger_from_api(repository, pr)
                    )
                    for lens in unseated_required_lenses(comments, head, required):
                        if lens not in lenses:
                            lenses.append(lens)
                    # A lens seated at an earlier head whose verdict the
                    # approval gate will not carry to this one is the same hold:
                    # no verdict for it will arrive at this head on its own.
                    stranded = await self._stranded_carry_lenses(
                        self._pr_trigger_from_api(repository, pr),
                        comments, head, required,
                    )
                    for lens in stranded or []:
                        if lens not in lenses:
                            lenses.append(lens)
                if lenses:
                    out.append((pr, lenses))
        return out

    async def _prs_with_stalled_review(
        self, repository: str, now: datetime, stall_after_seconds: int
    ) -> list[dict]:
        """Open PRs older than the stall window with no formal review at all.

        Deliberately conservative — a PR is only a candidate when ALL hold:
          * updated_at is older than the stall window (an in-flight panel must
            never be re-dispatched on top of itself);
          * zero reviews of any state (a REQUEST_CHANGES is a working pipeline,
            not a stall — the ball is with the author);
          * no live `review-deferred-until:` marker (the deferred sweep owns
            those — re-dispatching here too would double-handle the same PR).
        """
        out: list[dict] = []
        self._scan_begin("stalled-review", repository)
        list_url = f"https://api.github.com/repos/{repository}/pulls"
        async with httpx.AsyncClient(timeout=30) as client:
            listed = await self._list_open_prs(
                client, repository, source="resume_stalled_reviews"
            )
            self._scan_note_list("stalled-review", repository)
            for pr in listed:
                try:
                    updated = datetime.fromisoformat(
                        str(pr.get("updated_at", "")).replace("Z", "+00:00")
                    )
                except ValueError:
                    self._scan_note_incomplete("stalled-review", repository)
                    continue
                if (now - updated).total_seconds() < stall_after_seconds:
                    continue
                if pr.get("draft"):
                    continue
                number = pr.get("number")
                try:
                    rv = await client.get(
                        f"{list_url}/{number}/reviews",
                        headers=self._github_headers(repository),
                    )
                    rv.raise_for_status()
                    if rv.json():
                        # Any formal review means the pipeline reached a verdict.
                        continue
                except Exception:
                    # Cannot tell → do not re-dispatch. A false negative costs a
                    # delay; a false positive re-runs a panel that may be fine.
                    # Nor is it evidence the stall resolved.
                    self._scan_note_incomplete("stalled-review", repository)
                    continue
                if await self._has_live_deferral_marker(client, repository, number):
                    # The deferred sweep already owns this PR; re-dispatching
                    # here too would double-handle it (ateles#414).
                    continue
                out.append(pr)
        return out

    async def _prs_with_matured_deferral(self, repository: str, now: datetime) -> dict:
        """Open PRs in `repository` split by whether their deferral has matured.

        Returns {"due": [pr,...], "scanned": n, "not_yet": n}. A PR is 'due' when
        its latest deferral marker's ISO time is <= now. PRs with no deferral
        marker are ignored entirely (not scanned count). Best-effort per PR."""
        result: dict = {"due": [], "scanned": 0, "not_yet": 0}
        async with httpx.AsyncClient(timeout=30) as client:
            for pr in await self._list_open_prs(
                client, repository, source="resume_deferred_reviews"
            ):
                num = pr.get("number")
                try:
                    # Every page: on a thread past 100 comments the newest
                    # marker is on a later page. A thread that could not be
                    # read to its end is skipped like an unreadable one.
                    raw, complete = await self._issue_comments_scan(
                        repository, num, client
                    )
                except Exception:
                    continue
                if not complete:
                    continue
                # Walk comments in order. A deferral is LIVE only if it is the
                # latest terminal marker — i.e. no aggregation verdict was posted
                # AFTER it. Once a real verdict (or a newer deferral) lands, the
                # old deferral is superseded and the PR stops being "due", so a
                # resolved PR is not re-dispatched forever (Loxia #264 review).
                latest_iso = None  # ISO of the most-recent still-live deferral
                for c in await self._swarm_authored(repository, num, raw):
                    body = c.get("body", "")
                    m = self._REVIEW_DEFERRED_RE.search(body)
                    if m:
                        latest_iso = m.group(1)  # a newer deferral supersedes
                    elif _VANELLUS_COMMENT_MARKER in body:
                        latest_iso = None  # a verdict after a deferral clears it
                if latest_iso is None:
                    # No live deferral: either never deferred, or a verdict has
                    # since superseded it. Not a candidate.
                    continue
                result["scanned"] += 1
                try:
                    due_at = datetime.strptime(
                        latest_iso, "%Y-%m-%dT%H:%M:%SZ"
                    ).replace(tzinfo=timezone.utc)
                except ValueError:
                    # Unparseable marker — treat as due so it can't get stuck.
                    result["due"].append(pr)
                    continue
                if due_at <= now:
                    result["due"].append(pr)
                else:
                    result["not_yet"] += 1
        return result

    # ── merge carrier: past-verdict sweeps (ateles#511, #565) ────────────────
    #
    # The three sweeps above (deferred / stalled / missing-lens) all carry a PR
    # TOWARD a verdict. None of them carries one PAST a verdict, and until this
    # block there was no mechanism that did. Measured 2026-08-31: 23 open PRs at
    # CHANGES_REQUESTED (median 33d, oldest 67d) and 4 APPROVED-and-unmerged for
    # 12/33/47/53 days, three of which rotted from CLEAN to DIRTY while waiting.
    # That is not a review-capacity problem — every one of those PRs was reviewed
    # successfully. It is the absence of a carrier.

    async def _prs_with_unactioned_revisions(
        self, repository: str, now: datetime, stale_after_seconds: int
    ) -> list[dict]:
        """Open PRs at CHANGES_REQUESTED whose head has moved SINCE that review.

        The sibling of ``_prs_with_stalled_review``, targeting the state that
        sweep excludes by design. ``resume_stalled_reviews`` requires ZERO
        reviews, because re-running a panel on an already-reviewed PR would just
        re-post the same verdict. Correct — but it leaves "reviewed, feedback
        addressed, nothing re-armed it" with no watcher at all.

        A PR is a candidate only when ALL hold:
          * the LATEST review from each reviewer nets out to CHANGES_REQUESTED
            (a later APPROVED from the same reviewer clears it — GitHub's own
            reviewDecision semantics; taking the newest review per reviewer is
            what keeps a re-approved PR from being re-armed forever);
          * a commit landed on the head AFTER that review — this is the whole
            signal. Without a newer push the ball is legitimately with the
            author, and re-dispatching would nag an agent to redo work nobody
            asked for. WITH a newer push, the author answered and the review
            never looked again;
          * that push is older than ``stale_after_seconds`` (default 45m), so a
            push whose re-review is still in flight is never double-handled.

        Deliberately NOT keyed on PR age. A 60-day-old PR whose author never
        pushed is not a carrier failure — it is abandoned work, and quietly
        re-dispatching it would bury that fact under a fresh review round. The
        push is what distinguishes "answered" from "abandoned".
        """
        out: list[dict] = []
        self._scan_begin("revision", repository)
        list_url = f"https://api.github.com/repos/{repository}/pulls"
        async with httpx.AsyncClient(timeout=30) as client:
            listed = await self._list_open_prs(
                client, repository, source="resume_unactioned_revisions"
            )
            self._scan_note_list("revision", repository)
            for pr in listed:
                if pr.get("draft"):
                    continue
                number = pr.get("number")
                try:
                    rv = await client.get(
                        f"{list_url}/{number}/reviews",
                        params={"per_page": 100},
                        headers=self._github_headers(repository),
                    )
                    rv.raise_for_status()
                    reviews = rv.json() or []
                except Exception:
                    # Cannot tell → do not re-dispatch. Same bias as the sibling
                    # sweeps: a false negative costs a delay, a false positive
                    # burns a panel run on a PR that may be perfectly fine.
                    self._scan_note_incomplete("revision", repository)
                    continue

                blocking_at = self._changes_requested_since(reviews)
                if blocking_at is None:
                    continue

                pushed_at = await self._head_commit_time(client, repository, pr)
                if pushed_at is None:
                    # Head commit time unreadable: not a resolution either.
                    self._scan_note_incomplete("revision", repository)
                    continue
                if pushed_at <= blocking_at:
                    # No revision since the block: the ball is with the author.
                    continue
                if (now - pushed_at).total_seconds() < stale_after_seconds:
                    # The revision is fresh — a re-review may still be running.
                    continue
                pr["_blocking_review_at"] = blocking_at.isoformat()
                pr["_revision_pushed_at"] = pushed_at.isoformat()
                # Carry the outstanding feedback itself: the re-dispatch hands
                # it to Cicada as guidance, so a candidate without it would send
                # the agent to the PR with nothing to act on.
                pr["_blocking_review_body"] = self._changes_requested_body(reviews)
                out.append(pr)
        return out

    @staticmethod
    def _changes_requested_body(reviews: list[dict]) -> str:
        """Body of the standing CHANGES_REQUESTED review, for the fix prompt.

        Latest-per-reviewer, matching ``_changes_requested_since``: the review
        that still blocks is the one whose findings the author must answer.
        """
        latest: dict[str, dict] = {}
        for review in reviews:
            login = ((review.get("user") or {}).get("login")) or ""
            state = (review.get("state") or "").upper()
            if not login or state == "COMMENTED":
                continue
            prev = latest.get(login)
            if prev is None or (review.get("submitted_at") or "") >= (
                prev.get("submitted_at") or ""
            ):
                latest[login] = review
        bodies = [
            (r.get("body") or "").strip()
            for r in latest.values()
            if (r.get("state") or "").upper() == "CHANGES_REQUESTED"
        ]
        return "\n\n---\n\n".join(b for b in bodies if b)

    @staticmethod
    def _changes_requested_since(reviews: list[dict]) -> datetime | None:
        """Timestamp of the standing CHANGES_REQUESTED, or None if not blocked.

        Mirrors GitHub's own ``reviewDecision``: only the LATEST review per
        reviewer counts, and a reviewer's APPROVED supersedes their own earlier
        CHANGES_REQUESTED. COMMENT reviews are ignored entirely — GitHub does
        not treat them as dismissing a block, and neither may we, or a drive-by
        comment would silently clear a real blocking finding.

        Returns the newest still-standing CHANGES_REQUESTED submission time.
        """
        latest_by_reviewer: dict[str, tuple[datetime, str]] = {}
        for review in reviews:
            state = str(review.get("state", "")).upper()
            if state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                # COMMENT / PENDING never change the standing decision.
                continue
            login = ((review.get("user") or {}).get("login")) or ""
            raw = str(review.get("submitted_at") or "")
            try:
                at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            prev = latest_by_reviewer.get(login)
            if prev is None or at >= prev[0]:
                latest_by_reviewer[login] = (at, state)
        blocking = [
            at
            for at, state in latest_by_reviewer.values()
            if state == "CHANGES_REQUESTED"
        ]
        return max(blocking) if blocking else None

    async def _head_commit_time(
        self, client: httpx.AsyncClient, repository: str, pr: dict
    ) -> datetime | None:
        """Committer time of the PR's head commit, or None if unreadable.

        Uses the COMMITTER date, not the author date: a rebase or an amend
        rewrites the committer date while preserving the author date, and it is
        the push we care about — "did the branch move after the review" — not
        when the change was originally written.
        """
        sha = ((pr.get("head") or {}).get("sha")) or ""
        if not sha:
            return None
        try:
            resp = await client.get(
                f"https://api.github.com/repos/{repository}/commits/{sha}",
                headers=self._github_headers(repository),
            )
            resp.raise_for_status()
            raw = (
                ((resp.json() or {}).get("commit") or {}).get("committer") or {}
            ).get("date") or ""
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except Exception:
            return None

    async def _approved_unmerged_prs(
        self, repository: str, now: datetime
    ) -> list[dict]:
        """Open PRs whose standing decision is APPROVED and that are not merged.

        Each returned dict carries ``_approved_at``, ``_approved_age_days`` and
        ``_mergeable_state`` (GitHub's ``mergeable_state``: clean / dirty /
        blocked / behind / unstable / unknown).

        ``mergeable_state`` is only present on the SINGLE-PR endpoint, and
        GitHub computes it lazily — a first read frequently returns "unknown"
        while the background job runs. We report unknown honestly rather than
        retrying into a guess; a sweep that runs every 10 minutes will have it
        on the next pass, and a fabricated "clean" is far worse than a late one.
        """
        out: list[dict] = []
        unreviewed: list[dict] = []
        self._scan_begin("approved", repository)
        list_url = f"https://api.github.com/repos/{repository}/pulls"
        async with httpx.AsyncClient(timeout=30) as client:
            listed = await self._list_open_prs(
                client, repository, source="report_pr_review_queue", gated=False
            )
            self._scan_note_list("approved", repository)
            for pr in listed:
                if pr.get("draft"):
                    continue
                number = pr.get("number")
                try:
                    rv = await client.get(
                        f"{list_url}/{number}/reviews",
                        params={"per_page": 100},
                        headers=self._github_headers(repository),
                    )
                    rv.raise_for_status()
                    reviews = rv.json() or []
                except Exception:
                    # This PR drops out of the list: not evidence it resolved.
                    self._scan_note_incomplete("approved", repository)
                    continue
                approved_at = self._standing_approval_at(reviews)
                if approved_at is None:
                    # Not approved. Before moving on, catch the inverse hazard:
                    # a PR with NO reviews at all is not "clear", it is
                    # UNLOOKED-AT, and to any check of the form "are there
                    # unresolved blocking findings?" it presents as the safest
                    # PR in the queue. Measured 2026-08-31: 4 of 13 same-day
                    # PRs (ateles#599, #607, neotoma#2270, #2271) had no parent
                    # issue, so gate inheritance blocked and no panel ever
                    # seated. ateles#599 touches the payment path.
                    #
                    # Same tri-state discipline as ateles#560: unknown must
                    # never collapse into pass. Reported, never merged.
                    if not reviews:
                        pr["_unreviewed"] = True
                        unreviewed.append(pr)
                    continue
                detail: dict = {}
                try:
                    dresp = await client.get(
                        f"{list_url}/{number}",
                        headers=self._github_headers(repository),
                    )
                    dresp.raise_for_status()
                    detail = dresp.json() or {}
                except Exception:
                    detail = {}
                if detail.get("merged"):
                    continue
                pr["_approved_at"] = approved_at.isoformat()
                pr["_approved_age_days"] = max(
                    0, int((now - approved_at).total_seconds() // 86400)
                )
                pr["_mergeable_state"] = str(
                    detail.get("mergeable_state") or "unknown"
                ).lower()
                out.append(pr)
        # Unreviewed PRs ride back on the same return so the caller can report
        # them as a DISTINCT state. They are deliberately not merged into `out`:
        # they are not approved, and an "approved" list that quietly contained
        # never-reviewed PRs would be the exact confusion this guards against.
        return out + unreviewed

    @staticmethod
    def _standing_approval_at(reviews: list[dict]) -> datetime | None:
        """Submission time of the standing approval, or None if not approved.

        Same latest-review-per-reviewer rule as ``_changes_requested_since``.
        A PR counts as approved only when at least one reviewer's latest review
        is APPROVED and NO reviewer's latest is CHANGES_REQUESTED — one standing
        block outranks any number of approvals, exactly as GitHub decides it.
        """
        latest_by_reviewer: dict[str, tuple[datetime, str]] = {}
        for review in reviews:
            state = str(review.get("state", "")).upper()
            if state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                continue
            login = ((review.get("user") or {}).get("login")) or ""
            raw = str(review.get("submitted_at") or "")
            try:
                at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            except ValueError:
                continue
            prev = latest_by_reviewer.get(login)
            if prev is None or at >= prev[0]:
                latest_by_reviewer[login] = (at, state)
        states = [state for _, state in latest_by_reviewer.values()]
        if "CHANGES_REQUESTED" in states:
            return None
        approvals = [
            at for at, state in latest_by_reviewer.values() if state == "APPROVED"
        ]
        return max(approvals) if approvals else None

    async def _issues_with_inflight_marker(self, repository: str) -> list[dict]:
        """Open issues in `repository` carrying a pipeline marker, in either
        the "queued" or "inflight" stage (ateles#323). Each returned issue dict
        carries an extra `_marker_stage` key set to the LATEST marker's stage
        (a restart between the queued write and the inflight transition can
        briefly leave both markers on the issue; the later comment wins)."""
        out: list[dict] = []
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                f"https://api.github.com/repos/{repository}/issues",
                params={"state": "open", "per_page": 100},
                headers=self._github_headers(repository),
            )
            resp.raise_for_status()
            for issue in resp.json():
                # /issues returns PRs too; a PR's pipeline is the PR handler's.
                if issue.get("pull_request"):
                    continue
                comments = await client.get(
                    f"https://api.github.com/repos/{repository}/issues/"
                    f"{issue.get('number')}/comments",
                    params={"per_page": 100},
                    headers=self._github_headers(repository),
                )
                comments.raise_for_status()
                stage = None
                for c in comments.json():
                    m = self._PIPELINE_INFLIGHT_RE.search(c.get("body", ""))
                    if m:
                        # Absent stage group == a marker from an older daemon
                        # build; treat it as "inflight" (today's behavior).
                        stage = m.group(2) or "inflight"
                if stage is not None:
                    issue["_marker_stage"] = stage
                    out.append(issue)
        return out

    async def _run_issue_spec_pipeline(self, trigger: SwarmTrigger) -> None:
        ref = f"{trigger.repository}#{trigger.number}"

        # 1. Lanius: new-issue protocol (init gate_status, assign Pavo, label).
        lanius = await run_skill(
            "lanius",
            self._lanius_issue_prompt(trigger),
            github_token=_token_for_agent_on_repo("lanius", trigger.repository),
            include_github_contract=True,
            notifier=self.notifier,
            action_class=model_tiering.ACTION_ISSUE_TRIAGE,
            task_free=True,  # an issue/PR dispatch, not a Neotoma task
        )
        if not lanius.ok:
            self.notifier.send(
                f"Lanius failed on new issue {ref} — gate init incomplete",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
            # Continue: the additive spec is still useful even if gate init failed.

        # ateles#795, Falco's CONFIRMED BLOCKING finding on PR #1181: the gate
        # pipeline's own pending-gate signal, reused rather than re-derived
        # (principles §§6, 9) — the SAME `parse_pending_gates(lanius.stdout)`
        # the PR-panel loop already uses to decide `owns_pending_gate` for
        # every lens it seats (`_handle_pr`'s `pending_gates =
        # parse_pending_gates(lanius.stdout)`). Needed here because ux/arch
        # are conditional sections in THIS pipeline (`_selected_sections`) and
        # — unlike pm, which this pipeline always clears via `sign_off` below
        # — may be seated while their gate is genuinely still pending, in
        # which case their generated skill (accipiter/waxwing SKILL.md) still
        # instructs `correct(gate_status...)` and MUST carry the deny even
        # though this pipeline's own `sign_off` call is scoped to pm alone.
        pending_gates = parse_pending_gates(lanius.stdout)
        # Agents whose run cloud-only mode refused: nothing ran for them.
        refused = (
            ["lanius"] if getattr(lanius, "local_launch_refused", False) else []
        )
        # The record itself, read live (Falco's second security run,
        # non-blocking finding, PR #1181): the `correct` deny must not rest
        # on Lanius's stdout alone, which omits `GATE_PENDING:` on its
        # fail-open path. A failed or unreadable read denies.
        live_gates = await self._live_gate_status(trigger.repository, trigger.number)

        # 2. Ordered additive spec sequence. Each selected lens agent runs in
        #    CANONICAL ORDER and contributes exactly ONE section, reading the
        #    accumulated spec-so-far and adding/replacing only its own section.
        sections = self._selected_sections(trigger)
        spec_store = IssueSpecStore(
            self.config.neotoma_base_url, self.config.neotoma_token
        )
        # Idempotent: re-running on the same issue loads existing sections and
        # updates them in place (no duplicate entity, no duplicate section).
        state = await spec_store.load(
            trigger.repository, trigger.number, trigger.title
        )

        completed: list[str] = []
        # (lens, agent, error_class, observed_state) per failed sign_off.
        failed_sign_offs: list[tuple[str, str, str, str]] = []
        # (gate, agent, header, observed) when the pm reply is refused only
        # for its format (PR #1181 ux review at b76b1376).
        unreadable_verdicts: list[tuple[str, str, str, str]] = []
        for section in sections:
            spec_so_far = assemble_spec_markdown(state.sections or {})
            result = await run_skill(
                section.agent,
                self._spec_section_prompt(
                    trigger,
                    section,
                    spec_so_far,
                    design_basis=(state.sections or {}).get(DESIGN_BASIS.field),
                )
                + _no_neotoma_note_if_on_fly(section.lens),
                github_token=_token_for_agent_on_repo(
                    section.agent, trigger.repository
                ),
                include_github_contract=True,
                notifier=self.notifier,
                # ateles#795, Falco's REQUEST_CHANGES on PR #1181 (amended
                # further per the CONFIRMED BLOCKING finding on this SAME
                # PR's later round): pm ALWAYS carries the deny — it is the
                # one section this pipeline unconditionally clears via
                # `sign_off` below. ux/arch never reach `sign_off` HERE (they
                # clear later via the PR panel's own `run_skill` call, which
                # already threads `owns_pending_gate=lens.lens in
                # pending_gates`) — but a conditional section CAN be seated
                # here while its gate is still genuinely pending (Lanius's
                # `GATE_PENDING:` report), and its generated skill
                # (accipiter/waxwing SKILL.md) still instructs
                # `correct(gate_status...)` regardless of which pipeline
                # seated it. So the deny must apply whenever THIS section's
                # lens owns a gate that is pending, not only when this
                # pipeline is the one that will sign it off.
                owns_pending_gate=(
                    section.lens == "pm"
                    or gate_owner_tool_deny(
                        section.lens,
                        live_gates,
                        reported_pending=section.lens in pending_gates,
                    )
                ),
                # Every seated section lens is denied `correct`, not only a
                # gate owner (dispatcher security run at e874537f, BLOCKING):
                # an advisory section still held the Neotoma wildcard over the
                # shared bearer.
                seated_reviewer=True,
                # Read-only on Fly: a lens reviews and never delivers.
                github_read_only=True,
                # A spec section is its lens's review of the issue. No diff
                # exists yet, so there is nothing to escalate on.
                action_class=model_tiering.lens_review_class(section.lens),
                task_free=True,  # an issue/PR dispatch, not a Neotoma task
            )
            if getattr(result, "local_launch_refused", False):
                # Nothing ran: no section, no completed turn, no sign-off.
                refused.append(section.agent)
                continue
            section_text = self._extract_section_text(result.stdout, section)
            # Persist ADDITIVELY: correct only this section's field. Even when
            # extraction yields nothing usable we still record the turn ran so
            # the sequence_state and mirror reflect progress.
            state = await spec_store.upsert_section(state, section, section_text)
            if section.key == "pm":
                # The pm turn also states the issue's DESIGN BASIS (fenced
                # separately; docs/foundation/conformance.md). Stored as its
                # own section so the mirror renders it first and the arch gate
                # can check it. '' when Pavo emitted none — which the arch
                # prompt then reports as MISSING rather than inferring one.
                state = await spec_store.upsert_section(
                    state, DESIGN_BASIS, extract_design_basis(result.stdout)
                )
            completed.append(section.key)
            # Mirror after each section so the issue body reflects the growing
            # spec incrementally (and re-running only replaces the marked block).
            await self._mirror_spec_to_issue(trigger, state)

            # ateles#795 amended ADR, extended to every Phase-1 gate this
            # pipeline seats: the dispatcher — never the lens's own MCP
            # session — makes the system-of-record gate write, SIGNED as the
            # lens. Mirrors the PR-panel loop's per-lens `sign_off` call in
            # `_handle_pr` exactly: any section whose lens OWNS a
            # PRE_IMPL_GATES gate signs off here, not only `pm`.
            #
            # ateles#1220/#1223 (found 2026-09-24): the pm-only version of
            # this block — introduced by 7b8880d0 to close the pm
            # correct()-sink Falco flagged on #1181 — never wired ux/arch at
            # all. That commit's own rationale said ux/arch "clear later via
            # the PR review panel's existing sign_off call once a PR opens",
            # which is false for two reasons live in production: (1) Lanius's
            # own gate check (`_gates_green`, ateles#460) runs on the ISSUE
            # itself, before any PR exists, so an issue whose workflow
            # declares ux/arch can never hand off to build — #1220 logged
            # exactly this ("gate_status still has ux, arch uncleared — not
            # handing off to build") four minutes after pm signed; and (2)
            # even once a PR does open, the PR panel's `_handle_pr` loop
            # seats a lens and calls `sign_off` only when
            # `gate_awaits_sign_off` finds a LIVE pending/unproven gate for
            # it — a lens whose section here never ran at all (this pipeline
            # is additive: ux/arch sections are conditional on
            # `_selected_sections`) still needs THIS pipeline to be the one
            # that clears its gate when it does run here. This was
            # never-wired, not a regression: ux/arch sign-off never existed
            # in the issue pipeline before 7b8880d0 either (`git log -p`
            # shows no prior sign_off call site for the additive-spec
            # pipeline).
            #
            # Whether THIS section owns a gate this pipeline clears: any
            # section whose lens is one of PRE_IMPL_GATES (pm, ux, arch) —
            # not only pm, exactly as `_handle_pr`'s per-lens loop signs
            # whichever gate the seated lens owns. Unlike that PR-panel loop
            # (which re-proves `signed_off` provenance across repeated
            # rounds via `gate_awaits_sign_off`/`reprove_signed_off_gates`),
            # this pipeline runs each section exactly once per issue-opened
            # trigger, so it keeps the original pm behaviour of always
            # attempting the sign-off for its own gate on a clear verdict —
            # `sign_off` itself is documented to ALWAYS RE-SIGN an
            # already-`signed_off` gate, so re-attempting costs nothing and
            # re-proof is unnecessary here. `sign_off_is_warranted` finds an
            # explicit CLEAR verdict token in the section's stdout (Falco's
            # CONFIRMED BLOCKING finding, PR #1181: `result.ok` alone says
            # only that the process exited zero, and a
            # `**BLOCKED**`/`**REQUEST_CHANGES**` verdict with no
            # `[BLOCKING]`-marked line must not read as clean). A non-clear
            # verdict (REQUEST_CHANGES / [BLOCKING] / unparseable) never
            # reaches `sign_off` — it stays pending and is surfaced exactly
            # as pm's is. A failed sign_off does not fail the pipeline: the
            # review itself succeeded, so this is surfaced, never swallowed.
            signs_gate = section.lens in PRE_IMPL_GATES
            if signs_gate and result.ok:
                if not sign_off_is_warranted(result.stdout, lens_agent=section.agent):
                    log.info(
                        f"[{DAEMON_NAME}] {ref}: {section.lens} verdict is "
                        "not an explicit clear (blocked/unparseable/blocking "
                        "finding) — leaving gate pending, no sign_off "
                        "attempted"
                    )
                    if gate_verdict_format_rejected(
                        result.stdout, lens_agent=section.agent
                    ):
                        unreadable_verdicts.append(
                            (
                                section.lens,
                                section.agent,
                                attribution_header(
                                    section.agent, f"{section.lens} gate owner"
                                ),
                                describe_gate_verdict_position(
                                    result.stdout, lens_agent=section.agent
                                ),
                            )
                        )
                else:
                    gate_store = IssueGateStore(
                        self.config.neotoma_base_url,
                        self.config.neotoma_token,
                    )
                    # Issues carry no commit SHA the way a PR does (there is
                    # no "head" until a PR opens), so `sign_off`'s required
                    # head_sha names the issue CONTENT the verdict is FOR —
                    # the same `content_digest` helper `finding_id` already
                    # uses for a stable content-derived identifier — rather
                    # than leaving it empty (which sign_off refuses) or
                    # inventing a second freshness mechanism.
                    issue_head = content_digest(
                        [trigger.repository, trigger.number, trigger.title,
                         trigger.body]
                    )
                    sign_off_outcome = await gate_store.sign_off(
                        trigger.repository,
                        trigger.number,
                        section.lens,
                        section.agent,
                        issue_head,
                    )
                    if sign_off_outcome.ok:
                        log.info(
                            f"[{DAEMON_NAME}] "
                            f"{describe_sign_off_success(ref, sign_off_outcome)}"
                        )
                    else:
                        log.error(
                            f"[{DAEMON_NAME}] {ref}: sign_off FAILED for "
                            f"gate {section.lens} lens {section.agent}: "
                            f"{sign_off_failure_class(sign_off_outcome.error)} "
                            f"(gate re-read as {sign_off_outcome.observed_state!r})"
                        )
                        failed_sign_offs.append(
                            (
                                section.lens,
                                section.agent,
                                sign_off_outcome.error,
                                sign_off_outcome.observed_state,
                            )
                        )

        if failed_sign_offs:
            await self._surface_failed_sign_offs(
                trigger, None, failed_sign_offs
            )
        if unreadable_verdicts:
            # Keyed on the same content-derived "head" the pm sign_off names.
            await self._surface_unreadable_gate_verdicts(
                trigger,
                None,
                unreadable_verdicts,
                content_digest(
                    [trigger.repository, trigger.number, trigger.title, trigger.body]
                ),
            )

        if completed or not refused:
            await spec_store.mark_mirrored(state)
        if refused:
            self.notifier.send(
                f"Issue {ref}: held. "
                f"{cloud_only.refusal_reason('The run of ' + ', '.join(refused))}. "
                f"Spec sections completed: {', '.join(completed) or 'none'}. No "
                "gate was signed for a refused run and no build was started. "
                f"{trigger.html_url}",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
            )
            return

        # 3. Auto-build handoff (rollout-flagged). When ON and gates are green,
        #    chain into an implementation PR so the PR gate pipeline takes over
        #    (and ultimately stops at the operator's merge approval). When OFF,
        #    STOP and notify that the spec is ready awaiting `build` approval.
        gates_green = await self._gates_green(
            lanius,
            trigger.repository,
            trigger.number,
            trigger=trigger,
            # The same content-derived "head" the pm sign_off above names:
            # an issue has no commit, so its reverted-gate surface is keyed on
            # the issue content it was judged against.
            head=content_digest(
                [trigger.repository, trigger.number, trigger.title, trigger.body]
            ),
        )
        if gates_green and failed_sign_offs:
            # A failed sign_off is NOT a cleared gate, whatever the re-read
            # above shows (Falco's second security run, BLOCKING B2, PR
            # #1181): the record can read `signed_off` after a sign-off whose
            # compensating restore could not be confirmed.
            log.error(
                f"[{DAEMON_NAME}] {ref}: record reads every pre-impl gate "
                "cleared, but a sign_off failed this run "
                f"({', '.join(g for g, *_ in failed_sign_offs)}) — treating "
                "gates as not green"
            )
            gates_green = False
        spec_ready_key = f"spec-ready:{ref}"
        spec_action = (
            f"Open {trigger.html_url} — set ATELES_SWARM_AUTO_BUILD=1 and ensure "
            "pre-implementation gates are signed off (_gates_green), or approve "
            "the build manually once gates are green."
        )
        if self.config.auto_build and gates_green:
            await self._hand_off_to_build(
                trigger,
                state,
                completed=completed,
                spec_action=spec_action,
                spec_ready_key=spec_ready_key,
            )
        else:
            reason = (
                "auto-build OFF"
                if not self.config.auto_build
                else "gates not green"
            )
            self.notifier.send(
                f"Issue {ref}: additive spec assembled in order "
                f"({', '.join(completed) or 'none'}); Lanius"
                f"{'✓' if lanius.ok else '✗'}. "
                f"Spec is ready and awaiting `build` approval ({reason}). "
                f"{spec_action} No PR opened; nothing auto-merged.",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
                dedupe_key=spec_ready_key,
            )

    async def _hand_off_to_build(
        self,
        trigger: SwarmTrigger,
        state: SpecState,
        *,
        completed: list[str],
        spec_action: str,
        spec_ready_key: str,
    ) -> None:
        """Run the auto-build handoff and tell the operator what actually happened.

        Three outcomes, three messages: a PR opened; the build ran and produced no
        PR (the spec may be at fault); and the build was never started (a
        prerequisite is missing, which no amount of spec work or re-approval will
        fix). Conflating the last two sends the operator after the wrong thing.
        """
        ref = f"{trigger.repository}#{trigger.number}"
        done = ", ".join(completed) or "none"
        try:
            pr_url = await self._open_implementation_pr(trigger, state)
        except build_delivery.FlyDeliveryEnded as exc:
            self.notifier.send(
                f"Issue {ref}: {exc.text}", priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME, dedupe_key=f"fly-delivery:{ref}",
            )
            return
        except build_delivery.BuildNotStarted as exc:
            self.notifier.send(
                f"Issue {ref}: additive spec assembled ({done}); auto-build ON, but "
                f"{exc.operator_text()} The spec and the gates are not in question.",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
                dedupe_key=f"build-not-started:{ref}",
            )
            return
        if pr_url:
            self.notifier.clear_dedupe(spec_ready_key)
            self.notifier.clear_dedupe(f"build-not-started:{ref}")
            self.notifier.send(
                f"Issue {ref}: additive spec assembled ("
                f"{done}); "
                f"auto-build ON — implementation PR opened ({pr_url}); the "
                "PR gate pipeline now owns it (merge stays operator-gated).",
                priority=Priority.INFO,
                handler=DAEMON_NAME,
            )
        else:
            self.notifier.send(
                f"Issue {ref}: additive spec assembled ("
                f"{done}); "
                "auto-build ON, but the Cicada build handoff opened NO PR "
                "(spec may be incomplete or the build produced nothing). "
                f"{spec_action}",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
                dedupe_key=spec_ready_key,
            )

    async def _live_gate_status(
        self, repository: str, issue_number: int | None
    ) -> dict[str, str] | None:
        """The issue's `gate_status` as the record holds it now, or None.

        None means UNKNOWN (no issue number, a failed read, no entity, or an
        unreadable stored value), which `gate_owner_tool_deny` treats as
        "deny". Never raises into the pipeline.
        """
        if not issue_number:
            return None
        try:
            state = await IssueGateStore(
                self.config.neotoma_base_url, self.config.neotoma_token
            ).load(repository, issue_number)
            if not state.found or getattr(state, "gate_status_unreadable", False):
                return None
            return dict(state.gate_status or {})
        except Exception as exc:  # noqa: BLE001 — unknown, never a crash
            log.warning(
                f"[{DAEMON_NAME}] {repository}#{issue_number}: live gate_status "
                f"read failed ({type(exc).__name__}) — gate owners run with the "
                "correct() deny"
            )
            return None

    async def _unverified_signed_off_gates(
        self, repository: str, issue_number: int | None
    ) -> set[str]:
        """Pre-impl gates to treat as pending because a `signed_off` is unproven.

        The first half of `_reprove_signed_off_gates`, for callers that only
        seat owners and do not surface the reverts.
        """
        pending, _reverted = await self._reprove_signed_off_gates(
            repository, issue_number
        )
        return pending

    async def _reprove_signed_off_gates(
        self, repository: str, issue_number: int | None
    ) -> tuple[set[str], set[str]]:
        """(gates to hold pending, gates reverted from a proven-unproven read).

        Pre-impl gates reading `signed_off` with no provable owner sign-off
        are held pending, and also returned as REVERTED so the caller can say
        so on the PR (`_surface_unverified_signed_off_gates`).

        Empty when there is no parent issue or the read SUCCEEDED and found no
        issue entity (nothing can read `signed_off`). A failed or inconclusive
        read (`IssueGateState.read_failed`, or a `load` that raises) holds
        every pre-impl gate pending, so their owners are seated and merge
        authorization sees them pending; the post-panel
        `_refresh_pending_gates` narrows that again once the record can be
        read. Nothing is reported as reverted on a failed read: what the gate
        read is unknown.

        Second security run at bf97b1a4: `load` does not raise on a transport
        failure; it returned an empty state with `found == False`, which this
        treated as "no entity" and returned nothing, so pre-panel seating
        failed open.
        """
        if not issue_number:
            return set(), set()
        ref = f"{repository}#{issue_number}"
        try:
            store = IssueGateStore(
                self.config.neotoma_base_url, self.config.neotoma_token
            )
            state = await store.load(repository, issue_number)
            if getattr(state, "read_failed", False):
                log.warning(
                    f"[{DAEMON_NAME}] {ref}: gate_status read failed — treating "
                    "every pre-impl gate as pending for this panel"
                )
                return set(PRE_IMPL_GATES), set()
            if not state.found:
                return set(), set()
            unproven = await store.unverified_signed_off_gates(
                state, PRE_IMPL_GATE_OWNERS
            )
            return set(unproven), set(unproven)
        except Exception as exc:  # noqa: BLE001 — fail closed, never crash
            log.warning(
                f"[{DAEMON_NAME}] {ref}: could not re-verify signed_off gates "
                f"({type(exc).__name__}) — treating every pre-impl gate as "
                "pending for this panel"
            )
            return set(PRE_IMPL_GATES), set()

    async def _refresh_pending_gates(
        self,
        repository: str,
        parent: int | None,
        snapshot: set[str],
        *,
        trigger: SwarmTrigger | None = None,
        head: str = "",
    ) -> set[str]:
        """Re-read `gate_status` from the system of record at DECISION time.

        ateles#795 acceptance criterion 3, and ateles#788's failure directly.
        `pending_gates` is parsed from Lanius's stdout BEFORE the panel runs.
        The panel is exactly the thing that clears gates: a gate-owning lens
        signs off and writes `gate_status.<lens>` during the panel. Handing the
        pre-panel snapshot to the merge-authorization clause therefore asks
        Vanellus to judge merge readiness against a view that cannot include the
        writebacks the panel just made. On #788 every lens had signed off and
        `arch: signed_off` was live in Neotoma, while the dispatcher withheld
        the merge citing `arch` pending — reading its own stale snapshot.

        This is the same correction ateles#460 made for the issue pipeline
        (`_gates_green` reads the entity rather than Lanius's report of it),
        applied to the PR-panel path where it was never carried over.

        Fails SAFE: a read failure must not silently CLEAR a gate. Narrowing
        only ever happens on a successful read of the record. A failed or
        inconclusive re-read (a `load` that raises, or
        `IssueGateState.read_failed`) holds EVERY pre-impl gate pending for
        merge authorization, on top of the snapshot (second security run at
        bf97b1a4); a read that succeeds and finds no entity keeps the
        snapshot. The worst case is a block the operator can see, never an
        unearned merge.

        With *trigger*, a `signed_off` gate this re-read cannot re-prove is
        also surfaced on the PR (`_surface_unverified_signed_off_gates`), keyed
        on *head*.
        """
        if not parent or not snapshot:
            return snapshot
        ref = f"{repository}#{parent}"
        try:
            store = IssueGateStore(
                self.config.neotoma_base_url, self.config.neotoma_token
            )
            state = await store.load(repository, parent)
        except Exception as exc:  # noqa: BLE001 — never crash the pipeline
            log.warning(
                f"[{DAEMON_NAME}] {ref}: live gate_status re-read failed "
                f"({type(exc).__name__}) — holding every pre-impl gate pending"
            )
            return set(snapshot) | set(PRE_IMPL_GATES)
        if getattr(state, "read_failed", False):
            log.warning(
                f"[{DAEMON_NAME}] {ref}: live gate_status re-read failed — "
                "holding every pre-impl gate pending"
            )
            return set(snapshot) | set(PRE_IMPL_GATES)
        if not state.found:
            log.warning(
                f"[{DAEMON_NAME}] {ref}: no issue entity on re-read — keeping "
                f"the pre-panel snapshot ({', '.join(sorted(snapshot))})"
            )
            return snapshot

        still_pending = {
            gate
            for gate in snapshot
            if (state.gate_status.get(gate) or "pending").strip().lower()
            not in CLEARED_GATE_STATES
        }
        # A gate that reads `signed_off` stays pending unless its owning
        # lens's own signed write is on record (second security run at
        # e874537f, N2). Only the owned pre-impl gates are re-proven; a read
        # failure keeps them all pending.
        owned = {
            gate: PRE_IMPL_GATE_OWNERS[gate]
            for gate in snapshot - still_pending
            if gate in PRE_IMPL_GATE_OWNERS
            and (state.gate_status.get(gate) or "").strip().lower() == "signed_off"
        }
        if owned:
            try:
                reverted = set(
                    await store.unverified_signed_off_gates(state, owned)
                )
                still_pending |= reverted
                if trigger is not None and reverted:
                    await self._surface_unverified_signed_off_gates(
                        trigger, parent, reverted, head
                    )
            except Exception as exc:  # noqa: BLE001 — keep them pending
                log.warning(
                    f"[{DAEMON_NAME}] {ref}: could not re-verify signed_off "
                    f"gates ({type(exc).__name__}) — keeping "
                    f"{', '.join(sorted(owned))} pending"
                )
                still_pending |= set(owned)
        cleared = snapshot - still_pending
        if cleared:
            log.info(
                f"[{DAEMON_NAME}] {ref}: gate(s) {', '.join(sorted(cleared))} "
                "cleared in the record during the panel — the pre-panel "
                "snapshot was stale (ateles#795)"
            )
        return still_pending

    async def _gates_green(
        self,
        lanius: SkillResult,
        repository: str,
        issue_number: int,
        *,
        trigger: SwarmTrigger | None = None,
        head: str = "",
    ) -> bool:
        """Whether every pre-impl gate is cleared in the SYSTEM OF RECORD.

        ateles#460. This used to read only Lanius's stdout: "green" meant
        Lanius did not print `GATE_INHERITANCE: blocked`. That is a report
        ABOUT gate state, not gate state, and the two diverge whenever a turn
        ends without an explicit block while a gate is still `pending`.

        Tolerable while auto-build was off, because the only consequence was a
        notification. With it on, this decides whether an agent starts writing
        code — and on the first two handoffs after enabling it, Cicada was
        dispatched onto issues whose `gate_status` still showed `arch: pending`
        (and once `ux: pending` too). Cicada refused both times and said so:

            Apis auto-build dispatch claimed green pre-impl gates while live
            gate_status still shows arch/ux pending

        The Lanius verdict is kept as a VETO — an explicit `blocked` still
        fails — but silence no longer passes. Fails CLOSED when the entity
        cannot be read: declining to build costs a delay, building on unsigned
        gates costs a PR nobody authorised.

        With *trigger*, a `signed_off` gate that cannot be re-proven is also
        surfaced on the issue (`_surface_unverified_signed_off_gates`), keyed
        on *head*.
        """
        if not lanius.ok:
            return False
        if parse_gate_verdict(lanius.stdout) == "blocked":
            return False

        ref = f"{repository}#{issue_number}"
        try:
            store = IssueGateStore(
                self.config.neotoma_base_url, self.config.neotoma_token
            )
            state = await store.load(repository, issue_number)
        except Exception as exc:  # noqa: BLE001 — fail closed, never crash
            log.warning(
                f"[{DAEMON_NAME}] {ref}: gate_status read failed ({exc}) — "
                "treating gates as NOT green (fail closed)"
            )
            return False

        if getattr(state, "read_failed", False):
            log.warning(
                f"[{DAEMON_NAME}] {ref}: gate_status read failed — treating "
                "gates as NOT green (fail closed)"
            )
            return False
        if not state.found:
            log.warning(
                f"[{DAEMON_NAME}] {ref}: no issue entity, so no gate_status to "
                "check — treating gates as NOT green (fail closed)"
            )
            return False

        # An ABSENT gate key is resolved against the issue's own workflow
        # rather than read as `pending` (ateles#1213). `.get(gate) or "pending"`
        # invented a blocking state for a key that was never written, so a
        # `workflow_type: bug` issue — whose workflow declares no `ux`/`arch`
        # at all — could never hand off: nothing can sign a gate that does not
        # exist. `declared` is None when the workflow cannot be read, and
        # `uncleared_gates` then keeps every absence blocking.
        declared = await self._declared_gates_for_issue(state, ref)
        unsigned = uncleared_gates(
            state.gate_status, PRE_IMPL_GATES, declared_gates=declared
        )
        if unsigned:
            # Lanius said nothing and the record disagrees. That divergence is
            # the bug's signature, so name it rather than failing quietly.
            log.warning(
                f"[{DAEMON_NAME}] {ref}: Lanius reported no block, but "
                f"gate_status still has {', '.join(unsigned)} uncleared — "
                "not handing off to build (ateles#460)"
            )
            return False
        # A `signed_off` value is not trusted on its own (second security run
        # at e874537f, N2): a sign-off that failed after its write landed, or
        # was cancelled mid-write, leaves the value behind. Re-prove each one
        # from provenance; fails closed.
        try:
            unverified = await store.unverified_signed_off_gates(
                state, PRE_IMPL_GATE_OWNERS
            )
        except Exception as exc:  # noqa: BLE001 — fail closed, never crash
            log.warning(
                f"[{DAEMON_NAME}] {ref}: could not re-verify signed_off gates "
                f"({type(exc).__name__}) — treating gates as NOT green"
            )
            return False
        if unverified:
            log.warning(
                f"[{DAEMON_NAME}] {ref}: {', '.join(sorted(unverified))} read "
                "signed_off without an observation signed by the owning lens — "
                "not handing off to build"
            )
            if trigger is not None:
                await self._surface_unverified_signed_off_gates(
                    trigger, issue_number, set(unverified), head
                )
            return False
        return True

    async def _declared_gates_for_issue(
        self, state: "IssueGateState", ref: str
    ) -> frozenset[str] | None:
        """Which gates this issue's workflow declares, or None when unknown.

        ateles#1213. Resolved from the issue entity's OWN binding, in order:
        `workflow_definition_id` (an exact entity id Lanius stamped at triage),
        then `workflow_type` + `repo` (`workflow_definition:<project>|<type>`).
        Returns None when neither resolves or the read fails, and every caller
        must then treat an absent gate key as BLOCKING — unknown is not clear.

        Deliberately does NOT fall back to "no workflow ⇒ no gates". An
        unreadable workflow that returned `frozenset()` would clear every
        pre-impl gate at once, which is strictly worse than the stall this
        change fixes.
        """
        # Read through `getattr`: this must degrade to UNKNOWN (which blocks)
        # for any state object that predates the workflow fields, never raise
        # and take the whole gate check down with it.
        wf_id = str(getattr(state, "workflow_definition_id", "") or "")
        wf_type = str(getattr(state, "workflow_type", "") or "")
        if not (wf_id or wf_type):
            return None
        try:
            store = IssueSpecStore(
                self.config.neotoma_base_url, self.config.neotoma_token
            )
            rows: list[dict] = []
            if wf_id:
                data = await store._post(
                    "entities/query",
                    {
                        "entity_type": "workflow_definition",
                        "limit": 200,
                        "include_snapshots": True,
                    },
                )
                if data:
                    rows = [
                        row
                        for row in (data.get("entities") or [])
                        if str(row.get("entity_id") or "") == wf_id
                    ]
            if not rows and wf_type:
                project = str(getattr(state, "repo", "") or "").split("/")[-1]
                want = f"workflow_definition:{project}|{wf_type}"
                data = await store._post(
                    "entities/query",
                    {
                        "entity_type": "workflow_definition",
                        "limit": 200,
                        "include_snapshots": True,
                    },
                )
                if data:
                    rows = [
                        row
                        for row in (data.get("entities") or [])
                        if str(row.get("canonical_name") or "") == want
                    ]
            if not rows:
                log.warning(
                    f"[{DAEMON_NAME}] {ref}: no workflow_definition resolved "
                    f"(id={wf_id or '-'}, type={wf_type or '-'}) — an "
                    "absent gate key "
                    "stays BLOCKING"
                )
                return None
            snap = rows[0].get("snapshot")
            if not isinstance(snap, dict):
                return None
            return declared_gate_names(snap)
        except Exception as exc:  # noqa: BLE001 — unknown, never "clear"
            log.warning(
                f"[{DAEMON_NAME}] {ref}: workflow_definition read failed "
                f"({type(exc).__name__}) — an absent gate key stays BLOCKING"
            )
            return None

    @staticmethod
    def _extract_section_text(stdout: str, section: SpecSection) -> str:
        """Pull the agent's section contribution out of its stdout.

        The section prompt asks the agent to wrap its section between the
        fences ``<<<SPEC_SECTION>>>`` … ``<<<END_SPEC_SECTION>>>``.  When those
        fences are present we take exactly what is inside (the additive
        contract).  When absent (a terse agent), we fall back to the trimmed
        stdout so the section is never silently empty.

        In BOTH paths the result is rejected (returns "") when it is only
        conversational narration ("I have successfully completed the
        Engineering section…") rather than an actual spec — the #1882 defect
        where the fence-fallback stored the agent's summary-of-its-work as the
        section, leaving the implementer nothing to build. Returning "" flags
        the section as not-produced so the pipeline can surface it, rather than
        mirroring garbage.
        """
        blob = stdout or ""
        start = blob.find("<<<SPEC_SECTION>>>")
        end = blob.find("<<<END_SPEC_SECTION>>>")
        if start != -1 and end != -1 and end > start:
            inner = blob[start + len("<<<SPEC_SECTION>>>"):end]
            cleaned = _sanitize_section_body(inner, section)
            return "" if _is_only_narration(cleaned) else cleaned
        # Fallback: a terse/non-conforming agent emitted no fences. Sanitize
        # hard — its raw stdout may echo the managed markers and/or its own
        # section heading, which (once the assembler re-adds the heading and
        # the mirror re-wraps the markers) produced the duplicated-header +
        # nested-marker corruption seen on the first live run (#180). And if the
        # unfenced stdout is only narration, reject it (root cause of #1882's
        # Engineering section being meta-commentary, not a spec).
        cleaned = _sanitize_section_body(blob, section)
        return "" if _is_only_narration(cleaned) else cleaned

    async def _mirror_spec_to_issue(
        self, trigger: SwarmTrigger, state: SpecState
    ) -> None:
        """Mirror the assembled spec into the GitHub issue BODY.

        Assembles ``state.sections`` in canonical order and splices the result
        into the issue description between the managed markers, preserving the
        human-written body above them (never clobbers the reporter's text).
        Re-running replaces only the marked block.  Best-effort, never raises.
        """
        if not await self._require_github_write_credential(
            trigger.repository, "spec mirror",
            detail=f"{trigger.repository}#{trigger.number}",
        ):
            return
        managed = assemble_spec_markdown(state.sections or {})
        issue_url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}"
        )
        try:
            await _ensure_app_write_token(trigger.repository)
            async with httpx.AsyncClient(timeout=30) as client:
                # Read the CURRENT body so we splice against live content (the
                # reporter or another agent may have edited it since open).
                resp = await client.get(
                    issue_url, headers=self._github_headers(trigger.repository)
                )
                resp.raise_for_status()
                current_body = resp.json().get("body") or ""
                new_body = splice_managed_block(current_body, managed)
                if new_body == current_body:
                    log.debug(
                        f"[{DAEMON_NAME}] spec mirror no-op for "
                        f"{trigger.repository}#{trigger.number} (unchanged)"
                    )
                    return
                patch = await self._github_write(
                    client,
                    "patch",
                    issue_url,
                    trigger.repository,
                    json={"body": new_body},
                )
                _log_github_403_body(
                    patch,
                    f"{trigger.repository}#{trigger.number}: spec mirror PATCH",
                )
                patch.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] mirrored spec into issue body of "
                    f"{trigger.repository}#{trigger.number}"
                )
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] spec mirror failed for "
                f"{trigger.repository}#{trigger.number}: {exc}"
            )

    async def _open_implementation_pr(
        self, trigger: SwarmTrigger, state: SpecState
    ) -> str | None:
        """Chain into implementation: dispatch Cicada to open a build PR.

        Only reached when ``ATELES_SWARM_AUTO_BUILD`` is ON and gates are green.
        Cicada is instructed to branch off FRESH origin/main in a worktree,
        implement the assembled spec, and open a PR whose body references the
        issue (`Closes #<n>`) so the existing ``_handle_pr`` gate pipeline takes
        over.  This method NEVER merges anything.

        Raises ``build_delivery.BuildNotStarted`` when the build could not be
        launched at all (no worktree could be provisioned): distinct from a build
        that ran, so the caller can name the prerequisite instead of suggesting
        the spec is at fault.

        Returns the opened PR URL when a PR was ACTUALLY opened, else None.
        A successful dispatch (exit 0) is NOT sufficient: on #1882 Cicada
        returned ok in ~30s with no PR (it had a narration-only Engineering
        section to build from). We therefore CONFIRM a real PR exists — first
        from a URL in Cicada's stdout, then by querying GitHub for an open PR
        referencing this issue — so the caller can notify honestly instead of a
        false "PR gate pipeline now owns it".
        """
        # A build that is meant to open a PR gets everything delivery needs, from
        # one place (build_delivery): a dedicated worktree as the child's cwd —
        # from which skill_runner derives the git-root grants on Codex — plus
        # network via include_github_contract. The worktree is provisioned
        # BEFORE the dispatch so a missing clone fails here, in seconds and by
        # name, rather than after a build that cannot deliver.
        # Check the durable receipt even after opt-out or process restart. A
        # prior Fly run may have pushed; resuming must not create a local build.
        key = build_delivery.fly_delivery_key(trigger.repository, trigger.number)
        blocker = build_delivery.fly_delivery_blocker(key)
        if blocker:
            raise build_delivery.FlyDeliveryEnded(blocker)
        plan = build_delivery.plan_fly_delivery(
            trigger.repository, f"issue-{trigger.number}", key=key,
            issue_number=trigger.number,
        )
        if plan is not None:
            with contextlib.ExitStack() as claims:
                try:
                    claim = claims.enter_context(build_delivery.claim_build(
                        trigger.repository, trigger.number, "swarm-build-handoff"))
                except build_delivery.BuildWorktreeError as exc:
                    raise build_delivery.BuildNotStarted(trigger.repository, trigger.number, exc) from exc
                async def launch():
                    return await run_skill(
                        "cicada",
                        self._cicada_build_prompt(trigger, state, claim=claim, delivery=plan),
                        notifier=self.notifier, action_class=model_tiering.ACTION_BUILD,
                        repository=trigger.repository, runner="fly", fly_delivery=plan.spec(),
                        task_free=True,  # an issue/PR dispatch, not a Neotoma task
                    )

                def blocked(reason):
                    raise build_delivery.FlyDeliveryEnded(reason)

                result = await build_delivery.run_fly_delivery(plan, launch, blocked)
            if result is not None:
                # A refusal that stopped it before launch: say why.
                if ((result.fly_role_blocked or result.fly_never_local)
                        and not result.fly_delivery_status):
                    raise build_delivery.FlyDeliveryEnded(
                        f"build not started: {result.error}. Nothing ran, here or on Fly.")
                summary = build_delivery.fly_delivery_summary(result, plan.key)
                if result.fly_delivery_status in {"opened", "updated"} and result.fly_pr_url:
                    # The runner's record is its own report: run_fly_delivery
                    # read the real PR back; hand on none that did not match.
                    if result.fly_delivery_readback != "passed":
                        unverified = (result.fly_delivery_readback_reason
                                      or "the read-back did not run")
                        raise build_delivery.FlyDeliveryEnded(
                            f"Fly delivery not verified: {unverified}. {summary}")
                    self.notifier.send(summary, priority=Priority.INFO, handler=DAEMON_NAME)
                    return result.fly_pr_url
                # A launched run is terminal, including success with no changes.
                # Do not query another PR or start a local/provider fallback.
                raise build_delivery.FlyDeliveryEnded(summary)
        if cloud_only.enabled():
            # Refused before a worktree is prepared for a build that cannot
            # start here.
            raise build_delivery.BuildNotStarted(
                trigger.repository, trigger.number,
                build_delivery.BuildWorktreeError(
                    cloud_only.refusal_reason("The local build")),
            )
        try:
            worktree = await build_delivery.prepare_build_worktree(
                trigger.repository, f"issue-{trigger.number}"
            )
        except build_delivery.BuildWorktreeError as exc:
            log.error(
                f"[{DAEMON_NAME}] Cicada build handoff for "
                f"{trigger.repository}#{trigger.number} not started: {exc}"
            )
            # Not "no PR": nothing ran. The caller tells the operator so.
            raise build_delivery.BuildNotStarted(
                trigger.repository, trigger.number, exc
            ) from exc
        # Registered for the whole run so a task the build files to track its own
        # work is recognised as this build, not dispatched as a second one.
        with contextlib.ExitStack() as claims:
            try:
                claim = claims.enter_context(build_delivery.claim_build(
                    trigger.repository, trigger.number, "swarm-build-handoff"))
            except build_delivery.BuildWorktreeError as exc:
                raise build_delivery.BuildNotStarted(trigger.repository, trigger.number, exc) from exc
            result = await run_skill(
                "cicada",
                self._cicada_build_prompt(
                    trigger, state, worktree=worktree, claim=claim
                ),
                github_token=_token_for_agent_on_repo("cicada", trigger.repository),
                include_github_contract=True,
                notifier=self.notifier,
                action_class=model_tiering.ACTION_BUILD,
                cwd=worktree.path,
                task_free=True,  # an issue/PR dispatch, not a Neotoma task
            )
        if not result.ok:
            log.error(
                f"[{DAEMON_NAME}] Cicada build handoff failed for "
                f"{trigger.repository}#{trigger.number}: "
                f"{result.error or f'rc={result.returncode}'}"
            )
            return None

        # 1. A PR URL in Cicada's stdout (the happy path — it reports the link).
        url = _extract_pr_url(result.stdout or "", trigger.repository)
        if url:
            return url

        # 2. No URL in stdout — confirm against GitHub. Query open PRs that
        #    reference this issue (Closes #<n> in the body). If Cicada actually
        #    opened one, this finds it; if it produced nothing (the #1882 case),
        #    this returns None and the caller reports "handoff ran but no PR".
        found = await self._find_open_pr_for_issue(trigger)
        if not found:
            # Persist the COMPLETE child output. `run_skill` only writes a
            # diagnostics file when the dispatch FAILS (rc != 0); this branch is
            # the exit-0-but-did-nothing case, which used to leave no artifact at
            # all — the reason the #1882-class failure has been undiagnosable
            # across eight issues. The post-condition failing IS the failure, so
            # capture it here with the same writer and name the file in the log.
            log_path = await asyncio.to_thread(
                write_dispatch_failure_log,
                skill="cicada",
                role="cicada",
                returncode=result.returncode,
                stdout=result.stdout or "",
                stderr=result.stderr or "",
                task_entity_id=f"{trigger.repository}#{trigger.number}",
            )
            log.warning(
                f"[{DAEMON_NAME}] Cicada build handoff for "
                f"{trigger.repository}#{trigger.number} returned ok but NO PR "
                f"was opened ({len(result.stdout or '')}B stdout) — reporting "
                "no-PR so the operator can build manually. Full output: "
                f"{log_path or '(diagnostics file unavailable)'}"
            )
        return found

    async def _find_open_pr_for_issue(self, trigger: SwarmTrigger) -> str | None:
        """Return the URL of an open PR referencing this issue, or None.

        Matches a PR whose body references the issue number (``Closes #<n>`` /
        ``#<n>``). Best-effort GitHub REST; never raises.
        """
        n = trigger.number
        api = (
            f"https://api.github.com/repos/{trigger.repository}/pulls"
            "?state=open&per_page=30&sort=created&direction=desc"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    api, headers=self._github_headers(trigger.repository)
                )
                resp.raise_for_status()
                for pr in resp.json() or []:
                    body = pr.get("body") or ""
                    ref = re.search(rf"#\b{n}\b", body)
                    if ref:
                        return pr.get("html_url")
        except Exception as exc:  # noqa: BLE001 — best-effort
            log.warning(
                f"[{DAEMON_NAME}] PR-confirmation query failed for "
                f"{trigger.repository}#{n}: {exc}"
            )
        return None

    async def _resolve_pr_number(self, trigger: SwarmTrigger) -> int | None:
        """The PR number to act on for an approval trigger.

        A ``pr_review`` trigger, an ``email_approve`` trigger, and a comment ON
        a PR already carry the PR number in ``trigger.number`` (email_approve's
        is set + validated ``> 0`` by the gateway's /approve-email route). A
        ``/approve`` on the PARENT ISSUE carries the issue number, so we resolve
        the open PR that references it. Returns None when no PR can be
        identified (approval then merges nothing).
        """
        if (
            trigger.kind in ("pr_review", "email_approve")
            or getattr(trigger, "comment_on_pr", False)
        ):
            return trigger.number or None
        # Comment on an issue → find the linked open PR and parse its number.
        url = await self._find_open_pr_for_issue(trigger)
        if not url:
            return None
        m = re.search(r"/pull/(\d+)", url)
        return int(m.group(1)) if m else None

    async def _merge_pr(
        self,
        repo: str,
        pr_number: int,
        method: str = "squash",
        *,
        expected_head: str = "",
        require_default_base: bool = False,
    ) -> tuple[bool, str]:
        """Merge a PR via the GitHub REST API. Returns (merged, detail).

        Uses ``PUT /repos/{repo}/pulls/{n}/merge`` rather than shelling out to
        ``gh`` because the dispatcher runs with no git-repo cwd. Fail-safe: any
        error returns ``(False, <reason>)`` so the caller reports honestly and
        NEVER claims a merge that did not happen. GitHub returns 405 when the PR
        is not mergeable (conflicts, failing required checks, already merged),
        409 on a base-branch race — both surface as an honest "not merged".
        """
        method = method if method in ("squash", "merge", "rebase") else "squash"
        release_hold = await self._release_merge_refusal(repo, pr_number)
        if release_hold:
            log.warning(f"[{DAEMON_NAME}] {repo}#{pr_number}: {release_hold}")
            return False, release_hold
        api = f"https://api.github.com/repos/{repo}/pulls/{pr_number}/merge"
        expected = _normalise_full_sha(expected_head)
        if require_default_base and not expected:
            return (
                False,
                "GitHub merge API cannot atomically bind the PR base; "
                "auto-merge held",
            )
        if expected_head and not expected:
            return False, "invalid expected PR head; merge held"
        if not await self._require_github_write_credential(
            repo, "merge", detail=f"{repo}#{pr_number}"
        ):
            return False, "no usable GitHub write credential; merge held"
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                headers = self._github_headers(repo)
                if expected:
                    pr_response = await client.get(
                        f"https://api.github.com/repos/{repo}/pulls/{pr_number}",
                        headers=headers,
                    )
                    pr_response.raise_for_status()
                    pr = pr_response.json() or {}
                    live_head = _normalise_full_sha(
                        str((pr.get("head") or {}).get("sha") or "")
                    )
                    if live_head != expected:
                        return (
                            False,
                            "reviewed head changed before merge: "
                            f"{expected[:12]} -> {live_head[:12] or 'unreadable'}",
                        )
                    if require_default_base:
                        repo_response = await client.get(
                            f"https://api.github.com/repos/{repo}", headers=headers
                        )
                        repo_response.raise_for_status()
                        default_branch = str(
                            (repo_response.json() or {}).get("default_branch") or ""
                        )
                        base_branch = str((pr.get("base") or {}).get("ref") or "")
                        if not default_branch or base_branch != default_branch:
                            return (
                                False,
                                "auto-merge requires the live PR base to equal "
                                f"the repository default branch ({base_branch!r} "
                                f"!= {default_branch!r})",
                            )
                        # GitHub's PR merge API accepts an expected head SHA,
                        # but no expected base ref/OID. A concurrent PR-base
                        # retarget can therefore land between these diagnostic
                        # reads and the merge PUT without changing the head.
                        # Autonomous merge must remain closed until the
                        # mutation itself can bind both sides.
                        return (
                            False,
                            "GitHub merge API cannot atomically bind the PR "
                            "base; auto-merge held",
                        )

                payload = {"merge_method": method}
                if expected:
                    # GitHub rejects the merge atomically if the head moves
                    # after the preflight GET and before this PUT.
                    payload["sha"] = expected
                resp = await client.put(
                    api,
                    headers=headers,
                    json=payload,
                )
        except Exception as exc:  # noqa: BLE001 — never raise into the caller
            return False, f"merge request error: {exc}"
        if resp.status_code == 200:
            body = resp.json() if resp.content else {}
            if body.get("merged"):
                return True, body.get("sha", "")
            return False, f"GitHub reported not-merged: {body.get('message', '')}"
        # 405 not-mergeable, 409 race, 404 missing, 403 perms — all honest fails.
        detail = ""
        try:
            detail = (resp.json() or {}).get("message", "")
        except Exception:  # noqa: BLE001
            detail = (resp.text or "")[:200]
        return False, f"HTTP {resp.status_code}: {detail}"

    # ── pull_request pipeline ────────────────────────────────────────────────

    async def _read_head_check_gate(
        self, repository: str, head_sha: str, base_ref: str
    ) -> "panel_check_gate.CheckGate":
        """Whether a lens may be seated on *head_sha* (the tests' seam).

        Delegates to `panel_check_gate.read_check_gate`, which reads the head's
        checks by the same standard the panel-gated approval tool applies.
        Never raises; an unreadable state comes back as a hold.
        """
        return await panel_check_gate.read_check_gate(repository, head_sha, base_ref)

    async def _hold_panel_until_checks_green(
        self, trigger: SwarmTrigger, *, source: str
    ) -> bool:
        """True when the review panel must NOT be seated on the PR's head yet.

        A lens verdict on a head whose gating checks are red or still running is
        wasted work: the head either changes to fix CI (so the verdict is
        carried or redone) or merges red. An audit of 469 lens-reviewed PRs
        found 47 where a lens approved a head that already had a failed check
        and 6 that merged red. So the panel waits until the head's checks are
        green.

        Fails closed. The PR or its checks being unreadable is a hold, never a
        pass, and a head whose state the gate cannot call green is held. A held
        panel is logged with its reason, naming the head and the failing or
        pending checks, and remembered in `_panel_ci_holds`; the head's
        check-suite completion event re-dispatches it
        (`_handle_ci_status_for_current_head`), and the 10-minute review sweeps
        re-drive it on the next poll if that event is lost.

        A closed or merged PR is skipped without retaining a hold (nothing to
        review). Returns False only when this exact head's checks are green.
        """
        ref = f"{trigger.repository}#{trigger.number}"
        key = (trigger.repository.casefold(), trigger.number)
        pr = await self._fetch_pr(trigger.repository, trigger.number)
        if isinstance(pr, dict) and pr.get("state") == "closed":
            self._panel_ci_holds.pop(key, None)
            self._panel_checks_green.pop(key, None)
            return True
        head = _normalise_full_sha(trigger.head_sha) if isinstance(trigger.head_sha, str) else ""
        problem = panel_check_gate.live_pr_problem(
            pr, trigger.head_sha, normalise_sha=_normalise_full_sha
        )
        if problem:
            gate = panel_check_gate.unreadable_gate(head, problem)
        else:
            gate = panel_check_gate.merge_conflict_gate(
                pr, head
            ) or await self._read_head_check_gate(
                trigger.repository, head, pr["base"]["ref"]
            )
        if gate.green:
            # Remember which head read green, so the panel prompts can state
            # it (only `gate.green` from this reading ever sets it).
            self._panel_checks_green[key] = head
            if self._panel_ci_holds.pop(key, None) is not None:
                log.info(
                    f"[{DAEMON_NAME}] {ref}: head {head[:9]} checks are green — "
                    f"releasing the held review panel ({source})"
                )
            return False
        self._panel_checks_green.pop(key, None)
        previous = self._panel_ci_holds.get(key)
        self._panel_ci_holds[key] = _PanelCIHold(head=head, reason=gate.reason)
        changed = previous is None or previous.head != head or previous.reason != gate.reason
        log.log(
            logging.WARNING if gate.unreadable else logging.INFO,
            f"[{DAEMON_NAME}] {ref}: review panel HELD ({source}) — "
            f"{gate.reason}. Lenses are seated once the head's checks are green"
            + ("" if changed else " (unchanged since the last look)"),
        )
        return True

    def _checks_green_head(self, trigger: SwarmTrigger, review_head: str) -> str:
        """*review_head* when the check gate read it green in this panel run.

        Empty when there was no green reading (the gate held, or this path
        never went through it) or the reading was for another head: the fact
        binds to the SHA, so a moved head states nothing.
        """
        head = _normalise_full_sha(review_head or "")
        key = (trigger.repository.casefold(), trigger.number)
        green = self._panel_checks_green.get(key, "")
        return head if head and green == head else ""

    def _panel_run_key(self, trigger: SwarmTrigger) -> tuple[str, int, str]:
        return (
            trigger.repository.casefold(),
            trigger.number,
            _normalise_full_sha(trigger.head_sha or ""),
        )

    def _panel_running(self, trigger: SwarmTrigger) -> bool:
        """True while a panel for this PR head is running in this process."""
        running = self.__dict__.setdefault("_panel_heads_running", set())
        return self._panel_run_key(trigger) in running

    async def _handle_pr(self, trigger: SwarmTrigger) -> None:
        """The PR review entrance; records the PR as running while it works.

        `_panels_running` is what lets the repeating panel sweep leave a PR
        with a panel in progress alone. The count is released in a `finally`,
        so a raise or cancellation never pins a PR as running.
        """
        key = (trigger.repository.casefold(), trigger.number)
        self._panels_running[key] = self._panels_running.get(key, 0) + 1
        try:
            await self._handle_pr_entrance(trigger)
        finally:
            remaining = self._panels_running.get(key, 1) - 1
            if remaining > 0:
                self._panels_running[key] = remaining
            else:
                self._panels_running.pop(key, None)

    async def _handle_pr_entrance(self, trigger: SwarmTrigger) -> None:
        """Run the review panel for one PR head, at most once at a time.

        A sweep or webhook that arrives while a panel for the same head is
        running is skipped: the running panel produces that head's verdict.
        The guard is cleared when the panel ends, including when it raises.
        """
        running = self.__dict__.setdefault("_panel_heads_running", set())
        key = self._panel_run_key(trigger)
        if key in running:
            log.info(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: a panel "
                f"for head {key[2][:7] or '(unknown)'} is already running — "
                f"{trigger.kind or 'trigger'} skipped"
            )
            return
        running.add(key)
        try:
            await self._handle_pr_panel(trigger)
        finally:
            running.discard(key)

    async def _handle_pr_panel(self, trigger: SwarmTrigger) -> None:
        ref = f"{trigger.repository}#{trigger.number}"
        # A green reading belongs to one panel run: never carry an earlier
        # run's reading into this one.
        self._panel_checks_green.pop(
            (trigger.repository.casefold(), trigger.number), None
        )
        # A push/reopen changes which artifact may stand. Retire stale bot
        # verdicts before any gate reads or new panel work begins. Missing SHA
        # skips safely: supersession must never guess which head is current.
        if trigger.kind in {"pr_synchronize", "pr_reopened"} and trigger.head_sha:
            await self._supersede_stale_verdicts(
                trigger.repository, trigger.number, trigger.head_sha
            )
        # Hold the panel until the head's gating checks are green. Every path
        # that seats the panel (webhook, the review sweeps, the CI-green
        # re-panel, an operator /swarm-run) enters here, so this one check
        # binds them all; the check-completion event re-drives a held PR.
        if await self._hold_panel_until_checks_green(
            trigger, source=trigger.kind or "pr"
        ):
            return
        parent = self._parent_issue_number(trigger.body, trigger.repository)
        # A PR the Apis task path delivered has a tracked task as its parent,
        # not an issue. Taken only from Apis's own delivery ledger (never the
        # PR body); None keeps the no-parent path unchanged.
        parent_task = (
            self._verified_parent_task(trigger) if parent is None else None
        )
        if parent_task:
            log.info(
                f"[{DAEMON_NAME}] {ref}: no parent issue, but Apis's delivery "
                f"ledger verifies parent task {parent_task} — no bypass notice"
            )

        # 0. Pipeline-bypass guard (ateles): a product-code PR with NO parent
        #    issue skipped the gated issue → pm/arch → Cicada path. Lanius still
        #    fails open for review below (merge stays operator-gated), but the
        #    bypass must be surfaced LOUDLY — a visible PR comment + an operator
        #    notification — instead of being silently retro-initialized as a
        #    "legacy independent fix". Best-effort; never blocks the pipeline.
        if parent is None and parent_task is None:
            bypass_files = await self._changed_files(trigger)
            if touches_product_code(bypass_files):
                log.info(
                    f"[{DAEMON_NAME}] {ref}: product-code PR with no parent "
                    "issue — surfacing pipeline bypass (review still proceeds)"
                )
                newly_surfaced = await self._post_pipeline_bypass_comment(
                    trigger
                )
                # Only ping the operator the first time the bypass is surfaced.
                # Later PR events (synchronize/label/reopen) re-enter this path
                # for the same PR and would otherwise re-notify identically.
                if newly_surfaced:
                    self.notifier.send(
                        f"PR {ref} touched product code with no parent issue — it "
                        "bypassed the gated pm/arch → Cicada pipeline. Review "
                        "proceeds; merge stays operator-gated. File the issue and "
                        "add `Closes #N`, or accept the bypass.",
                        priority=Priority.OPERATOR_DECISION,
                        handler=DAEMON_NAME,
                    )

        # 1. Lanius: enforce PR gate inheritance against the parent issue.
        _lanius_token = _token_for_agent_on_repo("lanius", trigger.repository)
        # Gate-inheritance check = a carry-forward check. It reads the parent
        # issue's gates, not the diff, so it escalates on the round and a
        # prior blocking finding only (no diff measurement).
        lanius_signals = await self._review_signals(
            trigger, measure_diff=False, detect_new_finding=False
        )
        lanius = await run_skill(
            "lanius",
            self._lanius_pr_prompt(trigger, parent, parent_task),
            github_token=_lanius_token,
            include_github_contract=True,
            # Read-only on Fly: the check reads gates and never delivers.
            github_read_only=True,
            notifier=self.notifier,
            action_class=model_tiering.ACTION_CARRY_FORWARD_CHECK,
            escalation_signals=lanius_signals,
            # Scopes a Fly job's per-job GitHub App token (ateles#1456); unused
            # on the local executor.
            repository=trigger.repository,
            task_free=True,  # an issue/PR dispatch, not a Neotoma task
        )
        verdict = parse_gate_verdict(lanius.stdout)
        # A remote run with an unknown outcome is never re-dispatched
        # (ateles#1456): it fails open into review below, like any other
        # missing verdict, instead of being retried.
        if (
            verdict is None
            and not getattr(lanius, "remote_outcome_unknown", False)
            and not getattr(lanius, "local_launch_refused", False)
        ):
            # PR-87 self-dogfood finding: Lanius sometimes replies without the
            # mandatory verdict line. One sharper retry before failing open.
            # Applies whether the skill run reported ok (verdict line simply
            # missing) or not (e.g. it crashed) — either way there has been no
            # verdict yet, and the retry is the one chance to get one before
            # the fail-open path below kicks in.
            log.warning(
                f"[{DAEMON_NAME}] {ref}: Lanius produced no verdict "
                f"(lanius.ok={lanius.ok}) — retrying once with an explicit "
                "reminder"
            )
            lanius = await run_skill(
                "lanius",
                self._lanius_pr_prompt(trigger, parent, parent_task)
                + (
                    "\n\nREMINDER: your previous attempt omitted the mandatory "
                    "final line. End with exactly `GATE_INHERITANCE: clear` or "
                    "`GATE_INHERITANCE: blocked`. If you cannot verify the "
                    "gates from here, emit `GATE_INHERITANCE: clear` — review "
                    "proceeds and merge stays operator-gated regardless."
                ),
                github_token=_lanius_token,
                include_github_contract=True,
                github_read_only=True,
                notifier=self.notifier,
                action_class=model_tiering.ACTION_CARRY_FORWARD_CHECK,
                repository=trigger.repository,
                # The retry exists because the first attempt failed to produce
                # a verdict: that is the "failed prior attempt" signal.
                escalation_signals=dataclasses.replace(
                    lanius_signals, prior_attempt_failed=True
                ),
                task_free=True,  # an issue/PR dispatch, not a Neotoma task
            )
            verdict = parse_gate_verdict(lanius.stdout)

        if getattr(lanius, "local_launch_refused", False):
            # The check was never run, which is not a missing verdict from a
            # run: it does not fail open. The panel is held for the operator.
            await self._handle_panel_session_limit(
                trigger, parent, "lanius", "", "", reason=cloud_only.FAILURE_CLASS
            )
            return

        if verdict is None:
            # The retry above promised "one sharper retry before failing open"
            # but nothing actually failed open: a still-missing verdict fell
            # through to `if verdict == "blocked"`, which None fails, so the PR
            # proceeded without gate inheritance ever resolving — and, in the
            # observed case, without a formal review ever being posted. With
            # auto-merge keyed on that formal review, the PR then sits
            # indefinitely with nothing reporting a problem.
            #
            # Observed 2026-08-09 on ateles#408: Lanius omitted the verdict, the
            # retry ran while Neotoma writes were failing (neotoma#2141), and no
            # verdict came back. The PR stayed open for two days with 0 formal
            # approvals while every check was green. A human eventually noticed.
            #
            # Fail OPEN, deliberately. `clear` means "gate inheritance did not
            # block this" — it does not approve anything. The review panel still
            # runs, the lenses still reach their own verdicts, and merge still
            # requires a formal approval. The alternative (fail closed) would
            # wedge every PR whenever the gate agent is flaky or Neotoma is
            # briefly unwell, which is a worse failure than proceeding to a
            # review that can still say no. This mirrors the guidance already
            # given to Lanius in the retry prompt.
            reason = (
                "skill run failed" if not lanius.ok else "no verdict line after retry"
            )
            log.error(
                f"[{DAEMON_NAME}] {ref}: gate inheritance unresolved ({reason}) — "
                + ("proceeding to review with an unknown verdict; task receipt "
                   "does not clear it. " if parent_task else "failing OPEN to "
                   "`clear` so the review panel still runs. ")
                + "Merge remains gated on a formal approval."
            )
            if not parent_task:
                verdict = "clear"

        # Gates Lanius reports as still-pending (from its GATE_PENDING: line on a
        # blocked verdict). Fed to select_panel so the owning lens is guaranteed
        # a seat under the cap — otherwise a carried-over gate can never clear
        # because its owning lens is never re-invoked (ateles#230 panel gap).
        pending_gates = parse_pending_gates(lanius.stdout)
        if (parent is None and parent_task and verdict == "blocked"
                and not pending_gates
                and missing_parent_issue_block(lanius.stdout)):
            # Only a block explicitly about the absent issue is resolved by
            # the task receipt. All other blocks retain their pending gates.
            log.info(
                f"[{DAEMON_NAME}] {ref}: Lanius blocked on a PR with verified "
                f"parent task {parent_task} and missing-parent-issue reason — "
                "proceeding to review"
            )
            verdict = "clear"
            pending_gates = set()
        if verdict == "blocked":
            await self._post_gate_block(
                trigger, parent, parse_pending_gates(lanius.stdout)
            )
        # Lanius reads the record's VALUE. A `signed_off` left behind by a
        # sign-off that failed after landing, or was cancelled mid-write,
        # reads as cleared to it, so its owner would never be seated to
        # re-sign it (second security run at e874537f, N2). Re-prove each one
        # from provenance and treat an unproven one as pending.
        reproved_pending, reverted_gates = await self._reprove_signed_off_gates(
            trigger.repository, parent
        )
        pending_gates |= reproved_pending
        if reverted_gates:
            # A gate that read `signed_off` is being walked back to pending:
            # say so on the PR, before any early return below, so the owner's
            # re-seating is never mistaken for a fresh review (PR #1181 ux
            # review at bf97b1a4, REQUEST_CHANGES).
            await self._surface_unverified_signed_off_gates(
                trigger,
                parent,
                reverted_gates,
                _normalise_full_sha(
                    trigger.head_sha or (await self._pr_head_sha(trigger)) or ""
                ),
            )
        if verdict == "blocked":
            # ateles#230: on the FIRST look a gate-blocked PR should skip the
            # panel — nothing has been reviewed, so there is no finding to
            # re-evaluate and running the panel would just front-run the gates.
            # But on a RE-PUSH the same skip is the autonomy hole: an author can
            # push exactly the fix a lens asked for and nothing re-evaluates it;
            # the PR sits until a human manually re-invokes the reviewer. The
            # `max_fix_rounds` contract above already assumes "the push
            # (synchronize) re-runs the panel" — this restores that for
            # externally-authored pushes too, not just Cicada's.
            #
            # SELF-CERTIFICATION BOUNDARY (ateles#230 arch §4): re-REVIEW is not
            # re-APPROVE. This re-runs the LENS AGENTS, which reach their own
            # verdicts and own their own gate_status mutations (Lanius/lens own
            # that — the dispatcher never writes gate state here, and never
            # infers sign-off from the fact that a push happened).
            if (
                self.config.auto_rereview_on_push
                and trigger.kind in _AUTO_REREVIEW_TRIGGER_KINDS
            ):
                log.info(
                    f"[{DAEMON_NAME}] {ref}: pre-impl gates open, but this is a "
                    f"{trigger.kind} — auto-re-reviewing against the new head "
                    "(ATELES_SWARM_AUTO_REREVIEW=1)"
                )
                # Fall through to the panel: the lenses re-evaluate the new head
                # and either re-affirm the block, raise a new finding, or sign
                # off. Merge stays behind APIS_AUTONOMY_AUTO_MERGE regardless.
            else:
                log.info(
                    f"[{DAEMON_NAME}] {ref}: pre-impl gates open — panel skipped"
                )
                self.notifier.send(
                    f"PR {ref} blocked by Lanius — pre-impl gates not signed off"
                    + (
                        ""
                        if trigger.kind not in _AUTO_REREVIEW_TRIGGER_KINDS
                        else " (re-push: set ATELES_SWARM_AUTO_REREVIEW=1 to "
                        "auto-re-review pushes against open gates)"
                    ),
                    priority=Priority.INFO,
                    handler=DAEMON_NAME,
                )
                return
        if not verdict:
            log.warning(
                f"[{DAEMON_NAME}] {ref}: Lanius emitted no GATE_INHERITANCE "
                "verdict — proceeding to panel (fail-open for review, "
                "merge stays gated)"
            )

        review_head = _normalise_full_sha((await self._pr_head_sha(trigger)) or "")
        if not review_head:
            await self._handle_panel_session_limit(
                trigger,
                parent,
                "panel",
                "",
                "",
                reason=(
                    GITHUB_TEMPORARILY_RATE_LIMITED
                    if self._pr_read_rate_limited(trigger.repository, trigger.number)
                    else "PR head could not be verified before review"
                ),
            )
            return

        # 2. Assemble the review panel (neotoma#1640): pre-registered agents
        #    from the parent issue ∪ diff-surface matches ∪ downstream lenses.
        changed_files = await self._changed_files(trigger)
        expectations = (
            await self._preregistered_expectations(trigger.repository, parent)
            if parent
            else {}
        )
        # Every lens the approval tool will require at this head is seated
        # (union with the picks above, never capped away), so the panel can
        # produce an approvable review without anyone running a lens by hand.
        path_required = await self._path_required_lenses(trigger)
        panel = select_panel(
            gate_contributors=set(expectations),
            changed_files=changed_files,
            max_panel=self.config.panel_max,
            pending_gates=pending_gates,
            required_lenses=path_required,
        )
        # Narrow a re-round (ruling `rereview_only_blockers_and_touched_areas`).
        # Extends the carry-forward above: a pending gate's owner is forced to
        # re-run, and every other lens re-runs only when it blocked or the fix
        # touched its area. Any failure here keeps the FULL panel.
        carried_lenses: dict[str, review_carry.Carried] = {}
        if self.config.narrow_rereview:
            selection = await self._rereview_selection(
                trigger, panel, review_head, forced=pending_gates
            )
            if selection is not None and selection.carried:
                panel = [item for item in panel if item.lens in selection.rerun]
                carried_lenses = selection.carried
                log.info(
                    f"[{DAEMON_NAME}] {ref}: narrow re-review — re-running "
                    f"{sorted(selection.rerun)}, carrying "
                    f"{ {k: v.head[:7] for k, v in carried_lenses.items()} }"
                )
                await self._post_carry_note(trigger, selection, review_head)
                if not panel:
                    # Every seated lens is carried: nothing was re-reviewed, so
                    # there is nothing to aggregate. The approval gate carries
                    # the earlier verdicts itself and names them.
                    log.info(
                        f"[{DAEMON_NAME}] {ref}: every panel lens carried — "
                        "aggregation skipped"
                    )
                    return

        reviews: list[tuple[str, str]] = []
        failed_lenses: list[tuple[str, str]] = []
        # Forward-looking (advisory) lenses that failed without a verdict.
        # Kept out of `failed_lenses`: they block nothing, so they never stop
        # the panel; they are only left out of the lens list Vanellus reads.
        failed_advisory_lenses: set[str] = set()
        # (lens, agent) for each gate owner that reported its writeback refused.
        denied_gate_writebacks: list[tuple[str, str]] = []
        # (lens, agent, error_class, observed_state) for each dispatcher-side
        # sign_off() call that failed after a clean verdict (ateles#795
        # amended ADR). Distinct from `denied_gate_writebacks` above: that
        # list is the LENS reporting its own in-session `correct()` was
        # refused; this one is the DISPATCHER's signed write failing, which
        # points at a different fix (the lens's AAuth key / the server
        # allowlist, not its MCP grant).
        failed_sign_offs: list[tuple[str, str, str, str]] = []
        # The record, read live, for the `correct` deny (Falco's second
        # security run, non-blocking finding, PR #1181): `pending_gates` is
        # Lanius's prose, which is empty on its fail-open-to-clear path, so it
        # alone left the always-seated pm owner running undenied. A failed or
        # unreadable read denies every pre-impl gate owner.
        live_gates = await self._live_gate_status(trigger.repository, parent)
        # Tiering signals, measured once per panel run (not per lens): every
        # seat reviews the same head.
        panel_signals = await self._review_signals(
            trigger, changed_files=changed_files
        )
        # (lens, agent, reason) for each gate-owning lens refused AT LAUNCH
        # (ateles#795, PR #1181 ux [BLOCKING]) — distinct from `failed_lenses`
        # below: these never ran at all, so they get the Design **BLOCKED**
        # template via `_surface_gate_launch_refusals` rather than the generic
        # incomplete-panel notice.
        gate_launch_refusals: list[tuple[str, str, str]] = []
        # (gate, agent, header, observed) for each gate-owning lens whose reply
        # was refused only for its format (PR #1181 ux review at b76b1376).
        unreadable_verdicts: list[tuple[str, str, str, str]] = []
        # pm, qa and ux in one mid-tier pass (ruling `combined_pm_qa_ux_pass`).
        # A lens whose block is missing or unreadable is simply absent here and
        # runs alone below, so the combined pass can only save work.
        combined_results: CombinedPassResults = CombinedPassResults()
        # Lenses whose prompt was return-only (decided before the run, so a
        # Mac fallback of a Fly launch is still published by the dispatcher),
        # and the expectation updates they returned.
        remote_lenses: set[str] = set()
        expectation_updates: dict[str, str] = {}
        if self.config.combined_review_pass:
            if await self._hold_panel_until_checks_green(
                trigger, source="combined_review_pass"
            ):
                return
            combined_results = await self._run_combined_pass(
                trigger,
                panel,
                expectations,
                parent,
                review_head,
                changed_files,
                pending_gates=pending_gates,
                live_gates=live_gates,
                signals=panel_signals,
                checks_green_head=self._checks_green_head(trigger, review_head),
            )
        for lens in panel:
            if lens.lens not in combined_results and await self._hold_panel_until_checks_green(
                trigger, source=f"panel_lens:{lens.lens}"
            ):
                return
            # Whether this seat's clean verdict is signed for its gate, decided
            # from the LIVE record (and the pre-panel re-proof), never from
            # Lanius's report: Lanius reports the pre-impl gates only, so qa
            # (Phoenicurus) and legal (Buteo) could never clear once the
            # `correct` deny took away their own writes (#1181 known gap).
            signs_gate = bool(parent) and gate_awaits_sign_off(
                lens.gate, live_gates, unproven=reverted_gates
            )
            # QE3: the qa lens (Phoenicurus) authors + runs an eval, so it needs a
            # writable PR-branch checkout as its cwd. Other lenses stay diff-only
            # (cwd=None). Best-effort: prep failure → diff-only fallback, no stall.
            qa_worktree: str | None = None
            if lens.agent == "phoenicurus" and lens.lens not in combined_results:
                qa_worktree = await prepare_pr_worktree(
                    trigger.repository, trigger.number, lens.agent
                )
            return_only = _lens_return_only_on_fly(lens)
            try:
                result = combined_results.get(lens.lens) or await run_skill(
                    lens.agent,
                    self._panelist_prompt(
                        trigger,
                        lens,
                        expectations.get(lens.agent, ""),
                        parent,
                        has_worktree=bool(qa_worktree),
                        owns_pending_gate=lens.lens in pending_gates,
                        changed_files=changed_files,
                        reviewed_head=review_head,
                        read_only=return_only,
                    ),
                    github_token=_token_for_agent_on_repo(
                        lens.agent, trigger.repository
                    ),
                    include_github_contract=True,
                    notifier=self.notifier,
                    cwd=qa_worktree,
                    preferred_provider=resolve_lens_provider(
                        lens, available_providers=await usable_providers_async()
                    ),
                    # ateles#795: the gate-owner `correct` deny. True when the
                    # live record shows this lens's pre-impl gate not cleared,
                    # when that record could not be read, or when Lanius
                    # reported the gate pending (`gate_owner_tool_deny`).
                    owns_pending_gate=gate_owner_tool_deny(
                        lens.gate,
                        live_gates,
                        reported_pending=lens.lens in pending_gates,
                    ),
                    # Every panel seat is denied `correct`, not only a gate
                    # owner (dispatcher security run at e874537f, BLOCKING
                    # `incomplete_class_sweep`): advisory seats and owners
                    # re-seated after their gate cleared held the Neotoma
                    # wildcard over the shared bearer too.
                    seated_reviewer=True,
                    # Read-only on Fly: a lens reviews and never delivers.
                    github_read_only=True,
                    # The PR's repository: a Fly job's read-only GitHub token
                    # is scoped to it, and is refused without one.
                    repository=trigger.repository,
                    action_class=model_tiering.lens_review_class(lens.lens),
                    escalation_signals=panel_signals,
                    task_free=True,  # an issue/PR dispatch, not a Neotoma task
                )
            finally:
                await cleanup_pr_worktree(qa_worktree)
            if return_only and lens.lens not in combined_results:
                result, returned_update = unwrap_returned_review(
                    result, lens.agent, lens.lens, review_head
                )
                if result.ok:
                    remote_lenses.add(lens.lens)
                    if returned_update:
                        expectation_updates[lens.lens] = returned_update
            elif lens.lens in combined_results.remote_lenses:
                # Already unwrapped and posted by the combined pass.
                remote_lenses.add(lens.lens)
                combined_update = combined_results.expectation_updates.get(lens.lens)
                if combined_update:
                    expectation_updates[lens.lens] = combined_update
            if result.ok:
                reviews.append((lens.lens, result.stdout))
                # ateles#795 amended ADR: the dispatcher — not the lens's own
                # MCP session — makes the system-of-record gate write, SIGNED
                # as the lens. Only for a lens that (a) owns a pending gate and
                # (b) `sign_off_is_warranted` finds an explicit CLEAR verdict
                # token this round (Falco's CONFIRMED BLOCKING finding, PR
                # #1181: the old `body_has_blocking_findings(result.stdout)`
                # check alone treats an empty or unparseable stdout, or a
                # `**BLOCKED**`/`**REQUEST_CHANGES**` verdict carrying no
                # `[BLOCKING]`-marked line, as clean). A failed sign_off does
                # not fail the panel: the review itself succeeded, and the
                # gate simply stays pending for the next round, which is the
                # pre-existing degraded state (never a NEW failure mode) — but
                # it IS surfaced, never swallowed silently.
                if signs_gate:
                    if not sign_off_is_warranted(
                        result.stdout, lens_agent=lens.agent
                    ):
                        log.info(
                            f"[{DAEMON_NAME}] {ref}: {lens.lens} verdict is "
                            "not an explicit clear (blocked/unparseable/"
                            "blocking finding) — leaving gate pending, no "
                            "sign_off attempted"
                        )
                        if gate_verdict_format_rejected(
                            result.stdout, lens_agent=lens.agent
                        ):
                            unreadable_verdicts.append(
                                (
                                    lens.gate,
                                    lens.agent,
                                    attribution_header(
                                        lens.agent, f"{lens.lens} lens panelist"
                                    ),
                                    describe_gate_verdict_position(
                                        result.stdout, lens_agent=lens.agent
                                    ),
                                )
                            )
                    else:
                        store = IssueGateStore(
                            self.config.neotoma_base_url,
                            self.config.neotoma_token,
                        )
                        sign_off_outcome = await store.sign_off(
                            trigger.repository,
                            parent,
                            lens.gate,
                            lens.agent,
                            review_head,
                        )
                        if sign_off_outcome.ok:
                            log.info(
                                f"[{DAEMON_NAME}] "
                                f"{describe_sign_off_success(ref, sign_off_outcome)}"
                            )
                        else:
                            log.error(
                                f"[{DAEMON_NAME}] {ref}: sign_off FAILED for "
                                f"gate {lens.gate} lens {lens.agent}: "
                                f"{sign_off_failure_class(sign_off_outcome.error)} "
                                f"(gate re-read as "
                                f"{sign_off_outcome.observed_state!r})"
                            )
                            failed_sign_offs.append(
                                (
                                    lens.lens,
                                    lens.agent,
                                    sign_off_outcome.error,
                                    sign_off_outcome.observed_state,
                                )
                            )
            else:
                failure_class = review_failure_class(result)
                # ateles#795 / PR #1181 ux review [BLOCKING]: a gate-owning
                # lens refused AT LAUNCH (never ran) must carry the same
                # Design **BLOCKED** contract as a failed sign_off, not the
                # generic "Review incomplete" prose `_handle_panel_session_
                # limit` posts for every other incomplete-panel cause. Only
                # for a lens that actually OWNS the pending gate — an
                # advisory lens hitting the same class has no gate riding on
                # it, so it stays on the existing generic path.
                if (
                    (lens.lens in pending_gates or signs_gate)
                    and failure_class in GATE_LAUNCH_REFUSAL_CLASSES
                ):
                    gate_launch_refusals.append(
                        (lens.lens, lens.agent, failure_class)
                    )
                elif lens.forward_looking and not (
                    lens.lens in pending_gates or signs_gate
                ):
                    # An advisory (forward-looking) lens blocks nothing and
                    # routes its output to its own queue, so its failure must
                    # not stop a review whose blocking lenses all completed
                    # (6 November 2026: three PRs stopped on the `content`
                    # lens). Logged, left out of the roll-up, never a pass for
                    # any blocking lens.
                    failed_advisory_lenses.add(lens.lens)
                    log.warning(
                        f"[{DAEMON_NAME}] {ref}: advisory lens {lens.lens} "
                        f"({lens.agent}) failed ({failure_class}) — not "
                        "blocking; the panel continues without it"
                    )
                else:
                    failed_lenses.append((lens.lens, failure_class))
            # ateles#795: a lens that owns a gate and reports its own writeback
            # was refused must not leave the gate merely `pending`. Recorded per
            # lens here, surfaced on the PR below, so "silenced" is legible as
            # something other than "not yet reviewed".
            if (lens.lens in pending_gates or signs_gate) and detect_gate_writeback_denial(
                result.stdout, result.stderr
            ):
                denied_gate_writebacks.append((lens.lens, lens.agent))

        # 2a-bis. Surface any denied gate writeback as an explicit PR failure.
        if denied_gate_writebacks:
            await self._surface_denied_gate_writebacks(
                trigger, parent, denied_gate_writebacks
            )
        # 2a-ter. Surface any failed dispatcher-side sign_off (ateles#795
        # amended ADR) — a clean verdict whose SIGNED write did not land.
        if failed_sign_offs:
            await self._surface_failed_sign_offs(
                trigger, parent, failed_sign_offs
            )
        # 2a-quater. Surface any gate-owning lens refused at launch (ateles#795,
        # PR #1181 ux [BLOCKING]) — no verdict, no writeback attempt, review
        # never ran.
        if gate_launch_refusals:
            await self._surface_gate_launch_refusals(
                trigger, parent, gate_launch_refusals
            )
        # 2a-quinquies. Surface any gate verdict refused only for its format
        # (PR #1181 ux review at b76b1376) — the lens blocked nothing, and its
        # verdict is not where the dispatcher reads it.
        if unreadable_verdicts:
            await self._surface_unreadable_gate_verdicts(
                trigger, parent, unreadable_verdicts, review_head
            )

        # 2b. Persist the captured reviews and backfill any review:<lens>
        #     comment the panelist could not post itself (PR-87 self-dogfood
        #     findings: stdout was the only copy, and Vanellus aggregates
        #     from the PR comments).
        durable_review_state: bool | None = None
        if reviews:
            agents_by_lens = {p.lens: p.agent for p in panel}
            durable_review_state = await self._persist_panel_reviews(
                trigger,
                reviews,
                agents_by_lens,
                reviewed_head=review_head,
            )
            await self._post_missing_panel_comments(
                trigger,
                reviews,
                agents_by_lens,
                reviewed_head=review_head,
                remote_lenses=frozenset(remote_lenses),
            )
            await self._publish_expectation_updates(
                trigger, parent, expectation_updates, agents_by_lens
            )

        if failed_lenses:
            await self._handle_panel_session_limit(
                trigger,
                parent,
                ", ".join(lens for lens, _ in failed_lenses),
                "",
                "",
                reason=incomplete_panel_reason(
                    [failure for _, failure in failed_lenses]
                ),
                completed_lenses=tuple(lens for lens, _ in reviews),
                failed_lenses=tuple(failed_lenses),
            )
            return

        # ateles#795 / PR #1181 ux review: a gate-owning lens refused at
        # launch already got its own **BLOCKED** surface above — but the
        # panel is still INCOMPLETE (that gate's lens never ran), so the
        # dispatcher must stop here exactly as the generic incomplete-panel
        # path does, rather than falling through to merge-authorization with
        # a hole in the panel.
        if gate_launch_refusals:
            return

        if durable_review_state is False:
            await self._handle_panel_session_limit(
                trigger,
                parent,
                "panel",
                "",
                "",
                reason="durable exact-head review read-back failed",
            )
            return

        # 3. Learning pass (ateles#82): systemic findings → operator-gated
        #    proposed_skill_update entities.
        proposals = propose_skill_updates(reviews, pr_ref=ref)
        if proposals:
            digest = content_digest(proposals)
            store_result = await self._store_entities(
                proposals,
                idempotency_key=(
                    f"learning-{ref}-{trigger.delivery_id}-{digest}"
                ),
            )
            first = proposals[0]
            finding_label = first.get("finding_category") or first.get("title", "")
            proposed_rule = first.get("proposed_rule") or first.get("title", "")
            stored_ids: list[str] = []
            if store_result:
                for ent in store_result.get("entities", []):
                    eid = ent.get("entity_id")
                    if eid:
                        stored_ids.append(eid)
            approve_bits: list[str] = []
            if trigger.html_url:
                approve_bits.append(f"PR: {trigger.html_url}")
            if stored_ids:
                approve_bits.append(
                    "proposed_skill_update entity id(s): "
                    + ", ".join(stored_ids)
                )
            approve_bits.append(
                "Approve the proposed_skill_update record(s) in Neotoma when ready."
            )
            email_eligible = bool(trigger.html_url or stored_ids)
            self.notifier.send(
                f"{len(proposals)} systemic review finding(s) on {ref} — "
                f"proposed skill update(s) await operator approval.\n"
                f"Finding: {finding_label}\n"
                f"Proposed rule: {proposed_rule}\n"
                + "\n".join(approve_bits),
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
                dedupe_key=f"skill-updates:{ref}:{digest}",
                email_eligible=email_eligible,
            )

        # 3b. ateles#795: re-read gate_status from the record before the merge
        #     decision. `pending_gates` above is a PRE-panel snapshot, and the
        #     panel is what clears gates — see _refresh_pending_gates.
        pending_gates = await self._refresh_pending_gates(
            trigger.repository,
            parent,
            pending_gates,
            trigger=trigger,
            head=review_head,
        )
        # A failed sign_off is NOT a cleared gate, whatever that re-read shows
        # (Falco's second security run, BLOCKING B2, PR #1181): the record can
        # read `signed_off` after a sign-off whose compensating restore could
        # not be confirmed. Put every such gate back before merge
        # authorization is judged.
        failed_gates = {lens_name for lens_name, *_ in failed_sign_offs}
        if failed_gates - pending_gates:
            log.error(
                f"[{DAEMON_NAME}] {ref}: gate(s) "
                f"{', '.join(sorted(failed_gates - pending_gates))} read cleared "
                "on re-read but their sign_off failed this round — held pending "
                "for merge authorization"
            )
        pending_gates = pending_gates | failed_gates

        # 4. Vanellus aggregates panel verdicts. Merge is operator-gated
        #    unless APIS_AUTONOMY_AUTO_MERGE=1 (ateles#80 guardrail).
        aggregation_started_at = datetime.now(timezone.utc)
        aggregation_head = _normalise_full_sha(
            (await self._pr_head_sha(trigger)) or ""
        )
        if not review_head or aggregation_head != review_head:
            # Only an unread head may be a rate limit; a head that was read and
            # differs really changed, and still stops the panel.
            rate_limited = not aggregation_head and self._pr_read_rate_limited(
                trigger.repository, trigger.number
            )
            await self._handle_panel_session_limit(
                trigger, parent, "panel", "", "",
                reason=(
                    GITHUB_TEMPORARILY_RATE_LIMITED
                    if rate_limited
                    else "PR head changed during review or could not be verified"
                ),
            )
            return
        vanellus_result = await run_skill(
            "vanellus",
            self._vanellus_prompt(
                trigger,
                parent,
                [p.lens for p in panel if p.lens not in failed_advisory_lenses],
                reviews,
                pending_gates=pending_gates,
                reviewed_head=review_head,
                **({"carried": carried_lenses} if carried_lenses else {}),
                **({"parent_task": parent_task} if parent_task else {}),
                **(
                    {"checks_green_head": green_head}
                    if (green_head := self._checks_green_head(trigger, aggregation_head))
                    else {}
                ),
            ),
            github_token=_token_for_agent_on_repo("vanellus", trigger.repository),
            include_github_contract=True,
            notifier=self.notifier,
            # Not a class the ruling names: left unmapped, so it runs at top.
            action_class=model_tiering.ACTION_PANEL_AGGREGATION,
            escalation_signals=panel_signals,
            task_free=True,  # an issue/PR dispatch, not a Neotoma task
        )

        # 4a-0. Session/usage-limit guard (checked BEFORE auth, since a limit
        #     message can co-occur with auth-ish prose): the aggregation's claude
        #     call was throttled, not un-authenticated. Its "verdict" is just the
        #     limit notice. Post a truthful REVIEW-INCOMPLETE marker (never a stub
        #     that reads like a verdict) and schedule a resume after the reset,
        #     rather than paging the operator to fix nothing.
        #
        #     A successful run whose STDOUT carries Vanellus's verdict at the
        #     fixed position (`lens_own_verdict`: the steward's header, the
        #     verdict line directly under it) is a review, so neither detector
        #     reads its stdout: a roll-up that discusses rate limits or a 401
        #     would otherwise match the broad signatures, defer, and match
        #     again on every resume. A verdict token anywhere else does not
        #     count, so a provider diagnostic carrying an incidental token is
        #     still detected. Both detectors read STDERR on the review path
        #     (subject to the stderr rule below), since a zero-exit run can
        #     carry a real limit or auth diagnostic there; a verdict token found only in stderr is not a
        #     verdict. Output with no fixed-position verdict, and any failed
        #     run, is checked on both streams as before.
        #
        #     A successful run whose stdout lacks that form but which POSTED
        #     its aggregation comment for this head during this run, with the
        #     verdict at the fixed position of that comment
        #     (`posted_comment_own_verdict`), is a review too: a run that
        #     posts its own comment often ends with a summary of it in stdout
        #     (seen on #1635 and #1645, both deferred ~3h because their
        #     findings were about retry limits). The comment is read only
        #     when stdout or stderr would otherwise match a detector.
        #
        #     When the run is accepted on that posted comment, the comment's
        #     verdict is the conclusion: step 5 reads it back from the comment
        #     and never parses stdout, whose summary may mention another token.
        #
        #     Stderr (ateles task ent_79097958658a23663f0ad586): `codex exec`
        #     prints only its final message to stdout; its stderr carries the
        #     prompt and session text, which on a clean exit-0 run can quote
        #     "rate limit resets" twice. So two rules decide whether the
        #     detectors read stderr (`review_detector_stderr`): a successful
        #     run that posted its verdict for this head during this run is a
        #     finished review from any provider, and its stderr is not read;
        #     a successful Codex run's stderr is never read (a real Codex
        #     limit fails the run, so it is still caught). Failed runs, and
        #     successful runs from other providers with no posted verdict,
        #     read stderr as before. The posted-verdict check therefore runs
        #     whenever EITHER stream would match a detector.
        stdout_has_own_verdict = (
            lens_own_verdict(vanellus_result.stdout, lens_agent="vanellus")
            is not None
        )
        stdout_matches = detect_session_limit(
            vanellus_result.stdout
        ) or detect_auth_failure(vanellus_result.stdout)
        stderr_matches = detect_session_limit(
            vanellus_result.stderr
        ) or detect_auth_failure(vanellus_result.stderr)
        posted_verdict_this_run = (
            vanellus_result.ok
            and (stdout_matches or stderr_matches)
            and await self._vanellus_posted_verdict_this_run(
                trigger,
                head_sha=review_head,
                started_at=aggregation_started_at,
            )
        )
        accepted_on_posted_comment = (
            posted_verdict_this_run and not stdout_has_own_verdict and stdout_matches
        )
        aggregation_is_review = vanellus_result.ok and (
            stdout_has_own_verdict or accepted_on_posted_comment
        )
        detector_stdout = "" if aggregation_is_review else vanellus_result.stdout
        detector_stderr = review_detector_stderr(
            vanellus_result, posted_verdict_this_run=posted_verdict_this_run
        )
        if detect_session_limit(detector_stdout, detector_stderr):
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: "
                "vanellus usage-limit detector matched on "
                f"{_matched_streams(detect_session_limit, detector_stdout, detector_stderr)}"
            )
            await self._handle_panel_session_limit(
                trigger, parent, "vanellus",
                vanellus_result.stdout, vanellus_result.stderr,
            )
            return
        # 4a. Credential-expiry guard: if the aggregation's claude call failed
        #     auth (expired OAuth / missing ANTHROPIC_API_KEY), its "verdict" is
        #     just the 401. Reframe it as an infra failure and page the operator
        #     to re-auth, rather than posting the raw error as a review.
        if detect_auth_failure(detector_stdout, detector_stderr):
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: "
                "vanellus auth-failure detector matched on "
                f"{_matched_streams(detect_auth_failure, detector_stdout, detector_stderr)}"
            )
            await self._handle_panel_auth_failure(trigger, "vanellus")
            return
        if not vanellus_result.ok:
            # No current invocation verdict exists. Historical issue comments
            # cannot turn provider exhaustion or process failure into a review.
            failure = review_failure_class(vanellus_result)
            reason = (
                incomplete_panel_reason([failure])
                if failure in _SELF_CLEARING_FAILURE_CLASSES
                else failure
                if failure == cloud_only.FAILURE_CLASS
                else "review execution failure"
            )
            await self._handle_panel_session_limit(
                trigger, parent, "vanellus", "", vanellus_result.error,
                reason=reason,
            )
            return

        # 4b. Dispatcher fallback: if Vanellus's own gh comment did not land
        #     on the PR, post the captured stdout ourselves (mirrors
        #     _post_missing_panel_comments for the aggregation step).
        await self._post_missing_vanellus_comment(
            trigger, vanellus_result, reviewed_head=review_head
        )

        # 5. Act on the verdict — this is the loop closure. Previously the
        #    dispatcher filed a merge checkpoint here UNCONDITIONALLY, ignoring
        #    whether the panel actually blocked. Now:
        #      REQUEST_CHANGES/BLOCKED/unparseable → route findings back for a
        #        fix (lens agents propose, Cicada implements), bounded by
        #        max_fix_rounds; a Cicada push re-runs this whole handler.
        #      APPROVE/COMMENT → readiness gate: only signal merge-ready when
        #        required CI is also green.
        #    The verdict is read from stdout when present, else recovered from
        #    the durable aggregation comment on the PR (ateles#292) — Vanellus
        #    posts the verdict reliably but repeats it in stdout only ~25% of
        #    the time, and a missed token silently downgrades a REQUEST_CHANGES
        #    to an inert COMMENT on GitHub.
        #    When the run was accepted on its posted comment (step 4a-0), that
        #    comment is the conclusion: its verdict, and its body, drive the
        #    formal review and the routing below, and stdout is not parsed.
        review_body = vanellus_result.stdout
        if accepted_on_posted_comment:
            verdict, posted_body = await self._resolve_posted_review_verdict(
                trigger, vanellus_result.stdout,
                expected_head=aggregation_head,
                started_at=aggregation_started_at,
            )
            used_comment_fallback = False
            if posted_body is not None:
                review_body = posted_body
        else:
            verdict, used_comment_fallback = await self._resolve_review_verdict(
                trigger, vanellus_result.stdout,
                expected_head=aggregation_head, started_at=aggregation_started_at,
            )
        if verdict is None:
            await self._handle_panel_session_limit(
                trigger, parent, "vanellus", "", "",
                reason="no verified current-head verdict",
            )
            return
        if used_comment_fallback:
            log.info(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: verdict "
                f"recovered via comment fallback (stdout omitted it) — {verdict!r}"
            )

        # 5a. Emit the verdict as a NATIVE GitHub Review (ateles#241) before
        #     branching, so it lands on BOTH paths — a REQUEST_CHANGES that
        #     routes findings back is exactly as worth recording in GitHub's
        #     review state as an APPROVE that proceeds. Best-effort: a failure
        #     here must not change the routing decision below, which remains
        #     driven by the parsed verdict.
        binding_receipt = await self._emit_formal_review(
            trigger, verdict, review_body, reviewed_head=aggregation_head
        )

        # 5b. ateles#565: a merge the steward was AUTHORIZED to perform and
        #     could not. On PR #452 that refusal (a local permission classifier
        #     denying the Bash tool) was written only into a review body, so it
        #     reached nobody and the PR sat APPROVED and CLEAN for eleven days.
        #     Escalate it as a blocker — the operator is the only party who can
        #     act on it. Best-effort, before the routing branch so it fires on
        #     BOTH paths.
        refusal = parse_merge_refusal(vanellus_result.stdout)
        if refusal:
            self.record_merge_refusal(
                repository=trigger.repository,
                number=trigger.number,
                reason=refusal,
                auto_merge=self.config.auto_merge,
            )

        # 5c. Route or gate. Reads the same body the formal review above read, via
        #     the same predicate, so the two surfaces cannot disagree about the
        #     same blocker: branching on the token alone let a `**COMMENT**` above
        #     a `[BLOCKING]` finding block the PR on GitHub while the dispatcher
        #     told the operator it was merge-ready.
        if review_blocks_merge(verdict, review_body):
            await self._route_blocking_findings(
                trigger,
                parent,
                reviews,
                verdict,
                reviewed_head=review_head,
            )
            return

        # A clear model verdict is not a merge-readiness control until GitHub
        # confirms that the distinct Vanellus principal posted an APPROVED
        # review against the exact head the panel judged.  A missing token,
        # same-principal identity, rejected POST, stale head, or mismatched
        # readback all hold here.  Routing blockers remains independent above.
        proves_approval = getattr(binding_receipt, "proves_approval", None)
        if not (
            callable(proves_approval)
            and proves_approval(
                head_sha=aggregation_head,
                pr_author=trigger.author or "",
            )
        ):
            log.error(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: clear "
                "panel verdict lacks a verified exact-head APPROVED receipt "
                "from the distinct Vanellus principal — merge readiness held"
            )
            # Reason-specific emit aborts already claim binding-review-{reason};
            # do not also claim binding-review-unverified or re-page.
            # Claim is the GitHub marker; notifier.send always runs (notifier
            # dedupe owns once-per-condition) — same contract as
            # process-blocked / unparseable / auto-fix-exhausted.
            if not await self._binding_review_escalation_already_claimed(trigger):
                await self._claim_escalation(
                    trigger, "binding-review-unverified"
                )
                self.notifier.send(
                    f"PR {trigger.repository}#{trigger.number}: standing "
                    "self-review defect (ateles#1139 — reviewer token must "
                    "differ from PR author): GitHub did not confirm an "
                    "exact-head APPROVED review from a distinct binding "
                    "principal. "
                    "https://github.com/markmhendrickson/ateles/issues/1139 "
                    "— merge readiness is held closed.",
                    priority=Priority.OPERATOR_DECISION,
                    handler=DAEMON_NAME,
                    dedupe_key="self-review-refused",
                )
            return

        self.notifier.clear_dedupe("self-review-refused")

        # Close the receipt-to-readiness race.  The formal-review path checked
        # the live head before posting, but a push can land after that GET and
        # after GitHub returns the review readback.  Re-read immediately before
        # readiness and invalidate the now-stale receipt on any mismatch.
        readiness_head = _normalise_full_sha(
            (await self._pr_head_sha(trigger)) or ""
        )
        if readiness_head != aggregation_head:
            await self._handle_panel_session_limit(
                trigger,
                parent,
                "panel",
                "",
                "",
                reason=(
                    "PR head changed after binding review or could not be "
                    "verified before merge readiness"
                ),
            )
            return

        await self._gate_merge_readiness(
            trigger,
            parent,
            panel,
            reviewed_head=aggregation_head,
            binding_receipt=binding_receipt,
            pr_author=trigger.author or "",
        )

    def _log_binding_review_not_submitted(
        self,
        ref: str,
        reason: str,
        *,
        fields: str = "",
        hint: str,
    ) -> None:
        log.error(
            f"[{DAEMON_NAME}] {ref}: review_not_submitted reason={reason} "
            f"{fields} review_gate=not_satisfied hint={hint}"
        )

    async def _binding_review_escalation_already_claimed(
        self, trigger: SwarmTrigger
    ) -> bool:
        """True when any ``binding-review-*`` escalation marker exists on the PR."""
        marker_prefix = "<!-- apis-escalated:binding-review-"
        list_url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}/comments"
        )
        headers = self._github_headers(trigger.repository)
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    list_url, params={"per_page": 100}, headers=headers
                )
                resp.raise_for_status()
                for comment in resp.json():
                    if marker_prefix in comment.get("body", ""):
                        return True
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: "
                f"binding-review escalation probe failed ({exc}) — "
                "assuming not claimed"
            )
        return False

    async def _abort_binding_review(
        self,
        trigger: SwarmTrigger,
        reason: str,
        *,
        fields: str = "",
        hint: str,
        escalation_detail: str | None = None,
    ) -> None:
        ref = f"{trigger.repository}#{trigger.number}"
        self._log_binding_review_not_submitted(
            ref, reason, fields=fields, hint=hint
        )
        await self._claim_escalation(
            trigger,
            f"binding-review-{reason}",
            detail=escalation_detail,
        )

    async def _emit_formal_review(
        self, t: SwarmTrigger, verdict: str | None, body: str,
        *, reviewed_head: str | None = None,
    ) -> ReviewBindingReceipt | None:
        """Post the aggregated panel verdict as a native GitHub Review.

        This is ateles#241: the swarm's verdicts previously existed only as prose
        in an issue comment, so GitHub's own review state stayed empty and branch
        protection had nothing to enforce. Emitting a real review event puts the
        verdict where GitHub (and a human scanning the PR) can see it.

        Deliberately dispatcher-side rather than agent-side: headless panelists
        routinely fail their own `gh` calls, and of the lens agents only Vanellus
        and Waxwing even hold `gh pr review` grants.

        Binding events (APPROVE / REQUEST_CHANGES) use the reviewer GitHub App
        installation token when ``ATELES_REVIEWER_APP_*`` is configured, else
        ``VANELLUS_AGENT_PAT``.  Shared author tokens are never used.  The
        dispatcher verifies distinct principal, live head, posts that
        commit_id, then reads the created review back.  Only that readback
        produces a :class:`ReviewBindingReceipt`.

        Best-effort for routing — returns None on any failure and never raises.
        A blocking verdict still routes findings, but a clear verdict cannot
        enter merge-readiness without a verified APPROVED receipt.
        """
        # ateles#595: the body, not the self-reported token, is the authority on
        # whether this review blocks. A `**COMMENT**` above a `[BLOCKING]`
        # finding must reach reviewDecision as REQUEST_CHANGES.
        event = verdict_to_review_event(verdict, body=body)
        ref = f"{t.repository}#{t.number}"
        url = f"https://api.github.com/repos/{t.repository}/pulls/{t.number}/reviews"
        # Prefer the head the panel actually judged (#993 reviewed_head), then
        # the trigger SHA, then a live PR lookup. Always require a normalised
        # commit_id (#764) — never post an unpinned formal review.
        head_sha = _normalise_full_sha(reviewed_head or "")
        if not head_sha:
            head_sha = _normalise_full_sha(t.head_sha)
        if not head_sha:
            head_sha = _normalise_full_sha((await self._pr_head_sha(t)) or "")
        if not head_sha:
            log.warning(
                f"[{DAEMON_NAME}] current head unavailable — formal review "
                f"skipped for {ref} rather than posting an unpinned verdict"
            )
            return None

        async def review_payload() -> dict:
            # The event is read from the full body above. The body is chosen
            # here, at the POST: the private-review decision is re-read after
            # every credential and PR read, so a flag added during them still
            # withholds the text. On a PR that is not PUBLIC the review
            # carries only the verdict token.
            answer = await self._reviewer_text_answer(t, "formal review body")
            chosen = body if answer.may_post_reviewer_text else neutral_review_body(verdict)
            # GitHub rejects a bodyless REQUEST_CHANGES/COMMENT (only APPROVE
            # may be bodyless), so always carry text.
            text = (chosen or "").strip() or (
                f"Aggregated swarm panel verdict: {verdict or 'unparseable'}."
            )
            return {"event": event, "body": text[:65000], "commit_id": head_sha}

        binding_event = event in {
            _REVIEW_EVENT_APPROVE,
            _REVIEW_EVENT_REQUEST_CHANGES,
        }
        if not binding_event:
            token = await self._github_write_token(t.repository)
            if not token:
                self._log_write_skipped("formal review", t.repository, ref)
                return None
            headers = {
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
            }
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    resp = await client.post(
                        url, json=await review_payload(), headers=headers
                    )
                    if resp.status_code >= 400:
                        detail = (resp.text or "")[:240]
                        raise RuntimeError(f"HTTP {resp.status_code}: {detail}")
                    review_id = _normalise_github_review_id(
                        (resp.json() or {}).get("id")
                    )
                    log.info(
                        f"[{DAEMON_NAME}] posted formal GitHub review {event} "
                        f"on {ref} (id={review_id}, verdict={verdict})"
                    )
                    return None
            except Exception as exc:
                log.warning(
                    f"[{DAEMON_NAME}] formal review post failed on {ref} "
                    f"({event}): {exc}"
                )
                return None

        credential_mode = _binding_review_credential_mode()
        if credential_mode == "unset":
            await self._abort_binding_review(
                t,
                "unset",
                fields="credential=ATELES_REVIEWER_APP_ID|VANELLUS_AGENT_PAT",
                hint=(
                    "set ATELES_REVIEWER_APP_ID+ATELES_REVIEWER_APP_PRIVATE_KEY "
                    "(preferred) or VANELLUS_AGENT_PAT in secrets manifest"
                ),
            )
            return None

        principal = "bot" if credential_mode == "app" else "pat"
        pat_reviewer_login = ""
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                if credential_mode == "app":
                    token = await _mint_reviewer_app_installation_token(
                        t.repository, client
                    )
                    if not token:
                        await self._abort_binding_review(
                            t,
                            "app_mint_failed",
                            hint=(
                                "verify ATELES_REVIEWER_APP_PRIVATE_KEY is valid "
                                "PEM and the App is installed on this repo; check "
                                "ATELES_REVIEWER_APP_INSTALLATION_ID if set"
                            ),
                            escalation_detail=(
                                f"Binding review not submitted (`reason=app_mint_failed`) "
                                f"on PR #{t.number}. Fix: verify the reviewer App's "
                                "private key and installation. No approval will be "
                                "attempted with the author's own token."
                            ),
                        )
                        return None
                else:
                    token = (os.environ.get("VANELLUS_AGENT_PAT") or "").strip()
                    headers_pat = {
                        "Accept": "application/vnd.github+json",
                        "Authorization": f"Bearer {token}",
                    }
                    identity_resp = await client.get(
                        "https://api.github.com/user", headers=headers_pat
                    )
                    if identity_resp.status_code >= 400:
                        await self._abort_binding_review(
                            t,
                            "readback fail",
                            fields="expected_head="
                            f"{head_sha} got=unreadable_pat_identity",
                            hint=(
                                "review row did not match expected principal/head "
                                "— check App installation token has pull-request "
                                "write scope"
                            ),
                        )
                        return None
                    pat_reviewer_login = str(
                        (identity_resp.json() or {}).get("login") or ""
                    )
                    if not pat_reviewer_login:
                        await self._abort_binding_review(
                            t,
                            "readback fail",
                            fields=f"expected_head={head_sha} got=empty_pat_login",
                            hint=(
                                "review row did not match expected principal/head "
                                "— check App installation token has pull-request "
                                "write scope"
                            ),
                        )
                        return None

                headers = {
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                }
                pr_resp = await client.get(
                    f"https://api.github.com/repos/{t.repository}/pulls/"
                    f"{t.number}",
                    headers=headers,
                )
                if pr_resp.status_code >= 400:
                    await self._abort_binding_review(
                        t,
                        "readback fail",
                        fields=f"expected_head={head_sha} got=pr_unreadable",
                        hint=(
                            "review row did not match expected principal/head "
                            "— check App installation token has pull-request "
                            "write scope"
                        ),
                    )
                    return None
                pr = pr_resp.json() or {}
                pr_state = str(pr.get("state") or "").lower()
                if pr_state != "open" or pr.get("merged_at"):
                    await self._abort_binding_review(
                        t,
                        "pr_closed",
                        hint="no action — review not applicable to closed PR",
                    )
                    return None
                live_head = _normalise_full_sha(
                    str((pr.get("head") or {}).get("sha") or "")
                )
                pr_author = str((pr.get("user") or {}).get("login") or "")
                if live_head != head_sha:
                    self._log_binding_review_not_submitted(
                        ref,
                        "readback fail",
                        fields=(
                            f"expected_head={head_sha} got={live_head or 'unreadable'} "
                            "head changed"
                        ),
                        hint=(
                            "review row did not match expected principal/head "
                            "— check App installation token has pull-request "
                            "write scope"
                        ),
                    )
                    await self._claim_escalation(t, "binding-review-readback fail")
                    return None
                if not pr_author:
                    await self._abort_binding_review(
                        t,
                        "readback fail",
                        fields=f"expected_head={head_sha} got=missing_pr_author",
                        hint=(
                            "review row did not match expected principal/head "
                            "— check App installation token has pull-request "
                            "write scope"
                        ),
                    )
                    return None
                if (
                    credential_mode == "pat"
                    and pat_reviewer_login.casefold() == pr_author.casefold()
                ):
                    await self._abort_binding_review(
                        t,
                        "same_login",
                        fields=(
                            f"reviewer_login={pat_reviewer_login} "
                            f"author_login={pr_author}"
                        ),
                        hint=(
                            "configure a reviewer identity distinct from the author "
                            "— see docs/agents/vanellus.md#binding-review"
                        ),
                    )
                    return None

                resp = await client.post(
                    url, json=await review_payload(), headers=headers
                )
                if resp.status_code == 422:
                    body_text = resp.text or ""
                    lower = body_text.casefold()
                    if "own pull request" in lower or "your own pull" in lower:
                        await self._abort_binding_review(
                            t,
                            "same_login",
                            fields=(
                                f"reviewer_login={pat_reviewer_login or pr_author} "
                                f"author_login={pr_author}"
                            ),
                            hint=(
                                "configure a reviewer identity distinct from the "
                                "author — see docs/agents/vanellus.md#binding-review"
                            ),
                        )
                        return None
                    if "closed" in lower or "merged" in lower:
                        await self._abort_binding_review(
                            t,
                            "pr_closed",
                            hint="no action — review not applicable to closed PR",
                        )
                        return None
                if resp.status_code >= 400:
                    await self._abort_binding_review(
                        t,
                        "readback fail",
                        fields=f"expected_head={head_sha} got=http_{resp.status_code}",
                        hint=(
                            "review row did not match expected principal/head "
                            "— check App installation token has pull-request "
                            "write scope"
                        ),
                    )
                    return None

                review_id = _normalise_github_review_id(
                    (resp.json() or {}).get("id")
                )
                if not review_id:
                    await self._abort_binding_review(
                        t,
                        "readback fail",
                        fields=f"expected_head={head_sha} got=invalid_review_id",
                        hint=(
                            "review row did not match expected principal/head "
                            "— check App installation token has pull-request "
                            "write scope"
                        ),
                    )
                    return None

                readback_resp = await client.get(
                    f"{url}/{review_id}", headers=headers
                )
                if readback_resp.status_code >= 400:
                    await self._abort_binding_review(
                        t,
                        "readback fail",
                        fields=f"expected_head={head_sha} got=readback_http",
                        hint=(
                            "review row did not match expected principal/head "
                            "— check App installation token has pull-request "
                            "write scope"
                        ),
                    )
                    return None
                readback = readback_resp.json() or {}
                actual_review_id = _normalise_github_review_id(
                    readback.get("id")
                )
                user = readback.get("user") or {}
                actual_login = str(user.get("login") or "")
                user_type = str(user.get("type") or "")
                actual_commit = _normalise_full_sha(
                    str(readback.get("commit_id") or "")
                )
                actual_state = str(readback.get("state") or "").upper()
                expected_state = (
                    "APPROVED"
                    if event == _REVIEW_EVENT_APPROVE
                    else "CHANGES_REQUESTED"
                )
                readback_ok = (
                    actual_review_id == review_id
                    and actual_commit == head_sha
                    and actual_state == expected_state
                    and actual_login
                    and actual_login.casefold() != pr_author.casefold()
                )
                if credential_mode == "app":
                    readback_ok = (
                        readback_ok
                        and user_type.casefold() == "bot"
                    )
                else:
                    readback_ok = (
                        readback_ok
                        and actual_login.casefold()
                        == pat_reviewer_login.casefold()
                    )
                if not readback_ok:
                    got_hint = actual_state or actual_login or "mismatch"
                    await self._abort_binding_review(
                        t,
                        "readback fail",
                        fields=f"expected_head={head_sha} got={got_hint}",
                        hint=(
                            "review row did not match expected principal/head "
                            "— check App installation token has pull-request "
                            "write scope"
                        ),
                    )
                    return None

                receipt = ReviewBindingReceipt(
                    review_id=actual_review_id,
                    reviewer_login=actual_login,
                    commit_id=actual_commit,
                    state=actual_state,
                    principal=principal,
                )
                log.info(
                    f"[{DAEMON_NAME}] review_submitted event={event} "
                    f"reviewer_login={actual_login} author_login={pr_author} "
                    f"principal={principal}"
                )
                return receipt
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] binding formal review post failed on {ref} "
                f"({event}): {exc}"
            )
            return None

    # ── loop closure: findings → fix → readiness (ateles#179) ────────────────

    # Stable marker for the per-PR fix-round counter comment. The count lives in
    # a hidden HTML comment on the PR so it survives daemon restarts and is
    # head-SHA-agnostic (a bounded loop must count rounds, not commits).
    _FIX_ROUND_MARKER = "<!-- apis-fix-round:{n} -->"
    _FIX_ROUND_RE = re.compile(r"<!-- apis-fix-round:(\d+) -->")

    def _lens_fix_agent(self, lens: str) -> str:
        """Agent that authors fix guidance for a finding raised under `lens`.

        The reviewing agent for the lens owns the domain response (model a:
        reviewer proposes, Cicada implements). Falls back to OWNER_BY_LENS /
        DEFAULT_OWNER for lenses with no dedicated reviewer.
        """
        for lp in LENSES:
            if lp.lens == lens and lp.agent:
                return lp.agent
        return OWNER_BY_LENS.get(lens, DEFAULT_OWNER)

    async def _fix_round_count(self, trigger: SwarmTrigger) -> int:
        """Read the current auto-fix round count from the PR's marker comment."""
        list_url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}/comments"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    list_url,
                    params={"per_page": 100},
                    headers=self._github_headers(trigger.repository),
                )
                resp.raise_for_status()
                best = 0
                for comment in resp.json():
                    m = self._FIX_ROUND_RE.search(comment.get("body", ""))
                    if m:
                        best = max(best, int(m.group(1)))
                return best
        except Exception as exc:
            # Fail-safe: if we cannot read the count, assume we are AT the cap so
            # we escalate to the operator rather than risk an unbounded loop.
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: "
                f"fix-round count read failed ({exc}) — treating as at-cap"
            )
            return self.config.max_fix_rounds

    async def _pr_head_sha(self, trigger: SwarmTrigger) -> str | None:
        """Current head SHA of the PR, or None if it cannot be read.

        Thin wrapper over `_pr_head_sha_for` — kept as its own method because
        every existing call site already has a `SwarmTrigger` in hand rather
        than the bare (repository, number) pair.
        """
        return await self._pr_head_sha_for(trigger.repository, trigger.number)

    async def _escalate_noop_fix_round(
        self, trigger: SwarmTrigger, kind: str, n: int, before: str | None
    ) -> bool:
        """Escalate when a 'successful' fix round pushed nothing.

        `run_skill(...).ok` only means Cicada's process exited 0 — it does NOT
        mean a commit landed. When Cicada exits clean without pushing, the
        handler logs "awaiting its push to re-review" and the PR enters a
        terminal wait: no push means no `pr_synchronize`, so this handler never
        re-runs, the round cap is never re-evaluated, and the auto-fix-exhausted
        escalation never fires. The PR simply stops, still CHANGES_REQUESTED,
        with nothing owning it.

        Measured 2026-08-31: ateles#570 round 2 dispatched at 17:31Z while its
        head commit stayed at 17:27Z, and no further trigger ever arrived;
        ateles#596 did the same. Comparing the head SHA across the call turns
        that silent stall into a real escalation.

        Returns True if the round was a no-op (caller should stop).
        """
        if before is None:
            return False  # couldn't measure — don't invent a failure
        after = await self._pr_head_sha(trigger)
        if after is None or after != before:
            return False
        ref = f"{trigger.repository}#{trigger.number}"
        log.warning(
            f"[{DAEMON_NAME}] {ref}: {kind} round {n} exited cleanly but pushed "
            f"no commit (head still {before[:7]}) — escalating instead of "
            "waiting for a push that will never arrive"
        )
        if await self._claim_escalation(trigger, f"{kind}-noop"):
            self.notifier.send(
                f"PR {ref}: {kind} round {n} completed without pushing any "
                "commit, so the review can never re-run. Needs your attention. "
                "Merge held.",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
            )
        return True

    async def _record_fix_round(self, trigger: SwarmTrigger, n: int) -> None:
        """Post the fix-round marker comment (no command tokens; best-effort)."""
        body = (
            f"{self._FIX_ROUND_MARKER.format(n=n)}\n"
            f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
            f"🔁 Auto-fix round {n} of {self.config.max_fix_rounds}: routing the "
            "panel's blocking findings back to the review agents for guidance, "
            "then to the implementer. A new push re-runs the panel."
        )
        list_url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}/comments"
        )
        if not await self._require_github_write_credential(
            trigger.repository, "fix-round marker",
            detail=f"{trigger.repository}#{trigger.number}",
        ):
            return
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(
                    list_url,
                    json={"body": body},
                    headers=self._github_headers(trigger.repository),
                )
                resp.raise_for_status()
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: "
                f"could not record fix round {n}: {exc}"
            )

    _PR_BODY_CHECK_MARKER = "<!-- apis-pr-body-check -->"

    async def _note_pr_body_check_failure(self, trigger: SwarmTrigger) -> None:
        """Post ONE comment saying the PR body needs fixing (best-effort).

        Used instead of a CI-fix round when every failing check reads only the
        PR body: a code push cannot fix it and it does not count against
        max_fix_rounds. A marker comment already on the PR means the author was
        told; later re-runs post nothing.
        """
        ref = f"{trigger.repository}#{trigger.number}"
        list_url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}/comments"
        )
        if not await self._require_github_write_credential(
            trigger.repository, "PR-body check note", detail=ref,
        ):
            return
        checks = ", ".join(f"`{name}`" for name in sorted(PR_BODY_ONLY_CHECKS))
        body = (
            f"{self._PR_BODY_CHECK_MARKER}\n"
            f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
            f"The only failing check ({checks}) reads the PR description, not "
            "the code, so no fix round was started. Edit the PR body so it "
            "carries the design basis on ONE line, in the form "
            "`Design basis: no design applies -- <reason>` or a foundation doc "
            "anchor. Editing the body re-runs the check; no push is needed."
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                headers = self._github_headers(trigger.repository)
                resp = await client.get(
                    list_url, params={"per_page": 100}, headers=headers
                )
                resp.raise_for_status()
                if any(
                    self._PR_BODY_CHECK_MARKER in (c.get("body") or "")
                    for c in resp.json()
                ):
                    return
                resp = await client.post(
                    list_url, json={"body": body}, headers=headers
                )
                resp.raise_for_status()
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {ref}: could not post PR-body check note: {exc}"
            )

    # ── fix rounds for Fly-delivered PRs ─────────────────────────────────────
    #
    # A PR that Fly delivered is corrected on Fly, never by a commit on this
    # host: its fix round is filed as an `existing_pr_correction` task on the
    # PR's own branch and goes through the task path's gate, checkpoint and
    # signed release like any other correction. A cleared or superseded
    # receipt still counts: the ledger's audit file records it, matched on the
    # repository and the PR's head branch. Only a PR that neither the ledger
    # nor its audit file names keeps the local fix round, unchanged.

    def _report_refused_fix_round(
        self, trigger: SwarmTrigger, kind: str, round_n: int, result: SkillResult
    ) -> None:
        self.notifier.send(
            f"PR {trigger.repository}#{trigger.number}: {kind} round {round_n} did "
            f"not run. {result.error}. No fix round was used up. Needs your "
            f"attention. Merge held. {trigger.html_url}",
            priority=Priority.OPERATOR_DECISION,
            handler=DAEMON_NAME,
        )

    def _fix_round_route(self, trigger: SwarmTrigger):
        """Where this PR's fix round runs: ("local", None), ("fly", facts) or
        ("hold", reason).

        "hold" means the round must not run here and cannot be filed on Fly:
        the ledger or its audit file is missing or unreadable, so whether the
        PR came from Fly is unknown (whether or not deliveries are opted onto
        Fly), or the PR came from Fly but deliveries are no longer opted onto
        it. A missing PR number, repository or head branch also holds the
        round, since whether a Fly delivery opened the PR cannot be decided.
        Only a readable ledger that names the PR in no receipt, with no audit
        record of a cleared or superseded receipt on its branch, keeps the
        local round."""
        opted_in = fly_runner.delivery_opted_in()
        facts = build_delivery.fly_delivered_pr(
            trigger.repository, trigger.number, trigger.head_ref
        )
        if facts.delivered is None:
            if facts.unknown_reason:
                return "hold", facts.unknown_reason
            return "hold", (
                "the Fly delivery ledger or its audit file is missing or could "
                "not be read, so "
                "whether this PR came from Fly is unknown"
            )
        if not facts.delivered:
            return "local", None
        if not opted_in:
            return "hold", (
                "this PR came from Fly, but deliveries are no longer opted onto "
                "Fly, so no correction can be started"
            )
        return "fly", facts

    def _hold_fix_round(
        self, trigger: SwarmTrigger, kind: str, n: int, reason: str
    ) -> None:
        """Stop the PR for attention: its fix round was not started."""
        ref = f"{trigger.repository}#{trigger.number}"
        log.warning(
            f"[{DAEMON_NAME}] {ref}: {kind} round {n} not started: {reason}"
        )
        head = _normalise_full_sha(trigger.head_sha or "") or trigger.head_sha
        self.notifier.send(
            f"PR {ref}: {kind} round {n} was not started: {reason}. It was not "
            "run on this host either, because a Fly-delivered PR is corrected "
            "on Fly and this PR's origin decides which. Needs your attention. "
            f"{trigger.html_url} Merge held.",
            priority=Priority.OPERATOR_DECISION,
            handler=DAEMON_NAME,
            dedupe_key=f"fly-fix-hold:{ref}:{kind}:{n}:{head}",
        )

    @staticmethod
    def _fly_correction_description(
        trigger: SwarmTrigger, kind: str, round_n: int, max_rounds: int, body: str
    ) -> str:
        t = trigger
        what = (
            "required CI is failing; the failing checks are listed below. Read "
            "their logs where you can, fix the cause and run the affected tests."
            if kind == "CI-fix"
            else "the review panel returned blocking findings. Apply the "
            "consolidated review guidance below. Where a reviewer flagged a "
            "false positive, say so in your change summary instead of forcing "
            "a change. Run the affected tests and self-review before committing."
        )
        return (
            f"{kind} round {round_n} of {max_rounds} for pull request "
            f"{t.repository}#{t.number} ({t.title}): {what}\n\n"
            "Correct this pull request on its existing branch only. Do not open "
            "a new pull request and do not merge; the runner's update of this "
            "PR re-runs the review panel and CI.\n\n"
            "----- ROUND INPUT -----\n"
            f"{body}\n"
            "----- END ROUND INPUT -----"
        )

    async def _file_fly_correction(
        self,
        trigger: SwarmTrigger,
        *,
        kind: str,
        round_n: int,
        body: str,
        facts,
    ) -> bool:
        """File this fix round as an existing-PR correction task for Fly.

        Returns True once the task is stored and read back by id with the
        repository, PR number, head, branch, action type, `PART_OF` edge to
        the plan and `REFERS_TO` edge to the source task it was filed with; a
        returned id alone is not proof. The correction is a peer of the task
        that delivered the PR, filed under that task's plan, never a child of
        it: a task is not an aggregate parent
        (docs/foundation/work_model.md#parent-and-child-tasks). On any
        failure the PR stops for attention with the reason, and nothing runs
        locally. The task carries `open_or_merge_pr`, so the task path holds it
        at a PLAN checkpoint until a signed release; that gate is unchanged."""
        ref = f"{trigger.repository}#{trigger.number}"
        if not facts.source_task:
            # A correction is filed under its source task's plan and refers to
            # that task; with none known, hold rather than file it nowhere.
            self._hold_fix_round(
                trigger, kind, round_n,
                "no source task is recorded for this Fly delivery, so the "
                "correction has no parent task to be filed under",
            )
            return False
        plan = await self._fly_correction_plan(facts.source_task)
        if not plan:
            self._hold_fix_round(
                trigger, kind, round_n,
                "the task that delivered this PR has no single plan to file "
                "the correction under",
            )
            return False
        head = _normalise_full_sha((await self._pr_head_sha(trigger)) or "")
        if not head:
            self._hold_fix_round(
                trigger, kind, round_n, "the PR's current head could not be read"
            )
            return False
        branch = trigger.head_ref or facts.branch
        if facts.branch and trigger.head_ref and facts.branch != trigger.head_ref:
            self._hold_fix_round(
                trigger, kind, round_n,
                "the PR's branch is not the branch Fly delivered",
            )
            return False
        base = trigger.base_ref or facts.base_branch
        task = {
            "entity_type": "task",
            "title": f"{kind} round {round_n}: correct {ref} on Fly",
            "description": self._fly_correction_description(
                trigger, kind, round_n, self.config.max_fix_rounds, body
            ),
            "status": "pending",
            "repository": trigger.repository,
            "assigned_to": "cicada",
            "action_type": build_delivery.DELIVERY_ACTION_TYPE,
            "task_type": "existing_pr_correction",
            # A task a worker may take carries this class
            # (docs/foundation/work_model.md#parent-and-child-tasks).
            "admission_class": CORRECTION_ADMISSION_CLASS,
            "pr_number": trigger.number,
            # The PR is its own issue key, so the correction's entrance reads
            # the PR's own receipt and never the first delivery's issue receipt.
            "issue_number": trigger.number,
            "head_sha": head,
            "context": json.dumps(
                {"branch": branch, "base_branch": base,
                 "fix_round": round_n, "fix_kind": kind},
                sort_keys=True,
            ),
        }
        try:
            build_delivery.existing_pr_target(task, trigger.repository)
        except build_delivery.BuildWorktreeError as exc:
            self._hold_fix_round(
                trigger, kind, round_n, f"the correction is not admissible ({exc})"
            )
            return False
        relationships = [
            {"relationship_type": "PART_OF", "source_index": 0,
             "target_entity_id": plan},
            {"relationship_type": "REFERS_TO", "source_index": 0,
             "target_entity_id": facts.source_task},
        ]
        stored = await self._store_entities(
            [task],
            idempotency_key=(
                f"fly-fix-correction-{trigger.repository}-{trigger.number}-"
                f"{kind}-{round_n}-{head}"
            ),
            relationships=relationships,
        )
        entities = (stored or {}).get("entities") if isinstance(stored, dict) else None
        task_id = (
            entities[0].get("entity_id")
            if isinstance(entities, list) and entities
            and isinstance(entities[0], dict) else None
        )
        if not task_id:
            self._hold_fix_round(
                trigger, kind, round_n,
                "the correction task could not be stored in Neotoma",
            )
            return False
        problem = await self._fly_correction_read_back(
            task_id, task, branch=branch, plan=plan, refers_to=facts.source_task
        )
        if problem:
            self._hold_fix_round(
                trigger, kind, round_n,
                f"the stored correction task {task_id} did not read back as "
                f"filed ({problem})",
            )
            return False
        log.info(
            f"[{DAEMON_NAME}] {ref}: {kind} round {round_n} filed as Fly "
            f"correction task {task_id} on {branch} at {head[:7]}; it waits at "
            "its PLAN checkpoint for a signed release"
        )
        return True

    async def _fly_correction_plan(self, source_task: str) -> str:
        """The plan the task that delivered the PR is filed under, or "".

        The source task's `PART_OF` targets are read back; there must be
        exactly one, and it must read back as a `plan`. Anything else,
        including a failed read, is "": the correction then has nowhere it may
        be filed."""
        rels = await self._neotoma_get(f"entities/{source_task}/relationships")
        if not isinstance(rels, dict):
            return ""
        listed = rels.get("relationships")
        if not isinstance(listed, list):
            return ""
        targets = {
            r.get("target_entity_id")
            for r in listed
            if isinstance(r, dict)
            and r.get("relationship_type") == "PART_OF"
            and r.get("source_entity_id") == source_task
        }
        if len(targets) != 1:
            return ""
        [target] = targets
        if not isinstance(target, str) or not target:
            return ""
        entity = await self._neotoma_get(f"entities/{target}")
        if not isinstance(entity, dict) or entity.get("entity_type") != "plan":
            return ""
        return target

    async def _fly_correction_read_back(
        self, task_id: str, task: dict, *, branch: str, plan: str, refers_to: str
    ) -> str:
        """Why the stored correction does not match what was filed, or "".

        Reads the task and its relationships back by id: its `PART_OF` edge to
        *plan* and its `REFERS_TO` edge to *refers_to* must both be present,
        and its `admission_class` must be `workflow_entering`. A failed read, a
        missing edge, or a missing or different class is a mismatch: the
        filing is unconfirmed."""
        entity = await self._neotoma_get(f"entities/{task_id}")
        if not isinstance(entity, dict):
            return "the task could not be read back"
        snapshot = entity.get("snapshot")
        if isinstance(snapshot, dict) and isinstance(snapshot.get("snapshot"), dict):
            snapshot = snapshot["snapshot"]
        if not isinstance(snapshot, dict):
            return "the task read back with no fields"
        context = snapshot.get("context")
        if isinstance(context, str):
            try:
                context = json.loads(context)
            except ValueError:
                context = None
        stored_branch = context.get("branch") if isinstance(context, dict) else None
        wrong = [
            name for name, ok in (
                ("repository", snapshot.get("repository") == task["repository"]),
                ("PR number", str(snapshot.get("pr_number")) == str(task["pr_number"])),
                ("head", snapshot.get("head_sha") == task["head_sha"]),
                ("branch", stored_branch == branch),
                ("action type", snapshot.get("action_type") == task["action_type"]),
                ("admission class",
                 snapshot.get("admission_class") == CORRECTION_ADMISSION_CLASS),
            ) if not ok
        ]
        if wrong:
            return "wrong " + ", ".join(wrong)
        if not plan:
            return "it has no plan"
        if not refers_to:
            return "it has no source task"
        rels = await self._neotoma_get(f"entities/{task_id}/relationships")
        if not isinstance(rels, dict):
            return "its relationships could not be read back"
        listed = rels.get("relationships")
        if not isinstance(listed, list):
            return "its relationships could not be read back"

        def has(kind: str, target: str) -> bool:
            return any(
                isinstance(r, dict)
                and r.get("relationship_type") == kind
                and r.get("source_entity_id") == task_id
                and r.get("target_entity_id") == target
                for r in listed
            )

        missing = [
            name for name, ok in (
                ("PART_OF edge to its plan", has("PART_OF", plan)),
                ("REFERS_TO edge to its source task", has("REFERS_TO", refers_to)),
            ) if not ok
        ]
        if missing:
            return "missing its " + " and ".join(missing)
        return ""

    _ESCALATION_MARKER = "<!-- apis-escalated:{kind} -->"

    async def _claim_escalation(
        self,
        trigger: SwarmTrigger,
        kind: str,
        *,
        detail: str | None = None,
    ) -> bool:
        """First-caller-wins guard for a once-per-PR operator escalation.

        A PR re-review fires on every push/label/reopen, so an operator
        escalation (`unparseable` verdict, auto-fix-exhausted) would re-notify
        identically each time — ateles#262 sent four copies of the same
        auto-fix-exhausted ping, neotoma#1988 three. This posts a hidden marker
        comment keyed by `kind`; if the marker already exists it returns False
        so the caller skips the notification. Same edit-not-duplicate primitive
        as the fix-round and bypass markers, and the body carries no command
        token. Fail-OPEN: if the marker can't be read or written we return True
        so a real escalation is never swallowed by a transient GitHub error.
        """
        marker = self._ESCALATION_MARKER.format(kind=kind)
        list_url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}/comments"
        )
        if not await self._require_github_write_credential(
            trigger.repository, "escalation marker",
            detail=f"{trigger.repository}#{trigger.number}",
        ):
            return True  # fail-open: the operator is still notified
        headers = self._github_headers(trigger.repository)
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    list_url, params={"per_page": 100}, headers=headers
                )
                resp.raise_for_status()
                for comment in resp.json():
                    if marker in comment.get("body", ""):
                        log.info(
                            f"[{DAEMON_NAME}] {trigger.repository}"
                            f"#{trigger.number}: '{kind}' already escalated — "
                            "suppressing duplicate operator notification"
                        )
                        return False
                body = (
                    f"{marker}\n"
                    f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
                    f"🔔 Escalated to the operator (`{kind}`). Further PR events "
                    "will not re-notify for this same condition."
                )
                if detail:
                    body = f"{body}\n\n{detail}"
                resp = await client.post(
                    list_url, json={"body": body}, headers=headers
                )
                resp.raise_for_status()
                return True
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: "
                f"escalation-dedup check failed for '{kind}' ({exc}) — "
                "notifying anyway (fail-open)"
            )
            return True

    async def _blocking_findings_from_reviewed_head_comments(
        self,
        trigger: SwarmTrigger,
        reviewed_head: str,
    ) -> dict[str, list[ReviewFinding]]:
        """Recover structured blockers only from the head the panel reviewed."""
        head = _normalise_full_sha(reviewed_head)
        if not head:
            log.error(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: "
                "refusing blocker recovery without a verified reviewed head"
            )
            return {}
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                comments = await self._lens_scoped_comments(
                    trigger.repository, trigger.number, client
                )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] reviewed-head comment scan failed for "
                f"{trigger.repository}#{trigger.number}: {exc}"
            )
            return {}

        by_lens: dict[str, list[ReviewFinding]] = {}
        for comment in comments:
            body = comment.get("body") or ""
            for lens in {item.lens for item in LENSES}:
                if not lens_comment_satisfies_presence(
                    body, lens, head_sha=head
                ):
                    continue
                for finding in parse_findings(body, lens=lens):
                    if finding.blocking:
                        by_lens.setdefault(lens, []).append(finding)
        return by_lens

    async def _route_blocking_findings(
        self,
        trigger: SwarmTrigger,
        parent: int | None,
        reviews: list[tuple[str, str]],
        verdict: str | None,
        *,
        reviewed_head: str = "",
    ) -> None:
        """Route panel blocking findings back for an automatic fix (bounded).

        Model (a): each lens's blocking findings go to that lens's reviewing
        agent, which authors domain-specific fix guidance in its own voice. The
        consolidated guidance is handed to Cicada, which implements + pushes;
        the push (synchronize) re-runs the whole PR handler. Bounded by
        max_fix_rounds so an unresolvable finding escalates to the operator
        instead of looping forever. Merge stays operator-gated throughout.
        """
        ref = f"{trigger.repository}#{trigger.number}"

        # Group blocking findings by the lens that raised them.
        by_lens: dict[str, list[ReviewFinding]] = {}
        for lens, text in reviews:
            for f in parse_findings(text, lens=lens):
                if f.blocking:
                    by_lens.setdefault(lens, []).append(f)

        if not by_lens:
            by_lens = await self._blocking_findings_from_reviewed_head_comments(
                trigger, reviewed_head
            )

        if not by_lens and verdict == "blocked":
            # BLOCKED without content findings means a process precondition was
            # unmet. It is actionable context, not a malformed verdict and not
            # code for Cicada to change.
            await self._claim_escalation(trigger, "process-blocked")
            detail = next((text.strip() for _, text in reviews if text.strip()), "")
            head_key = _normalise_full_sha(reviewed_head) or reviewed_head
            self.notifier.send(
                f"ℹ️ Vanellus reports BLOCKED (process, not content): no "
                f"blocking findings, but a process gate is unmet. "
                f"{detail[:300]}. No code changes required — see PR "
                f"body/thread. PR {ref} ({trigger.html_url}) remains held.",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
                dedupe_key=f"process-blocked:{ref}:{head_key}",
            )
            return

        if not by_lens:
            # The review blocked the merge path but no parseable [BLOCKING] block
            # exists in the per-lens reviews. Three ways to get here: a BLOCKED
            # "cannot proceed", a malformed verdict, or — since the routing
            # branch reads the body too — a CLEAR token whose blocker was stated
            # only in Vanellus's aggregation. Don't guess a fix; escalate so a
            # human reads the review. Without this the body-derived blocker would
            # simply land in a different silence than the one it came from.
            # Only notify once per PR: a re-review must not re-ping the operator.
            await self._claim_escalation(trigger, "unparseable-verdict")
            head_key = _normalise_full_sha(reviewed_head) or reviewed_head
            self.notifier.send(
                f"PR {ref}: review verdict `{verdict or 'unparseable'}` did "
                "not clear the merge path but no blocking findings could be "
                f"parsed from the lens reviews — needs your read. "
                f"{trigger.html_url} Merge held.",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
                dedupe_key=f"unparseable-verdict:{ref}:{head_key}",
            )
            return

        prior_rounds = await self._fix_round_count(trigger)
        if prior_rounds >= self.config.max_fix_rounds:
            lenses = ", ".join(sorted(by_lens))
            # Once-per-PR: the exhausted-rounds condition is re-evaluated on
            # every subsequent push, so guard the operator ping behind the
            # escalation marker to avoid identical repeats (ateles#262 ×4).
            await self._claim_escalation(trigger, "auto-fix-exhausted")
            head = _normalise_full_sha(
                (await self._pr_head_sha(trigger)) or reviewed_head or ""
            ) or reviewed_head
            self.notifier.send(
                f"PR {ref}: {self.config.max_fix_rounds} auto-fix rounds did "
                f"not clear review (still blocking on: {lenses}). Escalating "
                f"— needs your attention. {trigger.html_url} Merge held.",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
                dedupe_key=f"fix-exhausted:{ref}:{head}",
            )
            return

        this_round = prior_rounds + 1
        # A Fly-delivered PR is corrected on Fly; decided before the round is
        # recorded, so a round that cannot start does not use up the budget.
        # A Fly round is recorded only once its filing is confirmed.
        route, route_facts = self._fix_round_route(trigger)
        if route == "hold":
            self._hold_fix_round(trigger, "auto-fix", this_round, route_facts)
            return
        # Cloud-only mode: a round whose run is refused uses up none of the
        # budget, so a local-route round is recorded after the run instead.
        record_after_run = route == "local" and cloud_only.enabled()
        if route != "fly" and not record_after_run:
            await self._record_fix_round(trigger, this_round)

        # Each lens agent proposes fix guidance for its own findings.
        guidance_blocks: list[str] = []
        # Gate owners writing fix guidance get the same `correct` deny the
        # panel gives them (Falco's second security run, non-blocking
        # finding, PR #1181: this entry point passed none). One live read for
        # the round, only when a pre-impl gate owner is about to run.
        gate_by_lens = {
            lens: getattr(lens_by_name(lens), "gate", "") or "" for lens in by_lens
        }
        live_gates = (
            await self._live_gate_status(trigger.repository, parent)
            if any(g in PRE_IMPL_GATES for g in gate_by_lens.values())
            else {}
        )
        # A fix round after the first means the previous fix did not clear
        # review: escalate. The blocking findings themselves are this round's
        # input, so they are NOT passed as `prior_blocking_finding` (that
        # would pin every repair to top).
        fix_signals = await self._tier_signals(
            trigger, prior_attempt_failed=this_round > 1
        )
        for lens in sorted(by_lens):
            agent = self._lens_fix_agent(lens)
            findings_text = "\n".join(
                f"- [{f.category}] {f.summary}\n  {f.detail}".rstrip()
                for f in by_lens[lens]
            )
            result = await run_skill(
                agent,
                self._fix_guidance_prompt(trigger, lens, agent, findings_text)
                + _no_neotoma_note_if_on_fly(lens),
                github_token=_token_for_agent_on_repo(agent, trigger.repository),
                include_github_contract=True,
                notifier=self.notifier,
                owns_pending_gate=gate_owner_tool_deny(gate_by_lens[lens], live_gates),
                # Every seated lens is denied `correct`, not only a gate
                # owner (dispatcher security run at e874537f, BLOCKING).
                seated_reviewer=True,
                # Read-only on Fly: a lens reviews and never delivers.
                github_read_only=True,
                # Fix guidance is the lens's own domain judgement, so it runs
                # at the lens's tier: security and arch stay top.
                action_class=model_tiering.lens_review_class(lens),
                escalation_signals=fix_signals,
                # The PR's repository: a Fly job's read-only GitHub token is
                # scoped to it, and is refused without one.
                repository=trigger.repository,
                task_free=True,  # an issue/PR dispatch, not a Neotoma task
            )
            if result.ok and result.stdout.strip():
                guidance_blocks.append(
                    f"### {lens} lens ({agent})\n{result.stdout.strip()}"
                )
            else:
                # Fall back to the raw findings so Cicada still has the work.
                guidance_blocks.append(
                    f"### {lens} lens (guidance unavailable — raw findings)\n"
                    f"{findings_text}"
                )

        consolidated = "\n\n".join(guidance_blocks)

        if route == "fly":
            # The same guidance, as a correction on the PR's own branch. The
            # runner's push re-runs the panel; no commit is made on this host.
            if await self._file_fly_correction(
                trigger, kind="auto-fix", round_n=this_round,
                body=consolidated, facts=route_facts,
            ):
                await self._record_fix_round(trigger, this_round)
            return

        # Snapshot the head so we can tell whether Cicada actually pushed
        # (a clean exit with no commit strands the PR — see
        # _escalate_noop_fix_round).
        head_before = await self._pr_head_sha(trigger)

        # Hand the consolidated guidance to Cicada to implement + push.
        cicada_result = await run_skill(
            "cicada",
            self._cicada_fix_prompt(trigger, parent, this_round, consolidated),
            github_token=_token_for_agent_on_repo("cicada", trigger.repository),
            include_github_contract=True,
            notifier=self.notifier,
            # Implementing already-diagnosed findings is mid-tier work; a
            # security finding makes it a security fix, which stays on top.
            action_class=model_tiering.repair_action_class(set(by_lens)),
            escalation_signals=fix_signals,
            # Commits as the agent, unsigned; refused with no identity.
            agent_git_identity=True,
            task_free=True,  # an issue/PR dispatch, not a Neotoma task
        )
        if record_after_run:
            if getattr(cicada_result, "local_launch_refused", False):
                self._report_refused_fix_round(
                    trigger, "auto-fix", this_round, cicada_result)
                return
            # A run happened: count it before any early return below.
            await self._record_fix_round(trigger, this_round)
        # An auth-expired claude call can exit 0 with the 401 in stdout, so a
        # bare `ok` is not enough — reframe an auth failure as an infra page.
        if detect_auth_failure(cicada_result.stdout, cicada_result.stderr):
            await self._handle_panel_auth_failure(trigger, "cicada")
            return
        if not cicada_result.ok:
            self.notifier.send(
                f"PR {ref}: auto-fix round {this_round} — Cicada could not apply "
                "the review guidance. Needs your attention. Merge held.",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
            )
            return
        if await self._escalate_noop_fix_round(
            trigger, "auto-fix", this_round, head_before
        ):
            return
        log.info(
            f"[{DAEMON_NAME}] {ref}: dispatched auto-fix round {this_round} "
            f"({len(by_lens)} lens(es) → Cicada); awaiting its push to re-review"
        )

    def record_merge_refusal(
        self,
        *,
        repository: str,
        number: int,
        reason: str,
        auto_merge: bool,
    ) -> str:
        """Escalate a refused merge and return its durable authorization state.

        ateles#565. PR #452 was APPROVED, CLEAN, mergeable, and unmerged: the
        steward attempted the merge, a local permission classifier denied the
        Bash tool that would perform it, and the refusal was written only into a
        review body. The classifier sits DOWNSTREAM of the agent's decision to
        merge and UPSTREAM of the `gh pr merge` call — entirely outside the
        swarm's autonomy model — so `APIS_AUTONOMY_AUTO_MERGE=1` authorized a
        merge whose mechanism was then denied, and the flag could not see it.

        The agent's judgement not to route around the denial was correct. The
        defect is that the refusal was terminal AND silent: an APPROVED-unmerged
        PR presents as done, so nothing surfaced it, and #210/#226/#335 rotted
        from MERGEABLE into CONFLICTING through nothing but elapsed time.

        Returns `authorized_but_unable` when the flag authorized the merge —
        distinct and queryable, per the issue's acceptance criteria. Under
        flag-off the refusal is the DESIGNED posture (a checkpoint_brief already
        carries it to the operator), so it records `not_authorized` and does not
        page; paging BLOCKER on every by-design hold would train the operator to
        ignore the channel that matters.

        Fail-open like the sweeps around it: a broken notifier must never turn a
        merge refusal into a crashed dispatch.
        """
        ref = f"{repository}#{number}"
        state = (
            MERGE_STATE_AUTHORIZED_BUT_UNABLE
            if auto_merge
            else MERGE_STATE_NOT_AUTHORIZED
        )

        if not auto_merge:
            log.info(
                f"[{DAEMON_NAME}] {ref}: merge not performed ({state}) — {reason}"
            )
            return state

        log.error(
            f"[{DAEMON_NAME}] {ref}: merge AUTHORIZED but refused ({state}) — "
            f"{reason}"
        )
        try:
            self.notifier.send(
                f"PR {ref}: merge was AUTHORIZED "
                "(APIS_AUTONOMY_AUTO_MERGE=1) but REFUSED by a control outside "
                f"the autonomy model — {reason}.\n\n"
                "The PR is approved and cannot land on its own. You are the "
                "only party who can act on this: merge it by hand, or grant "
                "the mechanism. Left alone an approved PR rots into a merge "
                "conflict and the merge becomes a rebase-and-re-review "
                "(ateles#565).",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
        except Exception as exc:  # a refusal must never crash the dispatch
            log.error(
                f"[{DAEMON_NAME}] {ref}: merge-refusal escalation failed: {exc}",
                exc_info=True,
            )
        return state

    async def _live_blocking_verdict_outside_panel(
        self, trigger: SwarmTrigger, *, reviewed_head: str, panel_lenses: set[str]
    ) -> str | None:
        """A lens NOT in `panel_lenses` whose own verdict on `reviewed_head`
        reads as a live block, or None.

        ateles#1293 / PR #1303's `find_non_required_blocks` closed this gap
        for `approve_pr_as_app.py`: a lens outside the diff-derived required
        floor can post a live REQUEST_CHANGES/[BLOCKING] verdict that the
        tool never reads because it only evaluates the required set. Waxwing's
        arch review on PR #1303 (task `ent_296de91107a9051d809ebb22`)
        identified the SAME shape here: `_gate_merge_readiness`'s auto-merge
        branch trusts `binding_receipt.proves_approval` — which checks only
        that a formal GitHub APPROVE review exists at the exact head — and
        Vanellus's own aggregation is built from `_vanellus_prompt`'s inline
        review text for `panel` (the required floor) ALONE, explicitly told
        not to fetch PR comments itself. A non-required lens's live block is
        invisible to both.

        This reads every lens in `LENSES` (the same registry
        `approve_pr_as_app.LENS_AGENTS` mirrors) that is NOT in
        `panel_lenses`, for its OWN latest head-scoped comment
        (`compose_lens_review_marker`), and applies the identical
        `lens_own_verdict`/`sign_off_is_warranted` fixed-position parser
        `evaluate_lens` in `approve_pr_as_app.py` already trusts for required
        lenses — one predicate, two callers, per the same "one source, not
        two" principle already applied to the checkout-root duplication in
        #1293's sibling PR. A lens with no comment on this head, or whose
        latest comment clears, is not a block.

        Fails CLOSED, on a path that can merge:
          - an unreadable comment list is a hold, never "nothing objects";
          - so is an EMPTY admitted-identity set, or any identity source that
            could not be resolved: a real objection from a swarm account that
            is missing from the set would otherwise read as no objection at
            all (the guard must not depend on identity resolution succeeding);
          - and so is an explicit objection at the current head from an account
            that is NOT admitted. Such a comment can only delay a merge, never
            clear one: a clearing verdict from a non-admitted account is never
            read.
        """
        head = _normalise_full_sha(reviewed_head)
        if not head:
            return "unreadable reviewed head — refusing to auto-merge blind"
        try:
            resolution = await asyncio.to_thread(lens_comment_authors_resolution)
        except Exception as exc:  # noqa: BLE001
            return (
                f"swarm lens-comment identities could not be read "
                f"({exc.__class__.__name__}) — holding the merge rather than "
                "merging past an objection that cannot be seen"
            )
        if not resolution.complete:
            return (
                f"{resolution.describe_gap()} — holding the merge rather than "
                "merging past an objection that cannot be seen"
            )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                comments = await self._all_issue_comments(
                    trigger.repository, trigger.number, client
                )
        except Exception as exc:
            return f"could not read PR comments to check for a live block: {exc}"

        authors = resolution.authors
        admitted = lens_authors.scope_lens_comments(comments, authors)
        for lens_def in LENSES:
            lens = lens_def.lens
            if lens in panel_lenses:
                continue  # judged by the panel's own required-floor path
            comment = None
            for c in reversed(admitted):
                parsed = lens_authors.verdict_marker(c.get("body"))
                if parsed and parsed.lens == lens and parsed.head == head and not parsed.retired:
                    comment = c
                    break
            if comment is not None:
                body = comment.get("body") or ""
                if not sign_off_is_warranted(body, lens_agent=lens_def.agent):
                    return (
                        f"{lens} ({lens_def.agent}) has a live blocking verdict on "
                        f"this head — {comment.get('html_url', '(no url)')}"
                    )
            for c in comments:
                parsed = lens_authors.verdict_marker(c.get("body"))
                if not parsed or parsed.lens != lens or parsed.head != head or parsed.retired:
                    continue
                if lens_authors.is_swarm_comment(c, authors):
                    continue
                why = lens_explicit_objection(
                    c.get("body") or "", lens_agent=lens_def.agent
                )
                if why:
                    return (
                        f"{lens} ({lens_def.agent}) has an objection ({why}) on this "
                        f"head from an account that is not a configured swarm "
                        f"identity ({lens_authors.comment_author(c) or 'unreadable'}) "
                        f"— {c.get('html_url', '(no url)')}; add that account to "
                        f"{lens_authors.ENV_AUTHORS} if it is the swarm's"
                    )
        return None

    async def _gate_merge_readiness(
        self,
        trigger: SwarmTrigger,
        parent: int | None,
        panel: list[Lens],
        ci_state: str | None = None,
        *,
        reviewed_head: str = "",
        binding_receipt: ReviewBindingReceipt | None = None,
        pr_author: str = "",
    ) -> None:
        """Advance only after exact-head review proof and green CI.

        In operator-gated mode this files the checkpoint and truthful merge-ready
        notification. In auto-merge mode it additionally requires a verified
        distinct native-review receipt, rechecks the live head, and delegates
        the final merge to GitHub with that head as an atomic precondition.
        When CI is not green, hold quietly rather than paging prematurely.

        `ci_state` may be passed by a caller that already computed it (the
        ci_status path) to avoid a redundant _required_ci_state fetch (3 GitHub
        API round-trips); when None we compute it here as before.
        """
        ref = f"{trigger.repository}#{trigger.number}"
        expected_head = _normalise_full_sha(reviewed_head)
        if expected_head:
            live_head = _normalise_full_sha(
                (await self._pr_head_sha(trigger)) or ""
            )
            if live_head != expected_head:
                log.error(
                    f"[{DAEMON_NAME}] {ref}: reviewed head "
                    f"{expected_head[:12]} no longer matches live head "
                    f"{live_head[:12] or 'unreadable'} — readiness held"
                )
                return

        if self.config.auto_merge:
            proves_approval = getattr(binding_receipt, "proves_approval", None)
            if not (
                expected_head
                and callable(proves_approval)
                and proves_approval(head_sha=expected_head, pr_author=pr_author)
            ):
                log.error(
                    f"[{DAEMON_NAME}] {ref}: auto-merge held without a verified "
                    "distinct exact-head APPROVED receipt"
                )
                return

            # ateles#1293 / PR #1303, extended here per Waxwing's arch review
            # (task ent_296de91107a9051d809ebb22): a lens OUTSIDE this PR's
            # diff-derived panel can still have posted a live blocking verdict
            # on the exact head about to be merged. `proves_approval` above
            # only confirms A formal APPROVE review exists; it has no notion
            # of a non-required lens's objection, and Vanellus's own
            # aggregation was built from `panel` alone. Refuse rather than
            # merge past an objection this receipt cannot see.
            panel_lenses = {lens.lens for lens in panel}
            block_reason = await self._live_blocking_verdict_outside_panel(
                trigger, reviewed_head=expected_head, panel_lenses=panel_lenses
            )
            if block_reason:
                log.error(
                    f"[{DAEMON_NAME}] {ref}: auto-merge held — {block_reason}"
                )
                self.notifier.send(
                    f"PR {ref}: auto-merge HELD — {block_reason}. The formal "
                    "approval exists but a lens outside the reviewed panel "
                    "has not cleared. Resolve the finding or ask that lens "
                    "to re-review, then push or re-request review.",
                    priority=Priority.BLOCKER,
                    handler=DAEMON_NAME,
                )
                return

        ci = ci_state if ci_state is not None else await self._required_ci_state(trigger)
        if ci == "failing":
            # Route a red CI back for a fix, bounded like review findings.
            await self._route_ci_failure(trigger, parent)
            return
        if ci == CI_STATE_PR_BODY_ONLY:
            # A PR-body check: tell the author once; spend no fix round.
            await self._note_pr_body_check_failure(trigger)
            return
        if ci != "green":
            # pending / unknown — hold without paging; don't claim ready.
            log.info(
                f"[{DAEMON_NAME}] {ref}: review clear but CI {ci} — holding "
                "merge-ready signal until required checks are green"
            )
            self.notifier.send(
                f"PR {ref}: review clear, required CI {ci} — will hold the "
                "merge-ready request until checks are green.",
                priority=Priority.INFO,
                handler=DAEMON_NAME,
            )
            return

        ci_exhaust_head = expected_head or _normalise_full_sha(
            (await self._pr_head_sha(trigger)) or ""
        )
        if ci_exhaust_head:
            self.notifier.clear_dedupe(
                f"ci-exhausted:{trigger.repository}#{trigger.number}:{ci_exhaust_head}"
            )

        if self.config.auto_merge:
            merged, detail = await self._merge_pr(
                trigger.repository,
                trigger.number,
                "squash",
                expected_head=expected_head,
                require_default_base=True,
            )
            if merged:
                self.notifier.send(
                    f"PR {ref} MERGED automatically after verified distinct "
                    f"exact-head approval and green CI ({detail[:12]}).",
                    priority=Priority.INFO,
                    handler=DAEMON_NAME,
                )
            else:
                self.record_merge_refusal(
                    repository=trigger.repository,
                    number=trigger.number,
                    reason=detail,
                    auto_merge=True,
                )
            return

        await self._store_merge_checkpoint(trigger, parent, [p.lens for p in panel])
        # Approval channels (approval loop): the operator can (a) reply APPROVE to
        # this email, (b) click Approve on the PR in GitHub, or (c) comment
        # /approve — all converge on the same gated merge. The correlation token
        # lets a plain email reply be matched back to THIS PR.
        self.notifier.send(
            f"PR {ref} is READY TO MERGE — panel review clear "
            f"({', '.join(p.lens for p in panel) or 'baseline only'}) and "
            "required CI green. Reply APPROVE, approve on GitHub, or comment "
            "/approve to merge (checkpoint_brief filed).\n\n"
            f"{format_approve_token(trigger.repository, trigger.number)}",
            priority=Priority.OPERATOR_DECISION,
            handler=DAEMON_NAME,
        )

    async def _fetch_head_ci_snapshot(
        self, trigger: SwarmTrigger
    ) -> tuple[str, str, list[dict]]:
        """Return PR head SHA, combined commit status state, and raw check-runs."""
        async with httpx.AsyncClient(timeout=30) as client:
            headers = self._github_headers(trigger.repository)
            pr = await client.get(
                f"https://api.github.com/repos/{trigger.repository}/pulls/"
                f"{trigger.number}",
                headers=headers,
            )
            pr.raise_for_status()
            head_sha = pr.json().get("head", {}).get("sha", "")
            if not head_sha:
                return "", "unknown", []

            status = await client.get(
                f"https://api.github.com/repos/{trigger.repository}/commits/"
                f"{head_sha}/status",
                headers=headers,
            )
            status.raise_for_status()
            state = status.json().get("state", "")

            checks = await client.get(
                f"https://api.github.com/repos/{trigger.repository}/commits/"
                f"{head_sha}/check-runs",
                headers={**headers, "Accept": "application/vnd.github+json"},
            )
            checks.raise_for_status()
            runs = checks.json().get("check_runs", [])
            # Judge the head on the newest run of each check only: a failed run
            # superseded by a passing re-run of the same check is not a failure.
            return head_sha, state, _latest_check_runs(runs)

    async def _failing_check_runs(
        self, trigger: SwarmTrigger
    ) -> list[dict[str, str]]:
        """Failing check-runs for the PR head — name and html_url only."""
        try:
            _head, _state, runs = await self._fetch_head_ci_snapshot(trigger)
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: "
                f"could not fetch check-runs for CI notify: {exc}"
            )
            return []
        out: list[dict[str, str]] = []
        for run in runs:
            if run.get("conclusion") not in _FAILING_CHECK_CONCLUSIONS:
                continue
            out.append(
                {
                    "name": (run.get("name") or "").strip(),
                    "html_url": (run.get("html_url") or "").strip(),
                }
            )
        return out

    async def _required_ci_state(self, trigger: SwarmTrigger) -> str:
        """Return "green" | "failing" | CI_STATE_PR_BODY_ONLY | "pending" |
        "unknown" for the PR head.

        Gates on the combined commit status + check-runs for the PR's head SHA,
        reading only the newest run of each check. CI_STATE_PR_BODY_ONLY means
        every failing check reads the PR body (PR_BODY_ONLY_CHECKS): merge
        still holds, but no CI-fix round is routed.

        ateles#350: the `pre_merge` boundary's on_check_failure posture governs
        what a check-fetch failure DOES beyond returning "unknown". "unknown"
        never fabricates a green either way — the caller already treats
        non-"green" as "hold, don't page ready-to-merge" — but under
        posture=closed (pre_merge's default) a check-fetch failure
        additionally files a blocking checkpoint_brief + notifies, instead of
        silently retrying on the next webhook with no operator-visible trail.
        The OPEN/CLOSED decision itself is delegated to
        `evaluate_with_posture` (lib/daemon_runtime/checkpoint_posture.py) —
        the single shared helper — rather than re-derived here.
        """

        async def _fetch_state() -> str:
            head_sha, state, runs = await self._fetch_head_ci_snapshot(trigger)
            if not head_sha:
                return "unknown"
            run_conclusions = [r.get("conclusion") for r in runs]
            run_statuses = [r.get("status") for r in runs]

            failing_run = any(
                c in _FAILING_CHECK_CONCLUSIONS for c in run_conclusions
            )
            pending_run = any(s != "completed" for s in run_statuses)
            failing_names = {
                (r.get("name") or "").strip()
                for r in runs
                if r.get("conclusion") in _FAILING_CHECK_CONCLUSIONS
            }

            if (
                state != "failure"
                and failing_names
                and failing_names <= PR_BODY_ONLY_CHECKS
            ):
                # Only PR-body checks fail: no code push fixes this, so it is
                # not "failing" (which routes a CI-fix round).
                return CI_STATE_PR_BODY_ONLY
            if state == "failure" or failing_run:
                return "failing"
            if state == "pending" or pending_run:
                return "pending"
            if state in ("success", "") and not runs and not failing_run:
                return "green"
            return "green"

        ref = f"{trigger.repository}#{trigger.number}"
        # load_policy() does a blocking httpx.get(); run it off the event loop
        # so one slow/hung Neotoma fetch can't stall every other concurrent
        # webhook dispatch this daemon is handling.
        policy = await asyncio.to_thread(load_policy)
        result = await evaluate_with_posture(
            _fetch_state,
            boundary="pre_merge",
            policy=policy,
            title=f"CI status check failed: {ref}",
            handler=DAEMON_NAME,
            notify=lambda msg, **kw: self.notifier.send(
                msg, priority=Priority.OPERATOR_DECISION, **kw
            ),
            file_brief=lambda boundary, error, decision: self._file_ci_check_failure_brief(
                trigger, boundary=boundary, error=error
            ),
        )
        if isinstance(result, PostureOutcome):
            # Either posture returns "unknown" to the caller — OPEN logged
            # and proceeded, CLOSED blocked and escalated; neither fabricates
            # a "green" that would page the operator to merge unverified code.
            return "unknown"
        return result

    async def _file_ci_check_failure_brief(
        self, trigger: SwarmTrigger, *, boundary: str, error: str
    ) -> str | None:
        """Escalation hook for `evaluate_with_posture`'s CLOSED path at the
        `pre_merge` boundary (ateles#350).

        This daemon's checkpoints are keyed by `owner/repo#n` (`subject_ref`),
        not a Neotoma `task` entity, so this overrides the default
        `write_checkpoint_brief` escalation rather than forcing a fabricated
        task_entity_id. Returns the checkpoint_brief's entity_id (best-effort;
        None if Neotoma is unreachable — the caller does not proceed either
        way, since `evaluate_with_posture` already decided CLOSED).
        """
        ref = f"{trigger.repository}#{trigger.number}"
        entities = [
            {
                "entity_type": "checkpoint_brief",
                "title": f"CI status check failed: {ref}",
                "checkpoint_kind": "pre_merge_check_failure",
                "blocking": True,
                "subject_ref": ref,
                "body": (
                    f"Fetching required-CI status for {trigger.html_url} failed "
                    f"({error}). posture=closed for boundary={boundary}, so the "
                    "swarm is holding this PR at 'unknown' CI state rather than "
                    "silently retrying with no operator-visible trail. Review "
                    f"the failure and reply {_APPROVE_CMD} once CI state is "
                    f"confirmed manually, or {_REJECT_CMD} <reason> to stop."
                ),
                "status": "open",
            }
        ]
        await self._store_entities(
            entities,
            idempotency_key=(
                f"pre-merge-check-failure-{trigger.repository}-{trigger.number}-"
                f"{trigger.delivery_id}-{content_digest(entities)}"
            ),
        )
        return None

    async def _route_ci_failure(
        self, trigger: SwarmTrigger, parent: int | None
    ) -> None:
        """Route a red-CI PR back to Cicada for a fix, bounded like review findings."""
        ref = f"{trigger.repository}#{trigger.number}"
        prior_rounds = await self._fix_round_count(trigger)
        if prior_rounds >= self.config.max_fix_rounds:
            head = _normalise_full_sha((await self._pr_head_sha(trigger)) or "")
            dedupe_key = (
                f"ci-exhausted:{trigger.repository}#{trigger.number}:{head}"
                if head
                else None
            )
            failing = await self._failing_check_runs(trigger)
            check_lines = [
                f"- {c['name']}: {c['html_url']}"
                for c in failing
                if c.get("name") and c.get("html_url")
            ]
            action = (
                "Open the failing check URL(s) above, re-push a fix, or raise "
                f"APIS_MAX_FIX_ROUNDS (currently {self.config.max_fix_rounds})."
            )
            email_eligible = bool(check_lines)
            body = (
                f"PR {ref}: required CI is failing after "
                f"{self.config.max_fix_rounds} auto-fix rounds. Escalating — "
                "needs your attention. Merge held.\n"
            )
            if check_lines:
                body += "Failing checks:\n" + "\n".join(check_lines) + "\n"
            body += action
            if trigger.html_url:
                body += f"\nPR: {trigger.html_url}"
            self.notifier.send(
                body,
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
                dedupe_key=dedupe_key,
                email_eligible=email_eligible,
            )
            return
        this_round = prior_rounds + 1
        route, route_facts = self._fix_round_route(trigger)
        if route == "hold":
            self._hold_fix_round(trigger, "CI-fix", this_round, route_facts)
            return
        if route == "fly":
            failing = await self._failing_check_runs(trigger)
            checks = "\n".join(
                f"- {c['name']}: {c.get('html_url') or 'no link'}"
                for c in failing if c.get("name")
            ) or "- (the failing checks could not be listed; read the PR's checks)"
            # Recorded only once the filing is confirmed: a failed filing
            # does not use up a round.
            if await self._file_fly_correction(
                trigger, kind="CI-fix", round_n=this_round,
                body=f"Failing required checks:\n{checks}", facts=route_facts,
            ):
                await self._record_fix_round(trigger, this_round)
            return
        record_after_run = cloud_only.enabled()  # as for a review fix round
        if not record_after_run:
            await self._record_fix_round(trigger, this_round)
        head_before = await self._pr_head_sha(trigger)
        ci_signals = await self._tier_signals(
            trigger, prior_attempt_failed=this_round > 1
        )
        cicada_result = await run_skill(
            "cicada",
            self._cicada_ci_fix_prompt(trigger, parent, this_round),
            github_token=_token_for_agent_on_repo("cicada", trigger.repository),
            include_github_contract=True,
            notifier=self.notifier,
            # Reading failing-check logs and fixing the reported cause is
            # mechanical triage, not review judgement — eligible for
            # claude-local per local_provider.MECHANICAL_WORK_CLASSES.
            work_class="ci_log_triage",
            action_class=model_tiering.ACTION_CI_LOG_TRIAGE,
            escalation_signals=ci_signals,
            # Commits as the agent, unsigned; refused with no identity.
            agent_git_identity=True,
            task_free=True,  # an issue/PR dispatch, not a Neotoma task
        )
        if record_after_run:
            if getattr(cicada_result, "local_launch_refused", False):
                self._report_refused_fix_round(
                    trigger, "CI-fix", this_round, cicada_result)
                return
            # A run happened: count it before any early return below.
            await self._record_fix_round(trigger, this_round)
        if detect_auth_failure(cicada_result.stdout, cicada_result.stderr):
            await self._handle_panel_auth_failure(trigger, "cicada")
            return
        if not cicada_result.ok:
            self.notifier.send(
                f"PR {ref}: CI-fix round {this_round} — Cicada could not resolve "
                "the failing checks. Needs your attention. Merge held.",
                priority=Priority.OPERATOR_DECISION,
                handler=DAEMON_NAME,
            )
            return
        if await self._escalate_noop_fix_round(
            trigger, "CI-fix", this_round, head_before
        ):
            return
        log.info(
            f"[{DAEMON_NAME}] {ref}: dispatched CI-fix round {this_round} to "
            "Cicada; awaiting its push to re-review"
        )

    @staticmethod
    def _fix_guidance_prompt(
        trigger: SwarmTrigger, lens: str, agent: str, findings: str
    ) -> str:
        t = trigger
        return (
            f"Invoke the {agent} review agent per your appended system prompt.\n\n"
            f"The PR review panel returned BLOCKING findings under YOUR ({lens}) "
            f"lens on PR {t.repository}#{t.number}: {t.title}\n{t.html_url}\n\n"
            "Produce concrete, actionable fix GUIDANCE for the implementer "
            "(Cicada) — what to change and why, in your domain voice. Do NOT "
            "write the code yourself; you are the reviewer, Cicada implements. "
            "Be specific: name files, functions, and the exact change per "
            "finding. If a finding is actually a false positive, say so and why "
            "so Cicada can note it rather than force a change.\n\n"
            "----- BLOCKING FINDINGS (your lens) -----\n"
            f"{findings}\n"
            "----- END FINDINGS -----\n\n"
            f"{_agent_prompt_instruction(agent, lens + ' reviewer')}"
        )

    @staticmethod
    def _cicada_fix_prompt(
        trigger: SwarmTrigger, parent: int | None, round_n: int, guidance: str
    ) -> str:
        t = trigger
        return (
            "Invoke the cicada agent per your appended system prompt.\n\n"
            f"PR {t.repository}#{t.number} ({t.title}) got REQUEST_CHANGES from "
            f"the review panel (auto-fix round {round_n}). Address the review "
            "guidance below on the PR's existing branch, then push. Your push "
            "re-runs the panel automatically — do NOT open a new PR and do NOT "
            "merge.\n\n"
            f"Parent issue: #{parent if parent else 'unknown'}.\n"
            f"Check out and work on the PR branch for {t.repository}#{t.number} "
            f"({t.html_url}); commit with the ateles-agent identity and push to "
            "update this PR.\n\n"
            "Apply the per-lens guidance; where a reviewer flagged a false "
            "positive, note it in your commit/PR comment instead of forcing a "
            "change. Run the tests and self-review before pushing.\n\n"
            "----- CONSOLIDATED REVIEW GUIDANCE -----\n"
            f"{guidance}\n"
            "----- END GUIDANCE -----\n\n"
            f"{_agent_prompt_instruction('cicada', 'issue worker')}\n\n"
            "AUTONOMY GUARDRAIL — DO NOT MERGE. Merge stays operator-gated."
        )

    @staticmethod
    def _cicada_ci_fix_prompt(
        trigger: SwarmTrigger, parent: int | None, round_n: int
    ) -> str:
        t = trigger
        return (
            "Invoke the cicada agent per your appended system prompt.\n\n"
            f"PR {t.repository}#{t.number} ({t.title}) passed panel review but "
            f"required CI is FAILING (auto-fix round {round_n}). Check out the "
            "PR branch, read the failing checks "
            f"(`gh pr checks {t.number} --repo {t.repository}` and the run logs), "
            "fix the cause, run the tests locally, then push to update this PR. "
            "Your push re-runs the panel + CI automatically — do NOT open a new "
            "PR and do NOT merge.\n\n"
            f"Parent issue: #{parent if parent else 'unknown'}. {t.html_url}\n\n"
            f"{_agent_prompt_instruction('cicada', 'issue worker')}\n\n"
            "AUTONOMY GUARDRAIL — DO NOT MERGE. Merge stays operator-gated."
        )

    # ── issue_comment pipeline (ateles#112) ─────────────────────────────────

    async def _handle_issue_comment(self, trigger: SwarmTrigger) -> None:
        """Handle an issue_comment webhook event.

        Reacts to operator commands (only _OPERATOR_LOGIN may invoke any of them):
          /confirm-gates-clear  — waive unsigned pre-impl gates + re-trigger PR pipeline.
          /swarm-run            — re-run the full issue pipeline (Lanius triage +
                                  expectation pre-registration + Pavo scoping) on the
                                  existing issue.  Useful for iteration testing after a
                                  design increment without closing/re-opening the issue.
          /approve              — (Phase H1) approve the pending pre-merge checkpoint:
                                  resolve the checkpoint_brief, post a confirmation,
                                  remove the operator from PR reviewers, hand back to
                                  Vanellus.  Does NOT auto-merge (conservative; operator
                                  may then merge directly on GitHub).
          /reject <reason>      — (Phase H1) reject the pending checkpoint; record the
                                  reason (text after "/reject "); resolve as rejected;
                                  remove operator from reviewers.  Does NOT proceed.
          /hold                 — (Phase H1) park: ack only, leave checkpoint blocking
                                  and operator still requested as reviewer.

        Priority: /confirm-gates-clear wins if present alongside any other command
        (gate clearance is the most time-sensitive action).  Among H1 commands:
        /approve > /reject > /hold (first match dispatched).

        All other comments are silently ignored — this is the best-effort,
        never-crash path.

        Security guardrail: only _OPERATOR_LOGIN may invoke any command.  Any
        other commenter — including swarm agents — is silently ignored.
        """
        comment_author = trigger.comment_author
        comment_body = (trigger.comment_body or "").strip()
        ref = f"{trigger.repository}#{trigger.number}"

        # Guard 0: bot/machine-account self-trigger prevention (neotoma#1686).
        # A swarm confirmation comment containing the command token would re-fire
        # the handler via its own issue_comment webhook.  Return immediately for
        # ANY known bot identity — before even checking for command tokens — so
        # no swarm-authored comment can ever reach the dispatch path.  This is
        # stronger than the operator-login positive check (Guard 2) and must
        # come first so it cannot be bypassed by a comment_author that happens to
        # match the operator login (defence-in-depth).
        if _is_bot_author(comment_author):
            log.debug(
                f"[{DAEMON_NAME}] issue_comment on {ref} from bot/machine "
                f"account {comment_author!r} — ignored (self-trigger prevention)"
            )
            return

        has_gates_clear = _CONFIRM_GATES_CLEAR_CMD in comment_body
        has_swarm_run = _SWARM_RUN_CMD in comment_body
        # Phase H1 commands — check with word-boundary awareness: "/approve" must
        # not match "/approve-something-else".  Simple startswith/split check:
        # a command is present when the token appears as a standalone word (i.e.
        # followed by whitespace, end-of-string, or a space-delimited argument).
        has_approve = bool(
            re.search(r"(?:^|\s)/approve(?:\s|$)", comment_body)
        )
        has_reject = bool(
            re.search(r"(?:^|\s)/reject(?:\s|$)", comment_body)
        )
        has_hold = bool(
            re.search(r"(?:^|\s)/hold(?:\s|$)", comment_body)
        )

        # Guard 1: only react when a known command is present.
        if not any([has_gates_clear, has_swarm_run, has_approve, has_reject, has_hold]):
            log.debug(
                f"[{DAEMON_NAME}] issue_comment on {ref} has no recognised "
                f"command — ignored"
            )
            return

        # Guard 2: operator-only guardrail (applies to all commands).
        if comment_author.lower() != _OPERATOR_LOGIN.lower():
            # Pick whichever command was detected for the log message.
            cmd = (
                _CONFIRM_GATES_CLEAR_CMD if has_gates_clear
                else _SWARM_RUN_CMD if has_swarm_run
                else _APPROVE_CMD if has_approve
                else _REJECT_CMD if has_reject
                else _HOLD_CMD
            )
            log.warning(
                f"[{DAEMON_NAME}] {cmd} from non-operator {comment_author!r} "
                f"on {ref} — ignored (operator login: {_OPERATOR_LOGIN!r})"
            )
            return

        # Dispatch: /confirm-gates-clear wins over everything when present.
        # Among H1 commands: /approve > /reject > /hold.
        if has_gates_clear:
            await self._handle_confirm_gates_clear(trigger)
        elif has_swarm_run:
            await self._handle_swarm_run(trigger)
        elif has_approve:
            await self._handle_approve(trigger)
        elif has_reject:
            await self._handle_reject(trigger)
        else:
            await self._handle_hold(trigger)

    async def _handle_confirm_gates_clear(self, trigger: SwarmTrigger) -> None:
        """Execute the /confirm-gates-clear operator command.

        Waives all unsigned pre-impl gates on the issue and re-triggers the PR
        pipeline if the comment is on a PR.  Internal helper called from
        _handle_issue_comment after all guards pass.
        """
        ref = f"{trigger.repository}#{trigger.number}"

        log.info(
            f"[{DAEMON_NAME}] operator {_CONFIRM_GATES_CLEAR_CMD} received "
            f"on {ref} (comment #{trigger.comment_id})"
        )
        self.notifier.send(
            f"Operator cleared gates on {ref} via {_CONFIRM_GATES_CLEAR_CMD} — "
            "waiving unsigned pre-impl gates and re-triggering PR pipeline",
            priority=Priority.INFO,
            handler=DAEMON_NAME,
        )

        # Perform the waive DISPATCHER-SIDE (ateles#285). This is a mechanical
        # state transition with no judgement in it, so it does not go through
        # an agent turn: the dispatcher corrects each unsigned pre-impl gate to
        # "waived", appends to owner_history, RE-READS to verify the write
        # landed, and posts an operator-visible comment either way.
        await self._waive_gates(trigger)

        # If the comment is on a PR, re-run the PR pipeline immediately.
        # If it's on the parent issue, the operator needs to re-push or
        # re-open the PR to re-trigger (we log a note).
        if trigger.comment_on_pr:
            # Build a minimal PR-shaped trigger from the issue_comment data
            # so _handle_pr can be called directly.
            pr_trigger = SwarmTrigger(
                kind="pr_opened",
                repository=trigger.repository,
                number=trigger.number,
                title=trigger.title,
                body=trigger.body,
                author=trigger.author,
                html_url=trigger.html_url,
                delivery_id=trigger.delivery_id,
                action="reopened",
                labels=trigger.labels,
                raw=trigger.raw,
            )
            log.info(
                f"[{DAEMON_NAME}] re-triggering PR pipeline for {ref} "
                "after gate waive"
            )
            await self._handle_pr(pr_trigger)
        else:
            log.info(
                f"[{DAEMON_NAME}] gates waived on issue {ref}; "
                "PR pipeline will re-run on next push or re-open"
            )
            self.notifier.send(
                f"Gates waived on issue {ref}. Re-push or re-open the PR to "
                "trigger the review panel.",
                priority=Priority.INFO,
                handler=DAEMON_NAME,
            )

    async def _handle_swarm_run(self, trigger: SwarmTrigger) -> None:
        """Execute the /swarm-run operator command.

        Re-runs the full issue pipeline (Lanius triage + expectation
        pre-registration + Pavo scoping) for the issue referenced by this
        issue_comment trigger.

        The issue_comment SwarmTrigger is already populated with the issue's
        title, body, and labels by github_gateway.parse_github_event (from the
        `issue` object in the comment event payload) — no additional gh fetch
        is needed in the normal case.  If any of those fields are empty (e.g.
        a legacy delivery with a sparse payload) we fetch them from the GitHub
        API before calling _handle_issue_opened.

        Best-effort: posts a confirming comment before starting, then calls
        _handle_issue_opened.  Never raises.
        """
        ref = f"{trigger.repository}#{trigger.number}"

        log.info(
            f"[{DAEMON_NAME}] operator {_SWARM_RUN_CMD} received on {ref} "
            f"(comment #{trigger.comment_id})"
        )
        self.notifier.send(
            f"Operator /swarm-run on {ref} — re-running the issue pipeline",
            priority=Priority.INFO,
            handler=DAEMON_NAME,
        )

        # Post a confirming comment so the re-run is visible on GitHub.
        # Best-effort: failures here must not block the pipeline.
        try:
            await self._post_swarm_run_comment(trigger)
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] failed to post /swarm-run confirmation "
                f"comment on {ref}: {exc}"
            )

        # Build an issue-shaped trigger from the comment event fields.
        # parse_github_event populates title/body/labels from the issue object
        # in the issue_comment payload, so these are available on trigger
        # without a separate API call.  If they're empty (sparse payload),
        # fetch them.
        issue_title = trigger.title
        issue_body = trigger.body
        issue_labels = trigger.labels

        if not issue_title:
            fetched = await self._fetch_issue_fields(
                trigger.repository, trigger.number
            )
            if fetched:
                issue_title = fetched.get("title", "")
                issue_body = fetched.get("body", "")
                issue_labels = [
                    lbl.get("name", "") for lbl in fetched.get("labels", [])
                ]

        issue_trigger = SwarmTrigger(
            kind="issue_opened",
            repository=trigger.repository,
            number=trigger.number,
            title=issue_title,
            body=issue_body,
            author=trigger.author,
            html_url=trigger.html_url,
            delivery_id=trigger.delivery_id,
            action="reopened",
            labels=issue_labels,
            raw=trigger.raw,
        )

        log.info(
            f"[{DAEMON_NAME}] re-running issue pipeline for {ref} "
            f"via {_SWARM_RUN_CMD}"
        )
        await self._handle_issue_opened(issue_trigger)

    # ── Phase H1: /approve /reject /hold — pre-merge checkpoint verdicts ──────

    async def _handle_pr_review(self, trigger: SwarmTrigger) -> None:
        """Handle a GitHub pull_request_review "submitted" event (approval loop).

        The operator clicking "Approve" in the PR review UI is a second approval
        entry point, equivalent to the /approve issue comment. Guards, in order:

          - Bot/machine reviewers are ignored (defence-in-depth; a swarm agent
            review must never drive a merge).
          - Only the operator login may approve-to-merge (same guard as the
            comment commands).
          - Only state == "approved" acts. "changes_requested" / "commented" /
            "dismissed" are acknowledged in the log and ignored — they are not
            an approval.

        A qualifying approval routes to the SHARED _approve_and_maybe_merge path,
        so the merge boundary (APIS_APPROVAL_TRIGGERS_MERGE) is honoured
        identically to the other entry points.
        """
        ref = f"{trigger.repository}#{trigger.number}"
        reviewer = trigger.review_author or ""
        state = trigger.review_state or ""

        if _is_bot_author(reviewer):
            log.debug(
                f"[{DAEMON_NAME}] pr_review on {ref} from bot/machine "
                f"{reviewer!r} — ignored (self-trigger prevention)"
            )
            return
        if reviewer.lower() != _OPERATOR_LOGIN.lower():
            log.debug(
                f"[{DAEMON_NAME}] pr_review on {ref} from non-operator "
                f"{reviewer!r} — ignored (operator login: {_OPERATOR_LOGIN!r})"
            )
            return
        if state != "approved":
            log.info(
                f"[{DAEMON_NAME}] pr_review on {ref} by operator is "
                f"{state!r}, not 'approved' — no merge action"
            )
            return

        if await self._release_review_handled(trigger):
            return
        log.info(
            f"[{DAEMON_NAME}] operator GitHub review APPROVED on {ref} — "
            "routing to shared approval path"
        )
        await self._approve_and_maybe_merge(trigger, source="GitHub review")

    def _release_review_gate(self, trigger: SwarmTrigger):
        """The release-review publish gate, or None when it does not apply.

        None (no network call) unless ATELES_PUBLISH_ON_OPERATOR_REVIEW is
        exactly "1" and the trigger is on the release repository.
        """
        return self._release_review_gate_for(trigger.repository)

    def _release_review_gate_for(self, repository: str):
        """``_release_review_gate`` keyed by repository alone."""
        if not release_review_approval.enabled():
            return None
        if not release_review_approval.is_release_repo(
            repository, PHOENICURUS_RELEASE_REPO
        ):
            return None
        gate = self.__dict__.get("_release_review")
        if gate is None:
            gate = release_review_approval.build_for_dispatcher(
                self, sys.modules[__name__]
            )
            self.__dict__["_release_review"] = gate
        return gate

    def _release_red_alert(self, version: str, detail: str) -> None:
        """The dispatcher's red release alert, raised for the release-review gate."""
        self.notifier.send(
            f"🔴 Release {version} {detail}",
            priority=Priority.BLOCKER,
            handler=DAEMON_NAME,
        )

    async def _release_merge_refusal(self, repo: str, pr_number: int) -> str:
        """Why ``_merge_pr`` must not merge this pull request ("" when it may).

        Only while ATELES_PUBLISH_ON_OPERATOR_REVIEW is exactly "1" and only in
        the release repository: a release pull request (head branch
        ``release/<version>``, read live; unreadable counts as one) is merged
        by publish.py after the operator's review, never by a dispatcher
        merge, whichever caller asked.
        """
        gate = self._release_review_gate_for(repo)
        if gate is None:
            return ""
        try:
            return await gate.merge_refusal(repo, pr_number)
        except Exception as exc:  # unreadable holds the merge (logged below)
            log.exception(
                f"[{DAEMON_NAME}] release merge check on {repo}#{pr_number} "
                f"stopped on an unexpected error ({exc.__class__.__name__})"
            )
            self._release_red_alert(
                f"check on {repo}#{pr_number}",
                "merge held: the release check stopped on an unexpected error "
                f"({exc.__class__.__name__}).",
            )
            return f"merge held: the release check could not run ({exc.__class__.__name__})"

    async def _release_review_handled(self, trigger: SwarmTrigger) -> bool:
        """True when a release PR review was published or refused by the gate."""
        gate = self._release_review_gate(trigger)
        return gate is not None and await gate.handle_review(trigger)

    async def _release_entrance_closed(self, trigger: SwarmTrigger, source: str) -> bool:
        """True when a comment/email approval on a release PR must stop here."""
        gate = self._release_review_gate(trigger)
        return gate is not None and await gate.guard_other_entrance(trigger, source)

    async def _handle_email_approve(self, trigger: SwarmTrigger) -> None:
        """Handle an operator email-reply approval (approval loop).

        The Apis gateway's /approve-email route already authenticated the caller
        (shared secret) and Turdus already verified the reply came from the
        operator's own address and carried APPROVE + the correlation token. The
        trigger arrives pre-attributed to the operator, so we route straight to
        the shared approval path — the merge gate (APIS_APPROVAL_TRIGGERS_MERGE)
        applies identically to every channel.
        """
        ref = f"{trigger.repository}#{trigger.number}"
        log.info(
            f"[{DAEMON_NAME}] operator email APPROVE on {ref} — "
            "routing to shared approval path"
        )
        if await self._release_entrance_closed(trigger, "email approval"):
            return
        await self._approve_and_maybe_merge(trigger, source="email reply")

    async def _handle_ci_status(self, trigger: SwarmTrigger) -> None:
        """React to a completed CI rollup (check_suite:completed) for a PR head.

        Closes the last loop-closure gap (ateles#197): previously only a re-push
        re-ran the pipeline, so a PR that was review-clear but CI-pending held
        silently even after CI later went green, and a post-review CI failure was
        invisible until a human looked. Now:

          - required CI failed → route back to Cicada for a fix (bounded, shared
            with the push path via _route_ci_failure);
          - required CI green AND the panel verdict is already clear → in
            operator-gated mode, run readiness so the operator gets the
            (now-truthful) merge-ready signal; in auto-merge mode, re-run the
            exact-head panel so canonical durability is freshly proved with
            its expected lens set before readiness is reachable.

        Guards: resolve the PR from the check_suite's associated PRs; SKIP if the
        suite's head_sha is not the PR's CURRENT head (a stale check for a
        superseded commit must not drive anything); do nothing unless review is
        already clear (CI-green on an unreviewed PR is not merge-ready — the
        normal panel path owns that). Fully best-effort; never raises.

        The stale-head skip is silent by design, not a hold: GitHub creates a
        distinct check_suite object per (head_sha, CI app), so a stale event
        for a superseded commit never suppresses or replaces the check_suite
        for the PR's current head — that head gets its own independent
        check_suite:completed event once its checks finish. A stale skip can
        therefore never be the terminal CI event for a PR; the current head's
        own completion re-drives this handler. Notifying on every stale skip
        would page the operator on ordinary out-of-order delivery, which is
        ateles#197 with `ci` swapped for `status`.
        """
        # Auto-release retry: a CI rollup completing on the release repo's
        # default branch is how a push_main that deferred on in-progress/red CI
        # gets a second chance. The merge webhook fires before that merge's CI
        # finishes, so _handle_push_main often hits `ci is None` and defers
        # WITHOUT stamping the SHA lock; when the same commit's CI later goes
        # green this event re-invokes prepare, which now sees green and prepares.
        # A default-branch suite carries no associated PR, so this must run
        # before the no-PR early return below.
        if (
            trigger.repository == PHOENICURUS_RELEASE_REPO
            and trigger.ci_head_branch == PHOENICURUS_RELEASE_BRANCH
        ):
            if trigger.ci_conclusion == "success":
                log.info(
                    f"[{DAEMON_NAME}] {PHOENICURUS_RELEASE_BRANCH} CI succeeded on "
                    f"{trigger.repository} ({trigger.ci_head_sha[:9]}) — retrying "
                    "release prep"
                )
                push_like = SwarmTrigger(
                    kind="push_main",
                    repository=trigger.repository,
                    number=0,
                    title="",
                    body="",
                    author="",
                    html_url="",
                    delivery_id=trigger.delivery_id,
                    action="push",
                    push_ref=f"refs/heads/{PHOENICURUS_RELEASE_BRANCH}",
                    push_after=trigger.ci_head_sha,
                )
                await self._handle_push_main(push_like)
            else:
                log.info(
                    f"[{DAEMON_NAME}] {PHOENICURUS_RELEASE_BRANCH} CI on "
                    f"{trigger.repository} concluded {trigger.ci_conclusion!r} — "
                    "no release retry"
                )
            return

        pr_number = next((n for n in trigger.ci_pr_numbers if n), 0) or trigger.number
        if not pr_number:
            log.debug(
                f"[{DAEMON_NAME}] ci_status on {trigger.repository} carried no "
                "associated PR — ignored"
            )
            return
        ref = f"{trigger.repository}#{pr_number}"

        pr = await self._fetch_pr(trigger.repository, pr_number)
        if not pr:
            # Fetch failed; fail-open (a later event or push re-drives) but the
            # operator must see the loop-closure event was dropped rather than
            # silently vanishing (ateles#197's core failure mode).
            self.notifier.send(
                f"CI-completion event for {ref}: could not fetch PR — the "
                "read failed. Loop-closure may be delayed; a later event or "
                "push will retry.",
                priority=Priority.INFO,
                handler=DAEMON_NAME,
            )
            return
        if pr.get("state") != "open" or pr.get("draft"):
            if pr.get("state") != "open":
                # A closed or merged PR has no panel to re-drive.
                self._panel_ci_holds.pop((trigger.repository.casefold(), pr_number), None)
            return
        current_head = (pr.get("head") or {}).get("sha", "")
        if trigger.ci_head_sha and current_head and trigger.ci_head_sha != current_head:
            log.info(
                f"[{DAEMON_NAME}] {ref}: check_suite head "
                f"{trigger.ci_head_sha[:9]} != PR head {current_head[:9]} — "
                "stale CI event, ignored"
            )
            return

        # Label gate before the reads (quota): with auto-merge on, every outcome
        # of the handler for a PR outside the lane is gated or a no-op (red ->
        # route to Cicada, held panel -> re-drive, green+clear -> re-panel), so
        # a gated PR leaves here and skips the checks and review reads. With
        # auto-merge off the CI-green readiness signal is deliberately ungated
        # (see the gate's notes above), so nothing may be skipped early.
        if self.config.require_label and self.config.auto_merge:
            if not await self._label_gate_allows(
                self._pr_trigger_from_api(trigger.repository, pr),
                source="ci_status_pre_read",
            ):
                return

        # The dictionary check-and-insert below contains no await, so it is an
        # atomic in-process claim on this event loop.  A plain asyncio.Lock
        # would only serialize duplicate deliveries; the waiter would still
        # launch a second full panel after the leader released it.  Waiting on
        # the leader's completion event and returning is what actually
        # coalesces equivalent overlapping deliveries.
        claim_key = (trigger.repository.casefold(), pr_number, current_head)
        existing_claim = self._ci_head_claims.get(claim_key)
        if existing_claim is not None:
            log.info(
                f"[{DAEMON_NAME}] {ref}@{current_head[:9]}: CI delivery "
                f"{trigger.delivery_id or '<none>'!r} coalesced behind "
                f"{existing_claim.delivery_id or '<none>'!r}"
            )
            await existing_claim.completed.wait()
            if (
                trigger.ci_conclusion == existing_claim.conclusion
                and existing_claim.handled
            ):
                return
            # A materially different conclusion is never a duplicate. Neither
            # is the same conclusion after a leader found aggregate CI still
            # pending/unknown or unwound through exception/cancellation.
            # Re-enter so the waiter re-fetches the PR/head and aggregate state.
            return await self._handle_ci_status(trigger)

        claim = _CIHeadClaim(
            completed=asyncio.Event(),
            conclusion=trigger.ci_conclusion,
            delivery_id=trigger.delivery_id,
        )
        self._ci_head_claims[claim_key] = claim
        try:
            claim.handled = await self._handle_ci_status_for_current_head(
                trigger, pr, current_head
            )
        finally:
            claim.completed.set()
            # Delete only our own claim. This is defensive against future code
            # that may replace a claim while a cancelled leader unwinds.
            if self._ci_head_claims.get(claim_key) is claim:
                self._ci_head_claims.pop(claim_key, None)

    async def _handle_ci_status_for_current_head(
        self,
        trigger: SwarmTrigger,
        pr: dict,
        current_head: str,
    ) -> bool:
        """Process one claimed delayed-CI attempt for an exact live PR head."""
        pr_number = pr.get("number", 0) or trigger.number
        ref = f"{trigger.repository}#{pr_number}"

        # Build a PR-shaped trigger the readiness/route helpers expect.
        # Its delivery_id intentionally remains empty. handle_trigger already
        # queued one harness_event audit row for every GitHub delivery before
        # claims are coalesced (best effort: a full queue drops it, and nothing
        # reads it back); downstream panel state is canonically keyed by PR,
        # exact head, lens and content, not by whichever equivalent delivery
        # happened to win this in-process claim.
        pr_trigger = self._pr_trigger_from_api(trigger.repository, pr)
        parent = self._parent_issue_number(pr_trigger.body, trigger.repository)

        # Terminal CI conclusion → failing? Route back (bounded), regardless of
        # review state: a broken build must be fixed to merge.
        ci = await self._required_ci_state(pr_trigger)
        if ci == "failing":
            # Label gate (ateles#1269): routing a red build to Cicada is
            # automatic software work on the PR. A gated PR is left to the
            # session that owns it; handled=True, since there is nothing for a
            # coalesced waiter to redo.
            if not await self._label_gate_allows(
                pr_trigger, source="ci_status_route_ci_failure"
            ):
                return True
            log.info(f"[{DAEMON_NAME}] {ref}: CI completed failing — routing to fix")
            await self._route_ci_failure(pr_trigger, parent)
            return True
        if ci == CI_STATE_PR_BODY_ONLY:
            if not await self._label_gate_allows(
                pr_trigger, source="ci_status_pr_body_check"
            ):
                return True
            log.info(
                f"[{DAEMON_NAME}] {ref}: only PR-body checks failing — "
                "asking the author to edit the body; no fix round"
            )
            await self._note_pr_body_check_failure(pr_trigger)
            return True
        # A review panel held back until this head's checks are green is
        # re-dispatched by the check completion that may have made them green.
        # `_handle_pr` re-reads the gate itself, so a head that is still not
        # green simply stays held; this branch never decides green.
        held = self._panel_ci_holds.get((trigger.repository.casefold(), pr_number))
        if held is not None and held.head == _normalise_full_sha(current_head):
            if not await self._label_gate_allows(
                pr_trigger, source="ci_status_held_panel"
            ):
                return True
            log.info(
                f"[{DAEMON_NAME}] {ref}: checks completed on held head "
                f"{current_head[:9]} — re-driving the held review panel"
            )
            await self._handle_pr(pr_trigger)
            # Handled only if the hold lifted and the panel ran; a head still
            # held is not handled, so an equivalent later completion re-drives it.
            return (trigger.repository.casefold(), pr_number) not in self._panel_ci_holds
        if ci != "green":
            # Pending/unknown is not handled: an overlapping same-conclusion
            # completion may be the suite that makes the aggregate conclusive.
            return False

        # Condition resolved for this head: allow a later same-head CI
        # exhaustion to re-notify (ateles#1165). Clear even when review is
        # not yet clear — that early-return below would otherwise leave the
        # key stuck until a new head.
        green_head = _normalise_full_sha(current_head) or current_head
        if green_head:
            self.notifier.clear_dedupe(
                f"ci-exhausted:{trigger.repository}#{pr_number}:{green_head}"
            )

        # CI green: only advance the merge-ready signal if review is ALREADY
        # clear. An unreviewed PR going green is the panel path's job, not ours.
        if not await self._pr_review_is_clear(
            trigger.repository, pr_number, current_head
        ):
            log.info(
                f"[{DAEMON_NAME}] {ref}: CI green but no clear panel verdict yet "
                "— leaving to the review path"
            )
            return True
        if self.config.auto_merge:
            # A delayed CI event no longer has the expected panel manifest in
            # memory. The canonical rows identify what exists, but they do not
            # persist the expected lens set, so a query cannot distinguish a
            # legitimate reduced panel from a silently omitted review. Re-run
            # the exact-head PR path instead: it selects the expected panel,
            # writes and reads back pull_request, pr_review, and
            # security_finding state, and only then reaches readiness with the
            # fresh binding receipt it created. Never reconstruct GitHub
            # approval and merge directly from this delayed callback.
            # Label gate (ateles#1269): the re-panel re-enters _handle_pr, the
            # automatic review panel, so it passes the same gate a webhook
            # delivery does.
            if not await self._label_gate_allows(
                pr_trigger, source="ci_status_repanel"
            ):
                return True
            log.info(
                f"[{DAEMON_NAME}] {ref}: CI green + review clear — re-running "
                "the exact-head panel to re-prove canonical durability"
            )
            await self._handle_pr(pr_trigger)
            return True
        log.info(f"[{DAEMON_NAME}] {ref}: CI green + review clear — gating readiness")
        # Pass the CI state we already computed so the gate does not re-fetch it.
        await self._gate_merge_readiness(
            pr_trigger,
            parent,
            panel=[],
            ci_state=ci,
            reviewed_head=current_head,
            binding_receipt=None,
        )
        return True

    async def _binding_approval_receipt_from_github(
        self,
        repository: str,
        pr_number: int,
        head_sha: str,
        *,
        pr_author: str = "",
    ) -> ReviewBindingReceipt | None:
        """Reconstruct a durable distinct-reviewer receipt for CI loop closure."""
        expected_head = _normalise_full_sha(head_sha)
        if not expected_head or not pr_author:
            return None
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                reviews = await self._all_pr_reviews(
                    repository, pr_number, client
                )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {repository}#{pr_number}: native review "
                f"readback failed ({exc}) — auto-merge held"
            )
            return None

        def _at_head_distinct(review: dict) -> bool:
            login = str((review.get("user") or {}).get("login") or "")
            if not login or login.casefold() == pr_author.casefold():
                return False
            if _normalise_full_sha(str(review.get("commit_id") or "")) != expected_head:
                return False
            return bool(_normalise_github_review_id(review.get("id")))

        at_head = [review for review in reviews if _at_head_distinct(review)]
        if not at_head:
            return None

        latest_per_login: dict[str, dict] = {}
        for review in at_head:
            login = str((review.get("user") or {}).get("login") or "")
            key = (
                str(review.get("submitted_at") or ""),
                int(_normalise_github_review_id(review.get("id"))),
            )
            prev = latest_per_login.get(login.casefold())
            if prev is None or key > (
                str(prev.get("submitted_at") or ""),
                int(_normalise_github_review_id(prev.get("id"))),
            ):
                latest_per_login[login.casefold()] = review

        matching = [
            review
            for review in latest_per_login.values()
            if str(review.get("state") or "").upper() == "APPROVED"
        ]
        if not matching:
            return None

        def _is_bot(review: dict) -> bool:
            return (
                str((review.get("user") or {}).get("type") or "").casefold()
                == "bot"
            )

        bots = [review for review in matching if _is_bot(review)]
        candidates = bots if bots else matching
        latest = max(
            candidates,
            key=lambda review: (
                str(review.get("submitted_at") or ""),
                int(_normalise_github_review_id(review.get("id"))),
            ),
        )
        reviewer_login = str((latest.get("user") or {}).get("login") or "")
        principal = "bot" if _is_bot(latest) else "pat"
        return ReviewBindingReceipt(
            review_id=_normalise_github_review_id(latest.get("id")),
            reviewer_login=reviewer_login,
            commit_id=expected_head,
            state="APPROVED",
            principal=principal,
        )

    async def _vanellus_posted_verdict_this_run(
        self, t: SwarmTrigger, *, head_sha: str, started_at: datetime
    ) -> bool:
        """True when Vanellus's aggregation comment for *head_sha*, posted or
        updated at or after *started_at*, carries its verdict at the fixed
        position (`posted_comment_own_verdict`, the reader `panel_finished_at_head`
        uses).

        A roll-up that posts its own comment can end with stdout that is a
        summary of what it posted, not the verdict at the fixed position, so
        stdout alone cannot say the run was a review. Never raises: a read
        failure, an unpinned head or an older comment returns False, which
        leaves the limit and auth detectors reading stdout as before.
        """
        return (
            await self._vanellus_posted_aggregation_this_run(
                t, head_sha=head_sha, started_at=started_at
            )
        ) is not None

    async def _vanellus_posted_aggregation_this_run(
        self, t: SwarmTrigger, *, head_sha: str, started_at: datetime
    ) -> tuple[str, str] | None:
        """``(verdict, body)`` of Vanellus's aggregation comment for *head_sha*
        posted or updated at or after *started_at*, with the verdict read at
        the comment's fixed position (`posted_comment_own_verdict`); else None.

        Never raises: a read failure, an unpinned head, an older comment or a
        comment without a fixed-position verdict all return None.
        """
        head = _normalise_full_sha(head_sha)
        if not head:
            return None
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                comments = await self._lens_scoped_comments(
                    t.repository, t.number, client
                )
            comment = latest_aggregation_comment(comments, head_sha=head)
            if comment is None:
                return None
            stamp = comment.get("updated_at") or comment.get("created_at")
            posted = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if posted.tzinfo is None or posted < started_at:
                return None
            body = comment.get("body") or ""
            verdict = posted_comment_own_verdict(body, lens_agent="vanellus")
            if verdict is None:
                return None
            return verdict, body
        except Exception as exc:  # noqa: BLE001
            log.warning(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: posted-aggregation "
                f"read failed ({exc}) — no posted verdict read"
            )
            return None

    async def _resolve_posted_review_verdict(
        self, t: SwarmTrigger, stdout: str, *,
        expected_head: str, started_at: datetime,
    ) -> tuple[str | None, str | None]:
        """The verdict of a run accepted on its current-run posted comment.

        That comment is the conclusion, so it is read back here and its
        fixed-position verdict returned with its body; stdout is NOT parsed
        for a verdict, because a summary can mention another token anywhere.
        A different token in stdout is logged and ignored. When the comment
        cannot be read back (head moved, comment gone, older than this run,
        no fixed-position verdict, read failure) this returns ``(None, None)``
        and the caller treats the review as incomplete; it never falls back
        to stdout. Never raises.
        """
        current_head = await self._pr_head_sha(t)
        if not current_head or current_head != expected_head:
            return None, None
        posted = await self._vanellus_posted_aggregation_this_run(
            t, head_sha=current_head, started_at=started_at
        )
        if posted is None:
            log.warning(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: run was accepted on "
                "its posted aggregation comment, which could not be read back — "
                "review incomplete (stdout is not used)"
            )
            return None, None
        verdict, body = posted
        stdout_verdict = parse_review_verdict(stdout)
        if stdout_verdict is not None and stdout_verdict != verdict:
            log.warning(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: stdout mentions "
                f"verdict {stdout_verdict!r} but the posted aggregation comment "
                f"says {verdict!r} — using the posted comment"
            )
        return verdict, body

    async def _resolve_review_verdict(
        self, t: SwarmTrigger, stdout: str, *,
        expected_head: str | None = None, started_at: datetime | None = None,
    ) -> tuple[str | None, bool]:
        """Resolve the panel verdict: stdout first, the PR comment as fallback.

        ateles#292: `parse_review_verdict` reads Vanellus's stdout, but Vanellus
        posts its aggregated verdict to GitHub without reliably repeating it
        inline (observed: 3 of 4 production emissions parsed as None). A missed
        token downgrades a real REQUEST_CHANGES to the inert COMMENT on the
        native review — precisely the state ateles#241 exists to record. So when
        stdout carries no token, re-read the durable artifact: the Vanellus
        aggregation comment already on the PR, marked with
        ``_VANELLUS_COMMENT_MARKER``.

        Returns ``(verdict, used_fallback)``. ``verdict`` is None when neither
        source carries a valid token — the caller still treats None as not-clear
        (``review_verdict_is_clear(None)`` is False), so behaviour on total
        failure is unchanged from before this fallback existed.

        Best-effort — NEVER raises. A GitHub hiccup falls through to
        ``(None, False)`` rather than breaking ``_handle_pr``.

        Ordering note: this runs after ``_post_missing_vanellus_comment``, which
        reposts Vanellus's stdout when no aggregation comment landed. So the
        comment section has already settled — this is not a race against
        comment-posting latency.
        """
        current_head = await self._pr_head_sha(t)
        if not current_head or (expected_head is not None and current_head != expected_head):
            return None, False
        verdict = parse_review_verdict(stdout)
        if verdict is not None:
            return verdict, False

        try:
            async with httpx.AsyncClient(timeout=30) as client:
                # ateles#430: page the full list, then select the NEWEST
                # aggregation client-side. GitHub ignores sort/direction here,
                # so position in the response says nothing about recency.
                comments = await self._lens_scoped_comments(
                    t.repository, t.number, client
                )
                # #764: head pin is the authoritative HTML commit= marker, never
                # a prose "Reviewed commit:" line. Pass the live head so legacy
                # marker-only comments cannot recover a verdict for this head.
                head_sha = _normalise_full_sha(current_head)
                candidates = [
                    c
                    for c in comments
                    if _AGGREGATION_MARKER_RE.search(c.get("body") or "")
                ]
                comment = latest_aggregation_comment(comments, head_sha=head_sha)
                if comment is not None:
                    body = comment.get("body") or ""
                    # #993: a fallback must also be from THIS run. A same-head
                    # historical comment updated before aggregation started is
                    # not current work and must not stand in for stdout.
                    if started_at is not None:
                        stamp = comment.get("updated_at") or comment.get("created_at")
                        try:
                            updated = datetime.fromisoformat(
                                str(stamp).replace("Z", "+00:00")
                            )
                            if updated.tzinfo is None or updated < started_at:
                                return None, False
                        except (TypeError, ValueError):
                            return None, False
                    fallback_verdict = parse_review_verdict(body)
                    if fallback_verdict is None:
                        # Marker present but no token — a prose-only aggregation.
                        # Do not loosen the regex; report no verdict.
                        log.warning(
                            f"[{DAEMON_NAME}] {t.repository}#{t.number}: Vanellus "
                            "aggregation comment carries no verdict token either "
                            "— no verdict recovered"
                        )
                        return None, False
                    log.info(
                        f"[{DAEMON_NAME}] {t.repository}#{t.number}: stdout had no "
                        f"verdict token — recovered {fallback_verdict!r} from the "
                        "Vanellus aggregation comment (fallback fired) "
                        f"[comment id={comment.get('id')} "
                        f"created_at={comment.get('created_at')} "
                        f"of {len(candidates)} candidate(s)]"
                    )
                    return fallback_verdict, True
                log.warning(
                    f"[{DAEMON_NAME}] {t.repository}#{t.number}: no Vanellus "
                    "aggregation comment found — no verdict recovered"
                )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: comment fallback read "
                f"failed ({exc}) — falling back to no-verdict"
            )
        return None, False

    async def _pr_review_is_clear(
        self, repository: str, pr_number: int, head_sha: str = ""
    ) -> bool:
        """True when the latest Vanellus aggregation on the PR is a clear verdict.

        Pages the PR's full comment list and selects the newest aggregation
        CLIENT-SIDE by ``created_at`` (ateles#430). The previous implementation
        passed ``sort=created&direction=desc`` and returned the first marker
        match, believing that was newest-first. GitHub ignores both parameters
        on this endpoint, so it read the OLDEST aggregation.

        That failed UNSAFE on the one path where it matters most: an early
        ``APPROVE`` superseded by a later ``REQUEST_CHANGES`` read as clear, and
        the PR would merge on an approval the panel had already withdrawn.

        Still fail-closed (False) on any error, and now also False when the page
        cap is hit without finding a marker — never claim merge-ready off a read
        that may have missed the verdict.

        Reads the aggregation through `review_blocks_merge`, the same predicate
        the panel path uses, so this gate cannot drift from it. It previously
        tested the parsed TOKEN alone while holding the body that carried the
        findings: a `**COMMENT**` aggregation listing a `[BLOCKING]` item read as
        clear here, and since this is the CI-green path, a PR could reach
        merge-ready on an aggregation that named its own blocker.

        ateles#938 backlog guard — SIGNED_OFF is head-pinned. Teaching the
        parser SIGNED_OFF makes every historical `**SIGNED_OFF**` aggregation
        retroactively parseable, including ones written against a PR head that
        has since moved. Per the issue's ruling, such a verdict counts as
        clear ONLY when its `Reviewed commit:` line matches the PR's CURRENT
        head SHA (`signed_off_is_head_pinned`); a `signed_off` that fails that
        check is treated as NOT clear here — same as a stale REQUEST_CHANGES —
        so a merge-ready signal is never raised off a sign-off that judged an
        earlier revision of the diff. This does not touch REQUEST_CHANGES,
        BLOCKED, or unparseable handling, which were already correct; it is
        additive only for the newly-accepted token.
        """
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                comments = await self._lens_scoped_comments(
                    repository, pr_number, client
                )
                comment = latest_aggregation_comment(comments, head_sha=head_sha)
                if comment is None:
                    return False
                body = comment.get("body") or ""
                verdict = parse_review_verdict(body)
                if review_blocks_merge(verdict, body):
                    return False
                if verdict == "signed_off" and not _normalise_full_sha(head_sha):
                    current_head = await self._pr_head_sha_for(repository, pr_number)
                    if not signed_off_is_head_pinned(body, current_head):
                        log.info(
                            f"[{DAEMON_NAME}] {repository}#{pr_number}: SIGNED_OFF "
                            "aggregation is not pinned to the current head "
                            f"({current_head!r}) — treating as not-clear pending "
                            "re-review (ateles#938 backlog guard)"
                        )
                        return False
                return True
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {repository}#{pr_number}: review-verdict read "
                f"failed ({exc}) — treating as not-clear"
            )
            return False

    async def _github_pr_get(self, client, url: str, repository: str, pr_number: int):
        """GET a PR, waiting out a short GitHub rate-limit burst in place.

        A 403/429 that `github_rate_limit_wait` calls temporary is retried after
        the wait it names, at most `_GITHUB_RATE_LIMIT_ATTEMPTS` reads in all.
        Each such answer logs its `Retry-After` and `X-RateLimit-Remaining`
        values (never a credential), so a burst shows which limit it was. When
        the last read is still rate-limited the PR is remembered as such, so
        the panel defers instead of stopping (`_pr_read_rate_limited`); any
        other outcome clears that. Returns the last response either way.
        """
        key = (repository.casefold(), pr_number)
        limited = self.__dict__.setdefault("_rate_limited_pr_reads", set())
        limited.discard(key)
        seen = self.__dict__.setdefault("_github_rate_limit_headers", {})
        for attempt in range(1, _GITHUB_RATE_LIMIT_ATTEMPTS + 1):
            resp = await client.get(url, headers=self._github_headers(repository))
            wait = github_rate_limit_wait(resp)
            if wait is None:
                return resp
            headers = getattr(resp, "headers", None) or {}
            # Only these two header values are kept (never a credential), so
            # an exhausted deferral can name the limit it last saw.
            seen[key] = (
                str(headers.get("Retry-After", "absent")),
                str(headers.get("X-RateLimit-Remaining", "absent")),
            )
            log.warning(
                f"[{DAEMON_NAME}] {repository}#{pr_number}: GitHub PR read "
                f"answered {resp.status_code} rate-limited (attempt {attempt} of "
                f"{_GITHUB_RATE_LIMIT_ATTEMPTS}; Retry-After="
                f"{headers.get('Retry-After', 'absent')}, X-RateLimit-Remaining="
                f"{headers.get('X-RateLimit-Remaining', 'absent')})"
            )
            if attempt < _GITHUB_RATE_LIMIT_ATTEMPTS:
                await _rate_limit_sleep(wait)
        limited.add(key)
        return resp

    def _pr_read_rate_limited(self, repository: str, pr_number: int) -> bool:
        """True when this PR's last read ended on a temporary GitHub rate limit."""
        limited = self.__dict__.get("_rate_limited_pr_reads") or set()
        return (repository.casefold(), pr_number) in limited

    def _last_github_rate_limit_headers(
        self, repository: str, pr_number: int
    ) -> tuple[str, str]:
        """The last `Retry-After` and `X-RateLimit-Remaining` seen for this PR."""
        seen = self.__dict__.get("_github_rate_limit_headers") or {}
        return seen.get((repository.casefold(), pr_number), ("absent", "absent"))

    async def _pr_head_sha_for(self, repository: str, pr_number: int) -> str | None:
        """Current head SHA for an arbitrary (repository, pr_number) pair.

        `_pr_head_sha` takes a `SwarmTrigger`; this is the same read for call
        sites (like the ateles#938 backlog guard above) that only have the
        bare identifiers and should not construct a synthetic trigger just to
        reuse it.
        """
        url = f"https://api.github.com/repos/{repository}/pulls/{pr_number}"
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await self._github_pr_get(client, url, repository, pr_number)
                resp.raise_for_status()
                return (resp.json().get("head") or {}).get("sha")
        except Exception as exc:  # noqa: BLE001 — advisory only
            log.warning(
                f"[{DAEMON_NAME}] {repository}#{pr_number}: could not read head "
                f"SHA for SIGNED_OFF head-pinning check ({exc})"
            )
            return None

    async def check_workflow_owner_drift(self) -> list[tuple[str, str, str]]:
        """Warn if any workflow names a gate owner the swarm cannot dispatch.

        ateles#441. Run at startup, because the drift it detects is otherwise
        invisible until a gate silently fails to sign — which took four days to
        notice on #416, and two months to notice at all after the 2026-06-12
        renames.

        Fail-open and best-effort: a check that cannot read Neotoma must never
        stop the daemon booting. Returns the drift rows (empty when clean) so
        callers and tests assert on the result rather than on log output.
        """
        try:
            store = IssueSpecStore(
                self.config.neotoma_base_url, self.config.neotoma_token
            )
            data = await store._post(
                "entities/query",
                {
                    "entity_type": "workflow_definition",
                    "limit": 200,
                    "include_snapshots": True,
                },
            )
            if not data:
                log.warning(
                    f"[{DAEMON_NAME}] workflow-owner drift check: could not read "
                    "workflow_definition entities — skipped"
                )
                return []
            workflows = data.get("entities", []) or []
            drift = workflow_owner_drift(workflows, dispatchable_agents())
            if drift:
                detail = ", ".join(
                    f"{wf} gate '{gate}' -> '{owner}'" for wf, gate, owner in drift
                )
                # ERROR, not WARNING: every issue routed through an affected
                # workflow stalls at that gate showing only `pending`, and the
                # auto-build handoff stays blocked for as long as it does.
                log.error(
                    f"[{DAEMON_NAME}] WORKFLOW OWNER DRIFT — {len(drift)} gate(s) "
                    f"name an agent that cannot be dispatched: {detail}. Issues "
                    "on these workflows will stall at those gates with `pending` "
                    "and no error."
                )
                self.notifier.send(
                    f"Workflow gate owner drift ({len(drift)}): {detail}. Gates "
                    "naming these agents can never sign — correct the "
                    "workflow_definition entities.",
                    priority=Priority.BLOCKER,
                    handler=DAEMON_NAME,
                )
            else:
                log.info(
                    f"[{DAEMON_NAME}] workflow-owner drift check: "
                    f"{len(workflows)} workflow(s) clean"
                )
            return drift
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] workflow-owner drift check failed ({exc}) — "
                "continuing; this check must never block startup"
            )
            return []
    _SUPERSEDE_FAILURE_MARKER = "<!-- apis-supersede-failed commit={sha} -->"

    async def _all_pr_reviews(
        self, repository: str, number: int, client: httpx.AsyncClient
    ) -> list[dict]:
        """Every native GitHub review for a PR, following pagination."""
        url = f"https://api.github.com/repos/{repository}/pulls/{number}/reviews"
        out: list[dict] = []
        for page in range(1, _MAX_COMMENT_PAGES + 1):
            resp = await client.get(
                url,
                params={"per_page": 100, "page": page},
                headers=self._github_headers(repository),
            )
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            out.extend(batch)
            if len(batch) < 100:
                break
        return out

    async def _supersede_stale_verdicts(
        self, repository: str, pr_number: int, head_sha: str
    ) -> dict[str, int]:
        """Retire stale bot comments and blocking native reviews for one PR.

        Comment history remains visible: recognized stale verdicts are patched
        in place with a banner and superseded marker. Human-authored marker
        lookalikes are never touched. Native stale CHANGES_REQUESTED reviews are
        dismissed and read back; APPROVED and already-DISMISSED reviews remain.
        """
        head = _normalise_full_sha(head_sha)
        counts = {"comments": 0, "reviews": 0, "failures": 0}
        if not head:
            return counts
        if not await self._require_github_write_credential(
            repository, "stale verdict supersession", detail=f"{repository}#{pr_number}"
        ):
            return counts
        headers = self._github_headers(repository)
        failure_marker = self._SUPERSEDE_FAILURE_MARKER.format(sha=head)
        repeated_failure = False
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                comments = await self._all_issue_comments(repository, pr_number, client)
                repeated_failure = any(
                    failure_marker in (comment.get("body") or "")
                    for comment in comments
                )
                for comment in comments:
                    body = comment.get("body") or ""
                    author = (comment.get("user") or {}).get("login", "")
                    kind, commit = _recognized_review_marker(body)
                    if not kind or not _is_bot_author(author):
                        continue
                    if parse_aggregation_marker(body)["superseded_by"] or lens_authors.has_retired_verdict_marker(body):
                        continue
                    if commit == head:
                        continue
                    new_body = compose_superseded_verdict(body, head)
                    try:
                        resp = await self._github_write(
                            client,
                            "patch",
                            f"https://api.github.com/repos/{repository}/issues/"
                            f"comments/{comment.get('id')}",
                            repository,
                            json={"body": new_body},
                        )
                        headers = self._github_headers(repository)  # may be refreshed
                        if resp.status_code >= 400:
                            raise RuntimeError(
                                f"HTTP {resp.status_code}: {(resp.text or '')[:240]}"
                            )
                        readback = await client.get(
                            f"https://api.github.com/repos/{repository}/issues/"
                            f"comments/{comment.get('id')}", headers=headers
                        )
                        readback.raise_for_status()
                        if (readback.json() or {}).get("body") != new_body:
                            raise RuntimeError("comment supersession read-back mismatch")
                        counts["comments"] += 1
                    except Exception as exc:
                        counts["failures"] += 1
                        log.warning(
                            f"[{DAEMON_NAME}] stale comment {comment.get('id')} "
                            f"supersession failed on {repository}#{pr_number}: "
                            f"{str(exc)[:240]}"
                        )

                reviews = await self._all_pr_reviews(repository, pr_number, client)
                for review in reviews:
                    state = str(review.get("state") or "").upper()
                    author = (review.get("user") or {}).get("login", "")
                    commit = _normalise_full_sha(review.get("commit_id") or "")
                    if (
                        not _is_bot_author(author)
                        or state in {"APPROVED", "DISMISSED"}
                        or state != "CHANGES_REQUESTED"
                        or commit == head
                    ):
                        continue
                    review_id = review.get("id")
                    try:
                        resp = await self._github_write(
                            client,
                            "put",
                            f"https://api.github.com/repos/{repository}/pulls/"
                            f"{pr_number}/reviews/{review_id}/dismissals",
                            repository,
                            json={
                                "message": (
                                    f"Superseded by {head[:7]}: this review was "
                                    "made against an earlier head and no longer "
                                    "applies. A fresh panel review is required "
                                    "against the current head; see the PR comment "
                                    "thread for details."
                                )
                            },
                        )
                        headers = self._github_headers(repository)  # may be refreshed
                        if resp.status_code >= 400:
                            raise RuntimeError(
                                f"HTTP {resp.status_code}: {(resp.text or '')[:240]}"
                            )
                        check = await client.get(
                            f"https://api.github.com/repos/{repository}/pulls/"
                            f"{pr_number}/reviews/{review_id}", headers=headers
                        )
                        check.raise_for_status()
                        if str((check.json() or {}).get("state") or "").upper() != "DISMISSED":
                            raise RuntimeError("dismissal read-back did not report DISMISSED")
                        counts["reviews"] += 1
                    except Exception as exc:
                        counts["failures"] += 1
                        log.warning(
                            f"[{DAEMON_NAME}] stale review {review_id} dismissal "
                            f"failed on {repository}#{pr_number}: {str(exc)[:240]}"
                        )

                if counts["failures"] and not repeated_failure:
                    try:
                        marker_body = (
                            f"{failure_marker}\n"
                            f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
                            "Stale review supersession did not fully apply. The "
                            "periodic review sweep will retry."
                        )
                        marker = await client.post(
                            f"https://api.github.com/repos/{repository}/issues/"
                            f"{pr_number}/comments",
                            json={"body": marker_body},
                            headers=headers,
                        )
                        marker.raise_for_status()
                        marker_id = (marker.json() or {}).get("id")
                        if marker_id:
                            check = await client.get(
                                f"https://api.github.com/repos/{repository}/issues/"
                                f"comments/{marker_id}", headers=headers
                            )
                            check.raise_for_status()
                            if failure_marker not in ((check.json() or {}).get("body") or ""):
                                raise RuntimeError("failure marker read-back mismatch")
                    except Exception as exc:
                        log.warning(
                            f"[{DAEMON_NAME}] could not persist supersession "
                            f"failure marker: {str(exc)[:240]}"
                        )
        except Exception as exc:
            counts["failures"] += 1
            log.warning(
                f"[{DAEMON_NAME}] verdict supersession scan failed for "
                f"{repository}#{pr_number}: {str(exc)[:240]}"
            )

        if counts["failures"] and repeated_failure:
            trigger = SwarmTrigger(
                kind="pr_synchronize", repository=repository, number=pr_number,
                title="", body="", author="", html_url=(
                    f"https://github.com/{repository}/pull/{pr_number}"
                ), delivery_id="supersede-sweep", action="synchronize", head_sha=head,
            )
            if await self._claim_escalation(trigger, "supersede-failed"):
                self.notifier.send(
                    f"PR {repository}#{pr_number}: stale review supersession "
                    "failed on consecutive sweeps. The current review can run, "
                    "but an old bot verdict may still appear standing.",
                    priority=Priority.BLOCKER,
                    handler=DAEMON_NAME,
                )
        return counts

    async def supersede_stale_review_verdicts(
        self, repositories: list[str]
    ) -> dict[str, int]:
        """Periodic backup for synchronize/reopen supersession (lag <= sweep).

        Pages the full open-PR set. A single ``per_page=100`` request would leave
        later-page PRs outside bounded-lag recovery after a missed webhook.
        Each page is superseded as it arrives so a later-page list failure cannot
        discard already-fetched earlier pages.
        """
        await self._await_github_app_ready(repositories)
        totals = {"prs": 0, "comments": 0, "reviews": 0, "failures": 0}
        for repository in repositories:
            try:
                async with httpx.AsyncClient(timeout=30) as client:
                    for page in range(1, _MAX_COMMENT_PAGES + 1):
                        if self.sweep_quota_low():
                            break
                        try:
                            resp = await client.get(
                                f"https://api.github.com/repos/{repository}/pulls",
                                params={
                                    "state": "open",
                                    "per_page": 100,
                                    "page": page,
                                },
                                headers=self._github_headers(repository),
                            )
                            self._note_rate_limit(resp)
                            resp.raise_for_status()
                            batch = resp.json()
                            if self.sweep_quota_low():
                                break
                        except Exception as exc:
                            totals["failures"] += 1
                            log.warning(
                                f"[{DAEMON_NAME}] supersession sweep could not "
                                f"list {repository} page {page}: "
                                f"{str(exc)[:240]}"
                            )
                            break
                        if not batch:
                            break
                        full_batch = len(batch)
                        batch = await self._lane_filter(
                            repository,
                            [p for p in batch if isinstance(p, dict)],
                            "supersede_stale_review_verdicts",
                        )
                        for pr in batch:
                            head = ((pr.get("head") or {}).get("sha") or "")
                            if not _normalise_full_sha(head):
                                continue
                            result = await self._supersede_stale_verdicts(
                                repository, int(pr.get("number") or 0), head
                            )
                            totals["prs"] += 1
                            for key in ("comments", "reviews", "failures"):
                                totals[key] += result[key]
                        if full_batch < 100:
                            break
            except Exception as exc:
                totals["failures"] += 1
                log.warning(
                    f"[{DAEMON_NAME}] supersession sweep failed for "
                    f"{repository}: {str(exc)[:240]}"
                )
                continue
        return totals

    async def _issue_comments_scan(
        self, repository: str, number: int, client: httpx.AsyncClient
    ) -> tuple[list[dict], bool]:
        """Scan comments and report whether the last page was reached.

        ateles#430. Paging is not optional here: the newest aggregation is what
        both callers need, and on a PR with >100 comments it sits on a later
        page. Selecting the max over a truncated first page cannot find a
        comment that was never returned — which is exactly the >100-comment case
        ``_pr_review_is_clear``'s old docstring claimed ``direction=desc``
        protected it from, using a parameter GitHub ignores.

        Raises on HTTP error so each caller keeps its own established failure
        posture (the fallback path degrades to "no verdict"; the merge gate
        fails closed).
        """
        url = (
            f"https://api.github.com/repos/{repository}/issues/{number}/comments"
        )
        out: list[dict] = []
        complete = True
        page = 1
        while page <= _MAX_COMMENT_PAGES:
            resp = await client.get(
                url,
                params={"per_page": 100, "page": page},
                headers=self._github_headers(repository),
            )
            resp.raise_for_status()
            batch = resp.json()
            if not batch:
                break
            out.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        else:
            complete = False
            # Ran the page cap without a short page. Log rather than silently
            # truncating: a bounded scan that hides its own bound is how the
            # >100-comment gap stayed invisible in the first place.
            log.warning(
                f"[{DAEMON_NAME}] {repository}#{number}: comment scan hit the "
                f"{_MAX_COMMENT_PAGES}-page cap ({len(out)} comments) — the "
                "newest aggregation may lie beyond it"
            )
        return out, complete

    async def _all_issue_comments(
        self, repository: str, number: int, client: httpx.AsyncClient
    ) -> list[dict]:
        """Return the comments found by the bounded issue comment scan."""
        return (await self._issue_comments_scan(repository, number, client))[0]

    async def _lens_verdict_state(
        self, repository: str, number: int, lens: str, head: str
    ) -> str:
        """Confirm a current-head lens marker from an admitted author."""
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                comments, complete = await self._issue_comments_scan(
                    repository, number, client
                )
            comments = lens_authors.scope_lens_comments(
                comments, await asyncio.to_thread(lens_comment_authors)
            )
            bodies = [comment.get("body", "") for comment in comments]
            if lens not in lenses_missing_comments(bodies, [lens], head_sha=head):
                return "confirmed"
            return "absent" if complete else "unknown"
        except Exception:
            return "unknown"

    async def _notify_lens_receipt(self, key: str) -> bool:
        """Claim the durable notice before sending it, including across restarts."""
        entry = await asyncio.to_thread(lens_receipts.claim_notification, key)
        if entry is None:
            return False
        command = f"{build_delivery.FLY_RECEIPT_COMMAND} clear {key}"
        delivered = self.notifier.send(
            f"Lens receipt {key} is held (status: {entry.get('status', 'unknown')}; "
            f"run id: {entry.get('run_id') or 'not reported'}). The lens will not "
            "be re-dispatched at this head until the receipt is cleared, and "
            "merge is held on it. Run a dry run first, then clear with "
            f"`{command}`.",
            priority=Priority.BLOCKER,
            handler=DAEMON_NAME,
        )
        if not delivered:
            log.error(f"[{DAEMON_NAME}] lens receipt {key}: BLOCKER notice was not delivered")
        return True

    async def _settle_lens_receipts(
        self,
        repository: str,
        number: int,
        head: str,
        pending: list[tuple[str, lens_receipts.Reservation]],
        *,
        persisted: bool,
    ) -> set[str]:
        """Release only receipts with a persisted, read-back verdict."""
        held: set[str] = set()
        for lens, reservation in pending:
            if (
                persisted
                and await self._lens_verdict_state(repository, number, lens, head)
                == "confirmed"
                and await asyncio.to_thread(
                    lens_receipts.release,
                    reservation,
                    statuses=(lens_receipts.AWAITING,),
                )
            ):
                continue
            held.add(lens)
            await self._notify_lens_receipt(reservation.key)
        return held

    async def _swarm_comment_authors(self, repository: str, number: int) -> frozenset[str]:
        """The admitted swarm identities; empty (fail closed, logged) when
        they cannot be established."""
        try:
            authors = await asyncio.to_thread(lens_comment_authors)
        except Exception as exc:  # noqa: BLE001 — unreadable identities admit nobody
            log.error(
                f"[{DAEMON_NAME}] {repository}#{number}: lens comment identities "
                f"unreadable ({exc.__class__.__name__}) — no lens comment is read"
            )
            return frozenset()
        if not authors:
            log.error(
                f"[{DAEMON_NAME}] {repository}#{number}: no swarm lens-comment "
                f"identity is configured (set {lens_authors.ENV_AUTHORS}) — no "
                "lens comment is read as a verdict"
            )
        return authors

    async def _swarm_authored(
        self, repository: str, number: int, comments: list[dict]
    ) -> list[dict]:
        """`comments` minus swarm-state-shaped comments no swarm identity wrote.

        Applies to lens verdicts, the Vanellus aggregation, review deferrals and
        the notice markers the dispatcher uses to avoid posting twice
        (`lens_authors._VERDICT_SHAPED_RE`). Fails CLOSED: with no identities
        every such comment is dropped, so a verdict reads as absent and a notice
        reads as not yet posted.
        """
        authors = await self._swarm_comment_authors(repository, number)
        ignored = lens_authors.ignored_lens_comments(comments, authors)
        if ignored:
            log.warning(
                f"[{DAEMON_NAME}] {repository}#{number}: ignored {len(ignored)} "
                "swarm-marker comment(s) not written by a swarm identity: "
                + ", ".join(str(c.get("html_url") or c.get("id")) for c in ignored[:5])
                + (f" (+{len(ignored) - 5} more)" if len(ignored) > 5 else "")
            )
        return lens_authors.scope_lens_comments(comments, authors)

    async def _lens_scoped_comments(
        self, repository: str, number: int, client: httpx.AsyncClient
    ) -> list[dict]:
        """`_all_issue_comments`, minus swarm-marker comments no swarm identity wrote.

        THE read for anything that treats a comment as a lens's verdict or as
        the aggregation (`lens_records`, `last_reviewed_head`,
        `has_new_blocking_finding`, `lens_comment_satisfies_presence`,
        `latest_aggregation_comment`, a blocking-verdict check): a marker alone
        does not say who wrote a comment, and any account can post one on a
        public repository. Raises on HTTP error exactly as `_all_issue_comments`
        does, so each caller keeps its own failure posture.
        """
        comments = await self._all_issue_comments(repository, number, client)
        return await self._swarm_authored(repository, number, comments)

    async def check_lens_comment_identities(self) -> lens_authors.Resolution:
        """Say loudly at boot when the swarm's own lens comments cannot be read.

        With no resolvable identity every lens verdict, aggregation and notice
        marker reads as absent, so reviews never clear and auto-merge holds: a
        deployment that has not set `ATELES_LENS_COMMENT_AUTHORS` (and has no
        App or token to derive one from) is broken, and silence would read as
        a swarm that is merely idle. Fail-open: a lookup error is logged and
        never stops the daemon booting.
        """
        try:
            resolution = await asyncio.to_thread(lens_comment_authors_resolution)
        except Exception as exc:  # noqa: BLE001
            log.error(
                f"[{DAEMON_NAME}] lens comment identity check failed "
                f"({exc.__class__.__name__}) — treating as unresolved"
            )
            return lens_authors.Resolution(frozenset(), ("the identity lookup",))
        if not resolution.authors:
            log.error(
                f"[{DAEMON_NAME}] no swarm lens-comment identity is configured or "
                f"readable — NO lens verdict, aggregation or notice marker will be "
                f"read, reviews will not clear and auto-merge will hold. Set "
                f"{lens_authors.ENV_AUTHORS} to the GitHub login(s) the swarm "
                "posts as (comma-separated), or configure the swarm App / agent "
                "tokens so they resolve."
            )
        elif resolution.failed:
            log.error(
                f"[{DAEMON_NAME}] swarm lens-comment identity sources could not be "
                f"resolved: {', '.join(resolution.failed)} — auto-merge holds "
                f"until they resolve; admitted so far: {len(resolution.authors)}"
            )
        else:
            log.info(
                f"[{DAEMON_NAME}] lens-comment identities resolved "
                f"({len(resolution.authors)} admitted)"
            )
        return resolution

    async def _fetch_pr(self, repository: str, pr_number: int) -> dict | None:
        """Fetch a PR object from the GitHub API; None on error (fail-open)."""
        url = f"https://api.github.com/repos/{repository}/pulls/{pr_number}"
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await self._github_pr_get(client, url, repository, pr_number)
                resp.raise_for_status()
                return resp.json()
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] could not fetch PR {repository}#{pr_number}: "
                f"{exc}"
            )
            return None

    @staticmethod
    def _pr_trigger_from_api(repository: str, pr: dict) -> SwarmTrigger:
        """Build a pr-shaped SwarmTrigger from a GitHub PR API object.

        Used by the CI-status path so it can reuse the readiness/route helpers,
        which expect a trigger carrying number/title/body/html_url/head_ref.
        """
        return SwarmTrigger(
            kind="pr_synchronize",
            repository=repository,
            number=pr.get("number", 0),
            title=pr.get("title", ""),
            body=pr.get("body") or "",
            author=(pr.get("user") or {}).get("login", ""),
            html_url=pr.get("html_url", ""),
            delivery_id="",
            action="synchronize",
            head_ref=(pr.get("head") or {}).get("ref", ""),
            base_ref=(pr.get("base") or {}).get("ref", ""),
            head_sha=(pr.get("head") or {}).get("sha", ""),
            labels=_label_names(pr),
        )

    async def _handle_push_main(self, trigger: SwarmTrigger) -> None:
        """React to a merge landing on main by asking the release daemon to prepare.

        This is the auto-release trigger: instead of waiting for the Mon-Thu
        07:00 scheduled sweep, every merge to main immediately offers Phoenicurus
        a chance to cut a release candidate. The approval gate is UNCHANGED - this
        only removes the schedule lag before the operator is asked.

        We deliberately do NOT re-implement any release policy here. ``prepare.py
        --on-merge`` re-applies every gate it already owns (unreleased-commit
        count vs PHOENICURUS_MIN_COMMITS, main CI green, no release already in
        flight) and rate-limits per main commit, so a burst of merges cannot
        stack up release candidates. This handler's only job is to invoke it and
        stay quiet when there is nothing to do.

        Only the Neotoma repo has a publishable release pipeline; a push to any
        other repo is ignored. Fully best-effort; never raises.
        """
        if trigger.repository != PHOENICURUS_RELEASE_REPO:
            log.debug(
                f"[{DAEMON_NAME}] push to {trigger.repository} is not the release "
                "repo - ignoring"
            )
            return

        script = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "phoenicurus-release",
            "prepare.py",
        )
        if not os.path.exists(script):
            log.warning(f"[{DAEMON_NAME}] release prepare script missing: {script}")
            return

        sha = (trigger.push_after or "")[:9]
        if cloud_only.enabled():
            log.warning(
                f"[{DAEMON_NAME}] release preparation refused in cloud-only mode "
                f"for {trigger.repository} at {sha}; use the manual cloud route "
                "(neotoma /release skill)"
            )
            return
        log.info(
            f"[{DAEMON_NAME}] main advanced to {sha} on {trigger.repository} - "
            "invoking release prepare (--on-merge)"
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                script,
                "--on-merge",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            # prepare.py's phase 1 is a fast preflight; phase 2 spawns a detached
            # headless agent and returns. A generous cap keeps a wedged git/gh
            # call from pinning the dispatcher forever.
            out, _ = await asyncio.wait_for(
                proc.communicate(), timeout=PHOENICURUS_PREPARE_TIMEOUT_S
            )
            tail = (out or b"").decode(errors="replace").strip().splitlines()
            log.info(
                f"[{DAEMON_NAME}] release prepare exited rc={proc.returncode}"
                + (f": {tail[-1]}" if tail else "")
            )
        except asyncio.TimeoutError:
            log.error(
                f"[{DAEMON_NAME}] release prepare timed out after "
                f"{PHOENICURUS_PREPARE_TIMEOUT_S}s for {sha}"
            )
        except Exception as exc:  # noqa: BLE001 - best-effort
            log.error(f"[{DAEMON_NAME}] release prepare failed for {sha}: {exc}")

    async def _handle_release_approve(self, trigger: SwarmTrigger) -> None:
        """Publish a release the operator approved by email reply.

        Turdus verified the reply came from the operator's address and carried
        `approve <exact version>` + the release-approve token, then POSTed to the
        Apis /approve-release route (shared-secret gated). This runs the SAME
        irreversible publish path as a Telegram approve: `publish.py --version
        <v> --from-email-approval`, which itself flips the release_result
        pending_approval -> approved (refusing any other starting state, so a
        duplicate/stale reply can't re-publish) and then ships it.

        This is the ONE handler that drives an irreversible publish, so it is
        deliberately strict and loud: it never runs publish for a malformed
        version, it bounds the subprocess, and it Telegrams the outcome (success
        or failure) so the operator always learns what their reply did.
        """
        version = (trigger.release_version or "").strip()
        if release_review_approval.enabled():
            # With ATELES_PUBLISH_ON_OPERATOR_REVIEW on, this route starts
            # nothing and sends the release gate's one refusal notice.
            log.warning(
                f"[{DAEMON_NAME}] release_approve for {version!r} not acted on: "
                f"{release_review_approval.FLAG_ENV} is on"
            )
            self._release_red_alert(
                version or "(no version)",
                release_review_approval.refusal_notice(
                    "the email release approval was not acted on: this route "
                    f"does not handle releases while {release_review_approval.FLAG_ENV} is on"
                ),
            )
            return
        if not re.match(r"^v[0-9][0-9A-Za-z.\-+]*$", version):
            log.error(
                f"[{DAEMON_NAME}] release_approve with invalid version "
                f"{version!r} — refusing to publish"
            )
            return

        script = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "phoenicurus-release",
            "publish.py",
        )
        if not os.path.exists(script):
            log.error(f"[{DAEMON_NAME}] publish script missing: {script}")
            self.notifier.send(
                f"🔴 Release {version} email-approved but publish.py is missing "
                f"at {script} — publish did NOT run.",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
            return

        if cloud_only.enabled():
            reason = cloud_only.refusal_reason("The release publish")
            log.warning(f"[{DAEMON_NAME}] release_approve for {version}: {reason}")
            self._release_red_alert(
                version, release_review_approval.refusal_notice(reason))
            return
        log.info(
            f"[{DAEMON_NAME}] operator email-approved release {version} — "
            "invoking publish.py --from-email-approval"
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                script,
                "--version",
                version,
                "--from-email-approval",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                # Its own session: restarting Apis (launchctl kickstart -k)
                # signals Apis's process group and must not stop a publish
                # mid-step.
                start_new_session=True,
            )
            out, _ = await asyncio.wait_for(
                proc.communicate(), timeout=PHOENICURUS_PUBLISH_TIMEOUT_S
            )
            tail = (out or b"").decode(errors="replace").strip().splitlines()
            last = tail[-1] if tail else ""
            if proc.returncode == 0:
                log.info(f"[{DAEMON_NAME}] publish {version} succeeded: {last}")
                # publish.py sends its own rich success Telegram; keep this short.
            else:
                log.error(
                    f"[{DAEMON_NAME}] publish {version} FAILED rc="
                    f"{proc.returncode}: {last}"
                )
                self.notifier.send(
                    f"🔴 Release {version} email-approved but publish FAILED "
                    f"(rc={proc.returncode}): {last[:300]}. See "
                    "phoenicurus-release.log.",
                    priority=Priority.BLOCKER,
                    handler=DAEMON_NAME,
                )
        except asyncio.TimeoutError:
            log.error(
                f"[{DAEMON_NAME}] publish {version} timed out after "
                f"{PHOENICURUS_PUBLISH_TIMEOUT_S}s"
            )
            self.notifier.send(
                f"🔴 Release {version} publish TIMED OUT after "
                f"{PHOENICURUS_PUBLISH_TIMEOUT_S}s — it may be partially done; "
                "check phoenicurus-release.log and the registry before retrying.",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
        except Exception as exc:  # noqa: BLE001
            log.error(f"[{DAEMON_NAME}] publish {version} error: {exc}")
            self.notifier.send(
                f"🔴 Release {version} email-approved but publish errored: "
                f"{exc}. Publish may not have run.",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )

    async def _handle_approve(self, trigger: SwarmTrigger) -> None:
        """Execute the /approve operator command (Phase H1 HITL checkpoint).

        Thin entry point: the /approve issue-comment command shares one approval
        path with the GitHub PR-review "approved" event and the email-reply
        APPROVE path. All three converge on ``_approve_and_maybe_merge`` so the
        checkpoint resolution, confirmation, reviewer cleanup, and (optional)
        merge stay identical regardless of HOW the operator approved.
        """
        log.info(
            f"[{DAEMON_NAME}] operator {_APPROVE_CMD} received on "
            f"{trigger.repository}#{trigger.number} (comment #{trigger.comment_id})"
        )
        # NB: the source label is echoed into the GitHub confirmation comment, so
        # it must NOT contain a command token (e.g. "/approve") — a comment body
        # carrying the token would re-trigger this handler (neotoma#1686).
        if await self._release_entrance_closed(trigger, "approve comment"):
            return
        await self._approve_and_maybe_merge(trigger, source="approve comment")

    async def _approve_and_maybe_merge(
        self, trigger: SwarmTrigger, source: str
    ) -> None:
        """Shared operator-approval handler for all three approval entry points.

        Always (regardless of the merge flag):
          1. Resolves the checkpoint_brief as approved (additive Neotoma trail).
          2. Posts a GitHub confirmation comment (no command tokens → no
             self-retrigger, neotoma#1686).
          3. Removes the operator's review request (un-assign on resolve).

        Then the merge boundary:
          - APIS_APPROVAL_TRIGGERS_MERGE=1 → perform the actual merge via
            ``_merge_pr`` and report the REAL outcome honestly (merged with SHA,
            or not-merged with the GitHub reason — never a merge claimed that did
            not happen).
          - flag OFF (default) → conservative Phase-H1 behaviour: PR is left
            ready for the operator to merge on GitHub. Vanellus retains
            stewardship.

        ``source`` is a short human string ("/approve comment", "GitHub review",
        "email reply") threaded into the notification + comment so the audit
        trail records which channel the approval arrived on.
        """
        ref = f"{trigger.repository}#{trigger.number}"

        # 1. Resolve the checkpoint_brief (approved).
        await self._store_checkpoint_resolution(trigger, verdict="approved", reason="")

        merge_line = (
            "The PR is ready to merge — proceed on GitHub or instruct Vanellus. "
            "Vanellus retains PR stewardship."
        )
        merged_ok = False
        merge_detail = ""

        # 2b. Optional merge (flag-gated). Resolve the PR number first; if none
        #     can be identified we cannot merge and say so plainly.
        if self.config.approval_triggers_merge:
            pr_number = await self._resolve_pr_number(trigger)
            if pr_number is None:
                merge_line = (
                    "APIS_APPROVAL_TRIGGERS_MERGE is ON, but no open PR could be "
                    "resolved from this approval — nothing merged. Merge manually."
                )
            else:
                merged_ok, merge_detail = await self._merge_pr(
                    trigger.repository,
                    pr_number,
                    self.config.approval_merge_method,
                )
                if merged_ok:
                    sha = (merge_detail or "")[:12]
                    merge_line = (
                        f"Merge approved via {source} — PR #{pr_number} MERGED "
                        f"({self.config.approval_merge_method}"
                        + (f", {sha}" if sha else "")
                        + ")."
                    )
                else:
                    merge_line = (
                        f"Merge approved via {source}, but the merge did NOT "
                        f"complete: {merge_detail}. The PR was left open — "
                        "resolve the blocker and merge manually."
                    )

        # 2. Post the GitHub confirmation comment (no command tokens in body).
        await self._post_checkpoint_verdict_comment(
            trigger,
            body=(
                f"<!-- h1-checkpoint-approve -->\n"
                f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
                f"Operator **approved** the pre-merge checkpoint on {ref} "
                f"(via {source}). Checkpoint resolved. {merge_line}"
            ),
        )

        # 3. Remove operator from reviewer list (best-effort, non-fatal).
        await self._remove_operator_reviewer(trigger)

        # 4. Notify.
        self.notifier.send(
            f"Operator approved merge checkpoint on {ref} (via {source}) — "
            f"checkpoint resolved, operator reviewer removed. {merge_line}",
            priority=Priority.OPERATOR_DECISION,
            handler=DAEMON_NAME,
        )

    async def _handle_reject(self, trigger: SwarmTrigger) -> None:
        """Execute the /reject <reason> operator command (Phase H1 HITL checkpoint).

        Rejects the pending pre-merge checkpoint.  Records the reason (everything
        after "/reject " in the comment), resolves the checkpoint_brief as rejected,
        removes the operator from the PR reviewer list, and notifies.

        Does NOT proceed with the merge or any other held action.

        The rejection reason is a training signal for review_learning.  Full
        wiring of that signal is a future TODO (review_learning.propose_skill_updates
        currently takes a list of (lens, text) tuples from panel reviews; rejection
        reasons need a separate entry point).  For now the reason is stored in the
        checkpoint_brief resolution entity so it is available for offline analysis.
        """
        ref = f"{trigger.repository}#{trigger.number}"
        comment_body = (trigger.comment_body or "").strip()

        # Extract the reason: everything after "/reject " (case-sensitive token).
        reason = ""
        reject_match = re.search(r"(?:^|\s)/reject\s+(.*?)(?:\s*$)", comment_body, re.DOTALL)
        if reject_match:
            reason = reject_match.group(1).strip()

        log.info(
            f"[{DAEMON_NAME}] operator {_REJECT_CMD} received on {ref} "
            f"(comment #{trigger.comment_id}): reason={reason!r}"
        )

        # 1. Resolve the checkpoint_brief as rejected.
        await self._store_checkpoint_resolution(trigger, verdict="rejected", reason=reason)

        # 2. Post a GitHub confirmation comment (no command tokens in body).
        reason_line = f"\n\nRejection reason: {reason}" if reason else ""
        await self._post_checkpoint_verdict_comment(
            trigger,
            body=(
                f"<!-- h1-checkpoint-reject -->\n"
                f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
                f"Operator **rejected** the pre-merge checkpoint on {ref}. "
                "The PR will NOT be merged. Checkpoint resolved as rejected."
                f"{reason_line}\n\n"
                "The rejection reason has been stored for review-learning. "
                "Route back to the implementer if changes are needed."
            ),
        )

        # 3. Remove operator from reviewer list (best-effort, non-fatal).
        await self._remove_operator_reviewer(trigger)

        # 4. Notify.
        self.notifier.send(
            f"Operator rejected merge checkpoint on {ref}"
            + (f": {reason}" if reason else "")
            + " — PR NOT merged; operator reviewer removed.",
            priority=Priority.OPERATOR_DECISION,
            handler=DAEMON_NAME,
        )

    async def _handle_hold(self, trigger: SwarmTrigger) -> None:
        """Execute the /hold operator command (Phase H1 HITL checkpoint).

        Parks the checkpoint: acknowledges the command, leaves the checkpoint
        blocking, and leaves the operator still requested as PR reviewer.
        No state change to the checkpoint_brief — it remains open.
        """
        ref = f"{trigger.repository}#{trigger.number}"
        log.info(
            f"[{DAEMON_NAME}] operator {_HOLD_CMD} received on {ref} "
            f"(comment #{trigger.comment_id}) — checkpoint parked"
        )

        # Post a GitHub ack comment (no command tokens in body).
        await self._post_checkpoint_verdict_comment(
            trigger,
            body=(
                f"<!-- h1-checkpoint-hold -->\n"
                f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
                f"Checkpoint on {ref} **parked** by operator. "
                "No action taken — the merge checkpoint remains blocking and "
                "your review request is still open. "
                "Use the approve or reject commands when ready."
            ),
        )

        self.notifier.send(
            f"Operator parked merge checkpoint on {ref} — checkpoint still blocking.",
            priority=Priority.INFO,
            handler=DAEMON_NAME,
        )

    # ── Phase H1 helpers ─────────────────────────────────────────────────────

    async def _store_checkpoint_resolution(
        self, trigger: SwarmTrigger, verdict: str, reason: str
    ) -> None:
        """Store a checkpoint_brief resolution entity for the given PR/issue.

        Files a new checkpoint_brief entity with status=<verdict> so the Neotoma
        trail records the resolution.  Best-effort: logs on failure, never raises.
        """
        ref = f"{trigger.repository}#{trigger.number}"
        entities = [
            {
                "entity_type": "checkpoint_brief",
                "title": f"Merge checkpoint resolved ({verdict}): {ref}",
                "checkpoint_kind": "pr_merge",
                "blocking": False,
                "subject_ref": ref,
                "body": (
                    f"Operator {verdict} the pre-merge checkpoint on {ref} "
                    f"via {_APPROVE_CMD if verdict == 'approved' else _REJECT_CMD} "
                    f"(comment #{trigger.comment_id})."
                    + (f"  Rejection reason: {reason}" if reason else "")
                ),
                "status": verdict,
            }
        ]
        ts = datetime.now(timezone.utc).isoformat()
        await self._store_entities(
            entities,
            idempotency_key=(
                f"merge-checkpoint-{verdict}-{trigger.repository}-"
                f"{trigger.number}-{trigger.comment_id}-{ts[:16]}"
            ),
        )

    async def _post_checkpoint_verdict_comment(
        self, trigger: SwarmTrigger, body: str
    ) -> None:
        """Post a verdict comment on the PR/issue.  Best-effort, never raises."""
        if not await self._require_github_write_credential(
            trigger.repository, "post checkpoint verdict comment", detail=f"{trigger.repository}#{trigger.number}"
        ):
            return
        url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}/comments"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(
                    url, json={"body": body},
                    headers=self._github_headers(trigger.repository)
                )
                resp.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] posted checkpoint verdict comment on "
                    f"{trigger.repository}#{trigger.number}"
                )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] failed to post verdict comment on "
                f"{trigger.repository}#{trigger.number}: {exc}"
            )

    async def _request_operator_reviewer(self, trigger: SwarmTrigger) -> None:
        """Request the operator as a PR reviewer (best-effort, non-fatal).

        Called when the merge checkpoint blocks so the pending merge shows up
        in the operator's "Review requested" GitHub queue.  Assignment is
        SURFACING; the checkpoint_brief + block is ENFORCEMENT.

        If the request fails (permissions, not-a-collaborator, already-requested),
        the checkpoint still blocks and still notifies — this is best-effort.
        """
        if not await self._require_github_write_credential(
            trigger.repository, "request operator reviewer", detail=f"{trigger.repository}#{trigger.number}"
        ):
            return
        url = (
            f"https://api.github.com/repos/{trigger.repository}/pulls/"
            f"{trigger.number}/requested_reviewers"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(
                    url,
                    json={"reviewers": [_OPERATOR_LOGIN]},
                    headers=self._github_headers(trigger.repository),
                )
                # 422 means the reviewer is already requested or is not a
                # collaborator — not an error for our purposes.
                if resp.status_code not in (200, 201, 422):
                    resp.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] requested {_OPERATOR_LOGIN!r} as PR reviewer "
                    f"on {trigger.repository}#{trigger.number} "
                    f"(status={resp.status_code})"
                )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] failed to request operator as PR reviewer on "
                f"{trigger.repository}#{trigger.number}: {exc} — "
                "checkpoint still blocking (reviewer request is surfacing only)"
            )

    async def _remove_operator_reviewer(self, trigger: SwarmTrigger) -> None:
        """Remove the operator from the PR reviewer list (best-effort, non-fatal).

        Called on /approve and /reject so the operator's "Review requested" queue
        only shows live checkpoints.  /hold leaves the reviewer in place.

        Uses the DELETE /repos/{owner}/{repo}/pulls/{pull_number}/requested_reviewers
        endpoint.  Non-fatal: if it fails (already removed, permissions), the
        checkpoint resolution still stands.
        """
        if not await self._require_github_write_credential(
            trigger.repository, "remove operator reviewer", detail=f"{trigger.repository}#{trigger.number}"
        ):
            return
        url = (
            f"https://api.github.com/repos/{trigger.repository}/pulls/"
            f"{trigger.number}/requested_reviewers"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.request(
                    "DELETE",
                    url,
                    json={"reviewers": [_OPERATOR_LOGIN]},
                    headers=self._github_headers(trigger.repository),
                )
                # 200 = removed; 422 = was not requested — both are fine.
                if resp.status_code not in (200, 422):
                    resp.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] removed {_OPERATOR_LOGIN!r} from PR reviewer "
                    f"list on {trigger.repository}#{trigger.number} "
                    f"(status={resp.status_code})"
                )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] failed to remove operator reviewer on "
                f"{trigger.repository}#{trigger.number}: {exc} — "
                "checkpoint resolution still stands"
            )

    async def _post_swarm_run_comment(self, trigger: SwarmTrigger) -> None:
        """Post (or edit) a confirming comment for the operator swarm-run command.

        Fix 1 — no command token in the body: the confirmation text deliberately
        does NOT contain the literal "/swarm-run" or "/confirm-gates-clear"
        strings.  This removes the self-trigger loop at the source: a comment
        that does not contain a command token cannot match the command detector
        in _handle_issue_comment, even if the webhook fires for the bot's own
        comment (neotoma#1686).

        Fix 3 — edit-not-duplicate (SWARM_GITHUB_CONTRACT): before posting a new
        comment, scan the issue's existing comments for one that contains the
        stable HTML marker ``<!-- swarm-run-confirmation -->``.  If found, PATCH
        it in place instead of creating a second confirmation.  This prevents
        stacked duplicates when the operator issues the command more than once in
        rapid succession.

        Uses the shared GitHub token for the repo.  Best-effort: caller catches
        exceptions and logs a warning rather than propagating.
        """
        # Stable marker that identifies THIS dispatcher's confirmation comment.
        # Must NOT contain a command token (that would re-trigger the handler).
        _CONFIRMATION_MARKER = "<!-- swarm-run-confirmation -->"

        if not await self._require_github_write_credential(
            trigger.repository, "post swarm run comment", detail=f"{trigger.repository}#{trigger.number}"
        ):
            return

        # Fix 1: body text uses "swarm-run" without the leading slash so it
        # does NOT match the _SWARM_RUN_CMD ("/swarm-run") token detector.
        body = (
            f"{_CONFIRMATION_MARKER}\n"
            f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
            "\U0001f501 Operator **swarm-run** command received — re-running "
            "the issue pipeline (Lanius triage + review expectations + Pavo "
            "scoping). This is idempotent: Lanius will edit-not-duplicate its "
            "triage comment and Pavo will update-not-recreate the gate status."
        )

        list_url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}/comments"
        )
        headers = self._github_headers(trigger.repository)

        async with httpx.AsyncClient(timeout=30) as client:
            # Fix 3: look for an existing confirmation comment to edit.
            existing_id: int | None = None
            try:
                resp = await client.get(
                    list_url, params={"per_page": 100}, headers=headers
                )
                resp.raise_for_status()
                for comment in await self._swarm_authored(
                    trigger.repository, trigger.number, resp.json()
                ):
                    if _CONFIRMATION_MARKER in comment.get("body", ""):
                        existing_id = comment["id"]
                        break
            except Exception as exc:
                log.warning(
                    f"[{DAEMON_NAME}] could not list comments for dedup check "
                    f"on {trigger.repository}#{trigger.number}: {exc} — "
                    "will post new"
                )

            if existing_id is not None:
                # PATCH the existing comment instead of creating a duplicate.
                patch_url = (
                    f"https://api.github.com/repos/{trigger.repository}/"
                    f"issues/comments/{existing_id}"
                )
                resp = await client.patch(
                    patch_url, json={"body": body}, headers=headers
                )
                resp.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] edited existing swarm-run confirmation "
                    f"comment #{existing_id} on {trigger.repository}#{trigger.number}"
                )
            else:
                resp = await client.post(
                    list_url, json={"body": body}, headers=headers
                )
                resp.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] posted new swarm-run confirmation comment "
                    f"on {trigger.repository}#{trigger.number}"
                )

    async def _post_pipeline_bypass_comment(self, trigger: SwarmTrigger) -> bool:
        """Post (or edit) a visible notice that a product-code PR has no parent issue.

        This is the loud half of the pipeline-bypass guard: a product PR that
        skipped the gated issue → pm/arch → Cicada path gets a plainly-worded
        comment on the PR so the bypass is visible in the GitHub timeline, not
        just in an operator ping. Review still proceeds and merge stays
        operator-gated — this comment does NOT block anything.

        Follows the SWARM_GITHUB_CONTRACT edit-not-duplicate rule via a stable
        marker, and — like _post_swarm_run_comment — the body carries NO command
        token (`/swarm-run`, `/confirm-gates-clear`, `Closes #`) so it cannot
        self-trigger the comment handler or spoof an issue link. Best-effort:
        exceptions are logged, never propagated.

        Returns True when a NEW bypass comment was posted (the bypass is being
        surfaced for the first time), False when an existing marker was merely
        re-edited or the post was skipped/failed. The caller uses this to fire
        the operator notification only on first surfacing — otherwise every
        subsequent PR event (synchronize, label, re-open) re-notifies for the
        same already-known bypass (ateles#242 got four identical pings).
        """
        _BYPASS_MARKER = "<!-- pipeline-bypass-notice -->"

        if not await self._require_github_write_credential(
            trigger.repository, "post pipeline bypass comment", detail=f"{trigger.repository}#{trigger.number}"
        ):
            return False

        # Body deliberately writes "Closes" with a backtick-escaped hash so the
        # instructional text does not itself parse as a parent-issue link.
        body = (
            f"{_BYPASS_MARKER}\n"
            f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
            "⚠️ **Pipeline bypass** — this PR touches product code but "
            "has no parent issue, so it skipped the gated pipeline "
            "(issue triage → pm/arch sign-off → Cicada implementation).\n\n"
            "The review panel still runs and **merge stays operator-gated**, so "
            "nothing is blocked. To restore traceability, file the issue and add "
            "a `Closes` `#`N line to this PR description, then re-run the "
            "pipeline. Otherwise the gates are being back-filled after the fact "
            "rather than earned up front."
        )

        list_url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}/comments"
        )
        headers = self._github_headers(trigger.repository)

        try:
            async with httpx.AsyncClient(timeout=30) as client:
                existing_id: int | None = None
                try:
                    resp = await client.get(
                        list_url, params={"per_page": 100}, headers=headers
                    )
                    resp.raise_for_status()
                    for comment in await self._swarm_authored(
                        trigger.repository, trigger.number, resp.json()
                    ):
                        if _BYPASS_MARKER in comment.get("body", ""):
                            existing_id = comment["id"]
                            break
                except Exception as exc:
                    log.warning(
                        f"[{DAEMON_NAME}] could not list comments for bypass "
                        f"dedup on {trigger.repository}#{trigger.number}: {exc} "
                        "— will post new"
                    )

                if existing_id is not None:
                    # A marker already exists → this bypass was surfaced before.
                    # Editing it in place is a no-op re-notify; even if the PATCH
                    # fails transiently the bypass is already known, so fail
                    # CLOSED (return False) — never re-ping for a known bypass.
                    patch_url = (
                        f"https://api.github.com/repos/{trigger.repository}/"
                        f"issues/comments/{existing_id}"
                    )
                    try:
                        resp = await client.patch(
                            patch_url, json={"body": body}, headers=headers
                        )
                        resp.raise_for_status()
                        log.info(
                            f"[{DAEMON_NAME}] edited existing pipeline-bypass "
                            f"notice #{existing_id} on "
                            f"{trigger.repository}#{trigger.number}"
                        )
                    except Exception as exc:
                        log.warning(
                            f"[{DAEMON_NAME}] could not edit existing bypass "
                            f"notice on {trigger.repository}#{trigger.number}: "
                            f"{exc}"
                        )
                    return False
                resp = await client.post(
                    list_url, json={"body": body}, headers=headers
                )
                resp.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] posted pipeline-bypass notice on "
                    f"{trigger.repository}#{trigger.number}"
                )
                return True
        except Exception as exc:
            # We reached here without confirming an existing marker (the dedup
            # GET failed and/or the NEW-comment POST failed), so this may be a
            # first-time bypass we could not surface. Fail OPEN — return True so
            # the operator is still notified — mirroring _claim_escalation and
            # ensuring a genuine bypass is never silently swallowed by a
            # transient GitHub error. (A confirmed-duplicate PATCH failure
            # returns False above and never reaches here.)
            log.warning(
                f"[{DAEMON_NAME}] failed to post pipeline-bypass notice on "
                f"{trigger.repository}#{trigger.number}: {exc} — notifying "
                "anyway (fail-open)"
            )
            return True

    async def _fetch_issue_fields(
        self, repository: str, issue_number: int
    ) -> dict | None:
        """Fetch title, body, and labels for an issue via the GitHub API.

        Used as a fallback when the issue_comment trigger payload carries an
        empty title (sparse webhook delivery).  Returns None on any error.
        """
        url = f"https://api.github.com/repos/{repository}/issues/{issue_number}"
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    url, headers=self._github_headers(repository)
                )
                resp.raise_for_status()
                return resp.json()
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] failed to fetch issue fields for "
                f"{repository}#{issue_number}: {exc}"
            )
            return None

    async def _waive_gates(self, trigger: SwarmTrigger) -> AggregateWaiveOutcome:
        """Waive all unsigned pre-impl gates DISPATCHER-SIDE, then verify.

        ateles#285 — root cause and fix.  This used to prompt Lanius to perform
        the ``correct()`` calls.  That silently no-opped (2026-07-27T17:37: the
        agent spawned, produced nothing, wrote nothing, and posted nothing) and
        before that PARTIALLY applied (2026-07-23: waived ``arch``, left ``ux``
        pending).  Because the helper was documented "best-effort — logs on
        failure but does not raise", the operator saw the command acknowledged
        and had no reason to think it had not worked, while PR gate inheritance
        kept blocking correctly on the still-pending gate.

        A gate waive is a DETERMINISTIC STATE TRANSITION: ``gate_status.<gate>``
        → ``waived`` for each unsigned pre-impl gate, plus one ``owner_history``
        append.  There is no judgement in it, so it must not depend on an agent
        turn (same lesson as ateles#263 — do not rely on an LLM to persist a
        mechanical mutation).  The dispatcher now:

          1. reads the issue entity,
          2. sweeps ALL of :data:`PRE_IMPL_GATES` (a total function — the
             partial-apply mode is structurally impossible),
          3. writes ``gate_status`` + ``owner_history``,
          4. RE-READS and asserts every targeted gate is now cleared,
          5. reports the outcome to the operator on GitHub either way.

        Returns the :class:`AggregateWaiveOutcome` so the caller can decide
        whether to re-trigger the PR pipeline.  Never raises.

        ateles#390 — TARGET RESOLUTION.  Gate state lives on the ISSUE entity;
        a PR never carries ``gate_status``.  This used to resolve the target as
        ``_parent_issue_number(body) or trigger.number``, and that ``or`` was a
        second false-success bug layered on the one above: a PR whose body names
        no parent silently waived against the PR NUMBER, which has no gates.
        Once ateles#416 added entity backfill, the miss stopped even being a
        loud "no entity" error — the dispatcher would BACKFILL an issue entity
        for the PR number and waive gates on that phantom, reporting success
        while the real parent stayed pending.  There is now NO fallback: an
        unresolvable parent is its own loud failure.  A PR may also close more
        than one issue, so every parent is waived, not just the first.
        """
        ref = f"{trigger.repository}#{trigger.number}"

        if trigger.comment_on_pr:
            # trigger.number IS the PR number. Never waive against it.
            issue_numbers = self._parent_issue_numbers(
                trigger.body, trigger.repository
            )
        else:
            # Comment posted directly on an issue: that issue IS the target.
            issue_numbers = [trigger.number]

        store = IssueGateStore(
            self.config.neotoma_base_url, self.config.neotoma_token
        )

        if not issue_numbers:
            log.error(
                f"[{DAEMON_NAME}] gate waive on {ref}: the PR body names no "
                "parent issue, so there is no gate_status to waive — NOTHING "
                "was written (gates live on the issue, never on the PR)"
            )
            aggregate = AggregateWaiveOutcome(unresolved=True)
            await self._safe_post_gate_waive_comment(trigger, aggregate, ref)
            self.notifier.send(
                f"Gate waive on {ref} FAILED — this PR's body names no parent "
                "issue, so no issue entity could be resolved and nothing was "
                "waived. Add a `Closes #N` (or `Part of #N`) line to the PR "
                "description linking it to its parent issue, then re-issue the "
                "command.",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
            return aggregate

        aggregate = await store.waive_many(
            trigger.repository, issue_numbers, PRE_IMPL_GATES
        )

        # ateles#416: back-fill any parent whose entity is missing and retry
        # that parent once. A gate that can be neither signed nor waived is a
        # dead end, and the PR closing that issue is unmergeable by every path.
        for index, (number, outcome) in enumerate(list(aggregate.per_issue)):
            if outcome.entity_found:
                continue
            if not await self.ensure_issue_entity(trigger.repository, number):
                continue
            log.info(
                f"[{DAEMON_NAME}] gate waive on {ref}: entity for "
                f"{trigger.repository}#{number} backfilled — retrying"
            )
            retried = await store.waive(
                trigger.repository, number, PRE_IMPL_GATES
            )
            aggregate.per_issue[index] = (number, retried)

        # ALWAYS surface the result on GitHub — success, no-op, and failure.
        # The 2026-07-27 failure produced ZERO GitHub-visible output, which is
        # a core part of the bug (#285 point 3).
        await self._safe_post_gate_waive_comment(trigger, aggregate, ref)

        for number, outcome in aggregate.per_issue:
            target = f"{trigger.repository}#{number}"
            if not outcome.entity_found:
                log.error(
                    f"[{DAEMON_NAME}] gate waive on {ref}: no Neotoma issue "
                    f"entity for {target} and backfill did not produce one — "
                    "nothing waived"
                )
                self.notifier.send(
                    f"Gate waive on {ref} FAILED for parent issue {target} — "
                    "no Neotoma issue entity, and automatic backfill did not "
                    "create one. Run `python3 execution/scripts/"
                    f"trigger_swarm_pr.py issue {number}` to triage it "
                    "manually; the pipeline stays blocked until it exists.",
                    priority=Priority.BLOCKER,
                    handler=DAEMON_NAME,
                )
            elif outcome.failed:
                log.error(
                    f"[{DAEMON_NAME}] gate waive on {ref} VERIFICATION FAILED "
                    f"for {target} — still unsigned: "
                    f"{', '.join(outcome.failed)}"
                )
                self.notifier.send(
                    f"Gate waive on {ref} FAILED verification for parent issue "
                    f"{target} — these gates are still unsigned after the "
                    f"write: {', '.join(outcome.failed)}. The review pipeline "
                    "will keep blocking.",
                    priority=Priority.BLOCKER,
                    handler=DAEMON_NAME,
                )
            elif outcome.waived:
                log.info(
                    f"[{DAEMON_NAME}] gate waive on {ref}: waived and verified "
                    f"{', '.join(outcome.waived)} on {target}"
                )
            else:
                log.info(
                    f"[{DAEMON_NAME}] gate waive on {ref}: no gates needed "
                    f"waiving on {target} (all pre-impl gates already clear)"
                )
        return aggregate

    async def _safe_post_gate_waive_comment(
        self, trigger: SwarmTrigger, aggregate: "AggregateWaiveOutcome", ref: str
    ) -> None:
        """Post the gate-waive result comment; a comment failure never raises."""
        try:
            await self._post_gate_waive_comment(trigger, aggregate)
        except Exception as exc:  # noqa: BLE001 — comment is best-effort
            log.warning(
                f"[{DAEMON_NAME}] could not post gate-waive comment on {ref}: "
                f"{exc}"
            )

    async def ensure_issue_entity(
        self, repository: str, issue_number: int
    ) -> bool:
        """Ensure *issue_number* has a Neotoma issue entity with gates initialised.

        Creates the entity when missing, and dispatches triage when the entity
        exists but was never triaged (no ``gate_status``).

        ateles#416. Gate state lives on the issue entity, so when that entity
        does not exist a gate can be neither SIGNED nor WAIVED — both operate on
        an object that is not there. The waive path reported this and stopped:

            no Neotoma issue entity was found for this issue, so there is no
            `gate_status` to waive. The gate pipeline will keep blocking until
            the issue is triaged

        The remedy it names is real, but nothing was scheduled to perform it.
        Triage fires on `issue.opened` only — one-shot, no sweep, no retry — so
        an issue whose triage failed or predates the pipeline stays entity-less
        permanently, and every PR closing it is permanently unmergeable.

        Dispatches the Lanius new-issue protocol and RE-READS to confirm the
        entity now exists, per the #285 rule: an LLM turn asked to persist a
        mechanical mutation can silently no-op, so a dispatch returning ok is
        not evidence the entity was created.

        Returns True when the entity exists AND carries a ``gate_status``
        afterwards — existence alone is not success, because an un-triaged
        entity blocks the gates exactly as a missing one does. Bounded by
        construction:
        exactly one dispatch and one re-read, no internal loop — the caller owns
        retry policy.
        """
        ref = f"{repository}#{issue_number}"
        store = IssueGateStore(
            self.config.neotoma_base_url, self.config.neotoma_token
        )
        state = await store.load(repository, issue_number)
        if state.triaged:
            return True  # fast path: entity exists and its gates are initialised

        if state.found:
            # The entity exists but has no gate_status. Testing `found` here
            # short-circuited this case as success, which is why entities
            # created outside the `issue.opened` webhook (CLI / MCP / sync)
            # stayed permanently un-triaged: the object was there, so the
            # backfill declared victory without ever dispatching triage.
            log.warning(
                f"[{DAEMON_NAME}] {ref}: Neotoma issue entity exists but has "
                "no gate_status — dispatching Lanius triage to initialise it"
            )
        else:
            log.warning(
                f"[{DAEMON_NAME}] {ref}: no Neotoma issue entity — dispatching "
                "Lanius triage to backfill it (ateles#416)"
            )
        issue = await self._fetch_issue(repository, issue_number)
        if issue is None:
            log.error(
                f"[{DAEMON_NAME}] {ref}: cannot backfill — GitHub issue could "
                "not be read"
            )
            return False

        trigger = SwarmTrigger(
            kind="issue_opened",
            repository=repository,
            number=issue_number,
            title=issue.get("title", ""),
            body=issue.get("body") or "",
            author=(issue.get("user") or {}).get("login", ""),
            html_url=issue.get("html_url", ""),
            delivery_id=f"entity-backfill-{issue_number}",
            action="opened",
        )
        result = await run_skill(
            "lanius",
            self._lanius_issue_prompt(trigger),
            github_token=_token_for_agent_on_repo("lanius", repository),
            include_github_contract=True,
            notifier=self.notifier,
            action_class=model_tiering.ACTION_ISSUE_TRIAGE,
            task_free=True,  # an issue/PR dispatch, not a Neotoma task
        )
        if not result.ok:
            log.error(
                f"[{DAEMON_NAME}] {ref}: backfill triage failed "
                f"({result.error or f'rc={result.returncode}'})"
            )
            return False

        # Read back. Triage reporting success is not evidence the entity landed.
        after = await store.load(repository, issue_number)
        if after.triaged:
            log.info(f"[{DAEMON_NAME}] {ref}: issue entity triaged")
        elif after.found:
            log.error(
                f"[{DAEMON_NAME}] {ref}: backfill triage returned ok but the "
                "entity still has no gate_status — gate ops remain blocked"
            )
        else:
            log.error(
                f"[{DAEMON_NAME}] {ref}: backfill triage returned ok but the "
                "entity still does not exist — gate ops remain blocked"
            )
        return after.triaged

    async def _fetch_issue(
        self, repository: str, issue_number: int
    ) -> dict | None:
        """Fetch a GitHub issue; None on error (caller decides what that means)."""
        url = (
            f"https://api.github.com/repos/{repository}/issues/{issue_number}"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    url, headers=self._github_headers(repository)
                )
                resp.raise_for_status()
                return resp.json()
        except Exception as exc:  # noqa: BLE001 — fetch is best-effort
            log.warning(
                f"[{DAEMON_NAME}] could not fetch {repository}#{issue_number}: "
                f"{exc}"
            )
            return None

    async def _post_gate_waive_comment(
        self, trigger: SwarmTrigger, outcome: AggregateWaiveOutcome
    ) -> None:
        """Post (or edit) the operator-visible gate-waive result comment.

        Follows the SWARM_GITHUB_CONTRACT edit-not-duplicate rule via a stable
        marker, and — like _post_swarm_run_comment — the body carries NO command
        token so the dispatcher's own comment cannot re-trigger the command
        detector (neotoma#1686 self-trigger defence).
        """
        _WAIVE_MARKER = "<!-- swarm-gate-waive-result -->"

        if not await self._require_github_write_credential(
            trigger.repository, "gate-waive result comment",
            detail=f"{trigger.repository}#{trigger.number}",
        ):
            return

        body = format_waive_comment_multi(
            marker=_WAIVE_MARKER,
            header=attribution_header("apis", "swarm dispatcher"),
            aggregate=outcome,
        )

        list_url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}/comments"
        )
        headers = self._github_headers(trigger.repository)

        async with httpx.AsyncClient(timeout=30) as client:
            existing_id: int | None = None
            try:
                resp = await client.get(
                    list_url, params={"per_page": 100}, headers=headers
                )
                resp.raise_for_status()
                for comment in await self._swarm_authored(
                    trigger.repository, trigger.number, resp.json()
                ):
                    if _WAIVE_MARKER in comment.get("body", ""):
                        existing_id = comment["id"]
                        break
            except Exception as exc:
                log.warning(
                    f"[{DAEMON_NAME}] could not list comments for gate-waive "
                    f"dedup on {trigger.repository}#{trigger.number}: {exc} — "
                    "will post new"
                )

            if existing_id is not None:
                patch_url = (
                    f"https://api.github.com/repos/{trigger.repository}/"
                    f"issues/comments/{existing_id}"
                )
                resp = await client.patch(
                    patch_url, json={"body": body}, headers=headers
                )
                resp.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] edited gate-waive result comment "
                    f"#{existing_id} on {trigger.repository}#{trigger.number}"
                )
            else:
                resp = await client.post(
                    list_url, json={"body": body}, headers=headers
                )
                resp.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] posted gate-waive result comment on "
                    f"{trigger.repository}#{trigger.number}"
                )

    # ── prompts ──────────────────────────────────────────────────────────────

    @staticmethod
    def _lanius_issue_prompt(t: SwarmTrigger) -> str:
        pavo_assign_block = (
            "Also assign the GitHub issue to Pavo's account when that account "
            "exists: `gh issue edit {n} --add-assignee {login} --repo {repo}` "
            "(best-effort — skip silently if the assignee is not a collaborator "
            "/ account does not exist; never fail triage).".format(
                n=t.number,
                repo=t.repository,
                login=agent_github_login("pavo"),
            )
            if is_provisioned("pavo")
            else ""
        )
        return (
            "Invoke the lanius agent per your appended system prompt.\n\n"
            f"A new GitHub issue was opened (webhook trigger, no operator in "
            f"the loop): {t.repository}#{t.number} — {t.title}\n{t.html_url}\n\n"
            f"{t.body}\n\n"
            "Run your new-issue protocol: load the workflow_definition, "
            "initialize gate_status/current_owner/owner_history on the issue "
            "entity, assign Pavo as Phase 1 owner, post the triage comment, "
            "and apply the lanius-triage label (best-effort — create the label "
            "first if missing, and never fail triage if labeling errors)."
            + (f"\n\n{pavo_assign_block}" if pavo_assign_block else "")
            + f"\n\n{_agent_prompt_instruction('lanius', 'issue triage')}"
        )

    @staticmethod
    def _expectation_prompt(t: SwarmTrigger, lens: Lens) -> str:
        return (
            f"Invoke the {lens.agent} agent per your appended system prompt.\n\n"
            f"GitHub issue {t.repository}#{t.number}: {t.title}\n{t.html_url}\n\n"
            f"{t.body}\n\n"
            f"Pre-register your review expectations for this issue (shift-left "
            f"review contract). Through your `{lens.lens}` lens — {lens.checks} — "
            "post ONE GitHub comment on the issue, formatted exactly as:\n\n"
            f"**{EXPECTATION_MARKER} ({lens.lens})** — what {lens.agent} will "
            "verify when a PR addresses this issue:\n"
            "- [ ] <one concrete, verifiable check>\n"
            "- [ ] <... 3 to 6 total, each a GitHub task-list item using "
            "`- [ ] ` exactly>\n\n"
            "Use GitHub task-list checkbox syntax (`- [ ]`) for every item — "
            "these are checked off at PR-review time. Do not use plain `-` "
            "bullets.\n\n"
            "Also store the same checklist in Neotoma as a plan_contribution "
            f"entity (contribution_type: {EXPECTATION_MARKER}, agent: "
            f"{lens.agent}) linked PART_OF the issue entity.\n"
            "Keep it a checklist, not an essay. The implementer treats these "
            "as binding definition-of-done."
        )

    @staticmethod
    def _pavo_prompt(t: SwarmTrigger) -> str:
        return (
            "Invoke the pavo agent per your appended system prompt.\n\n"
            f"You are Phase 1 (pm) owner for GitHub issue "
            f"{t.repository}#{t.number}: {t.title}\n{t.html_url}\n\n{t.body}\n\n"
            "Run your pm-gate scoping protocol: validate intent, acceptance "
            "criteria, and scope. Read any "
            f"`{EXPECTATION_MARKER}` comments on the issue first — they are "
            "the review contract for this issue.\n\n"
            "VERDICT RULE (ateles#112; writeback path amended by ateles#795): "
            "state your verdict in ONE GitHub comment on the issue, in the "
            "contract's format (attribution header, then the verdict line), "
            "and repeat that header and verdict line at the very start of your "
            f"reply here: {GATE_VERDICT_POSITION_RULE}. The "
            "dispatcher — never this session — records the system-of-record "
            "gate clearance, signed with your own AAuth identity, after "
            "reading your verdict. You have no durable write to make here.\n"
            "- When scoping PASSES — intent is clear, acceptance criteria "
            "exist, and scope is adequately bounded — the verdict line is "
            "`**SIGNED_OFF**`, followed by a brief summary of what you "
            "validated. Carry NO `[BLOCKING]` marker.\n"
            "- Only when scoping GENUINELY FAILS — missing intent, no "
            "acceptance criteria, or scope unclear — the verdict line is "
            "`**BLOCKED**`, with a `[BLOCKING] scope: <what is missing>` line "
            "explaining exactly what the author must address. Do NOT leave pm "
            "looking passed after a successful evaluation — a pending pm gate "
            "is a deadlock for any PR that closes this issue.\n\n"
            f"{gate_verdict_instruction('pavo', 'pm gate owner')}\n\n"
            f"{_agent_prompt_instruction('pavo', 'pm gate owner')}"
        )

    @staticmethod
    def _spec_section_prompt(
        t: SwarmTrigger,
        section: SpecSection,
        spec_so_far: str,
        design_basis: str | None = None,
    ) -> str:
        """Ordered additive-spec prompt: write/replace ONLY this agent's section.

        ``design_basis`` is the issue's stated basis so far (the pm turn's
        fenced statement), handed to the arch lens for its mechanical check.
        The pm and arch lenses also receive the foundation reading list's
        kernel inlined (``foundation.reading_block``) — the pm gate states the
        basis from it, the arch gate checks against it. Both blocks are empty,
        and the prompt unchanged, on a checkout with no reading list.

        Each agent in the canonical sequence reads the accumulated spec-so-far
        and ADDS or REPLACES exactly its own section, building on prior sections
        (design assumes PM's scope, eng assumes design, qa assumes eng, …).

        The spec lives in the issue BODY, not in comments: the agent must NOT
        post its section as a GitHub comment.  It returns its section text
        wrapped between the fences below; the dispatcher stores it into the
        issue_spec entity's `<section>_section` field and mirrors the body.
        Verdicts (gate pass/fail, blockers) stay as comments.
        """
        # Section-specific method guidance keyed by lens.
        method_by_lens = {
            "pm": (
                "Validate intent, acceptance criteria, and scope. Your section "
                "is the SCOPE OF RECORD every later lens builds on: crisp problem "
                "statement, in-scope / out-of-scope, and a bulleted acceptance "
                "criteria checklist."
            ),
            "ux": (
                "Assume PM's scope above. Specify the agent/developer experience "
                "of the new surface: naming, error messages with actionable "
                "hints, and the docs/examples the change must ship."
            ),
            "eng": (
                "Assume the PM scope and Design section above. Specify the "
                "implementation approach: files/modules to touch, data/contract "
                "changes, layering, and the concrete build steps a PR will take. "
                "Do NOT write code here — write the plan the build PR will follow."
            ),
            "qa": (
                "Assume the Engineering plan above. Specify the test plan: the "
                "regression test for any fixed bug, edge cases for new branches, "
                "and contract tests for new endpoints — as a definition-of-done "
                "checklist."
            ),
            "arch": (
                "Assume the sections above. Specify the security/architecture "
                "requirements: contract-first ordering, tenant isolation on every "
                "entity lookup, idempotency_key on mutating ops, and any auth / "
                "credential-exposure constraints the build must honor."
            ),
            "legal": (
                "Assume the sections above. Specify the legal/compliance "
                "requirements: dependency licensing, PII/data-handling on "
                "public-effect surfaces, and guest-token / credential scope."
            ),
        }
        method = method_by_lens.get(
            section.lens, f"Contribute your `{section.lens}` lens to the spec."
        )

        pm_gate_block = ""
        if section.lens == "pm":
            # PM still owns the pm gate, but the WRITE is no longer this
            # lens's own. ateles#795 amended ADR (the same one that removed
            # the panel's GATE WRITEBACK block, `_panelist_prompt`): a
            # gate-owning lens states its verdict, and the DISPATCHER —
            # never the lens's own MCP session — records the
            # system-of-record `gate_status` write via the lens-AAuth-signed
            # `IssueGateStore.sign_off` (mirrors the panel loop's per-lens
            # `sign_off` call in `_run_pr_review_panel`). Instructing the
            # lens to `correct()` `gate_status` itself here would reopen the
            # exact shared-bearer sink Falco's review found on PR #1181: this
            # session presents the SAME daemon bearer over MCP as every other
            # seated lens, so a pre-approved (or merely attempted) `correct()`
            # here could clear the gate unattributed, then have `sign_off`'s
            # already-cleared no-op read that unattributed write back as a
            # verified lens sign-off.
            pm_gate_block = (
                "\n\nGATE (verdict via comment, not spec): state your verdict "
                "in ONE GitHub comment on the issue, in the contract's format "
                "(attribution header, then the verdict line), and repeat that "
                "header and verdict line at the very START of your reply here, "
                "BEFORE every `<<<...>>>` section: "
                f"{GATE_VERDICT_POSITION_RULE}. The dispatcher — never this "
                "session — records the system-of-record gate clearance, "
                "signed with your own AAuth identity, after reading your "
                "verdict. You have no durable write to make here.\n"
                "- When scoping PASSES — intent is clear, acceptance "
                "criteria exist, scope is adequately bounded — the verdict "
                "line is `**SIGNED_OFF**`, followed by a one-line summary of "
                "what you validated, with NO `[BLOCKING]` marker: that "
                "header, verdict line, and absence of a blocking marker is "
                "what tells the dispatcher to sign off the pm gate.\n"
                "- Only when scoping GENUINELY FAILS — missing intent, no "
                "acceptance criteria, or scope unclear — the verdict line is "
                "`**BLOCKED**`, with a `[BLOCKING] scope: <what is missing>` "
                "line explaining exactly what the author must address. A "
                "pending pm gate deadlocks any PR that closes this issue, so "
                "do not leave it blocked without saying why.\n\n"
                + gate_verdict_instruction(section.agent, "pm gate owner")
            )
        elif section.lens in PRE_IMPL_GATES:
            # ateles#1233: ux (Accipiter) and arch (Waxwing) own pre-impl
            # gates too, and `_run_issue_spec_pipeline` signs their gate from
            # their reply exactly as it signs pm's. But `lens_own_verdict`
            # reads a verdict ONLY from the reply's first two lines, and until
            # this block the ux/arch prompt never asked for one: it asked for
            # a fenced spec section and nothing else. Their generated skills
            # still say to `correct(gate_status...)` themselves, which the
            # gate-owner deny now refuses, so the lens had no way left to
            # record a verdict at all. On ateles#1221 both ran, wrote their
            # sections, posted no verdict, and ux/arch stayed pending.
            pm_gate_block = (
                f"\n\nGATE: you own the `{section.lens}` pre-implementation "
                "gate for this issue, and it is decided from YOUR reply. State "
                "your verdict in ONE GitHub comment on the issue, in the "
                "contract's format (attribution header, then the verdict "
                "line), and repeat that header and verdict line at the very "
                "START of your reply here, BEFORE the `<<<SPEC_SECTION>>>` "
                f"fence: {GATE_VERDICT_POSITION_RULE}. The dispatcher — never "
                "this session — records the system-of-record gate clearance, "
                "signed with your own AAuth identity, after reading your "
                "verdict. You have no durable write to make here; do not "
                "call `correct` on `gate_status` or `current_owner`.\n"
                f"- When the issue PASSES your `{section.lens}` review, the "
                "verdict line is `**SIGNED_OFF**`, with NO `[BLOCKING]` marker "
                "anywhere in the reply.\n"
                "- Only when it GENUINELY FAILS, the verdict line is "
                f"`**BLOCKED**`, with a `[BLOCKING] {section.lens}: <what is "
                "missing>` line saying exactly what must change. A pending "
                f"`{section.lens}` gate keeps this issue from reaching build, "
                "so do not leave it blocked without saying why.\n\n"
                + gate_verdict_instruction(
                    section.agent, f"{section.lens} gate owner"
                )
            )

        # Foundation binding (docs/foundation/conformance.md): the pm gate
        # states the design basis from the kernel; the arch gate checks it.
        # No reading list on this checkout → both blocks empty → prompt
        # byte-identical to before.
        foundation_block = ""
        if section.lens in ("pm", "arch"):
            readings = reading_block([])
            if readings:
                foundation_block = f"\n\n{readings}"
                if section.lens == "pm":
                    foundation_block += (
                        "\nDESIGN BASIS (`docs/foundation/conformance.md`, "
                        "\"Design basis\"): state, from the reading list above, "
                        "the foundation document and section this issue "
                        "conforms to — or that no design applies, and why. "
                        "Return it wrapped EXACTLY between these fences, "
                        "SEPARATE from your spec section:\n\n"
                        "<<<DESIGN_BASIS>>>\n"
                        "Design basis: docs/foundation/<doc>.md#<section> — "
                        "<one line on what it governs here>\n"
                        "<<<END_DESIGN_BASIS>>>\n\n"
                        "or `Design basis: no design applies — <one line why>`. "
                        "Cite only a document that exists on this checkout "
                        "(the reading list says which do); a kernel document "
                        "listed as not yet written states nothing and cannot "
                        "be cited. An issue that conforms to nothing becomes "
                        "visible here, at intake, rather than at audit."
                    )
                else:
                    foundation_block += "\n" + design_basis_block(
                        design_basis, where="the issue's Design basis section"
                    )

        return (
            f"Invoke the {section.agent} agent per your appended system prompt.\n\n"
            f"You are the `{section.lens}` lens in the Ateles swarm's ORDERED "
            f"ADDITIVE SPEC pipeline for GitHub issue "
            f"{t.repository}#{t.number}: {t.title}\n{t.html_url}\n\n"
            "----- ISSUE DESCRIPTION -----\n"
            f"{t.body}\n"
            "----- END ISSUE DESCRIPTION -----\n\n"
            "The specification is assembled section-by-section, in this order: "
            "Design basis (stated in the PM turn) → PM → Design/UX → Eng → QA "
            "→ Security → Legal. The accumulated spec-so-far (prior sections) "
            "is below — READ IT and BUILD ON IT.\n\n"
            "----- SPEC SO FAR -----\n"
            f"{spec_so_far}\n"
            "----- END SPEC SO FAR -----\n\n"
            f"Your task: {method}\n\n"
            "ADDITIVE CONTRACT — read carefully:\n"
            f"- Write or REPLACE ONLY the `{section.heading}` section. Do NOT "
            "rewrite, summarize, or edit any other lens's section — they are "
            "owned by other agents (mirrors the plan-field merge discipline).\n"
            "- The spec lives in the issue BODY. Do NOT post your section as a "
            "GitHub comment — the dispatcher writes it into the issue "
            "description for you. Comments are for VERDICTS ONLY (gate pass/fail, "
            "blockers).\n"
            "- Return your section as markdown wrapped EXACTLY between these "
            "fences, and nothing else outside them that you want persisted:\n\n"
            "<<<SPEC_SECTION>>>\n"
            f"<your `{section.heading}` markdown here — concise, checklist-first, "
            "building on the sections above>\n"
            "<<<END_SPEC_SECTION>>>"
            f"{pm_gate_block}"
            f"{foundation_block}"
        )

    @staticmethod
    def _cicada_build_prompt(
        t: SwarmTrigger,
        state: SpecState,
        worktree: "build_delivery.BuildWorktree | None" = None,
        claim: "build_delivery.BuildClaim | None" = None,
        delivery: "build_delivery.FlyDeliveryPlan | None" = None,
    ) -> str:
        """Auto-build handoff prompt: Cicada opens an implementation PR.

        Only used when ``ATELES_SWARM_AUTO_BUILD`` is ON.  Cicada branches off
        FRESH origin/main in a worktree, implements the assembled spec, and
        opens a PR referencing the issue so the ``_handle_pr`` gate pipeline
        takes over.  NEVER merges — the merge boundary stays operator-gated.
        """
        spec_md = assemble_spec_markdown(state.sections or {})
        if delivery:
            wt_block = f"{build_delivery.fly_delivery_instructions(delivery)}\n\n"
            if claim:
                wt_block += f"{build_delivery.tracking_instructions(claim)}\n\n"
            step_one = "  1. Build on the job branch above in its existing checkout.\n"
        elif worktree:
            wt_block = f"{build_delivery.worktree_instructions(worktree)}\n\n"
            if claim:
                wt_block += f"{build_delivery.tracking_instructions(claim)}\n\n"
            step_one = (
                "  1. Build on the worktree branch above, which is already off "
                "fresh origin/main — never off a feature branch.\n"
            )
        else:
            wt_block = ""
            step_one = (
                "  1. Branch off FRESH origin/main (fetch first) in an isolated "
                "git worktree — never off a feature branch.\n"
            )
        delivery_step = (
            "  4. Write the pull request text to the file specified above; the runner delivers it.\n\n"
            if delivery else
            f"  4. Open a PR whose body references the issue with `Closes #{t.number}` "
            "so gate inheritance links back to it.\n\n"
        )
        implementation_request = (
            "specification below, commit the implementation and prepare the pull request text. "
            "The runner opens the PR so the swarm's PR gate pipeline takes over.\n\n"
            if delivery else
            "specification below and OPEN AN IMPLEMENTATION PULL REQUEST so the "
            "swarm's PR gate pipeline takes over.\n\n"
        )
        finish_action = "PREPARE THE PR TEXT" if delivery else "OPEN THE PR"
        end_boundary = "Writing the PR text" if delivery else "Opening the PR"
        return (
            "Invoke the cicada agent per your appended system prompt.\n\n"
            f"The Ateles swarm has assembled a full additive specification for "
            f"GitHub issue {t.repository}#{t.number}: {t.title}\n{t.html_url}\n\n"
            "Auto-build is ON and the pre-impl gates are green. Implement the "
            f"{implementation_request}"
            "----- ASSEMBLED SPECIFICATION -----\n"
            f"{spec_md}\n"
            "----- END ASSEMBLED SPECIFICATION -----\n\n"
            "READING THE SPEC — severity markers (ateles#359). The spec above was "
            "written by the review lenses, so it may contain `[BLOCKING]` and "
            "`[NON-BLOCKING]` markers. Inside THIS spec those are "
            "DEFINITION-OF-DONE items for the PR you are about to open — "
            "requirements to satisfy in your implementation — NOT findings "
            "against existing work and NOT reasons to withhold a PR. They do not "
            "mean 'the author must address them before opening'; you ARE the "
            "author, and addressing them IS the build. Some are explicitly "
            "conditional ('this becomes [BLOCKING] if X'); treat those as "
            "forward-looking notes unless the condition holds today. The "
            "pre-impl gates are already green — a marker in the spec is not an "
            "open gate. Satisfy what you can within scope, note in the PR body "
            f"anything you deliberately deferred and why, and {finish_action}. Raise "
            "a checkpoint instead of opening a PR only if you cannot produce a "
            "working implementation at all — never merely because the spec "
            "contains the word 'blocking'.\n\n"
            f"{wt_block}"
            "BUILD PROTOCOL:\n"
            f"{step_one}"
            "  2. Implement the spec, following the Engineering section's plan "
            "and honoring the QA/Security/Legal requirements as "
            "definition-of-done.\n"
            "  3. Add/extend tests per the QA section and run them.\n"
            f"{delivery_step}"
            f"HARD GUARDRAIL — DO NOT MERGE. {end_boundary} is the end of your "
            "handoff: the PR gate pipeline reviews it and the merge stays "
            "operator-gated. Never merge, and never force-push over main.\n\n"
            f"{_agent_prompt_instruction('cicada', 'implementation build')}"
        )

    @staticmethod
    def _lanius_pr_prompt(
        t: SwarmTrigger, parent: int | None, parent_task: str | None = None
    ) -> str:
        # The verified-task wording applies only when no parent issue is
        # identified; every other path keeps the issue-gate prompt unchanged.
        task_only = bool(parent_task) and not parent
        if parent:
            parent_line = f"The PR body references parent issue #{parent}."
        elif parent_task:
            parent_line = verified_parent_task_note(parent_task) + (
                " No issue is identified for this PR, so do not retrieve or "
                "initialize issue gates. Emit `GATE_INHERITANCE: clear` if "
                "that is the only gate concern. If you block solely because "
                "the parent issue is missing, emit `GATE_BLOCK_REASON: "
                "missing_parent_issue` on a separate line. For every other "
                "block, report its pending gates and omit that reason."
            )
        else:
            parent_line = (
                "No parent issue reference found in the PR body — find it "
                "yourself or treat gate inheritance as blocked."
            )
        if task_only:
            report_lines = (
                "Report through the final GATE_INHERITANCE, GATE_PENDING and, "
                "only for a missing parent issue, GATE_BLOCK_REASON lines"
            )
            retrieve_clause = (
                "GATE-STATUS SOURCE OF TRUTH: when a parent issue is "
                "identified, the parent issue's `gate_status` "
                "lives on its NEOTOMA issue entity, NOT in the GitHub issue body "
                "(the GitHub body never carries gate metadata). For an "
                "identified parent issue, retrieve it "
            )
            blocked_clause = "For an identified issue, only emit `blocked` when "
            override_clause = (
                "publication steps in your role prompt. When a verified parent "
                "task is supplied and no parent issue is identified, it also "
                "overrides any role-prompt instruction to retrieve issue gates: "
                "there is no issue entity to retrieve. Do NOT post a blocking "
            )
            routed_lines = "GATE_INHERITANCE, GATE_PENDING and GATE_BLOCK_REASON "
            final_line = (
                "End your reply with one verdict line: `GATE_INHERITANCE: clear` "
            )
            omit_clause = (
                "Omit the line when clear or when no gate is pending. "
                "Only a block solely for an absent parent issue may add "
                "`GATE_BLOCK_REASON: missing_parent_issue`; omit it for all "
                "other blocks."
            )
        else:
            report_lines = "Report only through the final GATE_INHERITANCE and GATE_PENDING lines"
            retrieve_clause = (
                "GATE-STATUS SOURCE OF TRUTH: the parent issue's `gate_status` "
                "lives on its NEOTOMA issue entity, NOT in the GitHub issue body "
                "(the GitHub body never carries gate metadata). ALWAYS retrieve it "
            )
            blocked_clause = "Only emit `blocked` when "
            override_clause = (
                "publication steps in your role prompt. Do NOT post a blocking "
            )
            routed_lines = "GATE_INHERITANCE and GATE_PENDING "
            final_line = (
                "End your reply with exactly one line: `GATE_INHERITANCE: clear` "
            )
            omit_clause = "Omit the line when clear."
        return (
            "Invoke the lanius agent per your appended system prompt.\n\n"
            f"A pull request event ({t.action}) fired for "
            f"{t.repository}#{t.number}: {t.title}\n{t.html_url}\n"
            f"head={t.head_ref} base={t.base_ref}\n\n{t.body}\n\n"
            f"{parent_line}\n\n"
            "Run your PR-opened protocol: enforce PR gate inheritance from "
            "the parent issue. Do NOT post GitHub comments or assign reviewers "
            f"or make any other GitHub write. {report_lines}; the dispatcher posts the "
            "blocking comment and routes Vanellus into review when clear.\n\n"
            f"{retrieve_clause}"
            "first: `retrieve_entity_by_identifier(entity_type='issue', "
            "identifier=<number>, identifier_field='github_number')` (scoped to "
            "this repo), and read `gate_status` from that entity's snapshot. "
            "Treat that stored `gate_status` as AUTHORITATIVE. A pre-impl gate "
            "in `signed_off`, `waived`, or `not_required` counts as satisfied. "
            "If pm/ux/arch are all satisfied there, emit `GATE_INHERITANCE: "
            "clear` — do NOT re-derive gate state from anything else.\n\n"
            "LEGACY-ISSUE RULE: distinguish 'gates never initialized' from "
            "'gates evaluated and still pending'. ONLY when the retrieved issue "
            "entity has NO `gate_status` key at all (truly absent — not merely "
            "pending) do you treat it as legacy: do NOT hard-block, initialize "
            "the ABSENT gate keys retroactively, note the legacy status, and "
            "emit `GATE_INHERITANCE: clear`. Legacy init MUST MERGE, never "
            "overwrite: if the entity already has a `gate_status` with any gate "
            "at `signed_off`/`waived`, PRESERVE those exactly — never downgrade "
            f"a `signed_off` gate to `pending`. {blocked_clause}"
            "`gate_status` exists AND a pre-impl gate is genuinely `pending` "
            "(unsigned). Merge stays operator-gated regardless, per the "
            "fail-open-for-review guardrail. To run the full issue pipeline on "
            "a legacy issue (gate init + expectations + Pavo), the operator can "
            "backfill via `trigger_swarm_pr.py issue <n>`.\n\n"
            f"{_agent_prompt_instruction('lanius', 'PR gate inheritance')}\n\n"
            "AUTHORITATIVE FOR THIS RUN: this instruction overrides the "
            f"{override_clause}"
            "comment, do NOT assign or request a reviewer, and make no other "
            "GitHub write. The dispatcher posts the gate-block comment and "
            f"routes Vanellus from your {routed_lines}"
            "lines.\n\n"
            f"{final_line}"
            "or `GATE_INHERITANCE: blocked` so the dispatcher can route. When "
            "you emit `blocked`, add a SECOND line naming the unsigned pre-impl "
            "gates as a comma-separated list, e.g. `GATE_PENDING: arch,ux` — "
            "the dispatcher uses this to guarantee the lens agent that owns "
            "each pending gate a seat on the (capped) review panel, so a gate "
            "can never stay blocked because its owning lens was never "
            f"re-invoked. {omit_clause}"
        )

    @staticmethod
    def _lens_duty_blocks(
        t: SwarmTrigger,
        lens: Lens,
        expectation: str,
        parent: int | None,
        has_worktree: bool,
        changed_files: list[str] | None,
        read_only: bool = False,
    ) -> tuple[str, str, str, str, str]:
        """The duties every lens prompt carries, built in one place.

        (expectation block, blocking rules with the evidence bar, expectation
        check-off, gate verdict format, foundation reading list with the pm/arch
        design-basis check). `_panelist_prompt` and the combined pm/qa/ux pass
        both call this, so a duty added for a lens reaches both and they cannot
        drift (pm review of ateles#1368)."""
        expectation_block = (
            "Your pre-registered expectations on the parent issue were:\n"
            f"{expectation}\n\nReview against them first: did the change meet "
            "what you said you would check?"
            if expectation
            else "You did not pre-register expectations for this issue; review "
            "against your standing lens criteria."
        )
        # The evidence bar for a [BLOCKING] verdict. Motivated by neotoma PR
        # #1946: 0 of 11 blocking findings across 3 rounds cited executing
        # anything, and both wrong findings came from a lens with no checkout.
        # Reading the code is a hypothesis; running it is evidence.
        evidence_bar = (
            "EVIDENCE BAR FOR BLOCKING. Your cwd is a writable checkout of the "
            "PR branch, and you have Bash. A finding may be `[BLOCKING]` ONLY "
            "if you RAN something that demonstrates it — a failing test, a "
            "command whose output contradicts what the code claims, a "
            "reproduction of the defect. Quote the command and its ACTUAL "
            "output in the finding's detail. If you cannot reproduce it, or you "
            "only reasoned from reading the diff, file it `[NON-BLOCKING]` and "
            "say what you could not verify. This is the standard "
            "`fixed_means_behavior_verified_not_contract_accepted` "
            "(ent_db0b7855d47012084477fb00) already imposes on the implementer; "
            "it binds you too. Do not block a merge on a hypothesis."
            if has_worktree
            else "EVIDENCE BAR FOR BLOCKING. You are reviewing DIFF-ONLY this "
            "run: no PR checkout could be prepared, so you cannot execute the "
            "code. Findings you cannot demonstrate by running something are "
            "hypotheses. Prefer `[NON-BLOCKING]`, and state plainly that the "
            "concern is unverified and what would confirm it. Reserve "
            "`[BLOCKING]` for defects evident from the diff itself (a missing "
            "declaration, a contradicted invariant, an absent required artifact) "
            "— never for a claim about runtime behaviour you could not observe."
        )
        blocking_rules = (
            "Your output is FORWARD-LOOKING and non-blocking: do not request "
            "changes; if the PR enables downstream work for you, create that "
            "task in your own queue and say so in the comment."
            if lens.forward_looking
            else "Findings that must block the merge: emit each as a line "
            "`[BLOCKING] <category>: <summary>` followed by detail and file "
            "references. Non-blocking suggestions: `[NON-BLOCKING] <category>: "
            "<summary>`. Cite the standing rule or guardrail doc when one "
            "applies — that marks the finding as systemic.\n\n" + evidence_bar
        )
        if read_only and lens.forward_looking:
            blocking_rules = blocking_rules.replace(
                "say so in the comment", "say so in your final message"
            )
        # Build the check-off instruction only when there is a parent issue AND
        # this panelist pre-registered expectations (so there is a comment to edit).
        checkoff_block = ""
        if parent and expectation:
            owner_repo = t.repository
            checkoff_block = (
                f"\n\nAfter posting your review, update your pre-registered "
                f"expectation checklist on the parent issue #{parent} to reflect "
                f"what this PR satisfied: find YOUR OWN `{EXPECTATION_MARKER} "
                f"({lens.lens})` comment on issue #{parent} (use "
                f"`gh api repos/{owner_repo}/issues/{parent}/comments` or "
                f"`gh issue view {parent} --repo {owner_repo} --comments` to "
                f"locate the comment authored for your lens), then edit it "
                f"(`gh api -X PATCH repos/{owner_repo}/issues/comments/<id> "
                f"-f body='...'`) so each item you verified in this PR is "
                f"`- [x]` and each not-yet-met item stays `- [ ]`. Only check "
                f"boxes that your review of THIS PR actually confirmed; leave "
                f"the rest unchecked. Do NOT create a new comment — edit the "
                f"existing one in place. Preserve the header line "
                f"(`**{EXPECTATION_MARKER} ({lens.lens})**`) and all item text "
                f"exactly; only toggle the checkboxes from `[ ]` to `[x]`."
            )
            if read_only:
                checkoff_block = (
                    "\n\nIn your final message, include a "
                    "`<<<DISPATCHER_EXPECTATION_UPDATE>>>` section with the "
                    f"complete updated text of YOUR `{EXPECTATION_MARKER} "
                    f"({lens.lens})` checklist for parent issue #{parent}. "
                    "Preserve its header and item text exactly; mark only "
                    "items verified by this PR as `- [x]`, leaving the others "
                    "as `- [ ]`. End with "
                    "`<<<END_DISPATCHER_EXPECTATION_UPDATE>>>`. The dispatcher "
                    "publishes the returned checklist."
                )
        # Gate-writeback (ateles#795 amended ADR). A lens seated because it OWNS
        # a pending pre-impl gate (arch/ux/pm) used to be INSTRUCTED to
        # transcribe its own verdict into the parent issue's `gate_status` via
        # its own MCP `correct()`. That instruction is deliberately REMOVED:
        # the operator's amended ADR on ateles#795 makes the DISPATCHER's
        # lens-signed `IssueGateStore.sign_off` (see the panel loop below) the
        # sole system-of-record write, precisely so that no seated lens session
        # — which authenticates over MCP with the shared daemon bearer, never
        # its own AAuth key (`neotoma_token_for_agent`'s Tier-2 fallback) — can
        # attribute a `gate_status` clearance to itself instead of the
        # dispatcher's signed identity. Re-adding an instruction here that
        # tells a lens to `correct()` `gate_status` itself would reopen exactly
        # the attribution-bypass sink Falco's security review flagged on PR
        # #1181: a shared-bearer write landing on an already-`pending` gate,
        # which `sign_off`'s own idempotent-no-op path would then read back as
        # a verified clearance with no lens AAuth signature behind it.
        # `mcp__mcpsrv_neotoma__correct` is also no longer pre-approved for
        # this session (`skill_runner.GATE_WRITEBACK_TOOLS`), so an unsolicited
        # attempt would only hit an unanswerable approval prompt — best-effort
        # at most, never a clearance path.
        #
        # What remains is the VERDICT FORMAT the dispatcher reads (both
        # security runs at bf97b1a4): a gate-owning lens's verdict counts only
        # from its own header + verdict line in its reply, so every seat that
        # owns a gate is told so.
        gate_writeback_block = (
            "\n\n" + gate_verdict_instruction(lens.agent, f"{lens.lens} lens panelist")
            if lens.gate and not lens.forward_looking
            else ""
        )
        # Foundation binding: the reading list, keyed to this PR's paths.
        foundation_block = ""
        if not lens.forward_looking:
            readings = reading_block(list(changed_files or []))
            if readings:
                foundation_block = f"\n\n{readings}"
                if lens.lens in ("pm", "arch"):
                    foundation_block += "\n" + design_basis_block(
                        t.body, where="the PR body"
                    )
        return (
            expectation_block,
            blocking_rules,
            checkoff_block,
            gate_writeback_block,
            foundation_block,
        )

    @staticmethod
    def _panelist_prompt(
        t: SwarmTrigger,
        lens: Lens,
        expectation: str,
        parent: int | None = None,
        has_worktree: bool = False,
        owns_pending_gate: bool = False,
        changed_files: list[str] | None = None,
        reviewed_head: str | None = None,
        read_only: bool = False,
    ) -> str:
        """Build a lens panelist's prompt.

        `has_worktree` reflects whether this panelist actually got a writable PR
        checkout as its cwd. It gates the evidence bar: telling a lens to "run
        the code" when it is reviewing diff-only would be a lie that either
        wastes its turn or invites invented output (#254 / plan
        ent_ccd6660fc28800a2ae3a5623).

        `changed_files` keys the foundation reading list
        (docs/foundation/conformance.md): every reviewing lens receives the
        kernel plus the documents keyed to the paths this PR touches, inlined,
        so a finding can cite the invariant by path; the pm and arch lenses
        also receive the mechanical check of the PR body's design basis.
        Forward-looking lenses do not review, so they get neither. Empty on a
        checkout with no reading list.
        """
        (
            expectation_block,
            blocking_rules,
            checkoff_block,
            gate_writeback_block,
            foundation_block,
        ) = SwarmDispatcher._lens_duty_blocks(
            t, lens, expectation, parent, has_worktree, changed_files, read_only
        )
        _panelist_role = f"{lens.lens} lens panelist"
        marker_head = _normalise_full_sha(
            reviewed_head if reviewed_head is not None else t.head_sha
        )
        lens_marker = compose_lens_review_marker(lens.lens, marker_head)
        if not marker_head:
            lens_marker = f"<!-- review:{lens.lens} commit=<full40hex> -->"
        # The comment and the reply start the same way (ux review at b76b1376
        # on PR #1181, BLOCKING): this block used to ask for the marker, then
        # a plain `review:<lens>` line, then the header, and to "repeat the
        # full review text" in the reply, which is a reply the fixed-position
        # rule (`lens_own_verdict`) refuses. A gate-owning seat writes its
        # header even on its own account, since the dispatcher reads the
        # verdict from it; any other seat on its own account may omit it.
        _header_line = (
            ""
            if is_provisioned(lens.agent) and not gate_writeback_block
            else attribution_header(lens.agent, _panelist_role)
        )
        _start_lines = "\n".join(
            line for line in (lens_marker, _header_line, "**<VERDICT>**") if line
        )
        if _header_line:
            _position = (
                "The marker is the only line allowed before your header, in the "
                "comment and in your reply: after it, "
                f"{GATE_VERDICT_POSITION_RULE}. Do not put a `review:{lens.lens}` "
                "line, a heading, or any other text above the header."
            )
        else:
            _position = (
                "The marker is the only line allowed before your verdict line, "
                "in the comment and in your reply."
            )
        _account = (
            f"You are posting as your own GitHub account "
            f"(`{agent_github_login(lens.agent)}`). "
            if is_provisioned(lens.agent)
            else "The GitHub account is shared, so the header is your identity. "
        )
        comment_identity_block = (
            "Post your review as a PR comment using the gh CLI. "
            + _account
            + "The comment and the reply you return here both start with these "
            "lines, and nothing before them:\n\n"
            f"```\n{_start_lines}\n```\n\n"
            "Replace `**<VERDICT>**` with your bold verdict token. "
            + _position
            + " If the SHA is not supplied above, fetch the PR's current "
            "`headRefOid` and substitute the full 40-hex SHA in the marker. "
            "Write the rest of your review after the verdict line, and repeat "
            "the whole comment in your reply here, starting with those same "
            "lines (the dispatcher parses the reply and posts the comment for "
            "you if your gh call fails)."
        )
        if read_only:
            _ro_start = "\n".join(
                line for line in (_header_line, "**<VERDICT>**") if line
            )
            comment_identity_block = (
                "Return your complete review in your final message between "
                "`<<<DISPATCHER_REVIEW>>>` and `<<<END_DISPATCHER_REVIEW>>>`. "
                "The dispatcher publishes it and adds the head marker itself. "
                "Start the review with these lines, and nothing before them "
                "inside the section:\n\n"
                f"```\n{_ro_start}\n```\n\n"
                "Replace `**<VERDICT>**` with your bold verdict token. "
                + (
                    f"{GATE_VERDICT_POSITION_RULE}. " if _header_line else ""
                )
                + "Write no `<!-- review:... -->` marker and never write the "
                "text `review:` followed by a name anywhere in your reply: a "
                "reply containing one is refused. Write the rest of your "
                "review after the verdict line. "
                "Make no GitHub write; return all publication content here. "
                + _NO_NEOTOMA_NOTE
            )
        return (
            f"Invoke the {lens.agent} agent per your appended system prompt.\n\n"
            f"You are a review panelist on PR {t.repository}#{t.number}: "
            f"{t.title}\n{t.html_url}\n\n"
            f"Review ONLY through your `{lens.lens}` lens: {lens.checks}\n"
            + (
                # The security lens is the one lens that MUST NOT defer to the
                # CI baseline. The generic line below tells every other lens
                # that correctness/security is already covered — pointing that
                # at the security lens would instruct it to skip the work it
                # exists to do (ateles#425).
                "The CI baseline is NOT a substitute for this lens: it reviews "
                "the diff, and your mandate is explicitly to look OUTSIDE the "
                "diff for the sinks it did not touch. Do the full adversarial "
                "pass.\n\n"
                if lens.lens == "security"
                else "Do not run a generic full-file review — the Claude GHA "
                "already covers correctness/security as the baseline.\n\n"
            )
            + f"{expectation_block}\n\n"
            f"{comment_identity_block}\n\n"
            f"{blocking_rules}"
            f"{checkoff_block}"
            f"{gate_writeback_block}"
            f"{foundation_block}"
        )

    @staticmethod
    def _vanellus_prompt(
        t: SwarmTrigger,
        parent: int | None,
        lenses: list[str],
        reviews: list[tuple[str, str]] | None = None,
        pending_gates: set[str] | None = None,
        reviewed_head: str | None = None,
        carried: "dict[str, review_carry.Carried] | None" = None,
        checks_green_head: str = "",
        parent_task: str | None = None,
    ) -> str:
        # The captured lens reviews are embedded INLINE below so the aggregator
        # never has to re-fetch them via `gh`. Vanellus runs diff-only
        # (cwd=None) with no git-repo context, so a `gh pr view --comments` read
        # fails with "requires being in a repository context" — which is exactly
        # how aggregations silently stalled (the dispatcher then posts Vanellus's
        # non-verdict "please give me the data" message via its fallback).
        if reviews:
            panel_block = "\n\n".join(
                f"### review:{lens}\n{(text or '').strip()}" for lens, text in reviews
            )
        else:
            panel_block = "(no panel lens reviews captured — GHA baseline only)"
        if carried:
            # Carried sign-offs are named, never inlined as this head's reviews.
            panel_block += (
                "\n\n### CARRIED FORWARD (not re-run at this head)\n"
                + "\n".join(
                    f"- {lens}: `{c.verdict or 'clear'}` at `{c.head}` — the fix "
                    "since then touched none of this lens's areas"
                    for lens, c in sorted(carried.items())
                )
                + "\nThese lenses cleared an earlier head and are not missing; "
                "do not list them as NOT RECEIVED."
            )
        marker_head = _normalise_full_sha(
            reviewed_head if reviewed_head is not None else t.head_sha
        )
        marker = compose_aggregation_marker(marker_head)
        if not marker_head:
            marker = "<!-- vanellus-aggregation commit=<full40hex> -->"
        return (
            "Invoke the vanellus agent per your appended system prompt.\n\n"
            f"Aggregate the review panel for PR {t.repository}#{t.number}: "
            f"{t.title}\n{t.html_url}\n"
            + (
                f"Parent issue: #{parent}. "
                if parent or not parent_task
                else f"Parent issue: none. {verified_parent_task_note(parent_task)} "
                "The missing issue is NOT a blocker: do not record "
                "`block_kind=process` or BLOCKED for it, and do not sign gates "
                "on any issue entity or create one. Every content finding "
                "still blocks exactly as it would otherwise. "
            )
            + f"Panel lenses that reviewed: {', '.join(lenses) or '(none — GHA baseline only)'}.\n\n"
            "The panel lens reviews are provided INLINE below — aggregate them "
            "directly. Do NOT fetch them via gh; you run without a repo checkout "
            "and that read fails. (Optionally read the Claude GHA baseline with "
            f"`gh pr view {t.number} --repo {t.repository} --comments`, but the "
            "inline reviews are authoritative.) Any [BLOCKING] finding ⇒ set the "
            "pr_review gate to changes_requested and route back to Cicada with "
            "a summary comment. All clear ⇒ approve and advance pr_review to "
            "signed_off on the parent issue entity.\n\n"
            "----- PANEL LENS REVIEWS (inline) -----\n"
            f"{panel_block}\n"
            "----- END PANEL LENS REVIEWS -----\n\n"
            + checks_green_note(
                checks_green_head if checks_green_head == marker_head else ""
            )
            + f"{_agent_prompt_instruction('vanellus', 'PR steward')}\n\n"
            "POST YOUR AGGREGATED VERDICT AS A PR COMMENT using the gh CLI "
            f"(`gh pr comment {t.number} --repo {t.repository} --body ...`). "
            f"The comment MUST begin with the line `{marker}`. If the SHA is "
            "not supplied above, fetch the PR's current `headRefOid` and "
            "substitute its full 40-hex value. The HTML marker is the "
            "authoritative freshness field; a prose `Reviewed commit:` line is "
            "optional human redundancy and is ignored by the dispatcher. If "
            "the verdict blocks on findings, add `block_kind=content` inside "
            "the marker; if BLOCKED only because a process gate is unmet, add "
            "`block_kind=process`. "
            "Repeat the full aggregated verdict text in your reply here (the "
            "dispatcher parses it and posts the comment for you if your gh "
            "call fails).\n\n"
            + merge_authorization_clause(
                # A Vanellus aggregation prompt is necessarily pre-receipt:
                # the dispatcher emits the native review only after this skill
                # returns.  Keep merge forbidden here under every flag state;
                # post-receipt auto-merge is dispatcher-owned.
                auto_merge=False, pending_gates=pending_gates
            )
        )

    # ── GitHub helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _verified_parent_task(t: SwarmTrigger) -> str | None:
        """The tracked task this PR was delivered from, read from Apis's own
        delivery ledger (``build_delivery.verified_parent_task``), or None.
        The PR body is never consulted, so editing it cannot make the claim."""
        try:
            return build_delivery.verified_parent_task(
                t.repository, t.number, t.head_ref, t.head_sha
            )
        except Exception as exc:  # noqa: BLE001 — fail closed to no-parent
            log.warning(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: parent-task lookup "
                f"failed ({type(exc).__name__}) — treating as no parent"
            )
            return None

    @staticmethod
    def _parent_issue_number(pr_body: str, repository: str = "") -> int | None:
        """Resolve the PR's parent issue number from its body.

        Accepts GitHub's full closing-keyword set and the non-closing parentage
        forms (`Part of`, `Refs`, `Parent`, `Related to`) — gate inheritance
        needs to know the parent, not whether GitHub will auto-close it
        (ateles#300).

        A cross-repo reference (`owner/repo#N`) resolves ONLY when it names
        `repository`. Every caller feeds this number to a same-repo lookup —
        the Neotoma issue entity, the GitHub comment API — so returning a
        foreign repo's number would silently read the wrong issue's gates.
        When `repository` is unknown (the default), an unqualified `#N` is
        assumed local and a qualified one is skipped, which is the safe
        direction: a missed parent posts a bypass notice, a wrong parent
        inherits gates from an unrelated issue.
        """
        return _label_gate.parent_issue_number(pr_body, repository)

    @staticmethod
    def _parent_issue_numbers(pr_body: str, repository: str = "") -> list[int]:
        """Resolve EVERY parent issue this PR declares, in body order.

        ateles#390. :meth:`_parent_issue_number` returns only the first match,
        which is correct for its two routing call sites (a PR has one primary
        owner) but wrong for gate inheritance: a PR closing two issues inherits
        both issues' gates, so waiving only the first leaves the PR blocked on
        the second while the command reports success.

        Same-repo scoping and the cross-repo filter are identical to the
        singular helper — a foreign ``owner/repo#N`` is skipped rather than
        returned, because every consumer feeds these numbers to a same-repo
        lookup. Duplicates are collapsed, preserving first-mention order.
        """
        numbers: list[int] = []
        for m in _PARENT_LINK.finditer(pr_body or ""):
            qualifier = m.group("repo")
            if qualifier and qualifier.lower() != (repository or "").lower():
                continue
            number = _label_gate.linked_issue_number(m)
            if number is not None and number not in numbers:
                numbers.append(number)
        return numbers

    async def warm_github_app_token(
        self, repositories: list[str], *, timeout_s: float = 10.0
    ) -> bool:
        """Mint the App token for each repository once, bounded by *timeout_s*.

        Awaited at startup, before the daemon accepts work, so the first write
        of a fresh process already carries the App's identity. True when every
        repository resolved a token (or the App is unconfigured, which is
        logged by the keep-warm loop); a timeout or failure is logged and the
        daemon starts anyway, with each entry point awaiting readiness itself.
        """
        if not _app_write_configured():
            return False
        try:
            await asyncio.wait_for(
                self._await_github_app_ready(list(repositories)), timeout=timeout_s
            )
        except asyncio.TimeoutError:
            log.warning(
                f"[{DAEMON_NAME}] App token startup warm-up did not finish in "
                f"{timeout_s:.0f}s; starting anyway, each write path awaits it"
            )
            return False
        return all(
            _app_write_token_cached(repo) is not None for repo in repositories
        )

    async def keep_github_app_token_warm(
        self, repositories: list[str], *, interval_s: float = 300.0
    ) -> None:
        """Mint the App installation token for each repository now, then keep
        it fresh, so `_github_headers` (sync) always finds a token and never
        has to fall back to the PAT. Runs forever; every mint happens off the
        event loop and a failure is logged and retried next interval.
        """
        if not _app_write_configured():
            log.warning(
                f"[{DAEMON_NAME}] the swarm GitHub App is not configured "
                f"({_REVIEWER_APP_ENV_PREFIX}_ID / "
                f"{_REVIEWER_APP_ENV_PREFIX}_PRIVATE_KEY[_PATH]); GitHub REST "
                "calls use the agent PAT, which cannot write to a repository "
                "another account owns (ateles#1381)"
            )
            return
        while True:
            for repository in repositories:
                try:
                    await _ensure_app_write_token(repository)
                except Exception as exc:  # noqa: BLE001 — never kill the daemon
                    log.warning(
                        f"[{DAEMON_NAME}] App token keep-warm for {repository} "
                        f"failed: {exc}"
                    )
            await asyncio.sleep(interval_s)

    async def _await_github_app_ready(self, repositories) -> None:
        """Resolve the App installation token for each repository BEFORE any
        write is attempted, so `_github_headers` serves it from the cache and a
        cold start never sends a write as the PAT while a healthy App is still
        initialising (it falls back only after a mint has actually failed).
        Called at every dispatcher entry point; a no-op once the token is warm.
        """
        for repo in dict.fromkeys(repositories or ()):
            try:
                await _ensure_app_write_token(repo)
            except Exception as exc:  # noqa: BLE001 — resolution must not block the work
                log.warning(
                    f"[{DAEMON_NAME}] App token readiness for {repo} failed: {exc}"
                )

    async def _github_write_token(self, repo: str) -> str:
        """The token a dispatcher write to *repo* will carry: the App
        installation's (awaited off the event loop), else the per-repo PAT.
        "" when the dispatcher has no usable write credential. The same
        `_resolve_github_write_token` that `_github_headers` applies, so a guard
        built on this never passes for a credential the headers then drop.
        """
        return _resolve_github_write_token(repo, await _ensure_app_write_token(repo))

    def _log_write_skipped(self, what: str, repo: str, detail: str = "") -> None:
        log.warning(
            f"[{DAEMON_NAME}] {what} skipped for {detail or repo}: no usable "
            "GitHub write credential (the swarm GitHub App is unconfigured or "
            "its token could not be minted, and no agent PAT is set)"
        )

    async def _require_github_write_credential(
        self, repo: str, what: str, *, quiet: bool = False, detail: str = ""
    ) -> bool:
        """True when ANY write credential is usable for *repo*: the App
        installation (preferred) or a PAT. Resolving the App token here also
        guarantees `_github_headers(repo)` serves it from the cache for the
        rest of the call. A write skipped for lack of a credential is logged at
        WARNING with its reason, unless the caller already logs its own
        (`quiet`).
        """
        if await self._github_write_token(repo):
            return True
        if not quiet:
            self._log_write_skipped(what, repo, detail)
        return False

    async def _own_github_logins(
        self, client: httpx.AsyncClient, repository: str
    ) -> set[str]:
        """The logins the dispatcher's own comments carry, casefolded.

        With the App installation token that is ``<slug>[bot]`` (``GET /user``
        answers 403 to an installation token, so it is not asked) PLUS the
        agent PAT's account, best effort: markers and notices written before
        the switch to the App are still the dispatcher's own, and a reader that
        only knew the bot would post them a second time. With the PAT alone it
        is the login the token resolves to, read live. Raises when no login is
        readable; callers post nothing in that case.
        """
        logins: set[str] = set()
        await _ensure_app_write_token(repository)
        using_app = _app_write_token_cached(repository) is not None
        if using_app:
            logins.add(await asyncio.to_thread(_app_bot_login_blocking))
        pat = _token_for_repo(repository)
        if pat or not using_app:
            try:
                me = await client.get(
                    "https://api.github.com/user",
                    headers=(
                        {
                            "Accept": "application/vnd.github+json",
                            "Authorization": f"Bearer {pat}",
                        }
                        if using_app
                        else self._github_headers(repository)
                    ),
                )
                me.raise_for_status()
                login = str((me.json() or {}).get("login") or "").casefold()
                if login:
                    logins.add(login)
            except Exception:  # noqa: BLE001 — the bot login alone is enough
                if not using_app:
                    raise
        return logins

    def _github_headers(self, repo: str = "") -> dict[str, str]:
        """Return GitHub API request headers for *repo* (ateles#1381, #95).

        When `repo` is supplied and the swarm GitHub App is configured, the
        header carries the App's installation token (served from a cache, never
        minted on the event loop; see `_app_write_token_for_sync`). A fine-grained
        PAT cannot write to a repository another account owns, so the PAT is the
        fallback only when the App is unconfigured or minting fails (logged at
        WARNING). The per-repo PAT is `_token_for_repo`; the instance-level
        `config.github_token` is used only when no repo is given, and is NOT a
        fallback for a repo-scoped write (the guards share
        `_resolve_github_write_token`, so they agree).
        """
        if repo:
            token = _resolve_github_write_token(repo, _app_write_token_for_sync(repo))
        else:
            token = self.config.github_token
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def _github_write(
        self, client: httpx.AsyncClient, method: str, url: str, repo: str, **kwargs
    ):
        """Send one repo-scoped GitHub write; on a 401 from a cached App token,
        drop that token and retry ONCE with a fresh one.

        GitHub can invalidate an installation token before its `expires_at` (a
        permission change, a key rotation, an uninstall). The cache cannot know,
        so without this every write for the repo would keep failing 401 until
        the token aged out. On a 401 answered to the App token this sent: forget
        it (here and in the mint library), mint a new one off the event loop (or
        fall to the PAT per `_resolve_github_write_token`), and resend once. A
        retry that would carry the same credential is not sent, and a second
        401 is returned to the caller as is. A PAT's 401 is never retried.

        Covers only the call sites that route through here; see the dispatcher's
        other `client.post/patch/put/delete` calls, which still treat a 401 as a
        plain failure.
        """
        send = getattr(client, method)
        first = self._github_headers(repo)
        sent = (first.get("Authorization") or "").removeprefix("Bearer ")
        resp = await send(url, headers=first, **kwargs)
        if getattr(resp, "status_code", None) != 401 or not repo or not sent:
            return resp
        if sent == _token_for_repo(repo):
            return resp  # the PAT was refused: a fresh App mint would not help
        _drop_app_write_token(repo, sent)
        await _ensure_app_write_token(repo)
        headers = self._github_headers(repo)
        renewed = (headers.get("Authorization") or "").removeprefix("Bearer ")
        if not renewed or renewed == sent:
            return resp  # nothing new to send; never resend bare
        log.warning(
            f"[{DAEMON_NAME}] {repo}: GitHub answered 401 to the cached App "
            "installation token; dropped it and retrying once with a fresh "
            "credential"
        )
        return await send(url, headers=headers, **kwargs)

    async def _path_required_lenses(self, t: SwarmTrigger) -> frozenset[str]:
        """Every lens the panel-gated approval tool will require for this PR at
        this head (`approve_pr_as_app.py --panel path`): the path decision's
        lenses AND, on a full-panel decision, the tool's diff-derived floor
        (`legal` for a `LICENSE` or `package.json` change, a pre-registered
        contributor's lens).

        Read and decided by the tool's own code: `review_scope.fetch_scope` and
        `review_scope.path_panel_for_pr` for the path decision (the scope file
        from the PR's BASE branch, every changed path with renames counting both
        sides), `review_scope.fetch_pr_files` and
        `review_panel.fetch_gate_contributors` for the floor's inputs, and
        `review_panel.approval_required_lenses` for the set, at this daemon's
        `panel_max` (the tool's `APIS_PANEL_MAX`). A missing, unreadable or
        malformed scope file is the full panel; an unreadable PR, file list or
        parent issue, or any error here, is every lens the tool could require
        (`review_panel.every_requirable_lens`), never a smaller set; one log
        line names the reason. Seated by `select_panel` alongside its own
        picks, never capped away, and read by finished detection and the
        missing-lens sweep, so Apis never finishes a panel whose approval the
        tool must refuse for a lens that was never seated.
        """
        ref = f"{t.repository}#{t.number}"
        try:
            pr_data = await self._fetch_pr(t.repository, t.number)
            if not isinstance(pr_data, dict):
                raise RuntimeError("the PR could not be read")
            headers = self._github_headers(t.repository)
            api_base = "https://api.github.com"
            base_ref = str((pr_data.get("base") or {}).get("ref") or "")
            async with httpx.AsyncClient(timeout=30) as client:
                load = await review_scope.fetch_scope(
                    client, api_base=api_base,
                    repo=t.repository, base_ref=base_ref, headers=headers,
                )
                decision = await review_scope.path_panel_for_pr(
                    client, api_base=api_base,
                    repo=t.repository, pr=t.number, pr_data=pr_data,
                    headers=headers, load=load,
                )
                changed_files: list[str] = []
                contributors: set[str] = set()
                if decision.full:
                    # The tool's floor inputs, read the way the tool reads
                    # them; a failed read raises into the fail-closed branch.
                    changed_files, _rows = await review_scope.fetch_pr_files(
                        client, api_base=api_base, repo=t.repository,
                        pr=t.number, headers=headers,
                    )
                    parent = self._parent_issue_number(
                        str(pr_data.get("body") or ""), t.repository
                    )
                    if parent is not None:
                        contributors = await review_panel.fetch_gate_contributors(
                            client, api_base=api_base, repo=t.repository,
                            issue_number=parent, headers=headers,
                        )
            lenses = review_panel.approval_required_lenses(
                decision,
                gate_contributors=contributors,
                changed_files=changed_files,
                max_panel=self.config.panel_max,
            )
        except Exception as exc:  # noqa: BLE001 — unknown: every requirable lens
            lenses = review_panel.every_requirable_lens()
            log.warning(
                f"[{DAEMON_NAME}] {ref}: required panel unreadable "
                f"({type(exc).__name__}: {exc}) — seating every lens the "
                f"approval tool could require {sorted(lenses)}"
            )
            return lenses
        if load.scope is None:
            log.warning(
                f"[{DAEMON_NAME}] {ref}: scope file unusable ({load.error}) — "
                f"seating the full panel {sorted(lenses)}"
            )
        else:
            log.info(
                f"[{DAEMON_NAME}] {ref}: approval tool requires {sorted(lenses)}. "
                f"{decision.reason}"
            )
        return lenses

    async def _changed_files(self, t: SwarmTrigger) -> list[str]:
        url = (
            f"https://api.github.com/repos/{t.repository}/pulls/"
            f"{t.number}/files?per_page=100"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(url, headers=self._github_headers(t.repository))
                resp.raise_for_status()
                return [f["filename"] for f in resp.json()]
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] changed-files fetch failed for "
                f"{t.repository}#{t.number}: {exc} — panel falls back to "
                "always-on lenses"
            )
            return []

    async def _standing_blocking_lenses(
        self, trigger: SwarmTrigger, review_body: str
    ) -> set[str]:
        """Lenses with a standing blocking finding, for repair classification.

        Two sources, unioned: the lens comments at the PR's current head (the
        authoritative attribution, the same read `_route_blocking_findings`
        falls back to), and the outstanding review body's own text, which may
        be a formal aggregate carrying no lens marker. The body check is
        deliberately coarse and fails toward `top`: see
        `security_named_in_review_text`.
        """
        lenses: set[str] = set()
        head = _normalise_full_sha(trigger.head_sha or "")
        if head:
            lenses |= set(
                await self._blocking_findings_from_reviewed_head_comments(
                    trigger, head
                )
            )
        if security_named_in_review_text(review_body):
            lenses.add("security")
        return lenses

    async def _new_blocking_finding(self, trigger: SwarmTrigger) -> bool:
        """Did the last review round raise a blocking finding no earlier round
        had? Unreadable comments answer True (fail-closed: unknown escalates)."""
        try:
            head = await self._review_head(trigger)
            async with httpx.AsyncClient(timeout=30) as client:
                comments = await self._lens_scoped_comments(
                    trigger.repository, trigger.number, client
                )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] new-finding scan failed for "
                f"{trigger.repository}#{trigger.number}: {exc} — tiering treats "
                "it as a new blocking finding and escalates"
            )
            return True
        return has_new_blocking_finding(comments, current_head=head)

    async def _review_head(self, trigger: SwarmTrigger) -> str:
        """The full head SHA being reviewed, "" when it cannot be established
        (the trigger's own SHA first, then a live read)."""
        head = _normalise_full_sha(trigger.head_sha or "")
        if head:
            return head
        return _normalise_full_sha(await self._pr_head_sha(trigger) or "")

    async def _review_delta(
        self, trigger: SwarmTrigger
    ) -> review_delta.Delta | None:
        """The PR's OWN change since the last reviewed head, or None.

        None means "measure the whole diff": there is no earlier reviewed head,
        or the delta could not be read. It is the caller's fail-up path, so
        every failure here returns None rather than a smaller number.

        The delta is the interdiff of the PR's diff at the last reviewed head
        and at the current head, each taken against its own merge-base with the
        base branch (three-dot compares), so what a merge of the base branch
        brought in cancels and is never measured (see `review_delta`).
        """
        try:
            head = await self._review_head(trigger)
            if not head:
                return None
            async with httpx.AsyncClient(timeout=30) as client:
                comments = await self._lens_scoped_comments(
                    trigger.repository, trigger.number, client
                )
                previous = last_reviewed_head(comments, exclude_head=head)
                if not previous:
                    return None
                base_ref = trigger.base_ref
                if not base_ref:
                    resp = await client.get(
                        f"https://api.github.com/repos/{trigger.repository}/pulls/"
                        f"{trigger.number}",
                        headers=self._github_headers(trigger.repository),
                    )
                    resp.raise_for_status()
                    base_ref = str((resp.json().get("base") or {}).get("ref") or "")
                if not base_ref:
                    return None
                return await review_carry.fetch_interdiff(
                    client,
                    repo=trigger.repository,
                    base_ref=base_ref,
                    old_head=previous,
                    new_head=head,
                    headers=self._github_headers(trigger.repository),
                )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] delta read failed for "
                f"{trigger.repository}#{trigger.number}: {exc} — tiering "
                "measures the whole diff instead"
            )
            return None

    async def _carry_inputs(
        self,
        client: httpx.AsyncClient,
        trigger: SwarmTrigger,
        comments: list[dict],
        names: list[str],
        review_head: str,
    ) -> tuple[
        dict[str, list[review_carry.LensRecord]],
        dict[str, review_delta.Delta | None],
        review_scope.ScopeLoad,
    ]:
        """What the approval gate's carry decision reads, read the way it reads
        it: lens records, the interdiff from each candidate head, and the repo's
        review scope from the PR's BASE branch (`review_scope.fetch_scope`)."""
        records = lens_records(comments)
        heads = review_carry.candidate_heads(names, records, review_head)
        base_ref = trigger.base_ref
        if not base_ref:
            resp = await client.get(
                f"https://api.github.com/repos/{trigger.repository}/pulls/"
                f"{trigger.number}",
                headers=self._github_headers(trigger.repository),
            )
            resp.raise_for_status()
            base_ref = str((resp.json().get("base") or {}).get("ref") or "")
        deltas = {
            head: await review_carry.fetch_interdiff(
                client,
                repo=trigger.repository,
                base_ref=base_ref,
                old_head=head,
                new_head=review_head,
                headers=self._github_headers(trigger.repository),
            )
            for head in heads
        }
        load = await review_scope.fetch_scope(
            client,
            api_base="https://api.github.com",
            repo=trigger.repository,
            base_ref=base_ref,
            headers=self._github_headers(trigger.repository),
        )
        return records, deltas, load

    async def _rereview_selection(
        self,
        trigger: SwarmTrigger,
        panel: list[Lens],
        review_head: str,
        *,
        forced: set[str],
    ) -> review_carry.RerunSelection | None:
        """Which panel lenses this round must re-run, or None for the full panel.

        None on round 1 (no earlier verdict exists) and on ANY failure: the
        narrowing only ever removes work when it can prove the removal. The
        decision is the approval gate's own carry rule with the same scope
        (`review_carry.select_rerun_for_load`), so a lens is never carried here
        that the gate would refuse to carry; an unreadable scope re-runs it.
        """
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                comments = await self._lens_scoped_comments(
                    trigger.repository, trigger.number, client
                )
                names = [item.lens for item in panel]
                if not review_carry.candidate_heads(
                    names, lens_records(comments), review_head
                ):
                    return None
                records, deltas, load = await self._carry_inputs(
                    client, trigger, comments, names, review_head
                )
            return review_carry.select_rerun_for_load(
                names, records, review_head, deltas, load=load, forced=forced
            )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: narrow "
                f"re-review selection failed ({exc}) — running the full panel"
            )
            return None

    async def _stranded_carry_lenses(
        self,
        trigger: SwarmTrigger,
        comments: list[dict],
        head: str,
        required: set[str] | frozenset[str],
    ) -> list[str] | None:
        """Required lenses with no verdict at *head* whose earlier verdict the
        approval gate will not carry (`review_carry.stranded_lenses`), or None
        when the inputs could not be read (the caller leaves the PR alone)."""
        if not review_carry.awaiting_carry(required, lens_records(comments), head):
            return []
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                records, deltas, load = await self._carry_inputs(
                    client, trigger, comments, sorted(required), head
                )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: carry "
                f"check unreadable ({exc}) — leaving it alone"
            )
            return None
        return review_carry.stranded_lenses(
            required, records, head, deltas, load=load
        )

    async def _post_carry_note(
        self,
        trigger: SwarmTrigger,
        selection: review_carry.RerunSelection,
        review_head: str,
    ) -> None:
        """Say on the PR which lenses were carried and which re-ran. Best-effort."""
        rows = "\n".join(
            f"- **{lens}**: `{c.verdict or 'clear'}` at `{c.head}`"
            + (f" — {c.url}" if c.url else "")
            for lens, c in sorted(selection.carried.items())
        )
        rerun_rows = "\n".join(
            f"- **{lens}**: {selection.reasons.get(lens, 're-run')}"
            for lens in sorted(selection.rerun)
        )
        body = (
            f"Re-review of `{review_head[:7]}` is narrowed.\n\nRe-running:\n"
            f"{rerun_rows or '- none'}\n\nCarried forward, because they cleared "
            "an earlier head and the fix since then touched none of their "
            f"areas:\n{rows}"
        )
        if not await self._require_github_write_credential(
            trigger.repository, "carry note",
            detail=f"{trigger.repository}#{trigger.number}",
        ):
            return
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.post(
                    f"https://api.github.com/repos/{trigger.repository}/issues/"
                    f"{trigger.number}/comments",
                    json={"body": body},
                    headers=self._github_headers(trigger.repository),
                )
                resp.raise_for_status()
        except Exception as exc:
            log.warning(f"[{DAEMON_NAME}] carry note not posted: {exc}")

    @staticmethod
    def _lens_agent_prompt(agent: str) -> str:
        """The agent's own SKILL.md (its prompt), "" when unreadable."""
        path = ATELES_REPO / ".claude" / "skills" / agent / "SKILL.md"
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def _combined_prompt(
        self,
        t: SwarmTrigger,
        lenses: list[Lens],
        expectations: dict[str, str],
        head: str,
        parent: int | None = None,
        changed_files: list[str] | None = None,
        read_only: bool = False,
        checks_green_head: str = "",
    ) -> str:
        """One prompt that has the pm, qa and ux lenses review together.

        Each lens keeps its full duties: its own agent prompt, and the same
        expectation block, evidence bar, expectation check-off, gate verdict
        format and foundation reading list (with the pm design-basis check) that
        `_panelist_prompt` gives it, built by the same helper. Each lens's reply
        is its own delimiter block that opens with its OWN header and verdict
        line, so the gate's reader parses it unchanged."""
        sections = []
        readings = reading_block(list(changed_files or []))
        reading_given = False
        for lens in lenses:
            (
                expectation_block,
                blocking_rules,
                checkoff_block,
                gate_block,
                foundation_block,
            ) = self._lens_duty_blocks(
                t, lens, expectations.get(lens.agent, ""), parent, False,
                changed_files, read_only,
            )
            if readings and readings in foundation_block:
                # The reading list is the same for every lens: state it once
                # (it is large) and point the other lenses at it.
                if reading_given:
                    foundation_block = foundation_block.replace(
                        readings,
                        "The design foundation reading list given for the first "
                        "lens above applies to this lens too.",
                    )
                reading_given = True
            header = attribution_header(lens.agent, f"{lens.lens} lens panelist")
            # The run is launched as the first lens's agent, so its own prompt is
            # already the system prompt: inlining it again would double ~20 KB.
            own_prompt = (
                f"This lens's own agent prompt is your system prompt ({lens.agent}).\n\n"
                if lens is lenses[0]
                else "This lens's own agent prompt:\n"
                f"<<<AGENT_PROMPT {lens.agent}\n{self._lens_agent_prompt(lens.agent)}"
                "\nAGENT_PROMPT>>>\n\n"
            )
            if read_only:
                # Role definitions can contain their own publication duties.
                # Do not carry those into a read-class job; the lens criteria
                # and all review duties are supplied explicitly below.
                own_prompt = (
                    f"Apply the `{lens.lens}` lens criteria below. Return all "
                    "publication content in this lens's final block.\n\n"
                )
            # Return-only: the lens's review is one delimited section inside
            # its block, so `unwrap_returned_review` judges each block exactly
            # as it judges a single return-only lens's reply.
            shape = (
                f"{review_carry.combined_delimiter(lens.lens)}\n"
                f"{DISPATCHER_REVIEW_BEGIN}\n{header}\n**<VERDICT>**\n"
                f"<findings for the {lens.lens} lens only>\n"
                f"{DISPATCHER_REVIEW_END}\n"
                + (
                    "<this lens's expectation update section, if asked for above>\n"
                    if checkoff_block
                    else ""
                )
                if read_only
                else f"{review_carry.combined_delimiter(lens.lens)}\n{header}\n"
                "**<VERDICT>**\n"
                f"<findings for the {lens.lens} lens only>\n"
            )
            sections.append(
                f"######## LENS `{lens.lens}` (agent `{lens.agent}`) ########\n"
                f"{own_prompt}"
                f"Review ONLY through your `{lens.lens}` lens: {lens.checks}\n"
                f"{expectation_block}\n\n{blocking_rules}"
                f"{checkoff_block}{gate_block}{foundation_block}\n\n"
                "Your block, exactly in this shape:\n"
                f"{shape}"
                + (
                    "State in your findings that this lens ran diff-only in the "
                    "combined pass (no checkout, nothing executed).\n"
                    if lens.lens == "qa"
                    else ""
                )
            )
        return (
            f"Review PR {t.repository}#{t.number} ({t.title}) at head `{head}` "
            "as the following lenses IN ONE PASS. You run diff-only: read the PR "
            "diff. Do not post PR comments yourself: the dispatcher posts each "
            "block as that lens's own comment. "
            + (
                "Make no GitHub write. Return any expectation checklist "
                "updates in the delimited sections requested below; the "
                "dispatcher publishes them. " + _NO_NEOTOMA_NOTE + "\n\n"
                if read_only
                else "Editing your pre-registered expectation checklist on the "
                "parent issue, where a lens below asks for it, is the only "
                "write you make.\n\n"
            )
            + checks_green_note(checks_green_head if checks_green_head == head else "")
            + (
                "Return ONE reply made of one block per lens, in this order. Each "
                "block starts with its own delimiter line, then "
                f"`{DISPATCHER_REVIEW_BEGIN}`, then that lens's header line "
                "EXACTLY as shown, then its verdict line (replace `**<VERDICT>**` "
                "with your bold verdict token), then its findings, then "
                f"`{DISPATCHER_REVIEW_END}`. Never write one lens's header or "
                "verdict inside another lens's block, do not quote a verdict line "
                "anywhere, and add no artifact or attribution line of your own "
                "after the last block. The dispatcher publishes each lens's review "
                "and adds its head marker itself. Write no `<!-- review:... -->` "
                "marker and, outside the block delimiter lines, never write the "
                "text `review:` followed by a name: a block containing one is "
                "refused. A review whose second line is not its own verdict is "
                f"read as not passing. {GATE_VERDICT_POSITION_RULE}.\n\n"
                if read_only
                else "Return ONE reply made of one block per lens, in this order. Each "
                "block starts with its own delimiter line, then that lens's header "
                "line EXACTLY as shown, then its verdict line (replace `**<VERDICT>**` "
                "with your bold verdict token), then its findings. Never write one "
                "lens's header or verdict inside another lens's block, do not quote "
                "a verdict line anywhere, and add no artifact or attribution line of "
                "your own after the last block. The dispatcher posts each block "
                "under its head marker ("
                + ", ".join(
                    f"`{compose_lens_review_marker(lens.lens, head)}`" for lens in lenses
                )
                + "); do not write a marker yourself. A block whose second line is "
                f"not its own verdict is read as not passing. {GATE_VERDICT_POSITION_RULE}.\n\n"
            )
            + "\n".join(sections)
        )

    async def _run_combined_pass(
        self,
        trigger: SwarmTrigger,
        panel: list[Lens],
        expectations: dict[str, str],
        parent: int | None,
        review_head: str,
        changed_files: list[str] | None = None,
        *,
        pending_gates: set[str],
        live_gates,
        signals,
        checks_green_head: str = "",
    ) -> CombinedPassResults:
        """Review the panel's pm/qa/ux lenses in one mid-tier dispatch.

        Returns a synthesized result per lens whose block the gate's own reader
        accepts (its header names that lens's agent, its verdict is readable),
        already posted as that lens's own head-marked comment. Anything less —
        fewer than two combinable lenses, a failed run, an unreadable or
        missing block — leaves that lens out, and it runs alone as before.

        When the first lens's class is opted in to Fly the pass runs
        return-only, as a single lens does: the class picks the runner, each
        block must be exactly one well-formed review section
        (`unwrap_returned_review`), and the result names those lenses and their
        expectation updates for the panel loop to publish.

        A lens whose agent is blocked on Fly is never reviewed inside another
        agent's Fly job: it is left out of the pass and returned as not run, so
        the panel loop does not run it anywhere either."""
        combinable = [item for item in panel if item.lens in review_carry.COMBINED_LENSES]
        if len(combinable) < 2:
            return CombinedPassResults()
        held: dict[str, SkillResult] = {}
        try:
            if _lens_return_only_on_fly(combinable[0]):  # the pass is Fly-bound
                held = _held_by_role_block(combinable)
                combinable = [item for item in combinable if item.lens not in held]
                if len(combinable) < 2:
                    return CombinedPassResults(held)
            first = combinable[0]
            if not all(self._lens_agent_prompt(item.agent) for item in combinable):
                # A lens whose own prompt cannot be loaded cannot be reviewed
                # in a pass that promises its full duties: run them one by one.
                return CombinedPassResults(held)
            # The run is launched as `first` under its class, so this is the
            # same decision the runner makes for it.
            return_only = _lens_return_only_on_fly(first)
            # Return-only: the class decides the runner. Otherwise the local
            # prompt has the lens post its own comments, so it stays on the Mac.
            runner_kwargs = {} if return_only else {"runner": "local"}
            result = await run_skill(
                first.agent,
                self._combined_prompt(
                    trigger, combinable, expectations, review_head, parent,
                    changed_files, read_only=return_only,
                    checks_green_head=checks_green_head,
                ),
                github_token=_token_for_agent_on_repo(first.agent, trigger.repository),
                include_github_contract=True,
                notifier=self.notifier,
                preferred_provider=resolve_lens_provider(
                    first, available_providers=await usable_providers_async()
                ),
                owns_pending_gate=any(
                    gate_owner_tool_deny(
                        item.gate, live_gates, reported_pending=item.lens in pending_gates
                    )
                    for item in combinable
                ),
                seated_reviewer=True,
                # Read-only on Fly: a lens reviews and never delivers.
                github_read_only=True,
                **runner_kwargs,
                repository=trigger.repository,
                action_class=model_tiering.lens_review_class(first.lens),
                escalation_signals=signals,
                task_free=True,  # an issue/PR dispatch, not a Neotoma task
            )
            if not result.ok:
                return CombinedPassResults(held)
            lens_names = [item.lens for item in combinable]
            if return_only:
                # Return-only combined replies are validated exactly as
                # received; nothing is removed before validation. Text outside
                # every block must be whitespace, or no lens of the pass is
                # accepted and each runs alone.
                blocks, leading = review_carry.split_combined_reply_raw(
                    result.stdout, lens_names
                )
                if leading.strip():
                    log.warning(
                        f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: "
                        "combined return-only reply has text outside its lens "
                        "blocks — lenses run one by one"
                    )
                    return CombinedPassResults(held)
            else:
                blocks = review_carry.split_combined_reply(result.stdout, lens_names)
            accepted: dict[str, SkillResult] = {}
            updates: dict[str, str] = {}
            for item in combinable:
                block = blocks.get(item.lens)
                if block is None:
                    continue
                if return_only:
                    unwrapped, update = unwrap_returned_review(
                        dataclasses.replace(result, stdout=block),
                        item.agent, item.lens, review_head,
                    )
                    if not unwrapped.ok or lens_own_verdict(
                        unwrapped.stdout, lens_agent=item.agent
                    ) is None:
                        continue  # never posted, signed or persisted: runs alone
                    accepted[item.lens] = unwrapped
                    if update:
                        updates[item.lens] = update
                    continue
                if lens_own_verdict(block, lens_agent=item.agent) is None:
                    continue
                accepted[item.lens] = dataclasses.replace(result, stdout=block)
            remote_agents = (
                {item.lens: item.agent for item in combinable if item.lens in accepted}
                if return_only
                else {}
            )
            posted = await self._post_combined_comments(
                trigger, accepted, review_head, remote_agents=remote_agents
            )
            kept = {lens: res for lens, res in accepted.items() if lens in posted}
            return CombinedPassResults(
                {**kept, **held},
                remote_lenses=set(kept) if return_only else (),
                expectation_updates={
                    lens: text for lens, text in updates.items() if lens in kept
                },
            )
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {trigger.repository}#{trigger.number}: combined "
                f"pm/qa/ux pass failed ({exc}) — lenses run one by one"
            )
            return CombinedPassResults(held)

    async def _reviewer_text_answer(
        self, t: SwarmTrigger, what: str
    ) -> "_private_review.Answer":
        """Read the private-review answer for *t*'s PR, off the loop, and log
        when it withholds reviewer text from *what*. Each call is a fresh
        read; a caller gating a write calls it at that write."""
        answer = await asyncio.to_thread(reviewer_text_answer, t.repository, t.number)
        if not answer.may_post_reviewer_text:
            log.warning(
                f"[{DAEMON_NAME}] {what} on {t.repository}#{t.number}: "
                f"private review {answer.status} ({answer.reason}) — no "
                "reviewer text published"
            )
        return answer

    async def _publish_reviewer_text(
        self,
        t: SwarmTrigger,
        what: str,
        build_body: Callable[[], str | None],
        send: Callable[[str], Awaitable[Any]],
    ) -> bool:
        """One write of reviewer text, decided at the moment of the write.

        Re-reads the private-review decision immediately before *send*, then
        builds the body only after a PUBLIC answer, so no body carrying
        reviewer text is prepared on a stale answer. Anything but PUBLIC
        (PRIVATE, UNKNOWN, a lookup that raised) sends nothing and returns
        False. A body of None sends nothing. Exceptions from *send* propagate
        to the caller, as a direct POST's would."""
        answer = await self._reviewer_text_answer(t, what)
        if not answer.may_post_reviewer_text:
            return False
        body = build_body()
        if body is None:
            return False
        await send(body)
        return True

    async def _post_combined_comments(
        self,
        trigger: SwarmTrigger,
        accepted: dict[str, SkillResult],
        review_head: str,
        *,
        remote_agents: dict[str, str] | None = None,
    ) -> set[str]:
        """Post each accepted lens's own verdict comment; the lenses posted.

        ``remote_agents`` (lens -> agent) names the lenses that ran
        return-only. Each is posted exactly as a single return-only lens is:
        `verified_remote_comment`'s shape, as the lens's own App when it has
        one (`_post_remote_lens_verdict`), and not at all when the final
        comment would be read differently."""
        remote = remote_agents or {}
        posted: set[str] = set()
        combined_by = next(iter(accepted.values())).skill if accepted else ""
        if not accepted or not review_head:
            return posted
        answer = await self._reviewer_text_answer(trigger, "combined-pass comments")
        if not answer.may_post_reviewer_text:
            return posted
        url = (
            f"https://api.github.com/repos/{trigger.repository}/issues/"
            f"{trigger.number}/comments"
        )
        if not await self._require_github_write_credential(
            trigger.repository, "combined-pass comments",
            detail=f"{trigger.repository}#{trigger.number}",
        ):
            return posted
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                async def send(body: str) -> None:
                    resp = await client.post(
                        url, json={"body": body},
                        headers=self._github_headers(trigger.repository),
                    )
                    resp.raise_for_status()

                for lens, res in accepted.items():
                    if lens in remote:
                        if _github_app_token.lens_has_own_app(lens):
                            if await self._post_remote_lens_verdict(
                                client, url, trigger, lens, remote[lens],
                                res.stdout, review_head,
                            ):
                                posted.add(lens)
                            continue

                        def remote_body(lens=lens, res=res) -> str | None:
                            built = verified_remote_comment(
                                lens, remote[lens], res.stdout, review_head
                            )
                            if built is None:
                                log.error(
                                    f"[{DAEMON_NAME}] review:{lens} final comment would "
                                    f"be read differently on {trigger.repository}"
                                    f"#{trigger.number}: not posted"
                                )
                            return built

                        if await self._publish_reviewer_text(
                            trigger, f"review:{lens} comment", remote_body, send
                        ):
                            posted.add(lens)
                        continue

                    def combined_body(lens=lens, res=res) -> str:
                        return review_carry.compose_combined_comment(
                            res.stdout,
                            compose_lens_review_marker(lens, review_head),
                            provenance=review_carry.combined_provenance(
                                lens, [k for k in accepted], combined_by
                            ),
                        )

                    if await self._publish_reviewer_text(
                        trigger, f"review:{lens} comment", combined_body, send
                    ):
                        posted.add(lens)
        except Exception as exc:
            log.warning(f"[{DAEMON_NAME}] combined-pass comment post failed: {exc}")
        return posted

    async def _diff_lines_changed(self, t: SwarmTrigger) -> int | None:
        """Added + deleted lines of the PR, or None when GitHub could not say.

        None is a distinct state from 0: `_tier_signals` turns it into
        `diff_unreadable`, which escalates, so an API failure can never tier a
        possibly-large diff down.
        """
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    f"https://api.github.com/repos/{t.repository}/pulls/{t.number}",
                    headers=self._github_headers(t.repository),
                )
                resp.raise_for_status()
                body = resp.json()
                return int(body["additions"]) + int(body["deletions"])
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] diff-size fetch failed for "
                f"{t.repository}#{t.number}: {exc} — tiering treats the diff "
                "as unmeasured and escalates"
            )
            return None

    async def _tier_signals(
        self,
        trigger: SwarmTrigger,
        *,
        review_round: int = 1,
        prior_blocking_finding: bool = False,
        prior_attempt_failed: bool = False,
        changed_files: list[str] | None = None,
        measure_diff: bool = True,
        delta: review_delta.Delta | None = None,
    ) -> model_tiering.EscalationSignals:
        """Escalation signals for one PR dispatch (operator ruling 2026-09-29).

        Only facts the dispatcher can measure: diff size, security-sensitive
        paths, the round, a prior blocking finding, a failed prior attempt.
        `measure_diff=False` is for dispatches whose work does not read the
        diff (Lanius's gate bookkeeping); it skips the two GitHub reads rather
        than reporting an unmeasured diff as unreadable.

        `delta` is a re-review round's own change since the last reviewed head
        (`_review_delta`). When given, IT is what size and security paths are
        judged on: the round reviews the delta, not the PR. Absent, the whole
        PR is measured, so round 1 and every unreadable delta keep the whole
        diff. `changed_files` is the whole-PR list and is never substituted
        for a delta.
        """
        files: tuple[str, ...] = ()
        lines = 0
        unreadable = False
        if measure_diff and delta is not None:
            files = delta.files
            lines = delta.lines
        elif measure_diff:
            fetched = (
                changed_files
                if changed_files is not None
                else await self._changed_files(trigger)
            )
            files = tuple(fetched)
            measured = await self._diff_lines_changed(trigger)
            # `_changed_files` returns [] on a failed fetch, which is
            # indistinguishable from an empty PR; a real PR always changes a
            # file, so an empty list means "could not read".
            unreadable = measured is None or not files
            lines = measured or 0
        return model_tiering.EscalationSignals(
            changed_files=files,
            diff_lines_changed=lines,
            prior_blocking_finding=prior_blocking_finding,
            review_round=review_round,
            prior_attempt_failed=prior_attempt_failed,
            diff_unreadable=unreadable,
        )

    async def _review_signals(
        self,
        trigger: SwarmTrigger,
        *,
        changed_files: list[str] | None = None,
        measure_diff: bool = True,
        detect_new_finding: bool = True,
    ) -> model_tiering.EscalationSignals:
        """Signals for a REVIEW of this PR: a repeated round, or a blocking
        finding an earlier round already raised, raise the tier for a class
        that is not round-tolerant (`small_rereview_rounds_run_mid` exempts
        pm/qa/ux). The fix-round marker is the dispatcher's own record of both.

        A NEW blocking finding is read from the PR's lens comments, and only
        when a repeat round exists (round 1 has nothing to be new against).
        Size and security paths of a repeat round come from its delta since
        the last reviewed head, not the whole PR (`_review_delta`).
        """
        prior_fix_rounds = await self._fix_round_count(trigger)
        new_finding = (
            detect_new_finding
            and prior_fix_rounds > 0
            and await self._new_blocking_finding(trigger)
        )
        # A re-round (round >= 2) is judged on its own delta since the last
        # reviewed head; round 1, and any delta that cannot be read, on the
        # whole diff.
        delta = (
            await self._review_delta(trigger)
            if measure_diff and prior_fix_rounds > 0
            else None
        )
        signals = await self._tier_signals(
            trigger,
            review_round=prior_fix_rounds + 1,
            prior_blocking_finding=prior_fix_rounds > 0,
            changed_files=changed_files,
            measure_diff=measure_diff,
            delta=delta,
        )
        return dataclasses.replace(signals, new_blocking_finding=bool(new_finding))

    async def _preregistered_expectations(
        self, repository: str, issue_number: int
    ) -> dict[str, str]:
        """
        Recover which agents pre-registered review expectations on the parent
        issue, from the `review_expectation (<lens>)` marker comments the
        pre-registration pass posts. Returns {agent_name: expectation_text}.
        """
        url = (
            f"https://api.github.com/repos/{repository}/issues/"
            f"{issue_number}/comments?per_page=100"
        )
        marker = re.compile(
            rf"\*\*{EXPECTATION_MARKER} \((?P<lens>[\w-]+)\)\*\* — what "
            r"(?P<agent>\w+) will verify",
            re.I,
        )
        out: dict[str, str] = {}
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(url, headers=self._github_headers(repository))
                resp.raise_for_status()
                for comment in resp.json():
                    m = marker.search(comment.get("body", ""))
                    if m:
                        out[m.group("agent").lower()] = comment.get("body", "")
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] expectation fetch failed for "
                f"{repository}#{issue_number}: {exc} — panelists review "
                "against standing lens criteria"
            )
        return out

    # ── Neotoma helpers ──────────────────────────────────────────────────────

    async def _store_entities(
        self,
        entities: list[dict],
        idempotency_key: str,
        relationships: list[dict] | None = None,
        *,
        retry_transient: bool = False,
        retry_once: bool = False,
    ) -> dict | None:
        """POST ``entities`` to Neotoma ``/store``; None on any failure.

        Default: one attempt limited to ``NEOTOMA_STORE_ATTEMPT_TIMEOUT_SECONDS``.
        ``retry_transient=True`` (the large ``pr_review`` store) uses the
        shared bounded Neotoma retry instead: timeouts, connection errors, 429
        and 5xx are retried with the same body and idempotency key, each
        attempt may take up to ``PR_REVIEW_STORE_ATTEMPT_TIMEOUT_SECONDS``,
        and the whole store is capped at ``PR_REVIEW_STORE_TOTAL_SECONDS``.
        ``retry_once=True`` (the ``harness_event`` audit stores) uses the same
        shared retry with at most ``AUDIT_STORE_MAX_RETRIES`` retry, after a
        timeout or connection error only, with the same body and key; a reply
        marked ``replayed`` shows the earlier attempt had landed.
        Any other 4xx fails at once. A 2xx reporting undeclared fields is
        returned as before, for the caller to refuse.
        """
        if not self.config.neotoma_token:
            log.warning(f"[{DAEMON_NAME}] NEOTOMA_BEARER_TOKEN unset — store skipped")
            return None
        try:
            if retry_once and not retry_transient:
                return await self._store_with_one_retry(
                    entities, idempotency_key, relationships
                )
            if not retry_transient:
                return await self._store_entities_once(
                    entities,
                    idempotency_key,
                    NEOTOMA_STORE_ATTEMPT_TIMEOUT_SECONDS,
                    relationships,
                )
            return await _neotoma_transient.acall_with_transient_retry(
                lambda time_limit: self._store_entities_once(
                    entities, idempotency_key, time_limit, relationships
                ),
                label=f"store {idempotency_key}",
                attempt_timeout=PR_REVIEW_STORE_ATTEMPT_TIMEOUT_SECONDS,
                total_seconds=PR_REVIEW_STORE_TOTAL_SECONDS,
                retry_status=True,
            )
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] Neotoma store failed ({idempotency_key}): "
                f"{_neotoma_transient.describe(exc)}"
            )
            return None

    async def _store_with_one_retry(
        self,
        entities: list[dict],
        idempotency_key: str,
        relationships: list[dict] | None,
    ) -> dict | None:
        """The ``retry_once`` store, logged by what is actually known.

        A timeout leaves the outcome unknown: the server may have stored the
        row after the client gave up. So the log says "failed" only when
        Neotoma rejected the first attempt; after a timeout it says the row
        is already stored when the reply proves it (a replay, or a rejection
        naming the idempotency key as already used), and "outcome unknown"
        otherwise. None unless the store returned a result.
        """
        attempts = 0

        async def attempt(time_limit: float) -> dict:
            nonlocal attempts
            attempts += 1
            return await self._store_entities_once(
                entities, idempotency_key, time_limit, relationships
            )

        try:
            result = await _neotoma_transient.acall_with_transient_retry(
                attempt,
                label=f"store {idempotency_key}",
                attempt_timeout=NEOTOMA_STORE_ATTEMPT_TIMEOUT_SECONDS,
                total_seconds=AUDIT_STORE_TOTAL_SECONDS,
                max_retries=AUDIT_STORE_MAX_RETRIES,
            )
        except httpx.HTTPStatusError as exc:
            if attempts <= 1:
                log.error(
                    f"[{DAEMON_NAME}] Neotoma store failed ({idempotency_key}): "
                    f"{_neotoma_transient.describe(exc)}"
                )
                return None
            code = _neotoma_error_code(exc)
            if code in NEOTOMA_KEY_ALREADY_USED_CODES:
                log.info(
                    f"[{DAEMON_NAME}] Neotoma store {idempotency_key}: already "
                    f"stored — the retry was refused because Neotoma already "
                    f"holds this idempotency key ({code})"
                )
            else:
                log.warning(
                    f"[{DAEMON_NAME}] Neotoma store {idempotency_key}: outcome "
                    f"unknown — an earlier attempt timed out and may have been "
                    f"stored, and the retry was refused "
                    f"(HTTP {exc.response.status_code}{' ' + code if code else ''})"
                )
            return None
        except Exception as exc:  # noqa: BLE001 — logged by kind below
            if _neotoma_transient.is_transient(exc) or isinstance(
                exc, asyncio.TimeoutError
            ):
                log.warning(
                    f"[{DAEMON_NAME}] Neotoma store {idempotency_key}: outcome "
                    f"unknown after {attempts} attempt(s) "
                    f"({_neotoma_transient.describe(exc)}); the row may have "
                    "been stored"
                )
            else:
                log.error(
                    f"[{DAEMON_NAME}] Neotoma store failed ({idempotency_key}): "
                    f"{_neotoma_transient.describe(exc)}"
                )
            return None
        if isinstance(result, dict) and result.get("replayed"):
            log.info(
                f"[{DAEMON_NAME}] Neotoma store {idempotency_key}: "
                "answered as an idempotency replay (already stored)"
            )
        return result

    async def _store_entities_once(
        self,
        entities: list[dict],
        idempotency_key: str,
        time_limit: float,
        relationships: list[dict] | None = None,
    ) -> dict:
        """One Neotoma ``/store`` POST; raises on any failure.

        A named method rather than a nested function so the dispatcher's
        GitHub-write guard test can allow exactly this Neotoma write by name.
        ``relationships`` is added to the payload only when given.
        """
        payload: dict = {"entities": entities, "idempotency_key": idempotency_key}
        if relationships:
            payload["relationships"] = relationships
        async with httpx.AsyncClient(timeout=time_limit) as client:
            resp = await client.post(
                f"{self.config.neotoma_base_url}/store",
                json=payload,
                headers={"Authorization": f"Bearer {self.config.neotoma_token}"},
            )
            resp.raise_for_status()
            return resp.json() if resp.content else {}

    async def _store_audit(self, entities: list[dict], idempotency_key: str) -> None:
        """Store ``harness_event`` audit rows without delaying the caller.

        Every ``harness_event`` store Apis makes goes through here and so
        through the one paced queue (``audit_queue``): in the daemon this
        returns at once and the row is written in the background, one store
        at a time, with one same-key retry after a timeout.
        """
        await audit_queue.emit(
            lambda: self._store_entities(
                entities, idempotency_key=idempotency_key, retry_once=True
            ),
            label=idempotency_key,
        )

    async def _log_harness_event(self, t: SwarmTrigger) -> None:
        event = [
            {
                "entity_type": "harness_event",
                "event_type": f"github.{t.kind}",
                "handler": DAEMON_NAME,
                "subject_ref": f"{t.repository}#{t.number}",
                "summary": t.title[:200],
                "delivery_id": t.delivery_id,
                "occurred_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
        # The audit row is queued. The canonical pull_request row below is
        # state, not audit, so it is still written inline, as before: a queued
        # backlog must not land an older head's row after the panel's own
        # exact-head pull_request write.
        await self._store_audit(
            event,
            idempotency_key=(
                f"harness-event-{t.kind}-{t.repository}-{t.number}-"
                f"{t.delivery_id}-{content_digest(event)}"
            ),
        )
        if t.is_pr:
            parent_number = self._parent_issue_number(t.body, t.repository)
            pull_request: dict = {
                "entity_type": "pull_request",
                "repository": t.repository,
                "number": t.number,
                "provider": "github",
                "url": t.html_url,
                "title": t.title,
                "state": "open",
                "status": "open",
                "head_ref": t.head_ref,
                "base_ref": t.base_ref,
                "author_login": t.author,
            }
            head_sha = _normalise_full_sha(t.head_sha or "")
            if head_sha:
                pull_request["head_sha"] = head_sha
            if parent_number:
                pull_request["closes_issue_number"] = parent_number
                pull_request["parent_issue_number"] = parent_number
            await self._store_entities(
                [pull_request],
                idempotency_key=(
                    f"pull-request-event-{t.kind}-{t.repository}-{t.number}-"
                    f"{t.delivery_id}-{content_digest([pull_request])}"
                ),
            )

    async def _persist_panel_reviews(
        self,
        t: SwarmTrigger,
        reviews: list[tuple[str, str]],
        agents_by_lens: dict[str, str] | None = None,
        *,
        reviewed_head: str = "",
    ) -> bool:
        """Persist exact-head ``pr_review`` records plus dispatch audit rows.

        The caller supplies the pre-panel live head. This method never derives
        identity from the webhook payload or performs a later live-head read:
        either would let a delayed webhook or mid-panel push attach the review
        to a commit the panel did not inspect.
        """
        agents_by_lens = agents_by_lens or {}
        sha = _normalise_full_sha(reviewed_head)
        now = datetime.now(timezone.utc).isoformat()

        durability_confirmed = False
        if sha:
            priors = await self._prior_live_reviews(
                t, [lens for lens, _ in reviews], sha
            )
            entities: list[dict] = []
            for lens, text in reviews:
                findings = parse_findings(text, lens=lens)
                blocking = [finding for finding in findings if finding.blocking]
                non_blocking = [
                    finding for finding in findings if not finding.blocking
                ]

                def shape(finding: ReviewFinding) -> dict:
                    key = f"{finding.category}: {finding.summary}"
                    return {
                        "id": finding_id(lens, sha, key),
                        "category": finding.category,
                        "summary": finding.summary,
                        "files": finding.files,
                    }

                prior_round = max(
                    (self._prior_review_sort_key(prior)[0] for prior in priors.get(lens, [])),
                    default=0,
                )
                shaped_blocking = [shape(finding) for finding in blocking]
                shaped_non_blocking = [
                    shape(finding) for finding in non_blocking
                ]
                entities.append(
                    {
                        "entity_type": "pr_review",
                        "repository": t.repository,
                        "pr_number": t.number,
                        "pr_title": t.title,
                        "review_lens": lens,
                        "reviewer_agent": agents_by_lens.get(lens, ""),
                        "head_sha": sha,
                        "verdict": parse_review_verdict(text) or "unparseable",
                        "status": "live",
                        "review_round": prior_round + 1,
                        "content": text,
                        "blocking_findings": shaped_blocking,
                        "nonblocking_findings": shaped_non_blocking,
                        "finding_ids": [
                            item["id"]
                            for item in (*shaped_blocking, *shaped_non_blocking)
                        ],
                        "generated_by": agents_by_lens.get(lens, DAEMON_NAME),
                        "generated_at": now,
                    }
                )

            digest_basis = [
                {key: value for key, value in entity.items() if key != "generated_at"}
                for entity in entities
            ]
            store_result = await self._store_entities(
                entities,
                idempotency_key=(
                    f"pr-review-{t.repository}-{t.number}-{sha[:12]}-"
                    f"{content_digest(digest_basis)}"
                ),
                retry_transient=True,
            )
            expected_lenses = {entity["review_lens"] for entity in entities}
            review_store_confirmed = bool(store_result) and not (
                self._store_result_has_unknown_fields(store_result)
            )
            if review_store_confirmed:
                confirmed_ids = await self._confirmed_new_pr_review_ids_by_lens(
                    t, entities, store_result, sha
                )
            else:
                confirmed_ids = {}
                log.error(
                    f"[{DAEMON_NAME}] {t.repository}#{t.number}: pr_review "
                    "store failed or reported undeclared fields; prior reviews "
                    "remain live"
                )
            reviews_confirmed = set(confirmed_ids) == expected_lenses
            supersession_confirmed = False
            if reviews_confirmed:
                supersession_confirmed = await self._supersede_prior_reviews(
                    t,
                    [entity["review_lens"] for entity in entities],
                    sha,
                    priors=priors,
                    new_ids_by_lens=confirmed_ids,
                )
            security_confirmed = await self._persist_security_findings(
                t, reviews, sha, verified_at=now
            )
            pull_request_confirmed = await self._persist_and_confirm_pull_request(
                t, sha
            )
            durability_confirmed = (
                reviews_confirmed
                and supersession_confirmed
                and security_confirmed
                and pull_request_confirmed
            )
            if not durability_confirmed:
                log.error(
                    f"[{DAEMON_NAME}] {t.repository}#{t.number}: durable "
                    "exact-head panel state incomplete; merge readiness must "
                    "remain closed"
                )
        elif reviews:
            log.error(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: refusing to "
                "persist pr_review rows without a verified pre-panel head"
            )

        audit = [
            {
                "entity_type": "harness_event",
                "event_type": "github.panel_review",
                "handler": DAEMON_NAME,
                "agent": agents_by_lens.get(lens, ""),
                "subject_ref": f"{t.repository}#{t.number}",
                "summary": f"panel review ({lens}) for {t.repository}#{t.number}",
                "delivery_id": t.delivery_id,
                "lens": lens,
                "content": text,
                "occurred_at": now,
            }
            for lens, text in reviews
        ]
        await self._store_audit(
            audit,
            idempotency_key=(
                f"panel-reviews-{t.repository}-{t.number}-"
                f"{t.delivery_id}-{content_digest(audit)}"
            ),
        )
        return durability_confirmed

    @staticmethod
    def _store_result_has_unknown_fields(store_result: dict | None) -> bool:
        """True when a Neotoma store response reports schema loss."""

        def walk(value: object) -> bool:
            if isinstance(value, dict):
                for key, item in value.items():
                    if key == "unknown_fields_count":
                        try:
                            if int(item or 0) > 0:
                                return True
                        except (TypeError, ValueError):
                            return True
                    if key == "unknown_fields" and item:
                        return True
                    if walk(item):
                        return True
            elif isinstance(value, list):
                return any(walk(item) for item in value)
            return False

        return walk(store_result or {})

    async def _persist_security_findings(
        self,
        t: SwarmTrigger,
        reviews: list[tuple[str, str]],
        reviewed_head: str,
        *,
        verified_at: str | None = None,
    ) -> bool:
        """Persist and read back every structured Falco finding.

        ``security_finding`` has a deliberately narrow schema.  Repository,
        PR, lens and exact-head anchoring therefore live in the canonical name
        and ``source_audit`` rather than undeclared convenience fields that
        Neotoma would silently route to raw fragments.
        """
        sha = _normalise_full_sha(reviewed_head)
        if not sha:
            return False
        now = verified_at or datetime.now(timezone.utc).isoformat()
        entities: list[dict] = []
        for lens, text in reviews:
            if lens != "security":
                continue
            for finding in parse_findings(text, lens=lens):
                key = f"{finding.category}: {finding.summary}"
                identifier = finding_id(lens, sha, key)
                canonical = (
                    f"security_finding:{t.repository}|{t.number}|{sha}|"
                    f"{identifier}"
                )
                entities.append(
                    {
                        "entity_type": "security_finding",
                        "canonical_name": canonical,
                        "title": finding.summary,
                        "severity": (
                            "blocking" if finding.blocking else "non_blocking"
                        ),
                        "notes": finding.detail[:4000],
                        "status": "live",
                        "class_description": finding.category,
                        "class_sweep_record": "apis security review panel",
                        "regression_test_path": "",
                        "remediation_refs": ", ".join(finding.files),
                        "source_audit": (
                            f"{t.repository}#{t.number}|security|{sha}|"
                            f"{identifier}"
                        ),
                        "verified_at": now,
                    }
                )
        if not entities:
            return True

        digest_basis = [
            {key: value for key, value in entity.items() if key != "verified_at"}
            for entity in entities
        ]
        store_result = await self._store_entities(
            entities,
            idempotency_key=(
                f"security-findings-{t.repository}-{t.number}-{sha[:12]}-"
                f"{content_digest(digest_basis)}"
            ),
        )
        if not store_result or self._store_result_has_unknown_fields(store_result):
            log.error(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: security_finding "
                "store failed or reported unknown fields"
            )
            return False

        for entity in entities:
            data = await self._neotoma_post(
                "entities/query",
                {
                    "entity_type": "security_finding",
                    "snapshot_filters": {
                        "canonical_name": {
                            "op": "eq",
                            "value": entity["canonical_name"],
                        }
                    },
                    "limit": 5,
                    "include_snapshots": True,
                },
            )
            expected = {
                key: value for key, value in entity.items() if key != "entity_type"
            }
            matches = [
                row
                for row in (data or {}).get("entities", [])
                if all((row.get("snapshot") or {}).get(key) == value
                       for key, value in expected.items())
            ]
            if not matches:
                log.error(
                    f"[{DAEMON_NAME}] {t.repository}#{t.number}: exact-head "
                    f"security_finding read-back missing for "
                    f"{entity['canonical_name']}"
                )
                return False
        return True

    async def _persist_and_confirm_pull_request(
        self, t: SwarmTrigger, reviewed_head: str
    ) -> bool:
        """Refresh the canonical PR row at the verified head and read it back."""
        sha = _normalise_full_sha(reviewed_head)
        if not sha:
            return False
        entity = {
            "entity_type": "pull_request",
            "repository": t.repository,
            "number": t.number,
            "provider": "github",
            "url": t.html_url,
            "title": t.title,
            "state": "open",
            "status": "open",
            "head_ref": t.head_ref,
            "base_ref": t.base_ref,
            "author_login": t.author,
            "head_sha": sha,
        }
        store_result = await self._store_entities(
            [entity],
            idempotency_key=(
                f"pull-request-{t.repository}-{t.number}-{sha[:12]}-"
                f"{content_digest([entity])}"
            ),
        )
        if not store_result or self._store_result_has_unknown_fields(store_result):
            return False
        data = await self._neotoma_post(
            "entities/query",
            {
                "entity_type": "pull_request",
                "snapshot_filters": {
                    "repository": {"op": "eq", "value": t.repository},
                    "number": {"op": "eq", "value": t.number},
                },
                "limit": 5,
                "include_snapshots": True,
            },
        )
        return any(
            (row.get("snapshot") or {}).get("repository") == t.repository
            and str((row.get("snapshot") or {}).get("number")) == str(t.number)
            and _normalise_full_sha(
                str((row.get("snapshot") or {}).get("head_sha") or "")
            ) == sha
            for row in (data or {}).get("entities", [])
        )

    async def _neotoma_get(self, path: str) -> dict | None:
        """GET from Neotoma; the decoded response, or None on any failure."""
        if not self.config.neotoma_token:
            log.warning(
                f"[{DAEMON_NAME}] NEOTOMA_BEARER_TOKEN unset — {path} skipped"
            )
            return None
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.get(
                    f"{self.config.neotoma_base_url}/{path}",
                    headers={"Authorization": f"Bearer {self.config.neotoma_token}"},
                )
                response.raise_for_status()
                return response.json() if response.content else {}
        except Exception as exc:
            log.warning(f"[{DAEMON_NAME}] Neotoma GET {path} failed: {exc}")
            return None

    async def _neotoma_post(self, path: str, payload: dict) -> dict | None:
        """POST to Neotoma and return the decoded response when available."""
        if not self.config.neotoma_token:
            log.warning(
                f"[{DAEMON_NAME}] NEOTOMA_BEARER_TOKEN unset — {path} skipped"
            )
            return None
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(
                    f"{self.config.neotoma_base_url}/{path}",
                    json=payload,
                    headers={"Authorization": f"Bearer {self.config.neotoma_token}"},
                )
                response.raise_for_status()
                return response.json() if response.content else {}
        except Exception as exc:
            log.warning(f"[{DAEMON_NAME}] Neotoma {path} failed: {exc}")
            return None

    async def _matching_prior_reviews(
        self,
        t: SwarmTrigger,
        lenses: list[str],
        current_sha: str,
    ) -> list[dict]:
        """Return prior live reviews for this PR and lens set at other heads."""
        data = await self._neotoma_post(
            "entities/query",
            {
                "entity_type": "pr_review",
                "snapshot_filters": {
                    "repository": {"op": "eq", "value": t.repository},
                    "pr_number": {"op": "eq", "value": t.number},
                },
                "limit": 200,
                "include_snapshots": True,
            },
        )
        if not data:
            return []
        matches: list[dict] = []
        for entity in data.get("entities", []):
            snapshot = entity.get("snapshot") or {}
            if (
                snapshot.get("repository") != t.repository
                or str(snapshot.get("pr_number")) != str(t.number)
                or snapshot.get("review_lens") not in lenses
                or snapshot.get("head_sha") == current_sha
                or snapshot.get("status") == "superseded"
            ):
                continue
            if entity.get("entity_id"):
                matches.append(entity)
        return matches

    async def _prior_live_reviews(
        self,
        t: SwarmTrigger,
        lenses: list[str],
        current_sha: str,
    ) -> dict[str, list[dict]]:
        """Map each lens to every prior live review, deterministically ordered.

        Multiple live rows are a repair condition, not a reason to discard all
        but whichever row the query happened to return last.  Keeping the full
        set lets review rounds seed from the maximum and lets a successful
        replacement demote every stale live row.
        """
        by_lens: dict[str, list[dict]] = {}
        for entity in await self._matching_prior_reviews(t, lenses, current_sha):
            lens = (entity.get("snapshot") or {}).get("review_lens")
            if lens:
                by_lens.setdefault(lens, []).append(entity)
        for entities in by_lens.values():
            entities.sort(key=self._prior_review_sort_key)
        return by_lens

    @staticmethod
    def _prior_review_sort_key(entity: dict) -> tuple[int, str, str]:
        snapshot = entity.get("snapshot") or {}
        try:
            review_round = int(snapshot.get("review_round") or 0)
        except (TypeError, ValueError):
            review_round = 0
        return (
            review_round,
            str(snapshot.get("generated_at") or ""),
            str(entity.get("entity_id") or entity.get("id") or ""),
        )

    @staticmethod
    def _new_pr_review_ids_by_lens(
        entities: list[dict], store_result: dict | None
    ) -> dict[str, str]:
        """Map each review lens to the entity id returned by ``/store``."""
        if not store_result:
            return {}
        by_index = {
            result.get("observation_index"): result.get("entity_id")
            for result in store_result.get("entities", [])
            if result.get("entity_id")
        }
        return {
            entity["review_lens"]: by_index[index]
            for index, entity in enumerate(entities)
            if index in by_index
        }

    async def _confirmed_new_pr_review_ids_by_lens(
        self,
        t: SwarmTrigger,
        entities: list[dict],
        store_result: dict | None,
        reviewed_head: str,
    ) -> dict[str, str]:
        """Return replacement IDs only after exact-head durable read-back.

        A successful HTTP response is not evidence that Neotoma stored the
        declared fields.  Superseding the prior live review is destructive to
        the gate, so each lens remains untouched unless the entity ID returned
        by ``/store`` can be read back with every declared value supplied to
        ``/store``.
        """
        if not store_result or self._store_result_has_unknown_fields(store_result):
            log.error(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: pr_review store "
                "failed or reported undeclared fields; prior reviews remain live"
            )
            return {}

        stored_ids = self._new_pr_review_ids_by_lens(entities, store_result)
        if not stored_ids:
            log.error(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: pr_review store "
                "returned no replacement entity ids; prior reviews remain live"
            )
            return {}

        data = await self._neotoma_post(
            "entities/query",
            {
                "entity_type": "pr_review",
                "snapshot_filters": {
                    "repository": {"op": "eq", "value": t.repository},
                    "pr_number": {"op": "eq", "value": t.number},
                },
                "limit": 200,
                "include_snapshots": True,
            },
        )
        if not data:
            log.error(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: pr_review "
                "read-back failed; prior reviews remain live"
            )
            return {}

        expected_head = _normalise_full_sha(reviewed_head)
        confirmed: dict[str, str] = {}
        expected_by_id = {
            entity_id: entity
            for entity in entities
            if (entity_id := stored_ids.get(str(entity.get("review_lens") or "")))
        }
        for row in data.get("entities", []):
            entity_id = str(row.get("entity_id") or row.get("id") or "")
            expected = expected_by_id.get(entity_id)
            if not expected:
                continue
            if (
                _normalise_full_sha(str(expected.get("head_sha") or ""))
                != expected_head
            ):
                continue
            snapshot = row.get("snapshot") or {}
            expected_snapshot = {
                key: value for key, value in expected.items() if key != "entity_type"
            }
            if all(
                key in snapshot and snapshot[key] == value
                for key, value in expected_snapshot.items()
            ):
                confirmed[str(expected["review_lens"])] = entity_id

        missing = sorted(set(stored_ids) - set(confirmed))
        if missing:
            log.error(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: pr_review "
                f"read-back did not confirm replacement lens(es) {missing}; "
                "their prior reviews remain live"
            )
        return confirmed

    async def _supersede_prior_reviews(
        self,
        t: SwarmTrigger,
        lenses: list[str],
        current_sha: str,
        *,
        priors: dict[str, list[dict]] | None = None,
        new_ids_by_lens: dict[str, str] | None = None,
    ) -> bool:
        """Demote prior rows only when every write is durably read back."""
        if priors is not None:
            prior_entities = [
                entity
                for lens in sorted(priors)
                for entity in sorted(
                    priors[lens], key=self._prior_review_sort_key
                )
            ]
        else:
            prior_entities = sorted(
                await self._matching_prior_reviews(t, lenses, current_sha),
                key=lambda entity: (
                    str((entity.get("snapshot") or {}).get("review_lens") or ""),
                    self._prior_review_sort_key(entity),
                ),
            )
        new_ids_by_lens = new_ids_by_lens or {}
        for entity in prior_entities:
            snapshot = entity.get("snapshot") or {}
            entity_id = entity.get("entity_id", "")
            lens = snapshot.get("review_lens")
            new_id = new_ids_by_lens.get(lens)
            if not entity_id or not new_id:
                log.error(
                    f"[{DAEMON_NAME}] {t.repository}#{t.number}: cannot "
                    f"supersede prior review {entity_id or '<missing id>'} "
                    f"for lens {lens or '<missing lens>'}; replacement is not "
                    "durably identified"
                )
                return False
            status_result = await self._neotoma_post(
                "correct",
                {
                    "entity_id": entity_id,
                    "entity_type": "pr_review",
                    "field": "status",
                    "value": "superseded",
                    "idempotency_key": (
                        f"pr-review-supersede-{entity_id}-{current_sha[:12]}"
                    ),
                },
            )
            if not status_result:
                log.error(
                    f"[{DAEMON_NAME}] {t.repository}#{t.number}: failed to "
                    f"mark prior review {entity_id} superseded"
                )
                return False
            pointer_result = await self._neotoma_post(
                "correct",
                {
                    "entity_id": entity_id,
                    "entity_type": "pr_review",
                    "field": "superseded_by",
                    "value": current_sha,
                    "idempotency_key": (
                        f"pr-review-superseded-by-{entity_id}-{current_sha[:12]}"
                    ),
                },
            )
            if not pointer_result:
                log.error(
                    f"[{DAEMON_NAME}] {t.repository}#{t.number}: failed to "
                    f"record replacement head on prior review {entity_id}"
                )
                return False
            edge_result = await self._neotoma_post(
                "create_relationship",
                {
                    "source_entity_id": new_id,
                    "target_entity_id": entity_id,
                    "relationship_type": "SUPERSEDES",
                },
            )
            if not edge_result:
                log.error(
                    f"[{DAEMON_NAME}] {t.repository}#{t.number}: failed to "
                    f"link replacement review {new_id} to {entity_id}"
                )
                return False

            entity_readback = await self._neotoma_post(
                "get_entity_snapshot", {"entity_id": entity_id}
            )
            readback_snapshot = (entity_readback or {}).get("snapshot") or {}
            if (
                readback_snapshot.get("status") != "superseded"
                or readback_snapshot.get("superseded_by") != current_sha
            ):
                log.error(
                    f"[{DAEMON_NAME}] {t.repository}#{t.number}: prior review "
                    f"{entity_id} supersession corrections were not read back"
                )
                return False

            edge_readback = await self._neotoma_post(
                "relationships/snapshot",
                {
                    "source_entity_id": new_id,
                    "target_entity_id": entity_id,
                    "relationship_type": "SUPERSEDES",
                },
            )
            edge_snapshot = (edge_readback or {}).get("snapshot") or {}
            if not (
                edge_snapshot.get("relationship_type") == "SUPERSEDES"
                and edge_snapshot.get("source_entity_id") == new_id
                and edge_snapshot.get("target_entity_id") == entity_id
                # SQLite-backed Neotoma serializes this boolean as integer 1.
                and edge_snapshot.get("is_live") == 1
            ):
                log.error(
                    f"[{DAEMON_NAME}] {t.repository}#{t.number}: SUPERSEDES "
                    f"edge {new_id} -> {entity_id} was not read back live"
                )
                return False

        return True

    async def _post_missing_panel_comments(
        self,
        t: SwarmTrigger,
        reviews: list[tuple[str, str]],
        agents_by_lens: dict[str, str] | None = None,
        *,
        reviewed_head: str = "",
        remote_lenses: frozenset[str] = frozenset(),
    ) -> None:
        """Backfill `review:<lens>` PR comments the panelists failed to post.

        ``remote_lenses``: lenses whose prompt was return-only (they hold no
        GitHub write access, on Fly or after a Mac fallback). Their review is
        posted from here as the lens's own App when it has one (never the
        shared identity then); a lens with no App takes the ordinary fallback
        post below, under the shared identity.

        Headless `claude --print` panelists cannot answer permission prompts,
        so their `gh` comment step often fails silently; Vanellus aggregates
        from the PR comments, so the dispatcher posts the captured review
        itself when the comment is missing. Never raises."""
        if not await self._require_github_write_credential(
            t.repository, "post missing panel comments", detail=f"{t.repository}#{t.number}"
        ):
            return
        answer = await self._reviewer_text_answer(t, "fallback review comments")
        if not answer.may_post_reviewer_text:
            return
        url = (
            f"https://api.github.com/repos/{t.repository}/issues/"
            f"{t.number}/comments"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    url, params={"per_page": 100}, headers=self._github_headers(t.repository)
                )
                resp.raise_for_status()
                # Only a swarm identity's comment counts as a lens's posted
                # review: a lens-marked comment from any other account must not
                # suppress the fallback post (fail closed on an empty identity
                # set — every lens then reads as not yet posted).
                posted_comments = lens_authors.scope_lens_comments(
                    resp.json(), await asyncio.to_thread(lens_comment_authors)
                )
                bodies = [c.get("body", "") for c in posted_comments]
                captured = dict(reviews)
                agents = agents_by_lens or {}
                head_sha = _normalise_full_sha(reviewed_head)
                if not head_sha:
                    head_sha = _normalise_full_sha(t.head_sha)
                if not head_sha:
                    head_sha = _normalise_full_sha(
                        (await self._pr_head_sha(t)) or ""
                    )
                if not head_sha:
                    log.warning(
                        f"[{DAEMON_NAME}] current head unavailable — fallback "
                        f"review comments skipped for {t.repository}#{t.number} "
                        "rather than posting unpinned verdicts"
                    )
                    return
                for lens in lenses_missing_comments(
                    bodies, list(captured), head_sha=head_sha
                ):
                    if lens in remote_lenses and _github_app_token.lens_has_own_app(lens):
                        try:
                            await self._post_remote_lens_verdict(
                                client, url, t, lens, agents.get(lens, ""),
                                captured[lens], head_sha,
                            )
                        except Exception as exc:  # noqa: BLE001 — lens stays pending
                            log.error(
                                f"[{DAEMON_NAME}] review:{lens} post failed on "
                                f"{t.repository}#{t.number}: {type(exc).__name__}"
                            )
                        continue
                    if _github_app_token.lens_has_own_app(lens):
                        # A comment posted with the dispatcher's shared token is
                        # never read as this lens's verdict (the lens is read only
                        # from its own App), so reposting it every cycle would be
                        # noise that clears nothing. The lens stays visibly pending
                        # until its own App posts.
                        log.warning(
                            f"[{DAEMON_NAME}] {lens} has an App of its own: no "
                            f"fallback review comment posted on {t.repository}"
                            f"#{t.number}; the lens stays pending until its App posts"
                        )
                        continue
                    def fallback_body(lens=lens) -> str | None:
                        if lens in remote_lenses:
                            built = verified_remote_comment(
                                lens, agents.get(lens, ""), captured[lens], head_sha
                            )
                            if built is None:
                                log.error(
                                    f"[{DAEMON_NAME}] review:{lens} final comment would be "
                                    f"read differently on {t.repository}#{t.number}: not posted"
                                )
                            return built
                        return compose_fallback_comment(
                            lens, agents.get(lens, "unknown panelist"),
                            captured[lens], head_sha,
                        )

                    async def send(body: str) -> None:
                        post = await client.post(
                            url, json={"body": body}, headers=self._github_headers(t.repository)
                        )
                        post.raise_for_status()

                    if not await self._publish_reviewer_text(
                        t, f"fallback review:{lens} comment", fallback_body, send
                    ):
                        continue
                    log.info(
                        f"[{DAEMON_NAME}] posted fallback review:{lens} "
                        f"comment on {t.repository}#{t.number}"
                    )
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] fallback review comments failed for "
                f"{t.repository}#{t.number}: {exc}"
            )

    @staticmethod
    async def _lens_app_token(lens: str, agent: str, repository: str) -> str:
        """The lens's own App token for *repository*, or "" (never another
        identity). The agent must act as exactly this lens's declared App."""
        identity = _app_identity_for_agent(agent)
        if (
            not identity
            or identity != _github_app_token.reviewer_identity(lens)
            or not _github_app_token.identity_declared(identity)
        ):
            log.error(
                f"[{DAEMON_NAME}] the {lens} lens has no declared App identity; "
                "its returned output is not published"
            )
            return ""
        return await asyncio.to_thread(_token_for_agent_on_repo, agent, repository)

    async def _post_remote_lens_verdict(
        self, client, url: str, t: SwarmTrigger, lens: str, agent: str,
        text: str, head_sha: str,
    ) -> bool:
        """Post a return-only lens's review as that lens's own App. Fails
        closed: no declared App, no token, or a failed post leaves the lens
        pending. Never uses the shared identity and never logs the token.

        The private-review decision is read at the POST, after the token
        fetch (`_publish_reviewer_text`); anything but PUBLIC posts
        nothing."""
        token = await self._lens_app_token(lens, agent, t.repository)
        if not token:
            log.error(
                f"[{DAEMON_NAME}] no App token for the {lens} lens on "
                f"{t.repository}#{t.number}: the lens stays pending"
            )
            return False

        def remote_body() -> str | None:
            body = verified_remote_comment(lens, agent, text, head_sha)
            if body is None:
                log.error(
                    f"[{DAEMON_NAME}] review:{lens} final comment would be read "
                    f"differently on {t.repository}#{t.number}: not posted"
                )
            return body

        async def send(body: str) -> None:
            resp = await client.post(
                url,
                json={"body": body},
                headers={"Accept": "application/vnd.github+json",
                         "Authorization": f"Bearer {token}"},
            )
            resp.raise_for_status()

        if not await self._publish_reviewer_text(t, f"review:{lens}", remote_body, send):
            return False
        log.info(
            f"[{DAEMON_NAME}] posted review:{lens} for {t.repository}#{t.number} "
            "as the lens's own App"
        )
        return True

    async def _publish_expectation_updates(
        self, t: SwarmTrigger, parent: int | None, updates: dict[str, str],
        agents_by_lens: dict[str, str],
    ) -> None:
        """Edit each return-only lens's own expectation checklist on the parent
        issue, as that lens's App, the way a local lens edits it with `gh`.
        A lens with no App of its own edits under the shared identity. Best
        effort and never raises: a missed update leaves boxes unchecked."""
        if not parent or not updates:
            return
        url = f"https://api.github.com/repos/{t.repository}/issues/{parent}/comments"
        for lens, text in updates.items():
            header = f"**{EXPECTATION_MARKER} ({lens})**"
            try:
                if not text.lstrip().startswith(header):
                    log.warning(
                        f"[{DAEMON_NAME}] {lens} expectation update does not keep "
                        "its header: not published"
                    )
                    continue
                if _github_app_token.lens_has_own_app(lens):
                    token = await self._lens_app_token(
                        lens, agents_by_lens.get(lens, ""), t.repository
                    )
                    if not token:
                        continue  # an App with no token never falls back
                    write_headers = {"Accept": "application/vnd.github+json",
                                     "Authorization": f"Bearer {token}"}
                else:
                    if not await self._require_github_write_credential(
                        t.repository, "expectation update",
                        detail=f"{t.repository}#{parent}",
                    ):
                        continue
                    write_headers = self._github_headers(t.repository)
                async with httpx.AsyncClient(timeout=30) as client:
                    resp = await client.get(
                        url, params={"per_page": 100},
                        headers=self._github_headers(t.repository),
                    )
                    resp.raise_for_status()
                    own = [
                        c for c in lens_authors.scope_lens_comments(
                            resp.json(), await asyncio.to_thread(lens_comment_authors)
                        )
                        if str(c.get("body", "")).lstrip().startswith(header)
                    ]
                    if not own:
                        continue

                    async def send(body: str, comment_id=own[-1]["id"],
                                   write_headers=write_headers) -> None:
                        patch = await client.patch(
                            f"https://api.github.com/repos/{t.repository}/issues/comments/"
                            f"{comment_id}",
                            json={"body": body},
                            headers=write_headers,
                        )
                        patch.raise_for_status()

                    # The checklist text is the lens's own output about this
                    # PR, so it is withheld exactly as its review is.
                    await self._publish_reviewer_text(
                        t, f"{lens} expectation update",
                        lambda text=text: text.strip(), send,
                    )
            except Exception as exc:  # noqa: BLE001 — best effort
                log.warning(
                    f"[{DAEMON_NAME}] {lens} expectation update on "
                    f"{t.repository}#{parent} failed: {type(exc).__name__}"
                )

    async def _post_gate_block(
        self, t: SwarmTrigger, parent: int | None, pending: set[str]
    ) -> None:
        """Surface Lanius's blocked verdict with the dispatcher's write access."""
        try:
            if not await self._require_github_write_credential(
                t.repository,
                "gate-block comment",
                detail=f"{t.repository}#{t.number}",
            ):
                return
            url = (
                f"https://api.github.com/repos/{t.repository}/issues/"
                f"{t.number}/comments"
            )
            body = compose_gate_block_comment(parent, pending, _OPERATOR_LOGIN)
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(
                    url,
                    json={"body": body},
                    headers=self._github_headers(t.repository),
                )
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 — reporting must not stop review
            log.error(
                f"[{DAEMON_NAME}] gate-block comment failed for "
                f"{t.repository}#{t.number}: {exc}"
            )

    async def _surface_denied_gate_writebacks(
        self,
        t: SwarmTrigger,
        parent: int | None,
        denied: list[tuple[str, str]],
    ) -> None:
        """Make a refused gate writeback visible on the PR and to the operator.

        ateles#795 acceptance criterion 2. A denied writeback previously left
        `gate_status.<lens>` at `pending` and said nothing — the same state a
        review that never ran produces. The two need opposite responses (re-run
        the lens vs. fix the grant), so collapsing them into one indistinguishable
        `pending` is what let PR #791 sit blocked with a clean panel.

        Best-effort and idempotent on the marker; never raises.
        """
        if not denied:
            return
        rows = "\n".join(
            f"| `{lens}` | {agent} |" for lens, agent in sorted(denied)
        )
        lenses = ", ".join(f"`{lens}`" for lens, _ in sorted(denied))
        log.error(
            f"[{DAEMON_NAME}] {t.repository}#{t.number}: gate writeback DENIED "
            f"for {lenses} — the gate stays pending because the reviewer could "
            "not record its verdict, not because the review is outstanding"
        )
        try:
            self.notifier.send(
                f"Gate writeback denied on {t.repository}#{t.number} for "
                f"{lenses}. The lens reviewed and could not write its own "
                "`gate_status` result, so the gate reads `pending` and merge is "
                "withheld on a review that actually completed. Check the "
                "agent's tool grant for the Neotoma correct() path.",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
        except Exception as exc:  # notifier must never crash the pipeline
            log.error(f"[{DAEMON_NAME}] denied-writeback notification failed: {exc}")

        if not await self._require_github_write_credential(t.repository, "surface denied gate writebacks"):
            return
        parent_ref = f" on parent issue #{parent}" if parent else ""
        body = (
            f"{GATE_WRITEBACK_DENIED_MARKER}\n"
            "**🤖 Apis — Ateles swarm, swarm dispatcher**\n"
            "**GATE WRITEBACK DENIED**\n\n"
            f"The following lens(es) completed a review of this PR and were "
            f"**refused permission to record their own gate result**"
            f"{parent_ref}:\n\n"
            "| gate | lens agent |\n|---|---|\n"
            f"{rows}\n\n"
            "The affected `gate_status` field(s) therefore still read "
            "`pending`. That is **not** the same as an outstanding review — the "
            "review ran; its verdict had no path into the record. Merge stays "
            "withheld either way, so this needs the grant fixed rather than the "
            "lens re-run.\n\n"
            "Raised automatically so a denied writeback is never again "
            "indistinguishable from a review that never happened (ateles#795)."
        )
        url = (
            f"https://api.github.com/repos/{t.repository}/issues/"
            f"{t.number}/comments"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                # Newest-first rather than paginating the whole thread: a marker
                # posted by THIS mechanism is necessarily recent (it is written
                # during the same panel round that would double-post it), so the
                # newest page is where it can be, and the first page is then a
                # complete answer rather than an arbitrary prefix. The default
                # ascending order made this an OLDEST-100 read, which on the
                # >100-comment PRs this repo actually carries (#745 alone has 66
                # reviews) is the one window guaranteed NOT to hold it.
                resp = await client.get(
                    url,
                    params={
                        "per_page": 100,
                        "sort": "created",
                        "direction": "desc",
                    },
                    headers=self._github_headers(t.repository),
                )
                resp.raise_for_status()
                if any(
                    GATE_WRITEBACK_DENIED_MARKER in (c.get("body") or "")
                    for c in resp.json()
                ):
                    return  # already surfaced for this PR
                post = await client.post(
                    url, json={"body": body}, headers=self._github_headers(t.repository)
                )
                post.raise_for_status()
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] denied-writeback comment failed for "
                f"{t.repository}#{t.number}: {exc}"
            )

    async def _surface_failed_sign_offs(
        self,
        t: SwarmTrigger,
        parent: int | None,
        failed: list[tuple[str, ...]],
    ) -> None:
        """Make a failed dispatcher-side sign_off() visible (ateles#795).

        A CLEAN lens verdict whose signed gate write did not land is a
        DIFFERENT failure from `_surface_denied_gate_writebacks` above: this
        one is the dispatcher's own signed write (`IssueGateStore.sign_off`)
        failing, not the lens's in-session `correct()` being refused. Error
        classes only — never the underlying exception text, which can carry a
        signed-request body, an auth header, or a filesystem path (Buteo's
        review, ateles#795). Best-effort and idempotent on the marker; never
        raises into the panel loop.

        Posts the issue's own Design/UX failure-surface contract (Pavo's PM
        review, PR #1181): `**BLOCKED**` carrying `reason` (a stable Design
        token, via `sign_off_design_reason`), `gate`, `attempted`, `observed`,
        and `next_action` — never a bespoke prose-only failure shape that
        could read as indistinguishable from "review never ran".
        """
        if not failed:
            return
        blocked_entries = []
        for entry in sorted(failed):
            # (lens, agent, error, observed_state). `observed_state` is the
            # gate value `sign_off` actually re-read after settling the
            # failure (`SignOffOutcome.observed_state`); a caller that has
            # none passes a 3-tuple and the comment says the value is unknown
            # rather than assuming `pending`.
            lens, agent, error = entry[0], entry[1], entry[2]
            observed_state = entry[3] if len(entry) > 3 and entry[3] else "unknown"
            reason = sign_off_design_reason(error)
            blocked_entries.append(
                {
                    "lens": lens,
                    "agent": agent,
                    "reason": reason,
                    "attempted": "signed_off",
                    "observed": (
                        f"`gate_status.{lens}` re-read as `{observed_state}` "
                        f"({sign_off_failure_class(error)})"
                    ),
                    "next_action": sign_off_next_action(reason, error),
                }
            )
        lenses = ", ".join(f"`{e['lens']}`" for e in blocked_entries)
        log.error(
            f"[{DAEMON_NAME}] {t.repository}#{t.number}: sign_off FAILED for "
            f"{lenses} — the dispatcher treats the gate as NOT cleared; see "
            "each entry's observed value for what the record reads"
        )
        try:
            self.notifier.send(
                f"Gate sign_off failed on {t.repository}#{t.number} for "
                f"{lenses}. The lens reviewed cleanly and the dispatcher's "
                "signed write did not complete, so merge is withheld on a "
                "review that actually completed. The PR comment names what "
                "the record now reads for each gate and the next step.",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
        except Exception as exc:  # notifier must never crash the pipeline
            log.error(f"[{DAEMON_NAME}] sign_off-failure notification failed: {exc}")

        if not await self._require_github_write_credential(t.repository, "surface failed sign offs"):
            return
        parent_ref = f" on parent issue #{parent}" if parent else ""
        blocked_blocks = "\n\n".join(
            (
                "**BLOCKED**\n"
                f"- reason: `{e['reason']}`\n"
                f"- gate: `{e['lens']}` (lens: `{e['agent']}`)\n"
                f"- attempted: `{e['attempted']}`\n"
                f"- observed: {e['observed']}\n"
                f"- next_action: {e['next_action']}"
            )
            for e in blocked_entries
        )
        body = (
            f"{GATE_SIGN_OFF_FAILED_MARKER}\n"
            "**🤖 Apis — Ateles swarm, swarm dispatcher**\n\n"
            f"The following lens(es) completed a CLEAN review, but "
            f"the dispatcher's signed system-of-record write did not land"
            f"{parent_ref}:\n\n"
            f"{blocked_blocks}\n\n"
            "Each `observed` line is the gate value re-read from the record "
            "after the failure was settled (a failed sign-off restores the "
            "gate's prior value), not an assumed value. Whatever it reads, "
            "the dispatcher treats the gate as NOT cleared for this run. On "
            "later runs it does not trust a `signed_off` value either: a gate "
            "that reads `signed_off` without an observation signed by its "
            "owning lens's own key is treated as pending and its owner is "
            "seated again. This is a WRITE failure, not a review failure — "
            "the review ran and was clean. Merge stays withheld either way.\n\n"
            "The dispatcher does NOT retry this write on its own — the gate "
            "re-signs only on the next clean panel run for this lens (e.g. a "
            "new push, or an operator-triggered re-review), so this PR stays "
            "blocked until an operator acts (ux non-blocking finding, PR "
            "#1181).\n\n"
            "Raised automatically (ateles#795 amended ADR: the dispatcher "
            "signs the gate write with the lens's own AAuth key rather than "
            "the shared daemon bearer)."
        )
        url = (
            f"https://api.github.com/repos/{t.repository}/issues/"
            f"{t.number}/comments"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    url,
                    params={
                        "per_page": 100,
                        "sort": "created",
                        "direction": "desc",
                    },
                    headers=self._github_headers(t.repository),
                )
                resp.raise_for_status()
                if any(
                    GATE_SIGN_OFF_FAILED_MARKER in (c.get("body") or "")
                    for c in resp.json()
                ):
                    return  # already surfaced for this PR
                post = await client.post(
                    url, json={"body": body}, headers=self._github_headers(t.repository)
                )
                post.raise_for_status()
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] sign-off-failure comment failed for "
                f"{t.repository}#{t.number}: {exc}"
            )

    async def _surface_unverified_signed_off_gates(
        self,
        t: SwarmTrigger,
        parent: int | None,
        gates: set[str],
        head: str,
    ) -> None:
        """Say on the PR/issue that a cleared-looking gate was walked back.

        PR #1181 ux review at bf97b1a4 (REQUEST_CHANGES): a later run that
        finds `gate_status.<gate>` reading `signed_off` with no observation
        signed by the owning lens (`IssueGateStore.unverified_signed_off_gates`)
        treats the gate as pending and re-seats its owner, and used to say so
        only in the dispatcher log. The operator then saw an owner re-seated
        for a gate that had read cleared, with nothing distinguishing it from
        a fresh review.

        Posts the Design `**BLOCKED**` template with the existing
        `gate_cleared_unverified` token and its next_action (written for this
        exact state: the gate reads cleared without a verified sign-off), and
        says why the value is not trusted. Once per gate per *head*: each
        gate carries its own marker (`gate_cleared_unverified_marker`), so a
        re-check at the same head posts nothing, and only gates not yet
        surfaced at that head are posted. A marker counts only in a comment
        the dispatcher's own login wrote, found across every page of the
        thread. Best-effort; never raises.
        """
        gates = {g for g in (gates or set()) if g}
        if not gates:
            return
        if not await self._require_github_write_credential(t.repository, "surface unverified signed off gates"):
            return
        url = (
            f"https://api.github.com/repos/{t.repository}/issues/"
            f"{t.number}/comments"
        )
        reason = "gate_cleared_unverified"
        next_action = sign_off_next_action(reason)
        parent_ref = f"parent issue #{parent}" if parent else "the issue"
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                # Every page, and only the dispatcher's own comments (independent
                # security run at 8f51ffc2, NON-BLOCKING): this endpoint ignores
                # `sort`/`direction`, so one page was the OLDEST 100 comments and
                # a long thread re-posted on every run; and a marker any commenter
                # posted suppressed the notice. The login is the one the posting
                # token resolves to, read live; an unreadable login raises into
                # the handler below, which posts nothing.
                own_logins = await self._own_github_logins(client, t.repository)
                if not own_logins:
                    raise RuntimeError("the dispatcher's own GitHub login is unreadable")
                comments = await self._all_issue_comments(t.repository, t.number, client)
                existing = "\n".join(
                    (c.get("body") or "")
                    for c in comments
                    if str((c.get("user") or {}).get("login") or "").casefold() in own_logins
                )
                fresh = sorted(
                    g
                    for g in gates
                    if gate_cleared_unverified_marker(g, head) not in existing
                )
                if not fresh:
                    return  # already surfaced for every gate at this head
                blocks = "\n\n".join(
                    "**BLOCKED**\n"
                    f"- reason: `{reason}`\n"
                    f"- gate: `{gate}` (lens: "
                    f"`{PRE_IMPL_GATE_OWNERS.get(gate, 'unknown')}`)\n"
                    "- attempted: none — a read-only re-check of an earlier "
                    "sign-off; no write was made\n"
                    f"- observed: `gate_status.{gate}` reads `signed_off`, but "
                    "no observation behind that value is signed by the owning "
                    "lens's own key at a trusted attribution tier, and it was "
                    f"not written before `{GATE_SIGNING_CUTOFF_ENV}` (unset, "
                    "or the write came after it)\n"
                    f"- next_action: {next_action}"
                    for gate in fresh
                )
                body = (
                    "\n".join(gate_cleared_unverified_marker(g, head) for g in fresh)
                    + "\n**🤖 Apis — Ateles swarm, swarm dispatcher**\n\n"
                    f"A gate on {parent_ref} READ CLEARED (`signed_off`) and is "
                    "now treated as pending again:\n\n"
                    f"{blocks}\n\n"
                    "Why it is not trusted: a `signed_off` value alone does not "
                    "show who wrote it. A sign-off whose write landed and then "
                    "failed or was cancelled leaves `signed_off` behind with "
                    "nothing recording the failure, and a write made with the "
                    "shared daemon credential or another agent's key reads the "
                    "same. So a later run re-checks the value against the "
                    "record's own provenance, and this one found no signature "
                    "from the gate's owner.\n\n"
                    "What happens next: the gate's owner is seated again, and "
                    "a clean verdict from it re-signs the gate with its own "
                    "key. Until then merge and build hand-off treat the gate as "
                    "pending. This is not a new review finding.\n\n"
                    "Posted once per gate per head (PR #1181 ux review)."
                )
                post = await client.post(
                    url, json={"body": body}, headers=self._github_headers(t.repository)
                )
                post.raise_for_status()
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] reverted-gate comment failed for "
                f"{t.repository}#{t.number}: {type(exc).__name__}"
            )
            return
        try:
            self.notifier.send(
                f"{t.repository}#{t.number}: "
                f"{', '.join(f'`{g}`' for g in fresh)} read signed_off without "
                "a sign-off the dispatcher can prove — treated as pending, "
                "owner re-seated. See the PR/issue comment.",
                priority=Priority.INFO,
                handler=DAEMON_NAME,
            )
        except Exception as exc:  # notifier must never crash the pipeline
            log.error(f"[{DAEMON_NAME}] reverted-gate notification failed: {exc}")

    async def _surface_unreadable_gate_verdicts(
        self,
        t: SwarmTrigger,
        parent: int | None,
        entries: list[tuple[str, str, str, str]],
        head: str,
    ) -> None:
        """Say on the PR/issue that a gate verdict was refused for its format.

        PR #1181 ux review at b76b1376 (BLOCKING): a gate-owning lens whose
        reply `gate_verdict_format_rejected` (no verdict at the fixed
        position, and nothing blocking in it) left the gate pending with only
        a daemon log line, which on the PR looks exactly like a lens that
        objected. Posts the Design `**BLOCKED**` template with its own reason
        token, `gate_verdict_unreadable_format`, so it reads as neither a
        REQUEST_CHANGES nor a failed write.

        `entries` holds ``(gate, agent, header, observed)``: *header* is the
        exact header the lens should have written, and *observed* one of the
        fixed phrases from `describe_gate_verdict_position`, never text from
        the reply. Once per gate per head (`gate_verdict_unreadable_marker`),
        counted only in the dispatcher's own comments across every page, the
        same dedup as `_surface_unverified_signed_off_gates`. Best-effort;
        never raises.
        """
        entries = [e for e in (entries or []) if e and e[0]]
        if not entries:
            return
        if not await self._require_github_write_credential(t.repository, "surface unreadable gate verdicts"):
            return
        url = (
            f"https://api.github.com/repos/{t.repository}/issues/"
            f"{t.number}/comments"
        )
        reason = GATE_VERDICT_UNREADABLE_REASON
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                own_logins = await self._own_github_logins(client, t.repository)
                if not own_logins:
                    raise RuntimeError("the dispatcher's own GitHub login is unreadable")
                comments = await self._all_issue_comments(t.repository, t.number, client)
                existing = "\n".join(
                    (c.get("body") or "")
                    for c in comments
                    if str((c.get("user") or {}).get("login") or "").casefold() in own_logins
                )
                fresh = sorted(
                    {
                        e[0]: e
                        for e in entries
                        if gate_verdict_unreadable_marker(e[0], head) not in existing
                    }.values()
                )
                if not fresh:
                    return  # already surfaced for every gate at this head
                blocks = "\n\n".join(
                    "**BLOCKED**\n"
                    f"- reason: `{reason}`\n"
                    f"- gate: `{gate}` (lens: `{agent}`)\n"
                    "- attempted: none — the verdict could not be read, so no "
                    "sign-off was attempted\n"
                    f"- observed: {observed}\n"
                    f"- next_action: {gate_verdict_format_next_action(header)}"
                    for gate, agent, header, observed in fresh
                )
                body = (
                    "\n".join(gate_verdict_unreadable_marker(e[0], head) for e in fresh)
                    + "\n**🤖 Apis — Ateles swarm, swarm dispatcher**\n\n"
                    "A gate-owning lens reviewed and its verdict could not be "
                    "read, so the gate stays pending:\n\n"
                    f"{blocks}\n\n"
                    "This is not a REQUEST_CHANGES: the reply carried no "
                    "blocking verdict and no `[BLOCKING]` finding. The "
                    "dispatcher reads a gate verdict only from a fixed "
                    "position, the lens's header on the reply's first line "
                    "and its verdict on the next, and this reply did not put "
                    "them there. Merge and build hand-off treat the gate as "
                    "pending until a readable clear verdict arrives.\n\n"
                    "Posted once per gate per head (PR #1181 ux review)."
                )
                post = await client.post(
                    url, json={"body": body}, headers=self._github_headers(t.repository)
                )
                post.raise_for_status()
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] unreadable-verdict comment failed for "
                f"{t.repository}#{t.number}: {type(exc).__name__}"
            )
            return
        try:
            self.notifier.send(
                f"{t.repository}#{t.number}: "
                f"{', '.join(f'`{e[0]}`' for e in fresh)} verdict could not be "
                "read (not at the fixed position, nothing blocking) — gate "
                "left pending. See the PR/issue comment.",
                priority=Priority.WARN,
                handler=DAEMON_NAME,
            )
        except Exception as exc:  # notifier must never crash the pipeline
            log.error(f"[{DAEMON_NAME}] unreadable-verdict notification failed: {exc}")

    async def _surface_gate_launch_refusals(
        self,
        t: SwarmTrigger,
        parent: int | None,
        refused: list[tuple[str, str, str]],
    ) -> None:
        """Make a gate-owning lens's LAUNCH refusal visible (ateles#795, #1181 ux).

        Distinct from `_surface_failed_sign_offs` above: that surfaces a CLEAN
        verdict whose signed gate write failed. This surfaces a lens that
        never ran at all — refused before launch by `skill_runner` for one of
        the two named classes (`GATE_LAUNCH_REFUSAL_CLASSES`): no Neotoma
        identity to sign with, or seated on a provider that cannot deny a
        single MCP tool. Previously this reached the PR only through
        `_handle_panel_session_limit`'s generic "Review incomplete" prose,
        which carries no `next_action` — the ux [BLOCKING] finding on PR
        #1181. Reuses the same `**BLOCKED**` template
        `_surface_failed_sign_offs` already posts, rather than a third comment
        grammar: `reason`, `gate`, `attempted`, `observed`, `next_action`,
        plus whether the dispatcher retries this on its own or the PR stays
        blocked until an operator acts.

        `refused` is a list of ``(lens, agent, reason)`` where ``reason`` is
        one of `GATE_LAUNCH_REFUSAL_CLASSES`. Best-effort and idempotent on
        the marker; never raises into the panel loop.
        """
        if not refused:
            return
        blocked_entries = [
            {
                "lens": lens,
                "agent": agent,
                "reason": reason,
                "attempted": "review",
                "observed": reason,
                "next_action": gate_launch_refusal_next_action(reason),
                "retry_status": gate_launch_refusal_retry_status(reason),
            }
            for lens, agent, reason in sorted(refused)
        ]
        lenses = ", ".join(f"`{e['lens']}`" for e in blocked_entries)
        log.error(
            f"[{DAEMON_NAME}] {t.repository}#{t.number}: gate-owning lens(es) "
            f"{lenses} refused at launch — the gate stays pending because the "
            "review never ran, not because it found something"
        )
        try:
            self.notifier.send(
                f"Gate-owning lens launch refused on {t.repository}#{t.number} "
                f"for {lenses}. The review never ran, so the gate reads "
                "`pending` with no verdict behind it. Check the dispatcher log "
                "for the named failure class.",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
        except Exception as exc:  # notifier must never crash the pipeline
            log.error(f"[{DAEMON_NAME}] gate-launch-refusal notification failed: {exc}")

        if not await self._require_github_write_credential(t.repository, "surface gate launch refusals"):
            return
        parent_ref = f" on parent issue #{parent}" if parent else ""
        blocked_blocks = "\n\n".join(
            (
                "**BLOCKED**\n"
                f"- reason: `{e['reason']}`\n"
                f"- gate: `{e['lens']}` (lens: `{e['agent']}`)\n"
                f"- attempted: `{e['attempted']}`\n"
                f"- observed: `{e['observed']}`\n"
                f"- next_action: {e['next_action']}\n"
                f"- retry: {e['retry_status']}"
            )
            for e in blocked_entries
        )
        body = (
            f"{GATE_LAUNCH_REFUSED_MARKER}\n"
            "**🤖 Apis — Ateles swarm, swarm dispatcher**\n\n"
            f"The following gate-owning lens(es) were refused at launch"
            f"{parent_ref} — no review ran, so there is no verdict to "
            f"evaluate:\n\n"
            f"{blocked_blocks}\n\n"
            "The affected `gate_status` field(s) therefore still read "
            "`pending`. This is **not** a verdict and **not** a write "
            "failure — the review itself never started. Merge stays "
            "withheld either way.\n\n"
            "Raised automatically (ateles#795 / PR #1181 ux review: a "
            "gate-owning lens refused at launch must carry the same "
            "reason/gate/attempted/observed/next_action contract as a failed "
            "sign_off, not the generic incomplete-panel notice)."
        )
        url = (
            f"https://api.github.com/repos/{t.repository}/issues/"
            f"{t.number}/comments"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    url,
                    params={
                        "per_page": 100,
                        "sort": "created",
                        "direction": "desc",
                    },
                    headers=self._github_headers(t.repository),
                )
                resp.raise_for_status()
                if any(
                    GATE_LAUNCH_REFUSED_MARKER in (c.get("body") or "")
                    for c in resp.json()
                ):
                    return  # already surfaced for this PR
                post = await client.post(
                    url, json={"body": body}, headers=self._github_headers(t.repository)
                )
                post.raise_for_status()
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] gate-launch-refusal comment failed for "
                f"{t.repository}#{t.number}: {exc}"
            )

    async def _handle_panel_auth_failure(self, t: SwarmTrigger, agent: str) -> None:
        """A panel agent's Claude call failed auth — surface it as infra, page operator.

        Posts a reframed PR comment (so the 401 isn't mistaken for a verdict) and
        sends a BLOCKER notification with the re-auth remediation. Idempotent on
        the comment via the Vanellus marker; best-effort, never raises.
        """
        log.error(
            f"[{DAEMON_NAME}] panel agent '{agent}' auth failure on "
            f"{t.repository}#{t.number} — Claude credential expired/invalid"
        )
        # Page the operator with the actionable fix.
        try:
            self.notifier.send(
                f"⚠️ Swarm review degraded: the {agent} panel agent can't "
                f"authenticate to Anthropic (401) on {t.repository}#{t.number}. "
                "PRs aren't being review-aggregated. Fix: set a long-lived "
                "ANTHROPIC_API_KEY in the Apis daemon env (com.ateles.apis plist "
                "or ateles-private/.env) and reload com.ateles.apis.",
                priority=Priority.BLOCKER,
                handler=DAEMON_NAME,
            )
        except Exception as exc:  # notifier must never crash the pipeline
            log.error(f"[{DAEMON_NAME}] re-auth notification failed: {exc}")
        # Post the reframed comment (dedup on the marker), best-effort.
        if not await self._require_github_write_credential(t.repository, "handle panel auth failure"):
            return
        url = (
            f"https://api.github.com/repos/{t.repository}/issues/"
            f"{t.number}/comments"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    url, params={"per_page": 100},
                    headers=self._github_headers(t.repository),
                )
                resp.raise_for_status()
                landed = await self._swarm_authored(t.repository, t.number, resp.json())
                if not vanellus_comment_missing([c.get("body", "") for c in landed]):
                    return  # an aggregation comment already landed
                post = await client.post(
                    url, json={"body": compose_auth_failure_comment(agent)},
                    headers=self._github_headers(t.repository),
                )
                post.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] posted auth-failure notice on "
                    f"{t.repository}#{t.number}"
                )
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] auth-failure comment failed for "
                f"{t.repository}#{t.number}: {exc}"
            )

    # Durable marker: a PR whose review was deferred by a self-clearing usage
    # limit or provider-capacity exhaustion. Carries the ISO resume time so the
    # sweep can re-dispatch it once capacity is expected to return.
    # Head-SHA-agnostic and restart-surviving, same substrate as the fix-round
    # counter. Distinct from _VANELLUS_COMMENT_MARKER so a deferral is NEVER
    # mistaken for an aggregation that ran.
    _REVIEW_DEFERRED_MARKER = "<!-- review-deferred-until:{iso} -->"
    _REVIEW_DEFERRED_RE = re.compile(r"<!-- review-deferred-until:([^ ]+) -->")

    # Rides in the same comment as a deferral marker when the deferral was a
    # Neotoma read failure: the consecutive count at one head, so the retry
    # bound survives restarts without a new store.
    _NEOTOMA_DEFERRAL_MARKER = (
        "<!-- review-deferred-neotoma attempt={attempt} head={head} -->"
    )
    _NEOTOMA_DEFERRAL_RE = re.compile(
        r"<!-- review-deferred-neotoma attempt=(\d+) head=([0-9a-f]*) -->"
    )
    # Any Neotoma deferral marker, readable or not: one that carries this
    # prefix but fails _NEOTOMA_DEFERRAL_RE has an unknown count.
    _NEOTOMA_DEFERRAL_PREFIX = "<!-- review-deferred-neotoma"

    # The same shape for a GitHub rate-limit deferral: its consecutive count at
    # one head, so that deferral is bounded too (failure_posture.md rule 5).
    _GITHUB_DEFERRAL_MARKER = (
        "<!-- review-deferred-github attempt={attempt} head={head} -->"
    )
    _GITHUB_DEFERRAL_RE = re.compile(
        r"<!-- review-deferred-github attempt=(\d+) head=([0-9a-f]*) -->"
    )
    _GITHUB_DEFERRAL_PREFIX = "<!-- review-deferred-github"

    async def _prior_neotoma_deferral_attempts(self, t: SwarmTrigger) -> int | None:
        """Consecutive Neotoma deferrals already recorded for this PR head."""
        return await self._prior_deferral_attempts(
            t, self._NEOTOMA_DEFERRAL_RE, self._NEOTOMA_DEFERRAL_PREFIX, "Neotoma"
        )

    async def _prior_github_deferral_attempts(self, t: SwarmTrigger) -> int | None:
        """Consecutive GitHub rate-limit deferrals already recorded for this PR head."""
        return await self._prior_deferral_attempts(
            t, self._GITHUB_DEFERRAL_RE, self._GITHUB_DEFERRAL_PREFIX, "GitHub"
        )

    async def _prior_deferral_attempts(
        self, t: SwarmTrigger, marker_re: re.Pattern, prefix: str, kind: str
    ) -> int | None:
        """Consecutive deferrals of one *kind* already recorded for this PR head.

        Read from the newest live deferral marker (the same last-write-wins walk
        the deferred sweep uses): 0 when there is none, when a verdict or a
        deferral of another kind followed it, or when it was for another head.
        None when any page of the comments cannot be read, or when the newest
        live marker of this kind has a count that cannot be parsed, so the
        caller fails closed.
        """
        head = _normalise_full_sha(t.head_sha)
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                # Every page: the newest marker sits on a later page once a
                # thread passes 100 comments, and a first-page count restarts
                # at zero there, so the bound would never be reached.
                raw, complete = await self._issue_comments_scan(
                    t.repository, t.number, client
                )
                if not complete:
                    raise RuntimeError("comment scan did not reach the last page")
                comments = await self._swarm_authored(t.repository, t.number, raw)
        except Exception as exc:
            log.warning(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: {kind} retry "
                f"count unreadable ({type(exc).__name__})"
            )
            return None
        attempts: int | None = 0
        for c in comments:
            body = c.get("body", "")
            if self._REVIEW_DEFERRED_RE.search(body):
                m = marker_re.search(body)
                if m:
                    attempts = int(m.group(1)) if m.group(2) == head else 0
                elif prefix in body:
                    # A marker of this kind whose count cannot be read: unknown,
                    # not zero, or a malformed latest marker would reopen
                    # retries an earlier marker had already exhausted.
                    attempts = None
                else:
                    attempts = 0  # a deferral of another kind
            elif _VANELLUS_COMMENT_MARKER in body:
                attempts = 0
        if attempts is None:
            log.warning(
                f"[{DAEMON_NAME}] {t.repository}#{t.number}: latest {kind} "
                "deferral marker has an unreadable retry count"
            )
        return attempts

    async def _handle_panel_session_limit(
        self,
        t: SwarmTrigger,
        parent: int | None,
        agent: str,
        stdout: str,
        stderr: str,
        *,
        reason: str = "usage limit",
        completed_lenses: tuple[str, ...] = (),
        failed_lenses: tuple[tuple[str, str], ...] = (),
    ) -> None:
        """Surface an incomplete review without fabricating a verdict.

        Usage limits, provider exhaustion, a Neotoma read that did not
        complete and a GitHub rate limit that outlasted the in-place retries
        get a durable retry marker because each can recover. The Neotoma and
        GitHub kinds are each bounded by ``APIS_NEOTOMA_RETRY_LIMIT``
        consecutive deferrals of that kind at one head, counted from a marker
        of the same shape; at the limit, or when the count cannot be read, the
        panel stops for attention naming Neotoma or GitHub rate limits (with
        the last ``Retry-After`` and ``X-RateLimit-Remaining`` values seen).
        Stale-head, execution, and unverified-verdict failures require
        attention and must not borrow that self-clearing copy.
        Successful and failed lens names remain visible on partial panels.
        Best-effort; never raises.
        """
        neotoma_attempt = 0
        if reason == NEOTOMA_TEMPORARILY_UNAVAILABLE:
            # Bounded: count consecutive Neotoma deferrals at this head from the
            # live deferral marker. Past the limit, or when the count cannot be
            # read, stop for operator attention and name Neotoma availability.
            limit = _neotoma_retry_limit()
            prior = await self._prior_neotoma_deferral_attempts(t)
            if prior is None or prior >= limit:
                reason = (
                    "Neotoma availability: the agent definition or policy "
                    "could not be read"
                    + (
                        f" after {limit} automatic retries"
                        if prior is not None
                        else " and the retry count could not be confirmed"
                    )
                )
            else:
                neotoma_attempt = prior + 1
        github_attempt = 0
        if reason == GITHUB_TEMPORARILY_RATE_LIMITED:
            # Bounded the same way, with the same limit: a rate limit that
            # never lifts must not defer and resume this panel forever.
            limit = _neotoma_retry_limit()
            prior = await self._prior_github_deferral_attempts(t)
            if prior is None or prior >= limit:
                retry_after, remaining = self._last_github_rate_limit_headers(
                    t.repository, t.number
                )
                reason = (
                    "GitHub rate limits: the pull request could not be read"
                    + (
                        f" after {limit} automatic retries"
                        if prior is not None
                        else " and the retry count could not be confirmed"
                    )
                    + f" (last Retry-After={retry_after}, "
                    f"X-RateLimit-Remaining={remaining})"
                )
            else:
                github_attempt = prior + 1
        attempt = neotoma_attempt or github_attempt
        auto_resume = reason in {
            "usage limit",
            "provider capacity exhausted",
            NEOTOMA_TEMPORARILY_UNAVAILABLE,
            GITHUB_TEMPORARILY_RATE_LIMITED,
        }
        iso = ""
        if auto_resume:
            if neotoma_attempt:
                delay = _neotoma_retry_delay_seconds(neotoma_attempt)
            elif reason == GITHUB_TEMPORARILY_RATE_LIMITED:
                delay = _GITHUB_RATE_LIMIT_DEFER_SECONDS
            else:
                delay = parse_limit_reset_delay(stdout, stderr)
            resume_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
            iso = resume_at.strftime("%Y-%m-%dT%H:%M:%SZ")
            log.warning(
                f"[{DAEMON_NAME}] {agent} panel on {t.repository}#{t.number} "
                f"hit {reason}; deferring review resume until {iso} (~{delay}s)"
                + (f". {cloud_only.NO_RESUME_NOTE}" if cloud_only.enabled() else "")
            )
        else:
            log.error(
                f"[{DAEMON_NAME}] {agent} panel on {t.repository}#{t.number} "
                f"stopped: {reason}; operator attention required"
            )

        completed_note = (
            " Completed lens results preserved: " + ", ".join(completed_lenses) + "."
            if completed_lenses
            else ""
        )
        failed_note = (
            " Missing lens results: "
            + ", ".join(f"{lens} ({failure})" for lens, failure in failed_lenses)
            + "."
            if failed_lenses
            else ""
        )
        try:
            if auto_resume and cloud_only.enabled():
                message = (
                    f"⚠️ Swarm review on {t.repository}#{t.number} paused: "
                    f"{reason}. {cloud_only.NO_RESUME_NOTE}"
                )
                priority = Priority.BLOCKER
            elif auto_resume:
                message = (
                    f"⏳ Swarm review on {t.repository}#{t.number} paused: "
                    f"{reason}; auto-resumes at {iso}"
                    + (
                        f" (retry {attempt} of {_neotoma_retry_limit()})"
                        if attempt
                        else ""
                    )
                    + ". No action needed."
                )
                priority = Priority.INFO
            else:
                message = (
                    f"⚠️ Swarm review on {t.repository}#{t.number} stopped: "
                    f"{reason}. Operator attention is required."
                )
                priority = Priority.BLOCKER
            self.notifier.send(
                message + completed_note + failed_note,
                priority=priority,
                handler=DAEMON_NAME,
            )
        except Exception as exc:
            log.error(f"[{DAEMON_NAME}] review-incomplete notice failed: {exc}", exc_info=True)

        if not await self._require_github_write_credential(t.repository, "handle panel session limit"):
            return
        detail = completed_note + failed_note
        if neotoma_attempt:
            status_copy = (
                "The agent was not run without its definition and policy. The "
                "review will resume automatically once Neotoma answers again "
                f"(scheduled ~`{iso}`, retry {neotoma_attempt} of "
                f"{_neotoma_retry_limit()}); no operator action is required."
            )
            marker = (
                self._REVIEW_DEFERRED_MARKER.format(iso=iso)
                + "\n"
                + self._NEOTOMA_DEFERRAL_MARKER.format(
                    attempt=neotoma_attempt, head=_normalise_full_sha(t.head_sha)
                )
                + "\n"
            )
        elif github_attempt:
            status_copy = (
                "The review will resume automatically once GitHub's rate limit "
                f"lifts (scheduled ~`{iso}`, retry {github_attempt} of "
                f"{_neotoma_retry_limit()}); no operator action is required."
            )
            marker = (
                self._REVIEW_DEFERRED_MARKER.format(iso=iso)
                + "\n"
                + self._GITHUB_DEFERRAL_MARKER.format(
                    attempt=github_attempt, head=_normalise_full_sha(t.head_sha)
                )
                + "\n"
            )
        elif auto_resume:
            status_copy = (
                "The review will resume automatically when capacity is expected "
                f"to return (scheduled ~`{iso}`); no operator action is required."
            )
            marker = self._REVIEW_DEFERRED_MARKER.format(iso=iso) + "\n"
        else:
            status_copy = (
                "Operator attention is required before a current-head review is "
                "run again."
            )
            marker = ""
        if auto_resume and cloud_only.enabled():
            # The marker stays, so the sweep can resume the panel with the mode off.
            status_copy = cloud_only.NO_RESUME_NOTE
        body = (
            marker
            + f"{attribution_header('apis', 'swarm dispatcher')}\n\n"
            + f"⚠️ **Review incomplete — {reason}.** The `{agent}` review did "
            + "not complete. This is **not** a verdict."
            + detail
            + " "
            + status_copy
            + "\n\n_Posted by the Apis dispatcher — distinct from a `vanellus-"
            + "aggregation` verdict on purpose, so an incomplete review is never "
            + "mistaken for a completed one._"
        )
        url = f"https://api.github.com/repos/{t.repository}/issues/{t.number}/comments"
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                # ADVANCE, don't skip: a still-limited re-run must move the reset
                # time forward, or the sweep would keep re-dispatching every pass
                # (Loxia #264 review). Delete any prior deferral markers, then
                # post the fresh one carrying the NEW reset ISO. Deleting first
                # also keeps the "latest live marker" invariant the sweep relies
                # on unambiguous.
                # Every page, so a marker past the first 100 comments is
                # removed too and never outlives the fresh one.
                # A failed page raises and skips the post below. Hitting the
                # page cap still posts: the fresh marker is the newest, which
                # is the one the last-write-wins sweep reads.
                existing, complete = await self._issue_comments_scan(
                    t.repository, t.number, client
                )
                if not complete:
                    log.warning(
                        f"[{DAEMON_NAME}] {t.repository}#{t.number}: deferral "
                        "markers past the comment page cap were not removed"
                    )
                for c in existing:
                    if self._REVIEW_DEFERRED_RE.search(c.get("body", "")):
                        del_url = (
                            f"https://api.github.com/repos/{t.repository}/issues/"
                            f"comments/{c.get('id')}"
                        )
                        try:
                            d = await client.delete(
                                del_url, headers=self._github_headers(t.repository)
                            )
                            d.raise_for_status()
                        except Exception as exc:
                            log.warning(
                                f"[{DAEMON_NAME}] could not delete stale deferral "
                                f"marker {c.get('id')} on {t.repository}#{t.number} "
                                f"({exc}); posting fresh marker anyway"
                            )
                post = await client.post(
                    url, json={"body": body},
                    headers=self._github_headers(t.repository),
                )
                post.raise_for_status()
                log.info(
                    f"[{DAEMON_NAME}] posted review-incomplete notice on "
                    f"{t.repository}#{t.number}"
                    + (f" (resume {iso})" if auto_resume else "")
                )
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] deferral comment failed for "
                f"{t.repository}#{t.number}: {exc}"
            )

    async def _post_missing_vanellus_comment(
        self,
        t: SwarmTrigger,
        result: SkillResult,
        *,
        reviewed_head: str | None = None,
    ) -> None:
        """Post Vanellus's aggregated verdict as a PR comment when its own gh
        call failed to land it (mirrors _post_missing_panel_comments for the
        aggregation step, ateles#127).

        Checks whether the PR already has a Vanellus aggregation comment (by
        looking for ``_VANELLUS_COMMENT_MARKER`` in existing comment bodies).
        If missing AND the skill run produced stdout, the dispatcher posts the
        captured text as a fallback comment.  Best-effort — never raises.

        Dedup: if Vanellus's own comment DID land (marker present), this
        method returns without posting, so no duplicate is ever created.
        """
        if not result.stdout:
            log.debug(
                f"[{DAEMON_NAME}] Vanellus produced no stdout for "
                f"{t.repository}#{t.number} — fallback skipped"
            )
            return

        if not await self._require_github_write_credential(
            t.repository, "post missing vanellus comment", detail=f"{t.repository}#{t.number}"
        ):
            return
        answer = await self._reviewer_text_answer(t, "Vanellus fallback comment")
        if not answer.may_post_reviewer_text:
            return

        url = (
            f"https://api.github.com/repos/{t.repository}/issues/"
            f"{t.number}/comments"
        )
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                resp = await client.get(
                    url,
                    params={"per_page": 100},
                    headers=self._github_headers(t.repository),
                )
                resp.raise_for_status()
                landed = await self._swarm_authored(t.repository, t.number, resp.json())
                bodies = [c.get("body", "") for c in landed]
                head_sha = _normalise_full_sha(
                    reviewed_head if reviewed_head is not None else t.head_sha
                )
                if not head_sha and reviewed_head is None:
                    head_sha = _normalise_full_sha((await self._pr_head_sha(t)) or "")
                if not head_sha:
                    log.warning(
                        f"[{DAEMON_NAME}] current head unavailable — Vanellus "
                        f"fallback skipped for {t.repository}#{t.number} rather "
                        "than posting an unpinned aggregation"
                    )
                    return
                if not vanellus_comment_missing(bodies, head_sha=head_sha):
                    log.debug(
                        f"[{DAEMON_NAME}] Vanellus aggregation comment already "
                        f"present on {t.repository}#{t.number} — no fallback needed"
                    )
                    return
                fallback_verdict = parse_review_verdict(result.stdout)
                block_kind = None
                if body_has_blocking_findings(result.stdout) or fallback_verdict == "request_changes":
                    block_kind = "content"
                elif fallback_verdict == "blocked":
                    block_kind = "process"

                async def send(body: str) -> None:
                    post = await client.post(
                        url,
                        json={"body": body},
                        headers=self._github_headers(t.repository),
                    )
                    post.raise_for_status()

                if not await self._publish_reviewer_text(
                    t, "Vanellus fallback comment",
                    lambda: compose_vanellus_fallback_comment(
                        result.stdout, head_sha, block_kind
                    ),
                    send,
                ):
                    return
                log.info(
                    f"[{DAEMON_NAME}] posted fallback Vanellus aggregation "
                    f"comment on {t.repository}#{t.number}"
                )
        except Exception as exc:
            log.error(
                f"[{DAEMON_NAME}] Vanellus fallback comment failed for "
                f"{t.repository}#{t.number}: {exc}"
            )

    async def _store_merge_checkpoint(
        self, t: SwarmTrigger, parent: int | None, lenses: list[str]
    ) -> None:
        """Blocking checkpoint at the pr_review→merge boundary (ateles#80).

        Phase H1 note: this checkpoint is the pre_merge boundary defined in
        docs/swarm_hitl_checkpoints_design.md.  The release path (no-deadlock
        requirement per the design) is the /approve operator command handled by
        _handle_approve — it resolves the checkpoint_brief and hands back to
        Vanellus.  /reject stops the held action; /hold parks without resolving.

        After filing the checkpoint_brief, the operator is also requested as a
        PR reviewer (best-effort, non-fatal) so the pending merge surfaces in
        their "Review requested" GitHub queue.  Assignment is SURFACING;
        checkpoint_brief + block is ENFORCEMENT.
        """
        entities = [
            {
                "entity_type": "checkpoint_brief",
                "title": f"Merge approval: {t.repository}#{t.number}",
                "checkpoint_kind": "pr_merge",
                "blocking": True,
                "subject_ref": f"{t.repository}#{t.number}",
                "parent_issue": parent,
                "body": (
                    f"PR {t.html_url} has completed panel review "
                    f"(lenses: {', '.join(lenses) or 'GHA baseline only'}). "
                    "Vanellus aggregated verdicts but merge is operator-"
                    "gated (APIS_AUTONOMY_AUTO_MERGE=0). "
                    f"Release this checkpoint with {_APPROVE_CMD} (resolves + "
                    f"hands back to Vanellus) or {_REJECT_CMD} <reason> (stops). "
                    f"{_HOLD_CMD} parks without resolving."
                ),
                "status": "open",
            }
        ]
        await self._store_entities(
            entities,
            idempotency_key=(
                f"merge-checkpoint-{t.repository}-{t.number}-{t.delivery_id}-"
                f"{content_digest(entities)}"
            ),
        )

        # Request the operator as PR reviewer so the pending merge surfaces in
        # their "Review requested" queue (Phase H1, design §"Native GitHub operator
        # assignment").  Best-effort: if this fails the checkpoint still blocks.
        await self._request_operator_reviewer(t)
