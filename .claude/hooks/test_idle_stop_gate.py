"""Behavioral tests for the assigned-role Stop gate. The fake server applies the real filters."""

import contextlib
import io
import itertools
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _session_integrity as si  # noqa: E402
import idle_stop_gate as gate  # noqa: E402

OWNER = "Payments lead session"
TODAY = datetime.now(gate.ZoneInfo("Europe/Madrid")).date()
MOVE = "Owned tasks still need movement:"
UNKNOWN = "Owned task state is unknown:"


def task(identifier="ent_task1", **changes):
    snapshot = {"title": "Move review", "assigned_to": OWNER, "status": "in_progress",
                "blocked_reason": ""}
    snapshot.update(changes)
    return {"entity_id": identifier, "snapshot": snapshot}


def matches(row, filters):
    for name, rule in filters.items():
        value = row["snapshot"].get(name)
        if rule["op"] == "eq":
            keep = value == rule["value"]
        elif rule["op"] == "in":
            keep = value in rule["value"]
        elif rule["op"] == "lte":
            keep = value is not None and str(value) <= rule["value"]
        elif rule["op"] == "gt":
            keep = value is not None and str(value) > rule["value"]
        else:
            raise AssertionError(rule["op"])
        if not keep:
            return False
    return True


class GateCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch.object(si, "state_dir", return_value=Path(tmp.name))
        state.start()
        self.addCleanup(state.stop)
        self.role_path = si.state_path("session-one-role")
        self.receipt = si.state_path("session-one-idle-stop")
        self.role_record()

    def role_record(self, role="Payments lead", **extra):
        self.role_path.write_text(json.dumps({
            "session_id": "session-one", "role": role,
            "record": "ent_0123456789abcdef01234567", **extra,
        }))

    def stop(self, rows=(), *, event=None, change=None,
             credentials=("https://example.test", "opaque")):
        """One stop event. `change(body, reply)` may damage a reply. Returns code and reason."""
        self.bodies = []

        def server(request):
            self.assertEqual(request.full_url, "https://example.test/entities/query")
            body = json.loads(request.data)
            self.bodies.append(body)
            if isinstance(rows, Exception):
                raise rows
            found = [row for row in rows if matches(row, body["snapshot_filters"])]
            at = body["offset"]
            reply = {"entities": found[at:at + body["limit"]], "total": len(found), "offset": at}
            return change(body, reply) if change else reply

        out = io.StringIO()
        self.err = io.StringIO()
        given = {"session_id": "session-one", **event} if isinstance(event, dict) else event
        with patch.object(gate, "read_hook_input",
                          return_value={"session_id": "session-one"} if event is None else given), \
             patch.object(gate, "neotoma_credentials", return_value=credentials), \
             patch.object(gate, "_read_json", side_effect=server), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(self.err):
            code = gate.main()
        return code, json.loads(out.getvalue())["reason"] if out.getvalue() else ""

    def assert_refused(self, start, rows=(), **kwargs):
        code, reason = self.stop(rows, **kwargs)
        self.assertEqual(code, 2, reason)
        self.assertTrue(reason.startswith(start), reason)
        event = kwargs.pop("event", None)
        if event is None or isinstance(event, dict):
            retry = {**(event or {}), "stop_hook_active": True}
            self.assertEqual(self.stop(rows, event=retry, **kwargs)[0], 0)
            self.assertEqual(self.bodies, [])
        return reason

    def assert_allowed(self, rows=(), **kwargs):
        self.assertEqual(self.stop(rows, **kwargs), (0, ""))


