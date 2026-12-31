"""Synthetic role, task, activity, and ledger evidence for the owned-work check."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('owned_work_check', Path(__file__).with_name('owned_work_check.py'))
check = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = check
spec.loader.exec_module(check)
REAL_READ_TASKS = check.read_tasks

NOW = 1_800_000_000.0


def world(tmp_path, monkeypatch, *, tasks=None, activity=True, live=False, owner='Payments lead session'):
    state = tmp_path / 'roles'
    state.mkdir()
    session = f'synthetic-{tmp_path.name}'
    (state / f'{session}-role.json').write_text(json.dumps({
        'session_id': session, 'role': 'Payments lead',
        'record': 'ent_0123456789abcdef01234567', 'task_owner': owner,
    }))
    monkeypatch.setattr(check.gate.si, 'state_dir', lambda: state)
    monkeypatch.setattr(check.gate, 'neotoma_credentials', lambda: ('https://example.test', 'opaque'))
    monkeypatch.setattr(check, 'activity_time', lambda *_: NOW - 7200 if activity else None)
    monkeypatch.setattr(check, 'cloud_job_live', lambda *_: live)
    if isinstance(tasks, Exception):
        monkeypatch.setattr(check, 'read_tasks', lambda *_: (_ for _ in ()).throw(tasks))
    else:
        for candidate in tasks or []:
            candidate['snapshot'].setdefault('claim_evidence', {
                'held_lease': False, 'assembly_exclusion': False,
            })
        monkeypatch.setattr(check, 'read_tasks', lambda *_: tasks or [])
    return state


def task(status='in_progress', blocked_reason='', assigned_to='Payments lead session', checkpoint=False,
         admission_class='workflow_entering'):
    return {'entity_id': 'ent_aaaaaaaaaaaaaaaaaaaaaaaa', 'snapshot': {
        'assigned_to': assigned_to, 'status': status, 'blocked_reason': blocked_reason,
        'open_checkpoint': checkpoint, 'admission_class': admission_class,
    }}


def finding(state):
    return check.collect(state, NOW)['sessions'][0]


def test_idle_with_movable_work_would_wake(tmp_path, monkeypatch):
    row = finding(world(tmp_path, monkeypatch, tasks=[task()]))
    assert row['idle_minutes'] == 120
    assert row['movable_count'] == 1
    assert row['top_task_ids'] == ['ent_aaaaaaaaaaaaaaaaaaaaaaaa']
    assert row['would_wake'] is True


def test_held_work_does_not_wake(tmp_path, monkeypatch):
    row = finding(world(tmp_path, monkeypatch, tasks=[task(checkpoint=True)]))
    assert row['movable_count'] == 0
    assert row['would_wake'] is False


def test_live_cloud_job_does_not_wake(tmp_path, monkeypatch):
    row = finding(world(tmp_path, monkeypatch, tasks=[task()], live=True))
    assert row['cloud_job_live'] is True
    assert row['would_wake'] is False
    assert row['unknown'] == []


def test_unreadable_tasks_are_unknown(tmp_path, monkeypatch):
    row = finding(world(tmp_path, monkeypatch, tasks=ValueError('bad')))
    assert row['task_state'] == 'unknown'
    assert row['idle_minutes'] is None
    assert row['would_wake'] is False


def test_unreadable_activity_is_unknown(tmp_path, monkeypatch):
    world(tmp_path, monkeypatch, tasks=[task()], activity=False)
    monkeypatch.setattr(check, 'activity_time', lambda *_: (_ for _ in ()).throw(OSError('bad')))
    row = finding(tmp_path / 'roles')
    assert row['activity_state'] == 'activity unknown'
    assert row['task_state'] == 'known'
    assert row['would_wake'] is False


def test_unassigned_spelling_is_not_owner(tmp_path, monkeypatch):
    row = finding(world(tmp_path, monkeypatch, tasks=[task()], owner=' Unassigned '))
    assert row['task_state'] == 'no owner'
    assert row['would_wake'] is False


def test_print_writes_no_files(tmp_path, monkeypatch, capsys):
    state = world(tmp_path, monkeypatch, tasks=[task()])
    monkeypatch.setattr(check, 'role_state_dir', lambda: state)
    monkeypatch.setattr(check, 'findings_dir', lambda: tmp_path / 'findings')
    monkeypatch.setattr(check.time, 'time', lambda: NOW)
    assert check.main(['--print']) == 0
    assert json.loads(capsys.readouterr().out)['sessions'][0]['would_wake'] is True
    assert not (tmp_path / 'findings').exists()


def test_publish_writes_json_and_plain_text(tmp_path, monkeypatch):
    state = world(tmp_path, monkeypatch, tasks=[task()])
    monkeypatch.setattr(check, 'role_state_dir', lambda: state)
    monkeypatch.setattr(check, 'findings_dir', lambda: tmp_path / 'findings')
    monkeypatch.setattr(check.time, 'time', lambda: NOW)
    assert check.main([]) == 0
    folder = tmp_path / 'findings'
    document = json.loads((folder / 'owned-work-findings.json').read_text())
    assert document['sessions'][0]['would_wake'] is True
    text = (folder / 'owned-work-findings.txt').read_text()
    assert 'would_wake=True' in text
    assert not text.startswith('"')


def test_task_and_checkpoint_reads_are_bounded_and_validate_rows(monkeypatch):
    seen = []

    def ask(base, bearer, body):
        seen.append(body)
        if body['entity_type'] == 'task':
            rows = [task()]
        else:
            rows = []
        return {'entities': rows, 'total': len(rows), 'offset': 0}

    monkeypatch.setattr(check.gate, '_ask', ask)
    monkeypatch.setattr(check, '_claim_evidence', lambda *_: {
        'held_lease': False, 'assembly_exclusion': False,
    })
    rows = check.read_tasks('Payments lead session', 'https://example.test', 'opaque')
    assert rows[0]['snapshot']['open_checkpoint'] is False
    assert [body['entity_type'] for body in seen] == ['task', 'checkpoint_brief']
    assert seen[0]['limit'] <= 100


def test_aggregate_parent_does_not_hide_movable_sibling(tmp_path, monkeypatch):
    state = world(tmp_path, monkeypatch, tasks=[])
    parent = task(admission_class='aggregate_parent')
    sibling = task()
    sibling['entity_id'] = 'ent_bbbbbbbbbbbbbbbbbbbbbbbb'
    monkeypatch.setattr(check.gate, '_query', lambda *_: ([parent, sibling], 2))
    monkeypatch.setattr(check, '_checkpoint_open', lambda *_: False)

    def claim(task_id, *_):
        if task_id == parent['entity_id']:
            raise ValueError('workflow batch unknown')
        return {'held_lease': False, 'assembly_exclusion': False}

    monkeypatch.setattr(check, '_claim_evidence', claim)
    monkeypatch.setattr(check, 'read_tasks', REAL_READ_TASKS)
    row = finding(state)
    assert row['task_state'] == 'known'
    assert row['top_task_ids'] == [sibling['entity_id']]
    assert row['would_wake'] is True


def test_fly_ledger_liveness_is_scoped_to_owner_tasks(tmp_path, monkeypatch):
    ledger = tmp_path / 'ledger.json'
    task_id = task()['entity_id']
    ledger.write_text(json.dumps({'in_flight': {'run': {
        'owner': 'apis-instance', 'task_id': task_id, 'deadline': NOW + 100,
    }}}))
    monkeypatch.setattr(check.fly_jobs, 'ledger_path', lambda: ledger)
    assert check.cloud_job_live('Payments lead session', NOW, {task_id}) is True
    assert check.cloud_job_live('Other lead session', NOW, {'ent_bbbbbbbbbbbbbbbbbbbbbbbb'}) is None
    ledger.write_text(json.dumps({'in_flight': {'run': {'deadline': NOW + 100}}}))
    assert check.cloud_job_live('Payments lead session', NOW, {task_id}) is None


def test_live_owner_job_outside_task_query_does_not_wake(tmp_path, monkeypatch):
    actual_check = check.cloud_job_live
    state = world(tmp_path, monkeypatch, tasks=[task()])
    ledger = tmp_path / 'ledger.json'
    ledger.write_text(json.dumps({'in_flight': {'run': {
        'owner': 'Payments lead session', 'task_id': 'ent_bbbbbbbbbbbbbbbbbbbbbbbb',
        'deadline': NOW + 100,
    }}}))
    monkeypatch.setattr(check.fly_jobs, 'ledger_path', lambda: ledger)
    monkeypatch.setattr(check, 'cloud_job_live', actual_check)
    row = finding(state)
    assert row['cloud_job_live'] is True
    assert row['would_wake'] is False


def test_live_job_without_owner_match_keeps_wake_unknown(tmp_path, monkeypatch):
    ledger = tmp_path / 'ledger.json'
    ledger.write_text(json.dumps({'in_flight': {'run': {
        'owner': 'runner-instance', 'task_id': 'ent_bbbbbbbbbbbbbbbbbbbbbbbb',
        'deadline': NOW + 100,
    }}}))
    monkeypatch.setattr(check.fly_jobs, 'ledger_path', lambda: ledger)
    assert check.cloud_job_live('Payments lead session', NOW, {task()['entity_id']}) is None


def test_aggregate_parent_never_wakes(tmp_path, monkeypatch):
    row = finding(world(tmp_path, monkeypatch, tasks=[task(admission_class='aggregate_parent')]))
    assert row['movable_count'] == 0
    assert row['would_wake'] is False


def test_missing_admission_class_is_unknown(tmp_path, monkeypatch):
    candidate = task()
    del candidate['snapshot']['admission_class']
    row = finding(world(tmp_path, monkeypatch, tasks=[candidate]))
    assert row['would_wake'] is False
    assert row['unknown']


def test_absent_ledger_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(check.fly_jobs, 'ledger_path', lambda: tmp_path / 'absent.json')
    assert check.cloud_job_live('owner', NOW, set()) is None


def test_malformed_ledger_is_unknown(tmp_path, monkeypatch):
    ledger = tmp_path / 'ledger.json'
    ledger.write_text('{broken')
    monkeypatch.setattr(check.fly_jobs, 'ledger_path', lambda: ledger)
    assert check.cloud_job_live('owner', NOW, set()) is None


def test_malformed_ledger_keeps_session_unknown(tmp_path, monkeypatch):
    actual_check = check.cloud_job_live
    state = world(tmp_path, monkeypatch, tasks=[task()])
    ledger = tmp_path / 'ledger.json'
    ledger.write_text('{broken')
    monkeypatch.setattr(check.fly_jobs, 'ledger_path', lambda: ledger)
    monkeypatch.setattr(check, 'cloud_job_live', actual_check)
    row = finding(state)
    assert row['unknown'] == ['Fly ledger unknown']
    assert row['would_wake'] is False


def test_absent_ledger_keeps_session_unknown(tmp_path, monkeypatch):
    actual_check = check.cloud_job_live
    state = world(tmp_path, monkeypatch, tasks=[task()])
    monkeypatch.setattr(check.fly_jobs, 'ledger_path', lambda: tmp_path / 'absent.json')
    monkeypatch.setattr(check, 'cloud_job_live', actual_check)
    row = finding(state)
    assert row['unknown'] == ['Fly ledger unknown']
    assert row['would_wake'] is False


def test_readable_empty_ledger_and_claimable_task_would_wake(tmp_path, monkeypatch):
    actual_check = check.cloud_job_live
    state = world(tmp_path, monkeypatch, tasks=[task()])
    ledger = tmp_path / 'ledger.json'
    ledger.write_text(json.dumps({'in_flight': {}}))
    monkeypatch.setattr(check.fly_jobs, 'ledger_path', lambda: ledger)
    monkeypatch.setattr(check, 'cloud_job_live', actual_check)
    row = finding(state)
    assert row['unknown'] == []
    assert row['would_wake'] is True


def test_absent_role_directory_is_collection_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(check.gate, 'neotoma_credentials', lambda: (None, None))
    document = check.collect(tmp_path / 'absent', NOW)
    assert document['sessions'] == []
    assert document['unknown']


def test_held_lease_never_wakes(tmp_path, monkeypatch):
    candidate = task()
    candidate['snapshot']['claim_evidence'] = {
        'held_lease': True, 'assembly_exclusion': False,
    }
    row = finding(world(tmp_path, monkeypatch, tasks=[candidate]))
    assert row['movable_count'] == 0
    assert row['would_wake'] is False


def test_persistent_assembly_exclusion_never_wakes(tmp_path, monkeypatch):
    candidate = task()
    candidate['snapshot']['claim_evidence'] = {
        'held_lease': False, 'assembly_exclusion': True,
    }
    row = finding(world(tmp_path, monkeypatch, tasks=[candidate]))
    assert row['movable_count'] == 0
    assert row['would_wake'] is False


def test_claim_evidence_reads_lease_and_unresolved_classify_finding(monkeypatch):
    task_id = task()['entity_id']
    batch_id = 'ent_bbbbbbbbbbbbbbbbbbbbbbbb'
    finding_id = 'ent_cccccccccccccccccccccccc'
    graphs = {
        task_id: [
            {'relationship_type': 'ADDRESSED_BY', 'source_entity_id': task_id,
             'target_entity_id': batch_id},
            {'relationship_type': 'LEASE', 'source_entity_id': 'ent_dddddddddddddddddddddddd',
             'target_entity_id': task_id,
             'snapshot': {'expires_at': '2999-01-01T00:00:00Z'}},
        ],
        batch_id: [{'relationship_type': 'REFERS_TO', 'source_entity_id': finding_id,
                    'target_entity_id': batch_id}],
        finding_id: [],
    }
    monkeypatch.setattr(check, '_relationships', lambda entity_id, *_: graphs[entity_id])
    monkeypatch.setattr(check, '_record_get', lambda entity_id, *_: {
        'entity_type': 'finding', 'snapshot': {'kind': 'hold', 'step_name': 'classify'},
    })
    assert check._claim_evidence(task_id, 'https://example.test', 'opaque', NOW) == {
        'held_lease': True, 'assembly_exclusion': True,
    }


def test_claim_evidence_positive_when_graph_has_no_holds(monkeypatch):
    task_id = task()['entity_id']
    batch_id = 'ent_bbbbbbbbbbbbbbbbbbbbbbbb'
    monkeypatch.setattr(check, '_relationships', lambda entity_id, *_: {
        task_id: [{'relationship_type': 'ADDRESSED_BY', 'source_entity_id': task_id,
                   'target_entity_id': batch_id}], batch_id: [],
    }[entity_id])
    assert check._claim_evidence(task_id, 'https://example.test', 'opaque', NOW) == {
        'held_lease': False, 'assembly_exclusion': False,
    }


def test_unreadable_referenced_evidence_keeps_wake_unknown(tmp_path, monkeypatch):
    state = world(tmp_path, monkeypatch, tasks=[])
    candidate = task()
    batch_id = 'ent_bbbbbbbbbbbbbbbbbbbbbbbb'
    finding_id = 'ent_cccccccccccccccccccccccc'
    monkeypatch.setattr(check.gate, '_query', lambda *_: ([candidate], 1))
    monkeypatch.setattr(check, '_checkpoint_open', lambda *_: False)
    monkeypatch.setattr(check, '_relationships', lambda entity_id, *_: {
        candidate['entity_id']: [{'relationship_type': 'ADDRESSED_BY',
                                  'source_entity_id': candidate['entity_id'],
                                  'target_entity_id': batch_id}],
        batch_id: [{'relationship_type': 'REFERS_TO', 'source_entity_id': finding_id,
                    'target_entity_id': batch_id}],
    }[entity_id])
    monkeypatch.setattr(check, '_record_get', lambda *_: {'snapshot': {
        'kind': 'hold', 'step_name': 'classify',
    }})
    monkeypatch.setattr(check, 'read_tasks', REAL_READ_TASKS)
    row = finding(state)
    assert row['task_state'] == 'unknown'
    assert row['would_wake'] is False


def test_partial_relationship_read_is_unknown(monkeypatch):
    monkeypatch.setattr(check, '_record_get', lambda *_: {
        'relationships': [], 'total': 1,
    })
    try:
        check._relationships(task()['entity_id'], 'https://example.test', 'opaque')
    except ValueError:
        pass
    else:
        raise AssertionError('partial relationship read must be unknown')
