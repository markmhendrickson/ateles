"""A dispatch that runs on Fly is not gated by the Mac's usage reading.

Operator ruling 2026-10-15: the weekly usage ceiling, the pace line and the
refusals derived from the Mac's usage probe (a missing, stale or failed
reading) describe the Mac's own provider logins. A Fly runner uses its own,
separately held login, so none of them applies to a Fly-bound dispatch, for
any provider. Cooling windows and every Fly-side cap still apply, and a
dispatch that is exempt for Fly but then falls back to the Mac is checked
against the local gate again. Local dispatches are gated exactly as before.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest

_DAEMON_DIR = Path(__file__).resolve().parent
if str(_DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(_DAEMON_DIR))

import fly_runner  # noqa: E402
import harness_router as hr  # noqa: E402
import skill_runner  # noqa: E402

PROVIDERS = ("claude", "codex", "cursor")
FLY = frozenset(hr.FRONTIER_PROVIDERS)
BINARIES = {"claude": "/bin/claude", "codex": "/bin/codex", "cursor": "/bin/cursor-agent"}


@pytest.fixture(autouse=True)
def _gate_on(monkeypatch, tmp_path):
    monkeypatch.setenv("APIS_USAGE_GATE", "on")
    monkeypatch.setenv("APIS_USAGE_PROBE", "off")
    monkeypatch.setenv("APIS_HARNESS_USAGE_FILE", str(tmp_path / "usage.json"))
    monkeypatch.setenv("APIS_HARNESS_HEADROOM_FILE", str(tmp_path / "no-headroom.json"))
    # Claude is not enabled for local dispatch; the gate covers all three.
    monkeypatch.setenv("APIS_HARNESS_PROVIDERS", "codex,cursor")
    monkeypatch.setenv("APIS_USAGE_GATED_PROVIDERS", "claude,codex,cursor")
    for name in ("APIS_HARNESS_HEADROOM", "APIS_USAGE_STALE_SECONDS",
                 "APIS_USAGE_WEEKLY_CEILING_PERCENT", "APIS_USAGE_PACE_BURST_PERCENT",
                 "APIS_HARNESS_MIN_HEADROOM", "APIS_FLY_RUNNER_CLASSES",
                 "APIS_FLY_CLAUDE_MACHINE_ID"):  # fmt: skip
        monkeypatch.delenv(name, raising=False)
    hr.reset_state()
    yield
    hr.reset_state()


def _reading(provider: str, condition: str) -> None:
    """Put the Mac's usage reading for *provider* into *condition*."""
    now = time.time()
    if condition == "over-ceiling":
        hr.record_usage(provider, [
            {"name": "five_hour", "used_percent": 10.0,
             "resets_at": hr._iso_from_wall(now + 3600)},
            {"name": "weekly_all", "used_percent": 95.0,
             "resets_at": hr._iso_from_wall(now + 3 * 86400)},
        ], observed_at=now)  # fmt: skip
    elif condition == "stale":
        hr.record_usage(provider, [
            {"name": "weekly_all", "used_percent": 5.0,
             "resets_at": hr._iso_from_wall(now + 3 * 86400)},
        ], observed_at=now - 3 * 3600)  # fmt: skip
    elif condition == "failed-probe":
        hr.record_probe_failure(provider, "not logged in", observed_at=now)
    else:
        raise AssertionError(condition)


CONDITIONS = ("over-ceiling", "stale", "failed-probe")


@pytest.mark.parametrize("condition", CONDITIONS)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_fly_bound_dispatch_is_not_refused_by_the_macs_reading(provider, condition):
    _reading(provider, condition)
    # Bound for the Mac: refused, exactly as today.
    assert hr.provider_exclusion_reason(provider, BINARIES) is not None
    assert hr.provider_candidates(BINARIES, preferred=provider) == []
    # Bound for Fly: the Mac's reading does not apply.
    assert hr.provider_exclusion_reason(provider, BINARIES, fly_bound=FLY) is None
    assert hr.provider_candidates(BINARIES, preferred=provider, fly_bound=FLY) == [provider]


