"""Behavioral and request-shape tests for the owned-work Stop gate."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _session_integrity as si
import idle_stop_gate as gate


def task(**changes):
    row = {"entity_id": "ent_task1", "snapshot": {
        "title": "Move the review", "assigned_to": "Payments lead session",
        "status": "pending", "blocked_reason": "", "notes": "",
    }}
    row["snapshot"].update(changes)
    return row


class IdleStopGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        state = patch.object(si, "state_dir", return_value=Path(self.tmp.name))
        state.start()
        self.addCleanup(state.stop)
        self.role_record()

    def role_record(self, role="Payments lead", session_id="session-one"):
        si.state_path("session-one-role").write_text(json.dumps({
            "session_id": session_id, "role": role,
            "record": "ent_0123456789abcdef01234567",
        }))

    def run_gate(self, rows, event=None, references=None):
        seen = []
        references = references or {}
        def query(owner, base, bearer):
            seen.append(owner)
            if isinstance(rows, Exception):
                raise rows
            return rows
        def read_reference(identifier, *_):
            result = references.get(identifier)
            if isinstance(result, Exception):
                raise result
            return result
        out = io.StringIO()
        with patch.object(gate, "read_hook_input", return_value={"session_id": "session-one", **(event or {})}), \
             patch.object(gate, "neotoma_credentials", return_value=("https://example.test", "opaque-value")), \
             patch.object(gate, "query_owned_tasks", side_effect=query), \
             patch.object(gate, "read_reference", side_effect=read_reference, create=True), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = gate.main()
        return code, seen, out.getvalue()

    def test_unmoved_task_blocks_once_with_name(self):
        code, seen, out = self.run_gate([task()])
        self.assertEqual(code, 2)
        self.assertEqual(seen, ["Payments lead session"])
        self.assertIn("Move the review", json.loads(out)["reason"])
        self.assertEqual(self.run_gate([task()], {"stop_hook_active": True})[0], 0)

    def test_recorded_blocker_and_held_tasks_pass(self):
        for changes in (
            {"blocked_reason": "Waiting on source"},
            *({"status": status} for status in (
                "awaiting_approval", "approved", "queued", "executing")),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.run_gate([task(**changes)])[0], 0)

    def test_unverified_card_and_watcher_do_not_exempt_task(self):
        for changes in ({"decision_request": "ent_card1"},
                        {"notes": "watcher_id: ent_watch1"}):
            with self.subTest(changes=changes):
                self.assertEqual(self.run_gate([task(**changes)])[0], 2)

    def test_open_decision_card_exempts_task(self):
        self.assertEqual(self.run_gate([task(decision_request="ent_card1")], references={
            "ent_card1": {"entity_id": "ent_card1", "entity_type": "decision_request",
                          "snapshot": {"status": "open"}},
        })[0], 0)

    def test_watcher_does_not_exempt_task(self):
        self.assertEqual(self.run_gate([task(notes="watcher_id: ent_watch1")], references={
            "ent_watch1": {"entity_id": "ent_watch1", "entity_type": "watcher",
                           "snapshot": {"status": "open"}},
        })[0], 2)

    def test_other_entity_and_closed_decision_do_not_exempt_task(self):
        for entity_type, status in (("checkpoint_brief", "open"),
                                    ("decision_request", "closed")):
            with self.subTest(entity_type=entity_type, status=status):
                self.assertEqual(self.run_gate([task(decision_request="ent_card1")], references={
                    "ent_card1": {"entity_id": "ent_card1", "entity_type": entity_type,
                                  "snapshot": {"status": status}},
                })[0], 2)

    def test_reference_read_failure_refuses_stop(self):
        code, _, out = self.run_gate([task(decision_request="ent_card1")],
                                     references={"ent_card1": OSError("offline")})
        self.assertEqual(code, 2)
        self.assertIn("unknown", json.loads(out)["reason"].lower())

    def test_wrong_reference_does_not_exempt_task(self):
        code, _, _ = self.run_gate([task(decision_request="ent_card1")], references={
            "ent_card1": {"entity_id": "ent_other", "snapshot": {"status": "pending"}},
        })
        self.assertEqual(code, 2)

    def test_reference_is_read_back_from_neotoma(self):
        captured = {}
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size):
                return json.dumps({"entity_id": "ent_card1", "entity_type": "checkpoint_brief",
                                   "snapshot": {"status": "awaiting_operator"}}).encode()
        class Opener:
            def open(self, req, timeout):
                captured["request"] = req
                captured["timeout"] = timeout
                return Response()
        with patch.object(gate.urllib.request, "build_opener", return_value=Opener()):
            reference = gate.read_reference("ent_card1", "https://example.test", "opaque-value")
        self.assertEqual(reference["entity_id"], "ent_card1")
        self.assertEqual(captured["request"].full_url, "https://example.test/entities/ent_card1")
        self.assertEqual(captured["request"].get_header("Authorization"), "Bearer opaque-value")
        self.assertEqual(captured["timeout"], 5)

    def test_only_literal_true_is_a_retry(self):
        for marker in ("true", 1, [True], {"active": True}):
            with self.subTest(marker=marker):
                self.assertEqual(self.run_gate([task()], {"stop_hook_active": marker})[0], 2)

    def test_malformed_row_refuses_stop_even_with_movable_task(self):
        code, _, out = self.run_gate([{"entity_id": "bad"}, task()])
        self.assertEqual(code, 2)
        self.assertIn("unknown", json.loads(out)["reason"].lower())

    def test_owner_mismatch_refuses_stop(self):
        code, _, out = self.run_gate([task(assigned_to="Other lead session")])
        self.assertEqual(code, 2)
        self.assertIn("unknown", json.loads(out)["reason"].lower())

    def test_incomplete_query_refuses_stop(self):
        code, _, out = self.run_gate(ValueError("task read incomplete"))
        self.assertEqual(code, 2)
        self.assertIn("unknown", json.loads(out)["reason"].lower())

    def test_explicit_exempt_roles_pass(self):
        for role in ("Decisions desk", "Swarm coordinator"):
            with self.subTest(role=role):
                self.role_record(role=role)
                self.assertEqual(self.run_gate([task()])[:2], (0, []))

    def test_other_assigned_roles_are_gated(self):
        for role in ("Payments worker", "Paieménts & billing lead", "Risks—desk"):
            with self.subTest(role=role):
                self.role_record(role=role)
                code, seen, _ = self.run_gate([task(assigned_to=role + " session")])
                self.assertEqual(code, 2)
                self.assertEqual(seen, [role + " session"])

    def test_wrong_session_id_passes(self):
        self.role_record(session_id="another-session")
        self.assertEqual(self.run_gate([task()])[:2], (0, []))

    def test_errors_refuse_stop_and_missing_configuration_passes(self):
        with patch.object(gate, "read_hook_input", return_value={"session_id": "session-one"}), \
             patch.object(gate, "neotoma_credentials", return_value=("https://example.test", "opaque-value")), \
             patch.object(gate, "query_owned_tasks", side_effect=OSError("offline")):
            self.assertEqual(gate.main(), 2)
        with patch.object(gate, "read_hook_input", return_value={"session_id": "session-one"}), \
             patch.object(gate, "neotoma_credentials", return_value=("", "")):
            self.assertEqual(gate.main(), 0)
        si.state_path("session-one-role").write_text("{")
        self.assertEqual(self.run_gate([task()])[:2], (0, []))

    def test_names_at_most_five_tasks(self):
        rows = [task(title=f"Review {i}") for i in range(6)]
        code, _, out = self.run_gate(rows)
        self.assertEqual(code, 2)
        self.assertIn("Review 4", out)
        self.assertNotIn("Review 5", out)

    def test_query_is_bounded_and_owner_filtered(self):
        captured = {}
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size):
                return json.dumps({"entities": [task()], "total": 1}).encode()
        class Opener:
            def open(self, req, timeout):
                captured["request"] = req
                captured["timeout"] = timeout
                return Response()
        with patch.object(gate.urllib.request, "build_opener", return_value=Opener()):
            self.assertEqual(len(gate.query_owned_tasks(
                "Payments lead session", "https://example.test", "opaque-value")), 1)
        req = captured["request"]
        body = json.loads(req.data)
        self.assertEqual(req.full_url, "https://example.test/entities/query")
        self.assertEqual(body["snapshot_filters"]["assigned_to"],
                         {"op": "eq", "value": "Payments lead session"})
        self.assertEqual(body["snapshot_filters"]["status"]["op"], "in")
        self.assertEqual(body["snapshot_filters"]["status"]["value"],
                         ["in_progress", "pending"])
        self.assertLessEqual(body["limit"], 25)
        self.assertEqual(captured["timeout"], 5)

    def test_incomplete_read_raises(self):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size):
                return json.dumps({"entities": [task()], "total": 2}).encode()
        class Opener:
            def open(self, req, timeout):
                return Response()
        with patch.object(gate.urllib.request, "build_opener", return_value=Opener()):
            with self.assertRaises(ValueError):
                gate.query_owned_tasks("Payments lead session", "https://example.test", "opaque-value")

    def test_exactly_25_rows_are_checked(self):
        rows = [task(title=f"Review {i}") for i in range(25)]
        for i, row in enumerate(rows):
            row["entity_id"] = f"ent_task{i}"
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size):
                return json.dumps({"entities": rows, "total": 25}).encode()
        class Opener:
            def open(self, req, timeout):
                return Response()
        out = io.StringIO()
        with patch.object(gate.urllib.request, "build_opener", return_value=Opener()), \
             patch.object(gate, "read_hook_input", return_value={"session_id": "session-one"}), \
             patch.object(gate, "neotoma_credentials", return_value=("https://example.test", "opaque-value")), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = gate.main()
        self.assertEqual(code, 2)
        self.assertIn("Review 0", json.loads(out.getvalue())["reason"])

    def test_more_than_25_rows_continue_to_movable_task(self):
        rows = [task(blocked_reason="held") for _ in range(25)] + [task(title="Next review")]
        for i, row in enumerate(rows):
            row["entity_id"] = f"ent_task{i}"
        offsets = []
        class Response:
            def __init__(self, offset):
                self.offset = offset
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size):
                return json.dumps({"entities": rows[self.offset:self.offset + 25],
                                   "total": len(rows), "offset": self.offset}).encode()
        class Opener:
            def open(self, req, timeout):
                offset = json.loads(req.data).get("offset", 0)
                offsets.append(offset)
                return Response(offset)
        out = io.StringIO()
        with patch.object(gate.urllib.request, "build_opener", return_value=Opener()), \
             patch.object(gate, "read_hook_input", return_value={"session_id": "session-one"}), \
             patch.object(gate, "neotoma_credentials", return_value=("https://example.test", "opaque-value")), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = gate.main()
        self.assertEqual(offsets, [0, 25])
        self.assertEqual(code, 2)
        self.assertIn("Next review", json.loads(out.getvalue())["reason"])

    def test_over_budget_read_refuses_stop(self):
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size):
                return json.dumps({"entities": [task()], "total": 101}).encode()
        class Opener:
            def open(self, req, timeout):
                return Response()
        with patch.object(gate.urllib.request, "build_opener", return_value=Opener()):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                gate.query_owned_tasks("Payments lead session", "https://example.test", "opaque-value")


if __name__ == "__main__":
    unittest.main()
