"""Synthetic database and image-result tests; no personal media is opened."""

import ast
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from execution.daemons.media_monitor.monitor import (
    EPOCH_2001, ScanResult, Settings, UnsafeLibrary, open_ledger, open_photos, tick,
)


def fixture(tmp_path, *, hidden=0, trashed=0, created=0, added=0, kind=0,
            second=False, extra_columns=False):
    root = tmp_path / 'volume'
    db_path = root / 'database/Photos.sqlite'
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(db_path)
    added_field = '' if extra_columns else 'ZADDEDDATE REAL,'
    file_field = '' if extra_columns else ', ZFILENAME TEXT'
    conn.execute(f'''CREATE TABLE ZASSET (Z_PK INTEGER PRIMARY KEY, ZUUID TEXT,
        ZDATECREATED REAL, {added_field} ZHIDDEN INTEGER, ZTRASHEDSTATE INTEGER,
        ZKIND INTEGER, ZLATITUDE REAL, ZLONGITUDE REAL, ZDIRECTORY TEXT{file_field})''')
    conn.execute('''CREATE TABLE ZADDITIONALASSETATTRIBUTES
        (ZASSET INTEGER, ZDATEADDED REAL, ZORIGINALFILENAME TEXT)''')
    row = ('asset-1', created) + (() if extra_columns else (added,)) + (
        hidden, trashed, kind, 0.0, 0.0, 'opaque-dir') + (
        () if extra_columns else ('source-image.jpg',))
    conn.execute(f"INSERT INTO ZASSET VALUES ({','.join('?' for _ in range(len(row) + 1))})",
                 (1, *row))
    conn.execute('INSERT INTO ZADDITIONALASSETATTRIBUTES VALUES (?,?,?)',
                 (1, added, 'source-image.jpg'))
    if second:
        row = ('asset-2', created) + (() if extra_columns else (added,)) + (
            0, 0, 0, 0.0001, 0.0, 'opaque-dir') + (
            () if extra_columns else ('address-image.jpg',))
        conn.execute(f"INSERT INTO ZASSET VALUES ({','.join('?' for _ in range(len(row) + 1))})",
                     (2, *row))
        conn.execute('INSERT INTO ZADDITIONALASSETATTRIBUTES VALUES (?,?,?)',
                     (2, added, 'address-image.jpg'))
    conn.commit()
    conn.close()
    return root, db_path


def state(settings, asset='asset-1'):
    db = open_ledger(settings.ledger)
    result = db.execute('SELECT state,reason FROM assets WHERE asset_id=?', (asset,)).fetchone()
    db.close()
    return result


def run(settings, now, result=None, cards=None, calls=None):
    cards = cards if cards is not None else []
    calls = calls if calls is not None else []

    def analyse(path):
        calls.append(path)
        return result or ScanResult(('graffiti',), '', False, False, False)

    tick(settings, analyse, lambda key, text: cards.append((key, text)) or True, now)
    return cards, calls


def test_delay_59_and_61_minutes(tmp_path):
    root, _ = fixture(tmp_path)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    calls = []
    run(settings, EPOCH_2001 + 59 * 60, calls=calls)
    assert state(settings)[0] == 'pending' and not calls
    run(settings, EPOCH_2001 + 61 * 60, calls=calls)
    assert state(settings)[0] == 'candidate' and len(calls) == 1


def test_later_of_created_and_added(tmp_path):
    root, _ = fixture(tmp_path, created=0, added=4000)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    run(settings, EPOCH_2001 + 4000 + 59 * 60)
    assert state(settings)[0] == 'pending'
    run(settings, EPOCH_2001 + 4000 + 61 * 60)
    assert state(settings)[0] == 'candidate'
    with pytest.raises(ValueError):
        Settings(delay_seconds=3599)


def test_added_date_and_filename_from_additional_attributes(tmp_path):
    root, _ = fixture(tmp_path, added=4000, extra_columns=True)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    run(settings, EPOCH_2001 + 4000 + 59 * 60)
    assert state(settings)[0] == 'pending'
    run(settings, EPOCH_2001 + 4000 + 61 * 60)
    assert state(settings)[0] == 'candidate'


