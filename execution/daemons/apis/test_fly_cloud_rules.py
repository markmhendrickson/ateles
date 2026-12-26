"""A Fly job is shown the short cloud rule set, never the full rule block.

Every case goes through ``build_job``, the one place a Fly job is assembled.
Offline: no machine is started and Neotoma's admission check is a stand-in.
"""

from __future__ import annotations

import ast
import base64
import json
import sys
from pathlib import Path

import pytest

_DAEMON_DIR = Path(__file__).resolve().parent
if str(_DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(_DAEMON_DIR))

import fly_runner  # noqa: E402
from lib.daemon_runtime import cloud_rule_set as crs  # noqa: E402
from test_fly_runner import (  # noqa: E402,F401 -- fixtures
    NO_NETWORK_ROLE_TOOLS,
    _claude_runs_per_job_unless_its_login_machine_is_tested,
)
from test_fly_runner import fly_env as _fly_env_fixture  # noqa: E402

fly_env = _fly_env_fixture  # the shared fixture, re-exported so pytest finds it here

PRIVATE_LINE = "Private detail that only the full rule block carries."
OTHER_ID = "ent_" + "9" * 24
FULL_BLOCK = (
    "## Active agent policies (apply these)\n\n"
    f"- (prefer, active) {PRIVATE_LINE}\n"
    f"Source: agent_policy {OTHER_ID}"
)


def _build(cmd, stdin=b"the task", policy_prompt=FULL_BLOCK, provider="claude"):
    return fly_runner.build_job(
        provider=provider,
        role="lanius",
        cmd=cmd,
        stdin=stdin,
        timeout=60,
        repository="owner/repo",
        github_requested=False,
        mcp_config_path="/tmp/apis_mcp_x.json",
        role_tools=NO_NETWORK_ROLE_TOOLS,
        policy_prompt=policy_prompt,
    )


def _claude_cmd(system_prompt):
    return ["/opt/homebrew/bin/claude", "--print", "--append-system-prompt", system_prompt,
            "--mcp-config", "/tmp/apis_mcp_x.json"]


def _carried(job):
    return [job.system_prompt, *job.argv, job.stdin.decode("utf-8", errors="replace")]


def test_a_fly_job_carries_the_short_set_and_not_the_full_block(fly_env):
    job = _build(_claude_cmd("role prompt\n\n" + FULL_BLOCK))
    carried = "\n".join(_carried(job))
    assert PRIVATE_LINE not in carried
    assert OTHER_ID not in carried
    assert crs.HEADING in job.system_prompt
    for rule in crs.load():
        assert rule["source_policy_id"] in job.system_prompt


def test_cloud_rule_says_final_message_must_carry_deliverable(fly_env):
    job = _build(_claude_cmd("role prompt\n\n" + FULL_BLOCK))
    assert "Only the final message text survives the job" in job.system_prompt
    assert "full deliverable" in job.system_prompt


def test_the_shipped_files_carry_only_the_short_set(fly_env):
    job = _build(_claude_cmd("role prompt\n\n" + FULL_BLOCK))
    files = {f["guest_path"]: base64.b64decode(f["raw_value"])
             for f in fly_runner.job_files(job, fly_runner.FlyConfig.from_env())}
    shipped = b"\n".join(files.values()).decode("utf-8", errors="replace")
    assert PRIVATE_LINE not in shipped and OTHER_ID not in shipped
    assert crs.HEADING in shipped


def test_a_codex_job_that_carries_the_block_in_its_input_is_confined_too(fly_env, monkeypatch):
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "machine-codex-test")
    cmd = ["/opt/homebrew/bin/codex", "exec", "--json", "-"]
    job = _build(cmd, stdin=("system\n" + FULL_BLOCK + "\n\ntask").encode(), provider="codex")
    assert PRIVATE_LINE not in job.stdin.decode()
    assert crs.HEADING in job.stdin.decode()


def test_a_job_whose_block_cannot_be_found_is_refused(fly_env):
    with pytest.raises(fly_runner.FlyIneligible, match="cloud rule set"):
        _build(_claude_cmd("role prompt with no rules in it"))