@pytest.mark.parametrize("condition", CONDITIONS)
def test_an_unpinned_fly_bound_dispatch_is_not_refused_by_the_macs_reading(condition):
    for provider in ("codex", "cursor"):
        _reading(provider, condition)
    assert hr.provider_candidates(BINARIES) == []
    assert hr.usage_gate_refusals_all(BINARIES)  # the local refusal, as today
    assert set(hr.provider_candidates(BINARIES, fly_bound=FLY)) == {"codex", "cursor"}
    assert hr.usage_gate_refusals_all(BINARIES, fly_bound=FLY) is None


def test_a_cooling_window_still_applies_to_a_fly_bound_dispatch():
    hr.record_cooling("codex", time.time() + 3600, reason="rate limit")
    assert hr.provider_candidates(BINARIES, preferred="codex", fly_bound=FLY) == []


def test_mac_read_headroom_does_not_apply_but_an_operator_override_does(monkeypatch):
    hr.record_exhausted("codex", time.time() + 3600)  # the Mac's login is exhausted
    assert hr.provider_candidates(BINARIES, preferred="codex") == []
    assert hr.provider_candidates(BINARIES, preferred="codex", fly_bound=FLY) == ["codex"]
    monkeypatch.setenv("APIS_HARNESS_HEADROOM", '{"cursor": 0.0}')  # the operator's choice
    assert hr.provider_candidates(BINARIES, preferred="cursor", fly_bound=FLY) == []


# ── Claude: selectable only when named for Fly, local list unchanged ─────────


@pytest.fixture
def claude_on_fly(monkeypatch):
    assert "claude" in fly_runner.LOGIN_PROVIDERS  # Claude runs on a Fly login machine
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_ID", "m-claude")
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")


def test_claude_is_selectable_for_fly_but_not_locally(claude_on_fly):
    assert hr.configured_providers() == ["codex", "cursor"]  # unchanged
    assert skill_runner._fly_routing(None, None) == (frozenset(), ())
    bound, extra = skill_runner._fly_routing("fly", None)
    assert extra == () and bound == FLY
    assert skill_runner._fly_routing(None, "carry_forward_check")[1] == ()
    assert "claude" not in hr.provider_candidates(BINARIES)
    assert "claude" not in hr.provider_candidates(BINARIES, fly_bound=bound, fly_extra=extra)
    named_bound, named_extra = skill_runner._fly_routing("fly", None, "claude")
    assert named_bound == FLY and named_extra == ("claude",)
    assert "claude" in hr.provider_candidates(BINARIES, fly_bound=named_bound,
                                               fly_extra=named_extra)
    assert skill_runner._fly_routing(None, "carry_forward_check", "claude")[1] == ("claude",)
    assert skill_runner._fly_routing("fly", None, "codex")[1] == ()
    assert skill_runner._fly_routing(None, None, "claude") == (frozenset(), ())
    assert hr.configured_providers() == ["codex", "cursor"]


def test_claude_is_not_selectable_for_fly_without_its_login_machine(claude_on_fly, monkeypatch):
    monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
    assert skill_runner._fly_routing("fly", None, "claude")[1] == ()


def test_claude_is_not_selectable_when_fly_does_not_run_it_on_a_login_machine(monkeypatch):
    monkeypatch.setattr(fly_runner, "LOGIN_PROVIDERS", frozenset({"codex", "cursor"}))
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_ID", "m-claude")
    assert skill_runner._fly_routing("fly", None, "claude")[1] == ()


# ── The fallback to the Mac is gated locally again ──────────────────────────


@pytest.mark.parametrize("condition", CONDITIONS)
def test_a_fallback_to_the_mac_is_checked_against_the_local_gate(monkeypatch, condition):
    monkeypatch.setattr(skill_runner, "_provider_binaries", lambda: dict(BINARIES))
    _reading("codex", condition)
    assert skill_runner._local_fallback_refusal("codex", pinned=True) is not None


def test_a_fallback_for_a_fly_only_provider_is_refused_on_the_mac(monkeypatch):
    monkeypatch.setattr(skill_runner, "_provider_binaries", lambda: dict(BINARIES))
    hr.record_usage("claude", [{"name": "weekly_all", "used_percent": 1.0,
                                "resets_at": hr._iso_from_wall(time.time() + 86400)}])
    reason = skill_runner._local_fallback_refusal("claude", pinned=False)
    assert reason and "not enabled for local dispatch" in reason


