#!/usr/bin/env python3
"""Read-only owned-work findings; missing claim, role, or ledger evidence is unknown."""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / '.claude' / 'hooks'))
import idle_stop_gate as gate  # noqa: E402
from execution.scripts import fly_jobs_in_flight as fly_jobs  # noqa: E402


def _ownership_helper():
    # routing.py re-exports this helper; importing its package initializer needs
    # the full daemon environment, which this standalone reader does not have.
    path = ROOT / 'lib/daemon_runtime/task_ownership.py'
    spec = importlib.util.spec_from_file_location('task_ownership', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


canonical_assignee = _ownership_helper().canonical_assignee


def _delivery_check():
    path = ROOT / 'execution/daemons/codex-delivery-check/codex_delivery_check.py'
    spec = importlib.util.spec_from_file_location('codex_delivery_check', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


cdc = _delivery_check()
IDLE_MINUTES = 60
TASK_SECONDS = 20
TASK_PAGE = 100
TASK_MAX = 200
OPEN_CHECKPOINT_STATUSES = frozenset({'open', 'awaiting_operator', 'requires_fresh_approval'})
CLOSED_CHECKPOINT_STATUSES = frozenset({'approved', 'rejected', 'declined', 'superseded', 'approved_no_release'})
TERMINAL_STATUSES = frozenset({'done', 'complete', 'completed', 'closed', 'cancelled',
                               'canceled', 'declined', 'rejected', 'superseded', 'failed',
                               'finished', 'replaced', 'verified'})


def _record_get(entity_id: str, base: str, bearer: str, suffix: str = '') -> dict:
    if not re.fullmatch(r'ent_[A-Za-z0-9_]+', entity_id):
        raise ValueError('invalid record subject')
    if not gate._credentials_valid(base, bearer):
        raise ValueError('address not allowed')
    request = urllib.request.Request(
        base.rstrip('/') + f'/entities/{entity_id}{suffix}',
        headers={'Authorization': f'Bearer {bearer}'},
    )
    with urllib.request.build_opener(gate.si._NoRedirectHandler).open(request, timeout=5) as response:
        raw = response.read(gate._MAX_BYTES + 1)
    if len(raw) > gate._MAX_BYTES:
        raise ValueError('record response oversized')
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('record unreadable')
    return data


def _relationships(entity_id: str, base: str, bearer: str) -> list[dict]:
    """Complete live relationships, or an error; no partial graph can prove absence."""
    data = _record_get(entity_id, base, bearer, '/relationships')
    if not isinstance(data, dict) or not isinstance(data.get('relationships'), list):
        raise ValueError('relationships unreadable')
    rows = data['relationships']
    total = data.get('total')
    arrays = data.get('outgoing'), data.get('incoming')
    complete = (type(total) is int and total == len(rows)) or (
        all(isinstance(part, list) for part in arrays) and arrays[0] + arrays[1] == rows)
    if (not complete or data.get('next_cursor') is not None or data.get('has_more') is True
            or ('total' in data and (type(total) is not int or total != len(rows)))
            or (any(part is not None for part in arrays) and
                not (all(isinstance(part, list) for part in arrays) and arrays[0] + arrays[1] == rows))
            or ('complete' in data and data['complete'] is not True)
            or ('offset' in data and data['offset'] != 0)
            or any(not isinstance(row, dict) or type(row.get('is_live')) not in (bool, int)
                   or row['is_live'] not in (0, 1)
                   for row in rows)):
        raise ValueError('relationships incomplete or malformed')
    return [row for row in rows if row['is_live'] == 1]


def _claim_evidence(task_id: str, base: str, bearer: str, now: float) -> dict:
    """Read lease and unresolved assembly finding from the record graph."""
    edges = _relationships(task_id, base, bearer)
    held = False
    batches = []
    for edge in edges:
        if edge.get('relationship_type') == 'LEASE' and edge.get('target_entity_id') == task_id:
            fields = edge.get('snapshot')
            if not isinstance(fields, dict):
                raise ValueError('lease unreadable')
            try:
                expires = datetime.fromisoformat(fields['expires_at'].replace('Z', '+00:00')).timestamp()
                returned = fields.get('returned_at')
                if returned is not None:
                    datetime.fromisoformat(returned.replace('Z', '+00:00'))
            except (KeyError, AttributeError, ValueError, TypeError) as exc:
                raise ValueError('lease date unreadable') from exc
            held |= returned is None and expires > now
        if edge.get('relationship_type') == 'ADDRESSED_BY' and edge.get('source_entity_id') == task_id:
            batches.append(edge.get('target_entity_id'))
    if not batches or any(not isinstance(batch, str) for batch in batches):
        raise ValueError('workflow batch unknown')
    assembly = False
    for batch in batches:
        for edge in _relationships(batch, base, bearer):
            if edge.get('relationship_type') != 'REFERS_TO' or edge.get('target_entity_id') != batch:
                continue
            finding_id = edge.get('source_entity_id')
            if not isinstance(finding_id, str):
                raise ValueError('finding id unreadable')
            finding = _record_get(finding_id, base, bearer)
            if (not isinstance(finding, dict) or not isinstance(finding.get('entity_type'), str)
                    or not finding['entity_type'].strip()):
                raise ValueError('referenced record unreadable')
            if finding['entity_type'] != 'finding':
                continue
            fields = finding.get('snapshot')
            if isinstance(fields, dict) and 'snapshot' in fields:
                fields = fields['snapshot']
            if not isinstance(fields, dict):
                raise ValueError('finding unreadable')
            if fields.get('kind') == 'hold' and fields.get('step_name') == 'classify':
                assembly |= not any(rel.get('relationship_type') == 'PART_OF'
                                    and rel.get('source_entity_id') == finding_id
                                    for rel in _relationships(finding_id, base, bearer))
    return {'held_lease': held, 'assembly_exclusion': assembly}


def role_state_dir() -> Path:
    project = os.environ.get('CLAUDE_PROJECT_DIR') or str(ROOT)
    return Path(project) / '.claude/.session_state'


def findings_dir() -> Path:
    return cdc.default_state_path().parent


def _checkpoint_open(task_id: str, base: str, bearer: str) -> bool:
    """An incomplete or malformed checkpoint listing makes the task unknown."""
    body = {
        'entity_type': 'checkpoint_brief', 'include_snapshots': True,
        'limit': TASK_PAGE, 'offset': 0,
        'snapshot_filters': {'task_entity_id': {'op': 'eq', 'value': task_id}},
    }
    data = gate._ask(base, bearer, body)
    rows, total, offset = data.get('entities'), data.get('total'), data.get('offset')
    if (not isinstance(rows, list) or type(total) is not int or total > TASK_PAGE
            or type(offset) is not int or offset != 0 or len(rows) != total):
        raise ValueError('checkpoint read incomplete')
    open_found = False
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('entity_id'), str):
            raise ValueError('checkpoint row unreadable')
        snapshot = row.get('snapshot')
        if isinstance(snapshot, dict) and 'snapshot' in snapshot:
            snapshot = snapshot['snapshot']
        if not isinstance(snapshot, dict) or snapshot.get('task_entity_id') != task_id:
            raise ValueError('checkpoint row unreadable')
        status = snapshot.get('status')
        if status in OPEN_CHECKPOINT_STATUSES:
            if snapshot.get('reason') != 'unclaimed_step':
                open_found = True
        elif status not in CLOSED_CHECKPOINT_STATUSES:
            raise ValueError('checkpoint status unknown')
    return open_found


def read_tasks(owner: str, base: str, bearer: str) -> list[dict]:
    """Bound the entire owner read to 20 seconds, including checkpoint reads."""
    def read():
        rows = []
        total_expected = None
        while True:
            page, total = gate._query(owner, base, bearer, None, TASK_PAGE, len(rows))
            if total > TASK_MAX or (total_expected is not None and total != total_expected):
                raise ValueError('task read incomplete')
            if len({r['entity_id'] for r in page + rows}) != len(page) + len(rows):
                raise ValueError('task read repeated row')
            rows.extend(page)
            total_expected = total
            if len(rows) == total:
                break
        for row in rows:
            fields = gate._fields(row, owner, None)
            admission = fields.get('admission_class')
            if admission not in ('workflow_entering', 'aggregate_parent'):
                raise ValueError('admission class unknown')
            if admission == 'aggregate_parent':
                continue
            if fields.get('status') not in TERMINAL_STATUSES:
                fields['open_checkpoint'] = _checkpoint_open(row['entity_id'], base, bearer)
                fields['claim_evidence'] = _claim_evidence(row['entity_id'], base, bearer, time.time())
        return rows
    return gate._within_limit(time.monotonic() + TASK_SECONDS, read)


def activity_time(session_id: str, role: str) -> float | None:
    """Codex thread update or Claude transcript mtime; absence stays unknown."""
    if 'codex' in role.casefold():
        thread = cdc._thread_index(cdc.codex_home() / 'state_5.sqlite').get(session_id)
        stamp = thread.get('updated_at_ms') if thread else None
        return stamp / 1000 if type(stamp) is int and stamp > 0 else None
    if not re.fullmatch(r'[A-Za-z0-9_-]+', session_id):
        return None
    root = Path.home() / '.claude/projects'
    candidates = list(root.glob(f'*/{session_id}.jsonl'))
    if len(candidates) != 1:
        return None
    try:
        return candidates[0].stat().st_mtime
    except OSError:
        return None


def cloud_job_live(owner: str, now: float, task_ids: set[str]) -> bool | None:
    """Use Fly ledger liveness, scoped to the task owner; unknown is restrictive."""
    path = fly_jobs.ledger_path()
    try:
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding='utf-8'))
        entries = data['in_flight']
        if not isinstance(entries, dict):
            return None
        if any(not isinstance(entry, dict) or type(entry.get('deadline')) not in (int, float)
               or not math.isfinite(float(entry['deadline']))
               or not isinstance(entry.get('task_id'), str) for entry in entries.values()):
            return None
        live_entries = [entry for entry in entries.values() if fly_jobs._live(entry, now)]
        unknown_owner = False
        for entry in live_entries:
            if entry['task_id'] in task_ids or canonical_assignee(entry.get('owner')) == canonical_assignee(owner):
                return True
            task_owner = entry.get('task_owner')
            if not isinstance(task_owner, str) or canonical_assignee(task_owner) is None:
                unknown_owner = True
            elif canonical_assignee(task_owner) == canonical_assignee(owner):
                return True
        return None if unknown_owner else False
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None


