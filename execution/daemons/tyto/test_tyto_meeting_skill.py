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
# existed) from this same fixture. Restore only the reviewed calendar block
# before hashing, so every other byte stays pinned to main.
MAIN_DEFAULT_PROMPT_SHA256 = 'cd55dcb6035a3737132d2e61154a4a9d18887e0d6a3982549b4dcbfb155ca85f'
MAIN_CALENDAR_BLOCK = '''For each matched calendar event:
- Extract title, attendees (name + email), start/end time.
- Cross-reference attendees with speaker labels in the transcript to resolve real names
  for diarized [Speaker_0], [Speaker_1], etc. labels.
- Store a `calendar_event` entity and link it to the `meeting_analysis` via REFERS_TO.
- Use attendee emails to stage Gmail recap drafts (per Step 5 of the skill).
'''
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
    normalized = prompt.replace(str(rig.recording), '<REC>')
    start = normalized.index('For each matched calendar event:\n')
    end = normalized.index('If no calendar event matches', start)
    baseline = normalized[:start] + MAIN_CALENDAR_BLOCK + '\n' + normalized[end:]
    digest = hashlib.sha256(baseline.encode('utf-8')).hexdigest()
    return digest, launch


def test_no_marker_builds_exactly_what_main_builds(rig):
    assert not marker(rig).exists() and not rig.work_root.exists()
    digest, launch = default_build(rig, tyto)
    assert launch == MAIN_DEFAULT_LAUNCH
    assert digest == MAIN_DEFAULT_PROMPT_SHA256
    assert not rig.work_root.exists()


def test_default_prompt_defers_person_data_to_skill_checks(rig):
    prompt = run(rig)
    instructions = prompt.split('## Tyto pre-analysis instructions', 1)[1].split(
        '## Invocation', 1
    )[0]
    assert 'Person-data checks' in instructions
    assert 'CONTACT-LINK CHECK' in instructions
    assert 'Never read, copy, or store the calendar event title' in instructions
    assert 'If a check cannot be' in instructions
    assert 'completed ineligible stored-attendee check as REJECTED' in instructions
    assert 'matched calendar_event_id if the stored event has no retrieved entity id' in instructions
    assert 'Paraphrase every derived output without quote marks' in instructions
    assert ('The unmodified raw transcript attachment,\n  the watcher\'s '
            'stem-based completion marker, and the invoking `agent_message`\n'
            '  are the only places the supplied path or stem may appear; never '
            'copy either\n  into a generated analysis field or name.') in instructions
    for conflicting_instruction in (
        'Extract title, attendees',
        'Cross-reference attendees with speaker labels',
        'Store a `calendar_event` entity and link it',
        'Use attendee emails to stage Gmail recap drafts',
    ):
        assert conflicting_instruction not in instructions


def test_analyze_meeting_raw_source_exception_is_narrow():
    skill = (_ROOT / '.claude/skills/analyze-meeting/SKILL.md').read_text(encoding='utf-8')
    checks = skill.split('## Person-data checks', 1)[1].split('## Step 1:', 1)[0]
    store = skill.split('## Step 7:', 1)[1].split('### Relationships', 1)[0]
    for section in (checks, store):
        assert 'raw transcript' in section
        assert 'stored once' in section
        assert 'unmodified' in section
        assert 'source attachment only' in section
        assert 'CONTACT-LINK CHECK' in section
        assert 'role labels' in section
        assert 'never copied into a contact profile or a derived output' in section
    assert 'This exception covers only that source attachment' in store
    assert 'do not gate the attachment on the CONTACT-LINK CHECK' in store
    assert 'Every derived output' in store
    assert 'raw transcript attachment is gated by the CONTACT-LINK CHECK' not in skill


