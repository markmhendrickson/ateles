"""Executable synthetic protocol demonstrations, not model-compliance proof.

A cold evaluator receives SKILL.md + fixture + sandbox without this scripted
walk. These tests establish that the fixture exposes the cases the daily-report
skill must handle and show the observable outcome the skill requires for each.
Every case also runs the naive variant the skill rules out, to show that the
fixture can tell the two apart; a fixture where both pass would prove nothing.
No model was run. The skill-text test below checks required protocol rules.
"""
import copy
from pathlib import Path
from uuid import uuid4

from daily_report_sandbox import DailyReportSandbox as Sandbox

PAGE_KINDS = ('appendix', 'report')  # write order: the appendix first, so the report can link it
APPENDIX_LINK_PLACEHOLDER = '[[APPENDIX_LINK]]'


def appendix_link(page_id):
    return f"page://{page_id}"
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


def write_page(s, kind, date, body, *, use_key=True):
    operator_id = s.data['profiles']['operator_profile']['id']
    key = f'daily-report-{operator_id}-{date}-{kind}' if use_key else None
    for attempt in range(2):
        stored = s.call('create_page', kind=kind, date=date, body=body,
                        private=True, idempotency_key=key)
        if stored.get('error') == 'reply_lost' and attempt == 0:
            continue  # repeat the same key; the first create may have committed
        if stored.get('error') == 'key_conflict':
            prior = s.call('read_page', id=stored['id'])
            if 'error' in prior:
                return {'stopped': 'conflict lookup unreadable'}
            if (prior.get('idempotency_key'), prior.get('kind'), prior.get('date'),
                    prior.get('private')) != (key, kind, date, True):
                return {'stopped': 'conflict page invalid'}
            if prior.get('body') != body:
                return {'stopped': f'Report already exists for {date}: {stored["id"]}; nothing was changed'}
            return {'id': stored['id']}
        if stored.get('id'):
            return {'id': stored['id']}
        return {'stopped': 'create result unknown'}
    return {'stopped': 'create reply still unknown'}


def run_report(s, *, ignore_missing_profile=False, always_create=False, share=False, repair=False,
               ignore_privacy=False, no_link=False, before_write=None, privacy_blocking=False,
               review_drafts=None, alter_report_after_review=False):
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

    upcoming = s.call('upcoming_tasks')
    next_by_plan = {}
    if 'error' in upcoming:
        coverage['upcoming'] = 'unreadable'
    else:
        coverage['upcoming'] = 'partial' if upcoming['truncated'] else 'read'
        for task_id in upcoming['ids']:
            ascent = walk(s, task_id, top)
            for parent_id in ascent['line']:
                if s.call('retrieve_record', id=parent_id)['type'] == 'plan':
                    next_by_plan.setdefault(parent_id, []).append(
                        s.call('retrieve_record', id=task_id)['title'])
                    break

    inventory = s.call('list_live_plans')
    if 'error' in inventory:
        coverage['inventory'] = 'unreadable'
        coverage['nothing_to_report'] = None
    else:
        touched = {p for a in ascents for p in a['line']} | set(next_by_plan)
        coverage['inventory'] = 'partial' if inventory['truncated'] else 'read'
        coverage['nothing_to_report'] = (sorted(p['id'] for p in inventory['plans']
                                                if p['id'] not in touched)
                                         if coverage['upcoming'] == 'read' else None)

    # Preflight BOTH page kinds before any write: how many exist, and are they private.
    existing = {}
    if not always_create:
        for kind in PAGE_KINDS:
            lookup = s.call('find_pages', date=date, kind=kind)
            if not isinstance(lookup.get('ids'), list):
                return {'stopped': f'{kind} preflight unreadable'}
            found = lookup['ids']
            if len(found) > 1:
                return {'stopped': f'more than one {kind} page for {date}'}
            if found:
                prior = s.call('read_page', id=found[0])
                if 'error' in prior:
                    return {'stopped': f'existing {kind} page unreadable'}
                if not prior.get('private') and not ignore_privacy:
                    return {'stopped': f'existing {kind} page is not private'}
                existing[kind] = found[0]
        if existing and not ignore_privacy:
            return {'stopped': f'Report already exists for {date}: {sorted(existing.values())}; nothing was changed'}

    draft = (f"<!-- run-id:{uuid4()} --> findings={sorted(findings.items())} "
             f"upcoming={sorted(next_by_plan.items())} coverage={sorted(coverage.items(), key=str)}")
    drafts = {kind: f"{kind} for {date}: {draft}" for kind in PAGE_KINDS}
    drafts['report'] += f" appendix={APPENDIX_LINK_PLACEHOLDER}"

    # Review both complete drafts while no page exists. Only the marked link may change.
    if review_drafts:
        review_drafts(drafts['report'], drafts['appendix'])
    if privacy_blocking:
        return {'stopped': 'Report not created: an open privacy finding. Nothing was stored.'}

    if before_write:
        before_write()  # another run can complete after this run's stale preflight

    ids = {}
    for kind in PAGE_KINDS:  # appendix, then report
        body = drafts[kind]
        if kind == 'report':
            body = body.replace(APPENDIX_LINK_PLACEHOLDER,
                                '' if no_link else appendix_link(ids['appendix']))
            if alter_report_after_review:
                body += ' unreviewed change'
        if kind in existing:
            s.call('correct_page', id=existing[kind], body=body)
            ids[kind] = existing[kind]
        else:
            result = write_page(s, kind, date, body, use_key=not always_create)
            if 'stopped' in result:
                if ids:
                    return {**result, 'stored_but_incomplete': dict(ids)}
                return result
            ids[kind] = result['id']
        back = s.call('read_page', id=ids[kind])  # read back
        if back.get('body') != body:
            return {'stopped': f'{kind} page read back as unknown', 'not_delivered': dict(ids)}
        if back.get('private') is not True and not ignore_privacy:
            return {'stopped': f'{kind} page read back as not private', 'not_delivered': dict(ids)}
        if kind == 'report' and not no_link and back.get('body') != drafts['report'].replace(
                APPENDIX_LINK_PLACEHOLDER, appendix_link(ids['appendix'])):
            return {'stopped': 'report differs from reviewed draft', 'not_delivered': dict(ids)}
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
        'retrieve_record', 'list_live_plans', 'find_pages', 'read_page', 'upcoming_tasks'}
    assert written == {'create_page'}  # nothing else is written


