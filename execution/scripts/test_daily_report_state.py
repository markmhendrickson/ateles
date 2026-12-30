"""Daily report: one record per day, and a reservation that survives a crash."""

import errno
import json
import os

import pytest

from execution.scripts import daily_report_folder as disk
from execution.scripts import daily_report_state as state

START, END = "2026-12-28T07:00:00+01:00", "2026-12-28T07:02:00+01:00"
RESERVED = {"started_at": START, "ended_at": None, "exit_code": None, "delivery_marker": "/m", "delivered": None}
DONE = {"ended_at": END, "exit_code": 0, "delivered": True}


@pytest.fixture
def path(tmp_path):
    return tmp_path / "run-2026-12-28.json"


def _reserve(path):
    return state.reserve(path, START, "/m")


def _saved(path):
    return json.loads(path.read_text())


@pytest.fixture
def synced(monkeypatch):
    """The names of what was written through to the disk, in order."""
    names, original = [], disk.write_through

    def track(descriptor):
        original(descriptor)
        info = os.fstat(descriptor)
        names.append((info.st_dev, info.st_ino))

    monkeypatch.setattr(disk, "write_through", track)
    return names


def _id(path):
    info = os.stat(path)
    return info.st_dev, info.st_ino


def test_reserve_writes_file_then_folder_entry_through(path, synced):
    assert _reserve(path) == RESERVED == _saved(path)
    assert synced == [_id(path), _id(path.parent)]


def test_finish_writes_file_then_folder_entry_through(path, synced):
    reserved = _reserve(path)
    synced.clear()
    assert state.finish(path, reserved, **DONE) == {**RESERVED, **DONE} == _saved(path)
    assert synced == [_id(path), _id(path.parent)]
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]


def test_second_reservation_is_refused_and_changes_nothing(path):
    _reserve(path)
    with pytest.raises(FileExistsError):
        state.reserve(path, END, "/other")
    assert _saved(path) == RESERVED


@pytest.mark.parametrize("which", ["write_through", "write_folder_through"])
def test_reservation_that_is_not_written_through_raises_and_keeps_the_day_closed(path, monkeypatch, which):
    monkeypatch.setattr(disk, which, lambda _target: (_ for _ in ()).throw(OSError("no sync")))
    with pytest.raises(OSError, match="no sync"):
        _reserve(path)
    monkeypatch.undo()
    with pytest.raises(FileExistsError):
        _reserve(path)


def _put_in_place(path, kind):
    """What may stand where the reserved record should be."""
    path_text = path.read_text()
    if kind != "missing":
        path.unlink()
    if kind == "link":
        other = path.with_name("other.json")
        other.write_text(path_text)
        path.symlink_to(other)
    elif kind == "folder":
        path.mkdir()
    elif kind == "pipe":
        os.mkfifo(path)
    elif kind == "missing":
        path.unlink()
    else:
        path.write_text({"empty": "", "part": '{"started_at": "2026', "not text": "[" * 100_000, "list": "[]",
                         "finished": json.dumps({**RESERVED, **DONE}, sort_keys=True),
                         "other run": json.dumps({**RESERVED, "delivery_marker": "/other"}, sort_keys=True),
                         "field twice": '{"started_at": "2020-01-01T00:00:00+00:00", ' + path_text[1:],
                         "other layout": json.dumps(RESERVED, indent=1), "more after it": path_text + " "}[kind])


@pytest.mark.parametrize("kind", ["missing", "empty", "part", "not text", "list", "link", "folder", "pipe",
                                  "finished", "other run", "field twice", "other layout", "more after it"])
def test_finish_refuses_anything_but_the_record_this_run_reserved(path, kind):
    reserved = _reserve(path)
    _put_in_place(path, kind)
    before = path.read_bytes() if path.is_file() else None
    with pytest.raises(state.RecordError):
        state.finish(path, reserved, **DONE)
    assert (path.read_bytes() if path.is_file() else None) == before
    assert not path.with_suffix(".json.tmp").exists()


def test_finish_refuses_record_read_error_without_replacing_record(path, monkeypatch):
    reserved = _reserve(path)
    before, original = path.read_bytes(), os.open

    def fail_on_the_record(target, *args, **kwargs):
        if target == path:
            raise OSError(errno.EIO, "read failed")
        return original(target, *args, **kwargs)

    monkeypatch.setattr(state.os, "open", fail_on_the_record)
    with pytest.raises(state.RecordError, match="cannot be read") as refused:
        state.finish(path, reserved, **DONE)
    monkeypatch.undo()
    assert refused.value.__cause__.errno == errno.EIO
    assert path.read_bytes() == before
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]


def test_finished_record_cannot_be_finished_again(path):
    finished = state.finish(path, _reserve(path), **DONE)
    with pytest.raises(state.RecordError):
        state.finish(path, finished, **{**DONE, "exit_code": 3})
    assert _saved(path) == finished


TIMES = ["", None, 5, "today", "2026-12-28", "2026-12-28T07:02:00"]