def test_analyze_meeting_person_data_fail_closed_contract():
    skill = (_ROOT / '.claude/skills/analyze-meeting/SKILL.md').read_text(encoding='utf-8')
    checks = skill.split('## Person-data checks', 1)[1].split('## Step 1:', 1)[0]
    report = skill.split('## Step 7:', 1)[0].split('## Person-data checks\n', 1)[-1]
    reply = skill.split('## Step 11: Surface to the user', 1)[1]
    assert 'exact email or other exact identifier match' in checks
    assert 'entity records a relationship to the operator' in checks
    relationship_rule = ('a relationship requires record content stating a relationship '
                         'to the operator or a recorded prior interaction with the operator; '
                         'a present but empty or unrelated `relationship` or `context` '
                         'field is `no recorded relationship`.')
    eligibility = checks.split('**ELIGIBILITY CHECK', 1)[1].split('**CONTACT-LINK CHECK', 1)[0]
    contact_link = checks.split('**CONTACT-LINK CHECK', 1)[1].split('**Reused calendar event', 1)[0]
    for section in (eligibility, contact_link):
        assert relationship_rule in section
    assert "the field's presence alone does not count" in checks
    assert 'no objection or stop-tracking marker' in checks
    assert 'BEFORE the `calendar_event` is stored' in checks
    assert 'Before creating any `REFERS_TO` edge' in checks
    assert 'retrieval error, partial read, unknown shape' in checks
    assert 'do not link it, do not edit or delete it, leave `calendar_event_entity_id` null' in checks
    assert 'eligibility UNVERIFIED' in checks
    assert 'retry the read' in checks
    calendar_read = ('Calendar read failed: eligibility UNVERIFIED; event id '
                     '<entity_id if retrieved, otherwise calendar_event_id>; '
                     'retry the read; no derived attendee or calendar-event data from that match '
                     'is stored or linked by this run (the unmodified raw transcript attachment '
                     'and the invoking message are the only raw-source copies); the meeting analysis is stored '
                     'without the calendar link.')
    ineligible_attendee = ('Calendar event not linked: stored attendee ineligible '
                           '(check completed); event id <calendar_event_id or entity_id>; '
                           'review the stored attendee record; no derived attendee or calendar-event '
                           'data from that match is '
                           'stored or linked by this run (the unmodified raw transcript attachment '
                           'and the invoking message are the only raw-source copies); the meeting analysis is stored '
                           'without the calendar link.')
    contact_unverified = ('Contact lookup UNVERIFIED: <role label>; id <contact entity id '
                          'if known, otherwise source reference>; retry the exact-identifier '
                          'lookup and relationship/objection read; no derived contact data is created '
                          'or linked by this run (the unmodified raw transcript attachment '
                          'and the invoking message are the only raw-source copies); the meeting analysis is stored with a role label '
                          'and without a contact link.')
    attendee_unverified = ('Attendee eligibility UNVERIFIED: event id '
                           '<calendar_event_id or entity_id>; retry the exact-identifier '
                           'lookup and relationship/objection read; no derived attendee data '
                           'is stored or linked by this run (the unmodified raw transcript '
                           'attachment and the invoking message are the only raw-source copies); '
                           'the meeting analysis '
                           'is stored without that attendee.')
    calendar_lookup_unverified = ('Calendar lookup UNVERIFIED: source id <ref>; retry the '
                                  'calendar search; no derived attendee or calendar-event data from '
                                  'that lookup is stored or linked by this run (the unmodified raw '
                                  'transcript attachment and the invoking message are the only raw-source copies); the meeting '
                                  'analysis is stored without a calendar link.')
    for sentence in (calendar_read, ineligible_attendee, contact_unverified,
                     attendee_unverified, calendar_lookup_unverified):
        assert 'only raw-source copies' in sentence
        for section in (checks, report, reply):
            assert sentence in section
    assert 'eligibility for reuse UNVERIFIED' not in skill
    assert 'stored attendee ineligible (check completed)' in checks
    assert 'stored attendee data predates the checks' not in skill
    for reason in ('no recorded relationship', 'objection on record',
                   'missing identifier', 'check could not complete'):
        assert reason in checks
        assert reason in report
        assert reason in reply
    assert 'no exact identifier | no recorded relationship | objection recorded | UNVERIFIED' in report


