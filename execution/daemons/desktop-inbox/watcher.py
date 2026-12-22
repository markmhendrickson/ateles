#!/usr/bin/env python3
"""Local, read-only Desktop inventory and private processor queue."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
import sys
import time
from pathlib import Path

MAX_FILES = 500
MAX_BYTES = 4 * 1024**3
MIN_AGE = 60
CLAIM_SECONDS = 30 * 60
PARTIAL_SUFFIXES = (".crdownload", ".download", ".part", ".tmp", ".icloud")
SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
 id TEXT PRIMARY KEY, root TEXT NOT NULL, name TEXT NOT NULL, inode INTEGER NOT NULL,
 kind TEXT NOT NULL, ext TEXT NOT NULL, size INTEGER NOT NULL,
 first_seen REAL NOT NULL, fingerprint TEXT, status TEXT NOT NULL,
 claimed_by TEXT, claimed_at REAL, result_json TEXT, retry_count INTEGER NOT NULL DEFAULT 0,
 next_retry REAL NOT NULL DEFAULT 0, observed_size INTEGER NOT NULL,
 observed_mtime_ns INTEGER NOT NULL, last_seen REAL NOT NULL, event TEXT NOT NULL DEFAULT 'new'
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def state_directory() -> Path:
    return Path(os.environ.get(
        "DESKTOP_INBOX_STATE_DIR",
        str(Path.home() / "Library/Application Support/ateles/desktop-inbox"),
    ))


def connect(state_dir: Path | None = None) -> sqlite3.Connection:
    folder = state_dir or state_directory()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    old_umask = os.umask(0o077)
    try:
        db = sqlite3.connect(folder / "queue.sqlite", timeout=30, isolation_level=None)
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        (folder / "queue.sqlite").chmod(0o600)
        for suffix in ("-wal", "-shm"):
            sidecar = folder / ("queue.sqlite" + suffix)
            if sidecar.exists():
                sidecar.chmod(0o600)
    finally:
        os.umask(old_umask)
    db.row_factory = sqlite3.Row
    return db


def roots_from_setting() -> list[Path]:
    return [Path(value).expanduser().absolute() for value in
            os.environ.get("DESKTOP_INBOX_ROOTS", "~/Desktop").split(":") if value]


def _skip(path: Path, info: os.stat_result) -> bool:
    name = path.name
    if (name.startswith(".") or name.startswith("~$") or name in (".DS_Store", ".localized")
            or name.lower().endswith(PARTIAL_SUFFIXES)
            or stat.S_ISLNK(info.st_mode)):
        return True
    if stat.S_ISREG(info.st_mode) and info.st_size and sys.platform == "darwin" and info.st_blocks == 0:
        return True  # dataless iCloud placeholder
    if stat.S_ISREG(info.st_mode) and hasattr(os, "getxattr"):
        try:
            finder = os.getxattr(path, "com.apple.FinderInfo", follow_symlinks=False)
            if len(finder) >= 10 and int.from_bytes(finder[8:10], "big") & 0x8000:
                return True  # Finder alias
        except (OSError, TypeError):
            pass
    return False


def _files(path: Path, depth: int = 0) -> list[tuple[Path, os.stat_result]]:
    if depth > 4:
        return []
    result = []
    with os.scandir(path) as entries:
        for entry in entries:
            child = Path(entry.path)
            info = entry.stat(follow_symlinks=False)
            if _skip(child, info):
                continue
            if stat.S_ISREG(info.st_mode):
                result.append((child, info))
            elif stat.S_ISDIR(info.st_mode) and depth < 4:
                result.extend(_files(child, depth + 1))
            if len(result) > MAX_FILES:
                return result
    return result


def _fingerprint(files: list[tuple[Path, os.stat_result]], base: Path) -> str:
    combined = hashlib.sha256()
    for path, before in sorted(files, key=lambda pair: str(pair[0])):
        combined.update(str(path.relative_to(base)).encode("utf-8", "surrogateescape"))
        combined.update(b"\0")
        digest = hashlib.sha256()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NOATIME", 0)
        fd = os.open(path, flags)
        try:
            current = os.fstat(fd)
            if (current.st_ino, current.st_size, current.st_mtime_ns) != (
                before.st_ino, before.st_size, before.st_mtime_ns
            ):
                raise OSError("file changed during scan")
            with os.fdopen(fd, "rb", closefd=False) as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(block)
            after = os.fstat(fd)
            if (after.st_size, after.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
                raise OSError("file changed during scan")
        finally:
            os.close(fd)
        combined.update(digest.digest())
    return combined.hexdigest()


def _item(root: Path, path: Path, now: float):
    info = path.lstat()
    if _skip(path, info):
        return None
    if stat.S_ISREG(info.st_mode):
        files = [(path, info)]
        kind = "file"
    elif stat.S_ISDIR(info.st_mode):
        files = _files(path)
        kind = "folder"
    else:
        return None
    if not files:
        return None
    size = sum(file_info.st_size for _, file_info in files)
    ext = ",".join(sorted({file_path.suffix.lower() for file_path, _ in files if file_path.suffix}))
    oversize = len(files) > MAX_FILES or size > MAX_BYTES
    stable = now - max(file_info.st_mtime for _, file_info in files) >= MIN_AGE
    identity = hashlib.sha256(f"{root}\0{path.name}\0{info.st_ino}".encode()).hexdigest()
    newest_mtime = max(file_info.st_mtime_ns for _, file_info in files)
    return identity, kind, ext, size, newest_mtime, stable, oversize, files


def scan(db: sqlite3.Connection, roots: list[Path], *, now: float | None = None,
         include_existing: bool = False) -> dict:
    now = time.time() if now is None else now
    counts = {"baseline": 0, "new": 0, "oversize": 0, "no_access": 0}
    db.execute("BEGIN IMMEDIATE")
    try:
        for root in roots:
            root = root.absolute()
            root_key = "initialized:" + hashlib.sha256(str(root).encode()).hexdigest()
            first_run = db.execute("SELECT 1 FROM meta WHERE key=?", (root_key,)).fetchone() is None
            try:
                if root.is_symlink():
                    raise PermissionError("root is a symlink")
                with os.scandir(root) as entries:
                    paths = [Path(entry.path) for entry in entries]
            except OSError:
                counts["no_access"] += 1
                continue
            seen = set()
            incomplete = False
            for path in paths:
                try:
                    item = _item(root, path, now)
                except OSError:
                    incomplete = True
                    continue  # transient/inaccessible item; do not infer disappearance
                if item is None:
                    continue
                item_id, kind, ext, size, mtime_ns, stable, oversize, files = item
                seen.add(item_id)
                row = db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
                if row is None:
                    status = "oversize" if oversize else "baseline" if first_run and not include_existing else "new"
                    # A new item is not claimable until a second size observation.
                    fingerprint = None
                    db.execute("""INSERT INTO items
                        (id,root,name,inode,kind,ext,size,first_seen,fingerprint,status,
                         observed_size,observed_mtime_ns,last_seen)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (item_id, str(root), path.name, path.lstat().st_ino, kind, ext, size,
                         now, fingerprint, status, size, mtime_ns, now))
                    counts[status] += 1
                    continue
                same = size == row["observed_size"] and mtime_ns == row["observed_mtime_ns"]
                fingerprint = row["fingerprint"]
                status = row["status"]
                if oversize:
                    status = "oversize"
                elif stable and same:
                    try:
                        current = _fingerprint(files, path if kind == "folder" else root)
                    except OSError:
                        current = None
                    if current is not None:
                        if fingerprint is None:
                            fingerprint = current
                            if status in ("oversize", "vanished"):
                                status = "new"
                        elif current != fingerprint:
                            fingerprint = current
                            status = "new" if row["status"] != "baseline" else "baseline"
                            db.execute("UPDATE items SET event='changed', claimed_by=NULL, claimed_at=NULL, retry_count=0, next_retry=0 WHERE id=?", (item_id,))
                        else:
                            if status == "vanished":
                                status = "new"
                    else:
                        status = row["status"]
                else:
                    status = row["status"]
                db.execute("""UPDATE items SET size=?,ext=?,observed_size=?,observed_mtime_ns=?,
                    fingerprint=?,status=?,last_seen=? WHERE id=?""",
                    (size, ext, size, mtime_ns, fingerprint, status, now, item_id))
            # Only a successfully listed root can establish disappearance.
            if not incomplete:
                for row in db.execute("SELECT id FROM items WHERE root=? AND status!='vanished'", (str(root),)):
                    if row["id"] not in seen:
                        db.execute("UPDATE items SET status='vanished',claimed_by=NULL,claimed_at=NULL WHERE id=?", (row["id"],))
            if not incomplete:
                db.execute("INSERT OR REPLACE INTO meta VALUES (?, '1')", (root_key,))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('last_scan',?)", (str(now),))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('no_access',?)", (str(counts["no_access"]),))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return counts


