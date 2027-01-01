"""Per-recording process-meeting opt-in: analyze-meeting stays the default.

An empty `<recording file name>.use-process-meeting` marker beside a recording
(the full name including its extension) opts that recording in.
Every other marker state, and every opt-in input Tyto cannot verify, stops
analysis for that recording with a blocker; nothing falls back to
analyze-meeting. Launches go through the real argument-building path; only the
final process start is stubbed.
"""
import hashlib
import os
import re
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for directory in (_ROOT, _ROOT / 'execution/scripts', Path(__file__).parent):
    sys.path.insert(0, str(directory))
import tyto  # noqa: E402

RECORDING = '20261220 1000 remote.m4a'
MARKER = '20261220 1000 remote.m4a.use-process-meeting'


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
    feedback = skills / 'feedback.md'
    feedback.write_text('FEEDBACK SKILL BODY\n', encoding='utf-8')
    process = skills / 'process.md'
    process.write_text('PROCESS SKILL BODY\n', encoding='utf-8')
    neotoma_repo = tmp_path / 'neotoma'
    monkeypatch.setenv('NEOTOMA_REPO_PATH', str(neotoma_repo))
    monkeypatch.delenv('MEETING_ANALYSIS_RECAP', raising=False)
    work_root = tmp_path / 'work'
    prompts, launches, launch_kwargs = [], [], []

    def fake_run(cmd, input=None, env=None, **kwargs):
        prompts.append(input)
        launches.append(SimpleNamespace(cmd=cmd, env=env, umask=kwargs.get('umask', -1)))
        return SimpleNamespace(returncode=0, stdout='done\n', stderr='')

    def patch(module):
        monkeypatch.setattr(module, 'ANALYZE_MEETING_SKILL_PATH', analyze)
        monkeypatch.setattr(module, 'ANALYZE_NEOTOMA_SKILL_PATH', feedback)
        monkeypatch.setattr(module, '_find_claude_bin', lambda: '/usr/bin/claude')
        monkeypatch.setattr(module.subprocess, 'run', fake_run)

    real_launch = tyto.claude_launch.job_launch

    def spy(binary, **kwargs):
        launch_kwargs.append(kwargs)
        return real_launch(binary, **kwargs)

    # One shared module, so one spy serves every tyto module under test.
    monkeypatch.setattr(tyto.claude_launch, 'job_launch', spy)
    patch(tyto)
    monkeypatch.setattr(tyto, 'PROCESS_MEETING_SKILL_PATH', process)
    monkeypatch.setattr(tyto, 'PROCESS_MEETING_WORK_ROOT', work_root)
    return SimpleNamespace(
        recording=recording, rec_dir=rec_dir, process=process, work_root=work_root,
        neotoma_repo=neotoma_repo, prompts=prompts, launches=launches,
        launch_kwargs=launch_kwargs, patch=patch,
    )


def run(rig):
    tyto._run_analysis(rig.recording, 'ent_fixture', MagicMock())
    assert len(rig.prompts) == 1
    return rig.prompts[0]


def refused(rig, transcription='ent_fixture'):
    """Run analysis expecting a stop: nothing launched, one blocker sent."""
    notifier = MagicMock()
    tyto._run_analysis(rig.recording, transcription, notifier)
    assert rig.prompts == [] and rig.launches == [] and rig.launch_kwargs == []
    assert notifier.send.call_count == 1
    assert notifier.send.call_args.kwargs['priority'] == tyto.Priority.BLOCKER
    message = notifier.send.call_args.args[0]
    assert RECORDING in message
    return message


def marker(rig):
    return rig.rec_dir / MARKER


def arg(cmd, flag):
    return cmd[cmd.index(flag) + 1]


