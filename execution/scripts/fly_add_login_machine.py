#!/usr/bin/env python3
"""Plan, create, and provision a separate Fly login machine for Claude."""

from __future__ import annotations

import argparse
import asyncio
import copy
import getpass
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemons" / "apis"))
import fly_runner  # noqa: E402

MAX_CREATE = 4
SAFE_ID = re.compile(r"[a-zA-Z0-9_-]+\Z")
# Keep only inert source-machine fields. Fly may add config fields that hold
# secrets; unknown fields must be reviewed before this helper can copy them.
COPY_CONFIG_FIELDS = ("image", "guest", "mounts")
REMOTE_WRITE = """import os
import sys
p = __TOKEN_PATH__
d = os.path.dirname(p)
if os.path.islink(d):
    raise SystemExit(1)
os.makedirs(d, mode=0o700, exist_ok=True)
os.chmod(d, 0o700)
f = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
with os.fdopen(f, 'wb') as out:
    os.fchmod(out.fileno(), 0o600)
    out.write(sys.stdin.buffer.read())
""".replace("__TOKEN_PATH__", repr(fly_runner.CLAUDE_TOKEN_FILE))
REMOTE_STAT = """import os
import stat
p = __TOKEN_PATH__
s = os.stat(p, follow_symlinks=False)
if not stat.S_ISREG(s.st_mode):
    raise SystemExit(1)
print(f'{stat.S_IMODE(s.st_mode):03o}:{s.st_size}')
""".replace("__TOKEN_PATH__", repr(fly_runner.CLAUDE_TOKEN_FILE))
# The job runner reads the token from the volume as root and hands it to the
# CLI child in that child's environment alone; verify the same way, so the
# token never travels in argv, output, or this helper's process.
REMOTE_AUTH = """import os
import subprocess
p = __TOKEN_PATH__
with open(p, 'rb') as f:
    tok = f.read(4097).strip()
if not tok or len(tok) > 4096 or not all(0x21 <= b <= 0x7e for b in tok):
    raise SystemExit(1)
env = {k: v for k, v in os.environ.items()
       if k not in (__TOKEN_NAME__, 'ANTHROPIC_API_KEY')}
env[__TOKEN_NAME__] = tok.decode('ascii')
r = subprocess.run(['claude', 'auth', 'status'], env=env, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45)
raise SystemExit(0 if r.returncode == 0 else 1)
""".replace("__TOKEN_PATH__", repr(fly_runner.CLAUDE_TOKEN_FILE)).replace(
    "__TOKEN_NAME__", repr(fly_runner.CLAUDE_TOKEN_NAME))
# A login machine has no job configuration, so started bare it exits at once.
# This command holds it up for the login and is cleared before it is released.
HOLD_COMMAND = ["sleep", "900"]
AUTH_NEXT_STEP = "rerun login; do not add this machine id to APIS_FLY_CLAUDE_MACHINE_IDS"
GENERIC_FAILURE = "Fly login helper failed; inspect configuration and remote state privately"


class HelperError(ValueError):
    """A failure whose message is authored here. It never carries a Fly
    response, a token, or a setting value, so main() may print it."""


def require_fly_destination(config: fly_runner.FlyConfig) -> None:
    """The deploy token goes only to the official Machines API, the same check
    fly_machine_status applies; refused before any client call."""
    if config.api_base != fly_runner.FLY_API_BASE_DEFAULT:
        raise HelperError("APIS_FLY_API_BASE is not the Fly Machines API; nothing was sent")


def settings_line(provider: str, ids: list[str]) -> str:
    return f"APIS_FLY_{provider.upper()}_MACHINE_IDS=" + ",".join(ids)


def current_ids(config: fly_runner.FlyConfig, provider: str) -> list[str]:
    # The plural setting is consumed by the separate multi-machine runner PR.
    raw = os.environ.get(f"APIS_FLY_{provider.upper()}_MACHINE_IDS", "")
    parts = raw.split(",") if raw else []
    if any(not part.strip() for part in parts):
        raise HelperError("provider machine id setting is malformed")
    ids = [part.strip() for part in parts]
    legacy = config.login_machines.get(provider, "")
    if legacy and legacy not in ids:
        ids.insert(0, legacy)
    if not ids or len(ids) != len(set(ids)) or any(not SAFE_ID.fullmatch(mid) for mid in ids):
        raise HelperError("a valid provider source machine setting is required")
    return ids


