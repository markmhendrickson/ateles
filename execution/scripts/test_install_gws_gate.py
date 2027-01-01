"""Tests of the installer of the launcher in front of gws. The real gws can neither be found nor started from here."""
import importlib.util
import json
import os
import re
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
PART = ".gws-gate-part"
MODES = ([], ["--uninstall"], ["--check"])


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


def follow(setup, error, tmp_path):
    """Do exactly what the message says; a step that cannot be done fails here.

    npm is played as the real one behaves: it replaces gws only while its package is there.
    """
    away = re.findall(r"Move (\S+(?: and \S+)*) away", error)
    assert len(away) < 2 and re.search("run this script again|next run|without --check|`gws --version`", error), error
    folder = tmp_path / "moved away"
    folder.mkdir(exist_ok=True)
    for name in away[0].split(" and ") if away else []:
        (setup.bin / name).rename(folder / f"{len(list(folder.iterdir()))}")
    if f"{PART} is" in error:
        assert "delete it" in error
        (setup.bin / PART).unlink()
    if "nstall gws again with `npm install -g @googleworkspace/cli`" in error:
        gws = setup.bin / "gws"
        if setup.real.exists() and gws.is_symlink():
            gws.unlink()
        gws.symlink_to(setup.real)
        setup.program(setup.real, FAKE)
        setup.manifest()


def ends_well(setup, error, tmp_path, mode="install", messages=1):
    """What the message asks for, done once, leads to a launcher that works or to the original gws alone."""
    assert "  " not in error and "Move away" not in error, "a name is missing in the message"
    for _ in range(messages):
        follow(setup, error, tmp_path)
        result = setup.install(*(["--uninstall"] if mode == "uninstall" else []))
        error = result.stderr
        if not result.returncode or "is not installed" in error:
            break
    if mode == "uninstall":
        assert result.returncode == 0 or "is not installed" in result.stderr, result.stderr
        assert setup.names() == {"gws"} and (setup.bin / "gws").resolve() == setup.real.resolve()
    else:
        assert result.returncode == 0 and setup.install("--check").returncode == 0, result.stderr
        assert setup.names() == FILES
    assert setup.call(["drive"]).stdout == "fake-output\n"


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
    for path in ("lib/gmail_calls.py", "lib/gmail_approval.py", "lib/gmail_call_check.py", "execution/scripts/gws_gate.py",
                 "execution/scripts/gws_gate_files.py", "execution/scripts/install_gws_gate.py"):
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, folder / path)
        if Path(path).name == change:
            with (folder / path).open("a") as stream:
                stream.write(text)
    return folder / "execution/scripts/install_gws_gate.py"


def test_installer_never_searches_for_gws(plain, tmp_path):
    """The decoy is on PATH here; the fixture sees whether it was touched."""
    outside = {**plain.env, "PATH": plain.outside}
    for args in ([], ["--check"], ["--uninstall"], ["--dir", plain.bin.name], ["--dir", str(tmp_path / "home")], ["--dir", str(tmp_path / "none")],
                 ["--dir", str(plain.bin / "gws")]):
        result = subprocess.run([sys.executable, str(INSTALLER), *args], env=outside, cwd=tmp_path, capture_output=True, text=True)
        assert result.returncode != 0
        assert re.search("required: --dir|is not the full path of a folder. Give the folder where npm|holds no gws.*give that one with --dir", result.stderr)
        assert "delete" not in result.stderr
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

    monkeypatch.setattr(installer, "_problem", lambda *_args: _theirs(plain, PART) or "it does not work")
    monkeypatch.setattr(installer.os, "replace", failing_replace)
    monkeypatch.setattr(installer.Path, "unlink", failing_unlink)
    assert installer.run() == 1
    monkeypatch.undo()
    error = capsys.readouterr().err
    assert "was not installed: it does not work" in error
    _says_what_is_unknown(error, stop)
    assert f"{PART} is left behind: delete it" in error
    (plain.bin / PART).unlink()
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


