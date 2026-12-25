import contextlib
import io
import json
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from services.calendar_feed import bootstrap, generator, publish, server, storage, tokens
from services.calendar_feed.__main__ import main as admin_main

TOKEN = 'a' * 64
OTHER = 'b' * 64
SECRET = 's' * 32
CALENDAR = generator.render({}, []).encode()


def event_calendar(title):
    history = {'c' * 64 + '@content-calendar.invalid': {
        'event': {'title': title, 'date': '2026-12-20', 'marker': 'Scheduled', 'url': None},
        'modified': '2026-12-15T00:00:00+00:00', 'removed': None}}
    return generator.render(history, []).encode()


def url_calendar(url):
    history = {'c' * 64 + '@content-calendar.invalid': {
        'event': {'title': 'A public lesson', 'date': '2026-12-20', 'marker': 'Posted', 'url': url},
        'modified': '2026-12-15T00:00:00+00:00', 'removed': None}}
    return generator.render(history, []).encode()


@pytest.fixture
def running_server():
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / 'deny.json').write_text(json.dumps(['Example Client']))
        (root / 'feeds').mkdir()
        instance = SimpleNamespace(data_dir=root / 'feeds', deny_list_path=root / 'deny.json',
                                   secret=SECRET, failures={}, failure_lock=__import__('threading').Lock())
        yield instance, root


def request(instance, method, path, body=None, headers=None):
    handler = server.FeedHandler.__new__(server.FeedHandler)
    handler.server = instance
    handler.path = path
    handler.client_address = ('127.0.0.1', 0)
    handler.headers = {**(headers or {})}
    if body is not None:
        handler.headers.setdefault('Content-Length', str(len(body)))
    handler.rfile = io.BytesIO(body or b'')
    handler.wfile = io.BytesIO()
    result_headers = {}
    result_status = []
    handler.send_response_only = lambda status, message=None: result_status.append(status)
    handler.send_header = lambda name, value: result_headers.__setitem__(name, value)
    handler.end_headers = lambda: None
    getattr(handler, 'do_' + method)()
    return result_status[0], result_headers, handler.wfile.getvalue()


class FakeOpener:
    def __init__(self, instance):
        self.instance = instance

    def open(self, request_value, timeout):
        from urllib.parse import urlsplit
        headers = {name.title(): value for name, value in request_value.header_items()}
        status, _, _ = request(self.instance, request_value.get_method(),
                               urlsplit(request_value.full_url).path,
                               request_value.data, headers)
        class Response:
            def __init__(self, status):
                self.status = status
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return None
        return Response(status)


def put(instance, token=TOKEN, body=CALENDAR, secret=SECRET, content_type='text/calendar'):
    headers = {'Authorization': 'Bearer ' + secret, 'Content-Type': content_type}
    return request(instance, 'PUT', '/p/' + token + '.ics', body, headers)


def test_read_route_and_headers(running_server):
    instance, _ = running_server
    assert put(instance)[0] == 204
    status, headers, body = request(instance, 'GET', '/f/' + TOKEN + '.ics')
    assert (status, body) == (200, CALENDAR)
    assert headers['Content-Type'] == 'text/calendar; charset=utf-8'
    assert headers['Cache-Control'] == 'private, max-age=300'
    assert headers['X-Robots-Tag'] == 'noindex, nofollow'
    assert 'Set-Cookie' not in headers
    assert 'Server' not in headers


@pytest.mark.parametrize('path', [
    '/f/' + 'a' * 63 + '.ics', '/f/' + 'a' * 65 + '.ics', '/f/' + 'z' * 64 + '.ics',
    '/f/', '/', '/f/../' + TOKEN + '.ics', '/f/%2e%2e/' + TOKEN + '.ics',
    '/p/' + TOKEN + '.ics', '/f/' + TOKEN + '.ics?x=1',
])
def test_bad_read_paths_identical_404(running_server, path):
    instance, _ = running_server
    assert put(instance)[0] == 204
    assert request(instance, 'GET', path)[::2] == (404, b'Not found\n')


