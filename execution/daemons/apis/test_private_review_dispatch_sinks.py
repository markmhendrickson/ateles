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


PRIVATE_REVIEW_INDEX_ROW = {"entity_id": "ent_index", "entity_type": "private_review_flag", "snapshot": {"flag_key": "private_review_flag_index", "index_marker": True, "record_version": "1.0"}}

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
                              "flag_key": f"{repo.lower()}#{pr}", "status": "active", "record_version": "1.0"}}] if case == "private" else []
        return {"entities": [PRIVATE_REVIEW_INDEX_ROW, *rows], "total": len(rows) + 1}

    monkeypatch.setattr(private_review, "_default_request", request)
    return calls


def _assert_outcome(case, bodies, calls):
    assert calls, "the answer is read before publishing"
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


# ── the decision is re-read at each write, never reused ─────────────────────
#
# Each test below flips the flag between the first read and a later write.
# Before the change every one of these published reviewer text on the stale
# PUBLIC answer read once at the start of the attempt.


class _FlagState:
    """A flag lookup whose answer the test can change mid-attempt."""

    def __init__(self, monkeypatch, repo="owner/repo", pr=87):
        self.case = "public"
        self.reads = 0

        def request(method, path, body=None, **_kw):
            assert (method, path) == ("POST", "/entities/query")
            self.reads += 1
            if self.case == "unknown":
                raise TimeoutError("lookup timed out")
            rows = [{"entity_id": "ent_flag", "snapshot": {
                "repository": repo, "pr_number": pr, "flag_key": f"{repo.lower()}#{pr}", "status": "active", "record_version": "1.0",
            }}] if self.case == "private" else []
            return {"entities": [PRIVATE_REVIEW_INDEX_ROW, *rows], "total": len(rows) + 1}

        monkeypatch.setattr(private_review, "_default_request", request)


class _FlippingClient:
    """Records each write; flips the flag to *after* once one write landed."""

    def __init__(self, posted, flag, after):
        self.posted, self.flag, self.after = posted, flag, after

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None, params=None):
        class _R:
            def raise_for_status(s):
                pass

            def json(s):
                return []

        return _R()

    async def post(self, url, json=None, headers=None):
        self.posted.append((json["body"], headers))
        self.flag.case = self.after

        class _R:
            def raise_for_status(s):
                pass

        return _R()


def _flipping_dispatcher(monkeypatch, posted, flag, after, *, token="shared"):
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: _FlippingClient(posted, flag, after))
    monkeypatch.setattr(sd, "_token_for_repo", lambda repo: "shared")
    monkeypatch.setattr(sd, "_token_for_agent_on_repo", lambda agent, repo: token)
    return sd.SwarmDispatcher(_StubNotifier(), _config())


FLIPS = [pytest.param("private", id="flips-private"),
         pytest.param("unknown", id="lookup-raises-on-second-write")]


@pytest.mark.parametrize("after", FLIPS)
def test_combined_comments_flag_flip_between_two_writes(monkeypatch, after):
    flag = _FlagState(monkeypatch)
    posted: list = []
    d = _flipping_dispatcher(monkeypatch, posted, flag, after)
    accepted = {
        "arch": SkillResult("waxwing", True, 0, f"**APPROVE**\n{REVIEWER_TEXT_MARKER} one", ""),
        "pm": SkillResult("waxwing", True, 0, f"**APPROVE**\n{REVIEWER_TEXT_MARKER} two", ""),
    }
    lenses = asyncio.run(d._post_combined_comments(_trigger(head_sha=HEAD), accepted, HEAD))
    bodies = [b for b, _h in posted]
    assert len(bodies) == 1 and REVIEWER_TEXT_MARKER + " one" in bodies[0]
    assert lenses == {"arch"}


