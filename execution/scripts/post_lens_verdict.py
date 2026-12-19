#!/usr/bin/env python3
"""
execution/scripts/post_lens_verdict.py — post ONE lens verdict on ONE PR of ANY
repo, in exactly the form `approve_pr_as_app.py` reads.

A session that runs the bootstrap merge path by hand (docs/infrastructure/app_merge_path.md)
runs each lens as an independent subagent, then needs each verdict on the PR as
a comment the approval tool will accept: a head marker line
(`swarm_dispatch.compose_lens_review_marker`), the lens's attribution header,
its verdict line, the findings, posted by an identity the swarm admits as a lens
author (`lens_authors`). This tool does that, and nothing else. It needs no
daemon: no dispatcher, Apis or gate process is involved.

Usage:
    python3 execution/scripts/post_lens_verdict.py --repo <owner/name> --pr <n> \\
        --lens <pm|arch|ux|qa|security|...> --body-file <file> \\
        --head <40-hex sha the lens reviewed> [--token-env NAME] [--dry-run]

The body file is the lens's reply: the attribution header line first, the
verdict line (`**SIGNED_OFF**`, `**BLOCKED**`, ...) second, then the findings.
The head marker is composed here from the PR's CURRENT head; a body that already
opens with that exact marker is accepted, one with any other marker is refused.

What it refuses, before posting anything:
  - `--head` (required: the commit the lens actually reviewed) different from
    the PR's current head, so the verdict is never pinned to a head the lens did
    not review. After posting it re-reads the PR head and, if a push landed in
    between, exits non-zero and says the comment is pinned to the older head;
  - a closed or merged PR, an unreadable head, a lens it does not know;
  - a body the approval tool's reader cannot read: the verdict must sit at the
    fixed position (`swarm_dispatch.lens_own_verdict`);
  - a body that declares a sign-off but carries a blocking verdict token
    (BLOCKED, REQUEST_CHANGES, CHANGES_REQUESTED in upper case or bold, with any
    decoration) or a `[BLOCKING]` finding line ANYWHERE: the approval tool reads
    the whole body for those, so the sign-off would be read as blocking (known
    trap; the check calls the approval tool's own reader). Looser wording (the
    word "blocking" in prose, lower-case "blocked") is not read as blocking
    today, so it only draws a warning. Reword rather than quote the token;
  - a posting identity `lens_authors` would not admit as this lens's author on
    this host (the approval tool would then ignore the comment). Checked with
    the same resolver the approval tool uses, before posting.

Identity. By default the comment is posted AS THE SWARM GITHUB APP: an
installation token is minted in-process for the TARGET repository
(`lib.github_app_token`, the helper `approve_pr_as_app.py` uses), or as the
lens's own App when one is declared for that lens (`ATELES_APP_REVIEWER_<LENS>_*`),
exactly as the approval tool picks the identity that approves for that lens.
This works on a private repository the App is installed on, where an agent PAT
reads 404, and where the agent PAT has lost comment rights (403). An
installation token cannot call `GET /user`, so the App's login is read from the
App itself (`GET /app`), never from the token. `--token-env NAME` opts into the
PAT path instead (the account the token resolves to); `--as-app` is accepted
for clarity and is the default. A shared App can be the
verdict author and the approving reviewer on the same PR: the approval tool's
distinctness checks are about the PR's AUTHOR and the PR-opener App, not about
who commented (`approve_pr_as_app._check_approver_identities`), and a comment is
not a push, so "approval of the most recent reviewable push" is unaffected.
Only a PR the App itself opened is refused, as it should be.

An unchanged-head retry edits the existing comment only when its verdict
class is identical and it remains the latest lens verdict on the PR. A
changed class or intervening verdict creates a new comment, preserving each
review episode in history.
The marker format is unchanged. The comment is read back and must match.

Private reviews. Before anything is posted the PR is looked up with the shared
`lib.daemon_runtime.private_review` helper. A lookup that cannot be completed
posts nothing. For a PR flagged private-review the full verdict body is
stored in Neotoma (an existing `pr_review` row, with repository, PR, head, lens
and the body's SHA-256) and read back; only when the stored text and hash
match is a stub posted. The stub is composed from structured values only, never
from the reviewer's text: the head marker, the lens's attribution header, the
same verdict token, a fixed `[BLOCKING]` line when the verdict blocks, the
sentence "Details held privately." and `private-review sha256: <hex>`. It must
read exactly as the full body does (`review_rounds.verdict_class`), or nothing
is posted. A flagged PR's verdict is always a NEW comment: editing an earlier
public verdict in place would leave its text in the comment's edit history.

The flag is read twice: once to choose the path, and again immediately before
the call that publishes (`_require_flag_at_sink`). The full verdict is posted
only when that last read is still PUBLIC; the stub only when it is still
PRIVATE. Anything else, an unreadable flag included, posts nothing. The
remaining window is between that last read and GitHub accepting the write.
The repository is handled in one spelling, lowercase ``owner/name``
(`private_review.normalize_repository`), since GitHub resolves every case
variant to the same pull request.

This tool never prints, logs, or writes a token or key. Exit 0: posted (or
dry run clear). Exit 1: refused or failed, nothing posted unless the output
says a post landed.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DAEMON_DIR = _REPO_ROOT / "execution" / "daemons" / "apis"
for _p in (str(_REPO_ROOT), str(_DAEMON_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import httpx  # noqa: E402

from lib import github_app_token as _github_app_token  # noqa: E402
from lib.daemon_runtime import private_review  # noqa: E402

import lens_authors  # noqa: E402
import review_rounds  # noqa: E402
import swarm_dispatch  # noqa: E402

GITHUB_API = "https://api.github.com"
DEFAULT_TOKEN_ENV = "ATELES_AGENT_PAT"
MAX_BODY_BYTES = 256 * 1024
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_LOOSE_BLOCKING_RE = re.compile(r"blocked|blocking|request[_ ]changes|changes[_ ]requested", re.I)


class Refusal(RuntimeError):
    """The verdict was not posted, and why."""


@dataclass(frozen=True)
class Identity:
    token: str
    login: str
    via: str  # human description; never contains the token


# ── identity ────────────────────────────────────────────────────────────────


def _app_prefix_for(lens: str) -> str:
    """The App env prefix that would speak for *lens*: the lens's own App when
    one is declared, else the swarm App. Mirrors `approve_pr_as_app.plan_approvals`
    (a declared-but-unusable or expected-but-missing lens App is a refusal,
    never a fallback to the shared App)."""
    identity = _github_app_token.reviewer_identity(lens)
    prefix = _github_app_token.reviewer_prefix(lens)
    if _github_app_token.identity_declared(identity):
        if not _github_app_token.identity_configured(identity):
            raise Refusal(
                f"the {lens} lens's App is declared ({prefix}_*) but is not usable (it "
                "needs an App id and a readable private key); not falling back to the "
                "shared App"
            )
        return prefix
    if lens in _github_app_token.expected_reviewer_lenses():
        raise Refusal(
            f"the {lens} lens is expected to have an App of its own "
            "(ATELES_EXPECTED_LENS_APPS) but this process has none of its "
            f"{prefix}_* variables; not posting in its place as the shared App"
        )
    return _github_app_token.DEFAULT_APP_ENV_PREFIX


def _resolve_app_identity(repo: str, lens: str) -> Identity:
    prefix = _app_prefix_for(lens)
    try:
        token = _github_app_token.installation_token(repo, prefix=prefix)
        login = _github_app_token.bot_login(prefix)
    except _github_app_token.AppTokenError as exc:
        raise Refusal(
            f"could not mint an installation token for {repo} ({exc}); is the App "
            "installed on that repository?"
        ) from None
    if not token or not login:
        raise Refusal(f"the App returned no usable token or login for {repo}")
    own = prefix != _github_app_token.DEFAULT_APP_ENV_PREFIX
    return Identity(token, login, f"the {lens} lens's own App" if own else "the swarm App")


def _resolve_pat_identity(client: httpx.Client, env_name: str) -> Identity:
    if not _ENV_NAME_RE.match(env_name):
        raise Refusal(f"--token-env {env_name!r} is not an environment variable name")
    token = (os.environ.get(env_name) or "").strip()
    if not token:
        raise Refusal(f"${env_name} is unset or empty; nothing to post as")
    resp = client.get(
        f"{GITHUB_API}/user",
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"},
    )
    if resp.status_code >= 400:
        raise Refusal(f"${env_name} does not resolve to an account (HTTP {resp.status_code})")
    login = str((resp.json() or {}).get("login") or "")
    if not login:
        raise Refusal(f"${env_name} resolved to no login")
    return Identity(token, login, f"the account behind ${env_name}")


def _headers(identity: Identity) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {identity.token}",
    }


# ── the body ────────────────────────────────────────────────────────────────


def compose_body(body_text: str, *, lens: str, head: str) -> str:
    """The comment text: the head marker, then the lens's reply.

    A reply that already opens with the exact marker is accepted as is; one
    that opens with any other review marker (another lens, another head) is
    refused, since posting it would pin the verdict to the wrong thing.
    """
    marker = swarm_dispatch.compose_lens_review_marker(lens, head)
    lines = body_text.lstrip("\n").splitlines()
    rest = lines
    if lines:
        m = lens_authors.verdict_marker(lines[0].strip())
        if m:
            if m.lens != lens or m.head != head:
                raise Refusal(
                    f"the body opens with a review marker for lens={m.lens!r} "
                    f"commit={m.head[:12]}, not lens={lens!r} commit={head[:12]}"
                )
            rest = lines[1:]
    text = "\n".join(rest).strip("\n")
    if not text:
        raise Refusal("the body is empty")
    return f"{marker}\n{text}\n"


def check_readable(composed: str, *, lens: str) -> str:
    """Refuse a body the approval tool would misread; return the verdict token."""
    agent = _agent_for(lens)
    verdict = swarm_dispatch.lens_own_verdict(composed, lens_agent=agent)
    if verdict is None:
        position = swarm_dispatch.describe_gate_verdict_position(composed, lens_agent=agent)
        raise Refusal(
            "the approval tool cannot read a verdict at the fixed position "
            f"(line 1 the attribution header naming {agent}, line 2 the verdict). "
            f"Observed: {position}."
        )
    if verdict in swarm_dispatch.SIGN_OFF_CLEAR_VERDICTS and not swarm_dispatch.sign_off_is_warranted(
        composed, lens_agent=agent
    ):
        causes = []
        if swarm_dispatch.output_has_blocking_verdict(composed):
            causes.append(
                "a blocking verdict word (BLOCKED, BLOCKING, REQUEST_CHANGES or "
                "CHANGES_REQUESTED, in any case or decoration) appears in the body"
            )
        if swarm_dispatch.body_has_blocking_findings(composed):
            causes.append("a [BLOCKING] finding line appears in the body")
        raise Refusal(
            f"the declared verdict is {verdict.upper()} but the approval tool would read it as "
            "blocking: " + "; ".join(causes or ["a veto the reader applies"]) + ". "
            "Those words anywhere in a body read as blocking. Reword the text (for "
            "example 'an earlier objection', 'the previous round's finding') and post again."
        )
    if verdict in swarm_dispatch.SIGN_OFF_CLEAR_VERDICTS:
        loose = sorted({m.group(0).lower() for m in _LOOSE_BLOCKING_RE.finditer(composed)})
        if loose:
            print(
                "warning: the sign-off contains blocking-sounding wording "
                f"({', '.join(loose)}). The current reader still clears it, but a stricter "
                "reader or a human may not; reword if you can."
            )
    return verdict


def _agent_for(lens: str) -> str:
    try:
        import approve_pr_as_app  # noqa: PLC0415 — the one registry of lens -> agent
    except Exception:  # pragma: no cover
        approve_pr_as_app = None
    agents = getattr(approve_pr_as_app, "LENS_AGENTS", None)
    if agents is None:
        from review_panel import LENSES  # noqa: PLC0415

        agents = {item.lens: item.agent for item in LENSES}
    agent = agents.get(lens)
    if not agent:
        raise Refusal(f"unknown lens {lens!r} (known: {sorted(agents)})")
    return agent


# ── private reviews ─────────────────────────────────────────────────────────

PRIVATE_BLOCKING_LINE = "[BLOCKING] private-review: the finding is held privately."


def _private_review_status(repo: str, pr: int) -> private_review.Answer:
    """The shared flag lookup (never a GitHub label); UNKNOWN on any failure."""
    return private_review.private_review_status(repo, pr)


def _require_flag_at_sink(repo: str, pr: int, expected: str) -> None:
    """Re-read the flag immediately before publishing; refuse unless it still
    reads *expected*. A flag added, removed or made unreadable after the first
    read posts nothing."""
    again = _private_review_status(repo, pr)
    if again.status != expected:
        raise Refusal(
            f"the private-review flag for {repo}#{pr} read {again.status!r} immediately "
            f"before posting, not {expected!r} as at first ({again.reason}); nothing posted"
        )


def compose_private_stub(*, lens: str, head: str, verdict: str, blocking: bool, digest: str) -> str:
    """The public stub for a flagged PR, from structured values only."""
    if not isinstance(verdict, str) or verdict.upper() not in swarm_dispatch.REVIEW_VERDICT_TOKENS:
        raise Refusal(f"verdict {verdict!r} is not a known verdict token")
    if not private_review.is_sha256_hex(digest):
        raise Refusal("the private record's hash is not a SHA-256 hex digest")
    agent = _agent_for(lens)
    lines = [
        swarm_dispatch.compose_lens_review_marker(lens, head),
        swarm_dispatch.attribution_header(agent, f"{lens} review"),
        f"**{verdict.upper()}**",
        "",
    ]
    if blocking:
        lines.append(PRIVATE_BLOCKING_LINE)
    lines += [private_review.PRIVATE_DETAILS_SENTENCE, f"private-review sha256: {digest}"]
    return "\n".join(lines) + "\n"


def private_stub_for(composed: str, *, lens: str, head: str, verdict: str) -> tuple[str, str]:
    """(stub, digest) for *composed*; refuse unless the stub reads as it does."""
    digest = private_review.body_sha256(composed)
    full_class = review_rounds.verdict_class(composed, lens)
    stub = compose_private_stub(
        lens=lens, head=head, verdict=verdict, blocking=full_class[1], digest=digest
    )
    agent = _agent_for(lens)
    if (
        review_rounds.verdict_class(stub, lens) != full_class
        or swarm_dispatch.lens_own_verdict(stub, lens_agent=agent) != verdict
        or swarm_dispatch.sign_off_is_warranted(stub, lens_agent=agent)
        != swarm_dispatch.sign_off_is_warranted(composed, lens_agent=agent)
    ):
        raise Refusal(
            "the private-review stub would not read as the full verdict does; nothing posted"
        )
    return stub, digest


def check_author_admitted(identity: Identity, composed: str) -> None:
    """Refuse unless the approval tool would read this comment, from this
    identity, as a lens verdict (same resolver, same per-lens App scope)."""
    try:
        authors = swarm_dispatch.lens_comment_authors()
    except Exception as exc:  # noqa: BLE001 — unreadable identities admit nobody
        raise Refusal(
            f"could not resolve the swarm's lens-comment identities ({exc.__class__.__name__})"
        ) from None
    probe = {"user": {"login": identity.login, "type": "Bot"}, "body": composed}
    if not lens_authors.is_swarm_comment(probe, authors):
        raise Refusal(
            f"{identity.login} (via {identity.via}) is not an identity the approval tool "
            f"admits as this lens's author on this host, so it would ignore the comment. "
            f"Name the account in {lens_authors.ENV_AUTHORS}, or post as the swarm App "
            "(the default, without --token-env), then retry."
        )


# ── GitHub ──────────────────────────────────────────────────────────────────


def _fetch_pr(client: httpx.Client, repo: str, pr: int, identity: Identity) -> dict:
    resp = client.get(f"{GITHUB_API}/repos/{repo}/pulls/{pr}", headers=_headers(identity))
    if resp.status_code == 404:
        raise Refusal(
            f"{repo}#{pr} not found with {identity.via} (HTTP 404). On a private repository "
            "a PAT without access reads 404; post as the swarm App (the default) if it is installed there."
        )
    if resp.status_code >= 400:
        raise Refusal(f"could not read {repo}#{pr} (HTTP {resp.status_code})")
    return resp.json() or {}


def _comments(client: httpx.Client, repo: str, pr: int, identity: Identity) -> list[dict]:
    out: list[dict] = []
    page = 1
    while True:
        resp = client.get(
            f"{GITHUB_API}/repos/{repo}/issues/{pr}/comments",
            headers=_headers(identity),
            params={"per_page": 100, "page": page},
        )
        if resp.status_code >= 400:
            raise Refusal(f"could not list comments on {repo}#{pr} (HTTP {resp.status_code})")
        rows = resp.json()
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise Refusal("GitHub comment listing is partial or malformed; refusing to post")
        for row in rows:
            try:
                lens_authors.require_marked_author(row)
            except ValueError as exc:
                raise Refusal(str(exc)) from exc
        out.extend(rows)
        if len(rows) < 100:
            return out
        page += 1


def _existing_for_head(comments: list[dict], *, login: str, marker: str) -> dict | None:
    # GitHub's issue comments API returns creation order, including across
    # pages. Only the final verdict can be retried without rewriting history.
    for comment in reversed(review_rounds.ordered_comments(comments)):
        first = (str(comment.get("body") or "").splitlines() or [""])[0]
        if lens_authors.verdict_marker(comment.get("body")) is None:
            continue
        if (first == marker and
                str(((comment.get("user") or {}).get("login")) or "").casefold() == login.casefold()):
            return comment
        return None
    return None


def post_verdict(
    client: httpx.Client,
    *,
    repo: str,
    pr: int,
    lens: str,
    body_text: str,
    expected_head: str,
    identity: Identity,
    dry_run: bool = False,
) -> str:
    """Validate, then post a new episode or edit the latest verdict retry."""
    normalized = private_review.normalize_repository(repo)
    if normalized is None:
        raise Refusal(f"--repo {repo!r} is not owner/name")
    repo = normalized
    pr_data = _fetch_pr(client, repo, pr, identity)
    state = str(pr_data.get("state") or "").lower()
    if state != "open" or pr_data.get("merged_at"):
        raise Refusal(f"{repo}#{pr} is not open (state={state!r}); a verdict on it is moot")
    live = swarm_dispatch._normalise_full_sha(str((pr_data.get("head") or {}).get("sha") or ""))
    if not live:
        raise Refusal("could not read the PR's current head SHA")
    given = swarm_dispatch._normalise_full_sha(expected_head or "")
    if not given:
        raise Refusal(f"--head {expected_head!r} is not a full 40-hex commit SHA")
    if given != live:
        raise Refusal(
            f"the PR's head is {live[:12]}, not the {given[:12]} the review was run on; "
            "re-run the lens on the current head (nothing posted)"
        )
    composed = compose_body(body_text, lens=lens, head=live)
    if len(composed.encode("utf-8")) > 60000:
        raise Refusal("the body is larger than a GitHub comment allows (60000 bytes)")
    verdict = check_readable(composed, lens=lens)
    flag = _private_review_status(repo, pr)
    if flag.status not in (private_review.PUBLIC, private_review.PRIVATE):
        raise Refusal(
            f"could not tell whether {repo}#{pr} is private-review ({flag.reason}); nothing posted"
        )
    if flag.is_private:
        return _post_private_verdict(
            client, repo=repo, pr=pr, lens=lens, composed=composed, verdict=verdict,
            live=live, identity=identity, dry_run=dry_run,
        )
    check_author_admitted(identity, composed)
    marker = swarm_dispatch.compose_lens_review_marker(lens, live)
    existing = _existing_for_head(_comments(client, repo, pr, identity), login=identity.login, marker=marker)
    if existing and (
        review_rounds.verdict_class(str(existing.get("body") or ""), lens)
        != review_rounds.verdict_class(composed, lens)
        or existing.get("body") != composed
    ):
        existing = None
    if existing and (not private_review.is_strict_int(existing.get("id")) or existing["id"] <= 0):
        raise Refusal("latest lens verdict has no usable comment id; refusing to edit")
    action = "edit" if existing else "create"
    summary = f"lens={lens} head={live} verdict={verdict} as {identity.login} ({identity.via})"
    if dry_run:
        return f"dry run: would {action} a verdict comment: {summary}"

    _require_flag_at_sink(repo, pr, private_review.PUBLIC)
    if existing is None:
        resp = client.post(
            f"{GITHUB_API}/repos/{repo}/issues/{pr}/comments",
            headers=_headers(identity),
            json={"body": composed},
        )
    else:
        resp = client.patch(
            f"{GITHUB_API}/repos/{repo}/issues/comments/{existing.get('id')}",
            headers=_headers(identity),
            json={"body": composed},
        )
    row = _confirm_landed(client, resp, repo=repo, pr=pr, body=composed, identity=identity,
                          edited_id=existing["id"] if existing else None)
    _confirm_head_unmoved(client, repo=repo, pr=pr, live=live, identity=identity)
    return f"{'edited' if existing else 'posted'}: {row.get('html_url') or ''} ({summary})"


def _post_private_verdict(
    client: httpx.Client, *, repo: str, pr: int, lens: str, composed: str, verdict: str,
    live: str, identity: Identity, dry_run: bool,
) -> str:
    """Store the full text privately, confirm it, then post only the stub.

    Always a new comment, never an edit: an earlier public verdict edited in
    place would keep its text in the comment's edit history.
    """
    stub, digest = private_stub_for(composed, lens=lens, head=live, verdict=verdict)
    check_author_admitted(identity, stub)
    summary = (
        f"lens={lens} head={live} verdict={verdict} as {identity.login} ({identity.via}); "
        f"private-review sha256 {digest}"
    )
    if dry_run:
        return f"dry run: would store the full verdict privately and create a stub comment: {summary}"
    try:
        _entity_id, stored = private_review.store_private_verdict(
            repo=repo, pr=pr, head=live, lens=lens, agent=_agent_for(lens),
            verdict=verdict, body=composed,
        )
    except private_review.PrivateReviewError as exc:
        raise Refusal(f"{exc}; nothing posted") from None
    if stored != digest:
        raise Refusal("the private record's hash differs from the body's; nothing posted")
    _require_flag_at_sink(repo, pr, private_review.PRIVATE)
    resp = client.post(
        f"{GITHUB_API}/repos/{repo}/issues/{pr}/comments",
        headers=_headers(identity),
        json={"body": stub},
    )
    row = _confirm_landed(client, resp, repo=repo, pr=pr, body=stub, identity=identity, edited_id=None)
    _confirm_head_unmoved(client, repo=repo, pr=pr, live=live, identity=identity)
    return f"posted private-review stub: {row.get('html_url') or ''} ({summary})"


def _confirm_landed(
    client: httpx.Client, resp, *, repo: str, pr: int, body: str, identity: Identity,
    edited_id: int | None,
) -> dict:
    """Read the written comment back; refuse unless it is exactly what was sent."""
    if resp.status_code >= 400:
        raise Refusal(f"posting failed (HTTP {resp.status_code}); nothing is known to have landed")
    landed = resp.json() or {}
    comment_id = landed.get("id")
    if type(comment_id) is not int or comment_id <= 0 or (edited_id and comment_id != edited_id):
        raise Refusal("posted, but the response has no matching positive integer comment id; verify by hand")
    # Read back; the write's own response is not proof it landed as sent.
    check = client.get(
        f"{GITHUB_API}/repos/{repo}/issues/comments/{comment_id}", headers=_headers(identity)
    )
    if check.status_code >= 400:
        raise Refusal(f"posted, but the read-back failed (HTTP {check.status_code}); verify by hand")
    row = check.json() or {}
    if (
        type(row.get("id")) is not int or row["id"] != comment_id
        or str(row.get("body") or "") != body
        or str((row.get("user") or {}).get("login") or "").casefold() != identity.login.casefold()
        or not isinstance(row.get("html_url"), str)
        or re.fullmatch(
            rf"https://github\.com/(?i:{re.escape(repo)})/pull/{pr}#issuecomment-{comment_id}",
            row["html_url"],
        ) is None
    ):
        raise Refusal("posted, but the read-back does not match what was sent; verify by hand")
    return row


def _confirm_head_unmoved(client: httpx.Client, *, repo: str, pr: int, live: str, identity: Identity) -> None:
    # A push between the first read and the post would leave the verdict on a head
    # the PR has moved past: say so rather than report a clean post.
    again = _fetch_pr(client, repo, pr, identity)
    live_after = swarm_dispatch._normalise_full_sha(str((again.get("head") or {}).get("sha") or ""))
    if live_after != live:
        raise Refusal(
            f"the comment landed, but the PR head moved from {live[:12]} to "
            f"{live_after[:12] or 'an unreadable head'} while it was posted; the verdict is "
            "pinned to the older head and does not cover the new one. Re-run the lens on the "
            "new head"
        )


# ── CLI ─────────────────────────────────────────────────────────────────────


def _new_client() -> httpx.Client:
    return httpx.Client(timeout=30)


def run(args: argparse.Namespace) -> int:
    try:
        if not _REPO_RE.match(args.repo):
            raise Refusal(f"--repo {args.repo!r} is not owner/name")
        if args.pr < 1:
            raise Refusal("--pr must be a positive number")
        lens = args.lens.strip().lower()
        _agent_for(lens)
        body_path = Path(args.body_file)
        try:
            size = body_path.stat().st_size
            if size > MAX_BODY_BYTES:
                raise Refusal(f"--body-file is larger than {MAX_BODY_BYTES} bytes")
            body_text = body_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise Refusal(f"could not read --body-file ({exc.__class__.__name__})") from None
        except UnicodeDecodeError:
            raise Refusal("--body-file is not UTF-8") from None
        with _new_client() as client:
            if args.as_app and args.token_env:
                raise Refusal("--as-app and --token-env are alternatives; pass one")
            identity = (
                _resolve_pat_identity(client, args.token_env)
                if args.token_env
                else _resolve_app_identity(args.repo, lens)
            )
            line = post_verdict(
                client,
                repo=args.repo,
                pr=args.pr,
                lens=lens,
                body_text=body_text,
                expected_head=args.head,
                identity=identity,
                dry_run=args.dry_run,
            )
    except Refusal as exc:
        print(f"refusing: {exc}")
        return 1
    except httpx.HTTPError as exc:
        print(f"refusing: GitHub unreachable ({exc.__class__.__name__}); nothing is known to have landed")
        return 1
    print(line)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Post one lens verdict on one PR of any repo, in the form approve_pr_as_app.py "
            "reads: the head marker for the PR's current head, then the lens's reply."
        )
    )
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--lens", required=True, help="pm, arch, ux, qa, security, ...")
    parser.add_argument("--body-file", required=True, help="the lens's reply (header, verdict, findings)")
    parser.add_argument(
        "--head",
        required=True,
        help="the 40-hex head the lens reviewed; refuse if the PR is not at it",
    )
    parser.add_argument(
        "--token-env",
        default=None,
        help=(
            "post with the token in this environment variable instead of as the App "
            f"(for example {DEFAULT_TOKEN_ENV}); the default is the swarm App"
        ),
    )
    parser.add_argument(
        "--as-app",
        action="store_true",
        help=(
            "post as the swarm GitHub App (or the lens's own App) with an installation "
            "token minted for --repo. This is the default; it conflicts with --token-env"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="run every check and say what would be posted; post nothing",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    return run(build_parser().parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
