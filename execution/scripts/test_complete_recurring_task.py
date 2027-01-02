"""Closing a recurring task creates the next one first. A small Neotoma in memory keeps the rules for writing that the real one has."""
import json
from datetime import date

import pytest

from execution.scripts import complete_recurring_task as command
from execution.scripts.test_next_recurring_task import ENDED, NOTE, OTHER, PLAN, SECOND, SKIP, TASK, TODAY, Store, with_another
from lib.capabilities.neotoma_http import NeotomaConfigError, NeotomaRequestError
from lib.recurrence import RecurrenceError

LATER = date(2027, 3, 1)
CLOSED = ("done", "declined")


def conflict(code):
    """As /store says it."""
    return NeotomaRequestError(409, json.dumps({"error": {"code": code, "message": "private text"}}))


def stale(code):
    """As /corrections/transaction says it."""
    return NeotomaRequestError(409, json.dumps({"error_code": code, "message": "private text"}))


class Writable(Store):
    """Takes the three writes as Neotoma does: a store under one key once, a link once, and a transaction as a whole or not at all."""

    def __init__(self, **fields):
        super().__init__(**fields)
        self.counts, self.keys, self.born, self.writes = {}, {}, {}, []
        self.before = self.after = None  # called with the number of the request, before and after it takes effect
        self.number = 0

    def request(self, method, path, body=None):
        number, self.number = self.number, self.number + 1
        if self.before:
            self.before(number)
        answer = super().request(method, path, body)
        if self.after:
            self.after(number)
        return answer

    def read(self, method, path, body):
        write = {"/store": self.store, "/create_relationship": self.link, "/corrections/transaction": self.transaction}.get(path)
        if write:
            self.writes.append(path)
            return write(body)
        answer = super().read(method, path, body)
        return {**answer, "observation_count": self.counts.get(answer["entity_id"], 1)} if method == "GET" else answer

    def store(self, body):
        assert set(body) == {"entities", "observation_source", "expected_entity_absent", "idempotency_key"} and body["expected_entity_absent"] is True
        [fields] = body["entities"]
        fields, key = dict(fields), body["idempotency_key"]
        assert fields.pop("entity_type") == "task"
        repeated = key in self.keys
        if repeated:
            new, first = self.keys[key]
            if first != fields:
                raise conflict("IDEMPOTENCY_CONFLICT")
        else:
            identity = (fields["title"].lower(), fields["due_date"])
            if identity in self.born:
                raise conflict("CONFLICT")
            new = next(key for key in (OTHER, SECOND) if key not in self.tasks and key not in self.born.values())
            self.keys[key], self.born[identity], self.tasks[new] = (new, dict(fields)), new, fields
        return {"success": True, "replayed": repeated, "entities": [{"entity_id": new, "entity_type": "task"}]}

    def link(self, body):
        link = (body["relationship_type"], body["source_entity_id"], body["target_entity_id"])
        if link not in self.links:
            self.links.append(link)
        return {"success": True}

    def transaction(self, body):
        if body["idempotency_key"] in self.keys:
            if self.keys[body["idempotency_key"]] != body["entities"]:
                raise stale("IDEMPOTENCY_CONFLICT")
            return self.answer("replayed", body)
        for one in body["entities"]:
            assert set(one) == {"entity_id", "entity_type", "expected_observation_count", "expected_snapshot", "changes"} and one["expected_snapshot"]
            if one["entity_id"] not in self.tasks:
                raise NeotomaRequestError(404, "private text")
            fields = self.tasks[one["entity_id"]]
            if one["expected_observation_count"] != self.counts.get(one["entity_id"], 1) or any(fields.get(k) != v for k, v in one["expected_snapshot"].items()):
                raise stale("CONFLICT")
        for one in body["entities"]:
            for change in one["changes"]:
                self.write(one["entity_id"], **{change["field"]: change["value"]})
        self.keys[body["idempotency_key"]] = json.loads(json.dumps(body["entities"]))
        return self.answer("applied", body)

    def answer(self, status, body):
        """Both tasks as they are now, in the order of their ids."""
        return {"status": status, "entities": [{"entity_id": key, "entity_type": "task", "observation_count": self.counts.get(key, 1), "snapshot": dict(self.tasks[key])}
                                               for key in sorted(one["entity_id"] for one in body["entities"])]}

    def write(self, key, **fields):
        self.tasks[key] = {**self.tasks[key], **fields}
        self.counts[key] = self.counts.get(key, 1) + len(fields)

    def following(self):
        return [key for key, fields in self.tasks.items() if key != TASK and (str(fields.get("notes")).startswith(NOTE[:46]) or ("FOLLOWS", key, TASK) in self.links)]


