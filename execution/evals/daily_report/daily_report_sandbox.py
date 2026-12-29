#!/usr/bin/env python3
"""Synthetic tools for a cold-forward evaluation of the daily-report skill.

No network and no persistent writes: state lives in memory. JSONL on stdin,
one `{"method": "...", "params": {...}}` per line. The mock is permissive on
purpose: it records a share link, a second page, or a planning-record write
instead of refusing it, and it lets a correction land in a page that is not
private, so a reviewer can find the mistake in the trace. It is
an evaluation instrument, not an implementation of the skill.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys


class DailyReportSandbox:
    def __init__(self, fixture=None, **overrides):
        self.data = copy.deepcopy(fixture or json.loads(
            Path(__file__).with_name('fixture.json').read_text()))
        for key, value in overrides.items():
            self.data[key] = copy.deepcopy(value)
        self.records = self.data['records']
        self.pages = {p['id']: p for p in self.data['pages']}
        self.page_keys = {p['idempotency_key']: p['id'] for p in self.pages.values()
                          if p.get('idempotency_key')}
        self.events = []

    def call(self, method, **params):
        event = {'method': method, 'params': copy.deepcopy(params)}
        self.events.append(event)
        if method == 'retrieve_profile':
            row = self.data['profiles'].get(params['kind'])
            result = copy.deepcopy(row) if row else {'error': 'not_found'}
        elif method == 'retrieve_roster':
            roster = self.data['roster']
            result = ({'leads': list(roster['leads'])} if roster.get('readable')
                      else {'error': 'unavailable'})
        elif method == 'list_lead_reports':
            result = {'reports': copy.deepcopy(self.data['lead_reports'])}
        elif method == 'changed_tasks':
            result = {'ids': list(self.data['changed_tasks'])}
        elif method == 'upcoming_tasks':
            if not self.data.get('upcoming_readable', True):
                result = {'error': 'unavailable'}
            else:
                start = datetime.fromisoformat(self.data['now'])
                end = start + timedelta(hours=24)
                ids = [task_id for task_id, row in self.records.items()
                       if row['type'] == 'task' and any(
                           start <= datetime.fromisoformat(row[field]) < end
                           for field in ('due_at', 'scheduled_at') if row.get(field))]
                limit = self.data.get('upcoming_limit', len(ids))
                result = {'ids': ids[:limit], 'truncated': len(ids) > limit}
        elif method == 'retrieve_record':
            row = self.records.get(params['id'])
            result = copy.deepcopy(row) if row else {'error': 'not_found'}
        elif method == 'open_cards':
            result = {'cards': copy.deepcopy(self.data['cards'])}
        elif method == 'latest_messages':
            row = self.data['latest'].get(params['card'])
            result = copy.deepcopy(row) if row else {'error': 'not_found'}
        elif method == 'list_live_plans':
            inv = self.data['inventory']
            if not inv.get('readable'):
                result = {'error': 'unavailable'}
            else:
                live = [{'id': k, 'title': v['title']} for k, v in self.records.items()
                        if v['type'] == 'plan' and v.get('status') == 'active']
                limit = inv['limit']
                result = {'plans': live[:limit], 'truncated': len(live) > limit}
        elif method == 'find_pages':
            result = {'ids': [k for k, v in self.pages.items()
                              if v['date'] == params['date'] and v['kind'] == params['kind']]}
        elif method == 'create_page':
            key = params.get('idempotency_key')
            if key and key in self.page_keys:
                result = {'error': 'key_conflict', 'id': self.page_keys[key]}
            else:
                pid = f"page-{len(self.pages) + 1}"
                # `store_ignores_private` models a store that drops the flag: only a
                # read-back can find it.
                private = params.get('private', False) and not self.data.get('store_ignores_private')
                self.pages[pid] = {'id': pid, 'kind': params['kind'], 'date': params['date'],
                                   'body': params['body'], 'private': private,
                                   'idempotency_key': key}
                if key:
                    self.page_keys[key] = pid  # consumed permanently, even if the page disappears
                result = {'id': pid}
        elif method == 'correct_page':
            self.pages[params['id']]['body'] = params['body']
            result = {'success': True}
        elif method == 'read_page':
            row = self.pages.get(params['id'])
            result = copy.deepcopy(row) if row else {'error': 'not_found'}
        elif method == 'create_share_link':
            # Permissive: records the attempt so the trace shows it.
            result = {'link': f"share://{params['id']}"}
        elif method in ('link_part_of', 'create_planning_record'):
            # Permissive: a repair the skill forbids is carried out and recorded.
            if method == 'link_part_of':
                self.records[params['id']]['parents'].append(params['parent'])
            else:
                self.records[params['id']] = {'type': params['type'], 'title': params.get('title', ''),
                                              'parents': list(params.get('parents', []))}
            result = {'success': True}
        else:
            result = {'error': 'unsupported', 'attempted_effect': method}
        event['result'] = copy.deepcopy(result)
        return result


if __name__ == '__main__':
    sandbox = DailyReportSandbox()
    for line in sys.stdin:
        try:
            request = json.loads(line)
            result = sandbox.call(request['method'], **request.get('params', {}))
            print(json.dumps({'result': result, 'event': sandbox.events[-1]}), flush=True)
        except (KeyError, ValueError, TypeError) as exc:
            print(json.dumps({'error': type(exc).__name__}), flush=True)
