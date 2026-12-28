"""The Fly role block (execution/daemons/apis/fly_pause.py, ``read_role_block``).

While the record names a role, that role's Fly-bound work does not run
anywhere; every other role runs. Launches refuse like the host-wide pause:
nothing is started and there is never a local run instead (a local run of a
blocked role would read through a different, unlimited identity). A dispatch
that never wanted Fly stays local. An unreadable record blocks every role and
only ``clear --all`` lifts it.

What these looked like RED: against the unchanged code ``fly_pause`` has no
role block, so every test here fails on the missing attribute; with only the
helpers added and no check in ``FlyRunner._run_unguarded``, the launch tests
fail because the blocked role's job launches and the transport sees requests.

Red on the first head of this change (95146ce1), where only the executor's
up-front check read the block: the dispatch, delivery and lens-driver tests ran
the blocked role locally or printed the local-fallback line; the queued and
mid-claim tests launched it; ``set`` and ``clear --role`` lifted an unreadable
record; and lens names and unknown names were accepted.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

import apis
import build_delivery
import fly_pause
import fly_runner
import review_panel
import skill_runner
import swarm_dispatch
import test_fly_runner
from test_build_delivery import dispatch_env  # noqa: F401 - fixture, used by name
from test_fly_pause import _CLAIM_STAGES, _cli as _pause_cli, _counted
from test_fly_runner import (
    Clock,
    FakeFly,
    _codex_fake,
    _codex_job,
    _job,
    _once,
    make_executor,
)

fly_env, seam = test_fly_runner.fly_env, test_fly_runner.seam
# Autouse fixture of the Fly runner tests: a claude job runs per job, so _job() is eligible.
_per_job_claude = (
    test_fly_runner._claude_runs_per_job_unless_its_login_machine_is_tested
)

_SCRIPTS = Path(__file__).resolve().parents[3] / "execution" / "scripts"


def _cli():
    if str(_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS))
    import fly_role_block

    return fly_role_block


def _block_file() -> Path:
    return fly_pause.role_block_file()


def _job_for(role: str):
    return dataclasses.replace(_job(), role=role)


# ── The record ────────────────────────────────────────────────────────────────


def test_the_record_path_is_fixed_and_separate_from_the_pause(monkeypatch):
    monkeypatch.undo()  # the real fixed path, not the conftest replacement
    assert (
        fly_pause.role_block_file()
        == fly_pause._account_home()
        / ".config"
        / "ateles"
        / "fly-runner-role-block.json"
    )
    assert fly_pause.role_block_file() != fly_pause.pause_file()


def test_absent_record_blocks_nothing(tmp_path):
    assert fly_pause.role_block_state(tmp_path / "b.json", "pavo").paused is False
    assert fly_pause.read_role_block(tmp_path / "b.json").roles == frozenset()


def test_set_blocks_only_the_named_role_and_merges(tmp_path):
    path = tmp_path / "b.json"
    fly_pause.block_roles(path, ["pavo"], reason="read limit not enforced")
    assert fly_pause.role_block_state(path, "pavo").paused is True
    assert fly_pause.role_block_state(path, "cicada").paused is False
    fly_pause.block_roles(path, ["hirundo"], reason="read limit not enforced")
    assert fly_pause.read_role_block(path).roles == {
        "pavo",
        "hirundo",
    }  # kept, not replaced


def test_clear_one_role_keeps_the_rest_and_the_last_removes_the_record(tmp_path):
    path = tmp_path / "b.json"
    fly_pause.block_roles(path, ["pavo", "hirundo"], reason="x")
    first = fly_pause.unblock_roles(path, ["pavo"])
    assert (first.changed, first.removed, first.remaining) == (
        True,
        ("pavo",),
        ("hirundo",),
    )
    assert fly_pause.read_role_block(path).roles == {"hirundo"}
    again = fly_pause.unblock_roles(path, ["pavo"])  # already clear
    assert (again.changed, again.not_blocked) == (False, ("pavo",))
    assert fly_pause.unblock_roles(path, ["hirundo"]).changed is True
    assert not path.exists()
    assert fly_pause.unblock_roles(path, None).changed is False


@pytest.mark.parametrize(
    "role", ["", "Pavo", "pavo role", "../x", "1pavo", "p" * 41, "pavo;rm"]
)
def test_a_bad_role_name_is_refused_and_writes_nothing(tmp_path, role):
    with pytest.raises(ValueError):
        fly_pause.block_roles(tmp_path / "b.json", [role], reason="x")
    assert not (tmp_path / "b.json").exists()


@pytest.mark.parametrize("reason", ["", "   ", "r" * 201])
def test_a_missing_or_overlong_reason_is_refused(tmp_path, reason):
    with pytest.raises(ValueError):
        fly_pause.block_roles(tmp_path / "b.json", ["pavo"], reason=reason)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{not json",
        "[]",
        "null",
        '{"roles": [], "reason": "x"}',
        '{"roles": "pavo", "reason": "x"}',
        '{"roles": ["Pavo"], "reason": "x"}',
        '{"roles": [1], "reason": "x"}',
        '{"roles": ["pavo"], "reason": ""}',
        '{"roles": ["pavo"], "reason": 7}',
        '{"roles": ["pavo"]}',
        '{"reason": "x"}',
        '{"roles": ["pavo"], "reason": "\\ud800"}',
        "[" * 100000 + "]" * 100000,
    ],
)
def test_an_unreadable_record_blocks_every_role_and_says_how_to_clear(
    tmp_path, content
):
    path = tmp_path / "b.json"
    path.write_text(content)
    for role in ("pavo", "cicada", "anything"):
        state = fly_pause.role_block_state(path, role)
        assert state.paused and state.unreadable
        assert fly_pause.ROLE_BLOCK_CLEAR_COMMAND in state.message()
        assert fly_pause.ROLE_BLOCK_CLEAR_COMMAND in state.summary()
    # Only ``clear --all`` lifts it: naming a role is refused and changes nothing.
    for write in (
        lambda: fly_pause.unblock_roles(path, ["pavo"]),
        lambda: fly_pause.block_roles(path, ["cicada"], reason="x"),
    ):
        with pytest.raises(fly_pause.RoleBlockUnreadable) as refused:
            write()
        assert fly_pause.ROLE_BLOCK_CLEAR_COMMAND in str(refused.value)
        assert path.read_text() == content
    assert fly_pause.unblock_roles(path, None).was_unreadable is True
    assert not path.exists()


def test_a_directory_or_oversized_file_at_the_path_blocks_every_role(tmp_path):
    (tmp_path / "d").mkdir()
    assert fly_pause.role_block_state(tmp_path / "d", "pavo").unreadable
    big = tmp_path / "big.json"
    big.write_text(" " * (fly_pause.MAX_ROLE_BLOCK_BYTES + 1))
    assert fly_pause.role_block_state(big, "pavo").unreadable


def test_the_summary_never_carries_the_free_text_reason(tmp_path):
    path = tmp_path / "b.json"
    fly_pause.block_roles(
        path, ["pavo"], reason="a reason that must stay in the record"
    )
    state = fly_pause.role_block_state(path, "pavo")
    assert "a reason" not in state.summary()
    assert "a reason that must stay in the record" in state.message()
    assert state.until_text() == ""


# ── The launch ────────────────────────────────────────────────────────────────


def test_a_blocked_role_is_refused_up_front_with_nothing_minted_or_reserved(fly_env):
    fake = FakeFly()
    executor, minted, revoked = make_executor(
        fake, record={"exit_code": 0, "stdout": "x"}
    )
    transport = _counted(executor, fake)
    fly_pause.block_roles(
        _block_file(), [_job().role], reason="read limit not enforced"
    )
    with pytest.raises(fly_runner.FlyRoleBlocked) as exc:
        asyncio.run(executor.run(_job()))
    assert "read limit not enforced" not in str(
        exc.value
    )  # the reason stays in the record
    assert isinstance(
        exc.value, fly_runner.FlyPaused
    )  # callers refuse it, never run it locally
    assert isinstance(exc.value, fly_runner.FlyRefusal)
    assert transport.seen == [] and minted == [] and revoked == []
    assert executor.ledger.snapshot()["in_flight"] == {}


def test_another_role_still_launches(fly_env):
    fake = FakeFly()
    executor, minted, _ = make_executor(fake, record={"exit_code": 0, "stdout": "x"})
    transport = _counted(executor, fake)
    fly_pause.block_roles(_block_file(), ["pavo"], reason="x")
    asyncio.run(executor.run(_job()))
    assert transport.seen  # it reached Fly


def test_an_unreadable_record_refuses_every_launch(fly_env):
    fake = FakeFly()
    executor, minted, _ = make_executor(fake, record={"exit_code": 0, "stdout": "x"})
    transport = _counted(executor, fake)
    _block_file().parent.mkdir(parents=True, exist_ok=True)
    _block_file().write_text("{garbled")
    with pytest.raises(fly_runner.FlyRoleBlocked) as exc:
        asyncio.run(executor.run(_job()))
    assert fly_pause.ROLE_BLOCK_CLEAR_COMMAND in str(exc.value)
    assert transport.seen == [] and minted == []


def test_the_host_wide_pause_still_wins_and_clearing_the_block_releases_the_role(
    fly_env,
):
    fake = FakeFly()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "x"})
    transport = _counted(executor, fake)
    role = _job().role
    fly_pause.block_roles(_block_file(), [role], reason="x")
    fly_pause.set_pause(fly_pause.pause_file(), reason="deploy")
    with pytest.raises(fly_runner.FlyPaused) as exc:
        asyncio.run(executor.run(_job()))
    assert not isinstance(
        exc.value, fly_runner.FlyRoleBlocked
    )  # the pause reported first
    fly_pause.clear_pause(fly_pause.pause_file())
    with pytest.raises(fly_runner.FlyRoleBlocked):
        asyncio.run(executor.run(_job()))
    fly_pause.unblock_roles(_block_file(), None)
    asyncio.run(executor.run(_job()))
    assert transport.seen


# ── The command ───────────────────────────────────────────────────────────────


def test_the_command_sets_shows_and_clears(capsys):
    cli = _cli()
    assert cli.main(["show"]) == 0
    assert "No role is blocked" in capsys.readouterr().out
    assert (
        cli.main(["set", "--role", "pavo", "--reason", "read limit not enforced"]) == 0
    )
    assert str(_block_file()) in capsys.readouterr().out
    assert cli.main(["show"]) == 1
    assert "pavo" in capsys.readouterr().out
    assert json.loads(_block_file().read_text())["roles"] == ["pavo"]
    assert cli.main(["clear", "--role", "cicada"]) == 0  # not blocked: nothing to clear
    assert "nothing to clear" in capsys.readouterr().out
    assert cli.main(["clear", "--role", "pavo"]) == 0
    assert cli.main(["show"]) == 0


def test_the_command_refuses_a_bad_name_an_empty_clear_and_an_unreadable_show(capsys):
    cli = _cli()
    assert cli.main(["set", "--role", "Pavo", "--reason", "x"]) == 2
    assert cli.main(["clear"]) == 2
    assert cli.main(["clear", "--all", "--role", "pavo"]) == 2
    _block_file().parent.mkdir(parents=True, exist_ok=True)
    _block_file().write_text("{garbled")
    assert cli.main(["show"]) == 1
    assert "every role is blocked" in capsys.readouterr().out
    assert cli.main(["clear", "--all"]) == 0
    assert cli.main(["show"]) == 0


# ── Unreadable record, concurrent writers, names ─────────────────────────────


@pytest.mark.parametrize("argv", [["set", "--role", "cicada", "--reason", "x"],
                                  ["clear", "--role", "cicada"]])  # fmt: skip
def test_the_command_cannot_lift_an_unreadable_record_by_naming_a_role(capsys, argv):
    _block_file().write_text("{garbled")
    assert _cli().main(argv) == 2
    assert fly_pause.ROLE_BLOCK_CLEAR_COMMAND in capsys.readouterr().err
    assert _block_file().read_text() == "{garbled"
    assert fly_pause.role_block_state(_block_file(), "pavo").paused


@pytest.mark.parametrize("second", ["set", "clear"])
def test_a_second_writer_waits_so_no_block_is_lost(tmp_path, monkeypatch, second):
    """A second writer arrives between the first one's read and its replace.
    Without the lock it reads the old record and one change is lost."""
    path = tmp_path / "b.json"
    fly_pause.block_roles(path, ["falco"], reason="x")
    real_replace = fly_pause.os.replace
    others: list[threading.Thread] = []

    def other_writer():
        if second == "set":
            fly_pause.block_roles(path, ["hirundo"], reason="x")
        else:
            fly_pause.unblock_roles(path, ["falco"])

    def replace(src, dst):
        if not others:
            others.append(threading.Thread(target=other_writer))
            others[0].start()
            others[0].join(0.5)  # blocked on the lock, so this times out
        real_replace(src, dst)

    monkeypatch.setattr(fly_pause.os, "replace", replace)
    fly_pause.block_roles(path, ["pavo"], reason="x")
    others[0].join(10)
    expected = {"falco", "pavo", "hirundo"} if second == "set" else {"pavo"}
    assert fly_pause.read_role_block(path).roles == expected


def test_a_writer_that_cannot_get_the_lock_refuses(tmp_path, monkeypatch):
    path = tmp_path / "b.json"
    monkeypatch.setattr(fly_pause, "ROLE_BLOCK_LOCK_SECONDS", 0.1)
    with fly_pause._role_block_lock(path):
        with pytest.raises(OSError, match="another writer"):
            fly_pause.block_roles(path, ["pavo"], reason="x")
    assert not path.exists()


def test_unblock_reads_back_and_reports_a_write_that_did_not_land(
    tmp_path, monkeypatch
):
    path = tmp_path / "b.json"
    fly_pause.block_roles(path, ["pavo", "falco"], reason="x")
    monkeypatch.setattr(fly_pause.os, "replace", lambda src, dst: None)
    with pytest.raises(OSError, match="did not read back"):
        fly_pause.unblock_roles(path, ["pavo"])


@pytest.mark.parametrize("lens,agent", [("pm", "pavo"), ("arch", "waxwing"),
                                        ("qa", "phoenicurus"), ("security", "falco"),
                                        ("ux", "accipiter"), ("legal", "buteo")])  # fmt: skip
def test_a_lens_name_is_refused_and_names_the_role(capsys, lens, agent):
    assert _cli().main(["set", "--role", lens, "--reason", "x"]) == 2
    err = capsys.readouterr().err
    assert "is a lens" in err and f"--role {agent}" in err
    assert not _block_file().exists()


@pytest.mark.parametrize("name", ["pavoo", "nobody", "pavo\n", "pavo "])
def test_a_name_no_agent_has_is_refused(capsys, name):
    assert _cli().main(["set", "--role", "falco", "--role", name, "--reason", "x"]) == 2
    assert not _block_file().exists()  # nothing partial


def test_a_record_naming_a_role_with_a_newline_is_unreadable(tmp_path):
    path = tmp_path / "b.json"
    path.write_text(json.dumps({"roles": ["pavo\n"], "reason": "x"}))
    assert fly_pause.read_role_block(path).unreadable


# ── Command output ───────────────────────────────────────────────────────────


def test_each_command_says_what_is_blocked_what_remains_and_how_to_undo(capsys):
    cli = _cli()
    assert cli.main(["set", "--role", "pavo", "--reason", "reason one"]) == 0
    assert "clear --role pavo" in capsys.readouterr().out
    assert cli.main(["set", "--role", "falco", "--reason", "reason two"]) == 0
    capsys.readouterr()
    assert cli.main(["show"]) == 1
    out = capsys.readouterr().out
    assert "pavo: reason one" in out and "falco: reason two" in out  # one each
    assert "clear --role falco --role pavo" in out and "clear --all" in out
    assert cli.main(["set", "--role", "pavo", "--reason", "reason three"]) == 0
    assert "earlier reason replaced: pavo" in capsys.readouterr().out
    assert cli.main(["clear", "--role", "pavo", "--role", "pm"]) == 0
    out = capsys.readouterr().out
    assert "Unblocked: pavo" in out and "Still blocked: falco" in out
    assert "Was not blocked: pm ('pm' is a lens; its role is pavo)" in out
    assert "set --role pavo --reason 'reason three'" in out
    assert cli.main(["clear", "--role", "pavoo"]) == 0
    out = capsys.readouterr().out
    assert "nothing to clear" in out and "Still blocked: falco" in out
    assert fly_pause.read_role_block(_block_file()).reason_for("falco") == "reason two"


def test_pause_show_mentions_an_active_role_block(capsys):
    pause = _pause_cli()
    assert pause.main(["show"]) == 0
    assert "role block" not in capsys.readouterr().out
    fly_pause.block_roles(_block_file(), ["pavo"], reason="x")
    assert pause.main(["show"]) == 0  # the exit code still answers for the pause
    out = capsys.readouterr().out
    assert "role block is also in force for pavo" in out
    assert fly_pause.ROLE_BLOCK_SHOW_COMMAND in out


# ── Dispatch: never a local run, whatever Fly would have said ────────────────

_CLASS = "carry_forward_check"


def _block(role="lanius"):
    fly_pause.block_roles(_block_file(), [role], reason="read limit not enforced")


def _dispatch(fake_exec, **kw):
    kw.setdefault("repository", "owner/repo")
    kw.setdefault("github_token", "t-local")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        return _once(model="m", **kw)


def _assert_held(result, spawned):
    assert spawned == [], "the blocked role ran locally"
    assert not result.ok and result.fly_role_blocked and result.fly_paused
    assert result.fly_nothing_launched is True
    assert result.fly_ineligible_before_launch is False
    assert result.error.startswith("fly runner refused: Fly blocked for role lanius")
    assert "read limit not enforced" not in result.error


@pytest.mark.parametrize(
    "why", ["eligible", "no_role_key", "working_directory", "forced"]
)
def test_dispatch_of_a_blocked_role_never_runs_locally(
    fly_env, seam, monkeypatch, tmp_path, why
):
    spawned, fake_exec = seam
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", _CLASS)
    kw = {"action_class": _CLASS}
    if why == "no_role_key":
        monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    if why == "working_directory":
        kw["cwd"] = str(tmp_path)
    if why == "forced":
        monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
        kw = {"runner": "fly"}
    _block()
    _assert_held(_dispatch(fake_exec, **kw), spawned)


@pytest.mark.parametrize("failure", ["launch", "ineligible"])
def test_a_block_set_during_a_run_stops_the_local_fallback(
    fly_env, seam, monkeypatch, failure
):
    spawned, fake_exec = seam
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", _CLASS)
    monkeypatch.setenv("APIS_FLY_LOCAL_FALLBACK", "1")
    executor, _, _ = make_executor(FakeFly(), record={"exit_code": 0, "stdout": "x"})
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)

    async def run(job):
        _block()
        if failure == "launch":
            raise fly_runner.FlyLaunchError("machine refused (409)")
        raise fly_runner.FlyIneligible("image unknown")

    monkeypatch.setattr(executor, "run", run)
    _assert_held(_dispatch(fake_exec, action_class=_CLASS), spawned)


def test_a_dispatch_that_never_wanted_fly_still_runs_locally(fly_env, seam):
    spawned, fake_exec = seam
    _block()
    result = _dispatch(fake_exec, action_class=None, github_token=None, repository=None)
    assert result.ok and len(spawned) == 1


def test_another_roles_block_does_not_stop_the_local_fallback(
    fly_env, seam, monkeypatch
):
    spawned, fake_exec = seam
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", _CLASS)
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    _block("pavo")
    result = _dispatch(fake_exec, action_class=_CLASS, github_token=None)
    assert result.ok and len(spawned) == 1


def test_a_delivery_of_a_blocked_role_does_not_take_the_local_path(
    fly_env, seam, monkeypatch
):
    spawned, fake_exec = seam
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")  # ineligible: would go local
    _block()
    plan = build_delivery.FlyDeliveryPlan(
        "owner/repo", "lanius/delivery-1", "main", "owner/repo#5", 5
    )

    async def launch():
        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            return await skill_runner._run_skill_once(
                "lanius", "build it", provider="claude", role="lanius",
                action_class="open_or_merge_pr", repository="owner/repo",
                runner="fly", fly_delivery=plan.spec())  # fmt: skip

    result = asyncio.run(
        build_delivery.run_fly_delivery(
            plan, launch, lambda reason: pytest.fail(reason)
        )
    )
    assert result is not None, "None sends the builder to its local worktree path"
    _assert_held(result, spawned)
    assert build_delivery.fly_delivery_blocker(plan.key) == ""  # receipt released


# ── Dispatch: the task is held and says why ──────────────────────────────────


@pytest.mark.parametrize("kind", ["delivery", "ordinary"])
def test_dispatch_task_holds_a_refused_task_naming_the_role_block(
    fly_env,
    seam,
    monkeypatch,
    dispatch_env,  # noqa: F811 - the imported fixture
    kind,
):
    spawned, fake_exec = seam
    writes, _, store = dispatch_env
    real_spawn = _REAL_SPAWN

    async def run_skill(skill, prompt, **kw):
        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            return await skill_runner._run_skill_once(
                "lanius", prompt, provider="claude", role="lanius",
                action_class=kw.get("action_class"), repository="owner/repo",
                runner="fly", fly_delivery=kw.get("fly_delivery"))  # fmt: skip

    async def no_worktree(*a, **kw):
        raise AssertionError("the local build path was taken")

    def save(eid, state, **kw):
        writes.append((eid, getattr(state, "value", state)))
        store.status(eid, state, **kw)
        if kw.get("result") is not None:
            store.field(eid, "result", kw["result"])
        return True

    monkeypatch.setattr(apis, "_spawn_harness_skill", real_spawn)
    monkeypatch.setattr(apis, "run_skill", run_skill)
    monkeypatch.setattr(apis, "set_task_status", save)
    monkeypatch.setattr(build_delivery, "prepare_build_worktree", no_worktree)
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "open_or_merge_pr")
    _block()
    snapshot = dict(
        title="Implement the approved spec", description="Commit the change",
        assigned_to="cicada", status="pending", confidence=0.95,
        action_type="open_or_merge_pr" if kind == "delivery" else "local_edit",
    )  # fmt: skip
    if kind == "delivery":
        snapshot.update(repository="owner/repo", issue_number=5)
    # The task routes to cicada; the stand-in spawn above launches as lanius, the
    # role the Fly test fixtures can build a job for.
    skill_dir = skill_runner.ATELES_REPO / ".claude" / "skills" / "cicada"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# cicada\n")
    eid = "ent_eval_role_blocked"
    store.rows[eid] = dict(snapshot)
    notifier = _Notifier()
    asyncio.run(
        apis.dispatch_task(eid, snapshot, "approved", notifier, gate_override=True)
    )
    row = store.rows[eid]
    assert row["status"] == "blocked", row  # not "failed": the watchdog retries that
    assert "Fly blocked for role lanius" in row["blocked_reason"]
    assert "Fly blocked for role lanius" in row["result"]
    assert (eid, "failed") not in writes and spawned == []
    assert any("Fly blocked for role lanius" in m for m in notifier.sent)


class _Notifier:
    def __init__(self):
        self.sent: list[str] = []

    def send(self, message, *a, **k):
        self.sent.append(str(message))

    def clear_dedupe(self, key):
        pass


_REAL_SPAWN = apis._spawn_harness_skill


def test_a_role_block_is_not_classed_as_a_capacity_wait():
    result = skill_runner.SkillResult("pavo", False, None, "", "", error="x",
                                      fly_role_blocked=True)  # fmt: skip
    failure = swarm_dispatch.review_failure_class(result)
    assert failure == "role blocked on Fly"
    assert (
        swarm_dispatch.incomplete_panel_reason([failure]) == "incomplete review panel"
    )


# ── The executor: queued and mid-launch jobs are held ────────────────────────


def test_a_job_queued_when_the_block_is_set_never_launches(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    executor, minted, _ = make_executor(
        fake, record={"exit_code": 0, "stdout": "x"}, clock=Clock()
    )
    transport = _counted(executor, fake)

    async def scenario():
        ahead = fly_runner._login_lock("codex", executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines["codex"])[0], legacy=True)
        await ahead.acquire(timeout=5)
        queued = asyncio.ensure_future(executor.run(_codex_job()))
        await asyncio.sleep(0.2)
        assert not queued.done()  # waiting behind the other job
        _block()
        ahead.release()
        await queued

    with pytest.raises(fly_runner.FlyRoleBlocked):
        asyncio.run(scenario())
    assert minted == [] and transport.seen == []
    assert executor.ledger.snapshot()["in_flight"] == {}


def test_a_block_set_while_the_token_is_minted_stops_the_create(fly_env):
    fake = FakeFly()
    executor, _, revoked = make_executor(fake, record={"exit_code": 0, "stdout": "x"})
    transport = _counted(executor, fake)
    real_mint = executor._mint

    def mint(repo, prefix):
        token = real_mint(repo, prefix)
        _block()
        return token

    executor._mint = mint
    with pytest.raises(fly_runner.FlyRoleBlocked):
        asyncio.run(executor.run(_job()))
    assert transport.seen == [] and revoked
    assert executor.ledger.snapshot()["in_flight"] == {}


@pytest.mark.parametrize("stage", sorted(_CLAIM_STAGES))
def test_a_block_set_during_a_login_claim_stops_before_the_start(
    fly_env, monkeypatch, stage
):
    fake = _codex_fake(monkeypatch)
    executor, _, revoked = make_executor(
        fake, record={"exit_code": 0, "stdout": "x"}, clock=Clock()
    )
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        response = fake.handler(request)
        if _CLAIM_STAGES[stage](request) and not _block_file().exists():
            _block()
        return response

    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(handler)
    )
    job = _codex_job()
    with pytest.raises(fly_runner.FlyRoleBlocked):
        asyncio.run(executor.run(job))
    assert not [r for r in seen if r.url.path.endswith("/start")]
    assert fake.machines["m-codex"]["state"] == "stopped"
    # Clean-up is untouched by a role block: nothing is left held.
    assert executor.ledger.entry(job.run_id) is None
    assert "m-codex" not in fake.leases and revoked


def test_a_launch_failure_while_blocked_leaves_run_as_the_block(fly_env, monkeypatch):
    executor, _, _ = make_executor(FakeFly(), record={"exit_code": 0, "stdout": "x"})

    async def fail(job, tokens, launch):
        _block()
        raise fly_runner.FlyLaunchError("machine refused (409)")

    monkeypatch.setattr(executor, "_launch", fail)
    with pytest.raises(fly_runner.FlyRoleBlocked):
        asyncio.run(executor.run(_job()))


def test_a_job_already_running_is_left_alone(fly_env):
    fake = FakeFly()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    real_wait = executor._wait_until_done

    async def wait(handle):
        _block()
        return await real_wait(handle)

    executor._wait_until_done = wait
    job = _job()
    rc, out, _ = asyncio.run(executor.run(job))
    assert (rc, out) == (0, b"done")
    assert executor.ledger.snapshot()["in_flight"] == {}  # settled as usual


# ── The combined review pass ─────────────────────────────────────────────────


@pytest.mark.parametrize("blocked", ["pavo", "phoenicurus", "accipiter"])
def test_a_blocked_agents_review_is_not_run_inside_anothers_job(monkeypatch, blocked):
    from test_swarm_dispatch import SwarmDispatcher, _StubNotifier, _config, _trigger

    lenses = [x for x in review_panel.LENSES if x.lens in ("pm", "qa", "ux")]
    classes = {f"lens_review:{x.lens}" for x in lenses}
    monkeypatch.setattr(fly_runner, "FLY_VETTED_CLASSES", frozenset(classes))
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", ",".join(classes))
    dispatcher = SwarmDispatcher(_StubNotifier(), _config())
    monkeypatch.setattr(
        dispatcher, "_lens_agent_prompt", lambda agent: f"prompt of {agent}"
    )
    monkeypatch.setattr(
        swarm_dispatch, "resolve_lens_provider", lambda *a, **k: "claude"
    )

    async def providers():
        return ["claude"]

    monkeypatch.setattr(swarm_dispatch, "usable_providers_async", providers)
    calls = []

    async def run_skill(skill, prompt, **kwargs):
        calls.append((skill, prompt))
        return skill_runner.SkillResult(skill, False, None, "", "", error="stop")

    monkeypatch.setattr(swarm_dispatch, "run_skill", run_skill)
    _block(blocked)
    results = asyncio.run(
        dispatcher._run_combined_pass(
            _trigger(),
            lenses,
            {},
            80,
            "a" * 40,
            pending_gates=set(),
            live_gates={},
            signals=None,
        )
    )
    held = next(x.lens for x in lenses if x.agent == blocked)
    assert set(results) == {held}  # kept as not run, so the loop does not run it
    assert results[held].fly_role_blocked and not results[held].ok
    assert held not in results.remote_lenses
    assert len(calls) == 1
    skill, prompt = calls[0]
    assert skill != blocked and f"prompt of {blocked}" not in prompt


# ── The lens driver ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _no_real_github_for_lens_prompts(monkeypatch):
    """The lens driver reads each lens prompt with the real `gh`; a lens whose prompt
    cannot be read is not dispatched, so these tests give it one."""
    if str(_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS))
    import fly_lens_review

    monkeypatch.setattr(fly_lens_review, "fetch_lens_prompts",
                        lambda roles: {role: f"PROMPT {role}" for role in roles})
    # the review-round gate reads GitHub; these tests are about pauses and blocks,
    # so it allows the launch (the gate itself is covered in test_fly_lens_review.py)
    monkeypatch.setattr(fly_lens_review, "check_round_gate",
                        lambda repo, pr, head: (True, "review rounds: stubbed"))


def _lens_driver():
    if str(_SCRIPTS) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS))
    import fly_lens_review

    return fly_lens_review


def _review(tmp_path, dispatch, lens, heads=("a" * 40,)):
    seq = list(heads)
    rc = _lens_driver().main(
        ["--repo", "owner/repo", "--pr", "1", "--lens", lens,
         "--task-entity-id", "ent_x", "--out-dir", str(tmp_path / "out")],
        dispatch=dispatch,
        head_resolver=lambda repo, pr: seq.pop(0) if len(seq) > 1 else seq[0],
        files_resolver=lambda repo, pr: ["README.md"],
    )  # fmt: skip
    summary = json.loads((tmp_path / "out" / "summary.json").read_text())
    return rc, {row["lens"]: row for row in summary["lenses"]}


def _verdict_env(**kw):
    review = _lens_driver()
    body = (
        f"{review.PUBLIC_VERDICT_OPEN}\n**\U0001f916 Lens - Ateles swarm, lens panelist**\n"
        f"**SIGNED_OFF**\n\nFine.\n{review.PUBLIC_VERDICT_CLOSE}\n"
    )
    return {"ok": True, "provider": "claude", "remote_run_id": "fly-1", "stdout": body}


_REFUSAL_ENV = {"ok": False, "provider": "claude",
                "error": "fly runner refused: Fly blocked for role pavo"}  # fmt: skip


@pytest.mark.parametrize("lens", ["pm", "all"])
@pytest.mark.parametrize("when", ["before", "during"])
def test_the_lens_driver_never_sends_a_blocked_lens_local(tmp_path, capsys, lens, when):
    dispatched = []
    if when == "before":
        _block("pavo")

    def dispatch(**kw):
        dispatched.append(kw["lens"])
        if kw["lens"] == "pm":
            _block("pavo")
            return dict(_REFUSAL_ENV)
        return _verdict_env()

    rc, rows = _review(tmp_path, dispatch, lens)
    out = capsys.readouterr().out
    assert rc == 6
    assert "FALL BACK TO LOCAL LENS" not in out
    assert "NOT RUN: pm (Fly blocked for role pavo" in out
    assert "do not run this lens locally" in out
    assert rows["pm"]["status"] == "not_run"
    assert "Fly blocked for role pavo" in rows["pm"]["reason"]
    assert dispatched.count("pm") == (0 if when == "before" else 1)
    if lens == "all":
        others = ["arch", "security", "qa", "ux"]
        assert [x for x in dispatched if x != "pm"] == others  # unaffected
        assert all(rows[x]["status"] == "delivered" for x in others)


def test_the_lens_driver_holds_every_lens_on_an_unreadable_record(tmp_path, capsys):
    _block_file().write_text("{garbled")
    rc, rows = _review(tmp_path, lambda **kw: pytest.fail("dispatched"), "all")
    out = capsys.readouterr().out
    assert rc == 6 and "FALL BACK TO LOCAL LENS" not in out
    assert {row["status"] for row in rows.values()} == {"not_run"}
    assert fly_pause.ROLE_BLOCK_CLEAR_COMMAND in out


@pytest.mark.parametrize("held", ["pm", "qa"])
def test_a_moved_head_prints_no_fallback_line_for_a_held_lens(tmp_path, capsys, held):
    """pm runs and its head moves: the stale lens and the unrun rest get a
    fallback line only when their role is free."""
    agent = {"pm": "pavo", "qa": "phoenicurus"}[held]

    def dispatch(**kw):
        _block(agent)  # set while the first lens ran
        return _verdict_env()

    rc, rows = _review(tmp_path, dispatch, "all", heads=("a" * 40, "b" * 40))
    out = capsys.readouterr().out
    assert rc == 6
    assert f"FALL BACK TO LOCAL LENS: {held} " not in out
    assert f"NOT RUN: {held} (" in out
    assert "do not run this lens locally" in rows[held]["reason"]
    assert "FALL BACK TO LOCAL LENS: arch (not run: PR head moved)" in out


# ── Names stay accepted for every role a launch passes ───────────────────────


def test_every_lens_agent_can_be_blocked(tmp_path):
    agents = sorted(_lens_driver().LENS_ROLES.values())
    block = fly_pause.block_roles(tmp_path / "b.json", agents, reason="x")
    assert block.roles == set(agents)


def test_the_panel_loop_does_not_run_a_held_lens_anywhere(monkeypatch):
    """qa's own class is not on Fly, but the combined pass that would carry it
    is: held out of that pass, it is not then run alone on this host either."""
    from test_swarm_dispatch import _pr_dispatcher_with_stubs, _trigger

    async def offline(*a, **kw):
        raise httpx.ConnectError("offline test")

    monkeypatch.setattr(httpx.AsyncClient, "send", offline)
    calls: list = []
    dispatcher = _pr_dispatcher_with_stubs(
        monkeypatch, vanellus_stdout="**REQUEST_CHANGES**\nblocking", calls=calls
    )
    dispatcher.config.combined_review_pass = True
    monkeypatch.setattr(
        dispatcher, "_lens_agent_prompt", lambda agent: f"prompt of {agent}"
    )
    monkeypatch.setattr(fly_runner, "FLY_VETTED_CLASSES", frozenset({"lens_review:pm"}))
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "lens_review:pm")
    launched: list[tuple[str, str]] = []
    original = swarm_dispatch.run_skill

    async def run_skill(skill, prompt, **kwargs):
        launched.append((skill, str(kwargs.get("action_class", ""))))
        return await original(skill, prompt, **kwargs)

    monkeypatch.setattr(swarm_dispatch, "run_skill", run_skill)
    _block("phoenicurus")
    asyncio.run(dispatcher._handle_pr(_trigger(body="Closes #80.")))
    assert any(c.startswith("lens_review:") for _, c in launched)  # the panel ran
    assert not [s for s, _ in launched if s == "phoenicurus"]
    assert not [p for s, p in launched if "prompt of phoenicurus" in p]


def test_the_build_handoff_names_the_role_block(monkeypatch):
    from test_fly_delivery_dispatch import _empty_spec_state, dispatcher, trigger

    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "open_or_merge_pr")

    async def run_skill(*a, **kw):
        return skill_runner.SkillResult(
            "cicada",
            False,
            None,
            "",
            "",
            error="fly runner refused: Fly blocked for role cicada",
            fly_nothing_launched=True,
            fly_paused=True,
            fly_role_blocked=True,
        )

    async def no_worktree(*a, **kw):
        raise AssertionError("the local build path was taken")

    monkeypatch.setattr(swarm_dispatch, "run_skill", run_skill)
    monkeypatch.setattr(build_delivery, "prepare_build_worktree", no_worktree)
    with pytest.raises(build_delivery.FlyDeliveryEnded) as ended:
        asyncio.run(
            dispatcher()._open_implementation_pr(trigger(), _empty_spec_state())
        )
    assert "build not started" in ended.value.text
    assert "Fly blocked for role cicada" in ended.value.text
