"""Every dispatcher path that publishes captured reviewer text asks the shared
private-review lookup first (`lib.daemon_runtime.private_review`). PUBLIC posts
as before; PRIVATE and UNKNOWN (the lookup raises) publish no reviewer text.

Each PRIVATE/UNKNOWN case below failed before the change: the sink posted the
captured text without asking.

Run: pytest execution/daemons/apis/test_private_review_dispatch_sinks.py -q
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

import swarm_dispatch as sd
from lib.daemon_runtime import private_review
from skill_runner import SkillResult
from test_gate_sign_off_dispatch import _StubNotifier, _config, _trigger
from test_lens_per_lens_apps import HEAD, _declare, logins  # noqa: F401
from test_lens_return_only_publication import _Client, returned

REVIEWER_TEXT_MARKER = "reviewer-finding-marker-4f9c2a71 in lib/hidden_path.py"

CASES = [
    pytest.param("public", id="public"),
    pytest.param("private", id="private"),
    pytest.param("unknown", id="unknown-lookup-raises"),
]


def _flag(monkeypatch, case, repo="owner/repo", pr=87):
    """Stub the lookup with the same fake shape the existing private-review
    tests use (`test_harness_lens_runner._flag_lookup`)."""
    calls = []

    def request(method, path, body=None, **_kw):
        assert (method, path) == ("POST", "/entities/query")
        calls.append(path)
        if case == "unknown":
            raise TimeoutError("lookup timed out")
        rows = [{"entity_id": "ent_flag", "snapshot": {"repository": repo, "pr_number": pr,
                              "tags": ["private-review"]}}] if case == "private" else []
        return {"entities": rows, "total": len(rows)}

    monkeypatch.setattr(private_review, "_default_request", request)
    return calls


def _assert_outcome(case, bodies, calls):
    assert len(calls) == 1, "the answer is read once per publication attempt"
    if case == "public":
        assert bodies and any(REVIEWER_TEXT_MARKER in b for b in bodies)
    else:
        assert all(REVIEWER_TEXT_MARKER not in (b or "") for b in bodies)
        assert all("hidden_path" not in (b or "") for b in bodies)


def _dispatcher(monkeypatch, posted, *, token="shared"):
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: _Client(posted))
    monkeypatch.setattr(sd, "_token_for_repo", lambda repo: "shared")
    monkeypatch.setattr(sd, "_token_for_agent_on_repo", lambda agent, repo: token)
    return sd.SwarmDispatcher(_StubNotifier(), _config())


# ── _post_missing_panel_comments: the shared-identity fallback ──────────────


@pytest.mark.parametrize("case", CASES)
def test_missing_panel_fallback(monkeypatch, case):
    calls = _flag(monkeypatch, case)
    posted: list = []
    d = _dispatcher(monkeypatch, posted)
    asyncio.run(d._post_missing_panel_comments(
        _trigger(head_sha=HEAD), [("pm", f"**APPROVE**\n{REVIEWER_TEXT_MARKER}")], {"pm": "pavo"},
        reviewed_head=HEAD,
    ))
    bodies = [b for b, _h in posted]
    _assert_outcome(case, bodies, calls)
    assert bool(bodies) is (case == "public")


# ── _post_missing_panel_comments → _post_remote_lens_verdict (lens App) ─────


@pytest.mark.parametrize("case", CASES)
def test_missing_panel_remote_lens_app(monkeypatch, logins, case):  # noqa: F811
    _declare(monkeypatch, "reviewer_pm")
    calls = _flag(monkeypatch, case)
    posted: list = []
    d = _dispatcher(monkeypatch, posted, token="pm-app")
    text = "\n".join(returned(body=REVIEWER_TEXT_MARKER).split("\n")[1:-1])
    asyncio.run(d._post_missing_panel_comments(
        _trigger(head_sha=HEAD), [("pm", text)], {"pm": "pavo"},
        reviewed_head=HEAD, remote_lenses=frozenset({"pm"}),
    ))
    bodies = [b for b, _h in posted]
    _assert_outcome(case, bodies, calls)
    assert bool(bodies) is (case == "public")


# ── _post_remote_lens_verdict called with no caller answer ──────────────────


@pytest.mark.parametrize("case", CASES)
def test_remote_lens_verdict_reads_the_answer_itself(monkeypatch, logins, case):  # noqa: F811
    _declare(monkeypatch, "reviewer_pm")
    calls = _flag(monkeypatch, case)
    posted: list = []
    d = _dispatcher(monkeypatch, posted, token="pm-app")
    text = "\n".join(returned(body=REVIEWER_TEXT_MARKER).split("\n")[1:-1])

    async def run():
        async with httpx.AsyncClient(timeout=30) as client:
            return await d._post_remote_lens_verdict(
                client, "https://api.github.com/repos/owner/repo/issues/87/comments",
                _trigger(head_sha=HEAD), "pm", "pavo", text, HEAD,
            )

    ok = asyncio.run(run())
    bodies = [b for b, _h in posted]
    _assert_outcome(case, bodies, calls)
    assert ok is (case == "public")


# ── _post_combined_comments ─────────────────────────────────────────────────


@pytest.mark.parametrize("case", CASES)
def test_combined_pass_comments(monkeypatch, case):
    calls = _flag(monkeypatch, case)
    posted: list = []
    d = _dispatcher(monkeypatch, posted)
    accepted = {"arch": SkillResult("waxwing", True, 0, f"**APPROVE**\n{REVIEWER_TEXT_MARKER}", "")}
    lenses = asyncio.run(d._post_combined_comments(_trigger(head_sha=HEAD), accepted, HEAD))
    bodies = [b for b, _h in posted]
    _assert_outcome(case, bodies, calls)
    assert lenses == ({"arch"} if case == "public" else set())


# ── _post_missing_vanellus_comment: captured aggregation fallback ──────────


@pytest.mark.parametrize("case", CASES)
def test_vanellus_fallback(monkeypatch, case):
    calls = _flag(monkeypatch, case)
    posted: list = []
    d = _dispatcher(monkeypatch, posted)

    async def none_authored(repo, number, comments):
        return []

    monkeypatch.setattr(d, "_swarm_authored", none_authored)
    result = SkillResult("vanellus", True, 0, f"**APPROVE**\n{REVIEWER_TEXT_MARKER}", "")
    asyncio.run(d._post_missing_vanellus_comment(
        _trigger(head_sha=HEAD), result, reviewed_head=HEAD))
    bodies = [b for b, _h in posted]
    _assert_outcome(case, bodies, calls)
    assert bool(bodies) is (case == "public")


# ── reviewer_text_answer: every failure is UNKNOWN ──────────────────────────


def test_an_exception_from_the_lookup_itself_is_unknown(monkeypatch):
    def boom(repo, pr):
        raise RuntimeError("no configuration")

    monkeypatch.setattr(private_review, "private_review_status", boom)
    answer = sd.reviewer_text_answer("owner/repo", 87)
    assert answer.status == private_review.UNKNOWN and not answer.may_post_reviewer_text


def test_the_neutral_review_body_names_only_the_verdict():
    body = sd.neutral_review_body("request_changes")
    assert body == "Aggregated swarm panel verdict: request_changes. Details held privately."
    assert sd.neutral_review_body("free text from a reviewer") == (
        "Aggregated swarm panel verdict: unparseable. Details held privately."
    )
