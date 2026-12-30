"""Tests of the launcher in front of gws and of its installer. The real gws can neither be found nor started from here."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "lib"))
import gmail_approval  # noqa: E402

INSTALLER = ROOT / "execution/scripts/install_gws_gate.py"
SEND = ["gmail", "users", "messages", "send"]
OURS = ["gmail_calls.py", "gmail_approval.py", "gws.ateles-original", "gws.ateles-installed"]
FILES = {"gws", *OURS}
FAKE = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_RECORD"], "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["--version"]:
    sys.exit(print("gws 1.2.3"))
print("fake-output")
if "--return-seven" in sys.argv:
    print(sys.stdin.read(), end="")
    sys.exit(7)
"""


class Setup:
    """A home and folders of their own. Nothing of the outer environment comes in, and PATH names only these folders.

    So nothing here can find the gws of this computer. An earlier version kept
    the outer PATH behind its own folder. A launcher that could not be started
    was then skipped by the search along PATH, and the next gws was the real one.
    """

    def __init__(self, tmp_path):
        self.package = tmp_path / "node_modules/@googleworkspace/cli"  # the layout of npm
        self.real = self.package / "run-gws.js"
        self.bin = tmp_path / "bin"
        self.decoy = tmp_path / "decoy"  # stands for the real gws: on the PATH of the test process, never on ours
        tools = tmp_path / "tools"
        for folder in (self.real.parent, self.bin, self.decoy, tools, tmp_path / "home"):
            folder.mkdir(parents=True)
        self.program(self.real, FAKE)
        self.manifest()
        (self.bin / "gws").symlink_to(self.real)
        self.program(tools / "python3", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        self.program(self.decoy / "gws", f"#!/bin/sh\n: node\ntouch '{self.decoy}/started'\n")
        self.outside = f"{self.decoy}{os.pathsep}{tools}"
        self.record = tmp_path / "record"
        self.env = {"HOME": str(tmp_path / "home"), "PATH": f"{self.bin}{os.pathsep}{tools}",
                    "FAKE_RECORD": str(self.record), "CLAUDE_CODE_SESSION_ID": "session-a"}

    @staticmethod
    def program(path, text):
        path.write_text(text)
        path.chmod(0o755)

    def manifest(self, name="@googleworkspace/cli", folder=None, **program):
        ((folder or self.package) / "package.json").write_text(json.dumps({"name": name, "bin": program or {"gws": "run-gws.js"}}))

    def names(self):
        return {path.name for path in self.bin.iterdir()}

    def install(self, *args, installer=INSTALLER):
        return subprocess.run([sys.executable, str(installer), "--dir", str(self.bin), *args],
                              env=self.env, capture_output=True, text=True)

    def call(self, args=SEND, input_text="", **settings):
        """Call gws; a setting of None is taken out."""
        merged = {key: value for key, value in {**self.env, **settings}.items() if value is not None}
        return subprocess.run([str(self.bin / "gws"), *args], env=merged, input=input_text, capture_output=True, text=True)

    def approved(self, args=SEND, **settings):
        return self.call(args, **{"ATELES_ALLOW_GMAIL_SEND": "1", **settings})

    def started(self, version=False):
        """The calls that reached gws; the installer's own --version only on request."""
        lines = self.record.read_text().splitlines() if self.record.exists() else []
        return [call for call in map(json.loads, lines) if version or call != ["--version"]]


@pytest.fixture
def plain(tmp_path, monkeypatch):
    setup = Setup(tmp_path)
    for name in ("HOME", "FAKE_RECORD"):
        monkeypatch.setenv(name, setup.env[name])
    monkeypatch.setenv("PATH", setup.outside)
    before = (setup.decoy / "gws").read_bytes()
    yield setup
    assert [path.name for path in setup.decoy.iterdir()] == ["gws"], "a test reached the gws outside its own folder"
    assert (setup.decoy / "gws").read_bytes() == before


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
    for path in ("lib/gmail_calls.py", "lib/gmail_approval.py", "execution/scripts/gws_gate.py", "execution/scripts/install_gws_gate.py"):
        (folder / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / path, folder / path)
        if Path(path).name == change:
            with (folder / path).open("a") as stream:
                stream.write(text)
    return folder / "execution/scripts/install_gws_gate.py"


def _refused(result, *words):
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.count("\n") == 1, "one line, no traceback"
    for word in (*words, "This call was not run. Calls before it in the same command or script may have been."):
        assert word in result.stderr


# The tests themselves


def test_no_other_gws_can_be_found_from_here(plain, tmp_path):
    folders = plain.env["PATH"].split(os.pathsep)
    assert all(tmp_path in Path(folder).parents for folder in (*folders, plain.env["HOME"]))
    assert shutil.which("gws", path=plain.env["PATH"]) == str(plain.bin / "gws")
    (plain.bin / "gws").unlink()
    assert shutil.which("gws", path=plain.env["PATH"]) is None


# The launcher


@pytest.mark.parametrize("service", [["drive", "files"], ["gmail", "users", "messages"]])
def test_other_calls_and_gmail_reads_reach_gws_as_they_are(gate, service):
    args = [*service, "list", "--query", "a b", "--return-seven"]
    result = gate.call(args, input_text="same input\n")
    assert (result.returncode, result.stdout, result.stderr) == (7, "fake-output\nsame input\n", "")
    assert gate.started() == [args]


@pytest.mark.parametrize("args", [
    ["gmail", "users", "messages", "list", "--page-all"], ["gmail", "+read", "--id", "1"], ["gmail", "+send", "--dry-run"],
    ["gmail", "users", "drafts", "create", "--body", "+send"], [*SEND, "--help"], []])
def test_reads_drafts_and_previews_need_no_approval(gate, args):
    assert gate.call(args).returncode == 0
    assert gate.started() == [args]


@pytest.mark.parametrize("args, name", [
    (SEND, "messages send"), (["gmail:v1", *SEND[1:]], "messages send"),
    (["gmail", "users", "drafts", "update"], "drafts update"), (["gmail", "users", "drafts", "delete", "--format", "json"], "drafts delete"),
    ([*SEND, "--body", "--dry-run"], "messages send"), (["gmail", "+reply", "--body", "x"], "gmail helper send")])
def test_guarded_call_without_approval_says_what_to_do(gate, args, name):
    _refused(gate.call(args), f"({name})", "Show the operator", "ATELES_ALLOW_GMAIL_SEND=1 in front of it")
    assert gate.started() == []


@pytest.mark.parametrize("value", ["", "0", "true", "1 "])
def test_only_the_exact_value_counts_as_approved(gate, value):
    gmail_approval.open_approval("session-a", "command", ["messages send"])
    _refused(gate.call(ATELES_ALLOW_GMAIL_SEND=value), "needs its own approval")
    assert gate.approved().returncode == 0


def test_one_approval_gives_one_call(gate):
    _refused(gate.approved(), "No open approval covers")
    gmail_approval.open_approval("session-a", "command", ["messages send"])
    _refused(gate.approved(CLAUDE_CODE_SESSION_ID="session-b"), "No open approval covers")
    _refused(gate.approved(["gmail", "users", "drafts", "delete"]), "No open approval covers", "(drafts delete)")
    assert gate.approved().returncode == 0
    _refused(gate.approved(), "No open approval covers", "one call of the kind", "ten minutes")
    assert gate.started() == [SEND]


def test_a_script_gets_one_call_and_the_message_does_not_deny_the_first(gate, tmp_path):
    script = tmp_path / "two_calls.py"
    script.write_text(f"import subprocess\nfor _ in range(2): subprocess.run(['gws', *{SEND}])\n")
    gmail_approval.open_approval("session-a", "command", [gmail_approval.ANY_ACTION])
    result = subprocess.run([sys.executable, str(script)], env={**gate.env, "ATELES_ALLOW_GMAIL_SEND": "1"}, check=True, capture_output=True, text=True)
    assert gate.started() == [SEND] and result.stdout == "fake-output\n"
    assert result.stderr.count("\n") == 1 and "This call was not run. Calls before it in the same command or script may have been." in result.stderr
    assert "Nothing" not in result.stderr


def test_session_of_the_other_harness(gate):
    gmail_approval.open_approval("session-c", "command", ["messages send"])
    _refused(gate.approved(CODEX_THREAD_ID="session-c"), "No open approval covers")
    assert gate.approved(CODEX_THREAD_ID="session-c", CLAUDE_CODE_SESSION_ID="").returncode == 0


def test_call_outside_a_session_is_refused(gate):
    _refused(gate.approved(CLAUDE_CODE_SESSION_ID=None), "has no session", "Claude or Codex session")


def test_damaged_record_is_refused(gate):
    gmail_approval.open_approval("session-a", "command", ["messages send"]).write_text("{")
    _refused(gate.approved(), "damaged", "Wait ten minutes")
    assert gate.call(["drive", "files", "list"]).returncode == 0


def test_approval_folder_that_cannot_be_used_is_refused(gate):
    gmail_approval.open_approval("session-a", "command", ["messages send"])
    lock = gmail_approval.state_dir() / "lock"
    lock.unlink()
    lock.mkdir()
    _refused(gate.approved(), "cannot be used", "gmail-gate")
    assert gate.call(["drive", "files", "list"]).returncode == 0


@pytest.mark.parametrize("damage", ["missing", "broken"])
def test_without_the_list_of_calls_every_gmail_call_stops(gate, damage):
    module = gate.bin / "gmail_calls.py"
    module.unlink() if damage == "missing" else module.write_text("(")
    for args in (SEND, ["gmail:v1", "users", "messages", "list"]):
        _refused(gate.approved(args), "stops every Gmail call", f"install_gws_gate.py --dir {gate.bin.resolve()} again")
    assert gate.call(["drive", "files", "list"]).returncode == 0
    assert gate.started() == [["drive", "files", "list"]]


@pytest.mark.parametrize("text", [None, "(", "raise OSError('x')\n", "use = 1\n"], ids=["missing", "syntax", "error", "empty"])
def test_missing_or_broken_approval_module_says_reinstall(gate, text):
    module = gate.bin / "gmail_approval.py"
    module.unlink() if text is None else module.write_text(text)
    _refused(gate.approved(), "cannot load its approval record", f"install_gws_gate.py --dir {gate.bin.resolve()} again")
    assert gate.started() == []
    assert gate.call(["gmail", "users", "messages", "list"]).returncode == 0


def test_missing_gws_is_reported_and_keeps_the_approval(gate):
    gmail_approval.open_approval("session-a", "command", ["messages send"])
    original = gate.bin / "gws.ateles-original"
    original.rename(gate.bin / "aside")
    for result in (gate.approved(), gate.call(), gate.approved(CLAUDE_CODE_SESSION_ID=None), gate.call(["drive"])):
        assert result.returncode == 127 and result.stderr.count("\n") == 1
        assert "Install gws again with npm" in result.stderr
    (gate.bin / "aside").rename(original)
    assert gate.approved().returncode == 0


def test_gws_that_cannot_be_started_is_reported_without_a_traceback(gate):
    gate.program(gate.real, "#!/nowhere/node\n")
    result = gate.call(["drive"])
    assert result.returncode == 127 and result.stderr.count("\n") == 1
    assert "cannot be started" in result.stderr and "Install gws again with npm" in result.stderr


# The installer


def test_installer_never_searches_for_gws(plain, tmp_path):
    """The decoy is on PATH here; the fixture sees whether it was touched."""
    outside = {**plain.env, "PATH": plain.outside}
    for args in ([], ["--check"], ["--uninstall"], ["--dir", "bin"], ["--dir", str(tmp_path / "home")], ["--dir", str(tmp_path / "none")]):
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


@pytest.mark.parametrize("name", ["gws_gate.py", "gmail_calls.py", "gmail_approval.py"])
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
@pytest.mark.parametrize("update, step", [(False, 0), (False, 1), (False, 2), (False, 3), (True, 0), (True, 1), (True, 2)])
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
    _refused(gate.call(), "needs its own approval")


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


@pytest.mark.parametrize("step", range(4))
def test_uninstall_that_stops_half_way_can_be_run_again(gate, installer, monkeypatch, step):
    """One replacement and three deletions, stopped before each."""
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
        for step in range(5 - update):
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
