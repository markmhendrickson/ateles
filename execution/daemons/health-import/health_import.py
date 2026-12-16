#!/usr/bin/env python3
"""Daily local import of Withings data into Neotoma (stage 1: Withings only).

Run once a day by launchd from the deployment checkout. Each run:

1. Loads Withings credentials. The client id and secret, and the first refresh
   token, come from the environment the repo's secrets path materializes
   (``lib.daemon_runtime`` loads it in-process). If any is missing the run
   prints ``no credentials: waiting for consent`` at most once a day and exits
   0 without alerting.
2. Reads the Withings Public API (read-only scopes). The first run reads a
   date window ending now; later runs ask for everything Withings updated
   since the last successful run (minus an overlap), so a reading that syncs
   days late is still caught. The watermark (the newest summary date already
   written) is kept in the state file for reporting and the first-run window.
3. Maps every record through ``withings_mapping`` (the same keys the one-off
   CSV import used), splits rows into batches of ``BATCH_SIZE``, and for each
   batch: asks Neotoma which keys already exist, stores only the rest under a
   stable per-batch idempotency key, then reads a sample back and checks the
   written values are present. A 2xx alone is never taken as a write.
4. Saves state after each batch, so a crash resumes at the next batch.
5. Checks the newest scale reading in Neotoma and alerts if it is older than
   ``STALE_DAYS``.

Alerts go through ``lib.notify.Notifier`` and name the job and the reason only:
a stale scale reading, a failed token refresh or token-store write, or two
failed runs in a row. Log lines carry counts and error type names only: never
a reading, a token or a raw exception message.

The refresh token rotates. A refreshed pair is written atomically to the token
file BEFORE it is used, and the previous pair is kept until the new one has
been used once; if that write fails the run stops. Tokens live only in
``<state dir>/withings_tokens.json`` (mode 0600).

At most ``MAX_CONCURRENCY`` Neotoma requests are in flight at once: the hosted
instance has crashed under bulk work.

Usage:
    health_import.py                       # import and write
    health_import.py --dry-run             # read the live API, write nothing
    health_import.py --dry-run --fixture F # read an API-shaped JSON file
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))

import withings_mapping as wm  # noqa: E402

JOB = "health-import"
PLIST_LABEL = "com.ateles.health-import"
BATCH_SIZE = 50
MAX_CONCURRENCY = 2
STALE_DAYS = 5
READBACK_SAMPLE = 5
OVERLAP_DAYS = 2
INITIAL_LOOKBACK_DAYS = 30
MAX_PAGES = 50
HTTP_TIMEOUT = 30.0
TOKEN_SKEW_SECONDS = 120

STATE_DIR_ENV = "HEALTH_IMPORT_STATE_DIR"
TZ_ENV = "HEALTH_IMPORT_CSV_TZ"
CLIENT_ID_ENV = "WITHINGS_CLIENT_ID"
CLIENT_SECRET_ENV = "WITHINGS_CLIENT_SECRET"  # gitleaks:allow — a variable name
REFRESH_SEED_ENV = "WITHINGS_REFRESH_TOKEN"  # gitleaks:allow — a variable name

WITHINGS_BASE = "https://wbsapi.withings.net"
TOKEN_URL = f"{WITHINGS_BASE}/v2/oauth2"
MEASURE_URL = f"{WITHINGS_BASE}/measure"
WORKOUTS_URL = f"{WITHINGS_BASE}/v2/measure"
SLEEP_URL = f"{WITHINGS_BASE}/v2/sleep"
SCALE_MEASTYPES = ",".join(str(t) for t in sorted(wm.MEASURE_TYPES))
SLEEP_DATA_FIELDS = ",".join(api for _, api, _ in wm.SLEEP_FIELDS)
WORKOUT_DATA_FIELDS = ",".join(wm.WORKOUT_FIELDS)

ALERT_STALE = f"{JOB}:stale-scale"
ALERT_REPEATED_FAILURE = f"{JOB}:repeated-failure"
ALERT_TOKEN = f"{JOB}:token-refresh"

WAITING_LINE = f"{JOB}: no credentials: waiting for consent"


# ── errors ───────────────────────────────────────────────────────────────────


class ImportFailure(RuntimeError):
    """The run failed. ``reason`` is a short fixed category, safe to log and alert."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TokenFailure(ImportFailure):
    """Token refresh, or writing the refreshed pair, failed."""


