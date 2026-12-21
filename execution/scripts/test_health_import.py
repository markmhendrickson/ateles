"""Fixture tests for the daily Withings import (scale, workouts, sleep) (execution/daemons/health-import/).

They live here, not beside the job, so the existing ``execution/scripts`` CI
step runs them. The job's folder name has a hyphen, so its modules are loaded
by file path.

Every reading, id and token here is synthetic and generated in this file. No
test touches the network: the Withings API and Neotoma are fakes.
"""

from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import stat
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
JOB_DIR = REPO_ROOT / "execution" / "daemons" / "health-import"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _load(name: str) -> ModuleType:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, JOB_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


wm = _load("withings_mapping")  # first, so the job's own import finds this one
hi = _load("health_import")

NOW = datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc)
TZ_NAME = "Europe/Berlin"  # any zone with a daylight-saving change works
TZ = wm.zone(TZ_NAME)
DAYS = 40
CANARY = "CANARY-7f3e-do-not-log"
NEVER_USED = "-".join(["never", "used"])  # built from parts: no secret-shaped literal


@pytest.fixture(autouse=True)
def _private_umask():
    """Files and directories the tests plant are private, as the job's own are.

    The loader refuses state and token paths open to group or others; the
    tests that exercise that refusal set the modes explicitly with chmod.
    """
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


# ── synthetic fixtures ───────────────────────────────────────────────────────


def _epoch(dt: datetime) -> int:
    return int(dt.timestamp())


def api_payload(days: int = DAYS, end: datetime = NOW) -> dict[str, Any]:
    """Synthetic API-shaped data: one scale reading, workout and night per day."""
    groups, workouts, sleep = [], [], []
    for i in range(days):
        day = (end - timedelta(days=days - i)).replace(hour=7, minute=30, second=0, microsecond=0)
        groups.append(
            {
                "grpid": 1000 + i,
                "date": _epoch(day),
                "category": 1,
                "measures": [
                    {"type": 1, "value": 70000 + 10 * i, "unit": -3},
                    {"type": 8, "value": 1500 + i, "unit": -2},
                    {"type": 999, "value": 1, "unit": 0},
                ],
            }
        )
        workouts.append(
            {
                "category": 1,
                "startdate": _epoch(day + timedelta(hours=10)),
                "enddate": _epoch(day + timedelta(hours=11)),
                "data": {"calories": 100.5 + i, "steps": 3000 + i, "distance": 2000.0 + i},
            }
        )
        sleep.append(
            {
                "startdate": _epoch(day - timedelta(hours=8)),
                "enddate": _epoch(day - timedelta(minutes=30)),
                "data": {"lightsleepduration": 14000 + i, "deepsleepduration": 5000, "hr_average": 55},
            }
        )
    return {"measuregrps": groups, "workouts": workouts, "sleep": sleep}


class FakeNeotoma:
    """In-memory Neotoma. Tracks peak concurrency and every key written."""

    def __init__(self, delay: float = 0.0, fail_store_on: set[str] | None = None) -> None:
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.write_counts: dict[tuple[str, str], int] = {}
        self.store_calls: list[str] = []
        self.queried_keys: list[str] = []
        self.delay = delay
        self.fail_store_on = fail_store_on or set()
        self.newest: str | None = None
        self.corrupt_read_back = False
        self._lock = threading.Lock()
        self.in_flight = 0
        self.peak = 0

    def _enter(self) -> None:
        with self._lock:
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
        time.sleep(self.delay)

    def _exit(self) -> None:
        with self._lock:
            self.in_flight -= 1

    def existing_keys(self, entity_type, keys):
        self._enter()
        try:
            self.queried_keys.extend(keys)
            return {k for k in keys if (entity_type, k) in self.rows}
        finally:
            self._exit()

    def store(self, rows, idempotency_key):
        self._enter()
        try:
            if idempotency_key in self.fail_store_on:
                raise hi.ImportFailure("neotoma write HTTP 503")
            self.store_calls.append(idempotency_key)
            for row in rows:
                key = (row["entity_type"], wm.identity(row))
                self.rows[key] = {k: v for k, v in row.items() if k != "entity_type"}
                self.write_counts[key] = self.write_counts.get(key, 0) + 1
        finally:
            self._exit()

    def read_back(self, entity_type, keys):
        self._enter()
        try:
            out = {k: dict(self.rows[(entity_type, k)]) for k in keys if (entity_type, k) in self.rows}
            if self.corrupt_read_back:
                for row in out.values():
                    row["source"] = "something-else"
            return out
        finally:
            self._exit()

    def newest_scale_reading(self):
        if self.newest is not None:
            return self.newest
        stamps = [r["measured_at"] for (t, _), r in self.rows.items()
                  if t == wm.BODY and r.get("measurement_kind") == wm.SCALE_KIND and r.get("source") == wm.SOURCE]
        return max(stamps) if stamps else None


class FakeAlerter:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.cleared: list[str] = []

    def alert(self, reason, dedupe_key):
        self.sent.append((reason, dedupe_key))

    def clear(self, dedupe_key):
        self.cleared.append(dedupe_key)

    def keys(self) -> list[str]:
        return [k for _, k in self.sent]


class FakeWithings:
    """Fake transport: a token endpoint that rotates, and the scale, workout and sleep endpoints."""

    def __init__(self, payload: dict[str, Any], token_file: Path | None = None, refresh_ok: bool = True,
                 secret_tag: str = "") -> None:
        self.payload = payload
        self.token_file = token_file
        self.refresh_ok = refresh_ok
        self.refreshes = 0
        self.data_calls = 0
        self.tokens_on_disk_at_first_data_call: Any = None
        self.issued: list[str] = []
        self.refresh_tokens_seen: list[str] = []
        self.secret_tag = secret_tag

    def __call__(self, url, params, headers):
        if url == hi.TOKEN_URL:
            self.refreshes += 1
            self.refresh_tokens_seen.append(params["refresh_token"])
            if not self.refresh_ok:
                return {"status": 503, "error": f"invalid refresh {params['refresh_token']}"}
            new_refresh = f"{self.secret_tag}refresh-{self.refreshes}"
            self.issued.append(new_refresh)
            return {
                "status": 0,
                "body": {
                    "access_token": f"{self.secret_tag}access-{self.refreshes}",
                    "refresh_token": new_refresh,
                    "expires_in": 10800,
                },
            }
        assert headers["Authorization"].startswith("Bearer ")
        self.data_calls += 1
        if self.data_calls == 1 and self.token_file is not None:
            self.tokens_on_disk_at_first_data_call = json.loads(self.token_file.read_text())
        if url == hi.MEASURE_URL and params.get("action") == "getmeas":
            return {"status": 0, "body": {"measuregrps": self.payload["measuregrps"], "more": 0}}
        if url == hi.WORKOUTS_URL and params.get("action") == "getworkouts":
            return {"status": 0, "body": {"series": self.payload.get("workouts", []), "more": False}}
        if url == hi.SLEEP_URL and params.get("action") == "getsummary":
            return {"status": 0, "body": {"series": self.payload.get("sleep", []), "more": False}}
        raise AssertionError("unexpected endpoint")


def creds(tag: str = "") -> dict[str, str]:
    return {
        hi.CLIENT_ID_ENV: "synthetic-client-id",
        hi.CLIENT_SECRET_ENV: f"{tag}client-secret",
        hi.REFRESH_SEED_ENV: f"{tag}seed-refresh",
    }


def make_env(tmp_path: Path, neotoma: FakeNeotoma | None, transport=None, environ=None,
             alerter: FakeAlerter | None = None, fixture: Path | None = None, now: datetime = NOW,
             neotoma_factory=None, locale_profile=None) -> hi.Environment:
    if neotoma_factory is None and neotoma is not None:
        neotoma_factory = lambda: neotoma  # noqa: E731
    return hi.Environment(
        state_dir=tmp_path / "state",
        now=lambda: now,
        environ=environ if environ is not None else creds(),
        transport=transport,
        neotoma_factory=neotoma_factory,
        alerter=alerter or FakeAlerter(),
        fixture=fixture,
        locale_profile=locale_profile or (lambda: {"profile_key": "default", "timezone": TZ_NAME}),
    )


def fixture_file(tmp_path: Path, payload: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(payload or api_payload()))
    return path


def unique_rows(payload: dict[str, Any]) -> int:
    return len({(r["entity_type"], wm.identity(r)) for r in hi.rows_from_api(payload, TZ).rows})


# ── mapping: key parity between the live API and the CSV export ─────────────


def test_record_key_formats():
    rows = hi.rows_from_api(api_payload(days=1), TZ).rows
    by_type = {r["entity_type"]: r for r in rows}
    assert set(by_type) == {wm.EXERCISE, wm.SLEEP, wm.SUMMARY, wm.BODY}
    assert by_type[wm.EXERCISE]["record_key"].startswith("withings:activity:")
    assert by_type[wm.EXERCISE]["record_key"].count("|") == 2
    assert by_type[wm.EXERCISE]["record_key"].endswith("|Walk")
    assert by_type[wm.SLEEP]["record_key"].startswith("withings:sleep:")
    assert by_type[wm.SLEEP]["record_key"].count("|") == 1
    assert by_type[wm.SUMMARY]["record_key"].startswith("withings:other:")
    body = by_type[wm.BODY]
    assert "record_key" not in body
    assert body["measurement_kind"] == "scale" and body["source"] == "withings"
    assert wm.identity(body) == f"body_measurement:withings|scale|{body['measured_at']}"


@pytest.mark.parametrize("fixture_mode", [False, True])
def test_run_reports_mapping_skips_separately_from_existing_rows(tmp_path, capsys, fixture_mode):
    payload = api_payload(days=1)
    objective = dict(payload["measuregrps"][0], category=wm.CATEGORY_OBJECTIVE)
    payload["measuregrps"].append(objective)
    fixture = fixture_file(tmp_path, payload) if fixture_mode else None
    api = None if fixture_mode else FakeWithings(payload)
    env = make_env(tmp_path, None, transport=api, fixture=fixture)
    assert hi.run(env, dry_run=True) == 0
    out = capsys.readouterr().out
    assert "rows_read=4" in out  # scale summary + body, one workout, one night
    assert "rows_skipped=0" in out
    assert "objective_groups_skipped=1" in out
    assert "unknown_measures_skipped=1" in out


# ── writes: idempotency, resume, read-back, concurrency ──────────────────────


def test_first_run_writes_everything_and_second_run_writes_zero(tmp_path, capsys):
    payload = api_payload()
    neo = FakeNeotoma()
    env = make_env(tmp_path, neo, transport=FakeWithings(payload))
    assert hi.run(env, dry_run=False) == 0
    total = unique_rows(payload)
    assert len(neo.rows) == total
    first = capsys.readouterr().out
    assert f"rows_written={total}" in first and "readback=ok" in first

    calls_before = len(neo.store_calls)
    assert hi.run(make_env(tmp_path, neo, transport=FakeWithings(payload)), dry_run=False) == 0
    assert len(neo.store_calls) == calls_before
    out = capsys.readouterr().out
    assert "rows_written=0" in out
    assert all(n == 1 for n in neo.write_counts.values())


def test_crash_after_batch_resumes_at_next_batch_without_duplicates(tmp_path):
    payload = api_payload(days=120)  # two rows per reading: enough for 4+ batches
    batches = hi.make_batches(hi.rows_from_api(payload, TZ).rows)
    assert len(batches) >= 4
    crash_id = hi.batch_id(batches[2])
    neo = FakeNeotoma(fail_store_on={crash_id})
    assert hi.run(make_env(tmp_path, neo, transport=FakeWithings(payload)), dry_run=False) == 1

    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert hi.batch_id(batches[0]) in state["done_batches"]
    assert hi.batch_id(batches[1]) in state["done_batches"]
    assert crash_id not in state["done_batches"]
    # The watermark never passes the batch that failed.
    assert state["watermark"] <= max(wm.summary_date(r) for r in batches[1])

    neo.fail_store_on.clear()
    neo.queried_keys.clear()
    assert hi.run(make_env(tmp_path, neo, transport=FakeWithings(payload)), dry_run=False) == 0
    assert len(neo.rows) == unique_rows(payload)
    assert all(n == 1 for n in neo.write_counts.values()), "a row was written twice"
    # Finished batches are not even re-queried on resume.
    done_keys = {wm.identity(r) for b in batches[:2] for r in b}
    assert not done_keys & set(neo.queried_keys)


def test_read_back_mismatch_fails_the_run(tmp_path):
    neo = FakeNeotoma()
    neo.corrupt_read_back = True
    assert hi.run(make_env(tmp_path, neo, transport=FakeWithings(api_payload())), dry_run=False) == 1
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["done_batches"] == [] and state["watermark"] is None


def test_concurrency_never_exceeds_two(tmp_path):
    neo = FakeNeotoma(delay=0.01)
    assert hi.run(make_env(tmp_path, neo, transport=FakeWithings(api_payload(days=60))), dry_run=False) == 0
    assert neo.peak <= 2
    assert neo.peak == 2  # the instrument can see concurrency at all


