"""Daily report: only a private folder is accepted, and a new one is on the disk before it is returned."""

import errno
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from execution.scripts import daily_report_folder as disk

SETTING = "ATELES_DAILY_REPORT_STATE_DIR"


def _refusal(folder, create=True):
    with pytest.raises(disk.UntrustedStateFolder) as refused:
        disk.state_folder({SETTING: str(folder)}, create=create)
    return str(refused.value)


@pytest.mark.parametrize("value", ["", "   "])
def test_missing_setting_is_refused(value):
    assert _refusal(value) == f"{SETTING} is missing"
    with pytest.raises(disk.UntrustedStateFolder, match="is missing"):
        disk.state_folder({})


@pytest.mark.parametrize("value", ["state", "./state", "../state"])
def test_relative_folder_is_refused_and_not_created(value, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    assert _refusal(value) == f"{SETTING} is not an absolute path"
    assert list(tmp_path.iterdir()) == []


def test_home_folder_expands_and_is_created_private(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = disk.state_folder({SETTING: "~/new/state"}, create=True)
    assert folder == (tmp_path / "new/state").resolve()
    assert folder.stat().st_mode & 0o777 == 0o700


def test_missing_folder_is_created_only_on_request(tmp_path):
    with pytest.raises(FileNotFoundError):
        disk.state_folder({SETTING: str(tmp_path / "state")})
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o770, 0o777, 0o1777, 0o701])
def test_folder_open_to_others_is_refused(tmp_path, mode):
    folder = tmp_path / "state"
    folder.mkdir()
    folder.chmod(mode)
    assert "is not private" in _refusal(folder)


@pytest.mark.parametrize("mode", [0o600, 0o500, 0o300])
def test_folder_without_owner_access_is_refused(tmp_path, mode):
    folder = tmp_path / "state"
    folder.mkdir()
    folder.chmod(mode)
    assert "is not private" in _refusal(folder)
    assert folder.stat().st_mode & 0o777 == mode
    folder.chmod(0o700)  # so that the test folder can be removed


@pytest.mark.parametrize("mode, accepted", [(0o777, False), (0o775, False), (0o1777, True), (0o755, True)])
def test_folder_above_that_others_can_change_is_refused(tmp_path, mode, accepted):
    above = tmp_path / "above"
    above.mkdir()
    above.chmod(mode)
    folder = above / "state"
    if accepted:
        assert disk.state_folder({SETTING: str(folder)}, create=True) == folder.resolve()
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


def test_created_folders_are_written_through_also_on_a_later_run(tmp_path, synced):
    for _ in range(2):  # the second time the folder is there: an earlier run may have failed before the sync
        synced.clear()
        folder = disk.state_folder({SETTING: str(tmp_path / "a/b/state")}, create=True)
        assert {_id(tmp_path), _id(tmp_path / "a"), _id(folder.parent)} <= set(synced)


def test_folder_is_not_written_through_when_only_read(tmp_path, synced):
    tmp_path.chmod(0o700)
    assert disk.state_folder({SETTING: str(tmp_path)}) == tmp_path.resolve()
    assert synced == []


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOTSUP, errno.EINVAL])
def test_full_sync_that_fails_is_an_error_and_never_a_plain_sync(tmp_path, monkeypatch, code):
    monkeypatch.setattr(disk.fcntl, "F_FULLFSYNC", 51, raising=False)
    monkeypatch.setattr(disk.fcntl, "fcntl", lambda *_args: (_ for _ in ()).throw(OSError(code, "full sync")))
    monkeypatch.setattr(disk.os, "fsync", lambda _descriptor: pytest.fail("plain sync"))
    with pytest.raises(OSError, match="full sync"):
        disk.state_folder({SETTING: str(tmp_path / "state")}, create=True)


def test_plain_sync_where_the_system_has_no_full_sync(tmp_path, monkeypatch):
    calls = []
    monkeypatch.delattr(disk.fcntl, "F_FULLFSYNC", raising=False)
    monkeypatch.setattr(disk.os, "fsync", calls.append)
    disk.write_folder_through(tmp_path)
    assert len(calls) == 1
