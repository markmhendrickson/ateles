"""Synthetic-only checks for the local Desktop watcher and queue."""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import socket
import time
from pathlib import Path

import pytest

SOURCE = Path(__file__).with_name("watcher.py")
spec = importlib.util.spec_from_file_location("desktop_inbox_watcher", SOURCE)
watcher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watcher)


def db(tmp_path):
    return watcher.connect(tmp_path / "state")


def old_file(path: Path, data: bytes = b"private-content") -> Path:
    path.write_bytes(data)
    old = time.time() - 120
    os.utime(path, (old, old))
    return path


def snapshot(root: Path):
    result = {}
    for path in [root, *root.rglob("*")]:
        info = path.lstat()
        attrs = {}
        if hasattr(os, "listxattr"):
            for name in os.listxattr(path, follow_symlinks=False):
                attrs[name] = os.getxattr(path, name, follow_symlinks=False)
        result[str(path.relative_to(root))] = (
            info.st_mode, info.st_mtime_ns, path.read_bytes() if path.is_file() and not path.is_symlink() else None,
            attrs,
        )
    return result


def test_scan_is_read_only_and_private(tmp_path, capsys, monkeypatch):
    root = tmp_path / "desktop"
    root.mkdir()
    old_file(root / "distinctive-private-name.txt", b"distinctive-private-content")
    before = snapshot(root)
    connection = db(tmp_path)
    monkeypatch.setenv("DESKTOP_INBOX_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DESKTOP_INBOX_ROOTS", str(root))
    assert watcher.main(["scan"]) == 0
    assert watcher.main(["scan"]) == 0
    output = capsys.readouterr().out
    assert "distinctive-private-name" not in output
    assert "distinctive-private-content" not in output
    assert str(root) not in output
    assert snapshot(root) == before
    assert (tmp_path / "state").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "state/queue.sqlite").stat().st_mode & 0o777 == 0o600
    assert watcher.status(connection)["counts"]["baseline"] == 1


def test_no_network_import_or_connection(tmp_path, monkeypatch):
    imports = {alias.name.split(".")[0] for node in ast.walk(ast.parse(SOURCE.read_text()))
               if isinstance(node, ast.Import) for alias in node.names}
    imports.update(node.module.split(".")[0] for node in ast.walk(ast.parse(SOURCE.read_text()))
                   if isinstance(node, ast.ImportFrom) and node.module)
    assert not imports.intersection({"socket", "http", "urllib", "requests", "subprocess"})
    monkeypatch.setattr(socket.socket, "connect", lambda *_: pytest.fail("network connection"))
    root = tmp_path / "desktop"
    root.mkdir()
    old_file(root / "item.txt")
    with db(tmp_path) as connection:
        watcher.scan(connection, [root])
        watcher.scan(connection, [root])


def test_baseline_then_new_stable_file_and_idempotence(tmp_path):
    root = tmp_path / "desktop"
    root.mkdir()
    old_file(root / "existing.txt")
    with db(tmp_path) as connection:
        assert watcher.scan(connection, [root])["baseline"] == 1
        old_file(root / "later.pdf")
        assert watcher.scan(connection, [root])["new"] == 1
        assert watcher.queue_list(connection) == []
        watcher.scan(connection, [root])
        entries = watcher.queue_list(connection)
        assert len(entries) == 1 and entries[0]["ext"] == ".pdf"
        watcher.scan(connection, [root])
        assert watcher.queue_list(connection) == entries


def test_folder_one_item_empty_and_skips(tmp_path):
    root = tmp_path / "desktop"
    root.mkdir()
    folder = root / "folder"
    folder.mkdir()
    old_file(folder / "one.txt")
    old_file(folder / "two.txt")
    (root / "empty").mkdir()
    old_file(root / ".hidden")
    old_file(root / "partial.crdownload")
    old_file(root / "partial.download")
    old_file(root / "partial.part")
    old_file(root / "partial.tmp")
    old_file(root / "placeholder.icloud")
    old_file(root / "~$temp.docx")
    (root / "link").symlink_to(folder)
    with db(tmp_path) as connection:
        watcher.scan(connection, [root], include_existing=True)
        watcher.scan(connection, [root])
        assert len(watcher.queue_list(connection)) == 1
        assert watcher.queue_list(connection)[0]["kind"] == "folder"


def test_finder_alias_is_skipped(tmp_path, monkeypatch):
    root = tmp_path / "desktop"
    root.mkdir()
    alias = old_file(root / "alias.txt")
    original = os.getxattr

    def finder_info(path, name, **kwargs):
        if Path(path) == alias and name == "com.apple.FinderInfo":
            return bytes(8) + b"\x80\x00" + bytes(22)
        return original(path, name, **kwargs)

    monkeypatch.setattr(watcher.os, "getxattr", finder_info)
    with db(tmp_path) as connection:
        watcher.scan(connection, [root], include_existing=True)
        assert watcher.status(connection)["counts"] == {}


def test_recent_or_changing_size_waits_for_stability(tmp_path):
    root = tmp_path / "desktop"
    root.mkdir()
    path = root / "new.txt"
    path.write_text("first")
    with db(tmp_path) as connection:
        watcher.scan(connection, [root], include_existing=True)
        watcher.scan(connection, [root])
        assert watcher.queue_list(connection) == []
        old_file(path, b"second-size")
        watcher.scan(connection, [root])
        assert watcher.queue_list(connection) == []
        watcher.scan(connection, [root])
        assert len(watcher.queue_list(connection)) == 1


