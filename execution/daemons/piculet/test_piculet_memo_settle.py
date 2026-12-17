"""Piculet never imports a Voice Memo that is still being recorded, and
re-imports one that grew after it was imported.

2026-12-16: a memo recorded from 07:35 (1,134 s long) was imported at 07:46.
The copy held 654 of 1,134 seconds, the transcript was cut short and nothing
flagged it: piculet imported whatever was in Recordings on the next poll.

These tests drive poll_voice_memos (the daemon's per-poll entry point) against
temp state with a scripted importer subprocess and a synthetic clock.
"""

import os
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

import watch  # noqa: E402

NOW = 2_000_000.0
POLL = watch.POLL_INTERVAL_SECONDS
SETTLE = 120


class Daemon:
    """poll_voice_memos against temp state; the importer is a fake subprocess
    that stages a copy of the memo the way import_audio_from_desktop does."""

    def __init__(self, monkeypatch, tmp_path, rc_for=lambda name: 0):
        self.recordings = tmp_path / "Recordings"
        self.recordings.mkdir()
        self.data = tmp_path / "data"
        self.imports = self.data / "imports" / "audio"
        self.imports.mkdir(parents=True)
        state = tmp_path / "state"
        state.mkdir()
        for attr, fname in (
            ("STATE_FILE", "seen.json"),
            ("HELD_STATE_FILE", "held.json"),
            ("DEFERRED_STATE_FILE", "deferred.json"),
        ):
            monkeypatch.setattr(watch, attr, state / fname)
        monkeypatch.setattr(watch, "RECORDINGS_DIR", self.recordings)
        monkeypatch.setenv("DATA_DIR", str(self.data))
        monkeypatch.setenv("VOICE_MEMO_SETTLE_SECS", str(SETTLE))
        monkeypatch.setattr(watch, "pinned_import_env", lambda: dict(os.environ))
        monkeypatch.setattr(watch, "notify", lambda *a, **k: None)
        monkeypatch.setattr(watch, "_telegram", lambda msg: None)
        monkeypatch.setattr(watch, "_notify_lib", lambda *a, **k: None)
        monkeypatch.setattr(watch, "_activity", None)
        monkeypatch.setattr(
            watch, "assess_memo",
            lambda memo: (types.SimpleNamespace(clear=True, summary="ok", findings=[], metrics={}), None),
        )
        monkeypatch.setattr(watch, "run_entity_extraction", lambda files: "")
        monkeypatch.setattr(watch, "_memo_observations", {})
        monkeypatch.setattr(watch, "_reimported_sizes", {})
        self.seen, self.held, self.deferred = set(), {}, {}
        self.runs = []  # (memo name, reimport flag)
        self.rc_for = rc_for
        self.now = NOW
        self.copies = 0
        self.import_times = []

        def fake_run(cmd, **kwargs):
            src = Path(cmd[cmd.index("--file") + 1])
            self.runs.append((src.name, "--reimport-grown" in cmd))
            self.import_times.append(self.now)
            rc = self.rc_for(src.name)
            if rc == 0:
                self.copies += 1
                staged = self.imports / f"2026-12-16-0746{self.copies:02d}_{src.name}"
                staged.write_bytes(src.read_bytes())
            return types.SimpleNamespace(returncode=rc, stdout="", stderr="")

        monkeypatch.setattr(watch.subprocess, "run", fake_run)

    def record(self, name, size, written_at):
        """Voice Memos writes ``size`` bytes, last at ``written_at``."""
        path = self.recordings / name
        path.write_bytes(b"\1" * size)
        os.utime(path, (written_at, written_at))
        return path

    def poll(self):
        watch.poll_voice_memos(self.seen, self.held, self.deferred, self.now)
        self.now += POLL

    @property
    def imported(self):
        return [name for name, _ in self.runs]


MEMO = "20261216 073500-ABCD1234.m4a"


def test_memo_still_growing_is_not_imported_and_is_retried_later(monkeypatch, tmp_path):
    d = Daemon(monkeypatch, tmp_path)
    # Recording in progress: every poll sees more bytes, written just now.
    for i in range(10):
        d.record(MEMO, 1000 + 100 * i, d.now)
        d.poll()
    assert d.imported == []
    assert MEMO not in d.seen and MEMO not in d.deferred and MEMO not in d.held

    # Recording stops: the file stays the same from here on.
    stopped_at = d.now
    d.record(MEMO, 5000, stopped_at)
    for _ in range(6):
        d.poll()
    assert d.imported == [MEMO]  # once, never twice
    assert MEMO in d.seen
    # Not before the settle interval had passed since the last write.
    assert d.import_times == [stopped_at + SETTLE]


def test_quiet_but_recently_written_memo_is_refused(monkeypatch, tmp_path):
    """Voice Memos can go quiet on disk mid-recording: a size/mtime that has
    not changed between two polls is not enough while the mtime is recent."""
    d = Daemon(monkeypatch, tmp_path)
    d.record(MEMO, 4000, NOW + 2 * POLL)  # last written two polls from now
    d.poll()  # first observation
    d.poll()
    d.poll()  # signature unchanged, but mtime is 0 s old
    assert d.imported == []
    d.poll()  # 60 s old
    assert d.imported == []


