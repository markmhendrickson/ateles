"""A task nobody scored gets a real producer score before the gate (ateles#1142).

Before this change the gate read a mechanical estimate for almost every
dispatched task (0.76 for an owned, recognised task with no linked context, under
the 0.85 threshold), so the task was checkpointed with the reason "not scored by
a producer — score is a mechanical estimate". ~565 checkpoints were pending on
that reason alone.

These tests drive the REAL `apis.dispatch_task` — the gate, `_resolve_confidence`,
`evaluate_gate` and the producer scorer are all the production code. Only the
edges are stubbed: Neotoma writes, the agent spawn, and the model call itself
(the scorer's injected runner), because there is no model to call in a test.

What the headline tests looked like RED (apis.py without the producer call):

    test_unscored_low_blast_task_is_scored_then_gated_on_that_score_high
        AssertionError: the producer was never asked
    test_unscored_low_blast_task_is_scored_then_gated_on_that_score_low
        AssertionError: assert 0.76 == 0.4   (the gate decided on the mechanical
        estimate: reason='not scored by a producer — score is a mechanical
        estimate', confidence_unscored=True, confidence_source='')

The failure-path and high-blast tests pass both before and after: they pin the
behaviour that must NOT change.

Run: pytest execution/daemons/apis/test_producer_confidence_on_dispatch.py -v
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import apis  # noqa: E402
import model_tiering  # noqa: E402
import producer_confidence  # noqa: E402
from lib.daemon_runtime.gating import BlastRadius, ExecutionPolicy  # noqa: E402
from unroutable_ledger import UnroutableLedger  # noqa: E402

MECHANICAL = 0.76  # owner + recognised action, no context, no recurrences
BINDING = {"claude": {"local": "m-local", "mechanical": "m-mech", "mid": "m-mid", "top": "m-top"}}


class _Notifier:
    def __init__(self):
        self.sent: list[str] = []

    def send(self, message, priority=None, handler=None, **kwargs):
        self.sent.append(message)

    def clear_dedupe(self, key):
        pass


class _SpawnResult:
    ok = True
    pr_url = None
    detail = "stubbed"


@pytest.fixture
def world(monkeypatch, tmp_path):
    """Stub every edge dispatch_task touches; return what it recorded."""
    monkeypatch.setattr(apis, "_unroutable", UnroutableLedger(path=tmp_path / "l.json"))
    monkeypatch.setattr(apis, "_created_seen", {})
    monkeypatch.setattr(apis, "READINESS_GATE", False)
    monkeypatch.setattr(apis, "RUN_CONVERSATIONS", False)

    rec = {
        "briefs": [], "spawns": [], "statuses": [], "runner_calls": [],
        "assessments": [], "events": [], "assessment_ok": True,
        "status": "pending",
    }

    def _assess(**kw):
        rec["assessments"].append(kw)
        rec["events"].append("assessment")
        return "ent_assessment" if rec["assessment_ok"] else None

    monkeypatch.setattr(apis, "write_producer_assessment", _assess)

    def _set_status(entity_id, status, **kw):
        rec["statuses"].append((entity_id, status, kw.get("reason")))
        rec["status"] = getattr(status, "value", status)
        return True

    monkeypatch.setattr(apis, "set_task_status", _set_status)
    monkeypatch.setattr(apis, "fetch_task_snapshot", lambda _id: {"status": rec["status"]})
    monkeypatch.setattr(apis, "fetch_task_record", lambda _id: {"entity_id": _id})
    monkeypatch.setattr(apis, "fetch_entity_user_id", lambda _id: "usr_test")
    monkeypatch.setattr(
        apis,
        "_record_snapshot",
        lambda record: {
            "status": "awaiting_approval",
            "blocked_reason": next(
                (r for _i, s, r in reversed(rec["statuses"]) if r), None
            ),
        },
    )
    monkeypatch.setattr(
        apis,
        "write_checkpoint_brief",
        lambda **kw: rec["briefs"].append(kw) or "ent_brief",
    )

    async def _spawn(skill, entity_id, *a, **kw):
        rec["events"].append("spawn")
        rec["spawns"].append((skill, entity_id))
        return _SpawnResult()

    monkeypatch.setattr(apis, "_spawn_harness_skill", _spawn)
    # The in-process fallback policy: the same thresholds and blast sets the
    # gate uses when Neotoma is unreachable.
    monkeypatch.setattr(
        apis,
        "resolve_policy_for_agent",
        lambda _skill: ExecutionPolicy(entity_id="fallback", loaded=False),
    )
    # Tiering config the scorer reads: nothing mapped (so the class default
    # applies) and a vendor binding present.
    monkeypatch.setattr(model_tiering, "configured_action_policy", lambda: {})
    monkeypatch.setattr(model_tiering, "configured_vendor_binding", lambda: BINDING)
    return rec


def _runner(world, reply: str | Exception, ok: bool = True):
    async def run(prompt: str, tier=None, task_entity_id: str = ""):
        world["runner_calls"].append(prompt)
        if isinstance(reply, Exception):
            raise reply
        return ok, reply, "claude"

    return run


@pytest.fixture
def scorer(monkeypatch, world):
    """Install a model reply as the scorer's runner."""

    def install(reply, ok=True):
        monkeypatch.setattr(producer_confidence, "_default_runner", _runner(world, reply, ok))

    return install


