"""The check looks at a stand-in for npm's folder. It never changes that folder and never starts the program in it."""
import itertools
import os
import shlex
import stat
import subprocess
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import check_gws_gate as check  # noqa: E402
import gws_gate_files as files  # noqa: E402

# It leaves a mark when it is started, also by the launcher. No test may end with that mark.
PROGRAM = f"#!{sys.executable}\nfrom pathlib import Path\nPath(__file__).resolve().with_name('started').touch()\nprint('gws 1.2.3')\n"


class StandIn:
    def __init__(self, base):
        self.base = base
        self.bin = base / "npm bin"
        self.bin.mkdir()
        self.bin.chmod(0o755)  # whatever the umask is
        self.package = base / "npm lib/node_modules/@googleworkspace/cli"
        self.program = self.package / "run.py"
        self.moved = 0
        self.home = base / "home"
        self.home.mkdir()
        self.tools = base / "tools"
        self.tools.mkdir()
        (self.tools / "python3").symlink_to(sys.executable)
        self.decoy = self.tools / "gws"
        self.decoy.write_text("never run")
        self.decoy.chmod(0o755)
        self.env = {"HOME": str(self.home), "PATH": str(self.tools), "PYTHONDONTWRITEBYTECODE": "1"}
        self.npm()

    def npm(self):
        """It installs a package that is not there. About a damaged one, or a foreign file or link in its way, nothing is assumed."""
        link = self.bin / "gws"
        if files.is_there(link) and not check._is_original(link) or self.package.exists() and check._program_of(self.package) is None:
            raise AssertionError("npm refuses")
        if files.is_there(link):
            link.unlink()
        for folder in (self.package.parents[1], self.package.parent, self.package):
            if not folder.exists():
                folder.mkdir(parents=True)
                folder.chmod(0o755)
        (self.package / "package.json").write_text('{"name":"@googleworkspace/cli","bin":{"gws":"run.py"}}')
        self.program.write_text(PROGRAM)
        self.program.chmod(0o755)
        link.symlink_to(self.program)

    def install(self):
        assert {item.kind for item in check.look(self.bin)} <= {"not installed", "copied file", "launcher version"}, "installer refuses"
        known = files.read_record(self.bin)
        for name in (check.ORIGINAL, *check.COPIES):
            path = self.bin / name
            if files.is_there(path):
                assert known is not None and files.fingerprint(files.contents(path)) in known, "installer refuses foreign file"
        (self.bin / "gws").unlink(missing_ok=True)
        (self.bin / check.ORIGINAL).unlink(missing_ok=True)
        (self.bin / check.ORIGINAL).symlink_to(self.program)
        for source in check.SOURCES:
            path = self.bin / ("gws" if source.endswith("gws_gate.py") else Path(source).name)
            path.write_bytes((check.ROOT / source).read_bytes())
            path.chmod(0o755)
        known = {files.fingerprint(files.contents(self.bin / name)) for name in ("gws", check.ORIGINAL, *check.COPIES)}
        files.write_record(self.bin, known)

    def run(self):
        return subprocess.run([sys.executable, str(HERE / "check_gws_gate.py"), "--dir", str(self.bin)],
                              env=self.env, capture_output=True, text=True)


@pytest.fixture
def stand(tmp_path, monkeypatch):
    setup = StandIn(tmp_path)
    for name, value in setup.env.items():
        monkeypatch.setenv(name, value)
    yield setup
    assert not list(setup.base.rglob("started"))


@pytest.mark.parametrize("name", ["gws", check.ORIGINAL])
def test_the_stand_in_shows_when_it_is_started(tmp_path, name):
    """By itself and through the launcher: without this, the mark that no test may leave would prove nothing."""
    setup = StandIn(tmp_path)
    setup.install()
    subprocess.run([str(setup.bin / name), "--version"], env=setup.env, capture_output=True)
    assert setup.program.with_name("started").exists()


