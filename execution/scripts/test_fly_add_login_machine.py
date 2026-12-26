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
                                "size_gb": 1, "encrypted": True,
                                "attached_machine_id": "source1"}]
        self.calls = []
        self.bad_machine_list = False
        self.machine_list_response = None

    async def request(self, method, path):
        self.calls.append((method, path))
        if method != "GET":
            raise AssertionError("the plan attempted a Fly write")
        if path == "/machines":
            if self.machine_list_response is not None:
                return copy.deepcopy(self.machine_list_response)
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
    # The label that keeps the reaper off the machine until it is configured.
    assert "--metadata ateles_login_provider=claude" in out
    assert "--rootfs-size 2" in out
    assert "$0.45/month" in out
    assert "fly ssh console" in out
    assert "CLAUDE_CODE_OAUTH_TOKEN=" in out
    assert "APIS_FLY_CLAUDE_MACHINE_IDS" in out
    assert "not counted by runner admission or its monthly cap" in out
    assert "until the multi-machine runner change is deployed" in out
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
    ("missing_mounts", "mounts are unreadable"),
    ("mismatched_detail_state", "detail is missing or mismatched"),
    ("conflicting_attachment", "attached to another machine"),
    ("unattached_source", "attachment owner is missing"),
    ("missing_attachment", "invalid record"),
    ("invalid_attachment", "invalid record"),
    ("unreadable_volume_list", "volume listing is unreadable"),
    ("duplicate_volume", "volume listing repeats an ID"),
    ("bad_detail_id", "detail is missing or mismatched"),
    ("bad_detail_config", "detail is missing or mismatched"),
    ("bad_source_region", "source region or image is unreadable"),
    ("bad_mounts_type", "mounts are unreadable"),
    ("bad_mount_volume", "invalid mount"),
    ("bad_mount_path", "invalid mount"),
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
    elif break_state == "missing_mounts":
        del fake.records["other1"]["config"]["mounts"]
    elif break_state == "mismatched_detail_state":
        fake.records["other1"]["state"] = "started"
    elif break_state == "conflicting_attachment":
        fake.volume_records[0]["attached_machine_id"] = "other1"
    elif break_state == "unattached_source":
        fake.volume_records[0]["attached_machine_id"] = None
    elif break_state == "missing_attachment":
        del fake.volume_records[0]["attached_machine_id"]
    elif break_state == "invalid_attachment":
        fake.volume_records[0]["attached_machine_id"] = ["source1"]
    elif break_state == "unreadable_volume_list":
        fake.volume_records = {"volumes": []}
    elif break_state == "duplicate_volume":
        fake.volume_records.append(copy.deepcopy(fake.volume_records[0]))
    elif break_state == "bad_detail_id":
        fake.records["other1"]["id"] = "wrong"
    elif break_state == "bad_detail_config":
        fake.records["other1"]["config"] = []
    elif break_state == "bad_source_region":
        fake.records["source1"]["region"] = 1
    elif break_state == "bad_mounts_type":
        fake.records["other1"]["config"]["mounts"] = {}
    elif break_state == "bad_mount_volume":
        fake.records["other1"]["config"]["mounts"] = [
            {"volume": 1, "path": "/data"}]
    elif break_state == "bad_mount_path":
        fake.records["other1"]["config"]["mounts"] = [
            {"volume": "vol_other", "path": 1}]
    assert helper.main(["plan", "--provider", "claude"], access=fake) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert reason in captured.err
    assert all(method == "GET" for method, _ in fake.calls)


@pytest.mark.parametrize("field,value", [
    ("id", None),
    ("name", 3),
    ("region", "unexpected"),
    ("size_gb", True),
    ("encrypted", "true"),
    ("attached_machine_id", "bad id"),
])
def test_plan_refuses_malformed_volume_fields(setup, capsys, field, value):
    fake, _ = setup
    fake.volume_records[0][field] = value
    assert helper.main(["plan", "--provider", "claude"], access=fake) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "volume listing contains an invalid record" in captured.err


@pytest.mark.parametrize("listing,reason", [
    ({"machines": []}, "listing is missing or unreadable"),
    ([{"id": "source1", "state": None}], "listing contains an invalid record"),
    ([{"id": "bad id", "state": "stopped"}], "listing contains an invalid record"),
    ([{"id": "source1", "state": "bad state"}], "listing contains an invalid record"),
    ([{"id": "source1", "state": "stopped"},
      {"id": "source1", "state": "stopped"}], "listing repeats an ID"),
])
def test_plan_refuses_malformed_machine_listing(setup, capsys, listing, reason):
    fake, _ = setup
    fake.machine_list_response = listing
    assert helper.main(["plan", "--provider", "claude"], access=fake) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert reason in captured.err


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


