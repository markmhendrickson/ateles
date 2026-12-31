"""Tests of the installer of the launcher in front of gws. The real gws can neither be found nor started from here."""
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
    for _ in range(2):  # a second run changes nothing
        assert plain.install().returncode == 0
        assert plain.install("--check").returncode == 0
        assert plain.names() == FILES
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
def test_launcher_that_is_not_executable_is_taken_out_again(plain, installer, monkeypatch, capsys, update):
    if update:
        assert plain.install().returncode == 0
    monkeypatch.setattr(installer.os, "chmod", lambda *_args: None)
    code = installer.run()
    monkeypatch.undo()
    error = capsys.readouterr().err
    assert "not executable" in error
    _original_is_back(plain, code, error)


@pytest.mark.parametrize("stop", [OSError("disk full"), KeyboardInterrupt()], ids=["error", "interrupt"])
@pytest.mark.parametrize("update, step", [*((False, step) for step in range(5)), *((True, step) for step in range(4))])
def test_installation_that_stops_half_way_leaves_the_original(plain, installer, monkeypatch, capsys, update, step, stop):
    if update:
        assert plain.install().returncode == 0
    copy, done = installer._copy_atomic, []

    def copy_until(source, destination):
        if len(done) == step:
            raise stop
        done.append(destination)
        copy(source, destination)

    monkeypatch.setattr(installer, "_copy_atomic", copy_until)
    _original_is_back(plain, installer.run(), capsys.readouterr().err)
    assert len(done) == step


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


@pytest.mark.parametrize("step", range(5))
def test_uninstall_that_stops_half_way_can_be_run_again(gate, installer, monkeypatch, step):
    """One replacement and four deletions, stopped before each."""
    done = []

    def stopping(real):
        def run(*args, **kwargs):
            if len(done) == step:
                raise KeyboardInterrupt
            done.append(args)
            return real(*args, **kwargs)
        return run

    monkeypatch.setattr(installer.os, "replace", stopping(os.replace))
    monkeypatch.setattr(installer.Path, "unlink", stopping(Path.unlink))
    with pytest.raises(KeyboardInterrupt):
        installer.run("--uninstall")
    monkeypatch.undo()
    assert gate.call(["drive"]).returncode == 0, "gws works at every point"
    assert gate.install("--uninstall").returncode == 0
    assert gate.names() == {"gws"} and (gate.bin / "gws").resolve() == gate.real.resolve()
    assert gate.install().returncode == 0 and gate.install("--check").returncode == 0


@pytest.mark.parametrize("update", [False, True])
def test_killed_installation_can_be_run_again_or_removed(plain, installer, tmp_path, monkeypatch, update):
    """A kill gives no chance to put anything back: whatever is there must be known as ours."""
    for again in ([], ["--uninstall"]):
        for step in range(6 - update):
            if update:
                assert plain.install().returncode == 0
            writes, done = (installer._write_record, installer._copy_atomic), []

            def stopping(real):
                def run(*args):
                    if len(done) == step:
                        raise SystemExit("killed")
                    done.append(args)
                    real(*args)
                return run

            newer = _checkout(tmp_path / f"newer{len(again)}{step}", "gws_gate.py", "# newer\n")
            with monkeypatch.context() as patch, pytest.raises(SystemExit):
                patch.setattr(installer, "SOURCE", newer.with_name("gws_gate.py"))
                patch.setattr(installer, "_write_record", stopping(writes[0]))
                patch.setattr(installer, "_copy_atomic", stopping(writes[1]))
                installer.run()
            assert plain.call(["drive"]).returncode == 0
            result = plain.install(*again)
            assert result.returncode == 0 or (again and plain.names() == {"gws"})
            assert plain.names() == ({"gws"} if again else FILES)
            if not again:
                assert plain.install("--uninstall").returncode == 0