@pytest.mark.parametrize("after", FLIPS)
def test_missing_panel_fallback_flag_flip_between_two_writes(monkeypatch, after):
    flag = _FlagState(monkeypatch)
    posted: list = []
    d = _flipping_dispatcher(monkeypatch, posted, flag, after)
    asyncio.run(d._post_missing_panel_comments(
        _trigger(head_sha=HEAD),
        [("pm", f"**APPROVE**\n{REVIEWER_TEXT_MARKER} one"),
         ("qa", f"**APPROVE**\n{REVIEWER_TEXT_MARKER} two")],
        {"pm": "pavo", "qa": "phoenicurus"}, reviewed_head=HEAD,
    ))
    bodies = [b for b, _h in posted]
    assert len(bodies) == 1 and REVIEWER_TEXT_MARKER + " one" in bodies[0]


def test_unchanged_public_posts_every_write(monkeypatch):
    flag = _FlagState(monkeypatch)
    posted: list = []
    d = _flipping_dispatcher(monkeypatch, posted, flag, "public")
    accepted = {
        "arch": SkillResult("waxwing", True, 0, f"**APPROVE**\n{REVIEWER_TEXT_MARKER} one", ""),
        "pm": SkillResult("waxwing", True, 0, f"**APPROVE**\n{REVIEWER_TEXT_MARKER} two", ""),
    }
    lenses = asyncio.run(d._post_combined_comments(_trigger(head_sha=HEAD), accepted, HEAD))
    bodies = [b for b, _h in posted]
    assert len(bodies) == 2 and all(REVIEWER_TEXT_MARKER in b for b in bodies)
    assert lenses == {"arch", "pm"}
    assert flag.reads >= 2, "each write read the decision itself"


@pytest.mark.parametrize("after", FLIPS)
def test_remote_lens_post_flag_flip_after_the_caller_read(monkeypatch, logins, after):  # noqa: F811
    """The caller read PUBLIC; the flag changes while the lens's App token is
    fetched. The remote lens post re-reads and posts nothing."""
    _declare(monkeypatch, "reviewer_pm")
    flag = _FlagState(monkeypatch)
    posted: list = []
    d = _flipping_dispatcher(monkeypatch, posted, flag, "public", token="pm-app")

    def token_then_flip(agent, repo):
        flag.case = after
        return "pm-app"

    monkeypatch.setattr(sd, "_token_for_agent_on_repo", token_then_flip)
    text = "\n".join(returned(body=REVIEWER_TEXT_MARKER).split("\n")[1:-1])
    asyncio.run(d._post_missing_panel_comments(
        _trigger(head_sha=HEAD), [("pm", text)], {"pm": "pavo"},
        reviewed_head=HEAD, remote_lenses=frozenset({"pm"}),
    ))
    assert posted == []


@pytest.mark.parametrize("after", FLIPS)
def test_vanellus_fallback_flag_flip_during_the_comment_read(monkeypatch, after):
    flag = _FlagState(monkeypatch)
    posted: list = []
    d = _flipping_dispatcher(monkeypatch, posted, flag, "public")

    async def read_then_flip(repo, number, comments):
        flag.case = after
        return []

    monkeypatch.setattr(d, "_swarm_authored", read_then_flip)
    result = SkillResult("vanellus", True, 0, f"**APPROVE**\n{REVIEWER_TEXT_MARKER}", "")
    asyncio.run(d._post_missing_vanellus_comment(
        _trigger(head_sha=HEAD), result, reviewed_head=HEAD))
    assert posted == []


class _ReviewClient:
    """GitHub for the formal review path: the flag flips on the read named by
    *flip_on* (the credential identity read or the PR read)."""

    def __init__(self, reviews, flag, after, flip_on):
        self.reviews, self.flag, self.after, self.flip_on = reviews, flag, after, flip_on

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None, params=None):
        if url.endswith(self.flip_on):
            self.flag.case = self.after
        if url.endswith("/user"):
            data = {"login": "reviewer-bot"}
        else:
            data = {"state": "open", "merged_at": None, "head": {"sha": HEAD},
                    "user": {"login": "author-bot"}}
        return httpx.Response(200, json=data, request=httpx.Request("GET", url))

    async def post(self, url, json=None, headers=None):
        self.reviews.append(json)
        return httpx.Response(200, json={"id": 1}, request=httpx.Request("POST", url))


