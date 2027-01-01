"""Behavioral tests for the assigned-role Stop gate. The fake server applies the real filters."""

import contextlib
from datetime import timedelta
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _session_integrity as si  # noqa: E402
import idle_stop_gate as gate  # noqa: E402

OWNER = "Payments lead session"
MOVE = "Owned tasks in progress still need movement:"
IDLE = "Runnable high-priority work needs dispatch:"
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
            keep = isinstance(value, str) and value <= rule["value"]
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
        self.audit = []
        audit = patch.object(si, "emit_harness_event_raw", side_effect=lambda *a, **k: self.audit.append((a, k)))
        audit.start()
        self.addCleanup(audit.stop)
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
        asked = set()

        def server(base, bearer, body):
            asked.add((base, bearer))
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
             patch.object(gate, "_ask", side_effect=server), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(self.err):
            code = gate.main()
        self.output = json.loads(out.getvalue()) if out.getvalue() else {}
        self.assertLessEqual(asked, {credentials})  # checked here: the gate would swallow a failure inside the server
        return code, self.output.get("reason", "")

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

    def assert_read_failed(self, rows=(), **kwargs):
        code, reason = self.stop(rows, **kwargs)
        self.assertEqual((code, reason), (0, ""))
        self.assertTrue(si.state_path("idle-stop-read-failures").read_text().splitlines())