def snapshot(folder):
    """Contents, modes and times of every path, including the directory."""
    paths = [folder, *sorted(folder.iterdir())]
    return [(path.name, os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None,
             stat.S_IMODE(path.lstat().st_mode), path.lstat().st_atime_ns,
             path.lstat().st_mtime_ns, path.lstat().st_ctime_ns)
            for path in paths]


def checked(stand):
    # Warm the read paths so a filesystem with relatime has already recorded first access.
    stand.run()
    before = snapshot(stand.bin)
    result = stand.run()
    assert snapshot(stand.bin) == before
    assert stand.decoy.read_text() == "never run"
    assert result.stdout == ""
    assert result.returncode == bool(result.stderr)
    assert result.stderr.count("\n") == len(check.look(stand.bin))
    return result


def test_installed_launcher_is_clean(stand):
    stand.install()
    result = checked(stand)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_npm_link_says_only_not_installed(stand):
    result = checked(stand)
    assert result.stderr == f"not installed: gws; not installed: run {check.INSTALLER}\n"


@pytest.mark.parametrize("folder", ["relative", "/no/such/folder"])
def test_folder_must_be_full_path_of_folder(folder):
    assert [(item.kind, item.step) for item in check.look(folder)] == [("folder", "give the folder where npm puts its commands")]


@pytest.mark.parametrize("source", check.SOURCES)
def test_each_unreadable_checkout_file_is_named(stand, monkeypatch, source):
    root = stand.base / "checkout"
    for path in check.SOURCES:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if path != source:
            target.write_bytes(b"copy")
    monkeypatch.setattr(check, "ROOT", root)
    problems = check.look(stand.bin)
    assert ("checkout", source, "use a complete checkout") in problems
    assert any(problem.kind == "not installed" for problem in problems)


def test_folder_mode_and_owner(stand, monkeypatch):
    stand.bin.chmod(0o777)
    assert any(item.step == f"chmod go-w {shlex.quote(str(stand.bin))}" for item in check.look(stand.bin))
    stand.bin.chmod(0o755)
    real = check._mode
    monkeypatch.setattr(check, "_mode", lambda path, follow=True: real(path, follow) if path != stand.bin else
                        os.stat_result((stat.S_IFDIR | 0o755, 0, 0, 0, os.getuid() + 1, 0, 0, 0, 0, 0)))
    assert any(item.kind == "folder owner" and "belongs to user" in item.step for item in check.look(stand.bin))


@pytest.mark.parametrize("kind", ["file", "link"])
def test_stopped_write_is_named(stand, kind):
    part = stand.bin / files.TEMPORARY_NAME
    part.write_bytes(b"part") if kind == "file" else part.symlink_to("gone")
    assert any(item.kind == "stopped write" and item.step == f"look at {part.name}, then delete it" for item in check.look(stand.bin))


def test_bad_record_and_missing_gws_are_both_named(stand):
    stand.install()
    (stand.bin / files.RECORD_NAME).write_text("bad")
    (stand.bin / "gws").unlink()
    result = checked(stand)
    assert "record: gws.ateles-installed" in result.stderr
    assert "npm installation: gws" in result.stderr
    assert result.returncode == 1


def test_a_record_that_is_a_link_is_damaged(stand):
    """Also if it leads to a true record: whoever may write there could change it."""
    stand.install()
    record, elsewhere = stand.bin / files.RECORD_NAME, stand.base / "record"
    elsewhere.write_bytes(record.read_bytes())
    record.unlink()
    record.symlink_to(elsewhere)
    result = checked(stand)
    assert f"record: {files.RECORD_NAME}; move away {files.RECORD_NAME}" in result.stderr
    follow_printed_steps(stand, result.stderr)
    assert elsewhere.exists() and [item.kind for item in check.look(stand.bin)] == ["not installed"]


def test_bad_record_names_the_kept_original_in_its_move(stand):
    stand.install()
    (stand.bin / "gws").unlink()
    (stand.bin / files.RECORD_NAME).write_text("bad")
    record = next(item for item in check.look(stand.bin) if item.kind == "record")
    assert check.ORIGINAL in record.step.split(";", 1)[0].split("move away ", 1)[1].split(", ")