def test_a_fallback_with_a_good_local_reading_is_allowed(monkeypatch):
    monkeypatch.setattr(skill_runner, "_provider_binaries", lambda: dict(BINARIES))
    hr.record_usage("codex", [{"name": "weekly_all", "used_percent": 1.0,
                               "resets_at": hr._iso_from_wall(time.time() + 86400)}])
    assert skill_runner._local_fallback_refusal("codex", pinned=False) is None


# ── run_skill: the exemption end to end, with the attempt stubbed ───────────


def _stub_attempts(monkeypatch, *, on_fly: bool):
    calls = []

    async def once(skill, prompt, *, provider, **kw):
        calls.append((provider, kw))
        return skill_runner.SkillResult(
            skill, True, 0, "ok", "", provider=provider,
            remote_run_id="fly-abc" if on_fly else "",
        )  # fmt: skip

    monkeypatch.setattr(skill_runner, "_run_skill_once", once)
    monkeypatch.setattr(skill_runner, "_provider_binaries", lambda: dict(BINARIES))
    return calls


@pytest.mark.parametrize("provider", PROVIDERS)
def test_run_skill_sends_a_gated_provider_to_fly_and_reports_the_exemption(monkeypatch,
                                                                          provider):  # fmt: skip
    async def inline_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(asyncio, "to_thread", inline_to_thread)
    calls = _stub_attempts(monkeypatch, on_fly=True)
    if provider == "claude":
        monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_ID", "m-claude")
    _reading(provider, "over-ceiling")
    prompt = ("Use Claude for this Fly usage exemption check"
              if provider == "claude" else "task")
    result = asyncio.run(skill_runner.run_skill("lanius", prompt, role="lanius",
                                                provider=provider, runner="fly",
                                                required_provider=(
                                                    "claude" if provider == "claude" else None
                                                )))  # fmt: skip
    assert result.ok and [c[0] for c in calls] == [provider]
    assert calls[0][1]["local_fallback_check"] is not None  # a fallback re-checks
    assert "usage gate paced" in result.usage_gate_exempted


@pytest.mark.parametrize("provider", ("codex", "cursor"))
def test_run_skill_still_refuses_the_same_dispatch_bound_for_the_mac(monkeypatch, provider):
    calls = _stub_attempts(monkeypatch, on_fly=False)
    _reading(provider, "over-ceiling")
    result = asyncio.run(skill_runner.run_skill("lanius", "task", role="lanius",
                                                provider=provider, runner="local"))  # fmt: skip
    assert not result.ok and calls == []


def test_run_skill_bound_for_the_mac_gets_no_fallback_exemption(monkeypatch):
    calls = _stub_attempts(monkeypatch, on_fly=False)
    hr.record_usage("codex", [{"name": "weekly_all", "used_percent": 1.0,
                               "resets_at": hr._iso_from_wall(time.time() + 86400)}])
    result = asyncio.run(skill_runner.run_skill("lanius", "task", role="lanius",
                                                provider="codex"))  # fmt: skip
    assert result.ok and calls[0][1]["local_fallback_check"] is None
    assert result.usage_gate_exempted == ""


def test_a_pinned_fly_only_provider_falling_back_to_the_mac_is_refused_there(
        monkeypatch):
    # dispatch_role --provider claude --runner fly, with Claude off for the Mac:
    # pinning Claude to Fly must not let a fallback run it on the Mac.
    # Red before the fix: the pinned exemption skipped the enablement check
    # and the check returned None (Claude would have run locally).
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_ID", "m-claude")
    calls = _stub_attempts(monkeypatch, on_fly=True)
    hr.record_usage("claude", [{"name": "weekly_all", "used_percent": 1.0,
                                "resets_at": hr._iso_from_wall(time.time() + 86400)}])
    result = asyncio.run(skill_runner.run_skill("lanius", "task", role="lanius",
                                                provider="claude", runner="fly",
                                                required_provider="claude"))  # fmt: skip
    assert result.ok and [c[0] for c in calls] == ["claude"]
    reason = calls[0][1]["local_fallback_check"]("claude")
    assert reason and "not enabled for local dispatch" in reason


