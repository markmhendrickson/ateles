"""Small file-only calendar feed HTTP service."""
import hashlib
import hmac
import os
import re
import stat
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import storage, whitelist

TOKEN = re.compile(r'[0-9a-f]{64}')
ROUTE = re.compile(r'/(f|p)/([0-9a-f]{64})\.ics')
MAX_BODY = 512 * 1024
MISSING = b'Not found\n'


def decoded_text(value):
    result = []
    index = 0
    escapes = {'n': '\n', 'N': '\n', ',': ',', ';': ';', '\\': '\\'}
    while index < len(value):
        if value[index] == '\\':
            if index + 1 >= len(value) or value[index + 1] not in escapes:
                raise ValueError('Invalid calendar text escape')
            result.append(escapes[value[index + 1]])
            index += 2
        else:
            result.append(value[index])
            index += 1
    return ''.join(result)


def valid_calendar(body, deny_names):
    """Accept only the fields emitted by generator.render."""
    if not isinstance(body, bytes) or len(body) > MAX_BODY:
        raise ValueError('Invalid size')
    text = body.decode('utf-8')
    if not text.startswith('BEGIN:VCALENDAR\r\n') or not text.endswith('END:VCALENDAR\r\n'):
        raise ValueError('Invalid calendar envelope')
    if '\n' in text.replace('\r\n', '') or '\r' in text.replace('\r\n', ''):
        raise ValueError('Invalid line endings')
    lines = []
    for line in text.split('\r\n')[:-1]:
        if line.startswith(' '):
            if not lines:
                raise ValueError('Invalid continuation')
            lines[-1] += line[1:]
        else:
            lines.append(line)
    if lines[:4] != ['BEGIN:VCALENDAR', 'VERSION:2.0',
                     'PRODID:-//Content Calendar//EN', 'CALSCALE:GREGORIAN']:
        raise ValueError('Invalid calendar header')
    if lines[-1] != 'END:VCALENDAR':
        raise ValueError('Invalid calendar end')
    allowed = {'UID', 'DTSTART;VALUE=DATE', 'DTSTART', 'SUMMARY', 'DTSTAMP',
               'LAST-MODIFIED', 'STATUS', 'URL'}
    index = 4
    while index < len(lines) - 1:
        if lines[index] != 'BEGIN:VEVENT':
            raise ValueError('Invalid event')
        index += 1
        fields = {}
        while index < len(lines) - 1 and lines[index] != 'END:VEVENT':
            name, sep, value = lines[index].partition(':')
            if not sep or name not in allowed or name in fields or not value:
                raise ValueError('Invalid event field')
            fields[name] = value
            index += 1
        if index >= len(lines) - 1:
            raise ValueError('Unclosed event')
        if not {'UID', 'SUMMARY', 'DTSTAMP', 'LAST-MODIFIED'} <= fields.keys():
            raise ValueError('Missing event field')
        if ('DTSTART' in fields) == ('DTSTART;VALUE=DATE' in fields):
            raise ValueError('Invalid event date')
        if not re.fullmatch(r'[0-9a-f]{64}@content-calendar\.invalid', fields['UID']):
            raise ValueError('Invalid UID')
        if not re.fullmatch(r'(Scheduled|Posted): .+', fields['SUMMARY'], re.DOTALL):
            raise ValueError('Invalid summary')
        whitelist.text(fields['SUMMARY'])
        if 'STATUS' in fields and fields['STATUS'] != 'CANCELLED':
            raise ValueError('Invalid status')
        if 'URL' in fields:
            if not fields['SUMMARY'].startswith('Posted: '):
                raise ValueError('URL on unpublished item')
            whitelist.public_url(fields['URL'])
        for name in ('DTSTAMP', 'LAST-MODIFIED', 'DTSTART'):
            if name in fields:
                if not re.fullmatch(r'\d{8}T\d{6}Z', fields[name]):
                    raise ValueError('Invalid timestamp')
                datetime.strptime(fields[name], '%Y%m%dT%H%M%SZ')
        if 'DTSTART;VALUE=DATE' in fields:
            if not re.fullmatch(r'\d{8}', fields['DTSTART;VALUE=DATE']):
                raise ValueError('Invalid date')
            datetime.strptime(fields['DTSTART;VALUE=DATE'], '%Y%m%d')
        index += 1
    whitelist.scan([decoded_text(value) for line in lines
                    for _, separator, value in [line.partition(':')] if separator], deny_names)


class FeedServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, data_dir, deny_list_path, secret):
        if not isinstance(secret, str) or len(secret) < 32:
            raise ValueError('CALENDAR_FEED_PUBLISH_SECRET must have at least 32 characters')
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.deny_list_path = Path(deny_list_path)
        whitelist.scan([], storage.read(self.deny_list_path))
        self.secret = secret
        self.failures = {}
        self.failure_lock = threading.Lock()
        super().__init__(address, FeedHandler)