def test_missing_record_cannot_prove_the_launcher_is_ours(stand):
    stand.install()
    (stand.bin / files.RECORD_NAME).unlink()
    result = checked(stand)
    assert "fingerprint: gws; use the move away step above" in result.stderr
    listed = ", ".join((*check.COPIES, check.ORIGINAL, "gws"))
    assert f"record: {files.RECORD_NAME}; move away {listed}; this record is missing, so" in result.stderr
    follow_printed_steps(stand, result.stderr)
    assert stand.run().stderr == f"not installed: gws; not installed: run {check.INSTALLER}\n"


def damage(path, how):
    """Take this file away or damage it. A link is pointed at another file."""
    link = path.is_symlink()
    if how == "missing":
        path.unlink()
    elif link:
        path.unlink()
        path.symlink_to("elsewhere")
    else:
        path.write_text(how)


# What is missing or damaged, and how the line begins that names it.
PARTS = [
    *((files.RECORD_NAME, how, f"record: {files.RECORD_NAME}; ") for how in ("missing", "bad", "")),
    *((name, "missing", f"copied file: {name}; ") for name in check.COPIES), *((name, "bad", f"fingerprint: {name}; ") for name in check.COPIES),
    (check.ORIGINAL, "missing", f"original: {check.ORIGINAL}; it is missing"), (check.ORIGINAL, "bad", f"fingerprint: {check.ORIGINAL}; "),
    ("gws", "missing", "npm installation: gws; "), ("gws", "bad", "npm installation: gws; move away gws"),
    ("program", "missing", f"original access: {check.ORIGINAL}; "),
    *(("package.json", how, "package: ") for how in ("missing", "{", "[]", "{}", '{"name":"other","bin":{"gws":"run.py"}}', '{"name":"@googleworkspace/cli"}')),
    ("package.json", '{"name":"@googleworkspace/cli","bin":{"gws":"other.py"}}', f"original: {check.ORIGINAL}; move away "),
    ("package folder", "missing", f"original access: {check.ORIGINAL}; "),
]


@pytest.mark.parametrize("part, how, line", PARTS)
def test_each_part_that_is_missing_or_damaged_is_named_and_its_steps_solve_it(stand, part, how, line):
    """After the steps, the next run asks only for the installer, and after that one nothing is left."""
    stand.install()
    if part == "package folder":
        stand.package.rename(stand.base / "gone")
    else:
        damage({"program": stand.program, "package.json": stand.package / "package.json"}.get(part, stand.bin / part), how)
    result = checked(stand)
    assert [text for text in result.stderr.splitlines() if text.startswith(line)], result.stderr
    assert part != "package.json" or line != "package: " or f"package: {stand.package / 'package.json'}; move the folder {shlex.quote(str(stand.package))} away" in result.stderr
    follow_printed_steps(stand, result.stderr)
    left = check.look(stand.bin)
    assert {item.kind for item in left} <= {"not installed", "copied file", "launcher version"}, left
    stand.install()
    assert check.look(stand.bin) == []


def test_a_launcher_that_is_left_alone_is_named_with_its_missing_record(stand):
    stand.install()
    for name in (files.RECORD_NAME, check.ORIGINAL, *check.COPIES):
        (stand.bin / name).unlink()
    result = checked(stand)
    assert f"record: {files.RECORD_NAME}; move away gws; this record is missing, so" in result.stderr
    assert all(f"copied file: {name}; " in result.stderr for name in check.COPIES)
    follow_printed_steps(stand, result.stderr)
    assert {item.kind for item in check.look(stand.bin)} == {"not installed"}


@pytest.mark.parametrize("how", ["missing", "{"])
def test_a_damaged_package_is_named_without_the_launcher_too(stand, how):
    damage(stand.package / "package.json", how)
    found = check.look(stand.bin)
    assert [item.kind for item in found] == ["package", "npm installation"]
    follow_printed_steps(stand, stand.run().stderr)
    assert [item.kind for item in check.look(stand.bin)] == ["not installed"]


