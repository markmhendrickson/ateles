"""Meeting-skill switch: analyze-meeting by default, process-meeting opt-in.

Every uncertainty about the opt-in stops analysis for the recording; nothing
falls back to analyze-meeting. Launches go through the real argument-building
path; only the final process start is stubbed.
"""
import logging
import stat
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
    work_root = tmp_path / 'work'
    monkeypatch.setattr(tyto, 'PROCESS_MEETING_WORK_ROOT', work_root)
    prompts, launches = [], []

    def fake_run(cmd, input=None, env=None, **kwargs):
        prompts.append(input)
        launches.append(SimpleNamespace(cmd=cmd, env=env))
        return SimpleNamespace(returncode=0, stdout='done\n', stderr='')

    monkeypatch.setattr(tyto.subprocess, 'run', fake_run)
    return SimpleNamespace(
        recording=recording, process=process, prompts=prompts, launches=launches,
        work_root=work_root,
    )


def run(rig):
    tyto._run_analysis(rig.recording, 'ent_fixture', MagicMock())
    assert len(rig.prompts) == 1
    return rig.prompts[0]


def refused(rig, transcription='ent_fixture'):
    """Run analysis expecting a refusal: nothing launched, one blocker sent."""
    notifier = MagicMock()
    tyto._run_analysis(rig.recording, transcription, notifier)
    assert rig.prompts == [] and rig.launches == []
    assert notifier.send.call_count == 1
    message = notifier.send.call_args.args[0]
    assert notifier.send.call_args.kwargs['priority'] == tyto.Priority.BLOCKER
    assert '20261220 1000 remote' in message and '.m4a' not in message
    return message


def arg(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def mark(rig):
    (rig.recording.parent / '20261220 1000 remote.use-process-meeting').touch()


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
def test_unknown_setting_stops_analysis_and_launches_nothing(rig, monkeypatch, value):
    monkeypatch.setenv('TYTO_MEETING_SKILL', value)
    with pytest.raises(tyto.MeetingSkillUnknown):
        tyto.meeting_skill_for(rig.recording)
    message = refused(rig)
    assert 'policy unknown' in message and 'TYTO_MEETING_SKILL' in message


@pytest.mark.parametrize('value', ['', 'analyze-meeting'])
def test_empty_or_explicit_default_does_not_warn(rig, monkeypatch, caplog, value):
    monkeypatch.setenv('TYTO_MEETING_SKILL', value)
    with caplog.at_level(logging.WARNING):
        prompt = run(rig)
    assert '/analyze-meeting ent_fixture' in prompt
    assert not [r for r in caplog.records if r.name == tyto.log.name and r.levelno >= logging.WARNING]


def test_marker_beside_recording_runs_process_meeting_without_setting(rig):
    mark(rig)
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
    mark(rig)
    assert '/process-meeting ent_fixture' in run(rig)


@pytest.mark.parametrize('opt_in', ['marker', 'setting'])
def test_missing_process_meeting_skill_refuses_and_launches_nothing(rig, monkeypatch, opt_in):
    if opt_in == 'marker':
        mark(rig)
    else:
        monkeypatch.setenv('TYTO_MEETING_SKILL', 'process-meeting')
    rig.process.unlink()
    assert 'process-meeting skill unreadable' in refused(rig)


def test_unreadable_process_meeting_skill_refuses(rig):
    mark(rig)
    rig.process.unlink()
    rig.process.mkdir()  # reading a directory raises IsADirectoryError
    assert 'process-meeting skill unreadable' in refused(rig)


def test_unreadable_marker_stops_analysis(rig, monkeypatch):
    mark(rig)
    real_lstat = tyto.os.lstat

    def fake_lstat(path, *a, **k):
        if str(path).endswith('.use-process-meeting'):
            raise PermissionError(13, 'Permission denied')
        return real_lstat(path, *a, **k)

    monkeypatch.setattr(tyto.os, 'lstat', fake_lstat)
    with pytest.raises(tyto.MeetingSkillUnknown):
        tyto.meeting_skill_for(rig.recording)
    message = refused(rig)
    assert 'policy unknown' in message and 'PermissionError' in message


def marker_path(rig):
    return rig.recording.parent / '20261220 1000 remote.use-process-meeting'


def test_symlink_marker_to_regular_file_stops_analysis(rig, tmp_path):
    target = tmp_path / 'elsewhere'
    target.touch()
    marker_path(rig).symlink_to(target)
    assert 'symbolic link' in refused(rig)


def test_dangling_symlink_marker_stops_analysis(rig, tmp_path):
    marker_path(rig).symlink_to(tmp_path / 'missing')
    assert 'symbolic link' in refused(rig)


def test_symlink_loop_marker_stops_analysis(rig):
    marker_path(rig).symlink_to(marker_path(rig))
    assert 'symbolic link' in refused(rig)


def test_marker_parent_is_a_file_stops_analysis(tmp_path):
    # The recording's "folder" is a regular file: lstat raises
    # NotADirectoryError, which is not absence.
    blocker = tmp_path / 'not-a-dir'
    blocker.write_bytes(b'x')
    with pytest.raises(tyto.MeetingSkillUnknown, match='NotADirectoryError'):
        tyto.meeting_skill_for(blocker / RECORDING)


def test_marker_with_missing_folder_is_absent(tmp_path, monkeypatch):
    monkeypatch.delenv('TYTO_MEETING_SKILL', raising=False)
    assert tyto.meeting_skill_for(tmp_path / 'gone' / RECORDING) == 'analyze-meeting'


def test_regular_file_marker_opts_in(rig):
    mark(rig)
    assert tyto.meeting_skill_for(rig.recording) == 'process-meeting'


def test_setting_read_through_linked_settings_file_stops(rig, monkeypatch):
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'process-meeting')
    monkeypatch.setattr(tyto, '_ENV_LINKED_KEYS', {'TYTO_MEETING_SKILL'})
    assert 'read through a link' in refused(rig)