def _becomes(setup, state):
    if state == "gws missing":
        (setup.bin / "gws").unlink()
    elif state == "gws silent":
        setup.program(setup.real, "#!/bin/sh\nexit 1\n")
    elif state == "package gone":
        (setup.package / "package.json").unlink()
        setup.real.unlink()


NOT, NO_GWS, SILENT, BACK = "The launcher is not installed at", "holds no gws", "does not answer to --version", "The original gws is back"
NOT_NPM, LOST = "is not the gws program that npm installs", "is missing or cannot be read"
SAID = {  # before, state: what the installation, --uninstall and --check say; None is exit code 0
    (False, "fine"): (None, NOT, NOT),
    (False, "gws missing"): (NO_GWS, NO_GWS, NO_GWS),
    (False, "gws silent"): (SILENT, NOT, NOT),
    (False, "package gone"): (NOT_NPM, NOT_NPM, NOT_NPM),
    (True, "fine"): (None, None, None),
    (True, "gws missing"): (NO_GWS, NO_GWS, NO_GWS),
    (True, "gws silent"): (SILENT, f"{BACK} but {SILENT}", SILENT),
    (True, "package gone"): (LOST, LOST, LOST),
}


@pytest.mark.parametrize("part", [False, True], ids=["", "part left"])
@pytest.mark.parametrize("mode", [0, 1, 2], ids=["install", "uninstall", "check"])
@pytest.mark.parametrize("installed, state", SAID)
def test_every_mode_in_every_state_says_what_to_do_next(plain, tmp_path, installed, state, mode, part):
    """Exit code, message, what is left in the folder, and that the steps of the message work."""
    if installed:
        assert plain.install().returncode == 0
    _becomes(plain, state)
    if part:
        (plain.bin / PART).write_text("half")
    before, expected = _state(plain.bin), SAID[installed, state][mode]
    result = plain.install(*MODES[mode])
    uninstalled = not part and mode == 1 and installed and state in ("fine", "gws silent")
    if part:
        assert result.returncode == 1 and f"{PART} is in the way" in result.stderr and "Nothing was changed" in result.stderr
    else:
        assert result.returncode == (1 if expected else 0) and (expected or "") in result.stderr
        assert uninstalled or not expected or "Nothing was changed" in result.stderr
    if uninstalled:
        assert plain.names() == {"gws"} and "No launcher guards Gmail calls now" in result.stdout + result.stderr
    elif result.returncode:
        assert _state(plain.bin) == before
    if (mode, expected) == (1, NOT):  # nothing to take out, so nothing to do but to delete the part
        if part:
            follow(plain, result.stderr, tmp_path)
            assert NOT in plain.install("--uninstall").stderr
        assert plain.names() == {"gws"}
    elif result.returncode:
        ends_well(plain, result.stderr, tmp_path, "uninstall" if mode == 1 else "install", messages=3 if part or expected == NOT else 1)


@pytest.mark.parametrize("extra", [None, PART, "gmail_calls.py"])
@pytest.mark.parametrize("state", ["fine", "gws silent", "package gone"])
@pytest.mark.parametrize("update", [False, True])
def test_a_failed_installation_names_steps_that_work_in_the_state_it_leaves(plain, installer, tmp_path, monkeypatch, capsys, update, state, extra):
    """gws, its package or another file changed while the launcher was tried."""
    if update:
        assert plain.install().returncode == 0
        _newer(installer, monkeypatch, tmp_path)
    monkeypatch.setattr(installer, "_problem", lambda *_args: _becomes(plain, state) or (extra and _theirs(plain, extra)) or "it does not work")
    assert installer.run() == 1
    monkeypatch.undo()
    error = capsys.readouterr().err
    assert f"was not installed: it does not work. {BACK} {'and works' if state == 'fine' else 'but ' + SILENT}. No launcher guards" in error
    assert plain.names() == {"gws", *([extra] if extra else [])} and (not extra or extra in error)
    assert state == "fine" or "--check says whether the launcher is in place" in error
    ends_well(plain, error, tmp_path)