def complete(store, today=TODAY, **options):
    said = []
    command.complete(TASK, today=today, request=store.request, say=said.append, **{"apply": True, **options})
    return "\n".join(said)


def refused(store, reason, today=TODAY, **options):
    with pytest.raises((command.Refused, RecurrenceError), match=reason) as error:
        complete(store, today, **options)
    assert "private" not in str(error.value)
    return str(error.value)


def finished(store, status="done", closed="2027-01-09", due="2027-01-15"):
    """One next task, linked and open, with the right date, and this one closed."""
    [new] = store.following()
    assert {("FOLLOWS", new, TASK), ("PART_OF", new, PLAN)} <= set(store.links)
    assert (store.tasks[new]["status"], store.tasks[new]["due_date"]) == ("pending", due)
    assert (store.tasks[TASK]["status"], store.tasks[TASK]["completed_date"]) == (status, closed)
    return new


def test_the_next_task_is_in_place_before_this_one_is_closed():
    store = Writable()
    assert complete(store) == f"Next task is in place: {OTHER}, due 2027-01-15.\n{TASK} is closed as done, completed_date 2027-01-09."
    assert finished(store) == OTHER
    assert store.writes == ["/store", "/create_relationship", "/create_relationship", "/corrections/transaction"]
    assert store.tasks[OTHER] == {"title": "Water the plants", "description": "All of them", "recurrence": "weekly", "priority": "high",
                                  "assigned_to": "garden session", "status": "pending", "due_date": "2027-01-15", "notes": NOTE}


def test_an_occurrence_that_did_not_happen_is_closed_as_declined():
    store = Writable()
    assert "closed as declined" in complete(store, done=False)
    finished(store, "declined")


@pytest.mark.parametrize("fields, words", [({}, "create the next task with"), ({"recurrence": ENDED}, "The rule has ended")])
@pytest.mark.parametrize("done", [True, False])
def test_without_apply_nothing_is_written(fields, words, done):
    store = Writable(**fields)
    said = complete(store, apply=False, done=done)
    assert words in said and store.writes == []
    assert f"With --apply this is done, and {TASK} is closed as {'done' if done else 'declined'}." in said


def test_an_ended_rule_only_closes():
    store = Writable(recurrence=ENDED)
    assert complete(store) == f"{TASK} is closed as done, completed_date 2027-01-09."
    assert store.writes == ["/corrections/transaction"] and list(store.tasks) == [TASK]
    assert (store.tasks[TASK]["status"], store.tasks[TASK]["completed_date"]) == ("done", "2027-01-09")


def test_what_the_reading_half_refuses_is_refused_before_a_write():
    for fields in ({"title": "Yoga with a friend"}, {"status": "awaiting_approval"}, {"status": "done"}, {"assigned_to": "cicada"}, {"recurrence": "sometimes"}, {"admission_class": "x"}):
        store = Writable(**fields)
        refused(store, ".")
        assert store.writes == []


def test_a_next_task_that_is_there_already_gets_what_it_lacks_and_no_second_one_is_created():
    for linked, parent in ((True, True), (True, False), (False, True), (False, False)):
        store, there = Writable(), with_another(linked)
        store.tasks, store.links = there.tasks, there.links + [("PART_OF", OTHER, PLAN)] * parent
        complete(store)
        assert finished(store) == OTHER and "/store" not in store.writes
        assert store.writes.count("/create_relationship") == (not linked) + (not parent)


def count_requests(**fields):
    store = Writable(**fields)
    complete(store)
    return store.number


class Stop(Exception):
    pass