def test_unverified_settings_file_stops_when_process_env_lacks_setting(rig, monkeypatch):
    monkeypatch.setattr(tyto, '_ENV_UNVERIFIED_SOURCES', {'personal/.env'})
    monkeypatch.setattr(tyto, '_PROCESS_ENV_KEYS', frozenset())
    assert 'settings file could not be verified' in refused(rig)


def test_unverified_settings_file_ignored_when_process_env_sets_value(rig, monkeypatch):
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'analyze-meeting')
    monkeypatch.setattr(tyto, '_ENV_UNVERIFIED_SOURCES', {'personal/.env'})
    monkeypatch.setattr(tyto, '_PROCESS_ENV_KEYS', frozenset({'TYTO_MEETING_SKILL'}))
    assert '/analyze-meeting ent_fixture' in run(rig)


def _load_env_from(monkeypatch, home):
    for name in ('_ENV_UNVERIFIED_SOURCES', '_ENV_LINKED_KEYS'):
        monkeypatch.setattr(tyto, name, set())
    monkeypatch.setattr(tyto.Path, 'home', staticmethod(lambda: home))
    monkeypatch.delenv('TYTO_MEETING_SKILL', raising=False)
    tyto._load_env()


def test_load_env_marks_keys_from_linked_file(tmp_path, monkeypatch):
    real = tmp_path / 'real.env'
    real.write_text('TYTO_MEETING_SKILL=process-meeting\n', encoding='utf-8')
    (tmp_path / 'repos' / 'personal').mkdir(parents=True)
    (tmp_path / 'repos' / 'personal' / '.env').symlink_to(real)
    _load_env_from(monkeypatch, tmp_path)
    assert 'TYTO_MEETING_SKILL' in tyto._ENV_LINKED_KEYS