class TaskRules(GateCase):
    def test_every_startable_state_refuses_when_due_and_names_the_task(self):
        for status in gate.READY:
            for days, refused in ((-3, True), (0, True), (1, False)):
                with self.subTest(status=status, days=days):
                    self.receipt.unlink(missing_ok=True)
                    due = (TODAY + timedelta(days=days)).isoformat()
                    rows = [task(status=status, due_date=due)]
                    if refused:
                        self.assertIn(f"ent_task1 (due {due})", self.assert_refused(MOVE, rows))
                    else:
                        self.assert_allowed(rows)
            self.assert_allowed([task(status=status)])

    def test_a_due_date_that_is_no_calendar_day_refuses_on_every_turn(self):
        year = TODAY.year
        for due in ("2026-02-30", "2025-13-01", "2026-1-5", f"{year - 1}1231", "01/01/2020", "", 7, "2026-01-05T09:00",
                    "soon", "31/12/2020", f"{year}-9-1", f"{year}/01/01", f"{year}-99-99", f"{year + 1}-02-30",
                    "\uff12\uff10\uff12\uff16-01-01", {"day": 1}, "9999-12-31"):
            with self.subTest(due=due):
                rows = [task("ent_held", blocked_reason="held"), task(status="open", due_date=due)]
                for _ in range(2):
                    self.assertIn("due date", self.assert_refused(UNKNOWN, rows))
                self.assert_allowed([task(status="done", due_date=due)])

    def test_a_recent_refusal_does_not_hide_an_unreadable_due_date(self):
        self.assert_refused(MOVE, [task()])
        self.assert_refused(UNKNOWN, [task(), task("ent_odd", status="open", due_date="soon")])

    def test_later_days_up_to_the_same_day_three_years_on_allow(self):
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(*day, 12, tzinfo=tz)

        for day, last, over in (
                ((2026, 12, 28), "2029-12-28", "2029-12-29"),  # crosses 29 February 2028
                ((2028, 3, 1), "2031-03-01", "2031-03-02"),  # crosses none
                ((2028, 2, 29), "2031-02-28", "2031-03-01"),
                ((2025, 2, 28), "2028-02-28", "2028-02-29")):
            first = (date(*day) + timedelta(days=1)).isoformat()
            with self.subTest(day=day), patch.object(gate, "datetime", Clock):
                self.assert_allowed([task(status="open", due_date=due) for due in (first, last)])
                self.assert_refused(UNKNOWN, [task(status="open", due_date=over)])

    def test_work_in_progress_refuses_whatever_its_due_date(self):
        for due in (None, "2099-01-01", "later"):
            with self.subTest(due=due):
                self.receipt.unlink(missing_ok=True)
                self.assertIn("ent_task1 (in progress)",
                              self.assert_refused(MOVE, [task(due_date=due)]))

    def test_resting_states_allow(self):
        self.assert_allowed([task(f"ent_{state}", status=state, due_date="2020-01-01")
                             for state in gate.RESTING])

    def test_a_state_outside_the_lists_refuses_on_every_turn(self):
        resting = task("ent_done", status="done")
        for state in ("someday", "In_Progress", "", None):
            with self.subTest(state=state):
                rows = [resting, task(status=state)]
                for _ in range(2):
                    reason = self.assert_refused(UNKNOWN, rows)
                    self.assertIn("owns 2 tasks and 1 of them", reason)

    def test_a_recent_refusal_does_not_hide_a_state_outside_the_lists(self):
        self.assert_refused(MOVE, [task()])
        self.assert_refused(UNKNOWN, [task(), task("ent_odd", status="someday")])

    def test_state_lists_cover_the_task_lifecycle_once(self):
        every = gate.WORKING + gate.READY + gate.RESTING
        # Values found on real tasks that TaskStatus does not name.
        self.assertLessEqual({"open", "pending", "proposed", "ready", "requested", "scheduled", "todo"},
                             set(gate.READY))
        self.assertLessEqual({"approved", "awaiting_review", "deferred", "in_review", "on_hold", "parked",
                              "queued", "review", "waiting"}, set(gate.RESTING))
        self.assertEqual(len(every), len(set(every)))
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        try:
            from lib.daemon_runtime import task_lifecycle
        except ImportError as exc:
            self.skipTest(f"task_lifecycle needs {exc.name}")
        known = {state.value for state in task_lifecycle.TaskStatus}
        self.assertLessEqual(known | set(task_lifecycle._STATUS_SYNONYMS), set(every))
        for state in gate.WORKING + gate.READY:
            self.assertFalse(task_lifecycle.is_terminal(state))

    def test_only_a_visible_blocker_exempts(self):
        for value in ("Waiting on input", "café", "مرحبا", "नमस्ते", "😀"):
            with self.subTest(value=value):
                self.assert_allowed([task(blocked_reason=value)])
        for value in (None, "", "\u200b\u2060\n\u00a0", "\u0301", "\u115f", "\u1160",
                      "\u2800", "\u3164", "\uffa0"):
            with self.subTest(value=repr(value)):
                self.receipt.unlink(missing_ok=True)
                self.assert_refused(MOVE, [task(blocked_reason=value)])

    def test_a_watcher_or_a_decision_card_does_not_exempt(self):
        self.assert_refused(MOVE, [task(notes="watcher_id: ent_watch1",
                                        decision_request="ent_111111111111111111111111")])

    def test_names_three_tasks_and_counts_the_others(self):
        reason = self.assert_refused(MOVE, [task(f"ent_task{i}") for i in range(5)])
        self.assertIn("ent_task2", reason)
        self.assertNotIn("ent_task3", reason)
        self.assertIn("and 2 others", reason)

    def test_owner_without_tasks_refuses_on_every_turn(self):
        for _ in range(2):
            self.assertIn(OWNER, self.assert_refused(
                "No task is assigned to", [task(assigned_to="Other lead session")]))