def volume_list(data: object) -> list[dict]:
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise HelperError("Fly volume listing is unreadable")
    ids: list[str] = []
    for volume in data:
        if (not isinstance(volume.get("id"), str) or not volume["id"]
                or not isinstance(volume.get("name"), str)
                or not isinstance(volume.get("region"), str)
                or type(volume.get("size_gb")) is not int or volume["size_gb"] < 1
                or type(volume.get("encrypted")) is not bool):
            raise HelperError("Fly volume listing has an invalid record")
        ids.append(volume["id"])
    if len(set(ids)) != len(ids):
        raise HelperError("Fly volume listing has repeated ids")
    return data



def clean_config(source: dict, volume_id: str) -> dict:
    original = source.get("config")
    if not isinstance(original, dict) or not isinstance(original.get("image"), str) or not original["image"]:
        raise HelperError("source machine config is unreadable")
    mounts = original.get("mounts")
    if not isinstance(mounts, list) or len(mounts) != 1 or not isinstance(mounts[0], dict):
        raise HelperError("source machine must have one login volume")
    if mounts[0].get("path") != "/data":
        raise HelperError("source machine login volume must mount at /data")
    config = {key: copy.deepcopy(original[key]) for key in COPY_CONFIG_FIELDS if key in original}
    config["mounts"] = [{"volume": volume_id, "path": "/data"}]
    config["guest"] = {"cpu_kind": "shared", "cpus": 2, "memory_mb": 2048}
    config["auto_destroy"] = False
    config["restart"] = {"policy": "no"}
    # No env, files, metadata, or unrecognized config can carry into the clone.
    return config


# A commitment recorded before a volume create request is keyed by this prefix
# and the requested name, since Fly assigns the id only in its response. It
# is priced like any other commitment until a later full listing settles it.
REQUESTED_PREFIX = "requested:"
# A requested commitment whose name no full listing shows is released only
# after this long, so a listing that lags a fresh create cannot release it.
REQUESTED_GRACE_S = 3600


def reconcile_storage(ledger: fly_runner.FlyLedger, volumes: list[dict], now: float) -> None:
    """Settle storage commitments against a full volume listing. The caller
    holds the ledger lock and read *volumes* under it.

    A commitment for a known volume id is dropped only when the listing shows
    that volume gone. A requested commitment (outcome unknown) is rebound to
    every listed volume carrying its name, and released only when no volume
    carries its name and it is older than ``REQUESTED_GRACE_S``."""
    snap = ledger._snapshot(now)
    live = {v["id"] for v in volumes}
    doc = snap.document()
    storage = doc.get("storage", {})
    changed = False
    for key, entry in list(storage.items()):
        if not key.startswith(REQUESTED_PREFIX):
            if key not in live:
                del storage[key]
                changed = True
            continue
        matches = [v["id"] for v in volumes if v["name"] == entry.get("name")]
        if matches:
            for vid in matches:
                if vid not in storage:
                    storage[vid] = {**entry, "volume_id": vid, "outcome": "recovered"}
                    print(f"Storage commitment for requested volume {entry.get('name')} "
                          f"is now held against volume {vid}")
            del storage[key]
            changed = True
        elif not (isinstance(entry.get("created_at"), (int, float))
                  and now - entry["created_at"] < REQUESTED_GRACE_S):
            del storage[key]
            changed = True
            print(f"Released storage commitment for requested volume {entry.get('name')}: "
                  "no volume of that name exists")
    if changed:
        if storage:
            doc["storage"] = storage
        else:
            doc.pop("storage", None)
        ledger._save(doc)


