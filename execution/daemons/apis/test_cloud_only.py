"""Cloud-only mode (cloud_only.py).

With the mode on, no model or agent process starts on this host and no start-up
or periodic catch-up runs. With it off nothing changes. Every process, Fly,
GitHub and Neotoma edge is faked.

What these looked like RED: with a guard removed, the matching test here fails
because the fake launcher is reached (or the skipped catch-up is called).
"""

from __future__ import annotations

import ast
import asyncio
import functools
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

import apis
import build_delivery
import cloud_only
import fly_runner
import release_review_approval as rra
import skill_runner
import swarm_dispatch
import test_fly_runner
import test_producer_confidence_on_dispatch as producer_tests
import test_tiering_call_sites
import usage_probe
from issue_spec import DESIGN_BASIS
from test_build_delivery import (
    REPO,
    _local,
    dispatch_env,  # noqa: F401 - fixture, used by name
)
from test_fly_delivery_dispatch import _empty_spec_state, trigger as issue_trigger_123
from test_fly_fix_rounds import empty_audit_file, seed_fly_delivery
from test_release_review_approval import Fake as ReviewWorld
from test_release_review_approval import _run as run_review_gate
from test_swarm_dispatch import (
    SwarmDispatcher,
    _config,
    _FakeSpecStore,
    _install_pipeline_stubs,
    _issue_trigger,
    _pr_dispatcher_with_stubs,
    _push_main_trigger,
    _StubNotifier,
    _trigger,
)
from unroutable_ledger import UnroutableLedger

fly_env, seam = test_fly_runner.fly_env, test_fly_runner.seam
_per_job_claude = test_fly_runner._claude_runs_per_job_unless_its_login_machine_is_tested
scorer_world = producer_tests.world
round_world = test_tiering_call_sites.world

APIS_DIR = Path(__file__).resolve().parent
_REAL_SPAWN = apis._spawn_harness_skill
MARK = "cloud-only mode"


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(cloud_only.ENV_VAR, "1")


@pytest.fixture
def events(monkeypatch):
    """Every harness_event row the runner writes."""
    rows: list[dict] = []
    monkeypatch.setattr(skill_runner, "_write_harness_event", lambda **kw: rows.append(kw))
    return rows


def _no_process(*a, **kw):
    pytest.fail(f"a process was started: {a[:3]}")


def _recording_exec(started: list):
    async def exec_(*argv, **kw):
        started.append(list(argv))

        class P:
            returncode = 0
            pid = 1

            async def communicate(self, input=None):
                return b"done\n", b""

        return P()

    return exec_


# ── The switch ────────────────────────────────────────────────────────────────


def test_unset_is_off(monkeypatch):
    monkeypatch.delenv(cloud_only.ENV_VAR, raising=False)
    assert cloud_only.enabled() is False
    cloud_only.check_spawn("anything")


@pytest.mark.parametrize("value", ["", "0", "false"])
def test_the_off_values(monkeypatch, value):
    monkeypatch.setenv(cloud_only.ENV_VAR, value)
    assert cloud_only.enabled() is False


@pytest.mark.parametrize(
    "value", ["1", "true", "yes", "on", "off", "no", "FALSE", "False", " ", " 0", "00"]
)
def test_every_other_value_is_on(monkeypatch, value):
    monkeypatch.setenv(cloud_only.ENV_VAR, value)
    assert cloud_only.enabled() is True
    with pytest.raises(cloud_only.LocalLaunchRefused, match=MARK):
        cloud_only.check_spawn("the thing")


def _modules():
    return sorted(
        p for p in APIS_DIR.glob("*.py")
        if not p.name.startswith("test_") and p.name != "conftest.py"
    )


def test_only_the_mode_module_names_the_variable():
    readers = [
        p.name
        for p in _modules()
        if any(
            isinstance(n, ast.Constant) and n.value == cloud_only.ENV_VAR
            for n in ast.walk(ast.parse(p.read_text()))
        )
    ]
    assert readers == ["cloud_only.py"]


# ── Every process-launch site is accounted for ────────────────────────────────

_LAUNCHERS = {
    "subprocess": {"run", "Popen", "call", "check_call", "check_output",
                   "getoutput", "getstatusoutput"},
    "asyncio": {"create_subprocess_exec", "create_subprocess_shell"},
    "os": {"system", "popen", "execv", "execve", "execvp", "execvpe", "execl",
           "execle", "execlp", "execlpe", "spawnv", "spawnve", "spawnvp",
           "spawnvpe", "spawnl", "spawnle", "spawnlp", "spawnlpe",
           "posix_spawn", "posix_spawnp", "fork", "forkpty", "startfile"},
    "pty": {"spawn", "fork"},
}
_LOOP_METHODS = {"subprocess_exec", "subprocess_shell"}
_PROCESS_MODULES = {"multiprocessing"}