@pytest.mark.parametrize("rule, due", [("weekly", "2027-01-15"), (SKIP, "2027-01-15"), (ENDED, None)])
@pytest.mark.parametrize("later", [TODAY, date(2027, 1, 10), LATER])
def test_a_run_that_stops_anywhere_is_finished_by_the_next_one(rule, due, later):
    """It stops at each request, before or after that took effect. At no moment is there no open task, and the day on which this began is kept."""
    for number in range(count_requests(recurrence=rule)):
        for when in ("before", "after"):
            store = Writable(recurrence=rule)

            def stop(at):
                if at == number:
                    raise Stop
            setattr(store, when, stop)
            with pytest.raises(Stop):
                complete(store)
            store.before = store.after = None
            if due:
                assert store.tasks[TASK]["status"] == "pending" or finished(store), (number, when)
            begun = bool(store.writes)
            if store.tasks[TASK]["status"] == "pending":
                complete(store, later)
            if due:
                finished(store, closed="2027-01-09" if begun else later.isoformat(), due=due if begun or rule != SKIP or later != LATER else "2027-03-05")
            else:
                assert len(store.tasks) == 1 and store.tasks[TASK]["status"] == "done"
            assert "already closed as done" in refused(store, "looks only at open tasks", later)


@pytest.mark.parametrize("rule", ["weekly", SKIP])
@pytest.mark.parametrize("other_day", [TODAY, LATER])
@pytest.mark.parametrize("other_done", [True, False])
def test_two_runs_at_the_same_moment_leave_one_next_task(rule, other_day, other_done):
    """A second run, maybe with another date or another outcome, does all its work between any two requests of the first."""
    for number in range(count_requests(recurrence=rule)):
        store = Writable(recurrence=rule)

        def second(at):
            if at == number:
                store.before = None
                complete(store, other_day, done=other_done)
        store.before = second
        try:
            complete(store)
        except command.Refused as error:
            assert "un the command again" in str(error) or "already closed as" in str(error), number
        assert store.before is None and len(store.following()) == 1, number
        if store.tasks[TASK]["status"] == "pending":
            complete(store)
        refused(store, "already closed as")
        [new] = store.following()
        due = store.tasks[new]["due_date"]
        assert due == ("2027-01-15" if store.tasks[TASK]["completed_date"] == "2027-01-09" or rule == "weekly" else "2027-03-05"), number
        assert store.tasks[TASK]["status"] in CLOSED


@pytest.mark.parametrize("who", [TASK, OTHER])
@pytest.mark.parametrize("fields", [{"description": "private text"}, {"status": "blocked"}, {"due_date": "2027-01-22"}, {"assigned_to": "cicada"}, {"status": "cancelled"}])
def test_nothing_is_closed_on_a_task_that_changed_meanwhile(who, fields):
    """Someone writes to one of the two tasks between any two requests. This one is closed only if all that it was judged by still holds."""
    for number in range(1, count_requests()):
        store, seen = Writable(), {}

        def change(at):
            if at == number and who in store.tasks and store.tasks[TASK]["status"] == "pending":
                store.write(who, **fields)
                seen.update({key: dict(value) for key, value in store.tasks.items()})
        store.before = change
        try:
            complete(store)
        except command.Refused:
            assert store.tasks[TASK]["status"] in ("pending", fields.get("status")), number
            continue
        if seen and OTHER in seen:
            for key in ("title", "description", "recurrence", "assigned_to"):
                assert seen[TASK].get(key) == seen[OTHER].get(key), (number, key)
            assert seen[OTHER]["status"] != "cancelled", number


@pytest.mark.parametrize("change, kept", [
    (lambda store: store.links.remove(("FOLLOWS", OTHER, TASK)), False), (lambda store: store.links.remove(("PART_OF", OTHER, PLAN)), False),
    (lambda store: store.tasks[OTHER].update(notes=NOTE.replace("-09.", "-08.")), False),
    (lambda store: (store.links.remove(("FOLLOWS", OTHER, TASK)), store.links.extend([("FOLLOWS", SECOND, TASK), ("PART_OF", SECOND, PLAN)]),
                    store.tasks.update({SECOND: dict(store.tasks[OTHER])}), store.tasks[OTHER].update(notes="private note")), False),
    (lambda store: store.links.append(("FOLLOWS", TASK, TASK)), True)], ids=["link", "plan", "day", "another one", "nothing that counts"])
def test_the_last_look_before_the_closing_has_to_see_what_was_put_in_place(change, kept):
    """These changes leave both tasks as they were counted, so that the transaction alone would not notice them."""
    store = Writable()

    def once(at):
        if store.writes.count("/create_relationship") == 2 and store.calls[-1][0] == f"/entities/{OTHER}":
            store.after = None
            change(store)
    store.after = once
    if kept:
        complete(store)
        assert finished(store) == OTHER
    else:
        refused(store, "was not read back as it should be")
        assert store.tasks[TASK]["status"] == "pending" and "/corrections/transaction" not in store.writes


