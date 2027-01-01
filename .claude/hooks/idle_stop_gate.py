#!/usr/bin/env python3
"""Stop an assigned lead or desk once when owned work needs movement or dispatch."""

import ipaddress
import json
from datetime import datetime, timezone
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _session_integrity as si  # noqa: E402

read_hook_input = si.read_hook_input
neotoma_credentials = si.neotoma_credentials

GATED_LAST_WORDS = {"lead", "desk"}
EXEMPT_ROLE_WORDS = {("decisions", "desk"), ("swarm", "coordinator")}
WORKING = ("in_progress",)
STARTABLE = ("open", "pending", "todo", "ready", "queued", "proposed", "requested", "scheduled")
# Every other state in use: startable, held, waiting on someone, or finished. A test keeps
# this in step with TaskStatus. A state in neither list refuses as unknown.
OTHER = (
    "approved", "awaiting_approval", "awaiting_input", "awaiting_review", "backlog",
    "blocked", "canceled", "cancelled", "complete", "completed", "declined", "deferred",
    "done", "executing", "failed", "finished", "in_review", "on_hold", "open", "parked",
    "pending", "proposed", "queued", "ready", "rejected", "replaced", "requested", "review",
    "routed", "scheduled", "superseded", "todo", "verified", "waiting",
)
_RECORD_ID = re.compile(r"ent_[0-9a-f]{24}\Z")
_LIMIT = 100
_MAX_ROWS = 200
_MAX_BYTES = 4_000_000
# Claude Code command hooks default to 600 seconds (code.claude.com/docs/en/hooks); settings.json sets no shorter timeout here.
_HOOK_SECONDS = 45
_READ_SECONDS = 12
_NOTICE_SECONDS = 2
_CANDIDATE_PAGES = 10
_REPEAT_SECONDS = 4 * 60 * 60


def visible(value: str) -> str:
    """Text without invisible format characters, trimmed at both ends."""
    return "".join(c for c in value if unicodedata.category(c) != "Cf").strip()