def _dispatch(snapshot: dict, entity_id: str = "ent_task_1") -> _Notifier:
    notifier = _Notifier()
    asyncio.run(
        apis.dispatch_task(
            entity_id, snapshot, trigger="created", notifier=notifier,
            snapshot_hydrated=True,
        )
    )
    return notifier


def _task(**over) -> dict:
    task = {
        "title": "Tidy the notes index",
        "body": "Re-sort the local notes index alphabetically. Local file only.",
        "assigned_to": "cicada",
        "action_type": "local_edit",  # LOW blast under the fallback policy
        "status": "pending",
    }
    task.update(over)
    return task


def _only_brief(world) -> dict:
    assert len(world["briefs"]) == 1, f"expected one checkpoint brief, got {world['briefs']}"
    return world["briefs"][0]


def _approved_build(monkeypatch, **over):
    monkeypatch.setattr(
        apis, "resolve_policy_for_agent",
        lambda _skill: ExecutionPolicy(entity_id="policy", loaded=True),
    )
    monkeypatch.setattr(apis, "_fetch_entity", lambda _id: {
        "entity_type": "plan", "snapshot": {"status": "approved"},
    })
    task = _task(assigned_to="cicada", owner="Codex session",
                 plan_id="ent_approved_plan", action_type="open_or_merge_pr")
    task.update(over)
    return task


def test_session_filed_approved_pr_build_is_scored_and_dispatched(world, scorer, monkeypatch):
    scorer('{"confidence": 0.93, "rationale": "approved and scoped"}')
    _dispatch(_approved_build(monkeypatch))
    assert world["runner_calls"]
    assert world["briefs"] == []
    assert world["spawns"] == [("cicada", "ent_task_1")]


def test_session_filed_approved_pr_build_with_low_score_stays_held(world, scorer, monkeypatch):
    scorer('{"confidence": 0.40}')
    _dispatch(_approved_build(monkeypatch))
    assert world["spawns"] == []
    assert _only_brief(world)["decision"].reason == "below confidence threshold"


def test_session_filed_approved_pr_build_with_explicit_low_score_stays_held(
    world, scorer, monkeypatch
):
    scorer('{"confidence": 0.40}')
    _dispatch(_approved_build(monkeypatch, confidence=0.40))
    assert len(world["runner_calls"]) == 1
    assert world["spawns"] == []
    assert _only_brief(world)["decision"].reason == "below confidence threshold"


def test_stored_high_score_cannot_override_low_producer_score(world, scorer, monkeypatch):
    scorer('{"confidence": 0.40}')
    _dispatch(_approved_build(monkeypatch, confidence=0.95))
    assert len(world["runner_calls"]) == 1
    assert world["spawns"] == []
    assert _only_brief(world)["decision"].confidence == 0.40


def test_existing_score_without_proven_assessment_keeps_pr_build_held(
    world, scorer, monkeypatch
):
    scorer('{"confidence": 0.93}')
    world["assessment_ok"] = False
    _dispatch(_approved_build(monkeypatch, confidence=0.95))
    assert len(world["runner_calls"]) == 1
    assert world["spawns"] == []
    assert _only_brief(world)["decision"].action.value.startswith("checkpoint")


def test_existing_score_gets_proven_assessment_before_pr_dispatch(
    world, scorer, monkeypatch
):
    scorer('{"confidence": 0.93}')
    _dispatch(_approved_build(monkeypatch, confidence=0.40))
    assert len(world["runner_calls"]) == 1
    assert world["events"] == ["assessment", "spawn"]
    assert world["assessments"][0]["value"] == 0.93
    assert world["assessments"][0]["source"] == producer_confidence.PRODUCER_SOURCE
    assert world["spawns"] == [("cicada", "ent_task_1")]


def test_existing_score_cannot_dispatch_when_scorer_is_disabled(
    world, scorer, monkeypatch
):
    monkeypatch.setenv("APIS_PRODUCER_SCORER", "0")
    world["assessment_ok"] = False
    _dispatch(_approved_build(monkeypatch, confidence=0.95))
    assert world["runner_calls"] == []
    assert world["spawns"] == []
    assert world["briefs"]


@pytest.mark.parametrize("reply,ok", [
    ('{"confidence": 0.93}', False),
    ('{"confidence": "bad"}', True),
    (RuntimeError("scorer failed"), True),
])
def test_existing_score_is_held_when_scorer_refuses_or_fails(
    world, scorer, monkeypatch, reply, ok
):
    scorer(reply, ok=ok)
    _dispatch(_approved_build(monkeypatch, confidence=0.95))
    assert len(world["runner_calls"]) == 1
    assert world["spawns"] == []
    assert "scorer refused" in _only_brief(world)["plan_summary"]


