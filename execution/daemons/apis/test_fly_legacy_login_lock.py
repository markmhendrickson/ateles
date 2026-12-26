"""An older process and a newer one exclude each other on a login machine
(execution/daemons/apis/fly_runner.py, ``login_lock_names``).

A release from before several login machines per provider locks the
provider-wide ``fly-login-<provider>.lock`` for its one machine. The newer code
takes that same file (same name, same ``flock``) first on the legacy machine
(the single ``MACHINE_ID``, or the first listed), then its per-machine file, so
the two versions exclude each other without a coordinated restart. An "old
process" here is a raw exclusive ``flock`` on the legacy file, exactly what the
previous release takes; ``flock`` locks are per open file description, so two
descriptors in one test process conflict as two processes would.

What these looked like RED: against the per-machine-only lock of PR #1973's
last head, every test that holds or probes the legacy file fails (the new
process takes the machine while the old one holds it, the old one takes the
file while the new one runs, the status probes read the machine as idle), and
the order test fails because only one file is taken.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import fly_runner

PROVIDER = "codex"


def _config(tmp_path: Path, value):
    return SimpleNamespace(login_machines={PROVIDER: value},
                           ledger_path=tmp_path / "locks" / "ledger.json")


@pytest.fixture(autouse=True)
def _fresh_lock_registry(monkeypatch):
    monkeypatch.setattr(fly_runner, "_LOGIN_LOCKS", {})
    monkeypatch.setattr(fly_runner, "_LOGIN_QUEUES", {})
    monkeypatch.setattr(fly_runner, "_LOGIN_WAITERS", {})


@contextlib.contextmanager
def _old_process_holds(lock_dir: Path):
    """What the previous release does while it runs a job on its machine."""
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock_dir / f"fly-login-{PROVIDER}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _old_process_can_take(lock_dir: Path) -> bool:
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(lock_dir / f"fly-login-{PROVIDER}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_the_lock_names_come_from_one_function():
    assert fly_runner.legacy_login_lock_name(PROVIDER) == "fly-login-codex.lock"
    assert fly_runner.login_lock_names(PROVIDER, "m1", legacy=True) == (
        "fly-login-codex.lock", "fly-login-codex-m1.lock")
    assert fly_runner.login_lock_names(PROVIDER, "m2", legacy=False) == ("fly-login-codex-m2.lock",)
    assert fly_runner.legacy_login_machine("m1") == "m1"
    assert fly_runner.legacy_login_machine(("m1", "m2")) == "m1"
    with pytest.raises(ValueError):
        fly_runner.login_lock_names(PROVIDER, "", legacy=True)


BINDINGS = pytest.mark.parametrize("value", ["m1", ("m1", "m2")], ids=["single", "several"])


@BINDINGS
def test_an_old_process_on_the_legacy_machine_blocks_a_new_one(tmp_path, value):
    config = _config(tmp_path, value)
    lock = fly_runner._config_login_lock(config, PROVIDER, "m1")

    async def go():
        with _old_process_holds(config.ledger_path.parent):
            assert await lock.try_acquire() is False
            with pytest.raises(asyncio.TimeoutError):
                await lock.acquire(timeout=0.3)
        assert not lock.locked()  # nothing left held after the refusals
        assert await lock.try_acquire() is True  # free once the old one is done
        lock.release()

    asyncio.run(go())


@BINDINGS
def test_a_new_process_on_the_legacy_machine_blocks_an_old_one(tmp_path, value):
    config = _config(tmp_path, value)
    lock = fly_runner._config_login_lock(config, PROVIDER, "m1")

    async def go():
        assert await lock.try_acquire() is True
        try:
            assert _old_process_can_take(config.ledger_path.parent) is False
        finally:
            lock.release()
        assert _old_process_can_take(config.ledger_path.parent) is True

    asyncio.run(go())


def test_another_machine_is_only_known_to_new_processes(tmp_path):
    config = _config(tmp_path, ("m1", "m2"))
    lock = fly_runner._config_login_lock(config, PROVIDER, "m2")

    async def go():
        with _old_process_holds(config.ledger_path.parent):
            assert await lock.try_acquire() is True
        lock.release()

    asyncio.run(go())


def test_with_the_legacy_machine_busy_under_an_old_process_a_new_one_takes_another(tmp_path):
    lock_dir = tmp_path / "locks"

    async def go():
        with _old_process_holds(lock_dir):
            machine, lock = await fly_runner._first_free_login(
                PROVIDER, ("m1", "m2"), lock_dir, 5.0, review=False)
            assert machine == "m2"
            lock.release()

    asyncio.run(go())


def test_the_legacy_file_is_taken_first_and_released_last(tmp_path, monkeypatch):
    lock_dir = tmp_path / "locks"
    lock = fly_runner._login_lock(PROVIDER, lock_dir, "m1", legacy=True)
    names: dict[int, str] = {}
    calls: list[tuple[str, str]] = []
    real_open, real_flock = lock._open, fcntl.flock

    def recording_open(path):
        fd = real_open(path)
        names[fd] = Path(path).name
        return fd

    def recording_flock(fd, op):
        if fd in names and "review-waiting" not in names[fd]:
            calls.append(("un" if op == fcntl.LOCK_UN else "lock", names[fd]))
        return real_flock(fd, op)

    monkeypatch.setattr(lock, "_open", recording_open)
    monkeypatch.setattr(fly_runner.fcntl, "flock", recording_flock)

    async def go():
        assert await lock.try_acquire() is True
        lock.release()

    asyncio.run(go())
    assert calls == [("lock", "fly-login-codex.lock"), ("lock", "fly-login-codex-m1.lock"),
                     ("un", "fly-login-codex-m1.lock"), ("un", "fly-login-codex.lock")]


@pytest.mark.parametrize("how", ["try_acquire", "acquire"])
def test_an_error_between_the_two_acquisitions_leaks_no_lock(tmp_path, monkeypatch, how):
    lock_dir = tmp_path / "locks"
    lock = fly_runner._login_lock(PROVIDER, lock_dir, "m1", legacy=True)
    real_flock = fcntl.flock
    own = str(lock_dir / "fly-login-codex-m1.lock")

    def failing_flock(fd, op):
        if op != fcntl.LOCK_UN and os.readlink(f"/proc/self/fd/{fd}") == own:
            raise OSError(5, "simulated failure on the second file")
        return real_flock(fd, op)

    monkeypatch.setattr(fly_runner.fcntl, "flock", failing_flock)

    async def go():
        with pytest.raises(OSError, match="simulated"):
            if how == "try_acquire":
                await lock.try_acquire()
            else:
                await lock.acquire(timeout=1.0)
        assert not lock.locked()

    asyncio.run(go())
    monkeypatch.setattr(fly_runner.fcntl, "flock", real_flock)
    assert _old_process_can_take(lock_dir) is True  # the legacy file was let go
    assert asyncio.run(lock.try_acquire()) is True
    lock.release()


@BINDINGS
def test_the_busy_probes_report_busy_when_only_the_legacy_lock_is_held(tmp_path, value):
    config = _config(tmp_path, value)
    lock = fly_runner._config_login_lock(config, PROVIDER, "m1")
    with _old_process_holds(config.ledger_path.parent):
        assert lock.held_elsewhere() is True
        with lock.held_if_idle() as idle:
            assert idle is False
    assert lock.held_elsewhere() is False
    with lock.held_if_idle() as idle:
        assert idle is True