def test_done_content_change_requeues_once(tmp_path):
    root = tmp_path / "desktop"
    root.mkdir()
    path = old_file(root / "item.txt")
    with db(tmp_path) as connection:
        watcher.scan(connection, [root], include_existing=True)
        watcher.scan(connection, [root])
        claimed = watcher.claim(connection, "worker", 1)
        result = tmp_path / "result.json"
        result.write_text("{}")
        watcher.transition(connection, claimed[0]["id"], "done", str(result))
        old_file(path, b"different longer bytes")
        watcher.scan(connection, [root])
        assert watcher.queue_list(connection) == []
        watcher.scan(connection, [root])
        entries = watcher.queue_list(connection)
        assert len(entries) == 1 and entries[0]["event"] == "changed"
        watcher.scan(connection, [root])
        assert watcher.queue_list(connection) == entries


def test_atomic_claim_expiry_and_failure_backoff(tmp_path):
    root = tmp_path / "desktop"
    root.mkdir()
    old_file(root / "item.txt")
    first = db(tmp_path)
    second = db(tmp_path)
    try:
        now = time.time()
        watcher.scan(first, [root], now=now, include_existing=True)
        watcher.scan(first, [root], now=now + 1)
        one = watcher.claim(first, "one", 1, now=now + 2)
        assert len(one) == 1
        assert watcher.claim(second, "two", 1, now=now + 3) == []
        assert watcher.claim(second, "two", 1, now=now + watcher.CLAIM_SECONDS + 3)[0]["id"] == one[0]["id"]
        watcher.transition(second, one[0]["id"], "fail", "transient", now=now + 2000)
        assert watcher.queue_list(first, now=now + 2001) == []
        assert len(watcher.queue_list(first, now=now + 2061)) == 1
    finally:
        first.close()
        second.close()


def test_permission_denied_status_once_and_no_vanish(tmp_path, monkeypatch, capsys):
    root = tmp_path / "desktop"
    root.mkdir()
    old_file(root / "item.txt")
    monkeypatch.setenv("DESKTOP_INBOX_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DESKTOP_INBOX_ROOTS", str(root))
    watcher.main(["scan"])
    original = watcher.os.scandir

    def denied(path):
        if str(path) == str(root):
            raise PermissionError("private path")
        return original(path)

    monkeypatch.setattr(watcher.os, "scandir", denied)
    capsys.readouterr()
    watcher.main(["scan"])
    watcher.main(["scan"])
    output = capsys.readouterr().out
    assert output.count("no access:") == 1
    assert "private path" not in output
    with db(tmp_path) as connection:
        assert watcher.status(connection)["no_access"] == 1
        assert watcher.status(connection)["counts"]["baseline"] == 1


def test_oversize_never_hashes(tmp_path, monkeypatch):
    root = tmp_path / "desktop"
    root.mkdir()
    old_file(root / "big.bin")
    monkeypatch.setattr(watcher, "MAX_BYTES", 1)
    monkeypatch.setattr(watcher, "_fingerprint", lambda *_: pytest.fail("hashed oversize"))
    with db(tmp_path) as connection:
        watcher.scan(connection, [root], include_existing=True)
        watcher.scan(connection, [root])
        assert watcher.status(connection)["counts"]["oversize"] == 1


def test_folder_file_count_cap(tmp_path, monkeypatch):
    root = tmp_path / "desktop"
    folder = root / "many"
    folder.mkdir(parents=True)
    for number in range(watcher.MAX_FILES + 1):
        old_file(folder / f"{number}.txt", b"x")
    monkeypatch.setattr(watcher, "_fingerprint", lambda *_: pytest.fail("hashed over cap"))
    with db(tmp_path) as connection:
        watcher.scan(connection, [root], include_existing=True)
        watcher.scan(connection, [root])
        assert watcher.status(connection)["counts"]["oversize"] == 1


def test_vanished_item_is_marked_without_action(tmp_path):
    root = tmp_path / "desktop"
    root.mkdir()
    path = old_file(root / "item.txt")
    with db(tmp_path) as connection:
        watcher.scan(connection, [root], include_existing=True)
        path.unlink()
        watcher.scan(connection, [root])
        assert watcher.status(connection)["counts"]["vanished"] == 1


def test_each_root_baselines_when_it_first_becomes_accessible(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    old_file(first / "one.txt")
    old_file(second / "two.txt")
    original = watcher.os.scandir

    def denied(path):
        if str(path) == str(second):
            raise PermissionError("denied")
        return original(path)

    with db(tmp_path) as connection:
        monkeypatch.setattr(watcher.os, "scandir", denied)
        watcher.scan(connection, [first, second])
        monkeypatch.setattr(watcher.os, "scandir", original)
        assert watcher.scan(connection, [first, second])["baseline"] == 1
        assert watcher.status(connection)["counts"]["baseline"] == 2


def test_cli_queue_round_trip_has_ids_and_counts_only(tmp_path, monkeypatch, capsys):
    root = tmp_path / "desktop"
    root.mkdir()
    old_file(root / "private-name.txt", b"private-content")
    monkeypatch.setenv("DESKTOP_INBOX_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DESKTOP_INBOX_ROOTS", str(root))
    watcher.main(["scan", "--include-existing"])
    watcher.main(["scan"])
    capsys.readouterr()
    watcher.main(["queue", "list"])
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 1 and "path" not in listed[0]
    watcher.main(["queue", "claim", "--worker", "local", "--limit", "1"])
    claimed = json.loads(capsys.readouterr().out)
    assert claimed[0]["id"] == listed[0]["id"]
    result = tmp_path / "result.json"
    result.write_text("{}")
    watcher.main(["queue", "done", listed[0]["id"], "--result-json", str(result)])
    watcher.main(["status"])
    output = capsys.readouterr().out
    assert "private-name" not in output and "private-content" not in output
    assert json.loads(output.splitlines()[-1])["counts"]["done"] == 1
