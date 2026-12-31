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
    """Reports in memory, asked the way the script asks.

    `moment` is called before every read of the store. A list reads it many times: first
    for the ids that fit and then for the version of each, so its rows need not belong
    to one moment. After each listing of all reports, `chosen` holds the ids that it chose
    and `between` what the reports were at its end.
    """

    def __init__(self, reports=None):
        self.reports = Reports(reports or {})
        self.asked, self.change, self.moment, self.between = [], lambda path, body, answer: answer, lambda: None, []
        self.chosen = []

    def __call__(self, method, path, body):
        assert method == "POST"
        self.asked.append((path, body))
        return self.change(path, body, getattr(self, path.strip("/").replace("/", "_"))(body))

    def entities_query(self, body):
        assert body["include_snapshots"] is False and body["limit"] == reading.LARGEST
        self.moment()
        assert body["entity_type"] == "session_report"
        want = body.get("snapshot_filters", {})
        assert all(rule["op"] == "eq" for rule in want.values())
        found = [i for i, r in self.reports.items() if all(r.get(f) == rule["value"] for f, rule in want.items())]
        rows = []
        for i in sorted(found):
            self.moment()
            rows.append({"entity_id": i, "canonical_name": STORED, "entity_version": f"{i} {self.reports.writes.get(i)}"})
        if not want:
            self.chosen.append(found)
            self.between.append(dict(self.reports))
        return {"entities": rows, "total": len(found)}

    def get_entity_snapshot(self, body):
        self.moment()
        return {"entity_id": body["entity_id"], "canonical_name": STORED, "snapshot": self.reports.get(body["entity_id"], {})}


def _report(**fields):
    return {"title": STORED, "summary": STORED, "body": STORED, "reading_class": "required", "read_state": "unread",
            "reported_at": "2026-12-30T10:00:00+01:00", "strategic_priority": "p1", "visibility": "private", **fields}


def _records(neotoma):
    return [entry["record"] for entry in reading.required_reading(neotoma)]


def test_one_report_as_it_is_listed():
    neotoma = Neotoma({_id(1): _report()})
    assert reading.required_reading(neotoma) == [{
        "record": _id(1), "date": "2026-12-30T09:00:00.000000+00:00", "priority": "p1", "classified": True, "shareable": False}]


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
        if path == "/get_entity_snapshot":
            neotoma.reports[_id(1)] = _report(**change)
            neotoma.change = lambda path, body, answer: answer
        return answer

    neotoma.change = settle
    assert _records(neotoma) == [_id(2)]


@pytest.mark.parametrize("before", [{"read_state": "read"}, {"reading_class": "best_effort"}, None])
def test_a_report_that_becomes_unread_during_the_read_is_on_the_list(before):
    neotoma = Neotoma({_id(2): _report(), **({_id(1): _report(**before)} if before else {})})

    def reopen(path, body, answer):
        if path == "/get_entity_snapshot" and body["entity_id"] == _id(2):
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
        if path == "/get_entity_snapshot" and body["entity_id"] == _id(2):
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


LONGEST = 30


