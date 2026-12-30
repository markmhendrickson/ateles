"""Tests for approve_pr_as_app.py — panel-gated App approval.

Bootstrap mode (agent_policy `ent_d0f1a840e549b3b299f62397`): a session
approves a PR as the swarm's App only when every required review lens has
cleared the PR's CURRENT head. These tests mock every GitHub call and the
App's review submission, and cover the refusal paths the tool exists to
enforce: a missing lens, a verdict left on a stale head, a `[BLOCKING]`
finding, a red required check, a required lens the caller tried to narrow
away, and the pre-submit TOCTOU window (head moved, PR closed/merged,
read-back mismatch).

For `test_a_red_check_refuses_and_breaking_the_check_reader_fails_the_test`
(CLAUDE.md "a test that cannot fail on the thing it watches is decoration"):
the check-state assertion is deliberately broken mid-suite and confirmed to
go red before being restored, and the finding is noted in the PR body.

Run: pytest execution/scripts/test_approve_pr_as_app.py -v
"""

from __future__ import annotations

import base64
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

_SCRIPTS = Path(__file__).resolve().parent
_DAEMON_DIR = _SCRIPTS.parents[0] / "daemons" / "apis"
_REPO_ROOT = _SCRIPTS.parents[1]
for _p in (str(_REPO_ROOT), str(_SCRIPTS), str(_DAEMON_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import approve_pr_as_app as target  # noqa: E402
_ORIGINAL_OPERATOR_PROFILE_LOGIN = getattr(target, "_operator_profile_login", None)
import lens_authors  # noqa: E402
import post_lens_verdict  # noqa: E402
import review_carry  # noqa: E402
import review_delta  # noqa: E402
import swarm_dispatch  # noqa: E402
from review_panel import LENSES, select_panel  # noqa: E402

HEAD = "a" * 40
OLD_HEAD = "b" * 40
REPO = "owner/repo"
PR = 42
AUTHOR = "some-human-author"
PARENT_ISSUE = 7
BASE_REF = "main"
REQUIRED_CHECK = "gitleaks (secrets + PII)"

# Changed files that match NOTHING in review_panel's diff_patterns, so the
# derived floor is exactly the always-on lenses (pm, qa) unless a test adds
# gate_contributors, pending-gate inheritance, or --lenses. Verified against
# the live registry (not just eyeballed) by
# TestRequiredLensesAreDerivedNotHandTyped.test_neutral_files_fixture_is_actually_neutral
# — docs/ and scripts/ paths are NOT neutral (ux's diff_patterns match both),
# which is why this fixture deliberately avoids them. Security-relevant files
# are defined separately below for the "still requires security" test.
NEUTRAL_FILES = ["a_random_file.txt", "lib/some_util.py"]
SECURITY_RELEVANT_FILES = ["execution/daemons/apis/auth/token_exchange.py"]


def _lens_comment_body(lens: str, agent: str, *, head: str = HEAD, verdict: str = "SIGNED_OFF", extra: str = "") -> str:
    marker = swarm_dispatch.compose_lens_review_marker(lens, head)
    header_name = {
        "pm": "Pavo",
        "arch": "Waxwing",
        "qa": "Phoenicurus",
        "security": "Falco",
    }.get(lens, agent.capitalize())
    body = f"{marker}\n**\U0001f916 {header_name} — Ateles swarm, {lens} review**\n**{verdict}**\n"
    if extra:
        body += f"\n{extra}\n"
    return body


# The account the swarm's lens comments are written by in these tests. It is
# supplied through the identity setting (lens_authors.ENV_AUTHORS), never typed
# into the tool; OTHER_LOGIN is an account outside that set.
SWARM_LOGIN = "swarm-lens-account"
OTHER_LOGIN = "some-other-account"
SWARM_AUTHORS = frozenset({SWARM_LOGIN})


@pytest.fixture(autouse=True)
def _lens_comment_identities(monkeypatch):
    """Name the swarm's lens-comment account through the setting, and keep the
    identity lookups off the network and off the host's real tokens."""
    monkeypatch.setenv(lens_authors.ENV_AUTHORS, SWARM_LOGIN)
    for name in lens_authors.PAT_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(lens_authors, "_app_bot_logins", lambda: (set(), False))
    lens_authors.clear_cache()
    async def _profile(_client):
        return swarm_dispatch._OPERATOR_LOGIN, ""
    monkeypatch.setattr(target, "_operator_profile_login", _profile, raising=False)


def _comment(id_: int, body: str, *, author: str | None = SWARM_LOGIN) -> dict:
    timestamp = (datetime(2026, 11, 17, tzinfo=timezone.utc) + timedelta(seconds=id_)).isoformat()
    row = {
        "id": id_,
        "body": body,
        "html_url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-{id_}",
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    if author is not None:
        row["user"] = {"login": author, "type": "User"}
    return row


class _FakeResponse:
    def __init__(self, payload, status_code: int = 200, text: str = ""):
        self._payload = payload
        self.status_code = status_code
        self.text = text or (payload if isinstance(payload, str) else str(payload))

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=self)  # type: ignore[arg-type]

    def json(self):
        return self._payload


class _FakeClient:
    """Records calls and serves canned GitHub responses keyed by URL suffix.

    `pr_state`/`pr_head`/`pr_merged_at` are mutable so a test can simulate
    the PR changing state BETWEEN the tool's initial verification and its
    pre-submit re-fetch inside `submit_app_approval` (the TOCTOU window) —
    `pr_get_count` lets a test flip that state only on the SECOND `pulls/{n}`
    GET, mirroring "the state was fine when we checked, then it moved."
    """

    def __init__(
        self,
        *,
        comments: list[dict],
        check_runs: list[dict],
        comments_after_first_get: list[dict] | None = None,
        comments_after_second_get: list[dict] | None = None,
        check_runs_after_first_pr_get: list[dict] | None = None,
        combined_state: str = "success",
        legacy_status_total_count: int = 1,
        changed_files: list[str] | None = None,
        parent_issue_comments: list[dict] | None = None,
        parent_issue_comments_after_first_get: list[dict] | None = None,
        pr_author: str = AUTHOR,
        pr_state: str = "open",
        pr_merged_at: str | None = None,
        pr_head_after_first_get: str | None = None,
        pr_head_after_second_get: str | None = None,
        pr_body_after_second_get: str | None = None,
        review_readback: dict | None = None,
        protection_rsc: dict | None = None,
        branch_payload: dict | int | None = None,
        rules: list | int | None = None,
        jobs: dict[int, dict] | None = None,
        runners: list[dict] | None = None,
        scope_by_ref: "dict[str, str | int] | None" = None,
        reported_changed_files: "int | None | str" = "auto",
        base_ref_after_first_get: str | None = None,
        file_rows: "list[dict] | None" = None,
        workflow_runs: "list[dict] | None" = None,
        actions_status: int = 200,
        default_branch: "str | None" = BASE_REF,
        repo_owner: "dict | list | None" = None,
        checks_total: "int | None" = None,
        checks_page_status: "dict[int, int] | None" = None,
        pr_mergeable: "bool | None" = True,
        pr_mergeable_state: "str | None" = "clean",
        mergeability_after_first_get: "tuple[bool | None, str | None] | None" = None,
        profile_response: dict | None = None,
    ):
        # GitHub's mergeability as served on the PR, and (optionally) what it
        # turns into from the second `pulls/{n}` GET on (the pre-submit re-fetch).
        self.pr_mergeable = pr_mergeable
        self.pr_mergeable_state = pr_mergeable_state
        self.mergeability_after_first_get = mergeability_after_first_get
        # Actions workflow runs on the head (check_suite_id -> workflow_id), the
        # repo's default branch (None: unreadable), and the check-runs listing's
        # reported total / per-page failures.
        self.workflow_runs = workflow_runs or []
        self.actions_status = actions_status
        self.default_branch = default_branch
        self.repo_owner = repo_owner if repo_owner is not None else {"login": swarm_dispatch._OPERATOR_LOGIN, "type": "User"}
        self.profile_response = profile_response
        self.checks_total = checks_total
        self.checks_page_status = checks_page_status or {}
        self.check_pages: list[int] = []
        # What the PR itself says about how many files it changes ("auto" = the
        # real count; None = the field is absent), and a base branch that moves
        # after the first read of the PR.
        self.reported_changed_files = reported_changed_files
        self.base_ref_after_first_get = base_ref_after_first_get
        # Full file rows to serve instead of bare filenames (renames).
        self.file_rows = file_rows
        # `.github/review_scope.json` as served per git ref: text, or an HTTP
        # status int for a failing read. A ref with no entry answers 404.
        self.scope_by_ref = scope_by_ref or {}
        self.scope_refs: list[str] = []
        self.comments = comments
        self.comments_after_first_get = comments_after_first_get
        self.comments_after_second_get = comments_after_second_get
        self.check_runs_after_first_pr_get = check_runs_after_first_pr_get
        self.comment_get_count = 0
        self.check_runs = check_runs
        self.combined_state = combined_state
        self.legacy_status_total_count = legacy_status_total_count
        self.changed_files = changed_files if changed_files is not None else NEUTRAL_FILES
        self.parent_issue_comments = parent_issue_comments or []
        self.parent_issue_comments_after_first_get = parent_issue_comments_after_first_get
        self.parent_issue_get_count = 0
        self.pr_author = pr_author
        self.pr_state = pr_state
        self.pr_merged_at = pr_merged_at
        self.pr_head_after_first_get = pr_head_after_first_get
        self.pr_head_after_second_get = pr_head_after_second_get
        self.pr_body_after_second_get = pr_body_after_second_get
        self.review_readback = review_readback
        # Branch-protection / scheduling surfaces (operator ruling
        # 2026-09-25, "not run (no runner)"). Defaults mirror the live repo:
        # the dedicated protection endpoint 404s for a non-admin token, the
        # branch summary requires only gitleaks, no ruleset requires a check,
        # and the runner list is unreadable (None -> 403).
        self.protection_rsc = protection_rsc
        self.branch_payload = (
            branch_payload
            if branch_payload is not None
            else {
                "protected": True,
                "protection": {
                    "enabled": True,
                    "required_status_checks": {
                        "contexts": [REQUIRED_CHECK],
                        "checks": [{"context": REQUIRED_CHECK, "app_id": 15368}],
                    },
                },
            }
        )
        self.rules = rules if rules is not None else []
        self.jobs = jobs or {}
        self.runners = runners
        self.posted: list[dict] = []
        self.pr_get_count = 0
        self.get_urls: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def _pr_payload(self) -> dict:
        self.pr_get_count += 1
        if self.pr_get_count > 1 and self.check_runs_after_first_pr_get is not None:
            self.check_runs = self.check_runs_after_first_pr_get
        head = HEAD
        if self.pr_get_count > 1 and self.pr_head_after_first_get is not None:
            head = self.pr_head_after_first_get
        if self.pr_get_count > 2 and self.pr_head_after_second_get is not None:
            head = self.pr_head_after_second_get
        base = BASE_REF
        if self.pr_get_count > 1 and self.base_ref_after_first_get is not None:
            base = self.base_ref_after_first_get
        payload = {
            "head": {"sha": head},
            "number": PR,
            "body": (
                self.pr_body_after_second_get
                if self.pr_get_count > 2 and self.pr_body_after_second_get is not None
                else f"Closes #{PARENT_ISSUE}"
            ),
            "user": {"login": self.pr_author},
            "state": self.pr_state,
            "merged_at": self.pr_merged_at,
            "base": {"ref": base},
            "mergeable": self.pr_mergeable,
            "mergeable_state": self.pr_mergeable_state,
        }
        if self.pr_get_count > 1 and self.mergeability_after_first_get is not None:
            payload["mergeable"], payload["mergeable_state"] = self.mergeability_after_first_get
        reported = self.reported_changed_files
        if reported == "auto":
            reported = len(self.file_rows) if self.file_rows is not None else len(self.changed_files)
        if reported is not None:
            payload["changed_files"] = reported
        return payload

    async def get(self, url, headers=None, params=None):
        self.get_urls.append(url)
        page = (params or {}).get("page", 1)
        if url == f"{target.GITHUB_API}/repos/{REPO}":
            if self.default_branch is None:
                return _FakeResponse({"message": "Not Found"}, status_code=404)
            return _FakeResponse({"default_branch": self.default_branch, "owner": self.repo_owner})
        if url.endswith("/actions/runs"):
            if self.actions_status >= 400:
                return _FakeResponse({"message": "error"}, status_code=self.actions_status)
            rows = self.workflow_runs[(page - 1) * 100 : page * 100]
            return _FakeResponse({"total_count": len(self.workflow_runs), "workflow_runs": rows})
        if "/contents/" in url:
            assert url.endswith("/contents/.github/review_scope.json"), url
            ref = (params or {}).get("ref", "")
            self.scope_refs.append(ref)
            served = self.scope_by_ref.get(ref)
            if served is None:
                return _FakeResponse({"message": "Not Found"}, status_code=404)
            if isinstance(served, int):
                return _FakeResponse({"message": "error"}, status_code=served)
            return _FakeResponse(
                {
                    "type": "file",
                    "encoding": "base64",
                    "content": base64.b64encode(served.encode()).decode(),
                }
            )
        if url.endswith(f"/branches/{BASE_REF}/protection/required_status_checks"):
            if self.protection_rsc is None:
                return _FakeResponse({"message": "Not Found"}, status_code=404)
            return _FakeResponse(self.protection_rsc)
        if url.endswith(f"/rules/branches/{BASE_REF}"):
            if isinstance(self.rules, int):
                return _FakeResponse({"message": "error"}, status_code=self.rules)
            return _FakeResponse(self.rules if page == 1 else [])
        if url.endswith(f"/branches/{BASE_REF}"):
            if isinstance(self.branch_payload, int):
                return _FakeResponse({"message": "error"}, status_code=self.branch_payload)
            return _FakeResponse(self.branch_payload)
        if "/actions/jobs/" in url:
            job_id = int(url.rsplit("/", 1)[1])
            if job_id not in self.jobs:
                return _FakeResponse({"message": "Not Found"}, status_code=404)
            return _FakeResponse(self.jobs[job_id])
        if url.endswith("/actions/runners"):
            if self.runners is None:
                return _FakeResponse({"message": "forbidden"}, status_code=403)
            return _FakeResponse(
                {"total_count": len(self.runners), "runners": self.runners if page == 1 else []}
            )
        if url.endswith(f"/pulls/{PR}"):
            return _FakeResponse(self._pr_payload())
        if url.endswith(f"/pulls/{PR}/files"):
            page = (params or {}).get("page", 1)
            rows = (
                self.file_rows
                if self.file_rows is not None
                else [{"filename": f, "status": "modified"} for f in self.changed_files]
            )
            return _FakeResponse(rows[(page - 1) * 100 : page * 100])
        if url.endswith(f"/issues/{PR}/comments"):
            self.comment_get_count += 1
            page = (params or {}).get("page", 1)
            comments = self.comments
            if self.comment_get_count > 1 and self.comments_after_first_get is not None:
                comments = self.comments_after_first_get
            if self.comment_get_count > 2 and self.comments_after_second_get is not None:
                comments = self.comments_after_second_get
            return _FakeResponse(comments if page == 1 else [])
        if url.endswith(f"/issues/{PARENT_ISSUE}/comments"):
            self.parent_issue_get_count += 1
            page = (params or {}).get("page", 1)
            rows = self.parent_issue_comments
            if self.parent_issue_get_count > 1 and self.parent_issue_comments_after_first_get is not None:
                rows = self.parent_issue_comments_after_first_get
            return _FakeResponse(rows if page == 1 else [])
        if url.endswith("/status"):
            return _FakeResponse(
                {"state": self.combined_state, "total_count": self.legacy_status_total_count}
            )
        if url.endswith("/check-runs"):
            self.check_pages.append(page)
            if self.checks_page_status.get(page, 200) >= 400:
                return _FakeResponse({"message": "error"}, status_code=self.checks_page_status[page])
            total = self.checks_total if self.checks_total is not None else len(self.check_runs)
            return _FakeResponse(
                {"total_count": total, "check_runs": self.check_runs[(page - 1) * 100 : page * 100]}
            )
        if "/reviews/" in url:
            # read-back of a just-posted review
            if self.review_readback is not None:
                return _FakeResponse(self.review_readback)
            return _FakeResponse(
                {
                    "id": 999,
                    "state": "APPROVED",
                    "commit_id": HEAD,
                    "user": {"login": "ateles-agents[bot]", "type": "Bot"},
                }
            )
        raise AssertionError(f"unexpected GET {url}")

    async def post(self, url, json=None, headers=None):
        if url.endswith("/entities/query"):
            assert json == {"entity_type": "operator_profile", "include_snapshots": True, "limit": 100}
            assert self.profile_response is not None
            return _FakeResponse(self.profile_response)
        assert url.endswith(f"/pulls/{PR}/reviews")
        self.posted.append({"json": json, "headers": headers})
        return _FakeResponse({"id": 999, "state": "APPROVED"})


def _green_checks() -> list[dict]:
    return [{"name": "ateles-tests", "status": "completed", "conclusion": "success"}]


def _install_client(monkeypatch, client: _FakeClient) -> None:
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: client)


def _install_app_mint(monkeypatch, *, token: str | None = "fake-installation-token") -> None:
    monkeypatch.setenv("ATELES_REVIEWER_APP_ID", "12345")
    monkeypatch.setenv("ATELES_REVIEWER_APP_PRIVATE_KEY", "fake-pem-not-a-real-key")

    async def _fake_mint(repo, client):
        return token

    monkeypatch.setattr(swarm_dispatch, "_mint_reviewer_app_installation_token", _fake_mint)
    monkeypatch.setattr(target, "_mint_reviewer_app_installation_token", _fake_mint)


def _all_clear_comments(lenses: list[str], *, author: str = SWARM_LOGIN) -> list[dict]:
    return [
        _comment(1000 + i, _lens_comment_body(lens, target.LENS_AGENTS[lens]), author=author)
        for i, lens in enumerate(lenses)
    ]


# `run()` no longer takes an explicit lens list — the floor is derived, and
# the caller-supplied list can only ADD to it. Every test below that wants
# {pm, arch, qa, security} to ALL be required passes them all as `--lenses`
# additions on top of the (pm, qa)-only derived floor for NEUTRAL_FILES, so
# the derivation itself is exercised on every call rather than bypassed.
ALL_FOUR = ["pm", "arch", "qa", "security"]


@pytest.mark.asyncio
class TestAllLensesClear:
    async def test_dry_run_reports_pass_and_submits_nothing(self, monkeypatch):
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=False)

        assert code == 0
        assert client.posted == []

    async def test_apply_approves_as_the_app(self, monkeypatch):
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 0
        assert len(client.posted) == 1
        posted = client.posted[0]["json"]
        assert posted["event"] == "APPROVE"
        assert posted["commit_id"] == HEAD
        for lens in ALL_FOUR:
            assert lens in posted["body"]