@pytest.mark.parametrize("mode", ["install", "uninstall"])
@pytest.mark.parametrize("names", [[name] for name in FILES] + [["gws", "gws.ateles-original"]], ids=" ".join)
def test_a_file_that_vanished_in_the_meantime_is_no_dead_end(gate, installer, tmp_path, monkeypatch, capsys, names, mode):
    """What is gone cannot be moved away, so no message asks for that."""
    put_back = installer._put_back
    monkeypatch.setattr(installer, "_problem", lambda *_args: "it does not work")
    monkeypatch.setattr(installer, "_put_back", lambda *where: [(gate.bin / name).unlink() for name in names] and put_back(*where))
    code = installer.run(*(["--uninstall"] if mode == "uninstall" else []))
    monkeypatch.undo()
    said, lost = capsys.readouterr().err, "gws.ateles-original" in names
    assert code == (1 if lost or mode == "install" else 0)
    assert ("gws.ateles-original was changed or removed" in said and "It is unknown whether a launcher" in said) == lost
    if code:
        ends_well(gate, said, tmp_path, mode)


@pytest.mark.parametrize("installed", [False, True])
def test_gws_that_does_not_run_is_left_alone(plain, tmp_path, installed):
    if installed:
        assert plain.install().returncode == 0
    plain.program(plain.real, "#!/bin/sh\nexit 1\n")
    before = _state(plain.bin)
    result = plain.install()
    assert result.returncode == 1 and "does not answer to --version" in result.stderr
    assert _state(plain.bin) == before
    ends_well(plain, result.stderr, tmp_path)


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
    assert check.returncode == 1 and "npm update" in check.stderr and "run this script without --check" in check.stderr
    assert gate.install().returncode == 0
    assert gate.install("--check").returncode == 0
    refused(gate.call(), "needs its own approval")


@pytest.mark.parametrize("args", [(), ("--check",), ("--uninstall",)])
@pytest.mark.parametrize("package", ["there", "gone"])
def test_launcher_without_its_original_is_reported_and_left_alone(gate, tmp_path, args, package):
    if package == "there":
        (gate.bin / "gws.ateles-original").unlink()
    else:
        (gate.package / "package.json").unlink()
        gate.real.unlink()  # the kept original now leads nowhere
    before = _state(gate.bin)
    result = gate.install(*args)
    assert result.returncode == 1 and "is missing or cannot be read" in result.stderr
    assert _state(gate.bin) == before
    ends_well(gate, result.stderr, tmp_path, "uninstall" if "--uninstall" in args else "install")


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
    ends_well(plain, result.stderr, tmp_path)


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
            assert name in result.stderr and "not as this script wrote them" in result.stderr
        assert _state(plain.bin) == before
    assert plain.started(version=True) == []
    for _ in range(2):  # theirs, and the original that this test put there
        follow(plain, result.stderr, tmp_path)
        result = plain.install()
        if not result.returncode:
            break
    assert plain.names() == FILES and plain.install("--check").returncode == 0


@pytest.mark.parametrize("mode", ["install", "uninstall"])
@pytest.mark.parametrize("name, npm_update", [("gws", False)] + [(name, update) for name in OURS for update in (False, True)])
def test_file_changed_after_the_installation_is_never_touched(gate, tmp_path, name, npm_update, mode):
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
    for args in MODES:
        result = gate.install(*args)
        assert result.returncode == 1 and "Nothing was changed" in result.stderr
        assert name in result.stderr
    assert _state(gate.bin) == before
    ends_well(gate, result.stderr, tmp_path, mode)


