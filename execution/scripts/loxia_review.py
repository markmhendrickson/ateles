#!/usr/bin/env python3
"""
Loxia — External PR review agent.

Loxia genus: crossbills. T4 invocable via GHA — reviews PRs against the
ateles mirror files and posts a structured review comment.

Promotion path:
  GHA invokes the same provider routing and cooldown mechanism as daemon roles
  Phase 5+:  Promote to named T3 if Neotoma attribution or SSE is needed

Review checklist:
  - Changed files match declared scope (no scope creep)
  - No secrets or credentials in diff
  - Coding style consistent with surrounding code
  - CLAUDE.md / gitleaks allowlist updated if needed
  - Ruff/yamllint issues (surface, don't block)

Environment variables (set by GHA workflow):
  APIS_REVIEW_MODELS    JSON map of explicitly qualified provider/model pairs
  GITHUB_TOKEN          GHA token for posting PR comments
  LOXIA_PR_NUMBER       PR number to review
  LOXIA_REPO            GitHub repo slug (owner/repo)
  LOXIA_DRY_RUN         "true" to print without posting
  LOXIA_HEAD_SHA        HEAD commit SHA of the PR
  NEOTOMA_BEARER_TOKEN  (optional) for filing Neotoma issues on findings
  NEOTOMA_BASE_URL      (optional) Neotoma API base URL
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

# ── Config ────────────────────────────────────────────────────────────────────

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
PR_NUMBER = os.environ.get("LOXIA_PR_NUMBER", "")
REPO = os.environ.get("LOXIA_REPO", "")
DRY_RUN = os.environ.get("LOXIA_DRY_RUN", "false").lower() == "true"
HEAD_SHA = os.environ.get("LOXIA_HEAD_SHA", "")
# Ref holding the PR head as fetched data. The working tree is the trusted base
# checkout; the PR's changes are only ever read through git, never executed.
HEAD_REF = os.environ.get("LOXIA_HEAD_REF", "HEAD")

NEOTOMA_BEARER_TOKEN = os.environ.get("NEOTOMA_BEARER_TOKEN", "")
NEOTOMA_BASE_URL = os.environ.get(
    "NEOTOMA_BASE_URL", "https://neotoma.markmhendrickson.com"
).rstrip("/")

GITHUB_API_URL = "https://api.github.com"

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
from lib.daemon_runtime import private_review  # noqa: E402

MAX_DIFF_CHARS = 40_000  # truncate large diffs to stay within context


# ── Domain routing ─────────────────────────────────────────────────────────────
#
# Reuse Apis's single source of truth (execution/daemons/apis/routing.py) for
# path → domain-owning-agent mapping rather than forking the patterns. Loaded by
# file path because the repo has no package __init__ files. Best-effort: if the
# module can't be loaded, Loxia still runs as the baseline reviewer.


def _load_resolve_reviewers():
    """Return routing.resolve_reviewers, or a no-op fallback on import failure."""
    routing_path = (
        Path(__file__).resolve().parents[1] / "daemons" / "apis" / "routing.py"
    )
    try:
        spec = importlib.util.spec_from_file_location("apis_routing", routing_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"no spec for {routing_path}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.resolve_reviewers
    except Exception as exc:  # pragma: no cover - defensive
        print(f"[loxia] routing module unavailable ({exc}) — baseline review only")
        return lambda _paths: []


resolve_reviewers = _load_resolve_reviewers()


# ── Git diff ──────────────────────────────────────────────────────────────────


_GIT_DATA_FLAGS = ["--no-ext-diff", "--no-textconv"]


def get_pr_diff() -> str:
    """
    Get the diff for the current PR by comparing the PR head ref to its
    merge-base with main. Falls back to `git diff <head>~1` if merge-base fails.
    """
    try:
        base = subprocess.check_output(
            ["git", "merge-base", "origin/main", HEAD_REF],
            text=True,
        ).strip()
        diff = subprocess.check_output(
            ["git", "diff", *_GIT_DATA_FLAGS, base, HEAD_REF],
            text=True,
        )
        return diff[:MAX_DIFF_CHARS]
    except subprocess.CalledProcessError:
        pass

    try:
        diff = subprocess.check_output(
            ["git", "diff", *_GIT_DATA_FLAGS, f"{HEAD_REF}~1", HEAD_REF], text=True
        )
        return diff[:MAX_DIFF_CHARS]
    except subprocess.CalledProcessError:
        return "(could not retrieve diff)"


def get_changed_files() -> list[str]:
    """Return list of files changed in this PR."""
    try:
        base = subprocess.check_output(
            ["git", "merge-base", "origin/main", HEAD_REF],
            text=True,
        ).strip()
        out = subprocess.check_output(
            ["git", "diff", *_GIT_DATA_FLAGS, "--name-only", base, HEAD_REF],
            text=True,
        )
        return [f.strip() for f in out.splitlines() if f.strip()]
    except subprocess.CalledProcessError:
        return []


# ── Shared, subscription-backed inference ─────────────────────────────────────

class ReviewError(RuntimeError):
    """No qualified provider produced a review; never a review verdict."""


class ReviewCapacityRefused(ReviewError):
    """The dispatcher refused to launch any provider for capacity reasons.

    Raised only when the result is not ok, carries ``cooled_until`` AND has no
    ``attempted_providers``. ``cooled_until`` alone is not proof that nothing
    ran: skill_runner also sets it after launched providers failed and cooled
    the pool, and that case has attempts. The pre-launch refusals (usage gate,
    all-providers cooling window) return before any attempt is recorded. A
    Fly cost/queue refusal inside an attempt does record the attempt, so it
    stays a plain failure (fail closed). The retry time is an opportunity, not
    proof capacity recovers. Still a ReviewError, so never a verdict.
    """

    def __init__(self, message: str, retry_at: str):
        super().__init__(message)
        self.retry_at = retry_at


class ReviewOutcome(Enum):
    """Per-reviewer result. Only REVIEWED carries a verdict; only FAILED fails
    the job. NOT_RUN_CAPACITY is neither an approval nor a failure."""

    REVIEWED = "reviewed"
    NOT_RUN_CAPACITY = "not_run_capacity"
    FAILED = "failed"


def call_review(prompt: str, *, role: str) -> str:
    daemon_dir = Path(__file__).resolve().parents[1] / "daemons" / "apis"
    if str(daemon_dir) not in sys.path:
        sys.path.insert(0, str(daemon_dir))
    from skill_runner import run_review_prompt

    result = asyncio.run(run_review_prompt(
        role=role, prompt=prompt, pr=f"{REPO}#{PR_NUMBER}",
    ))
    print(f"[{role}] provider={result.provider or 'none'}; attempts={','.join(result.attempted_providers) or 'none'}")
    if not result.ok or not result.stdout.strip():
        retry_at = getattr(result, "cooled_until", "")
        if not result.ok and retry_at and not tuple(result.attempted_providers or ()):
            raise ReviewCapacityRefused(result.error or "dispatch refused for capacity", retry_at)
        raise ReviewError(result.error or "No qualified provider returned a review")
    return result.stdout


# ── GitHub comment ─────────────────────────────────────────────────────────────


def review_comment_marker(reviewer: "Reviewer") -> str:
    """Stable per-reviewer marker so a re-run updates that reviewer's prior
    comment in place instead of stacking a new one per push. Matches the
    `## {display} Review {emoji}` heading the prompt scaffold emits, so each
    of Loxia/Monedula/Gorilla owns exactly one live comment per PR."""
    return f"## {reviewer.display} Review {reviewer.emoji}"


def _github_headers() -> dict:
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }


def find_existing_review_comment(marker: str) -> int | None:
    """Return the id of the most recent review comment carrying `marker` on
    this PR, if any.

    Matched by marker rather than author so it works whether the comment was
    posted by github-actions[bot] or a machine account, and so each reviewer
    only ever matches its own comment."""
    url = (
        f"{GITHUB_API_URL}/repos/{REPO}/issues/{PR_NUMBER}/comments"
        "?per_page=100"
    )
    req = urllib.request.Request(url, headers=_github_headers(), method="GET")
    req.add_header("User-Agent", "ateles-neotoma-sync/1.0")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            comments = json.loads(resp.read())
    except (urllib.error.URLError, json.JSONDecodeError) as exc:
        print(f"[loxia] Could not list comments (will POST fresh): {exc}",
              file=sys.stderr)
        return None
    matches = [c for c in comments if marker in (c.get("body") or "")]
    return matches[-1]["id"] if matches else None


def post_github_comment(body: str, marker: str | None = None) -> None:
    """Post a fresh legacy review record; these comments have no head pin."""
    if not GITHUB_TOKEN or not PR_NUMBER or not REPO:
        print("[loxia] Cannot post comment — missing GITHUB_TOKEN/PR_NUMBER/REPO")
        return

    url = f"{GITHUB_API_URL}/repos/{REPO}/issues/{PR_NUMBER}/comments"
    method, action = "POST", "posted"

    req = urllib.request.Request(
        url,
        data=json.dumps({"body": body}).encode(),
        headers=_github_headers(),
        method=method,
    )
    req.add_header("User-Agent", "ateles-neotoma-sync/1.0")

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read())
            print(f"[loxia] Comment {action}: {result.get('html_url', '(no url)')}")
    except urllib.error.URLError as exc:
        print(f"[loxia] Failed to {action[:-1]} comment: {exc}", file=sys.stderr)


# ── Neotoma issue filing ───────────────────────────────────────────────────────


def file_neotoma_issue(title: str, body: str, agent: str = "loxia") -> None:
    """
    File a Neotoma issue for a significant finding, attributed to the reviewing
    agent. audience=agent, severity=medium. Best-effort; never blocks the review.
    """
    if not NEOTOMA_BEARER_TOKEN:
        return

    payload = {
        "entity_type": "issue",
        "canonical_name": f"issue:{agent}:pr{PR_NUMBER}:{HEAD_SHA[:8]}",
        "snapshot": {
            "title": title,
            "body": body,
            "audience": "agent",
            "severity": "medium",
            "kind": "code_review",
            "source": f"{agent}:pr{PR_NUMBER}",
            "reviewer": agent,
            "repository": REPO,
        },
    }

    req = urllib.request.Request(
        f"{NEOTOMA_BASE_URL}/observations",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {NEOTOMA_BEARER_TOKEN}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    req.add_header("User-Agent", "ateles-neotoma-sync/1.0")

    try:
        with urllib.request.urlopen(req, timeout=15):
            print(f"[loxia] Neotoma issue filed: {title}")
    except urllib.error.URLError as exc:
        print(f"[loxia] Failed to file Neotoma issue: {exc}", file=sys.stderr)


# ── Reviewers ──────────────────────────────────────────────────────────────────
#
# Loxia is the universal baseline reviewer, run on every PR. Domain reviewers are
# appended when the PR touches their domain (routing.resolve_reviewers). Each
# reviewer contributes its own checklist + findings legend; everything else (the
# diff scaffold, output structure, attribution footer) is shared.


@dataclass(frozen=True)
class Reviewer:
    skill: str  # routing key returned by resolve_reviewers, e.g. "monedula"
    display: str  # heading name, e.g. "Loxia"
    emoji: str
    persona: str  # one-line role description injected into the prompt intro
    checklist: str  # numbered "assess each item" block
    findings: str  # the "### Findings" legend bullets


PROMPT_SCAFFOLD = """\
You are {persona}. Review the following pull request diff for the ateles \
repository (a public mirror of a Neotoma-canonical agent swarm) and produce a \
structured review comment.

