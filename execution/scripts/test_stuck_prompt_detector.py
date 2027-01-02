"""Behavioral tests for the recent Claude transcript watcher."""

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import stuck_prompt_detector as detector

NOW = datetime(2026, 12, 31, 20, tzinfo=timezone.utc)


def event(kind, stamp, content):
    return json.dumps({"type": kind, "timestamp": stamp.isoformat(), "message": {"content": content}})


def call(stamp, ident="tool-1"):
    return event("assistant", stamp, [{"type": "tool_use", "id": ident, "name": "Bash"}])


def answer(stamp, ident="tool-1"):
    return event("user", stamp, [{"type": "tool_result", "tool_use_id": ident}])


def transcript(root, lines, session="session", modified=NOW):
    path = root / "project" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    os.utime(path, (modified.timestamp(), modified.timestamp()))
    return path


def test_tail_reads_at_most_200_kib_and_never_starts_large_file_at_zero(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    path = transcript(root, [call(NOW - timedelta(hours=2))] + [" " * 1000] * 5000 + [call(NOW - timedelta(minutes=25), "tail")])
    assert path.stat().st_size > 5_000_000
    original_open = Path.open
    observations = []

    class Observed:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def fileno(self):
            return self.handle.fileno()

        def seek(self, offset, whence=0):
            observations.append(("seek", offset))
            return self.handle.seek(offset, whence)

        def read(self, size=-1):
            observations.append(("read", self.handle.tell(), size))
            return self.handle.read(size)

    def watched_open(self, *args, **kwargs):
        handle = original_open(self, *args, **kwargs)
        return Observed(handle) if self == path else handle

    monkeypatch.setattr(Path, "open", watched_open)
    result = detector.scan_projects(root, tmp_path / "state", NOW)
    assert [item.tool_use_id for item in result.findings] == ["tail"]
    reads = [item for item in observations if item[0] == "read"]
    assert reads and all(item[1] > 0 for item in reads)
    assert sum(item[2] for item in reads) <= detector.TAIL_BYTES


def test_modification_window_boundary_and_old_sessions_not_alerted(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [call(NOW - timedelta(hours=3))], "recent", NOW - timedelta(hours=23, minutes=59))
    transcript(root, [call(NOW - timedelta(hours=25))], "old", NOW - timedelta(hours=24, minutes=1))
    result = detector.scan_projects(root, tmp_path / "state", NOW)
    assert [item.session_id for item in result.findings] == ["recent"]
    assert (result.scanned, result.outside_window) == (1, 1)


def test_malformed_line_is_skipped_counted_and_does_not_hide_later_call(tmp_path, capsys):
    root = tmp_path / "projects"
    current = datetime.now(timezone.utc)
    path = transcript(root, ["{bad secret contents", call(current - timedelta(minutes=25))], modified=current)
    assert detector.main(["--projects-root", str(root), "--state", str(tmp_path / "state")]) == 0
    output = capsys.readouterr()
    assert "malformed_files=1" in output.out
    assert "session=session" in output.out
    assert str(path) in output.err
    assert "secret contents" not in output.err


def test_all_malformed_and_unreadable_files_are_unavailable(tmp_path, monkeypatch, capsys):
    root = tmp_path / "projects"
    bad = transcript(root, ["{bad"])
    unreadable = transcript(root, [call(NOW - timedelta(minutes=25))], "unreadable")
    original = detector._tail_lines

    def read(path):
        if path == unreadable:
            raise detector.DetectorUnavailable("read transcript", path)
        return original(path)

    monkeypatch.setattr(detector, "_tail_lines", read)
    result = detector.scan_projects(root, tmp_path / "state", NOW)
    assert (result.unavailable, result.malformed_files) == (2, 1)
    error = capsys.readouterr().err
    assert str(bad) in error and str(unreadable) in error
    assert "{bad" not in error


def test_naive_timestamp_is_unavailable_and_mixed_offsets_compare_as_instants(tmp_path):
    root = tmp_path / "projects"
    on_boundary = (NOW - timedelta(minutes=20)).astimezone(timezone(timedelta(hours=-5)))
    transcript(root, [call(on_boundary)], "boundary")
    transcript(root, [call((NOW - timedelta(minutes=21)).astimezone(timezone(timedelta(hours=3))))], "stuck")
    transcript(root, [call(NOW.replace(tzinfo=None))], "naive")
    result = detector.scan_projects(root, tmp_path / "state", NOW)
    assert [item.session_id for item in result.findings] == ["stuck"]
    assert result.unavailable == 1
    result = detector.scan_projects(root, tmp_path / "state", NOW + timedelta(microseconds=1))
    assert {item.session_id for item in result.findings} == {"boundary", "stuck"}


def test_parallel_results_clear_matching_ids_in_any_order(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [call(NOW - timedelta(minutes=25), ident) for ident in ("a", "b", "c")] + [answer(NOW, "c"), answer(NOW, "a")])
    assert [item.tool_use_id for item in detector.scan_projects(root, tmp_path / "state", NOW).findings] == ["b"]


@pytest.mark.parametrize("reply", [None, False, 1])
def test_unconfirmed_reply_exits_nonzero_leaves_state_unset_and_retries(tmp_path, reply):
    root = tmp_path / "projects"
    transcript(root, [call(NOW - timedelta(minutes=25))])
    state = tmp_path / "state"
    first = detector.scan_projects(root, state, NOW, lambda *_: reply)
    assert first.unconfirmed == 1
    assert json.loads(state.read_text()) == {}
    retried = detector.scan_projects(root, state, NOW + timedelta(minutes=1), lambda *_: True)
    assert len(retried.findings) == 1 and retried.unconfirmed == 0


def test_report_exception_is_unconfirmed(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [call(NOW - timedelta(minutes=25))])

    def broken(*_):
        raise RuntimeError("private detail")

    result = detector.scan_projects(root, tmp_path / "state", NOW, broken)
    assert result.unconfirmed == 1


def test_read_only_scan_does_not_advance_receipt_and_complete_result_clears_it(tmp_path):
    root = tmp_path / "projects"
    path = transcript(root, [call(NOW - timedelta(minutes=25))])
    state = tmp_path / "state"
    assert len(detector.scan_projects(root, state, NOW).findings) == 1
    assert not state.exists()
    assert len(detector.scan_projects(root, state, NOW, lambda *_: True).findings) == 1
    assert state.stat().st_mode & 0o777 == 0o600
    transcript(root, [call(NOW - timedelta(minutes=25)), answer(NOW)])
    detector.scan_projects(root, state, NOW + timedelta(minutes=1), lambda *_: True)
    assert json.loads(state.read_text()) == {}
    assert path.exists()


def test_incomplete_or_outside_window_scan_preserves_receipt(tmp_path):
    root = tmp_path / "projects"
    path = transcript(root, [call(NOW - timedelta(minutes=25))])
    state = tmp_path / "state"
    detector.scan_projects(root, state, NOW, lambda *_: True)
    receipt = json.loads(state.read_text())
    path.write_text("{bad\n" + event("user", NOW, [{"type": "text", "text": "hi"}]) + "\n")
    detector.scan_projects(root, state, NOW + timedelta(minutes=1), lambda *_: True)
    assert json.loads(state.read_text()) == receipt
    os.utime(path, ((NOW - timedelta(days=2)).timestamp(),) * 2)
    detector.scan_projects(root, state, NOW + timedelta(minutes=2), lambda *_: True)
    assert json.loads(state.read_text()) == receipt


def test_call_scrolling_out_of_tail_does_not_clear_receipt(tmp_path):
    root = tmp_path / "projects"
    path = transcript(root, [call(NOW - timedelta(minutes=25))])
    state = tmp_path / "state"
    detector.scan_projects(root, state, NOW, lambda *_: True)
    receipt = json.loads(state.read_text())
    with path.open("a") as handle:
        handle.write((event("user", NOW, [{"type": "text", "text": "x" * 1000}]) + "\n") * 210)
    detector.scan_projects(root, state, NOW + timedelta(minutes=1), lambda *_: True)
    assert json.loads(state.read_text()) == receipt


def test_cli_summarizes_empty_scan_and_missing_root(tmp_path, capsys):
    root = tmp_path / "projects"
    root.mkdir()
    assert detector.main(["--projects-root", str(root)]) == 0
    assert "files_scanned=0 outside_window=0 malformed_files=0 unavailable=0 unconfirmed=0" in capsys.readouterr().out
    assert detector.main(["--projects-root", str(tmp_path / "missing")]) == 1
    output = capsys.readouterr()
    assert "unavailable=1" in output.out
    assert str(tmp_path / "missing") in output.err


def test_cli_unconfirmed_alert_exits_nonzero_and_names_summary_cause(tmp_path, monkeypatch, capsys):
    root = tmp_path / "projects"
    current = datetime.now(timezone.utc)
    transcript(root, [call(current - timedelta(minutes=25))], modified=current)
    monkeypatch.setattr(detector, "_notify", lambda _: None)
    state = tmp_path / "state"
    assert detector.main(["--projects-root", str(root), "--state", str(state), "--notify"]) == 1
    output = capsys.readouterr()
    assert "unconfirmed=1" in output.out
    assert json.loads(state.read_text()) == {}


def test_state_write_failure_preserves_previous_receipt(tmp_path, monkeypatch):
    root = tmp_path / "projects"
    transcript(root, [call(NOW - timedelta(minutes=25))])
    state = tmp_path / "state"
    state.write_text("{}")

    def failed_replace(*_):
        raise OSError("private detail")

    monkeypatch.setattr(detector.os, "replace", failed_replace)
    with pytest.raises(detector.DetectorUnavailable):
        detector.scan_projects(root, state, NOW, lambda *_: True)
    assert state.read_text() == "{}"


def test_malformed_state_timestamp_refuses_alert_before_sending(tmp_path):
    root = tmp_path / "projects"
    transcript(root, [call(NOW - timedelta(minutes=25))])
    state = tmp_path / "state"
    state.write_text(json.dumps({"project:other:call": "2026-12-31T19:00:00"}))
    sent = []
    with pytest.raises(detector.DetectorUnavailable):
        detector.scan_projects(root, state, NOW, lambda *_: sent.append(True))
    assert sent == []