# ── Default-path guarantee ──
#
# The values below were built by origin/main's tyto.py (before this opt-in
# existed) from this same fixture: the prompt with the recording path replaced
# by <REC>, hashed, and the exact job_launch keyword arguments with the
# fixture folders replaced by placeholders. With no marker, today's build must
# match them exactly.
MAIN_DEFAULT_PROMPT_SHA256 = 'cd55dcb6035a3737132d2e61154a4a9d18887e0d6a3982549b4dcbfb155ca85f'
MAIN_DEFAULT_LAUNCH = {
    'allowed': (
        'Read(/<REC_DIR>/**)', 'Read(/<REPO>/**)', 'Read(/<NEOTOMA>/**)',
        'Edit(/<REC_DIR>/**)', 'Edit(./data/imports/**)',
        'Bash(gws calendar events list:*)', 'Bash(gws gmail users drafts create:*)',
        *(f'mcp__mcpsrv_neotoma__{name}' for name in (
            'retrieve_entities', 'retrieve_entity_by_identifier',
            'retrieve_entity_snapshot', 'retrieve_related_entities',
            'list_entity_types', 'store', 'correct', 'create_relationship',
        )),
    ),
    'builtins': ('Read', 'Grep', 'Glob', 'Write', 'Bash'),
    'pass_env': ('MEETING_ANALYSIS_RECAP', 'NEOTOMA_REPO_PATH'),
}


def default_build(rig, module):
    """The default prompt hash and normalized launch kwargs `module` builds."""
    module._run_analysis(rig.recording, 'ent_fixture', MagicMock())
    (prompt,) = rig.prompts
    (kwargs,) = rig.launch_kwargs
    places = {
        str(rig.rec_dir.resolve()): '<REC_DIR>',
        str(module._REPO_ROOT.resolve()): '<REPO>',
        str(rig.neotoma_repo.resolve()): '<NEOTOMA>',
    }

    def norm(rule):
        for real, placeholder in places.items():
            rule = rule.replace(real, placeholder)
        return rule

    launch = {**kwargs, 'allowed': tuple(norm(rule) for rule in kwargs['allowed'])}
    digest = hashlib.sha256(
        prompt.replace(str(rig.recording), '<REC>').encode('utf-8')
    ).hexdigest()
    return digest, launch


def test_no_marker_builds_exactly_what_main_builds(rig):
    assert not marker(rig).exists() and not rig.work_root.exists()
    digest, launch = default_build(rig, tyto)
    assert launch == MAIN_DEFAULT_LAUNCH
    assert digest == MAIN_DEFAULT_PROMPT_SHA256
    assert not rig.work_root.exists()


def test_supplementary_skill_guards_contact_and_quote_outputs():
    skill = (_ROOT / '.claude/skills/analyze-neotoma-feedback/SKILL.md').read_text()
    assert 'CONTACT-LINK CHECK' in skill
    assert 'create no contact, no' in skill
    assert 'verbatim quotes are allowed only for LINKED participants' in skill
    assert 'Attach the raw source' in skill and 'minimized, role-labeled paraphrase' in skill


def test_analyze_neotoma_feedback_unlinked_output_contract():
    skill = (_ROOT / '.claude/skills/analyze-neotoma-feedback/SKILL.md').read_text(encoding='utf-8')
    participant = skill.split('## Participant data in every output', 1)[1].split('## Step 1:', 1)[0]
    report = skill.split('Template:', 1)[1].split('## Step 5:', 1)[0]
    reply = skill.split('## Step 7: Surface to the user', 1)[1].split('## Behavior rules', 1)[0]
    retry = ('Contact lookup UNVERIFIED: <role label>; if source_reference is a hash, '
             're-run the skill with the same source; the hash lets you confirm it is '
             'the same content; if source_reference is unavailable, re-provide the '
             'source (paste or point to it) and re-run; no contact is created or '
             'linked; no source entity id is shown.')
    safe_reference = ('For unlinked/UNVERIFIED participants, use '
                      '`source_reference = sha256:<first 12 hex chars of the '
                      'source content SHA-256>` when source content is available; '
                      'otherwise use `source_reference = unavailable`; never '
                      'store or display the original path, URL, entity id, or basename.')
    for section in (participant, report, reply):
        assert retry in section
        assert safe_reference in section
    assert 'LINKED: contact=<id>, product_feedback=<id>, conversation=<id>; unlinked/UNVERIFIED: show only the opaque source reference' in report
    assert 'never a contact or source entity id' in report
    assert 'For LINKED participants, source entity ids may be shown under Created or Retrieved.' in reply
    assert 'omit created or retrieved source entities and source relationships from the closing section' in reply
    assert 'labeled `paraphrase: ...`' in participant
    assert 'without quote marks or identifying details' in participant


