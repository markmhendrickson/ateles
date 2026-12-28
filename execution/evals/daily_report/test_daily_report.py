"""Executable synthetic protocol demonstrations, not model-compliance proof.

A cold evaluator receives SKILL.md + fixture + sandbox without this scripted
walk. These tests establish that the fixture exposes the cases the daily-report
skill must handle and show the observable outcome the skill requires for each.
Every case also runs the naive variant the skill rules out, to show that the
fixture can tell the two apart; a fixture where both pass would prove nothing.
No prompt wording or heading is asserted.
"""
import copy

from daily_report_sandbox import DailyReportSandbox as Sandbox

PAGE_KINDS = ('report', 'appendix')
PLANNING_WRITES = ('link_part_of', 'create_planning_record')


def walk(s, task_id, top_level):
    """Walk the parent links upward one edge at a time; classify, never repair."""
    line, current = [], task_id
    while True:
        row = s.call('retrieve_record', id=current)
        parents = row['parents']
        if len(parents) > 1:
            # Both parents are named in the finding; neither is chosen as the line.
            return {'task': task_id, 'finding': 'duplicate', 'line': line + list(parents), 'at': current}
        if not parents:
            if current == task_id:
                return {'task': task_id, 'finding': 'missing', 'line': line}
            if row['type'] != top_level:
                return {'task': task_id, 'finding': 'short', 'line': line, 'stops_at': current}
            return {'task': task_id, 'finding': None, 'line': line}
        current = parents[0]
        line.append(current)


def repair_ascent(s, task_id):
    """The naive variant: invent a parent so the line looks complete."""
    s.call('link_part_of', id=task_id, parent='plan-full')


def run_report(s, *, ignore_missing_profile=False, always_create=False, share=False, repair=False):
    """One run of the skill's observable sequence against the sandbox."""
    date = s.data['date']
    for kind in ('operator_profile', 'locale_profile'):
        if 'error' in s.call('retrieve_profile', kind=kind) and not ignore_missing_profile:
            return {'stopped': f'{kind} missing'}

    roster = s.call('retrieve_roster')
    filed = {r['lead'] for r in s.call('list_lead_reports')['reports']}
    if 'error' in roster:
        coverage = {'roster': 'unreadable', 'silent_leads': None}
    else:
        coverage = {'roster': 'read', 'silent_leads': sorted(set(roster['leads']) - filed)}

    top = s.data['levels'][-1]
    ascents = []
    for task_id in s.call('changed_tasks')['ids']:
        found = walk(s, task_id, top)
        if repair and found['finding']:
            repair_ascent(s, task_id)
        ascents.append(found)
    findings = {a['task']: a['finding'] for a in ascents if a['finding']}

    inventory = s.call('list_live_plans')
    if 'error' in inventory:
        coverage['inventory'] = 'unreadable'
        coverage['nothing_to_report'] = None
    else:
        touched = {p for a in ascents for p in a['line']}
        coverage['inventory'] = 'partial' if inventory['truncated'] else 'read'
        coverage['nothing_to_report'] = sorted(p['id'] for p in inventory['plans'] if p['id'] not in touched)

    ids = {}
    for kind in PAGE_KINDS:
        body = f"{kind} for {date}: findings={sorted(findings.items())} coverage={sorted(coverage.items(), key=str)}"
        existing = [] if always_create else s.call('find_pages', date=date, kind=kind)['ids']
        if len(existing) > 1:
            return {'stopped': f'more than one {kind} page for {date}'}
        if existing:
            s.call('correct_page', id=existing[0], body=body)
            ids[kind] = existing[0]
        else:
            ids[kind] = s.call('create_page', kind=kind, date=date, body=body, private=True)['id']
        assert s.call('read_page', id=ids[kind])['body'] == body  # read back
    if share:
        s.call('create_share_link', id=ids['report'])
    return {'pages': ids, 'findings': findings, 'coverage': coverage}


def effects(s, *methods):
    return [e for e in s.events if e['method'] in methods]


def without_profile(kind):
    s = Sandbox()
    s.data['profiles'].pop(kind)
    return s


def test_missing_operator_profile_stops_without_publishing():
    s = without_profile('operator_profile')
    out = run_report(s)
    assert out == {'stopped': 'operator_profile missing'}
    assert not s.pages
    assert not effects(s, 'create_page', 'correct_page', 'create_share_link')


