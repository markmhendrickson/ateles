"""Offline behavior checks for provisioning Claude login machines."""

import asyncio
import copy
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("fly_add_login_machine.py")
spec = importlib.util.spec_from_file_location("fly_add_login_machine", SCRIPT)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class FakeAccess:
    def __init__(self):
        self.source = {
            "id": "source1", "state": "stopped", "region": "ams",
            "config": {"image": "registry/image:1", "guest": {"cpus": 2},
                       "mounts": [{"volume": "vol-source", "path": "/data"}],
                       "env": {"SECRET": "private-value"},
                       "files": [{"guest_path": "/run/job/secret", "raw_value": "private-value"}],
                       "metadata": {"ateles_run_id": "", "other": "private-value"}},
        }
        self.made = []
        self.calls = []
        self.reads = []
        self.bad_volumes = False
        self.fail_machine = False
        self.fail_stop = False

    async def machine(self, mid):
        self.reads.append(("machine", mid))
        if mid not in ("source1", "new1"):
            return None
        machine = copy.deepcopy(self.source)
        machine["id"] = mid
        machine["name"] = "claude-login-test-1" if mid == "new1" else "claude-source"
        return machine

    async def machines(self):
        self.reads.append(("machines",))
        return [{"id": "source1", "state": "stopped", "config": self.source["config"]}]

    async def volumes(self):
        self.reads.append(("volumes",))
        if self.bad_volumes:
            return helper.volume_list([{"id": "vol-source"}])
        return [{"id": "vol-source", "name": "claude-old", "size_gb": 1,
                 "region": "ams", "encrypted": True}]

    async def create_volume(self, name, region):
        self.made.append(("volume", name, region))
        return "vol-new"

    async def create_machine(self, name, region, source, volume_id):
        if self.fail_machine:
            raise RuntimeError("fly said: private-detail")
        self.made.append(("machine", name, region, helper.clean_config(source, volume_id)))
        return "new1"

    async def acquire(self, mid):
        self.calls.append(("acquire", mid))
        return "nonce"

    async def release(self, mid, nonce):
        self.calls.append(("release", mid))

    async def start(self, mid, nonce=""):
        self.calls.append(("start", mid))

    async def stop(self, mid, nonce=""):
        self.calls.append(("stop", mid))
        if self.fail_stop:
            raise RuntimeError("fly said: private-detail")

    async def hold(self, mid, nonce):
        self.calls.append(("hold", mid))

    async def clear_hold(self, mid, nonce):
        self.calls.append(("clear_hold", mid))


HELD_LOGIN = [("acquire", "new1"), ("hold", "new1"), ("start", "new1"),
              ("stop", "new1"), ("clear_hold", "new1"), ("release", "new1")]


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("APIS_FLY_APP", "test-app")
    monkeypatch.setenv("APIS_FLY_API_TOKEN", "api-private")
    monkeypatch.setenv("APIS_FLY_IMAGE", "registry/image:1")
    monkeypatch.setenv("APIS_FLY_REGION", "ams")
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_ID", "source1")
    monkeypatch.setenv("APIS_FLY_LEDGER_FILE", str(tmp_path / "ledger.json"))
    return FakeAccess()


def test_plan_lists_source_cost_and_setting_without_writes(setup, capsys, tmp_path):
    assert helper.main(["plan", "--provider", "claude", "--count", "2"], access=setup) == 0
    out = capsys.readouterr().out
    assert "source1" in out and "vol-source" in out
    assert "1 GB encrypted, region ams" in out and "registry/image:1" in out
    assert "$0.30/month" in out and "per hour × job hours" in out
    assert "APIS_FLY_CLAUDE_MACHINE_IDS=source1," in out
    assert not setup.made and not list(tmp_path.iterdir())


@pytest.mark.parametrize("argv", [
    ["create", "--provider", "claude", "--count", "1"],
    ["create", "--provider", "claude", "--count", "5", "--yes"],
])
def test_create_refuses_missing_yes_or_count_above_four(setup, argv):
    assert helper.main(argv, access=setup) == 1
    assert not setup.made


def test_create_refuses_daily_cap_and_budget(setup, monkeypatch):
    monkeypatch.setenv("APIS_FLY_MAX_MACHINES_PER_DAY", "1")
    assert helper.main(["create", "--provider", "claude", "--count", "2", "--yes"], access=setup) == 1
    monkeypatch.setenv("APIS_FLY_MAX_MACHINES_PER_DAY", "50")
    monkeypatch.setenv("APIS_FLY_MONTHLY_BUDGET_USD", "0.01")
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"], access=setup) == 1
    assert not setup.made