def test_hidden_first_sight_never_reanalysed(tmp_path):
    root, path = fixture(tmp_path, hidden=1)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    run(settings, EPOCH_2001 + 100)
    assert state(settings) == ('dropped', 'hidden')
    conn = sqlite3.connect(path)
    conn.execute('UPDATE ZASSET SET ZHIDDEN=0')
    conn.commit()
    conn.close()
    _, calls = run(settings, EPOCH_2001 + 5000)
    assert state(settings) == ('dropped', 'hidden') and not calls


def test_hidden_between_sight_and_analysis(tmp_path):
    root, path = fixture(tmp_path)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    run(settings, EPOCH_2001 + 100)
    conn = sqlite3.connect(path)
    conn.execute('UPDATE ZASSET SET ZHIDDEN=1')
    conn.commit()
    conn.close()
    _, calls = run(settings, EPOCH_2001 + 4000)
    assert state(settings) == ('dropped', 'hidden') and not calls


def test_deleted_between_sight_and_analysis(tmp_path):
    root, path = fixture(tmp_path)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    run(settings, EPOCH_2001 + 100)
    conn = sqlite3.connect(path)
    conn.execute('UPDATE ZASSET SET ZTRASHEDSTATE=1')
    conn.commit()
    conn.close()
    _, calls = run(settings, EPOCH_2001 + 4000)
    assert state(settings) == ('dropped', 'recently deleted') and not calls


def test_recently_deleted(tmp_path):
    root, _ = fixture(tmp_path, trashed=1)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    _, calls = run(settings, EPOCH_2001 + 100)
    assert state(settings) == ('dropped', 'recently deleted') and not calls


def test_video_seen_without_analysis_after_delay(tmp_path):
    root, _ = fixture(tmp_path, kind=1)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    _, calls = run(settings, EPOCH_2001 + 4000)
    assert state(settings)[0] == 'video' and not calls


def test_unreadable_visibility_is_dropped(tmp_path):
    root, _ = fixture(tmp_path, hidden=None)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    _, calls = run(settings, EPOCH_2001 + 4000)
    assert state(settings) == ('dropped', 'unreadable visibility') and not calls