def test_a_caller_that_forgets_to_name_the_block_is_still_refused(fly_env):
    """Red without the always-on check: the full block would ship unconfined."""
    with pytest.raises(fly_runner.FlyIneligible, match="cloud rule set"):
        _build(_claude_cmd("role prompt\n\n" + FULL_BLOCK), policy_prompt="")


def test_a_job_with_no_rules_at_all_is_unchanged(fly_env):
    job = _build(_claude_cmd("role prompt only"), policy_prompt="")
    assert job.system_prompt == "role prompt only"


def test_an_empty_rule_set_refuses_every_fly_job(fly_env, monkeypatch, tmp_path):
    bad = tmp_path / "set.json"
    bad.write_text(json.dumps({"version": 1, "rules": []}))
    monkeypatch.setattr(crs, "RULE_SET_PATH", bad)
    with pytest.raises(fly_runner.FlyIneligible, match="cloud rule set"):
        _build(_claude_cmd("role prompt only"), policy_prompt="")


def test_a_missing_rule_file_refuses_every_fly_job(fly_env, monkeypatch, tmp_path):
    monkeypatch.setattr(crs, "RULE_SET_PATH", tmp_path / "absent.json")
    with pytest.raises(fly_runner.FlyIneligible, match="cloud rule set"):
        _build(_claude_cmd("role prompt only"), policy_prompt="")


def test_a_block_that_was_altered_on_the_way_in_is_refused(fly_env):
    altered = FULL_BLOCK.replace("Private detail", "Private  detail")
    with pytest.raises(fly_runner.FlyIneligible, match="cloud rule set"):
        _build(_claude_cmd("role prompt\n\n" + altered))


def test_the_dispatcher_hands_build_job_the_rule_block():
    """Red if the keyword is dropped: every Fly job with rules would then be refused
    and quietly run on the Mac instead, with nothing to say why."""
    tree = ast.parse((_DAEMON_DIR / "skill_runner.py").read_text(encoding="utf-8"))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and any(
            isinstance(a, ast.Attribute) and a.attr == "build_job" for a in node.args)
    ]
    assert len(calls) == 1, "expected exactly one Fly job build in skill_runner"
    passed = {kw.arg: kw.value for kw in calls[0].keywords}
    assert isinstance(passed.get("policy_prompt"), ast.Name)
    assert passed["policy_prompt"].id == "policy_prompt"


# ── later review findings ───────────────────────────────────────────────────

FOREIGN = "Source: agent_policy ent_" + "8" * 24


def test_a_foreign_rule_marker_only_in_the_input_refuses_the_job(fly_env):
    with pytest.raises(fly_runner.FlyIneligible, match="input"):
        _build(_claude_cmd("role prompt only"), stdin=("task\n" + FOREIGN).encode(), policy_prompt="")


def test_a_foreign_rule_marker_only_in_argv_refuses_the_job(fly_env):
    cmd = _claude_cmd("role prompt only") + ["--note", FOREIGN]
    with pytest.raises(fly_runner.FlyIneligible, match=r"argv\["):
        _build(cmd, policy_prompt="")


def test_an_invalid_json_rule_file_refuses_every_fly_job(fly_env, monkeypatch, tmp_path):
    bad = tmp_path / "set.json"
    bad.write_text("{not json")
    monkeypatch.setattr(crs, "RULE_SET_PATH", bad)
    with pytest.raises(fly_runner.FlyIneligible, match="cannot be read"):
        _build(_claude_cmd("role prompt only"), policy_prompt="")


def test_a_missing_rule_module_refuses_the_job_instead_of_crashing_the_task(fly_env, monkeypatch):
    real_import = __builtins__["__import__"] if isinstance(__builtins__, dict) else __builtins__.__import__

    def blocked(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "lib.daemon_runtime" and "cloud_rule_set" in (fromlist or ()):
            raise ImportError("blocked for the test")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr("builtins.__import__", blocked)
    with pytest.raises(fly_runner.FlyIneligible, match="not available"):
        _build(_claude_cmd("role prompt only"), policy_prompt="")


def test_a_refusal_says_what_to_do_next(fly_env):
    with pytest.raises(fly_runner.FlyIneligible) as exc:
        _build(_claude_cmd("role prompt only"), stdin=FOREIGN.encode(), policy_prompt="")
    assert "docs/cloud_rule_set.md" in str(exc.value)