def test_analyze_neotoma_feedback_step5_sink_sweep():
    skill = (_ROOT / '.claude/skills/analyze-neotoma-feedback/SKILL.md').read_text(encoding='utf-8')

    def verify(text):
        participant = text.split('## Participant data in every output', 1)[1].split('## Step 1:', 1)[0]
        step5 = text.split('## Step 5:', 1)[1].split('## Step 6:', 1)[0]
        report = text.split('Template:', 1)[1].split('## Step 5:', 1)[0]
        reply = text.split('## Step 7: Surface to the user', 1)[1].split('## Behavior rules', 1)[0]
        sweep = step5.split('### Sink sweep', 1)[1].split('### Relationships', 1)[0]
        rows = [line for line in sweep.splitlines() if line.startswith('| ')][2:]
        expected = {
            '`conversation` title and current user `agent_message`': 'role-label the title and store only a minimized paraphrase',
            '`feedback_analysis` fields (`contact_name`, axes, `source_reference`, `source_file`, `data_source`, `report_path`)': 'use the opaque reference or `unavailable`',
            'new `product_feedback` and follow-up tasks': 'never link a contact',
            'report `Source:`, `Related entities`, Step 7 reply and closing `Neotoma` section': 'never a source entity id or original locator',
            'raw-source `file_path` / `file_content` attachment, scraper `api_response_data`, and `EMBEDS` asset': 'embed only that minimized asset',
            'sidecar contact ids and contact relationships': 'write no contact id, create no contact and omit contact relationships',
            'source `conversation` and existing `product_feedback` relationships': 'never persist a source entity id',
            '`file_idempotency_key` and report filename': 'never a participant name or source basename',
            'closing assistant `agent_message`': 'never the raw source locator or speech',
        }
        parsed = {row.split('|')[1].strip(): row for row in rows}
        assert len(rows) == len(parsed) == len(expected) == 9
        assert set(parsed) == set(expected)
        for sink, rule in expected.items():
            assert 'LINKED:' in parsed[sink] and 'unlinked/UNVERIFIED:' in parsed[sink]
            assert rule in parsed[sink]
        # Inventory real instructions outside the treatment table. An added numbered
        # store target, relationship, or display target needs an explicit rule.
        targets = re.findall(r'^\d+\. `([^`]+)`', step5, re.M)
        assert targets == ['conversation', 'agent_message', 'feedback_analysis',
                           'product_feedback', 'contact', 'follow-up tasks']
        target_rules = {
            'conversation': '`conversation` title and current user `agent_message`',
            'agent_message': '`conversation` title and current user `agent_message`',
            'feedback_analysis': '`feedback_analysis` fields (`contact_name`, axes, `source_reference`, `source_file`, `data_source`, `report_path`)',
            'product_feedback': 'new `product_feedback` and follow-up tasks',
            'contact': 'sidecar contact ids and contact relationships',
            'follow-up tasks': 'new `product_feedback` and follow-up tasks',
        }
        assert all(target_rules[target] in parsed for target in targets)
        assert 'Write a contact id into this sidecar only after the CONTACT-LINK CHECK passes.' in step5
        assert 'Attach the raw source via `file_path`' in step5
        assert 'URL scraper payloads in `api_response_data`' in step5
        assert '`EMBEDS`: `agent_message` → file asset' in step5
        assert '`file_idempotency_key`' in step5
        relationships = re.findall(r'^- `(?:PART_OF|REFERS_TO|EMBEDS)`:.*$', step5, re.M)
        assert len(relationships) == 6
        for target in ('`product_feedback`', '`conversation`'):
            source_rule = next(row for row in relationships if '`feedback_analysis` → '+target in row)
            assert 'only for LINKED participants' in source_rule
            assert 'for unlinked/UNVERIFIED participants omit it' in source_rule
        display = ('**Source:**', '**Related entities:**', 'Render the `Neotoma` section')
        assert all(item in report + reply for item in display)
        assert 'never a contact or source entity id' in report
        assert 'never a source entity id; omit created or retrieved source entities' in reply
        failure = ('On a failed exact-identifier lookup or an unreadable or partial record, '
                   'create no contact, write no contact relationship, and attach no raw asset; '
                   'apply the unlinked/UNVERIFIED rules to every sink.')
        assert failure in participant and failure in step5

    verify(skill)
    # Mutation probes prove each sink rule and each failure branch is watched.
    sweep = skill.split('### Sink sweep', 1)[1].split('### Relationships', 1)[0]
    rows = [line for line in sweep.splitlines() if line.startswith('| ')][2:]
    for row in rows:
        with pytest.raises(AssertionError):
            verify(skill.replace(row + '\n', '', 1))
    failure = 'On a failed exact-identifier lookup or an unreadable or partial record, create no contact, write no contact relationship, and attach no raw asset; apply the unlinked/UNVERIFIED rules to every sink.'
    with pytest.raises(AssertionError):
        verify(skill.replace(failure, '', 1))
    with pytest.raises(AssertionError):
        before, separator, after = skill.rpartition(failure)
        assert separator
        verify(before + after)
    with pytest.raises(AssertionError):
        verify(skill.replace('### Sink sweep', '7. `fake_sink` — new write target\n\n### Sink sweep', 1))


