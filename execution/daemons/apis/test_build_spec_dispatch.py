"""Spec before build: the dispatcher refuses a build task with no light spec.

Operator ruling, 15 Dec 2026 ("Spec before build"). A build task (action_type
``open_or_merge_pr``) must carry a goal, what is out of scope, and how we will
know it works. Without them it is not dispatched: it stays exactly as filed (no
status write, no route, no spawn) and one notice names the missing part.

These drive the real ``dispatch_task`` and stop it at the first routing effect
(``_activity.started``), so "dispatched" here means the task got past every
guard to the ROUTED write.

Run: pytest execution/daemons/apis/test_build_spec_dispatch.py -v
"""

from __future__ import annotations

import asyncio

import pytest

import apis
from lib.daemon_runtime import build_spec
import test_noowner_escalation as _noowner
import test_ownership_warning_lifecycle as _ownership

_isolated_ledger = _noowner._isolated_ledger

SPEC = ("Goal: the dispatcher refuses a build task with no spec.\n"
        "Out of scope: review dispatches.\n"
        "How we know: tests, shown red first.")
NEW = "2026-12-16T09:00:00Z"
OLD = "2026-11-01T09:00:00Z"


class _Stop(Exception):
    pass


@pytest.fixture
def world(monkeypatch):
    """The real check, and a capture of every effect a dispatch could have."""
    monkeypatch.setattr(apis, "check_build_spec", build_spec.check_build_spec)
    monkeypatch.delenv(build_spec.REQUIRED_FROM_ENV, raising=False)
    seen = {"statuses": [], "routed": []}
    monkeypatch.setattr(apis, "set_task_status",
                        lambda eid, status, **k: seen["statuses"].append(status) or True)

    class _Activity:
        def started(self, *a, **k):
            seen["routed"].append(a)
            raise _Stop()

    monkeypatch.setattr(apis, "_activity", _Activity())
    monkeypatch.setattr(apis, "_fly_defer_holder", lambda *_a, **_k: None)
    monkeypatch.setattr(apis, "_fly_run_refuses_dispatch", lambda *_a, **_k: False)
    return seen


def _task(description="", **extra):
    return {"title": "Build the thing", "description": description, "status": "pending",
            "assigned_to": "cicada", **extra}


def _dispatch(snapshot, notifier, *, created_at=NEW, task_id="ent_build_task", **kwargs):
    try:
        asyncio.run(apis.dispatch_task(
            task_id, snapshot, trigger=kwargs.pop("trigger", "created"), notifier=notifier,
            snapshot_hydrated=True, entity_created_at=created_at, **kwargs))
    except _Stop:
        return True
    return False


def test_build_task_without_a_spec_is_refused_naming_the_missing_part(world, _isolated_ledger):
    n = _noowner._Notifier()
    task = _task("Goal: ship it.\nHow we know: the test passes.")
    assert _dispatch(task, n) is False
    assert world == {"statuses": [], "routed": []}, "a refused task must stay as filed"
    assert task["status"] == "pending"
    assert len(n.sent) == 1
    assert "out of scope" in n.sent[0] and "ent_build_task" in n.sent[0]
    assert "goal" not in n.sent[0].split("missing", 1)[1].split(".")[0]


def test_build_task_with_no_description_names_all_three_parts(world, _isolated_ledger):
    n = _noowner._Notifier()
    assert _dispatch(_task(""), n) is False
    assert all(part in n.sent[0] for part in build_spec.PARTS)


def test_complete_spec_is_dispatched(world, _isolated_ledger):
    n = _noowner._Notifier()
    assert _dispatch(_task(SPEC), n) is True
    assert n.sent == []


def test_urgent_fix_with_a_one_line_spec_is_dispatched(world, _isolated_ledger):
    n = _noowner._Notifier()
    task = _task("Spec: stop the crash when the ledger file is empty.", tags=["urgent-fix"])
    assert _dispatch(task, n) is True
    assert n.sent == []


def test_urgent_fix_without_a_spec_line_is_refused(world, _isolated_ledger):
    n = _noowner._Notifier()
    assert _dispatch(_task("Fix the crash.", tags=["urgent-fix"]), n) is False
    assert "Spec:" in n.sent[0]


def test_non_build_task_is_untouched(world, _isolated_ledger):
    n = _noowner._Notifier()
    task = _task("", action_type="compute_only_analysis")
    assert _dispatch(task, n) is True
    assert n.sent == []


def test_task_created_before_the_rule_is_exempt(world, _isolated_ledger):
    n = _noowner._Notifier()
    assert _dispatch(_task(""), n, created_at=OLD) is True
    assert n.sent == []


def test_start_date_is_configurable(world, _isolated_ledger, monkeypatch):
    monkeypatch.setenv(build_spec.REQUIRED_FROM_ENV, "2027-01-01")
    n = _noowner._Notifier()
    assert _dispatch(_task(""), n, created_at=NEW) is True


def test_unknown_creation_date_is_not_exempt(world, _isolated_ledger):
    n = _noowner._Notifier()
    assert _dispatch(_task(""), n, created_at="") is False


def test_the_notice_fires_once_per_task_across_redeliveries_and_restarts(world, _isolated_ledger, tmp_path):
    notifier, delivered = _ownership._actual_notifier(tmp_path, False)
    for trigger in ("created", "reconcile", "due_today"):
        assert _dispatch(_task(""), notifier, trigger=trigger) is False
    # A restarted daemon reads the same persisted dedupe journal.
    restarted, delivered_again = _ownership._actual_notifier(tmp_path, False)
    assert _dispatch(_task(""), restarted) is False
    assert len(delivered) == 1 and delivered_again == []
    assert "ent_build_task" in delivered[0]
    assert world["statuses"] == [] and world["routed"] == []


def test_a_corrected_task_is_dispatched_on_re_evaluation(world, _isolated_ledger):
    n = _noowner._Notifier()
    assert _dispatch(_task(""), n) is False
    assert _dispatch(_task(SPEC), n, trigger="reconcile") is True


def test_operator_approved_release_is_not_re_judged(world, _isolated_ledger, monkeypatch):
    """An approved hold was routed before the rule could judge it again."""
    monkeypatch.setattr(apis, "_release_lifecycle_proven", lambda *_a, **_k: True)
    n = _noowner._Notifier()
    task = _task("", status="awaiting_approval")
    assert _dispatch(task, n, trigger="approved", gate_override=True) is True
    assert n.sent == []
