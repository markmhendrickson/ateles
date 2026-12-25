import contextlib
import io
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from services.calendar_feed import generator, handler, sources, storage, tokens
from services.calendar_feed.__main__ import main


class CalendarTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.config = {key: str(root / filename) for key, filename in (
            ('token_store_path', 'tokens.json'), ('history_path', 'history.json'),
            ('deny_list_path', 'deny.json'))}
        storage.initialize(self.config['token_store_path'], [])
        storage.initialize(self.config['history_path'], {})
        storage.initialize(self.config['deny_list_path'], [])
        self.now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        self.plans = [{'id': 'private-plan-id', 'title': 'A public lesson',
                       'publish_date': '2026-12-20', 'status': 'scheduled'}]
        self.drafts = []
        self.token = self.issue('reviewer', 'a', '1')

    def issue(self, label, character, identifier):
        with patch.object(tokens.secrets, 'token_hex', side_effect=[character * 64, identifier * 32]):
            return tokens.create(self.config['token_store_path'], label)

    def plan_source(self, _):
        return {'items': self.plans, 'complete': True}

    def draft_source(self, _):
        return {'items': self.drafts, 'complete': True}

    def build(self, days=0):
        return generator.build(self.config, self.plan_source, self.draft_source,
                               self.now + timedelta(days=days))

    def request(self, token):
        return handler.handle('/calendar/' + token + '.ics', self.config,
                              self.plan_source, self.draft_source)

    def draft(self, status='published', **changes):
        value = {'id': 'private-draft-id', 'draft_title': 'A public lesson',
                 'status': status, 'scheduled_date': '2026-12-20',
                 'published_at': '2026-12-20T12:00:00Z',
                 'published_urls': {'x': 'https://x.com/example/status/123'}}
        value.update(changes)
        return value

    def test_edit_preserves_uid(self):
        first = self.build()
        self.plans[0]['publish_date'] = '2026-12-21'
        second = self.build(1)
        def uid(body):
            return next(line for line in body.splitlines() if line.startswith('UID:'))
        self.assertEqual(uid(first), uid(second))
        self.assertIn('DTSTART;VALUE=DATE:20261221', second)
        self.assertNotIn('DTSTART;VALUE=DATE:20261220', second)
        self.assertIn('LAST-MODIFIED:20261216T000000Z', second)
        self.assertEqual(second, self.build(2))

    def test_removal(self):
        first = self.build()
        self.plans = []
        removed = self.build(1)
        uid = next(line for line in first.splitlines() if line.startswith('UID:'))
        self.assertIn(uid, removed)
        self.assertIn('STATUS:CANCELLED', removed)
        self.assertIn('STATUS:CANCELLED', self.build(14))
        self.assertNotIn('BEGIN:VEVENT', self.build(15))
        self.assertNotIn('BEGIN:VEVENT', self.build(16))

    def test_restored_item(self):
        original = self.plans[:]
        self.build()
        self.plans = []
        self.build(1)
        self.plans = original
        self.assertNotIn('STATUS:CANCELLED', self.build(2))

    def test_status_and_matches(self):
        self.drafts = [self.draft()]
        body = self.build()
        self.assertEqual(body.count('BEGIN:VEVENT'), 1)
        self.assertIn('SUMMARY:Posted: A public lesson', body)
        self.assertIn('URL:https://x.com/example/status/123', body)
        self.drafts[0]['status'] = 'scheduled'
        body = self.build(1)
        self.assertIn('SUMMARY:Scheduled: A public lesson', body)
        self.assertNotIn('URL:', body)
        self.drafts = []
        self.assertIn('SUMMARY:Scheduled: A public lesson', self.build(2))

    def test_unmatched_drafts_and_exclusions(self):
        self.plans[0]['status'] = 'unscheduled'
        self.plans.append({'id': 'draft-plan', 'title': 'Unapproved plan',
                           'status': 'scheduled', 'stage': 'draft', 'publish_date': '2026-12-20'})
        self.drafts = [self.draft('draft', draft_title='Private draft'),
                       self.draft('planned', id='planned'), self.draft('error', id='error'),
                       self.draft('scheduled', id='scheduled', draft_title='Future title'),
                       self.draft('published', id='published', draft_title='Public title')]
        body = self.build()
        self.assertEqual(body.count('BEGIN:VEVENT'), 2)
        self.assertIn('Scheduled: Future title', body)
        self.assertIn('Posted: Public title', body)
        self.assertNotIn('Private draft', body)
        self.assertNotIn('A public lesson', body)
        self.assertNotIn('Unapproved plan', body)

    def test_whitelist_and_deny(self):
        fields = ('principle essence real_cases painkiller ambition bottega8_note built_today '
                  'ready_material website_draft_path branch commit dev_url task_id entity_id '
                  'notes stage distribution_channels slug sequence item_kind track').split()
        for field in fields:
            self.plans[0][field] = 'SECRET_' + field
        self.drafts = [self.draft(body='SECRET_BODY')]
        body = self.build()
        history = Path(self.config['history_path']).read_text()
        for value in ['SECRET_' + f for f in fields] + ['SECRET_BODY', 'private-plan-id', 'private-draft-id']:
            self.assertNotIn(value, body)
            self.assertNotIn(value, history)
        storage.write(self.config['deny_list_path'], ['Example Client'])
        self.plans[0]['title'] = 'A lesson for Ｅxample Client'
        before = Path(self.config['history_path']).read_bytes()
        with self.assertRaises(ValueError):
            self.build(1)
        self.assertEqual(before, Path(self.config['history_path']).read_bytes())
        self.assertEqual(self.request(self.token)[0], 503)

    def test_revocation_and_identical_404(self):
        self.assertEqual(self.request(self.token)[0], 200)
        tokens.revoke(self.config['token_store_path'], tokens.listing(self.config['token_store_path'])[0]['id'])
        never = self.request('b' * 64)
        self.assertEqual(never[0], 404)
        self.assertEqual(never, self.request('malformed'))
        self.assertEqual(never, self.request(self.token))
        self.assertIsNone(tokens.resolve(self.config['token_store_path'], self.token))

    def test_hashes_and_cli_listing(self):
        self.assertEqual(tokens.resolve(self.config['token_store_path'], self.token), 'reviewer')
        self.assertNotIn(self.token, Path(self.config['token_store_path']).read_text())
        path = Path(self.directory.name) / 'config.json'
        storage.write(path, self.config)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(['--config', str(path), 'list']), 0)
        self.assertIn('reviewer', output.getvalue())
        self.assertNotIn(self.token, output.getvalue())
        self.assertNotIn('hash', output.getvalue())

    def test_escaping_and_utf8_folding(self):
        title = 'Café, tea; a\\b\n' + '界' * 80
        self.plans[0]['title'] = title
        body = self.build()
        for line in body.split('\r\n'):
            self.assertLessEqual(len(line.encode('utf-8')), 75)
        unfolded = body.replace('\r\n ', '')
        self.assertIn('SUMMARY:Scheduled: Café\\, tea\\; a\\\\b\\n' + '界' * 80, unfolded)
        self.assertTrue(body.endswith('\r\n'))
        self.assertNotIn('\n', body.replace('\r\n', ''))

    def test_timed_event(self):
        self.plans[0]['publish_date'] = '2026-12-20T13:30:00+02:00'
        self.assertIn('DTSTART:20261220T113000Z', self.build())

    def test_bad_store_row_fails_closed(self):
        rows = storage.read(self.config['token_store_path'])
        rows.append({'revoked': None})
        storage.write(self.config['token_store_path'], rows)
        self.assertEqual(self.request(self.token), self.request('b' * 64))
        self.assertEqual(self.request(self.token)[0], 404)

    def test_store_read_failure(self):
        with patch.object(tokens.storage, 'read', side_effect=OSError('fixture failure')):
            self.assertIsNone(tokens.resolve(self.config['token_store_path'], self.token))
            self.assertEqual(self.request(self.token)[0], 404)

    def test_partial_read_and_failed_write_preserve_history(self):
        self.build()
        before = Path(self.config['history_path']).read_bytes()
        with self.assertRaises(ValueError):
            generator.build(self.config, lambda _: {'items': [], 'complete': False}, self.draft_source)
        self.assertEqual(before, Path(self.config['history_path']).read_bytes())
        self.plans = []
        with patch.object(storage.os, 'replace', side_effect=OSError('fixture failure')):
            self.assertEqual(self.request(self.token)[0], 503)
        self.assertEqual(before, Path(self.config['history_path']).read_bytes())

    def test_history_read_failure(self):
        Path(self.config['history_path']).write_text('{')
        self.assertEqual(self.request(self.token)[0], 503)

    def test_ambiguous_match_and_private_url(self):
        self.drafts = [self.draft(), self.draft(id='another')]
        with self.assertRaises(ValueError):
            self.build()
        self.drafts = [self.draft(published_urls={'x': 'http://localhost/private'})]
        with self.assertRaises(ValueError):
            self.build()

    def test_source_switch_and_headers(self):
        self.config['source_mode'] = 'plans'
        body = generator.build(self.config, self.plan_source, lambda _: self.fail('Unexpected source read'))
        self.assertIn('Scheduled: A public lesson', body)
        code, headers, body = self.request(self.token)
        self.assertEqual(code, 200)
        self.assertEqual(headers['Content-Type'], 'text/calendar; charset=utf-8')
        self.assertEqual(headers['Cache-Control'], 'private, max-age=300')
        self.assertNotIn(self.token.encode(), body)

    def test_cli_export_with_fixtures(self):
        root = Path(self.directory.name)
        storage.write(root / 'config.json', self.config)
        storage.write(root / 'fixtures.json', {'plans': self.plan_source(None), 'drafts': self.draft_source(None)})
        result = main(['--config', str(root / 'config.json'), 'export', 'reviewer',
                       str(root / 'feed.ics'), '--fixtures', str(root / 'fixtures.json')])
        self.assertEqual(result, 0)
        self.assertIn(b'SUMMARY:Scheduled: A public lesson', (root / 'feed.ics').read_bytes())

    def test_http_pagination_offline(self):
        config = dict(self.config, instance_base_url='https://instance.example/',
                      plans_path='records', entity_types=['content_schedule_item'])
        responses = [io.BytesIO(json.dumps(page).encode()) for page in (
            {'items': self.plans, 'next': '/records?page=2'},
            {'items': [], 'complete': True})]
        with patch.object(sources, 'build_opener') as opener:
            opener.return_value.open.side_effect = responses
            self.assertEqual(sources.fetch_plans(config)['items'], self.plans)
            self.assertEqual(opener.return_value.open.call_count, 2)

    def test_missing_deny_list_refuses(self):
        Path(self.config['deny_list_path']).unlink()
        self.assertEqual(self.request(self.token)[0], 503)

    def test_token_cli_create_revoke_local(self):
        path = Path(self.directory.name) / 'config.json'
        storage.write(path, self.config)
        output = io.StringIO()
        with patch.object(tokens.secrets, 'token_hex', side_effect=['c' * 64, '2' * 32]):
            with contextlib.redirect_stdout(output), patch.object(output, 'isatty', return_value=True):
                self.assertEqual(main(['--config', str(path), 'create', 'second']), 0)
        self.assertEqual(output.getvalue(), 'c' * 64 + '\n')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(['--config', str(path), 'revoke-local', '2' * 32]), 0)
        self.assertIn('Local token record updated only', output.getvalue())
        self.assertIsNone(tokens.resolve(self.config['token_store_path'], 'c' * 64))

    def test_init_preserves_existing_history(self):
        self.build()
        before = storage.read(self.config['history_path'])
        path = Path(self.directory.name) / 'config.json'
        storage.write(path, self.config)
        self.assertEqual(main(['--config', str(path), 'init']), 0)
        self.assertEqual(storage.read(self.config['history_path']), before)


if __name__ == '__main__':
    unittest.main()