def test_memo_that_stopped_growing_is_imported_once(monkeypatch, tmp_path):
    d = Daemon(monkeypatch, tmp_path)
    d.record(MEMO, 4000, NOW - 3600)  # finished an hour ago
    d.poll()  # first sighting: not yet two checks apart
    assert d.imported == []
    d.poll()
    d.poll()  # SETTLE seconds after the first sighting
    for _ in range(5):
        d.poll()
    assert d.imported == [MEMO]
    assert d.runs == [(MEMO, False)]


def test_memo_that_grew_after_import_is_reimported_once(monkeypatch, tmp_path):
    d = Daemon(monkeypatch, tmp_path)
    # Already imported while still recording: the staged copy is short.
    d.seen.add(MEMO)
    (d.imports / f"2026-12-16-074600_{MEMO}").write_bytes(b"\1" * 654_000)
    d.record(MEMO, 1_134_000, NOW - 3600)
    for _ in range(8):
        d.poll()
    assert d.runs == [(MEMO, True)]  # flagged and re-imported, exactly once
    assert MEMO in d.seen


def test_reimport_whose_copy_fails_is_not_relaunched_every_poll(monkeypatch, tmp_path):
    d = Daemon(monkeypatch, tmp_path, rc_for=lambda name: 1)  # importer fails, no copy
    d.seen.add(MEMO)
    (d.imports / f"2026-12-16-074600_{MEMO}").write_bytes(b"\1" * 654_000)
    d.record(MEMO, 1_134_000, NOW - 3600)
    for _ in range(8):
        d.poll()
    assert d.runs == [(MEMO, True)]


def test_imported_memo_of_unchanged_size_is_left_alone(monkeypatch, tmp_path):
    d = Daemon(monkeypatch, tmp_path)
    d.seen.add(MEMO)
    (d.imports / f"2026-12-16-074600_{MEMO}").write_bytes(b"\1" * 1_134_000)
    d.record(MEMO, 1_134_000, NOW - 3600)
    other = "20250101 101010-OLD00001.m4a"  # seen, no staged copy: no backfill
    d.seen.add(other)
    d.record(other, 9999, NOW - 86400)
    for _ in range(6):
        d.poll()
    assert d.runs == []


def test_importer_refusing_an_unsettled_source_defers_the_memo(monkeypatch, tmp_path):
    """The importer's own guard (exit 77: modified within the settle interval or
    changed during the copy) leaves the memo unseen and retried with backoff."""
    d = Daemon(monkeypatch, tmp_path, rc_for=lambda name: watch.IMPORT_EXIT_SOURCE_UNSETTLED)
    d.record(MEMO, 4000, NOW - 3600)
    for _ in range(3):
        d.poll()
    assert d.imported == [MEMO]
    assert MEMO not in d.seen and MEMO not in d.held
    assert d.deferred[MEMO]["reason"] == watch.SOURCE_UNSETTLED_REASON


@pytest.mark.parametrize("raw", ["", "abc", "-5"])
def test_unparsable_settle_interval_falls_back_to_the_default(monkeypatch, raw):
    monkeypatch.setenv("VOICE_MEMO_SETTLE_SECS", raw)
    assert watch.memo_settle_seconds() == watch.DEFAULT_MEMO_SETTLE_SECONDS


def test_small_growth_of_an_imported_memo_is_not_a_truncation(monkeypatch, tmp_path):
    """A few KB appended to an old memo (metadata, not audio) re-imports nothing."""
    d = Daemon(monkeypatch, tmp_path)
    d.seen.add(MEMO)
    (d.imports / f"2026-12-16-074600_{MEMO}").write_bytes(b"\1" * 1_134_000)
    d.record(MEMO, 1_134_000 + 4096, NOW - 3600)
    for _ in range(6):
        d.poll()
    assert d.runs == []


def test_deferred_reimport_is_retried_until_it_lands(monkeypatch, tmp_path):
    """Store deferred (76) after the full copy was staged: the grown check no
    longer fires, so the retry comes from the deferred entry."""
    outcomes = iter([watch.IMPORT_EXIT_STORE_DEFERRED, 0])
    d = Daemon(monkeypatch, tmp_path, rc_for=lambda name: next(outcomes))
    d.seen.add(MEMO)
    (d.imports / f"2026-12-16-074600_{MEMO}").write_bytes(b"\1" * 654_000)
    d.record(MEMO, 1_134_000, NOW - 3600)
    for _ in range(3):
        d.poll()
    assert d.runs == [(MEMO, True)]
    assert d.deferred[MEMO]["reimport"] is True
    # The deferred run staged nothing in this fake; stage the full copy as the
    # real importer would have, so only the deferred entry can drive the retry.
    (d.imports / f"2026-12-16-074601_{MEMO}").write_bytes(b"\1" * 1_134_000)
    for _ in range(4):
        d.poll()
    assert d.runs == [(MEMO, True), (MEMO, True)]
    assert MEMO not in d.deferred


def test_deferral_state_survives_while_the_memo_is_still_recording(monkeypatch, tmp_path):
    d = Daemon(monkeypatch, tmp_path)
    d.deferred[MEMO] = {"reason": "x", "attempts": 3, "next_attempt_at": NOW, "notified": True}
    other = "20261215 090000-DONE0001.m4a"
    d.record(other, 4000, NOW - 3600)
    for i in range(3):
        d.record(MEMO, 1000 + i, d.now)  # still recording
        d.poll()
    assert d.imported == [other]  # the settled memo ran, so pruning ran
    assert d.deferred[MEMO]["attempts"] == 3