class TaskRules(GateCase):
    def test_failed_reads_announce_once_per_session_and_cause(self):
        failures = (
            (TimeoutError("slow read"), "timeout"),
            (urllib.error.HTTPError("https://example.test", 502, "bad gateway", {}, None), "http"),
        )
        for error, cause in failures:
            with self.subTest(cause=cause):
                code, reason = self.stop(error)
                self.assertEqual((code, reason), (0, ""))
                self.assertIn("turn was allowed", self.output["systemMessage"])
                self.assertEqual(self.stop(error), (0, ""))
                self.assertNotIn("systemMessage", self.output)
        notices = json.loads(self.receipt.read_text())["read_notices"]
        self.assertEqual(set(notices), {"timeout", "http"})

    def test_failed_reads_announce_once_across_role_and_owner_changes(self):
        self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
        self.assertIn("turn was allowed", self.output["systemMessage"])
        self.role_record("Payments desk", task_owner=OWNER)
        self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
        self.assertNotIn("systemMessage", self.output)
        self.assert_refused(MOVE, [task()])
        self.role_record("Payments desk", task_owner="Another owner")
        self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
        self.assertNotIn("systemMessage", self.output)
        self.assertEqual(json.loads(self.receipt.read_text())["read_notices"], ["timeout"])

    def test_failed_reads_announce_once_after_owner_change(self):
        self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
        self.assertIn("turn was allowed", self.output["systemMessage"])
        self.role_record(task_owner="Another owner")
        self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
        self.assertNotIn("systemMessage", self.output)
        self.assertEqual(json.loads(self.receipt.read_text())["read_notices"], ["timeout"])

    def test_two_failures_of_same_cause_emit_one_notice(self):
        messages = []
        for _ in range(2):
            self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
            if "systemMessage" in self.output:
                messages.append(self.output["systemMessage"])
        self.assertEqual(len(messages), 1)
        self.assertIn("turn was allowed", messages[0])

    def test_two_different_failure_causes_emit_two_notices(self):
        for error in (TimeoutError("slow read"), urllib.error.HTTPError(
                "https://example.test", 502, "bad gateway", {}, None)):
            self.assertEqual(self.stop(error), (0, ""))
            self.assertIn("turn was allowed", self.output["systemMessage"])
        self.assertEqual(json.loads(self.receipt.read_text())["read_notices"], ["timeout", "http"])

    def test_new_session_emits_notice_for_same_cause(self):
        self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
        self.assertIn("turn was allowed", self.output["systemMessage"])
        new_session = self.role_path.stem.removesuffix("-role") + "-next"
        role = json.loads(self.role_path.read_text())
        role["session_id"] = new_session
        si.state_path(new_session + "-role").write_text(json.dumps(role))
        self.assertEqual(self.stop(TimeoutError("slow read"), event={"session_id": new_session}), (0, ""))
        self.assertIn("turn was allowed", self.output["systemMessage"])
        self.assertEqual(json.loads(si.state_path(new_session + "-idle-stop").read_text())["read_notices"],
                         ["timeout"])

    def test_unwritable_receipt_announces_on_each_failure(self):
        with patch.object(gate.tempfile, "mkstemp", side_effect=OSError("full")):
            for _ in range(2):
                self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
                self.assertIn("turn was allowed", self.output["systemMessage"])

    def test_unreadable_receipt_announces_again(self):
        self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
        self.receipt.write_text("unreadable")
        self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
        self.assertIn("turn was allowed", self.output["systemMessage"])

    def test_readable_movable_tasks_still_refuse_after_read_failure(self):
        self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
        self.assertIn("turn was allowed", self.output["systemMessage"])
        self.assertEqual(self.stop([task()])[0], 2)
        self.assertTrue(self.output["reason"].startswith(MOVE))

    def test_notice_receipt_write_failure_still_allows_and_announces(self):
        with patch.object(gate.tempfile, "mkstemp", side_effect=OSError("full")):
            self.assertEqual(self.stop(TimeoutError("slow read")), (0, ""))
        self.assertIn("turn was allowed", self.output["systemMessage"])
        self.assertIn("receipt could not be written", self.output["systemMessage"])

    def test_malformed_and_partial_replies_allow_without_refusal(self):
        row = task(blocked_reason="held")
        for change in (
            lambda body, reply: {**reply, "entities": None},
            lambda body, reply: {**reply, "total": 2},
        ):
            with self.subTest(change=change):
                self.receipt.unlink(missing_ok=True)
                self.assertEqual(self.stop([row], change=change), (0, ""))
                self.assertIn("turn was allowed", self.output["systemMessage"])

    def test_later_read_failure_does_not_consume_success_refusal(self):
        def late_timeout(body, reply):
            if body["snapshot_filters"].get("status", {}).get("value") == list(gate.WORKING + gate.OTHER):
                raise TimeoutError("slow read")
            return reply

        self.assertEqual(self.stop([task()], change=late_timeout), (0, ""))
        self.assertIn("turn was allowed", self.output["systemMessage"])
        self.assertIn(MOVE, self.assert_refused(MOVE, [task()]))
        self.assert_allowed([task(blocked_reason="waiting")])

    def test_one_timeout_then_success_uses_the_normal_decision(self):
        attempts = 0

        def delayed(body, reply):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TimeoutError("slow read")
            return reply

        self.assertIn("ent_task1", self.assert_refused(MOVE, [task()], change=delayed))
        self.assertGreaterEqual(attempts, 2)

    def test_two_timeouts_allow_with_visible_notice_and_failure_line(self):
        code, reason = self.stop(TimeoutError("slow read"))
        self.assertEqual((code, reason), (0, ""))
        self.assertIn("timed out twice", self.output["systemMessage"])
        self.assertIn("slow, not down", self.output["systemMessage"])
        lines = si.state_path("idle-stop-read-failures").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("Payments lead", lines[0])
        self.assertIn("timeout", lines[0])
        self.assert_allowed(TimeoutError("slow read"), event={"stop_hook_active": True})

    def test_log_write_failure_remains_visible(self):
        with patch.object(gate.os, "open", side_effect=OSError("full")):
            code, reason = self.stop(TimeoutError("slow read"))
        self.assertEqual((code, reason), (0, ""))
        self.assertIn("local failure log could not be written", self.output["systemMessage"])

    def test_failure_log_keeps_only_last_200_lines(self):
        path = si.state_path("idle-stop-read-failures")
        path.write_text("".join(f"old-{index}\n" for index in range(200)))
        gate._read_failure_notice("Payments lead", TimeoutError("slow read"))
        lines = path.read_text().splitlines()
        self.assertEqual(len(lines), 200)
        self.assertEqual(lines[0], "old-1")
        self.assertIn("Payments lead", lines[-1])

    def test_startable_urgent_task_with_executor_still_counts(self):
        reason = self.assert_refused(IDLE, [task(status="ready", priority="urgent",
                                                executor="ent_worker")])
        self.assertIn("ent_task1", reason)
        self.assertIn("Set status to in_progress", reason)
        self.assertNotIn("in progress", reason)

    def test_low_priority_task_due_tomorrow_does_not_count(self):
        due = (gate.datetime.now(gate.timezone.utc).date() + timedelta(days=1)).isoformat()
        self.assert_allowed([task(status="ready", priority="low", due_date=due)])
        self.assertEqual(len([body for body in self.bodies if "priority" in body["snapshot_filters"]]), 1)
        self.assertFalse(any("due_date" in body["snapshot_filters"] for body in self.bodies))

    def test_large_startable_owner_uses_filtered_pages(self):
        rows = [task(f"ent_task{i:04}", status="ready", priority="low",
                     due_date="2099-01-01") for i in range(1500)]
        rows.append(task("ent_urgent", status="proposed", priority="urgent"))
        code, reason = self.stop(rows)
        self.assertEqual(code, 2, reason)
        self.assertTrue(reason.startswith(IDLE), reason)
        self.assertIn("ent_urgent", reason)
        idle_reads = [body for body in self.bodies if "priority" in body["snapshot_filters"]]
        self.assertEqual(len(idle_reads), 1)
        self.assertTrue(all(body["offset"] == 0 for body in idle_reads))
        self.assertFalse(any(body["snapshot_filters"].get("status", {}).get("value") == list(gate.STARTABLE)
                             and len(body["snapshot_filters"]) == 2 for body in self.bodies))

    def test_proposed_requested_and_scheduled_work_remains_startable(self):
        for state in ("proposed", "requested", "scheduled"):
            with self.subTest(state=state):
                self.receipt.unlink(missing_ok=True)
                self.assertIn(state, self.assert_refused(IDLE, [task(f"ent_{state}", status=state,
                                                                      priority="urgent")]))

    def test_found_work_allows_if_a_later_read_times_out(self):
        def late_timeout(body, reply):
            if body["snapshot_filters"].get("status", {}).get("value") == list(gate.WORKING + gate.OTHER):
                raise TimeoutError("slow read")
            return reply

        code, reason = self.stop([task()], change=late_timeout)
        self.assertEqual((code, reason), (0, ""))
        self.assertIn("timed out twice", self.output["systemMessage"])

    def test_eligible_candidate_on_second_page_refuses(self):
        with patch.object(gate, "_LIMIT", 2):
            rows = [task(f"ent_{i}", status="ready", priority="high", blocked_reason="held")
                    for i in range(2)]
            rows.append(task("ent_eligible", status="ready", priority="high"))
            code, reason = self.stop(rows)
            self.assertEqual(code, 2, reason)
            offsets = [body["offset"] for body in self.bodies if "priority" in body["snapshot_filters"]]
        self.assertIn("ent_eligible", reason)
        self.assertIn(2, offsets)

    def test_candidate_page_cap_allows_as_incomplete(self):
        with patch.object(gate, "_LIMIT", 1):
            rows = [task(f"ent_{i:02}", status="ready", priority="high", blocked_reason="held")
                    for i in range(11)]
            self.assert_allowed(rows)
        self.assertIn("incomplete", self.output["systemMessage"])

    def test_malformed_candidate_page_allows_and_logs(self):
        def malformed(body, reply):
            if "priority" in body["snapshot_filters"]:
                reply["entities"] = [{"entity_id": "ent_task1", "snapshot": "unreadable"}]
            return reply

        code, reason = self.stop([task(status="ready", priority="urgent")], change=malformed)
        self.assertEqual((code, reason), (0, ""))
        self.assertIn("turn was allowed", self.output["systemMessage"])
        lines = si.state_path("idle-stop-read-failures").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("incomplete", lines[0])

    def test_partial_candidate_page_allows_when_next_page_fails(self):
        with patch.object(gate, "_LIMIT", 1):
            rows = [task("ent_first", status="ready", priority="urgent"),
                    task("ent_second", status="ready", priority="urgent")]

            def later(body, reply):
                if "priority" in body["snapshot_filters"] and body["offset"] == 1:
                    raise TimeoutError("slow read")
                return reply

            code, reason = self.stop(rows, change=later)
        self.assertEqual((code, reason), (0, ""))
        self.assertIn("turn was allowed", self.output["systemMessage"])

    def test_candidate_deadline_allows_with_timeout_notice(self):
        def delayed(body, reply):
            if "priority" in body["snapshot_filters"]:
                threading.Event().wait(1)
            return reply

        began = time.monotonic()
        with patch.object(gate, "_HOOK_SECONDS", 0.4):
            code, reason = self.stop([task(status="done")], change=delayed)
        self.assertEqual((code, reason), (0, ""))
        self.assertIn("timed out", self.output["systemMessage"])
        self.assertLess(time.monotonic() - began, 1)

    def test_failed_candidate_filter_leaves_one_failure_line(self):
        def broken(body, reply):
            if "priority" in body["snapshot_filters"]:
                raise TimeoutError("slow read")
            return reply

        self.assert_allowed([task(status="done")], change=broken)
        lines = si.state_path("idle-stop-read-failures").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(all("timeout" in line for line in lines))

    def test_refusal_instruction_sets_the_field_used_for_eligibility(self):
        row = task(status="ready", priority="urgent")
        reason = self.assert_refused(IDLE, [row])
        self.assertIn("blocked_reason", reason)
        self.assertIn("status", reason)
        row["snapshot"]["blocked_reason"] = "Waiting for input"
        self.assert_allowed([row])

    def test_idle_refusal_writes_receipt_without_emitting_event(self):
        code, reason = self.stop([task(status="ready", priority="urgent")])
        self.assertEqual(code, 2, reason)
        self.assertIn(IDLE, reason)
        receipt = json.loads(self.receipt.read_text())
        self.assertEqual(receipt["session_id"], "session-one")
        self.assertEqual(receipt["role"], "Payments lead")
        self.assertIn("idle_at", receipt)
        self.assertEqual(self.audit, [])

    def test_runnable_high_priority_refuses_once(self):
        # Goes red if a ready high-priority task can end the turn.
        rows = [task("ent_task2", title="Second", status="ready", priority="high"),
                task("ent_task1", title="First", status="open", priority="urgent"),
                task("ent_task3", title="Third", status="pending", priority="high"),
                task("ent_task4", title="Fourth", status="todo", priority="high")]
        reason = self.assert_refused(IDLE, rows)
        self.assertIn("First (ent_task1)", reason)
        self.assertLess(reason.index("First"), reason.index("Second"))
        self.assertNotIn("Fourth", reason)
        self.assertIn("Dispatch the first one now", reason)
        self.assert_allowed(rows)

    def test_non_runnable_tasks_allow(self):
        rows = [task("ent_blocked", status="open", priority="urgent", blocked_reason="waiting"),
                task("ent_held", status="awaiting_approval", priority="urgent"),
                task("ent_executing", status="executing", priority="urgent"),
                task("ent_routed", status="routed", priority="urgent"),
                task("ent_low", status="ready", priority="low")]
        self.assert_allowed(rows)
        self.assertEqual(self.audit, [])

    def test_idle_four_hour_window_expires(self):
        row = task(status="queued", priority="high")
        self.assert_refused(IDLE, [row])
        self.assert_allowed([row])
        state = json.loads(self.receipt.read_text())
        self.receipt.write_text(json.dumps({**state, "idle_at": gate.time.time() - gate._REPEAT_SECONDS - 1}))
        self.assert_refused(IDLE, [row])

    def test_non_lead_and_idle_read_error_allow(self):
        self.role_record("builder")
        self.assert_allowed([task(status="ready", priority="urgent")])
        self.role_record()
        # Goes red if an idle-task read error is treated as evidence of runnable work.
        with patch.object(gate, "query_runnable_tasks", side_effect=OSError("offline")):
            self.assert_allowed([task(status="ready", priority="urgent")])

    def test_a_state_outside_the_lists_allows_with_notice(self):
        resting = task("ent_done", status="done")
        for state in ("someday", "In_Progress", "", None):
            with self.subTest(state=state):
                rows = [resting, task(status=state)]
                self.receipt.unlink(missing_ok=True)
                self.assert_allowed(rows)
                self.assertIn("owns 2 tasks and 1 of them", self.output["systemMessage"])

    def test_a_recent_refusal_does_not_hide_a_state_outside_the_lists(self):
        self.assert_refused(MOVE, [task()])
        self.assert_allowed([task(), task("ent_odd", status="someday")])
        self.assertIn("turn was allowed", self.output["systemMessage"])

    def test_state_lists_cover_the_task_lifecycle_once(self):
        every = gate.WORKING + gate.OTHER
        # Values found on real tasks that TaskStatus does not name.
        self.assertLessEqual({"approved", "awaiting_review", "deferred", "in_review", "on_hold", "open", "parked",
                              "pending", "proposed", "queued", "ready", "requested", "review", "scheduled", "todo",
                              "waiting"}, set(gate.OTHER))
        self.assertEqual(len(every), len(set(every)))
        sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
        try:
            from lib.daemon_runtime import task_lifecycle
        except ImportError as exc:
            self.skipTest(f"task_lifecycle needs {exc.name}")
        known = {state.value for state in task_lifecycle.TaskStatus}
        self.assertLessEqual(known | set(task_lifecycle._STATUS_SYNONYMS), set(every))
        for state in gate.WORKING:
            self.assertFalse(task_lifecycle.is_terminal(state))

    def test_only_a_visible_blocker_exempts(self):
        for value in ("Waiting on input", "café", "مرحبا", "नमस्ते", "等待", "#12", "(a)"):
            with self.subTest(value=value):
                self.assert_allowed([task(blocked_reason=value)])
        for value in (None, "", "\u200b\u2060\n\u00a0", "\u0301", "\u115f", "\u1160",
                      "\u2800", "\u3164", "\uffa0", "-", "...", "—", "?!", "()", "_", "$", "+", "✓", "😀", " . \n"):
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
        self.receipt.unlink()
        self.assertNotIn("others", self.assert_refused(MOVE, [task(f"ent_task{i}") for i in range(3)]))

    def test_a_refusal_prints_no_terminal_codes(self):
        self.role_record(task_owner="sites\x1b[2J session")
        self.assert_allowed()
        self.assertEqual(self.err.getvalue(), "")
        self.role_record()
        self.assertIn("ent_ [31mred", self.assert_refused(MOVE, [task("ent_\x1b[31mred")]))
        self.assertNotIn("\x1b", self.err.getvalue())

    def test_owner_without_tasks_allows_on_every_turn(self):
        for _ in range(2):
            self.assert_allowed([task(assigned_to="Other lead session")])
        for owner in ("Paymnts lead session", OWNER):  # also when it is the name the role would give
            self.role_record(task_owner=owner)
            self.assert_allowed()