class WithingsError(RuntimeError):
    """A Withings call failed. ``status`` is Withings' own status code, or None."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


# ── small file helpers ───────────────────────────────────────────────────────


def default_state_dir() -> Path:
    override = os.environ.get(STATE_DIR_ENV, "").strip()
    return Path(override) if override else Path.home() / ".ateles-work" / JOB


def atomic_write_json(path: Path, document: Any) -> None:
    """Write JSON to ``path`` with mode 0600: temp file, fsync, rename. Raises OSError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(document, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path) -> Any:
    """``None`` if the file is absent; raises on an unreadable or malformed file."""
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


# ── run state ────────────────────────────────────────────────────────────────


@dataclass
class RunState:
    watermark: str | None = None  # newest summary date (YYYY-MM-DD) fully written
    done_batches: list[str] = field(default_factory=list)
    consecutive_failures: int = 0
    waiting_notice_date: str | None = None
    # Epoch second the last fully successful run started. Later runs ask
    # Withings for everything UPDATED since then (minus an overlap), so a
    # reading taken days ago but synced late is still caught.
    last_update: int | None = None

    @classmethod
    def load(cls, path: Path) -> "RunState":
        data = read_json(path)
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ImportFailure("state file malformed")
        return cls(
            watermark=data.get("watermark"),
            done_batches=list(data.get("done_batches") or []),
            consecutive_failures=int(data.get("consecutive_failures") or 0),
            waiting_notice_date=data.get("waiting_notice_date"),
            last_update=int(data["last_update"]) if data.get("last_update") is not None else None,
        )

    def save(self, path: Path) -> None:
        atomic_write_json(path, self.__dict__)


# ── Withings tokens ──────────────────────────────────────────────────────────