def test_missing_flag_column_fails_closed(tmp_path):
    root, path = fixture(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute('ALTER TABLE ZASSET DROP COLUMN ZHIDDEN')
    conn.commit()
    conn.close()
    with pytest.raises(UnsafeLibrary, match='visibility field'):
        open_photos(path)


def test_unmounted_idles_and_logs_only_state_change(tmp_path):
    settings = Settings(library=tmp_path / 'absent', ledger=tmp_path / 'state/ledger.sqlite')
    notices = []
    for _ in range(2):
        tick(settings, lambda _: pytest.fail('analysis called'),
             lambda *_: pytest.fail('card sent'), EPOCH_2001 + 4000, notices.append)
    assert notices == ['library unavailable']


def test_denied_read_sends_one_operator_action_card(tmp_path):
    root, _ = fixture(tmp_path)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    cards, notices = [], []
    with patch('execution.daemons.media_monitor.monitor.open_photos',
               side_effect=PermissionError):
        for _ in range(2):
            tick(settings, lambda _: pytest.fail('analysis called'),
                 lambda key, text: cards.append((key, text)) or True,
                 EPOCH_2001 + 4000, notices.append)
    assert cards == [('media-monitor-read-permission', '{}')]
    assert notices == ['Photos database read denied']


def test_denied_database_stat_sends_operator_action_card(tmp_path):
    root, db_path = fixture(tmp_path)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    original = Path.stat
    cards = []

    def denied(self, *args, **kwargs):
        if self == db_path:
            raise PermissionError('synthetic denial')
        return original(self, *args, **kwargs)

    with patch.object(Path, 'stat', denied):
        tick(settings, lambda _: pytest.fail('analysis called'),
             lambda key, text: cards.append((key, text)) or True,
             EPOCH_2001 + 4000)
    assert cards == [('media-monitor-read-permission', '{}')]


def test_photos_opened_read_only(tmp_path):
    _, path = fixture(tmp_path)
    conn = open_photos(path)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute('UPDATE ZASSET SET ZHIDDEN=1')
    conn.close()


def test_package_has_no_network_imports():
    directory = Path(__file__).parent
    forbidden = {'requests', 'urllib', 'http', 'socket', 'httpx', 'aiohttp',
                 'openai', 'anthropic', 'boto3', 'google', 'azure'}
    for path in directory.glob('*.py'):
        tree = ast.parse(path.read_text())
        roots = {alias.name.split('.')[0] for node in ast.walk(tree)
                 if isinstance(node, ast.Import) for alias in node.names}
        roots |= {node.module.split('.')[0] for node in ast.walk(tree)
                  if isinstance(node, ast.ImportFrom) and node.module}
        assert not roots & forbidden


def test_person_is_private_and_no_packet(tmp_path):
    root, _ = fixture(tmp_path, second=True)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    cards, _ = run(settings, EPOCH_2001 + 4000,
                   ScanResult(('graffiti',), 'Avenue 12', True, False, False))
    assert state(settings)[0] == 'private' and not cards


def test_unavailable_sensitivity_analysis_is_private(tmp_path):
    root, _ = fixture(tmp_path)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    cards, _ = run(settings, EPOCH_2001 + 4000,
                   ScanResult(('graffiti',), '', False, None, False))
    assert state(settings)[0] == 'private' and not cards


def test_source_reference_outside_library_is_not_opened(tmp_path):
    root, path = fixture(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE ZASSET SET ZDIRECTORY='../../outside'")
    conn.commit()
    conn.close()
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    _, calls = run(settings, EPOCH_2001 + 4000)
    assert state(settings)[0] == 'private' and not calls


def test_packet_does_not_expose_source_location(tmp_path):
    root, _ = fixture(tmp_path, second=True)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')
    cards = []
    notices = []
    def analyse(path):
        return ScanResult(('graffiti',), '', False, False, False) if 'source-image' in str(path) \
            else ScanResult(('building',), 'Example Street 12', False, False, False)
    tick(settings, analyse, lambda key, text: cards.append((key, text)) or True,
         EPOCH_2001 + 4000, notices.append)
    assert len(cards) == 1
    assert 'Example Street 12' in cards[0][1]
    assert 'source-image.jpg' not in cards[0][1]
    assert 'address-image.jpg' not in cards[0][1]
    assert str(root) not in cards[0][1]
    assert 'source-image.jpg' not in str(notices)
    assert 'address-image.jpg' not in str(notices)
    assert str(root) not in str(notices)
    assert state(settings)[0] == 'card_sent'


def test_decision_writer_sends_only_extracted_text():
    from execution.scripts.media_monitor_decisions import send_card

    packet = {
        'incident_type': 'graffiti', 'time_utc': '2001-01-01T00:00:00+00:00',
        'coordinates': {'latitude': 0.0, 'longitude': 0.0},
        'address_text': 'Example Street 12', 'address_asset_id': 'asset-2',
        'incident_asset_id': 'asset-1',
    }
    records = []

    def store(entities, *_args, **_kwargs):
        records.extend(entities)
        return []

    with patch('execution.scripts.media_monitor_decisions.neotoma_io.store_and_verify', store):
        assert send_card('media-incident-asset-1', json.dumps(packet))
    assert len(records) == 1
    assert set(records[0]) == {
        'entity_type', 'canonical_name', 'title', 'summary', 'options', 'status',
    }
    assert records[0]['options'] == ['Yes', 'Change the address', 'Skip']


def test_decision_write_without_readback_does_not_mark_sent(tmp_path):
    root, _ = fixture(tmp_path, second=True)
    settings = Settings(library=root, ledger=tmp_path / 'state/ledger.sqlite')

    def analyse(path):
        return ScanResult(('graffiti',), '', False, False, False) if 'source-image' in str(path) \
            else ScanResult(('building',), 'Example Street 12', False, False, False)

    tick(settings, analyse, lambda *_: False, EPOCH_2001 + 4000)
    assert state(settings)[0] == 'candidate'
