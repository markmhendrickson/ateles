"""Tests for post_lens_verdict.py — the cross-repo lens verdict poster.

Every GitHub call and every App mint is faked. The posted comment is checked by
the SAME readers the approval tool uses (`swarm_dispatch.lens_own_verdict`,
`sign_off_is_warranted`, `lens_authors.is_swarm_comment`), so a change to what
the gate reads breaks these.

Run: pytest execution/scripts/test_post_lens_verdict.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent
_DAEMON_DIR = _SCRIPTS.parents[0] / "daemons" / "apis"
_REPO_ROOT = _SCRIPTS.parents[1]
for _p in (str(_REPO_ROOT), str(_SCRIPTS), str(_DAEMON_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import lens_authors  # noqa: E402
import post_lens_verdict as target  # noqa: E402
import review_rounds  # noqa: E402
import swarm_dispatch  # noqa: E402
from lib import github_app_token  # noqa: E402

REPO = "owner/private-app"
PR = 9
HEAD = "a" * 40
OTHER_HEAD = "c" * 40
APP_LOGIN = "swarm-app[bot]"
APP_TOKEN = "ghs_fake_installation_token_value"
PAT_VALUE = "ghp_fake_pat_value_for_tests"

GOOD_BODY = "**\U0001f916 Waxwing — Ateles swarm, arch review**\n**SIGNED_OFF**\n\nNo findings.\n"


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class _Client:
    def __init__(self, *, head=HEAD, state="open", merged_at=None, comments=None,
                 pr_status=200, post_status=201, readback_body=None, pat_login="agent-pat-user",
                 author_login=APP_LOGIN, readback_id="unchanged", readback_url="unchanged",
                 response_id="unchanged"):
        self.author_login = author_login
        self.head, self.state, self.merged_at = head, state, merged_at
        self.comments = list(comments or [])
        self.pr_status, self.post_status = pr_status, post_status
        self.readback_body = readback_body
        self.readback_id = readback_id
        self.readback_url = readback_url
        self.response_id = response_id
        self.pat_login = pat_login
        self.writes: list[tuple[str, str, dict]] = []
        self.auth_seen: list[str] = []
        self._last: dict = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def _note(self, headers):
        self.auth_seen.append((headers or {}).get("Authorization", ""))

    def get(self, url, headers=None, params=None):
        self._note(headers)
        if url.endswith("/user"):
            return _Resp({"login": self.pat_login})
        if url.endswith(f"/pulls/{PR}"):
            if self.pr_status >= 400:
                return _Resp({"message": "Not Found"}, self.pr_status)
            return _Resp({"state": self.state, "merged_at": self.merged_at, "head": {"sha": self.head}})
        if url.endswith(f"/issues/{PR}/comments"):
            return _Resp(self.comments if (params or {}).get("page", 1) == 1 else [])
        if "/issues/comments/" in url:
            row = dict(self._last)
            if self.readback_body is not None:
                row["body"] = self.readback_body
            if self.readback_id != "unchanged":
                row["id"] = self.readback_id
            if self.readback_url != "unchanged":
                row["html_url"] = self.readback_url
            return _Resp(row)
        raise AssertionError(f"unexpected GET {url}")

    def _write(self, method, url, headers, json):
        self._note(headers)
        self.writes.append((method, url, json))
        comment_id = int(url.rsplit("/", 1)[1]) if method == "PATCH" else 555 + len(self.writes)
        self._last = {
            "id": comment_id, "body": json["body"],
            "html_url": f"https://github.com/{REPO}/pull/{PR}#issuecomment-{comment_id}",
            "user": {"login": self.author_login, "type": "Bot"},
            "created_at": f"2026-11-17T00:00:{len(self.comments):02d}Z",
        }
        if method == "POST":
            self.comments.append(self._last)
        else:
            for index, row in enumerate(self.comments):
                if row.get("id") == comment_id:
                    self._last["created_at"] = row.get("created_at", self._last["created_at"])
                    self.comments[index] = self._last
                    break
        response = dict(self._last)
        if self.response_id != "unchanged":
            response["id"] = self.response_id
        return _Resp(response, self.post_status)

    def post(self, url, headers=None, json=None):
        return self._write("POST", url, headers, json)

    def patch(self, url, headers=None, json=None):
        return self._write("PATCH", url, headers, json)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in list(__import__("os").environ):
        if name.startswith(("ATELES_APP_", "ATELES_REVIEWER_APP", "ATELES_EXPECTED_LENS_APPS")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(github_app_token, "installation_token", lambda repo=None, *, prefix="": APP_TOKEN)
    monkeypatch.setattr(github_app_token, "bot_login", lambda prefix="": APP_LOGIN)
    monkeypatch.setattr(swarm_dispatch, "lens_comment_authors", lambda: frozenset({APP_LOGIN}))


def _run(monkeypatch, tmp_path, client, *, body=GOOD_BODY, lens="arch", extra=(), capsys=None):
    f = tmp_path / "body.md"
    f.write_text(body, encoding="utf-8")
    monkeypatch.setattr(target, "_new_client", lambda: client)
    head_args = [] if "--head" in extra else ["--head", HEAD]
    argv = ["--repo", REPO, "--pr", str(PR), "--lens", lens, "--body-file", str(f), *head_args, *extra]
    return target.main(argv)


def test_posts_the_marker_and_the_body_as_the_app(monkeypatch, tmp_path, capsys):
    client = _Client()
    assert _run(monkeypatch, tmp_path, client) == 0
    assert len(client.writes) == 1
    method, url, payload = client.writes[0]
    assert method == "POST" and url.endswith(f"/repos/{REPO}/issues/{PR}/comments")
    body = payload["body"]
    assert body.startswith(swarm_dispatch.compose_lens_review_marker("arch", HEAD) + "\n")
    # exactly what the approval tool's own reader clears on
    assert swarm_dispatch.sign_off_is_warranted(body, lens_agent="waxwing")
    probe = {"user": {"login": APP_LOGIN, "type": "Bot"}, "body": body}
    assert lens_authors.is_swarm_comment(probe, frozenset({APP_LOGIN}))
    out = capsys.readouterr().out
    assert "posted:" in out and APP_LOGIN in out


def test_no_token_is_ever_printed_or_posted_in_the_body(monkeypatch, tmp_path, capsys):
    client = _Client()
    assert _run(monkeypatch, tmp_path, client) == 0
    captured = capsys.readouterr()
    assert APP_TOKEN not in captured.out + captured.err
    assert APP_TOKEN not in client.writes[0][2]["body"]
    assert client.auth_seen and all(a == f"Bearer {APP_TOKEN}" for a in client.auth_seen)


def test_the_app_is_the_default_identity_and_never_calls_user(monkeypatch, tmp_path):
    client = _Client()
    seen = []
    orig = client.get

    def spy(url, headers=None, params=None):
        seen.append(url)
        return orig(url, headers=headers, params=params)

    client.get = spy
    assert _run(monkeypatch, tmp_path, client) == 0
    assert not any(u.endswith("/user") for u in seen)


def test_a_head_that_differs_from_the_pr_head_is_refused(monkeypatch, tmp_path, capsys):
    client = _Client(head=OTHER_HEAD)
    assert _run(monkeypatch, tmp_path, client, extra=["--head", HEAD]) == 1
    assert client.writes == []
    assert "not the" in capsys.readouterr().out


def test_a_matching_head_is_accepted(monkeypatch, tmp_path):
    client = _Client()
    assert _run(monkeypatch, tmp_path, client, extra=["--head", HEAD.upper()]) == 0


def test_a_malformed_head_is_refused(monkeypatch, tmp_path):
    client = _Client()
    assert _run(monkeypatch, tmp_path, client, extra=["--head", "abc123"]) == 1
    assert client.writes == []


@pytest.mark.parametrize(
    "word", ["BLOCKED", "REQUEST_CHANGES", "**blocked**", "[BLOCKING] a finding"],
)
def test_a_sign_off_carrying_a_blocking_token_is_refused(monkeypatch, tmp_path, capsys, word):
    body = GOOD_BODY + f"\nThe earlier round said {word} about this.\n"
    client = _Client()
    assert _run(monkeypatch, tmp_path, client, body=body) == 1
    assert client.writes == []
    assert "read it as blocking" in capsys.readouterr().out


@pytest.mark.parametrize("word", ["BLOCKING", "request_changes", "blocked"])
def test_looser_blocking_wording_posts_with_a_warning(monkeypatch, tmp_path, capsys, word):
    body = GOOD_BODY + f"\nThe earlier round said {word} about this.\n"
    client = _Client()
    assert _run(monkeypatch, tmp_path, client, body=body) == 0
    assert len(client.writes) == 1
    assert "warning:" in capsys.readouterr().out


def test_a_clean_sign_off_draws_no_warning(monkeypatch, tmp_path, capsys):
    assert _run(monkeypatch, tmp_path, _Client()) == 0
    assert "warning:" not in capsys.readouterr().out


def test_a_real_block_is_postable(monkeypatch, tmp_path):
    body = (
        "**\U0001f916 Waxwing — Ateles swarm, arch review**\n**BLOCKED**\n\n"
        "[BLOCKING] the contract is broken.\n"
    )
    client = _Client()
    assert _run(monkeypatch, tmp_path, client, body=body) == 0
    assert len(client.writes) == 1


def test_a_body_without_a_readable_verdict_is_refused(monkeypatch, tmp_path, capsys):
    client = _Client()
    assert _run(monkeypatch, tmp_path, client, body="Looks fine to me.\n") == 1
    assert client.writes == []
    assert "fixed position" in capsys.readouterr().out


def test_a_header_naming_another_agent_is_refused(monkeypatch, tmp_path):
    body = GOOD_BODY.replace("Waxwing", "Falco")
    assert _run(monkeypatch, tmp_path, _Client(), body=body) == 1


def test_a_body_opening_with_the_right_marker_is_accepted_once(monkeypatch, tmp_path):
    marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
    client = _Client()
    assert _run(monkeypatch, tmp_path, client, body=marker + "\n" + GOOD_BODY) == 0
    assert client.writes[0][2]["body"].count("review:arch") == 1


def test_a_body_opening_with_a_marker_for_another_head_or_lens_is_refused(monkeypatch, tmp_path):
    for marker in (
        swarm_dispatch.compose_lens_review_marker("arch", OTHER_HEAD),
        swarm_dispatch.compose_lens_review_marker("security", HEAD),
    ):
        client = _Client()
        assert _run(monkeypatch, tmp_path, client, body=marker + "\n" + GOOD_BODY) == 1
        assert client.writes == []


def test_an_identity_the_approval_tool_would_not_read_is_refused(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(swarm_dispatch, "lens_comment_authors", lambda: frozenset({"somebody-else"}))
    client = _Client()
    assert _run(monkeypatch, tmp_path, client) == 1
    assert client.writes == []
    assert "would ignore the comment" in capsys.readouterr().out


def test_a_shared_identity_is_refused_for_a_lens_that_has_its_own_app(monkeypatch, tmp_path):
    scope = lens_authors.LensAppScope(lens_logins=(("arch", "arch-app[bot]"),))
    authors = lens_authors.ScopedAuthors({APP_LOGIN, "arch-app[bot]"}, scope)
    monkeypatch.setattr(swarm_dispatch, "lens_comment_authors", lambda: authors)
    client = _Client()
    assert _run(monkeypatch, tmp_path, client) == 1
    assert client.writes == []


def test_a_second_post_for_the_same_head_edits_in_place(monkeypatch, tmp_path, capsys):
    marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
    existing = {"id": 41, "body": marker + "\n" + GOOD_BODY, "user": {"login": APP_LOGIN, "type": "Bot"}}
    client = _Client(comments=[existing])
    assert _run(monkeypatch, tmp_path, client) == 0
    method, url, _ = client.writes[0]
    assert method == "PATCH" and url.endswith("/issues/comments/41")
    assert "edited:" in capsys.readouterr().out


def test_same_kind_with_changed_findings_preserves_old_comment(monkeypatch, tmp_path):
    marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
    old = marker + "\n" + GOOD_BODY.replace("SIGNED_OFF", "BLOCKED")
    client = _Client(comments=[{"id": 41, "body": old, "user": {"login": APP_LOGIN, "type": "Bot"}}])
    body = GOOD_BODY.replace("SIGNED_OFF", "BLOCKED") + "Additional finding.\n"
    assert _run(monkeypatch, tmp_path, client, body=body) == 0
    assert client.writes[0][0] == "POST" and client.comments[0]["body"] == old


def test_malformed_comment_listing_refuses_without_write(monkeypatch, tmp_path):
    client = _Client(comments=[None])
    assert _run(monkeypatch, tmp_path, client) == 1
    assert client.writes == []


def test_marked_history_with_unresolved_author_refuses_without_write(monkeypatch, tmp_path):
    marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
    client = _Client(comments=[{"id": 41, "body": marker + "\n" + GOOD_BODY,
                                "user": {"login": APP_LOGIN}}])
    assert _run(monkeypatch, tmp_path, client) == 1
    assert client.writes == []


def test_indented_marker_is_not_an_editable_retry(monkeypatch, tmp_path):
    marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
    old = "    " + marker + "\n" + GOOD_BODY
    client = _Client(comments=[{"id": 41, "body": old,
                                "user": {"login": APP_LOGIN, "type": "Bot"}}])
    assert _run(monkeypatch, tmp_path, client) == 0
    assert client.writes[0][0] == "POST" and client.comments[0]["body"] == old


@pytest.mark.parametrize("shape", ["indented", "quoted", "fenced"])
def test_embedded_marker_without_author_is_outside_poster_history(monkeypatch, tmp_path, shape):
    marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
    old = {
        "indented": "    " + marker + "\n" + GOOD_BODY,
        "quoted": "> " + marker + "\n" + GOOD_BODY,
        "fenced": "```\n" + marker + "\n" + GOOD_BODY + "```",
    }[shape]
    client = _Client(comments=[{"id": 41, "body": old}])
    assert _run(monkeypatch, tmp_path, client) == 0
    assert len(client.writes) == 1 and client.writes[0][0] == "POST"


def test_identical_retry_with_unusable_comment_id_refuses_without_write(monkeypatch, tmp_path):
    marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
    client = _Client(comments=[{"id": None, "body": marker + "\n" + GOOD_BODY,
                                "user": {"login": APP_LOGIN, "type": "Bot"}}])
    assert _run(monkeypatch, tmp_path, client) == 1
    assert client.writes == []


@pytest.mark.parametrize("readback_id,readback_url", [
    (None, "unchanged"), (True, "unchanged"), (999, "unchanged"),
    ("unchanged", None),
    ("unchanged", f"https://github.com/{REPO}/pull/99#issuecomment-556"),
])
def test_posted_comment_needs_matching_readback_identity(
    monkeypatch, tmp_path, readback_id, readback_url
):
    client = _Client(readback_id=readback_id, readback_url=readback_url)
    assert _run(monkeypatch, tmp_path, client) == 1
    assert len(client.writes) == 1


@pytest.mark.parametrize("response_id", [None, True, 999])
def test_posted_comment_needs_matching_response_id(monkeypatch, tmp_path, response_id):
    client = _Client(response_id=response_id)
    assert _run(monkeypatch, tmp_path, client) == 1
    assert len(client.writes) == 1


@pytest.mark.parametrize("old_verdict,new_verdict", [
    ("BLOCKED", "SIGNED_OFF"), ("SIGNED_OFF", "BLOCKED"),
    ("COMMENT", "SIGNED_OFF"), ("SIGNED_OFF", "COMMENT"),
    ("BLOCKED", "COMMENT"), ("COMMENT", "BLOCKED"),
])
def test_changed_verdict_class_posts_new_history_record(monkeypatch, tmp_path, old_verdict, new_verdict):
    marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
    old = GOOD_BODY.replace("SIGNED_OFF", old_verdict)
    new = GOOD_BODY.replace("SIGNED_OFF", new_verdict)
    client = _Client(comments=[{"id": 41, "body": marker + "\n" + old, "user": {"login": APP_LOGIN, "type": "Bot"}}])
    assert _run(monkeypatch, tmp_path, client, body=new) == 0
    assert client.writes[0][0] == "POST"
    assert len(client.comments) == 2


@pytest.mark.parametrize("replacement", ["COMMENT", "SIGNED_OFF"])
def test_blocking_change_preserves_spent_round_and_identical_retry_edits(monkeypatch, tmp_path, replacement):
    earlier = ["1" * 40, "2" * 40]
    rows = []
    for number, head in enumerate([*earlier, HEAD], 1):
        rows.append({"id": number, "body": swarm_dispatch.compose_lens_review_marker("arch", head)
                     + "\n" + GOOD_BODY.replace("SIGNED_OFF", "BLOCKED"),
                     "created_at": f"2026-11-17T00:00:0{number}Z",
                     "user": {"login": APP_LOGIN, "type": "Bot"}})
    client = _Client(comments=rows)
    replacement_body = GOOD_BODY.replace("SIGNED_OFF", replacement)
    assert _run(monkeypatch, tmp_path, client, body=replacement_body) == 0
    assert client.writes[-1][0] == "POST"
    assert client.comments[2]["body"] == rows[2]["body"]
    assert review_rounds.round_status(swarm_dispatch.lens_records(client.comments), OTHER_HEAD).round_number == 4
    assert _run(monkeypatch, tmp_path, client, body=replacement_body) == 0
    assert client.writes[-1][0] == "PATCH"
    assert review_rounds.round_status(swarm_dispatch.lens_records(client.comments), OTHER_HEAD).round_number == 4


def test_two_existing_matches_form_history_and_a_new_episode(monkeypatch, tmp_path):
    marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
    rows = [{"id": 41, "body": marker + "\nold\n", "user": {"login": APP_LOGIN, "type": "Bot"}},
            {"id": 42, "body": swarm_dispatch.compose_lens_review_marker("pm", OTHER_HEAD),
             "user": {"login": APP_LOGIN, "type": "Bot"}},
            {"id": 43, "body": marker + "\nold again\n", "user": {"login": APP_LOGIN, "type": "Bot"}},
            {"id": 44, "body": swarm_dispatch.compose_lens_review_marker("qa", OTHER_HEAD),
             "user": {"login": APP_LOGIN, "type": "Bot"}}]
    client = _Client(comments=rows)
    assert _run(monkeypatch, tmp_path, client) == 0
    assert client.writes[0][0] == "POST"


def test_another_accounts_comment_is_not_edited(monkeypatch, tmp_path):
    marker = swarm_dispatch.compose_lens_review_marker("arch", HEAD)
    rows = [{"id": 41, "body": marker + "\nold\n", "user": {"login": "someone-else", "type": "User"}}]
    client = _Client(comments=rows)
    assert _run(monkeypatch, tmp_path, client) == 0
    assert client.writes[0][0] == "POST"


@pytest.mark.parametrize(
    "kwargs", [{"state": "closed"}, {"merged_at": "2026-10-27T00:00:00Z"}]
)
def test_a_closed_or_merged_pr_is_refused(monkeypatch, tmp_path, kwargs):
    client = _Client(**kwargs)
    assert _run(monkeypatch, tmp_path, client) == 1
    assert client.writes == []


def test_an_unreadable_pr_names_the_app_remedy(monkeypatch, tmp_path, capsys):
    assert _run(monkeypatch, tmp_path, _Client(pr_status=404)) == 1
    assert "swarm App" in capsys.readouterr().out


def test_a_readback_that_does_not_match_fails(monkeypatch, tmp_path, capsys):
    client = _Client(readback_body="something else")
    assert _run(monkeypatch, tmp_path, client) == 1
    assert "does not match" in capsys.readouterr().out


def test_a_failed_write_is_reported(monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path, _Client(post_status=403)) == 1


def test_dry_run_checks_everything_and_posts_nothing(monkeypatch, tmp_path, capsys):
    client = _Client()
    assert _run(monkeypatch, tmp_path, client, extra=["--dry-run"]) == 0
    assert client.writes == []
    assert "would create" in capsys.readouterr().out


def test_a_failed_app_mint_is_a_refusal(monkeypatch, tmp_path, capsys):
    def boom(repo=None, *, prefix=""):
        raise github_app_token.AppTokenError("GitHub App not configured")

    monkeypatch.setattr(github_app_token, "installation_token", boom)
    client = _Client()
    assert _run(monkeypatch, tmp_path, client) == 1
    assert client.writes == []
    assert "installation token" in capsys.readouterr().out


def test_a_declared_but_unusable_lens_app_is_not_replaced_by_the_shared_app(monkeypatch, tmp_path):
    monkeypatch.setenv("ATELES_APP_REVIEWER_ARCH_ID", "123")  # id with no key
    client = _Client()
    assert _run(monkeypatch, tmp_path, client) == 1
    assert client.writes == []


def test_an_expected_lens_app_missing_here_is_not_replaced_by_the_shared_app(monkeypatch, tmp_path):
    monkeypatch.setenv("ATELES_EXPECTED_LENS_APPS", "arch")
    assert _run(monkeypatch, tmp_path, _Client()) == 1


def test_the_pat_path_posts_as_the_account_the_token_resolves_to(monkeypatch, tmp_path):
    monkeypatch.setenv("MY_PAT", PAT_VALUE)
    monkeypatch.setattr(swarm_dispatch, "lens_comment_authors", lambda: frozenset({"agent-pat-user"}))
    client = _Client(author_login="agent-pat-user")
    assert _run(monkeypatch, tmp_path, client, extra=["--token-env", "MY_PAT"]) == 0
    assert client.auth_seen[0] == f"Bearer {PAT_VALUE}"
    assert PAT_VALUE not in client.writes[0][2]["body"]


def test_an_unset_pat_env_is_refused_without_printing_it(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("MY_PAT", raising=False)
    assert _run(monkeypatch, tmp_path, _Client(), extra=["--token-env", "MY_PAT"]) == 1
    assert "unset or empty" in capsys.readouterr().out


def test_as_app_and_token_env_together_are_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("MY_PAT", PAT_VALUE)
    client = _Client()
    assert _run(monkeypatch, tmp_path, client, extra=["--as-app", "--token-env", "MY_PAT"]) == 1
    assert client.writes == []


@pytest.mark.parametrize("bad", ["notarepo", "a/b/c", "a b/c"])
def test_a_malformed_repo_is_refused(monkeypatch, tmp_path, bad):
    f = tmp_path / "b.md"
    f.write_text(GOOD_BODY)
    monkeypatch.setattr(target, "_new_client", lambda: _Client())
    assert target.main(["--repo", bad, "--pr", "1", "--lens", "arch", "--body-file", str(f), "--head", HEAD]) == 1


def test_an_unknown_lens_is_refused(monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path, _Client(), lens="nobody") == 1


def test_an_unreadable_body_file_is_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(target, "_new_client", lambda: _Client())
    argv = ["--repo", REPO, "--pr", "1", "--lens", "arch", "--body-file", str(tmp_path / "missing.md"), "--head", HEAD]
    assert target.main(argv) == 1


def test_head_is_required(monkeypatch, tmp_path, capsys):
    """Item 4: a verdict is never posted without naming the head it reviewed."""
    f = tmp_path / "b.md"
    f.write_text(GOOD_BODY)
    client = _Client()
    monkeypatch.setattr(target, "_new_client", lambda: client)
    with pytest.raises(SystemExit) as exc:
        target.main(["--repo", REPO, "--pr", str(PR), "--lens", "arch", "--body-file", str(f)])
    assert exc.value.code == 2
    assert client.writes == []
    assert "--head" in capsys.readouterr().err


def test_a_push_during_the_post_is_reported_not_swallowed(monkeypatch, tmp_path, capsys):
    """Item 4 (optional re-read): the PR head moved while the comment was posted."""
    client = _Client()
    reads = {"n": 0}
    orig = client.get

    def moving(url, headers=None, params=None):
        if url.endswith(f"/pulls/{PR}"):
            reads["n"] += 1
            if reads["n"] >= 2:
                client.head = OTHER_HEAD
        return orig(url, headers=headers, params=params)

    client.get = moving
    assert _run(monkeypatch, tmp_path, client) == 1
    out = capsys.readouterr().out
    assert "head moved" in out and "pinned to the older head" in out
    assert len(client.writes) == 1  # it did post; the exit code says it does not cover the new head


# ── private reviews ─────────────────────────────────────────────────────────
#
# A PR flagged private-review (a Neotoma private_review_flag naming
# the repository, in any case, and the PR) gets only a stub on GitHub; the full verdict is
# stored in Neotoma first and read back. The stub is checked with the approval
# tool's own functions, so a change to what the gate reads breaks these.

import asyncio  # noqa: E402
import hashlib  # noqa: E402

import approve_pr_as_app  # noqa: E402
from lib.daemon_runtime import private_review  # noqa: E402

# Distinctive reviewer text: it must never reach GitHub on a flagged PR.
REVIEWER_TEXT = "the handler trusts an unchecked field from the request"
PRIVATE_SIGNED = (
    "**\U0001f916 Waxwing — Ateles swarm, arch review**\n**SIGNED_OFF**\n\n"
    f"Observation: {REVIEWER_TEXT}.\n"
)
PRIVATE_BLOCKING = (
    "**\U0001f916 Waxwing — Ateles swarm, arch review**\n**REQUEST_CHANGES**\n\n"
    f"[BLOCKING] correctness: {REVIEWER_TEXT}\n"
)


PRIVATE_REVIEW_INDEX_ROW = {"entity_id": "ent_index", "entity_type": "private_review_flag", "snapshot": {"flag_key": "private_review_flag_index", "index_marker": True, "schema_version": "1.0"}}

class _Neotoma:
    """A fake Neotoma: the flag lookup, the private-record store, its read-back."""

    def __init__(self, client=None, *, flag_pr=PR, flag_error=False, store_result=None,
                 readback_content=None, flag_repo=REPO, flag_sequence=None,
                 completeness=None, flag_row_present=False):
        self.client = client
        self.flag_pr = flag_pr
        self.flag_row_present = flag_row_present
        self.flag_repo = flag_repo
        # One flag_pr value per lookup, in order (the last repeats): a flag
        # that changes between the first read and the read at the sink.
        self.flag_sequence = list(flag_sequence) if flag_sequence else None
        # Replaces {"total": n}; {} is a result with no completeness signal.
        self.completeness = completeness
        self.flag_error = flag_error
        self.store_result = store_result
        self.readback_content = readback_content
        self.calls: list[tuple[str, str]] = []
        self.stored: dict | None = None
        self.github_writes_at_store: int | None = None

    def __call__(self, method, path, body=None, **_kw):
        self.calls.append((method, path))
        if (method, path) == ("POST", "/entities/query"):
            if self.flag_error:
                raise TimeoutError("lookup timed out")
            flag_pr = self.flag_pr
            if self.flag_sequence:
                flag_pr = self.flag_sequence.pop(0) if len(self.flag_sequence) > 1 else self.flag_sequence[0]
            if flag_pr == "error":
                raise TimeoutError("lookup timed out")
            rows = [] if flag_pr is None and not self.flag_row_present else [{
                "entity_id": "ent_flag",
                "snapshot": {"repository": self.flag_repo, "pr_number": flag_pr,
                             "flag_key": f"{self.flag_repo.lower()}#{flag_pr}", "status": "active", "schema_version": "1.0"},
            }]
            if body is not None and "snapshot_filters" in body:
                # The old PR-number predicate hid malformed flag identities.
                allowed = body["snapshot_filters"].get("pr_number", {}).get("value", [])
                if str(flag_pr) not in {str(value) for value in allowed}:
                    rows = []
            if self.completeness is not None:
                return {"entities": [PRIVATE_REVIEW_INDEX_ROW, *rows], **self.completeness}
            return {"entities": [PRIVATE_REVIEW_INDEX_ROW, *rows], "total": len(rows) + 1}
        if (method, path) == ("POST", "/store"):
            self.stored = dict(body["entities"][0])
            if self.client is not None:
                self.github_writes_at_store = len(self.client.writes)
            if self.store_result is not None:
                return self.store_result
            return {"entities": [{"entity_id": "ent_private", "observation_index": 0}]}
        if (method, path) == ("GET", "/entities/ent_private"):
            snap = {k: v for k, v in self.stored.items() if k != "entity_type"}
            if self.readback_content is not None:
                snap["content"] = self.readback_content
            return {"entity_id": "ent_private", "snapshot": snap}
        raise AssertionError(f"unexpected Neotoma call {method} {path}")


def _with_neotoma(monkeypatch, neotoma):
    monkeypatch.setattr(private_review, "_default_request", neotoma)
    return neotoma


def _evaluate(comments):
    return asyncio.run(approve_pr_as_app.evaluate_lens(
        None, repo=REPO, pr=PR, head_sha=HEAD, comments=comments, lens="arch",
        authors=frozenset({APP_LOGIN}),
    ))


@pytest.mark.parametrize(
    "flag_pr", [True, 1.0, None, "12 ", ["12"], 10**30, str(PR), float(PR)],
    ids=["bool", "float-one", "none", "padded", "list", "huge", "str", "float-pr"],
)
def test_a_flag_whose_pr_number_is_not_a_strict_integer_posts_nothing(monkeypatch, tmp_path, flag_pr):
    """A flag stored in an unexpected shape is UNKNOWN, never public: nothing
    reaches GitHub and nothing is stored."""
    client = _Client()
    neotoma = _with_neotoma(
        monkeypatch, _Neotoma(client, flag_pr=flag_pr, flag_row_present=True))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 1
    assert client.writes == []
    assert neotoma.stored is None


def test_flagged_pr_posts_only_a_stub_after_storing_the_full_text(monkeypatch, tmp_path):
    client = _Client()
    neotoma = _with_neotoma(monkeypatch, _Neotoma(client, flag_pr=PR))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 0
    assert [w[0] for w in client.writes] == ["POST"]
    stub = client.writes[0][2]["body"]
    # Stored privately, in full, BEFORE anything reached GitHub.
    assert neotoma.github_writes_at_store == 0
    assert neotoma.stored["entity_type"] == "pr_review"
    full = neotoma.stored["content"]
    assert REVIEWER_TEXT in full and full.startswith(
        swarm_dispatch.compose_lens_review_marker("arch", HEAD) + "\n")
    assert (neotoma.stored["repository"], neotoma.stored["pr_number"]) == (REPO, PR)
    assert (neotoma.stored["head_sha"], neotoma.stored["review_lens"]) == (HEAD, "arch")
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()
    assert neotoma.stored["finding_ids"] == []
    # The stub carries no reviewer text, only structured values.
    assert REVIEWER_TEXT not in stub and "Observation" not in stub
    assert stub == target.compose_private_stub(
        lens="arch", head=HEAD, verdict="signed_off", blocking=False, digest=digest)
    assert "Details held privately." in stub.splitlines()
    assert f"private-review sha256: {digest}" in stub.splitlines()
    assert ("GET", "/entities/ent_private") in neotoma.calls


@pytest.mark.parametrize("body,passes", [(PRIVATE_SIGNED, True), (PRIVATE_BLOCKING, False)])
def test_stub_reads_to_the_approval_tool_as_the_full_verdict(monkeypatch, tmp_path, body, passes):
    """Same clear/block decision and same verdict token, from the real
    approve_pr_as_app functions, as the full body would get."""
    public = _Client()
    _with_neotoma(monkeypatch, _Neotoma(public, flag_pr=None))
    assert _run(monkeypatch, tmp_path, public, body=body) == 0
    private = _Client()
    _with_neotoma(monkeypatch, _Neotoma(private))
    assert _run(monkeypatch, tmp_path, private, body=body) == 0
    stub = private.writes[0][2]["body"]
    assert REVIEWER_TEXT not in stub

    full_outcome, stub_outcome = _evaluate(public.comments), _evaluate(private.comments)
    assert stub_outcome.head_matched and full_outcome.head_matched
    assert stub_outcome.passed is full_outcome.passed is passes
    assert stub_outcome.verdict == full_outcome.verdict
    full_reason = approve_pr_as_app._objection_reason(public.comments[-1]["body"], lens_agent="waxwing")
    stub_reason = approve_pr_as_app._objection_reason(stub, lens_agent="waxwing")
    assert (stub_reason is None) is (full_reason is None) is passes
    assert ("[BLOCKING]" in stub) is (not passes)
    assert review_rounds.verdict_class(stub, "arch") == review_rounds.verdict_class(
        public.comments[-1]["body"], "arch")


@pytest.mark.parametrize("body", [PRIVATE_SIGNED, PRIVATE_BLOCKING])
def test_round_count_sees_the_stub_as_it_sees_the_full_verdict(monkeypatch, tmp_path, body):
    earlier = ["1" * 40, "2" * 40]

    def prior_rows():
        return [{"id": n, "body": swarm_dispatch.compose_lens_review_marker("arch", head)
                 + "\n" + GOOD_BODY.replace("SIGNED_OFF", "BLOCKED"),
                 "created_at": f"2026-11-17T00:00:0{n}Z",
                 "user": {"login": APP_LOGIN, "type": "Bot"}}
                for n, head in enumerate(earlier, 1)]

    public = _Client(comments=prior_rows())
    _with_neotoma(monkeypatch, _Neotoma(public, flag_pr=None))
    assert _run(monkeypatch, tmp_path, public, body=body) == 0
    private = _Client(comments=prior_rows())
    _with_neotoma(monkeypatch, _Neotoma(private))
    assert _run(monkeypatch, tmp_path, private, body=body) == 0

    def rounds(comments, head):
        return review_rounds.round_status(approve_pr_as_app.lens_records(comments), head)

    for head in (HEAD, OTHER_HEAD):
        assert rounds(private.comments, head).round_number == rounds(public.comments, head).round_number
    records = approve_pr_as_app.lens_records(private.comments)["arch"]
    assert [r.head for r in records] == [*earlier, HEAD]


def test_flagged_pr_never_edits_an_earlier_public_verdict(monkeypatch, tmp_path):
    """An identical retry on the same head would edit in place on a public PR;
    on a flagged PR it is a new comment and the earlier one is untouched."""
    earlier = target.compose_body(PRIVATE_SIGNED, lens="arch", head=HEAD)
    row = {"id": 7, "body": earlier, "created_at": "2026-11-17T00:00:01Z",
           "user": {"login": APP_LOGIN, "type": "Bot"}}
    client = _Client(comments=[dict(row)])
    _with_neotoma(monkeypatch, _Neotoma(client))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 0
    assert [w[0] for w in client.writes] == ["POST"]
    assert client.comments[0]["body"] == earlier
    assert REVIEWER_TEXT not in client.comments[-1]["body"]


def test_unflagged_pr_still_edits_an_identical_retry_in_place(monkeypatch, tmp_path):
    earlier = target.compose_body(PRIVATE_SIGNED, lens="arch", head=HEAD)
    row = {"id": 7, "body": earlier, "created_at": "2026-11-17T00:00:01Z",
           "user": {"login": APP_LOGIN, "type": "Bot"}}
    client = _Client(comments=[dict(row)])
    neotoma = _with_neotoma(monkeypatch, _Neotoma(client, flag_pr=None))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 0
    assert [w[0] for w in client.writes] == ["PATCH"]
    assert ("POST", "/store") not in neotoma.calls


@pytest.mark.parametrize("flag_pr", [None, PR + 1])
def test_unflagged_pr_posts_the_full_verdict_as_before(monkeypatch, tmp_path, flag_pr):
    client = _Client()
    neotoma = _with_neotoma(monkeypatch, _Neotoma(client, flag_pr=flag_pr))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 0
    assert client.writes[0][2]["body"] == target.compose_body(PRIVATE_SIGNED, lens="arch", head=HEAD)
    assert ("POST", "/store") not in neotoma.calls


def test_unknown_flag_posts_nothing(monkeypatch, tmp_path, capsys):
    client = _Client()
    neotoma = _with_neotoma(monkeypatch, _Neotoma(client, flag_error=True))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 1
    assert client.writes == []
    assert ("POST", "/store") not in neotoma.calls
    out = capsys.readouterr().out
    assert "private-review" in out and "nothing posted" in out


@pytest.mark.parametrize(
    "kwargs",
    [
        {"store_result": {"entities": [{"entity_id": "ent_private"}], "unknown_fields_count": 2}},
        {"store_result": {"entities": []}},
        {"readback_content": "something else"},
    ],
)
def test_private_record_failure_posts_nothing(monkeypatch, tmp_path, capsys, kwargs):
    client = _Client()
    _with_neotoma(monkeypatch, _Neotoma(client, **kwargs))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 1
    assert client.writes == []
    assert "nothing posted" in capsys.readouterr().out


def test_one_byte_private_readback_change_posts_nothing(monkeypatch, tmp_path, capsys):
    client = _Client()
    full = target.compose_body(PRIVATE_SIGNED, lens="arch", head=HEAD)
    changed = full[:-1] + ("x" if full[-1] != "x" else "y")
    neotoma = _with_neotoma(monkeypatch, _Neotoma(client, readback_content=changed))

    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 1
    assert neotoma.stored["finding_ids"] == []
    assert ("GET", "/entities/ent_private") in neotoma.calls
    assert client.writes == []
    assert "nothing posted" in capsys.readouterr().out


def test_flagged_dry_run_stores_and_posts_nothing(monkeypatch, tmp_path, capsys):
    client = _Client()
    neotoma = _with_neotoma(monkeypatch, _Neotoma(client))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED, extra=["--dry-run"]) == 0
    assert client.writes == []
    assert ("POST", "/store") not in neotoma.calls
    assert "stub" in capsys.readouterr().out


def test_unknown_dry_run_refuses_to_preview_a_public_post(monkeypatch, tmp_path, capsys):
    client = _Client()
    _with_neotoma(monkeypatch, _Neotoma(client, flag_error=True))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED,
                extra=["--dry-run"]) == 1
    assert client.writes == []
    assert "nothing posted" in capsys.readouterr().out


# ── round 2: completeness, repository identity, the read at the sink ────────


def _queries(neotoma):
    return [c for c in neotoma.calls if c == ("POST", "/entities/query")]


@pytest.mark.parametrize("completeness", [{}, {"has_more": None}])
def test_a_flag_lookup_without_a_completeness_signal_posts_nothing(monkeypatch, tmp_path, capsys,
                                                                    completeness):
    """{"entities": []} with neither total nor has_more cannot show that no
    flag exists: nothing is posted, nothing is stored."""
    client = _Client()
    neotoma = _with_neotoma(monkeypatch, _Neotoma(client, flag_pr=None, completeness=completeness))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 1
    assert client.writes == []
    assert ("POST", "/store") not in neotoma.calls
    assert "nothing posted" in capsys.readouterr().out


def test_has_more_false_still_posts_publicly(monkeypatch, tmp_path):
    client = _Client()
    _with_neotoma(monkeypatch, _Neotoma(client, flag_pr=None, completeness={"has_more": False}))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 0
    assert client.writes[0][2]["body"] == target.compose_body(PRIVATE_SIGNED, lens="arch", head=HEAD)


@pytest.mark.parametrize(
    "asked,stored",
    [(REPO.upper(), REPO), (REPO, "Owner/Private-App"), ("Owner/private-APP", "OWNER/private-app")],
)
def test_a_case_variant_of_the_repository_finds_the_flag(monkeypatch, tmp_path, asked, stored):
    """GitHub resolves every case variant to the same PR: a flag stored in one
    spelling holds back the full verdict asked for in another."""
    client = _Client()
    neotoma = _with_neotoma(monkeypatch, _Neotoma(client, flag_repo=stored))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED, extra=["--repo", asked]) == 0
    assert [w[0] for w in client.writes] == ["POST"]
    assert REVIEWER_TEXT not in client.writes[0][2]["body"]
    assert neotoma.stored["repository"] == REPO.lower()


def test_post_verdict_refuses_a_malformed_repository_before_any_lookup(monkeypatch):
    client = _Client()
    seen = []

    def neotoma(method, path, body=None, **kw):
        seen.append(body)
        return _Neotoma(client)(method, path, body, **kw)

    monkeypatch.setattr(private_review, "_default_request", neotoma)
    with pytest.raises(target.Refusal):
        target.post_verdict(client, repo="Owner/Private-App!", pr=PR, lens="arch",
                            body_text=PRIVATE_SIGNED, expected_head=HEAD,
                            identity=target.Identity(APP_TOKEN, APP_LOGIN, "app"))
    assert seen == [] and client.writes == []


@pytest.mark.parametrize("later", [PR, "error"], ids=["flagged", "unreadable"])
def test_public_sink_rereads_the_flag_before_posting(monkeypatch, tmp_path, capsys, later):
    """Public at the first read, then flagged (or unreadable) by the time of the
    POST: the full verdict is not posted."""
    client = _Client()
    neotoma = _with_neotoma(monkeypatch, _Neotoma(client, flag_sequence=[None, later]))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 1
    assert client.writes == []
    assert len(_queries(neotoma)) == 2
    assert "immediately before posting" in capsys.readouterr().out


@pytest.mark.parametrize("later", [PR, "error"], ids=["flagged", "unreadable"])
def test_public_edit_sink_rereads_the_flag_before_patching(monkeypatch, tmp_path, later):
    earlier = target.compose_body(PRIVATE_SIGNED, lens="arch", head=HEAD)
    row = {"id": 7, "body": earlier, "created_at": "2026-11-17T00:00:01Z",
           "user": {"login": APP_LOGIN, "type": "Bot"}}
    client = _Client(comments=[dict(row)])
    _with_neotoma(monkeypatch, _Neotoma(client, flag_sequence=[None, later]))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 1
    assert client.writes == []


@pytest.mark.parametrize("later", [None, "error"], ids=["unflagged", "unreadable"])
def test_private_sink_rereads_the_flag_before_posting_the_stub(monkeypatch, tmp_path, later):
    """Flagged at the first read; at the sink the flag no longer reads PRIVATE.
    The stub is not posted: the run's premise changed under it."""
    client = _Client()
    neotoma = _with_neotoma(monkeypatch, _Neotoma(client, flag_sequence=[PR, later]))
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 1
    assert client.writes == []
    assert len(_queries(neotoma)) == 2


