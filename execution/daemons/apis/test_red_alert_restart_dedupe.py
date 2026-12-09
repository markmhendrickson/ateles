"""A restart must not re-announce a red alert for a pull request that is still stuck.

The dispatcher's own "already told" flags live in process memory, so every
restart used to send the same red alert again for each PR that stayed stuck.
These tests build a fresh notifier AND a fresh dispatcher over the same
persisted journal, the way a restart does, and use a real ``Notifier`` whose
only transport is a recording stand-in (nothing is ever sent for real).

Run: pytest execution/daemons/apis/test_red_alert_restart_dedupe.py -v
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import swarm_dispatch as sd
from lib.notify import Notifier, Priority

REPO = "o/r"
QUIET = {"silence_start": "", "silence_end": "", "timezone": "Europe/Madrid"}


class _Transport:
    """Recording stand-in for the only delivery route."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def __len__(self) -> int:
        return 1

    def notify(self, body: str = "") -> bool:
        self.sent.append(body)
        return True


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("ATELES_DIGEST_QUEUE_PATH", str(tmp_path / "digest.json"))
    monkeypatch.setenv("ATELES_DEDUPE_JOURNAL_PATH", str(tmp_path / "dedupe.json"))
    monkeypatch.setenv("ATELES_NOTIFY_SINK_DIR", str(tmp_path / "sink"))
    monkeypatch.setenv("APIS_RED_CONDITIONS_PATH", str(tmp_path / "red.json"))
    monkeypatch.setenv("APIS_REVIEW_STALL_MAX_RETRIES", "1")
    monkeypatch.setenv("APIS_MISSING_LENS_MAX_RETRIES", "1")


def _restart(transport: _Transport) -> sd.SwarmDispatcher:
    """A fresh notifier and a fresh dispatcher over the same journal files."""
    notifier = Notifier(rubric=QUIET)
    notifier._email_primary = False
    notifier._apprise = transport
    return sd.SwarmDispatcher(notifier=notifier)


def _pr(number: int) -> dict:
    when = datetime.now(timezone.utc) - timedelta(minutes=120)
    return {
        "number": number,
        "title": f"PR {number}",
        "body": "",
        "draft": False,
        "updated_at": when.isoformat().replace("+00:00", "Z"),
        "user": {"login": "someone", "type": "User"},
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "head": {"ref": "feature", "sha": "c" * 40},
        "base": {"ref": "main"},
        "labels": [],
    }


def _run(coro):
    return asyncio.run(coro)


def _stalled(monkeypatch, d, prs):
    async def candidates(repo, now, stall_after):  # noqa: ANN001
        return list(prs)

    async def handle(trigger):  # noqa: ANN001
        return None

    monkeypatch.setattr(d, "_prs_with_stalled_review", candidates)
    monkeypatch.setattr(d, "_handle_pr", handle)


def _stalled_passes(d, count=4):
    for _ in range(count):
        _run(d.resume_stalled_reviews([REPO]))


def test_restart_does_not_reannounce_a_stuck_pr(monkeypatch):
    transport = _Transport()
    first = _restart(transport)
    _stalled(monkeypatch, first, [_pr(408)])
    _stalled_passes(first)
    assert len(transport.sent) == 1

    # Restart: nothing in memory, same persisted journal, PR still stuck.
    second = _restart(transport)
    _stalled(monkeypatch, second, [_pr(408)])
    _stalled_passes(second)
    assert len(transport.sent) == 1, "a restart re-announced a still-stuck PR"


def test_resolution_clears_the_key_and_a_recurrence_notifies_again(monkeypatch):
    transport = _Transport()
    d = _restart(transport)
    _stalled(monkeypatch, d, [_pr(408)])
    _stalled_passes(d)
    assert len(transport.sent) == 1

    # The PR leaves the stalled set (review landed, merged or closed) ...
    _stalled(monkeypatch, d, [])
    _stalled_passes(d, 1)
    assert d._stall_escalated == {}

    # ... and stalls again, after a restart: it is reported again, once.
    again = _restart(transport)
    again._stall_retries = {f"{REPO}#408": 1}
    _stalled(monkeypatch, again, [_pr(408)])
    _stalled_passes(again)
    assert len(transport.sent) == 2


def test_other_prs_are_not_silenced_by_one_pr_key(monkeypatch):
    transport = _Transport()
    d = _restart(transport)
    _stalled(monkeypatch, d, [_pr(408)])
    _stalled_passes(d)
    other = _restart(transport)
    _stalled(monkeypatch, other, [_pr(408), _pr(409)])
    _stalled_passes(other)
    assert len(transport.sent) == 2
    assert any("#409" in m for m in transport.sent)


def _approved(monkeypatch, d, prs):
    async def candidates(repository, now):  # noqa: ANN001
        return list(prs)

    monkeypatch.setattr(d, "_approved_unmerged_prs", candidates)


def _approved_pr(number: int, state: str) -> dict:
    return {
        **_pr(number),
        "_approved_age_days": 9,
        "_mergeable_state": state,
        "_approved_at": "2026-01-01T00:00:00Z",
    }


def test_approved_alert_survives_restart_and_re_arms_on_state_change(monkeypatch):
    transport = _Transport()
    d = _restart(transport)
    _approved(monkeypatch, d, [_approved_pr(7, "dirty")])
    _run(d.report_pr_review_queue([REPO]))
    assert len(transport.sent) == 1

    restarted = _restart(transport)
    _approved(monkeypatch, restarted, [_approved_pr(7, "dirty")])
    report = _run(restarted.report_pr_review_queue([REPO]))
    assert len(transport.sent) == 1, "a restart re-announced an approved PR"
    assert report["escalated"] == 0

    # The state changes: the old alert is cleared and the new state reports.
    _approved(monkeypatch, restarted, [_approved_pr(7, "blocked")])
    _run(restarted.report_pr_review_queue([REPO]))
    assert len(transport.sent) == 2

    # It rots back to the first state: reported again, because it recurred.
    _approved(monkeypatch, restarted, [_approved_pr(7, "dirty")])
    _run(restarted.report_pr_review_queue([REPO]))
    assert len(transport.sent) == 3


def test_missing_lens_alert_survives_restart(monkeypatch):
    transport = _Transport()

    def wire(d):
        async def scan(repository):  # noqa: ANN001
            return [(_pr(11), ["security"])]

        async def redispatch(repository, pr, lens):  # noqa: ANN001
            return None

        monkeypatch.setattr(d, "_prs_with_missing_lens", scan)
        monkeypatch.setattr(d, "_redispatch_missing_lens", redispatch)

    first = _restart(transport)
    wire(first)
    for _ in range(4):
        _run(first.resume_missing_lens_reviews([REPO]))
    assert len(transport.sent) == 1

    second = _restart(transport)
    wire(second)
    for _ in range(4):
        _run(second.resume_missing_lens_reviews([REPO]))
    assert len(transport.sent) == 1, "a restart re-announced a missing lens"


def test_red_alert_carries_a_dedupe_key(monkeypatch):
    seen: list[dict] = []

    class _Recorder:
        def send(self, msg, priority=None, handler=None, **kwargs):  # noqa: ANN001
            seen.append({"msg": msg, "priority": priority, **kwargs})
            return False

        def clear_dedupe(self, key):  # noqa: ANN001
            return None

    d = sd.SwarmDispatcher(notifier=_Recorder())
    _stalled(monkeypatch, d, [_pr(408)])
    _stalled_passes(d)
    assert [row["dedupe_key"] for row in seen] == ["red:stalled-review:o/r#408"]
    assert seen[0]["priority"] == Priority.BLOCKER  # the alert class is unchanged