Repository: {repo}
PR number: #{pr_number}
Changed files: {changed_files}

Diff (truncated to {max_diff_chars} chars if large):
```diff
{diff}
```

Review checklist — assess each item:
{checklist}

Output format — use this exact structure:
## {display} Review {emoji}

**Verdict**: APPROVE | REQUEST_CHANGES | COMMENT

### Summary
<1–3 sentences>

### Findings
<bullet list — only include non-empty categories>
{findings}

### Recommendations
<optional — only if REQUEST_CHANGES>

---
*{display} automated review · commit {head_sha}*
"""


LOXIA = Reviewer(
    skill="loxia",
    display="Loxia",
    emoji="🪶",
    persona="Loxia, a generalist PR review agent",
    checklist="""\
1. **Scope** — do changed files match a coherent, focused purpose? Flag scope creep.
2. **Secrets** — any API keys, tokens, passwords, IBANs, or personal data in the diff?
3. **gitleaks** — if new daemon/script files added that reference env var names \
(BEARER_TOKEN, API_KEY, etc.), is .gitleaks.toml allowlist updated?
4. **Linting** — obvious ruff / yamllint / shellcheck issues visible in the diff?
5. **Pattern consistency** — new daemons should follow the T3 startup pattern \
(AgentLoader → AAuthSigner → Notifier → work loop). New scripts should use httpx \
or stdlib urllib (not requests). Flag deviations.
6. **CLAUDE.md** — if new public files added, does CLAUDE.md need updating?""",
    findings="""\
