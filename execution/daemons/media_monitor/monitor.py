"""Local Photos discovery and conservative street-incident packet assembly."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

EPOCH_2001 = 978307200
MIN_DELAY = 3600
REQUIRED = {
    "Z_PK", "ZUUID", "ZDATECREATED", "ZHIDDEN", "ZTRASHEDSTATE",
    "ZKIND", "ZLATITUDE", "ZLONGITUDE", "ZDIRECTORY",
}
ADDED_COLUMNS = ("ZADDEDDATE", "ZDATEADDED")


class UnsafeLibrary(RuntimeError):
    """The library schema or safety flags cannot be trusted."""


@dataclass(frozen=True)
class Settings:
    library: Path = Path('/Volumes/Photos/Photos Library.photoslibrary')
    ledger: Path = Path.home() / 'Library/Application Support/ateles/media_monitor/ledger.sqlite'
    delay_seconds: int = MIN_DELAY
    window_seconds: int = 1200
    radius_metres: float = 60.0

    def __post_init__(self) -> None:
        if self.delay_seconds < MIN_DELAY:
            raise ValueError('media delay must be at least 60 minutes')
        if self.window_seconds <= 0 or self.radius_metres <= 0:
            raise ValueError('candidate window and radius must be positive')


@dataclass(frozen=True)
class ScanResult:
    labels: tuple[str, ...]
    text: str
    person: bool
    sensitive: bool | None
    doubtful: bool


class VisionHelper:
    """Runs only the bundled Swift/Vision helper on the local Mac."""

    def __init__(self, executable: Path | None = None):
        self.executable = executable or Path(__file__).with_name('vision_helper')

    def __call__(self, path: Path) -> ScanResult:
        result = subprocess.run(
            [str(self.executable), str(path)], capture_output=True, text=True,
            timeout=90, check=False,
        )
        if result.returncode:
            raise RuntimeError('local image analysis unavailable')
        data = json.loads(result.stdout)
        if not isinstance(data.get('labels'), list) or not isinstance(data.get('person'), bool):
            raise ValueError('incomplete local analysis')
        return ScanResult(
            tuple(str(item) for item in data['labels']), str(data.get('text', '')),
            data['person'], data.get('sensitive'), bool(data.get('doubtful', True)),
        )


def open_photos(database: Path) -> sqlite3.Connection:
    # URI mode=ro plus query_only protects the source even if the caller errs.
    conn = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)
    conn.execute('PRAGMA query_only=1')
    try:
        _source_columns(conn)
    except UnsafeLibrary:
        conn.close()
        raise
    return conn


def open_ledger(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    conn = sqlite3.connect(path)
    os.chmod(path, 0o600)
    conn.execute('CREATE TABLE IF NOT EXISTS state (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
    conn.execute('''CREATE TABLE IF NOT EXISTS assets (
        asset_id TEXT PRIMARY KEY, source_pk INTEGER NOT NULL, state TEXT NOT NULL,
        reason TEXT, created REAL, added REAL, kind INTEGER, latitude REAL,
        longitude REAL, labels TEXT, text TEXT, card_key TEXT UNIQUE
    )''')
    conn.commit()
    return conn


def _source_columns(db: sqlite3.Connection) -> tuple[str, str, str]:
    asset = {row[1] for row in db.execute('PRAGMA table_info(ZASSET)')}
    extra = {row[1] for row in db.execute('PRAGMA table_info(ZADDITIONALASSETATTRIBUTES)')}
    if not REQUIRED <= asset:
        raise UnsafeLibrary('Photos schema lacks a required asset or visibility field')
    added = next((f'A.{name}' for name in ADDED_COLUMNS if name in asset), None)
    if added is None:
        added = next((f'B.{name}' for name in ADDED_COLUMNS if name in extra), None)
    filename = 'A.ZFILENAME' if 'ZFILENAME' in asset else (
        'B.ZORIGINALFILENAME' if 'ZORIGINALFILENAME' in extra else None)
    if added is None or filename is None or (
        ('B.' in added or 'B.' in filename) and 'ZASSET' not in extra
    ):
        raise UnsafeLibrary('Photos schema lacks an added date or original file reference')
    join = (' LEFT JOIN ZADDITIONALASSETATTRIBUTES B ON B.ZASSET=A.Z_PK'
            if 'B.' in added or 'B.' in filename else '')
    return added, filename, join


def _assets(db: sqlite3.Connection, after: int):
    added, filename, join = _source_columns(db)
    return db.execute(f'''SELECT A.Z_PK, A.ZUUID, A.ZDATECREATED, {added}, A.ZHIDDEN,
        A.ZTRASHEDSTATE, A.ZKIND, A.ZLATITUDE, A.ZLONGITUDE, A.ZDIRECTORY, {filename}
        FROM ZASSET A{join} WHERE A.Z_PK > ? ORDER BY A.Z_PK''', (after,)).fetchall()


def _current_asset(db: sqlite3.Connection, pk: int, uid: str):
    _, filename, join = _source_columns(db)
    return db.execute(f'''SELECT A.ZHIDDEN,A.ZTRASHEDSTATE,A.ZKIND,A.ZDIRECTORY,{filename}
        FROM ZASSET A{join} WHERE A.Z_PK=? AND A.ZUUID=?''', (pk, uid)).fetchone()


def _visibility(hidden: object, trashed: object) -> str | None:
    if hidden not in (0, 1) or trashed not in (0, 1):
        return 'unreadable visibility'
    if hidden:
        return 'hidden'
    if trashed:
        return 'recently deleted'
    return None


def _valid_gps(latitude: object, longitude: object) -> bool:
    return (isinstance(latitude, (int, float)) and isinstance(longitude, (int, float))
            and math.isfinite(latitude) and math.isfinite(longitude)
            and -90 <= latitude <= 90 and -180 <= longitude <= 180)


def _distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    arc = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371000 * 2 * math.asin(min(1, math.sqrt(arc)))


def _incident(labels: tuple[str, ...], label_map: dict[str, list[str]]) -> str | None:
    normalized = {label.casefold() for label in labels}
    for kind, terms in label_map.items():
        if normalized.intersection(term.casefold() for term in terms):
            return kind
    return None


def _safe_text(value: str) -> str:
    # OCR stays local except for a short address-like field. No arbitrary OCR spill.
    lines = [line.strip() for line in value.splitlines()]
    return next((line[:100] for line in lines if any(c.isdigit() for c in line)
                 and any(c.isalpha() for c in line) and '/' not in line and '\\' not in line
                 and not any(ext in line.casefold() for ext in ('.jpg', '.jpeg', '.heic', '.png', '.mov', '.mp4'))), '')


def _packet(ledger: sqlite3.Connection, photos: sqlite3.Connection, row: sqlite3.Row, kind: str,
            settings: Settings) -> dict | None:
    if not _valid_gps(row['latitude'], row['longitude']):
        return None
    neighbors = ledger.execute('''SELECT * FROM assets WHERE state IN ('clear','candidate','card_sent') AND kind != 1
        AND asset_id != ? AND ABS(created - ?) <= ?''',
        (row['asset_id'], row['created'], settings.window_seconds)).fetchall()
    ranked = []
    for other in neighbors:
        if not _valid_gps(other['latitude'], other['longitude']):
            continue
        visibility = photos.execute('SELECT ZHIDDEN,ZTRASHEDSTATE FROM ZASSET WHERE Z_PK=? AND ZUUID=?',
                                    (other['source_pk'], other['asset_id'])).fetchone()
        if visibility is None or _visibility(*visibility):
            continue
        distance = _distance((row['latitude'], row['longitude']),
                             (other['latitude'], other['longitude']))
        if distance <= settings.radius_metres:
            address = _safe_text(other['text'] or '')
            if address:
                ranked.append((distance, other, address))
    if not ranked:
        return None
    _, neighbor, address = min(ranked, key=lambda item: item[0])
    return {
        'incident_type': kind,
        'time_utc': datetime.fromtimestamp(row['created'], timezone.utc).isoformat(),
        'coordinates': {'latitude': row['latitude'], 'longitude': row['longitude']},
        'address_text': address,
        'address_asset_id': neighbor['asset_id'],
        'incident_asset_id': row['asset_id'],
        'confidence': 'needs operator confirmation',
    }


def tick(settings: Settings, analyse: Callable[[Path], ScanResult],
         send_card: Callable[[str, str], bool], now: float,
         state_notice: Callable[[str], None] = lambda _: None) -> None:
    ledger = open_ledger(settings.ledger)
    ledger.row_factory = sqlite3.Row

    def notice(state: str) -> None:
        previous = ledger.execute("SELECT value FROM state WHERE name='scan_state'").fetchone()
        if previous is None or previous[0] != state:
            state_notice(state)
            ledger.execute("INSERT OR REPLACE INTO state VALUES ('scan_state', ?)", (state,))
            ledger.commit()

    def denied_read() -> None:
        notice('Photos database read denied')
        sent = ledger.execute("SELECT value FROM state WHERE name='permission_card_sent'").fetchone()
        if sent is None and send_card('media-monitor-read-permission', '{}'):
            ledger.execute("INSERT INTO state VALUES ('permission_card_sent', '1')")
            ledger.commit()

    database = settings.library / 'database/Photos.sqlite'
    try:
        settings.library.stat()
        database.stat()
    except PermissionError:
        denied_read()
        ledger.close()
        return
    except (FileNotFoundError, NotADirectoryError):
        notice('library unavailable')
        ledger.close()
        return
    except OSError:
        notice('Photos database unavailable')
        ledger.close()
        return
    try:
        photos = open_photos(database)
    except (OSError, sqlite3.Error) as exc:
        denied = isinstance(exc, PermissionError) or (
            isinstance(exc, sqlite3.OperationalError)
            and 'unable to open database file' in str(exc).casefold()
        )
        if denied:
            denied_read()
        else:
            notice('Photos database unavailable')
        ledger.close()
        return
    try:
        notice('ready')
        mark_row = ledger.execute("SELECT value FROM state WHERE name='watermark'").fetchone()
        mark = int(mark_row[0]) if mark_row else 0
        for asset in _assets(photos, mark):
            pk, uid, created, added, hidden, trashed, kind, lat, lon, _, _ = asset
            if (not isinstance(uid, str) or not uid
                    or not isinstance(created, (int, float)) or not math.isfinite(created)
                    or not isinstance(added, (int, float)) or not math.isfinite(added)
                    or kind not in (0, 1)):
                # Still advance the watermark: an unsafe record cannot become eligible later.
                state, reason = 'dropped', 'missing identity or timestamp'
            else:
                reason = _visibility(hidden, trashed)
                state = 'dropped' if reason else 'pending'
            ledger.execute('''INSERT OR IGNORE INTO assets
                (asset_id,source_pk,state,reason,created,added,kind,latitude,longitude)
                VALUES (?,?,?,?,?,?,?,?,?)''',
                (uid if isinstance(uid, str) and uid else f'unknown-{pk}', pk, state, reason,
                 created + EPOCH_2001 if isinstance(created, (int, float)) else None,
                 added + EPOCH_2001 if isinstance(added, (int, float)) else None, kind, lat, lon))
            ledger.execute("INSERT OR REPLACE INTO state VALUES ('watermark', ?)", (str(pk),))
            ledger.commit()
        label_map = json.loads(Path(__file__).with_name('incident_labels.json').read_text())
        for row in ledger.execute("SELECT * FROM assets WHERE state='pending' ORDER BY source_pk").fetchall():
            if now < max(row['created'], row['added']) + settings.delay_seconds:
                continue
            current = _current_asset(photos, row['source_pk'], row['asset_id'])
            reason = 'asset unavailable' if current is None else _visibility(current[0], current[1])
            if reason:
                ledger.execute("UPDATE assets SET state='dropped', reason=? WHERE asset_id=?",
                               (reason, row['asset_id']))
                ledger.commit()
                continue
            if current[2] == 1:
                ledger.execute("UPDATE assets SET state='video' WHERE asset_id=?", (row['asset_id'],))
                ledger.commit()
                continue
            # The image location is internal to this call. Neither exception nor log includes it.
            if not isinstance(current[3], str) or not isinstance(current[4], str):
                ledger.execute("UPDATE assets SET state='private', reason='file unavailable' WHERE asset_id=?",
                               (row['asset_id'],))
                ledger.commit()
                continue
            try:
                originals = (settings.library / 'originals').resolve()
                image = (originals / current[3] / current[4]).resolve()
                inside_library = image.is_relative_to(originals)
            except (OSError, RuntimeError, ValueError, TypeError):
                inside_library = False
            if not inside_library:
                ledger.execute("UPDATE assets SET state='private', reason='file unavailable' WHERE asset_id=?",
                               (row['asset_id'],))
                ledger.commit()
                continue
            try:
                result = analyse(image)
                safe = not (result.person or result.sensitive is not False or result.doubtful)
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError,
                    subprocess.SubprocessError):
                result, safe = None, False
            if not safe:
                ledger.execute("UPDATE assets SET state='private', reason='local safety gate' WHERE asset_id=?",
                               (row['asset_id'],))
            else:
                kind_label = _incident(result.labels, label_map)
                ledger.execute('''UPDATE assets SET state=?, labels=?, text=? WHERE asset_id=?''',
                               ('candidate' if kind_label else 'clear', json.dumps(result.labels),
                                result.text, row['asset_id']))
            ledger.commit()
        for row in ledger.execute("SELECT * FROM assets WHERE state='candidate' ORDER BY source_pk").fetchall():
            visible = photos.execute('SELECT ZHIDDEN,ZTRASHEDSTATE FROM ZASSET WHERE Z_PK=? AND ZUUID=?',
                                     (row['source_pk'], row['asset_id'])).fetchone()
            reason = 'asset unavailable' if visible is None else _visibility(*visible)
            if reason:
                ledger.execute("UPDATE assets SET state='dropped', reason=? WHERE asset_id=?",
                               (reason, row['asset_id']))
                ledger.commit()
                continue
            kind = _incident(tuple(json.loads(row['labels'])), label_map)
            packet = _packet(ledger, photos, row, kind, settings) if kind else None
            if packet is None:
                continue
            # Same key on retries after a crash; the writer must deduplicate and read back.
            key = 'media-incident-' + row['asset_id']
            if send_card(key, json.dumps(packet, sort_keys=True)):
                ledger.execute("UPDATE assets SET state='card_sent', card_key=? WHERE asset_id=?",
                               (key, row['asset_id']))
                ledger.commit()
    finally:
        photos.close()
        ledger.close()


def main() -> int:
    try:
        settings = Settings(delay_seconds=int(os.environ.get('ATELES_MEDIA_DELAY_SECONDS', MIN_DELAY)))
        from execution.scripts.media_monitor_decisions import send_card
        tick(settings, VisionHelper(), send_card, datetime.now(timezone.utc).timestamp(), print)
        return 0
    except UnsafeLibrary as exc:
        print(f'media monitor stopped: {exc}', file=sys.stderr)
    except Exception:
        print('media monitor stopped: local state or analysis unavailable', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