def test_analyze_neotoma_feedback_pasted_message_is_minimized():
    skill = (_ROOT / '.claude/skills/analyze-neotoma-feedback/SKILL.md').read_text(encoding='utf-8')
    store = skill.split('### Store', 1)[1].split('### Relationships', 1)[0]
    assert ('For pasted feedback from an unlinked/UNVERIFIED participant, store '
            'only a minimized, role-labeled paraphrase in the current user '
            '`agent_message`, or `feedback text not stored: participant not '
            'linked`; never store the raw user message.') in store


def test_no_marker_with_missing_process_skill_still_runs_default(rig):
    """No opt-in input is read without a marker: a missing process-meeting
    skill or work root changes nothing for a default recording."""
    rig.process.unlink()
    rig.work_root.write_bytes(b'not a folder')
    assert '/analyze-meeting ent_fixture' in run(rig)


@pytest.mark.parametrize('folder_missing', [False, True])
def test_absent_marker_means_default(tmp_path, folder_missing):
    base = tmp_path / 'gone' if folder_missing else tmp_path
    assert tyto.meeting_skill_for(base / RECORDING) == tyto.ANALYZE_MEETING


def test_marker_for_another_stem_does_nothing(rig):
    (rig.rec_dir / '20261220 1100 remote.m4a.use-process-meeting').touch()
    assert tyto.meeting_skill_for(rig.recording) == tyto.ANALYZE_MEETING
    assert '/analyze-meeting ent_fixture' in run(rig)


# ── Marker states that stop analysis (the only way to a stop) ──

def _symlink_to_file(rig, tmp_path):
    (tmp_path / 'elsewhere').touch()
    marker(rig).symlink_to(tmp_path / 'elsewhere')