def test_a_pinned_locally_enabled_provider_keeps_its_fallback_exemption(monkeypatch):
    calls = _stub_attempts(monkeypatch, on_fly=True)
    hr.record_usage("codex", [{"name": "weekly_all", "used_percent": 1.0,
                               "resets_at": hr._iso_from_wall(time.time() + 86400)}])
    asyncio.run(skill_runner.run_skill("lanius", "task", role="lanius",
                                       provider="codex", runner="fly"))  # fmt: skip
    assert calls[0][1]["local_fallback_check"]("codex") is None


# ── Operator overrides always win, for Fly-bound dispatches too ─────────────
# The Fly exemption removes ONLY the Mac's own readings, and it removes them
# from the evidence BEFORE resolution: a Mac reading can then neither stand as
# the value nor outvote or expire an operator's override.

OVERRIDE_KINDS = ("manual", "dated", "undated")


def _override_zero(tmp_path, provider: str, kind: str, *, expired: bool = False) -> None:
    """The operator sets *provider*'s headroom to zero, in the override file."""
    now = time.time()
    if kind == "manual":
        value = {"headroom": 0.0, "cooldown_reason": "manual"}
    elif kind == "dated":
        until = now - 60 if expired else now + 3600
        value = {"headroom": 0.0, "cooldown_until": hr._iso_from_wall(until)}
    else:
        value = 0.0
    path = tmp_path / "no-headroom.json"
    path.write_text(json.dumps({provider: value}), encoding="utf-8")
    past = now - 600  # written before the Mac reading below is observed
    os.utime(path, (past, past))


def _mac_reading(provider: str, state: str) -> None:
    now = time.time()
    if state == "exhausted":
        hr.record_exhausted(provider, now + 3600, observed_at=now)
    else:  # healthy, from the provider's own probe, observed after the override
        hr.record_usage(provider, [{"name": "weekly_all", "used_percent": 1.0,
                                    "resets_at": hr._iso_from_wall(now + 86400)}],
                        observed_at=now, provider_probe=True)  # fmt: skip


@pytest.mark.parametrize("state", ["exhausted", "healthy"])
@pytest.mark.parametrize("kind", OVERRIDE_KINDS)
@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_operator_zero_override_refuses_a_fly_bound_dispatch(tmp_path, provider, kind,
                                                               state):  # fmt: skip
    _override_zero(tmp_path, provider, kind)
    _mac_reading(provider, state)
    assert hr.provider_candidates(BINARIES, preferred=provider, fly_bound=FLY) == []
    reason = hr.provider_exclusion_reason(provider, BINARIES, fly_bound=FLY)
    assert reason and "headroom=0.000" in reason


@pytest.mark.parametrize("provider", PROVIDERS)
def test_no_override_and_an_exhausted_mac_reading_admits_a_fly_bound_dispatch(provider):
    _mac_reading(provider, "exhausted")
    assert hr.provider_candidates(BINARIES, preferred=provider) == []  # local: refused
    assert hr.provider_candidates(BINARIES, preferred=provider, fly_bound=FLY) == [provider]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_expired_dated_override_no_longer_refuses(tmp_path, provider):
    _override_zero(tmp_path, provider, "dated", expired=True)
    _mac_reading(provider, "exhausted")
    assert hr.provider_candidates(BINARIES, preferred=provider, fly_bound=FLY) == [provider]
    _override_zero(tmp_path, provider, "dated")
    assert hr.provider_candidates(BINARIES, preferred=provider, fly_bound=FLY) == []


def _exemption_after_resolution(fly_bound=(), *, now_wall=None):
    """The rejected design: resolve first, then rewrite a Mac-read value."""
    return {
        provider: (1.0 if provider in fly_bound and source in hr.MAC_READING_SOURCES
                   else value)
        for provider, (value, source) in hr.headroom_resolution(now_wall=now_wall).items()
    }  # fmt: skip


