"""Synthetic login trees for the read-only Cursor MCP inspection."""

import importlib.util
import json
from pathlib import Path

import pytest


SCRIPT = Path(__file__).with_name("check_cursor_login_no_mcp.py")


def load_checker():
    spec = importlib.util.spec_from_file_location("check_cursor_login_no_mcp", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_config(path, servers):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}))


def test_no_servers(tmp_path, capsys):
    volume = tmp_path / "volume"
    home = tmp_path / "home"
    volume.mkdir()
    home.mkdir()
    write_config(volume / ".cursor" / "mcp.json", {})
    result = load_checker().check((volume, home))
    output = capsys.readouterr().out
    assert result == 0
    assert output == "Declared servers: 0\nRESULT: no-mcp\n"
    assert volume.exists() and home.exists()


@pytest.mark.parametrize("location", ["user", "project"])
def test_declared_server_fails(tmp_path, capsys, location):
    volume = tmp_path / "volume"
    home = tmp_path / "home"
    volume.mkdir()
    home.mkdir()
    path = (home / ".cursor" / "mcp.json" if location == "user"
            else volume / "project" / ".cursor" / "mcp.json")
    write_config(path, {"private-server": {"command": "private-command",
                                           "env": {"TOKEN": "private-secret"}}})
    result = load_checker().check((volume, home))
    output = capsys.readouterr().out
    assert result != 0
    assert "Declared servers: 1\n" in output
    assert "mcp.json" in output
    assert output.endswith("RESULT: mcp-declared\n")
    for secret in ("private-server", "private-command", "private-secret", "TOKEN"):
        assert secret not in output


def test_malformed_file_fails_closed(tmp_path, capsys):
    volume = tmp_path / "volume"
    home = tmp_path / "home"
    volume.mkdir()
    home.mkdir()
    config = volume / ".config" / "cursor" / "mcp.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"mcpServers":')
    assert load_checker().check((volume, home)) != 0
    output = capsys.readouterr().out
    assert "mcp.json" in output
    assert output.endswith("RESULT: mcp-declared\n")


def test_unreadable_directory_fails_closed(tmp_path, capsys, monkeypatch):
    volume = tmp_path / "volume"
    home = tmp_path / "home"
    volume.mkdir()
    home.mkdir()
    checker = load_checker()
    original = checker.os.scandir

    def deny(path):
        if not isinstance(path, int) and Path(path) == volume:
            raise PermissionError("private-detail")
        return original(path)

    monkeypatch.setattr(checker.os, "scandir", deny)
    assert checker.check((volume, home)) != 0
    output = capsys.readouterr().out
    assert "private-detail" not in output
    assert output.endswith("RESULT: mcp-declared\n")
