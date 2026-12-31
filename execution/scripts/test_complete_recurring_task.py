"""Closing a recurring task creates the next one first. A small Neotoma in memory stands in for the real one."""
from datetime import date

import pytest

from execution.scripts import complete_recurring_task as command
from lib.capabilities.neotoma_http import NeotomaRequestError
from lib.daemon_runtime.task_lifecycle import is_terminal
from lib.recurrence import RecurrenceError

TASK, PLAN = "ent_" + "a" * 24, "ent_" + "b" * 24
CLOSED = date(2027, 1, 9)


class Store:
    """Keeps tasks and links. `fail_at` makes the n-th request fail, before or after its effect."""

    def __init__(self, **fields):
        self.tasks = {TASK: {"title": "Water the plants", "description": "All of them", "status": "pending", "recurrence": "weekly",
                             "due_date": "2027-01-08", "notes": "private note", "priority": "high", "assigned_to": "garden session", "project_id": "p1", **fields}}
        self.links = [("PART_OF", TASK, PLAN)]
        self.calls, self.keys, self.dropped, self.not_closed, self.answers = [], {}, set(), set(), {}
        self.fail_at, self.after, self.lowest = None, False, 1

    def live(self):
        return [key for key, fields in self.tasks.items() if not is_terminal(fields["status"])]

    def followers(self, task=TASK):
        return [source for kind, source, target in self.links if (kind, target) == ("FOLLOWS", task)]

    def request(self, method, path, body=None):
        self.calls.append((path, body))
        failing = len(self.calls) == self.fail_at
        if failing and not self.after:
            raise NeotomaRequestError(503, "private text")
        answer = self.answers[path] if path in self.answers else self.act(method, path, body)
        self.lowest = min(self.lowest, len(self.live()))
        if failing:
            raise TimeoutError
        return answer

    def act(self, method, path, body):
        if method == "GET":
            key = path.removeprefix("/entities/")
            return {"entity_id": key, "entity_type": "task", "snapshot": dict(self.tasks[key])}
        if path == "/list_relationships":
            rows = [{"relationship_type": kind, "source_entity_id": source, "target_entity_id": target} for kind, source, target in self.links
                    if kind == body["relationship_type"] and body.get("source_entity_id", source) == source and body.get("target_entity_id", target) == target]
            return {"relationships": rows, "total": len(rows)}
        if path == "/create_relationship":
            if body["relationship_type"] not in self.dropped:
                self.links.append((body["relationship_type"], body["source_entity_id"], body["target_entity_id"]))
            return {"success": True}
        if path == "/entities/query":
            rows = [{"entity_id": key, "snapshot": fields} for key, fields in self.tasks.items()
                    if all(fields.get(name) == rule["value"] for name, rule in body["snapshot_filters"].items())]
            return {"entities": rows, "total": len(rows)}
        assert body["idempotency_key"] not in self.keys, "a key was used twice"
        self.keys[body["idempotency_key"]] = True
        if path == "/store":
            key = f"ent_{len(self.tasks):024x}"
            self.tasks[key] = {name: value for name, value in body["entities"][0].items() if name != "entity_type" and name not in self.dropped}
            return {"structured": {"entities": [{"entity_id": key}]}}
        assert path == "/correct"
        if body["field"] not in self.not_closed:
            self.tasks[body["entity_id"]][body["field"]] = body["value"]
        return {"success": True}

    def writes(self):
        return [path for path, _ in self.calls if path in ("/store", "/correct", "/create_relationship")]


def run(store, **options):
    said = []
    options = {"apply": True, "closed": CLOSED, **options}
    return command.complete(TASK, request=store.request, say=said.append, **options), "\n".join(said)