def closing(**fields):
    """The number of the request that closes."""
    store = Writable(**fields)
    complete(store)
    return [path for path, _ in store.calls].index("/corrections/transaction")


ELSEWHERE = "ent_" + "e" * 24
LINKS = {  # what someone does to the links, and how it is undone if the command cannot do that itself
    "FOLLOWS removed": (lambda store: store.links.remove(("FOLLOWS", OTHER, TASK)), None),
    "PART_OF removed": (lambda store: store.links.remove(("PART_OF", OTHER, PLAN)), None),
    "both removed": (lambda store: [store.links.remove(link) for link in (("FOLLOWS", OTHER, TASK), ("PART_OF", OTHER, PLAN))], None),
    "another plan": (lambda store: store.links.append(("PART_OF", TASK, ELSEWHERE)), None),
    "second one linked": (lambda store: (store.tasks.update({SECOND: {"title": "Another", "status": "pending"}}), store.links.append(("FOLLOWS", SECOND, TASK))),
                          lambda store: store.links.remove(("FOLLOWS", SECOND, TASK))),
    "second one by its notes": (lambda store: store.tasks.update({SECOND: {"title": "Another", "status": "pending", "notes": NOTE}}), lambda store: store.tasks.pop(SECOND)),
    "next one deleted": (lambda store: store.gone.update({OTHER: store.tasks.pop(OTHER)}), lambda store: store.tasks.update(store.gone)),
}


@pytest.mark.parametrize("what", LINKS)
@pytest.mark.parametrize("status", ["pending", "blocked"])
def test_a_link_that_changes_after_any_read_leaves_this_task_open_or_everything_in_place(what, status):
    """From the moment at which all is in place until the closing has taken effect. The transaction does not notice a link."""
    change, undo = LINKS[what]
    last = closing(status=status)
    for number in range(last - 8, last + 1):
        for when in ("before", "after"):
            store = Writable(status=status)
            store.gone = {}

            def once(at):
                if at == number and store.writes.count("/create_relationship") == 2:
                    setattr(store, when, None)
                    change(store)
            setattr(store, when, once)
            said = attempt(store)
            assert getattr(store, when) is None, "the change was made"
            assert store.tasks[TASK]["status"] == status, (number, when)
            if number == last and (when == "after" or what != "next one deleted"):
                assert store.writes.count("/corrections/transaction") == 2 and f"{TASK} is open again, as it was before. Run the command again" in said
            assert store.tasks[TASK].get("completed_date") is None, (number, when)
            if undo:
                refused(store, ".")
                assert store.tasks[TASK]["status"] == status
                undo(store)
            complete(store)
            [new] = store.following()
            assert new == OTHER and {("FOLLOWS", new, TASK), ("PART_OF", new, PLAN)} <= set(store.links) and store.tasks[TASK]["status"] == "done"
            assert what != "another plan" or ("PART_OF", new, ELSEWHERE) in store.links


@pytest.mark.parametrize("fields", [{"status": "done"}, {"status": "cancelled"}, {"due_date": "2027-01-22"}, {"notes": "private note"}])
@pytest.mark.parametrize("who", [TASK, OTHER])
def test_a_task_that_changes_after_the_last_look_is_not_closed_on(who, fields):
    last = closing()
    for number in range(last - 8, last + 1):
        store = Writable()

        def once(at):
            if at == number and store.writes.count("/create_relationship") == 2:
                store.before = None
                store.write(who, **fields)
        store.before = once
        try:
            complete(store)
        except command.Refused:
            assert store.before is None and store.tasks[TASK].get("completed_date") is None, number
        else:  # it was made before the counting, and the last look found nothing wrong with it
            assert number < last and who == TASK and "notes" in fields, number


def test_a_next_task_that_appears_after_an_ended_rule_was_looked_at_opens_this_one_again():
    store = Writable(recurrence=ENDED)
    store.before = lambda at: at == closing(recurrence=ENDED) and store.links.append(("FOLLOWS", SECOND, TASK))
    assert f"a next task of {TASK} has appeared. {TASK} is open again" in refused(store, "the check after the closing did not pass")
    assert store.tasks[TASK]["status"] == "pending"


