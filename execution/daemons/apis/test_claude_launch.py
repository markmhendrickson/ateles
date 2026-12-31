"""A background Claude launch loads only what its own command gives it."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import skill_runner
from lib import claude_launch
from lib.daemon_runtime import AgentDefinition

REPO_ROOT = Path(__file__).resolve().parents[3]
NEOTOMA_READ = "mcp__mcpsrv_neotoma__retrieve_entities"


def _value(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def _assert_isolated(cmd):
    assert "--strict-mcp-config" in cmd
    assert cmd.count("--mcp-config") == 1
    assert _value(cmd, "--setting-sources") == ""
    assert _value(cmd, "--permission-mode") == "dontAsk"
    assert "--no-chrome" in cmd
    assert not {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"} & set(cmd)


def _assert_safety_settings(text):
    settings = json.loads(text)
    assert set(settings) == {"autoMemoryEnabled", "hooks"}
    assert settings["autoMemoryEnabled"] is False
    assert set(settings["hooks"]) == {"PreToolUse"}
    commands = " ".join(
        hook["command"] for entry in settings["hooks"]["PreToolUse"] for hook in entry["hooks"]
    )
    for name in (
        "credential_read_guard.py",
        "git_stash_guard.py",
        "gmail_send_gate.py",
        "sibling_repo_worktree_guard.py",
    ):
        assert f"{REPO_ROOT}/.claude/hooks/{name}" in commands
    assert "$CLAUDE_PROJECT_DIR" not in commands


# ── the shared helper ──────────────────────────────────────────────────────


def test_safety_settings_carry_the_hooks_and_nothing_that_grants():
    _assert_safety_settings(claude_launch.safety_settings())


def test_no_carried_hook_can_answer_allow():
    for name in claude_launch.SAFETY_HOOKS:
        source = (REPO_ROOT / ".claude" / "hooks" / name).read_text()
        assert not re.search(r"""permissionDecision["']?\s*[:=]\s*["']allow""", source), name
        assert not re.search(r"""["']decision["']\s*:\s*["']approve""", source), name


@pytest.mark.parametrize("break_it", ["unwired", "missing", "unreadable"])
def test_safety_settings_refuse_when_a_hook_is_lost(tmp_path, break_it):
    shutil.copytree(REPO_ROOT / ".claude" / "hooks", tmp_path / ".claude" / "hooks")
    settings = (REPO_ROOT / ".claude" / "settings.json").read_text()
    if break_it == "unwired":
        settings = settings.replace("git_stash_guard.py", "something_else.py")
    elif break_it == "missing":
        (tmp_path / ".claude" / "hooks" / "git_stash_guard.py").unlink()
    else:
        settings = "{not json"
    (tmp_path / ".claude" / "settings.json").write_text(settings)
    with pytest.raises(claude_launch.LaunchRefused):
        claude_launch.safety_settings(tmp_path)


def test_builtin_tools_follow_the_allow_list():
    assert claude_launch.builtin_tools(["Read", "Bash(git:*)", "Bash(gh:*)", NEOTOMA_READ]) == "Read,Bash"
    assert claude_launch.builtin_tools([NEOTOMA_READ]) == ""
    assert claude_launch.builtin_tools(["*"]) == "default"


def test_mcp_config_names_the_token_and_never_carries_it():
    env = {"NEOTOMA_BASE_URL": "https://neotoma.invalid/", "NEOTOMA_BEARER_TOKEN": "secret-value"}
    config = claude_launch.mcp_config([NEOTOMA_READ], env)
    assert "secret-value" not in config
    server = json.loads(config)["mcpServers"]["mcpsrv_neotoma"]
    assert server["url"] == "https://neotoma.invalid/mcp"
    assert server["headers"]["Authorization"] == "Bearer ${NEOTOMA_BEARER_TOKEN}"
    assert claude_launch.mcp_config(["Read"], env) == claude_launch.EMPTY_MCP_CONFIG
    assert claude_launch.mcp_config([NEOTOMA_READ], {}) == claude_launch.EMPTY_MCP_CONFIG


def test_child_environment_is_built_from_an_allowlist():
    source = {
        "PATH": "/bin",
        "LC_NUMERIC": "C",
        "UNRELATED_SECRET": "x",
        "ANTHROPIC_API_KEY": "y",
        "GH_TOKEN": "",
        "GITHUB_TOKEN": "z",
        "HTTPS_PROXY": "http://user:pass@proxy.invalid",
        "HTTP_PROXY": "http://proxy.invalid",
    }
    child = claude_launch.child_env(("GH_TOKEN", "GITHUB_TOKEN"), source=source)
    marker = claude_launch.AGENT_CHILD_MARKER_ENV
    assert set(child) == {"PATH", "LC_NUMERIC", "GITHUB_TOKEN", "HTTP_PROXY", marker}


def test_base_environment_names_stay_within_the_dispatcher_allowlist():
    assert set(claude_launch.BASE_ENV_NAMES) <= set(skill_runner.CHILD_ENV_ALLOWLIST)


def test_job_launch_with_tools(monkeypatch):
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://neotoma.invalid")
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "secret-value")
    monkeypatch.setenv("UNRELATED_SECRET", "x")
    cmd, env = claude_launch.job_launch("claude", allowed=["Read", NEOTOMA_READ], system_prompt="S")
    _assert_isolated(cmd)
    _assert_safety_settings(_value(cmd, "--settings"))
    assert _value(cmd, "--tools") == "Read"
    assert _value(cmd, "--allowed-tools") == f"Read,{NEOTOMA_READ}"
    assert "mcpsrv_neotoma" in _value(cmd, "--mcp-config")
    assert "secret-value" not in " ".join(cmd)
    assert env["NEOTOMA_BEARER_TOKEN"] == "secret-value"
    assert "UNRELATED_SECRET" not in env