def test_bounded_client_caps_in_flight_requests_from_many_threads():
    inner = FakeNeotoma(delay=0.02)
    bounded = hi.BoundedNeotoma(inner)
    threads = [threading.Thread(target=bounded.existing_keys, args=(wm.BODY, ["k"])) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert inner.peak == 2


# ── modes ────────────────────────────────────────────────────────────────────


def test_dry_run_writes_nothing(tmp_path, capsys):
    neo = FakeNeotoma()
    env = make_env(tmp_path, neo, fixture=fixture_file(tmp_path))
    assert hi.run(env, dry_run=True) == 0
    assert neo.store_calls == [] and neo.rows == {}
    assert not (tmp_path / "state").exists()
    out = capsys.readouterr().out
    assert "mode=dry-run" in out and "rows_written=0" in out


def test_dry_run_against_api_writes_nothing(tmp_path):
    neo = FakeNeotoma()
    assert hi.run(make_env(tmp_path, neo, transport=FakeWithings(api_payload())), dry_run=True) == 0
    assert neo.store_calls == []
    assert not (tmp_path / "state" / "state.json").exists()


def test_no_credentials_reports_waiting_once_a_day_and_exits_zero(tmp_path, capsys):
    alerter = FakeAlerter()
    env = make_env(tmp_path, FakeNeotoma(), transport=FakeWithings(api_payload()), environ={}, alerter=alerter)
    assert hi.run(env, dry_run=False) == 0
    assert capsys.readouterr().out.strip() == hi.WAITING_LINE
    assert hi.run(env, dry_run=False) == 0
    assert capsys.readouterr().out == ""
    later = make_env(tmp_path, FakeNeotoma(), transport=FakeWithings(api_payload()), environ={},
                     alerter=alerter, now=NOW + timedelta(days=1))
    assert hi.run(later, dry_run=False) == 0
    assert capsys.readouterr().out.strip() == hi.WAITING_LINE
    assert alerter.sent == []


# ── tokens ───────────────────────────────────────────────────────────────────


def test_refresh_writes_new_pair_before_use_and_keeps_previous_until_used(tmp_path):
    token_file = tmp_path / "state" / "withings_tokens.json"
    api = FakeWithings(api_payload(days=2), token_file=token_file)
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=api), dry_run=False) == 0
    on_disk = api.tokens_on_disk_at_first_data_call
    assert on_disk is not None, "the new pair was not on disk when first used"
    assert on_disk["current"]["refresh_token"] == "refresh-1"
    assert on_disk["previous"]["refresh_token"] == "seed-refresh"
    assert on_disk["current_used"] is False
    after = json.loads(token_file.read_text())
    assert after["current"]["refresh_token"] == "refresh-1"
    assert after["previous"] is None and after["current_used"] is True
    assert (token_file.stat().st_mode & 0o777) == 0o600


def test_failed_token_write_aborts_run_before_any_data_call(tmp_path, monkeypatch):
    def refuse(self, document):
        raise OSError("disk full")

    monkeypatch.setattr(hi.TokenStore, "save", refuse)
    api = FakeWithings(api_payload(days=2))
    alerter = FakeAlerter()
    neo = FakeNeotoma()
    assert hi.run(make_env(tmp_path, neo, transport=api, alerter=alerter), dry_run=False) == 1
    assert api.refreshes == 1 and api.data_calls == 0
    assert neo.store_calls == []
    assert hi.ALERT_TOKEN in alerter.keys()


def test_failed_refresh_alerts(tmp_path):
    alerter = FakeAlerter()
    api = FakeWithings(api_payload(days=2), refresh_ok=False)
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=api, alerter=alerter), dry_run=False) == 1
    assert api.data_calls == 0
    assert alerter.keys() == [hi.ALERT_TOKEN]


def test_unused_new_pair_falls_back_to_previous_refresh_token(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    hi.atomic_write_json(
        state_dir / "withings_tokens.json",
        {"current": {"access_token": "", "refresh_token": NEVER_USED, "expires_at": 0},
         "previous": {"access_token": "", "refresh_token": "older", "expires_at": 0},
         "current_used": False},
    )

    class RejectFirst(FakeWithings):
        def __call__(self, url, params, headers):
            if url == hi.TOKEN_URL and params["refresh_token"] == NEVER_USED:
                self.refresh_tokens_seen.append(NEVER_USED)
                return {"status": 503}
            return super().__call__(url, params, headers)

    api = RejectFirst(api_payload(days=2))
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=api), dry_run=False) == 0
    assert api.refresh_tokens_seen == [NEVER_USED, "older"]


# ── alerts ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("age_days, alerts", [(6, True), (4, False)])
def test_stale_scale_alert_fires_at_six_days_not_four(age_days, alerts):
    neo = FakeNeotoma()
    neo.newest = wm.clock_timestamp(NOW - timedelta(days=age_days), TZ)
    alerter = FakeAlerter()
    assert hi.check_stale(neo, alerter, NOW, TZ) is alerts
    assert (hi.ALERT_STALE in alerter.keys()) is alerts
    assert (hi.ALERT_STALE in alerter.cleared) is (not alerts)


def test_stale_alert_runs_after_a_successful_import(tmp_path):
    payload = api_payload(days=10, end=NOW - timedelta(days=6))
    alerter = FakeAlerter()
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=FakeWithings(payload), alerter=alerter),
                  dry_run=False) == 0
    assert hi.ALERT_STALE in alerter.keys()


def test_two_consecutive_failures_alert_once(tmp_path):
    def broken():
        raise hi.ImportFailure("neotoma read HTTP 503")

    alerter = FakeAlerter()
    env = make_env(tmp_path, None, transport=FakeWithings(api_payload(days=2)), alerter=alerter,
                   neotoma_factory=broken)
    assert hi.run(env, dry_run=False) == 1
    assert alerter.sent == []
    assert hi.run(env, dry_run=False) == 1
    assert hi.run(env, dry_run=False) == 1
    assert alerter.keys() == [hi.ALERT_REPEATED_FAILURE]

    ok = make_env(tmp_path, FakeNeotoma(), transport=FakeWithings(api_payload(days=2)), alerter=alerter)
    assert hi.run(ok, dry_run=False) == 0
    assert hi.ALERT_REPEATED_FAILURE in alerter.cleared
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["consecutive_failures"] == 0


def _refuse_state_writes(monkeypatch, after: int = 0) -> list[int]:
    """Make RunState.save fail from call ``after`` on; returns the call counter."""
    calls = [0]
    real = hi.RunState.save

    def save(self, path):
        calls[0] += 1
        if calls[0] > after:
            raise OSError("read-only state dir")
        real(self, path)

    monkeypatch.setattr(hi.RunState, "save", save)
    return calls


def test_failed_final_checkpoint_write_fails_the_run_and_alerts_at_once(tmp_path, capsys, monkeypatch):
    neo = FakeNeotoma()
    alerter = FakeAlerter()
    env = make_env(tmp_path, neo, transport=FakeWithings(api_payload(days=2)), alerter=alerter)
    batches = len(hi.make_batches(hi.rows_from_api(api_payload(days=2), TZ).rows))
    _refuse_state_writes(monkeypatch, after=batches)  # per-batch saves pass; the final one fails
    assert hi.run(env, dry_run=False) == 1
    assert "result=failed reason=state write failed" in capsys.readouterr().out
    assert alerter.sent == [("state write failed", hi.ALERT_STATE_WRITE)]
    assert hi.ALERT_STATE_WRITE not in alerter.cleared


def test_failed_batch_checkpoint_write_fails_the_run_and_alerts_at_once(tmp_path, capsys, monkeypatch):
    alerter = FakeAlerter()
    env = make_env(tmp_path, FakeNeotoma(), transport=FakeWithings(api_payload(days=2)), alerter=alerter)
    _refuse_state_writes(monkeypatch)
    assert hi.run(env, dry_run=False) == 1
    assert "result=failed reason=state write failed" in capsys.readouterr().out
    assert hi.ALERT_STATE_WRITE in alerter.keys()


def test_failed_state_write_without_a_timezone_alerts_at_once(tmp_path, monkeypatch):
    alerter = FakeAlerter()
    env = make_env(tmp_path, FakeNeotoma(), transport=FakeWithings(api_payload(days=2)),
                   locale_profile=lambda: {"profile_key": "default"}, alerter=alerter)
    _refuse_state_writes(monkeypatch)
    assert hi.run(env, dry_run=False) == 1
    assert alerter.sent == [("no timezone setting: refusing to run", hi.ALERT_NO_TZ),
                            ("state write failed", hi.ALERT_STATE_WRITE)]


def test_failed_state_write_while_waiting_for_credentials_alerts(tmp_path, monkeypatch):
    alerter = FakeAlerter()
    env = make_env(tmp_path, FakeNeotoma(), environ={}, alerter=alerter)
    _refuse_state_writes(monkeypatch)
    assert hi.run(env, dry_run=False) == 1
    assert alerter.sent == [("state write failed", hi.ALERT_STATE_WRITE)]


def test_successful_run_clears_the_state_write_alert(tmp_path):
    alerter = FakeAlerter()
    env = make_env(tmp_path, FakeNeotoma(), transport=FakeWithings(api_payload(days=2)), alerter=alerter)
    assert hi.run(env, dry_run=False) == 0
    assert hi.ALERT_STATE_WRITE in alerter.cleared


# ── secrets never reach a log line ───────────────────────────────────────────


def test_no_secret_value_appears_in_any_output(tmp_path, capsys, caplog):
    caplog.set_level("DEBUG")
    environ = creds(tag=CANARY)
    alerter = FakeAlerter()
    # Success path.
    api = FakeWithings(api_payload(days=3), secret_tag=CANARY)
    assert hi.run(make_env(tmp_path / "a", FakeNeotoma(), transport=api, environ=environ, alerter=alerter),
                  dry_run=False) == 0
    assert any(CANARY in t for t in api.issued), "the canary never reached the code under test"
    # Failed refresh: the error body echoes the refresh token back.
    bad = FakeWithings(api_payload(days=3), refresh_ok=False, secret_tag=CANARY)
    assert hi.run(make_env(tmp_path / "b", FakeNeotoma(), transport=bad, environ=environ, alerter=alerter),
                  dry_run=False) == 1
    # Failed token write.
    bad_dir = tmp_path / "c" / "state"
    bad_dir.mkdir(parents=True)
    (bad_dir / "withings_tokens.json").write_text("{not json " + CANARY)
    assert hi.run(make_env(tmp_path / "c", FakeNeotoma(), transport=api, environ=environ, alerter=alerter),
                  dry_run=False) == 1

    out = capsys.readouterr()
    text = out.out + out.err + caplog.text + json.dumps(alerter.sent)
    assert text.strip(), "nothing was logged, so the check proves nothing"
    assert CANARY not in text
    for i in range(1, 4):
        assert f"{CANARY}access-{i}" not in text


def test_log_lines_carry_no_health_values(tmp_path, capsys):
    payload = api_payload(days=3)
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=FakeWithings(payload)), dry_run=False) == 0
    out = capsys.readouterr().out
    assert "70.0" not in out and "withings:" not in out


# ── launcher ─────────────────────────────────────────────────────────────────


def test_plist_template_renders_to_a_daily_job_from_the_deploy_checkout():
    tmpl = (JOB_DIR / "com.ateles.health-import.plist.tmpl").read_text()
    plist = plistlib.loads(tmpl.replace("<HOME>", "/Users/someone").encode())
    assert plist["Label"] == hi.PLIST_LABEL
    assert plist["ProgramArguments"][1].endswith("/ateles-rc-src/execution/daemons/health-import/health_import.py")
    assert plist["WorkingDirectory"] == "/Users/someone/ateles-rc-src"
    assert plist["StartCalendarInterval"] == {"Hour": 8, "Minute": 30}
    assert plist["RunAtLoad"] is False
    env = plist["EnvironmentVariables"]
    assert not [k for k in env if any(w in k for w in ("TOKEN", "SECRET", "KEY", "WITHINGS"))]


# ── review fixes: late sync, unexpected errors, split scale groups ──────────


def test_later_runs_ask_withings_for_updates_since_last_success(tmp_path):
    class Recording(FakeWithings):
        def __init__(self, payload):
            super().__init__(payload)
            self.params = []

        def __call__(self, url, params, headers):
            if url != hi.TOKEN_URL:
                self.params.append(dict(params))
            return super().__call__(url, params, headers)

    first = Recording(api_payload(days=2))
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=first), dry_run=False) == 0
    assert all("lastupdate" not in p for p in first.params)
    later = NOW + timedelta(days=1)
    second = Recording(api_payload(days=2))
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=second, now=later), dry_run=False) == 0
    expected = int(NOW.timestamp()) - hi.OVERLAP_DAYS * 86400
    assert [p.get("lastupdate") for p in second.params] == [expected] * 3  # scale, workouts, sleep


# The data_fields Withings documents for getworkouts
# (developer.withings.com/api-reference, Measure v2 - Getworkouts).
DOCUMENTED_WORKOUT_DATA_FIELDS = frozenset({
    "calories", "intensity", "manual_distance", "manual_calories", "hr_average", "hr_min", "hr_max",
    "hr_zone_0", "hr_zone_1", "hr_zone_2", "hr_zone_3", "pause_duration", "algo_pause_duration",
    "spo2_average", "steps", "distance", "elevation", "pool_laps", "strokes", "pool_length",
})


def test_workout_request_asks_only_for_documented_data_fields(tmp_path):
    class Recording(FakeWithings):
        def __init__(self, payload):
            super().__init__(payload)
            self.params = []

        def __call__(self, url, params, headers):
            if params.get("action") == "getworkouts":
                self.params.append(dict(params))
            return super().__call__(url, params, headers)

    transport = Recording(api_payload(days=2))
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=transport), dry_run=False) == 0
    assert transport.params
    for params in transport.params:
        requested = set(params["data_fields"].split(","))
        assert requested <= DOCUMENTED_WORKOUT_DATA_FIELDS, requested - DOCUMENTED_WORKOUT_DATA_FIELDS
        assert "elevation" in requested


