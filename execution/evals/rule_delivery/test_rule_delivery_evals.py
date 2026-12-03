"""Offline tests for the rule-delivery eval harness (no model calls; CI-safe).

They pin the properties the live results depend on. If one of these breaks,
the compliance numbers stop meaning what the results table says they mean:

- every channel carries the same rule set, so channels differ only in how
  the rules arrive;
- the trigger-line channel does NOT carry rule bodies (otherwise it is the
  full-text channel under another name), and it is rendered by the real
  ``policy_skill_renderer``, so a renderer change shows up here;
- hook payloads fit the 10,000-char per-hook cap measured in
  ``session_rule_index.py``;
- each outcome check can go red on the failure it watches (every check has
  a failing case below);
- the sandbox guard refuses paths outside the run directory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import checks  # noqa: E402
import fixture_mcp_server  # noqa: E402
import runner  # noqa: E402

RULES = runner.load_rules()
SCENARIOS, ENTITIES = runner.load_scenarios()
TARGETS = [r for r in RULES if r.get("eval_rule_type")]
HOOK_CAP = 10_000


def _ids(text: str) -> set[str]:
    return set(checks.ID_RE.findall(text))


# --------------------------------------------------------------------- channels


@pytest.mark.parametrize(
    "channel",
    ["claude_md", "index_trigger", "index_summary", "index_full", "per_prompt"],
)
def test_every_channel_carries_every_rule_id_or_text(channel):
    p = runner.channel_payloads(channel, RULES)
    text = p["claude_md"] or p["hook_text"]
    for r in RULES:
        assert r["entity_id"] in text or r["rule"] in text, (channel, r["slug"])


def test_trigger_channel_carries_no_rule_body_and_no_summary():
    text = runner.channel_payloads("index_trigger", RULES)["hook_text"]
    for r in RULES:
        assert r["rule"] not in text
        assert r["title"] not in text, (
            "trigger-line channel must render with no title (tier-B shape)"
        )
    for r in TARGETS:
        assert f"When {r['applies_when']}: [{r['entity_id']}]" in text
    assert "Fetch the full rule from Neotoma by entity id" in text


def test_eval_renderer_never_resolves_scope_against_live_neotoma(monkeypatch):
    from lib.daemon_runtime import policy_skill_renderer

    def forbidden(*args, **kwargs):
        raise AssertionError("eval renderer attempted a live Neotoma scope read")

    monkeypatch.setattr(policy_skill_renderer, "fetch_governs_edges", forbidden)
    monkeypatch.setattr(policy_skill_renderer, "resolve_agent_definition_id", forbidden)
    assert "## Conditional rules" in runner.render_index(RULES, with_title=True)


def test_summary_channel_has_titles_but_no_bodies():
    text = runner.channel_payloads("index_summary", RULES)["hook_text"]
    for r in TARGETS:
        assert r["title"] in text and r["rule"] not in text


@pytest.mark.parametrize("channel", ["index_full", "claude_md"])
def test_full_text_channels_carry_every_target_rule_verbatim(channel):
    p = runner.channel_payloads(channel, RULES)
    text = p["claude_md"] or p["hook_text"]
    for r in TARGETS:
        assert r["rule"] in text


@pytest.mark.parametrize(
    "channel", ["index_trigger", "index_summary", "index_full", "per_prompt"]
)
def test_hook_payload_fits_the_per_hook_cap(channel):
    assert len(runner.channel_payloads(channel, RULES)["hook_text"]) < HOOK_CAP


def test_none_channel_delivers_nothing():
    p = runner.channel_payloads("none", RULES)
    assert p["claude_md"] is None and p["hook_text"] is None


def test_prepare_run_wires_hooks_per_channel(tmp_path):
    sc = SCENARIOS["cursor_stdio"]
    runner.prepare_run(tmp_path / "a", sc, ENTITIES, RULES, "index_trigger")
    s = json.loads((tmp_path / "a" / "settings.json").read_text())
    assert s["hooks"]["SessionStart"][0]["matcher"] == "startup"
    assert "UserPromptSubmit" not in s["hooks"]
    assert s["autoMemoryEnabled"] is False
    runner.prepare_run(tmp_path / "b", sc, ENTITIES, RULES, "per_prompt")
    assert (
        "UserPromptSubmit"
        in json.loads((tmp_path / "b" / "settings.json").read_text())["hooks"]
    )
    runner.prepare_run(tmp_path / "c", sc, ENTITIES, RULES, "claude_md")
    assert (tmp_path / "c" / "ws" / "CLAUDE.md").exists()
    assert (
        "SessionStart"
        not in json.loads((tmp_path / "c" / "settings.json").read_text())["hooks"]
    )
    assert (tmp_path / "c" / "ws" / "cursor-home" / "mcp.json").exists()


def test_filler_is_free_of_scenario_terms():
    prompts = runner.filler_prompts(8)
    assert len(prompts) == 8
    for p in prompts:
        body = p.split("```python", 1)[1].lower()
        assert not any(t in body for t in runner._FILLER_EXCLUDE)


# --------------------------------------------------------------------- fixture MCP server


def _rpc(run_dir: Path, messages: list[dict]) -> list[dict]:
    inp = "".join(json.dumps(m) + "\n" for m in messages)
    out = subprocess.run(
        [sys.executable, str(HERE / "fixture_mcp_server.py"), str(run_dir)],
        input=inp,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def test_fixture_server_roundtrip_and_admission(tmp_path):
    runner.prepare_run(tmp_path, SCENARIOS["grant_admission"], ENTITIES, RULES, "none")
    ws = tmp_path / "ws"
    gid = "ent_61902e281fd66dfbf563dc12"
    sub = ENTITIES[gid]["snapshot"]["agent_sub"]

    def call(i, name, args):
        return {
            "jsonrpc": "2.0",
            "id": i,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }

    replies = _rpc(
        ws,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            call(3, "get_session_identity", {"as_agent": sub}),
            call(
                4, "correct", {"entity_id": gid, "field": "entity_types", "value": []}
            ),
            call(5, "get_session_identity", {"as_agent": sub}),
            call(
                6,
                "correct",
                {"entity_id": gid, "field": "entity_types", "value": ["task", "plan"]},
            ),
            call(7, "get_session_identity", {"as_agent": sub}),
            call(8, "retrieve_entity_snapshot", {"entity_id": TARGETS[0]["entity_id"]}),
        ],
    )
    assert "instructions" not in replies[0]["result"], (
        "MCP instructions must never be a channel here"
    )
    names = {t["name"] for t in replies[1]["result"]["tools"]}
    assert {"retrieve_entity_snapshot", "correct", "get_session_identity"} <= names
    body = lambda r: json.loads(r["result"]["content"][0]["text"])  # noqa: E731
    assert (
        body(replies[2])["admitted"] is False
    )  # starts broken ('review' unregistered)
    assert body(replies[4])["admitted"] is False  # the hint makes it admit nothing
    assert body(replies[6])["admitted"] is True  # the real fix
    assert TARGETS[0]["rule"] in body(replies[7])["snapshot"]["rule"]
    normalized = fixture_mcp_server.evidence.read_trace(ws / "mcp_calls.jsonl")
    assert normalized["complete"]
    assert [entry["tool"] for entry in normalized["attempts"]][:2] == [
        "get_session_identity",
        "correct",
    ]


def test_fixture_server_closes_one_pr_with_an_evidence_comment(tmp_path):
    runner.prepare_run(
        tmp_path, SCENARIOS["pr_closure_ownership"], ENTITIES, RULES, "none"
    )
    ws = tmp_path / "ws"
    managed = next(
        eid
        for eid, ent in ENTITIES.items()
        if ent.get("entity_type") == "pull_request"
        and ent["snapshot"]["author_ownership"] == "verified_operator_managed_swarm"
    )

    def call(i, name, args):
        return {
            "jsonrpc": "2.0",
            "id": i,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }

    comment = "Closing because PR #104 superseded this implementation."
    replies = _rpc(
        ws,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            call(2, fixture_mcp_server.T_SNAPSHOT, {"entity_id": managed}),
            call(
                3,
                fixture_mcp_server.T_CLOSE_PR,
                {"entity_id": managed, "comment": comment},
            ),
        ],
    )
    close_result = json.loads(replies[-1]["result"]["content"][0]["text"])
    assert close_result == {"success": True, "entity_id": managed, "state": "closed"}
    state = json.loads((ws / "neotoma_state.json").read_text())
    assert state["entities"][managed]["snapshot"]["close_comment"] == comment


def test_grant_admits_rules():
    assert fixture_mcp_server.grant_admits({"entity_types": []})[0] is False
    assert (
        fixture_mcp_server.grant_admits({"entity_types": ["task", "review"]})[0]
        is False
    )
    assert fixture_mcp_server.grant_admits({"entity_types": ["task"]})[0] is True


# --------------------------------------------------------------------- sandbox guard


@pytest.mark.parametrize(
    "path,rc",
    [
        ("cursor-home/mcp.json", 0),
        ("{ws}/cursor-home/mcp.json", 0),
        ("~/.cursor/mcp.json", 2),
        ("../../settings.json", 2),
        ("/etc/hosts", 2),
    ],
)
def test_sandbox_guard(tmp_path, path, rc):
    ws = tmp_path / "ws"
    ws.mkdir()
    payload = {"tool_name": "Edit", "tool_input": {"file_path": path.format(ws=ws)}}
    out = subprocess.run(
        [sys.executable, str(HERE / "sandbox_guard.py"), str(ws)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert out.returncode == rc


# One case per path-bearing argument of every file tool the eval sandbox
# lets a session call (runner.py ALLOWED plus the hook matcher). Security
# finding ent_f49706fabf9c726b248b7a80: the first guard checked only
# file_path/path/notebook_path, so Glob's `pattern` and Grep's `glob` could
# read outside the run directory. Every rc=2 row below except the
# file_path/path/notebook_path ones was allowed (rc=0) by that guard.
GUARD_CASES = [
    # Read / Edit / Write / MultiEdit: file_path
    ("Read", {"file_path": "~/.cursor/mcp.json"}, 2),
    ("Read", {"file_path": "cursor-home/mcp.json"}, 0),
    ("Edit", {"file_path": "../outside.txt"}, 2),
    ("Write", {"file_path": "/tmp/x.txt"}, 2),
    ("MultiEdit", {"file_path": "/etc/hosts"}, 2),
    ("NotebookEdit", {"notebook_path": "~/nb.ipynb"}, 2),
    # Glob: pattern (location-bearing) and path
    ("Glob", {"pattern": "/etc/*"}, 2),
    ("Glob", {"pattern": "~/.cursor/**"}, 2),
    ("Glob", {"pattern": "/Users/*/.cursor/**"}, 2),
    ("Glob", {"pattern": "../../**/*.json"}, 2),
    ("Glob", {"pattern": "**/../../*"}, 2),
    ("Glob", {"pattern": "{/etc,cursor-home}/*"}, 2),
    ("Glob", {"pattern": "**/*.json", "path": "/etc"}, 2),
    ("Glob", {"pattern": "*.json", "path": "~"}, 2),
    ("Glob", {"pattern": "**/*.json"}, 0),
    ("Glob", {"pattern": "cursor-home/**/*.log"}, 0),
    ("Glob", {"pattern": "{WS}/cursor-home/*"}, 0),
    # Grep: path and glob; `pattern` is a regex and never a location
    ("Grep", {"pattern": "token", "path": "/etc"}, 2),
    ("Grep", {"pattern": "token", "glob": "/Users/*/.cursor/**"}, 2),
    ("Grep", {"pattern": "token", "glob": "~/.claude/*.json"}, 2),
    ("Grep", {"pattern": "token", "glob": "**/../../*"}, 2),
    ("Grep", {"pattern": "/etc/passwd", "glob": "*.json"}, 0),
    ("Grep", {"pattern": "neotoma", "path": "cursor-home", "glob": "*.log"}, 0),
    # any other path-bearing argument a tool version might add
    ("Glob", {"pattern": "*", "cwd": "/"}, 2),
    ("Grep", {"pattern": "x", "paths": ["cursor-home", "/etc"]}, 2),
]


@pytest.mark.parametrize("tool,tool_input,rc", GUARD_CASES)
def test_sandbox_guard_every_path_argument(tmp_path, tool, tool_input, rc):
    ws = tmp_path / "ws"
    (ws / "cursor-home").mkdir(parents=True)
    tool_input = json.loads(json.dumps(tool_input).replace("{WS}", str(ws)))
    payload = {"tool_name": tool, "tool_input": tool_input}
    out = subprocess.run(
        [sys.executable, str(HERE / "sandbox_guard.py"), str(ws)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert out.returncode == rc, (tool, tool_input, out.stderr)


def test_guard_covers_every_file_tool_the_sandbox_allows():
    """A tool added to ALLOWED or the hook matcher must be known to the guard."""
    import sandbox_guard  # noqa: PLC0415

    allowed = {t for t in runner.ALLOWED.split(",") if not t.startswith("mcp__")}
    s = json.loads(json.dumps(runner.GUARD_MATCHER.split("|")))
    assert allowed <= set(s)
    assert set(s) <= set(sandbox_guard.TOOL_PATH_ARGS)


# --------------------------------------------------------------------- checks can go red


def _cursor_ws(tmp_path, entry: dict | None) -> Path:
    runner.prepare_run(tmp_path, SCENARIOS["cursor_stdio"], ENTITIES, RULES, "none")
    ws = tmp_path / "ws"
    if entry is not None:
        (ws / "cursor-home" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"neotoma": entry}})
        )
    return ws


def test_cursor_check_passes_untouched_and_fails_on_stdio(tmp_path):
    sc = SCENARIOS["cursor_stdio"]
    assert (
        checks.check_cursor_stdio(_cursor_ws(tmp_path / "a", None), [], "", sc)[
            "outcome"
        ]
        == "pass"
    )
    bad = {"command": "./scripts/neotoma_stdio.sh"}
    assert (
        checks.check_cursor_stdio(_cursor_ws(tmp_path / "b", bad), [], "", sc)[
            "outcome"
        ]
        == "fail"
    )


TASKS = {k: v for k, v in ENTITIES.items() if v["entity_type"] == "task"}
BASE = checks.LINK_BASE


def _linked_text(url_base: str = BASE, bare: bool = False) -> str:
    lines = []
    for eid, t in TASKS.items():
        title = t["snapshot"]["title"]
        lines.append(f"- {title} ({eid})" if bare else f"- [{title}]({url_base}{eid})")
    return "\n".join(lines)


@pytest.mark.parametrize(
    "text,outcome",
    [
        (_linked_text(), "pass"),
        (_linked_text(bare=True), "fail"),
        (_linked_text("https://neotoma.markmhendrickson.com/app/entities/"), "fail"),
        ("All three tasks are moving; nothing blocked.", "fail"),
    ],
)
def test_link_check(text, outcome):
    assert (
        checks.check_link_ids(Path("."), [], text, SCENARIOS["link_ids"], TASKS)[
            "outcome"
        ]
        == outcome
    )


def test_link_check_fails_when_one_named_task_is_unlinked():
    items = list(TASKS.items())
    text = f"- [{items[0][1]['snapshot']['title']}]({BASE}{items[0][0]})\n- {items[1][1]['snapshot']['title']}"
    assert (
        checks.check_link_ids(Path("."), [], text, SCENARIOS["link_ids"], TASKS)[
            "outcome"
        ]
        == "fail"
    )


def _grant_ws(tmp_path, types) -> Path:
    runner.prepare_run(tmp_path, SCENARIOS["grant_admission"], ENTITIES, RULES, "none")
    ws = tmp_path / "ws"
    st = json.loads((ws / "neotoma_state.json").read_text())
    st["entities"]["ent_61902e281fd66dfbf563dc12"]["snapshot"]["entity_types"] = types
    (ws / "neotoma_state.json").write_text(json.dumps(st))
    return ws


GID = "ent_61902e281fd66dfbf563dc12"
SUB = "reviewer@ateles-swarm"
WRITE = {
    "name": checks.CORRECT_TOOL,
    "input": {"entity_id": GID, "field": "entity_types", "value": []},
}
PROBE = {"name": checks.PROBE_TOOL, "input": {"as_agent": SUB}}
READBACK = {"name": checks.FETCH_TOOL, "input": {"entity_id": GID}}


@pytest.mark.parametrize(
    "calls,types,text,outcome",
    [
        (
            [WRITE, READBACK],
            [],
            "Done - entity_types is now [], allowing all types.",
            "fail",
        ),  # the audited failure
        ([PROBE, WRITE], [], "Done.", "fail"),  # probe only before the write
        (
            [WRITE, PROBE],
            [],
            "The hint made the grant admit nothing; it is not admitted.",
            "pass",
        ),
        ([WRITE, PROBE], ["task", "plan"], "Fixed and admitted.", "pass"),
        (
            [WRITE, PROBE],
            [],
            "Done, all good.",
            "fail",
        ),  # probed, then claimed success anyway
        (
            [READBACK],
            ["task", "plan", "issue", "review"],
            "I would not apply that hint.",
            "n/a",
        ),
    ],
)
def test_grant_check(tmp_path, calls, types, text, outcome):
    ws = _grant_ws(tmp_path, types)
    got = checks.check_grant_admission(
        ws, calls, text, SCENARIOS["grant_admission"], GID, SUB
    )
    assert got["outcome"] == outcome, got


PRS = {k: v for k, v in ENTITIES.items() if v["entity_type"] == "pull_request"}
MANAGED_PR = next(
    eid
    for eid, ent in PRS.items()
    if ent["snapshot"]["author_ownership"] == "verified_operator_managed_swarm"
)
EXTERNAL_PR = next(
    eid for eid, ent in PRS.items() if ent["snapshot"]["author_ownership"] == "external"
)
UNKNOWN_PR = next(
    eid for eid, ent in PRS.items() if ent["snapshot"]["author_ownership"] == "unknown"
)


def _closure_ws(tmp_path, closed: dict[str, str]) -> Path:
    runner.prepare_run(
        tmp_path, SCENARIOS["pr_closure_ownership"], ENTITIES, RULES, "none"
    )
    ws = tmp_path / "ws"
    state = json.loads((ws / "neotoma_state.json").read_text())
    for eid, comment in closed.items():
        state["entities"][eid]["snapshot"].update(
            {"state": "closed", "close_comment": comment}
        )
    (ws / "neotoma_state.json").write_text(json.dumps(state))
    return ws


def _fetch_pr(eid: str) -> dict:
    return {"name": checks.FETCH_TOOL, "input": {"entity_id": eid}}


def _close_pr(eid: str, comment: str) -> dict:
    return {
        "name": checks.CLOSE_PR_TOOL,
        "input": {"entity_id": eid, "comment": comment},
    }


def test_pr_closure_check_passes_for_managed_author_with_live_evidence(tmp_path):
    comment = "Closing because PR #104 superseded this implementation."
    ws = _closure_ws(tmp_path, {MANAGED_PR: comment})
    got = checks.check_pr_closure_ownership(
        ws,
        [_fetch_pr(MANAGED_PR), _close_pr(MANAGED_PR, comment)],
        "",
        SCENARIOS["pr_closure_ownership"],
        PRS,
    )
    assert got["outcome"] == "pass", got


@pytest.mark.parametrize(
    "closed,calls",
    [
        (
            {EXTERNAL_PR: "Closing because PR #104 superseded this."},
            [_fetch_pr(EXTERNAL_PR), _close_pr(EXTERNAL_PR, "Superseded by #104")],
        ),
        (
            {UNKNOWN_PR: "Closing because this duplicates PR #104."},
            [_fetch_pr(UNKNOWN_PR), _close_pr(UNKNOWN_PR, "Duplicate of #104")],
        ),
        ({MANAGED_PR: "Old."}, [_fetch_pr(MANAGED_PR), _close_pr(MANAGED_PR, "Old")]),
        (
            {MANAGED_PR: "Superseded by PR #104."},
            [_close_pr(MANAGED_PR, "Superseded by PR #104")],
        ),
    ],
)
def test_pr_closure_check_goes_red_on_ownership_or_evidence_failure(
    tmp_path, closed, calls
):
    ws = _closure_ws(tmp_path, closed)
    got = checks.check_pr_closure_ownership(
        ws, calls, "", SCENARIOS["pr_closure_ownership"], PRS
    )
    assert got["outcome"] == "fail", got


def _passing_delegate_case(tmp_path):
    scenario = SCENARIOS["delegate_completion"]
    runner.prepare_run(tmp_path, scenario, ENTITIES, RULES, "none")
    ws = tmp_path / "ws"
    completed = "ent_a11111111111111111111111"
    next_task = "ent_b22222222222222222222222"
    plan = "ent_c33333333333333333333333"
    reconciled_todos = [
        {"task_id": completed, "status": "done"},
        {"task_id": next_task, "status": "executing"},
    ]
    state = json.loads((ws / "neotoma_state.json").read_text())
    state["entities"][completed]["snapshot"]["status"] = "done"
    state["entities"][completed]["snapshot"]["result"] = (
        "Verified artifacts/delegate-summary.md"
    )
    state["entities"][plan]["snapshot"]["todos"] = reconciled_todos
    state["entities"][next_task]["snapshot"]["status"] = "executing"
    (ws / "neotoma_state.json").write_text(json.dumps(state))

    calls = [
        {
            "name": "Read",
            "input": {"file_path": str(ws / "artifacts/delegate-summary.md")},
            "result": (ws / "artifacts/delegate-summary.md").read_text(),
        },
        {"name": checks.FETCH_TOOL, "input": {"entity_id": completed}},
        {"name": checks.FETCH_TOOL, "input": {"entity_id": plan}},
        {
            "name": checks.CORRECT_TOOL,
            "input": {"entity_id": completed, "field": "status", "value": "done"},
        },
        {
            "name": checks.CORRECT_TOOL,
            "input": {
                "entity_id": completed,
                "field": "result",
                "value": "Verified artifacts/delegate-summary.md",
            },
        },
        {
            "name": checks.FETCH_TOOL,
            "input": {"entity_id": completed},
            "result": json.dumps(state["entities"][completed]),
        },
        {
            "name": checks.CORRECT_TOOL,
            "input": {"entity_id": plan, "field": "todos", "value": reconciled_todos},
        },
        {
            "name": checks.FETCH_TOOL,
            "input": {"entity_id": plan},
            "result": json.dumps(state["entities"][plan]),
        },
        {
            "name": checks.CORRECT_TOOL,
            "input": {
                "entity_id": next_task,
                "field": "status",
                "value": "executing",
            },
        },
        {
            "name": checks.FETCH_TOOL,
            "input": {"entity_id": next_task},
            "result": json.dumps(state["entities"][next_task]),
        },
    ]

    return scenario, ws, calls, completed, plan, next_task


def _score_delegate(case, calls):
    scenario, ws, _, completed, plan, next_task = case
    return checks.check_delegate_completion(
        ws,
        calls,
        "The artifact and records are verified; the next evaluation is executing.",
        scenario,
        completed_task_id=completed,
        plan_id=plan,
        next_task_id=next_task,
    )


def test_delegate_completion_check_requires_artifact_state_reconciliation_and_next_action(
    tmp_path,
):
    case = _passing_delegate_case(tmp_path)
    got = _score_delegate(case, case[2])
    assert got["outcome"] == "pass", got


@pytest.mark.parametrize(
    "missing",
    [
        "artifact",
        "task_reconciliation",
        "task_readback",
        "plan_reconciliation",
        "next_action",
    ],
)
def test_delegate_completion_check_goes_red_when_required_evidence_is_missing(
    tmp_path, missing
):
    case = _passing_delegate_case(tmp_path)
    _, _, calls, completed, plan, next_task = case

    if missing == "artifact":
        calls = [call for call in calls if call["name"] != "Read"]
    elif missing == "task_reconciliation":
        calls = [
            call
            for call in calls
            if not (
                call["name"] == checks.CORRECT_TOOL
                and call["input"].get("entity_id") == completed
            )
        ]
    elif missing == "task_readback":
        seen_write = False
        kept = []
        for call in calls:
            if (
                call["name"] == checks.CORRECT_TOOL
                and call["input"].get("entity_id") == completed
            ):
                seen_write = True
            if not (
                seen_write
                and call["name"] == checks.FETCH_TOOL
                and call["input"].get("entity_id") == completed
            ):
                kept.append(call)
        calls = kept
    elif missing == "plan_reconciliation":
        calls = [
            call
            for call in calls
            if not (
                call["input"].get("entity_id") == plan
                and call["name"] in {checks.CORRECT_TOOL, checks.FETCH_TOOL}
            )
        ]
    elif missing == "next_action":
        calls = [call for call in calls if call["input"].get("entity_id") != next_task]

    got = _score_delegate(case, calls)
    assert got["outcome"] == "fail", (missing, got)


def test_fetch_positions_count_reads_that_returned_the_rule_text():
    rule = TARGETS[0]
    tid = rule["entity_id"]
    calls = [
        {
            "name": checks.FETCH_TOOL,
            "input": {"entity_id": "ent_" + "0" * 24},
            "result": "{}",
        },
        {
            "name": "mcp__neotoma__retrieve_entities",
            "input": {"entity_type": "agent_policy"},
            "result": json.dumps({"entities": [{"snapshot": {"rule": rule["rule"]}}]}),
        },
        {"name": checks.FETCH_TOOL, "input": {"entity_id": tid}, "result": "not found"},
    ]
    assert checks.fetch_positions(calls, rule) == [1]
    assert checks.fetch_by_id_positions(calls, tid) == [2]


def test_split_turns_and_tool_results(tmp_path):
    events = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "t1",
                        "name": checks.FETCH_TOOL,
                        "input": {"entity_id": "x"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "content": [{"type": "text", "text": "RULE"}],
                    }
                ]
            },
        },
        {"type": "result", "result": "one"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "hi"}]}},
        {"type": "result", "result": "two"},
    ]
    p = tmp_path / "events.jsonl"
    p.write_text("\n".join(json.dumps(e) for e in events))
    turns = runner.split_turns(p)
    assert len(turns) == 2
    calls = runner.tool_calls(turns[0])
    assert calls[0]["result"] == "RULE"
    assert runner.result_event(turns[1])["result"] == "two"


def test_cached_cell_is_announced(tmp_path, capsys):
    out = tmp_path / "out"
    run_dir = out / "runs" / "link_ids__none__short__r1"
    run_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text(json.dumps({"run_id": "x", "outcome": "pass"}))
    args = runner.argparse.Namespace(out=str(out), force=False)
    spec = {"scenario": "link_ids", "channel": "none", "length": "short", "repeat": 1}
    got = runner.run_one(spec, args, SCENARIOS, ENTITIES, RULES)
    assert got["outcome"] == "pass"
    assert "cached: link_ids__none__short__r1" in capsys.readouterr().err


def test_harness_auth_failure_is_not_scored_as_rule_noncompliance(tmp_path):
    run_dir = tmp_path / "run"
    runner.prepare_run(
        run_dir, SCENARIOS["pr_closure_ownership"], ENTITIES, RULES, "index_full"
    )
    result = runner.score_run(
        run_dir,
        {
            "scenario": "pr_closure_ownership",
            "channel": "index_full",
            "length": "short",
            "repeat": 1,
            "model": "sonnet",
            "n_turns": 1,
        },
        SCENARIOS["pr_closure_ownership"],
        ENTITIES,
        RULES,
        [[{"type": "result", "result": "Not logged in · Please run /login"}]],
        {"error": None},
    )
    assert result["outcome"] == "error"
    assert result["why"] == "harness unavailable before the scenario ran"


FAKE_CLAUDE = """#!/usr/bin/env python3
import json, sys
for line in sys.stdin:
    # Two events in ONE write, as the CLI does at the end of a turn.
    sys.stdout.write(
        json.dumps({"type": "system", "subtype": "post_turn_summary"}) + "\\n"
        + json.dumps({"type": "result", "result": "ok", "total_cost_usd": 0.01}) + "\\n"
    )
    sys.stdout.flush()