def _ids_config(monkeypatch, single=None, plural=None):
    for name, value in (("APIS_FLY_CLAUDE_MACHINE_ID", single),
                        ("APIS_FLY_CLAUDE_MACHINE_IDS", plural)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    return helper.fly_runner.FlyConfig.from_env()


@pytest.mark.parametrize("single, plural, expected", [
    ("source1", None, ["source1"]),
    (None, "source1,other1", ["source1", "other1"]),
    (None, " source1 , other1 ", ["source1", "other1"]),
])
def test_configured_ids_reads_singular_or_plural(setup, monkeypatch, single, plural, expected):
    assert helper.configured_ids(_ids_config(monkeypatch, single, plural)) == expected


@pytest.mark.parametrize("single, plural, reason", [
    ("source1", "source1,other1", "are both set"),
    ("source1", "other1", "are both set"),
    (None, "source1,bad id", "missing or malformed"),
    ("bad/id", None, "missing or malformed"),
    (None, "source1,source1", "missing or malformed"),
    (None, "source1,,other1", "missing or malformed"),
    (None, None, "missing or malformed"),
    ("", None, "missing or malformed"),
    (None, "", "missing or malformed"),
])
def test_configured_ids_refuses_what_the_runner_refuses(setup, monkeypatch, single, plural, reason):
    with pytest.raises(helper.PlanError, match=reason):
        helper.configured_ids(_ids_config(monkeypatch, single, plural))


def test_plan_runs_from_plural_only_setting(setup, monkeypatch, capsys):
    fake, _ = setup
    monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_IDS", "source1,other1")
    assert helper.main(["plan", "--provider", "claude"], access=fake) == 0
    out = capsys.readouterr().out
    assert "Source: machine source1" in out
    assert "IDs checked by this helper: source1,other1." in out


def test_plan_refuses_both_settings_with_a_specific_reason(setup, monkeypatch, capsys):
    fake, _ = setup
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_IDS", "source1,other1")
    assert helper.main(["plan", "--provider", "claude"], access=fake) == 1
    assert "machine ID settings are both set" in capsys.readouterr().err
    assert fake.calls == []


def test_claude_plan_is_byte_for_byte_unchanged(setup, capsys):
    fake, _ = setup
    assert helper.main(["plan", "--provider", "claude"], access=fake) == 0
    golden = SCRIPT.with_name("fixtures") / "fly_add_login_machine_claude_plan.txt"
    assert capsys.readouterr().out == golden.read_text()


@pytest.mark.parametrize("provider,login", [
    ("codex", "CODEX_HOME=/data/codex codex login --device-auth"),
    ("cursor", "HOME=/data/cursor cursor-agent login"),
])
def test_new_provider_plan_is_read_only(setup, monkeypatch, capsys, provider, login):
    fake, tmp_path = setup
    monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
    monkeypatch.setenv(f"APIS_FLY_{provider.upper()}_MACHINE_ID", "source1")
    fake.records["source1"]["config"]["guest"] = {
        "cpu_kind": "shared", "cpus": 2, "memory_mb": 2048}
    assert helper.main(["plan", "--provider", provider], access=fake) == 0
    out = capsys.readouterr().out
    assert f"fly volumes create {provider}_login_new --app test-app --region ams --size 1" in out
    assert f"--metadata ateles_login_provider={provider}" in out
    assert "--vm-cpu-kind shared --vm-cpus 2 --vm-memory 2048" in out
    assert login in out
    assert "find /data/" in out and "-printf" in out
    assert f"APIS_FLY_{provider.upper()}_MACHINE_IDS=source1,%s" in out
    assert "launchctl kickstart -k gui/$(id -u)/com.ateles.apis" in out
    assert fake.calls == [("GET", "/machines"), ("GET", "/volumes"),
                          ("GET", "/machines/source1"), ("GET", "/machines/other1")]
    assert not (tmp_path / "ledger.json").exists()


@pytest.mark.parametrize("provider", ["claude", "codex", "cursor"])
def test_plan_prints_when_source_size_matches_runner(setup, monkeypatch, capsys, provider):
    fake, _ = setup
    if provider != "claude":
        monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
        monkeypatch.setenv(f"APIS_FLY_{provider.upper()}_MACHINE_ID", "source1")
        fake.records["source1"]["config"]["guest"] = {
            "cpu_kind": "shared", "cpus": 2, "memory_mb": 2048}
    fake.volume_records[0]["size_gb"] = 3
    config = helper.fly_runner.FlyConfig.from_env()
    config.login_volume_gb = 3
    monkeypatch.setattr(helper.fly_runner.FlyConfig, "from_env", lambda: config)

    assert helper.main(["plan", "--provider", provider], access=fake) == 0
    out = capsys.readouterr().out
    assert f"fly volumes create {provider}_login_new --app test-app --region ams --size 3" in out
    assert all(method == "GET" for method, _ in fake.calls)


@pytest.mark.parametrize("provider", ["claude", "codex", "cursor"])
@pytest.mark.parametrize("source_size,configured_size", [(3, 1), (1, 3)])
def test_plan_refuses_source_volume_size_mismatch(
        setup, monkeypatch, capsys, provider, source_size, configured_size):
    fake, _ = setup
    if provider != "claude":
        monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
        monkeypatch.setenv(f"APIS_FLY_{provider.upper()}_MACHINE_ID", "source1")
        fake.records["source1"]["config"]["guest"] = {
            "cpu_kind": "shared", "cpus": 2, "memory_mb": 2048}
    fake.volume_records[0]["size_gb"] = source_size
    config = helper.fly_runner.FlyConfig.from_env()
    config.login_volume_gb = configured_size
    monkeypatch.setattr(helper.fly_runner.FlyConfig, "from_env", lambda: config)

    assert helper.main(["plan", "--provider", provider], access=fake) == 1

    captured = capsys.readouterr()
    assert not captured.out
    assert f"{source_size} GB" in captured.err
    assert f"{configured_size} GB" in captured.err
    assert "create the volume at the configured size" in captured.err
    assert "change the setting in a reviewed change first" in captured.err
    assert all(method == "GET" for method, _ in fake.calls)


@pytest.mark.parametrize("provider", ["codex", "cursor"])
def test_new_provider_refuses_missing_source(setup, monkeypatch, capsys, provider):
    fake, _ = setup
    monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
    assert helper.main(["plan", "--provider", provider], access=fake) == 1
    assert f"no existing {provider} machine" in capsys.readouterr().err
    assert fake.calls == []


@pytest.mark.parametrize("provider", ["codex", "cursor"])
def test_new_provider_refuses_unsafe_id(setup, monkeypatch, capsys, provider):
    fake, _ = setup
    monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
    monkeypatch.setenv(f"APIS_FLY_{provider.upper()}_MACHINE_ID", "bad/id")
    assert helper.main(["plan", "--provider", provider], access=fake) == 1
    assert "missing or malformed" in capsys.readouterr().err
    assert fake.calls == []


@pytest.mark.parametrize("provider", ["codex", "cursor"])
def test_new_provider_copies_unencrypted_volume_setting(setup, monkeypatch, capsys, provider):
    fake, _ = setup
    monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
    monkeypatch.setenv(f"APIS_FLY_{provider.upper()}_MACHINE_ID", "source1")
    fake.records["source1"]["config"]["guest"] = {
        "cpu_kind": "shared", "cpus": 2, "memory_mb": 2048}
    fake.volume_records[0]["encrypted"] = False
    assert helper.main(["plan", "--provider", provider], access=fake) == 0
    out = capsys.readouterr().out
    assert "fly volumes create " in out
    assert "--no-encryption" in out


@pytest.mark.parametrize("provider", ["codex", "cursor"])
def test_new_provider_refuses_unsafe_region(setup, monkeypatch, capsys, provider):
    fake, _ = setup
    monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
    monkeypatch.setenv(f"APIS_FLY_{provider.upper()}_MACHINE_ID", "source1")
    fake.records["source1"]["region"] = "bad region"
    assert helper.main(["plan", "--provider", provider], access=fake) == 1
    assert "source region or image is unreadable" in capsys.readouterr().err
    assert not fake.calls or all(method == "GET" for method, _ in fake.calls)


@pytest.mark.parametrize("provider", ["codex", "cursor"])
def test_new_provider_refuses_unsafe_app(setup, monkeypatch, capsys, provider):
    fake, _ = setup
    monkeypatch.delenv("APIS_FLY_CLAUDE_MACHINE_ID")
    monkeypatch.setenv(f"APIS_FLY_{provider.upper()}_MACHINE_ID", "source1")
    monkeypatch.setenv("APIS_FLY_APP", "bad app")
    assert helper.main(["plan", "--provider", provider], access=fake) == 1
    assert "APIS_FLY_APP" in capsys.readouterr().err
    assert fake.calls == []