class TokenStore:
    """The rotating token pair, in one 0600 JSON file.

    Shape: ``{"current": pair, "previous": pair | null, "current_used": bool}``
    where a pair is ``{"access_token", "refresh_token", "expires_at"}``.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any] | None:
        try:
            data = read_json(self.path)
        except (OSError, ValueError):
            raise TokenFailure("token file unreadable") from None
        if data is None:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("current"), dict):
            raise TokenFailure("token file malformed")
        return data

    def save(self, document: dict[str, Any]) -> None:
        atomic_write_json(self.path, document)


Transport = Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]


def httpx_transport(url: str, params: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    """POST form params, return the decoded JSON. Errors carry no request content."""
    import httpx

    try:
        resp = httpx.post(url, data=params, headers=headers, timeout=HTTP_TIMEOUT)
    except httpx.HTTPError as exc:
        raise WithingsError(f"transport {type(exc).__name__}") from None
    if resp.status_code >= 400:
        raise WithingsError(f"HTTP {resp.status_code}")
    try:
        data = resp.json()
    except ValueError:
        raise WithingsError("non-JSON response") from None
    if not isinstance(data, dict):
        raise WithingsError("unexpected response shape")
    return data


class WithingsClient:
    """Read-only Withings Public API client with rotating-token handling."""

    def __init__(
        self,
        transport: Transport,
        tokens: TokenStore,
        client_id: str,
        client_secret: str,
        *,
        clock: Callable[[], datetime],
        seed_refresh_token: str = "",
    ) -> None:
        self._transport = transport
        self._tokens = tokens
        self._client_id = client_id
        self._client_secret = client_secret
        self._clock = clock
        self._seed = seed_refresh_token
        self._doc: dict[str, Any] | None = None

    def _document(self) -> dict[str, Any]:
        if self._doc is None:
            doc = self._tokens.load()
            if doc is None:
                if not self._seed:
                    raise TokenFailure("no refresh token")
                doc = {
                    "current": {"access_token": "", "refresh_token": self._seed, "expires_at": 0},
                    "previous": None,
                    "current_used": False,
                }
            self._doc = doc
        return self._doc

    def _request_pair(self, refresh_token: str) -> dict[str, Any]:
        body = _withings_body(
            self._transport(
                TOKEN_URL,
                {
                    "action": "requesttoken",
                    "grant_type": "refresh_token",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                    "refresh_token": refresh_token,
                },
                {},
            )
        )
        access, refresh = body.get("access_token"), body.get("refresh_token")
        if not access or not refresh:
            raise WithingsError("token response incomplete")
        now = int(self._clock().timestamp())
        return {
            "access_token": str(access),
            "refresh_token": str(refresh),
            "expires_at": now + int(body.get("expires_in") or 0),
        }

    def _refresh(self) -> str:
        doc = self._document()
        candidates = [doc["current"]]
        # The previous pair is only a fallback while the current one has never
        # been used: once it has, the previous refresh token is spent.
        if not doc.get("current_used") and isinstance(doc.get("previous"), dict):
            candidates.append(doc["previous"])
        new_pair = None
        for pair in candidates:
            token = str(pair.get("refresh_token") or "")
            if not token:
                continue
            try:
                new_pair = self._request_pair(token)
                break
            except WithingsError:
                continue
        if new_pair is None:
            raise TokenFailure("token refresh failed")
        new_doc = {"current": new_pair, "previous": doc["current"], "current_used": False}
        # Persist BEFORE use: a pair we cannot store must never be used, since
        # its refresh token would be lost with this process.
        try:
            self._tokens.save(new_doc)
        except OSError:
            raise TokenFailure("token store write failed") from None
        self._doc = new_doc
        return new_pair["access_token"]

    def _access_token(self) -> str:
        cur = self._document()["current"]
        now = self._clock().timestamp()
        if cur.get("access_token") and float(cur.get("expires_at") or 0) > now + TOKEN_SKEW_SECONDS:
            return str(cur["access_token"])
        return self._refresh()

    def _mark_used(self) -> None:
        doc = self._document()
        if doc.get("current_used"):
            return
        new_doc = {"current": doc["current"], "previous": None, "current_used": True}
        try:
            self._tokens.save(new_doc)
            self._doc = new_doc
        except OSError:
            # Keeping the previous pair a while longer is harmless.
            print(f"{JOB}: warning: could not mark token pair used", file=sys.stderr)

    def call(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        for attempt in (0, 1):
            token = self._access_token()
            try:
                body = _withings_body(self._transport(url, params, {"Authorization": f"Bearer {token}"}))
            except WithingsError as exc:
                if exc.status == 401 and attempt == 0:
                    self._document()["current"]["expires_at"] = 0
                    continue
                raise
            self._mark_used()
            return body
        raise WithingsError("unauthorized")  # unreachable; keeps type checkers honest

    def _paged(self, url: str, params: dict[str, Any], key: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        offset = 0
        for _ in range(MAX_PAGES):
            page = dict(params)
            if offset:
                page["offset"] = offset
            body = self.call(url, page)
            out.extend(body.get(key) or [])
            if not body.get("more"):
                return out
            offset = int(body.get("offset") or 0)
        raise WithingsError("too many pages")

    def fetch(
        self, start: date, end: datetime, *, updated_since: int | None = None
    ) -> dict[str, list[dict[str, Any]]]:
        """Read all three record kinds.

        With ``updated_since`` (epoch seconds) Withings returns everything
        changed since then, whenever it was measured; otherwise the date window
        ``start``..``end`` is used (the first run).
        """
        if updated_since is not None:
            scale_window: dict[str, Any] = {"lastupdate": updated_since}
            ymd: dict[str, Any] = {"lastupdate": updated_since}
        else:
            start_dt = datetime(start.year, start.month, start.day, tzinfo=timezone.utc)
            scale_window = {"startdate": int(start_dt.timestamp()), "enddate": int(end.timestamp())}
            ymd = {"startdateymd": start.isoformat(), "enddateymd": end.date().isoformat()}
        return {
            "measuregrps": self._paged(
                MEASURE_URL,
                {"action": "getmeas", "meastypes": SCALE_MEASTYPES, "category": 1, **scale_window},
                "measuregrps",
            ),
            "workouts": self._paged(
                WORKOUTS_URL,
                {"action": "getworkouts", "data_fields": WORKOUT_DATA_FIELDS, **ymd},
                "series",
            ),
            "sleep": self._paged(
                SLEEP_URL,
                {"action": "getsummary", "data_fields": SLEEP_DATA_FIELDS, **ymd},
                "series",
            ),
        }


def _withings_body(response: dict[str, Any]) -> dict[str, Any]:
    status = response.get("status")
    if status != 0:
        code = status if isinstance(status, int) else None
        raise WithingsError(f"withings status {code}", status=code)
    body = response.get("body")
    return body if isinstance(body, dict) else {}


def rows_from_api(payload: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for group in payload.get("measuregrps") or []:
        rows.extend(wm.scale_from_api(group))
    for workout in payload.get("workouts") or []:
        rows.append(wm.activity_from_api(workout))
    for series in payload.get("sleep") or []:
        rows.append(wm.sleep_from_api(series))
    return rows


# ── Neotoma ──────────────────────────────────────────────────────────────────


class Neotoma(Protocol):
    def existing_keys(self, entity_type: str, keys: list[str]) -> set[str]: ...
    def store(self, rows: list[dict[str, Any]], idempotency_key: str) -> None: ...
    def read_back(self, entity_type: str, keys: list[str]) -> dict[str, dict[str, Any]]: ...
    def newest_scale_reading(self) -> str | None: ...


class BoundedNeotoma:
    """Wraps a Neotoma client so at most ``limit`` requests are ever in flight."""

    def __init__(self, inner: Neotoma, limit: int = MAX_CONCURRENCY) -> None:
        self._inner = inner
        self._sem = threading.BoundedSemaphore(limit)

    def existing_keys(self, entity_type: str, keys: list[str]) -> set[str]:
        with self._sem:
            return self._inner.existing_keys(entity_type, keys)

    def store(self, rows: list[dict[str, Any]], idempotency_key: str) -> None:
        with self._sem:
            self._inner.store(rows, idempotency_key)

    def read_back(self, entity_type: str, keys: list[str]) -> dict[str, dict[str, Any]]:
        with self._sem:
            return self._inner.read_back(entity_type, keys)

    def newest_scale_reading(self) -> str | None:
        with self._sem:
            return self._inner.newest_scale_reading()


class LiveNeotoma:
    """Prod Neotoma: writes through ``NeotomaWriter``, reads through ``/entities/query``."""

    def __init__(self) -> None:
        from lib.daemon_runtime.neotoma_signed import NeotomaWriter

        self._writer = NeotomaWriter("ateles", daemon=JOB)
        self._base = self._writer.base_url
        self._bearer = (os.environ.get("NEOTOMA_BEARER_TOKEN") or "").strip()
        if not self._bearer:
            raise ImportFailure("neotoma credentials missing")

    def _query(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        import httpx

        try:
            resp = httpx.post(
                f"{self._base}/entities/query",
                json=body,
                headers={"Authorization": f"Bearer {self._bearer}"},
                timeout=60.0,
            )
        except httpx.HTTPError as exc:
            raise ImportFailure(f"neotoma read {type(exc).__name__}") from None
        if resp.status_code >= 400:
            raise ImportFailure(f"neotoma read HTTP {resp.status_code}")
        try:
            rows = resp.json().get("entities") or []
        except (ValueError, AttributeError):
            raise ImportFailure("neotoma read malformed") from None
        return [_snapshot(r) for r in rows]

    def _by_keys(self, entity_type: str, keys: list[str]) -> list[dict[str, Any]]:
        return self._query(
            {
                "entity_type": entity_type,
                "include_snapshots": True,
                "limit": max(len(keys), 1),
                "snapshot_filters": {"record_key": {"op": "in", "value": keys}},
            }
        )

    def existing_keys(self, entity_type: str, keys: list[str]) -> set[str]:
        return {str(r.get("record_key")) for r in self._by_keys(entity_type, keys)} & set(keys)

    def store(self, rows: list[dict[str, Any]], idempotency_key: str) -> None:
        from lib.daemon_runtime.neotoma_signed import NeotomaWriteError

        try:
            self._writer.store(rows, idempotency_key=idempotency_key)
        except NeotomaWriteError as exc:
            raise ImportFailure(f"neotoma write HTTP {exc.status}") from None

    def read_back(self, entity_type: str, keys: list[str]) -> dict[str, dict[str, Any]]:
        return {str(r.get("record_key")): r for r in self._by_keys(entity_type, keys)}

    def newest_scale_reading(self) -> str | None:
        rows = self._query(
            {
                "entity_type": wm.BODY,
                "include_snapshots": True,
                "limit": 1,
                "sort_by": "snapshot.measured_at",
                "sort_order": "desc",
            }
        )
        return str(rows[0].get("measured_at")) if rows and rows[0].get("measured_at") else None


def _snapshot(entity: Any) -> dict[str, Any]:
    if isinstance(entity, dict) and isinstance(entity.get("snapshot"), dict):
        return entity["snapshot"]
    return entity if isinstance(entity, dict) else {}


# ── alerts ───────────────────────────────────────────────────────────────────


class Alerter(Protocol):
    def alert(self, reason: str, dedupe_key: str) -> None: ...
    def clear(self, dedupe_key: str) -> None: ...


class NotifierAlerter:
    """The repo's notifier path. Messages name the job and the reason, never data."""

    def __init__(self) -> None:
        self._notifier: Any = None

    def _get(self) -> Any:
        if self._notifier is None:
            from lib.notify import Notifier

            self._notifier = Notifier.from_neotoma()
        return self._notifier

    def alert(self, reason: str, dedupe_key: str) -> None:
        try:
            self._get().send(f"{JOB}: {reason}", priority="blocker", handler=JOB, dedupe_key=dedupe_key)
        except Exception as exc:  # noqa: BLE001 — an alert failure must not hide the run outcome
            print(f"{JOB}: ALERT NOT DELIVERED ({type(exc).__name__}): {reason}", file=sys.stderr)

    def clear(self, dedupe_key: str) -> None:
        try:
            self._get().clear_dedupe(dedupe_key)
        except Exception:  # noqa: BLE001
            pass