def test_wrong_method_on_read_path(running_server):
    instance, _ = running_server
    assert put(instance)[0] == 204
    assert request(instance, 'POST', '/f/' + TOKEN + '.ics')[::2] == (404, b'Not found\n')
    assert request(instance, 'HEAD', '/f/' + TOKEN + '.ics')[0] == 404


def test_wrong_get_content_type(running_server):
    instance, _ = running_server
    assert put(instance)[0] == 204
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics', headers={'Content-Type': 'text/plain'})[0] == 404


def test_wrong_put_content_type(running_server):
    instance, _ = running_server
    assert put(instance, content_type='text/plain')[0] == 404


def test_auth_missing_wrong_and_constant_time(running_server):
    instance, _ = running_server
    assert request(instance, 'PUT', '/p/' + TOKEN + '.ics', CALENDAR,
                   {'Content-Type': 'text/calendar'})[0] == 401
    with patch.object(server.hmac, 'compare_digest', wraps=server.hmac.compare_digest) as compare:
        assert put(instance, secret='w' * 32)[0] == 401
        assert compare.called
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404


def test_non_ascii_auth_is_detail_free_401(running_server):
    instance, _ = running_server
    assert request(instance, 'PUT', '/p/' + TOKEN + '.ics', CALENDAR,
                   {'Content-Type': 'text/calendar', 'Authorization': 'Bearer ø'})[::2] == (
                       401, b'Unauthorized\n')


def test_short_or_missing_secret_refuses_start(tmp_path):
    for value in (None, '', 'short'):
        with pytest.raises(ValueError):
            server.FeedServer(('127.0.0.1', 0), tmp_path / 'feeds', tmp_path / 'deny.json', value)


def test_rate_limit_failure_per_address(running_server):
    instance, _ = running_server
    for _ in range(5):
        assert put(instance, secret='w' * 32)[0] == 401
    assert put(instance)[0] == 401


def test_atomic_write_preserves_old_on_replace_failure(running_server):
    instance, root = running_server
    assert put(instance)[0] == 204
    target = root / 'feeds' / (TOKEN + '.ics')
    old = target.read_bytes()
    changed = event_calendar('A public lesson')
    with patch.object(server.os, 'replace', side_effect=OSError('fixture failure')):
        assert put(instance, body=changed)[0] == 503
    assert target.read_bytes() == old
    assert sorted((root / 'feeds').iterdir()) == [target]


def test_directory_sync_failure_preserves_old_feed(running_server):
    instance, root = running_server
    old = event_calendar('Old public lesson')
    assert put(instance, body=old)[0] == 204
    target = root / 'feeds' / (TOKEN + '.ics')
    original = server.os.fsync
    calls = 0
    def fail_second(fd):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError('fixture directory sync failure')
        return original(fd)
    with patch.object(server.os, 'fsync', side_effect=fail_second):
        assert put(instance, body=event_calendar('New public lesson'))[0] == 503
    assert target.read_bytes() == old
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[::2] == (200, old)


def test_size_cap(running_server):
    instance, _ = running_server
    one = event_calendar('A public lesson')
    start = one.index(b'BEGIN:VEVENT')
    end = one.index(b'END:VEVENT') + len(b'END:VEVENT\r\n')
    oversized = one[:start] + one[start:end] * 2300 + one[end:]
    assert len(oversized) > server.MAX_BODY
    assert put(instance, body=oversized)[0] == 404


def test_bad_calendar_envelope(running_server):
    instance, _ = running_server
    assert put(instance, body=b'NOT A CALENDAR')[0] == 404
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404


def test_deny_list_rejects_body(running_server):
    instance, _ = running_server
    body = event_calendar('Example Client update')
    assert put(instance, body=body)[0] == 404
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404