@pytest.mark.parametrize("name", [check.ORIGINAL, *check.COPIES, "gws"])
def test_each_unrecorded_content_is_named(stand, name):
    stand.install()
    path = stand.bin / name
    if path.is_symlink():
        path.unlink()
        path.symlink_to("elsewhere")
    else:
        path.write_bytes(path.read_bytes() + b"\nchanged")
    result = checked(stand)
    assert f"fingerprint: {name}; move away {name}" in result.stderr


@pytest.mark.parametrize("name", [files.RECORD_NAME, *check.COPIES, "gws"])
def test_each_group_writable_copy_or_record_is_named(stand, name):
    stand.install()
    path = stand.bin / name
    path.chmod(0o775)
    result = checked(stand)
    assert f"file mode: {name}; chmod go-w {shlex.quote(str(path))}" in result.stderr


def test_original_link_checks_program_mode(stand):
    stand.install()
    stand.program.chmod(0o775)
    assert any(item.kind == "original mode" and item.step == f"chmod go-w {shlex.quote(str(stand.program))}" for item in check.look(stand.bin))


def test_npm_link_checks_program_mode(stand):
    stand.program.chmod(0o775)
    problems = check.look(stand.bin)
    assert any(item.kind == "original mode" and item.name == "gws" for item in problems)
    assert not any(f"run {check.INSTALLER}" in item.step for item in problems)


def test_nonexecutable_program_is_reported(stand):
    stand.install()
    stand.program.chmod(0o600)
    problems = check.look(stand.bin)
    assert ("original executable", check.ORIGINAL, f"chmod +x {shlex.quote(str(stand.program))}") in problems


def places(stand):
    """Everything that decides what runs when someone calls gws."""
    return {"folder": stand.bin, "record": stand.bin / files.RECORD_NAME, "launcher": stand.bin / "gws", "module": stand.bin / check.COPIES[1],
            "program": stand.program, "package": stand.program.parent, "scope": stand.program.parents[1], "node_modules": stand.program.parents[2]}


@pytest.mark.parametrize("installed, what", [
    *((True, what) for what in ("folder", "record", "launcher", "module", "program", "package", "scope", "node_modules")),
    *((False, what) for what in ("folder", "program", "package", "scope", "node_modules"))])
def test_each_place_where_someone_else_could_change_what_runs_is_named(stand, installed, what):
    if installed:
        stand.install()
    path = places(stand)[what]
    path.chmod(0o775)
    first = check.look(stand.bin)
    assert f"chmod go-w {shlex.quote(str(path))}" in [item.step for item in first]
    assert not any(f"run {check.INSTALLER}" in item.step for item in first)
    path.chmod(0o755)
    assert [item.kind for item in check.look(stand.bin)] == ([] if installed else ["not installed"])


@pytest.mark.parametrize("what", ["folder", "package", "scope", "node_modules"])
def test_a_folder_of_another_user_is_named(stand, monkeypatch, what):
    stand.install()
    path, real = places(stand)[what], check._mode
    monkeypatch.setattr(check, "_mode", lambda at, follow=True: SimpleNamespace(st_uid=os.getuid() + 1, st_mode=stat.S_IFDIR | 0o755)
                        if Path(at) == path else real(at, follow))
    found = check.look(stand.bin)
    assert any(item.name == str(path) for item in found)
    assert ("npm installation" in [item.kind for item in found]) is (what != "folder")


def test_a_module_that_is_a_link_is_written_again(stand):
    """Also if the record knows the link: what it leads to can change without it."""
    stand.install()
    module, copy = stand.bin / check.COPIES[0], stand.base / "elsewhere.py"
    copy.write_bytes(module.read_bytes())
    module.unlink()
    module.symlink_to(copy)
    files.write_record(stand.bin, files.read_record(stand.bin) | {files.fingerprint(files.contents(module))})
    assert check.look(stand.bin) == [("copied file", module.name, f"run {check.INSTALLER}")]