def test_the_next_task_is_created_linked_and_read_back_before_this_one_is_closed():
    store = Store()
    new, said = run(store)
    assert store.tasks[new] == {"title": "Water the plants", "description": "All of them", "recurrence": "weekly", "priority": "high", "assigned_to": "garden session",
                                "status": "pending", "due_date": "2027-01-15"}
    assert store.tasks[TASK]["status"] == "done" and store.tasks[TASK]["completed_date"] == "2027-01-09" and store.tasks[TASK]["due_date"] == "2027-01-08"
    assert ("FOLLOWS", new, TASK) in store.links and ("PART_OF", new, PLAN) in store.links
    assert store.writes() == ["/store", "/create_relationship", "/create_relationship", "/correct", "/correct"]
    assert [body["field"] for path, body in store.calls if path == "/correct"] == ["completed_date", "status"]
    paths = [path for path, _ in store.calls]
    assert f"/entities/{new}" in paths[paths.index("/store"):paths.index("/correct")]
    assert store.lowest == 1 and store.live() == [new]
    assert "Water" not in said and "private" not in said


def test_without_apply_nothing_is_written():
    store = Store()
    new, said = run(store, apply=False)
    assert new is None and store.writes() == [] and "due 2027-01-15" in said and "Nothing was written" in said


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("fail_at", range(1, 19))
def test_a_run_that_stops_anywhere_can_be_run_again(fail_at, after):
    store = Store()
    store.fail_at, store.after = fail_at, after
    with pytest.raises((NeotomaRequestError, TimeoutError)):
        run(store)
    assert store.lowest == 1
    store.fail_at = None
    if TASK in store.live():
        run(store)
    assert len(store.tasks) == 2 and store.lowest == 1
    assert store.live() == store.followers() and len(store.live()) == 1
    assert store.links.count(("PART_OF", store.live()[0], PLAN)) == 1


def test_the_run_has_as_many_requests_as_the_test_above_stops_at():
    store = Store()
    run(store)
    assert len(store.calls) == 18


def test_an_occurrence_that_did_not_happen_still_creates_the_next_one():
    store = Store()
    new, _ = run(store, done=False)
    assert store.tasks[TASK]["status"] == "declined" and store.live() == [new]


def test_an_ended_rule_closes_the_task_and_creates_nothing():
    store = Store(recurrence="weekly until 2027-01-10")
    new, said = run(store)
    assert new is None and store.live() == [] and store.writes() == ["/correct", "/correct"] and "has ended" in said


def test_a_late_task_leaves_the_missed_date_owed():
    store = Store()
    new, _ = run(store, closed=date(2027, 3, 1))
    assert store.tasks[new]["due_date"] == "2027-01-15"
    store = Store(recurrence="weekly skip missed")
    new, _ = run(store, closed=date(2027, 3, 1))
    assert store.tasks[new]["due_date"] == "2027-03-05"


@pytest.mark.parametrize("fields, reason", [
    ({"status": "done"}, "already closed"), ({"status": "completed"}, "already closed"), ({"status": "cancelled"}, "already closed"), ({"status": None}, "no status"),
    ({"status": "awaiting_approval"}, "waits for an approval"), ({"title": " "}, "no title"), ({"title": None}, "no title"),
    ({"due_date": None}, "due date"), ({"due_date": "2027-02-30"}, "due date"), ({"due_date": "Friday"}, "due date"), ({"due_date": 20270108}, "due date"),
    *(({"due_date": bad}, "due date") for bad in (
        "", "2027-01-08garbage", "2027-01-08Tgarbage", "2027-01-08T00:00:00.000Z", "2027-01-08 ", "20270108", "2027-W01-5", ["2027-01-08"])),
    ({"recurrence": None}, "recurrence rule"), ({"recurrence": "each visit"}, "recurrence rule"),
    *(({field: "x"}, "payment task") for field in ("payment_method", "payment_event_id", "beneficiary_entity_id", "beneficiary_name", "beneficiary_kind")),
    ({"payment_approved": True}, "payment task"), ({"amount_eur_override": 5}, "payment task"),
])
def test_a_task_that_is_not_certain_is_refused_before_any_write(fields, reason):
    store = Store(**fields)
    with pytest.raises((command.Refused, RecurrenceError), match=reason):
        run(store)
    assert store.writes() == []