def _refused_by_name(setup, name):
    """Every mode stops, names this file and changes nothing."""
    before = _state(setup.bin)
    for args in MODES:
        result = setup.install(*args)
        assert result.returncode == 1 and name in result.stderr and "Nothing was changed" in result.stderr, args
        assert "Traceback" not in result.stderr and not result.stdout
    assert _state(setup.bin) == before


@pytest.mark.parametrize("damage", [lambda _: b"", lambda whole: whole[:-9], lambda whole: whole + b"theirs\n", lambda _: b"\xff\xfe"])
@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize("mode", ["install", "uninstall"])
def test_a_damaged_record_is_refused_by_name(gate, tmp_path, damage, fresh, mode):
    """Also where no other file of ours is there. What counts as damaged is tested with gws_gate_files.py."""
    record = gate.bin / "gws.ateles-installed"
    whole = record.read_bytes()
    if fresh:
        assert gate.install("--uninstall").returncode == 0
    record.write_bytes(damage(whole))
    _refused_by_name(gate, record.name)
    ends_well(gate, gate.install().stderr, tmp_path, mode)


def test_a_damaged_record_that_alone_was_moved_away_is_no_dead_end(gate, tmp_path):
    """The rest is then nobody's any more, and the next message names all of it."""
    (gate.bin / "gws.ateles-installed").unlink()
    _refused_by_name(gate, "gws.ateles-original and gmail_calls.py and gmail_approval.py and gmail_call_check.py")
    ends_well(gate, gate.install().stderr, tmp_path)


@pytest.mark.parametrize("fresh", [False, True])
def test_unreadable_installed_record_fails_closed(gate, installer, tmp_path, monkeypatch, capsys, fresh):
    if fresh:  # an npm update has replaced the launcher
        (gate.bin / "gws").unlink()
        (gate.bin / "gws").symlink_to(gate.real)
    before, real = _state(gate.bin), Path.read_bytes

    def unreadable(path):
        if path.name == "gws.ateles-installed":
            raise PermissionError("no")
        return real(path)

    monkeypatch.setattr(installer.Path, "read_bytes", unreadable)
    codes = [(installer.run(*args), capsys.readouterr().err) for args in MODES]
    monkeypatch.undo()
    for code, error in codes:
        assert code == 1 and "gws.ateles-installed" in error and "cannot be read" in error and "Nothing was changed" in error
    assert _state(gate.bin) == before
    ends_well(gate, codes[0][1], tmp_path)


@pytest.mark.parametrize("error", [PermissionError, OSError])
@pytest.mark.parametrize("name", ["gws", PART, *OURS])
@pytest.mark.parametrize("installed", [False, True])
def test_a_path_that_cannot_be_looked_at_is_not_taken_for_a_free_one(plain, installer, monkeypatch, capsys, installed, name, error):
    """Nobody knows whether something of someone else stands there, so every run stops and names it."""
    if installed:
        assert installer.run() == 0
    before, look = _state(plain.bin), os.lstat

    def lstat(path, *args, **kwargs):
        if Path(path) == plain.bin / name:
            raise error("no")
        return look(path, *args, **kwargs)

    for args in MODES:
        with monkeypatch.context() as patch:
            patch.setattr(os, "lstat", lstat)
            capsys.readouterr()
            assert installer.run(*args) == 1
        said = capsys.readouterr().err
        assert name in said and "Nothing was changed." in said and NO_GWS not in said
        assert name != PART or ("Repair the access" in said and "delete" not in said), "what cannot be seen cannot be deleted"
        assert _state(plain.bin) == before


@pytest.mark.parametrize("kind", ["file", "dead link", "npm link", "folder"])
@pytest.mark.parametrize("installed", [False, True])
def test_a_file_that_a_stopped_run_left_stops_every_run_until_it_is_deleted(plain, tmp_path, installed, kind):
    if installed:
        assert plain.install().returncode == 0
    left = plain.bin / PART
    _put(left, kind, tmp_path)
    _refused_by_name(plain, PART)
    left.rmdir() if kind == "folder" else left.unlink()
    assert plain.install().returncode == 0 and plain.install("--check").returncode == 0