def test_job_launch_with_no_tool_gets_none_and_no_token(monkeypatch):
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "secret-value")
    cmd, env = claude_launch.job_launch("claude", allowed=())
    _assert_isolated(cmd)
    assert _value(cmd, "--tools") == ""
    assert "--allowed-tools" not in cmd
    assert "--disable-slash-commands" in cmd
    assert _value(cmd, "--mcp-config") == claude_launch.EMPTY_MCP_CONFIG
    assert "NEOTOMA_BEARER_TOKEN" not in env


# ── role runs ──────────────────────────────────────────────────────────────


def _role_run(monkeypatch, tools, **dispatch):
    # Policy reads are covered by their own tests; keep this off a live store.
    task_prompt = dispatch.pop("task_prompt", "do it")
    monkeypatch.setattr(skill_runner, "_load_active_policy_prompt", lambda *a, **kw: "")
    async def inline_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)
    monkeypatch.setattr(asyncio, "to_thread", inline_to_thread)
    monkeypatch.setenv("APIS_HARNESS_PROVIDERS", "claude")
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://neotoma.invalid")
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "test-token")
    skill_runner._agent_def_cache.clear()
    seen: list[dict] = []

    async def spawn(*cmd, **kwargs):
        call = {"cmd": list(cmd)}
        if "--mcp-config" in cmd:
            value = cmd[cmd.index("--mcp-config") + 1]
            call["mcp"] = value if value.startswith("{") else Path(value).read_bytes().decode()
        seen.append(call)
        proc = MagicMock()
        proc.returncode = 0

        async def communicate(input=None):
            return b"done", b""

        proc.communicate = communicate
        return proc

    loader = MagicMock()
    loader.return_value.load.return_value = AgentDefinition(
        entity_id="ent_test", name="cicada", prompt_markdown="You are Cicada.",
        tool_allowlist=tools, aauth_sub="cicada@ateles-swarm",
    )
    with (
        patch("skill_runner.AgentLoader", loader),
        patch("skill_runner.CLAUDE_BIN", "/bin/claude"),
        patch("skill_runner.ATELES_REPO", REPO_ROOT),
        patch("skill_runner._write_harness_event"),
        patch("asyncio.create_subprocess_exec", side_effect=spawn),
    ):
        result = asyncio.run(skill_runner.run_skill(
            "cicada", task_prompt, role="cicada", task_entity_id="ent_task", provider="claude",
            **dispatch,
        ))
    return result, seen


def _fly_command(monkeypatch, tools):
    """The command a Fly-routed dispatch hands to the job builder."""
    import fly_runner

    handed: list[list[str]] = []

    def build_job(**kwargs):
        handed.append(list(kwargs["cmd"]))
        raise fly_runner.FlyIneligible("captured by the test")

    with monkeypatch.context() as routed:
        routed.setattr(fly_runner, "build_job", build_job)
        # This Fly fixture explicitly selects Claude; the task pin reader
        # validates its reason before passing required_provider to run_skill.
        result, spawned = _role_run(
            monkeypatch, tools, runner="fly", required_provider="claude",
            task_prompt="Use Claude to verify the Fly command",
        )
    assert not result.ok and spawned == []  # forced to Fly: nothing ran here
    cmd, = handed
    return cmd


@pytest.mark.parametrize("tools", [f"Read,Bash(git:*),{NEOTOMA_READ}", "*"])
def test_fly_job_command_carries_nothing_added_for_local_runs(monkeypatch, tools):
    """A Fly job is built from the command alone, so no local-only flag may be
    in it."""
    cmd = _fly_command(monkeypatch, tools)
    assert cmd[:3] == ["/bin/claude", "--print", "--append-system-prompt"]
    assert [a for a in cmd[1:] if a.startswith("--") and a != "--model"] == [
        "--print", "--append-system-prompt", "--mcp-config", "--allowed-tools",
    ]
    model = ["--model", _value(cmd, "--model")] if "--model" in cmd else []
    assert len(cmd) == 8 + len(model)