def test_approved_task_parent_is_scored_and_dispatched(world, scorer, monkeypatch):
    scorer('{"confidence": 0.93}')
    task = _approved_build(monkeypatch)
    monkeypatch.setattr(apis, "_fetch_entity", lambda _id: {
        "entity_type": "task", "snapshot": {"status": "approved"},
    })
    _dispatch(task)
    assert world["runner_calls"]
    assert world["spawns"] == [("cicada", "ent_task_1")]


@pytest.mark.parametrize("task_user,parent_user,raises", [
    (None, "usr_test", False),
    ("usr_test", None, False),
    ("usr_test", "usr_other", False),
    ("usr_test", "usr_test", True),
    (42, 42, False),
    (["usr_test"], ["usr_test"], False),
    ({"id": "usr_test"}, {"id": "usr_test"}, False),
    ("", "", False),
    (" ", " ", False),
])
def test_unproven_same_tenant_keeps_pr_build_held(
    world, scorer, monkeypatch, task_user, parent_user, raises
):
    scorer('{"confidence": 0.99}')
    task = _approved_build(monkeypatch)
    reads = 0

    def tenant_for(entity_id):
        nonlocal reads
        reads += 1
        if raises and reads == 1:
            raise RuntimeError("tenant read failed")
        if reads > 2:
            return "usr_test"  # checkpoint tenant lookup after proof fails
        return task_user if entity_id == "ent_task_1" else parent_user

    monkeypatch.setattr(apis, "fetch_entity_user_id", tenant_for)
    _dispatch(task)
    assert world["runner_calls"] == []
    assert world["spawns"] == []
    assert world["briefs"]
    assert "tenant not proven" in _only_brief(world)["plan_summary"]


@pytest.mark.parametrize("parent", [
    None,
    {"entity_type": "plan", "snapshot": {"status": "pending"}},
    {"entity_type": "plan", "snapshot": {}},
    {"entity_type": "issue", "snapshot": {"status": "approved"}},
    {"entity_type": "plan", "snapshot": None},
    {"entity_type": "task", "snapshot": []},
])
def test_unproven_parent_keeps_build_held(world, scorer, monkeypatch, parent):
    scorer('{"confidence": 0.99}')
    task = _approved_build(monkeypatch)
    monkeypatch.setattr(apis, "_fetch_entity", lambda _id: parent)
    _dispatch(task)
    assert world["runner_calls"] == []
    assert world["spawns"] == []
    assert world["briefs"]
    reason = (
        "parent not approved"
        if isinstance(parent, dict) and parent.get("entity_type") == "plan"
        and isinstance(parent.get("snapshot"), dict)
        else "parent unreadable"
    )
    assert reason in _only_brief(world)["plan_summary"]


def test_parent_read_failure_keeps_build_held(world, scorer, monkeypatch):
    scorer('{"confidence": 0.99}')
    task = _approved_build(monkeypatch)

    def unreadable(_id):
        raise RuntimeError("read failed")

    monkeypatch.setattr(apis, "_fetch_entity", unreadable)
    _dispatch(task)
    assert world["runner_calls"] == []
    assert world["spawns"] == []
    assert world["briefs"]
    assert "parent unreadable" in _only_brief(world)["plan_summary"]


@pytest.mark.parametrize("changes,reason", [
    ({"owner": None}, "missing session owner"),
    ({"plan_id": None}, "missing or malformed parent id"),
    ({"plan_id": "123"}, "missing or malformed parent id"),
    ({"plan_id": "ent_"}, "missing or malformed parent id"),
    ({"plan_id": "ent_approved_plan "}, "missing or malformed parent id"),
    ({"plan_id": "ent_task_1"}, "missing or malformed parent id"),
])
def test_each_pr_proof_failure_has_its_own_held_reason(
    world, scorer, monkeypatch, changes, reason
):
    scorer('{"confidence": 0.99}')
    _dispatch(_approved_build(monkeypatch, **changes))
    assert world["runner_calls"] == []
    assert world["spawns"] == []
    assert reason in _only_brief(world)["plan_summary"]


def test_unreadable_policy_keeps_build_held(world, scorer, monkeypatch):
    scorer('{"confidence": 0.99}')
    task = _approved_build(monkeypatch)
    monkeypatch.setattr(
        apis, "resolve_policy_for_agent",
        lambda _skill: ExecutionPolicy(entity_id="fallback", loaded=False),
    )
    _dispatch(task)
    assert world["runner_calls"] == []
    assert world["spawns"] == []
    assert world["briefs"]
    assert "PR-only policy not proven" in _only_brief(world)["plan_summary"]


