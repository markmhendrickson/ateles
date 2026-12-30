"""Daily report records: the private folder, and a reservation that survives a crash."""

import errno
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from execution.scripts import daily_report_state as state

SETTING = "ATELES_DAILY_REPORT_STATE_DIR"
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


def _refusal(folder, create=True):
    with pytest.raises(state.UntrustedStateFolder) as refused:
        state.state_folder({SETTING: str(folder)}, create=create)
    return str(refused.value)


@pytest.mark.parametrize("value", ["", "   "])
def test_missing_setting_is_refused(value):
    assert _refusal(value) == f"{SETTING} is missing"
    with pytest.raises(state.UntrustedStateFolder, match="is missing"):
        state.state_folder({})


@pytest.mark.parametrize("value", ["state", "./state", "../state"])
def test_relative_folder_is_refused_and_not_created(value, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert _refusal(value) == f"{SETTING} is not an absolute path"
    assert list(tmp_path.iterdir()) == []


def test_home_folder_expands_and_is_created_private(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = state.state_folder({SETTING: "~/new/state"}, create=True)
    assert folder == (tmp_path / "new/state").resolve()
    assert folder.stat().st_mode & 0o777 == 0o700


def test_missing_folder_is_created_only_on_request(tmp_path):
    with pytest.raises(FileNotFoundError):
        state.state_folder({SETTING: str(tmp_path / "state")})
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o770, 0o777, 0o1777, 0o701])
def test_folder_open_to_others_is_refused(tmp_path, mode):
    folder = tmp_path / "state"
    folder.mkdir()
    folder.chmod(mode)
    assert "is not private" in _refusal(folder)


@pytest.mark.parametrize("mode, accepted", [(0o777, False), (0o775, False), (0o1777, True), (0o755, True)])
def test_folder_above_that_others_can_change_is_refused(tmp_path, mode, accepted):
    above = tmp_path / "above"
    above.mkdir()
    above.chmod(mode)
    folder = above / "state"
    if accepted:
        assert state.state_folder({SETTING: str(folder)}, create=True) == folder.resolve()
    else:
        assert "lies in a folder that another user can change" in _refusal(folder)


@pytest.mark.parametrize("whose", ["folder", "above"])
def test_folder_of_another_user_is_refused(tmp_path, monkeypatch, whose):
    folder = tmp_path / "above/state"
    folder.mkdir(parents=True)
    folder.chmod(0o700)
    foreign = folder if whose == "folder" else folder.parent
    original = Path.stat

    def stat_of_another_user(path, **kwargs):
        info = original(path, **kwargs)
        if path == foreign.resolve():
            return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1)
        return info

    monkeypatch.setattr(Path, "stat", stat_of_another_user)
    assert ("is not private" if whose == "folder" else "another user can change") in _refusal(folder)


def test_link_is_judged_by_the_folder_it_leads_to(tmp_path):
    target = tmp_path / "shared"
    target.mkdir()
    target.chmod(0o777)
    link = tmp_path / "state"
    link.symlink_to(target)
    assert "is not private" in _refusal(link)


def test_file_in_place_of_the_folder_is_refused(tmp_path):
    place = tmp_path / "state"
    place.write_text("untouched")
    assert _refusal(place) == f"{SETTING} is not a folder"
    assert place.read_text() == "untouched"


@pytest.fixture
def synced(monkeypatch):
    """The names of what was written through to the disk, in order."""
    names, original = [], state._sync

    def track(descriptor):
        original(descriptor)
        info = os.fstat(descriptor)
        names.append((info.st_dev, info.st_ino))

    monkeypatch.setattr(state, "_sync", track)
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


def test_created_folders_are_written_through_also_on_a_later_run(tmp_path, synced):
    for _ in range(2):  # the second time the folder is there: an earlier run may have failed before the sync
        synced.clear()
        folder = state.state_folder({SETTING: str(tmp_path / "a/b/state")}, create=True)
        assert {_id(tmp_path), _id(tmp_path / "a"), _id(folder.parent)} <= set(synced)


def test_folder_is_not_written_through_when_only_read(tmp_path, synced):
    tmp_path.chmod(0o700)
    assert state.state_folder({SETTING: str(tmp_path)}) == tmp_path.resolve()
    assert synced == []


def test_second_reservation_is_refused_and_changes_nothing(path):
    _reserve(path)
    with pytest.raises(FileExistsError):
        state.reserve(path, END, "/other")
    assert _saved(path) == RESERVED


@pytest.mark.parametrize("which", ["_sync", "_sync_folder"])
def test_reservation_that_is_not_written_through_raises_and_keeps_the_day_closed(path, monkeypatch, which):
    monkeypatch.setattr(state, which, lambda _target: (_ for _ in ()).throw(OSError("no sync")))
    with pytest.raises(OSError, match="no sync"):
        _reserve(path)
    monkeypatch.undo()
    with pytest.raises(FileExistsError):
        _reserve(path)


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOTSUP, errno.EINVAL])
def test_full_sync_that_fails_is_an_error_and_never_a_plain_sync(path, monkeypatch, code):
    monkeypatch.setattr(state.fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(state.fcntl, "fcntl", lambda *_args: (_ for _ in ()).throw(OSError(code, "full sync")))
    monkeypatch.setattr(state.os, "fsync", lambda _descriptor: pytest.fail("plain sync"))
    with pytest.raises(OSError, match="full sync"):
        _reserve(path)


def test_plain_sync_where_the_system_has_no_full_sync(path, monkeypatch):
    calls = []
    monkeypatch.delattr(state.fcntl, "F_FULLFSYNC", raising=False)
    monkeypatch.setattr(state.os, "fsync", calls.append)
    _reserve(path)
    assert len(calls) == 2


def _put_in_place(path, kind):
    """What may stand where the reserved record should be."""
    if kind != "missing":
        path.unlink()
    if kind == "link":
        other = path.with_name("other.json")
        other.write_text(json.dumps(RESERVED))
        path.symlink_to(other)
    elif kind == "folder":
        path.mkdir()
    elif kind == "pipe":
        os.mkfifo(path)
    elif kind == "missing":
        path.unlink()
    else:
        path.write_text({"empty": "", "part": '{"started_at": "2026', "not text": "[" * 100_000, "list": "[]",
                         "finished": json.dumps({**RESERVED, **DONE}),
                         "other run": json.dumps({**RESERVED, "delivery_marker": "/other"})}[kind])


@pytest.mark.parametrize("kind", ["missing", "empty", "part", "not text", "list", "link", "folder", "pipe",
                                  "finished", "other run"])
def test_finish_refuses_anything_but_the_record_this_run_reserved(path, kind):
    reserved = _reserve(path)
    _put_in_place(path, kind)
    before = path.read_bytes() if path.is_file() else None
    with pytest.raises(state.RecordError):
        state.finish(path, reserved, **DONE)
    assert (path.read_bytes() if path.is_file() else None) == before
    assert not path.with_suffix(".json.tmp").exists()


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