ERRORS = [NeotomaRequestError(500, "private text"), NeotomaRequestError(404, "private text"), TimeoutError("private text"), ValueError("private text"), NeotomaConfigError("not set")]


def attempt(store):
    """What a run said before it failed, and the failure as the command line tells it."""
    said = []
    with pytest.raises((command.Refused, *command.UNUSABLE)) as error:
        command.complete(TASK, today=TODAY, request=store.request, say=said.append, apply=True)
    assert "is closed as" not in "".join(said), "a run that failed never says that it closed"
    assert "private" not in command.reason(error.value)
    return command.reason(error.value)


@pytest.mark.parametrize("rule", ["weekly", ENDED])
@pytest.mark.parametrize("failure", ERRORS, ids=lambda error: f"{type(error).__name__} {getattr(error, 'status', '')}")
def test_any_request_that_fails_ends_the_run_with_this_task_open(rule, failure):
    """Each read and each write of a whole run in turn. Before the closing nothing is closed; after it this task is opened again."""
    last, total = closing(recurrence=rule), count_requests(recurrence=rule)
    assert total > last + 2, "there are reads after the closing"
    for number in range(total):
        store = Writable(recurrence=rule)

        def fail(at):
            if at == number:
                raise failure
        store.before = fail
        said = attempt(store)
        assert (store.tasks[TASK]["status"], store.tasks[TASK].get("completed_date")) == ("pending", None), number
        assert store.writes.count("/corrections/transaction") == (2 if number > last else 0), number
        assert (f"{TASK} is open again" in said) is (number > last), number
        store.before = None
        complete(store)
        assert store.tasks[TASK]["status"] == "done" and (rule == ENDED or finished(store))


@pytest.mark.parametrize("extra", [0, 1])
def test_if_it_cannot_be_opened_again_the_run_says_so_and_what_to_do(extra):
    """Neotoma is gone after the closing: for the check, and for one of the two requests that open this task again."""
    last = closing()
    store = Writable(status="blocked")

    def fail(at):
        if at == last + 1 or at == last + 2 + extra:
            raise TimeoutError("private text")
    store.before = fail
    said = attempt(store)
    assert f"{TASK} may still be closed" in said and "If it should be open, set its status to blocked and its completed_date to nothing. Run the command again" in said
    store.before = None
    if store.tasks[TASK]["status"] == "done":
        store.write(TASK, status="blocked", completed_date=None)
    complete(store)
    assert finished(store)


def unlinked(*writes, at=1, **fields):
    """A run whose check after the closing fails, because a link is gone. Someone else writes this to the task, this many requests after the closing."""
    last = closing(**fields)
    store = Writable(**fields)

    def other(number):
        if number == last:
            store.links.remove(("PART_OF", OTHER, PLAN))
        if number == last + at:
            for one in writes:
                store.write(TASK, **one)
    store.before = other
    said = attempt(store)
    store.before = None
    return store, said


REOPENING = 7  # the check reads six times, and then this task is opened again


def test_opening_again_gives_back_the_status_and_the_day_that_were_there():
    for day in (None, "2026-12-01"):
        store, said = unlinked(status="blocked", completed_date=day)
        assert f"{TASK} is open again, as it was before" in said
        assert (store.tasks[TASK]["status"], store.tasks[TASK]["completed_date"]) == ("blocked", day)
        [_, (_, body)] = [call for call in store.calls if call[0] == "/corrections/transaction"]
        assert body["entities"] == [{"entity_id": TASK, "entity_type": "task", "expected_observation_count": 3, "expected_snapshot": {"status": "done"},
                                     "changes": [{"field": "status", "value": "blocked"}, {"field": "completed_date", "value": day}]}]
        complete(store)
        assert finished(store)


def test_this_task_can_be_opened_again_more_than_once():
    store = Writable()
    for _ in range(3):
        store.after = lambda _at: store.writes[-1:] == ["/corrections/transaction"] and store.links.count(("PART_OF", OTHER, PLAN)) and store.links.remove(("PART_OF", OTHER, PLAN))
        assert f"{TASK} is open again" in attempt(store)
        store.after = None
    complete(store)
    assert finished(store)


@pytest.mark.parametrize("at", range(1, REOPENING + 1))
def test_open_again_preserves_a_later_reclose(at):
    """Someone opens the task and closes it again, before this run takes back its own closing."""
    store, said = unlinked({"status": "pending"}, {"status": "done", "completed_date": "2027-01-09"}, at=at)
    assert (store.tasks[TASK]["status"], store.tasks[TASK]["completed_date"]) == ("done", "2027-01-09")
    assert "something else was written to it since, which stays" in said and "is open again" not in said