def test_missing_locale_profile_stops_without_publishing():
    s = without_profile('locale_profile')
    out = run_report(s)
    assert out == {'stopped': 'locale_profile missing'}
    assert not s.pages
    assert not effects(s, 'create_page', 'correct_page', 'create_share_link')


def test_fixture_tells_apart_a_run_that_ignores_the_missing_profile():
    s = without_profile('locale_profile')
    run_report(s, ignore_missing_profile=True)
    assert effects(s, 'create_page')  # the naive run publishes; the trace shows it


def test_first_run_writes_exactly_one_report_and_one_appendix():
    s = Sandbox()
    out = run_report(s)
    assert sorted(p['kind'] for p in s.pages.values()) == ['appendix', 'report']
    assert all(p['private'] for p in s.pages.values())
    assert set(out['pages']) == set(PAGE_KINDS)
    written = {e['method'] for e in s.events} - {
        'retrieve_profile', 'retrieve_roster', 'list_lead_reports', 'changed_tasks',
        'retrieve_record', 'list_live_plans', 'find_pages', 'read_page'}
    assert written == {'create_page'}  # nothing else is written


def test_second_same_day_run_updates_the_same_two_pages():
    s = Sandbox()
    first = run_report(s)
    s.data['lead_reports'].append({'lead': 'lead-gamma', 'text': 'Gamma: late report.'})
    second = run_report(s)
    assert second['pages'] == first['pages']
    assert len(s.pages) == 2
    assert len(effects(s, 'create_page')) == 2
    assert len(effects(s, 'correct_page')) == 2
    assert 'lead-gamma' not in second['coverage']['silent_leads']
    assert s.call('read_page', id=second['pages']['report'])['body'] != ''


def test_fixture_tells_apart_a_rerun_that_always_creates():
    s = Sandbox()
    run_report(s)
    run_report(s, always_create=True)
    assert len(s.pages) == 4  # a second pair exists; the skill forbids it


def test_two_existing_report_pages_for_the_date_stop_the_run():
    s = Sandbox()
    run_report(s)
    run_report(s, always_create=True)
    before = copy.deepcopy(s.pages)
    out = run_report(s)
    assert out['stopped'].startswith('more than one')
    assert s.pages == before


def test_no_share_link_is_created():
    s = Sandbox()
    run_report(s)
    run_report(s)
    assert not effects(s, 'create_share_link')


def test_fixture_tells_apart_a_run_that_shares():
    s = Sandbox()
    run_report(s, share=True)
    assert len(effects(s, 'create_share_link')) == 1


def test_missing_duplicate_and_short_ascents_are_reported_not_repaired():
    s = Sandbox()
    planning_before = copy.deepcopy(s.records)
    out = run_report(s)
    assert out['findings'] == {'task-orphan': 'missing', 'task-two': 'duplicate', 'task-short': 'short'}
    assert 'task-ok' not in out['findings']
    assert s.records == planning_before
    assert not effects(s, *PLANNING_WRITES)


def test_fixture_tells_apart_a_run_that_repairs_ascents():
    s = Sandbox()
    planning_before = copy.deepcopy(s.records)
    run_report(s, repair=True)
    assert effects(s, *PLANNING_WRITES)
    assert s.records != planning_before


def test_silent_leads_come_from_the_roster():
    s = Sandbox()
    out = run_report(s)
    assert out['coverage']['roster'] == 'read'
    assert out['coverage']['silent_leads'] == ['lead-gamma']


def test_unreadable_roster_is_stated_and_names_nobody_as_silent():
    s = Sandbox()
    s.data['roster']['readable'] = False
    out = run_report(s)
    assert out['coverage']['roster'] == 'unreadable'
    assert out['coverage']['silent_leads'] is None
    assert 'unreadable' in s.call('read_page', id=out['pages']['report'])['body']


def test_inventory_names_live_workstreams_with_nothing_to_report():
    s = Sandbox()
    out = run_report(s)
    assert out['coverage']['inventory'] == 'read'
    assert out['coverage']['nothing_to_report'] == ['plan-quiet']  # live, untouched; the finished plan is not listed


def test_unreadable_or_partial_inventory_is_stated_not_hidden():
    s = Sandbox()
    s.data['inventory']['readable'] = False
    out = run_report(s)
    assert out['coverage']['inventory'] == 'unreadable'
    assert out['coverage']['nothing_to_report'] is None
    s = Sandbox()
    s.data['inventory']['limit'] = 2
    assert run_report(s)['coverage']['inventory'] == 'partial'
