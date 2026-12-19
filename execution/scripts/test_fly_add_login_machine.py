"""Offline behavior checks for provisioning Claude login machines."""

import asyncio
import copy
import dataclasses
import importlib.util
import os
import subprocess
import threading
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
    assert not setup.made and not (tmp_path / "ledger.json").exists()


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


def _login_ready(setup):
    for key in ("env", "files", "metadata"):
        setup.source["config"].pop(key)


def _fake_ssh(token, seen, auth_rc=0):
    def fake(config, mid, command, data=b""):
        seen.append((mid, command, data))
        if data:
            return subprocess.CompletedProcess([], 0, b"", b"")
        if "os.stat" in command:
            return subprocess.CompletedProcess([], 0, f"600:{len(token)}\n".encode(), b"")
        return subprocess.CompletedProcess([], auth_rc, b"", b"")
    return fake


@pytest.mark.parametrize("argv", [
    ["plan", "--provider", "claude", "--count", "1"],
    ["create", "--provider", "claude", "--count", "1", "--yes"],
    ["login", "--provider", "claude", "--machine", "new1"],
])
def test_changed_api_base_refuses_every_command_and_sends_nothing(setup, monkeypatch, capsys, argv):
    monkeypatch.setenv("APIS_FLY_API_BASE", "https://elsewhere.example/v1")
    monkeypatch.setattr(helper.getpass, "getpass", lambda _: pytest.fail("must not prompt"))
    assert helper.main(argv, access=setup) == 1
    assert not setup.reads and not setup.made and not setup.calls
    assert "APIS_FLY_API_BASE is not the Fly Machines API; nothing was sent" in capsys.readouterr().err


def test_failed_auth_verification_exits_nonzero_with_next_step(setup, monkeypatch, capsys, caplog):
    _login_ready(setup)
    token = "private-oauth-token"
    monkeypatch.setattr(helper.getpass, "getpass", lambda _: token)
    seen = []
    monkeypatch.setattr(helper, "ssh", _fake_ssh(token, seen, auth_rc=1))
    assert helper.main(["login", "--provider", "claude", "--machine", "new1"], access=setup) == 1
    captured = capsys.readouterr()
    assert "claude auth status: failed" in captured.out
    assert ("rerun login; do not add this machine id to APIS_FLY_CLAUDE_MACHINE_IDS"
            in captured.err)
    assert setup.calls == HELD_LOGIN
    auth_command = seen[2][1]
    assert seen[2][2] == b"" and "CLAUDE_CODE_OAUTH_TOKEN" in auth_command
    for text in (captured.out, captured.err, caplog.text, repr(seen[1:]), seen[0][1]):
        assert token not in text


def test_remote_auth_passes_stored_token_only_in_child_env(tmp_path):
    token = "private-oauth-token"
    token_file = tmp_path / "oauth_token"
    token_file.write_text(token + "\n")
    record = tmp_path / "record"
    fake = tmp_path / "bin" / "claude"
    fake.parent.mkdir()
    fake.write_text("#!/usr/bin/env python3\nimport os, sys\n"
                    f"open({str(record)!r}, 'w').write(repr(sys.argv) + '|' + "
                    "os.environ.get('CLAUDE_CODE_OAUTH_TOKEN', ''))\n")
    fake.chmod(0o755)
    script = helper.REMOTE_AUTH.replace(repr(helper.fly_runner.CLAUDE_TOKEN_FILE), repr(str(token_file)))
    child_path = {"PATH": f"{fake.parent}:{os.path.dirname(helper.sys.executable)}:/usr/bin:/bin"}
    result = subprocess.run([helper.sys.executable, "-c", script], env=child_path,
                            capture_output=True, check=False)
    assert result.returncode == 0
    assert token not in (result.stdout + result.stderr).decode()
    argv, child_token = record.read_text().split("|")
    assert child_token == token and token not in argv


@pytest.mark.parametrize("argv, message", [
    (["create", "--provider", "claude", "--count", "1"], "create requires --yes"),
    (["create", "--provider", "claude", "--count", "0", "--yes"], "count must be between 1 and 4"),
    (["create", "--provider", "claude", "--count", "5", "--yes"], "count must be between 1 and 4"),
])
def test_refusals_print_their_own_message(setup, capsys, argv, message):
    assert helper.main(argv, access=setup) == 1
    assert f"Fly login helper failed: {message}" in capsys.readouterr().err
    assert not setup.made