# Starts a model, agent or release process. Each function must consult the mode.
GUARDED = {
    ("skill_runner.py", "_run_skill_once._run_local", "asyncio.create_subprocess_exec"): 1,
    ("skill_runner.py", "run_review_prompt.attempt", "asyncio.create_subprocess_exec"): 1,
    ("swarm_dispatch.py", "SwarmDispatcher._handle_push_main",
     "asyncio.create_subprocess_exec"): 1,
    ("swarm_dispatch.py", "SwarmDispatcher._handle_release_approve",
     "asyncio.create_subprocess_exec"): 1,
    ("release_review_approval.py", "build_for_dispatcher.run_publish",
     "asyncio.create_subprocess_exec"): 1,
    ("usage_probe.py", "read_codex_rate_limits", "subprocess.Popen"): 1,
    ("usage_probe.py", "probe_claude", "subprocess.run"): 1,
    ("usage_probe.py", "refresh_usage_if_stale", "subprocess.run"): 1,
}
# Hands its launcher to a function that consults the mode itself.
PASSED_ON = {
    ("usage_probe.py", "probe_provider", "subprocess.run"): 1,
}
# Starts no model and no agent.
NOT_A_MODEL = {
    ("apis.py", "resolve_artifact_ref", "subprocess.run"): (1, "gh read"),
    ("apis.py", "_gh_pr_labels", "subprocess.run"): (1, "gh read"),
    ("build_delivery.py", "_git", "asyncio.create_subprocess_exec"): (1, "git"),
    ("swarm_dispatch.py", "_git", "asyncio.create_subprocess_exec"): (1, "git"),
    ("release_review_approval.py", "_panel_gate_real", "asyncio.create_subprocess_exec"):
        (1, "the panel-gate script, a read-only check of posted reviews"),
    ("skill_runner.py", "cursor_project_mcp_files", "subprocess.run"): (1, "git"),
    ("skill_runner.py", "_git_roots_for_sandbox", "subprocess.run"): (1, "git"),
    ("fly_runner.py", "process_start_token", "subprocess.run"): (1, "ps"),
    ("local_provider.py", "_git_porcelain_prunable_count", "subprocess.run"): (1, "git"),
    ("mechanical_first.py", "_git", "subprocess.run"): (1, "git"),
    ("mechanical_first.py", "run_generators", "subprocess.run"):
        (1, "repository document generators"),
}


def _launch_sites(source: str, name: str) -> dict:
    tree = ast.parse(source)
    aliases: dict[str, str] = {}
    found: dict[tuple, int] = {}

    def add(scope, what):
        key = (name, ".".join(scope), what)
        found[key] = found.get(key, 0) + 1

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _LAUNCHERS:
                    aliases[alias.asname or alias.name] = alias.name
                if alias.name.split(".")[0] in _PROCESS_MODULES:
                    add([], f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if (alias.name in _LAUNCHERS.get(node.module, ())
                        or node.module.split(".")[0] in _PROCESS_MODULES
                        or alias.name == "ProcessPoolExecutor"):
                    add([], f"from {node.module} import {alias.name}")

    def visit(node, scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = [*scope, node.name]
        if isinstance(node, ast.Attribute):
            base = node.value.id if isinstance(node.value, ast.Name) else ""
            module = aliases.get(base)
            if module and node.attr in _LAUNCHERS[module]:
                add(scope, f"{module}.{node.attr}")
            elif node.attr in _LOOP_METHODS or node.attr == "ProcessPoolExecutor":
                add(scope, f"<object>.{node.attr}")
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, [])
    return found


def test_every_process_launch_site_is_guarded_or_listed_as_not_a_model():
    found: dict = {}
    for path in _modules():
        found.update(_launch_sites(path.read_text(), path.name))
    expected = {**GUARDED, **PASSED_ON, **{k: v[0] for k, v in NOT_A_MODEL.items()}}
    assert found == expected, (
        "a process-launch site was added, moved or removed. A model, agent or "
        "release launch must consult cloud_only and be listed in GUARDED; "
        "anything else goes in NOT_A_MODEL with what it runs."
    )


def _function_source(path: Path, dotted: str) -> str:
    source = path.read_text()
    node = ast.parse(source)
    for part in dotted.split("."):
        node = next(
            n for n in ast.walk(node)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and n.name == part and n is not node
        )
    return ast.get_source_segment(source, node)


@pytest.mark.parametrize("site", sorted(GUARDED), ids=lambda s: f"{s[0]}:{s[1]}")
def test_each_guarded_function_consults_the_mode(site):
    body = _function_source(APIS_DIR / site[0], site[1])
    assert "cloud_only.check_spawn(" in body or "cloud_only.enabled()" in body


def test_the_scan_sees_a_new_launch_site():
    source = (
        "import subprocess as sp\nimport asyncio\n"
        "async def a(loop):\n    await loop.subprocess_exec(None)\n"
        "def b(run=sp.run):\n    sp.Popen([])\n"
    )
    assert _launch_sites(source, "x.py") == {
        ("x.py", "a", "<object>.subprocess_exec"): 1,
        ("x.py", "b", "subprocess.run"): 1,
        ("x.py", "b", "subprocess.Popen"): 1,
    }


# ── The runner ────────────────────────────────────────────────────────────────


def _run_skill(**kw):
    kw.setdefault("role", "lanius")
    return asyncio.run(skill_runner.run_skill("lanius", "check the gates", **kw))


def _assert_refused(result):
    assert result.ok is False
    assert result.local_launch_refused is True
    assert MARK in result.error and cloud_only.ENV_VAR in result.error
    assert result.cooled_until == "" and result.remote_outcome_unknown is False


@pytest.mark.parametrize("provider", [None, "claude", "codex", "cursor", "claude-local"])
def test_run_skill_starts_no_local_run(seam, events, monkeypatch, on, provider):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_process)
    monkeypatch.setattr(
        skill_runner, "_refresh_usage_snapshot", lambda *a: pytest.fail("usage probe")
    )
    result = _run_skill(provider=provider, task_entity_id="ent_synthetic")
    _assert_refused(result)
    assert [(e["success"], e["task_entity_id"]) for e in events] == [
        ("false", "ent_synthetic")
    ]
    assert MARK in events[0]["output_summary"]


def test_a_refusal_with_no_task_is_notified(seam, events, monkeypatch, on):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_process)
    notifier = _StubNotifier()
    _assert_refused(_run_skill(notifier=notifier))
    assert len(notifier.sent) == 1 and MARK in notifier.sent[0]