def _write_commitment(ledger: fly_runner.FlyLedger, key: str, entry: dict, now: float,
                      replaces: str = "") -> None:
    """Write one storage commitment (dropping *replaces* in the same save) and
    read it back. The caller holds the ledger lock."""
    doc = ledger._snapshot(now).document()
    # document() omits an empty storage map; the first commitment creates it.
    if "storage" not in doc:
        doc["storage"] = {}
    if replaces and replaces != key:
        doc["storage"].pop(replaces, None)
    doc["storage"][key] = entry
    ledger._save(doc)
    stored = ledger._snapshot(now).storage
    if stored.get(key) != entry or (replaces and replaces != key and replaces in stored):
        raise HelperError(f"storage commitment for {key} did not read back")


def request_volume(ledger: fly_runner.FlyLedger, name: str, now: float) -> str:
    """Record a storage commitment BEFORE the volume create request is sent,
    so a request whose outcome is never confirmed is still priced. Returns
    the commitment key. The caller holds the ledger lock."""
    key = REQUESTED_PREFIX + name
    _write_commitment(ledger, key, {"volume_id": key, "name": name, "machine_id": "",
                                    "created_at": now, "outcome": "requested"}, now)
    return key


def commit_volume(ledger: fly_runner.FlyLedger, volume_id: str, name: str,
                  machine_id: str, now: float, replaces: str = "",
                  machine_name: str = "") -> None:
    """Record a confirmed login volume as a durable storage commitment,
    replacing its requested commitment in the same write, and read it back.
    *machine_name* marks a machine create request sent with no confirmed id.
    The caller holds the ledger lock."""
    entry = {"volume_id": volume_id, "name": name, "machine_id": machine_id, "created_at": now,
             "outcome": "confirmed"}
    if machine_name:
        entry["machine_name"] = machine_name
    _write_commitment(ledger, volume_id, entry, now, replaces=replaces)


def claim_capacity(config: fly_runner.FlyConfig, ledger: fly_runner.FlyLedger, count: int,
                   volumes: list[dict], now: float) -> None:
    """Count planned creations against the runner's ledger. The caller holds
    the ledger lock from before the volume listing through the commitments."""
    config.require_valid_limits()
    snap = ledger._snapshot(now, config, admission=True)
    if snap.launches_today + count > config.max_per_day:
        raise HelperError("APIS_FLY_MAX_MACHINES_PER_DAY would be exceeded; "
                          "nothing was created and no capacity was consumed")
    # Count every live volume in the app, including a volume left by a
    # failed earlier invocation; it must never vanish from the estimate.
    existing_storage = max(snap.storage_usd(config),
                           (sum(v["size_gb"] for v in volumes)
                            + len(volumes) * config.rootfs_gb)
                           * config.storage_gb_month_usd)
    added_storage = count * (config.login_volume_gb + config.rootfs_gb) * config.storage_gb_month_usd
    committed = snap.spend_usd + snap.outstanding_usd() + existing_storage
    if committed + added_storage > config.budget_usd:
        raise HelperError("APIS_FLY_MONTHLY_BUDGET_USD would be exceeded; "
                          "nothing was created and no capacity was consumed")
    doc = snap.document()
    doc["launches_today"] = snap.launches_today + count
    ledger._save(doc)



