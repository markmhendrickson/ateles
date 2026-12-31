"""The record says which files are ours, and nothing else does. A write is whole or did not happen."""
import hashlib
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gws_gate_files as files  # noqa: E402

HEAD = "Written by execution/scripts/install_gws_gate.py. Fingerprints of the files that it put into this folder:\n"
FIRST, LAST, OTHER = "1" * 64, "e" * 64, "0123456789abcdef" * 4
RECORD, PART = "gws.ateles-installed", ".gws-gate-part"


def closed(lines):
    return lines + "end " + hashlib.sha256(lines.encode()).hexdigest() + "\n"


WHOLE = closed(f"{HEAD}{FIRST}\n{LAST}\n")


def state(folder):
    return {path.name: os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else "folder" for path in folder.iterdir()}


def test_a_folder_without_a_record_lists_nothing(tmp_path):
    assert files.read_record(tmp_path) == set()


def test_a_record_is_read_as_it_was_written(tmp_path):
    files.write_record(tmp_path, {LAST, FIRST})
    assert state(tmp_path) == {RECORD: WHOLE.encode()}
    assert stat.S_IMODE((tmp_path / RECORD).stat().st_mode) == 0o600
    assert files.read_record(tmp_path) == {FIRST, LAST}
    many = {digit * 64 for digit in "0123456789abcdef"}
    files.write_record(tmp_path, many)
    assert files.read_record(tmp_path) == many
    assert (tmp_path / RECORD).read_text().splitlines()[1:-1] == sorted(many)


@pytest.mark.parametrize("known", [set(), {"theirs"}, {FIRST, FIRST[:-1]}, {FIRST + "\n"}, {FIRST.replace("1", "A")}])
def test_a_record_that_could_not_be_read_again_is_not_written(tmp_path, known):
    with pytest.raises(ValueError):
        files.write_record(tmp_path, known)
    assert state(tmp_path) == {}


def test_a_record_that_is_cut_off_anywhere_is_not_a_record(tmp_path):
    for length in range(len(WHOLE)):
        (tmp_path / RECORD).write_text(WHOLE[:length])
        assert files.read_record(tmp_path) is None, length


@pytest.mark.parametrize("text", [
    pytest.param(closed(HEAD), id="lists nothing"),
    pytest.param(closed(f"{HEAD}theirs\n"), id="no fingerprint"),
    pytest.param(closed(f"{HEAD}{FIRST}\ntheirs\n"), id="one line is no fingerprint"),
    pytest.param(closed(f"{HEAD}{LAST}\n{FIRST}\n"), id="not in order"),
    pytest.param(closed(f"{HEAD}{FIRST}\n{FIRST}\n"), id="twice the same"),
    pytest.param(closed(f"{HEAD}{'A' * 64}\n"), id="capital letters"),
    pytest.param(closed(f"theirs\n{FIRST}\n"), id="another heading"),
    pytest.param(f"{HEAD}{FIRST}\nend {OTHER}\n", id="closed with another fingerprint"),
    pytest.param(WHOLE.replace(FIRST, OTHER), id="a line changed after it was closed"),
    pytest.param(WHOLE + "theirs\n", id="a line added"),
    pytest.param(WHOLE.replace("\n", "\r\n"), id="other line ends"),
    pytest.param(WHOLE + "\u00e9", id="not plain text"),
    pytest.param("\u00e9", id="nothing but other text"),
])
def test_anything_else_under_its_name_is_not_a_record(tmp_path, text):
    (tmp_path / RECORD).write_bytes(text.encode())
    assert files.read_record(tmp_path) is None


def test_a_link_or_a_folder_is_not_a_record(tmp_path):
    (tmp_path / "elsewhere").write_text(WHOLE)
    record = tmp_path / RECORD
    for target in ("elsewhere", "gone", WHOLE.splitlines()[0]):
        record.symlink_to(target)
        assert files.read_record(tmp_path) is None
        record.unlink()
    record.mkdir()
    assert files.read_record(tmp_path) is None


def test_a_record_that_cannot_be_read_is_not_an_empty_one(tmp_path, monkeypatch):
    files.write_record(tmp_path, {FIRST})

    def unreadable(_path):
        raise PermissionError("no")

    monkeypatch.setattr(Path, "read_bytes", unreadable)
    assert files.read_record(tmp_path) is None


@pytest.mark.parametrize("error", [PermissionError, NotADirectoryError, OSError])
@pytest.mark.parametrize("written", [False, True])
def test_a_path_that_cannot_be_looked_at_is_not_reported_as_absent(tmp_path, monkeypatch, written, error):
    if written:
        files.write_record(tmp_path, {FIRST})
        (tmp_path / PART).write_text("half")

    def unknown(*_args, **_kwargs):
        raise error("no")

    for name in ("lstat", "stat"):
        monkeypatch.setattr(files.os, name, unknown)
    if not written:  # then there is nothing to read either, and it still must not count as an empty record
        monkeypatch.setattr(Path, "read_bytes", unknown)
    found, left, there = files.read_record(tmp_path), files.stopped_write(tmp_path), files.is_there(tmp_path / "x")
    monkeypatch.undo()
    assert found is None or (written and found == {FIRST})
    assert left == tmp_path / PART and there is True


def test_what_is_there(tmp_path):
    (tmp_path / "file").write_text("")
    (tmp_path / "dead link").symlink_to("gone")
    assert [files.is_there(tmp_path / name) for name in ("file", "dead link", ".", "gone", "gone/too")] == [True, True, True, False, False]