def test_whatever_changes_at_whatever_moment_only_a_report_that_is_gone_can_be_missing():
    """Every order of two changes of one report, at every two moments of the whole run. To add and to delete it are changes too.

    A report on the list was as it is shown at the end of the last listing but one. One that was to be read then and is not
    on the list was no longer there when the last listing chose its reports.
    """
    states = {"open": {}, "open, p0": {"strategic_priority": "p0"}, "open, shareable": {"visibility": "shareable"},
              "read": {"read_state": "read"}, "best effort": {"reading_class": "best_effort"}, "gone": None}
    lists, longest, missed, refused = set(), 0, 0, 0
    for start in states:
        for first, second in itertools.product(states, repeat=2):
            for early, late in itertools.combinations_with_replacement(range(LONGEST), 2):
                neotoma = Neotoma({_id(2): _report(), **({_id(1): _report(**states[start])} if start != "gone" else {})})
                moments = itertools.count()

                def change(neotoma=neotoma, moments=moments, plan=((early, first), (late, second))):
                    now = next(moments)
                    for when, state in plan:
                        if when == now and state == "gone":
                            neotoma.reports.pop(_id(1), None)
                        elif when == now:
                            neotoma.reports[_id(1)] = _report(**states[state])

                neotoma.moment = change
                try:
                    got = {entry["record"]: (entry["priority"], entry["shareable"]) for entry in reading.required_reading(neotoma)}
                except reading.ReadError:  # the one reason: it was listed, and it is gone when it is asked for
                    assert neotoma.asked[-1][1].get("entity_id") == _id(1) and _id(1) not in neotoma.reports
                    refused += 1
                    continue
                right = {i: (r["strategic_priority"], r["visibility"] == "shareable") for i, r in neotoma.between[-2].items()
                         if r["reading_class"] == "required" and r["read_state"] == "unread"}
                there = {i: shown for i, shown in right.items() if i in neotoma.chosen[-1]}
                assert got == there, (start, first, early, second, late)
                missed += there != right
                lists.add(tuple(sorted(got.items())))
                longest = max(longest, next(moments))
    assert longest <= LONGEST, "the changes reach past the end of the longest run"
    assert len(lists) == 4 and missed and refused


def test_a_report_that_is_added_and_deleted_between_the_two_listings_is_not_noticed():
    """The limit of this way to read, as the script states it: nothing is left of that report."""
    neotoma, asked = Neotoma({_id(1): _report()}), []

    def come_and_go(path, body, answer):
        asked.append(path)
        if len(asked) == 1:  # after the first listing chose its reports
            neotoma.reports[_id(2)] = _report(strategic_priority="p0")
        elif path == "/get_entity_snapshot":  # and before the second one does
            del neotoma.reports[_id(2)]
        return answer

    neotoma.change = come_and_go
    assert _records(neotoma) == [_id(1)] and len(asked) == 5 and _id(2) not in neotoma.reports


@pytest.mark.parametrize("listing", [1, 2])
def test_a_listing_whose_rows_belong_to_two_moments_does_not_count(listing):
    """The first report is written after its row was read, the second one before its row is read."""
    neotoma, listings = Neotoma({_id(1): _report(), _id(2): _report()}), itertools.count(1)

    def write_between_the_rows(path, body, answer):
        if path == "/entities/query" and "snapshot_filters" not in body and next(listings) == listing:
            neotoma.reports[_id(1)] = _report(strategic_priority="p0")
            neotoma.reports[_id(2)] = _report(visibility="shareable")
            answer["entities"][1]["entity_version"] = f"{_id(2)} {neotoma.reports.writes[_id(2)]}"
        return answer

    neotoma.change = write_between_the_rows
    got = [(entry["record"], entry["priority"], entry["shareable"]) for entry in reading.required_reading(neotoma)]
    assert got == [(_id(1), "p0", False), (_id(2), "p1", True)]
    assert next(listings) == listing + 3, "two listings more, which are equal"


def test_a_report_that_is_removed_between_two_listings_means_one_more_round():
    neotoma, listings = Neotoma({_id(1): _report(), _id(2): _report()}), itertools.count(1)

    def remove(path, body, answer):
        if path == "/get_entity_snapshot" and _id(1) in neotoma.reports and body["entity_id"] == _id(2):
            del neotoma.reports[_id(1)]
        if path == "/entities/query" and "snapshot_filters" not in body:
            next(listings)
        return answer

    neotoma.change = remove
    assert _records(neotoma) == [_id(2)] and next(listings) == 4


def test_reports_that_never_stop_changing_are_an_error():
    neotoma = Neotoma({_id(1): _report()})

    def another(path, body, answer):
        if path == "/get_entity_snapshot":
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
    """One damaged list."""
    def change(answer):
        return {
            "short": {**answer, "total": len(answer["entities"]) + 1}, "long": {**answer, "total": len(answer["entities"]) - 1},
            "no total": {"entities": answer["entities"]}, "no rows": {"total": 0}, "rows are null": {"entities": None, "total": 0},
            "an error": {**answer, "error": STORED}, "a list": [], "nothing": None,
            "a row is no object": {"entities": [STORED], "total": 1}, "total is true": {"entities": answer["entities"][:1], "total": True},
            "total is no whole number": {**answer, "total": float(len(answer["entities"]))},
        }[kind]
    return change