def test_a_failed_write_that_cannot_be_cleaned_up_says_what_is_left(plain, installer, monkeypatch, capsys):
    unlink = Path.unlink

    def failing_unlink(path, **kwargs):
        if path.name == PART:
            raise OSError("no")
        unlink(path, **kwargs)

    monkeypatch.setattr(installer.Path, "unlink", failing_unlink)
    monkeypatch.setattr(installer.os, "chmod", lambda *_args: failing_unlink(Path(PART)))
    assert installer.run() == 1
    monkeypatch.undo()
    error = capsys.readouterr().err
    assert "is back and works" in error and f"{PART} is left behind: delete it" in error
    assert plain.names() == {"gws", PART}


THEIRS = "#!/bin/sh\necho theirs\n"


def _theirs(setup, name):
    """Something else puts its own file there, while the installer runs."""
    path = setup.bin / name
    path.unlink(missing_ok=True)
    setup.program(path, THEIRS)


def _left_alone(setup, name, error, tmp_path, mode="install"):
    assert (setup.bin / name).read_text() == THEIRS, "their file is as they wrote it"
    assert re.search(rf"{re.escape(name)}( and \S+)* (was )?changed", error), error
    unknown = name in ("gws", "gws.ateles-original")
    assert ("It is unknown whether a launcher guards Gmail calls now" in error) >= (name == "gws"), error
    assert unknown or "The original gws is back" in error
    ends_well(setup, error, tmp_path, mode)


@pytest.mark.parametrize("update", [False, True])
@pytest.mark.parametrize("name", ["gws", *OURS])
def test_the_way_back_leaves_what_someone_else_wrote_in_the_meantime(plain, installer, tmp_path, monkeypatch, capsys, name, update):
    """After the launcher got there and before the way back."""
    if update:
        assert plain.install().returncode == 0
        _newer(installer, monkeypatch, tmp_path)
    monkeypatch.setattr(installer, "_problem", lambda *_args: _theirs(plain, name) or "it does not work")
    assert installer.run() == 1
    monkeypatch.undo()
    said = capsys.readouterr()
    assert not said.out and "was not installed: it does not work" in said.err
    _left_alone(plain, name, said.err, tmp_path)


@pytest.mark.parametrize("update", [False, True])
@pytest.mark.parametrize("name", ["gws", *OURS])
def test_an_installation_writes_over_nothing_that_came_in_the_meantime(plain, installer, tmp_path, monkeypatch, capsys, name, update):
    """After the check at the start, while gws is asked for its version, and before the first write."""
    if update:
        assert plain.install().returncode == 0
        _newer(installer, monkeypatch, tmp_path)
    if update and name == "gws.ateles-original":
        return  # an update does not write the original again; the way back is tested above
    monkeypatch.setattr(installer, "_version", lambda _program: _theirs(plain, name) or b"gws 1.2.3\n")
    assert installer.run() == 1
    monkeypatch.undo()
    said = capsys.readouterr()
    assert not said.out and "the installation stopped (ChangedMeanwhile" in said.err
    _left_alone(plain, name, said.err, tmp_path)


@pytest.mark.parametrize("name", ["gws", "gmail_calls.py"])
def test_a_launcher_that_was_replaced_while_it_was_tried_does_not_count_as_installed(plain, installer, tmp_path, monkeypatch, capsys, name):
    """Whatever stands there now may give the same answer."""
    tried = []

    def version(program):
        tried.append(program)
        if len(tried) == 2:
            _theirs(plain, name)
        return b"gws 1.2.3\n"

    monkeypatch.setattr(installer, "_version", version)
    assert installer.run() == 1
    monkeypatch.undo()
    said = capsys.readouterr()
    assert not said.out and f"{name} changed while the launcher was tried" in said.err
    _left_alone(plain, name, said.err, tmp_path)