@pytest.mark.parametrize("fields", [
    {"assigned_to": "cicada"}, {"assigned_to": None}, {"assigned_to": "unassigned"}, {"assigned_to": None, "tags": ["engineering"]},
    {"assigned_to": None, "tags": "garden session"}, {"assigned_to": "cicada", "owner": "garden session"},
])
def test_a_task_that_the_dispatcher_would_start_is_refused(fields):
    store = Store(**fields)
    with pytest.raises(command.Refused, match="no person and no session"):
        run(store)
    assert store.writes() == []


@pytest.mark.parametrize("fields", [{"assigned_to": "operator"}, {"assigned_to": None, "owner": "garden session"}, {"assigned_to": "garden session", "tags": ["engineering"]}])
def test_the_next_task_stays_with_the_same_person_or_session(fields):
    store = Store(**fields)
    new, _ = run(store)
    assert {key: store.tasks[new][key] for key in fields if fields[key]} == {key: value for key, value in fields.items() if value}


@pytest.mark.parametrize("stored, same", [
    ("2027-01-09", True), ("2027-01-09T10:00:00+01:00", True), ("2027-01-09garbage", False), ("2027-01-09Tgarbage", False),
    ("2027-01-10", False), ("", False), (None, False), (20270109, False),
])
def test_a_stored_closing_day_is_read_as_a_whole(stored, same):
    assert command.is_on(stored, "2027-01-09") is same


@pytest.mark.parametrize("fields, reason", [
    ({"recurrence": "monthly"}, "not the next task"), ({"status": "completed"}, "not the next task"), ({}, None),
])
def test_a_task_with_the_same_title_and_date_is_taken_only_if_it_is_the_next_one(fields, reason):
    store = Store()
    other = "ent_" + "c" * 24
    store.tasks[other] = {**store.tasks[TASK], "due_date": "2027-01-15", **fields}
    store.links.append(("PART_OF", other, "ent_" + "d" * 24))
    if reason:
        with pytest.raises(command.Refused, match=reason):
            run(store)
        assert store.writes() == []
    else:
        assert run(store)[0] == other and "/store" not in store.writes() and store.followers() == [other]
        assert ("PART_OF", other, PLAN) in store.links


def test_another_task_due_on_the_same_day_does_not_matter():
    store = Store()
    store.tasks[PLAN] = {**store.tasks[TASK], "title": "Something else", "due_date": "2027-01-15"}
    assert run(store)[0] not in (None, PLAN) and store.tasks[TASK]["status"] == "done"


def test_two_next_tasks_are_refused():
    store = Store()
    store.links += [("FOLLOWS", "ent_" + "c" * 24, TASK), ("FOLLOWS", "ent_" + "d" * 24, TASK)]
    with pytest.raises(command.Refused, match="more than one"):
        run(store)
    assert store.writes() == []


@pytest.mark.parametrize("dropped, reason", [
    ("recurrence", "differs in: recurrence"), ("due_date", "differs in: due_date"), ("FOLLOWS", "FOLLOWS link"), ("PART_OF", "PART_OF link"),
])
def test_a_write_that_did_not_land_leaves_this_task_open(dropped, reason):
    store = Store()
    store.dropped = {dropped}
    with pytest.raises(command.Refused, match=reason):
        run(store)
    assert TASK in store.live() and "/correct" not in store.writes()


@pytest.mark.parametrize("field", ["status", "completed_date"])
def test_a_close_that_did_not_land_is_not_reported_as_done(field):
    store = Store()
    store.not_closed = {field}
    said = []
    with pytest.raises(command.Refused, match=f"{field} was not read back"):
        command.complete(TASK, closed=CLOSED, apply=True, request=store.request, say=said.append)
    assert TASK in store.live() and not any(line.startswith("Closed") for line in said)


