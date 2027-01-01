"""The pages of each report: all of them or an error, and never a stored text."""

import json

import pytest

from execution.scripts import report_pages as pages

STORED = "Private first line of a message"


def _id(n):
    return f"ent_{n:024x}"


def _entry(n):
    return {"record": _id(n), "date": None, "priority": "p1", "classified": True, "shareable": False}


def _link(source, target, **fields):
    return {"source_entity_id": source, "target_entity_id": target, "relationship_type": "REFERS_TO", "snapshot": {"note": STORED}, **fields}


class Neotoma:
    """Pages and links in memory. `damage` replaces the answer of one path, or raises it at the n-th request."""

    def __init__(self, page_ids=(), links=()):
        self.page_ids, self.links, self.damage, self.asked = page_ids, links, {}, []

    def __call__(self, method, path, body):
        assert method == "POST"
        self.asked.append(path)
        if path in self.damage:
            return self.damage[path]
        if len(self.asked) == self.damage.get("request"):
            raise self.damage["error"]
        if path == "/entities/query":
            assert body["entity_type"] == "rendered_page" and "snapshot_filters" not in body
            return {"entities": [{"entity_id": i, "canonical_name": STORED, "entity_version": f"{i} 1"} for i in self.page_ids], "total": len(self.page_ids)}
        assert path == "/list_relationships" and body["relationship_type"] == "REFERS_TO" and body["limit"] == 1000
        rows = [_link(source, target) for source, target in self.links if source == body["source_entity_id"]]
        return {"relationships": rows, "total": len(rows)}


def test_each_report_names_its_own_pages_in_order_and_nothing_else_it_refers_to():
    neotoma = Neotoma([_id(n) for n in range(20, 5, -1)], [(_id(3), _id(7)), (_id(1), _id(5)), *((_id(1), _id(n)) for n in range(20, 7, -1))])
    assert pages.with_pages([_entry(2), _entry(1), _entry(3)], neotoma) == [
        {**_entry(2), "pages": []}, {**_entry(1), "pages": [_id(n) for n in range(8, 21)]}, {**_entry(3), "pages": [_id(7)]}]
    assert neotoma.asked == ["/entities/query"] + ["/list_relationships"] * 3


def test_without_a_report_nothing_is_asked():
    neotoma = Neotoma([_id(9)])
    assert pages.with_pages([], neotoma) == [] and neotoma.asked == []


GOOD = _link(_id(1), _id(9))
DAMAGED = [{}, {**GOOD, "target_entity_id": None}, {**GOOD, "target_entity_id": STORED}, {**GOOD, "target_entity_id": _id(9) + "\n"}, {**GOOD, "target_entity_id": [_id(9)]},
           {**GOOD, "source_entity_id": _id(2)}, {**GOOD, "relationship_type": "PART_OF"}, *({k: v for k, v in GOOD.items() if k != name} for name in ("source_entity_id", "target_entity_id", "relationship_type"))]


@pytest.mark.parametrize("path, answer, told", [
    *(("/list_relationships", {"relationships": rows, "total": len(rows)}, f"damaged link of the record {_id(1)}") for row in DAMAGED for rows in ([row], [GOOD, row])),
    *(("/list_relationships", {"relationships": rows, "total": len(rows)}, f"damaged link of the record {_id(1)}") for rows in (
        [GOOD, GOOD], [GOOD, _link(_id(1), _id(8)), {**GOOD, "relationship_key": "another"}])),
    *(("/list_relationships", answer, "complete list of relationships") for answer in (
        {}, None, [], {"relationships": [GOOD], "total": 2}, {"relationships": [GOOD], "total": True}, {"relationships": None, "total": 0}, {"relationships": [STORED], "total": 1},
        {"relationships": [], "total": 0, "error": STORED})),
    ("/entities/query", {"entities": [], "total": 1}, "complete list of entities"), ("/entities/query", {"entities": [{}], "total": 1}, "damaged or repeated ids"),
])
def test_a_damaged_answer_is_an_error_and_no_list(monkeypatch, capsys, path, answer, told):
    neotoma = Neotoma([_id(9)], [(_id(1), _id(9))])
    neotoma.damage = {path: answer}
    with pytest.raises(pages.ReadError, match=told):
        pages.with_pages([_entry(1)], neotoma)
    monkeypatch.setattr(pages, "required_reading", lambda: [_entry(1)])
    monkeypatch.setattr(pages.with_pages, "__defaults__", (neotoma,))
    assert pages.main() == 1
    out, err = capsys.readouterr()
    assert out == "" and told in err and STORED not in err


@pytest.mark.parametrize("error, told", [(pages.ReadError("the list is short"), "the list is short"), (RuntimeError(STORED), "RuntimeError"), (OSError(STORED), "OSError")])
def test_a_failed_read_ends_with_an_error_and_no_list(monkeypatch, capsys, error, told):
    def fail():
        raise error

    monkeypatch.setattr(pages, "required_reading", fail)
    assert pages.main() == 1
    out, err = capsys.readouterr()
    assert out == "" and told in err and STORED not in err


@pytest.fixture
def command(monkeypatch, capsys):
    """Runs the command for two reports on this Neotoma. Gives its exit code, output and error."""
    def run(neotoma):
        monkeypatch.setattr(pages, "required_reading", lambda: [_entry(1), _entry(2)])
        monkeypatch.setattr(pages.with_pages, "__defaults__", (neotoma,))
        return pages.main(), *capsys.readouterr()
    return run


@pytest.mark.parametrize("nth, path", [(1, "/entities/query"), (2, "/list_relationships"), (3, "/list_relationships")])
@pytest.mark.parametrize("error", [OSError(STORED), TimeoutError(STORED), ValueError(STORED)], ids=lambda error: type(error).__name__)
def test_a_request_that_fails_ends_with_an_error_and_no_list(command, nth, path, error):
    """At the pages, at the links of the first report, and at those of the second, when one report is complete already."""
    neotoma = Neotoma([_id(9)], [(_id(1), _id(9)), (_id(2), _id(9))])
    neotoma.damage = {"request": nth, "error": error}
    assert command(neotoma) == (1, "", f"Required reading could not be listed: {type(error).__name__}\n")
    assert len(neotoma.asked) == nth and neotoma.asked[-1] == path


@pytest.mark.parametrize("more", [0, 1])
def test_a_report_with_more_links_than_one_answer_holds_is_an_error(command, more):
    links = [_link(_id(1), _id(n)) for n in range(1000, 2000)]
    neotoma = Neotoma([_id(1000), _id(1999)])
    answer = {"relationships": links, "total": 1000 + more}
    neotoma.damage = {"/list_relationships": answer}
    if more:
        code, out, err = command(neotoma)
        assert (code, out) == (1, "") and "complete list of relationships" in err and STORED not in err
    else:
        assert pages.with_pages([_entry(1)], neotoma) == [{**_entry(1), "pages": [_id(1000), _id(1999)]}]


def test_the_command_prints_the_count_and_no_stored_text(monkeypatch, capsys):
    monkeypatch.setattr(pages, "required_reading", lambda: [_entry(1), _entry(2)])
    monkeypatch.setattr(pages.with_pages, "__defaults__", (Neotoma([_id(9)], [(_id(1), _id(9))]),))
    assert pages.main() == 0
    out, err = capsys.readouterr()
    shown = json.loads(out)
    assert shown == {"count": 2, "reports": [{**_entry(1), "pages": [_id(9)]}, {**_entry(2), "pages": []}]} and err == "" and STORED not in out
