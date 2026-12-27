"""Behavioral tests for the assigned-role Stop gate."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _session_integrity as si  # noqa: E402
import idle_stop_gate as gate  # noqa: E402


def task(**changes):
    snapshot = {
        "title": "Move review", "assigned_to": "Payments lead session",
        "status": "in_progress", "blocked_reason": "",
    }
    snapshot.update(changes)
    return {"entity_id": "ent_task1", "snapshot": snapshot}


class IdleStopGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = patch.object(si, "state_dir", return_value=Path(self.tmp.name))
        state.start()
        self.addCleanup(state.stop)
        self.role_record()

    def role_record(self, role="Payments lead"):
        si.state_path("session-one-role").write_text(json.dumps({
            "session_id": "session-one", "role": role,
            "record": "ent_0123456789abcdef01234567",
        }))

    def run_gate(self, rows, *, event=None, credentials=("https://example.test", "opaque"),
                 references=None, preserve_state=False):
        seen = []
        references = references or {}
        if not preserve_state:
            si.state_path("session-one-idle-stop").unlink(missing_ok=True)

        def query(owner, base, bearer, status, deadline, today=None):
            seen.append(owner)
            if isinstance(rows, Exception):
                raise rows
            return [row for row in rows if (
                not isinstance(row.get("snapshot"), dict)
                or row["snapshot"].get("status") == "unrecognized"
                or (row["snapshot"].get("status") == status
                    and (today is None or row["snapshot"].get("due_date", "9999") <= today))
            )]

        def read_reference(identifier, *_):
            value = references[identifier]
            if isinstance(value, Exception):
                raise value
            return value

        out = io.StringIO()
        with patch.object(gate, "read_hook_input", return_value={
            "session_id": "session-one", **(event or {}),
        }), patch.object(gate, "neotoma_credentials", return_value=credentials), \
             patch.object(gate, "query_owned_tasks", side_effect=query), \
             patch.object(gate, "owner_has_any_task", return_value=bool(rows)), \
             patch.object(gate, "read_reference", side_effect=read_reference), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = gate.main()
        return code, seen, json.loads(out.getvalue())["reason"] if out.getvalue() else ""

    def test_lead_movable_task_blocks_once_with_task_id(self):
        code, seen, reason = self.run_gate([task()])
        self.assertEqual(code, 2)
        self.assertEqual(seen, ["Payments lead session", "Payments lead session"])
        self.assertIn("ent_task1", reason)
        self.assertEqual(self.run_gate([task()], event={"stop_hook_active": True})[0], 0)

    def test_held_parked_blocked_and_open_decision_allow_stop(self):
        for changes in ({"status": "awaiting_approval"}, {"status": "approved"},
                        {"status": "queued"}, {"status": "executing"},
                        {"blocked_reason": "Waiting on input"}):
            with self.subTest(changes=changes):
                code, seen, _ = self.run_gate([task(**changes)])
                self.assertEqual((code, seen), (0, ["Payments lead session"] * 2))
        card_id = "ent_111111111111111111111111"
        card = {"entity_id": card_id, "entity_type": "decision_request",
                "snapshot": {"status": "open"}}
        code, seen, _ = self.run_gate([task(decision_request=card_id)],
                                      references={card_id: card})
        self.assertEqual((code, seen), (0, ["Payments lead session"] * 2))

    def test_other_role_and_no_record_allow_stop(self):
        for role in ("Payments worker", "Decisions desk", "Swarm coordinator"):
            with self.subTest(role=role):
                self.role_record(role)
                self.assertEqual(self.run_gate([task()])[:2], (0, []))
        si.state_path("session-one-role").unlink()
        self.assertEqual(self.run_gate([task()])[:2], (0, []))

    def test_unreadable_role_blocks_once_and_explains_read(self):
        si.state_path("session-one-role").write_text("{")
        code, seen, reason = self.run_gate([task()])
        self.assertEqual((code, seen), (2, []))
        self.assertIn("role record", reason)
        self.assertIn("task read could not be made", reason)
        self.assertEqual(self.run_gate([task()], event={"stop_hook_active": True})[0], 0)

    def test_mismatched_role_record_is_unknown(self):
        path = si.state_path("session-one-role")
        record = json.loads(path.read_text())
        record["session_id"] = "another-session"
        path.write_text(json.dumps(record))
        code, seen, reason = self.run_gate([task()])
        self.assertEqual((code, seen), (2, []))
        self.assertIn("unknown", reason)
        self.assertEqual(self.run_gate([task()], event={"stop_hook_active": True})[0], 0)

    def test_unexpected_role_read_error_is_unknown(self):
        with patch.object(gate, "read_assigned_role", side_effect=RuntimeError("read failed")):
            code, seen, reason = self.run_gate([task()])
            self.assertEqual((code, seen), (2, []))
            self.assertIn("unknown", reason)
            self.assertEqual(self.run_gate([task()], event={"stop_hook_active": True})[0], 0)

    def test_missing_session_id_uses_checkout_role_records(self):
        for session_id in (None, "", 42):
            with self.subTest(session_id=session_id):
                code, seen, reason = self.run_gate([task()], event={"session_id": session_id})
                self.assertEqual((code, seen), (2, []))
                self.assertIn("unknown", reason)
                self.assertEqual(self.run_gate([task()], event={
                    "session_id": session_id, "stop_hook_active": True,
                })[0], 0)
        si.state_path("session-one-role").unlink()
        self.assertEqual(self.run_gate([task()], event={"session_id": None})[:2], (0, []))

    def test_event_read_error_uses_checkout_role_records(self):
        with patch.object(gate, "read_hook_input", side_effect=RuntimeError("bad event")), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.main(), 2)
        si.state_path("session-one-role").unlink()
        with patch.object(gate, "read_hook_input", side_effect=RuntimeError("bad event")), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.main(), 0)

    def test_missing_session_without_role_records_warns_once(self):
        si.state_path("session-one-role").unlink()
        stderr = io.StringIO()
        with patch.object(gate, "read_hook_input", return_value={}), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            self.assertEqual(gate.main(), 0)
        self.assertEqual(len(stderr.getvalue().splitlines()), 1)
        self.assertIn("no role records found", stderr.getvalue())

    def test_unreadable_role_record_directory_is_unknown(self):
        with patch.object(si, "state_dir", side_effect=OSError("unreadable")), \
             patch.object(gate, "read_hook_input", return_value={}), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.main(), 2)

    def test_non_object_event_is_unknown_when_role_records_exist(self):
        with patch.object(gate, "read_hook_input", return_value=[]), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(gate.main(), 2)

    def test_missing_and_malformed_credentials_block_once(self):
        for credentials in (("", ""), ("https://example.test", "\n"),
                            ("not-a-url", "opaque"), ("https://[", "opaque")):
            with self.subTest(credentials=credentials):
                code, seen, reason = self.run_gate([task()], credentials=credentials)
                self.assertEqual((code, seen), (2, []))
                self.assertIn("task read could not be made", reason)
                self.assertEqual(self.run_gate([task()], credentials=credentials,
                                               event={"stop_hook_active": True})[0], 0)

    def test_internal_whitespace_is_shared_by_role_and_query(self):
        self.role_record("  Payments \t lead  ")
        code, seen, _ = self.run_gate([task()])
        self.assertEqual((code, seen), (2, ["Payments lead session"] * 2))

    def test_watcher_still_blocks(self):
        self.assertEqual(self.run_gate([task(notes="watcher_id: ent_watch1")])[0], 2)

    def test_invisible_only_blocker_still_blocks(self):
        self.assertEqual(self.run_gate([task(blocked_reason="\u200b\u2060\n\u00a0")])[0], 2)

    def test_blocker_requires_visible_character(self):
        for value in ("\u0301", "\u115f", "\u1160", "\u2800", "\u3164", "\uffa0",
                      "\u200b\u2060"):
            with self.subTest(value=repr(value)):
                self.assertEqual(self.run_gate([task(blocked_reason=value)])[0], 2)
                self.assertEqual(self.run_gate([task(blocked_reason=value)], event={
                    "stop_hook_active": True,
                })[0], 0)
        for value in ("café", "مرحبا", "नमस्ते", "😀"):
            with self.subTest(value=value):
                code, seen, _ = self.run_gate([task(blocked_reason=value)])
                self.assertEqual((code, seen), (0, ["Payments lead session"] * 2))

    def test_unknown_task_read_blocks_and_retry_allows(self):
        code, _, reason = self.run_gate(OSError("offline"))
        self.assertEqual(code, 2)
        self.assertIn("unknown", reason)
        self.assertEqual(self.run_gate(OSError("offline"), event={"stop_hook_active": True})[0], 0)

    def test_bad_row_and_owner_mismatch_are_unknown(self):
        for rows in ([{"entity_id": "ent_bad"}, task()],
                     [task(assigned_to="Other lead session")]):
            with self.subTest(rows=rows):
                code, _, reason = self.run_gate(rows)
                self.assertEqual(code, 2)
                self.assertIn("unknown", reason)

    def test_names_only_top_three_task_ids(self):
        rows = [task() for _ in range(4)]
        for index, row in enumerate(rows):
            row["entity_id"] = f"ent_task{index}"
        code, _, reason = self.run_gate(rows)
        self.assertEqual(code, 2)
        self.assertIn("ent_task2", reason)
        self.assertNotIn("ent_task3", reason)

    def test_query_uses_owner_filter_and_reads_all_pages(self):
        rows = [task(blocked_reason="held") for _ in range(25)] + [task()]
        for index, row in enumerate(rows):
            row["entity_id"] = f"ent_task{index}"
        offsets = []

        class Response:
            def __init__(self, offset):
                self.offset = offset

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, size):
                return json.dumps({
                    "entities": rows[self.offset:self.offset + 25],
                    "total": len(rows), "offset": self.offset,
                }).encode()

        class Opener:
            def open(self, request, timeout):
                self_timeout = timeout
                self_body = json.loads(request.data)
                self_owner = self_body["snapshot_filters"]["assigned_to"]["value"]
                assert self_timeout == 5
                assert self_owner == "Payments lead session"
                assert request.full_url == "https://example.test/entities/query"
                offsets.append(self_body["offset"])
                return Response(self_body["offset"])

        with patch.object(gate.urllib.request, "build_opener", return_value=Opener()):
            result = gate.query_owned_tasks(
                "Payments lead session", "https://example.test", "opaque",
                "in_progress", gate.time.monotonic() + 20,
            )
        self.assertEqual((len(result), offsets), (26, [0, 25]))

    def test_partial_page_is_rejected(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, size):
                return json.dumps({"entities": [task()], "total": 2}).encode()

        class Opener:
            def open(self, request, timeout):
                return Response()

        with patch.object(gate.urllib.request, "build_opener", return_value=Opener()):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                gate.query_owned_tasks("Payments lead session", "https://example.test", "opaque",
                                       "in_progress", gate.time.monotonic() + 20)

    def test_bad_pages_are_unknown_through_main(self):
        first_rows = [task(blocked_reason="held") for _ in range(25)]
        for index, row in enumerate(first_rows):
            row["entity_id"] = f"ent_task{index}"
        final_row = task(blocked_reason="held")
        final_row["entity_id"] = "ent_task25"
        first = {"entities": first_rows, "total": 26, "offset": 0}
        cases = {
            "repeated id": [first, {"entities": [first_rows[0]], "total": 26, "offset": 25}],
            "changing total": [first, {"entities": [final_row], "total": 27, "offset": 25}],
            "total over limit": [{"entities": [], "total": 201, "offset": 0}],
            "missing second offset": [first, {"entities": [final_row], "total": 26}],
            "wrong second offset": [first, {"entities": [final_row], "total": 26, "offset": 24}],
        }
        for name, pages in cases.items():
            with self.subTest(name=name):
                with patch.object(gate, "_read_json", side_effect=pages), \
                     patch.object(gate, "query_owned_tasks", wraps=gate.query_owned_tasks):
                    code, _, reason = self.run_gate_with_real_query()
                    self.assertEqual(code, 2)
                    self.assertIn("unknown", reason)
                    self.assertEqual(self.run_gate_with_real_query(
                        event={"stop_hook_active": True})[0], 0)

    def run_gate_with_real_query(self, *, event=None):
        si.state_path("session-one-idle-stop").unlink(missing_ok=True)
        out = io.StringIO()
        with patch.object(gate, "read_hook_input", return_value={
            "session_id": "session-one", **(event or {}),
        }), patch.object(gate, "neotoma_credentials", return_value=(
            "https://example.test", "opaque",
        )), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = gate.main()
        return code, None, json.loads(out.getvalue())["reason"] if out.getvalue() else ""

    def test_invalid_task_values_are_unknown_through_main(self):
        for name, row in (
            ("status", task(status="unrecognized")),
            ("blocker", task(blocked_reason=7)),
            ("card", task(decision_request="ent_111111111111111111111111")),
        ):
            with self.subTest(name=name):
                references = {"ent_111111111111111111111111": ValueError("unreadable card")}
                code, _, reason = self.run_gate([row], references=references)
                self.assertEqual(code, 2)
                self.assertIn("unknown", reason)
                self.assertEqual(self.run_gate([row], references=references,
                                               event={"stop_hook_active": True})[0], 0)

    def test_pending_future_and_undated_tasks_do_not_block(self):
        rows = [task(status="pending", due_date="2099-01-01"), task(status="pending")]
        rows[1]["entity_id"] = "ent_task2"
        code, seen, _ = self.run_gate(rows)
        self.assertEqual((code, seen), (0, ["Payments lead session"] * 2))

    def test_role_record_task_owner_is_used_exactly(self):
        self.role_record("Payments lead")
        path = si.state_path("session-one-role")
        record = json.loads(path.read_text())
        record["task_owner"] = "theodore session"
        path.write_text(json.dumps(record))
        code, seen, _ = self.run_gate([task(status="in_progress", assigned_to="theodore session")])
        self.assertEqual((code, seen), (2, ["theodore session", "theodore session"]))

    def test_repeated_refusal_passes_until_four_hours(self):
        row = task(status="in_progress")
        self.assertEqual(self.run_gate([row], preserve_state=True)[0], 2)
        self.assertEqual(self.run_gate([row], preserve_state=True)[0], 0)
        with patch.object(gate.time, "time", return_value=(
            datetime.now(timezone.utc) + timedelta(hours=5)).timestamp()
        ):
            self.assertEqual(self.run_gate([row], preserve_state=True)[0], 2)

    def test_long_role_warns_and_allows(self):
        self.role_record("This is a paragraph describing the lead and its responsibilities in detail.")
        self.assertEqual(self.run_gate([task(status="in_progress")])[:2], (0, []))

    def test_large_owner_is_filtered_before_paging(self):
        rows = [task(status="pending", due_date="2099-01-01") for _ in range(283)]
        rows += [task(status="in_progress") for _ in range(89)]
        for index, row in enumerate(rows):
            row["entity_id"] = f"ent_task{index}"
        requests = []

        def fake_server(request, deadline):
            body = json.loads(request.data)
            filters = body["snapshot_filters"]
            requests.append(body)
            self.assertEqual(filters["assigned_to"], {
                "op": "eq", "value": "Payments lead session",
            })
            matches = [row for row in rows if row["snapshot"]["assigned_to"] ==
                       filters["assigned_to"]["value"]]
            if "status" in filters:
                self.assertEqual(filters["status"]["op"], "eq")
                matches = [row for row in matches if row["snapshot"]["status"] ==
                           filters["status"]["value"]]
            if "due_date" in filters:
                self.assertEqual(filters["due_date"]["op"], "lte")
                matches = [row for row in matches if row["snapshot"].get("due_date", "9999") <=
                           filters["due_date"]["value"]]
            offset, limit = body["offset"], body["limit"]
            return {"entities": matches[offset:offset + limit],
                    "total": len(matches), "offset": offset}

        with patch.object(gate, "_read_json", side_effect=fake_server):
            code, _, reason = self.run_gate_with_real_query()
        self.assertEqual(code, 2)
        self.assertIn("86 others", reason)
        self.assertEqual([body["offset"] for body in requests], [0, 25, 50, 75, 0])
        self.assertEqual([body["limit"] for body in requests], [25] * 5)

    def test_one_megabyte_page_is_accepted(self):
        large_row = task(notes="x" * 1_052_000)

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, size):
                return json.dumps({"entities": [large_row], "total": 1,
                                   "offset": 0}).encode()

        class Opener:
            def open(self, request, timeout):
                return Response()

        with patch.object(gate.urllib.request, "build_opener", return_value=Opener()):
            rows = gate.query_owned_tasks("Payments lead session", "https://example.test",
                                          "opaque", "in_progress", gate.time.monotonic() + 20)
        self.assertEqual(len(rows), 1)

    def test_pending_due_today_is_named(self):
        today = datetime.now(gate.ZoneInfo("Europe/Madrid")).date().isoformat()
        row = task(status="pending", due_date=today)
        code, seen, reason = self.run_gate([row])
        self.assertEqual((code, seen), (2, ["Payments lead session"] * 2))
        self.assertIn(f"due {today}", reason)

    def test_over_four_megabytes_is_rejected(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, size):
                return b"x" * (gate._MAX_BYTES + 1)

        class Opener:
            def open(self, request, timeout):
                return Response()

        request = gate.urllib.request.Request("https://example.test/entities/query")
        with patch.object(gate.urllib.request, "build_opener", return_value=Opener()):
            with self.assertRaisesRegex(ValueError, "4 MB response limit"):
                gate._read_json(request, gate.time.monotonic() + 20)

    def test_owner_with_no_tasks_refuses_once(self):
        bodies = []

        def fake_server(request, deadline):
            body = json.loads(request.data)
            bodies.append(body)
            return {"entities": [], "total": 0, "offset": 0}

        with patch.object(gate, "_read_json", side_effect=fake_server):
            code, _, reason = self.run_gate_with_real_query()
        self.assertEqual(code, 2)
        self.assertIn("No task is assigned", reason)
        self.assertEqual([body["limit"] for body in bodies], [25, 25, 1])
        self.assertEqual(bodies[-1]["snapshot_filters"], {
            "assigned_to": {"op": "eq", "value": "Payments lead session"},
        })

    def test_unreadable_or_future_state_refuses(self):
        path = si.state_path("session-one-idle-stop")
        path.write_text("{")
        self.assertEqual(self.run_gate([], preserve_state=True)[0], 2)
        path.write_text(json.dumps({"session_id": "session-one", "reason": "movable",
                                    "task_ids": [], "at": gate.time.time() + 10}))
        self.assertEqual(self.run_gate([], preserve_state=True)[0], 2)

    def test_new_task_id_refuses_again(self):
        first = task()
        second = task()
        second["entity_id"] = "ent_task2"
        self.assertEqual(self.run_gate([first], preserve_state=True)[0], 2)
        self.assertEqual(self.run_gate([first, second], preserve_state=True)[0], 2)

    def test_role_spellings_gate_movable_tasks(self):
        roles = ("Trial lead\n", "\nTrial lead", "Trial lead\n\u200b",
                 "\u200b\nTrial lead", "Trial lead\u200b", "\u200bTrial lead",
                 "Trial Lead", "TRIAL LEAD", "Trial lead.", "Lead", "Trial-lead")
        for role in roles:
            with self.subTest(role=repr(role)):
                self.role_record(role)
                owner = " ".join("".join(c for c in role if gate.unicodedata.category(c) != "Cf").split()) + " session"
                code, seen, reason = self.run_gate([task(assigned_to=owner)])
                self.assertEqual(code, 2)
                self.assertEqual(seen, [owner, owner])
                self.assertTrue(reason.startswith("Owned tasks still need movement:"))

    def test_non_gated_role_words_and_empty_visible_role(self):
        for role in ("builder", "lead builder", "helpdesk", "Trial leader"):
            with self.subTest(role=role):
                self.role_record(role)
                self.assertEqual(self.run_gate([task()])[:2], (0, []))
        self.role_record("\u200b\u2060")
        code, seen, reason = self.run_gate([task()])
        self.assertEqual((code, seen), (2, []))
        self.assertTrue(reason.startswith("Owned task state is unknown:"))

    @unittest.skipIf(os.geteuid() == 0, "root may search any folder")
    def test_role_lookup_error_refuses_as_unknown(self):
        folder = si.state_path("session-one-role").parent
        for mode in (0o000, 0o600):
            with self.subTest(mode=oct(mode)):
                self.role_record("Payments lead")
                folder.chmod(mode)
                try:
                    code, seen, reason = self.run_gate([task()], preserve_state=True)
                finally:
                    folder.chmod(0o700)
                self.assertEqual((code, seen), (2, []))
                self.assertTrue(reason.startswith("Owned task state is unknown:"))

    def test_receipt_is_scoped_to_role_and_owner(self):
        row = task()
        self.assertEqual(self.run_gate([row], preserve_state=True)[0], 2)
        self.assertEqual(self.run_gate([row], preserve_state=True)[0], 0)
        path = si.state_path("session-one-role")
        record = json.loads(path.read_text())
        record["task_owner"] = "Other lead session"
        path.write_text(json.dumps(record))
        code, seen, reason = self.run_gate([task(assigned_to="Other lead session")], preserve_state=True)
        self.assertEqual((code, seen), (2, ["Other lead session"] * 2))
        self.assertTrue(reason.startswith("Owned tasks still need movement:"))
        record["role"] = "Alternate lead"
        path.write_text(json.dumps(record))
        code, seen, reason = self.run_gate([task(assigned_to="Other lead session")], preserve_state=True)
        self.assertEqual((code, seen), (2, ["Other lead session"] * 2))
        self.assertTrue(reason.startswith("Owned tasks still need movement:"))

    def test_legacy_receipt_refuses_as_unknown(self):
        path = si.state_path("session-one-idle-stop")
        path.write_text(json.dumps({"session_id": "session-one", "reason": "movable",
                                    "task_ids": ["ent_task1"], "at": gate.time.time()}))
        code, seen, reason = self.run_gate([task()], preserve_state=True)
        self.assertEqual((code, seen), (2, []))
        self.assertTrue(reason.startswith("Owned task state is unknown:"))

    def test_owner_existence_rows_are_validated_through_main(self):
        valid = task(status="approved")
        cases = (("null", None), ("no id", {"snapshot": valid["snapshot"]}),
                 ("other owner", task(status="approved", assigned_to="Other lead session")),
                 ("no snapshot", {"entity_id": "ent_task1"}),
                 ("bad snapshot", {"entity_id": "ent_task1", "snapshot": []}),
                 ("valid", valid))
        for name, row in cases:
            with self.subTest(name=name):
                bodies = []

                def fake_server(request, deadline):
                    body = json.loads(request.data)
                    bodies.append(body)
                    return {"entities": [row] if body["limit"] == 1 else [],
                            "total": 1 if body["limit"] == 1 else 0, "offset": 0}

                with patch.object(gate, "_read_json", side_effect=fake_server):
                    code, _, reason = self.run_gate_with_real_query()
                self.assertEqual(len(bodies), 3)
                self.assertTrue(all(body["include_snapshots"] for body in bodies))
                if name == "valid":
                    self.assertEqual((code, reason), (0, ""))
                else:
                    self.assertEqual(code, 2)
                    self.assertTrue(reason.startswith("Owned task state is unknown:"))

    def test_decision_card_values_and_referenced_type_through_main(self):
        card_id = "ent_111111111111111111111111"
        for value in ("", " ", 7, [], {}, False, "ent_", "a sentence"):
            for blocker in ("", "Waiting on input"):
                with self.subTest(value=repr(value), blocker=blocker):
                    code, seen, reason = self.run_gate([task(
                        decision_request=value, blocked_reason=blocker,
                    )])
                    self.assertEqual((code, seen), (2, ["Payments lead session"] * 2))
                    self.assertTrue(reason.startswith("Owned task state is unknown:"))
        wrong = {"entity_id": card_id, "entity_type": "task", "snapshot": {"status": "open"}}
        code, seen, reason = self.run_gate([task(decision_request=card_id)],
                                          references={card_id: wrong})
        self.assertEqual((code, seen), (2, ["Payments lead session"] * 2))
        self.assertTrue(reason.startswith("Owned task state is unknown:"))
        closed = {"entity_id": card_id, "entity_type": "decision_request",
                  "snapshot": {"status": "closed"}}
        code, seen, reason = self.run_gate([task(decision_request=card_id)],
                                          references={card_id: closed})
        self.assertEqual((code, seen), (2, ["Payments lead session"] * 2))
        self.assertTrue(reason.startswith("Owned tasks still need movement:"))

    def test_queries_request_stable_entity_id_sort_through_main(self):
        bodies = []

        def fake_server(request, deadline):
            body = json.loads(request.data)
            bodies.append(body)
            return {"entities": [task(status="approved")] if body["limit"] == 1 else [],
                    "total": 1 if body["limit"] == 1 else 0, "offset": 0}

        with patch.object(gate, "_read_json", side_effect=fake_server):
            code, _, reason = self.run_gate_with_real_query()
        self.assertEqual((code, reason), (0, ""))
        self.assertEqual(len(bodies), 3)
        self.assertTrue(all(body["sort_by"] == "entity_id" for body in bodies))


if __name__ == "__main__":
    unittest.main()
