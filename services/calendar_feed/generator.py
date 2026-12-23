"""RFC 5545 output and durable removal history."""
import re
from datetime import datetime, timedelta, timezone
from . import sources, storage, whitelist


def utc_now():
    return datetime.now(timezone.utc)


def stamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError('History timestamps require a timezone')
    return parsed.astimezone(timezone.utc).strftime('%Y%m%dT%H%M%SZ')


def escape(value):
    return value.replace('\\', '\\\\').replace('\n', '\\n').replace(';', '\\;').replace(',', '\\,')


def fold(line):
    result, current = [], ''
    for character in line:
        if len((current + character).encode('utf-8')) > 75:
            result.append(current)
            current = ' '
        current += character
    result.append(current)
    return '\r\n'.join(result)


def validate_history(history):
    if not isinstance(history, dict):
        raise ValueError('Invalid history')
    for identifier, row in history.items():
        if not re.fullmatch(r'[0-9a-f]{64}@content-calendar\.invalid', identifier):
            raise ValueError('Invalid event UID')
        if not isinstance(row, dict) or set(row) != {'event', 'modified', 'removed'}:
            raise ValueError('Invalid history row')
        event = row['event']
        if not isinstance(event, dict) or set(event) != {'title', 'date', 'marker', 'url'}:
            raise ValueError('Invalid event fields')
        whitelist.text(event['title'])
        whitelist.when(event['date'])
        if event['marker'] not in {'Scheduled', 'Posted'}:
            raise ValueError('Invalid status marker')
        if event['url'] is not None:
            if event['marker'] != 'Posted':
                raise ValueError('URL on unpublished item')
            whitelist.public_url(event['url'])
        stamp(row['modified'])
        if row['removed'] is not None:
            stamp(row['removed'])


def render(history, deny_names):
    validate_history(history)
    lines = ['BEGIN:VCALENDAR', 'VERSION:2.0', 'PRODID:-//Content Calendar//EN',
             'CALSCALE:GREGORIAN']
    outgoing = []
    for identifier, row in sorted(history.items()):
        event = row['event']
        outgoing.extend(str(v) for v in event.values() if v is not None)
        day = event['date']
        start = ('DTSTART;VALUE=DATE:' + day.replace('-', '') if len(day) == 10
                 else 'DTSTART:' + stamp(day))
        lines.extend(['BEGIN:VEVENT', 'UID:' + identifier, start,
                      'SUMMARY:' + escape(event['marker'] + ': ' + event['title']),
                      'DTSTAMP:' + stamp(row['modified']),
                      'LAST-MODIFIED:' + stamp(row['modified'])])
        if row['removed'] is not None:
            lines.append('STATUS:CANCELLED')
        if event['url']:
            lines.append('URL:' + event['url'])
        lines.append('END:VEVENT')
    lines.append('END:VCALENDAR')
    whitelist.scan(outgoing + lines, deny_names)
    body = '\r\n'.join(fold(line) for line in lines) + '\r\n'
    whitelist.scan([body], deny_names)
    return body


def build(config, plans=sources.fetch_plans, drafts=sources.fetch_drafts, now=None):
    now = now or utc_now()
    if now.tzinfo is None:
        raise ValueError('Clock requires a timezone')
    now = now.astimezone(timezone.utc)
    with storage.transaction(config['history_path']) as path:
        history = storage.read(path)
        validate_history(history)
        deny_names = storage.read(config['deny_list_path'])
        mode = config.get('source_mode', 'combined')
        plan_rows = sources.records(plans(config)) if mode != 'typefully' else []
        draft_rows = sources.records(drafts(config)) if mode != 'plans' else []
        current = whitelist.select(plan_rows, draft_rows, mode)
        updated = {}
        for identifier, event in current.items():
            prior = history.get(identifier)
            updated[identifier] = (prior if prior and prior['event'] == event
                                   and prior['removed'] is None else
                                   {'event': event, 'modified': now.isoformat(), 'removed': None})
        for identifier, prior in history.items():
            if identifier in current:
                continue
            row = dict(prior)
            if row['removed'] is None:
                row.update(removed=now.isoformat(), modified=now.isoformat())
            if now - datetime.fromisoformat(row['removed']) < timedelta(days=14):
                updated[identifier] = row
        body = render(updated, deny_names)
        storage.write(path, updated)
        return body
