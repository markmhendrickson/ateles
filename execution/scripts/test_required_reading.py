"""The list of unread required reports: complete or an error, in order, and never a stored text."""

import itertools
import json

import pytest

from execution.scripts import required_reading as reading

STORED = "Private first line of a message"


def _id(n):
    return f"ent_{n:024x}"


class Reports(dict):
    """Counts the writes of each report, as Neotoma does for its versions."""

    def __init__(self, reports):
        super().__init__()
        self.writes = {}
        for i, report in reports.items():
            self[i] = report

    def __setitem__(self, i, report):
        super().__setitem__(i, report)
        self.writes[i] = self.writes.get(i, 0) + 1


class Neotoma:
    """Reports, pages and links in memory, asked the way the script asks.

    `moment` is called before every read of the store. A list reads it twice, first
    for the ids that fit and then for their versions, as Neotoma does.
    """

    def __init__(self, reports=None, pages=(), links=()):
        self.reports, self.pages, self.links = Reports(reports or {}), set(pages), list(links)
        self.asked, self.change, self.moment, self.last_listed = [], lambda path, body, answer: answer, lambda: None, None

    def __call__(self, method, path, body):
        assert method == "POST"
        self.asked.append((path, body))
        return self.change(path, body, getattr(self, path.strip("/").replace("/", "_"))(body))

    def entities_query(self, body):
        assert body["include_snapshots"] is False and body["limit"] == reading.LARGEST
        self.moment()
        if body["entity_type"] == "rendered_page":
            found = self.pages
        else:
            assert body["entity_type"] == "session_report"
            want = body.get("snapshot_filters", {})
            assert all(rule["op"] == "eq" for rule in want.values())
            found = [i for i, r in self.reports.items() if all(r.get(f) == rule["value"] for f, rule in want.items())]
        self.moment()
        if body["entity_type"] == "session_report" and not want:
            self.last_listed = {i: self.reports[i] for i in found}
        return {"entities": [{"entity_id": i, "canonical_name": STORED, "entity_version": f"{i} {self.reports.writes.get(i)}"}
                             for i in sorted(found)], "total": len(found)}

    def get_entity_snapshot(self, body):
        self.moment()
        return {"entity_id": body["entity_id"], "canonical_name": STORED, "snapshot": self.reports[body["entity_id"]]}

    def list_relationships(self, body):
        assert body["relationship_type"] == "REFERS_TO"
        self.moment()
        found = [{"target_entity_id": t} for s, t in self.links if s == body["source_entity_id"]]
        return {"relationships": found, "total": len(found)}


def _report(**fields):
    return {"title": STORED, "summary": STORED, "body": STORED, "reading_class": "required", "read_state": "unread",
            "reported_at": "2026-12-30T10:00:00+01:00", "strategic_priority": "p1", "visibility": "private", **fields}


def _records(neotoma):
    return [entry["record"] for entry in reading.required_reading(neotoma)]


def test_one_report_as_it_is_listed():
    neotoma = Neotoma({_id(1): _report()}, pages=[_id(8), _id(9)], links=[(_id(1), _id(9)), (_id(1), _id(5)), (_id(2), _id(8))])
    assert reading.required_reading(neotoma) == [{
        "record": _id(1), "date": "2026-12-30T09:00:00.000000+00:00", "priority": "p1", "classified": True,
        "pages": [_id(9)], "shareable": False}]


def test_a_report_without_a_page_says_so():
    ((entry),) = reading.required_reading(Neotoma({_id(1): _report()}, pages=[_id(9)], links=[(_id(1), _id(5))]))
    assert entry["pages"] == []


@pytest.mark.parametrize("fields, listed, classified", [
    ({}, True, True),
    ({"read_state": "read"}, False, None),
    ({"read_state": None}, True, True),
    ({"read_state": "Read"}, True, True),
    ({"reading_class": "best_effort"}, False, None),
    ({"reading_class": "best_effort", "read_state": "odd"}, False, None),
    ({"reading_class": None}, True, False),
    ({"reading_class": None, "read_state": "read"}, True, False),
    ({"reading_class": "Required"}, True, False),
])
def test_only_a_settled_report_is_left_out(fields, listed, classified):
    entries = reading.required_reading(Neotoma({_id(1): _report(**fields)}))
    assert [entry["classified"] for entry in entries] == ([classified] if listed else [])