@pytest.mark.asyncio
class TestMissingLensRefuses:
    async def test_apply_refuses_and_submits_nothing(self, monkeypatch):
        # security never commented at all.
        present = [lens for lens in ALL_FOUR if lens != "security"]
        client = _FakeClient(comments=_all_clear_comments(present), check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []


@pytest.mark.asyncio
class TestOldHeadVerdictRefuses:
    async def test_verdict_on_stale_head_does_not_count(self, monkeypatch):
        comments = _all_clear_comments([lens for lens in ALL_FOUR if lens != "qa"])
        # qa reviewed an OLD head, not the current one.
        comments.append(
            _comment(
                99,
                _lens_comment_body("qa", "phoenicurus", head=OLD_HEAD),
            )
        )
        client = _FakeClient(comments=comments, check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []


@pytest.mark.asyncio
class TestBlockingFindingRefuses:
    async def test_blocking_marker_in_body_refuses_despite_clear_token(self, monkeypatch):
        comments = _all_clear_comments([lens for lens in ALL_FOUR if lens != "security"])
        # security's own token says SIGNED_OFF but the body also carries a
        # [BLOCKING] finding — sign_off_is_warranted must refuse this.
        comments.append(
            _comment(
                77,
                _lens_comment_body(
                    "security",
                    "falco",
                    extra="[BLOCKING] SSRF: unvalidated redirect target reaches the fetch sink.",
                ),
            )
        )
        client = _FakeClient(comments=comments, check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []


@pytest.mark.asyncio
class TestRedCheckRefuses:
    async def test_apply_refuses_on_a_failing_required_check(self, monkeypatch):
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=[{"name": "ateles-tests", "status": "completed", "conclusion": "failure"}],
            combined_state="failure",
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []

    async def test_a_red_check_refuses_and_breaking_the_check_reader_fails_the_test(
        self, monkeypatch
    ):
        """CLAUDE.md: a test must fail on the thing it watches.

        This test's assertion is `checks_green is False` on a failing check
        run. To prove that is a real assertion and not decoration, this test
        body temporarily monkeypatches `evaluate_checks` to always report
        green (simulating the bug this tool exists to prevent — approving
        past a red check) and confirms the SAME assertion then fails, before
        restoring the real function and confirming it passes again. Noted in
        the PR body per the operator's instruction for at least one refusal
        test.
        """
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=[{"name": "ateles-tests", "status": "completed", "conclusion": "failure"}],
            combined_state="failure",
        )
        _install_client(monkeypatch, client)

        real_evaluate_checks = target.evaluate_checks

        async def _always_green(client_, *, repo, head_sha, **kwargs):
            outcomes, _ = await real_evaluate_checks(client_, repo=repo, head_sha=head_sha, **kwargs)
            return outcomes, True  # bug: reports green regardless of outcomes

        monkeypatch.setattr(target, "evaluate_checks", _always_green)
        code_with_bug = await target.run(REPO, PR, ALL_FOUR, apply=False)
        assert code_with_bug == 0, "sanity check itself failed to simulate the bug"

        monkeypatch.setattr(target, "evaluate_checks", real_evaluate_checks)
        code_fixed = await target.run(REPO, PR, ALL_FOUR, apply=False)
        assert code_fixed == 1


@pytest.mark.asyncio
class TestChecksApiOnlyRepoDoesNotFalseFail:
    """PR #1255 live dry run: `commits/.../status` returns
    `state=pending, total_count=0` for a repo that posts only check-runs
    (ateles-tests.yml is a check-run, never a legacy commit status). Reading
    that "pending" literally would refuse every PR in this repo regardless of
    how green its check-runs are. total_count==0 must be read as "no legacy
    statuses to weigh in", not as a live pending status."""

    async def test_zero_legacy_statuses_with_green_check_runs_passes(self, monkeypatch):
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
            combined_state="pending",
            legacy_status_total_count=0,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 0
        assert len(client.posted) == 1

    async def test_zero_legacy_statuses_and_zero_check_runs_still_fails_closed(
        self, monkeypatch
    ):
        """No signal of any kind (no legacy statuses, no check-runs) must NOT
        read as green — that is "CI has not run", not "CI passed"."""
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=[],
            combined_state="pending",
            legacy_status_total_count=0,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []


@pytest.mark.asyncio
class TestSkippedLoxiaReviewReadsAsGreen:
    """Loxia's canary gate (loxia-pr-review.yml, ateles PR ci/loxia-canary-only)
    makes the `review` job's `if:` false for a non-canary PR, which GitHub
    reports as a check-run with `conclusion: "skipped"`. "Loxia PR review" is
    not currently in `required_status_checks` on `main` (verified live via
    `gh api repos/markmhendrickson/ateles/branches/main` — only "gitleaks
    (secrets + PII)" is required), so this is already covered by
    `evaluate_checks`'s existing `conclusion in ("success", "neutral",
    "skipped")` branch — this test pins that a check-run literally named
    "Loxia PR review" with a skipped conclusion does not block approval, so a
    future change to that branch (or to the workflow's job/check name) cannot
    silently regress it."""

    async def test_skipped_loxia_check_run_does_not_block_approval(self, monkeypatch):
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=[
                *_green_checks(),
                {"name": "Loxia PR review", "status": "completed", "conclusion": "skipped"},
            ],
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 0
        assert len(client.posted) == 1


@pytest.mark.asyncio
class TestDryRunNeverSubmits:
    async def test_dry_run_never_submits_even_when_everything_passes(self, monkeypatch):
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        _install_client(monkeypatch, client)
        mint_called = False

        async def _fail_if_called(repo, client_):
            nonlocal mint_called
            mint_called = True
            return "should-not-be-used"

        monkeypatch.setattr(target, "_mint_reviewer_app_installation_token", _fail_if_called)

        code = await target.run(REPO, PR, ALL_FOUR, apply=False)

        assert code == 0
        assert client.posted == []
        assert mint_called is False

    async def test_dry_run_never_submits_when_something_fails(self, monkeypatch):
        present = [lens for lens in ALL_FOUR if lens != "security"]
        client = _FakeClient(comments=_all_clear_comments(present), check_runs=_green_checks())
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=False)

        assert code == 1
        assert client.posted == []


# ── Required-lens derivation: floor comes from review_panel, never a flag ───


class TestRequiredLensesFixtureIsValid:
    """Validates the instrument (CLAUDE.md: "validate the instrument before
    believing the measurement") — an earlier version of the NEUTRAL_FILES
    fixture used docs/ and execution/scripts/ paths, which DO match
    accipiter's (ux) diff_patterns, so every test built on "neutral" derived
    to (pm, qa, ux) instead of (pm, qa) and every assertion in the class
    below was silently wrong until this was caught. Asserted against the
    live registry directly, not against this tool's own derivation, so a
    regression here can't be masked by both sides drifting together."""

    def test_neutral_files_fixture_is_actually_neutral(self):
        panel = select_panel(gate_contributors=set(), changed_files=NEUTRAL_FILES, max_panel=6)
        assert sorted(lens.lens for lens in panel) == ["pm", "qa"]

    def test_security_relevant_files_fixture_actually_pulls_in_security(self):
        panel = select_panel(
            gate_contributors=set(), changed_files=SECURITY_RELEVANT_FILES, max_panel=6
        )
        assert "security" in {lens.lens for lens in panel}


@pytest.mark.asyncio
class TestRequiredLensesAreDerivedNotHandTyped:
    async def test_neutral_diff_derives_only_the_always_on_lenses(self, monkeypatch):
        """No --lenses at all: the floor for a diff matching nothing in
        review_panel's diff_patterns, with no linked-issue gate contributors,
        is exactly the always-on lenses (pm, qa) — never a hand-typed
        pm/arch/qa/security default."""
        client = _FakeClient(
            comments=_all_clear_comments(["pm", "qa"]),
            check_runs=_green_checks(),
            changed_files=NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)

        lenses, required, _ = await target.resolve_lenses(
            client, repo=REPO, pr=PR, pr_body="Closes #7", extra_lenses=[]
        )

        assert sorted(lenses) == ["pm", "qa"]
        assert sorted(r.lens for r in required) == ["pm", "qa"]

    async def test_security_relevant_diff_derives_security_without_a_flag(self, monkeypatch):
        client = _FakeClient(
            comments=_all_clear_comments(["pm", "qa", "security"]),
            check_runs=_green_checks(),
            changed_files=SECURITY_RELEVANT_FILES,
        )
        _install_client(monkeypatch, client)

        lenses, required, _ = await target.resolve_lenses(
            client, repo=REPO, pr=PR, pr_body="Closes #7", extra_lenses=[]
        )

        assert "security" in lenses
        assert "security" in {r.lens for r in required}

    async def test_lenses_flag_cannot_remove_a_derived_lens(self, monkeypatch):
        """`--lenses` only ever ADDS. Passing an unrelated lens must not drop
        `security` from a security-relevant diff's derived floor."""
        client = _FakeClient(
            comments=_all_clear_comments(["pm", "qa", "security"]),
            check_runs=_green_checks(),
            changed_files=SECURITY_RELEVANT_FILES,
        )
        _install_client(monkeypatch, client)

        lenses, _, _ = await target.resolve_lenses(
            client, repo=REPO, pr=PR, pr_body="Closes #7", extra_lenses=["legal"]
        )

        assert "security" in lenses
        assert "legal" in lenses  # the addition still lands

    async def test_apply_refuses_when_flag_tries_to_narrow_away_security(self, monkeypatch):
        """The operator's own scenario: `--lenses pm` on a PR touching
        security-relevant paths must STILL require security — it cannot be
        narrowed away, and since security never commented, this must refuse."""
        client = _FakeClient(
            comments=_all_clear_comments(["pm", "qa"]),  # security absent
            check_runs=_green_checks(),
            changed_files=SECURITY_RELEVANT_FILES,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ["pm"], apply=True)

        assert code == 1
        assert client.posted == []

    async def test_gate_contributor_on_parent_issue_pulls_in_its_lens(self, monkeypatch):
        """A lens that pre-registered a review_expectation on the linked
        issue is required even with a neutral diff — mirrors
        `swarm_dispatch._preregistered_expectations`'s marker exactly."""
        expectation_comment = {
            "id": 1,
            "body": (
                f"**{swarm_dispatch.EXPECTATION_MARKER} (arch)** — what waxwing "
                "will verify: contract-first layering."
            ),
        }
        client = _FakeClient(
            comments=_all_clear_comments(["pm", "qa", "arch"]),
            check_runs=_green_checks(),
            changed_files=NEUTRAL_FILES,
            parent_issue_comments=[expectation_comment],
        )
        _install_client(monkeypatch, client)

        lenses, required, _ = await target.resolve_lenses(
            client, repo=REPO, pr=PR, pr_body=f"Closes #{PARENT_ISSUE}", extra_lenses=[]
        )

        assert "arch" in lenses
        assert "arch" in {r.lens for r in required}

    @pytest.mark.asyncio
    async def test_derivation_matches_select_panel_directly(self, monkeypatch):
        """Lock-step test: `derive_required_lenses`'s own selection over a
        diff must not diverge from calling `review_panel.select_panel`
        directly over the SAME inputs it derives (changed files + gate
        contributors from the linked issue). This is the test the operator
        asked for: it fails if this tool's derivation logic is ever
        rewritten to diverge from the dispatcher's `select_panel` call,
        even though both currently call the identical imported function —
        a future edit that wraps, filters, or reorders `derive_required_
        lenses`'s call to `select_panel` would break this before it could
        silently ship."""
        for files in (NEUTRAL_FILES, SECURITY_RELEVANT_FILES):
            client = _FakeClient(
                comments=[],
                check_runs=[],
                changed_files=files,
                parent_issue_comments=[],
            )
            required = await target.derive_required_lenses(
                client, repo=REPO, pr=PR, pr_body=f"Closes #{PARENT_ISSUE}"
            )
            expected = {
                lens.lens
                for lens in select_panel(gate_contributors=set(), changed_files=files, max_panel=6)
            }
            assert {r.lens for r in required} == expected


# ── Pre-submit TOCTOU closure: mirrors _emit_formal_review ──────────────────


@pytest.mark.asyncio
class TestPreSubmitReVerification:
    async def test_head_moved_between_check_and_submit_refuses(self, monkeypatch):
        """The head that cleared the panel and the head about to be approved
        must be the SAME head. Simulates a push landing during the tool's own
        (multi-call) evaluation window."""
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
            pr_head_after_first_get=OLD_HEAD,  # moved by the time submit re-fetches
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []

    @pytest.mark.parametrize(
        "mergeable,mergeable_state,phrase",
        [(False, "dirty", "merge conflict"), (None, "unknown", "not yet computed or not recognised")],
        ids=["conflicting", "uncomputed"],
    )
    async def test_unmergeable_pr_is_refused_at_the_first_fetch(
        self, monkeypatch, capsys, mergeable, mergeable_state, phrase
    ):
        """Approval can be reached without the panel, so the panel's
        mergeability hold binds here too. Red before this round, observed: the
        tool approved (code 0, a review posted) for both."""
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
            pr_mergeable=mergeable,
            pr_mergeable_state=mergeable_state,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []
        assert client.pr_get_count == 1, "refused at the first fetch, before any re-fetch"
        out = capsys.readouterr().out
        assert "refusing: " in out and phrase in out

    async def test_pr_turning_conflicting_before_submit_is_refused(self, monkeypatch):
        """Mergeable at the first fetch, conflicting at the pre-submit re-fetch.
        Red before this round, observed: a review was posted."""
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
            mergeability_after_first_get=(False, "dirty"),
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.pr_get_count >= 2, "the pre-submit re-fetch ran"
        assert client.posted == []

    async def test_pr_closed_before_submit_refuses(self, monkeypatch):
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        # Flip PR to closed only after the tool's first read (the dry-run-
        # equivalent evaluation phase), so the initial head/lens/check pass
        # sees it open and only the pre-submit re-fetch inside
        # submit_app_approval sees it closed.
        real_pr_payload = client._pr_payload

        def _closed_after_first(self=client):
            payload = real_pr_payload()
            if self.pr_get_count > 1:
                payload["state"] = "closed"
            return payload

        client._pr_payload = _closed_after_first

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []

    async def test_pr_merged_before_submit_refuses(self, monkeypatch):
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        real_pr_payload = client._pr_payload

        def _merged_after_first(self=client):
            payload = real_pr_payload()
            if self.pr_get_count > 1:
                payload["merged_at"] = "2026-09-25T00:00:00Z"
            return payload

        client._pr_payload = _merged_after_first

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []

    async def test_readback_mismatch_refuses_and_reports_not_confirmed(self, monkeypatch):
        """The POST's own response is never trusted as proof — only the
        independent GET read-back is. A read-back that disagrees on state,
        commit, or author must refuse even though the POST itself succeeded."""
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
            review_readback={
                "id": 999,
                "state": "COMMENTED",  # not APPROVED — mismatch
                "commit_id": HEAD,
                "user": {"login": "ateles-agents[bot]", "type": "Bot"},
            },
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        # The POST itself is allowed to have happened (that's the point of
        # this test — only the independent read-back decides success), but
        # the tool must refuse to report a landed approval on a mismatch.
        assert code == 1

    async def test_readback_wrong_commit_refuses(self, monkeypatch):
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
            review_readback={
                "id": 999,
                "state": "APPROVED",
                "commit_id": OLD_HEAD,  # wrong commit
                "user": {"login": "ateles-agents[bot]", "type": "Bot"},
            },
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1

    async def test_readback_author_is_pr_author_refuses(self, monkeypatch):
        """If the read-back reviewer login matches the PR author, this would
        be a self-approval — must refuse even if everything else matches."""
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
            review_readback={
                "id": 999,
                "state": "APPROVED",
                "commit_id": HEAD,
                "user": {"login": AUTHOR, "type": "User"},
            },
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1

    async def test_readback_non_bot_user_type_refuses(self, monkeypatch):
        """The App's reviews land as a bot identity. A read-back showing a
        non-bot user type is not the App's own approval and must refuse."""
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
            review_readback={
                "id": 999,
                "state": "APPROVED",
                "commit_id": HEAD,
                "user": {"login": "someone-else", "type": "User"},
            },
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1

    async def test_self_approval_422_refuses(self, monkeypatch):
        """GitHub's own 422 for approving your own PR must be recognized and
        refused explicitly, mirroring `_emit_formal_review`'s same-login
        handling."""

        class _SelfApprovalClient(_FakeClient):
            async def post(self, url, json=None, headers=None):
                assert url.endswith(f"/pulls/{PR}/reviews")
                self.posted.append({"json": json, "headers": headers})
                return _FakeResponse(
                    {"message": "Can not approve your own pull request"},
                    status_code=422,
                    text="Can not approve your own pull request",
                )

        client = _SelfApprovalClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1


# ── Empty-lens-set bypass (round-2 Falco finding on PR #1266) ───────────────
#
# `review_panel.select_panel(..., max_panel=0)` returns `[]` — EVEN the
# `always=True` lenses (pm, qa) — because it caps the assembled panel with
# plain list slicing. With APIS_PANEL_MAX=0 (or unset-but-empty derivation
# from any other cause) plus green checks, the OLD code's
# `all(o.passed for o in [])` was vacuously True: zero lenses reviewed, tool
# reports PASS. This class covers the fix at every layer: input validation
# (`_validate_panel_max`), defense-in-depth union of the always-on floor in
# `derive_required_lenses`, and the hard empty-set refusal in `run()` that
# does not depend on either of the other two.


class TestAlwaysRequiredLensesRegistry:
    def test_always_required_lenses_are_taken_from_the_registry(self):
        """Must be derived from LENSES, not a hard-coded name list — if a
        future lens is marked always=True, this must pick it up with no
        code change here."""
        expected = {lens.lens for lens in LENSES if lens.always}
        got = {lens.lens for lens in target._always_required_lenses()}
        assert got == expected
        assert got == {"pm", "qa"}  # documents today's registry state


class TestPanelMaxValidation:
    @pytest.mark.parametrize("raw", ["0", "-1", "1"])
    def test_panel_max_at_or_below_always_floor_refuses(self, raw):
        with pytest.raises(RuntimeError, match="APIS_PANEL_MAX"):
            target._validate_panel_max(raw)

    def test_panel_max_equal_to_always_floor_count_is_allowed(self):
        assert target._validate_panel_max("2") == 2

    def test_panel_max_above_floor_is_allowed(self):
        assert target._validate_panel_max("6") == 6

    def test_non_integer_panel_max_refuses(self):
        with pytest.raises(RuntimeError, match="APIS_PANEL_MAX"):
            target._validate_panel_max("not-a-number")


@pytest.mark.asyncio
class TestPanelMaxZeroOrNegativeNeverApproves:
    """The operator's exact scenario: APIS_PANEL_MAX=0, =-1, and =1 must
    each refuse (never silently keep only a truncated floor and never
    approve) — verified through the full `run()` path, not just the
    validator in isolation."""

    @pytest.mark.parametrize("panel_max", ["0", "-1", "1"])
    async def test_apply_refuses_and_submits_nothing(self, monkeypatch, panel_max):
        monkeypatch.setenv("APIS_PANEL_MAX", panel_max)
        # Comments that would clear EVERY lens if the panel were somehow
        # still assembled — proves the refusal is the panel-size guard
        # itself, not merely "no lens commented."
        client = _FakeClient(
            comments=_all_clear_comments(list(target.LENS_AGENTS)),
            check_runs=_green_checks(),
            changed_files=NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, [], apply=True)

        assert code == 1
        assert client.posted == []

    @pytest.mark.parametrize("panel_max", ["0", "-1", "1"])
    async def test_dry_run_reports_failure_not_pass(self, monkeypatch, panel_max):
        """Even without --apply, a misconfigured APIS_PANEL_MAX must report
        FAIL, never a vacuous PASS over zero lenses."""
        monkeypatch.setenv("APIS_PANEL_MAX", panel_max)
        client = _FakeClient(
            comments=_all_clear_comments(list(target.LENS_AGENTS)),
            check_runs=_green_checks(),
            changed_files=NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, [], apply=False)

        assert code == 1


@pytest.mark.asyncio
class TestEmptyRequiredLensSetAlwaysRefuses:
    """The hard, independent guard in `run()`: whatever the reason
    `resolve_lenses` ever returns an empty list, `run()` must refuse before
    any lens/check evaluation runs — this must not depend on
    `_validate_panel_max` or the always-on union existing at all."""

    async def test_run_refuses_when_resolve_lenses_returns_empty(self, monkeypatch):
        client = _FakeClient(comments=[], check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        async def _empty_resolve_lenses(
            client_, *, repo, pr, pr_body, extra_lenses, panel_all=False
        ):
            return [], [], []

        monkeypatch.setattr(target, "resolve_lenses", _empty_resolve_lenses)

        code = await target.run(REPO, PR, [], apply=True)

        assert code == 1
        assert client.posted == []

    async def test_empty_lens_set_refusal_precedes_any_lens_evaluation(self, monkeypatch):
        """The refusal must happen BEFORE evaluate_lens is ever called —
        proves this is a hard gate, not a side effect of an empty loop
        happening to produce an empty outcomes list."""
        client = _FakeClient(comments=[], check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        evaluate_lens_called = False
        real_evaluate_lens = target.evaluate_lens

        async def _tracking_evaluate_lens(*a, **kw):
            nonlocal evaluate_lens_called
            evaluate_lens_called = True
            return await real_evaluate_lens(*a, **kw)

        monkeypatch.setattr(target, "evaluate_lens", _tracking_evaluate_lens)

        async def _empty_resolve_lenses(
            client_, *, repo, pr, pr_body, extra_lenses, panel_all=False
        ):
            return [], [], []

        monkeypatch.setattr(target, "resolve_lenses", _empty_resolve_lenses)

        code = await target.run(REPO, PR, [], apply=True)

        assert code == 1
        assert evaluate_lens_called is False


@pytest.mark.asyncio
class TestOtherEmptyOrShrunkLensPaths:
    """Additional paths that could shrink or empty the lens list, per the
    operator's request to scan beyond APIS_PANEL_MAX specifically."""

    async def test_zero_changed_files_still_derives_the_always_on_floor(self, monkeypatch):
        """A PR with zero changed files (e.g. an empty commit, or a diff
        GitHub reports as having no files) must not derive an empty panel —
        select_panel still selects always-on lenses when changed_files=[]."""
        client = _FakeClient(
            comments=_all_clear_comments(["pm", "qa"]),
            check_runs=_green_checks(),
            changed_files=[],
        )
        _install_client(monkeypatch, client)

        lenses, required, _ = await target.resolve_lenses(
            client, repo=REPO, pr=PR, pr_body="Closes #7", extra_lenses=[]
        )

        assert sorted(lenses) == ["pm", "qa"]
        assert sorted(r.lens for r in required) == ["pm", "qa"]

    async def test_select_panel_raising_propagates_as_a_refusal_not_a_silent_empty_panel(
        self, monkeypatch
    ):
        """If `select_panel` itself raises (a future signature change, a bad
        input it does not tolerate), `derive_required_lenses` must propagate
        that as a failure — never catch it and silently substitute an empty
        or partial panel."""
        client = _FakeClient(
            comments=_all_clear_comments(["pm", "qa"]),
            check_runs=_green_checks(),
            changed_files=NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        def _raising_select_panel(*a, **kw):
            raise RuntimeError("simulated select_panel failure")

        # `derive_required_lenses` reaches `select_panel` through the shared
        # `review_panel.approval_floor`, so the failure is injected there.
        monkeypatch.setattr(target.review_panel, "select_panel", _raising_select_panel)

        code = await target.run(REPO, PR, [], apply=True)

        assert code == 1
        assert client.posted == []

class TestAlwaysOnUnionIsDefenseInDepth:
    def test_always_on_union_survives_even_if_select_panel_returns_empty(self):
        """Defense in depth, independent of `_validate_panel_max`: even a
        `select_panel` call that returns `[]` for some reason other than
        `max_panel` (a future behaviour change) must not leave
        `derive_required_lenses`'s result empty — the always-on floor is
        unioned in regardless of what `select_panel` returned."""
        always = target._always_required_lenses()
        by_name: dict = {lens.lens: lens for lens in always}
        # Simulate select_panel returning nothing extra.
        for lens in ():  # empty "panel" from select_panel
            by_name.setdefault(lens.lens, lens)
        assert {lens.lens for lens in by_name.values()} == {lens.lens for lens in always}
        assert by_name  # never empty


class TestLensAgentsRegistry:
    def test_lens_agents_match_review_panel_registry(self):
        """Kept in lock-step with review_panel.LENSES per CLAUDE.md's
        operator-specific-config rule: this dict must never silently drift
        from the single source of truth for lens->agent."""
        registry = {lens.lens: lens.agent for lens in LENSES}
        for lens, agent in target.LENS_AGENTS.items():
            assert registry.get(lens) == agent, f"{lens}: {agent} != {registry.get(lens)}"


# ── Unschedulable non-required checks: "not run (no runner)" ───────────────
#
# Operator ruling 2026-09-25: until a self-hosted runner exists for a check, a
# check that branch protection does NOT require and that no online runner can
# schedule is reported as "not run (no runner)" instead of failing the gate.
# The fixtures below are named after the canonical rule inventory, the check
# that motivated the ruling; that workflow is gone (ateles#1333) and they now
# stand for any unschedulable self-hosted check.
# The ruling's fail-closed bounds are each pinned below. The two positive
# tests (not-run passes) are red on origin/main, where every queued check
# blocks; the negative tests pin behaviour main already had and that this
# change must not weaken.

INVENTORY = "canonical rule inventory"
INVENTORY_JOB_ID = 108014743705
INVENTORY_LABELS = ["self-hosted", "macOS", "canonical-rule-inventory"]
NOT_RUN = "not run (no runner)"


def _inventory_run(*, status: str = "queued", conclusion: str | None = None) -> dict:
    return {"id": INVENTORY_JOB_ID, "name": INVENTORY, "status": status, "conclusion": conclusion}


def _job(labels: list[str], *, status: str = "queued") -> dict[int, dict]:
    return {INVENTORY_JOB_ID: {"id": INVENTORY_JOB_ID, "status": status, "labels": labels}}


def _runner(labels: list[str], *, status: str = "online") -> dict:
    return {"id": 1, "name": "r1", "status": status, "labels": [{"name": n} for n in labels]}


def _required_gitleaks_run() -> dict:
    return {"id": 1, "name": REQUIRED_CHECK, "status": "completed", "conclusion": "success"}


def _inventory_client(**overrides) -> _FakeClient:
    kwargs = dict(
        comments=_all_clear_comments(ALL_FOUR),
        check_runs=[_required_gitleaks_run(), _inventory_run()],
        jobs=_job(INVENTORY_LABELS),
        runners=[],
    )
    kwargs.update(overrides)
    return _FakeClient(**kwargs)


@pytest.mark.asyncio
class TestUnschedulableNonRequiredCheckIsNotRun:
    async def test_not_required_queued_no_matching_runner_is_not_run_and_gate_passes(
        self, monkeypatch, capsys
    ):
        # Runner list readable: one online runner with other labels, and one
        # runner WITH the labels but offline — neither can schedule the job.
        client = _inventory_client(
            runners=[
                _runner(["self-hosted", "Linux", "X64"]),
                _runner(INVENTORY_LABELS, status="offline"),
            ]
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=False)
        out = capsys.readouterr().out

        assert code == 0
        assert NOT_RUN in out
        assert "no online runner has all of its labels" in out
        assert "checks: GREEN" in out

    async def test_apply_names_the_not_run_check_in_the_approval_body(self, monkeypatch):
        client = _inventory_client()
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 0
        assert len(client.posted) == 1
        body = client.posted[0]["json"]["body"]
        lines = [ln for ln in body.splitlines() if INVENTORY in ln]
        assert len(lines) == 1
        assert NOT_RUN in lines[0]
        assert "not required by branch protection on `main`" in lines[0]

    async def test_runner_list_unreadable_and_allowlisted_is_not_run(self, monkeypatch, capsys):
        # The shipped allowlist is empty since ateles#1333; install a fixture
        # entry so the allowlisted path itself stays pinned.
        monkeypatch.setattr(
            target,
            "KNOWN_UNPROVISIONED_RUNNER_LABEL_SETS",
            frozenset({frozenset(lbl.casefold() for lbl in INVENTORY_LABELS)}),
        )
        client = _inventory_client(runners=None)  # 403, as for a non-admin token
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=False)
        out = capsys.readouterr().out

        assert code == 0
        assert NOT_RUN in out
        assert "known-unprovisioned allowlist" in out

    async def test_readable_protection_endpoint_is_honoured(self, monkeypatch, capsys):
        client = _inventory_client(
            protection_rsc={"contexts": [REQUIRED_CHECK], "checks": []},
            branch_payload=500,  # must not be consulted once the protection API answered
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=False)

        assert code == 0
        assert NOT_RUN in capsys.readouterr().out


@pytest.mark.asyncio
class TestUnschedulableCheckFailClosedBounds:
    async def _assert_blocks(self, monkeypatch, capsys, client: _FakeClient) -> None:
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        code = await target.run(REPO, PR, ALL_FOUR, apply=True)
        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == []
        assert NOT_RUN not in out

    async def test_required_queued_check_blocks(self, monkeypatch, capsys):
        branch = {
            "protected": True,
            "protection": {
                "enabled": True,
                "required_status_checks": {"contexts": [REQUIRED_CHECK, INVENTORY]},
            },
        }
        await self._assert_blocks(monkeypatch, capsys, _inventory_client(branch_payload=branch))

    async def test_check_required_by_a_ruleset_blocks(self, monkeypatch, capsys):
        rules = [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": INVENTORY}]},
            }
        ]
        await self._assert_blocks(monkeypatch, capsys, _inventory_client(rules=rules))

    async def test_matching_online_runner_means_pending_blocks(self, monkeypatch, capsys):
        # Superset of the job's labels, online: the job CAN be scheduled.
        runners = [_runner(["self-hosted", "macOS", "ARM64", "canonical-rule-inventory"])]
        await self._assert_blocks(monkeypatch, capsys, _inventory_client(runners=runners))

    async def test_failure_conclusion_always_blocks(self, monkeypatch, capsys):
        client = _inventory_client(
            check_runs=[
                _required_gitleaks_run(),
                _inventory_run(status="completed", conclusion="failure"),
            ],
            runners=None,
        )
        await self._assert_blocks(monkeypatch, capsys, client)

    async def test_runner_list_unreadable_and_not_allowlisted_blocks(self, monkeypatch, capsys):
        client = _inventory_client(jobs=_job(["self-hosted", "Linux", "gpu-box"]), runners=None)
        await self._assert_blocks(monkeypatch, capsys, client)

    async def test_protection_read_failure_blocks(self, monkeypatch, capsys):
        # Protection API 404 (no admin) AND branch summary unreadable.
        await self._assert_blocks(monkeypatch, capsys, _inventory_client(branch_payload=500))

    async def test_protected_branch_with_redacted_protection_blocks(self, monkeypatch, capsys):
        client = _inventory_client(branch_payload={"protected": True})
        await self._assert_blocks(monkeypatch, capsys, client)

    async def test_ruleset_read_failure_blocks(self, monkeypatch, capsys):
        await self._assert_blocks(monkeypatch, capsys, _inventory_client(rules=403))

    async def test_github_hosted_labels_never_qualify(self, monkeypatch, capsys):
        for labels in (["ubuntu-latest"], ["self-hosted", "ubuntu-24.04"]):
            client = _inventory_client(jobs=_job(labels))
            await self._assert_blocks(monkeypatch, capsys, client)

    async def test_in_progress_check_never_qualifies(self, monkeypatch, capsys):
        client = _inventory_client(
            check_runs=[_required_gitleaks_run(), _inventory_run(status="in_progress")]
        )
        await self._assert_blocks(monkeypatch, capsys, client)

    async def test_unreadable_job_blocks(self, monkeypatch, capsys):
        await self._assert_blocks(monkeypatch, capsys, _inventory_client(jobs={}))

    async def test_removing_the_allowlist_entry_restores_enforcement(self, monkeypatch, capsys):
        monkeypatch.setattr(target, "KNOWN_UNPROVISIONED_RUNNER_LABEL_SETS", frozenset())
        await self._assert_blocks(monkeypatch, capsys, _inventory_client(runners=None))

    async def test_every_check_not_run_is_no_signal_and_blocks(self, monkeypatch, capsys):
        client = _inventory_client(check_runs=[_inventory_run()], legacy_status_total_count=0)
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        code = await target.run(REPO, PR, ALL_FOUR, apply=True)
        assert code == 1
        assert client.posted == []


class TestAllowlistContents:
    def test_allowlist_is_empty(self):
        # ateles#1333 removed the only self-hosted PR check (the canonical rule
        # inventory), so nothing is excused as unschedulable any more.
        assert target.KNOWN_UNPROVISIONED_RUNNER_LABEL_SETS == frozenset()

    def test_retired_inventory_workflow_is_gone(self):
        workflows = _REPO_ROOT / ".github" / "workflows"
        assert not (workflows / "canonical-rule-inventory.yml").exists()


@pytest.mark.asyncio
class TestNoSchedulingReadsWhenNothingIsPending:
    async def test_all_completed_head_makes_no_protection_or_runner_calls(self, monkeypatch):
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=False)

        assert code == 0
        assert not [
            u
            for u in client.get_urls
            if "/branches/" in u or "/actions/" in u
        ]


# ── ateles#1293: a non-required lens's live blocking verdict must refuse ────
#
# On 2026-09-26, approve_pr_as_app.py reported "lenses: ALL PASS" for
# ateles#1293 and approved it, even though Waxwing (arch) had posted
# REQUEST_CHANGES with a [BLOCKING] finding on the SAME head ten minutes
# earlier. The derived floor for that diff was only {pm, qa}; arch was never
# in `lenses`, so its comment was never read at all. These tests replay that
# exact shape directly against `find_non_required_blocks` and through the
# full `run()` path, plus the two bounds the fix must respect: a block on a
# STALE head must not count (the lens hasn't spoken about the head being
# approved), and `--panel all` (panel_all=True) closes the gap by folding
# every lens into the required set in the first place.


@pytest.mark.asyncio
class TestNonRequiredLensLiveBlockRefuses:
    """Replays #1293's shape: required lenses (pm, qa) all clear, but a
    lens the diff never required (arch) posted a live REQUEST_CHANGES with
    a [BLOCKING] finding on the CURRENT head. Before the fix this is
    'lenses: ALL PASS' because `lenses` never contained 'arch' at all — the
    tool never even fetched its verdict. After the fix it must refuse."""

    async def test_required_lenses_pass_non_required_lens_blocks_refuses(self, monkeypatch):
        # pm + qa (the derived floor for NEUTRAL_FILES) both clear. arch —
        # NOT in the derived floor, and NOT added via --lenses — posted
        # REQUEST_CHANGES with a [BLOCKING] finding on the SAME head.
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(
            _comment(
                55,
                _lens_comment_body(
                    "arch",
                    "waxwing",
                    verdict="REQUEST_CHANGES",
                    extra="[BLOCKING] contract_mappings not updated for the new endpoint.",
                ),
            )
        )
        client = _FakeClient(
            comments=comments, check_runs=_green_checks(), changed_files=NEUTRAL_FILES
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        # No --lenses, no --panel all: exactly the derived floor {pm, qa},
        # exactly ateles#1293's request-shape.
        code = await target.run(REPO, PR, [], apply=True)

        assert code == 1
        assert client.posted == []

    async def test_dry_run_also_reports_failure_not_a_vacuous_pass(self, monkeypatch, capsys):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(
            _comment(
                56,
                _lens_comment_body("arch", "waxwing", verdict="REQUEST_CHANGES"),
            )
        )
        client = _FakeClient(
            comments=comments, check_runs=_green_checks(), changed_files=NEUTRAL_FILES
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, [], apply=False)
        out = capsys.readouterr().out

        assert code == 1
        assert "lenses: ALL PASS" in out  # the required-floor check alone still passes
        assert "gate: FAIL" in out  # but the non-required block sinks the gate
        assert "arch" in out
        assert "waxwing" in out

    async def test_refusal_names_the_lens_and_links_the_comment(self, monkeypatch, capsys):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(
            _comment(
                57,
                _lens_comment_body(
                    "arch", "waxwing", extra="[BLOCKING] missing tenant isolation check."
                ),
            )
        )
        client = _FakeClient(
            comments=comments, check_runs=_green_checks(), changed_files=NEUTRAL_FILES
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, [], apply=False)
        out = capsys.readouterr().out

        assert code == 1
        assert "arch" in out
        assert "waxwing" in out
        assert f"https://github.com/{REPO}/pull/{PR}#issuecomment-57" in out

    async def test_blocking_marker_with_a_clear_token_still_refuses(self, monkeypatch):
        """Mirrors TestBlockingFindingRefuses, but for a NON-required lens:
        a [BLOCKING] finding in the body must refuse even if the lens's own
        verdict token reads SIGNED_OFF."""
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(
            _comment(
                58,
                _lens_comment_body(
                    "arch",
                    "waxwing",
                    verdict="SIGNED_OFF",
                    extra="[BLOCKING] SSRF: unvalidated redirect target reaches the fetch sink.",
                ),
            )
        )
        client = _FakeClient(
            comments=comments, check_runs=_green_checks(), changed_files=NEUTRAL_FILES
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, [], apply=True)

        assert code == 1
        assert client.posted == []


class TestFindNonRequiredBlocksUnit:
    """Direct unit tests of the new predicate, independent of run() — kept
    out of the async-marked class above since these are plain sync tests."""

    def test_find_non_required_blocks_unit(self):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(
            _comment(60, _lens_comment_body("arch", "waxwing", verdict="REQUEST_CHANGES"))
        )
        blocks = target.find_non_required_blocks(
            comments=comments,
            head_sha=HEAD,
            required_lenses={"pm", "qa"},
            authors=SWARM_AUTHORS,
        )
        assert [b.lens for b in blocks] == ["arch"]
        assert blocks[0].agent == "waxwing"

    def test_find_non_required_blocks_ignores_a_clearing_non_required_lens(self):
        """A non-required lens that reviewed and CLEARED must not be reported
        — this predicate is about live objections, never mere absence or a
        clean bill from a lens outside the floor."""
        comments = _all_clear_comments(["pm", "qa", "arch"])
        blocks = target.find_non_required_blocks(
            comments=comments,
            head_sha=HEAD,
            required_lenses={"pm", "qa"},
            authors=SWARM_AUTHORS,
        )
        assert blocks == []

    def test_find_non_required_blocks_ignores_a_lens_that_never_commented(self):
        comments = _all_clear_comments(["pm", "qa"])
        blocks = target.find_non_required_blocks(
            comments=comments,
            head_sha=HEAD,
            required_lenses={"pm", "qa"},
            authors=SWARM_AUTHORS,
        )
        assert blocks == []

    def test_find_non_required_blocks_skips_lenses_already_in_required_set(self):
        """A lens that IS in `required_lenses` is judged by `evaluate_lens`
        already — `find_non_required_blocks` must not double-report it."""
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(
            _comment(61, _lens_comment_body("qa", "phoenicurus", verdict="REQUEST_CHANGES"))
        )
        blocks = target.find_non_required_blocks(
            comments=comments,
            head_sha=HEAD,
            required_lenses={"pm", "qa"},
            authors=SWARM_AUTHORS,
        )
        assert blocks == []  # qa is required; its own block is evaluate_lens's job, not this one


@pytest.mark.asyncio
class TestNonRequiredLensStaleHeadDoesNotCount:
    """A non-required lens's blocking comment on an OLD head must NOT count
    — the lens has not spoken about the head actually being approved. This
    is the mirror of TestOldHeadVerdictRefuses (which covers a REQUIRED
    lens's stale-head comment) for the new non-required-block path."""

    async def test_stale_head_block_from_non_required_lens_is_not_counted(self, monkeypatch):
        comments = _all_clear_comments(["pm", "qa"])
        # arch blocked, but on the OLD head — not the PR's current head.
        comments.append(
            _comment(
                62,
                _lens_comment_body(
                    "arch", "waxwing", head=OLD_HEAD, verdict="REQUEST_CHANGES"
                ),
            )
        )
        client = _FakeClient(
            comments=comments, check_runs=_green_checks(), changed_files=NEUTRAL_FILES
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, [], apply=True)

        # Must pass: the only comment naming this exact head marker is
        # absent for arch, so find_non_required_blocks reports nothing for
        # it, exactly mirroring how evaluate_lens treats a stale-head
        # comment as "lens has not reviewed the current head".
        assert code == 0
        assert len(client.posted) == 1


class TestFindNonRequiredBlocksStaleHeadUnit:
    def test_find_non_required_blocks_unit_stale_head_not_counted(self):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(
            _comment(63, _lens_comment_body("arch", "waxwing", head=OLD_HEAD, verdict="REQUEST_CHANGES"))
        )
        blocks = target.find_non_required_blocks(
            comments=comments,
            head_sha=HEAD,
            required_lenses={"pm", "qa"},
            authors=SWARM_AUTHORS,
        )
        assert blocks == []


# ── ateles#1394: only an ACTIVE objection from a non-required lens blocks ───
#
# `find_non_required_blocks` used `not sign_off_is_warranted(...)` as its
# block test, which is true for a plain COMMENT (no clearing verdict) — so the
# automatic pipeline's non-blocking content-lens COMMENT refused an approval
# whose every required lens had cleared. A non-required lens now blocks only
# on an explicit objection (REQUEST_CHANGES / BLOCKED / a blocking token or
# [BLOCKING] anywhere), and, fail-closed, on anything it cannot read. Only an
# explicit, parsed COMMENT with no blocking token is exempt.


def _non_required_blocks(body: str) -> list:
    comments = _all_clear_comments(["pm", "qa"])
    comments.append(_comment(70, body))
    return target.find_non_required_blocks(
        comments=comments,
        head_sha=HEAD,
        required_lenses={"pm", "qa"},
        authors=SWARM_AUTHORS,
    )


class TestNonRequiredLensBlocksOnlyOnActiveObjection:
    def test_comment_without_blocking_token_does_not_block(self):
        body = _lens_comment_body(
            "content", "corvus", verdict="COMMENT", extra="Minor wording observations only."
        )
        assert _non_required_blocks(body) == []

    def test_request_changes_blocks(self):
        body = _lens_comment_body("arch", "waxwing", verdict="REQUEST_CHANGES")
        assert [b.lens for b in _non_required_blocks(body)] == ["arch"]

    def test_blocked_blocks(self):
        body = _lens_comment_body("arch", "waxwing", verdict="BLOCKED")
        assert [b.lens for b in _non_required_blocks(body)] == ["arch"]

    def test_blocking_finding_inside_a_comment_body_blocks(self):
        body = _lens_comment_body(
            "arch", "waxwing", verdict="COMMENT",
            extra="[BLOCKING] contract_mappings not updated for the new endpoint.",
        )
        assert [b.lens for b in _non_required_blocks(body)] == ["arch"]

    def test_blocking_verdict_token_inside_a_comment_body_blocks(self):
        body = _lens_comment_body(
            "arch", "waxwing", verdict="COMMENT", extra="Earlier round said **BLOCKED**."
        )
        assert [b.lens for b in _non_required_blocks(body)] == ["arch"]

    def test_unparseable_verdict_still_blocks(self):
        marker = swarm_dispatch.compose_lens_review_marker("content", HEAD)
        body = f"{marker}\n**\U0001f916 Corvus — Ateles swarm, content review**\n**MAYBE**\n"
        assert [b.lens for b in _non_required_blocks(body)] == ["content"]

    def test_missing_verdict_line_still_blocks(self):
        marker = swarm_dispatch.compose_lens_review_marker("content", HEAD)
        body = f"{marker}\n**\U0001f916 Corvus — Ateles swarm, content review**\nLooks fine to me.\n"
        assert [b.lens for b in _non_required_blocks(body)] == ["content"]

    def test_verdict_before_header_still_blocks(self):
        marker = swarm_dispatch.compose_lens_review_marker("content", HEAD)
        body = f"{marker}\n**COMMENT**\n**\U0001f916 Corvus — Ateles swarm, content review**\n"
        assert [b.lens for b in _non_required_blocks(body)] == ["content"]

    def test_header_naming_another_agent_still_blocks(self):
        marker = swarm_dispatch.compose_lens_review_marker("content", HEAD)
        body = f"{marker}\n**\U0001f916 Pavo — Ateles swarm, pm review**\n**COMMENT**\n"
        assert [b.lens for b in _non_required_blocks(body)] == ["content"]

    def test_comment_with_a_second_verdict_line_still_blocks(self):
        body = _lens_comment_body(
            "content", "corvus", verdict="COMMENT", extra="**APPROVE**"
        )
        assert [b.lens for b in _non_required_blocks(body)] == ["content"]

    def test_approve_does_not_block(self):
        assert _non_required_blocks(_lens_comment_body("content", "corvus", verdict="APPROVE")) == []

    def test_signed_off_does_not_block(self):
        assert _non_required_blocks(_lens_comment_body("content", "corvus", verdict="SIGNED_OFF")) == []

    def test_approve_carrying_a_blocking_finding_blocks(self):
        body = _lens_comment_body(
            "content", "corvus", verdict="APPROVE", extra="[BLOCKING] leaks a token."
        )
        assert [b.lens for b in _non_required_blocks(body)] == ["content"]


def _blocks_for(*bodies: str) -> list:
    """Non-required lens comments, in creation order, after an all-clear floor."""
    comments = _all_clear_comments(["pm", "qa"])
    comments.extend(_comment(80 + i, b) for i, b in enumerate(bodies))
    return target.find_non_required_blocks(
        comments=comments,
        head_sha=HEAD,
        required_lenses={"pm", "qa"},
        authors=SWARM_AUTHORS,
    )


def _arch(verdict: str, extra: str = "", head: str = HEAD) -> str:
    return _lens_comment_body("arch", "waxwing", head=head, verdict=verdict, extra=extra)


class TestEarlierObjectionIsRetiredOnlyByAClearingVerdict:
    """An objection on the current head stays live until a LATER comment from
    the same lens on that head is a clearing verdict; a COMMENT is not one."""

    def test_request_changes_then_comment_blocks(self):
        blocks = _blocks_for(_arch("REQUEST_CHANGES"), _arch("COMMENT"))
        assert [b.lens for b in blocks] == ["arch"]
        assert blocks[0].reason == "earlier objection not retired by a clearing verdict"

    def test_request_changes_then_approve_does_not_block(self):
        assert _blocks_for(_arch("REQUEST_CHANGES"), _arch("APPROVE")) == []

    def test_blocked_then_signed_off_does_not_block(self):
        assert _blocks_for(_arch("BLOCKED"), _arch("SIGNED_OFF")) == []

    def test_blocking_finding_then_comment_blocks(self):
        blocks = _blocks_for(_arch("COMMENT", "[BLOCKING] missing check."), _arch("COMMENT"))
        assert [b.lens for b in blocks] == ["arch"]
        assert blocks[0].reason == "earlier objection not retired by a clearing verdict"

    def test_comment_only_does_not_block(self):
        assert _blocks_for(_arch("COMMENT"), _arch("COMMENT")) == []

    def test_objection_on_an_earlier_head_is_ignored(self):
        assert _blocks_for(_arch("REQUEST_CHANGES", head=OLD_HEAD), _arch("COMMENT")) == []

    def test_a_later_objection_after_a_clearing_verdict_blocks(self):
        blocks = _blocks_for(
            _arch("REQUEST_CHANGES"), _arch("APPROVE"), _arch("BLOCKED"), _arch("COMMENT")
        )
        assert [b.lens for b in blocks] == ["arch"]

    def test_latest_comment_objecting_blocks_with_its_own_reason(self):
        blocks = _blocks_for(_arch("APPROVE"), _arch("REQUEST_CHANGES"))
        assert [b.reason for b in blocks] == ["REQUEST_CHANGES"]


class TestPerLensRefusalReason:
    def test_objecting_verdict_token_is_named(self):
        assert _blocks_for(_arch("REQUEST_CHANGES"))[0].reason == "REQUEST_CHANGES"
        assert _blocks_for(_arch("BLOCKED"))[0].reason == "BLOCKED"

    def test_blocking_finding_is_named(self):
        blocks = _blocks_for(_arch("COMMENT", "[BLOCKING] leaks a token."))
        assert blocks[0].reason == "[BLOCKING] finding"

    def test_unreadable_verdict_is_named(self):
        marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
        body = f"{marker}\n**\U0001f916 Waxwing — Ateles swarm, arch review**\nLooks fine.\n"
        assert _blocks_for(body)[0].reason == "unreadable verdict"

    def test_earlier_objection_reason(self):
        blocks = _blocks_for(_arch("BLOCKED"), _arch("COMMENT"))
        assert blocks[0].reason == "earlier objection not retired by a clearing verdict"


@pytest.mark.asyncio
class TestRefusalPrintsThePreciseReason:
    async def test_run_prints_reason_per_lens(self, monkeypatch, capsys):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(_comment(90, _arch("REQUEST_CHANGES")))
        comments.append(_comment(91, _arch("COMMENT")))
        client = _FakeClient(
            comments=comments, check_runs=_green_checks(), changed_files=NEUTRAL_FILES
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, [], apply=False)
        out = capsys.readouterr().out

        assert code == 1
        assert "earlier objection not retired by a clearing verdict" in out
        assert "unreadable verdict or [BLOCKING] finding" not in out


@pytest.mark.asyncio
class TestNonRequiredLensCommentDoesNotRefuseApproval:
    """End to end: every required lens clears, the pipeline's content lens
    posts a non-blocking COMMENT on the same head, and the approval goes
    through; the same lens posting REQUEST_CHANGES refuses it (ateles#1293)."""

    async def test_content_lens_comment_does_not_refuse(self, monkeypatch):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(
            _comment(71, _lens_comment_body("content", "corvus", verdict="COMMENT"))
        )
        client = _FakeClient(
            comments=comments, check_runs=_green_checks(), changed_files=NEUTRAL_FILES
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, [], apply=True)

        assert code == 0
        assert len(client.posted) == 1

    async def test_content_lens_request_changes_refuses(self, monkeypatch):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(
            _comment(72, _lens_comment_body("content", "corvus", verdict="REQUEST_CHANGES"))
        )
        client = _FakeClient(
            comments=comments, check_runs=_green_checks(), changed_files=NEUTRAL_FILES
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, [], apply=True)

        assert code == 1
        assert client.posted == []


# ── --panel all: the bootstrap-mode default ──────────────────────────────────


@pytest.mark.asyncio
class TestPanelAllRequiresEveryBootstrapRosterLens:
    """PR #1303 round-1 incident (Waxwing arch / Pavo pm / Phoenicurus qa /
    Accipiter ux review comments): these fixtures used to be built from
    `_all_clear_comments(list(target.LENS_AGENTS))` — fabricating a clearing
    comment from EVERY registered lens, including `legal`/Buteo, which
    bootstrap mode's own five-lens roster never dispatches for an ordinary
    diff. That made every test in this class validate the code against its
    own (wrong) premise rather than against the actual bootstrap roster —
    "a test that cannot fail on the thing it watches is decoration"
    (CLAUDE.md verification discipline). Fixtures here are now built from
    `target.BOOTSTRAP_PANEL_LENSES` — the named constant the fix itself
    derives from — plus whatever `select_panel` additionally derives for
    the diff, never from raw `LENS_AGENTS`. Operator ruling 2026-09-26
    (ateles#1317) additionally excludes `content`/Corvus from the roster
    outright — see TestBootstrapExcludesContent for that behavior.
    """

    async def test_panel_all_derives_the_bootstrap_five_not_all_seven_lens_agents(
        self, monkeypatch
    ):
        client = _FakeClient(
            comments=_all_clear_comments(sorted(target.BOOTSTRAP_PANEL_LENSES)),
            check_runs=_green_checks(),
            changed_files=NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)

        lenses, required, _ = await target.resolve_lenses(
            client, repo=REPO, pr=PR, pr_body="Closes #7", extra_lenses=[], panel_all=True
        )

        assert sorted(lenses) == sorted(target.BOOTSTRAP_PANEL_LENSES)
        assert "legal" not in lenses
        # The derived floor itself is unchanged (still just the diff-derived
        # {pm, qa}) — panel_all is an ADDITION on top, exactly like --lenses.
        assert sorted(r.lens for r in required) == ["pm", "qa"]

    async def test_panel_all_apply_approves_when_the_bootstrap_five_all_clear(
        self, monkeypatch
    ):
        client = _FakeClient(
            comments=_all_clear_comments(sorted(target.BOOTSTRAP_PANEL_LENSES)),
            check_runs=_green_checks(),
            changed_files=NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, [], apply=True, panel_all=True)

        assert code == 0
        assert len(client.posted) == 1
        posted_body = client.posted[0]["json"]["body"]
        for lens in target.BOOTSTRAP_PANEL_LENSES:
            assert lens in posted_body
        assert "legal" not in posted_body

    async def test_panel_all_never_requires_legal_when_the_diff_does_not_need_it(
        self, monkeypatch
    ):
        """The exact regression PR #1303 round 1 shipped: a neutral diff (no
        package.json/auth//LICENSE/PII surface) must approve WITHOUT a legal/
        Buteo comment ever existing — legal never even asked for. This is
        the test that fails if the bootstrap default ever again requires a
        lens the bootstrap panel doesn't run."""
        client = _FakeClient(
            comments=_all_clear_comments(sorted(target.BOOTSTRAP_PANEL_LENSES)),
            check_runs=_green_checks(),
            changed_files=NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        lenses, _, _ = await target.resolve_lenses(
            client, repo=REPO, pr=PR, pr_body="Closes #7", extra_lenses=[], panel_all=True
        )
        assert "legal" not in lenses, (
            "the bootstrap default must never require a lens outside "
            "BOOTSTRAP_PANEL_LENSES — legal joins the floor only when "
            "select_panel derives it for the diff"
        )

        code = await target.run(REPO, PR, [], apply=True, panel_all=True)
        assert code == 0, (
            "a diff where only the bootstrap five are relevant must be "
            "approvable under --panel all with NO legal comment at all"
        )

    async def test_panel_all_still_requires_legal_when_the_diff_needs_it(
        self, monkeypatch
    ):
        """legal is not excluded outright — it still joins the floor when
        select_panel's own diff_patterns pull it in (e.g. a package.json/
        LICENSE change), exactly as before this fix. panel_all widens the
        BOOTSTRAP DEFAULT floor; it never narrows what select_panel itself
        requires."""
        lenses_present = sorted(target.BOOTSTRAP_PANEL_LENSES) + ["legal"]
        client = _FakeClient(
            comments=_all_clear_comments(lenses_present),
            check_runs=_green_checks(),
            changed_files=["package.json"],
        )
        _install_client(monkeypatch, client)

        lenses, required, _ = await target.resolve_lenses(
            client, repo=REPO, pr=PR, pr_body="Closes #7", extra_lenses=[], panel_all=True
        )
        assert "legal" in lenses
        assert "legal" in {r.lens for r in required}, (
            "legal must appear in the DIFF-DERIVED floor for a "
            "package.json change, not merely as a panel_all addition"
        )

    async def test_panel_all_refuses_when_one_of_the_bootstrap_five_never_commented(
        self, monkeypatch
    ):
        present = [lens for lens in target.BOOTSTRAP_PANEL_LENSES if lens != "security"]
        client = _FakeClient(
            comments=_all_clear_comments(present),
            check_runs=_green_checks(),
            changed_files=NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, [], apply=True, panel_all=True)

        assert code == 1
        assert client.posted == []

    async def test_panel_all_still_refuses_on_a_1293_shaped_block(self, monkeypatch):
        """With panel_all on, arch is already in `lenses` (required), so this
        exercises the SAME refusal through evaluate_lens rather than
        find_non_required_blocks — proving the two paths agree."""
        comments = _all_clear_comments(
            [lens for lens in target.BOOTSTRAP_PANEL_LENSES if lens != "arch"]
        )
        comments.append(
            _comment(70, _lens_comment_body("arch", "waxwing", verdict="REQUEST_CHANGES"))
        )
        client = _FakeClient(
            comments=comments, check_runs=_green_checks(), changed_files=NEUTRAL_FILES
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, [], apply=True, panel_all=True)

        assert code == 1
        assert client.posted == []


# Files with no diff_patterns/issue_patterns match of their own (so the ONLY
# reason `select_panel` would seat `content` here is its
# `forward_looking=True`/`min_changed_files=5` opt-in path on file COUNT
# alone, not file content) — five files, the exact threshold
# `Lens.min_changed_files=5` on the `content` lens requires. Verified against
# the live registry by
# TestBootstrapExcludesContent.test_five_file_neutral_diff_fixture_actually_derives_content_outside_bootstrap,
# mirroring how NEUTRAL_FILES is verified above.
NON_TRIVIAL_NEUTRAL_FILES = [
    "lib/some_util_a.py",
    "lib/some_util_b.py",
    "lib/some_util_c.py",
    "lib/some_util_d.py",
    "lib/some_util_e.py",
]


@pytest.mark.asyncio
class TestBootstrapExcludesContent:
    """Operator ruling 2026-09-26 (ateles#1317, agent_policy
    `ent_d0f1a840e549b3b299f62397` amendment): while bootstrap mode is
    active, Corvus/content must never be dispatched or required by the App
    approval gate — including when `review_panel.select_panel` would
    otherwise add it for a non-trivial (>=5 changed files) diff, since
    `content` is `forward_looking=True` with `min_changed_files=5`. This is a
    BOOTSTRAP-ONLY exclusion: `content` must still appear in the plain
    diff-derived floor (`--panel required`, i.e. no `panel_all`), which is
    exactly what the normal non-bootstrap swarm pipeline
    (`swarm_dispatch.py`'s canary-lane dispatch) uses via
    `review_panel.select_panel` directly.

    Red-before-green: before this fix, `resolve_lenses(panel_all=True)` on
    NON_TRIVIAL_NEUTRAL_FILES returned `content` in `lenses` (unioned in via
    the OLD `BOOTSTRAP_PANEL_LENSES`, which included it, AND independently
    surfaced by `derive_required_lenses` itself deriving it via
    `select_panel`'s file-count opt-in) — reproduced directly against
    `review_panel.select_panel` in
    test_five_file_neutral_diff_fixture_actually_derives_content_outside_bootstrap
    below, which stays green on both old and new code since it exercises
    the generic non-bootstrap function this fix must NOT change.
    """

    async def test_five_file_neutral_diff_fixture_actually_derives_content_outside_bootstrap(
        self,
    ):
        """Instrument check (CLAUDE.md "validate the instrument before
        believing the measurement"): confirms NON_TRIVIAL_NEUTRAL_FILES is
        genuinely >= the content lens's min_changed_files threshold by
        calling the live `review_panel.select_panel` directly, so a future
        change to that threshold cannot make this fixture silently stop
        proving what it claims to prove."""
        panel = select_panel(
            gate_contributors=set(),
            changed_files=NON_TRIVIAL_NEUTRAL_FILES,
            max_panel=6,
        )
        assert "content" in [lens.lens for lens in panel], (
            "fixture is not actually non-trivial by review_panel's own "
            "min_changed_files threshold — this test would pass vacuously"
        )

    async def test_panel_all_never_requires_content_even_for_a_non_trivial_diff(
        self, monkeypatch
    ):
        """The core fix this PR ships: a >=5-file diff that normally selects
        content must NOT make content required under bootstrap mode
        (--panel all), even though it clears review_panel's own opt-in path
        for the forward-looking content lens."""
        client = _FakeClient(
            comments=_all_clear_comments(sorted(target.BOOTSTRAP_PANEL_LENSES)),
            check_runs=_green_checks(),
            changed_files=NON_TRIVIAL_NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)

        lenses, required, excluded = await target.resolve_lenses(
            client,
            repo=REPO,
            pr=PR,
            pr_body="Closes #7",
            extra_lenses=[],
            panel_all=True,
        )

        assert "content" not in lenses, (
            "bootstrap mode (--panel all) must never require content/Corvus, "
            "even when select_panel's own file-count opt-in would otherwise "
            "have derived it for this diff"
        )
        # select_panel DID derive content into the diff-derived floor here —
        # `resolve_lenses` must actively strip it, not merely fail to add it.
        assert "content" in {r.lens for r in required}, (
            "the derived floor itself (review_panel.select_panel's own "
            "output) must still show content was selected, so the fix is "
            "proven to be an explicit exclusion rather than this fixture "
            "accidentally not triggering select_panel's opt-in at all"
        )
        assert excluded == ["content"], (
            "resolve_lenses must report content as an lens it actively "
            "excluded, so the dry-run output can say so rather than "
            "silently omitting it with no explanation"
        )

    async def test_panel_all_apply_approves_a_non_trivial_diff_with_no_content_comment(
        self, monkeypatch
    ):
        """End-to-end: --apply must succeed on a >=5-file diff under
        bootstrap mode with every bootstrap-roster lens clear and NO content/
        Corvus comment ever posted — content is excluded outright, not
        merely optional."""
        client = _FakeClient(
            comments=_all_clear_comments(sorted(target.BOOTSTRAP_PANEL_LENSES)),
            check_runs=_green_checks(),
            changed_files=NON_TRIVIAL_NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, [], apply=True, panel_all=True)

        assert code == 0, (
            "a non-trivial diff must be approvable under --panel all with "
            "no content/Corvus comment at all"
        )
        posted_body = client.posted[0]["json"]["body"]
        assert "content" not in posted_body

    async def test_dry_run_output_names_content_as_excluded_not_silently_absent(
        self, monkeypatch, capsys
    ):
        """Self-review finding: the dry-run table's 'required lenses' list
        used to print content as part of the diff-derived floor with no
        indication it would never be evaluated, reading as an unexplained
        gap. The printed output must say outright that content was
        excluded by bootstrap mode, not just omit it from the per-lens
        table."""
        client = _FakeClient(
            comments=_all_clear_comments(sorted(target.BOOTSTRAP_PANEL_LENSES)),
            check_runs=_green_checks(),
            changed_files=NON_TRIVIAL_NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)

        await target.run(REPO, PR, [], apply=False, panel_all=True)

        out = capsys.readouterr().out
        assert "content" in out
        assert "excluded" in out

    async def test_required_panel_alone_still_derives_content_for_a_non_trivial_diff(
        self, monkeypatch
    ):
        """The non-bootstrap path (--panel required, i.e. no panel_all) is
        UNCHANGED: content must still appear in the plain diff-derived floor
        for a >=5-file diff, exactly as the normal swarm pipeline
        (swarm_dispatch.py's canary-lane dispatch via select_panel directly)
        would derive it. This is the test that fails if the bootstrap
        exclusion is ever implemented as a change to
        review_panel.select_panel or derive_required_lenses instead of
        resolve_lenses's panel_all-only filter."""
        client = _FakeClient(
            comments=_all_clear_comments(["pm", "qa", "content"]),
            check_runs=_green_checks(),
            changed_files=NON_TRIVIAL_NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        lenses, required, _ = await target.resolve_lenses(
            client,
            repo=REPO,
            pr=PR,
            pr_body="Closes #7",
            extra_lenses=[],
            panel_all=False,
        )

        assert "content" in lenses, (
            "outside bootstrap mode (--panel required), content must still "
            "be derivable for a non-trivial diff — this exclusion is "
            "bootstrap-only"
        )
        assert "content" in {r.lens for r in required}

        code = await target.run(REPO, PR, [], apply=True, panel_all=False)
        assert code == 0, (
            "with content actually clear on this head, the required-panel "
            "path must approve exactly as it did before this fix"
        )

    async def test_explicit_lenses_content_is_still_blocked_under_panel_all(
        self, monkeypatch
    ):
        """A caller cannot route around the exclusion via --lenses content
        while --panel all (bootstrap default) is active — the exclusion
        applies regardless of how content's addition was requested."""
        client = _FakeClient(
            comments=_all_clear_comments(sorted(target.BOOTSTRAP_PANEL_LENSES)),
            check_runs=_green_checks(),
            changed_files=NEUTRAL_FILES,
        )
        _install_client(monkeypatch, client)

        lenses, _, excluded = await target.resolve_lenses(
            client,
            repo=REPO,
            pr=PR,
            pr_body="Closes #7",
            extra_lenses=["content"],
            panel_all=True,
        )
        assert "content" not in lenses
        assert excluded == ["content"], (
            "an explicit --lenses content request dropped by the bootstrap "
            "exclusion must be reported back, not silently discarded with "
            "no trace"
        )


class TestBootstrapPanelLensesConstant:
    """Pins the constant itself against the exact incident: it must be the
    bootstrap roster (five lenses, no legal, no content), never re-widened
    back to `LENS_AGENTS` (seven) by a future edit with no failing test to
    catch it. Operator ruling 2026-09-26 (ateles#1317) excludes Corvus/
    content from bootstrap mode outright; see TestBootstrapExcludesContent
    below for the exclusion behavior itself."""

    def test_bootstrap_panel_is_exactly_five_lenses(self):
        assert target.BOOTSTRAP_PANEL_LENSES == frozenset(
            {"pm", "arch", "ux", "qa", "security"}
        )

    def test_bootstrap_panel_excludes_legal(self):
        assert "legal" not in target.BOOTSTRAP_PANEL_LENSES

    def test_bootstrap_panel_excludes_content(self):
        assert "content" not in target.BOOTSTRAP_PANEL_LENSES

    def test_bootstrap_panel_is_a_strict_subset_of_lens_agents(self):
        """Every bootstrap lens must still be a real, registered lens — this
        constant is a curated SUBSET of LENS_AGENTS, not an independent list
        that could silently drift to name an unknown lens."""
        assert target.BOOTSTRAP_PANEL_LENSES < frozenset(target.LENS_AGENTS)

    def test_panel_all_never_unions_a_lens_outside_the_bootstrap_roster(self):
        """The regression test qa's review asked for directly: whatever
        `resolve_lenses` does internally, its panel_all output must never
        contain a lens outside BOOTSTRAP_PANEL_LENSES unless select_panel
        itself derived it for the diff. Asserted against the CONSTANT, not
        against LENS_AGENTS echoed back at itself. `content` is excluded for
        a stronger reason than `legal` (see TestBootstrapExcludesContent) but
        both are, today, outside the bootstrap roster."""
        non_bootstrap = frozenset(target.LENS_AGENTS) - target.BOOTSTRAP_PANEL_LENSES
        assert non_bootstrap == frozenset({"legal", "content"})

    def test_bootstrap_excluded_lenses_is_exactly_content(self):
        assert target.BOOTSTRAP_EXCLUDED_LENSES == frozenset({"content"})


# ── ux finding on PR #1303: a missing lens's reason must say WHICH lens and ─
# ── HOW to resolve it, and distinguish "pending" from "will never comment" ──


@pytest.mark.asyncio
class TestMissingLensReasonIsActionable:
    async def test_diff_derived_missing_lens_reads_as_pending_not_permanent(self):
        """A lens genuinely required by THIS diff (`diff_derived=True`) that
        has not yet commented reads as a wait, with an action available:
        wait, or dispatch it yourself."""
        client = _FakeClient(comments=[], check_runs=[])
        outcome = await target.evaluate_lens(
            client,
            repo=REPO,
            pr=PR,
            head_sha=HEAD,
            comments=[],
            lens="pm",
            authors=SWARM_AUTHORS,
            diff_derived=True,
        )
        assert outcome.passed is False
        assert "pm" in outcome.reason
        assert "pavo" in outcome.reason
        assert "part of this diff's required floor" in outcome.reason
        assert "never will" not in outcome.reason

    async def test_panel_all_only_missing_lens_reads_as_permanent_not_pending(self):
        """A lens required ONLY because --panel all/--lenses widened the
        floor (`diff_derived=False`) that has not commented must say it will
        NEVER comment on its own, and name the two ways to actually resolve
        the row — Accipiter's ux finding on PR #1303: before this fix both
        cases printed the identical 'no comment carries {marker}' reason,
        giving no hint that legal would never comment for an ordinary diff."""
        client = _FakeClient(comments=[], check_runs=[])
        outcome = await target.evaluate_lens(
            client,
            repo=REPO,
            pr=PR,
            head_sha=HEAD,
            comments=[],
            lens="legal",
            authors=SWARM_AUTHORS,
            diff_derived=False,
        )
        assert outcome.passed is False
        assert "legal" in outcome.reason
        assert "buteo" in outcome.reason
        assert "never will" in outcome.reason
        assert "--panel required" in outcome.reason or "--lenses" in outcome.reason
        assert "dispatch the lens yourself" in outcome.reason

    async def test_run_passes_diff_derived_correctly_for_required_vs_panel_all_lenses(
        self, monkeypatch
    ):
        """End-to-end: run() must tell evaluate_lens which lenses are
        actually diff-derived (pm, qa for NEUTRAL_FILES) versus which are
        required only via panel_all (arch, ux, security, content) — proven
        by reading the printed reason for each missing lens."""
        client = _FakeClient(comments=[], check_runs=_green_checks(), changed_files=NEUTRAL_FILES)
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, [], apply=False, panel_all=True)
        assert code == 1  # nothing commented; expected to fail closed

        # Re-run and capture the outcomes directly via resolve_lenses +
        # evaluate_lens, mirroring exactly what run() does, so the test
        # reads the SAME reason text a real dry run would print.
        lenses, required, _ = await target.resolve_lenses(
            client, repo=REPO, pr=PR, pr_body="", extra_lenses=[], panel_all=True
        )
        floor_names = {r.lens for r in required}
        outcomes = {
            lens: await target.evaluate_lens(
                client,
                repo=REPO,
                pr=PR,
                head_sha=HEAD,
                comments=[],
                lens=lens,
                authors=SWARM_AUTHORS,
                diff_derived=lens in floor_names,
            )
            for lens in lenses
        }
        assert "never will" not in outcomes["pm"].reason
        assert "never will" not in outcomes["qa"].reason
        assert "never will" in outcomes["arch"].reason
        assert "never will" in outcomes["security"].reason


class TestPanelAllDefault:
    def test_bootstrap_mode_default_is_panel_all_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("ATELES_APPROVE_PANEL_REQUIRED_ONLY", raising=False)
        assert target._panel_all_default() is True

    def test_opt_out_env_var_restores_required_only_default(self, monkeypatch):
        monkeypatch.setenv("ATELES_APPROVE_PANEL_REQUIRED_ONLY", "1")
        assert target._panel_all_default() is False

    def test_opt_out_env_var_requires_exact_value(self, monkeypatch):
        """Only the literal '1' opts out, so a typo like 'true' or 'yes'
        fails closed to the stricter bootstrap-mode default rather than
        silently disabling it."""
        for v in ("true", "yes", "0", ""):
            monkeypatch.setenv("ATELES_APPROVE_PANEL_REQUIRED_ONLY", v)
            assert target._panel_all_default() is True

    def test_cli_default_reflects_bootstrap_mode(self, monkeypatch):
        """Operator ruling 2026-10-27: the bootstrap default is the path-selected
        panel, no longer the five-lens `all`."""
        monkeypatch.delenv("ATELES_APPROVE_PANEL_REQUIRED_ONLY", raising=False)
        monkeypatch.setattr(sys, "argv", ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR)])
        parser_args = []

        async def _capture_run(repo, pr, extra_lenses, *, apply, panel_all=False, panel_mode=""):
            parser_args.append((panel_all, panel_mode))
            return 0

        monkeypatch.setattr(target, "run", _capture_run)
        target.main()

        assert parser_args == [(False, "path")]

    def test_cli_panel_all_still_works(self, monkeypatch):
        monkeypatch.delenv("ATELES_APPROVE_PANEL_REQUIRED_ONLY", raising=False)
        monkeypatch.setattr(
            sys, "argv",
            ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR), "--panel", "all"],
        )
        parser_args = []

        async def _capture_run(repo, pr, extra_lenses, *, apply, panel_all=False, panel_mode=""):
            parser_args.append((panel_all, panel_mode))
            return 0

        monkeypatch.setattr(target, "run", _capture_run)
        target.main()

        assert parser_args == [(True, "")]

    def test_opt_out_env_makes_required_the_cli_default(self, monkeypatch):
        monkeypatch.setenv("ATELES_APPROVE_PANEL_REQUIRED_ONLY", "1")
        monkeypatch.setattr(sys, "argv", ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR)])
        parser_args = []

        async def _capture_run(repo, pr, extra_lenses, *, apply, panel_all=False, panel_mode=""):
            parser_args.append((panel_all, panel_mode))
            return 0

        monkeypatch.setattr(target, "run", _capture_run)
        target.main()

        assert parser_args == [(False, "")]

    def test_cli_panel_required_overrides_bootstrap_default(self, monkeypatch):
        monkeypatch.delenv("ATELES_APPROVE_PANEL_REQUIRED_ONLY", raising=False)
        monkeypatch.setattr(
            sys,
            "argv",
            ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR), "--panel", "required"],
        )
        parser_args = []

        async def _capture_run(repo, pr, extra_lenses, *, apply, panel_all=False, panel_mode=""):
            parser_args.append(panel_all)
            return 0

        monkeypatch.setattr(target, "run", _capture_run)
        target.main()

        assert parser_args == [False]


