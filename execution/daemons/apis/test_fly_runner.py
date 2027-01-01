"""The Fly executor (ateles#1456): Machines API calls, the per-job credential
set, caps, the reaper, login machines, and the skill_runner seam.

The Fly API is an ``httpx.MockTransport``; GitHub minting/revocation and the
Neotoma result read are injected fakes. No test touches the network.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import base64
import contextlib
import copy
import fcntl
import importlib.util
import json
import logging
import math
import os
import re
import sys
import types
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

_DAEMON_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _DAEMON_DIR.parent.parent.parent
for _p in (str(_REPO_ROOT), str(_DAEMON_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fly_runner  # noqa: E402
import apis  # noqa: E402
import skill_runner  # noqa: E402
from lib.daemon_runtime import AgentDefinition  # noqa: E402
from lib.daemon_runtime.action_type import (  # noqa: E402
    QUOTED_RECORDS_START,
    QUOTED_RECORDS_END,
)

FLY_TOKEN = "fly-deploy-token-canary-0001"
SHARED_BEARER = "shared-daemon-bearer-canary-0002"
SHARED_PAT = "shared-ateles-pat-canary-0003"
DAEMON_GH = "daemon-github-token-canary-0004"
MINTED = "ghs_minted_installation_token_0005"
CLAUDE_OAUTH = "claude-oauth-canary-0006"
CANARY = "operator-canary-value-0007"
FORBIDDEN_VALUES = (FLY_TOKEN, SHARED_BEARER, SHARED_PAT, DAEMON_GH, CANARY)


def complete_record(run_id: str, **fields) -> dict:
    """A result record as run_job.build_record writes it: every field."""
    record = {"run_id": run_id, "exit_code": 0, "stdout": "", "stdout_truncated": False,
              "stderr_tail": "", "wall_ms": 1, "timed_out": False, "refused": "",
              "probe_ok": True}  # fmt: skip
    record.update(fields)
    return record


def _present(machine: dict) -> dict:
    """A machine as the Machines API answers for it: always with a version
    and a config object (the double fills them in) unless a test marks the
    machine ``_raw`` to serve an incomplete answer on purpose."""
    out = {k: v for k, v in machine.items() if k not in ("_raw", "_settle")}
    if not machine.get("_raw"):
        out.setdefault("instance_id", "v0")
        out.setdefault("config", {})
    return out


def _corrupt(data, field: str, mode: str):
    """Make one field of an answer absent, null or the wrong type."""
    data = dict(data)
    if mode == "absent":
        data.pop(field, None)
    elif mode == "null":
        data[field] = None
    else:
        data[field] = 12345 if isinstance(data.get(field), str) else "wrong-type"
    return data


class FakeFly:
    """A stateful stand-in for the Machines API, with failure knobs."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.machines: dict[str, dict] = {}
        self.wait_status = 200
        self.create_status = 201
        self.next_id = 0
        # "ok" | "lost" (machine created, response 500) | "refused" (422, nothing
        # created) | "connect" (connection never made, nothing created)
        self.create_mode = "ok"
        self.start_lost = False  # the start takes effect, the response is a 500
        self.stop_effective = True  # a stop request actually stops the machine
        self.sticky: set[str] = set()  # delete acknowledged, machine keeps running
        self.sticky_all = False
        self.stored: list[str] = []  # the run id of every config actually stored
        self.leases: dict[str, dict] = {}
        self.lease_log: list[tuple[str, str]] = []
        self.lease_mode = "ok"  # "ok" | "error" | "no_nonce"
        self.enforce_version = True  # Fly documents the field, not its mismatch status
        # {"kind": "machine"|"list_entry"|"lease_view"|"lease_grant", "field",
        #  "mode": "absent"|"null"|"wrong", "when": callable(request) -> bool}
        self.corrupt: dict | None = None
        self.lease_view_override = None  # a raw GET /lease answer, e.g. {"data": {}}
        self.release_fails = False
        # After a config update a login machine reports "created" for this many
        # reads before it is "stopped" again, as Fly does for a moment.
        self.settle_reads = 0
        self.never_settles = False  # it stays "created"; the wait times out
        self.wait_settles = True  # the wait endpoint returns once it settled
        # A nonce sent for a machine that holds no lease (an expired one) is
        # refused, the strict reading of Fly's lease rules.
        self.reject_stale_nonce = False
        # Malformed answers: {"list": "malformed"|"object"|"null", "get": "null"|"other-id"}
        self.bad: dict[str, str] = {}

    @property
    def create_lost(self) -> bool:
        return self.create_mode == "lost"

    @create_lost.setter
    def create_lost(self, value: bool) -> None:
        self.create_mode = "lost" if value else "ok"

    @property
    def sticky_delete(self) -> bool:
        return self.sticky_all

    @sticky_delete.setter
    def sticky_delete(self, value: bool) -> None:
        self.sticky_all = value

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        method = request.method
        assert path.startswith("/v1/apps/runner-app/"), path
        rest = path[len("/v1/apps/runner-app"):]
        if method == "POST" and rest == "/machines":
            if self.create_mode == "connect":
                raise httpx.ConnectError("injected: connection refused")
            if self.create_mode == "refused":
                return httpx.Response(422, json={"error": "invalid config"})
            if self.create_status >= 400:
                return httpx.Response(self.create_status, json={"error": "no capacity"})
            self.next_id += 1
            mid = f"m{self.next_id}"
            self.machines[mid] = {"id": mid, "state": "started", **json.loads(request.content)}
            if self.create_mode == "lost":
                return httpx.Response(500, json={"error": "response lost"})
            return httpx.Response(201, json={"id": mid, "instance_id": f"i{self.next_id}"})
        if method == "GET" and rest == "/machines":
            mode = self.bad.get("list")
            if mode == "malformed":
                return httpx.Response(200, content=b"{not json")
            if mode == "object":
                return httpx.Response(200, json={})
            if mode == "null":
                return httpx.Response(200, json=None)
            listing = [_present(m) for m in self.machines.values()]
            if self.corrupt and self.corrupt["kind"] == "list_entry" and self._when(request):
                listing = [_corrupt(m, self.corrupt["field"], self.corrupt["mode"])
                           for m in listing]  # fmt: skip
            return httpx.Response(200, json=listing)
        parts = rest.split("/")  # ['', 'machines', id, ...]
        mid = parts[2]
        # ── Leases, as Fly documents them: an exclusive lock on modifying a
        # machine; later calls carry the nonce header; an update without it
        # on a leased machine fails. This double also refuses start, stop
        # and delete without it (the docs are silent; the code never relies
        # on either answer).
        if len(parts) == 4 and parts[3] == "lease":
            held = self.leases.get(mid)
            given = request.headers.get("fly-machine-lease-nonce", "")
            if method == "POST":
                if self.lease_mode == "error":
                    return httpx.Response(500, json={"error": "lease service unavailable"})
                if self.lease_mode == "no_nonce":
                    return httpx.Response(200, json={"status": "success", "data": {}})
                if held and given != held["nonce"]:
                    return httpx.Response(409, json={"error": "machine already leased"})
                body = json.loads(request.content or b"{}")
                nonce = held["nonce"] if held else f"nonce-{len(self.lease_log)}-{mid}-secret"
                self.leases[mid] = {"nonce": nonce, "description": body.get("description", ""),
                                    "expires_at": 4_000_000_000}  # fmt: skip
                self.lease_log.append(("acquire", mid))
                grant = {"nonce": nonce, "expires_at": 4_000_000_000,
                         "description": body.get("description", "")}
                if self.corrupt and self.corrupt["kind"] == "lease_grant" and self._when(request):
                    grant = _corrupt(grant, self.corrupt["field"], self.corrupt["mode"])
                return httpx.Response(200, json={"status": "success", "data": grant})
            if method == "GET":
                if self.corrupt and self.corrupt["kind"] == "lease_view" and self._when(request):
                    view = {"description": (held or {}).get("description", "x"),
                            "expires_at": (held or {}).get("expires_at", 4_000_000_000)}
                    view = _corrupt(view, self.corrupt["field"], self.corrupt["mode"])
                    return httpx.Response(200, json={"status": "success", "data": view})
                if self.lease_view_override is not None:
                    return httpx.Response(200, json=self.lease_view_override)
                if not held:
                    return httpx.Response(404, json={"error": "no lease"})
                return httpx.Response(200, json={"status": "success", "data": {
                    "description": held["description"], "expires_at": held["expires_at"]}})
            if method == "DELETE":
                if self.release_fails:
                    return httpx.Response(500, json={"error": "release failed"})
                if not held:
                    return httpx.Response(404, json={"error": "no lease"})
                if given != held["nonce"]:
                    return httpx.Response(409, json={"error": "wrong nonce"})
                del self.leases[mid]
                self.lease_log.append(("release", mid))
                return httpx.Response(200, json={"ok": True})
        held = self.leases.get(mid)
        if held and method in ("POST", "DELETE") and (
            request.headers.get("fly-machine-lease-nonce", "") != held["nonce"]
        ):
            return httpx.Response(409, json={"error": "machine is leased; nonce required"})
        if (self.reject_stale_nonce and not held and method in ("POST", "DELETE")
                and request.headers.get("fly-machine-lease-nonce", "")):  # fmt: skip
            return httpx.Response(409, json={"error": "lease nonce is not current"})
        settling = mid in self.machines and "_settle" in self.machines[mid]
        if method == "GET" and len(parts) == 4 and parts[3] == "wait" and settling:
            if self.never_settles or not self.wait_settles:
                return httpx.Response(408, json={"error": "deadline exceeded"})
            self.machines[mid]["state"] = "stopped"
            del self.machines[mid]["_settle"]
            return httpx.Response(200, json={"ok": True})
        if method == "GET" and len(parts) == 3 and settling and not self.never_settles:
            machine = self.machines[mid]
            if machine["_settle"] <= 0:
                machine["state"] = "stopped"
                del machine["_settle"]
            else:
                machine["_settle"] -= 1
        if method == "GET" and len(parts) == 4 and parts[3] == "wait":
            if not self.stop_effective and self.machines.get(mid, {}).get("state") == "started":
                return httpx.Response(408, json={"error": "still running"})  # never stops
            if self.wait_status != 200:
                return httpx.Response(self.wait_status, json={"error": "timeout"})
            if mid in self.machines and not self.machines[mid].get("login"):
                del self.machines[mid]  # auto_destroy
            elif mid in self.machines:
                self.machines[mid]["state"] = "stopped"  # run_job exited
            return httpx.Response(200, json={"ok": True})
        if method == "GET" and len(parts) == 3:
            if self.bad.get("get") == "null":
                return httpx.Response(200, json=None)
            if self.bad.get("get") == "other-id" and mid in self.machines:
                return httpx.Response(200, json={**self.machines[mid], "id": "someone-else"})
            if mid not in self.machines:
                return httpx.Response(404, json={"error": "not found"})
            answer = _present(self.machines[mid])
            if self.corrupt and self.corrupt["kind"] == "machine" and self._when(request):
                answer = _corrupt(answer, self.corrupt["field"], self.corrupt["mode"])
            return httpx.Response(200, json=answer)
        if method == "POST" and len(parts) == 3:  # update
            body = json.loads(request.content)
            machine = self.machines.setdefault(mid, {"id": mid, "login": True, "state": "stopped"})
            current = machine.get("instance_id")
            if (self.enforce_version and "current_version" in body and current
                    and body["current_version"] != current):  # fmt: skip
                return httpx.Response(412, json={"error": "machine version changed"})
            machine["config"] = body["config"]
            self.stored.append(fly_runner._config_run_id(body["config"]))
            if machine.get("login") and (self.settle_reads or self.never_settles):
                machine["state"] = "created"  # transitional, right after the update
                machine["_settle"] = self.settle_reads
            if current:
                machine["instance_id"] = f"{current}+"
            return httpx.Response(200, json={"id": mid, "instance_id": machine.get("instance_id")
                                             or "i-login"})  # fmt: skip
        if method == "POST" and parts[3:] == ["start"]:
            if mid in self.machines:
                self.machines[mid]["state"] = "started"
            if self.start_lost:
                return httpx.Response(500, json={"error": "response lost"})
            return httpx.Response(200, json={"ok": True})
        if method == "POST" and parts[3:] == ["stop"]:
            if mid in self.machines and self.stop_effective:
                self.machines[mid]["state"] = "stopped"
            return httpx.Response(200, json={"ok": True})
        if method == "DELETE":
            if not (self.sticky_all or mid in self.sticky):
                self.machines.pop(mid, None)
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(500, json={"error": f"unhandled {method} {rest}"})

    def _when(self, request) -> bool:
        when = (self.corrupt or {}).get("when")
        return True if when is None else bool(when(request))

    def calls(self, method: str, suffix: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.endswith(suffix)]


# Production runs every provider on its login machine. The per-job machine
# path (create, wait, destroy, reap strays) is still the generic path for a
# provider without one, and most tests below exercise those mechanics with
# Claude as that provider. Tests of the Claude login machine request the
# ``claude_login`` fixture instead.
PER_JOB_TEST_LOGIN_PROVIDERS = frozenset({"codex", "cursor"})


@pytest.fixture(autouse=True)
def _claude_runs_per_job_unless_its_login_machine_is_tested(request, monkeypatch):
    if "claude_login" not in request.fixturenames:
        monkeypatch.setattr(fly_runner, "LOGIN_PROVIDERS", PER_JOB_TEST_LOGIN_PROVIDERS)


@pytest.fixture
def fly_env(monkeypatch, tmp_path):
    keys = tmp_path / "keys"
    keys.mkdir()
    (keys / "lanius.jwk.json").write_text(json.dumps(_valid_role_jwk()))
    for name, value in {
        "APIS_FLY_APP": "runner-app",
        "APIS_FLY_API_TOKEN": FLY_TOKEN,
        "APIS_FLY_IMAGE": "registry.fly.io/runner-app:abc123",
        "APIS_FLY_REGION": "ams",
        "NEOTOMA_BASE_URL": "https://neotoma.example.test",
        "NEOTOMA_BEARER_TOKEN": SHARED_BEARER,
        "ATELES_AGENT_PAT": SHARED_PAT,
        "PAVO_AGENT_PAT": "pavo-pat-canary-0008",
        "GITHUB_TOKEN": DAEMON_GH,
        "GH_TOKEN": DAEMON_GH,
        "CLAUDE_CODE_OAUTH_TOKEN": CLAUDE_OAUTH,
        "ATELES_FLY_CANARY_SENTINEL": CANARY,
        "APIS_FLY_PROBE_ENV_NAMES": "ATELES_FLY_CANARY_SENTINEL",
        "ATELES_PRIVATE_KEYS_DIR": str(keys),
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("LANIUS_NEOTOMA_TOKEN", raising=False)
    monkeypatch.setattr(fly_runner, "_ADMISSION_CACHE", {})
    session = FakeSession()
    monkeypatch.setattr(fly_runner, "_admission_http_client", session.client)
    _SESSIONS[str(tmp_path)] = session
    return tmp_path


# fly_env's stand-in Neotoma /session, by the fixture's tmp_path.
_SESSIONS: dict[str, "FakeSession"] = {}


class FakeSession:
    """Neotoma's ``GET /session``: answers with an admission decision and
    records each (signed) request."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answer: dict | None = {"aauth": {"admitted": True}}
        self.fail = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            raise httpx.ConnectError("injected: Neotoma unreachable")
        return httpx.Response(200, json=self.answer)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def _session(fly_env) -> FakeSession:
    return _SESSIONS[str(fly_env)]


def _valid_role_jwk() -> dict[str, str]:
    """P-256's generator point is the public point for private scalar one."""
    def encoded(hex_value: str) -> str:
        return base64.urlsafe_b64encode(bytes.fromhex(hex_value)).rstrip(b"=").decode()

    return {
        "kty": "EC", "crv": "P-256",
        "x": encoded("6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296"),
        "y": encoded("4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5"),
        "d": encoded("00" * 31 + "01"),
        "sub": "lanius@ateles-swarm",
    }


class Clock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


# Valid limits that one maximum-length run cannot fit: the smallest budget
# and the highest hourly rate the settings allow.
EXHAUSTING = {"budget_usd": 0.01, "rate_per_second_usd": 100.0 / 3600}


def _admitted(data: dict) -> dict:
    """Seeded reservations as admission would have counted them: the day's
    launch count covers every reservation started that day."""
    n = sum(1 for e in data["in_flight"].values()
            if isinstance(e, dict) and not e.get("untracked")
            and isinstance(e.get("started_at"), (int, float))
            and fly_runner._day_key(e["started_at"]) == data["day"])  # fmt: skip
    data["launches_today"] = max(data["launches_today"], n)
    return data


def make_executor(fake: FakeFly, *, record=None, clock=None, mint=None, **overrides):
    config = fly_runner.FlyConfig.from_env()
    for key, value in overrides.items():
        setattr(config, key, value)
    minted: list[str] = []
    revoked: list[str] = []

    def _mint(repo, prefix):
        minted.append(repo)
        return MINTED

    def _revoke(token):
        revoked.append(token)

    async def _read(run_id):
        if record is None:
            return None
        return complete_record(run_id, **record)

    executor = fly_runner.FlyExecutor(
        config,
        client=fly_runner.FlyMachinesClient(config, transport=httpx.MockTransport(fake.handler)),
        mint=mint or _mint,
        revoke=_revoke,
        read_result=_read,
        clock=clock or Clock(),
    )
    executor._last_reap = float("inf")  # reaper tested on its own
    return executor, minted, revoked


# A role with neither web access nor a shell: the only kind of role a Fly job
# gives Neotoma tools (test_fly_cloud_tool_selection.py has the rule).
NO_NETWORK_ROLE_TOOLS = ["Read", "mcp__mcpsrv_neotoma__*"]


def _no_network_role(monkeypatch):
    """The ``seam`` role (``*`` by default) as one that gets its Neotoma tools."""
    monkeypatch.setattr(
        skill_runner, "_load_agent_def",
        lambda role: AgentDefinition(entity_id="e", name=role, prompt_markdown="You are lanius.",
                                     tool_allowlist=NO_NETWORK_ROLE_TOOLS,
                                     aauth_sub=f"{role}@ateles-swarm"),
    )  # fmt: skip


def _job(provider="claude", **kw):
    kw.setdefault("role_tools", NO_NETWORK_ROLE_TOOLS)
    return fly_runner.build_job(
        provider=provider,
        role="lanius",
        cmd=["/opt/homebrew/bin/claude", "--print", "--mcp-config", "/tmp/apis_mcp_x.json"],
        stdin=b"the task",
        timeout=kw.pop("timeout", 60),
        repository="owner/repo",
        github_requested=True,
        mcp_config_path="/tmp/apis_mcp_x.json",
        **kw,
    )


def _files(body: dict) -> dict[str, bytes]:
    return {
        f["guest_path"]: base64.b64decode(f["raw_value"]) for f in body["config"]["files"]
    }


@pytest.mark.parametrize("repository", [
    "Markmhendrickson/markmhendrickson", "markmhendrickson/Markmhendrickson", "MARKMHENDRICKSON/MARKMHENDRICKSON",
    "markmhendrickson/markmhendrickson ", " markmhendrickson/markmhendrickson",
    "markmhendrickson/markmhendrickson\n", "markmhendrickson/markmhendrickson-x",
    "x-markmhendrickson/markmhendrickson", "other/markmhendrickson", "markmhendrickson/other",
    "markmhendrickson\\markmhendrickson", "markmhendrickson/markmhendrickson/extra", "", "owner/repo"])
def test_a_near_match_of_a_listed_repository_gets_the_default_cap(repository):
    assert fly_runner.origin_cap_for_repository(repository) == fly_runner.DEFAULT_ORIGIN_CAP_BYTES


def test_origin_cap_is_selected_from_apiss_repository_allowlist(fly_env, monkeypatch):
    assert fly_runner.origin_cap_for_repository("markmhendrickson/markmhendrickson") == 512 * 1024 * 1024
    assert fly_runner.origin_cap_for_repository("owner/repo") == fly_runner.DEFAULT_ORIGIN_CAP_BYTES
    monkeypatch.setitem(fly_runner.REPOSITORY_ORIGIN_CAPS, "bad/repo", "999999999")
    assert fly_runner.origin_cap_for_repository("bad/repo") == fly_runner.DEFAULT_ORIGIN_CAP_BYTES
    job = _job()
    job.origin_cap_bytes = 999999999  # a caller's mutable job object is not the policy source
    files = fly_runner.job_files(job, fly_runner.FlyConfig.from_env())
    spec = json.loads(next(base64.b64decode(f["raw_value"]) for f in files
                           if f["guest_path"].endswith("/job.json")))
    assert spec["origin_cap_bytes"] == fly_runner.DEFAULT_ORIGIN_CAP_BYTES


def test_failed_delivery_diagnostics_are_fixed_vocabulary():
    got = fly_runner.delivery_result_from_record({
        "delivery_status": "not_delivered", "stop_elapsed_ms": 1000,
        "cli_exit_state": "exited_nonzero:2", "stop_commit_count": 3,
        "last_tool_class": "unknown"})
    assert (got["stop_elapsed_ms"], got["cli_exit_state"], got["stop_commit_count"],
            got["last_tool_class"]) == (1000, "exited_nonzero:2", 3, "unknown")
    bad = fly_runner.delivery_result_from_record({
        "delivery_status": "not_delivered", "stop_elapsed_ms": "agent says 1000",
        "cli_exit_state": "agent output", "stop_commit_count": -1,
        "last_tool_class": {"agent": "text"}})
    assert all(bad[k] == "unknown" for k in ("stop_elapsed_ms", "cli_exit_state",
                                             "stop_commit_count", "last_tool_class"))
    fallback = fly_runner.delivery_result_from_record({
        "delivery_status": "not_delivered",
        "probe_report": json.dumps({"delivery_stop": {
            "stop_elapsed_ms": 1000, "cli_exit_state": "exited_nonzero:2",
            "stop_commit_count": 3, "last_tool_class": "unknown"}})})
    assert fallback["stop_commit_count"] == 3 and fallback["cli_exit_state"] == "exited_nonzero:2"


def test_operator_delivery_notice_includes_bounded_stop_facts():
    import build_delivery
    result = skill_runner.SkillResult(
        "cicada", False, 1, "", "", fly_delivery_status="not_delivered",
        remote_run_id="fly-inert", fly_stop_elapsed_ms=1200,
        fly_cli_exit_state="exited_nonzero:1", fly_stop_commit_count=2,
        fly_last_tool_class="unknown")
    text = build_delivery.fly_delivery_summary(result)
    assert "elapsed_ms=1200; cli=exited_nonzero:1; commits=2; last_tool=unknown" in text


def test_operator_delivery_notice_never_carries_the_agents_output():
    # The run's own stdout and stderr (its ordinary result channel) are sanitized
    # and capped on the record; the operator NOTICE for a stopped run is built from
    # fixed facts only, so a marker the agent printed never reaches it.
    import build_delivery
    result = skill_runner.SkillResult(
        "cicada", False, 1, "AGENT-STDOUT-MARKER do the following", "AGENT-STDERR-MARKER",
        fly_delivery_status="not_delivered", remote_run_id="fly-inert", fly_stop_elapsed_ms=1200,
        fly_cli_exit_state="exited_nonzero:1", fly_stop_commit_count=2, fly_last_tool_class="unknown")
    text = build_delivery.fly_delivery_summary(result)
    assert "MARKER" not in text and "do the following" not in text
    assert "cli=exited_nonzero:1" in text


def _all_request_text(fake: FakeFly) -> str:
    return "\n".join(
        (r.content or b"").decode() + json.dumps(_decoded_files(r)) for r in fake.requests
    )


def _decoded_files(request: httpx.Request) -> list[str]:
    try:
        body = json.loads(request.content or b"{}")
    except ValueError:
        return []
    files = (body.get("config") or {}).get("files") or []
    return [base64.b64decode(f["raw_value"]).decode(errors="replace") for f in files]


# ── Default off ──────────────────────────────────────────────────────────────


def test_off_by_default(monkeypatch):
    monkeypatch.delenv("APIS_FLY_RUNNER_CLASSES", raising=False)
    assert fly_runner.wants_fly(None, "carry_forward_check") is False
    assert fly_runner.wants_fly(None, None) is False
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    assert fly_runner.wants_fly(None, "carry_forward_check") is True
    assert fly_runner.wants_fly(None, "build") is False
    assert fly_runner.wants_fly("local", "carry_forward_check") is False
    assert fly_runner.wants_fly("fly", None) is True


# ── Per-job machine ──────────────────────────────────────────────────────────


def _runner_image_module():
    path = Path(__file__).resolve().parents[3] / "deploy" / "fly-runner" / "run_job.py"
    spec = importlib.util.spec_from_file_location("fly_run_job_contract", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_launcher_and_the_runner_agree_on_the_job_contract():
    assert fly_runner.LAUNCH_CONTRACT == _runner_image_module().MIN_LAUNCH_CONTRACT


def test_a_job_this_launcher_sends_is_accepted_by_the_runner_and_not_without_the_field(
    fly_env, tmp_path
):
    """Both real sides: the files a launch ships, read by the runner's loader."""
    runner = _runner_image_module()
    fake = FakeFly()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok\n", "stderr_tail": ""})
    asyncio.run(executor.run(_job()))
    (create,) = fake.calls("POST", "/machines")
    job_dir = tmp_path / "job"
    for guest_path, content in _files(json.loads(create.content)).items():
        target = job_dir / guest_path.removeprefix("/run/job/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    assert runner.load_job(job_dir).role

    spec = json.loads((job_dir / "job.json").read_text())
    del spec["launch_contract"]
    (job_dir / "job.json").write_text(json.dumps(spec))
    with pytest.raises(runner.JobError, match="older than this runner accepts"):
        runner.load_job(job_dir)


def test_per_job_machine_config_and_credential_set(fly_env, caplog):
    caplog.set_level(logging.DEBUG)
    fake = FakeFly()
    executor, minted, revoked = make_executor(
        fake, record={"exit_code": 0, "stdout": "GATE_INHERITANCE: clear\n", "stderr_tail": ""}
    )
    job = _job()

    rc, out, err = asyncio.run(executor.run(job))
    assert (rc, out) == (0, b"GATE_INHERITANCE: clear\n")

    (create,) = fake.calls("POST", "/machines")
    body = json.loads(create.content)
    cfg = body["config"]
    assert cfg["auto_destroy"] is True
    assert cfg["restart"] == {"policy": "no"}
    assert cfg["guest"] == {"cpu_kind": "shared", "cpus": 2, "memory_mb": 2048}
    assert cfg["image"] == "registry.fly.io/runner-app:abc123"
    assert body["region"] == "ams"
    # PID 1 env: non-secret settings only.
    assert set(cfg["env"]) == {
        "ATELES_RUN_ID", "ATELES_RUN_ROLE", "ATELES_RUN_PROVIDER",
        "ATELES_RUN_REPOSITORY", "ATELES_RUN_DEADLINE",
    }  # fmt: skip

    files = _files(body)
    secret_names = {p.rsplit("/", 1)[1] for p in files if "/secrets/" in p}
    assert secret_names == {
        "GITHUB_TOKEN", "GH_TOKEN", "NEOTOMA_AAUTH_PRIVATE_JWK",
    }  # fmt: skip
    assert files["/run/job/secrets/GITHUB_TOKEN"].decode() == MINTED
    spec = json.loads(files["/run/job/job.json"])
    assert spec["neotoma_jwk_name"] == "NEOTOMA_AAUTH_PRIVATE_JWK"
    assert spec["neotoma_token_name"] == ""
    assert "NEOTOMA_BEARER_TOKEN" in spec["probe_env_names"]
    assert "ATELES_AGENT_PAT" in spec["probe_env_names"]
    assert "PAVO_AGENT_PAT" in spec["probe_env_names"]
    assert "ATELES_FLY_CANARY_SENTINEL" in spec["probe_env_names"]
    argv = json.loads(files["/run/job/argv.json"])
    assert argv[0] == "claude"
    assert fly_runner.MCP_CONFIG_PLACEHOLDER in argv
    assert "/tmp/apis_mcp_x.json" not in argv

    # Never the PAT, the daemon token, the shared bearer, the deploy token or
    # the canary, in any request body or file.
    text = _all_request_text(fake)
    for value in FORBIDDEN_VALUES:
        assert value not in text
    # The deploy token is only ever an Authorization header, and never logged.
    assert all(r.headers["authorization"] == f"Bearer {FLY_TOKEN}" for r in fake.requests)
    assert FLY_TOKEN not in caplog.text and MINTED not in caplog.text

    assert minted == ["owner/repo"]
    assert revoked == [MINTED]
    assert executor.ledger.snapshot()["in_flight"] == {}
    assert executor.ledger.snapshot()["spend_usd"] >= 0


def test_key_only_claude_role_with_neotoma_tools_uses_the_signing_proxy(fly_env):
    job = _job(neotoma_tools_granted=True)
    spec = json.loads(base64.b64decode(next(
        f["raw_value"] for f in fly_runner.job_files(job, fly_runner.FlyConfig.from_env())
        if f["guest_path"].endswith("/job.json"))))
    assert spec["neotoma_mcp"] == "proxy"
    assert job.neotoma_tools_unavailable is False
    assert spec["neotoma_jwk_name"] == fly_runner.AAUTH_JWK_JOB_NAME
    assert "LANIUS_NEOTOMA_TOKEN" not in job.secrets  # nothing minted


def test_key_wins_over_a_legacy_token_for_the_proxy(fly_env, monkeypatch):
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-0009")
    assert _job(neotoma_tools_granted=True).neotoma_mcp == "proxy"


def test_key_only_claude_job_is_admitted_with_a_signed_session_request(fly_env):
    job = _job(neotoma_tools_granted=True)
    assert job.neotoma_mcp == "proxy"
    (request,) = _session(fly_env).requests
    assert request.method == "GET"
    assert str(request.url) == "https://neotoma.example.test/session"
    assert "signature" in request.headers and "signature-key" in request.headers
    assert "authorization" not in request.headers


def test_key_not_admitted_by_neotoma_is_ineligible(fly_env):
    _session(fly_env).answer = {"aauth": {"admitted": False, "admission_reason": "no_match"}}
    with pytest.raises(fly_runner.FlyIneligible,
                       match=r"role 'lanius''s AAuth key is not admitted by Neotoma \(no_match\)"):
        _job(neotoma_tools_granted=True)


def _codex_neotoma_job(**kw):
    return fly_runner.build_job(
        provider="codex", role="lanius", cmd=["/x/codex", "exec", "--ephemeral", "-"],
        stdin=b"t", timeout=60, repository="owner/repo", github_requested=True,
        mcp_config_path=None, neotoma_tools_granted=True, **kw)


def _codex_overrides(argv: list[str]) -> dict:
    """Every ``-c key=value`` in *argv*, parsed as Codex parses it (TOML)."""
    import tomllib

    out: dict = {}
    for i, arg in enumerate(argv[:-1]):
        if arg == "-c" and argv[i + 1] != fly_runner.MCP_CONFIG_PLACEHOLDER:
            key, _, value = argv[i + 1].partition("=")
            out[key] = tomllib.loads(f"v = {value}")["v"]
    return out


def test_a_codex_job_gets_no_neotoma_tools_whatever_its_grant(fly_env, monkeypatch):
    # Codex always has a shell: no proxy, no MCP override, no static token.
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-0009")
    for grant in ({"mcpsrv_neotoma": ("retrieve_entities", "store")},
                  {"mcpsrv_neotoma": None}, None):  # fmt: skip
        job = _codex_neotoma_job(neotoma_tool_grant=grant, role_tools=NO_NETWORK_ROLE_TOOLS)
        assert job.neotoma_mcp == "" and job.neotoma_tools_unavailable is True
        assert job.neotoma_tool_allowlist is None
        assert job.neotoma_jwk_name == fly_runner.AAUTH_JWK_JOB_NAME
        assert "LANIUS_NEOTOMA_TOKEN" not in job.secrets
        assert job.argv == ["codex", "exec", "--ignore-user-config", "--ephemeral", "-"]


def _codex_proxy_argv(enabled_tools):
    return fly_runner.runner_argv(
        "codex", ["/x/codex", "exec", "--ephemeral", "-"], None,
        codex_neotoma_proxy=True, codex_enabled_tools=enabled_tools)  # fmt: skip


def test_codex_proxy_overrides_name_the_server_and_its_grant():
    argv = _codex_proxy_argv(("retrieve_entities", "store"))
    i = argv.index(fly_runner.MCP_CONFIG_PLACEHOLDER)
    assert argv[i - 1] == "-c" and argv[:2] == ["codex", "exec"]
    assert argv[-1] == "-"  # the prompt-from-stdin marker stays last
    server = "mcp_servers.mcpsrv_neotoma"
    assert _codex_overrides(argv) == {
        f"{server}.required": True,
        f"{server}.enabled_tools": ["retrieve_entities", "store"],
        f"{server}.default_tools_approval_mode": "prompt",
        f"{server}.tools.retrieve_entities.approval_mode": "approve",
    }
    assert "bearer" not in " ".join(argv).lower()


def test_codex_proxy_overrides_for_a_whole_server_grant_name_no_tool_list():
    assert "mcp_servers.mcpsrv_neotoma.enabled_tools" not in _codex_overrides(
        _codex_proxy_argv(None))


def test_codex_job_whose_key_neotoma_does_not_admit_is_refused(fly_env, monkeypatch):
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    _session(fly_env).answer = {"aauth": {"admitted": False, "admission_reason": "no_match"}}
    with pytest.raises(fly_runner.FlyIneligible,
                       match=r"role 'lanius''s AAuth key is not admitted by Neotoma \(no_match\)"):
        _codex_neotoma_job(neotoma_tool_grant={"mcpsrv_neotoma": None})


def test_key_only_job_on_a_provider_without_the_proxy_is_ineligible(fly_env, monkeypatch):
    monkeypatch.setattr(fly_runner, "FLY_NEOTOMA_PROXY_PROVIDERS", frozenset())
    with pytest.raises(fly_runner.FlyIneligible,
                       match="the Fly runner cannot yet give a claude job its Neotoma tools"):
        _job(neotoma_tools_granted=True)
    assert _session(fly_env).requests == []  # refused before asking Neotoma


def test_codex_server_id_matches_skill_runner():
    import skill_runner

    assert fly_runner.CODEX_NEOTOMA_SERVER == skill_runner.CODEX_NEOTOMA_SERVER_ID


def test_unreachable_neotoma_makes_a_key_only_job_ineligible(fly_env):
    _session(fly_env).fail = True
    with pytest.raises(fly_runner.FlyIneligible, match=r"\(Neotoma unreachable\)"):
        _job(neotoma_tools_granted=True)


def test_no_key_and_no_token_with_neotoma_tools_is_ineligible(fly_env, monkeypatch):
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    with pytest.raises(fly_runner.FlyIneligible):
        _job(neotoma_tools_granted=True)


def test_own_token_on_a_provider_other_than_claude_is_never_shipped(fly_env, monkeypatch):
    # Codex gets no Neotoma tools, so its static token stays home; with no key
    # either, the runner would have no identity, and the job is refused.
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-0009")
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    kw = dict(provider="codex", role="lanius", cmd=["/x/codex", "exec", "-"], stdin=b"t",
              timeout=60, repository="owner/repo", github_requested=True,
              mcp_config_path=None)
    for granted in (False, True):
        with pytest.raises(fly_runner.FlyConfigInvalid, match="no AAuth key"):
            fly_runner.build_job(**kw, neotoma_tools_granted=granted)


def test_legacy_own_token_on_claude_with_tools_builds_without_asking(fly_env, monkeypatch):
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-0009")
    job = _job(neotoma_tools_granted=True)
    assert job.neotoma_token_name == "LANIUS_NEOTOMA_TOKEN" and job.neotoma_mcp == ""
    assert _session(fly_env).requests == []


def test_admission_is_cached_per_role_key(fly_env):
    _job(neotoma_tools_granted=True)
    _job(neotoma_tools_granted=True)
    assert len(_session(fly_env).requests) == 1


def test_admission_cache_ttls_and_unreachable_is_not_cached(fly_env):
    session = _session(fly_env)
    clock = Clock()
    jwk = _valid_role_jwk()
    base = "https://neotoma.example.test"

    def ask():
        return fly_runner.role_admission("lanius", jwk, base, client=session.client(),
                                         clock=clock)  # fmt: skip

    session.fail = True
    assert ask() == (False, "Neotoma unreachable")
    session.fail = False
    session.answer = {"aauth": {"admitted": False, "admission_reason": "no_match"}}
    assert ask() == (False, "no_match")
    assert len(session.requests) == 2  # the network failure was not cached
    session.answer = {"aauth": {"admitted": True}}
    clock.now += 59
    assert ask() == (False, "no_match")  # still the cached refusal
    clock.now += 2
    assert ask() == (True, "")  # re-checked after 60 s
    assert len(session.requests) == 3
    session.answer = {"aauth": {"admitted": False, "admission_reason": "no_match"}}
    clock.now += 599
    assert ask() == (True, "")
    clock.now += 2
    assert ask() == (False, "no_match")  # an admission lasts 600 s
    assert len(session.requests) == 4


def test_a_neotoma_outage_answer_is_not_cached(fly_env):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, text="deploying")
        return httpx.Response(200, json={"aauth": {"admitted": True}})

    def ask():
        return fly_runner.role_admission(
            "lanius", _valid_role_jwk(), "https://n.example.test",
            client=httpx.Client(transport=httpx.MockTransport(handler)))

    assert ask() == (False, "Neotoma /session answered 503")
    assert ask() == (True, "")
    assert len(calls) == 2


def test_admission_reason_is_only_a_safe_label(fly_env):
    session = _session(fly_env)
    session.answer = {"aauth": {"admitted": False, "admission_reason": "bad\nheader: x"}}
    assert fly_runner.role_admission("lanius", _valid_role_jwk(), "https://n.example.test",
                                     client=session.client()) == (False, "unrecognized")


def _bare_claude_job(**kw):
    """A Claude job whose local --mcp-config write failed: no slot in the argv."""
    kw.setdefault("role_tools", NO_NETWORK_ROLE_TOOLS)
    return fly_runner.build_job(
        provider="claude", role="lanius", cmd=["/opt/homebrew/bin/claude", "--print"],
        stdin=b"the task", timeout=60, repository="owner/repo", github_requested=True,
        mcp_config_path=None, **kw)  # fmt: skip


def test_granted_claude_job_without_mcp_config_is_ineligible(fly_env):
    with pytest.raises(fly_runner.FlyIneligible,
                       match="its MCP config could not be provided"):
        _bare_claude_job(neotoma_tools_granted=True)
    # A path that the argv does not carry is no slot either.
    with pytest.raises(fly_runner.FlyIneligible,
                       match="its MCP config could not be provided"):
        fly_runner.build_job(
            provider="claude", role="lanius", cmd=["/opt/homebrew/bin/claude", "--print"],
            stdin=b"t", timeout=60, repository="owner/repo", github_requested=True,
            mcp_config_path="/tmp/apis_mcp_x.json", neotoma_tools_granted=True,
            role_tools=NO_NETWORK_ROLE_TOOLS)
    assert _session(fly_env).requests == []  # refused before asking Neotoma


def test_legacy_own_token_claude_job_without_mcp_config_is_ineligible(fly_env, monkeypatch):
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-0009")
    with pytest.raises(fly_runner.FlyIneligible,
                       match="its MCP config could not be provided"):
        _bare_claude_job(neotoma_tools_granted=True)


def test_mcp_config_path_outside_its_flag_is_no_slot(fly_env):
    # The path sits in the argv, but not as the --mcp-config value: run_job.py
    # would supply no config there, so the job would be proxy-marked and toolless.
    for cmd in (
        ["/opt/homebrew/bin/claude", "--print", "/tmp/apis_mcp_x.json"],
        ["/opt/homebrew/bin/claude", "--mcp-config", "/tmp/other.json",
         "--add-dir", "/tmp/apis_mcp_x.json"],
        ["/opt/homebrew/bin/claude", "/tmp/apis_mcp_x.json", "--mcp-config"],
    ):
        with pytest.raises(fly_runner.FlyIneligible,
                           match="its MCP config could not be provided"):
            fly_runner.build_job(
                provider="claude", role="lanius", cmd=cmd, stdin=b"t", timeout=60,
                repository="owner/repo", github_requested=True,
                mcp_config_path="/tmp/apis_mcp_x.json", neotoma_tools_granted=True,
                role_tools=NO_NETWORK_ROLE_TOOLS)
    assert _session(fly_env).requests == []


def test_mcp_config_flag_with_its_path_is_a_slot(fly_env):
    job = fly_runner.build_job(
        provider="claude", role="lanius",
        cmd=["/opt/homebrew/bin/claude", "--model", "/tmp/apis_mcp_x.json",
             "--mcp-config", "/tmp/apis_mcp_x.json", "--print"],
        stdin=b"t", timeout=60, repository="owner/repo", github_requested=True,
        mcp_config_path="/tmp/apis_mcp_x.json", neotoma_tools_granted=True,
        role_tools=NO_NETWORK_ROLE_TOOLS)
    assert job.neotoma_mcp == "proxy"
    i = job.argv.index("--mcp-config")
    assert job.argv[i + 1] == fly_runner.MCP_CONFIG_PLACEHOLDER
    # Only the flag's value is rewritten; the same path elsewhere is left alone.
    assert job.argv.count(fly_runner.MCP_CONFIG_PLACEHOLDER) == 1
    assert job.argv[job.argv.index("--model") + 1] == "/tmp/apis_mcp_x.json"


@pytest.mark.parametrize("kw", [
    {},  # no Neotoma tools granted
    {"neotoma_tools_granted": True, "owns_pending_gate": True, "github_read_only": True},
], ids=["not-granted", "seated"])
def test_no_mcp_slot_is_fine_without_granted_tools_or_when_seated(fly_env, kw):
    assert _bare_claude_job(**kw).neotoma_mcp == ""


def test_admission_is_not_shared_across_neotoma_instances(fly_env):
    session = _session(fly_env)
    jwk = _valid_role_jwk()
    session.answer = {"aauth": {"admitted": True}}
    assert fly_runner.role_admission("lanius", jwk, "https://a.example.test",
                                     client=session.client()) == (True, "")
    session.answer = {"aauth": {"admitted": False, "admission_reason": "no_match"}}
    assert fly_runner.role_admission("lanius", jwk, "https://b.example.test",
                                     client=session.client()) == (False, "no_match")
    assert [r.url.host for r in session.requests] == ["a.example.test", "b.example.test"]
    # Each instance's own answer stays cached for it.
    assert fly_runner.role_admission("lanius", jwk, "https://a.example.test/",
                                     client=session.client()) == (True, "")
    assert len(session.requests) == 2


def test_a_429_is_not_cached_and_is_retried(fly_env):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, text="slow down")
        return httpx.Response(200, json={"aauth": {"admitted": True}})

    def ask():
        return fly_runner.role_admission(
            "lanius", _valid_role_jwk(), "https://n.example.test",
            client=httpx.Client(transport=httpx.MockTransport(handler)))

    assert ask() == (False, "Neotoma /session answered 429")
    assert ask() == (True, "")
    assert len(calls) == 2


@pytest.mark.parametrize("response", [
    httpx.Response(200, text="not json"),
    httpx.Response(200, json=["a", "list"]),
    httpx.Response(200, json={"aauth": "yes"}),
    httpx.Response(200, json={"aauth": {"admitted": "true"}}),
], ids=["not-json", "list", "aauth-not-object", "admitted-not-bool"])
def test_a_malformed_200_is_refused(fly_env, response):
    def handler(request):
        return response

    admitted, reason = fly_runner.role_admission(
        "lanius", _valid_role_jwk(), "https://n.example.test",
        client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert admitted is False
    assert reason == "Neotoma /session returned no readable admission decision"


@pytest.mark.parametrize("kw", [
    {},  # no Neotoma tools granted
    {"neotoma_tools_granted": True, "owns_pending_gate": True, "github_read_only": True},
], ids=["not-granted", "seated"])
def test_no_proxy_without_granted_tools_or_an_mcp_slot(fly_env, kw):
    job = _job(**kw)
    assert job.neotoma_mcp == ""
    spec = json.loads(base64.b64decode(next(
        f["raw_value"] for f in fly_runner.job_files(job, fly_runner.FlyConfig.from_env())
        if f["guest_path"].endswith("/job.json"))))
    assert "neotoma_mcp" not in spec


def test_mcp_and_shared_token_never_ship_when_role_has_only_a_key(fly_env):
    job = _job()
    assert "LANIUS_NEOTOMA_TOKEN" in job.probe_env_names
    assert SHARED_BEARER not in json.dumps(job.secrets)
    assert "NEOTOMA_BEARER_TOKEN" not in job.secrets


@pytest.mark.parametrize("outcome", ["success", "failure", "no_record", "timeout"])
def test_the_job_token_is_revoked_on_every_exit_path(fly_env, outcome):
    fake = FakeFly()
    clock = Clock()
    record = {
        "success": {"exit_code": 0, "stdout": "ok"},
        "failure": {"exit_code": 1, "stdout": "", "stderr_tail": "boom"},
        "no_record": None,
        "timeout": None,
    }[outcome]
    if outcome == "timeout":
        fake.wait_status = 408
    executor, _, revoked = make_executor(fake, record=record, clock=clock)
    job = _job()

    real_wait = executor.client.wait

    async def advancing_wait(machine_id, **k):
        if k.get("instance_id") is None and k.get("timeout_s") == 30:
            return await real_wait(machine_id, **k)  # the stop confirmation
        clock.now += 120
        return "timeout"

    if outcome == "timeout":
        executor.client.wait = advancing_wait

    async def go():
        return await executor.run(job)

    if outcome == "timeout":
        with pytest.raises(asyncio.TimeoutError):
            asyncio.run(go())
        assert fake.calls("POST", "/stop")
        assert fake.calls("DELETE")
    else:
        rc, out, err = asyncio.run(go())
        if outcome == "success":
            assert rc == 0
        elif outcome == "failure":
            assert rc == 1 and err == b"boom"
        else:
            assert rc == 1 and b"no result recorded" in err
    assert revoked == [MINTED]
    assert executor.ledger.snapshot()["in_flight"] == {}


@pytest.mark.parametrize("mode", ["refused", "connect"])
def test_launch_that_provably_never_ran_is_a_plain_launch_failure(fly_env, mode):
    fake = FakeFly()
    fake.create_mode = mode
    executor, _, revoked = make_executor(fake, record=None)
    with pytest.raises(fly_runner.FlyLaunchError):
        asyncio.run(executor.run(_job()))
    assert fake.machines == {}
    assert revoked == [MINTED]
    assert executor.ledger.snapshot()["in_flight"] == {}
    assert executor.ledger.snapshot()["spend_usd"] == 0.0  # nothing ran, nothing charged


def test_mint_failure_refuses_fly_and_creates_nothing(fly_env):
    fake = FakeFly()

    def _fail(repo, prefix):
        raise fly_runner.FlyIneligible("GitHub App not configured")

    executor, _, revoked = make_executor(fake, mint=_fail)
    with pytest.raises(fly_runner.FlyIneligible, match="GitHub App"):
        asyncio.run(executor.run(_job()))
    assert fake.requests == []
    assert revoked == []


def test_mint_never_falls_back_to_a_pat(fly_env, monkeypatch):
    from lib import github_app_token as gat

    monkeypatch.setattr(gat, "app_configured", lambda prefix: False)
    with pytest.raises(fly_runner.FlyIneligible, match="never falls back to a PAT"):
        fly_runner.mint_job_github_token("owner/repo", "ATELES_REVIEWER_APP")


def test_mint_is_fresh_scoped_and_uncached(fly_env, monkeypatch):
    from lib import github_app_token as gat

    calls = []
    monkeypatch.setattr(gat, "app_configured", lambda prefix: True)
    monkeypatch.setattr(gat, "mint_app_jwt", lambda prefix: "app-jwt")
    monkeypatch.setattr(gat, "_resolve_installation_id", lambda prefix, repo, f: "42")

    def fake_request(method, path, bearer, body=None):
        calls.append((method, path, bearer, body))
        return {"token": f"tok{len(calls)}", "expires_at": "2030-01-01T00:00:00Z",
                "permissions": {"contents": "read", "pull_requests": "read",
                                "checks": "read", "statuses": "read", "metadata": "read"},
                "repository_selection": "selected",
                "repositories": [{"full_name": "owner/repo", "name": "repo"}]}

    monkeypatch.setattr(fly_runner, "_github_request", fake_request)
    clock = lambda: 1_893_456_000.0 - 3000  # noqa: E731 -- just before the stand-in's expiry
    a = fly_runner.mint_job_github_token("owner/repo", "P", clock=clock)
    b = fly_runner.mint_job_github_token("owner/repo", "P", clock=clock)
    assert a != b  # one token per job, never a shared cached one
    assert calls[0][:3] == ("POST", "/app/installations/42/access_tokens", "app-jwt")
    assert calls[0][3] == {"repositories": ["repo"],
                           "permissions": {"contents": "read", "pull_requests": "read",
                                           "checks": "read", "statuses": "read"}}
    fly_runner.revoke_job_github_token(a)
    assert calls[-1][:3] == ("DELETE", "/installation/token", a)


# ── Eligibility ──────────────────────────────────────────────────────────────


def test_role_without_its_own_identity_is_not_eligible(fly_env, monkeypatch):
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    with pytest.raises(fly_runner.FlyIneligible, match="shared daemon bearer never leaves"):
        _job()


def test_role_token_equal_to_shared_bearer_uses_valid_key_only(fly_env, monkeypatch,
                                                                 caplog):  # fmt: skip
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", SHARED_BEARER)
    caplog.set_level(logging.DEBUG)
    job = _job()
    assert job.neotoma_jwk_name == fly_runner.AAUTH_JWK_JOB_NAME
    assert job.neotoma_token_name == ""
    assert set(job.secrets) == {fly_runner.AAUTH_JWK_JOB_NAME}
    assert "LANIUS_NEOTOMA_TOKEN" in job.probe_env_names
    assert "LANIUS_NEOTOMA_TOKEN" not in job.child_credential_names
    assert SHARED_BEARER not in json.dumps(job.secrets)
    assert SHARED_BEARER not in json.dumps(job.argv)
    files = fly_runner.job_files(job, fly_runner.FlyConfig.from_env())
    file_text = "\n".join(base64.b64decode(f["raw_value"]).decode() for f in files)
    assert SHARED_BEARER not in file_text
    assert '"LANIUS_NEOTOMA_TOKEN"' in file_text
    assert SHARED_BEARER not in caplog.text


def test_role_token_equal_to_shared_bearer_without_key_is_refused(fly_env, monkeypatch):
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", SHARED_BEARER)
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    with pytest.raises(fly_runner.FlyIneligible,
                       match="equals the shared daemon bearer and no valid AAuth key") as exc:  # fmt: skip
        _job()
    assert SHARED_BEARER not in str(exc.value)


@pytest.mark.parametrize("key_text", [
    '{"sub": "wrong@ateles-swarm", "d": "private-scalar"}',
    '{"sub": "lanius@ateles-swarm", "d": ""}',
    '{invalid-json',
])
def test_role_token_equal_to_shared_bearer_with_invalid_key_is_refused(
        fly_env, monkeypatch, key_text):
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", SHARED_BEARER)
    (fly_env / "keys" / "lanius.jwk.json").write_text(key_text)
    with pytest.raises(fly_runner.FlyIneligible) as exc:
        _job()
    assert "equals the shared daemon bearer and no valid AAuth key" in str(exc.value)
    assert SHARED_BEARER not in str(exc.value)


@pytest.mark.parametrize("shared_token", [False, True])
def test_role_key_without_cryptography_is_ineligible(fly_env, monkeypatch, shared_token):
    if shared_token:
        monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", SHARED_BEARER)
    else:
        monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-0009")
    original_import = __import__

    def missing_cryptography(name, *args, **kwargs):
        if name == "cryptography.hazmat.primitives.asymmetric":
            raise ImportError("cryptography unavailable")
        return original_import(name, *args, **kwargs)

    with patch("builtins.__import__", side_effect=missing_cryptography):
        with pytest.raises(fly_runner.FlyIneligible, match="cannot verify the role key") as exc:
            _job()
    assert SHARED_BEARER not in str(exc.value)


@pytest.mark.parametrize("key_value", [[], "x", 123, None])
@pytest.mark.parametrize("shared_token", [False, True])
def test_non_object_role_key_is_ineligible(fly_env, monkeypatch, key_value, shared_token):
    if shared_token:
        monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", SHARED_BEARER)
    (fly_env / "keys" / "lanius.jwk.json").write_text(json.dumps(key_value))
    message = "equals the shared daemon bearer and no valid AAuth key" if shared_token \
        else "AAuth key file for 'lanius' is unreadable"  # fmt: skip
    with pytest.raises(fly_runner.FlyIneligible, match=message):
        _job()


@pytest.mark.parametrize("invalid", [
    "wrong_kty", "wrong_crv", "missing_x", "missing_y", "missing_d",
    "mismatched_d", "wrong_sub",
])
def test_invalid_role_key_shape_is_ineligible(fly_env, invalid):
    jwk = _valid_role_jwk()
    if invalid.startswith("missing_"):
        jwk.pop(invalid.removeprefix("missing_"))
    elif invalid == "mismatched_d":
        pytest.importorskip("cryptography")
        jwk["d"] = base64.urlsafe_b64encode((2).to_bytes(32, "big")).rstrip(b"=").decode()
    elif invalid == "wrong_sub":
        jwk["sub"] = "another@ateles-swarm"
    else:
        jwk[invalid.removeprefix("wrong_")] = "wrong"
    (fly_env / "keys" / "lanius.jwk.json").write_text(json.dumps(jwk))
    with pytest.raises(fly_runner.FlyIneligible, match="not that role's private key"):
        _job()


def test_generated_p256_role_key_is_accepted(fly_env):
    ec = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ec")
    private = ec.generate_private_key(ec.SECP256R1())
    numbers = private.private_numbers()

    def encoded(value):
        return base64.urlsafe_b64encode(value.to_bytes(32, "big")).rstrip(b"=").decode()

    jwk = {
        "kty": "EC", "crv": "P-256", "sub": "lanius@ateles-swarm",
        "x": encoded(numbers.public_numbers.x),
        "y": encoded(numbers.public_numbers.y),
        "d": encoded(numbers.private_value),
    }
    (fly_env / "keys" / "lanius.jwk.json").write_text(json.dumps(jwk))
    assert _job().neotoma_jwk_name == fly_runner.AAUTH_JWK_JOB_NAME


def test_own_token_is_shipped_by_name(fly_env, monkeypatch):
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-0009")
    job = _job()
    assert job.neotoma_token_name == "LANIUS_NEOTOMA_TOKEN"
    assert job.secrets["LANIUS_NEOTOMA_TOKEN"] == "lanius-own-token-0009"
    assert "LANIUS_NEOTOMA_TOKEN" not in job.probe_env_names
    assert fly_runner.AAUTH_JWK_JOB_NAME in job.secrets
    assert "LANIUS_NEOTOMA_TOKEN" not in job.child_credential_names


@pytest.mark.parametrize("kw,match", [
    ({"cwd": "/tmp/wt"}, "working directory"),
    ({"local_review": True}, "local_review"),
    ({"owns_pending_gate": True}, "gate-owning"),
    ({"command_wrapper": ["/usr/bin/sandbox-exec", "-f", "/p"]}, "command_wrapper"),
])  # fmt: skip
def test_unsupported_shapes_stay_local(fly_env, kw, match):
    with pytest.raises(fly_runner.FlyIneligible, match=match):
        _job(**kw)


def test_unconfigured_fly_is_ineligible(fly_env, monkeypatch):
    monkeypatch.delenv("APIS_FLY_API_TOKEN")
    with pytest.raises(fly_runner.FlyIneligible, match="APIS_FLY_API_TOKEN"):
        _job()


def test_claude_without_its_login_machine_is_ineligible(fly_env, monkeypatch, claude_login):
    monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
    with pytest.raises(fly_runner.FlyIneligible, match="APIS_FLY_CLAUDE_MACHINE_ID"):
        _job()


# ── Caps ─────────────────────────────────────────────────────────────────────


def test_budget_refusal_carries_cooled_until_next_month(fly_env):
    executor, _, revoked = make_executor(FakeFly(), **EXHAUSTING)
    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(executor.run(_job()))
    assert "budget" in str(exc.value)
    assert exc.value.cooled_until
    assert revoked == [MINTED]


def test_budget_counts_storage_and_one_max_run(fly_env, tmp_path):
    config = fly_runner.FlyConfig.from_env()
    config.login_machines = {"codex": "mc", "cursor": "mu"}
    ledger = fly_runner.FlyLedger(tmp_path / "l.json")
    storage = config.monthly_storage_usd()
    assert storage == pytest.approx(2 * 3 * 0.15)
    max_run = 1920
    worst = max_run * config.rate_per_second_usd
    config.budget_usd = storage + worst - 0.001
    with pytest.raises(fly_runner.FlyRefusal):
        ledger.reserve(config, run_id="r", owner="t", max_run_seconds=max_run)
    config.budget_usd = storage + worst + 0.001
    ledger.reserve(config, run_id="r", owner="t", max_run_seconds=max_run)


def test_daily_and_concurrency_caps(fly_env, tmp_path):
    config = fly_runner.FlyConfig.from_env()
    config.max_per_day = 2
    config.max_concurrent = 10
    ledger = fly_runner.FlyLedger(tmp_path / "l.json")
    ledger.reserve(config, run_id="a", owner="t", max_run_seconds=60, now=1_800_000_000)
    ledger.reserve(config, run_id="b", owner="t", max_run_seconds=60, now=1_800_000_000)
    with pytest.raises(fly_runner.FlyRefusal, match="daily"):
        ledger.reserve(config, run_id="c", owner="t", max_run_seconds=60, now=1_800_000_000)
    # Next UTC day resets the count.
    config.max_concurrent = 2
    with pytest.raises(fly_runner.FlyRefusal, match="concurrency"):
        ledger.reserve(config, run_id="d", owner="t", max_run_seconds=60,
                       now=1_800_000_000 + 86400)  # fmt: skip


def test_an_unreadable_ledger_fails_closed(fly_env, tmp_path):
    config = fly_runner.FlyConfig.from_env()
    path = tmp_path / "l.json"
    path.write_text("{not json")
    with pytest.raises(fly_runner.FlyRefusal, match="unreadable"):
        fly_runner.FlyLedger(path).reserve(config, run_id="a", owner="t", max_run_seconds=60)


def test_saving_legacy_ledger_keeps_queue_waiters_absent(tmp_path):
    path = tmp_path / "l.json"
    ledger = fly_runner.FlyLedger(path, owner=fly_runner.this_process_owner("current"))
    data = ledger._load()
    assert "queue_waiters" not in data
    ledger._save(data)
    assert "queue_waiters" not in json.loads(path.read_text())


def test_spend_accrues_from_machine_seconds(fly_env, tmp_path):
    config = fly_runner.FlyConfig.from_env()
    ledger = fly_runner.FlyLedger(tmp_path / "l.json", clock=lambda: 1000.0)
    ledger.reserve(config, run_id="a", owner="t", max_run_seconds=7200, now=1000.0)
    ledger.set_machine("a", "m1")
    ledger.settle("a", config=config, now=1000.0 + 3600)
    assert ledger.snapshot(4600.0)["spend_usd"] == pytest.approx(13.90 / 720)


# ── Reaper ───────────────────────────────────────────────────────────────────


def test_reaper_destroys_strays_but_not_login_or_in_flight(fly_env):
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock, login_machines={"codex": "m-login"})
    executor.ledger.reserve(executor.config, run_id="live", owner=executor.instance_id,
                            max_run_seconds=600, now=clock.now)  # fmt: skip
    executor.ledger.set_machine("live", "m-live")
    executor.ledger.reserve(executor.config, run_id="pending-run", owner=executor.instance_id,
                            max_run_seconds=600, now=clock.now)  # fmt: skip
    iso = "2027-01-15T08:00:00Z"
    for machine in (
        {"id": "m-stray", "state": "started", "created_at": iso},
        {"id": "m-login", "state": "stopped", "created_at": iso, "login": True},
        {"id": "m-live", "state": "started", "created_at": iso},
        {"id": "m-unbound", "state": "started", "created_at": iso,
         "config": {"metadata": {"ateles_run_id": "pending-run"}}},
    ):  # fmt: skip
        fake.machines[machine["id"]] = machine
    clock.now = fly_runner._parse_ts(iso) + 10
    reaped = asyncio.run(executor.reap())
    assert reaped == ["untracked-m-stray"]
    deleted = [r.url.path.rsplit("/", 1)[1] for r in fake.calls("DELETE")]
    assert deleted == ["m-stray"]
    assert set(fake.machines) == {"m-login", "m-live", "m-unbound"}


def _labelled(mid: str, value) -> dict:
    """A stopped login machine just created, its id not yet configured."""
    return {"id": mid, "state": "stopped", "created_at": "2027-01-15T07:00:00Z",
            "config": {"metadata": {fly_runner.LOGIN_PROVIDER_LABEL: value}}}  # fmt: skip


@pytest.mark.parametrize("value", ["claude", "codex", "cursor", "no-such-provider", 7, None])
def test_reaper_leaves_a_labelled_unconfigured_login_machine_alone(fly_env, value, caplog):
    """A login machine between creation and configuration: neither settled,
    destroyed, nor recorded, whatever its label's value (an unknown or
    non-string one fails closed); an unlabelled stray is still settled."""
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock, login_machines={"codex": "m-login"})
    fake.machines["m-new"] = _labelled("m-new", value)
    fake.machines["m-login"] = {"id": "m-login", "state": "stopped", "login": True,
                                "created_at": "2027-01-15T07:00:00Z"}  # fmt: skip
    fake.machines["m-stray"] = {"id": "m-stray", "state": "stopped",
                                "created_at": "2027-01-15T07:00:00Z"}  # fmt: skip
    clock.now = fly_runner._parse_ts("2027-01-15T08:00:00Z")
    with caplog.at_level(logging.INFO, logger=fly_runner.log.name):
        reaped = asyncio.run(executor.reap())
    assert reaped == ["untracked-m-stray"]
    assert "m-new" in fake.machines and "m-login" in fake.machines
    assert "m-stray" not in fake.machines
    touched = {r.url.path for r in fake.requests if r.method != "GET"}
    assert not any("m-new" in path for path in touched)
    snap = executor.ledger.snapshot(clock.now)
    assert snap["in_flight"] == {}
    assert "untracked-m-new" not in executor.ledger.path.read_text()
    shown = value if value in fly_runner.LOGIN_PROVIDERS else "unrecognized"
    lines = [r.getMessage() for r in caplog.records if "m-new" in r.getMessage()]
    assert lines == [f"[fly] login machine not configured yet; left alone: m-new ({shown})"]
    assert all(r.levelno == logging.INFO for r in caplog.records if "m-new" in r.getMessage())


def test_labelled_unconfigured_machine_is_not_charged(fly_env):
    """No spend accrues for it across passes, so it never counts toward a cap."""
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock, max_concurrent=1)
    fake.machines["m-new"] = _labelled("m-new", "claude")
    clock.now = fly_runner._parse_ts("2027-01-15T08:00:00Z")
    assert asyncio.run(executor.reap()) == []
    assert asyncio.run(executor.reap()) == []
    snap = executor.ledger.snapshot(clock.now)
    assert snap["spend_usd"] == 0 and snap["in_flight"] == {}
    executor.ledger.reserve(executor.config, run_id="next", owner="t", max_run_seconds=60,
                            now=clock.now)  # fmt: skip


def test_a_labelled_unconfigured_machine_never_receives_a_launch(fly_env, claude_login):
    fake = _claude_fake()
    fake.machines["m-new"] = _labelled("m-new", "claude")
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "CLAUDE OK"})
    rc, out, _ = asyncio.run(executor.run(_job()))
    assert rc == 0 and b"CLAUDE OK" in out
    assert not any("m-new" in r.url.path for r in fake.requests if r.method != "GET")
    assert fake.machines["m-new"]["config"] == _labelled("m-new", "claude")["config"]
    assert len(fake.calls("POST", "/machines/m-claude/start")) == 1


def _untracked_entry(executor, clock, mid: str) -> str:
    """A reservation the reaper recorded for *mid* on an earlier pass."""
    cap = executor.config.longest_default_run_seconds() + fly_runner.APIS_DEADLINE_GRACE_SECONDS
    return executor.ledger.record_untracked(
        machine_id=mid, run_id="", owner=executor.instance_id, config=executor.config,
        started_at=clock.now - cap, max_run_seconds=cap)  # fmt: skip


@pytest.mark.parametrize("value", ["claude", "no-such-provider"])
def test_an_existing_untracked_entry_never_destroys_a_labelled_machine(fly_env, value):
    """The label is re-read at the shared destroy point, whatever the ledger
    says: the entry is kept unconfirmed and the machine is not touched."""
    fake = FakeFly()
    clock = Clock(fly_runner._parse_ts("2027-01-15T08:00:00Z"))
    executor, _, _ = make_executor(fake, clock=clock)
    fake.machines["m-new"] = _labelled("m-new", value)
    key = _untracked_entry(executor, clock, "m-new")
    clock.now += 10
    assert key not in asyncio.run(executor.reap())
    assert "m-new" in fake.machines
    assert not any("m-new" in r.url.path for r in fake.requests if r.method != "GET")
    assert key in executor.ledger.snapshot(clock.now)["in_flight"]


def test_an_existing_untracked_entry_still_reaps_an_unlabelled_machine(fly_env):
    fake = FakeFly()
    clock = Clock(fly_runner._parse_ts("2027-01-15T08:00:00Z"))
    executor, _, _ = make_executor(fake, clock=clock)
    fake.machines["m-stray"] = {"id": "m-stray", "state": "started",
                                "created_at": "2027-01-15T07:00:00Z"}  # fmt: skip
    key = _untracked_entry(executor, clock, "m-stray")
    clock.now += 10
    assert key in asyncio.run(executor.reap())
    assert "m-stray" not in fake.machines


def test_terminate_refuses_when_the_label_read_fails(fly_env):
    """No current read, no destroy (fail closed)."""
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    fake.machines["m-stray"] = {"id": "m-stray", "state": "started"}

    async def unreadable(machine_id):
        raise fly_runner.FlyApiError(500, "read failed")

    executor.client.get = unreadable
    assert asyncio.run(executor._terminate("m-stray", login=False)) is False
    assert "m-stray" in fake.machines
    assert not fake.calls("DELETE") and not fake.calls("POST")


@pytest.mark.parametrize("path", ["terminate", "terminate_launched", "settle_steps",
                                  "terminate_by_run_id"])
def test_every_destroy_path_refuses_a_labelled_machine(fly_env, path):
    """Each caller of the shared destroy point: a machine whose CURRENT
    metadata carries the login label is never stopped or deleted."""
    fake = FakeFly()
    clock = Clock(fly_runner._parse_ts("2027-01-15T08:00:00Z"))
    executor, _, _ = make_executor(fake, clock=clock)
    machine = _labelled("m-x", "codex")
    machine["state"] = "started"
    machine["config"]["metadata"]["ateles_run_id"] = "r1"
    fake.machines["m-x"] = machine
    if path == "terminate":
        asyncio.run(executor._terminate("m-x", login=False))
    elif path == "terminate_launched":
        executor._launched["r1"] = {"machine_id": "m-x", "login": False, "nonce": ""}
        asyncio.run(executor._terminate_launched("r1"))
    else:
        executor.ledger.reserve(executor.config, run_id="r1", owner=executor.instance_id,
                                max_run_seconds=600, now=clock.now)  # fmt: skip
        if path == "settle_steps":
            executor.ledger.set_machine("r1", "m-x")
        asyncio.run(executor._settle_steps("r1"))  # no machine id: found by run id
    assert "m-x" in fake.machines and fake.machines["m-x"]["state"] == "started"
    assert not fake.calls("DELETE")
    assert not any("m-x" in r.url.path for r in fake.requests if r.method == "POST")
    if path in ("terminate_launched", "settle_steps"):
        assert "r1" in executor._launched or executor.ledger.entry("r1") is not None
    if path in ("settle_steps", "terminate_by_run_id"):
        # Skipping a protected machine is not termination: the reservation stays.
        entry = executor.ledger.entry("r1")
        assert entry is not None and entry["unconfirmed"] is True


def _run_machine(mid: str, *, labelled: bool) -> dict:
    """A started machine carrying run r1, with or without the login label."""
    machine = _labelled(mid, "codex") if labelled else {
        "id": mid, "created_at": "2027-01-15T07:00:00Z", "config": {"metadata": {}}}
    machine["state"] = "started"
    machine["config"]["metadata"]["ateles_run_id"] = "r1"
    return machine


@pytest.mark.parametrize("case", ["labelled", "configured", "unlabelled", "mixed",
                                  "list_fails", "relist_fails", "none"])
def test_settle_by_run_id_settles_only_when_every_machine_is_gone(fly_env, monkeypatch,
                                                                    case, caplog):
    """A reservation with no machine id is settled only when a fresh valid
    listing shows no machine of its run. A protected (labelled or configured
    login) machine still carrying the run keeps it unconfirmed, as does an
    unreadable listing; skipping a protected machine is never 'gone'."""
    if case == "configured":
        monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-login")
    fake = FakeFly()
    clock = Clock(fly_runner._parse_ts("2027-01-15T08:00:00Z"))
    executor, _, _ = make_executor(fake, clock=clock)
    if case in ("labelled", "mixed"):
        fake.machines["m-x"] = _run_machine("m-x", labelled=True)
    if case == "configured":
        login = _run_machine("m-login", labelled=False)
        fake.machines["m-login"] = login
    if case in ("unlabelled", "mixed", "list_fails", "relist_fails"):
        fake.machines["m-y"] = _run_machine("m-y", labelled=False)
    executor.ledger.reserve(executor.config, run_id="r1", owner=executor.instance_id,
                            max_run_seconds=600, now=clock.now)  # fmt: skip
    real_list, calls = executor.client.list, []

    async def listing():
        calls.append(1)
        if case == "list_fails" or (case == "relist_fails" and len(calls) > 1):
            raise fly_runner.FlyApiError(500, "list failed")
        return await real_list()

    executor.client.list = listing
    with caplog.at_level(logging.ERROR):
        confirmed = asyncio.run(executor._settle_steps("r1"))
    entry = executor.ledger.entry("r1")
    if case in ("unlabelled", "none"):
        assert confirmed is True and entry is None
        assert "m-y" not in fake.machines
        return
    assert confirmed is False
    assert entry is not None and entry["unconfirmed"] is True
    if case in ("labelled", "mixed"):
        assert fake.machines["m-x"]["state"] == "started"
        assert "m-x" in caplog.text and "protected" in caplog.text
    if case == "configured":
        assert fake.machines["m-login"]["state"] == "started"
        assert "m-login" in caplog.text and "protected" in caplog.text
    if case == "mixed":
        assert "m-y" not in fake.machines  # the unprotected one is still destroyed
    if case == "list_fails":
        assert "m-y" in fake.machines and not fake.calls("DELETE")
    assert not any(r.method == "DELETE" and r.url.path.endswith(("m-x", "m-login"))
                   for r in fake.requests)  # fmt: skip


# ── Login machines (Codex, Cursor) ────────────────────────────────────────────


def test_deploy_drain_keeps_login_waiters_queued_until_cleared(fly_env, claude_login):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    jobs = [_job(), _job()]
    jobs[1].role = sorted(fly_runner.LENS_REVIEW_ROLES)[0]
    notes = []
    for job in jobs:
        job.queue_note = lambda line, version: notes.append(line) or "v2"
    marker = executor.config.ledger_path.with_name(
        executor.config.ledger_path.name + ".deploy-drain.json")
    marker.write_text(json.dumps({"written_at": executor._clock(), "target": "new-head"}))

    async def go():
        tasks = [asyncio.create_task(executor.run(job)) for job in jobs]
        for _ in range(50):
            if len(executor.ledger.queue_snapshot("claude", executor._clock())[0]) == 2:
                break
            await asyncio.sleep(0.05)
        rows = executor.ledger.queue_snapshot("claude", executor._clock())[0]
        order = [row["run_id"] for row in rows]
        assert set(order) == {job.run_id for job in jobs}
        await asyncio.sleep(0.1)
        assert [row["run_id"] for row in executor.ledger.queue_snapshot(
            "claude", executor._clock())[0]] == order
        assert all(not task.done() for task in tasks)  # waiting, not refused
        assert not fake.calls("POST", "/start")
        assert any("waiting for a deploy to drain" in line for line in notes)
        marker.unlink()
        return await asyncio.wait_for(asyncio.gather(*tasks), 20)

    assert all(result[0] == 0 for result in asyncio.run(go()))


def test_expired_deploy_drain_does_not_hold_admission(fly_env, claude_login):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    marker = executor.config.ledger_path.with_name(
        executor.config.ledger_path.name + ".deploy-drain.json")
    marker.write_text(json.dumps({"written_at": executor._clock() - 5401,
                                  "target": "new-head"}))
    assert asyncio.run(executor.run(_job()))[0] == 0
    assert fake.calls("POST", "/start")


def test_clear_drain_can_take_admission_lock_while_launch_waits(
    fly_env, claude_login, monkeypatch,
):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    ledger = executor.config.ledger_path
    marker = fly_runner.deploy_drain.drain_path(ledger)
    first_free_login = fly_runner._first_free_login

    async def activate_drain_after_login_handoff(*args, **kwargs):
        login = await first_free_login(*args, **kwargs)
        marker.write_text(json.dumps({"written_at": executor._clock(),
                                      "target": "new-head"}))
        return login

    monkeypatch.setattr(fly_runner, "_first_free_login", activate_drain_after_login_handoff)
    waiting = asyncio.Event()
    resume = asyncio.Event()

    async def sleep_while_drain_active(_seconds):
        waiting.set()
        await resume.wait()

    executor._sleep = sleep_while_drain_active

    async def go():
        launch = asyncio.create_task(executor.run(_job()))
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            assert fly_runner.deploy_drain.read_drain(ledger, executor._clock()) == "active"
            assert not launch.done() and not fake.calls("POST", "/start")
            await asyncio.wait_for(
                asyncio.to_thread(fly_runner.deploy_drain.clear_drain, ledger), 2)
            assert fly_runner.deploy_drain.read_drain(ledger, executor._clock()) == "absent"
        finally:
            resume.set()
        return await asyncio.wait_for(launch, 10)

    assert asyncio.run(go())[0] == 0
    assert fake.calls("POST", "/start")


@pytest.mark.parametrize("contents", ["{broken", "[]", '{"written_at": true, "target": "x"}', "[" * 200000])
def test_unknown_deploy_drain_refuses_launch(fly_env, claude_login, contents):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    marker = executor.config.ledger_path.with_name(
        executor.config.ledger_path.name + ".deploy-drain.json")
    marker.write_text(contents)
    with pytest.raises(fly_runner.FlyRefusal, match="drain state unknown; nothing was run"):
        asyncio.run(executor.run(_job()))
    assert not fake.calls("POST", "/start")


def test_future_dated_deploy_drain_refuses_launch(fly_env, claude_login):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    marker = executor.config.ledger_path.with_name(
        executor.config.ledger_path.name + ".deploy-drain.json")
    marker.write_text(json.dumps({"written_at": executor._clock() + 1, "target": "new-head"}))
    with pytest.raises(fly_runner.FlyRefusal, match="drain state unknown; nothing was run"):
        asyncio.run(executor.run(_job()))
    assert not fake.calls("POST", "/start")


def test_unreadable_deploy_drain_refuses_launch(fly_env, claude_login, monkeypatch):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    marker = executor.config.ledger_path.with_name(
        executor.config.ledger_path.name + ".deploy-drain.json")
    marker.write_text("{}")
    original = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == marker:
            raise OSError("read failed")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(fly_runner.FlyRefusal, match="drain state unknown; nothing was run"):
        asyncio.run(executor.run(_job()))
    assert not fake.calls("POST", "/start")


def test_drain_arriving_after_queue_handoff_preserves_waiter(
    fly_env, claude_login, monkeypatch,
):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    job = _job()
    marker = executor.config.ledger_path.with_name(
        executor.config.ledger_path.name + ".deploy-drain.json")
    original = fly_runner._first_free_login
    handed_off = asyncio.Event()

    async def mark_after_handoff(*args, **kwargs):
        result = await original(*args, **kwargs)
        marker.write_text(json.dumps({"written_at": executor._clock(),
                                      "target": "new-head"}))
        handed_off.set()
        return result

    monkeypatch.setattr(fly_runner, "_first_free_login", mark_after_handoff)

    async def go():
        task = asyncio.create_task(executor.run(job))
        await asyncio.wait_for(handed_off.wait(), 5)
        await asyncio.sleep(0.1)
        rows = executor.ledger.queue_snapshot("claude", executor._clock())[0]
        assert [row["run_id"] for row in rows] == [job.run_id]
        assert not task.done() and not fake.calls("POST", "/start")
        marker.unlink()
        return await asyncio.wait_for(task, 10)

    assert asyncio.run(go())[0] == 0


def _advancing_sleep(clock):
    """A sleep that moves the test clock forward, so a deadline passes without waiting."""
    async def sleep(seconds):
        clock.now += max(float(seconds), 0.01)
        await asyncio.sleep(0)
    return sleep


def test_persistent_drain_before_login_admission_obeys_the_queue_wait_limit(fly_env, claude_login):
    fake = _claude_fake()
    clock = Clock()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"},
                                   clock=clock, queue_max_wait_seconds=1)
    executor._sleep = _advancing_sleep(clock)
    marker = executor.config.ledger_path.with_name(
        executor.config.ledger_path.name + ".deploy-drain.json")
    marker.write_text(json.dumps({"written_at": executor._clock(), "target": "new-head"}))
    job = _job()
    # refused inside the queue's own wait (the first admission loop), not left waiting
    with pytest.raises(fly_runner.FlyRefusal, match=r"busy for longer than 1s.*waiting for a deploy to drain"):
        asyncio.run(executor.run(job))
    assert not fake.calls("POST", "/start")
    assert executor.ledger.queue_snapshot("claude", executor._clock())[0] == []  # no leftover waiter


def test_persistent_drain_after_queue_handoff_obeys_the_queue_wait_limit(
    fly_env, claude_login, monkeypatch,
):
    fake = _claude_fake()
    clock = Clock()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"},
                                   clock=clock, queue_max_wait_seconds=1)
    executor._sleep = _advancing_sleep(clock)
    job = _job()
    marker = executor.config.ledger_path.with_name(
        executor.config.ledger_path.name + ".deploy-drain.json")
    original = fly_runner._first_free_login

    async def mark_after_handoff(*args, **kwargs):
        result = await original(*args, **kwargs)
        marker.write_text(json.dumps({"written_at": executor._clock(),
                                      "target": "new-head"}))  # and it is never cleared
        return result

    monkeypatch.setattr(fly_runner, "_first_free_login", mark_after_handoff)
    with pytest.raises(fly_runner.FlyRefusal, match="queue wait exceeded 1s while waiting for a deploy to drain"):
        asyncio.run(executor.run(job))
    assert not fake.calls("POST", "/start")
    assert executor.ledger.queue_snapshot("claude", executor._clock())[0] == []  # the temporary row is removed


def test_codex_login_machine_is_updated_started_and_scrubbed(fly_env, monkeypatch):
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    fake = FakeFly()
    fake.machines["m-codex"] = {
        "id": "m-codex", "state": "stopped", "login": True, "instance_id": "v1",
        "config": {"image": "old", "mounts": [{"volume": "vol_x", "path": "/data"}]},
    }  # fmt: skip
    executor, _, revoked = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    job = fly_runner.build_job(
        provider="codex", role="lanius", cmd=["/x/codex", "exec", "-"], stdin=b"t",
        timeout=60, repository="owner/repo", github_requested=True, mcp_config_path=None,
    )  # fmt: skip
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in job.secrets
    for name in ("OPENAI_API_KEY", "CODEX_API_KEY"):
        assert name not in job.secrets

    held = []

    async def read_and_check(run_id):
        held.append(fly_runner._login_lock("codex", executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines["codex"])[0], legacy=True).locked())
        return complete_record(run_id, stdout="done")

    executor._read_result = read_and_check
    assert asyncio.run(executor.run(job))[0] == 0
    assert held == [True]  # one job at a time while it ran
    assert not fake.calls("POST", "/machines")  # no new machine
    updates = [json.loads(r.content) for r in fake.requests
               if r.method == "POST" and r.url.path.endswith("/machines/m-codex")]  # fmt: skip
    assert len(updates) == 2
    first, scrub = updates
    assert first["config"]["mounts"] == [{"volume": "vol_x", "path": "/data"}]
    assert first["config"]["auto_destroy"] is False
    spec = json.loads(base64.b64decode(next(
        f["raw_value"] for f in first["config"]["files"] if f["guest_path"].endswith("job.json")
    )))  # fmt: skip
    assert spec["codex_home"] == "/data/codex"
    assert scrub["config"]["files"] == [] and scrub["config"]["env"] == {}
    assert fake.calls("POST", "/start")
    assert not [r for r in fake.calls("DELETE") if not r.url.path.endswith("/lease")]
    assert fake.lease_log == [("acquire", "m-codex"), ("release", "m-codex")]
    assert fake.leases == {}
    assert revoked == [MINTED]
    assert not fly_runner._login_lock("codex", executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines["codex"])[0], legacy=True).locked()


@pytest.fixture
def cursor_on(monkeypatch):
    """Cursor is off on Fly as committed; these tests cover how its jobs behave
    once it is turned on (test_fly_cloud_tool_selection.py covers the refusal)."""
    monkeypatch.setattr(fly_runner, "CURSOR_LOGIN_VOLUME_CONFIRMED_WITHOUT_MCP", True)


@pytest.mark.usefixtures("cursor_on")
def test_login_queue_wait_limit_returns_cooled_until(fly_env, monkeypatch):
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-cursor")
    executor, _, _ = make_executor(FakeFly(), queue_max_wait_seconds=1)
    job = fly_runner.build_job(
        provider="cursor", role="lanius", cmd=["/x/cursor-agent", "--print", "p"], stdin=b"",
        timeout=60, repository="owner/repo", github_requested=False, mcp_config_path=None,
    )  # fmt: skip

    async def go():
        await fly_runner._login_lock("cursor", executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines["cursor"])[0], legacy=True).acquire()
        await executor.run(job)

    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(go())
    assert exc.value.cooled_until


def test_queued_superseded_task_skips_and_releases_login_lock(
    fly_env, claude_login, monkeypatch,
):
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    job = _job()
    job.task_id = "ent_superseded"
    notes = []
    job.queue_note = lambda line, version: notes.append(line) or "v2"
    states = iter(("executing", "superseded"))
    job.queue_read = lambda: ({"status": next(states), "title": "old build"}, "v1")

    async def no_reap():
        return None

    monkeypatch.setattr(executor, "maybe_reap", no_reap)
    with pytest.raises(fly_runner.FlyQueuedSkip, match="superseded"):
        asyncio.run(executor._launch(job, fly_runner._TokenOwner(lambda _: None),
                                     fly_runner._LaunchState()))
    lock = fly_runner._login_lock(job.provider, executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines[job.provider])[0], legacy=True)
    assert not lock.locked()
    assert fake.requests == []
    assert sum("queued run skipped: task is superseded" in note for note in notes) == 1
    assert executor.ledger.queue_snapshot(job.provider, executor._clock())[0] == []


def test_queued_task_reassigned_before_entry_does_not_launch(
    fly_env, claude_login, monkeypatch,
):
    executor, _, _ = make_executor(FakeFly())
    job = _job()
    job.task_id = "ent_reassigned"
    job.queue_expected = {"title": "original build", "head_sha": "old-head"}
    job.queue_read = lambda: ({"status": "executing", "title": "new build",
                               "head_sha": "new-head"}, "v1")

    async def no_reap():
        return None

    monkeypatch.setattr(executor, "maybe_reap", no_reap)
    with pytest.raises(fly_runner.FlyQueuedSkip, match="different run"):
        asyncio.run(executor._launch(job, fly_runner._TokenOwner(lambda _: None),
                                     fly_runner._LaunchState()))
    assert not fly_runner._login_lock(job.provider, executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines[job.provider])[0], legacy=True).locked()


@pytest.mark.parametrize("entry,after", [("running", "approved"),
                                         ("executing", "running"),
                                         ("approved", "executing")])
def test_queued_task_moved_between_accepted_states_does_not_launch(
    fly_env, claude_login, monkeypatch, entry, after,
):
    # Both reads are states a launch accepts and no identity field changed,
    # but the task moved while queued: the stale run must not launch.
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    job = _job()
    job.task_id = "ent_moved"
    notes = []
    job.queue_note = lambda line, version: notes.append(line) or "v2"
    states = iter((entry, after))
    job.queue_read = lambda: ({"status": next(states), "title": "same build"}, "v1")

    async def no_reap():
        return None

    monkeypatch.setattr(executor, "maybe_reap", no_reap)
    with pytest.raises(fly_runner.FlyQueuedSkip, match="no longer in the state"):
        asyncio.run(executor._launch(job, fly_runner._TokenOwner(lambda _: None),
                                     fly_runner._LaunchState()))
    assert fake.requests == []
    assert not fly_runner._login_lock(job.provider, executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines[job.provider])[0], legacy=True).locked()
    assert sum("queued run skipped" in note for note in notes) == 1
    assert executor.ledger.queue_snapshot(job.provider, executor._clock())[0] == []


def test_queued_running_task_continues_after_read(fly_env, claude_login):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ran"})
    job = _job()
    job.task_id = "ent_running"
    reads = []

    def read():
        reads.append(1)
        return {"status": "executing", "title": "same build"}, "v1"

    job.queue_read = read
    rc, out, _ = asyncio.run(executor.run(job))
    assert rc == 0 and b"ran" in out
    assert len(fake.calls("POST", "/start")) == 1
    assert len(reads) == 2


@pytest.mark.parametrize("failing_read", [1, 2])
@pytest.mark.parametrize("failure", ["raises", "not_a_record"])
def test_queued_task_read_failure_runs_nothing(fly_env, claude_login, monkeypatch,
                                                failing_read, failure):
    # An unreadable task record means whether the task moved on is unknown:
    # nothing is launched and the login lock is not left held.
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    job = _job()
    job.task_id = "ent_unreadable"
    reads = []

    def read():
        reads.append(1)
        if len(reads) == failing_read:
            if failure == "raises":
                raise OSError("synthetic read failure")
            return None, None
        return {"status": "executing", "title": "same build"}, "v1"

    job.queue_read = read

    async def no_reap():
        return None

    monkeypatch.setattr(executor, "maybe_reap", no_reap)
    with pytest.raises(fly_runner.FlyRefusal, match="nothing was run"):
        asyncio.run(executor._launch(job, fly_runner._TokenOwner(lambda _: None),
                                     fly_runner._LaunchState()))
    assert len(reads) == failing_read
    assert fake.requests == []
    assert not fly_runner._login_lock(job.provider, executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines[job.provider])[0], legacy=True).locked()
    assert executor.ledger.queue_snapshot(job.provider, executor._clock())[0] == []


class _VersionedTask:
    """A task record with Neotoma's ``entity_version``: every committed write
    (by this run's queue note or by anyone else) moves the version on."""

    def __init__(self, **fields):
        self.fields = {"status": "executing", "title": "same build", **fields}
        self.version = 1
        self.notes = []
        self.during_wait = None  # called once, at the first queue note

    def read(self):
        return dict(self.fields), f"v{self.version}"

    def write(self, **fields):
        self.fields.update(fields)
        self.version += 1

    def note(self, line, expected):
        if self.during_wait is not None:
            hook, self.during_wait = self.during_wait, None
            hook(self)
        if expected != f"v{self.version}":
            return None  # conflict: the task changed since the run's generation
        self.notes.append(line)
        self.version += 1
        return f"v{self.version}"


def _no_reap(executor, monkeypatch):
    async def no_reap():
        return None

    monkeypatch.setattr(executor, "maybe_reap", no_reap)


def _queued_launch(executor, job):
    return asyncio.run(executor._launch(job, fly_runner._TokenOwner(lambda _: None),
                                        fly_runner._LaunchState()))


def test_queued_task_left_and_returned_to_its_state_does_not_launch(
    fly_env, claude_login, monkeypatch,
):
    # The task leaves executing and comes back while queued; every identity
    # field and the status read the same, but the lifecycle generation moved.
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    _no_reap(executor, monkeypatch)
    task = _VersionedTask(attempt_count=1)
    task.during_wait = lambda t: (t.write(status="pending"), t.write(status="executing"))
    job = _job()
    job.task_id = "ent_reentered"
    job.queue_read, job.queue_note = task.read, task.note
    with pytest.raises(fly_runner.FlyQueuedSkip, match="changed while queued"):
        _queued_launch(executor, job)
    assert fake.requests == []
    assert not fly_runner._login_lock(job.provider, executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines[job.provider])[0], legacy=True).locked()
    # The skip note is written against the fresh read's version, so it is kept.
    assert any("queued run skipped" in note for note in task.notes)


def test_queued_run_launches_after_its_own_queue_notes(fly_env, claude_login):
    # This run's own committed queue notes advance its generation: they alone
    # never make the task read as changed.
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ran"})
    task = _VersionedTask()
    job = _job()
    job.task_id = "ent_noted"
    job.queue_read, job.queue_note = task.read, task.note
    rc, out, _ = asyncio.run(executor.run(job))
    assert rc == 0 and b"ran" in out
    assert len(task.notes) == 1 and task.version == 2
    assert len(fake.calls("POST", "/start")) == 1


def test_queued_task_note_refused_by_another_write_does_not_launch(
    fly_env, claude_login, monkeypatch,
):
    # Another writer touched the task (a field outside the identity list):
    # the queue note conflicts and the fresh version differs, so no launch.
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    _no_reap(executor, monkeypatch)
    task = _VersionedTask()
    task.during_wait = lambda t: t.write(blocked_reason="operator hold")
    job = _job()
    job.task_id = "ent_touched"
    job.queue_read, job.queue_note = task.read, task.note
    with pytest.raises(fly_runner.FlyQueuedSkip, match="changed while queued"):
        _queued_launch(executor, job)
    assert fake.requests == []


@pytest.mark.parametrize("field,value", [("run_id", "fly-other"), ("attempt_count", 2),
                                         ("head_sha", "new-head"), ("assigned_to", "x")])
def test_queued_task_run_identity_changed_while_queued_does_not_launch(
    fly_env, claude_login, monkeypatch, field, value,
):
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    _no_reap(executor, monkeypatch)
    task = _VersionedTask(run_id="fly-mine", attempt_count=1, head_sha="old-head",
                          assigned_to="cicada")
    task.during_wait = lambda t: t.write(**{field: value})
    job = _job()
    job.task_id = "ent_rebound"
    job.queue_read, job.queue_note = task.read, task.note
    with pytest.raises(fly_runner.FlyQueuedSkip, match="different run"):
        _queued_launch(executor, job)
    assert fake.requests == []
    assert not fly_runner._login_lock(job.provider, executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines[job.provider])[0], legacy=True).locked()


@pytest.mark.parametrize("expected", [["not", "a", "dict"], {"title": "other build"}])
def test_queued_task_unexpected_dispatch_snapshot_does_not_launch(
    fly_env, claude_login, monkeypatch, expected,
):
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    _no_reap(executor, monkeypatch)
    task = _VersionedTask()
    job = _job()
    job.task_id = "ent_odd"
    job.queue_read, job.queue_note = task.read, task.note
    job.queue_expected = expected
    with pytest.raises(fly_runner.FlyQueuedSkip, match="different run"):
        _queued_launch(executor, job)
    assert fake.requests == []


def test_queued_task_read_of_another_entity_does_not_launch(fly_env, claude_login,
                                                            monkeypatch):
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    _no_reap(executor, monkeypatch)
    task = _VersionedTask(entity_id="ent_other")
    job = _job()
    job.task_id = "ent_mine"
    job.queue_read, job.queue_note = task.read, task.note
    with pytest.raises(fly_runner.FlyQueuedSkip, match="different run"):
        _queued_launch(executor, job)
    assert fake.requests == []


@pytest.mark.parametrize("failing_read", [1, 2])
@pytest.mark.parametrize("result", [
    ({"status": "executing"}, None), ({"status": "executing"}, ""),
    ({"status": "executing"}, 7), {"status": "executing"}, ("only-one",),
], ids=["no-version", "empty-version", "int-version", "bare-dict", "short-tuple"])
def test_queued_task_read_without_generation_runs_nothing(
    fly_env, claude_login, monkeypatch, failing_read, result,
):
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    _no_reap(executor, monkeypatch)
    reads = []

    def read():
        reads.append(1)
        if len(reads) == failing_read:
            return result
        return {"status": "executing", "title": "same build"}, "v1"

    job = _job()
    job.task_id = "ent_unversioned"
    job.queue_read = read
    with pytest.raises(fly_runner.FlyRefusal, match="nothing was run") as exc:
        _queued_launch(executor, job)
    assert not isinstance(exc.value, fly_runner.FlyQueuedSkip)
    assert fake.requests == []
    assert not fly_runner._login_lock(job.provider, executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines[job.provider])[0], legacy=True).locked()
    assert executor.ledger.queue_snapshot(job.provider, executor._clock())[0] == []


def _ledger_with(executor, mutate) -> None:
    """Seed one valid waiter, then corrupt the ledger file with *mutate*."""
    now = executor._clock()
    executor.ledger.queue_enter("fly-good0000000000", "claude", "ent_good", "owner-a", now)
    path = executor.config.ledger_path
    doc = json.loads(path.read_text(encoding="utf-8"))
    mutate(doc, now)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _drop_owner(doc, now):
    doc["queue_waiters"]["fly-bad00000000000"] = {
        "provider": "claude", "task_id": "ent_bad", "entered_at": now, "updated_at": now}


def _non_finite_entry(doc, now):
    doc["queue_waiters"]["fly-bad00000000000"] = {
        "provider": "claude", "task_id": "ent_bad", "owner": "owner-b",
        "entered_at": float("nan"), "updated_at": now}


def _six_durations(doc, now):
    doc["run_durations"] = {"claude": [10, 20, 30, 40, 50, 60]}


def _unreadable_review(doc, now):
    doc["queue_waiters"]["fly-good0000000000"]["review"] = "unreadable"


_BAD_LEDGER_ROWS = [_drop_owner, _non_finite_entry, _six_durations, _unreadable_review]


@pytest.mark.parametrize("mutate", _BAD_LEDGER_ROWS, ids=lambda m: m.__name__)
def test_malformed_queue_ledger_row_refuses_launch(fly_env, claude_login, monkeypatch, mutate):
    # A bad waiter or duration row makes the ledger unreadable: the launch
    # path refuses for operator repair, sends nothing and holds no lock.
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    _ledger_with(executor, mutate)
    job = _job()

    async def no_reap():
        return None

    monkeypatch.setattr(executor, "maybe_reap", no_reap)
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair") as exc:
        asyncio.run(executor._launch(job, fly_runner._TokenOwner(lambda _: None),
                                     fly_runner._LaunchState()))
    assert not isinstance(exc.value, fly_runner.FlyQueuedSkip)
    assert fake.requests == []
    assert not fly_runner._login_lock(job.provider, executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines[job.provider])[0], legacy=True).locked()


@pytest.mark.parametrize("mutate", _BAD_LEDGER_ROWS, ids=lambda m: m.__name__)
def test_one_malformed_queue_row_makes_the_whole_ledger_unreadable(fly_env, claude_login, mutate):
    # The valid waiter beside the bad row is not returned on its own: the
    # whole set is unknown rather than filtered down to its readable rows.
    executor, _, _ = make_executor(FakeFly())
    _ledger_with(executor, mutate)
    with pytest.raises(fly_runner.FlyLedgerError, match="unreadable"):
        executor.ledger.snapshot()
    with pytest.raises(fly_runner.FlyLedgerError, match="unreadable"):
        executor.ledger.queue_snapshot("claude", executor._clock())


def test_legacy_waiter_without_review_remains_in_queue(fly_env, claude_login):
    executor, _, _ = make_executor(FakeFly())
    now = executor._clock()
    executor.ledger.queue_enter("fly-legacy00000000", "claude", "ent_legacy",
                                executor.instance_id, now)
    path = executor.config.ledger_path
    doc = json.loads(path.read_text(encoding="utf-8"))
    del doc["queue_waiters"]["fly-legacy00000000"]["review"]
    path.write_text(json.dumps(doc), encoding="utf-8")

    rows, _ = executor.ledger.queue_snapshot("claude", now)
    assert len(rows) == 1
    assert rows[0]["run_id"] == "fly-legacy00000000"
    assert "review" not in rows[0]


def test_queue_status_at_entry_and_only_each_ten_minutes(fly_env, claude_login):
    clock = Clock()
    executor, _, _ = make_executor(FakeFly(), clock=clock)
    job = _job()
    job.task_id = "ent_waiting"
    notes = []
    job.queue_note = lambda line, version: notes.append(line) or "v2"
    for index, duration in enumerate((10, 20, 30, 40, 50, 60)):
        run_id = f"completed-{index}"
        executor.ledger.reserve(executor.config, run_id=run_id,
                                owner=executor.instance_id, max_run_seconds=60,
                                login=True, provider=job.provider, now=clock.now)
        clock.now += duration
        executor.ledger.settle(run_id, config=executor.config, now=clock.now)
        clock.now += 1
    assert executor.ledger.snapshot()["run_durations"][job.provider] == [20, 30, 40, 50, 60]
    entered = clock.now
    executor.ledger.queue_enter(job.run_id, job.provider, job.task_id,
                                executor.instance_id, entered)

    class HeldElsewhere:
        @staticmethod
        def held_elsewhere():
            return True

    async def report():
        await executor._queue_status(job, HeldElsewhere(), entered, 21600)
        clock.now = entered + 599
        await executor._queue_status(job, HeldElsewhere(), entered, 21600)
        clock.now = entered + 600
        await executor._queue_status(job, HeldElsewhere(), entered, 21600)

    asyncio.run(report())
    assert len(notes) == 2
    assert all("claude" in note and "position 1" in note
               and "plus other processes" in note and "estimated wait about 40s" in note
               and "wait limit ends" in note
               for note in notes)


def test_queue_timeout_names_entry_position_wait_and_no_run(fly_env, claude_login,
                                                              monkeypatch):
    executor, _, _ = make_executor(FakeFly(), queue_max_wait_seconds=1)
    job = _job()
    job.task_id = "ent_timeout"
    machine_id = fly_runner.login_machine_ids(executor.config.login_machines[job.provider])[0]
    executor.ledger.reserve(executor.config, run_id="holder", owner=executor.instance_id,
                            max_run_seconds=60, login=True, machine_id=machine_id,
                            provider=job.provider, task_id="ent_holder", now=executor._clock())
    executor.ledger.queue_enter("earlier-review", job.provider, "ent_review",
                                executor.instance_id, executor._clock() - 100, review=True)

    class TimedOut:
        def review_waiting(self):
            return False

        async def try_acquire(self, *, review=False, respect_review_marker=True):
            return False

    async def no_reap():
        return None

    monkeypatch.setattr(executor, "maybe_reap", no_reap)
    monkeypatch.setattr(fly_runner, "_login_lock", lambda *args, **kwargs: TimedOut())
    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(executor._launch(job, fly_runner._TokenOwner(lambda _: None),
                                     fly_runner._LaunchState()))
    assert "position 2 at entry" in str(exc.value)
    assert "head of queue waited 100s at entry" in str(exc.value)
    assert "machine held by ent_holder at entry" in str(exc.value)
    assert "waited " in str(exc.value)
    assert "the provider login machine was busy; nothing was run" in str(exc.value)


def test_queue_timeout_names_unknown_holder_at_entry(
    fly_env, claude_login, monkeypatch
):
    executor, _, _ = make_executor(FakeFly(), queue_max_wait_seconds=1)
    job = _job()
    assert executor.ledger.snapshot()["in_flight"] == {}

    async def timed_out(*args, **kwargs):
        raise asyncio.TimeoutError

    async def inline_read(func, *args, **kwargs):
        return func(*args, **kwargs)

    _no_reap(executor, monkeypatch)
    monkeypatch.setattr(fly_runner, "_first_free_login", timed_out)
    monkeypatch.setattr(fly_runner.asyncio, "to_thread", inline_read)
    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(
            executor._launch(
                job, fly_runner._TokenOwner(lambda _: None), fly_runner._LaunchState()
            )
        )
    assert "machine held by unknown at entry" in str(exc.value)


def test_cancelled_queue_status_removes_persisted_waiter(
    fly_env, claude_login, monkeypatch
):
    executor, _, _ = make_executor(FakeFly())
    _no_reap(executor, monkeypatch)
    job = _job()

    async def cancel_while_queued():
        reading_status = asyncio.Event()
        release_status = asyncio.Event()

        async def held_status(*args):
            assert job.run_id in executor.ledger.snapshot()["queue_waiters"]
            reading_status.set()
            await release_status.wait()

        monkeypatch.setattr(executor, "_queue_status", held_status)
        task = asyncio.create_task(
            executor._launch(
                job, fly_runner._TokenOwner(lambda _: None), fly_runner._LaunchState()
            )
        )
        await reading_status.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert executor.ledger.snapshot()["queue_waiters"] == {}

    asyncio.run(cancel_while_queued())


def test_second_cancellation_during_queue_updater_shutdown_removes_waiter(
    fly_env, claude_login, monkeypatch
):
    executor, _, _ = make_executor(FakeFly())
    _no_reap(executor, monkeypatch)
    job = _job()

    async def cancel_during_shutdown():
        acquiring = asyncio.Event()
        shutting_down = asyncio.Event()

        async def hold_login(*args, **kwargs):
            acquiring.set()
            await asyncio.Event().wait()

        async def hold_updater(*args):
            stop = args[-1]
            await stop.wait()
            shutting_down.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(fly_runner, "_first_free_login", hold_login)
        monkeypatch.setattr(executor, "_queue_updates", hold_updater)
        task = asyncio.create_task(executor._launch(
            job, fly_runner._TokenOwner(lambda _: None), fly_runner._LaunchState()
        ))
        await acquiring.wait()
        assert job.run_id in executor.ledger.snapshot()["queue_waiters"]
        task.cancel()
        await shutting_down.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert executor.ledger.snapshot()["queue_waiters"] == {}

    asyncio.run(cancel_during_shutdown())


def test_queue_enter_readback_failure_removes_persisted_waiter(
        fly_env, claude_login, monkeypatch):
    executor, _, _ = make_executor(FakeFly())
    _no_reap(executor, monkeypatch)
    job = _job()
    entered = executor.ledger.queue_enter

    def failed_readback(*args, **kwargs):
        entered(*args, **kwargs)
        raise fly_runner.FlyLedgerError("queue entry did not read back")

    monkeypatch.setattr(executor.ledger, "queue_enter", failed_readback)
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair"):
        asyncio.run(executor._launch(job, fly_runner._TokenOwner(lambda _: None),
                                     fly_runner._LaunchState()))
    assert executor.ledger.snapshot()["queue_waiters"] == {}


@pytest.mark.parametrize("elapsed", [21600, 21601])
def test_queue_returning_after_limit_refuses_before_launch(fly_env, claude_login,
                                                            monkeypatch, elapsed):
    queued_clock = Clock()
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, clock=queued_clock, queue_max_wait_seconds=1)
    job = _job(timeout=60)
    job.delivery = object()  # only the build queue boundary is reached
    assert executor.config.build_queue_max_wait_seconds == 21600
    returned_locks = []

    async def late_login(provider, machine_ids, lock_dir, timeout, *, review,
                         ledger, run_id, task_id, owner, clock, wait_report):
        assert task_id == job.task_id and owner == executor.instance_id
        queued_clock.now += elapsed
        lock = fly_runner._config_login_lock(executor.config, provider, machine_ids[0])
        await lock.acquire()
        returned_locks.append(lock)
        return machine_ids[0], lock

    monkeypatch.setattr(fly_runner, "_first_free_login", late_login)
    with pytest.raises(fly_runner.FlyRefusal, match="busy for longer than 21600s"):
        asyncio.run(executor.run(job))
    assert len(returned_locks) == 1
    assert not returned_locks[0].locked()
    assert executor.ledger.entry(job.run_id) is None
    assert not fake.calls("POST", "/start")


def test_review_yield_does_not_extend_build_queue_limit(fly_env, claude_login,
                                                        monkeypatch):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake)
    lock_dir = executor.config.ledger_path.parent
    lock = fly_runner._login_lock("claude", lock_dir, claude_login, legacy=True)
    marker = lock._open(lock.review_path)
    fcntl.flock(marker, fcntl.LOCK_SH)
    now = executor._clock()
    executor.ledger.queue_enter("build", "claude", "ent_build",
                                executor.instance_id, now)
    executor.ledger.queue_enter("waiting-review", "claude", "ent_review",
                                executor.instance_id, now, review=True)
    original_sleep = asyncio.sleep
    yielded = False

    async def finish_review_after_yield(delay):
        nonlocal yielded
        if (delay <= 0.02
                and sys._getframe(1).f_code.co_name == "_first_free_login"):
            assert not yielded, "build kept queueing after its review yield exhausted the limit"
            yielded = True
            await original_sleep(0.08)
            fcntl.flock(marker, fcntl.LOCK_UN)
            executor.ledger.queue_leave("waiting-review")
        else:
            await original_sleep(delay)

    class YieldingAsyncio:
        def __getattr__(self, name):
            return getattr(asyncio, name)

        sleep = staticmethod(finish_review_after_yield)

    monkeypatch.setattr(fly_runner, "LOGIN_LOCK_POLL_SECONDS", 0.02)
    monkeypatch.setattr(fly_runner, "asyncio", YieldingAsyncio())
    try:
        async def wait_for_login():
            pending = asyncio.create_task(fly_runner._first_free_login(
                "claude", (claude_login,), lock_dir, 0.05, review=False,
                ledger=executor.ledger, run_id="build", clock=executor._clock))
            try:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(pending), 0.3)
                assert pending.done(), "build kept queueing beyond its deadline"
                assert isinstance(pending.exception(), asyncio.TimeoutError)
            finally:
                if not pending.done():
                    pending.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await pending

        asyncio.run(wait_for_login())
        assert yielded
        assert not lock.locked()
        assert executor.ledger.entry("build") is None
        assert not fake.calls("POST", "/start")
    finally:
        os.close(marker)
        executor.ledger.queue_leave("waiting-review")
        executor.ledger.queue_leave("build")


def test_queue_wait_longer_than_run_timeout_keeps_full_run_window(
        fly_env, claude_login, monkeypatch):
    queued_clock = Clock()
    fake = _claude_fake()
    executor, _, _ = make_executor(
        fake, clock=queued_clock, record={"exit_code": 0, "stdout": "completed"},
        queue_max_wait_seconds=3600)
    job = _job(timeout=60)
    entered = queued_clock.now

    async def delayed_login(provider, machine_ids, lock_dir, timeout, *, review,
                            ledger, run_id, task_id, owner, clock, wait_report):
        assert task_id == job.task_id and owner == executor.instance_id
        queued_clock.now += 1801
        lock = fly_runner._config_login_lock(executor.config, provider, machine_ids[0])
        await lock.acquire()
        return machine_ids[0], lock

    monkeypatch.setattr(fly_runner, "_first_free_login", delayed_login)
    rc, out, _ = asyncio.run(executor.run(job))
    assert rc == 0 and out == b"completed"
    update = next(r for r in fake.requests if r.method == "POST"
                  and r.url.path.endswith("/machines/m-claude"))
    deadline = datetime.fromisoformat(json.loads(update.content)["config"]["env"][
        "ATELES_RUN_DEADLINE"]).timestamp()
    assert deadline == entered + 1801 + 60 + fly_runner.APIS_DEADLINE_GRACE_SECONDS


def test_run_timeout_still_ends_job_after_launch(fly_env, claude_login, monkeypatch):
    clock = Clock()
    executor, _, _ = make_executor(_claude_fake(), clock=clock)
    job = _job(timeout=60)
    original_wait = executor._wait_until_done

    async def too_slow(handle):
        clock.now = handle.deadline + 1
        return await original_wait(handle)

    monkeypatch.setattr(executor, "_wait_until_done", too_slow)
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(executor.run(job))


@pytest.mark.parametrize("delivering,ordinary,build,expected", [
    (True, 1, 5, 5), (True, 5, 1, 5), (False, 1, 5, 1),
    (True, 1, 2, 2),
])
def test_login_queue_uses_delivery_wait_only_for_builds(fly_env, claude_login, monkeypatch,
                                                         delivering, ordinary, build, expected):
    executor, _, _ = make_executor(FakeFly(), queue_max_wait_seconds=ordinary,
                                    build_queue_max_wait_seconds=build)
    job = _job()
    if delivering:
        job.delivery = object()  # only the queue selection is exercised
    else:
        job.role = next(iter(fly_runner.LENS_REVIEW_ROLES))

    class QueuePassed(Exception):
        pass

    async def wait_for_login(provider, machine_ids, lock_dir, timeout, *, review,
                             ledger=None, run_id="", task_id="", owner="",
                             clock=fly_runner.time.time,
                             wait_report=None):
        assert task_id == job.task_id and owner == executor.instance_id
        assert review is (not delivering)
        assert callable(wait_report)
        assert timeout == expected
        if timeout < 3:  # machine becomes free after the ordinary limit
            raise asyncio.TimeoutError
        raise QueuePassed

    monkeypatch.setattr(fly_runner, "_first_free_login", wait_for_login)
    if expected >= 3:
        with pytest.raises(QueuePassed):
            asyncio.run(executor._launch(job, fly_runner._TokenOwner(lambda token: None),
                                         fly_runner._LaunchState()))
    else:
        with pytest.raises(fly_runner.FlyRefusal, match=f"longer than {expected}s"):
            asyncio.run(executor._launch(job, fly_runner._TokenOwner(lambda token: None),
                                         fly_runner._LaunchState()))


def test_login_lock_queues_across_processes(tmp_path):
    """Two lock instances on one lock directory model two processes (flock
    conflicts between separate open file descriptions, even in one process):
    the second waits for the first instead of reaching the ledger's busy
    check, and gets the lock once the first releases it."""
    a = fly_runner._CrossProcessLoginLock("codex", tmp_path / "locks", "m-codex")
    b = fly_runner._CrossProcessLoginLock("codex", tmp_path / "locks", "m-codex")

    async def go():
        await a.acquire(timeout=1)
        with pytest.raises(asyncio.TimeoutError):
            await b.acquire(timeout=0.5)
        assert not b.locked()  # a timed-out wait holds nothing
        a.release()
        await b.acquire(timeout=1)
        assert b.locked()
        b.release()

    asyncio.run(go())
    assert (tmp_path / "locks").stat().st_mode & 0o777 == 0o700


def test_login_lock_file_is_left_unlocked_after_release(tmp_path):
    first = fly_runner._CrossProcessLoginLock("cursor", tmp_path, "m-cursor")

    async def cycle():
        await first.acquire(timeout=1)
        first.release()

    asyncio.run(cycle())
    assert (tmp_path / "fly-login-cursor-m-cursor.lock").exists()
    fresh = fly_runner._CrossProcessLoginLock("cursor", tmp_path, "m-cursor")

    async def immediate():
        loop = asyncio.get_running_loop()
        started = loop.time()
        await fresh.acquire(timeout=5)
        assert loop.time() - started < fly_runner.LOGIN_LOCK_POLL_SECONDS
        fresh.release()

    asyncio.run(immediate())


def test_login_launch_waits_for_another_process_then_runs(fly_env, monkeypatch):
    """A job whose login machine is held by another process's lock queues
    and runs once that lock is released, instead of failing as busy."""
    monkeypatch.setattr(fly_runner, "LOGIN_LOCK_POLL_SECONDS", 0.05)
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    other = fly_runner._CrossProcessLoginLock("codex", executor.config.ledger_path.parent,
                                             executor.config.login_machines["codex"])

    async def go():
        await other.acquire(timeout=1)
        run = asyncio.ensure_future(executor.run(_codex_job()))
        await asyncio.sleep(0.3)
        assert not run.done()  # queued behind the other process
        assert not fake.calls("POST", "/start")
        other.release()
        return await run

    assert asyncio.run(go())[0] == 0
    assert fake.calls("POST", "/start")


def test_codex_without_a_login_machine_is_ineligible(fly_env):
    with pytest.raises(fly_runner.FlyIneligible, match="login machine"):
        fly_runner.build_job(
            provider="codex", role="lanius", cmd=["codex"], stdin=b"", timeout=60,
            repository="owner/repo", github_requested=True, mcp_config_path=None,
        )  # fmt: skip


# ── The skill_runner seam ─────────────────────────────────────────────────────


@pytest.fixture
def seam(monkeypatch, tmp_path):
    skill_dir = tmp_path / ".claude" / "skills" / "lanius"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# lanius\n")
    monkeypatch.setattr(skill_runner, "ATELES_REPO", tmp_path)
    monkeypatch.setattr(skill_runner, "CLAUDE_BIN", "/usr/bin/claude-test")
    monkeypatch.setattr(
        skill_runner, "_load_agent_def",
        lambda role: AgentDefinition(entity_id="e", name=role, prompt_markdown="You are lanius.",
                                     tool_allowlist="*", aauth_sub=f"{role}@ateles-swarm"),
    )  # fmt: skip
    monkeypatch.setattr(skill_runner, "_load_active_policy_prompt", lambda role, **kw: "")
    monkeypatch.setattr(skill_runner, "_write_harness_event", lambda **kw: None)
    spawned = []

    async def fake_exec(*cmd, **kwargs):
        spawned.append(list(cmd))

        class P:
            returncode = 0
            pid = 1

            async def communicate(self, input=None):
                return b"local output", b""

        return P()

    return spawned, fake_exec


def _once(**kw):
    return asyncio.run(skill_runner._run_skill_once(
        "lanius", "check the gates", provider="claude", role="lanius", **kw,
    ))  # fmt: skip


def test_seam_default_never_touches_fly(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    monkeypatch.setattr(fly_runner, "get_executor", lambda: pytest.fail("Fly reached"))
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(action_class=None)
    assert result.ok and result.stdout == "local output"
    assert len(spawned) == 1


def test_seam_forced_fly_refuses_an_ineligible_role(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo",
                       github_token="")  # fmt: skip
    assert not result.ok
    assert result.error.startswith("fly runner refused: not eligible for Fly")
    assert spawned == []


def test_quoted_analysis_refuses_without_fly_confinement(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(confined_analysis=True, repository="owner/repo")
    assert not result.ok
    assert result.error.startswith("fly runner refused:")
    assert spawned == []


def test_apis_spawn_keeps_quoted_analysis_on_fly_with_both_text_fields(
    fly_env, seam, monkeypatch,
):
    spawned, fake_exec = seam
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    body = "Summarize the archived tasks."
    description = (
        f"{QUOTED_RECORDS_START}\n"
        "Old task: deploy the sample\n"
        f"{QUOTED_RECORDS_END}"
    )
    captured = {}

    async def run_skill_spy(skill, prompt, **kwargs):
        captured.update(skill=skill, prompt=prompt, **kwargs)
        return await skill_runner._run_skill_once(
            skill, prompt, provider="claude", role=kwargs["role"],
            confined_analysis=kwargs["confined_analysis"],
        )

    monkeypatch.setattr(apis, "run_skill", run_skill_spy)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = asyncio.run(apis._spawn_harness_skill(
            "lanius", "ent_quoted_analysis",
            {"action_type": "analysis", "title": "Review old tasks",
             "body": body, "description": description},
            "approved", object(),
        ))

    assert captured["confined_analysis"] is True
    assert captured["action_class"] == "analysis"
    assert body in captured["prompt"]
    assert description in captured["prompt"]
    assert not result.ok
    assert result.error.startswith("fly runner refused:")
    assert spawned == []


def test_seam_opted_in_class_falls_back_locally_when_ineligible(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(action_class="carry_forward_check", model="m", repository="owner/repo",
                       github_token="t-local")  # fmt: skip
    assert result.ok and result.stdout == "local output"
    assert len(spawned) == 1
    assert fly_runner.get_executor().ledger.snapshot()["local_fallbacks"] == 1


def test_seam_read_only_gate_check_runs_on_fly_with_the_read_token(fly_env, seam, monkeypatch):
    # Lanius's gate check passes include_github_contract=True for its local
    # prompt contract. Without github_read_only that flag became a delivery
    # contract, which build_job refuses (#1535), so the check never left the Mac.
    spawned, fake_exec = seam
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    executor, minted, _ = make_executor(
        FakeFly(), record={"exit_code": 0, "stdout": "GATE_INHERITANCE: clear\n"}
    )
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(action_class="carry_forward_check", model="m", repository="owner/repo",
                       github_token="t-local", include_github_contract=True,
                       github_read_only=True)  # fmt: skip
    assert result.ok, result.error
    assert spawned == []
    assert minted == ["owner/repo"]


@pytest.mark.parametrize("fallback", [False, True])
def test_codex_read_only_review_never_launches_locally_with_github_network(
        fly_env, seam, monkeypatch, fallback):
    spawned, fake_exec = seam
    monkeypatch.setattr(skill_runner, "CODEX_BIN", "/usr/bin/codex-test")
    if fallback:
        monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
        monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = asyncio.run(skill_runner._run_skill_once(
            "lanius", "review a private PR", provider="codex", role="lanius",
            action_class="carry_forward_check" if fallback else None,
            model="m", repository="owner/repo", github_token="t-local",
            include_github_contract=True, github_read_only=True,
            runner=None if fallback else "local",
        ))
    assert not result.ok
    assert "local Codex review" in result.error
    assert spawned == []


def test_standalone_codex_review_keeps_its_offline_checkout_path(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    monkeypatch.setattr(skill_runner, "CODEX_BIN", "/usr/bin/codex-test")
    codex_home = fly_env / "codex-login"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text("{}")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-canary-0010")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = asyncio.run(skill_runner._run_skill_once(
            "lanius", "review supplied checkout", provider="codex", role="lanius",
            model="m", repository="owner/repo", runner="local",
            include_github_contract=False,
        ))
    assert result.ok
    assert len(spawned) == 1
    assert "sandbox_workspace_write.network_access=true" not in spawned[0]


def test_seam_github_contract_without_read_only_still_falls_back_locally(fly_env, seam, monkeypatch):
    # Pins #1535: a delivery contract with no delivery plan is not Fly work.
    spawned, fake_exec = seam
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    executor, minted, _ = make_executor(
        FakeFly(), record={"exit_code": 0, "stdout": "GATE_INHERITANCE: clear\n"}
    )
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(action_class="carry_forward_check", model="m", repository="owner/repo",
                       github_token="t-local", include_github_contract=True)  # fmt: skip
    assert result.ok and result.stdout == "local output"
    assert len(spawned) == 1
    assert minted == []


def test_run_skill_refuses_read_only_with_a_fly_delivery(fly_env, seam, monkeypatch):
    monkeypatch.setattr(fly_runner, "get_executor", lambda: pytest.fail("Fly reached"))
    result = asyncio.run(skill_runner.run_skill(
        "lanius", "x", provider="claude", github_read_only=True,
        fly_delivery={"repository": "owner/repo"}, repository="owner/repo",
    ))  # fmt: skip
    assert not result.ok
    assert result.error == "github_read_only cannot be combined with a Fly delivery"


def test_seam_forced_fly_returns_the_machine_result(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    _no_network_role(monkeypatch)
    fake = FakeFly()
    executor, minted, revoked = make_executor(
        fake, record={"exit_code": 0, "stdout": "GATE_INHERITANCE: clear\n"}
    )
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo",
                       github_token="")  # fmt: skip
    assert result.ok, result.error
    # A key-only Claude role reaches Neotoma through the runner's signing
    # proxy, so no tool-loss note is appended.
    assert result.stdout == "GATE_INHERITANCE: clear\n"
    assert spawned == []
    assert minted == ["owner/repo"] and revoked == [MINTED]
    files = _files(json.loads(fake.calls("POST", "/machines")[0].content))
    argv = json.loads(files["/run/job/argv.json"])
    assert argv[0] == "claude" and fly_runner.MCP_CONFIG_PLACEHOLDER in argv
    assert json.loads(files["/run/job/job.json"])["neotoma_mcp"] == "proxy"
    assert SHARED_BEARER not in _all_request_text(fake)


def test_seam_mcp_config_write_failure_refuses_fly_instead_of_running_toolless(
        fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    real_mkstemp = skill_runner.tempfile.mkstemp

    def failing_mkstemp(*a, **kw):
        if kw.get("prefix") == "apis_mcp_":
            raise OSError("injected: no space left on device")
        return real_mkstemp(*a, **kw)

    monkeypatch.setattr(skill_runner.tempfile, "mkstemp", failing_mkstemp)
    _no_network_role(monkeypatch)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: pytest.fail("Fly reached"))
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo", github_token="")
    assert not result.ok and spawned == []
    assert result.error.startswith("fly runner refused: not eligible for Fly: ")
    assert "its MCP config could not be provided" in result.error
    assert _session(fly_env).requests == []


def test_seam_key_only_job_without_the_proxy_is_refused_not_run_toolless(
        fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    _no_network_role(monkeypatch)
    monkeypatch.setattr(fly_runner, "FLY_NEOTOMA_PROXY_PROVIDERS", frozenset())
    monkeypatch.setattr(fly_runner, "get_executor", lambda: pytest.fail("Fly reached"))
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo", github_token="")
    assert not result.ok and spawned == []
    assert result.error == ("fly runner refused: not eligible for Fly: the Fly runner "
                            "cannot yet give a claude job its Neotoma tools")
    assert fly_runner.KEY_ONLY_NEOTOMA_TOOLS_NOTE not in result.stdout


@pytest.mark.parametrize("own_token,tools_granted,seated,disclosed", [
    (False, True, True, True),  # a seated run gets no Neotoma tools on Fly
    (False, True, False, False),  # the signing proxy gives them
    (True, True, False, False),
    (False, False, False, True),  # a role with a shell gets none
])
def test_key_only_neotoma_tool_loss_is_disclosed_in_result_and_log(
        fly_env, seam, monkeypatch, caplog, capsys, own_token, tools_granted, seated,
        disclosed):
    _, fake_exec = seam
    if own_token:
        monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-0009")
    _no_network_role(monkeypatch)
    if not tools_granted:
        monkeypatch.setattr(
            skill_runner, "_load_agent_def",
            lambda role: AgentDefinition(
                entity_id="e", name=role, prompt_markdown="You are lanius.",
                tool_allowlist="Bash", aauth_sub=f"{role}@ateles-swarm",
            ),
        )
    fake = FakeFly()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "task result\n"})
    events = []
    original_run = executor.run

    async def observed_run(job):
        events.append(("launch", capsys.readouterr().err,
                       [record.getMessage() for record in caplog.records]))
        return await original_run(job)

    class Notifier:
        def send(self, message, **kwargs):
            events.append(("notify", message, kwargs))

    monkeypatch.setattr(executor, "run", observed_run)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with caplog.at_level(logging.WARNING), \
            patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo",
                       github_token="", notifier=Notifier(),
                       **({"owns_pending_gate": True, "github_read_only": True}
                          if seated else {}))
    note = fly_runner.KEY_ONLY_NEOTOMA_TOOLS_NOTE
    assert result.ok
    assert (note in result.stdout) is disclosed
    assert (note in caplog.text) is disclosed
    launch = next(event for event in events if event[0] == "launch")
    # Never announced before the launch: a refusal inside run() would leave a
    # false "Ran on Fly" notice (red before: the note was in launch stderr).
    assert note not in launch[1]
    assert not any(note in message for message in launch[2])
    assert (note in capsys.readouterr().err) is disclosed
    assert not any(event[0] == "notify" and event[1] == note for event in events)
    assert [event[0] for event in events] == ["launch"]


def test_key_only_note_reaches_result_without_operator_notification(
        fly_env, seam, monkeypatch, caplog):
    _, fake_exec = seam
    _no_network_role(monkeypatch)
    monkeypatch.setattr(
        skill_runner, "_load_agent_def",
        lambda role: AgentDefinition(
            entity_id="e", name=role, prompt_markdown="You are lanius.",
            tool_allowlist="Bash", aauth_sub=f"{role}@ateles-swarm",
        ),
    )
    executor, _, _ = make_executor(FakeFly(), record={"exit_code": 0, "stdout": "task result\n"})
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    notices = []

    class Notifier:
        def send(self, message, **kwargs):
            notices.append(message)

    with caplog.at_level(logging.WARNING), \
            patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo", github_token="",
                       notifier=Notifier())

    note = fly_runner.KEY_ONLY_NEOTOMA_TOOLS_NOTE
    assert result.ok
    assert f"[{note}]" in result.stdout
    assert note in caplog.text
    assert notices == []


def test_seam_cap_refusal_returns_cooled_until(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    executor, _, _ = make_executor(FakeFly(), **EXHAUSTING)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo", github_token="")
    assert not result.ok and result.cooled_until
    assert spawned == []


def test_seam_definite_launch_failure_falls_back_or_fails(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    fake = FakeFly()
    fake.create_mode = "refused"  # provably nothing was created
    executor, _, _ = make_executor(fake)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        opted = _once(action_class="carry_forward_check", model="m", repository="owner/repo",
                      github_token="t-local")  # fmt: skip
        forced = _once(runner="fly", repository="owner/repo", github_token="")
    assert opted.ok and len(spawned) == 1  # logged, counted local fallback
    assert not forced.ok and forced.error.startswith("fly runner refused: Fly launch failed")


@pytest.mark.parametrize("error, correction", [
    (fly_runner.FlyIneligible,
     "This run was not eligible for Fly, so it ran locally with its normal tools."),
    (fly_runner.FlyLaunchError,
     "The Fly launch failed; this run fell back to a local run with its normal tools."),
])
def test_key_only_local_fallback_reports_the_actual_fly_failure(
        fly_env, seam, monkeypatch, caplog, capsys, error, correction):
    spawned, fake_exec = seam
    # The correction is for a key-only job whose child has no Neotoma tools on
    # Fly: a seated run (a job without the signing proxy is refused at build).
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", SHARED_BEARER)
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    executor, _, _ = make_executor(FakeFly())

    async def fail_before_result(job):
        raise error("eval refusal")

    notices = []

    class Notifier:
        def send(self, message, **kwargs):
            notices.append(message)

    monkeypatch.setattr(executor, "run", fail_before_result)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with caplog.at_level(logging.WARNING), \
            patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(action_class="carry_forward_check", model="m",
                       repository="owner/repo", github_token="t-local",
                       notifier=Notifier(), owns_pending_gate=True, github_read_only=True)

    assert result.ok and result.stdout == "local output" and len(spawned) == 1
    stderr = capsys.readouterr().err
    assert correction in stderr
    assert correction in caplog.text
    assert correction in notices
    other = "The Fly launch failed" if error is fly_runner.FlyIneligible else "not eligible for Fly"
    assert other not in stderr and other not in caplog.text
    assert all(other not in message for message in notices)
    assert fly_runner.KEY_ONLY_NEOTOMA_TOOLS_NOTE not in result.stdout
    # The run never happened on Fly, so no "Ran on Fly" notice went out
    # (red before: it was sent ahead of run()).
    assert fly_runner.KEY_ONLY_NEOTOMA_TOOLS_NOTE not in notices
    assert fly_runner.KEY_ONLY_NEOTOMA_TOOLS_NOTE not in stderr


def test_key_only_notice_not_sent_when_the_job_token_mint_refuses(
        fly_env, seam, monkeypatch, caplog):
    # The 8 Nov incident: no repository reached the job, so the read-only
    # token mint refused inside run() and the lens went home; the operator was
    # still told it "Ran on Fly". Red before: the note was in `notices`.
    spawned, fake_exec = seam
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", SHARED_BEARER)
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    executor, _, _ = make_executor(FakeFly(), mint=fly_runner.mint_job_github_token)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    notices = []

    class Notifier:
        def send(self, message, **kwargs):
            notices.append(message)

    with caplog.at_level(logging.WARNING), \
            patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(action_class="carry_forward_check", model="m",
                       repository="", github_token="t-local",
                       notifier=Notifier(), owns_pending_gate=True, github_read_only=True)
    assert result.ok and result.stdout == "local output" and len(spawned) == 1
    assert "no owner/name repository" in caplog.text
    assert fly_runner.KEY_ONLY_NEOTOMA_TOOLS_NOTE not in notices
    assert "This run was not eligible for Fly, so it ran locally with its normal tools." in notices


@pytest.mark.parametrize("terminates", [True, False])
def test_seam_uncertain_launch_is_never_replayed_locally(fly_env, seam, monkeypatch, terminates):
    """A lost create response on an opted-in class with local fallback on:
    zero local executions, a non-success result naming the remote run and
    its machine state, and (when termination is unconfirmed) the reservation
    kept for the reaper."""
    spawned, fake_exec = seam
    events = []
    monkeypatch.setattr(skill_runner, "_write_harness_event", lambda **kw: events.append(kw))
    fake = FakeFly()
    fake.create_mode = "lost"
    fake.sticky_all = not terminates
    executor, _, revoked = make_executor(fake)
    assert executor.config.local_fallback is True
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(action_class="carry_forward_check", model="m", repository="owner/repo",
                       github_token="t-local")  # fmt: skip
    assert spawned == []
    assert not result.ok and result.remote_outcome_unknown
    assert result.remote_run_id and "UNKNOWN outcome" in result.error
    assert "Not retried locally" in result.error
    state = "terminated" if terminates else "unconfirmed"
    assert result.remote_machine_state == state
    assert any("fly_outcome=unknown" in e.get("output_summary", "")
               and f"fly_machine_state={state}" in e.get("output_summary", "")
               for e in events)  # fmt: skip
    held = executor.ledger.snapshot()["in_flight"]
    assert (held == {}) is terminates
    if not terminates:
        assert held[result.remote_run_id]["unconfirmed"] is True
    assert revoked == [MINTED]


# ── dispatch_role --runner ────────────────────────────────────────────────────


def test_dispatch_role_runner_flag_reaches_run_skill(monkeypatch, tmp_path):
    import dispatch_role
    from skill_runner import SkillResult

    skills = tmp_path / ".claude" / "skills" / "lanius"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("# lanius\n")
    monkeypatch.setattr(dispatch_role, "ATELES_REPO", tmp_path)
    seen = {}

    async def _capture(skill, prompt, **kwargs):
        seen.update(kwargs)
        return SkillResult(skill, True, 0, "out", "", provider="claude")

    monkeypatch.setattr(dispatch_role, "run_skill", _capture)
    monkeypatch.setattr(dispatch_role, "_load_agent_def", lambda role: AgentDefinition(name=role))
    rc = dispatch_role.main([
        "--role", "lanius", "--task", "t", "--runner", "fly",
        "--github-read", "--repository", "owner/repo",
    ])  # fmt: skip
    assert rc == 0
    assert seen["runner"] == "fly" and seen["repository"] == "owner/repo"
    assert seen["github_token"] == "" and seen["include_github_contract"] is False

    # Read-only GitHub needs a repository; a delivery is not available here.
    rc = dispatch_role.main(["--role", "lanius", "--task", "t", "--runner", "fly",
                             "--github-read"])  # fmt: skip
    assert rc != 0
    seen.clear()
    rc = dispatch_role.main(["--role", "lanius", "--task", "t", "--runner", "fly",
                             "--github-delivery", "--repository", "owner/repo"])  # fmt: skip
    assert rc != 0 and seen == {}


# ── Lifecycle ownership on every exit path ───────────────────────────────────


def _disconnect(*a, **k):
    raise httpx.ConnectError("injected disconnect")


def _async(fn):
    async def wrapper(*a, **k):
        return fn(*a, **k)

    return wrapper


def _codex_job():
    return fly_runner.build_job(
        provider="codex", role="lanius", cmd=["/x/codex", "exec", "-"], stdin=b"t",
        timeout=60, repository="owner/repo", github_requested=True, mcp_config_path=None,
    )  # fmt: skip


def _codex_fake(monkeypatch) -> FakeFly:
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    fake = FakeFly()
    fake.machines["m-codex"] = {"id": "m-codex", "state": "stopped", "login": True,
                                "instance_id": "v1", "config": {"mounts": []}}  # fmt: skip
    return fake


def test_multiple_login_machines_run_two_jobs_and_queue_third(fly_env, monkeypatch):
    monkeypatch.delenv("APIS_FLY_CODEX_MACHINE_ID", raising=False)
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_IDS", "m-one,m-two")
    fake = FakeFly()
    for mid in ("m-one", "m-two"):
        fake.machines[mid] = {"id": mid, "state": "stopped", "login": True, "instance_id": "v1",
                              "config": {"mounts": [{"volume": "vol-" + mid,
                                                      "path": "/data"}]}}  # fmt: skip
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    active = asyncio.Event()
    release = asyncio.Event()
    seen = []

    async def read_result(run_id):
        seen.append((run_id, executor.ledger.entry(run_id)["machine_id"]))
        if len(seen) == 2:
            active.set()
        if len(seen) <= 2:
            await release.wait()
        return complete_record(run_id, stdout="done")

    executor._read_result = read_result

    async def go():
        first = asyncio.create_task(executor.run(_codex_job()))
        second = asyncio.create_task(executor.run(_codex_job()))
        await asyncio.wait_for(active.wait(), 3)
        assert {mid for _, mid in seen} == {"m-one", "m-two"}
        third = asyncio.create_task(executor.run(_codex_job()))
        await asyncio.sleep(0.05)
        assert len(seen) == 2
        release.set()
        await asyncio.gather(first, second, third)
        assert len(seen) == 3
        assert seen[2][1] in ("m-one", "m-two")

    asyncio.run(go())
    assert executor.ledger.snapshot()["in_flight"] == {}


def test_multiple_login_machines_refuse_shared_volume(fly_env, monkeypatch):
    monkeypatch.delenv("APIS_FLY_CODEX_MACHINE_ID", raising=False)
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_IDS", "m-one,m-two")
    fake = FakeFly()
    for mid in ("m-one", "m-two"):
        fake.machines[mid] = {"id": mid, "state": "stopped", "instance_id": "v1",
                              "config": {"mounts": [{"volume": "shared", "path": "/data"}]}}
    executor, _, _ = make_executor(fake)
    with pytest.raises(fly_runner.FlyRefusal, match="share a volume"):
        asyncio.run(executor.run(_codex_job()))
    assert not fake.calls("POST", "/start")


@pytest.mark.parametrize("outcome, expected_reads, waits, launched, message", [
    ("ok", 3, [], True, None),
    ("late_ok", 1, [], False, "codex run deadline expired while checking machine "
     "m-codex; nothing was launched"),
    ("retry_ok", 5, [1.0, 3.0], True, None),
    ("exhausted", 3, [1.0, 3.0], False,
     "configured login machine m-codex could not be read (ConnectError); "
     "nothing was launched; retry later"),
    ("permanent", 1, [], False, "Fly API HTTP 400: private error text"),
    ("transient_then_permanent", 2, [1.0], False,
     "Fly API HTTP 400: private error text"),
    ("deadline_first", 0, [], False, "codex run deadline expired while checking machine "
     "m-codex; nothing was launched"),
    ("deadline_between", 1, [1.0], False,
     "codex run deadline expired while checking machine m-codex; nothing was launched"),
])
def test_login_read_outcome(fly_env, monkeypatch, outcome, expected_reads, waits,
                            launched, message):
    clock = Clock(start=1_800_000_000.0)
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, record={"exit_code": 0}, clock=clock)
    job = _codex_job()
    get = executor.client.get
    reads = []
    slept = []

    async def read(machine_id):
        if fake.calls("POST", "/start"):
            return await get(machine_id)  # settlement is a separate read path
        reads.append(machine_id)
        if (outcome in ("retry_ok", "exhausted", "deadline_between") and
                (outcome == "exhausted" or len(reads) <= 2)) or (
                outcome == "transient_then_permanent" and len(reads) == 1):
            raise httpx.ConnectError("private error text must not appear in a refusal")
        if outcome in ("permanent", "transient_then_permanent"):
            raise fly_runner.FlyApiError(400, "private error text")
        result = await get(machine_id)
        if outcome == "late_ok":
            clock.now += 100_000
        return result

    async def sleep(seconds):
        slept.append(seconds)
        clock.now += 100_000 if outcome == "deadline_between" else seconds

    executor.client.get = read
    executor._sleep = sleep
    if outcome == "deadline_first":
        async def reconcile(*args):
            clock.now += 100_000
        executor._reconcile_login = reconcile

    if launched:
        assert asyncio.run(executor.run(job))[0] == 0
    else:
        expected_type = (fly_runner.FlyLaunchError if outcome in
                         ("permanent", "transient_then_permanent") else fly_runner.FlyRefusal)
        with pytest.raises(expected_type) as exc:
            asyncio.run(executor.run(job))
        if outcome in ("late_ok", "deadline_first", "deadline_between"):
            message += ("; the task never launched and is not retried automatically: "
                        f"refile it (run {job.run_id}, machine m-codex)")
        assert str(exc.value) == message
        assert "sharing a volume" not in str(exc.value)
        if expected_type is fly_runner.FlyRefusal:
            assert "private error text" not in str(exc.value)
            assert exc.value.cooled_until
        else:
            assert not getattr(exc.value, "cooled_until", None)
    assert len(reads) == expected_reads
    assert slept == waits
    assert len(fake.calls("POST", "/start")) == int(launched)
    if outcome == "retry_ok":
        # Two failed pre-check attempts, then volume/claim/start checks.
        assert reads == ["m-codex"] * 5


def test_login_peer_read_retries_without_claiming_volume_sharing(fly_env, monkeypatch):
    clock = Clock(start=1_800_000_000.0)
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-peer")
    fake = _codex_fake(monkeypatch)
    fake.machines["m-peer"] = {"id": "m-peer", "state": "stopped", "instance_id": "v1",
                                "config": {"mounts": []}}
    executor, _, _ = make_executor(fake, clock=clock)
    get = executor.client.get
    peer_reads = []
    waits = []

    async def read(machine_id):
        if machine_id == "m-peer":
            peer_reads.append(machine_id)
            raise httpx.ReadTimeout("private error text")
        return await get(machine_id)

    async def sleep(seconds):
        waits.append(seconds)
        clock.now += seconds

    executor.client.get = read
    executor._sleep = sleep
    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(executor.run(_codex_job()))
    assert len(peer_reads) == 3 and waits == [1.0, 3.0]
    assert "m-peer could not be read (ReadTimeout)" in str(exc.value)
    assert "private error text" not in str(exc.value)
    assert "sharing a volume" not in str(exc.value)
    assert not fake.calls("POST", "/start")


def test_login_peer_incomplete_answer_names_peer_without_claiming_busy(fly_env, monkeypatch):
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-peer")
    fake = _codex_fake(monkeypatch)
    fake.machines["m-peer"] = {"id": "m-peer", "state": "stopped", "instance_id": "v1",
                                "config": {"mounts": []}}
    executor, _, _ = make_executor(fake)
    get = executor.client.get
    reads = []

    async def read(machine_id):
        if machine_id == "m-peer":
            reads.append(machine_id)
            raise fly_runner.FlyInvalid("machine", "state is missing")
        return await get(machine_id)

    executor.client.get = read
    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(executor.run(_codex_job()))
    assert str(exc.value) == ("configured login machine m-peer returned an incomplete "
                              "answer (FlyInvalid); nothing was launched; "
                              "retry later")
    assert reads == ["m-peer"]
    assert not fake.calls("POST", "/start")


def test_early_client_timeout_retries_and_reports_read_failure(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    reads = []
    waits = []

    async def read(machine_id):
        reads.append(machine_id)
        raise asyncio.TimeoutError("client timeout while run has time")

    async def sleep(seconds):
        waits.append(seconds)
        clock.now += seconds

    executor.client.get = read
    executor._sleep = sleep
    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(executor.run(_codex_job()))
    assert str(exc.value) == ("configured login machine m-codex could not be read "
                              "(TimeoutError); nothing was launched; "
                              "retry later")
    assert reads == ["m-codex"] * 3 and waits == [1.0, 3.0]
    assert not fake.calls("POST", "/start")


@pytest.mark.parametrize("remaining, read_advance, expected_reads, expected_waits", [
    (0.5, 0.0, 1, [0.5]),
    (1.5, 0.0, 2, [1.0, 0.5]),
    (0.5, 0.5, 1, []),
    (0.0, 0.0, 0, []),
])
def test_login_read_backoff_never_reads_past_deadline(fly_env, monkeypatch, remaining,
                                                      read_advance, expected_reads,
                                                      expected_waits):
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    reads = []
    waits = []
    deadline = clock.now + remaining

    async def read(machine_id):
        reads.append((machine_id, clock.now))
        clock.now += read_advance
        raise httpx.ConnectError("transport unavailable")

    async def sleep(seconds):
        waits.append(seconds)
        clock.now += seconds

    executor.client.get = read
    executor._sleep = sleep
    job = _codex_job()
    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(executor._read_login_machine("m-codex", job, deadline))
    assert str(exc.value) == ("codex run deadline expired while checking machine "
                              "m-codex; nothing was launched; "
                              "the task never launched and is not retried automatically: "
                              f"refile it (run {job.run_id}, machine m-codex)")
    assert len(reads) == expected_reads and all(at < deadline for _, at in reads)
    assert waits == expected_waits
    assert not fake.calls("POST", "/start")


def test_pending_login_read_is_cancelled_at_deadline(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    reads = []
    cancelled = []
    real_wait_for = asyncio.wait_for

    async def pending(machine_id):
        reads.append(machine_id)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(machine_id)
            raise

    async def at_deadline(coro, timeout):
        assert timeout == 2.0
        task = asyncio.create_task(coro)
        await asyncio.sleep(0)
        clock.now += timeout
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        raise asyncio.TimeoutError

    executor.client.get = pending
    monkeypatch.setattr(fly_runner.asyncio, "wait_for", at_deadline)
    job = _codex_job()
    try:
        with pytest.raises(fly_runner.FlyRefusal) as exc:
            asyncio.run(executor._read_login_machine("m-codex", job, clock.now + 2))
    finally:
        monkeypatch.setattr(fly_runner.asyncio, "wait_for", real_wait_for)
    assert str(exc.value) == ("codex run deadline expired while checking machine "
                              "m-codex; nothing was launched; "
                              "the task never launched and is not retried automatically: "
                              f"refile it (run {job.run_id}, machine m-codex)")
    assert reads == cancelled == ["m-codex"]
    assert not fake.calls("POST", "/start")


def test_login_peer_read_recovers_and_launches(fly_env, monkeypatch):
    clock = Clock(start=1_800_000_000.0)
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-peer")
    fake = _codex_fake(monkeypatch)
    fake.machines["m-peer"] = {"id": "m-peer", "state": "stopped", "instance_id": "v1",
                                "config": {"mounts": []}}
    executor, _, _ = make_executor(fake, record={"exit_code": 0}, clock=clock)
    get = executor.client.get
    peer_reads = []
    waits = []

    async def read(machine_id):
        if machine_id == "m-peer":
            peer_reads.append(machine_id)
            if len(peer_reads) == 1:
                raise httpx.ConnectError("private error text")
        return await get(machine_id)

    async def sleep(seconds):
        waits.append(seconds)
        clock.now += seconds

    executor.client.get = read
    executor._sleep = sleep
    assert asyncio.run(executor.run(_codex_job()))[0] == 0
    assert len(peer_reads) == 3 and waits == [1.0]
    assert len(fake.calls("POST", "/start")) == 1


@pytest.mark.parametrize("error", [
    httpx.ConnectError("private error text"),
    httpx.RemoteProtocolError("private error text"),
    httpx.ConnectTimeout("private error text"),
    httpx.ReadTimeout("private error text"),
    httpx.PoolTimeout("private error text"),
    fly_runner.FlyApiError(429, "private error text"),
    fly_runner.FlyApiError(502, "private error text"),
    fly_runner.FlyApiError(503, "private error text"),
    fly_runner.FlyApiError(504, "private error text"),
])
def test_each_transient_login_read_error_is_retried(fly_env, monkeypatch, error):
    clock = Clock(start=1_800_000_000.0)
    executor, _, _ = make_executor(_codex_fake(monkeypatch), clock=clock)
    calls = []
    waits = []

    async def read(machine_id):
        calls.append(machine_id)
        if len(calls) == 1:
            raise error
        return {"id": machine_id}

    async def sleep(seconds):
        waits.append(seconds)
        clock.now += seconds

    executor.client.get = read
    executor._sleep = sleep
    assert asyncio.run(executor._read_login_machine(
        "m-codex", _codex_job(), clock.now + 60)) == {"id": "m-codex"}
    assert calls == ["m-codex", "m-codex"] and waits == [1.0]


def test_exhausted_http_login_reads_name_status_and_machine(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    calls = []
    waits = []

    async def read(machine_id):
        calls.append(machine_id)
        raise fly_runner.FlyApiError(503, "provider text is not for the refusal")

    async def sleep(seconds):
        waits.append(seconds)
        clock.now += seconds

    executor.client.get = read
    executor._sleep = sleep
    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(executor._read_login_machine("m-codex", _codex_job(), clock.now + 60))
    assert str(exc.value) == ("configured login machine m-codex could not be read "
                              "(FlyApiError HTTP 503); nothing was launched; "
                              "retry later")
    assert calls == ["m-codex"] * 3 and waits == [1.0, 3.0]
    assert not fake.calls("POST", "/start")


def test_pause_during_login_read_is_not_retried(fly_env, monkeypatch):
    clock = Clock(start=1_800_000_000.0)
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, clock=clock)
    calls = []

    state = fly_runner.fly_pause.PauseState(paused=True)

    async def read(machine_id):
        calls.append(machine_id)
        raise fly_runner.FlyPausedError(state)

    executor.client.get = read
    with pytest.raises(fly_runner.FlyPaused) as exc:
        asyncio.run(executor._read_login_machine("m-codex", _codex_job(), clock.now + 60))
    assert calls == ["m-codex"]
    assert str(exc.value) == (state.summary() + "; configured login machine m-codex "
                              "read paused; nothing was launched")
    assert not fake.calls("POST", "/start")


@pytest.mark.parametrize("kind, error, transient, before_type", [
    ("invalid", fly_runner.FlyInvalid("machine", "state is missing"), False,
     fly_runner.FlyRefusal),
    ("api_400", fly_runner.FlyApiError(400, "bad request"), False,
     fly_runner.FlyApiError),
    ("api_404", fly_runner.FlyApiError(404, "missing"), False,
     fly_runner.FlyApiError),
    ("api_500", fly_runner.FlyApiError(500, "server error"), False,
     fly_runner.FlyApiError),
    ("api_429", fly_runner.FlyApiError(429, "busy"), True,
     fly_runner.FlyRefusal),
    ("api_502", fly_runner.FlyApiError(502, "gateway"), True,
     fly_runner.FlyRefusal),
    ("api_503", fly_runner.FlyApiError(503, "unavailable"), True,
     fly_runner.FlyRefusal),
    ("api_504", fly_runner.FlyApiError(504, "timeout"), True,
     fly_runner.FlyRefusal),
    ("connect", httpx.ConnectError("connect"), True, fly_runner.FlyRefusal),
    ("remote_protocol", httpx.RemoteProtocolError("protocol"), True,
     fly_runner.FlyRefusal),
    ("connect_timeout", httpx.ConnectTimeout("connect timeout"), True,
     fly_runner.FlyRefusal),
    ("read_timeout", httpx.ReadTimeout("read timeout"), True,
     fly_runner.FlyRefusal),
    ("pool_timeout", httpx.PoolTimeout("pool timeout"), True,
     fly_runner.FlyRefusal),
    ("read_error", httpx.ReadError("read error"), False, httpx.ReadError),
    ("write_timeout", httpx.WriteTimeout("write timeout"), False,
     httpx.WriteTimeout),
    ("http_status", httpx.HTTPStatusError(
        "bad status", request=httpx.Request("GET", "https://example.invalid"),
        response=httpx.Response(400)), False, httpx.HTTPStatusError),
    ("async_timeout", asyncio.TimeoutError(), True, fly_runner.FlyRefusal),
    ("pause", fly_runner.FlyPausedError(fly_runner.fly_pause.PauseState(paused=True)),
     False, fly_runner.FlyPaused),
])
@pytest.mark.parametrize("after_deadline", [False, True], ids=["before", "after"])
def test_login_read_error_deadline_table(fly_env, monkeypatch, kind, error, transient,
                                         before_type, after_deadline):
    clock = Clock()
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, clock=clock)
    deadline = clock.now + 60
    reads = []
    waits = []

    async def read(machine_id):
        reads.append(machine_id)
        if after_deadline:
            clock.now = deadline + 0.001
        raise error

    async def sleep(seconds):
        waits.append(seconds)
        clock.now += seconds

    executor.client.get = read
    executor._sleep = sleep
    original_reader = executor._read_login_machine
    reader_errors = []

    async def observed_reader(machine_id, job, _deadline):
        try:
            return await original_reader(machine_id, job, deadline)
        except Exception as exc:
            reader_errors.append(exc)
            raise

    executor._read_login_machine = observed_reader
    expected_type = fly_runner.FlyLoginReadDeadline if after_deadline else before_type
    reported_type = (fly_runner.FlyLaunchError if not after_deadline and
                     issubclass(before_type, (fly_runner.FlyApiError, httpx.HTTPError))
                     else expected_type)
    with pytest.raises(reported_type) as reported:
        asyncio.run(executor.run(_codex_job()))
    assert type(reported.value) is reported_type
    assert len(reader_errors) == 1
    caught = reader_errors[0]
    assert type(caught) is expected_type
    if after_deadline:
        assert "run deadline expired" in str(caught)
        assert "run deadline expired" in str(reported.value)
        assert len(reads) == 1 and waits == []
    elif transient:
        assert "retry later" in str(caught)
        assert len(reads) == 3 and waits == [1.0, 3.0]
    else:
        assert len(reads) == 1 and waits == []
        if kind in ("api_400", "api_404", "api_500", "read_error", "write_timeout",
                    "http_status"):
            assert caught is error
            assert str(reported.value) == str(error)
            assert not getattr(reported.value, "cooled_until", None)
    assert not fake.calls("POST", "/start")


@pytest.mark.parametrize("offset, deadline_wins", [
    (-0.001, False),
    (0.0, True),
    (0.001, True),
])
def test_login_read_pause_deadline_boundary(fly_env, monkeypatch, offset,
                                            deadline_wins):
    clock = Clock()
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, clock=clock)
    deadline = clock.now + 60
    reads = []

    async def read(machine_id):
        reads.append(machine_id)
        clock.now = deadline + offset
        raise fly_runner.FlyPausedError(
            fly_runner.fly_pause.PauseState(paused=True))

    executor.client.get = read
    expected_type = (fly_runner.FlyLoginReadDeadline if deadline_wins
                     else fly_runner.FlyPaused)
    with pytest.raises(expected_type) as caught:
        asyncio.run(executor._read_login_machine("m-codex", _codex_job(), deadline))
    assert type(caught.value) is expected_type
    assert ("run deadline expired" in str(caught.value)) is deadline_wins
    assert reads == ["m-codex"]
    assert not fake.calls("POST", "/start")


@pytest.mark.parametrize("kind, error, reads_before_error, after_deadline", [
    ("permanent", fly_runner.FlyApiError(400, "bad request"), 1, False),
    ("permanent", fly_runner.FlyApiError(400, "bad request"), 1, True),
    ("exhausted", httpx.ConnectError("connect"), 3, False),
    ("exhausted", httpx.ConnectError("connect"), 3, True),
])
def test_login_read_final_error_deadline_boundary(fly_env, monkeypatch, kind, error,
                                                  reads_before_error, after_deadline):
    clock = Clock()
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, clock=clock)
    deadline = clock.now + 60
    reads = []
    waits = []

    async def read(machine_id):
        reads.append(machine_id)
        if after_deadline and len(reads) == reads_before_error:
            clock.now = deadline + 0.001
        raise error

    async def sleep(seconds):
        waits.append(seconds)
        clock.now += seconds

    executor.client.get = read
    executor._sleep = sleep
    expected_type = (fly_runner.FlyLoginReadDeadline if after_deadline else
                     fly_runner.FlyRefusal if kind == "exhausted" else
                     fly_runner.FlyApiError)
    with pytest.raises(expected_type) as caught:
        asyncio.run(executor._read_login_machine("m-codex", _codex_job(), deadline))
    assert type(caught.value) is expected_type
    assert ("run deadline expired" in str(caught.value)) is after_deadline
    assert len(reads) == reads_before_error
    assert waits == ([1.0, 3.0] if kind == "exhausted" else [])
    assert not fake.calls("POST", "/start")


@pytest.mark.parametrize("offset, deadline_wins", [
    (-0.001, False),
    (0.0, True),
    (0.001, True),
])
def test_login_read_pause_reported_with_deadline_precedence(fly_env, monkeypatch,
                                                             offset, deadline_wins):
    clock = Clock()
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, clock=clock)
    original_reader = executor._read_login_machine
    deadline = None
    reads = []

    async def timed_reader(machine_id, job, read_deadline):
        nonlocal deadline
        deadline = read_deadline
        return await original_reader(machine_id, job, read_deadline)

    async def paused_read(machine_id):
        reads.append(machine_id)
        clock.now = deadline + offset
        raise fly_runner.FlyPausedError(
            fly_runner.fly_pause.PauseState(paused=True))

    executor._read_login_machine = timed_reader
    executor.client.get = paused_read
    expected_type = (fly_runner.FlyLoginReadDeadline if deadline_wins
                     else fly_runner.FlyPaused)
    with pytest.raises(expected_type) as caught:
        asyncio.run(executor.run(_codex_job()))
    assert type(caught.value) is expected_type
    assert ("run deadline expired" in str(caught.value)) is deadline_wins
    assert reads == ["m-codex"]
    assert not fake.calls("POST", "/start")


def _volume_fake(volumes: dict[str, list[str]]) -> FakeFly:
    fake = FakeFly()
    for mid, vols in volumes.items():
        fake.machines[mid] = {"id": mid, "state": "stopped", "instance_id": "v1",
                              "config": {"mounts": [{"volume": v, "path": "/data"}
                                                    for v in vols]}}  # fmt: skip
    return fake


def test_shared_volume_between_two_peers_refuses_the_distinct_selected_machine(
        fly_env, monkeypatch):  # fmt: skip
    # The selected (first free) machine has its own volume; the OTHER two
    # share one. Every pair is checked, so nothing is admitted.
    monkeypatch.delenv("APIS_FLY_CODEX_MACHINE_ID", raising=False)
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_IDS", "m-one,m-two,m-three")
    fake = _volume_fake({"m-one": ["vol-one"], "m-two": ["shared"], "m-three": ["shared"]})
    executor, _, _ = make_executor(fake)
    with pytest.raises(fly_runner.FlyRefusal, match="share a volume.*m-three"):
        asyncio.run(executor.run(_codex_job()))
    assert not fake.calls("POST", "/start")
    assert not fake.calls("POST", "/lease")


def test_shared_volume_across_providers_refuses_a_single_binding(fly_env, monkeypatch):
    # codex has ONE machine (single binding); cursor's machine mounts the
    # same volume. The configured set spans every provider.
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-cursor")
    fake = _volume_fake({"m-codex": ["shared"], "m-cursor": ["shared"]})
    executor, _, _ = make_executor(fake)
    with pytest.raises(fly_runner.FlyRefusal, match="share a volume"):
        asyncio.run(executor.run(_codex_job()))
    assert not fake.calls("POST", "/start")


def test_distinct_volumes_across_three_machines_admit(fly_env, monkeypatch):
    monkeypatch.delenv("APIS_FLY_CODEX_MACHINE_ID", raising=False)
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_IDS", "m-one,m-two,m-three")
    fake = _volume_fake({"m-one": ["v1"], "m-two": ["v2"], "m-three": []})
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "done"})
    asyncio.run(executor.run(_codex_job()))
    assert fake.calls("POST", "/start")


@pytest.mark.parametrize("case, reason", [
    ("absent", "m-two is absent"),
    ("error", "m-two could not be read"),
    ("no_config", "m-two has no readable configuration"),
    ("bad_mounts", "m-two volume mounts are unreadable"),
    ("no_volume", "m-two volume mounts are unreadable"),
    ("other_id", "m-two answered with an unexpected record"),
    ("no_id", "m-two answered with a record with no machine id"),
])
def test_unreadable_peer_record_is_treated_as_shared(fly_env, monkeypatch, case, reason):
    monkeypatch.delenv("APIS_FLY_CODEX_MACHINE_ID", raising=False)
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_IDS", "m-one,m-two")
    fake = _volume_fake({"m-one": ["vol-one"], "m-two": ["vol-two"]})
    executor, _, _ = make_executor(fake)
    real_get = executor.client.get
    peer = {"id": "m-two", "state": "stopped", "instance_id": "v1"}
    answers = {
        "absent": None,
        "no_config": peer,
        "bad_mounts": {**peer, "config": {"mounts": "vol-two"}},
        "no_volume": {**peer, "config": {"mounts": [{"path": "/data"}]}},
        "other_id": {**peer, "id": "m-one", "config": {"mounts": []}},
        # No id is a malformed record, never read as the machine asked for.
        "no_id": {"state": "stopped", "instance_id": "v1", "config": {"mounts": []}},
    }

    async def get(machine_id):
        if machine_id != "m-two":
            return await real_get(machine_id)
        if case == "error":
            raise fly_runner.FlyApiError(500, "boom")
        return answers[case]

    executor.client.get = get
    with pytest.raises(fly_runner.FlyRefusal, match=reason):
        asyncio.run(executor.run(_codex_job()))
    assert not fake.calls("POST", "/start")


def test_login_machine_record_without_an_id_is_refused():
    record = {"state": "stopped", "config": {"mounts": [{"volume": "vol-one"}]}}
    with pytest.raises(fly_runner.FlyRefusal, match="m-one answered with a record with no machine id"):
        fly_runner._login_machine_volumes("m-one", record)


def test_volume_shared_after_the_precheck_is_refused_at_the_claim(fly_env, monkeypatch):
    # The pre-check sees distinct volumes; by the claim's re-read under the
    # lease the peer mounts the same volume. No config is written.
    monkeypatch.delenv("APIS_FLY_CODEX_MACHINE_ID", raising=False)
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_IDS", "m-one,m-two")
    fake = _volume_fake({"m-one": ["vol-one"], "m-two": ["vol-two"]})
    executor, _, _ = make_executor(fake)
    real_get = executor.client.get
    peer_reads = []

    async def get(machine_id):
        answer = await real_get(machine_id)
        if machine_id == "m-two":
            peer_reads.append(machine_id)
            if len(peer_reads) > 1:
                answer["config"]["mounts"] = [{"volume": "vol-one", "path": "/data"}]
        return answer

    executor.client.get = get
    with pytest.raises(fly_runner.FlyRefusal, match="share a volume"):
        asyncio.run(executor.run(_codex_job()))
    assert len(peer_reads) == 2
    assert not fake.stored
    assert not fake.calls("POST", "/start")


def test_unreadable_selected_record_mounts_refuse_a_single_binding():
    with pytest.raises(fly_runner.FlyRefusal, match="m-x volume mounts are unreadable"):
        fly_runner._login_machine_volumes("m-x", {"id": "m-x", "config": {"mounts": [{}]}})
    assert fly_runner._login_machine_volumes("m-x", {"id": "m-x", "config": {}}) == set()


def test_multiple_login_machine_queue_serves_waiting_review_first(fly_env, tmp_path):
    async def go():
        provider, mids = "codex", ("m-one", "m-two")
        locks = [fly_runner._login_lock(provider, tmp_path, mid, legacy=mid == mids[0]) for mid in mids]
        for lock in locks:
            await lock.acquire()
        order = []

        async def waiter(label, review):
            mid, lock = await fly_runner._first_free_login(
                provider, mids, tmp_path, 3, review=review)
            order.append((label, mid))
            lock.release()

        build = asyncio.create_task(waiter("build", False))
        await asyncio.sleep(0.02)
        review = asyncio.create_task(waiter("review", True))
        await asyncio.sleep(0.02)
        locks[0].release()
        await asyncio.wait_for(review, 2)
        await asyncio.wait_for(build, 2)
        locks[1].release()
        assert [label for label, _ in order] == ["review", "build"]

    asyncio.run(go())


class _FairQueueLedger:
    def __init__(self, rows, *, fail=False):
        self.rows = rows
        self.fail = fail

    def queue_snapshot(self, provider, now):
        if self.fail:
            raise fly_runner.FlyLedgerError("queue unavailable")
        return ([row for row in self.rows if row["provider"] == provider
                 and now - row["updated_at"] <= 1200], None)


def _fair_row(run_id, entered, *, review=False, updated=1000):
    return {"run_id": run_id, "provider": "codex", "entered_at": entered,
            "updated_at": updated, "review": review}


def _fair_queue_setup(monkeypatch):
    held = {"run_id": None}
    attempts = []

    async def inline_read(func, *args):
        return func(*args)

    monkeypatch.setattr(fly_runner.asyncio, "to_thread", inline_read)

    class FakeLock:
        _reviews_waiting = 0

        def __init__(self, run_id):
            self.run_id = run_id

        def review_waiting(self):
            return False

        async def _mark_review_waiting(self, loop, deadline):
            return os.open(os.devnull, os.O_RDONLY)

        async def try_acquire(self, *, review=False, respect_review_marker=True):
            attempts.append(self.run_id)
            if held["run_id"] is not None:
                return False
            held["run_id"] = self.run_id
            return True

        def release(self):
            assert held["run_id"] == self.run_id
            held["run_id"] = None

    locks = {}

    def lock_for(provider, lock_dir, machine_id, *, legacy=True):
        return locks.setdefault(held["caller"], FakeLock(held["caller"]))

    monkeypatch.setattr(fly_runner, "_login_lock", lock_for)
    monkeypatch.setattr(fly_runner, "LOGIN_LOCK_POLL_SECONDS", 0.01)
    monkeypatch.setattr(fly_runner, "LOGIN_REVIEW_POLL_SECONDS", 0.01)
    return held, attempts


def test_login_admission_without_ledger_path_and_with_real_drain_marker(
    monkeypatch, tmp_path,
):
    held, attempts = _fair_queue_setup(monkeypatch)
    held["caller"] = "pathless"
    pathless = _FairQueueLedger([_fair_row("pathless", 950)])
    real = fly_runner.FlyLedger(tmp_path / "queue.json", clock=lambda: 1000,
                                 owner=fly_runner.this_process_owner("owner"))
    real.queue_enter("real", "codex", "ent_real", "owner", 950)
    marker = real.path.with_name(real.path.name + ".deploy-drain.json")
    marker.write_text(json.dumps({"written_at": 1000, "target": "new-head"}))
    reports = []

    async def report(line):
        reports.append(line)

    async def go():
        _, lock = await fly_runner._first_free_login(
            "codex", ("machine",), tmp_path / "pathless", 0.2,
            review=False, ledger=pathless, run_id="pathless", clock=lambda: 1000)
        assert attempts == ["pathless"]
        lock.release()

        held["caller"] = "real"
        with pytest.raises(asyncio.TimeoutError):
            await fly_runner._first_free_login(
                "codex", ("machine",), tmp_path / "real", 0.03,
                review=False, ledger=real, run_id="real", clock=lambda: 1000,
                wait_report=report)

    asyncio.run(go())
    assert attempts == ["pathless"]
    assert reports == ["waiting for a deploy to drain"]


@pytest.mark.parametrize("setting,expected_cap,invalid", [
    (None, fly_runner.DEPLOY_DRAIN_MAX_SECONDS, False),
    ("17", 17, False),
    (str(float(fly_runner.DEPLOY_DRAIN_MAX_SECONDS)),
     fly_runner.DEPLOY_DRAIN_MAX_SECONDS, False),
    ("", fly_runner.DEPLOY_DRAIN_MAX_SECONDS, True),
    ("-1", fly_runner.DEPLOY_DRAIN_MAX_SECONDS, True),
    ("0", fly_runner.DEPLOY_DRAIN_MAX_SECONDS, True),
    ("not-a-number", fly_runner.DEPLOY_DRAIN_MAX_SECONDS, True),
    ("inf", fly_runner.DEPLOY_DRAIN_MAX_SECONDS, True),
    ("nan", fly_runner.DEPLOY_DRAIN_MAX_SECONDS, True),
])
def test_deploy_drain_cap_setting_is_bounded_and_invalid_value_is_logged_once(
    monkeypatch, tmp_path, caplog, setting, expected_cap, invalid,
):
    fly_runner._deploy_drain_maximum.cache_clear()
    name = "APIS_FLY_DEPLOY_DRAIN_MAX_SECONDS"
    if setting is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, setting)
    ledger_path = tmp_path / "queue.json"
    marker = ledger_path.with_name(ledger_path.name + ".deploy-drain.json")
    marker.write_text(json.dumps({"written_at": 1000, "target": "new-head"}))

    assert math.isfinite(expected_cap) and expected_cap > 0
    with caplog.at_level(logging.WARNING, logger="apis.fly_runner"):
        assert fly_runner._deploy_drain_active(ledger_path, 1000 + expected_cap - 1)
    assert not fly_runner._deploy_drain_active(ledger_path, 1000 + expected_cap)
    warnings = [record.getMessage() for record in caplog.records
                if name in record.getMessage()]
    if invalid:
        assert len(warnings) == 1
        assert repr(setting) in warnings[0]
    else:
        assert warnings == []


@pytest.mark.parametrize("waiters,expected", [
    ([("build", 900, False), ("review", 950, True)], "review"),
    ([("review", 900, True), ("build", 950, False)], "review"),
    ([("review-later", 950, True), ("review-first", 900, True)], "review-first"),
    ([("build-later", 950, False), ("build-first", 900, False)], "build-first"),
    ([("review-later", 950, True), ("missing", 900, None),
      ("review-first", 925, True)], "missing"),
    ([("review-later", 950, True), ("malformed", 900, "unknown"),
      ("review-first", 925, True)], "malformed"),
], ids=["build-before-review", "review-before-build", "reviews-fifo",
        "builds-fifo", "missing-marker-is-possible-review",
        "malformed-marker-is-possible-review"])
def test_queue_head_prioritizes_reviews_and_preserves_group_fifo(waiters, expected):
    rows = [
        {"run_id": run_id, "entered_at": entered_at,
         **({} if review is None else {"review": review})}
        for run_id, entered_at, review in waiters
    ]
    assert fly_runner._queue_head(rows)["run_id"] == expected


def test_real_ledger_review_waiter_takes_free_login_before_earlier_build(monkeypatch, tmp_path):
    held, attempts = _fair_queue_setup(monkeypatch)
    ledger = fly_runner.FlyLedger(tmp_path / "queue.json", clock=lambda: 1000,
                                  owner=fly_runner.this_process_owner("owner-a"))
    ledger.queue_enter("build", "codex", "ent_build", "owner-a", 900)
    ledger.queue_enter("review", "codex", "ent_review", "owner-a", 950, review=True)

    rows, _ = ledger.queue_snapshot("codex", 1000)
    assert [row["run_id"] for row in rows] == ["build", "review"]
    assert rows[0]["review"] is False
    assert rows[1]["review"] is True

    async def inline_read(func, *args):
        return func(*args)

    monkeypatch.setattr(fly_runner.asyncio, "to_thread", inline_read)

    async def go():
        held["caller"] = "build"
        with pytest.raises(asyncio.TimeoutError):
            await fly_runner._first_free_login(
                "codex", ("machine",), tmp_path / "build", 0.05, review=False,
                ledger=ledger, run_id="build", clock=lambda: 1000)
        assert attempts == []

        held["caller"] = "review"
        machine, review_lock = await fly_runner._first_free_login(
            "codex", ("machine",), tmp_path / "review", 1, review=True,
            ledger=ledger, run_id="review", clock=lambda: 1000)
        assert machine == "machine"
        assert attempts == ["review"]

        review_lock.release()
        ledger.queue_leave("review")
        held["caller"] = "build"
        _, build_lock = await fly_runner._first_free_login(
            "codex", ("machine",), tmp_path / "build", 1, review=False,
            ledger=ledger, run_id="build", clock=lambda: 1000)
        build_lock.release()

    asyncio.run(go())
    assert attempts == ["review", "build"]


@pytest.mark.parametrize("owner_state", ["gone", "dead", "stale"])
def test_abandoned_review_waiter_does_not_block_live_build(monkeypatch, tmp_path,
                                                           owner_state):
    held, attempts = _fair_queue_setup(monkeypatch)
    held["caller"] = "build"
    now = 1000
    ledger = fly_runner.FlyLedger(tmp_path / "queue.json", clock=lambda: now,
                                  owner=fly_runner.this_process_owner("live"))
    ledger.queue_enter("review", "codex", "ent_review", "former", 900, review=True)
    ledger.queue_enter("build", "codex", "ent_build", "live", 950)
    if owner_state != "gone":
        doc = ledger.snapshot(now)
        former = fly_runner.this_process_owner("former")
        if owner_state == "dead":
            former["pid"] = _dead_pid()
        doc["owners"]["former"] = {**former,
                                   "heartbeat": now - 301 if owner_state == "stale" else now}
        ledger._save(doc)

    async def go():
        _, lock = await fly_runner._first_free_login(
            "codex", ("machine",), tmp_path / "build", 0.1, review=False,
            ledger=ledger, run_id="build", clock=lambda: now)
        lock.release()

    asyncio.run(go())
    assert attempts == ["build"]


def test_held_review_marker_without_live_row_does_not_block_free_build(tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "queue.json", clock=lambda: 1000,
                                  owner=fly_runner.this_process_owner("owner"))
    ledger.queue_enter("build", "codex", "ent_build", "owner", 990)
    marker = tmp_path / "fly-login-codex.review-waiting.lock"
    marker_fd = os.open(marker, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(marker_fd, fcntl.LOCK_SH)

    async def go():
        machine, lock = await fly_runner._first_free_login(
            "codex", ("machine",), tmp_path, 0.05, review=False,
            ledger=ledger, run_id="build", clock=lambda: 1000)
        assert machine == "machine"
        lock.release()

    try:
        asyncio.run(go())
    finally:
        os.close(marker_fd)


def test_review_arriving_after_build_queue_read_wins_machine(monkeypatch, tmp_path):
    now = 1000
    ledger = fly_runner.FlyLedger(tmp_path / "queue.json", clock=lambda: now,
                                  owner=fly_runner.this_process_owner("owner"))
    ledger.queue_enter("build", "codex", "ent_build", "owner", 990)
    machine_lock = fly_runner._login_lock("codex", tmp_path, "machine", legacy=True)
    original_try_acquire = machine_lock.try_acquire
    marker_fd = None
    queue_reads = 0
    original_snapshot = ledger.queue_snapshot

    def snapshot(*args):
        nonlocal queue_reads
        queue_reads += 1
        return original_snapshot(*args)

    async def review_arrives(*, review=False, respect_review_marker=True):
        nonlocal marker_fd
        if marker_fd is None:
            assert queue_reads == 1
            ledger.queue_enter("review", "codex", "ent_review", "owner", 995,
                               review=True)
            marker_fd = os.open(machine_lock.review_path,
                                os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(marker_fd, fcntl.LOCK_SH)
        return await original_try_acquire(
            review=review, respect_review_marker=respect_review_marker)

    monkeypatch.setattr(ledger, "queue_snapshot", snapshot)
    monkeypatch.setattr(machine_lock, "try_acquire", review_arrives)

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await fly_runner._first_free_login(
                "codex", ("machine",), tmp_path, 0.05, review=False,
                ledger=ledger, run_id="build", clock=lambda: now)
        assert not machine_lock.locked()
        machine, lock = await fly_runner._first_free_login(
            "codex", ("machine",), tmp_path, 0.1, review=True,
            ledger=ledger, run_id="review", clock=lambda: now)
        assert machine == "machine"
        lock.release()

    try:
        asyncio.run(go())
    finally:
        if marker_fd is not None:
            os.close(marker_fd)


def test_direct_lock_try_acquire_respects_review_marker(tmp_path):
    lock = fly_runner._CrossProcessLoginLock("codex", tmp_path, "machine")
    marker_fd = os.open(lock.review_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(marker_fd, fcntl.LOCK_SH)
    try:
        assert asyncio.run(lock.try_acquire()) is False
        assert not lock.locked()
    finally:
        os.close(marker_fd)
    assert asyncio.run(lock.try_acquire()) is True
    lock.release()


def test_admission_queue_read_failure_releases_machine(monkeypatch, tmp_path):
    now = 1000
    ledger = fly_runner.FlyLedger(tmp_path / "queue.json", clock=lambda: now,
                                  owner=fly_runner.this_process_owner("owner"))
    ledger.queue_enter("build", "codex", "ent_build", "owner", 990)
    original_snapshot = ledger.queue_snapshot
    reads = 0
    reports = []

    def snapshot(*args):
        nonlocal reads
        reads += 1
        if reads >= 2:
            raise OSError("queue unavailable")
        return original_snapshot(*args)

    async def report(message):
        reports.append(message)

    monkeypatch.setattr(ledger, "queue_snapshot", snapshot)

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await fly_runner._first_free_login(
                "codex", ("machine",), tmp_path, 0.05, review=False,
                ledger=ledger, run_id="build", clock=lambda: now,
                wait_report=report)
        lock = fly_runner._login_lock("codex", tmp_path, "machine", legacy=True)
        assert not lock.locked()
        assert not lock.held_elsewhere()

    asyncio.run(go())
    assert reads >= 2
    assert len(reports) == 1
    assert "ledger read failed (OSError)" in reports[0]


@pytest.mark.parametrize("missing", ["silent", "removed"])
def test_review_with_missing_row_reenters_queue(tmp_path, caplog, missing):
    now = 2000
    ledger = fly_runner.FlyLedger(tmp_path / "queue.json", clock=lambda: now,
                                  owner=fly_runner.this_process_owner("owner"))
    ledger.queue_enter("review", "codex", "ent_review", "owner", 0, review=True)
    if missing == "removed":
        ledger.queue_leave("review")
    assert ledger.queue_snapshot("codex", now)[0] == []

    reports = []

    async def report(message):
        reports.append(message)

    async def go():
        machine, lock = await fly_runner._first_free_login(
            "codex", ("machine",), tmp_path, 0.1, review=True,
            ledger=ledger, run_id="review", clock=lambda: now,
            task_id="ent_review", owner="owner", wait_report=report)
        assert machine == "machine"
        assert [row["run_id"] for row in ledger.queue_snapshot("codex", now)[0]] == ["review"]
        lock.release()

    with caplog.at_level(logging.WARNING, logger="apis.fly_runner"):
        asyncio.run(go())
    assert "caller waiter row is absent" not in caplog.text
    assert reports == []


def test_timed_out_review_releases_marker_and_build_can_run(tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "queue.json", clock=lambda: 1000,
                                  owner=fly_runner.this_process_owner("owner"))
    ledger.queue_enter("review", "codex", "ent_review", "owner", 990, review=True)
    ledger.queue_enter("build", "codex", "ent_build", "owner", 995)

    async def go():
        machine_lock = fly_runner._login_lock("codex", tmp_path, "machine", legacy=True)
        await machine_lock.acquire()
        try:
            with pytest.raises(asyncio.TimeoutError):
                await fly_runner._first_free_login(
                    "codex", ("machine",), tmp_path, 0.03, review=True,
                    ledger=ledger, run_id="review", clock=lambda: 1000,
                    task_id="ent_review", owner="owner")
        finally:
            machine_lock.release()
        assert not machine_lock.review_waiting()
        ledger.queue_leave("review")
        _, build_lock = await fly_runner._first_free_login(
            "codex", ("machine",), tmp_path, 0.1, review=False,
            ledger=ledger, run_id="build", clock=lambda: 1000)
        build_lock.release()

    asyncio.run(go())


def test_cross_process_earlier_waiter_wins_when_later_polls_first(monkeypatch, tmp_path):
    held, attempts = _fair_queue_setup(monkeypatch)
    ledger = _FairQueueLedger([_fair_row("early", 900), _fair_row("late", 950)])

    async def go():
        held["caller"] = "late"
        late = asyncio.create_task(fly_runner._first_free_login(
            "codex", ("machine",), tmp_path / "late", 1, review=False,
            ledger=ledger, run_id="late", clock=lambda: 1000))
        await asyncio.sleep(0.03)
        # A distinct lock directory models the other process's local queue.
        held["caller"] = "early"
        machine, early_lock = await fly_runner._first_free_login(
            "codex", ("machine",), tmp_path / "early", 1, review=False,
            ledger=ledger, run_id="early", clock=lambda: 1000)
        assert machine == "machine"
        assert attempts == ["early"]
        ledger.rows = [row for row in ledger.rows if row["run_id"] != "early"]
        early_lock.release()
        _, late_lock = await asyncio.wait_for(late, 1)
        late_lock.release()

    asyncio.run(go())


def test_cross_process_equal_arrival_uses_run_id_when_later_polls_first(monkeypatch, tmp_path):
    held, attempts = _fair_queue_setup(monkeypatch)
    ledger = _FairQueueLedger([_fair_row("a-early", 900), _fair_row("z-late", 900)])

    async def go():
        held["caller"] = "z-late"
        late = asyncio.create_task(fly_runner._first_free_login(
            "codex", ("machine",), tmp_path / "late", 1, review=False,
            ledger=ledger, run_id="z-late", clock=lambda: 1000))
        await asyncio.sleep(0.03)
        assert attempts == []
        held["caller"] = "a-early"
        _, early_lock = await fly_runner._first_free_login(
            "codex", ("machine",), tmp_path / "early", 1, review=False,
            ledger=ledger, run_id="a-early", clock=lambda: 1000)
        assert attempts == ["a-early"]
        ledger.rows = [row for row in ledger.rows if row["run_id"] != "a-early"]
        early_lock.release()
        _, late_lock = await asyncio.wait_for(late, 1)
        late_lock.release()

    asyncio.run(go())
    assert attempts == ["a-early", "z-late"]


@pytest.mark.parametrize("case", ["read_error", "missing_caller"])
def test_cross_process_unknown_queue_state_waits_and_reports(monkeypatch, tmp_path, case):
    held, attempts = _fair_queue_setup(monkeypatch)
    held["caller"] = "current"
    ledger = _FairQueueLedger([] if case == "missing_caller" else
                              [_fair_row("current", 950)], fail=case == "read_error")
    reports = []

    async def report(line):
        reports.append(line)

    async def go():
        pending = asyncio.create_task(fly_runner._first_free_login(
            "codex", ("machine",), tmp_path / case, 1, review=False,
            ledger=ledger, run_id="current", clock=lambda: 1000,
            wait_report=report))
        await asyncio.sleep(0.03)
        assert attempts == []
        assert len(reports) == 1
        assert "queue state unknown" in reports[0]
        assert ("ledger read failed" if case == "read_error" else
                "caller waiter row is absent") in reports[0]
        ledger.fail = False
        ledger.rows = [_fair_row("current", 950)]
        _, lock = await asyncio.wait_for(pending, 1)
        lock.release()

    asyncio.run(go())
    assert attempts == ["current"]


@pytest.mark.parametrize("case", ["read_error", "missing_caller"])
def test_cross_process_unknown_queue_state_expires_without_lock(monkeypatch, tmp_path, case):
    held, attempts = _fair_queue_setup(monkeypatch)
    held["caller"] = "current"
    ledger = _FairQueueLedger([] if case == "missing_caller" else
                              [_fair_row("current", 950)], fail=case == "read_error")
    reports = []

    async def report(line):
        reports.append(line)

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await fly_runner._first_free_login(
                "codex", ("machine",), tmp_path / case, 0.03, review=False,
                ledger=ledger, run_id="current", clock=lambda: 1000,
                wait_report=report)

    asyncio.run(go())
    assert attempts == []
    assert len(reports) == 1
    assert "queue state unknown" in reports[0]
    assert ("ledger read failed" if case == "read_error" else
            "caller waiter row is absent") in reports[0]


@pytest.mark.parametrize("case", ["stale", "review", "legacy_row", "single"])
def test_cross_process_queue_turn_cases(monkeypatch, tmp_path, caplog, case):
    held, attempts = _fair_queue_setup(monkeypatch)
    held["caller"] = "current"
    earlier = _fair_row("earlier", 900, updated=0 if case == "stale" else 1000)
    if case == "legacy_row":
        del earlier["review"]
    if case in ("review", "legacy_row"):
        current = _fair_row("current", 950, review=True)
    else:
        current = _fair_row("current", 950)
    ledger = _FairQueueLedger([earlier, current] if case != "single" else [current])

    async def go():
        acquire = fly_runner._first_free_login(
            "codex", ("machine",), tmp_path / case, 0.2,
            review=case in ("review", "legacy_row"), ledger=ledger, run_id="current",
            clock=lambda: 2001 if case == "stale" else 1000)
        if case == "legacy_row":
            pending = asyncio.create_task(acquire)
            await asyncio.sleep(0.03)
            assert attempts == []
            ledger.rows = [current]
            _, lock = await asyncio.wait_for(pending, 1)
            lock.release()
        else:
            _, lock = await acquire
            lock.release()

    asyncio.run(go())
    assert attempts == ["current"]
    assert "queue state unknown" not in caplog.text


@pytest.mark.parametrize("marker", ["missing", "malformed"])
def test_unreadable_review_marker_keeps_earlier_waiter_at_head(monkeypatch, tmp_path, marker):
    held, attempts = _fair_queue_setup(monkeypatch)
    held["caller"] = "current"
    earlier = _fair_row("earlier", 900)
    if marker == "missing":
        del earlier["review"]
    else:
        earlier["review"] = "unreadable"
    ledger = _FairQueueLedger([earlier, _fair_row("current", 950, review=True)])

    async def go():
        pending = asyncio.create_task(fly_runner._first_free_login(
            "codex", ("machine",), tmp_path, 1, review=True,
            ledger=ledger, run_id="current", clock=lambda: 1000))
        await asyncio.sleep(0.03)
        assert attempts == []
        ledger.rows = [row for row in ledger.rows if row["run_id"] != "earlier"]
        _, lock = await asyncio.wait_for(pending, 1)
        lock.release()

    asyncio.run(go())
    assert attempts == ["current"]


def test_single_and_plural_bindings_share_one_lock_per_machine(fly_env, monkeypatch, tmp_path):
    """A process still bound to one machine and a process bound to a list
    naming it queue on the same file: the busy machine is skipped for the
    free one, and neither binding can take a machine the other holds."""
    provider, plural = "codex", ("m-one", "m-two")

    async def as_other_process(call):
        # Another process: its own lock objects, so only the file excludes.
        with monkeypatch.context() as m:
            m.setattr(fly_runner, "_LOGIN_LOCKS", {})
            m.setattr(fly_runner, "_LOGIN_QUEUES", {})
            m.setattr(fly_runner, "_LOGIN_WAITERS", {})
            return await call()

    async def go():
        _, single = await as_other_process(lambda: fly_runner._first_free_login(
            provider, ("m-one",), tmp_path, 1, review=False))
        mid, lock = await fly_runner._first_free_login(provider, plural, tmp_path, 1, review=False)
        assert mid == "m-two"  # m-one is busy under the single binding
        lock.release()
        single.release()
        mid, lock = await fly_runner._first_free_login(provider, plural, tmp_path, 1, review=False)
        assert mid == "m-one"
        with pytest.raises(asyncio.TimeoutError):
            await as_other_process(lambda: fly_runner._first_free_login(
                provider, ("m-one",), tmp_path, 0.2, review=False))
        lock.release()

    asyncio.run(go())
    assert fly_runner.login_lock_names("codex", "m-one", legacy=True) == (
        "fly-login-codex.lock", "fly-login-codex-m-one.lock")
    assert fly_runner.login_lock_names("codex", "m-two", legacy=False) == (
        "fly-login-codex-m-two.lock",)
    with pytest.raises(ValueError):
        fly_runner.login_lock_names("codex", "", legacy=False)


@pytest.mark.parametrize("value,other,expected", [
    ("m-one,m-one", "", "APIS_FLY_CODEX_MACHINE_IDS"),
    ("m-one,m-two", "m-old", "APIS_FLY_CODEX_MACHINE_ID"),
])
def test_multiple_login_machine_settings_refuse_invalid(fly_env, monkeypatch,
                                                        value, other, expected):
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_IDS", value)
    if other:
        monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", other)
    else:
        monkeypatch.delenv("APIS_FLY_CODEX_MACHINE_ID", raising=False)
    config = fly_runner.FlyConfig.from_env()
    with pytest.raises(fly_runner.FlyConfigInvalid, match=expected):
        config.require_valid_limits()


@pytest.mark.parametrize("cap,expected", [
    ("max_concurrent", "APIS_FLY_MAX_CONCURRENT"),
    ("max_per_day", "APIS_FLY_MAX_MACHINES_PER_DAY"),
])
def test_multiple_login_machines_still_obey_global_caps(fly_env, tmp_path, cap, expected):
    config = fly_runner.FlyConfig.from_env()
    config.login_machines = {"codex": ("m-one", "m-two")}
    assert config.monthly_storage_usd() == 2 * (
        config.login_volume_gb + config.rootfs_gb) * config.storage_gb_month_usd
    setattr(config, cap, 1)
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    ledger.reserve(config, run_id="first", owner="worker", max_run_seconds=60,
                   login=True, machine_id="m-one")
    with pytest.raises(fly_runner.FlyRefusal, match=expected):
        ledger.reserve(config, run_id="second", owner="worker", max_run_seconds=60,
                       login=True, machine_id="m-two")


class RealWait:
    """Restore the client's real wait after a test replaced it."""

    def __init__(self, executor):
        self._real = fly_runner.FlyMachinesClient.wait.__get__(executor.client)

    async def __call__(self, *a, **k):
        return await self._real(*a, **k)


def test_wait_disconnect_destroys_per_job_machine_before_release(fly_env):
    fake = FakeFly()
    executor, _, revoked = make_executor(fake, record={"exit_code": 0, "stdout": "x"})
    executor.client.wait = _async(_disconnect)
    job = _job()
    rc, out, err = asyncio.run(executor.run(job))
    assert rc == 1 and b"error while waiting" in err  # a failed result, not a raise
    assert job.outcome_unknown is True and job.remote_state == "terminated"
    assert fake.calls("POST", "/stop") and fake.calls("DELETE")
    assert fake.machines == {}
    assert executor.ledger.snapshot()["in_flight"] == {}
    assert revoked == [MINTED]


def test_unconfirmed_termination_keeps_the_slot_for_the_reaper(fly_env):
    fake = FakeFly()
    clock = Clock()
    executor, _, revoked = make_executor(fake, record=None, clock=clock)
    executor.client.wait = _async(_disconnect)
    fake.sticky_all = True
    job = _job()
    asyncio.run(executor.run(job))
    assert job.remote_state == "unconfirmed"
    entry = executor.ledger.entry(job.run_id)
    assert entry is not None and entry["unconfirmed"] is True
    assert revoked == [MINTED]
    assert executor.ledger.snapshot(clock.now)["spend_usd"] == 0.0  # not settled yet

    fake.sticky_all = False
    clock.now += 30
    assert job.run_id in asyncio.run(executor.reap())
    assert executor.ledger.entry(job.run_id) is None
    assert executor.ledger.snapshot(clock.now)["spend_usd"] == pytest.approx(
        30 * executor.config.rate_per_second_usd
    )


def test_cancellation_still_terminates_before_release(fly_env):
    fake = FakeFly()
    executor, _, revoked = make_executor(fake, record=None)

    async def go():
        started = asyncio.Event()

        async def hanging_wait(machine_id, **k):
            started.set()
            await asyncio.Event().wait()

        executor.client.wait = hanging_wait
        task = asyncio.create_task(executor.run(_job()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert fake.calls("DELETE") and fake.machines == {}
    assert executor.ledger.snapshot()["in_flight"] == {}
    assert revoked == [MINTED]


def test_login_machine_disconnect_stops_and_unconfirmed_blocks_reuse(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    fake.stop_effective = False  # the stop is never confirmed
    executor, _, revoked = make_executor(fake, record=None)
    executor.client.wait = _async(_disconnect)
    first = _codex_job()
    asyncio.run(executor.run(first))
    assert fake.calls("POST", "/stop")
    entry = executor.ledger.entry(first.run_id)
    assert entry is not None and entry["unconfirmed"] is True
    assert not fly_runner._login_lock("codex", executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines["codex"])[0], legacy=True).locked()

    # The next job may not start on it while the stop is unconfirmed; nothing
    # was sent for it, so that is a plain (definite) launch failure.
    starts_before = len(fake.calls("POST", "/start"))
    with pytest.raises(fly_runner.FlyLaunchError, match="not confirmed stopped"):
        asyncio.run(executor.run(_codex_job()))
    assert len(fake.calls("POST", "/start")) == starts_before
    assert revoked == [MINTED, MINTED]

    # Once the machine stops, the next launch settles the old entry and runs.
    fake.stop_effective = True
    executor.client.wait = RealWait(executor)
    executor._read_result = _async(lambda run_id: complete_record(run_id))
    assert asyncio.run(executor.run(_codex_job()))[0] == 0
    assert executor.ledger.snapshot()["in_flight"] == {}


@pytest.mark.parametrize("stop_effective", [True, False])
def test_login_start_response_lost_is_uncertain_and_owned(fly_env, monkeypatch, stop_effective):
    fake = _codex_fake(monkeypatch)
    fake.start_lost = True  # the machine starts; the response says 500
    fake.stop_effective = stop_effective
    executor, _, revoked = make_executor(fake, record=None)
    job = _codex_job()
    with pytest.raises(fly_runner.FlyUncertainLaunch):
        asyncio.run(executor.run(job))
    assert fake.calls("POST", "/stop")
    assert revoked == [MINTED]
    assert not fly_runner._login_lock("codex", executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines["codex"])[0], legacy=True).locked()
    entry = executor.ledger.entry(job.run_id)
    if stop_effective:
        assert job.remote_state == "terminated"
        assert fake.machines["m-codex"]["state"] == "stopped"
        assert entry is None
        assert fake.machines["m-codex"]["config"]["files"] == []
    else:
        assert job.remote_state == "unconfirmed"
        assert fake.machines["m-codex"]["state"] == "started"
        assert entry is not None and entry["unconfirmed"] is True
        fake.start_lost = False
        with pytest.raises(fly_runner.FlyLaunchError, match="not confirmed stopped"):
            asyncio.run(executor.run(_codex_job()))


def test_create_response_lost_is_uncertain_and_the_machine_is_found_by_run_id(fly_env):
    fake = FakeFly()
    fake.create_mode = "lost"
    executor, _, revoked = make_executor(fake, record=None)
    job = _job()
    with pytest.raises(fly_runner.FlyUncertainLaunch):
        asyncio.run(executor.run(job))
    assert job.remote_state == "terminated"
    assert fake.calls("DELETE") and fake.machines == {}
    assert executor.ledger.snapshot()["in_flight"] == {}
    assert revoked == [MINTED]


@pytest.mark.parametrize("bad", [{"list": "malformed"}, {"list": "object"}, {"list": "null"}])
def test_an_invalid_listing_never_confirms_termination(fly_env, bad):
    fake = FakeFly()
    fake.create_mode = "lost"
    fake.bad = bad
    executor, _, _ = make_executor(fake, record=None)
    job = _job()
    with pytest.raises(fly_runner.FlyUncertainLaunch):
        asyncio.run(executor.run(job))
    assert job.remote_state == "unconfirmed"
    assert executor.ledger.entry(job.run_id)["unconfirmed"] is True
    assert fake.machines  # still there, still owned


@pytest.mark.parametrize("bad", [{"get": "null"}, {"get": "other-id"}])
def test_an_invalid_machine_read_never_confirms_termination(fly_env, bad):
    fake = FakeFly()
    executor, _, _ = make_executor(fake, record=None)
    executor.client.wait = _async(_disconnect)
    fake.sticky_all = True
    fake.bad = bad
    job = _job()
    asyncio.run(executor.run(job))
    assert job.remote_state == "unconfirmed"
    assert executor.ledger.entry(job.run_id)["unconfirmed"] is True


def test_create_response_lost_and_unlisted_keeps_the_slot(fly_env):
    fake = FakeFly()
    fake.create_mode = "lost"
    executor, _, _ = make_executor(fake, record=None)

    async def no_list():
        raise httpx.ConnectError("injected list failure")

    executor.client.list = no_list
    job = _job()
    with pytest.raises(fly_runner.FlyUncertainLaunch):
        asyncio.run(executor.run(job))
    assert executor.ledger.entry(job.run_id)["unconfirmed"] is True


def test_cancellation_during_login_start_settles_the_machine(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    executor, _, revoked = make_executor(fake, record=None)

    async def go():
        entered = asyncio.Event()

        async def hanging_start(machine_id, **kw):
            fake.machines[machine_id]["state"] = "started"
            entered.set()
            await asyncio.Event().wait()

        executor.client.start = hanging_start
        task = asyncio.create_task(executor.run(_codex_job()))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert fake.machines["m-codex"]["state"] == "stopped"
    assert executor.ledger.snapshot()["in_flight"] == {}
    assert not fly_runner._login_lock("codex", executor.config.ledger_path.parent,
        fly_runner.login_machine_ids(executor.config.login_machines["codex"])[0], legacy=True).locked()
    assert revoked == [MINTED]


# ── Recovery: explicit ownership, one settlement path ────────────────────────


def _seed(executor, clock, *, run_id="old-run", machine_id="m-old", max_run=600, owner=None,
          started=None):  # fmt: skip
    executor.ledger.reserve(executor.config, run_id=run_id,
                            owner=owner or executor.instance_id, max_run_seconds=max_run,
                            now=clock.now if started is None else started)  # fmt: skip
    executor.ledger.set_machine(run_id, machine_id)


@pytest.mark.parametrize("listed", [True, False])
def test_reaper_settles_an_overdue_reservation_and_charges_it(fly_env, listed):
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    _seed(executor, clock)
    if listed:
        fake.machines["m-old"] = {"id": "m-old", "state": "started"}
    clock.now += 600 + fly_runner.REAP_GRACE_SECONDS + 1
    assert "old-run" in asyncio.run(executor.reap())
    assert fake.machines == {}
    snap = executor.ledger.snapshot(clock.now)
    assert snap["in_flight"] == {}
    assert snap["spend_usd"] == pytest.approx(600 * executor.config.rate_per_second_usd)
    asyncio.run(executor.reap())  # exactly once
    assert executor.ledger.snapshot(clock.now)["spend_usd"] == pytest.approx(snap["spend_usd"])


def test_reaper_waits_out_the_grace_period_for_this_process(fly_env):
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    _seed(executor, clock)
    fake.machines["m-old"] = {"id": "m-old", "state": "started"}
    clock.now += 600 + fly_runner.REAP_GRACE_SECONDS - 1  # overdue, inside the grace
    assert asyncio.run(executor.reap()) == []
    assert "m-old" in fake.machines


def test_reaper_never_touches_a_live_run_even_past_its_deadline(fly_env):
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock, record={"exit_code": 0, "stdout": "ok"})
    job = _job()

    async def go():
        in_wait = asyncio.Event()
        release = asyncio.Event()
        real = RealWait(executor)

        async def gated_wait(machine_id, **k):
            in_wait.set()
            await release.wait()
            return await real(machine_id, **k)

        executor.client.wait = gated_wait
        task = asyncio.create_task(executor.run(job))
        await in_wait.wait()
        clock.now += 100_000  # far past deadline + grace
        reaped = await executor.reap()
        assert reaped == [] and job.machine_id in fake.machines
        clock.now -= 100_000
        release.set()
        return await task

    assert asyncio.run(go())[0] == 0


def test_reaper_racing_a_concurrent_launch_does_not_touch_its_machine(fly_env):
    """The arch probe: a launch reserves and creates while the reaper runs.
    The reaper must neither destroy the new machine nor charge it."""
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock, record={"exit_code": 0, "stdout": "ok"})
    job = _job()

    async def go():
        creating = asyncio.Event()
        finish_create = asyncio.Event()
        in_wait = asyncio.Event()
        release = asyncio.Event()
        real_create = executor.client.create
        real_wait = RealWait(executor)

        async def slow_create(body):
            creating.set()
            await finish_create.wait()
            return await real_create(body)

        async def gated_wait(machine_id, **k):
            in_wait.set()
            await release.wait()
            return await real_wait(machine_id, **k)

        executor.client.create = slow_create
        executor.client.wait = gated_wait
        run_task = asyncio.create_task(executor.run(job))
        await creating.wait()  # reserved, create in flight
        reap_task = asyncio.create_task(executor.reap())
        await asyncio.sleep(0.01)
        assert not reap_task.done()  # admission is held by the launch
        finish_create.set()
        await in_wait.wait()
        reaped = await reap_task
        assert reaped == []
        assert job.machine_id in fake.machines
        assert executor.ledger.entry(job.run_id) is not None
        assert not fake.calls("DELETE")
        release.set()
        return await run_task

    assert asyncio.run(go())[0] == 0
    assert executor.ledger.snapshot()["in_flight"] == {}


def test_reaper_keeps_the_slot_when_a_delete_ack_is_not_confirmed(fly_env):
    fake = FakeFly()
    fake.sticky_all = True
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock, max_concurrent=1)
    _seed(executor, clock)
    fake.machines["m-old"] = {"id": "m-old", "state": "started"}
    clock.now += 600 + fly_runner.REAP_GRACE_SECONDS + 1
    assert asyncio.run(executor.reap()) == []
    entry = executor.ledger.entry("old-run")
    assert entry is not None and entry["unconfirmed"] is True
    assert executor.ledger.snapshot(clock.now)["spend_usd"] == 0.0
    with pytest.raises(fly_runner.FlyRefusal, match="concurrency"):
        executor.ledger.reserve(executor.config, run_id="next", owner="t", max_run_seconds=60,
                                now=clock.now)  # fmt: skip
    fake.sticky_all = False
    assert "old-run" in asyncio.run(executor.reap())
    executor.ledger.reserve(executor.config, run_id="next", owner="t", max_run_seconds=60,
                            now=clock.now)  # fmt: skip


def test_an_untracked_machine_that_will_not_die_holds_capacity(fly_env):
    """The qa probe: an empty ledger, one running machine nobody accounts for
    that survives stop and delete, and max_concurrent=1. The reaper must own
    it (unconfirmed, counted) so the next job is refused, then settle it once
    it is confirmed gone."""
    fake = FakeFly()
    fake.sticky_all = True
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock, max_concurrent=1)
    fake.machines["m-ghost"] = {"id": "m-ghost", "state": "started",
                                "created_at": "2027-01-15T07:59:00Z"}  # fmt: skip
    assert asyncio.run(executor.reap()) == []
    held = executor.ledger.snapshot(clock.now)["in_flight"]
    assert held["untracked-m-ghost"]["unconfirmed"] is True
    with pytest.raises(fly_runner.FlyRefusal, match="concurrency"):
        executor.ledger.reserve(executor.config, run_id="next", owner="t", max_run_seconds=60,
                                now=clock.now)  # fmt: skip
    fake.sticky_all = False
    assert "untracked-m-ghost" in asyncio.run(executor.reap())
    snap = executor.ledger.snapshot(clock.now)
    assert snap["in_flight"] == {}
    assert snap["spend_usd"] == pytest.approx(60 * executor.config.rate_per_second_usd)


def test_reaped_spend_counts_toward_admission(fly_env):
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    _seed(executor, clock, max_run=1920)
    one = 1920 * executor.config.rate_per_second_usd
    data = executor.ledger._load()
    executor.ledger._roll(data, clock.now)
    data["spend_usd"] = 20.0 - one - one / 2
    executor.ledger._save(_admitted(data))
    clock.now += 1920 + fly_runner.REAP_GRACE_SECONDS + 1
    asyncio.run(executor.reap())
    with pytest.raises(fly_runner.FlyRefusal, match="budget"):
        executor.ledger.reserve(executor.config, run_id="n", owner="t", max_run_seconds=1920,
                                now=clock.now)  # fmt: skip


def test_settle_is_idempotent(fly_env, tmp_path):
    config = fly_runner.FlyConfig.from_env()
    ledger = fly_runner.FlyLedger(tmp_path / "l.json")
    ledger.reserve(config, run_id="a", owner="t", max_run_seconds=100, now=1000.0)
    first = ledger.settle("a", config=config, now=1050.0)
    second = ledger.settle("a", config=config, now=1050.0)
    assert first == pytest.approx(50 * config.rate_per_second_usd) and second == 0.0


# ── Token lifecycle ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("cancels", [1, 2])
def test_token_minted_after_cancellation_is_still_revoked(fly_env, cancels):
    """The mint completes only after the dispatch was cancelled (once or
    repeatedly) and after run() finished: the minting thread revokes it."""
    import threading

    release = threading.Event()
    done = threading.Event()
    fake = FakeFly()

    def slow_mint(repo, prefix):
        release.wait(5)
        return MINTED

    executor, _, revoked = make_executor(fake, mint=slow_mint)
    real_revoke = executor._revoke

    def revoke_and_flag(token):
        real_revoke(token)
        done.set()

    executor._revoke = revoke_and_flag

    async def go():
        task = asyncio.create_task(executor.run(_job()))
        await asyncio.sleep(0.05)  # the mint is in flight in its thread
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await task

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(go())
        assert revoked == []  # run() is over; the mint has not returned yet
        release.set()
        assert done.wait(5)
    finally:
        loop.close()
    assert revoked == [MINTED]
    assert fake.requests == []


@pytest.mark.parametrize("failure", ["refusal", "launch_error", "reconcile_refused", "uncertain"])
def test_token_is_revoked_when_the_job_never_completes(fly_env, monkeypatch, failure):
    if failure == "reconcile_refused":
        fake = _codex_fake(monkeypatch)
        fake.stop_effective = False
        fake.machines["m-codex"]["state"] = "started"
        executor, _, revoked = make_executor(fake)
        executor.ledger.reserve(executor.config, run_id="old", owner="apis-other",
                                max_run_seconds=60, login=True, machine_id="m-codex")  # fmt: skip
        job = _codex_job()
        # Its owner left no liveness record: unknown, never presumed dead, so
        # the machine is busy (a retry-later refusal) rather than reclaimed.
        expected = fly_runner.FlyRefusal
    else:
        fake = FakeFly()
        fake.create_mode = {"launch_error": "refused", "uncertain": "lost"}.get(failure, "ok")
        executor, _, revoked = make_executor(
            fake, **(EXHAUSTING if failure == "refusal" else {})
        )
        job = _job()
        expected = {
            "refusal": fly_runner.FlyRefusal,
            "launch_error": fly_runner.FlyLaunchError,
            "uncertain": fly_runner.FlyUncertainLaunch,
        }[failure]
    with pytest.raises(expected):
        asyncio.run(executor.run(job))
    assert revoked == [MINTED]
    assert job.secrets == {}


# ── Oversized output is never silent ──────────────────────────────────────────


def test_truncated_output_is_flagged_and_marked(fly_env, caplog):
    fake = FakeFly()
    executor, _, _ = make_executor(fake, record={
        "exit_code": 0, "stdout": "tail of report\nGATE_INHERITANCE: clear\n",
        "stdout_truncated": True,
    })  # fmt: skip
    job = _job()
    with caplog.at_level(logging.WARNING):
        rc, out, err = asyncio.run(executor.run(job))
    assert rc == 0
    assert job.stdout_truncated is True
    first_line = out.decode().splitlines()[0]
    assert "output truncated" in first_line and job.run_id in first_line
    assert out.decode().rstrip().endswith("GATE_INHERITANCE: clear")  # verdict still last
    assert b"output truncated" in err
    assert any("output truncated" in r.getMessage() for r in caplog.records
               if r.levelno == logging.WARNING)  # fmt: skip


def test_complete_output_is_not_flagged(fly_env):
    executor, _, _ = make_executor(FakeFly(), record={"exit_code": 0, "stdout": "all\n",
                                                      "stdout_truncated": False})  # fmt: skip
    job = _job()
    rc, out, err = asyncio.run(executor.run(job))
    assert out == b"all\n" and job.stdout_truncated is False


def test_seam_surfaces_truncation_on_the_result_and_harness_event(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    events = []
    monkeypatch.setattr(skill_runner, "_write_harness_event", lambda **kw: events.append(kw))
    executor, _, _ = make_executor(FakeFly(), record={
        "exit_code": 0, "stdout": "GATE_INHERITANCE: clear\n", "stdout_truncated": True,
    })  # fmt: skip
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo", github_token="")
    assert result.ok and result.output_truncated is True
    assert result.stdout.startswith("[fly runner: output truncated")
    final = [e for e in events if e.get("success") == "true"]
    assert final and "stdout_truncated=true" in final[-1]["output_summary"]


# ── Review round 1: in-flight reservations count against the budget ──────────


def test_budget_counts_every_in_flight_reservation(fly_env, tmp_path):
    """The round-1 probe: $19.98 spent, three concurrent 1,920 s runs at the
    default rate and concurrency. Only one may be admitted."""
    config = fly_runner.FlyConfig.from_env()
    assert config.max_concurrent == 3 and config.budget_usd == 20.0
    ledger = fly_runner.FlyLedger(tmp_path / "ledger.json")
    now = 1_800_000_000.0
    data = ledger._load()
    ledger._roll(data, now)
    data["spend_usd"] = 19.98
    ledger._save(data)
    max_run = 1920
    admitted = 0
    for i in range(3):
        try:
            ledger.reserve(config, run_id=f"r{i}", owner="t", max_run_seconds=max_run, now=now)
            admitted += 1
        except fly_runner.FlyRefusal as exc:
            assert "reserved in flight" in str(exc)
    assert admitted == 1
    ledger.settle("r0", config=config, now=now + 60)
    ledger.reserve(config, run_id="r3", owner="t", max_run_seconds=max_run, now=now + 60)


# ── Owner liveness and cross-process coordination (round 4) ─────────────────


def _dead_pid() -> int:
    import subprocess as sp

    proc = sp.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _seed_foreign(executor, clock, *, owner: dict, run_id="their-run", machine_id="m-theirs",
                  max_run=600, heartbeat=None):  # fmt: skip
    """A reservation made by ANOTHER executor, with its liveness record."""
    data = executor.ledger._load()
    executor.ledger._roll(data, clock.now)
    data["in_flight"][run_id] = {
        "run_id": run_id, "owner": owner["id"], "machine_id": machine_id, "login": False,
        "started_at": clock.now, "deadline": clock.now + max_run,
        "max_cost_usd": max_run * executor.config.rate_per_second_usd,
    }  # fmt: skip
    data.setdefault("owners", {})[owner["id"]] = {
        **owner, "heartbeat": clock.now if heartbeat is None else heartbeat,
    }
    executor.ledger._save(_admitted(data))


def _live_owner(oid="apis-live-cli"):
    import os as _os

    record = fly_runner.this_process_owner(oid)
    assert record["pid"] == _os.getpid()
    return record


@pytest.mark.parametrize("case,reaped", [
    ("live_fresh", False),          # a concurrent dispatcher, alive and beating
    ("live_overdue_fresh", False),  # overdue, but its heartbeat is fresh
    ("live_overdue_stale", True),   # overdue AND heartbeat stale beyond the grace
    ("dead_pid", True),             # its process is gone
    ("pid_reused", True),           # its pid now belongs to another process
    ("other_host_fresh", False),    # cannot check another host's pid
    ("other_host_overdue_stale", True),
])  # fmt: skip
def test_another_owner_is_reaped_only_when_provably_dead_or_stale(fly_env, case, reaped):
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    owner = _live_owner()
    heartbeat = clock.now
    if case == "dead_pid":
        owner = {**owner, "pid": _dead_pid()}
    elif case == "pid_reused":
        owner = {**owner, "start": "a-different-start-time"}
    elif case.startswith("other_host"):
        owner = {**owner, "host": "another-host.invalid"}
    _seed_foreign(executor, clock, owner=owner, heartbeat=heartbeat)
    fake.machines["m-theirs"] = {"id": "m-theirs", "state": "started"}
    if "overdue" in case:
        clock.now += 600 + fly_runner.REAP_GRACE_SECONDS + 1
        if case.endswith("fresh"):
            data = executor.ledger._load()
            data["owners"][owner["id"]]["heartbeat"] = clock.now
            executor.ledger._save(_admitted(data))
    result = asyncio.run(executor.reap())
    assert ("their-run" in result) is reaped
    assert ("m-theirs" in fake.machines) is (not reaped)


_HOLDER = r"""
import json, sys, time
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import fly_runner
from pathlib import Path
mode, ledger_path = sys.argv[3], Path(sys.argv[4])
config = fly_runner.FlyConfig(app="x", api_token="", image="", region="")
owner = fly_runner.this_process_owner("apis-other-process")
ledger = fly_runner.FlyLedger(ledger_path, owner=owner)
if mode == "reserve":
    ledger.reserve(config, run_id="their-live-run", owner=owner["id"], max_run_seconds=600)
    ledger.set_machine("their-live-run", "m-their-live")
    print("ready", flush=True)
    sys.stdin.readline()
elif mode == "admission":
    import fcntl
    fh = open(ledger_path.with_name(ledger_path.name + ".admission.lock"), "a+")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    print("ready", flush=True)
    sys.stdin.readline()
"""


def _holder(tmp_path, mode, ledger_path):
    import subprocess as sp

    script = tmp_path / "holder.py"
    script.write_text(_HOLDER)
    proc = sp.Popen(
        [sys.executable, str(script), str(_REPO_ROOT), str(_DAEMON_DIR), mode, str(ledger_path)],
        stdin=sp.PIPE, stdout=sp.PIPE, text=True,
    )  # fmt: skip
    assert proc.stdout.readline().strip() == "ready"
    return proc


def test_two_processes_sharing_a_ledger_never_reap_each_others_live_run(fly_env, tmp_path):
    """A second process (a CLI dispatcher) holds a live reservation in the
    shared ledger. This executor's reaper must leave it alone, and settle it
    only once that process has exited."""
    fake = FakeFly()
    import time as _time

    executor, _, _ = make_executor(fake, clock=_time.time)  # real time: liveness is real
    other = _holder(tmp_path, "reserve", executor.ledger.path)
    try:
        fake.machines["m-their-live"] = {"id": "m-their-live", "state": "started"}
        assert asyncio.run(executor.reap()) == []
        assert "m-their-live" in fake.machines
        assert executor.ledger.entry("their-live-run") is not None
    finally:
        other.stdin.write("done\n")
        other.stdin.flush()
        other.wait(10)
    assert "their-live-run" in asyncio.run(executor.reap())  # its owner is gone now
    assert "m-their-live" not in fake.machines


def test_admission_is_exclusive_across_processes(fly_env, tmp_path):
    executor, _, _ = make_executor(FakeFly())
    other = _holder(tmp_path, "admission", executor.ledger.path)

    async def enter():
        async with executor._admission():
            return True

    try:
        with pytest.raises(asyncio.TimeoutError):
            asyncio.run(asyncio.wait_for(enter(), 0.5))
    finally:
        other.stdin.write("done\n")
        other.stdin.flush()
        other.wait(10)
    assert asyncio.run(asyncio.wait_for(enter(), 5)) is True


def test_login_machine_held_by_a_live_dispatcher_elsewhere_is_busy(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, revoked = make_executor(fake, clock=clock)
    _seed_foreign(executor, clock, owner=_live_owner(), run_id="their-codex-run",
                  machine_id="m-codex")  # fmt: skip
    data = executor.ledger._load()
    data["in_flight"]["their-codex-run"]["login"] = True
    executor.ledger._save(_admitted(data))
    fake.machines["m-codex"]["state"] = "started"
    with pytest.raises(fly_runner.FlyRefusal, match="busy") as exc:
        asyncio.run(executor.run(_codex_job()))
    assert exc.value.cooled_until
    assert not fake.calls("POST", "/start") and not fake.calls("POST", "/stop")
    assert executor.ledger.entry("their-codex-run") is not None
    assert revoked == [MINTED]


def test_this_process_heartbeat_is_recorded_on_every_write(fly_env):
    clock = Clock()
    executor, _, _ = make_executor(FakeFly(), clock=clock)
    executor.ledger.reserve(executor.config, run_id="r", owner=executor.instance_id,
                            max_run_seconds=60, now=clock.now)  # fmt: skip
    rec = executor.ledger._load()["owners"][executor.instance_id]
    assert rec["pid"] and rec["host"] and rec["heartbeat"] == clock.now
    clock.now += 45
    executor.ledger.heartbeat()
    assert executor.ledger._load()["owners"][executor.instance_id]["heartbeat"] == clock.now


# ── Response validation on update, list and run-id termination (round 4) ────


def test_an_update_answered_for_another_machine_aborts_before_start(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake)
    real = fake.handler

    def wrong_update(request):
        response = real(request)
        if request.method == "POST" and request.url.path.endswith("/machines/m-codex"):
            return httpx.Response(200, json={"id": "someone-else", "state": "stopped"})
        return response

    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(wrong_update)
    )
    with pytest.raises(fly_runner.FlyLaunchError, match="invalid Machines API response"):
        asyncio.run(executor.run(_codex_job()))
    assert not fake.calls("POST", "/start")


@pytest.mark.parametrize("bad_listing", [
    [{"id": "m1", "state": "started"}, {"id": "m1", "state": "started"}],  # repeated id
    [{"id": "m1"}],  # no state
    [{"id": "m1", "state": "started", "config": {"metadata": {"ateles_run_id": 7}}}],
    [{"id": "m1", "state": "started", "config": {"metadata": []}}],
])  # fmt: skip
def test_an_invalid_listing_entry_is_rejected(fly_env, bad_listing):
    def handler(request):
        return httpx.Response(200, json=bad_listing)

    config = fly_runner.FlyConfig.from_env()
    client = fly_runner.FlyMachinesClient(config, transport=httpx.MockTransport(handler))
    with pytest.raises(fly_runner.FlyApiError, match="invalid"):
        asyncio.run(client.list())


def test_run_id_termination_is_confirmed_against_a_second_listing(fly_env):
    """A machine that reads back as gone but is still LISTED for the run is
    not confirmed terminated."""
    fake = FakeFly()
    fake.create_mode = "lost"
    executor, _, _ = make_executor(fake, record=None)
    real = fake.handler
    listed_ghost = {}

    def handler(request):
        if request.method == "DELETE":
            mid = request.url.path.rsplit("/", 1)[1]
            listed_ghost[mid] = fake.machines.get(mid)
        response = real(request)
        if request.method == "GET" and request.url.path.endswith("/machines") and listed_ghost:
            ghosts = [m for m in listed_ghost.values() if m]
            return httpx.Response(200, json=list(fake.machines.values()) + ghosts)
        return response

    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(handler)
    )
    job = _job()
    with pytest.raises(fly_runner.FlyUncertainLaunch):
        asyncio.run(executor.run(job))
    assert job.remote_state == "unconfirmed"
    assert executor.ledger.entry(job.run_id)["unconfirmed"] is True


# ── The dispatch layer above the executor (round 4) ──────────────────────────


def test_unknown_outcome_never_fails_over_to_another_provider(fly_env, seam, monkeypatch):
    """Unpinned, two providers, an uncertain launch whose infrastructure
    error text resembles a provider rate limit: exactly one attempt, and the
    original remote identifiers come back."""
    spawned, fake_exec = seam
    monkeypatch.setenv("APIS_HARNESS_PROVIDERS", "claude,codex")
    monkeypatch.setenv("APIS_HARNESS_HEADROOM", '{"claude": 1.0, "codex": 1.0}')
    monkeypatch.setattr(skill_runner, "CODEX_BIN", "/usr/bin/codex-test")
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    fake = FakeFly()
    fake.machines["m-codex"] = {"id": "m-codex", "state": "stopped", "login": True,
                                "instance_id": "v1", "config": {"mounts": []}}  # fmt: skip
    real = fake.handler

    def handler(request):
        response = real(request)
        if request.method == "POST" and request.url.path.endswith("/machines"):
            return httpx.Response(500, json={"error": "rate_limit_error: usage limit reached"})
        if request.method == "POST" and request.url.path.endswith("/start"):
            return httpx.Response(500, json={"error": "rate_limit_error: usage limit reached"})
        return response

    executor, _, _ = make_executor(fake)
    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(handler)
    )
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    import harness_router

    harness_router.reset_state()
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = asyncio.run(skill_runner.run_skill(
            "lanius", "check the gates", role="lanius", runner="fly",
            repository="owner/repo", github_token="",
        ))  # fmt: skip
    assert len(result.attempted_providers) == 1, result.attempted_providers
    assert result.remote_outcome_unknown and result.remote_run_id
    assert not result.ok and spawned == []


@pytest.mark.parametrize("terminates", [True, False])
def test_timeout_keeps_the_remote_run_identity_and_state(fly_env, seam, monkeypatch, terminates):
    spawned, fake_exec = seam
    events = []
    monkeypatch.setattr(skill_runner, "_write_harness_event", lambda **kw: events.append(kw))
    fake = FakeFly()
    fake.wait_status = 408
    fake.sticky_all = not terminates
    clock = Clock()
    executor, _, revoked = make_executor(fake, clock=clock)
    real_wait = executor.client.wait

    async def advancing_wait(machine_id, **k):
        clock.now += 120
        return await real_wait(machine_id, **k)

    executor.client.wait = advancing_wait
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo", github_token="",
                       timeout=60)  # fmt: skip
    state = "terminated" if terminates else "unconfirmed"
    assert not result.ok and "timed out" in result.error
    assert result.remote_outcome_unknown is True
    assert result.remote_run_id and result.remote_machine_state == state
    assert result.remote_run_id in result.error and "Not retried" in result.error
    assert any("fly_outcome=unknown" in e.get("output_summary", "")
               and f"fly_machine_state={state}" in e.get("output_summary", "")
               for e in events)  # fmt: skip
    assert (executor.ledger.snapshot(clock.now)["in_flight"] == {}) is terminates
    assert spawned == [] and revoked == [MINTED]


def test_a_recorded_result_with_unconfirmed_cleanup_keeps_its_remote_fields(
    fly_env, seam, monkeypatch
):
    spawned, fake_exec = seam
    fake = FakeFly()
    fake.sticky_all = True
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "GATE: clear\n"})
    executor.client.wait = _async(lambda *a, **k: "reached")
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo", github_token="")
    assert result.ok  # the task's result is known
    assert result.remote_outcome_unknown is False
    assert result.remote_run_id and result.remote_machine_state == "unconfirmed"


# ── Login-machine release order (round 5) ────────────────────────────────────


def _second_executor(fake, executor, *, owner_id="apis-second-dispatcher", record=None):
    """Another dispatcher on the same ledger file and the same machines, as a
    separate process would have it: its own instance, ledger handle and
    in-process locks."""
    import time as _time

    config = executor.config
    revoked: list[str] = []

    async def _read(run_id):
        return complete_record(run_id, **(record if record is not None
                                          else {"stdout": f"B {run_id}"}))  # fmt: skip

    other = fly_runner.FlyExecutor(
        config,
        client=fly_runner.FlyMachinesClient(config, transport=httpx.MockTransport(fake.handler)),
        ledger=fly_runner.FlyLedger(executor.ledger.path,
                                    owner=fly_runner.this_process_owner(owner_id),
                                    clock=_time.time),  # fmt: skip
        mint=lambda repo, prefix: MINTED,
        revoke=revoked.append,
        read_result=_read,
        clock=_time.time,
    )
    other._last_reap = float("inf")
    return other


def test_old_cleanup_cannot_erase_the_next_dispatchers_login_job(fly_env, monkeypatch):
    """The reviewers' interleaving: A's cleanup is paused at its read while B
    tries to take the same login machine. B must not get in until A has
    stopped, scrubbed, verified and released; B's job config survives and B
    completes with its own result."""
    import time as _time

    fake = _codex_fake(monkeypatch)
    # Defence in depth behind the cross-process login lock: give each
    # dispatcher a lock on its own file, so only the ledger can keep B out.
    lock_dirs = iter(fly_env / f"lockdir-{i}" for i in range(1000))
    monkeypatch.setattr(fly_runner, "_login_lock",
                        lambda provider, lock_dir, machine_id, legacy=True: fly_runner._CrossProcessLoginLock(
                            provider, next(lock_dirs), machine_id, legacy=legacy))  # fmt: skip
    a, _, _ = make_executor(fake, clock=_time.time,
                            record={"exit_code": 0, "stdout": "A done"})  # fmt: skip
    b = _second_executor(fake, a)
    starts: list[str] = []
    real = fake.handler

    def handler(request):
        if request.method == "POST" and request.url.path.endswith("/start"):
            cfg = fake.machines["m-codex"].get("config") or {}
            starts.append(fly_runner._config_run_id(cfg))
        return real(request)

    a.client = fly_runner.FlyMachinesClient(a.config, transport=httpx.MockTransport(handler))
    b.client = fly_runner.FlyMachinesClient(b.config, transport=httpx.MockTransport(handler))
    job_a, job_b = _codex_job(), _codex_job()

    async def go():
        paused = asyncio.Event()
        resume = asyncio.Event()
        real_get = a.client.get
        calls = {"n": 0}

        async def get_paused_in_cleanup(machine_id):
            # A's reads during settlement: pause the scrub's read.
            if job_a.run_id in a._active and fake.machines["m-codex"]["state"] == "stopped":
                calls["n"] += 1
                if calls["n"] == 2:  # terminate's read, then the scrub's read
                    paused.set()
                    await resume.wait()
            return await real_get(machine_id)

        a.client.get = get_paused_in_cleanup
        task_a = asyncio.create_task(a.run(job_a))
        await paused.wait()
        task_b = asyncio.create_task(b.run(job_b))
        await asyncio.sleep(0.3)
        assert b.ledger.entry(job_b.run_id) is None  # B is held at admission
        resume.set()
        return await task_a, await task_b

    (rc_a, out_a, _), (rc_b, out_b, _) = asyncio.run(go())
    assert rc_a == 0 and rc_b == 0
    assert out_b.decode() == f"B {job_b.run_id}"  # B's result is its own run's
    assert starts == [job_a.run_id, job_b.run_id]  # each started with its own job
    assert fake.machines["m-codex"]["config"]["files"] == []  # B cleaned its own up
    assert a.ledger.snapshot()["in_flight"] == {}


_RESERVER = r"""
import fcntl, json, sys, time
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import fly_runner
from pathlib import Path
ledger_path, machine = Path(sys.argv[3]), sys.argv[4]
config = fly_runner.FlyConfig(app="x", api_token="", image="", region="", max_concurrent=10)
owner = fly_runner.this_process_owner("apis-process-b")
ledger = fly_runner.FlyLedger(ledger_path, owner=owner)
lock = ledger_path.with_name(ledger_path.name + ".admission.lock")
seen_a = False
print("ready", flush=True)
deadline = time.time() + 30
while time.time() < deadline:
    if ledger.find_by_machine(machine):
        seen_a = True  # observed without the admission lock
    with open(lock, "a+") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            time.sleep(0.005)
            continue
        try:
            held = ledger.find_by_machine(machine)
            if held:
                seen_a = True
            elif seen_a:
                ledger.reserve(config, run_id="b-run", owner=owner["id"], max_run_seconds=60,
                               login=True, machine_id=machine)
                print(json.dumps({"reserved_at": time.time()}), flush=True)
                break
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    time.sleep(0.005)
"""


def test_a_second_process_reserving_the_instant_a_releases_finds_cleanup_done(
    fly_env, tmp_path, monkeypatch
):
    """Process B polls the shared ledger and reserves the login machine the
    moment A's reservation disappears. Every one of A's cleanup calls must
    already have happened by then."""
    import subprocess as sp
    import time as _time

    fake = _codex_fake(monkeypatch)
    a, _, _ = make_executor(fake, clock=_time.time, record={"exit_code": 0, "stdout": "A"})
    cleanup_times: list[float] = []
    real = fake.handler

    def handler(request):
        is_scrub = (
            request.method == "POST" and request.url.path.endswith("/machines/m-codex")
            and json.loads(request.content)["config"].get("files") == []
        )
        if is_scrub:
            _time.sleep(0.2)  # widen the window an early release would open
        response = real(request)
        if is_scrub or (request.method == "GET" and cleanup_times):
            cleanup_times.append(_time.time())
        return response

    a.client = fly_runner.FlyMachinesClient(a.config, transport=httpx.MockTransport(handler))
    script = tmp_path / "reserver.py"
    script.write_text(_RESERVER)
    proc = sp.Popen([sys.executable, str(script), str(_REPO_ROOT), str(_DAEMON_DIR),
                     str(a.ledger.path), "m-codex"], stdout=sp.PIPE, stderr=sp.PIPE,
                    text=True)  # fmt: skip
    try:
        assert proc.stdout.readline().strip() == "ready"
        assert asyncio.run(a.run(_codex_job()))[0] == 0
        line = proc.stdout.readline().strip()
    finally:
        proc.kill()
        _, b_err = proc.communicate()
    assert line, f"process B never reserved the machine: {b_err[-800:]}"
    reserved_at = json.loads(line)["reserved_at"]
    assert cleanup_times and max(cleanup_times) < reserved_at


def test_cleanup_never_touches_a_config_that_belongs_to_another_run(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    executor.ledger.reserve(executor.config, run_id="old-run", owner=executor.instance_id,
                            max_run_seconds=60, login=True, machine_id="m-codex",
                            now=clock.now)  # fmt: skip
    executor.ledger.mark_unconfirmed("old-run", reason="test")
    newer = {"files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}],
             "env": {"ATELES_RUN_ID": "newer-run"},
             "metadata": {"ateles_run_id": "newer-run"}}  # fmt: skip
    fake.machines["m-codex"]["config"] = newer
    fake.machines["m-codex"]["state"] = "started"  # the newer run is live on it
    # Not this run's machine any more: nothing is touched, and the old
    # reservation stays unconfirmed (reported) rather than claiming success.
    assert asyncio.run(executor._settle("old-run")) is False
    assert fake.machines["m-codex"]["config"] == newer
    assert fake.machines["m-codex"]["state"] == "started"
    assert not [r for r in fake.requests if r.method == "POST"]
    assert executor.ledger.entry("old-run")["unconfirmed"] is True


def test_an_unverified_scrub_keeps_the_login_reservation(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    real = fake.handler

    def scrub_ignored(request):
        if request.method == "POST" and request.url.path.endswith("/machines/m-codex"):
            if json.loads(request.content)["config"].get("files") == []:
                return httpx.Response(200, json={"id": "m-codex", "state": "stopped"})
        return real(request)

    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok"})
    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(scrub_ignored)
    )
    job = _codex_job()
    rc, _, _ = asyncio.run(executor.run(job))
    assert rc == 0 and job.remote_state == "unconfirmed"
    assert executor.ledger.entry(job.run_id)["unconfirmed"] is True
    assert fake.machines["m-codex"]["config"]["files"]  # still there, still owned
    with pytest.raises(fly_runner.FlyLaunchError, match="not confirmed stopped"):
        asyncio.run(executor.run(_codex_job()))


def test_a_definite_start_failure_scrubs_before_it_releases(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    order: list[str] = []
    real = fake.handler

    def handler(request):
        if request.method == "POST" and request.url.path.endswith("/start"):
            return httpx.Response(422, json={"error": "rejected"})
        if request.method == "POST" and request.url.path.endswith("/machines/m-codex"):
            if json.loads(request.content)["config"].get("files") == []:
                order.append("scrub")
        return real(request)

    executor, _, _ = make_executor(fake)
    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(handler)
    )
    real_release = executor.ledger.release

    def release(run_id):
        order.append("release")
        real_release(run_id)

    executor.ledger.release = release
    with pytest.raises(fly_runner.FlyLaunchError):
        asyncio.run(executor.run(_codex_job()))
    assert order == ["scrub", "release"]
    assert fake.machines["m-codex"]["config"]["files"] == []


# ── A refused clean-up update: retried, logged, and settled without a launch ──

FLY_REFUSAL = ("update replacing user: revert stopped flyd: insufficient memory available "
               "to fulfill request")  # fmt: skip


def _refusing_scrub(fake: FakeFly, times: int, on_refuse=None):
    """A handler refusing the first *times* clean-up updates of m-codex with
    412 and Fly's text; *on_refuse* runs as each refusal is answered."""
    real = fake.handler
    seen = {"scrubs": 0}

    def handler(request):
        if request.method == "POST" and request.url.path.endswith("/machines/m-codex"):
            if json.loads(request.content)["config"].get("files") == []:
                seen["scrubs"] += 1
                if seen["scrubs"] <= times:
                    if on_refuse is not None:
                        on_refuse()
                    return httpx.Response(412, json={"error": FLY_REFUSAL})
        return real(request)

    return handler, seen


def _refused_scrub_executor(fake, times, on_refuse=None):
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock, record={"exit_code": 0, "stdout": "ok"})
    handler, seen = _refusing_scrub(fake, times, on_refuse)
    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(handler)
    )
    slept: list[float] = []

    async def sleep(seconds):
        slept.append(seconds)
        clock.now += seconds  # a fake clock: the backoff takes no real time

    executor._sleep = sleep
    return executor, clock, seen, slept


def _in_flight_count(executor, now) -> int:
    scripts = str(_REPO_ROOT / "execution" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import fly_jobs_in_flight

    return fly_jobs_in_flight.count_in_flight(executor.ledger.path, now)


def test_scrub_retries_a_refused_update(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    executor, clock, seen, slept = _refused_scrub_executor(fake, 2)
    job = _codex_job()
    rc, _, _ = asyncio.run(executor.run(job))
    assert rc == 0 and job.remote_state == "terminated"
    assert seen["scrubs"] == 3 and slept == [2.0, 5.0]
    stored = fake.machines["m-codex"]["config"]
    assert stored["files"] == [] and stored["env"] == {}
    assert "ateles_run_id" not in stored.get("metadata", {})
    assert executor.ledger.entry(job.run_id) is None  # settled, not marked
    assert _in_flight_count(executor, clock.now) == 0
    assert "m-codex" not in fake.leases


def test_scrub_gives_up_after_its_bound(fly_env, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    fake = _codex_fake(monkeypatch)
    executor, clock, seen, slept = _refused_scrub_executor(fake, 10_000)
    job = _codex_job()
    rc, _, _ = asyncio.run(executor.run(job))
    assert rc == 0 and job.remote_state == "unconfirmed"
    assert slept == list(fly_runner.SCRUB_RETRY_SECONDS)
    assert seen["scrubs"] == len(fly_runner.SCRUB_RETRY_SECONDS) + 1
    files = fake.machines["m-codex"]["config"]["files"]
    assert files  # still there, still this run's
    entry = executor.ledger.entry(job.run_id)
    assert entry is not None and entry["unconfirmed"] is True
    refusals = [r.getMessage() for r in caplog.records
                if r.levelno == logging.WARNING and "refused the clean-up update" in r.getMessage()]
    assert len(refusals) == seen["scrubs"]
    assert all("status 412" in m and "reason host_memory" in m for m in refusals)
    assert "insufficient memory available" not in caplog.text  # Fly's own words never logged
    text = caplog.text
    for job_file in files:
        assert job_file["raw_value"] not in text
    for leaked in ("raw_value", "guest_path", "ATELES_RUN_ID", MINTED, *FORBIDDEN_VALUES):
        assert leaked not in text


def test_scrub_does_not_overwrite_another_runs_config_on_retry(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    newer = {"files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}],
             "env": {"ATELES_RUN_ID": "newer-run"},
             "metadata": {"ateles_run_id": "newer-run"}}  # fmt: skip

    def another_run_takes_it():
        fake.machines["m-codex"]["config"] = copy.deepcopy(newer)
        fake.machines["m-codex"]["instance_id"] = "v-newer"

    executor, _, seen, slept = _refused_scrub_executor(fake, 1, another_run_takes_it)
    rc, _, _ = asyncio.run(executor.run(_codex_job()))
    assert rc == 0 and slept == [2.0]  # it did retry, from a fresh read
    assert seen["scrubs"] == 1  # and wrote nothing over the other run's config
    assert fake.machines["m-codex"]["config"] == newer


def test_scrub_retry_does_not_hold_admission_while_it_waits(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    executor, _, _, _ = _refused_scrub_executor(fake, 2)
    lock_path = executor.ledger.path.with_name(executor.ledger.path.name + ".admission.lock")
    free: list[bool] = []

    async def sleep(seconds):
        with open(lock_path, "a+") as fh:  # what another dispatcher would take
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                taken = True
            except BlockingIOError:
                taken = False
        free.append(taken and not executor._admission_lock().locked())

    executor._sleep = sleep
    job = _codex_job()
    asyncio.run(executor.run(job))
    assert free == [True, True]
    assert job.remote_state == "terminated"


def _seed_marked_login(executor, clock, *, run_id="ended-run", state="stopped", config=None):
    executor.ledger.reserve(executor.config, run_id=run_id, owner=executor.instance_id,
                            max_run_seconds=600, login=True, machine_id="m-codex",
                            now=clock.now)  # fmt: skip
    executor.ledger.mark_unconfirmed(run_id, reason="termination not confirmed")
    return run_id


def _job_config(run_id):
    return {"mounts": [], "files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}],
            "env": {"ATELES_RUN_ID": run_id}, "metadata": {"ateles_run_id": run_id}}


def test_plural_login_orphan_cleanup_is_per_machine(fly_env):
    fake = FakeFly()
    fake.machines["m-one"] = {"id": "m-one", "state": "stopped", "instance_id": "v1",
                               "config": _job_config("orphan")}
    fake.machines["m-two"] = {"id": "m-two", "state": "stopped", "instance_id": "v1",
                               "config": {"mounts": []}}
    executor, _, _ = make_executor(fake,
                                    login_machines={"codex": ("m-one", "m-two")})
    asyncio.run(executor.settle_marked())
    assert not fly_runner._has_job_config(fake.machines["m-one"]["config"])
    assert fake.machines["m-two"]["config"] == {"mounts": []}
    assert fake.lease_log == [("acquire", "m-one"), ("release", "m-one")]


def test_plural_login_reaper_skips_only_the_locked_machine(fly_env):
    fake = FakeFly()
    for mid in ("m-one", "m-two"):
        fake.machines[mid] = {"id": mid, "state": "stopped", "instance_id": "v1",
                              "config": _job_config("run-" + mid)}
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock,
                                    login_machines={"codex": ("m-one", "m-two")})
    for mid in ("m-one", "m-two"):
        run_id = "run-" + mid
        executor.ledger.reserve(executor.config, run_id=run_id,
                                owner=executor.instance_id, max_run_seconds=600,
                                login=True, machine_id=mid, now=clock.now)
        executor.ledger.mark_unconfirmed(run_id, reason="termination not confirmed")

    async def go():
        lock = fly_runner._login_lock("codex", executor.config.ledger_path.parent, "m-one",
                                     legacy=True)
        await lock.acquire()
        try:
            assert await executor.settle_marked() == ["run-m-two"]
        finally:
            lock.release()

    asyncio.run(go())
    assert executor.ledger.entry("run-m-one") is not None
    assert executor.ledger.entry("run-m-two") is None


def test_periodic_step_settles_a_marked_reservation(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    run_id = _seed_marked_login(executor, clock)
    fake.machines["m-codex"]["config"] = _job_config(run_id)  # the clean-up Fly refused
    assert _in_flight_count(executor, clock.now) == 1
    monkeypatch.setattr(fly_runner, "_EXECUTOR", executor)  # what Apis's sweep reaches
    assert asyncio.run(fly_runner.settle_marked_reservations()) == [run_id]
    assert executor.ledger.entry(run_id) is None
    assert _in_flight_count(executor, clock.now) == 0
    assert fake.machines["m-codex"]["config"]["files"] == []
    assert "m-codex" not in fake.leases  # the cleanup lease went with it
    assert not fake.calls("POST", "/start") and not fake.calls("POST", "/v1/apps/runner-app/machines")


class _SweepDispatcher:
    """Every review step of Apis's sweep pass, doing nothing: only the Fly
    step at the head of the pass has an effect."""

    class config:  # noqa: N801 — mirrors SwarmDispatcher.config
        resume_repositories: list[str] = []

    def __getattr__(self, name):
        async def step(*args, **kwargs):
            return None

        return step


def test_apis_sweep_pass_settles_a_marked_reservation(fly_env, monkeypatch):
    # Drives the real sweep pass in apis.py, not the fly_runner entry point:
    # removing the Fly step from the pass leaves the reservation in flight.
    import apis

    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    run_id = _seed_marked_login(executor, clock)
    fake.machines["m-codex"]["config"] = _job_config(run_id)  # the clean-up Fly refused
    assert _in_flight_count(executor, clock.now) == 1
    monkeypatch.setattr(fly_runner, "_EXECUTOR", executor)
    monkeypatch.setitem(sys.modules, "fly_runner", fly_runner)  # the module apis imports
    asyncio.run(apis.deferred_review_sweep_pass(_SweepDispatcher()))
    assert executor.ledger.entry(run_id) is None
    assert _in_flight_count(executor, clock.now) == 0
    assert fake.machines["m-codex"]["config"]["files"] == []
    assert not fake.calls("POST", "/start")


_FLY_TEXT_MARKER = "zq7-marker"


@pytest.mark.parametrize(("fly_text", "label"), [
    (f"insufficient memory available {_FLY_TEXT_MARKER}", "host_memory"),
    (f"would OVERCOMMIT the host {_FLY_TEXT_MARKER}", "host_memory"),
    (f"current_version mismatch {_FLY_TEXT_MARKER}", "version_conflict"),
    (f"Version changed {_FLY_TEXT_MARKER}", "version_conflict"),
    (f"something else {_FLY_TEXT_MARKER}", "other"),
])
def test_a_refused_scrub_logs_a_reason_label_and_never_flys_text(
        fly_env, monkeypatch, caplog, fly_text, label):  # fmt: skip
    caplog.set_level(logging.DEBUG)
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, record=None)
    fake.machines["m-codex"]["config"] = _job_config("fly-r")
    real = fake.handler

    def handler(request):
        if request.method == "POST" and request.url.path.endswith("/machines/m-codex"):
            return httpx.Response(412, json={"error": fly_text})
        return real(request)

    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(handler)
    )
    assert asyncio.run(executor._scrub_login_machine("m-codex", "fly-r")) is False
    refusals = [r.getMessage() for r in caplog.records
                if "refused the clean-up update" in r.getMessage()]  # fmt: skip
    assert refusals and all(f"status 412, reason {label})" in m for m in refusals)
    assert _FLY_TEXT_MARKER not in caplog.text


@pytest.mark.parametrize("case", ["unreadable", "running", "another_run"])
def test_periodic_step_keeps_a_reservation_it_cannot_prove_clean(fly_env, monkeypatch, case):
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    run_id = _seed_marked_login(executor, clock)
    config = _job_config(run_id)
    if case == "unreadable":
        fake.bad["get"] = "null"
    elif case == "running":
        fake.machines["m-codex"]["state"] = "started"
        fake.stop_effective = False  # it does not stop
    else:
        config = _job_config("another-run")
    fake.machines["m-codex"]["config"] = copy.deepcopy(config)
    assert asyncio.run(executor.settle_marked()) == []
    entry = executor.ledger.entry(run_id)
    assert entry is not None and entry["unconfirmed"] is True
    assert _in_flight_count(executor, clock.now) == 1
    assert fake.machines["m-codex"]["config"] == config


def test_only_vetted_classes_can_be_opted_in(monkeypatch):
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check,build")
    assert fly_runner.runner_classes() == frozenset({"carry_forward_check"})
    assert fly_runner.wants_fly(None, "build") is False
    assert fly_runner.wants_fly(None, "carry_forward_check") is True


def test_api_error_text_never_carries_an_encoded_blob():
    import base64

    blob = base64.b64encode(b"a job file that must never be echoed into a log line").decode()
    err = fly_runner.FlyApiError(400, f"invalid config: files[0].raw_value={blob}")
    assert blob not in str(err) and "[redacted]" in str(err)
    assert err.status == 400


# ── Ownership before any stop (round 6) ──────────────────────────────────────


_LOGIN_HOLDER = r"""
import sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import fly_runner
from pathlib import Path
ledger_path, machine = Path(sys.argv[3]), sys.argv[4]
config = fly_runner.FlyConfig(app="x", api_token="", image="", region="", max_concurrent=10)
owner = fly_runner.this_process_owner("apis-process-b-live")
ledger = fly_runner.FlyLedger(ledger_path, owner=owner)
ledger.reserve(config, run_id="b-live-run", owner=owner["id"], max_run_seconds=600,
               login=True, machine_id=machine)
print("ready", flush=True)
sys.stdin.readline()
"""


def test_settling_an_abandoned_login_reservation_never_stops_another_live_run(
    fly_env, tmp_path, monkeypatch
):
    """Process B (real, live) is running its job on the login machine. A
    holds an abandoned reservation on the same machine (its owner died before
    reconciling). A's reaper must leave B's machine running, its config and
    its reservation untouched, and keep its own reservation unconfirmed."""
    import subprocess as sp
    import time as _time

    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, clock=_time.time)
    b_config = {"files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}],
                "env": {"ATELES_RUN_ID": "b-live-run"},
                "metadata": {"ateles_run_id": "b-live-run"}}  # fmt: skip
    fake.machines["m-codex"].update({"state": "started", "config": dict(b_config)})
    script = tmp_path / "login_holder.py"
    script.write_text(_LOGIN_HOLDER)
    proc = sp.Popen([sys.executable, str(script), str(_REPO_ROOT), str(_DAEMON_DIR),
                     str(executor.ledger.path), "m-codex"], stdin=sp.PIPE, stdout=sp.PIPE,
                    text=True)  # fmt: skip
    try:
        assert proc.stdout.readline().strip() == "ready"
        dead = {**fly_runner.this_process_owner("apis-dead-a"), "pid": _dead_pid()}
        data = executor.ledger._load()
        now = _time.time()
        data["in_flight"]["a-abandoned-run"] = {
            "run_id": "a-abandoned-run", "owner": dead["id"], "machine_id": "m-codex",
            "login": True, "started_at": now, "deadline": now + 600, "max_cost_usd": 0.01,
        }  # fmt: skip
        data.setdefault("owners", {})[dead["id"]] = {**dead, "heartbeat": now}
        executor.ledger._save(_admitted(data))
        reaped = asyncio.run(executor.reap())
        assert reaped == []
        assert fake.machines["m-codex"]["state"] == "started"
        assert fake.machines["m-codex"]["config"] == b_config
        assert not [r for r in fake.requests if r.method in ("POST", "DELETE")]
        assert executor.ledger.entry("b-live-run") is not None
        assert executor.ledger.entry("a-abandoned-run")["unconfirmed"] is True
    finally:
        proc.stdin.write("done\n")
        proc.stdin.flush()
        proc.wait(10)


def test_a_per_job_machine_carrying_another_runs_id_is_never_destroyed(fly_env):
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    _seed(executor, clock)  # this run's reservation names m-old
    fake.machines["m-old"] = {"id": "m-old", "state": "started",
                              "config": {"metadata": {"ateles_run_id": "someone-else"}}}  # fmt: skip
    clock.now += 600 + fly_runner.REAP_GRACE_SECONDS + 1
    assert asyncio.run(executor.reap()) == []
    assert fake.machines["m-old"]["state"] == "started"
    assert not fake.calls("DELETE") and not fake.calls("POST", "/stop")
    assert executor.ledger.entry("old-run")["unconfirmed"] is True


# ── Keep an unknown remote outcome intact end to end (round 6) ──────────────


@pytest.mark.parametrize("answer", [
    httpx.Response(200, json=[1]),
    httpx.Response(200, json={"entities": 1}),
    httpx.Response(200, json={"entities": [1]}),
    httpx.Response(200, content=b"{not json"),
    httpx.Response(503, json={"error": "down"}),
])  # fmt: skip
def test_an_unreadable_result_read_raises_instead_of_reading_as_absent(fly_env, answer):
    transport = httpx.MockTransport(lambda request: answer)
    with pytest.raises(fly_runner.FlyResultUnreadable):
        asyncio.run(fly_runner.read_result_record("r1", transport=transport, attempts=2, delay=0))


def test_a_well_formed_empty_answer_reads_as_absent(fly_env):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"entities": []}))
    assert asyncio.run(fly_runner.read_result_record("r1", transport=transport, attempts=1)) is None


@pytest.mark.parametrize("record", [
    "raise",
    {"exit_code": "0", "stdout": "x"},       # wrong type
    {"exit_code": True},                     # bool is not an exit code
    {"exit_code": 0, "stdout": 7},           # non-text output
    {"exit_code": 0, "run_id": "another"},   # not this run's record
])  # fmt: skip
def test_a_malformed_or_unreadable_record_is_an_unknown_outcome(fly_env, record):
    fake = FakeFly()
    executor, _, _ = make_executor(fake)

    async def read(run_id):
        if record == "raise":
            raise fly_runner.FlyResultUnreadable("synthetic")
        return {"run_id": run_id, **record}

    executor._read_result = read
    job = _job()
    rc, out, err = asyncio.run(executor.run(job))
    assert rc == 1 and job.outcome_unknown is True
    assert b"outcome is unknown" in err


def test_seam_turns_a_malformed_result_into_an_unknown_outcome(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    executor, _, _ = make_executor(FakeFly())

    async def read(run_id):
        raise TypeError("synthetic malformed answer")

    executor._read_result = read
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo", github_token="")
    assert not result.ok and result.remote_outcome_unknown is True
    assert result.remote_run_id and spawned == []


@pytest.mark.parametrize("after_launch", [True, False])
def test_seam_unexpected_errors_after_a_launch_stay_unknown(fly_env, seam, monkeypatch,
                                                            after_launch):  # fmt: skip
    spawned, fake_exec = seam
    executor, _, _ = make_executor(FakeFly())

    async def exploding_run(job):
        job.launch_requested = after_launch
        raise RuntimeError("synthetic failure")

    executor.run = exploding_run
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        if after_launch:
            result = _once(runner="fly", repository="owner/repo", github_token="")
            assert result.remote_outcome_unknown is True and not result.ok
            assert "UNKNOWN outcome" in result.error
        else:
            with pytest.raises(RuntimeError):
                _once(runner="fly", repository="owner/repo", github_token="")
    assert spawned == []


def test_run_id_termination_never_destroys_a_login_machine(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    fake.create_mode = "lost"
    executor, _, _ = make_executor(fake, record=None)
    job = _job()
    fake.machines["m-codex"]["config"] = {"metadata": {"ateles_run_id": job.run_id}}
    with pytest.raises(fly_runner.FlyUncertainLaunch):
        asyncio.run(executor.run(job))
    assert "m-codex" in fake.machines
    deleted = [r.url.path.rsplit("/", 1)[1] for r in fake.calls("DELETE")]
    assert "m-codex" not in deleted


import time  # noqa: E402

# ── Login admission is compare-and-set on the machine's LIVE state (round 7) ─


def _mutations(fake, machine="m-codex"):
    return [r for r in fake.requests if r.method in ("POST", "DELETE")
            and f"/machines/{machine}" in r.url.path]  # fmt: skip


@pytest.mark.parametrize("state,config,why", [
    ("stopped", {"files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}],
                 "env": {"ATELES_RUN_ID": "someone-else"},
                 "metadata": {"ateles_run_id": "someone-else"}}, "another run"),
    ("stopped", {"files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}]},
     "nobody can attribute"),
    ("started", {"mounts": []}, "started"),
    ("started", {"env": {"ATELES_RUN_ID": "someone-else"},
                 "metadata": {"ateles_run_id": "someone-else"}}, "started"),
])  # fmt: skip
def test_login_admission_refuses_a_busy_machine_with_no_ledger_entry(
    fly_env, monkeypatch, state, config, why
):
    """The ledger knows nothing about the machine (lost, unshared, another
    host), but the machine itself is busy: refused, nothing written."""
    fake = _codex_fake(monkeypatch)
    fake.machines["m-codex"].update({"state": state, "config": dict(config)})
    executor, _, revoked = make_executor(fake)
    assert executor.ledger.snapshot()["in_flight"] == {}
    with pytest.raises(fly_runner.FlyRefusal, match="not free") as exc:
        asyncio.run(executor.run(_codex_job()))
    assert why in str(exc.value) and exc.value.cooled_until
    assert _mutations(fake) == []  # no update, start, stop or delete
    assert fake.machines["m-codex"]["config"] == config
    assert fake.machines["m-codex"]["state"] == state
    assert executor.ledger.snapshot()["in_flight"] == {}
    assert revoked == [MINTED]


def test_a_lost_ledger_with_a_busy_machine_is_refused(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    other = {"files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}],
             "env": {"ATELES_RUN_ID": "pre-loss-run"},
             "metadata": {"ateles_run_id": "pre-loss-run"}}  # fmt: skip
    fake.machines["m-codex"].update({"state": "started", "config": dict(other)})
    executor, _, _ = make_executor(fake)
    executor.ledger.path.unlink(missing_ok=True)  # the ledger is gone
    with pytest.raises(fly_runner.FlyRefusal):
        asyncio.run(executor.run(_codex_job()))
    assert _mutations(fake) == [] and fake.machines["m-codex"]["config"] == other


def test_an_unreadable_ledger_writes_nothing_to_the_machine(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake)
    executor.ledger.path.parent.mkdir(parents=True, exist_ok=True)
    executor.ledger.path.write_text("{not json")
    with pytest.raises(fly_runner.FlyRefusal, match="unreadable"):
        asyncio.run(executor.run(_codex_job()))
    assert _mutations(fake) == []


def test_a_clean_stopped_machine_is_admitted_with_a_version_precondition(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    fake.machines["m-codex"]["instance_id"] = "v-before-write"
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok"})
    job = _codex_job()
    assert asyncio.run(executor.run(job))[0] == 0
    first_update = json.loads(next(
        r for r in _mutations(fake) if r.url.path.endswith("/machines/m-codex")
    ).content)
    assert first_update["current_version"] == "v-before-write"
    assert fly_runner._config_run_id(first_update["config"]) == job.run_id


def test_admission_fails_closed_when_the_stored_config_is_not_ours(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    real = fake.handler

    def someone_else_wins(request):
        response = real(request)
        if (request.method == "POST" and request.url.path.endswith("/machines/m-codex")
                and json.loads(request.content)["config"].get("files")):  # fmt: skip
            fake.machines["m-codex"]["config"] = {
                "env": {"ATELES_RUN_ID": "the-winner"}, "metadata": {"ateles_run_id": "the-winner"},
                "files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}],
            }  # fmt: skip
        return response

    executor, _, _ = make_executor(fake)
    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(someone_else_wins)
    )
    with pytest.raises(fly_runner.FlyLaunchError, match="not this run's"):
        asyncio.run(executor.run(_codex_job()))
    assert not fake.calls("POST", "/start")
    assert fly_runner._config_run_id(fake.machines["m-codex"]["config"]) == "the-winner"


class _SharedFly:
    """The FakeFly Machines API served over local HTTP, so separate
    processes act on ONE set of machines."""

    def __init__(self, fake: FakeFly, slow_login_wait: float = 0.0):
        import http.server
        import threading

        self.fake = fake
        lock = threading.Lock()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _serve(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                request = httpx.Request(self.command, f"http://fly.invalid{self.path}",
                                        headers=dict(self.headers), content=body)  # fmt: skip
                if self.command == "GET" and self.path.split("?")[0].endswith("/wait"):
                    time.sleep(slow_login_wait)  # the winner's job keeps the machine busy
                with lock:
                    response = outer.fake.handler(request)
                payload = response.content
                self.send_response(response.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_DELETE = _serve

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self):
        self.server.shutdown()


_CONTENDER = r"""
import asyncio, json, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import fly_runner
from pathlib import Path
api_base, ledger_path, run_id = sys.argv[3], Path(sys.argv[4]), sys.argv[5]
config = fly_runner.FlyConfig(app="runner-app", api_token="t", image="img", region="ams",
                              api_base=api_base, login_machines={"codex": "m-codex"},
                              ledger_path=ledger_path)
job = fly_runner.FlyJob(run_id=run_id, role="lanius", provider="codex", repository="o/r",
                        argv=["codex"], stdin=b"", timeout=60, needs_github=False,
                        neotoma_base_url="https://neotoma.invalid")
async def read(rid):
    return {"run_id": rid, "exit_code": 0, "stdout": rid, "stdout_truncated": False,
            "stderr_tail": "", "wall_ms": 1, "timed_out": False, "refused": "",
            "probe_ok": True}
executor = fly_runner.FlyExecutor(config, read_result=read, mint=lambda r, p: "t",
                                  revoke=lambda t: None)
executor._last_reap = float("inf")
print("ready", flush=True)
sys.stdin.readline()
try:
    rc, out, err = asyncio.run(executor.run(job))
    print(json.dumps({"outcome": "ran", "rc": rc}), flush=True)
except fly_runner.FlyRefusal as exc:
    print(json.dumps({"outcome": "refused", "why": str(exc)}), flush=True)
except Exception as exc:
    print(json.dumps({"outcome": type(exc).__name__, "why": str(exc)}), flush=True)
"""


def test_two_processes_without_a_shared_ledger_only_one_wins_the_machine(fly_env, tmp_path):
    """Two dispatchers in separate processes, each with its OWN ledger (no
    shared reservation, no shared lock), race for one login machine. Both
    pass their ledger checks; the machine's live state lets exactly one in,
    and the other is refused having written nothing."""
    import subprocess as sp

    fake = FakeFly()
    fake.machines["m-codex"] = {"id": "m-codex", "state": "stopped", "login": True,
                                "instance_id": "v1", "config": {"mounts": []}}  # fmt: skip
    # The LEASE alone must decide the race: the double ignores current_version
    # here, since Fly does not document what a mismatch returns.
    fake.enforce_version = False
    shared = _SharedFly(fake, slow_login_wait=1.0)
    script = tmp_path / "contender.py"
    script.write_text(_CONTENDER)
    procs = []
    try:
        for name in ("run-a", "run-b"):
            (tmp_path / name).mkdir()
            procs.append(sp.Popen(
                [sys.executable, str(script), str(_REPO_ROOT), str(_DAEMON_DIR), shared.base,
                 # Separate directories: no shared login lock file either.
                 str(tmp_path / name / "ledger.json"), name],
                stdin=sp.PIPE, stdout=sp.PIPE, text=True,
            ))  # fmt: skip
        for proc in procs:
            assert proc.stdout.readline().strip() == "ready"
        for proc in procs:
            proc.stdin.write("go\n")
            proc.stdin.flush()
        results = {}
        for name, proc in zip(("run-a", "run-b"), procs):
            results[name] = json.loads(proc.stdout.readline())
            proc.wait(20)
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
        shared.close()
    outcomes = sorted(r["outcome"] for r in results.values())
    assert outcomes == ["ran", "refused"], results
    assert sum(1 for kind, _ in fake.lease_log if kind == "acquire") == 1  # one lease holder
    assert fake.leases == {}
    loser = next(n for n, r in results.items() if r["outcome"] == "refused")
    winner = next(n for n, r in results.items() if r["outcome"] == "ran")
    assert loser not in fake.stored  # the loser's job config was never stored
    assert winner in fake.stored
    starts = [r for r in fake.requests if r.method == "POST" and r.url.path.endswith("/start")]
    assert len(starts) == 1


# ── Leases and mandatory versions (round 8) ──────────────────────────────────


def _machine_writes(fake, machine="m-codex"):
    """update, start, stop and delete calls on the machine (lease calls apart)."""
    return [r for r in fake.requests if r.method in ("POST", "DELETE")
            and f"/machines/{machine}" in r.url.path
            and not r.url.path.endswith("/lease")]  # fmt: skip


@pytest.mark.parametrize("damage", ["no_version", "empty_version", "no_config", "null_config"])
def test_an_incompletely_known_login_machine_is_refused_with_no_writes(
    fly_env, monkeypatch, damage
):
    fake = _codex_fake(monkeypatch)
    machine = fake.machines["m-codex"]
    machine["_raw"] = True  # serve the incomplete answer as is
    if damage == "no_version":
        machine.pop("instance_id")
    elif damage == "empty_version":
        machine["instance_id"] = ""
    elif damage == "no_config":
        machine.pop("config")
    else:
        machine["config"] = None
    executor, _, revoked = make_executor(fake)
    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(executor.run(_codex_job()))
    assert str(exc.value) == ("configured login machine m-codex returned an incomplete "
                              "answer (FlyInvalid); nothing was launched; "
                              "retry later")
    assert exc.value.cooled_until
    assert _machine_writes(fake) == [] and fake.lease_log == []
    assert executor.ledger.snapshot()["in_flight"] == {}
    assert revoked == [MINTED]


def test_a_lease_held_elsewhere_means_busy_with_no_writes(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    fake.leases["m-codex"] = {"nonce": "someone-elses-nonce", "description": "other",
                              "expires_at": 4_000_000_000}  # fmt: skip
    executor, _, _ = make_executor(fake)
    with pytest.raises(fly_runner.FlyRefusal, match="lease is held by another") as exc:
        asyncio.run(executor.run(_codex_job()))
    assert exc.value.cooled_until
    assert _machine_writes(fake) == []
    assert fake.leases["m-codex"]["nonce"] == "someone-elses-nonce"  # untouched


@pytest.mark.parametrize("mode", ["error", "no_nonce"])
def test_an_unexpected_lease_answer_is_refused(fly_env, monkeypatch, mode):
    fake = _codex_fake(monkeypatch)
    fake.lease_mode = mode
    executor, _, _ = make_executor(fake)
    with pytest.raises(fly_runner.FlyRefusal, match="lease could not be taken"):
        asyncio.run(executor.run(_codex_job()))
    assert _machine_writes(fake) == []


def test_the_nonce_is_sent_on_every_mutating_call(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok"})
    real_wait = executor.client.wait

    async def wait_leaves_running(machine_id, **k):
        if k.get("timeout_s") == 30:
            return await real_wait(machine_id, **k)
        return "reached"  # the job finished, but the machine still reads started

    executor.client.wait = wait_leaves_running
    asyncio.run(executor.run(_codex_job()))
    writes = _machine_writes(fake)
    kinds = {r.url.path.rsplit("/", 1)[1] for r in writes}
    assert {"m-codex", "start", "stop"} <= kinds  # update, start, stop all happened
    acquire = [r for r in fake.requests if r.method == "POST" and r.url.path.endswith("/lease")]
    assert len(acquire) == 1
    for request in writes + [r for r in fake.requests if r.method == "DELETE"
                             and r.url.path.endswith("/lease")]:  # fmt: skip
        assert request.headers.get("fly-machine-lease-nonce"), request.url.path
    assert fake.leases == {}


def test_an_update_without_the_nonce_on_a_leased_machine_is_rejected(fly_env, monkeypatch):
    """The double behaves as Fly documents."""
    fake = _codex_fake(monkeypatch)
    config = fly_runner.FlyConfig.from_env()
    client = fly_runner.FlyMachinesClient(config, transport=httpx.MockTransport(fake.handler))
    nonce, _ = asyncio.run(client.acquire_lease("m-codex", ttl=60, description="t"))
    with pytest.raises(fly_runner.FlyApiError) as exc:
        asyncio.run(client.update("m-codex", {"config": {}, "skip_launch": True}))
    assert exc.value.status == 409
    asyncio.run(client.update("m-codex", {"config": {}, "skip_launch": True}, nonce=nonce))


def test_the_nonce_never_appears_in_logs_results_events_or_json(
    fly_env, seam, monkeypatch, caplog
):
    spawned, fake_exec = seam
    events = []
    monkeypatch.setattr(skill_runner, "_write_harness_event", lambda **kw: events.append(kw))
    fake = _codex_fake(monkeypatch)
    monkeypatch.setattr(skill_runner, "CODEX_BIN", "/usr/bin/codex-test")
    monkeypatch.setenv("APIS_HARNESS_PROVIDERS", "claude,codex")
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "fine"})
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    caplog.set_level(logging.DEBUG)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = asyncio.run(skill_runner._run_skill_once(
            "lanius", "check", provider="codex", role="lanius", runner="fly",
            repository="owner/repo", github_token="",
        ))  # fmt: skip
    nonces = set(fly_runner._LEASE_NONCES)
    assert nonces, "no lease was taken"
    surfaces = [caplog.text, json.dumps(events, default=str), result.stdout, result.stderr,
                result.error, json.dumps(fly_runner.redact_nonces(str(result)))]  # fmt: skip
    for request in fake.requests:  # the job files sent to the machine
        surfaces.extend(_decoded_files(request))
    for nonce in nonces:
        for text in surfaces:
            assert nonce not in text
    assert fly_runner.redact_nonces(f"x {next(iter(nonces))} y") == "x [lease-nonce] y"


@pytest.mark.parametrize("path", ["success", "failure", "timeout", "cancellation"])
def test_the_lease_is_released_on_every_exit_path(fly_env, monkeypatch, path):
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    record = {"exit_code": 0 if path == "success" else 1, "stdout": "x"}
    executor, _, _ = make_executor(fake, clock=clock, record=record)
    job = _codex_job()

    async def go():
        if path == "timeout":
            real_wait = executor.client.wait

            async def slow(machine_id, **k):
                if k.get("timeout_s") == 30:
                    return await real_wait(machine_id, **k)
                clock.now += 600
                return "timeout"

            executor.client.wait = slow
            with pytest.raises(asyncio.TimeoutError):
                await executor.run(job)
        elif path == "cancellation":
            started = asyncio.Event()

            async def hang(machine_id, **k):
                if k.get("timeout_s") == 30:
                    return "reached"
                started.set()
                await asyncio.Event().wait()

            executor.client.wait = hang
            task = asyncio.create_task(executor.run(job))
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await executor.run(job)

    asyncio.run(go())
    assert fake.leases == {}, path
    assert ("release", "m-codex") in fake.lease_log
    assert executor.ledger.snapshot(clock.now)["in_flight"] == {}


def test_a_lease_whose_release_fails_keeps_the_reservation(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    fake.release_fails = True
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok"})
    job = _codex_job()
    asyncio.run(executor.run(job))
    assert job.remote_state == "unconfirmed"
    entry = executor.ledger.entry(job.run_id)
    assert entry is not None and entry["unconfirmed"] is True
    assert entry["lease_nonce"]  # kept, so a later settlement can release it
    fake.release_fails = False
    assert job.run_id in asyncio.run(executor.reap())
    assert fake.leases == {} and executor.ledger.entry(job.run_id) is None


def test_the_run_deadline_never_outlives_the_lease(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    real = fake.handler

    def short_lease(request):
        response = real(request)
        if request.method == "POST" and request.url.path.endswith("/lease"):
            data = json.loads(response.content)
            data["data"]["expires_at"] = clock.now + 100  # shorter than the run
            return httpx.Response(200, json=data)
        return response

    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(short_lease)
    )
    seen = {}
    real_wait = executor.client.wait

    async def wait(machine_id, **k):
        if k.get("timeout_s") == 30:
            return await real_wait(machine_id, **k)
        seen.setdefault("first_budget", k.get("timeout_s"))
        clock.now += 50
        return "timeout"

    executor.client.wait = wait
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(executor.run(_codex_job()))
    # Deadline = lease expiry - LEASE_SAFETY_SECONDS = 40 s from start.
    assert seen["first_budget"] <= 100 - fly_runner.LEASE_SAFETY_SECONDS
    assert fake.leases == {}  # stopped, cleaned and released at that deadline


# ── Settlement accepts only positive evidence (round 9) ──────────────────────
#
# Parametrised from the validators' own field lists: a field added to
# fly_runner.REQUIRED_FIELDS is tested here without anyone editing this file.

MODES = ("absent", "null", "wrong")


def _field_cases(kind):
    return [(field, mode) for field in fly_runner.REQUIRED_FIELDS[kind] for mode in MODES]


def _settling_run(fake, executor, monkeypatch):
    """A codex login run that completes; ``phase["settling"]`` turns true
    once its result is read, i.e. for settlement's reads only."""
    phase = {"settling": False}

    async def read(run_id):
        phase["settling"] = True
        return complete_record(run_id, stdout="done")

    executor._read_result = read
    return phase


def _assert_kept_with_nonce(executor, job):
    assert job.remote_state == "unconfirmed"
    entry = executor.ledger.entry(job.run_id)
    assert entry is not None, "the reservation was released on incomplete evidence"
    assert entry["unconfirmed"] is True
    assert entry["lease_nonce"], "the nonce must be kept for the reaper"


@pytest.mark.parametrize("field,mode", _field_cases("machine"))
def test_an_incomplete_machine_answer_never_settles(fly_env, monkeypatch, field, mode):
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake)
    phase = _settling_run(fake, executor, monkeypatch)
    fake.corrupt = {"kind": "machine", "field": field, "mode": mode,
                    "when": lambda request: phase["settling"]}  # fmt: skip
    job = _codex_job()
    asyncio.run(executor.run(job))
    _assert_kept_with_nonce(executor, job)
    assert "m-codex" in fake.leases  # the lease is not released either


@pytest.mark.parametrize("mode", ["absent", "null"])
def test_a_missing_config_on_the_cleanup_read_back_never_settles(fly_env, monkeypatch, mode):
    """Finding: the read after the clean-up update had no config."""
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok"})

    def after_cleanup(request):
        return (request.method == "GET" and request.url.path.endswith("/machines/m-codex")
                and bool(fake.stored) and fake.stored[-1] == "")  # fmt: skip

    fake.corrupt = {"kind": "machine", "field": "config", "mode": mode, "when": after_cleanup}
    job = _codex_job()
    asyncio.run(executor.run(job))
    _assert_kept_with_nonce(executor, job)


@pytest.mark.parametrize("field,mode", _field_cases("lease_view"))
def test_an_incomplete_lease_answer_after_a_failed_release_never_settles(
    fly_env, monkeypatch, field, mode
):
    fake = _codex_fake(monkeypatch)
    fake.release_fails = True
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok"})
    fake.corrupt = {"kind": "lease_view", "field": field, "mode": mode}
    job = _codex_job()
    asyncio.run(executor.run(job))
    _assert_kept_with_nonce(executor, job)


def test_an_empty_lease_answer_after_a_failed_release_never_settles(fly_env, monkeypatch):
    """Finding: ``{"data": {}}`` must not read as "another holder"."""
    fake = _codex_fake(monkeypatch)
    fake.release_fails = True
    fake.lease_view_override = {"status": "success", "data": {}}
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok"})
    job = _codex_job()
    asyncio.run(executor.run(job))
    _assert_kept_with_nonce(executor, job)


@pytest.mark.parametrize("view,settles", [
    (None, True),                                                      # explicit 404
    ({"status": "success", "data": {"description": "someone else",
                                    "expires_at": 4_000_000_000}}, True),  # named other
])  # fmt: skip
def test_positive_evidence_after_a_failed_release_settles(fly_env, monkeypatch, view, settles):
    fake = _codex_fake(monkeypatch)
    fake.release_fails = True
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok"})
    job = _codex_job()
    real = fake.handler

    def handler(request):
        if request.method == "GET" and request.url.path.endswith("/lease"):
            if view is None:
                return httpx.Response(404, json={"error": "no lease"})
            return httpx.Response(200, json=view)
        return real(request)

    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(handler)
    )
    asyncio.run(executor.run(job))
    assert (executor.ledger.entry(job.run_id) is None) is settles


@pytest.mark.parametrize("field,mode", _field_cases("list_entry"))
def test_an_incomplete_listing_never_settles_an_uncertain_create(fly_env, field, mode):
    fake = FakeFly()
    fake.create_mode = "lost"
    fake.corrupt = {"kind": "list_entry", "field": field, "mode": mode}
    executor, _, _ = make_executor(fake, record=None)
    job = _job()
    with pytest.raises(fly_runner.FlyUncertainLaunch):
        asyncio.run(executor.run(job))
    assert job.remote_state == "unconfirmed"
    assert executor.ledger.entry(job.run_id)["unconfirmed"] is True
    assert fake.machines  # the machine was not presumed gone


@pytest.mark.parametrize("field,mode", _field_cases("lease_grant"))
def test_an_incomplete_lease_grant_is_refused_with_no_writes(fly_env, monkeypatch, field, mode):
    fake = _codex_fake(monkeypatch)
    fake.corrupt = {"kind": "lease_grant", "field": field, "mode": mode}
    executor, _, _ = make_executor(fake)
    with pytest.raises(fly_runner.FlyRefusal, match="lease could not be taken"):
        asyncio.run(executor.run(_codex_job()))
    assert _machine_writes(fake) == []
    assert executor.ledger.snapshot()["in_flight"] == {}


@pytest.mark.parametrize("field,mode", _field_cases("ledger_entry"))
def test_an_unreadable_reservation_is_never_reaped(fly_env, field, mode):
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    dead = {**fly_runner.this_process_owner("apis-dead"), "pid": _dead_pid(), "heartbeat": 0}
    entry = {"run_id": "r-bad", "owner": dead["id"], "machine_id": "m-old", "login": False,
             "started_at": clock.now - 10_000, "deadline": clock.now - 9_000,
             "max_cost_usd": 0.01}  # fmt: skip
    entry = _corrupt(entry, field, mode)
    data = executor.ledger._load()
    executor.ledger._roll(data, clock.now)
    data["in_flight"]["r-bad"] = entry
    data["owners"][dead["id"]] = dead
    executor.ledger._save(_admitted(data))
    fake.machines["m-old"] = {"id": "m-old", "state": "started"}
    # One unreadable reservation makes the whole ledger INVALID: the reaper
    # does no accounting at all, and admission refuses until it is repaired.
    with pytest.raises(fly_runner.FlyLedgerError, match="r-bad"):
        asyncio.run(executor.reap())
    assert "m-old" in fake.machines and not fake.calls("DELETE")
    assert "r-bad" in json.loads(executor.ledger.path.read_text())["in_flight"]
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair"):
        executor.ledger.reserve(executor.config, run_id="next", owner="t", max_run_seconds=60,
                                now=clock.now)  # fmt: skip


def test_the_reaper_finishes_once_complete_answers_return(fly_env, monkeypatch):
    """Recovery after a later valid answer: the kept reservation, with its
    nonce, is settled and the lease released by the reaper."""
    fake = _codex_fake(monkeypatch)
    fake.release_fails = True
    fake.lease_view_override = {"status": "success", "data": {}}
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok"})
    job = _codex_job()
    asyncio.run(executor.run(job))
    assert executor.ledger.entry(job.run_id)["lease_nonce"]
    fake.release_fails = False
    fake.lease_view_override = None
    assert job.run_id in asyncio.run(executor.reap())
    assert fake.leases == {} and executor.ledger.entry(job.run_id) is None


def test_validator_field_lists_cover_every_decision_field():
    assert set(fly_runner.REQUIRED_FIELDS) == {
        "machine", "list_entry", "lease_view", "lease_grant", "ledger_entry", "ledger",
        "owner_record", "result_record"}
    assert "config" in fly_runner.REQUIRED_FIELDS["machine"]
    assert "description" in fly_runner.REQUIRED_FIELDS["lease_view"]
    for kind, fields in fly_runner.REQUIRED_FIELDS.items():
        for field in fields:
            for mode in MODES:
                sample = {name: _sample(spec) for name, spec in fields.items()}
                with pytest.raises(fly_runner.FlyInvalid):
                    fly_runner.validate(kind, _corrupt(sample, field, mode))
        fly_runner.validate(kind, {name: _sample(spec) for name, spec in fields.items()})


def _sample(spec):
    return {fly_runner.NONEMPTY_STR: "x", fly_runner.STRING: "x", fly_runner.OBJECT: {},
            fly_runner.NUMBER: 1.0, fly_runner.INTEGER: 1, fly_runner.COUNT: 1, fly_runner.POSITIVE_INT: 4242,
            fly_runner.BOOLEAN: False, fly_runner.MONTH: "2026-10",
            fly_runner.DAY: "2026-10-14"}[spec]  # fmt: skip


def test_runner_probe_treats_an_unreadable_path_as_reachable(monkeypatch, tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "fly_run_job_r9", _REPO_ROOT / "deploy" / "fly-runner" / "run_job.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["fly_run_job_r9"] = module
    spec.loader.exec_module(module)

    def broken(*a, **k):
        raise OSError("cannot tell")

    monkeypatch.setattr(module.os, "access", broken)
    (tmp_path / "f").write_text("x")
    assert module._readable(tmp_path / "f") is True
    monkeypatch.setattr(module.os, "geteuid", lambda: 0)
    import pwd

    monkeypatch.setattr(pwd, "getpwnam", lambda name: (_ for _ in ()).throw(KeyError(name)))
    with pytest.raises(RuntimeError, match="unprivileged"):
        module.child_identity("agent")


# ── Accounting, results and liveness: every field validated (round 10) ───────


@pytest.mark.parametrize("field,mode", _field_cases("ledger"))
def test_an_incomplete_ledger_refuses_every_launch_and_never_resets(fly_env, field, mode):
    """An exhausted ledger whose period marker or counter is absent, null or
    the wrong type must not read as a new period: no launch, no reset."""
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    month = datetime.fromtimestamp(clock.now, tz=timezone.utc).strftime("%Y-%m")
    day = datetime.fromtimestamp(clock.now, tz=timezone.utc).strftime("%Y-%m-%d")
    exhausted = {"month": month, "day": day, "spend_usd": 19.999, "launches_today": 50,
                 "local_fallbacks": 0, "in_flight": {}, "owners": {}}  # fmt: skip
    damaged = _corrupt(exhausted, field, mode)
    executor.ledger.path.parent.mkdir(parents=True, exist_ok=True)
    executor.ledger.path.write_text(json.dumps(damaged))
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair") as exc:
        asyncio.run(executor.run(_job()))
    assert exc.value.cooled_until == ""  # waiting does not fix it
    assert fake.requests == []
    assert json.loads(executor.ledger.path.read_text()) == damaged  # never reset


@pytest.mark.parametrize("marker", ["month", "day"])
@pytest.mark.parametrize("value", ["", "2026-13", "not-a-date", "2026-10-14T00:00"])
def test_a_malformed_period_marker_is_refused(fly_env, tmp_path, marker, value):
    config = fly_runner.FlyConfig.from_env()
    path = tmp_path / "l.json"
    data = {"month": "2027-01", "day": "2027-01-15", "spend_usd": 19.9, "launches_today": 49,
            "local_fallbacks": 0, "in_flight": {}, "owners": {}, marker: value}  # fmt: skip
    path.write_text(json.dumps(data))
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair"):
        fly_runner.FlyLedger(path).reserve(config, run_id="r", owner="t", max_run_seconds=60,
                                           now=1_800_000_000)  # fmt: skip


def test_a_genuine_rollover_resets_the_period(fly_env, tmp_path):
    config = fly_runner.FlyConfig.from_env()
    path = tmp_path / "l.json"
    path.write_text(json.dumps({"month": "2026-12", "day": "2026-12-31", "spend_usd": 19.99,
                                "launches_today": 50, "local_fallbacks": 0, "in_flight": {},
                                "owners": {}}))  # fmt: skip
    ledger = fly_runner.FlyLedger(path)
    ledger.reserve(config, run_id="r", owner="t", max_run_seconds=60, now=1_800_000_000)
    data = json.loads(path.read_text())
    assert data["month"] == "2027-01" and data["launches_today"] == 1
    assert data["spend_usd"] == 0.0


@pytest.mark.parametrize("field,mode", _field_cases("result_record"))
def test_an_incomplete_result_record_is_an_unknown_outcome(fly_env, field, mode):
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    record = _corrupt(complete_record("placeholder", stdout="looks fine"), field, mode)

    async def read(run_id):
        if "run_id" in record and record["run_id"] == "placeholder":
            return {**record, "run_id": run_id}
        return record

    executor._read_result = read
    job = _job()
    rc, out, err = asyncio.run(executor.run(job))
    assert rc == 1 and job.outcome_unknown is True
    assert b"outcome is unknown" in err and b"looks fine" not in out


@pytest.mark.parametrize("field,mode", _field_cases("owner_record"))
def test_an_incomplete_owner_record_never_proves_death(fly_env, field, mode):
    """A dead owner whose liveness record is incomplete: nothing about it is
    known, so its reservation is not reclaimed (it stays reserved)."""
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    dead = {**fly_runner.this_process_owner("apis-dead-owner"), "pid": _dead_pid(),
            "heartbeat": clock.now}  # fmt: skip
    record = _corrupt(dead, field, mode)
    data = executor.ledger._load()
    executor.ledger._roll(data, clock.now)
    data["in_flight"]["their-run"] = {
        "run_id": "their-run", "owner": "apis-dead-owner", "machine_id": "m-theirs",
        "login": False, "started_at": clock.now, "deadline": clock.now + 600,
        "max_cost_usd": 0.01,
    }  # fmt: skip
    data["owners"]["apis-dead-owner"] = record
    executor.ledger._save(_admitted(data))
    fake.machines["m-theirs"] = {"id": "m-theirs", "state": "started"}
    with pytest.raises(fly_runner.FlyLedgerError, match="apis-dead-owner"):
        asyncio.run(executor.reap())  # an unreadable owner record: no accounting
    assert "m-theirs" in fake.machines
    assert "their-run" in json.loads(executor.ledger.path.read_text())["in_flight"]


@pytest.mark.parametrize("pid", [0, -1, 1, True, 12.5, "4242"])
def test_a_pid_that_is_not_a_real_process_id_proves_nothing(fly_env, pid):
    record = {"id": "x", "pid": pid, "host": __import__("socket").gethostname(),
              "start": "some start", "heartbeat": 1.0}  # fmt: skip
    assert fly_runner.owner_provably_dead(record) is False


def test_a_running_process_is_never_reported_dead_when_its_start_is_unreadable(monkeypatch):
    import os as _os
    import subprocess as _sp

    monkeypatch.setattr(fly_runner.Path, "exists", lambda self: False)  # no /proc

    def empty_ps(*a, **k):
        return _sp.CompletedProcess(a, 0, stdout="", stderr="")

    monkeypatch.setattr(fly_runner.subprocess, "run", empty_ps)
    assert fly_runner.process_start_token(_os.getpid()) == ""  # alive, start unknown
    record = {"id": "x", "pid": _os.getpid(), "host": __import__("socket").gethostname(),
              "start": "recorded", "heartbeat": 1.0}  # fmt: skip
    assert fly_runner.owner_provably_dead(record) is False


@pytest.mark.parametrize("field", ["spend_usd", "launches_today", "local_fallbacks"])
def test_a_negative_ledger_counter_is_refused_not_trusted(fly_env, tmp_path, field):
    """A negative spend or launch count would widen the caps: refused."""
    config = fly_runner.FlyConfig.from_env()
    path = tmp_path / "l.json"
    month = datetime.fromtimestamp(1_800_000_000, tz=timezone.utc).strftime("%Y-%m")
    day = datetime.fromtimestamp(1_800_000_000, tz=timezone.utc).strftime("%Y-%m-%d")
    data = {"month": month, "day": day, "spend_usd": 19.9, "launches_today": 49,
            "local_fallbacks": 0, "in_flight": {}, "owners": {}, field: -100}  # fmt: skip
    path.write_text(json.dumps(data))
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair"):
        fly_runner.FlyLedger(path).reserve(config, run_id="r", owner="t", max_run_seconds=60,
                                           now=1_800_000_000)  # fmt: skip
    assert json.loads(path.read_text()) == data



# ── Cost, capacity and time limits: one strict loader (round 11) ─────────────

_LIMIT_ENVS = [lim.env for lim in fly_runner.LIMITS]


def _above(limit):
    return str(int(limit.high) * 10 + 1)


_BAD_SETTING_VALUES = {
    "empty": lambda lim: "",
    "blank": lambda lim: "   ",
    "text": lambda lim: "twenty",
    "negative": lambda lim: "-5",
    "zero": lambda lim: "0",
    "nan": lambda lim: "NaN",
    "nan-spaced": lambda lim: " nan ",
    "infinity": lambda lim: "inf",
    "infinity-word": lambda lim: "Infinity",
    "exponent": lambda lim: "1e3",
    "underscore": lambda lim: "1_0",
    "non-ascii-digits": lambda lim: "\uff12\uff10",
    "above-upper-bound": _above,
}


@pytest.mark.parametrize("bad", sorted(_BAD_SETTING_VALUES))
@pytest.mark.parametrize("name", _LIMIT_ENVS)
def test_an_invalid_limit_setting_refuses_every_launch(fly_env, monkeypatch, name, bad):
    limit = next(lim for lim in fly_runner.LIMITS if lim.env == name)
    job = _job()  # built while the settings were valid
    monkeypatch.setenv(name, _BAD_SETTING_VALUES[bad](limit))
    fake = FakeFly()
    executor, minted, _ = make_executor(fake)
    assert any(p.startswith(name + " ") for p in executor.config.limit_problems())
    with pytest.raises(fly_runner.FlyConfigInvalid, match=name) as exc:
        _job()  # build_job refuses: Fly is disabled
    assert exc.value.cooled_until == ""  # waiting does not fix it
    with pytest.raises(fly_runner.FlyConfigInvalid, match=name):
        asyncio.run(executor.run(job))  # and so does admission
    assert fake.requests == [] and minted == []
    assert not executor.ledger.path.exists()  # nothing reserved or written


@pytest.mark.parametrize("name", _LIMIT_ENVS)
def test_an_unset_limit_uses_its_documented_default(fly_env, monkeypatch, name):
    monkeypatch.delenv(name, raising=False)
    limit = next(lim for lim in fly_runner.LIMITS if lim.env == name)
    config = fly_runner.FlyConfig.from_env()
    assert config.limit_problems() == []
    assert getattr(config, limit.attr) == pytest.approx(limit.default / limit.scale)
    assert limit.low <= limit.default <= limit.high  # the default is bound-checked


def test_every_limit_is_finite_bounded_above_zero_and_has_a_default_or_is_required():
    for limit in (*fly_runner.LIMITS, *fly_runner.FIXED_LIMITS):
        assert 0 < limit.low < limit.high < float("inf"), limit
        assert limit.default is None or limit.low <= limit.default <= limit.high, limit


def test_valid_limit_settings_are_admitted(fly_env, monkeypatch):
    for name, value in {"APIS_FLY_MONTHLY_BUDGET_USD": "25", "APIS_FLY_MAX_MACHINES_PER_DAY": "40",
                        "APIS_FLY_MAX_CONCURRENT": "2", "APIS_FLY_QUEUE_MAX_WAIT_SECONDS": "600",
                        "APIS_FLY_RATE_PER_HOUR_USD": "0.05",
                        "APIS_FLY_STORAGE_GB_MONTH_USD": " 0.2 "}.items():  # fmt: skip
        monkeypatch.setenv(name, value)
    fake = FakeFly()
    executor, _, _ = make_executor(fake, record={"stdout": "ok"})
    assert executor.config.limit_problems() == []
    assert executor.config.budget_usd == 25.0 and executor.config.max_per_day == 40
    assert executor.config.rate_per_second_usd == pytest.approx(0.05 / 3600)
    rc, out, _ = asyncio.run(executor.run(_job()))
    assert rc == 0 and b"ok" in out and fake.requests


_BAD_FIELD_VALUES = [math.nan, math.inf, -math.inf, -1, 0, 10**9, True, "20", None]


@pytest.mark.parametrize("value", _BAD_FIELD_VALUES, ids=repr)
@pytest.mark.parametrize("limit", [*fly_runner.LIMITS, *fly_runner.FIXED_LIMITS],
                         ids=lambda lim: lim.attr)  # fmt: skip
def test_a_directly_constructed_config_with_an_invalid_limit_refuses(fly_env, tmp_path,
                                                                     limit, value):  # fmt: skip
    job = _job()
    fake = FakeFly()
    executor, minted, _ = make_executor(fake, **{limit.attr: value})
    with pytest.raises(fly_runner.FlyConfigInvalid, match=limit.env):
        asyncio.run(executor.run(job))
    with pytest.raises(fly_runner.FlyConfigInvalid, match=limit.env):
        fly_runner.FlyLedger(tmp_path / "l.json").reserve(
            executor.config, run_id="r", owner="t", max_run_seconds=60, now=1_800_000_000)
    assert fake.requests == [] and minted == [] and not (tmp_path / "l.json").exists()


@pytest.mark.parametrize("attr", ["budget_usd", "rate_per_second_usd", "storage_gb_month_usd",
                                  "max_per_day", "max_concurrent"])  # fmt: skip
def test_cap_comparisons_refuse_on_nan_even_without_the_settings_check(fly_env, tmp_path,
                                                                       monkeypatch, attr):  # fmt: skip
    """Defence in depth: every cap comparison is written so NaN fails it."""
    monkeypatch.setattr(fly_runner.FlyConfig, "require_valid_limits", lambda self: None)
    config = fly_runner.FlyConfig.from_env()
    config.login_machines = {"codex": "mc"}  # storage counts
    setattr(config, attr, math.nan)
    with pytest.raises(fly_runner.FlyRefusal):
        fly_runner.FlyLedger(tmp_path / "l.json").reserve(
            config, run_id="r", owner="t", max_run_seconds=60, now=1_800_000_000)
    assert not (tmp_path / "l.json").exists()


@pytest.mark.parametrize("timeout", [0, -60, math.nan, math.inf, 10**9, True, "60"], ids=repr)
def test_a_dispatch_timeout_out_of_bounds_is_refused(fly_env, timeout):
    with pytest.raises(fly_runner.FlyConfigInvalid, match="timeout"):
        _job(timeout=timeout)


def test_an_invalid_limit_is_a_refusal_never_a_local_fallback(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    monkeypatch.setenv("APIS_FLY_MONTHLY_BUDGET_USD", "NaN")
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    assert executor.config.local_fallback  # fallback is on, and still not used
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        opted = _once(action_class="carry_forward_check", model="m", repository="owner/repo",
                      github_token="t-local")  # fmt: skip
        forced = _once(runner="fly", repository="owner/repo", github_token="")
    for result in (opted, forced):
        assert not result.ok and "APIS_FLY_MONTHLY_BUDGET_USD" in result.error
    assert spawned == [] and fake.requests == []


def test_the_startup_check_logs_an_invalid_limit(fly_env, monkeypatch, caplog):
    monkeypatch.setenv("APIS_FLY_MAX_CONCURRENT", "-1")
    with caplog.at_level("ERROR", logger="apis.fly_runner"):
        problems = fly_runner.log_limit_check()
    assert problems and "APIS_FLY_MAX_CONCURRENT" in caplog.text


def test_the_watchdog_never_crashes_on_an_invalid_queue_wait():
    from task_watchdog import stall_seconds

    base = {"APIS_DISPATCH_TIMEOUT": "1800", "APIS_STALL_SECONDS": "60",
            "APIS_FLY_RUNNER_CLASSES": "carry_forward_check"}  # fmt: skip
    valid = stall_seconds({**base, "APIS_FLY_QUEUE_MAX_WAIT_SECONDS": "900",
                           "APIS_FLY_BUILD_QUEUE_MAX_WAIT_SECONDS": "900"})
    for bad in ("NaN", "-5", "abc", "1e9", ""):
        assert stall_seconds({**base, "APIS_FLY_QUEUE_MAX_WAIT_SECONDS": bad,
                              "APIS_FLY_BUILD_QUEUE_MAX_WAIT_SECONDS": "900"}) == valid - 900 - 300 - 120


def test_invalid_build_queue_limit_refuses_before_delivery_token(fly_env, monkeypatch):
    from test_fly_dispatch_timeout import _delivery_job
    job = _delivery_job()
    monkeypatch.setenv("APIS_FLY_BUILD_QUEUE_MAX_WAIT_SECONDS", "0")
    fake = FakeFly()
    executor, minted, _ = make_executor(fake)
    with pytest.raises(fly_runner.FlyConfigInvalid,
                       match="APIS_FLY_BUILD_QUEUE_MAX_WAIT_SECONDS"):
        asyncio.run(executor.run(job))
    assert minted == [] and fake.requests == []


# ── Ledger values arriving from disk ─────────────────────────────────────────


def _ledger_now(clock_now=1_800_000_000):
    when = datetime.fromtimestamp(clock_now, tz=timezone.utc)
    return when.strftime("%Y-%m"), when.strftime("%Y-%m-%d")


@pytest.mark.parametrize("marker,value", [
    ("month", "\uff12\uff10\uff12\uff17-01"),
    ("month", "\u0662\u0660\u0662\u0667-01"),
    ("day", "2027-02-31"),                         # not a calendar day
    ("day", "2027-01-15 "),                        # trailing space
    ("month", "2099-01"),                          # a later period than now
    ("day", "2099-01-01"),
], ids=["non-ascii-1", "non-ascii-2", "feb-31", "trailing-space", "future-month", "future-day"])
def test_a_non_canonical_or_future_period_marker_is_refused_not_reset(fly_env, tmp_path,
                                                                       marker, value):  # fmt: skip
    config = fly_runner.FlyConfig.from_env()
    month, day = _ledger_now()
    data = {"month": month, "day": day, "spend_usd": 100.0, "launches_today": 0,
            "local_fallbacks": 0, "in_flight": {}, "owners": {}, marker: value}  # fmt: skip
    path = tmp_path / "l.json"
    path.write_text(json.dumps(data))
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair"):
        fly_runner.FlyLedger(path).reserve(config, run_id="r", owner="t", max_run_seconds=60,
                                           now=1_800_000_000)  # fmt: skip
    assert json.loads(path.read_text()) == data


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity", "1e400", "1" + "0" * 400],
                         ids=["nan", "inf", "-inf", "float-overflow", "huge-int"])
def test_a_non_finite_or_huge_ledger_number_is_refused(fly_env, tmp_path, raw):
    config = fly_runner.FlyConfig.from_env()
    month, day = _ledger_now()
    text = ('{"month": "%s", "day": "%s", "spend_usd": %s, "launches_today": 0, '
            '"local_fallbacks": 0, "in_flight": {}, "owners": {}}') % (month, day, raw)
    path = tmp_path / "l.json"
    path.write_text(text)
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair"):
        fly_runner.FlyLedger(path).reserve(config, run_id="r", owner="t", max_run_seconds=60,
                                           now=1_800_000_000)  # fmt: skip
    assert path.read_text() == text


def test_a_reservation_whose_window_ends_before_it_starts_is_charged_in_full():
    entry = {"run_id": "r", "owner": "o", "started_at": 1000.0, "deadline": 10.0,
             "max_cost_usd": 0.0, "login": False}  # fmt: skip
    charged = fly_runner._charged_seconds(entry, 5000.0)
    assert charged == fly_runner.DISPATCH_TIMEOUT_DEFAULT + fly_runner.APIS_DEADLINE_GRACE_SECONDS


@pytest.mark.parametrize("value", [math.nan, math.inf, -1.0, True, "soon"], ids=repr)
def test_a_reservation_with_an_unreadable_lease_expiry_is_invalid(value):
    entry = {"run_id": "r", "owner": "o", "started_at": 1.0, "deadline": 2.0,
             "max_cost_usd": 0.1, "login": True, "lease_expires": value}  # fmt: skip
    with pytest.raises(fly_runner.FlyInvalid):
        fly_runner.validate("ledger_entry", entry)


@pytest.mark.parametrize("value", [math.nan, math.inf, -5.0, 10**400], ids=repr)
@pytest.mark.parametrize("kind", ["lease_grant", "lease_view"])
def test_a_machines_api_time_that_is_not_finite_is_invalid(kind, value):
    data = {"nonce": "n", "description": "d", "expires_at": value}
    with pytest.raises(fly_runner.FlyInvalid):
        fly_runner.validate(kind, {k: data[k] for k in fly_runner.REQUIRED_FIELDS[kind]})


def test_a_charge_that_is_not_finite_keeps_the_reservation(fly_env, tmp_path):
    config = fly_runner.FlyConfig.from_env()
    ledger = fly_runner.FlyLedger(tmp_path / "l.json")
    ledger.reserve(config, run_id="r", owner="t", max_run_seconds=60, now=1_800_000_000)
    before = (tmp_path / "l.json").read_text()
    config.rate_per_second_usd = math.nan
    with pytest.raises(fly_runner.FlyLedgerError):
        ledger.settle("r", config=config, now=1_800_000_030)
    assert (tmp_path / "l.json").read_text() == before  # still reserved, nothing charged


def test_the_ledger_never_writes_a_non_finite_number(tmp_path):
    ledger = fly_runner.FlyLedger(tmp_path / "l.json")
    data = ledger._load()
    ledger._roll(data, 1_800_000_000)
    data["spend_usd"] = math.nan
    with pytest.raises(fly_runner.FlyLedgerError, match="non-finite"):
        ledger._save(_admitted(data))
    assert not (tmp_path / "l.json").exists()


def test_an_untracked_machine_created_in_the_future_is_charged_the_whole_window(fly_env):
    """A creation time later than now would charge nothing: it is unreadable."""
    fake = FakeFly()
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock)
    fake.machines["m-ghost"] = {"id": "m-ghost", "state": "started",
                                "created_at": "2099-01-01T00:00:00Z"}  # fmt: skip
    assert "untracked-m-ghost" in asyncio.run(executor.reap())
    window = fly_runner.DISPATCH_TIMEOUT_DEFAULT + fly_runner.APIS_DEADLINE_GRACE_SECONDS
    spend = executor.ledger.snapshot(clock.now)["spend_usd"]
    assert spend == pytest.approx(window * executor.config.rate_per_second_usd)


def test_a_clock_that_reads_before_the_start_charges_the_whole_window():
    entry = {"run_id": "r", "owner": "o", "started_at": 1000.0, "deadline": 1300.0,
             "max_cost_usd": 0.1, "login": False}  # fmt: skip
    assert fly_runner._charged_seconds(entry, 900.0) == 300.0
    assert fly_runner._charged_seconds(entry, 1100.0) == 100.0
    assert fly_runner._charged_seconds(entry, math.nan) == 300.0



# ── Admission reads ONE validated snapshot (round 12) ────────────────────────

_NOW = 1_800_000_000  # 2027-01-15 UTC


def _valid_ledger(config, now=_NOW):
    """A ledger admission accepts: two held reservations, owners, counters."""
    month, day = _ledger_now(now)
    rate = config.rate_per_second_usd
    entries = {
        rid: {"run_id": rid, "owner": "o1", "machine_id": f"m-{rid}", "login": False,
              "started_at": now - 100.0, "deadline": now - 100.0 + window,
              "max_cost_usd": window * rate}
        for rid, window in (("r1", 600.0), ("r2", 1920.0))
    }  # fmt: skip
    owner = {"id": "o1", "pid": 4242, "host": "h", "start": "s", "heartbeat": float(now)}
    return {"month": month, "day": day, "spend_usd": 1.0, "launches_today": 2,
            "local_fallbacks": 0, "in_flight": entries, "owners": {"o1": owner}}  # fmt: skip


@pytest.mark.parametrize("cost", [-1, 10**13, "unknown", None, 0.0, 1e-9], ids=repr)
def test_admission_refuses_a_held_reservation_whose_cost_it_cannot_trust(fly_env, tmp_path,
                                                                         cost):  # fmt: skip
    """The same untrustworthy reservation refuses admission; a correct one is
    counted in full (control). An unreadable one also stops recovery from
    settling or releasing anything; one that is readable but too low for
    its window (e.g. after a rate rise) still lets recovery free capacity,
    and only admission waits."""
    config = fly_runner.FlyConfig.from_env()
    config.budget_usd = 0.1
    rate = config.rate_per_second_usd
    data = _valid_ledger(config)
    data["spend_usd"] = 0.0
    long = data["in_flight"]["r2"]
    long["deadline"] = long["started_at"] + 21_720
    long["max_cost_usd"] = 21_720 * rate
    path = tmp_path / "l.json"
    ledger = fly_runner.FlyLedger(path, clock=lambda: _NOW)
    # Control: the correct cost is counted and the run does not fit.
    path.write_text(json.dumps(data))
    with pytest.raises(fly_runner.FlyRefusal, match="budget"):
        ledger.reserve(config, run_id="new", owner="t", max_run_seconds=1920, now=_NOW)
    # The same state with a cost that cannot be trusted: refused as invalid.
    long["max_cost_usd"] = cost
    path.write_text(json.dumps(data))
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair"):
        ledger.reserve(config, run_id="new", owner="t", max_run_seconds=1920, now=_NOW)
    assert json.loads(path.read_text()) == data
    if not isinstance(cost, float):
        # Recovery on the same state: nothing is settled or released.
        with pytest.raises(fly_runner.FlyLedgerError):
            ledger.settle("r1", config=config, now=_NOW)
        with pytest.raises(fly_runner.FlyLedgerError):
            ledger.release("r1")
        assert json.loads(path.read_text()) == data
    else:
        ledger.release("r1")  # frees capacity; the low reservation stays held
        assert set(json.loads(path.read_text())["in_flight"]) == {"r2"}


def test_a_valid_ledger_admits_within_its_caps(fly_env, tmp_path):
    config = fly_runner.FlyConfig.from_env()
    path = tmp_path / "l.json"
    path.write_text(json.dumps(_valid_ledger(config)))
    ledger = fly_runner.FlyLedger(path, clock=lambda: _NOW)
    ledger.reserve(config, run_id="new", owner="t", max_run_seconds=600, now=_NOW)
    after = json.loads(path.read_text())
    assert set(after["in_flight"]) == {"r1", "r2", "new"} and after["launches_today"] == 3


@pytest.mark.parametrize("change", ["launch-count-below-today", "cost-below-window",
                                    "key-names-another-run", "owner-key-mismatch"])  # fmt: skip
def test_a_stored_total_that_disagrees_with_the_reservations_refuses(fly_env, tmp_path, change):
    config = fly_runner.FlyConfig.from_env()
    data = _valid_ledger(config)
    if change == "launch-count-below-today":
        data["launches_today"] = 1
    elif change == "cost-below-window":
        data["in_flight"]["r1"]["max_cost_usd"] *= 0.5
    elif change == "key-names-another-run":
        data["in_flight"]["r1"]["run_id"] = "r9"
    else:
        data["owners"]["o1"]["id"] = "o9"
    path = tmp_path / "l.json"
    path.write_text(json.dumps(data))
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair"):
        fly_runner.FlyLedger(path, clock=lambda: _NOW).reserve(
            config, run_id="new", owner="t", max_run_seconds=600, now=_NOW)
    assert json.loads(path.read_text()) == data


def test_a_run_id_already_reserved_is_never_overwritten(fly_env, tmp_path):
    config = fly_runner.FlyConfig.from_env()
    path = tmp_path / "l.json"
    path.write_text(json.dumps(_valid_ledger(config)))
    with pytest.raises(fly_runner.FlyRefusal, match="already holds"):
        fly_runner.FlyLedger(path, clock=lambda: _NOW).reserve(
            config, run_id="r1", owner="t", max_run_seconds=600, now=_NOW)


def test_a_settlement_on_an_unusable_ledger_keeps_the_result_and_the_reservation(fly_env):
    """A completed run whose ledger became unusable: its result still comes
    back, its machine state says unconfirmed, and nothing is released."""
    fake = FakeFly()
    executor, _, _ = make_executor(fake, record={"stdout": "done"})
    real = executor.ledger.settle

    def broken(*a, **k):
        raise fly_runner.FlyLedgerError("unusable")

    executor.ledger.settle = broken
    job = _job()
    rc, out, _ = asyncio.run(executor.run(job))
    assert rc == 0 and b"done" in out and job.remote_state == "unconfirmed"
    assert job.run_id in executor.ledger.snapshot()["in_flight"]
    executor.ledger.settle = real


# Property: reserve admits ONLY from a fully valid ledger, and then exactly
# when the caps allow; every other generated ledger is refused unchanged.

_CORRUPTIONS = {
    "absent": None, "null": None, "text": "x", "list": [], "object": {}, "true": True,
    "negative": -1, "negative-float": -0.5, "zero": 0, "huge": 1e13, "huge-int": 10**400,
    "nan": math.nan, "inf": math.inf, "bad-month": "2027-13", "bad-day": "2027-02-30",
    "future-month": "2099-01", "future-day": "2099-01-01", "past-month": "2026-12",
    "past-day": "2027-01-14", "renamed": "other",
}
_LEDGER_FIELDS = ["month", "day", "spend_usd", "launches_today", "local_fallbacks",
                  "in_flight", "owners"]  # fmt: skip
_ENTRY_FIELDS = ["run_id", "owner", "started_at", "deadline", "max_cost_usd", "login",
                 "machine_id", "lease_expires", "unconfirmed", "untracked"]  # fmt: skip
_OWNER_FIELDS = ["id", "pid", "host", "start", "heartbeat"]


def _apply(target: dict, field: str, mode: str) -> None:
    if mode == "absent":
        target.pop(field, None)
    elif mode == "renamed":
        target[field] = "other"
    else:
        target[field] = copy.deepcopy(_CORRUPTIONS[mode])


def _num(x, low=0, high=1e12):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and low <= x <= high


def _marker(x, fmt, current):
    if not isinstance(x, str) or not re.fullmatch(r"[0-9-]+", x, re.ASCII):
        return False
    try:
        ok = datetime.strptime(x, fmt).strftime(fmt) == x
    except ValueError:
        return False
    return ok and x <= current


def _oracle(doc, config, max_run, now=_NOW):
    """An independent reading of the ledger: (valid, admitted-if-valid)."""
    month, day = _ledger_now(now)
    if not isinstance(doc, dict):
        return False, False
    try:
        if not (_marker(doc["month"], "%Y-%m", month) and _marker(doc["day"], "%Y-%m-%d", day)):
            return False, False
        spend, launches, falls = doc["spend_usd"], doc["launches_today"], doc["local_fallbacks"]
        entries, owners = doc["in_flight"], doc["owners"]
    except KeyError:
        return False, False
    if not (_num(spend) and isinstance(launches, int) and _num(launches, 0, 10**9)
            and isinstance(falls, int) and _num(falls, 0, 10**9)
            and isinstance(entries, dict) and isinstance(owners, dict)):  # fmt: skip
        return False, False
    rate = config.rate_per_second_usd
    for key, e in entries.items():
        if not isinstance(e, dict):
            return False, False
        need = {"run_id", "owner", "started_at", "deadline", "max_cost_usd", "login"}
        if not need <= set(e) or any(e[k] is None for k in need):
            return False, False
        if not (e["run_id"] == key and isinstance(e["owner"], str) and e["owner"]
                and _num(e["started_at"]) and _num(e["deadline"]) and _num(e["max_cost_usd"])
                and isinstance(e["login"], bool) and e["deadline"] >= e["started_at"]):  # fmt: skip
            return False, False
        for name, ok in (("machine_id", lambda v: isinstance(v, str)),
                         ("unconfirmed", lambda v: isinstance(v, bool)),
                         ("untracked", lambda v: isinstance(v, bool)),
                         ("lease_expires", lambda v: v is None or _num(v))):  # fmt: skip
            if name in e and not ok(e[name]):
                return False, False
        if not e["max_cost_usd"] >= (e["deadline"] - e["started_at"]) * rate * (1 - 1e-9):
            return False, False
    for key, o in owners.items():
        if not (isinstance(o, dict) and set(_OWNER_FIELDS) <= set(o)
                and o["id"] == key and isinstance(o["host"], str) and o["host"]
                and isinstance(o["start"], str) and _num(o["heartbeat"])
                and isinstance(o["pid"], int) and not isinstance(o["pid"], bool)
                and o["pid"] > 1):  # fmt: skip
            return False, False
    spend = 0.0 if doc["month"] < month else float(spend)
    launches = 0 if doc["day"] < day else launches
    today = sum(1 for e in entries.values()
                if not e.get("untracked") and fly_runner._day_key(e["started_at"]) == day)
    if not launches >= today:
        return False, False
    committed = spend + config.monthly_storage_usd() + sum(e["max_cost_usd"] for e in entries.values())
    admitted = (committed + max_run * rate <= config.budget_usd
                and launches < config.max_per_day and len(entries) < config.max_concurrent)  # fmt: skip
    return True, admitted


def test_reserve_never_admits_from_an_unvalidated_ledger(fly_env, tmp_path):
    import random

    config = fly_runner.FlyConfig.from_env()
    config.max_concurrent = 5
    rng = random.Random(1456)
    outcomes = {"admitted": 0, "refused-invalid": 0, "refused-cap": 0}
    for case in range(600):
        doc = _valid_ledger(config)
        if case % 4 == 0:
            doc["spend_usd"] = 19.99  # valid ledgers that are over budget
        elif case % 4 == 1:
            doc["launches_today"] = config.max_per_day  # valid, at the daily cap
        applied = []
        for _ in range(rng.randint(0, 3)):
            mode = rng.choice(sorted(_CORRUPTIONS))
            where = rng.choice(["ledger", "entry", "owner"])
            if where == "ledger":
                field = rng.choice(_LEDGER_FIELDS)
                _apply(doc, field, mode)
            elif where == "entry" and isinstance(doc.get("in_flight"), dict) and doc["in_flight"]:
                key = rng.choice(sorted(doc["in_flight"]))
                field = rng.choice(_ENTRY_FIELDS)
                if isinstance(doc["in_flight"][key], dict):
                    _apply(doc["in_flight"][key], field, mode)
            elif where == "owner" and isinstance(doc.get("owners"), dict) and doc["owners"]:
                field = rng.choice(_OWNER_FIELDS)
                if isinstance(doc["owners"]["o1"], dict):
                    _apply(doc["owners"]["o1"], field, mode)
            else:
                continue
            applied.append((where, field, mode))
        path = tmp_path / f"l{case}.json"
        text = json.dumps(doc)  # NaN and Infinity are written as JSON allows
        if case % 10 == 9:
            # The whole document replaced: never "no ledger", always refused.
            text = rng.choice(sorted(_WHOLE_DOCUMENTS.values()))
            applied.append(("document", "", text[:20]))
        path.write_text(text)
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        valid, expected = _oracle(parsed, config, 600) if text.strip() else (False, False)
        ledger = fly_runner.FlyLedger(path, clock=lambda: _NOW)
        try:
            ledger.reserve(config, run_id="new", owner="t", max_run_seconds=600, now=_NOW)
            admitted = True
        except fly_runner.FlyRefusal as exc:
            admitted = False
            reason = str(exc)
        if case % 10 == 9:
            valid = expected = False
        assert admitted == (valid and expected), (case, applied, admitted, valid, expected)
        if admitted:
            outcomes["admitted"] += 1
            after = json.loads(path.read_text())
            assert _oracle(after, config, 0)[0], (case, applied)
            assert after["in_flight"]["new"]["max_cost_usd"] == 600 * config.rate_per_second_usd
        else:
            outcomes["refused-invalid" if "needs operator repair" in reason else "refused-cap"] += 1
            assert path.read_text() == text, (case, applied)  # never rewritten
    # Every outcome is exercised, many times.
    assert min(outcomes.values()) >= 20, outcomes



# ── An existing ledger file is never "no ledger" (round 14) ─────────────────

_WHOLE_DOCUMENTS = {
    "null": "null", "list": "[]", "list-of-ledger": "[{}]", "string": '"ledger"',
    "number": "0", "true": "true", "false": "false", "empty-object": "{}",
    "empty-file": "", "whitespace": "  \n\t ", "bom-prefixed": "\ufeff{}",
    "truncated": '{"month": "2027-01", "day": "2027-01-15", "spend_usd": 1.',
}


@pytest.mark.parametrize("name", sorted(_WHOLE_DOCUMENTS))
def test_an_existing_ledger_that_is_not_a_ledger_document_is_refused(fly_env, tmp_path, name):
    config = fly_runner.FlyConfig.from_env()
    path = tmp_path / "l.json"
    raw = _WHOLE_DOCUMENTS[name].encode("utf-8")
    path.write_bytes(raw)
    ledger = fly_runner.FlyLedger(path, clock=lambda: _NOW)
    with pytest.raises(fly_runner.FlyRefusal, match="needs operator repair"):
        ledger.reserve(config, run_id="new", owner="t", max_run_seconds=600, now=_NOW)
    for read in (ledger.snapshot, lambda: ledger.release("r1"), ledger.count_local_fallback):
        try:
            read()
        except fly_runner.FlyLedgerError:
            pass
    assert path.read_bytes() == raw  # byte-identical: never initialised over


def test_only_an_absent_ledger_file_initialises(fly_env, tmp_path):
    config = fly_runner.FlyConfig.from_env()
    path = tmp_path / "l.json"
    ledger = fly_runner.FlyLedger(path, clock=lambda: _NOW)
    ledger.reserve(config, run_id="new", owner="t", max_run_seconds=600, now=_NOW)
    data = json.loads(path.read_text())
    assert set(data["in_flight"]) == {"new"} and data["launches_today"] == 1


def test_the_ledger_validator_rejects_every_non_object_document():
    for value in (None, [], [{}], "x", 0, 1.5, True, False):
        with pytest.raises(fly_runner.FlyInvalid):
            fly_runner.validate("ledger", value)


# ── Termination does not wait for the ledger (round 14) ─────────────────────


def _break_ledger_while_running(executor, contents=b"null"):
    """The ledger becomes unusable while the machine is still running, and
    the connection to the run is lost: the machine is still up when the run
    is settled."""
    async def wait(machine_id, **k):
        executor.ledger.path.write_bytes(contents)
        raise httpx.ConnectError("injected disconnect")

    executor.client.wait = wait


def test_a_per_job_machine_is_destroyed_while_the_ledger_is_invalid(fly_env):
    fake = FakeFly()
    executor, _, _ = make_executor(fake, record=None)
    _break_ledger_while_running(executor)
    job = _job()
    with contextlib.suppress(Exception):
        asyncio.run(executor.run(job))
    assert job.machine_id
    (delete,) = fake.calls("DELETE")
    assert delete.url.path.endswith(f"/machines/{job.machine_id}")
    assert job.machine_id not in fake.machines
    assert executor.ledger.path.read_bytes() == b"null"  # nothing rewritten


def test_a_login_machine_is_stopped_while_the_ledger_is_invalid(fly_env, monkeypatch):
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, record=None)
    _break_ledger_while_running(executor, b"[]")
    job = _codex_job()
    with contextlib.suppress(Exception):
        asyncio.run(executor.run(job))
    stops = fake.calls("POST", "/stop")
    assert stops and all(r.headers.get("fly-machine-lease-nonce") for r in stops)
    assert fake.machines["m-codex"]["state"] == "stopped"
    assert not fake.calls("DELETE")  # a login machine is never destroyed
    assert executor.ledger.path.read_bytes() == b"[]"


def test_the_reaper_stops_only_machines_this_process_launched_while_invalid(fly_env):
    fake = FakeFly()
    fake.sticky_all = True  # the run's own destroy is not confirmed
    executor, _, _ = make_executor(fake, record=None)
    executor.client.wait = _async(_disconnect)
    job = _job()
    with contextlib.suppress(Exception):
        asyncio.run(executor.run(job))
    assert job.machine_id in fake.machines
    fake.sticky_all = False
    fake.machines["m-other"] = {"id": "m-other", "state": "started"}  # not ours
    executor.ledger.path.write_bytes(b"{}")
    deletes_before = len(fake.calls("DELETE"))
    with pytest.raises(fly_runner.FlyLedgerError):
        asyncio.run(executor.reap())
    new = fake.calls("DELETE")[deletes_before:]
    assert {r.url.path.rsplit("/", 1)[-1] for r in new} == {job.machine_id}
    assert job.machine_id not in fake.machines and "m-other" in fake.machines
    assert executor.ledger.path.read_bytes() == b"{}"



# ── Login machines settle after a config update (live pilot finding) ───────


@pytest.fixture
def fast_settle(monkeypatch):
    monkeypatch.setattr(fly_runner, "LOGIN_SETTLE_POLL_SECONDS", 0.0, raising=False)


@pytest.mark.parametrize("wait_settles", [True, False], ids=["wait", "poll"])
def test_a_login_claim_waits_for_the_machine_to_settle_after_its_update(
        fly_env, monkeypatch, fast_settle, wait_settles):  # fmt: skip
    fake = _codex_fake(monkeypatch)
    fake.settle_reads = 2  # "created" for two reads after every update
    fake.wait_settles = wait_settles
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "ok"})
    job = _codex_job()
    rc, out, _ = asyncio.run(executor.run(job))
    assert rc == 0 and b"ok" in out
    assert len(fake.calls("POST", "/start")) == 1
    settles = [r for r in fake.calls("GET", "/wait") if r.url.params.get("state") == "stopped"
               and r.url.params.get("instance_id")]  # fmt: skip
    assert settles  # waited on the new version, not read once and refused
    cfg = fake.machines["m-codex"]["config"]
    assert not fly_runner._has_job_config(cfg)  # the clear after the run settled too
    assert executor.ledger.snapshot()["in_flight"] == {}


def test_a_login_machine_that_never_settles_fails_closed_and_keeps_no_job_files(
        fly_env, monkeypatch, fast_settle):  # fmt: skip
    fake = _codex_fake(monkeypatch)
    fake.never_settles = True
    executor, _, revoked = make_executor(fake, record=None)
    job = _codex_job()
    with pytest.raises(fly_runner.FlyLaunchError, match="did not settle"):
        asyncio.run(executor.run(job))
    assert not fake.calls("POST", "/start")  # nothing ran
    cfg = fake.machines["m-codex"]["config"]  # the stored config, as the fake holds it
    assert cfg["files"] == [] and cfg["env"] == {}
    assert not fly_runner._config_run_id(cfg)
    assert executor.ledger.entry(job.run_id) is None  # cleared, so released
    assert "m-codex" not in fake.leases and revoked == [MINTED]


def test_a_running_login_machine_is_never_rewritten_and_the_reason_is_logged(
        fly_env, monkeypatch, fast_settle, caplog):  # fmt: skip
    fake = _codex_fake(monkeypatch)
    executor, _, _ = make_executor(fake, record=None)
    fake.machines["m-codex"].update({"state": "started", "config": {
        "files": [{"guest_path": "/run/job/job.json", "raw_value": "e30="}],
        "env": {"ATELES_RUN_ID": "fly-r"}, "metadata": {"ateles_run_id": "fly-r"}}})
    with caplog.at_level("WARNING", logger="apis.fly_runner"):
        ok = asyncio.run(executor._scrub_login_machine("m-codex", "fly-r"))
    assert ok is False and not fake.calls("POST", "/machines/m-codex")
    assert "this run's job files were not cleared" in caplog.text


def _seed_abandoned_login_run(executor, fake, clock, *, files: bool) -> str:
    """The live pilot's leftover: an unconfirmed reservation for the login
    machine, owned by a dispatcher that has exited, whose lease expired."""
    run_id = "fly-abandoned-login"
    dead = {**fly_runner.this_process_owner("apis-exited-dispatcher"), "pid": _dead_pid(),
            "heartbeat": clock.now - 10_000}  # fmt: skip
    rate = executor.config.rate_per_second_usd
    data = executor.ledger._load()
    data["in_flight"][run_id] = {
        "run_id": run_id, "owner": dead["id"], "machine_id": "m-codex", "login": True,
        "started_at": clock.now - 5_000, "deadline": clock.now - 3_080,
        "max_cost_usd": 1_920 * rate, "unconfirmed": True,
        "unconfirmed_reason": "job config not cleared",
        "lease_nonce": "expired-lease-nonce-secret", "lease_expires": clock.now - 2_700,
    }  # fmt: skip
    data["owners"][dead["id"]] = dead
    executor.ledger._save(_admitted(data))
    fake.leases.pop("m-codex", None)  # the run's lease has expired
    if files:
        fake.machines["m-codex"]["config"] = {
            "files": [{"guest_path": "/run/job/job.json", "raw_value": "e30="}],
            "env": {"ATELES_RUN_ID": run_id}, "metadata": {"ateles_run_id": run_id},
        }  # fmt: skip
    return run_id


@pytest.mark.parametrize("files", [True, False], ids=["job-files-left", "already-clear"])
def test_an_abandoned_login_reservation_heals_without_operator_action(
        fly_env, monkeypatch, fast_settle, files):  # fmt: skip
    fake = _codex_fake(monkeypatch)
    fake.reject_stale_nonce = True  # an expired lease's nonce is refused
    fake.settle_reads = 1
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock, record=None)
    run_id = _seed_abandoned_login_run(executor, fake, clock, files=files)
    assert run_id in asyncio.run(executor.reap())
    assert not fly_runner._has_job_config(fake.machines["m-codex"]["config"])
    assert executor.ledger.entry(run_id) is None  # settled
    assert "m-codex" not in fake.leases  # any cleanup lease was released


def test_an_abandoned_login_reservation_heals_on_the_next_launch(fly_env, monkeypatch,
                                                                 fast_settle):  # fmt: skip
    fake = _codex_fake(monkeypatch)
    fake.reject_stale_nonce = True
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock,
                                   record={"exit_code": 0, "stdout": "ok"})  # fmt: skip
    run_id = _seed_abandoned_login_run(executor, fake, clock, files=True)
    rc, _, _ = asyncio.run(executor.run(_codex_job()))
    assert rc == 0 and executor.ledger.snapshot(clock.now)["in_flight"] == {}
    assert run_id not in executor.ledger.snapshot(clock.now)["in_flight"]


def test_a_login_machine_leased_by_another_dispatcher_is_left_alone(fly_env, monkeypatch,
                                                                    fast_settle):  # fmt: skip
    fake = _codex_fake(monkeypatch)
    clock = Clock()
    executor, _, _ = make_executor(fake, clock=clock, record=None)
    run_id = _seed_abandoned_login_run(executor, fake, clock, files=True)
    fake.leases["m-codex"] = {"nonce": "theirs", "description": "another dispatcher",
                              "expires_at": 4_000_000_000}  # fmt: skip
    before = copy.deepcopy(fake.machines["m-codex"]["config"])
    assert run_id not in asyncio.run(executor.reap())
    assert fake.machines["m-codex"]["config"] == before
    assert executor.ledger.entry(run_id)["unconfirmed"] is True



# ── Large prompts never become one argument on Fly ──────────────────────────


def _cursor_job(**kw):
    return fly_runner.build_job(
        provider="cursor", role="lanius", cmd=kw.pop("cmd"), stdin=kw.pop("stdin", b""),
        timeout=60, repository="owner/repo", github_requested=False, mcp_config_path=None,
        **kw,
    )  # fmt: skip


@pytest.mark.usefixtures("cursor_on")
def test_a_cursor_job_carries_its_prompt_on_stdin(fly_env, monkeypatch):
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-cursor")
    prompt = "p" * 250_000
    cmd, stdin = skill_runner._provider_command("cursor", "/x/cursor-agent", prompt, "WORK",
                                               cwd=None)  # fmt: skip
    job = _cursor_job(cmd=cmd, stdin=stdin)
    assert all(len(a) < 1_000 for a in job.argv)
    files = {f["guest_path"]: base64.b64decode(f["raw_value"])
             for f in fly_runner.job_files(job, fly_runner.FlyConfig.from_env())}  # fmt: skip
    assert files["/run/job/stdin"].decode().startswith(prompt)
    assert json.loads(files["/run/job/argv.json"]) == job.argv


def test_a_claude_job_ships_its_system_prompt_as_a_file(fly_env):
    system = "s" * 250_000
    cmd, stdin = skill_runner._provider_command("claude", "/x/claude", system, "WORK",
                                               cwd=None)  # fmt: skip
    job = fly_runner.build_job(
        provider="claude", role="lanius", cmd=cmd, stdin=b"WORK", timeout=60,
        repository="owner/repo", github_requested=False, mcp_config_path=None,
    )  # fmt: skip
    assert "--append-system-prompt" not in job.argv
    i = job.argv.index("--append-system-prompt-file")
    assert job.argv[i + 1] == fly_runner.SYSTEM_PROMPT_PLACEHOLDER
    assert all(len(a) < 1_000 for a in job.argv)
    files = {f["guest_path"]: base64.b64decode(f["raw_value"])
             for f in fly_runner.job_files(job, fly_runner.FlyConfig.from_env())}  # fmt: skip
    assert files["/run/job/system_prompt.md"].decode() == system


@pytest.mark.usefixtures("cursor_on")
@pytest.mark.parametrize("size", [100_001, 140_000])
def test_an_oversized_argument_is_refused_before_launch(fly_env, monkeypatch, size):
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-cursor")
    cmd = ["/x/cursor-agent", "--print", "q" * size]
    with pytest.raises(fly_runner.FlyConfigInvalid, match=f"cursor command has an argument "
                                                          f"of {size} bytes"):  # fmt: skip
        _cursor_job(cmd=cmd)


@pytest.mark.usefixtures("cursor_on")
def test_an_argument_at_the_bound_is_accepted(fly_env, monkeypatch):
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-cursor")
    job = _cursor_job(cmd=["/x/cursor-agent", "--print", "q" * 100_000])
    assert len(job.argv[-1]) == 100_000


def test_an_oversized_argument_never_starts_a_machine_or_falls_back(fly_env, seam, monkeypatch):
    spawned, fake_exec = seam
    fake = FakeFly()
    executor, minted, _ = make_executor(fake)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    monkeypatch.setattr(fly_runner, "MAX_ARGV_ELEMENT_BYTES", 10)  # any real argument exceeds it
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(runner="fly", repository="owner/repo", github_token="")
    assert not result.ok and "nothing was launched" in result.error
    assert fake.requests == [] and minted == [] and spawned == []


# ── Fly-bound dispatches and the Mac's usage gate (operator ruling 2026-10-15) ─


@pytest.mark.parametrize("local_reason", ["usage reading stale", None])
def test_a_fly_fallback_to_the_mac_is_gated_locally_again(fly_env, seam, monkeypatch,
                                                         local_reason):  # fmt: skip
    spawned, fake_exec = seam
    fake = FakeFly()
    fake.create_mode = "refused"  # provably nothing was created: a local fallback
    executor, _, _ = make_executor(fake)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "carry_forward_check")
    checked = []

    def check(provider):
        checked.append(provider)
        return local_reason

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = _once(action_class="carry_forward_check", model="m", repository="owner/repo",
                       github_token="t-local",
                       local_fallback_check=check)  # fmt: skip
    assert checked == ["claude"]
    if local_reason:
        assert not result.ok and local_reason in result.error and spawned == []
    else:
        assert result.ok and len(spawned) == 1


def test_the_fly_budget_still_refuses_a_dispatch_the_mac_gate_would_refuse(
        fly_env, seam, monkeypatch, tmp_path):  # fmt: skip
    import harness_router as hr

    spawned, fake_exec = seam
    monkeypatch.setenv("APIS_USAGE_GATE", "on")
    monkeypatch.setenv("APIS_USAGE_PROBE", "off")
    monkeypatch.setenv("APIS_USAGE_GATED_PROVIDERS", "claude")
    monkeypatch.setenv("APIS_HARNESS_USAGE_FILE", str(tmp_path / "usage.json"))
    hr.record_usage("claude", [{"name": "weekly_all", "used_percent": 95.0,
                                "resets_at": hr._iso_from_wall(time.time() + 3 * 86400)}])
    assert hr.provider_exclusion_reason("claude", {"claude": "/usr/bin/claude-test"})
    fake = FakeFly()
    executor, minted, _ = make_executor(fake, **EXHAUSTING)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        result = asyncio.run(skill_runner.run_skill(
            "lanius", "check the gates", role="lanius", provider="claude", runner="fly",
            repository="owner/repo", github_token=""))  # fmt: skip
    assert not result.ok and "budget" in result.error  # the Fly cap, not the Mac's gate
    assert not fake.calls("POST", "/machines") and spawned == []


# ── Claude on its login machine; its token only on the Fly volume ───────────


@pytest.fixture
def claude_login(monkeypatch):
    """Claude as production runs it: on its own login machine."""
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_ID", "m-claude")
    return "m-claude"


def _claude_fake() -> FakeFly:
    fake = FakeFly()
    fake.machines["m-claude"] = {"id": "m-claude", "state": "stopped", "login": True,
                                 "instance_id": "v1", "config": {"mounts": []}}  # fmt: skip
    return fake


def test_claude_is_a_login_provider_with_its_own_machine_setting(fly_env, claude_login,
                                                                 monkeypatch):  # fmt: skip
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    config = fly_runner.FlyConfig.from_env()
    assert "claude" in fly_runner.LOGIN_PROVIDERS
    assert config.login_machines["claude"] == "m-claude"
    assert fly_runner.login_machine_setting("claude") == "APIS_FLY_CLAUDE_MACHINE_ID"
    # Storage is counted per login machine: volume plus stopped rootfs.
    per_machine = (config.login_volume_gb + config.rootfs_gb) * config.storage_gb_month_usd
    assert config.monthly_storage_usd() == pytest.approx(2 * per_machine)
    from lib.environment_allowlist import is_allowed_environment_name

    assert is_allowed_environment_name("APIS_FLY_CLAUDE_MACHINE_ID")


@pytest.mark.parametrize("provider", sorted(fly_runner.LOGIN_PROVIDERS))
def test_every_login_machine_setting_passes_the_environment_allowlist(provider):
    """The plist renderer and the test-environment scrub drop any name the
    allowlist lacks, so both binding settings must be on it for every login
    provider, or a list of machines cannot be configured at all."""
    from lib.environment_allowlist import is_allowed_environment_name

    assert is_allowed_environment_name(fly_runner.login_machine_setting(provider))
    assert is_allowed_environment_name(fly_runner.login_machines_setting(provider))


def test_a_claude_job_names_the_volume_token_file_and_ships_no_token(fly_env, claude_login):
    job = _job()
    assert job.login and "CLAUDE_CODE_OAUTH_TOKEN" not in job.secrets
    assert "CLAUDE_CODE_OAUTH_TOKEN" in job.child_credential_names
    assert CLAUDE_OAUTH not in repr(job) and CLAUDE_OAUTH not in json.dumps(job.secrets)
    files = _files({"config": {"files": fly_runner.job_files(job, fly_runner.FlyConfig.from_env())}})
    spec = json.loads(files["/run/job/job.json"])
    assert spec["claude_token_file"] == "/data/claude/oauth_token"
    assert "/run/job/secrets/CLAUDE_CODE_OAUTH_TOKEN" not in files
    assert all(CLAUDE_OAUTH.encode() not in raw for raw in files.values())


def test_a_claude_job_never_reads_the_token_from_the_mac(fly_env, claude_login, monkeypatch):
    """Even with the token in the Mac environment, nothing reads or ships it."""
    reads = []
    real = os.environ.__class__.__getitem__

    def spy(self, key):
        if key == "CLAUDE_CODE_OAUTH_TOKEN":
            reads.append(key)
        return real(self, key)

    monkeypatch.setattr(os.environ.__class__, "__getitem__", spy)
    _job()
    assert reads == []


def test_a_claude_login_run_never_sends_the_token(fly_env, claude_login):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "CLAUDE OK"})
    job = _job()
    rc, out, _ = asyncio.run(executor.run(job))
    assert rc == 0 and b"CLAUDE OK" in out
    assert not fake.calls("POST", "/machines")  # no per-job machine: the login machine
    assert len(fake.calls("POST", "/start")) == 1
    for request in fake.requests:
        assert CLAUDE_OAUTH.encode() not in request.content
        assert CLAUDE_OAUTH not in str(request.url) and CLAUDE_OAUTH not in str(request.headers)
    claimed = [json.loads(r.content) for r in fake.calls("POST", "/machines/m-claude")]
    first = _files(claimed[0])
    assert json.loads(first["/run/job/job.json"])["claude_token_file"] == CLAUDE_TOKEN_PATH
    cfg = fake.machines["m-claude"]["config"]  # the stored config, after the clear
    assert not fly_runner._has_job_config(cfg) and CLAUDE_OAUTH not in json.dumps(cfg)
    assert CLAUDE_OAUTH not in executor.ledger.path.read_text()
    assert executor.ledger.snapshot()["in_flight"] == {} and "m-claude" not in fake.leases


CLAUDE_TOKEN_PATH = "/data/claude/oauth_token"


# ── with_workspace: the CLI's workspace flags for a delivery ─────────────────


def test_codex_delivery_grants_the_checkout_git_dir_and_the_pr_text_dir():
    argv = fly_runner.with_workspace("codex", ["/x/codex", "exec", "--sandbox", "workspace-write", "-"])
    assert argv[:4] == ["/x/codex", "exec", "--sandbox", "workspace-write"]
    assert argv[-1] == "-"
    tail = argv[4:-1]
    assert tail[tail.index("--cd") + 1] == fly_runner.WORKSPACE_PLACEHOLDER
    grants = [tail[i + 1] for i, a in enumerate(tail) if a == "--add-dir"]
    # Exactly the .git and the PR text's directory: never home or /.
    assert grants == [fly_runner.GIT_DIR_PLACEHOLDER, fly_runner.PR_DIR_PLACEHOLDER]
    # The sandbox mode is untouched and no network flag is added.
    assert argv.count("--sandbox") == 1 and argv[argv.index("--sandbox") + 1] == "workspace-write"
    assert not any("network" in a for a in argv)


def test_cursor_and_claude_workspace_flags_are_unchanged():
    assert fly_runner.with_workspace("cursor", ["agent", "-p"]) == [
        "agent", "-p", "--workspace", fly_runner.WORKSPACE_PLACEHOLDER]
    assert fly_runner.with_workspace("claude", ["claude", "--print"]) == ["claude", "--print"]


def test_the_runner_defines_the_same_argv_placeholders():
    import importlib.util

    path = Path(__file__).resolve().parents[3] / "deploy" / "fly-runner" / "run_job.py"
    spec = importlib.util.spec_from_file_location("fly_run_job_placeholders", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["fly_run_job_placeholders"] = module
    spec.loader.exec_module(module)
    for name in ("WORKSPACE_PLACEHOLDER", "GIT_DIR_PLACEHOLDER", "PR_DIR_PLACEHOLDER",
                 "MCP_CONFIG_PLACEHOLDER", "CODEX_NEOTOMA_SERVER", "CODEX_PROXY_URL_KEY"):
        assert getattr(module, name) == getattr(fly_runner, name)


# ── Seated, read-only lens runs: on Fly with no Neotoma tools ───────────────


def _seated(provider, cmd, **kw):
    return fly_runner.build_job(
        provider=provider, role="lanius", cmd=cmd, stdin=b"the task", timeout=60,
        repository="owner/repo", github_requested=True,
        mcp_config_path="/tmp/apis_mcp_x.json", owns_pending_gate=True, **kw)


def test_a_seated_read_only_claude_run_ships_no_neotoma_mcp_and_no_role_token(
        fly_env, claude_login, monkeypatch):  # fmt: skip
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-0009")
    job = _seated("claude", ["/x/claude", "--print", "--mcp-config", "/tmp/apis_mcp_x.json",
                             "--disallowed-tools", "mcp__mcpsrv_neotoma__correct"],
                  github_read_only=True)  # fmt: skip
    assert "--mcp-config" not in job.argv
    assert fly_runner.MCP_CONFIG_PLACEHOLDER not in job.argv
    assert "--strict-mcp-config" in job.argv
    assert "--disallowed-tools" in job.argv  # the Mac-side deny still ships
    assert job.neotoma_token_name == "" and "LANIUS_NEOTOMA_TOKEN" not in job.secrets
    assert job.neotoma_jwk_name == fly_runner.AAUTH_JWK_JOB_NAME


def test_a_seated_read_only_codex_run_is_built_and_an_mcp_override_is_refused(
        fly_env, monkeypatch):  # fmt: skip
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    cmd = ["/x/codex", "exec", "--strict-config", "--model", "m"]
    job = _seated("codex", cmd, github_read_only=True)
    assert job.argv[1:] == ["exec", "--ignore-user-config", *cmd[2:]]
    assert not any("mcp" in a for a in job.argv)
    for bad in (["-c", 'mcp_servers.x.url="https://e"'], ['--config=mcp_servers.x.url="u"']):
        with pytest.raises(fly_runner.FlyIneligible, match="MCP server"):
            _seated("codex", [*cmd, *bad], github_read_only=True)


def test_a_seated_read_only_codex_lens_for_a_neotoma_granted_role_stays_toolless(
        fly_env, monkeypatch):  # fmt: skip
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    cmd = ["/x/codex", "exec", "--strict-config", "-"]
    job = _seated("codex", cmd, github_read_only=True, neotoma_tools_granted=True,
                  neotoma_tool_grant={"mcpsrv_neotoma": None})  # fmt: skip
    assert job.argv[1:] == ["exec", "--ignore-user-config", *cmd[2:]]
    assert not any("mcp" in a for a in job.argv)
    assert fly_runner.MCP_CONFIG_PLACEHOLDER not in job.argv
    assert job.neotoma_mcp == ""


@pytest.mark.usefixtures("cursor_on")
def test_a_seated_run_that_is_not_read_only_or_is_cursor_stays_on_the_mac(
        fly_env, claude_login, monkeypatch):  # fmt: skip
    with pytest.raises(fly_runner.FlyIneligible, match="gate-owning"):
        _seated("claude", ["/x/claude", "--print"])
    monkeypatch.setenv("APIS_FLY_CURSOR_MACHINE_ID", "m-cursor")
    with pytest.raises(fly_runner.FlyIneligible):
        _seated("cursor", ["/x/cursor-agent"], github_read_only=True)


def _panel_lens_dispatch(provider, monkeypatch, **kw):
    """One panel lens as ``_run_panel`` dispatches it (swarm_dispatch): seated,
    read-only, the GitHub contract on, no working directory, the lens's class
    opted onto Fly. Returns the ``build_job`` keywords, what it raised (or
    None), and the result."""
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "lens_review:arch")
    monkeypatch.setenv("APIS_FLY_CODEX_MACHINE_ID", "m-codex")
    # Pinned like ``seam`` pins CLAUDE_BIN: without it a host with no codex
    # install skips the dispatch before the Fly seam is ever reached.
    monkeypatch.setattr(skill_runner, "CODEX_BIN", "/usr/bin/codex-test")
    seen: dict = {}
    real = fly_runner.build_job

    def spy(**kwargs):
        seen["kwargs"] = kwargs
        try:
            return real(**kwargs)
        except fly_runner.FlyIneligible as exc:
            seen["raised"] = exc
            raise

    monkeypatch.setattr(fly_runner, "build_job", spy)
    result = asyncio.run(skill_runner._run_skill_once(
        "lanius", "review the PR", provider=provider, role="lanius",
        action_class="lens_review:arch", model="m", repository="owner/repo",
        github_token="t-lens", include_github_contract=True,
        owns_pending_gate=True,  # run_skill's deny: seated_reviewer=True
        github_read_only=True, cwd=None, **kw))  # fmt: skip
    return seen["kwargs"], seen.get("raised"), result


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_build_job_accepts_a_seated_read_only_panel_lens(fly_env, seam, claude_login,
                                                         monkeypatch, provider):  # fmt: skip
    _, fake_exec = seam
    monkeypatch.setenv("LANIUS_NEOTOMA_TOKEN", "lanius-own-token-0009")
    executor, _, _ = make_executor(FakeFly())
    launched = []

    async def run(job):  # the launch itself is tested elsewhere
        launched.append(job)
        return 0, b"VERDICT\n", b""

    monkeypatch.setattr(executor, "run", run)
    monkeypatch.setattr(fly_runner, "get_executor", lambda: executor)
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        kwargs, raised, result = _panel_lens_dispatch(provider, monkeypatch)
    # The lens path's own arguments: nothing in them sends it home.
    assert kwargs["owns_pending_gate"] and kwargs["github_read_only"]
    assert kwargs["neotoma_tools_granted"] and not kwargs["github_delivery_contract"]
    assert not (kwargs["cwd"] or kwargs["local_review"] or kwargs["inference_only"]
                or kwargs["command_wrapper"] or kwargs["codex_outer_sandboxed"])
    assert raised is None
    assert len(launched) == 1 and launched[0].provider == provider and result.ok
    assert launched[0].needs_github
    if provider == "codex":
        assert "sandbox_workspace_write.network_access=true" in launched[0].argv


def test_a_seated_lens_whose_role_has_no_neotoma_identity_stays_off_fly(
        fly_env, seam, claude_login, monkeypatch):  # fmt: skip
    # Kept safety rule: the shared daemon bearer never leaves the Mac, so a
    # role with neither its own token nor an AAuth key is not Fly work, seated
    # or not. Its runner still needs an identity for its result record.
    _, fake_exec = seam
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        _, raised, _ = _panel_lens_dispatch(
            "claude", monkeypatch, local_fallback_check=lambda p: None)
    assert isinstance(raised, fly_runner.FlyIneligible)
    assert "has no Neotoma identity of its own" in str(raised)


def test_a_declined_lens_the_mac_may_not_run_logs_both_reasons(fly_env, seam, claude_login,
                                                               monkeypatch, caplog):  # fmt: skip
    spawned, fake_exec = seam
    monkeypatch.delenv("ATELES_PRIVATE_KEYS_DIR")  # Fly declines: no role identity
    local = "claude is not enabled for local dispatch (APIS_HARNESS_PROVIDERS)"
    with caplog.at_level(logging.WARNING), \
            patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        _, raised, result = _panel_lens_dispatch(
            "claude", monkeypatch, local_fallback_check=lambda p: local)
    assert raised is not None and spawned == []
    line = next(r.getMessage() for r in caplog.records if "not dispatched" in r.getMessage())
    assert str(raised) in line and local in line
    assert str(raised) in result.error and local in result.error
    # Handed back to the provider loop to fail over, not a dead end.
    assert not result.ok and result.fly_local_fallback_refused


def test_every_lens_review_class_is_vetted_and_delivery_only_is_unchanged(monkeypatch):
    import model_tiering

    for lens in model_tiering.KNOWN_LENSES:
        assert model_tiering.lens_review_class(lens) in fly_runner.FLY_VETTED_CLASSES
    assert fly_runner.DELIVERY_ONLY_CLASSES == {"open_or_merge_pr"}
    monkeypatch.setenv("APIS_FLY_RUNNER_CLASSES", "lens_review:security,lens_review:bogus")
    assert fly_runner.runner_classes() == {"lens_review:security"}
    assert fly_runner.wants_fly(None, "lens_review:security") is True
    assert fly_runner.wants_fly(None, "lens_review:qa") is False


# ── A login claim retries a version conflict from a fresh read ──────────────


def _claim_conflicts(fake: FakeFly, executor, machine_id: str, on_conflict):
    """Route the executor through *fake*, answering a CLAIM update (one that
    installs a job's files) with whatever ``on_conflict(n)`` returns for the
    n-th claim (1-based): an ``httpx.Response`` to send instead, or None to
    let the fake handle it. Returns the claim requests, in order."""
    claims: list[httpx.Request] = []

    def handler(request):
        if (request.method == "POST" and request.url.path.endswith(f"/machines/{machine_id}")
                and json.loads(request.content)["config"].get("files")):  # fmt: skip
            claims.append(request)
            answer = on_conflict(len(claims))
            if answer is not None:
                fake.requests.append(request)
                return answer
        return fake.handler(request)

    executor.client = fly_runner.FlyMachinesClient(
        executor.config, transport=httpx.MockTransport(handler)
    )
    return claims


@pytest.fixture
def fast_claim_retry(monkeypatch):
    monkeypatch.setattr(fly_runner, "LOGIN_CLAIM_BACKOFF_SECONDS",
                        (0.0,) * len(fly_runner.LOGIN_CLAIM_BACKOFF_SECONDS))  # fmt: skip


def test_a_login_claim_retries_a_412_with_the_new_version(fly_env, claude_login,
                                                          fast_claim_retry):  # fmt: skip
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0, "stdout": "CLAUDE OK"})

    def first_conflicts(n):
        if n == 1:  # the previous job releasing the machine bumps its version
            fake.machines["m-claude"]["instance_id"] = "v2"
            return httpx.Response(412, json={"error": "machine version changed"})
        return None

    claims = _claim_conflicts(fake, executor, "m-claude", first_conflicts)
    rc, out, _ = asyncio.run(executor.run(_job()))
    assert rc == 0 and b"CLAUDE OK" in out
    assert [json.loads(r.content)["current_version"] for r in claims] == ["v1", "v2"]
    nonces = {r.headers.get("fly-machine-lease-nonce") for r in claims}
    assert len(nonces) == 1 and None not in nonces  # the run's own lease, held throughout
    assert len(fake.calls("POST", "/start")) == 1
    assert executor.ledger.snapshot()["in_flight"] == {} and "m-claude" not in fake.leases


def test_a_login_claim_conflict_then_another_runs_job_is_refused(fly_env, claude_login,
                                                                 fast_claim_retry):  # fmt: skip
    fake = _claude_fake()
    executor, _, revoked = make_executor(fake, record=None)
    other = {"files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}],
             "env": {"ATELES_RUN_ID": "other-run"},
             "metadata": {"ateles_run_id": "other-run"}}  # fmt: skip

    def another_run_wins(n):
        fake.machines["m-claude"]["config"] = dict(other)
        fake.machines["m-claude"]["instance_id"] = "v2"
        return httpx.Response(409, json={"error": "machine version changed"})

    claims = _claim_conflicts(fake, executor, "m-claude", another_run_wins)
    with pytest.raises(fly_runner.FlyRefusal, match="another run") as exc:
        asyncio.run(executor.run(_job()))
    assert exc.value.cooled_until
    assert len(claims) == 1  # the re-read refused: no second update was sent
    assert not fake.calls("POST", "/start")
    assert fly_runner._config_run_id(fake.machines["m-claude"]["config"]) == "other-run"
    assert revoked == [MINTED]


def test_a_login_claim_that_always_conflicts_is_refused_after_the_bound(
        fly_env, claude_login, fast_claim_retry):  # fmt: skip
    fake = _claude_fake()
    executor, _, revoked = make_executor(fake, record=None)
    claims = _claim_conflicts(
        fake, executor, "m-claude",
        lambda n: httpx.Response(409, json={"error": "machine version changed"}),
    )
    job = _job()
    with pytest.raises(fly_runner.FlyRefusal,
                       match=r"Fly refused the claude login machine update \(409, reason "
                             r"version_conflict\); the task never launched") as exc:  # fmt: skip
        asyncio.run(executor.run(job))
    assert exc.value.cooled_until
    _assert_names_refile(str(exc.value), job)
    assert "changed while being claimed" not in str(exc.value)
    assert len(claims) == len(fly_runner.LOGIN_CLAIM_BACKOFF_SECONDS) + 1 == 7
    assert not fake.calls("POST", "/start")  # nothing started
    assert not fly_runner._has_job_config(fake.machines["m-claude"]["config"])
    assert executor.ledger.entry(job.run_id) is None and "m-claude" not in fake.leases
    assert revoked == [MINTED]


# ── A login claim never writes or starts past the run's deadline ────────────

def _assert_names_refile(text: str, job) -> None:
    """A terminal claim refusal tells the reader what to do: the task never
    launched, is not retried automatically, and must be refiled; it names
    the run and the login machine."""
    assert "retry later" not in text
    assert "never launched and is not retried automatically: refile it" in text
    assert f"run {job.run_id}, machine m-claude" in text


def test_refile_action_names_a_missing_login_machine_as_missing(fly_env):
    """An absent machine id is said to be absent, never given a placeholder
    name that reads like a machine."""
    job = _job()
    text = fly_runner.FlyExecutor._refile_action(job, None)
    assert "never launched and is not retried automatically: refile it" in text
    assert f"run {job.run_id}, no claude login machine configured" in text
    assert "unknown" not in text
    assert "machine m-" not in text


def _past_deadline_refusal(executor, job, fake, claims, *, sent: int,
                           read_deadline: bool = False):
    """Run *job* to its deadline refusal, then assert what every such refusal
    leaves: *sent* claim updates, no start, the job config cleared, and the
    reservation and lease released."""
    expected = ("run deadline expired while checking machine m-claude" if read_deadline
                else "reached the run's deadline")
    with pytest.raises(fly_runner.FlyRefusal, match=expected) as exc:
        asyncio.run(executor.run(job))
    assert exc.value.cooled_until
    if read_deadline:
        assert str(exc.value).startswith(
            "claude run deadline expired while checking machine m-claude; nothing was launched")
    _assert_names_refile(str(exc.value), job)
    assert len(claims) == sent
    assert not fake.calls("POST", "/start")
    assert not fly_runner._has_job_config(fake.machines["m-claude"]["config"])
    assert executor.ledger.entry(job.run_id) is None and "m-claude" not in fake.leases


def test_a_deadline_passing_in_the_retry_sleep_stops_the_claim(fly_env, claude_login):
    clock = Clock()
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0}, clock=clock)
    slept: list[float] = []

    async def sleep(seconds):  # the claim's backoff wait, through pause()
        slept.append(seconds)
        clock.now += 100_000  # the deadline passes while the retry waits

    executor._sleep = sleep

    def first_conflicts(n):
        if n == 1:
            fake.machines["m-claude"]["instance_id"] = "v2"
            return httpx.Response(412, json={"error": "machine version changed"})
        return None

    claims = _claim_conflicts(fake, executor, "m-claude", first_conflicts)
    _past_deadline_refusal(executor, _job(), fake, claims, sent=1)
    assert slept == [fly_runner.LOGIN_CLAIM_BACKOFF_SECONDS[0]]


def test_a_deadline_passing_in_the_retry_read_stops_the_claim(fly_env, claude_login,
                                                              fast_claim_retry):  # fmt: skip
    clock = Clock()
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0}, clock=clock)
    conflicted = []

    def first_conflicts(n):
        if n == 1:
            conflicted.append(True)
            fake.machines["m-claude"]["instance_id"] = "v2"
            return httpx.Response(412, json={"error": "machine version changed"})
        return None

    claims = _claim_conflicts(fake, executor, "m-claude", first_conflicts)
    routed = executor.client

    class SlowReads(fly_runner.FlyMachinesClient):
        async def get(self, machine_id):
            answer = await routed.get(machine_id)
            if conflicted and len(claims) == 1:
                clock.now += 100_000  # the retry's read / settle uses up the time
            return answer

    executor.client = SlowReads(executor.config, transport=routed._transport)
    _past_deadline_refusal(executor, _job(), fake, claims, sent=1, read_deadline=True)


def test_a_deadline_passing_after_the_claim_update_prevents_the_start(fly_env, claude_login,
                                                                      fast_claim_retry):  # fmt: skip
    clock = Clock()
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0}, clock=clock)

    def update_then_time_runs_out(n):
        clock.now += 100_000  # the update lands, then the deadline passes
        return None

    claims = _claim_conflicts(fake, executor, "m-claude", update_then_time_runs_out)
    _past_deadline_refusal(executor, _job(), fake, claims, sent=1)


# ── A refused claim update backs off for minutes, and says why ──────────────

# Fly's revert text when the host has no memory for the machine.
_REVERT_MEMORY = ("failed to update machine: mem_overcommit_exceeded on host",
                  "revert stopped flyd: insufficient memory available to fulfill request")
_UNKNOWN_MARKER = "SYNTHETIC-REVERT-MARKER-7f3a"


def _admission_free(executor) -> bool:
    """Whether another dispatcher could take admission right now: both the
    in-process lock and the cross-process flock."""
    lock_path = executor.ledger.path.with_name(executor.ledger.path.name + ".admission.lock")
    with open(lock_path, "a+") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except BlockingIOError:
            return False
    return not executor._admission_lock().locked()


def _claim_backoff_executor(fake, *, record=None):
    """An executor on a fake clock whose backoff waits take no real time,
    recording each wait and whether admission was free during it."""
    clock = Clock()
    executor, _, revoked = make_executor(fake, record=record, clock=clock)
    slept: list[float] = []
    free: list[bool] = []

    async def sleep(seconds):
        slept.append(seconds)
        free.append(_admission_free(executor))
        clock.now += seconds

    executor._sleep = sleep
    return executor, clock, slept, free, revoked


def _claim_refusals(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and "refused the claim update" in r.getMessage()]


def test_claim_outlasts_repeated_refused_updates(fly_env, claude_login):
    fake = _claude_fake()
    executor, _, slept, free, _ = _claim_backoff_executor(
        fake, record={"exit_code": 0, "stdout": "CLAUDE OK"})
    claims = _claim_conflicts(
        fake, executor, "m-claude",
        lambda n: httpx.Response(412, json={"error": "update reverted"}) if n <= 5 else None,
    )
    rc, out, _ = asyncio.run(executor.run(_job()))
    assert rc == 0 and b"CLAUDE OK" in out
    assert len(claims) == 6
    assert slept == [2.0, 5.0, 15.0, 30.0, 60.0]
    assert free == [True] * 5  # admission let go during every wait
    nonces = {r.headers.get("fly-machine-lease-nonce") for r in claims}
    assert len(nonces) == 1 and None not in nonces  # one lease, held throughout
    assert len(fake.calls("POST", "/start")) == 1
    assert executor.ledger.entry(_job().run_id) is None and "m-claude" not in fake.leases


def test_claim_stops_at_deadline_during_backoff(fly_env, claude_login):
    fake = _claude_fake()
    executor, clock, slept, _, revoked = _claim_backoff_executor(fake, record={"exit_code": 0})
    job = _job()  # timeout 60 + grace 120: a 180 s deadline
    deadline = clock.now + job.timeout + fly_runner.APIS_DEADLINE_GRACE_SECONDS
    sent_at: list[float] = []

    def always_refused(n):
        sent_at.append(clock.now)
        return httpx.Response(412, json={"error": "update reverted"})

    claims = _claim_conflicts(fake, executor, "m-claude", always_refused)
    _past_deadline_refusal(executor, job, fake, claims, sent=6)
    # 2+5+15+30+60 = 112 s; the 120 s wait would reach the deadline, so it
    # is never started, and no update was sent at or past the deadline.
    assert slept == [2.0, 5.0, 15.0, 30.0, 60.0]
    assert all(t < deadline for t in sent_at)
    assert clock.now < deadline
    assert revoked == [MINTED]


@pytest.mark.parametrize("reason", _REVERT_MEMORY)
def test_refused_update_labels_from_api_text(fly_env, claude_login, caplog, reason):
    caplog.set_level(logging.DEBUG)
    fake = _claude_fake()
    executor, _, _, _, _ = _claim_backoff_executor(fake, record={"exit_code": 0})

    def refused_once(n):
        if n == 1:
            return httpx.Response(412, json={"error": reason})
        return None

    _claim_conflicts(fake, executor, "m-claude", refused_once)
    rc, _, _ = asyncio.run(executor.run(_job()))
    assert rc == 0
    refusals = _claim_refusals(caplog)
    assert len(refusals) == 1
    assert "status 412" in refusals[0] and "reason host_memory)" in refusals[0]
    assert reason not in caplog.text


def test_unknown_refusal_text_is_labelled_without_its_text(fly_env, claude_login, caplog):
    caplog.set_level(logging.DEBUG)
    fake = _claude_fake()
    executor, _, _, _, _ = _claim_backoff_executor(fake, record={"exit_code": 0})

    def always_refused(n):
        return httpx.Response(412, json={"error": f"update failed: {_UNKNOWN_MARKER}"})

    claims = _claim_conflicts(fake, executor, "m-claude", always_refused)
    # A long enough run that the waits are spent before its deadline.
    job = _job(timeout=600)
    with pytest.raises(fly_runner.FlyRefusal) as exc:
        asyncio.run(executor.run(job))
    assert str(exc.value).startswith(
        "Fly refused the claude login machine update (412, reason other); "
        "the task never launched")
    _assert_names_refile(str(exc.value), job)
    assert len(claims) == len(fly_runner.LOGIN_CLAIM_BACKOFF_SECONDS) + 1
    refusals = _claim_refusals(caplog)
    assert len(refusals) == len(claims)
    assert all("reason other)" in m for m in refusals)
    assert _UNKNOWN_MARKER not in caplog.text
    assert _UNKNOWN_MARKER not in str(exc.value)
    assert not fake.calls("POST", "/start")


@pytest.mark.parametrize("when", ["waiting", "retaking_locks"])
def test_cancelled_during_claim_wait_leaves_admission_free(fly_env, claude_login, when):
    fake = _claude_fake()
    executor, _, _ = make_executor(fake, record={"exit_code": 0})
    _claim_conflicts(fake, executor, "m-claude",
                     lambda n: httpx.Response(412, json={"error": "update reverted"}))

    async def scenario():
        entered = asyncio.Event()
        lock = executor._admission_lock()

        async def sleep(seconds):
            if when == "retaking_locks":
                # Another dispatcher takes admission during the wait, so
                # pause() is blocked taking the locks back when cancelled.
                await lock.acquire()
                entered.set()
                return
            entered.set()
            await asyncio.Event().wait()  # cancelled here

        executor._sleep = sleep
        task = asyncio.ensure_future(executor.run(_job()))
        await asyncio.wait_for(entered.wait(), 10)
        for _ in range(5):
            await asyncio.sleep(0)
        task.cancel()
        if when == "retaking_locks":
            await asyncio.sleep(0)
            lock.release()  # the other dispatcher finishes
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        assert _admission_free(executor)

        async def admit():
            async with executor._admission():
                return True

        assert await asyncio.wait_for(admit(), 5)

    asyncio.run(scenario())
    assert not fake.calls("POST", "/start")


# ── A claim update Fly accepts and then does not keep ───────────────────────
#
# Fly answers the update with a 200, the machine goes to "replacing", and the
# revert leaves it stopped with no job. Red, seen with ``fly_runner.py`` as it
# was on main: ``test_a_reverted_claim_is_retried_and_then_starts`` failed with
# "Fly API HTTP 409: login machine config is not this run's after the write"
# after one claim.


def _accepted_then_reverted(fake, machine_id, *, moves_version=True) -> httpx.Response:
    """Fly takes the claim update and reverts it: the machine is "replacing"
    for a moment, then stopped with the config it had before. With
    *moves_version* the version changes (the update can no longer apply);
    without, it stays the one the update was conditional on."""
    machine = fake.machines[machine_id]
    machine.update({"state": "replacing", "_settle": 1})
    if moves_version:
        machine["instance_id"] += "r"
    return httpx.Response(200, json={"id": machine_id, "instance_id": "v-attempted"})


def _versions(claims) -> list[str]:
    return [json.loads(r.content)["current_version"] for r in claims]


@pytest.mark.parametrize(("moves_version", "label"),
                         [(True, "reverted"), (False, "not_applied")])
def test_a_reverted_claim_is_retried_and_then_starts(
        fly_env, claude_login, caplog, moves_version, label):  # fmt: skip
    fake = _claude_fake()
    executor, _, slept, free, _ = _claim_backoff_executor(
        fake, record={"exit_code": 0, "stdout": "CLAUDE OK"})
    claims = _claim_conflicts(
        fake, executor, "m-claude",
        lambda n: _accepted_then_reverted(fake, "m-claude", moves_version=moves_version)
        if n <= 2 else None,
    )
    job = _job()
    rc, out, _ = asyncio.run(executor.run(job))
    assert rc == 0 and b"CLAUDE OK" in out
    assert _versions(claims) == (["v1", "v1r", "v1rr"] if moves_version else ["v1"] * 3)
    assert slept == [2.0, 5.0] and free == [True, True]
    nonces = {r.headers.get("fly-machine-lease-nonce") for r in claims}
    assert len(nonces) == 1 and None not in nonces  # one lease, held throughout
    assert len(fake.calls("POST", "/start")) == 1
    assert executor.ledger.entry(job.run_id) is None and "m-claude" not in fake.leases
    kept = [r.getMessage() for r in caplog.records
            if "did not keep the accepted claim update" in r.getMessage()]
    assert len(kept) == 2 and all(f"reason {label})" in m for m in kept)


def test_a_claim_reverted_until_the_waits_are_spent_is_a_retry_later_refusal(
        fly_env, claude_login):  # fmt: skip
    fake = _claude_fake()
    executor, _, slept, _, revoked = _claim_backoff_executor(fake, record={"exit_code": 0})
    claims = _claim_conflicts(fake, executor, "m-claude",
                              lambda n: _accepted_then_reverted(fake, "m-claude"))
    job = _job(timeout=600)
    with pytest.raises(fly_runner.FlyClaimRefused) as exc:
        asyncio.run(executor.run(job))
    assert str(exc.value).startswith(
        "Fly accepted the claude login machine update and the machine did not keep it "
        "(reason reverted); the task never launched")
    _assert_names_refile(str(exc.value), job)
    assert exc.value.cooled_until
    assert slept == list(fly_runner.LOGIN_CLAIM_BACKOFF_SECONDS) and len(claims) == 7
    assert not fake.calls("POST", "/start")
    assert not fly_runner._has_job_config(fake.machines["m-claude"]["config"])
    assert executor.ledger.entry(job.run_id) is None and "m-claude" not in fake.leases
    assert exc.value.left_nothing is True and revoked == [MINTED]


def test_the_deadline_bounds_the_retries_of_a_reverted_claim(fly_env, claude_login):
    fake = _claude_fake()
    executor, clock, slept, _, _ = _claim_backoff_executor(fake, record={"exit_code": 0})
    job = _job()  # a 180 s deadline: the 120 s wait would reach it
    deadline = clock.now + job.timeout + fly_runner.APIS_DEADLINE_GRACE_SECONDS
    claims = _claim_conflicts(fake, executor, "m-claude",
                              lambda n: _accepted_then_reverted(fake, "m-claude"))
    _past_deadline_refusal(executor, job, fake, claims, sent=6)
    assert slept == [2.0, 5.0, 15.0, 30.0, 60.0] and clock.now < deadline


@pytest.mark.parametrize(("answer", "label", "refusal"), [
    ("reverted", "reverted", "FlyClaimRefused"),
    ("insufficient memory available", "host_memory", "FlyClaimRefused"),
    ("machine version changed", "version_conflict", "FlyRefusal"),
    ("something else", "other", "FlyRefusal"),
])
def test_a_deadline_stopped_retry_names_the_reason_of_the_last_attempt(
        fly_env, claude_login, answer, label, refusal):  # fmt: skip
    fake = _claude_fake()
    executor, _, _, _, _ = _claim_backoff_executor(fake, record={"exit_code": 0})
    _claim_conflicts(
        fake, executor, "m-claude",
        lambda n: _accepted_then_reverted(fake, "m-claude") if answer == "reverted"
        else httpx.Response(409, json={"error": answer}),
    )
    with pytest.raises(fly_runner.FlyRefusal, match="reached the run's deadline") as exc:
        asyncio.run(executor.run(_job()))
    assert f"(last claim attempt: reason {label})" in str(exc.value)
    assert type(exc.value).__name__ == refusal


def test_a_reverted_claim_that_may_still_apply_keeps_its_reservation_and_lease(
        fly_env, claude_login):  # fmt: skip
    fake = _claude_fake()
    executor, _, _, _, _ = _claim_backoff_executor(fake, record={"exit_code": 0})
    claims = _claim_conflicts(
        fake, executor, "m-claude",
        lambda n: _accepted_then_reverted(fake, "m-claude", moves_version=False))
    job = _job(timeout=600)
    with pytest.raises(fly_runner.FlyClaimRefused, match="reason not_applied") as exc:
        asyncio.run(executor.run(job))
    assert len(claims) == 7 and not fake.calls("POST", "/start")
    assert exc.value.left_nothing is False
    entry = executor.ledger.entry(job.run_id)
    assert entry["unconfirmed"] is True and entry["claim_write_version"] == "v1"
    assert "m-claude" in fake.leases
    assert asyncio.run(executor.settle_marked()) == []  # still may apply
    assert executor.ledger.entry(job.run_id) is not None
    # Fly applies it late: cleared and released, never started.
    machine = fake.machines["m-claude"]
    machine["config"] = json.loads(claims[-1].content)["config"]
    machine["instance_id"] = "v-late"
    assert asyncio.run(executor.settle_marked()) == [job.run_id]
    assert not fly_runner._has_job_config(machine["config"])
    assert "m-claude" not in fake.leases and not fake.calls("POST", "/start")


@pytest.mark.parametrize(("status", "text", "raised"), [
    (409, "insufficient memory available", "FlyClaimRefused"),
    (412, "machine version changed", "FlyRefusal"),
    (422, "invalid config", "FlyLaunchError"),  # provably not executed
])
def test_a_later_refused_attempt_does_not_forget_an_update_that_may_still_apply(
        fly_env, claude_login, status, text, raised):  # fmt: skip
    # The first update is accepted and not seen; the later ones are rejected
    # outright. Only the later ones are known to have stored nothing.
    fake = _claude_fake()
    executor, clock, _, _, _ = _claim_backoff_executor(fake, record={"exit_code": 0})
    _claim_conflicts(
        fake, executor, "m-claude",
        lambda n: _accepted_then_reverted(fake, "m-claude", moves_version=False) if n == 1
        else httpx.Response(status, json={"error": text}),
    )
    sent_at = clock.now
    job = _job(timeout=600)
    with pytest.raises(getattr(fly_runner, raised)) as exc:
        asyncio.run(executor.run(job))
    assert getattr(exc.value, "left_nothing", False) is False
    entry = executor.ledger.entry(job.run_id)
    assert entry is not None and entry["unconfirmed"] is True
    assert entry["claim_write_version"] == "v1" and entry["claim_write_at"] == sent_at
    assert "m-claude" in fake.leases and not fake.calls("POST", "/start")


def test_an_earlier_update_landing_during_a_wait_is_confirmed_before_the_start(
        fly_env, claude_login):  # fmt: skip
    fake = _claude_fake()
    executor, _, _, _, _ = _claim_backoff_executor(
        fake, record={"exit_code": 0, "stdout": "CLAUDE OK"})
    claims = _claim_conflicts(
        fake, executor, "m-claude",
        lambda n: _accepted_then_reverted(fake, "m-claude", moves_version=False)
        if n == 1 else None,
    )
    waited = executor._sleep

    async def lands_during_the_wait(seconds):
        machine = fake.machines["m-claude"]
        machine["config"] = json.loads(claims[0].content)["config"]
        machine["instance_id"] = "v-late"
        await waited(seconds)

    executor._sleep = lands_during_the_wait
    job = _job()
    rc, _, _ = asyncio.run(executor.run(job))
    assert rc == 0 and _versions(claims) == ["v1", "v-late"]
    # The same job both times: nothing stale could be started.
    assert json.loads(claims[0].content)["config"] == json.loads(claims[1].content)["config"]
    assert len(fake.calls("POST", "/start")) == 1
    assert executor.ledger.entry(job.run_id) is None and "m-claude" not in fake.leases


@pytest.mark.parametrize("left", [
    {"files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}],
     "env": {"ATELES_RUN_ID": "other-run"}, "metadata": {"ateles_run_id": "other-run"}},
    {"files": [{"guest_path": "/run/job/job.json", "raw_value": "eA=="}]},
    {"env": {"SOMETHING": "set"}},
], ids=["another-run", "unattributed-files", "unattributed-env"])
def test_a_read_back_showing_a_job_that_is_not_ours_fails_closed_without_a_retry(
        fly_env, claude_login, left):  # fmt: skip
    fake = _claude_fake()
    executor, _, slept, _, _ = _claim_backoff_executor(fake, record={"exit_code": 0})

    def someone_elses_job(n):
        answer = _accepted_then_reverted(fake, "m-claude")
        fake.machines["m-claude"]["config"] = copy.deepcopy(left)
        return answer

    claims = _claim_conflicts(fake, executor, "m-claude", someone_elses_job)
    with pytest.raises(fly_runner.FlyLaunchError, match="not this run's"):
        asyncio.run(executor.run(_job()))
    assert len(claims) == 1 and slept == [] and not fake.calls("POST", "/start")
    assert fake.machines["m-claude"]["config"] == left  # never rewritten


def test_another_runs_job_found_on_the_retry_of_a_reverted_claim_is_refused(
        fly_env, claude_login):  # fmt: skip
    fake = _claude_fake()
    executor, _, _, _, _ = _claim_backoff_executor(fake, record={"exit_code": 0})
    claims = _claim_conflicts(fake, executor, "m-claude",
                              lambda n: _accepted_then_reverted(fake, "m-claude"))
    other = _job_config("other-run")
    waited = executor._sleep

    async def another_run_takes_it(seconds):
        fake.machines["m-claude"]["config"] = copy.deepcopy(other)
        await waited(seconds)

    executor._sleep = another_run_takes_it
    with pytest.raises(fly_runner.FlyRefusal, match="another run") as exc:
        asyncio.run(executor.run(_job()))
    assert type(exc.value) is fly_runner.FlyRefusal  # never a reason to move on
    assert len(claims) == 1 and not fake.calls("POST", "/start")
    assert fake.machines["m-claude"]["config"] == other


def test_a_claim_whose_machine_never_settles_is_not_retried(
        fly_env, claude_login, fast_settle):  # fmt: skip
    fake = _claude_fake()
    executor, _, slept, _, _ = _claim_backoff_executor(fake, record={"exit_code": 0})

    def stuck(n):
        fake.never_settles = True
        return _accepted_then_reverted(fake, "m-claude", moves_version=False)

    claims = _claim_conflicts(fake, executor, "m-claude", stuck)
    job = _job()
    with pytest.raises(fly_runner.FlyLaunchError, match="did not settle"):
        asyncio.run(executor.run(job))
    assert len(claims) == 1 and slept == [] and not fake.calls("POST", "/start")
    assert executor.ledger.entry(job.run_id)["unconfirmed"] is True
    assert "m-claude" in fake.leases


@pytest.mark.parametrize("broken", ["none", "lease"])
def test_a_refused_claim_leaves_nothing_only_once_its_cleanup_is_verified(
        fly_env, claude_login, fast_claim_retry, broken):  # fmt: skip
    fake = _claude_fake()
    fake.release_fails = broken == "lease"
    executor, _, _ = make_executor(fake, record=None)
    _claim_conflicts(
        fake, executor, "m-claude",
        lambda n: httpx.Response(409, json={"error": "insufficient memory available"}))
    job = _job()
    with pytest.raises(fly_runner.FlyClaimRefused, match="reason host_memory") as exc:
        asyncio.run(executor.run(job))
    assert exc.value.left_nothing is (broken == "none")
    assert (executor.ledger.entry(job.run_id) is None) is (broken == "none")


# ── A delivery whose record never arrived, settled from GitHub ──────────────

_OPENER = "ateles-pr-opener[bot]"
_BRANCH = "cicada/task-abc-20261107T000000-aaaaaa"
_NEW = "a" * 40
_ADMITTED = "b" * 40


def _pr(number=7, *, sha=_NEW, ref=_BRANCH, author=_OPENER, state="open", merged_at=None):
    repo = {"full_name": "owner/repo"}
    return {"number": number, "state": state, "merged_at": merged_at, "user": {"login": author},
            "head": {"ref": ref, "sha": sha, "repo": repo}, "base": {"repo": repo}}


def _settle(fly_env, *, sha=_NEW, pulls=None, correction=False, read_error=None,
            record_error=None):
    fake = FakeFly()
    executor, _, _ = make_executor(fake)
    calls = []

    def read_github(job):
        calls.append(job.delivery["branch"])
        if read_error is not None:
            raise read_error
        return sha, [_pr()] if pulls is None else pulls

    async def read_result(run_id):
        if record_error is not None:
            raise record_error
        return None

    async def done(handle):
        return "stopped"

    executor._read_github = read_github
    executor._opener_login = lambda: _OPENER
    executor._read_result = read_result
    executor._wait_until_done = done
    job = _job()
    job.delivery = {"branch": _BRANCH, "base_branch": "main", "author_name": "a",
                    "author_email": "a@example.invalid"}
    if correction:
        job.delivery.update(pr_number="7", head_sha=_ADMITTED)
    handle = types.SimpleNamespace(job=job, machine_id="m1")
    rc, out, err = asyncio.run(executor._collect(handle))
    return job, rc, out, err, calls


def _collect_without_record(fly_env, *, events):
    fake = FakeFly()
    executor, _, _ = make_executor(fake)

    async def read_result(run_id):
        return None

    async def done(handle):
        return "stopped"

    async def get(machine_id):
        return {"id": machine_id, "state": "stopped", "instance_id": "i1", "config": {},
                "events": events}

    executor._read_result = read_result
    executor._wait_until_done = done
    executor.client.get = get
    job = _job()
    handle = types.SimpleNamespace(job=job, machine_id="m1")
    return asyncio.run(executor._collect(handle))


def _exit(code):
    return [{"type": "exit", "request": {"exit_event": {"exit_code": code}}},
            {"type": "start"}]


def test_a_refused_result_record_is_named_not_reported_as_lost(fly_env):
    # Exit 92 is the job's "Neotoma refused the record" status.
    rc, _, err = _collect_without_record(fly_env, events=_exit(fly_runner.EXIT_RECORD_REFUSED))
    assert rc == 1
    assert b"no result recorded" in err
    assert b"result record refused by Neotoma (HTTP 401/403)" in err
    assert b"store_structured fly_runner_result" in err


@pytest.mark.parametrize("events", [_exit(95), _exit(0), [], None],
                         ids=["record-failed-95", "zero", "no-events", "no-field"])
def test_other_causes_keep_the_plain_missing_result_message(fly_env, events):
    rc, _, err = _collect_without_record(fly_env, events=events)
    assert rc == 1 and b"no result recorded" in err and b"refused" not in err


def test_the_runner_and_the_image_agree_on_the_refusal_status():
    assert fly_runner.EXIT_RECORD_REFUSED == 92


def test_lost_record_with_a_matching_branch_and_pr_settles_as_opened(fly_env, caplog):
    caplog.set_level("WARNING", logger="apis.fly_runner")
    job, rc, out, _, calls = _settle(fly_env)
    assert calls == [_BRANCH]
    assert rc == 0 and job.outcome_unknown is False
    got = job.delivery_result
    assert got["delivery_status"] == "opened" and got["pr_number"] == 7
    assert got["pr_url"] == "https://github.com/owner/repo/pull/7"
    assert got["delivery_branch"] == _BRANCH and got["delivery_commit"] == _NEW
    assert got["settled_from"] == "github"
    assert any("settled from GitHub" in r.message and job.run_id in r.message
               for r in caplog.records)
    fields = skill_runner._fly_delivery_fields(job, unknown=job.outcome_unknown)
    assert fields["fly_delivery_status"] == "opened" and fields["fly_pr_number"] == 7


def test_correction_is_never_settled_from_github(fly_env):
    # Red before this fix (observed: the test this replaces asserted it): a
    # correction whose branch moved off the admitted head and whose target PR
    # matched settled as ``updated``, though nothing proved this run pushed it.
    job, rc, _, err, calls = _settle(fly_env, correction=True)
    assert rc == 1 and job.outcome_unknown is True and job.delivery_result is None
    assert b"no result recorded" in err
    assert calls == []  # GitHub is not even read for a correction
    job = _job()
    job.delivery = {"branch": _BRANCH, "pr_number": "7", "head_sha": _ADMITTED}
    assert fly_runner.github_delivery_proof(job, _NEW, [_pr()], _OPENER) is None


def test_a_merged_pr_also_settles(fly_env):
    job, rc, _, _, _ = _settle(fly_env, pulls=[_pr(state="closed", merged_at="2026-11-07")])
    assert rc == 0 and job.delivery_result["delivery_status"] == "opened"


@pytest.mark.parametrize("kw", [
    {"pulls": []},                                            # branch, no PR
    {"pulls": [_pr(7), _pr(8)]},                              # two PRs on the branch
    {"pulls": [_pr(author="someone-else")]},                  # not the opener App
    {"pulls": [_pr(sha="c" * 40)]},                           # PR head is not the branch's
    {"pulls": [_pr(state="closed")]},                         # closed, not merged
    {"sha": None},                                            # branch absent
    {"read_error": RuntimeError("GET /repos -> HTTP 502")},   # GitHub read failed
], ids=["no-pr", "two-prs", "other-author", "head-mismatch", "closed", "no-branch",
        "github-read-failure"])  # fmt: skip
def test_an_unproven_delivery_stays_unknown(fly_env, kw):
    job, rc, _, err, _ = _settle(fly_env, **kw)
    assert rc == 1 and job.outcome_unknown is True and job.delivery_result is None
    assert b"no result recorded" in err


def test_an_unreadable_record_with_github_proof_settles(fly_env):
    job, rc, _, _, _ = _settle(fly_env, record_error=fly_runner.FlyResultUnreadable("x"))
    assert rc == 0 and job.delivery_result["delivery_status"] == "opened"


def test_an_unreadable_record_without_proof_keeps_its_unknown_notice(fly_env):
    job, rc, _, err, _ = _settle(fly_env, pulls=[],
                                 record_error=fly_runner.FlyResultUnreadable("x"))
    assert rc == 1 and job.outcome_unknown is True and b"outcome is unknown" in err


# ── The default GitHub reader, driven through a fake HTTP layer ─────────────


class _FakeResponse:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


def _fake_github(monkeypatch, routes, *, token="app-token"):
    """Route ``urlopen`` by path prefix to a body (bytes or JSON-able) or an
    HTTP status (int). Records every request and the identity asked for."""
    import urllib.error

    from lib import github_app_token as gat

    seen = {"identity": [], "requests": []}

    def identity_token(identity, repo=None):
        seen["identity"].append((identity, repo))
        if isinstance(token, Exception):
            raise token
        return token

    def urlopen(req, timeout=None):
        path = req.full_url[len(fly_runner.GITHUB_API):]
        seen["requests"].append((req.get_method(), path, req.get_header("Authorization")))
        for prefix, answer in routes.items():
            if path.startswith(prefix):
                if isinstance(answer, int):
                    raise urllib.error.HTTPError(req.full_url, answer, "x", {}, None)
                body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
                return _FakeResponse(body)
        raise AssertionError(f"unexpected GitHub request {path}")

    monkeypatch.setattr(gat, "identity_token", identity_token)
    monkeypatch.setattr(fly_runner.urllib.request, "urlopen", urlopen)
    return seen


def _reader_job(branch=_BRANCH):
    job = _job()
    job.delivery = {"branch": branch, "base_branch": "main"}
    return job


def test_read_github_delivery_requests_branch_and_pulls_as_app(fly_env, monkeypatch):
    # Red before this fix (inferred, not observed): no test called
    # read_github_delivery, so a wrong identity, an unquoted branch or a wrong
    # pulls query would have passed every settlement test, which inject the
    # reader.
    from lib import github_app_token as gat

    branch = "cicada/task #1"
    quoted = "cicada%2Ftask%20%231"
    seen = _fake_github(monkeypatch, {
        f"/repos/owner/repo/branches/{quoted}": {"commit": {"sha": _NEW}},
        "/repos/owner/repo/pulls?": [_pr(ref=branch)],
    })
    sha, pulls = fly_runner.read_github_delivery(_reader_job(branch))
    assert seen["identity"] == [(gat.PR_OPENER_IDENTITY, "owner/repo")]
    assert [(m, p) for m, p, _ in seen["requests"]] == [
        ("GET", f"/repos/owner/repo/branches/{quoted}"),
        ("GET", "/repos/owner/repo/pulls?state=all&per_page=100"
                "&head=owner%3Acicada%2Ftask%20%231"),
    ]
    assert all(auth == "Bearer app-token" for _, _, auth in seen["requests"])
    assert sha == _NEW and pulls == [_pr(ref=branch)]
    got = fly_runner.github_delivery_proof(_reader_job(branch), sha, pulls, _OPENER)
    assert got["delivery_status"] == "opened" and got["pr_number"] == 7


def test_read_github_delivery_branch_404_is_unproven(fly_env, monkeypatch):
    # Red before this fix (inferred, not observed): untested, a 404 raising or
    # reading as an existing branch would have gone unnoticed.
    seen = _fake_github(monkeypatch, {"/repos/owner/repo/branches/": 404})
    job = _reader_job()
    sha, pulls = fly_runner.read_github_delivery(job)
    assert (sha, pulls) == (None, [])
    assert len(seen["requests"]) == 1  # no pulls read for an absent branch
    assert fly_runner.github_delivery_proof(job, sha, pulls, _OPENER) is None


@pytest.mark.parametrize("case", ["http-500", "token-mint-failure", "malformed-json"])
def test_read_github_delivery_errors_are_unproven(fly_env, monkeypatch, case):
    # Red before this fix (inferred, not observed): untested, an error that
    # read_github_delivery swallowed into an empty answer, or that escaped the
    # settlement, would have gone unnoticed.
    routes = {"/repos/owner/repo/branches/": {"commit": {"sha": _NEW}},
              "/repos/owner/repo/pulls?": [_pr()]}
    token = "app-token"
    if case == "http-500":
        routes["/repos/owner/repo/pulls?"] = 500
    elif case == "malformed-json":
        routes["/repos/owner/repo/branches/"] = b"{not json"
    else:
        token = RuntimeError("mint failed")
    _fake_github(monkeypatch, routes, token=token)
    with pytest.raises(Exception):
        fly_runner.read_github_delivery(_reader_job())
    # Through the settlement, with the default reader: unknown (None), never
    # no_changes or a failure.
    executor, _, _ = make_executor(FakeFly())
    executor._read_github = fly_runner.read_github_delivery
    executor._opener_login = lambda: _OPENER
    job = _reader_job()
    assert asyncio.run(executor._settle_from_github(job)) is None
    assert job.delivery_result is None
def test_quoted_analysis_argv_removes_all_tools_and_configuration():
    argv = fly_runner.confined_analysis_argv(["claude", "--print", "--mcp-config",
                                               fly_runner.MCP_CONFIG_PLACEHOLDER])
    assert argv[argv.index("--tools") + 1] == ""
    assert "--mcp-config" not in argv
    assert "--strict-mcp-config" in argv
    denied = argv[argv.index("--disallowed-tools") + 1].split(",")
    for tool in ("Bash", "Edit", "Write", "WebFetch", "Task"):
        assert tool in denied
