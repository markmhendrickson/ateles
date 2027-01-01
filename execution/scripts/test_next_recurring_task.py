"""What closing a recurring task means is shown, and nothing is written. A small Neotoma in memory stands in for the real one."""
import re
from datetime import date

import pytest

from execution.scripts import next_recurring_task as command
from lib.capabilities.neotoma_http import NeotomaRequestError
from lib.recurrence import RecurrenceError

TASK, PLAN, OTHER, SECOND = ("ent_" + letter * 24 for letter in "abcd")
TODAY = date(2027, 1, 9)
MARK = f"Next occurrence after {TASK}."
NOTE = f"{MARK} Closing day: 2027-01-09."
ENDED = "weekly until 2027-01-09"  # the next one would be due on January 15th
SKIP = "weekly skip missed"


class Store:
    """Keeps tasks and links, and answers the three reads. Any other request fails the test."""

    def __init__(self, **fields):
        self.tasks = {TASK: {"title": "Water the plants", "description": "All of them", "status": "pending", "recurrence": "weekly",
                             "due_date": "2027-01-08", "notes": "private note", "priority": "high", "assigned_to": "garden session", "project_id": "p1", **fields}}
        self.links = [("PART_OF", TASK, PLAN)]
        self.calls, self.answers = [], {}

    def request(self, method, path, body=None):
        self.calls.append((path, body))
        answer = self.answers.get(path)
        answer = answer(body) if callable(answer) else answer
        return self.read(method, path, body) if answer is None else answer

    def read(self, method, path, body):
        if method == "GET":
            key = path.removeprefix("/entities/")
            if key not in self.tasks:  # deleted: a link to it can still be there
                raise NeotomaRequestError(404, "private text")
            return {"entity_id": key, "entity_type": "task", "snapshot": dict(self.tasks[key])}
        if path == "/list_relationships":
            rows = [{"relationship_type": kind, "source_entity_id": source, "target_entity_id": target} for kind, source, target in self.links
                    if kind == body["relationship_type"] and body.get("source_entity_id", source) == source and body.get("target_entity_id", target) == target]
            return {"relationships": rows, "total": len(rows)}
        assert path == "/entities/query", "this command only reads"
        assert (body["entity_type"], body["include_snapshots"], body["limit"]) == ("task", True, 100)
        rows = [{"entity_id": key, "snapshot": fields} for key, fields in self.tasks.items()
                if all(fields.get(name) == rule["value"] if rule["op"] == "eq" else rule["value"].lower() in str(fields.get(name) or "").lower()
                       for name, rule in body["snapshot_filters"].items())]
        return {"entities": rows, "total": len(rows)}


def with_another(linked, **fields):
    """A store with a second task that would do as the next one, except for these fields."""
    store = Store()
    store.tasks[OTHER] = {**store.tasks[TASK], "due_date": "2027-01-15", "notes": NOTE, **fields}
    store.links += [("FOLLOWS", OTHER, TASK)] * linked
    return store


def plan(store, today=TODAY):
    return command.plan(TASK, today=today, request=store.request)


def refused(store, reason, today=TODAY):
    with pytest.raises((command.Refused, RecurrenceError), match=reason) as error:
        plan(store, today)
    assert "private" not in str(error.value)
    return str(error.value)


def test_it_says_what_to_create_and_in_which_order():
    found = plan(Store())
    assert (found.new, found.linked, found.parents, found.closed) == (None, False, (PLAN,), TODAY)
    assert found.wanted == {"title": "Water the plants", "description": "All of them", "recurrence": "weekly", "priority": "high", "assigned_to": "garden session",
                            "status": "pending", "due_date": "2027-01-15", "notes": NOTE}
    assert found.text() == (
        "Next task: not there yet, due 2027-01-15, rule 'weekly'.\n"
        f"Left to do, in this order: create the next task with the same title, description, recurrence, priority, assigned_to as {TASK}, status pending, due_date 2027-01-15 "
        f"and the notes \"{NOTE}\"; link it with FOLLOWS to {TASK}; link it with PART_OF to {PLAN}; run this command again, which reads it back; "
        f"close {TASK}: completed_date 2027-01-09, and then status done, or declined if this occurrence did not happen.")


