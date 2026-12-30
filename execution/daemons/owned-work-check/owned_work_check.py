#!/usr/bin/env python3
"""Read-only owned-work check. Only the findings pair is written, unless --print."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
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
OPEN_STATUSES = frozenset({'open', 'todo', 'in_progress', 'ready', 'queued', 'backlog'})
HELD_STATUSES = frozenset({'awaiting_approval', 'approved', 'routed', 'parked'})
OPEN_CHECKPOINT_STATUSES = frozenset({'open', 'awaiting_operator', 'requires_fresh_approval'})
CLOSED_CHECKPOINT_STATUSES = frozenset({'approved', 'rejected', 'declined', 'superseded', 'approved_no_release'})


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
            if fields.get('status') in OPEN_STATUSES:
                fields['open_checkpoint'] = _checkpoint_open(row['entity_id'], base, bearer)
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
    if not path.exists():
        return False
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        entries = data['in_flight']
        if not isinstance(entries, dict):
            return None
        if any(not isinstance(entry, dict) or not isinstance(entry.get('deadline'), (int, float))
               or isinstance(entry.get('deadline'), bool) for entry in entries.values()):
            return None
        # Reuse the script's live definition, including its settlement grace.
        if fly_jobs.count_in_flight(path, now) == 0:
            return False
        live_entries = [entry for entry in entries.values() if fly_jobs._live(entry, now)]
        for entry in live_entries:
            if not isinstance(entry, dict) or not isinstance(entry.get('task_id'), str):
                return None
        return any(entry['task_id'] in task_ids for entry in live_entries)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _movable(row: dict, owner: str) -> bool:
    fields = gate._fields(row, owner, None)
    status = fields.get('status')
    if not isinstance(status, str):
        raise ValueError('task status unknown')
    if status in HELD_STATUSES or status not in OPEN_STATUSES:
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
    try:
        paths = sorted(state_dir.glob('*-role.json'))
    except OSError:
        paths = []
    base, bearer = gate.neotoma_credentials()
    for path in paths:
        session_id = path.name[:-len('-role.json')]
        row = {'session_id': session_id, 'role': None, 'owner': None,
               'idle_minutes': None, 'activity_state': 'activity unknown',
               'task_state': 'unknown', 'movable_count': None, 'top_task_ids': [],
               'cloud_job_live': None, 'would_wake': False}
        sessions.append(row)
        try:
            assignment = gate.read_assigned_role(session_id)
            if assignment is None:
                continue
            role, task_owner = assignment
            if gate.role_kind(role) != 'gated':
                sessions.pop()
                continue
            owner = task_owner or role + ' session'
            row['role'], row['owner'] = role, owner
            if canonical_assignee(owner) is None:
                row['task_state'] = 'no owner'
                continue
            if not (base and bearer):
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
                continue
            row['activity_state'] = 'known'
            row['idle_minutes'] = round((now - stamp) / 60, 1)
            row['cloud_job_live'] = cloud_job_live(owner, now, {task['entity_id'] for task in tasks})
            row['would_wake'] = (row['idle_minutes'] >= IDLE_MINUTES
                                 and bool(movable) and row['cloud_job_live'] is False)
        except Exception:  # noqa: BLE001 - any uncertain read prevents a wake suggestion
            row['task_state'] = 'unknown'
            row['idle_minutes'] = None
            row['would_wake'] = False
    return {'schema_version': 1, 'generated_at': datetime.fromtimestamp(now, timezone.utc).isoformat(),
            'idle_threshold_minutes': IDLE_MINUTES, 'sessions': sessions}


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
    for row in document['sessions']:
        lines.append(f"{row['session_id']}: idle={row['idle_minutes']}m movable={row['movable_count']} "
                     f"cloud_live={row['cloud_job_live']} would_wake={row['would_wake']} "
                     f"task_state={row['task_state']} activity={row['activity_state']}")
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