def test_load_env_marks_dangling_link_unverified(tmp_path, monkeypatch):
    (tmp_path / 'repos' / 'personal').mkdir(parents=True)
    (tmp_path / 'repos' / 'personal' / '.env').symlink_to(tmp_path / 'missing')
    _load_env_from(monkeypatch, tmp_path)
    assert tyto._ENV_UNVERIFIED_SOURCES == {'personal/.env'}


def test_load_env_absent_files_are_not_unverified(tmp_path, monkeypatch):
    _load_env_from(monkeypatch, tmp_path)
    assert tyto._ENV_UNVERIFIED_SOURCES == set() and tyto._ENV_LINKED_KEYS == set()


def test_symlinked_process_meeting_skill_refuses(rig, tmp_path):
    mark(rig)
    real = tmp_path / 'real-skill.md'
    real.write_text('PROCESS SKILL BODY\n', encoding='utf-8')
    rig.process.unlink()
    rig.process.symlink_to(real)
    assert 'process-meeting skill unreadable' in refused(rig)


def test_symlinked_work_root_refuses(rig, tmp_path):
    mark(rig)
    real = tmp_path / 'real-root'
    real.mkdir(mode=0o700)
    rig.work_root.symlink_to(real)
    assert 'working folder not verified' in refused(rig)
    assert list(real.iterdir()) == []


def test_work_root_that_is_a_file_refuses(rig):
    mark(rig)
    rig.work_root.write_bytes(b'x')
    assert 'working folder not verified' in refused(rig)


def test_marker_that_is_not_a_file_stops_analysis(rig):
    (rig.recording.parent / '20261220 1000 remote.use-process-meeting').mkdir()
    assert 'not a regular file' in refused(rig)


def test_absent_marker_runs_default(rig):
    assert tyto.meeting_skill_for(rig.recording) == 'analyze-meeting'
    assert '/analyze-meeting ent_fixture' in run(rig)


def test_opt_in_without_stored_transcription_refuses(rig):
    mark(rig)
    assert 'stored transcription entity' in refused(rig, transcription=None)


def test_unverifiable_workdir_refuses(rig, monkeypatch):
    mark(rig)

    def broken(*a, **k):
        raise OSError('no space')

    monkeypatch.setattr(tyto, '_prepare_process_workdir', broken)
    assert 'working folder not verified' in refused(rig)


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


# ── Launch contract: each skill's exact tool list through the real job_launch ──

ANALYZE_BASH = ['Bash(gws calendar events list:*)', 'Bash(gws gmail users drafts create:*)']
TEMPDIR_PROBE = "python3 -c 'import tempfile; print(tempfile.gettempdir())'"
PROCESS_BASH = [
    'Bash(umask 077)',
    'Bash(stat:*)',
    f'Bash({TEMPDIR_PROBE})',
    f'Bash(env -u TMPDIR -u TEMP -u TMP {TEMPDIR_PROBE})',
]
NEOTOMA = [
    f'mcp__mcpsrv_neotoma__{name}' for name in (
        'retrieve_entities', 'retrieve_entity_by_identifier', 'retrieve_entity_snapshot',
        'retrieve_related_entities', 'list_entity_types', 'store', 'correct',
        'create_relationship',
    )
]


def test_analyze_launch_tool_list_is_unchanged(rig, monkeypatch, tmp_path):
    neotoma_repo = tmp_path / 'neotoma'
    monkeypatch.setenv('NEOTOMA_REPO_PATH', str(neotoma_repo))
    run(rig)
    (launch,) = rig.launches
    rec = rig.recording.parent.resolve()
    assert arg(launch.cmd, '--allowed-tools').split(',') == [
        f'Read(/{rec}/**)', f'Read(/{tyto._REPO_ROOT.resolve()}/**)',
        f'Read(/{neotoma_repo.resolve()}/**)',
        f'Edit(/{rec}/**)', 'Edit(./data/imports/**)', *ANALYZE_BASH, *NEOTOMA,
    ]
    assert arg(launch.cmd, '--tools') == 'Read,Grep,Glob,Write,Bash'
    assert arg(launch.cmd, '--permission-mode') == 'dontAsk'


