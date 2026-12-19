"""A lens or aggregation run on a PR flagged private-review, or on a PR whose
flag cannot be read, launches with no GitHub posting token and no instruction
to post; an unflagged PR launches exactly as before.

The flag is classified before each launch with the shared lookup
(`lib.daemon_runtime.private_review`), faked here; every launch goes through a
recording fake of `run_skill`.

Run: pytest execution/daemons/apis/test_private_review_launch.py -v
"""

from __future__ import annotations

import asyncio

import pytest

import swarm_dispatch as sd
from lib.daemon_runtime import private_review as pr_mod
from skill_runner import SkillResult
from test_swarm_dispatch import (
    _StubNotifier,
    _config,
    _pr_dispatcher_with_stubs,
    _sample_lens,
    _trigger,
)

WITHHELD = ["private", "unknown"]
TOKEN = "agent-token-fixture"
LOCAL_POST = "Post your review as a PR comment using the gh CLI"
AGG_POST = "POST YOUR AGGREGATED VERDICT AS A PR COMMENT"


def _flag(monkeypatch, state: str) -> list:
    """Answer the flag lookup with *state*; record each lookup."""
    lookups: list = []

    def status(repo, pr, **_kw):
        lookups.append((repo, pr))
        return pr_mod.Answer(state, f"test says {state}")

    monkeypatch.setattr(sd._private_review, "private_review_status", status)
    return lookups


def _record(monkeypatch) -> list:
    """Record every launch; every lens returns a readable headed verdict.

    A return-only lens wraps it in the dispatcher's review block. A posting
    lens returns it bare: a headerless reply is an unreadable gate verdict,
    which the dispatcher reports on the PR over GitHub.
    """
    launches: list = []
    original = sd.run_skill

    async def recording(skill, prompt, **kwargs):
        launches.append((skill, prompt, kwargs))
        action = str(kwargs.get("action_class", ""))
        if action.startswith("lens_review:"):
            header = sd.attribution_header(skill, f"{action.split(':', 1)[1]} lens panelist")
            verdict = f"{header}\n**COMMENT**\nlgtm"
            if sd.DISPATCHER_REVIEW_BEGIN in prompt:
                verdict = f"{sd.DISPATCHER_REVIEW_BEGIN}\n{verdict}\n{sd.DISPATCHER_REVIEW_END}"
            return SkillResult(skill, True, 0, verdict, "")
        return await original(skill, prompt, **kwargs)

    monkeypatch.setattr(sd, "run_skill", recording)
    monkeypatch.setattr(sd, "_token_for_agent_on_repo", lambda agent, repo: TOKEN)
    return launches


async def _providers():
    return ["claude"]


def _run_panel(monkeypatch):
    dispatcher = _pr_dispatcher_with_stubs(
        monkeypatch, vanellus_stdout="**COMMENT**\nall clear", calls=[]
    )
    dispatcher.config.combined_review_pass = False

    async def not_held(self, trigger, *, source):
        return False

    async def no_unverified_gates(self, repository, issue_number):
        return set(), set()

    async def no_live_gates(self, repository, issue_number):
        return {}

    async def no_fix_rounds(self, trigger):
        return 0

    async def small_diff(self, trigger):
        return 2

    async def no_carry(self, trigger, panel, review_head, *, forced):
        return None

    async def escalation_already_claimed(self, trigger):
        return True

    # On the class this dispatcher really is (test_swarm_dispatch may hold an
    # older one). These first-round fixtures keep incidental gate, marker,
    # carry and diff reads off GitHub while exercising the real launch paths.
    dispatcher_class = type(dispatcher)
    monkeypatch.setattr(dispatcher_class, "_hold_panel_until_checks_green", not_held)
    monkeypatch.setattr(dispatcher_class, "_reprove_signed_off_gates", no_unverified_gates)
    monkeypatch.setattr(dispatcher_class, "_live_gate_status", no_live_gates)
    monkeypatch.setattr(dispatcher_class, "_fix_round_count", no_fix_rounds)
    monkeypatch.setattr(dispatcher_class, "_diff_lines_changed", small_diff)
    monkeypatch.setattr(dispatcher_class, "_rereview_selection", no_carry)
    monkeypatch.setattr(
        dispatcher_class, "_binding_review_escalation_already_claimed",
        escalation_already_claimed,
    )
    monkeypatch.setattr(sd, "usable_providers_async", _providers)
    monkeypatch.setattr(sd, "resolve_lens_provider", lambda *a, **k: "claude")
    launches = _record(monkeypatch)

    attempted_http: list[bool] = []

    def reject_http(*_args, **_kwargs):
        attempted_http.append(True)
        raise AssertionError("panel launch made an unexpected HTTP request")

    monkeypatch.setattr(sd.httpx, "AsyncClient", reject_http)
    asyncio.run(dispatcher._handle_pr(_trigger(body="Closes #80.")))
    assert attempted_http == []
    lenses = [item for item in launches
              if str(item[2].get("action_class", "")).startswith("lens_review:")]
    aggregation = [item for item in launches if item[0] == "vanellus"]
    return lenses, aggregation