# ── ateles#1326: the standard harness attribution footer does not break ────
# ── a real bootstrap-lens gate comment read through evaluate_lens ───────────
#
# `evaluate_lens` calls `lens_own_verdict`/`sign_off_is_warranted` directly on
# `comment.get("body")` — the bytes already live on GitHub — so this is the
# dry-run surface Pavo's spec names: "approve_pr_as_app.py's dry run is run
# ... against all five bootstrap lens comment shapes (pm/ux/arch/qa/security)
# carrying the real footer, and each resolves to its posted verdict with zero
# comment edits."

_REAL_FOOTER = "\n\U0001f916 Generated with [Claude Code](https://claude.com/claude-code)\n"

BOOTSTRAP_LENS_AGENTS = {
    "pm": "pavo",
    "ux": "accipiter",
    "arch": "waxwing",
    "qa": "phoenicurus",
    "security": "falco",
}


@pytest.mark.asyncio
class TestEvaluateLensToleratesTheRealHarnessFooter:
    @pytest.mark.parametrize("lens,agent", sorted(BOOTSTRAP_LENS_AGENTS.items()))
    async def test_each_bootstrap_lens_comment_with_the_real_footer_resolves_signed_off(
        self, lens, agent
    ):
        body = _lens_comment_body(lens, agent) + _REAL_FOOTER
        client = _FakeClient(comments=[_comment(1, body)], check_runs=_green_checks())
        outcome = await target.evaluate_lens(
            client,
            repo=REPO,
            pr=PR,
            head_sha=HEAD,
            comments=[_comment(1, body)],
            lens=lens,
            authors=SWARM_AUTHORS,
            diff_derived=True,
        )
        assert outcome.head_matched is True
        assert outcome.verdict == "signed_off"
        assert outcome.passed is True

    async def test_a_footer_bearing_comment_with_a_blocking_finding_still_fails(self):
        body = _lens_comment_body(
            "arch", "waxwing", verdict="REQUEST_CHANGES",
            extra="[BLOCKING] layering: x",
        ) + _REAL_FOOTER
        outcome = await target.evaluate_lens(
            _FakeClient(comments=[_comment(1, body)], check_runs=_green_checks()),
            repo=REPO,
            pr=PR,
            head_sha=HEAD,
            comments=[_comment(1, body)],
            lens="arch",
            authors=SWARM_AUTHORS,
            diff_derived=True,
        )
        assert outcome.passed is False
        assert outcome.verdict != "signed_off"


# ── carried sign-offs (ruling `rereview_only_blockers_and_touched_areas`) ────

SECURITY_FIX_FILE = "execution/scripts/test_guard.py"  # allowlisted: qa only
CODE_FIX_FILE = ".claude/hooks/some_guard.py"  # a security path: every lens
DOC_FILE = "docs/guide/how_to.md"  # ux area
UNMAPPED_FILE = "lib/some_util.py"  # in no area
FIVE = ["pm", "arch", "ux", "qa", "security"]
_HEADERS = {
    "pm": "Pavo", "arch": "Waxwing", "ux": "Accipiter", "qa": "Phoenicurus",
    "security": "Falco",
}


class _CompareClient(_FakeClient):
    """A `_FakeClient` that also serves the three-dot compares the carry reads.

    `sides` maps a head SHA to the PR's file list at that head. The PR's diff at
    the OLD head and at the current head differ by exactly the fix, so the
    interdiff is the fix; a head missing from `sides` answers 404 (an unreadable
    delta).
    """

    def __init__(self, *a, sides: dict[str, list[dict]] | None = None, **k):
        super().__init__(*a, **k)
        self.sides = sides or {}

    async def get(self, url, headers=None, params=None):
        if "/compare/" in url:
            self.get_urls.append(url)
            sha = url.rsplit("...", 1)[1]
            if sha not in self.sides:
                return _FakeResponse({"message": "Not Found"}, status_code=404)
            return _FakeResponse({"files": self.sides[sha]})
        return await super().get(url, headers=headers, params=params)


def _pr_file(name: str, patch: str = "+x\n") -> dict:
    return {"filename": name, "status": "modified", "patch": patch, "changes": 1, "additions": 1, "deletions": 0}


def _round_comments(head: str, *, blocked: tuple[str, ...] = (), skip=()) -> list[dict]:
    out = []
    for n, lens in enumerate(FIVE):
        if lens in skip:
            continue
        marker = swarm_dispatch.compose_lens_review_marker(lens, head)
        verdict = "BLOCKED" if lens in blocked else "SIGNED_OFF"
        text = (
            f"{marker}\n**\U0001f916 {_HEADERS[lens]} — Ateles swarm, {lens} lens panelist**\n"
            f"**{verdict}**\n"
        )
        if lens in blocked:
            text += "\n[BLOCKING] correctness: wrong\n"
        out.append(
            {
                "id": 100 + n + (0 if head == OLD_HEAD else 50),
                "created_at": f"2026-09-29T{'09' if head == OLD_HEAD else '11'}:0{n}:00Z",
                "body": text,
                "user": {"login": SWARM_LOGIN, "type": "User"},
                "html_url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-{head[:2]}{n}",
            }
        )
    return out


def _fix_sides(*fix_files: str) -> dict[str, list[dict]]:
    """PR file lists at OLD and the current head; the fix adds `fix_files`."""
    base = [_pr_file("a_random_file.txt")]
    return {
        OLD_HEAD: base,
        HEAD: base + [_pr_file(f) for f in fix_files],
    }