@pytest.mark.parametrize("changes", [
    # A routable non-builder reaches the gate; an unknown assignee exits earlier.
    {"assigned_to": "monedula"},
    {"action_type": "merge_pr"},
    {"action_type": "send_external_comms"},
    {"action_type": "payment"},
    {"action_type": "git_push"},
    {"action_type": "release"},
    {"action_type": "delete_entity_or_data"},
    {"action_type": "unknown_action"},
    {"owner": None},
    {"owner": "operator"},
    {"plan_id": None},
    {"plan_id": "123"},
    {"plan_id": "ent_task_1"},
    {"task_type": "existing_pr_correction"},
])
def test_session_build_exception_excludes_other_actions_and_non_session_tasks(
    world, scorer, monkeypatch, changes
):
    scorer('{"confidence": 0.99}')
    _dispatch(_approved_build(monkeypatch, **changes))
    assert world["runner_calls"] == []
    assert world["spawns"] == []
    assert world["briefs"]


def test_unowned_pr_build_is_not_dispatched(world, scorer, monkeypatch):
    scorer('{"confidence": 0.99}')
    _dispatch(_approved_build(monkeypatch, assigned_to=None, owner=None))
    assert world["runner_calls"] == []
    assert world["spawns"] == []


# ── 1. an unscored low-blast task is scored, then gated on that score ────────


def test_unscored_low_blast_task_is_scored_then_gated_on_that_score_high(world, scorer):
    scorer('{"confidence": 0.93, "rationale": "well specified, local only"}')
    _dispatch(_task())
    assert world["runner_calls"], "the producer was never asked"
    assert world["briefs"] == [], (
        "held for the operator; the gate decided on the mechanical estimate: "
        f"reason={world['statuses'][-1][2]!r}"
    )
    assert world["spawns"] == [("cicada", "ent_task_1")]


def test_unscored_low_blast_task_is_scored_then_gated_on_that_score_low(world, scorer):
    scorer('{"confidence": 0.40, "rationale": "ambiguous target"}')
    _dispatch(_task())
    brief = _only_brief(world)
    decision = brief["decision"]
    assert world["spawns"] == []
    assert decision.confidence == 0.4
    # A producer judged it low: the honest reason, not "never scored".
    assert decision.confidence_unscored is False
    assert decision.reason == "below confidence threshold"
    assert decision.blast_radius == BlastRadius.LOW


def test_producer_score_is_recorded_as_such(world, scorer):
    scorer('{"confidence": 0.40}')
    _dispatch(_task())
    brief = _only_brief(world)
    assert brief["decision"].confidence_source == producer_confidence.PRODUCER_SOURCE
    assert producer_confidence.PRODUCER_SOURCE in brief["plan_summary"]


def test_the_scorer_runs_on_the_cheap_tier_never_top(world, scorer):
    resolved = model_tiering.resolve_tier(model_tiering.ACTION_CONFIDENCE_SCORING)
    assert resolved.tier in producer_confidence.ALLOWED_TIERS
    assert resolved.tier != "top"


# ── 2. every scorer failure leaves the task checkpointed, as today ───────────


@pytest.mark.parametrize(
    "reply",
    [
        "I think this is fine",                  # no JSON
        '{"confidence": 1.5}',                   # out of range: rejected, not clamped
        '{"confidence": -0.1}',
        '{"confidence": "0.99"}',                # string, not a number
        '{"confidence": true}',                  # bool is not a score
        '{"confidence": NaN}',                   # non-finite
        '{"rationale": "no number"}',
        "",
    ],
)
def test_unusable_reply_never_auto_executes(world, scorer, reply):
    scorer(reply)
    _dispatch(_task())
    _assert_checkpointed_as_unscored(world)


def test_scorer_not_ok_means_checkpointed(world, scorer):
    # What run_skill returns when the usage/pace gate refuses: not ok.
    scorer('{"confidence": 0.99}', ok=False)
    _dispatch(_task())
    _assert_checkpointed_as_unscored(world)


def test_scorer_crash_means_checkpointed(world, scorer):
    scorer(RuntimeError("harness exploded"))
    _dispatch(_task())
    _assert_checkpointed_as_unscored(world)


