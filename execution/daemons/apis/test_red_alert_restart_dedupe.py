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


class _Clock:
    t = 1_800_000_000.0


def _restart(transport: _Transport, clock: _Clock | None = None) -> sd.SwarmDispatcher:
    """A fresh notifier and a fresh dispatcher over the same journal files."""
    notifier = Notifier(rubric=QUIET)
    notifier._email_primary = False
    notifier._apprise = transport
    if clock is not None:
        notifier._wall_clock = lambda: clock.t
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


# ── A cap drop is retried, not latched ───────────────────────────────────────


def _spend_red_bucket(d: sd.SwarmDispatcher, count: int = 10) -> None:
    for i in range(count):
        assert d.notifier.send(
            f"filler {i}", Priority.BLOCKER, handler="apis",
            dedupe_key=f"red:filler:{i}",
        )


def test_a_capped_red_alert_is_reported_after_the_window_rolls(monkeypatch):
    transport, clock = _Transport(), _Clock()
    d = _restart(transport, clock)
    _spend_red_bucket(d)
    sent_before = len(transport.sent)
    _stalled(monkeypatch, d, [_pr(408)])
    _stalled_passes(d)
    assert len(transport.sent) == sent_before, "the cap dropped the alert"
    assert d._stall_escalated == {}, "a dropped alert must not read as told"
    assert d.notifier.is_dedupe_open("red:stalled-review:o/r#408") is False

    clock.t += 3601
    _stalled_passes(d, 2)
    stuck = [m for m in transport.sent if "#408" in m]
    assert len(stuck) == 1, "the dropped alert was never retried in this process"
    _stalled_passes(d, 3)
    assert len([m for m in transport.sent if "#408" in m]) == 1


def test_a_capped_approved_alert_is_reported_after_the_window_rolls(monkeypatch):
    transport, clock = _Transport(), _Clock()
    d = _restart(transport, clock)
    _spend_red_bucket(d)
    _approved(monkeypatch, d, [_approved_pr(7, "dirty")])
    _run(d.report_pr_review_queue([REPO]))
    assert not [m for m in transport.sent if "#7" in m]
    clock.t += 3601
    report = _run(d.report_pr_review_queue([REPO]))
    assert len([m for m in transport.sent if "#7" in m]) == 1
    assert report["escalated"] == 1


def test_no_transport_logs_the_stuck_pr_once_not_every_tick(monkeypatch, caplog):
    caplog.set_level("ERROR")
    notifier = Notifier(rubric=QUIET)
    notifier._email_primary = False
    notifier._apprise = None
    d = sd.SwarmDispatcher(notifier=notifier)
    _stalled(monkeypatch, d, [_pr(408)])
    _stalled_passes(d, 6)
    told = [r for r in caplog.records if "Operator attention needed" in r.getMessage()]
    assert len(told) == 1


def test_revision_alert_survives_restart_and_a_new_head_reports_again(monkeypatch):
    monkeypatch.setenv("APIS_REVISION_MAX_RETRIES", "1")
    transport = _Transport()

    def sweep(head: str) -> sd.SwarmDispatcher:
        d = _restart(transport)
        d._revision_retries[f"{REPO}#9@{head}"] = 1  # budget already spent

        async def scan(repository, now, stale_after):  # noqa: ANN001
            return [{**_pr(9), "head": {"ref": "f", "sha": head},
                     "_blocking_review_at": "x", "_revision_pushed_at": "y",
                     "_blocking_review_body": "[BLOCKING] x"}]

        monkeypatch.setattr(d, "_prs_with_unactioned_revisions", scan)
        for _ in range(3):
            _run(d.resume_unactioned_revisions([REPO]))
        return d

    sweep("a" * 40)
    assert len(transport.sent) == 1
    sweep("a" * 40)  # restart, same head, same stuck revision
    assert len(transport.sent) == 1, "a restart re-announced a stuck revision"
    sweep("b" * 40)  # a new push is a new condition
    assert len(transport.sent) == 2