class FeedHandler(BaseHTTPRequestHandler):
    server_version = 'CalendarFeed'
    sys_version = ''

    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def version_string(self):
        return 'CalendarFeed'

    def send_response(self, code, message=None):
        self.send_response_only(code, message)

    def log_message(self, format, *args):
        value = getattr(self, 'path', '')
        path = value if isinstance(value, str) else ''
        digest = hashlib.sha256(path.encode()).hexdigest()[:10]
        print(f'calendar_feed request={digest} status={getattr(self, "_status", 0)}', flush=True)

    def _send(self, status, body, content_type='text/plain; charset=utf-8', cache='no-store'):
        self._status = status
        self.log_message('request')
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Cache-Control', cache)
        self.send_header('X-Robots-Tag', 'noindex, nofollow')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _missing(self):
        self._send(404, MISSING)

    def _route(self):
        return ROUTE.fullmatch(self.path)

    def _authorized(self):
        address = self.client_address[0]
        with self.server.failure_lock:
            count, until = self.server.failures.get(address, (0, 0))
            if until > time.monotonic():
                return False
        provided = self.headers.get('Authorization', '')
        expected = ('Bearer ' + self.server.secret).encode('utf-8')
        try:
            candidate = provided.encode('utf-8')
        except (AttributeError, UnicodeError):
            candidate = b''
        good = hmac.compare_digest(candidate, expected)
        with self.server.failure_lock:
            if good:
                self.server.failures.pop(address, None)
            else:
                count += 1
                self.server.failures[address] = (count, time.monotonic() + 60 if count >= 5 else 0)
        return good

    def _publisher_route(self):
        match = self._route()
        if not match or match[1] != 'p':
            self._missing()
            return None
        if not self._authorized():
            self._send(401, b'Unauthorized\n')
            return None
        return match[2]

    def do_GET(self):
        if self.path == '/healthz':
            try:
                whitelist.scan([], storage.read(self.server.deny_list_path))
            except (OSError, ValueError, UnicodeError, TypeError):
                self._send(503, b'Unavailable\n')
                return
            self._send(200, b'ok')
            return
        match = self._route()
        if not match or match[1] != 'f' or self.headers.get('Content-Type'):
            self._missing()
            return
        try:
            path = self.server.data_dir / (match[2] + '.ics')
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, 'rb') as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ValueError('Not a regular feed file')
                body = stream.read(MAX_BODY + 1)
            valid_calendar(body, storage.read(self.server.deny_list_path))
        except (OSError, ValueError, UnicodeError, TypeError):
            self._missing()
            return
        self._send(200, body, 'text/calendar; charset=utf-8', 'private, max-age=300')

    def do_PUT(self):
        token = self._publisher_route()
        if token is None:
            return
        if self.headers.get('Content-Type') != 'text/calendar':
            self._missing()
            return
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            self._missing()
            return
        if length < 1 or length > MAX_BODY or self.headers.get('Transfer-Encoding'):
            self._missing()
            return
        body = self.rfile.read(length)
        if len(body) != length:
            self._missing()
            return
        try:
            valid_calendar(body, storage.read(self.server.deny_list_path))
        except (OSError, ValueError, UnicodeError, TypeError):
            self._missing()
            return
        fd, temporary = tempfile.mkstemp(dir=self.server.data_dir)
        target = self.server.data_dir / (token + '.ics')
        backup = None
        replaced = False
        rollback_failed = False
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            backup_fd, backup_name = tempfile.mkstemp(dir=self.server.data_dir)
            os.close(backup_fd)
            os.unlink(backup_name)
            try:
                os.link(target, backup_name)
                backup = backup_name
            except FileNotFoundError:
                pass
            os.replace(temporary, target)
            replaced = True
            directory = os.open(self.server.data_dir, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            if target.read_bytes() != body:
                raise OSError('Write verification failed')
        except OSError:
            if replaced:
                try:
                    if backup is not None:
                        os.replace(backup, target)
                        backup = None
                    else:
                        target.unlink()
                    directory = os.open(self.server.data_dir, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                except OSError:
                    rollback_failed = True
            self._send(503, b'Unavailable\n')
            return
        finally:
            if os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
            if backup is not None and not rollback_failed and os.path.exists(backup):
                try:
                    os.unlink(backup)
                except OSError:
                    pass
        self._send(204, b'')

    def do_DELETE(self):
        token = self._publisher_route()
        if token is None:
            return
        try:
            (self.server.data_dir / (token + '.ics')).unlink(missing_ok=True)
            directory = os.open(self.server.data_dir, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            if (self.server.data_dir / (token + '.ics')).exists():
                raise OSError('Delete verification failed')
        except OSError:
            self._send(503, b'Unavailable\n')
            return
        self._send(204, b'')

    def do_POST(self):
        self._missing()

    do_HEAD = do_POST
    do_OPTIONS = do_POST
    do_PATCH = do_POST


def main():
    secret = os.environ.get('CALENDAR_FEED_PUBLISH_SECRET')
    if not secret or len(secret) < 32:
        raise SystemExit('CALENDAR_FEED_PUBLISH_SECRET must have at least 32 characters')
    data_dir = os.environ.get('CALENDAR_FEED_DATA_DIR', '/data/feeds')
    deny_list = os.environ.get('CALENDAR_FEED_DENY_LIST', '/data/deny.json')
    FeedServer(('0.0.0.0', 8080), data_dir, deny_list, secret).serve_forever()


if __name__ == '__main__':
    main()
