"""Meeting-skill switch: analyze-meeting by default, process-meeting opt-in."""
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import sys
_ROOT = Path(__file__).resolve().parents[3]
for directory in (_ROOT, _ROOT / 'execution/scripts', Path(__file__).parent):
    sys.path.insert(0, str(directory))
import tyto  # noqa: E402

RECORDING = '20261220 1000 remote.m4a'


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A recording dir, stub skill files, and a captured claude launch."""
    rec_dir = tmp_path / 'recordings'
    rec_dir.mkdir()
    recording = rec_dir / RECORDING
    recording.write_bytes(b'fixture audio')
    skills = tmp_path / 'skills'
    skills.mkdir()
    analyze = skills / 'analyze.md'
    analyze.write_text('ANALYZE SKILL BODY\n', encoding='utf-8')
    process = skills / 'process.md'
    process.write_text('PROCESS SKILL BODY\n', encoding='utf-8')
    feedback = skills / 'feedback.md'
    feedback.write_text('FEEDBACK SKILL BODY\n', encoding='utf-8')
    monkeypatch.setattr(tyto, 'ANALYZE_MEETING_SKILL_PATH', analyze)
    monkeypatch.setattr(tyto, 'PROCESS_MEETING_SKILL_PATH', process)
    monkeypatch.setattr(tyto, 'ANALYZE_NEOTOMA_SKILL_PATH', feedback)
    monkeypatch.delenv('TYTO_MEETING_SKILL', raising=False)
    monkeypatch.setattr(tyto, '_find_claude_bin', lambda: '/usr/bin/claude')
    monkeypatch.setattr(
        tyto.claude_launch, 'job_launch', lambda *a, **k: (['claude', '--print'], {})
    )
    prompts = []

    def fake_run(cmd, input=None, **kwargs):
        prompts.append(input)
        return SimpleNamespace(returncode=0, stdout='done\n', stderr='')

    monkeypatch.setattr(tyto.subprocess, 'run', fake_run)
    return SimpleNamespace(recording=recording, process=process, prompts=prompts)


def run(rig):
    tyto._run_analysis(rig.recording, 'ent_fixture', MagicMock())
    assert len(rig.prompts) == 1
    return rig.prompts[0]


def test_default_runs_analyze_meeting(rig):
    assert tyto.meeting_skill_for(rig.recording) == 'analyze-meeting'
    prompt = run(rig)
    assert 'ANALYZE SKILL BODY' in prompt and 'PROCESS SKILL BODY' not in prompt
    assert '/analyze-meeting ent_fixture' in prompt
    assert '/process-meeting' not in prompt


def test_setting_process_meeting_runs_process_meeting(rig, monkeypatch):
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'process-meeting')
    prompt = run(rig)
    assert 'PROCESS SKILL BODY' in prompt and 'ANALYZE SKILL BODY' not in prompt
    assert '/process-meeting ent_fixture' in prompt
    assert '/analyze-meeting' not in prompt
    assert 'Recording timestamp: 2026-12-20T10:00 UTC' in prompt
    assert 'WORKDIR/tmp' in prompt and 'TMPDIR' in prompt


@pytest.mark.parametrize('value', ['Process-Meeting', 'process-meeting ', 'bogus'])
def test_unknown_setting_runs_analyze_meeting_and_warns(rig, monkeypatch, caplog, value):
    monkeypatch.setenv('TYTO_MEETING_SKILL', value)
    with caplog.at_level(logging.WARNING):
        prompt = run(rig)
    assert '/analyze-meeting ent_fixture' in prompt
    assert 'PROCESS SKILL BODY' not in prompt
    assert any('Unknown TYTO_MEETING_SKILL' in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize('value', ['', 'analyze-meeting'])
def test_empty_or_explicit_default_does_not_warn(rig, monkeypatch, caplog, value):
    monkeypatch.setenv('TYTO_MEETING_SKILL', value)
    with caplog.at_level(logging.WARNING):
        prompt = run(rig)
    assert '/analyze-meeting ent_fixture' in prompt
    assert not any('Unknown TYTO_MEETING_SKILL' in r.getMessage() for r in caplog.records)


def test_marker_beside_recording_runs_process_meeting_without_setting(rig):
    (rig.recording.parent / '20261220 1000 remote.use-process-meeting').touch()
    assert tyto.meeting_skill_for(rig.recording) == 'process-meeting'
    prompt = run(rig)
    assert '/process-meeting ent_fixture' in prompt
    assert 'PROCESS SKILL BODY' in prompt


def test_marker_for_another_stem_does_nothing(rig):
    (rig.recording.parent / '20261220 1100 remote.use-process-meeting').touch()
    assert tyto.meeting_skill_for(rig.recording) == 'analyze-meeting'
    assert '/analyze-meeting ent_fixture' in run(rig)


def test_marker_beats_analyze_setting_in_opt_in_direction(rig, monkeypatch):
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'analyze-meeting')
    (rig.recording.parent / '20261220 1000 remote.use-process-meeting').touch()
    assert '/process-meeting ent_fixture' in run(rig)


def test_missing_process_meeting_skill_falls_back_to_analyze(rig, monkeypatch, caplog):
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'process-meeting')
    rig.process.unlink()
    with caplog.at_level(logging.WARNING):
        prompt = run(rig)
    assert '/analyze-meeting ent_fixture' in prompt
    assert 'ANALYZE SKILL BODY' in prompt
    assert any('falling back to analyze-meeting' in r.getMessage() for r in caplog.records)


def test_log_lines_name_the_chosen_skill(rig, monkeypatch, caplog):
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'process-meeting')
    with caplog.at_level(logging.INFO):
        run(rig)
    messages = [r.getMessage() for r in caplog.records]
    assert any('(/process-meeting)' in m and 'Running' in m for m in messages)
    assert any('(/process-meeting) complete' in m for m in messages)


def test_analyze_prompt_keeps_feedback_addon_and_back_to_back(rig):
    prompt = run(rig)
    assert '# Supplementary skill: /analyze-neotoma-feedback' in prompt
    assert 'FEEDBACK SKILL BODY' in prompt
    assert 'Back-to-back meeting detection' in prompt
    assert 'running the standard /analyze-meeting steps' in prompt
    assert prompt.index('ANALYZE SKILL BODY') < prompt.index('FEEDBACK SKILL BODY')


def test_process_prompt_omits_analyze_addons(rig, monkeypatch):
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'process-meeting')
    prompt = run(rig)
    assert 'FEEDBACK SKILL BODY' not in prompt
    assert 'Back-to-back meeting detection' not in prompt


@pytest.mark.parametrize('name', [tyto.MEETING_SKILL_SETTING, 'TYTO_PROCESS_MEETING_SKILL'])
def test_meeting_skill_settings_survive_scrubbing_and_plist_rendering(name):
    """Both settings are declared, so a plist may set them and tests keep them.
    TYTO_MEETING_SKILL is read through a constant, which the source scan in
    test_pytest_env_scrub.py cannot see, so it is pinned here by name."""
    from lib import environment_allowlist as allow

    assert name in allow.ALLOWED_ENVIRONMENT_NAMES
    assert allow.is_allowed_environment_name(name)
