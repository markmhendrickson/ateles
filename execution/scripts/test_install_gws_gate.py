"""Tests of the installer of the launcher in front of gws. The real gws can neither be found nor started from here."""
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_gws_gate as launcher_tests  # noqa: E402 — the folders of their own, and the stand-ins for gws

ROOT, SEND, FAKE, refused = launcher_tests.ROOT, launcher_tests.SEND, launcher_tests.FAKE, launcher_tests.refused
INSTALLER = ROOT / "execution/scripts/install_gws_gate.py"
OURS = ["gmail_calls.py", "gmail_approval.py", "gmail_call_check.py", "gws.ateles-original", "gws.ateles-installed"]
FILES = {"gws", *OURS}


class Setup(launcher_tests.Setup):
    """gws as npm installs it, and nothing else."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.package = self.real.parent
        self.manifest()

    def manifest(self, name="@googleworkspace/cli", folder=None, **program):
        ((folder or self.package) / "package.json").write_text(json.dumps({"name": name, "bin": program or {"gws": "run-gws.js"}}))

    def install(self, *args, installer=INSTALLER):
        return subprocess.run([sys.executable, str(installer), "--dir", str(self.bin), *args],
                              env=self.env, capture_output=True, text=True)

    def started(self, version=False):
        """The calls that reached gws; the installer's own --version only on request."""
        return [call for call in super().started() if version or call != ["--version"]]


@pytest.fixture
def plain(tmp_path, monkeypatch):
    yield from launcher_tests.isolated(Setup(tmp_path), monkeypatch)


@pytest.fixture
def gate(plain):
    assert plain.install().returncode == 0
    return plain


@pytest.fixture
def installer(plain):
    """The installer inside this process, so that a test can make one of its steps fail."""
    spec = importlib.util.spec_from_file_location("install_gws_gate", INSTALLER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.run = lambda *args: module.main(["--dir", str(plain.bin), *args])
    return module


def _checkout(folder, change=None, text=""):
    """Another checkout, with text added to one of its files. Returns its installer."""
    for path in ("lib/gmail_calls.py", "lib/gmail_approval.py", "lib/gmail_call_check.py", "execution/scripts/gws_gate.py", "execution/scripts/install_gws_gate.py"):
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, folder / path)
        if Path(path).name == change:
            with (folder / path).open("a") as stream:
                stream.write(text)
    return folder / "execution/scripts/install_gws_gate.py"


def test_installer_never_searches_for_gws(plain, tmp_path):
    """The decoy is on PATH here; the fixture sees whether it was touched."""
    outside = {**plain.env, "PATH": plain.outside}
    for args in ([], ["--check"], ["--uninstall"], ["--dir", plain.bin.name], ["--dir", str(tmp_path / "home")], ["--dir", str(tmp_path / "none")]):
        result = subprocess.run([sys.executable, str(INSTALLER), *args], env=outside, cwd=tmp_path, capture_output=True, text=True)
        assert result.returncode != 0
        assert "required: --dir" in result.stderr or "is not the full path of a folder that holds gws" in result.stderr
    assert plain.names() == {"gws"} and plain.started(version=True) == []


def test_install_check_and_uninstall(plain):
    assert plain.install("--check").returncode == 1
    assert plain.install("--uninstall").returncode == 1
    seen = []
    for _ in range(2):  # a second run writes nothing: every file is still the same one
        assert plain.install().returncode == 0
        seen.append({path.name: (path.lstat().st_ino, path.lstat().st_mtime_ns, path.lstat().st_ctime_ns) for path in plain.bin.iterdir()})
        assert plain.install("--check").returncode == 0
        assert plain.names() == FILES
    assert seen[0] == seen[1]
    plain.call()
    assert plain.names() == FILES, "a call leaves nothing beside the programs"
    assert plain.install("--uninstall").returncode == 0
    assert plain.names() == {"gws"} and (plain.bin / "gws").resolve() == plain.real.resolve()
    assert plain.started() == [], "the installer asks gws for its version and nothing else"


