#!/usr/bin/env python3
"""The credential-read guard must import on the oldest Python a session may start hooks with (3.9).

settings.json runs the hook as plain `python3`. A session started from an environment where `python3`
is the system 3.9 hit `TypeError: unsupported operand type(s) for |` at import (a `str | None` return
annotation evaluated at definition time), the hook exited non-blocking, and the guard was silently off.
`from __future__ import annotations` makes annotations lazy. These tests keep it that way.
"""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent / "credential_read_guard.py"


def _annotations_use_bitor(tree: ast.AST) -> list[int]:
    def has_bitor(node):
        return node is not None and any(isinstance(x, ast.BinOp) and isinstance(x.op, ast.BitOr) for x in ast.walk(node))

    lines: list[int] = []
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = n.args.posonlyargs + n.args.args + n.args.kwonlyargs
            args += [a for a in (n.args.vararg, n.args.kwarg) if a]
            if has_bitor(n.returns) or any(has_bitor(a.annotation) for a in args):
                lines.append(n.lineno)
        elif isinstance(n, ast.AnnAssign) and has_bitor(n.annotation):
            lines.append(n.lineno)
    return lines


def test_future_annotations_present_whenever_annotations_use_a_union():
    tree = ast.parse(HOOK.read_text())
    has_future = any(
        isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
        for n in tree.body
    )
    uses = _annotations_use_bitor(tree)
    assert has_future or not uses, f"annotations use X | Y without the __future__ import (lines {uses[:5]})"


def test_the_scan_can_fail():
    bad = ast.parse("def f(a: list) -> str | None:\n    return None\n")
    assert _annotations_use_bitor(bad) == [1]


def _py39() -> str | None:
    for cand in ("/usr/bin/python3", shutil.which("python3.9")):
        if not cand or not Path(cand).exists():
            continue
        out = subprocess.run([cand, "-c", "import sys; print(sys.version_info[:2])"], capture_output=True, text=True)
        if out.returncode == 0 and out.stdout.strip() == "(3, 9)":
            return cand
    return None


def _run(py: str, command: str, cwd: str) -> subprocess.CompletedProcess:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    return subprocess.run([py, str(HOOK)], input=payload, capture_output=True, text=True, cwd=cwd, timeout=60)


@pytest.mark.skipif(_py39() is None, reason="no Python 3.9 interpreter on this machine; the AST test above still runs")
def test_hook_imports_and_still_denies_on_python_39():
    py = _py39()
    with tempfile.TemporaryDirectory() as tmp:
        ok = _run(py, "echo hi", tmp)
        assert ok.returncode == 0 and "Traceback" not in ok.stderr, ok.stderr[-400:]
        fake = Path(tmp) / ".env"
        fake.write_text("FAKE_NAME=not-a-real-value\n")
        denied = _run(py, f"cat {fake}", tmp)
        assert denied.returncode != 0 or "Refused" in denied.stdout + denied.stderr, "guard did not deny on Python 3.9"
        assert "Traceback" not in denied.stderr