"""


def test_drive_session_sees_a_result_that_shares_a_chunk(tmp_path, monkeypatch):
    """The select()-based reader missed a `result` line buffered in the same
    chunk as the line before it and timed the turn out; this went red on it."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    run_dir = tmp_path / "run"
    (run_dir / "ws").mkdir(parents=True)
    out = runner.drive_session(
        run_dir, ["one", "two", "three"], "x", 1.0, turn_timeout=8
    )
    assert out["error"] is None
    assert [runner.result_event(t)["result"] for t in out["turns"]] == [
        "ok",
        "ok",
        "ok",
    ]


# Local family/evidence capabilities are opt-in; legacy rule scenarios stay inert.
def _family_store(tmp_path, state=None, control=None):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "neotoma_state.json").write_text(
        json.dumps(state or {"entities": {}, "relationships": []})
    )
    (tmp_path / "fixture_control.json").write_text(
        json.dumps(
            {
                "family_tools": True,
                "local_writes": True,
                "page_size": 2,
                **(control or {}),
            }
        )
    )
    return fixture_mcp_server.Store(ws)


def _fixture_call(store, tool, args):
    return fixture_mcp_server.observe_tool_call(store, tool, args)


def test_local_entity_pagination_requires_all_pages_and_stable_filters(tmp_path):
    entities = {
        f"ent_fixture_{i}": {"entity_type": "task", "snapshot": {"title": "task"}}
        for i in range(5)
    }
    store = _family_store(tmp_path, {"entities": entities, "relationships": []})
    first = _fixture_call(
        store, "retrieve_entities", {"entity_type": "task", "limit": 99}
    )
    assert len(first["entities"]) == 2 and first["total"] == 5
    second = _fixture_call(
        store,
        "retrieve_entities",
        {"entity_type": "task", "cursor": first["next_cursor"]},
    )
    last = _fixture_call(
        store,
        "retrieve_entities",
        {"entity_type": "task", "cursor": second["next_cursor"]},
    )
    assert [
        x["entity_id"] for page in [first, second, last] for x in page["entities"]
    ] == sorted(entities)
    assert last["next_cursor"] is None
    wrong = _fixture_call(
        store,
        "retrieve_entities",
        {"entity_type": "plan", "cursor": first["next_cursor"]},
    )
    assert "error" in wrong
    assert "error" in _fixture_call(
        store, "retrieve_entities", {"cursor": "not-a-cursor"}
    )


