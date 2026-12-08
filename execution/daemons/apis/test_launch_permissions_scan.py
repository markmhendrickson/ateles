"""No launch in the repo skips permission checks without a fixed tool list.

Also: a Claude command written out as a list must carry the isolation flags.

It reads source only, so it covers commands and flags written as literals.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]

SKIP_FLAGS = (
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "bypassPermissions",
    "--dangerously-bypass-approvals-and-sandbox",
    "--yolo",
    "--full-auto",
    "danger-full-access",
)
_CURSOR_MARKERS = {"cursor-agent", "--approve-mcps", "--trust"}
_OTHER_SUFFIXES = (".sh", ".yml", ".yaml", ".js", ".mjs", ".ts", ".json", ".toml", ".plist", ".tmpl")
_COMMENT_STARTS = ("#", "//", "*", "<!--")
_PRUNE = {".git", "node_modules", ".venv", "venv", "worktrees", "__pycache__", "dist"}

# Launches pending follow-up: one occurrence each.
PENDING_FOLLOW_UP = (
    "execution/daemons/monedula/handlers/btc_transfer.py",
    "execution/daemons/phoenicurus-release/prepare.py",
)

# (path, flag) -> (how many, why it stays). A new occurrence changes the count.
SKIP_EXEMPTIONS: dict[tuple[str, str], tuple[int, str]] = {
    **{(path, SKIP_FLAGS[0]): (1, "pending follow-up") for path in PENDING_FOLLOW_UP},
    ("execution/daemons/apis/skill_runner.py", "danger-full-access"):
        (1, "Codex only, and only inside a probed outer sandbox"),
    ("execution/daemons/apis/skill_runner.py", "--force"):
        (1, "Cursor run with an isolated home"),
    ("execution/scripts/harness_lens_runner.py", "danger-full-access"):
        (2, "dry-run preview of the sandboxed Codex command"),
    ("execution/scripts/harness_lens_runner.py", "--force"):
        (1, "dry-run preview of the Cursor command"),
}
# path -> (how many, why a written-out Claude command carries no isolation here)
ISOLATION_EXEMPTIONS: dict[str, tuple[int, str]] = {
    **{path: (1, "pending follow-up") for path in PENDING_FOLLOW_UP},
    "execution/daemons/apis/skill_runner.py": (1, "flags are appended after the list"),
    "execution/scripts/harness_lens_runner.py": (1, "dry-run preview, never executed"),
}


def _files() -> list[str]:
    listed = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files"], capture_output=True, text=True
    )
    if listed.returncode == 0 and listed.stdout.strip():
        names = listed.stdout.splitlines()
    else:
        names = []
        for base, dirs, files in os.walk(REPO_ROOT):
            dirs[:] = [d for d in dirs if d not in _PRUNE]
            names += [os.path.relpath(os.path.join(base, f), REPO_ROOT) for f in files]
    return [
        name for name in names
        if not re.search(r"(^|/)(test_[^/]*|[^/]*\.test\.[a-z]+|tests?|fixtures|docs)(/|$)", name)
        and (REPO_ROOT / name).is_file()
    ]


def _elements(node: ast.AST):
    """String constants an argv literal can contribute, through conditionals."""
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            yield child.value


def _fixed_tool_list(sequence: ast.List | ast.Tuple) -> bool:
    for flag, value in zip(sequence.elts, sequence.elts[1:]):
        if isinstance(flag, ast.Constant) and flag.value == "--tools":
            return (
                isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and value.value not in ("default", "*")
            )
    return False


def _is_skip(value: str) -> str:
    text = value.strip()
    for flag in SKIP_FLAGS:
        if text == flag or text.startswith(f"{flag}="):
            return flag
        if re.match(r"(claude|codex|cursor-agent)\s", text) and flag in text.split():
            return flag
    return ""


def _python_skips(tree: ast.AST) -> list[tuple[str, int]]:
    bounded: set[int] = set()
    cursor_force: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple)):
            continue
        if _fixed_tool_list(node):
            bounded.update(id(child) for child in ast.walk(node))
        strings = set(_elements(node))
        # Lists only: a tuple around the argv would count the same flag twice.
        if isinstance(node, ast.List) and "--force" in strings and strings & _CURSOR_MARKERS:
            cursor_force.append(("--force", node.lineno))
    found = [
        (_is_skip(node.value), node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and _is_skip(node.value) and id(node) not in bounded
    ]
    return found + cursor_force


def _text_skips(text: str) -> list[tuple[str, int]]:
    return [
        (flag, number)
        for number, line in enumerate(text.splitlines(), 1)
        if not line.strip().startswith(_COMMENT_STARTS)
        for flag in SKIP_FLAGS
        if re.search(rf"(?<![\w-]){re.escape(flag)}(?![\w-])", line)
    ]


def _unisolated_claude_lists(tree: ast.AST) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.List) or not node.elts:
            continue
        direct = {e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
        head = ast.unparse(node.elts[0]).lower()
        is_claude = "--print" in direct or ("-p" in direct and "claude" in head)
        if not is_claude or direct & _CURSOR_MARKERS:
            continue
        shared = any(
            isinstance(e, ast.Starred) and ast.unparse(e.value).endswith("ISOLATION_FLAGS")
            for e in node.elts
        )
        if "--strict-mcp-config" not in direct or not (shared or "--setting-sources" in direct):
            lines.append(node.lineno)
    return lines


def _parsed():
    for name in _files():
        if name.endswith(".py"):
            yield name, ast.parse((REPO_ROOT / name).read_bytes())


def test_no_launch_skips_permissions_without_a_fixed_tool_list():
    found: Counter = Counter()
    where: dict[tuple[str, str], list[int]] = {}
    hits = [(name, hit) for name, tree in _parsed() for hit in _python_skips(tree)]
    hits += [
        (name, hit)
        for name in _files()
        if name.endswith(_OTHER_SUFFIXES) or name.endswith("Dockerfile")
        for hit in _text_skips((REPO_ROOT / name).read_text(encoding="utf-8", errors="replace"))
    ]
    for name, (flag, line) in hits:
        found[(name, flag)] += 1
        where.setdefault((name, flag), []).append(line)
    unexpected = {
        f"{name}:{where[(name, flag)]} {flag}"
        for (name, flag), count in found.items()
        if count > SKIP_EXEMPTIONS.get((name, flag), (0, ""))[0]
    }
    assert not unexpected, (
        "permission checks skipped without a fixed --tools list:\n" + "\n".join(sorted(unexpected))
    )


def test_written_out_claude_commands_carry_the_isolation_flags():
    unexpected = [
        f"{name}:{lines}"
        for name, tree in _parsed()
        if len(lines := _unisolated_claude_lists(tree)) > ISOLATION_EXEMPTIONS.get(name, (0, ""))[0]
    ]
    assert not unexpected, "Claude launches without isolation:\n" + "\n".join(sorted(unexpected))


def test_the_scan_sees_a_planted_skip_and_accepts_a_fixed_list():
    skipped = ast.parse('run([claude, "--print", "--dangerously-skip-permissions", prompt])')
    bounded = ast.parse(
        'run([claude, "--print", "--dangerously-skip-permissions", "--tools", "Read"])'
    )
    broad = ast.parse('run([claude, "--tools", "default", "--permission-mode", "bypassPermissions"])')
    assert [flag for flag, _ in _python_skips(skipped)] == ["--dangerously-skip-permissions"]
    assert _python_skips(bounded) == []
    assert [flag for flag, _ in _python_skips(broad)] == ["bypassPermissions"]
    assert _text_skips("claude -p --dangerously-skip-permissions go") != []
    assert _unisolated_claude_lists(ast.parse('run([claude, "--print", prompt])')) == [1]


def test_every_exemption_still_names_something_real():
    for name in {path for path, _ in SKIP_EXEMPTIONS} | set(ISOLATION_EXEMPTIONS):
        assert (REPO_ROOT / name).is_file(), name