def _movable(row: dict, owner: str) -> bool:
    fields = gate._fields(row, owner, None)
    admission = fields.get('admission_class')
    if admission not in ('workflow_entering', 'aggregate_parent'):
        raise ValueError('admission class unknown')
    if admission == 'aggregate_parent':
        return False
    status = fields.get('status')
    if not isinstance(status, str):
        raise ValueError('task status unknown')
    status = status.strip().casefold()
    if status in TERMINAL_STATUSES:
        return False
    if status not in gate.WORKING + gate.OTHER:
        raise ValueError('task status unknown')
    evidence = fields.get('claim_evidence')
    if (not isinstance(evidence, dict) or type(evidence.get('held_lease')) is not bool
            or type(evidence.get('assembly_exclusion')) is not bool):
        raise ValueError('claim evidence unknown')
    if evidence['held_lease'] or evidence['assembly_exclusion']:
        return False
    blocker = fields.get('blocked_reason')
    if blocker is not None and not isinstance(blocker, str):
        raise ValueError('blocker unknown')
    if fields.get('open_checkpoint') is True:
        return False
    if fields.get('open_checkpoint') is not False:
        raise ValueError('checkpoint unknown')
    return canonical_assignee(fields.get('assigned_to')) == canonical_assignee(owner) and bool(canonical_assignee(owner)) and not (blocker and gate._has_blocker(blocker))