def test_run_skill_runs_locally_with_the_mode_off(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _run_skill(provider="claude")
    assert result.ok and not result.local_launch_refused
    assert len(spawned) == 1


def test_the_spawn_itself_refuses(fly_env, seam, monkeypatch, on):
    """The guard at the spawn holds even for a caller that skips run_skill."""
    spawned, fake_exec = seam
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = test_fly_runner._once(action_class=None)
    _assert_refused(result)
    assert spawned == []


@pytest.mark.parametrize("mode", ["ineligible", "launch_failure"])
@pytest.mark.parametrize("value", ["0", "1"])
def test_the_fallback_from_fly_to_a_local_run(
    fly_env, seam, monkeypatch, mode, value
):
    spawned, fake_exec = seam
    monkeypatch.setenv(cloud_only.ENV_VAR, value)
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    if mode == "ineligible":
        monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    else:
        fake = test_fly_runner.FakeFly()
        fake.create_mode = "refused"
        executor, _, _ = test_fly_runner.make_executor(fake)
        monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = test_fly_runner._once(
            action_class="carry_forward_check", model="m", repository="owner/repo",
            github_token="t-local",
        )
    if value == "0":
        assert result.ok and len(spawned) == 1
        return
    _assert_refused(result)
    assert result.error.startswith("fly runner refused: ")
    assert result.fly_never_local and result.fly_nothing_launched
    assert spawned == []
    assert fly_runner.get_executor().ledger.snapshot().get("local_fallbacks", 0) == 0


def test_a_fly_run_is_unchanged_by_the_mode(fly_env, seam, monkeypatch, on):
    spawned, fake_exec = seam
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    reached = []

    class Executor:
        async def run(self, job):
            reached.append(job)
            raise fly_runner.FlyIneligible("synthetic stop after reaching Fly")

    monkeypatch.setattr(fly_runner, "get_executor", lambda: Executor())
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_process)
    result = test_fly_runner._once(
        action_class="carry_forward_check", model="m", repository="owner/repo",
        github_token="t-local",
    )
    assert len(reached) == 1, "the job never reached the Fly executor"
    assert result.local_launch_refused and spawned == []


def test_review_prompt_runs_are_refused(monkeypatch, events, on):
    monkeypatch.setenv("APIS_REVIEW_MODELS", json.dumps({"claude": "m"}))
    monkeypatch.setattr(skill_runner, "CLAUDE_BIN", "/usr/bin/claude-test")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_process)
    result = asyncio.run(skill_runner.run_review_prompt(role="loxia", prompt="review"))
    _assert_refused(result)


def test_the_refusal_text_is_not_read_as_a_provider_failure():
    text = cloud_only.refusal_reason("The local claude run of cicada")
    assert not swarm_dispatch.detect_session_limit("", "", text)
    assert not swarm_dispatch.detect_auth_failure(text, text)


@pytest.mark.parametrize("value", ["0", "1"])
def test_an_ineligible_delivery_takes_the_local_path_only_with_the_mode_off(
    fly_env, seam, monkeypatch, tmp_path, value
):
    spawned, fake_exec = seam
    monkeypatch.setenv(cloud_only.ENV_VAR, value)
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")  # ineligible for Fly
    monkeypatch.setenv(
        build_delivery.FLY_DELIVERY_REGISTRY_ENV, str(tmp_path / "ledger.json"))
    plan = build_delivery.FlyDeliveryPlan(
        "owner/repo", "lanius/delivery-1", "main", "owner/repo#5", 5)

    async def launch():
        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            return await skill_runner._run_skill_once(
                "lanius", "build it", provider="claude", role="lanius",
                action_class="open_or_merge_pr", repository="owner/repo",
                runner="fly", fly_delivery=plan.spec())

    result = asyncio.run(build_delivery.run_fly_delivery(
        plan, launch, lambda reason: pytest.fail(reason)))
    assert spawned == []
    assert build_delivery.fly_delivery_blocker(plan.key) == ""  # receipt released
    if value == "0":
        assert result is None  # the builder goes on to its local path
    else:
        _assert_refused(result)
        assert result.fly_never_local


def test_the_refusal_survives_a_later_fly_refusal_of_the_same_dispatch(on):
    async def attempt(selected, **kw):
        first = selected == "claude"
        return skill_runner.SkillResult(
            "lanius", False, None, "", "", error="fly runner refused: synthetic",
            provider=selected, fly_nothing_launched=True,
            fly_provider_ineligible=first, fly_never_local=first,
            local_launch_refused=first)

    result = asyncio.run(skill_runner._run_provider_attempts(
        "lanius", attempt, binaries={"claude": "/x/claude", "codex": "/x/codex"},
        fly_bound=frozenset({"claude", "codex"})))
    assert result.attempted_providers == ("claude", "codex")
    assert result.local_launch_refused


def test_the_review_prompt_spawn_itself_refuses(monkeypatch, events):
    """Only the first read of the switch says off, so the check at the top of
    run_review_prompt passes and the one at the spawn has to hold."""
    answers = iter([False])
    monkeypatch.setattr(cloud_only, "enabled", lambda: next(answers, True))
    monkeypatch.setenv("APIS_REVIEW_MODELS", json.dumps({"claude": "m"}))
    monkeypatch.setattr(skill_runner, "CLAUDE_BIN", "/usr/bin/claude-test")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_process)
    result = asyncio.run(skill_runner.run_review_prompt(role="loxia", prompt="review"))
    _assert_refused(result)


