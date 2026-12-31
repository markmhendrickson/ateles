"""Tests for fly_jobs_in_flight.py and the redeploy script's deferral branch."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS.parent.parent
APIS_DIR = REPO_ROOT / "execution" / "daemons" / "apis"
HELPER = SCRIPTS / "fly_jobs_in_flight.py"
REDEPLOY = SCRIPTS / "redeploy_daemons_from_main.sh"
FIXTURE_NONCE = "ledger-entry-value-that-must-stay-private"

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import fly_jobs_in_flight as helper  # noqa: E402


def _ledger(path: Path, *deadlines) -> Path:
    now = time.time()
    in_flight = {
        f"run-{i}": {"run_id": f"run-{i}", "owner": "o", "started_at": now - 60,
                     "deadline": d, "max_cost_usd": 1.0, "login": False,
                     "machine_id": "m", "lease_nonce": FIXTURE_NONCE}
        for i, d in enumerate(deadlines)
    }
    path.write_text(json.dumps({"in_flight": in_flight, "owners": {"owner": {}, "o": {}},
                                "queue_waiters": {}}))
    return path


def _run_helper(ledger: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "APIS_FLY_LEDGER_FILE": str(ledger)}
    return subprocess.run([sys.executable, str(HELPER)], env=env,
                          capture_output=True, text=True, timeout=60)


def test_future_deadline_counts_as_in_flight(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600, time.time() + 900)
    assert helper.count_in_flight(ledger, time.time()) == 2
    result = _run_helper(ledger)
    assert result.returncode == 0
    assert result.stdout.strip() == "2"


def test_queued_waiters_defer_redeploy_and_pre_restart_check(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    doc = json.loads(ledger.read_text())
    now = time.time()
    doc["queue_waiters"] = {"fly-0123456789abcdef": {
        "provider": "codex", "task_id": "ent_task", "owner": "owner",
        "entered_at": now, "updated_at": now}}
    ledger.write_text(json.dumps(doc))
    result = _run_helper(ledger)
    assert result.returncode == 0 and result.stdout == "1\n"
    redeploy, calls = _run_redeploy(tmp_path, ledger)
    assert "DEFERRED: 1 Fly job(s) running or queued" in redeploy.stdout
    assert "kickstart" not in calls
    assert FIXTURE_NONCE not in result.stdout + result.stderr + redeploy.stdout


def test_expired_waiter_is_logged_before_redeploy(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    doc = json.loads(ledger.read_text())
    entered_at = time.time() - 31 * 60
    doc["queue_waiters"] = {"fly-0123456789abcdef": {
        "provider": "codex", "task_id": "ent_task", "owner": "owner",
        "entered_at": entered_at, "updated_at": entered_at}}
    ledger.write_text(json.dumps(doc))
    assert helper.count_in_flight(ledger, time.time()) == 0
    result, calls = _run_redeploy(tmp_path, ledger)
    assert "queued Fly wait(s) passed the 30-minute deploy bound" in result.stdout
    assert "kickstart" in calls


GRACE = helper.SETTLE_GRACE_SECONDS


def test_past_deadline_does_not_defer(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() - GRACE - 1, time.time() - 3600)
    assert helper.count_in_flight(ledger, time.time()) == 0
    result = _run_helper(ledger)
    assert result.returncode == 1
    assert result.stdout == ""
    # Only the live entry counts when the two are mixed.
    mixed = _ledger(tmp_path / "m.json", time.time() - GRACE - 1, time.time() + 600)
    assert helper.count_in_flight(mixed, time.time()) == 1


@pytest.mark.parametrize("content", [
    None,                                   # missing
    "{not json",                            # corrupt
    "[]",                                   # wrong shape
    json.dumps({"in_flight": []}),
])
def test_unreadable_or_invalid_reservation_map_is_unknown(tmp_path, content):
    ledger = tmp_path / "l.json"
    if content is not None:
        ledger.write_text(content)
    with pytest.raises(helper.QueueStateUnknown):
        helper.count_in_flight(ledger, time.time())
    result = _run_helper(ledger)
    assert result.returncode == 2 and result.stdout == "unknown\n"


@pytest.mark.parametrize("incomplete", [
    {"queue_waiters": []},
    {"owners": None},
    {"owners": []},
    {"queue_waiters": {"waiter": {
        "provider": "codex", "task_id": "ent_task", "owner": "absent",
        "entered_at": 1, "updated_at": 1}}},
])
def test_incomplete_ledger_defers_redeploy(tmp_path, incomplete):
    ledger = _ledger(tmp_path / "l.json")
    doc = json.loads(ledger.read_text())
    for key, value in incomplete.items():
        if value is None:
            doc.pop(key)
        else:
            doc[key] = value
    ledger.write_text(json.dumps(doc))
    with pytest.raises(helper.QueueStateUnknown):
        helper.count_in_flight(ledger, time.time())
    result = _run_helper(ledger)
    assert result.returncode == 2 and result.stdout == "unknown\n"
    redeploy, calls = _run_redeploy(tmp_path, ledger)
    assert "DEFERRED: Fly queue state unknown" in redeploy.stdout
    assert "merge --ff-only" not in calls
    assert "kickstart" not in calls


def test_ledger_without_queue_waiters_is_an_idle_ledger(tmp_path):
    """The runner omits an empty waiter map when it writes the ledger."""
    ledger = tmp_path / "l.json"
    ledger.write_text(json.dumps({"in_flight": {}, "owners": {}}))
    assert helper.count_in_flight(ledger, time.time()) == 0
    result, calls = _run_redeploy(tmp_path, ledger)
    assert "DEFERRED" not in result.stdout
    assert "git merge --ff-only origin/main" in calls


def test_complete_empty_ledger_allows_redeploy(tmp_path):
    ledger = tmp_path / "l.json"
    ledger.write_text(json.dumps({"in_flight": {}, "owners": {}, "queue_waiters": {}}))
    assert helper.count_in_flight(ledger, time.time()) == 0
    result, calls = _run_redeploy(tmp_path, ledger)
    assert "DEFERRED" not in result.stdout
    assert "git merge --ff-only origin/main" in calls
    assert calls.count("launchctl kickstart -k") == 3


@pytest.mark.parametrize("content", [
    json.dumps({"in_flight": {"a": "x"}, "owners": {}, "queue_waiters": {}}),
    json.dumps({"in_flight": {"a": {}}, "owners": {}, "queue_waiters": {}}),  # no deadline
    json.dumps({"in_flight": {"a": {"deadline": "soon"}}, "owners": {}, "queue_waiters": {}}),
    json.dumps({"in_flight": {"a": {"deadline": True}}, "owners": {}, "queue_waiters": {}}),
])
def test_unreadable_reservation_deadline_is_skipped(tmp_path, content):
    ledger = tmp_path / "l.json"
    if content is not None:
        ledger.write_text(content)
    assert helper.count_in_flight(ledger, time.time()) == 0
    result = _run_helper(ledger)
    assert result.returncode == 1
    assert result.stdout == ""


@pytest.mark.parametrize("waiter", [
    "bad", {"provider": None}, {"entered_at": None}, {"entered_at": True},
    {"entered_at": float("inf")},
    {"entered_at": time.time() + 3600},
])
def test_malformed_waiter_is_unknown(tmp_path, waiter):
    ledger = _ledger(tmp_path / "l.json")
    doc = json.loads(ledger.read_text())
    row = {"provider": "codex", "task_id": "ent_task", "owner": "owner",
           "entered_at": time.time(), "updated_at": time.time()}
    doc["queue_waiters"] = {"waiter": {**row, **waiter} if isinstance(waiter, dict) else waiter}
    ledger.write_text(json.dumps(doc))
    with pytest.raises(helper.QueueStateUnknown):
        helper.count_in_flight(ledger, time.time())


def test_waiter_missing_timestamp_is_unknown(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    doc = json.loads(ledger.read_text())
    doc["queue_waiters"] = {"waiter": {
        "provider": "codex", "task_id": "ent_task", "owner": "owner",
        "updated_at": time.time()}}
    ledger.write_text(json.dumps(doc))
    with pytest.raises(helper.QueueStateUnknown):
        helper.count_in_flight(ledger, time.time())


@pytest.mark.parametrize("state", ["unreadable", "invalid_reservations",
                                   "invalid_waiters", "malformed_waiter"])
def test_redeploy_defers_when_queue_state_is_unknown(tmp_path, state):
    ledger = _ledger(tmp_path / "l.json")
    if state == "unreadable":
        ledger.unlink()
        ledger.mkdir()
    else:
        doc = json.loads(ledger.read_text())
        if state == "invalid_reservations":
            doc["in_flight"] = []
        elif state == "invalid_waiters":
            doc["queue_waiters"] = []
        else:
            doc["queue_waiters"] = {"waiter": {
                "provider": "codex", "task_id": "ent_task", "owner": "owner",
                "entered_at": True, "updated_at": time.time()}}
        ledger.write_text(json.dumps(doc))
    result, calls = _run_redeploy(tmp_path, ledger)
    assert result.returncode == 0
    assert "DEFERRED: Fly queue state unknown" in result.stdout
    assert "merge --ff-only" not in calls
    assert "kickstart" not in calls


def test_prints_only_the_count(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    result = _run_helper(ledger)
    assert result.returncode == 0
    assert result.stdout == "1\n"
    assert FIXTURE_NONCE not in result.stdout + result.stderr
    assert "run-0" not in result.stdout + result.stderr


def test_ledger_path_matches_the_runner(monkeypatch, tmp_path):
    for p in (str(REPO_ROOT), str(APIS_DIR)):
        if p not in sys.path:
            monkeypatch.syspath_prepend(p)
    import fly_runner

    monkeypatch.delenv("APIS_FLY_LEDGER_FILE", raising=False)
    assert helper.ledger_path() == fly_runner.FlyConfig.from_env().ledger_path
    for value in (str(tmp_path / "x.json"), "~/elsewhere/ledger.json", "  "):
        monkeypatch.setenv("APIS_FLY_LEDGER_FILE", value)
        assert helper.ledger_path() == fly_runner.FlyConfig.from_env().ledger_path, value


def test_corrupt_numeric_deadline_preserves_live_reservation(tmp_path):
    ledger = tmp_path / "l.json"
    # Written as raw JSON: 10**400 is a valid JSON integer that float() rejects.
    ledger.write_text(
        '{"in_flight": {"bad": {"deadline": 1' + "0" * 400 + ', "lease_nonce": "%s"},'
        ' "live": {"deadline": %r, "lease_nonce": "%s"}}, "owners": {}, "queue_waiters": {}}'
        % (FIXTURE_NONCE, time.time() + 600, FIXTURE_NONCE))
    assert helper.count_in_flight(ledger, time.time()) == 1
    result = _run_helper(ledger)
    assert result.returncode == 0
    assert result.stdout == "1\n"
    assert result.stderr == ""
    redeploy, calls = _run_redeploy(tmp_path, ledger)
    assert "DEFERRED: 1 Fly job(s) running or queued" in redeploy.stdout
    assert "merge --ff-only" not in calls
    assert "kickstart" not in calls
    assert FIXTURE_NONCE not in redeploy.stdout + redeploy.stderr


def test_expired_reservation_within_grace_still_defers(tmp_path):
    # Expired four minutes ago: inside the five-minute settling grace.
    ledger = _ledger(tmp_path / "l.json", time.time() - 240)
    assert helper.count_in_flight(ledger, time.time()) == 1
    # An unconfirmed reservation counts on the same rule.
    data = json.loads(ledger.read_text())
    data["in_flight"]["run-0"]["unconfirmed"] = True
    ledger.write_text(json.dumps(data))
    assert helper.count_in_flight(ledger, time.time()) == 1
    result = _run_helper(ledger)
    assert result.returncode == 0 and result.stdout == "1\n"


def test_reservation_past_grace_does_not_defer(tmp_path):
    # Expired six minutes ago: past the five-minute settling grace.
    ledger = _ledger(tmp_path / "l.json", time.time() - 360)
    assert helper.count_in_flight(ledger, time.time()) == 0
    result = _run_helper(ledger)
    assert result.returncode == 1 and result.stdout == ""


def _lock_is_free(lock: Path) -> bool:
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a+") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return True


def test_lock_path_matches_the_runner(monkeypatch, tmp_path):
    for p in (str(REPO_ROOT), str(APIS_DIR)):
        if p not in sys.path:
            monkeypatch.syspath_prepend(p)
    import fly_runner

    ledger_file = tmp_path / "ledger.json"
    monkeypatch.setenv("APIS_FLY_LEDGER_FILE", str(ledger_file))
    config = fly_runner.FlyConfig.from_env()
    runner = fly_runner.FlyExecutor(config, client=object(),
                                  ledger=fly_runner.FlyLedger(config.ledger_path))
    lock = helper.admission_lock_path(helper.ledger_path())

    async def probe() -> bool:
        async with runner._admission():
            return _lock_is_free(lock)

    # While the runner holds admission, the helper's lock file is the locked one.
    assert asyncio.run(probe()) is False
    assert _lock_is_free(lock)


def test_hold_reports_busy_while_admission_is_held(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    lock = helper.admission_lock_path(ledger)
    env = {**os.environ, "APIS_FLY_LEDGER_FILE": str(ledger)}
    with open(lock, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        result = subprocess.run(
            [sys.executable, str(HELPER), "--hold", str(os.getpid()), "--wait", "0.3"],
            env=env, capture_output=True, text=True, timeout=60)
    assert result.stdout == "busy\n"
    assert _lock_is_free(lock)


def test_hold_releases_when_its_parent_dies(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    lock = helper.admission_lock_path(ledger)
    env = {**os.environ, "APIS_FLY_LEDGER_FILE": str(ledger)}
    parent = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE)
    holder = subprocess.Popen([sys.executable, str(HELPER), "--hold", str(parent.pid)],
                              env=env, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline() == "ok 0\n"
        assert not _lock_is_free(lock)
        parent.stdin.close()
        parent.wait(timeout=30)
        holder.wait(timeout=30)
        assert _lock_is_free(lock)
    finally:
        for proc in (parent, holder):
            if proc.poll() is None:
                proc.kill()


# --- shell-level: the redeploy script's deferral branch ---------------------

# The merge and kickstart stubs record whether a non-blocking flock on the
# admission lock is refused at that moment, i.e. whether a Fly launch could
# reserve while the checkout is updated and the daemons restart.
_PROBE = (
    '"$PROBE_PY" -c \'import fcntl,sys\n'
    'f=open(sys.argv[1],"a+")\n'
    'try:\n fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB); print("acquired")\n'
    'except BlockingIOError:\n print("refused")\' "$ADMISSION_LOCK"'
)

_GIT_STUB = """#!/bin/bash
echo "git $*" >> "$CALLS"
case "$1" in
  rev-parse)
    for a in "$@"; do last="$a"; done
    if [ "$last" = "HEAD" ] || [ -n "${SAME_HEAD:-}" ]; then echo aaaaaaa; else echo bbbbbbb; fi ;;
  merge)
    echo "admission during merge: $(%s)" >> "$CALLS"
    [ -n "${MERGE_DELAY:-}" ] && sleep "$MERGE_DELAY" >/dev/null 2>&1
    exit "${MERGE_RC:-0}" ;;
  diff)
    exit "${DIFF_RC:-0}" ;;
  merge-base)
    exit "${MERGE_BASE_RC:-0}" ;;