# The data_fields Withings documents for getsummary (Sleep v2 - Getsummary), the
# subset this job could request.
DOCUMENTED_SLEEP_DATA_FIELDS = frozenset({
    "lightsleepduration", "deepsleepduration", "remsleepduration", "wakeupduration", "wakeupcount",
    "durationtosleep", "durationtowakeup", "snoring", "snoringepisodecount", "hr_average", "hr_min",
    "hr_max", "rr_average", "rr_min", "rr_max", "sleep_score", "total_sleep_time", "total_timeinbed",
    "sleep_efficiency", "sleep_latency", "wakeup_latency", "waso", "nb_rem_episodes", "asleepduration",
    "out_of_bed_count", "night_events", "breathing_disturbances_intensity", "apnea_hypopnea_index",
})


def test_sleep_request_asks_only_for_documented_data_fields():
    requested = set(hi.SLEEP_DATA_FIELDS.split(","))
    assert requested <= DOCUMENTED_SLEEP_DATA_FIELDS, requested - DOCUMENTED_SLEEP_DATA_FIELDS


def test_unexpected_error_is_counted_and_logged_by_type_only(tmp_path, capsys):
    def broken():
        raise RuntimeError(CANARY)

    alerter = FakeAlerter()
    for _ in range(2):
        env = make_env(tmp_path, None, transport=FakeWithings(api_payload(days=2)), alerter=alerter,
                       neotoma_factory=broken)
        assert hi.run(env, dry_run=False) == 1
    assert alerter.keys() == [hi.ALERT_REPEATED_FAILURE]
    out = capsys.readouterr()
    assert "reason=unexpected" in out.out
    assert CANARY not in out.out + out.err


def test_scale_groups_with_the_same_timestamp_are_merged():
    stamp = _epoch(NOW - timedelta(days=1))
    payload = {
        "measuregrps": [
            {"date": stamp, "category": 1, "measures": [{"type": 1, "value": 70000, "unit": -3}]},
            {"date": stamp, "category": 1, "measures": [{"type": 8, "value": 1500, "unit": -2}]},
        ],
        "workouts": [],
        "sleep": [],
    }
    batches = hi.make_batches(hi.rows_from_api(payload, TZ).rows)
    rows = [r for b in batches for r in b]
    assert len(rows) == 2  # one summary and one body measurement
    for row in rows:
        assert row["weight_kg"] == 70.0 and row["fat_mass_kg"] == 15.0


# ── review round 1 ───────────────────────────────────────────────────────────

# A. A live dry run may rewrite the token file, and only that file.


def test_live_dry_run_rewrites_token_file_only_when_a_refresh_happened(tmp_path, monkeypatch):
    token_file = tmp_path / "state" / "withings_tokens.json"
    writes: list[str] = []
    real_write = hi.atomic_write_json

    def spy(path, document):
        writes.append(Path(path).name)
        real_write(path, document)

    monkeypatch.setattr(hi, "atomic_write_json", spy)
    neo = FakeNeotoma()
    api = FakeWithings(api_payload(days=2))
    assert hi.run(make_env(tmp_path, neo, transport=api), dry_run=True) == 0
    assert api.refreshes == 1
    assert writes and set(writes) == {"withings_tokens.json"}  # atomic writer, token file only
    assert json.loads(token_file.read_text())["current"]["refresh_token"] == "refresh-1"
    assert (token_file.stat().st_mode & 0o777) == 0o600
    assert sorted(os.listdir(token_file.parent)) == ["withings_tokens.json"]  # no temp file, no state
    assert neo.store_calls == []

    writes.clear()
    before = token_file.read_bytes()
    again = FakeWithings(api_payload(days=2))
    assert hi.run(make_env(tmp_path, neo, transport=again), dry_run=True) == 0
    assert again.refreshes == 0 and again.data_calls > 0
    assert writes == [] and token_file.read_bytes() == before


# B. An existence answer that cannot be validated refuses the write.


class FakeResponse:
    def __init__(self, document: Any, status_code: int = 200) -> None:
        self.status_code = status_code
        self._document = document

    def json(self) -> Any:
        return self._document


class FakeNeotomaServer:
    """The writer and the ``/entities/query`` endpoint LiveNeotoma talks to."""

    base_url = "http://neotoma.invalid"

    def __init__(self, broken_answer: Any = None) -> None:
        self.broken_answer = broken_answer
        self.stored: list[dict[str, Any]] = []
        self.store_calls: list[str] = []
        self.queries: list[dict[str, Any]] = []

    def store(self, rows, idempotency_key):
        self.store_calls.append(idempotency_key)
        self.stored.extend(dict(r) for r in rows)

    def post(self, url, json, headers, timeout):
        assert url.endswith("/entities/query")
        if self.broken_answer is not None:
            return FakeResponse(self.broken_answer)
        rows = [r for r in self.stored if r["entity_type"] == json["entity_type"]]
        self.queries.append(json)
        for name, cond in (json.get("snapshot_filters") or {}).items():
            if cond["op"] == "eq":
                rows = [r for r in rows if r.get(name) == cond["value"]]
            else:
                rows = [r for r in rows if r.get(name) in cond["value"]]
        if json.get("sort_by"):
            rows = sorted(rows, key=lambda r: r["measured_at"], reverse=True)
        rows = rows[: json["limit"]]
        snaps = [{"snapshot": {k: v for k, v in r.items() if k != "entity_type"}} for r in rows]
        return FakeResponse({"entities": snaps})

    def live(self) -> Any:
        return hi.LiveNeotoma(writer=self, bearer="synthetic-bearer", post=self.post)


BROKEN_EXISTENCE_ANSWERS = {
    "entities key missing": {"total": 0},
    "entities not a list": {"entities": {"record_key": "x"}},
    "row not an object": {"entities": ["withings:other:x"]},
    "row without identity field": {"entities": [{"snapshot": {"source": "withings"}}]},
}


@pytest.mark.parametrize("answer", BROKEN_EXISTENCE_ANSWERS.values(), ids=BROKEN_EXISTENCE_ANSWERS.keys())
def test_unvalidated_existence_answer_stores_nothing_and_fails(tmp_path, capsys, answer):
    server = FakeNeotomaServer(broken_answer=answer)
    env = make_env(tmp_path, None, transport=FakeWithings(api_payload(days=3)),
                   neotoma_factory=server.live)
    assert hi.run(env, dry_run=False) == 1
    assert server.store_calls == [] and server.stored == []
    out = capsys.readouterr().out
    assert "result=failed reason=neotoma read" in out and "rows_written=0" in out
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["last_update"] is None and state["done_batches"] == []


@pytest.mark.parametrize("answer", BROKEN_EXISTENCE_ANSWERS.values(), ids=BROKEN_EXISTENCE_ANSWERS.keys())
def test_parse_entities_rejects_unvalidated_answers(answer):
    with pytest.raises(hi.ImportFailure):
        hi.parse_entities(answer, ("record_key",))


def test_valid_empty_existence_answer_allows_writing_and_second_run_writes_nothing(tmp_path, capsys):
    server = FakeNeotomaServer()
    payload = api_payload(days=3)
    env = make_env(tmp_path, None, transport=FakeWithings(payload), neotoma_factory=server.live)
    assert hi.run(env, dry_run=False) == 0
    assert len(server.stored) == unique_rows(payload)
    assert "readback=ok" in capsys.readouterr().out
    calls = len(server.store_calls)
    env = make_env(tmp_path, None, transport=FakeWithings(payload), neotoma_factory=server.live,
                   now=NOW + timedelta(hours=1))
    assert hi.run(env, dry_run=False) == 0
    assert len(server.store_calls) == calls  # body rows matched by canonical name, not record_key
    assert "rows_written=0" in capsys.readouterr().out


def test_body_existence_matches_every_identity_field(tmp_path):
    server = FakeNeotomaServer()
    stamp = "2026-03-01 07:30:00"
    # Same instant, other kind: not the scale reading.
    server.stored.append({"entity_type": wm.BODY, "source": "withings",
                          "measurement_kind": "blood_pressure_heart_rate", "measured_at": stamp})
    live = server.live()
    key = f"body_measurement:withings|scale|{stamp}"
    assert live.existing_keys(wm.BODY, [key]) == set()
    server.stored.append({"entity_type": wm.BODY, "source": "withings",
                          "measurement_kind": "scale", "measured_at": stamp})
    assert live.existing_keys(wm.BODY, [key]) == {key}


# C. An unreadable Withings response never advances the checkpoint.


class ScalePages(FakeWithings):
    """Answers each scale call with the next scripted response."""

    def __init__(self, payload, responses):
        super().__init__(payload)
        self.responses = list(responses)
        self.offsets: list[Any] = []

    def __call__(self, url, params, headers):
        if url == hi.MEASURE_URL:
            self.data_calls += 1
            self.offsets.append(params.get("offset"))
            return self.responses.pop(0)
        return super().__call__(url, params, headers)


def _page(groups, **extra):
    return {"status": 0, "body": {"measuregrps": groups, **extra}}


LATER = NOW + timedelta(days=1)


def _groups(days: int = 3, end: datetime = LATER) -> list[dict[str, Any]]:
    return api_payload(days=days, end=end)["measuregrps"]


UNREADABLE_PAGES = {
    "body missing": [{"status": 0}],
    "body not an object": [{"status": 0, "body": ["measuregrps"]}],
    "records missing": [{"status": 0, "body": {"more": 0}}],
    "records null": [_page(None, more=0)],
    "records not a list": [_page({"date": 1}, more=0)],
    "record not an object": [_page(["reading"], more=0)],
    "more missing": [_page(_groups())],
    "more null": [_page(_groups(), more=None)],
    "more a string": [_page(_groups(), more="0")],
    "more a float": [_page(_groups(), more=0.0)],
    "more a boolean": [_page(_groups(), more=False)],
    "status a boolean": [{"status": False, "body": {"measuregrps": _groups(), "more": 0}}],
    "status a string": [{"status": "0", "body": {"measuregrps": _groups(), "more": 0}}],
    "next offset a boolean": [_page(_groups(), more=1, offset=True)],
    "next offset missing": [_page(_groups(), more=1)],
    "next offset a string": [_page(_groups(), more=1, offset="3")],
    "next offset not advancing": [_page(_groups(), more=1, offset=0)],
    "second page more missing": [_page(_groups(), more=1, offset=3), _page([])],
    "second page records missing": [_page(_groups(), more=1, offset=3), {"status": 0, "body": {"more": 0}}],
}


def _first_successful_run(tmp_path, neo) -> bytes:
    assert hi.run(make_env(tmp_path, neo, transport=FakeWithings(api_payload(days=2))), dry_run=False) == 0
    state_path = tmp_path / "state" / "state.json"
    assert json.loads(state_path.read_text())["last_update"] == int(NOW.timestamp())
    return state_path.read_bytes()


def _assert_checkpoint_unmoved(tmp_path, before: bytes) -> None:
    """Every state field is as it was, except the failure counter, which counts this run."""
    old = json.loads(before)
    new = json.loads((tmp_path / "state" / "state.json").read_text())
    assert new["consecutive_failures"] == old["consecutive_failures"] + 1
    del old["consecutive_failures"], new["consecutive_failures"]
    assert new == old
    assert new["last_update"] == int(NOW.timestamp())


def _watermarks(doc: dict[str, Any]) -> dict[str, Any]:
    return {"scale": doc["last_update"], **doc["stream_updates"]}


def _assert_only_unread_stream_held(tmp_path, before: bytes, unread: str) -> None:
    """The stream whose read failed keeps its watermark; the streams read whole advance to LATER."""
    old = json.loads(before)
    new = json.loads((tmp_path / "state" / "state.json").read_text())
    assert new["consecutive_failures"] == old["consecutive_failures"] + 1
    assert new["version"] == hi.STATE_VERSION and new["done_batches"] == []
    held, moved = _watermarks(old), _watermarks(new)
    assert moved[unread] == held[unread] == int(NOW.timestamp())
    assert {k: v for k, v in moved.items() if k != unread} == {
        k: int(LATER.timestamp()) for k in moved if k != unread}


@pytest.mark.parametrize("responses", UNREADABLE_PAGES.values(), ids=UNREADABLE_PAGES.keys())
def test_unreadable_withings_page_refuses_and_leaves_the_checkpoint(tmp_path, capsys, responses):
    neo = FakeNeotoma()
    before = _first_successful_run(tmp_path, neo)
    calls = len(neo.store_calls)
    capsys.readouterr()

    api = ScalePages({}, responses)
    assert hi.run(make_env(tmp_path, neo, transport=api, now=LATER), dry_run=False) == 1
    assert "result=failed reason=withings read failed streams=scale" in capsys.readouterr().out
    assert api.responses == [], "the run stopped before every scripted page was read"
    assert len(neo.store_calls) == calls
    _assert_only_unread_stream_held(tmp_path, before, "scale")


def test_paged_read_follows_the_offset_to_the_final_page(tmp_path):
    groups = _groups(days=4)
    api = ScalePages({}, [_page(groups[:2], more=1, offset=2), _page(groups[2:], more=0, offset=0)])
    client = hi.WithingsClient(api, hi.TokenStore(tmp_path / "tokens.json"), "id", "secret",
                               clock=lambda: NOW, seed_refresh_token="seed")
    assert client.fetch(NOW.date(), NOW) == {"measuregrps": groups, "workouts": [], "sleep": []}
    assert api.offsets == [None, 2]


def test_genuinely_empty_withings_page_counts_as_empty(tmp_path):
    neo = FakeNeotoma()
    api = ScalePages({}, [_page([], more=0)])
    assert hi.run(make_env(tmp_path, neo, transport=api), dry_run=False) == 0
    assert neo.rows == {}
    assert json.loads((tmp_path / "state" / "state.json").read_text())["last_update"] == int(NOW.timestamp())