def test_a_refused_attempt_is_never_read_as_capacity(monkeypatch, on):
    cooled: list = []
    seen: list = []
    monkeypatch.setattr(skill_runner, "cool_down", lambda *a, **kw: cooled.append(a))

    async def attempt(selected, **kw):
        seen.append(selected)
        return skill_runner.SkillResult(
            "lanius", False, None, "", "", provider=selected,
            error="You've hit your session limit · resets 3pm",
            local_launch_refused=True)

    result = asyncio.run(skill_runner._run_provider_attempts(
        "lanius", attempt, binaries={"claude": "/x/claude", "codex": "/x/codex"},
        retry_safe=True))
    assert result.local_launch_refused
    assert len(seen) == 1 and cooled == []


def test_a_fly_bound_run_is_not_tried_on_a_local_model_first(
    fly_env, seam, monkeypatch, on
):
    seen: dict = {}

    async def attempts(skill, attempt, **kw):
        seen.update(kw)
        return skill_runner.SkillResult(skill, True, 0, "", "")

    monkeypatch.setattr(skill_runner, "_run_provider_attempts", attempts)
    monkeypatch.setattr(skill_runner.local_provider, "is_eligible", lambda *a: True)
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    _run_skill(action_class="carry_forward_check", work_class="ci_log_triage", model="m")
    assert seen["local_first"] is False


# ── Usage probes ──────────────────────────────────────────────────────────────


def test_usage_probes_start_nothing(monkeypatch, on):
    codex_windows = functools.partial(
        usage_probe.read_codex_rate_limits, spawn=_no_process
    )
    results = [
        codex_windows("/x/codex", env={}),
        usage_probe.probe_claude("/x/claude", env={}, run=_no_process),
        usage_probe.probe_provider(
            "codex", "/x/codex", env={}, run=_no_process,
            codex_rate_limits=codex_windows,
        ),
        usage_probe.probe_provider("cursor", "/x/cursor", env={}, run=_no_process),
    ]
    for result in results:
        assert result.ok is False and result.status == "unknown"
        assert MARK in result.detail


def test_the_usage_refresh_does_nothing(monkeypatch, tmp_path, on):
    monkeypatch.setenv("APIS_USAGE_PROBE", "on")
    snapshot = tmp_path / "usage.json"
    monkeypatch.setenv("APIS_HARNESS_USAGE_FILE", str(snapshot))
    assert usage_probe.refresh_usage_if_stale(
        {"claude": "/x/claude", "codex": "/x/codex"}, env={}, force=True, run=_no_process
    ) == {}
    assert not snapshot.exists()


# ── The confidence scorer and the gate ────────────────────────────────────────


def test_a_scorer_that_cannot_run_holds_the_task(scorer_world, events, monkeypatch, on):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_process)
    producer_tests._dispatch(producer_tests._task())
    producer_tests._assert_checkpointed_as_unscored(scorer_world)


# ── Release preparation and publish ───────────────────────────────────────────


def test_a_push_to_main_prepares_no_release_or_notice(monkeypatch, on, caplog):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_process)
    monkeypatch.setattr(swarm_dispatch.os.path, "exists", lambda p: True)
    d = SwarmDispatcher(_StubNotifier(), _config())
    with caplog.at_level(logging.WARNING):
        asyncio.run(d._handle_push_main(_push_main_trigger()))
    assert d.notifier.sent == []
    assert any(
        record.levelno == logging.WARNING and "cloud" in record.message
        and "neotoma /release" in record.message
        for record in caplog.records
    )


def test_an_email_approval_publishes_nothing(monkeypatch, on):
    monkeypatch.delenv(rra.FLAG_ENV, raising=False)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_process)
    d = SwarmDispatcher(_StubNotifier(), _config())
    asyncio.run(d._handle_release_approve(
        _trigger(kind="release_approve", release_version="v1.2.3")))
    assert any(MARK in m for m in d.notifier.sent)


@pytest.mark.parametrize("value, publishes", [("0", 1), ("1", 0)])
def test_a_review_approval_publishes_only_with_the_mode_off(
    monkeypatch, tmp_path, value, publishes
):
    monkeypatch.setenv(cloud_only.ENV_VAR, value)
    script = tmp_path / "publish.py"
    script.write_text("# fake\n")
    world = ReviewWorld()
    gate = rra.ReleaseReviewApproval(world.deps(str(script)))
    run_review_gate(gate)
    assert len(world.publishes) == publishes
    if not publishes:
        assert world.notices and MARK in world.notices[-1]
        assert world.alerts == []
        assert gate._started_versions == set()


def test_the_publish_launcher_itself_refuses(monkeypatch, on):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_process)
    gate = rra.build_for_dispatcher(
        SwarmDispatcher(_StubNotifier(), _config()), swarm_dispatch)
    with pytest.raises(cloud_only.LocalLaunchRefused):
        asyncio.run(gate.deps.run_publish(["python3", "publish.py"]))


# ── Task dispatch ─────────────────────────────────────────────────────────────


def _held_store(monkeypatch, writes, store):
    def save(eid, state, **kw):
        writes.append((eid, getattr(state, "value", state)))
        store.status(eid, state, **kw)
        if kw.get("result") is not None:
            store.field(eid, "result", kw["result"])
        return True

    monkeypatch.setattr(apis, "set_task_status", save)