KINDS = ["short", "long", "no total", "no rows", "rows are null", "an error", "a list", "nothing", "a row is no object",
         "total is true", "total is no whole number"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("which", [0, 1, 2, 5])
def test_a_list_that_may_not_be_complete_is_an_error(which, kind):
    """All reports, the two kinds of settled ones, and all reports again after the two records were read."""
    neotoma = Neotoma({_id(1): _report(), _id(2): _report(reading_class="best_effort"), _id(3): _report(read_state="read"), _id(4): _report()})
    neotoma.change = lambda path, body, answer: _broken(kind)(answer) if len(neotoma.asked) == which + 1 else answer
    with pytest.raises(reading.ReadError) as error:
        reading.required_reading(neotoma)
    assert STORED not in str(error.value)
    assert neotoma.asked[which][0] == "/entities/query" and len(neotoma.asked) == which + 1, "nothing is asked after a damaged answer"


def _refused(monkeypatch, capsys, neotoma):
    monkeypatch.setattr(reading.required_reading, "__defaults__", (neotoma,))
    assert reading.main() == 1
    out, err = capsys.readouterr()
    assert out == "" and err and STORED not in err


@pytest.mark.parametrize("more, code", [(0, 0), (1, 1)])
def test_more_than_largest_reports_is_an_error(monkeypatch, capsys, more, code):
    """Also when the answer holds them all: more than were asked for is not the answer to this question."""
    neotoma = Neotoma({_id(n): _report(read_state="read") for n in range(3 + more)})
    monkeypatch.setattr(reading, "LARGEST", 3)
    if code:
        _refused(monkeypatch, capsys, neotoma)
    else:
        assert reading.required_reading(neotoma) == []


def test_twenty_thousand_and_one_reports_are_an_error(monkeypatch, capsys):
    rows = [{"entity_id": _id(n), "entity_version": "1", "canonical_name": STORED} for n in range(20001)]
    _refused(monkeypatch, capsys, lambda method, path, body: {"entities": rows, "total": len(rows)})


def test_snapshot_with_error_and_payload_is_rejected(monkeypatch, capsys):
    neotoma = Neotoma({_id(1): _report()})
    neotoma.change = lambda path, body, answer: {**answer, "error": STORED} if path == "/get_entity_snapshot" else answer
    _refused(monkeypatch, capsys, neotoma)


@pytest.mark.parametrize("ids", [[_id(1), _id(1)], [None], [STORED], ["ent_"], [_id(1) + "\n"], [["ent_1"]]])
def test_damaged_or_repeated_ids_are_an_error(ids):
    neotoma = Neotoma()
    neotoma.change = lambda path, body, answer: {"entities": [{"entity_id": i} for i in ids], "total": len(ids)}
    with pytest.raises(reading.ReadError, match="damaged or repeated ids") as error:
        reading.required_reading(neotoma)
    assert STORED not in str(error.value)


@pytest.mark.parametrize("version", [None, "", 7])
@pytest.mark.parametrize("which", range(4))
def test_a_report_without_a_version_is_an_error_in_each_list(monkeypatch, capsys, which, version):
    """All reports, the two lists of settled ones, and all reports again."""
    neotoma, lists = Neotoma({_id(1): _report(), _id(2): _report(reading_class="best_effort"), _id(3): _report(read_state="read")}), itertools.count()

    def change(path, body, answer):
        if "entities" in answer and next(lists) == which:
            assert answer["entities"], "there is a row to damage"
            del answer["entities"][-1]["entity_version"]
            if version is not None:
                answer["entities"][-1]["entity_version"] = version
        return answer

    neotoma.change = change
    monkeypatch.setattr(reading.required_reading, "__defaults__", (neotoma,))
    assert reading.main() == 1 and next(lists) == which + 1
    out, err = capsys.readouterr()
    assert out == "" and "without its version" in err and STORED not in err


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
    assert {path for path, _ in neotoma.asked} == {"/entities/query", "/get_entity_snapshot"}
