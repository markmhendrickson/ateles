#!/usr/bin/env python3
"""Read Fly state and print an operator-run plan for one login machine."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemons" / "apis"))
import fly_runner  # noqa: E402

SAFE_ID = re.compile(r"[A-Za-z0-9_-]+\Z")
SAFE_APP = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")
SAFE_REGION = re.compile(r"[a-z]{3}\Z")


class PlanError(ValueError):
    """An authored refusal safe to print without a Fly response body."""


class FlyAccess:
    def __init__(self, config: fly_runner.FlyConfig):
        self.client = fly_runner.FlyMachinesClient(config)

    async def machines(self) -> list[dict]:
        return await self.client.list()

    async def machine(self, machine_id: str) -> dict | None:
        return await self.client.get(machine_id)

    async def volumes(self) -> object:
        return await self.client._call("GET", "/volumes")


def configured_ids(config: fly_runner.FlyConfig, provider: str = "claude") -> list[str]:
    """The provider login machines exactly as the runner reads them: the single
    ``MACHINE_ID`` or the plural ``MACHINE_IDS`` list, never both."""
    names = (fly_runner.login_machine_setting(provider),
             fly_runner.login_machines_setting(provider))
    if any(problem.startswith(names) for problem in config.setting_problems):
        if any(" cannot both be set" in problem for problem in config.setting_problems
               if problem.startswith(names)):
            raise PlanError(f"{provider.capitalize()} singular and plural machine ID settings are both set")
        raise PlanError(f"{provider.capitalize()} machine ID settings are missing or malformed")
    value = config.login_machines.get(provider)
    ids = list(fly_runner.login_machine_ids(value)) if value else []
    if not ids or any(not SAFE_ID.fullmatch(mid) for mid in ids) or len(ids) != len(set(ids)):
        if provider != "claude" and not ids:
            raise PlanError(f"no existing {provider} machine is configured to model the new one on")
        raise PlanError(f"{provider.capitalize()} machine ID settings are missing or malformed")
    return ids


def checked_volumes(data: object) -> dict[str, dict]:
    if not isinstance(data, list):
        raise PlanError("Fly volume listing is unreadable")
    volumes = {}
    for item in data:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not SAFE_ID.fullmatch(item["id"])
                or not isinstance(item.get("name"), str) or not item["name"]
                or not isinstance(item.get("region"), str)
                or not SAFE_REGION.fullmatch(item["region"])
                or type(item.get("size_gb")) is not int or item["size_gb"] < 1
                or type(item.get("encrypted")) is not bool
                or "attached_machine_id" not in item
                or (item["attached_machine_id"] is not None
                    and (not isinstance(item["attached_machine_id"], str)
                         or not SAFE_ID.fullmatch(item["attached_machine_id"])))):
            raise PlanError("Fly volume listing contains an invalid record")
        if item["id"] in volumes:
            raise PlanError("Fly volume listing repeats an ID")
        volumes[item["id"]] = item
    return volumes


def mounts_for(machine: dict) -> list[dict]:
    config = machine.get("config")
    if not isinstance(config, dict):
        raise PlanError("Fly machine config is unreadable")
    mounts = config.get("mounts")
    if not isinstance(mounts, list):
        raise PlanError("Fly machine mounts are unreadable")
    for mount in mounts:
        if (not isinstance(mount, dict) or not isinstance(mount.get("volume"), str)
                or not SAFE_ID.fullmatch(mount["volume"])
                or not isinstance(mount.get("path"), str) or not mount["path"]):
            raise PlanError("Fly machine has an invalid mount")
    return mounts


def command(*args: str) -> str:
    return shlex.join(args)


def print_provider_plan(config: fly_runner.FlyConfig, provider: str, ids: list[str],
                        source: dict, volume: dict, region: str, image: str) -> None:
    guest = source["config"].get("guest")
    if (not isinstance(guest, dict) or guest.get("cpu_kind") not in ("shared", "performance")
            or type(guest.get("cpus")) is not int or not 1 <= guest["cpus"] <= 16
            or type(guest.get("memory_mb")) is not int
            or not 256 <= guest["memory_mb"] <= 65536):
        raise PlanError(f"source {provider} machine size is unreadable or unexpected")
    app = config.app
    size = volume["size_gb"]
    volume_flags = (" --no-encryption" if not volume["encrypted"] else "")
    print(f"Source: machine {source['id']}, volume {volume['id']}, region {region}, image {image}")
    print("Run these commands in order after reviewing the monthly budget and daily machine cap:")
    print(command("fly", "volumes", "create", f"{provider}_login_new", "--app", app,
                  "--region", region, "--size", str(size)) + volume_flags)
    print("Read the new volume ID from the command output, then enter it:")
    print('read -r -p "New volume ID: " NEW_VOLUME_ID')
    print(command("fly", "machine", "create", image, "sleep", "900", "--app", app,
                  "--region", region, "--name", f"{provider}-login-new",
                  "--metadata", f"{fly_runner.LOGIN_PROVIDER_LABEL}={provider}", "--volume")
          + ' "${NEW_VOLUME_ID}:/data"'
          + f' --vm-cpu-kind {guest["cpu_kind"]} --vm-cpus {guest["cpus"]}'
          + f' --vm-memory {guest["memory_mb"]}'
          + f' --restart no --rootfs-persist always --rootfs-size {int(config.rootfs_gb)}')
    print("Read the new machine ID from the command output, then enter it:")
    print('read -r -p "New machine ID: " NEW_MACHINE_ID')
    print(command("fly", "machine", "start", "--app", app) + ' "$NEW_MACHINE_ID"')
    print(command("fly", "ssh", "console", "--app", app, "--machine")
          + ' "$NEW_MACHINE_ID" --command bash')
    if provider == "codex":
        print("On the new machine, complete the one-time-code sign-in:")
        print("install -d -m 700 /data/codex")
        print("CODEX_HOME=/data/codex codex login --device-auth")
        login_home = "/data/codex"
    else:
        print("On the new machine, sign in to Cursor:")
        print("install -d -m 700 /data/cursor")
        print("HOME=/data/cursor cursor-agent login")
        login_home = "/data/cursor"
    print("Read-only sign-in check (file names and count only; never print contents):")
    print(f"find {login_home} -type f -printf '%f\\n' | sort")
    print(f"find {login_home} -type f | wc -l")
    print("Confirm the provider login files appear and the count is nonzero before continuing.")
    print("exit")
    print(command("fly", "machine", "stop", "--app", app) + ' "$NEW_MACHINE_ID"')
    print(command("fly", "machine", "status", "--app", app) + ' "$NEW_MACHINE_ID"')
    setting = fly_runner.login_machines_setting(provider)
    singular = fly_runner.login_machine_setting(provider)
    print("Mark only: add the following printed line to the dispatcher settings file "
          "after verifying sign-in and stopped state:")
    print(f"printf '{setting}={','.join(ids)},%s\\n' \"$NEW_MACHINE_ID\"")
    print(f"Unset {singular} when moving its ID to {setting}; the runner refuses both settings.")
    print("After editing the dispatcher settings file, restart the dispatcher:")
    print("launchctl kickstart -k gui/$(id -u)/com.ateles.apis")
    print("Check new volume storage plus rootfs against the monthly cap by hand; "
          "Fly creation is manual.")
    print("Additional storage to count by hand: "
          f"${(size + config.rootfs_gb) * config.storage_gb_month_usd:.2f}"
          "/month at the dispatcher rate, before any job compute.")


async def plan(config: fly_runner.FlyConfig, access: FlyAccess,
               provider: str = "claude") -> None:
    if config.api_base != fly_runner.FLY_API_BASE_DEFAULT:
        raise PlanError("APIS_FLY_API_BASE is not the Fly Machines API")
    if not SAFE_APP.fullmatch(config.app) or not config.api_token:
        raise PlanError("APIS_FLY_APP or APIS_FLY_API_TOKEN is missing or invalid")
    ids = configured_ids(config, provider)
    if config.limit_problems():
        raise PlanError("Fly budget or storage settings are invalid")
    if (config.login_volume_gb != int(config.login_volume_gb)
            or config.rootfs_gb != int(config.rootfs_gb)):
        raise PlanError("Fly login volume or rootfs size is not a whole GB")
    source_id = ids[0]
    listed = await access.machines()
    if not isinstance(listed, list) or not listed:
        raise PlanError("Fly machine listing is missing or unreadable")
    machine_ids = []
    for item in listed:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or not SAFE_ID.fullmatch(item["id"])
                or not isinstance(item.get("state"), str)
                or not SAFE_ID.fullmatch(item["state"])):
            raise PlanError("Fly machine listing contains an invalid record")
        machine_ids.append(item["id"])
    if len(machine_ids) != len(set(machine_ids)):
        raise PlanError("Fly machine listing repeats an ID")
    if source_id not in machine_ids or any(mid not in machine_ids for mid in ids):
        raise PlanError(f"a configured {provider.capitalize()} machine is absent from Fly listing")
    volumes = checked_volumes(await access.volumes())
    machines = {}
    listed_states = {item["id"]: item["state"] for item in listed}
    for mid in machine_ids:
        machine = await access.machine(mid)
        if (not isinstance(machine, dict) or machine.get("id") != mid
                or not isinstance(machine.get("state"), str)
                or machine["state"] != listed_states[mid]
                or not isinstance(machine.get("config"), dict)):
            raise PlanError("Fly machine detail is missing or mismatched")
        machines[mid] = machine
    source = machines[source_id]
    if not isinstance(source.get("config"), dict):
        raise PlanError(f"source {provider.capitalize()} machine config is unreadable")
    if source.get("state") != "stopped" or fly_runner._has_job_config(source["config"]):
        raise PlanError(f"source {provider.capitalize()} machine is not stopped and free")
    mounts = mounts_for(source)
    if len(mounts) != 1 or mounts[0]["path"] != "/data":
        raise PlanError(f"source {provider.capitalize()} machine needs one /data login volume")
    source_volume = mounts[0]["volume"]
    if source_volume not in volumes:
        raise PlanError(f"source {provider.capitalize()} volume is absent from Fly listing")
    owner = volumes[source_volume]["attached_machine_id"]
    if owner is None:
        raise PlanError(f"source {provider.capitalize()} volume attachment owner is missing")
    if owner != source_id:
        raise PlanError(f"source {provider.capitalize()} volume is attached to another machine")
    if any(source_volume == mount["volume"] for mid, machine in machines.items()
           if mid != source_id for mount in mounts_for(machine)):
        raise PlanError(f"source {provider.capitalize()} volume is shared with another machine")
    source_size = volumes[source_volume]["size_gb"]
    if source_size != config.login_volume_gb:
        raise PlanError(
            f"source {provider.capitalize()} volume is {source_size} GB, but runner "
            f"login_volume_gb is {int(config.login_volume_gb)} GB; create the volume "
            "at the configured size and use it as the source, or change the setting "
            "in a reviewed change first")
    region = source.get("region")
    image = source["config"].get("image")
    if (not isinstance(region, str) or not SAFE_REGION.fullmatch(region)
            or volumes[source_volume]["region"] != region
            or not isinstance(image, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./:@-]*", image)):
        raise PlanError("source region or image is unreadable or unexpected")

    if provider != "claude":
        print_provider_plan(config, provider, ids, source, volumes[source_volume], region, image)
        return

    app = config.app
    volume_name = "claude_login_new"
    machine_name = "claude-login-new"
    print(f"Source: machine {source_id}, volume {source_volume}, region {region}, image {image}")
    print("Run these commands in order after reviewing the monthly budget and daily machine cap:")
    print(command("fly", "volumes", "create", volume_name, "--app", app,
                  "--region", region, "--size", str(int(config.login_volume_gb))))
    print("Read the new volume ID from the command output, then enter it:")
    print('read -r -p "New volume ID: " NEW_VOLUME_ID')
    print(command("fly", "machine", "create", image, "sleep", "900", "--app", app,
                  "--region", region, "--name", machine_name,
                  "--metadata", f"{fly_runner.LOGIN_PROVIDER_LABEL}=claude", "--volume")
          + ' "${NEW_VOLUME_ID}:/data" --vm-cpu-kind shared --vm-cpus 2'
          + ' --vm-memory 2048 --restart no --rootfs-persist always'
          + f' --rootfs-size {int(config.rootfs_gb)}')
    print("Read the new machine ID from the command output, then enter it:")
    print('read -r -p "New machine ID: " NEW_MACHINE_ID')
    print(command("fly", "machine", "start", "--app", app) + ' "$NEW_MACHINE_ID"')
    print(command("fly", "ssh", "console", "--app", app, "--machine")
          + ' "$NEW_MACHINE_ID" --command bash')
    print("On the new machine, use the authorized Claude sign-in token and run:")
    print("install -d -m 700 /data/claude")
    print("umask 077; read -r -s -p 'Claude token: ' CLAUDE_TOKEN; printf '\\n'")
    print("printf '%s' \"$CLAUDE_TOKEN\" > /data/claude/oauth_token; unset CLAUDE_TOKEN")
    print("chmod 600 /data/claude/oauth_token")
    print("unset ANTHROPIC_API_KEY")
    print("export CLAUDE_CODE_OAUTH_TOKEN=\"$(cat /data/claude/oauth_token)\"")
    print("claude auth status; unset CLAUDE_CODE_OAUTH_TOKEN")
    print("exit")
    print(command("fly", "machine", "stop", "--app", app) + ' "$NEW_MACHINE_ID"')
    print(command("fly", "machine", "status", "--app", app) + ' "$NEW_MACHINE_ID"')
    print("A runner deployed before the multi-machine change reads singular login "
          "machine IDs, not APIS_FLY_CLAUDE_MACHINE_IDS, and monthly_storage_usd() "
          "counts only those singular bindings. The new machine is not counted by runner "
          "admission or its monthly cap. Keep it out of use, or count its storage "
          "by hand against the monthly cap, until the multi-machine runner change "
          "is deployed. Only then add its ID to APIS_FLY_CLAUDE_MACHINE_IDS "
          "before using it.")
    print(f"IDs checked by this helper: {','.join(ids)}. After the multi-machine "
          "runner change is deployed and sign-in and stopped state are verified, "
          "append $NEW_MACHINE_ID to the plural setting. The runner refuses "
          "APIS_FLY_CLAUDE_MACHINE_ID and APIS_FLY_CLAUDE_MACHINE_IDS both set, so "
          "move a single ID into the plural list and unset the single setting.")
    print("Check new volume storage plus rootfs against the monthly cap by hand; "
          "Fly creation is manual.")
    print("Additional storage to count by hand: "
          f"${(config.login_volume_gb + config.rootfs_gb) * config.storage_gb_month_usd:.2f}"
          "/month at the dispatcher rate, before any job compute; the current "
          "runner does not include this amount in admission.")


def main(argv: list[str] | None = None, *, access: FlyAccess | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["plan"])
    parser.add_argument("--provider", choices=["claude", "codex", "cursor"], required=True)
    args = parser.parse_args(argv)
    config = fly_runner.FlyConfig.from_env()
    try:
        asyncio.run(plan(config, access or FlyAccess(config), args.provider))
    except PlanError as exc:
        print(f"Fly login plan refused: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print("Fly login plan refused: Fly read failed or returned unexpected data",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
