"""Hashed access tokens. Never log presented or newly created values."""
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timezone
from . import storage


TOKEN = re.compile(r'[0-9a-f]{64}')


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def rows(path):
    value = storage.read(path)
    if not isinstance(value, list):
        raise ValueError('Invalid token store')
    ids, labels, hashes = set(), set(), set()
    for row in value:
        if not isinstance(row, dict) or set(row) != {'id', 'label', 'hash', 'created', 'revoked'}:
            raise ValueError('Invalid token record')
        if (not isinstance(row['id'], str) or not re.fullmatch(r'[0-9a-f]{32}', row['id'])
                or not isinstance(row['hash'], str) or not TOKEN.fullmatch(row['hash'])
                or not isinstance(row['label'], str) or not row['label'].strip()
                or any(ord(c) < 32 for c in row['label'])
                or row['id'] in ids or row['label'] in labels or row['hash'] in hashes):
            raise ValueError('Invalid token record')
        for field in ('created', 'revoked'):
            if field == 'revoked' and row[field] is None:
                continue
            if not isinstance(row[field], str) or datetime.fromisoformat(row[field]).tzinfo is None:
                raise ValueError('Invalid token timestamp')
        ids.add(row['id'])
        labels.add(row['label'])
        hashes.add(row['hash'])
    return value


def create(path, label):
    if not isinstance(label, str) or not label.strip() or any(ord(c) < 32 for c in label):
        raise ValueError('Invalid label')
    with storage.transaction(path) as target:
        existing = rows(target)
        if any(row['label'] == label for row in existing):
            raise ValueError('Label already exists')
        token = secrets.token_hex(32)
        row = {'id': secrets.token_hex(16), 'label': label,
               'hash': hashlib.sha256(token.encode()).hexdigest(),
               'created': timestamp(), 'revoked': None}
        existing.append(row)
        storage.write(target, existing)
        rows(target)
        return token


def revoke(path, identifier, candidates=None):
    with storage.transaction(path) as target:
        existing = rows(target)
        matching = [row for row in existing if row['id'] == identifier]
        if not matching:
            raise ValueError('Unknown token id')
        token = None
        if candidates is not None:
            for candidate in candidates:
                if not isinstance(candidate, str) or not TOKEN.fullmatch(candidate):
                    raise ValueError('Invalid feed filename')
                if hmac.compare_digest(hashlib.sha256(candidate.encode()).hexdigest(), matching[0]['hash']):
                    token = candidate
            if token is None:
                raise ValueError('No published or local feed matches token id')
        matching[0]['revoked'] = matching[0]['revoked'] or timestamp()
        storage.write(target, existing)
        rows(target)
        return token


def listing(path):
    with storage.transaction(path):
        return [{key: row[key] for key in ('id', 'label', 'created', 'revoked')} for row in rows(path)]


def resolve(path, token):
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    label = None
    try:
        with storage.transaction(path):
            for row in rows(path):
                matches = hmac.compare_digest(digest, row['hash'])
                if matches and row['revoked'] is None:
                    label = row['label']
    except (OSError, ValueError, TypeError):
        return None
    return label