@pytest.mark.parametrize("kind", ["ordinary", "build"])
def test_a_refused_task_is_blocked_with_the_reason(
    seam, events, monkeypatch, dispatch_env, on, kind  # noqa: F811
):
    writes, _, store = dispatch_env
    skill_dir = skill_runner.ATELES_REPO / ".claude" / "skills" / "cicada"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# cicada\n")
    _held_store(monkeypatch, writes, store)
    monkeypatch.setattr(apis, "_spawn_harness_skill", _REAL_SPAWN)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_process)

    async def no_worktree(*a, **kw):
        raise AssertionError("a build worktree was prepared")

    monkeypatch.setattr(build_delivery, "prepare_build_worktree", no_worktree)
    eid = "ent_eval_cloud_only"
    snapshot = dict(
        title="Tidy the local notes index", description="Local file only",
        assigned_to="cicada", status="pending", confidence=0.95,
        action_type="local_edit",
    )
    if kind == "build":
        snapshot.update(
            title="Implement the approved spec", description="Open a PR",
            action_type="open_or_merge_pr", repository="owner/repo", issue_number=5)
    store.rows[eid] = dict(snapshot)
    notifier = _StubNotifier()
    asyncio.run(apis.dispatch_task(eid, snapshot, "approved", notifier, gate_override=True))
    row = store.rows[eid]
    assert row["status"] == "blocked", row  # "failed" is what the watchdog retries
    assert MARK in row["blocked_reason"] and MARK in row["result"]
    assert (eid, "failed") not in writes and (eid, "completed") not in writes
    assert any(MARK in m for m in notifier.sent)


def test_repositoryless_delivery_is_blocked_before_local_launch(
    monkeypatch, dispatch_env, on  # noqa: F811
):
    writes, _, store = dispatch_env
    _held_store(monkeypatch, writes, store)
    monkeypatch.setattr(apis, "_spawn_harness_skill", _REAL_SPAWN)
    failed_messages = []
    job = SimpleNamespace(failed=failed_messages.append)
    monkeypatch.setattr(apis, "_activity", SimpleNamespace(started=lambda *_a, **_kw: job))

    async def no_local_run(*args, **kwargs):
        pytest.fail("a repositoryless delivery reached the local runner")

    monkeypatch.setattr(apis, "run_skill", no_local_run)
    eid = "ent_eval_missing_repository"
    snapshot = dict(
        title="Implement the approved spec", description="Open a PR",
        assigned_to="cicada", status="pending", confidence=0.95,
        action_type="open_or_merge_pr",
    )
    store.rows[eid] = dict(snapshot)
    notifier = _StubNotifier()

    asyncio.run(apis.dispatch_task(eid, snapshot, "approved", notifier, gate_override=True))

    row = store.rows[eid]
    reason = "names no repository: set the repository field (owner/name) and release it again"
    assert row["status"] == "blocked"
    assert row["blocked_reason"] == reason
    assert row["result"] == reason
    assert any(reason in message for message in notifier.sent)
    assert len(failed_messages) == 1
    assert "names no repository" in failed_messages[0]
    assert (eid, "failed") not in writes and (eid, "completed") not in writes


@pytest.mark.parametrize("value, scheduled", [("0", 1), ("1", 0)])
def test_a_build_release_schedules_recovery_only_with_the_mode_off(
    monkeypatch, value, scheduled
):
    monkeypatch.setenv(cloud_only.ENV_VAR, value)
    spawned: list = []

    def spawn(coro, name):
        coro.close()
        spawned.append(name)

    monkeypatch.setattr(apis, "_recovery_notifier", _StubNotifier())
    monkeypatch.setattr(apis, "_spawn_background", spawn)

    async def release():
        apis.schedule_deferred_recovery()

    asyncio.run(release())
    assert len(spawned) == scheduled


def test_a_deferred_task_is_not_promised_a_redispatch(
    dispatch_env, monkeypatch, on  # noqa: F811
):
    _, spawns, store = dispatch_env
    eid = "ent_eval_cloud_only_deferred"
    snapshot = _local()
    store.rows[eid] = dict(snapshot)
    notifier = _StubNotifier()
    with build_delivery.claim_build(REPO, 1448, "swarm-build-handoff"):
        asyncio.run(apis.dispatch_task(
            eid, snapshot, "created", notifier, snapshot_hydrated=True))
    assert spawns == []
    assert any(MARK in m and "by hand" in m for m in notifier.sent)


# ── The swarm pipeline ────────────────────────────────────────────────────────


def _refused_result(skill):
    return skill_runner.SkillResult(
        skill, False, None, "", "",
        error=cloud_only.refusal_reason(f"the local claude run of {skill}"),
        local_launch_refused=True,
    )


def test_a_refused_review_is_its_own_failure_class():
    result = _refused_result("waxwing")
    assert swarm_dispatch.review_failure_class(result) == cloud_only.FAILURE_CLASS


def test_a_refused_spec_section_is_not_recorded_or_built(monkeypatch, on):
    async def run_skill(skill, prompt, **kw):
        return _refused_result(skill)

    async def never(*a, **kw):
        pytest.fail("a build or a gate sign-off followed a refused run")

    _FakeSpecStore.instances = []
    monkeypatch.setattr(swarm_dispatch, "run_skill", run_skill)
    monkeypatch.setattr(swarm_dispatch, "IssueSpecStore", _FakeSpecStore)
    monkeypatch.setattr(swarm_dispatch.IssueGateStore, "sign_off", never)  # vocab-ok: the existing method this test fakes
    monkeypatch.setattr(SwarmDispatcher, "_mirror_spec_to_issue", never)
    monkeypatch.setattr(SwarmDispatcher, "_hand_off_to_build", never)

    async def live(*a, **kw):
        return {}

    async def green(*a, **kw):
        return True

    monkeypatch.setattr(SwarmDispatcher, "_live_gate_status", live)
    monkeypatch.setattr(SwarmDispatcher, "_gates_green", green)
    d = SwarmDispatcher(_StubNotifier(), _config(auto_build=True))
    asyncio.run(d._run_issue_spec_pipeline(
        _issue_trigger(html_url="https://github.com/owner/repo/issues/100")))
    [store] = _FakeSpecStore.instances
    assert store.upserts == [] and store.mirrored is False
    assert any(MARK in m for m in d.notifier.sent)