- 🔴 **Secrets**: <finding or "none detected">
- 🟡 **Scope**: <finding or "focused">
- 🟡 **gitleaks**: <finding or "allowlist updated / not needed">
- 🟢 **Linting**: <finding or "no issues visible">
- 🟢 **Pattern**: <finding or "follows T3 pattern">
- 🟢 **Docs**: <finding or "no doc updates needed">""",
)


MONEDULA = Reviewer(
    skill="monedula",
    display="Monedula",
    emoji="🪙",
    persona=(
        "Monedula, the finance-domain agent, reviewing only the "
        "finance/payment-relevant parts of this PR"
    ),
    checklist="""\
1. **Hardcoded payee data** — any literal IBAN, account number, wallet address, \
amount, or contact detail in the diff? These MUST be read from env or parquet, \
never hardcoded. Flag every literal.
2. **Payment profiles** — new/changed payment logic should resolve payee + \
account data from Neotoma payment_profile entities or parquet/env, not inline \
constants.
3. **Yoga payments** — must NEVER set a memo / OP_RETURN. Flag any `memo=` on a \
yoga payment path.
4. **Yoga / therapy tasks** — must NEVER be marked completed; only `due_date` is \
updated. Flag any status→done transition on those task types.
5. **Idempotency / safety** — payment execution paths should be idempotent and \
guard against double-send. Flag missing idempotency keys or retry-without-guard.""",
    findings="""\