def test_local_flags_are_added_to_a_copy_of_the_built_command(monkeypatch):
    built = _fly_command(monkeypatch, "Read")
    result, (call,) = _role_run(monkeypatch, "Read")
    assert result.ok
    local = call["cmd"]
    # Apart from the temporary file's name, the local command starts with
    # exactly the built one and appends to it.
    def shape(cmd):
        copy = list(cmd)
        copy[copy.index("--mcp-config") + 1] = "<config>"
        return copy

    assert shape(local)[: len(built)] == shape(built)
    _assert_isolated(local)


def test_role_run_loads_only_its_declared_server_and_tools(monkeypatch):
    result, (call,) = _role_run(monkeypatch, f"Read,Bash(git:*),{NEOTOMA_READ}")
    assert result.ok
    cmd = call["cmd"]
    _assert_isolated(cmd)
    _assert_safety_settings(_value(cmd, "--settings"))
    assert _value(cmd, "--tools") == "Read,Bash"
    assert list(json.loads(call["mcp"])["mcpServers"]) == ["mcpsrv_neotoma"]
    assert "test-token" not in " ".join(cmd)


def test_wildcard_role_run_is_still_isolated(monkeypatch):
    result, (call,) = _role_run(monkeypatch, "*")
    assert result.ok
    _assert_isolated(call["cmd"])
    assert _value(call["cmd"], "--tools") == "default"


def test_unwritable_server_config_gives_an_empty_set_not_the_ambient_one(monkeypatch):
    real = skill_runner.tempfile.mkstemp

    def mkstemp(*args, **kwargs):
        if str(kwargs.get("prefix", "")).startswith("apis_mcp_"):
            raise OSError("no space")
        return real(*args, **kwargs)

    monkeypatch.setattr(skill_runner.tempfile, "mkstemp", mkstemp)
    result, (call,) = _role_run(monkeypatch, "Read")
    assert result.ok
    _assert_isolated(call["cmd"])
    assert call["mcp"] == claude_launch.EMPTY_MCP_CONFIG


def test_role_run_without_its_safety_hooks_is_not_launched(monkeypatch):
    def refuse():
        raise claude_launch.LaunchRefused("safety hooks not wired")

    monkeypatch.setattr(skill_runner.claude_launch, "safety_settings", refuse)
    result, seen = _role_run(monkeypatch, "Read")
    assert not result.ok
    assert "safety hooks not wired" in result.error
    assert seen == []


def test_usage_probe_loads_nothing():
    import usage_probe

    cmd = usage_probe.probe_command("claude")
    _assert_isolated(cmd)
    assert _value(cmd, "--tools") == ""
    assert _value(cmd, "--mcp-config") == claude_launch.EMPTY_MCP_CONFIG
    assert _value(cmd, "--settings") == claude_launch.NO_MEMORY_SETTINGS


def test_prompt_only_review_loads_nothing(monkeypatch):
    import usage_alerts

    monkeypatch.setattr(usage_alerts, "schedule_dispatch_check", lambda *a, **k: None)
    monkeypatch.setattr(skill_runner, "_provider_binaries", lambda: {"claude": "/bin/claude"})
    monkeypatch.setenv("APIS_REVIEW_MODELS", '{"claude": "haiku"}')
    monkeypatch.setenv("APIS_HARNESS_PROVIDERS", "claude")
    seen = []

    async def spawn(*cmd, **kwargs):
        seen.append(list(cmd))
        proc = MagicMock()
        proc.returncode = 0

        async def communicate(input=None):
            return b"Verdict: APPROVE\n", b""

        proc.communicate = communicate
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    asyncio.run(skill_runner.run_review_prompt(
        role="waxwing", prompt="review this",
    ))
    cmd, = seen
    _assert_isolated(cmd)
    assert _value(cmd, "--tools") == ""
    assert _value(cmd, "--mcp-config") == claude_launch.EMPTY_MCP_CONFIG
    assert _value(cmd, "--settings") == claude_launch.NO_MEMORY_SETTINGS


def test_local_endpoint_launch_denies_by_default():
    import local_provider

    env: dict[str, str] = {}
    config = MagicMock(base_url="http://127.0.0.1:4000", model="m", small_model="m",
                       context_ceiling_tokens=8000, tool_output_cap_tokens=0)
    with patch.object(local_provider, "local_tools", return_value=["Read"]):
        cmd = local_provider.build_command("claude", "S", ["Read"], config, "/tmp/guards.json")
    _assert_isolated(cmd)
    local_provider.apply_env(env, config)
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