class FlyAccess:
    def __init__(self, config: fly_runner.FlyConfig):
        self.client = fly_runner.FlyMachinesClient(config)

    async def machines(self) -> list[dict]:
        return await self.client.list()

    async def machine(self, mid: str) -> dict | None:
        return await self.client.get(mid)

    async def volumes(self) -> list[dict]:
        return volume_list(await self.client._call("GET", "/volumes"))

    async def create_volume(self, name: str, region: str) -> str:
        result = await self.client._call("POST", "/volumes", body={
            "name": name, "region": region, "size_gb": 1, "encrypted": True,
        })
        if not isinstance(result, dict) or not isinstance(result.get("id"), str) or not result["id"]:
            raise HelperError("Fly volume creation could not be confirmed")
        print(f"Volume returned id {result['id']}")
        observed = await self.client._call("GET", f"/volumes/{result['id']}")
        checked = volume_list([observed])[0]
        if (checked["id"] != result["id"] or checked["name"] != name
                or checked["region"] != region or checked["size_gb"] != 1
                or not checked["encrypted"]):
            raise HelperError("Fly volume creation did not read back as requested")
        return result["id"]

    async def create_machine(self, name: str, region: str, source: dict, volume_id: str) -> str:
        result = await self.client.create({
            "name": name, "region": region, "config": clean_config(source, volume_id),
            "skip_launch": True,
        })
        if not isinstance(result.get("id"), str) or not result["id"]:
            raise HelperError("Fly machine creation could not be confirmed")
        return result["id"]

    async def start(self, mid: str, nonce: str = "") -> None:
        await self.client.start(mid, nonce=nonce)

    async def stop(self, mid: str, nonce: str = "") -> None:
        await self.client.stop(mid, nonce=nonce)

    async def set_command(self, mid: str, cmd: list[str], nonce: str) -> None:
        """Replace only the machine's init command, leaving it not started."""
        if not cmd:
            # A config update is refused while the machine is still stopping.
            await self.client.wait(mid, state="stopped", timeout_s=60)
        machine = await self.client.get(mid)
        if machine is None or not isinstance(machine.get("config"), dict):
            raise HelperError("login machine config is unreadable")
        config = copy.deepcopy(machine["config"])
        init = config.get("init") if isinstance(config.get("init"), dict) else {}
        config["init"] = {**init, "cmd": list(cmd)}
        await self.client.update(mid, {"config": config, "skip_launch": True}, nonce=nonce)

    async def hold(self, mid: str, nonce: str) -> None:
        await self.set_command(mid, HOLD_COMMAND, nonce)

    async def clear_hold(self, mid: str, nonce: str) -> None:
        await self.set_command(mid, [], nonce)

    async def acquire(self, mid: str) -> str:
        nonce, _ = await self.client.acquire_lease(mid, ttl=600,
                                                    description="Claude login provisioning")
        return nonce

    async def release(self, mid: str, nonce: str) -> None:
        await self.client.release_lease(mid, nonce)


def ssh(config: fly_runner.FlyConfig, mid: str, command: str, data: bytes = b"") -> subprocess.CompletedProcess:
    return subprocess.run(
        ["fly", "ssh", "console", "--app", config.app, "--machine", mid,
         "--command", command], input=data, capture_output=True, check=False,
        timeout=60,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
             "HOME": os.environ.get("HOME", ""),
             "FLY_API_TOKEN": config.api_token},
    )


def source_machine(source: dict | None) -> dict:
    if source is None or not isinstance(source.get("region"), str) or not source["region"]:
        raise HelperError("provider source machine is unreadable")
    clean_config(source, "placeholder")
    return source


async def plan_or_create(args: argparse.Namespace, config: fly_runner.FlyConfig,
                         access: FlyAccess) -> None:
    ids = current_ids(config, args.provider)
    if args.count < 1 or args.count > MAX_CREATE:
        raise HelperError("count must be between 1 and 4")
    if args.command == "create" and not args.yes:
        raise HelperError("create requires --yes")
    if not config.app or not config.api_token:
        raise HelperError("APIS_FLY_APP and APIS_FLY_API_TOKEN are required")
    ledger = fly_runner.FlyLedger(config.ledger_path)
    # The lock is taken BEFORE the volume listing and held through the budget
    # check and every storage commitment, so two creates cannot both pass on
    # the same listing.
    with ledger._locked():
        await _plan_or_create_locked(args, config, access, ids, ledger)


