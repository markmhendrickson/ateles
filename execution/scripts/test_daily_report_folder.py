"""Daily report: only a private folder is accepted, and a new one is on the disk before it is returned."""

import errno
import os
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
    assert folder == tmp_path / "new/state"
    assert [path.stat().st_mode & 0o777 for path in (folder, folder.parent)] == [0o700, 0o700]


def test_missing_folder_is_created_only_on_request(tmp_path):
    assert _refusal(tmp_path / "state", create=False) == f"{SETTING} leads to a folder that does not exist"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize("kind", ["below a file", "links in a circle", "unknown home", "name too long"])
def test_folder_that_cannot_be_made_or_read_is_refused_with_a_reason(tmp_path, kind, create):
    place = tmp_path / "place"
    if kind == "below a file":
        place.write_text("untouched")
        value, reason = place / "state", "is not a folder, or lies below something that is not one"
    elif kind == "links in a circle":
        place.symlink_to(place)
        value, reason = place, "leads through a link; set the path that the link leads to"
    elif kind == "name too long":
        value, reason = tmp_path / ("x" * 300), "leads to a folder that cannot be made or read"
    else:
        value, reason = "~no-such-user-here/state", "starts with a home folder that is not known"
    before = sorted(tmp_path.iterdir())
    assert _refusal(value, create=create) == f"{SETTING} {reason}"
    assert sorted(tmp_path.iterdir()) == before


def test_folder_that_may_not_be_read_is_refused_with_a_reason(tmp_path, monkeypatch):
    (tmp_path / "state").mkdir(mode=0o700)
    original = os.lstat

    def denied(path, **kwargs):
        if path == tmp_path:
            raise PermissionError("no")
        return original(path, **kwargs)

    monkeypatch.setattr(disk.os, "lstat", denied)
    assert "cannot be made or read" in _refusal(tmp_path / "state", create=False)


@pytest.mark.parametrize("error, reason", [(FileNotFoundError, "does not exist"),
                                           (PermissionError, "cannot be made or read"),
                                           (OSError, "cannot be made or read")])
@pytest.mark.parametrize("step", ["lstat", "open"])
def test_folder_disappears_before_sync_is_refused_with_reason(tmp_path, monkeypatch, step, error, reason):
    """The check has passed; then a folder is gone or closed when it is looked at or opened for the disk."""
    check, original, written = disk._check, getattr(os, step), []

    def failing(path, *args, **kwargs):
        if path == tmp_path:
            raise error("synthetic")
        return original(path, *args, **kwargs)

    def checked(folder, create):
        check(folder, create)
        monkeypatch.setattr(disk.os, step, failing)

    monkeypatch.setattr(disk, "_check", checked)
    monkeypatch.setattr(disk, "write_through", written.append)
    assert _refusal(tmp_path / "a/state") == f"{SETTING} leads to a folder that {reason}"
    assert written == []


@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize("name", ["with\0zero", "with\ud800half"])
def test_name_that_no_folder_can_have_is_refused_with_a_reason(tmp_path, name, create):
    assert _refusal(f"{tmp_path}/{name}", create=create) == f"{SETTING} leads to a folder that cannot be made or read"


@pytest.mark.parametrize("fails", [False, True])
def test_no_folder_is_left_open(tmp_path, monkeypatch, fails):
    opened, closed, original_open, original_close = [], [], os.open, os.close

    def tracked_open(*args):
        opened.append(original_open(*args))
        return opened[-1]

    def tracked_close(descriptor):
        closed.append(descriptor)
        original_close(descriptor)

    def full(_descriptor):
        raise OSError("synthetic full disk")

    monkeypatch.setattr(disk.os, "open", tracked_open)
    monkeypatch.setattr(disk.os, "close", tracked_close)
    setting = {SETTING: str(tmp_path / "a/state")}
    if fails:
        monkeypatch.setattr(disk, "write_through", full)
        with pytest.raises(OSError, match="synthetic full disk"):
            disk.state_folder(setting, create=True)
    else:
        disk.state_folder(setting, create=True)
    assert len(opened) > 2
    assert sorted(opened) == sorted(closed)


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
        assert disk.state_folder({SETTING: str(folder)}, create=True) == folder
    else:
        assert "lies in a folder that another user can change" in _refusal(folder / "deeper")
        assert list(above.iterdir()) == []  # nothing is made below it


@pytest.mark.parametrize("whose", ["folder", "above"])
def test_folder_of_another_user_is_refused(tmp_path, monkeypatch, whose):
    """Also in a shared folder with the sticky bit, where its owner could still move it."""
    folder = tmp_path / "shared/above/state"
    folder.mkdir(parents=True)
    folder.parent.parent.chmod(0o1777)
    folder.chmod(0o700)
    foreign = folder if whose == "folder" else folder.parent
    original = os.lstat

    def lstat_of_another_user(path, **kwargs):
        info = original(path, **kwargs)
        if path == foreign:
            return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1)
        return info

    monkeypatch.setattr(disk.os, "lstat", lstat_of_another_user)
    assert ("is not private" if whose == "folder" else "another user can change") in _refusal(folder)


@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize("place", ["the folder", "above it"])
def test_link_is_refused_also_when_it_leads_to_a_private_folder(tmp_path, place, create):
    """A link in a shared folder can be turned elsewhere after the check, so none is followed."""
    private = disk.state_folder({SETTING: str(tmp_path / "private/state")}, create=True)
    link = tmp_path / "link"
    link.symlink_to(private if place == "the folder" else private.parent)
    value = link if place == "the folder" else link / "state"
    assert _refusal(value, create=create) == f"{SETTING} leads through a link; set the path that the link leads to"


@pytest.mark.parametrize("by", ["folder", "link"])
def test_folder_replaced_during_the_check_is_refused(tmp_path, monkeypatch, by):
    folder, other = tmp_path / "state", tmp_path / "other"
    for path in (folder, other):
        path.mkdir(mode=0o700)
    original = os.open

    def after_a_swap(path, *args, **kwargs):
        monkeypatch.setattr(disk.os, "open", original)
        folder.rename(tmp_path / "moved")
        if by == "folder":
            other.rename(folder)
        else:
            folder.symlink_to(other)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(disk.os, "open", after_a_swap)
    reason = "was replaced while it was checked" if by == "folder" else "cannot be made or read"
    assert reason in _refusal(folder, create=False)


def test_two_runs_that_make_the_folder_at_once_both_get_it(tmp_path, monkeypatch):
    original = os.mkdir

    def second(path, mode):
        original(path, mode)
        original(path, mode)

    monkeypatch.setattr(disk.os, "mkdir", second)
    assert disk.state_folder({SETTING: str(tmp_path / "state")}, create=True) == tmp_path / "state"


def test_steps_back_in_the_path_are_taken_out(tmp_path):
    assert disk.state_folder({SETTING: str(tmp_path / "a/../state")}, create=True) == tmp_path / "state"
    assert [path.name for path in tmp_path.iterdir()] == ["state"]


def test_file_in_place_of_the_folder_is_refused(tmp_path):
    place = tmp_path / "state"
    place.write_text("untouched")
    assert _refusal(place) == f"{SETTING} is not a folder, or lies below something that is not one"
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
    assert disk.state_folder({SETTING: str(tmp_path)}) == tmp_path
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