def test_a_field_that_is_not_there_counts_as_unread_and_not_classified():
    report = _report()
    del report["read_state"]
    del report["reading_class"]
    ((entry),) = reading.required_reading(Neotoma({_id(1): report}))
    assert entry["classified"] is False


@pytest.mark.parametrize("change", [{"read_state": "read"}, {"reading_class": "best_effort"}])
def test_a_report_settled_during_the_read_is_left_out(change):
    neotoma = Neotoma({_id(1): _report(), _id(2): _report()})

    def settle(path, body, answer):
        if path == "/list_relationships":
            neotoma.reports[_id(1)] = _report(**change)
        return answer

    neotoma.change = settle
    assert _records(neotoma) == [_id(2)]


@pytest.mark.parametrize("before", [{"read_state": "read"}, {"reading_class": "best_effort"}, None])
def test_a_report_that_becomes_unread_during_the_read_is_on_the_list(before):
    neotoma = Neotoma({_id(2): _report(), **({_id(1): _report(**before)} if before else {})})

    def reopen(path, body, answer):
        if path == "/list_relationships" and body["source_entity_id"] == _id(2):
            neotoma.reports[_id(1)] = _report()
        return answer

    neotoma.change = reopen
    assert _records(neotoma) == [_id(1), _id(2)]


@pytest.mark.parametrize("before, after, shown", [
    ({"strategic_priority": "p3"}, {"strategic_priority": "p0"}, ("priority", "p0")),
    ({"visibility": "shareable"}, {"visibility": "private"}, ("shareable", False)),
    ({"reading_class": None}, {}, ("classified", True)),
    ({}, {"reported_at": "2026-12-31T00:00:00Z"}, ("date", "2026-12-31T00:00:00.000000+00:00")),
])
def test_a_field_that_changes_during_the_read_is_shown_as_it_is_at_the_end(before, after, shown):
    neotoma = Neotoma({_id(1): _report(**before), _id(2): _report()})

    def change(path, body, answer):
        if path == "/list_relationships" and body["source_entity_id"] == _id(2):
            neotoma.reports[_id(1)] = _report(**after)
            neotoma.change = lambda path, body, answer: answer
        return answer

    neotoma.change = change
    (entry,) = [entry for entry in reading.required_reading(neotoma) if entry["record"] == _id(1)]
    assert entry[shown[0]] == shown[1]


def test_a_report_reclassified_during_open_scan_is_not_lost():
    """Settled when the two questions for the settled ones are asked, and open again right after them."""
    neotoma = Neotoma({_id(1): _report()})

    def flip(path, body, answer):
        asked = body.get("snapshot_filters", {})
        if path == "/entities/query" and body["entity_type"] == "session_report" and not asked:
            neotoma.reports[_id(1)] = _report(reading_class="best_effort")
        elif asked.get("reading_class", {}).get("value") == "required":
            neotoma.reports[_id(1)] = _report()
            neotoma.change = lambda path, body, answer: answer
        return answer

    neotoma.change = flip
    assert _records(neotoma) == [_id(1)]


def test_whatever_changes_at_whatever_moment_the_list_fits_the_last_listing():
    """Every order of two changes of one report, at every two moments of the whole run."""
    states = {"open": {}, "open, p0": {"strategic_priority": "p0"}, "open, shareable": {"visibility": "shareable"},
              "read": {"read_state": "read"}, "best effort": {"reading_class": "best_effort"}}
    lists, longest = set(), 0
    for start in (None, *states):
        for first, second in itertools.product(states, repeat=2):
            for early, late in itertools.combinations_with_replacement(range(26), 2):
                neotoma = Neotoma({_id(2): _report(), **({_id(1): _report(**states[start])} if start else {})})
                moments = itertools.count()

                def change(neotoma=neotoma, moments=moments, plan=((early, first), (late, second))):
                    now = next(moments)
                    for when, state in plan:
                        if when == now:
                            neotoma.reports[_id(1)] = _report(**states[state])

                neotoma.moment = change
                got = {entry["record"]: (entry["priority"], entry["shareable"]) for entry in reading.required_reading(neotoma)}
                right = {i: (r["strategic_priority"], r["visibility"] == "shareable") for i, r in neotoma.last_listed.items()
                         if r["reading_class"] == "required" and r["read_state"] == "unread"}
                assert got == right, (start, first, early, second, late)
                lists.add(tuple(sorted(got.items())))
                longest = max(longest, next(moments))
    assert longest <= 26, "the changes reach past the end of the longest run"
    assert len(lists) == 4