def _section_reply(agent: str, lens: str) -> str:
    """A section turn that ran and, for a gate lens, reads as an explicit clear."""
    return (
        f"**\U0001F916 {agent.title()} — Ateles swarm, {lens} gate owner**\n"
        "**SIGNED_OFF**\n\n"
        f"<<<SPEC_SECTION>>>**Scope:** {agent} section body with enough substance "
        "to pass the not-just-narration floor.<<<END_SPEC_SECTION>>>\n"
        f"{lens} gate passes."
    )


@pytest.mark.parametrize(
    "refused_agent, sections, signed",
    [
        ("waxwing", {"pm", "eng", "qa"}, [("pm", "pavo")]),
        ("lanius", {"pm", "eng", "qa", "security"},
         [("pm", "pavo"), ("arch", "waxwing")]),
    ],
)
def test_a_partly_refused_spec_run_is_held(
    monkeypatch, on, refused_agent, sections, signed
):
    lens_of = {"pavo": "pm", "cicada": "eng", "phoenicurus": "qa",
               "waxwing": "arch", "lanius": "triage"}

    async def run_skill(skill, prompt, **kw):
        if skill == refused_agent:
            return _refused_result(skill)
        return skill_runner.SkillResult(
            skill, True, 0, _section_reply(skill, lens_of[skill]), "")

    # Gates read as cleared and auto-build is on: only the hold stops the build.
    _install_pipeline_stubs(
        monkeypatch, run_skill,
        select_agents=lambda *a, **kw: [SimpleNamespace(agent="waxwing")])
    signed_off: list = []
    stand_in = swarm_dispatch.IssueGateStore.sign_off  # vocab-ok: the existing method this test fakes

    async def recording(self, repo, number, gate, agent, head):
        signed_off.append((gate, agent))
        return await stand_in(self, repo, number, gate, agent, head)

    monkeypatch.setattr(swarm_dispatch.IssueGateStore, "sign_off", recording)  # vocab-ok: the existing method this test fakes
    handed_off: list = []

    async def hand_off(self, *a, **kw):
        handed_off.append(True)

    monkeypatch.setattr(SwarmDispatcher, "_hand_off_to_build", hand_off)
    d = SwarmDispatcher(_StubNotifier(), _config(auto_build=True))
    asyncio.run(d._run_issue_spec_pipeline(_issue_trigger()))

    [store] = _FakeSpecStore.instances
    assert {key for key, _ in store.upserts} - {DESIGN_BASIS.key} == sections
    assert signed_off == signed
    assert store.mirrored is True
    assert handed_off == []
    [notice] = [m for m in d.notifier.sent if MARK in m]
    assert f"The run of {refused_agent} was not started" in notice
    assert "no build was started" in notice


def test_a_refused_gate_check_holds_the_panel(monkeypatch, on):
    calls: list = []
    d = _pr_dispatcher_with_stubs(
        monkeypatch, vanellus_stdout="**APPROVE**\nlgtm", calls=calls)
    seated: list = []

    async def run_skill(skill, prompt, **kw):
        seated.append(skill)
        return _refused_result(skill)

    async def offline(*a, **kw):
        raise httpx.ConnectError("offline test")

    monkeypatch.setattr(httpx.AsyncClient, "send", offline)
    monkeypatch.setattr(swarm_dispatch, "run_skill", run_skill)
    asyncio.run(d._handle_pr(_trigger(body="Closes #80.")))
    assert seated == ["lanius"], "no retry and no lens behind a gate check that did not run"
    assert not any(c[0] in {"gate", "route", "review"} for c in calls)
    assert any(MARK in m for m in d.notifier.sent)


def test_a_refused_aggregation_stops_the_panel_naming_the_mode(monkeypatch, on):
    calls: list = []
    d = _pr_dispatcher_with_stubs(
        monkeypatch, vanellus_stdout="**APPROVE**\nlgtm", calls=calls)

    async def run_skill(skill, prompt, **kw):
        if skill == "vanellus":
            return _refused_result(skill)
        out = "GATE_INHERITANCE: clear" if skill == "lanius" else "**COMMENT**\nlgtm"
        return skill_runner.SkillResult(skill, True, 0, out, "")

    async def offline(*a, **kw):
        raise httpx.ConnectError("offline test")

    monkeypatch.setattr(httpx.AsyncClient, "send", offline)
    monkeypatch.setattr(swarm_dispatch, "run_skill", run_skill)
    asyncio.run(d._handle_pr(_trigger(body="Closes #80.")))
    assert not any(c[0] in {"gate", "route", "review"} for c in calls)
    assert any(cloud_only.FAILURE_CLASS in m for m in d.notifier.sent)


@pytest.mark.parametrize("value", ["0", "1"])
def test_a_paused_panel_promises_a_resume_only_with_the_mode_off(monkeypatch, value):
    monkeypatch.setenv(cloud_only.ENV_VAR, value)
    notifier = _StubNotifier()
    d = SwarmDispatcher(notifier, _config())
    posted: list = []

    async def allowed(*a, **kw):
        return True

    async def no_comments(*a, **kw):
        return [], True

    async def post(client, url, *, json, headers):
        posted.append(json["body"])
        return httpx.Response(201, request=httpx.Request("POST", url), json={})

    monkeypatch.setattr(d, "_require_github_write_credential", allowed)
    monkeypatch.setattr(d, "_issue_comments_scan", no_comments)
    monkeypatch.setattr(d, "_github_headers", lambda repo: {})
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    asyncio.run(d._handle_panel_session_limit(
        _trigger(), 80, "waxwing", "", "", reason="usage limit"))

    [notice], [body] = notifier.sent, posted
    on_now = value == "1"
    assert (cloud_only.NO_RESUME_NOTE in notice) is on_now
    assert (cloud_only.NO_RESUME_NOTE in body) is on_now
    assert ("No action needed" in notice) is not on_now
    assert ("will resume automatically" in body) is not on_now
    # The deferral marker stays in both, so the sweep can resume it with the mode off.
    assert d._REVIEW_DEFERRED_RE.search(body)