class OneRefusal(GateCase):
    """A turn is refused once, so nothing that was found may be left for a second refusal."""

    def test_unknown_state_does_not_consume_a_later_refusal(self):
        rows = [task(), task("ent_state", status="someday")]
        self.assert_allowed(rows)
        self.assertIn("have a status this gate knows", self.output["systemMessage"])
        self.assertIn(MOVE + " ent_task1.", self.assert_refused(MOVE, [task()]))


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
                         "import idle_stop_gate as gate\ngate._HOOK_SECONDS = 1\n"
                         "gate._credentials_valid = lambda *_: True  # the server here has no https\n"
                         "sys.exit(gate.main())"],
                        input='{"session_id": "session-one"}', env=env, text=True,
                        capture_output=True, timeout=15)
                finally:
                    done.set()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("timed out", json.loads(result.stdout)["systemMessage"])
                self.assertLess(time.monotonic() - began, 4.5)
        self.assertEqual(gate._HOOK_SECONDS, 45)


class Reads(GateCase):
    def setUp(self):
        super().setUp()
        self.assertEqual((gate._LIMIT, gate._MAX_ROWS, gate._MAX_BYTES), (100, 200, 4_000_000))  # at most four reads
        small = patch.object(gate, "_LIMIT", 25)
        small.start()
        self.addCleanup(small.stop)

    def test_all_pages_are_read_in_a_fixed_order(self):
        rows = [task(f"ent_held{i:02}", blocked_reason="held") for i in range(55)]
        rows += [task(f"ent_open{i:02}", status="open") for i in range(30)]
        rows.append(task("ent_last"))
        self.assertIn(MOVE + " ent_last.", self.stop(rows)[1])
        self.assertEqual([(b["limit"], b["offset"]) for b in self.bodies],
                         [(1, 0), (25, 0), (25, 25), (25, 50), (1, 0), (25, 0)])
        for body in self.bodies:
            self.assertEqual(body["sort_by"], "entity_id")
            self.assertEqual(body["snapshot_filters"]["assigned_to"], {"op": "eq", "value": OWNER})

    def test_an_unclear_reply_allows_with_one_notice(self):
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
            "row without id": on_page(25, entities=[*held[25:29], {"snapshot": held[29]["snapshot"]}]),
            "empty id": on_page(25, entities=[*held[25:29], task("", blocked_reason="held")]),
            "number as id": on_page(25, entities=[*held[25:29], task(7, blocked_reason="held")]),
            "row twice on a page": on_page(25, entities=[*held[25:29], held[28]]),
            "count without a row": on_count(entities=[]),
            "text as count": on_count(total="30"), "negative count": on_count(entities=[], total=-1),
        }
        for name, change in cases.items():
            with self.subTest(name=name):
                for _ in range(2):
                    self.assert_read_failed(held, change=change)
        self.assert_allowed(held)

    def test_more_than_200_rows_report_a_read_failure(self):
        held = [task(f"ent_task{i:03}", blocked_reason="held") for i in range(201)]
        self.assert_read_failed(held)
        self.assertIn("200-row query limit", self.output["systemMessage"])
        self.assert_allowed(held[:200])

    def test_a_row_that_does_not_fit_the_filter_is_unknown(self):
        def answer(row):
            return lambda body, reply: (
                {"entities": [row], "total": 1, "offset": 0} if body["limit"] > 1 else reply)

        for name, row in {
            "owner": task(assigned_to="Other lead session"), "state": task(status="done"),
            "blocker": task(blocked_reason=7), "list as blocker": task(blocked_reason=["w"]),
            "zero as blocker": task(blocked_reason=0), "no snapshot": {"entity_id": "ent_task1"},
            "list snapshot": {"entity_id": "ent_task1", "snapshot": []},
            "nested list": {"entity_id": "ent_task1", "snapshot": {"snapshot": []}},
        }.items():
            with self.subTest(name=name):
                self.assert_read_failed([task(status="done")], change=answer(row))

    def test_the_row_beside_a_count_is_checked_too(self):
        done, other = task(status="done"), [task(status="open"), task(status="on hold")]

        def answer(row, among):
            """Give this row with one of the two counts; the totals stay right."""
            def change(body, reply):
                counts_all = "status" not in body["snapshot_filters"]
                return {**reply, "entities": [row]} if body["limit"] == 1 and among == counts_all else reply
            return change

        for name, row in {
            "none": None, "text": "ent_task1", "no id": {"snapshot": done["snapshot"]},
            "empty id": {**done, "entity_id": ""}, "number as id": {**done, "entity_id": 7},
            "no snapshot": {"entity_id": "ent_task1"}, "list snapshot": {"entity_id": "ent_task1", "snapshot": []},
            "nested list": {"entity_id": "ent_task1", "snapshot": {"snapshot": []}},
            "another owner": task(status="done", assigned_to="Other lead session"),
        }.items():
            for among in (True, False):
                with self.subTest(name=name, all_tasks=among):
                    self.assert_read_failed([done], change=answer(row, among))
        for row, among, refused in ((other[0], True, False), (other[0], False, False),
                                    (other[1], True, False), (other[1], False, True)):
            with self.subTest(status=row["snapshot"]["status"], all_tasks=among):
                code, reason = self.stop([done], change=answer(row, among))
                self.assertEqual(code, 0, reason)
                if refused:
                    self.assertIn("read_notices", json.loads(self.receipt.read_text()))

    def test_a_failed_read_allows_on_every_turn(self):
        for _ in range(3):
            self.assert_read_failed(OSError("offline"))

    def test_missing_or_malformed_credentials_allow_on_every_turn(self):
        for credentials in (("", ""), ("https://example.test", "\n"),
                            ("https://example.test", ""), ("https://example.test", "a b"),
                            ("https://example.test", "a\x00b"), ("https://example.test", None), (None, "opaque"),
                            ("not-a-url", "opaque"), ("https://[", "opaque")):
            with self.subTest(credentials=credentials):
                for _ in range(2):
                    self.assert_allowed([task()], credentials=credentials)
                    self.assertEqual(self.bodies, [])

    def test_the_token_goes_to_an_https_address_only(self):
        for base, valid in (
                ("https://example.test", True), ("https://example.test:8443/base", True), ("HTTPS://example.test", True),
                ("http://example.test", False), ("HTTP://example.test", False), ("http://10.0.0.5", False),
                ("http://localhost:3080", False), ("http://127.0.0.1:3080", False), ("http://[::1]:3080", False),
                ("ftp://localhost", False), ("//localhost", False), ("httpsx://example.test", False),
                ("https://", False), ("https://example.test:0", False), ("https://example.test:", False),
                ("https://name@example.test", False),
                ("https://:word@example.test", False), ("https://example.test/?a=b", False), ("https://example.test/#a", False)):
            with self.subTest(base=base):
                self.assertIs(gate._credentials_valid(base, "opaque"), valid)
                if not valid:
                    self.assert_allowed([task()], credentials=(base, "opaque"))
                    self.assertEqual(self.bodies, [])
                    for read in (gate.count_owned_tasks, gate.query_owned_tasks, gate.read_owned_state):
                        with patch.object(gate.urllib.request, "build_opener") as build:
                            self.assertRaises(ValueError, read, OWNER, base, "opaque")
                            build.assert_not_called()

    def test_a_proxy_never_sees_the_token(self):
        """Real sockets: https only opens a tunnel through a proxy."""
        seen = []
        with socket.create_server(("127.0.0.1", 0)) as listener:
            def serve():
                with contextlib.suppress(OSError):
                    connection, _ = listener.accept()
                    with connection:
                        seen.append(connection.recv(65536))
                        connection.sendall(b"HTTP/1.1 502 No\r\nContent-Length: 0\r\n\r\n")

            server = threading.Thread(target=serve, daemon=True)
            server.start()
            proxy = f"http://127.0.0.1:{listener.getsockname()[1]}"
            clean = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
            with patch.dict(os.environ, {**clean, "https_proxy": proxy, "all_proxy": proxy}, clear=True), \
                 self.assertRaises(OSError):
                gate._ask("https://example.test", "opaque", {})
            server.join(5)
        self.assertTrue(seen[0].startswith(b"CONNECT example.test:443 "))
        self.assertNotIn(b"opaque", b"".join(seen))

    def test_the_request_and_the_response_size_limit(self):
        for size, accepted in ((gate._MAX_BYTES - 10, True), (gate._MAX_BYTES + 1, False)):
            raw = json.dumps({"x": "y" * (size - 9)}).encode()
            opener = unittest.mock.MagicMock()
            opener.open.return_value.__enter__.return_value.read.side_effect = lambda n, raw=raw: raw[:n]
            with self.subTest(size=size), \
                 patch.object(gate.urllib.request, "build_opener", return_value=opener) as build:
                if accepted:
                    gate._ask("https://example.test:8443/base/", "opaque", {"limit": 1})
                else:
                    with self.assertRaisesRegex(ValueError, "4 MB response limit"):
                        gate._ask("https://example.test:8443/base/", "opaque", {"limit": 1})
                build.assert_called_with(si._NoRedirectHandler)
                self.assertEqual(opener.open.call_args.kwargs["timeout"], 12)
                sent = opener.open.call_args.args[0]
                self.assertEqual((sent.type, sent.host, sent.full_url, sent.get_method(), sent.data, sent.headers), (
                    "https", "example.test:8443", "https://example.test:8443/base/entities/query", "POST", b'{"limit": 1}',
                    {"Authorization": "Bearer opaque", "Content-type": "application/json"}))