def test_cap_and_budget_messages_say_nothing_was_consumed(setup, monkeypatch, capsys):
    monkeypatch.setenv("APIS_FLY_MAX_MACHINES_PER_DAY", "1")
    assert helper.main(["create", "--provider", "claude", "--count", "2", "--yes"], access=setup) == 1
    assert ("APIS_FLY_MAX_MACHINES_PER_DAY would be exceeded; nothing was created and no "
            "capacity was consumed") in capsys.readouterr().err
    monkeypatch.setenv("APIS_FLY_MAX_MACHINES_PER_DAY", "50")
    monkeypatch.setenv("APIS_FLY_MONTHLY_BUDGET_USD", "0.01")
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"], access=setup) == 1
    assert ("APIS_FLY_MONTHLY_BUDGET_USD would be exceeded; nothing was created and no "
            "capacity was consumed") in capsys.readouterr().err


def test_unreadable_source_and_volume_listing_messages(setup, capsys):
    setup.bad_volumes = True
    assert helper.main(["plan", "--provider", "claude", "--count", "1"], access=setup) == 1
    assert "Fly login helper failed: Fly volume listing has an invalid record" in capsys.readouterr().err
    setup.bad_volumes = False
    setup.source["config"].pop("image")
    assert helper.main(["plan", "--provider", "claude", "--count", "1"], access=setup) == 1
    assert "Fly login helper failed: source machine config is unreadable" in capsys.readouterr().err


def test_machine_failure_after_volume_names_created_ids_and_no_retry(setup, capsys):
    setup.fail_machine = True
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"], access=setup) == 1
    err = capsys.readouterr().err
    assert ("machine creation failed after volume vol-new was created; created so far: "
            "volumes vol-new, machines none; its storage commitment stays recorded; "
            "creation is not retried") in err
    assert "private-detail" not in err


def test_unconfirmed_stop_after_token_write_says_token_stored(setup, monkeypatch, capsys):
    _login_ready(setup)
    token = "private-oauth-token"
    monkeypatch.setattr(helper.getpass, "getpass", lambda _: token)
    monkeypatch.setattr(helper, "ssh", _fake_ssh(token, []))
    setup.fail_stop = True
    assert helper.main(["login", "--provider", "claude", "--machine", "new1"], access=setup) == 1
    err = capsys.readouterr().err
    assert "the token was stored but the machine's stopped state is unconfirmed" in err
    assert "private-detail" not in err and token not in err
    assert setup.calls == HELD_LOGIN  # the hold is cleared even though the stop failed


@pytest.mark.parametrize("token", ["", "has space", "x" * 4097, "tab\tin"])
def test_invalid_token_message_does_not_echo_it(setup, monkeypatch, capsys, token):
    _login_ready(setup)
    monkeypatch.setattr(helper.getpass, "getpass", lambda _: token)
    assert helper.main(["login", "--provider", "claude", "--machine", "new1"], access=setup) == 1
    err = capsys.readouterr().err
    assert ("the entered token is invalid (empty, over 4096 bytes, or non-printable) "
            "and was not stored") in err
    assert not token or token not in err
    assert not setup.calls


def test_plan_notes_ids_come_from_create_and_create_ends_with_next_step(setup, capsys):
    assert helper.main(["plan", "--provider", "claude", "--count", "1"], access=setup) == 0
    assert "note: machine ids are assigned by create" in capsys.readouterr().out
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"], access=setup) == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert out[-1] == "next: run each login command, then add the settings line"


def test_hold_precedes_start_and_cleanup_clears_it_on_failure(setup, monkeypatch):
    _login_ready(setup)
    monkeypatch.setattr(helper.getpass, "getpass", lambda _: "private-oauth-token")
    monkeypatch.setattr(helper, "ssh", lambda *a, **k: subprocess.CompletedProcess([], 1, b"", b""))
    assert helper.main(["login", "--provider", "claude", "--machine", "new1"], access=setup) == 1
    assert setup.calls == HELD_LOGIN


def test_machine_left_with_only_the_hold_is_not_busy(setup, monkeypatch):
    _login_ready(setup)
    setup.source["config"]["init"] = {"cmd": list(helper.HOLD_COMMAND)}
    token = "private-oauth-token"
    monkeypatch.setattr(helper.getpass, "getpass", lambda _: token)
    monkeypatch.setattr(helper, "ssh", _fake_ssh(token, []))
    assert helper.main(["login", "--provider", "claude", "--machine", "new1"], access=setup) == 0
    setup.calls.clear()
    setup.source["config"]["env"] = {"JOB": "x"}
    assert helper.main(["login", "--provider", "claude", "--machine", "new1"], access=setup) == 1
    assert not setup.calls