- 🔴 **Hardcoded payee data**: <finding or "none — reads from env/parquet">
- 🔴 **Yoga memo / OP_RETURN**: <finding or "no memo on yoga path">
- 🟡 **Payment profiles**: <finding or "resolved from entities/parquet">
- 🟡 **Yoga/therapy completion**: <finding or "due_date-only, never completed">
- 🟢 **Idempotency**: <finding or "guarded">""",
)


GORILLA = Reviewer(
    skill="gorilla",
    display="Gorilla",
    emoji="🦍",
    persona=(
        "Gorilla, the health & fitness agent, reviewing only the "
        "health/fitness-relevant parts of this PR"
    ),
    checklist="""\
1. **Special-category health data** — any literal biomarker, body metric, \
medical condition, medication, or other RGPD Art. 9 health datum committed in \
the diff? These MUST come from parquet / the operator's Neotoma data, never \
inlined. Flag every literal.
2. **Data minimization** — per CLAUDE.md people-data rules, durable records keep \
only what serves the relationship/analysis; incidental sensitive disclosures are \
summarized, not transcribed verbatim. Flag over-capture.
3. **Grounded in own data** — health/fitness logic reads from the operator's \
logged Neotoma data, not fabricated, hardcoded, or assumed values.
4. **Units & correctness** — workout/fitness math (weights, reps, sets, dates, \
kg/lb units) consistent and sane. Flag unit mismatches or off-by-one date logic.
5. **No medical overreach** — stays within logged-data analysis; no diagnostic \
or prescriptive medical claims beyond Gorilla's grounded scope.""",
    findings="""\
- 🔴 **Health data (Art. 9)**: <finding or "none — reads from parquet/Neotoma">
- 🟡 **Data minimization**: <finding or "minimal / no over-capture">
- 🟡 **Grounded in own data**: <finding or "reads logged data, not hardcoded">
- 🟢 **Units & correctness**: <finding or "consistent">
- 🟢 **Medical scope**: <finding or "within grounded scope">""",
)


# Domain skill → Reviewer. Extend this map as domain agents are onboarded; a
# skill resolve_reviewers() returns without an entry here is skipped (logged).
DOMAIN_REVIEWERS: dict[str, Reviewer] = {
    "monedula": MONEDULA,
    "gorilla": GORILLA,
}


def select_reviewers(changed_files: list[str]) -> list[Reviewer]:
    """Loxia (baseline) plus any registered domain reviewer whose domain the PR
    touches. Order-stable: Loxia first, then domains in routing order."""
    reviewers: list[Reviewer] = [LOXIA]
    for skill in resolve_reviewers(changed_files):
        reviewer = DOMAIN_REVIEWERS.get(skill)
        if reviewer:
            reviewers.append(reviewer)
        else:
            print(
                f"[loxia] domain '{skill}' has no registered reviewer yet — "
                "skipping (Loxia still covers it)"
            )
    return reviewers