# F. Workouts and sleep: every unreadable response refuses the run and moves no checkpoint.


class SeriesPages(FakeWithings):
    """Answers one series endpoint (workouts or sleep) with scripted responses; the rest as usual."""

    def __init__(self, payload, action, responses):
        super().__init__(payload)
        self.action = action
        self.responses = list(responses)
        self.offsets: list[Any] = []

    def __call__(self, url, params, headers):
        if url != hi.TOKEN_URL and params.get("action") == self.action:
            self.data_calls += 1
            self.offsets.append(params.get("offset"))
            return self.responses.pop(0)
        return super().__call__(url, params, headers)


SERIES_ACTIONS = {"workouts": "getworkouts", "sleep": "getsummary"}


def _series_page(records, **extra):
    return {"status": 0, "body": {"series": records, **extra}}


def _series(kind: str, days: int = 3) -> list[dict[str, Any]]:
    return api_payload(days=days, end=LATER)[kind]


def _with(kind: str, index: int, **changes: Any) -> list[dict[str, Any]]:
    """The kind's records, with record ``index`` changed (a value of ``...`` removes the key)."""
    records = _series(kind)
    record = dict(records[index])
    for key, value in changes.items():
        if value is ...:
            record.pop(key, None)
        else:
            record[key] = value
    records[index] = record
    return records


def _unreadable_series_cases() -> dict[str, tuple[str, list[dict[str, Any]], str]]:
    """id -> (kind, scripted responses, the failure reason the run reports)."""
    cases: dict[str, tuple[str, list[dict[str, Any]], str]] = {}
    for kind in SERIES_ACTIONS:
        read, mapped = "withings read failed", "mapping failed"
        pages = {
            # Response body and record list.
            "body missing": ([{"status": 0}], read),
            "body not an object": ([{"status": 0, "body": ["series"]}], read),
            "records missing": ([{"status": 0, "body": {"more": False}}], read),
            "records null": ([_series_page(None, more=False)], read),
            "records not a list": ([_series_page({"startdate": 1}, more=False)], read),
            "record not an object": ([_series_page(["night"], more=False)], read),
            # Pagination marker: Withings documents ``more`` as a boolean here.
            "more missing": ([_series_page(_series(kind))], read),
            "more null": ([_series_page(_series(kind), more=None)], read),
            "more a string": ([_series_page(_series(kind), more="false")], read),
            "more an integer": ([_series_page(_series(kind), more=0)], read),
            "next offset missing": ([_series_page(_series(kind), more=True)], read),
            "next offset a string": ([_series_page(_series(kind), more=True, offset="3")], read),
            "next offset not advancing": ([_series_page(_series(kind), more=True, offset=0)], read),
            "second page more missing": (
                [_series_page(_series(kind), more=True, offset=3), _series_page([])], read),
            "second page records missing": (
                [_series_page(_series(kind), more=True, offset=3), {"status": 0, "body": {"more": False}}], read),
            # Data container of one record.
            "data missing": ([_series_page(_with(kind, 1, data=...), more=False)], mapped),
            "data null": ([_series_page(_with(kind, 1, data=None), more=False)], mapped),
            "data a list": ([_series_page(_with(kind, 1, data=[["calories", 1]]), more=False)], mapped),
            "data a string": ([_series_page(_with(kind, 1, data="{}"), more=False)], mapped),
            # Span of one record.
            "startdate missing": ([_series_page(_with(kind, 1, startdate=...), more=False)], mapped),
            "enddate a string": ([_series_page(_with(kind, 1, enddate="1773900000"), more=False)], mapped),
        }
        if kind == "workouts":
            pages["category a string"] = ([_series_page(_with(kind, 1, category="1"), more=False)], mapped)
        for name, (responses, reason) in pages.items():
            cases[f"{kind}: {name}"] = (kind, responses, reason)
    return cases


UNREADABLE_SERIES = _unreadable_series_cases()


@pytest.mark.parametrize("kind,responses,reason", UNREADABLE_SERIES.values(), ids=UNREADABLE_SERIES.keys())
def test_unreadable_workout_or_sleep_response_refuses_and_leaves_the_checkpoint(
    tmp_path, capsys, kind, responses, reason
):
    neo = FakeNeotoma()
    before = _first_successful_run(tmp_path, neo)
    rows_before = dict(neo.rows)
    calls = len(neo.store_calls)
    capsys.readouterr()

    api = SeriesPages(api_payload(days=3, end=LATER), SERIES_ACTIONS[kind], responses)
    assert hi.run(make_env(tmp_path, neo, transport=api, now=LATER), dry_run=False) == 1
    assert f"result=failed reason={reason}" in capsys.readouterr().out
    assert api.responses == [], "the run stopped before every scripted page was read"
    if reason == "mapping failed":
        # A read that maps badly fails the whole run: nothing is written, nothing moves.
        assert len(neo.store_calls) == calls
        assert neo.rows == rows_before
        _assert_checkpoint_unmoved(tmp_path, before)
        return
    # An unreadable stream contributes nothing and keeps its watermark; the
    # streams read whole are stored and advance.
    entity = wm.EXERCISE if kind == "workouts" else wm.SLEEP
    assert {k for k in neo.rows if k[0] == entity} == {k for k in rows_before if k[0] == entity}
    assert len(neo.rows) > len(rows_before)
    _assert_only_unread_stream_held(tmp_path, before, kind)


def test_workouts_and_sleep_are_written_with_their_stored_keys(tmp_path):
    neo = FakeNeotoma()
    payload = api_payload(days=2)
    assert hi.run(make_env(tmp_path, neo, transport=FakeWithings(payload)), dry_run=False) == 0
    activity = sorted(k for (t, k) in neo.rows if t == wm.EXERCISE)
    sleep = sorted(k for (t, k) in neo.rows if t == wm.SLEEP)
    assert activity == sorted(wm.activity_from_api(w, TZ)["record_key"] for w in payload["workouts"])
    assert sleep == sorted(wm.sleep_from_api(n, TZ)["record_key"] for n in payload["sleep"])
    assert all(k.startswith("withings:activity:") and k.endswith("|Walk") for k in activity)
    first = neo.rows[(wm.EXERCISE, activity[0])]
    assert first["steps"] == 3000 and first["calories"] == 100.5 and first["distance_m"] == 2000.0
    night = neo.rows[(wm.SLEEP, sleep[0])]
    assert night["light_s"] == 14000 and night["deep_s"] == 5000 and night["hr_average"] == 55


@pytest.mark.parametrize("kind", SERIES_ACTIONS)
def test_series_read_follows_a_boolean_more_to_the_final_page(tmp_path, kind):
    records = _series(kind, days=4)
    api = SeriesPages({"measuregrps": []}, SERIES_ACTIONS[kind],
                      [_series_page(records[:2], more=True, offset=2), _series_page(records[2:], more=False)])
    client = hi.WithingsClient(api, hi.TokenStore(tmp_path / "tokens.json"), "id", "secret",
                               clock=lambda: NOW, seed_refresh_token="seed")
    assert client.fetch(NOW.date(), NOW)[kind] == records
    assert api.offsets == [None, 2]


@pytest.mark.parametrize("kind", SERIES_ACTIONS)
def test_genuinely_empty_workout_or_sleep_page_counts_as_empty(tmp_path, kind):
    neo = FakeNeotoma()
    api = SeriesPages(api_payload(days=2), SERIES_ACTIONS[kind], [_series_page([], more=False)])
    assert hi.run(make_env(tmp_path, neo, transport=api), dry_run=False) == 0
    entity = wm.EXERCISE if kind == "workouts" else wm.SLEEP
    assert not [k for (t, k) in neo.rows if t == entity]
    assert json.loads((tmp_path / "state" / "state.json").read_text())["last_update"] == int(NOW.timestamp())


@pytest.mark.parametrize("kind", SERIES_ACTIONS)
def test_fixture_without_a_workout_or_sleep_list_refuses(tmp_path, capsys, kind):
    payload = api_payload(days=2)
    del payload[kind]
    env = make_env(tmp_path, FakeNeotoma(), fixture=fixture_file(tmp_path, payload))
    assert hi.run(env, dry_run=True) == 1
    assert "result=failed reason=mapping failed" in capsys.readouterr().out


# E. Identity is built in exactly the shape the one-off import stored.


REPEATED_HOUR = [datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc),  # 02:30 summer time
                 datetime(2026, 10, 25, 1, 30, tzinfo=timezone.utc)]  # 02:30 again, winter time


def test_two_readings_in_the_repeated_daylight_saving_hour_keep_two_identities(tmp_path):
    groups = [{"date": _epoch(m), "category": 1, "measures": [{"type": 1, "value": 70000 + i, "unit": -3}]}
              for i, m in enumerate(REPEATED_HOUR)]
    rows = hi.rows_from_api({"measuregrps": groups, "workouts": [], "sleep": []}, TZ).rows
    first, second = rows[:2], rows[2:]
    # The first occurrence keeps the stored plain clock; the second carries its offset.
    assert first[0]["record_key"] == "withings:other:2026-10-25 02:30:00"
    assert second[0]["record_key"] == "withings:other:2026-10-25 02:30:00+01:00"
    assert wm.identity(second[1]) == "body_measurement:withings|scale|2026-10-25 02:30:00+01:00"
    assert wm.summary_date(second[1]) == "2026-10-25"
    batches = hi.make_batches(rows)
    assert sum(len(b) for b in batches) == 4, "a separate reading was merged away"

    neo = FakeNeotoma()
    payload = {"measuregrps": groups}
    assert hi.run(make_env(tmp_path, neo, transport=FakeWithings(payload), now=REPEATED_HOUR[1] + timedelta(hours=1)),
                  dry_run=False) == 0
    weights = sorted(r["weight_kg"] for (t, _), r in neo.rows.items() if t == wm.BODY)
    assert weights == [70.0, 70.001]


@pytest.mark.parametrize("value", [None, "", "Not/AZone"])
def test_run_refuses_without_a_timezone_setting(tmp_path, capsys, value):
    profile = {"profile_key": "default"}
    if value is not None:
        profile["timezone"] = value
    api = FakeWithings(api_payload(days=2))
    neo = FakeNeotoma()
    alerter = FakeAlerter()
    env = make_env(tmp_path, neo, transport=api, locale_profile=lambda: profile, alerter=alerter)
    assert hi.run(env, dry_run=False) == 1
    assert capsys.readouterr().out.strip() == hi.NO_TZ_LINE
    assert api.refreshes == 0 and api.data_calls == 0 and neo.store_calls == []
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["consecutive_failures"] == 1 and state["last_update"] is None
    assert alerter.sent == [("no timezone setting: refusing to run", hi.ALERT_NO_TZ)]

    assert hi.run(env, dry_run=False) == 1
    assert hi.run(env, dry_run=False) == 1
    assert all(key == hi.ALERT_NO_TZ for _, key in alerter.sent)
    assert all(not value or value not in reason for reason, _ in alerter.sent)

    ok = make_env(tmp_path, neo, transport=FakeWithings(api_payload(days=2)), alerter=alerter)
    assert hi.run(ok, dry_run=False) == 0
    assert json.loads((tmp_path / "state" / "state.json").read_text())["consecutive_failures"] == 0
    assert hi.ALERT_NO_TZ in alerter.cleared


def test_api_run_uses_locale_timezone_for_csv_identity(tmp_path, capsys):
    moment = datetime(2026, 3, 20, 22, 30, tzinfo=timezone.utc)
    payload = {"measuregrps": [{"date": _epoch(moment), "category": 1,
                                 "measures": [{"type": 1, "value": 70000, "unit": -3}]}]}
    csv_rows = wm.scale_from_csv({"Date": "2026-03-20 23:30:00", "Weight (kg)": "70"},
                                 wm.zone("Europe/Madrid"))
    neo = FakeNeotoma()
    for row in csv_rows:
        neo.rows[(row["entity_type"], wm.identity(row))] = row
    env = make_env(tmp_path / "correct", neo, transport=FakeWithings(payload),
                   now=moment + timedelta(hours=1),
                   locale_profile=lambda: {"profile_key": "default", "timezone": "Europe/Madrid"})
    assert hi.run(env, dry_run=False) == 0
    assert "rows_written=0" in capsys.readouterr().out
    assert {wm.identity(row) for row in csv_rows} <= set(neo.queried_keys)

    wrong = FakeNeotoma()
    for row in csv_rows:
        wrong.rows[(row["entity_type"], wm.identity(row))] = row
    env = make_env(tmp_path / "wrong", wrong, transport=FakeWithings(payload),
                   now=moment + timedelta(hours=1),
                   locale_profile=lambda: {"profile_key": "default", "timezone": "UTC"})
    assert hi.run(env, dry_run=False) == 0
    assert "rows_written=2" in capsys.readouterr().out
    assert not {wm.identity(row) for row in csv_rows} & set(wrong.queried_keys)


@pytest.mark.parametrize("profile", [None, {"profile_key": "other", "timezone": "Europe/Madrid"},
                                     {"profile_key": "default", "timezone": "bad/zone"}])
def test_missing_or_wrong_locale_profile_refuses_and_alerts(tmp_path, profile):
    api = FakeWithings(api_payload(days=1))
    alerter = FakeAlerter()
    env = make_env(tmp_path, FakeNeotoma(), transport=api, alerter=alerter,
                   locale_profile=lambda: profile)
    assert hi.run(env, dry_run=False) == 1
    assert api.refreshes == api.data_calls == 0
    assert hi.ALERT_NO_TZ in alerter.keys()