def test_flyaccess_hold_sets_and_clears_only_the_init_command():
    sent = []

    class Client:
        async def get(self, mid):
            return {"id": mid, "state": "stopped",
                    "config": {"image": "i", "init": {"entrypoint": ["e"]}}}

        async def update(self, mid, body, *, nonce=""):
            sent.append(("update", mid, copy.deepcopy(body), nonce))

        async def wait(self, mid, *, state, timeout_s=60):
            sent.append(("wait", mid, state))

    access = helper.FlyAccess.__new__(helper.FlyAccess)
    access.client = Client()
    asyncio.run(access.hold("m1", "n"))
    asyncio.run(access.clear_hold("m1", "n"))
    assert sent[0] == ("update", "m1", {"config": {"image": "i", "init": {
        "entrypoint": ["e"], "cmd": ["sleep", "900"]}}, "skip_launch": True}, "n")
    assert sent[1] == ("wait", "m1", "stopped")
    assert sent[2][2]["config"]["init"] == {"entrypoint": ["e"], "cmd": []}
    assert sent[2][2]["skip_launch"] is True


class SharedVolumes(FakeAccess):
    """Fakes sharing one Fly volume listing that includes what they create."""

    def __init__(self, live, barrier):
        super().__init__()
        self.live = live
        self.barrier = barrier

    async def volumes(self):
        listing = copy.deepcopy(self.live)
        try:
            # Let a second create read the listing before the first creates,
            # when nothing serialises them.
            self.barrier.wait(timeout=0.5)
        except threading.BrokenBarrierError:
            pass
        return listing

    async def create_volume(self, name, region):
        self.made.append(("volume", name, region))
        vid = f"vol-{name}"
        self.live.append({"id": vid, "name": name, "size_gb": 1, "region": region,
                          "encrypted": True})
        return vid


def test_concurrent_creates_admit_only_what_the_budget_allows(setup, monkeypatch):
    # One existing volume ($0.45) plus one new one ($0.45) fits; two do not.
    monkeypatch.setenv("APIS_FLY_MONTHLY_BUDGET_USD", "0.95")
    live = [{"id": "vol-source", "name": "claude-old", "size_gb": 1, "region": "ams",
             "encrypted": True}]
    barrier = threading.Barrier(2)
    fakes = [SharedVolumes(live, barrier) for _ in range(2)]
    results = []

    def run(fake):
        results.append(helper.main(["create", "--provider", "claude", "--count", "1", "--yes"],
                                   access=fake))

    threads = [threading.Thread(target=run, args=(fake,)) for fake in fakes]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(results) == [0, 1]
    assert sum(1 for f in fakes for m in f.made if m[0] == "volume") == 1


def test_runner_admission_after_a_create_prices_the_added_volume(setup, monkeypatch, tmp_path):
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"],
                       access=setup) == 0
    config = helper.fly_runner.FlyConfig.from_env()
    per = (config.login_volume_gb + config.rootfs_gb) * config.storage_gb_month_usd
    worst = 60 * config.rate_per_second_usd
    # Enough for the configured machine's storage and the job, not the new volume.
    tight = dataclasses.replace(config, budget_usd=round(per + worst + per / 2, 4))
    with pytest.raises(helper.fly_runner.FlyRefusal, match="budget"):
        helper.fly_runner.FlyLedger(config.ledger_path).reserve(
            tight, run_id="r1", owner="o1", max_run_seconds=60)
    snap = helper.fly_runner.FlyLedger(config.ledger_path).snapshot()
    assert snap["storage"]["vol-new"]["machine_id"] == "new1"


def test_storage_commitment_is_dropped_only_when_a_read_shows_the_volume_gone(setup, tmp_path):
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"],
                       access=setup) == 0
    ledger = helper.fly_runner.FlyLedger(tmp_path / "ledger.json")
    original = FakeAccess.volumes

    async def with_new(self):
        listing = await original(self)
        return listing + [{"id": "vol-new", "name": "n", "size_gb": 1, "region": "ams",
                           "encrypted": True}]

    setup.volumes = with_new.__get__(setup)
    assert helper.main(["plan", "--provider", "claude", "--count", "1"], access=setup) == 0
    assert "vol-new" in ledger.snapshot()["storage"]
    setup.volumes = original.__get__(setup)
    assert helper.main(["plan", "--provider", "claude", "--count", "1"], access=setup) == 0
    assert "storage" not in ledger.snapshot()


def test_a_listing_without_the_source_volume_keeps_storage_commitments(setup, tmp_path):
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"],
                       access=setup) == 0

    async def empty(self):
        return []

    setup.volumes = empty.__get__(setup)
    assert helper.main(["plan", "--provider", "claude", "--count", "1"], access=setup) == 1
    assert "vol-new" in helper.fly_runner.FlyLedger(tmp_path / "ledger.json").snapshot()["storage"]