# ── batching and the run ─────────────────────────────────────────────────────


def batch_id(rows: Iterable[dict[str, Any]]) -> str:
    """Stable per-batch idempotency key: same rows, same key, whatever the run."""
    keys = sorted(f"{r['entity_type']}|{r['record_key']}" for r in rows)
    return f"{JOB}-" + hashlib.sha256("\n".join(keys).encode()).hexdigest()[:32]


def make_batches(rows: list[dict[str, Any]], size: int = BATCH_SIZE) -> list[list[dict[str, Any]]]:
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (row["entity_type"], row["record_key"])
        # Withings can split one scale reading across several measure groups
        # with the same timestamp; merge their fields rather than keep one.
        unique[key] = {**unique[key], **row} if key in unique else row
    ordered = sorted(unique.values(), key=lambda r: (wm.summary_date(r), r["entity_type"], r["record_key"]))
    return [ordered[i : i + size] for i in range(0, len(ordered), size)]


def _same(expected: Any, actual: Any) -> bool:
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(float(expected) - float(actual)) < 1e-6
    return expected == actual


def _sample(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(rows) <= READBACK_SAMPLE:
        return rows
    step = (len(rows) - 1) / (READBACK_SAMPLE - 1)
    return [rows[round(i * step)] for i in range(READBACK_SAMPLE)]


def verify_read_back(neotoma: Neotoma, written: list[dict[str, Any]]) -> None:
    """Read a sample back and check every written field. Raises ImportFailure."""
    by_type: dict[str, list[dict[str, Any]]] = {}
    for row in _sample(written):
        by_type.setdefault(row["entity_type"], []).append(row)
    for entity_type, rows in by_type.items():
        found = neotoma.read_back(entity_type, [r["record_key"] for r in rows])
        for row in rows:
            got = found.get(row["record_key"])
            if got is None:
                raise ImportFailure("read-back missing row")
            for name, value in row.items():
                if name == "entity_type":
                    continue
                if not _same(value, got.get(name)):
                    raise ImportFailure("read-back value mismatch")


@dataclass
class Counts:
    read: int = 0
    written: int = 0
    skipped: int = 0
    batches: int = 0
    readback: str = "not-run"

    def line(self, mode: str) -> str:
        return (
            f"{JOB}: mode={mode} rows_read={self.read} rows_written={self.written} "
            f"rows_skipped={self.skipped} batches={self.batches} readback={self.readback}"
        )


def write_batches(
    neotoma: Neotoma,
    batches: list[list[dict[str, Any]]],
    state: RunState,
    save_state: Callable[[], None],
    counts: Counts,
    *,
    dry_run: bool,
) -> None:
    lock = threading.Lock()
    done = set(state.done_batches)
    ids = [batch_id(b) for b in batches]
    finished = [i in done for i in ids]

    def advance_watermark() -> None:
        # Only across the contiguous run of finished batches, so a crash can
        # never leave the watermark past a batch that was not written.
        for i, ok in enumerate(finished):
            if not ok:
                break
            newest = max(wm.summary_date(r) for r in batches[i])
            if state.watermark is None or newest > state.watermark:
                state.watermark = newest

    def one(index: int) -> None:
        batch = batches[index]
        if finished[index]:
            with lock:
                counts.skipped += len(batch)
            return
        missing: list[dict[str, Any]] = []
        by_type: dict[str, list[dict[str, Any]]] = {}
        for row in batch:
            by_type.setdefault(row["entity_type"], []).append(row)
        for entity_type, rows in by_type.items():
            present = neotoma.existing_keys(entity_type, [r["record_key"] for r in rows])
            missing.extend(r for r in rows if r["record_key"] not in present)
        if not dry_run and missing:
            neotoma.store(missing, batch_id(missing))
            verify_read_back(neotoma, missing)
        with lock:
            counts.batches += 1
            counts.skipped += len(batch) - len(missing)
            if not dry_run:
                counts.written += len(missing)
                finished[index] = True
                state.done_batches.append(ids[index])
                advance_watermark()
                save_state()

    with ThreadPoolExecutor(max_workers=MAX_CONCURRENCY) as pool:
        futures = [pool.submit(one, i) for i in range(len(batches))]
        errors = []
        for fut in futures:
            try:
                fut.result()
            except Exception as exc:  # noqa: BLE001 — collected and re-raised below
                errors.append(exc)
    if errors:
        first = errors[0]
        raise first if isinstance(first, ImportFailure) else ImportFailure(f"batch error {type(first).__name__}")
    if not dry_run and counts.written:
        counts.readback = "ok"


def check_stale(neotoma: Neotoma, alerter: Alerter, now: datetime) -> bool:
    """Alert when the newest scale reading is older than STALE_DAYS. True when stale."""
    newest = neotoma.newest_scale_reading()
    stale = True
    if newest:
        try:
            when = datetime.fromisoformat(newest.replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            stale = now - when > timedelta(days=STALE_DAYS)
        except ValueError:
            stale = True  # unreadable reads as stale: fail closed
    if stale:
        alerter.alert(f"newest scale reading in Neotoma is more than {STALE_DAYS} days old", ALERT_STALE)
    else:
        alerter.clear(ALERT_STALE)
    return stale


@dataclass
class Environment:
    """Everything a run touches from outside, injectable for tests."""

    state_dir: Path
    now: Callable[[], datetime]
    environ: dict[str, str]
    transport: Transport | None
    neotoma_factory: Callable[[], Neotoma] | None
    alerter: Alerter
    fixture: Path | None = None


def _window_start(state: RunState, now: datetime) -> date:
    if state.watermark:
        return date.fromisoformat(state.watermark) - timedelta(days=OVERLAP_DAYS)
    return (now - timedelta(days=INITIAL_LOOKBACK_DAYS)).date()


def run(env: Environment, *, dry_run: bool) -> int:
    state_path = env.state_dir / "state.json"
    try:
        state = RunState.load(state_path)
    except (OSError, ValueError, ImportFailure):
        print(f"{JOB}: state file unreadable; refusing to run", file=sys.stderr)
        env.alerter.alert("state file unreadable", ALERT_REPEATED_FAILURE)
        return 1
    now = env.now()
    mode = "dry-run" if dry_run else "write"

    client: WithingsClient | None = None
    if env.fixture is None:
        client_id = (env.environ.get(CLIENT_ID_ENV) or "").strip()
        secret = (env.environ.get(CLIENT_SECRET_ENV) or "").strip()
        seed = (env.environ.get(REFRESH_SEED_ENV) or "").strip()
        tokens = TokenStore(env.state_dir / "withings_tokens.json")
        have_tokens = tokens.path.exists() or bool(seed)
        if not (client_id and secret and have_tokens) or env.transport is None:
            today = now.date().isoformat()
            if state.waiting_notice_date != today:
                print(WAITING_LINE)
                state.waiting_notice_date = today
                if not dry_run:
                    try:
                        state.save(state_path)
                    except OSError:
                        print(f"{JOB}: could not save state", file=sys.stderr)
            return 0
        client = WithingsClient(
            env.transport, tokens, client_id, secret, clock=env.now, seed_refresh_token=seed
        )

    counts = Counts()

    def save_state() -> None:
        try:
            state.save(state_path)
        except OSError:
            raise ImportFailure("state write failed") from None

    try:
        if client is None:
            payload = read_json(env.fixture)  # type: ignore[arg-type]
            if not isinstance(payload, dict):
                raise ImportFailure("fixture malformed")
        else:
            try:
                updated_since = (
                    state.last_update - OVERLAP_DAYS * 86400 if state.last_update is not None else None
                )
                payload = client.fetch(_window_start(state, now), now, updated_since=updated_since)
            except WithingsError:
                raise ImportFailure("withings read failed") from None
        try:
            rows = rows_from_api(payload)
        except wm.MappingError:
            raise ImportFailure("mapping failed") from None
        counts.read = len(rows)
        batches = make_batches(rows)
        neotoma: Neotoma | None = None
        if env.neotoma_factory is not None:
            neotoma = BoundedNeotoma(env.neotoma_factory())
        if neotoma is None:
            if not dry_run:
                raise ImportFailure("neotoma unavailable")
            print(counts.line(mode) + " neotoma=not-checked")
            return 0
        write_batches(neotoma, batches, state, save_state, counts, dry_run=dry_run)
        print(counts.line(mode))
        if dry_run:
            return 0
        check_stale(neotoma, env.alerter, now)
    except Exception as exc:  # noqa: BLE001 — every failure is counted; only its type is logged
        failure = exc if isinstance(exc, ImportFailure) else ImportFailure(f"unexpected {type(exc).__name__}")
        print(counts.line(mode) + f" result=failed reason={failure.reason}")
        if dry_run:
            return 1
        if isinstance(failure, TokenFailure):
            env.alerter.alert(failure.reason, ALERT_TOKEN)
        state.consecutive_failures += 1
        if state.consecutive_failures == 2:
            env.alerter.alert("run failed twice in a row", ALERT_REPEATED_FAILURE)
        try:
            state.save(state_path)
        except OSError:
            print(f"{JOB}: could not save state", file=sys.stderr)
        return 1

    state.consecutive_failures = 0
    state.done_batches = []  # all written; the Neotoma key check covers reruns
    if client is not None:
        state.last_update = int(now.timestamp())
    env.alerter.clear(ALERT_REPEATED_FAILURE)
    env.alerter.clear(ALERT_TOKEN)
    save_state()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="read only; write nothing")
    parser.add_argument("--fixture", type=Path, help="API-shaped JSON file to read instead of Withings")
    args = parser.parse_args(argv)
    if args.fixture and not args.dry_run:
        parser.error("--fixture is only allowed with --dry-run")

    repo_root = Path(__file__).resolve().parents[3]
    sys.path.insert(0, str(repo_root))
    if not args.dry_run:
        from lib.daemon_runtime.checkout_identity import enforce_deploy_checkout

        enforce_deploy_checkout(
            JOB,
            Path(__file__).resolve(),
            why="Daily health import writes Withings readings to Neotoma.",
            plist_label=PLIST_LABEL,
        )
    # Loads the materialized dotenv in-process (the repo's credential path).
    import lib.daemon_runtime  # noqa: F401,E402

    environ = dict(os.environ)
    env = Environment(
        state_dir=default_state_dir(),
        now=lambda: datetime.now(timezone.utc),
        environ=environ,
        transport=httpx_transport,
        neotoma_factory=(lambda: LiveNeotoma()) if environ.get("NEOTOMA_BEARER_TOKEN") else None,
        alerter=NotifierAlerter(),
        fixture=args.fixture,
    )
    return run(env, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
