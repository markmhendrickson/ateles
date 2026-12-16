"""Evals for Tyto's process-meeting skill path, prompt contract and fallback switch.

Production path resolution in tyto.py is already correct; these tests lock the
default/legacy/alias/missing behaviour and assert the assembled Claude prompt
does not ask for Gmail draft staging.
"""

from __future__ import annotations

import importlib
import logging
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_DAEMON_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _DAEMON_DIR.parent.parent.parent
for _p in (str(_REPO_ROOT), str(_DAEMON_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import tyto  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_signing_identity(monkeypatch):
    monkeypatch.setattr(
        tyto,
        "agent_identity",
        lambda _name: {
            "key": "/fixture/tyto.jwk.json",
            "sub": "tyto@ateles-swarm",
            "kid": "fixture",
        },
        raising=False,
    )
    monkeypatch.setattr(tyto, "_verify_transcription_cli_runtime", lambda _env: None)
    monkeypatch.delenv("ATELES_MEETING_PIPELINE", raising=False)


def _reload_tyto_with_env(monkeypatch, **env: str | None):
    """Re-import tyto after clearing/setting skill-path env vars."""
    for key in ("TYTO_PROCESS_MEETING_SKILL", "TYTO_ANALYZE_MEETING_SKILL"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    return importlib.reload(tyto)


def test_default_process_meeting_skill_path(monkeypatch):
    mod = _reload_tyto_with_env(monkeypatch)
    expected = mod._REPO_ROOT / ".claude" / "skills" / "process-meeting" / "SKILL.md"
    assert mod.PROCESS_MEETING_SKILL_PATH == expected
    assert str(mod.PROCESS_MEETING_SKILL_PATH).endswith(
        ".claude/skills/process-meeting/SKILL.md"
    )


def test_legacy_analyze_meeting_env_wins_when_new_unset(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy-skill.md"
    legacy.write_text("# legacy")
    mod = _reload_tyto_with_env(monkeypatch, TYTO_ANALYZE_MEETING_SKILL=str(legacy))
    assert mod.PROCESS_MEETING_SKILL_PATH == legacy


def test_legacy_env_pointing_at_the_stub_is_ignored(tmp_path, monkeypatch):
    stub = tmp_path / "analyze-meeting" / "SKILL.md"
    stub.parent.mkdir()
    stub.write_text("# forwarding stub")
    mod = _reload_tyto_with_env(monkeypatch, TYTO_ANALYZE_MEETING_SKILL=str(stub))
    expected = mod._REPO_ROOT / ".claude" / "skills" / "process-meeting" / "SKILL.md"
    assert mod.PROCESS_MEETING_SKILL_PATH == expected


def test_analyze_alias_is_process_meeting_path(monkeypatch):
    mod = _reload_tyto_with_env(monkeypatch)
    assert mod.ANALYZE_MEETING_SKILL_PATH is mod.PROCESS_MEETING_SKILL_PATH


def test_missing_skill_warns_and_returns_without_subprocess(tmp_path, monkeypatch, caplog):
    missing = tmp_path / "missing-skill.md"
    monkeypatch.setattr(tyto, "PROCESS_MEETING_SKILL_PATH", missing)
    monkeypatch.setattr(tyto, "ANALYZE_MEETING_SKILL_PATH", missing)
    monkeypatch.setattr(tyto, "_find_claude_bin", lambda: "/usr/bin/claude")
    run = MagicMock()
    monkeypatch.setattr(tyto.subprocess, "run", run)
    notifier = MagicMock()

    with caplog.at_level(logging.WARNING):
        tyto._run_analysis(tmp_path / "20260101 1200 remote.mp4", None, notifier)

    assert run.call_count == 0
    assert any("process-meeting skill not found" in r.message for r in caplog.records)


def test_run_analysis_prompt_has_process_meeting_not_gmail_drafts(tmp_path, monkeypatch):
    skill = tmp_path / "SKILL.md"
    skill.write_text("# process-meeting fixture\n")
    monkeypatch.setattr(tyto, "PROCESS_MEETING_SKILL_PATH", skill)
    monkeypatch.setattr(tyto, "ANALYZE_MEETING_SKILL_PATH", skill)
    # Avoid injecting the real analyze-neotoma-feedback body into the prompt.
    monkeypatch.setattr(tyto, "ANALYZE_NEOTOMA_SKILL_PATH", tmp_path / "absent.md")
    monkeypatch.setattr(tyto, "_find_claude_bin", lambda: "/usr/bin/claude")

    captured: dict[str, str] = {}

    def _fake_run(cmd, input=None, **kwargs):
        captured["prompt"] = input or ""
        return MagicMock(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(tyto.subprocess, "run", _fake_run)
    notifier = MagicMock()

    tyto._run_analysis(tmp_path / "20260101 1200 remote.mp4", "ent_fixture", notifier)

    prompt = captured["prompt"]
    assert "/process-meeting" in prompt
    assert "stage Gmail recap drafts" not in prompt
    assert "gws gmail draft" not in prompt.lower()


def _capture_launch(tmp_path, monkeypatch):
    """Point both skill paths at fixtures and capture the prompt, tool grant
    and timeout _run_analysis hands to the claude subprocess."""
    process = tmp_path / "process-SKILL.md"
    process.write_text("# process-meeting fixture\n")
    legacy = tmp_path / "legacy_pipeline.md"
    legacy.write_text("# legacy analyze-meeting fixture\n")
    monkeypatch.setattr(tyto, "PROCESS_MEETING_SKILL_PATH", process)
    monkeypatch.setattr(tyto, "LEGACY_MEETING_SKILL_PATH", legacy)
    monkeypatch.setattr(tyto, "ANALYZE_NEOTOMA_SKILL_PATH", tmp_path / "absent.md")
    monkeypatch.setattr(tyto, "_find_claude_bin", lambda: "/usr/bin/claude")

    captured: dict = {}

    def _fake_launch(claude_bin, allowed, **kwargs):
        captured["allowed"] = tuple(allowed)
        return ["claude"], {}

    def _fake_run(cmd, input=None, timeout=None, **kwargs):
        captured["prompt"] = input or ""
        captured["timeout"] = timeout
        return MagicMock(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(tyto.claude_launch, "job_launch", _fake_launch)
    monkeypatch.setattr(tyto.subprocess, "run", _fake_run)
    tyto._run_analysis(tmp_path / "20260101 1200 remote.mp4", "ent_fixture", MagicMock())
    return captured


def test_default_runs_process_meeting_without_gmail_grant(tmp_path, monkeypatch):
    captured = _capture_launch(tmp_path, monkeypatch)

    assert "# process-meeting fixture" in captured["prompt"]
    assert "# legacy analyze-meeting fixture" not in captured["prompt"]
    assert "/process-meeting --no-research ent_fixture" in captured["prompt"]
    assert not any("gmail" in rule for rule in captured["allowed"])
    assert captured["timeout"] == tyto.ANALYSIS_TIMEOUT_SECS["process-meeting"]


def test_switch_falls_back_to_legacy_analyze_meeting(tmp_path, monkeypatch):
    monkeypatch.setenv("ATELES_MEETING_PIPELINE", "analyze-meeting")
    captured = _capture_launch(tmp_path, monkeypatch)

    assert "# legacy analyze-meeting fixture" in captured["prompt"]
    assert "# process-meeting fixture" not in captured["prompt"]
    assert "/analyze-meeting --legacy ent_fixture" in captured["prompt"]
    assert "Bash(gws gmail users drafts create:*)" in captured["allowed"]
    assert captured["timeout"] == tyto.ANALYSIS_TIMEOUT_SECS["analyze-meeting"]


def test_unrecognized_switch_value_uses_process_meeting(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("ATELES_MEETING_PIPELINE", "analyse-meeting")
    with caplog.at_level(logging.ERROR):
        captured = _capture_launch(tmp_path, monkeypatch)

    assert "/process-meeting --no-research ent_fixture" in captured["prompt"]
    assert not any("gmail" in rule for rule in captured["allowed"])
    assert any("ATELES_MEETING_PIPELINE" in r.message for r in caplog.records)


def test_default_skill_files_exist_for_both_pipelines(monkeypatch):
    """The switch is only real if both default paths resolve in the checkout:
    process-meeting for the default, and the legacy pipeline text that the
    analyze-meeting stub no longer carries."""
    mod = _reload_tyto_with_env(monkeypatch)
    assert mod.PROCESS_MEETING_SKILL_PATH.is_file()
    assert mod.LEGACY_MEETING_SKILL_PATH.is_file()
    legacy = mod.LEGACY_MEETING_SKILL_PATH.read_text(encoding="utf-8")
    stub = (mod._REPO_ROOT / ".claude" / "skills" / "analyze-meeting" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "## Step 1: Resolve source" in legacy
    assert "invoke `process-meeting`" in stub
    assert "references/legacy_pipeline.md" in stub
