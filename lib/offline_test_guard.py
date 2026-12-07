"""No test under a guarded tree may leave this machine or call a secret tool.

A ``conftest.py`` imports the hooks and fixture below. Under it, a connection or
name lookup that is not loopback, and any start of ``op`` or ``sops``, is
blocked before it happens and fails the run, even when the code under test
swallows the error.

Three layers, because a test can reach out from more than one place:

* this process: an audit hook, which no mock or reload can remove;
* Python children: the same hook, installed through ``sitecustomize``;
* other children: ``op`` and ``sops`` stand-ins first on ``PATH``.

A child that is not Python and clears ``PATH`` or opens its own sockets is not
covered here; run the suite in an OS sandbox when that matters.

A test that needs a fake secret tool writes its own script containing the line
``# ateles-test-stub``; only such a script is allowed to start.
"""

from __future__ import annotations

import atexit
import ipaddress
import os
import shutil
import socket
import tempfile
from collections.abc import Iterable
from pathlib import Path

import pytest

__all__ = [
    "blocked_attempts",
    "offline_for",
    "pytest_configure",
    "pytest_sessionfinish",
    "pytest_terminal_summary",
]

# Shared with Python children, which get it as their ``sitecustomize``.
_HOOK = r'''
import ipaddress, os, re, shutil, socket, sys

LOG = {log!r}
TOOLS = ("op", "sops")
MARKER = b"ateles-test-stub"
SHELLS = ("sh", "bash", "zsh", "dash")
IN_SHELL = re.compile(r"(?:^|[;&|(\n]\s*|\bexec\s+|\benv\s+)(?:\S*/)?(op|sops)(?=\s|$)")


def record(what):
    fd = os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (what + "\n").encode("utf-8", "replace"))
    finally:
        os.close(fd)
    raise PermissionError("blocked by the test guard: " + what)


def loopback(host):
    if host in (None, "", "localhost", b"localhost", b""):
        return True
    text = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host)
    try:
        address = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    address = mapped or address
    return address.is_loopback or address.is_unspecified


def literal_address(host):
    text = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host)
    try:
        ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return False
    return True


def is_stub(program, env):
    path = program
    if os.sep not in path:
        search = (env or os.environ).get("PATH")
        path = shutil.which(program, path=search) or ""
    try:
        with open(path, "rb") as handle:
            return MARKER in handle.read(256)
    except OSError:
        return False


def check_command(program, argv, env):
    words = [os.fsdecode(w) for w in (argv or []) if isinstance(w, (str, bytes, os.PathLike))]
    first = os.fsdecode(program) if program else (words[0] if words else "")
    for candidate in dict.fromkeys([first, *words[:1]]):
        if os.path.basename(candidate) in TOOLS and not is_stub(candidate, env):
            record("start of " + os.path.basename(candidate))
    # A wrapper that names the tool as its own argument, or a shell string.
    if os.path.basename(first) in ("env", "sandbox-exec", "nice", "nohup", "timeout", "xargs"):
        for word in words[1:]:
            if os.path.basename(word) in TOOLS and not is_stub(word, env):
                record("start of " + os.path.basename(word))
    if os.path.basename(first) in SHELLS:
        for index, word in enumerate(words[1:-1], start=1):
            if word.startswith("-") and word.endswith("c"):
                found = IN_SHELL.search(words[index + 1])
                if found and not is_stub(found.group(1), env):
                    record("shell start of " + found.group(1))


def hook(event, args):
    if event in ("socket.connect", "socket.sendto"):
        address = args[1]
        if isinstance(address, tuple) and not loopback(address[0]):
            record("connection to " + str(address[0]))
    elif event in ("socket.getaddrinfo", "socket.gethostbyname"):
        # An address needs no lookup; the connection to it is judged itself.
        if not loopback(args[0]) and not literal_address(args[0]):
            record("name lookup of " + str(args[0]))
    elif event == "subprocess.Popen":
        check_command(args[0], args[1] if not isinstance(args[1], str) else [args[1]], args[3])
    elif event == "os.posix_spawn":
        check_command(args[0], args[1], args[2])
    elif event == "os.exec":
        check_command(args[0], args[1], args[2])
    elif event == "os.spawn":
        check_command(args[1], args[2], args[3])
    elif event == "os.system":
        found = IN_SHELL.search(os.fsdecode(args[0]))
        if found and not is_stub(found.group(1), None):
            record("shell start of " + found.group(1))


sys.addaudithook(hook)
'''