def test_reports_that_never_stop_changing_are_an_error():
    neotoma = Neotoma({_id(1): _report()})

    def another(path, body, answer):
        if path == "/list_relationships":
            neotoma.reports[_id(len(neotoma.reports) + 1)] = _report()
        return answer

    neotoma.change = another
    with pytest.raises(reading.ReadError, match="kept changing"):
        reading.required_reading(neotoma)


def test_each_report_is_read_once():
    neotoma = Neotoma({_id(1): _report(), _id(2): _report()})
    reading.required_reading(neotoma)
    assert sorted(body["entity_id"] for path, body in neotoma.asked if path == "/get_entity_snapshot") == [_id(1), _id(2)]


def test_the_order_is_priority_and_then_the_oldest():
    neotoma = Neotoma({
        _id(1): _report(strategic_priority=None, reported_at="2026-01-01T00:00:00Z"),
        _id(2): _report(strategic_priority="p3"),
        _id(3): _report(strategic_priority="p0", reported_at="2026-12-31T01:00:00+02:00"),  # 23:00 on the 30th
        _id(4): _report(strategic_priority="p0", reported_at="2026-12-30T23:30:00+00:00"),
        _id(5): _report(strategic_priority="p0", reported_at="yesterday"),
        _id(6): _report(strategic_priority="urgent", reported_at="2025-01-01T00:00:00Z"),
        _id(8): _report(strategic_priority="p2"),
        _id(7): _report(strategic_priority="p2"),
    })
    assert _records(neotoma) == [_id(n) for n in (5, 3, 4, 7, 8, 2, 6, 1)]


def test_within_a_minute_the_oldest_is_first_too():
    times = {3: "2026-12-30T10:00:01Z", 2: "2026-12-30T10:00:01.000500Z", 4: "2026-12-30T10:00:00.900Z", 1: "2026-12-30T12:00:30+01:00"}
    neotoma = Neotoma({_id(n): _report(reported_at=time) for n, time in times.items()})
    assert _records(neotoma) == [_id(n) for n in (4, 3, 2, 1)]


@pytest.mark.parametrize("field, value, shown", [
    ("reported_at", STORED, ("date", None)), ("reported_at", "2026-12-30", ("date", None)),
    ("reported_at", "2026-12-30T10:00:00", ("date", None)), ("reported_at", "0001-01-01T00:00:00+14:00", ("date", None)),
    ("reported_at", 5, ("date", None)), ("strategic_priority", STORED, ("priority", None)),
    ("strategic_priority", ["p0"], ("priority", None)), ("visibility", "Shareable", ("shareable", False)),
    ("visibility", None, ("shareable", False)), ("visibility", "shareable", ("shareable", True)),
])
def test_a_stored_value_is_shown_only_in_a_known_form(field, value, shown):
    ((entry),) = reading.required_reading(Neotoma({_id(1): _report(**{field: value})}))
    assert entry[shown[0]] is shown[1]


def _broken(kind):
    """One damaged answer for a path, whatever it is asked."""
    def change(answer, rows):
        return {
            "short": {**answer, "total": len(answer[rows]) + 1}, "long": {**answer, "total": len(answer[rows]) - 1},
            "no total": {rows: answer[rows]}, "no rows": {"total": 0}, "rows are null": {rows: None, "total": 0},
            "an error": {**answer, "error": STORED}, "a list": [], "nothing": None,
            "a row is no object": {rows: [STORED], "total": 1}, "total is true": {rows: answer[rows][:1], "total": True},
            "total is no whole number": {**answer, "total": float(len(answer[rows]))},
        }[kind]
    return change


KINDS = ["short", "long", "no total", "no rows", "rows are null", "an error", "a list", "nothing", "a row is no object",
         "total is true", "total is no whole number"]