class SentButUnconfirmed(FakeAccess):
    """Runs the real FlyAccess create paths against a client whose create
    POST is accepted (the resource exists) but whose response or read-back
    does not confirm it."""

    def __init__(self, broken):
        super().__init__()
        self.broken = broken
        self.client = self

    async def _call(self, method, path, body=None):
        if method == "POST" and path == "/volumes":
            self.made.append(("volume", body["name"], body["region"]))
            return {} if self.broken == "volume-response" else {"id": "vol-new"}
        if method == "GET" and path == "/volumes/vol-new":
            # The read-back reports a different size than was requested.
            return {"id": "vol-new", "name": "other", "region": "ams", "size_gb": 3,
                    "encrypted": True}
        raise AssertionError(f"unexpected call {method} {path}")

    async def create_volume(self, name, region):
        if self.broken == "machine-response":
            return await super().create_volume(name, region)
        return await helper.FlyAccess.create_volume(self, name, region)

    async def create(self, body):
        self.made.append(("machine", body["name"]))
        return {"state": "created"}  # accepted, but no id in the response

    async def create_machine(self, name, region, source, volume_id):
        return await helper.FlyAccess.create_machine(self, name, region, source, volume_id)


def _admission_refused(tmp_path, extra_commitments):
    """The runner's admission with room for the configured machine, a job,
    and fewer than *extra_commitments* further login volumes."""
    config = helper.fly_runner.FlyConfig.from_env()
    per = (config.login_volume_gb + config.rootfs_gb) * config.storage_gb_month_usd
    worst = 60 * config.rate_per_second_usd
    tight = dataclasses.replace(
        config, budget_usd=round(per + worst + per * (extra_commitments - 0.5), 4))
    with pytest.raises(helper.fly_runner.FlyRefusal, match="budget"):
        helper.fly_runner.FlyLedger(tmp_path / "ledger.json").reserve(
            tight, run_id="r1", owner="o1", max_run_seconds=60)


@pytest.mark.parametrize("broken", ["volume-response", "volume-readback"])
def test_volume_sent_but_unconfirmed_keeps_its_storage_commitment(setup, tmp_path, capsys, broken):
    fake = SentButUnconfirmed(broken)
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"],
                       access=fake) == 1
    assert fake.made and fake.made[0][0] == "volume"
    name = fake.made[0][1]
    storage = helper.fly_runner.FlyLedger(tmp_path / "ledger.json").snapshot()["storage"]
    assert list(storage) == [f"requested:{name}"]
    assert storage[f"requested:{name}"]["outcome"] == "requested"
    assert f"volume {name} creation outcome is unknown" in capsys.readouterr().err
    _admission_refused(tmp_path, 1)


def test_machine_sent_but_unconfirmed_keeps_its_storage_commitment(setup, tmp_path, capsys):
    fake = SentButUnconfirmed("machine-response")
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"],
                       access=fake) == 1
    assert [m[0] for m in fake.made] == ["volume", "machine"]
    storage = helper.fly_runner.FlyLedger(tmp_path / "ledger.json").snapshot()["storage"]
    assert list(storage) == ["vol-new"]
    assert storage["vol-new"]["machine_id"] == ""
    assert storage["vol-new"]["machine_name"] == fake.made[1][1]
    _admission_refused(tmp_path, 1)


def _requested_ledger(setup, tmp_path):
    fake = SentButUnconfirmed("volume-response")
    assert helper.main(["create", "--provider", "claude", "--count", "1", "--yes"],
                       access=fake) == 1
    return fake.made[0][1], helper.fly_runner.FlyLedger(tmp_path / "ledger.json")


def test_requested_commitment_rebinds_to_the_listed_volume_of_its_name(setup, tmp_path):
    name, ledger = _requested_ledger(setup, tmp_path)
    original = FakeAccess.volumes

    async def with_new(self):
        return await original(self) + [{"id": "vol-late", "name": name, "size_gb": 1,
                                         "region": "ams", "encrypted": True}]

    setup.volumes = with_new.__get__(setup)
    assert helper.main(["plan", "--provider", "claude", "--count", "1"], access=setup) == 0
    storage = ledger.snapshot()["storage"]
    assert list(storage) == ["vol-late"] and storage["vol-late"]["outcome"] == "recovered"


def test_requested_commitment_absent_from_listing_is_kept_until_grace(setup, tmp_path, monkeypatch):
    name, ledger = _requested_ledger(setup, tmp_path)
    assert helper.main(["plan", "--provider", "claude", "--count", "1"], access=setup) == 0
    assert f"requested:{name}" in ledger.snapshot()["storage"]
    later = helper.time.time() + helper.REQUESTED_GRACE_S + 1
    monkeypatch.setattr(helper.time, "time", lambda: later)
    monkeypatch.setattr(helper.fly_runner.time, "time", lambda: later)
    assert helper.main(["plan", "--provider", "claude", "--count", "1"], access=setup) == 0
    assert "storage" not in ledger.snapshot()