def _public(row: sqlite3.Row, paths: bool = False) -> dict:
    result = {key: row[key] for key in ("id", "kind", "ext", "size", "status", "event")}
    if paths:
        result["path"] = str(Path(row["root"]) / row["name"])
    return result


def queue_list(db: sqlite3.Connection, *, paths: bool = False, now: float | None = None) -> list[dict]:
    now = time.time() if now is None else now
    return [_public(row, paths) for row in db.execute("""SELECT * FROM items
        WHERE (status IN ('new','failed') AND fingerprint IS NOT NULL AND next_retry<=?)
           OR (status='claimed' AND claimed_at<=? AND fingerprint IS NOT NULL)
        ORDER BY first_seen,id""", (now, now - CLAIM_SECONDS))]


def claim(db: sqlite3.Connection, worker: str, limit: int, *, paths: bool = False,
          now: float | None = None) -> list[dict]:
    if not worker or limit < 1:
        raise ValueError("worker and positive limit required")
    now = time.time() if now is None else now
    db.execute("BEGIN IMMEDIATE")
    try:
        rows = db.execute("""SELECT * FROM items WHERE
            (status IN ('new','failed') AND fingerprint IS NOT NULL AND next_retry<=?) OR
            (status='claimed' AND claimed_at<=? AND fingerprint IS NOT NULL)
            ORDER BY first_seen,id LIMIT ?""", (now, now - CLAIM_SECONDS, limit)).fetchall()
        for row in rows:
            db.execute("UPDATE items SET status='claimed',claimed_by=?,claimed_at=? WHERE id=?",
                       (worker, now, row["id"]))
        db.commit()
    except Exception:
        db.rollback()
        raise
    return [_public(row, paths) for row in rows]