QUERIES = [("rendered_page", 0), ("session_report", 1), ("session_report", 2), ("session_report", 3), ("session_report", 6)]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("which", [*(n for _, n in QUERIES), "links"])
def test_a_list_that_may_not_be_complete_is_an_error(which, kind):
    neotoma = Neotoma({_id(1): _report(), _id(2): _report(reading_class="best_effort"), _id(3): _report(read_state="read")},
                      pages=[_id(9)], links=[(_id(1), _id(9))])

    def change(path, body, answer):
        if which == "links":
            return _broken(kind)(answer, "relationships") if path == "/list_relationships" else answer
        return _broken(kind)(answer, "entities") if len(neotoma.asked) == which + 1 else answer

    neotoma.change = change
    with pytest.raises(reading.ReadError) as error:
        reading.required_reading(neotoma)
    assert STORED not in str(error.value)
    assert which == "links" or len(neotoma.asked) == which + 1, "nothing is asked after a damaged answer"


@pytest.mark.parametrize("ids", [[_id(1), _id(1)], [None], [STORED], ["ent_"], [_id(1) + "\n"], [["ent_1"]]])
def test_damaged_or_repeated_ids_are_an_error(ids):
    neotoma = Neotoma()
    neotoma.change = lambda path, body, answer: {"entities": [{"entity_id": i} for i in ids], "total": len(ids)}
    with pytest.raises(reading.ReadError, match="damaged or repeated ids") as error:
        reading.required_reading(neotoma)
    assert STORED not in str(error.value)


@pytest.mark.parametrize("version", [None, "", 7])
def test_a_report_without_a_version_is_an_error(version):
    neotoma = Neotoma({_id(1): _report()})

    def change(path, body, answer):
        return {**answer, "entities": [{**row, "entity_version": version} for row in answer["entities"]]} if "entities" in answer else answer

    neotoma.change = change
    with pytest.raises(reading.ReadError, match="without its version"):
        reading.required_reading(neotoma)


@pytest.mark.parametrize("answer", [None, [], {}, {"snapshot": _report()}, {"entity_id": _id(2), "snapshot": _report()},
                                    {"entity_id": _id(1)}, {"entity_id": _id(1), "snapshot": {}}, {"entity_id": _id(1), "snapshot": STORED}])
def test_a_record_that_does_not_come_back_is_an_error(answer):
    neotoma = Neotoma({_id(1): _report()})
    neotoma.change = lambda path, body, given: answer if path == "/get_entity_snapshot" else given
    with pytest.raises(reading.ReadError, match=_id(1)) as error:
        reading.required_reading(neotoma)
    assert STORED not in str(error.value)


def test_the_command_prints_the_count_and_no_stored_text(monkeypatch, capsys):
    neotoma = Neotoma({_id(1): _report(), _id(2): _report(reading_class=STORED, read_state=STORED, strategic_priority=STORED,
                                                          reported_at=STORED, visibility=STORED)})
    monkeypatch.setattr(reading.required_reading, "__defaults__", (neotoma,))
    assert reading.main() == 0
    out, err = capsys.readouterr()
    shown = json.loads(out)
    assert shown["count"] == 2 == len(shown["reports"]) and err == "" and STORED not in out


def test_nothing_to_read_is_a_count_of_zero(monkeypatch, capsys):
    monkeypatch.setattr(reading.required_reading, "__defaults__", (Neotoma(),))
    assert reading.main() == 0
    assert json.loads(capsys.readouterr().out) == {"count": 0, "reports": []}


@pytest.mark.parametrize("error, told", [(reading.ReadError("the list is short"), "the list is short"),
                                         (RuntimeError(STORED), "RuntimeError"), (OSError(STORED), "OSError")])
def test_a_failed_read_ends_with_an_error_and_no_list(monkeypatch, capsys, error, told):
    def fail(*_args):
        raise error

    monkeypatch.setattr(reading.required_reading, "__defaults__", (fail,))
    assert reading.main() == 1
    out, err = capsys.readouterr()
    assert out == "" and told in err and STORED not in err


def test_it_only_reads():
    neotoma = Neotoma({_id(1): _report()})
    reading.required_reading(neotoma)
    assert {path for path, _ in neotoma.asked} == {"/entities/query", "/get_entity_snapshot", "/list_relationships"}