FULL = {"assigned_to": "garden session", "title": "Water the plants", "status": "pending", "recurrence": "weekly", "due_date": "2027-01-08"}
ITSELF = {"entity_id": TASK, "snapshot": FULL}


@pytest.mark.parametrize("path, answer, reason", [
    *(("/list_relationships", answer, "not listed in full") for answer in (
        {}, {"relationships": []}, {"relationships": [], "total": 3}, {"relationships": [], "total": False}, {"relationships": None, "total": 0})),
    *(("/entities/query", answer, "search for an existing next task") for answer in (
        {}, {"entities": []}, {"entities": [], "total": 1}, {"entities": [], "total": None}, {"entities": [], "total": False}, {"entities": None, "total": 0})),
    ("/entities/query", {"entities": [ITSELF], "total": 1}, "not the next task"), ("/entities/query", {"entities": [{"entity_id": PLAN}], "total": 1}, "not the next task"),
    *(("/store", answer, "a task of its own") for answer in (
        {}, {"entities": []}, {"entities": [{}]}, {"entities": [{"entity_id": TASK}]}, {"entities": [{"entity_id": "new"}]}, {"entities": [{"entity_id": PLAN}] * 2})),
    *((f"/entities/{TASK}", answer, "not read back as a task") for answer in (
        {}, {"entity_id": TASK, "entity_type": "task", "snapshot": {}}, {"entity_id": TASK, "entity_type": "task"},
        {"entity_id": TASK, "entity_type": "note", "snapshot": FULL}, {"entity_id": PLAN, "entity_type": "task", "snapshot": FULL})),
])
def test_an_answer_that_is_not_complete_leaves_this_task_open(path, answer, reason):
    store = Store()
    store.answers[path] = answer
    with pytest.raises(command.Refused, match=reason):
        run(store)
    assert store.tasks[TASK]["status"] == "pending" and "/correct" not in store.writes()


def test_empty_payment_fields_do_not_make_a_payment_task():
    store = Store(payment_approved=False, payment_method="", beneficiary_name=None)
    new, _ = run(store)
    assert store.live() == [new] and not set(command.PAYMENT) & set(store.tasks[new])


@pytest.mark.parametrize("bad", ["", "ent_1", TASK + "/../x", TASK.upper()])
def test_something_that_is_no_id_is_refused_without_a_request(bad):
    store = Store()
    with pytest.raises(command.Refused, match="not the id"):
        command.complete(bad, closed=CLOSED, request=store.request)
    assert store.calls == []


@pytest.mark.parametrize("error, words", [
    (command.Refused("the reason"), "Refused: the reason"), (RecurrenceError("the rule"), "Refused: the rule"), (NeotomaRequestError(500, "private text"), "HTTP 500"),
    (command.neotoma_http.NeotomaConfigError("not set"), "Refused: not set"), (TimeoutError("private text"), "TimeoutError"), (ValueError("private text"), "ValueError"),
    (command.routing.OperatorIdentityUnavailable("no profile"), "Refused: no profile"), (AttributeError("private text"), "AttributeError"), (TypeError("private text"), "TypeError"),
])
def test_the_command_ends_with_1_and_names_the_reason_without_private_text(monkeypatch, capsys, error, words):
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(command, "complete", fail)
    assert command.main([TASK]) == 1
    err = capsys.readouterr().err
    assert words in err and "private" not in err


@pytest.mark.parametrize("extra, expected", [([], (False, True)), (["--apply"], (True, True)), (["--apply", "--not-done"], (True, False))])
def test_the_command_writes_only_with_apply(monkeypatch, extra, expected):
    seen = {}
    monkeypatch.setattr(command, "complete", lambda task_id, **options: seen.update(options, task_id=task_id))
    assert command.main([TASK, *extra]) == 0
    assert (seen["apply"], seen["done"]) == expected and seen["closed"] == date.today() and seen["task_id"] == TASK