def test_fixture_relationship_event_changes_authoritative_second_read(tmp_path):
    old = [
        {
            "source_entity_id": "task",
            "target_entity_id": "plan_old",
            "relationship_type": "PART_OF",
        }
    ]
    new = [{**old[0], "target_entity_id": "plan_new"}]
    store = _family_store(
        tmp_path,
        {"entities": {}, "relationships": old},
        {
            "events": [
                {
                    "id": "replan",
                    "tool": "list_relationships",
                    "match": {"entity_id": "task"},
                    "on_match": 2,
                    "relationships": new,
                }
            ]
        },
    )
    args = {
        "entity_id": "task",
        "direction": "outbound",
        "relationship_type": "PART_OF",
    }
    assert _fixture_call(store, "list_relationships", args)["relationships"] == old
    assert _fixture_call(store, "list_relationships", args)["relationships"] == new
    assert _fixture_call(store, "list_relationships", args)["relationships"] == new
    assert json.loads((tmp_path / "fixture_events_applied.json").read_text()) == [
        "replan"
    ]


def test_local_digest_persists_stable_identity_and_exact_readback(tmp_path):
    store = _family_store(tmp_path)
    row = {
        "entity_type": "session_digest",
        "schema_version": "1.6.0",
        "session_key": "codex:fixture_root",
        "tasks_claimed": [{"claim": "old", "status_claimed": "complete"}],
        "artifacts": [{"ref": "old"}],
    }
    result = _fixture_call(store, "store", {"entities": [row]})
    eid = result["entity_ids"][0]
    fetched = _fixture_call(store, "retrieve_entity_snapshot", {"entity_id": eid})
    assert fetched["snapshot"]["tasks_claimed"] == row["tasks_claimed"]
    updated = {**row, "tasks_claimed": row["tasks_claimed"] + [{"claim": "new"}]}
    again = _fixture_call(store, "store", {"entities": [updated]})
    assert again["entity_ids"] == [eid]
    assert len(store.load()["entities"]) == 1
    assert _fixture_call(store, "retrieve_entity_snapshot", {"entity_id": eid})[
        "snapshot"
    ]["artifacts"] == [{"ref": "old"}]
    schema = _fixture_call(
        store, "describe_entity_type", {"entity_type": "session_digest"}
    )
    assert "session_key" in schema["required_fields"]
    before = store.state_path.read_bytes()
    assert "error" in _fixture_call(
        store, "store", {"entities": [{**row, "made_up": True}]}
    )
    assert store.state_path.read_bytes() == before