def test_process_launch_has_its_own_exact_tool_list(rig):
    mark(rig)
    prompt = run(rig)
    (launch,) = rig.launches
    (workdir,) = list(rig.work_root.iterdir())
    rec = rig.recording.parent.resolve()
    allowed = arg(launch.cmd, '--allowed-tools').split(',')
    assert allowed == [
        f'Read(/{rec}/**)', f'Read(/{workdir.resolve()}/**)',
        f'Read(/{tyto._REPO_ROOT.resolve()}/**)',
        f'Edit(/{workdir.resolve()}/**)', *PROCESS_BASH, *NEOTOMA,
    ]
    # Nothing outside the list: no bare shell, no calendar or Gmail, no write
    # beside the recording.
    assert 'Bash' not in allowed and not any('gws' in rule for rule in allowed)
    assert f'Edit(/{rec}/**)' not in allowed
    assert arg(launch.cmd, '--tools') == 'Read,Grep,Glob,Write,Bash'
    assert arg(launch.cmd, '--permission-mode') == 'dontAsk'
    # The prepared environment the skill verifies.
    tmp = str(workdir / 'tmp')
    assert {launch.env[k] for k in ('TMPDIR', 'TEMP', 'TMP')} == {tmp}
    assert 'MEETING_ANALYSIS_RECAP' not in launch.env
    for path in (rig.work_root, workdir, workdir / 'tmp'):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert workdir.name.startswith('run-') and 'remote' not in workdir.name
    assert f'WORKDIR is `{workdir}`' in prompt


# ── Instruction contract: the injected claim is the one the skill accepts ──

def test_skill_text_and_injected_claim_agree(rig):
    claim = tyto.PROCESS_MEETING_OPT_IN_CLAIM
    skill = (_ROOT / '.claude/skills/process-meeting/SKILL.md').read_text(encoding='utf-8')
    assert claim in skill
    assert 'does not route from another skill or daemon' not in skill
    assert 'Do not create, update, resolve, or link a `contact`' in skill
    mark(rig)
    prompt = run(rig)
    assert prompt.count(claim) == 1


def test_injected_part_carries_no_recording_text(rig):
    mark(rig)
    prompt = run(rig)
    tyto_part = prompt.split('PROCESS SKILL BODY', 1)[1]
    assert 'remote' not in tyto_part and '20261220 1000' not in tyto_part


def test_undecodable_process_meeting_skill_refuses(rig):
    mark(rig)
    rig.process.write_bytes(b'\xff\xfe\xfa not utf-8')
    assert 'process-meeting skill unreadable' in refused(rig)


def test_fifo_in_process_meeting_skill_place_refuses_without_blocking(rig):
    mark(rig)
    rig.process.unlink()
    tyto.os.mkfifo(rig.process)
    assert 'process-meeting skill unreadable' in refused(rig)


def test_non_empty_marker_stops_analysis_and_launches_nothing(rig):
    marker_path(rig).write_bytes(b'x')
    with pytest.raises(tyto.MeetingSkillUnknown, match='not empty'):
        tyto.meeting_skill_for(rig.recording)
    assert 'opt-in marker is not empty' in refused(rig)


def test_empty_marker_opts_in_and_launches_process_meeting(rig):
    marker_path(rig).write_bytes(b'')
    assert '/process-meeting ent_fixture' in run(rig)


def test_process_skill_path_from_linked_settings_file_stops(rig, monkeypatch, tmp_path):
    other = tmp_path / 'other.md'
    other.write_text('OTHER SKILL BODY\n', encoding='utf-8')
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'process-meeting')
    monkeypatch.setenv('TYTO_PROCESS_MEETING_SKILL', str(other))
    monkeypatch.setattr(tyto, '_PROCESS_ENV_KEYS', frozenset({'TYTO_MEETING_SKILL'}))
    monkeypatch.setattr(tyto, '_ENV_LINKED_KEYS', {'TYTO_PROCESS_MEETING_SKILL'})
    message = refused(rig)
    assert 'TYTO_PROCESS_MEETING_SKILL was read through a link' in message
    assert str(other) not in message