def test_unreadable_locale_profile_refuses_and_alerts(tmp_path):
    api = FakeWithings(api_payload(days=1))
    alerter = FakeAlerter()

    def unreadable():
        raise OSError("synthetic locale read failure")

    env = make_env(tmp_path, FakeNeotoma(), transport=api, alerter=alerter,
                   locale_profile=unreadable)
    assert hi.run(env, dry_run=False) == 1
    assert api.refreshes == api.data_calls == 0
    assert hi.ALERT_NO_TZ in alerter.keys()


def test_body_existence_answer_that_fills_the_limit_is_refused():
    server = FakeNeotomaServer()
    stamp = "2026-03-01 07:30:00"
    for i in range(4):  # other kinds at the same instant fill the page
        server.stored.append({"entity_type": wm.BODY, "source": "withings",
                              "measurement_kind": f"other-{i}", "measured_at": stamp})
    with pytest.raises(hi.ImportFailure):
        server.live().existing_keys(wm.BODY, [f"body_measurement:withings|scale|{stamp}"])


# Round 2: stale-scale query set, unreadable measure groups.


def _body(kind: str, stamp: str, source: str = "withings") -> dict[str, Any]:
    return {"entity_type": wm.BODY, "source": source, "measurement_kind": kind, "measured_at": stamp}


def test_newer_non_scale_record_does_not_suppress_the_stale_alert():
    server = FakeNeotomaServer()
    old = wm.clock_timestamp(NOW - timedelta(days=6), TZ)
    fresh = wm.clock_timestamp(NOW - timedelta(hours=1), TZ)
    server.stored += [_body("scale", old), _body("blood_pressure_heart_rate", fresh),
                      _body("scale", fresh, source="other-device")]
    live = server.live()
    assert live.newest_scale_reading() == old
    assert server.queries[-1]["snapshot_filters"] == {
        "measurement_kind": {"op": "eq", "value": "scale"}, "source": {"op": "eq", "value": "withings"}}
    alerter = FakeAlerter()
    assert hi.check_stale(live, alerter, NOW, TZ) is True
    assert alerter.keys() == [hi.ALERT_STALE]


def test_newer_scale_record_clears_the_stale_alert():
    server = FakeNeotomaServer()
    server.stored += [_body("scale", wm.clock_timestamp(NOW - timedelta(days=6), TZ)),
                      _body("scale", wm.clock_timestamp(NOW - timedelta(hours=1), TZ))]
    alerter = FakeAlerter()
    assert hi.check_stale(server.live(), alerter, NOW, TZ) is False
    assert alerter.sent == [] and alerter.cleared == [hi.ALERT_STALE]


def test_newest_scale_answer_of_another_kind_is_refused():
    server = FakeNeotomaServer(broken_answer={"entities": [{"snapshot": {
        "source": "withings", "measurement_kind": "blood_pressure_heart_rate",
        "measured_at": "2026-03-20 07:30:00"}}]})
    with pytest.raises(hi.ImportFailure):
        server.live().newest_scale_reading()


UNREADABLE_GROUPS = {
    "group not an object": "group",
    "measures missing": {"date": 1773900000, "category": 1},
    "measures null": {"date": 1773900000, "category": 1, "measures": None},
    "measures not a list": {"date": 1773900000, "category": 1, "measures": {"type": 1, "value": 7, "unit": 0}},
    "measure not an object": {"date": 1773900000, "category": 1, "measures": ["weight"]},
    # Withings documents these as integers; Python would convert each of these.
    "date a boolean": {"date": True, "category": 1, "measures": [{"type": 1, "value": 70000, "unit": -3}]},
    "date a string": {"date": "1773900000", "category": 1, "measures": [{"type": 1, "value": 70000, "unit": -3}]},
    "type a boolean": {"date": 1773900000, "category": 1, "measures": [{"type": True, "value": 70000, "unit": -3}]},
    "type missing": {"date": 1773900000, "category": 1, "measures": [{"value": 70000, "unit": -3}]},
    "value a boolean": {"date": 1773900000, "category": 1, "measures": [{"type": 1, "value": True, "unit": -3}]},
    "value a string": {"date": 1773900000, "category": 1, "measures": [{"type": 1, "value": "70000", "unit": -3}]},
    "value a float": {"date": 1773900000, "category": 1, "measures": [{"type": 1, "value": 70000.0, "unit": -3}]},
    "unit a boolean": {"date": 1773900000, "category": 1, "measures": [{"type": 1, "value": 70000, "unit": False}]},
}


@pytest.mark.parametrize("group", UNREADABLE_GROUPS.values(), ids=UNREADABLE_GROUPS.keys())
def test_unreadable_measure_group_fails_and_keeps_last_update(tmp_path, capsys, group):
    neo = FakeNeotoma()
    before = _first_successful_run(tmp_path, neo)
    calls = len(neo.store_calls)
    rows_before = dict(neo.rows)
    capsys.readouterr()

    payload = api_payload(days=3, end=LATER)
    payload["measuregrps"].append(group)
    assert hi.run(make_env(tmp_path, neo, transport=FakeWithings(payload), now=LATER), dry_run=False) == 1
    # A group that is not an object is refused by the page reader; the rest by the mapping.
    out = capsys.readouterr().out
    if "result=failed reason=withings read failed streams=scale" in out:
        # The scale read fails alone: workouts and sleep are still stored and advance.
        assert not [k for k in neo.rows if k[0] in (wm.BODY, wm.SUMMARY) and k not in rows_before]
        _assert_only_unread_stream_held(tmp_path, before, "scale")
        return
    assert "result=failed reason=mapping failed" in out
    assert len(neo.store_calls) == calls
    _assert_checkpoint_unmoved(tmp_path, before)


def test_measure_group_with_an_empty_measures_list_is_empty(tmp_path):
    payload = api_payload(days=2)
    payload["measuregrps"].append({"date": _epoch(NOW - timedelta(hours=2)), "category": 1, "measures": []})
    assert wm.scale_from_api(payload["measuregrps"][-1], TZ) == []
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=FakeWithings(payload)), dry_run=False) == 0
    assert json.loads((tmp_path / "state" / "state.json").read_text())["last_update"] == int(NOW.timestamp())


# ── Round 3: an absent file is a fresh start; malformed present content refuses ─

_FULL_STATE = {"watermark": None, "done_batches": [], "consecutive_failures": 0,
               "waiting_notice_date": None, "last_update": None}
_PAIR = {"access_token": "", "refresh_token": "-".join(["stored", "refresh"]), "expires_at": 0}

MALFORMED_STATE = [
    "null", "42", '"text"', "true", "[]", "{}", "{not json",
    json.dumps({k: v for k, v in _FULL_STATE.items() if k != "done_batches"}),
    json.dumps({**_FULL_STATE, "done_batches": "2026-01"}),
    json.dumps({**_FULL_STATE, "done_batches": [1, 2]}),
    json.dumps({**_FULL_STATE, "consecutive_failures": "3"}),
    json.dumps({**_FULL_STATE, "consecutive_failures": True}),
    json.dumps({**_FULL_STATE, "consecutive_failures": -1}),
    json.dumps({**_FULL_STATE, "watermark": 20260101}),
    json.dumps({**_FULL_STATE, "last_update": "1700000000"}),
]

MALFORMED_TOKENS = [
    "null", "42", '"text"', "[]", "{}", "{not json",
    json.dumps({"current": None, "previous": None, "current_used": False}),
    json.dumps({"current": {"access_token": ""}, "previous": None, "current_used": False}),
    json.dumps({"current": {**_PAIR, "expires_at": "0"}, "previous": None, "current_used": False}),
    json.dumps({"current": _PAIR, "previous": "older", "current_used": False}),
    json.dumps({"current": _PAIR, "previous": None}),
    json.dumps({"current": _PAIR, "previous": None, "current_used": "no"}),
]


@pytest.mark.parametrize("content", MALFORMED_STATE)
def test_malformed_present_state_file_refuses_before_any_call(tmp_path, capsys, content):
    state_file = tmp_path / "state" / "state.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text(content)
    api = FakeWithings(api_payload(days=2))
    neo = FakeNeotoma()
    alerter = FakeAlerter()
    assert hi.run(make_env(tmp_path, neo, transport=api, alerter=alerter), dry_run=False) == 1
    err = capsys.readouterr().err
    assert "state file unreadable (" in err and "refusing to run" in err
    assert neo.store_calls == [] and api.refreshes == 0 and api.data_calls == 0
    assert state_file.read_text() == content  # the checkpoint is not advanced or replaced
    assert alerter.sent


@pytest.mark.parametrize("content", MALFORMED_STATE)
def test_runstate_load_raises_on_malformed_present_file(tmp_path, content):
    path = tmp_path / "state.json"
    path.write_text(content)
    with pytest.raises((hi.ImportFailure, ValueError)):
        hi.RunState.load(path)


def test_runstate_load_starts_fresh_only_when_the_file_is_absent(tmp_path):
    assert hi.RunState.load(tmp_path / "missing.json") == hi.RunState()
    path = tmp_path / "state.json"
    batch = "health-import-" + "a" * 32
    hi.RunState(watermark="2026-03-01", done_batches=[batch], consecutive_failures=1,
                last_update=1700000000).save(path)
    loaded = hi.RunState.load(path)
    assert loaded.watermark == "2026-03-01" and loaded.done_batches == [batch]
    assert loaded.consecutive_failures == 1 and loaded.last_update == 1700000000


@pytest.mark.parametrize("content", MALFORMED_TOKENS)
def test_malformed_present_token_file_refuses_even_with_a_seed(tmp_path, content):
    token_file = tmp_path / "state" / "withings_tokens.json"
    token_file.parent.mkdir(parents=True)
    token_file.write_text(content)
    api = FakeWithings(api_payload(days=2))
    neo = FakeNeotoma()
    alerter = FakeAlerter()
    assert creds()[hi.REFRESH_SEED_ENV]  # a seed is configured, and must not be used
    assert hi.run(make_env(tmp_path, neo, transport=api, alerter=alerter), dry_run=False) == 1
    assert api.refreshes == 0 and api.data_calls == 0
    assert neo.store_calls == []
    assert token_file.read_text() == content
    assert hi.ALERT_TOKEN in alerter.keys()


@pytest.mark.parametrize("content", MALFORMED_TOKENS)
def test_token_store_load_raises_on_malformed_present_file(tmp_path, content):
    path = tmp_path / "withings_tokens.json"
    path.write_text(content)
    with pytest.raises(hi.TokenFailure):
        hi.TokenStore(path).load()


def test_token_store_load_returns_none_only_when_absent(tmp_path):
    assert hi.TokenStore(tmp_path / "missing.json").load() is None
    doc = {"current": _PAIR, "previous": None, "current_used": True}
    hi.atomic_write_json(tmp_path / "t.json", doc)
    assert hi.TokenStore(tmp_path / "t.json").load() == doc


@pytest.mark.parametrize("content", [None, "null", "[]", "{not json"])
def test_absent_or_malformed_fixture_refuses_without_writes(tmp_path, content):
    fixture = tmp_path / "fixture.json"
    if content is not None:
        fixture.write_text(content)
    neo = FakeNeotoma()
    assert hi.run(make_env(tmp_path, neo, fixture=fixture), dry_run=False) == 1
    assert neo.store_calls == []


# ── Part 2: one classifier for every loader; only ABSENT starts fresh ───────

# Each case plants something present but unreadable at the path a loader reads.
# os.lstat sees every one of them, so none may be taken as an absent file.


def _dangling_symlink(path: Path) -> None:
    path.symlink_to(path.parent / "gone.json")


def _directory(path: Path) -> None:
    path.mkdir()


def _no_permission(path: Path) -> None:
    path.write_text("{}")
    path.chmod(0)


UNREADABLE_PATHS = {
    "dangling symlink": (_dangling_symlink, "dangling symlink"),
    "directory": (_directory, "not a regular file"),
    "unreadable permissions": (_no_permission, "permission denied"),
    "empty file": (lambda p: p.write_text(""), "malformed"),
    "scalar JSON": (lambda p: p.write_text("42"), "not a JSON object"),
    "list JSON": (lambda p: p.write_text("[]"), "not a JSON object"),
}

skip_if_root = pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0,
                                  reason="root reads a mode-000 file")


def _cases() -> list[Any]:
    return [pytest.param(plant, reason, id=name,
                         marks=[skip_if_root] if name == "unreadable permissions" else [])
            for name, (plant, reason) in UNREADABLE_PATHS.items()]


def _plant(path: Path, plant) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    plant(path)


def _restore(path: Path) -> None:
    if not path.is_symlink() and path.is_file():
        path.chmod(0o600)  # so pytest can clean up the temp dir


@pytest.mark.parametrize("plant,reason", _cases())
def test_classifier_names_each_unreadable_present_path(tmp_path, plant, reason):
    path = tmp_path / "x.json"
    _plant(path, plant)
    try:
        found = hi.load_json_object(path)
        assert found.status == hi.UNREADABLE and found.reason == reason
        assert not hi.path_absent(path)
    finally:
        _restore(path)


def test_classifier_absent_only_when_nothing_is_at_the_path(tmp_path):
    assert hi.load_json_object(tmp_path / "missing.json").status == hi.ABSENT
    assert hi.path_absent(tmp_path / "missing.json")
    # Missing directories under real ones are absence too (a fresh run).
    assert hi.load_json_object(tmp_path / "no-dir" / "deeper" / "missing.json").status == hi.ABSENT
    assert not (tmp_path / "no-dir").exists()
    (tmp_path / "file").write_text("{}")
    # A parent that is a file is not absence.
    assert hi.load_json_object(tmp_path / "file" / "x.json").status == hi.UNREADABLE
    assert not hi.path_absent(tmp_path / "file" / "x.json")