def test_delete_removes_access(running_server):
    instance, _ = running_server
    assert put(instance)[0] == 204
    assert request(instance, 'DELETE', '/p/' + TOKEN + '.ics', headers={'Authorization': 'Bearer ' + SECRET})[0] == 204
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404


def test_publisher_revocation_takes_down_next_get(running_server):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    (local / 'deny.json').write_text('[]')
    storage.initialize(local / publish.MANIFEST, [])
    config = {'token_store_path': str(root / 'tokens.json'),
              'history_path': str(root / 'history.json'),
              'deny_list_path': str(root / 'deny.json')}
    storage.initialize(config['token_store_path'], [])
    storage.initialize(config['history_path'], {})
    storage.write(root / 'config.json', config)
    with patch.object(tokens.secrets, 'token_hex', side_effect=[TOKEN, '1' * 32]):
        tokens.create(config['token_store_path'], 'synthetic label')
    (local / (TOKEN + '.ics')).write_bytes(CALENDAR)
    publish.publish(local, 'http://localhost:8080', SECRET, FakeOpener(instance))
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 200
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        assert admin_main(['--config', str(root / 'config.json'), 'revoke-local', '1' * 32,
                           '--publisher-directory', str(local)]) == 0
    assert TOKEN not in output.getvalue()
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 200
    assert not (local / (TOKEN + '.ics')).exists()
    assert publish.publish(local, 'http://localhost:8080', SECRET, FakeOpener(instance)) == (0, 1)
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404


@pytest.mark.parametrize(('encoded', 'denied'), [
    ('Example%20Client', 'Example Client'),
    ('Example%2520Client', 'Example Client'),
    ('Example%2fClient', 'Example/Client'),
    ('Example%2FClient', 'Example/Client'),
    ('Example/Client', 'Example/Client'),
])
def test_encoded_deny_name_refused_on_every_surface(running_server, encoded, denied):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    (local / 'deny.json').write_text(json.dumps([denied]))
    (root / 'deny.json').write_text(json.dumps([denied]))
    publish.initialize(local)
    body = url_calendar('https://x.com/' + encoded + '/status/123')
    assert put(instance, body=body)[0] == 404
    (root / 'deny.json').write_text('[]')
    assert put(instance, body=body)[0] == 204
    (root / 'deny.json').write_text(json.dumps([denied]))
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404
    (local / (OTHER + '.ics')).write_bytes(body)
    with pytest.raises(ValueError):
        publish.publish(local, 'http://localhost:8080', SECRET, FakeOpener(instance))


def test_publisher_serializes_overlapping_snapshots(running_server):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    (local / 'deny.json').write_text('[]')
    publish.initialize(local)
    (local / (TOKEN + '.ics')).write_bytes(CALENDAR)
    entered, release = threading.Event(), threading.Event()
    class PausingOpener(FakeOpener):
        def open(self, request_value, timeout):
            entered.set()
            assert release.wait(5)
            return super().open(request_value, timeout)
    errors = []
    def run(opener):
        try:
            publish.publish(local, 'http://localhost:8080', SECRET, opener)
        except Exception as error:
            errors.append(error)
    first = threading.Thread(target=run, args=(PausingOpener(instance),))
    first.start()
    assert entered.wait(5)
    (local / (TOKEN + '.ics')).unlink()
    (local / (OTHER + '.ics')).write_bytes(CALENDAR)
    second = threading.Thread(target=run, args=(FakeOpener(instance),))
    second.start()
    second.join(0.2)
    release.set()
    first.join(5)
    second.join(5)
    assert not errors
    assert json.loads((local / publish.MANIFEST).read_text()) == [OTHER]
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404
    assert request(instance, 'GET', '/f/' + OTHER + '.ics')[0] == 200


