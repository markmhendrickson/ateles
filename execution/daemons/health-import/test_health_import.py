"""Fixture tests for the daily Withings import.

Every reading, id and token here is synthetic and generated in this file. No
test touches the network: the Withings API and Neotoma are fakes.
"""

from __future__ import annotations

import json
import plistlib
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import health_import as hi  # noqa: E402
import withings_mapping as wm  # noqa: E402

NOW = datetime(2026, 3, 20, 12, 0, tzinfo=timezone.utc)
DAYS = 40
CANARY = "CANARY-7f3e-do-not-log"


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
                key = (row["entity_type"], row["record_key"])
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
        stamps = [r["measured_at"] for (t, _), r in self.rows.items() if t == wm.BODY]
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
    """Fake transport: a token endpoint that rotates, and the three data endpoints."""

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
        if url == hi.MEASURE_URL:
            return {"status": 0, "body": {"measuregrps": self.payload["measuregrps"], "more": 0}}
        if params.get("action") == "getworkouts":
            return {"status": 0, "body": {"series": self.payload["workouts"], "more": False}}
        if params.get("action") == "getsummary":
            return {"status": 0, "body": {"series": self.payload["sleep"], "more": False}}
        raise AssertionError("unexpected endpoint")


def creds(tag: str = "") -> dict[str, str]:
    return {
        hi.CLIENT_ID_ENV: "synthetic-client-id",
        hi.CLIENT_SECRET_ENV: f"{tag}client-secret",
        hi.REFRESH_SEED_ENV: f"{tag}seed-refresh",
    }


def make_env(tmp_path: Path, neotoma: FakeNeotoma | None, transport=None, environ=None,
             alerter: FakeAlerter | None = None, fixture: Path | None = None, now: datetime = NOW,
             neotoma_factory=None) -> hi.Environment:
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
    )


def fixture_file(tmp_path: Path, payload: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(payload or api_payload()))
    return path


def unique_rows(payload: dict[str, Any]) -> int:
    return len({(r["entity_type"], r["record_key"]) for r in hi.rows_from_api(payload)})


# ── mapping: key parity between the live API and the CSV export ─────────────


MADRID = wm.zone("Europe/Madrid")


def test_api_and_csv_give_same_keys_and_values_for_overlapping_data():
    start = datetime(2026, 3, 1, 7, 0, tzinfo=timezone.utc)  # 08:00 in Madrid (CET)
    api_workout = {
        "category": 1,
        "startdate": _epoch(start),
        "enddate": _epoch(start + timedelta(minutes=45)),
        "data": {"calories": 120.5, "steps": 4100, "distance": 3200.0, "unknown_field": 7},
    }
    csv_workout = {
        "from": "2026-03-01T08:00:00+01:00",
        "to": "2026-03-01T08:45:00+01:00",
        "Activity type": "Walk",
        "Data": json.dumps({"calories": 120.5, "steps": 4100, "distance": 3200}),
    }
    assert wm.activity_from_api(api_workout) == wm.activity_from_csv(csv_workout, MADRID)

    api_sleep = {
        "startdate": _epoch(datetime(2026, 2, 28, 22, 30, tzinfo=timezone.utc)),
        "enddate": _epoch(datetime(2026, 3, 1, 6, 15, tzinfo=timezone.utc)),
        "data": {"lightsleepduration": 14400, "deepsleepduration": 5400, "remsleepduration": 6000,
                 "wakeupduration": 900, "wakeupcount": 2, "hr_average": 54, "hr_min": 48, "hr_max": 70},
    }
    csv_sleep = {
        "from": "2026-02-28T23:30:00+01:00",
        "to": "2026-03-01T07:15:00+01:00",
        "light (s)": "14400", "deep (s)": "5400", "rem (s)": "6000", "awake (s)": "900",
        "wake up": "2", "Average heart rate": "54", "Heart rate (min)": "48", "Heart rate (max)": "70",
        "Snoring (s)": "",
    }
    assert wm.sleep_from_api(api_sleep) == wm.sleep_from_csv(csv_sleep, MADRID)

    api_scale = {
        "date": _epoch(datetime(2026, 3, 1, 6, 30, tzinfo=timezone.utc)),
        "measures": [{"type": 1, "value": 72350, "unit": -3}, {"type": 8, "value": 1510, "unit": -2},
                     {"type": 88, "value": 31, "unit": -1}],
    }
    # weight.csv writes local wall-clock time with no offset.
    csv_scale = {"Date": "2026-03-01 07:30:00", "Weight (kg)": "72.35", "Fat mass (kg)": "15.1",
                 "Bone mass (kg)": "3.1", "Muscle mass (kg)": ""}
    api_rows, csv_rows = wm.scale_from_api(api_scale), wm.scale_from_csv(csv_scale, MADRID)
    assert api_rows == csv_rows
    assert [r["entity_type"] for r in api_rows] == [wm.SUMMARY, wm.BODY]