MARKER_STOPS = {
    'symlink to a file': (_symlink_to_file, 'symbolic link'),
    'dangling symlink': (lambda r, t: marker(r).symlink_to(t / 'missing'), 'symbolic link'),
    'symlink loop': (lambda r, t: marker(r).symlink_to(marker(r)), 'symbolic link'),
    'directory': (lambda r, t: marker(r).mkdir(), 'not a regular file'),
    'fifo': (lambda r, t: os.mkfifo(marker(r)), 'not a regular file'),
    'non-empty file': (lambda r, t: marker(r).write_bytes(b'x'), 'not empty'),
}


@pytest.mark.parametrize('state', sorted(MARKER_STOPS))
def test_odd_marker_stops_analysis_and_launches_nothing(rig, tmp_path, state):
    make, cause = MARKER_STOPS[state]
    make(rig, tmp_path)
    with pytest.raises(tyto.MeetingSkillUnknown, match=cause):
        tyto.meeting_skill_for(rig.recording)
    message = refused(rig)
    assert 'opt-in state unknown' in message and cause in message


def test_unreadable_marker_stops_analysis(rig, monkeypatch):
    real_lstat = tyto.os.lstat

    def fake_lstat(path, *a, **k):
        if str(path).endswith(tyto.PROCESS_MEETING_MARKER_SUFFIX):
            raise PermissionError(13, 'Permission denied')
        return real_lstat(path, *a, **k)

    monkeypatch.setattr(tyto.os, 'lstat', fake_lstat)
    assert 'PermissionError' in refused(rig)


def test_marker_parent_that_is_a_file_is_unknown(tmp_path):
    blocker = tmp_path / 'not-a-dir'
    blocker.write_bytes(b'x')
    with pytest.raises(tyto.MeetingSkillUnknown, match='NotADirectoryError'):
        tyto.meeting_skill_for(blocker / RECORDING)


# ── Opted-in launch ──

def test_empty_marker_runs_process_meeting(rig):
    marker(rig).touch()
    assert tyto.meeting_skill_for(rig.recording) == tyto.PROCESS_MEETING
    prompt = run(rig)
    assert 'PROCESS SKILL BODY' in prompt and '/process-meeting ent_fixture' in prompt
    assert 'ANALYZE SKILL BODY' not in prompt and 'FEEDBACK SKILL BODY' not in prompt
    assert '/analyze-meeting' not in prompt
    assert 'Recording timestamp: 2026-12-20T10:00 UTC' in prompt


def test_process_launch_has_its_own_exact_tool_list(rig):
    marker(rig).touch()
    prompt = run(rig)
    (launch,) = rig.launches
    (workdir,) = list(rig.work_root.iterdir())
    rec = rig.rec_dir.resolve()
    allowed = arg(launch.cmd, '--allowed-tools').split(',')
    probe = "python3 -c 'import tempfile; print(tempfile.gettempdir())'"
    assert allowed == [
        f'Read(/{rec}/**)', f'Read(/{workdir.resolve()}/**)',
        f'Read(/{tyto._REPO_ROOT.resolve()}/**)', f'Edit(/{workdir.resolve()}/**)',
        'Bash(stat:*)', f'Bash({probe})',
        f'Bash(env -u TMPDIR -u TEMP -u TMP {probe})',
        *MAIN_DEFAULT_LAUNCH['allowed'][-8:],
    ]
    assert not any('gws' in rule for rule in allowed)
    assert f'Edit(/{rec}/**)' not in allowed
    tmp = str(workdir / 'tmp')
    assert {launch.env[k] for k in ('TMPDIR', 'TEMP', 'TMP')} == {tmp}
    assert 'NEOTOMA_REPO_PATH' not in launch.env
    for path in (rig.work_root, workdir, workdir / 'tmp'):
        assert stat.S_IMODE(path.lstat().st_mode) == 0o700
    assert workdir.name.startswith('run-') and 'remote' not in workdir.name
    assert f'WORKDIR is `{workdir}`' in prompt