def test_a_damaged_record_leaves_the_link_of_npm_where_it_is(stand):
    stand.install()
    (stand.bin / "gws").unlink()
    stand.npm()
    (stand.bin / files.RECORD_NAME).write_text("bad")
    found = check.look(stand.bin)
    assert not any(item.kind == "npm installation" for item in found), found
    follow_printed_steps(stand, "\n".join(f"{item.kind}: {item.name}; {item.step}" for item in found))
    assert [item.kind for item in check.look(stand.bin)] == ["not installed"]


def test_a_kept_original_of_another_user_is_named(stand, monkeypatch):
    stand.install()
    real = check._mode
    original = stand.bin / check.ORIGINAL
    monkeypatch.setattr(check, "_mode", lambda path, follow=True: SimpleNamespace(
        st_uid=os.getuid() + 1, st_mode=stat.S_IFLNK | 0o777) if path == original and not follow
        else real(path, follow))
    assert any(item.kind == "file owner" and item.name == check.ORIGINAL for item in check.look(stand.bin))


@pytest.mark.parametrize("fault", ["bad record", "changed launcher", "missing gws"])
def test_command_prints_ordered_repair_and_exit_one(stand, monkeypatch, fault):
    stand.install()
    inject(stand, fault, monkeypatch)
    result = checked(stand)
    assert result.returncode == 1 and result.stdout == ""
    lines = result.stderr.splitlines()
    assert sum("npm install -g" in line for line in lines) == 1
    assert "npm install -g" in lines[-1]
    assert all(f"run {check.INSTALLER}" not in line for line in lines)
    if fault == "changed launcher":
        assert "move away gws, gws.ateles-original" in result.stderr
    follow_printed_steps(stand, result.stderr)
    assert {item.kind for item in check.look(stand.bin)} <= {"not installed", "copied file", "launcher version"}


def test_other_user_owns_a_copy_or_original_program(stand, monkeypatch):
    stand.install()
    real = check._mode
    target = stand.bin / check.COPIES[0]
    monkeypatch.setattr(check, "_mode", lambda path, follow=True: SimpleNamespace(st_uid=os.getuid() + 1,
                        st_mode=stat.S_IFREG | 0o755) if path == target or path == stand.bin / check.ORIGINAL and follow
                        else real(path, follow))
    problems = check.look(stand.bin)
    assert any(item.kind == "file owner" and item.name == target.name and "move away" in item.step for item in problems)
    assert any(item.kind == "original owner" and item.name == check.ORIGINAL for item in problems)


def test_launcher_executable(stand):
    stand.install()
    (stand.bin / "gws").chmod(0o644)
    assert any(item.kind == "launcher executable" and item.step == f"chmod +x {shlex.quote(str(stand.bin / 'gws'))}" for item in check.look(stand.bin))


@pytest.mark.parametrize("fault", ["missing", "foreign", "bad original"])
def test_npm_repair_cases(stand, fault):
    stand.install()
    if fault == "missing":
        (stand.bin / "gws").unlink()
    elif fault == "foreign":
        (stand.bin / "gws").write_bytes(b"foreign")
    else:
        (stand.bin / check.ORIGINAL).unlink()
    """The program that npm brings is one that this run has not seen, so the line asks for another."""
    last = checked(stand).stderr.splitlines()[-1]
    assert last.startswith("npm installation: gws; ") and last.endswith(", then run this check again, which looks at the new program")


@pytest.mark.parametrize("name", [*check.COPIES, "gws"])
def test_each_stale_copy_requires_installer(stand, name):
    stand.install()
    (stand.bin / name).write_bytes((stand.bin / name).read_bytes() + b"\n# stale")
    result = checked(stand)
    assert f"fingerprint: {name}; move away {name}" in result.stderr
    follow_printed_steps(stand, result.stderr)
    expected = "not installed" if name == "gws" else "copied file"
    assert any(item.kind == expected for item in check.look(stand.bin))


