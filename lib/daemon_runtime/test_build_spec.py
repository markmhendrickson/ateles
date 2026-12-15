"""The light-spec check a build task must pass (``build_spec.check_build_spec``).

Run: pytest lib/daemon_runtime/test_build_spec.py -v
"""

from __future__ import annotations

from datetime import date

import pytest

from lib.daemon_runtime import build_spec as bs

BUILD = bs.BUILD_ACTION_TYPE
NEW = "2026-12-16T00:00:00Z"


@pytest.mark.parametrize("text", [
    "Goal: a\nOut of scope: b\nHow we know: c",
    "## Goal\n- Limits: x\n**Acceptance criteria:** y",
    "how we know: c\nGOAL - a\nDo not touch the gate",
    "1. Goal: a\n2. Out-of-scope: b\n3. Done when CI is green",
    "Repository o/r. Spec for this task: GOAL: a. OUT OF SCOPE: b. HOW WE KNOW: c.\nDo: x",
])
def test_complete_specs_pass(text):
    assert bs.missing_parts(text) == ()
    assert bs.check_build_spec({"description": text}, BUILD, created_at=NEW).ok


@pytest.mark.parametrize("text, missing", [
    ("", bs.PARTS),
    ("Goals are nice. Limits are fine. Done is good.", bs.PARTS),
    ("Goal: a\nHow we know: c", (bs.PART_OUT_OF_SCOPE,)),
    ("The goal: a\nOut of scope: b\nHow we know: c", (bs.PART_GOAL,)),
    ("Spec for this task: GOAL: a", (bs.PART_OUT_OF_SCOPE, bs.PART_DONE)),
])
def test_missing_parts_are_named(text, missing):
    verdict = bs.check_build_spec({"description": text}, BUILD, created_at=NEW)
    assert not verdict.ok and verdict.applies and verdict.missing == missing
    assert all(part in verdict.reason for part in missing)


def test_body_field_is_read_too():
    snap = {"description": "Goal: a", "body": "Out of scope: b\nAcceptance: c"}
    assert bs.check_build_spec(snap, BUILD, created_at=NEW).ok


def test_urgent_fix_needs_only_a_spec_line():
    snap = {"description": "Spec: stop the crash.", "tags": ["urgent-fix"]}
    assert bs.check_build_spec(snap, BUILD, created_at=NEW).ok
    untagged = {"description": "Spec: stop the crash."}
    assert not bs.check_build_spec(untagged, BUILD, created_at=NEW).ok
    empty = {"description": "Spec:   ", "tags": ["urgent-fix"]}
    assert not bs.check_build_spec(empty, BUILD, created_at=NEW).ok


@pytest.mark.parametrize("action", ["compute_only_analysis", "send_external", "", None])
def test_non_builds_are_not_covered(action):
    verdict = bs.check_build_spec({"description": ""}, action, created_at=NEW)
    assert verdict.ok and not verdict.applies


def test_dates():
    snap = {"description": ""}
    assert bs.check_build_spec(snap, BUILD, created_at="2026-12-14T23:59:59Z").ok
    assert not bs.check_build_spec(snap, BUILD, created_at="2026-12-15T00:00:00Z").ok
    # A snapshot creation field is read when the entity stamp is absent.
    assert bs.check_build_spec({**snap, "created_at": "2026-01-01"}, BUILD).applies is False
    # No readable stamp: covered.
    assert not bs.check_build_spec({**snap, "created_at": "garbage"}, BUILD).ok
    # Explicit start date overrides; None exempts nothing.
    assert bs.check_build_spec(snap, BUILD, created_at=NEW, required_from_date=date(2027, 1, 1)).ok
    assert not bs.check_build_spec(snap, BUILD, created_at="2020-01-01", required_from_date=None).ok


def test_required_from_env():
    assert bs.required_from({}) == bs.DEFAULT_REQUIRED_FROM
    assert bs.required_from({bs.REQUIRED_FROM_ENV: "2027-02-03"}) == date(2027, 2, 3)
    assert bs.required_from({bs.REQUIRED_FROM_ENV: "not a date"}) is None


def test_hydration_carries_the_entity_creation_stamp_beside_the_snapshot(monkeypatch):
    """Neotoma returns ``created_at`` at the top level of GET /entities/{id};
    the hydrating read keeps it on the event, not in the snapshot."""
    import asyncio

    from lib.daemon_runtime import sse_client

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"created_at": NEW, "snapshot": {"title": "t"}}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(sse_client.httpx, "AsyncClient", _Client)
    event = sse_client.NeotomaEvent(entity_type="task", entity_id="ent_x", action="created")
    asyncio.run(sse_client.hydrate_snapshot(event))
    assert event.hydrated and event.created_at == NEW
    assert event.snapshot == {"title": "t"}
