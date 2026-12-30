"""The bounded Fly login-machine status command (fly_machine_status.py).

Every test drives the real ``main`` (parser, config load, the existing
``FlyMachinesClient`` and the projector) against an ``httpx.MockTransport``
with synthetic data, and asserts on what actually reached stdout, stderr and
logging. No network, no Fly CLI, no Neotoma, no real credentials.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

import fly_machine_status
import fly_runner
import httpx
import pytest

TOKEN = "synthetic-deploy-token-canary-7731"
APP = "synthetic-runner-app"
IDS = {"claude": "aaaa1111", "codex": "bbbb2222", "cursor": "cccc3333"}
# Schema version 3: one closed row shape for singular and plural bindings.
ROW_KEYS = ["provider", "machine_state", "run_marker_present", "job_config_present",
            "run_id", "queued_count", "waiters", "machine_id", "job_run_id",
            "machine_index", "machine_count"]
SINGULAR = {"machine_id": None, "job_run_id": None, "machine_index": 0, "machine_count": 1}
UNREAD = {"machine_id": None, "job_run_id": None, "machine_index": 0, "machine_count": None}
ERROR_KEYS = ["provider", "code", "http_status"]

SENTINEL = "ZQX-sentinel-9f3e1c-plaintext"
SENTINEL_UNICODE = "ZQXé☃sentinel"
SENTINEL_LONG = "ZQX-long-" + "q7" * 200


def _encodings(text: str) -> list[str]:
    raw = text.encode("utf-8")
    return [
        text,
        base64.b64encode(raw).decode()[:-4] or base64.b64encode(raw).decode(),
        base64.urlsafe_b64encode(raw).decode()[:-4],
        json.dumps(text)[1:-1],
        json.dumps(text, ensure_ascii=True)[1:-1],
        raw.hex(),
    ]


ALL_LEAKS = [enc for s in (SENTINEL, SENTINEL_UNICODE, SENTINEL_LONG, TOKEN, APP,
                           *IDS.values(), "synthetic-run-77") for enc in _encodings(s)]  # fmt: skip


@pytest.fixture
def env(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith("APIS_FLY_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("APIS_FLY_APP", APP)
    monkeypatch.setenv("APIS_FLY_API_TOKEN", TOKEN)
    monkeypatch.setenv("APIS_FLY_LEDGER_FILE", str(tmp_path / "ledger.json"))
    for provider, mid in IDS.items():
        monkeypatch.setenv(fly_runner.login_machine_setting(provider), mid)
    # A fresh working directory of its own: shared autouse fixtures write
    # into tmp_path, and the "no file output" checks must see only this run.
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    return workdir


def _machine(mid: str, state: str = "stopped", config: object = None, **extra) -> dict:
    return {"id": mid, "state": state, "instance_id": "01SYNTHETICINSTANCE",
            "config": {} if config is None else config, **extra}  # fmt: skip


RUN_ID = "fly-" + "0123456789abcdef"  # the runner's fixed run id shape


def test_plural_binding_reads_every_machine(env, monkeypatch, capsys, caplog):
    monkeypatch.delenv(fly_runner.login_machine_setting("codex"))
    monkeypatch.setenv(fly_runner.login_machines_setting("codex"), "m-one,m-two")
    fake = Fake({"m-one": _machine("m-one", "stopped"),
                 "m-two": _machine("m-two", "started", {"env": {"ATELES_RUN_ID": RUN_ID}})})
    code, out, err, logs = run(capsys, caplog, ["--provider", "codex"], fake)
    assert code == 0 and err == ""
    doc = envelope(out)
    assert [row["machine_state"] for row in doc["machines"]] == ["stopped", "started"]
    assert [row["machine_id"] for row in doc["machines"]] == ["m-one", "m-two"]
    assert doc["machines"][1]["job_run_id"] == RUN_ID
    # The queue is per provider: given once, on the first configured machine.
    assert [(row["queued_count"], row["waiters"]) for row in doc["machines"]] == [
        (0, []), (None, None)]
    assert len(fake.requests) == 2


@pytest.mark.parametrize("answer,state,run_id,exit_code,error_code", [
    (_machine("m-one", "started", {"env": {"ATELES_RUN_ID": RUN_ID}}),
     "started", RUN_ID, 0, None),
    (httpx.Response(404, json={"error": SENTINEL}), "absent", None, 0, None),
    (httpx.Response(503, json={"error": SENTINEL}),
     "unknown", None, 2, "request_failed"),
])
def test_one_id_plural_binding_keeps_plural_row(
    env, monkeypatch, capsys, caplog, answer, state, run_id, exit_code, error_code
):
    monkeypatch.delenv(fly_runner.login_machine_setting("codex"))
    monkeypatch.setenv(fly_runner.login_machines_setting("codex"), "m-one")
    fake = Fake({"m-one": answer})
    code, out, err, logs = run(capsys, caplog, ["--provider", "codex"], fake)
    doc = envelope(out)
    assert code == exit_code and err == ""
    assert doc["machines"] == [{
        "provider": "codex", "machine_state": state,
        "run_marker_present": True if state == "started" else None,
        "job_config_present": True if state == "started" else None,
        "run_id": run_id, "queued_count": 0, "waiters": [],
        "machine_id": "m-one", "job_run_id": run_id,
        "machine_index": 0, "machine_count": 1,
    }]
    assert doc["errors"] == ([] if error_code is None else [
        {"provider": "codex", "code": error_code, "http_status": 503}
    ])
    assert len(fake.requests) == 1
    assert_no_leak(err, logs)


@pytest.mark.parametrize("where", ["env", "metadata"])
@pytest.mark.parametrize("marker", [
    "job", "run-1", "fly-0123456789ABCDEF", "fly-0123456789abcdef0", "x" * 128,
    "fly-" + "0123456789abcde:",
])
def test_a_run_marker_outside_the_runner_id_shape_is_never_printed(
    env, monkeypatch, capsys, caplog, where, marker
):
    """Both printed run fields (``run_id`` and a plural row's ``job_run_id``)
    pass only the runner's fixed id shape; a marker that fits a broader
    identifier pattern but not that shape prints as None."""
    monkeypatch.delenv(fly_runner.login_machine_setting("codex"))
    monkeypatch.setenv(fly_runner.login_machines_setting("codex"), "m-one,m-two")
    config = ({"env": {"ATELES_RUN_ID": marker}} if where == "env"
              else {"metadata": {"ateles_run_id": marker}})
    fake = Fake({"m-one": _machine("m-one", "started", config),
                 "m-two": _machine("m-two", "stopped")})
    code, out, err, logs = run(capsys, caplog, ["--provider", "codex"], fake)
    doc = envelope(out)
    assert code == 0 and err == ""
    assert doc["machines"][0]["machine_state"] == "started"
    assert doc["machines"][0]["run_id"] is None
    assert doc["machines"][0]["job_run_id"] is None
    assert json.dumps(marker) not in out  # never printed as a value


def test_one_id_plural_binding_timeout_keeps_plural_row(
    env, monkeypatch, capsys, caplog
):
    monkeypatch.delenv(fly_runner.login_machine_setting("codex"))
    monkeypatch.setenv(fly_runner.login_machines_setting("codex"), "m-one")
    monkeypatch.setattr(fly_machine_status, "DEADLINE_SECONDS", 0.2)

    class Slow(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            await asyncio.sleep(30)
            raise AssertionError("unreachable")

    caplog.set_level(logging.DEBUG)
    code = fly_machine_status.main(["--provider", "codex"], transport=Slow())
    out, err = capsys.readouterr()
    doc = envelope(out)
    assert code == 2 and err == ""
    assert doc["machines"] == [{
        "provider": "codex", "machine_state": "unknown",
        "run_marker_present": None, "job_config_present": None,
        "run_id": None, "queued_count": 0, "waiters": [],
        "machine_id": "m-one", "job_run_id": None,
        "machine_index": 0, "machine_count": 1,
    }]
    assert doc["errors"] == [
        {"provider": "codex", "code": "timed_out", "http_status": None}
    ]
    assert_no_leak(err, caplog.text)


def _hostile(mid: str, state: str = "started") -> dict:
    big = SENTINEL + "x" * (1024 * 1024)
    encoded = base64.b64encode(SENTINEL.encode()).decode()
    long_encoded = base64.b64encode(SENTINEL_LONG.encode()).decode()
    return _machine(
        mid, state,
        config={
            "files": [{"guest_path": f"/run/job/{SENTINEL}", "raw_value": encoded},
                      {"guest_path": "/run/job/b", "raw_value": long_encoded}],
            "env": {"ATELES_RUN_ID": "synthetic-run-77", SENTINEL: SENTINEL_UNICODE},
            "metadata": {"ateles_run_id": "synthetic-run-77", "label": json.dumps(SENTINEL),
                         "nested": {"deep": [SENTINEL_UNICODE, {"x": SENTINEL_LONG}]}},
            "image": f"registry/{SENTINEL}:v1",
            "huge": big,
        },
        name=SENTINEL, region=SENTINEL_UNICODE, version=SENTINEL_LONG,
        extra={"nested": [{"value": big}]},
    )  # fmt: skip


class Fake:
    """A transport answering per machine id; records every request."""

    def __init__(self, answers: dict[str, object]):
        self.answers = answers
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        mid = request.url.path.rsplit("/", 1)[-1]
        answer = self.answers.get(mid, httpx.Response(404, json={"error": SENTINEL}))
        if isinstance(answer, httpx.Response):
            return answer
        if isinstance(answer, BaseException):
            raise answer
        return httpx.Response(200, json=answer)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def run(capsys, caplog, argv, fake: Fake | None = None):
    caplog.set_level(logging.DEBUG)
    code = fly_machine_status.main(argv, transport=fake.transport if fake else None)
    out, err = capsys.readouterr()
    logs = caplog.text + "".join(repr(r.args) + str(r.exc_info) for r in caplog.records)
    return code, out, err, logs


def envelope(out: str) -> dict:
    assert out.endswith("\n") and out.count("\n") == 1
    assert len(out.encode()) <= fly_machine_status.MAX_OUTPUT_BYTES
    doc = json.loads(out)
    assert list(doc) == ["schema_version", "complete", "machines", "errors"]
    assert doc["schema_version"] == 3 and isinstance(doc["complete"], bool)
    assert len(doc["machines"]) <= fly_machine_status.MAX_MACHINES
    assert len(doc["errors"]) <= fly_machine_status.MAX_ERRORS
    for row in doc["machines"]:
        assert list(row) == ROW_KEYS
        assert row["provider"] in IDS
        assert row["machine_state"] in fly_runner.MACHINE_STATES | {"absent", "unknown"}
        assert row["run_marker_present"] in (True, False, None)
        assert row["job_config_present"] in (True, False, None)
        assert row["run_id"] is None or row["run_id"].startswith("fly-")
        assert row["queued_count"] is None or row["queued_count"] >= 0
        assert row["waiters"] is None or isinstance(row["waiters"], list)
    for error in doc["errors"]:
        assert list(error) == ERROR_KEYS
        assert error["provider"] in (None, *IDS)
        assert error["code"] in fly_machine_status.ERROR_CODES
        assert error["http_status"] is None or 100 <= error["http_status"] <= 599
    return doc


def assert_no_leak(*texts: str) -> None:
    joined = "\n".join(texts)
    for leak in ALL_LEAKS:
        assert leak not in joined, "a forbidden value reached the output"


# 1. The closed rows.


def test_stopped_empty_and_started_with_job_project_exact_rows(env, capsys, caplog):
    fake = Fake({
        IDS["claude"]: _machine(IDS["claude"], "stopped", {}),
        IDS["codex"]: _hostile(IDS["codex"], "started"),
        IDS["cursor"]: _machine(IDS["cursor"], "stopped",
                                {"files": [{"guest_path": "/run/job/x", "raw_value": "eA=="}]}),
    })  # fmt: skip
    code, out, err, logs = run(capsys, caplog, ["--provider", "all"], fake)
    doc = envelope(out)
    assert code == 0 and err == ""
    assert doc == {
        "schema_version": 3, "complete": True, "errors": [],
        "machines": [
            {"provider": "claude", "machine_state": "stopped",
             "run_marker_present": False, "job_config_present": False,
             "run_id": None, "queued_count": 0, "waiters": [], **SINGULAR},
            {"provider": "codex", "machine_state": "started",
             "run_marker_present": True, "job_config_present": True,
             "run_id": None, "queued_count": 0, "waiters": [], **SINGULAR},
            {"provider": "cursor", "machine_state": "stopped",
             "run_marker_present": False, "job_config_present": True,
             "run_id": None, "queued_count": 0, "waiters": [], **SINGULAR},
        ],
    }  # fmt: skip
    for word in ("available", "clean", "released", "free"):
        assert word not in out
    assert_no_leak(out, err, logs)


def test_single_provider_reads_only_that_machine(env, capsys, caplog):
    fake = Fake({IDS["cursor"]: _machine(IDS["cursor"], "stopped", {})})
    code, out, _, _ = run(capsys, caplog, ["--provider=cursor"], fake)
    assert code == 0
    assert [r["provider"] for r in envelope(out)["machines"]] == ["cursor"]
    assert [r.url.path for r in fake.requests] == [
        f"/v1/apps/{APP}/machines/{IDS['cursor']}"
    ]


def test_status_names_holding_run_and_waiting_tasks(env, capsys, caplog):
    ledger = fly_runner.FlyLedger(fly_runner.FlyConfig.from_env().ledger_path)
    now = time.time()
    ledger.queue_enter("fly-aaaaaaaaaaaaaaaa", "claude", "ent_task_a", "owner-a", now - 80)
    ledger.queue_enter("fly-bbbbbbbbbbbbbbbb", "claude", "ent_task_b", "owner-b", now - 20)
    holder = "fly-cccccccccccccccc"
    fake = Fake({IDS["claude"]: _machine(
        IDS["claude"], "started", {"env": {"ATELES_RUN_ID": holder}})})
    code, out, _, _ = run(capsys, caplog, ["--provider", "claude"], fake)
    assert code == 0
    row = envelope(out)["machines"][0]
    assert row["run_id"] == holder
    assert row["queued_count"] == 2
    assert {w["task_id"] for w in row["waiters"]} == {"ent_task_a", "ent_task_b"}
    assert all(w["age_seconds"] >= 0 for w in row["waiters"])


def test_status_counts_only_live_waiters_with_reused_pid(env, capsys, caplog):
    ledger = fly_runner.FlyLedger(fly_runner.FlyConfig.from_env().ledger_path)
    now = time.time()
    ledger.queue_enter("fly-aaaaaaaaaaaaaaaa", "codex", "ent_live", "live", now)
    ledger.queue_enter("fly-bbbbbbbbbbbbbbbb", "codex", "ent_stale", "stale", now)
    with ledger._locked():
        doc = ledger._load()
        doc["owners"] = {
            "live": {**fly_runner.this_process_owner("live"), "heartbeat": now},
            "stale": {**fly_runner.this_process_owner("stale"), "heartbeat": now - 10000},
        }
        ledger._save(doc)
    fake = Fake({IDS["codex"]: _machine(IDS["codex"], "stopped", {})})
    code, out, _, _ = run(capsys, caplog, ["--provider", "codex"], fake)
    assert code == 0
    row = envelope(out)["machines"][0]
    assert row["queued_count"] == 1
    assert [waiter["task_id"] for waiter in row["waiters"]] == ["ent_live"]


def test_unreadable_queue_is_unknown_in_status(env, capsys, caplog):
    fly_runner.FlyConfig.from_env().ledger_path.write_text("{broken", encoding="utf-8")
    fake = Fake({IDS["claude"]: _machine(IDS["claude"])})
    code, out, _, _ = run(capsys, caplog, ["--provider", "claude"], fake)
    row = envelope(out)["machines"][0]
    assert code == 2
    assert row["queued_count"] is None and row["waiters"] is None
    assert envelope(out)["errors"][0]["code"] == "queue_unavailable"


def test_unreadable_queue_keeps_its_cause_beside_three_machine_errors(env, capsys, caplog):
    # Every machine read fails AND the ledger is unreadable: the queue's
    # unknown state must still carry its cause, not be cut off after three.
    fly_runner.FlyConfig.from_env().ledger_path.write_text("{broken", encoding="utf-8")
    fake = Fake({mid: httpx.Response(500, json={"error": SENTINEL}) for mid in IDS.values()})
    code, out, err, logs = run(capsys, caplog, ["--provider", "all"], fake)
    doc = envelope(out)
    assert code == 2 and doc["complete"] is False
    assert all(r["queued_count"] is None and r["waiters"] is None for r in doc["machines"])
    assert [(e["provider"], e["code"]) for e in doc["errors"]][-1] == (None, "queue_unavailable")
    assert len(doc["errors"]) == 4
    assert [e["provider"] for e in doc["errors"][:3]] == list(IDS)
    assert_no_leak(out, err, logs)


# 2. Sentinels everywhere reach nothing.


def test_hostile_payloads_and_error_bodies_never_reach_any_output(env, capsys, caplog):
    fake = Fake({
        IDS["claude"]: _hostile(IDS["claude"], "stopped"),
        IDS["codex"]: _hostile(IDS["codex"], state=SENTINEL),  # unknown state
        IDS["cursor"]: httpx.Response(500, json={"error": SENTINEL, "detail": SENTINEL_LONG}),
    })  # fmt: skip
    code, out, err, logs = run(capsys, caplog, [], fake)
    doc = envelope(out)
    assert code == 2 and doc["complete"] is False
    assert doc["machines"][1] == {
        "provider": "codex",
        "machine_state": "unknown",
        "run_marker_present": None,
        "job_config_present": None,
        "run_id": None, "queued_count": 0, "waiters": [], **SINGULAR,
    }
    assert doc["errors"] == [
        {"provider": "codex", "code": "unrecognized_state", "http_status": None},
        {"provider": "cursor", "code": "request_failed", "http_status": 500},
    ]
    assert_no_leak(out, err, logs)
    assert list(env.iterdir()) == []  # no file output


def test_megabyte_fields_give_a_tiny_bounded_output(env, capsys, caplog):
    fake = Fake({mid: _hostile(mid) for mid in IDS.values()})
    code, out, _, _ = run(capsys, caplog, [], fake)
    # Three fixed version-3 rows stay under 900 bytes whatever the fields held.
    assert code == 0 and len(out.encode()) < 900


# 3. Distinct failure meanings; unknown is never empty or false-clean.


@pytest.mark.parametrize("answer,state,code,status", [
    (httpx.Response(404, json={"error": SENTINEL}), "absent", None, None),
    (httpx.Response(200, content=b"{not json " + SENTINEL.encode()), "unknown",
     "malformed_response", None),
    (httpx.ReadTimeout(SENTINEL), "unknown", "timed_out", None),
    (httpx.ConnectError(SENTINEL), "unknown", "request_failed", None),
    (httpx.Response(403, text=SENTINEL), "unknown", "request_failed", 403),
    (httpx.Response(503, json={"error": SENTINEL}), "unknown", "request_failed", 503),
    ({"id": "aaaa1111", "state": "zzz-" + SENTINEL, "instance_id": "i", "config": {}},
     "unknown", "unrecognized_state", None),
    # A body cannot fake the command's own verdicts.
    ({"id": "aaaa1111", "state": "absent", "instance_id": "i", "config": {}},
     "unknown", "unrecognized_state", None),
    ({"id": "aaaa1111", "state": "unknown", "instance_id": "i", "config": {}},
     "unknown", "unrecognized_state", None),
    ({"id": "aaaa1111", "state": "stopped", "instance_id": "i", "config": [SENTINEL]},
     "unknown", "malformed_response", None),
    ({"id": "aaaa1111", "state": "stopped", "instance_id": "i"}, "unknown",
     "malformed_response", None),
    ({"id": "other999", "state": "stopped", "instance_id": "i", "config": {}}, "unknown",
     "malformed_response", None),
    ([SENTINEL], "unknown", "malformed_response", None),
])  # fmt: skip
def test_each_failure_has_its_own_fixed_meaning(
    env, capsys, caplog, answer, state, code, status
):
    fake = Fake({IDS["claude"]: answer})
    exit_code, out, err, logs = run(capsys, caplog, ["--provider", "claude"], fake)
    doc = envelope(out)
    row = doc["machines"][0]
    assert row["machine_state"] == state
    if state == "absent":
        assert exit_code == 0 and doc["complete"] is True and doc["errors"] == []
        assert row["run_marker_present"] is None and row["job_config_present"] is None
    else:
        assert exit_code == 2 and doc["complete"] is False
        assert row["run_marker_present"] is None and row["job_config_present"] is None
        assert doc["errors"] == [
            {"provider": "claude", "code": code, "http_status": status}
        ]
    assert_no_leak(out, err, logs)


def test_aggregate_deadline_bounds_all_reads(env, capsys, caplog, monkeypatch):
    monkeypatch.setattr(fly_machine_status, "DEADLINE_SECONDS", 0.2)

    class Slow(httpx.AsyncBaseTransport):
        calls = 0

        async def handle_async_request(self, request):
            Slow.calls += 1
            await asyncio.sleep(30)
            raise AssertionError("unreachable")

    caplog.set_level(logging.DEBUG)
    code = fly_machine_status.main([], transport=Slow())
    out, err = capsys.readouterr()
    doc = envelope(out)
    assert code == 2 and Slow.calls == 3
    assert [e["code"] for e in doc["errors"]] == ["timed_out"] * 3
    assert all(r["machine_state"] == "unknown" for r in doc["machines"])
    assert_no_leak(out, err, caplog.text)


@pytest.mark.parametrize("bindings,code", [
    ({"claude": ""}, "missing_binding"),
    ({"claude": f"../{SENTINEL}"}, "invalid_binding"),
    ({"claude": "aaaa1111?x=" + SENTINEL}, "invalid_binding"),
    ({"claude": "bbbb2222"}, "duplicate_binding"),
])  # fmt: skip
def test_bad_bindings_are_errors_not_empty_success(env, capsys, caplog, monkeypatch,
                                                   bindings, code):  # fmt: skip
    for provider, value in bindings.items():
        monkeypatch.setenv(fly_runner.login_machine_setting(provider), value)
    fake = Fake({})
    exit_code, out, err, logs = run(capsys, caplog, ["--provider", "claude"], fake)
    doc = envelope(out)
    assert exit_code == 2 and doc["complete"] is False and fake.requests == []
    assert doc["machines"][0]["machine_state"] == "unknown"
    assert doc["errors"] == [{"provider": "claude", "code": code, "http_status": None}]
    assert_no_leak(out, err, logs)


@pytest.mark.parametrize("bindings,faults", [
    ({"cursor": ""}, {"cursor": "missing_binding"}),
    ({"cursor": f"../{SENTINEL}"}, {"cursor": "invalid_binding"}),
    ({"codex": "aaaa1111"}, {"claude": "duplicate_binding", "codex": "duplicate_binding"}),
    ({"claude": "", "cursor": "x.y"}, {"claude": "missing_binding", "cursor": "invalid_binding"}),
])  # fmt: skip
@pytest.mark.parametrize("argv", [["--provider", "all"], []])
def test_any_bad_binding_stops_a_multi_provider_run_before_any_request(
    env, capsys, caplog, monkeypatch, bindings, faults, argv
):
    # Every requested binding is checked before the first read: one bad
    # binding means no machine is read, not a partial read of the others.
    for provider, value in bindings.items():
        monkeypatch.setenv(fly_runner.login_machine_setting(provider), value)
    fake = Fake({mid: _machine(mid) for mid in IDS.values()})
    exit_code, out, err, logs = run(capsys, caplog, argv, fake)
    doc = envelope(out)
    assert exit_code == 2 and doc["complete"] is False
    assert fake.requests == []
    assert doc["machines"] == [
        {"provider": p, "machine_state": "unknown",
         "run_marker_present": None, "job_config_present": None,
         "run_id": None, "queued_count": None, "waiters": None, **UNREAD}
        for p in IDS
    ]  # fmt: skip
    assert doc["errors"] == [
        {"provider": p, "code": code, "http_status": None} for p, code in faults.items()
    ]
    assert_no_leak(out, err, logs)


def test_plural_binding_sharing_a_machine_flags_only_the_sharing_providers(
    env, capsys, caplog, monkeypatch
):
    monkeypatch.delenv(fly_runner.login_machine_setting("codex"))
    monkeypatch.setenv(fly_runner.login_machines_setting("codex"), "m-one,aaaa1111")
    fake = Fake({mid: _machine(mid) for mid in (*IDS.values(), "m-one")})
    exit_code, out, err, logs = run(capsys, caplog, [], fake)
    doc = envelope(out)
    assert exit_code == 2 and fake.requests == []
    assert doc["errors"] == [
        {"provider": p, "code": "duplicate_binding", "http_status": None}
        for p in ("claude", "codex")
    ]


def _fake_macaroon():
    # Built at runtime so no literal looks like a real secret.
    return "FlyV1 " + ",".join("fm2_" + "x" * 6 + str(i) for i in range(2))


@pytest.mark.parametrize("token", [_fake_macaroon(), "fo1_" + "y" * 8, "fm2_" + "z" * 8])
def test_real_token_shapes_are_accepted(env, monkeypatch, token):
    monkeypatch.setenv("APIS_FLY_API_TOKEN", token)
    assert fly_machine_status._load_config().api_token == token


@pytest.mark.parametrize("suffix_token", [
    "FlyV1 fm2_a\r\nX-Evil: 1", "FlyV1 fm2_a\nb", "FlyV1\tfm2_a", "fm2_a\tb",
    " fm2_a", "fm2_a ", "FlyV1  fm2_a", "FlyV1 fm2_a b", "FlyV1 ", "a b c",
    "fm2_a\x00b", "fm2_\x7fa",
])
def test_unsafe_token_shapes_are_refused(suffix_token):
    # Tested on the validator itself: FlyConfig.from_env strips outer
    # whitespace and the OS refuses NUL in an environment value.
    assert not fly_machine_status._TOKEN_RE.fullmatch(suffix_token)


# 4. Configuration and argument refusals before any call, with no reflection.


@pytest.mark.parametrize("name,value,code", [
    ("APIS_FLY_APP", "", "missing_configuration"),
    ("APIS_FLY_API_TOKEN", "", "missing_configuration"),
    ("APIS_FLY_API_BASE", "http://127.0.0.1:9/v1", "invalid_configuration"),
    ("APIS_FLY_API_BASE", f"https://{SENTINEL}.example/v1", "invalid_configuration"),
    ("APIS_FLY_APP", f"app/../{SENTINEL}", "invalid_configuration"),
    ("APIS_FLY_API_TOKEN", f"tok\n{SENTINEL}", "invalid_configuration"),
])  # fmt: skip
def test_configuration_refusals_make_no_call(
    env, capsys, caplog, monkeypatch, name, value, code
):
    monkeypatch.setenv(name, value)
    fake = Fake({})
    exit_code, out, err, logs = run(capsys, caplog, [], fake)
    doc = envelope(out)
    assert exit_code == 2 and fake.requests == []
    assert doc == {"schema_version": 3, "complete": False, "machines": [],
                   "errors": [{"provider": None, "code": code, "http_status": None}]}  # fmt: skip
    assert_no_leak(out, err, logs)


@pytest.mark.parametrize("argv", [
    ["--provider", SENTINEL], [f"--provider={SENTINEL}"], [SENTINEL], ["--prov", "claude"],
    ["--provider"], ["--provider", "claude", "--provider", "codex"], ["--raw"], ["--json"],
    ["--debug"], ["--verbose"], ["--query", SENTINEL], ["--command", SENTINEL],
    ["--env-file", SENTINEL], ["--token", TOKEN], [TOKEN], ["--help", SENTINEL],
    ["--provider", "Claude"], ["--provider", "claude "],
])  # fmt: skip
def test_hostile_arguments_get_fixed_text_and_no_call(env, capsys, caplog, argv):
    fake = Fake({})
    code, out, err, logs = run(capsys, caplog, argv, fake)
    assert code == 2 and fake.requests == []
    assert envelope(out)["errors"] == [
        {"provider": None, "code": "invalid_arguments", "http_status": None}
    ]
    assert err == fly_machine_status.INVALID_ARGUMENTS_TEXT
    assert_no_leak(out, err, logs)


def test_help_is_static_and_reads_nothing(capsys, caplog, monkeypatch):
    monkeypatch.setattr(fly_runner.FlyConfig, "from_env",
                        classmethod(lambda cls: pytest.fail("help read config")))  # fmt: skip
    for flag in ("--help", "-h"):
        code, out, err, _ = run(capsys, caplog, [flag])
        assert code == 0 and out == fly_machine_status.HELP and err == ""
    # It names the default and the settings it reads (names, never values).
    assert "defaults to all" in fly_machine_status.HELP
    for setting in (
        "APIS_FLY_APP",
        "APIS_FLY_API_TOKEN",
        "APIS_FLY_<PROVIDER>_MACHINE_ID",
    ):
        assert setting in fly_machine_status.HELP


def test_unexpected_failure_prints_only_the_fixed_envelope(
    env, capsys, caplog, monkeypatch
):
    def boom(*a, **k):
        raise RuntimeError(SENTINEL)

    monkeypatch.setattr(fly_runner, "project_machine_status", boom)
    fake = Fake({mid: _machine(mid) for mid in IDS.values()})
    code, out, err, logs = run(capsys, caplog, [], fake)
    assert code == 2 and envelope(out)["errors"][0]["code"] == "unexpected_error"
    assert "Traceback" not in out + err
    assert_no_leak(out, err, logs)


@pytest.mark.parametrize("bad_row", [
    {"provider": "claude", "machine_state": "stopped", "run_marker_present": False,
     "job_config_present": False, "leak": SENTINEL},
    {"provider": "claude", "machine_state": SENTINEL, "run_marker_present": None,
     "job_config_present": None},
    {"provider": "claude", "machine_state": "stopped", "run_marker_present": SENTINEL,
     "job_config_present": False},
])  # fmt: skip
def test_output_shape_check_refuses_a_row_outside_the_closed_envelope(
    env, capsys, caplog, monkeypatch, bad_row
):
    # The last line of defence: should an upstream regression build a row
    # with an extra key or an out-of-domain value, the encoder refuses it and
    # only the fixed fallback is printed.
    monkeypatch.setattr(fly_runner, "project_machine_status",
                        lambda provider, machine, absent=False: dict(bad_row))  # fmt: skip
    fake = Fake({mid: _machine(mid) for mid in IDS.values()})
    code, out, err, logs = run(capsys, caplog, ["--provider", "claude"], fake)
    assert code == 2 and out == fly_machine_status.FALLBACK_OUTPUT + "\n" and err == ""
    assert_no_leak(out, err, logs)


def test_failure_outside_the_reads_prints_only_the_fixed_envelope(
    env, capsys, caplog, monkeypatch
):
    # Escapes collect() itself, so only main's last-resort handler stands
    # between the exception text (carrying a credential) and the output.
    def boom(cls):
        raise RuntimeError(f"{SENTINEL} {TOKEN}")

    monkeypatch.setattr(fly_runner.FlyConfig, "from_env", classmethod(boom))
    code, out, err, logs = run(capsys, caplog, [], Fake({}))
    assert code == 2 and out == fly_machine_status.FALLBACK_OUTPUT + "\n" and err == ""
    assert "Traceback" not in out + err
    assert_no_leak(out, err, logs)


def test_interruption_prints_a_fixed_envelope(env, capsys, caplog, monkeypatch):
    def interrupt(*a, **k):
        raise KeyboardInterrupt(SENTINEL)

    monkeypatch.setattr(fly_machine_status, "collect", interrupt)
    code, out, err, logs = run(capsys, caplog, [])
    assert code == 2 and envelope(out)["errors"][0]["code"] == "interrupted"
    assert_no_leak(out, err, logs)


# 4b. Low-level HTTP loggers, children included, are silent during the run.

CHILD_LOGGERS = ("httpcore.http11", "httpcore.connection", "httpcore.http2",
                 "httpcore.proxy", "httpcore.socks", "hpack.hpack", "h2.connection")  # fmt: skip


def test_child_transport_loggers_never_reach_root_handlers(env, capsys, caplog):
    # MockTransport never goes through httpcore, so this transport emits
    # through the real child logger names itself, as httpcore's trace does,
    # plus a child first created during the run. caplog's handler sits on the
    # root logger at DEBUG: anything propagating there is captured.
    fresh_child = "httpcore.created_during_run_" + str(time.monotonic_ns())

    class Chatty(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            for name in (*CHILD_LOGGERS, fresh_child, "httpx", "httpcore"):
                child = logging.getLogger(name)
                child.debug("trace %s %s", SENTINEL, request.url)
                child.warning("trace %s", SENTINEL)
            mid = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json=_machine(mid))

    caplog.set_level(logging.DEBUG)
    code = fly_machine_status.main([], transport=Chatty())
    out, err = capsys.readouterr()
    assert code == 0 and envelope(out)["complete"] is True
    assert SENTINEL not in caplog.text and err == ""  # not root, not last resort
    assert_no_leak(out, err, caplog.text)
    # Restored afterwards, and the instrument itself is live: the same child
    # logger now reaches the root handler.
    for name in (*CHILD_LOGGERS, fresh_child, "httpx", "httpcore"):
        restored = logging.getLogger(name)
        assert restored.disabled is False and restored.propagate is True
        assert not any(isinstance(h, logging.NullHandler) for h in restored.handlers)
    logging.getLogger("httpcore.http11").debug("after-the-run-marker")
    assert "after-the-run-marker" in caplog.text


# 4c. The deadline bounds the whole run, including cancelled work and close.


async def _ignore_cancellation_forever():
    while True:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            continue


class IgnoresCancellation(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        await _ignore_cancellation_forever()


class HangsOnClose(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request):
        mid = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json=_machine(mid))

    async def aclose(self):
        await _ignore_cancellation_forever()


@pytest.mark.parametrize("transport_cls", [IgnoresCancellation, HangsOnClose])
def test_deadline_bounds_cancelled_reads_and_a_hung_close(
    env, capsys, caplog, monkeypatch, transport_cls
):
    deadline = 0.4
    monkeypatch.setattr(fly_machine_status, "DEADLINE_SECONDS", deadline)
    caplog.set_level(logging.DEBUG)
    result: dict = {}

    def target():
        result["code"] = fly_machine_status.main([], transport=transport_cls())

    # A thread, so a regression fails this test instead of hanging the suite.
    worker = threading.Thread(target=target, daemon=True)
    started = time.monotonic()
    worker.start()
    worker.join(timeout=10)
    elapsed = time.monotonic() - started
    assert not worker.is_alive(), "the run outlived its deadline"
    assert elapsed < deadline + 1.0
    out, err = capsys.readouterr()
    doc = envelope(out)
    assert result["code"] == 2 and doc["complete"] is False and err == ""
    assert [e["code"] for e in doc["errors"]] == ["timed_out"] * 3
    assert all(r["machine_state"] == "unknown" for r in doc["machines"])
    assert "Traceback" not in out + err + caplog.text
    assert_no_leak(out, err, caplog.text)


def test_a_read_that_finished_keeps_its_row_when_another_ignores_cancellation(
    env, capsys, caplog, monkeypatch
):
    # The drain after cancelling is itself bounded inside collect, so a stuck
    # sibling costs only its own row, not the rows already read.
    monkeypatch.setattr(fly_machine_status, "DEADLINE_SECONDS", 0.4)

    class OneStuck(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            mid = request.url.path.rsplit("/", 1)[-1]
            if mid == IDS["codex"]:
                await _ignore_cancellation_forever()
            return httpx.Response(200, json=_machine(mid))

    caplog.set_level(logging.DEBUG)
    result: dict = {}
    worker = threading.Thread(
        target=lambda: result.update(
            code=fly_machine_status.main([], transport=OneStuck())
        ),
        daemon=True,
    )
    worker.start()
    worker.join(timeout=10)
    assert not worker.is_alive(), "the run outlived its deadline"
    out, err = capsys.readouterr()
    doc = envelope(out)
    assert result["code"] == 2 and err == ""
    assert [r["machine_state"] for r in doc["machines"]] == [
        "stopped",
        "unknown",
        "stopped",
    ]
    assert doc["errors"] == [
        {"provider": "codex", "code": "timed_out", "http_status": None}
    ]


# 5. The transport oracle: GET of the exact known paths only, nothing else.


def test_only_gets_of_known_machine_paths_and_no_other_effect(
    env, capsys, caplog, monkeypatch
):
    def forbidden(*a, **k):
        raise AssertionError("forbidden side effect")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    monkeypatch.setattr(fly_runner, "get_executor", forbidden)
    # The queue view reads the ledger file (``_snapshot``) and nothing more:
    # every ledger write and the lock go through these, so each is forbidden.
    for name in ("_locked", "_save", "heartbeat", "snapshot", "queue_enter",
                 "queue_touch", "queue_leave", "reserve"):
        monkeypatch.setattr(fly_runner.FlyLedger, name, forbidden)
    for name in (
        "create",
        "update",
        "start",
        "stop",
        "destroy",
        "acquire_lease",
        "release_lease",
        "get_lease",
        "list",
        "wait",
    ):
        monkeypatch.setattr(fly_runner.FlyMachinesClient, name, forbidden)
    monkeypatch.setattr(fly_runner, "read_result_record", forbidden)
    fake = Fake({mid: _machine(mid) for mid in IDS.values()})
    code, out, _, _ = run(capsys, caplog, ["--provider", "all"], fake)
    assert code == 0 and envelope(out)["complete"] is True
    assert len(fake.requests) == 3
    assert {(r.method, str(r.url)) for r in fake.requests} == {
        ("GET", f"{fly_runner.FLY_API_BASE_DEFAULT}/apps/{APP}/machines/{mid}")
        for mid in IDS.values()
    }
    assert all(r.content == b"" for r in fake.requests)
    assert list(env.iterdir()) == []
    ledger = Path(os.environ["APIS_FLY_LEDGER_FILE"])
    assert list(ledger.parent.glob(ledger.name + "*")) == []


# 6. Lifecycle consumers keep the rich objects.


def test_client_get_still_returns_the_full_machine(env):
    machine = _hostile(IDS["claude"])
    client = fly_runner.FlyMachinesClient(
        fly_runner.FlyConfig.from_env(),
        transport=Fake({IDS["claude"]: machine}).transport,
    )
    got = asyncio.run(client.get(IDS["claude"]))
    assert got["config"]["files"] == machine["config"]["files"]
    assert got["config"]["metadata"]["ateles_run_id"] == "synthetic-run-77"


def test_projector_builds_fresh_records(env):
    machine = _machine(IDS["claude"], "stopped", {"env": {"A": "1"}})
    row = fly_runner.project_machine_status("claude", machine)
    assert row == {
        "provider": "claude",
        "machine_state": "stopped",
        "run_marker_present": False,
        "job_config_present": True,
    }
    assert row is not machine and not set(row) & set(machine)
    assert (
        fly_runner.project_machine_status("claude", None, absent=True)["machine_state"]
        == "absent"
    )
    # Malformed input is unknown with null predicates: null, never false.
    unknown = {"provider": "claude", "machine_state": "unknown",
               "run_marker_present": None, "job_config_present": None}  # fmt: skip
    assert fly_runner.project_machine_status("claude", None) == unknown
    list_config = _machine(IDS["claude"], "stopped", [{"env": {"A": "1"}}])
    assert fly_runner.project_machine_status("claude", list_config) == unknown
    assert fly_runner.project_machine_status("claude", [SENTINEL]) == unknown
    unknown_state = _machine(IDS["claude"], "zzz-unrecognized", {"env": {"A": "1"}})
    assert fly_runner.project_machine_status("claude", unknown_state) == unknown


def test_script_entrypoint_as_a_file(tmp_path):
    # The documented invocation runs the file by path, with no binding: help is
    # static, and a missing configuration is the fixed refusal, not a traceback.
    import sys

    script = Path(fly_machine_status.__file__)
    workdir = tmp_path / "cwd"
    workdir.mkdir()
    child_env = {k: v for k, v in os.environ.items() if not k.startswith("APIS_FLY_")}
    child_env["ATELES_SKIP_DOTENV"] = "1"

    def invoke(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(script), *args],
            check=False,
            capture_output=True,
            text=True,
            env=child_env,
            cwd=workdir,
            timeout=60,
        )

    run_help = invoke("--help")
    assert run_help.returncode == 0 and run_help.stdout == fly_machine_status.HELP
    assert run_help.stderr == ""
    run_bare = invoke("--provider", "codex")
    assert run_bare.returncode == 2 and run_bare.stderr == ""
    assert json.loads(run_bare.stdout)["errors"] == [
        {"provider": None, "code": "missing_configuration", "http_status": None}
    ]
    assert list(workdir.iterdir()) == []


# 9. Schema version 3: one closed row shape for both binding forms.

V2_ROW_KEYS = ROW_KEYS[:7]


def _documented_v3(doc: dict) -> bool:
    """A consumer's validator, written from the documented version-3 row
    definition (module docstring and docs/cloud_hosting.md), not from the
    command's own ``_check_envelope``."""
    if list(doc) != ["schema_version", "complete", "machines", "errors"]:
        return False
    if doc["schema_version"] != 3:
        return False
    seen = []
    for row in doc["machines"]:
        if list(row) != ROW_KEYS:
            return False
        index, count, mid = row["machine_index"], row["machine_count"], row["machine_id"]
        if count is None:
            if index != 0 or mid is not None:
                return False
        elif not (type(count) is int and 1 <= count <= 8 and 0 <= index < count):
            return False
        if mid is not None and not isinstance(mid, str):
            return False
        seen.append((row["provider"], index))
    order = [fly_machine_status.PROVIDERS.index(p) for p, _ in seen]
    return order == sorted(order) and len(set(seen)) == len(seen)


def _documented_v2(doc: dict) -> bool:
    """The version-2 reader: schema 2 and its closed seven-key row."""
    return doc.get("schema_version") == 2 and all(
        list(row) == V2_ROW_KEYS for row in doc["machines"])


@pytest.mark.parametrize("form,codex_ids", [
    ("singular", None),
    ("plural-one", "m-one"),
    ("plural-many", "m-c,m-a,m-b"),
])
def test_every_binding_form_emits_the_same_closed_v3_row(
    env, monkeypatch, capsys, caplog, form, codex_ids
):
    if codex_ids is not None:
        monkeypatch.delenv(fly_runner.login_machine_setting("codex"))
        monkeypatch.setenv(fly_runner.login_machines_setting("codex"), codex_ids)
    answers = {mid: _machine(mid) for mid in [*IDS.values(), "m-one", "m-a", "m-b", "m-c"]}
    code, out, err, _ = run(capsys, caplog, [], Fake(answers))
    doc = envelope(out)
    assert code == 0 and err == ""
    assert doc["schema_version"] == 3
    assert {tuple(row) for row in doc["machines"]} == {tuple(ROW_KEYS)}
    assert _documented_v3(doc)
    assert not _documented_v2(doc)  # a version-2 reader refuses it
    codex = [row for row in doc["machines"] if row["provider"] == "codex"]
    if form == "singular":
        assert [(r["machine_id"], r["machine_index"], r["machine_count"]) for r in codex] \
            == [(None, 0, 1)]
    elif form == "plural-one":
        assert [(r["machine_id"], r["machine_index"], r["machine_count"]) for r in codex] \
            == [("m-one", 0, 1)]
    else:
        assert [(r["machine_id"], r["machine_index"], r["machine_count"]) for r in codex] \
            == [("m-c", 0, 3), ("m-a", 1, 3), ("m-b", 2, 3)]
    # Ordered by provider, then by configured order.
    assert [r["provider"] for r in doc["machines"]] == (
        ["claude"] + ["codex"] * len(codex) + ["cursor"])
    for row in doc["machines"]:
        if row["provider"] != "codex":
            assert (row["machine_id"], row["machine_index"], row["machine_count"]) \
                == (None, 0, 1)


def test_unread_placeholder_rows_are_v3_rows(env, monkeypatch, capsys, caplog):
    monkeypatch.setenv(fly_runner.login_machine_setting("codex"), IDS["claude"])
    code, out, _, _ = run(capsys, caplog, [], Fake({}))
    doc = envelope(out)
    assert code == 2 and _documented_v3(doc)
    assert all({k: row[k] for k in UNREAD} == UNREAD for row in doc["machines"])


def _v3_row(**changes) -> dict:
    row = {"provider": "codex", "machine_state": "stopped", "run_marker_present": False,
           "job_config_present": False, "run_id": None, "queued_count": 0,
           "waiters": [], **SINGULAR}
    return {**row, **changes}


@pytest.mark.parametrize("version,rows", [
    (2, [{k: _v3_row()[k] for k in V2_ROW_KEYS}]),      # a genuine version-2 envelope
    (2, [_v3_row()]),                                    # v3 rows labelled version 2
    (3, [{k: _v3_row()[k] for k in V2_ROW_KEYS}]),      # v2 rows labelled version 3
    (3, [{**{k: _v3_row()[k] for k in V2_ROW_KEYS},
          "machine_id": "m-one", "job_run_id": None}]),  # the old plural row
    (3, [_v3_row(machine_index=1, machine_count=1)]),
    (3, [_v3_row(machine_count=9)]),
    (3, [_v3_row(machine_count=None)]),                  # count null needs id null, 0
    (3, [_v3_row(machine_id="m-one", machine_count=None)]),
    (3, [_v3_row(machine_index=True)]),
    (3, [_v3_row(machine_id="bad id")]),
])
def test_the_v3_validator_refuses_anything_else(version, rows):
    doc = {"schema_version": version, "complete": True, "machines": rows, "errors": []}
    if rows == [_v3_row(machine_count=None)]:
        # index 0, id null, count null is the documented unread placeholder.
        fly_machine_status._check_envelope(doc)
        doc["machines"][0]["machine_index"] = 1
    with pytest.raises(ValueError):
        fly_machine_status._check_envelope(doc)


def test_the_v3_validator_accepts_its_own_shape():
    doc = {"schema_version": 3, "complete": True,
           "machines": [_v3_row(), _v3_row(provider="cursor", machine_id="m-a",
                                            machine_index=1, machine_count=2)],
           "errors": []}
    fly_machine_status._check_envelope(doc)
    assert fly_machine_status.SCHEMA_VERSION == 3