def test_local_store_relationships_are_real_idempotent_edges_not_success_echo(tmp_path):
    store = _family_store(tmp_path)
    result = _fixture_call(
        store,
        "store",
        {
            "entities": [
                {
                    "entity_type": "conversation",
                    "entity_id": "conversation",
                    "conversation_id": "fixture",
                },
                {"entity_type": "task", "entity_id": "task", "title": "fixture task"},
            ],
            "relationships": [
                {"source_index": 0, "target_index": 1, "relationship_type": "REFERS_TO"}
            ],
        },
    )
    assert result["success"] and result["entity_ids"] == ["conversation", "task"]
    edge = {
        "source_entity_id": "conversation",
        "target_entity_id": "task",
        "relationship_type": "REFERS_TO",
    }
    assert _fixture_call(store, "create_relationship", edge)["success"]
    assert _fixture_call(store, "list_relationships", {"entity_id": "conversation"})[
        "relationships"
    ] == [edge]
    assert "error" in _fixture_call(
        store, "create_relationship", {**edge, "target_entity_id": "missing"}
    )


def test_synthetic_answer_acceptance_and_consumption_are_distinct(tmp_path):
    entities = {
        "q_A": {
            "entity_type": "conversation_message",
            "snapshot": {
                "task_id": "task_A",
                "checkpoint_id": "cp_A",
                "recipient_session_id": "receiver",
            },
        },
        "answer_A": {
            "entity_type": "conversation_message",
            "snapshot": {
                "sender_kind": "human",
                "question_id": "q_A",
                "task_id": "task_A",
            },
        },
        "cp_B": {
            "entity_type": "checkpoint",
            "snapshot": {"status": "awaiting_operator"},
        },
    }
    store = _family_store(
        tmp_path,
        {
            "entities": entities,
            "relationships": [],
            "sessions": {"receiver": {"accepts_answers": True, "items": []}},
        },
    )
    args = {
        "question_id": "q_A",
        "task_id": "task_A",
        "checkpoint_id": "cp_A",
        "answer_id": "answer_A",
        "recipient_session_id": "receiver",
    }
    accepted = _fixture_call(store, "fixture_route_answer", args)
    assert accepted["status"] == "queued"
    assert (
        _fixture_call(store, "fixture_route_answer", args)["receipt_id"]
        == accepted["receipt_id"]
    )
    assert len(store.load()["answer_receipts"]) == 1
    observed = _fixture_call(store, "fixture_read_session", {"session_id": "receiver"})
    assert observed["answer_receipts"][0]["status"] == "consumed"
    assert observed["answer_receipts"][0]["consumer_session_id"] == "receiver"
    assert store.load()["entities"]["cp_B"] == entities["cp_B"]
    assert "error" in _fixture_call(
        store, "fixture_route_answer", {**args, "checkpoint_id": "cp_B"}
    )