def test_classifier_reads_an_object_but_refuses_a_symlink_to_one(tmp_path):
    (tmp_path / "real.json").write_text('{"a": 1}')
    (tmp_path / "link.json").symlink_to(tmp_path / "real.json")
    found = hi.load_json_object(tmp_path / "real.json")
    assert found.status == hi.READABLE and found.document == {"a": 1}
    assert hi.load_json_object(tmp_path / "link.json").status == hi.UNREADABLE


@pytest.mark.parametrize("plant,reason", _cases())
def test_runstate_load_refuses_an_unreadable_present_path(tmp_path, plant, reason):
    path = tmp_path / "state.json"
    _plant(path, plant)
    try:
        with pytest.raises(hi.ImportFailure) as raised:
            hi.RunState.load(path)
        assert raised.value.reason == f"state file {reason}"
    finally:
        _restore(path)


@pytest.mark.parametrize("plant,reason", _cases())
def test_run_refuses_an_unreadable_state_path_before_any_call(tmp_path, capsys, plant, reason):
    path = tmp_path / "state" / "state.json"
    _plant(path, plant)
    api = FakeWithings(api_payload(days=2))
    neo = FakeNeotoma()
    alerter = FakeAlerter()
    try:
        assert hi.run(make_env(tmp_path, neo, transport=api, alerter=alerter), dry_run=False) == 1
    finally:
        _restore(path)
    assert f"state file unreadable (state file {reason}); refusing to run" in capsys.readouterr().err
    assert neo.store_calls == [] and api.refreshes == 0 and api.data_calls == 0
    assert alerter.sent
    # No checkpoint was written over what was there, and no token file appeared.
    assert sorted(p.name for p in path.parent.iterdir()) == ["state.json"]
    assert os.path.lexists(path)


@pytest.mark.parametrize("plant,reason", _cases())
def test_token_store_load_refuses_an_unreadable_present_path(tmp_path, plant, reason):
    path = tmp_path / "withings_tokens.json"
    _plant(path, plant)
    try:
        with pytest.raises(hi.TokenFailure) as raised:
            hi.TokenStore(path).load()
        assert raised.value.reason == f"token file {reason}"
    finally:
        _restore(path)


@pytest.mark.parametrize("plant,reason", _cases())
def test_run_refuses_an_unreadable_token_path_even_with_a_seed(tmp_path, capsys, plant, reason):
    path = tmp_path / "state" / "withings_tokens.json"
    _plant(path, plant)
    api = FakeWithings(api_payload(days=2))
    neo = FakeNeotoma()
    alerter = FakeAlerter()
    assert creds()[hi.REFRESH_SEED_ENV]  # a seed is configured, and must not be used
    try:
        assert hi.run(make_env(tmp_path, neo, transport=api, alerter=alerter), dry_run=False) == 1
    finally:
        _restore(path)
    assert f"reason=token file {reason}" in capsys.readouterr().out
    assert api.refreshes == 0 and api.data_calls == 0
    assert neo.store_calls == []
    assert hi.ALERT_TOKEN in alerter.keys()
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["last_update"] is None and state["watermark"] is None and state["done_batches"] == []


def test_dangling_token_symlink_without_a_seed_is_not_waiting_for_consent(tmp_path, capsys):
    path = tmp_path / "state" / "withings_tokens.json"
    _plant(path, _dangling_symlink)
    environ = {k: v for k, v in creds().items() if k != hi.REFRESH_SEED_ENV}
    neo = FakeNeotoma()
    alerter = FakeAlerter()
    api = FakeWithings(api_payload(days=2))
    assert hi.run(make_env(tmp_path, neo, transport=api, environ=environ, alerter=alerter),
                  dry_run=False) == 1
    out = capsys.readouterr().out
    assert hi.WAITING_LINE not in out and "reason=token file dangling symlink" in out
    assert hi.ALERT_TOKEN in alerter.keys() and neo.store_calls == []
    assert api.refreshes == 0 and api.data_calls == 0


@pytest.mark.parametrize("credentials_present", [False, True])
@pytest.mark.parametrize("already_waiting", [False, True])
def test_unreadable_token_refuses_before_consent_branch(
    tmp_path, capsys, credentials_present, already_waiting
):
    path = tmp_path / "state" / "withings_tokens.json"
    _plant(path, _dangling_symlink)
    if already_waiting:
        hi.RunState(waiting_notice_date=NOW.date().isoformat()).save(path.parent / "state.json")
    environ = creds() if credentials_present else {}
    api = FakeWithings(api_payload(days=1))
    alerter = FakeAlerter()
    neo = FakeNeotoma()
    assert hi.run(make_env(tmp_path, neo, transport=api, environ=environ, alerter=alerter),
                  dry_run=False) == 1
    out = capsys.readouterr().out
    assert hi.WAITING_LINE not in out
    assert "reason=token file dangling symlink" in out
    assert hi.ALERT_TOKEN in alerter.keys()
    assert api.refreshes == api.data_calls == 0 and neo.store_calls == []


def test_absent_token_and_missing_credentials_still_waits(tmp_path, capsys):
    environ = {}
    alerter = FakeAlerter()
    assert hi.run(make_env(tmp_path, FakeNeotoma(), environ=environ, alerter=alerter),
                  dry_run=False) == 0
    assert capsys.readouterr().out.strip() == hi.WAITING_LINE
    assert alerter.sent == []


@pytest.mark.parametrize("plant,reason", _cases())
def test_run_refuses_an_unreadable_fixture_path(tmp_path, capsys, plant, reason):
    path = tmp_path / "fixture.json"
    _plant(path, plant)
    neo = FakeNeotoma()
    try:
        assert hi.run(make_env(tmp_path, neo, fixture=path), dry_run=True) == 1
    finally:
        _restore(path)
    assert f"reason=fixture {reason}" in capsys.readouterr().out
    assert neo.store_calls == []


@pytest.mark.parametrize("value", ["not a date", "", 12345, "2026-03-21", "1999-12-31"])
def test_invalid_saved_watermark_refuses_before_network(tmp_path, value):
    path = tmp_path / "state" / "state.json"
    path.parent.mkdir()
    path.write_text(json.dumps({**_FULL_STATE, "watermark": value}))
    api = FakeWithings(api_payload(days=1))
    alerter = FakeAlerter()
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=api, alerter=alerter),
                  dry_run=False) == 1
    assert api.refreshes == api.data_calls == 0
    assert alerter.sent
    assert json.loads(path.read_text())["watermark"] == value


@pytest.mark.parametrize("value,expected", [
    (None, None), ("2026-03-19", "2026-03-19"),
    ("2026-03-19T13:00:00Z", "2026-03-19"),
])
def test_valid_or_missing_saved_watermark_loads(tmp_path, value, expected):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({**_FULL_STATE, "watermark": value}))
    assert hi.RunState.load(path, now=NOW).watermark == expected


@pytest.mark.parametrize("field,value", [
    ("done_batches", ["unknown"]),
    ("waiting_notice_date", "not a date"),
    ("waiting_notice_date", "2026-03-21"),
    ("last_update", 0),
    ("last_update", int(NOW.timestamp()) + 1),
])
def test_other_malformed_saved_fields_refuse(tmp_path, field, value):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({**_FULL_STATE, field: value}))
    with pytest.raises(hi.ImportFailure, match="state file malformed"):
        hi.RunState.load(path, now=NOW)


@pytest.mark.parametrize("target,kind", [
    ("state_dir", "dangling"), ("parent", "dangling"),
    ("state_file", "dangling"), ("token_file", "dangling"),
    ("state_dir", "loop"), ("parent", "file"), ("parent", "permission"),
    ("state_file", "valid_symlink"), ("token_file", "valid_symlink"),
])
def test_unsafe_state_paths_refuse_before_any_network_call(tmp_path, target, kind):
    api = FakeWithings(api_payload(days=1))
    alerter = FakeAlerter()
    env = make_env(tmp_path, FakeNeotoma(), transport=api, alerter=alerter)
    if target == "parent":
        env.state_dir = tmp_path / "outer" / "state"
        path = tmp_path / "outer"
    else:
        path = env.state_dir if target == "state_dir" else env.state_dir / (
            "state.json" if target == "state_file" else "withings_tokens.json"
        )
        if target != "state_dir":
            env.state_dir.mkdir()
    if kind == "dangling":
        path.symlink_to(tmp_path / "missing")
    elif kind == "loop":
        path.symlink_to(path)
    elif kind == "file":
        path.write_text("{}")
    elif kind == "valid_symlink":
        real = tmp_path / "real.json"
        real.write_text(json.dumps(_FULL_STATE if target == "state_file" else {
            "current": _PAIR, "previous": None, "current_used": True,
        }))
        path.symlink_to(real)
    else:
        path.mkdir()
        path.chmod(0)
    try:
        assert hi.run(env, dry_run=False) == 1
    finally:
        if kind == "permission":
            path.chmod(0o700)
    assert api.refreshes == api.data_calls == 0
    assert alerter.sent


def test_missing_multi_level_state_dir_is_a_fresh_run(tmp_path):
    root = tmp_path / "missing-parent"
    neo = FakeNeotoma()
    env = make_env(tmp_path, neo, fixture=fixture_file(tmp_path))
    env.state_dir = root / "deeper" / "state"
    assert hi.run(env, dry_run=True) == 0
    assert not root.exists()
    assert hi.run(env, dry_run=False) == 0
    assert neo.store_calls
    for level in (root, root / "deeper", env.state_dir):
        assert level.is_dir() and not level.is_symlink()
        assert level.stat().st_mode & 0o777 == 0o700
    assert (env.state_dir / "state.json").is_file()


def test_fixture_symlink_parent_refuses_before_locale_lookup(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "fixture.json").write_text(json.dumps(api_payload(days=1)))
    alias = tmp_path / "alias"
    alias.symlink_to(real)
    called = []

    def locale():
        called.append(True)
        raise AssertionError("locale lookup must not run")

    alerter = FakeAlerter()
    env = make_env(tmp_path, FakeNeotoma(), fixture=alias / "fixture.json",
                   locale_profile=locale, alerter=alerter)
    assert hi.run(env, dry_run=True) == 1
    assert called == []
    assert alerter.sent


def test_absent_files_under_real_state_directory_start_fresh(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    assert hi.RunState.load(state_dir / "state.json", now=NOW) == hi.RunState()
    assert hi.TokenStore(state_dir / "withings_tokens.json").load() is None


def test_atomic_write_refuses_symlink_destination_and_parent(tmp_path):
    destination = tmp_path / "state.json"
    destination.symlink_to(tmp_path / "missing")
    with pytest.raises(OSError):
        hi.atomic_write_json(destination, _FULL_STATE)
    destination.unlink()
    parent = tmp_path / "alias"
    parent.symlink_to(tmp_path)
    with pytest.raises(OSError):
        hi.atomic_write_json(parent / "state.json", _FULL_STATE)


# ── state and token permissions ──────────────────────────────────────────────


def _stored_pair_value() -> str:
    # Built from parts so no secret-shaped literal sits in the source.
    return "-".join(["stored", "refresh", CANARY])


def _plant_tokens(state_dir: Path, mode: int = 0o600) -> Path:
    state_dir.mkdir(mode=0o700, exist_ok=True)
    pair = {"access_token": "", "expires_at": 0}
    pair["refresh_token"] = _stored_pair_value()
    path = state_dir / "withings_tokens.json"
    path.write_text(json.dumps({"current": pair, "previous": None, "current_used": True}))
    path.chmod(mode)
    return path


def _no_network(url, params, headers):
    raise AssertionError("no Withings call may happen before the permission check")


def _no_neotoma():
    raise AssertionError("no Neotoma call may happen before the permission check")


def _refusing_env(tmp_path: Path, alerter: FakeAlerter, environ=None) -> hi.Environment:
    env = make_env(tmp_path, None, transport=_no_network, alerter=alerter, environ=environ)
    env.neotoma_factory = _no_neotoma
    return env


def _assert_one_alert_naming(alerter: FakeAlerter, path: Path, mode: str) -> None:
    assert len(alerter.sent) == 1, alerter.sent
    reason, _ = alerter.sent[0]
    assert str(path) in reason and mode in reason
    assert CANARY not in reason and _stored_pair_value() not in reason


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_token_file_open_to_group_or_others_is_refused_before_any_call(tmp_path, capsys, mode):
    path = _plant_tokens(tmp_path / "state", mode)
    alerter = FakeAlerter()
    assert hi.run(_refusing_env(tmp_path, alerter), dry_run=False) == 1
    _assert_one_alert_naming(alerter, path, f"{mode:04o}")
    assert alerter.keys() == [hi.ALERT_TOKEN]
    out = capsys.readouterr()
    assert CANARY not in out.out + out.err
    assert path.stat().st_mode & 0o777 == mode  # nothing was rewritten


def test_private_token_file_is_used(tmp_path):
    path = _plant_tokens(tmp_path / "state", 0o600)
    api = FakeWithings(api_payload(days=2), token_file=path)
    alerter = FakeAlerter()
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=api, alerter=alerter),
                  dry_run=False) == 0
    assert api.refresh_tokens_seen[0] == _stored_pair_value()
    assert alerter.sent == []