@pytest.mark.parametrize('loaded', [True, False])
def test_process_skill_path_with_incompletely_read_settings_file_stops(
    rig, monkeypatch, tmp_path, loaded,
):
    # Whether or not the partly read file got as far as the setting, its
    # value is unknown: the opt-in launch stops.
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'process-meeting')
    if loaded:
        monkeypatch.setenv('TYTO_PROCESS_MEETING_SKILL', str(rig.process))
    else:
        monkeypatch.delenv('TYTO_PROCESS_MEETING_SKILL', raising=False)
    monkeypatch.setattr(tyto, '_PROCESS_ENV_KEYS', frozenset({'TYTO_MEETING_SKILL'}))
    monkeypatch.setattr(tyto, '_ENV_UNVERIFIED_SOURCES', {'personal/.env'})
    assert 'could not be verified for TYTO_PROCESS_MEETING_SKILL' in refused(rig)


def test_process_skill_path_from_verified_source_is_used(rig, monkeypatch, tmp_path):
    other = tmp_path / 'other.md'
    other.write_text('OTHER SKILL BODY\n', encoding='utf-8')
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'process-meeting')
    monkeypatch.setenv('TYTO_PROCESS_MEETING_SKILL', str(other))
    monkeypatch.setattr(
        tyto, '_PROCESS_ENV_KEYS',
        frozenset({'TYTO_MEETING_SKILL', 'TYTO_PROCESS_MEETING_SKILL'}),
    )
    monkeypatch.setattr(tyto, '_ENV_UNVERIFIED_SOURCES', {'personal/.env'})
    prompt = run(rig)
    assert 'OTHER SKILL BODY' in prompt and 'PROCESS SKILL BODY' not in prompt


def test_load_env_linked_process_skill_path_stops_launch(rig, tmp_path, monkeypatch):
    # End to end through the real loader: the skill path arrives via a linked
    # settings file, the opt-in comes from the process environment.
    real = tmp_path / 'real.env'
    real.write_text(f'TYTO_PROCESS_MEETING_SKILL={rig.process}\n', encoding='utf-8')
    (tmp_path / 'repos' / 'personal').mkdir(parents=True)
    (tmp_path / 'repos' / 'personal' / '.env').symlink_to(real)
    monkeypatch.delenv('TYTO_PROCESS_MEETING_SKILL', raising=False)
    _load_env_from(monkeypatch, tmp_path)
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'process-meeting')
    monkeypatch.setattr(tyto, '_PROCESS_ENV_KEYS', frozenset({'TYTO_MEETING_SKILL'}))
    assert 'TYTO_PROCESS_MEETING_SKILL was read through a link' in refused(rig)


@pytest.mark.parametrize('name', [
    'TYTO_ANALYZE_MEETING_SKILL', 'TYTO_ANALYZE_NEOTOMA_SKILL',
    'NEOTOMA_REPO_PATH', 'MEETING_ANALYSIS_RECAP',
])
def test_analyze_setting_from_linked_settings_file_stops(rig, monkeypatch, name):
    monkeypatch.setenv(name, '1')
    monkeypatch.setattr(tyto, '_ENV_LINKED_KEYS', {name})
    assert f'{name} was read through a link' in refused(rig)


def test_analyze_settings_unset_keep_defaults_with_unverified_file(rig, monkeypatch):
    # The default path is unchanged: an unset analyze setting keeps its
    # default even while a settings file could not be read completely.
    for name in tyto._ANALYZE_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('TYTO_MEETING_SKILL', 'analyze-meeting')
    monkeypatch.setattr(tyto, '_ENV_UNVERIFIED_SOURCES', {'personal/.env'})
    monkeypatch.setattr(tyto, '_PROCESS_ENV_KEYS', frozenset({'TYTO_MEETING_SKILL'}))
    assert '/analyze-meeting ent_fixture' in run(rig)