# ── the panelist launch ─────────────────────────────────────────────────────


@pytest.mark.parametrize("state", WITHHELD)
def test_panelist_on_a_withheld_pr_gets_no_token_and_no_post_instruction(monkeypatch, state):
    lookups = _flag(monkeypatch, state)
    lenses, _ = _run_panel(monkeypatch)
    assert lenses and lookups
    for _skill, prompt, kwargs in lenses:
        assert kwargs["github_token"] is None
        assert kwargs["include_github_contract"] is False
        assert kwargs["github_read_only"] is True
        assert LOCAL_POST not in prompt
        assert "gh pr comment" not in prompt
        assert sd.DISPATCHER_REVIEW_BEGIN in prompt


def test_panelist_on_a_public_pr_launches_as_before(monkeypatch):
    _flag(monkeypatch, "public")
    lenses, _ = _run_panel(monkeypatch)
    assert lenses
    for _skill, prompt, kwargs in lenses:
        assert kwargs["github_token"] == TOKEN
        assert kwargs["include_github_contract"] is True
        assert LOCAL_POST in prompt


# ── the aggregation launch ──────────────────────────────────────────────────


@pytest.mark.parametrize("state", WITHHELD)
def test_aggregation_on_a_withheld_pr_gets_no_token_and_no_post_instruction(monkeypatch, state):
    _flag(monkeypatch, state)
    _, aggregation = _run_panel(monkeypatch)
    assert len(aggregation) == 1
    _skill, prompt, kwargs = aggregation[0]
    assert kwargs["github_token"] is None
    assert kwargs["include_github_contract"] is False
    assert kwargs["github_read_only"] is True
    assert AGG_POST not in prompt
    assert "gh pr comment" not in prompt
    assert "gh pr view" not in prompt
    assert "Make NO GitHub write" in prompt


def test_aggregation_on_a_public_pr_launches_as_before(monkeypatch):
    _flag(monkeypatch, "public")
    _, aggregation = _run_panel(monkeypatch)
    assert len(aggregation) == 1
    _skill, prompt, kwargs = aggregation[0]
    assert kwargs["github_token"] == TOKEN
    assert kwargs["include_github_contract"] is True
    assert AGG_POST in prompt


def test_aggregation_prompt_default_keeps_the_post_instruction():
    trigger = _trigger()
    public = sd.SwarmDispatcher._vanellus_prompt(trigger, 80, ["pm"], [("pm", "ok")])
    held = sd.SwarmDispatcher._vanellus_prompt(
        trigger, 80, ["pm"], [("pm", "ok")], posts_directly=False
    )
    assert AGG_POST in public and "gh pr comment" in public
    assert AGG_POST not in held and "gh pr comment" not in held


# ── the combined lens pass and the missing-lens re-dispatch ─────────────────


def _combined(monkeypatch, state):
    _flag(monkeypatch, state)
    dispatcher = sd.SwarmDispatcher(_StubNotifier(), _config())
    monkeypatch.setattr(dispatcher, "_lens_agent_prompt", lambda agent: "Review this lens.")
    monkeypatch.setattr(sd, "usable_providers_async", _providers)
    monkeypatch.setattr(sd, "resolve_lens_provider", lambda *a, **k: "claude")
    monkeypatch.setattr(sd, "_token_for_agent_on_repo", lambda agent, repo: TOKEN)
    launches: list = []

    async def fake_run_skill(skill, prompt, **kwargs):
        launches.append((skill, prompt, kwargs))
        return SkillResult(skill, False, None, "", "", error="stopped before publication")

    monkeypatch.setattr(sd, "run_skill", fake_run_skill)
    result = asyncio.run(dispatcher._run_combined_pass(
        _trigger(), [_sample_lens(), _sample_lens(forward_looking=True)],
        {}, 80, "a" * 40, pending_gates=set(), live_gates={}, signals=None,
    ))
    return result, launches


@pytest.mark.parametrize("state", WITHHELD)
def test_combined_pass_on_a_withheld_pr_launches_nothing(monkeypatch, state):
    result, launches = _combined(monkeypatch, state)
    assert result == {}
    assert launches == []


def test_combined_pass_on_a_public_pr_launches_as_before(monkeypatch):
    _result, launches = _combined(monkeypatch, "public")
    assert len(launches) == 1
    assert launches[0][2]["github_token"] == TOKEN
    assert launches[0][2]["include_github_contract"] is True