@pytest.mark.parametrize("after", FLIPS)
@pytest.mark.parametrize("flip_on", ["/user", "/pulls/87"], ids=["credential-read", "pr-read"])
def test_formal_review_flag_flip_before_the_review_post(monkeypatch, after, flip_on):
    """The flag changes after the attempt began but before the review POST:
    the review carries only the verdict token."""
    flag = _FlagState(monkeypatch)
    reviews: list = []
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **k: _ReviewClient(reviews, flag, after, flip_on))
    monkeypatch.setattr(sd, "_token_for_repo", lambda repo: "shared")
    monkeypatch.setattr(sd, "_binding_review_credential_mode", lambda: "pat")
    monkeypatch.setenv("VANELLUS_AGENT_PAT", "x" * 4)
    d = sd.SwarmDispatcher(_StubNotifier(), _config())

    async def quiet(*a, **k):
        return None

    monkeypatch.setattr(d, "_abort_binding_review", quiet)
    monkeypatch.setattr(d, "_claim_escalation", quiet)
    asyncio.run(d._emit_formal_review(
        _trigger(head_sha=HEAD), "approve", f"**APPROVE**\n{REVIEWER_TEXT_MARKER}",
        reviewed_head=HEAD,
    ))
    assert len(reviews) == 1
    assert REVIEWER_TEXT_MARKER not in reviews[0]["body"]
    assert reviews[0]["body"] == sd.neutral_review_body("approve")


def test_formal_review_unchanged_public_carries_the_text(monkeypatch):
    flag = _FlagState(monkeypatch)
    reviews: list = []
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **k: _ReviewClient(reviews, flag, "public", "/pulls/87"))
    monkeypatch.setattr(sd, "_token_for_repo", lambda repo: "shared")
    monkeypatch.setattr(sd, "_binding_review_credential_mode", lambda: "pat")
    monkeypatch.setenv("VANELLUS_AGENT_PAT", "x" * 4)
    d = sd.SwarmDispatcher(_StubNotifier(), _config())

    async def quiet(*a, **k):
        return None

    monkeypatch.setattr(d, "_abort_binding_review", quiet)
    monkeypatch.setattr(d, "_claim_escalation", quiet)
    asyncio.run(d._emit_formal_review(
        _trigger(head_sha=HEAD), "approve", f"**APPROVE**\n{REVIEWER_TEXT_MARKER}",
        reviewed_head=HEAD,
    ))
    assert len(reviews) == 1 and REVIEWER_TEXT_MARKER in reviews[0]["body"]


class _ExpectationClient:
    def __init__(self, patched, header):
        self.patched, self.header = patched, header

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None, params=None):
        data = [{"id": 5, "body": self.header + "\n- [ ] old"}]
        return httpx.Response(200, json=data, request=httpx.Request("GET", url))

    async def patch(self, url, json=None, headers=None):
        self.patched.append(json["body"])
        return httpx.Response(200, json={}, request=httpx.Request("PATCH", url))


@pytest.mark.parametrize("case", CASES)
def test_expectation_update_is_decided_at_the_patch(monkeypatch, case):
    """A lens's expectation checklist is its own output about the PR: the
    edit is withheld exactly as its review is, read at the PATCH."""
    calls = _flag(monkeypatch, case)
    header = f"**{sd.EXPECTATION_MARKER} (arch)**"
    patched: list = []
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: _ExpectationClient(patched, header))
    monkeypatch.setattr(sd, "_token_for_repo", lambda repo: "shared")
    monkeypatch.setattr(sd._github_app_token, "lens_has_own_app", lambda lens: False)
    monkeypatch.setattr(sd, "lens_comment_authors", lambda: frozenset())
    monkeypatch.setattr(sd.lens_authors, "scope_lens_comments", lambda rows, authors: rows)
    d = sd.SwarmDispatcher(_StubNotifier(), _config())
    text = f"{header}\n- [x] {REVIEWER_TEXT_MARKER}"
    asyncio.run(d._publish_expectation_updates(
        _trigger(head_sha=HEAD), 12, {"arch": text}, {"arch": "waxwing"}))
    _assert_outcome(case, patched, calls)
    assert bool(patched) is (case == "public")