def test_analyze_meeting_derived_output_contract():
    skill = (_ROOT / '.claude/skills/analyze-meeting/SKILL.md').read_text(encoding='utf-8')
    report = skill.split('Template:', 1)[1].split('## Step 7:', 1)[0]
    store = skill.split('## Step 7:', 1)[1].split('### Relationships', 1)[0]
    assert 'The calendar event\'s title is never read, copied or stored' in skill
    assert 'no verbatim transcript text appears in derived output' in skill
    assert 'matched @ <start_time>' in report
    assert 'calendar title' not in report.lower()
    assert 'calendar_event_entity_id' in store
    assert ('`person_data_checks` (object: `attendees_stored`, '
            '`attendees_not_stored`, `participants_linked`, '
            '`participants_not_linked` as counts') in store
    assert ('`not_linked` as array of `{ label, reason }` with role labels only; '
            'use `UNVERIFIED` for an unavailable, unreadable or incomplete lookup') in store
    assert 'no title' in store
    assert '`decisions` (array of `{ what, who }` — paraphrase' in store
    assert '`recap_message` per LINKED participant' in store
    assert '`backed_by` (paraphrase — private)' in store
    assert '`quote`' not in store
    assert '`calendar_title`' not in store
    checks = skill.split('**Free text.**', 1)[1].split('**Raw-source exception.**', 1)[0]
    reply = skill.split('## Step 11: Surface to the user', 1)[1]
    for section in (checks, report, store, reply):
        assert 'All derived text is paraphrased without quote marks' in section
        assert 'attributed by role label unless the participant is linked' in section
    assert 'short quotes of LINKED participants' not in skill
    assert 'direct quotes recorded privately' not in skill


def test_analyze_meeting_report_and_watcher_marker_provenance():
    skill = (_ROOT / '.claude/skills/analyze-meeting/SKILL.md').read_text(encoding='utf-8')
    provenance = skill.split('**Opaque provenance.**', 1)[1].split('## Step 1:', 1)[0]
    step_6 = skill.split('## Step 6: Write the report', 1)[1].split('## Step 7:', 1)[0]
    store = skill.split('## Step 7:', 1)[1].split('### Relationships', 1)[0]
    promise = ('The report path and generated analysis fields and names use opaque '
               '<YYYY-MM-DD>_<ref12> provenance. The unmodified raw transcript '
               'attachment, the watcher\'s stem-based completion marker, and the '
               'invoking `agent_message` are the only places the supplied path or stem '
               'may appear; never copy either into a generated field or name.')
    for section in (provenance, step_6, store):
        assert promise in section
    stem = 'Speaker Example - Private Meeting'
    ref12 = hashlib.sha256(b'fixture transcript').hexdigest()[:12]
    report_template = re.search(r'Output location, for every source type: `([^`]+)`', step_6).group(1)
    marker_template = re.search(r'completion marker at `([^`]+)`', step_6).group(1)
    report_path = report_template.replace('<YYYY-MM-DD>', '2026-12-20').replace('<ref12>', ref12)
    marker_path = marker_template.replace('<transcript_dir>', '/recordings').replace(
        '<transcript_stem>', stem
    )
    assert report_path == f'data/imports/audio/2026-12-20_{ref12}_meeting_analysis.md'
    assert marker_path == f'/recordings/{stem}_meeting_analysis.md'
    assert stem not in report_path
    assert stem in marker_path
    assert step_6.count('<transcript_stem>') == 1
    assert 'Its only content is `Analysis written: <ref12>`' in step_6
    assert stem not in f'Analysis written: {ref12}'
    assert 'report paths and generated fields and keys use the opaque provenance reference' in skill
    assert 'the raw attachment and invoking `agent_message` may contain the supplied path or stem' in skill


def test_analyze_meeting_identity_uses_transcript_text_in_every_source_mode():
    skill = (_ROOT / '.claude/skills/analyze-meeting/SKILL.md').read_text(encoding='utf-8')
    provenance = skill.split('**Opaque provenance.**', 1)[1].split('## Step 1:', 1)[0]
    store = skill.split('## Step 7:', 1)[1].split('### Relationships', 1)[0]
    idempotency = skill.split('### Idempotency', 1)[1].split('## Step 8:', 1)[0]
    for section in (provenance, idempotency):
        assert 'SHA-256 of the transcript text exactly as stored' in section
        assert 'first 12 hex characters' in section
        assert 'file, pasted text, or transcription entity' in section
        assert 'transcription entity id' in section
        assert 'never part of the key' in section
    assert '`transcription_entity_id`' in store
    assert 'sha256(<ref>)' not in skill
    assert 'derived from the transcription entity id or the transcript content' not in skill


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