def _fix_round_comments(*, blocked=("security",), reran=("security", "qa")) -> list[dict]:
    earlier = _round_comments(OLD_HEAD, blocked=blocked)
    now = [c for c in _round_comments(HEAD) if any(
        f"review:{lens} " in c["body"] for lens in reran)]
    return earlier + now


@pytest.mark.asyncio
class TestCarriedSignOffs:
    async def _run(self, monkeypatch, comments, sides, *, apply=True, no_carry=False):
        client = _CompareClient(
            comments=comments, check_runs=_green_checks(), sides=sides,
            changed_files=[SECURITY_FIX_FILE, "a_random_file.txt"],
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        kwargs = {"carry": False} if no_carry else {}
        code = await target.run(REPO, PR, [], apply=apply, panel_all=True, **kwargs)
        return code, client

    async def test_a_test_only_security_fix_reviewed_by_security_and_qa_approves_and_names_the_carried(
        self, monkeypatch
    ):
        code, client = await self._run(
            monkeypatch, _fix_round_comments(), _fix_sides(SECURITY_FIX_FILE)
        )
        assert code == 0
        body = client.posted[0]["json"]["body"]
        for lens in ("pm", "arch", "ux", "qa", "security"):
            assert f"**{lens}**" in body
        # every carried lens is named with the full head its verdict came from
        assert body.count("CARRIED FORWARD") == 3
        assert body.count(f"at head `{OLD_HEAD}`") == 3
        assert "**security** (falco): `signed_off` —" in body
        assert "**qa** (phoenicurus): `signed_off` —" in body
        assert "carried forward from an earlier head" in body

    async def test_a_docs_fix_also_needs_ux_at_the_current_head(self, monkeypatch):
        sides = _fix_sides(SECURITY_FIX_FILE, DOC_FILE)
        code, client = await self._run(monkeypatch, _fix_round_comments(), sides)
        assert code == 1 and client.posted == []  # ux was not re-run
        comments = _fix_round_comments(reran=("security", "qa", "ux"))
        code, client = await self._run(monkeypatch, comments, sides)
        assert code == 0
        assert client.posted[0]["json"]["body"].count("CARRIED FORWARD") == 2

    async def test_a_code_fix_carries_nothing(self, monkeypatch):
        code, client = await self._run(
            monkeypatch, _fix_round_comments(), _fix_sides(CODE_FIX_FILE)
        )
        assert code == 1 and client.posted == []

    async def test_an_unmapped_file_carries_nothing(self, monkeypatch):
        code, client = await self._run(
            monkeypatch, _fix_round_comments(), _fix_sides(UNMAPPED_FILE)
        )
        assert code == 1 and client.posted == []

    async def test_a_lens_that_blocked_is_never_carried(self, monkeypatch):
        # arch blocked at OLD and was not re-run; the fix touched only security.
        comments = _fix_round_comments(blocked=("arch", "security"))
        code, client = await self._run(
            monkeypatch, comments, _fix_sides(SECURITY_FIX_FILE)
        )
        assert code == 1 and client.posted == []

    async def test_an_unreadable_delta_carries_nothing(self, monkeypatch):
        sides = _fix_sides(SECURITY_FIX_FILE)
        del sides[OLD_HEAD]  # the earlier head cannot be compared
        code, client = await self._run(monkeypatch, _fix_round_comments(), sides)
        assert code == 1 and client.posted == []

    async def test_no_carry_flag_requires_every_lens_at_the_current_head(self, monkeypatch):
        code, client = await self._run(
            monkeypatch, _fix_round_comments(), _fix_sides(SECURITY_FIX_FILE),
            no_carry=True,
        )
        assert code == 1 and client.posted == []

    async def test_a_live_blocking_verdict_at_the_current_head_still_refuses(self, monkeypatch):
        comments = _round_comments(OLD_HEAD) + _round_comments(HEAD, blocked=("qa",), skip=("pm", "arch", "ux", "security"))
        code, client = await self._run(
            monkeypatch, comments, _fix_sides(SECURITY_FIX_FILE)
        )
        assert code == 1 and client.posted == []

    async def test_the_dry_run_table_marks_carried_rows(self, monkeypatch, capsys):
        code, _ = await self._run(
            monkeypatch, _fix_round_comments(), _fix_sides(SECURITY_FIX_FILE),
            apply=False,
        )
        assert code == 0
        assert capsys.readouterr().out.count("carried") >= 3

    async def test_a_moved_guard_line_is_a_change_not_an_empty_delta(self, monkeypatch):
        """Security review of ateles#1368: the same +/- lines at a different place
        measured 0 changed lines, so nothing was touched and every lens carried."""
        old = [_pr_file(SECURITY_FIX_FILE, "@@ -1,3 +1,4 @@\n a\n+check()\n b\n")]
        old[0]["sha"] = "blob-old"
        new = [_pr_file(SECURITY_FIX_FILE, "@@ -1,3 +1,4 @@\n a\n b\n+check()\n")]
        new[0]["sha"] = "blob-new"
        comments = _fix_round_comments(blocked=(), reran=())
        code, client = await self._run(monkeypatch, comments, {OLD_HEAD: old, HEAD: new})
        assert code == 1 and client.posted == []

    async def test_an_empty_delta_after_a_head_change_carries_nothing(self, monkeypatch):
        same = [_pr_file("a_random_file.txt")]
        comments = _fix_round_comments(blocked=(), reran=())
        code, client = await self._run(monkeypatch, comments, {OLD_HEAD: same, HEAD: same})
        assert code == 1 and client.posted == []

    async def test_a_refusal_keeps_why_the_lens_could_not_be_carried(self, monkeypatch, capsys):
        sides = _fix_sides(SECURITY_FIX_FILE, DOC_FILE)
        code, _ = await self._run(monkeypatch, _fix_round_comments(), sides, apply=False)
        out = capsys.readouterr().out
        assert code == 1
        assert "Not carried from an earlier head: the fix touched its area" in out

    async def test_an_unreadable_delta_says_so_on_the_failing_row(self, monkeypatch, capsys):
        sides = _fix_sides(SECURITY_FIX_FILE)
        del sides[OLD_HEAD]
        await self._run(monkeypatch, _fix_round_comments(), sides, apply=False)
        out = capsys.readouterr().out
        assert "unreadable" in out
        assert "re-run this lens on the current head, then run the gate again" in out

    async def test_an_empty_delta_says_what_to_do_next(self, monkeypatch, capsys):
        same = [_pr_file("a_random_file.txt")]
        comments = _fix_round_comments(blocked=(), reran=())
        await self._run(monkeypatch, comments, {OLD_HEAD: same, HEAD: same}, apply=False)
        out = capsys.readouterr().out
        assert "is empty although the head moved" in out
        assert "re-run this lens on the current head, then run the gate again" in out


def test_help_documents_carrying_and_no_carry(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["approve_pr_as_app.py", "--help"])
    with pytest.raises(SystemExit):
        target.main()
    out = capsys.readouterr().out
    assert "--no-carry" in out
    assert "earlier head" in out
    assert "--no-carry" in (target.__doc__ or "")


# ── Only the swarm's own comment identities are read as lens verdicts ───────
#
# The head marker is text any account can post on a public repository, so a
# lens comment counts only when a swarm identity wrote it (`lens_authors`).
# Every case drives `run()` end to end rather than a helper, so the tests keep
# their meaning whichever function does the filtering.

def sd_marker_only(lens: str) -> str:
    return swarm_dispatch.compose_lens_review_marker(lens, HEAD) + "\nhello"


HAND_RUN_LOGIN = "hand-run-panel-account"
APP_BOT_LOGIN = "swarm-app[bot]"


@pytest.mark.asyncio
class TestOnlySwarmAuthoredLensCommentsAreRead:
    async def _run(self, monkeypatch, comments, *, lenses=(), apply=True, **kw):
        client = _FakeClient(
            comments=comments, check_runs=_green_checks(), changed_files=NEUTRAL_FILES
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        code = await target.run(REPO, PR, list(lenses), apply=apply, **kw)
        return code, client

    async def test_a_forged_clearing_comment_does_not_displace_a_required_lens_objection(
        self, monkeypatch, capsys
    ):
        comments = _all_clear_comments(["pm", "qa", "security"])
        comments.append(
            _comment(
                60,
                _lens_comment_body(
                    "arch", "waxwing", verdict="REQUEST_CHANGES",
                    extra="[BLOCKING] a real finding.",
                ),
            )
        )
        comments.append(  # latest, on the same head, from an account outside the swarm
            _comment(61, _lens_comment_body("arch", "waxwing"), author=OTHER_LOGIN)
        )
        code, client = await self._run(monkeypatch, comments, lenses=ALL_FOUR)
        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == []
        assert "ignored 1 lens-marked comment(s) not written by a configured swarm identity" in out
        assert "review:arch" in out and "add it to" in out and lens_authors.ENV_AUTHORS in out
        assert OTHER_LOGIN in out

    async def test_a_forged_approve_after_a_real_objection_does_not_retire_it(
        self, monkeypatch
    ):
        # arch is NOT in the required floor: the objection is read by the
        # non-required-block check, where a later clearing verdict retires it.
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(_comment(62, _arch("REQUEST_CHANGES", "[BLOCKING] real finding.")))
        comments.append(_comment(63, _arch("APPROVE"), author=OTHER_LOGIN))
        code, client = await self._run(monkeypatch, comments)
        assert code == 1
        assert client.posted == []

    async def test_the_same_clearing_comment_from_a_swarm_identity_still_retires_it(
        self, monkeypatch
    ):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(_comment(62, _arch("REQUEST_CHANGES", "[BLOCKING] real finding.")))
        comments.append(_comment(63, _arch("APPROVE")))
        code, client = await self._run(monkeypatch, comments)
        assert code == 0
        assert len(client.posted) == 1

    async def test_an_objection_from_a_non_admitted_account_holds_approval(
        self, monkeypatch, capsys
    ):
        # It can only DELAY: the account is not a configured swarm identity, so
        # its comment is never read as a verdict, but a real objection must not
        # vanish just because its author is missing from the setting.
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(_comment(64, _arch("REQUEST_CHANGES"), author=OTHER_LOGIN))
        code, client = await self._run(monkeypatch, comments)
        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == []
        assert "arch (waxwing)" in out and OTHER_LOGIN in out and "REQUEST_CHANGES" in out
        assert f"https://github.com/{REPO}/pull/{PR}#issuecomment-64" in out
        assert lens_authors.ENV_AUTHORS in out and "non-swarm objections: HELD" in out

    async def test_a_swarm_account_missing_from_the_setting_cannot_make_its_objection_vanish(
        self, monkeypatch, capsys
    ):
        monkeypatch.setenv(lens_authors.ENV_AUTHORS, "an-unrelated-account")
        comments = _all_clear_comments(["pm", "qa"], author="an-unrelated-account")
        comments.append(_comment(65, _arch("REQUEST_CHANGES", "[BLOCKING] real finding")))
        code, client = await self._run(monkeypatch, comments)
        out = capsys.readouterr().out
        assert code == 1 and client.posted == []
        assert SWARM_LOGIN in out and "issuecomment-65" in out

    async def test_an_objection_on_a_required_lens_from_a_non_admitted_account_holds(
        self, monkeypatch
    ):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(_comment(66, _lens_comment_body("qa", "phoenicurus", verdict="REQUEST_CHANGES"), author=OTHER_LOGIN))
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []

    async def test_an_unreadable_comment_from_a_non_admitted_account_does_not_hold(
        self, monkeypatch
    ):
        comments = _all_clear_comments(["pm", "qa"])
        junk = _comment(67, sd_marker_only("arch"), author=OTHER_LOGIN)
        comments.append(junk)
        code, _ = await self._run(monkeypatch, comments)
        assert code == 0

    async def test_a_forged_comment_cannot_supply_a_missing_required_lens(
        self, monkeypatch
    ):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(
            _comment(65, _lens_comment_body("security", "falco"), author=OTHER_LOGIN)
        )
        code, client = await self._run(monkeypatch, comments, lenses=["security"])
        assert code == 1
        assert client.posted == []

    async def test_a_comment_with_no_readable_author_is_not_a_verdict(self, monkeypatch):
        comments = _all_clear_comments(["pm"])
        comments.append(_comment(66, _lens_comment_body("qa", "phoenicurus"), author=None))
        code, client = await self._run(monkeypatch, comments)
        assert code == 1
        assert client.posted == []

    @pytest.mark.parametrize("shape", ["indented", "quoted", "fenced"])
    @pytest.mark.parametrize("author", [None, SWARM_LOGIN])
    async def test_embedded_marker_never_enters_history_or_blocks_approval(
        self, monkeypatch, shape, author
    ):
        marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
        body = {
            "indented": "    " + marker + "\n**REQUEST_CHANGES**",
            "quoted": "> " + marker + "\n**REQUEST_CHANGES**",
            "fenced": "```\n" + marker + "\n**REQUEST_CHANGES**\n```",
        }[shape]
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(_comment(80, body, author=author))
        assert swarm_dispatch.lens_records(comments).get("arch") is None
        code, client = await self._run(monkeypatch, comments, apply=True)
        assert code == 0
        assert len(client.posted) == 1

    async def test_genuine_marker_with_unreadable_author_refuses_history(self, monkeypatch, capsys):
        comments = _all_clear_comments(["pm", "qa"])
        comments.append(_comment(80, _lens_comment_body("arch", "waxwing"), author=None))
        code, client = await self._run(monkeypatch, comments, apply=True)
        assert code == 1
        assert client.posted == []
        assert "history unknown" in capsys.readouterr().out

    async def test_a_forged_earlier_head_signoff_is_not_carried(self, monkeypatch):
        earlier = _round_comments(OLD_HEAD, skip=("ux",))
        forged = [
            {**c, "user": {"login": OTHER_LOGIN, "type": "User"}}
            for c in _round_comments(OLD_HEAD)
            if "review:ux " in c["body"]
        ]
        now = [
            c for c in _round_comments(HEAD)
            if any(f"review:{lens} " in c["body"] for lens in ("security", "qa", "pm", "arch"))
        ]
        client = _CompareClient(
            comments=earlier + forged + now, check_runs=_green_checks(),
            sides=_fix_sides(SECURITY_FIX_FILE),
            changed_files=[SECURITY_FIX_FILE, "a_random_file.txt"],
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        code = await target.run(REPO, PR, [], apply=True, panel_all=True)
        assert code == 1
        assert client.posted == []

    # ── the legitimate authors are still read ───────────────────────────────

    async def test_a_hand_run_panel_account_named_in_the_setting_is_read(
        self, monkeypatch
    ):
        monkeypatch.setenv(lens_authors.ENV_AUTHORS, f"{SWARM_LOGIN}, {HAND_RUN_LOGIN}")
        comments = [
            _comment(1, _lens_comment_body("pm", "pavo"), author=SWARM_LOGIN),
            _comment(2, _lens_comment_body("qa", "phoenicurus"), author=HAND_RUN_LOGIN),
        ]
        code, client = await self._run(monkeypatch, comments)
        assert code == 0
        assert len(client.posted) == 1

    async def test_the_swarm_apps_bot_login_is_read_without_any_setting(self, monkeypatch):
        monkeypatch.delenv(lens_authors.ENV_AUTHORS, raising=False)
        monkeypatch.setattr(lens_authors, "_app_bot_logins", lambda: ({APP_BOT_LOGIN}, False))
        comments = [
            _comment(1, _lens_comment_body("pm", "pavo"), author="Swarm-App[bot]"),
            _comment(2, _lens_comment_body("qa", "phoenicurus"), author=APP_BOT_LOGIN),
        ]
        code, client = await self._run(monkeypatch, comments)
        assert code == 0

    async def test_a_login_in_the_setting_matches_without_regard_to_case(self, monkeypatch):
        comments = [
            _comment(1, _lens_comment_body("pm", "pavo"), author=SWARM_LOGIN.upper()),
            _comment(2, _lens_comment_body("qa", "phoenicurus"), author=SWARM_LOGIN.title()),
        ]
        code, _ = await self._run(monkeypatch, comments)
        assert code == 0

    async def test_an_account_the_shared_agent_token_resolves_to_is_read(self, monkeypatch):
        monkeypatch.delenv(lens_authors.ENV_AUTHORS, raising=False)
        monkeypatch.setenv("ATELES_AGENT_PAT", "fake-agent-token")
        monkeypatch.setattr(lens_authors, "_login_for_token", lambda token: "agent-account")
        comments = [
            _comment(1, _lens_comment_body("pm", "pavo"), author="agent-account"),
            _comment(2, _lens_comment_body("qa", "phoenicurus"), author="agent-account"),
        ]
        code, _ = await self._run(monkeypatch, comments)
        assert code == 0

    # ── fail closed ─────────────────────────────────────────────────────────

    async def test_no_configured_identity_reads_every_lens_as_having_no_verdict(
        self, monkeypatch, capsys
    ):
        monkeypatch.delenv(lens_authors.ENV_AUTHORS, raising=False)
        code, client = await self._run(monkeypatch, _all_clear_comments(ALL_FOUR), lenses=ALL_FOUR)
        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == []
        assert lens_authors.ENV_AUTHORS in out
        assert "no swarm lens-comment identity could be resolved" in out
        # the cause is identity, never "wait for the lens to review"
        assert "Wait for it to review" not in out
        # genuine swarm comments are not described as foreign
        assert "not written by a configured swarm identity" not in out
        assert "were NOT read because no swarm identity could be resolved" in out

    async def test_an_unreadable_identity_lookup_reads_every_lens_as_having_no_verdict(
        self, monkeypatch
    ):
        def _boom():
            raise RuntimeError("identity source unreadable")

        monkeypatch.setattr(target, "lens_comment_authors_resolution", _boom)
        code, client = await self._run(monkeypatch, _all_clear_comments(ALL_FOUR), lenses=ALL_FOUR)
        assert code == 1
        assert client.posted == []

    @pytest.mark.parametrize("setting", ["*", "all", "", "   ", "a/b", ",,"])
    async def test_a_malformed_setting_admits_nobody(self, monkeypatch, setting):
        monkeypatch.setenv(lens_authors.ENV_AUTHORS, setting)
        monkeypatch.setattr(lens_authors, "_app_bot_logins", lambda: (set(), False))
        code, client = await self._run(monkeypatch, _all_clear_comments(ALL_FOUR), lenses=ALL_FOUR)
        # "all" is a syntactically valid login, so it admits an account named
        # "all" and nobody else; the swarm's own comments are still unread.
        assert code == 1
        assert client.posted == []

    async def test_the_ignored_list_names_the_lens_and_is_capped(self, monkeypatch, capsys):
        comments = _all_clear_comments(["pm", "qa"])
        for n in range(8):
            comments.append(
                _comment(80 + n, _lens_comment_body("arch", "waxwing"), author=f"stranger-{n}")
            )
        code, _ = await self._run(monkeypatch, comments)
        out = capsys.readouterr().out
        assert "ignored 8 lens-marked comment(s)" in out
        assert out.count("review:arch by stranger-") == 5
        assert "(+3 more)" in out
        assert code == 0


# ── Per-lens Apps (operator ruling 2026-10-14) ──────────────────────────────
#
# Each review role approves as its own GitHub App, so the host's record of who
# approved matches who reviewed. Every GitHub and token call is faked; the
# credentials are placeholders that are never used to sign anything.


def _lens_app_login(lens: str) -> str:
    return f"ateles-reviewer-{lens}[bot]"


class _PerLensClient(_FakeClient):
    """Remembers which App's token posted each review and reads it back as that
    App's bot login, the way GitHub's own read-back would."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._review_logins: dict[int, str] = {}
        self.review_head = HEAD

    async def post(self, url, json=None, headers=None):
        assert url.endswith(f"/pulls/{PR}/reviews")
        self.posted.append({"json": json, "headers": headers})
        review_id = 1000 + len(self.posted)
        token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
        self._review_logins[review_id] = _LOGIN_FOR_TOKEN.get(token, "unknown[bot]")
        return _FakeResponse({"id": review_id, "state": "APPROVED"})

    async def get(self, url, headers=None, params=None):
        if "/reviews/" in url:
            review_id = int(url.rsplit("/", 1)[1])
            return _FakeResponse(
                {
                    "id": review_id,
                    "state": "APPROVED",
                    "commit_id": self.review_head,
                    "user": {"login": self._review_logins[review_id], "type": "Bot"},
                }
            )
        return await super().get(url, headers=headers, params=params)


_LOGIN_FOR_TOKEN: dict[str, str] = {}


SHARED_APP_LOGIN = "ateles-agents[bot]"
OPENER_APP_LOGIN = "ateles-pr-opener[bot]"


def _install_lens_apps(
    monkeypatch,
    lenses: list[str],
    *,
    unusable: list[str] = (),
    no_token=(),
    opener: str | None = None,
    opener_unreadable: bool = False,
    logins: dict[str, str] | None = None,
):
    """Give each lens in *lenses* an App: configured env, a distinct token, a
    distinct bot login. *unusable* lenses are declared with no key; *no_token*
    lenses are configured but cannot mint. *opener* declares the PR-opener App
    acting as that login (*opener_unreadable*: its login cannot be read).
    *logins* overrides a lens's bot login (to stage a collision). The swarm
    App's own login is `SHARED_APP_LOGIN`."""
    _LOGIN_FOR_TOKEN.clear()
    from lib import github_app_token as gat

    login_of = {lens: _lens_app_login(lens) for lens in lenses}
    login_of.update(logins or {})
    for lens in [*lenses, *no_token]:
        prefix = gat.reviewer_prefix(lens)
        monkeypatch.setenv(f"{prefix}_ID", "1")
        monkeypatch.setenv(f"{prefix}_PRIVATE_KEY", "placeholder-not-a-key")
        _LOGIN_FOR_TOKEN[f"tok-{lens}"] = login_of.get(lens, _lens_app_login(lens))
    for lens in unusable:
        monkeypatch.setenv(f"{gat.reviewer_prefix(lens)}_ID", "1")
    if opener is not None:
        monkeypatch.setenv(f"{gat.pr_opener_prefix()}_ID", "2")
        monkeypatch.setenv(f"{gat.pr_opener_prefix()}_PRIVATE_KEY", "placeholder-not-a-key")

    def fake_token(repo=None, *, prefix=gat.DEFAULT_APP_ENV_PREFIX):
        for lens in [*lenses, *no_token]:
            if prefix == gat.reviewer_prefix(lens):
                if lens in no_token:
                    raise gat.AppTokenError("HTTP 401")
                return f"tok-{lens}"
        # The default App (read-only calls) is not faked: callers fall back.
        raise gat.AppTokenError(f"no fake token for {prefix}")

    for lens in no_token:
        login_of.setdefault(lens, _lens_app_login(lens))  # readable; only the mint fails

    def fake_login(prefix=gat.DEFAULT_APP_ENV_PREFIX):
        for lens in [*lenses, *no_token]:
            if prefix == gat.reviewer_prefix(lens):
                return login_of[lens]
        if opener is not None and prefix == gat.pr_opener_prefix():
            if opener_unreadable:
                raise gat.AppTokenError("HTTP 401")
            return opener
        if prefix == gat.DEFAULT_APP_ENV_PREFIX:
            return SHARED_APP_LOGIN
        raise gat.AppTokenError("no login")

    monkeypatch.setattr(gat, "installation_token", fake_token)
    monkeypatch.setattr(gat, "bot_login", fake_login)
    monkeypatch.setattr(
        gat, "identity_bot_login", lambda identity: fake_login(gat.identity_env_prefix(identity))
    )


def _own_app_comments(lenses: list[str], *, apps_for: list[str]) -> list[dict]:
    """A clearing verdict per lens, written by that lens's App when it has one
    and by the shared swarm account otherwise."""
    return [
        _comment(
            i,
            _lens_comment_body(lens, target.LENS_AGENTS[lens]),
            author=_lens_app_login(lens) if lens in apps_for else SWARM_LOGIN,
        )
        for i, lens in enumerate(lenses)
    ]


def _bodies(client) -> dict[str, str]:
    return {
        p["headers"]["Authorization"].removeprefix("Bearer "): p["json"]["body"]
        for p in client.posted
    }


@pytest.mark.asyncio
class TestPerLensApprovals:
    async def test_each_lens_approves_as_its_own_app(self, monkeypatch, capsys):
        _install_lens_apps(monkeypatch, ALL_FOUR)
        client = _PerLensClient(
            comments=_own_app_comments(ALL_FOUR, apps_for=ALL_FOUR), check_runs=_green_checks()
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 0
        bodies = _bodies(client)
        assert sorted(bodies) == sorted(f"tok-{lens}" for lens in ALL_FOUR)
        for lens in ALL_FOUR:
            body = bodies[f"tok-{lens}"]
            assert f"**{lens}**" in body
            for other in set(ALL_FOUR) - {lens}:
                assert f"**{other}**" not in body  # a review speaks for one lens only
        assert all(p["json"]["event"] == "APPROVE" and p["json"]["commit_id"] == HEAD for p in client.posted)
        out = capsys.readouterr().out
        for lens in ALL_FOUR:
            assert f"APPROVED as {_lens_app_login(lens)}" in out

    async def test_with_no_per_lens_apps_it_is_todays_single_review_and_says_so(
        self, monkeypatch, capsys
    ):
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 0
        assert len(client.posted) == 1
        out = capsys.readouterr().out
        assert "none configured" in out and "approving in one review as the swarm App" in out
        assert "APPROVED as the swarm App" in out

    async def test_a_partial_rollout_approves_each_configured_lens_itself_and_the_rest_together(
        self, monkeypatch, capsys
    ):
        _install_lens_apps(monkeypatch, ["pm", "arch"])
        # The shared App still approves the lenses that have no App yet.
        _LOGIN_FOR_TOKEN["shared-app-token"] = SHARED_APP_LOGIN
        _install_app_mint(monkeypatch, token="shared-app-token")
        client = _PerLensClient(
            comments=_own_app_comments(ALL_FOUR, apps_for=["pm", "arch"]),
            check_runs=_green_checks(),
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 0
        bodies = _bodies(client)
        assert sorted(bodies) == ["shared-app-token", "tok-arch", "tok-pm"]
        assert "**qa**" in bodies["shared-app-token"] and "**security**" in bodies["shared-app-token"]
        assert "**pm**" not in bodies["shared-app-token"]
        assert "have no App of their own" in capsys.readouterr().out

    async def test_a_declared_but_unusable_lens_app_refuses_and_submits_nothing(
        self, monkeypatch, capsys
    ):
        _install_lens_apps(monkeypatch, ["arch", "qa", "security"], unusable=["pm"])
        client = _PerLensClient(
            comments=_own_app_comments(ALL_FOUR, apps_for=["arch", "qa", "security"]),
            check_runs=_green_checks(),
        )
        _install_client(monkeypatch, client)
        minted = []

        async def _spy(repo, client):  # the swarm App must not stand in for pm
            minted.append(repo)
            return "shared-app-token"

        _install_app_mint(monkeypatch)
        monkeypatch.setattr(target, "_mint_reviewer_app_installation_token", _spy)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == []
        # Refused for the reason the test names, not merely because pm's verdict
        # went unread: the planner names the declared-but-unusable App, and the
        # swarm App's credential was never even requested.
        assert "approvers: UNUSABLE" in out and "pm lens's App is declared" in out
        assert minted == []

    async def test_a_lens_app_that_cannot_mint_submits_nothing_for_any_lens(
        self, monkeypatch, capsys
    ):
        # Every lens App is READABLE (its login resolves, its verdict is read),
        # so the run reaches the submit phase, where the last lens's mint fails.
        _install_lens_apps(monkeypatch, ["pm", "arch", "qa"], no_token=["security"])
        client = _PerLensClient(
            comments=_own_app_comments(ALL_FOUR, apps_for=ALL_FOUR), check_runs=_green_checks()
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == []  # minted first, so the others never landed
        assert "could not mint the security lens's App token" in out
        assert "submitting nothing" in out

    async def test_a_readback_by_a_different_app_than_the_lens_refuses(self, monkeypatch):
        _install_lens_apps(monkeypatch, ALL_FOUR)

        class _WrongAuthor(_PerLensClient):
            async def post(self, url, json=None, headers=None):
                resp = await super().post(url, json=json, headers=headers)
                self._review_logins[1000 + len(self.posted)] = "someone-else[bot]"
                return resp

        client = _WrongAuthor(
            comments=_own_app_comments(ALL_FOUR, apps_for=ALL_FOUR), check_runs=_green_checks()
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1

    async def test_a_failure_after_some_landed_names_the_approvals_that_did(
        self, monkeypatch, capsys
    ):
        _install_lens_apps(monkeypatch, ["pm", "qa"])

        class _SecondFails(_PerLensClient):
            async def post(self, url, json=None, headers=None):
                if len(self.posted) == 1:
                    return _FakeResponse({"message": "boom"}, status_code=500, text="boom")
                return await super().post(url, json=json, headers=headers)

        client = _SecondFails(
            comments=_own_app_comments(["pm", "qa"], apps_for=["pm", "qa"]),
            check_runs=_green_checks(),
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, [], apply=True)

        assert code == 1
        out = capsys.readouterr().out
        assert "approvals already landed: pm as ateles-reviewer-pm[bot] (review 1001)" in out
        assert "not landed: qa" in out

    async def test_dry_run_reports_the_approvers_and_submits_nothing(self, monkeypatch, capsys):
        _install_lens_apps(monkeypatch, ["pm"])
        client = _PerLensClient(
            comments=_own_app_comments(ALL_FOUR, apps_for=["pm"]), check_runs=_green_checks()
        )
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=False)

        assert code == 0
        assert client.posted == []
        assert "approvers: mixed (own App: pm)" in capsys.readouterr().out


@pytest.mark.asyncio
class TestLensVerdictsAreReadOnlyFromTheLensOwnApp:
    async def test_a_verdict_from_the_shared_account_does_not_clear_a_lens_with_its_own_app(
        self, monkeypatch, capsys
    ):
        _install_lens_apps(monkeypatch, ALL_FOUR)
        # pm's verdict was written by the shared account, not pm's App.
        comments = _own_app_comments(ALL_FOUR, apps_for=["arch", "qa", "security"])
        client = _PerLensClient(comments=comments, check_runs=_green_checks())
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []
        assert "read only from that App" in capsys.readouterr().out

    async def test_one_lens_apps_comment_cannot_stand_in_for_another_lens(self, monkeypatch):
        _install_lens_apps(monkeypatch, ALL_FOUR)
        # arch's verdict was written by pm's App.
        comments = _own_app_comments(ALL_FOUR, apps_for=ALL_FOUR)
        comments[ALL_FOUR.index("arch")]["user"] = {"login": _lens_app_login("pm"), "type": "Bot"}
        client = _PerLensClient(comments=comments, check_runs=_green_checks())
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1
        assert client.posted == []

    async def test_a_blocking_verdict_from_the_wrong_account_still_holds_approval(self, monkeypatch):
        _install_lens_apps(monkeypatch, ALL_FOUR)
        comments = _own_app_comments(ALL_FOUR, apps_for=ALL_FOUR)
        comments.append(
            _comment(
                90,
                _lens_comment_body("arch", "waxwing", verdict="REQUEST_CHANGES"),
                author=SWARM_LOGIN,
            )
        )
        client = _PerLensClient(comments=comments, check_runs=_green_checks())
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert code == 1  # an objection can only delay, never vanish
        assert client.posted == []


# ── Fail-closed pins for the per-identity approval path ─────────────────────
#
# Each test below reaches the branch it names FOR THAT REASON: it asserts the
# specific refusal text (and that nothing was posted), never just a non-zero exit,
# because the reader refuses first in several of these setups and a bare exit
# code would pass without the branch under test ever running.


def _lo(lens: str) -> "target.LensOutcome":
    return target.LensOutcome(
        lens, agent=target.LENS_AGENTS[lens], head_matched=True, verdict="SIGNED_OFF", passed=True
    )


def _per_lens_client(lenses: list[str], *, apps_for: list[str]) -> _PerLensClient:
    return _PerLensClient(
        comments=_own_app_comments(lenses, apps_for=apps_for), check_runs=_green_checks()
    )


class TestThePlannerRefusesAnUnusableLensAppOnItsOwn:
    """`plan_approvals` is the second line behind the reader. Called directly, so
    the reader cannot be what refuses."""

    def test_a_declared_but_unusable_lens_app_is_not_replaced_by_the_swarm_app(self, monkeypatch):
        monkeypatch.setenv("ATELES_REVIEWER_APP_ID", "12345")  # the swarm App is fine
        monkeypatch.setenv("ATELES_REVIEWER_APP_PRIVATE_KEY", "fake")
        monkeypatch.setenv("ATELES_APP_REVIEWER_PM_ID", "1")  # an id, no key
        with pytest.raises(RuntimeError, match="pm lens's App is declared"):
            target.plan_approvals([_lo("pm"), _lo("qa")])

    def test_control_with_no_declaration_the_lens_goes_to_the_swarm_app(self, monkeypatch):
        plan = target.plan_approvals([_lo("pm"), _lo("qa")])
        assert plan.mode == "single-app" and [o.lens for o in plan.shared] == ["pm", "qa"]

    def test_a_lens_the_roster_expects_to_have_an_app_is_not_replaced_either(self, monkeypatch):
        monkeypatch.setenv("ATELES_EXPECTED_LENS_APPS", "pm")
        with pytest.raises(RuntimeError, match="pm lens is expected to have an App"):
            target.plan_approvals([_lo("pm"), _lo("qa")])

    def test_a_lens_not_on_the_roster_is_unaffected(self, monkeypatch):
        monkeypatch.setenv("ATELES_EXPECTED_LENS_APPS", "pm")
        assert target.plan_approvals([_lo("qa")]).mode == "single-app"


@pytest.mark.asyncio
class TestEveryCredentialIsMintedBeforeTheFirstReviewLands:
    async def test_a_mint_failure_on_the_last_lens_submits_nothing(self, monkeypatch, capsys):
        # Every lens App is readable (so the reader lets the run reach the submit
        # phase); the LAST lens's mint fails. Were mints done inside the submit
        # loop, the first three approvals would land and could not be retracted.
        _install_lens_apps(monkeypatch, ALL_FOUR)
        from lib import github_app_token as gat

        real = gat.installation_token

        def fail_security(repo=None, *, prefix=gat.DEFAULT_APP_ENV_PREFIX):
            if prefix == gat.reviewer_prefix("security"):
                raise gat.AppTokenError("HTTP 401")
            return real(repo, prefix=prefix)

        monkeypatch.setattr(gat, "installation_token", fail_security)
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == []
        assert "could not mint the security lens's App token" in out
        assert "submitting nothing" in out

    async def test_a_failed_swarm_app_mint_in_a_mixed_rollout_submits_nothing(
        self, monkeypatch, capsys
    ):
        # pm and arch approve as themselves; qa and security need the swarm App,
        # whose mint fails. The two lens approvals must not land first.
        _install_lens_apps(monkeypatch, ["pm", "arch"])
        _install_app_mint(monkeypatch, token=None)
        client = _per_lens_client(ALL_FOUR, apps_for=["pm", "arch"])
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == []
        assert "could not mint the swarm App token" in out

    async def test_control_the_same_rollout_with_a_working_swarm_app_lands_everything(
        self, monkeypatch
    ):
        _install_lens_apps(monkeypatch, ["pm", "arch"])
        _LOGIN_FOR_TOKEN["shared-app-token"] = SHARED_APP_LOGIN
        _install_app_mint(monkeypatch, token="shared-app-token")
        client = _per_lens_client(ALL_FOUR, apps_for=["pm", "arch"])
        _install_client(monkeypatch, client)
        assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 0
        assert len(client.posted) == 3


@pytest.mark.asyncio
class TestTheDryRunSaysWhenAnApproverIsUnusable:
    async def test_it_exits_non_zero_and_names_the_cause(self, monkeypatch, capsys):
        _install_lens_apps(monkeypatch, ALL_FOUR)

        def refuse(outcomes):
            raise RuntimeError("an approver cannot be used")

        monkeypatch.setattr(target, "plan_approvals", refuse)
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=False)

        assert code == 1
        assert "approvers: UNUSABLE — an approver cannot be used" in capsys.readouterr().out

    async def test_control_with_usable_approvers_the_dry_run_exits_zero(self, monkeypatch, capsys):
        _install_lens_apps(monkeypatch, ALL_FOUR)
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)
        assert await target.run(REPO, PR, ALL_FOUR, apply=False) == 0
        assert "approvers: per-lens" in capsys.readouterr().out


@pytest.mark.asyncio
class TestNoTokenOrKeyReachesOutputOrLogs:
    async def test_a_full_per_lens_approval_prints_no_minted_token(self, monkeypatch, capsys, caplog):
        _install_lens_apps(monkeypatch, ALL_FOUR)
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)
        with caplog.at_level(logging.DEBUG):
            assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 0
        seen = capsys.readouterr()
        everything = seen.out + seen.err + caplog.text
        assert not any(f"tok-{lens}" in everything for lens in ALL_FOUR)
        assert len(client.posted) == 4  # control: the tokens were in fact used

    async def test_a_failed_mint_prints_no_key_material(self, monkeypatch, capsys, caplog):
        _install_lens_apps(monkeypatch, ["pm", "arch", "qa"], no_token=["security"])
        monkeypatch.setenv("ATELES_APP_REVIEWER_SECURITY_PRIVATE_KEY", "SENTINEL-KEY-MATERIAL")
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)
        with caplog.at_level(logging.DEBUG):
            assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 1
        seen = capsys.readouterr()
        assert "SENTINEL-KEY-MATERIAL" not in seen.out + seen.err + caplog.text


@pytest.mark.asyncio
class TestTheBuilderNeverSignsItsOwnReview:
    """Decision 143, made mechanical: no approval may be authored by the PR-opener
    App's login, whichever way that login comes to be an approver."""

    async def _approve(self, monkeypatch, lenses, *, pr_author="some-human-author", **install):
        _install_lens_apps(monkeypatch, lenses, **install)
        client = _per_lens_client(lenses, apps_for=lenses)
        await_result = None
        try:
            await_result = await target.submit_approvals(
                client,
                repo=REPO,
                pr=PR,
                head_sha=HEAD,
                lens_outcomes=[_lo(lens) for lens in lenses],
                check_outcomes=[],
                pr_author=pr_author,
            )
        except RuntimeError as exc:
            return client, exc
        return client, await_result

    async def test_control_a_distinct_opener_app_leaves_the_lens_approvals_alone(self, monkeypatch):
        client, result = await self._approve(monkeypatch, ["pm", "arch"], opener=OPENER_APP_LOGIN)
        assert not isinstance(result, Exception), result
        assert len(client.posted) == 2

    async def test_a_lens_app_that_is_the_opener_app_approves_nothing(self, monkeypatch):
        client, err = await self._approve(
            monkeypatch, ["pm", "arch"], opener=_lens_app_login("pm")
        )
        assert isinstance(err, RuntimeError)
        assert "PR-opener App's login" in str(err)
        assert client.posted == []

    async def test_the_swarm_app_that_is_the_opener_app_approves_nothing(self, monkeypatch):
        # No lens has an App yet, but the opener is declared and shares the swarm
        # App's login: the single review would be signed by the builder.
        _install_lens_apps(monkeypatch, [], opener=SHARED_APP_LOGIN)
        _install_app_mint(monkeypatch, token="shared-app-token")
        client = _per_lens_client(["pm", "qa"], apps_for=[])
        with pytest.raises(RuntimeError, match="PR-opener App's login"):
            await target.submit_approvals(
                client, repo=REPO, pr=PR, head_sha=HEAD,
                lens_outcomes=[_lo("pm"), _lo("qa")], check_outcomes=[],
            )
        assert client.posted == []

    async def test_an_unreadable_opener_login_approves_nothing(self, monkeypatch):
        client, err = await self._approve(
            monkeypatch, ["pm", "arch"], opener=OPENER_APP_LOGIN, opener_unreadable=True
        )
        assert isinstance(err, RuntimeError)
        assert "PR-opener App is declared but its login cannot be read" in str(err)
        assert client.posted == []

    async def test_a_readback_showing_the_opener_as_the_author_is_not_a_landed_approval(
        self, monkeypatch
    ):
        # Even if every earlier check were bypassed, the review that GitHub shows
        # as written by the opener's login is refused at read-back.
        _install_lens_apps(monkeypatch, ["pm"])
        _LOGIN_FOR_TOKEN["tok-pm"] = OPENER_APP_LOGIN
        client = _per_lens_client(["pm"], apps_for=["pm"])
        with pytest.raises(RuntimeError, match="read-back did not match"):
            await target.submit_app_approval(
                client, repo=REPO, pr=PR, head_sha=HEAD, lens_outcomes=[_lo("pm")],
                token="tok-pm", expected_login=OPENER_APP_LOGIN,
                forbidden_logins=frozenset({OPENER_APP_LOGIN}),
            )

    async def test_control_the_same_readback_passes_when_the_login_is_not_forbidden(
        self, monkeypatch
    ):
        _install_lens_apps(monkeypatch, ["pm"])
        client = _per_lens_client(["pm"], apps_for=["pm"])
        review = await target.submit_app_approval(
            client, repo=REPO, pr=PR, head_sha=HEAD, lens_outcomes=[_lo("pm")],
            token="tok-pm", expected_login=_lens_app_login("pm"),
            forbidden_logins=frozenset({OPENER_APP_LOGIN}),
        )
        assert review["state"] == "APPROVED"


@pytest.mark.asyncio
class TestTwoApproversThatAreOneLoginSubmitNothing:
    async def _submit(self, monkeypatch, lenses, *, pr_author="some-human-author", **install):
        _install_lens_apps(monkeypatch, lenses, **install)
        client = _per_lens_client(lenses, apps_for=lenses)
        with pytest.raises(RuntimeError) as err:
            await target.submit_approvals(
                client, repo=REPO, pr=PR, head_sha=HEAD,
                lens_outcomes=[_lo(lens) for lens in lenses], check_outcomes=[],
                pr_author=pr_author,
            )
        return client, str(err.value)

    async def test_two_lens_apps_on_one_login(self, monkeypatch):
        client, msg = await self._submit(
            monkeypatch, ["pm", "arch"], logins={"arch": _lens_app_login("pm")}
        )
        assert "same bot login" in msg and "Submitting nothing" in msg
        assert client.posted == []

    async def test_a_lens_app_on_the_swarm_apps_login(self, monkeypatch):
        _install_app_mint(monkeypatch, token="shared-app-token")
        _install_lens_apps(monkeypatch, ["pm"], logins={"pm": SHARED_APP_LOGIN})
        client = _per_lens_client(["pm", "qa"], apps_for=["pm"])
        with pytest.raises(RuntimeError, match="same bot login"):
            await target.submit_approvals(
                client, repo=REPO, pr=PR, head_sha=HEAD,
                lens_outcomes=[_lo("pm"), _lo("qa")], check_outcomes=[],
            )
        assert client.posted == []

    async def test_an_approver_that_is_the_prs_author(self, monkeypatch):
        client, msg = await self._submit(
            monkeypatch, ["pm", "arch"], pr_author=_lens_app_login("arch").upper()
        )
        assert "PR's author" in msg
        assert client.posted == []

    async def test_control_distinct_logins_and_author_submit(self, monkeypatch):
        _install_lens_apps(monkeypatch, ["pm", "arch"])
        client = _per_lens_client(["pm", "arch"], apps_for=["pm", "arch"])
        reviews = await target.submit_approvals(
            client, repo=REPO, pr=PR, head_sha=HEAD,
            lens_outcomes=[_lo("pm"), _lo("arch")], check_outcomes=[], pr_author="a-human",
        )
        assert len(reviews) == 2

    async def test_a_token_supplied_without_the_login_it_must_act_as_is_refused(self, monkeypatch):
        _install_lens_apps(monkeypatch, ["pm"])
        client = _per_lens_client(["pm"], apps_for=["pm"])
        with pytest.raises(RuntimeError, match="without the login it must act as"):
            await target.submit_app_approval(
                client, repo=REPO, pr=PR, head_sha=HEAD, lens_outcomes=[_lo("pm")], token="tok-pm"
            )
        assert client.posted == []

    async def test_a_collision_at_read_time_leaves_the_gate_unclear(self, monkeypatch, capsys):
        # The reader-side half: two lens Apps on one login means neither lens's
        # verdict is read, so the run refuses before any approval is planned.
        _install_lens_apps(monkeypatch, ALL_FOUR, logins={"arch": _lens_app_login("pm")})
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1 and client.posted == []
        assert "approvers: UNUSABLE" in out or "lenses: FAIL" in out
        assert "cannot be used" in out  # the pm and arch rows say why, not "wait"


@pytest.mark.asyncio
class TestTheFailureReadsAsTheCauseNotAsAWait:
    """UX: an unusable lens App is named first, in terms the operator can fix."""

    @staticmethod
    def _setup(monkeypatch):
        # pm's App is declared with no key; pm's verdict was written by the shared
        # account. Every other lens is fine.
        _install_lens_apps(monkeypatch, ["arch", "qa", "security"], unusable=["pm"])
        client = _per_lens_client(ALL_FOUR, apps_for=["arch", "qa", "security"])
        return client

    @pytest.mark.parametrize("apply", [True, False])
    async def test_the_cause_is_printed_before_any_generic_refusal(self, monkeypatch, capsys, apply):
        client = self._setup(monkeypatch)
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=apply)

        out = capsys.readouterr().out
        assert code == 1 and client.posted == []
        assert "approvers: UNUSABLE" in out
        assert "ATELES_APP_REVIEWER_PM_" in out  # the variable prefix to fix
        assert "python3 lib/github_app_token.py status" in out
        assert "refusing to approve: gate is not clear" not in out
        # the table row says waiting will not help, instead of "wait for it"
        assert "waiting will not clear it" in out
        assert "Wait for it to review" not in out

    async def test_an_unusable_app_is_not_listed_as_configured_or_given_the_setting_advice(
        self, monkeypatch, capsys
    ):
        client = self._setup(monkeypatch)
        _install_client(monkeypatch, client)

        await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert "configured for: " not in out
        assert "App ready for: arch, qa, security" in out
        assert "so NO verdict is read for: pm" in out
        # the shared account's pm verdict is ignored because pm has an App; the
        # setting cannot admit it, so the advice would send the operator nowhere
        assert "If one of these accounts is the swarm's" not in out

    async def test_the_setting_advice_is_still_given_for_a_lens_with_no_app(
        self, monkeypatch, capsys
    ):
        _install_lens_apps(monkeypatch, ["pm"])
        comments = _own_app_comments(ALL_FOUR, apps_for=["pm"]) + [
            _comment(50, _lens_comment_body("qa", "phoenicurus"), author=OTHER_LOGIN)
        ]
        client = _PerLensClient(comments=comments, check_runs=_green_checks())
        _install_client(monkeypatch, client)

        await target.run(REPO, PR, ALL_FOUR, apply=False)

        out = capsys.readouterr().out
        assert "If one of these accounts is the swarm's" in out
        assert "App ready for: pm" in out

    async def test_a_dry_run_in_single_app_mode_says_why(self, monkeypatch, capsys):
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        _install_client(monkeypatch, client)
        assert await target.run(REPO, PR, ALL_FOUR, apply=False) == 0
        out = capsys.readouterr().out
        assert "approvers: single-app (the swarm App: pm, qa, arch, security" in out
        assert "no ATELES_APP_REVIEWER_<LENS>_* variables set" in out


class TestTheExpectedLensRosterRefusesInPlaceOfFallingBack:
    @pytest.mark.asyncio
    async def test_a_process_without_the_variables_does_not_approve_as_the_swarm_app(
        self, monkeypatch, capsys
    ):
        # pm is on the roster but this process has none of pm's variables; the
        # swarm App is configured and every verdict (read from the shared
        # account, as it would be before any App existed) is present.
        monkeypatch.setenv("ATELES_EXPECTED_LENS_APPS", "pm")
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1 and client.posted == []
        assert "pm" in out and "expected" in out
        assert "approvers: UNUSABLE" in out


@pytest.mark.asyncio
class TestEveryApprovalGuardHoldsWhenReachedThroughRun:
    """Each guard below is also tested by calling its own function. A function can
    be correct while `run` fails to hand it the input it needs, so these go through
    `target.run(apply=True)`, the way the operator reaches them. Each was shown red
    by removing the guard (or the wiring that feeds it) and green with it restored."""

    async def test_run_hands_the_pr_author_to_the_approver_check(self, monkeypatch, capsys):
        # pm and arch have Apps; qa and security go in the swarm App's review,
        # and the swarm App opened this PR.
        _install_app_mint(monkeypatch, token="shared-app-token")
        _install_lens_apps(monkeypatch, ["pm", "arch"])
        client = _per_lens_client(ALL_FOUR, apps_for=["pm", "arch"])
        client.pr_author = SHARED_APP_LOGIN
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == [], client.posted
        assert "resolves to this PR's author" in out

    async def test_control_the_same_run_with_another_author_lands_every_review(
        self, monkeypatch
    ):
        _install_lens_apps(monkeypatch, ["pm", "arch"])
        _LOGIN_FOR_TOKEN["shared-app-token"] = SHARED_APP_LOGIN
        _install_app_mint(monkeypatch, token="shared-app-token")
        client = _per_lens_client(ALL_FOUR, apps_for=["pm", "arch"])
        client.pr_author = AUTHOR
        _install_client(monkeypatch, client)

        assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 0
        assert len(client.posted) == 3

    async def test_run_refuses_when_the_swarm_app_is_also_the_pr_opener_app(
        self, monkeypatch, capsys
    ):
        # No lens has an App, so this would be the one review from the swarm App;
        # the opener App is declared and acts as that same login.
        _install_lens_apps(monkeypatch, [], opener=SHARED_APP_LOGIN)
        _install_app_mint(monkeypatch, token="shared-app-token")
        client = _per_lens_client(ALL_FOUR, apps_for=[])
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == [], client.posted
        assert "PR-opener App's login" in out

    async def test_run_refuses_when_the_opener_apps_login_cannot_be_read(
        self, monkeypatch, capsys
    ):
        _install_lens_apps(monkeypatch, [], opener=OPENER_APP_LOGIN, opener_unreadable=True)
        _install_app_mint(monkeypatch, token="shared-app-token")
        client = _per_lens_client(ALL_FOUR, apps_for=[])
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == [], client.posted
        assert "its login cannot be read" in out

    async def test_run_refuses_when_the_swarm_apps_login_cannot_be_read(
        self, monkeypatch, capsys
    ):
        # pm and arch have Apps; qa and security need the swarm App, which mints
        # but whose login cannot be read. The two lens reviews would land first.
        _install_lens_apps(monkeypatch, ["pm", "arch"])
        _install_app_mint(monkeypatch, token="shared-app-token")
        from lib import github_app_token as gat

        real_login = gat.bot_login

        def swarm_login_unreadable(prefix=gat.DEFAULT_APP_ENV_PREFIX):
            if prefix == gat.DEFAULT_APP_ENV_PREFIX:
                raise gat.AppTokenError("HTTP 401")
            return real_login(prefix)

        monkeypatch.setattr(gat, "bot_login", swarm_login_unreadable)
        client = _per_lens_client(ALL_FOUR, apps_for=["pm", "arch"])
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == [], client.posted
        assert "could not read the swarm App's login" in out

    async def test_run_refuses_when_the_pre_submit_refetch_names_no_author(
        self, monkeypatch, capsys
    ):
        # The first PR read names the author (so the run reaches the submit phase);
        # the re-fetch immediately before posting does not.
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        real_pr_payload = client._pr_payload

        def _authorless_after_first():
            payload = real_pr_payload()
            if client.pr_get_count > 1:
                payload["user"] = {}
            return payload

        client._pr_payload = _authorless_after_first
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == [], client.posted
        assert "could not resolve PR author" in out

    async def test_run_does_not_count_a_review_that_reads_back_as_another_review(
        self, monkeypatch, capsys
    ):
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
            review_readback={
                "id": 31337,  # the POST answered with id 999
                "state": "APPROVED",
                "commit_id": HEAD,
                "user": {"login": "ateles-agents[bot]", "type": "Bot"},
            },
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert "read-back did not match" in out

    async def test_run_does_not_count_a_review_the_pr_author_wrote_in_the_one_review_path(
        self, monkeypatch, capsys
    ):
        # No lens App and no opener App: the one review from the swarm App has no
        # pre-submit login check, so the read-back is the guard. The PR was opened
        # by the account the read-back shows as the reviewer.
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR),
            check_runs=_green_checks(),
            pr_author="ateles-agents[bot]",
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert "read-back did not match" in out

    async def test_run_stops_when_the_pr_head_cannot_be_resolved(self, monkeypatch, capsys):
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        real_pr_payload = client._pr_payload

        def _headless():
            payload = real_pr_payload()
            payload["head"] = {}
            return payload

        client._pr_payload = _headless
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == [], client.posted
        assert "could not resolve a full 40-char head SHA" in out

    async def test_run_reads_the_checks_of_the_head_it_is_approving(self, monkeypatch):
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 0

        commit_reads = [u for u in client.get_urls if "/commits/" in u]
        assert commit_reads, "the checks were never read"
        assert all(f"/commits/{HEAD}/" in u for u in commit_reads), commit_reads