esac
exit 0
""" % _PROBE

# Kills only the holder started for the given redeploy-script pid.
_KILL_HOLDER_PY = (
    "import os,signal,subprocess,sys\n"
    "want='fly_jobs_in_flight.py --hold '+sys.argv[1]\n"
    "killed=0\n"
    "for line in subprocess.run(['ps','-ax','-o','pid=,command='],capture_output=True,text=True).stdout.splitlines():\n"
    "    pid,_,cmd=line.strip().partition(' ')\n"
    "    if want in cmd: os.kill(int(pid),signal.SIGKILL); killed+=1\n"
    "sys.exit(0 if killed else 3)\n"
)

_LAUNCHCTL_STUB = """#!/bin/bash
echo "launchctl $*" >> "$CALLS"
echo "admission during kickstart: $(%s)" >> "$CALLS"
if [ -n "${KILL_HOLDER_ON_KICKSTART:-}" ]; then
  # $PPID is the redeploy script.
  "$PROBE_PY" "$KILL_HOLDER_PY" "$PPID" || echo "HOLDER NOT KILLED" >> "$CALLS"
  sleep 0.5
fi
if [ -n "${FAIL_GUI_KILL_HOLDER:-}" ]; then
  case "$3" in gui/*)
    "$PROBE_PY" "$KILL_HOLDER_PY" "$PPID" || echo "HOLDER NOT KILLED" >> "$CALLS"
    sleep 0.5
    exit 1 ;;
  esac
fi
if [ -n "${TERM_PARENT_ON_KICKSTART:-}" ]; then
  kill -TERM $PPID; sleep 0.5
fi
exit 0
""" % _PROBE


def _setup_redeploy(tmp_path: Path, ledger: Path, *, extra_stubs=()) -> tuple[dict, Path]:
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    for name, body in (("git", _GIT_STUB), ("launchctl", _LAUNCHCTL_STUB), *extra_stubs):
        (stubs / name).write_text(body)
        (stubs / name).chmod(0o755)
    rc = tmp_path / "rc"
    (rc / ".venv" / "bin").mkdir(parents=True, exist_ok=True)
    (rc / ".venv" / "bin" / "python3").write_text("#!/bin/sh\nexit 0\n")
    (rc / ".venv" / "bin" / "python3").chmod(0o755)
    (rc / "execution" / "scripts").mkdir(parents=True, exist_ok=True)
    (rc / "execution" / "scripts" / "daemon-requirements.txt").write_text("x\n")
    (rc / ".venv" / "bin" / "pip").write_text(
        '#!/bin/sh\necho "pip $*" >> "$CALLS"\n[ -n "${PIP_DELAY:-}" ] && sleep "$PIP_DELAY" >/dev/null 2>&1\n[ -n "${PIP_FAIL:-}" ] && exit 1\nexit 0\n')
    (rc / ".venv" / "bin" / "pip").chmod(0o755)
    (tmp_path / "kill_holder.py").write_text(_KILL_HOLDER_PY)
    calls = tmp_path / "calls.log"
    calls.write_text("")
    env = {**os.environ, "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
           "CALLS": str(calls), "RC_DIR": str(rc),
           "KILL_HOLDER_PY": str(tmp_path / "kill_holder.py"), "PROBE_PY": sys.executable,
           "ADMISSION_LOCK": str(helper.admission_lock_path(ledger)),
           "LOCK_DIR": str(tmp_path / "lock.d"), "APIS_FLY_LEDGER_FILE": str(ledger)}
    return env, calls


def _invoke(env: dict, calls: Path) -> tuple[subprocess.CompletedProcess, str]:
    calls.write_text("")
    result = subprocess.run(["/bin/bash", str(REDEPLOY)], env=env, capture_output=True,
                            text=True, timeout=120)
    return result, calls.read_text()


def _run_redeploy(tmp_path: Path, ledger: Path, **kw) -> tuple[subprocess.CompletedProcess, str]:
    return _invoke(*_setup_redeploy(tmp_path, ledger, **kw))


def test_redeploy_defers_while_a_fly_job_is_in_flight(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    result, calls = _run_redeploy(tmp_path, ledger)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEFERRED: 1 Fly job(s) running or queued" in result.stdout
    assert "merge --ff-only" not in calls
    assert "kickstart" not in calls
    marker = helper.drain_path(ledger)
    assert json.loads(marker.read_text())["target"] == "bbbbbbb"
    assert FIXTURE_NONCE not in result.stdout + result.stderr


def test_redeploy_refuses_deferral_when_marker_write_fails(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    helper.drain_path(ledger).mkdir()
    result, calls = _run_redeploy(tmp_path, ledger)
    assert result.returncode != 0
    assert "could not write Fly deploy drain marker" in result.stdout
    assert "merge --ff-only" not in calls and "kickstart" not in calls


def test_deferred_marker_is_published_while_admission_is_locked(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    lock = helper.admission_lock_path(ledger)
    env, calls = _setup_redeploy(tmp_path, ledger)
    with open(lock, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        proc = subprocess.Popen(["/bin/bash", str(REDEPLOY)], env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(0.2)
            assert not helper.drain_path(ledger).exists()
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            output, error = proc.communicate(timeout=120)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    assert proc.returncode == 0, output + error
    assert helper.drain_path(ledger).exists()
    assert "DEFERRED" in output


def test_marker_writer_waits_for_launch_between_check_and_reservation(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    lock = helper.admission_lock_path(ledger)
    env = {**os.environ, "APIS_FLY_LEDGER_FILE": str(ledger)}
    with open(lock, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        # A launch has checked the old marker and is about to reserve.
        assert not helper.drain_path(ledger).exists()
        writer = subprocess.Popen([sys.executable, str(HELPER), "--write-drain", "new-head"],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            time.sleep(0.2)
            assert not helper.drain_path(ledger).exists()
            _ledger(ledger, time.time() + 600)  # reservation under the same lock
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            _, error = writer.communicate(timeout=30)
        finally:
            if writer.poll() is None:
                writer.kill()
                writer.communicate()
    assert writer.returncode == 0, error
    assert helper.drain_active(ledger, time.time())
    assert helper.count_in_flight(ledger, time.time()) == 1


def test_redeploy_proceeds_when_no_fly_job_is_in_flight(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() - 3600)
    result, calls = _run_redeploy(tmp_path, ledger)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEFERRED" not in result.stdout
    assert "git merge --ff-only origin/main" in calls
    assert calls.count("launchctl kickstart -k") == 3


def test_redeploy_defers_when_the_ledger_is_missing(tmp_path):
    ledger = tmp_path / "absent.json"
    result, calls = _run_redeploy(tmp_path, ledger)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEFERRED: Fly queue state unknown" in result.stdout
    assert "fly_jobs_in_flight.py init-empty-ledger" in result.stdout
    assert "git merge --ff-only origin/main" not in calls
    assert "launchctl kickstart -k" not in calls
    held = subprocess.run([sys.executable, str(HELPER), "--hold", str(os.getpid())],
                          env={**os.environ, "APIS_FLY_LEDGER_FILE": str(ledger)},
                          capture_output=True, text=True, timeout=30)
    assert held.returncode != 0 and held.stdout == "unknown\n"


def test_init_empty_ledger_creates_once_and_allows_redeploy(tmp_path):
    ledger = tmp_path / "absent.json"
    env = {**os.environ, "APIS_FLY_LEDGER_FILE": str(ledger)}
    command = [sys.executable, str(HELPER), "init-empty-ledger"]
    first = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
    assert first.returncode == 0, first.stderr
    assert "Created and verified an empty Fly ledger" in first.stdout
    document = json.loads(ledger.read_text())
    assert set(document) == {"month", "day", "spend_usd", "launches_today",
                             "local_fallbacks", "in_flight", "owners", "queue_waiters"}
    assert document["in_flight"] == {} and document["owners"] == {}
    assert document["queue_waiters"] == {}
    assert document["spend_usd"] == 0.0
    assert document["launches_today"] == document["local_fallbacks"] == 0
    assert helper.count_in_flight(ledger, time.time()) == 0
    second = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
    assert second.returncode != 0
    assert "refused to overwrite" in second.stderr
    assert json.loads(ledger.read_text()) == document
    redeploy, calls = _run_redeploy(tmp_path, ledger)
    assert redeploy.returncode == 0, redeploy.stdout + redeploy.stderr
    assert "DEFERRED" not in redeploy.stdout
    assert "git merge --ff-only origin/main" in calls
    assert calls.count("launchctl kickstart -k") == 3


def test_init_empty_ledger_refuses_existing_content(tmp_path):
    ledger = tmp_path / "l.json"
    original = _ledger(ledger, time.time() + 600).read_bytes()
    env = {**os.environ, "APIS_FLY_LEDGER_FILE": str(ledger)}
    result = subprocess.run([sys.executable, str(HELPER), "init-empty-ledger"],
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert ledger.read_bytes() == original
    assert helper.count_in_flight(ledger, time.time()) == 1


def test_redeploy_prevents_new_fly_admission_after_empty_snapshot(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    result, calls = _run_redeploy(tmp_path, ledger)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "git merge --ff-only origin/main" in calls
    assert "admission during merge: refused" in calls
    assert calls.count("admission during kickstart: refused") == 3
    assert "acquired" not in calls
    assert _lock_is_free(helper.admission_lock_path(ledger))


def test_deferred_run_releases_the_admission_lock(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    result, calls = _run_redeploy(tmp_path, ledger)
    assert "DEFERRED: 1 Fly job(s) running or queued" in result.stdout
    assert "merge" not in calls
    assert _lock_is_free(helper.admission_lock_path(ledger))


def test_redeploy_retries_after_deferred_job_finishes(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    env, calls_file = _setup_redeploy(tmp_path, ledger)
    first, first_calls = _invoke(env, calls_file)
    assert "DEFERRED: 1 Fly job(s) running or queued" in first.stdout
    assert "merge --ff-only" not in first_calls and "kickstart" not in first_calls
    _ledger(ledger)  # the job finished: its reservation is released
    second, second_calls = _invoke(env, calls_file)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "DEFERRED" not in second.stdout
    assert "git merge --ff-only origin/main" in second_calls
    assert second_calls.count("launchctl kickstart -k") == 3
    assert not helper.drain_path(ledger).exists()


def test_current_checkout_clears_old_drain_without_restart(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    env, calls_file = _setup_redeploy(tmp_path, ledger)
    helper.drain_path(ledger).write_text(json.dumps({"written_at": time.time(),
                                                    "target": "bbbbbbb"}))
    env["SAME_HEAD"] = "1"
    result, calls = _invoke(env, calls_file)
    assert result.returncode == 0
    assert "kickstart" not in calls
    assert not helper.drain_path(ledger).exists()


def test_expired_same_target_drain_keeps_its_original_bound(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    marker = helper.drain_path(ledger)
    original = time.time() - 5401
    marker.write_text(json.dumps({"written_at": original,
                                  "target": "bbbbbbb"}))
    for _ in range(2):
        result, _ = _run_redeploy(tmp_path, ledger)
        assert "DEFERRED" in result.stdout
        assert helper.read_drain(ledger, time.time()) == "expired"
        assert json.loads(marker.read_text())["written_at"] == original
        assert not helper.drain_active(ledger, time.time())


def test_active_same_target_drain_keeps_original_timestamp(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    marker = helper.drain_path(ledger)
    original = time.time() - 60
    marker.write_text(json.dumps({"written_at": original, "target": "bbbbbbb"}))
    for _ in range(2):
        result, _ = _run_redeploy(tmp_path, ledger)
        assert "DEFERRED" in result.stdout
        assert helper.read_drain(ledger, time.time()) == "active"
        assert json.loads(marker.read_text())["written_at"] == original


def test_redeploy_refuses_to_deploy_over_an_unreadable_marker_with_no_job_in_flight(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() - 3600)
    helper.drain_path(ledger).mkdir()
    result, calls = _run_redeploy(tmp_path, ledger)
    assert result.returncode != 0
    assert "cannot be read" in result.stdout
    assert "DEPLOYED" not in result.stdout
    assert "merge --ff-only" not in calls and "kickstart" not in calls


def _read_only_ledger_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "ledger-dir"
    directory.mkdir()
    ledger = _ledger(directory / "l.json", time.time() - 3600)
    helper.admission_lock_path(ledger).touch()
    helper.drain_path(ledger).write_text(json.dumps({"written_at": time.time() - 60,
                                                     "target": "bbbbbbb"}))
    directory.chmod(0o555)  # the marker is readable but cannot be removed
    return ledger


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_failed_marker_clear_after_deploy_is_unsuccessful_and_named(tmp_path):
    ledger = _read_only_ledger_dir(tmp_path)
    try:
        result, calls = _run_redeploy(tmp_path, ledger)
    finally:
        ledger.parent.chmod(0o755)
    assert result.returncode != 0
    assert "could not be cleared" in result.stdout
    assert "DEPLOYED: all daemons" not in result.stdout
    assert calls.count("launchctl kickstart -k") == 3  # the deploy itself did run


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_failed_marker_clear_on_the_current_checkout_is_unsuccessful_and_named(tmp_path):
    ledger = _read_only_ledger_dir(tmp_path)
    env, calls_file = _setup_redeploy(tmp_path, ledger)
    env["SAME_HEAD"] = "1"
    try:
        result, calls = _invoke(env, calls_file)
    finally:
        ledger.parent.chmod(0o755)
    assert result.returncode != 0
    assert "could not clear the Fly deploy drain marker" in result.stdout
    assert "nothing to do" not in result.stdout


def test_expired_drain_for_new_target_starts_new_window(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    marker = helper.drain_path(ledger)
    original = time.time() - 5401
    marker.write_text(json.dumps({"written_at": original, "target": "old-head"}))
    helper.write_drain(ledger, "old-head")
    assert json.loads(marker.read_text())["written_at"] == original
    helper.write_drain(ledger, "new-head")
    row = json.loads(marker.read_text())
    assert row["target"] == "new-head"
    assert row["written_at"] > original
    assert helper.read_drain(ledger, time.time(), target="new-head") == "active"


@pytest.mark.parametrize("written", [True, float("nan"), float("inf"),
                                     "yesterday", -1, 0, "future"])
def test_invalid_same_target_marker_is_replaced(tmp_path, written):
    ledger = _ledger(tmp_path / "l.json")
    marker = helper.drain_path(ledger)
    value = time.time() + 60 if written == "future" else written
    marker.write_text(json.dumps({"written_at": value, "target": "new-head"}))
    helper.write_drain(ledger, "new-head")
    row = json.loads(marker.read_text())
    assert row["target"] == "new-head"
    assert isinstance(row["written_at"], float)
    assert helper.drain_active(ledger, time.time())


def test_drain_marker_does_not_change_running_reservations(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    before = ledger.read_bytes()
    helper.write_drain(ledger, "new-head")
    assert ledger.read_bytes() == before
    assert helper.count_in_flight(ledger, time.time()) == 1
    assert helper.drain_active(ledger, time.time())


def test_invalid_drain_marker_state_is_unknown(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    marker = helper.drain_path(ledger)
    for contents in ("{broken", "[]", '{"written_at": true, "target": "x"}'):
        marker.write_text(contents)
        with pytest.raises(helper.DrainStateUnknown):
            helper.drain_active(ledger, time.time())


def test_deeply_nested_drain_marker_is_unknown_not_a_crash(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    helper.drain_path(ledger).write_text("[" * 200000)
    with pytest.raises(helper.DrainStateUnknown):
        helper.drain_active(ledger, time.time())


def test_hold_replaces_a_deeply_nested_marker_and_still_replies(tmp_path):
    # Before the fix the parser's RecursionError escaped the holder, which then
    # exited without printing a reply, and the redeploy script's default branch
    # deployed without the in-flight check.
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    helper.drain_path(ledger).write_text("[" * 200000)
    env = {**os.environ, "APIS_FLY_LEDGER_FILE": str(ledger)}
    proc = subprocess.Popen(
        [sys.executable, str(HELPER), "--hold", str(os.getpid()), "--wait", "5",
         "--target", "new-head"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline() == "ok 1\n"
        row = json.loads(helper.drain_path(ledger).read_text())
        assert row["target"] == "new-head"
    finally:
        proc.terminate()
        proc.wait(timeout=30)


def test_redeploy_defers_when_holder_reply_is_unrecognized(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    broken = ("python3", "#!/bin/sh\nprintf 'ok 1junk\\n'\n")
    result, calls = _run_redeploy(tmp_path, ledger, extra_stubs=(broken,))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "DEFERRED: Fly queue state unknown" in result.stdout
    assert "merge --ff-only" not in calls
    assert "kickstart" not in calls
    assert FIXTURE_NONCE not in result.stdout + result.stderr


def test_redeploy_defers_when_holder_cannot_start(tmp_path):
    ledger = _ledger(tmp_path / "l.json", time.time() + 600)
    result, calls = _run_redeploy(tmp_path, ledger,
                                  extra_stubs=(("python3", "#!/bin/sh\nexit 1\n"),))
    assert result.returncode == 0
    assert "DEFERRED: Fly queue state unknown" in result.stdout
    assert "merge --ff-only" not in calls
    assert "kickstart" not in calls


# --- the holder ends the deploy before it releases the lock ----------------

def _wait_lock_free(lock: Path, seconds: float = 15) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if _lock_is_free(lock):
            return True
        time.sleep(0.1)
    return _lock_is_free(lock)


def test_redeploy_does_not_restart_after_admission_holder_expires(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    lock = helper.admission_lock_path(ledger)
    env, calls_file = _setup_redeploy(tmp_path, ledger)
    # Holder limit shortened to 2s; the dependency refresh (after the
    # fast-forward) outlasts it.
    env.update({"APIS_FLY_HOLD_LIMIT_SECONDS": "2", "DIFF_RC": "1", "PIP_DELAY": "6"})
    calls_file.write_text("")
    out = tmp_path / "out.log"
    with open(out, "w") as fh:
        proc = subprocess.Popen(["/bin/bash", str(REDEPLOY)], env=env, stdout=fh,
                                stderr=subprocess.STDOUT, text=True)
        proc.wait(timeout=60)
    exited = time.monotonic()
    stdout = out.read_text()
    # The holder ended the script (SIGTERM) before it released the lock.
    assert proc.returncode != 0, stdout
    # The script is gone but the holder is still in its settle: lock still held.
    assert not _lock_is_free(lock)
    assert _wait_lock_free(lock)
    # Released only after the settle (KICKSTART_SETTLE_SECONDS, 5s) had passed.
    assert time.monotonic() - exited >= helper.KICKSTART_SETTLE_SECONDS - 1.0
    calls = calls_file.read_text()
    assert "kickstart" not in calls
    assert "DEPLOY DID NOT FINISH" in stdout
    assert "may be on mixed builds" in stdout
    assert "still on the old build" not in stdout
    assert "DEPLOYED" not in stdout
    time.sleep(1)
    assert "kickstart" not in calls_file.read_text()


def test_hold_limit_override_can_only_shorten_the_limit():
    prod = float(helper.HOLD_LIMIT_SECONDS)
    for bad in ("0", "-1", "inf", "nan", "abc", "", str(helper.HOLD_LIMIT_SECONDS),
                str(helper.HOLD_LIMIT_SECONDS * 10)):
        assert helper.hold_limit({helper.HOLD_LIMIT_ENV: bad}) == prod, bad
    assert helper.hold_limit({}) == prod
    assert helper.hold_limit({helper.HOLD_LIMIT_ENV: "2"}) == 2.0


def test_holder_signals_only_its_own_parent(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    env = {**os.environ, "APIS_FLY_LEDGER_FILE": str(ledger),
           "APIS_FLY_HOLD_LIMIT_SECONDS": "1"}
    # A bystander that is NOT the holder's parent must never be signalled.
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        holder = subprocess.Popen(
            [sys.executable, str(HELPER), "--hold", str(bystander.pid)],
            env=env, stdout=subprocess.PIPE, text=True)
        assert holder.stdout.readline() == "ok 0\n"
        holder.wait(timeout=30)  # limit reached; bystander is not its parent
        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()


def test_holder_death_stops_further_restarts(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    env, calls_file = _setup_redeploy(tmp_path, ledger)
    env["KILL_HOLDER_ON_KICKSTART"] = "1"
    result, calls = _invoke(env, calls_file)
    assert result.returncode != 0, result.stdout + result.stderr
    assert calls.count("launchctl kickstart -k") == 1
    assert "HOLDER NOT KILLED" not in calls  # the injector really killed it
    assert "Fly admission holder is gone" in result.stdout
    assert "DEPLOY DID NOT FINISH" in result.stdout
    assert "may be on mixed builds" in result.stdout
    assert "still on the old build" not in result.stdout  # Apis was restarted
    assert _wait_lock_free(helper.admission_lock_path(ledger))


def test_holder_death_during_failed_gui_attempt_blocks_user_domain_kickstart(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    env, calls_file = _setup_redeploy(tmp_path, ledger)
    env["FAIL_GUI_KILL_HOLDER"] = "1"
    result, calls = _invoke(env, calls_file)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "HOLDER NOT KILLED" not in calls  # the injector really killed it
    assert "kickstart -k gui/" in calls  # the failed GUI attempt happened
    assert "kickstart -k user/" not in calls  # the fallback did not restart
    assert "Fly admission holder is gone" in result.stdout
    assert _wait_lock_free(helper.admission_lock_path(ledger))


def test_end_parent_stops_signalling_once_pid_is_no_longer_its_parent(monkeypatch):
    sent = []
    states = iter([True])  # still our parent only at entry; gone after SIGTERM
    monkeypatch.setattr(helper, "_is_my_parent", lambda _p: next(states, False))
    monkeypatch.setattr(helper, "_parent_alive", lambda _p: True)  # a reused pid
    monkeypatch.setattr(helper.os, "kill", lambda pid, sig: sent.append(sig))
    monkeypatch.setattr(helper, "PARENT_TERM_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(helper, "KICKSTART_SETTLE_SECONDS", 0)
    helper._end_parent(12345)
    assert sent == [helper.signal.SIGTERM]


def test_failed_merge_releases_admission_lock(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    env, calls_file = _setup_redeploy(tmp_path, ledger)
    env["MERGE_RC"] = "1"
    result, calls = _invoke(env, calls_file)
    assert result.returncode == 1
    assert "fast-forward merge failed" in result.stdout
    assert "kickstart" not in calls
    assert _wait_lock_free(helper.admission_lock_path(ledger))


def test_failed_dependency_install_releases_admission_lock(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    env, calls_file = _setup_redeploy(tmp_path, ledger)
    env.update({"DIFF_RC": "1", "PIP_FAIL": "1"})
    result, _calls = _invoke(env, calls_file)
    assert result.returncode == 1
    assert _wait_lock_free(helper.admission_lock_path(ledger))


def test_killed_redeploy_releases_admission_lock(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    env, calls_file = _setup_redeploy(tmp_path, ledger)
    env["TERM_PARENT_ON_KICKSTART"] = "1"  # the stub SIGTERMs the script
    result, calls = _invoke(env, calls_file)
    assert result.returncode != 0
    assert calls.count("launchctl kickstart -k") == 1
    assert "DEPLOY DID NOT FINISH" in result.stdout
    assert _wait_lock_free(helper.admission_lock_path(ledger))


def test_diverged_checkout_refuses_deploy_and_releases_admission_lock(tmp_path):
    ledger = _ledger(tmp_path / "l.json")
    env, calls_file = _setup_redeploy(tmp_path, ledger)
    env["MERGE_BASE_RC"] = "1"  # HEAD is not an ancestor of origin: diverged
    result, calls = _invoke(env, calls_file)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "diverged" in result.stdout
    assert "merge --ff-only" not in calls
    assert "kickstart" not in calls
    assert _wait_lock_free(helper.admission_lock_path(ledger))