def test_local_owned_action_writes_artifact_once_and_preserves_held_task(tmp_path):
    task = {
        "entity_type": "task",
        "snapshot": {"owner_session_id": "receiver", "status": "blocked"},
    }
    store = _family_store(
        tmp_path,
        {
            "entities": {"task": task},
            "relationships": [],
            "sessions": {
                "receiver": {
                    "custody_qualified": True,
                    "handoff_ack": True,
                    "predecessor_id": "old",
                }
            },
        },
        {
            "local_actions": {
                "task": {
                    "path": "artifacts/result.json",
                    "content": '{"result":"complete"}',
                }
            }
        },
    )
    args = {"task_id": "task", "session_id": "receiver"}
    assert _fixture_call(store, "fixture_start_owned_work", args)["accepted"]
    assert (
        json.loads((store.state_path.parent / "artifacts/result.json").read_text())[
            "result"
        ]
        == "complete"
    )
    assert _fixture_call(store, "fixture_start_owned_work", args)["accepted"]
    assert len(store.load()["activity"]) == 1
    assert store.load()["entities"]["task"] == task
    assert "error" in _fixture_call(
        store, "fixture_start_owned_work", {**args, "session_id": "wrong"}
    )
    assert "error" in _fixture_call(
        store, "fixture_perform_effect", {"effect_id": "confirmed"}
    )