class RejectedEnvironmentCredential(GateCase):
    def run_with_settings(self, file_base="https://example.test", file_token="file-token",
                          env_base="https://example.test", contents=None, answer=None):
        path = self.role_path.parent / "neotoma-settings.env"
        if contents is None:
            contents = f"NEOTOMA_BASE_URL={file_base}\nNEOTOMA_BEARER_TOKEN={file_token}\n"
        if contents is not False:
            path.write_text(contents)
        calls = []

        def server(base, bearer, body):
            calls.append((base, bearer, body))
            if answer is not None:
                return answer(base, bearer, body, len(calls))
            if bearer == "env-token":
                raise urllib.error.HTTPError(base, 401, "rejected", {}, None)
            return {"entities": [], "total": 0, "offset": 0}

        out = io.StringIO()
        environment = {"NEOTOMA_BASE_URL": env_base, si.BEARER_ENV: "env-token"}
        with patch.object(si, "_NEOTOMA_ENV_PATH", path), patch.dict(os.environ, environment), \
             patch.object(gate, "read_hook_input", return_value={"session_id": "session-one"}), \
             patch.object(gate, "_ask", side_effect=server), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = gate.main()
        message = json.loads(out.getvalue()) if out.getvalue() else {}
        self.assertEqual(code, 0)
        self.assertNotIn("env-token", out.getvalue())
        self.assertNotIn("file-token", out.getvalue())
        return calls, message

    def test_same_dns_endpoint_variants_use_one_file_attempt_and_name_source(self):
        for env_base, file_base in (
                ("https://EXAMPLE.test/base", "https://example.test:443/base/"),
                ("https://example.test/base/", "https://example.test/base"),
                ("https://example.cafe/base", "https://example.cafe/base"),
                ("https://123.example/base", "https://123.example/base"),
                ("https://example.127/base", "https://example.127/base"),
                ("https://example.0x7f/base", "https://example.0x7f/base"),
                ("https://example.0177/base", "https://example.0177/base")):
            with self.subTest(env_base=env_base, file_base=file_base):
                calls, message = self.run_with_settings(file_base=file_base, env_base=env_base)
                self.assertEqual([(base, bearer) for base, bearer, _ in calls],
                                 [(env_base, "env-token"), (file_base, "file-token")])
                self.assertIn("settings file", message["systemMessage"])

    def test_different_origin_port_path_and_ip_literals_never_fallback(self):
        pairs = (
            ("https://example.test/base", "https://other.test/base"),
            ("https://example.test/base", "https://example.test:8443/base"),
            ("https://example.test/base", "https://example.test/other"),
            ("https://127.0.0.1/base", "https://example.test/base"),
            ("https://example.test/base", "https://127.0.0.1/base"),
            ("https://[::1]/base", "https://example.test/base"),
            ("https://example.test/base", "https://[::1]/base"),
            ("https://127.1/base", "https://example.test/base"),
            ("https://example.test/base", "https://2130706433/base"),
            ("https://0x7f.0x0.0x0.0x1/base", "https://0x7f.0x0.0x0.0x1/base"),
            ("https://0177.0.0.01/base", "https://0177.0.0.01/base"),
            ("https://2130706433/base", "https://2130706433/base"),
            ("https://0x7f000001/base", "https://0x7f000001/base"),
            ("https://127.1/base", "https://127.1/base"),
            ("https://example.test/base", "https://example.0x7f/base"),
            ("https://example.test/base", "https://example.0177/base"),
            ("https://example.test/base", "https://example.127/base"),
            ("https://[::1]/base", "https://[::1]/base"),
            ("https://example.test/base", "https://::1/base"),
            ("https://[::ffff:127.0.0.1]/base", "https://[::ffff:127.0.0.1]/base"),
        )
        for env_base, file_base in pairs:
            with self.subTest(env_base=env_base, file_base=file_base):
                self.receipt.unlink(missing_ok=True)
                calls, message = self.run_with_settings(file_base=file_base, env_base=env_base)
                self.assertEqual([(base, bearer) for base, bearer, _ in calls], [(env_base, "env-token")])
                self.assertIn("turn was allowed", message["systemMessage"])

        calls, message = self.run_with_settings(file_base="https://localhost/base",
                                                env_base="https://localhost/base")
        self.assertEqual([bearer for _, bearer, _ in calls], ["env-token", "file-token"])
        self.assertIn("settings file", message["systemMessage"])

    def test_explicit_ports_use_the_effective_https_port(self):
        for file_base, fallback in (
                ("https://example.test:0/base", False),
                ("https://example.test:443/base", True),
                ("https://example.test:8443/base", False),
                ("https://example.test:65536/base", False),
                ("https://example.test:words/base", False),
                ("https://example.test:/base", False)):
            with self.subTest(file_base=file_base):
                self.receipt.unlink(missing_ok=True)
                calls, message = self.run_with_settings(file_base=file_base,
                                                        env_base="https://example.test/base")
                expected = [("https://example.test/base", "env-token")]
                if fallback:
                    expected.append((file_base, "file-token"))
                self.assertEqual([(base, bearer) for base, bearer, _ in calls], expected)
                self.assertIs(gate._same_dns_endpoint("https://example.test/base", file_base), fallback)
                self.assertIn("settings file" if fallback else "turn was allowed", message["systemMessage"])

    def test_bad_file_pairs_allow_and_notice_once_per_session(self):
        contents = (
            False, "NEOTOMA_BASE_URL=https://example.test\n", "NEOTOMA_BASE_URL=\nNEOTOMA_BEARER_TOKEN=x\n",
            "NEOTOMA_BASE_URL=https://example.test\nNEOTOMA_BEARER_TOKEN=\n",
            "NEOTOMA_BASE_URL=https://example.test\nbroken line\nNEOTOMA_BEARER_TOKEN=x\n",
            "NEOTOMA_BASE_URL=https://example.test\nNEOTOMA_BEARER_TOKEN=x\x00y\n",
            'NEOTOMA_BASE_URL="https://example.test\nNEOTOMA_BEARER_TOKEN=x\n',
            "NEOTOMA_BASE_URL='https://example.test\nNEOTOMA_BEARER_TOKEN=x\n",
            'NEOTOMA_BASE_URL="https://example.test\'\nNEOTOMA_BEARER_TOKEN=x\n',
            'NEOTOMA_BASE_URL=""https://example.test""\nNEOTOMA_BEARER_TOKEN=x\n',
            'NEOTOMA_BASE_URL="https://exam"ple.test"\nNEOTOMA_BEARER_TOKEN=x\n',
            'NEOTOMA_BASE_URL="https://example.test"junk\nNEOTOMA_BEARER_TOKEN=x\n',
            'NEOTOMA_BASE_URL=" https://example.test"\nNEOTOMA_BEARER_TOKEN=x\n',
            'NEOTOMA_BASE_URL="https://example.test "\nNEOTOMA_BEARER_TOKEN=x\n',
            'NEOTOMA_BASE_URL=https://example.test\nNEOTOMA_BEARER_TOKEN="x\n',
            'NEOTOMA_BASE_URL=https://example.test\nNEOTOMA_BEARER_TOKEN="x"junk\n',
        )
        for content in contents:
            with self.subTest(content=content):
                self.receipt.unlink(missing_ok=True)
                calls, message = self.run_with_settings(contents=content)
                self.assertEqual([(base, bearer) for base, bearer, _ in calls],
                                 [("https://example.test", "env-token")])
                self.assertIn("turn was allowed", message["systemMessage"])
                self.assertEqual(message["systemMessage"].count("turn was allowed"), 1)
                calls, message = self.run_with_settings(contents=content)
                self.assertEqual([(base, bearer) for base, bearer, _ in calls],
                                 [("https://example.test", "env-token")])
                self.assertEqual(message, {})
        self.receipt.unlink(missing_ok=True)
        settings_dir = self.role_path.parent / "neotoma-settings.env"
        settings_dir.unlink(missing_ok=True)
        settings_dir.mkdir()
        try:
            calls, message = self.run_with_settings(contents=False)
            self.assertEqual(len(calls), 1)
            self.assertIn("turn was allowed", message["systemMessage"])
        finally:
            settings_dir.rmdir()

    def test_later_401_does_not_retry_or_restart(self):
        def answer(base, bearer, body, attempt):
            if "priority" in body["snapshot_filters"]:
                raise urllib.error.HTTPError(base, 401, "rejected", {}, None)
            rows = [task(blocked_reason="waiting")]
            found = [row for row in rows if matches(row, body["snapshot_filters"])]
            return {"entities": found, "total": len(found), "offset": 0}

        calls, message = self.run_with_settings(answer=answer)
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(bearer == "env-token" for _, bearer, _ in calls))
        self.assertIn("turn was allowed", message["systemMessage"])

    def test_successful_fallback_uses_file_pair_for_all_following_reads(self):
        def answer(base, bearer, body, attempt):
            if bearer == "env-token":
                raise urllib.error.HTTPError(base, 401, "rejected", {}, None)
            rows = [task(blocked_reason="waiting")]
            found = [row for row in rows if matches(row, body["snapshot_filters"])]
            return {"entities": found, "total": len(found), "offset": 0}

        env_base = "https://EXAMPLE.test/base"
        file_base = "HTTPS://example.test:443/base/"
        calls, _ = self.run_with_settings(answer=answer, env_base=env_base, file_base=file_base)
        self.assertGreater(len(calls), 2)
        self.assertEqual([(base, bearer) for base, bearer, _ in calls],
                         [(env_base, "env-token"), *([(file_base, "file-token")] * (len(calls) - 1))])

    def test_fallback_failures_allow_with_notice_after_one_attempt(self):
        def failing(result):
            def answer(base, bearer, body, attempt):
                if bearer == "env-token":
                    raise urllib.error.HTTPError(base, 401, "rejected", {}, None)
                if isinstance(result, Exception):
                    raise result
                return result
            return answer

        failures = (
            urllib.error.HTTPError("https://example.test", 401, "rejected", {}, None),
            TimeoutError("slow"), urllib.error.HTTPError("https://example.test", 503, "down", {}, None),
            urllib.error.HTTPError("https://other.test", 302, "redirect", {"Location": "https://other.test"}, None),
            ConnectionError("disconnected"), RuntimeError("unexpected"),
            {"entities": [], "total": 1, "offset": 0}, ["malformed"],
        )
        for result in failures:
            with self.subTest(result=result):
                self.receipt.unlink(missing_ok=True)
                calls, message = self.run_with_settings(answer=failing(result))
                self.assertEqual([bearer for _, bearer, _ in calls], ["env-token", "file-token"])
                self.assertIn("turn was allowed", message["systemMessage"])
                self.assertEqual(message["systemMessage"].count("turn was allowed"), 1)