@pytest.mark.parametrize("rule, later, due", [
    ("weekly", date(2027, 1, 9), "2027-01-15"), ("weekly", date(2027, 3, 1), "2027-01-15"), (SKIP, date(2027, 1, 9), "2027-01-15"), (SKIP, date(2027, 3, 1), "2027-01-15")])
def test_doing_what_it_says_step_by_step_ends_with_nothing_left_to_do(rule, later, due):
    """After each step the command is run again, on a later day too: it names only the steps that are left, and keeps the day on which this began."""
    store = Store(recurrence=rule)
    wanted = plan(store).wanted
    store.tasks[OTHER] = dict(wanted)
    for left, link in [(["link", "link", "run"], ("FOLLOWS", OTHER, TASK)), (["link", "run"], ("PART_OF", OTHER, PLAN)), ([], None)]:
        found = plan(store, later)
        steps = found.text().split("in this order: ")[1].split("; ")
        assert found.wanted == wanted and found.wanted["due_date"] == due and found.new == OTHER
        assert [step.split()[0] for step in steps] == [*left, "close"] and "completed_date 2027-01-09" in steps[-1]
        store.links += [link] if link else []
    store.tasks[TASK].update(status="done", completed_date="2027-01-09")
    refused(store, f"{TASK} is already closed as done. This command looks only at open tasks", later)


@pytest.mark.parametrize("today, rule, due", [(date(2027, 3, 1), "weekly", "2027-01-15"), (date(2027, 3, 1), SKIP, "2027-03-05")])
def test_a_late_task_leaves_the_missed_date_owed_unless_its_rule_skips_it(today, rule, due):
    assert plan(Store(recurrence=rule), today).wanted["due_date"] == due


def test_an_ended_rule_leaves_only_the_closing():
    found = plan(Store(recurrence="weekly until 2027-01-10"))
    assert (found.wanted, found.new) == (None, None)
    assert found.text().startswith(f"The rule has ended: no task follows {TASK}.\nLeft to do: close {TASK}: completed_date 2027-01-09")


@pytest.mark.parametrize("fields, reason", [
    ({"status": "cancelled"}, "already closed as cancelled"), ({"status": None}, "no status"),
    ({"status": "awaiting_approval"}, "waits for an approval"), ({"title": " "}, "no title"), ({"title": None}, "no title"),
    *(({"due_date": bad}, "due date") for bad in (
        None, "", "2027-02-30", "Friday", 20270108, "2027-01-08garbage", "2027-01-08T00:00:00.000Z", "2027-01-08 ", "20270108", "2027-W01-5", ["2027-01-08"])),
    ({"recurrence": None}, "recurrence rule"), ({"recurrence": "each visit"}, "recurrence rule"),
    *(({field: "x"}, "payment task") for field in ("payment_method", "payment_event_id", "beneficiary_entity_id", "beneficiary_name", "beneficiary_kind")),
    ({"payment_approved": True}, "payment task"), ({"amount_eur_override": 5}, "payment task"),
    *((fields, "never closed this way") for fields in (
        {"title": "Yoga on Thursday"}, {"title": "THERAPY"}, {"description": "The weekly therapy session"}, {"domain": "yoga"}, {"tags": ["home", "yoga"]},
        {"title": "Send the invoice"}, {"title": "Pay the rent"})),
    *((fields, "no person and no session") for fields in (
        {"assigned_to": "cicada"}, {"assigned_to": None}, {"assigned_to": "unassigned"}, {"assigned_to": None, "tags": ["engineering"]},
        {"assigned_to": None, "tags": "garden session"}, {"assigned_to": "cicada", "owner": "garden session"})),
    *(({"admission_class": value}, "admitted to a workflow") for value in ("workflow_entering", "aggregate_parent", "something else", "")),
])
def test_a_task_that_is_not_certain_is_refused(fields, reason):
    refused(Store(**fields), reason)