class OneRefusal(GateCase):
    """A turn is refused once, so nothing that was found may be left for a second refusal."""

    def test_one_refusal_names_everything_that_was_found(self):
        found = {
            "ent_task1 (in progress)": task(),
            "ent_due (due 2026-01-05)": task("ent_due", status="open", due_date="2026-01-05"),
            "the due date of ent_early": task("ent_early", status="open", due_date="2026-02-30"),
            "have a status this gate knows": task("ent_state", status="someday"),
            "or is over three years away": task("ent_later", status="open", due_date="soon"),
        }
        for size in range(2, len(found) + 1):
            for names in itertools.combinations(found, size):
                with self.subTest(names=names):
                    self.receipt.unlink(missing_ok=True)
                    rows = [found[name] for name in names]
                    moving = [name for name in names if name.startswith("ent_")]
                    unknown = [name for name in names if name not in moving]
                    reason = self.assert_refused(UNKNOWN if unknown else MOVE, rows)
                    for name in names:
                        self.assertIn(name, reason)
                    # The tasks were named, so only the unknowns come back within four hours.
                    if unknown:
                        reason = self.assert_refused(UNKNOWN, rows)
                        self.assertNotIn(MOVE, reason)
                        for name in unknown:
                            self.assertIn(name, reason)
                    else:
                        self.assert_allowed(rows)

    def test_many_unreadable_dates_are_counted(self):
        reason = self.assert_refused(UNKNOWN, [
            task(f"ent_odd{i}", status="open", due_date="2026-02-30") for i in range(5)])
        self.assertIn("ent_odd2", reason)
        self.assertNotIn("ent_odd3", reason)
        self.assertIn("2 others", reason)


class TimeLimit(unittest.TestCase):
    """The real hook in its own process, against servers that never finish an answer."""

    def test_a_server_that_never_finishes_cannot_hold_the_session(self):
        slow_body = b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n"
        for name, start, drip in (("silent", b"", b""), ("body", slow_body, b" "),
                                  ("headers", b"HTTP/1.1 200 OK\r\n", b"X-A: b\r\n")):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as root, \
                 socket.create_server(("127.0.0.1", 0)) as listener:
                done = threading.Event()

                def serve(listener=listener, start=start, drip=drip, done=done):
                    connection, _ = listener.accept()
                    with connection, contextlib.suppress(OSError):
                        connection.recv(65536)
                        connection.sendall(start)
                        while not done.wait(0.1):
                            connection.sendall(drip)

                server = threading.Thread(target=serve, daemon=True)
                server.start()
                folder = Path(root, ".claude", ".session_state")
                folder.mkdir(parents=True)
                env = {**os.environ, "CLAUDE_PROJECT_DIR": root, "NEOTOMA_BEARER_TOKEN": "opaque",
                       "NEOTOMA_BASE_URL": f"http://127.0.0.1:{listener.getsockname()[1]}"}
                with patch.dict(os.environ, env):
                    si.state_path("session-one-role").write_text(json.dumps({
                        "session_id": "session-one", "role": "Payments lead",
                        "record": "ent_0123456789abcdef01234567"}))
                began = time.monotonic()
                try:
                    result = subprocess.run(
                        [sys.executable, "-c",
                         f"import sys; sys.path.insert(0, {str(Path(gate.__file__).parent)!r})\n"
                         "import idle_stop_gate as gate\ngate._HOOK_SECONDS = 1\nsys.exit(gate.main())"],
                        input='{"session_id": "session-one"}', env=env, text=True,
                        capture_output=True, timeout=15)
                finally:
                    done.set()
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("1-second hook limit exceeded", json.loads(result.stdout)["reason"])
                self.assertLess(time.monotonic() - began, 4.5)
        self.assertEqual(gate._HOOK_SECONDS, 20)


