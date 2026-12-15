"""Lens reviews are served before waiting builds on a login machine
(execution/daemons/apis/fly_runner.py, ``_CrossProcessLoginLock``).

The dispatcher and ``fly_lens_review`` run in separate processes and share one
login machine per provider. Before this change, when a job finished, the same
process's next waiter took the lock file at once while another process retried
only every ``LOGIN_LOCK_POLL_SECONDS``, so a review in a separate process got
the machine only when the dispatcher had no build waiting.

Two lock instances on one directory model two processes (flock conflicts
between separate open file descriptions, even in one process); one test uses a
real child process. Every wait here is bounded by ``asyncio.wait_for`` or a
subprocess timeout, so a regression fails instead of hanging.

What these looked like RED: against the unchanged lock, the ordering tests
fail (the dispatcher's next build takes the machine first; with no ``review``
argument they fail at the call), and the yield-credit test has no yield to
credit. ``test_ordering_fails_with_the_yield_disabled`` pins that RED state
by setting the yield allowance to zero.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import subprocess
import sys
from pathlib import Path

import pytest

import fly_runner
import test_fly_runner

# A fixture of the Fly runner tests, used here by name.
fly_env = test_fly_runner.fly_env

BOUND = 10.0  # no test here waits longer than this for anything


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch):
    monkeypatch.setattr(fly_runner, "LOGIN_LOCK_POLL_SECONDS", 0.05)
    monkeypatch.setattr(fly_runner, "LOGIN_REVIEW_POLL_SECONDS", 0.02)


def _lock(tmp_path: Path) -> fly_runner._CrossProcessLoginLock:
    return fly_runner._CrossProcessLoginLock("codex", tmp_path / "locks")


async def _take(lock, name: str, order: list, *, review: bool = False, hold: float = 0.05,
                timeout: float | None = 5.0, age_after: float | None = None) -> None:
    await lock.acquire(timeout=timeout, review=review, age_after=age_after)
    order.append(name)
    try:
        await asyncio.sleep(hold)
    finally:
        lock.release()


async def _queue_builds_then_review(dispatcher, reviewer, order):
    """A job runs on the dispatcher's lock; three builds queue behind it in
    that process; then a review queues in the other process."""
    await dispatcher.acquire(timeout=1)
    builds = [asyncio.ensure_future(_take(dispatcher, f"build{i}", order)) for i in range(3)]
    await asyncio.sleep(0.1)  # the builds are queued
    review = asyncio.ensure_future(_take(reviewer, "review", order, review=True))
    await asyncio.sleep(0.1)  # the review is queued after them
    assert order == []
    dispatcher.release()
    await asyncio.wait_for(asyncio.gather(*builds, review), BOUND)


def test_review_in_another_process_is_served_before_queued_builds(tmp_path):
    dispatcher, reviewer = _lock(tmp_path), _lock(tmp_path)
    order: list[str] = []
    asyncio.run(_queue_builds_then_review(dispatcher, reviewer, order))
    assert order[0] == "review", order
    assert sorted(order[1:]) == ["build0", "build1", "build2"]


def test_aged_build_precedes_a_new_review_across_processes(tmp_path):
    holder, build_lock, reviewer = _lock(tmp_path), _lock(tmp_path), _lock(tmp_path)
    order: list[str] = []

    async def go():
        await holder.acquire(timeout=1)
        build = asyncio.create_task(_take(build_lock, "build", order, age_after=0.15))
        await asyncio.sleep(0.3)
        review = asyncio.create_task(_take(reviewer, "review", order, review=True))
        await asyncio.sleep(0.1)
        holder.release()
        await asyncio.wait_for(asyncio.gather(build, review), BOUND)

    asyncio.run(go())
    assert order == ["build", "review"]


def test_aged_build_claim_survives_an_earlier_review_marker(tmp_path):
    holder, earlier_review, build_lock, later_review = (
        _lock(tmp_path), _lock(tmp_path), _lock(tmp_path), _lock(tmp_path))
    order: list[str] = []

    async def go():
        await holder.acquire(timeout=1)
        earlier = asyncio.create_task(_take(earlier_review, "earlier_review", order,
                                            review=True, hold=0.3))
        await asyncio.sleep(0.1)
        assert holder.review_waiting()
        build = asyncio.create_task(_take(build_lock, "build", order, age_after=0.1))
        await asyncio.sleep(0.25)
        review = asyncio.create_task(_take(later_review, "later_review", order,
                                           review=True))
        await asyncio.sleep(0.1)
        holder.release()
        await asyncio.wait_for(asyncio.gather(earlier, build, review), BOUND)

    asyncio.run(go())
    assert order == ["earlier_review", "build", "later_review"]


@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancellation"])
def test_aged_build_releases_claim_on_exit(tmp_path, cancel):
    holder, build_lock, reviewer = _lock(tmp_path), _lock(tmp_path), _lock(tmp_path)

    async def go():
        await holder.acquire(timeout=1)
        try:
            build = asyncio.create_task(build_lock.acquire(
                timeout=1 if cancel else 0.3, age_after=0.1))
            await asyncio.sleep(0.2)
            assert reviewer._build_claim_pending()
            if cancel:
                build.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await build
            else:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(build, BOUND)
            assert not reviewer._build_claim_pending()
            assert not build_lock.locked()
        finally:
            holder.release()
        await asyncio.wait_for(reviewer.acquire(timeout=1, review=True), BOUND)
        reviewer.release()

    asyncio.run(go())


def test_two_aged_builds_can_share_the_claim(tmp_path):
    holder, first, second = _lock(tmp_path), _lock(tmp_path), _lock(tmp_path)
    order: list[str] = []

    async def go():
        await holder.acquire(timeout=1)
        builds = [asyncio.create_task(_take(lock, name, order, age_after=0.1))
                  for lock, name in ((first, "first"), (second, "second"))]
        await asyncio.sleep(0.25)
        assert holder._build_claim_pending()
        holder.release()
        await asyncio.wait_for(asyncio.gather(*builds), BOUND)

    asyncio.run(go())
    assert sorted(order) == ["first", "second"]


@pytest.mark.parametrize("unsafe", ["symlink", "permissions"])
def test_unsafe_build_claim_refuses_a_review(tmp_path, unsafe):
    lock = _lock(tmp_path)
    lock.lock_dir.mkdir(mode=0o700, parents=True)
    if unsafe == "symlink":
        lock.claim_path.symlink_to(lock.lock_dir / "target")
    else:
        lock.claim_path.touch(mode=0o666)
        lock.claim_path.chmod(0o666)

    async def go():
        with pytest.raises((OSError, PermissionError)):
            await lock.acquire(timeout=1, review=True)
        assert not lock.locked()

    asyncio.run(go())


def test_young_build_still_yields_to_review(tmp_path):
    holder, build_lock, reviewer = _lock(tmp_path), _lock(tmp_path), _lock(tmp_path)
    order: list[str] = []

    async def go():
        await holder.acquire(timeout=1)
        build = asyncio.create_task(_take(build_lock, "build", order, age_after=2))
        await asyncio.sleep(0.1)
        review = asyncio.create_task(_take(reviewer, "review", order, review=True))
        await asyncio.sleep(0.1)
        holder.release()
        await asyncio.wait_for(asyncio.gather(build, review), BOUND)

    asyncio.run(go())
    assert order == ["review", "build"]


def test_build_outlives_review_wait_limit_and_runs(tmp_path):
    holder, build_lock = _lock(tmp_path), _lock(tmp_path)
    order: list[str] = []

    async def go():
        await holder.acquire(timeout=1)
        build = asyncio.create_task(_take(build_lock, "build", order, timeout=0.7,
                                          age_after=0.15))
        ordinary = _lock(tmp_path)
        with pytest.raises(asyncio.TimeoutError):
            await ordinary.acquire(timeout=0.2)
        await asyncio.sleep(0.35)  # past the review/ordinary wait limit
        assert not build.done()
        holder.release()
        await asyncio.wait_for(build, BOUND)

    asyncio.run(go())
    assert order == ["build"]


def test_ordering_fails_with_the_yield_disabled(tmp_path, monkeypatch):
    """The RED state: with no yield, the dispatcher's next build takes the
    machine the moment the running job lets go."""
    monkeypatch.setattr(fly_runner, "LOGIN_REVIEW_YIELD_MAX_SECONDS", 0.0)
    # Without the yield the two processes only race on their polls. A review
    # that polls slower than a build makes the losing order certain instead of
    # platform-dependent (it passed on macOS and failed on the Linux runner).
    monkeypatch.setattr(fly_runner, "LOGIN_REVIEW_POLL_SECONDS", 0.5)
    dispatcher, reviewer = _lock(tmp_path), _lock(tmp_path)
    order: list[str] = []
    asyncio.run(_queue_builds_then_review(dispatcher, reviewer, order))
    assert order[0] == "build0", order


def test_review_in_the_same_process_is_served_before_queued_builds(tmp_path):
    """A review queued behind builds on the SAME lock instance: the builds
    let go of the in-process lock rather than deadlock it."""
    lock = _lock(tmp_path)
    order: list[str] = []

    async def go():
        await lock.acquire(timeout=1)
        builds = [asyncio.ensure_future(_take(lock, f"build{i}", order)) for i in range(3)]
        await asyncio.sleep(0.1)
        review = asyncio.ensure_future(_take(lock, "review", order, review=True))
        await asyncio.sleep(0.1)
        lock.release()
        await asyncio.wait_for(asyncio.gather(*builds, review), BOUND)

    asyncio.run(go())
    assert order[0] == "review", order
    assert sorted(order[1:]) == ["build0", "build1", "build2"]


def test_two_waiting_reviews_both_go_before_a_build(tmp_path):
    dispatcher, reviewer_a, reviewer_b = _lock(tmp_path), _lock(tmp_path), _lock(tmp_path)
    order: list[str] = []

    async def go():
        await dispatcher.acquire(timeout=1)
        build = asyncio.ensure_future(_take(dispatcher, "build", order))
        await asyncio.sleep(0.1)
        reviews = [asyncio.ensure_future(_take(r, n, order, review=True, hold=0.2))
                   for r, n in ((reviewer_a, "review_a"), (reviewer_b, "review_b"))]
        await asyncio.sleep(0.1)
        dispatcher.release()
        await asyncio.wait_for(asyncio.gather(build, *reviews), BOUND)

    asyncio.run(go())
    assert order[-1] == "build", order


def test_yield_while_the_machine_is_free_is_not_charged_to_the_build(tmp_path, monkeypatch):
    """A review marker that never takes the machine (a stuck waiter): the
    build stands aside for the bounded allowance, which is not charged to its
    0.3 s queue timeout, then takes the free machine instead of being refused."""
    monkeypatch.setattr(fly_runner, "LOGIN_REVIEW_YIELD_MAX_SECONDS", 0.8)
    lock = _lock(tmp_path)
    lock.lock_dir.mkdir(mode=0o700, parents=True)
    marker = os.open(lock.review_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(marker, fcntl.LOCK_SH)
    try:
        async def go():
            loop = asyncio.get_running_loop()
            started = loop.time()
            await asyncio.wait_for(lock.acquire(timeout=0.3), BOUND)
            waited = loop.time() - started
            lock.release()
            return waited

        waited = asyncio.run(go())
    finally:
        os.close(marker)
    assert 0.7 <= waited < 3.0, waited


def test_yield_while_another_job_holds_the_machine_is_ordinary_queue_time(tmp_path):
    """Standing aside while the machine is busy anyway earns no credit: the
    build is refused at its queue timeout as before, holding nothing."""
    holder, build_lock = _lock(tmp_path), _lock(tmp_path)

    async def go():
        await holder.acquire(timeout=1)
        reviewer = _lock(tmp_path)
        review = asyncio.ensure_future(reviewer.acquire(timeout=BOUND, review=True))
        await asyncio.sleep(0.1)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(build_lock.acquire(timeout=0.3), BOUND)
        assert not build_lock.locked()
        review.cancel()
        with pytest.raises(asyncio.CancelledError):
            await review
        holder.release()

    asyncio.run(go())


def test_a_cancelled_review_waiter_blocks_nobody(tmp_path):
    holder, reviewer, build_lock = _lock(tmp_path), _lock(tmp_path), _lock(tmp_path)

    async def go():
        await holder.acquire(timeout=1)
        review = asyncio.ensure_future(reviewer.acquire(timeout=BOUND, review=True))
        await asyncio.sleep(0.1)
        assert holder.review_waiting()
        review.cancel()
        with pytest.raises(asyncio.CancelledError):
            await review
        assert not reviewer.locked()
        assert not holder.review_waiting()
        holder.release()
        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(build_lock.acquire(timeout=1), BOUND)
        build_lock.release()
        return loop.time() - started

    # Far less than the yield allowance: the build did not stand aside.
    assert asyncio.run(go()) < 0.5


def test_a_timed_out_review_waiter_releases_its_marker(tmp_path):
    holder, reviewer = _lock(tmp_path), _lock(tmp_path)

    async def go():
        await holder.acquire(timeout=1)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(reviewer.acquire(timeout=0.2, review=True), BOUND)
        assert not holder.review_waiting()
        holder.release()

    asyncio.run(go())


_WAITER = """
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)
fcntl.flock(fd, fcntl.LOCK_SH)
print("marked", flush=True)
time.sleep(60)
"""


def test_a_dead_review_process_blocks_nobody(tmp_path):
    """A review waiter in another process that dies (SIGKILL, no clean-up):
    the kernel drops its marker and a build proceeds at once."""
    lock = _lock(tmp_path)
    lock.lock_dir.mkdir(mode=0o700, parents=True)
    child = subprocess.Popen([sys.executable, "-c", _WAITER, str(lock.review_path)],
                             stdout=subprocess.PIPE, text=True)  # fmt: skip
    try:
        assert child.stdout.readline().strip() == "marked"
        assert lock.review_waiting()
    finally:
        child.kill()
        child.wait(timeout=BOUND)
        child.stdout.close()
    assert not lock.review_waiting()

    async def go():
        loop = asyncio.get_running_loop()
        started = loop.time()
        await asyncio.wait_for(lock.acquire(timeout=1), BOUND)
        lock.release()
        return loop.time() - started

    assert asyncio.run(go()) < 0.5


def test_lens_review_roles_are_the_review_tooling_roles():
    """The list is the review tooling's own: fly_lens_review's lens roles."""
    scripts = Path(__file__).resolve().parents[2] / "scripts"
    sys.path.insert(0, str(scripts))
    try:
        import fly_lens_review
    finally:
        sys.path.remove(str(scripts))
    assert fly_runner.LENS_REVIEW_ROLES == frozenset(fly_lens_review.LENS_ROLES.values())
    assert fly_runner.is_lens_review_role("falco")
    assert not fly_runner.is_lens_review_role("cicada")


def test_launch_marks_a_lens_review_job_as_a_review(fly_env, monkeypatch):
    """The executor passes the job's role through: a lens role's launch
    waits as a review, a builder's as a build."""
    import test_fly_runner

    seen: list[tuple[str, bool, int, float | None]] = []

    class Recording(fly_runner._CrossProcessLoginLock):
        async def acquire(self, timeout=None, *, review=False, age_after=None):
            seen.append((self.provider, review, timeout, age_after))
            raise asyncio.TimeoutError  # stop before any Fly call

    fake = test_fly_runner._codex_fake(monkeypatch)
    executor, minted, _ = test_fly_runner.make_executor(
        fake, queue_max_wait_seconds=1, build_queue_max_wait_seconds=2)
    monkeypatch.setattr(fly_runner, "_login_lock",
                        lambda provider, lock_dir: Recording(provider, lock_dir))
    for role in ("falco", "cicada"):
        job = test_fly_runner._codex_job()
        job.role = role
        with pytest.raises(fly_runner.FlyRefusal):
            asyncio.run(asyncio.wait_for(executor.run(job), BOUND))
    job = test_fly_runner._codex_job()
    job.role = "cicada"
    job.delivery = {"branch": "test-branch", "base_branch": "main"}
    with pytest.raises(fly_runner.FlyRefusal):
        asyncio.run(asyncio.wait_for(executor.run(job), BOUND))
    assert seen == [("codex", True, 1, None), ("codex", False, 1, None),
                    ("codex", False, 2, fly_runner.LOGIN_BUILD_AGE_SECONDS)]
    assert minted == []  # the queue wait ends before delivery token minting


