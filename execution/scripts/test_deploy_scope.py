"""Scope checks for the RC daemon deploy fast path."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent.parent
sys.path.insert(0, str(SCRIPTS))


@pytest.mark.parametrize(("paths", "expected"), [
    (["docs/guide.txt", "docs/guide.md"], "no_restart"),
    (["execution/scripts/test_example.py"], "no_restart"),
    (["scripts/test_example.py"], "no_restart"),
    (["lib/workflow_engine/engine.py"], "no_restart"),
    (["lib/workflow_engine/engine.py", "execution/daemons/apis/main.py"], "restart"),
    (["deploy/config.py"], "restart"),
    (["execution/scripts/daemon-requirements.txt"], "restart"),
    (["docs/requirements.txt"], "restart"),
    (["docs/uv.lock"], "restart"),
    ([], "restart"),
    (["docs/../execution/daemons/apis/main.py"], "restart"),
    (["/docs/guide.md"], "restart"),
    ([".github/workflows/ateles-release.yml"], "restart"),
    (["execution/scripts/conftest.py"], "restart"),
    (["docs/guide.md", "execution/daemons/apis/main.py"], "restart"),
])
def test_classify(paths, expected):
    from deploy_scope import classify

    assert classify(paths) == expected


def test_git_diff_rename_into_runtime_requires_restart():
    from deploy_scope import classify_git_diff

    assert classify_git_diff(b"R100\0docs/old.md\0execution/daemons/apis/new.py\0") == "restart"


def test_git_diff_rejects_malformed_and_non_utf8():
    from deploy_scope import classify_git_diff

    assert classify_git_diff(b"M\0docs/ok.md") == "restart"
    assert classify_git_diff(b"M\0docs/\xff.md\0") == "restart"


def test_pr_files_cli_uses_same_rule():
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / "deploy_scope.py"), "--pr-files"],
        input="docs/guide.md\nlib/workflow_engine/engine.py\n",
        capture_output=True, text=True, check=True,
    )
    assert result.stdout == "no_restart\n"


def test_workflow_engine_has_no_runtime_imports_outside_package():
    from deploy_scope import classify

    assert classify(["lib/workflow_engine/engine.py"]) == "no_restart"
    offenders = []
    for path in ROOT.rglob("*.py"):
        relative = path.relative_to(ROOT)
        if relative.parts[0] == "lib" and relative.parts[1:2] == ("workflow_engine",):
            continue
        if path.name.startswith("test_") or "tests" in relative.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(relative))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
                if node.module == "lib" and any(alias.name == "workflow_engine"
                                                for alias in node.names):
                    offenders.append(str(relative))
            else:
                continue
            if any(name == "lib.workflow_engine" or name.startswith("lib.workflow_engine.")
                   or name == "workflow_engine" or name.startswith("workflow_engine.")
                   for name in names):
                offenders.append(str(relative))
    assert offenders == []
