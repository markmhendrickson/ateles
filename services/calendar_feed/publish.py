"""Publish generated files, with a local recovery manifest for stale deletes."""
import argparse
import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import server, storage

MANIFEST = '.published.json'


def initialize(directory):
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError('Publisher directory is missing')
    storage.initialize(directory / MANIFEST, [])


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('Redirect refused')


def publish(directory, base_url, secret, opener=None):
    if not isinstance(secret, str) or len(secret) < 32:
        raise ValueError('Missing publish secret')
    parsed = urlsplit(base_url)
    if (parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1'})):
        raise ValueError('HTTPS base URL required')
    if not parsed.netloc or parsed.username or parsed.password or parsed.path not in ('', '/') or parsed.query or parsed.fragment:
        raise ValueError('Invalid base URL')
    directory = Path(directory)
    manifest = directory / MANIFEST
    with storage.transaction(manifest):
        return _reconcile(directory, base_url, secret, opener)


def _reconcile(directory, base_url, secret, opener):
    files = {path.stem: path for path in directory.glob('*.ics') if server.TOKEN.fullmatch(path.stem)}
    if any(not server.TOKEN.fullmatch(path.stem) for path in directory.glob('*.ics')):
        raise ValueError('Invalid feed filename')
    if any(path.is_symlink() or not path.is_file() for path in files.values()):
        raise ValueError('Invalid feed file')
    manifest = directory / MANIFEST
    if not manifest.exists():
        raise ValueError('Publisher manifest missing; recover it before publishing or deleting. Initialize only a verified first run.')
    previous = storage.read(manifest)
    if not isinstance(previous, list) or any(not isinstance(item, str) or not server.TOKEN.fullmatch(item) for item in previous):
        raise ValueError('Invalid publisher manifest')
    previous = set(previous)
    desired = set(files)
    # Record every possibly published token before sending, so a crash after a
    # successful PUT cannot strand an untracked remote file.
    storage.write(manifest, sorted(previous | desired))
    opener = opener or build_opener(NoRedirect())
    headers = {'Authorization': 'Bearer ' + secret}

    def send(method, token, body=None):
        request = Request(base_url.rstrip('/') + '/p/' + token + '.ics', data=body,
                          headers={**headers, **({'Content-Type': 'text/calendar'} if body is not None else {})},
                          method=method)
        with opener.open(request, timeout=15) as response:
            if response.status != 204:
                raise ValueError('Publish request failed')

    for token, path in sorted(files.items()):
        body = path.read_bytes()
        server.valid_calendar(body, storage.read(directory / 'deny.json'))
        send('PUT', token, body)
    for token in sorted(previous - desired):
        send('DELETE', token)
    storage.write(manifest, sorted(desired))
    return len(desired), len(previous - desired)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('directory')
    parser.add_argument('base_url', nargs='?')
    parser.add_argument('--init', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.init:
            if args.base_url is not None:
                raise ValueError('Init does not use a base URL')
            initialize(args.directory)
            print('Publisher manifest initialized for a verified first run')
            return 0
        if args.base_url is None:
            raise ValueError('Base URL required')
        puts, deletes = publish(args.directory, args.base_url,
                                os.environ.get('CALENDAR_FEED_PUBLISH_SECRET'))
    except Exception:
        print('Publish failed; remote state is unknown. Check the manifest, local files and service; recover a missing manifest before retrying.', file=__import__('sys').stderr)
        return 1
    print(f'Remote PUT {puts} DELETE {deletes} completed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