def test_installation_asks_gws_without_and_through_the_launcher(plain):
    assert plain.install().returncode == 0
    assert plain.started(version=True) == [["--version"], ["--version"]]


@pytest.mark.parametrize("name", ["gws_gate.py", "gmail_calls.py", "gmail_approval.py", "gmail_call_check.py"])
def test_a_newer_version_is_noticed_and_installed(gate, tmp_path, name):
    installer = _checkout(tmp_path / "newer", name, "# newer\n")
    installed = "gws" if name == "gws_gate.py" else name
    check = gate.install("--check", installer=installer)
    assert check.returncode == 1 and f"({installed})" in check.stderr and "without --check" in check.stderr
    assert gate.install(installer=installer).returncode == 0
    assert gate.install("--check", installer=installer).returncode == 0
    assert (gate.bin / installed).read_text().endswith("# newer\n")
    assert gate.call(["drive"]).returncode == 0


def _newer(installer, patch, tmp_path):
    """Let the installer work from a newer checkout, in which every file has changed."""
    folder = tmp_path / "all newer"
    if not folder.exists():
        _checkout(folder)
        for path in [*(folder / "lib").iterdir(), folder / "execution/scripts/gws_gate.py"]:
            path.write_text(path.read_text() + "# newer\n")
    patch.setattr(installer, "SOURCE", folder / "execution/scripts/gws_gate.py")
    patch.setattr(installer, "LIBRARY", folder / "lib")


def _original_is_back(setup, code, error):
    assert code == 1
    assert "was not installed" in error and "The original gws is back and works" in error
    assert "No launcher guards Gmail calls now" in error
    assert setup.names() == {"gws"} and (setup.bin / "gws").resolve() == setup.real.resolve()
    assert setup.call(["drive"]).stdout == "fake-output\n"


@pytest.mark.parametrize("fault", ["(\n", "raise SystemExit(3)\n", "raise SystemExit(0)\n"])
@pytest.mark.parametrize("update", [False, True])
def test_launcher_that_does_not_work_is_taken_out_again(plain, tmp_path, update, fault):
    if update:
        assert plain.install().returncode == 0
    installer = _checkout(tmp_path / "broken")
    source = installer.with_name("gws_gate.py")
    source.write_text(source.read_text().replace("import os\n", "import os\n" + fault, 1))
    result = plain.install(installer=installer)
    assert "same answer" in result.stderr
    _original_is_back(plain, result.returncode, result.stderr)
    assert plain.install().returncode == 0 and plain.install("--check").returncode == 0


@pytest.mark.parametrize("update", [False, True])
def test_launcher_that_is_not_executable_is_taken_out_again(plain, installer, tmp_path, monkeypatch, capsys, update):
    if update:
        assert plain.install().returncode == 0
        _newer(installer, monkeypatch, tmp_path)
    monkeypatch.setattr(installer.os, "chmod", lambda *_args: None)
    code = installer.run()
    monkeypatch.undo()
    error = capsys.readouterr().err
    assert "not executable" in error
    _original_is_back(plain, code, error)