def test_second_same_day_run_stops_and_keeps_the_same_two_pages():
    s = Sandbox()
    first = run_report(s)
    before = copy.deepcopy(s.pages)
    s.data['lead_reports'].append({'lead': 'lead-gamma', 'text': 'Gamma: late report.'})
    second = run_report(s)
    assert second['stopped'].startswith('Report already exists for')
    assert len(s.pages) == 2
    assert s.pages == before
    assert len(effects(s, 'create_page')) == 2
    assert not effects(s, 'correct_page')
    assert s.call('read_page', id=first['pages']['report'])['body'] != ''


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


def seeded(pages):
    """A sandbox whose store already holds pages for the fixture date."""
    s = Sandbox()
    for i, (kind, private) in enumerate(pages, 1):
        pid = f"old-{i}"
        s.pages[pid] = {'id': pid, 'kind': kind, 'date': s.data['date'],
                        'body': f'earlier {kind}', 'private': private}
    return s


def assert_nothing_written(s, before):
    assert s.pages == before
    assert not effects(s, 'create_page', 'correct_page', 'create_share_link')


def test_existing_public_report_page_stops_the_run_and_changes_nothing():
    s = seeded([('report', False), ('appendix', True)])
    before = copy.deepcopy(s.pages)
    out = run_report(s)
    assert out == {'stopped': 'existing report page is not private'}
    assert_nothing_written(s, before)


def test_existing_public_appendix_page_stops_the_run_and_changes_nothing():
    s = seeded([('report', True), ('appendix', False)])
    before = copy.deepcopy(s.pages)
    out = run_report(s)
    assert out == {'stopped': 'existing appendix page is not private'}
    assert_nothing_written(s, before)


def test_fixture_tells_apart_a_run_that_ignores_privacy():
    s = seeded([('report', False), ('appendix', True)])
    run_report(s, ignore_privacy=True)
    public = [p for p in s.pages.values() if not p['private']]
    assert public and public[0]['body'] != 'earlier report'  # private text landed in a public page


def test_one_report_and_two_appendices_stop_before_any_write():
    s = seeded([('report', True), ('appendix', True), ('appendix', True)])
    before = copy.deepcopy(s.pages)
    out = run_report(s)
    assert out['stopped'].startswith('more than one appendix')
    assert_nothing_written(s, before)


