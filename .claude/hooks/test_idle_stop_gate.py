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

    def run_gate(self, rows, event=None):
        seen = []
        def query(owner, base, bearer):
            seen.append(owner)
            return rows
        out = io.StringIO()
        with patch.object(gate, "read_hook_input", return_value={"session_id": "session-one", **(event or {})}), \
             patch.object(gate, "neotoma_credentials", return_value=("https://example.test", "opaque-value")), \
             patch.object(gate, "query_owned_tasks", side_effect=query), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = gate.main()
        return code, seen, out.getvalue()

    def test_unmoved_task_blocks_once_with_name(self):
        code, seen, out = self.run_gate([task()])
        self.assertEqual(code, 2)
        self.assertEqual(seen, ["Payments lead session"])
        self.assertIn("Move the review", json.loads(out)["reason"])
        self.assertEqual(self.run_gate([task()], {"stop_hook_active": True})[0], 0)

    def test_blocker_card_watcher_and_held_tasks_pass(self):
        for changes in (
            {"blocked_reason": "Waiting on source"},
            {"decision_request": "ent_card1"},
            {"notes": "watcher_id: ent_watch1"},
            *({"status": status} for status in (
                "awaiting_approval", "approved", "queued", "executing")),
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.run_gate([task(**changes)])[0], 0)

    def test_desk_coordinator_and_nonlead_pass(self):
        for role in ("Decisions desk", "Swarm coordinator", "Payments worker"):
            with self.subTest(role=role):
                self.role_record(role=role)
                self.assertEqual(self.run_gate([task()])[:2], (0, []))

    def test_wrong_session_id_passes(self):
        self.role_record(session_id="another-session")
        self.assertEqual(self.run_gate([task()])[:2], (0, []))

    def test_errors_and_missing_configuration_pass(self):
        with patch.object(gate, "read_hook_input", return_value={"session_id": "session-one"}), \
             patch.object(gate, "neotoma_credentials", return_value=("https://example.test", "opaque-value")), \
             patch.object(gate, "query_owned_tasks", side_effect=OSError("offline")):
            self.assertEqual(gate.main(), 0)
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
        self.assertLessEqual(body["limit"], 25)
        self.assertEqual(captured["timeout"], 5)

    def test_incomplete_read_fails_open(self):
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


if __name__ == "__main__":
    unittest.main()