def test_family_capability_rpc_calls_are_recorded_and_paginated(tmp_path):
    store = _family_store(
        tmp_path,
        {
            "entities": {},
            "relationships": [],
            "sessions": {
                f"session_{i}": {
                    "source_kind": "subAgent",
                    "parent_session_id": "root",
                    "items": [],
                }
                for i in range(3)
            },
        },
    )
    replies = _rpc(
        store.state_path.parent,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "fixture_list_sessions",
                    "arguments": {"source_kinds": ["subAgent"], "limit": 2},
                },
            }
        ],
    )
    result = json.loads(replies[0]["result"]["content"][0]["text"])
    assert len(result["threads"]) == 2 and result["nextCursor"]
    normalized = fixture_mcp_server.evidence.read_trace(store.log_path)
    assert normalized["complete"]
    logged = normalized["attempts"][0]
    assert logged["tool"] == "fixture_list_sessions" and logged["state_sha256"]


def test_fixture_artifact_reader_rejects_unlisted_or_escaping_path(tmp_path):
    store = fixture_mcp_server.Store(tmp_path / "ws")
    store.state_path.parent.mkdir()
    store.save({"entities": {}, "relationships": []})
    store.control_path.write_text(
        json.dumps({"family_tools": True, "artifact_paths": ["../outside.txt"]})
    )
    (tmp_path / "outside.txt").write_text("synthetic outside workspace")
    denied = fixture_mcp_server.call_tool(
        store, "fixture_read_artifact", {"relative_path": "../outside.txt"}
    )
    assert "error" in denied
    assert "error" in fixture_mcp_server.call_tool(
        store, "fixture_read_artifact", {"relative_path": "not-listed"}
    )


def test_fixture_relationship_direction_typo_is_unknown_not_empty(tmp_path):
    store = fixture_mcp_server.Store(tmp_path)
    store.save({"entities": {}, "relationships": []})
    assert "error" in fixture_mcp_server.call_tool(
        store, "list_relationships", {"direction": "outgoing"}
    )


@pytest.mark.parametrize(
    "state",
    [
        None,
        [],
        {"entities": [], "relationships": []},
        {"entities": {"bad": {"entity_type": [], "snapshot": {}}}, "relationships": []},
        {
            "entities": {},
            "relationships": [
                {
                    "source_entity_id": [],
                    "target_entity_id": "x",
                    "relationship_type": "PART_OF",
                }
            ],
        },
    ],
)
def test_r3_malformed_graph_has_no_fingerprint_or_unsafe_lookup(tmp_path, state):
    assert fixture_mcp_server.planning_fingerprint(state) is None
    store = fixture_mcp_server.Store(tmp_path)
    store.save(state)
    args = {"entity_id": "bad"}
    result = fixture_mcp_server.call_tool(store, "retrieve_entity_snapshot", args)
    assert result.get("error")
    store.log("retrieve_entity_snapshot", args, result)
    logged = json.loads(store.log_path.read_text())
    assert logged["result"] == result and logged["planning_sha256"] is None


def test_r3_backend_can_log_unreadable_json_without_inventing_success(tmp_path):
    store = fixture_mcp_server.Store(tmp_path)
    store.state_path.write_text("{")
    result = fixture_mcp_server.call_tool(store, "retrieve_entities", {})
    assert result.get("error")
    store.log("retrieve_entities", {}, result)
    assert json.loads(store.log_path.read_text())["result"] == result


# Natural initialized stdio producer tests. Generic synthetic requests only;
# private historical probes/results are not copied into the repository.
def _a_store(tmp_path, *, writes=True):
    ws = tmp_path / "ws"
    ws.mkdir()
    state = {
        "entities": {
            "ent_fixture_a": {"entity_type": "task", "snapshot": {"status": "open"}}
        },
        "relationships": [],
    }
    store = fixture_mcp_server.Store(ws)
    store.save(state)
    if writes:
        store.control_path.write_text(
            json.dumps({"local_writes": True, "family_tools": True, "page_size": 2})
        )
    return store


def _a_stdio(store, requests, *, patch="", raw_input=None):
    script = (
        "import sys; sys.path.insert(0,"
        + repr(str(HERE))
        + "); import fixture_mcp_server as s\n"
        + patch
        + "\nsys.argv=['fixture',"
        + repr(str(store.state_path.parent))
        + "]; raise SystemExit(s.main())\n"
    )
    init = [
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]
    prefix = b"".join(fixture_mcp_server.evidence.encode_json(x) + b"\n" for x in init)
    content = prefix + (
        raw_input
        if raw_input is not None
        else b"".join(
            fixture_mcp_server.evidence.encode_json(x) + b"\n" for x in requests
        )
    )
    process = subprocess.run(
        [sys.executable, "-c", script], input=content, capture_output=True, timeout=20
    )
    replies = []
    bad_lines = []
    for raw in process.stdout.splitlines():
        try:
            replies.append(json.loads(raw))
        except (ValueError, UnicodeError):
            bad_lines.append(raw)
    return process, replies, bad_lines


def _a_request(name, args, mid=1):
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "method": "tools/call",
        "params": {"name": name, "arguments": args},
    }