_ROOT = Path(tempfile.mkdtemp(prefix="ateles-test-guard-"))
atexit.register(shutil.rmtree, _ROOT, ignore_errors=True)
_LOG = _ROOT / "blocked.log"
_CHILD_DIR = _ROOT / "python"
_BIN_DIR = _ROOT / "bin"
_LOG.touch()
_seen = 0
_unclaimed: list[str] = []


def _install() -> None:
    source = _HOOK.format(log=str(_LOG))
    _CHILD_DIR.mkdir()
    (_CHILD_DIR / "sitecustomize.py").write_text(source, encoding="utf-8")
    _BIN_DIR.mkdir()
    for tool in ("op", "sops"):
        stand_in = _BIN_DIR / tool
        stand_in.write_text(
            f"#!/bin/sh\necho 'start of {tool} by a child process' >> '{_LOG}'\nexit 97\n",
            encoding="utf-8",
        )
        stand_in.chmod(0o755)
    exec(compile(source, "<test-guard>", "exec"), {"__name__": "ateles_test_guard"})


def _child_environment() -> dict[str, str]:
    path = os.environ.get("PATH", "")
    python_path = os.environ.get("PYTHONPATH", "")
    values = {}
    if str(_BIN_DIR) not in path.split(os.pathsep):
        values["PATH"] = os.pathsep.join(p for p in (str(_BIN_DIR), path) if p)
    if str(_CHILD_DIR) not in python_path.split(os.pathsep):
        values["PYTHONPATH"] = os.pathsep.join(p for p in (str(_CHILD_DIR), python_path) if p)
    return values


def _new_blocks() -> list[str]:
    global _seen
    lines = _LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    fresh, _seen = lines[_seen:], len(lines)
    return fresh


_install()


def pytest_configure(config):  # noqa: ARG001
    os.environ.update(_child_environment())


@pytest.fixture(autouse=True)
def blocked_attempts(monkeypatch):
    """Fail a test that reached out. A test of the guard calls this to take
    the attempts it made on purpose."""
    # Runs after the repo-root environment scrub (a parent conftest's autouse
    # fixtures come first), so these two names are set again for the test.
    for name, value in _child_environment().items():
        monkeypatch.setenv(name, value)
    # Anything blocked since the last test (an import, a late thread).
    _unclaimed.extend(_new_blocks())
    yield _new_blocks
    attempts = _new_blocks()
    if attempts:
        _unclaimed.extend(attempts)
        pytest.fail("the test guard blocked: " + "; ".join(sorted(set(attempts))), pytrace=False)


def _sends_nothing(host) -> bool:
    """True for a lookup that sends nothing: no name, localhost or an address."""
    text = host.decode("ascii", "replace") if isinstance(host, bytes) else host
    if not text or text == "localhost":
        return True
    try:
        ipaddress.ip_address(str(text).split("%", 1)[0])
    except ValueError:
        return False
    return True


def offline_for(directory: Path, files: Iterable[str]):
    """An autouse fixture for test files that exercise an unreachable service.

    In the listed files (paths relative to ``directory``) a name that is not
    local does not resolve, so nothing is attempted and nothing is reported.
    """
    here = Path(directory).resolve()
    listed = frozenset(files)

    @pytest.fixture(autouse=True)
    def _offline_for_listed_files(request, monkeypatch):
        path = request.path
        if not path.is_relative_to(here) or path.relative_to(here).as_posix() not in listed:
            return
        resolve = socket.getaddrinfo

        def offline(host, *args, **kwargs):
            if _sends_nothing(host):
                return resolve(host, *args, **kwargs)
            raise socket.gaierror(socket.EAI_NONAME, "this test runs offline")

        monkeypatch.setattr(socket, "getaddrinfo", offline)

    return _offline_for_listed_files


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    _unclaimed.extend(_new_blocks())
    if _unclaimed and session.exitstatus == 0:
        session.exitstatus = 1


def pytest_terminal_summary(terminalreporter):
    _unclaimed.extend(_new_blocks())
    # More than one conftest may import this hook: report once.
    if _unclaimed and not getattr(terminalreporter, "_test_guard_reported", False):
        terminalreporter._test_guard_reported = True
        terminalreporter.section("test guard: blocked attempts")
        for what in sorted(set(_unclaimed)):
            terminalreporter.line(f"{_unclaimed.count(what)} x {what}")