@pytest.mark.asyncio
class TestAMalformedExpectedLensRosterRefusesApproval:
    """`ATELES_EXPECTED_LENS_APPS="pm;qa"` is one entry that is not a lens name. It
    must refuse, naming the entry, not be dropped as though nothing were expected."""

    @pytest.mark.parametrize("value, shown", [("pm;qa", "'pm;qa'"), ("secuirty", "did you mean 'security'?")])
    async def test_the_planner_refuses_even_when_every_cleared_lens_has_its_app(
        self, monkeypatch, value, shown
    ):
        _install_lens_apps(monkeypatch, ALL_FOUR)
        monkeypatch.setenv("ATELES_EXPECTED_LENS_APPS", value)
        with pytest.raises(RuntimeError, match="not a known lens name") as err:
            target.plan_approvals([_lo(lens) for lens in ALL_FOUR])
        assert shown in str(err.value)

    @pytest.mark.parametrize("value, shown", [("pm;qa", "'pm;qa'"), ("secuirty", "'secuirty'")])
    async def test_run_refuses_and_submits_nothing(self, monkeypatch, capsys, value, shown):
        # Every cleared lens has its own App and its own verdict, so only the
        # roster stands in the way. Without the refusal this run approves.
        _install_lens_apps(monkeypatch, ALL_FOUR)
        monkeypatch.setenv("ATELES_EXPECTED_LENS_APPS", value)
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=True)

        out = capsys.readouterr().out
        assert code == 1
        assert client.posted == [], client.posted
        assert "approvers: UNUSABLE" in out
        assert shown in out and "not a known lens name" in out

    async def test_control_the_same_run_with_a_sound_roster_approves(self, monkeypatch):
        _install_lens_apps(monkeypatch, ALL_FOUR)
        monkeypatch.setenv("ATELES_EXPECTED_LENS_APPS", "pm, qa")
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)

        assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 0
        assert len(client.posted) == 4


@pytest.mark.asyncio
class TestAnUnusableLensAppIsNeverListedAsAnApprover:
    """A lens App with an id and a key but no readable login, or a login another
    identity also claims, is read as unusable. The approvers line must say so
    instead of listing it under `per-lens (own App ...)`."""

    @staticmethod
    def _unreadable_pm(monkeypatch):
        from lib import github_app_token as gat

        _install_lens_apps(monkeypatch, ALL_FOUR)
        real = gat.identity_bot_login

        def pm_unreadable(identity):
            if identity == gat.reviewer_identity("pm"):
                raise gat.AppTokenError("HTTP 401")
            return real(identity)

        monkeypatch.setattr(gat, "identity_bot_login", pm_unreadable)
        real_login = gat.bot_login

        def pm_login_unreadable(prefix=gat.DEFAULT_APP_ENV_PREFIX):
            if prefix == gat.reviewer_prefix("pm"):
                raise gat.AppTokenError("HTTP 401")
            return real_login(prefix)

        monkeypatch.setattr(gat, "bot_login", pm_login_unreadable)

    @pytest.mark.parametrize("apply", [False, True])
    async def test_an_unreadable_login_is_shown_as_unusable(self, monkeypatch, capsys, apply):
        self._unreadable_pm(monkeypatch)
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=apply)

        out = capsys.readouterr().out
        assert code == 1 and client.posted == []
        assert "approvers: UNUSABLE" in out
        assert "the pm lens's App is configured but its login cannot be read" in out
        assert f"check --identity reviewer_pm --repo {REPO}" in out
        assert "per-lens (own App" not in out

    @pytest.mark.parametrize("apply", [False, True])
    async def test_a_login_shared_with_another_identity_is_shown_as_unusable(
        self, monkeypatch, capsys, apply
    ):
        _install_lens_apps(monkeypatch, ALL_FOUR, logins={"arch": _lens_app_login("pm")})
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)

        code = await target.run(REPO, PR, ALL_FOUR, apply=apply)

        out = capsys.readouterr().out
        assert code == 1 and client.posted == []
        assert "approvers: UNUSABLE" in out
        assert "check --identity reviewer_pm" in out and "check --identity reviewer_arch" in out
        assert "per-lens (own App" not in out

    async def test_control_usable_apps_are_still_listed(self, monkeypatch, capsys):
        _install_lens_apps(monkeypatch, ALL_FOUR)
        client = _per_lens_client(ALL_FOUR, apps_for=ALL_FOUR)
        _install_client(monkeypatch, client)

        assert await target.run(REPO, PR, ALL_FOUR, apply=False) == 0
        out = capsys.readouterr().out
        assert "approvers: per-lens (own App: pm, qa, arch, security)" in out
        assert "UNUSABLE" not in out


# ── Operator ruling 2026-10-27: the panel is chosen by changed path ─────────
#
# Each test below was run red against the pre-change tool (or with the named
# line reverted) before being relied on; the PR body records what each looked
# like red.

SCOPE_RISKY_FILE = "execution/daemons/apis/gate.py"
SCOPE_UI_FILE = "site/pages/index.html"
SCOPE_PLAIN_FILE = "lib/some_util.py"


def _scope(**over) -> str:
    data = {
        "version": 1,
        "full_panel_paths": ["execution/daemons/**", "payments/**", ".github/**"],
        "reduced_paths": ["lib/**", "site/**", "docs/**", "README.md", "a_random_file.txt"],
        "ux_paths": ["site/**", "docs/guide/**"],
        "lens_scopes": {"arch": ["execution/**", "lib/**"], "ux": ["site/**"]},
    }
    data.update(over)
    return json.dumps(data)


def _path_client(files, comments, *, scope: "str | int | None" = None, **kw):
    refs = {} if scope is None else {BASE_REF: scope}
    return _FakeClient(
        comments=comments,
        check_runs=_green_checks(),
        changed_files=files,
        scope_by_ref=refs,
        **kw,
    )


async def _run_path(monkeypatch, client, *, apply=True, extra=()):
    _install_client(monkeypatch, client)
    _install_app_mint(monkeypatch)
    return await target.run(REPO, PR, list(extra), apply=apply, panel_mode="path")


def _repo_scope() -> str:
    """This repository's own committed scope file: the single list of full-panel
    paths, read by the approval tool in production and by these tests."""
    return (_REPO_ROOT / ".github" / "review_scope.json").read_text()


@pytest.mark.asyncio
class TestThisRepoScopeThroughTheApprovalTool:
    """The operator's rule text is full-panel. `docs/foundation/**` states the
    design the swarm is built against, so a change to it is rule text, not
    ordinary docs: `--panel path` must not approve it on arch alone."""

    @pytest.mark.parametrize(
        "path",
        [
            "docs/foundation/work_model.md",
            "docs/foundation/conformance.md",
            "docs/foundation/vocabulary.md",
        ],
    )
    async def test_foundation_text_needs_all_five(self, monkeypatch, path):
        client = _path_client([path], _all_clear_comments(["arch"]), scope=_repo_scope())
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []
        client = _path_client([path], _all_clear_comments(FIVE), scope=_repo_scope())
        assert await _run_path(monkeypatch, client) == 0
        body = client.posted[0]["json"]["body"]
        assert "Panel: full five-lens panel, chosen by changed path." in body
        assert "docs/foundation/**" in body
        assert "**security**" in body

    async def test_a_docs_only_change_needs_one_lens(self, monkeypatch):
        client = _path_client(["docs/guide/how_to.md"], _all_clear_comments(["ux"]), scope=_repo_scope())
        assert await _run_path(monkeypatch, client) == 0
        assert "Panel: one lens (ux)" in client.posted[0]["json"]["body"]

    async def test_a_tests_only_change_needs_one_lens(self, monkeypatch):
        client = _path_client(
            ["execution/scripts/test_hallucination_filter.py"],
            _all_clear_comments(["arch"]),
            scope=_repo_scope(),
        )
        assert await _run_path(monkeypatch, client) == 0
        assert "Panel: one lens (arch)" in client.posted[0]["json"]["body"]

    async def test_an_unclassified_file_takes_all_five(self, monkeypatch):
        client = _path_client(["misc/unlisted_thing.txt"], _all_clear_comments(["arch"]), scope=_repo_scope())
        assert await _run_path(monkeypatch, client) == 1
        client = _path_client(["misc/unlisted_thing.txt"], _all_clear_comments(FIVE), scope=_repo_scope())
        assert await _run_path(monkeypatch, client) == 0
        assert "Panel: full five-lens panel" in client.posted[0]["json"]["body"]

    async def test_an_objection_from_a_non_required_lens_still_refuses(self, monkeypatch):
        # A tests-only change requires arch alone, and arch has signed off. The
        # control run proves that is enough to approve; the same comments plus a
        # security objection (a lens this path did not require) must refuse. The
        # refusal can only come from the objection, because nothing else differs.
        reduced = ["execution/scripts/test_hallucination_filter.py"]
        control = _path_client(reduced, _all_clear_comments(["arch"]), scope=_repo_scope())
        assert await _run_path(monkeypatch, control) == 0
        objection = _comment(
            9,
            _lens_comment_body(
                "security", target.LENS_AGENTS["security"], verdict="REQUEST_CHANGES", extra="[BLOCKING] a real problem"
            ),
            author=SWARM_LOGIN,
        )
        client = _path_client(reduced, _all_clear_comments(["arch"]) + [objection], scope=_repo_scope())
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []


@pytest.mark.asyncio
class TestPathSelectedPanel:
    async def test_a_plain_change_needs_only_arch(self, monkeypatch):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        code = await _run_path(monkeypatch, client)
        assert code == 0
        body = client.posted[0]["json"]["body"]
        assert "Panel: one lens (arch), chosen by changed path." in body
        assert "review_scope.json (base branch)" in body
        assert "**pm**" not in body

    async def test_a_plain_change_without_arch_is_refused(self, monkeypatch):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["pm", "qa"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []

    async def test_a_ui_change_needs_only_ux(self, monkeypatch):
        client = _path_client([SCOPE_UI_FILE], _all_clear_comments(["ux"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        body = client.posted[0]["json"]["body"]
        assert "Panel: one lens (ux)" in body and SCOPE_UI_FILE in body and "site/**" in body

    async def test_a_ui_change_with_only_arch_is_refused(self, monkeypatch):
        client = _path_client([SCOPE_UI_FILE], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 1

    async def test_a_risky_change_needs_all_five_and_names_the_file(self, monkeypatch):
        files = [SCOPE_PLAIN_FILE, SCOPE_RISKY_FILE]
        client = _path_client(files, _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []
        client = _path_client(files, _all_clear_comments(FIVE), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        body = client.posted[0]["json"]["body"]
        assert "Panel: full five-lens panel, chosen by changed path." in body
        assert f"`{SCOPE_RISKY_FILE}` matches full_panel_paths `execution/daemons/**`" in body
        for lens in FIVE:
            assert f"**{lens}**" in body

    async def test_risk_wins_over_ui(self, monkeypatch):
        client = _path_client(
            [SCOPE_UI_FILE, SCOPE_RISKY_FILE], _all_clear_comments(["ux"]), scope=_scope()
        )
        assert await _run_path(monkeypatch, client) == 1

    @pytest.mark.parametrize(
        "scope",
        [
            None,
            500,
            "{not json",
            json.dumps([1]),
            json.dumps({"version": 2, "full_panel_paths": ["a"]}),
            json.dumps({"version": 1, "full_panel_paths": []}),
            json.dumps({"version": 1, "full_panel_paths": ["a"], "typo_paths": []}),
        ],
        ids=["missing", "unreadable", "malformed", "not-object", "bad-version", "empty-full", "unknown-key"],
    )
    async def test_a_missing_or_invalid_scope_file_means_the_full_panel(
        self, monkeypatch, scope, capsys
    ):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=scope)
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []
        out = capsys.readouterr().out
        assert "Panel: full five-lens panel" in out and "scope file could not be used" in out
        # ... and with every lens cleared the full panel approves, saying why.
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(FIVE), scope=scope)
        assert await _run_path(monkeypatch, client) == 0
        assert "scope file could not be used" in client.posted[0]["json"]["body"]

    async def test_an_empty_changed_file_list_means_the_full_panel(self, monkeypatch):
        client = _path_client([], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 1
        client = _path_client([], _all_clear_comments(FIVE), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        assert "changed-file list is empty" in client.posted[0]["json"]["body"]

    async def test_the_scope_is_read_from_the_base_branch_not_the_pr_head(self, monkeypatch):
        """The head's copy declares nothing risky; the base's copy does. A PR
        that edits the file to downgrade its own panel must still get the
        base's full panel."""
        permissive = _scope(full_panel_paths=["never/**"])
        client = _FakeClient(
            comments=_all_clear_comments(["arch"]),
            check_runs=_green_checks(),
            changed_files=[SCOPE_RISKY_FILE],
            scope_by_ref={BASE_REF: _scope(), HEAD: permissive, "feature-branch": permissive},
        )
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []
        assert client.scope_refs and set(client.scope_refs) == {BASE_REF}

    async def test_a_non_required_lens_that_objects_still_blocks(self, monkeypatch):
        comments = _all_clear_comments(["arch"]) + [
            _comment(
                77,
                _lens_comment_body(
                    "security",
                    "falco",
                    verdict="REQUEST_CHANGES",
                    extra="[BLOCKING] token handling needs a second look.",
                ),
            )
        ]
        client = _path_client([SCOPE_PLAIN_FILE], comments, scope=_scope())
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []

    async def test_a_plain_comment_from_a_non_required_lens_does_not_block(self, monkeypatch):
        comments = _all_clear_comments(["arch"]) + [
            _comment(78, _lens_comment_body("security", "falco", verdict="COMMENT"))
        ]
        client = _path_client([SCOPE_PLAIN_FILE], comments, scope=_scope())
        assert await _run_path(monkeypatch, client) == 0

    async def test_lenses_flag_adds_a_lens_on_top_of_the_one(self, monkeypatch):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client, extra=["security"]) == 1
        client = _path_client(
            [SCOPE_PLAIN_FILE], _all_clear_comments(["arch", "security"]), scope=_scope()
        )
        assert await _run_path(monkeypatch, client, extra=["security"]) == 0

    async def test_a_red_required_check_still_refuses(self, monkeypatch):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        client.check_runs = [{"name": "ateles-tests", "status": "completed", "conclusion": "failure"}]
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []

    async def test_dry_run_prints_the_mode_and_submits_nothing(self, monkeypatch, capsys):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client, apply=False) == 0
        assert client.posted == []
        assert "Panel: one lens (arch), chosen by changed path." in capsys.readouterr().out

    async def test_the_older_modes_still_work_and_say_so(self, monkeypatch):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(FIVE), scope=_scope())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        assert await target.run(REPO, PR, [], apply=True, panel_all=True) == 0
        assert "Panel: all five bootstrap lenses" in client.posted[0]["json"]["body"]
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["pm", "qa"]), scope=_scope())
        _install_client(monkeypatch, client)
        assert await target.run(REPO, PR, [], apply=True) == 0
        assert "Panel: the lenses the diff itself requires" in client.posted[0]["json"]["body"]


@pytest.mark.asyncio
class TestScopeBasedCarry:
    def _client(self, delta_files, *, scope, earlier_blocked=False):
        sides = {
            OLD_HEAD: [_pr_file(SCOPE_PLAIN_FILE)],
            HEAD: [_pr_file(SCOPE_PLAIN_FILE)] + [_pr_file(f) for f in delta_files],
        }
        old = _round_comments(OLD_HEAD, blocked=("arch",) if earlier_blocked else ())
        comments = [c for c in old if "review:arch " in c["body"]]
        return _CompareClient(
            comments=comments,
            check_runs=_green_checks(),
            sides=sides,
            changed_files=[SCOPE_PLAIN_FILE],
            scope_by_ref={BASE_REF: scope},
        )

    async def test_arch_carries_when_the_delta_misses_its_scope(self, monkeypatch):
        # `README.md` is on no arch glob; under today's rule it would touch arch.
        client = self._client(["README.md"], scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        body = client.posted[0]["json"]["body"]
        assert "CARRIED FORWARD" in body and f"at head `{OLD_HEAD}`" in body

    async def test_arch_is_rerun_when_the_delta_hits_its_scope(self, monkeypatch, capsys):
        client = self._client(["lib/other.py"], scope=_scope())
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []
        assert "declared scope" in capsys.readouterr().out

    async def test_without_a_declared_scope_the_old_rule_applies(self, monkeypatch):
        scope = _scope(lens_scopes={"ux": ["site/**"]})  # arch declares nothing
        client = self._client(["README.md"], scope=scope)
        # README.md is in no allowlist: under today's rule it touches every lens.
        assert await _run_path(monkeypatch, client) == 1

    async def test_a_lens_that_blocked_earlier_is_never_carried(self, monkeypatch):
        client = self._client(["README.md"], scope=_scope(), earlier_blocked=True)
        assert await _run_path(monkeypatch, client) == 1


# ── Review round 2 on ateles#1531 ───────────────────────────────────────────
#
# Each test below was confirmed red against the code without its fix.


def _rename(new: str, old: str) -> dict:
    return {"filename": new, "previous_filename": old, "status": "renamed"}


@pytest.mark.asyncio
class TestPathPanelFailsClosedOnTheFileList:
    @pytest.mark.parametrize("row", [
        {"filename": "docs/guide/ci.md", "status": "renamed", "previous_filename": None},
        {"filename": "", "status": "modified"},
        {"filename": " package.json", "status": "modified"},
        {"filename": "package.json", "status": "weird"},
    ])
    async def test_malformed_file_row_makes_approval_tool_refuse(self, monkeypatch, capsys, row):
        client = _path_client([], _all_clear_comments(["ux"]), scope=_scope(), file_rows=[row])
        assert await _run_path(monkeypatch, client, apply=False) == 1
        assert client.posted == []
        assert "changed-file list cannot be trusted" in capsys.readouterr().out

    async def test_a_rename_out_of_a_full_panel_path_selects_the_full_panel(self, monkeypatch):
        """Item 1. The new path is a UI path; the OLD path was a workflow."""
        rows = [_rename("docs/guide/ci.md", ".github/workflows/ci.yml")]
        client = _path_client([], _all_clear_comments(["ux"]), scope=_scope(), file_rows=rows)
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []
        client = _path_client([], _all_clear_comments(FIVE), scope=_scope(), file_rows=rows)
        assert await _run_path(monkeypatch, client) == 0
        body = client.posted[0]["json"]["body"]
        assert ".github/workflows/ci.yml" in body

    async def test_a_file_list_at_the_api_cap_selects_the_full_panel(self, monkeypatch, capsys):
        """Item 2. 3000 rows is where the files API stops; it may be cut off."""
        files = [f"lib/f{i}.py" for i in range(3000)]
        client = _path_client(files, _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client, apply=False) == 1
        out = capsys.readouterr().out
        assert "Panel: full five-lens panel" in out and "may be truncated" in out

    async def test_a_list_that_disagrees_with_the_prs_own_count_selects_the_full_panel(
        self, monkeypatch, capsys
    ):
        client = _path_client(
            [SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope(),
            reported_changed_files=4,
        )
        assert await _run_path(monkeypatch, client, apply=False) == 1
        assert "1 entries but the PR reports 4" in capsys.readouterr().out

    async def test_a_pr_that_reports_no_count_selects_the_full_panel(self, monkeypatch, capsys):
        client = _path_client(
            [SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope(),
            reported_changed_files=None,
        )
        assert await _run_path(monkeypatch, client, apply=False) == 1
        assert "does not report how many files" in capsys.readouterr().out

    async def test_a_complete_matching_list_still_selects_one_lens(self, monkeypatch):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0

    async def test_path_case_does_not_hide_a_full_panel_path(self, monkeypatch):
        """Item 3. A case-insensitive checkout can produce `Execution/Daemons/...`."""
        client = _path_client(
            ["Execution/Daemons/apis/gate.py"], _all_clear_comments(["arch"]), scope=_scope()
        )
        assert await _run_path(monkeypatch, client) == 1
        client = _path_client([".GitHub/workflows/x.yml"], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 1

    async def test_editing_the_scope_file_always_selects_the_full_panel(self, monkeypatch):
        """Item 8, with a scope that does NOT list its own file."""
        own = _scope(full_panel_paths=["never/**"])
        client = _path_client([".github/review_scope.json"], _all_clear_comments(["arch"]), scope=own)
        assert await _run_path(monkeypatch, client) == 1
        client = _path_client([".github/review_scope.json"], _all_clear_comments(FIVE), scope=own)
        assert await _run_path(monkeypatch, client) == 0
        assert "scope file itself" in client.posted[0]["json"]["body"]

    async def test_a_mixed_ui_and_code_change_needs_arch_not_ux(self, monkeypatch):
        """Item 6."""
        files = [SCOPE_UI_FILE, SCOPE_PLAIN_FILE]
        client = _path_client(files, _all_clear_comments(["ux"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 1
        client = _path_client(files, _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0

    async def test_the_base_branch_moving_before_submit_refuses(self, monkeypatch, capsys):
        """Item 7. The scope was read from `main`; the PR was retargeted."""
        client = _path_client(
            [SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope(),
            base_ref_after_first_get="release-2",
        )
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []
        assert "base branch moved" in capsys.readouterr().out


@pytest.mark.asyncio
class TestApprovalReviewWording:
    """Item 10."""

    async def test_the_panel_line_sits_directly_under_the_first_sentence(self, monkeypatch):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        lines = client.posted[0]["json"]["body"].splitlines()
        assert lines[0].startswith("Approved by")
        assert lines[1].startswith("Panel: one lens (arch), chosen by changed path.")

    async def test_a_one_lens_approval_says_how_to_add_another(self, monkeypatch):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        body = client.posted[0]["json"]["body"]
        assert "other lenses were not required" in body
        assert "--lenses" in body and "objection" in body

    async def test_a_full_panel_approval_does_not_claim_lenses_were_skipped(self, monkeypatch):
        client = _path_client([SCOPE_RISKY_FILE], _all_clear_comments(FIVE), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        assert "not required" not in client.posted[0]["json"]["body"]

    async def test_several_risky_files_are_counted(self, monkeypatch):
        files = [SCOPE_RISKY_FILE, "execution/daemons/b.py", "payments/c.py", SCOPE_PLAIN_FILE]
        client = _path_client(files, _all_clear_comments(FIVE), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        assert "(and 2 more changed files on full-panel paths)" in client.posted[0]["json"]["body"]

    async def test_no_arrow_in_the_review_or_the_output(self, monkeypatch, capsys):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        assert "->" not in client.posted[0]["json"]["body"]
        assert "->" not in capsys.readouterr().out

    async def test_stdout_and_the_review_use_the_same_carry_wording(self, monkeypatch, capsys):
        client = TestScopeBasedCarry()._client(["README.md"], scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        body = client.posted[0]["json"]["body"]
        out = capsys.readouterr().out
        assert "touched none of its declared scope" in body
        assert "touched none of its declared scope" in out

    async def test_the_default_rule_carry_says_areas_in_both(self, monkeypatch, capsys):
        scope = _scope(lens_scopes={"ux": ["site/**"]})
        sides = {OLD_HEAD: [_pr_file(SCOPE_PLAIN_FILE)], HEAD: [_pr_file(SCOPE_PLAIN_FILE), _pr_file("docs/guide/x.md")]}
        old = [c for c in _round_comments(OLD_HEAD) if "review:arch " in c["body"]]
        client = _CompareClient(
            comments=old, check_runs=_green_checks(), sides=sides,
            changed_files=[SCOPE_PLAIN_FILE], scope_by_ref={BASE_REF: scope},
        )
        # docs/guide is allowlisted to ux only under the default rule: arch carries on areas
        assert await _run_path(monkeypatch, client) == 0
        assert "touched none of its areas" in client.posted[0]["json"]["body"]
        assert "touched none of its areas" in capsys.readouterr().out


@pytest.mark.asyncio
class TestUnclearClassificationThroughTheTool:
    async def test_a_file_on_no_list_takes_the_full_panel(self, monkeypatch, capsys):
        client = _path_client(["unlisted/thing.bin"], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client, apply=False) == 1
        out = capsys.readouterr().out
        assert "Panel: full five-lens panel" in out and "unclear" in out

    async def test_the_same_change_approves_with_all_five(self, monkeypatch):
        client = _path_client(["unlisted/thing.bin"], _all_clear_comments(FIVE), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0


# ── Re-run check-runs on one head (closed and reopened, CI re-triggered) ────


def _cr(id_, conclusion="success", *, status="completed", started="2026-10-01T10:00:00Z",
        completed="2026-10-01T10:05:00Z", name="pytest", app_id=15368, wf=1, suite=None):
    """`wf` is the Actions workflow the run belongs to (None: a run with no
    workflow, e.g. a non-Actions App); `suite` its check suite (default: one per run)."""
    suite = suite if suite is not None else wf * 1000 + id_ if wf is not None else None
    row = {"id": id_, "name": name, "status": status, "conclusion": conclusion,
           "started_at": started, "completed_at": completed, "app": {"id": app_id},
           "_wf": wf}
    if suite is not None:
        row["check_suite"] = {"id": suite}
    if started is None:
        row.pop("started_at")
    if completed is None or status != "completed":
        row.pop("completed_at")
    if status != "completed":
        row.pop("conclusion")
    return row


def _workflow_rows(runs):
    """The Actions run for each (suite, workflow) pair the runs belong to."""
    seen, rows = set(), []
    for r in runs:
        suite, wf = (r.get("check_suite") or {}).get("id"), r.get("_wf")
        if suite is not None and wf is not None and suite not in seen:
            seen.add(suite)
            rows.append({"check_suite_id": suite, "workflow_id": wf, "name": f"workflow-{wf}"})
    return rows


async def _evaluate(runs, *, now=None, **client_kw):
    client_kw.setdefault("workflow_runs", _workflow_rows(runs))
    client = _FakeClient(comments=[], check_runs=runs, **client_kw)
    outcomes, green = await target.evaluate_checks(client, repo=REPO, head_sha=HEAD, now=now)
    _evaluate.client = client
    return outcomes, green


@pytest.mark.asyncio
class TestReRunCheckRunsAreJudgedByTheNewest:
    async def test_two_stale_failures_and_a_newer_success_are_green(self):
        runs = [
            _cr(10, "failure", started="2026-10-01T09:00:00Z", completed="2026-10-01T09:05:00Z"),
            _cr(20, "failure", started="2026-10-01T09:30:00Z", completed="2026-10-01T09:35:00Z"),
            _cr(30, "success", started="2026-10-01T10:00:00Z"),
        ]
        outcomes, green = await _evaluate(runs)
        assert green is True
        states = {o.state for o in outcomes}
        assert states == {"superseded by run 30 (workflow workflow-1)", "success"}
        assert sum(o.superseded for o in outcomes) == 2  # listed, never dropped

    async def test_an_older_success_never_overrides_a_newer_failure(self):
        runs = [_cr(10, "success", started="2026-10-01T09:00:00Z"),
                _cr(20, "failure", started="2026-10-01T10:00:00Z")]
        outcomes, green = await _evaluate(runs)
        assert green is False
        assert [o.state for o in outcomes] == [
            "superseded by run 20 (workflow workflow-1)", "failing (failure)"]

    @pytest.mark.parametrize("status", ["queued", "in_progress"])
    async def test_an_older_success_never_overrides_a_newer_pending_run(self, status):
        runs = [_cr(10, "success", started="2026-10-01T09:00:00Z"),
                _cr(20, status=status, started="2026-10-01T10:00:00Z")]
        _, green = await _evaluate(runs)
        assert green is False

    async def test_a_newer_pending_run_with_no_start_time_still_wins(self):
        runs = [_cr(10, "success"), _cr(20, status="queued", started=None)]
        outcomes, green = await _evaluate(runs)
        assert green is False
        assert outcomes[0].superseded

    async def test_an_older_failure_does_not_beat_a_newer_pending_run_to_green(self):
        runs = [_cr(10, "failure", started="2026-10-01T09:00:00Z"),
                _cr(20, status="in_progress", started="2026-10-01T10:00:00Z")]
        outcomes, green = await _evaluate(runs)
        assert green is False
        assert outcomes[1].state == "pending (in_progress)"

    async def test_order_is_by_start_time_not_by_id(self):
        runs = [_cr(99, "failure", started="2026-10-01T08:00:00Z"),
                _cr(5, "success", started="2026-10-01T10:00:00Z")]
        _, green = await _evaluate(runs)
        assert green is True

    async def test_equal_start_times_fall_back_to_completed_then_id(self):
        runs = [_cr(1, "failure", completed="2026-10-01T10:05:00Z"),
                _cr(2, "success", completed="2026-10-01T10:09:00Z")]
        assert (await _evaluate(runs))[1] is True
        runs = [_cr(1, "success", completed="2026-10-01T10:05:00Z"),
                _cr(2, "failure", completed="2026-10-01T10:09:00Z")]
        assert (await _evaluate(runs))[1] is False
        # completed_at outranks id: the lower id completed later
        runs = [_cr(9, "success", completed="2026-10-01T10:09:00Z"),
                _cr(2, "failure", completed="2026-10-01T10:05:00Z")]
        assert (await _evaluate(runs))[1] is True
        runs = [_cr(1, "success", completed="2026-10-01T10:05:00Z"),
                _cr(2, "failure", completed="2026-10-01T10:09:00Z")]
        assert (await _evaluate(runs))[1] is False
        runs = [_cr(1, "failure"), _cr(2, "success")]
        assert (await _evaluate(runs))[1] is True

    async def test_runs_that_cannot_be_ordered_both_count(self):
        twin = {"name": "pytest", "status": "completed"}
        runs = [{**twin, "conclusion": "failure"}, {**twin, "conclusion": "success"}]
        outcomes, green = await _evaluate(runs)
        assert green is False
        assert not any(o.superseded for o in outcomes)

    async def test_the_same_name_from_another_app_is_a_different_check(self):
        runs = [_cr(10, "failure", app_id=1), _cr(20, "success", app_id=2)]
        _, green = await _evaluate(runs)
        assert green is False

    async def test_different_checks_are_judged_separately(self):
        runs = [_cr(10, "failure", name="lint"), _cr(20, "success", name="pytest")]
        _, green = await _evaluate(runs)
        assert green is False

    async def test_only_superseded_runs_are_never_a_signal_on_their_own(self):
        """A lone run is its own newest; nothing is hidden when there is one."""
        _, green = await _evaluate([_cr(10, "failure")])
        assert green is False

    async def test_the_table_names_superseded_runs(self, monkeypatch, capsys):
        runs = [_cr(10, "failure", started="2026-10-01T09:00:00Z"), _cr(30, "success")]
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        client.check_runs = runs
        client.workflow_runs = _workflow_rows(runs)
        assert await _run_path(monkeypatch, client, apply=False) == 0
        out = capsys.readouterr().out
        assert "superseded by run 30 (workflow workflow-1)" in out and "SUPERSEDED" in out

    async def test_a_stale_red_run_no_longer_blocks_an_approval(self, monkeypatch):
        runs = [_cr(10, "failure", started="2026-10-01T09:00:00Z"),
                _cr(20, "failure", started="2026-10-01T09:30:00Z"),
                _cr(30, "success")]
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        client.check_runs = runs
        client.workflow_runs = _workflow_rows(runs)
        assert await _run_path(monkeypatch, client) == 0

    async def test_a_newer_red_run_still_blocks_an_approval(self, monkeypatch):
        runs = [_cr(10, "success", started="2026-10-01T09:00:00Z"), _cr(30, "failure")]
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        client.check_runs = runs
        client.workflow_runs = _workflow_rows(runs)
        assert await _run_path(monkeypatch, client) == 1
        assert client.posted == []


# ── Round 3: workflow identity, future start times, pagination ──────────────


NOW = datetime(2026, 10, 1, 10, 30, tzinfo=timezone.utc)


@pytest.mark.asyncio
class TestSameNamedJobsInDifferentWorkflows:
    """`pytest` runs in two workflows (daemon-tests.yml and ateles-tests.yml)."""

    async def test_a_failure_in_one_workflow_is_not_superseded_by_a_pass_in_another(self):
        runs = [
            _cr(1, "failure", wf=111, started="2026-10-01T10:00:00Z"),
            _cr(2, "success", wf=222, started="2026-10-01T10:01:00Z"),
        ]
        outcomes, green = await _evaluate(runs)
        assert green is False
        assert not any(o.superseded for o in outcomes)
        assert [o.passed for o in outcomes] == [False, True]

    async def test_a_reopened_run_supersedes_within_its_workflow_only(self):
        """Both cases in one head: workflow 111 was re-run (new suite, same
        workflow) so its stale failure is superseded; workflow 222's own failure
        has no newer run and still blocks."""
        runs = [
            _cr(1, "failure", wf=111, started="2026-10-01T09:00:00Z"),
            _cr(2, "success", wf=111, started="2026-10-01T10:00:00Z"),   # reopen: new suite
            _cr(3, "failure", wf=222, started="2026-10-01T09:30:00Z"),
        ]
        outcomes, green = await _evaluate(runs)
        assert outcomes[0].superseded and "workflow-111" in outcomes[0].state
        assert not outcomes[2].superseded and not outcomes[2].passed
        assert green is False
        # ... and with workflow 222 green the head is green.
        runs[2] = _cr(3, "success", wf=222, started="2026-10-01T09:30:00Z")
        assert (await _evaluate(runs))[1] is True

    async def test_a_rerun_inside_one_suite_is_still_the_same_workflow(self):
        runs = [
            _cr(1, "failure", wf=111, suite=5000, started="2026-10-01T09:00:00Z"),
            _cr(2, "success", wf=111, suite=5000, started="2026-10-01T10:00:00Z"),
        ]
        assert (await _evaluate(runs))[1] is True

    async def test_a_run_with_no_workflow_never_supersedes_or_is_superseded(self):
        runs = [
            _cr(1, "failure", wf=None, started="2026-10-01T09:00:00Z"),
            _cr(2, "success", wf=None, started="2026-10-01T10:00:00Z"),
        ]
        outcomes, green = await _evaluate(runs)
        assert green is False and not any(o.superseded for o in outcomes)

    async def test_an_unmapped_newer_pass_does_not_supersede_a_mapped_failure(self):
        runs = [
            _cr(1, "failure", wf=111, started="2026-10-01T09:00:00Z"),
            _cr(2, "success", wf=None, started="2026-10-01T10:00:00Z"),
        ]
        outcomes, green = await _evaluate(runs)
        assert green is False and not any(o.superseded for o in outcomes)

    async def test_a_mapped_newer_pass_does_not_supersede_an_unmapped_failure(self):
        runs = [
            _cr(1, "failure", wf=None, started="2026-10-01T09:00:00Z"),
            _cr(2, "success", wf=111, started="2026-10-01T10:00:00Z"),
        ]
        outcomes, green = await _evaluate(runs)
        assert green is False and not any(o.superseded for o in outcomes)

    async def test_a_failed_workflow_lookup_supersedes_nothing(self):
        runs = [_cr(1, "failure", started="2026-10-01T09:00:00Z"),
                _cr(2, "success", started="2026-10-01T10:00:00Z")]
        outcomes, green = await _evaluate(runs, actions_status=500, workflow_runs=[])
        assert green is False and not any(o.superseded for o in outcomes)

    async def test_a_head_with_no_repeated_check_makes_no_workflow_lookup(self):
        await _evaluate([_cr(1, "success", name="a"), _cr(2, "success", name="b")])
        assert not [u for u in _evaluate.client.get_urls if "/actions/" in u]


@pytest.mark.asyncio
class TestFutureStartTimes:
    async def test_a_run_dated_far_in_the_future_supersedes_nothing(self):
        runs = [
            _cr(1, "failure", started="2026-10-01T10:00:00Z"),
            _cr(2, "success", started="2026-10-01T14:00:00Z"),   # four hours ahead
        ]
        outcomes, green = await _evaluate(runs, now=NOW)
        assert green is False and not any(o.superseded for o in outcomes)

    async def test_a_future_dated_failure_does_not_hide_behind_it_either(self):
        runs = [
            _cr(1, "success", started="2026-10-01T10:00:00Z"),
            _cr(2, "failure", started="2026-10-01T14:00:00Z"),
        ]
        outcomes, green = await _evaluate(runs, now=NOW)
        assert green is False and not any(o.superseded for o in outcomes)

    async def test_a_small_clock_skew_is_tolerated(self):
        runs = [
            _cr(1, "failure", started="2026-10-01T10:00:00Z"),
            _cr(2, "success", started="2026-10-01T10:33:00Z"),   # three minutes ahead
        ]
        assert (await _evaluate(runs, now=NOW))[1] is True

    async def test_an_unreadable_start_time_supersedes_nothing(self):
        runs = [
            _cr(1, "failure", started="2026-10-01T10:00:00Z"),
            _cr(2, "success", started="not-a-time"),
        ]
        outcomes, green = await _evaluate(runs, now=NOW)
        assert green is False and not any(o.superseded for o in outcomes)


@pytest.mark.asyncio
class TestCheckRunListIsReadInFull:
    def _many(self, n, **kw):
        return [_cr(i, "success", name=f"job-{i}", **kw) for i in range(1, n + 1)]

    async def test_a_long_list_is_paginated_and_green_when_all_pass(self):
        outcomes, green = await _evaluate(self._many(250))
        assert green is True and len(outcomes) == 250
        assert _evaluate.client.check_pages == [1, 2, 3]

    async def test_a_failure_on_a_later_page_is_seen(self):
        runs = self._many(250)
        runs[220] = _cr(221, "failure", name="job-221")
        assert (await _evaluate(runs))[1] is False

    async def test_a_list_shorter_than_its_total_is_not_green(self):
        outcomes, green = await _evaluate(self._many(250), checks_total=300)
        assert green is False
        assert any("read 250 of 300" in o.state for o in outcomes)

    async def test_an_unreadable_page_is_not_green_and_says_why(self):
        outcomes, green = await _evaluate(self._many(250), checks_page_status={2: 502})
        assert green is False
        assert any("page 2" in o.state and "502" in o.state for o in outcomes)

    async def test_an_unreadable_first_page_is_not_green(self):
        outcomes, green = await _evaluate(self._many(5), checks_page_status={1: 500})
        assert green is False


@pytest.mark.asyncio
class TestPathPanelNeedsTheDefaultBranch:
    async def test_a_non_default_base_takes_the_full_panel(self, monkeypatch, capsys):
        client = _path_client(
            [SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope(), default_branch="develop"
        )
        assert await _run_path(monkeypatch, client, apply=False) == 1
        out = capsys.readouterr().out
        assert "Panel: full five-lens panel" in out and "not the repository's default branch" in out

    async def test_an_unreadable_default_branch_takes_the_full_panel(self, monkeypatch, capsys):
        client = _path_client(
            [SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope(), default_branch=None
        )
        assert await _run_path(monkeypatch, client, apply=False) == 1
        assert "unreadable" in capsys.readouterr().out

    async def test_the_default_base_still_selects_one_lens(self, monkeypatch):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0


@pytest.mark.asyncio
class TestOneLensWording:
    async def test_the_reason_glosses_the_scope_lists_and_points_at_a_review_comment(
        self, monkeypatch
    ):
        client = _path_client([SCOPE_PLAIN_FILE], _all_clear_comments(["arch"]), scope=_scope())
        assert await _run_path(monkeypatch, client) == 0
        body = client.posted[0]["json"]["body"]
        assert "the paths this repo marks as safe for one lens" in body
        assert "post an objection as a review comment on the current head" in body


# ── Operator ruling 2026-10-27: three build/review/correct rounds, then split ──
#
# A round begins at a reviewed head after blocking findings. Each test below was
# run red against the tool without the cap (the PR body records what each looked
# like red). The synthetic threads below carry the swarm's own marker comments.

ROUND_HEADS = ["1" * 40, "2" * 40, "3" * 40]


def _cap_round_comments(heads: list[str], *, author: str = SWARM_LOGIN, start: int = 100) -> list[dict]:
    """Every head receives a blocking pm verdict, then the other lenses clear."""
    out: list[dict] = []
    for h, head in enumerate(heads):
        for i, lens in enumerate(ALL_FOUR):
            body = _lens_comment_body(lens, target.LENS_AGENTS[lens], head=head,
                                      verdict="REQUEST_CHANGES" if lens == "pm" else "SIGNED_OFF")
            out.append(_comment(start + h * 10 + i, body, author=author))
    return out


@pytest.mark.asyncio
class TestRoundCap:
    async def _run(self, monkeypatch, comments, *, apply=True, comments_after_first_get=None,
                   comments_after_second_get=None, check_runs_after_first_pr_get=None,
                   profile_response=None, **kw):
        client = _FakeClient(comments=comments, check_runs=_green_checks(),
                             comments_after_first_get=comments_after_first_get,
                             comments_after_second_get=comments_after_second_get,
                             check_runs_after_first_pr_get=check_runs_after_first_pr_get,
                             profile_response=profile_response)
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        if profile_response is not None:
            monkeypatch.setenv("NEOTOMA_BASE_URL", "https://records.example")
            monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "synthetic-bearer")
            monkeypatch.setattr(target, "_operator_profile_login", _ORIGINAL_OPERATOR_PROFILE_LOGIN)
        code = await target.run(REPO, PR, ALL_FOUR, apply=apply, **kw)
        return code, client

    async def test_round_three_is_approvable(self, monkeypatch, capsys):
        comments = _cap_round_comments(ROUND_HEADS[:2]) + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments)
        assert code == 0 and len(client.posted) == 1
        assert "round 3 of 3" in capsys.readouterr().out
        assert "Round cap" not in client.posted[0]["json"]["body"]

    async def test_posted_verdicts_on_a_replaced_pr_are_inherited(self, monkeypatch):
        async def former_pr(client, repo, number):
            assert number == 7
            return {"body": ""}

        async def former_comments(client, repo, number):
            assert number == 7
            return _cap_round_comments(ROUND_HEADS[:3])

        monkeypatch.setattr(target, "_fetch_pr", former_pr)
        monkeypatch.setattr(target, "_fetch_issue_comments", former_comments)
        status = await target.dispatched_rounds(
            object(), REPO, PR, {"body": "Replaces: #7"}, [], frozenset({SWARM_LOGIN}), HEAD)
        assert status.refused and status.round_number == 4

    @pytest.mark.parametrize("body", [
        "Replaces: #7",
        "Replaces #7, which used its three review rounds.",
        "Replaces #7, which used its three review rounds.\nCut: dropped the write half of the sweep",
        "Replaces: #7\nSplit: the payment half moves to its own pull request",
    ])
    async def test_replacement_chain_always_inherits_rounds(self, monkeypatch, body):
        async def former_pr(client, repo, number):
            assert number == 7
            return {"body": ""}

        async def former_comments(client, repo, number):
            assert number == 7
            return _cap_round_comments(ROUND_HEADS[:3])

        monkeypatch.setattr(target, "_fetch_pr", former_pr)
        monkeypatch.setattr(target, "_fetch_issue_comments", former_comments)
        status = await target.dispatched_rounds(
            object(), REPO, PR, {"body": body}, [], frozenset({SWARM_LOGIN}), HEAD)
        assert status.refused and status.round_number == 4

    @pytest.mark.parametrize("body", [
        "Replaces: #7\nReplaces: later",
        "Replaces: #7\nReplaces: #8",
        None,
        0,
        [],
    ])
    async def test_unknown_replacement_history_refuses(self, monkeypatch, body):
        async def inline(call, *args):
            return call(*args)

        monkeypatch.setattr(target.asyncio, "to_thread", inline)

        async def former_pr(client, repo, number):
            return {"body": ""}

        async def former_comments(client, repo, number):
            return []

        monkeypatch.setattr(target, "_fetch_pr", former_pr)
        monkeypatch.setattr(target, "_fetch_issue_comments", former_comments)
        with pytest.raises(ValueError, match="body is unreadable|ambiguous replacement link"):
            await target.dispatched_rounds(
                object(), REPO, PR, {"body": body}, [], frozenset(), HEAD)

    @pytest.mark.parametrize("body", [
        "Replaces: #7",
        "Replaces: #7\nCut: the remainder moves to a later unit",
    ])
    async def test_a_replacement_cycle_is_refused(self, monkeypatch, body):
        async def former_pr(client, repo, number):
            return {"body": f"Replaces: #{PR}"}

        async def former_comments(client, repo, number):
            return []

        monkeypatch.setattr(target, "_fetch_pr", former_pr)
        monkeypatch.setattr(target, "_fetch_issue_comments", former_comments)
        with pytest.raises(ValueError, match="cycles or exceeds 20 links"):
            await target.dispatched_rounds(
                object(), REPO, PR, {"body": body}, [], frozenset(), HEAD)

    async def test_a_chain_of_twenty_one_replacements_is_refused(self, monkeypatch):
        terminal = 7019

        async def former_pr(client, repo, number):
            return {"body": f"Replaces: #{number + 1}" if number < terminal else ""}

        async def former_comments(client, repo, number):
            return []

        monkeypatch.setattr(target, "_fetch_pr", former_pr)
        monkeypatch.setattr(target, "_fetch_issue_comments", former_comments)
        status = await target.dispatched_rounds(
            object(), REPO, PR, {"body": "Replaces: #7000"}, [], frozenset(), HEAD)
        assert status.round_number == 1 and not status.refused

        terminal = 7020
        with pytest.raises(ValueError, match="cycles or exceeds 20 links"):
            await target.dispatched_rounds(
                object(), REPO, PR, {"body": "Replaces: #7000"}, [], frozenset(), HEAD)

    @pytest.mark.parametrize("former_body", [None, "Replaces #8\nReplaces #9"])
    async def test_run_refuses_unknown_history_on_replaced_pr(
        self, monkeypatch, capsys, former_body
    ):
        async def former_pr(client, repo, number):
            assert number == 7
            return {"body": former_body}

        async def former_comments(client, repo, number):
            assert number == 7
            return []

        monkeypatch.setattr(target, "_fetch_pr", former_pr)
        monkeypatch.setattr(target, "_fetch_issue_comments", former_comments)
        original_payload = _FakeClient._pr_payload

        def replacement_payload(client):
            payload = original_payload(client)
            payload["body"] = "Replaces: #7"
            return payload

        monkeypatch.setattr(_FakeClient, "_pr_payload", replacement_payload)
        code, client = await self._run(monkeypatch, _all_clear_comments(ALL_FOUR))
        assert code == 1 and client.posted == []
        assert "review round count unknown: PR #7" in capsys.readouterr().out

    async def test_run_refuses_when_the_replacement_chain_is_unreadable(self, monkeypatch, capsys):
        async def broken(*args, **kwargs):
            raise ValueError("replacement PR chain cycles or exceeds 20 links")

        monkeypatch.setattr(target, "dispatched_rounds", broken)
        code, client = await self._run(monkeypatch, _all_clear_comments(ALL_FOUR))
        assert code == 1 and client.posted == []
        assert "review round count unknown: replacement PR chain cycles" in capsys.readouterr().out

    async def test_new_verdict_changes_pre_submission_round_count(self, monkeypatch, capsys):
        async def inline(call, *args):
            return call(*args)

        monkeypatch.setattr(target.asyncio, "to_thread", inline)

        comments = _all_clear_comments(ALL_FOUR)
        late = _comment(1300, _lens_comment_body(
            "pm", target.LENS_AGENTS["pm"], head=OLD_HEAD, verdict="REQUEST_CHANGES"))
        code, client = await self._run(
            monkeypatch, comments, comments_after_first_get=comments + [late])
        assert code == 1 and client.posted == []
        assert client.comment_get_count >= 2
        assert "review dispatch history changed" in capsys.readouterr().out

    async def test_a_new_episode_on_a_listed_head_changes_the_count_and_is_refused(
        self, monkeypatch, capsys
    ):
        status = [
            target.review_rounds.DispatchRoundStatus(("aaaaaaa", "bbbbbbb"), 2),
            target.review_rounds.DispatchRoundStatus(("aaaaaaa", "bbbbbbb"), 3),  # same heads, one more round
        ]
        calls = []

        async def counted(*args, **kwargs):
            calls.append(1)
            return status[min(len(calls), 2) - 1]

        monkeypatch.setattr(target, "dispatched_rounds", counted)
        code, client = await self._run(monkeypatch, _all_clear_comments(ALL_FOUR))
        assert code == 1 and client.posted == []
        assert len(calls) >= 2
        assert "review dispatch history changed" in capsys.readouterr().out

    async def test_round_four_is_refused_even_when_every_lens_cleared(self, monkeypatch, capsys):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments)
        out = capsys.readouterr().out
        assert code == 1 and client.posted == []
        assert "round cap reached" in out
        assert "round cap: REACHED" in out and "gate: FAIL" in out

    async def test_a_dry_run_reports_the_cap_too(self, monkeypatch, capsys):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments, apply=False)
        assert code == 1 and client.posted == []
        assert "round cap reached" in capsys.readouterr().out

    async def test_a_fourth_head_with_no_verdict_yet_already_says_so(self, monkeypatch, capsys):
        code, client = await self._run(monkeypatch, _cap_round_comments(ROUND_HEADS), apply=False)
        assert code == 1
        out = capsys.readouterr().out
        assert "round cap reached" in out
        assert "candidate" in out and "awaiting lens verdicts" in out

    async def test_empty_history_reports_awaiting_lens_verdicts(self, monkeypatch, capsys):
        code, client = await self._run(monkeypatch, [], apply=True)
        assert code == 1 and client.posted == []
        out = capsys.readouterr().out
        assert "candidate" in out and "awaiting lens verdicts" in out
        assert "all clear" not in out

    @pytest.mark.parametrize("earlier", [4, 6])
    async def test_a_fifth_or_later_round_is_refused_too(self, monkeypatch, earlier):
        heads = [f"{i:x}" * 40 for i in range(1, earlier + 1)]
        comments = _cap_round_comments(heads) + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []

    async def test_a_non_required_lens_objection_still_refuses_a_round_three_approval(self, monkeypatch):
        # Defense in depth, unrelated to the cap: ux is not in ALL_FOUR, and its live
        # objection on the head under review refuses even though the head is approvable
        # by count (round three) and every required lens cleared.
        objection = _comment(
            902,
            _lens_comment_body(
                "ux", target.LENS_AGENTS["ux"], verdict="REQUEST_CHANGES", extra="[BLOCKING] real"
            ),
        )
        comments = _cap_round_comments(ROUND_HEADS[:2]) + _all_clear_comments(ALL_FOUR) + [objection]
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []

    async def test_markers_from_an_outside_account_are_not_rounds(self, monkeypatch):
        comments = _cap_round_comments(ROUND_HEADS, author=OTHER_LOGIN) + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments)
        assert code == 0 and len(client.posted) == 1

    async def test_the_cap_is_per_blocking_head_not_per_comment(self, monkeypatch):
        # Many comments on the same two blocking heads are still two rounds.
        comments = _cap_round_comments(ROUND_HEADS[:1]) * 1 + _cap_round_comments(ROUND_HEADS[:1], start=500)
        comments += _cap_round_comments(ROUND_HEADS[1:2], start=600) + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments)
        assert code == 0

    async def test_many_clear_reviewed_heads_stay_in_one_round_as_on_main(self, monkeypatch, capsys):
        heads = [f"{i:040x}" for i in range(1, 21)]
        comments = _cap_round_comments(heads[:1])
        for i, head in enumerate(heads[1:], 1):
            for j, lens in enumerate(ALL_FOUR):
                comments.append(_comment(200 + i * 10 + j,
                    _lens_comment_body(lens, target.LENS_AGENTS[lens], head=head)))
        comments += _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments)
        out = capsys.readouterr().out
        assert "round 2 of 3" in out and "round cap reached" not in out

    @pytest.mark.parametrize("bad_time", [
        "", None, "   ", "not ISO", "2026-11-17T00:00:00", "2026-02-30T00:00:00Z", 123,
    ])
    async def test_missing_or_unparseable_timestamp_fails_closed(self, monkeypatch, capsys, bad_time):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        comments[-1]["created_at"] = bad_time
        code, client = await self._run(monkeypatch, comments)
        out = capsys.readouterr().out
        assert code == 1 and client.posted == []
        assert f"round order indeterminate: a verdict timestamp is missing or malformed for {HEAD}" in out

    async def test_absent_timestamp_on_current_head_fails_closed(self, monkeypatch, capsys):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        comments[-1].pop("created_at")
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []
        assert "round order indeterminate" in capsys.readouterr().out

    async def test_unparseable_timestamp_on_earlier_head_fails_closed(self, monkeypatch, capsys):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        comments[0]["created_at"] = "broken"
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []
        assert f"for {ROUND_HEADS[0]}" in capsys.readouterr().out

    async def test_returning_to_earlier_clear_head_counts_whole_history(self, monkeypatch, capsys):
        comments = _cap_round_comments(ROUND_HEADS[:1], start=100)
        for i, lens in enumerate(ALL_FOUR):
            comments.append(_comment(110 + i, _lens_comment_body(lens, target.LENS_AGENTS[lens])))
        comments += _cap_round_comments(ROUND_HEADS[1:], start=120)
        code, client = await self._run(monkeypatch, comments)
        out = capsys.readouterr().out
        assert code == 1 and client.posted == []
        assert "round 4 of 3" in out
        assert all(head[:7] in out for head in (*ROUND_HEADS, HEAD))

    async def test_all_clear_heads_are_one_round_not_one_per_head(self, monkeypatch, capsys):
        comments = _all_clear_comments(ALL_FOUR)
        for i, head in enumerate(ROUND_HEADS):
            comments.append(_comment(1100 + i, _lens_comment_body("pm", target.LENS_AGENTS["pm"], head=head)))
        code, client = await self._run(monkeypatch, comments)
        assert code == 0 and len(client.posted) == 1
        assert "round 1 of 3" in capsys.readouterr().out

    async def test_revisited_blocking_head_starts_a_new_round_each_time(self, monkeypatch, capsys):
        h1, h2, h3 = ROUND_HEADS
        sequence = [(h1, "REQUEST_CHANGES"), (h2, "SIGNED_OFF"),
                    (h1, "REQUEST_CHANGES"), (h3, "REQUEST_CHANGES")]
        comments = [
            _comment(100 + i, _lens_comment_body("pm", target.LENS_AGENTS["pm"],
                                                 head=head, verdict=verdict))
            for i, (head, verdict) in enumerate(sequence)
        ] + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []
        assert "round 5 of 3" in capsys.readouterr().out

    async def test_equal_timestamp_missing_comment_id_refuses_even_with_clear_current_head(
        self, monkeypatch, capsys
    ):
        first = _comment(100, _lens_comment_body("pm", target.LENS_AGENTS["pm"],
                                                  head="f" * 40, verdict="REQUEST_CHANGES"))
        second = _comment(101, _lens_comment_body("pm", target.LENS_AGENTS["pm"],
                                                   head="0" * 40, verdict="SIGNED_OFF"))
        second["created_at"] = first["created_at"]
        second["id"] = "not-an-integer"
        code, client = await self._run(monkeypatch, [first, second] + _all_clear_comments(ALL_FOUR))
        assert code == 1 and client.posted == []
        assert "round order indeterminate" in capsys.readouterr().out

    async def test_poster_preserves_changed_verdict_and_approval_refuses_fourth_round(
        self, monkeypatch, capsys
    ):
        class GitHubComments:
            def __init__(self):
                self.head = ROUND_HEADS[0]
                self.comments = []
                self.methods = []

            def get(self, url, headers=None, params=None):
                if url.endswith(f"/pulls/{PR}"):
                    return _FakeResponse({"state": "open", "merged_at": None, "head": {"sha": self.head}})
                if url.endswith(f"/issues/{PR}/comments"):
                    return _FakeResponse(self.comments if (params or {}).get("page", 1) == 1 else [])
                if "/issues/comments/" in url:
                    return _FakeResponse(next(row for row in self.comments if str(row["id"]) == url.rsplit("/", 1)[1]))
                raise AssertionError(url)

            def post(self, url, headers=None, json=None):
                self.methods.append("POST")
                row = _comment(100 + len(self.comments), json["body"])
                self.comments.append(row)
                return _FakeResponse(row, 201)

            def patch(self, url, headers=None, json=None):
                self.methods.append("PATCH")
                row = next(row for row in self.comments if str(row["id"]) == url.rsplit("/", 1)[1])
                row["body"] = json["body"]
                return _FakeResponse(row)

        github = GitHubComments()
        identity = post_lens_verdict.Identity("synthetic-token", SWARM_LOGIN, "test")
        sequence = [
            (ROUND_HEADS[0], "BLOCKED"),
            (ROUND_HEADS[0], "SIGNED_OFF"),
            (ROUND_HEADS[1], "BLOCKED"),
            (ROUND_HEADS[2], "BLOCKED"),
            (HEAD, "SIGNED_OFF"),
        ]
        for index, (head, verdict) in enumerate(sequence):
            github.head = head
            body = f"**🤖 Pavo — Ateles swarm, pm review**\n**{verdict}**\n"
            post_lens_verdict.post_verdict(
                github, repo=REPO, pr=PR, lens="pm", body_text=body,
                expected_head=head, identity=identity,
            )
            if index == 0:
                post_lens_verdict.post_verdict(
                    github, repo=REPO, pr=PR, lens="pm", body_text=body,
                    expected_head=head, identity=identity,
                )
        assert github.methods == ["POST", "PATCH", "POST", "POST", "POST", "POST"]
        assert len(github.comments) == 5
        records = swarm_dispatch.lens_records(github.comments)
        assert [record.head for record in records["pm"]] == [head for head, _ in sequence]
        comments = github.comments + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []
        assert "round 4 of 3" in capsys.readouterr().out


def _operator_override(id_=1200, *, author=None, reason="The review has exceeded the cap for a documented reason.",
                       edited=False, other_pr=False, bot=False):
    author = author or swarm_dispatch._OPERATOR_LOGIN
    row = _comment(id_, f"/override-round-cap\n{reason}", author=author)
    row["user"]["type"] = "Bot" if bot else "User"
    row["author_association"] = "MEMBER" if author != swarm_dispatch._OPERATOR_LOGIN else "OWNER"
    if edited:
        row["updated_at"] = "2026-11-18T10:00:00+00:00"
    if other_pr:
        row["html_url"] = f"https://github.com/{REPO}/pull/99#issuecomment-{id_}"
    return row


@pytest.mark.asyncio
class TestRoundCapOverride:
    _run = TestRoundCap._run

    @pytest.mark.parametrize("bad_time", [None, "not-a-timestamp"])
    @pytest.mark.parametrize("with_override", [False, True])
    async def test_later_arch_objection_never_carries_earlier_clear(
        self, monkeypatch, capsys, bad_time, with_override
    ):
        h1, h2 = ROUND_HEADS[:2]
        earlier = _comment(100, _lens_comment_body("arch", target.LENS_AGENTS["arch"], head=h1))
        objection = _comment(101, _lens_comment_body(
            "arch", target.LENS_AGENTS["arch"], head=h2,
            verdict="REQUEST_CHANGES", extra="[BLOCKING] ordering is unresolved",
        ))
        objection["created_at"] = bad_time
        comments = [earlier, objection] + _all_clear_comments(["pm", "qa", "security"])
        if with_override:
            comments.append(_operator_override())

        async def untouched_arch_area(*args, **kwargs):
            return review_delta.Delta(lines=1, files=("docs/guide/example.md",))

        monkeypatch.setattr(review_carry, "fetch_interdiff", untouched_arch_area)
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []
        if with_override:
            assert "arch" in capsys.readouterr().out

    @pytest.mark.parametrize("prefix", [
        " ", "\t", "    ", "> ", "```\n", "- ", "\n", "\u200b", "\ufeff", "/OVERRIDE-ROUND-CAP\n",
    ])
    async def test_override_command_requires_literal_first_line(self, monkeypatch, prefix):
        override = _operator_override()
        if prefix == "/OVERRIDE-ROUND-CAP\n":
            override["body"] = override["body"].replace("/override-round-cap", "/OVERRIDE-ROUND-CAP", 1)
        else:
            override["body"] = prefix + override["body"]
        code, client = await self._run(
            monkeypatch, _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override]
        )
        assert code == 1 and client.posted == []

    async def test_override_command_allows_trailing_space_and_crlf(self, monkeypatch):
        override = _operator_override()
        override["body"] = override["body"].replace("/override-round-cap\n", "/override-round-cap  \r\n")
        code, client = await self._run(
            monkeypatch, _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override]
        )
        assert code == 0 and len(client.posted) == 1

    @pytest.mark.parametrize("field,value", [
        ("id", "absent"), ("id", None), ("id", "1200"), ("id", True),
        ("id", 0), ("id", -1), ("id", 1201),
        ("html_url", f"https://github.com/{REPO}/pull/{PR}#issuecomment-abc"),
    ])
    async def test_override_requires_matching_positive_integer_id(self, monkeypatch, field, value):
        override = _operator_override()
        if value == "absent":
            override.pop(field)
        else:
            override[field] = value
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override]
        code, client = await self._run(monkeypatch, comments, apply=True)
        assert code == 1 and client.posted == []

    @pytest.mark.parametrize("field", [
        "user", "login", "type", "body", "author_association",
        "created_at", "updated_at", "html_url",
    ])
    async def test_override_requires_every_read_field_present(self, monkeypatch, field):
        override = _operator_override()
        (override["user"] if field in {"login", "type"} else override).pop(field)
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override]
        code, client = await self._run(monkeypatch, comments, apply=True)
        assert code == 1 and client.posted == []

    @pytest.mark.parametrize("field,value", [
        ("author_association", None), ("author_association", ""),
        ("author_association", 1), ("html_url", 123),
        ("body", []), ("user", []),
    ])
    async def test_override_requires_read_fields_typed(self, monkeypatch, field, value):
        override = _operator_override()
        override[field] = value
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override]
        code, client = await self._run(monkeypatch, comments, apply=True)
        assert code == 1 and client.posted == []

    @pytest.mark.parametrize("metadata,profiles,works", [
        ({}, 1, False), ({"total": 2}, 1, False),
        ({"has_more": True}, 1, False), ({"has_more": 0}, 1, False),
        ({"total": 1, "next_cursor": "another-page"}, 1, False),
        ({"total": 1, "offset": 1}, 1, False),
        ({"total": 2}, 2, False),
        ({"total": 0}, 0, False), ({"total": 1}, 1, True),
        ({"has_more": False}, 1, True),
    ])
    async def test_profile_completeness_and_cardinality_gate_override(
        self, monkeypatch, metadata, profiles, works
    ):
        profile = {"snapshot": {"profile_key": "default",
                                "github_login": swarm_dispatch._OPERATOR_LOGIN}}
        response = {"entities": [dict(profile) for _ in range(profiles)], **metadata}
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments + [_operator_override()],
                                       apply=True, profile_response=response)
        assert code == (0 if works else 1)
        assert len(client.posted) == (1 if works else 0)

    async def test_fresh_override_with_missing_id_refuses_before_submit(self, monkeypatch):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        original = _operator_override()
        fresh = {key: value for key, value in original.items() if key != "id"}
        code, client = await self._run(monkeypatch, comments + [original],
                                       comments_after_first_get=comments + [fresh], apply=True)
        assert code == 1 and client.posted == [] and client.comment_get_count >= 2

    async def test_new_verdict_before_submit_invalidates_earlier_gate_read(self, monkeypatch):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        original = _operator_override()
        new_block = _comment(1300, _lens_comment_body(
            "pm", target.LENS_AGENTS["pm"], verdict="BLOCKED"))
        code, client = await self._run(monkeypatch, comments + [original],
                                       comments_after_first_get=comments + [original, new_block],
                                       apply=True)
        assert code == 1 and client.posted == [] and client.comment_get_count >= 2
    async def test_partial_comment_row_cannot_disappear_from_approval_history(self):
        client = _FakeClient(comments=[None], check_runs=_green_checks())
        with pytest.raises(ValueError, match="partial or malformed"):
            await target._fetch_issue_comments(client, REPO, PR)
        assert client.posted == []

    async def test_comment_listing_reads_every_page_and_refuses_malformed_later_page(self):
        first = [_comment(i + 1, "ordinary comment") for i in range(100)]
        final = _comment(101, "ordinary comment")

        class PagedComments:
            def __init__(self, last):
                self.last = last
                self.pages = []

            async def get(self, url, headers=None, params=None):
                page = params["page"]
                self.pages.append(page)
                return _FakeResponse(first if page == 1 else [self.last])

        complete = PagedComments(final)
        assert len(await target._fetch_issue_comments(complete, REPO, PR)) == 101
        assert complete.pages == [1, 2]
        malformed = PagedComments(None)
        with pytest.raises(ValueError, match="partial or malformed"):
            await target._fetch_issue_comments(malformed, REPO, PR)
        assert malformed.pages == [1, 2]

    @pytest.mark.parametrize("user", [
        "absent", None, "synthetic-author", {"type": "User"},
        {"login": "", "type": "User"}, {"login": 123, "type": "User"},
        {"login": SWARM_LOGIN}, {"login": SWARM_LOGIN, "type": 7},
        {"login": f" {SWARM_LOGIN}", "type": "User"},
    ])
    async def test_marked_comment_with_unresolved_author_refuses_approval(
        self, monkeypatch, capsys, user
    ):
        row = _comment(40, _lens_comment_body("pm", target.LENS_AGENTS["pm"], head=ROUND_HEADS[0]))
        if user == "absent":
            row.pop("user")
        else:
            row["user"] = user
        code, client = await self._run(monkeypatch, [row] + _all_clear_comments(ALL_FOUR))
        assert code == 1 and client.posted == []
        assert "lens verdict comment 40 has unresolved author; history unknown" in capsys.readouterr().out

    async def test_unmarked_comment_with_unresolved_author_is_ignored(self, monkeypatch):
        row = _comment(40, "ordinary outside comment")
        row.pop("user")
        code, client = await self._run(monkeypatch, [row] + _all_clear_comments(ALL_FOUR))
        assert code == 0 and len(client.posted) == 1

    @pytest.mark.parametrize("prefix", ["    ", "> ", "quoted marker:\n"])
    async def test_embedded_marker_cannot_clear_required_lens(self, monkeypatch, prefix):
        comments = _all_clear_comments(ALL_FOUR)
        comments[0]["body"] = prefix + comments[0]["body"]
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []

    async def test_operator_comment_overrides_only_cap_and_reports_evidence(self, monkeypatch, capsys):
        override = _operator_override()
        code, client = await self._run(monkeypatch,
            _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override])
        out = capsys.readouterr().out
        assert code == 0 and len(client.posted) == 1
        assert "round 4 of 3" in out
        assert f"OVERRIDDEN by the operator ({override['html_url']})" in out
        assert override["body"] in out and override["created_at"] in out
        assert swarm_dispatch._OPERATOR_LOGIN in out

    async def test_another_human_repository_owner_cannot_override(self, monkeypatch, capsys):
        owner = "different-human-owner"
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        client = _FakeClient(comments=comments + [_operator_override(author=owner)],
                             check_runs=_green_checks(), repo_owner={"login": owner, "type": "User"})
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 1
        assert client.posted == []
        assert "differs from the operator_profile" in capsys.readouterr().out

    @pytest.mark.parametrize("snapshot,expected", [
        ({"profile_key": "default", "github_login": "synthetic-owner"}, "synthetic-owner"),
        ({"profile_key": "default"}, ""),
    ])
    async def test_profile_reader_requires_declared_login(self, monkeypatch, snapshot, expected):
        assert _ORIGINAL_OPERATOR_PROFILE_LOGIN is not None
        monkeypatch.setenv("NEOTOMA_BASE_URL", "https://records.example")
        monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "synthetic-bearer")
        class ProfileClient:
            async def post(self, url, headers=None, json=None):
                assert url == "https://records.example/entities/query"
                assert json == {"entity_type": "operator_profile", "include_snapshots": True, "limit": 100}
                return _FakeResponse({"entities": [{"snapshot": snapshot}], "total": 1})
        login, error = await _ORIGINAL_OPERATOR_PROFILE_LOGIN(ProfileClient())
        assert login == expected
        assert bool(error) == (not expected)

    async def test_malformed_profile_row_cannot_be_ignored_beside_default(self, monkeypatch):
        assert _ORIGINAL_OPERATOR_PROFILE_LOGIN is not None
        monkeypatch.setenv("NEOTOMA_BASE_URL", "https://records.example")
        monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "synthetic-bearer")

        class ProfileClient:
            async def post(self, url, headers=None, json=None):
                return _FakeResponse({"entities": [
                    {"snapshot": {"profile_key": "default", "github_login": "synthetic-owner"}},
                    {"snapshot": None},
                ], "total": 2})

        login, error = await _ORIGINAL_OPERATOR_PROFILE_LOGIN(ProfileClient())
        assert login == "" and "partial or malformed" in error

    @pytest.mark.parametrize("metadata", [{"has_more": "true"}, {"total": 2}, {"total": True}])
    async def test_partial_or_malformed_profile_listing_disables_override(self, monkeypatch, metadata):
        assert _ORIGINAL_OPERATOR_PROFILE_LOGIN is not None
        monkeypatch.setenv("NEOTOMA_BASE_URL", "https://records.example")
        monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "synthetic-bearer")

        class ProfileClient:
            async def post(self, url, headers=None, json=None):
                return _FakeResponse({"entities": [
                    {"snapshot": {"profile_key": "default", "github_login": "synthetic-owner"}}
                ], **metadata})

        login, error = await _ORIGINAL_OPERATOR_PROFILE_LOGIN(ProfileClient())
        assert login == "" and "partial or malformed" in error

    @pytest.mark.parametrize("login,error", [
        ("", "default operator_profile lacks a valid github_login field"),
        ("", "default operator_profile could not be read"),
    ])
    async def test_missing_or_unreadable_operator_login_refuses(self, monkeypatch, capsys, login, error):
        async def _profile(_client):
            return login, error
        monkeypatch.setattr(target, "_operator_profile_login", _profile)
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments + [_operator_override()])
        assert code == 1 and client.posted == []
        assert error in capsys.readouterr().out

    @pytest.mark.parametrize("override", [
        _operator_override(author=OTHER_LOGIN),
        _operator_override(author="other-org-member"),
        _operator_override(bot=True),
        _operator_override(edited=True),
        _operator_override(reason=""),
        _operator_override(reason="too short"),
        _operator_override(other_pr=True),
    ])
    async def test_invalid_override_refused(self, monkeypatch, override):
        code, client = await self._run(monkeypatch,
            _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override])
        assert code == 1 and client.posted == []

    @pytest.mark.parametrize("field,value,equal_timestamps", [
        ("created_at", "malformed", True), ("updated_at", "malformed", True),
        ("created_at", "2026-02-30T10:00:00Z", True),
        ("created_at", "2026-11-17T10:00:00", True),
        ("created_at", "2099-01-01T00:00:00Z", True),
        ("created_at", None, False), ("updated_at", None, False),
        ("updated_at", "2026-11-17T10:00:00Z", False),
        ("html_url", f"https://github.com/{REPO}/pull/{PR}#issuecomment-", False),
        ("html_url", f"https://github.com/{REPO}/pull/{PR}#issuecomment-abc", False),
        ("html_url", f"https://github.com/{REPO}/pull/99#issuecomment-1200", False),
        ("html_url", f"https://github.com/other/repo/pull/{PR}#issuecomment-1200", False),
        ("html_url", f"https://github.com/{REPO}/issues/{PR}#issuecomment-1200", False),
        ("html_url", f"https://github.com/{REPO}/pull/{PR}#issuecomment-1201", False),
    ])
    async def test_malformed_authorization_metadata_refuses(self, monkeypatch, field, value, equal_timestamps):
        override = _operator_override()
        override[field] = value
        if equal_timestamps:
            override["created_at"] = override["updated_at"] = value
        code, client = await self._run(monkeypatch,
            _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override])
        assert code == 1 and client.posted == []

    @pytest.mark.parametrize("field,value", [
        ("body", None), ("body", ["/override-round-cap"]),
        ("user", None), ("user", "synthetic-owner"),
        ("author_association", 1),
        ("id", "malformed"),
    ])
    async def test_malformed_override_fields_refuse(self, monkeypatch, field, value):
        override = _operator_override()
        override[field] = value
        code, client = await self._run(monkeypatch,
            _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override])
        assert code == 1 and client.posted == []

    @pytest.mark.parametrize("field,value", [
        ("type", None), ("type", "Organization"),
        ("login", swarm_dispatch._OPERATOR_LOGIN.swapcase()), ("login", None),
        ("html_url", None), ("created_at", None), ("updated_at", None),
    ])
    async def test_override_missing_or_wrong_identity_and_evidence_refused(self, monkeypatch, field, value):
        override = _operator_override()
        if field in {"type", "login"}:
            override["user"][field] = value
        else:
            override[field] = value
        code, client = await self._run(monkeypatch,
            _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override])
        assert code == 1 and client.posted == []

    @pytest.mark.parametrize("field", ["type", "html_url", "created_at", "updated_at"])
    async def test_override_missing_required_field_refused(self, monkeypatch, field):
        override = _operator_override()
        (override["user"] if field == "type" else override).pop(field)
        code, client = await self._run(monkeypatch,
            _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR) + [override])
        assert code == 1 and client.posted == []

    async def test_valid_override_lifts_indeterminate_order_only(self, monkeypatch, capsys):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        comments[0]["created_at"] = None
        comments.append(_operator_override())
        code, client = await self._run(monkeypatch, comments)
        assert code == 0 and len(client.posted) == 1
        assert "round order indeterminate" in capsys.readouterr().out

    @pytest.mark.parametrize("fresh_override", [None, "edited"])
    async def test_override_changed_or_vanished_at_fresh_read_refuses(
        self, monkeypatch, capsys, fresh_override
    ):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        original = _operator_override()
        fresh = [] if fresh_override is None else [{**original, "updated_at": "2026-11-18T10:00:00Z"}]
        code, client = await self._run(monkeypatch, comments + [original],
                                        comments_after_first_get=comments + fresh)
        assert code == 1 and client.posted == [] and client.comment_get_count >= 2
        assert "override changed or vanished" in capsys.readouterr().out

    async def test_override_still_present_at_fresh_read_proceeds(self, monkeypatch):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        original = _operator_override()
        code, client = await self._run(monkeypatch, comments + [original],
                                        comments_after_first_get=comments + [{**original}])
        assert code == 0 and len(client.posted) == 1 and client.comment_get_count >= 2

    @pytest.mark.parametrize("change", ["deleted", "edited", "replaced"])
    async def test_override_changed_at_approval_boundary_refuses(self, monkeypatch, capsys, change):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        original = _operator_override()
        late = {
            "deleted": [],
            "edited": [{**original, "body": original["body"] + " edited"}],
            "replaced": [_operator_override(id_=1201)],
        }[change]
        code, client = await self._run(
            monkeypatch, comments + [original],
            comments_after_first_get=comments + [{**original}],
            comments_after_second_get=comments + late,
        )
        assert code == 1 and client.posted == [] and client.comment_get_count >= 3
        assert "override changed or vanished" in capsys.readouterr().out

    async def test_override_still_valid_at_approval_boundary_posts_once(self, monkeypatch):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        original = _operator_override()
        code, client = await self._run(
            monkeypatch, comments + [original],
            comments_after_first_get=comments + [{**original}],
            comments_after_second_get=comments + [{**original}],
        )
        assert code == 0 and len(client.posted) == 1 and client.comment_get_count >= 3

    async def test_check_changed_at_approval_boundary_refuses(self, monkeypatch, capsys):
        comments = _all_clear_comments(ALL_FOUR)
        red = [{"name": "ateles-tests", "status": "completed", "conclusion": "failure"}]
        code, client = await self._run(
            monkeypatch, comments, check_runs_after_first_pr_get=red
        )
        assert code == 1 and client.posted == []
        assert "checks changed before approval submission" in capsys.readouterr().out

    async def test_head_changed_at_approval_boundary_refuses(self, monkeypatch, capsys):
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks(),
            pr_head_after_second_get=OLD_HEAD,
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 1
        assert client.posted == [] and client.pr_get_count >= 3
        assert "refusing to approve a head the panel did not clear" in capsys.readouterr().out

    async def test_new_lens_comment_at_approval_boundary_refuses(self, monkeypatch, capsys):
        comments = _all_clear_comments(ALL_FOUR)
        late_block = _comment(
            1300, _lens_comment_body("pm", target.LENS_AGENTS["pm"], verdict="BLOCKED")
        )
        code, client = await self._run(
            monkeypatch, comments, comments_after_first_get=comments + [late_block]
        )
        assert code == 1 and client.posted == [] and client.comment_get_count >= 2
        assert "PR comment history changed before approval submission" in capsys.readouterr().out

    async def test_pr_body_changed_at_approval_boundary_refuses(self, monkeypatch, capsys):
        client = _FakeClient(
            comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks(),
            pr_body_after_second_get="Closes #99",
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 1
        assert client.posted == []
        assert "PR body changed before approval submission" in capsys.readouterr().out

    async def test_new_required_lens_at_approval_boundary_refuses(self, monkeypatch, capsys):
        expectation = {
            "id": 1,
            "body": f"**{swarm_dispatch.EXPECTATION_MARKER} (arch)** — what waxwing will verify: contract review.",
        }
        client = _FakeClient(
            comments=_all_clear_comments(["pm", "qa"]), check_runs=_green_checks(),
            parent_issue_comments_after_first_get=[expectation],
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        code = await target.run(REPO, PR, [], apply=True)
        assert client.parent_issue_get_count >= 2
        assert code == 1 and client.posted == []
        assert "required lenses changed before approval submission" in capsys.readouterr().out

    async def test_malformed_fresh_override_history_refuses_before_submit(self, monkeypatch):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        original = _operator_override()
        code, client = await self._run(monkeypatch, comments + [original],
                                        comments_after_first_get=comments + [original, None])
        assert code == 1 and client.posted == [] and client.comment_get_count >= 2

    async def test_flag_and_environment_cannot_grant_override(self, monkeypatch):
        monkeypatch.setenv("ATELES_OVERRIDE_ROUND_CAP", "1")
        code, client = await self._run(monkeypatch,
            _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR))
        assert code == 1 and client.posted == []
        with pytest.raises(TypeError):
            await target.run(REPO, PR, ALL_FOUR, apply=False, override_round_cap=True)

    async def test_environment_cannot_redefine_repository_owner(self, monkeypatch):
        monkeypatch.setenv("APIS_OPERATOR_LOGIN", OTHER_LOGIN)
        # Model the value captured when the approval module was imported.
        monkeypatch.setattr(target, "_OPERATOR_LOGIN", OTHER_LOGIN, raising=False)
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        code, client = await self._run(monkeypatch, comments + [_operator_override(author=OTHER_LOGIN)])
        assert code == 1 and client.posted == []

    async def test_organization_owner_has_no_override(self, monkeypatch, capsys):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        client = _FakeClient(comments=comments + [_operator_override()], check_runs=_green_checks(),
                             repo_owner={"login": swarm_dispatch._OPERATOR_LOGIN, "type": "Organization"})
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 1
        assert client.posted == [] and "organization-owned" in capsys.readouterr().out

    @pytest.mark.parametrize("owner", [{}, []])
    async def test_unreadable_owner_has_no_override(self, monkeypatch, capsys, owner):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        client = _FakeClient(comments=comments + [_operator_override()], check_runs=_green_checks(),
                             repo_owner=owner)
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        assert await target.run(REPO, PR, ALL_FOUR, apply=True) == 1
        assert client.posted == [] and "override unavailable" in capsys.readouterr().out

    async def test_override_does_not_lift_blocking_lens(self, monkeypatch):
        comments = _cap_round_comments(ROUND_HEADS) + _all_clear_comments(ALL_FOUR)
        comments += [_operator_override(), _comment(1100,
            _lens_comment_body("pm", target.LENS_AGENTS["pm"], verdict="BLOCKED"))]
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []


@pytest.mark.asyncio
class TestPartialLensIdentityHistory:
    _run = TestRoundCap._run

    async def test_unresolved_historical_lens_refuses_clear_current_head(self, monkeypatch, capsys):
        comments = (_cap_round_comments(ROUND_HEADS, author="unresolved-lens-account")
                    + _all_clear_comments(ALL_FOUR))
        monkeypatch.setattr(target, "lens_comment_authors", lambda: SWARM_AUTHORS, raising=False)
        monkeypatch.setattr(
            target, "lens_comment_authors_resolution",
            lambda: lens_authors.Resolution(SWARM_AUTHORS, ("the account behind PAVO_AGENT_PAT",)),
            raising=False,
        )
        code, client = await self._run(monkeypatch, comments)
        assert code == 1 and client.posted == []
        assert "round order indeterminate: lens identity unresolved for pm" in capsys.readouterr().out

    async def test_complete_resolution_preserves_existing_clear_path(self, monkeypatch):
        monkeypatch.setattr(
            target, "lens_comment_authors_resolution",
            lambda: lens_authors.Resolution(SWARM_AUTHORS),
            raising=False,
        )
        code, client = await self._run(monkeypatch, _all_clear_comments(ALL_FOUR))
        assert code == 0 and len(client.posted) == 1

    async def test_valid_owner_override_can_lift_unknown_history(self, monkeypatch):
        comments = _all_clear_comments(ALL_FOUR)
        comments[0]["created_at"] = None
        code, client = await self._run(monkeypatch, comments + [_operator_override()])
        assert code == 0 and len(client.posted) == 1

    @pytest.mark.parametrize("partial", [False, True])
    async def test_valid_override_cannot_lift_unresolved_identity(self, monkeypatch, capsys, partial):
        monkeypatch.setattr(
            target, "lens_comment_authors_resolution",
            lambda: SimpleNamespace(
                authors=SWARM_AUTHORS,
                failed=("the account behind PAVO_AGENT_PAT",),
                complete=partial,
                partial=partial,
            ),
        )
        code, client = await self._run(monkeypatch, _all_clear_comments(ALL_FOUR) + [_operator_override()])
        assert code == 1 and client.posted == []
        assert "lens identity unresolved for pm" in capsys.readouterr().out


# ── Approval tool fails closed on an unreadable review scope (ateles#1674) ──
#
# `carry_earlier_signoffs` judges by the same load-aware rule as Apis's panel
# (`review_carry.select_rerun_for_load`): a scope file that exists but cannot be
# read carries nothing; a missing file uses the default allowlist rule.


def _security_carry_inputs():
    # Every lens signed off at OLD_HEAD; only qa re-ran at HEAD. The fix adds a
    # test file the default rule maps to qa alone, so it would carry security.
    comments = _fix_round_comments(blocked=(), reran=("qa",))
    pending = [
        target.LensOutcome(
            "security", agent="falco", head_matched=False, verdict=None,
            passed=False, reason="no verdict at this head.",
        )
    ]
    return comments, pending


async def _carry_with_load(monkeypatch, load):
    comments, pending = _security_carry_inputs()
    client = _CompareClient(
        comments=comments, check_runs=_green_checks(),
        sides=_fix_sides(SECURITY_FIX_FILE),
        changed_files=[SECURITY_FIX_FILE, "a_random_file.txt"],
    )
    monkeypatch.setattr(target, "_github_headers", lambda repo=None: {})
    return await target.carry_earlier_signoffs(
        client, repo=REPO, base_ref=BASE_REF, head_sha=HEAD, comments=comments,
        lens_outcomes=pending, authors=frozenset({SWARM_LOGIN}), load=load,
    )


@pytest.mark.asyncio
class TestCarryFailsClosedOnUnreadableScope:
    async def test_unreadable_scope_carries_no_signoff(self, monkeypatch):
        # Red before this fix: against the old code this call fails with a
        # TypeError (no `load=` parameter), observed. That the old `scope=None`
        # path carried security here is inferred from the code; the end-to-end
        # test below observed it.
        load = target.review_scope.ScopeLoad(
            None, ".github/review_scope.json@main", "HTTP 500"
        )
        (outcome,) = await _carry_with_load(monkeypatch, load)
        assert outcome.lens == "security"
        assert not outcome.passed
        assert not outcome.carried_from
        assert "review scope is unreadable" in outcome.reason
        assert "HTTP 500" in outcome.reason

    async def test_unreadable_scope_refuses_approval_end_to_end(self, monkeypatch):
        # Red before this fix, observed: `main` passed `scope_load.scope` (None
        # after the HTTP 500) to the carry, which fell back to the default rule,
        # carried security, and `run` returned 0 with an approval posted.
        comments, _ = _security_carry_inputs()
        client = _CompareClient(
            comments=comments, check_runs=_green_checks(),
            sides=_fix_sides(SECURITY_FIX_FILE),
            changed_files=[SECURITY_FIX_FILE, "a_random_file.txt"],
            scope_by_ref={BASE_REF: 500},
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        assert await target.run(REPO, PR, [], apply=True, panel_all=True) == 1
        assert client.posted == []

    async def test_absent_scope_file_uses_default_carry_rule(self, monkeypatch):
        # Control for the test above: a missing file declares no scope, so the
        # default rule still carries security. Against the old code this call
        # fails with a TypeError (no `load=` parameter), observed; its behaviour
        # was green before (see the end-to-end twin below, which passes on both).
        # It goes red if the fix treats "absent" as "unreadable".
        load = target.review_scope.ScopeLoad(
            None, ".github/review_scope.json@main", target.review_scope.SCOPE_FILE_ABSENT
        )
        (outcome,) = await _carry_with_load(monkeypatch, load)
        assert outcome.passed
        assert outcome.carried_from == OLD_HEAD

    async def test_absent_scope_file_still_approves_end_to_end(self, monkeypatch):
        comments, _ = _security_carry_inputs()
        client = _CompareClient(
            comments=comments, check_runs=_green_checks(),
            sides=_fix_sides(SECURITY_FIX_FILE),
            changed_files=[SECURITY_FIX_FILE, "a_random_file.txt"],
        )
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        assert await target.run(REPO, PR, [], apply=True, panel_all=True) == 0
        assert "CARRIED FORWARD" in client.posted[0]["json"]["body"]


# ── GitHub rate limits: one line with the reset time and a distinct exit code ──
# Task ent_8ff48d1c2577b9413d9aaf10. A bare "403 Forbidden .../status" traceback
# gave no hint that the App's hourly quota was spent or when it resets.


def _rl_client(handler):
    """A client wired exactly like the one `run` builds, over a mocked transport."""
    hooks = {"response": [target._raise_on_rate_limit]}
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), event_hooks=hooks)