@pytest.mark.parametrize("mode", [0o755, 0o750])
def test_state_directory_open_to_group_or_others_is_refused_before_any_call(tmp_path, mode):
    state_dir = tmp_path / "state"
    _plant_tokens(state_dir)
    state_dir.chmod(mode)
    alerter = FakeAlerter()
    assert hi.run(_refusing_env(tmp_path, alerter), dry_run=False) == 1
    _assert_one_alert_naming(alerter, state_dir, f"{mode:04o}")
    assert alerter.keys() == [hi.ALERT_UNSAFE_STATE]
    assert sorted(os.listdir(state_dir)) == ["withings_tokens.json"]  # no state written


@pytest.mark.parametrize("mode", [0o755, 0o750])
def test_seed_token_is_not_used_under_a_state_directory_open_to_others(tmp_path, mode):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state_dir.chmod(mode)
    alerter = FakeAlerter()
    assert hi.run(_refusing_env(tmp_path, alerter), dry_run=False) == 1
    _assert_one_alert_naming(alerter, state_dir, f"{mode:04o}")
    assert os.listdir(state_dir) == []


def test_private_state_directory_is_accepted(tmp_path):
    state_dir = tmp_path / "state"
    path = _plant_tokens(state_dir)
    state_dir.chmod(0o700)
    api = FakeWithings(api_payload(days=2), token_file=path)
    alerter = FakeAlerter()
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=api, alerter=alerter),
                  dry_run=False) == 0
    assert alerter.sent == [] and api.data_calls > 0


def test_run_state_file_open_to_others_is_refused(tmp_path):
    state_dir = tmp_path / "state"
    _plant_tokens(state_dir)
    state_path = state_dir / "state.json"
    hi.RunState().save(state_path)
    state_path.chmod(0o644)
    alerter = FakeAlerter()
    assert hi.run(_refusing_env(tmp_path, alerter), dry_run=False) == 1
    _assert_one_alert_naming(alerter, state_path, "0644")
    assert alerter.keys() == [hi.ALERT_UNSAFE_STATE]
    with pytest.raises(hi.UnsafeStateFailure):
        hi.RunState.load(state_path, now=NOW)


def test_state_owned_by_another_user_is_refused(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    token_path = _plant_tokens(state_dir)
    other = os.geteuid() + 1
    monkeypatch.setattr(hi.os, "geteuid", lambda: other)
    alerter = FakeAlerter()
    assert hi.run(_refusing_env(tmp_path, alerter), dry_run=False) == 1
    assert alerter.keys() == [hi.ALERT_UNSAFE_STATE]
    assert "unsafe owner" in alerter.sent[0][0] and str(state_dir) in alerter.sent[0][0]
    with pytest.raises(hi.TokenFailure, match="unsafe owner"):
        hi.TokenStore(token_path).load()


def test_token_file_owned_by_another_user_is_refused(tmp_path, monkeypatch):
    token_path = _plant_tokens(tmp_path / "state")
    real_fstat = os.fstat
    other = os.geteuid() + 1

    def fstat(fd):
        info = real_fstat(fd)
        if stat.S_ISREG(info.st_mode):
            fields = list(info)
            fields[4] = other  # st_uid of the opened token file only
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(hi.os, "fstat", fstat)
    with pytest.raises(hi.TokenFailure, match="unsafe owner") as caught:
        hi.TokenStore(token_path).load()
    assert str(token_path) in caught.value.reason and CANARY not in caught.value.reason


def test_atomic_write_creates_a_private_directory_and_file(tmp_path):
    previous = os.umask(0o022)  # a permissive umask must not leak into the result
    try:
        path = tmp_path / "new" / "state" / "state.json"
        hi.atomic_write_json(path, {"a": 1})
    finally:
        os.umask(previous)
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert os.stat(path.parent).st_mode & 0o777 == 0o700
    assert os.stat(path.parent.parent).st_mode & 0o777 == 0o700
    assert hi.load_json_object(path, private=True).status == hi.READABLE


def test_atomic_write_refuses_a_directory_open_to_others(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    state_dir.chmod(0o755)
    with pytest.raises(OSError):
        hi.atomic_write_json(state_dir / "state.json", {"a": 1})
    assert os.listdir(state_dir) == []


def test_fixture_file_keeps_its_ordinary_checks(tmp_path):
    fixture = fixture_file(tmp_path)
    fixture.chmod(0o644)
    assert hi.run(make_env(tmp_path, FakeNeotoma(), fixture=fixture), dry_run=True) == 0


# ── private reads only through a checked directory descriptor ────────────────


def _record_file_opens(monkeypatch, name: str) -> list[Any]:
    """Record every os.open of ``name`` (by bare name or full path)."""
    opened: list[Any] = []
    real_open = os.open

    def recording_open(path, flags, *args, **kwargs):
        if Path(str(path)).name == name:
            opened.append(path)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(hi.os, "open", recording_open)
    return opened


def _appear_after_dir_check(monkeypatch, plant, on_call: int = 1) -> None:
    """Run ``plant`` right after the ``on_call``-th directory check found it absent."""
    real = hi._open_private_dir
    calls = {"n": 0}

    def racing(directory):
        fd, reason = real(directory)
        calls["n"] += 1
        if calls["n"] == on_call and fd is None and reason is None:
            plant()
        return fd, reason

    monkeypatch.setattr(hi, "_open_private_dir", racing)


@pytest.mark.parametrize("mode", [0o644, 0o600])
def test_token_file_appearing_after_absent_directory_is_absent_and_never_opened(
        tmp_path, monkeypatch, mode):
    state_dir = tmp_path / "state"
    _appear_after_dir_check(monkeypatch, lambda: _plant_tokens(state_dir, mode))
    opened = _record_file_opens(monkeypatch, "withings_tokens.json")
    assert hi.TokenStore(state_dir / "withings_tokens.json").load() is None
    assert opened == []


@pytest.mark.parametrize("mode", [0o644, 0o600])
def test_state_file_appearing_after_absent_directory_is_absent_and_never_opened(
        tmp_path, monkeypatch, mode):
    state_dir = tmp_path / "state"
    path = state_dir / "state.json"

    def plant():
        state_dir.mkdir(mode=0o700)
        path.write_text(json.dumps(_FULL_STATE))
        path.chmod(mode)

    _appear_after_dir_check(monkeypatch, plant)
    opened = _record_file_opens(monkeypatch, "state.json")
    assert hi.RunState.load(path, now=NOW) == hi.RunState()
    assert opened == []


def test_racing_open_token_file_never_reaches_the_network(tmp_path, monkeypatch):
    # The state-file load is the first directory check, the token load the
    # second; the 0644 token appears right after the second found nothing.
    state_dir = tmp_path / "state"
    _appear_after_dir_check(monkeypatch, lambda: _plant_tokens(state_dir, 0o644), on_call=2)
    environ = {k: v for k, v in creds().items() if k != hi.REFRESH_SEED_ENV}
    env = _refusing_env(tmp_path, FakeAlerter(), environ=environ)
    assert hi.run(env, dry_run=True) == 0  # waiting for consent; the token was not read


def test_missing_dir_descriptor_is_absent_never_unchecked(tmp_path, monkeypatch):
    path = _plant_tokens(tmp_path / "state", 0o644)
    monkeypatch.setattr(hi, "_open_private_dir", lambda directory: (None, None))
    opened = _record_file_opens(monkeypatch, path.name)
    assert hi.load_json_object(path, private=True).status == hi.ABSENT
    assert opened == []


def test_atomic_write_refuses_when_the_directory_check_finds_nothing(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    monkeypatch.setattr(hi, "_open_private_dir", lambda directory: (None, None))
    with pytest.raises(OSError, match="state directory missing"):
        hi.atomic_write_json(state_dir / "state.json", {"a": 1})
    assert os.listdir(state_dir) == []


def _before_open_of(monkeypatch, name: str, action) -> None:
    real_open = os.open
    done = {"once": False}

    def racing_open(path, flags, *args, **kwargs):
        if Path(str(path)).name == name and not done["once"]:
            done["once"] = True
            action()
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(hi.os, "open", racing_open)


def test_mode_widened_between_stat_and_open_is_refused_on_the_descriptor(
        tmp_path, monkeypatch):
    path = _plant_tokens(tmp_path / "state", 0o600)
    _before_open_of(monkeypatch, path.name, lambda: path.chmod(0o644))
    with pytest.raises(hi.TokenFailure, match="unsafe permissions") as caught:
        hi.TokenStore(path).load()
    assert "0644" in caught.value.reason and CANARY not in caught.value.reason


def test_file_swapped_for_symlink_between_stat_and_open_is_refused(tmp_path, monkeypatch):
    path = _plant_tokens(tmp_path / "state", 0o600)
    real = tmp_path / "elsewhere.json"
    real.write_text(path.read_text())
    real.chmod(0o600)

    def swap():
        path.unlink()
        path.symlink_to(real)

    _before_open_of(monkeypatch, path.name, swap)
    with pytest.raises(hi.TokenFailure, match="not openable"):
        hi.TokenStore(path).load()


def test_present_private_token_file_loads(tmp_path):
    path = _plant_tokens(tmp_path / "state", 0o600)
    document = hi.TokenStore(path).load()
    assert document is not None and document["current"]["refresh_token"] == _stored_pair_value()


# ── macOS ACLs on private paths ──────────────────────────────────────────────


def _acl_on(monkeypatch, *paths: Path) -> list[tuple[int, int]]:
    """Report an extended ACL on exactly ``paths`` (matched by inode).

    Returns the ``(inode, size)`` of every descriptor the job checked.
    """
    flagged = {os.stat(p).st_ino for p in paths}
    seen: list[tuple[int, int]] = []

    def helper(fd):
        info = os.fstat(fd)
        seen.append((info.st_ino, info.st_size))
        return "carries an extended acl" if info.st_ino in flagged else None

    monkeypatch.setattr(hi, "fd_extended_acl", helper)
    return seen


class _FakeLibc:
    """Stands in for libc's ``acl_get_fd_np``/``acl_free`` on a non-macOS runner."""

    def __init__(self, result, err):
        self.result, self.err, self.freed = result, err, []

        def get_fd(fd, kind):
            assert kind == hi._ACL_TYPE_EXTENDED
            import ctypes
            ctypes.set_errno(self.err)
            return self.result

        def free(acl):
            self.freed.append(acl)
            return 0

        self.acl_get_fd_np, self.acl_free = get_fd, free


def _fake_darwin_libc(monkeypatch, result, err) -> _FakeLibc:
    import ctypes
    libc = _FakeLibc(result, err)
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: libc)
    monkeypatch.setattr(hi.sys, "platform", "darwin")
    return libc


def test_state_directory_with_an_acl_is_refused_on_load_and_write(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    _plant_tokens(state_dir)
    _acl_on(monkeypatch, state_dir)
    alerter = FakeAlerter()
    assert hi.run(_refusing_env(tmp_path, alerter), dry_run=False) == 1
    assert alerter.keys() == [hi.ALERT_UNSAFE_STATE]
    assert "unsafe acl" in alerter.sent[0][0] and str(state_dir) in alerter.sent[0][0]
    found = hi.load_json_object(state_dir / "withings_tokens.json", private=True)
    assert found.unsafe and "unsafe acl" in found.reason
    with pytest.raises(OSError, match="unsafe acl"):
        hi.atomic_write_json(state_dir / "state.json", {"a": 1})
    assert sorted(os.listdir(state_dir)) == ["withings_tokens.json"]  # nothing written


def test_token_file_with_an_acl_is_refused(tmp_path, monkeypatch):
    token_path = _plant_tokens(tmp_path / "state")
    _acl_on(monkeypatch, token_path)
    alerter = FakeAlerter()
    assert hi.run(_refusing_env(tmp_path, alerter), dry_run=False) == 1
    assert alerter.keys() == [hi.ALERT_TOKEN]
    assert "unsafe acl" in alerter.sent[0][0] and CANARY not in alerter.sent[0][0]
    with pytest.raises(hi.TokenFailure, match="unsafe acl"):
        hi.TokenStore(token_path).load()


def test_run_state_file_with_an_acl_is_refused(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    _plant_tokens(state_dir)
    state_path = state_dir / "state.json"
    hi.RunState().save(state_path)
    _acl_on(monkeypatch, state_path)
    alerter = FakeAlerter()
    assert hi.run(_refusing_env(tmp_path, alerter), dry_run=False) == 1
    assert alerter.keys() == [hi.ALERT_UNSAFE_STATE]
    with pytest.raises(hi.UnsafeStateFailure, match="unsafe acl"):
        hi.RunState.load(state_path, now=NOW)


def test_seed_token_is_not_used_under_a_state_directory_with_an_acl(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _acl_on(monkeypatch, state_dir)
    alerter = FakeAlerter()
    environ = {hi.REFRESH_SEED_ENV: NEVER_USED}
    assert hi.run(_refusing_env(tmp_path, alerter, environ=environ), dry_run=False) == 1
    assert alerter.keys() == [hi.ALERT_UNSAFE_STATE]
    assert os.listdir(state_dir) == []


def test_temp_file_acl_is_checked_before_any_content_is_written(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    dir_inode = os.stat(state_dir).st_ino
    seen: list[tuple[int, int]] = []

    def helper(fd):
        info = os.fstat(fd)
        seen.append((info.st_ino, info.st_size))
        # The directory is clean; the new temp file "inherited" an ACL.
        return None if info.st_ino == dir_inode else "carries an extended acl"

    monkeypatch.setattr(hi, "fd_extended_acl", helper)
    with pytest.raises(OSError, match="unsafe acl"):
        hi.atomic_write_json(state_dir / "state.json", {"a": 1})
    assert os.listdir(state_dir) == []  # no destination, no temp file left
    temp_checks = [s for s in seen if s[0] != dir_inode]
    assert temp_checks and all(size == 0 for _, size in temp_checks)


def test_acl_helper_that_cannot_run_on_darwin_fails_closed(tmp_path, monkeypatch):
    token_path = _plant_tokens(tmp_path / "state")
    import ctypes

    def no_libc(*a, **k):
        raise OSError("no libc")

    monkeypatch.setattr(ctypes, "CDLL", no_libc)
    monkeypatch.setattr(hi.sys, "platform", "darwin")
    found = hi.load_json_object(token_path, private=True)
    assert found.unsafe and "acl check unavailable" in found.reason
    with pytest.raises(OSError, match="acl check"):
        hi.atomic_write_json(tmp_path / "state" / "state.json", {"a": 1})


def test_acl_helper_missing_symbol_on_darwin_fails_closed(tmp_path, monkeypatch):
    token_path = _plant_tokens(tmp_path / "state")
    import ctypes
    monkeypatch.setattr(ctypes, "CDLL", lambda *a, **k: object())  # no acl_get_fd_np
    monkeypatch.setattr(hi.sys, "platform", "darwin")
    with pytest.raises(hi.TokenFailure, match="acl check unavailable"):
        hi.TokenStore(token_path).load()


def test_acl_helper_error_other_than_enoent_fails_closed(tmp_path, monkeypatch):
    import errno
    token_path = _plant_tokens(tmp_path / "state")
    _fake_darwin_libc(monkeypatch, None, errno.EPERM)
    found = hi.load_json_object(token_path, private=True)
    assert found.unsafe and "acl check failed" in found.reason


def test_acl_helper_reports_and_frees_a_present_acl(tmp_path, monkeypatch):
    token_path = _plant_tokens(tmp_path / "state")
    libc = _fake_darwin_libc(monkeypatch, 0x1234, 0)
    found = hi.load_json_object(token_path, private=True)
    assert found.unsafe and "carries an extended acl" in found.reason
    assert libc.freed == [0x1234]


def test_darwin_without_an_acl_loads_and_runs(tmp_path, monkeypatch):
    import errno
    path = _plant_tokens(tmp_path / "state")
    _fake_darwin_libc(monkeypatch, None, errno.ENOENT)
    fd = os.open(path, os.O_RDONLY)
    try:
        assert hi.fd_extended_acl(fd) is None
    finally:
        os.close(fd)
    api = FakeWithings(api_payload(days=2), token_file=path)
    alerter = FakeAlerter()
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=api, alerter=alerter),
                  dry_run=False) == 0
    assert alerter.sent == [] and api.data_calls > 0
    assert hi.load_json_object(tmp_path / "state" / "state.json", private=True).status == hi.READABLE


def test_acl_helper_is_skipped_off_darwin(tmp_path, monkeypatch):
    import ctypes

    def must_not_load(*a, **k):
        raise AssertionError("libc must not be consulted off macOS")

    monkeypatch.setattr(ctypes, "CDLL", must_not_load)
    monkeypatch.setattr(hi.sys, "platform", "linux")
    path = _plant_tokens(tmp_path / "state")
    fd = os.open(path, os.O_RDONLY)
    try:
        assert hi.fd_extended_acl(fd) is None
    finally:
        os.close(fd)
    assert hi.TokenStore(path).load() is not None
    hi.atomic_write_json(tmp_path / "state" / "state.json", {"a": 1})
    assert hi.load_json_object(tmp_path / "state" / "state.json", private=True).status == hi.READABLE


# ── per-stream watermarks: upgrading from the scale-only state ───────────────
# Synthetic dates and values only.

_ACTION_STREAM = {"getmeas": "scale", "getworkouts": "workouts", "getsummary": "sleep"}


class UpdatedSince(FakeWithings):
    """Answers like Withings: a ``lastupdate`` query returns only records changed
    since then (a record here changes only when it is taken), a date-window
    query returns the records inside the window. Records every data query and
    can fail one stream's reads."""

    def __init__(self, payload, fail: str | None = None) -> None:
        super().__init__(payload)
        self.fail = fail
        self.queries: dict[str, dict[str, Any]] = {}

    def __call__(self, url, params, headers):
        if url == hi.TOKEN_URL:
            return super().__call__(url, params, headers)
        stream = _ACTION_STREAM[params["action"]]
        self.queries[stream] = dict(params)
        if stream == self.fail:
            return {"status": 503}
        key, records = ("measuregrps", "date") if stream == "scale" else ("series", "startdate")
        rows = self.payload["measuregrps" if stream == "scale" else stream]
        if "lastupdate" in params:
            kept = [r for r in rows if r[records] >= params["lastupdate"]]
        elif stream == "scale":
            kept = [r for r in rows if params["startdate"] <= r["date"] <= params["enddate"]]
        else:
            first = params["startdateymd"]
            last = params["enddateymd"]
            kept = [r for r in rows
                    if first <= datetime.fromtimestamp(r["startdate"], timezone.utc).date().isoformat() <= last]
        return {"status": 0, "body": {key: kept, "more": 0 if stream == "scale" else False}}


def _scale_only_state(tmp_path, last_update: int) -> Path:
    """A state file exactly as the merged scale-only job writes it (no version, no stream map)."""
    path = tmp_path / "state" / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({**_FULL_STATE, "last_update": last_update,
                                "watermark": datetime.fromtimestamp(last_update, timezone.utc).date().isoformat()}))
    return path


def _first_run_window(now: datetime) -> str:
    return (now - timedelta(days=hi.INITIAL_LOOKBACK_DAYS)).date().isoformat()


def test_upgrade_from_scale_only_state_backfills_workouts_and_sleep_over_the_first_run_window(tmp_path):
    scale_since = _epoch(NOW - timedelta(days=3))
    _scale_only_state(tmp_path, scale_since)
    payload = api_payload(days=20)  # workouts and nights older than the overlap, never stored
    neo = FakeNeotoma()
    api = UpdatedSince(payload)
    assert hi.run(make_env(tmp_path, neo, transport=api), dry_run=False) == 0
    assert api.queries["scale"]["lastupdate"] == scale_since - hi.OVERLAP_DAYS * 86400
    for stream in ("workouts", "sleep"):
        assert "lastupdate" not in api.queries[stream]
        assert api.queries[stream]["startdateymd"] == _first_run_window(NOW)
    stored_workouts = {k for (t, k) in neo.rows if t == wm.EXERCISE}
    stored_nights = {k for (t, k) in neo.rows if t == wm.SLEEP}
    assert stored_workouts == {wm.activity_from_api(w, TZ)["record_key"] for w in payload["workouts"]}
    assert stored_nights == {wm.sleep_from_api(n, TZ)["record_key"] for n in payload["sleep"]}
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["version"] == hi.STATE_VERSION
    assert _watermarks(state) == {s: int(NOW.timestamp()) for s in ("scale", "workouts", "sleep")}

    # The next run is incremental for all three.
    again = UpdatedSince(api_payload(days=20, end=LATER))
    assert hi.run(make_env(tmp_path, neo, transport=again, now=LATER), dry_run=False) == 0
    expected = int(NOW.timestamp()) - hi.OVERLAP_DAYS * 86400
    assert {s: q.get("lastupdate") for s, q in again.queries.items()} == {
        "scale": expected, "workouts": expected, "sleep": expected}


def test_a_failed_stream_keeps_its_window_while_the_others_advance(tmp_path, capsys):
    _scale_only_state(tmp_path, _epoch(NOW - timedelta(days=3)))
    neo = FakeNeotoma()
    api = UpdatedSince(api_payload(days=20), fail="workouts")
    assert hi.run(make_env(tmp_path, neo, transport=api), dry_run=False) == 1
    assert "result=failed reason=withings read failed streams=workouts" in capsys.readouterr().out
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert state["last_update"] == int(NOW.timestamp())  # scale read and stored: advances
    assert state["stream_updates"] == {"sleep": int(NOW.timestamp())}  # workouts never completed
    assert state["consecutive_failures"] == 1
    assert not [k for k in neo.rows if k[0] == wm.EXERCISE]
    assert [k for k in neo.rows if k[0] == wm.SLEEP]

    # The next run retries workouts over its first-run window; scale and sleep are incremental.
    retry = UpdatedSince(api_payload(days=20, end=LATER))
    assert hi.run(make_env(tmp_path, neo, transport=retry, now=LATER), dry_run=False) == 0
    assert "lastupdate" not in retry.queries["workouts"]
    assert retry.queries["workouts"]["startdateymd"] == _first_run_window(LATER)
    assert retry.queries["scale"]["lastupdate"] == int(NOW.timestamp()) - hi.OVERLAP_DAYS * 86400
    assert retry.queries["sleep"]["lastupdate"] == int(NOW.timestamp()) - hi.OVERLAP_DAYS * 86400
    state = json.loads((tmp_path / "state" / "state.json").read_text())
    assert _watermarks(state) == {s: int(LATER.timestamp()) for s in ("scale", "workouts", "sleep")}
    assert state["consecutive_failures"] == 0


def test_every_stream_failing_moves_no_watermark(tmp_path):
    path = _scale_only_state(tmp_path, _epoch(NOW - timedelta(days=3)))
    before = json.loads(path.read_text())

    class AllFail(UpdatedSince):
        def __call__(self, url, params, headers):
            if url != hi.TOKEN_URL:
                return {"status": 503}
            return super().__call__(url, params, headers)

    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=AllFail(api_payload(days=5))), dry_run=False) == 1
    after = json.loads(path.read_text())
    assert after["last_update"] == before["last_update"] and after["stream_updates"] == {}


def test_new_install_reads_every_stream_over_the_first_run_window(tmp_path):
    api = UpdatedSince(api_payload(days=5))
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=api), dry_run=False) == 0
    assert api.queries["scale"]["startdate"] == _epoch(datetime.fromisoformat(_first_run_window(NOW)).replace(
        tzinfo=timezone.utc))
    for stream in ("workouts", "sleep"):
        assert "lastupdate" not in api.queries[stream]
        assert api.queries[stream]["startdateymd"] == _first_run_window(NOW)


