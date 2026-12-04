"""The Fly role block (execution/daemons/apis/fly_pause.py, ``read_role_block``).

A named role cannot launch on Fly while the record names it; every other role
runs. Launches refuse up front, exactly like the host-wide pause: nothing
minted, nothing reserved, no Fly request, and never a local run instead (a
local run of a blocked role would read through a different, unlimited
identity). An unreadable record blocks every role.

What these looked like RED: against the unchanged code ``fly_pause`` has no
role block, so every test here fails on the missing attribute; with only the
helpers added and no check in ``FlyRunner._run_unguarded``, the launch tests
fail because the blocked role's job launches and the transport sees requests.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sys
from pathlib import Path

import pytest

import fly_pause
import fly_runner
import test_fly_runner
from test_fly_pause import _counted
from test_fly_runner import FakeFly, _job, make_executor

fly_env = test_fly_runner.fly_env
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
    assert fly_pause.unblock_roles(path, ["pavo"]) is True
    assert fly_pause.read_role_block(path).roles == {"hirundo"}
    assert fly_pause.unblock_roles(path, ["pavo"]) is False  # already clear
    assert fly_pause.unblock_roles(path, ["hirundo"]) is True
    assert not path.exists()
    assert fly_pause.unblock_roles(path, None) is False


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
    assert (
        fly_pause.unblock_roles(path, ["pavo"]) is True
    )  # an unreadable record is removed whole
    assert not path.exists()


def test_a_directory_or_oversized_file_at_the_path_blocks_every_role(tmp_path):
    (tmp_path / "d").mkdir()
    assert fly_pause.role_block_state(tmp_path / "d", "pavo").unreadable
    big = tmp_path / "big.json"
    big.write_text(" " * (fly_pause.MAX_RECORD_BYTES + 1))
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
    fly_pause.block_roles(_block_file(), ["not-the-jobs-role"], reason="x")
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