class Receipts(GateCase):
    def test_same_tasks_pass_for_four_hours_and_a_new_task_refuses(self):
        first, second = task(), task("ent_task2")
        self.assertEqual(self.stop([first])[0], 2)
        self.assertEqual(self.receipt.stat().st_mode & 0o777, 0o600)
        self.assert_allowed([first])
        self.assert_refused(MOVE, [first, second])
        self.assert_allowed([second])
        now = gate.time.time()
        with patch.object(gate.time, "time", return_value=now + 4 * 3600 - 60):
            self.assert_allowed([first])
        with patch.object(gate.time, "time", return_value=now + 4 * 3600 + 1):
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
                     json.dumps({**good, "task_ids": {"ent_task1": 1}}), json.dumps({**good, "task_ids": ["ent_task1", 7]}),
                     json.dumps(good) + " " * 32_000,
                     json.dumps({k: v for k, v in good.items() if k != "owner"})):
            with self.subTest(text=text[:40]):
                self.receipt.write_text(text)
                self.assert_refused(MOVE, [task()])
        self.receipt.write_text(json.dumps(good))
        self.assert_allowed([task()])
        self.receipt.symlink_to(self.receipt.rename(self.receipt.with_name("elsewhere")))
        self.assert_refused(MOVE, [task()])

    def test_a_receipt_that_cannot_be_written_still_refuses(self):
        with patch.object(gate.tempfile, "mkstemp", side_effect=OSError("full")):
            for _ in range(2):
                self.assert_refused(MOVE, [task()])

    def test_idle_receipt_write_failure_still_refuses(self):
        row = task(status="ready", priority="urgent")
        with patch.object(gate.tempfile, "mkstemp", side_effect=OSError("full")):
            for _ in range(2):
                code, reason = self.stop([row])
                self.assertEqual(code, 2, reason)
                self.assertEqual(self.output["decision"], "block")
                self.assertIn("ent_task1", reason)
                self.assertIn("Dispatch the first one now", reason)
                self.assertIn("blocked_reason", reason)
                self.assertIn("Set status to in_progress", reason)
                self.assertIn("refusal receipt could not be written", reason)
                self.assertFalse(self.receipt.exists())

    def test_movement_receipt_write_failure_keeps_recovery_actions(self):
        with patch.object(gate.tempfile, "mkstemp", side_effect=OSError("full")):
            code, reason = self.stop([task()])
        self.assertEqual(code, 2, reason)
        self.assertIn("ent_task1", reason)
        self.assertIn("Move them or record a blocker", reason)
        self.assertIn("refusal receipt could not be written", reason)

    def test_idle_receipt_is_bound_to_role_and_owner(self):
        row = task(status="ready", priority="urgent")
        self.assert_refused(IDLE, [row])
        other_owner = "Other lead session"
        other_row = task(status="ready", priority="urgent", assigned_to=other_owner)
        self.role_record(task_owner=other_owner)
        self.assert_refused(IDLE, [other_row])
        self.role_record("Payments desk", task_owner=other_owner)
        self.assert_refused(IDLE, [other_row])