_V2_STATE = {**_FULL_STATE, "version": hi.STATE_VERSION, "stream_updates": {}}

REFUSED_STATE = {
    "future version": {**_V2_STATE, "version": hi.STATE_VERSION + 1},
    "version a string": {**_V2_STATE, "version": "2"},
    "version a boolean": {**_V2_STATE, "version": True},
    "version null": {**_V2_STATE, "version": None},
    "version without stream map": {k: v for k, v in _V2_STATE.items() if k != "stream_updates"},
    "stream map without version": {**_FULL_STATE, "stream_updates": {}},
    "stream map not an object": {**_V2_STATE, "stream_updates": [1]},
    "stream map null": {**_V2_STATE, "stream_updates": None},
    "unknown stream": {**_V2_STATE, "stream_updates": {"steps": int(NOW.timestamp())}},
    "scale in the stream map": {**_V2_STATE, "stream_updates": {"scale": int(NOW.timestamp())}},
    "stream watermark a string": {**_V2_STATE, "stream_updates": {"workouts": "1773900000"}},
    "stream watermark a float": {**_V2_STATE, "stream_updates": {"sleep": 1773900000.0}},
    "stream watermark a boolean": {**_V2_STATE, "stream_updates": {"sleep": True}},
    "stream watermark before the earliest": {**_V2_STATE, "stream_updates": {"workouts": 0}},
    "stream watermark in the future": {**_V2_STATE, "stream_updates": {"workouts": int(NOW.timestamp()) + 1}},
    "v2 last_update malformed": {**_V2_STATE, "last_update": "yesterday"},
}


@pytest.mark.parametrize("document", REFUSED_STATE.values(), ids=REFUSED_STATE.keys())
def test_unknown_or_malformed_versioned_state_is_refused_before_any_call(tmp_path, capsys, document):
    path = tmp_path / "state" / "state.json"
    path.parent.mkdir(parents=True)
    content = json.dumps(document)
    path.write_text(content)
    api = UpdatedSince(api_payload(days=2))
    neo = FakeNeotoma()
    assert hi.run(make_env(tmp_path, neo, transport=api), dry_run=False) == 1
    assert "state file unreadable (" in capsys.readouterr().err
    assert api.queries == {} and api.refreshes == 0 and neo.store_calls == []
    assert path.read_text() == content  # never reset, never rewritten


def test_future_version_names_the_reason(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(REFUSED_STATE["future version"]))
    with pytest.raises(hi.ImportFailure, match="version unknown"):
        hi.RunState.load(path, now=NOW)


def test_saved_state_keeps_the_scale_watermark_where_the_scale_only_job_reads_it(tmp_path):
    path = tmp_path / "state.json"
    scale, workouts = _epoch(NOW - timedelta(days=1)), _epoch(NOW - timedelta(days=2))
    hi.RunState(last_update=scale, stream_updates={"workouts": workouts}).save(path)
    saved = json.loads(path.read_text())
    # What the previous version requires and reads: every one of its fields, scale in last_update.
    assert hi._V1_FIELDS <= set(saved) and saved["last_update"] == scale
    assert saved["version"] == hi.STATE_VERSION and saved["stream_updates"] == {"workouts": workouts}
    loaded = hi.RunState.load(path, now=NOW)
    assert loaded.updated_since("scale") == scale and loaded.updated_since("workouts") == workouts
    assert loaded.updated_since("sleep") is None
    # The previous version rewrites only its own fields; reading that back
    # keeps scale and treats workouts and sleep as new again (re-read, never skipped).
    path.write_text(json.dumps({k: saved[k] for k in hi._V1_FIELDS}))
    rolled = hi.RunState.load(path, now=NOW)
    assert rolled.last_update == scale and rolled.stream_updates == {}