def role_kind(role: str) -> str:
    """'paragraph', 'exempt', 'gated' or 'other' for the text of a role record."""
    text = visible(role)
    if len(text) > 60:
        return "paragraph"
    words = tuple(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", text).casefold()))
    if words in EXEMPT_ROLE_WORDS:
        return "exempt"
    return "gated" if words and words[-1] in GATED_LAST_WORDS else "other"


def read_assigned_role(session_id: str) -> tuple[str, str | None] | None:
    """Return None only when this session has no role record."""
    path = si.state_path(session_id + "-role")
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            return None  # any other lookup error leaves the record unknown
        if path.stat().st_size > 4096:
            raise ValueError("role record oversized")
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise ValueError("role record is not an object")
        if record.get("session_id") != session_id:
            raise ValueError("role record session differs")
        role = record.get("role")
        identifier = record.get("record")
        if (not isinstance(role, str) or not visible(role) or len(role) > 600
                or any(unicodedata.category(c) == "Cc" and not c.isspace() for c in role)
                or not isinstance(identifier, str) or not _RECORD_ID.fullmatch(identifier)):
            raise ValueError("role record invalid")
        owner = record.get("task_owner")
        if owner is not None and (not isinstance(owner, str) or not owner.strip()
                                  or len(owner) > 200 or "\n" in owner or "\r" in owner):
            raise ValueError("task owner invalid")
        return visible(role), owner
    except (OSError, UnicodeError, ValueError, TypeError) as exc:
        raise ValueError("role record unreadable or invalid") from exc


def _within_limit(deadline: float, read):
    """What read() returns, or an error at the deadline whatever it still waits for.

    A socket timeout starts again with every byte and does not cover a name lookup, so
    the read runs in a daemon thread, which ends with the process.
    """
    outcome: list[tuple] = []

    def work() -> None:
        try:
            outcome.append((read(), None))
        except Exception as exc:  # noqa: BLE001 — handed to the caller below
            outcome.append((None, exc))

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(max(0, deadline - time.monotonic()))
    if not outcome:
        raise TimeoutError("task read timed out at the shared hook deadline")
    value, error = outcome[0]
    if error is not None:
        raise error
    return value


def _ask(base: str, bearer: str, body: dict) -> dict:
    """The server's reply. The address is checked and the request built here, so no caller can redirect the token."""
    if not _credentials_valid(base, bearer):  # main() names the cause, this holds for any other caller
        raise ValueError("address not allowed")
    request = urllib.request.Request(
        base.rstrip("/") + "/entities/query", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(si._NoRedirectHandler)
    with opener.open(request, timeout=_READ_SECONDS) as response:
        raw = response.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("4 MB response limit exceeded")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("unreadable response")
    return value


def _fields(row: object, owner: str, states: tuple[str, ...] | None) -> dict:
    """The fields of a row, or an error if it is unreadable or not what was asked for."""
    if not isinstance(row, dict) or not isinstance(row.get("entity_id"), str) or not row["entity_id"]:
        raise ValueError("unreadable task row")
    fields = row.get("snapshot")
    if isinstance(fields, dict) and "snapshot" in fields:
        fields = fields["snapshot"]
    if not isinstance(fields, dict):
        raise ValueError("unreadable task snapshot")
    if fields.get("assigned_to") != owner or (states is not None and fields.get("status") not in states):
        raise ValueError("task differs from the filter")
    return fields


def _query(owner: str, base: str, bearer: str, states: tuple[str, ...] | None, limit: int,
           offset: int, extra: dict | None = None, *, first_request: bool = False,
           retry: bool = True) -> tuple[list, int]:
    """One page of the owner's tasks and the total, or an error if either is unclear."""
    filters = {} if states is None else {"status": {"op": "in", "value": list(states)}}
    body = {
        "entity_type": "task", "include_snapshots": True,
        "limit": limit, "offset": offset, "sort_by": "entity_id",
        "snapshot_filters": {"assigned_to": {"op": "eq", "value": owner}, **filters, **(extra or {})},
    }
    attempts = 2 if retry else 1
    for attempt in range(attempts):
        try:
            data = _ask(base, bearer, body)
            break
        except urllib.error.HTTPError as exc:
            if first_request and exc.code == 401:
                raise FirstRequestUnauthorized() from exc
            if exc.code == 401:
                raise TaskReadError("http", "the task read returned HTTP 401") from exc
            if attempt + 1 < attempts:
                continue
            raise TaskReadError("http", f"the task read returned HTTP {exc.code}") from exc
        except OSError as exc:
            if attempt + 1 < attempts:
                continue
            timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
            raise TaskReadError("timeout" if timed_out else "connection",
                                "the task read timed out twice; the store is slow, not down" if timed_out and retry
                                else "the task read timed out" if timed_out
                                else "the task read failed due to a connection error") from exc
    page, total, at = data.get("entities"), data.get("total"), data.get("offset")
    if (not isinstance(page, list) or type(total) is not int or total < 0
            or type(at) is not int or at != offset
            or len(page) != max(0, min(limit, total - offset))):
        raise ValueError("task read incomplete")
    for row in page:
        _fields(row, owner, states)
        fields = row["snapshot"]
        if isinstance(fields, dict) and "snapshot" in fields:
            fields = fields["snapshot"]
        for key, rule in (extra or {}).items():
            value = fields.get(key)
            if rule["op"] == "in" and value not in rule["value"]:
                raise ValueError("task differs from the filter")
            if rule["op"] == "lte" and (not isinstance(value, str) or value > rule["value"]):
                raise ValueError("task differs from the filter")
    return page, total


class TaskReadError(Exception):
    def __init__(self, cause: str, message: str, total: int | None = None,
                 movable: list[str] | None = None, rows: list[dict] | None = None,
                 failures: list[Exception] | None = None):
        super().__init__(message)
        self.cause = cause
        self.total = total
        self.movable = movable or []
        self.rows = rows or []
        self.failures = failures or []


class FirstRequestUnauthorized(Exception):
    """The environment pair was rejected before any task result was read."""


def count_owned_tasks(owner: str, base: str, bearer: str,
                      states: tuple[str, ...] | None = None, *, first_request: bool = False,
                      retry: bool = True) -> int:
    return _query(owner, base, bearer, states, 1, 0, first_request=first_request, retry=retry)[1]


def query_owned_tasks(owner: str, base: str, bearer: str) -> list[dict]:
    """The owner's tasks in progress, in bounded pages."""
    rows: list[dict] = []
    expected_total = None
    while True:
        page, total = _query(owner, base, bearer, WORKING, _LIMIT, len(rows))
        if total > _MAX_ROWS or (expected_total is not None and total != expected_total):
            raise ValueError("200-row query limit or task read incomplete")
        identifiers = {row["entity_id"] for row in page}
        if len(identifiers) != len(page) or identifiers.intersection(row["entity_id"] for row in rows):
            raise ValueError("task read contains a repeated row")
        rows.extend(page)
        expected_total = total
        if len(rows) == total:
            return rows


def query_runnable_tasks(owner: str, base: str, bearer: str) -> list[dict]:
    """Read complete bounded, server-filtered high-priority work."""
    extra = {"priority": {"op": "in", "value": ["urgent", "high"]}}
    rows: dict[str, dict] = {}
    expected_total = None
    try:
        for _ in range(_CANDIDATE_PAGES):
            page, total = _query(owner, base, bearer, STARTABLE, _LIMIT, len(rows), extra)
            if expected_total is not None and total != expected_total:
                raise ValueError("task read incomplete: candidate total changed")
            expected_total = total
            for row in page:
                if row["entity_id"] in rows:
                    raise ValueError("task read incomplete: repeated candidate row")
                rows[row["entity_id"]] = row
            if len(rows) == total:
                return list(rows.values())
        raise ValueError("task read incomplete: candidate page cap reached")
    except Exception as exc:
        raise TaskReadError(
            exc.cause if isinstance(exc, TaskReadError) else "timeout" if isinstance(exc, TimeoutError) else "incomplete",
            str(exc) if isinstance(exc, (TaskReadError, TimeoutError)) else "the task read is incomplete",
            rows=list(rows.values()),
        ) from exc


def _idle_candidates(rows: list[dict], owner: str) -> list[tuple[str, str, int]]:
    candidates = []
    for row in rows:
        fields = _fields(row, owner, STARTABLE)
        blocker = fields.get("blocked_reason")
        if blocker is not None and not isinstance(blocker, str):
            raise ValueError("unreadable task blocker")
        if blocker and _has_blocker(blocker):
            continue
        priority = fields.get("priority")
        rank = {"urgent": 0, "high": 1}.get(priority, 2) if isinstance(priority, str) else 2
        if rank == 2:
            continue
        title = fields.get("title")
        if not isinstance(title, str):
            title = "Untitled task"
        safe_title = "".join(c if c.isprintable() else " " for c in title).strip()[:160]
        candidates.append((row["entity_id"], safe_title, rank))
    return sorted(candidates, key=lambda item: (item[2], item[0]))


def _has_blocker(value: str) -> bool:
    """Whether the text says something: a visible letter or digit. Marks and symbols alone do not."""
    blank_letters = {"\u115f", "\u1160", "\u3164", "\uffa0"}
    return any(unicodedata.category(char)[0] in "LN" and char not in blank_letters
               for char in value)


def _movable(row: dict, owner: str) -> bool:
    blocker = _fields(row, owner, WORKING).get("blocked_reason")
    if blocker is not None and not isinstance(blocker, str):
        raise ValueError("unreadable task blocker")
    return not (blocker and _has_blocker(blocker))


def read_owned_state(owner: str, base: str, bearer: str,
                     deadline: float | None = None, *, retry_first: bool = True) -> tuple[int, list[str], str]:
    """Everything the decision needs: all tasks, the movable ones, and what stays unknown.

    The reads share no snapshot: a task that changes state between two of them can be
    missed until the next stop.
    """
    if not _credentials_valid(base, bearer):
        raise ValueError("address not allowed")
    total = None
    movable = []
    def limited(read):
        return _within_limit(deadline, read) if deadline is not None else read()

    try:
        total = limited(lambda: count_owned_tasks(owner, base, bearer, first_request=True,
                                                 retry=retry_first))
        if total == 0:
            return total, [], ""
        movable = [row["entity_id"] for row in limited(lambda: query_owned_tasks(owner, base, bearer))
                   if _movable(row, owner)]
        listed = limited(lambda: count_owned_tasks(owner, base, bearer, WORKING + OTHER))
    except Exception as exc:
        if isinstance(exc, FirstRequestUnauthorized):
            raise
        if isinstance(exc, TaskReadError):
            raise TaskReadError(exc.cause, str(exc), total, movable) from exc
        if isinstance(exc, TimeoutError):
            raise TaskReadError("timeout", str(exc), total, movable) from exc
        detail = str(exc) if "limit" in str(exc) else "the task response is unreadable or incomplete"
        raise TaskReadError("unreadable", detail, total, movable) from exc
    unknown = "" if listed == total else (
        f"'{owner}' owns {total} tasks and {listed} of them have a status this gate knows; "
        "give the others a usual status, such as open, in_progress or done")
    return total, movable, unknown


def _first_three(items: list[str]) -> str:
    others = len(items) - 3
    return ", ".join(items[:3]) + (f" and {others} others" if others > 0 else "")


def _block(reason: str, notice: str | None = None) -> int:
    reason = "".join(c if c.isprintable() else " " for c in reason)  # an owner or a task ID can hold terminal codes
    payload = {"decision": "block", "reason": reason}
    if notice:
        payload["systemMessage"] = notice
    print(json.dumps(payload))
    sys.stderr.write(reason + "\n")
    return 2


def _read_failure_notice(role: str, error: Exception) -> str:
    cause = error.cause if isinstance(error, TaskReadError) else "timeout" if isinstance(error, TimeoutError) else "unreadable"
    detail = str(error) if isinstance(error, (TaskReadError, TimeoutError)) else "the task response is unreadable or incomplete"
    line = f"{datetime.now(timezone.utc).isoformat()}\t{role}\t{cause}\n"
    try:
        path = si.state_path("idle-stop-read-failures")
        # Local append-only failed-read log: the gate never reads it; retain only the last 200 lines on each write.
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "r+b") as handle:
            handle.seek(0, os.SEEK_END)
            handle.write(line.encode("utf-8"))
            handle.flush()
            handle.seek(0)
            lines = handle.readlines()
            if len(lines) > 200:
                handle.seek(0)
                handle.writelines(lines[-200:])
                handle.truncate()
    except (OSError, ValueError):
        detail += "; the local failure log could not be written"
    return "Idle stop gate: " + detail + "; task state was not checked and the turn was allowed."


def _read_notice_cause(error: Exception) -> str:
    if isinstance(error, TaskReadError):
        return error.cause
    return "timeout" if isinstance(error, TimeoutError) else "unreadable"


def _session_receipt(session_id: str) -> dict:
    path = si.state_path(session_id + "-idle-stop")
    try:
        if path.is_symlink() or path.stat().st_size > 32_000:
            return {}
        state = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(state, dict) and state.get("session_id") == session_id:
            return state
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _receipt(session_id: str, role: str, owner: str) -> dict:
    state = _session_receipt(session_id)
    return state if state.get("role") == role and state.get("owner") == owner else {}


def _read_notices(receipt: dict) -> list[str]:
    notices = receipt.get("read_notices", [])
    return notices if isinstance(notices, list) and all(isinstance(item, str) for item in notices) else []


def _write_receipt(path: Path, payload: dict) -> bool:
    temp_path = None
    try:
        fd, name = tempfile.mkstemp(prefix="idle-stop-", dir=path.parent)
        temp_path = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
        return True
    except OSError:
        return False
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _allow_read_failure(session_id: str, role: str, owner: str, error: Exception) -> int:
    cause = _read_notice_cause(error)
    notice = _read_failure_notice(role, error)
    try:
        previous = _receipt(session_id, role, owner)
        notices = _read_notices(_session_receipt(session_id))
    except (OSError, ValueError):
        previous, notices = {}, []
    if cause in notices:
        return 0
    payload = {**previous, "session_id": session_id, "role": role, "owner": owner,
               "read_notices": [*notices, cause]}
    try:
        recorded = _write_receipt(si.state_path(session_id + "-idle-stop"), payload)
    except (OSError, ValueError):
        recorded = False
    if not recorded:
        notice += " The notice receipt could not be written."
    print(json.dumps({"systemMessage": notice}))
    return 0


def _already_refused(session_id: str, role: str, owner: str, identifiers: list[str]) -> bool:
    """True when this session, role and owner was refused for these tasks under four hours ago."""
    path = si.state_path(session_id + "-idle-stop")
    try:
        if path.is_symlink() or path.stat().st_size > 32_000:
            return False
        state = json.loads(path.read_text(encoding="utf-8"))
        at, old_ids = state["at"], state["task_ids"]
        return (state["session_id"] == session_id and state["role"] == role
                and state["owner"] == owner and type(at) in (int, float)
                and 0 <= time.time() - at < _REPEAT_SECONDS
                and isinstance(old_ids, list) and all(isinstance(item, str) for item in old_ids)
                and set(identifiers).issubset(old_ids))
    except (OSError, ValueError, TypeError, KeyError):
        return False  # An unreadable receipt proves nothing, so refuse again.


def _record_refusal(session_id: str, role: str, owner: str, identifiers: list[str], idle: bool = False) -> bool:
    path = si.state_path(session_id + "-idle-stop")
    payload = {"session_id": session_id, "role": role, "owner": owner,
               "task_ids": identifiers, "at": time.time()}
    previous = _receipt(session_id, role, owner)
    if idle and previous:
        payload["task_ids"] = previous.get("task_ids", [])
        payload["at"] = previous.get("at", 0)
    if "idle_at" in previous:
        payload["idle_at"] = previous["idle_at"]
    payload["read_notices"] = _read_notices(_session_receipt(session_id))
    if idle:
        payload["idle_at"] = time.time()
    return _write_receipt(path, payload)  # Failed persistence cannot turn a refusal into a pass.


def _credentials_valid(base: str, bearer: str) -> bool:
    if (not isinstance(base, str) or not isinstance(bearer, str)
            or not base.strip() or not bearer.strip()
            or any(char.isspace() for char in base + bearer)
            or si.credentials_have_control_char(base, bearer)):
        return False
    try:
        parsed = urllib.parse.urlsplit(base)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    return (bool(host) and parsed.scheme == "https" and (port is None or port > 0)
            and not parsed.username and not parsed.password and not parsed.query
            and not parsed.fragment)


def _settings_pair() -> tuple[str, str] | None:
    """Read one complete pair from the settings file, rejecting ambiguous input."""
    try:
        if si._NEOTOMA_ENV_PATH.stat().st_size > 65_536:
            return None
        raw = si._NEOTOMA_ENV_PATH.read_text(encoding="utf-8")
        if any(unicodedata.category(char) == "Cc" and char not in "\r\n" for char in raw):
            return None
        values = {}
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, separator, value = line.partition("=")
            key = key.strip()
            if not separator or key in values:
                return None
            if key in ("NEOTOMA_BASE_URL", si.BEARER_ENV):
                value = value.strip()
                if value.startswith(("'", '"')) and value.endswith(value[0]) and len(value) >= 2:
                    value = value[1:-1]
                    if value != value.strip():
                        return None
                if "'" in value or '"' in value:
                    return None
                values[key] = value
        pair = values.get("NEOTOMA_BASE_URL", ""), values.get(si.BEARER_ENV, "")
        return pair if _credentials_valid(*pair) else None
    except (OSError, UnicodeError, ValueError):
        return None


def _same_dns_endpoint(environment: str, settings: str) -> bool:
    """Require the same HTTPS origin and path and a plausible DNS host."""
    def numeric_label(label: str) -> bool:
        for base in (8, 10, 16):
            try:
                int(label, base)
            except ValueError:
                continue
            return True
        return False

    try:
        left, right = urllib.parse.urlsplit(environment), urllib.parse.urlsplit(settings)
        for host in (left.hostname, right.hostname):
            if host is None:
                return False
            try:
                ipaddress.ip_address(host)
            except ValueError:
                pass
            else:
                return False
            for parser in (socket.inet_aton,
                           lambda value: socket.inet_pton(socket.AF_INET6, value)):
                try:
                    parser(host)
                except (OSError, ValueError):
                    continue
                return False
            try:
                ascii_host = host.encode("idna").decode("ascii")
            except UnicodeError:
                return False
            labels = ascii_host.rstrip(".").split(".")
            if (len(ascii_host) > 253 or all(numeric_label(label) for label in labels)
                    or numeric_label(labels[-1]) or not all(
                        1 <= len(label) <= 63 and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", label)
                        for label in labels)):
                return False
        return (left.scheme.lower(), left.hostname.lower(), left.port or 443, left.path.rstrip("/")) == (
            right.scheme.lower(), right.hostname.lower(), right.port or 443, right.path.rstrip("/"))
    except ValueError:
        return False


def _unknown_role() -> int:
    return _block(
        "Owned task state is unknown: task read could not be made "
        "because the role record is unreadable or invalid."
    )


def _unknown_event() -> int:
    try:
        has_role_record = any(path.name.endswith("-role.json")
                              for path in si.state_dir().iterdir())
    except Exception:  # noqa: BLE001 — absence cannot be established
        has_role_record = True
    if has_role_record:
        return _block(
            "Owned task state is unknown: task read could not be made "
            "because the session ID is unavailable or the event is unreadable."
        )
    sys.stderr.write("Stop gate warning: session ID unavailable; no role records found.\n")
    return 0


def main() -> int:
    deadline = time.monotonic() + max(0, _HOOK_SECONDS - min(_NOTICE_SECONDS, _HOOK_SECONDS / 4))
    try:
        event = read_hook_input()
    except Exception:  # noqa: BLE001 — event cannot identify the session
        return _unknown_event()
    if not isinstance(event, dict):
        return _unknown_event()
    # Claude Code sets this on a Stop event after a hook refused once in the turn.
    if event.get("stop_hook_active") is True:
        return 0
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return _unknown_event()
    try:
        assignment = read_assigned_role(session_id)
    except Exception:  # noqa: BLE001 — role lookup cannot establish absence
        return _unknown_role()
    try:
        if assignment is None:
            return 0
        role, task_owner = assignment
        kind = role_kind(role)
        if kind == "paragraph":
            sys.stderr.write("Stop gate warning: role record needs a short role name.\n")
            return 0
        if kind != "gated":
            return 0
        role = " ".join(role.split())
        owner = task_owner or role + " session"
        read_succeeded = False
        try:
            base, bearer = neotoma_credentials()
            source = "environment"
            if not _credentials_valid(base, bearer):
                return _allow_read_failure(session_id, role, owner, TaskReadError(
                    "credentials", "Neotoma credentials are missing or malformed, or the address is not https"))
            try:
                try:
                    total, movable, unknown = read_owned_state(owner, base, bearer, deadline)
                except FirstRequestUnauthorized:
                    try:
                        environment = (os.environ.get("NEOTOMA_BASE_URL", "").strip(),
                                       os.environ.get(si.BEARER_ENV, "").strip())
                        settings = (_within_limit(deadline, _settings_pair)
                                    if (base, bearer) == environment else None)
                        if settings is None or not _same_dns_endpoint(base, settings[0]):
                            raise TaskReadError("credentials", "the environment credential was rejected; "
                                                "no safe settings-file fallback is available")
                        base, bearer = settings
                        source = "settings file"
                        total, movable, unknown = read_owned_state(owner, base, bearer, deadline,
                                                                   retry_first=False)
                    except Exception as exc:  # noqa: BLE001 — any failed fallback leaves task state unknown
                        return _allow_read_failure(session_id, role, owner, exc)
                if unknown:
                    return _allow_read_failure(session_id, role, owner, TaskReadError("incomplete", unknown))
                idle = _within_limit(deadline, lambda: _idle_candidates(
                    query_runnable_tasks(owner, base, bearer), owner)) if total else []
            except Exception as exc:  # noqa: BLE001 — no partial read is evidence for a refusal
                return _allow_read_failure(session_id, role, owner, exc)
            read_succeeded = True
            if total == 0:
                if source == "settings file":
                    print(json.dumps({"systemMessage": "Idle stop gate: no owned tasks found using the "
                                              "Neotoma settings file credential."}))
                return 0
            # A turn is refused once, so the one refusal names everything that was found.
            reasons = []
            identifiers = sorted(movable)
            if movable and not _already_refused(session_id, role, owner, identifiers):
                recorded = _record_refusal(session_id, role, owner, identifiers)
                movement = ("Owned tasks in progress still need movement: " + _first_three(identifiers)
                            + ". Move them or record a blocker on each task before ending the turn.")
                if not recorded:
                    movement += (" The refusal receipt could not be written, so another stop may be refused too; "
                                 "move these tasks or record a blocker on each.")
                reasons.append(movement)
            try:
                path = si.state_path(session_id + "-idle-stop")
                previous = json.loads(path.read_text(encoding="utf-8")) if path.exists() and not path.is_symlink() else {}
                idle_at = previous.get("idle_at") if isinstance(previous, dict) else None
                recently_refused = (previous.get("session_id") == session_id
                                    and previous.get("role") == role and previous.get("owner") == owner
                                    and type(idle_at) in (int, float)
                                    and 0 <= time.time() - idle_at < _REPEAT_SECONDS)
                if idle and not recently_refused:
                    recorded = _record_refusal(session_id, role, owner, identifiers, idle=True)
                    named = ", ".join(f"{title} ({identifier})" for identifier, title, _ in idle[:3])
                    idle_reason = ("Runnable high-priority work needs dispatch: " + named
                                   + ". Dispatch the first one now (file or route a build or task for it) "
                                   "or set blocked_reason on the task to the one thing blocking it. "
                                   "Set status to in_progress when work is already moving. "
                                   "The gate reads status and blocked_reason; then stop.")
                    if not recorded:
                        idle_reason += (" The refusal receipt could not be written, so another stop may be refused too; "
                                        "dispatch the first task, set blocked_reason, or set status to in_progress.")
                    reasons.append(idle_reason)
            except Exception:  # noqa: BLE001 — receipt errors cannot hide found work
                if idle:
                    reasons.append("Runnable high-priority work needs dispatch: "
                                   + ", ".join(f"{title} ({identifier})" for identifier, title, _ in idle[:3])
                                   + ". Dispatch the first one now or set blocked_reason on the task. "
                                   "Set status to in_progress when work is already moving. "
                                   "The refusal receipt could not be written, so another stop may be refused too; "
                                   "dispatch the first task, set blocked_reason, or set status to in_progress.")
            if reasons:
                return _block(" ".join(reasons))
            return 0
        except Exception as exc:  # noqa: BLE001 — completed reads keep the refusal path
            if read_succeeded:
                return _block("Owned work was read but the stop gate could not finish its decision.")
            return _allow_read_failure(session_id, role, owner, exc)
    except Exception:  # noqa: BLE001 — damaged role state still refuses
        return _unknown_role()


if __name__ == "__main__":
    sys.exit(main())