@pytest.mark.parametrize("fields", [{"assigned_to": "operator"}, {"assigned_to": None, "owner": "garden session"}, {"assigned_to": "garden session", "tags": ["engineering"]}])
def test_the_next_task_stays_with_the_same_person_or_session(fields):
    wanted = plan(Store(**fields)).wanted
    assert {key: wanted[key] for key in fields if fields[key]} == {key: value for key, value in fields.items() if value}


def test_empty_payment_fields_do_not_make_a_payment_task():
    assert not set(command.PAYMENT) & set(plan(Store(payment_approved=False, payment_method="", beneficiary_name=None)).wanted)


@pytest.mark.parametrize("stored, same", [
    ("2027-01-09", True), ("2027-01-09T10:00:00+01:00", True), ("2027-01-09garbage", False), ("2027-01-09Tgarbage", False),
    ("2027-01-10", False), ("", False), (None, False), (20270109, False),
])
def test_a_stored_closing_day_is_read_as_a_whole(stored, same):
    assert (command.stored_day(stored) == TODAY) is same


@pytest.mark.parametrize("notes", [None, "", "private note", "Next occurrence after ent_" + "e" * 24 + "."])
@pytest.mark.parametrize("status", ["pending", "done"])
def test_a_task_that_only_looks_like_the_next_one_is_not_taken(notes, status):
    store = with_another(False, notes=notes, status=status)
    assert "If it is the next one, link it with FOLLOWS. If not, change its title" in refused(store, f"{OTHER} has the same title and due date")
    store.tasks[OTHER]["title"] = "Another"
    assert plan(store).new is None


@pytest.mark.parametrize("fields", [{}, {"title": "Another", "due_date": "2027-03-03"}, {"status": "done"}])
@pytest.mark.parametrize("notes", [f"See: {MARK}", MARK.lower()])
def test_a_task_that_only_quotes_the_first_note_is_not_taken(notes, fields):
    store = with_another(False, notes=notes, **fields)
    assert f'take the words "{MARK}" out of its notes' in refused(store, f"{OTHER} names this task in its notes")
    store.tasks[SECOND] = {**store.tasks[OTHER], "notes": ""}
    store.links.append(("FOLLOWS", SECOND, TASK))
    refused(store, f"{OTHER} names this task in its notes")  # a linked next task beside it changes nothing
    del store.tasks[SECOND], store.links[-1]
    store.tasks[OTHER].update(notes="", title="Another")
    assert plan(store).new is None


@pytest.mark.parametrize("linked, fields", [
    (False, {}), (False, {"notes": f"{NOTE} And a later note."}), (False, {"status": "in_progress"}),
    (True, {}), (True, {"notes": f"{NOTE} And a later note."}), (True, {"status": "in_progress"}),
])
def test_the_next_task_that_is_already_there_is_taken(linked, fields):
    store = with_another(linked, **fields)
    found = plan(store)
    assert (found.new, found.linked, found.parents) == (OTHER, linked, (PLAN,)) and "create" not in found.text()
    store.links += [("PART_OF", OTHER, PLAN), ("PART_OF", OTHER, SECOND)]  # a plan of its own stays
    assert plan(store).parents == () and "PART_OF" not in plan(store).text()