@pytest.mark.parametrize("kind,state", [("undated", "exhausted"), ("dated", "healthy")])
def test_an_exemption_applied_after_resolution_would_admit_it(tmp_path, monkeypatch,
                                                              kind, state):  # fmt: skip
    """The tests above go red against the post-resolution exemption: under it
    the Mac reading outvotes the operator's zero and is then rewritten."""
    _override_zero(tmp_path, "codex", kind)
    _mac_reading("codex", state)
    assert hr.provider_candidates(BINARIES, preferred="codex", fly_bound=FLY) == []
    monkeypatch.setattr(hr, "_headroom_for", _exemption_after_resolution)
    assert hr.provider_candidates(BINARIES, preferred="codex", fly_bound=FLY) == ["codex"]


# ── The explanation for an unpinned seated review uses selection's inputs ───


def test_a_seated_review_names_the_fly_reason_not_the_macs_reading(monkeypatch, tmp_path):
    monkeypatch.setenv("APIS_HARNESS_PROVIDERS", "claude,codex,cursor")
    calls = _stub_attempts(monkeypatch, on_fly=True)
    binaries = dict(BINARIES, codex=None)  # codex is not installed
    monkeypatch.setattr(skill_runner, "_provider_binaries", lambda: dict(binaries))
    _reading("claude", "over-ceiling")  # the Mac's own Claude login is over its ceiling
    _override_zero(tmp_path, "claude", "manual")  # and the operator has held Claude out
    fly = asyncio.run(skill_runner.run_skill("lanius", "task", role="lanius", runner="fly",
                                             owns_pending_gate=True))  # fmt: skip
    assert not fly.ok and calls == []
    assert "claude=headroom=0.000" in fly.error  # the reason selection actually used
    assert "usage gate" not in fly.error and "pace" not in fly.error
    hr.reset_state()
    local = asyncio.run(skill_runner.run_skill("lanius", "task", role="lanius",
                                               owns_pending_gate=True))  # fmt: skip
    # Bound for the Mac, the Mac's usage gate is the real reason, and is named.
    assert not local.ok and "usage gate" in local.error and "claude" in local.error


# ── A Fly lens skips an unnamed provider and handles pinned refusals ────────


def test_unnamed_lens_does_not_select_fly_only_claude_as_a_preference(monkeypatch):
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "lens_review:arch")
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_ID", "m-claude")
    monkeypatch.setattr(skill_runner, "_provider_binaries", lambda: dict(BINARIES))
    for provider in ("claude", "codex"):
        hr.record_usage(provider, [{"name": "weekly_all", "used_percent": 1.0,
                                    "resets_at": hr._iso_from_wall(time.time() + 86400)}])
    calls = []

    async def once(skill, prompt, *, provider, **kw):
        calls.append(provider)
        return skill_runner.SkillResult(skill, True, 0, "VERDICT: approve", "", provider=provider)

    monkeypatch.setattr(skill_runner, "_run_skill_once", once)
    result = asyncio.run(skill_runner.run_skill(
        "waxwing", "review", role="waxwing", model="m", preferred_provider="claude",
        seated_reviewer=True, github_read_only=True, include_github_contract=True,
        action_class="lens_review:arch", repository="owner/repo"))  # fmt: skip
    assert calls == ["codex"]
    assert result.ok and result.stdout == "VERDICT: approve"


def test_a_pinned_provider_fly_and_the_mac_both_decline_is_not_failed_over(monkeypatch):
    async def inline_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(asyncio, "to_thread", inline_to_thread)
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "lens_review:arch")
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_ID", "m-claude")
    monkeypatch.setattr(skill_runner, "_provider_binaries", lambda: dict(BINARIES))
    calls = []

    async def once(skill, prompt, *, provider, **kw):
        calls.append(provider)
        return skill_runner.SkillResult(skill, False, None, "", "", provider=provider,
                                        error="fly runner fell back to the Mac",
                                        fly_local_fallback_refused=True)  # fmt: skip

    monkeypatch.setattr(skill_runner, "_run_skill_once", once)
    result = asyncio.run(skill_runner.run_skill(
        "waxwing", "Use Claude for this pinned Fly review", role="waxwing",
        model="m", provider="claude", required_provider="claude",
        action_class="lens_review:arch", repository="owner/repo"))  # fmt: skip
    assert calls == ["claude"] and not result.ok and result.fly_local_fallback_refused
