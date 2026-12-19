"""Offline checks for the read-only Claude login-machine plan."""

import copy
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("fly_add_login_machine.py")
spec = importlib.util.spec_from_file_location("fly_add_login_machine", SCRIPT)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


class FakeFly:
    def __init__(self):
        self.records = {
            "source1": {"id": "source1", "state": "stopped", "region": "ams",
                        "config": {"image": "registry.fly.io/runner:one",
                                   "mounts": [{"volume": "vol_source", "path": "/data"}]}},
            "other1": {"id": "other1", "state": "stopped", "region": "ams",
                       "config": {"image": "registry.fly.io/runner:one", "mounts": []}},
        }
        self.volume_records = [{"id": "vol_source", "name": "claude_login", "region": "ams",
                                "size_gb": 1, "encrypted": True}]
        self.calls = []
        self.bad_machine_list = False

    async def request(self, method, path):
        self.calls.append((method, path))
        if method != "GET":
            raise AssertionError("the plan attempted a Fly write")
        if path == "/machines":
            if self.bad_machine_list:
                return [{"id": "source1"}]
            return [{"id": mid, "state": "stopped"} for mid in self.records]
        if path == "/volumes":
            return copy.deepcopy(self.volume_records)
        if path.startswith("/machines/"):
            return copy.deepcopy(self.records.get(path.removeprefix("/machines/")))
        raise AssertionError(path)

    async def machines(self):
        return await self.request("GET", "/machines")

    async def machine(self, mid):
        return await self.request("GET", f"/machines/{mid}")

    async def volumes(self):
        return await self.request("GET", "/volumes")


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("APIS_FLY_APP", "test-app")
    monkeypatch.setenv("APIS_FLY_API_TOKEN", "private-token")
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_ID", "source1")
    monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_IDS", raising=False)
    monkeypatch.setenv("APIS_FLY_LEDGER_FILE", str(tmp_path / "ledger.json"))
    return FakeFly(), tmp_path


def test_plan_prints_operator_commands_and_never_writes(setup, capsys):
    fake, tmp_path = setup
    assert helper.main(["plan", "--provider", "claude"], access=fake) == 0
    out = capsys.readouterr().out
    assert "fly volumes create claude_login_new" in out
    assert "fly machine create registry.fly.io/runner:one sleep 900" in out
    assert "${NEW_VOLUME_ID}:/data" in out
    assert "--rootfs-size 2" in out
    assert "$0.45/month" in out
    assert "fly ssh console" in out
    assert "CLAUDE_CODE_OAUTH_TOKEN=" in out
    assert "APIS_FLY_CLAUDE_MACHINE_IDS" in out
    assert "before using it" in out
    assert fake.calls == [("GET", "/machines"), ("GET", "/volumes"),
                          ("GET", "/machines/source1"), ("GET", "/machines/other1")]
    assert not (tmp_path / "ledger.json").exists()


def test_fly_access_rejects_every_non_get_request(setup, monkeypatch):
    fake, _ = setup

    class Client:
        def __init__(self, _config):
            pass

        async def list(self):
            return await fake.request("GET", "/machines")

        async def get(self, mid):
            return await fake.request("GET", f"/machines/{mid}")

        async def _call(self, method, path):
            return await fake.request(method, path)

    monkeypatch.setattr(helper.fly_runner, "FlyMachinesClient", Client)
    assert helper.main(["plan", "--provider", "claude"]) == 0
    assert fake.calls and all(method == "GET" for method, _ in fake.calls)


@pytest.mark.parametrize("break_state,reason", [
    ("missing_volume", "source Claude volume is absent"),
    ("shared_volume", "source Claude volume is shared"),
    ("bad_mount", "invalid mount"),
    ("missing_detail", "detail is missing"),
    ("bad_volume_row", "invalid record"),
    ("bad_machine_list", "machine listing contains an invalid record"),
    ("busy_source", "not stopped and free"),
    ("missing_image", "image is unreadable"),
])
def test_plan_refuses_incomplete_or_unexpected_state(setup, capsys, break_state, reason):
    fake, _ = setup
    if break_state == "missing_volume":
        fake.volume_records = []
    elif break_state == "shared_volume":
        fake.records["other1"]["config"]["mounts"] = [
            {"volume": "vol_source", "path": "/data"}]
    elif break_state == "bad_mount":
        fake.records["other1"]["config"]["mounts"] = [{}]
    elif break_state == "missing_detail":
        fake.records["other1"] = None
    elif break_state == "bad_volume_row":
        fake.volume_records.append({"id": "vol_broken"})
    elif break_state == "bad_machine_list":
        fake.bad_machine_list = True
    elif break_state == "busy_source":
        fake.records["source1"]["config"]["files"] = [{"guest_path": "/run/job/x"}]
    elif break_state == "missing_image":
        del fake.records["source1"]["config"]["image"]
    assert helper.main(["plan", "--provider", "claude"], access=fake) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert reason in captured.err
    assert all(method == "GET" for method, _ in fake.calls)


def test_plan_refuses_alternate_api_base_before_any_request(setup, monkeypatch, capsys):
    fake, _ = setup
    monkeypatch.setenv("APIS_FLY_API_BASE", "https://example.invalid")
    assert helper.main(["plan", "--provider", "claude"], access=fake) == 1
    assert "APIS_FLY_API_BASE" in capsys.readouterr().err
    assert fake.calls == []


def test_create_and_login_are_not_commands(setup):
    fake, _ = setup
    for command in ("create", "login"):
        with pytest.raises(SystemExit):
            helper.main([command, "--provider", "claude"], access=fake)
    assert fake.calls == []