@pytest.mark.parametrize("fields, reason", [
    *(({"status": status}, "is not open") for status in ("done", "completed", "cancelled", "declined", "superseded")),
    *(({field: value}, f"differs in: {field}\\. Running the command again does not repair that\\. Give {OTHER} the same values there as {TASK}, but the due date 2027-01-15, which follows from the closing day in its notes; if that day is wrong, correct it there instead. Then run")
      for field, value in (("recurrence", "monthly"), ("description", "private words"), ("priority", "low"), ("assigned_to", "cicada"),
                           ("title", "private title"), ("due_date", "2027-01-22"), ("due_date", None), ("title", None))),
    *(({**fields}, f"this has to be settled first: .*{reason}.*Then run the command again") for fields, reason in (
        ({"status": "awaiting_approval"}, "waits for an approval"), ({"status": " Awaiting_Approval "}, "waits for an approval"), ({"status": None}, "has no status"),
        ({"status": "something else"}, "has a status that is not known"), ({"status": ""}, "has a status that is not known"),
        ({"admission_class": "workflow_entering"}, "was admitted to a workflow"), ({"payment_method": "x"}, "is a payment task"), ({"tags": ["yoga"]}, "or yoga or therapy"))),
])
@pytest.mark.parametrize("linked", [False, True])
def test_a_next_task_that_is_closed_or_different_or_unfit_is_refused_until_it_is_repaired(linked, fields, reason):
    store = with_another(linked)
    before = dict(store.tasks[OTHER])
    store.tasks[OTHER].update(fields)
    refused(store, f"{OTHER} follows this task,? but.* {reason}")
    store.tasks[OTHER] = before
    assert plan(store).new == OTHER


def test_a_next_task_that_was_given_to_an_agent_is_refused():
    """The one before it names only an owner, so the comparison alone would not see it."""
    store = with_another(True, assigned_to="cicada", owner="garden session")
    store.tasks[TASK].update(assigned_to=None, owner="garden session")
    refused(store, f"settled first: no person and no session holds {OTHER}")


@pytest.mark.parametrize("status", ["pending", "routed", "executing", "in_progress", "blocked", "failed", "awaiting_input", "backlog", "verified", " Pending "])
def test_every_open_status_will_do_for_both_tasks(status):
    store = with_another(True, status=status)
    store.tasks[TASK]["status"] = status
    assert plan(store).new == OTHER


@pytest.mark.parametrize("linked, notes", [
    *((True, notes) for notes in (None, "", "linked by a person", f"See: {NOTE}", NOTE.lower())),
    *((linked, f"{MARK}{rest}") for linked in (False, True) for rest in (
        "", " Closing day: soon.", " Closing day: 2027-01-32.", " Closing day: 2027-01-09", " Closing day: 2027-03-02.", " A note. Closing day: 2027-01-09.")),
])
@pytest.mark.parametrize("rule", ["weekly", SKIP])
@pytest.mark.parametrize("today", [TODAY, date(2027, 3, 1)])
@pytest.mark.parametrize("stored", [None, "2027-01-09", "2027-03-01"])
def test_a_next_task_has_to_say_on_which_day_the_closing_began(linked, notes, rule, today, stored):
    """It is never guessed: with "skip missed" another day gives another date. What the message asks for brings the day back, also much later."""
    store = with_another(linked, notes=notes, recurrence=rule)
    store.tasks[TASK].update(recurrence=rule, completed_date=stored)
    error = refused(store, f"{OTHER} follows this task, but its notes do not say on which day {TASK} counts as closed", today)
    first = re.search('"(.*)" Then run the command again', error)[1]
    assert first == f"{MARK} Closing day: YYYY-MM-DD." and f"If a command created {OTHER}, it is the day on which {OTHER} was created." in error
    store.tasks[OTHER]["notes"] = f"{first.replace('YYYY-MM-DD', '2027-01-09')} {notes}"
    for later in (today, date(2027, 6, 1)):
        found = plan(store, later)
        assert (found.new, found.closed, found.wanted["due_date"]) == (OTHER, TODAY, "2027-01-15")


def test_the_closing_day_in_the_notes_decides_about_the_next_date():
    store = with_another(True, notes=f"{MARK} Closing day: 2027-02-20.", recurrence=SKIP)
    store.tasks[TASK].update(recurrence=SKIP, completed_date="2027-01-09")
    march = date(2027, 3, 1)
    refused(store, "differs in: due_date.*but the due date 2027-02-26, which follows from the closing day in its notes", march)
    store.tasks[OTHER]["due_date"] = "2027-02-26"
    assert plan(store, march).closed == date(2027, 2, 20)


