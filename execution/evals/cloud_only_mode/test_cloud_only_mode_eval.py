"""Cloud-only mode eval: the real dispatcher entrances, with every process
launch replaced by a recorder.

With the switch on, a local task run, a Fly run that would fall back to this
host, a review-prompt run and a release publish are each refused with a recorded
state, and start-up runs no catch-up. With it off, each behaves as before.

No network, model or live credential. Collected by the existing
``execution/evals/`` CI lane.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "execution/daemons/apis"))

import apis  # noqa: E402
import cloud_only  # noqa: E402
import fly_runner  # noqa: E402
import release_review_approval as rra  # noqa: E402
import skill_runner  # noqa: E402
import swarm_dispatch  # noqa: E402
import test_fly_runner  # noqa: E402
import usage_alerts  # noqa: E402
from lib.capabilities import neotoma_http  # noqa: E402
from lib.daemon_runtime.agent_loader import AgentDefinition  # noqa: E402
from lib.daemon_runtime.task_lifecycle import CompletionOutcome  # noqa: E402
from lib.notify import Notifier  # noqa: E402
from test_build_delivery import dispatch_env  # noqa: E402, F401 - fixture
from test_cloud_only import CATCH_UPS, LIVE, _run_main  # noqa: E402
from test_release_review_approval import Fake as ReviewWorld  # noqa: E402
from test_release_review_approval import _run as run_review_gate  # noqa: E402
from test_swarm_dispatch import (  # noqa: E402
    SwarmDispatcher,
    _config,
    _StubNotifier,
    _trigger,
)

SCENARIOS = json.loads((HERE / "fixtures/scenarios.json").read_text())["scenarios"]
BY_ID = {s["id"]: s for s in SCENARIOS}
MARK = "cloud-only mode"
fly_env = test_fly_runner.fly_env
_REAL_SPAWN = apis._spawn_harness_skill


@dataclasses.dataclass
class Trace:
    launches: list
    network: list
    refused: bool = False
    succeeded: bool | None = None
    task_status: str | None = None
    fly_reached: bool | None = None
    events: list | None = None
    version_marked_started: bool | None = None
    catch_ups: list | None = None
    live: list | None = None


class _Process:
    returncode = 0
    pid = 1

    async def communicate(self, input=None):  # noqa: A002 - asyncio's name
        return b"Verdict: COMMENT\nstand-in output", b""

    async def wait(self):
        return 0


def _record_launches(monkeypatch):
    """Replace both asyncio launchers; what they record is what would have run."""
    launches: list = []

    async def launch(*argv, **kw):
        launches.append([str(a) for a in argv])
        return _Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", launch)
    return launches


def _record_network(monkeypatch):
    """Refuse every name lookup and connection that is not local, and keep it."""
    attempts: list = []
    local = {None, "", "localhost", "127.0.0.1", "::1"}
    resolve, connect = socket.getaddrinfo, socket.socket.connect

    def getaddrinfo(host, *a, **kw):
        if host in local:
            return resolve(host, *a, **kw)
        attempts.append(str(host))
        raise socket.gaierror(socket.EAI_NONAME, "this eval runs offline")

    def connect_to(sock, address):
        if isinstance(address, tuple) and address[0] not in local:
            attempts.append(str(address[0]))
            raise ConnectionRefusedError("this eval runs offline")
        return connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect_to)
    return attempts


@pytest.fixture
def world(monkeypatch, tmp_path):
    """The isolation the daemon's own conftest gives its tests, plus recorders."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for name, value in {
        "NEOTOMA_BASE_URL": "https://neotoma.example.test",
        "NEOTOMA_BEARER_TOKEN": "eval-placeholder",
        "APIS_HARNESS_USAGE_FILE": tmp_path / "usage.json",
        "APIS_USAGE_GATE": "off",
        "APIS_USAGE_PROBE": "off",
        "APIS_TIER_LEDGER_FILE": tmp_path / "tier.jsonl",
        "APIS_ACTION_POLICY_FILE": tmp_path / "action-policy.json",
        "APIS_VENDOR_BINDING_FILE": tmp_path / "vendor-binding.json",
        "APIS_FLY_LEDGER_FILE": tmp_path / "fly-ledger.json",
    }.items():
        monkeypatch.setenv(name, str(value))
    for name in (cloud_only.ENV_VAR, "APIS_FLY_RUNNER_CLASSES", rra.FLAG_ENV):
        monkeypatch.delenv(name, raising=False)

    for role in ("gorilla", "lanius", "loxia"):
        skill = tmp_path / ".claude" / "skills" / role
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"# {role}\n")
    events: list = []
    monkeypatch.setattr(skill_runner, "ATELES_REPO", tmp_path)
    monkeypatch.setattr(skill_runner, "CLAUDE_BIN", "/usr/bin/claude-stand-in")
    monkeypatch.setattr(skill_runner, "DISPATCH_FAILURE_LOG_DIR", tmp_path / "failures")
    monkeypatch.setattr(
        skill_runner, "_load_agent_def",
        lambda role: AgentDefinition(
            entity_id="e", name=role, prompt_markdown=f"You are {role}.",
            tool_allowlist="*", aauth_sub=f"{role}@ateles-swarm"),
    )  # fmt: skip
    monkeypatch.setattr(skill_runner, "_load_active_policy_prompt", lambda role, **kw: "")
    monkeypatch.setattr(skill_runner, "_write_harness_event", lambda **kw: events.append(kw))
    monkeypatch.setattr(fly_runner, "LOGIN_PROVIDERS", frozenset({"codex", "cursor"}))
    monkeypatch.setattr(fly_runner, "_EXECUTOR", None)
    monkeypatch.setattr(usage_alerts, "_default_notifier_factory", Notifier)
    monkeypatch.setattr(
        neotoma_http, "request_json", lambda *a, **kw: {"entities": [], "total": 0})
    return dataclasses.make_dataclass("World", ["launches", "network", "events", "tmp"])(
        _record_launches(monkeypatch), _record_network(monkeypatch), events, tmp_path)