@pytest.mark.parametrize(('title', 'denied'), [
    ('Café, Client', 'CAFE, CLIENT'), ('Café; Client', 'CAFE; CLIENT'),
    ('Café\\Client', 'CAFE\\CLIENT'), ('Café\nClient', 'CAFE\nCLIENT'),
])
def test_escaped_deny_name_refused_on_put_and_get(running_server, title, denied):
    instance, root = running_server
    body = event_calendar(title)
    (root / 'deny.json').write_text('[]')
    assert put(instance, body=body)[0] == 204
    (root / 'deny.json').write_text(json.dumps([denied]))
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404
    assert put(instance, token=OTHER, body=body)[0] == 404


def test_escaped_deny_name_refused_by_publisher(running_server):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    title = 'Café, Client; Team\\Area\nName'
    (local / 'deny.json').write_text(json.dumps([title.upper()]))
    publish.initialize(local)
    (local / (TOKEN + '.ics')).write_bytes(event_calendar(title))
    with pytest.raises(ValueError):
        publish.publish(local, 'http://localhost:8080', SECRET, FakeOpener(instance))
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404


def test_lost_manifest_refuses_reconciliation(running_server):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    (local / 'deny.json').write_text('[]')
    publish.initialize(local)
    (local / (TOKEN + '.ics')).write_bytes(CALENDAR)
    publish.publish(local, 'http://localhost:8080', SECRET, FakeOpener(instance))
    (local / (TOKEN + '.ics')).unlink()
    (local / publish.MANIFEST).unlink()
    with pytest.raises(ValueError, match='manifest'):
        publish.publish(local, 'http://localhost:8080', SECRET, FakeOpener(instance))
    assert not (local / publish.MANIFEST).exists()
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 200


def test_first_run_requires_explicit_init(running_server):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    (local / 'deny.json').write_text('[]')
    (local / (TOKEN + '.ics')).write_bytes(CALENDAR)
    with pytest.raises(ValueError, match='manifest'):
        publish.publish(local, 'http://localhost:8080', SECRET, FakeOpener(instance))
    publish.initialize(local)
    assert publish.publish(local, 'http://localhost:8080', SECRET, FakeOpener(instance)) == (1, 0)
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 200


def test_read_fails_closed_when_deny_list_is_missing_or_changed(running_server):
    instance, root = running_server
    assert put(instance, body=event_calendar('A public lesson'))[0] == 204
    (root / 'deny.json').write_text(json.dumps(['A public lesson']))
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404
    (root / 'deny.json').unlink()
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404


def test_symlink_cannot_escape_feed_directory(running_server):
    instance, root = running_server
    outside = root / 'outside.ics'
    outside.write_bytes(CALENDAR)
    (root / 'feeds' / (TOKEN + '.ics')).symlink_to(outside)
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404


def test_token_never_logged(running_server):
    instance, _ = running_server
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        put(instance)
        request(instance, 'GET', '/f/' + TOKEN + '.ics')
    assert TOKEN not in output.getvalue()
    assert 'calendar_feed request=' in output.getvalue()


def test_healthz_exact(running_server):
    instance, root = running_server
    assert request(instance, 'GET', '/healthz')[::2] == (200, b'ok')
    assert request(instance, 'GET', '/healthz/')[0] == 404
    (root / 'deny.json').write_text('{')
    assert request(instance, 'GET', '/healthz')[0] == 503


def test_publisher_upload_and_stale_delete(running_server):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    (local / 'deny.json').write_text('[]')
    publish.initialize(local)
    (local / (TOKEN + '.ics')).write_bytes(CALENDAR)
    base = 'http://localhost:8080'
    assert publish.publish(local, base, SECRET, FakeOpener(instance)) == (1, 0)
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 200
    (local / (TOKEN + '.ics')).unlink()
    assert publish.publish(local, base, SECRET, FakeOpener(instance)) == (0, 1)
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404
    assert json.loads((local / publish.MANIFEST).read_text()) == []