@pytest.mark.parametrize("name", [*check.COPIES, "gws"])
def test_an_older_version_asks_only_for_the_installer(stand, name):
    stand.install()
    path = stand.bin / name
    path.write_bytes(path.read_bytes() + b"\n# older")
    files.write_record(stand.bin, files.read_record(stand.bin) | {files.fingerprint(files.contents(path))})
    assert check.look(stand.bin) == [("launcher version" if name == "gws" else "copied file", name, f"run {check.INSTALLER}")]


def test_unreadable_paths_are_not_passes(stand, monkeypatch):
    stand.install()
    for name in (files.RECORD_NAME, *check.COPIES, check.ORIGINAL, "gws", files.TEMPORARY_NAME):
        real = files.os.lstat

        def blocked(path, *args, **kwargs):
            if Path(path) == stand.bin / name:
                raise PermissionError(name)
            return real(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(files.os, "lstat", blocked)
            assert check.look(stand.bin), name


@pytest.mark.parametrize("name", [files.RECORD_NAME, *check.COPIES, "gws", "original program"])
def test_unreadable_path_exits_one(stand, name):
    if os.geteuid() == 0:
        pytest.skip("root can read files regardless of their mode")
    stand.install()
    path = stand.program if name == "original program" else stand.bin / name
    path.chmod(0)
    try:
        result = stand.run()
        assert result.returncode == 1 and (name in result.stderr or name == "original program" and "original executable" in result.stderr)
    finally:
        path.chmod(0o755)


FAULTS = ("incomplete checkout", "folder mode", "part", "bad record", "changed module",
          "changed launcher", "writable module", "launcher not executable", "writable program",
          "missing gws", "foreign gws", "missing original",
          "missing module", "module from another checkout",
          "missing record", "missing package.json", "damaged package.json", "missing package")


def follow_printed_steps(stand, report):
    """Apply the instructions in the printed order using only this test's fake npm and installer."""
    names = (files.RECORD_NAME, files.TEMPORARY_NAME, check.ORIGINAL, *check.COPIES, "gws")
    for line in report.splitlines():
        step = line.split("; ", 1)[1]
        if "look at .gws-gate-part, then delete it" in step:
            (stand.bin / files.TEMPORARY_NAME).unlink()
        if "move away " in step:
            listed = step.split("move away ", 1)[1].split(";", 1)[0].split(", then", 1)[0]
            for name in listed.split(", "):
                if name in names:
                    assert files.is_there(stand.bin / name), (name, report)
                    (stand.bin / name).unlink()
        if "move the folder " in step:
            folder = Path(shlex.split(step.split("move the folder ", 1)[1].split(" away;", 1)[0])[0])
            stand.moved += 1
            folder.rename(stand.base / f"moved {stand.moved}")
        if "chmod go-w " in step:
            args = shlex.split(step.split("chmod go-w ", 1)[1].split(";", 1)[0])
            assert len(args) == 1, step
            path = Path(args[0])
            path.chmod(path.stat().st_mode & ~0o022)
        if "chmod +x " in step:
            args = shlex.split(step.split("chmod +x ", 1)[1].split(";", 1)[0])
            assert len(args) == 1, step
            path = Path(args[0])
            path.chmod(path.stat().st_mode | 0o111)
        if "npm install -g" in step:
            stand.npm()
        if f"run {check.INSTALLER}" in step and "not installed:" not in step:
            stand.install()


def inject(stand, fault, monkeypatch):
    path = stand.bin
    if fault == "incomplete checkout":
        root = stand.base / "checkout"
        for source in check.SOURCES:
            target = root / source
            target.parent.mkdir(parents=True, exist_ok=True)
            if source != check.SOURCES[0]:
                target.write_bytes((check.ROOT / source).read_bytes())
        monkeypatch.setattr(check, "ROOT", root)
    elif fault == "folder mode":
        path.chmod(0o777)
    elif fault == "part":
        (path / files.TEMPORARY_NAME).write_text("part")
    elif fault == "bad record":
        (path / files.RECORD_NAME).write_text("bad")
    elif fault == "changed module":
        (path / check.COPIES[0]).write_text("foreign")
    elif fault == "writable module":
        (path / check.COPIES[1]).chmod(0o775)
    elif fault == "changed launcher":
        with (path / "gws").open("ab") as stream:
            stream.write(b"\n# changed")
    elif fault == "launcher not executable":
        (path / "gws").chmod(0o644)
    elif fault == "writable program":
        stand.program.chmod(0o775)
    elif fault == "missing gws":
        (path / "gws").unlink()
    elif fault == "foreign gws":
        (path / "gws").write_text("foreign")
    elif fault == "missing original":
        (path / check.ORIGINAL).unlink()
    elif fault == "missing module":
        (path / check.COPIES[0]).unlink()
    elif fault == "missing record":
        (path / files.RECORD_NAME).unlink()
    elif fault == "missing package.json":
        (stand.package / "package.json").unlink()
    elif fault == "damaged package.json":
        (stand.package / "package.json").write_text("{")
    elif fault == "missing package":
        stand.package.rename(stand.base / "gone")
    elif fault == "module from another checkout":
        (path / check.COPIES[2]).unlink()
        (path / check.COPIES[2]).symlink_to(stand.base / "other-checkout.py")


EXPECTED = {"incomplete checkout": ("checkout", check.SOURCES[0]),
            "folder mode": ("folder mode", "npm bin"), "part": ("stopped write", files.TEMPORARY_NAME),
            "bad record": ("record", files.RECORD_NAME), "changed module": ("fingerprint", check.COPIES[0]),
            "changed launcher": ("fingerprint", "gws"), "writable module": ("file mode", check.COPIES[1]),
            "launcher not executable": ("launcher executable", "gws"),
            "writable program": ("original mode", check.ORIGINAL),
            "missing gws": ("npm installation", "gws"), "foreign gws": ("npm installation", "gws"),
            "missing original": ("npm installation", "gws"), "missing module": ("copied file", check.COPIES[0]),
            "module from another checkout": ("fingerprint", check.COPIES[2]),
            "missing record": ("record", files.RECORD_NAME), "missing package.json": ("package", "package.json"),
            "damaged package.json": ("package", "package.json"), "missing package": ("original access", check.ORIGINAL)}


def compatible(faults):
    """Leave out two faults that cannot be there at the same moment."""
    choices = ({"missing gws", "foreign gws", "changed launcher", "launcher not executable"},
               {"missing module", "changed module"},
               {"bad record", "missing record"},
               {"missing original", "writable program", "missing package"},  # without the link, this run cannot know its package
               {"missing original", "missing package.json", "damaged package.json", "missing package"})
    return all(len(set(faults) & group) <= 1 for group in choices)


COMBINATIONS = [group for size in (1, 2, 3) for group in itertools.combinations(FAULTS, size)
                if (size != 3 or set(group) & {"incomplete checkout", "bad record", "missing gws"})
                and compatible(group)]


@pytest.mark.parametrize("faults", COMBINATIONS)
def test_combined_faults_are_all_reported(stand, faults, monkeypatch):
    stand.install()
    for fault in faults:
        inject(stand, fault, monkeypatch)
    problems = check.look(stand.bin)
    report = "\n".join(f"{item.kind}: {item.name}; {item.step}" for item in problems)
    for fault in faults:
        kind, name = EXPECTED[fault]
        if "bad record" in faults and fault in {"changed module", "changed launcher", "module from another checkout"}:
            kind = None  # The damaged record cannot prove a fingerprint; its recovery names the file.
        assert name in report and (kind is None or any(item.kind == kind for item in problems)), (faults, problems)
    assert problems
    follow_printed_steps(stand, report)
    if "incomplete checkout" in faults:
        (check.ROOT / check.SOURCES[0]).write_bytes((HERE / "gws_gate.py").read_bytes())
    remaining = check.look(stand.bin)
    assert not remaining or {item.kind for item in remaining} <= {"not installed", "copied file", "launcher version"}, (faults, remaining)
    if remaining:
        stand.install()
    assert check.look(stand.bin) == [], (faults, check.look(stand.bin))