def test_contents_and_fingerprints(tmp_path):
    (tmp_path / "file").write_bytes(b"target")
    (tmp_path / "link").symlink_to("target")
    (tmp_path / "folder").mkdir()
    assert [files.contents(tmp_path / name) for name in ("file", "link", "folder", "gone")] == [b"target", "target", None, None]
    marks = [files.fingerprint(what) for what in (b"target", "target", b"", "", b"link target")]
    assert len(set(marks)) == 5 and all(len(mark) == 64 for mark in marks)
    assert files.fingerprint(None) is None


@pytest.mark.parametrize("target", ["zi\u00e8l/\u96ea", "a b\n\u00e9", "\udcff"])
def test_a_link_to_a_name_in_other_letters_is_kept_and_is_not_a_file_with_the_same_bytes(tmp_path, target):
    files.put(tmp_path / "link", target)
    files.put(tmp_path / "file", os.fsencode(target))
    assert files.contents(tmp_path / "link") == target and files.contents(tmp_path / "file") == os.fsencode(target)
    marks = {files.fingerprint(what) for what in (target, os.fsencode(target), target.encode("ascii", "replace").decode())}
    assert len(marks) == 3 and files.fingerprint(files.contents(tmp_path / "link")) == files.fingerprint(target)


def test_only_a_link_and_a_plain_file_have_contents(tmp_path, monkeypatch):
    """A pipe would keep a reader waiting, so it must not be opened at all. And a path that cannot be looked at is not taken for a file, so no link is followed."""
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / "file").write_text("text")
    (tmp_path / "link").symlink_to("file")
    read = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda path: pytest.fail("opened a pipe") if path.is_fifo() else read(path))
    assert [files.contents(tmp_path / name) for name in ("pipe", ".", "gone", "link", "file")] == [None, None, None, "file", b"text"]

    def unknown(*_args, **_kwargs):
        raise PermissionError("no")

    monkeypatch.setattr(files.os, "lstat", unknown)
    assert files.contents(tmp_path / "link") is None


@pytest.mark.parametrize("given", [lambda: [FIRST, LAST, FIRST], lambda: iter([LAST, FIRST]), lambda: {FIRST: 1, LAST: 2}.keys()])
def test_a_written_record_can_always_be_read(tmp_path, given):
    files.write_record(tmp_path, given())
    assert files.read_record(tmp_path) == {FIRST, LAST}


@pytest.mark.parametrize("what", [b"new", b"", "a target"])
@pytest.mark.parametrize("before", [None, "file", "link"])
def test_a_write_replaces_only_what_stands_under_its_name(tmp_path, what, before):
    (tmp_path / "theirs").write_text("theirs")
    if before:
        (tmp_path / "ours").symlink_to("theirs") if before == "link" else (tmp_path / "ours").write_text("old")
    files.put(tmp_path / "ours", what)
    assert state(tmp_path) == {"theirs": b"theirs", "ours": what}
    if isinstance(what, bytes):
        assert stat.S_IMODE((tmp_path / "ours").stat().st_mode) == 0o755


class HalfWritten:
    """A file that stops after half of what is written to it."""

    def __init__(self, stream, stop):
        self.stream, self.stop = stream, stop

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.stream.close()

    def write(self, what):
        self.stream.write(what[:len(what) // 2])
        self.stream.flush()
        self.stop()


def stop_at(patch, name, stop):
    """Stop at this step of a write; where the step writes, half way through it."""
    real = os.fdopen
    patch.setattr(files.os, name, (lambda *args: HalfWritten(real(*args), stop)) if name == "fdopen" else lambda *_args: stop())


STEPS = [(b"new contents", name) for name in ("open", "fdopen", "chmod", "replace")] + [("a target", name) for name in ("symlink", "replace")]


@pytest.mark.parametrize("stop", [OSError("disk full"), KeyboardInterrupt()], ids=["error", "interrupt"])
@pytest.mark.parametrize("what, step", STEPS)
def test_a_write_that_stops_changes_nothing(tmp_path, monkeypatch, what, step, stop):
    def stopped():
        raise stop

    (tmp_path / "ours").write_text("old")
    stop_at(monkeypatch, step, stopped)
    with pytest.raises(type(stop)):
        files.put(tmp_path / "ours", what)
    assert state(tmp_path) == {"ours": b"old"} and files.stopped_write(tmp_path) is None


@pytest.mark.parametrize("what, step", STEPS)
def test_a_write_that_is_killed_leaves_the_old_file_and_is_found(tmp_path, what, step):
    (tmp_path / "ours").write_text("old")
    child = os.fork()
    if not child:
        try:
            stop_at(pytest.MonkeyPatch(), step, lambda: os._exit(9))
            files.put(tmp_path / "ours", what)
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 9
    assert (tmp_path / "ours").read_text() == "old"
    begun = step not in ("open", "symlink")
    assert files.stopped_write(tmp_path) == (tmp_path / PART if begun else None)
    assert set(state(tmp_path)) == ({"ours", PART} if begun else {"ours"})


@pytest.mark.parametrize("what", [b"new", "a target"])
@pytest.mark.parametrize("kind", ["file", "folder", "dead link"])
def test_what_stands_under_the_temporary_name_is_found_and_stays(tmp_path, what, kind):
    part = tmp_path / PART
    if kind == "file":
        part.write_text("theirs")
    elif kind == "folder":
        part.mkdir()
    else:
        part.symlink_to("gone")
    before = state(tmp_path)
    assert files.stopped_write(tmp_path) == part
    with pytest.raises(FileExistsError):
        files.put(tmp_path / "ours", what)
    assert state(tmp_path) == before
