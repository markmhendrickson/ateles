"""Configuration and injectable HTTP readers.

Each endpoint returns {"items": [...], "complete": true} on its final page,
or {"items": [...], "next": "https://same-origin/..."} before it.
An integration adapter must supply this explicit completeness contract.
"""
import json
import os
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener
from . import storage


def settings(path=None):
    values = storage.read(path) if path else {}
    for key in ('instance_base_url', 'entity_types', 'social_set_id',
                'token_store_path', 'deny_list_path', 'history_path',
                'plans_path', 'drafts_path', 'source_mode'):
        if 'CALENDAR_' + key.upper() in os.environ:
            value = os.environ['CALENDAR_' + key.upper()]
            values[key] = json.loads(value) if key == 'entity_types' else value
    for key in ('token_store_path', 'deny_list_path', 'history_path'):
        if not isinstance(values.get(key), str) or not values[key]:
            raise ValueError('Missing file setting')
    paths = [str(Path(values[k]).resolve()) for k in
             ('token_store_path', 'deny_list_path', 'history_path')]
    if len(set(paths)) != 3:
        raise ValueError('Store paths must differ')
    return values


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError('Redirect refused')


def _read(config, endpoint, query):
    base = config['instance_base_url']
    origin = urlsplit(base)
    if origin.scheme != 'https' or not origin.netloc or origin.username or origin.password:
        raise ValueError('An HTTPS instance URL is required')
    url = urljoin(base.rstrip('/') + '/', config[endpoint])
    url += ('&' if '?' in url else '?') + urlencode(query, doseq=True)
    seen, items = set(), []
    opener = build_opener(NoRedirect())
    for _ in range(1000):
        parsed = urlsplit(url)
        if (parsed.scheme, parsed.netloc) != (origin.scheme, origin.netloc) or parsed.fragment:
            raise ValueError('Source URL left the configured instance')
        if url in seen:
            raise ValueError('Pagination loop')
        seen.add(url)
        with opener.open(url, timeout=15) as response:
            raw = response.read(8_000_001)
        if len(raw) > 8_000_000:
            raise ValueError('Source page too large')
        page = json.loads(raw)
        items.extend(records(page, final=False))
        if page.get('next'):
            if page.get('complete') is True:
                raise ValueError('Conflicting completeness fields')
            url = urljoin(url, page['next'])
        elif page.get('complete') is True:
            return {'items': items, 'complete': True}
        else:
            raise ValueError('Incomplete source read')
    raise ValueError('Too many source pages')


def records(value, final=True):
    if (not isinstance(value, dict) or not isinstance(value.get('items'), list)
            or any(not isinstance(item, dict) for item in value['items'])
            or (final and (value.get('complete') is not True or value.get('next')))):
        raise ValueError('Incomplete or invalid source records')
    return value['items']


def fetch_plans(config):
    types = config['entity_types']
    if not isinstance(types, list) or not types or not all(isinstance(t, str) and t for t in types):
        raise ValueError('Entity types must be configured')
    return _read(config, 'plans_path', {'entity_type': types})


def fetch_drafts(config):
    identifier = config['social_set_id']
    if not isinstance(identifier, str) or not identifier.strip():
        raise ValueError('Social set id must be configured')
    return _read(config, 'drafts_path', {'social_set_id': identifier})