class HalfWritten:
    """A file that stops after half of what is written to it."""

    def __init__(self, stream, stop):
        self.stream, self.stop = stream, stop

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.stream.close()

    def write(self, contents):
        self.stream.write(contents[:len(contents) // 2])
        self.stream.flush()
        self.stop()


def _stop_at(patch, installer, step, stop):
    """Stop once: before this step of the installer, or half way through it where the step writes. Returns the steps taken."""
    taken = []

    def stopping(name, real):
        def run(*args, **kwargs):
            if name == "open" and args[0] == os.devnull:  # for a program that is started; no step of the installer
                return real(*args, **kwargs)
            taken.append(name)
            if len(taken) - 1 != step:
                return real(*args, **kwargs)
            return HalfWritten(real(*args, **kwargs), stop) if name == "fdopen" else stop()
        return run

    for name in ("open", "fdopen", "chmod", "symlink", "replace"):
        patch.setattr(installer.os, name, stopping(name, getattr(os, name)))
    patch.setattr(installer, "_version", lambda _program: b"gws 1.2.3\n")  # quicker; other tests start the real files
    return taken


WRITTEN = ["open", "fdopen", "chmod", "replace"]  # the record first, then the link to the original, then four files


def _steps(update):
    return WRITTEN * 5 if update else [*WRITTEN, "symlink", "replace", *WRITTEN * 4]


@pytest.mark.parametrize("stop", [OSError("disk full"), KeyboardInterrupt()], ids=["error", "interrupt"])
@pytest.mark.parametrize("update", [False, True])
def test_installation_that_stops_anywhere_leaves_the_original(plain, installer, tmp_path, capsys, update, stop):
    def stopped():
        raise stop

    npm, steps = _state(plain.bin), _steps(update)
    for step in range(len(steps) + 1):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(installer, "_version", lambda _program: b"gws 1.2.3\n")
            if update:
                assert installer.run() == 0
                _newer(installer, patch, tmp_path)
            capsys.readouterr()
            taken = _stop_at(patch, installer, step, stopped)
            code, error = installer.run(), capsys.readouterr().err
        if step == len(steps):
            assert (code, taken) == (0, steps), "every step was stopped once"
        else:
            assert code == 1 and "was not installed" in error and "is back and works" in error and type(stop).__name__ in error
            assert _state(plain.bin) == npm, (step, steps[step])


@pytest.mark.parametrize("stop", [OSError("disk full"), KeyboardInterrupt()], ids=["error", "interrupt"])
@pytest.mark.parametrize("update", [False, True])
@pytest.mark.parametrize("name", ["gws", "gmail_calls.py", "gws.ateles-installed"])
def test_a_way_back_that_fails_too_is_said_with_what_to_do(plain, installer, tmp_path, monkeypatch, capsys, update, name, stop):
    """The launcher is in place, does not work, and then the folder cannot be brought back."""
    if update:
        assert plain.install().returncode == 0
        _newer(installer, monkeypatch, tmp_path)

    replace, unlink = os.replace, Path.unlink

    def failing_replace(source, destination):
        if (Path(source).name, Path(destination).name) == ("gws.ateles-original", name):
            raise stop
        replace(source, destination)

    def failing_unlink(path, **kwargs):
        if path.name == name:
            raise stop
        unlink(path, **kwargs)

    monkeypatch.setattr(installer, "_problem", lambda *_args: "it does not work")
    monkeypatch.setattr(installer.os, "replace", failing_replace)
    monkeypatch.setattr(installer.Path, "unlink", failing_unlink)
    assert installer.run() == 1
    monkeypatch.undo()
    error = capsys.readouterr().err
    assert "was not installed: it does not work" in error
    _says_what_is_unknown(error, stop)
    assert plain.install("--uninstall").returncode == 0 and plain.names() == {"gws"}, "the way out that the message names"
    assert plain.install().returncode == 0 and plain.install("--check").returncode == 0


def test_any_other_stop_says_that_the_state_is_unknown(plain):
    """Here the output is closed, after everything is in place."""
    result = subprocess.run([sys.executable, "-c", "import os, runpy, sys; os.close(1); sys.stdout = open(os.open(os.devnull, os.O_RDONLY), 'w', buffering=1); "
                             "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')", str(INSTALLER), "--dir", str(plain.bin)],
                            env=plain.env, stderr=subprocess.PIPE, text=True)
    assert result.returncode != 0 and "This script stopped (" in result.stderr
    assert "It is unknown whether a launcher guards Gmail calls now: run it again with --check" in result.stderr
    assert plain.install("--check").returncode == 0


def test_original_that_does_not_answer_after_the_way_back_is_said(plain, installer, monkeypatch, capsys):
    answers = iter([b"gws 1.2.3\n", None, None])
    monkeypatch.setattr(installer, "_version", lambda _program: next(answers))
    assert installer.run() == 1
    assert "is back but does not answer" in capsys.readouterr().err


def test_gws_that_does_not_run_is_left_alone(plain):
    plain.program(plain.real, "#!/bin/sh\nexit 1\n")
    result = plain.install()
    assert result.returncode == 1 and "does not answer to --version" in result.stderr
    assert plain.names() == {"gws"}


def test_missing_or_locked_part_is_noticed_and_repaired(gate):
    (gate.bin / "gmail_calls.py").unlink()
    assert "(gmail_calls.py)" in gate.install("--check").stderr
    assert gate.install().returncode == 0
    (gate.bin / "gws").chmod(0o600)
    assert "not executable" in gate.install("--check").stderr
    assert gate.install().returncode == 0
    assert gate.install("--check").returncode == 0


def test_npm_update_replaces_the_launcher_and_a_new_run_brings_it_back(gate):
    (gate.bin / "gws").unlink()
    (gate.bin / "gws").symlink_to(gate.real)
    check = gate.install("--check")
    assert check.returncode == 1 and "npm update" in check.stderr
    assert gate.install().returncode == 0
    assert gate.install("--check").returncode == 0
    refused(gate.call(), "needs its own approval")


@pytest.mark.parametrize("args", [(), ("--check",), ("--uninstall",)])
def test_launcher_without_its_original_is_reported_and_left_alone(gate, args):
    (gate.bin / "gws.ateles-original").unlink()
    before = {path.name: path.read_bytes() for path in gate.bin.iterdir()}
    result = gate.install(*args)
    assert result.returncode == 1 and "Install gws again with npm" in result.stderr
    assert {path.name: path.read_bytes() for path in gate.bin.iterdir()} == before
    (gate.bin / "gws").unlink()
    (gate.bin / "gws").symlink_to(gate.real)  # what npm does
    assert gate.install().returncode == 0 and gate.install("--check").returncode == 0, "the way back that the message names"


@pytest.mark.parametrize("case", ["script", "node script", "copy", "other folder", "other package", "other program", "no manifest", "bad manifest"])
def test_gws_that_npm_did_not_install_is_left_alone_and_not_started(plain, tmp_path, case):
    gws = plain.bin / "gws"
    if case in ("script", "node script", "copy"):
        gws.unlink()
        plain.program(gws, {"script": "#!/bin/sh\n: node\n", "node script": "#!/usr/bin/env node\n", "copy": FAKE}[case])
    elif case == "other folder":
        other = tmp_path / "node_modules/mine/run-gws.js"
        other.parent.mkdir()
        plain.program(other, FAKE)
        plain.manifest(folder=other.parent)  # it claims to be the package
        gws.unlink()
        gws.symlink_to(other)
    elif case == "other package":
        plain.manifest(name="mine")
    elif case == "other program":
        plain.manifest(gws="another.js")
    elif case == "no manifest":
        (plain.package / "package.json").unlink()
    else:
        (plain.package / "package.json").write_text('["gws"]')
    before = (gws.is_symlink(), gws.read_bytes())
    result = plain.install()
    assert result.returncode == 1 and "not the gws program" in result.stderr
    assert plain.names() == {"gws"} and (gws.is_symlink(), gws.read_bytes()) == before
    assert plain.started(version=True) == []


def test_the_folder_of_the_package_is_not_the_folder_of_the_command(plain):
    """There the program itself stands, not npm's link to it."""
    plain.program(plain.package / "gws", FAKE)
    plain.manifest(gws="gws")
    plain.bin = plain.package
    before = plain.names()
    result = plain.install()
    assert result.returncode == 1 and "not the gws program" in result.stderr
    assert plain.names() == before and plain.started(version=True) == []


def _put(path, kind, tmp_path):
    """Something of someone else in this place. The kept original may even be a true link to npm's program."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    if kind == "file":
        path.write_text("theirs")
    elif kind == "folder":
        path.mkdir()
    elif kind == "npm link":
        path.symlink_to(tmp_path / "node_modules/@googleworkspace/cli/run-gws.js")
    else:
        path.symlink_to(tmp_path / "gone")


def _state(folder):
    return {path.name: os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else "folder" for path in folder.iterdir()}


@pytest.mark.parametrize("kind", ["file", "dead link", "npm link", "folder"])
@pytest.mark.parametrize("name", OURS)
def test_files_of_someone_else_are_never_touched(plain, tmp_path, name, kind):
    """Also not where a kept original from npm stands beside them, which once counted as proof that they are ours."""
    for original_too in (False, True):
        if original_too and name != "gws.ateles-original":
            (plain.bin / "gws.ateles-original").symlink_to(plain.real)
        _put(plain.bin / name, kind, tmp_path) if not original_too else None
        before = _state(plain.bin)
        for args in ([], ["--uninstall"], ["--check"]):
            result = plain.install(*args)
            assert result.returncode == 1 and "Nothing was changed" in result.stderr
            assert args or name in result.stderr and "not as this script wrote it" in result.stderr
        assert _state(plain.bin) == before
    assert plain.started(version=True) == []


@pytest.mark.parametrize("name, npm_update", [("gws", False)] + [(name, update) for name in OURS for update in (False, True)])
def test_file_changed_after_the_installation_is_never_touched(gate, name, npm_update):
    if npm_update:
        (gate.bin / "gws").unlink()
        (gate.bin / "gws").symlink_to(gate.real)
    changed = gate.bin / name
    if name == "gws.ateles-original":
        changed.unlink()
        changed.symlink_to(f"{gate.package}/../cli/run-gws.js")  # still npm's program, but not the link we wrote
    elif name == "gws.ateles-installed":
        changed.write_text("theirs")
    else:
        changed.write_text(changed.read_text() + "# their change\n")
    before = _state(gate.bin)
    for args in ([], ["--uninstall"], ["--check"]):
        result = gate.install(*args)
        assert result.returncode == 1 and "Nothing was changed" in result.stderr
        assert (args == ["--check"] and npm_update) or name in result.stderr
    assert _state(gate.bin) == before


HEX = "0123456789abcdef" * 4


@pytest.mark.parametrize("change", [
    lambda lines: lines[:1],  # the heading alone
    lambda lines: [lines[0], "theirs"],
    lambda lines: [lines[0], HEX],  # looks right, but nothing closes it
    lambda lines: [lines[0], HEX, "end " + HEX],  # closed with something else
    lambda lines: [lines[0], lines[-1]],
    lambda lines: [*lines, "theirs"],
    lambda lines: [lines[0], HEX, *lines[1:]],
    lambda lines: ["theirs", *lines[1:]],
    lambda lines: []])
@pytest.mark.parametrize("fresh", [False, True])
def test_a_record_counts_only_as_this_script_writes_it(gate, change, fresh):
    """Nothing but the whole contents is proof. That must also hold where no other file of ours is there."""
    record = gate.bin / "gws.ateles-installed"
    lines = record.read_text().splitlines()
    if fresh:
        assert gate.install("--uninstall").returncode == 0
    record.write_text("".join(line + "\n" for line in change(lines)))
    before = _state(gate.bin)
    for args in ([], ["--uninstall"], ["--check"]):
        result = gate.install(*args)
        assert result.returncode == 1 and "Nothing was changed" in result.stderr
        assert (fresh and args == ["--check"]) or "gws.ateles-installed" in result.stderr
    assert _state(gate.bin) == before


def test_a_record_that_lists_nothing_is_not_our_record(plain):
    record = plain.bin / "gws.ateles-installed"
    record.write_text(NOTHING)
    before = _state(plain.bin)
    for args in ([], ["--uninstall"], ["--check"]):
        result = plain.install(*args)
        assert result.returncode == 1 and "Nothing was changed" in result.stderr
        assert args == ["--check"] or record.name in result.stderr
    assert _state(plain.bin) == before


def test_link_in_place_of_the_record_is_not_our_record(gate, tmp_path):
    record = gate.bin / "gws.ateles-installed"
    record.rename(tmp_path / "moved")
    record.symlink_to(tmp_path / "moved")
    before = _state(gate.bin)
    for args in ([], ["--uninstall"], ["--check"]):
        result = gate.install(*args)
        assert result.returncode == 1 and "gws.ateles-installed" in result.stderr and "Nothing was changed" in result.stderr
    assert _state(gate.bin) == before


def test_uninstall_after_an_npm_update_removes_what_is_left(gate):
    (gate.bin / "gws").unlink()
    (gate.bin / "gws").symlink_to(gate.real)
    assert gate.install("--uninstall").returncode == 0
    assert gate.names() == {"gws"} and (gate.bin / "gws").resolve() == gate.real.resolve()


def _says_what_is_unknown(error, stop):
    assert "stopped half way" in error and type(stop).__name__ in error and "It is unknown whether a launcher guards Gmail calls now" in error
    assert "run this script again: with --uninstall" in error and "--check says" in error and "is back and works" not in error


@pytest.mark.parametrize("stop", [OSError("disk full"), KeyboardInterrupt()], ids=["error", "interrupt"])
@pytest.mark.parametrize("step", range(5))
def test_uninstall_that_stops_half_way_can_be_run_again(gate, installer, monkeypatch, capsys, step, stop):
    """One replacement and four deletions, stopped before each."""
    done = []

    def stopping(real):
        def run(*args, **kwargs):
            if len(done) == step:
                raise stop
            done.append(args)
            return real(*args, **kwargs)
        return run

    monkeypatch.setattr(installer.os, "replace", stopping(os.replace))
    monkeypatch.setattr(installer.Path, "unlink", stopping(Path.unlink))
    assert installer.run("--uninstall") == 1
    monkeypatch.undo()
    said = capsys.readouterr()
    _says_what_is_unknown(said.err, stop)
    assert not said.out
    assert gate.call(["drive"]).returncode == 0, "gws works at every point"
    assert gate.install("--uninstall").returncode == 0
    assert gate.names() == {"gws"} and (gate.bin / "gws").resolve() == gate.real.resolve()
    assert gate.install().returncode == 0 and gate.install("--check").returncode == 0


@pytest.mark.parametrize("again", [[], ["--uninstall"]], ids=["again", "uninstall"])
@pytest.mark.parametrize("update", [False, True])
def test_killed_installation_can_be_run_again_or_removed(plain, installer, tmp_path, monkeypatch, update, again):
    """A kill gives no chance to clean up: the next run must know whatever is there, also a file that is only half written."""
    monkeypatch.setattr(installer, "_version", lambda _program: b"gws 1.2.3\n")
    npm, left = _state(plain.bin), 0
    gws, original = plain.bin / "gws", plain.bin / "gws.ateles-original"
    for step in range(len(_steps(update))):
        if update:
            assert installer.run() == 0
        child = os.fork()
        if not child:
            try:
                patch = pytest.MonkeyPatch()
                if update:
                    _newer(installer, patch, tmp_path)
                _stop_at(patch, installer, step, lambda: os._exit(9))
                installer.run()
            finally:
                os._exit(1)
        assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 9
        assert gws.resolve() == plain.real.resolve() or (
            os.access(gws, os.X_OK) and original.resolve() == plain.real.resolve()), "gws works at every point"
        before = _state(plain.bin)
        if any(name.startswith(".gws-gate-") for name in before):
            left += 1
            assert installer.run("--check") == 1 and _state(plain.bin) == before
        assert installer.run(*again) == (1 if again and before == npm else 0), (step, before.keys())
        assert plain.names() == ({"gws"} if again else FILES)
        if not again:
            assert installer.run("--check") == 0 and installer.run("--uninstall") == 0
        assert _state(plain.bin) == npm
    assert left == sum(name in ("fdopen", "chmod", "replace") for name in _steps(update))


HEAD = "Written by execution/scripts/install_gws_gate.py. Fingerprints of the files that it put into this folder:\n"


FIRST, LAST = "1" * 64, "1" * 63 + "e"  # they differ at the very end, so a piece of the second fits the first too
LINES = f"{HEAD}{FIRST}\n{LAST}\n"
CLOSED = LINES + "end " + hashlib.sha256(LINES.encode()).hexdigest() + "\n"
NOTHING = HEAD + "end " + hashlib.sha256(HEAD.encode()).hexdigest() + "\n"  # closed as it should be, but it lists nothing


def test_a_record_that_is_cut_off_anywhere_is_known_as_ours(plain, installer):
    left = plain.bin / ".gws-gate-record"
    assert CLOSED.encode() == installer._record_text({LAST, FIRST})
    for length in range(len(CLOSED) + 1):
        left.write_text(CLOSED[:length])
        assert installer._is_begun_record(left), length


@pytest.mark.parametrize("text, ours", [
    ("", True), (HEAD, True), (LINES + "e", True), (CLOSED[:-9], True), (CLOSED, True),
    pytest.param(LINES + f"end {HEX}\n", False, id="closed with another fingerprint"),
    pytest.param(LINES + f"end {HEX}", False, id="closed with another fingerprint, no line end"),
    pytest.param(LINES + "end " + ("0" if CLOSED[len(LINES) + 4] != "0" else "1"), False, id="closing line begins wrong"),
    pytest.param(CLOSED.replace(FIRST, "0" * 64), False, id="closed, then a fingerprint changed"),
    pytest.param(f"{HEAD}{LAST}\n{FIRST}\n", False, id="not in order"),
    pytest.param(f"{HEAD}{LAST}\n0", False, id="not in order, cut off"),
    pytest.param(f"{HEAD}{LAST}\n{LAST}\n", False, id="twice the same"),
    pytest.param(f"{HEAD}{FIRST[:9]}\n{LAST}\n", False, id="short line in the middle"),
    pytest.param(LINES.replace("\n", "\r\n"), False, id="other line ends"),
    pytest.param(NOTHING, False, id="lists nothing"),
    pytest.param(NOTHING[:-9], False, id="lists nothing, cut off"),
    pytest.param("\u00e9", False, id="not plain text"),
    pytest.param(HEAD + "\u00e9", False, id="not plain text after the heading"),
    ("theirs", False), (HEAD + "theirs", False), (CLOSED + "theirs", False), (HEAD + FIRST + LAST, False), (HEAD[1:], False)])
def test_a_begun_record_is_removed_and_anything_else_under_its_name_is_not_touched(plain, text, ours):
    left = plain.bin / ".gws-gate-record"
    for args in (["--uninstall"], []):
        left.write_bytes(text.encode())
        result = plain.install(*args)
        assert (result.returncode == 0) is ours and left.exists() is not ours
        if ours:
            assert plain.names() == ({"gws"} if args else FILES)
        else:
            assert left.name in result.stderr and "Nothing was changed" in result.stderr
            assert plain.names() == {"gws", left.name} and left.read_bytes() == text.encode()
    for kind in ("folder", "dead link"):
        if left.exists():
            left.unlink()
        _put(left, kind, plain.bin)
        result = plain.install()
        assert result.returncode == 1 and left.name in result.stderr and "Nothing was changed" in result.stderr
        left.rmdir() if kind == "folder" else left.unlink()


def test_a_temporary_file_counts_as_ours_only_with_a_recorded_name(plain, installer):
    marks = [installer._fingerprint(path.read_bytes()) for path in [installer.SOURCE, *(installer.LIBRARY / name for name in installer.LIBRARY_NAMES)]]
    (plain.bin / f".gws-gate-{HEX}").write_text("theirs")  # a name that no record holds and no run uses
    for mark in marks:  # a name that the installer is about to use, but nothing records it yet
        (plain.bin / f".gws-gate-{mark}").write_text("theirs")
        before = _state(plain.bin)
        result = plain.install()
        assert result.returncode == 1 and mark in result.stderr and "Nothing was changed" in result.stderr
        assert _state(plain.bin) == before
        (plain.bin / f".gws-gate-{mark}").unlink()
    assert plain.install().returncode == 0 and plain.install("--check").returncode == 0
    recorded = plain.bin / f".gws-gate-{marks[0]}"
    recorded.mkdir()
    for args in ([], ["--uninstall"], ["--check"]):
        result = plain.install(*args)
        assert result.returncode == 1 and recorded.name in result.stderr and "Nothing was changed" in result.stderr
    recorded.rmdir()
    recorded.write_text("theirs")  # one that appears after the check is not overwritten either
    with pytest.raises(FileExistsError):
        installer._write(plain.bin / "new", b"ours", marks[0])
    assert recorded.read_text() == "theirs" and not (plain.bin / "new").exists()
    recorded.unlink()
    recorded.write_text("half")
    assert f"stopped left {recorded.name} behind" in plain.install("--check").stderr
    assert plain.install().returncode == 0 and plain.install("--check").returncode == 0
    for target in ("a target that is gone", plain.bin / "gws_gate.py", plain.bin / "gmail_calls.py"):
        recorded.symlink_to(target)  # a link is never half written, and this is not the one that the name stands for
        before = _state(plain.bin)
        for args in ([], ["--uninstall"], ["--check"]):
            result = plain.install(*args)
            assert result.returncode == 1 and recorded.name in result.stderr and "Nothing was changed" in result.stderr
        assert _state(plain.bin) == before
        recorded.unlink()
    link = plain.bin / f".gws-gate-{installer._fingerprint(os.readlink(plain.bin / 'gws.ateles-original'))}"
    link.symlink_to(os.readlink(plain.bin / "gws.ateles-original"))  # this one is
    assert f"stopped left {link.name} behind" in plain.install("--check").stderr
    assert plain.install().returncode == 0 and not os.path.lexists(link)
    assert plain.install("--uninstall").returncode == 0 and plain.names() == {"gws", f".gws-gate-{HEX}"}


@pytest.mark.parametrize("name", ["gws_gate.py", "gmail_calls.py", "gmail_approval.py", "gmail_call_check.py"])
@pytest.mark.parametrize("update", [False, True])
def test_a_checkout_without_one_of_the_files_changes_nothing(plain, tmp_path, name, update):
    if update:
        assert plain.install().returncode == 0
    installer = _checkout(tmp_path / "part", "gmail_calls.py", "# newer\n")
    next((tmp_path / "part").rglob(name)).unlink()
    before = _state(plain.bin)
    result = plain.install(installer=installer)
    assert result.returncode == 1 and name in result.stderr and "Nothing was changed" in result.stderr
    assert "not complete" in result.stderr and "Traceback" not in result.stderr
    assert _state(plain.bin) == before
    if update:
        if name != "gws_gate.py":
            (plain.bin / name).unlink()  # nothing to compare: missing here and there
        assert plain.install("--check", installer=installer).returncode == 1
        assert plain.install(installer=installer).returncode == 1
        assert plain.install("--uninstall", installer=installer).returncode == 0 and plain.names() == {"gws"}


@pytest.mark.parametrize("contents", [b"\xff\xfe", (HEAD + "\u00e9\n").encode(), b"\x00"])
@pytest.mark.parametrize("fresh", [False, True])
def test_a_record_that_is_no_plain_text_is_refused_by_name(gate, contents, fresh):
    if fresh:
        assert gate.install("--uninstall").returncode == 0
    (gate.bin / "gws.ateles-installed").write_bytes(contents)
    before = _state(gate.bin)
    for args in ([], ["--uninstall"]):
        result = gate.install(*args)
        assert result.returncode == 1 and "gws.ateles-installed" in result.stderr and "Nothing was changed" in result.stderr
        assert "Traceback" not in result.stderr
    assert _state(gate.bin) == before