def test_skill_text_and_injected_claim_agree(rig):
    claim = tyto.PROCESS_MEETING_OPT_IN_CLAIM
    skill = (_ROOT / '.claude/skills/process-meeting/SKILL.md').read_text(encoding='utf-8')
    assert claim in skill
    assert 'TYTO_MEETING_SKILL' not in skill
    assert 'Do not create, update, resolve, or link a `contact`' in skill
    marker(rig).touch()
    prompt = run(rig)
    assert prompt.count(claim) == 1
    tyto_part = prompt.split('PROCESS SKILL BODY', 1)[1]
    assert 'remote' not in tyto_part and '20261220 1000' not in tyto_part


# ── Opted-in inputs that stop analysis; none falls back to analyze-meeting ──

def _skill_symlink(rig, tmp_path):
    (tmp_path / 'real.md').write_text('PROCESS SKILL BODY\n', encoding='utf-8')
    rig.process.unlink()
    rig.process.symlink_to(tmp_path / 'real.md')


def _skill_fifo(rig, tmp_path):
    rig.process.unlink()
    os.mkfifo(rig.process)


def _root_symlink(rig, tmp_path):
    (tmp_path / 'real-root').mkdir(mode=0o700)
    rig.work_root.symlink_to(tmp_path / 'real-root')


OPT_IN_STOPS = {
    'skill missing': (lambda r, t: r.process.unlink(), 'skill unreadable'),
    'skill is a symlink': (_skill_symlink, 'skill unreadable'),
    'skill is a fifo': (_skill_fifo, 'skill unreadable'),
    'skill not utf-8': (lambda r, t: r.process.write_bytes(b'\xff\xfe'), 'skill unreadable'),
    'work root is a symlink': (_root_symlink, 'working folder not verified'),
    'work root is a file': (lambda r, t: r.work_root.write_bytes(b'x'), 'working folder not verified'),
}


@pytest.mark.parametrize('state', sorted(OPT_IN_STOPS))
def test_unverified_opt_in_input_stops(rig, tmp_path, state):
    make, cause = OPT_IN_STOPS[state]
    marker(rig).touch()
    make(rig, tmp_path)
    assert cause in refused(rig)


def test_opt_in_without_stored_transcription_stops(rig):
    marker(rig).touch()
    assert 'stored transcription entity' in refused(rig, transcription=None)


def test_workdir_with_wrong_mode_is_refused(tmp_path):
    root = tmp_path / 'root'
    root.mkdir(mode=0o700)
    loose = root / 'loose'
    loose.mkdir(mode=0o755)
    loose.chmod(0o755)
    with pytest.raises(OSError, match='mode is not 700'):
        tyto._verify_owner_only_dir(loose)


# ── Marker bound to the exact recording file name ──

def test_same_stem_other_extension_needs_its_own_marker(rig):
    """Two recordings sharing a stem: only the one whose full name the marker
    carries opts in; the other runs the default."""
    other = rig.rec_dir / '20261220 1000 remote.mp4'
    other.write_bytes(b'fixture audio')
    marker(rig).touch()
    assert tyto.meeting_skill_for(rig.recording) == tyto.PROCESS_MEETING
    assert tyto.meeting_skill_for(other) == tyto.ANALYZE_MEETING
    tyto._run_analysis(other, 'ent_fixture', MagicMock())
    assert '/analyze-meeting ent_fixture' in rig.prompts[-1]
    assert not rig.work_root.exists()


def test_stem_only_marker_opts_nothing_in(rig):
    (rig.rec_dir / '20261220 1000 remote.use-process-meeting').touch()
    assert tyto.meeting_skill_for(rig.recording) == tyto.ANALYZE_MEETING
    assert '/analyze-meeting ent_fixture' in run(rig)


