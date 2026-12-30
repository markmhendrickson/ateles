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
        monkeypatch.setattr(check, 'read_tasks', lambda *_: tasks or [])
    return state


def task(status='in_progress', blocked_reason='', assigned_to='Payments lead session', checkpoint=False):
    return {'entity_id': 'ent_aaaaaaaaaaaaaaaaaaaaaaaa', 'snapshot': {
        'assigned_to': assigned_to, 'status': status, 'blocked_reason': blocked_reason,
        'open_checkpoint': checkpoint,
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
    rows = check.read_tasks('Payments lead session', 'https://example.test', 'opaque')
    assert rows[0]['snapshot']['open_checkpoint'] is False
    assert [body['entity_type'] for body in seen] == ['task', 'checkpoint_brief']
    assert seen[0]['limit'] <= 100


def test_fly_ledger_liveness_is_scoped_to_owner_tasks(tmp_path, monkeypatch):
    ledger = tmp_path / 'ledger.json'
    task_id = task()['entity_id']
    ledger.write_text(json.dumps({'in_flight': {'run': {
        'owner': 'apis-instance', 'task_id': task_id, 'deadline': NOW + 100,
    }}}))
    monkeypatch.setattr(check.fly_jobs, 'ledger_path', lambda: ledger)
    assert check.cloud_job_live('Payments lead session', NOW, {task_id}) is True
    assert check.cloud_job_live('Other lead session', NOW, {'ent_bbbbbbbbbbbbbbbbbbbbbbbb'}) is False
    ledger.write_text(json.dumps({'in_flight': {'run': {'deadline': NOW + 100}}}))
    assert check.cloud_job_live('Payments lead session', NOW, {task_id}) is None
