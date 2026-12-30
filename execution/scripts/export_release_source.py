#!/usr/bin/env python3
"""Export the exact raw blob tree of one Git commit into a fresh source folder."""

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


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _git(
    repo: Path, *args: str, input_bytes: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], input=input_bytes, capture_output=True
    )
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        raise ExportError(f"git {args[0]} failed: {detail or result.returncode}")
    return result


def _path_parts(path: str) -> list[str]:
    parts = path.split("/")
    if path.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise ExportError(f"invalid tree path: {path}")
    return parts


def _commit_files(repo: Path, sha: str) -> dict[str, tuple[str, str]]:
    files = {}
    for entry in _git(repo, "ls-tree", "-r", "-z", sha).stdout.split(b"\0"):
        if not entry:
            continue
        metadata, raw_path = entry.split(b"\t", 1)
        mode, kind, oid = metadata.decode("ascii").split(" ")
        path = os.fsdecode(raw_path)
        _path_parts(path)
        if kind != "blob" or mode not in ("100644", "100755"):
            raise ExportError(f"unsupported tree entry {mode} {kind}: {path}")
        files[path] = (mode, oid)
    return files


def _open_directory(
    path: Path, *, create: bool = False, exclusive_leaf: bool = False
) -> int:
    """Walk an absolute path from the root, retaining only directory descriptors."""
    parts = [part for part in os.path.abspath(path).split("/") if part]
    fd = os.open("/", _DIRECTORY_FLAGS)
    try:
        for index, name in enumerate(parts):
            if create:
                try:
                    os.mkdir(name, dir_fd=fd)
                except FileExistsError:
                    if exclusive_leaf and index == len(parts) - 1:
                        raise ExportError(
                            f"destination already exists: {path}"
                        ) from None
            try:
                next_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=fd)
            except OSError as exc:
                raise ExportError(
                    f"destination contains a symlink or non-directory: {name}"
                ) from exc
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _child_directory(parent_fd: int, name: str, *, create: bool = False) -> int:
    if create:
        try:
            os.mkdir(name, dir_fd=parent_fd)
        except FileExistsError:
            pass
    return os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)


def _read_file(parent_fd: int, name: str) -> tuple[str, bytes]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ExportError(f"non-file entry: {name}")
        chunks = []
        while chunk := os.read(fd, 1024 * 1024):
            chunks.append(chunk)
        return ("100755" if info.st_mode & 0o111 else "100644", b"".join(chunks))
    finally:
        os.close(fd)


def _written_files(root_fd: int) -> dict[str, tuple[str, bytes]]:
    found = {}

    def scan(directory_fd: int, prefix: str = "") -> None:
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                name = entry.name
                relative = prefix + name
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child_fd = _child_directory(directory_fd, name)
                    try:
                        scan(child_fd, relative + "/")
                    finally:
                        os.close(child_fd)
                elif stat.S_ISREG(info.st_mode):
                    found[relative] = _read_file(directory_fd, name)
                else:
                    raise ExportError(f"unsupported written entry: {relative}")

    scan(root_fd)
    return found


def _verify_fd(repo: Path, expected: dict[str, tuple[str, str]], root_fd: int) -> int:
    actual = _written_files(root_fd)
    differences = []
    for path in sorted(expected.keys() | actual.keys()):
        if path not in expected:
            differences.append(f"extra: {path}")
        elif path not in actual:
            differences.append(f"missing: {path}")
        else:
            mode, oid = expected[path]
            actual_mode, content = actual[path]
            if actual_mode != mode:
                differences.append(f"mode/type differs: {path}")
            elif (
                _git(repo, "hash-object", "--stdin", input_bytes=content)
                .stdout.decode()
                .strip()
                != oid
            ):
                differences.append(f"content differs: {path}")
        if len(differences) >= 5:
            break
    if differences:
        raise ExportError("export verification failed: " + "; ".join(differences))
    return len(expected)


def verify_export(repo: Path, sha: str, dest: Path) -> int:
    """Raise on missing, extra, changed, or wrongly typed/mode-set files."""
    expected = _commit_files(repo, sha)
    root_fd = _open_directory(dest)
    try:
        return _verify_fd(repo, expected, root_fd)
    finally:
        os.close(root_fd)


def _before_first_write() -> None:
    """A hook for checking that an opened destination stays bound to its inode."""


def export_release_source(repo: Path, sha: str, dest_root: Path) -> tuple[Path, int]:
    if not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        raise ExportError("commit SHA must be exactly 40 hexadecimal characters")
    try:
        object_type = _git(repo, "cat-file", "-t", sha).stdout.strip()
    except ExportError as exc:
        raise ExportError(f"named commit is unavailable: {exc}") from exc
    if object_type != b"commit":
        raise ExportError(f"named object is not a commit: {sha}")
    expected = _commit_files(repo, sha)
    dest_root = Path(os.path.abspath(dest_root.expanduser()))
    dest = (
        dest_root
        / f"{repo.resolve().name}-release-{sha[:8]}-{date.today():%Y%m%d}"
        / "source"
    )
    root_fd = _open_directory(dest, create=True, exclusive_leaf=True)
    try:
        _before_first_write()
        for path, (mode, oid) in expected.items():
            parts = _path_parts(path)
            directory_fd = os.dup(root_fd)
            try:
                for part in parts[:-1]:
                    next_fd = _child_directory(directory_fd, part, create=True)
                    os.close(directory_fd)
                    directory_fd = next_fd
                content = _git(repo, "cat-file", "blob", oid).stdout
                file_fd = os.open(
                    parts[-1],
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                    0o755 if mode == "100755" else 0o644,
                    dir_fd=directory_fd,
                )
                try:
                    os.fchmod(file_fd, 0o755 if mode == "100755" else 0o644)
                    view = memoryview(content)
                    while view:
                        written = os.write(file_fd, view)
                        if written == 0:
                            raise ExportError(f"short write: {path}")
                        view = view[written:]
                finally:
                    os.close(file_fd)
            finally:
                os.close(directory_fd)
        return dest, _verify_fd(repo, expected, root_fd)
    finally:
        os.close(root_fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo_path", type=Path)
    parser.add_argument("sha")
    parser.add_argument(
        "--dest-root",
        type=Path,
        default=Path(os.environ.get("ATELES_WORK_DIR") or "~/.ateles-work"),
    )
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