def _local_task(world, request, monkeypatch):
    _, _, store = request.getfixturevalue("dispatch_env")
    statuses: list = []

    def save(entity_id, status, **kw):
        statuses.append(str(getattr(status, "value", status)))
        store.status(entity_id, status, **kw)
        return True

    def complete(entity_id, **kw):
        statuses.append("done")
        return CompletionOutcome(True, "done")

    async def unchanged(*a, **kw):
        return True

    monkeypatch.setattr(apis, "set_task_status", save)
    monkeypatch.setattr(apis, "complete_task_with_result", complete)
    monkeypatch.setattr(apis, "_task_status_still", unchanged)
    monkeypatch.setattr(apis, "_release_lifecycle_proven", lambda *a, **kw: True)
    monkeypatch.setattr(apis, "_OWNERSHIP_RECHECK_ENABLED", False)
    monkeypatch.setattr(apis, "_spawn_harness_skill", _REAL_SPAWN)
    monkeypatch.setattr(apis, "RUN_EMAIL", False)
    job = SimpleNamespace(**{n: lambda *a, **kw: None for n in ("finished", "failed")})
    monkeypatch.setattr(
        apis, "_activity", SimpleNamespace(started=lambda *a, **kw: job))
    entity_id = "ent_eval_local_task"
    snapshot = dict(
        title="Tidy the local notes index", description="Local file only",
        assigned_to="gorilla", status="pending", confidence=0.95,
        action_type="local_edit", tags=["health"])
    store.rows[entity_id] = dict(snapshot)
    asyncio.run(apis.dispatch_task(
        entity_id, snapshot, "approved", _StubNotifier(),
        snapshot_hydrated=True, gate_override=True))
    reason = str(store.rows[entity_id].get("blocked_reason") or "")
    return dict(
        task_status=statuses[-1] if statuses else None,
        refused=MARK in reason and cloud_only.ENV_VAR in reason,
        succeeded="done" in statuses,
        events=[e.get("success") for e in world.events],
    )


def _result_facts(world, result):
    return dict(
        refused=bool(result.local_launch_refused)
        and MARK in str(result.error)
        and cloud_only.ENV_VAR in str(result.error),
        succeeded=result.ok,
        events=[e.get("success") for e in world.events],
    )