@pytest.mark.parametrize(
    "malformed",
    [
        {"entity_id": "ent_bad"},
        {"entity_id": "ent_bad", "snapshot": {"repository": REPO, "pr_number": PR,
                                              "status": "ACTIVE"}},
    ],
    ids=["malformed-row", "malformed-matching-tags"],
)
@pytest.mark.parametrize("flag_first", [True, False], ids=["flag-first", "flag-last"])
def test_a_flag_beside_a_malformed_row_posts_and_stores_nothing(
    monkeypatch, tmp_path, malformed, flag_first,
):
    """The same complete response at the first read and at the sink: a matching
    flag with a malformed row in either order is UNKNOWN, so neither the full
    verdict nor a stub reaches GitHub and no private record is stored."""
    client = _Client()
    inner = _Neotoma(client, flag_pr=PR)

    def neotoma(method, path, body=None, **kw):
        data = inner(method, path, body, **kw)
        if (method, path) == ("POST", "/entities/query"):
            rows = list(data["entities"])
            rows = rows + [malformed] if flag_first else [malformed] + rows
            data = {"entities": rows, "total": len(rows)}
        return data

    monkeypatch.setattr(private_review, "_default_request", neotoma)
    assert _run(monkeypatch, tmp_path, client, body=PRIVATE_SIGNED) == 1
    assert client.writes == []
    assert inner.stored is None
