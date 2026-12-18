"""Tests for session_numbers.py: synthetic records only.

Every fixture is built here; no real transcript is read. Text, paths and
commands carry a ``CANARY`` marker whose absence from the printed report is
checked, so the report is shown to hold numbers and names only.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import session_numbers as sn
import session_redactor as sr

T0 = "2026-11-03T10:00:00.000Z"
T1 = "2026-11-03T10:05:00.000Z"
T2 = "2026-11-03T10:10:00.000Z"
T3 = "2026-12-01T09:00:00.000Z"

SCRIPT = Path(__file__).resolve().parent / "session_numbers.py"


def write(path: Path, records: list) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def layout(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    for sub in (
        ".claude/projects/proj",
        ".codex/sessions/2026/11/03",
        ".codex/archived_sessions",
        ".cursor/projects/proj/agent-transcripts",
    ):
        (home / sub).mkdir(parents=True)
    return home


def make_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / "work" / name
    (repo / ".git").mkdir(parents=True)
    return repo


def claude(sid, ts, *, msg_id="msg_1", model="claude-opus-5-5", usage=None, content=None, cwd=None, kind="assistant"):
    record = {"type": kind, "sessionId": sid, "timestamp": ts, "uuid": f"u-{msg_id}-{ts}"}
    if cwd:
        record["cwd"] = cwd
    message = {"id": msg_id, "model": model, "content": content or [{"type": "text", "text": "CANARY text"}]}
    if usage is not None:
        message["usage"] = usage
    record["message"] = message
    return record


def usage(i, o, cr=0, cw=0):
    return {
        "input_tokens": i,
        "output_tokens": o,
        "cache_read_input_tokens": cr,
        "cache_creation_input_tokens": cw,
    }


def tool(name, tool_input, call_id):
    return {"type": "tool_use", "id": call_id, "name": name, "input": tool_input}


def codex_meta(sid, ts, cwd="/nowhere", forked_from=None):
    payload = {"id": sid, "timestamp": ts, "cwd": cwd}
    if forked_from is not None:
        payload["forked_from_id"] = forked_from
    return {"timestamp": ts, "type": "session_meta", "payload": payload}


def codex_turn(ts, model, cwd="/nowhere"):
    return {"timestamp": ts, "type": "turn_context", "payload": {"model": model, "cwd": cwd}}


def codex_tokens(ts, i, cached, o):
    return {
        "timestamp": ts,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": {"input_tokens": i, "cached_input_tokens": cached, "output_tokens": o}},
        },
    }


def codex_call(ts, name, arguments, call_id):
    return {
        "timestamp": ts,
        "type": "response_item",
        "payload": {"type": "function_call", "name": name, "arguments": json.dumps(arguments), "call_id": call_id},
    }


def run(inputs) -> tuple[dict, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = sn.main([str(p) for p in inputs])
    assert code == 0
    text = out.getvalue()
    return json.loads(text), text


def only(report, harness):
    found = [s for s in report["sessions"] if s["harness"] == harness]
    assert len(found) == 1
    return found[0]


# ---------------------------------------------------------------------------
# Token dedupe.
# ---------------------------------------------------------------------------


def test_claude_usage_repeated_across_lines_of_one_message_counts_once(tmp_path):
    home = layout(tmp_path)
    write(
        home / ".claude/projects/proj/aaaa1111-0000-4000-8000-000000000001-session.jsonl",
        [
            claude("aaaa1111-0000-4000-8000-000000000001", T0, msg_id="msg_1", usage=usage(10, 3, 100, 5)),
            # Same message, a later content block: usage repeated, output grown.
            claude("aaaa1111-0000-4000-8000-000000000001", T0, msg_id="msg_1", usage=usage(10, 7, 100, 5)),
            claude("aaaa1111-0000-4000-8000-000000000001", T1, msg_id="msg_2", usage=usage(1, 2, 3, 4)),
        ],
    )
    report, _ = run([home])
    session = only(report, "claude")
    assert session["tokens"] == {"input": 11, "output": 9, "cache_read": 103, "cache_write": 9}
    assert session["tokens_by_model"] == {"claude-opus-5-5": session["tokens"]}


def test_claude_resumed_session_repeating_history_counts_each_message_once(tmp_path):
    home = layout(tmp_path)
    proj = home / ".claude/projects/proj"
    write(proj / "aaaa1111-0000-4000-8000-000000000001-first.jsonl", [claude("aaaa1111-0000-4000-8000-000000000001", T0, msg_id="msg_1", usage=usage(10, 3))])
    # A resumed session: a new file repeating msg_1, then one new message.
    write(
        proj / "bbbb2222-0000-4000-8000-000000000002-resumed.jsonl",
        [
            claude("bbbb2222-0000-4000-8000-000000000002", T0, msg_id="msg_1", usage=usage(10, 3)),
            claude("bbbb2222-0000-4000-8000-000000000002", T2, msg_id="msg_9", usage=usage(4, 1)),
        ],
    )
    report, _ = run([home])
    by_id = {s["session_id"]: s for s in report["sessions"]}
    assert by_id["aaaa1111-0000-4000-8000-000000000001"]["tokens"]["input"] == 10
    assert by_id["bbbb2222-0000-4000-8000-000000000002"]["tokens"]["input"] == 4
    assert report["totals"]["tokens"]["input"] == 14


def test_resumed_copy_starting_at_the_same_moment_leaves_work_with_the_parent(tmp_path):
    home = layout(tmp_path)
    proj = home / ".claude/projects/proj"
    shared = claude("ffff9999-0000-4000-8000-000000000009", T0, msg_id="msg_1", usage=usage(10, 3), content=[tool("Edit", {"file_path": "/nowhere/repos/alpha/f.py"}, "toolu_shared")])
    write(proj / "ffff9999-0000-4000-8000-000000000009-parent.jsonl", [shared, claude("ffff9999-0000-4000-8000-000000000009", T1, msg_id="msg_2", usage=usage(1, 1))])
    # The resumed copy sorts first by path and starts at the same moment, but
    # runs later: the shared message and call stay with the parent.
    resumed = dict(shared, sessionId="aaaa0000-0000-4000-8000-000000000000")
    write(proj / "aaaa0000-0000-4000-8000-000000000000-resumed.jsonl", [resumed, claude("aaaa0000-0000-4000-8000-000000000000", T3, msg_id="msg_3", usage=usage(4, 1))])
    report, _ = run([home])
    by_id = {s["session_id"]: s for s in report["sessions"]}
    assert by_id["ffff9999-0000-4000-8000-000000000009"]["tokens"]["input"] == 11
    assert by_id["ffff9999-0000-4000-8000-000000000009"]["file_edits_by_repository"] == {"alpha": 1}
    assert by_id["aaaa0000-0000-4000-8000-000000000000"]["tokens"]["input"] == 4
    assert by_id["aaaa0000-0000-4000-8000-000000000000"]["file_edits_by_repository"] == {}
    assert report["totals"]["file_edits"] == 1


def test_resumed_copy_ending_later_in_the_same_second_leaves_work_with_the_parent(tmp_path):
    home = layout(tmp_path)
    proj = home / ".claude/projects/proj"
    shared = claude("ffff9999-0000-4000-8000-000000000009", T0, msg_id="msg_1", usage=usage(10, 3), content=[tool("Edit", {"file_path": "/nowhere/repos/alpha/f.py"}, "toolu_shared")])
    write(proj / "ffff9999-0000-4000-8000-000000000009-parent.jsonl", [shared, claude("ffff9999-0000-4000-8000-000000000009", "2026-11-03T10:05:00.100Z", msg_id="msg_2", usage=usage(1, 1))])
    # Same start, and the ends differ only in the fraction of one second: the
    # parent ends first and keeps the shared work, whatever the path order.
    resumed = dict(shared, sessionId="aaaa0000-0000-4000-8000-000000000000")
    write(proj / "aaaa0000-0000-4000-8000-000000000000-resumed.jsonl", [resumed, claude("aaaa0000-0000-4000-8000-000000000000", "2026-11-03T10:05:00.900Z", msg_id="msg_3", usage=usage(4, 1))])
    report, _ = run([home])
    by_id = {s["session_id"]: s for s in report["sessions"]}
    assert by_id["ffff9999-0000-4000-8000-000000000009"]["tokens"]["input"] == 11
    assert by_id["ffff9999-0000-4000-8000-000000000009"]["file_edits_by_repository"] == {"alpha": 1}
    assert by_id["aaaa0000-0000-4000-8000-000000000000"]["tokens"]["input"] == 4
    assert by_id["aaaa0000-0000-4000-8000-000000000000"]["file_edits_by_repository"] == {}


def test_file_of_unknown_harness_is_counted_and_skipped(tmp_path):
    backup = tmp_path / "backup" / "aaaa1111-0000-4000-8000-000000000001-copy.jsonl"
    write(backup, [claude("aaaa1111-0000-4000-8000-000000000001", T0, usage=usage(1, 1))])
    report, _ = run([backup])
    assert report["files"]["unknown"]["not_read_or_incomplete"] == {"skipped_unknown_harness": 1}
    assert report["sessions"] == []


def test_claude_subagent_file_joins_its_parent_session(tmp_path):
    home = layout(tmp_path)
    proj = home / ".claude/projects/proj"
    write(proj / "aaaa1111-0000-4000-8000-000000000001-main.jsonl", [claude("aaaa1111-0000-4000-8000-000000000001", T0, msg_id="msg_1", usage=usage(10, 1))])
    write(
        proj / "aaaa1111-0000-4000-8000-000000000001-main" / "subagents" / "agent-cccc3333-0000-4000-8000-000000000003.jsonl",
        [claude("aaaa1111-0000-4000-8000-000000000001", T1, msg_id="msg_sub", usage=usage(5, 1))],
    )
    report, _ = run([home])
    session = only(report, "claude")
    assert session["files"] == 2 and session["subagent_files"] == 1
    assert session["tokens"]["input"] == 15
    assert report["files"]["claude"]["subagent_files"] == 1


def test_codex_cumulative_token_counts_become_deltas_by_model(tmp_path):
    home = layout(tmp_path)
    write(
        home / ".codex/sessions/2026/11/03/rollout-2026-11-03-dddd4444-0000-4000-8000-000000000004.jsonl",
        [
            codex_meta("dddd4444-0000-4000-8000-000000000004", T0),
            codex_turn(T0, "gpt-5-codex"),
            codex_tokens(T0, 100, 40, 10),
            codex_tokens(T0, 100, 40, 10),  # repeated event: adds nothing
            codex_turn(T1, "gpt-5.1"),
            codex_tokens(T1, 250, 140, 30),
        ],
    )
    report, _ = run([home])
    session = only(report, "codex")
    # input excludes cached input; Codex records no cache writes (null).
    assert session["tokens"] == {"input": 110, "output": 30, "cache_read": 140, "cache_write": None}
    assert session["tokens_by_model"] == {
        "gpt-5-codex": {"input": 60, "output": 10, "cache_read": 40, "cache_write": None},
        "gpt-5.1": {"input": 50, "output": 20, "cache_read": 100, "cache_write": None},
    }


def test_codex_archived_copy_and_fork_replay_count_once(tmp_path):
    home = layout(tmp_path)
    original = [codex_meta("dddd4444-0000-4000-8000-000000000004", T0), codex_turn(T0, "gpt-5"), codex_tokens(T0, 100, 0, 10)]
    write(home / ".codex/sessions/2026/11/03/rollout-2026-11-03-dddd4444-0000-4000-8000-000000000004.jsonl", original)
    write(home / ".codex/archived_sessions/rollout-2026-11-03-dddd4444-0000-4000-8000-000000000004.jsonl", original)
    # A fork: names its parent, replays the parent's event, then continues
    # from that total. An archived copy of the fork repeats all of it.
    fork = [
        codex_meta("eeee5555-0000-4000-8000-000000000005", T1, forked_from="dddd4444-0000-4000-8000-000000000004"),
        codex_turn(T0, "gpt-5"),
        codex_tokens(T0, 100, 0, 10),
        codex_tokens(T2, 130, 0, 15),
    ]
    write(home / ".codex/sessions/2026/11/03/rollout-2026-11-03-eeee5555-0000-4000-8000-000000000005.jsonl", fork)
    write(home / ".codex/archived_sessions/rollout-2026-11-03-eeee5555-0000-4000-8000-000000000005.jsonl", fork)
    report, _ = run([home])
    assert report["notices"] == []
    by_id = {s["session_id"]: s for s in report["sessions"]}
    assert by_id["dddd4444-0000-4000-8000-000000000004"]["tokens"]["input"] == 100
    assert by_id["dddd4444-0000-4000-8000-000000000004"]["files"] == 2
    assert by_id["eeee5555-0000-4000-8000-000000000005"]["tokens"] == {"input": 30, "output": 5, "cache_read": 0, "cache_write": None}
    assert report["totals"]["tokens"]["input"] == 130


def test_codex_independent_sessions_with_equal_events_both_count(tmp_path):
    home = layout(tmp_path)
    folder = home / ".codex/sessions/2026/11/03"
    first = "11111111-0000-4000-8000-00000000000a"
    second = "22222222-0000-4000-8000-00000000000b"
    # Two unrelated sessions starting together, with the same totals at the
    # same moment: neither is a copy of the other, so both count.
    for sid in (first, second):
        write(
            folder / f"rollout-2026-11-03-{sid}.jsonl",
            [codex_meta(sid, T0), codex_turn(T0, "gpt-5"), codex_tokens(T1, 100, 0, 10)],
        )
    report, _ = run([home])
    by_id = {s["session_id"]: s for s in report["sessions"]}
    assert by_id[first]["tokens"]["input"] == 100
    assert by_id[second]["tokens"]["input"] == 100
    assert report["totals"]["tokens"]["input"] == 200


def test_codex_archived_copy_without_session_meta_counts_once(tmp_path):
    home = layout(tmp_path)
    records = [codex_turn(T0, "gpt-5"), codex_tokens(T0, 100, 0, 10)]
    write(home / ".codex/sessions/2026/11/03/rollout-a.jsonl", records)
    write(home / ".codex/archived_sessions/rollout-a.jsonl", records)
    report, _ = run([home])
    assert report["totals"]["tokens"]["input"] == 100
    # The copy is the same session, grouped by the identity its tokens use.
    assert report["totals"]["sessions"] == 1
    session = only(report, "codex")
    assert session["files"] == 2
    assert session["tokens"]["input"] == 100
    assert [(r["month"], r["harness"], r["sessions"]) for r in report["summary"]] == [("2026-11", "codex", 1)]
    assert report["summary"][0]["tokens"]["input"] == 100


def test_codex_fork_whose_parent_was_not_read_counts_its_replay_despite_an_equal_unrelated_session(tmp_path):
    home = layout(tmp_path)
    folder = home / ".codex/sessions/2026/11/03"
    unrelated = "11111111-0000-4000-8000-00000000000a"
    fork = "eeee5555-0000-4000-8000-000000000005"
    # The unrelated session holds an event equal to the fork's replay; the
    # fork's named parent was not read, so the replay is the fork's to count.
    write(folder / f"rollout-{unrelated}.jsonl", [codex_meta(unrelated, T0), codex_turn(T0, "gpt-5"), codex_tokens(T0, 100, 0, 10)])
    write(
        folder / f"rollout-{fork}.jsonl",
        [
            codex_meta(fork, T1, forked_from="dddd4444-0000-4000-8000-000000000004"),
            codex_turn(T0, "gpt-5"),
            codex_tokens(T0, 100, 0, 10),
            codex_tokens(T2, 130, 0, 15),
        ],
    )
    report, _ = run([home])
    by_id = {s["session_id"]: s for s in report["sessions"]}
    assert by_id[unrelated]["tokens"]["input"] == 100
    assert by_id[fork]["tokens"]["input"] == 130
    assert report["totals"]["tokens"]["input"] == 230
    assert report["notices"] == [
        "codex_replay_unverified: 1 Codex token events from before a fork's start were counted "
        "without a read parent session to check them against; they may repeat tokens the parent already counted"
    ]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert sn.main(["--table", str(home)]) == 0
    assert "notice: codex_replay_unverified: 1 " in out.getvalue()


def test_codex_fork_that_names_no_parent_counts_its_replay_as_unverified(tmp_path):
    home = layout(tmp_path)
    folder = home / ".codex/sessions/2026/11/03"
    parent = "dddd4444-0000-4000-8000-000000000004"
    fork = "eeee5555-0000-4000-8000-000000000005"
    # Without provenance a copy cannot be told from an unrelated session, so
    # the replay is counted and reported, never silently dropped.
    write(folder / f"rollout-{parent}.jsonl", [codex_meta(parent, T0), codex_turn(T0, "gpt-5"), codex_tokens(T0, 100, 0, 10)])
    write(folder / f"rollout-{fork}.jsonl", [codex_meta(fork, T1), codex_turn(T0, "gpt-5"), codex_tokens(T0, 100, 0, 10)])
    report, _ = run([home])
    assert report["totals"]["tokens"]["input"] == 200
    assert report["notices"][0].startswith("codex_replay_unverified: 1 ")


def test_codex_independent_files_without_session_meta_both_count(tmp_path):
    home = layout(tmp_path)
    folder = home / ".codex/sessions/2026/11/03"
    for name in ("rollout-a.jsonl", "rollout-b.jsonl"):
        write(folder / name, [codex_turn(T0, "gpt-5"), codex_tokens(T0, 100, 0, 10)])
    report, _ = run([home])
    assert report["totals"]["tokens"]["input"] == 200
    assert report["notices"] == []


def test_codex_fork_replay_counts_in_the_fork_when_no_parent_was_read(tmp_path):
    home = layout(tmp_path)
    fork = "eeee5555-0000-4000-8000-000000000005"
    write(
        home / ".codex/sessions/2026/11/03/rollout-2026-11-03-fork.jsonl",
        [codex_meta(fork, T1), codex_turn(T0, "gpt-5"), codex_tokens(T0, 100, 0, 10), codex_tokens(T2, 130, 0, 15)],
    )
    report, _ = run([home])
    assert only(report, "codex")["tokens"]["input"] == 130


def test_codex_total_that_goes_down_starts_a_new_count(tmp_path):
    home = layout(tmp_path)
    write(
        home / ".codex/sessions/2026/11/03/rollout-2026-11-03-ffff6666-0000-4000-8000-000000000006.jsonl",
        [codex_meta("ffff6666-0000-4000-8000-000000000006", T0), codex_tokens(T0, 100, 0, 10), codex_tokens(T1, 20, 0, 2)],
    )
    report, _ = run([home])
    assert only(report, "codex")["tokens"]["input"] == 120


def test_cursor_tokens_are_null_not_zero(tmp_path):
    home = layout(tmp_path)
    write(
        home / ".cursor/projects/proj/agent-transcripts/abcd1234-cursor.jsonl",
        [
            {"role": "user", "message": {"content": [{"type": "text", "text": "CANARY ask"}]}},
            {"role": "assistant", "message": {"content": [{"type": "tool_use", "name": "read_file", "input": {"target_file": "/x/CANARY.py"}}]}},
        ],
    )
    report, _ = run([home])
    session = only(report, "cursor")
    assert session["tokens"] == {"input": None, "output": None, "cache_read": None, "cache_write": None}
    assert session["tool_uses_by_category"]["code"] == 1
    row = report["summary"][0]
    assert row["sessions_without_token_counts"] == 1
    assert row["tokens"]["input"] is None
    # No timestamp recorded: the month comes from the file and says so.
    assert session["month_from"] == "file_mtime" and session["month"]


# ---------------------------------------------------------------------------
# Repository activity and tool categories.
# ---------------------------------------------------------------------------


def test_edits_and_commits_counted_per_repository_name(tmp_path):
    home = layout(tmp_path)
    alpha = make_repo(tmp_path, "alpha")
    beta = make_repo(tmp_path, "beta")
    (alpha / "src").mkdir()
    content = [
        tool("Edit", {"file_path": str(alpha / "src" / "CANARY_a.py")}, "toolu_1"),
        tool("Write", {"file_path": "src/CANARY_b.py"}, "toolu_2"),  # relative to cwd
        tool("MultiEdit", {"file_path": str(beta / "CANARY_c.py")}, "toolu_3"),
        tool("Bash", {"command": "git add -A && git commit -m 'CANARY msg'"}, "toolu_4"),
        tool("Bash", {"command": f"git -C {beta} commit -m CANARY"}, "toolu_5"),
        tool("Bash", {"command": f"cd {beta} && SKIP=1 git commit -qm x; git log"}, "toolu_6"),
        tool("Bash", {"command": "git log --grep commit"}, "toolu_7"),
        tool("mcp__gmail__search", {"q": "CANARY"}, "toolu_8"),
        tool("Bash", {"command": "gws calendar events list"}, "toolu_9"),
        tool("mcp__claude-in-chrome__navigate", {"url": "https://CANARY.example"}, "toolu_10"),
        tool("mcp__neotoma__retrieve_entities", {}, "toolu_11"),
        tool("Task", {"prompt": "CANARY"}, "toolu_12"),
    ]
    write(
        home / ".claude/projects/proj/aaaa1111-0000-4000-8000-000000000001-s.jsonl",
        [claude("aaaa1111-0000-4000-8000-000000000001", T0, cwd=str(alpha), usage=usage(1, 1), content=content)],
    )
    report, text = run([home])
    session = only(report, "claude")
    assert session["repository"] == "alpha"
    assert session["file_edits_by_repository"] == {"alpha": 2, "beta": 1}
    assert session["git_commits_by_repository"] == {"alpha": 1, "beta": 2}
    assert session["tool_uses_by_category"] == {
        "code": 7,
        "mail": 1,
        "calendar": 1,
        "browser": 1,
        "database": 1,
        "other": 1,
    }
    totals = report["totals"]["by_repository"]
    assert totals["alpha"] == {"sessions": 1, "tokens": {"input": 1, "output": 1, "cache_read": 0, "cache_write": 0}, "file_edits": 2, "git_commits": 1}
    assert totals["beta"]["file_edits"] == 1 and totals["beta"]["git_commits"] == 2
    assert "CANARY" not in text and str(tmp_path) not in text


def test_tool_categories(tmp_path):
    assert sn.category_of("Edit") == "code"
    assert sn.category_of("Bash", "pytest -q") == "code"
    assert sn.category_of("Bash", "gws gmail users messages list") == "mail"
    assert sn.category_of("Bash", "gws calendar events list") == "calendar"
    assert sn.category_of("mcp__claude-in-chrome__navigate") == "browser"
    assert sn.category_of("WebFetch") == "browser"
    assert sn.category_of("mcp__neotoma__store") == "database"
    assert sn.category_of("Bash", "sqlite3 x.db") == "database"
    assert sn.category_of("Task") == "other"


def test_codex_apply_patch_and_shell_commit_per_repository(tmp_path):
    home = layout(tmp_path)
    gamma = make_repo(tmp_path, "gamma")
    patch = (
        "*** Begin Patch\n*** Update File: a/CANARY.py\n@@\n-x\n+y\n"
        f"*** Add File: {gamma}/b/CANARY2.py\n+z\n*** End Patch\n"
    )
    write(
        home / ".codex/sessions/2026/11/03/rollout-2026-11-03-00007777-0000-4000-8000-000000000007.jsonl",
        [
            codex_meta("00007777-0000-4000-8000-000000000007", T0, cwd=str(gamma)),
            {
                "timestamp": T0,
                "type": "response_item",
                "payload": {"type": "custom_tool_call", "name": "apply_patch", "input": patch, "call_id": "call_1"},
            },
            codex_call(T1, "shell", {"command": ["bash", "-lc", "git commit -am CANARY"], "workdir": str(gamma)}, "call_2"),
            codex_call(T1, "exec_command", {"cmd": "git status"}, "call_3"),
            # A replayed call (same call id) is not counted again.
            codex_call(T1, "shell", {"command": ["bash", "-lc", "git commit -am CANARY"], "workdir": str(gamma)}, "call_2"),
        ],
    )
    report, text = run([home])
    session = only(report, "codex")
    assert session["file_edits_by_repository"] == {"gamma": 2}
    assert session["git_commits_by_repository"] == {"gamma": 1}
    assert session["tool_uses_by_category"]["code"] == 3
    assert "CANARY" not in text


def test_repository_name_from_worktree_and_repos_folder(tmp_path):
    main = make_repo(tmp_path, "delta")
    worktree = tmp_path / "work" / "delta-wt-x"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {main}/.git/worktrees/delta-wt-x\n", encoding="utf-8")
    resolver = sn.RepoResolver()
    assert resolver.name_for(str(worktree / "f.py")) == "delta"
    bare_wt = tmp_path / "work" / "zeta-wt-y"
    bare_wt.mkdir()
    (bare_wt / ".git").write_text(f"gitdir: {tmp_path}/bare/zeta.git/worktrees/zeta-wt-y\n", encoding="utf-8")
    assert resolver.name_for(str(bare_wt / "f.py")) == "zeta"
    gone = tmp_path / "gone" / "repos" / "epsilon-wt-slug" / "f.py"
    assert resolver.name_for(str(gone)) == "epsilon"
    assert resolver.name_for(str(tmp_path / "loose" / "f.py")) == sn.UNRESOLVED
    assert resolver.name_for("relative.py") == sn.UNRESOLVED


def test_git_commit_dirs():
    assert sn.git_commit_dirs("git commit -m x", "/r") == ["/r"]
    assert sn.git_commit_dirs("git -C /other commit", "/r") == ["/other"]
    assert sn.git_commit_dirs("cd sub && git commit; git commit", "/r") == ["/r/sub", "/r/sub"]
    assert sn.git_commit_dirs("git log --grep commit", "/r") == []
    assert sn.git_commit_dirs("bash -lc 'git commit -m y'", "/r") == ["/r"]


# ---------------------------------------------------------------------------
# Summary, failures and safety.
# ---------------------------------------------------------------------------


def test_summary_by_month_and_harness_with_repository_split(tmp_path):
    home = layout(tmp_path)
    alpha = make_repo(tmp_path, "alpha")
    proj = home / ".claude/projects/proj"
    write(proj / "aaaa1111-0000-4000-8000-000000000001-a.jsonl", [claude("aaaa1111-0000-4000-8000-000000000001", T0, msg_id="m1", cwd=str(alpha), usage=usage(10, 1))])
    write(proj / "bbbb2222-0000-4000-8000-000000000002-b.jsonl", [claude("bbbb2222-0000-4000-8000-000000000002", T3, msg_id="m2", cwd=str(alpha), usage=usage(20, 2))])
    write(
        home / ".codex/sessions/2026/11/03/rollout-2026-11-03-dddd4444-0000-4000-8000-000000000004.jsonl",
        [codex_meta("dddd4444-0000-4000-8000-000000000004", T1, cwd=str(alpha)), codex_tokens(T1, 5, 0, 1)],
    )
    report, _ = run([home])
    keys = [(r["month"], r["harness"]) for r in report["summary"]]
    assert keys == [("2026-11", "claude"), ("2026-11", "codex"), ("2026-12", "claude")]
    november = report["summary"][0]
    assert november["sessions"] == 1 and november["tokens"]["input"] == 10
    assert november["by_repository"]["alpha"]["tokens"]["input"] == 10
    assert report["totals"]["sessions"] == 3
    assert report["totals"]["tokens"]["input"] == 35
    # Codex records no cache writes, Claude does: the sum keeps Claude's.
    assert report["totals"]["tokens"]["cache_write"] == 0
    assert report["totals"]["by_repository"]["alpha"]["sessions"] == 3


def test_unparseable_files_and_lines_are_counted_and_reported(tmp_path):
    home = layout(tmp_path)
    proj = home / ".claude/projects/proj"
    write(proj / "aaaa1111-0000-4000-8000-000000000001-bad.jsonl", ["not json CANARY", "{also not"])
    write(proj / "bbbb2222-0000-4000-8000-000000000002-mixed.jsonl", [claude("bbbb2222-0000-4000-8000-000000000002", T0, usage=usage(1, 1)), "CANARY broken line"])
    (proj / "cccc3333-0000-4000-8000-000000000003-empty.jsonl").write_text("", encoding="utf-8")
    report, text = run([home])
    files = report["files"]["claude"]
    assert files["seen"] == 3 and files["read"] == 1
    assert files["lines_unparseable"] == 3
    assert files["not_read_or_incomplete"] == {"empty": 1, "unparseable": 1}
    assert [s["session_id"] for s in report["sessions"]] == ["bbbb2222-0000-4000-8000-000000000002"]
    assert "CANARY" not in text


def test_unreadable_zst_is_counted_as_skipped(tmp_path):
    home = layout(tmp_path)
    target = home / ".codex/sessions/2026/11/03/rollout-2026-11-03-00008888-0000-4000-8000-000000000008.jsonl.zst"
    target.write_bytes(b"\x28\xb5\x2f\xfd")
    original = sr._zstd_stream

    def unavailable(path):
        raise sr.ZstdUnavailable()

    sr._zstd_stream = unavailable
    try:
        report, _ = run([home])
    finally:
        sr._zstd_stream = original
    assert report["files"]["codex"]["not_read_or_incomplete"] == {"skipped_zstd_unavailable": 1}
    assert report["notices"]


def test_oversized_line_marks_file_incomplete_and_keeps_what_was_read(tmp_path):
    home = layout(tmp_path)
    proj = home / ".claude/projects/proj"
    first = json.dumps(claude("aaaa1111-0000-4000-8000-000000000001", T0, usage=usage(1, 1)))
    write(proj / "aaaa1111-0000-4000-8000-000000000001-big.jsonl", [first, "x" * (len(first) + 100)])
    original = sr.MAX_LINE_BYTES
    sr.MAX_LINE_BYTES = len(first) + 10
    try:
        report, _ = run([home])
    finally:
        sr.MAX_LINE_BYTES = original
    assert report["files"]["claude"]["not_read_or_incomplete"] == {"incomplete_oversized_line": 1}
    assert only(report, "claude")["tokens"]["input"] == 1


def test_oversized_first_line_is_counted_once(tmp_path):
    home = layout(tmp_path)
    write(home / ".claude/projects/proj/aaaa1111-0000-4000-8000-000000000001-big.jsonl", ["x" * 200])
    original = sr.MAX_LINE_BYTES
    sr.MAX_LINE_BYTES = 32
    try:
        report, _ = run([home])
    finally:
        sr.MAX_LINE_BYTES = original
    assert report["files"]["claude"]["not_read_or_incomplete"] == {"incomplete_oversized_line": 1}
    assert report["sessions"] == []


def test_report_holds_no_transcript_text_paths_or_commands(tmp_path):
    home = layout(tmp_path)
    secret_dir = tmp_path / "CANARYdir"
    content = [
        tool("Bash", {"command": "echo CANARYcommand && git commit -m CANARYmsg"}, "toolu_1"),
        tool("Read", {"file_path": str(secret_dir / "CANARYfile.py")}, "toolu_2"),
    ]
    write(
        home / ".claude/projects/proj/aaaa1111-0000-4000-8000-000000000001-s.jsonl",
        [
            claude("aaaa1111-0000-4000-8000-000000000001", T0, cwd=str(secret_dir), usage=usage(1, 1), content=content),
            claude("aaaa1111-0000-4000-8000-000000000001", T1, msg_id="m2", model="CANARY model with spaces", usage=usage(1, 1)),
        ],
    )
    write(
        home / ".claude/projects/proj/CANARY name.jsonl",
        [claude("not a plain id CANARY", T1, msg_id="m3", usage=usage(1, 1))],
    )
    report, text = run([home])
    assert "CANARY" not in text
    assert str(tmp_path) not in text
    by_model = {m for s in report["sessions"] for m in s["tokens_by_model"]}
    assert "other" in by_model
    assert all(s["session_id"].startswith(("aaaa1111-0000-4000-8000-000000000001", "h-")) for s in report["sessions"])


def test_model_and_repository_names_only_in_plain_identifier_form():
    for name in ("claude-opus-5-5", "gpt-5.1-codex", "gpt-4o-mini", "o3", "gpt-oss:20b", "claude-sonnet-4-5-20250929"):
        assert sn._model_name(name) == name
    rejected = (
        "/home/CANARY/model",
        "org/CANARY-model",
        "CANARY@example",
        "claude opus",
        "claude-sonnet@20240620",
        "Claude-Opus",
        "a" * 13,
        "claude-0a1b2c3d",
        "claude-1234567890",
        "0f" * 20,
        "deadbeef-0000-4000-8000-000000000000",
        "",
        None,
        5,
    )
    for name in rejected:
        assert sn._model_name(name) == sn.OTHER, name
    assert sn._plain_name("markmhendrickson") == "markmhendrickson"
    assert sn._plain_name("my-repo-v2") == "my-repo-v2"
    for name in ("CANARY@host", "has space", "x" * 30, "py0a1b2c3", "a:b", "my-repo.v2"):
        assert sn._plain_name(name) == sn.OTHER, name


# Synthetic shapes only: documentation ranges and reserved names, no real host.
ACCEPTED_MODELS = ("claude-opus-5-5", "gpt-5.1-codex", "claude-3.5-sonnet", "name-4.5", "gpt-oss:20b", "o3")
ACCEPTED_REPOS = ("ateles", "name-4.5", "my_repo-v2", "Neotoma")
REJECTED_SHAPES = (
    "192.0.2.1",
    "192.0.2.1:8080",
    "model-192.0.2.1",
    "192.0.2.1-suffix",
    "x192.0.2.1y",
    "10.1",
    "10.1:22",
    "host.example.invalid",
    "example.invalid",
    "example.invalid/path",
    "a1.b2",
    "name.v2",
    "fe80::1",
    "2001:db8::8a2e:370:7334",
    "2001:db8:0:0:1:0:0:1",
    "http://example.invalid",
    "https://example.invalid:443/x",
    "user@example.invalid",
    "localhost:8080",
    "gpt-5.1:443",
    "dir/name",
    "dir\\name",
    "with space",
    "ctl\x07name",
    "tab\tname",
    "n" * 41,
    "12345",
)


def test_identifier_allow_list_tables():
    for name in ACCEPTED_MODELS:
        assert sn._model_name(name) == name, name
    for name in ACCEPTED_REPOS:
        assert sn._plain_name(name) == name, name
    for shape in REJECTED_SHAPES:
        assert sn._model_name(shape) == sn.OTHER, shape
        assert sn._plain_name(shape) == sn.OTHER, shape


def _every_route_home(tmp_path: Path, model: str, repo_name: str) -> Path:
    """One Claude and one Codex session whose model is ``model`` and whose
    working directory, edited file and commit are in a repository named
    ``repo_name``, so the name reaches every printed key."""
    home = layout(tmp_path)
    repo = make_repo(tmp_path, repo_name)
    content = [
        tool("Edit", {"file_path": str(repo / "f.py")}, "toolu_e"),
        tool("Bash", {"command": "git commit -m x"}, "toolu_c"),
    ]
    write(
        home / ".claude/projects/proj/aaaa1111-0000-4000-8000-000000000001.jsonl",
        [claude("aaaa1111-0000-4000-8000-000000000001", T0, model=model, usage=usage(1, 1), content=content, cwd=str(repo))],
    )
    write(
        home / ".codex/sessions/2026/11/03/rollout-dddd4444-0000-4000-8000-000000000004.jsonl",
        [
            codex_meta("dddd4444-0000-4000-8000-000000000004", T0, cwd=str(repo)),
            codex_turn(T0, model, cwd=str(repo)),
            codex_tokens(T0, 5, 0, 1),
            codex_call(T0, "apply_patch", {"input": f"*** Begin Patch\n*** Update File: {repo / 'g.py'}\n*** End Patch"}, "call_1"),
        ],
    )
    return home


def _table(home: Path) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert sn.main(["--table", str(home)]) == 0
    return out.getvalue()


def test_rejected_shapes_print_as_other_on_every_route(tmp_path):
    for index, shape in enumerate(REJECTED_SHAPES):
        case = tmp_path / f"case{index}"
        # A repository directory cannot hold a slash; that shape reaches the
        # model routes only.
        repo_name = shape if "/" not in shape else f"r{index}"
        home = _every_route_home(case, shape, repo_name)
        report, text = run([home])
        table = _table(home)
        for printed in (text, table):
            assert shape not in printed and json.dumps(shape)[1:-1] not in printed, shape
        for session in report["sessions"]:
            assert list(session["tokens_by_model"]) == ["other"], shape
            if "/" not in shape:
                assert session["repository"] == "other", shape
                assert session["file_edits_by_repository"] == {"other": 1}, shape
        claude_session = only(report, "claude")
        if "/" not in shape:
            assert claude_session["git_commits_by_repository"] == {"other": 1}, shape
            assert set(report["totals"]["by_repository"]) == {"other"}, shape


def test_accepted_names_print_as_themselves_on_every_route(tmp_path):
    for index, (model, repo_name) in enumerate(zip(ACCEPTED_MODELS, ACCEPTED_REPOS * 2)):
        home = _every_route_home(tmp_path / f"case{index}", model, repo_name)
        report, _ = run([home])
        for session in report["sessions"]:
            assert list(session["tokens_by_model"]) == [model]
            assert session["repository"] == repo_name
            assert session["file_edits_by_repository"] == {repo_name: 1}
        assert only(report, "claude")["git_commits_by_repository"] == {repo_name: 1}
        assert any(line.split()[:1] == [repo_name] for line in _table(home).splitlines())


def test_output_sites_refuse_a_stored_key_that_fails_the_allow_list():
    # Defence in depth: a key that reached a session by any route is checked
    # again where it is printed.
    session = sn.Session("claude", "aaaa1111-0000-4000-8000-000000000001")
    session.add_tokens("192.0.2.1", {"input": 1})
    session.add_tokens("gpt-5", {"input": 2})
    session.edits.update({"host.example.invalid": 1, "fe80::1": 2, "ateles": 3})
    session.commits.update({"192.0.2.1:22": 1})
    out = sn._session_out(session, sn.RepoResolver())
    assert out["tokens_by_model"]["other"]["input"] == 1 and out["tokens_by_model"]["gpt-5"]["input"] == 2
    assert out["file_edits_by_repository"] == {"ateles": 3, "other": 3}
    assert out["git_commits_by_repository"] == {"other": 1}
    table = sn.format_table(
        {
            "summary": [],
            "totals": {"by_repository": {"192.0.2.1": {"sessions": 1, "tokens": sn._empty_tokens(), "file_edits": 0, "git_commits": 0}}},
            "inputs_missing": 0,
            "files": {},
            "notices": [],
        }
    )
    assert "192.0.2.1" not in table and "other  1" in table


def test_transcript_strings_in_odd_forms_print_as_other_or_hash(tmp_path):
    home = layout(tmp_path)
    sid = "aaaa1111-0000-4000-8000-000000000001"
    odd_repo = tmp_path / "gone" / "repos" / "CANARYx0a1b2c3" / "f.py"
    write(
        home / ".claude/projects/proj/s1.jsonl",
        [
            claude(
                sid,
                T0,
                msg_id="m1",
                model="/home/CANARY/models/x",
                usage=usage(1, 1),
                content=[tool("Edit", {"file_path": str(odd_repo)}, "toolu_1")],
            ),
            claude(sid, T1, msg_id="m2", model="CANARY@example.invalid", usage=usage(2, 1)),
            claude(sid, T1, msg_id="m3", model="claude-0a1b2c3d4e5f", usage=usage(4, 1)),
        ],
    )
    write(
        home / ".codex/sessions/2026/11/03/rollout-s2.jsonl",
        [codex_meta("CANARY-not-a-uuid-token", T0), codex_turn(T0, "org/CANARY"), codex_tokens(T0, 8, 0, 1)],
    )
    report, text = run([home])
    assert "CANARY" not in text and str(tmp_path) not in text
    claude_session = only(report, "claude")
    assert claude_session["session_id"] == sid
    assert list(claude_session["tokens_by_model"]) == ["other"]
    assert claude_session["tokens_by_model"]["other"]["input"] == 7
    assert claude_session["file_edits_by_repository"] == {"other": 1}
    codex_session = only(report, "codex")
    assert codex_session["session_id"].startswith("h-")
    assert list(codex_session["tokens_by_model"]) == ["other"]


def test_writes_nothing_and_leaves_transcripts_unchanged(tmp_path):
    home = layout(tmp_path)
    write(home / ".claude/projects/proj/aaaa1111-0000-4000-8000-000000000001-s.jsonl", [claude("aaaa1111-0000-4000-8000-000000000001", T0, usage=usage(1, 1))])

    def snapshot():
        return sorted(
            (str(p), p.stat().st_size, p.stat().st_mtime_ns)
            for p in tmp_path.rglob("*")
        )

    before = snapshot()
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        run([home])
    finally:
        os.chdir(cwd)
    assert snapshot() == before


def test_missing_inputs_are_counted_not_fatal(tmp_path):
    report, _ = run([tmp_path / "absent"])
    assert report["inputs_missing"] == 1 and report["sessions"] == []


def test_table_output_is_numbers_and_names(tmp_path):
    home = layout(tmp_path)
    write(home / ".claude/projects/proj/aaaa1111-0000-4000-8000-000000000001-s.jsonl", [claude("aaaa1111-0000-4000-8000-000000000001", T0, usage=usage(1, 2))])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert sn.main(["--table", str(home)]) == 0
    assert "2026-11" in out.getvalue() and "CANARY" not in out.getvalue()


def test_table_reports_missing_inputs_unread_files_and_notices(tmp_path):
    home = layout(tmp_path)
    proj = home / ".claude/projects/proj"
    write(proj / "s1.jsonl", [claude("aaaa1111-0000-4000-8000-000000000001", T0, usage=usage(1, 2)), "CANARY broken line"])
    write(proj / "s2.jsonl", ["not json CANARY"])
    (proj / "s3.jsonl").write_text("", encoding="utf-8")
    (home / ".codex/sessions/2026/11/03/rollout-z.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd")
    original = sr._zstd_stream

    def unavailable(path):
        raise sr.ZstdUnavailable()

    sr._zstd_stream = unavailable
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            assert sn.main(["--table", str(home), str(tmp_path / "absent")]) == 0
    finally:
        sr._zstd_stream = original
    text = out.getvalue()
    assert "inputs_missing: 1" in text
    assert "files claude: seen=3 read=1 not_read_or_incomplete=2 (empty=1, unparseable=1) lines_unparseable=2" in text
    assert "files codex: seen=1 read=0 not_read_or_incomplete=1 (skipped_zstd_unavailable=1) lines_unparseable=0" in text
    assert "notice: zstd_unavailable" in text
    assert "CANARY" not in text and str(tmp_path) not in text


def test_table_says_when_nothing_was_skipped(tmp_path):
    home = layout(tmp_path)
    write(home / ".claude/projects/proj/s1.jsonl", [claude("aaaa1111-0000-4000-8000-000000000001", T0, usage=usage(1, 2))])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert sn.main(["--table", str(home)]) == 0
    text = out.getvalue()
    assert "inputs_missing: 0" in text
    assert "files claude: seen=1 read=1 not_read_or_incomplete=0 (none) lines_unparseable=0" in text


def test_refuses_to_run_with_a_network_module_loaded(tmp_path):
    original = sr.network_modules_loaded
    sr.network_modules_loaded = lambda: ["socket"]
    out = io.StringIO()
    try:
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(out):
            code = sn.cli([str(tmp_path)])
    finally:
        sr.network_modules_loaded = original
    assert code == 2 and out.getvalue() == ""


def _child_env() -> dict:
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "SYSTEMROOT", "TMPDIR")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_cli(script: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", "-B", str(script), *args],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=120,
        check=False,
    )


def test_cli_runs_as_a_program_on_synthetic_records(tmp_path):
    home = layout(tmp_path)
    write(home / ".claude/projects/proj/aaaa1111-0000-4000-8000-000000000001-s.jsonl", [claude("aaaa1111-0000-4000-8000-000000000001", T0, usage=usage(3, 4))])
    result = _run_cli(SCRIPT, str(home))
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    session = only(report, "claude")
    assert (session["tokens"]["input"], session["tokens"]["output"]) == (3, 4)
    assert "CANARY" not in result.stdout + result.stderr
    assert str(tmp_path) not in result.stdout + result.stderr


def test_cli_refuses_when_the_script_loads_a_network_module(tmp_path):
    # A copy of the script that imports a network module itself, beside a copy
    # of the reader it imports: run as a program, it must refuse.
    copy_dir = tmp_path / "copy"
    copy_dir.mkdir()
    shutil.copy(SCRIPT.parent / "session_redactor.py", copy_dir / "session_redactor.py")
    source = SCRIPT.read_text(encoding="utf-8")
    anchor = "import argparse\n"
    assert source.count(anchor) == 1
    (copy_dir / "session_numbers.py").write_text(source.replace(anchor, anchor + "import socket\n"), encoding="utf-8")
    home = layout(tmp_path)
    write(home / ".claude/projects/proj/aaaa1111-0000-4000-8000-000000000001-s.jsonl", [claude("aaaa1111-0000-4000-8000-000000000001", T0, usage=usage(3, 4))])
    result = _run_cli(copy_dir / "session_numbers.py", str(home))
    assert result.returncode == 2
    assert "refusing to run: network module loaded (socket)" in result.stderr
    assert result.stdout == ""