def test_record_key_formats():
    rows = hi.rows_from_api(api_payload(days=1))
    by_type = {r["entity_type"]: r["record_key"] for r in rows}
    assert by_type[wm.EXERCISE].startswith("withings:activity:")
    assert by_type[wm.EXERCISE].count("|") == 2 and by_type[wm.EXERCISE].endswith("|Walk")
    assert by_type[wm.SLEEP].startswith("withings:sleep:") and by_type[wm.SLEEP].count("|") == 1
    assert by_type[wm.SUMMARY].startswith("withings:other:")
    assert by_type[wm.BODY] == by_type[wm.SUMMARY]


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
    payload = api_payload()
    batches = hi.make_batches(hi.rows_from_api(payload))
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
    done_keys = {r["record_key"] for b in batches[:2] for r in b}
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
        {"current": {"access_token": "", "refresh_token": "never-used", "expires_at": 0},
         "previous": {"access_token": "", "refresh_token": "older", "expires_at": 0},
         "current_used": False},
    )

    class RejectFirst(FakeWithings):
        def __call__(self, url, params, headers):
            if url == hi.TOKEN_URL and params["refresh_token"] == "never-used":
                self.refresh_tokens_seen.append("never-used")
                return {"status": 503}
            return super().__call__(url, params, headers)

    api = RejectFirst(api_payload(days=2))
    assert hi.run(make_env(tmp_path, FakeNeotoma(), transport=api), dry_run=False) == 0
    assert api.refresh_tokens_seen == ["never-used", "older"]


# ── alerts ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("age_days, alerts", [(6, True), (4, False)])
def test_stale_scale_alert_fires_at_six_days_not_four(age_days, alerts):
    neo = FakeNeotoma()
    neo.newest = wm.key_timestamp(NOW - timedelta(days=age_days))
    alerter = FakeAlerter()
    assert hi.check_stale(neo, alerter, NOW) is alerts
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
    tmpl = (Path(__file__).parent / "com.ateles.health-import.plist.tmpl").read_text()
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
    assert [p.get("lastupdate") for p in second.params] == [expected] * 3


def test_unexpected_error_is_counted_and_logged_by_type_only(tmp_path, capsys):
    payload = api_payload(days=2)
    payload["workouts"][0]["data"] = ["not", "a", "mapping", CANARY]
    alerter = FakeAlerter()
    for _ in range(2):
        env = make_env(tmp_path, FakeNeotoma(), transport=FakeWithings(payload), alerter=alerter)
        assert hi.run(env, dry_run=False) == 1
    assert alerter.keys() == [hi.ALERT_REPEATED_FAILURE]
    out = capsys.readouterr()
    assert "reason=unexpected" in out.out
    assert CANARY not in out.out + out.err


def test_scale_groups_with_the_same_timestamp_are_merged():
    stamp = _epoch(NOW - timedelta(days=1))
    payload = {
        "measuregrps": [
            {"date": stamp, "measures": [{"type": 1, "value": 70000, "unit": -3}]},
            {"date": stamp, "measures": [{"type": 8, "value": 1500, "unit": -2}]},
        ]
    }
    batches = hi.make_batches(hi.rows_from_api(payload))
    rows = [r for b in batches for r in b]
    assert len(rows) == 2  # one summary and one body measurement
    for row in rows:
        assert row["weight_kg"] == 70.0 and row["fat_mass_kg"] == 15.0