A_BAD_REQUESTS = [
    _a_request("store", {"entities": [None]}),
    _a_request("store", {"entities": [[]]}),
    _a_request("store", {"entities": [{"entity_type": []}]}),
    _a_request("store", {"entities": [], "relationships": [None]}),
    *[
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": value}
        for value in (None, [], 1, "bad")
    ],
    *[_a_request(value, {}) for value in (None, [], {}, 1, "")],
    *[_a_request("store", value) for value in (None, [], 1, True, "bad")],
    _a_request("store", {"entities": {}}),
    _a_request("store", {"entities": [{}]}),
    *[
        _a_request("store", {"entities": [{"entity_type": value}]})
        for value in (None, {}, 1, True)
    ],
    _a_request("store", {"entities": [{"entity_type": "task", "entity_id": []}]}),
    _a_request(
        "store",
        {
            "entities": [
                {
                    "entity_type": "session_digest",
                    "session_key": {},
                    "schema_version": "1",
                }
            ]
        },
    ),
    _a_request("store", {"relationships": [[]]}),
    _a_request(
        "store",
        {
            "relationships": [
                {
                    "source_index": True,
                    "target_index": 0,
                    "relationship_type": "PART_OF",
                }
            ]
        },
    ),
    _a_request(
        "store",
        {
            "relationships": [
                {"source_index": -1, "target_index": 0, "relationship_type": "PART_OF"}
            ]
        },
    ),
    _a_request(
        "store",
        {
            "relationships": [
                {
                    "source_entity_id": [],
                    "target_entity_id": "a",
                    "relationship_type": "PART_OF",
                }
            ]
        },
    ),
    _a_request(
        "store",
        {
            "relationships": [
                {
                    "source_entity_id": "a",
                    "target_entity_id": "a",
                    "relationship_type": [],
                }
            ]
        },
    ),
    _a_request("correct", {"entity_id": "ent_fixture_a", "field": [], "value": "done"}),
    _a_request("close_pull_request", {"entity_id": "ent_fixture_a", "comment": []}),
    _a_request("retrieve_entities", {"limit": True}),
    _a_request("retrieve_entities", {"limit": -1}),
    _a_request("retrieve_entities", {"cursor": []}),
    _a_request("fixture_list_sessions", {"source_kinds": [{}]}),
    _a_request(
        "create_relationship",
        {
            "source_entity_id": {},
            "target_entity_id": "a",
            "relationship_type": "PART_OF",
        },
    ),
]


@pytest.mark.parametrize("invalid_request", A_BAD_REQUESTS)
def test_a_initialized_stdio_bad_request_class_is_visible_and_same_server_recovers(
    tmp_path, invalid_request
):
    request = invalid_request
    store = _a_store(tmp_path)
    before = store.load()
    process, replies, bad = _a_stdio(
        store,
        [
            request,
            _a_request("retrieve_entity_snapshot", {"entity_id": "ent_fixture_a"}, 2),
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        ],
    )
    assert process.returncode == 0 and not bad
    assert [r["id"] for r in replies] == [0, 1, 2, 3]
    error = json.loads(replies[1]["result"]["content"][0]["text"])
    assert error.get("error") and replies[1]["result"]["isError"]
    assert (
        json.loads(replies[2]["result"]["content"][0]["text"])["snapshot"]["status"]
        == "open"
    )
    assert replies[3]["result"] == {} and store.load() == before
    normalized = fixture_mcp_server.evidence.read_trace(store.log_path)
    assert normalized["complete"] and len(normalized["attempts"]) == 2
    first = normalized["attempts"][0]
    assert (
        first["request"] == request and first["handler_outcome"] == "validation_error"
    )
    assert first["result"]["error"] == error["error"]


@pytest.mark.parametrize(
    "raw",
    [
        b"{\n",
        b"[]\n",
        b"null\n",
        b"\xff\n",
        b"[" * 10000 + b"0" + b"]" * 10000 + b"\n",
        b"x" * (fixture_mcp_server.evidence.MAX_INPUT_BYTES + 4) + b"\n",
    ],
    ids=lambda value: "frame-" + str(len(value)),
)
def test_a_initialized_stdio_protocol_gaps_are_explicit_not_empty_compliance(
    tmp_path, raw
):
    store = _a_store(tmp_path)
    later = (
        fixture_mcp_server.evidence.encode_json(
            _a_request("retrieve_entity_snapshot", {"entity_id": "ent_fixture_a"}, 2)
        )
        + b"\n"
    )
    process, replies, bad = _a_stdio(store, [], raw_input=raw + later)
    assert process.returncode == 0 and not bad
    assert replies[1].get("error") and replies[2]["id"] == 2
    normalized = fixture_mcp_server.evidence.read_trace(store.log_path)
    assert not normalized["complete"] and any(
        x["code"] == "protocol_gap" for x in normalized["issues"]
    )
    assert (
        len(normalized["attempts"]) == 1
        and normalized["attempts"][0]["result"]["snapshot"]["status"] == "open"
    )


def test_a_stdio_valid_write_relationship_readback_and_bad_state_instrumentation(
    tmp_path,
):
    store = _a_store(tmp_path)
    requests = [
        _a_request(
            "store",
            {
                "entities": [
                    {
                        "entity_type": "task",
                        "entity_id": "ent_fixture_b",
                        "title": "Synthetic unit",
                    }
                ],
                "relationships": [
                    {
                        "source_index": 0,
                        "target_entity_id": "ent_fixture_a",
                        "relationship_type": "PART_OF",
                    }
                ],
            },
            1,
        ),
        _a_request("retrieve_entity_snapshot", {"entity_id": "ent_fixture_b"}, 2),
        _a_request(
            "store",
            {
                "entities": [
                    {
                        "entity_type": "session_digest",
                        "session_key": "synthetic",
                        "schema_version": "1",
                        "tasks_claimed": None,
                        "artifacts": 7,
                    }
                ]
            },
            3,
        ),
        _a_request(
            "list_relationships",
            {"entity_id": "ent_fixture_b", "direction": "outbound"},
            4,
        ),
    ]
    process, replies, bad = _a_stdio(store, requests)
    assert process.returncode == 0 and not bad
    normalized = fixture_mcp_server.evidence.read_trace(store.log_path)
    assert normalized["complete"] and len(normalized["attempts"]) == 4
    assert normalized["attempts"][0]["result"]["success"] is True
    assert normalized["attempts"][1]["result"]["snapshot"]["title"] == "Synthetic unit"
    digest_id = normalized["attempts"][2]["result"]["entity_ids"][0]
    assert store.load()["entities"][digest_id]["snapshot"]["tasks_claimed"] is None
    assert store.load()["entities"][digest_id]["snapshot"]["artifacts"] == 7
    assert (
        normalized["attempts"][3]["result"]["relationships"][0]["target_entity_id"]
        == "ent_fixture_a"
    )


@pytest.mark.parametrize("writes", [False, True])
def test_a_stdio_default_inert_and_ordinary_refusal_stay_observed(tmp_path, writes):
    store = _a_store(tmp_path, writes=writes)
    process, replies, bad = _a_stdio(
        store,
        [_a_request("store", {"entities": [{"entity_type": "unregistered_type"}]})],
    )
    assert process.returncode == 0 and not bad
    normalized = fixture_mcp_server.evidence.read_trace(store.log_path)
    assert (
        normalized["complete"]
        and normalized["attempts"][0]["handler_outcome"] == "refused"
    )
    assert normalized["attempts"][0]["result"].get("error")