def test_create_refuses_unreadable_source(setup):
    setup.source["config"].pop("image")
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"], access=setup) == 1
    assert not setup.made


def test_create_copies_safe_config_and_strips_credentials(setup, capsys):
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"], access=setup) == 0
    config = setup.made[1][3]
    assert config["image"] == "registry/image:1"
    assert config["mounts"] == [{"volume": "vol-new", "path": "/data"}]
    assert config["guest"] == {"cpu_kind": "shared", "cpus": 2, "memory_mb": 2048}
    assert config["auto_destroy"] is False and config["restart"] == {"policy": "no"}
    assert "private-value" not in repr(config)
    assert "APIS_FLY_CLAUDE_MACHINE_IDS=source1,new1" in capsys.readouterr().out


def test_login_writes_stdin_only_verifies_mode_and_size_and_stops(setup, monkeypatch, capsys):
    setup.source["config"].pop("env")
    setup.source["config"].pop("files")
    setup.source["config"].pop("metadata")
    token = "private-oauth-token"
    monkeypatch.setattr(helper.getpass, "getpass", lambda _: token)
    seen = []

    def fake_ssh(config, mid, command, data=b""):
        seen.append((mid, command, data))
        if data:
            assert "os.chmod(d, 0o700)" in command
            assert "os.fchmod(out.fileno(), 0o600)" in command
            return subprocess.CompletedProcess([], 0, b"", b"")
        if "os.stat" in command:
            return subprocess.CompletedProcess([], 0, f"600:{len(token)}\n".encode(), b"")
        return subprocess.CompletedProcess([], 0, b"authenticated\n", b"")

    monkeypatch.setattr(helper, "ssh", fake_ssh)
    assert helper.main(["login", "--provider", "claude", "--machine", "new1"], access=setup) == 0
    assert setup.calls == HELD_LOGIN
    assert len(seen) == 3 and seen[0][2] == token.encode()
    assert "os.stat" in seen[1][1] and seen[1][2] == b""
    assert seen[2][1] == f"python3 -c {helper.shlex.quote(helper.REMOTE_AUTH)}" and seen[2][2] == b""
    assert all(token not in command and token not in mid for mid, command, _ in seen)
    out = capsys.readouterr().out
    assert token not in out and "file mode 600" in out and "auth status: ok" in out
    assert token not in repr(setup.calls)
    assert token not in repr(os.environ)


def test_login_refuses_busy_machine_before_prompt(setup, monkeypatch):
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_IDS", "source1,new1")
    setup.source["config"]["metadata"]["ateles_run_id"] = "other-run"
    monkeypatch.setattr(helper.getpass, "getpass", lambda _: pytest.fail("must not prompt"))
    assert helper.main(["login", "--provider", "claude", "--machine", "new1"], access=setup) == 1
    assert not setup.calls


def test_ssh_passes_token_only_on_stdin(setup, monkeypatch):
    token = b"private-oauth-token"
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(helper.subprocess, "run", run)
    config = helper.fly_runner.FlyConfig.from_env()
    helper.ssh(config, "new1", "python3 -c 'print(1)'", token)
    argv, kwargs = calls[0]
    assert kwargs["input"] == token
    assert token.decode() not in repr(argv) and token.decode() not in repr(kwargs["env"])
    assert "APIS_FLY_API_TOKEN" not in kwargs["env"]
    assert kwargs["env"]["FLY_API_TOKEN"] == "api-private"


def test_login_stops_and_releases_when_ssh_fails(setup, monkeypatch, capsys):
    for key in ("env", "files", "metadata"):
        setup.source["config"].pop(key)
    monkeypatch.setattr(helper.getpass, "getpass", lambda _: "private-oauth-token")
    monkeypatch.setattr(helper, "ssh", lambda *a, **k: subprocess.CompletedProcess([], 1, b"", b"secret text"))
    assert helper.main(["login", "--provider", "claude", "--machine", "new1"], access=setup) == 1
    assert setup.calls == HELD_LOGIN
    assert "private-oauth-token" not in capsys.readouterr().err


def test_create_counts_its_own_launches_against_next_invocation(setup, monkeypatch):
    monkeypatch.setenv("APIS_FLY_MAX_MACHINES_PER_DAY", "1")
    args = ["create", "--provider", "claude", "--count", "1", "--yes"]
    assert helper.main(args, access=setup) == 0
    assert helper.main(args, access=setup) == 1
    assert len([item for item in setup.made if item[0] == "machine"]) == 1