def test_watchdog_outlasts_the_build_queue(fly_env):
    from task_watchdog import stall_seconds

    env = {"APIS_FLY_RUNNER_CLASSES": "carry_forward_check",
           "APIS_DISPATCH_TIMEOUT": "1800", "APIS_STALL_SECONDS": "3600",
           "APIS_FLY_QUEUE_MAX_WAIT_SECONDS": "1200",
           "APIS_FLY_BUILD_QUEUE_MAX_WAIT_SECONDS": "21600"}
    assert stall_seconds(env) > 21600 + 1800



@pytest.mark.parametrize("review", [False, True], ids=["build probe", "review marker"])
def test_an_unreadable_review_marker_refuses_the_machine(tmp_path, monkeypatch, review):
    """Fail closed: if the marker cannot be opened, neither a build's probe nor
    a review's mark takes the machine, and nothing is left holding it."""
    lock = _lock(tmp_path)
    real_open = lock._open

    def deny_marker(path):
        if path == lock.review_path:
            raise PermissionError(13, "unreadable marker")
        return real_open(path)

    monkeypatch.setattr(lock, "_open", deny_marker)

    async def go():
        with pytest.raises(PermissionError):
            await lock.acquire(timeout=1, review=review)

    asyncio.run(go())
    assert not lock.locked()
    # Nothing leaked: once the marker is readable again the machine is free.
    monkeypatch.setattr(lock, "_open", real_open)

    async def again():
        await asyncio.wait_for(lock.acquire(timeout=1), BOUND)
        lock.release()

    asyncio.run(again())


@pytest.mark.parametrize("role", ["falco", "cicada"], ids=["review", "build"])
def test_an_unreadable_review_marker_launches_nothing(fly_env, monkeypatch, role):
    """The same failure through the executor: no machine is created or started."""
    import test_fly_runner

    class Denied(fly_runner._CrossProcessLoginLock):
        def _open(self, path):
            if path == self.review_path:
                raise PermissionError(13, "unreadable marker")
            return super()._open(path)

    fake = test_fly_runner._codex_fake(monkeypatch)
    executor, _, _ = test_fly_runner.make_executor(fake)
    monkeypatch.setattr(fly_runner, "_login_lock",
                        lambda provider, lock_dir: Denied(provider, lock_dir))
    job = test_fly_runner._codex_job()
    job.role = role
    with pytest.raises(PermissionError):
        asyncio.run(asyncio.wait_for(executor.run(job), BOUND))
    assert [r.method for r in fake.requests if r.method == "POST"] == []