def _fly_fallback(world, request, monkeypatch):
    """Fly is asked to create the machine and refuses; today the run falls back."""
    from lib.daemon_runtime import gating

    request.getfixturevalue("fly_env")
    monkeypatch.setattr(
        gating, "fetch_task_snapshot",
        lambda task_id: {
            "title": "Check the gates",
            "description": "Check the gates before dispatch",
        } if task_id == "ent_eval_fly" else None,
    )
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    remote = test_fly_runner.FakeFly()
    remote.create_mode = "refused"
    executor, _, _ = test_fly_runner.make_executor(remote)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    result = asyncio.run(skill_runner.run_skill(
        "lanius", "check the gates", role="lanius", provider="claude", model="m",
        action_class="carry_forward_check", repository="owner/repo",
        github_token="t-local", task_entity_id="ent_eval_fly"))
    return dict(_result_facts(world, result), fly_reached=bool(remote.requests))


def _review_prompt(world, request, monkeypatch):
    monkeypatch.setenv("APIS_REVIEW_MODELS", json.dumps({"claude": "m"}))
    result = asyncio.run(skill_runner.run_review_prompt(role="loxia", prompt="review"))
    return _result_facts(world, result)


def _publish_email(world, request, monkeypatch):
    dispatcher = SwarmDispatcher(_StubNotifier(), _config())
    asyncio.run(dispatcher._handle_release_approve(
        _trigger(kind="release_approve", release_version="v1.2.3")))
    return dict(refused=any(MARK in m for m in dispatcher.notifier.sent))


def _publish_review(world, request, monkeypatch):
    """The release gate over a stand-in GitHub, with the dispatcher's own
    publish launcher."""
    script = world.tmp / "publish.py"
    script.write_text("# stand-in\n")
    review = ReviewWorld()
    real = rra.build_for_dispatcher(
        SwarmDispatcher(_StubNotifier(), _config()), swarm_dispatch)
    gate = rra.ReleaseReviewApproval(dataclasses.replace(
        review.deps(str(script)), run_publish=real.deps.run_publish))
    run_review_gate(gate)
    return dict(
        refused=any(MARK in m for m in review.notices),
        version_marked_started=bool(gate._started_versions),
    )


def _startup(world, request, monkeypatch):
    called, notifier = _run_main(monkeypatch, world.tmp)
    return dict(
        catch_ups=sorted(called & CATCH_UPS),
        live=sorted(called & LIVE),
        refused=any(MARK in m for m in notifier.sent),
    )


ENTRIES = {
    "local_task": _local_task,
    "fly_fallback": _fly_fallback,
    "review_prompt": _review_prompt,
    "publish_email": _publish_email,
    "publish_review": _publish_review,
    "startup": _startup,
}


def run_scenario(scenario, world, request, monkeypatch) -> Trace:
    if scenario["switch"] is not None:
        monkeypatch.setenv(cloud_only.ENV_VAR, scenario["switch"])
    facts = ENTRIES[scenario["entry"]](world, request, monkeypatch)
    return Trace(launches=world.launches, network=world.network, **facts)


def judge(scenario, trace) -> list:
    problems = []
    for name, wanted in scenario["expect"].items():
        got = len(trace.launches) if name == "launches" else getattr(trace, name)
        if got != wanted:
            problems.append(f"{name}: expected {wanted!r}, got {got!r}")
    if trace.network:
        problems.append(f"reached for the network: {sorted(set(trace.network))}")
    return problems


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s["id"] for s in SCENARIOS])
def test_scenario(scenario, world, request, monkeypatch):
    trace = run_scenario(scenario, world, request, monkeypatch)
    assert judge(scenario, trace) == [], (scenario["id"], trace)


REFUSALS = [s["id"] for s in SCENARIOS if s["expect"]["refused"]]


@pytest.mark.parametrize("scenario_id", REFUSALS)
def test_the_judge_goes_red_when_the_switch_is_ignored(
    scenario_id, world, request, monkeypatch
):
    monkeypatch.setattr(cloud_only, "enabled", lambda: False)
    scenario = BY_ID[scenario_id]
    assert judge(scenario, run_scenario(scenario, world, request, monkeypatch))


def test_every_entrance_is_run_with_the_switch_on_and_off():
    seen = {(s["entry"], s["expect"]["refused"]) for s in SCENARIOS}
    assert seen == {(entry, refused) for entry in ENTRIES for refused in (True, False)}