@pytest.mark.parametrize("stored, rule, kept", [
    ("2027-01-08", ENDED, True), ("2027-01-09T10:00:00+00:00", ENDED, True), ("2027-01-10", ENDED, True),
    ("2027-01-07", ENDED, False), ("2026-06-01", ENDED, False), ("2027-01-11", ENDED, False), ("soon", ENDED, False), (None, ENDED, False),
    ("2027-01-08", "weekly until 2027-01-15 skip missed", False)])
def test_without_a_next_task_only_a_closing_day_that_an_ended_rule_explains_is_kept(stored, rule, kept):
    """Not one before the due date, which can be of an earlier time, not one to come, and not one on which the rule still went on."""
    today = date(2027, 1, 10) if rule == ENDED else date(2027, 1, 20)
    assert plan(Store(recurrence=rule, completed_date=stored), today).closed == (command.stored_day(stored) if kept else today)


WOULD_BE_REFUSED = [  # an open task with one of these is refused for another reason; being closed comes first
    {"admission_class": "standard"}, {"admission_class": ""}, {"payment_method": "x"}, {"payment_approved": True}, {"amount_eur_override": 5},
    {"title": "Yoga on Thursday"}, {"tags": ["therapy"]}, {"assigned_to": None, "owner": None}, {"assigned_to": "cicada", "owner": None},
    {"title": None}, {"due_date": None}, {"due_date": "Friday"}, {"recurrence": None}, {"recurrence": "each visit"},
]


@pytest.mark.parametrize("fields", WOULD_BE_REFUSED, ids=str)
def test_an_open_task_like_these_is_refused_for_another_reason(fields):
    with pytest.raises((command.Refused, RecurrenceError)) as said:
        plan(Store(**fields))
    assert "already closed" not in str(said.value)


@pytest.mark.parametrize("fields", [{}, {"completed_date": "2027-01-09"}, {"recurrence": ENDED}, *WOULD_BE_REFUSED], ids=str)
@pytest.mark.parametrize("status", ["done", "completed", "declined", "cancelled", "superseded"])
@pytest.mark.parametrize("linked", [None, False, True])
def test_of_a_closed_task_nothing_is_claimed(linked, status, fields):
    """Neither that it is finished nor what is missing: nothing but the task itself was read."""
    store = Store() if linked is None else with_another(linked)
    store.tasks[TASK].update(status=status, **fields)
    store.calls.clear()
    with pytest.raises(command.Refused) as said:
        plan(store)
    assert str(said.value).startswith(f"{TASK} is already closed as {status}. This command looks only at open tasks")
    assert len(store.calls) == 1 and "Nothing is left" not in str(said.value)


@pytest.mark.parametrize("linked", [None, False, True])
def test_the_command_ends_with_an_error_for_a_closed_task(monkeypatch, capsys, linked):
    """Also if a next one is linked: whether that one is right was not checked."""
    store, whole = Store() if linked is None else with_another(linked), command.plan
    store.tasks[TASK]["status"] = "done"
    monkeypatch.setattr(command, "plan", lambda task_id, today: whole(task_id, today=today, request=store.request))
    code, said = command.main([TASK]), capsys.readouterr()
    assert (code, said.out) == (1, "")
    assert said.err.startswith(f"Refused: {TASK} is already closed as done.") and "says nothing about whether a next one is missing" in said.err


@pytest.mark.parametrize("linked", [False, True])
def test_an_ended_rule_with_a_next_task_is_refused(linked):
    store = with_another(linked)
    store.tasks[TASK]["recurrence"] = "weekly until 2027-01-10"
    refused(store, f"the rule has ended, but {OTHER} follows this task")
    store.tasks[OTHER].update(status="superseded", notes="")
    store.links = [link for link in store.links if link[0] != "FOLLOWS"]
    assert plan(store).wanted is None