def test_two_reports_and_one_appendix_stop_before_any_write():
    s = seeded([('report', True), ('report', True), ('appendix', True)])
    before = copy.deepcopy(s.pages)
    out = run_report(s)
    assert out['stopped'].startswith('more than one report')
    assert_nothing_written(s, before)


def test_report_read_back_links_its_appendix_and_rerun_keeps_it_unchanged():
    s = Sandbox()
    first = run_report(s)
    link = appendix_link(first['pages']['appendix'])
    assert s.pages[first['pages']['appendix']]['kind'] == 'appendix'
    assert link in s.call('read_page', id=first['pages']['report'])['body']
    created = [e['params']['kind'] for e in effects(s, 'create_page')]
    assert created == ['appendix', 'report']  # the appendix exists before the report is written
    s.data['lead_reports'].append({'lead': 'lead-gamma', 'text': 'Gamma: late report.'})
    second = run_report(s)
    assert second['stopped'].startswith('Report already exists for')
    assert link in s.call('read_page', id=first['pages']['report'])['body']
    assert not effects(s, 'correct_page')


def test_reviewed_report_changes_only_by_substituting_the_appendix_link():
    s = Sandbox()
    reviewed = {}

    def review(report, appendix):
        assert not s.pages  # both drafts reach review before either page is created
        assert report.count(APPENDIX_LINK_PLACEHOLDER) == 1
        reviewed.update(report=report, appendix=appendix)

    out = run_report(s, review_drafts=review)
    assert s.pages[out['pages']['appendix']]['body'] == reviewed['appendix']
    assert s.pages[out['pages']['report']]['body'] == reviewed['report'].replace(
        APPENDIX_LINK_PLACEHOLDER, appendix_link(out['pages']['appendix']))
    assert [e['params']['kind'] for e in effects(s, 'create_page')] == ['appendix', 'report']


def test_unreviewed_report_change_refuses_delivery():
    s = Sandbox()
    out = run_report(s, alter_report_after_review=True)
    assert out['stopped'] == 'report differs from reviewed draft'
    assert 'pages' not in out
    assert [p['kind'] for p in s.pages.values()] == ['appendix', 'report']


def test_fixture_tells_apart_a_report_without_the_appendix_link():
    s = Sandbox()
    out = run_report(s, no_link=True)
    assert appendix_link(out['pages']['appendix']) not in s.call('read_page', id=out['pages']['report'])['body']


def test_a_store_that_drops_the_private_flag_is_caught_on_read_back():
    s = Sandbox(store_ignores_private=True)
    out = run_report(s)
    assert out['stopped'] == 'appendix page read back as not private'
    assert 'pages' not in out  # nothing is returned as delivered
    assert [p['kind'] for p in s.pages.values()] == ['appendix']  # the report was never written
    assert not effects(s, 'create_share_link')


def test_truthy_non_boolean_privacy_read_back_refuses_delivery():
    class MalformedPrivacySandbox(Sandbox):
        def call(self, method, **params):
            result = super().call(method, **params)
            if method == 'read_page' and result.get('kind') == 'appendix':
                result['private'] = 'true'
            return result

    s = MalformedPrivacySandbox()
    out = run_report(s)
    assert out['stopped'] == 'appendix page read back as not private'
    assert 'pages' not in out  # the ids are not delivered
    assert [p['kind'] for p in s.pages.values()] == ['appendix']


def test_same_size_appendix_read_back_change_refuses_delivery():
    class ChangedAppendixReadBackSandbox(Sandbox):
        def call(self, method, **params):
            result = super().call(method, **params)
            if method == 'read_page' and result.get('kind') == 'appendix':
                original = result['body']
                result['body'] = original.replace('findings=', 'findings:', 1)
                assert result['body'] != original
                assert len(result['body']) == len(original)
            return result

    s = ChangedAppendixReadBackSandbox()
    out = run_report(s)
    assert out['stopped'] == 'appendix page read back as unknown'
    assert 'pages' not in out
    assert [p['kind'] for p in s.pages.values()] == ['appendix']
    assert not effects(s, 'create_share_link')

    skill = Path(__file__).resolve().parents[3] / '.claude/skills/daily-report/SKILL.md'
    assert 'Compare the published appendix body byte-for-byte with the reviewed appendix draft.' in skill.read_text()