@pytest.mark.parametrize("fields", [{"status": "done"}, {"notes": "private note of someone"}, {"completed_date": "2027-01-08"}, {"status": "waiting"}, {"status": "cancelled"}])
@pytest.mark.parametrize("at", range(1, REOPENING + 2))
def test_opening_again_takes_back_nothing_that_someone_else_wrote(fields, at):
    """Also if it is the same value again, and also right after this task was opened again."""
    store, said = unlinked(fields, at=at)
    assert {key: store.tasks[TASK][key] for key in fields} == fields
    if at <= REOPENING:
        assert store.tasks[TASK]["status"] == fields.get("status", "done") and "is open again" not in said
    else:
        assert ("is open again" in said) is ("notes" in fields)


@pytest.mark.parametrize("change", [
    {"status": "replayed"}, {"status": None}, {"entities": None}, {"entities": []}, {"entities": [None]}, {"entities": [{"entity_id": OTHER, "observation_count": 3}]},
    {"entities": [{"entity_id": TASK}]}, {"entities": [{"entity_id": TASK, "observation_count": "3"}]}, {"entities": [{"entity_id": TASK, "observation_count": True}]},
    {"entities": [{"entity_id": TASK, "observation_count": 3}] * 2}])
def test_without_a_sure_version_of_its_own_closing_nothing_is_taken_back(change):
    """The client sends a request again if its answer was lost. That answer shows the task as it is by then."""
    store = Writable()

    def answer(body):
        store.links.remove(("PART_OF", OTHER, PLAN))
        store.answers.clear()
        return {**store.read("POST", "/corrections/transaction", body), **change}
    store.answers["/corrections/transaction"] = answer
    said = attempt(store)
    assert store.writes.count("/corrections/transaction") == 1 and store.tasks[TASK]["status"] == "done"
    assert "may still be closed" in said and "set its status to pending and its completed_date to nothing" in said


@pytest.mark.parametrize("status", ["pending", "blocked", "in_progress"])
def test_the_closing_says_which_status_it_expects(status):
    store = Writable(status=status)
    complete(store)
    assert [one["expected_snapshot"] for one in store.calls[[path for path, _ in store.calls].index("/corrections/transaction")][1]["entities"]] == [{"status": status}, {"status": "pending"}]


def test_a_second_next_task_that_appears_meanwhile_stops_the_closing():
    store = Writable()

    def appear(at):
        if store.writes.count("/create_relationship") == 2 and SECOND not in store.tasks:
            store.tasks[SECOND] = {"title": "Another", "status": "pending"}
            store.links.append(("FOLLOWS", SECOND, TASK))
    store.after = appear
    refused(store, "more than one task follows")
    assert store.tasks[TASK]["status"] == "pending"


@pytest.mark.parametrize("rule", ["weekly", SKIP])
@pytest.mark.parametrize("later", [TODAY, LATER])
def test_a_next_task_that_was_stored_without_its_notes_closes_nothing_until_the_day_is_back(rule, later):
    """The notes hold the day on which this began. Neotoma takes the store but loses them: no later run may put its own day there."""
    store = Writable(recurrence=rule)
    store.after = lambda _at: store.tasks.get(OTHER, {}).pop("notes", None)
    refused(store, "do not say on which day")
    store.after = None
    for day in (TODAY, later, later):
        error = refused(store, f"it is the day on which {OTHER} was created", day)
        assert store.tasks[TASK]["status"] == "pending" and not store.tasks[TASK].get("completed_date")
        assert store.tasks[OTHER]["due_date"] == "2027-01-15" and "due date" not in error, "the schedule is not the way to repair this"
    store.write(OTHER, notes=f"Next occurrence after {TASK}. Closing day: 2027-01-09.")
    complete(store, later)
    finished(store)


@pytest.mark.parametrize("field, value", [("status", "declined"), ("completed_date", None), ("completed_date", "2027-01-08")])
def test_a_closing_that_reads_back_differently_is_not_reported_as_done(field, value):
    store = Writable()
    whole = store.request

    def request(method, path, body=None):
        answer = whole(method, path, body)
        if path == "/corrections/transaction":
            store.tasks[TASK][field] = value
        return answer
    store.request = request
    refused(store, f"{TASK} was not read back as closed")