@pytest.mark.parametrize("task", [{}, {"recurrence": "weekly until 2027-01-10"}], ids=["goes on", "ended"])
@pytest.mark.parametrize("fields", [{}, {"status": "done"}, {"title": "private title", "due_date": "2027-02-02"}], ids=["same", "closed", "other"])
@pytest.mark.parametrize("first_linked, second_linked", [(True, True), (True, False), (False, False)])
def test_two_next_tasks_are_refused(first_linked, second_linked, fields, task):
    """However they are known, whatever became of the second one, and also if the rule of this task has ended."""
    store = with_another(first_linked)
    store.tasks[SECOND] = {**store.tasks[OTHER], **fields}
    store.links += [("FOLLOWS", SECOND, TASK)] * second_linked
    store.tasks[TASK].update(task)
    refused(store, f"more than one task follows {TASK}: {OTHER}, {SECOND}. Keep one of them")
    if not task:  # what the message says
        store.tasks[SECOND].update(status="superseded", notes="", title="Another")
        store.links = [link for link in store.links if link != ("FOLLOWS", SECOND, TASK)]
        assert plan(store).new == OTHER


def test_a_link_to_itself_and_another_task_on_the_same_day_do_not_count():
    store = Store()
    store.links.append(("FOLLOWS", TASK, TASK))
    store.tasks[PLAN] = {**store.tasks[TASK], "title": "Something else", "due_date": "2027-01-15"}
    assert plan(store).new is None


GOOD = {"relationship_type": "FOLLOWS", "source_entity_id": OTHER, "target_entity_id": TASK}


@pytest.mark.parametrize("bad", [
    GOOD, {**GOOD, "relationship_key": "another"}, None, "private text", {}, {**GOOD, "relationship_type": "PART_OF", "source_entity_id": PLAN}, {**GOOD, "target_entity_id": PLAN},
    *({**GOOD, "source_entity_id": source} for source in (None, "", "ent_1", 7, [OTHER], PLAN + "/../x", PLAN + "\n", PLAN.upper())),
])
def test_a_damaged_or_repeated_link_is_refused(bad):
    store = with_another(True)
    store.answers["/list_relationships"] = {"relationships": [GOOD, bad], "total": 2}
    refused(store, "list of FOLLOWS links is damaged")


@pytest.mark.parametrize("end", [TASK, OTHER])
@pytest.mark.parametrize("target", [None, "", "ent_1", PLAN])
def test_a_damaged_or_repeated_plan_link_is_refused(end, target):
    store = with_another(True)
    store.links += [("PART_OF", OTHER, PLAN), ("PART_OF", end, target)]
    refused(store, "list of PART_OF links is damaged")


ROW = {"entity_id": OTHER, "snapshot": {"notes": MARK}}


@pytest.mark.parametrize("path, answer, reason", [
    *(("/list_relationships", answer, "not listed in full") for answer in (
        {}, {"relationships": []}, {"relationships": [], "total": 3}, {"relationships": [], "total": False}, {"relationships": None, "total": 0})),
    *(("/entities/query", answer, "search for an existing next task") for answer in (
        {}, {"entities": []}, {"entities": [], "total": 1}, {"entities": [], "total": None}, {"entities": [], "total": False}, {"entities": None, "total": 0})),
    *(("/entities/query", {"entities": [row], "total": 1}, reason) for row, reason in (
        ({"entity_id": OTHER, "snapshot": {"notes": "private"}}, "gave something else"), ({"entity_id": PLAN}, "gave something else"),
        ({"entity_id": "ent_1"}, "without a usable id"), (None, "without a usable id"), ("private", "without a usable id"))),
    ("/entities/query", {"entities": [ROW, ROW], "total": 2}, "the same task twice"),
    *((f"/entities/{key}", answer, f"{key} was not read back as a task") for key in (TASK, OTHER) for answer in (
        {}, {"entity_id": key, "entity_type": "task", "snapshot": {}}, {"entity_id": key, "entity_type": "task"},
        {"entity_id": key, "entity_type": "note", "snapshot": {"status": "pending"}}, {"entity_id": PLAN, "entity_type": "task", "snapshot": {"status": "pending"}})),
])
def test_an_answer_that_is_not_complete_is_refused(path, answer, reason):
    store = with_another(True)
    store.answers[path] = answer
    assert "Run the command again. If it says the same, someone has to look" in refused(store, reason)


