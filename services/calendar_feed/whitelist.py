"""Project source data into approved calendar fields."""
import hashlib
import re
import unicodedata
from datetime import date, datetime, timezone
from urllib.parse import unquote, urlsplit


def normalized(value):
    return unicodedata.normalize('NFKC', value).casefold()


def normalized_deny(value):
    folded = unicodedata.normalize('NFKD', normalized(value))
    return ''.join(char for char in folded if not unicodedata.combining(char))


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Expected nonempty text')
    if any(ord(c) < 32 and c not in '\n\t' for c in value):
        raise ValueError('Control character in text')
    return value


def when(value):
    value = text(value)
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return date.fromisoformat(value).isoformat()
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Timed values require a timezone')
    return parsed.astimezone(timezone.utc).isoformat()


def uid(source, identifier):
    raw = text(identifier)
    digest = hashlib.sha256((source + '\0' + raw).encode()).hexdigest()
    return digest + '@content-calendar.invalid'


def public_url(value):
    value = text(value)
    parsed = urlsplit(value)
    hosts = {'x.com', 'twitter.com', 'www.linkedin.com', 'linkedin.com',
             'bsky.app', 'www.threads.net', 'threads.net', 'www.threads.com',
             'threads.com', 'www.instagram.com', 'instagram.com'}
    if (parsed.scheme != 'https' or parsed.hostname not in hosts
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.query or parsed.fragment or not parsed.path.strip('/')
            or any(c.isspace() for c in value)):
        raise ValueError('Invalid public post URL')
    return value


def scan(strings, deny_names):
    if not isinstance(deny_names, list):
        raise ValueError('Deny list must be a JSON array')
    names = [normalized_deny(text(name)) for name in deny_names]
    for value in strings:
        candidate = value
        for _ in range(6):
            if any(name in normalized_deny(candidate) for name in names):
                raise ValueError('Feed refused by deny list')
            decoded = unquote(candidate, errors='strict')
            if decoded == candidate:
                break
            candidate = decoded
        else:
            raise ValueError('Excessively encoded feed text')


def select(plans, drafts, mode='combined'):
    if mode not in {'combined', 'plans', 'typefully'}:
        raise ValueError('Invalid source mode')
    plans = plans if mode != 'typefully' else []
    drafts = drafts if mode != 'plans' else []
    plans = [p for p in plans if p.get('status') == 'scheduled' and p.get('publish_date')
             and p.get('stage') != 'draft']
    drafts = [d for d in drafts if d.get('status') in {'scheduled', 'published'}]
    result, used = {}, set()
    for group in (plans, drafts):
        identifiers = [text(row['id']) for row in group]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError('Duplicate source identity')

    def key(title, day):
        return normalized(text(title)).strip(), when(day)[:10]

    def draft_day(draft):
        return draft.get('scheduled_date') or draft.get('published_at')

    def event(source, row, title, day, posted=False):
        identifier = uid(source, row['id'])
        if identifier in result:
            raise ValueError('Duplicate source identity')
        value = {'title': text(title), 'date': when(day),
                 'marker': 'Posted' if posted else 'Scheduled', 'url': None}
        if posted:
            urls = row.get('published_urls', {})
            if not isinstance(urls, dict):
                raise ValueError('Invalid published URLs')
            approved = sorted(public_url(u) for u in urls.values() if u)
            value['url'] = approved[0] if approved else None
        result[identifier] = value
        return value

    plan_keys = [key(p['title'], p['publish_date']) for p in plans]
    draft_keys = [key(d['draft_title'], draft_day(d)) for d in drafts]
    for plan, match_key in zip(plans, plan_keys):
        matches = [i for i, candidate in enumerate(draft_keys) if candidate == match_key]
        if len(matches) > 1 or (matches and plan_keys.count(match_key) > 1):
            raise ValueError('Ambiguous title and date match')
        value = event('plan', plan, plan['title'], plan['publish_date'])
        if matches:
            index = matches[0]
            used.add(index)
            draft = drafts[index]
            if draft['status'] == 'published':
                value['marker'] = 'Posted'
                urls = draft.get('published_urls', {})
                if not isinstance(urls, dict):
                    raise ValueError('Invalid published URLs')
                approved = sorted(public_url(u) for u in urls.values() if u)
                value['url'] = approved[0] if approved else None
    for index, draft in enumerate(drafts):
        if index not in used:
            day = draft.get('published_at') if draft['status'] == 'published' else draft.get('scheduled_date')
            event('typefully', draft, draft['draft_title'], day, draft['status'] == 'published')
    return result