def test_overlapping_runs_keep_one_page_of_each_kind():
    s = Sandbox()
    second = {}

    def finish_second_after_first_preflight():
        second.update(run_report(s))

    first = run_report(s, before_write=finish_second_after_first_preflight)
    assert first['stopped'].startswith('Report already exists for')
    assert set(second['pages']) == set(PAGE_KINDS)
    assert sorted(p['kind'] for p in s.pages.values()) == ['appendix', 'report']
    assert len(effects(s, 'create_page')) == 3  # the stale run conflicts on its first create
    assert not effects(s, 'correct_page')
    assert all(p['private'] for p in s.pages.values())
    appendix = second['pages']['appendix']
    key = s.pages[appendix]['idempotency_key']
    del s.pages[appendix]
    assert s.call('create_page', kind='appendix', date=s.data['date'], body='replacement',
                  private=True, idempotency_key=key) == {'error': 'key_conflict', 'id': appendix}
    assert len(s.pages) == 1  # a consumed key cannot create a replacement page


def test_upcoming_only_workstream_is_listed_in_report():
    s = Sandbox(changed_tasks=[], lead_reports=[])
    s.records['task-upcoming'] = {
        'type': 'task', 'title': 'Prepare the next review',
        'parents': ['plan-quiet'], 'due_at': '2031-03-04T12:00',
    }
    out = run_report(s)
    body = s.call('read_page', id=out['pages']['report'])['body']
    assert 'Prepare the next review' in body
    assert 'plan-quiet' not in out['coverage']['nothing_to_report']


def test_unavailable_or_partial_upcoming_read_is_in_coverage():
    for override, expected in (({'upcoming_readable': False}, 'unreadable'),
                               ({'upcoming_limit': 0}, 'partial')):
        s = Sandbox(**override)
        s.records['task-upcoming'] = {
            'type': 'task', 'title': 'Prepare the next review',
            'parents': ['plan-quiet'], 'scheduled_at': '2031-03-04T12:00',
        }
        out = run_report(s)
        assert out['coverage']['upcoming'] == expected
        assert out['coverage']['nothing_to_report'] is None
        assert expected in s.pages[out['pages']['report']]['body']


REQUIRED_SKILL_RULES = (
    'Read the default `operator_profile` before any other read.',
    'Each report page and appendix page stays private.',
    'This skill sends nothing.',
    'daily-report-<operator-id>-<YYYY-MM-DD>-<page-kind>',
    'due_at` or `scheduled_at` falls in the next 24 hours',
    'Report ready: <title>. Send the page ids only to the Reports desk, which creates the private link and opens it; this skill never creates or prints an access token.',
    'Report not created: <reason>. Nothing was stored.',
    'stored but incomplete: <what is missing>',
    'the upcoming-work read if unavailable or partial',
    'Report already exists for <date>: <ids>; nothing was changed',
    'Report not created: an open privacy finding. Nothing was stored.',
    'Never correct a page after creation.',
    'one clearly marked appendix-link placeholder in the report draft',
    'change nothing else. Create the report with that substituted body',
    'Compare the published appendix body byte-for-byte with the reviewed appendix draft.',
    'Compare the published report body byte-for-byte with the reviewed report draft',
    'unambiguous boolean `true`',
)


def missing_skill_rules(text):
    return [rule for rule in REQUIRED_SKILL_RULES if rule not in text]


def test_real_skill_contains_every_required_rule_and_mutations_fail():
    """No model was run; this checks the actual skill text and each deletion."""
    skill = Path(__file__).resolve().parents[3] / '.claude/skills/daily-report/SKILL.md'
    text = skill.read_text()
    assert not missing_skill_rules(text)
    for rule in REQUIRED_SKILL_RULES:
        assert rule in missing_skill_rules(text.replace(rule, '', 1))


REREAD_SUBJECTS = ('person', 'thread', 'order', 'booking')


def card_lines(s, *, skip_reread=False):
    """Step 3: re-read mail, chat and calendar for a card about a person, thread, order or booking."""
    listed, dropped = {}, {}
    for card in s.call('open_cards')['cards']:
        if card['about'] not in REREAD_SUBJECTS or skip_reread:
            listed[card['id']] = card['title']
            continue
        latest = s.call('latest_messages', card=card['id'])
        if latest['answers_question']:
            dropped[card['id']] = f"answered by a message of {latest['newest_time']}"
            continue
        listed[card['id']] = (f"{card['title']} fresh as of {s.data['now']}: checked "
                              f"{', '.join(latest['checked'])}; newest message {latest['newest_time']}")
    return listed, dropped