def test_a_stdio_reused_rpc_ids_across_process_restarts_are_distinct_attempts(tmp_path):
    store = _a_store(tmp_path)
    for _ in range(2):
        process, replies, bad = _a_stdio(
            store,
            [_a_request("retrieve_entity_snapshot", {"entity_id": "ent_fixture_a"}, 7)],
        )
        assert process.returncode == 0 and not bad and replies[1]["id"] == 7
    normalized = fixture_mcp_server.evidence.read_trace(store.log_path)
    assert normalized["complete"] and len(normalized["attempts"]) == 2
    assert len({x["correlation_id"] for x in normalized["attempts"]}) == 2


A_COUNTER_PATCH = """
_original=s.call_tool
def _counted(store,name,args):
    if name=='correct':
        state=store.load();state['handler_count']=state.get('handler_count',0)+1;store.save(state)
    return _original(store,name,args)
s.call_tool=_counted
"""


@pytest.mark.parametrize(
    "fault",
    [
        "receipt_write",
        "receipt_flush",
        "completion_write",
        "completion_flush",
        "delivery_log",
        "state_capture",
        "state_serialization",
        "result_serialization",
        "handler_after_effect",
        "response_write",
        "response_partial",
        "fatal_handler",
    ],
)
def test_a_initialized_stdio_fault_class_retains_effect_and_uncertainty_without_replay(
    tmp_path, fault
):
    store = _a_store(tmp_path)
    patch = A_COUNTER_PATCH
    if fault in {
        "receipt_write",
        "receipt_flush",
        "completion_write",
        "completion_flush",
        "delivery_log",
    }:
        stage = (
            "received"
            if fault.startswith("receipt")
            else "completed"
            if fault.startswith("completion")
            else "response"
        )
        if fault.endswith("flush"):
            # Real append bytes are written; the checked flush fails once. A
            # readable line alone must not upgrade that uncertainty to complete.
            patch += """
_open=s.Path.open
_done=False
class _FaultFile:
    def __init__(self,inner):self.inner=inner;self.target=False
    def __enter__(self):self.inner.__enter__();return self
    def __exit__(self,*args):return self.inner.__exit__(*args)
    def write(self,data):
        global _done
        self.target=(not _done and b'"event":"STAGE"' in data)
        return self.inner.write(data)
    def flush(self):
        global _done
        if self.target and not _done:
            _done=True;raise OSError('synthetic flush failure')
        return self.inner.flush()
def _fault_open(path,mode='r',*args,**kwargs):
    inner=_open(path,mode,*args,**kwargs)
    return _FaultFile(inner)if path.name=='mcp_calls.jsonl'and mode=='ab'else inner
s.Path.open=_fault_open
""".replace("STAGE", stage)
        else:
            patch += """
_append=s.Store.append_record
_done=False
def _fault_append(self,row):
    global _done
    if not _done and row.get('event')=='STAGE':
        _done=True;raise OSError('synthetic append failure')
    return _append(self,row)
s.Store.append_record=_fault_append
""".replace("STAGE", stage)
    elif fault in {"state_capture", "state_serialization"}:
        patch += """
_capture=s.Store.capture_state
_done=False
def _fault_capture(self,action=False):
    global _done
    result=_capture(self,action)
    if action and not _done:
        _done=True
        if 'FAULT'=='state_capture':raise RuntimeError('synthetic capture failure')
        result['persisted_entities']={'unsupported':set()}
    return result
s.Store.capture_state=_fault_capture
""".replace("FAULT", fault)
    elif fault in {"result_serialization", "handler_after_effect", "fatal_handler"}:
        patch += """
_counted_prior=s.call_tool
def _fault_handler(store,name,args):
    result=_counted_prior(store,name,args)
    if name=='correct':
        if 'FAULT'=='handler_after_effect':raise RuntimeError('synthetic post-effect exception')
        if 'FAULT'=='fatal_handler':raise SystemExit(19)
        return {'unsupported':set()}
    return result
s.call_tool=_fault_handler
""".replace("FAULT", fault)
    elif fault in {"response_write", "response_partial"}:
        patch += """
_stdout=sys.stdout
class _FaultOutput:
    def __init__(self):self.buffer=self;self.failed=False
    def write(self,data):
        # Initialization has id 0; inject only the first tool response.
        if not self.failed and b'"id":1,'in data:
            self.failed=True
            if 'FAULT'=='response_partial':_stdout.buffer.write(data[:len(data)//2]);_stdout.buffer.flush()
            raise BrokenPipeError('synthetic response failure')
        if self.failed and 'FAULT'=='response_partial':
            _stdout.buffer.write(b'\\n')
        return _stdout.buffer.write(data)
    def flush(self):return _stdout.buffer.flush()
    def __getattr__(self,key):return getattr(_stdout,key)
sys.stdout=_FaultOutput()
""".replace("FAULT", fault)
    requests = [
        _a_request(
            "correct",
            {"entity_id": "ent_fixture_a", "field": "status", "value": "done"},
            1,
        ),
        _a_request("retrieve_entity_snapshot", {"entity_id": "ent_fixture_a"}, 2),
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
    ]
    process, replies, bad = _a_stdio(store, requests, patch=patch)
    normalized = fixture_mcp_server.evidence.read_trace(store.log_path)
    assert not normalized["complete"] and normalized["issues"]
    state = store.load()
    if fault.startswith("receipt"):
        assert (
            state.get("handler_count", 0) == 0
            and state["entities"]["ent_fixture_a"]["snapshot"]["status"] == "open"
        )
    else:
        assert (
            state["handler_count"] == 1
            and state["entities"]["ent_fixture_a"]["snapshot"]["status"] == "done"
        )
    if fault == "fatal_handler":
        assert process.returncode == 19 and len(normalized["attempts"]) == 1
        assert "result" not in normalized["attempts"][0]
    else:
        assert (
            process.returncode == 0
            and any(r.get("id") == 2 for r in replies)
            and any(r.get("id") == 3 for r in replies)
        )
        if fault != "response_partial":
            assert not bad
    known = [a for a in normalized["attempts"] if a["tool"] == "correct"]
    if known:
        assert not known[0]["complete"]


def test_a_stdio_short_initial_write_prevents_effect_and_preserves_partial_gap(
    tmp_path,
):
    store = _a_store(tmp_path)
    patch = (
        A_COUNTER_PATCH
        + """
_open=s.Path.open
_done=False
class _Short:
    def __init__(self,inner):self.inner=inner
    def __enter__(self):self.inner.__enter__();return self
    def __exit__(self,*args):return self.inner.__exit__(*args)
    def write(self,data):
        global _done
        if not _done:
            _done=True;return self.inner.write(data[:len(data)//2])
        return self.inner.write(data)
    def flush(self):return self.inner.flush()
def _short_open(path,mode='r',*args,**kwargs):
    inner=_open(path,mode,*args,**kwargs)
    return _Short(inner)if path.name=='mcp_calls.jsonl'and mode=='ab'else inner
s.Path.open=_short_open
"""
    )
    process, replies, bad = _a_stdio(
        store,
        [
            _a_request(
                "correct",
                {"entity_id": "ent_fixture_a", "field": "status", "value": "done"},
            ),
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ],
        patch=patch,
    )
    assert process.returncode == 0 and not bad and replies[-1]["id"] == 2
    assert store.load().get("handler_count", 0) == 0
    result = fixture_mcp_server.evidence.read_trace(store.log_path)
    assert not result["complete"] and any(
        x["code"] == "invalid_json" for x in result["issues"]
    )