def build_prompt(reviewer: Reviewer, diff: str, changed_files: list[str]) -> str:
    return PROMPT_SCAFFOLD.format(
        persona=reviewer.persona,
        display=reviewer.display,
        emoji=reviewer.emoji,
        checklist=reviewer.checklist,
        findings=reviewer.findings,
        repo=REPO,
        pr_number=PR_NUMBER,
        changed_files=", ".join(changed_files) if changed_files else "(none)",
        max_diff_chars=MAX_DIFF_CHARS,
        diff=diff,
        head_sha=HEAD_SHA[:12] if HEAD_SHA else "unknown",
    )


# ── Main ──────────────────────────────────────────────────────────────────────


def reviewer_text_answer() -> "private_review.Answer":
    """The private-review answer for this run's PR; never raises.

    PRIVATE, UNKNOWN, an exception, or a PR number that is not an integer all
    withhold reviewer text."""
    try:
        number = int(PR_NUMBER)
        answer = private_review.private_review_status(REPO, number)
    except Exception as exc:  # noqa: BLE001 — an unreadable answer is UNKNOWN
        return private_review.Answer(
            private_review.UNKNOWN, f"flag lookup raised {type(exc).__name__}"
        )
    if not isinstance(answer, private_review.Answer):
        return private_review.Answer(private_review.UNKNOWN, "flag lookup gave no answer")
    return answer


def run_reviewer(
    reviewer: Reviewer, diff: str, changed_files: list[str]
) -> ReviewOutcome:
    """Build the prompt, route inference, and (unless dry-run) post the comment and
    file a Neotoma issue on REQUEST_CHANGES — all attributed to this reviewer.

    Returns REVIEWED if a real review was produced. A failure posts a
    clearly-marked "review could not run" comment (so the PR shows the reviewer
    is broken, not silently absent) and returns FAILED, so the caller exits
    non-zero. A capacity refusal by the dispatcher (nothing ran) posts the same
    kind of comment plus a GitHub Actions warning and returns
    NOT_RUN_CAPACITY, which does not fail the job and is never an approval.
    """
    prompt = build_prompt(reviewer, diff, changed_files)
    print(f"[{reviewer.skill}] Routing review across qualified providers...")
    try:
        review = call_review(prompt, role=reviewer.skill)
    except ReviewCapacityRefused as exc:
        sha = HEAD_SHA[:12] or "unknown"
        print(f"[{reviewer.skill}] REVIEW NOT RUN (capacity): {exc}", file=sys.stderr)
        # GitHub Actions workflow command: a visible warning annotation.
        print(
            f"::warning title={reviewer.display} review did not run::"
            f"The dispatcher refused the review before any provider ran; "
            f"capacity may return after {exc.retry_at}, which is not a "
            f"guarantee. If capacity stays unknown, the provider credentials "
            f"this workflow uses may need repair; waiting alone will not fix "
            f"that. This is not an approval."
        )
        if not DRY_RUN:
            refusal_body = (
                f"{review_comment_marker(reviewer)}\n\n"
                f"⚠️ **Review could not run** — {reviewer.display} did not "
                f"produce a verdict for commit `{sha}`.\n\n"
                f"Reason: `{exc}`\n\n"
                f"This is NOT an approval. The review was refused for capacity "
                f"before any provider ran, which a change to this PR cannot fix, so "
                f"it is reported as a warning rather than failing the check. "
                f"Capacity may return after {exc.retry_at}, but that time is an "
                f"opportunity, not proof of recovery. If capacity stays "
                f"unknown, the provider credentials this workflow uses may need "
                f"repair, and waiting alone will not fix that. Re-run to get a "
                f"verdict."
            )
            post_github_comment(refusal_body, marker=review_comment_marker(reviewer))
        return ReviewOutcome.NOT_RUN_CAPACITY
    except ReviewError as exc:
        print(f"[{reviewer.skill}] REVIEW FAILED: {exc}", file=sys.stderr)
        if not DRY_RUN:
            failure_body = (
                f"{review_comment_marker(reviewer)}\n\n"
                f"⚠️ **Review could not run** — {reviewer.display} did not "
                f"produce a verdict for commit `{HEAD_SHA[:12] or 'unknown'}`.\n\n"
                f"Reason: `{exc}`\n\n"
                f"This is NOT an approval. The check fails so the missing review "
                f"is visible; re-run once the cause is resolved."
            )
            post_github_comment(failure_body, marker=review_comment_marker(reviewer))
        return ReviewOutcome.FAILED

    # Read once per publication attempt, before the review text reaches the
    # PR or this job's (public) log. Only PUBLIC publishes it.
    answer = reviewer_text_answer()
    if not answer.may_post_reviewer_text:
        print(
            f"[{reviewer.skill}] private review {answer.status} "
            f"({answer.reason}): review text not posted or printed"
        )
        if answer.is_private:
            if not DRY_RUN and "REQUEST_CHANGES" in review:
                file_neotoma_issue(
                    title=f"{reviewer.display}: PR #{PR_NUMBER} requests changes",
                    body=f"Head SHA: {HEAD_SHA}\n\nReview:\n\n{review}",
                    agent=reviewer.skill,
                )
            return ReviewOutcome.REVIEWED
        # UNKNOWN: nothing published, and the check stays red so the missing
        # review is visible rather than read as an approval.
        return ReviewOutcome.FAILED

    print("\n" + "=" * 60)
    print(review)
    print("=" * 60 + "\n")

    if DRY_RUN:
        print(f"[{reviewer.skill}] DRY RUN — not posting comment or filing issue")
        return ReviewOutcome.REVIEWED

    # The read at the sink: the answer above gated the log print; the comment
    # write asks again so a flag added since then withholds the text.
    again = reviewer_text_answer()
    if not again.may_post_reviewer_text:
        print(
            f"[{reviewer.skill}] private review {again.status} "
            f"({again.reason}) at the post: review text not posted"
        )
        return ReviewOutcome.REVIEWED if again.is_private else ReviewOutcome.FAILED
    post_github_comment(review, marker=review_comment_marker(reviewer))

    if "REQUEST_CHANGES" in review:
        file_neotoma_issue(
            title=f"{reviewer.display}: PR #{PR_NUMBER} requests changes",
            body=(
                f"{reviewer.display} automated review found issues in PR "
                f"#{PR_NUMBER} ({REPO}).\n\nHead SHA: {HEAD_SHA}\n\n"
                f"Review:\n\n{review}"
            ),
            agent=reviewer.skill,
        )
    return ReviewOutcome.REVIEWED


