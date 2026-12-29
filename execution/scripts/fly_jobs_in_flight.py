#!/usr/bin/env python3
"""Is a Fly job genuinely in flight? Used to defer the daemon redeploy.

A Fly job started by Apis is awaited by that Apis process, so restarting Apis
(``redeploy_daemons_from_main.sh`` runs ``launchctl kickstart -k``) orphans the
job: nothing is left to read its result and the task stays ``executing``.

Exit 0 and print the count when at least one ``in_flight`` reservation is live
(its ``deadline`` plus ``SETTLE_GRACE_SECONDS`` is ahead) or a ``queue_waiters``
entry is within its 30-minute deploy bound; exit 1 if none count, or exit 2
and print ``unknown`` if the queue state cannot be read.

``--hold`` is the form the redeploy script uses. It takes the Fly runner's own
admission lock (``<ledger>.admission.lock``, the exclusive ``flock`` that
``FlyExecutor._admission`` takes before any reservation), counts while holding
it, prints ONE line (``ok <count>``, ``busy``, or ``unknown``), and keeps the lock until it
is sent SIGTERM, its parent dies, or ``HOLD_LIMIT_SECONDS`` passes. While it
holds the lock no launch can reserve, so the count stays true from the check
to the restart. The lock dies with the holder process.

When the limit is reached the holder does not simply let go: a deploy that
outlived the lock could restart Apis over a job admitted after the release.
This ordering covers the holder's own limit. (A holder killed from outside is
only caught, best effort, by the script's liveness check before each kickstart,
which can race.) It
first ends its parent (SIGTERM, then SIGKILL after ``PARENT_TERM_WAIT_SECONDS``),
waits ``KICKSTART_SETTLE_SECONDS`` (a fixed allowance for a ``launchctl
kickstart`` the parent had already started, not proof that it has finished),
and only then exits. It signals only the pid it was given, and
only while that process is still its parent.

Prints only the count, never ledger contents: entries hold internal tokens.

An absent or unreadable ledger or malformed queue state reports unknown and defers the
restart. An entry with no readable reservation deadline is skipped; an entry
past its deadline plus the grace does not defer either.

``init-empty-ledger`` explicitly creates a complete empty dispatcher ledger
for a host that has never used Fly; it refuses to replace any existing path.

Standard library only, so the redeploy script can run it with any python3;
the ledger path is resolved the same way as ``FlyConfig.from_env`` in
``execution/daemons/apis/fly_runner.py`` (a test holds the two equal).
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import signal
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

LEDGER_ENV = "APIS_FLY_LEDGER_FILE"
DRAIN_MAX_SECONDS_ENV = "APIS_FLY_DEPLOY_DRAIN_MAX_SECONDS"
DEFAULT_DRAIN_MAX_SECONDS = 90 * 60

# A run whose deadline has passed may still be collecting its last answer and
# settling its result (confirming termination, charging runtime, releasing the
# reservation). Restarting Apis then would orphan that settlement, so a
# reservation keeps counting this long past its deadline. Still bounded, so a
# stuck entry cannot hold deploys forever.
SETTLE_GRACE_SECONDS = 300

# How long --hold waits for the admission lock before reporting ``busy``. The
# lock is held only briefly by admission or the reaper; failing to get it in
# this time defers the deploy to the next run rather than waiting forever.
LOCK_WAIT_SECONDS = 60.0

# The longest --hold keeps the lock, whatever happens to its parent: admission
# never stays blocked longer than this even if release is never sent.
HOLD_LIMIT_SECONDS = 15 * 60

# Test-only override of the limit. It can only SHORTEN the limit: a value that
# is not a number, not finite, not above zero, or not below the production
# limit is ignored, so it can never disable or lengthen the bound.
HOLD_LIMIT_ENV = "APIS_FLY_HOLD_LIMIT_SECONDS"

# At the limit: how long the parent gets to exit after SIGTERM before SIGKILL,
# and how long to wait afterwards so a kickstart it had begun can finish.
PARENT_TERM_WAIT_SECONDS = 30.0
KICKSTART_SETTLE_SECONDS = 5.0

_POLL_SECONDS = 0.05


class QueueStateUnknown(Exception):
    """The ledger cannot establish whether a restart is safe."""


def ledger_path(env: dict | None = None) -> Path:
    """The Fly runner ledger path, resolved exactly as ``FlyConfig.from_env``."""
    env = os.environ if env is None else env
    override = env.get(LEDGER_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "ateles" / "fly-runner-ledger.json"


def admission_lock_path(ledger: Path) -> Path:
    """The admission lock file, named exactly as ``FlyExecutor._admission``."""
    ledger = Path(ledger)
    return ledger.with_name(ledger.name + ".admission.lock")


def drain_path(ledger: Path) -> Path:
    return Path(ledger).with_name(Path(ledger).name + ".deploy-drain.json")


def drain_max_seconds(env: dict | None = None) -> float:
    env = os.environ if env is None else env
    try:
        value = float(env.get(DRAIN_MAX_SECONDS_ENV, DEFAULT_DRAIN_MAX_SECONDS))
    except (TypeError, ValueError):
        return float(DEFAULT_DRAIN_MAX_SECONDS)
    return value if math.isfinite(value) and value > 0 else float(DEFAULT_DRAIN_MAX_SECONDS)


class DrainStateUnknown(Exception):
    """The marker exists, but its admission meaning cannot be determined."""


class DrainUnreadable(DrainStateUnknown):
    """An existing marker could not be read."""


def marker_state(row: object, now: float, maximum: float,
                 target: str | None = None) -> str:
    """Classify one marker for both admission and same-target reuse."""
    if not isinstance(row, dict):
        return "unknown"
    written = row.get("written_at")
    saved_target = row.get("target")
    if (isinstance(written, bool) or not isinstance(written, (int, float))
            or not isinstance(saved_target, str) or not saved_target):
        return "unknown"
    try:
        age = now - written
        if not math.isfinite(written) or written <= 0 or not math.isfinite(age) or age < 0:
            return "unknown"
    except (OverflowError, TypeError, ValueError):
        return "unknown"
    if target is not None and saved_target != target:
        return "other_target"
    if age >= maximum:
        return "expired"
    return "active"


def read_drain(ledger: Path, now: float, maximum: float | None = None,
               target: str | None = None) -> str:
    path = drain_path(ledger)
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path.is_symlink():
            raise DrainUnreadable("deploy drain marker unreadable") from None
        return "absent"
    except (OSError, UnicodeError) as exc:
        raise DrainUnreadable("deploy drain marker unreadable") from exc
    try:
        row = json.loads(content)
    except (ValueError, TypeError, RecursionError) as exc:
        raise DrainStateUnknown("deploy drain marker malformed") from exc
    state = marker_state(row, now, drain_max_seconds() if maximum is None else maximum,
                         target)
    if state == "unknown":
        raise DrainStateUnknown("deploy drain marker malformed")
    return state


def drain_active(ledger: Path, now: float) -> bool:
    return read_drain(ledger, now) == "active"


@contextlib.contextmanager
def _marker_lock(ledger: Path):
    path = admission_lock_path(ledger)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as file:
        fcntl.flock(file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def _write_drain_locked(ledger: Path, target: str) -> None:
    path = drain_path(ledger)
    try:
        if read_drain(ledger, time.time(), target=target) in ("active", "expired"):
            return
    except DrainUnreadable:
        raise
    except DrainStateUnknown:
        # A malformed marker cannot be reused; replace it under the lock.
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=path.name + ".", delete=False) as file:
            name = file.name
            json.dump({"written_at": time.time(), "target": target}, file)
        os.replace(name, path)
    finally:
        if name is not None and os.path.exists(name):
            os.unlink(name)


def write_drain(ledger: Path, target: str) -> None:
    with _marker_lock(ledger):
        _write_drain_locked(ledger, target)


def clear_drain(ledger: Path) -> None:
    with _marker_lock(ledger):
        drain_path(ledger).unlink(missing_ok=True)


def init_empty_ledger(ledger: Path) -> None:
    """Publish a new, empty dispatcher ledger; refuse any existing path."""
    ledger = Path(ledger)
    with _marker_lock(ledger):
        # The dispatcher takes this lock for ledger writes. Keep the same lock
        # order as admission: admission first, ledger second.
        with open(ledger.with_name(ledger.name + ".lock"), "a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            now = datetime.now(timezone.utc)
            data = {"month": now.strftime("%Y-%m"), "day": now.strftime("%Y-%m-%d"),
                    "spend_usd": 0.0, "launches_today": 0, "local_fallbacks": 0,
                    "in_flight": {}, "owners": {}, "queue_waiters": {}}
            name = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                                 dir=ledger.parent, prefix=ledger.name + ".",
                                                 delete=False) as file:
                    name = file.name
                    os.chmod(name, 0o600)
                    json.dump(data, file, sort_keys=True, indent=1, allow_nan=False)
                    file.flush()
                    os.fsync(file.fileno())
                # link is an atomic no-replace publish on the same filesystem.
                # os.rename/os.replace could overwrite a ledger created meanwhile.
                os.link(name, ledger)
                directory = os.open(ledger.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
                if count_in_flight(ledger, time.time()) != 0:
                    raise QueueStateUnknown("initialized ledger readback was not empty")
            finally:
                if name is not None:
                    os.unlink(name)


def _live(entry: object, now: float) -> bool:
    """One reservation still counts. Any unusable deadline is skipped, never
    raised: one corrupt entry must not stop a live one from counting."""
    if not isinstance(entry, dict):
        return False
    deadline = entry.get("deadline")
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
        return False
    try:
        # float() of a huge JSON integer (e.g. 10**400) raises OverflowError.
        value = float(deadline)
        return math.isfinite(value) and value + SETTLE_GRACE_SECONDS > now
    except (OverflowError, ValueError):
        return False


def count_in_flight(path: Path, now: float) -> int:
    """Live reservations and queued waiters; raise on unknown queue state.

    A queued waiter belongs to the dispatcher process too. The deploy must
    wait for it just as it waits for a running reservation. Old waiters cease
    holding the deploy after the bounded queue wait.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        raise QueueStateUnknown("ledger unreadable") from exc
    if not isinstance(data, dict):
        raise QueueStateUnknown("ledger malformed")
    entries = data.get("in_flight")
    # The runner's ledger writer omits an empty `queue_waiters` map (see
    # `document()` in fly_runner.py), so an absent key is the normal idle state;
    # `in_flight` and `owners` are always written and are required below.
    waiters = data["queue_waiters"] if "queue_waiters" in data else {}
    owners = data.get("owners")
    if not isinstance(entries, dict):
        raise QueueStateUnknown("reservation map malformed")
    running = sum(1 for entry in entries.values() if _live(entry, now))
    if not isinstance(waiters, dict):
        raise QueueStateUnknown("waiter map malformed")
    if not isinstance(owners, dict):
        raise QueueStateUnknown("owner map malformed")
    queued = 0
    for key, row in waiters.items():
        if (not isinstance(key, str) or not key or not isinstance(row, dict)
                or not {"provider", "task_id", "owner", "entered_at", "updated_at"} <= row.keys()
                or row.keys() - {"provider", "task_id", "owner", "entered_at", "updated_at", "review"}
                or row["provider"] not in ("claude", "codex", "cursor")
                or not isinstance(row["task_id"], str)
                or not isinstance(row["owner"], str)
                or row["owner"] not in owners
                or ("review" in row and not isinstance(row["review"], bool))):
            raise QueueStateUnknown("waiter row malformed")
        entered_at = row.get("entered_at")
        if isinstance(entered_at, bool) or not isinstance(entered_at, (int, float)):
            raise QueueStateUnknown("waiter timestamp malformed")
        try:
            value = float(entered_at)
        except (OverflowError, ValueError) as exc:
            raise QueueStateUnknown("waiter timestamp malformed") from exc
        if not math.isfinite(value) or value > now:
            raise QueueStateUnknown("waiter timestamp malformed")
        updated_at = row["updated_at"]
        if isinstance(updated_at, bool) or not isinstance(updated_at, (int, float)):
            raise QueueStateUnknown("waiter timestamp malformed")
        try:
            updated_value = float(updated_at)
        except (OverflowError, ValueError) as exc:
            raise QueueStateUnknown("waiter timestamp malformed") from exc
        if not math.isfinite(updated_value) or not value <= updated_value <= now:
            raise QueueStateUnknown("waiter timestamp malformed")
        queued += now - value < 30 * 60
    return running + queued