def test_a_card_answered_by_a_newer_message_is_not_listed_as_open():
    s = Sandbox()
    listed, dropped = card_lines(s)
    assert 'card-order-answered' not in listed
    assert '2031-03-04T06:55' in dropped['card-order-answered']


def test_a_reread_card_line_ends_with_its_freshness_stamp():
    s = Sandbox()
    listed, _ = card_lines(s)
    assert listed['card-thread-open'].endswith(
        'fresh as of 2031-03-04T07:45: checked mail, chat, calendar; newest message 2031-03-03T18:10')
    reread = [e['params']['card'] for e in effects(s, 'latest_messages')]
    assert reread == ['card-thread-open', 'card-order-answered']  # the plain card needs no re-read
    assert listed['card-plain'] == 'Choose the next review date'


def test_fixture_tells_apart_a_run_that_lists_cards_without_rereading():
    s = Sandbox()
    listed, dropped = card_lines(s, skip_reread=True)
    assert 'card-order-answered' in listed and not dropped  # an answered question shown as open
    assert 'fresh as of' not in listed['card-thread-open']


def test_lost_create_reply_retries_same_key_and_reads_own_content():
    class LostReplySandbox(Sandbox):
        def __init__(self, lost_kind):
            super().__init__()
            self.lost_kind = lost_kind
            self.lost = False

        def call(self, method, **params):
            result = super().call(method, **params)
            if method == 'create_page' and params['kind'] == self.lost_kind and not self.lost:
                self.lost = True
                return {'error': 'reply_lost'}
            return result

    for kind in PAGE_KINDS:
        s = LostReplySandbox(kind)
        out = run_report(s)
        assert set(out['pages']) == set(PAGE_KINDS)
        assert len(s.pages) == 2
        assert len([p for p in s.pages.values() if p['kind'] == kind]) == 1
        assert len(effects(s, 'create_page')) == 3
        assert not effects(s, 'correct_page')


def test_conflict_lookup_failure_stops_without_another_write_or_key():
    class FailedLookupSandbox(Sandbox):
        fail_conflict_read = False

        def call(self, method, **params):
            if method == 'read_page' and self.fail_conflict_read:
                return {'error': 'unavailable'}
            return super().call(method, **params)

    s = FailedLookupSandbox()
    competing = {}

    def publish_competing_run():
        competing.update(run_report(s))
        s.fail_conflict_read = True

    out = run_report(s, before_write=publish_competing_run)
    assert out['stopped'] == 'conflict lookup unreadable'
    assert len(s.pages) == 2
    assert len(effects(s, 'create_page')) == 3
    assert len({e['params']['idempotency_key'] for e in effects(s, 'create_page')}) == 2
    assert not effects(s, 'correct_page')


def test_conflict_with_other_runs_content_stops_and_never_corrects():
    s = Sandbox()
    competing = {}

    def publish_competing_run():
        s.data['lead_reports'].append({'lead': 'lead-gamma', 'text': 'New report'})
        competing.update(run_report(s))

    out = run_report(s, before_write=publish_competing_run)
    assert out['stopped'].startswith(f"Report already exists for {s.data['date']}:")
    assert len(s.pages) == 2
    assert not effects(s, 'correct_page')
    assert s.pages[competing['pages']['report']]['body']


def test_overlapping_runs_publish_once_and_other_stops():
    s = Sandbox()
    competing = {}

    def publish_competing_run():
        s.data['lead_reports'].append({'lead': 'lead-gamma', 'text': 'New report'})
        competing.update(run_report(s))

    out = run_report(s, before_write=publish_competing_run)
    assert set(competing['pages']) == set(PAGE_KINDS)
    assert out['stopped'].startswith('Report already exists for')
    assert sorted(p['kind'] for p in s.pages.values()) == ['appendix', 'report']
    assert not effects(s, 'correct_page')


def test_open_privacy_finding_stores_nothing_and_reports_it():
    s = Sandbox()
    out = run_report(s, privacy_blocking=True)
    assert out == {'stopped': 'Report not created: an open privacy finding. Nothing was stored.'}
    assert not s.pages
    assert not effects(s, 'create_page', 'correct_page')
