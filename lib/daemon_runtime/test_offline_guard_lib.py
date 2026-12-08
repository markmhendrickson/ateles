"""The offline test guard applies under ``lib``.

Harmless if it did not: the name can never resolve and ``sops`` is a decoy.
"""

from __future__ import annotations

import socket
import subprocess

import pytest


def test_name_lookup_is_blocked_here(blocked_attempts):
    with pytest.raises(PermissionError):
        socket.getaddrinfo("guard-probe.invalid", 443)
    assert blocked_attempts() == ["name lookup of guard-probe.invalid"]


def test_secret_tool_is_blocked_here(blocked_attempts, tmp_path):
    marker = tmp_path / "ran"
    decoy = tmp_path / "sops"
    decoy.write_text(f"#!/bin/sh\n: > '{marker}'\n", encoding="utf-8")
    decoy.chmod(0o755)
    with pytest.raises(PermissionError):
        subprocess.run([str(decoy), "--version"], check=False)
    assert not marker.exists()
    assert blocked_attempts() == ["start of sops"]