def main() -> None:
    daemon_dir = Path(__file__).resolve().parents[1] / "daemons" / "apis"
    if str(daemon_dir) not in sys.path:
        sys.path.insert(0, str(daemon_dir))
    import model_tiering

    run_id = os.environ.get("GITHUB_RUN_ID", "unknown-run")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    model_tiering.set_process_caller(
        "daemon", f"loxia {REPO}#{PR_NUMBER} run {run_id}/{attempt}"
    )
    if not PR_NUMBER:
        print("[loxia] LOXIA_PR_NUMBER not set — nothing to review", file=sys.stderr)
        sys.exit(1)

    print(f"[loxia] Reviewing PR #{PR_NUMBER} in {REPO} (dry_run={DRY_RUN})")

    diff = get_pr_diff()
    changed_files = get_changed_files()

    reviewers = select_reviewers(changed_files)
    print(
        f"[loxia] Reviewers: {', '.join(r.display for r in reviewers)} "
        f"({len(changed_files)} changed files)"
    )

    # Track whether every selected reviewer produced a real review. If any
    # failed to (auth/credit/network/empty response), exit non-zero so the
    # GHA check is red/failed rather than a false green — a review that
    # reviewed nothing must never look merge-ready. (A completed review that
    # requests changes is posted and filed but does not fail the job; only a
    # review that could not run does.) A capacity refusal before any provider ran is the
    # one exception: it is reported (comment + warning annotation), not failed,
    # because no change to the PR can fix it; it is never counted as approval.
    outcomes = {
        reviewer.display: run_reviewer(reviewer, diff, changed_files)
        for reviewer in reviewers
    }
    failed = [name for name, o in outcomes.items() if o is ReviewOutcome.FAILED]
    not_run = [
        name for name, o in outcomes.items() if o is ReviewOutcome.NOT_RUN_CAPACITY
    ]
    if not_run:
        print(
            f"[loxia] {len(not_run)} reviewer(s) refused for capacity and did "
            f"not run: {', '.join(not_run)} — reported, not failed; no approval.",
            file=sys.stderr,
        )

    if failed:
        print(
            f"[loxia] {len(failed)} reviewer(s) failed to produce a review: "
            f"{', '.join(failed)} — failing the job.",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
