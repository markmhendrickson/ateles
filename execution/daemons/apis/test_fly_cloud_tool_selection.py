"""Least privilege for a cloud job's tools.

A Fly job gives its model child Neotoma tools only when the role has neither
web access nor a shell: the provider is Claude and every entry of the role's
tool allowlist is a known no-network tool. Everything else, including a list
that is missing or malformed, gets none. Every case here goes through
``build_job``; the runner cases then run the built job through ``run_job``.

Offline: Neotoma's admission check is a stand-in and no machine is started. A
guard enforces it (see below): a non-loopback connection or name lookup, or any
subprocess, fails the test that tried it.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import importlib.util
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

_DAEMON_DIR = Path(__file__).resolve().parent
if str(_DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(_DAEMON_DIR))

# ── Offline guard ───────────────────────────────────────────────────────────
# An interpreter audit hook, so it also sees calls made through any library and
# calls whose error the code under test swallows (each is recorded and fails
# the test afterwards). No process is allowed at all: a child would be outside
# the hook.

_GUARD: dict = {"armed": False, "violations": []}


class OfflineViolation(OSError):
    """A test tried to leave this process."""


def _is_loopback(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("utf-8", "replace")
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


def _offline_violation(event: str, args: tuple) -> str:
    """What *event* would do that these tests may not, or ``""``."""
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
        address = args[1]
        if isinstance(address, tuple) and not _is_loopback(address[0]):
            return "a connection outside loopback"
    elif event in ("socket.getaddrinfo", "socket.gethostbyname"):
        if not _is_loopback(args[0]):
            return "a name lookup outside loopback"
    elif event in ("subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.spawn"):
        program = args[1] if event == "os.spawn" else args[0]
        return f"a process ({os.path.basename(os.fsdecode(program)).split(' ')[0]})"
    return ""


def _audit(event: str, args: tuple) -> None:
    if _GUARD["armed"]:
        violation = _offline_violation(event, args)
        if violation:
            _GUARD["violations"].append(violation)
            raise OfflineViolation(f"offline test guard: {violation}")


sys.addaudithook(_audit)  # cannot be removed; inert unless armed

_GUARD["armed"] = True  # importing the code under test is covered too
try:
    import fly_runner  # noqa: E402
    import skill_runner  # noqa: E402
    import swarm_dispatch  # noqa: E402
    from lib.daemon_runtime import AgentDefinition  # noqa: E402
    from test_fly_runner import (  # noqa: E402,F401 -- fixtures
        FakeFly,
        claude_login,
        _claude_runs_per_job_unless_its_login_machine_is_tested,
        _no_network_role,
        _once,
        _valid_role_jwk,
        make_executor,
    )
    from test_fly_runner import fly_env as _fly_env_fixture  # noqa: E402
    from test_fly_runner import seam as _seam_fixture  # noqa: E402
finally:
    _GUARD["armed"] = False
if _GUARD["violations"]:
    raise OfflineViolation(f"offline test guard, at import: {_GUARD['violations']}")

fly_env = _fly_env_fixture  # the shared fixtures, re-exported so pytest finds them here
seam = _seam_fixture


@pytest.fixture(autouse=True, scope="module")
def _guard_armed_for_this_module():
    """Module scope, so it is armed before any function fixture runs."""
    _GUARD["armed"] = True
    yield
    _GUARD["armed"] = False


@pytest.fixture(autouse=True)
def offline(_guard_armed_for_this_module, monkeypatch, tmp_path_factory):
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    violations = _GUARD["violations"]
    violations.clear()
    yield violations
    assert violations == [], "offline test guard"


@pytest.mark.parametrize(("event", "args"), [
    ("socket.connect", (None, ("192.0.2.1", 443))),
    ("socket.connect", (None, ("2001:db8::1", 443, 0, 0))),
    ("socket.sendto", (None, ("192.0.2.1", 53))),
    ("socket.getaddrinfo", ("neotoma.example.invalid", 443, 0, 0, 0)),
    ("socket.gethostbyname", ("neotoma.example.invalid",)),
    ("subprocess.Popen", ("any-tool", ["any-tool"], None, None)),
    ("subprocess.Popen", ("/x/bin/any-tool", ["any-tool"], None, None)),
    ("os.system", (b"any-tool --version",)),
    ("os.posix_spawn", ("/x/bin/any-tool", ["any-tool"], {})),
    ("os.exec", ("/x/bin/any-tool", ["any-tool"], None)),
    ("os.spawn", (0, "/x/bin/any-tool", ["any-tool"], None)),
])  # fmt: skip
def test_the_guard_counts_this_as_leaving_the_process(event, args):
    assert _offline_violation(event, args)  # judged only; nothing is run


@pytest.mark.parametrize("address", [("127.0.0.1", 1), ("::1", 1, 0, 0), "/tmp/a.sock"])
def test_the_guard_allows_loopback_and_local_sockets(address):
    assert _offline_violation("socket.connect", (None, address)) == ""


def test_the_guard_is_wired_in(offline, blocked_attempts):
    # Neither would reach anything if the guard were broken: a name that cannot
    # resolve, and a program path that does not exist.
    # The tree-wide guard (lib/offline_test_guard.py) sees the lookup first, so
    # count what either guard recorded.
    with pytest.raises((OfflineViolation, PermissionError)):
        socket.getaddrinfo("guard.example.invalid", 443)
    with pytest.raises(OfflineViolation):
        subprocess.run(["/nonexistent-guard-dir/any-tool", "--version"], check=False)
    assert len(offline) + len(blocked_attempts()) == 2
    offline.clear()


OWN_TOKEN = "synthetic-role-token-not-a-secret"
MCP_PATH = "/tmp/apis_mcp_x.json"
KEY_PRIVATE_PART = _valid_role_jwk()["d"]

NO_NETWORK = ["Read", "Grep", "Glob", "LS", "Edit", "Write", "NotebookEdit", "TodoWrite"]

ALLOWED_LISTS = {
    "one-file-tool": ["Read"],
    "every-file-tool": NO_NETWORK,
    "neotoma-wildcard": ["Read", "mcp__mcpsrv_neotoma__*"],
    "neotoma-named": ["mcp__mcpsrv_neotoma__retrieve_entities"],
    "tuple": ("Read", "Grep"),
}

REFUSED_LISTS = {
    "wildcard-string": "*",
    "wildcard": ["*"],
    "wildcard-beside-a-file-tool": ["Read", "*"],
    "bash": ["Bash"],
    "bash-restricted": ["Read", "Bash(gh pr:*)"],
    "bash-one-command": ["Bash(ls)"],
    "web-search": ["Read", "WebSearch"],
    "web-fetch": ["WebFetch"],
    "web-fetch-restricted": ["WebFetch(domain:example.test)"],
    "other-mcp-server": ["Read", "mcp__other__lookup"],
    "similar-server-name": ["mcp__mcpsrv_neotoma_x__lookup"],
    "server-without-a-tool": ["mcp__mcpsrv_neotoma__"],
    "two-rules-in-one-entry-comma": ["mcp__mcpsrv_neotoma__x,Bash"],
    "two-rules-in-one-entry-space": ["mcp__mcpsrv_neotoma__x Bash"],
    "unknown-name": ["Read", "Task"],
    "wrong-case": ["read"],
    "restricted-file-tool": ["Read(docs/*)"],
    "mixed": ["Read", "mcp__mcpsrv_neotoma__*", "Bash"],
    "empty": [],
    "missing": None,
    "a-bare-string": "Read",
    "a-mapping": {"Read": True},
    "a-set": {"Read"},
    "a-non-string-entry": ["Read", None],
    "an-unhashable-entry": ["Read", ["Grep"]],
}


def _claude_cmd(*extra: str) -> list[str]:
    return ["/opt/homebrew/bin/claude", "--print", "--mcp-config", MCP_PATH, *extra]


def _build(provider="claude", *, cmd=None, role="lanius", **kw):
    if cmd is None:
        cmd = {"claude": _claude_cmd(),
               "codex": ["/x/codex", "exec", "--ephemeral", "-"],
               "cursor": ["/x/cursor-agent", "--print", "--approve-mcps"]}[provider]  # fmt: skip
    kw.setdefault("neotoma_tools_granted", True)
    kw.setdefault("neotoma_tool_grant", {"mcpsrv_neotoma": None})
    return fly_runner.build_job(
        provider=provider, role=role, cmd=cmd, stdin=b"the task", timeout=60,
        repository="owner/repo", github_requested=True,
        mcp_config_path=MCP_PATH if provider == "claude" else None, **kw)  # fmt: skip


def test_quoted_analysis_job_drops_role_write_grants(fly_env, claude_login):
    job = fly_runner.build_job(
        provider="claude", role="lanius", cmd=_claude_cmd(), stdin=b"quoted records",
        timeout=60, repository="owner/repo", github_requested=False,
        mcp_config_path=MCP_PATH, confined_analysis=True,
        neotoma_tools_granted=True, role_tools=["Read", "Write", "mcp__mcpsrv_neotoma__correct"],
    )
    assert job.needs_github is False
    assert job.neotoma_mcp == ""
    assert "--mcp-config" not in job.argv
    assert job.argv[job.argv.index("--tools") + 1] == ""


def _files(job) -> dict[str, str]:
    return {f["guest_path"]: base64.b64decode(f["raw_value"]).decode()
            for f in fly_runner.job_files(job, fly_runner.FlyConfig.from_env())}  # fmt: skip


@pytest.fixture
def logins(fly_env, monkeypatch):
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-cursor")
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", OWN_TOKEN)
    return fly_env


@pytest.fixture
def cursor_on(monkeypatch):
    """The rules a Cursor job keeps once Cursor is turned back on."""
    monkeypatch.setattr(fly_runner, "CURSOR_LOGIN_VOLUME_CONFIRMED_WITHOUT_MCP", True)


def _assert_no_neotoma_tools(job):
    assert "--mcp-config" not in job.argv
    assert not any(fly_runner.MCP_CONFIG_PLACEHOLDER in a for a in job.argv)
    assert not any("mcp_servers" in a or MCP_PATH in a for a in job.argv)
    assert job.neotoma_mcp == ""
    assert job.neotoma_tool_allowlist is None
    assert job.neotoma_token_name == ""
    assert "LANIUS_NEOTOMA_TOKEN" not in job.secrets
    assert OWN_TOKEN not in job.secrets.values()
    files = _files(job)
    assert all(OWN_TOKEN not in value for value in files.values())
    spec = json.loads(files["/run/job/job.json"])
    assert "neotoma_mcp" not in spec and "neotoma_tool_allowlist" not in spec
    assert spec["neotoma_token_name"] == ""
    # The key still travels, for the runner's own result record.
    assert spec["neotoma_jwk_name"] == fly_runner.AAUTH_JWK_JOB_NAME
    assert set(job.secrets) == {fly_runner.AAUTH_JWK_JOB_NAME}
    assert job.neotoma_tools_unavailable is True


# ── Claude with a no-network allowlist: Neotoma tools as before ─────────────


@pytest.mark.parametrize("tools", ALLOWED_LISTS.values(), ids=ALLOWED_LISTS.keys())
def test_a_no_network_claude_job_gets_neotoma_through_the_signing_proxy(logins, tools):
    job = _build(role_tools=tools)
    i = job.argv.index("--mcp-config")
    assert job.argv[i + 1] == fly_runner.MCP_CONFIG_PLACEHOLDER
    assert job.argv.count("--strict-mcp-config") == 1
    assert job.neotoma_mcp == "proxy"
    assert job.neotoma_tools_unavailable is False
    assert job.secrets["LANIUS_NEOTOMA_TOKEN"] == OWN_TOKEN  # unchanged for this class


def test_a_no_network_claude_job_with_only_its_own_token_is_unchanged(logins, monkeypatch):
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    job = _build(role_tools=["Read", "mcp__mcpsrv_neotoma__*"])
    assert fly_runner.MCP_CONFIG_PLACEHOLDER in job.argv
    assert job.neotoma_token_name == "LANIUS_NEOTOMA_TOKEN"
    assert job.argv.count("--strict-mcp-config") == 1
    assert job.neotoma_tools_unavailable is False


def test_a_strict_flag_already_in_the_command_is_not_repeated(logins):
    for tools in (["Read"], ["Bash"]):
        job = _build(cmd=_claude_cmd("--strict-mcp-config"), role_tools=tools)
        assert job.argv.count("--strict-mcp-config") == 1


# ── Everything else: no Neotoma tools ───────────────────────────────────────


@pytest.mark.parametrize("tools", REFUSED_LISTS.values(), ids=REFUSED_LISTS.keys())
def test_any_other_claude_allowlist_gets_no_neotoma_tools(logins, tools):
    job = _build(role_tools=tools)
    _assert_no_neotoma_tools(job)
    assert job.argv.count("--strict-mcp-config") == 1


def test_a_caller_that_names_no_allowlist_gets_no_neotoma_tools(logins):
    job = _build()
    _assert_no_neotoma_tools(job)
    assert job.argv.count("--strict-mcp-config") == 1


@pytest.mark.parametrize("granted", [True, False])
def test_the_rule_does_not_depend_on_whether_neotoma_was_granted(logins, granted):
    _assert_no_neotoma_tools(_build(role_tools=["Bash"], neotoma_tools_granted=granted))


@pytest.mark.parametrize("provider", ["codex", "cursor"])
@pytest.mark.parametrize("tools", [["Read"], ["mcp__mcpsrv_neotoma__*"], ["*"]],
                         ids=["file-tool", "neotoma-only", "wildcard"])  # fmt: skip
def test_a_provider_that_always_has_a_shell_gets_no_neotoma_tools(
        logins, cursor_on, provider, tools):  # fmt: skip
    job = _build(provider, role_tools=tools)
    _assert_no_neotoma_tools(job)
    assert "--strict-mcp-config" not in job.argv  # a Claude flag


# ── Having no tools never makes the job ineligible ──────────────────────────


def test_a_missing_mcp_config_slot_does_not_send_a_toolless_job_home(logins):
    job = _build(cmd=["/opt/homebrew/bin/claude", "--print"], role_tools=["Bash"])
    _assert_no_neotoma_tools(job)
    assert job.argv.count("--strict-mcp-config") == 1


@pytest.mark.parametrize("provider", ["codex", "cursor"])
def test_a_shell_provider_without_a_tool_grant_is_still_eligible(logins, cursor_on, provider):
    _assert_no_neotoma_tools(_build(provider, role_tools=["Read"], neotoma_tool_grant=None))


def test_prompt_text_naming_the_mcp_flag_does_not_make_a_job_ineligible(logins):
    prompt = f"Never edit the --mcp-config file; {fly_runner.MCP_CONFIG_PLACEHOLDER}."
    job = _build(cmd=_claude_cmd("--append-system-prompt", prompt), role_tools=["Bash"])
    assert job.system_prompt == prompt
    assert "--mcp-config" not in job.argv
    assert job.argv.count("--strict-mcp-config") == 1


# ── A child given Neotoma tools holds nothing else ──────────────────────────

# Spelled out here rather than read from the module, so a shortened list there
# fails. `--allowed-tools` only preapproves, so it is no part of the boundary.
MUST_BE_DENIED = {"Bash", "BashOutput", "KillShell", "Monitor", "PowerShell", "WebFetch",
                  "WebSearch", "Task", "Agent", "Workflow", "Skill"}  # fmt: skip
# Process files, the login volume, the job's files, and its HOME's dot entries.
MUST_BE_UNREADABLE = {"Read(//proc/**)", "Read(//data/**)", "Read(//run/job/**)",
                      "Read(~/.*)", "Read(~/.*/**)"}  # fmt: skip


def _value(argv: list[str], option: str) -> str:
    assert argv.count(option) == 1, f"{option} appears {argv.count(option)} times"
    return argv[argv.index(option) + 1]


def _assert_confined(job, builtins: list[str]):
    assert fly_runner.MCP_CONFIG_PLACEHOLDER in job.argv
    assert job.argv.count("--strict-mcp-config") == 1
    assert job.argv.count("--disable-slash-commands") == 1
    assert _value(job.argv, "--setting-sources") == ""
    assert _value(job.argv, "--tools") == ",".join(builtins)
    denied = set(_value(job.argv, "--disallowed-tools").split(","))
    assert MUST_BE_DENIED <= denied
    assert MUST_BE_UNREADABLE <= denied


@pytest.mark.parametrize(("tools", "builtins"), [
    (["Read"], ["Read"]),
    (NO_NETWORK, NO_NETWORK),
    (["Read", "mcp__mcpsrv_neotoma__*"], ["Read"]),
    (["mcp__mcpsrv_neotoma__*"], []),
    (["mcp__mcpsrv_neotoma__retrieve_entities"], []),
    (["Grep", "Read", "Grep"], ["Grep", "Read"]),
], ids=["one", "every", "mixed", "wildcard-only", "named-only", "repeated"])  # fmt: skip
def test_a_job_with_neotoma_tools_has_exactly_the_roles_built_in_tools(logins, tools, builtins):
    _assert_confined(_build(role_tools=tools), builtins)


def test_confinement_applies_to_the_static_token_path_too(logins, monkeypatch):
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    _assert_confined(_build(role_tools=["Read"]), ["Read"])


def test_confinement_does_not_depend_on_whether_neotoma_was_granted(logins):
    _assert_confined(_build(role_tools=["Read"], neotoma_tools_granted=False), ["Read"])


def test_the_commands_own_denials_are_kept_in_one_list(logins):
    cmd = _claude_cmd("--allowed-tools", "Read", "--disallowed-tools",
                      "mcp__mcpsrv_neotoma__correct,Bash", "--strict-mcp-config")  # fmt: skip
    job = _build(cmd=cmd, role_tools=["Read"])
    denied = _value(job.argv, "--disallowed-tools").split(",")
    assert denied[:2] == ["mcp__mcpsrv_neotoma__correct", "Bash"]
    assert len(denied) == len(set(denied))
    assert _value(job.argv, "--allowed-tools") == "Read"
    _assert_confined(job, ["Read"])


@pytest.mark.parametrize("extra", [
    ["--settings", "/x/settings.json"],
    ["--setting-sources", "project"],
    ["--tools", "default"],
    ["--plugin-dir", "/x"],
    ["--add-dir", "/"],
    ["--agents", "{}"],
    ["--permission-mode", "bypassPermissions"],
    ["--dangerously-skip-permissions"],
    ["--mcp-config", "/x/other.json"],
    ["--model"],
    ["--allowedTools", "Bash"],
    ["a-positional-argument"],
], ids=lambda extra: extra[0])  # fmt: skip
def test_an_option_that_could_add_a_capability_is_refused_not_sent_home(logins, extra):
    with pytest.raises(fly_runner.FlyConfigInvalid, match="cannot be confined") as caught:
        _build(cmd=_claude_cmd(*extra), role_tools=["Read"])
    assert not isinstance(caught.value, fly_runner.FlyIneligible)


def test_a_job_without_neotoma_tools_keeps_the_roles_other_tools(logins):
    job = _build(cmd=_claude_cmd("--allowed-tools", "Read,Bash"), role_tools=["Read", "Bash"])
    _assert_no_neotoma_tools(job)
    for option in ("--tools", "--setting-sources", "--disallowed-tools"):
        assert option not in job.argv


# ── Codex and Cursor: no MCP server from outside the command ────────────────


def test_a_codex_job_ignores_the_login_volumes_config(logins):
    job = _build("codex", role_tools=["Bash"])
    assert job.argv[1:3] == ["exec", "--ignore-user-config"]
    assert job.argv.count("--ignore-user-config") == 1


def test_the_codex_flag_follows_exec_wherever_exec_is(logins):
    cmd = ["/x/codex", "--strict-config", "exec", "--ignore-user-config", "-"]
    assert _build("codex", cmd=list(cmd), role_tools=["Bash"]).argv[1:] == cmd[1:]
    job = _build("codex", cmd=["/x/codex", "--strict-config", "exec", "-"], role_tools=["Bash"])
    assert job.argv[1:] == ["--strict-config", "exec", "--ignore-user-config", "-"]


def test_a_codex_command_without_exec_is_refused(logins):
    with pytest.raises(fly_runner.FlyConfigInvalid, match="expected shape"):
        _build("codex", cmd=["/x/codex", "-"], role_tools=["Bash"])


def test_a_cursor_job_approves_no_mcp_server(logins, cursor_on):
    job = _build("cursor", role_tools=["Bash"])
    assert "--approve-mcps" not in job.argv
    assert "--print" in job.argv


# ── The path rules cover the runner's own directories ───────────────────────


def test_the_path_rules_cover_the_runners_own_locations(logins):
    denied = set(_value(_build(role_tools=["Read"]).argv, "--disallowed-tools").split(","))
    assert f"Read(/{fly_runner.JOB_DIR}/**)" in denied
    assert fly_runner.CLAUDE_TOKEN_FILE.startswith("/data/") and "Read(//data/**)" in denied


# ── Cursor is off on Fly until its login volume is confirmed ────────────────

CURSOR_OFF = "Cursor is off on Fly"


def test_cursor_is_off_as_committed():
    assert fly_runner.CURSOR_LOGIN_VOLUME_CONFIRMED_WITHOUT_MCP is False


@pytest.mark.parametrize("machine", [True, False], ids=["login-machine", "no-login-machine"])
@pytest.mark.parametrize("tools", [["Read"], ["Bash"], ["*"]], ids=["file", "shell", "all"])
def test_a_cursor_job_is_refused_for_another_provider_and_never_the_mac(
        logins, monkeypatch, tools, machine):  # fmt: skip
    if not machine:
        monkeypatch.delenv("APIS_FLY_CURSOR_MACHINE_ID")
    with pytest.raises(fly_runner.FlyIneligible, match=CURSOR_OFF) as caught:
        _build("cursor", role_tools=tools)
    assert caught.value.provider_specific is True
    assert caught.value.never_local is True
    assert "CURSOR_LOGIN_VOLUME_CONFIRMED_WITHOUT_MCP" in str(caught.value)


def test_a_seated_read_only_cursor_run_is_refused_the_same_way(logins):
    with pytest.raises(fly_runner.FlyIneligible, match=CURSOR_OFF) as caught:
        _build("cursor", role_tools=["Read"], owns_pending_gate=True, github_read_only=True)
    assert caught.value.never_local is True


def test_confirming_the_volume_turns_cursor_back_on(logins, cursor_on):
    assert _build("cursor", role_tools=["Bash"]).provider == "cursor"


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_the_other_providers_are_not_turned_off(logins, provider):
    assert _build(provider, role_tools=["Bash"]).provider == provider


@pytest.fixture
def route(fly_env, seam, monkeypatch, tmp_path):
    """The provider loop over real class-routed attempts: not forced onto Fly,
    so an ordinary ineligibility would run on the Mac."""
    spawned, fake_exec = seam
    monkeypatch.setattr(fly_runner, "process_start_token", lambda pid: "test-start")
    # A login machine is configured, so only Cursor being off keeps it away.
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-cursor")
    stub = tmp_path / "cursor"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    monkeypatch.setenv("APIS_CURSOR_BIN", str(stub))
    monkeypatch.setattr(skill_runner, "CURSOR_BIN", str(stub))
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    fake = FakeFly()
    fake.machines["m-cursor"] = {"id": "m-cursor", "state": "stopped", "login": True,
                                 "instance_id": "v1", "config": {"mounts": []}}  # fmt: skip
    executor, minted, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok\n"})
    executor.config.login_machines["cursor"] = "m-cursor"
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    monkeypatch.setattr(skill_runner, "_refresh_usage_snapshot", lambda *a, **k: None)
    cooled: list = []
    monkeypatch.setattr(skill_runner, "cool_down", lambda name, *a, **k: cooled.append(name))
    monkeypatch.setattr(skill_runner, "_cool_after_capacity_failure",
                        lambda name, result, **k: cooled.append(name))  # fmt: skip
    seen = {"spawned": spawned, "minted": minted, "cooled": cooled, "fake": fake}

    def run(candidates, **kw):
        monkeypatch.setattr(skill_runner, "provider_candidates",
                            lambda *a, **k: list(candidates))  # fmt: skip

        async def attempt(selected, **options):
            return await skill_runner._run_skill_once(
                "lanius", "check the gates", provider=selected, role="lanius",
                action_class="carry_forward_check", model="m", repository="owner/repo",
                github_token="t-local", **options,
            )  # fmt: skip

        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            return asyncio.run(skill_runner._run_provider_attempts(
                "lanius", attempt, role="lanius",
                binaries={"cursor": str(stub), "claude": "/usr/bin/claude-test"},
                fly_bound=frozenset({"claude", "cursor"}), **kw,
            ))  # fmt: skip

    return run, seen


def test_the_router_moves_from_cursor_to_a_cloud_provider(route):
    run, seen = route
    result = run(["cursor", "claude"])
    assert result.ok, result.error
    assert result.provider == "claude"
    assert result.attempted_providers == ("cursor", "claude")
    assert seen["spawned"] == [] and seen["cooled"] == []  # Cursor is not cooled
    # Its login machine was never claimed or started.
    assert not [r for r in seen["fake"].calls("POST") if "m-cursor" in r.url.path]


@pytest.mark.parametrize("pin", [{}, {"provider": "cursor"}], ids=["only-candidate", "pinned"])
def test_a_cursor_dispatch_with_no_other_provider_is_refused_not_run_here(route, pin):
    run, seen = route
    result = run(["cursor"], **pin)
    assert not result.ok
    assert result.error.startswith("fly runner refused: not eligible for Fly")
    assert CURSOR_OFF in result.error
    assert result.fly_never_local  # a builder takes no local delivery path
    assert seen["spawned"] == [] and seen["minted"] == [] and seen["cooled"] == []


def test_the_provider_tried_after_cursor_cannot_run_on_the_mac_either(route, monkeypatch):
    # Claude must give this role its tools and has no proxy to do it with: an
    # ordinary ineligibility, which after Cursor's refusal stays a refusal.
    _no_network_role(monkeypatch)
    monkeypatch.setattr(fly_runner, "FLY_NEOTOMA_PROXY_PROVIDERS", frozenset())
    run, seen = route
    result = run(["cursor", "claude"])
    assert not result.ok
    assert result.attempted_providers == ("cursor", "claude")
    # Claude's own refusal carries it to the builder.
    assert result.provider == "claude" and result.fly_ineligible_before_launch
    assert result.fly_never_local
    assert seen["spawned"] == [] and seen["minted"] == []


def test_the_build_handoff_says_why_and_takes_no_local_path(monkeypatch):
    import build_delivery
    from test_fly_delivery_dispatch import _empty_spec_state, dispatcher, trigger

    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "open_or_merge_pr")
    refusal = f"fly runner refused: not eligible for Fly: {CURSOR_OFF}"

    async def run_delivery(plan, launch, blocked):
        return skill_runner.SkillResult("cicada", False, None, "", "", error=refusal,
                                        fly_never_local=True)  # fmt: skip

    async def no_worktree(*a, **kw):
        raise AssertionError("the local build path was taken")

    monkeypatch.setattr(build_delivery, "run_fly_delivery", run_delivery)
    monkeypatch.setattr(build_delivery, "prepare_build_worktree", no_worktree)
    with pytest.raises(build_delivery.FlyDeliveryEnded) as ended:
        asyncio.run(dispatcher()._open_implementation_pr(trigger(), _empty_spec_state()))
    assert "build not started" in ended.value.text and CURSOR_OFF in ended.value.text


def test_the_same_ineligibility_without_cursor_does_run_here(route, monkeypatch):
    # The control for the test above: this harness does see a local run.
    _no_network_role(monkeypatch)
    monkeypatch.setattr(fly_runner, "FLY_NEOTOMA_PROXY_PROVIDERS", frozenset())
    run, seen = route
    result = run(["claude"])
    assert result.ok, result.error
    assert len(seen["spawned"]) == 1


# ── With no key, the static token is not shipped and nothing runs ───────────


@pytest.mark.parametrize("provider", ["claude", "codex", "cursor"])
def test_a_toolless_job_with_only_a_static_token_is_refused_not_sent_home(
        logins, cursor_on, monkeypatch, provider):  # fmt: skip
    # The runner would have no identity for its result record. A refusal, not
    # ineligibility: this rule never turns a cloud run into a local one.
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    with pytest.raises(fly_runner.FlyConfigInvalid, match="no AAuth key") as caught:
        _build(provider, role_tools=["Bash"])
    assert not isinstance(caught.value, fly_runner.FlyIneligible)
    assert OWN_TOKEN not in str(caught.value)


# ── The runner: no config, no proxy, and the key stays with the runner ──────


def _load_run_job():
    path = _DAEMON_DIR.parents[2] / "deploy" / "fly-runner" / "run_job.py"
    spec = importlib.util.spec_from_file_location("fly_run_job_tool_selection", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["fly_run_job_tool_selection"] = module
    spec.loader.exec_module(module)
    return module


def _run_on_runner(job, tmp_path, monkeypatch):
    """Run a built job through ``run_job.main`` with a stand-in CLI. Returns
    what the CLI child could see, the proxy starts and the record's auth."""
    run_job = _load_run_job()
    job_dir = tmp_path / "job"
    for guest_path, value in _files(job).items():
        target = job_dir / Path(guest_path).relative_to(fly_runner.JOB_DIR)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value)
    # Unset the names the runner probes for, as on a runner machine.
    for name in (*run_job.DEFAULT_PROBE_ENV_NAMES,
                 *json.loads(_files(job)["/run/job/job.json"])["probe_env_names"]):  # fmt: skip
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "runner-home"))
    # The probe counts a path it cannot inspect as present (``/root`` on a
    # Linux host this user cannot enter), so name only a path of the test's own,
    # as the delivery tests do.
    monkeypatch.setattr(run_job, "probe_paths_default",
                        lambda: (str(tmp_path / "operator.env"),))  # fmt: skip
    seen: dict = {"proxy_starts": 0}

    class Proxy:
        def stop(self):
            pass

    def start_proxy(job, ident):
        seen["proxy_starts"] += 1
        seen["proxy_allowlist"] = job.neotoma_tool_allowlist
        return Proxy(), 4999, ""

    monkeypatch.setattr(run_job, "start_neotoma_proxy", start_proxy)

    def cli(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        seen["argv"] = argv
        seen["job_dir_exists"] = job_dir.exists()
        seen["home"] = {str(p.relative_to(cwd)): p.read_text(errors="replace")
                        for p in Path(cwd).rglob("*") if p.is_file()}  # fmt: skip
        seen["visible"] = "\n".join(
            [*argv, *env.values(), (stdin or b"").decode(), *seen["home"].values()])
        return 0, b"done\n", b"", False

    def writer(base_url, auth, record):
        seen["refused"] = record.get("refused", "")  # why, when the run did not start
        seen["record_headers"] = auth(f"{base_url}/store", b"{}")
        return True

    deadline = datetime.fromtimestamp(time.time() + 600, tz=timezone.utc).isoformat()
    rc = run_job.main(job_dir, writer=writer, runner=cli, hard_exit=lambda code: None,
                      environ={run_job.DEADLINE_ENV: deadline})  # fmt: skip
    assert rc == 0, seen.get("refused")
    return seen


def _assert_signed_record_and_key_kept_back(seen):
    headers = {name.lower() for name in seen["record_headers"]}
    assert "signature" in headers and "authorization" not in headers
    # The job files are gone before the CLI starts, and nothing the CLI is
    # given (argv, environment, stdin, its home) holds the key.
    assert seen["job_dir_exists"] is False
    assert KEY_PRIVATE_PART not in seen["visible"]


def test_the_runner_writes_no_mcp_config_and_starts_no_proxy(logins, tmp_path, monkeypatch):
    seen = _run_on_runner(_build(role_tools=["Bash"]), tmp_path, monkeypatch)
    assert seen["proxy_starts"] == 0
    assert "--mcp-config" not in seen["argv"]
    assert seen["argv"].count("--strict-mcp-config") == 1
    assert not any(name.endswith("mcp.json") for name in seen["home"])
    assert OWN_TOKEN not in seen["visible"]
    _assert_signed_record_and_key_kept_back(seen)


def test_the_runner_still_serves_a_no_network_job_through_the_proxy(
        logins, tmp_path, monkeypatch):  # fmt: skip
    # The control for the test above: the same harness does see a config and
    # a proxy start when the job is given Neotoma tools.
    seen = _run_on_runner(_build(role_tools=["Read"]), tmp_path, monkeypatch)
    assert seen["proxy_starts"] == 1
    assert "--mcp-config" in seen["argv"]
    assert any(name.endswith("mcp.json") for name in seen["home"])
    assert seen["home"] and all(name.startswith(".") for name in seen["home"])
    assert OWN_TOKEN not in seen["visible"]
    _assert_signed_record_and_key_kept_back(seen)


# ── The dispatcher passes the role's list, and the result says what it had ──


def _dispatch(tools, fly_env, seam, monkeypatch, stdout="result\n"):
    spawned, fake_exec = seam
    # A reservation is stamped with this process's start time, read with `ps`.
    monkeypatch.setattr(fly_runner, "process_start_token", lambda pid: "test-start")
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", OWN_TOKEN)
    monkeypatch.setattr(
        skill_runner, "_load_agent_def",
        lambda role: AgentDefinition(entity_id="e", name=role, prompt_markdown="You are lanius.",
                                     tool_allowlist=tools, aauth_sub=f"{role}@ateles-swarm"),
    )  # fmt: skip
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    executor, _, _ = make_executor(FakeFly(), record={"exit_code": 0, "stdout": stdout})
    launched = []
    real_run = executor.run

    async def run(job):
        # As launched: the executor clears the job's secrets when it is done.
        launched.append(dataclasses.replace(job, secrets=dict(job.secrets)))
        return await real_run(job)

    monkeypatch.setattr(executor, "run", run)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(action_class="carry_forward_check", model="m",
                       repository="owner/repo", github_token="t-local")  # fmt: skip
    assert result.ok and spawned == []  # it ran on Fly, never locally
    (job,) = launched
    return job, result


def test_a_dispatched_shell_role_runs_on_fly_without_tools_and_says_so(
        fly_env, seam, monkeypatch):  # fmt: skip
    job, result = _dispatch(["Read", "Bash"], fly_env, seam, monkeypatch)
    _assert_no_neotoma_tools(job)
    assert job.argv.count("--strict-mcp-config") == 1
    assert fly_runner.KEY_ONLY_NEOTOMA_TOOLS_NOTE in result.stdout


def test_a_dispatched_no_network_role_keeps_its_tools(fly_env, seam, monkeypatch):
    job, result = _dispatch(["Read", "mcp__mcpsrv_neotoma__*"], fly_env, seam, monkeypatch)
    assert job.neotoma_mcp == "proxy"
    _assert_confined(job, ["Read"])  # the dispatcher's own command, confined
    assert fly_runner.KEY_ONLY_NEOTOMA_TOOLS_NOTE not in result.stdout


def test_the_note_does_not_change_what_a_report_line_parser_reads(fly_env, seam, monkeypatch):
    report = "GATE_INHERITANCE: blocked\nGATE_PENDING: arch,ux\n"
    _, result = _dispatch(["Bash"], fly_env, seam, monkeypatch, stdout=report)
    assert fly_runner.KEY_ONLY_NEOTOMA_TOOLS_NOTE in result.stdout
    assert swarm_dispatch.parse_pending_gates(result.stdout) == {"arch", "ux"}
    assert swarm_dispatch.parse_gate_verdict(result.stdout) == "blocked"


# ── Web search with Neotoma read tools, for the roles the operator names ────
#
# APIS_FLY_CLOUD_WEB_NEOTOMA_READS is a comma-separated list of exact role
# names. Unset, empty or malformed means no role. A role with a shell never
# gets Neotoma tools, named or not.

NEO = "mcp__mcpsrv_neotoma__"
WEB_READ = ["Read", "WebSearch", "WebFetch", NEO + "retrieve_entities", NEO + "list_entity_types"]
SWITCH = fly_runner.CLOUD_WEB_NEOTOMA_READS_ENV
READ_NAMES = ("retrieve_entities", "list_entity_types")
MEROPS_TOOLS = ["Read", "WebSearch", "WebFetch", NEO + "retrieve_entities",
                NEO + "retrieve_entity_by_identifier", NEO + "list_entity_types"]


@pytest.fixture
def web_reads_on(monkeypatch):
    """The role the generic builds use (``lanius``) is named."""
    monkeypatch.setenv(SWITCH, "lanius")


@pytest.fixture(autouse=True)
def _web_reads_default_off(monkeypatch):
    monkeypatch.delenv(SWITCH, raising=False)


def _build_as(fly_env, role, tools, **kw):
    """A build for another role, with that role's key file in place."""
    key = _valid_role_jwk()
    key["sub"] = f"{role}@ateles-swarm"
    (fly_env / "keys" / f"{role}.jwk.json").write_text(json.dumps(key))
    return _build(role=role, role_tools=tools, **kw)


def test_the_switch_names_nobody_in_code():
    assert fly_runner.cloud_web_neotoma_reads_roles() == frozenset()
    assert fly_runner.cloud_web_neotoma_reads_enabled("lanius") is False
    assert fly_runner.cloud_web_neotoma_reads_enabled("merops") is False


def test_merops_is_default_off_and_refuses_to_launch(logins):
    with pytest.raises(fly_runner.FlyConfigInvalid, match="merops is off"):
        _build_as(logins, "merops", MEROPS_TOOLS)


@pytest.mark.parametrize("role", ["Merops", " merops", "merops ", "ｍｅｒｏｐｓ"])
def test_merops_alias_cannot_build_a_less_confined_job(logins, monkeypatch, role):
    monkeypatch.setenv(SWITCH, "merops")
    with pytest.raises(fly_runner.FlyConfigInvalid, match="merops role name"):
        _build_as(logins, role, MEROPS_TOOLS)


@pytest.mark.parametrize("role", ["Merops", " merops", "merops ", "ｍｅｒｏｐｓ"])
def test_direct_merops_launch_rejects_an_alias_before_local_spawn(seam, role):
    spawned, fake_exec = seam
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = asyncio.run(skill_runner._run_skill_once(
            "merops", "research", role=role, provider="claude", runner="local"))
    assert not result.ok
    assert result.fly_nothing_launched
    assert "merops role name must be exact" in result.error
    assert spawned == []


def test_direct_exact_merops_launch_forces_fly_before_local_spawn(
        fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    monkeypatch.setattr(
        skill_runner, "_load_agent_def",
        lambda role: AgentDefinition(
            entity_id="e", name=role, prompt_markdown="You are merops.",
            tool_allowlist=MEROPS_TOOLS, aauth_sub="merops@ateles-swarm"),
    )
    skill_dir = skill_runner.ATELES_REPO / ".claude" / "skills" / "merops"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# merops\n")
    monkeypatch.delenv(SWITCH, raising=False)
    monkeypatch.delenv("APIS_FLY_RUNNER_CLASSES", raising=False)
    monkeypatch.setattr(skill_runner, "_refresh_usage_snapshot", lambda *a, **k: None)

    async def inline_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline_to_thread)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = asyncio.run(skill_runner._run_skill_once(
            "merops", "research", role="merops", provider="claude",
            runner="local", repository="owner/repo"))
    assert not result.ok
    assert "fly runner refused: merops is off" in result.error
    assert spawned == []


@pytest.mark.parametrize("tools", [None, [], ["WebSearch"],
                                   ["WebSearch", NEO + "store"],
                                   [*MEROPS_TOOLS, "Bash"]])
def test_merops_refuses_an_unconfined_tool_shape(logins, monkeypatch, tools):
    monkeypatch.setenv(SWITCH, "merops")
    with pytest.raises(fly_runner.FlyConfigInvalid, match="merops needs"):
        _build_as(logins, "merops", tools)


def test_merops_named_exactly_gets_web_and_only_neotoma_reads(logins, monkeypatch):
    monkeypatch.setenv(SWITCH, "merops")
    job = _build_as(logins, "merops", MEROPS_TOOLS)
    assert job.neotoma_mcp == "proxy"
    assert job.neotoma_tool_allowlist == (
        "retrieve_entities", "retrieve_entity_by_identifier", "list_entity_types")
    _assert_web_confined(job, ["Read", "WebSearch", "WebFetch"], MEROPS_TOOLS)
    _assert_ships_no_write(job, ["Read", "WebSearch", "WebFetch"],
                           job.neotoma_tool_allowlist)
    assert set(job.secrets) == {fly_runner.AAUTH_JWK_JOB_NAME}


@pytest.mark.parametrize("name", [
    "store", "correct", "delete_entity", "create_relationship", "merge_entities",
    "publish_rendered_page", "submit_issue", "update_schema_incremental"])
def test_merops_cannot_ship_any_write_tool(logins, monkeypatch, name):
    monkeypatch.setenv(SWITCH, "merops")
    job = _build_as(logins, "merops", [*MEROPS_TOOLS, NEO + name])
    assert name not in job.neotoma_tool_allowlist
    assert NEO + name not in _value(job.argv, "--allowed-tools").split(",")


def test_merops_proxy_refuses_a_write_before_signing(logins, monkeypatch):
    from test_fly_neotoma_proxy import _in_memory_mcp_request

    monkeypatch.setenv(SWITCH, "merops")
    job = _build_as(logins, "merops", [*MEROPS_TOOLS, NEO + "store"])
    body = (b'{"jsonrpc":"2.0","id":1,"method":"tools/call",'
            b'"params":{"name":"store","arguments":{}}}')
    status, _, signatures, forwarded = _in_memory_mcp_request(
        body, job.neotoma_tool_allowlist)
    assert status == 403
    assert signatures == [] and forwarded == []


@pytest.mark.parametrize("failure", ["configuration", "launch"])
@pytest.mark.parametrize("role", ["merops", "Merops", " merops", "merops ", "ｍｅｒｏｐｓ"])
def test_run_skill_keeps_merops_on_fly_when_local_was_requested(
        fly_env, seam, monkeypatch, failure, role):  # fmt: skip
    """The public dispatch path must not use the Mac after a Fly refusal."""
    spawned, fake_exec = seam
    monkeypatch.setattr(
        skill_runner, "_load_agent_def",
        lambda role: AgentDefinition(
            entity_id="e", name=role, prompt_markdown="You are merops.",
            tool_allowlist=MEROPS_TOOLS, aauth_sub=f"{role}@ateles-swarm"),
    )
    monkeypatch.setenv("APIS_HARNESS_PROVIDERS", "claude")
    monkeypatch.setenv("APIS_HARNESS_HEADROOM", '{"claude": 1.0}')
    monkeypatch.delenv("APIS_FLY_RUNNER_CLASSES", raising=False)
    monkeypatch.setattr(skill_runner, "_refresh_usage_snapshot", lambda *a, **k: None)

    async def inline_to_thread(fn, *args, **kwargs):
        # All thread targets in this offline seam are local stand-ins.
        return fn(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline_to_thread)
    key = _valid_role_jwk()
    key["sub"] = f"{role}@ateles-swarm"
    (fly_env / "keys" / f"{role}.jwk.json").write_text(json.dumps(key))
    skill_dir = skill_runner.ATELES_REPO / ".claude" / "skills" / "merops"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# merops\n")
    executor, _, _ = make_executor(FakeFly())
    executor.config.local_fallback = True
    attempted = []
    mcp_paths = []
    build_job = fly_runner.build_job

    def recording_build_job(**kwargs):
        mcp_paths.append(kwargs["mcp_config_path"])
        return build_job(**kwargs)

    monkeypatch.setattr(fly_runner, "build_job", recording_build_job)

    async def failed_launch(job):
        attempted.append(job)
        raise fly_runner.FlyLaunchError("test launch failure")

    monkeypatch.setattr(executor, "run", failed_launch)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    if failure == "launch":
        monkeypatch.setenv(SWITCH, "merops")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = asyncio.run(skill_runner.run_skill(
            "merops", "Use Claude for this Merops Fly routing check", role=role,
            provider="claude", required_provider="claude",
            runner="local", repository="owner/repo",
        ))
    assert not result.ok
    assert "fly runner refused" in result.error
    assert len(attempted) == (1 if failure == "launch" and role == "merops" else 0)
    assert spawned == []
    if role == "merops":
        assert mcp_paths
    assert all(path and not Path(path).exists() for path in mcp_paths)


def test_merops_proposal_defines_unreadable_task_and_no_sources_outcomes():
    proposal = (_DAEMON_DIR.parent.parent.parent / "docs" / "proposals"
                / "merops_open_web_research.md").read_text()
    prompt = proposal.split("## Prompt\n", 1)[1].split("## Operator activation", 1)[0]
    prompt = " ".join(prompt.split())
    assert "If the requesting task is missing or unreadable, refuse before any search" in prompt
    assert "one-line reason" in prompt
    assert "no suitable sources found" in prompt
    assert all(field in prompt for field in (
        "`requesting_task_id`", "`queries_tried`", "`date_checked`",
        "`findings: []`", "`sources: []`", "`uncertainty`"))


@pytest.mark.parametrize("value", [
    "", "1", "0", "true", "*", "all", "waxwing,all", "waxwing,*", "waxwing,", ",waxwing",
    "waxwing,,pavo", "waxwing, pavo", " waxwing", "waxwing ", "Waxwing", "waxwing;pavo",
    "waxwing pavo", "wax*", "waxwing,1",
])  # fmt: skip
def test_an_unset_empty_or_malformed_value_names_nobody(monkeypatch, value):
    monkeypatch.setenv(SWITCH, value)
    assert fly_runner.cloud_web_neotoma_reads_roles() == frozenset()
    assert fly_runner.cloud_web_neotoma_reads_enabled("waxwing") is False
    assert fly_runner.cloud_web_neotoma_reads_enabled("lanius") is False


@pytest.mark.parametrize(("value", "named"), [
    ("waxwing", {"waxwing"}), ("waxwing,pavo", {"waxwing", "pavo"}),
    ("waxwing,waxwing", {"waxwing"}),
])  # fmt: skip
def test_a_list_of_exact_role_names_names_exactly_those(monkeypatch, value, named):
    monkeypatch.setenv(SWITCH, value)
    assert fly_runner.cloud_web_neotoma_reads_roles() == frozenset(named)
    assert fly_runner.cloud_web_neotoma_reads_enabled("lanius") is False
    assert all(fly_runner.cloud_web_neotoma_reads_enabled(r) for r in named)


def test_a_named_role_gets_no_neotoma_tools_while_the_switch_is_unset(logins):
    _assert_no_neotoma_tools(_build(role_tools=WEB_READ))


@pytest.mark.parametrize("value", ["", "1", "*", "all", "waxwing", "waxwing,pavo"])
def test_a_role_not_named_is_unchanged(logins, monkeypatch, value):
    monkeypatch.setenv(SWITCH, value)
    _assert_no_neotoma_tools(_build(role_tools=WEB_READ))


def test_a_named_role_gets_the_proxy_with_only_its_reads(logins, web_reads_on):
    job = _build(role_tools=WEB_READ)
    assert job.neotoma_mcp == "proxy"
    assert job.neotoma_tools_unavailable is False
    assert job.neotoma_tool_allowlist == READ_NAMES
    spec = json.loads(_files(job)["/run/job/job.json"])
    assert spec["neotoma_tool_allowlist"] == list(READ_NAMES)
    assert job.neotoma_token_name == "" and OWN_TOKEN not in job.secrets.values()
    assert set(job.secrets) == {fly_runner.AAUTH_JWK_JOB_NAME}
    assert all(OWN_TOKEN not in v for v in _files(job).values())


def _assert_web_confined(job, builtins: list[str], allowed: list[str]):
    assert fly_runner.MCP_CONFIG_PLACEHOLDER in job.argv
    assert job.argv.count("--strict-mcp-config") == 1
    assert job.argv.count("--disable-slash-commands") == 1
    assert _value(job.argv, "--setting-sources") == ""
    assert _value(job.argv, "--tools") == ",".join(builtins)
    assert _value(job.argv, "--allowed-tools") == ",".join(allowed)
    denied = set(_value(job.argv, "--disallowed-tools").split(","))
    assert (MUST_BE_DENIED - {"WebFetch", "WebSearch"}) <= denied
    assert {"Edit", "Write", "NotebookEdit", "MultiEdit"} <= denied
    assert MUST_BE_UNREADABLE <= denied
    assert not {"WebFetch", "WebSearch"} & denied


def test_the_child_holds_only_the_reads_and_the_web(logins, web_reads_on):
    _assert_web_confined(_build(role_tools=WEB_READ), ["Read", "WebSearch", "WebFetch"], WEB_READ)


def test_a_wider_preapproval_in_the_command_does_not_survive(logins, web_reads_on):
    cmd = _claude_cmd("--allowed-tools", "Bash,Write,mcp__mcpsrv_neotoma__*",
                      "--disallowed-tools", NEO + "correct")  # fmt: skip
    job = _build(cmd=cmd, role_tools=WEB_READ)
    _assert_web_confined(job, ["Read", "WebSearch", "WebFetch"], WEB_READ)
    assert _value(job.argv, "--disallowed-tools").split(",")[0] == NEO + "correct"


@pytest.mark.parametrize("extra", [
    ["--settings", "/x/settings.json"], ["--tools", "default"], ["--add-dir", "/"],
    ["--permission-mode", "bypassPermissions"], ["--dangerously-skip-permissions"],
    ["--mcp-config", "/x/other.json"], ["a-positional-argument"],
], ids=lambda extra: extra[0])  # fmt: skip
def test_an_option_that_could_add_a_capability_is_refused(logins, web_reads_on, extra):
    with pytest.raises(fly_runner.FlyConfigInvalid, match="cannot be confined"):
        _build(cmd=_claude_cmd(*extra), role_tools=WEB_READ)


SHELLS = ["Bash", "Bash(ls)", "Bash(gh pr:*)", "BashOutput", "KillShell", "Monitor",
          "PowerShell", "REPL", "bash"]
SUBAGENTS = ["Task", "Agent", "Workflow", "Skill", "SlashCommand"]
FILE_WRITERS = ["Edit", "Write", "NotebookEdit", "MultiEdit", "TodoWrite"]
# Neotoma tools a role may list that are not named reads: dropped from what ships.
NOT_READS = ["store", "correct", "delete_entity", "create_relationship", "merge_entities",
             "publish_rendered_page", "submit_issue", "parse_file", "retrieve_file_url",
             "Retrieve_entities", "retrieve_entities_x", "update_schema_incremental"]
# Malformed Neotoma entries: the whole list is refused.
MALFORMED_NEOTOMA = ["*", "", "retrieve_entities,store", "retrieve_entities store", "a(b)"]
WEB_READ_REFUSALS = {
    **{f"shell-{t}": [*WEB_READ, t] for t in SHELLS},
    **{f"subagent-{t}": [*WEB_READ, t] for t in SUBAGENTS},
    **{f"writer-{t}": [*WEB_READ, t] for t in FILE_WRITERS},
    **{f"malformed-{t or 'bare'}": [*WEB_READ, NEO + t] for t in MALFORMED_NEOTOMA},
    "bare-star": [*WEB_READ, "*"],
    "scoped-web": [*WEB_READ, "WebFetch(domain:example.test)"],
    "scoped-read": [*WEB_READ, "Read(docs/*)"],
    "other-server": [*WEB_READ, "mcp__other__lookup"],
    "similar-server": [*WEB_READ, "mcp__mcpsrv_neotoma_x__retrieve_entities"],
    "unknown-name": [*WEB_READ, "Frobnicate"],
    "non-string": [*WEB_READ, None],
    "unhashable": [*WEB_READ, ["Read"]],
    "no-neotoma-tool": ["Read", "WebSearch"],
    "only-writes-left": ["Read", "WebSearch", NEO + "store", NEO + "correct"],
    "web-only": ["WebFetch"],
    "empty": [], "missing": None, "bare-string": "WebSearch", "a-set": {"WebSearch"},
    "a-mapping": {"WebSearch": 1},
}


@pytest.mark.parametrize("tools", WEB_READ_REFUSALS.values(), ids=WEB_READ_REFUSALS.keys())
def test_a_named_role_with_anything_else_in_its_list_is_refused(logins, web_reads_on, tools):
    _assert_no_neotoma_tools(_build(role_tools=tools))


@pytest.mark.parametrize("tools", REFUSED_LISTS.values(), ids=REFUSED_LISTS.keys())
def test_every_earlier_refusal_still_holds_for_a_named_role(logins, web_reads_on, tools):
    _assert_no_neotoma_tools(_build(role_tools=tools))


@pytest.mark.parametrize("tools", ALLOWED_LISTS.values(), ids=ALLOWED_LISTS.keys())
def test_the_earlier_allowed_lists_are_unchanged_for_a_named_role(logins, web_reads_on, tools):
    on = _build(role_tools=tools)
    assert on.neotoma_tool_allowlist is None
    assert "--allowed-tools" not in on.argv
    assert {"WebFetch", "WebSearch"} <= set(_value(on.argv, "--disallowed-tools").split(","))
    assert on.secrets["LANIUS_NEOTOMA_TOKEN"] == OWN_TOKEN


def _assert_ships_no_write(job, builtins: list[str], reads: tuple[str, ...]):
    allowed = _value(job.argv, "--allowed-tools").split(",")
    shipped_neotoma = tuple(t.removeprefix(NEO) for t in allowed if t.startswith(NEO))
    assert shipped_neotoma == reads
    assert set(reads) <= fly_runner.CLOUD_NEOTOMA_READ_TOOLS
    assert job.neotoma_tool_allowlist == reads
    spec = json.loads(_files(job)["/run/job/job.json"])
    assert tuple(spec["neotoma_tool_allowlist"]) == reads
    for name in NOT_READS:
        assert NEO + name not in job.argv and name not in job.neotoma_tool_allowlist
        assert NEO + name not in _value(job.argv, "--allowed-tools").split(",")
    # What the role needs to browse and read is still in the shipped command.
    assert _value(job.argv, "--tools").split(",") == builtins


@pytest.mark.parametrize("name", NOT_READS)
def test_a_write_in_the_list_is_stripped_and_never_reaches_argv_or_allowlist(
        logins, web_reads_on, name):  # fmt: skip
    job = _build(role_tools=[*WEB_READ, NEO + name])
    _assert_ships_no_write(job, ["Read", "WebSearch", "WebFetch"], READ_NAMES)
    same = _build(role_tools=WEB_READ)
    assert _value(job.argv, "--allowed-tools") == _value(same.argv, "--allowed-tools")


def test_every_named_neotoma_read_is_a_read_and_none_is_a_write():
    names = fly_runner.CLOUD_NEOTOMA_READ_TOOLS
    assert names and all(re.fullmatch(r"[a-z_]+", n) for n in names)
    for tool in sorted(names):
        assert fly_runner.cloud_web_neotoma_read_names(
            "claude", ["WebSearch", NEO + tool]) == (tool,)
    verbs = ("store", "correct", "delete", "create", "merge", "split", "update", "register",
             "publish", "submit", "sync", "subscribe", "restore", "patch", "add_", "remove",
             "resolve", "manage", "parse", "unsubscribe", "file_url")  # fmt: skip
    assert not [n for n in names if any(v in n for v in verbs)]


# The tool lists of the roles with web access and no shell, as built here from
# their definitions (synthetic; no live read). Each also lists writes.
_READS = [NEO + n for n in ("retrieve_entities", "retrieve_entity_by_identifier",
                            "retrieve_entity_snapshot", "retrieve_related_entities",
                            "list_entity_types")]  # fmt: skip
_WRITES = [NEO + "store", NEO + "correct"]
WEB_NO_SHELL = {
    "waxwing": ["Read", "Grep", "Glob", "WebSearch", "WebFetch", *_READS, *_WRITES],
    "pavo": ["Read", "Grep", "Glob", "LS", "WebSearch", "WebFetch", *_WRITES, *_READS],
    "gorilla": ["WebSearch", "WebFetch", "Read", *_READS, *_WRITES],
    "buteo": ["Read", "Grep", "Glob", "WebFetch", "WebSearch", *_READS, *_WRITES],
    "corvus": ["Read", "WebSearch", "WebFetch", *_READS[:2], *_WRITES],
    "manucode": ["Read", "Grep", "WebSearch", "WebFetch", *_READS, *_WRITES],
    "accipiter": ["Read", "Grep", "Glob", "LS", "WebSearch", "WebFetch", *_READS, *_WRITES],
}
# Roles with a shell or a wildcard stay refused even when named.
SHELL_OR_WILDCARD = {
    "aquila": ["*"],
    "ateles": ["*"],
    "cotinga": ["Read", "Bash", "WebSearch", *_READS, *_WRITES],
    "lanius": ["Read", "Grep", "Bash(git status:*)", "Bash(gh pr view:*)", "WebFetch",
               *_READS, *_WRITES],
    "robin": ["Read", "Bash", "WebSearch", "WebFetch", *_READS],
    "vanellus": ["Read", "Edit", "Write", "Bash(npm test:*)", "WebSearch", *_READS, *_WRITES],
    "cicada": ["Read", "Edit", "Write", "Bash", "Task", "WebFetch", *_READS, *_WRITES],
    "phoenicurus": ["Read", "Grep", "Bash(pytest:*)", "Bash(git diff:*)", "WebSearch", *_READS],
    "falco": ["Read", "Grep", "Glob", "Bash(git log:*)", "Bash(git diff:*)", *_READS, *_WRITES],
}


@pytest.mark.parametrize("role", WEB_NO_SHELL)
def test_each_web_role_without_a_shell_qualifies_when_named_and_ships_no_write(
        logins, monkeypatch, role):  # fmt: skip
    monkeypatch.setenv(SWITCH, role)
    tools = WEB_NO_SHELL[role]
    job = _build_as(logins, role, tools)
    reads = tuple(dict.fromkeys(
        t.removeprefix(NEO) for t in tools if t in _READS))
    assert job.neotoma_mcp == "proxy"
    builtins = [t for t in tools if t in ("Read", "Grep", "Glob", "LS", "WebSearch", "WebFetch")]
    _assert_ships_no_write(job, builtins, reads)
    # A lens review role still has what it needs to read and browse, and the
    # command still carries its confinement.
    shipped = set(_value(job.argv, "--tools").split(","))
    assert {"Read", "WebSearch", "WebFetch"} <= shipped
    assert shipped <= {"Read", "Grep", "Glob", "LS", "WebSearch", "WebFetch"}
    assert MUST_BE_UNREADABLE <= set(_value(job.argv, "--disallowed-tools").split(","))


@pytest.mark.parametrize("role", WEB_NO_SHELL)
def test_each_web_role_without_a_shell_is_unchanged_when_not_named(logins, monkeypatch, role):
    monkeypatch.setenv(SWITCH, "someone-else")
    _assert_no_neotoma_tools(_build_as(logins, role, WEB_NO_SHELL[role]))


@pytest.mark.parametrize("role", SHELL_OR_WILDCARD)
def test_a_role_with_a_shell_or_wildcard_is_refused_even_when_named(logins, monkeypatch, role):
    monkeypatch.setenv(SWITCH, ",".join([*SHELL_OR_WILDCARD, *WEB_NO_SHELL]))
    job = _build_as(logins, role, SHELL_OR_WILDCARD[role])
    assert fly_runner.cloud_web_neotoma_shipped_tools("claude", SHELL_OR_WILDCARD[role]) == ()
    assert job.neotoma_mcp == "" and job.neotoma_tool_allowlist is None
    assert not any(fly_runner.MCP_CONFIG_PLACEHOLDER in a for a in job.argv)
    assert not any(NEO in a for a in job.argv)


@pytest.mark.parametrize("provider", ["codex", "cursor"])
def test_a_provider_with_a_shell_gets_nothing_from_the_switch(logins, web_reads_on, cursor_on,
                                                              provider):  # fmt: skip
    job = _build(provider, role_tools=WEB_READ)
    assert job.neotoma_mcp == ""
    assert not any(NEO in a for a in job.argv)
    assert "mcp_servers.mcpsrv_neotoma" not in " ".join(job.argv)


def test_the_class_needs_the_roles_identity_file(logins, web_reads_on, monkeypatch):
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    with pytest.raises(fly_runner.FlyConfigInvalid, match="no AAuth key"):
        _build(role_tools=WEB_READ)


def test_a_role_not_granted_neotoma_tools_gets_none_from_the_switch(logins, web_reads_on):
    _assert_no_neotoma_tools(_build(role_tools=WEB_READ, neotoma_tools_granted=False))


def test_a_gate_owning_run_gets_none_from_the_switch(logins, web_reads_on):
    job = _build(role_tools=WEB_READ, owns_pending_gate=True, github_read_only=True)
    assert job.neotoma_mcp == "" and job.neotoma_tool_allowlist is None
    assert not any(fly_runner.MCP_CONFIG_PLACEHOLDER in a for a in job.argv)


def test_the_runner_hands_the_proxy_only_the_roles_reads(logins, web_reads_on, tmp_path,
                                                        monkeypatch):  # fmt: skip
    seen = _run_on_runner(_build(role_tools=[*WEB_READ, NEO + "store"]), tmp_path, monkeypatch)
    assert seen["proxy_starts"] == 1
    assert seen["proxy_allowlist"] == READ_NAMES
    assert OWN_TOKEN not in seen["visible"]
    _assert_signed_record_and_key_kept_back(seen)


def test_the_runner_starts_the_proxy_with_that_list_and_no_wildcard(logins, web_reads_on,
                                                                    monkeypatch):  # fmt: skip
    job = _build(role_tools=[*WEB_READ, NEO + "store", NEO + "correct"])
    run_job = _load_run_job()
    spec = json.loads(_files(job)["/run/job/job.json"])
    assert spec["neotoma_tool_allowlist"] == list(READ_NAMES)
    made: dict = {}

    class Proxy:
        def __init__(self, base, sign, **kw):
            made.update(kw)

        def start(self):
            return 4999

    class Module:
        NeotomaSigningProxy = Proxy

        @staticmethod
        def health_check(base, sign):
            return None

    monkeypatch.setattr(run_job, "_neotoma_proxy", lambda: Module)
    monkeypatch.setattr(run_job, "_role_signer", lambda j: object())
    monkeypatch.setattr(run_job, "_parent_euid", lambda: 5)
    loaded = dataclasses.replace(
        job, neotoma_tool_allowlist=tuple(spec["neotoma_tool_allowlist"]))
    _, port, problem = run_job.start_neotoma_proxy(loaded, (1000, 1000))
    assert (port, problem) == (4999, "")
    assert made["allowed_tools"] == READ_NAMES
    assert made["allow_all_tools"] is False