@pytest.mark.parametrize("name", ["gws", *OURS])
def test_uninstall_leaves_what_someone_else_wrote_in_the_meantime(gate, installer, tmp_path, monkeypatch, capsys, name):
    put_back = installer._put_back
    monkeypatch.setattr(installer, "_put_back", lambda *where: _theirs(gate, name) or put_back(*where))
    assert installer.run("--uninstall") == 1
    monkeypatch.undo()
    said = capsys.readouterr()
    assert not said.out
    _left_alone(gate, name, said.err, tmp_path, "uninstall")


def test_uninstall_is_not_finished_while_another_run_left_a_part_in_the_meantime(gate, installer, monkeypatch, capsys):
    put_back = installer._put_back
    monkeypatch.setattr(installer, "_put_back", lambda *where: _theirs(gate, PART) or put_back(*where))
    assert installer.run("--uninstall") == 1
    monkeypatch.undo()
    said = capsys.readouterr()
    assert not said.out and "is back and works" in said.err and f"{PART} is left behind: delete it" in said.err
    assert gate.names() == {"gws", PART}


@pytest.mark.parametrize("name", [name for name in OURS if name != "gws.ateles-original"])
def test_uninstall_names_every_file_to_move_if_the_original_does_not_work_either(gate, installer, tmp_path, monkeypatch, capsys, name):
    put_back = installer._put_back

    def back(*where):
        _theirs(gate, name)
        monkeypatch.setattr(installer, "_version", lambda _program: None)
        return put_back(*where)

    monkeypatch.setattr(installer, "_put_back", back)
    assert installer.run("--uninstall") == 1
    monkeypatch.undo()
    said = capsys.readouterr()
    assert not said.out and f"{name} changed while this script ran" in said.err and f"Move {name} and gws away" in said.err
    assert "Then `gws --version` says whether it works" in said.err and "run this script again" not in said.err, "there is no launcher to come back to"
    _left_alone(gate, name, said.err, tmp_path, "uninstall")


def test_an_npm_update_in_the_meantime_is_left_in_place(plain, installer, monkeypatch, capsys):
    def npm(*_args):
        (plain.bin / "gws").unlink()
        (plain.bin / "gws").symlink_to(f"{plain.package}/../cli/run-gws.js")
        return "it does not work"

    monkeypatch.setattr(installer, "_problem", npm)
    assert installer.run() == 1
    assert "is back and works" in capsys.readouterr().err
    assert plain.names() == {"gws"} and os.readlink(plain.bin / "gws").endswith("/../cli/run-gws.js")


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
def test_killed_installation_can_be_run_again_or_removed(plain, installer, tmp_path, monkeypatch, capsys, update, again):
    """A kill gives no chance to clean up. A half written file is named by every run; once it is deleted, all else is known as ours."""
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
        if PART in before:
            left += 1
            for args in MODES:
                capsys.readouterr()
                assert installer.run(*args) == 1 and PART in capsys.readouterr().err
            assert _state(plain.bin) == before
            (plain.bin / PART).unlink()
            before.pop(PART)
        assert installer.run(*again) == (1 if again and before == npm else 0), (step, before.keys())
        assert plain.names() == ({"gws"} if again else FILES)
        if not again:
            assert installer.run("--check") == 0 and installer.run("--uninstall") == 0
        assert _state(plain.bin) == npm
    assert left == sum(name in ("fdopen", "chmod", "replace") for name in _steps(update))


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
    assert not update or "not complete" in plain.install("--check", installer=installer).stderr, "to run it without --check would not help"
    if update:
        if name != "gws_gate.py":
            (plain.bin / name).unlink()  # nothing to compare: missing here and there
        assert plain.install("--check", installer=installer).returncode == 1
        assert plain.install(installer=installer).returncode == 1
        assert plain.install("--uninstall", installer=installer).returncode == 0 and plain.names() == {"gws"}