def test_scorer_timeout_means_checkpointed(world, monkeypatch):
    async def wedged(prompt, tier=None, task_entity_id=""):
        world["runner_calls"].append(prompt)
        await asyncio.sleep(30)
        return True, '{"confidence": 0.99}', "claude"

    monkeypatch.setattr(producer_confidence, "_default_runner", wedged)
    monkeypatch.setattr(producer_confidence, "SCORER_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(producer_confidence, "TIMEOUT_GRACE_SECONDS", 0.05)
    _dispatch(_task())
    _assert_checkpointed_as_unscored(world)


def test_usage_gate_refusal_through_the_real_runner_means_checkpointed(world, monkeypatch):
    """The default runner, not a stub: run_skill refusing (pace gate) is a
    not-ok SkillResult, and the task stays unscored."""
    import skill_runner

    async def refused(skill, prompt, **kw):
        world["runner_calls"].append(prompt)
        assert kw["action_class"] == model_tiering.ACTION_CONFIDENCE_SCORING
        assert kw["local_review"] is True  # inference-only authority
        assert kw["inference_only"] is True  # and no tools at all
        assert kw["provider"] == "claude"
        assert kw["resolved_tier"].tier in producer_confidence.ALLOWED_TIERS
        assert kw["task_entity_id"] == "ent_task_1"
        return skill_runner.SkillResult(
            skill, False, None, "", "", error="usage gate refused",
            cooled_until="2026-10-06T20:00:00+02:00",
        )

    monkeypatch.setattr(skill_runner, "run_skill", refused)
    _dispatch(_task())
    assert world["runner_calls"], "the default runner was never reached"
    _assert_checkpointed_as_unscored(world)


def _assert_checkpointed_as_unscored(world):
    brief = _only_brief(world)["decision"]
    assert world["spawns"] == [], "a failed scorer must never auto-execute"
    assert brief.confidence_unscored is True
    assert brief.confidence == MECHANICAL
    assert brief.confidence_source == ""
    assert "mechanical estimate" in brief.reason


# ── 3. where the scorer must not run, nothing changes ────────────────────────


@pytest.mark.parametrize(
    "action_type, assigned_to, expected_reason",
    [
        # high blast: gated on blast radius, reason text unchanged
        ("open_or_merge_pr", "cicada", "propose alternatives"),
        ("payment", "monedula", "propose alternatives"),
        # never-tier: a reserved type keeps the operator-only reason
        ("operator_only", "cicada", "operator-only"),
        # unrecognised: still NEVER, not LOW, but the reason names the type and
        # says the policy does not classify it, rather than calling it operator-only
        (
            "a_brand_new_action_nobody_classified",
            "cicada",
            "unclassified action type 'a_brand_new_action_nobody_classified' — "
            "the execution policy does not classify it",
        ),
    ],
)
def test_high_blast_and_unrecognised_actions_are_not_scored_and_stay_gated(
    world, scorer, action_type, assigned_to, expected_reason
):
    scorer('{"confidence": 0.99}')
    _dispatch(_task(action_type=action_type, assigned_to=assigned_to))
    assert world["runner_calls"] == [], "a high-blast task must not spend a scoring call"
    brief = _only_brief(world)["decision"]
    assert world["spawns"] == []
    assert expected_reason in brief.reason
    if expected_reason.startswith("unclassified action type"):
        assert brief.blast_radius == BlastRadius.NEVER
        assert "operator-only" not in brief.reason
    assert brief.confidence_source == ""
    if brief.blast_radius == BlastRadius.HIGH:
        assert brief.confidence == MECHANICAL
        assert brief.confidence_unscored is True


def test_a_task_that_already_carries_a_score_is_not_rescored(world, scorer):
    scorer('{"confidence": 0.10}')
    _dispatch(_task(confidence=0.95))
    assert world["runner_calls"] == []
    assert world["spawns"] == [("cicada", "ent_task_1")]


def test_a_gate_override_redispatch_is_not_scored(world, scorer, monkeypatch):
    scorer('{"confidence": 0.10}')
    monkeypatch.setattr(apis, "_release_lifecycle_proven", lambda *a, **k: True)
    asyncio.run(
        apis.dispatch_task(
            "ent_task_1", _task(), trigger="approved", notifier=_Notifier(),
            snapshot_hydrated=True, gate_override=True,
        )
    )
    assert world["runner_calls"] == []


# ── 4. tier guard: the scorer is never run on the top tier ───────────────────


def test_policy_that_maps_the_class_to_top_switches_the_scorer_off(world, scorer, monkeypatch):
    scorer('{"confidence": 0.99}')
    monkeypatch.setattr(
        model_tiering, "configured_action_policy",
        lambda: {model_tiering.ACTION_CONFIDENCE_SCORING: "top"},
    )
    _dispatch(_task())
    assert world["runner_calls"] == []
    _assert_checkpointed_as_unscored(world)


def test_no_vendor_binding_switches_the_scorer_off(world, scorer, monkeypatch):
    """No binding means the provider's ambient model — possibly the top one."""
    scorer('{"confidence": 0.99}')
    monkeypatch.setattr(model_tiering, "configured_vendor_binding", lambda: {})
    _dispatch(_task())
    assert world["runner_calls"] == []
    _assert_checkpointed_as_unscored(world)


def test_kill_switch(world, scorer, monkeypatch):
    scorer('{"confidence": 0.99}')
    monkeypatch.setenv("APIS_PRODUCER_SCORER", "0")
    _dispatch(_task())
    assert world["runner_calls"] == []
    _assert_checkpointed_as_unscored(world)


@pytest.mark.parametrize("tier", ["local", "mechanical", "mid"])
def test_policy_may_choose_any_cheap_tier(world, scorer, monkeypatch, tier):
    scorer('{"confidence": 0.93}')
    monkeypatch.setattr(
        model_tiering, "configured_action_policy",
        lambda: {model_tiering.ACTION_CONFIDENCE_SCORING: tier},
    )
    _dispatch(_task())
    assert world["runner_calls"]
    assert world["spawns"]


def test_other_unmapped_classes_still_fail_up_to_top():
    """The class default is not a general "unmapped means cheap" rule."""
    resolved = model_tiering.resolve_tier("a_class_nobody_wrote_down", policy={})
    assert (resolved.tier, resolved.source) == ("top", "unresolved_class")


# ── 5. the score is bounded by the rubric's own floors ───────────────────────


def test_a_producer_cannot_score_past_a_hard_floor(world, monkeypatch):
    monkeypatch.setattr(model_tiering, "configured_action_policy", lambda: {})
    monkeypatch.setattr(model_tiering, "configured_vendor_binding", lambda: BINDING)

    async def run(prompt, tier=None, task_entity_id=""):
        return True, '{"confidence": 0.99, "rationale": "trust me"}', "claude"

    attempt = asyncio.run(
        producer_confidence.score_unscored_task(
            _task(),
            action_type="local_edit",
            policy=ExecutionPolicy(entity_id="fallback", loaded=False),
            mechanical_value=0.4,
            runner=run,
        )
    )
    assert attempt.score is not None and attempt.score.value == 0.4


# ── 6. the reply parser: the whole reply is one small object ─────────────────


@pytest.mark.parametrize(
    "text, expected",
    [
        ('{"confidence": 0.5}', 0.5),
        ('{"confidence": 0}', 0.0),
        ('{"confidence": 1}', 1.0),
        ('  {"confidence": 0.7, "rationale": "ok"}\n', 0.7),
        ('```json\n{"confidence": 0.7}\n```', 0.7),
        ('{"result": "{\\"confidence\\": 0.6}"}', 0.6),  # recognised envelope
    ],
)
def test_parse_reply_accepts_exactly_one_clean_object(text, expected):
    parsed = producer_confidence.parse_reply(text)
    assert parsed is not None and parsed[0] == expected


STRUCTURALLY_INVALID = [
    '{"confidence": 0.1, "rationale": {"confidence": 0.99}}',
    '[{"confidence": 0.99}]',
    '{"confidence": 0.99} {"confidence":}',
    '{"confidence": 0.1} {"confidence": 0.99}',
    '{"confidence": 0.1, "confidence": 0.99}',
    'Sure! {"confidence": 0.99}',
    '{"confidence": 0.99} Thanks.',
    '{"confidence": 0.9, "extra": 1}',
    '{"confidence": 0.9, "rationale": 5}',
    '{"result": "{\\"confidence\\": 0.9}", "extra": 1}',
    '{"result": "{\\"result\\": \\"{}\\"}"}',
    '```json\n{"confidence": 0.9}\n``` and more',
]

SCALAR_INVALID = [
    '{"confidence": 1.0001}', '{"confidence": "1"}', '{"confidence": null}',
    '{"confidence": [0.5]}', '{"confidence": true}', '{"confidence": NaN}',
    '{"confidence": Infinity}', '{"confidence": 1e999}', "confidence: 0.9", "{", "", None,
]


@pytest.mark.parametrize("text", STRUCTURALLY_INVALID + SCALAR_INVALID)
def test_parse_reply_rejects_everything_else(text):
    assert producer_confidence.parse_reply(text) is None


@pytest.mark.parametrize("text", STRUCTURALLY_INVALID)
def test_structurally_invalid_reply_never_auto_executes(world, scorer, text):
    """None of these is exactly one score object; none may reach the gate."""
    scorer(text)
    _dispatch(_task())
    _assert_checkpointed_as_unscored(world)


# ── 7. the gate compares the validated value, unrounded ──────────────────────


@pytest.mark.parametrize("value", [0.8499, 0.8496, 0.84999999, 0.849])
def test_a_score_below_the_threshold_cannot_cross_it(world, scorer, value):
    scorer('{"confidence": %r}' % value)
    _dispatch(_task())
    brief = _only_brief(world)["decision"]
    assert world["spawns"] == []
    assert brief.confidence == value  # not rounded on the way to the gate
    assert brief.confidence < brief.threshold
    assert brief.reason == "below confidence threshold"


@pytest.mark.parametrize("value", [0.85, 0.8501, 0.93])
def test_a_score_at_or_above_the_threshold_still_executes(world, scorer, value):
    scorer('{"confidence": %r}' % value)
    _dispatch(_task())
    assert world["spawns"] == [("cicada", "ent_task_1")]


def test_a_displayed_figure_never_reads_as_meeting_the_threshold():
    shown = producer_confidence.display_confidence(0.8499)
    assert float(shown) < 0.85
    assert producer_confidence.display_confidence(0.85) == "0.85"
    assert producer_confidence.display_confidence(0.4) == "0.40"


# ── 8. the checkpoint tells the operator what the scorer concluded ───────────


def test_low_score_checkpoint_carries_the_scorers_explanation(world, scorer):
    scorer('{"confidence": 0.40, "rationale": "ambiguous target file"}')
    notifier = _dispatch(_task())
    summary = _only_brief(world)["plan_summary"]
    for text in (summary, notifier.sent[-1]):
        assert "ambiguous target file" in text
        assert producer_confidence.PRODUCER_SOURCE in text
        assert "0.40" in text


@pytest.mark.parametrize("reply", ['{"confidence": 0.40}', '{"confidence": 0.40, "rationale": ""}'])
def test_missing_explanation_is_stated_not_implied(world, scorer, reply):
    scorer(reply)
    notifier = _dispatch(_task())
    for text in (_only_brief(world)["plan_summary"], notifier.sent[-1]):
        assert "no explanation was supplied" in text


def test_explanation_is_bounded_plain_text(world, scorer):
    long = "x" * 5000
    scorer('{"confidence": 0.40, "rationale": "line one\\nline two %s"}' % long)
    _dispatch(_task())
    summary = _only_brief(world)["plan_summary"]
    assert "\n" not in summary
    assert len(summary) < 1000


# ── 9. a task too long to assess whole is not scored on a partial reading ────


def test_long_task_is_declined_and_held_with_the_reason(world, scorer):
    scorer('{"confidence": 0.99, "rationale": "looks fine"}')
    body = (
        "Tidy the local notes index. " * 600
        + "Required target file has not yet been selected; ask for it before starting."
    )
    assert len(body) > producer_confidence.MAX_TASK_TEXT_CHARS
    _dispatch(_task(body=body))
    assert world["runner_calls"] == [], "a partial reading must never be scored"
    assert world["spawns"] == []
    brief = _only_brief(world)
    assert brief["decision"].confidence_unscored is True
    assert "not scored" in brief["plan_summary"]
    assert "longer than the scorer can assess" in brief["plan_summary"]


def test_a_task_at_the_limit_is_scored_whole(world, scorer):
    scorer('{"confidence": 0.93}')
    _dispatch(_task(body="b" * producer_confidence.MAX_TASK_TEXT_CHARS))
    assert len(world["runner_calls"]) == 1
    assert "b" * producer_confidence.MAX_TASK_TEXT_CHARS in world["runner_calls"][0]


def test_scorer_failure_states_why_in_the_hold(world, scorer):
    scorer("", ok=False)
    _dispatch(_task())
    assert "scorer was unavailable" in _only_brief(world)["plan_summary"]


# ── 10. one tier resolution, from the ceiling check to the launch ────────────


def test_the_tier_checked_is_the_tier_run_even_if_policy_changes_between(
    monkeypatch,
):
    """`run_skill` must use the tier the scorer validated, not resolve again."""
    import skill_runner

    seen = {}

    async def attempt_only(skill, attempt, **kw):
        # The policy flips to `top` after the scorer's ceiling check.
        monkeypatch.setattr(
            model_tiering, "configured_action_policy",
            lambda: {model_tiering.ACTION_CONFIDENCE_SCORING: "top"},
        )
        async def fake_once(*a, **k):
            seen["precomputed_tier"] = k.get("precomputed_tier")
            return skill_runner.SkillResult(skill, True, 0, "{}", "", provider="claude")
        monkeypatch.setattr(skill_runner, "_run_skill_once", fake_once)
        return await attempt("claude")

    monkeypatch.setattr(skill_runner, "_run_provider_attempts", attempt_only)
    monkeypatch.setattr(skill_runner, "_refresh_usage_snapshot", lambda *_: None)
    monkeypatch.setattr(skill_runner, "_provider_binaries", lambda: {"claude": "/bin/true"})
    monkeypatch.setattr(model_tiering, "configured_action_policy", lambda: {})
    monkeypatch.setattr(model_tiering, "configured_vendor_binding", lambda: BINDING)

    resolved = model_tiering.resolve_tier(model_tiering.ACTION_CONFIDENCE_SCORING)
    assert resolved.tier == "mid"
    asyncio.run(
        skill_runner.run_skill(
            "apis", "p", action_class=model_tiering.ACTION_CONFIDENCE_SCORING,
            resolved_tier=resolved,
        )
    )
    assert seen["precomputed_tier"] is resolved
    assert seen["precomputed_tier"].tier == "mid"


# ── 11. a missing score never runs a task, even on a high mechanical estimate ─


RICH = {"relationship_count": 3}  # mechanical estimate 0.90, over the threshold


def test_the_rich_task_would_run_on_its_estimate_alone_with_the_scorer_off(
    world, scorer, monkeypatch
):
    """Control: unchanged prior behaviour when the scorer is not in play."""
    monkeypatch.setenv("APIS_PRODUCER_SCORER", "0")
    _dispatch(_task(**RICH))
    assert world["spawns"] == [("cicada", "ent_task_1")]


@pytest.mark.parametrize("reply, ok", [("", False), ("not a score", True), ('{"confidence": 3}', True)])
def test_a_failed_scorer_withholds_a_pass_that_rested_on_the_estimate(
    world, scorer, reply, ok
):
    scorer(reply, ok=ok)
    _dispatch(_task(**RICH))
    assert world["spawns"] == []
    brief = _only_brief(world)["decision"]
    assert brief.confidence_unscored is True
    assert brief.confidence == 0.9
    assert "mechanical estimate" in brief.reason


def test_an_over_long_task_is_not_run_on_its_estimate(world, scorer):
    scorer('{"confidence": 0.99}')
    _dispatch(_task(body="b" * (producer_confidence.MAX_TASK_TEXT_CHARS + 1), **RICH))
    assert world["spawns"] == []
    assert world["runner_calls"] == []


# ── 12. a score that authorises a run is recorded durably, before the run ────


def test_the_score_is_recorded_with_its_exact_value_before_dispatch(world, scorer):
    scorer('{"confidence": 0.8501, "rationale": "well specified"}')
    _dispatch(_task())
    assert world["spawns"] == [("cicada", "ent_task_1")]
    (record,) = world["assessments"]
    assert record["value"] == 0.8501  # exact, not rounded
    assert record["source"] == producer_confidence.PRODUCER_SOURCE
    assert record["threshold"] == 0.85
    assert record["action_type"] == "local_edit"
    assert record["tier"] == "mid" and record["model"] == "m-mid"
    assert record["run_id"] and record["rationale"] == "well specified"
    assert record["task_entity_id"] == "ent_task_1"
    assert world["events"] == ["assessment", "spawn"], "must be written before dispatch"


@pytest.mark.parametrize("value", [0.93, 0.85, 0.8501])
def test_an_unrecordable_score_never_auto_executes(world, scorer, value):
    scorer('{"confidence": %r}' % value)
    world["assessment_ok"] = False
    _dispatch(_task())
    assert world["spawns"] == [], "run on a judgment Neotoma cannot explain"
    brief = _only_brief(world)["decision"]
    assert brief.action.value.startswith("checkpoint")
    assert "could not be recorded durably" in brief.reason
    assert brief.confidence == value
    assert brief.confidence_source == producer_confidence.PRODUCER_SOURCE


def test_a_score_that_checkpoints_needs_no_assessment_record(world, scorer):
    scorer('{"confidence": 0.40}')
    _dispatch(_task())
    assert world["assessments"] == []


def test_a_task_with_its_own_score_writes_no_assessment(world, scorer):
    scorer('{"confidence": 0.10}')
    _dispatch(_task(confidence=0.95))
    assert world["assessments"] == []
    assert world["spawns"] == [("cicada", "ent_task_1")]


# ── 13. operator-facing details: floors and failure reasons ──────────────────

FLOORED = {"body": "Re-sort the local notes index. There is an unresolved conflict about which file is meant."}


def test_a_floor_capped_score_says_so_next_to_the_explanation(world, scorer):
    scorer('{"confidence": 0.99, "rationale": "looks straightforward"}')
    notifier = _dispatch(_task(**FLOORED))
    summary = _only_brief(world)["plan_summary"]
    for text in (summary, notifier.sent[-1]):
        assert "The scorer reported 0.99" in text
        assert "hard floor" in text
        assert "looks straightforward" in text
        assert "0.50" in text


def test_an_uncapped_score_makes_no_floor_claim(world, scorer):
    scorer('{"confidence": 0.40, "rationale": "ambiguous"}')
    notifier = _dispatch(_task())
    assert "hard floor" not in _only_brief(world)["plan_summary"]
    assert "hard floor" not in notifier.sent[-1]


def test_the_scorer_failure_reason_is_in_the_operator_notification(world, scorer):
    scorer("", ok=False)
    notifier = _dispatch(_task())
    assert "scorer was unavailable" in notifier.sent[-1]
    scorer("not a score")
    notifier = _dispatch(_task())
    assert "not a valid score" in notifier.sent[-1]


def test_an_ordinary_hold_notification_is_unchanged_in_shape(world, scorer, monkeypatch):
    monkeypatch.setenv("APIS_PRODUCER_SCORER", "0")
    notifier = _dispatch(_task(action_type="open_or_merge_pr"))
    assert "\n\n" not in notifier.sent[-1]


def test_a_capped_score_is_recorded_with_both_numbers(world, scorer):
    scorer('{"confidence": 0.99}')
    _dispatch(_task(**FLOORED))
    assert world["assessments"] == []  # capped to 0.50: held, so no run to record
    attempt = asyncio.run(
        producer_confidence.score_unscored_task(
            _task(**FLOORED), action_type="local_edit",
            policy=ExecutionPolicy(entity_id="fallback", loaded=False),
            mechanical_value=0.4,
            runner=lambda p, t, i: _async_reply('{"confidence": 0.99}'),
        )
    )
    assert attempt.score.value == 0.4 and attempt.score.capped_from == 0.99


async def _async_reply(text):
    return True, text, "claude"


def test_the_score_log_carries_the_exact_value_and_rationale(world, scorer, caplog):
    import logging

    scorer('{"confidence": 0.8501, "rationale": "well specified"}')
    with caplog.at_level(logging.INFO):
        _dispatch(_task())
    line = next(r.getMessage() for r in caplog.records if "producer score 0.8501" in r.getMessage())
    assert "well specified" in line and "run=" in line