def collect(state_dir: Path, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    sessions = []
    unknown = []
    try:
        if not state_dir.is_dir():
            raise FileNotFoundError('role directory absent')
        paths = sorted(state_dir.glob('*-role.json'))
    except OSError as exc:
        paths = []
        unknown.append(f'role directory unknown: {type(exc).__name__}')
    base, bearer = gate.neotoma_credentials()
    for path in paths:
        session_id = path.name[:-len('-role.json')]
        row = {'session_id': session_id, 'role': None, 'owner': None,
               'idle_minutes': None, 'activity_state': 'activity unknown',
               'task_state': 'unknown', 'movable_count': None, 'top_task_ids': [],
               'cloud_job_live': None, 'would_wake': False, 'unknown': []}
        sessions.append(row)
        try:
            assignment = gate.read_assigned_role(session_id)
            if assignment is None:
                row['unknown'].append('role assignment unknown')
                continue
            role, task_owner = assignment
            if gate.role_kind(role) != 'gated':
                sessions.pop()
                continue
            owner = task_owner or role + ' session'
            row['role'], row['owner'] = role, owner
            if canonical_assignee(owner) is None:
                row['task_state'] = 'no owner'
                row['unknown'].append('task owner unknown')
                continue
            if not (base and bearer):
                row['unknown'].append('task credentials unavailable')
                continue
            tasks = read_tasks(owner, base, bearer)
            movable = [task['entity_id'] for task in tasks if _movable(task, owner)]
            row['task_state'] = 'known'
            row['movable_count'] = len(movable)
            row['top_task_ids'] = movable[:3]
            try:
                stamp = activity_time(session_id, role)
            except (OSError, ValueError):
                stamp = None
            if stamp is None or stamp <= 0 or stamp > now:
                row['unknown'].append('activity unknown')
                continue
            row['activity_state'] = 'known'
            row['idle_minutes'] = round((now - stamp) / 60, 1)
            row['cloud_job_live'] = cloud_job_live(owner, now, {task['entity_id'] for task in tasks})
            if row['cloud_job_live'] is None:
                row['unknown'].append('Fly ledger unknown')
            row['would_wake'] = (row['idle_minutes'] >= IDLE_MINUTES
                                 and bool(movable) and row['cloud_job_live'] is False)
        except Exception as exc:  # noqa: BLE001 - any uncertain read prevents a wake suggestion
            row['task_state'] = 'unknown'
            row['idle_minutes'] = None
            row['would_wake'] = False
            row['unknown'].append(f'task or role evidence unknown: {type(exc).__name__}')
    return {'schema_version': 1, 'generated_at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
            'idle_threshold_minutes': IDLE_MINUTES, 'sessions': sessions, 'unknown': unknown}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--print', action='store_true', dest='print_only')
    args = parser.parse_args(argv)
    document = collect(role_state_dir())
    if args.print_only:
        print(json.dumps(document, indent=2, sort_keys=True))
        return 0
    folder = findings_dir()
    lines = ['Owned work findings', f"Generated: {document['generated_at']}"]
    for reason in document['unknown']:
        lines.append(f'Unknown: {reason}')
    for row in document['sessions']:
        lines.append(f"{row['session_id']}: idle={row['idle_minutes']}m movable={row['movable_count']} "
                     f"cloud_live={row['cloud_job_live']} would_wake={row['would_wake']} "
                     f"task_state={row['task_state']} activity={row['activity_state']}")
        for reason in row['unknown']:
            lines.append(f"  Unknown: {reason}")
    folder.mkdir(parents=True, exist_ok=True)
    text_path = folder / 'owned-work-findings.txt'
    fd, temporary = tempfile.mkstemp(dir=folder, prefix=text_path.name + '.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            output.write('\n'.join(lines) + '\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, text_path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    cdc.write_findings(folder / 'owned-work-findings.json', document)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