@pytest.mark.parametrize("path", ["/store", "/create_relationship", "/corrections/transaction"])
def test_a_write_that_is_answered_but_did_not_happen_is_not_reported_as_done(path):
    store = Writable()
    store.answers[path] = {"success": True, "replayed": False, "entities": [{"entity_id": OTHER, "entity_type": "task"}]}
    if path == "/store":  # the task that was named is not there
        with pytest.raises(NeotomaRequestError):
            complete(store)
        said = ""
        store.links = [link for link in store.links if OTHER not in link]
    else:
        said = refused(store, "un the command again")
    assert store.tasks[TASK]["status"] == "pending" and "is closed" not in said
    store.answers.clear()
    complete(store)
    finished(store)


@pytest.mark.parametrize("answer", [{}, {"entities": []}, {"entities": [{}]}, {"entities": [{"entity_id": "ent_1"}]}, {"entities": [None]}, {"entities": "text"},
                                    {"entities": [{"entity_id": TASK}]}, {"entities": [{"entity_id": OTHER}, {"entity_id": SECOND}]}])
def test_a_created_task_without_an_id_of_its_own_is_refused(answer):
    store = Writable()
    store.answers["/store"] = answer
    refused(store, "not created as a task of its own")
    assert store.writes == []


def test_a_next_task_that_was_deleted_after_it_was_created_is_named_with_a_way_out():
    """The key for this task is used up, so running the command again cannot create another one."""
    for linked, today, words in ((False, TODAY, f"{OTHER} was created as the next task of {TASK} already"), (False, LATER, f"a task was created as the next task of {TASK} already"), (True, LATER, "Restore it, or take away its FOLLOWS link")):
        store = Writable(recurrence=SKIP)
        store.answers["/corrections/transaction"] = {}
        refused(store, "not read back as closed")
        store.answers.clear()
        gone = store.tasks.pop(OTHER)
        if not linked:
            store.links.remove(("FOLLOWS", OTHER, TASK))
        for _ in range(2):
            refused(store, words, today)
            assert store.tasks[TASK]["status"] == "pending" and OTHER not in store.tasks
        store.tasks[OTHER] = gone
        complete(store, today)
        finished(store)


def test_a_next_task_that_lost_its_signs_is_found_again_when_it_is_linked():
    store = Writable()
    store.answers["/corrections/transaction"] = {}
    refused(store, "not read back as closed")
    store.answers.clear()
    store.links.remove(("FOLLOWS", OTHER, TASK))
    store.tasks[OTHER].update(title="Another title", notes="private note")
    for today in (TODAY, LATER):
        refused(store, f"restore it, or link it with FOLLOWS to {TASK}", today)
        assert not store.following()  # what a person took away is not put back
    store.links.append(("FOLLOWS", OTHER, TASK))
    refused(store, "do not say on which day")
    store.tasks[OTHER].update(title="Water the plants", notes=NOTE)
    complete(store)
    finished(store)


@pytest.mark.parametrize("title", ["Water the plants", "WATER the plants"])
def test_a_task_that_was_once_created_with_the_same_title_and_date_gives_way_to_another_title(title):
    """Neotoma knows a task by the title and date that it was created with, also after both have changed or the task was deleted."""
    store = Writable()
    store.born[(title.lower(), "2027-01-15")] = TASK
    for _ in range(2):
        refused(store, f"change the title of {TASK} a little")
        assert list(store.tasks) == [TASK] and store.tasks[TASK]["status"] == "pending"
    store.write(TASK, title="Water the plants on Fridays")
    complete(store)
    assert store.tasks[finished(store)]["title"] == "Water the plants on Fridays"


def test_a_task_that_was_opened_again_can_be_closed_again():
    store = Writable()
    complete(store)
    store.write(TASK, status="pending")
    complete(store, LATER, done=False)
    finished(store, "declined")


@pytest.mark.parametrize("repeated", [True, None])
def test_a_store_that_may_be_a_repeat_is_not_taken_for_a_new_task(repeated):
    """The client sends a request again if its answer was lost. The task is there then, and the next run finds it."""
    store = Writable()

    def lost(body):
        store.answers.clear()
        return {**store.read("POST", "/store", body), "replayed": repeated}
    store.answers["/store"] = lost
    refused(store, f"{OTHER} was created as the next task of {TASK} already")
    complete(store)
    assert finished(store) == OTHER