class Reads(GateCase):
    def setUp(self):
        super().setUp()
        self.assertLessEqual(2 * -(-gate._MAX_ROWS // gate._LIMIT) + 4, 8)  # reads in the worst case
        small = patch.object(gate, "_LIMIT", 25)
        small.start()
        self.addCleanup(small.stop)

    def test_all_pages_are_read_in_a_fixed_order(self):
        rows = [task(f"ent_held{i:02}", blocked_reason="held") for i in range(55)]
        rows += [task(f"ent_later{i:03}", status="open", due_date="2099-01-01") for i in range(283)]
        rows.append(task("ent_last"))
        self.assertIn("ent_last (in progress)", self.stop(rows)[1])
        self.assertEqual([(b["limit"], b["offset"]) for b in self.bodies],
                         [(1, 0), (25, 0), (25, 25), (25, 50), (25, 0), (1, 0), (1, 0), (1, 0)])
        for body in self.bodies:
            self.assertEqual(body["sort_by"], "entity_id")
            self.assertEqual(body["snapshot_filters"]["assigned_to"], {"op": "eq", "value": OWNER})

    def test_an_unclear_reply_refuses_on_every_turn(self):
        held = [task(f"ent_task{i:02}", blocked_reason="held") for i in range(30)]

        def without(name):
            return lambda body, reply: {k: v for k, v in reply.items() if k != name}

        def on_page(at, **values):
            return lambda body, reply: (
                {**reply, **values} if body["limit"] > 1 and body["offset"] == at else reply)

        def on_count(**values):
            return lambda body, reply: {**reply, **values} if body["limit"] == 1 else reply

        cases = {
            "no offset": without("offset"),
            "no offset on a first page": lambda body, reply: (
                without("offset")(body, reply) if body["limit"] > 1 and not body["offset"] else reply),
            "no total": without("total"), "no rows": without("entities"),
            "wrong first offset": on_page(0, offset=25), "wrong offset": on_page(25, offset=0),
            "true as offset": on_page(0, offset=False),
            "short page": on_page(25, entities=[]), "changed total": on_page(25, entities=held[25:29], total=29),
            "repeated row": on_page(25, entities=held[:5]),
            "unreadable row": on_page(25, entities=[None] * 5),
            "row without id": on_page(25, entities=[{"snapshot": {}}] * 5),
            "count without a row": on_count(entities=[]),
            "text as count": on_count(total="30"), "negative count": on_count(entities=[], total=-1),
        }
        for name, change in cases.items():
            with self.subTest(name=name):
                for _ in range(2):
                    self.assert_refused(UNKNOWN, held, change=change)
        self.assert_allowed(held)

    def test_more_than_200_rows_are_unknown(self):
        held = [task(f"ent_task{i:03}", blocked_reason="held") for i in range(201)]
        self.assertIn("200-row query limit", self.assert_refused(UNKNOWN, held))
        self.assert_allowed(held[:200])

    def test_a_row_that_does_not_fit_the_filter_is_unknown(self):
        def answer(row):
            return lambda body, reply: (
                {"entities": [row], "total": 1, "offset": 0}
                if "due_date" in body["snapshot_filters"] else reply)

        day = TODAY.isoformat()
        for name, row in {
            "owner": task(status="open", due_date=day, assigned_to="Other lead session"),
            "state": task(status="done", due_date=day), "no due date": task(status="open"),
            "not a date": task(status="open", due_date="01/01/2020"),
            "later": task(status="open", due_date="2099-01-01"),
            "blocker": task(status="open", due_date=day, blocked_reason=7),
            "no snapshot": {"entity_id": "ent_task1"},
            "list snapshot": {"entity_id": "ent_task1", "snapshot": []},
            "nested list": {"entity_id": "ent_task1", "snapshot": {"snapshot": []}},
        }.items():
            with self.subTest(name=name):
                self.assert_refused(UNKNOWN, [task(status="done")], change=answer(row))

    def test_a_failed_read_refuses_on_every_turn(self):
        for _ in range(3):
            self.assert_refused(UNKNOWN, OSError("offline"))

    def test_missing_or_malformed_credentials_refuse_on_every_turn(self):
        for credentials in (("", ""), ("https://example.test", "\n"),
                            ("not-a-url", "opaque"), ("https://[", "opaque")):
            with self.subTest(credentials=credentials):
                for _ in range(2):
                    self.assert_refused(UNKNOWN, [task()], credentials=credentials)

    def test_response_size_limit(self):
        request = gate.urllib.request.Request("https://example.test/entities/query")
        for size, accepted in ((gate._MAX_BYTES - 10, True), (gate._MAX_BYTES + 1, False)):
            raw = json.dumps({"x": "y" * (size - 9)}).encode()
            opener = unittest.mock.MagicMock()
            opener.open.return_value.__enter__.return_value.read.side_effect = lambda n, raw=raw: raw[:n]
            with self.subTest(size=size), \
                 patch.object(gate.urllib.request, "build_opener", return_value=opener) as build:
                if accepted:
                    gate._read_json(request)
                else:
                    with self.assertRaisesRegex(ValueError, "4 MB response limit"):
                        gate._read_json(request)
                build.assert_called_with(si._NoRedirectHandler)
                self.assertLessEqual(opener.open.call_args.kwargs["timeout"], 5)


class Receipts(GateCase):
    def test_same_tasks_pass_for_four_hours_and_a_new_task_refuses(self):
        first, second = task(), task("ent_task2")
        self.assertEqual(self.stop([first])[0], 2)
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
        self.assert_allowed([first])
        self.assert_refused(MOVE, [first, second])
        self.assert_allowed([second])
        now = gate.time.time()
        with patch.object(gate.time, "time", return_value=now + 5 * 3600):
            self.assert_refused(MOVE, [first])

    def test_receipt_holds_for_its_session_role_and_owner_only(self):
        rows = [task(), task("ent_other", assigned_to="Other lead session")]
        self.assertEqual(self.stop(rows)[0], 2)
        for change in ({"role": "Payments desk", "task_owner": OWNER}, {"task_owner": "Other lead session"}):
            with self.subTest(change=change):
                self.role_record(**change)
                self.assert_refused(MOVE, rows)
        self.role_record()
        self.receipt.unlink()
        self.stop(rows)
        state = json.loads(self.receipt.read_text())
        self.receipt.write_text(json.dumps({**state, "session_id": "session-two"}))
        self.assert_refused(MOVE, rows)

    def test_an_unreadable_receipt_never_allows_named_work(self):
        good = {"session_id": "session-one", "role": "Payments lead", "owner": OWNER,
                "task_ids": ["ent_task1"], "at": gate.time.time()}
        for text in ("{", "[]", "7", json.dumps({**good, "at": gate.time.time() + 60}),
                     json.dumps({**good, "at": True}), json.dumps({**good, "task_ids": "ent_task1"}),
                     json.dumps({k: v for k, v in good.items() if k != "owner"})):
            with self.subTest(text=text[:40]):
                self.receipt.write_text(text)
                self.assert_refused(MOVE, [task()])
        self.receipt.write_text(json.dumps(good))
        self.assert_allowed([task()])

    def test_a_receipt_that_cannot_be_written_still_refuses(self):
        with patch.object(gate.tempfile, "mkstemp", side_effect=OSError("full")):
            for _ in range(2):
                self.assert_refused(MOVE, [task()])


class Roles(GateCase):
    def test_role_spellings_are_gated(self):
        for role in ("Payments lead\n", "\nPayments lead", "\u200b\nPayments lead", "Payments lead\u200b",
                     "  Payments \t lead  ", "PAYMENTS LEAD", "Payments-lead", "Payments lead.", "Lead",
                     "Payments desk"):
            with self.subTest(role=repr(role)):
                self.receipt.unlink(missing_ok=True)
                self.role_record(role, task_owner=OWNER)
                self.assert_refused(MOVE, [task()])

    def test_exempt_other_and_absent_roles_allow_without_a_read(self):
        for role in ("Decisions desk", "decisions desk\n", "Swarm coordinator", "builder",
                     "lead builder", "helpdesk", "Trial leader",
                     "A paragraph describing the lead and all of its duties in full detail, lead"):
            with self.subTest(role=role):
                self.role_record(role)
                self.assert_allowed([task()])
                self.assertEqual(self.bodies, [])
        self.assertEqual(len(self.err.getvalue().splitlines()), 1)
        self.role_path.unlink()
        self.assert_allowed([task()])

    def test_owner_is_the_role_plus_session_or_the_exact_task_owner(self):
        self.role_record("  Payments \t lead  ")
        self.assert_refused(MOVE, [task()])
        for owner in ("theodore session", " Payments lead session "):
            with self.subTest(owner=owner):
                self.role_record(task_owner=owner)
                self.assert_refused(MOVE, [task(assigned_to=owner)])
                self.stop([task(assigned_to=owner)])
                self.assertEqual({b["snapshot_filters"]["assigned_to"]["value"] for b in self.bodies}, {owner})
                self.assert_refused("No task is assigned to", [task(assigned_to=owner.strip() + "x")])

    def test_an_invalid_role_record_is_unknown(self):
        good = {"session_id": "session-one", "role": "Payments lead",
                "record": "ent_0123456789abcdef01234567"}
        for text in ("{", "[]", json.dumps({**good, "session_id": "session-two"}),
                     json.dumps({**good, "role": "\u200b\u2060"}), json.dumps({**good, "role": 7}),
                     json.dumps({**good, "record": "ent_1"}), json.dumps({**good, "task_owner": " "}),
                     json.dumps({**good, "task_owner": "a\nb"}), json.dumps({**good, "x": "y" * 5000})):
            with self.subTest(text=text[:60]):
                self.role_path.write_text(text)
                self.assertIn("role record", self.assert_refused(UNKNOWN, [task()]))
                self.assertEqual(self.bodies, [])

    @unittest.skipIf(os.geteuid() == 0, "root may search any folder")
    def test_a_role_folder_that_cannot_be_searched_is_unknown(self):
        folder = self.role_path.parent
        for mode in (0o000, 0o600):
            with self.subTest(mode=oct(mode)):
                folder.chmod(mode)
                try:
                    code, reason = self.stop([task()])
                finally:
                    folder.chmod(0o700)
                self.assertEqual(code, 2)
                self.assertTrue(reason.startswith(UNKNOWN))

    def test_an_event_without_a_session_is_unknown_while_role_records_exist(self):
        events = ({"session_id": None}, {"session_id": ""}, {"session_id": 42}, [])
        for event in events:
            with self.subTest(event=event):
                self.assert_refused(UNKNOWN, [task()], event=event)
        with patch.object(si, "state_dir", side_effect=OSError("unreadable")):
            self.assertEqual(self.stop(event=[])[0], 2)
        self.role_path.unlink()
        for event in events:
            with self.subTest(event=event, records=False):
                self.assert_allowed([task()], event=event)
                self.assertIn("no role records found", self.err.getvalue())

    def test_an_event_that_cannot_be_read_is_unknown_while_role_records_exist(self):
        for expected in (2, 0):
            with patch.object(gate, "read_hook_input", side_effect=RuntimeError("bad event")), \
                 contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(gate.main(), expected)
            self.role_path.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
