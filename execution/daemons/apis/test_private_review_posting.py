"""The dispatcher posts NO reviewer text on a PR flagged private-review, or on a
PR whose flag cannot be read; an unflagged PR is posted to exactly as before.

The flag is read with the shared helper (`lib.daemon_runtime.private_review`),
here through a fake of its Neotoma transport. Every GitHub client is a fake
that records what would have been posted.

Run: pytest execution/daemons/apis/test_private_review_posting.py -v
"""

from __future__ import annotations

import httpx
import pytest

import swarm_dispatch as sd
from lib.capabilities import neotoma_http
from skill_runner import SkillResult
from test_gate_sign_off_dispatch import _StubNotifier, _config, _trigger
from test_lens_per_lens_apps import HEAD, logins  # noqa: F401
from test_lens_return_only_publication import BODY

REPO, PR = "owner/repo", 87  # what `_trigger` names


def _flag(monkeypatch, state: str) -> list:
    """Make the flag lookup answer *state*: private, unknown or public."""
    calls: list = []

    def request(method, path, body=None, **_kw):
        calls.append((method, path))
        assert (method, path) == ("POST", "/entities/query")
        if state == "unknown":
            raise TimeoutError("lookup timed out")
        rows = [{"snapshot": {"repository": REPO, "pr_number": str(PR),
                              "tags": ["private-review"]}}] if state == "private" else []
        return {"entities": rows, "total": len(rows)}

    monkeypatch.setattr(neotoma_http, "request_json", request)
    return calls


class _Client:
    def __init__(self, writes):
        self.writes = writes

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None, params=None):
        class _R:
            def raise_for_status(s):
                pass

            def json(s):
                return [{"id": 7, "body": "**review_expectation (pm)**\n- [ ] a",
                         "user": {"login": "swarm-lens-account", "type": "User"}}]

        return _R()

    async def post(self, url, json=None, headers=None):
        self.writes.append(("POST", url, json["body"]))

        class _R:
            def raise_for_status(s):
                pass

            def json(s):
                return {"id": 1}

        return _R()

    async def patch(self, url, json=None, headers=None):
        self.writes.append(("PATCH", url, json["body"]))

        class _R:
            def raise_for_status(s):
                pass

        return _R()


@pytest.fixture
def writes(monkeypatch):
    out: list = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: _Client(out))
    monkeypatch.setattr(sd, "_token_for_repo", lambda repo: "shared-token")
    monkeypatch.setattr(sd, "_token_for_agent_on_repo", lambda agent, repo: "shared-token")
    return out


def _dispatcher():
    return sd.SwarmDispatcher(_StubNotifier(), _config())


WITHHELD = ["private", "unknown"]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", WITHHELD)
async def test_fallback_lens_comments_post_nothing(monkeypatch, writes, logins, state):  # noqa: F811
    calls = _flag(monkeypatch, state)
    await _dispatcher()._post_missing_panel_comments(
        _trigger(head_sha=HEAD), [("pm", BODY)], {"pm": "pavo"},
        reviewed_head=HEAD, remote_lenses=frozenset({"pm"}),
    )
    assert writes == [] and calls


@pytest.mark.asyncio
@pytest.mark.parametrize("state", WITHHELD)
async def test_combined_pass_comments_post_nothing(monkeypatch, writes, state):
    _flag(monkeypatch, state)
    posted = await _dispatcher()._post_combined_comments(
        _trigger(head_sha=HEAD), {"pm": SkillResult("pavo", True, 0, BODY, "")}, HEAD,
    )
    assert posted == set() and writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", WITHHELD)
async def test_remote_lens_verdict_posts_nothing(monkeypatch, writes, state):
    _flag(monkeypatch, state)
    t = _trigger(head_sha=HEAD)
    client = _Client(writes)
    ok = await _dispatcher()._post_remote_lens_verdict(
        client, f"https://api.github.com/repos/{REPO}/issues/{PR}/comments",
        t, "pm", "pavo", BODY, HEAD,
    )
    assert ok is False and writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", WITHHELD)
async def test_vanellus_fallback_posts_nothing(monkeypatch, writes, state):
    _flag(monkeypatch, state)
    await _dispatcher()._post_missing_vanellus_comment(
        _trigger(head_sha=HEAD), SkillResult("vanellus", True, 0, "aggregated reviewer text", ""),
        reviewed_head=HEAD,
    )
    assert writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", WITHHELD)
async def test_checkpoint_verdict_comment_posts_nothing(monkeypatch, writes, state):
    _flag(monkeypatch, state)
    await _dispatcher()._post_checkpoint_verdict_comment(_trigger(), "reviewer verdict text")
    assert writes == []


@pytest.mark.asyncio
@pytest.mark.parametrize("state", WITHHELD)
async def test_expectation_updates_post_nothing(monkeypatch, writes, state):
    _flag(monkeypatch, state)
    await _dispatcher()._publish_expectation_updates(
        _trigger(), 80, {"pm": "**review_expectation (pm)**\n- [x] a"}, {"pm": "pavo"},
    )
    assert writes == []


# ── unflagged PRs: unchanged ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unflagged_pr_still_gets_its_fallback_lens_comment(monkeypatch, writes, logins):  # noqa: F811
    _flag(monkeypatch, "public")
    await _dispatcher()._post_missing_panel_comments(
        _trigger(head_sha=HEAD), [("pm", BODY)], {"pm": "pavo"},
        reviewed_head=HEAD, remote_lenses=frozenset({"pm"}),
    )
    assert [w[0] for w in writes] == ["POST"]
    assert sd.compose_lens_review_marker("pm", HEAD) in writes[0][2]


@pytest.mark.asyncio
async def test_unflagged_pr_still_gets_its_checkpoint_verdict_comment(monkeypatch, writes):
    _flag(monkeypatch, "public")
    await _dispatcher()._post_checkpoint_verdict_comment(_trigger(), "verdict text")
    assert [(w[0], w[2]) for w in writes] == [("POST", "verdict text")]


@pytest.mark.asyncio
async def test_a_flag_on_another_pr_does_not_withhold(monkeypatch, writes):
    def request(method, path, body=None, **_kw):
        rows = [{"snapshot": {"repository": REPO, "pr_number": PR + 1,
                              "tags": ["private-review"]}}]
        return {"entities": rows, "total": 1}

    monkeypatch.setattr(neotoma_http, "request_json", request)
    await _dispatcher()._post_checkpoint_verdict_comment(_trigger(), "verdict text")
    assert len(writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", WITHHELD)
async def test_formal_review_posts_nothing_and_gives_no_receipt(monkeypatch, writes, state):
    _flag(monkeypatch, state)
    receipt = await _dispatcher()._emit_formal_review(
        _trigger(head_sha=HEAD), "request_changes",
        "[BLOCKING] correctness: aggregated reviewer text", reviewed_head=HEAD,
    )
    assert receipt is None and writes == []