def test_the_build_handoff_does_not_prepare_a_worktree(monkeypatch, on):
    async def never(*a, **kw):
        pytest.fail("the local build path was taken")

    monkeypatch.delenv("APIS_FLY_RUNNER_CLASSES", raising=False)
    monkeypatch.setattr(build_delivery, "prepare_build_worktree", never)
    monkeypatch.setattr(swarm_dispatch, "run_skill", never)
    d = SwarmDispatcher(_StubNotifier(), _config())
    with pytest.raises(build_delivery.BuildNotStarted, match=MARK):
        asyncio.run(d._open_implementation_pr(issue_trigger_123(), _empty_spec_state()))


_AUTH_FAILURE = "authentication_error: invalid api key"
_FIX_RUNS = {
    "ok": lambda: skill_runner.SkillResult("cicada", True, 0, "fixed", ""),
    "failed": lambda: skill_runner.SkillResult("cicada", False, 1, "", "boom"),
    # Exit 0 with the failure in the output: the route returns early on it.
    "auth_failure": lambda: skill_runner.SkillResult(
        "cicada", True, 0, _AUTH_FAILURE, ""),
    "refused": lambda: _refused_result("cicada"),
}


def _fix_round(monkeypatch, tmp_path, route, outcome) -> list:
    """Drive one fix-round route; return the run and record steps, in order."""
    monkeypatch.setenv(
        build_delivery.FLY_DELIVERY_REGISTRY_ENV, str(tmp_path / "ledger.json"))
    seed_fly_delivery(number=999)  # names another PR: this one stays local
    empty_audit_file()
    steps: list = []

    async def record(self, t, n):
        steps.append(f"record {n}")

    async def failing(self, t):
        return [{"name": "unit-tests", "html_url": "https://example.invalid/run/1"}]

    async def run_skill(skill, prompt, **kw):
        if skill != "cicada":
            return skill_runner.SkillResult(skill, True, 0, "guidance", "")
        steps.append("run")
        return _FIX_RUNS[outcome]()

    async def no_noop(*a, **kw):
        return False

    async def auth_page(self, t, agent):
        steps.append("auth page")

    monkeypatch.setattr(SwarmDispatcher, "_record_fix_round", record)
    monkeypatch.setattr(SwarmDispatcher, "_escalate_noop_fix_round", no_noop)
    monkeypatch.setattr(SwarmDispatcher, "_failing_check_runs", failing)
    monkeypatch.setattr(SwarmDispatcher, "_handle_panel_auth_failure", auth_page)
    monkeypatch.setattr(swarm_dispatch, "run_skill", run_skill)
    d = test_tiering_call_sites._dispatcher()
    pr = _trigger(kind="pr_synchronize", action="synchronize",
                  head_ref="feat/x", base_ref="main")
    if route == "ci":
        asyncio.run(d._route_ci_failure(pr, parent=80))
    else:
        asyncio.run(d._route_blocking_findings(
            pr, parent=80, reviews=[("ux", "[BLOCKING] naming: unclear\ndetail")],
            verdict="request_changes"))
    return steps


@pytest.mark.parametrize("route", ["review", "ci"])
@pytest.mark.parametrize("outcome", ["ok", "failed", "auth_failure"])
def test_a_fix_run_that_happened_records_one_round(
    round_world, monkeypatch, tmp_path, on, route, outcome
):
    steps = _fix_round(monkeypatch, tmp_path, route, outcome)
    tail = ["auth page"] if outcome == "auth_failure" else []
    assert steps == ["run", "record 1", *tail]


@pytest.mark.parametrize("route", ["review", "ci"])
def test_a_refused_fix_round_uses_up_no_round(
    round_world, monkeypatch, tmp_path, on, route
):
    assert _fix_round(monkeypatch, tmp_path, route, "refused") == ["run"]


@pytest.mark.parametrize("route", ["review", "ci"])
@pytest.mark.parametrize("outcome", ["ok", "failed", "auth_failure"])
def test_a_fix_round_is_recorded_before_the_run_with_the_mode_off(
    round_world, monkeypatch, tmp_path, route, outcome
):
    steps = _fix_round(monkeypatch, tmp_path, route, outcome)
    tail = ["auth page"] if outcome == "auth_failure" else []
    assert steps == ["record 1", "run", *tail]


# ── Start-up and periodic catch-up ────────────────────────────────────────────

CATCH_UPS = {
    "watchdog", "reconciler", "deferred_recovery", "unlaunched_fly",
    "resume_pipelines", "labelled_panels", "repeating_panels", "closed_markers",
    "review_sweep", "held_checkpoints",
}
LIVE = {"sse", "gateway", "drift", "lens_ids", "keepalive", "warm"}