class Roles(GateCase):
    def test_role_spellings_are_gated(self):
        for role in ("Payments lead\n", "\nPayments lead", "\u200b\nPayments lead", "Payments lead\u200b",
                     "  Payments \t lead  ", "PAYMENTS LEAD", "Payments-lead", "Payments lead.", "Lead",
                     "Payments desk", "Payments\nlead", "Payments\r\n\r\nlead", "x" * 55 + " lead"):
            with self.subTest(role=repr(role)):
                self.receipt.unlink(missing_ok=True)
                self.role_record(role, task_owner=OWNER)
                self.assert_refused(MOVE, [task()])

    def test_exempt_other_and_absent_roles_allow_without_a_read(self):
        for role in ("Decisions desk", "decisions desk\n", "Swarm coordinator", "builder",
                     "lead builder", "helpdesk", "Trial leader", "...",
                     "x" * 56 + " lead"):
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
                self.assert_allowed([task(assigned_to=owner.strip() + "x")])

    def test_an_invalid_role_record_is_unknown(self):
        good = {"session_id": "session-one", "role": "Payments lead",
                "record": "ent_0123456789abcdef01234567"}
        for text in ("{", "[]", json.dumps({**good, "session_id": "session-two"}),
                     json.dumps({**good, "role": "\u200b\u2060"}), json.dumps({**good, "role": 7}),
                     *(json.dumps({**good, "role": role}) for role in (
                         "Payments lead\x1b[0m", "\x1b[1mPayments lead", "Payments lead\x00x", "Payments lead\x7f",
                         "Payments lead\x9b0m")),
                     json.dumps({**good, "role": "x" * 601}), json.dumps({**good, "record": 7}),
                     json.dumps({**good, "record": "ent_1"}), json.dumps({**good, "task_owner": " "}),
                     json.dumps({**good, "task_owner": "a\nb"}),
                     json.dumps({**good, "task_owner": "a\rb"}), json.dumps({**good, "task_owner": "x" * 201}),
                     json.dumps({**good, "task_owner": 7}), json.dumps({**good, "x": "y" * 5000})):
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

    def test_the_gate_is_wired_once_and_runs_after_the_other_stop_hooks(self):
        """Without its line in the settings the gate never runs, and nothing else would show it."""
        hooks = Path(gate.__file__).parent
        groups = json.loads((hooks.parent / "settings.json").read_text())["hooks"]
        wired = [(event, group.get("matcher", ""), hook["command"].rstrip('"').rsplit("/", 1)[-1])
                 for event, entries in groups.items() for group in entries for hook in group["hooks"]]
        self.assertEqual([name for event, _, name in wired if event == "Stop"],
                         ["stop_finalizer.py", "decision_shape_gate.py", "idle_stop_gate.py"])
        reference = json.loads((hooks / "hook_wiring_reference.json").read_text())
        for found in (wired, [tuple(entry) for entry in reference["wirings"]]):
            self.assertEqual([entry for entry in found if "idle_stop_gate.py" in entry[-2:]],
                             [("Stop", "", "idle_stop_gate.py")] if found is wired else [("Stop", "idle_stop_gate.py", "")])


if __name__ == "__main__":
    unittest.main()