def test_publisher_reconciles_interrupted_manifest(running_server):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    (local / 'deny.json').write_text('[]')
    assert put(instance)[0] == 204
    (local / publish.MANIFEST).write_text(json.dumps([TOKEN]))
    base = 'http://localhost:8080'
    assert publish.publish(local, base, SECRET, FakeOpener(instance)) == (0, 1)
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404


def test_publisher_refuses_bad_local_file(running_server):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    (local / 'deny.json').write_text('[]')
    publish.initialize(local)
    (local / (TOKEN + '.ics')).write_bytes(b'bad')
    base = 'http://localhost:8080'
    with pytest.raises(ValueError):
        publish.publish(local, base, SECRET, FakeOpener(instance))
    assert request(instance, 'GET', '/f/' + TOKEN + '.ics')[0] == 404


def test_publisher_failed_upload_keeps_recovery_manifest(running_server):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    (local / 'deny.json').write_text('[]')
    publish.initialize(local)
    (local / (TOKEN + '.ics')).write_bytes(CALENDAR)
    class FailedOpener:
        def open(self, request_value, timeout):
            raise OSError('fixture failure')
    with pytest.raises(OSError):
        publish.publish(local, 'http://localhost:8080', SECRET, FailedOpener())
    assert json.loads((local / publish.MANIFEST).read_text()) == [TOKEN]


def test_publisher_rejects_symlinked_feed(running_server):
    instance, root = running_server
    local = root / 'generated'
    local.mkdir()
    publish.initialize(local)
    outside = root / 'outside.ics'
    outside.write_bytes(CALENDAR)
    (local / (TOKEN + '.ics')).symlink_to(outside)
    with pytest.raises(ValueError):
        publish.publish(local, 'http://localhost:8080', SECRET, FakeOpener(instance))


def test_bootstrap_drops_privileges_before_serving(tmp_path):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data' / 'deny.json').write_text('[]')
    user = SimpleNamespace(pw_uid=10001, pw_gid=10001)
    dropped = []
    with patch.object(bootstrap, 'Path', side_effect=lambda value: tmp_path / value.lstrip('/')):
        with patch.object(bootstrap.pwd, 'getpwnam', return_value=user):
            with patch.object(bootstrap.os, 'chown'):
                with patch.object(bootstrap.os, 'setgroups'):
                    with patch.object(bootstrap.os, 'setgid', side_effect=lambda value: dropped.append('gid')):
                        with patch.object(bootstrap.os, 'setuid', side_effect=lambda value: dropped.append('uid')):
                            with patch.object(bootstrap.server, 'main', side_effect=lambda: dropped.append('serve')):
                                bootstrap.main()
    assert dropped == ['gid', 'uid', 'serve']


@pytest.mark.parametrize('state', ['missing', 'malformed', 'unreadable'])
def test_bootstrap_refuses_unavailable_deny_state(tmp_path, state):
    (tmp_path / 'data').mkdir()
    deny = tmp_path / 'data' / 'deny.json'
    if state != 'missing':
        deny.write_text('{' if state == 'malformed' else '[]')
    user = SimpleNamespace(pw_uid=10001, pw_gid=10001)
    with patch.object(bootstrap, 'Path', side_effect=lambda value: tmp_path / value.lstrip('/')):
        with patch.object(bootstrap.pwd, 'getpwnam', return_value=user):
            with patch.object(bootstrap.os, 'chown'), patch.object(bootstrap.os, 'setgroups'):
                with patch.object(bootstrap.os, 'setgid'), patch.object(bootstrap.os, 'setuid'):
                    with patch.object(bootstrap.server, 'main') as serve:
                        if state == 'unreadable':
                            with patch.object(bootstrap.storage, 'read', side_effect=OSError('fixture read failure')):
                                with pytest.raises((OSError, ValueError)):
                                    bootstrap.main()
                        else:
                            with pytest.raises((OSError, ValueError)):
                                bootstrap.main()
                        serve.assert_not_called()