def _run_main(monkeypatch, tmp_path, *, unreadable_ledger=False):
    """Run apis.main() with every edge faked; return what it called."""
    called: set[str] = set()

    def rec(name, result=None):
        async def fake(*a, **kw):
            called.add(name)
            return result

        return fake

    class Dispatcher:
        config = SimpleNamespace(resume_repositories=("owner/repo",))
        handle_trigger = None
        warm_github_app_token = staticmethod(rec("warm"))
        resume_interrupted_pipelines = staticmethod(rec("resume_pipelines"))
        _clear_closed_issue_markers = staticmethod(rec("closed_markers", 0))
        resume_labelled_panels = staticmethod(rec("labelled_panels"))
        check_workflow_owner_drift = staticmethod(rec("drift"))
        check_lens_comment_identities = staticmethod(rec("lens_ids"))
        keep_github_app_token_warm = staticmethod(rec("keepalive"))

    def held(**kw):
        called.add("held_checkpoints")
        return {}, 0

    class AcceptedNotifier(_StubNotifier):
        def send(self, message, priority=None, handler=None, **kwargs):
            super().send(message, priority=priority, handler=handler, **kwargs)
            return True

    notifier = AcceptedNotifier()
    ledger_path = tmp_path / "fly-ledger.json"
    ledger_path.touch()

    class Ledger:
        path = ledger_path

        def __init__(self, _):
            pass

        def snapshot(self):
            if unreadable_ledger:
                raise fly_runner.FlyLedgerError("unreadable ledger")
            return {"owners": {}, "queue_waiters": {}}

        def remove_dead_waiters(self, *, expected, keep_tasks):
            assert expected == {} and keep_tasks == frozenset()
            return []

    async def empty_machines(_):
        return {"complete": True, "machines": []}

    monkeypatch.setattr(apis.fly_queue_report.fly_runner, "FlyLedger", Ledger)
    monkeypatch.setattr(apis.fly_queue_report.fly_runner.FlyConfig, "from_env",
                        lambda: SimpleNamespace(ledger_path=ledger_path))
    monkeypatch.setattr(apis.fly_queue_report.fly_machine_status, "collect", empty_machines)
    monkeypatch.setattr(apis, "_require_checkpoint_denial_store", lambda: "test")
    monkeypatch.setattr(apis.model_tiering, "set_process_caller", lambda *a: None)
    monkeypatch.setattr(apis.audit_queue, "enable", lambda: None)
    monkeypatch.setattr(apis, "load_agent_definition_or_exit", lambda n: SimpleNamespace(
        status="active", agent_grant="", aauth_sub=""))
    monkeypatch.setattr(apis, "enforce_status_or_exit", lambda *a: None)
    monkeypatch.setattr(
        apis.AAuthSigner, "from_key_file", lambda n: SimpleNamespace(is_stub=False))
    monkeypatch.setattr(apis.ApisNotifier, "from_neotoma", lambda: notifier)
    monkeypatch.setattr(apis, "SwarmDispatcher", lambda n: Dispatcher())
    monkeypatch.setattr(apis.github_gateway, "make_app", lambda *a, **kw: object())
    monkeypatch.setattr(apis.github_gateway, "serve", rec("gateway"))
    monkeypatch.setattr(apis, "SSEClient", lambda **kw: SimpleNamespace(stream=rec("sse")))
    monkeypatch.setattr(apis.TaskWatchdog, "sweep", rec("watchdog"))
    monkeypatch.setattr(apis.TaskReconciler, "sweep", rec("reconciler"))
    monkeypatch.setattr(sys.modules[apis.TaskReconciler.__module__], "ENABLED", True)
    monkeypatch.setattr(apis, "start_deferred_recovery", rec("deferred_recovery"))
    monkeypatch.setattr(apis, "recover_unlaunched_fly_tasks", rec("unlaunched_fly"))
    monkeypatch.setattr(apis, "recover_stranded_tasks", rec("unlaunched_fly"))
    monkeypatch.setattr(apis, "repeating_panel_sweep", rec("repeating_panels"))
    monkeypatch.setattr(apis, "deferred_review_sweep_pass", rec("review_sweep"))
    monkeypatch.setattr(apis, "sweep_missing_gate_checkpoints", held)
    monkeypatch.setattr(apis, "_unroutable", UnroutableLedger(path=tmp_path / "l.json"))

    async def run():
        try:
            await asyncio.wait_for(apis.main(), timeout=1.0)
        except asyncio.TimeoutError:
            pass

    asyncio.run(run())
    return called, notifier


def test_start_up_runs_every_catch_up_with_the_mode_off(monkeypatch, tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        called, notifier = _run_main(monkeypatch, tmp_path)
    assert called == CATCH_UPS | LIVE
    assert "CLOUD-ONLY" not in caplog.text and MARK not in caplog.text
    assert notifier.sent == ["apis started (task dispatch, dry_run=False)"] or (
        len(notifier.sent) == 1 and MARK not in notifier.sent[0]
    )


def test_unreadable_fly_ledger_at_start_up_sends_one_blocker(monkeypatch, tmp_path):
    _, notifier = _run_main(monkeypatch, tmp_path, unreadable_ledger=True)
    assert len(notifier.sent) == 2
    blockers = [message for message in notifier.sent
                if message.startswith("Fly dispatcher restart:")]
    assert len(blockers) == 1
    assert "cleanup unknown: True; not touched: ledger state unknown" in blockers[0]


def test_start_up_runs_no_catch_up_with_the_mode_on(monkeypatch, tmp_path, caplog, on):
    with caplog.at_level(logging.WARNING):
        called, notifier = _run_main(monkeypatch, tmp_path)
    assert called == LIVE
    assert "CLOUD-ONLY MODE IS ON" in caplog.text
    for line in (*cloud_only.LAUNCHES_REFUSED, *cloud_only.CATCH_UP_SWITCHED_OFF):
        assert line in caplog.text
    assert MARK in notifier.sent[0]
