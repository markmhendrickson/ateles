"""Each daemon's Claude job launches with its own fixed tool list, isolated.

The daemons are exercised through their real launch functions; only the
process start is replaced.
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

DAEMONS = Path(__file__).resolve().parent
REPO_ROOT = DAEMONS.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lib import claude_launch  # noqa: E402
from lib.daemon_runtime import AgentDefinition  # noqa: E402


def neotoma(*names):
    return [f"mcp__mcpsrv_neotoma__{name}" for name in names]


EXTRACTION = neotoma(
    "retrieve_entities", "retrieve_entity_by_identifier", "retrieve_entity_snapshot",
    "retrieve_related_entities", "store", "correct", "create_relationship",
)


def load(relative: str):
    """Import a daemon module.

    A daemon module may do work as it imports. The autouse fixture has already
    moved HOME to a scratch directory; here every subprocess is refused as
    well.
    """
    name = "launch_job_" + relative.replace("/", "_").replace("-", "_").removesuffix(".py")
    spec = importlib.util.spec_from_file_location(name, DAEMONS / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    sys.path.insert(0, str((DAEMONS / relative).parent))

    def refuse(*args, **kwargs):
        raise OSError("no subprocess while importing a daemon in a test")

    try:
        with pytest.MonkeyPatch.context() as patcher:
            patcher.setattr(subprocess, "run", refuse)
            patcher.setattr(subprocess, "Popen", refuse)
            spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module


@pytest.fixture(autouse=True)
def child_environment(monkeypatch, tmp_path_factory):
    # Before anything imports a daemon: its paths must resolve into scratch.
    monkeypatch.setenv("HOME", str(tmp_path_factory.mktemp("home")))
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://neotoma.invalid")
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "test-token")
    monkeypatch.setenv("UNRELATED_SECRET", "x")
    monkeypatch.delenv("ATELES_SWARM_REQUIRE_LABEL", raising=False)
    monkeypatch.setattr("shutil.which", lambda _: "/bin/claude")


def check(cmd, env, allowed, builtins):
    value = lambda flag: cmd[cmd.index(flag) + 1]  # noqa: E731
    assert cmd[0] == "/bin/claude" and "--print" in cmd
    assert "--strict-mcp-config" in cmd
    assert value("--setting-sources") == ""
    assert value("--permission-mode") == "dontAsk"
    assert "--dangerously-skip-permissions" not in cmd
    assert "git_stash_guard.py" in value("--settings")
    assert value("--tools") == builtins
    if allowed:
        assert value("--allowed-tools").split(",") == list(allowed)
    else:
        assert "--allowed-tools" not in cmd
    servers = value("--mcp-config")
    wants = any(rule.startswith("mcp__mcpsrv_neotoma__") for rule in allowed)
    assert ("mcpsrv_neotoma" in servers) is wants
    assert "test-token" not in " ".join(cmd)
    assert "UNRELATED_SECRET" not in env
    assert env.get("NEOTOMA_BEARER_TOKEN") == ("test-token" if wants else None)


def capture_run(monkeypatch, module, stdout="ENTITY_SUMMARY: none"):
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(module.subprocess, "run", run)
    return calls


@pytest.mark.parametrize("daemon", ["piculet/watch.py", "cyphorhinus/watch.py"])
def test_transcript_extraction_gets_records_only(monkeypatch, tmp_path, daemon):
    module = load(daemon)
    calls = capture_run(monkeypatch, module)
    module.run_entity_extraction([tmp_path / "memo.m4a"])
    (cmd, kwargs), = calls
    check(cmd, kwargs["env"], EXTRACTION, "")
    assert "memo.m4a" in kwargs["input"]


def test_morning_digest_gets_no_tool(monkeypatch):
    module = load("morning-brief/morning-brief.py")
    calls = capture_run(monkeypatch, module, stdout="digest")
    assert module.build_ateles_digest([{"title": "t"}]) == "digest"
    (cmd, kwargs), = calls
    check(cmd, kwargs["env"], [], "")
    assert "--disable-slash-commands" in cmd
    assert kwargs["input"].startswith("You are Ateles.")


def test_meeting_deep_prep_gets_search_mail_reading_and_sender_rules(monkeypatch, tmp_path):
    module = load("cotinga/cotinga.py")
    monkeypatch.setattr(module, "LOG_DIR", tmp_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "bot")
    calls = []

    def popen(cmd, **kwargs):
        calls.append((cmd, kwargs, kwargs["stdin"].read().decode()))
        return MagicMock()

    monkeypatch.setattr(module.subprocess, "Popen", popen)
    module.spawn_deep_prep_agent({"summary": "Planning call"}, [], datetime(2030, 1, 2, 9, 0))
    (cmd, kwargs, prompt), = calls
    sender = f"{module.PROJECT_ROOT}/execution/lib/telegram/send.mjs"
    allowed = [
        "WebSearch",
        "Bash(gws gmail users messages list:*)",
        "Bash(gws gmail users messages get:*)",
        "Bash(gws gmail users threads get:*)",
        f"Bash(node {sender}:*)",
        *neotoma(
            "retrieve_entities", "retrieve_entity_by_identifier", "retrieve_entity_snapshot",
            "retrieve_related_entities", "list_recent_changes", "store", "create_relationship",
        ),
    ]
    check(cmd, kwargs["env"], allowed, "WebSearch,Bash")
    assert kwargs["env"]["TELEGRAM_BOT_TOKEN"] == "bot"
    assert "Planning call" in prompt


def _run_meeting_analysis(monkeypatch, tmp_path, pipeline, *, draft_rule):
    module = load("tyto/tyto.py")
    neotoma_repo = tmp_path / "neotoma"
    monkeypatch.setenv("NEOTOMA_REPO_PATH", str(neotoma_repo))
    if pipeline is None:
        monkeypatch.delenv("ATELES_MEETING_PIPELINE", raising=False)
    else:
        monkeypatch.setenv("ATELES_MEETING_PIPELINE", pipeline)
    monkeypatch.setattr(module, "_find_claude_bin", lambda: "/bin/claude")
    calls = capture_run(monkeypatch, module, stdout="done")
    recording = tmp_path / "recordings" / "20300102 0900 remote.m4a"
    module._run_analysis(recording, "ent_transcript", MagicMock())
    (cmd, kwargs), = calls
    recordings = recording.parent.resolve()
    allowed = [
        f"Read(/{recordings}/**)",
        f"Read(/{module._REPO_ROOT.resolve()}/**)",
        f"Read(/{neotoma_repo.resolve()}/**)",
        f"Edit(/{recordings}/**)",
        "Edit(./data/imports/**)",
        "Bash(gws calendar events list:*)",
        *(["Bash(gws gmail users drafts create:*)"] if draft_rule else []),
        *neotoma(
            "retrieve_entities", "retrieve_entity_by_identifier", "retrieve_entity_snapshot",
            "retrieve_related_entities", "identify_entity_by_signals",
            "list_potential_duplicates", "list_entity_types", "describe_entity_type",
            "update_schema_incremental", "store", "correct", "create_relationship",
            "create_relationships",
        ),
    ]
    check(cmd, kwargs["env"], allowed, "Read,Grep,Glob,Write,Bash")
    assert "ent_transcript" in kwargs["input"]


def test_meeting_analysis_gets_scoped_files_calendar_and_no_draft_rule(monkeypatch, tmp_path):
    # The default process-meeting pipeline drafts nothing outbound, so its job
    # gets no Gmail grant at all.
    _run_meeting_analysis(monkeypatch, tmp_path, None, draft_rule=False)


def test_legacy_meeting_analysis_keeps_scoped_draft_rule(monkeypatch, tmp_path):
    # The analyze-meeting fallback still stages recap drafts (no send rule).
    _run_meeting_analysis(monkeypatch, tmp_path, "analyze-meeting", draft_rule=True)


# ── dispatched roles ───────────────────────────────────────────────────────


ROLE_TOOLS = ["Bash", "Read", *neotoma("retrieve_entities", "store")]


def definition(**overrides):
    values = {"entity_id": "ent_role", "name": "cicada", "status": "active",
              "prompt_markdown": "Role", "tool_allowlist": ROLE_TOOLS}
    return AgentDefinition(**(values | overrides))


def dispatch(monkeypatch, daemon, loaded):
    module = load(daemon)
    monkeypatch.setenv("ATELES_REPO_PATH", str(REPO_ROOT))
    monkeypatch.setenv("GH_TOKEN", "gh-value")
    monkeypatch.setattr(module, "CLAUDE_BIN", "/bin/claude")
    monkeypatch.setattr(module, "_label_gate_allows", lambda *a: True)
    monkeypatch.setattr(
        module, "AgentLoader", lambda name: SimpleNamespace(load=lambda: loaded)
    )
    calls = []

    async def spawn(*cmd, **kwargs):
        calls.append((list(cmd), kwargs))

        async def communicate(input=None):
            return b"ok", b""

        return SimpleNamespace(returncode=0, communicate=communicate)

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", spawn)
    notifier = MagicMock()
    asyncio.run(module._spawn_claude_skill("cicada", "ent_work", {"title": "t"}, notifier))
    return calls, notifier


DISPATCHERS = ["formica/formica.py", "neotoma-agent/neotoma_agent.py"]


@pytest.mark.parametrize("daemon", DISPATCHERS)
def test_dispatched_role_gets_its_registered_tools(monkeypatch, daemon):
    calls, _ = dispatch(monkeypatch, daemon, definition())
    (cmd, kwargs), = calls
    check(cmd, kwargs["env"], ROLE_TOOLS, "Bash,Read")
    assert kwargs["env"]["GH_TOKEN"] == "gh-value"


@pytest.mark.parametrize("daemon", DISPATCHERS)
@pytest.mark.parametrize("overrides", [{"status": "retired"}, {"tool_allowlist": []}])
def test_unadmitted_role_is_not_launched(monkeypatch, daemon, overrides):
    calls, notifier = dispatch(monkeypatch, daemon, definition(**overrides))
    assert calls == []
    assert notifier.send.called


@pytest.mark.parametrize("daemon", DISPATCHERS)
def test_dispatch_without_safety_hooks_is_not_launched(monkeypatch, daemon):
    def refuse(*a, **k):
        raise claude_launch.LaunchRefused("safety hooks not wired")

    monkeypatch.setattr(claude_launch, "safety_settings", refuse)
    calls, notifier = dispatch(monkeypatch, daemon, definition())
    assert calls == []
    assert notifier.send.called