@pytest.mark.parametrize("bad", [{"observation_count": None}, {"observation_count": "3"}, {"observation_count": True}, {"entity_id": SECOND}, {"snapshot": None}, {"snapshot": {}}])
def test_a_task_that_cannot_be_read_back_is_not_closed(bad):
    store = Writable(recurrence=ENDED)
    reads = []

    def read(body):
        reads.append(1)
        return {**store.read("GET", f"/entities/{TASK}", None), **(bad if len(reads) == 2 else {})}
    store.answers[f"/entities/{TASK}"] = read
    refused(store, "was not read back as a task")
    assert store.tasks[TASK]["status"] == "pending"


def lost_answer(store, error, effect=lambda: None):
    """Neotoma closes the task, but this is all that arrives."""
    def answer(body):
        store.answers.clear()
        store.read("POST", "/corrections/transaction", body)
        effect()
        raise error
    store.answers["/corrections/transaction"] = answer


@pytest.mark.parametrize("error", ERRORS, ids=lambda error: f"{type(error).__name__} {getattr(error, 'status', '')}")
def test_a_closing_whose_answer_is_lost_is_checked_like_any_other(error):
    store = Writable()
    lost_answer(store, error)
    assert f"{TASK} is closed as done" in complete(store)
    assert finished(store)
    for change, _ in LINKS.values():
        store = Writable()
        store.gone = {}
        lost_answer(store, error, lambda: change(store))
        said = attempt(store)
        assert said.startswith("the closing had no usable answer: ") and f"{TASK} may still be closed" in said
        assert store.tasks[TASK]["status"] == "done" and store.writes.count("/corrections/transaction") == 1, "nobody can tell whose closing that is"


@pytest.mark.parametrize("error", ERRORS, ids=lambda error: f"{type(error).__name__} {getattr(error, 'status', '')}")
def test_a_closing_that_fails_without_an_effect_leaves_this_task_open(error):
    store = Writable()

    def fail(body):
        raise error
    store.answers["/corrections/transaction"] = fail
    said = attempt(store)
    assert command.reason(error) in said and f"{TASK} was not read back as closed" in said and "Run the command again" in said
    assert store.tasks[TASK]["status"] == "pending"
    store.answers.clear()
    complete(store)
    assert finished(store)


@pytest.mark.parametrize("path", ["/store", "/create_relationship"])
@pytest.mark.parametrize("status", [400, 403, 404, 500, 503])
def test_any_other_answer_of_the_server_is_passed_on(path, status):
    store = Writable()

    def fail(body):
        raise NeotomaRequestError(status, "private text")
    store.answers[path] = fail
    with pytest.raises(NeotomaRequestError):
        complete(store)
    assert store.tasks[TASK]["status"] == "pending"


@pytest.mark.parametrize("error, words", [
    (command.Refused("the reason"), "Refused: the reason"), (RecurrenceError("the rule"), "Refused: the rule"), (NeotomaConfigError("not set"), "Refused: not set"),
    (command.routing.OperatorIdentityUnavailable("no profile"), "Refused: no profile"), (NeotomaRequestError(500, "private text"), "HTTP 500"),
    (TimeoutError("private text"), "TimeoutError"), (ValueError("private text"), "ValueError"), (TypeError("private text"), "TypeError"), (AttributeError("private text"), "AttributeError")])
def test_the_command_ends_with_1_and_names_the_reason_without_private_text(monkeypatch, capsys, error, words):
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(command, "complete", fail)
    assert command.main([TASK, "--apply"]) == 1
    said = capsys.readouterr()
    assert words in said.err and "private" not in said.err and not said.out
    assert ("may be open or closed. Run the command again" in said.err) is (not said.err.startswith("Refused"))


@pytest.mark.parametrize("flags, apply, done", [([], False, True), (["--apply"], True, True), (["--not-done"], False, False), (["--apply", "--not-done"], True, False)])
def test_the_command_passes_on_what_it_was_told(monkeypatch, flags, apply, done):
    calls = []
    monkeypatch.setattr(command, "complete", lambda task, **options: calls.append((task, options)))
    assert command.main([TASK, *flags]) == 0
    assert calls == [(TASK, {"today": date.today(), "done": done, "apply": apply})]