@pytest.mark.parametrize("field, value", [
    *(("ended_at", value) for value in TIMES),
    *(("exit_code", value) for value in (None, "0", 0.0, True, False, [])),
    *(("delivered", value) for value in (0, 1, "true", "", [], {})),
])
def test_finish_refuses_a_wrong_value_and_writes_nothing(path, field, value):
    reserved = _reserve(path)
    with pytest.raises(state.RecordError, match="a finished record needs"):
        state.finish(path, reserved, **{**DONE, field: value})
    assert _saved(path) == RESERVED
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]


@pytest.mark.parametrize("started_at, marker", [
    *((value, "/m") for value in TIMES), *((START, value) for value in ("", None, 5, "m", "./m"))])
def test_reserve_refuses_a_wrong_value_and_leaves_the_day_open(path, started_at, marker):
    with pytest.raises(state.RecordError, match="a reserved record needs"):
        state.reserve(path, started_at, marker)
    assert list(path.parent.iterdir()) == []


@pytest.mark.parametrize("record", [None, [], {}, {**RESERVED, "more": 1}, {**RESERVED, "started_at": "today"},
                                    {**RESERVED, "delivered": False}, {**RESERVED, "exit_code": 0}])
def test_finish_refuses_a_predecessor_that_is_no_reserved_record(path, record):
    path.write_text(json.dumps(record))
    with pytest.raises(state.RecordError, match="not the one that this run reserved"):
        state.finish(path, record, **DONE)
    assert _saved(path) == record


@pytest.mark.parametrize("code", [0, 3, 127, -9])
def test_any_whole_exit_code_and_a_clock_set_back_are_kept(path, code):
    earlier = "2026-12-28T06:59:00+01:00"
    assert state.finish(path, _reserve(path), ended_at=earlier, exit_code=code, delivered=False)["exit_code"] == code
    assert _saved(path)["ended_at"] == earlier


@pytest.mark.parametrize("delivered", [True, False, None])
def test_finished_record_keeps_what_is_known_about_the_delivery(path, delivered):
    state.finish(path, _reserve(path), **{**DONE, "delivered": delivered})
    assert _saved(path) == {**RESERVED, **DONE, "delivered": delivered}


@pytest.mark.parametrize("which, stands", [("write_through", RESERVED), ("write_folder_through", {**RESERVED, **DONE})])
def test_finish_that_is_not_written_through_raises_and_leaves_a_whole_record(path, monkeypatch, which, stands):
    reserved = _reserve(path)
    monkeypatch.setattr(disk, which, lambda _target: (_ for _ in ()).throw(OSError("no sync")))
    with pytest.raises(OSError, match="no sync"):
        state.finish(path, reserved, **DONE)
    assert _saved(path) == stands


@pytest.fixture
def altering_disk(path, monkeypatch):
    """A disk that reports success and keeps something else. Returns the switch that turns it on."""
    return lambda: monkeypatch.setattr(disk, "write_through", lambda descriptor: os.pwrite(descriptor, b"[", 0))


def test_reservation_that_reads_back_differently_raises_and_keeps_the_day_closed(path, altering_disk, monkeypatch):
    altering_disk()
    with pytest.raises(state.RecordError, match="not the one that was written"):
        _reserve(path)
    monkeypatch.undo()
    with pytest.raises(FileExistsError):
        _reserve(path)


def test_finish_that_reads_back_differently_raises_and_keeps_the_reserved_record(path, altering_disk):
    reserved = _reserve(path)
    altering_disk()
    with pytest.raises(state.RecordError, match="not the one that was written"):
        state.finish(path, reserved, **DONE)
    assert _saved(path) == RESERVED


def test_finish_is_an_error_when_the_new_record_is_not_in_place(path, monkeypatch):
    reserved = _reserve(path)
    monkeypatch.setattr(state.os, "replace", lambda *_args: None)
    with pytest.raises(state.RecordError, match="not the one that was written"):
        state.finish(path, reserved, **DONE)
    assert _saved(path) == RESERVED


def test_written_record_that_cannot_be_read_back_is_an_error(path, monkeypatch):
    monkeypatch.setattr(state.os, "open", lambda *_args, **_more: (_ for _ in ()).throw(OSError(errno.EIO, "read failed")))
    with pytest.raises(state.RecordError, match="cannot be read"):
        _reserve(path)


def test_failed_finish_keeps_the_reserved_record(path, monkeypatch):
    reserved = _reserve(path)
    monkeypatch.setattr(state.os, "replace", lambda *_args: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(OSError, match="denied"):
        state.finish(path, reserved, **DONE)
    assert _saved(path) == RESERVED


@pytest.mark.parametrize("existing", ["link", "file"])
def test_finish_replaces_a_leftover_without_writing_through_it(path, existing):
    reserved = _reserve(path)
    target = path.with_name("other.json")
    target.write_text("untouched")
    leftover = path.with_suffix(".json.tmp")
    if existing == "link":
        leftover.symlink_to(target)
    else:
        os.link(target, leftover)
    state.finish(path, reserved, **DONE)
    assert not path.is_symlink() and _saved(path) == {**RESERVED, **DONE}
    assert target.read_text() == "untouched"