@pytest.mark.parametrize("answer", [{}, {"entities": []}, {"entities": [], "total": 1}])
def test_the_second_search_has_to_be_complete_too(answer):
    store = Store()
    store.answers["/entities/query"] = lambda body: answer if "title" in body["snapshot_filters"] else None
    refused(store, "was not complete")


@pytest.mark.parametrize("bad", ["", "ent_1", TASK + "/../x", TASK.upper()])
def test_something_that_is_no_id_is_refused_without_a_request(bad):
    store = Store()
    with pytest.raises(command.Refused, match="not the id"):
        command.plan(bad, today=TODAY, request=store.request)
    assert store.calls == []


@pytest.mark.parametrize("fields", [{}, {"recurrence": ENDED}], ids=["goes on", "ended"])
def test_a_next_task_that_was_deleted_is_named_with_what_to_do(fields):
    """Running the command again does not help there. Both ways out that it names lead on."""
    store = with_another(True, **{"due_date": "2027-01-15"})
    store.tasks[TASK].update(fields)
    gone = store.tasks.pop(OTHER)
    said = refused(store, "was deleted")
    assert f"{OTHER} is linked as the next task" in said and f"its FOLLOWS link to {TASK}" in said and "HTTP" not in said
    if not fields:
        store.tasks[OTHER] = gone
        assert plan(store).new == OTHER
        del store.tasks[OTHER]
    store.links.remove(("FOLLOWS", OTHER, TASK))
    assert plan(store).new is None


def test_a_next_task_that_was_created_between_the_two_searches_is_no_lookalike():
    store, seen = with_another(False), []

    def late(body):
        seen.append(body)
        return {"entities": [], "total": 0} if len(seen) == 1 else None
    store.answers["/entities/query"] = late
    assert refused(store, "just now") == f"{OTHER} was created as the next task just now. Run the command again"
    assert plan(store).new == OTHER


def test_a_task_that_is_not_there_is_refused_and_any_other_failure_is_passed_on():
    store = Store()
    del store.tasks[TASK]
    assert refused(store, "holds no task") == f"Neotoma holds no task {TASK}, or it was deleted"

    def fail(status):
        def request(*args):
            raise NeotomaRequestError(status, "private text")
        return request
    for status in (400, 401, 403, 409, 500, 503):
        with pytest.raises(NeotomaRequestError):
            command.plan(TASK, today=TODAY, request=fail(status))


@pytest.mark.parametrize("error, words", [
    (command.Refused("the reason"), "Refused: the reason"), (RecurrenceError("the rule"), "Refused: the rule"), (NeotomaRequestError(500, "private text"), "HTTP 500"),
    (command.neotoma_http.NeotomaConfigError("not set"), "Refused: not set"), (TimeoutError("private text"), "TimeoutError"), (ValueError("private text"), "ValueError"),
    (command.routing.OperatorIdentityUnavailable("no profile"), "Refused: no profile"), (AttributeError("private text"), "AttributeError"), (TypeError("private text"), "TypeError"),
])
def test_the_command_ends_with_1_and_names_the_reason_without_private_text(monkeypatch, capsys, error, words):
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(command, "plan", fail)
    assert command.main([TASK]) == 1
    said = capsys.readouterr()
    assert words in said.err and "private" not in said.err and not said.out
    assert ("Run the command again" in said.err) is (not said.err.startswith("Refused"))


@pytest.mark.parametrize("task, words", [({}, "Next task: not there yet, due "), ({"recurrence": "weekly until 2027-01-10"}, "The rule has ended: no task follows")])
def test_the_command_shows_ids_dates_and_the_rule_and_never_the_text_of_a_task(monkeypatch, capsys, task, words):
    store, whole = Store(**task), command.plan
    monkeypatch.setattr(command, "plan", lambda task_id, today: whole(task_id, today=TODAY if today == date.today() else None, request=store.request))
    assert command.main([TASK]) == 0
    out = capsys.readouterr().out
    assert words in out and "Water" not in out and "private" not in out and re.search(TASK, out)
