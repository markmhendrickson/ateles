#!/usr/bin/env python3
"""Export and verify one named Git commit in a fresh release source folder."""

from __future__ import annotations

import argparse
import os
import re
import stat
import subprocess
import sys
from datetime import date
from pathlib import Path


class ExportError(Exception):
    """The export cannot be completed or verified."""


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(["git", "-C", str(repo), *args], input=input_bytes, capture_output=True)
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        raise ExportError(f"git {args[0]} failed: {detail or result.returncode}")
    return result


def _commit_files(repo: Path, sha: str) -> dict[str, tuple[str, str]]:
    entries = _git(repo, "ls-tree", "-r", "-z", sha).stdout.split(b"\0")
    files = {}
    for entry in entries:
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        mode, kind, oid = metadata.decode("ascii").split(" ")
        path = os.fsdecode(raw_path)
        if kind != "blob":
            raise ExportError(f"cannot verify non-blob entry: {path}")
        files[path] = (mode, oid)
    return files


def _extracted_files(dest: Path) -> dict[str, tuple[str, Path]]:
    found = {}
    pending = [dest]
    while pending:
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                info = entry.stat(follow_symlinks=False)
                relative = os.path.relpath(path, dest)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISLNK(info.st_mode):
                    found[relative] = ("120000", path)
                elif stat.S_ISREG(info.st_mode):
                    mode = "100755" if info.st_mode & 0o111 else "100644"
                    found[relative] = (mode, path)
                else:
                    found[relative] = ("unsupported", path)
    return found


def verify_export(repo: Path, sha: str, dest: Path) -> int:
    """Raise on missing, extra, changed, or wrongly typed/mode-set files."""
    expected = _commit_files(repo, sha)
    actual = _extracted_files(dest)
    differences = []
    for path in sorted(expected.keys() | actual.keys()):
        if path not in expected:
            differences.append(f"extra: {path}")
        elif path not in actual:
            differences.append(f"missing: {path}")
        else:
            mode, oid = expected[path]
            actual_mode, extracted_path = actual[path]
            if actual_mode != mode:
                differences.append(f"mode/type differs: {path}")
            else:
                if mode == "120000":
                    link_target = os.fsencode(os.readlink(extracted_path))
                    actual_oid = _git(repo, "hash-object", "--stdin", input_bytes=link_target).stdout.decode().strip()
                else:
                    actual_oid = _git(repo, "hash-object", "--no-filters", "--", str(extracted_path)).stdout.decode().strip()
                if actual_oid != oid:
                    differences.append(f"content differs: {path}")
        if len(differences) >= 5:
            break
    if differences:
        raise ExportError("export verification failed: " + "; ".join(differences))
    return len(expected)


def _reject_symlinked_destination(path: Path) -> None:
    for component in (*reversed(path.parents), path):
        if component.is_symlink():
            raise ExportError(f"destination contains a symlink: {component}")


def export_release_source(repo: Path, sha: str, dest_root: Path) -> tuple[Path, int]:
    if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        raise ExportError("commit SHA must be exactly 40 hexadecimal characters")
    try:
        object_type = _git(repo, "cat-file", "-t", sha).stdout.strip()
    except ExportError as exc:
        raise ExportError(f"named commit is unavailable: {exc}") from exc
    if object_type != b"commit":
        raise ExportError(f"named object is not a commit: {sha}")
    dest_root = Path(os.path.abspath(dest_root.expanduser()))
    dest = dest_root / f"{repo.resolve().name}-release-{sha[:8]}-{date.today():%Y%m%d}" / "source"
    _reject_symlinked_destination(dest.parent)
    try:
        dest.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise ExportError(f"destination already exists: {dest}") from exc
    _reject_symlinked_destination(dest)

    archive = subprocess.Popen(
        ["git", "-C", str(repo), "archive", sha], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    assert archive.stdout is not None
    unpack = subprocess.run(["tar", "-x", "-k", "-C", str(dest)], stdin=archive.stdout, capture_output=True)
    archive.stdout.close()
    _, archive_stderr = archive.communicate()
    if archive.returncode or unpack.returncode:
        detail = (archive_stderr + unpack.stderr).decode(errors="replace").strip()
        raise ExportError(f"archive extraction failed: {detail or 'git or tar exited non-zero'}")
    return dest, verify_export(repo, sha, dest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_path", type=Path)
    parser.add_argument("sha")
    parser.add_argument("--dest-root", type=Path,
                        default=Path(os.environ.get("ATELES_WORK_DIR") or "~/.ateles-work"))
    args = parser.parse_args(argv)
    try:
        dest, count = export_release_source(args.repo_path, args.sha, args.dest_root)
    except (ExportError, OSError) as exc:
        print(f"export_release_source: {exc}", file=sys.stderr)
        return 1
    print(dest)
    print(args.sha)
    print(count)
    return 0


if __name__ == "__main__":
    sys.exit(main())