def transition(db: sqlite3.Connection, item_id: str, action: str,
               payload: str | None = None, *, now: float | None = None) -> None:
    now = time.time() if now is None else now
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
        if row is None or (action in ("done", "fail") and row["status"] != "claimed"):
            raise ValueError("item not found or not claimed")
        if action == "done":
            parsed = json.loads(Path(payload).read_text())
            db.execute("UPDATE items SET status='done',result_json=?,claimed_by=NULL,claimed_at=NULL WHERE id=?",
                       (json.dumps(parsed), item_id))
        elif action == "fail":
            retries = row["retry_count"] + 1
            db.execute("""UPDATE items SET status='failed',result_json=?,retry_count=?,next_retry=?,
                claimed_by=NULL,claimed_at=NULL WHERE id=?""",
                (json.dumps({"reason": payload}), retries, now + min(3600, 60 * 2 ** (retries - 1)), item_id))
        elif action == "requeue":
            db.execute("""UPDATE items SET status='new',claimed_by=NULL,claimed_at=NULL,
                next_retry=0 WHERE id=?""", (item_id,))
        else:
            raise ValueError("unknown action")
        db.commit()
    except Exception:
        db.rollback()
        raise


def status(db: sqlite3.Connection, *, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    counts = {row["status"]: row["n"] for row in db.execute(
        "SELECT status,count(*) AS n FROM items GROUP BY status")}
    meta = {row["key"]: row["value"] for row in db.execute("SELECT * FROM meta")}
    last = float(meta["last_scan"]) if "last_scan" in meta else None
    return {"counts": counts, "last_scan": last,
            "heartbeat_age": None if last is None else max(0, now - last),
            "no_access": int(meta.get("no_access", "0"))}


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    scan_cmd = sub.add_parser("scan")
    scan_cmd.add_argument("--include-existing", action="store_true")
    queue = sub.add_parser("queue")
    queue_sub = queue.add_subparsers(dest="action", required=True)
    listing = queue_sub.add_parser("list")
    listing.add_argument("--paths", action="store_true")
    claiming = queue_sub.add_parser("claim")
    claiming.add_argument("--worker", required=True)
    claiming.add_argument("--limit", type=int, required=True)
    claiming.add_argument("--paths", action="store_true")
    done = queue_sub.add_parser("done")
    done.add_argument("id")
    done.add_argument("--result-json", required=True)
    failed = queue_sub.add_parser("fail")
    failed.add_argument("id")
    failed.add_argument("--reason", required=True)
    requeue = queue_sub.add_parser("requeue")
    requeue.add_argument("id")
    sub.add_parser("status")
    args = parser.parse_args(argv)
    with connect() as db:
        if args.command == "scan":
            previous = status(db)["no_access"]
            result = scan(db, roots_from_setting(), include_existing=args.include_existing)
            if result["no_access"] and not previous:
                print("no access: allow Desktop folder access for the launching interpreter")
            print(json.dumps(result, sort_keys=True))
        elif args.command == "status":
            print(json.dumps(status(db), sort_keys=True))
        elif args.action == "list":
            print(json.dumps(queue_list(db, paths=args.paths), sort_keys=True))
        elif args.action == "claim":
            print(json.dumps(claim(db, args.worker, args.limit, paths=args.paths), sort_keys=True))
        else:
            transition(db, args.id, args.action, getattr(args, "result_json", None) or
                       getattr(args, "reason", None))
            print(json.dumps({"id": args.id, "status": args.action}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