async def _plan_or_create_locked(args: argparse.Namespace, config: fly_runner.FlyConfig,
                                 access: FlyAccess, ids: list[str],
                                 ledger: fly_runner.FlyLedger) -> None:
    source = source_machine(await access.machine(ids[0]))
    machines = await access.machines()
    volumes = volume_list(await access.volumes())
    if ids[0] not in {m.get("id") for m in machines}:
        raise HelperError("provider source machine is absent from Fly listing")
    if source["config"]["mounts"][0]["volume"] not in {v["id"] for v in volumes}:
        # A listing without the source's own volume is not a full read; it
        # must not erase any storage commitment.
        raise HelperError("provider source login volume is absent from Fly listing")
    reconcile_storage(ledger, volumes, time.time())
    # Read the full state before a create: a malformed listing is unknown.
    print("Existing provider login machines:")
    for machine in machines:
        if machine.get("id") in ids:
            print(f"  {machine['id']} ({machine.get('state', 'unknown')})")
    print("Existing provider login volumes:")
    for volume in volumes:
        if (volume["name"].startswith(f"{args.provider}_login_")
                or any(m.get("volume") == volume["id"] for machine in machines
                       for m in machine["config"].get("mounts", [])
                       if isinstance(m, dict) and machine["id"] in ids)):
            print(f"  {volume['id']} ({volume['name']}, {volume['size_gb']} GB, {volume['region']})")
    region = source["region"]
    image = source["config"]["image"]
    nonce = uuid.uuid4().hex[:8]
    names = [(f"{args.provider}_login_{nonce}_{i+1}",
              f"{args.provider}-login-{nonce}-{i+1}") for i in range(args.count)]
    if args.command == "plan":
        for volume_name, machine_name in names:
            print(f"Create volume {volume_name}: 1 GB encrypted, region {region}")
            print(f"Create machine {machine_name}: {region}, image {image}, shared-cpu-2x 2 GB, stopped")
        print(f"Added fixed volume cost: ${args.count * fly_runner.DEFAULT_STORAGE_GB_MONTH_USD:.2f}/month")
        print(f"Job compute: ${fly_runner.DEFAULT_RATE_PER_HOUR_USD:.4f} per hour × job hours")
        print(settings_line(args.provider, ids + [f"<new-id-{i+1}>" for i in range(args.count)]))
        print("note: machine ids are assigned by create; <new-id-N> stands for each one")
        return
    claim_capacity(config, ledger, args.count, volumes, time.time())
    created: list[str] = []
    volumes_made: list[str] = []

    def shown(made: list[str]) -> str:
        return ", ".join(i for i in made if SAFE_ID.fullmatch(i)) or "none"

    for volume_name, machine_name in names:
        print(f"Creating volume {volume_name} and machine {machine_name}")
        # The commitment is written before the request: once the request is
        # sent the volume may exist whatever the response says, so a failure
        # after this point leaves the commitment recorded, never released.
        requested = request_volume(ledger, volume_name, time.time())
        try:
            volume_id = await access.create_volume(volume_name, region)
        except Exception:
            raise HelperError(
                f"volume {volume_name} creation outcome is unknown; its storage commitment "
                f"stays recorded; created so far: volumes {shown(volumes_made)}, "
                f"machines {shown(created)}; creation is not retried") from None
        volumes_made.append(volume_id)
        print(f"Created volume {volume_id}")
        # The machine request is recorded on the volume's commitment before it
        # is sent; the commitment already prices the machine's root disk.
        commit_volume(ledger, volume_id, volume_name, "", time.time(), replaces=requested,
                      machine_name=machine_name)
        try:
            mid = await access.create_machine(machine_name, region, source, volume_id)
        except Exception:
            raise HelperError(
                f"machine creation failed after volume {volume_id} was created; "
                f"created so far: volumes {shown(volumes_made)}, machines {shown(created)}; "
                "its storage commitment stays recorded; creation is not retried") from None
        print(f"Machine returned id {mid}")
        commit_volume(ledger, volume_id, volume_name, mid, time.time())
        observed = await access.machine(mid)
        if observed is not None and observed.get("state") == "created":
            await access.start(mid)
            await access.stop(mid)
            observed = await access.machine(mid)
        elif observed is not None and observed.get("state") != "stopped":
            await access.stop(mid)
            observed = await access.machine(mid)
        if observed is None or observed.get("state") != "stopped":
            raise HelperError("new machine is not confirmed stopped")
        created.append(mid)
        print(f"Created machine {mid}")
        print(f"python execution/scripts/fly_add_login_machine.py login --provider {args.provider} --machine {mid}")
    print(settings_line(args.provider, ids + created))
    print("next: run each login command, then add the settings line")


