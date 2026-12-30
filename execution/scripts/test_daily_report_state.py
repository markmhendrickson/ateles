"""Daily report records: the private folder, and a reservation that survives a crash."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from execution.scripts import daily_report_state as state

SETTING = "ATELES_DAILY_REPORT_STATE_DIR"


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


def test_reserve_writes_file_then_folder_entry_through(tmp_path, synced):
    path = tmp_path / "run-2026-12-28.json"
    state.reserve(path, {"exit_code": None})
    assert json.loads(path.read_text()) == {"exit_code": None}
    assert synced == [_id(path), _id(tmp_path)]


def test_finish_writes_file_then_folder_entry_through(tmp_path, synced):
    path = tmp_path / "run-2026-12-28.json"
    state.reserve(path, {"exit_code": None})
    synced.clear()
    state.finish(path, {"exit_code": 0})
    assert json.loads(path.read_text()) == {"exit_code": 0}
    assert synced == [_id(path), _id(tmp_path)]
    assert [entry.name for entry in tmp_path.iterdir()] == [path.name]


def test_created_folders_are_written_through(tmp_path, synced):
    folder = state.state_folder({SETTING: str(tmp_path / "a/b/state")}, create=True)
    assert set(synced) == {_id(tmp_path), _id(tmp_path / "a"), _id(folder.parent)}


def test_second_reservation_is_refused_and_changes_nothing(tmp_path):
    path = tmp_path / "run-2026-12-28.json"
    state.reserve(path, {"first": True})
    with pytest.raises(FileExistsError):
        state.reserve(path, {"first": False})
    assert json.loads(path.read_text()) == {"first": True}


def test_reservation_that_is_not_written_through_raises_and_keeps_the_day_closed(tmp_path, monkeypatch):
    path = tmp_path / "run-2026-12-28.json"
    monkeypatch.setattr(state, "_sync_folder", lambda _folder: (_ for _ in ()).throw(OSError("no sync")))
    with pytest.raises(OSError, match="no sync"):
        state.reserve(path, {})
    with pytest.raises(FileExistsError):
        state.reserve(path, {})


def test_failed_finish_keeps_the_reserved_record(tmp_path, monkeypatch):
    path = tmp_path / "run-2026-12-28.json"
    state.reserve(path, {"exit_code": None})
    monkeypatch.setattr(state.os, "replace", lambda *_args: (_ for _ in ()).throw(OSError("denied")))
    with pytest.raises(OSError, match="denied"):
        state.finish(path, {"exit_code": 0})
    assert json.loads(path.read_text()) == {"exit_code": None}


@pytest.mark.parametrize("existing", ["link", "file"])
def test_finish_replaces_a_leftover_without_writing_through_it(tmp_path, existing):
    path = tmp_path / "run-2026-12-28.json"
    state.reserve(path, {"exit_code": None})
    target = tmp_path / "other.json"
    target.write_text("untouched")
    leftover = tmp_path / "run-2026-12-28.json.tmp"
    if existing == "link":
        leftover.symlink_to(target)
    else:
        os.link(target, leftover)
    state.finish(path, {"exit_code": 0})
    assert path.is_file() and not path.is_symlink()
    assert json.loads(path.read_text()) == {"exit_code": 0}
    assert target.read_text() == "untouched"


def test_sync_falls_back_where_the_volume_has_no_full_sync(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(state.fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(state.fcntl, "fcntl", lambda *_args: (_ for _ in ()).throw(OSError("not supported")))
    monkeypatch.setattr(state.os, "fsync", calls.append)
    state.reserve(tmp_path / "run.json", {})
    assert len(calls) == 2