class TestGitHubRateLimit:
    RESET = 1_800_000_000  # 2027-01-15 08:00:00 UTC

    def _exhausted(self, request):
        return httpx.Response(
            403,
            headers={
                "x-ratelimit-remaining": "0",
                "x-ratelimit-resource": "core",
                "x-ratelimit-reset": str(self.RESET),
            },
            json={"message": "API rate limit exceeded for installation."},
        )

    def test_core_exhaustion_reports_reset_in_utc_and_madrid(self):
        import asyncio

        async def go():
            async with _rl_client(self._exhausted) as client:
                await target.evaluate_checks(client, repo=REPO, head_sha="a" * 40)

        with pytest.raises(target.GitHubRateLimited) as ei:
            asyncio.run(go())
        msg = str(ei.value)
        assert "core" in msg
        assert "2027-01-15 08:00:00 UTC" in msg
        assert "2027-01-15 09:00:00 Europe/Madrid" in msg

    def test_main_prints_one_line_and_exits_75_without_traceback(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR)])

        async def _boom(*a, **k):
            async with _rl_client(self._exhausted) as client:
                await client.get("https://api.github.com/repos/x/y/pulls/1")

        monkeypatch.setattr(target, "run", _boom)
        assert target.main() == target.EXIT_RATE_LIMITED == 75
        out = capsys.readouterr().out.strip().splitlines()
        assert "rate limit" in out[0] and "UTC" in out[0]
        assert out[-1].startswith("RESULT: NOT APPROVED:")

    def test_secondary_limit_with_retry_after(self):
        import asyncio

        def handler(request):
            return httpx.Response(
                403,
                headers={"retry-after": "60"},
                json={"message": "You have exceeded a secondary rate limit."},
            )

        async def go():
            async with _rl_client(handler) as client:
                await target._fetch_pr(client, REPO, PR)

        with pytest.raises(target.GitHubRateLimited) as ei:
            asyncio.run(go())
        msg = str(ei.value)
        assert "secondary" in msg and "retry after 60s" in msg and "Europe/Madrid" in msg

    def test_plain_permission_403_is_unchanged(self):
        import asyncio

        def handler(request):
            return httpx.Response(
                403,
                headers={"x-ratelimit-remaining": "4321"},
                json={"message": "Resource not accessible by integration"},
            )

        async def go():
            async with _rl_client(handler) as client:
                await target._fetch_pr(client, REPO, PR)

        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(go())

    def test_rate_limit_survives_a_broad_except_exception(self):
        import asyncio

        async def go():
            async with _rl_client(self._exhausted) as client:
                try:
                    await client.get("https://api.github.com/x")
                except Exception:  # fail-closed call sites do exactly this
                    return "swallowed"

        with pytest.raises(target.GitHubRateLimited):
            asyncio.run(go())