def test_unreviewed_approved_alert_survives_restart(monkeypatch):
    transport = _Transport()
    unreviewed = {**_pr(12), "_unreviewed": True}
    d = _restart(transport)
    _approved(monkeypatch, d, [unreviewed])
    first = _run(d.report_pr_review_queue([REPO]))
    assert first["escalated"] == 1 and len(transport.sent) == 1
    restarted = _restart(transport)
    _approved(monkeypatch, restarted, [unreviewed])
    again = _run(restarted.report_pr_review_queue([REPO]))
    assert len(transport.sent) == 1, "a restart re-announced an unreviewed PR"
    assert again["escalated"] == 0


def test_unknown_merge_state_neither_raises_nor_clears(monkeypatch):
    transport = _Transport()
    d = _restart(transport)
    _approved(monkeypatch, d, [_approved_pr(7, "dirty")])
    _run(d.report_pr_review_queue([REPO]))
    assert len(transport.sent) == 1
    # GitHub has not computed mergeability this pass.
    _approved(monkeypatch, d, [_approved_pr(7, "unknown")])
    report = _run(d.report_pr_review_queue([REPO]))
    assert len(transport.sent) == 1 and report["escalated"] == 0
    # It settles back to the same state: still one alert, not a repeat.
    _approved(monkeypatch, d, [_approved_pr(7, "dirty")])
    _run(d.report_pr_review_queue([REPO]))
    assert len(transport.sent) == 1


def test_a_condition_open_when_the_channel_is_armed_is_never_announced(monkeypatch):
    clock, transport = _Clock(), _Transport()

    class Armed(Notifier):
        def _wall_clock(self):
            return clock.t

        def has_transport(self, email_eligible=True):
            return True

    notifier = Armed(rubric=QUIET)  # transport present at construction: arms itself
    notifier._email_primary = False
    notifier._apprise = transport
    d = sd.SwarmDispatcher(notifier=notifier)
    clock.t += 60
    _stalled(monkeypatch, d, [_pr(408)])
    _stalled_passes(d)
    assert transport.sent == [], "already open at switch-on: recorded, not announced"
    clock.t += 3600
    _stalled_passes(d)
    assert transport.sent == [], "and still not announced once the window is over"
    # A different PR that gets stuck after the window is announced.
    _stalled(monkeypatch, d, [_pr(408), _pr(409)])
    _stalled_passes(d)
    assert len(transport.sent) == 1 and "#409" in transport.sent[0]


# ── A failed, partial or unknown read never clears a key ─────────────────────
#
# A key is cleared only when the condition is positively resolved by a complete
# read. These tests drive the REAL scan of each sweep against a scripted GitHub
# whose reads can be made to fail, over a real notifier and journal.

HEAD = "c" * 40
LENSES = {"pm", "qa", "ux", "arch", "security"}


class _Resp:
    def __init__(self, payload) -> None:  # noqa: ANN001
        self._payload = payload
        self.headers: dict = {}
        self.content = b"x"
        self.status_code = 200

    def json(self):
        return self._payload

    def raise_for_status(self) -> None:
        return None


class _GitHub:
    """Scripted GitHub reads; ``fail`` names the reads that raise."""

    def __init__(self) -> None:
        self.prs: list[dict] = []
        self.reviews: dict[int, list[dict]] = {}
        self.fail: set[str] = set()
        self.commit_date = datetime.now(timezone.utc) - timedelta(days=2)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):  # noqa: ANN002
        return False

    async def get(self, url, params=None, headers=None):  # noqa: ANN001
        if url.endswith("/pulls"):
            return _Resp(self.prs)
        if "/reviews" in url:
            if "reviews" in self.fail:
                raise RuntimeError("reviews read failed")
            number = int(url.split("/pulls/")[1].split("/")[0])
            return _Resp(self.reviews.get(number, []))
        if "/commits/" in url:
            if "commit" in self.fail:
                raise RuntimeError("commit read failed")
            when = self.commit_date.isoformat().replace("+00:00", "Z")
            return _Resp({"commit": {"committer": {"date": when}}})
        if "/comments" in url:
            if "comments" in self.fail:
                raise RuntimeError("comments read failed")
            return _Resp([])
        return _Resp({"mergeable_state": "dirty"})  # single-PR detail


