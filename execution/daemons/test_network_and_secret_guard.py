"""The test guard in ``conftest.py`` blocks before anything leaves.

Every attempt here is deliberate and harmless even if the guard failed: the
address is reserved for documentation, the name can never resolve, and the
``op`` and ``sops`` programs are decoys that only leave a marker file.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import sys

import pytest

# Reserved for documentation (RFC 5737): routed nowhere.
UNROUTED = "192.0.2.1"


def _decoy(tmp_path, tool: str, *, stub: bool = False):
    marker = tmp_path / f"{tool}-ran"
    program = tmp_path / tool
    tag = "# ateles-test-stub\n" if stub else ""
    program.write_text(f"#!/bin/sh\n{tag}: > '{marker}'\n", encoding="utf-8")
    program.chmod(0o755)
    return program, marker


def test_connection_beyond_loopback_is_blocked(blocked_attempts):
    with socket.socket() as sock:
        with pytest.raises(PermissionError):
            sock.connect((UNROUTED, 443))
    assert blocked_attempts() == [f"connection to {UNROUTED}"]


def test_name_lookup_is_blocked(blocked_attempts):
    with pytest.raises(PermissionError):
        socket.getaddrinfo("guard-probe.invalid", 443)
    assert blocked_attempts() == ["name lookup of guard-probe.invalid"]


def test_swallowed_attempt_is_still_recorded(blocked_attempts):
    try:
        socket.create_connection((UNROUTED, 443), timeout=1)
    except Exception:  # what a daemon's best-effort code does
        pass
    assert blocked_attempts()


def test_loopback_is_allowed(blocked_attempts):
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=5):
            pass
    assert blocked_attempts() == []


@pytest.mark.parametrize("tool", ["op", "sops"])
def test_secret_tool_is_blocked_before_it_starts(blocked_attempts, tmp_path, tool):
    program, marker = _decoy(tmp_path, tool)
    for command in (
        [str(program), "read", "nothing"],
        ["/usr/bin/env", str(program)],
        ["/bin/sh", "-c", f"true && {program} read nothing"],
    ):
        with pytest.raises(PermissionError):
            subprocess.run(command, check=False)
    assert not marker.exists()
    assert len(blocked_attempts()) == 3


def test_secret_tool_found_on_path_is_blocked(blocked_attempts, tmp_path, monkeypatch):
    program, marker = _decoy(tmp_path, "op")
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    async def start():
        await asyncio.create_subprocess_exec("op", "read", "nothing")

    with pytest.raises(PermissionError):
        asyncio.run(start())
    assert not marker.exists()
    assert blocked_attempts() == ["start of op"]


def test_marked_stub_may_run(blocked_attempts, tmp_path):
    program, marker = _decoy(tmp_path, "op", stub=True)
    subprocess.run([str(program)], check=True)
    assert marker.exists()
    assert blocked_attempts() == []


def test_python_child_cannot_connect(blocked_attempts):
    code = (
        "import socket\n"
        "try:\n"
        f"    socket.create_connection(({UNROUTED!r}, 443), timeout=1)\n"
        "except PermissionError:\n"
        "    print('blocked')\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert done.stdout.strip() == "blocked", done.stderr
    assert blocked_attempts() == [f"connection to {UNROUTED}"]


def test_shell_child_gets_a_stand_in(blocked_attempts, tmp_path):
    script = tmp_path / "script.sh"
    script.write_text("#!/bin/sh\nop read nothing\n", encoding="utf-8")
    script.chmod(0o755)
    # Never run the script unless the stand-in is what it would find.
    assert "ateles-test-guard-" in (shutil.which("op") or "")
    done = subprocess.run([str(script)], check=False)
    assert done.returncode == 97
    assert blocked_attempts() == ["start of op by a child process"]