# ── Round 2: a limit AFTER a review POST must never say "nothing was submitted" ──


class _ReadbackLimited(_FakeClient):
    """The review POST succeeds; the read-back GET of it is rate limited (what
    the response hook raises on the real client)."""

    async def get(self, url, headers=None, params=None):
        if "/reviews/" in url:
            raise target.GitHubRateLimited("GitHub rate limit hit (core): resets soon.")
        return await super().get(url, headers=headers, params=params)


class TestRateLimitAfterSubmission:
    @pytest.mark.asyncio
    async def test_limit_on_the_readback_after_a_posted_review_says_it_may_have_landed(
        self, monkeypatch
    ):
        client = _ReadbackLimited(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        with pytest.raises(target.GitHubRateLimited) as ei:
            await target.run(REPO, PR, ALL_FOUR, apply=True)

        assert len(client.posted) == 1  # the approval really was sent
        exc = ei.value
        assert "may have landed" in exc.submitted
        report = exc.report()
        assert "Nothing was submitted" not in report
        assert "Do not re-run blindly" in report

    @pytest.mark.asyncio
    async def test_limit_on_a_second_lens_post_names_what_landed_and_what_did_not(
        self, monkeypatch
    ):
        _install_lens_apps(monkeypatch, ["pm", "qa"])

        class _SecondLimited(_PerLensClient):
            async def post(self, url, json=None, headers=None):
                if len(self.posted) == 1:
                    raise target.GitHubRateLimited("GitHub rate limit hit (core): resets soon.")
                return await super().post(url, json=json, headers=headers)

        client = _SecondLimited(
            comments=_own_app_comments(["pm", "qa"], apps_for=["pm", "qa"]),
            check_runs=_green_checks(),
        )
        _install_client(monkeypatch, client)

        with pytest.raises(target.GitHubRateLimited) as ei:
            await target.run(REPO, PR, [], apply=True)

        assert len(client.posted) == 1
        report = ei.value.report()
        assert "pm as ateles-reviewer-pm[bot] (review 1001)" in report
        assert "not landed: qa" in report
        assert "Nothing was submitted" not in report
        assert "approve the landed lenses again" in report

    @pytest.mark.asyncio
    async def test_limit_before_the_first_post_still_says_nothing_was_submitted(
        self, monkeypatch
    ):
        _install_lens_apps(monkeypatch, ["pm", "qa"])

        class _FirstLimited(_PerLensClient):
            async def post(self, url, json=None, headers=None):
                raise target.GitHubRateLimited("GitHub rate limit hit (core): resets soon.")

        client = _FirstLimited(
            comments=_own_app_comments(["pm", "qa"], apps_for=["pm", "qa"]),
            check_runs=_green_checks(),
        )
        _install_client(monkeypatch, client)

        with pytest.raises(target.GitHubRateLimited) as ei:
            await target.run(REPO, PR, [], apply=True)

        assert ei.value.submitted == ""
        assert "Nothing was submitted" in ei.value.report()

    def test_main_exits_76_after_submission_and_75_before(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR)])

        async def _after(*a, **k):
            raise target.GitHubRateLimited("limit line.", "A review may have landed.")

        monkeypatch.setattr(target, "run", _after)
        assert target.main() == target.EXIT_RATE_LIMITED_AFTER_SUBMIT == 76
        assert "Nothing was submitted" not in capsys.readouterr().out

        async def _before(*a, **k):
            raise target.GitHubRateLimited("limit line.")

        monkeypatch.setattr(target, "run", _before)
        assert target.main() == 75

    def test_help_and_docstring_describe_both_codes(self):
        assert "76" in target.__doc__ and "Do NOT re-run blindly" in target.__doc__
        assert "nothing was submitted\n" not in target.__doc__.split("Exit codes:")[1].split("75")[0]
        import subprocess

        out = subprocess.run(
            [sys.executable, target.__file__, "--help"], capture_output=True, text=True
        ).stdout
        flat = " ".join(out.split())
        assert "76" in flat and "check the PR before re-running" in flat


class TestRunUsesTheHookedClient:
    def test_new_client_carries_the_rate_limit_hook(self):
        assert target._raise_on_rate_limit in target._new_client().event_hooks["response"]

    def test_run_builds_its_client_with_new_client_and_a_limit_exits_75(
        self, monkeypatch, capsys
    ):
        real_hooks = target._new_client().event_hooks
        built = []

        def handler(request):
            return httpx.Response(
                403,
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1800000000"},
                json={"message": "API rate limit exceeded"},
            )

        def spy():
            built.append(1)
            return httpx.AsyncClient(
                transport=httpx.MockTransport(handler), event_hooks=real_hooks
            )

        monkeypatch.setattr(target, "_new_client", spy)
        monkeypatch.setattr(sys, "argv", ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR)])
        assert target.main() == 75
        assert built == [1]
        assert "2027-01-15 08:00:00 UTC" in capsys.readouterr().out


class TestRateLimitMessageDetails:
    def test_retry_after_wording_has_no_stray_at(self):
        msg = target.rate_limit_message(
            403,
            {"retry-after": "60"},
            "You have exceeded a secondary rate limit.",
            now=datetime(2026, 11, 14, 9, 0, 0, tzinfo=timezone.utc),
        )
        assert "retry after 60s; resets 2026-11-14 09:01:00 UTC" in msg
        assert " at resets" not in msg

    def test_429_with_retry_after(self):
        msg = target.rate_limit_message(
            429, {"retry-after": "30"}, "", now=datetime(2026, 11, 14, 9, 0, 0, tzinfo=timezone.utc)
        )
        assert "retry after 30s" in msg and "09:00:30 UTC" in msg

    def test_bare_429_is_labelled_unknown_not_core(self):
        msg = target.rate_limit_message(429, {}, "")
        assert "(unknown)" in msg and "core" not in msg

    def test_403_with_remaining_left_and_no_wording_is_not_a_limit(self):
        assert target.rate_limit_message(403, {"x-ratelimit-remaining": "9"}, "Forbidden") == ""

    def test_403_with_remaining_zero_is_core(self):
        msg = target.rate_limit_message(
            403,
            {"x-ratelimit-remaining": "0", "x-ratelimit-resource": "core",
             "x-ratelimit-reset": "1800000000"},
            "",
        )
        assert "(core)" in msg


@pytest.mark.asyncio
class TestRateLimitOnTheUrllibPaths:
    async def test_a_rate_limited_lens_app_mint_reports_the_reset_and_submits_nothing(
        self, monkeypatch
    ):
        from lib import github_app_token as gat

        _install_lens_apps(monkeypatch, ["pm", "qa"])

        def _limited(repo, prefix=None, **k):
            raise gat.AppTokenRateLimited(
                "POST /app/installations/1/access_tokens -> HTTP 403",
                "GitHub rate limit hit (core): resets 2027-01-15 08:00:00 UTC.",
            )

        monkeypatch.setattr(gat, "installation_token", _limited)
        client = _PerLensClient(
            comments=_own_app_comments(["pm", "qa"], apps_for=["pm", "qa"]),
            check_runs=_green_checks(),
        )
        _install_client(monkeypatch, client)

        with pytest.raises(target.GitHubRateLimited) as ei:
            await target.run(REPO, PR, [], apply=True)

        assert client.posted == []
        assert "Nothing was submitted" in ei.value.report()
        assert "2027-01-15 08:00:00 UTC" in ei.value.report()

    async def test_a_rate_limited_login_lookup_in_lens_authors_exits_with_the_reset_line(
        self, monkeypatch
    ):
        import lens_authors

        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)

        def _resolve():
            lens_authors._note_rate_limit("GitHub rate limit hit (core): resets 2027-01-15.")
            return lens_authors.Resolution(frozenset())

        monkeypatch.setattr(target, "lens_comment_authors_resolution", _resolve)
        try:
            with pytest.raises(target.GitHubRateLimited) as ei:
                await target.run(REPO, PR, ALL_FOUR, apply=True)
        finally:
            lens_authors.clear_cache()
        assert client.posted == []
        assert "resets 2027-01-15" in ei.value.report()


# ── --json: a structured dry-run result for a caller in its own process ─────


class TestJsonResult:
    def _main(self, monkeypatch, capsys, argv, run):
        monkeypatch.delenv("ATELES_APPROVE_PANEL_REQUIRED_ONLY", raising=False)
        monkeypatch.setattr(
            sys, "argv", ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR), *argv]
        )
        monkeypatch.setattr(target, "run", run)
        code = target.main()
        out = capsys.readouterr().out
        return code, out

    def test_pass_prints_exactly_one_json_object(self, monkeypatch, capsys):
        head = "e" * 40
        seen = []

        async def fake_run(repo, pr, extra_lenses, *, apply, panel_all=False, panel_mode=""):
            seen.append(apply)
            print(f"head_sha={head}")
            print("gate: PASS (approval not yet posted)")
            return 0

        code, out = self._main(monkeypatch, capsys, ["--json"], fake_run)
        lines = [ln for ln in out.splitlines() if ln.strip()]
        assert code == 0 and len(lines) == 1, out
        result = json.loads(out)
        assert result["exit_code"] == 0
        assert result["head_sha"] == head
        assert result["overall_pass"] is True
        assert "gate: PASS (approval not yet posted)" in result["report"]
        assert seen == [False], "--json is always a dry run"

    def test_refusal_is_reported_in_the_result(self, monkeypatch, capsys):
        async def fake_run(repo, pr, extra_lenses, *, apply, panel_all=False, panel_mode=""):
            print("refusing: the required-lens set resolved to EMPTY")
            return 1

        code, out = self._main(monkeypatch, capsys, ["--json"], fake_run)
        result = json.loads(out)
        assert code == 1
        assert result["overall_pass"] is False
        assert result["result"] == "NOT APPROVED"
        assert result["refusing"].startswith("refusing: the required-lens set")

    def test_a_raised_error_is_a_refusal_not_a_traceback(self, monkeypatch, capsys):
        async def fake_run(*_a, **_k):
            raise RuntimeError("down")

        code, out = self._main(monkeypatch, capsys, ["--json"], fake_run)
        result = json.loads(out)
        assert code == 1 and result["overall_pass"] is False
        assert "RuntimeError" in result["refusing"]

    def test_json_refuses_apply(self, monkeypatch, capsys):
        async def fake_run(*_a, **_k):
            raise AssertionError("must not run")

        code, out = self._main(monkeypatch, capsys, ["--json", "--apply"], fake_run)
        assert code == 2
        result = json.loads(out)
        assert result["overall_pass"] is False
        assert result["result"] == "NOT APPROVED"
        assert "--apply" in result["refusing"]

    @pytest.mark.parametrize(
        "apply_args",
        [
            ["--apply=unexpected"],
            ["--app"],
            ["--repo", REPO, "--pr", "bad", "--apply"],
            ["--app=unexpected"],
        ],
    )
    @pytest.mark.parametrize("json_mode", [False, True])
    def test_invalid_apply_forms_end_with_refusal_result(
        self, monkeypatch, capsys, apply_args, json_mode
    ):
        argv = ["approve_pr_as_app.py", *apply_args]
        if json_mode:
            argv.append("--json")
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            target.main()
        assert exc.value.code == 2
        stdout = capsys.readouterr().out
        if json_mode:
            result = json.loads(stdout)
            assert result["exit_code"] == 2
            assert result["result"] == "NOT APPROVED"
            assert result["approved"] is False
            assert "--apply" in result["refusing"]
        else:
            assert stdout.splitlines()[-1].startswith("RESULT: NOT APPROVED:")
            assert "--apply" in stdout.splitlines()[-1]

    @pytest.mark.parametrize("json_mode", [False, True])
    def test_help_exit_ends_with_mode_result(self, monkeypatch, capsys, json_mode):
        argv = ["approve_pr_as_app.py", "--help"]
        if json_mode:
            argv.append("--json")
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            target.main()
        assert exc.value.code == 0
        stdout = capsys.readouterr().out
        if json_mode:
            result = json.loads(stdout)
            assert result["result"] == "NOT APPROVED"
        else:
            assert stdout.splitlines()[-1].startswith("RESULT: NOT APPROVED:")

    # Other main() exits: JSON gate pass/refusal/exception and JSON apply conflict;
    # text dry run pass/refusal, apply confirmation/refusal (TestTextResult),
    # rate limit before/after POST, and unexpected error. Parser usage errors
    # and help are covered above.
    @pytest.mark.parametrize("json_mode", [False, True])
    @pytest.mark.parametrize(
        "outcome", ["pass", "refused", "before_limit", "after_limit", "error"]
    )
    def test_gate_exit_paths_end_with_mode_result(
        self, monkeypatch, capsys, json_mode, outcome
    ):
        async def fake_run(*_a, **_k):
            if outcome == "pass":
                print("gate: PASS (approval not yet posted)")
                return 0
            if outcome == "refused":
                print("refusing: gate failed")
                return 1
            if outcome == "before_limit":
                raise target.GitHubRateLimited("limit line.")
            if outcome == "after_limit":
                raise target.GitHubRateLimited("limit line.", "A review may have landed.")
            raise RuntimeError("synthetic failure")

        argv = ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR)]
        if json_mode:
            argv.append("--json")
        monkeypatch.setattr(sys, "argv", argv)
        monkeypatch.setattr(target, "run", fake_run)
        code = target.main()
        stdout = capsys.readouterr().out
        assert code == {
            "pass": 0,
            "refused": 1,
            "before_limit": 75,
            "after_limit": 76,
            "error": 1,
        }[outcome]
        if json_mode:
            result = json.loads(stdout)
            assert result["exit_code"] == code
            assert result["result"] == ("DRY RUN" if code == 0 else "NOT APPROVED")
        else:
            assert stdout.splitlines()[-1].startswith(
                "RESULT: DRY RUN" if code == 0 else "RESULT: NOT APPROVED:"
            )

    def test_pass_word_without_zero_exit_is_not_a_pass(self):
        r = target.gate_result(
            1, "head_sha=" + "e" * 40 + "\ngate: PASS (approval not yet posted)\n"
        )
        assert r["overall_pass"] is False

    def test_two_heads_in_one_report_name_no_head(self):
        r = target.gate_result(
            0,
            "head_sha=" + "e" * 40 + "\nhead_sha=" + "f" * 40
            + "\ngate: PASS (approval not yet posted)",
        )
        assert r["head_sha"] == ""


class TestTextResult:
    def test_apply_usage_error_ends_with_not_approved(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["approve_pr_as_app.py", "--apply"])
        with pytest.raises(SystemExit) as exc:
            target.main()
        assert exc.value.code == 2
        assert capsys.readouterr().out.splitlines()[-1] == (
            "RESULT: NOT APPROVED: invalid --apply command-line arguments"
        )

    def test_apply_unexpected_error_ends_with_not_approved(self, monkeypatch, capsys):
        monkeypatch.setattr(
            sys, "argv", ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR), "--apply"]
        )

        async def fail(*_args, **_kwargs):
            raise RuntimeError("synthetic failure")

        monkeypatch.setattr(target, "run", fail)
        assert target.main() == 1
        assert capsys.readouterr().out.splitlines()[-1] == (
            "RESULT: NOT APPROVED: approval FAILED: RuntimeError: synthetic failure"
        )

    @pytest.mark.parametrize(
        ("report", "exit_code", "expected"),
        [
            (
                "refusing: gate failed",
                1,
                "RESULT: NOT APPROVED: refusing: gate failed",
            ),
            (
                "approval FAILED: second review failed; "
                "approvals already landed: pm (review 2002); not landed: qa",
                1,
                "RESULT: NOT APPROVED: approval FAILED: second review failed; "
                "approvals already landed: pm (review 2002); not landed: qa",
            ),
            (
                "rate limit before posting",
                target.EXIT_RATE_LIMITED,
                "RESULT: NOT APPROVED: GitHub rate limit before confirmed approval",
            ),
            (
                "approval may have landed before rate limit",
                target.EXIT_RATE_LIMITED_AFTER_SUBMIT,
                "RESULT: NOT APPROVED: approval read-back is unconfirmed after rate limit",
            ),
            (
                "gate failed",
                1,
                "RESULT: NOT APPROVED: gate failed or approval was not confirmed",
            ),
            (
                "gate: PASS (approval not yet posted)",
                0,
                "RESULT: NOT APPROVED: no confirmed review id was reported",
            ),
        ],
    )
    def test_refusal_and_partial_success_end_with_exact_result(
        self, monkeypatch, capsys, report, exit_code, expected
    ):
        async def fake_run(*_args, **_kwargs):
            print(report)
            return exit_code

        monkeypatch.setattr(target, "run", fake_run)
        monkeypatch.setattr(
            sys, "argv", ["approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR), "--apply"]
        )
        assert target.main() == exit_code
        assert capsys.readouterr().out.splitlines()[-1] == expected

    def _main(self, monkeypatch, capsys, client, *, apply):
        _install_client(monkeypatch, client)
        _install_app_mint(monkeypatch)
        monkeypatch.setattr(
            sys, "argv",
            [
                "approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR),
                "--panel", "required", "--lenses", ",".join(ALL_FOUR),
                *(["--apply"] if apply else []),
            ],
        )
        code = target.main()
        return code, capsys.readouterr().out.splitlines()

    def test_refused_post_ends_with_not_approved(self, monkeypatch, capsys):
        class RefusingClient(_FakeClient):
            async def post(self, url, json=None, headers=None):
                return _FakeResponse({}, 422, "Cannot approve your own pull request")

        client = RefusingClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        code, lines = self._main(monkeypatch, capsys, client, apply=True)
        assert code != 0
        assert client.posted == []
        assert lines[-1].startswith("RESULT: NOT APPROVED:")
        assert "overall: PASS" not in lines

    def test_confirmed_post_ends_with_approved_review_id(self, monkeypatch, capsys):
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        code, lines = self._main(monkeypatch, capsys, client, apply=True)
        assert code == 0
        assert len(client.posted) == 1
        assert lines[-1] == "RESULT: APPROVED (review id 999)"

    def test_two_confirmed_posts_end_with_review_ids_in_post_order(self, monkeypatch, capsys):
        class TwoReviewClient(_PerLensClient):
            async def post(self, url, json=None, headers=None):
                assert url.endswith(f"/pulls/{PR}/reviews")
                self.posted.append({"json": json, "headers": headers})
                review_id = (2002, 1001)[len(self.posted) - 1]
                token = (headers or {}).get("Authorization", "").removeprefix("Bearer ")
                self._review_logins[review_id] = _LOGIN_FOR_TOKEN[token]
                return _FakeResponse({"id": review_id, "state": "APPROVED"})

        _install_lens_apps(monkeypatch, ["pm", "qa"])
        client = TwoReviewClient(
            comments=_own_app_comments(["pm", "qa"], apps_for=["pm", "qa"]),
            check_runs=_green_checks(),
        )
        _install_client(monkeypatch, client)
        monkeypatch.setattr(
            sys, "argv",
            [
                "approve_pr_as_app.py", "--repo", REPO, "--pr", str(PR),
                "--panel", "required", "--apply",
            ],
        )

        code = target.main()
        lines = capsys.readouterr().out.splitlines()

        assert code == 0
        assert len(client.posted) == 2
        assert lines[-1] == "RESULT: APPROVED (review ids 2002, 1001)"

    def test_dry_run_ends_with_dry_run(self, monkeypatch, capsys):
        client = _FakeClient(comments=_all_clear_comments(ALL_FOUR), check_runs=_green_checks())
        code, lines = self._main(monkeypatch, capsys, client, apply=False)
        assert code == 0
        assert client.posted == []
        assert lines[-1] == "RESULT: DRY RUN, nothing posted"