@pytest.fixture
def gh(monkeypatch):
    fake = _GitHub()
    monkeypatch.setattr(sd.httpx, "AsyncClient", lambda **kw: fake)

    async def authored(self, repository, number, comments):  # noqa: ANN001
        return comments

    monkeypatch.setattr(sd.SwarmDispatcher, "_swarm_authored", authored)
    return fake


def _review(state: str, days_ago: int) -> dict:
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return {"state": state, "user": {"login": "lens"},
            "submitted_at": when.isoformat().replace("+00:00", "Z")}


def _lens_comment(lens: str) -> dict:
    agent = sd.lens_by_name(lens).agent
    body = (f"{sd.compose_lens_review_marker(lens, HEAD)}\n"
            f"{sd.attribution_header(agent, f'{lens} lens panelist')}\n"
            "**SIGNED_OFF**\n\nfine")
    return {"id": abs(hash(lens)) & 0xFFFF, "created_at": "2026-11-06T00:00:01Z",
            "user": {"login": "x", "type": "User"}, "body": body}


def _aggregation() -> dict:
    return {"id": 999, "created_at": "2026-11-06T00:00:09Z",
            "user": {"login": "x", "type": "User"},
            "body": (f"<!-- vanellus-aggregation commit={HEAD} -->\n"
                     "**🤖 Vanellus — Ateles swarm, PR steward**\n**APPROVE**\n\n"
                     "Blocking: 0")}


def _stalled_setup(monkeypatch, d, gh):
    gh.prs = [_pr(408)]

    async def handle(trigger):  # noqa: ANN001
        return None

    monkeypatch.setattr(d, "_handle_pr", handle)
    return lambda: _run(d.resume_stalled_reviews([REPO]))


def _revision_setup(monkeypatch, d, gh):
    monkeypatch.setenv("APIS_REVISION_MAX_RETRIES", "1")
    gh.prs = [{**_pr(9), "draft": False}]
    gh.reviews = {9: [_review("CHANGES_REQUESTED", 5)]}
    d._revision_retries[f"{REPO}#9@{HEAD}"] = 1  # budget already spent
    return lambda: _run(d.resume_unactioned_revisions([REPO]))


def _approved_setup(monkeypatch, d, gh):
    gh.prs = [_pr(7)]
    gh.reviews = {7: [_review("APPROVED", 9)]}
    return lambda: _run(d.report_pr_review_queue([REPO]))


def _missing_lens_setup(monkeypatch, d, gh, *, stranded_arch=False):
    gh.prs = [_pr(11)]

    async def scoped(repository, number, client):  # noqa: ANN001
        if "comments" in gh.fail:
            raise RuntimeError("comments read failed")
        missing = set() if stranded_arch else {"arch"}
        seated = [_lens_comment(lens) for lens in sorted(LENSES - missing)]
        return seated + [_aggregation()]

    async def required(trigger):  # noqa: ANN001
        return frozenset(LENSES)

    async def stranded(trigger, comments, head, required):  # noqa: ANN001
        if "carry" in gh.fail:
            return None  # the carry inputs could not be read
        return ["arch"] if stranded_arch else []

    async def redispatch(repository, pr, lens):  # noqa: ANN001
        return None

    monkeypatch.setattr(d, "_lens_scoped_comments", scoped)
    monkeypatch.setattr(d, "_path_required_lenses", required)
    monkeypatch.setattr(d, "_stranded_carry_lenses", stranded)
    monkeypatch.setattr(d, "_redispatch_missing_lens", redispatch)
    return lambda: _run(d.resume_missing_lens_reviews([REPO]))


def _stranded_lens_setup(monkeypatch, d, gh):
    """Every lens seated; arch's verdict sits at an earlier head the gate will
    not carry, so the alert exists only through the carry check."""
    return _missing_lens_setup(monkeypatch, d, gh, stranded_arch=True)