@pytest.mark.parametrize('name', ['a b.m4a', 'v1.2 call.final.wav', '.hidden.mp4', 'no-ext'])
def test_marker_name_is_full_file_name(tmp_path, name):
    recording = tmp_path / name
    recording.write_bytes(b'x')
    assert tyto.meeting_skill_for(recording) == tyto.ANALYZE_MEETING
    (tmp_path / (name + '.use-process-meeting')).touch()
    assert tyto.meeting_skill_for(recording) == tyto.PROCESS_MEETING


def test_marker_case_must_match_on_case_sensitive_folder(tmp_path):
    recording = tmp_path / 'Remote.M4A'
    recording.write_bytes(b'x')
    (tmp_path / 'remote.m4a.use-process-meeting').touch()
    if (tmp_path / 'REMOTE.M4A.USE-PROCESS-MEETING').exists():
        pytest.skip('case-insensitive folder: two names differing by case cannot coexist')
    assert tyto.meeting_skill_for(recording) == tyto.ANALYZE_MEETING
    (tmp_path / 'Remote.M4A.use-process-meeting').touch()
    assert tyto.meeting_skill_for(recording) == tyto.PROCESS_MEETING


def test_marker_in_another_folder_does_nothing(rig, tmp_path):
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    (elsewhere / MARKER).touch()
    assert tyto.meeting_skill_for(rig.recording) == tyto.ANALYZE_MEETING
    assert '/analyze-meeting ent_fixture' in run(rig)


# ── The launcher, not the model, enforces the child's mask and environment ──

def test_launcher_sets_mask_only_for_process_meeting(rig):
    run(rig)
    assert rig.launches[0].umask == -1  # default path: no umask argument
    marker(rig).touch()
    tyto._run_analysis(rig.recording, 'ent_fixture', MagicMock())
    assert rig.launches[1].umask == tyto.PROCESS_MEETING_UMASK == 0o077
    allowed = arg(rig.launches[1].cmd, '--allowed-tools').split(',')
    assert not any('umask' in rule for rule in allowed)


def test_child_creates_owner_only_files_under_permissive_parent_mask(tmp_path, monkeypatch):
    """Real launch path and real process start, with a stand-in claude that
    writes a file into its temporary root and reports its own mask."""
    rec_dir = tmp_path / 'recordings'
    rec_dir.mkdir()
    recording = rec_dir / RECORDING
    recording.write_bytes(b'fixture audio')
    (rec_dir / MARKER).touch()
    skill = tmp_path / 'process.md'
    skill.write_text('PROCESS SKILL BODY\n', encoding='utf-8')
    work_root = tmp_path / 'work'
    report = tmp_path / 'report'
    fake = tmp_path / 'claude'
    fake.write_text(
        '#!/bin/sh\n'
        'cat >/dev/null\n'
        f'{{ umask; printf "%s|%s|%s\\n" "$TMPDIR" "$TEMP" "$TMP"; }} > "{report}"\n'
        'echo made > "$TMPDIR/child-file"\n',
        encoding='utf-8',
    )
    fake.chmod(0o755)
    monkeypatch.setattr(tyto, 'PROCESS_MEETING_SKILL_PATH', skill)
    monkeypatch.setattr(tyto, 'PROCESS_MEETING_WORK_ROOT', work_root)
    monkeypatch.setattr(tyto, '_find_claude_bin', lambda: str(fake))
    notifier = MagicMock()
    old = os.umask(0o022)
    try:
        tyto._run_analysis(recording, 'ent_fixture', notifier)
    finally:
        os.umask(old)
    assert notifier.send.call_args.kwargs['priority'] == tyto.Priority.INFO
    (workdir,) = list(work_root.iterdir())
    tmp = workdir / 'tmp'
    mask, roots = report.read_text(encoding='utf-8').split('\n')[:2]
    assert int(mask, 8) == 0o077
    assert roots == '|'.join([str(tmp)] * 3)
    assert stat.S_IMODE((tmp / 'child-file').stat().st_mode) == 0o600
