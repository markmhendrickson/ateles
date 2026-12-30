"""Conservative path scope for the RC daemon restart decision."""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Iterable


def _safe_path(path: str) -> bool:
    if not path or path.startswith(("/", "\\")) or "\\" in path:
        return False
    if any(part in ("", ".", "..") for part in path.split("/")):
        return False
    # Git paths with control characters or undecodable bytes are not a safe
    # basis for skipping a restart. ASCII also avoids Unicode normalization
    # mismatches between the checkout and Python's path comparisons.
    return all(32 <= ord(char) <= 126 for char in path)


def _is_unloaded(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    if name.startswith("requirements") or name.endswith((".lock", "-lock.json")):
        return False
    if path.startswith(("execution/daemons/", "lib/daemon_runtime/")):
        return False
    if path.startswith("lib/"):
        return path.startswith("lib/workflow_engine/")
    if path.startswith("execution/"):
        return name.startswith("test_") and name.endswith(".py")
    if path.startswith("deploy/"):
        return False
    if path.startswith("docs/"):
        return True
    if path.startswith(".claude/skills/"):
        return True
    if path.startswith(".github/"):
        return not path.startswith(".github/workflows/")
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if path.endswith(".md"):
        return True
    return False


def classify(changed_paths: Iterable[str]) -> str:
    """Return no_restart only for a nonempty set of known unloaded paths."""
    seen = False
    try:
        for path in changed_paths:
            seen = True
            if not isinstance(path, str) or not _safe_path(path) or not _is_unloaded(path):
                return "restart"
    except Exception:
        return "restart"
    return "no_restart" if seen else "restart"


def classify_git_diff(raw: bytes) -> str:
    """Classify git diff --name-status -z output, including both rename ends."""
    if not raw or not raw.endswith(b"\0"):
        return "restart"
    fields = raw[:-1].split(b"\0")
    paths = []
    index = 0
    try:
        while index < len(fields):
            status = fields[index].decode("ascii")
            index += 1
            if status in {"A", "M", "D", "T"}:
                count = 1
            elif status.startswith(("R", "C")) and status[1:].isdigit():
                count = 2
            else:
                return "restart"
            if index + count > len(fields):
                return "restart"
            paths.extend(field.decode("utf-8") for field in fields[index:index + count])
            index += count
    except (UnicodeDecodeError, IndexError):
        return "restart"
    return classify(paths)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--pr-files", action="store_true", help="read one changed path per line")
    source.add_argument("--git-diff", nargs=2, metavar=("OLD", "NEW"))
    args = parser.parse_args()
    if args.pr_files:
        try:
            paths = sys.stdin.buffer.read().decode("utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            print("restart")
            return 0
        result = classify(paths)
    else:
        try:
            diff = subprocess.run(
                ["git", "diff", "--name-status", "-z", "--find-renames", "--no-ext-diff",
                 args.git_diff[0], args.git_diff[1]],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
            )
        except (OSError, subprocess.CalledProcessError):
            return 1
        result = classify_git_diff(diff.stdout)
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