@pytest.mark.parametrize(
    "setup,failing_read,key",
    [
        (_stalled_setup, "reviews", "red:stalled-review:o/r#408"),
        (_stalled_setup, "comments", "red:stalled-review:o/r#408"),
        (_revision_setup, "reviews", f"red:revision:o/r#9@{HEAD}"),
        (_revision_setup, "commit", f"red:revision:o/r#9@{HEAD}"),
        (_approved_setup, "reviews", "red:approved:o/r#7:dirty"),
        (_missing_lens_setup, "comments", "red:missing-lens:o/r#11:arch"),
        (_stranded_lens_setup, "carry", "red:missing-lens:o/r#11:arch"),
    ],
    ids=lambda v: v if isinstance(v, str) else getattr(v, "__name__", str(v)),
)
def test_a_failed_read_never_clears_a_key_or_repeats_the_alert(
    monkeypatch, gh, setup, failing_read, key
):
    transport = _Transport()
    d = _restart(transport)
    sweep = setup(monkeypatch, d, gh)
    for _ in range(4):
        sweep()
    assert len(transport.sent) == 1
    assert d.notifier.is_dedupe_open(key) is True

    gh.fail = {failing_read}  # the PR drops out of the scan: not a resolution
    sweep()
    assert d.notifier.is_dedupe_open(key) is True, "a failed read cleared the key"

    gh.fail = set()
    for _ in range(3):
        sweep()
    assert len(transport.sent) == 1, "a still-stuck PR was announced again"


def test_the_failed_read_guard_does_not_block_a_real_resolution(monkeypatch, gh):
    """Instrument check: a complete read that finds the PR resolved clears the key."""
    transport = _Transport()
    d = _restart(transport)
    sweep = _stalled_setup(monkeypatch, d, gh)
    for _ in range(4):
        sweep()
    assert d.notifier.is_dedupe_open("red:stalled-review:o/r#408") is True
    gh.reviews = {408: [_review("APPROVED", 1)]}  # a formal review landed
    sweep()
    assert d.notifier.is_dedupe_open("red:stalled-review:o/r#408") is False


def test_a_truncated_pr_list_never_clears_a_key(monkeypatch, gh):
    transport = _Transport()
    d = _restart(transport)
    sweep = _stalled_setup(monkeypatch, d, gh)
    for _ in range(4):
        sweep()
    assert len(transport.sent) == 1
    fresh = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    # One full page of other PRs: #408 may be on a page that was never read.
    gh.prs = [{**_pr(1000 + i), "updated_at": fresh} for i in range(100)]
    sweep()
    assert d.notifier.is_dedupe_open("red:stalled-review:o/r#408") is True
    gh.prs = [_pr(408)]
    for _ in range(3):
        sweep()
    assert len(transport.sent) == 1


def test_an_unreadable_label_never_clears_a_key(monkeypatch, gh):
    transport = _Transport()
    d = _restart(transport)
    d.config.require_label = "swarm-canary"
    sweep = _stalled_setup(monkeypatch, d, gh)
    in_lane = {**_pr(408), "labels": [{"name": "swarm-canary"}]}
    gh.prs = [in_lane]
    for _ in range(4):
        sweep()
    assert len(transport.sent) == 1

    async def unreadable(repository, number):  # noqa: ANN001
        raise RuntimeError("issue read failed")

    monkeypatch.setattr(d, "_fetch_issue_fields", unreadable)
    # The label is no longer on the PR itself and its parent cannot be read, so
    # the gate fails closed and the PR leaves the list for that reason only.
    gh.prs = [{**_pr(408), "body": "Closes #5", "labels": []}]
    sweep()
    assert d.notifier.is_dedupe_open("red:stalled-review:o/r#408") is True
    gh.prs = [in_lane]
    for _ in range(3):
        sweep()
    assert len(transport.sent) == 1


def test_a_full_missing_lens_page_never_clears_a_key(monkeypatch, gh):
    """The missing-lens scan reads 50 PRs at a time; a full page may hide more."""
    transport = _Transport()
    d = _restart(transport)
    sweep = _missing_lens_setup(monkeypatch, d, gh)
    for _ in range(4):
        sweep()
    key = "red:missing-lens:o/r#11:arch"
    assert d.notifier.is_dedupe_open(key) is True
    gh.prs = [{**_pr(2000 + i), "draft": True} for i in range(50)]  # #11 is not on it
    sweep()
    assert d.notifier.is_dedupe_open(key) is True, "a full page cleared a key"
    gh.prs = [{**_pr(2000 + i), "draft": True} for i in range(10)]  # a short, complete list
    sweep()
    assert d.notifier.is_dedupe_open(key) is False, "a complete read must still resolve"