async def login(args: argparse.Namespace, config: fly_runner.FlyConfig, access: FlyAccess) -> None:
    if not config.app or not config.api_token:
        raise HelperError("APIS_FLY_APP and APIS_FLY_API_TOKEN are required")
    if not SAFE_ID.fullmatch(args.machine):
        raise HelperError("invalid machine id")
    known = args.machine in current_ids(config, args.provider)

    def require_free(machine: dict | None) -> None:
        machine = source_machine(machine)
        if not known and not str(machine.get("name", "")).startswith(f"{args.provider}-login-"):
            raise HelperError("machine is not a provider login machine")
        if machine.get("state") != "stopped" or fly_runner._has_job_config(machine["config"]):
            raise HelperError("machine is busy or holds a job")

    require_free(await access.machine(args.machine))
    token = getpass.getpass("Claude token: ").encode()
    if not token or len(token) > 4096 or any(byte < 0x21 or byte > 0x7e for byte in token):
        raise HelperError("the entered token is invalid (empty, over 4096 bytes, or "
                          "non-printable) and was not stored")
    unconfirmed = HelperError("the token was stored but the machine's stopped state is "
                              "unconfirmed; check the machine before adding it")
    nonce = await access.acquire(args.machine)
    held = started = written = False
    try:
        try:
            require_free(await access.machine(args.machine))  # state can change while the owner types
            held = True  # a lost update response may still have applied the hold
            await access.hold(args.machine, nonce)
            started = True  # a lost start response may still have started the machine
            await access.start(args.machine, nonce)
            result = ssh(config, args.machine, f"python3 -c {shlex.quote(REMOTE_WRITE)}", token)
            if result.returncode != 0:
                raise HelperError("remote token write failed")
            written = True
            stat_result = ssh(config, args.machine, f"python3 -c {shlex.quote(REMOTE_STAT)}")
            if stat_result.returncode != 0:
                raise HelperError("remote file verification failed")
            reported = stat_result.stdout.decode("ascii", errors="replace").strip()
            if reported != f"600:{len(token)}":
                raise HelperError("remote file mode or size did not verify")
            auth = ssh(config, args.machine, f"python3 -c {shlex.quote(REMOTE_AUTH)}")
            auth_ok = auth.returncode == 0
        finally:
            # Stop, then return the machine to its no-job-config state.
            # The clear is attempted even when the stop fails.
            cleanup_error: Exception | None = None
            if started:
                try:
                    await access.stop(args.machine, nonce)
                except Exception as exc:
                    cleanup_error = exc
            if held:
                try:
                    await access.clear_hold(args.machine, nonce)
                except Exception as exc:
                    cleanup_error = cleanup_error or exc
            if cleanup_error is not None:
                if written:
                    raise unconfirmed from None
                raise cleanup_error
    finally:
        await access.release(args.machine, nonce)
    settled = await access.machine(args.machine)
    if settled is None or settled.get("state") != "stopped":
        raise unconfirmed
    print(f"login stored for {args.machine}: file mode 600, {len(token)} bytes")
    if not auth_ok:
        print("claude auth status: failed")
        raise HelperError("the stored token did not verify; " + AUTH_NEXT_STEP)
    print("claude auth status: ok")



def main(argv: list[str] | None = None, *, access: FlyAccess | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "create"):
        sub = commands.add_parser(name)
        sub.add_argument("--provider", choices=["claude"], required=True)
        sub.add_argument("--count", type=int, required=True)
        if name == "create":
            sub.add_argument("--yes", action="store_true")
    sub = commands.add_parser("login")
    sub.add_argument("--provider", choices=["claude"], required=True)
    sub.add_argument("--machine", required=True)
    args = parser.parse_args(argv)
    config = fly_runner.FlyConfig.from_env()
    try:
        require_fly_destination(config)
        access = access or FlyAccess(config)
        asyncio.run(login(args, config, access) if args.command == "login"
                    else plan_or_create(args, config, access))
    except HelperError as exc:  # authored text: no Fly response, setting, or token
        print(f"Fly login helper failed: {exc}", file=sys.stderr)
        return 1
    except Exception:  # no Fly response, setting, or token is safe to echo
        print(GENERIC_FAILURE, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