def count_expired_waiters(path: Path, now: float) -> int:
    """Queue records past the deploy's 30-minute bound, for deploy logging."""
    try:
        waiters = json.loads(Path(path).read_text(encoding="utf-8")).get("queue_waiters", {})
        if not isinstance(waiters, dict):
            return 0
        return sum(1 for row in waiters.values()
                   if isinstance(row, dict)
                   and isinstance(row.get("entered_at"), (int, float))
                   and not isinstance(row["entered_at"], bool)
                   and math.isfinite(row["entered_at"])
                   and now - row["entered_at"] >= 30 * 60)
    except Exception:  # noqa: BLE001 — logging cannot block deploy
        return 0


def _parent_alive(parent: int) -> bool:
    try:
        os.kill(parent, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def hold_limit(env: dict | None = None) -> float:
    """The lifetime limit: production value unless the test override shortens it."""
    env = os.environ if env is None else env
    try:
        value = float(env.get(HOLD_LIMIT_ENV, ""))
    except ValueError:
        return float(HOLD_LIMIT_SECONDS)
    if math.isfinite(value) and 0 < value < HOLD_LIMIT_SECONDS:
        return value
    return float(HOLD_LIMIT_SECONDS)


def _is_my_parent(parent: int) -> bool:
    return os.getppid() == parent and _parent_alive(parent)


def _end_parent(parent: int, ending_file: str | None = None) -> None:
    """End the deploy script before the lock is released (limit reached).

    ``ending_file`` is created first so the script's EXIT handling knows the
    holder is ending it and must not signal or wait for the holder."""
    if not _is_my_parent(parent):
        return  # already gone, or the pid is no longer our parent: signal nothing
    if ending_file:
        try:
            Path(ending_file).touch()
        except OSError:
            pass
    try:
        os.kill(parent, signal.SIGTERM)
    except OSError:
        return
    # Every check below is "still MY parent", not "pid alive": once our parent
    # dies we are reparented. The check is immediately before each signal; the
    # check and the signal are separate operations, so this narrows, not
    # eliminates, the window in which a reused pid could be signalled.
    deadline = time.monotonic() + PARENT_TERM_WAIT_SECONDS
    while _is_my_parent(parent) and time.monotonic() < deadline:
        time.sleep(0.1)
    if _is_my_parent(parent):
        try:
            os.kill(parent, signal.SIGKILL)
        except OSError:
            pass
        end = time.monotonic() + PARENT_TERM_WAIT_SECONDS
        while _is_my_parent(parent) and time.monotonic() < end:
            time.sleep(0.1)
    time.sleep(KICKSTART_SETTLE_SECONDS)


def hold(parent: int, wait: float = LOCK_WAIT_SECONDS,
         limit: float | None = None, ending_file: str | None = None,
         target: str | None = None) -> int:
    """Take the admission lock, report ``ok <count>`` or ``busy``, then keep
    the lock until SIGTERM, parent death or ``limit``."""
    def _stop(_sig, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    ledger = ledger_path()
    lock = admission_lock_path(ledger)
    lock.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock, "a+")
    give_up = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= give_up or not _parent_alive(parent):
                print("busy", flush=True)
                return 0
            time.sleep(_POLL_SECONDS)
    try:
        count = count_in_flight(ledger, time.time())
    except QueueStateUnknown:
        print("unknown", flush=True)
        return 1
    if count > 0 and target is not None:
        try:
            _write_drain_locked(ledger, target)
        except (OSError, DrainStateUnknown):
            print("write-error", flush=True)
            return 1
    elif target is not None:
        # Nothing in flight, so no marker will be written; but a marker that
        # cannot be read could not be cleared after the deploy either, and the
        # runner would then refuse every launch. Do not deploy over one.
        try:
            read_drain(ledger, time.time())
        except DrainUnreadable:
            print("marker-unreadable", flush=True)
            return 1
        except DrainStateUnknown:
            pass  # readable but malformed: the clear after the deploy removes it
    print(f"ok {count}", flush=True)
    sys.stdout.close()
    end = time.monotonic() + (hold_limit() if limit is None else limit)
    while time.monotonic() < end and _parent_alive(parent):
        time.sleep(0.2)
    if _parent_alive(parent):
        _end_parent(parent, ending_file)  # limit reached with the deploy still running
    return 0  # the lock is released when the process exits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", nargs="?", choices=("init-empty-ledger",))
    parser.add_argument("--hold", type=int, metavar="PARENT_PID",
                        help="take and keep the admission lock for PARENT_PID")
    parser.add_argument("--wait", type=float, default=LOCK_WAIT_SECONDS)
    parser.add_argument("--ending-file", default=None,
                        help="created just before the holder ends its parent")
    parser.add_argument("--write-drain", metavar="TARGET_COMMIT")
    parser.add_argument("--target", metavar="TARGET_COMMIT")
    parser.add_argument("--clear-drain", action="store_true")
    parser.add_argument("--expired-waiters", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "init-empty-ledger":
        try:
            init_empty_ledger(ledger_path())
        except FileExistsError:
            print("Ledger already exists; refused to overwrite it.", file=sys.stderr)
            return 1
        except (OSError, QueueStateUnknown):
            print("Could not verify an empty ledger; restart remains deferred.", file=sys.stderr)
            return 1
        print("Created and verified an empty Fly ledger.")
        return 0
    if args.write_drain:
        write_drain(ledger_path(), args.write_drain)
        return 0
    if args.clear_drain:
        clear_drain(ledger_path())
        return 0
    if args.expired_waiters:
        print(count_expired_waiters(ledger_path(), time.time()))
        return 0
    if args.hold is not None:
        return hold(args.hold, wait=args.wait, ending_file=args.ending_file,
                    target=args.target)
    try:
        count = count_in_flight(ledger_path(), time.time())
    except QueueStateUnknown:
        print("unknown")
        return 2
    if count > 0:
        print(count)
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
