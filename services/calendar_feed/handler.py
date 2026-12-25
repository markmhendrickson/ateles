"""Framework neutral feed handler. Hosting must suppress request path logs."""
import re
from . import generator, sources, tokens


def handle(path, config, plans=sources.fetch_plans, drafts=sources.fetch_drafts):
    missing = (404, {'Content-Type': 'text/plain; charset=utf-8',
                     'Cache-Control': 'no-store'}, b'Not found\n')
    match = re.fullmatch(r'/calendar/([0-9a-f]{64})\.ics', path) if isinstance(path, str) else None
    if not match or tokens.resolve(config['token_store_path'], match[1]) is None:
        return missing
    try:
        body = generator.build(config, plans, drafts).encode('utf-8')
    except Exception:
        return (503, {'Content-Type': 'text/plain; charset=utf-8',
                      'Cache-Control': 'no-store'}, b'Feed unavailable\n')
    if tokens.resolve(config['token_store_path'], match[1]) is None:
        return missing
    return (200, {'Content-Type': 'text/calendar; charset=utf-8',
                  'Cache-Control': 'private, max-age=300',
                  'Referrer-Policy': 'no-referrer'}, body)
