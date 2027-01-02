"""The ``fly`` executor: run one dispatch on a Fly Machine (ateles#1456).

Apis keeps every decision it makes today (pace and usage gates, provider
choice, tiering, prompt and argv). Only the step that runs the CLI moves: the
same argv, stdin and timeout are handed to a Fly Machine that receives ONLY
this job's credentials, and the same ``(returncode, stdout, stderr)`` comes
back. The local executor is untouched; this module is reached only when a
dispatch class opts in (``APIS_FLY_RUNNER_CLASSES``) or a caller forces it
(``runner="fly"``, ``dispatch_role.py --runner fly``). With neither, nothing
here runs.

The per-job credential set, and nothing else:

* **GitHub**: a GitHub App installation token minted for THIS job, scoped to
  the one repository, and revoked when the job ends on every exit path. Never
  a PAT: the daemon's shared PAT and ``GITHUB_TOKEN`` never leave the Mac. If
  the App is unconfigured or the mint fails, the job does not go to Fly.
* **Neotoma**: the role's OWN identity. Its AAuth signing key
  (``<ATELES_PRIVATE_KEYS_DIR>/<role>.jwk.json``) and/or its own bearer
  (``<ROLE>_NEOTOMA_TOKEN``). A role with neither is not eligible. The shared
  daemon bearer never leaves the Mac.
* **Provider**: NO provider credential leaves the Mac. Claude, Codex and
  Cursor each run on their own long-lived login machine, stopped between
  jobs, whose volume holds the provider's login. For Claude that is the
  ``claude setup-token`` OAuth token in a file on the volume; the job carries
  only that file's fixed path, and ``run_job.py`` reads it on the machine and
  hands it to the CLI child alone.

Secrets travel as machine-level files (Machines API ``config.files``), never
Fly app secrets. The Fly deploy token (``APIS_FLY_API_TOKEN``) stays on the
Mac and is never logged.

Caps are enforced here, before any launch, in a local ledger: a monthly dollar
budget, a per-day machine count and a concurrency limit. A refusal raises
``FlyRefusal`` carrying ``cooled_until`` so the caller returns the same shape
as a gate refusal.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import fcntl
import functools
import json
import logging
import math
import os
import re
import socket
import subprocess
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

import fly_pause
import model_tiering
import review_panel
from execution.scripts import fly_jobs_in_flight as deploy_drain

log = logging.getLogger("apis.fly_runner")

FLY_API_BASE_DEFAULT = "https://api.machines.dev/v1"
GITHUB_API = "https://api.github.com"
JOB_DIR = "/run/job"
RESULT_ENTITY_TYPE = "fly_runner_result"
# The job entrypoint's exit status when Neotoma refused the result record with
# HTTP 401/403 (deploy/fly-runner/run_job.py EXIT_RECORD_REFUSED); equality is
# asserted by a test, since the image does not import this module.
EXIT_RECORD_REFUSED = 92
# The job contract this launcher states in job.json. The runner image refuses an
# older one (run_job.MIN_LAUNCH_CONTRACT); a test holds the two equal, since the
# image does not import this module.
LAUNCH_CONTRACT = 1
RECORD_REFUSED_MESSAGE = (
    "result record refused by Neotoma (HTTP 401/403): for 401 the signature or key "
    "was not accepted; for 403 the role's agent grant likely lacks "
    f"store_structured {RESULT_ENTITY_TYPE}"
)
# run_job.py keeps the LAST this-many bytes of stdout (STDOUT_CAP_BYTES there).
RUNNER_STDOUT_CAP_BYTES = 256 * 1024
MCP_CONFIG_PLACEHOLDER = "@@ATELES_JOB_MCP_CONFIG@@"
KEY_ONLY_NEOTOMA_TOOLS_NOTE = (
    "Ran on Fly with the role's AAuth key only: this run had no Neotoma MCP tools."
)
# Where Claude's system prompt file goes in argv; run_job.py writes the file
# (shipped as a job file) and puts its path here.
SYSTEM_PROMPT_PLACEHOLDER = "@@ATELES_JOB_SYSTEM_PROMPT@@"
SYSTEM_PROMPT_JOB_FILE = "system_prompt.md"
# The largest single argument the Fly runner passes to a CLI. Linux refuses
# any one argument over 131072 bytes (MAX_ARG_STRLEN) with E2BIG, after the
# machine has started; this bound refuses before any launch, with room left.
MAX_ARGV_ELEMENT_BYTES = 100_000
AAUTH_JWK_JOB_NAME = "NEOTOMA_AAUTH_PRIVATE_JWK"
APIS_DEADLINE_GRACE_SECONDS = 120
REAPER_INTERVAL_SECONDS = 600
# While Fly is paused, how often a waiting run re-reads the pause record.
PAUSE_POLL_SECONDS = 30
# Binary names on the runner image (argv[0] on the Mac is a local path).
RUNNER_BINARIES: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "cursor": "cursor-agent",
}
LOGIN_PROVIDERS: frozenset[str] = frozenset({"claude", "codex", "cursor"})
# Fly machine metadata key every login machine carries, valued with its
# provider. The reaper never settles or destroys a machine carrying it, even
# before its id is configured: creating and signing in a login machine takes
# several manual steps, and the reaper runs in between.
LOGIN_PROVIDER_LABEL = "ateles_login_provider"
# Claude's OAuth token lives ONLY on its login machine's volume, in this file.
# The job names the path (non-secret); run_job.py reads it on the machine.
CLAUDE_TOKEN_FILE = "/data/claude/oauth_token"
CLAUDE_TOKEN_NAME = "CLAUDE_CODE_OAUTH_TOKEN"
# shared-cpu-2x / 2 GB, Amsterdam list price (ateles#1456 cost table): about
# $13.90 per 30 days.
DEFAULT_RATE_PER_HOUR_USD = 13.90 / (30 * 24)
DEFAULT_STORAGE_GB_MONTH_USD = 0.15
DEFAULT_LOGIN_VOLUME_GB = 1.0
DEFAULT_ROOTFS_GB = 2.0
# The documented defaults of the cost and capacity settings, used ONLY when
# the setting is unset (absent from the environment). Each is bound-checked
# like a supplied value (see LIMITS).
DEFAULT_MONTHLY_BUDGET_USD = 20.0
DEFAULT_MAX_MACHINES_PER_DAY = 50
DEFAULT_MAX_CONCURRENT = 3
DEFAULT_QUEUE_MAX_WAIT_SECONDS = 1800
DEFAULT_BUILD_QUEUE_MAX_WAIT_SECONDS = 21600
# The longest dispatch timeout a Fly job may carry.
MAX_JOB_TIMEOUT_SECONDS = 6 * 3600
# The largest number any accounting record may hold (dollars, timestamps,
# seconds): far above every real value, far below float overflow.
MAX_RECORD_NUMBER = 1e12
MAX_RECORD_COUNT = 10**9


class FlyIneligible(Exception):
    """This job cannot run on Fly (no own identity, no App, unsupported
    shape). The reason names what is missing, never a value.

    ``provider_specific``: the reason is this job's provider and nothing
    else about the job, so the same job on another provider may still be
    eligible (skill_runner then tries that provider in the same dispatch).

    ``never_local``: the job must not run on the Mac instead, either now or on
    a provider tried after this one."""

    def __init__(self, *args, provider_specific: bool = False, never_local: bool = False):
        super().__init__(*args)
        self.provider_specific = provider_specific
        self.never_local = never_local


def _command_too_large(provider: str, size: int) -> "FlyConfigInvalid":
    return FlyConfigInvalid(
        f"the {provider} command has an argument of {size} bytes, over the Fly runner's "
        f"{MAX_ARGV_ELEMENT_BYTES}-byte limit for one argument (Linux refuses one over "
        "131072 bytes); nothing was launched"
    )


class FlyRefusal(Exception):
    """A cost or queue cap refused the launch; ``cooled_until`` says when."""

    def __init__(self, reason: str, cooled_until: str):
        super().__init__(reason)
        self.cooled_until = cooled_until


class FlyLoginReadDeadline(FlyRefusal):
    """The login-machine read expired; a concurrent pause cannot replace it."""


class FlyQueuedSkip(FlyRefusal):
    """The task moved on while queued; the old dispatch must not change it."""


def _queued_task_status(snapshot: dict) -> str:
    """A task record's lifecycle status, normalized for the queued-run check;
    a missing or non-string status reads as ``unrecognized``."""
    status = snapshot.get("status")
    return status.lower() if isinstance(status, str) else "unrecognized"


_QUEUE_ACCEPTED_STATES = frozenset({"executing", "running", "approved"})
_QUEUE_SAFE_STATES = frozenset({
    "superseded", "done", "cancelled", "failed", "blocked", "pending", "routed",
    "awaiting_approval", "declined", "backlog", "verified",
})
# Fields that name the run a task is bound to. A queued run launches only if
# every one reads the same before launch as when it was dispatched and queued.
_QUEUE_IDENTITY_FIELDS = (
    "title", "head_sha", "dispatch_context", "run_id",
    "attempt", "attempt_count", "approval_status", "checkpoint_status",
    "checkpoint_id", "step_status", "action_type", "assigned_to",
)


def _queued_task_change(job, entry: dict, fresh: dict, fresh_version: str) -> str | None:
    """Why a queued run must not launch, or None when the task is unchanged.

    Unchanged means: the status is one a launch accepts and equals the status
    at queue entry; every identity field equals both the dispatch snapshot and
    the entry read; and the lifecycle generation (``entity_version``) equals
    the one this run holds. The generation catches a task that left its state
    and returned while queued with every listed field the same. Anything
    unknown (no held generation, a non-dict expected snapshot) is a change."""
    status = _queued_task_status(fresh)
    if status not in _QUEUE_ACCEPTED_STATES:
        return status if status in _QUEUE_SAFE_STATES else "unrecognized"
    expected = [entry]
    if job.queue_expected is not None:
        if not isinstance(job.queue_expected, dict):
            return "assigned to a different run"
        expected.append(job.queue_expected)
    for snapshot in expected:
        if any(fresh.get(field) != snapshot.get(field)
               for field in _QUEUE_IDENTITY_FIELDS):
            return "assigned to a different run"
    if job.task_id and fresh.get("entity_id") not in (None, job.task_id):
        return "assigned to a different run"
    # The state is compared with the read taken at queue entry, not the
    # dispatch snapshot (taken before the task entered executing).
    if _queued_task_status(entry) != status:
        return "no longer in the state it was queued in"
    if not job.queue_generation or job.queue_generation != fresh_version:
        return "no longer in the state it was queued in (changed while queued)"
    return None


class FlyClaimRefused(FlyRefusal):
    """A login claim given up for host capacity or because the machine did not
    keep the update (``LOGIN_CLAIM_FAILOVER_REASONS``); nothing was started.

    ``left_nothing`` is set by ``FlyExecutor.run``, and only once its clean-up
    verified that this run left no job on the machine, that its claim update
    can no longer apply, and that its lease and reservation are released.
    Only then may the same dispatch try another provider on Fly."""

    def __init__(self, reason: str, cooled_until: str):
        super().__init__(reason, cooled_until)
        self.left_nothing = False


class FlyConfigInvalid(FlyRefusal):
    """A cost, capacity or time setting is unset (where required),
    unparseable, non-finite or out of range: Fly is disabled until it is
    fixed. Never defaulted, never clamped; no retry time (waiting does not
    fix it). The message names the setting, never its value."""

    def __init__(self, reason: str):
        super().__init__(reason, "")


class FlyLaunchError(Exception):
    """The Fly API refused or failed to start the machine."""


class FlyPaused(FlyRefusal):
    """The host-wide Fly pause (``fly_pause``) is in force: nothing was
    launched, no token minted and nothing reserved. A refusal, never a local
    fallback; ``cooled_until`` is the pause's end (empty when unknown)."""

    def __init__(self, state: "fly_pause.PauseState", *, context: str = ""):
        # The summary, never the operator's free-text reason: this text
        # reaches SkillResult.error and every failure classifier after it.
        super().__init__(state.summary() + context, state.until_text())
        self.state = state


class FlyRoleBlocked(FlyPaused):
    """The role block (``fly_pause.read_role_block``) names this job's role:
    nothing was started. It is a ``FlyPaused`` so every caller refuses it the
    way it refuses the host-wide pause: never a local fallback (a local run of
    a blocked role would read through a different, unlimited identity)."""


def _halt_refusal(state: "fly_pause.PauseState") -> FlyPaused:
    """The refusal for a ``launch_halt`` answer that says no."""
    return (FlyRoleBlocked if state.is_role_block else FlyPaused)(state)


_OPAQUE_RUN = re.compile(r"[A-Za-z0-9+/=_\-]{40,}")

# Every Machines API lease nonce this process has held. A nonce is a secret
# (it authorises changes to a leased machine): it is never logged, recorded,
# put in a harness_event or a result, and any text that could carry one is
# passed through ``redact_nonces`` first.
_LEASE_NONCES: set[str] = set()
LEASE_NONCE_HEADER = "fly-machine-lease-nonce"


def redact_nonces(text: str) -> str:
    for nonce in list(_LEASE_NONCES):
        if nonce:
            text = text.replace(nonce, "[lease-nonce]")
    return text


class FlyApiError(Exception):
    """A Machines API failure. Its text reaches results, logs and operator
    notices, so any long opaque run (which could be an echoed, encoded job
    file) and any lease nonce is redacted, and the message is capped."""

    def __init__(self, status: int, message: str):
        safe = redact_nonces(_OPAQUE_RUN.sub("[redacted]", str(message)))[:200]
        super().__init__(f"Fly API HTTP {status}: {safe}")
        self.status = status
        self.detail = safe  # Fly's own text, already redacted and capped


def fly_refusal_reason(detail: str) -> str:
    """A label from a closed set for Fly's refusal text, so a log line or
    refusal message can say why without carrying Fly's own words (which
    could echo something secret the redaction above missed)."""
    text = str(detail).lower()
    if "insufficient memory" in text or "overcommit" in text:
        return "host_memory"
    if "version" in text:  # also covers "current_version"
        return "version_conflict"
    return "other"


# The labels for a claim update Fly ACCEPTED and the machine did not keep (a
# stopped machine carrying no job at all after the write). ``reverted``: the
# update can no longer apply. ``not_applied``: the machine is still at the
# version the update was conditional on, so Fly may yet apply it.
LOGIN_CLAIM_REVERTED = "reverted"
LOGIN_CLAIM_NOT_APPLIED = "not_applied"
# A claim finally refused for one of these says nothing about the job: another
# provider's machine may take it (once nothing is left behind).
LOGIN_CLAIM_FAILOVER_REASONS = frozenset(
    {"host_memory", LOGIN_CLAIM_REVERTED, LOGIN_CLAIM_NOT_APPLIED}
)


class FlyPausedError(FlyApiError):
    """Raised by ``FlyMachinesClient._call`` instead of sending a request
    while the host-wide pause is in force. Status 0: no request was made, so
    it proves nothing about any machine; every caller already treats a
    ``FlyApiError`` as "state unknown" and keeps what it holds."""

    def __init__(self, state: "fly_pause.PauseState"):
        super().__init__(0, state.summary())
        self.state = state


class FlyLeaseBusy(FlyApiError):
    """Another holder has the machine's lease."""


# ── Strict validation, one validator per response or record type ──────────────
#
# Each validator returns the object only when EVERY required field is present,
# non-null and of the right type; otherwise it raises ``FlyInvalid``. Nothing
# downstream turns absence into a value: an INVALID answer means "unknown",
# and in settlement, cleanup, lease release, reaping and recovery "unknown"
# keeps the reservation (unconfirmed, nonce retained). The field lists below
# are what the tests parametrise over, so a field added here is tested.

NONEMPTY_STR = "non-empty string"
STRING = "string"
OBJECT = "object"
NUMBER = "number"
INTEGER = "integer"
COUNT = "count (integer, 0 or more)"
POSITIVE_INT = "process id (integer above 1)"
BOOLEAN = "boolean"
MONTH = "month marker (YYYY-MM)"
DAY = "day marker (YYYY-MM-DD)"
NULLABLE_NUMBER = "number or null"

REQUIRED_FIELDS: dict[str, dict[str, str]] = {
    # GET /machines/{id}: everything a decision reads.
    "machine": {"id": NONEMPTY_STR, "state": NONEMPTY_STR, "instance_id": NONEMPTY_STR,
                "config": OBJECT},
    # Each entry of GET /machines.
    "list_entry": {"id": NONEMPTY_STR, "state": NONEMPTY_STR, "instance_id": NONEMPTY_STR,
                   "config": OBJECT},
    # The data of GET /machines/{id}/lease: the holder identity is required.
    "lease_view": {"description": NONEMPTY_STR, "expires_at": NUMBER},
    # The data of POST /machines/{id}/lease.
    "lease_grant": {"nonce": NONEMPTY_STR, "expires_at": NUMBER},
    # A reservation in the ledger.
    "ledger_entry": {"run_id": NONEMPTY_STR, "owner": NONEMPTY_STR, "started_at": NUMBER,
                     "deadline": NUMBER, "max_cost_usd": NUMBER, "login": BOOLEAN},
    # The ledger itself: the accounting period markers and counters.
    "ledger": {"month": MONTH, "day": DAY, "spend_usd": NUMBER, "launches_today": COUNT,
               "local_fallbacks": COUNT, "in_flight": OBJECT, "owners": OBJECT},
    # An owner's liveness proof in the ledger.
    "owner_record": {"id": NONEMPTY_STR, "pid": POSITIVE_INT, "host": NONEMPTY_STR,
                     "start": STRING, "heartbeat": NUMBER},
    # The runner's result record (run_job.build_record writes every field).
    "result_record": {"run_id": NONEMPTY_STR, "exit_code": INTEGER, "stdout": STRING,
                      "stdout_truncated": BOOLEAN, "stderr_tail": STRING,
                      "wall_ms": COUNT, "timed_out": BOOLEAN, "refused": STRING,
                      "probe_ok": BOOLEAN},
}  # fmt: skip

# Optional fields: may be absent, but when present must have this type.
OPTIONAL_FIELDS: dict[str, dict[str, type | tuple | str]] = {
    "machine_config": {"files": list, "env": dict, "metadata": dict},
    "config_metadata": {"ateles_run_id": str},
    "config_env": {"ATELES_RUN_ID": str},
    "ledger_entry": {"machine_id": str, "lease_nonce": str, "unconfirmed": bool,
                     "lease_expires": NULLABLE_NUMBER, "untracked": bool,
                     "unconfirmed_reason": str, "claim_write_version": NONEMPTY_STR,
                     "claim_write_at": NUMBER, "provider": str, "task_id": str},
    # Every other kind declares that it has no optional fields.
    "machine": {}, "list_entry": {}, "lease_view": {}, "lease_grant": {},
    "ledger": {"queue_waiters": dict, "run_durations": dict, "recovery_claims": dict},
    "owner_record": {}, "result_record": {},
}  # fmt: skip


class FlyInvalid(FlyApiError):
    """A response or record that does not pass its validator: unknown."""

    def __init__(self, kind: str, why: str):
        super().__init__(0, f"invalid {kind}: {why}")
        self.kind = kind


# Canonical markers only: ASCII digits, a real calendar month or day, and
# exactly the text that date formats back to.
_MONTH_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])", re.ASCII)
_DAY_RE = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])", re.ASCII)


def _calendar_marker(value: Any, pattern: "re.Pattern[str]", fmt: str) -> bool:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        return False
    try:
        parsed = datetime.strptime(value, fmt)
    except ValueError:
        return False  # e.g. February 31
    return parsed.strftime(fmt) == value


def _finite_number(value: Any, low: float, high: float) -> bool:
    """A real int or float with low <= value <= high. Written so that NaN
    fails (every comparison with NaN is false); infinities fail the bound."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return low <= value <= high


def _ledger_instant(value: Any) -> bool:
    if not _finite_number(value, 0, MAX_RECORD_NUMBER):
        return False
    try:
        parsed = datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _type_ok(value: Any, expected: str) -> bool:
    if expected == NONEMPTY_STR:
        return isinstance(value, str) and bool(value)
    if expected == STRING:
        return isinstance(value, str)
    if expected == OBJECT:
        return isinstance(value, dict)
    if expected == NUMBER:
        return _finite_number(value, 0, MAX_RECORD_NUMBER)
    if expected == NULLABLE_NUMBER:
        return value is None or _finite_number(value, 0, MAX_RECORD_NUMBER)
    if expected == INTEGER:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == COUNT:
        return isinstance(value, int) and _finite_number(value, 0, MAX_RECORD_COUNT)
    if expected == POSITIVE_INT:
        return isinstance(value, int) and not isinstance(value, bool) and value > 1
    if expected == BOOLEAN:
        return isinstance(value, bool)
    if expected == MONTH:
        return _calendar_marker(value, _MONTH_RE, "%Y-%m")
    if expected == DAY:
        return _calendar_marker(value, _DAY_RE, "%Y-%m-%d")
    raise ValueError(expected)


def validate(kind: str, data: Any) -> dict:
    """The validated object for *kind*, or raise ``FlyInvalid``."""
    if not isinstance(data, dict):
        raise FlyInvalid(kind, "not an object")
    for name, expected in REQUIRED_FIELDS[kind].items():
        if name not in data or data[name] is None:
            raise FlyInvalid(kind, f"{name} is missing")
        if not _type_ok(data[name], expected):
            raise FlyInvalid(kind, f"{name} is not a {expected}")
    for name, expected in OPTIONAL_FIELDS[kind].items():
        if name not in data:
            continue
        ok = (_type_ok(data[name], expected) if isinstance(expected, str)
              else isinstance(data[name], expected))  # fmt: skip
        if not ok:
            raise FlyInvalid(kind, f"{name} has the wrong type")
    if kind in ("machine", "list_entry"):
        _validate_config(kind, data["config"])
    if kind == "ledger_entry" and not data["deadline"] >= data["started_at"]:
        # A window that ends before it starts would charge nothing.
        raise FlyInvalid(kind, "deadline is before started_at")
    return data


def _validate_config(kind: str, config: dict) -> None:
    for name, expected in OPTIONAL_FIELDS["machine_config"].items():
        if name in config and not isinstance(config[name], expected):
            raise FlyInvalid(kind, f"config.{name} has the wrong type")
    for section, spec in (("metadata", "config_metadata"), ("env", "config_env")):
        values = config.get(section) if section in config else None
        if isinstance(values, dict):
            for name, expected in OPTIONAL_FIELDS[spec].items():
                if name in values and not isinstance(values[name], expected):
                    raise FlyInvalid(kind, f"config.{section}.{name} has the wrong type")


def _render_wall(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="minutes")


@dataclass(frozen=True)
class Limit:
    """One setting that controls money, capacity or time.

    ``low`` and ``high`` are finite inclusive bounds in the setting's own
    unit, and ``low`` is above zero: a zero, negative, non-finite or
    out-of-range value disables Fly. ``default`` is the documented value for
    an UNSET setting, or None when the setting is required. ``scale`` turns
    the setting's unit into the config field's (the hourly rate is kept per
    second)."""

    env: str
    attr: str
    kind: type
    low: float
    high: float
    default: float | None
    scale: float = 1.0


LIMITS: tuple[Limit, ...] = (
    Limit("APIS_FLY_MONTHLY_BUDGET_USD", "budget_usd", float, 0.01, 1000.0,
          DEFAULT_MONTHLY_BUDGET_USD),
    Limit("APIS_FLY_MAX_MACHINES_PER_DAY", "max_per_day", int, 1, 1000,
          DEFAULT_MAX_MACHINES_PER_DAY),
    Limit("APIS_FLY_MAX_CONCURRENT", "max_concurrent", int, 1, 50, DEFAULT_MAX_CONCURRENT),
    Limit("APIS_FLY_QUEUE_MAX_WAIT_SECONDS", "queue_max_wait_seconds", int, 1, 86400,
          DEFAULT_QUEUE_MAX_WAIT_SECONDS),
    Limit("APIS_FLY_BUILD_QUEUE_MAX_WAIT_SECONDS", "build_queue_max_wait_seconds", int, 1,
          86400, DEFAULT_BUILD_QUEUE_MAX_WAIT_SECONDS),
    Limit("APIS_FLY_RATE_PER_HOUR_USD", "rate_per_second_usd", float, 0.0001, 100.0,
          DEFAULT_RATE_PER_HOUR_USD, scale=3600),
    Limit("APIS_FLY_STORAGE_GB_MONTH_USD", "storage_gb_month_usd", float, 0.001, 10.0,
          DEFAULT_STORAGE_GB_MONTH_USD),
)  # fmt: skip
# Fields with no setting of their own, checked the same way on every config
# (including one constructed directly).
FIXED_LIMITS: tuple[Limit, ...] = (
    Limit("login_volume_gb", "login_volume_gb", float, 0.1, 500.0, DEFAULT_LOGIN_VOLUME_GB),
    Limit("rootfs_gb", "rootfs_gb", float, 0.1, 500.0, DEFAULT_ROOTFS_GB),
)

# Settings that may be left unset with no default: unset means "no setting of
# this kind", never a value. A supplied value is parsed exactly like a LIMITS
# one, and an invalid one disables Fly the same way.
#
# APIS_FLY_DISPATCH_TIMEOUT is the Fly-only execution timeout and ceiling.
# Unset, a Fly job keeps the shared dispatch timeout (APIS_DISPATCH_TIMEOUT)
# exactly as before; set, a Fly job with no caller timeout runs with it, and a
# shorter caller timeout is kept. Local runs never read it.
FLY_DISPATCH_TIMEOUT = Limit("APIS_FLY_DISPATCH_TIMEOUT", "dispatch_timeout_seconds", int, 1,
                             MAX_JOB_TIMEOUT_SECONDS, None)  # fmt: skip
OPTIONAL_LIMITS: tuple[Limit, ...] = (FLY_DISPATCH_TIMEOUT,)

_SETTING_PATTERN = {int: re.compile(r"[0-9]{1,12}", re.ASCII),
                    float: re.compile(r"[0-9]{1,12}(\.[0-9]{1,12})?", re.ASCII)}  # fmt: skip


def _limit_range(limit: Limit) -> str:
    return f"{limit.kind.__name__} from {limit.low:g} to {limit.high:g}"


def parse_setting(limit: Limit, env: Any) -> float:
    """The setting's value in the config field's unit, or raise
    ``FlyConfigInvalid`` naming it. Unset uses the documented default only
    when one is declared; a supplied value must be a plain ASCII decimal
    (no sign, exponent, NaN or infinity) within the bounds. Never clamped."""
    if limit.env not in env:
        if limit.default is None:
            raise FlyConfigInvalid(f"{limit.env} is required and unset")
        value = limit.default
    else:
        text = str(env[limit.env]).strip()
        if not _SETTING_PATTERN[limit.kind].fullmatch(text):
            raise FlyConfigInvalid(
                f"{limit.env} is not a plain decimal {_limit_range(limit)}")
        value = limit.kind(text)
    if not _finite_number(value, limit.low, limit.high):
        raise FlyConfigInvalid(f"{limit.env} is outside {_limit_range(limit)}")
    return value if limit.scale == 1 else value / limit.scale


def parse_optional_setting(limit: Limit, env: Any) -> float | None:
    """``parse_setting`` for an ``OPTIONAL_LIMITS`` setting: None when it is
    unset, otherwise the same strict parse (``FlyConfigInvalid`` naming the
    setting, never its value)."""
    if limit.env not in env:
        return None
    return parse_setting(limit, env)


def resolve_dispatch_timeout(config: "FlyConfig", caller_timeout: int | None,
                             shared_default: int | None = None) -> int:  # fmt: skip
    """The timeout a Fly job runs with, decided once the job is bound for Fly.

    With ``APIS_FLY_DISPATCH_TIMEOUT`` unset this is the prior behaviour: the
    caller's timeout, else the shared dispatch timeout. Set, it is the
    default for a caller that gave none (None) and the ceiling for one that
    did: a shorter caller timeout is kept, a longer one is lowered to the
    ceiling (logged), so no caller runs past it. A caller value that is not
    a valid number is returned unchanged for ``build_job`` to refuse.
    ``config`` must already have passed ``require_valid_limits``."""
    shared = DISPATCH_TIMEOUT_DEFAULT if shared_default is None else shared_default
    ceiling = config.dispatch_timeout_seconds
    if caller_timeout is None:
        return shared if ceiling is None else int(ceiling)
    if ceiling is None:
        return caller_timeout
    if _finite_number(caller_timeout, 1, MAX_JOB_TIMEOUT_SECONDS) and caller_timeout > ceiling:
        log.warning(f"[fly] caller timeout {int(caller_timeout)}s is above "
                    f"{FLY_DISPATCH_TIMEOUT.env}; the Fly job runs with {int(ceiling)}s")  # fmt: skip
        return int(ceiling)
    return caller_timeout


def _csv(raw: str) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


# Dispatch classes whose every caller has been checked to treat an unknown
# remote outcome as terminal (no retry, no re-dispatch, no failover). Only
# these can be opted in through APIS_FLY_RUNNER_CLASSES; adding one means
# checking every retry lane that can re-dispatch it.
#
# ``lens_review:<lens>`` is vetted on this basis: a lens on Fly holds a
# read-only GitHub token and no Neotoma tools, and the dispatcher publishes
# its verdict from the Mac only after the run returns. A lost or unknown run
# therefore has no effects, and the bounded same-head sweeps re-running it
# cannot double-post (nothing reserves a lens receipt before launch).
FLY_VETTED_CLASSES: frozenset[str] = frozenset({
    "carry_forward_check",
    "open_or_merge_pr",
    *(model_tiering.lens_review_class(lens) for lens in model_tiering.KNOWN_LENSES),
})
# Classes that may be listed (the operator's opt-in) but are never routed by
# class alone: only a builder's delivery path, which forces ``runner="fly"``
# with a delivery spec, sends them to Fly. Every retry lane that can re-run a
# builder treats a launched delivery's outcome as terminal (tested in
# test_fly_delivery_dispatch.py), which is what vetting this class required.
DELIVERY_ONLY_CLASSES: frozenset[str] = frozenset({"open_or_merge_pr"})
# The job-only credential name of a delivery's GitHub token, and the stdin
# and argv placeholders the job runner fills in (deploy/fly-runner/run_job.py
# defines the same names; a test pins them together).
DELIVERY_TOKEN_NAME = "ATELES_DELIVERY_GITHUB_TOKEN"

# Callbacks told of every credential minted for a job the moment it exists (the job's secrets are
# cleared after the run, so a late look finds nothing). skill_runner registers its output redaction.
CHILD_CREDENTIAL_HOOKS: list[Callable[[str], None]] = []


def _announce_child_credential(value: str | None) -> None:
    """Tell the redaction registry of a minted credential. If it cannot be registered the job is NOT
    launched: its output could not be redacted, and the token is cleared with the job's secrets."""
    for hook in list(CHILD_CREDENTIAL_HOOKS):
        try:
            hook(value)
        except Exception:  # noqa: BLE001
            raise FlyIneligible(
                "a credential minted for this job could not be registered for output redaction"
            ) from None
WORKSPACE_PLACEHOLDER = "@@ATELES_JOB_WORKSPACE@@"
PR_FILE_PLACEHOLDER = "@@ATELES_JOB_PR_FILE@@"
# argv placeholders for the checkout's .git directory and the directory that
# holds the pull request text: Codex's workspace-write sandbox protects a .git
# inside the workspace and does not cover the export directory, so a delivery
# grants exactly these two with --add-dir.
GIT_DIR_PLACEHOLDER = "@@ATELES_JOB_GIT_DIR@@"
PR_DIR_PLACEHOLDER = "@@ATELES_JOB_PR_DIR@@"
DELIVERY_SPEC_KEYS = ("branch", "base_branch", "author_name", "author_email")
# The fly_runner_result fields a delivering job's record carries.
DELIVERY_RESULT_FIELDS = ("delivery_status", "delivery_reason", "delivery_branch",
                          "delivery_commit", "pr_number", "pr_url")  # fmt: skip

# Chosen by Apis from the admitted repository, never from task or prompt text.
DEFAULT_ORIGIN_CAP_BYTES = 300 * 1024 * 1024
REPOSITORY_ORIGIN_CAPS = {"markmhendrickson/markmhendrickson": 512 * 1024 * 1024}


def origin_cap_for_repository(repository: str) -> int:
    value = (REPOSITORY_ORIGIN_CAPS[repository] if repository in REPOSITORY_ORIGIN_CAPS
             else DEFAULT_ORIGIN_CAP_BYTES)
    if type(value) is not int or not 0 < value <= 512 * 1024 * 1024:
        log.warning("[fly] invalid origin cap for repository %s; using default", repository)
        return DEFAULT_ORIGIN_CAP_BYTES
    return value


def runner_classes() -> frozenset[str]:
    """The dispatch classes (``action_class`` values) opted onto Fly: those
    listed in ``APIS_FLY_RUNNER_CLASSES`` that are also vetted. An unvetted
    class is ignored, with a warning."""
    listed = frozenset(_csv(os.environ.get("APIS_FLY_RUNNER_CLASSES", "")))
    unvetted = listed - FLY_VETTED_CLASSES
    if unvetted:
        log.warning(
            "[fly] ignoring unvetted classes in APIS_FLY_RUNNER_CLASSES: "
            f"{sorted(unvetted)}; vetted: {sorted(FLY_VETTED_CLASSES)}"
        )
    return listed & FLY_VETTED_CLASSES


def delivery_opted_in() -> bool:
    """Whether the operator opted builder deliveries onto Fly: the delivery
    class is listed in ``APIS_FLY_RUNNER_CLASSES``. Unset, it is False."""
    return bool(DELIVERY_ONLY_CLASSES & runner_classes())


def wants_fly(runner: str | None, action_class: str | None) -> bool:
    """Whether this dispatch should try the fly executor at all.

    ``runner="local"`` always stays local; ``runner="fly"`` forces Fly; with
    no explicit runner, only an opted-in ``action_class`` goes to Fly. With
    ``APIS_FLY_RUNNER_CLASSES`` unset this is False for every dispatch.
    """
    if runner == "local":
        return False
    if runner == "fly":
        return True
    return (bool(action_class) and action_class in runner_classes()
            and action_class not in DELIVERY_ONLY_CLASSES)  # fmt: skip


@dataclass
class FlyConfig:
    app: str
    api_token: str
    image: str
    region: str
    api_base: str = FLY_API_BASE_DEFAULT
    budget_usd: float = DEFAULT_MONTHLY_BUDGET_USD
    max_per_day: int = DEFAULT_MAX_MACHINES_PER_DAY
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    ledger_path: Path = Path.home() / ".config" / "ateles" / "fly-runner-ledger.json"
    login_machines: dict[str, str | tuple[str, ...]] = field(default_factory=dict)
    queue_max_wait_seconds: int = DEFAULT_QUEUE_MAX_WAIT_SECONDS
    build_queue_max_wait_seconds: int = DEFAULT_BUILD_QUEUE_MAX_WAIT_SECONDS
    local_fallback: bool = True
    github_app_prefix: str = "ATELES_REVIEWER_APP"
    extra_probe_env_names: tuple[str, ...] = ()
    rate_per_second_usd: float = DEFAULT_RATE_PER_HOUR_USD / 3600
    storage_gb_month_usd: float = DEFAULT_STORAGE_GB_MONTH_USD
    login_volume_gb: float = DEFAULT_LOGIN_VOLUME_GB
    rootfs_gb: float = DEFAULT_ROOTFS_GB
    cursor_login_dirs: tuple[str, ...] = (".cursor", ".config/cursor")
    # The Fly-only dispatch timeout (FLY_DISPATCH_TIMEOUT), or None when unset.
    dispatch_timeout_seconds: int | None = None
    # Problems found while loading the limit settings (names, never values).
    setting_problems: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> "FlyConfig":
        env = os.environ
        limits: dict[str, float] = {}
        problems: list[str] = []
        for limit in LIMITS:
            try:
                limits[limit.attr] = parse_setting(limit, env)
            except FlyConfigInvalid as exc:
                problems.append(str(exc))
                # Never a default: a NaN fails every limit check, and
                # admission refuses on ``problems`` before any check runs.
                limits[limit.attr] = math.nan
        for limit in OPTIONAL_LIMITS:
            try:
                limits[limit.attr] = parse_optional_setting(limit, env)
            except FlyConfigInvalid as exc:
                problems.append(str(exc))
                limits[limit.attr] = math.nan
        login = {}
        for provider in sorted(LOGIN_PROVIDERS):
            name = login_machine_setting(provider)
            plural = login_machines_setting(provider)
            single_value = env[name].strip() if name in env else None
            plural_value = env[plural].strip() if plural in env else None
            if single_value and plural_value:
                problems.append(f"{name} and {plural} cannot both be set")
            if plural_value:
                ids = tuple(part.strip() for part in plural_value.split(","))
                if not 1 <= len(ids) <= 8 or not all(ids) or len(set(ids)) != len(ids):
                    problems.append(f"{plural} needs 1-8 unique machine IDs")
                else:
                    login[provider] = ids
            elif single_value:
                login[provider] = single_value
        ledger = env.get("APIS_FLY_LEDGER_FILE", "").strip()
        return cls(
            app=env.get("APIS_FLY_APP", "").strip(),
            api_token=env.get("APIS_FLY_API_TOKEN", "").strip(),
            image=env.get("APIS_FLY_IMAGE", "").strip(),
            region=env.get("APIS_FLY_REGION", "").strip(),
            api_base=(env.get("APIS_FLY_API_BASE", "").strip() or FLY_API_BASE_DEFAULT).rstrip("/"),
            **limits,
            setting_problems=tuple(problems),
            ledger_path=Path(ledger).expanduser() if ledger else cls.ledger_path,
            login_machines=login,
            local_fallback=env.get("APIS_FLY_LOCAL_FALLBACK", "1").strip() != "0",
            github_app_prefix=(
                env.get("APIS_FLY_GITHUB_APP_PREFIX", "").strip() or "ATELES_REVIEWER_APP"
            ),
            extra_probe_env_names=tuple(_csv(env.get("APIS_FLY_PROBE_ENV_NAMES", ""))),
            cursor_login_dirs=tuple(
                _csv(env.get("APIS_FLY_CURSOR_LOGIN_DIRS", "")) or (".cursor", ".config/cursor")
            ),
        )

    def pause_state(self) -> "fly_pause.PauseState":
        """The host-wide Fly pause, read from its one fixed path
        (``fly_pause.pause_file``), whatever the ledger setting."""
        return fly_pause.read_pause(fly_pause.pause_file())

    def launch_halt(self, role: str) -> "fly_pause.PauseState":
        """May *role* launch now? The host-wide pause, else its role block
        (``fly_pause.launch_halt``)."""
        return fly_pause.launch_halt(role)

    def missing(self) -> list[str]:
        """Names of required settings that are unset (names only)."""
        out = []
        for name, value in (
            ("APIS_FLY_APP", self.app),
            ("APIS_FLY_API_TOKEN", self.api_token),
            ("APIS_FLY_IMAGE", self.image),
            ("APIS_FLY_REGION", self.region),
        ):
            if not value:
                out.append(name)
        return out

    def limit_problems(self) -> list[str]:
        """Every limit that is not a valid finite value within its bounds:
        the problems found when loading, plus a check of the fields
        themselves (a config may be constructed directly)."""
        out = list(self.setting_problems)
        for limit in (*LIMITS, *FIXED_LIMITS, *OPTIONAL_LIMITS):
            if any(p.startswith(limit.env + " ") for p in out):
                continue
            value = getattr(self, limit.attr)
            if value is None and limit in OPTIONAL_LIMITS:
                continue  # unset: no setting of this kind
            if limit.kind is int and (isinstance(value, bool) or not isinstance(value, int)):
                out.append(f"{limit.env} is not an int")
            elif not _finite_number(value, limit.low / limit.scale, limit.high / limit.scale):
                out.append(f"{limit.env} is outside {_limit_range(limit)}")
        return out

    def require_valid_limits(self) -> None:
        """Refuse every Fly launch while any limit is invalid."""
        problems = self.limit_problems()
        all_ids: list[str] = []
        for provider, value in self.login_machines.items():
            ids = login_machine_ids(value)
            if (not 1 <= len(ids) <= 8 or len(set(ids)) != len(ids)
                    or any(not re.fullmatch(r"[A-Za-z0-9-]{1,64}", mid) for mid in ids)):
                problems.append(f"{login_machines_setting(provider)} needs 1-8 unique machine IDs")
            all_ids.extend(ids)
        if len(set(all_ids)) != len(all_ids):
            problems.append("login machine IDs must be unique across providers")
        if problems:
            raise FlyConfigInvalid(
                "Fly is disabled: " + "; ".join(problems)
                + ". Fix the setting; no Fly launches until then."
            )

    def longest_default_run_seconds(self) -> int:
        """The dispatch timeout charged for a Fly machine whose own window is
        unknown: the longer of the shared default and the Fly-only timeout,
        so a longer Fly timeout is never under-charged."""
        ceiling = self.dispatch_timeout_seconds
        if ceiling is None or not _finite_number(ceiling, 1, MAX_JOB_TIMEOUT_SECONDS):
            return DISPATCH_TIMEOUT_DEFAULT
        return max(DISPATCH_TIMEOUT_DEFAULT, int(ceiling))

    def monthly_storage_usd(self) -> float:
        """Volume plus stopped-rootfs storage of the long-lived login machines."""
        n = sum(len(login_machine_ids(value)) for value in self.login_machines.values())
        return n * (self.login_volume_gb + self.rootfs_gb) * self.storage_gb_month_usd


# ── Ledger: dollars, daily count, concurrency, in-flight machines ─────────────


def _month_key(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m")


def _day_key(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def _next_month_start(ts: float) -> float:
    d = datetime.fromtimestamp(ts, tz=timezone.utc)
    year, month = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return datetime(year, month, 1, tzinfo=timezone.utc).timestamp()


def _next_day_start(ts: float) -> float:
    d = datetime.fromtimestamp(ts, tz=timezone.utc)
    return (datetime(d.year, d.month, d.day, tzinfo=timezone.utc) + timedelta(days=1)).timestamp()


def process_start_token(pid: int) -> str | None:
    """When *pid* started, as an opaque token; None when it is not running.

    "" means running with an unreadable start time. Comparing tokens detects
    a pid that was reused by a different process after its owner died.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        # 0 and negatives address process GROUPS, 1 is init: never an owner.
        return ""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None  # the one positive answer: no such process
    except PermissionError:
        pass  # exists, owned by someone else
    except OSError:
        return ""
    # From here the process EXISTS: every failure below is "start unknown"
    # (""), never "not running".
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            # Field 22 (starttime); fields after the parenthesised name start at 3.
            return stat.read_text().rsplit(")", 1)[1].split()[19]
        except (OSError, IndexError):
            return ""
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5, check=False,
        ).stdout.strip()  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return ""
    # An empty answer from ps is not proof the process ended (kill just said
    # it exists): its start time is unknown.
    return out if out else ""


def this_process_owner(instance_id: str) -> dict:
    """The liveness proof recorded with every reservation this process makes."""
    pid = os.getpid()
    start = process_start_token(pid)
    return {
        "id": instance_id,
        "pid": pid,
        "start": start if isinstance(start, str) else "",  # unknown start: ""
        "host": socket.gethostname(),
    }


def owner_provably_dead(record: dict | None) -> bool:
    """True only when the owner's process is provably gone: same host, and its
    pid is not running or now belongs to a process that started at another
    time. Anything unknown (another host, no record, unreadable start time)
    is NOT proof of death; staleness rules decide those."""
    try:
        record = validate("owner_record", record)
    except FlyInvalid:
        return False  # an unreadable record proves nothing
    if record["host"] != socket.gethostname():
        return False
    token = process_start_token(record["pid"])
    if token is None:
        return True  # positively: no such process
    # A different, KNOWN start time on the same pid: the pid was reused.
    return bool(token) and bool(record["start"]) and token != record["start"]


class FlyLedgerError(Exception):
    """The ledger file exists but cannot be read: accounting is unknown."""


def queued_task_ids_in_unreadable_ledger(ledger: "FlyLedger") -> set[str]:
    """Best-effort labels for an alert; never use unvalidated rows as evidence."""
    ids: set[str] = set()
    try:
        _, raw = ledger._read_document()
    except (FlyLedgerError, AttributeError):
        return ids
    if not isinstance(raw, dict):
        return ids
    for section in ("queue_waiters", "in_flight", "deliveries"):
        rows = raw.get(section)
        if isinstance(rows, dict):
            ids.update(row["task_id"] for row in rows.values()
                       if isinstance(row, dict) and isinstance(row.get("task_id"), str)
                       and row["task_id"])
    claims = raw.get("recovery_claims")
    if isinstance(claims, dict):
        ids.update(key for key in claims if isinstance(key, str) and key)
    return ids


def _new_entry(entry: dict) -> dict:
    """A reservation about to be written must pass the same validator every
    read applies, or nothing is written."""
    try:
        return validate("ledger_entry", entry)
    except FlyInvalid as exc:
        raise FlyLedgerError(f"refusing to write a reservation: {exc}") from None


@dataclass(frozen=True)
class LedgerSnapshot:
    """The ledger as ONE call of the validator read it, under the lock.

    Every field is validated (period markers, counters, every reservation,
    every owner record) and the period is rolled. Decisions read these
    fields only, never the raw file; writes start from ``document()``.
    """

    month: str
    day: str
    spend_usd: float
    launches_today: int
    local_fallbacks: int
    entries: dict[str, dict]
    owners: dict[str, dict]
    deliveries: dict[str, dict] = field(default_factory=dict)
    queue_waiters: dict[str, dict] = field(default_factory=dict)
    run_durations: dict[str, list[float]] = field(default_factory=dict)
    recovery_claims: dict[str, dict] = field(default_factory=dict)

    def outstanding_usd(self) -> float:
        """The reserved maximum cost of every reservation still held,
        recomputed from the validated reservations each time."""
        return sum(float(e["max_cost_usd"]) for e in self.entries.values())

    def check_totals(self, config: FlyConfig, name: str) -> None:
        """Admission's consistency checks: each stored total must agree with
        what the validated reservations say, or the ledger is INVALID."""
        rate = config.rate_per_second_usd
        for key, e in self.entries.items():
            # A reservation's stored cost must cover its whole window at the
            # current rate (a lower cost would under-reserve the budget).
            needed = (e["deadline"] - e["started_at"]) * rate
            if not e["max_cost_usd"] >= needed * (1 - 1e-9):
                raise FlyLedgerError(
                    f"Fly ledger {name}: reservation {key}'s reserved cost does not cover "
                    "its window at the current rate")
        admitted_today = sum(
            1 for e in self.entries.values()
            if not ("untracked" in e and e["untracked"]) and _day_key(e["started_at"]) == self.day
        )  # fmt: skip
        if not self.launches_today >= admitted_today:
            raise FlyLedgerError(
                f"Fly ledger {name}: the day's launch count is below the reservations "
                "admitted today")
        if not _finite_number(self.outstanding_usd(), 0, MAX_RECORD_NUMBER):
            raise FlyLedgerError(f"Fly ledger {name}: the reserved total is not a finite amount")

    def document(self) -> dict:
        """A fresh document built from the validated fields, for writing."""
        return {
            "month": self.month, "day": self.day, "spend_usd": self.spend_usd,
            "launches_today": self.launches_today, "local_fallbacks": self.local_fallbacks,
            "in_flight": copy.deepcopy(self.entries), "owners": copy.deepcopy(self.owners),
            **({"deliveries": copy.deepcopy(self.deliveries)} if self.deliveries else {}),
            **({"queue_waiters": copy.deepcopy(self.queue_waiters)} if self.queue_waiters else {}),
            **({"run_durations": copy.deepcopy(self.run_durations)} if self.run_durations else {}),
            **({"recovery_claims": copy.deepcopy(self.recovery_claims)}
              if self.recovery_claims else {}),
        }  # fmt: skip


class FlyLedger:
    """A local JSON ledger, like the tier ledger.

    One reservation per run, keyed by run id and written BEFORE any Fly call.
    Each carries its owner (the Apis process instance that made it), the
    machine once known, its window and its reserved maximum cost. A
    reservation counts against the concurrency cap and the budget until it is
    settled (termination confirmed, runtime charged once) or released
    (provably nothing ran). A lock serialises this process's threads.

    An existing ledger that cannot be parsed fails CLOSED: admission refuses,
    because resetting it would forget spend and running machines.
    """

    def __init__(self, path: Path, *, owner: dict | None = None,
                 clock: Callable[[], float] = time.time):  # fmt: skip
        self.path = Path(path)
        self._lock = threading.Lock()
        # This process's liveness proof; refreshed (heartbeat) on every write.
        self.owner = owner
        self._clock = clock

    @contextlib.contextmanager
    def _locked(self):
        """This process's threads AND every other process sharing the file
        (Apis and any ``dispatch_role --runner fly`` CLI) serialise here."""
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path.with_name(self.path.name + ".lock"), "a+") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def heartbeat(self) -> None:
        """Refresh this process's owner heartbeat."""
        if self.owner is None:
            return
        with self._locked():
            try:
                snap = self._snapshot(self._clock())
            except FlyLedgerError:
                return
            self._save(snap.document())

    # ── the one validator ────────────────────────────────────────────────

    def _read_document(self) -> tuple[bool, Any]:
        """``(exists, parsed)``: the raw file, parsed but NOT validated. Only
        ``_snapshot`` reads it. Absence is decided ONLY by the file not
        existing; an existing file is never "no ledger", whatever it holds."""
        if not self.path.exists():
            return False, None
        try:
            # Strict UTF-8 (a byte-order mark or bad bytes are unreadable).
            return True, json.loads(self.path.read_bytes().decode("utf-8", errors="strict"))
        except (OSError, ValueError):
            raise FlyLedgerError(f"Fly ledger {self.path.name} is unreadable") from None

    def _snapshot(self, now: float, config: FlyConfig | None = None, *,
                  admission: bool = False) -> LedgerSnapshot:  # fmt: skip
        """THE validated ledger, or ``FlyLedgerError`` (INVALID).

        Every number any decision reads comes from this object, produced in
        one call, under the lock, immediately before that decision. It
        validates every top-level field, every reservation and every owner
        record with the same validators, and rolls the period. With
        ``admission`` it also recomputes the derived totals from the
        validated reservations and refuses on any mismatch with what is
        stored beside them. The caller must hold ``_locked()``.
        """
        name = self.path.name
        exists, raw = self._read_document()
        if not exists:
            # The only "new period" without a marker: no ledger file at all.
            raw = {"month": None, "spend_usd": 0.0, "day": None, "launches_today": 0,
                   "local_fallbacks": 0, "in_flight": {}, "owners": {}}  # fmt: skip
        else:
            try:
                # Any existing document, whatever its top level (null, a list,
                # a string, an empty object...), must pass the validator.
                validate("ledger", raw)
            except FlyInvalid as exc:
                raise FlyLedgerError(f"Fly ledger {name}: {exc}") from None
        entries: dict[str, dict] = {}
        for key, entry in raw["in_flight"].items():
            try:
                entry = validate("ledger_entry", entry)
            except FlyInvalid as exc:
                raise FlyLedgerError(f"Fly ledger {name}: reservation {key}: {exc}") from None
            if entry["run_id"] != key:
                raise FlyLedgerError(f"Fly ledger {name}: reservation {key} names another run")
            if not _ledger_instant(entry["started_at"]) or not _ledger_instant(entry["deadline"]):
                raise FlyLedgerError(f"Fly ledger {name}: reservation {key} timestamp is unreadable")
            entries[key] = copy.deepcopy(entry)
        owners: dict[str, dict] = {}
        for key, record in raw["owners"].items():
            try:
                record = validate("owner_record", record)
            except FlyInvalid as exc:
                raise FlyLedgerError(f"Fly ledger {name}: owner {key}: {exc}") from None
            if record["id"] != key:
                raise FlyLedgerError(f"Fly ledger {name}: owner {key} names another owner")
            if not _ledger_instant(record["heartbeat"]):
                raise FlyLedgerError(f"Fly ledger {name}: owner {key} heartbeat is unreadable")
            owners[key] = copy.deepcopy(record)
        deliveries = raw.get("deliveries", {})
        if not isinstance(deliveries, dict) or not all(
            isinstance(key, str) and isinstance(value, dict)
            and isinstance(value.get("status"), str)
            and ("associated_keys" not in value or (isinstance(value["associated_keys"], list)
                 and all(isinstance(k, str) and k for k in value["associated_keys"])))
            for key, value in deliveries.items()
        ):
            raise FlyLedgerError(f"Fly ledger {name}: delivery receipts are unreadable")
        waiters = raw.get("queue_waiters", {})
        if not isinstance(waiters, dict) or not all(
            isinstance(key, str) and key
            and isinstance(value, dict)
            and {"provider", "task_id", "owner", "entered_at", "updated_at"} <= set(value)
            and set(value) <= {"provider", "task_id", "owner", "entered_at", "updated_at", "review"}
            # Older waiter rows have no review field; they remain live in FIFO order.
            and ("review" not in value or isinstance(value["review"], bool))
            and value["provider"] in LOGIN_PROVIDERS
            and isinstance(value["task_id"], str)
            and isinstance(value["owner"], str)
            and _ledger_instant(value["entered_at"])
            and _ledger_instant(value["updated_at"])
            and value["updated_at"] >= value["entered_at"]
            for key, value in waiters.items()
        ):
            raise FlyLedgerError(f"Fly ledger {name}: queue waiters are unreadable")
        durations = raw.get("run_durations", {})
        if not isinstance(durations, dict) or not all(
            provider in LOGIN_PROVIDERS and isinstance(values, list)
            and len(values) <= 5 and all(_finite_number(v, 0, MAX_RECORD_NUMBER)
                                         for v in values)
            for provider, values in durations.items()
        ):
            raise FlyLedgerError(f"Fly ledger {name}: run durations are unreadable")
        claims = raw.get("recovery_claims", {})
        if not isinstance(claims, dict) or not all(
            isinstance(task_id, str) and task_id
            and isinstance(value, dict)
            and {"claimed_at", "reason"} <= set(value)
            and set(value) <= {"claimed_at", "reason", "confirmed_at"}
            and _ledger_instant(value["claimed_at"])
            and isinstance(value["reason"], str) and value["reason"]
            and ("confirmed_at" not in value or (
                _ledger_instant(value["confirmed_at"])
                and value["confirmed_at"] >= value["claimed_at"]))
            for task_id, value in claims.items()
        ):
            raise FlyLedgerError(f"Fly ledger {name}: recovery claims are unreadable")
        period = {"month": raw["month"], "day": raw["day"], "spend_usd": raw["spend_usd"],
                  "launches_today": raw["launches_today"]}  # fmt: skip
        self._roll(period, now)  # refuses a later period; resets only on a rollover
        snap = LedgerSnapshot(
            month=period["month"], day=period["day"], spend_usd=float(period["spend_usd"]),
            launches_today=period["launches_today"], local_fallbacks=raw["local_fallbacks"],
            entries=entries, owners=owners, deliveries=copy.deepcopy(deliveries),
            queue_waiters=copy.deepcopy(waiters), run_durations=copy.deepcopy(durations),
            recovery_claims=copy.deepcopy(claims),
        )
        if admission:
            if config is None:
                raise FlyLedgerError("admission needs the configuration it is checked against")
            snap.check_totals(config, name)
        return snap

    def _load(self) -> dict:
        """The validated ledger as a document (for writing back)."""
        return self._snapshot(self._clock()).document()

    def _save(self, data: dict) -> None:
        if data["month"] is None or data["day"] is None:
            # A brand-new ledger gets its period markers before its first
            # write, so a saved ledger always carries valid ones.
            self._roll(data, self._clock())
        if self.owner is not None:
            owners = data["owners"]
            owners[self.owner["id"]] = {**self.owner, "heartbeat": self._clock()}
            # A queued waiter still needs its owner record after a restart.
            holding = {e["owner"] for e in data["in_flight"].values()
                       if isinstance(e, dict) and isinstance(e.get("owner"), str)}
            if "queue_waiters" in data:
                holding.update(row["owner"] for row in data["queue_waiters"].values())
            for oid in [o for o in owners if o not in holding and o != self.owner["id"]]:
                del owners[oid]
        try:
            # A non-finite number is never written: the file stays valid JSON
            # and the loader would refuse it anyway.
            text = json.dumps(data, sort_keys=True, indent=1, allow_nan=False)
        except ValueError:
            raise FlyLedgerError(f"Fly ledger {self.path.name}: refusing to write a "
                                 "non-finite number") from None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        directory = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def delivery_receipts(self) -> dict[str, dict]:
        """Durable issue/task → run bindings, kept when accounting settles.

        Retained across period rollovers: spending resets do not prove that a
        previous job pushed nothing. The receipt contains only the executor's
        observed result fields and never any credential.
        """
        if not self.path.exists():
            return {}
        with self._locked():
            return self._snapshot(self._clock()).deliveries

    def _write_delivery(self, key: str, write, *, entering_task_id: str = "") -> bool:
        """Apply *write(receipts)* to the delivery receipts under the ledger lock
        and read the result back. *write* returns False to change nothing."""
        with self._locked():
            snap = self._snapshot(self._clock())
            self._refuse_recovery_claim(snap, entering_task_id)
            data = snap.document()
            if "deliveries" not in data:
                data["deliveries"] = {}
            receipts = data["deliveries"]
            if not write(receipts):
                return False
            self._save(data)
            if self._snapshot(self._clock()).deliveries.get(key) != receipts.get(key):
                raise FlyLedgerError("delivery receipt did not read back")
            return True

    def reserve_delivery(self, key: str, entry: dict) -> bool:
        """Create the receipt for *key* if there is none (False if one exists,
        whatever its status). A read-back is required before the caller may send
        anything to Fly. Accounting and reaper writes preserve receipts through
        ``LedgerSnapshot.document``."""
        if not isinstance(entry.get("status"), str):
            raise FlyLedgerError("delivery receipt has no status")

        def write(receipts: dict) -> bool:
            import build_delivery

            def keys(name, row):
                aliases = row.get("associated_keys", [])
                if not isinstance(aliases, list) or not all(isinstance(a, str) and a for a in aliases):
                    raise FlyLedgerError("delivery receipt associations are malformed")
                return {build_delivery.canonical_key(k) for k in (name, *aliases)}

            requested = keys(key, entry)
            if any(requested & keys(stored, held) for stored, held in receipts.items()):
                return False
            receipts[key] = entry
            return True

        # An issue delivery has no task id; only task attempts can match a claim.
        entering_task_id = entry["task_id"] if "task_id" in entry else ""
        return self._write_delivery(key, write, entering_task_id=entering_task_id)

    def settle_delivery(self, key: str, token: str, entry: dict) -> bool:
        """Replace the receipt for *key* with *entry* only if the stored receipt
        is still the reservation *token* made (compare-and-set); otherwise leave
        it untouched and return False. *entry* carries the same token. Preserve
        an existing notification claim under the ledger lock so a late or
        repeated settlement cannot make the receipt notifiable again."""
        if not isinstance(entry.get("status"), str) or entry.get("token") != token:
            raise FlyLedgerError("delivery receipt does not carry its reservation token")

        def write(receipts: dict) -> bool:
            if key not in receipts or receipts[key].get("token") != token:
                return False
            current = receipts[key]
            # Keep the task id the reservation recorded: the in-flight check
            # finds a run by it after the task's repository changes.
            kept = {**entry, **({"associated_keys": current["associated_keys"]}
                               if "associated_keys" in current else {}),
                    **({"task_id": current["task_id"]}
                       if "task_id" in current and "task_id" not in entry else {})}
            receipts[key] = ({**kept, "notified_at": current["notified_at"]}
                             if "notified_at" in current else kept)
            return True

        return self._write_delivery(key, write)

    def replace_delivery(self, key: str, expected: dict, entry: dict) -> bool:
        """Replace the receipt for *key* with *entry* only if it still equals
        *expected* in full (compare-and-set on the whole receipt); otherwise
        leave it untouched and return False. Two callers that read the same
        receipt cannot both succeed, which a token-only compare allows."""
        if not isinstance(entry.get("status"), str):
            raise FlyLedgerError("delivery receipt has no status")

        def write(receipts: dict) -> bool:
            if receipts.get(key) != expected:
                return False
            receipts[key] = {**entry, **({"associated_keys": expected["associated_keys"]}
                                        if "associated_keys" in expected else {})}
            return True

        return self._write_delivery(key, write)

    def settle_orphaned_delivery(self, key: str, expected: dict, task_id: str,
                                 started_at: float, *, machine_status: dict | None = None,
                                 before) -> bool:
        """Settle a pre-start, runless launch under the ledger lock.

        The callback writes the audit intent before the replacement. A changed
        receipt, live or uncertain queue owner, machine read, or newly reserved
        run leaves the receipt untouched.
        """
        with self._locked():
            _, raw = self._read_document()
            if (not isinstance(raw, dict) or "queue_waiters" not in raw
                    or not isinstance(raw["queue_waiters"], dict)):
                log.warning("refusing orphaned delivery settlement: queue waiters unknown")
                return False
            data = self._load()
            if "deliveries" not in data:
                return False
            deliveries = data["deliveries"]
            if not isinstance(deliveries, dict):
                raise FlyLedgerError(f"Fly ledger {self.path.name}: delivery receipts are unreadable")
            held = deliveries.get(key)
            if (held != expected or held.get("status") != "launching"
                    or held.get("run_id") != ""
                    or held.get("commit") not in (None, "")
                    or held.get("task_id") != task_id
                    or not _finite_number(held.get("recorded_at"), 0, started_at)
                    or held["recorded_at"] >= started_at
                    or any(row.get("task_id") == task_id
                           for row in data["in_flight"].values())):
                return False
            waiters = [row for row in raw["queue_waiters"].values()
                       if row["task_id"] == task_id]
            if any(not owner_provably_dead(data["owners"].get(row["owner"]))
                   for row in waiters):
                log.warning("refusing orphaned delivery settlement: queue owner live or unknown")
                return False
            import fly_machine_status

            try:
                fly_machine_status._check_envelope(machine_status)
            except ValueError:
                log.warning("refusing orphaned delivery settlement: machine read invalid")
                return False
            if (not isinstance(machine_status, dict)
                    or machine_status.get("complete") is not True
                    or not isinstance(machine_status.get("machines"), list)
                    or not machine_status["machines"]
                    or machine_status.get("errors") not in (None, [])
                    or {row["provider"] for row in machine_status["machines"]}
                    != set(fly_machine_status.PROVIDERS)
                    or any(not isinstance(row, dict)
                           or row.get("machine_state") == "unknown"
                           or row.get("run_marker_present") is True
                           or row.get("job_config_present") is True
                           or (row.get("machine_state") != "absent"
                               and (row.get("run_marker_present") is not False
                                    or row.get("job_config_present") is not False))
                           or row.get("run_id") is not None
                           or row.get("job_run_id") is not None
                           for row in machine_status["machines"])):
                log.warning("refusing orphaned delivery settlement: machine state live or unknown")
                return False
            before()
            replacement = {**held, "status": "not_delivered", "commit": "",
                           "orphaned_at": started_at}
            data["deliveries"][key] = replacement
            self._save(data)
            if self._snapshot(self._clock()).deliveries.get(key) != replacement:
                raise FlyLedgerError("orphaned delivery did not read back")
            return True

    def supersede_delivery(self, stored: str, expected: dict, key: str, entry: dict, *,
                           before=None) -> bool:
        """Swap the receipt held under *stored* for the reservation *entry*
        under *key*, only if it still equals *expected* in full; otherwise
        leave it untouched and return False. Two dispatches that read the same
        receipt cannot both succeed. *entry*'s keys must not collide with any
        OTHER receipt (the same rule ``reserve_delivery`` applies). *before* is
        called under the lock once the compare matched and before anything is
        written; if it raises, nothing changes. An exception raised from the
        write may come after the file was replaced: the outcome is uncertain.

        Called only for a settled existing-PR correction that the new
        correction was declared against (``build_delivery``'s
        ``_supersede_settled_correction`` decides that); it is the one path
        that replaces a receipt without the operator's clear."""
        if not isinstance(entry.get("status"), str):
            raise FlyLedgerError("delivery receipt has no status")
        import build_delivery

        def keys(name, row):
            aliases = row.get("associated_keys", [])
            if not isinstance(aliases, list) or not all(isinstance(a, str) and a for a in aliases):
                raise FlyLedgerError("delivery receipt associations are malformed")
            return {build_delivery.canonical_key(k) for k in (name, *aliases)}

        with self._locked():
            snap = self._snapshot(self._clock())
            entering_task_id = entry["task_id"] if "task_id" in entry else ""
            self._refuse_recovery_claim(snap, entering_task_id)
            data = snap.document()
            receipts = data.get("deliveries")
            if not isinstance(receipts, dict) or receipts.get(stored) != expected:
                return False
            requested = keys(key, entry)
            if any(requested & keys(name, held) for name, held in receipts.items() if name != stored):
                return False
            if before is not None:
                before()
            receipts.pop(stored)
            receipts[key] = entry
            self._save(data)
            after = self._snapshot(self._clock()).deliveries
            if after.get(key) != entry or (stored != key and stored in after):
                raise FlyLedgerError("delivery receipt did not read back")
            return True

    def release_delivery(self, key: str, token: str,
                         statuses: tuple[str, ...] = ("launching",)) -> bool:
        """Remove the receipt for *key* only if it is still the reservation
        *token* made and its status is one of *statuses* (compare-and-remove);
        otherwise leave it untouched and return False. With the default, only
        a ``launching`` receipt goes: for a dispatch that provably launched
        nothing. Lens receipts (``lens_receipts``) pass their own statuses."""
        if isinstance(statuses, str):
            # A bare string would match by substring; refuse the misuse.
            raise FlyLedgerError("release_delivery statuses must be a tuple of strings")

        def write(receipts: dict) -> bool:
            held = receipts.get(key)
            if held is None or held.get("token") != token or held.get("status") not in statuses:
                return False
            receipts.pop(key)
            return True

        return self._write_delivery(key, write)

    def clear_delivery(self, key: str, expected: dict, *, before=None) -> bool:
        """Remove one delivery receipt, only if it still equals *expected*.

        The operator's reconcile step (``fly_delivery_receipt.py``): under the
        ledger's own lock and atomic write, nothing else is touched, and a
        receipt that changed since it was shown is left alone (False). *before*
        is called under the same lock once the receipt has been compared and
        matched, and before anything is written: if it raises, nothing is
        removed. A malformed ledger raises ``FlyLedgerError``. An exception
        raised from the write may come after the file was replaced, so a caller
        decides what happened by reading the ledger again. No code path calls
        this automatically.
        """
        with self._locked():
            data = self._load()
            if "deliveries" not in data:
                return False
            receipts = data["deliveries"]
            if receipts.get(key) != expected:
                return False
            if before is not None:
                before()
            receipts.pop(key)
            self._save(data)
            if key in self._snapshot(self._clock()).deliveries:
                raise FlyLedgerError("delivery receipt was not removed")
            return True

    def _roll(self, data: dict, now: float) -> None:
        """Start a new period only on a genuine rollover: a VALID marker
        EARLIER than the current period (or no ledger at all, ``None``). A
        marker later than the current period is refused (canonical markers
        order as text), never read as a new period."""
        month, day = _month_key(now), _day_key(now)
        for marker, current in ((data["month"], month), (data["day"], day)):
            if marker is not None and not marker <= current:
                raise FlyLedgerError(
                    f"Fly ledger {self.path.name}: its period marker is later than "
                    "the current period")
        if data["month"] is None or (_type_ok(data["month"], MONTH) and data["month"] != month):
            data["month"] = month
            data["spend_usd"] = 0.0
        if data["day"] is None or (_type_ok(data["day"], DAY) and data["day"] != day):
            data["day"] = day
            data["launches_today"] = 0

    def snapshot(self, now: float | None = None) -> dict:
        """A copy of the validated ledger (raises ``FlyLedgerError``)."""
        with self._locked():
            snap = self._snapshot(self._clock() if now is None else now)
            doc = snap.document()
            doc["queue_waiters"] = copy.deepcopy(snap.queue_waiters)
            return doc

    def queue_enter(self, run_id: str, provider: str, task_id: str,
                    owner: str, now: float, *, review: bool = False) -> None:
        """Record a waiter before it begins competing for a login machine."""
        with self._locked():
            snap = self._snapshot(self._clock())
            self._refuse_recovery_claim(snap, task_id)
            waiters = dict(snap.queue_waiters)
            waiters[run_id] = {"provider": provider, "task_id": task_id, "owner": owner,
                               "entered_at": now, "updated_at": now, "review": review}
            doc = snap.document()
            doc["queue_waiters"] = waiters
            self._save(doc)
            if self._snapshot(self._clock()).queue_waiters.get(run_id) != waiters[run_id]:
                raise FlyLedgerError("queue entry did not read back")

    @staticmethod
    def _refuse_recovery_claim(snap: LedgerSnapshot, task_id: str) -> None:
        if task_id and task_id in snap.recovery_claims:
            raise FlyLedgerError(f"task {task_id} has a recovery claim: "
                                 f"{snap.recovery_claims[task_id]['reason']}")

    def with_task_recovery_claim(self, task_id: str, reason: str, decision: Callable) -> Any:
        """Persist a claim before the task decision, holding the attempt lock throughout."""
        with self._locked():
            snap = self._snapshot(self._clock())
            claim = snap.recovery_claims.get(task_id)
            if claim is not None and claim["reason"] != reason:
                raise FlyLedgerError(f"task {task_id} has a different recovery claim")
            def ensure_claim() -> dict:
                nonlocal claim
                if claim is not None:
                    return claim
                doc = snap.document()
                claim = {"claimed_at": self._clock(), "reason": reason}
                doc["recovery_claims"] = {**snap.recovery_claims, task_id: claim}
                self._save(doc)
                if self._snapshot(self._clock()).recovery_claims.get(task_id) != claim:
                    raise FlyLedgerError("recovery claim did not read back")
                return claim
            def confirm() -> dict:
                nonlocal claim
                held = ensure_claim()
                if "confirmed_at" in held:
                    return held
                claim = {**held, "confirmed_at": self._clock()}
                doc = self._snapshot(self._clock()).document()
                doc["recovery_claims"][task_id] = claim
                self._save(doc)
                if self._snapshot(self._clock()).recovery_claims.get(task_id) != claim:
                    raise FlyLedgerError("confirmed recovery claim did not read back")
                return claim
            return decision(snap, ensure_claim, confirm)

    def remove_dead_waiters(self, *, expected: dict[str, dict],
                            claims: dict[str, dict]) -> list[str]:
        """Remove confirmed blocked waiters, rechecking evidence under the lock."""
        if not expected or not claims:
            raise FlyLedgerError("expected waiters and matching recovery claims required")
        with self._locked():
            snap = self._snapshot(self._clock())
            for run_id, row in expected.items():
                if (not isinstance(row, dict) or not isinstance(row.get("task_id"), str)
                        or not isinstance(claims.get(row["task_id"]), dict)
                        or "confirmed_at" not in claims[row["task_id"]]
                        or snap.queue_waiters.get(run_id) != row
                        or snap.recovery_claims.get(row["task_id"]) != claims.get(row["task_id"])
                        or not owner_provably_dead(snap.owners.get(row["owner"]))
                        or any(entry.get("task_id") == row["task_id"]
                               for entry in snap.entries.values())
                        or any(other["task_id"] == row["task_id"] and
                               (other.get("review") or not owner_provably_dead(
                                   snap.owners.get(other["owner"])))
                               for other in snap.queue_waiters.values())):
                    raise FlyLedgerError(f"dead waiter {run_id} evidence changed")
            doc = snap.document()
            for run_id in expected:
                del doc["queue_waiters"][run_id]
            self._save(doc)
            remaining = self._snapshot(self._clock()).queue_waiters
            if any(run_id in remaining for run_id in expected):
                raise FlyLedgerError("dead queue waiters did not read back as removed")
            return list(expected)

    def queue_touch(self, run_id: str, now: float) -> None:
        with self._locked():
            snap = self._snapshot(self._clock())
            if run_id in snap.queue_waiters:
                doc = snap.document()
                waiter = doc["queue_waiters"][run_id]
                waiter["updated_at"] = max(now, waiter["updated_at"])
                self._save(doc)
                if self._snapshot(self._clock()).queue_waiters.get(run_id) != waiter:
                    raise FlyLedgerError("queue update did not read back")

    def queue_leave(self, run_id: str) -> None:
        with self._locked():
            snap = self._snapshot(self._clock())
            if run_id in snap.queue_waiters:
                doc = snap.document()
                del doc["queue_waiters"][run_id]
                self._save(doc)
                if run_id in self._snapshot(self._clock()).queue_waiters:
                    raise FlyLedgerError("queue removal did not read back")

    def queue_snapshot(self, provider: str, now: float) -> tuple[list[dict], float | None]:
        """Active waiters and mean of the last five completed runs."""
        with self._locked():
            snap = self._snapshot(now)
        waiters = [dict(run_id=rid, **row) for rid, row in snap.queue_waiters.items()
                   if row["provider"] == provider and now - row["updated_at"] <= 1200
                   and (owner := snap.owners.get(row["owner"])) is not None
                   and not owner_provably_dead(owner)
                   and (heartbeat := _owner_heartbeat(owner)) is not None
                   and now - heartbeat <= REAP_GRACE_SECONDS]
        waiters.sort(key=lambda row: (row["entered_at"], row["run_id"]))
        durations = snap.run_durations[provider] if provider in snap.run_durations else []
        return waiters, sum(durations) / len(durations) if durations else None

    # ── decisions: each reads ONE snapshot taken under the lock ──────────

    def reserve(self, config: FlyConfig, *, run_id: str, owner: str, max_run_seconds: int,
                login: bool = False, machine_id: str = "",
                now: float | None = None, provider: str = "", task_id: str = "") -> None:  # fmt: skip
        """Refuse, or reserve one launch slot for *run_id*, owned by *owner*.

        Admission is atomic under the ledger lock and decided ONLY from one
        validated snapshot: against the budget it counts the month's
        completed spend, the login machines' storage, the reserved maximum
        cost of EVERY reservation still held (including unconfirmed and
        untracked machines), and the incoming job's own maximum-length cost.
        Refuses when that total would exceed the budget (until the next
        calendar month), when the day's launch count is at its cap (until
        the next UTC day), or when the concurrency limit is reached (until
        the earliest held deadline). An invalid or inconsistent ledger
        refuses every launch until it is repaired.
        """
        now = self._clock() if now is None else now
        config.require_valid_limits()  # also for a directly constructed config
        if not _finite_number(max_run_seconds, 1, MAX_JOB_TIMEOUT_SECONDS
                              + APIS_DEADLINE_GRACE_SECONDS):  # fmt: skip
            raise FlyConfigInvalid("the job's maximum run time is outside its bounds")
        with self._locked():
            try:
                snap = self._snapshot(now, config, admission=True)
            except FlyLedgerError as exc:
                # No retry time: this does not clear by waiting.
                raise FlyRefusal(
                    f"{exc}. The Fly ledger needs operator repair; no Fly launches "
                    "until it is fixed (spend and caps are unknown).", "",
                ) from None
            self._refuse_recovery_claim(snap, task_id)
            if run_id in snap.entries:
                raise FlyRefusal(f"Fly run {run_id} already holds a reservation", "")
            worst = max_run_seconds * config.rate_per_second_usd
            committed = snap.spend_usd + config.monthly_storage_usd() + snap.outstanding_usd()
            if not (worst > 0 and committed + worst <= config.budget_usd):
                raise FlyRefusal(
                    f"Fly monthly budget: ${committed:.4f} spent, stored or reserved "
                    f"in flight plus ${worst:.4f} for this run's maximum length would "
                    f"exceed APIS_FLY_MONTHLY_BUDGET_USD=${config.budget_usd:.2f}",
                    _render_wall(_next_month_start(now)),
                )
            if not snap.launches_today < config.max_per_day:
                raise FlyRefusal(
                    f"Fly daily machine cap reached (APIS_FLY_MAX_MACHINES_PER_DAY="
                    f"{config.max_per_day})",
                    _render_wall(_next_day_start(now)),
                )
            if not len(snap.entries) < config.max_concurrent:
                deadlines = [e["deadline"] for e in snap.entries.values()]
                earliest = min(deadlines) if deadlines else now + 60  # a retry hint only
                raise FlyRefusal(
                    f"Fly concurrency cap reached (APIS_FLY_MAX_CONCURRENT="
                    f"{config.max_concurrent})",
                    _render_wall(max(earliest, now + 60)),
                )
            doc = snap.document()
            doc["launches_today"] = snap.launches_today + 1
            doc["in_flight"][run_id] = _new_entry(
                {"run_id": run_id, "owner": owner, "machine_id": machine_id, "login": login,
                 "started_at": now, "deadline": now + max_run_seconds, "max_cost_usd": worst,
                 **({"provider": provider} if provider else {}),
                 **({"task_id": task_id} if task_id else {})})
            self._save(doc)

    def record_untracked(self, *, machine_id: str, run_id: str, owner: str, config: FlyConfig,
                         started_at: float, max_run_seconds: int) -> str:  # fmt: skip
        """Own a machine found running that no reservation accounts for. It is
        recorded unconfirmed with a full reserved cost, so it counts against
        concurrency and budget until its termination is confirmed. Bypasses
        the caps: it records a fact, it is not an admission."""
        key = run_id or f"untracked-{machine_id}"
        with self._locked():
            snap = self._snapshot(self._clock())
            if key not in snap.entries:
                doc = snap.document()
                doc["in_flight"][key] = _new_entry(
                    {"run_id": key, "owner": owner, "machine_id": machine_id, "login": False,
                     "started_at": started_at, "deadline": started_at + max_run_seconds,
                     "max_cost_usd": max_run_seconds * config.rate_per_second_usd,
                     "unconfirmed": True, "untracked": True})  # fmt: skip
                self._save(doc)
        return key

    def _update_entry(self, run_id: str, change: Callable[[dict], bool]) -> None:
        """Apply *change* to *run_id*'s reservation in a fresh snapshot and
        write it back if *change* says it changed something."""
        with self._locked():
            doc = self._snapshot(self._clock()).document()
            if run_id in doc["in_flight"] and change(doc["in_flight"][run_id]):
                _new_entry(doc["in_flight"][run_id])  # still a valid reservation
                self._save(doc)

    def set_lease(self, run_id: str, nonce: str, expires_at: float | None) -> None:
        """Keep the lease nonce WITH the reservation, so a later settlement or
        reaper from the same owner can release it. The ledger file is private
        to the operator (mode 0600)."""
        def change(entry: dict) -> bool:
            entry["lease_nonce"] = nonce
            entry["lease_expires"] = expires_at
            return True

        self._update_entry(run_id, change)

    def clear_lease(self, run_id: str) -> None:
        def change(entry: dict) -> bool:
            if "lease_nonce" not in entry:
                return False
            del entry["lease_nonce"]
            if "lease_expires" in entry:
                del entry["lease_expires"]
            return True

        self._update_entry(run_id, change)

    def set_claim_write(self, run_id: str, version: str, at: float) -> None:
        """Record, BEFORE it is sent, a login claim update that Fly may apply
        late: the machine *version* it is conditional on, and when."""
        def change(entry: dict) -> bool:
            entry["claim_write_version"] = version
            entry["claim_write_at"] = at
            return True

        self._update_entry(run_id, change)

    def clear_claim_write(self, run_id: str) -> None:
        """Forget the claim update: it landed, was refused, or can no longer
        be applied."""
        def change(entry: dict) -> bool:
            if "claim_write_version" not in entry:
                return False
            del entry["claim_write_version"]
            if "claim_write_at" in entry:
                del entry["claim_write_at"]
            return True

        self._update_entry(run_id, change)

    def set_machine(self, run_id: str, machine_id: str) -> None:
        def change(entry: dict) -> bool:
            entry["machine_id"] = machine_id
            return True

        self._update_entry(run_id, change)

    def mark_unconfirmed(self, run_id: str, *, reason: str) -> None:
        """Keep *run_id*'s slot and reservation, flagged for the reaper: its
        machine's termination could not be confirmed, so it is still owned."""
        def change(entry: dict) -> bool:
            entry["unconfirmed"] = True
            entry["unconfirmed_reason"] = reason[:200]
            return True

        self._update_entry(run_id, change)

    def entry(self, run_id: str) -> dict | None:
        """A validated copy of *run_id*'s reservation, or None if absent."""
        with self._locked():
            entries = self._snapshot(self._clock()).entries
            return copy.deepcopy(entries[run_id]) if run_id in entries else None

    def find_by_machine(self, machine_id: str) -> dict[str, dict]:
        with self._locked():
            entries = self._snapshot(self._clock()).entries
            return {rid: copy.deepcopy(e) for rid, e in entries.items()
                    if "machine_id" in e and e["machine_id"] == machine_id}  # fmt: skip

    def release(self, run_id: str) -> None:
        """Drop a reservation that provably never ran anything (no charge)."""
        with self._locked():
            snap = self._snapshot(self._clock())
            if run_id in snap.entries:
                doc = snap.document()
                del doc["in_flight"][run_id]
                self._save(doc)

    def settle(self, run_id: str, *, config: FlyConfig, now: float | None = None) -> float:
        """Release *run_id* and charge its incurred runtime, EXACTLY ONCE.

        The charge is the entry's elapsed time capped at its reserved window,
        read from the validated snapshot under the lock. An entry already
        settled is absent, so a second settlement charges nothing. Callers
        settle only after termination is confirmed. An invalid ledger, or a
        charge that is not a finite amount, raises ``FlyLedgerError`` and
        keeps the reservation. Returns the dollars charged.
        """
        now = self._clock() if now is None else now
        with self._locked():
            snap = self._snapshot(now)
            if run_id not in snap.entries:
                return 0.0
            cost = (_charged_seconds(snap.entries[run_id], now, config.longest_default_run_seconds())
                    * config.rate_per_second_usd)
            if not _finite_number(cost, 0, MAX_RECORD_NUMBER):
                # Keep the reservation (and its full reserved cost) rather
                # than charge an unreadable amount.
                raise FlyLedgerError(f"Fly charge for {run_id} is not a finite amount")
            doc = snap.document()
            del doc["in_flight"][run_id]
            doc["spend_usd"] = snap.spend_usd + cost
            provider = snap.entries[run_id].get("provider")
            if provider in LOGIN_PROVIDERS:
                duration = max(0.0, now - snap.entries[run_id]["started_at"])
                history = (snap.run_durations[provider]
                           if provider in snap.run_durations else [])
                doc["run_durations"] = {**snap.run_durations,
                                        provider: [*history, duration][-5:]}
            self._save(doc)
            return cost

    def count_local_fallback(self) -> int:
        with self._locked():
            try:
                snap = self._snapshot(self._clock())
            except FlyLedgerError:
                return -1
            doc = snap.document()
            doc["local_fallbacks"] = snap.local_fallbacks + 1
            self._save(doc)
            return doc["local_fallbacks"]

# ── Machines API client ─────────────────────────────────────────────────────


def _invalid(what: str) -> "FlyApiError":
    # Status 0: not an HTTP rejection. Never treated as proof of anything.
    return FlyApiError(0, f"invalid Machines API response: {what}")


class FlyMachinesClient:
    """Thin async client for ``/v1/apps/<app>/machines``. Never logs headers;
    error messages carry the HTTP status and Fly's own error text only.

    Responses are validated per endpoint. A malformed or unexpected body
    raises ``FlyApiError`` rather than reading as "nothing there": only an
    explicit 404 means a machine is absent, and only a well-formed list is a
    machine listing. Callers treat any error as "state unknown".
    """

    def __init__(self, config: FlyConfig, *, transport: httpx.AsyncBaseTransport | None = None):
        self.config = config
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=f"{self.config.api_base}/apps/{self.config.app}",
            headers={"Authorization": f"Bearer {self.config.api_token}"},
            timeout=httpx.Timeout(90.0),
            transport=self._transport,
        )

    async def _call(self, method: str, path: str, *, params=None, body=None,
                    parse: bool = True, nonce: str = "") -> Any:  # fmt: skip
        # The host-wide pause: every Machines API request passes here, so no
        # periodic step, reaper, launch, poll or clean-up reaches Fly.
        paused = self.config.pause_state()
        if paused.paused:
            raise FlyPausedError(paused)
        headers = {LEASE_NONCE_HEADER: nonce} if nonce else None
        async with self._client() as client:
            resp = await client.request(method, path, params=params, json=body, headers=headers)
        if not 200 <= resp.status_code < 300:
            try:
                message = str(resp.json().get("error") or resp.text)
            except (ValueError, AttributeError):
                message = resp.text
            raise FlyApiError(resp.status_code, message)
        if not parse:
            return None
        try:
            return resp.json()
        except ValueError:
            raise _invalid(f"{method} {path.split('?')[0]} returned malformed JSON") from None

    @staticmethod
    def _machine(data: Any, *, expect_id: str = "", require_state: bool = True) -> dict:
        """A machine object, or raise. Identity, state and the ownership
        metadata are all checked, because each one drives a decision."""
        if not isinstance(data, dict):
            raise _invalid("machine is not an object")
        mid = data.get("id")
        if not isinstance(mid, str) or not mid:
            raise _invalid("machine has no id")
        if expect_id and mid != expect_id:
            raise _invalid("machine id does not match the request")
        state = data.get("state")
        if (require_state or state is not None) and (not isinstance(state, str) or not state):
            raise _invalid("machine state is missing or not a string")
        config = data.get("config")
        if config is not None:
            if not isinstance(config, dict):
                raise _invalid("machine config is not an object")
            metadata = config.get("metadata")
            if metadata is not None:
                if not isinstance(metadata, dict):
                    raise _invalid("machine metadata is not an object")
                run_id = metadata.get("ateles_run_id")
                if run_id is not None and not isinstance(run_id, str):
                    raise _invalid("machine run id is not a string")
        return data

    async def create(self, body: dict) -> dict:
        return self._machine(await self._call("POST", "/machines", body=body),
                             require_state=False)  # fmt: skip

    async def get(self, machine_id: str) -> dict | None:
        """The machine, fully validated, or None ONLY for an explicit 404."""
        try:
            data = await self._call("GET", f"/machines/{machine_id}")
        except FlyApiError as exc:
            if exc.status == 404:
                return None
            raise
        machine = validate("machine", data)
        if machine["id"] != machine_id:
            raise FlyInvalid("machine", "id does not match the request")
        return machine

    async def update(self, machine_id: str, body: dict, *, nonce: str = "") -> dict:
        """Update a machine's config; the answer must be THAT machine."""
        data = await self._call("POST", f"/machines/{machine_id}", body=body, nonce=nonce)
        return self._machine(data, expect_id=machine_id, require_state=False)

    async def start(self, machine_id: str, *, nonce: str = "") -> None:
        await self._call("POST", f"/machines/{machine_id}/start", parse=False, nonce=nonce)

    async def stop(self, machine_id: str, *, nonce: str = "") -> None:
        try:
            await self._call("POST", f"/machines/{machine_id}/stop", parse=False, nonce=nonce)
        except FlyApiError as exc:
            if exc.status != 404:
                raise

    async def acquire_lease(self, machine_id: str, *, ttl: int,
                            description: str) -> tuple[str, float | None]:  # fmt: skip
        """Take the machine's lease. Returns ``(nonce, expires_at)``.

        Documented: a lease is "an exclusive lock on modifying a Machine",
        taken with a ``ttl``; later calls send the nonce header. NOT
        documented: the status of a conflict. Only a 2xx carrying a nonce is
        success; a 409 is ``FlyLeaseBusy``; anything else raises."""
        try:
            data = await self._call(
                "POST", f"/machines/{machine_id}/lease",
                body={"ttl": int(ttl), "description": description},
            )  # fmt: skip
        except FlyApiError as exc:
            if exc.status == 409:
                raise FlyLeaseBusy(409, "machine is leased by another holder") from None
            raise
        if not isinstance(data, dict) or "data" not in data:
            raise FlyInvalid("lease_grant", "no data object")
        grant = validate("lease_grant", data["data"])
        _LEASE_NONCES.add(grant["nonce"])
        return grant["nonce"], float(grant["expires_at"])

    async def release_lease(self, machine_id: str, nonce: str) -> None:
        await self._call("DELETE", f"/machines/{machine_id}/lease", parse=False, nonce=nonce)

    async def get_lease(self, machine_id: str) -> dict | None:
        """The current lease's public fields, or None ONLY for an explicit 404."""
        try:
            data = await self._call("GET", f"/machines/{machine_id}/lease")
        except FlyApiError as exc:
            if exc.status == 404:
                return None
            raise
        if not isinstance(data, dict) or "data" not in data:
            raise FlyInvalid("lease_view", "no data object")
        return validate("lease_view", data["data"])

    async def destroy(self, machine_id: str) -> None:
        try:
            await self._call("DELETE", f"/machines/{machine_id}", params={"force": "true"},
                             parse=False)  # fmt: skip
        except FlyApiError as exc:
            if exc.status != 404:
                raise

    async def list(self) -> list[dict]:
        data = await self._call("GET", "/machines")
        if not isinstance(data, list):
            raise _invalid("machine listing is not a list")
        machines = [validate("list_entry", m) for m in data]
        ids = [m["id"] for m in machines]
        if len(ids) != len(set(ids)):
            raise _invalid("machine listing repeats an id")
        return machines

    async def wait(self, machine_id: str, *, state: str, instance_id: str = "",
                   timeout_s: int = 60) -> str:  # fmt: skip
        """One wait call. Returns ``"reached"``, ``"gone"`` or ``"timeout"``.
        Callers never treat this as confirmation; they read the state back."""
        params: dict[str, Any] = {"state": state, "timeout": max(1, min(60, timeout_s))}
        if instance_id:
            params["instance_id"] = instance_id
        try:
            await self._call("GET", f"/machines/{machine_id}/wait", params=params, parse=False)
            return "reached"
        except FlyApiError as exc:
            if exc.status == 404:
                return "gone"
            if exc.status == 408:
                return "timeout"
            machine = await self.get(machine_id)
            if machine is None or machine.get("state") == "destroyed":
                return "gone"
            if machine.get("state") == state:
                return "reached"
            return "timeout"


# ── GitHub App installation token, minted and revoked per job ─────────────────


def _github_request(method: str, path: str, bearer: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        f"{GITHUB_API}{path}",
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {bearer}",
            "User-Agent": "ateles-fly-runner/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
            **({"Content-Type": "application/json"} if data else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{method} {path} -> {exc.reason}") from None
    return json.loads(raw or b"{}")


# The read-class job token: contents, pull requests, checks and statuses, read
# only. A job that only reads (reviews, carry-forward checks) gets nothing to
# write with, so a token minted from the swarm's reviewing App cannot approve,
# comment, push or open a pull request. GitHub adds ``metadata: read`` to every
# token. The token is requested with exactly this block and checked against it
# (``check_read_token_response``); a token that comes back broader is revoked.
READ_TOKEN_PERMISSIONS: dict[str, str] = {
    "contents": "read",
    "pull_requests": "read",
    "checks": "read",
    "statuses": "read",
}
READ_TOKEN_IMPLICIT_PERMISSIONS: dict[str, str] = {"metadata": "read"}


def mint_job_github_token(
    repository: str,
    prefix: str,
    *,
    clock: Callable[[], float] = time.time,
    revoke: Callable[[str], None] | None = None,
) -> str:
    """A FRESH read-only installation token for this one job, scoped to
    *repository*.

    Deliberately not ``github_app_token.installation_token``: that one is
    cached and shared by the whole process, and this token is revoked when
    the job ends. It is requested with ``READ_TOKEN_PERMISSIONS`` only (never
    the App's full grant) and the response is checked against that request; a
    token GitHub granted more broadly is revoked and refused. Raises
    ``FlyIneligible`` when the App is unconfigured, the mint fails or the grant
    does not match; never falls back to a PAT.
    """
    from lib import github_app_token as gat

    if not repository or "/" not in repository:
        raise FlyIneligible("no owner/name repository to scope the job's GitHub token to")
    if not gat.app_configured(prefix):
        raise FlyIneligible(
            f"GitHub App not configured ({prefix}_ID and a private key); a Fly job "
            "never falls back to a PAT"
        )
    try:
        jwt = gat.mint_app_jwt(prefix)
        installation = gat._resolve_installation_id(prefix, repository, lambda: jwt)
        payload = _github_request(
            "POST",
            f"/app/installations/{installation}/access_tokens",
            jwt,
            {"repositories": [repository.split("/", 1)[1]],
             "permissions": dict(READ_TOKEN_PERMISSIONS)},
        )  # fmt: skip
    except Exception as exc:  # noqa: BLE001 — the message carries no credential
        raise FlyIneligible(f"GitHub App token mint failed: {exc}") from None
    revoke = revoke or revoke_job_github_token
    try:
        token, _ = check_read_token_response(payload, repository, clock())
    except FlyIneligible:
        minted = payload.get("token") if isinstance(payload, dict) else None
        if isinstance(minted, str) and minted.strip():
            _revoke_refused_delivery_token(revoke, minted, None)
        raise
    return token


def revoke_job_github_token(token: str) -> None:
    """``DELETE /installation/token``, authenticated with the token itself."""
    _github_request("DELETE", "/installation/token", token)


# ── Delivery token: one repository, contents and pull requests only ─────────
#
# A Fly job that delivers a branch and a pull request gets its own token from
# the PR-opener App, requested with exactly these permissions for exactly one
# repository, and checked against what GitHub actually granted. It is never
# the read-class token above, never the swarm App's and never a PAT. GitHub
# fixes an installation token's life at one hour; Apis revokes it when the job
# ends, and a delivery whose run could outlive it stays on the Mac.

DELIVERY_TOKEN_PERMISSIONS: dict[str, str] = {"contents": "write", "pull_requests": "write"}
# GitHub adds read access to repository metadata to every installation token.
DELIVERY_TOKEN_IMPLICIT_PERMISSIONS: dict[str, str] = {"metadata": "read"}
# Time after the CLI for the runner's push and pull request steps.
DELIVERY_RESERVE_SECONDS = 300
# GitHub's fixed installation token life, and a margin for clock skew.
GITHUB_TOKEN_LIFETIME_SECONDS = 3600
TOKEN_EXPIRY_MARGIN_SECONDS = 60
_REPOSITORY_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}", re.ASCII)


@dataclass(frozen=True)
class DeliveryToken:
    token: str = field(repr=False)
    expires_at: float
    repository: str


def delivery_run_seconds(timeout: float) -> float:
    """How long a delivering job may run, start to hard deadline: the CLI's
    timeout, the delivery steps after it and the usual deadline grace."""
    return float(timeout) + DELIVERY_RESERVE_SECONDS + APIS_DEADLINE_GRACE_SECONDS


def delivery_fits_token_life(timeout: float, expires_at: float, now: float) -> bool:
    """True when the token outlives the job's hard deadline, with margin."""
    return expires_at - now >= delivery_run_seconds(timeout) + TOKEN_EXPIRY_MARGIN_SECONDS


def _delivery_repository(repository: str) -> str:
    if not isinstance(repository, str) or not _REPOSITORY_RE.fullmatch(repository):
        raise FlyIneligible("a delivery needs exactly one owner/name repository")
    if repository.split("/", 1)[1] in (".", ".."):
        raise FlyIneligible("a delivery needs exactly one owner/name repository")
    return repository


def _check_token_response(
    payload: Any,
    repository: str,
    now: float,
    *,
    requested: dict[str, str],
    implicit: dict[str, str],
    label: str,
) -> tuple[str, float]:
    """``(token, expires_at)`` when GitHub granted exactly *requested* (plus the
    *implicit* permissions GitHub adds) for exactly one repository;
    ``FlyIneligible`` naming the mismatch (never a value) otherwise."""
    if not isinstance(payload, dict):
        raise FlyIneligible(f"the {label} response is not an object")
    token = payload.get("token")
    if not isinstance(token, str) or not token.strip():
        raise FlyIneligible(f"the {label} response carries no token")
    granted = payload.get("permissions")
    if not isinstance(granted, dict):
        raise FlyIneligible(f"the {label} response does not list its permissions")
    expected = dict(requested)
    for name, level in implicit.items():
        if name in granted:
            expected[name] = level
    if granted != expected:
        extra = sorted(set(granted) - set(expected))
        wrong = sorted(n for n in expected if granted.get(n) != expected[n])
        raise FlyIneligible(
            f"the {label}'s permissions differ from the request"
            + (f"; not requested: {extra}" if extra else "")
            + (f"; missing or different: {wrong}" if wrong else ""))
    if payload.get("repository_selection") != "selected":
        raise FlyIneligible(f"the {label} is not limited to selected repositories")
    repos = payload.get("repositories")
    names = [r.get("full_name") for r in repos if isinstance(r, dict)] if isinstance(repos, list) else []
    if not isinstance(repos, list) or len(repos) != 1 or len(names) != 1 \
            or not isinstance(names[0], str) or names[0].lower() != repository.lower():  # fmt: skip
        raise FlyIneligible(f"the {label} does not cover exactly the one repository")
    raw = payload.get("expires_at")
    try:
        expires = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if expires.tzinfo is None:
            raise ValueError
        expires_at = expires.timestamp()
    except (TypeError, ValueError):
        raise FlyIneligible(f"the {label} has no readable expiry") from None
    if not math.isfinite(expires_at) or expires_at <= now:
        raise FlyIneligible(f"the {label} is already expired")
    if expires_at - now > GITHUB_TOKEN_LIFETIME_SECONDS + TOKEN_EXPIRY_MARGIN_SECONDS:
        raise FlyIneligible(f"the {label}'s expiry is later than an installation "
                            "token can live")  # fmt: skip
    return token, expires_at


def check_delivery_token_response(payload: Any, repository: str, now: float) -> tuple[str, float]:
    """``(token, expires_at)`` when GitHub granted exactly what a delivery asked
    for; ``FlyIneligible`` naming the mismatch (never a value) otherwise."""
    return _check_token_response(payload, repository, now,
                                 requested=DELIVERY_TOKEN_PERMISSIONS,
                                 implicit=DELIVERY_TOKEN_IMPLICIT_PERMISSIONS,
                                 label="delivery token")  # fmt: skip


def check_read_token_response(payload: Any, repository: str, now: float) -> tuple[str, float]:
    """The same check for a read-class job token: exactly ``READ_TOKEN_PERMISSIONS``
    (plus GitHub's implicit metadata read), one repository, a sane expiry."""
    return _check_token_response(payload, repository, now,
                                 requested=READ_TOKEN_PERMISSIONS,
                                 implicit=READ_TOKEN_IMPLICIT_PERMISSIONS,
                                 label="job token")  # fmt: skip


def _revoke_refused_delivery_token(revoke: Callable[[str], None], token: str,
                                   validated_expiry: float | None) -> None:
    """Revoke a token that was minted and then refused, and say what is known:
    revoked (GitHub accepted the revocation), or attempted and failed. A
    failed revocation states an expiry only when one was validated."""
    try:
        revoke(token)
    except Exception:  # noqa: BLE001 — the exception may carry request detail
        if validated_expiry is None:
            log.warning("[fly] revoking a refused delivery token was attempted and failed; "
                        "revoke it manually if it is still live; its expiry was not "
                        "confirmed")  # fmt: skip
        else:
            log.warning("[fly] revoking a refused delivery token was attempted and failed; "
                        "revoke it manually if it is still live; GitHub reported its expiry "
                        f"as {_render_wall(validated_expiry)}")  # fmt: skip
    else:
        log.info("[fly] a refused delivery token was revoked")


def mint_delivery_github_token(
    repository: str,
    *,
    timeout: float,
    clock: Callable[[], float] = time.time,
    revoke: Callable[[str], None] | None = None,
) -> DeliveryToken:
    """A fresh PR-opener App token for one delivering job, or ``FlyIneligible``.

    Refused before minting when the job could outlive any installation token;
    after minting, the response is checked (permissions, one repository,
    expiry) and a token that does not match is revoked before the refusal.
    Never the read-class App, never a cached token, never a PAT."""
    from lib import github_app_token as gat

    repository = _delivery_repository(repository)
    if not _finite_number(timeout, 1, MAX_JOB_TIMEOUT_SECONDS):
        raise FlyIneligible("the delivery timeout is not a valid number of seconds")
    if not delivery_fits_token_life(timeout, clock() + GITHUB_TOKEN_LIFETIME_SECONDS, clock()):
        raise FlyIneligible(
            f"a delivery with a {int(timeout)}s timeout could outlive its GitHub token "
            f"({GITHUB_TOKEN_LIFETIME_SECONDS}s); it stays on the Mac")
    prefix = gat.pr_opener_prefix()
    if not gat.app_configured(prefix):
        raise FlyIneligible(
            f"the PR-opener App is not configured ({prefix}_ID and a private key); a "
            "delivery never uses another App or a PAT")
    try:
        jwt = gat.mint_app_jwt(prefix)
        installation = gat._resolve_installation_id(prefix, repository, lambda: jwt)
        payload = _github_request(
            "POST", f"/app/installations/{installation}/access_tokens", jwt,
            {"repositories": [repository.split("/", 1)[1]],
             "permissions": dict(DELIVERY_TOKEN_PERMISSIONS)},
        )  # fmt: skip
    except Exception as exc:  # noqa: BLE001 — the message carries no credential
        raise FlyIneligible(f"the delivery token mint failed: {exc}") from None
    revoke = revoke or revoke_job_github_token
    # Set only once the expiry has been read and checked to be within an
    # installation token's life; only then may a log line state it.
    validated_expiry: float | None = None
    try:
        now = clock()
        token, expires_at = check_delivery_token_response(payload, repository, now)
        validated_expiry = expires_at
        if not delivery_fits_token_life(timeout, expires_at, now):
            raise FlyIneligible(
                f"the delivery token expires before a {int(timeout)}s job would end; "
                "it stays on the Mac")
    except FlyIneligible:
        minted = payload.get("token") if isinstance(payload, dict) else None
        if isinstance(minted, str) and minted.strip():
            _revoke_refused_delivery_token(revoke, minted, validated_expiry)
        raise
    return DeliveryToken(token=token, expires_at=expires_at, repository=repository)


# ── Neotoma result record (read on the Mac with Apis's own access) ───────────


class FlyResultUnreadable(Exception):
    """The result record could not be read or was malformed: the run's
    outcome is unknown, which is different from a record that is absent."""


async def read_result_record(run_id: str, *, transport: httpx.AsyncBaseTransport | None = None,
                             attempts: int = 3, delay: float = 2.0) -> dict | None:  # fmt: skip
    """The run's result record; None when a well-formed answer says there is
    none. Raises ``FlyResultUnreadable`` when every attempt failed or came
    back malformed. Either way the caller treats the outcome as unknown."""
    base = os.environ.get("NEOTOMA_BASE_URL", "").strip().rstrip("/")
    token = os.environ.get("NEOTOMA_BEARER_TOKEN", "")
    if not base or not token:
        log.warning("[fly] cannot read the result record: Neotoma access unset on Apis")
        return None
    body = {
        "entity_type": RESULT_ENTITY_TYPE,
        "limit": 5,
        "include_snapshots": True,
        "snapshot_filters": {"run_id": {"op": "eq", "value": run_id}},
    }
    well_formed_empty = False
    for attempt in range(attempts):
        try:
            async with httpx.AsyncClient(
                timeout=30.0, transport=transport,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            ) as client:  # fmt: skip
                resp = await client.post(f"{base}/entities/query", json=body)
            if resp.status_code != 200:
                raise ValueError(f"HTTP {resp.status_code}")
            data = resp.json()
            rows = data.get("entities") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                raise ValueError("result query answer is not an entity page")
            for row in rows:
                if not isinstance(row, dict):
                    raise ValueError("result query row is not an object")
                snap = row.get("snapshot")
                if isinstance(snap, dict) and isinstance(snap.get("snapshot"), dict):
                    snap = snap["snapshot"]
                if isinstance(snap, dict) and snap.get("run_id") == run_id:
                    return snap
            well_formed_empty = True
        except (httpx.HTTPError, ValueError) as exc:
            log.debug(f"[fly] result read attempt {attempt + 1} failed: {type(exc).__name__}")
        if attempt + 1 < attempts:
            await asyncio.sleep(delay)
    if well_formed_empty:
        return None
    raise FlyResultUnreadable(f"result record for run {run_id} could not be read")


DELIVERY_STATUSES = frozenset({"opened", "updated", "no_changes", "clone_failed",
                               "not_delivered", "push_failed", "pr_failed", "no_time"})


def delivery_result_from_record(record: dict) -> dict:
    """A delivering job's six result fields, type-checked. A record without a
    recognised ``delivery_status`` (for example, fields the record store does
    not hold yet) reads as ``unreported``: never as a delivery outcome."""
    status = record.get("delivery_status")
    out = {"delivery_status": status if isinstance(status, str) and status in DELIVERY_STATUSES else "unreported"}
    for name in ("delivery_reason", "delivery_branch", "delivery_commit", "pr_url"):
        value = record.get(name)
        out[name] = value if isinstance(value, str) else ""
    stop = {}
    if isinstance(record.get("probe_report"), str):
        try:
            parsed = json.loads(record["probe_report"])
            candidate = parsed.get("delivery_stop") if isinstance(parsed, dict) else None
            stop = candidate if isinstance(candidate, dict) else {}
        except (ValueError, TypeError):
            pass
    elapsed = record["stop_elapsed_ms"] if "stop_elapsed_ms" in record else stop.get("stop_elapsed_ms")
    out["stop_elapsed_ms"] = elapsed if type(elapsed) is int and 0 <= elapsed <= 86400000 else "unknown"
    state = record["cli_exit_state"] if "cli_exit_state" in record else stop.get("cli_exit_state")
    out["cli_exit_state"] = state if isinstance(state, str) and (state in {"timed_out", "killed", "exited_zero", "unknown"}
                              or re.fullmatch(r"exited_nonzero:(?:[1-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-5])", state)) else "unknown"
    count = record["stop_commit_count"] if "stop_commit_count" in record else stop.get("stop_commit_count")
    out["stop_commit_count"] = count if type(count) is int and 0 <= count <= 10000 else "unknown"
    tool = record["last_tool_class"] if "last_tool_class" in record else stop.get("last_tool_class")
    out["last_tool_class"] = tool if isinstance(tool, str) and tool in {"read", "edit", "shell", "network", "unknown"} else "unknown"
    number = record.get("pr_number")
    out["pr_number"] = number if isinstance(number, int) and not isinstance(number, bool) \
        and number > 0 else None  # fmt: skip
    return out


# ── Settling a delivery from GitHub when its record never arrived ───────────
#
# A delivering run can push its branch and open its pull request and still
# lose its result record (Neotoma overloaded at the moment it was written).
# What GitHub shows for the job's OWN branch can then prove a FIRST delivery:
# only a pull request opened by the PR-opener App is ever settled this way. A
# correction (the job targets an existing pull request) is never settled from
# GitHub: its branch can move for reasons other than this run (another push to
# the same pull request), and nothing GitHub shows proves that this run pushed
# the new head, so a correction with a lost record stays unknown. A missing
# record is never read as ``no_changes`` or as a failure, and anything
# unproven stays an unknown outcome.

GITHUB_SETTLED_REASON = "settled from GitHub: the run's result record was not received"
_SHA_RE = re.compile(r"[0-9a-f]{40}", re.ASCII)


def github_delivery_proof(job: "FlyJob", branch_commit: Any, pulls: Any,
                          opener_login: str) -> dict | None:  # fmt: skip
    """The delivery result GitHub proves for *job*, or None.

    *branch_commit* is the head commit of ``job.delivery["branch"]`` on the
    job's repository (None when the branch does not exist); *pulls* is every
    pull request whose head is that branch, in any state. Proven when exactly
    one pull request, open or merged, has that exact head branch in that
    repository, its head commit is the branch's, and its author is the
    PR-opener App (*opener_login*). Only a first delivery is ever proven: for
    a correction (``pr_number`` in the delivery plan) this is always None,
    because a moved branch does not prove that this run pushed it."""
    delivery = job.delivery
    if not isinstance(delivery, dict) or not isinstance(delivery.get("branch"), str):
        return None
    if "pr_number" in delivery:
        return None
    branch, repository = delivery["branch"], job.repository
    if not isinstance(branch_commit, str) or not _SHA_RE.fullmatch(branch_commit):
        return None
    if not isinstance(pulls, list):
        return None
    matching = []
    for pr in pulls:
        if not isinstance(pr, dict) or not isinstance(pr.get("head"), dict):
            return None
        head = pr["head"]
        head_repo = head.get("repo") if isinstance(head.get("repo"), dict) else {}
        if head.get("ref") == branch and head_repo.get("full_name") == repository:
            matching.append(pr)
    if len(matching) != 1:
        return None
    pr = matching[0]
    number = pr.get("number")
    if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
        return None
    if not (pr.get("state") == "open" or pr.get("merged_at")):
        return None
    base = pr.get("base") if isinstance(pr.get("base"), dict) else {}
    base_repo = base.get("repo") if isinstance(base.get("repo"), dict) else {}
    if base_repo.get("full_name") != repository:
        return None
    if pr["head"].get("sha") != branch_commit:
        return None
    user = pr.get("user") if isinstance(pr.get("user"), dict) else {}
    if not opener_login or user.get("login") != opener_login:
        return None
    return {
        "delivery_status": "opened",
        "delivery_reason": GITHUB_SETTLED_REASON,
        "delivery_branch": branch,
        "delivery_commit": branch_commit,
        "pr_number": number,
        "pr_url": f"https://github.com/{repository}/pull/{number}",
        "settled_from": "github",
    }


def read_github_delivery(job: "FlyJob") -> tuple[str | None, list]:
    """GitHub's answer for the job's own branch: its head commit (None when
    the branch is absent) and every pull request with that head. Read as the
    PR-opener App for exactly the job's repository. Raises on any failed read
    other than an absent branch."""
    import urllib.parse

    from lib import github_app_token as gat

    repository = _delivery_repository(job.repository)
    branch = job.delivery["branch"]
    token = gat.identity_token(gat.PR_OPENER_IDENTITY, repository)
    if not isinstance(token, str) or not token:
        raise RuntimeError("no PR-opener token for the delivery read")
    quoted = urllib.parse.quote(branch, safe="")
    try:
        ref = _github_request("GET", f"/repos/{repository}/branches/{quoted}", token)
    except RuntimeError as exc:
        if str(exc).endswith("HTTP 404"):
            return None, []
        raise
    commit = ref.get("commit") if isinstance(ref, dict) else None
    sha = commit.get("sha") if isinstance(commit, dict) else None
    owner = repository.split("/", 1)[0]
    head = urllib.parse.quote(f"{owner}:{branch}", safe="")
    pulls = _github_request(
        "GET", f"/repos/{repository}/pulls?state=all&per_page=100&head={head}", token)
    if not isinstance(pulls, list):
        raise RuntimeError("the pull request list is not a list")
    return sha, pulls


def pr_opener_login() -> str:
    from lib import github_app_token as gat

    return gat.identity_bot_login(gat.PR_OPENER_IDENTITY)


# ── Job assembly ─────────────────────────────────────────────────────────────


@dataclass
class FlyJob:
    run_id: str
    role: str
    provider: str
    repository: str
    argv: list[str]
    stdin: bytes
    timeout: int
    needs_github: bool
    # True when the dispatch carries the GitHub DELIVERY contract (commit, push,
    # open a pull request). Such a job is only ever launched with a delivery plan
    # and the PR-opener token; it never gets the read-class token below.
    github_delivery_contract: bool = False
    # name -> value. Never logged; only written into machine config files.
    secrets: dict[str, str] = field(repr=False, default_factory=dict)
    child_credential_names: list[str] = field(default_factory=list)
    neotoma_token_name: str = ""
    neotoma_jwk_name: str = ""
    neotoma_base_url: str = ""
    neotoma_tools_unavailable: bool = False
    # "proxy" when the CLI's Neotoma MCP server is the runner's loopback
    # signing proxy (run_job.py signs each request with the role's key).
    neotoma_mcp: str = ""
    neotoma_tool_allowlist: tuple[str, ...] | str | None = None
    probe_env_names: list[str] = field(default_factory=list)
    # Claude's system prompt, shipped as a job file instead of an argument.
    system_prompt: str = field(repr=False, default="")
    # Set by the executor: the machine the job ran on, and whether the
    # runner kept only the tail of an oversized stdout.
    machine_id: str = ""
    stdout_truncated: bool = False
    # "terminated" or "unconfirmed" once the executor tried to settle a
    # machine for this job; and whether the job's outcome is unknown (a
    # lost wait or a missing result record).
    remote_state: str = ""
    outcome_unknown: bool = False
    # Set the moment a create/start request is sent: from then on the job
    # may have run, so any failure surfaces as an unknown outcome.
    launch_requested: bool = False
    # A builder's delivery (branch, base_branch, author_name, author_email):
    # the job runner clones, runs the CLI in the checkout, then pushes and
    # opens the pull request with a delivery token minted at launch.
    delivery: dict | None = None
    # What the record said about the delivery (DELIVERY_RESULT_FIELDS), once read.
    delivery_result: dict | None = None
    task_id: str = ""
    # The task record and its ``entity_version`` from one read. The version is
    # the task's lifecycle generation: every committed write changes it, so a
    # task that left its state and came back while queued is still detected.
    queue_read: Callable[[], tuple[dict | None, str | None]] | None = field(
        default=None, repr=False)
    # Appends a line to the task's notes only if the task is still at the given
    # version; returns the version the write committed, or None if not saved.
    queue_note: Callable[[str, str | None], str | None] | None = field(
        default=None, repr=False)
    queue_expected: dict | None = field(default=None, repr=False)
    # The generation this run holds: the entry read's version, advanced only
    # by this run's own committed queue notes.
    queue_generation: str | None = field(default=None, repr=False)
    queue_last_note_at: float | None = None

    @property
    def login(self) -> bool:
        return self.provider in LOGIN_PROVIDERS


def login_machine_setting(provider: str) -> str:
    """The setting that names *provider*'s login machine."""
    return f"APIS_FLY_{provider.upper()}_MACHINE_ID"


def login_machines_setting(provider: str) -> str:
    return f"APIS_FLY_{provider.upper()}_MACHINE_IDS"


def login_machine_ids(value: str | tuple[str, ...]) -> tuple[str, ...]:
    return (value,) if isinstance(value, str) else tuple(value)


def configured_login_ids(config: FlyConfig) -> set[str]:
    return {mid for value in config.login_machines.values() for mid in login_machine_ids(value)}


def login_label(machine: dict) -> str | None:
    """The login label of a VALIDATED machine or list entry: None when its
    metadata does not carry the key, else the provider for a log line, or
    ``"unrecognized"`` for a value that is not a known provider name. Any
    labelled machine, recognized or not, is left alone (fail closed)."""
    metadata = machine["config"].get("metadata")
    if not isinstance(metadata, dict) or LOGIN_PROVIDER_LABEL not in metadata:
        return None
    value = metadata[LOGIN_PROVIDER_LABEL]
    return value if isinstance(value, str) and value in LOGIN_PROVIDERS else "unrecognized"


def runner_argv(provider: str, cmd: list[str], mcp_config_path: str | None, *,
                codex_neotoma_proxy: bool = False,
                codex_enabled_tools: tuple[str, ...] | None = None) -> list[str]:
    """The local argv rewritten for the runner image: the binary by name, and
    the Mac's temporary MCP config path (which may name the shared bearer)
    replaced by a placeholder ``run_job.py`` fills from the role's own token.

    ``codex_neotoma_proxy``: give a codex job the runner's loopback signing
    proxy as its Neotoma MCP server, through ``-c`` config overrides (Codex
    has no ``--mcp-config``). ``codex_enabled_tools`` is the role's grant
    (``None`` for the server's whole tool set)."""
    argv = [RUNNER_BINARIES[provider], *cmd[1:]]
    slot = mcp_config_slot(argv, mcp_config_path)
    if slot is not None:
        argv[slot] = MCP_CONFIG_PLACEHOLDER
    if codex_neotoma_proxy:
        if provider != "codex" or argv[1:2] != ["exec"]:
            raise FlyIneligible("the codex command is not the expected shape for Neotoma tools")
        argv = [*argv[:2], *codex_neotoma_proxy_overrides(codex_enabled_tools), *argv[2:]]
    return argv


def codex_neotoma_proxy_overrides(enabled_tools: tuple[str, ...] | None) -> list[str]:
    """The ``-c`` overrides declaring Codex's Neotoma MCP server on Fly. The
    URL is the placeholder, which ``run_job.py`` fills with the loopback
    signing proxy (``CODEX_PROXY_URL_KEY``), so no credential is ever in argv.
    The rest mirrors the Mac's isolated Codex config: the role's tool grant,
    prompt approval by default and only the known reads preapproved."""
    from skill_runner import _codex_read_approvals

    server = f"mcp_servers.{CODEX_NEOTOMA_SERVER}"
    out = ["-c", MCP_CONFIG_PLACEHOLDER, "-c", f"{server}.required=true"]
    if enabled_tools is not None:
        out += ["-c", f"{server}.enabled_tools={json.dumps(list(enabled_tools))}"]
    out += ["-c", f'{server}.default_tools_approval_mode="prompt"']
    for tool in _codex_read_approvals(enabled_tools):
        out += ["-c", f'{server}.tools.{tool}.approval_mode="approve"']
    return out


def mcp_config_slot(argv: list[str], mcp_config_path: str | None) -> int | None:
    """The index of the ``--mcp-config`` flag's value when that value is
    *mcp_config_path*, else ``None``. The path in any other position is no
    slot: ``run_job.py`` supplies the config only through that flag."""
    if not mcp_config_path:
        return None
    for i in range(1, len(argv) - 1):
        if argv[i] == "--mcp-config" and argv[i + 1] == mcp_config_path:
            return i + 1
    return None


# Providers whose CLI reaches Neotoma on Fly through the runner's loopback
# signing proxy when the role ships its AAuth key (no static bearer is ever
# minted for it). Claude takes it through ``--mcp-config``, Codex through
# ``-c mcp_servers...`` overrides. Cursor stays refused: it cannot deny a
# single MCP tool.
FLY_NEOTOMA_PROXY_PROVIDERS = frozenset({"claude", "codex"})
# Codex's Neotoma MCP server id (skill_runner.CODEX_NEOTOMA_SERVER_ID; a test
# asserts equality) and the override key run_job.py fills with the proxy URL.
CODEX_NEOTOMA_SERVER = "mcpsrv_neotoma"
CODEX_PROXY_URL_KEY = f"mcp_servers.{CODEX_NEOTOMA_SERVER}.url"

# Providers whose seated, read-only run may go to Fly with no Neotoma tools.
# Cursor stays on the Mac (it cannot deny a single MCP tool).
SEATED_FLY_PROVIDERS = ("claude", "codex")

# A job's command cannot exclude an MCP server declared in Cursor's login volume,
# so no job runs on Cursor on Fly while this is False. Set it to True, in a
# reviewed change, only once that volume is confirmed to declare no MCP server.
CURSOR_LOGIN_VOLUME_CONFIRMED_WITHOUT_MCP = False

# Tools a role may hold and still be given Neotoma tools on Fly: none of them
# reaches the network or runs a command.
CLOUD_NO_NETWORK_TOOLS = frozenset(
    {"Read", "Grep", "Glob", "LS", "Edit", "Write", "NotebookEdit", "TodoWrite"})
# One Neotoma tool rule, or that server's wildcard. The whole entry must be one
# rule, because the list is joined into a single `--allowed-tools` value.
_CLOUD_NEOTOMA_TOOL = re.compile(rf"mcp__{CODEX_NEOTOMA_SERVER}__(?:\*|[A-Za-z0-9_-]+)")


def cloud_neotoma_tools_allowed(provider: str, role_tools: Any) -> bool:
    """Least privilege for a Fly job: its child may be given Neotoma tools only
    when the role has neither web access nor a shell. Codex and Cursor always
    have a shell. A list that is missing, empty or malformed, and any entry not
    known here, is a no."""
    if provider != "claude" or not isinstance(role_tools, (list, tuple)) or not role_tools:
        return False
    return all(
        isinstance(tool, str)
        and (tool in CLOUD_NO_NETWORK_TOOLS or _CLOUD_NEOTOMA_TOOL.fullmatch(tool) is not None)
        for tool in role_tools)


# Operator ruling 2026-12-10: a Fly job may hold Neotoma read tools beside web
# search. The variable below is a comma-separated list of exact, lowercase role
# names (read at each build); only a named role can get the class. Unset,
# empty, or any malformed entry (a wildcard, "all", "1", a space, an empty
# item) means no role. A role with a shell never gets Neotoma tools, named or not.
CLOUD_WEB_NEOTOMA_READS_ENV = "APIS_FLY_CLOUD_WEB_NEOTOMA_READS"
_CLOUD_WEB_READS_ROLE = re.compile(r"[a-z][a-z0-9_-]*")
# Words that read as an on/off or catch-all setting, never a role name.
_CLOUD_WEB_READS_RESERVED = frozenset({"all", "any", "none", "true", "false", "yes", "no", "on", "off"})
CLOUD_WEB_TOOLS = frozenset({"WebSearch", "WebFetch"})
# The only built-ins such a role may hold beside the web tools.
CLOUD_WEB_READ_BUILTINS = frozenset({"Read", "Grep", "Glob", "LS"})
# The only Neotoma tools such a job is shipped, by bare name. An explicit list:
# no wildcard, no prefix. A Neotoma tool in the role's list that is not named
# here is dropped from what ships.
CLOUD_NEOTOMA_READ_TOOLS = frozenset({
    "retrieve_entities", "retrieve_entity_by_identifier", "retrieve_entity_snapshot",
    "retrieve_related_entities", "retrieve_graph_neighborhood", "retrieve_field_provenance",
    "list_entity_types", "describe_entity_type", "get_entity_type_counts",
    "list_observations", "list_relationships", "get_relationship_snapshot",
    "list_relationship_types", "list_timeline_events", "list_recent_changes",
    "get_session_identity"})
_CLOUD_NEOTOMA_PREFIX = f"mcp__{CODEX_NEOTOMA_SERVER}__"
_CLOUD_NEOTOMA_NAME = re.compile(r"[A-Za-z0-9_-]+")


def is_merops_role(value: object) -> bool:
    """Recognize alternate spellings so they cannot escape Merops's Fly gate."""
    return (isinstance(value, str)
            and unicodedata.normalize("NFKC", value).strip().casefold() == "merops")


def cloud_web_neotoma_reads_roles() -> frozenset[str]:
    """The roles the operator named for the web-with-reads class. Fails closed:
    one malformed entry makes the whole value name nobody."""
    raw = os.environ.get(CLOUD_WEB_NEOTOMA_READS_ENV)
    if raw is None or raw == "":
        return frozenset()
    names = raw.split(",")
    if any(_CLOUD_WEB_READS_ROLE.fullmatch(n) is None or n in _CLOUD_WEB_READS_RESERVED for n in names):
        return frozenset()
    return frozenset(names)


def cloud_web_neotoma_reads_enabled(role: str) -> bool:
    """True only when the operator named *role* for the web-with-reads class."""
    return isinstance(role, str) and role in cloud_web_neotoma_reads_roles()


def cloud_web_neotoma_shipped_tools(provider: str, role_tools: Any) -> tuple[str, ...]:
    """The tool rules a web-with-reads job ships (no repeats, role order), or
    ``()`` when the role does not qualify.

    Shipped: bare ``Read``/``Grep``/``Glob``/``LS``, bare ``WebSearch``/
    ``WebFetch``, and each of the role's Neotoma tools named in
    ``CLOUD_NEOTOMA_READ_TOOLS``. A Neotoma tool of the role that is not a
    named read is dropped, not shipped. At least one web tool and one read
    tool must remain. The whole list is refused for a shell in any form, a
    subagent or skill tool, a file-writing tool, a wildcard, a scoped rule, any
    other server's tool, an unknown entry, and a list that is missing, empty or
    malformed."""
    if provider != "claude" or not isinstance(role_tools, (list, tuple)) or not role_tools:
        return ()
    shipped: list[str] = []
    web = reads = False
    for tool in role_tools:
        if not isinstance(tool, str):
            return ()
        if tool in CLOUD_WEB_TOOLS:
            web = True
            shipped.append(tool)
        elif tool in CLOUD_WEB_READ_BUILTINS:
            shipped.append(tool)
        elif tool.startswith(_CLOUD_NEOTOMA_PREFIX):
            name = tool[len(_CLOUD_NEOTOMA_PREFIX):]
            if _CLOUD_NEOTOMA_NAME.fullmatch(name) is None:
                return ()
            if name in CLOUD_NEOTOMA_READ_TOOLS:
                reads = True
                shipped.append(tool)
        else:
            return ()
    return tuple(dict.fromkeys(shipped)) if web and reads else ()


def cloud_web_neotoma_read_names(provider: str, role_tools: Any) -> tuple[str, ...]:
    """The bare names of the Neotoma tools ``cloud_web_neotoma_shipped_tools``
    ships, or ``()`` when the role does not qualify."""
    return tuple(t[len(_CLOUD_NEOTOMA_PREFIX):]
                 for t in cloud_web_neotoma_shipped_tools(provider, role_tools)
                 if t.startswith(_CLOUD_NEOTOMA_PREFIX))


def with_strict_mcp_config(argv: list[str]) -> list[str]:
    """A Claude argv carrying ``--strict-mcp-config`` exactly once, so the CLI
    reads no MCP configuration but the one the job names."""
    return [*(a for a in argv if a != "--strict-mcp-config"), "--strict-mcp-config"]


# Built-in tools denied by name to a Fly child that holds Neotoma tools (shell,
# web, subagents and what can start them): a second layer behind `--tools`.
CLOUD_CONFINED_DENIED_TOOLS = (
    "Bash", "BashOutput", "KillShell", "Monitor", "PowerShell", "REPL",
    "WebFetch", "WebSearch", "Task", "Agent", "Workflow", "Skill")
# Paths outside such a child's task: system process files, the runner's volume and
# job directory, and the dot entries of its HOME. The CLI applies a Read rule to
# Grep, Glob, Edit, Write and `@` mentions as well.
CLOUD_CONFINED_DENIED_PATHS = (
    "Read(//proc/**)", "Read(//data/**)", "Read(//run/job/**)",
    "Read(~/.*)", "Read(~/.*/**)")
# The only options such a child's argv may arrive with, and how many values each
# takes. Anything else could hand a capability back, so it is not shipped.
_CONFINED_CLAUDE_OPTIONS = {
    "--print": 0, "--model": 1, "--append-system-prompt-file": 1, "--mcp-config": 1,
    "--strict-mcp-config": 0, "--allowed-tools": 1, "--disallowed-tools": 1}


def _confined_base(argv: list[str]) -> tuple[list[str], list[str]]:
    """The argv's permitted options (less its own ``--disallowed-tools`` and
    ``--strict-mcp-config``) and the denials it carried. Raises
    ``FlyConfigInvalid`` for any option not in ``_CONFINED_CLAUDE_OPTIONS``."""
    out = argv[:1]
    denied: list[str] = []
    i = 1
    while i < len(argv):
        option = argv[i]
        values = _CONFINED_CLAUDE_OPTIONS.get(option)
        if (values is None or i + values >= len(argv)
                or (option == "--mcp-config" and argv[i + 1] != MCP_CONFIG_PLACEHOLDER)):
            name = option if re.fullmatch(r"--[A-Za-z-]{1,60}", option) else "an argument"
            raise FlyConfigInvalid(
                f"a Fly job with Neotoma tools cannot be confined: {name} is not expected "
                "in its command; nothing was launched")
        if option == "--disallowed-tools":
            denied += argv[i + 1].split(",")
        elif option != "--strict-mcp-config":
            out += argv[i:i + 1 + values]
        i += 1 + values
    return out, denied


def confined_claude_argv(argv: list[str], role_tools: list[str]) -> list[str]:
    """The argv of a Claude Fly job whose child is given Neotoma tools, with
    every other capability removed. ``--allowed-tools`` only preapproves, so:

    ``--tools`` names exactly the role's built-in tools (empty if it has none),
    ``--disallowed-tools`` denies the shell, web and subagent tools as well, and
    reading ``CLOUD_CONFINED_DENIED_PATHS``,
    ``--setting-sources ""`` loads no user, project or local settings, so a
    checkout adds no permission, hook or plugin,
    ``--disable-slash-commands`` loads no skill, and ``--strict-mcp-config``
    reads no MCP server but the job's own.

    Raises ``FlyConfigInvalid`` (a refusal, never a local run) for an argv
    carrying any option not listed in ``_CONFINED_CLAUDE_OPTIONS``."""
    out, denied = _confined_base(argv)
    builtins = dict.fromkeys(t for t in role_tools if t in CLOUD_NO_NETWORK_TOOLS)
    return [
        *out, "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands",
        "--tools", ",".join(builtins),
        "--disallowed-tools", ",".join(dict.fromkeys(
            [*denied, *CLOUD_CONFINED_DENIED_TOOLS, *CLOUD_CONFINED_DENIED_PATHS]))]


def confined_analysis_argv(argv: list[str]) -> list[str]:
    """A task carrying quoted data gets no built-in or MCP tools."""
    out, denied = _confined_base(argv)
    out = [item for item in out if item != MCP_CONFIG_PLACEHOLDER]
    if "--mcp-config" in out:
        index = out.index("--mcp-config")
        del out[index:index + 1]
    return [*out, "--strict-mcp-config", "--setting-sources", "",
            "--disable-slash-commands", "--tools", "",
            "--disallowed-tools", ",".join(dict.fromkeys([
                *denied, *CLOUD_CONFINED_DENIED_TOOLS,
                "Edit", "Write", "NotebookEdit", "MultiEdit", "TodoWrite",
                *CLOUD_CONFINED_DENIED_PATHS,
            ]))]


# Denied by name to a web-with-reads child: the confined list less the web
# tools, plus the file-writing tools.
CLOUD_WEB_CONFINED_DENIED_TOOLS = (
    *(t for t in CLOUD_CONFINED_DENIED_TOOLS if t not in CLOUD_WEB_TOOLS),
    "Edit", "Write", "NotebookEdit", "MultiEdit")


def confined_web_claude_argv(argv: list[str], role_tools: list[str]) -> list[str]:
    """The argv of a Claude Fly job that ships web tools and Neotoma read tools
    (``cloud_web_neotoma_shipped_tools``), and nothing else.

    Built like ``confined_claude_argv``, except that ``--tools`` names the
    shipped file-read and web tools, shell, subagent and file-writing tools are
    denied by name, and ``--allowed-tools`` is replaced by exactly the shipped
    rules, so a wider preapproval in the command cannot survive. Raises
    ``FlyConfigInvalid`` as above, and when the role's list does not qualify."""
    shipped = cloud_web_neotoma_shipped_tools("claude", role_tools)
    if not shipped:
        raise FlyConfigInvalid(
            "a Fly job with web and Neotoma read tools cannot be built from this tool list; "
            "nothing was launched")
    out, denied = _confined_base(argv)
    out = [a for i, a in enumerate(out) if a != "--allowed-tools"
           and not (i > 0 and out[i - 1] == "--allowed-tools")]
    builtins = dict.fromkeys(
        t for t in shipped if t in CLOUD_WEB_READ_BUILTINS or t in CLOUD_WEB_TOOLS)
    return [
        *out, "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands",
        "--tools", ",".join(builtins),
        "--allowed-tools", ",".join(shipped),
        "--disallowed-tools", ",".join(dict.fromkeys(
            [*denied, *CLOUD_WEB_CONFINED_DENIED_TOOLS, *CLOUD_CONFINED_DENIED_PATHS]))]


def without_ambient_mcp_config(provider: str, argv: list[str]) -> list[str]:
    """A Codex or Cursor Fly job gets no Neotoma tools, so it also loads no MCP
    server from configuration outside its argv, as far as its argv can say so.

    Codex: ``--ignore-user-config`` skips the login volume's ``config.toml``,
    and with it the project trust a checkout's ``.codex/config.toml`` needs;
    the login itself is still read.

    Cursor: ``--approve-mcps`` is dropped. Its login volume's configuration is
    outside what argv controls; see
    ``CURSOR_LOGIN_VOLUME_CONFIRMED_WITHOUT_MCP``."""
    if provider == "codex":
        if "exec" not in argv:
            raise FlyConfigInvalid(
                "the codex command is not the expected shape; nothing was launched")
        if "--ignore-user-config" in argv:
            return argv
        i = argv.index("exec") + 1
        return [*argv[:i], "--ignore-user-config", *argv[i:]]
    if provider == "cursor":
        return [a for a in argv if a != "--approve-mcps"]
    return argv


def without_neotoma_mcp(provider: str, argv: list[str]) -> list[str]:
    """A shipped argv with no Neotoma MCP server at all: for a seated run, and
    for a job `cloud_neotoma_tools_allowed` says no to.

    The Mac's ``--mcp-config`` is removed, so ``run_job.prepare_child`` finds
    no placeholder and writes no config, and ``--strict-mcp-config`` keeps the
    CLI from reading any other. The runner's own Neotoma identity (for its
    result record) is never in the child's environment. Codex has no
    ``--mcp-config``: its home is the login volume, so only a ``-c`` or
    ``--config`` override naming an MCP server could grant one, and any such
    argv is refused. Raises ``FlyIneligible`` when it cannot hold."""
    out: list[str] = []
    skip = False
    for i, arg in enumerate(argv):
        if skip:
            skip = False
            continue
        if arg == "--mcp-config":
            if i + 1 >= len(argv) or argv[i + 1] != MCP_CONFIG_PLACEHOLDER:
                raise FlyIneligible(
                    "a run with no Neotoma tools carries an MCP config that is not the Mac's own")
            skip = True
            continue
        if arg == "--strict-mcp-config":
            continue  # added back once, below
        out.append(arg)
    # Only option values can grant a server (the system prompt text may say
    # anything), so look at what follows `-c` / `--config` and `--config=...`.
    for i, arg in enumerate(out):
        value = arg.split("=", 1)[1] if arg.startswith("--config=") else (
            out[i + 1] if arg in ("-c", "--config") and i + 1 < len(out) else "")
        if "mcp_servers" in value or "mcp-config" in arg or MCP_CONFIG_PLACEHOLDER in arg:
            raise FlyIneligible(
                "the argv of a run with no Neotoma tools names an MCP server; it gets none")
    return with_strict_mcp_config(out) if provider == "claude" else out


def _limit_job_rules(policy_prompt: str, stdin: bytes, argv: list[str],
                     system_prompt: str) -> tuple[bytes, list[str], str]:
    """The job's input, argv and system prompt with only the cloud rule set in them.

    ``FlyIneligible`` when the short list cannot be loaded or the full block
    cannot be proven absent; the job then never goes to Fly."""
    try:
        from lib.daemon_runtime import cloud_rule_set as rules
    except ImportError:
        raise FlyIneligible("cloud rule set: the module lib/daemon_runtime/cloud_rule_set.py is not available; "
                            "restore it from main") from None
    try:
        system_prompt, argv, stdin = rules.confine(
            policy_prompt, system_prompt=system_prompt, argv=argv, stdin=stdin)
        rules.check_no_foreign_rules(
            [system_prompt, *argv, stdin.decode("utf-8", errors="replace")],
            labels=["system prompt", *[f"argv[{i}]" for i in range(len(argv))], "input"])
    except rules.CloudRuleSetError as exc:
        raise FlyIneligible(
            f"cloud rule set: {exc} (docs/cloud_rule_set.md)") from None
    return stdin, argv, system_prompt


def externalize_system_prompt(provider: str, argv: list[str]) -> tuple[list[str], str]:
    """Claude's ``--append-system-prompt <text>`` rewritten to
    ``--append-system-prompt-file <placeholder>``, and the text, which is
    shipped as a job file: the prompt is often over 100 KB and must not be a
    single argument on Linux. Other providers are returned unchanged."""
    if provider != "claude" or "--append-system-prompt" not in argv:
        return argv, ""
    i = argv.index("--append-system-prompt")
    if i + 1 >= len(argv) or "--append-system-prompt" in argv[i + 1:]:
        raise FlyIneligible("the claude command's system prompt flag is malformed")
    text = argv[i + 1]
    return [*argv[:i], "--append-system-prompt-file", SYSTEM_PROMPT_PLACEHOLDER,
            *argv[i + 2:]], text  # fmt: skip


def role_jwk_path(role: str) -> Path | None:
    keys_dir = os.environ.get("ATELES_PRIVATE_KEYS_DIR", "").strip()
    if not keys_dir:
        return None
    path = Path(keys_dir) / f"{role}.jwk.json"
    return path if path.is_file() else None


# How long `role_admission` trusts Neotoma's answer for one role key. A
# refusal is re-checked sooner, so a newly activated grant is seen quickly.
ADMISSION_ADMITTED_TTL_SECONDS = 600.0
ADMISSION_REFUSED_TTL_SECONDS = 60.0
ADMISSION_TIMEOUT_SECONDS = 5.0
# The same short, safe label shape the runner's proxy repeats from Neotoma.
_SAFE_ADMISSION_REASON = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
# (role, key thumbprint, Neotoma base URL) -> (expires_at, admitted, reason)
_ADMISSION_CACHE: dict[tuple[str, str, str], tuple[float, bool, str]] = {}
_ADMISSION_LOCK = threading.Lock()


def _admission_http_client() -> httpx.Client:
    """The client `role_admission` uses when none is given (tests replace it)."""
    return httpx.Client(timeout=ADMISSION_TIMEOUT_SECONDS, follow_redirects=False)


def _httpsig():
    try:  # package import (daemon runtime) with script-import fallback
        from lib.daemon_runtime import aauth_httpsig
    except ImportError:  # pragma: no cover
        import aauth_httpsig  # type: ignore
    return aauth_httpsig


def role_admission(role: str, jwk: dict, base_url: str, *, client: httpx.Client | None = None,
                   clock: Callable[[], float] = time.time) -> tuple[bool, str]:  # fmt: skip
    """Whether Neotoma admits *role*'s AAuth key: an active ``agent_grant``
    pins it. Asked from the Mac with a signed ``GET /session``, so a job whose
    key would be refused on the runner never launches.

    Returns ``(admitted, reason)``. Cached per role, key and Neotoma instance
    (*base_url*): an admission for
    ``ADMISSION_ADMITTED_TTL_SECONDS``, a refusal for
    ``ADMISSION_REFUSED_TTL_SECONDS``. A network failure, a 5xx or a 429 is
    never cached. It blocks for up to ``ADMISSION_TIMEOUT_SECONDS``, so an
    async caller runs ``build_job`` in a thread. The
    reason is Neotoma's ``admission_reason`` when it is a short safe label,
    never header or key material."""
    httpsig = _httpsig()
    try:
        cache_key = (role, httpsig.jwk_thumbprint(httpsig.public_part_of(jwk)),
                     base_url.rstrip("/"))
    except (KeyError, httpsig.AAuthSigningError):
        return False, "the role key has no public thumbprint"
    now = clock()
    with _ADMISSION_LOCK:
        cached = _ADMISSION_CACHE.get(cache_key)
    if cached is not None and now < cached[0]:
        return cached[1], cached[2]
    url = f"{base_url.rstrip('/')}/session"
    try:
        signer = httpsig.HttpSigSigner(
            private_jwk=jwk, sub=str(jwk["sub"]),  # checked by `_validated_role_jwk`
            iss=str(jwk.get("iss") or httpsig.DEFAULT_AAUTH_ISSUER),
            kid=str(jwk.get("kid") or "").strip() or None,
        )  # fmt: skip
        headers = signer.sign_headers(method="GET", url=url, body=None, content_type=None)
    except Exception as exc:  # noqa: BLE001 -- never echo key material
        return False, f"the role key could not sign ({type(exc).__name__})"
    http = client if client is not None else _admission_http_client()
    try:
        resp = http.request("GET", url, headers={"accept": "application/json", **headers})
    except httpx.HTTPError:
        return False, "Neotoma unreachable"
    finally:
        if client is None:
            http.close()
    admitted, reason = False, f"Neotoma /session answered {resp.status_code}"
    if resp.status_code == 200:
        try:
            data = resp.json()
        except ValueError:
            data = None
        aauth = data.get("aauth") if isinstance(data, dict) else None
        raw = aauth.get("admission_reason") if isinstance(aauth, dict) else None
        if raw is None and isinstance(data, dict):
            raw = data.get("admission_reason")
        admitted = isinstance(aauth, dict) and aauth.get("admitted") is True
        if admitted:
            reason = ""
        elif raw is None:
            reason = "Neotoma /session returned no readable admission decision"
        else:
            reason = raw if isinstance(raw, str) and _SAFE_ADMISSION_REASON.fullmatch(raw) \
                else "unrecognized"
    if resp.status_code >= 500 or resp.status_code == 429:
        return False, reason  # a passing outage, like a network error: not cached
    ttl = ADMISSION_ADMITTED_TTL_SECONDS if admitted else ADMISSION_REFUSED_TTL_SECONDS
    with _ADMISSION_LOCK:
        _ADMISSION_CACHE[cache_key] = (now + ttl, admitted, reason)
    return admitted, reason


def _validated_role_jwk(role: str, jwk: Any) -> bool:
    """Check the role's P-256 private key before it can be sent to a runner."""
    if not isinstance(jwk, dict) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        return False
    if jwk.get("sub") != f"{role}@ateles-swarm":
        return False
    coordinates = []
    for name in ("x", "y", "d"):
        value = jwk.get(name)
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            return False
        try:
            raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_",
                                   validate=True)  # fmt: skip
        except ValueError:
            return False
        if not raw:
            return False
        coordinates.append(int.from_bytes(raw, "big"))
    try:
        from cryptography.hazmat.primitives.asymmetric import ec
    except ImportError:
        raise FlyIneligible("cannot verify the role key: the cryptography package is unavailable") from None
    try:
        public = ec.derive_private_key(coordinates[2], ec.SECP256R1()).public_key().public_numbers()
    except ValueError:
        return False
    return (public.x, public.y) == tuple(coordinates[:2])


def build_job(
    *,
    provider: str,
    role: str,
    cmd: list[str],
    stdin: bytes,
    timeout: int | None,
    repository: str,
    github_requested: bool,
    mcp_config_path: str | None,
    local_review: bool = False,
    inference_only: bool = False,
    command_wrapper: list[str] | None = None,
    cwd: str | None = None,
    owns_pending_gate: bool = False,
    codex_outer_sandboxed: bool = False,
    config: FlyConfig | None = None,
    delivery: dict | None = None,
    neotoma_tools_granted: bool = False,
    neotoma_tool_grant: dict | None = None,
    role_tools: list[str] | None = None,
    github_delivery_contract: bool = False,
    github_read_only: bool = False,
    default_timeout: int | None = None,
    policy_prompt: str = "",
    confined_analysis: bool = False,
) -> FlyJob:
    """Check eligibility and assemble the job, minus the GitHub token (which
    is minted at launch). Raises ``FlyIneligible`` with the reason.

    ``timeout`` is the caller's own timeout, or None when it gave none;
    ``default_timeout`` is the shared dispatch timeout a local run would use.
    The job's timeout is resolved here, once the config is validated, by
    ``resolve_dispatch_timeout`` and carried on ``FlyJob.timeout``.

    ``delivery``: a builder's delivery spec (``DELIVERY_SPEC_KEYS``). The job
    then carries no read-class token; a delivery token for the one repository
    is minted at launch instead, and never reaches the CLI.

    ``neotoma_tool_grant``: the role's ``allowed_mcp_servers`` grant. A codex
    job given Neotoma tools needs it to carry the role's tool allowlist; when
    it is absent the job is refused rather than given the whole tool set.

    ``role_tools``: the role's full tool allowlist, which decides whether the
    child gets Neotoma tools at all (``cloud_neotoma_tools_allowed``; absent
    means no). A job given none ships no MCP config, no signing proxy and no
    static role token; its AAuth key still travels for the runner's result
    record. Without a key it is refused (``FlyConfigInvalid``, never a local
    fallback)."""
    from skill_runner import neotoma_token_env_name

    if is_merops_role(role) and role != "merops":
        raise FlyConfigInvalid("merops role name must be exact; nothing was launched")
    config = config or FlyConfig.from_env()
    missing = config.missing()
    if missing:
        raise FlyIneligible("Fly runner not configured: " + ", ".join(missing) + " unset")
    # Configured but with an invalid limit: Fly is disabled, and this is a
    # refusal (no local fallback), not an ineligibility.
    config.require_valid_limits()
    # Merops is a dedicated Fly-only research role. Until the operator names it
    # for the confined web-with-reads class, refuse the run instead of letting
    # the ordinary tool-less path browse without its task context.
    if role == "merops" and not cloud_web_neotoma_reads_enabled(role):
        raise FlyConfigInvalid(
            "merops is off until APIS_FLY_CLOUD_WEB_NEOTOMA_READS names it; nothing was launched")
    timeout = resolve_dispatch_timeout(config, timeout, default_timeout)
    if not _finite_number(timeout, 1, MAX_JOB_TIMEOUT_SECONDS):
        raise FlyConfigInvalid(
            f"the dispatch timeout is outside 1 to {MAX_JOB_TIMEOUT_SECONDS} seconds")
    if provider not in RUNNER_BINARIES:
        raise FlyIneligible(f"provider {provider!r} has no Fly runner", provider_specific=True)
    if confined_analysis:
        if provider != "claude" or github_requested or delivery is not None or github_read_only:
            raise FlyIneligible("quoted-record analysis requires a tool-free Claude Fly job",
                                provider_specific=provider != "claude", never_local=True)
        # The task may list a broad role grant, but no role tool or MCP server
        # is shipped for this one job.
        role_tools = []
        neotoma_tools_granted = False
    for flag, why in (
        (local_review, "local_review runs stay on the Mac"),
        (inference_only, "inference_only runs stay on the Mac"),
        (bool(command_wrapper), "a command_wrapper (macOS sandbox) cannot run on Fly"),
        (codex_outer_sandboxed, "an outer-sandboxed Codex run cannot run on Fly"),
        (bool(cwd), "a dispatch with a working directory needs a local worktree"),
    ):
        if flag:
            raise FlyIneligible(why)
    # Every run that could otherwise go to Fly on Cursor. A seated run that may
    # write is the Mac's for any provider and is left to the check below.
    if (provider == "cursor" and not CURSOR_LOGIN_VOLUME_CONFIRMED_WITHOUT_MCP
            and (github_read_only or not owns_pending_gate)):
        raise FlyIneligible(
            "Cursor is off on Fly until its login volume is confirmed to declare no MCP "
            "server (CURSOR_LOGIN_VOLUME_CONFIRMED_WITHOUT_MCP)",
            provider_specific=True, never_local=True)
    if owns_pending_gate and not (github_read_only and provider in SEATED_FLY_PROVIDERS):
        # A seated run keeps its Neotoma `correct` denial on the Mac. On Fly
        # the only seated run allowed is a read-only one that gets no Neotoma
        # tools at all, so there is nothing to deny (see `without_neotoma_mcp`).
        raise FlyIneligible("seated and gate-owning runs stay on the Mac")
    if provider in LOGIN_PROVIDERS and provider not in config.login_machines:
        raise FlyIneligible(
            f"no {provider} login machine configured ({login_machine_setting(provider)})",
            provider_specific=True,
        )

    secrets: dict[str, str] = {}
    shared_bearer = os.environ.get("NEOTOMA_BEARER_TOKEN", "")
    token_name = neotoma_token_env_name(role)
    own_token = os.environ.get(token_name, "").strip()
    token_is_shared = bool(own_token and shared_bearer and own_token == shared_bearer.strip())
    if token_is_shared:
        own_token = ""  # The shared daemon bearer must never enter a Fly job.
    shared_token_without_key = (
        f"{token_name} equals the shared daemon bearer and no valid AAuth key exists for {role!r}"
    )
    jwk_path = role_jwk_path(role)
    jwk_text = ""
    if jwk_path is not None:
        try:
            jwk_text = jwk_path.read_text(encoding="utf-8").strip()
            jwk = json.loads(jwk_text)
        except (OSError, ValueError):
            if token_is_shared:
                raise FlyIneligible(shared_token_without_key) from None
            raise FlyIneligible(f"the AAuth key file for {role!r} is unreadable") from None
        if not isinstance(jwk, dict):
            if token_is_shared:
                raise FlyIneligible(shared_token_without_key)
            raise FlyIneligible(f"the AAuth key file for {role!r} is unreadable")
        if not _validated_role_jwk(role, jwk):
            if token_is_shared:
                raise FlyIneligible(shared_token_without_key)
            raise FlyIneligible(f"the AAuth key file for {role!r} is not that role's private key")
    if not own_token and not jwk_text:
        if token_is_shared:
            raise FlyIneligible(shared_token_without_key)
        raise FlyIneligible(
            f"role {role!r} has no Neotoma identity of its own ({token_name} or an AAuth "
            "key); the shared daemon bearer never leaves the Mac"
        )
    tools_allowed = cloud_neotoma_tools_allowed(provider, role_tools)
    # Web search with Neotoma reads (off unless the operator switched it on):
    # through the signing proxy only, where the role was granted Neotoma tools
    # and the command has a slot. Only the read subset ships.
    web_read_names: tuple[str, ...] = ()
    if (not tools_allowed and cloud_web_neotoma_reads_enabled(role) and jwk_text
            and neotoma_tools_granted and not owns_pending_gate
            and mcp_config_slot(cmd, mcp_config_path) is not None):
        web_read_names = cloud_web_neotoma_read_names(provider, role_tools)
    web_reads = bool(web_read_names)
    if role == "merops" and not web_reads:
        raise FlyConfigInvalid(
            "merops needs its confined web and Neotoma read tools; nothing was launched")
    tools_allowed = tools_allowed or web_reads
    give_neotoma_tools = tools_allowed and not owns_pending_gate
    # With no tools to give, the role's static token stays home. A seated run
    # of an allowed role keeps it only when there is no key to sign the
    # runner's own record with. A web-with-reads job never carries it.
    if not tools_allowed or web_reads or (owns_pending_gate and jwk_text):
        own_token = ""
    if jwk_text:
        secrets[AAUTH_JWK_JOB_NAME] = jwk_text
    if own_token:
        secrets[token_name] = own_token

    child_names: list[str] = []
    if provider == "claude" and provider in LOGIN_PROVIDERS:
        # The token is NOT read here and never shipped: it is on the login
        # machine's volume. The child is declared to receive it; run_job.py
        # supplies it from CLAUDE_TOKEN_FILE.
        child_names.append(CLAUDE_TOKEN_NAME)

    base_url = os.environ.get("NEOTOMA_BASE_URL", "").strip().rstrip("/")
    if not base_url.startswith("https://"):
        raise FlyIneligible("NEOTOMA_BASE_URL must be an https URL for a Fly run")
    # A role that is to be given its Neotoma tools goes to Fly only when they
    # can be given there: through the signing proxy with a key Neotoma admits,
    # or the legacy own token on Claude. A job that gets none (seated, or see
    # `cloud_neotoma_tools_allowed`) is never ineligible for lack of them.
    if neotoma_tools_granted and not owns_pending_gate:
        if give_neotoma_tools:
            # Both paths give the tools through the CLI's MCP config slot,
            # which `runner_argv` turns into the placeholder the runner fills.
            # A local config-write failure leaves no slot.
            if mcp_config_slot(cmd, mcp_config_path) is None:
                raise FlyIneligible(
                    f"role {role!r} is granted Neotoma tools but its MCP config could not "
                    "be provided (no --mcp-config slot)")
            if jwk_text and provider not in FLY_NEOTOMA_PROXY_PROVIDERS:
                raise FlyIneligible(
                    f"the Fly runner cannot yet give a {provider} job its Neotoma tools",
                    provider_specific=True)
            if not jwk_text and not own_token:
                raise FlyIneligible(
                    f"role {role!r} is granted Neotoma tools but has no AAuth key or own "
                    "Neotoma identity")
        # The key also signs the runner's own result record.
        if jwk_text:
            admitted, reason = role_admission(role, jwk, base_url)
            if not admitted:
                raise FlyIneligible(
                    f"role {role!r}'s AAuth key is not admitted by Neotoma ({reason})")

    probe = list(dict.fromkeys([
        "NEOTOMA_BEARER_TOKEN", "TELEGRAM_BOT_TOKEN", "APIS_GITHUB_WEBHOOK_SECRET",
        "ATELES_AGENT_PAT", "NEOTOMA_AGENT_PAT",
        # Every other role's PAT by name, plus the operator's canary name(s).
        *sorted(n for n in os.environ if n.endswith("_AGENT_PAT")),
        *sorted(n for n in os.environ if n.endswith("_NEOTOMA_TOKEN") and n != token_name),
        *([token_name] if not own_token else []),
        *config.extra_probe_env_names,
    ]))  # fmt: skip

    if github_delivery_contract and delivery is None:
        # Fail closed: a job told to commit, push or open a pull request, with no
        # delivery plan, would otherwise be handed a read-class token it cannot
        # use for that and must never be handed a stronger one.
        raise FlyIneligible(
            "a job that delivers to GitHub needs a delivery plan and the PR-opener "
            "token; it cannot run on Fly without one")
    # `give_neotoma_tools` is never true for codex under the current rule.
    codex_proxy = bool(provider == "codex" and jwk_text and neotoma_tools_granted
                       and give_neotoma_tools)
    codex_tools: tuple[str, ...] | None = None
    if codex_proxy:
        grant = neotoma_tool_grant if isinstance(neotoma_tool_grant, dict) else {}
        if CODEX_NEOTOMA_SERVER not in grant:
            raise FlyIneligible(
                f"role {role!r} is granted Neotoma tools but its codex tool grant was not "
                "provided")
        codex_tools = grant[CODEX_NEOTOMA_SERVER]
        if codex_tools is not None:
            codex_tools = tuple(codex_tools)
    argv = runner_argv(provider, cmd, mcp_config_path, codex_neotoma_proxy=codex_proxy,
                       codex_enabled_tools=codex_tools)  # fmt: skip
    # The system prompt leaves argv first, so its text is never read as a flag.
    argv, system_prompt = externalize_system_prompt(provider, argv)
    # A Fly job is shown the short reviewed rule list, never the full rule block.
    # The check below runs whether or not the caller named the block: a rule
    # outside the list anywhere in the job refuses it.
    stdin, argv, system_prompt = _limit_job_rules(policy_prompt, stdin, argv, system_prompt)
    # Neotoma tools and any other capability never travel together: the child
    # given them is Claude, confined; every other child gets none.
    if confined_analysis:
        argv = confined_analysis_argv(
            without_ambient_mcp_config(provider, without_neotoma_mcp(provider, argv)))
    elif web_reads:
        argv = confined_web_claude_argv(argv, role_tools)
    elif give_neotoma_tools:
        argv = confined_claude_argv(argv, role_tools)
    else:
        argv = without_ambient_mcp_config(provider, without_neotoma_mcp(provider, argv))
    if delivery is not None:
        delivery = _check_delivery(delivery, repository=repository, stdin=stdin,
                                   github_requested=github_requested, timeout=timeout)  # fmt: skip
        argv = with_workspace(provider, argv)
    largest = max((len(a.encode("utf-8")) for a in argv), default=0)
    if largest > MAX_ARGV_ELEMENT_BYTES:
        # Refused before any token, reservation or machine.
        raise _command_too_large(provider, largest)
    # The role's key wins over a legacy token: the CLI's MCP server is the
    # runner's signing proxy. Only when the argv still has an MCP config slot
    # (it was removed above from a job that gets no Neotoma tools).
    neotoma_mcp = ""
    if (jwk_text and neotoma_tools_granted and provider in FLY_NEOTOMA_PROXY_PROVIDERS
            and MCP_CONFIG_PLACEHOLDER in argv):
        neotoma_mcp = "proxy"
    if not tools_allowed and not jwk_text:
        # Judged last, so any other reason keeps its own handling. This one is
        # a refusal: the rule never turns a Fly run into a local one.
        raise FlyConfigInvalid(
            f"role {role!r} has no AAuth key: this job gets no Neotoma tools, so "
            f"{token_name} is not shipped and the runner would have no identity for its "
            "result record; nothing was launched")
    return FlyJob(
        run_id=f"fly-{uuid.uuid4().hex[:16]}",
        role=role,
        provider=provider,
        repository=repository,
        argv=argv,
        stdin=stdin,
        timeout=int(timeout),
        needs_github=github_requested,
        github_delivery_contract=github_delivery_contract,
        secrets=secrets,
        child_credential_names=child_names,
        neotoma_token_name=token_name if own_token else "",
        neotoma_jwk_name=AAUTH_JWK_JOB_NAME if jwk_text else "",
        neotoma_base_url=base_url,
        neotoma_tools_unavailable=not (
            neotoma_mcp or (own_token and MCP_CONFIG_PLACEHOLDER in argv)),
        neotoma_mcp=neotoma_mcp,
        neotoma_tool_allowlist=(codex_tools if codex_tools is not None else "tools_only"
                               ) if codex_proxy else (web_read_names if web_reads else None),
        probe_env_names=probe,
        system_prompt=system_prompt,
        delivery=delivery,
    )


def _check_delivery(delivery: Any, *, repository: str, stdin: bytes, github_requested: bool,
                    timeout: float) -> dict:  # fmt: skip
    """A delivery spec the job runner will accept, or ``FlyIneligible`` (the
    builder then runs locally, as today)."""
    keys = set(delivery) if isinstance(delivery, dict) else set()
    if keys not in (set(DELIVERY_SPEC_KEYS), set(DELIVERY_SPEC_KEYS) | {"pr_number", "head_sha"}):
        raise FlyIneligible("the delivery spec is malformed")
    if not all(isinstance(delivery[k], str) and delivery[k] for k in keys):
        raise FlyIneligible("the delivery spec has an empty field")
    _delivery_repository(repository)
    if "pr_number" in delivery and (not re.fullmatch(r"[1-9][0-9]*", delivery["pr_number"])
                                     or not re.fullmatch(r"[0-9a-f]{40}", delivery["head_sha"])):
        raise FlyIneligible("the existing PR number or exact head is malformed")
    if github_requested:
        raise FlyIneligible("a delivering job carries no read-class GitHub token")
    if not isinstance(stdin, bytes) or PR_FILE_PLACEHOLDER.encode() not in stdin:
        raise FlyIneligible("the delivery prompt is not the Fly variant")
    now = time.time()
    if not delivery_fits_token_life(timeout, now + GITHUB_TOKEN_LIFETIME_SECONDS, now):
        raise FlyIneligible(
            f"a delivery with a {int(timeout)}s timeout could outlive its GitHub token")
    return dict(delivery)


def with_workspace(provider: str, argv: list[str]) -> list[str]:
    """The CLI's workspace flag naming the job's checkout (filled in on the
    machine): Codex ``--cd`` before its prompt-from-stdin marker, plus
    ``--add-dir`` grants for the checkout's .git and the pull request text's
    directory so it can commit and write that text; Cursor ``--workspace``.
    Claude takes its working directory, which the runner sets."""
    if provider == "codex":
        if argv[-1:] != ["-"] or "--cd" in argv:
            raise FlyIneligible("the codex command is not the expected shape for a delivery")
        return [*argv[:-1], "--cd", WORKSPACE_PLACEHOLDER, "--add-dir", GIT_DIR_PLACEHOLDER,
                "--add-dir", PR_DIR_PLACEHOLDER, "-"]  # fmt: skip
    if provider == "cursor":
        if "--workspace" in argv:
            raise FlyIneligible("the cursor command already names a workspace")
        return [*argv, "--workspace", WORKSPACE_PLACEHOLDER]
    return argv


def _b64(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return base64.b64encode(data).decode("ascii")


def job_files(job: FlyJob, config: FlyConfig) -> list[dict]:
    """The machine-level files: ``/run/job/{job.json,argv.json,stdin,secrets/*}``."""
    spec = {
        "run_id": job.run_id,
        "role": job.role,
        "provider": job.provider,
        "repository": job.repository,
        "launch_contract": LAUNCH_CONTRACT,
        "timeout_seconds": job.timeout,
        "origin_cap_bytes": origin_cap_for_repository(job.repository),
        "credential_names": sorted(job.secrets),
        "child_credential_names": list(job.child_credential_names),
        "neotoma_token_name": job.neotoma_token_name,
        "neotoma_jwk_name": job.neotoma_jwk_name,
        "neotoma_base_url": job.neotoma_base_url,
        "probe_env_names": job.probe_env_names,
        **({"neotoma_mcp": job.neotoma_mcp} if job.neotoma_mcp else {}),
        **({"neotoma_tool_allowlist": job.neotoma_tool_allowlist}
           if job.neotoma_mcp == "proxy" and (
               job.provider == "codex" or isinstance(job.neotoma_tool_allowlist, tuple))
           else {}),
        **({"delivery": job.delivery} if job.delivery is not None else {}),
    }
    if job.provider == "claude" and job.login:
        spec["claude_token_file"] = CLAUDE_TOKEN_FILE
    if job.provider == "codex":
        spec["codex_home"] = "/data/codex"
    if job.provider == "cursor":
        spec["login_home_links"] = {
            rel: f"/data/cursor/{rel}" for rel in config.cursor_login_dirs
        }
    files = [
        {"guest_path": f"{JOB_DIR}/job.json", "raw_value": _b64(json.dumps(spec))},
        {"guest_path": f"{JOB_DIR}/argv.json", "raw_value": _b64(json.dumps(job.argv))},
        {"guest_path": f"{JOB_DIR}/stdin", "raw_value": _b64(job.stdin or b"")},
    ]
    if job.system_prompt:
        files.append({"guest_path": f"{JOB_DIR}/{SYSTEM_PROMPT_JOB_FILE}",
                      "raw_value": _b64(job.system_prompt.encode("utf-8"))})  # fmt: skip
    for name, value in sorted(job.secrets.items()):
        files.append({"guest_path": f"{JOB_DIR}/secrets/{name}", "raw_value": _b64(value)})
    return files


def machine_env(job: FlyJob, deadline: float) -> dict[str, str]:
    """PID 1's environment: non-secret settings only."""
    return {
        "ATELES_RUN_ID": job.run_id,
        "ATELES_RUN_ROLE": job.role,
        "ATELES_RUN_PROVIDER": job.provider,
        "ATELES_RUN_REPOSITORY": job.repository,
        "ATELES_RUN_DEADLINE": datetime.fromtimestamp(deadline, tz=timezone.utc).isoformat(),
    }


def per_job_machine_body(job: FlyJob, config: FlyConfig, deadline: float) -> dict:
    return {
        "region": config.region,
        "config": {
            "image": config.image,
            "auto_destroy": True,
            "restart": {"policy": "no"},
            "guest": {"cpu_kind": "shared", "cpus": 2, "memory_mb": 2048},
            "env": machine_env(job, deadline),
            "files": job_files(job, config),
            "metadata": {"ateles_run_id": job.run_id, "ateles_role": job.role},
        },
    }


# ── Executor ─────────────────────────────────────────────────────────────────

LOGIN_LOCK_POLL_SECONDS = 2.0
# A waiting lens review polls the lock file this often, so a machine freed
# while reviews wait sits idle for at most this long.
LOGIN_REVIEW_POLL_SECONDS = 0.25
# The most queue time a build is credited back for standing aside while the
# machine is free and a review waits. Bounded well below the queue wait (and
# inside the watchdog's slack), so a stuck review waiter cannot hold a build
# past it: once spent, the build competes for the machine as before.
LOGIN_REVIEW_YIELD_MAX_SECONDS = 60.0
DEPLOY_DRAIN_MAX_SECONDS = 90 * 60


@functools.cache
def _deploy_drain_maximum(value: str) -> float:
    try:
        maximum = float(value)
    except (ValueError, OverflowError):
        maximum = math.nan
    if not math.isfinite(maximum) or maximum <= 0:
        log.warning("[fly] invalid APIS_FLY_DEPLOY_DRAIN_MAX_SECONDS %r; using default", value)
        return DEPLOY_DRAIN_MAX_SECONDS
    return maximum


def _deploy_drain_active(ledger_path: Path, now: float) -> bool:
    """Refuse admission when an existing marker's state is unknown."""
    value = os.environ.get("APIS_FLY_DEPLOY_DRAIN_MAX_SECONDS")
    maximum = DEPLOY_DRAIN_MAX_SECONDS if value is None else _deploy_drain_maximum(value)
    try:
        return deploy_drain.read_drain(ledger_path, now, maximum=maximum) == "active"
    except deploy_drain.DrainStateUnknown:
        raise FlyRefusal("Fly deploy drain state unknown; nothing was run", "") from None

# The roles whose jobs are lens reviews: the review panel's registry (the list
# fly_lens_review.LENS_ROLES must equal), less the lenses the approval tooling
# never runs.
LENS_REVIEW_ROLES: frozenset[str] = frozenset(
    lens.agent for lens in review_panel.LENSES
    if lens.lens not in review_panel.APPROVAL_EXCLUDED_LENSES
)


def is_lens_review_role(role: str) -> bool:
    return role in LENS_REVIEW_ROLES


class _CrossProcessLoginLock:
    """The queue for one provider's login machine, across processes.

    Apis and the MCP server's in-process consumer both launch on the same
    login machine. An ``asyncio.Lock`` alone queues only one process's jobs,
    so the other process reached the ledger's busy check and failed its task.
    This holds the in-process lock AND an exclusive ``flock`` on every file
    ``login_lock_names`` names for the machine (across processes), taken in
    that order and released in reverse. The legacy machine (the first one
    configured) takes the provider-wide ``fly-login-<provider>.lock`` that
    processes from before several machines per provider lock, then its own
    ``fly-login-<provider>-<machine>.lock``; every other machine takes only
    its own file. So an older process and a newer one exclude each other on
    the legacy machine without a coordinated restart, and a process bound to
    one machine and one bound to a list naming it still exclude each other.

    A waiting lens review is served before any waiting build, in any process.
    While it waits, a review holds a SHARED ``flock`` on
    ``fly-login-<provider>.review-waiting.lock``; a build that sees that file
    held does not try for the machine when using the lock directly (and, when
    the review waits in this process, lets go of the in-process lock so the
    review can reach the lock file). Ledger-backed launches instead use live
    review rows for priority: a marker with no live row cannot stall builds.
    The kernel drops the marker when the waiter's descriptor closes.
    """

    def __init__(self, provider: str, lock_dir: Path, machine_id: str, *, legacy: bool = True):
        self.provider = provider
        self.lock_dir = Path(lock_dir)
        self.paths = tuple(self.lock_dir / name
                           for name in login_lock_names(provider, machine_id, legacy=legacy))
        self.path = self.paths[-1]  # the machine's own file
        self.review_path = self.lock_dir / f"fly-login-{provider}.review-waiting.lock"
        self._local = asyncio.Lock()
        self._fd: list[int] | None = None  # held descriptors, in acquisition order
        self._reviews_waiting = 0  # lens reviews in THIS process waiting

    def locked(self) -> bool:
        """True while a job in THIS process holds the lock."""
        return self._local.locked()

    def held_elsewhere(self) -> bool:
        """Whether the file is held while this lock has no local holder."""
        if self._fd is not None:
            return False
        fds = self._open_all()
        try:
            try:
                self._flock_all(fds)
                return False
            except BlockingIOError:
                return True
        finally:
            _close_all(fds)

    def _open(self, path: Path) -> int:
        self.lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        return os.open(path, os.O_RDWR | os.O_CREAT, 0o600)

    def _open_all(self) -> list[int]:
        """One descriptor per lock file, in order; none left open on error."""
        fds: list[int] = []
        try:
            for path in self.paths:
                fds.append(self._open(path))
        except BaseException:
            _close_all(fds)
            raise
        return fds

    @staticmethod
    def _flock_all(fds: list[int]) -> None:
        """Take every file exclusively without waiting, in order. Raises
        ``BlockingIOError`` when one is held; on that or any other error the
        ones already taken are released in reverse order first."""
        taken: list[int] = []
        try:
            for fd in fds:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                taken.append(fd)
        except BaseException:
            _unlock_all(taken)
            raise

    def review_waiting(self) -> bool:
        """True while a lens review in any process waits for this machine.

        The probe takes the marker exclusively for an instant, so another
        build's probe can collide with it; a review's shared hold lasts its
        whole wait. Only a second refusal, a moment later, reads as a review."""
        fd = self._open(self.review_path)
        try:
            for attempt in range(2):
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return False
                except BlockingIOError:
                    if attempt == 0:
                        time.sleep(0.002)
        finally:
            os.close(fd)  # also drops the probe's lock
        return True

    @staticmethod
    def _remaining(loop, deadline: float | None) -> float | None:
        if deadline is None:
            return None
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise asyncio.TimeoutError
        return remaining

    async def _acquire_local(self, loop, deadline: float | None) -> None:
        remaining = self._remaining(loop, deadline)
        if remaining is None:
            await self._local.acquire()
        else:
            await asyncio.wait_for(self._local.acquire(), timeout=remaining)

    async def _mark_review_waiting(self, loop, deadline: float | None) -> int:
        """The review-waiting marker's descriptor, held shared. A build's
        probe holds the file exclusively for an instant, so retry briefly."""
        fd = self._open(self.review_path)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    return fd
                except BlockingIOError:
                    pass
                remaining = self._remaining(loop, deadline)
                await asyncio.sleep(0.01 if remaining is None else min(0.01, remaining))
        except BaseException:
            os.close(fd)
            raise

    async def acquire(self, timeout: float | None = None, *, review: bool = False) -> bool:
        """Wait for both locks; raise ``asyncio.TimeoutError`` after *timeout*
        seconds overall, holding neither. *review* marks a lens review, which
        is served before waiting builds."""
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else loop.time() + max(0.0, timeout)
        marker: int | None = None
        if review:
            marker = await self._mark_review_waiting(loop, deadline)
            self._reviews_waiting += 1
        try:
            fd = await self._acquire_both(loop, deadline, review)
        finally:
            if marker is not None:
                self._reviews_waiting -= 1
                os.close(marker)  # releases the marker
        self._fd = fd
        return True

    async def try_acquire(self, *, review: bool = False,
                          respect_review_marker: bool = True) -> bool:
        """Take an idle machine immediately, leaving no lock on failure."""
        if self._local.locked() or (not review and respect_review_marker
                                    and self.review_waiting()):
            return False
        await self._local.acquire()
        fds: list[int] = []
        try:
            fds = self._open_all()
            self._flock_all(fds)
        except BlockingIOError:
            _close_all(fds)
            self._local.release()
            return False
        except BaseException:
            _close_all(fds)
            self._local.release()
            raise
        self._fd = fds
        return True

    async def _acquire_both(self, loop, deadline: float | None, review: bool) -> list[int]:
        await self._acquire_local(loop, deadline)
        holding_local = True
        try:
            fd = self._open_all()
            try:
                credited = 0.0
                while True:
                    if (not review and credited < LOGIN_REVIEW_YIELD_MAX_SECONDS
                            and self.review_waiting()):  # fmt: skip
                        # Stand aside. Is the machine free right now? Then this
                        # wait is the review's turn, not this build's queue time.
                        try:
                            self._flock_all(fd)
                            _unlock_all(fd)
                            free = True
                        except BlockingIOError:
                            free = False
                        if self._reviews_waiting:
                            # The review waits in this process, behind our
                            # in-process lock: let it through.
                            self._local.release()
                            holding_local = False
                        remaining = self._remaining(loop, deadline)
                        if free:
                            wait = min(LOGIN_LOCK_POLL_SECONDS,
                                       LOGIN_REVIEW_YIELD_MAX_SECONDS - credited)  # fmt: skip
                        else:  # ordinary queue time: charged as before
                            wait = LOGIN_LOCK_POLL_SECONDS if remaining is None else min(
                                LOGIN_LOCK_POLL_SECONDS, remaining)  # fmt: skip
                        started = loop.time()
                        await asyncio.sleep(wait)
                        if free:
                            credit = min(loop.time() - started,
                                         LOGIN_REVIEW_YIELD_MAX_SECONDS - credited)  # fmt: skip
                            credited += credit
                            if deadline is not None:
                                deadline += credit
                        if not holding_local:
                            await self._acquire_local(loop, deadline)
                            holding_local = True
                        continue
                    try:
                        self._flock_all(fd)
                        break
                    except BlockingIOError:
                        pass
                    wait = LOGIN_REVIEW_POLL_SECONDS if review else LOGIN_LOCK_POLL_SECONDS
                    remaining = self._remaining(loop, deadline)
                    if remaining is not None:
                        wait = min(wait, remaining)
                    await asyncio.sleep(wait)
            except BaseException:
                _close_all(fd)
                raise
        except BaseException:
            if holding_local:
                self._local.release()
            raise
        return fd

    @contextlib.contextmanager
    def held_if_idle(self):
        """Yield True while holding the lock file, or False when any run, in
        this process or another, holds this provider's login lock. Never
        waits, so it is safe to use under the admission lock."""
        if self.locked():
            yield False
            return
        fds = self._open_all()
        try:
            try:
                self._flock_all(fds)
                idle = True
            except BlockingIOError:
                idle = False
            yield idle
        finally:
            _close_all(fds)  # closing the descriptors releases the locks

    def release(self) -> None:
        fds, self._fd = self._fd, None
        try:
            if fds is not None:
                try:
                    _unlock_all(fds)
                finally:
                    _close_all(fds)
        finally:
            self._local.release()


def _unlock_all(fds: list[int]) -> None:
    """Release every lock in reverse acquisition order, each one attempted."""
    errors: list[BaseException] = []
    for fd in reversed(fds):
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except BaseException as exc:  # noqa: BLE001 — the rest are still released
            errors.append(exc)
    if errors:
        raise errors[0]


def _close_all(fds: list[int]) -> None:
    """Close every descriptor in reverse order (closing also drops its lock)."""
    errors: list[BaseException] = []
    for fd in reversed(fds):
        try:
            os.close(fd)
        except BaseException as exc:  # noqa: BLE001 — the rest are still closed
            errors.append(exc)
    if errors:
        raise errors[0]


_LOGIN_LOCKS: dict[tuple[str, str, Path, bool], _CrossProcessLoginLock] = {}
_LOGIN_QUEUES: dict[tuple[str, Path], asyncio.Lock] = {}
_LOGIN_WAITERS: dict[tuple[str, Path], list[tuple[object, bool]]] = {}


def legacy_login_lock_name(provider: str) -> str:
    """The provider-wide lock file every release before several machines per
    provider locks for its one login machine. Never rename it: an older
    process still running locks exactly this file."""
    return f"fly-login-{provider}.lock"


def legacy_login_machine(value: str | tuple[str, ...]) -> str:
    """The machine an older process knows about: the single ``MACHINE_ID``
    setting, or the first listed machine (the two settings cannot both be
    set, so a provider moving to a list puts its old machine first)."""
    return login_machine_ids(value)[0]


def login_lock_names(provider: str, machine_id: str, *, legacy: bool) -> tuple[str, ...]:
    """Every lock file for one login machine, in acquisition order. The ONE
    place a login lock name is derived, for every binding shape and every
    consumer.

    The legacy machine (*legacy*: it is ``legacy_login_machine`` of the
    binding) first takes ``legacy_login_lock_name``, the provider-wide file
    and ``flock`` primitive older processes use, then its own per-machine
    file; any other machine takes only its own file. So an older process and
    a newer one exclude each other on the legacy machine, and processes bound
    to one machine or to a list naming it exclude each other through the
    per-machine file. The other machines are known only to newer processes."""
    if not machine_id:
        raise ValueError(f"no login machine id for {provider}")
    own = f"fly-login-{provider}-{machine_id}.lock"
    return (legacy_login_lock_name(provider), own) if legacy else (own,)


def _login_lock(provider: str, lock_dir: Path, machine_id: str,
                *, legacy: bool) -> _CrossProcessLoginLock:  # fmt: skip
    """One lock per provider, machine, legacy role and ledger directory per process."""
    key = (provider, machine_id, Path(lock_dir), legacy)
    lock = _LOGIN_LOCKS.get(key)
    if lock is None:
        lock = _LOGIN_LOCKS[key] = _CrossProcessLoginLock(
            provider, Path(lock_dir), machine_id, legacy=legacy)
    return lock


def _config_login_lock(config: FlyConfig, provider: str, machine_id: str) -> _CrossProcessLoginLock:
    """The lock for *machine_id* as *config* binds it to *provider*."""
    legacy = machine_id == legacy_login_machine(config.login_machines[provider])
    return _login_lock(provider, config.ledger_path.parent, machine_id, legacy=legacy)


def _queue_head(rows: list[dict]) -> dict:
    # Only an explicit false marker sorts behind reviews. Missing or malformed
    # markers may be reviews, so they share the review FIFO group.
    return min(rows, key=lambda row: (
        row.get("review") is False, row["entered_at"], row["run_id"]
    ))


async def _first_free_login(provider: str, machine_ids: tuple[str, ...], lock_dir: Path,
                            timeout: float, *, review: bool, ledger: FlyLedger | None = None,
                            run_id: str = "", task_id: str = "", owner: str = "",
                            clock: Callable[[], float] = time.time,
                            wait_report: Callable[[str], Awaitable[None]] | None = None,
                            ) -> tuple[str, _CrossProcessLoginLock]:
    """Queue locally and take a free machine when the ledger gives us a turn."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    key = (provider, Path(lock_dir))
    if key not in _LOGIN_QUEUES:
        _LOGIN_QUEUES[key] = asyncio.Lock()
    queue = _LOGIN_QUEUES[key]
    locks = [_login_lock(provider, lock_dir, mid, legacy=mid == machine_ids[0])
             for mid in machine_ids]
    if len(locks) == 1 and ledger is None:
        await locks[0].acquire(timeout=timeout, review=review)
        return machine_ids[0], locks[0]
    ticket = object()
    if key not in _LOGIN_WAITERS:
        _LOGIN_WAITERS[key] = []
    waiters = _LOGIN_WAITERS[key]
    waiters.append((ticket, review))
    marker = None
    reported_unknown = False
    reported_drain = False
    try:
        if review:
            marker = await locks[0]._mark_review_waiting(loop, deadline)
            locks[0]._reviews_waiting += 1
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            async with asyncio.timeout(remaining):
                async with queue:
                    turn = next((token for token, priority in waiters if priority),
                                waiters[0][0])
                    if (ledger is not None or ticket is turn) and (
                            ledger is not None or review or not locks[0].review_waiting()):
                        # Direct callers without a ledger still race for the lock;
                        # only ledger-backed launches have a cross-process queue.
                        eligible = ledger is None
                        if ledger is not None:
                            unknown_reason: str | None = None
                            try:
                                rows, _ = await asyncio.to_thread(
                                    ledger.queue_snapshot, provider, clock())
                                mine = next((row for row in rows if row["run_id"] == run_id), None)
                                if mine is not None:
                                    eligible = mine is _queue_head(rows)
                                else:
                                    unknown_reason = "caller waiter row is absent"
                                    if review and task_id and owner:
                                        await asyncio.to_thread(
                                            ledger.queue_enter, run_id, provider,
                                            task_id, owner, clock(), review=True)
                                        # Recheck the live queue now. A short wait can
                                        # expire during the next poll even though the
                                        # re-entered review already has its turn.
                                        rows, _ = await asyncio.to_thread(
                                            ledger.queue_snapshot, provider, clock())
                                        mine = next((row for row in rows
                                                     if row["run_id"] == run_id), None)
                                        if mine is not None:
                                            unknown_reason = None
                                            eligible = mine is _queue_head(rows)
                            except Exception as exc:
                                unknown_reason = f"ledger read failed ({type(exc).__name__})"
                            if unknown_reason is not None and not reported_unknown:
                                message = f"login queue state unknown: {unknown_reason}; waiting to retry"
                                log.warning("[fly] run=%s: %s", run_id, message)
                                if wait_report is not None:
                                    await wait_report(message)
                                reported_unknown = True
                        if eligible:
                            ledger_path = getattr(ledger, "path", None)
                            if isinstance(ledger_path, Path) and _deploy_drain_active(
                                ledger_path, clock()
                            ):
                                if wait_report is not None and not reported_drain:
                                    await wait_report("waiting for a deploy to drain")
                                reported_drain = True
                            else:
                                reported_drain = False
                                for mid, lock in zip(machine_ids, locks):
                                    if not review and ledger is not None:
                                        # The ledger decides priority, but an unreadable
                                        # marker still makes admission unsafe.
                                        lock.review_waiting()
                                    if await lock.try_acquire(
                                            review=review,
                                            respect_review_marker=ledger is None):
                                        admitted = False
                                        try:
                                            if ledger is None:
                                                admitted = True
                                            else:
                                                # The queue can change after the first
                                                # read and before the machine lock is
                                                # taken. Recheck while holding it so a
                                                # newly waiting review gets its turn.
                                                try:
                                                    rows, _ = await asyncio.to_thread(
                                                        ledger.queue_snapshot,
                                                        provider, clock())
                                                    mine = next((row for row in rows
                                                                 if row["run_id"] == run_id), None)
                                                    if mine is None:
                                                        unknown_reason = "caller waiter row is absent"
                                                    else:
                                                        unknown_reason = None
                                                        admitted = mine is _queue_head(rows)
                                                except Exception as exc:
                                                    unknown_reason = (
                                                        f"ledger read failed ({type(exc).__name__})")
                                                if unknown_reason is not None and not reported_unknown:
                                                    message = ("login queue state unknown: "
                                                               f"{unknown_reason}; waiting to retry")
                                                    log.warning("[fly] run=%s: %s", run_id, message)
                                                    if wait_report is not None:
                                                        await wait_report(message)
                                                    reported_unknown = True
                                            if admitted:
                                                return mid, lock
                                        finally:
                                            if not admitted:
                                                lock.release()
            await asyncio.sleep(min(LOGIN_REVIEW_POLL_SECONDS if review else
                                    LOGIN_LOCK_POLL_SECONDS, max(0, deadline - loop.time())))
    finally:
        waiters.remove((ticket, review))
        if marker is not None:
            locks[0]._reviews_waiting -= 1
            os.close(marker)


TRUNCATION_MARKER = (
    "[fly runner: output truncated; only the last {cap} bytes of stdout were kept, "
    "the beginning of the output is missing (run {run_id})]"
)
# How long past its deadline a reservation must be before the reaper may
# treat it as abandoned (a live run settles its own well before that).
REAP_GRACE_SECONDS = 300
# A live executor refreshes its owner heartbeat this often while it runs.
HEARTBEAT_INTERVAL_SECONDS = 30


class FlyUncertainLaunch(Exception):
    """A create or start request was sent and its outcome is unknown: the
    job may have run. Never retried locally. ``job.remote_state`` says whether
    the machine was then confirmed terminated."""


def _definitely_not_executed(exc: BaseException) -> bool:
    """True only when a create/start request provably did not take effect:
    the connection was never made, or Fly rejected the request outright (a
    4xx other than a timeout or conflict). Everything else is uncertain."""
    if isinstance(exc, httpx.ConnectError):
        return True
    if isinstance(exc, FlyApiError):
        return 400 <= exc.status < 500 and exc.status not in (408, 409)
    return False


class _TokenOwner:
    """Owns every token minted for one job, across cancellation.

    The minting thread registers its token itself, so a cancelled dispatch
    cannot lose it. While the job is live, tokens are collected for ``run()``
    to revoke; once ``run()`` has closed the owner, a late token is revoked
    immediately in the thread that minted it.
    """

    def __init__(self, revoke: Callable[[str], None]):
        self._revoke = revoke
        self._lock = threading.Lock()
        self._tokens: list[str] = []
        self._closed = False

    def add(self, token: str) -> None:
        with self._lock:
            if not self._closed:
                self._tokens.append(token)
                return
        try:
            self._revoke(token)
        except Exception as exc:  # noqa: BLE001 — best-effort; the token expires anyway
            log.warning(f"[fly] late GitHub job token revocation failed: {type(exc).__name__}")

    def close(self) -> list[str]:
        with self._lock:
            self._closed = True
            out, self._tokens = self._tokens, []
            return out


@dataclass
class _LaunchState:
    reserved: bool = False
    requested: bool = False  # a create/start was sent; its effect is not disproven
    config_written: bool = False  # a login machine's stored config holds job files
    machine_id: str = ""
    lock: _CrossProcessLoginLock | None = None
    lease_nonce: str = field(default="", repr=False)  # a secret: never logged


class _ScrubRefused(Exception):
    """Fly refused a login machine's clean-up update (409/412): nothing was
    stored, and a later attempt from a fresh read may succeed."""

    def __init__(self, error: "FlyApiError"):
        super().__init__(str(error))
        self.error = error


class _AdmissionHold:
    """The admission lock pair (in-process ``asyncio.Lock`` plus the flock on
    ``<ledger>.admission.lock``), taken and let go explicitly so a holder can
    pause. ``release`` is a no-op when nothing is held."""

    def __init__(self, lock: asyncio.Lock, path: Path):
        self._lock = lock
        self._path = path
        self._fh: Any = None

    async def acquire(self) -> None:
        await self._lock.acquire()
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self._path, "a+")
            try:
                # Non-blocking attempts with a short sleep: a cancelled waiter
                # leaves no thread stuck inside flock().
                while True:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        await asyncio.sleep(0.05)
            except BaseException:
                fh.close()
                raise
        except BaseException:
            self._lock.release()
            raise
        self._fh = fh

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()
        finally:
            self._lock.release()


@dataclass
class FlyHandle:
    job: FlyJob
    machine_id: str
    instance_id: str
    started: float
    deadline: float


class FlyExecutor:
    """Runs one job on Fly. ``run()`` is the only entry point a dispatcher
    uses, and it owns the job's whole lifetime.

    Ownership model:

    * Every reservation is written, keyed by run id and owned by this
      process instance (``instance_id``), BEFORE any Fly call, under the
      admission lock that the reaper also holds. A live ``run()`` lists its
      run id in ``_active``; nothing else in this process touches it.
    * The reaper acts only on reservations no live run holds: one from a
      previous Apis process, one marked unconfirmed, or one past its deadline
      plus ``REAP_GRACE_SECONDS``. A machine running that no reservation
      accounts for is first recorded as an owned, unconfirmed reservation, so
      it counts against capacity until its termination is confirmed.
    * Every release goes through ``_settle()``: confirm termination by
      reading state back, then charge runtime once and release; otherwise
      keep the reservation, marked unconfirmed.
    * Every minted GitHub token is owned by a ``_TokenOwner`` and revoked,
      including one whose mint completes after the dispatch was cancelled.
    * A launch whose outcome is uncertain raises ``FlyUncertainLaunch`` and is
      never replayed locally; only a launch that provably did not run raises
      ``FlyLaunchError``.
    """

    def __init__(
        self,
        config: FlyConfig,
        *,
        client: FlyMachinesClient | None = None,
        ledger: FlyLedger | None = None,
        mint: Callable[[str, str], str] = mint_job_github_token,
        revoke: Callable[[str], None] = revoke_job_github_token,
        read_result: Callable[[str], Any] = read_result_record,
        clock: Callable[[], float] = time.time,
        mint_delivery: Callable[..., "DeliveryToken"] = mint_delivery_github_token,
        sleep: Callable[[float], Any] = asyncio.sleep,
        read_github: Callable[["FlyJob"], tuple] = read_github_delivery,
        opener_login: Callable[[], str] = pr_opener_login,
    ):
        self.config = config
        self._read_github = read_github
        self._opener_login = opener_login
        self._sleep = sleep  # the clean-up retry's backoff (a fake clock in tests)
        self._mint_delivery = mint_delivery
        self.client = client or FlyMachinesClient(config)
        self.ledger = ledger or FlyLedger(config.ledger_path)
        self._mint = mint
        self._revoke = revoke
        self._read_result = read_result
        self._clock = clock
        self._last_reap = 0.0
        self.instance_id = f"apis-{uuid.uuid4().hex[:16]}"
        if self.ledger.owner is None:
            self.ledger.owner = this_process_owner(self.instance_id)
            self.ledger._clock = clock
        else:
            self.instance_id = self.ledger.owner["id"]
        self._active: set[str] = set()
        # Machines THIS process launched, by run id: the machine id from the
        # validated create answer (or the configured login machine) and the
        # lease nonce this process holds. Recorded before any ledger write,
        # so stopping them never depends on the ledger being readable.
        self._launched: dict[str, dict] = {}
        self._admission_async: asyncio.Lock | None = None
        self._admission_loop: Any = None

    def _admission_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._admission_async is None or self._admission_loop is not loop:
            self._admission_async, self._admission_loop = asyncio.Lock(), loop
        return self._admission_async

    @contextlib.asynccontextmanager
    async def _admission(self):
        """Admission and reaping are serialised across coroutines in this
        process AND across processes sharing the ledger (an flock on a
        dedicated file, polled without blocking so the event loop never
        waits behind another process).

        Yields ``pause(seconds)``: let go of both locks, sleep, then take
        them again. Only a caller that still excludes other work on its
        machine by other means (a live run holding its login lock, lease and
        reservation) may pause; everything it read before must be read again
        afterwards. If the pause is cancelled the locks stay released."""
        hold = _AdmissionHold(
            self._admission_lock(),
            self.ledger.path.with_name(self.ledger.path.name + ".admission.lock"),
        )
        await hold.acquire()

        async def pause(seconds: float) -> None:
            hold.release()
            await self._sleep(seconds)
            await hold.acquire()

        try:
            yield pause
        finally:
            hold.release()

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
            try:
                await asyncio.to_thread(self.ledger.heartbeat)
            except Exception as exc:  # noqa: BLE001 — a missed beat is not fatal
                log.warning(f"[fly] heartbeat failed: {type(exc).__name__}")

    # ── The job lifetime ─────────────────────────────────────────────────────

    async def run(self, job: FlyJob) -> tuple[int, bytes, bytes]:
        """Launch, wait, collect and settle one job.

        Raises ``FlyIneligible`` / ``FlyRefusal`` / ``FlyLaunchError`` when no
        job ran (the caller may run it locally), ``FlyUncertainLaunch`` when
        it may have run (the caller must not replay it), and
        ``asyncio.TimeoutError`` at the Apis deadline. Otherwise returns
        ``(returncode, stdout, stderr)``; ``job.remote_state`` then says
        whether the machine was confirmed terminated.

        The pause boundary: any exception that escapes while the host-wide
        pause is in force, or that a pause caused (a ``FlyPausedError``
        anywhere in its chain), leaves as ``FlyPaused`` whenever nothing ran:
        nothing was requested, or the failure is itself a "nothing ran"
        refusal or launch failure. A pause that begins at any moment of the
        launch is therefore never a launch failure a caller may replay
        locally. An exception after a create/start was sent keeps its own
        shape (an unknown outcome is never replayed either). Whatever cannot
        be confirmed stays reserved, marked, by the settlement below.
        """
        try:
            return await self._run_unguarded(job)
        except FlyPaused:
            raise
        except FlyLoginReadDeadline:
            raise
        except Exception as exc:
            state = _pause_behind(exc, self.config, job.role)
            if state is None or isinstance(exc, FlyUncertainLaunch) or (
                job.launch_requested and not isinstance(exc, _NOTHING_RAN)
            ):
                raise
            log.warning(f"[fly] run={job.run_id}: refused "
                        f"({type(exc).__name__}): {state.message()}")  # fmt: skip
            raise _halt_refusal(state) from None

    def _refuse_if_halted(self, job: FlyJob) -> None:
        """Ask again whether this job's role may still launch. Called before
        every step toward a start, since a job can wait a long time between the
        up-front check and its start, and a queued job is not a running one."""
        state = self.config.launch_halt(job.role)
        if state.paused:
            log.warning(f"[fly] run={job.run_id}: refused before start: "
                        f"{state.message()}")  # fmt: skip
            raise _halt_refusal(state)

    async def _run_unguarded(self, job: FlyJob) -> tuple[int, bytes, bytes]:
        """``run`` without its pause boundary."""
        # Before any credential, ledger write or machine call.
        self._refuse_if_halted(job)
        self.config.require_valid_limits()
        tokens = _TokenOwner(self._revoke)
        launch = _LaunchState()
        self._active.add(job.run_id)
        beat = asyncio.ensure_future(self._heartbeat_loop())
        claim_refused: FlyClaimRefused | None = None
        try:
            try:
                handle = await self._launch(job, tokens, launch)
                return await self._collect(handle)
            except FlyClaimRefused as exc:
                claim_refused = exc
                raise
            finally:
                try:
                    if launch.reserved and launch.requested:
                        confirmed = await self._settle(job.run_id)
                        job.remote_state = "terminated" if confirmed else "unconfirmed"
                    elif launch.reserved:
                        released = await self._release_unstarted(job.run_id, launch)
                        self._launched.pop(job.run_id, None)  # provably never started
                        if claim_refused is not None:
                            claim_refused.left_nothing = released
                finally:
                    self._active.discard(job.run_id)
                    beat.cancel()
                    if launch.lock is not None and launch.lock.locked():
                        launch.lock.release()
        finally:
            for token in tokens.close():
                await self._revoke_shielded(token)
            job.secrets.clear()

    async def _mint_owned(self, job: FlyJob, tokens: _TokenOwner) -> str:
        def mint_and_register() -> str:
            token = self._mint(job.repository, self.config.github_app_prefix)
            tokens.add(token)  # registered by the minting thread itself
            return token

        return await asyncio.to_thread(mint_and_register)

    async def _mint_delivery_owned(self, job: FlyJob, tokens: _TokenOwner) -> str:
        def mint_and_register() -> str:
            minted = self._mint_delivery(job.repository, timeout=job.timeout,
                                         revoke=self._revoke)  # fmt: skip
            tokens.add(minted.token)  # revoked by run() on every exit path
            return minted.token

        return await asyncio.to_thread(mint_and_register)

    async def _revoke_shielded(self, token: str) -> None:
        """Revoke one token; a cancellation does not stop the revocation."""
        if not token:
            return
        fut = asyncio.ensure_future(asyncio.to_thread(self._revoke, token))
        try:
            await asyncio.shield(fut)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — best-effort; the token expires anyway
            log.warning(f"[fly] GitHub job token revocation failed: {type(exc).__name__}")

    async def _request(self, launch: _LaunchState, coro, job: "FlyJob | None" = None) -> Any:
        """Send a create/start. Its failure is a definite launch failure only
        when the request provably did not take effect; otherwise uncertain."""
        launch.requested = True
        if job is not None:
            job.launch_requested = True
        try:
            return await coro
        except FlyPausedError as exc:
            # The pause began after the up-front check: no request was sent.
            # A refusal, so the caller never replays it locally.
            launch.requested = False
            if job is not None:
                job.launch_requested = False
            raise FlyPaused(exc.state) from None
        except (FlyApiError, httpx.HTTPError) as exc:
            if _definitely_not_executed(exc):
                launch.requested = False
                raise FlyLaunchError(str(exc) or type(exc).__name__) from None
            raise FlyUncertainLaunch(str(exc) or type(exc).__name__) from None

    async def _queued_task_read(self, job: FlyJob) -> tuple[dict, str] | None:
        """The task's current record and lifecycle generation (its
        ``entity_version``); None only when the job has no task reader.

        A failed or malformed read, or one without a version, raises
        ``FlyRefusal``: whether the task moved on while queued is unknown, so
        nothing is run."""
        if job.queue_read is None:
            return None
        try:
            result = await asyncio.to_thread(job.queue_read)
        except Exception as exc:
            raise FlyRefusal(
                f"queued task read failed ({type(exc).__name__}); whether the task "
                "moved on is unknown; nothing was run", "") from None
        snapshot, version = result if isinstance(result, tuple) and len(result) == 2 else (
            None, None)
        if not isinstance(snapshot, dict):
            raise FlyRefusal("queued task read returned no task record; whether the task "
                             "moved on is unknown; nothing was run", "")
        if not isinstance(version, str) or not version:
            raise FlyRefusal("queued task read returned no task version; whether the task "
                             "moved on is unknown; nothing was run", "")
        return snapshot, version

    async def _queued_task_note(self, job: FlyJob, line: str,
                                version: str | None = None) -> None:
        """Append *line* to the task's notes, conditional on the task still
        being at the run's generation (or at *version* when given). A committed
        queue note advances the run's generation; anything else leaves it, so
        a write by anyone else still reads as a changed task before launch."""
        if job.queue_note is None:
            return
        dated = f"{_render_wall(self._clock())}: {line}"
        held = version if version is not None else job.queue_generation
        try:
            committed = await asyncio.to_thread(job.queue_note, dated, held)
        except Exception as exc:
            log.warning("[fly] run=%s: queued task note failed (%s)",
                        job.run_id, type(exc).__name__)
            return
        if not isinstance(committed, str) or not committed:
            log.warning("[fly] run=%s: queued task note was not saved", job.run_id)
            return
        if version is None and held is not None and job.queue_generation == held:
            job.queue_generation = committed

    async def _queue_status(self, job: FlyJob, lock: _CrossProcessLoginLock,
                            entered: float, limit: float) -> int:
        now = self._clock()
        waiters, average = await asyncio.to_thread(
            self.ledger.queue_snapshot, job.provider, now)
        ahead = sum(row["owner"] == self.instance_id for row in waiters
                    if row["run_id"] != job.run_id and
                    (row["entered_at"], row["run_id"]) < (entered, job.run_id))
        elsewhere = getattr(lock, "held_elsewhere", lambda: False)()
        position = ahead + 1
        estimate = (f"about {int(average * (ahead + int(elsewhere)))}s"
                    if average is not None else "unknown")
        outside = " plus other processes" if elsewhere else ""
        if job.queue_last_note_at is None or now - job.queue_last_note_at >= 600:
            job.queue_last_note_at = now
            drain = ("waiting for a deploy to drain; "
                     if _deploy_drain_active(self.ledger.path, now) else "")
            await self._queued_task_note(
                job, f"{drain}queued for {job.provider}: position {position} "
                f"({ahead} waiter(s) ahead in this process{outside}); "
                f"estimated wait {estimate}; wait limit ends {_render_wall(entered + limit)}")
        return position

    async def _queue_updates(self, job: FlyJob, lock: _CrossProcessLoginLock,
                             entered: float, limit: float, stop: asyncio.Event) -> None:
        while True:
            try:
                await asyncio.wait_for(stop.wait(), timeout=600)
                return
            except asyncio.TimeoutError:
                pass
            try:
                await asyncio.to_thread(self.ledger.queue_touch, job.run_id, self._clock())
                await self._queue_status(job, lock, entered, limit)
            except Exception as exc:
                log.warning("[fly] run=%s: queue update failed (%s)",
                            job.run_id, type(exc).__name__)

    async def _launch(self, job: FlyJob, tokens: _TokenOwner, launch: _LaunchState) -> FlyHandle:
        await self.maybe_reap()
        max_run = job.timeout + APIS_DEADLINE_GRACE_SECONDS
        entered = self._clock()
        queue_wait = self.config.queue_max_wait_seconds
        if job.delivery is not None:
            # The deadline the token's life was checked against (#1469).
            max_run = int(delivery_run_seconds(job.timeout))
            queue_wait = max(queue_wait, self.config.build_queue_max_wait_seconds)
        if job.login:
            machine_ids = login_machine_ids(self.config.login_machines[job.provider])
            # Queue status reads the first machine's lock; the acquire below
            # takes whichever configured machine is free first.
            lock = _config_login_lock(self.config, job.provider, machine_ids[0])
            entry_read = await self._queued_task_read(job)
            entry_snapshot = entry_read[0] if entry_read is not None else None
            job.queue_generation = entry_read[1] if entry_read is not None else None
            registered = False
            updater = None
            stop_updates = asyncio.Event()
            entry_position = 1
            head_waited = 0
            entry_holder = "unknown"
            try:
                review = is_lens_review_role(job.role)
                # Mark the attempt before writing: an entry can persist even
                # when its read-back reports failure.
                registered = True
                # Keep the write ordered with exit cleanup even if cancelled.
                self.ledger.queue_enter(job.run_id, job.provider, job.task_id,
                                        self.instance_id, entered, review=review)
                entry_position = await self._queue_status(job, lock, entered, queue_wait)
                entry_rows, _ = await asyncio.to_thread(
                    self.ledger.queue_snapshot, job.provider, self._clock())
                if entry_rows:
                    head = _queue_head(entry_rows)
                    head_waited = int(max(0, entered - head["entered_at"]))
                entry_ledger = await asyncio.to_thread(self.ledger.snapshot, self._clock())
                holder = next((row for row in entry_ledger["in_flight"].values()
                               if row.get("login") and row.get("machine_id") in machine_ids), None)
                if holder is not None:
                    entry_holder = holder.get("task_id") or holder["run_id"]
                updater = asyncio.create_task(
                    self._queue_updates(job, lock, entered, queue_wait, stop_updates))
                # The ledger orders live waiters across processes.
                # Queue time does not count against the dispatch timeout.
                login_id, lock = await _first_free_login(
                    job.provider, machine_ids, self.config.ledger_path.parent,
                    max(0.0, queue_wait - (self._clock() - entered)),
                    review=review, ledger=self.ledger, run_id=job.run_id,
                    task_id=job.task_id, owner=self.instance_id,
                    clock=self._clock,
                    wait_report=lambda line: self._queued_task_note(job, line))
                # The outer queue limit also covers ledger reads and lock handoff.
                if self._clock() - entered >= queue_wait:
                    lock.release()
                    raise asyncio.TimeoutError
                job.machine_id = login_id
            except asyncio.TimeoutError:
                drain_reason = ("waiting for a deploy to drain; "
                                if _deploy_drain_active(self.ledger.path, self._clock()) else "")
                raise FlyRefusal(
                    f"{job.provider} login machine busy for longer than "
                    f"{queue_wait}s (position {entry_position} at entry; "
                    f"head of queue waited {head_waited}s at entry; "
                    f"machine held by {entry_holder} at entry; "
                    f"waited {int(max(0, self._clock() - entered))}s); {drain_reason}"
                    "the provider login machine was busy; nothing was run",
                    _render_wall(self._clock() + 300),
                ) from None
            except FlyLedgerError as exc:
                # The same refusal ``reserve`` gives: an unreadable ledger
                # launches nothing and writes nothing to the machine.
                raise FlyRefusal(
                    f"{exc}. The Fly ledger needs operator repair; no Fly launches "
                    "until it is fixed (spend and caps are unknown).", "",
                ) from None
            finally:
                try:
                    if updater is not None:
                        stop_updates.set()
                        await updater
                finally:
                    if registered:
                        try:
                            # No cancellation point between the exit and
                            # removing its persisted waiter.
                            self.ledger.queue_leave(job.run_id)
                        except Exception as exc:
                            log.warning("[fly] run=%s: queue cleanup failed (%s)",
                                        job.run_id, type(exc).__name__)
            launch.lock = lock
            try:
                fresh_read = await self._queued_task_read(job)
            except FlyRefusal:
                lock.release()
                launch.lock = None
                raise
            if entry_read is not None:
                # A task reader was bound at entry, so the fresh read is present
                # (a missing or malformed one raised above).
                fresh, fresh_version = fresh_read
                reason = _queued_task_change(job, entry_snapshot, fresh, fresh_version)
                if reason is not None:
                    log.info("[fly] run=%s: queued run skipped: task is %s", job.run_id, reason)
                    lock.release()
                    launch.lock = None
                    await self._queued_task_note(
                        job, f"queued run skipped: task is {reason}", fresh_version)
                    raise FlyQueuedSkip(f"queued run skipped: task is {reason}", "")
        # After the queue wait, before any token is minted.
        self._refuse_if_halted(job)
        if job.delivery is not None:
            # A refused or mismatched mint raises FlyIneligible here, before
            # any reservation or machine: the builder runs locally instead.
            job.secrets[DELIVERY_TOKEN_NAME] = await self._mint_delivery_owned(job, tokens)
            _announce_child_credential(job.secrets[DELIVERY_TOKEN_NAME])
        elif job.github_delivery_contract:
            # Defence in depth behind build_job: a delivering job never takes the
            # read-class path, whatever built it.
            raise FlyIneligible("a job that delivers to GitHub is launched with a delivery "
                                "plan or not at all")
        elif job.needs_github:
            token = await self._mint_owned(job, tokens)
            _announce_child_credential(token)
            job.secrets["GITHUB_TOKEN"] = token
            job.secrets["GH_TOKEN"] = token
            for name in ("GITHUB_TOKEN", "GH_TOKEN"):
                if name not in job.child_credential_names:
                    job.child_credential_names.append(name)
        async with self._admission() as pause:
            drain_registered = False
            try:
                while _deploy_drain_active(self.ledger.path, self._clock()):
                    # The marker may arrive after the queue handed us the login
                    # lock. Keep our original queue position during this race.
                    if job.login and not drain_registered:
                        await asyncio.to_thread(
                            self.ledger.queue_enter, job.run_id, job.provider,
                            job.task_id, self.instance_id, entered,
                            review=is_lens_review_role(job.role))
                        drain_registered = True
                        await self._queued_task_note(job, "waiting for a deploy to drain")
                    if self._clock() - entered >= queue_wait:
                        raise FlyRefusal(
                            f"{job.provider} queue wait exceeded {queue_wait}s "
                            "while waiting for a deploy to drain; nothing was run",
                            _render_wall(self._clock() + 300))
                    await pause(min(LOGIN_LOCK_POLL_SECONDS,
                                    queue_wait - (self._clock() - entered)))
            finally:
                if drain_registered:
                    await asyncio.to_thread(self.ledger.queue_leave, job.run_id)
            self._refuse_if_halted(job)  # before the reservation
            # build_job refused a login provider with no machine configured.
            login_id = login_id if job.login else ""
            self.ledger.reserve(self.config, run_id=job.run_id, owner=self.instance_id,
                                max_run_seconds=max_run, login=job.login, machine_id=login_id,
                                now=self._clock(), provider=job.provider,
                                task_id=job.task_id)  # fmt: skip
            launch.reserved = True
            launch.machine_id = login_id
            started = self._clock()
            deadline = started + max_run
            try:
                if job.login:
                    await self._reconcile_login(login_id, job.run_id)
                    # Cheap pre-check: an incomplete or busy machine is refused
                    # before even a lease is asked for.
                    pre = await self._read_login_machine(login_id, job, deadline)
                    if pre is not None:
                        pre = await self._settle_login_machine(pre)
                    if pre is None:
                        raise FlyApiError(404, f"{job.provider} login machine not found")
                    await self._refuse_shared_login_volume(login_id, pre, job, deadline)
                    self._refuse_unless_free(pre, job)
                    self._refuse_if_halted(job)
                    nonce, expires = await self._acquire_lease(login_id, job, deadline)
                    launch.lease_nonce = nonce
                    self._launched[job.run_id] = {"machine_id": login_id, "login": True,
                                                  "nonce": nonce}  # fmt: skip
                    self.ledger.set_lease(job.run_id, nonce, expires)
                    if expires is not None:
                        # A run must never outlive its lease: its deadline is
                        # cut short of the lease's expiry, and at the deadline
                        # the machine is stopped and the run settled.
                        deadline = min(deadline, expires - LEASE_SAFETY_SECONDS)
                    # This run holds its login lock, lease and reservation, so
                    # a refused claim may wait with the admission lock let go.
                    await self._write_login_config(login_id, job, deadline, launch, nonce,
                                                   pause=pause)  # fmt: skip
                    # Never start past the deadline: run() then clears the
                    # written config and releases the lease and reservation.
                    await self._start_login_machine(login_id, job, deadline, launch, nonce,
                                                    pause=pause)  # fmt: skip
                    machine_id, instance_id = login_id, ""
                else:
                    self._refuse_if_halted(job)  # before the create
                    created = await self._request(
                        launch, self.client.create(per_job_machine_body(job, self.config, deadline)),
                        job,
                    )
                    machine_id = created["id"]
                    instance_id = str(created.get("instance_id") or "")
                    self._launched[job.run_id] = {"machine_id": machine_id, "login": False,
                                                  "nonce": ""}  # fmt: skip
                    self.ledger.set_machine(job.run_id, machine_id)
                    launch.machine_id = machine_id
            except (FlyApiError, httpx.HTTPError) as exc:
                # Before any create/start was sent: provably nothing ran. A
                # pause behind it (here, or in _reconcile_login's deferred
                # settle) becomes FlyPaused at run()'s boundary.
                raise FlyLaunchError(str(exc) or type(exc).__name__) from None
        job.machine_id = machine_id
        log.info(
            f"[fly] run={job.run_id} role={job.role} provider={job.provider} "
            f"machine={machine_id} launched"
        )
        return FlyHandle(job, machine_id, instance_id, started, deadline)

    def _refuse_login_read_deadline(self, machine_id: str, job: FlyJob) -> None:
        raise FlyLoginReadDeadline(
            f"{job.provider} run deadline expired while checking machine {machine_id}; "
            f"nothing was launched; {self._refile_action(job, machine_id)}",
            _render_wall(self._clock() + 300),
        )

    def _check_login_read_deadline(self, machine_id: str, job: FlyJob,
                                   deadline: float) -> None:  # fmt: skip
        if self._clock() >= deadline:
            self._refuse_login_read_deadline(machine_id, job)

    async def _read_login_machine(self, machine_id: str, job: FlyJob,
                                  deadline: float) -> dict | None:  # fmt: skip
        """The login machine for admission. An incomplete answer is never
        availability: it is a retry-later refusal, with nothing written."""
        try:
            for attempt in range(3):
                self._check_login_read_deadline(machine_id, job, deadline)
                remaining = deadline - self._clock()
                try:
                    record = await asyncio.wait_for(self.client.get(machine_id), remaining)
                except FlyPausedError as exc:
                    raise FlyPaused(
                        exc.state,
                        context=f"; configured login machine {machine_id} read paused; "
                                "nothing was launched",
                    ) from None
                except FlyInvalid:
                    raise FlyRefusal(
                        f"configured login machine {machine_id} returned an incomplete "
                        "answer (FlyInvalid); nothing was launched; "
                        "retry later",
                        _render_wall(self._clock() + 300),
                    ) from None
                except (FlyApiError, httpx.HTTPError, asyncio.TimeoutError) as exc:
                    transient = (isinstance(exc, FlyApiError) and
                                 exc.status in (429, 502, 503, 504)) or isinstance(
                                     exc, (httpx.ConnectError, httpx.RemoteProtocolError,
                                           httpx.ConnectTimeout, httpx.ReadTimeout,
                                           httpx.PoolTimeout, asyncio.TimeoutError))
                    if not transient:
                        raise
                    kind = type(exc).__name__
                    if isinstance(exc, FlyApiError):
                        kind += f" HTTP {exc.status}"
                    if attempt == 2:
                        raise FlyRefusal(
                            f"configured login machine {machine_id} could not be read "
                            f"({kind}); nothing was launched; "
                            "retry later",
                            _render_wall(self._clock() + 300),
                        ) from None
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        self._refuse_login_read_deadline(machine_id, job)
                    await self._sleep(min(LOGIN_READ_BACKOFF_SECONDS[attempt],
                                          remaining))
                    continue
                return record
        finally:
            self._check_login_read_deadline(machine_id, job, deadline)

    async def _refuse_shared_login_volume(self, machine_id: str, machine: dict,
                                          job: FlyJob, deadline: float) -> None:  # fmt: skip
        """Never admit a job while ANY two configured login machines (of any
        provider, the selected one included or not) mount the same volume.

        Every configured machine is read and every pair compared, not only
        the selected machine against its peers. A record that cannot be read,
        is absent, or is not the shape expected refuses admission."""
        ids = sorted(configured_login_ids(self.config) | {machine_id})
        owner: dict[str, str] = {}
        for mid in ids:
            if mid == machine_id:
                record = machine
            else:
                try:
                    record = await self._read_login_machine(mid, job, deadline)
                except (FlyApiError, httpx.HTTPError) as exc:
                    raise FlyRefusal(
                        f"configured login machine {mid} could not be read "
                        f"({type(exc).__name__}); nothing was launched", "",
                    ) from None
            for volume in _login_machine_volumes(mid, record):
                if volume in owner:
                    raise FlyRefusal(
                        f"listed login machines share a volume "
                        f"({owner[volume]} and {mid})", "",
                    )
                owner[volume] = mid

    def _refuse_unless_free(self, machine: dict, job: FlyJob) -> None:
        refusal = _login_admission_refusal(machine, job.run_id)
        if refusal:
            raise FlyRefusal(
                f"{job.provider} login machine is not free ({refusal}); nothing was changed",
                _render_wall(self._clock() + 300),
            )

    async def _acquire_lease(self, machine_id: str, job: FlyJob,
                             deadline: float) -> tuple[str, float | None]:  # fmt: skip
        """The login machine's lease, the ownership token for this run. Busy,
        or any answer that is not a clean grant, is a retry-later refusal."""
        ttl = max(60, int(deadline - self._clock()) + REAP_GRACE_SECONDS)
        try:
            return await self.client.acquire_lease(
                machine_id, ttl=ttl, description=_lease_description(job.run_id)
            )
        except FlyLeaseBusy:
            reason = "its lease is held by another dispatcher"
        except FlyPausedError as exc:
            raise FlyPaused(exc.state) from None  # no lease was asked for
        except (FlyApiError, httpx.HTTPError) as exc:
            reason = f"its lease could not be taken ({type(exc).__name__})"
        raise FlyRefusal(
            f"{job.provider} login machine is not free ({reason}); nothing was changed",
            _render_wall(self._clock() + 300),
        )

    async def _release_lease(self, machine_id: str, nonce: str, run_id: str) -> bool:
        """Release this run's lease. True only on POSITIVE evidence that this
        run no longer holds it, read back after the release attempt: a
        validated answer showing no lease (an explicit 404), or a validated
        lease whose holder identity is present and is not this run's. A
        missing or malformed holder is unknown, never "someone else"."""
        try:
            await self.client.release_lease(machine_id, nonce)
        except Exception as exc:  # noqa: BLE001 — the read-back decides
            log.warning(f"[fly] lease release on {machine_id} failed: {type(exc).__name__}")
        try:
            lease = await self.client.get_lease(machine_id)
        except Exception as exc:  # noqa: BLE001 — unknown: the run keeps its reservation
            log.warning(f"[fly] lease read-back on {machine_id} failed: {type(exc).__name__}")
            return False
        if lease is None:
            return True
        return lease["description"] != _lease_description(run_id)

    async def _settle_login_machine(self, machine: dict) -> dict | None:
        """*machine* (a validated read) once it is no longer in a transitional
        state after a config update: one bounded wait on Fly's wait endpoint
        for ``stopped`` (with the new version's instance id), then a few
        short reads. Returns the last validated read (None when the machine
        is gone); if it is STILL transitional at the bound, the caller fails
        closed on that state."""
        if machine["state"] not in LOGIN_SETTLING_STATES:
            return machine
        machine_id = machine["id"]
        try:
            await self.client.wait(machine_id, state="stopped",
                                   instance_id=machine["instance_id"],
                                   timeout_s=LOGIN_SETTLE_WAIT_SECONDS)  # fmt: skip
        except Exception as exc:  # noqa: BLE001 — the reads below decide
            log.warning(f"[fly] waiting for {machine_id} to settle failed: {type(exc).__name__}")
        for attempt in range(LOGIN_SETTLE_POLLS + 1):
            machine = await self.client.get(machine_id)
            if machine is None or machine["state"] not in LOGIN_SETTLING_STATES:
                return machine
            if attempt < LOGIN_SETTLE_POLLS:
                await asyncio.sleep(LOGIN_SETTLE_POLL_SECONDS)
        log.warning(f"[fly] login machine {machine_id} is still {machine['state']} after the "
                    "settle bound")  # fmt: skip
        return machine

    async def _write_login_config(self, machine_id: str, job: FlyJob, deadline: float,
                                  launch: "_LaunchState", nonce: str, *,
                                  pause: Callable[[float], Any]) -> None:  # fmt: skip
        """Install this run's job on a login machine, compare-and-set against
        the machine's LIVE state (the ledger is not the source of truth for
        what a machine is running: it can be lost, unshared, or on another
        host).

        Immediately before writing, under the admission lock: the machine
        must be stopped and carry no job config, or carry only this run's
        own. Otherwise (another run's id, an unattributable job, running, or
        unreadable) the launch is refused with a retry time and nothing is
        written. The update carries the machine version read here as a
        precondition, and the stored config is read back afterwards: unless
        it is this run's, the launch fails closed before any start.

        Fly can refuse the update (409/412): the machine changed between the
        read and the write, or, most often, Fly began the update and reverted
        it because the host had no room for the machine just then. Nothing
        was stored. Fly can also ACCEPT the update and revert it afterwards:
        the read-back then shows a settled, stopped machine carrying no job
        (``_read_back_login_claim``). Both are retried: after each of
        ``LOGIN_CLAIM_BACKOFF_SECONDS`` in turn the claim starts again from a
        fresh read, settle and free check; once the waits are spent, or the
        next one would reach *deadline*, it is a retry-later refusal naming a
        reason label (``FlyClaimRefused`` for the labels in
        ``LOGIN_CLAIM_FAILOVER_REASONS``). Each wait goes through *pause* (the
        admission hold's), so unrelated dispatches and the reaper are not
        stalled; this run's login lock, lease and reservation stay held, so no
        other job can claim the machine meanwhile. Each refusal is logged with
        a closed-set reason label only (``fly_refusal_reason`` and the revert
        labels) and, where Fly refused the request, its status; never Fly's
        text, the request body or the config.

        An accepted update that is not seen may still be applied. It stays
        recorded (``_claim_write_may_apply``) through every later attempt, so
        a claim given up while it may apply keeps its reservation and lease.
        Every attempt writes the same job for the same deadline, and a start
        follows only a read-back that shows this run's job.

        Nothing goes past *deadline*: a wait that would reach it is not
        started, the retry's read and settle and the read-back after the
        update are bounded by the time remaining, and the deadline is
        checked again immediately before every update (and, in the caller,
        before start). Past it, the claim is refused with nothing
        further written, through the same cleanup as any other refusal.
        Every attempt sends the same lease nonce: it is this run's ownership
        token for the machine (still held across attempts), not a
        per-request replay guard, so a retried update is not a replay.
        """
        waits = LOGIN_CLAIM_BACKOFF_SECONDS
        for attempt in range(1, len(waits) + 2):
            refused = await self._try_write_login_config(machine_id, job, deadline, launch,
                                                         nonce, retry=attempt > 1)  # fmt: skip
            if refused is None:
                label = await self._read_back_login_claim(machine_id, job, deadline)
                if label is None:
                    return
                what = "did not keep the accepted claim update"
                detail = f"reason {label}"
            else:
                label = fly_refusal_reason(refused.detail)
                what = "refused the claim update"
                detail = f"status {refused.status}, reason {label}"
            last = attempt > len(waits)
            wait = 0.0 if last else waits[attempt - 1]
            out_of_time = not last and self._clock() + wait >= deadline
            log.warning(
                f"[fly] run={job.run_id} login machine {machine_id} {what} "
                f"(attempt {attempt}, {detail})"
                + ("; giving up" if last else
                   "; the run's deadline comes first" if out_of_time else
                   f"; retrying in {wait:g}s")
            )
            if last:
                if refused is None:
                    why = (f"Fly accepted the {job.provider} login machine update and the "
                           f"machine did not keep it (reason {label})")
                else:
                    why = (f"Fly refused the {job.provider} login machine update "
                           f"({refused.status}, reason {label})")
                raise self._claim_refusal_class(label)(
                    f"{why}; {self._refile_action(job, machine_id)}",
                    _render_wall(self._clock() + 300),
                )
            if out_of_time:
                self._refuse_past_deadline(job, deadline, "another claim", now=deadline,
                                           label=label)  # fmt: skip
            await pause(wait)

    @staticmethod
    def _claim_refusal_class(label: str) -> type[FlyRefusal]:
        return FlyClaimRefused if label in LOGIN_CLAIM_FAILOVER_REASONS else FlyRefusal

    async def _read_back_login_claim(self, machine_id: str, job: FlyJob,
                                     deadline: float) -> str | None:  # fmt: skip
        """Read an accepted claim update back once it has settled (a
        transitional state right after the write is not a refusal).

        None: the stopped machine carries this run's job, so it may be
        started. A revert label: the stopped machine carries no job at all
        (no files, no environment, no run marker), so the claim may be tried
        again. Everything else fails closed, before any start: a machine that
        is gone or never settles, one in any other state, and one holding
        another run's job or a job nobody can attribute."""
        async def read_back() -> dict | None:
            after = await self.client.get(machine_id)
            if after is not None:
                after = await self._settle_login_machine(after)
            return after

        after = await self._within_deadline(read_back(), job, deadline, "start")
        pending = False
        if after is not None:
            # Records an update that landed or can no longer apply.
            pending = self._claim_write_may_apply(job.run_id, after)
        if after is None or after["state"] in LOGIN_SETTLING_STATES:
            raise FlyApiError(409, "login machine did not settle to stopped after the write")
        if after["state"] == "stopped":
            if _config_run_id(after["config"]) == job.run_id:
                return None
            if not _has_job_config(after["config"]):
                return LOGIN_CLAIM_NOT_APPLIED if pending else LOGIN_CLAIM_REVERTED
        raise FlyApiError(409, "login machine config is not this run's after the write")

    def _claim_write_may_apply(self, run_id: str, machine: dict) -> bool:
        """Whether Fly may STILL apply *run_id*'s claim update, judged from
        *machine*, a validated read. While it may, a read showing no job is
        not evidence the machine is clean, and the reservation is kept.

        It can no longer apply once the read carries this run's own job (it
        landed), or shows a settled machine whose version has moved past the
        one the update was conditional on, or ``LOGIN_PENDING_WRITE_SECONDS``
        have passed on a settled machine (an update Fly never took leaves the
        version unchanged for good; one that lands even later is cleared by
        ``_clear_orphan_login_configs``). The first such answer is recorded."""
        entry = self.ledger.entry(run_id)
        if entry is None or "claim_write_version" not in entry:
            return False
        if _config_run_id(machine["config"]) != run_id:
            if machine["state"] in LOGIN_SETTLING_STATES:
                return True
            if (machine["instance_id"] == entry["claim_write_version"]
                    and ("claim_write_at" not in entry or self._clock()
                         < entry["claim_write_at"] + LOGIN_PENDING_WRITE_SECONDS)):  # fmt: skip
                return True
        self.ledger.clear_claim_write(run_id)
        return False

    async def _start_login_machine(self, machine_id: str, job: FlyJob, deadline: float,
                                   launch: "_LaunchState", nonce: str, *,
                                   pause: Callable[[float], Any]) -> None:  # fmt: skip
        """Start the claimed login machine, retrying ONLY Fly's 412 "machine
        build not ready", which rejects the request before anything starts.

        Before each retry the machine is read again and must still carry this
        run's job and be stopped or settling. One found in any other state is
        an uncertain launch: no further start is sent. Every other failure,
        and the same refusal once ``LOGIN_START_BACKOFF_SECONDS`` is spent or
        when the next wait would reach *deadline*, is handled as a single
        start's was."""
        async def attempt() -> "FlyApiError | None":
            try:
                await self.client.start(machine_id, nonce=nonce)
            except FlyApiError as exc:
                if _start_not_ready(exc):
                    return exc
                raise
            return None

        async def read() -> dict | None:
            machine = await self.client.get(machine_id)
            if machine is not None:
                machine = await self._settle_login_machine(machine)
            return machine

        waits = LOGIN_START_BACKOFF_SECONDS
        for number in range(len(waits) + 1):
            self._refuse_past_deadline(job, deadline, "start")
            self._refuse_if_halted(job)  # before each start
            refused = await self._request(launch, attempt(), job)
            if refused is None:
                return
            launch.requested = False  # rejected outright: nothing was started
            if number == len(waits) or self._clock() + waits[number] >= deadline:
                break
            log.warning(f"[fly] run={job.run_id} login machine {machine_id} was not ready to "
                        f"start (attempt {number + 1}); retrying in {waits[number]:g}s")
            await pause(waits[number])
            machine = await self._within_deadline(read(), job, deadline, "start")
            if machine is None or _config_run_id(machine["config"]) != job.run_id:
                break  # no longer this run's job: nothing more is sent
            if machine["state"] not in LOGIN_NOT_RUNNING_STATES | LOGIN_SETTLING_STATES:
                launch.requested = True
                raise FlyUncertainLaunch(
                    f"login machine is {machine['state']} after a refused start")
        raise FlyLaunchError(str(refused))

    def _refuse_past_deadline(self, job: FlyJob, deadline: float, what: str, *,
                              now: float | None = None,
                              label: str = "") -> None:  # fmt: skip
        """Refuse once the run's *deadline* has come, before *what* is sent;
        the caller's cleanup clears anything already written. The refusal
        names the recovery (``_refile_action``) and, when the deadline stops a
        retry, the *label* of the claim attempt that needed one."""
        if (self._clock() if now is None else now) >= deadline:
            # Every caller is a login claim, so the provider has a login
            # machine; an absent one is named as absent, not as a machine.
            machine_id = job.machine_id
            reason = f" (last claim attempt: reason {label})" if label else ""
            raise self._claim_refusal_class(label)(
                f"{job.provider} login machine claim reached the run's deadline before "
                f"{what}{reason}; nothing further was written or started; "
                f"{self._refile_action(job, machine_id)}",
                _render_wall(self._clock() + 300),
            )

    @staticmethod
    def _refile_action(job: FlyJob, machine_id: str | None) -> str:
        """The recovery a refused claim needs, in the refusal's own text (so
        it survives filtered warnings): the task never launched and is not
        retried automatically, so it must be refiled. The job carries no task
        id, so the run and machine name it; a missing machine id is said to
        be missing rather than given a placeholder name."""
        if machine_id:
            where = f"machine {machine_id}"
        else:
            where = f"no {job.provider} login machine configured"
        return (f"the task never launched and is not retried automatically: refile it "
                f"(run {job.run_id}, {where})")

    async def _within_deadline(self, coro, job: FlyJob, deadline: float, what: str) -> Any:
        """Await *coro* (reads only) for no longer than the time left before
        *deadline*; a run out of time is ``_refuse_past_deadline``'s refusal."""
        remaining = deadline - self._clock()
        if remaining <= 0:
            coro.close()
            self._refuse_past_deadline(job, deadline, what, now=deadline)
        try:
            return await asyncio.wait_for(coro, remaining)
        except asyncio.TimeoutError:
            self._refuse_past_deadline(job, deadline, what, now=deadline)
            raise  # unreachable: the refusal above always raises

    async def _try_write_login_config(self, machine_id: str, job: FlyJob, deadline: float,
                                      launch: "_LaunchState", nonce: str, *,
                                      retry: bool = False) -> "FlyApiError | None":  # fmt: skip
        """One claim attempt for ``_write_login_config``: read, settle, refuse
        unless free, then the version-checked update. None once the update is
        accepted; Fly's refusal (409/412, nothing stored) is returned for the
        caller to retry; every other outcome raises. On a *retry*
        the read and settle are bounded by the time left before *deadline*;
        on every attempt the deadline is checked again just before the update."""
        async def read() -> dict | None:
            machine = await self._read_login_machine(machine_id, job, deadline)  # re-read under the lease
            if machine is not None:
                machine = await self._settle_login_machine(machine)
            return machine

        if retry:
            machine = await self._within_deadline(read(), job, deadline, "another claim")
        else:
            machine = await read()
        if machine is None:
            raise FlyApiError(404, f"{job.provider} login machine not found")
        # The config written below carries these mounts: check them again.
        await self._refuse_shared_login_volume(machine_id, machine, job, deadline)
        self._refuse_unless_free(machine, job)
        cfg = copy.deepcopy(machine["config"])
        cfg["image"] = self.config.image
        cfg["auto_destroy"] = False
        cfg["restart"] = {"policy": "no"}
        cfg["env"] = machine_env(job, deadline)
        cfg["files"] = job_files(job, self.config)
        metadata = dict(cfg["metadata"]) if "metadata" in cfg else {}
        cfg["metadata"] = {**metadata, "ateles_run_id": job.run_id}
        # The version precondition is mandatory: _refuse_unless_free has
        # already refused a machine whose answer carried no usable version.
        body: dict = {"config": cfg, "skip_launch": True,
                      "current_version": machine["instance_id"]}  # fmt: skip
        self._refuse_past_deadline(job, deadline, "another claim" if retry else "the claim")
        # An earlier attempt's accepted update that Fly may still apply: its
        # record must survive this attempt being refused.
        earlier = self._pending_claim_write(job.run_id, machine)
        self._refuse_if_halted(job)  # before the job is written to the machine
        # Recorded first: an update with no clear answer may still be applied.
        self.ledger.set_claim_write(job.run_id, machine["instance_id"], self._clock())
        launch.config_written = True  # from here the stored config may hold this job
        try:
            await self.client.update(machine_id, body, nonce=nonce)
        except (FlyApiError, httpx.HTTPError) as exc:
            refused = isinstance(exc, FlyApiError) and exc.status in (409, 412)
            if refused or _definitely_not_executed(exc):
                # THIS update stored nothing and never will.
                if earlier is None:
                    self.ledger.clear_claim_write(job.run_id)
                else:
                    self.ledger.set_claim_write(job.run_id, *earlier)
            if refused:
                return exc  # refused (changed or reverted): nothing was stored
            raise
        return None

    def _pending_claim_write(self, run_id: str, machine: dict) -> tuple[str, float] | None:
        """The ``(version, sent at)`` of *run_id*'s recorded claim update when
        Fly may still apply it, judged from *machine*; else None."""
        if not self._claim_write_may_apply(run_id, machine):
            return None
        entry = self.ledger.entry(run_id)
        sent = entry["claim_write_at"] if "claim_write_at" in entry else self._clock()
        return entry["claim_write_version"], sent

    async def _scrub_login_machine(self, machine_id: str, run_id: str, nonce: str = "", *,
                                   pause: Callable[[float], Any] | None = None) -> bool:  # fmt: skip
        """Remove THIS run's files from a stopped login machine's stored
        config, then read it back. True only when the config verifiably no
        longer carries this run's job.

        Compare-and-set: the config is changed only while it still carries
        this run's id. A config that already belongs to another run is never
        touched (and, holding no trace of this run, counts as clean). A
        config with job files but no run marker cannot be attributed, so it
        is left alone and the result is False. Callers hold the admission lock
        and still own the reservation, so no other dispatcher can be writing
        this machine meanwhile.

        Fly can refuse the update (409/412) when the host cannot fit the
        stopped machine's reservation at that moment. With *pause* (the
        admission hold's), a refused update is retried after each step of
        ``SCRUB_RETRY_SECONDS``, every attempt from a fresh read, version and
        ownership check; without it (the reaper, a launch reconciling the
        machine, the periodic step) one attempt is made per call. Each
        refusal is logged with its status and a reason label
        (``fly_refusal_reason``) only, never Fly's text."""
        delays = SCRUB_RETRY_SECONDS if pause is not None else ()
        for attempt in range(len(delays) + 1):
            try:
                return await self._scrub_once(machine_id, run_id, nonce)
            except _ScrubRefused as refused:
                exc = refused.error
                # Only the status and a closed-set reason label: never Fly's
                # own text (which could echo something the redaction missed),
                # the request body or the config, which carry the job's files.
                reason = fly_refusal_reason(exc.detail)
                last = attempt == len(delays)
                log.warning(
                    f"[fly] run={run_id} login machine {machine_id} refused the clean-up "
                    f"update (attempt {attempt + 1}, status {exc.status}, reason {reason})"
                    + ("; giving up" if last else f"; retrying in {delays[attempt]:g}s")
                )
                if last:
                    return False
            except Exception as exc:  # noqa: BLE001 — unknown state keeps the reservation
                log.warning(f"[fly] could not clear job files from login machine: "
                            f"{type(exc).__name__}")  # fmt: skip
                return False
            try:
                await pause(delays[attempt])
            except Exception as exc:  # noqa: BLE001 — unknown state keeps the reservation
                log.warning(f"[fly] clean-up retry pause failed: {type(exc).__name__}")
                return False
        return False  # not reached: the last attempt always returns

    async def _scrub_once(self, machine_id: str, run_id: str, nonce: str) -> bool:
        """One ``_scrub_login_machine`` attempt; raises on a failed call."""
        # Positive evidence only: every read below is fully validated (a missing
        # or null config is INVALID, never "empty"), and only an explicit 404
        # means the machine is gone.
        machine = await self.client.get(machine_id)
        if machine is not None:
            machine = await self._settle_login_machine(machine)
        if machine is None:
            return True
        pending = self._claim_write_may_apply(run_id, machine)  # records one that landed
        cfg = copy.deepcopy(machine["config"])
        owner = _config_run_id(cfg)
        if owner and owner != run_id:
            # Positively another run's config: this run's job is not stored.
            return not pending
        if not owner and _has_job_config(cfg):
            log.warning(f"[fly] login machine {machine_id} holds an unattributed job config")
            return False
        if owner == run_id:
            if machine["state"] not in LOGIN_NOT_RUNNING_STATES:
                # Never rewrite a machine that may be running.
                log.warning(f"[fly] login machine {machine_id} is {machine['state']}; "
                            "this run's job files were not cleared")  # fmt: skip
                return False
            cfg["files"] = []
            cfg["env"] = {}
            if "metadata" in cfg:
                cfg["metadata"] = {k: v for k, v in cfg["metadata"].items()
                                   if k != "ateles_run_id"}  # fmt: skip
            body: dict = {"config": cfg, "skip_launch": True,
                          "current_version": machine["instance_id"]}  # fmt: skip
            try:
                await self.client.update(machine_id, body, nonce=nonce)
            except FlyApiError as exc:
                if exc.status in (409, 412):
                    raise _ScrubRefused(exc) from None
                raise
        after = await self.client.get(machine_id)
        if after is not None:
            after = await self._settle_login_machine(after)
        if after is None:
            return True
        # Cleared means: a validated, present config carrying no job at all.
        if _has_job_config(after["config"]):
            log.warning(f"[fly] login machine {machine_id} still holds job files after "
                        "the clear")  # fmt: skip
            return False
        if self._claim_write_may_apply(run_id, after):
            log.warning(f"[fly] run={run_id} login machine {machine_id} reads clean, but the "
                        "claim update may still be applied; the reservation is kept")
            return False
        return True

    async def _release_unstarted(self, run_id: str, launch: "_LaunchState") -> bool:
        """A launch that provably started nothing. If a login machine's config
        was written, clear it (verified) BEFORE releasing, under the admission
        lock; if that cannot be verified, keep the reservation unconfirmed so
        no other dispatcher can take the machine while it holds this job.

        True only when everything this run held is verifiably gone: its job
        files (and any claim update that could still store them), its lease
        and its reservation."""
        async with self._admission() as pause:
            # This run still holds its login lock, lease and reservation, so a
            # refused clean-up may wait with the admission lock let go.
            if launch.config_written and launch.machine_id:
                if not await self._scrub_login_machine(launch.machine_id, run_id,
                                                       launch.lease_nonce,
                                                       pause=pause):  # fmt: skip
                    self.ledger.mark_unconfirmed(run_id, reason="job config not cleared")
                    return False
            if launch.lease_nonce and launch.machine_id:
                if not await self._release_lease(launch.machine_id, launch.lease_nonce, run_id):
                    self.ledger.mark_unconfirmed(run_id, reason="lease not released")
                    return False
            self.ledger.release(run_id)
            return True

    async def _collect(self, handle: FlyHandle) -> tuple[int, bytes, bytes]:
        """Wait for the machine and read the result record. Settlement is
        ``run()``'s. A wait error is a failed result with an unknown outcome."""
        job = handle.job
        try:
            outcome = await self._wait_until_done(handle)
        except (httpx.HTTPError, FlyApiError) as exc:
            log.error(f"[fly] run={job.run_id} lost the wait on {handle.machine_id}: {exc}")
            job.outcome_unknown = True
            return 1, b"", (
                f"fly runner: error while waiting on machine {handle.machine_id} "
                f"({type(exc).__name__}); the run's outcome is unknown"
            ).encode()
        if outcome == "deadline":
            log.error(f"[fly] run={job.run_id} machine={handle.machine_id} passed its deadline")
            job.outcome_unknown = True  # the task's own result was never observed
            raise asyncio.TimeoutError()
        try:
            record = await self._read_result(job.run_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — unreadable: settled below or unknown
            record, read_error = None, exc
        else:
            read_error = None
        try:
            if not record:
                settled = await self._settle_from_github(job)
                if settled is not None:
                    return settled
                job.outcome_unknown = True
                if read_error is not None:
                    raise read_error
                if await self._record_was_refused(handle):
                    log.error(f"[fly] run={job.run_id}: {RECORD_REFUSED_MESSAGE}")
                    return 1, b"", (
                        f"fly runner: no result recorded for run {job.run_id}: "
                        f"{RECORD_REFUSED_MESSAGE}"
                    ).encode()
                return 1, b"", f"fly runner: no result recorded for run {job.run_id}".encode()
            return self._result_from_record(job, record)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — unreadable or malformed: outcome unknown
            log.error(f"[fly] run={job.run_id}: result unreadable ({type(exc).__name__})")
            job.outcome_unknown = True
            return 1, b"", (
                f"fly runner: the result of run {job.run_id} could not be read "
                f"({type(exc).__name__}); the run's outcome is unknown"
            ).encode()

    async def _record_was_refused(self, handle: FlyHandle) -> bool:
        """Whether the machine's last exit status says Neotoma refused the
        record. Evidence only: any read problem answers False, so the generic
        message stays for every other cause."""
        try:
            machine = await self.client.get(handle.machine_id)
        except Exception:  # noqa: BLE001 — absent evidence keeps the generic message
            return False
        events = machine.get("events") if machine else None
        if not isinstance(events, list):
            return False
        for event in events:  # Fly lists the newest first
            if not isinstance(event, dict) or event.get("type") != "exit":
                continue
            request = event.get("request")
            exit_event = request.get("exit_event") if isinstance(request, dict) else None
            code = exit_event.get("exit_code") if isinstance(exit_event, dict) else None
            return code == EXIT_RECORD_REFUSED
        return False

    async def _settle_from_github(self, job: FlyJob) -> tuple[int, bytes, bytes] | None:
        """A finished delivering run with no readable record, settled from what
        GitHub proves for its own branch (``github_delivery_proof``); None when
        nothing is proven or any read fails, so the outcome stays unknown. A
        correction is never settled from GitHub, so GitHub is not read for one."""
        if job.delivery is None or "pr_number" in job.delivery:
            return None
        try:
            sha, pulls = await asyncio.to_thread(self._read_github, job)
            opener = await asyncio.to_thread(self._opener_login)
            got = github_delivery_proof(job, sha, pulls, opener)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — an unread GitHub proves nothing
            log.warning(f"[fly] run={job.run_id}: no result record, and GitHub could not be "
                        f"read to settle it ({type(exc).__name__}); outcome unknown")
            return None
        if got is None:
            log.warning(f"[fly] run={job.run_id}: no result record, and GitHub does not prove "
                        "a delivery on its branch; outcome unknown")
            return None
        job.delivery_result = got
        log.warning(f"[fly] run={job.run_id}: no result record; delivery settled from GitHub "
                    f"as {got['delivery_status']} {got['pr_url']} at {got['delivery_commit']}")
        return 0, (
            f"fly runner: run {job.run_id} {GITHUB_SETTLED_REASON}; "
            f"{got['delivery_status']} {got['pr_url']}\n"
        ).encode(), b""

    def _result_from_record(self, job: FlyJob, record: dict) -> tuple[int, bytes, bytes]:
        """The CLI's result, from a VALIDATED record. A record that is not
        this run's, or whose fields have the wrong types, is unreadable."""
        try:
            record = validate("result_record", record)
        except FlyInvalid as exc:
            raise FlyResultUnreadable(str(exc)) from None
        if record["run_id"] != job.run_id:
            raise FlyResultUnreadable("result record does not belong to this run")
        rc = record["exit_code"]
        if job.delivery is not None:
            got = delivery_result_from_record(record)
            if got["delivery_status"] in {"opened", "updated"}:
                expected_url = f"https://github.com/{job.repository}/pull/{got['pr_number']}"
                if (got["pr_url"] != expected_url or got["pr_number"] is None
                        or got["delivery_branch"] != job.delivery["branch"]
                        or re.fullmatch(r"[0-9a-f]{40}", got["delivery_commit"]) is None):
                    raise FlyResultUnreadable("delivery artifact does not match its job")
            job.delivery_result = got
        if record["probe_ok"] is False:
            log.error(f"[fly] run={job.run_id} credential probe failed: {record['refused']}")
        stdout = redact_nonces(record["stdout"])
        stderr = redact_nonces(record["stderr_tail"])
        if record["stdout_truncated"]:
            # Never silent: the caller's stdout says so on its first line (a
            # verdict parsed from the LAST line is unaffected), stderr says
            # so, the job is flagged for the SkillResult and harness_event,
            # and the operator log carries a WARNING naming the run.
            job.stdout_truncated = True
            marker = TRUNCATION_MARKER.format(cap=RUNNER_STDOUT_CAP_BYTES, run_id=job.run_id)
            log.warning(f"[fly] run={job.run_id}: {marker}")
            stdout = f"{marker}\n{stdout}"
            stderr = f"{stderr}\n{marker}" if stderr else marker
        return rc, stdout.encode(), stderr.encode()

    # ── Settlement: the one release path ─────────────────────────────────────

    async def _settle(self, run_id: str) -> bool:
        """``_settle_locked`` under the admission lock (the lock a run's own
        completion, its launch failure, the reaper and login reconciliation
        all share).

        Called for a run that a live ``run()`` still holds (its login lock,
        lease and reservation keep every other job off its machine), so a
        refused clean-up update is retried with the admission lock let go
        between attempts: unrelated Fly dispatches are not stalled behind it."""
        async with self._admission() as pause:
            # Only a run live here may pause; anything else gets one attempt.
            live = run_id in self._active
            return await self._settle_locked(run_id, pause=pause if live else None)

    async def _settle_locked(self, run_id: str, *,
                             pause: Callable[[float], Any] | None = None) -> bool:  # fmt: skip
        """``_settle_steps``; an unusable ledger keeps the reservation as it
        is (nothing is charged or released) and reports it unconfirmed.
        *pause* is ``_settle``'s only (see ``_scrub_login_machine``).

        While Fly is paused nothing is asked of Fly: the reservation and any
        lease are kept, marked for the first periodic step after the pause."""
        try:
            paused = self.config.pause_state()
            if paused.paused:
                if self.ledger.entry(run_id) is not None:
                    self.ledger.mark_unconfirmed(run_id, reason="Fly paused; settle after resume")
                log.warning(f"[fly] run={run_id}: settlement deferred, reservation kept: "
                            f"{paused.message()}")  # fmt: skip
                return False
            confirmed = await self._settle_steps(run_id, pause=pause)
        except FlyLedgerError as exc:
            log.error(f"[fly] run={run_id}: ledger unusable ({exc}); reservation kept")
            # Accounting stays frozen, but a machine this process launched is
            # still stopped (or destroyed): termination must not wait for
            # the operator's repair.
            await self._terminate_launched(run_id)
            return False
        if confirmed:
            self._launched.pop(run_id, None)
        return confirmed

    async def _terminate_launched(self, run_id: str) -> bool:
        """Stop (login) or destroy (per-job) the machine THIS process launched
        for *run_id*, without reading or writing the ledger.

        Identification is the narrowest this process can trust: the machine
        id recorded in memory at launch (from this app's validated create
        answer, or the configured login machine whose lease this process
        took), confirmed by the machine's live config still carrying this
        run's id. Nothing is charged, released, scrubbed or rewritten; the
        reservation stays held until the ledger is repaired. A run whose
        create answer was lost has no recorded machine and is left to its
        own in-machine deadline.
        """
        if run_id not in self._launched:
            return False
        rec = self._launched[run_id]
        machine_id, login, nonce = rec["machine_id"], rec["login"], rec["nonce"]
        try:
            verdict = await self._ownership(machine_id, run_id, login=login)
            if verdict in ("gone", "idle"):
                confirmed = True
            elif verdict == "ours":
                confirmed = await self._terminate(machine_id, login=login, nonce=nonce)
            else:
                confirmed = False  # not provably this run's machine: untouched
        except Exception as exc:  # noqa: BLE001 — reported; retried by the reaper
            log.error(f"[fly] run={run_id}: termination without the ledger failed: {exc}")
            return False
        if confirmed:
            self._launched.pop(run_id, None)
            done = "already gone" if verdict == "gone" else (
                "stopped" if login or verdict == "idle" else "destroyed")
            log.error(
                f"[fly] run={run_id} machine={machine_id}: {done} while the ledger is "
                "unusable; its reservation stays held until the ledger is repaired"
            )
        return confirmed

    async def _terminate_launched_inactive(self) -> list[str]:
        """``_terminate_launched`` for every recorded run no live run() holds."""
        done = []
        for run_id in [r for r in list(self._launched) if r not in self._active]:
            if await self._terminate_launched(run_id):
                done.append(run_id)
        return done

    async def _settle_steps(self, run_id: str, *,
                            pause: Callable[[float], Any] | None = None) -> bool:  # fmt: skip
        """The one release path, in a strict order, with the admission lock
        held and the reservation still owned throughout:

        1. stop (login) or destroy (per-job) the machine and confirm it;
        2. for a login machine, clear this run's job config (compare-and-set)
           and verify the clear by reading it back;
        3. only then charge runtime once and release the reservation.

        If any step fails the reservation is kept, marked unconfirmed. When
        the machine is unknown (an uncertain create) it is found by run id.
        """
        entry = self.ledger.entry(run_id)
        if entry is None:
            return True  # already settled
        try:
            entry = validate("ledger_entry", entry)
        except FlyInvalid as exc:
            # A reservation we cannot read is one we cannot safely act on.
            self.ledger.mark_unconfirmed(run_id, reason=str(exc))
            log.error(f"[fly] run={run_id}: reservation unreadable ({exc}); kept")
            return False
        machine_id = entry["machine_id"] if "machine_id" in entry else ""
        # A machine configured as a login machine is one, whatever the entry
        # says: a login machine is never destroyed.
        login = entry["login"] or machine_id in configured_login_ids(self.config)
        nonce = entry["lease_nonce"] if "lease_nonce" in entry else ""
        if machine_id:
            verdict = await self._ownership(machine_id, run_id, login=login)
            if verdict == "idle" and "claim_write_version" in entry:
                # No job to be seen, but the claim may still be applied: only
                # the clean-up below can show that it no longer can.
                verdict = "ours"
            if verdict == "gone":
                confirmed = True
            elif verdict == "ours":
                confirmed = True
                if login and run_id not in self._active:
                    # Recovery of a run no live run() holds (the reaper, or
                    # a later launch reconciling the machine): its lease may
                    # have expired with the dispatcher that took it. Modify
                    # the machine only under a lease this run holds NOW.
                    held = await self._lease_for_cleanup(machine_id, run_id, nonce)
                    confirmed = held is not None
                    nonce = held if held is not None else nonce
                if confirmed:
                    confirmed = await self._terminate(machine_id, login=login, nonce=nonce)
                if confirmed and login:
                    confirmed = await self._scrub_login_machine(machine_id, run_id, nonce,
                                                                pause=pause)  # fmt: skip
            elif verdict == "idle":
                confirmed = True  # a stopped login machine holding no job at all
            else:
                # Another run's job, or one nobody can attribute: this
                # reservation has no right to touch the machine. Nothing is
                # stopped or scrubbed; the reservation is kept and reported.
                confirmed = False
                log.error(
                    f"[fly] run={run_id}: machine {machine_id} is not this run's "
                    f"({verdict}); left untouched, reservation kept unconfirmed"
                )
        else:
            confirmed = await self._terminate_by_run_id(run_id)
        if confirmed and login and machine_id and nonce:
            # After the confirmed stop and clean-up, before the reservation
            # goes: the lease. A failed release keeps the reservation.
            confirmed = await self._release_lease(machine_id, nonce, run_id)
            if confirmed:
                self.ledger.clear_lease(run_id)
        if confirmed:
            self.ledger.settle(run_id, config=self.config, now=self._clock())
        else:
            self.ledger.mark_unconfirmed(run_id, reason="termination not confirmed")
            log.error(
                f"[fly] run={run_id} machine={machine_id or '(unknown)'}: termination not "
                "confirmed; reservation kept, marked for the reaper"
            )
        return confirmed

    async def _lease_for_cleanup(self, machine_id: str, run_id: str, nonce: str) -> str | None:
        """The nonce under which this run may clear its login machine: its
        own lease while it still holds it; if NO lease is held at all (the
        run's lease expired, e.g. after the dispatcher that took it died), a
        fresh short lease taken for this run. None when another dispatcher
        holds the lease, or the lease state cannot be read: the machine is
        then left alone and the reservation kept."""
        try:
            lease = await self.client.get_lease(machine_id)
        except Exception as exc:  # noqa: BLE001 — unknown: not ours to modify
            log.warning(f"[fly] lease read on {machine_id} failed: {type(exc).__name__}")
            return None
        if lease is not None:
            if lease["description"] == _lease_description(run_id) and nonce:
                return nonce
            log.warning(f"[fly] run={run_id}: login machine {machine_id} is leased by another "
                        "dispatcher; left untouched")  # fmt: skip
            return None
        try:
            fresh, expires = await self.client.acquire_lease(
                machine_id, ttl=LOGIN_CLEANUP_LEASE_TTL, description=_lease_description(run_id))
        except Exception as exc:  # noqa: BLE001 — someone else may have taken it
            log.warning(f"[fly] cleanup lease on {machine_id} not taken: {type(exc).__name__}")
            return None
        self.ledger.set_lease(run_id, fresh, expires)  # kept with the reservation
        return fresh

    async def _ownership(self, machine_id: str, run_id: str, *, login: bool) -> str:
        """Whose is this machine RIGHT NOW, read from its current config?

        ``"ours"``: its config carries this run's id (or, for a per-job
        machine, carries none; a per-job machine is created for one run).
        ``"gone"``: it no longer exists. ``"idle"``: a stopped login machine
        with no job config at all. ``"other"``: another run's id, an
        unattributed job config, a running login machine with no job, or an
        unreadable state. Only ``"ours"`` may be stopped or scrubbed."""
        try:
            machine = await self.client.get(machine_id)
        except Exception as exc:  # noqa: BLE001 — unknown state: not ours to touch
            log.warning(f"[fly] could not read machine {machine_id}: {exc}")
            return "other"
        if machine is None or machine["state"] == "destroyed":
            return "gone"
        cfg = machine["config"]  # validated: present, an object
        owner = _config_run_id(cfg)
        if owner == run_id:
            return "ours"
        if owner:
            return "other"
        if not login:
            return "ours"
        if _has_job_config(cfg):
            return "other"  # a job config nobody can attribute
        return "idle" if machine["state"] in LOGIN_NOT_RUNNING_STATES else "other"

    async def _terminate_by_run_id(self, run_id: str) -> bool:
        """Terminate every machine carrying *run_id*. True only when a valid
        listing shows NO machine of the run remaining: a protected machine
        (a configured or labelled login machine) is never destroyed, and one
        that still carries the run keeps the reservation, exactly as an
        unreadable listing does. Three outcomes, and only the first settles:

        * confirmed gone: a fresh valid listing shows no machine of the run;
        * protected: a login machine of the run is present (skipped, kept);
        * unknown: a listing could not be read, or a destroy not confirmed."""
        try:
            machines = await self.client.list()
        except Exception as exc:  # noqa: BLE001 — unknown state keeps the reservation
            log.warning(f"[fly] could not list machines to find run {run_id}: {exc}")
            return False
        login_ids = configured_login_ids(self.config)
        found = [m for m in machines
                 if _machine_run_id(m) == run_id and m["state"] != "destroyed"]  # fmt: skip
        protected = [m["id"] for m in found if m["id"] in login_ids or login_label(m) is not None]
        deletable = [m["id"] for m in found if m["id"] not in protected]
        if deletable and not all([await self._terminate(mid, login=False) for mid in deletable]):
            return False
        if deletable:
            # Confirm against a second valid listing, not only per-machine reads.
            try:
                after = await self.client.list()
            except Exception as exc:  # noqa: BLE001
                log.warning(f"[fly] could not re-list machines for run {run_id}: {exc}")
                return False
            remaining = [m["id"] for m in after
                         if _machine_run_id(m) == run_id and m["state"] != "destroyed"]  # fmt: skip
            if any(mid not in protected for mid in remaining):
                return False
            protected = [mid for mid in protected if mid in remaining]
        if protected:
            log.error(f"[fly] run={run_id}: login machine(s) {', '.join(sorted(protected))} still "
                      "carry this run; skipped as protected, reservation kept")  # fmt: skip
            return False
        return True

    async def _terminate(self, machine_id: str, *, login: bool, nonce: str = "") -> bool:
        """Stop a login machine, or destroy a per-job one, and CONFIRM it by
        reading its state back (validated; only an explicit 404 is absence).
        An acknowledged delete is not confirmation. Never raises an ordinary
        error: anything unexpected returns False.

        This is the one place a machine is destroyed, so the login-label
        protection lives here: a machine whose CURRENT metadata (the read
        just above the destroy) carries the login label is refused, whatever
        the caller or the ledger says. A failed read refuses too."""
        try:
            machine = await self.client.get(machine_id)
            if machine is None or machine["state"] == "destroyed":
                return True
            label = login_label(machine)
            if not login and label is not None:
                log.warning(f"[fly] refused to destroy labelled login machine: {machine_id} "
                            f"({label})")  # fmt: skip
                return False
            if login:
                if machine["state"] in LOGIN_NOT_RUNNING_STATES:
                    return True
                await self.client.stop(machine_id, nonce=nonce)
                await self.client.wait(machine_id, state="stopped", timeout_s=30)
                after = await self.client.get(machine_id)
                return after is None or after["state"] in ("stopped", "destroyed")
            try:
                await self.client.stop(machine_id)
            except Exception as exc:  # noqa: BLE001 — destroy is forced regardless
                log.warning(f"[fly] stop before destroy failed: {type(exc).__name__}")
            await self.client.destroy(machine_id)
            after = await self.client.get(machine_id)
            return after is None or after["state"] == "destroyed"
        except Exception as exc:  # noqa: BLE001
            log.warning(f"[fly] could not confirm machine {machine_id} terminated: {exc}")
            return False

    async def _reconcile_login(self, machine_id: str, own_run_id: str) -> None:
        """Before a login machine takes a new job, account for every other
        reservation on it. One held by a live run (here or in another process)
        means the machine is busy: refuse with a retry time. One that is
        provably abandoned is settled; if that cannot be confirmed, refuse.
        Nothing has been sent to the machine yet in either case."""
        now = self._clock()
        owners = self.ledger.snapshot(now)["owners"]
        others = {
            rid: e for rid, e in self.ledger.find_by_machine(machine_id).items()
            if rid != own_run_id
        }  # fmt: skip
        # A live run anywhere means busy: say so first, touching nothing.
        if any(not self._reapable(rid, e, now, owners) for rid, e in others.items()):
            raise FlyRefusal(
                "login machine is busy with another dispatcher's run",
                _render_wall(now + 300),
            )
        for run_id in others:
            if not await self._settle_locked(run_id):  # admission is held
                raise FlyApiError(409, "login machine from a previous job is not confirmed stopped")

    async def _wait_until_done(self, handle: FlyHandle) -> str:
        while True:
            remaining = handle.deadline - self._clock()
            if remaining <= 0:
                return "deadline"
            if self.config.pause_state().paused:
                # Fly is paused: the job keeps running untouched and nothing
                # asks Fly about it. Wait, then poll again once the pause ends.
                await self._sleep(min(PAUSE_POLL_SECONDS, remaining))
                continue
            try:
                result = await self.client.wait(
                    handle.machine_id, state="stopped", instance_id=handle.instance_id,
                    timeout_s=int(min(60, max(1, remaining))),
                )  # fmt: skip
            except FlyPausedError:
                continue  # paused between the two reads: the check above waits it out
            if result in ("reached", "gone"):
                return result

    # ── Recovery ─────────────────────────────────────────────────────────────

    async def maybe_reap(self) -> list[str]:
        if self._clock() - self._last_reap < REAPER_INTERVAL_SECONDS:
            return []
        self._last_reap = self._clock()
        try:
            return await self.reap()
        except Exception as exc:  # noqa: BLE001 — the reaper never blocks a launch
            log.warning(f"[fly] reaper failed: {exc}")
            return []

    def _reapable(self, run_id: str, entry: dict, now: float, owners: dict) -> bool:
        """Whether no live run holds this reservation.

        A different owner id is NOT proof of a dead owner: Apis and a
        ``dispatch_role --runner fly`` CLI run concurrently on one ledger.
        Another owner's reservation is reapable only when that process is
        provably dead (same host; pid gone, or reused by a process with a
        different start time) or when it is past its deadline plus the grace
        period AND its owner's heartbeat is stale by more than the grace.
        """
        if run_id in self._active:
            return False  # a live run in this process owns it
        try:
            entry = validate("ledger_entry", entry)
        except FlyInvalid as exc:
            log.error(f"[fly] reservation {run_id} is unreadable ({exc}); never auto-settled")
            return False
        past = now > entry["deadline"] + REAP_GRACE_SECONDS
        owner = entry["owner"]
        if owner == self.instance_id:
            # Not active here, so its run() has ended: an unconfirmed
            # machine is ours to finish; otherwise only once overdue.
            return entry.get("unconfirmed") is True or past
        record = owners[owner] if owner in owners else None
        if owner_provably_dead(record):
            return True
        heartbeat = _owner_heartbeat(record)
        if heartbeat is None:
            return False  # no readable heartbeat: liveness unknown, never stale
        return past and now - heartbeat > REAP_GRACE_SECONDS

    async def reap(self) -> list[str]:
        """Settle reservations no live run holds, and own untracked machines.

        Holds the admission lock throughout, so no launch can reserve or
        create while it decides, and it re-reads the ledger after every
        await before acting. Login machines held by a running job are
        skipped. While Fly is paused it does nothing.
        """
        settled: list[str] = []
        paused = self.config.pause_state()
        if paused.paused:
            log.warning(f"[fly] reaper skipped: {paused.message()}")
            return settled
        async with self._admission():
            try:
                return await self._reap_locked(settled)
            except FlyLedgerError:
                # No accounting on an unusable ledger, but the machines this
                # process launched are still stopped; then report it.
                await self._terminate_launched_inactive()
                raise

    async def _reap_locked(self, settled: list[str]) -> list[str]:
        """``reap`` with the admission lock held."""
        now = self._clock()
        for run_id in list(self.ledger.snapshot(now)["in_flight"]):
            fresh = self.ledger.snapshot(now)  # settlements may have run
            if run_id not in fresh["in_flight"]:
                continue
            entry = fresh["in_flight"][run_id]
            if not self._reapable(run_id, entry, now, fresh["owners"]):
                continue
            provider = next((p for p, ids in self.config.login_machines.items()
                             if entry.get("machine_id") in login_machine_ids(ids)), "")  # fmt: skip
            if provider and _config_login_lock(self.config, provider,
                                               entry["machine_id"]).locked():
                continue  # a job holds that machine; its launch reconciles first
            if await self._settle_locked(run_id):  # admission is held
                settled.append(run_id)
        machines = await self.client.list()
        current = self.ledger.snapshot(now)["in_flight"]  # after the await
        # Every reservation naming a machine claims it (the snapshot is
        # validated as a whole, so every reservation is readable here).
        tracked_machines = {e["machine_id"] for e in current.values() if "machine_id" in e}
        login_ids = configured_login_ids(self.config)
        for machine in machines:
            mid = machine["id"]
            run_id = _machine_run_id(machine)
            if (mid in login_ids or mid in tracked_machines or machine.get("state") == "destroyed"
                    or (run_id and (run_id in current or run_id in self._active))):  # fmt: skip
                continue
            label = login_label(machine)
            if label is not None:
                # A login machine not configured yet: never settled, destroyed,
                # recorded or charged, and never launched on.
                log.info(f"[fly] login machine not configured yet; left alone: "
                         f"{mid} ({label})")  # fmt: skip
                continue
            cap = self.config.longest_default_run_seconds() + APIS_DEADLINE_GRACE_SECONDS
            created = _parse_ts(machine["created_at"]) if "created_at" in machine else None
            key = self.ledger.record_untracked(
                machine_id=mid, run_id=run_id, owner=self.instance_id, config=self.config,
                # An unreadable creation time, or one later than now (which
                # would charge nothing), is charged the whole window.
                started_at=created if created is not None and created <= now else now - cap,
                max_run_seconds=cap,
            )  # fmt: skip
            if await self._settle_locked(key):  # admission is held
                settled.append(key)
        await self._clear_orphan_login_configs()  # admission is held
        if settled:
            log.warning(f"[fly] reaper settled {settled}")
        return settled

    async def _clear_orphan_login_configs(self) -> None:
        """Clear a job config that a login machine holds with no owner, so it
        does not refuse every later run. The caller holds the admission lock."""
        for provider, ids in self.config.login_machines.items():
            for machine_id in login_machine_ids(ids):
                try:
                    await self._clear_orphan_login_config(provider, machine_id)
                except Exception as exc:  # noqa: BLE001 — unknown ownership: left alone
                    log.warning(f"[fly] could not check the {provider} login machine for an "
                                f"orphaned job config: {type(exc).__name__}")

    async def _clear_orphan_login_config(self, provider: str, machine_id: str) -> None:
        """One machine's orphaned job config, cleared only when ALL of these
        hold; anything else, or any failed read, leaves the machine untouched.

        * No run holds the provider's login lock (this process, or any other
          sharing the ledger directory); it is held here throughout.
        * The machine is not running and its config names the run it belongs
          to. A job nobody can attribute is never cleared.
        * The ledger, readable, has no reservation for this machine or run,
          and the run is not live here. Every dispatcher sharing the ledger
          reserves, under the admission lock, before it touches a machine.
        * Nobody holds the machine's lease, and this process then takes it. A
          dispatcher on any ledger takes the lease before writing a job, keeps
          it until its clean-up is verified, and ends its run before the lease
          expires.

        The clear itself is ``_scrub_login_machine``: re-read under the lease,
        the same run only, version-checked, and read back."""
        lock = _config_login_lock(self.config, provider, machine_id)
        with lock.held_if_idle() as idle:
            if not idle:
                return
            machine = await self.client.get(machine_id)
            if machine is None or machine["state"] not in LOGIN_NOT_RUNNING_STATES:
                return
            run_id = _config_run_id(machine["config"])
            if not run_id or run_id in self._active:
                return
            entries = self.ledger.snapshot(self._clock())["in_flight"]
            if run_id in entries or self.ledger.find_by_machine(machine_id):
                return
            if await self.client.get_lease(machine_id) is not None:
                return
            nonce, _ = await self.client.acquire_lease(
                machine_id, ttl=LOGIN_CLEANUP_LEASE_TTL, description=_lease_description(run_id))
            try:
                if await self._scrub_login_machine(machine_id, run_id, nonce):
                    log.warning(f"[fly] cleared an orphaned job config (run={run_id}) from "
                                f"login machine {machine_id}")
            finally:
                await self._release_lease(machine_id, nonce, run_id)

    async def settle_marked(self) -> list[str]:
        """Apis's periodic step: settle reservations marked for the reaper
        (``unconfirmed``) without waiting for the next launch to reap them.

        Each marked reservation no live run holds (``_reapable``) goes once
        through the reaper's own recovery, ``_settle_locked`` under the
        admission lock: stop if needed, clear the job config, release the
        lease, then settle. A machine that cannot be read, is running, or
        holds another run's or an unattributable job keeps its reservation,
        still marked. A login machine a job in this process holds is skipped,
        as the reaper skips it.

        Each configured login machine is then checked for an orphaned job
        config (``_clear_orphan_login_config``). With no login machine and no
        marked reservation, nothing is done and no Fly call made."""
        settled: list[str] = []
        paused = self.config.pause_state()
        if paused.paused:
            # Every reservation stays as it is, marked, for the first pass
            # after the pause ends.
            log.warning(f"[fly] periodic step skipped: {paused.message()}")
            return settled
        marked = [rid for rid, e in self.ledger.snapshot()["in_flight"].items()
                  if e.get("unconfirmed") is True]  # fmt: skip
        if not marked and not self.config.login_machines:
            return settled
        async with self._admission():
            now = self._clock()
            for run_id in marked:
                fresh = self.ledger.snapshot(now)  # settlements may have run
                if run_id not in fresh["in_flight"]:
                    continue
                entry = fresh["in_flight"][run_id]
                if entry.get("unconfirmed") is not True:
                    continue
                if not self._reapable(run_id, entry, now, fresh["owners"]):
                    continue
                provider = next((p for p, ids in self.config.login_machines.items()
                                 if entry.get("machine_id") in login_machine_ids(ids)), "")  # fmt: skip
                if provider and _config_login_lock(self.config, provider,
                                                   entry["machine_id"]).locked():
                    continue  # a job holds that machine; its launch reconciles first
                if await self._settle_locked(run_id):  # admission is held
                    settled.append(run_id)
            await self._clear_orphan_login_configs()  # admission is held
        if settled:
            log.warning(f"[fly] periodic step settled marked reservations {settled}")
        return settled


def _machine_run_id(machine: dict) -> str:
    """The run id of a VALIDATED machine or list entry."""
    return _config_run_id(machine["config"])


def _owner_heartbeat(record: dict | None) -> float | None:
    """A readable owner heartbeat, or None (unknown)."""
    try:
        return float(validate("owner_record", record)["heartbeat"])
    except FlyInvalid:
        return None


LEASE_SAFETY_SECONDS = 60
# Right after a config update Fly reports a login machine in a transitional
# state for a moment before it is back to "stopped". These are "not settled
# yet", never a refusal on their own.
LOGIN_SETTLING_STATES = frozenset({"created", "updating", "replacing"})
# States in which a login machine runs nothing: its stored config may be
# rewritten, and it counts as stopped for settlement.
LOGIN_NOT_RUNNING_STATES = frozenset({"stopped", "created"})
# The bound on waiting for a login machine to settle after an update: one
# wait call (server side), then a few short reads.
LOGIN_SETTLE_WAIT_SECONDS = 20
LOGIN_SETTLE_POLLS = 5
LOGIN_SETTLE_POLL_SECONDS = 1.0
# Fly can refuse the update that installs a job on a stopped login machine
# (409/412). Most often nothing else touched the machine: Fly began the
# update and reverted it, typically because the host had no memory for the
# machine at that moment, which clears in a minute or two. The claim starts
# again from a fresh read after each of these waits in turn (about four
# minutes, seven updates in all), with the admission lock let go during
# each wait. A wait that would reach the run's deadline is not started. An
# update Fly accepted and the machine then did not keep follows the same waits.
LOGIN_CLAIM_BACKOFF_SECONDS = (2.0, 5.0, 15.0, 30.0, 60.0, 120.0)
LOGIN_READ_BACKOFF_SECONDS = (1.0, 3.0)
# Fly can refuse the clean-up update of a stopped login machine (409/412, e.g.
# "insufficient memory available to fulfill request" while the host has no
# room for the machine's reservation); a later attempt can succeed. A run's
# own settlement retries after each of these pauses (about two minutes in
# all), re-reading the machine every time; the admission lock is let go
# during each pause. The reaper and the periodic step make one attempt per
# pass.
SCRUB_RETRY_SECONDS = (2.0, 5.0, 15.0, 30.0, 60.0)
# A short lease taken only to clear a stopped login machine whose run's own
# lease has expired (recovery of an unconfirmed reservation, or of an orphaned
# job config).
LOGIN_CLEANUP_LEASE_TTL = 120
# How long a claim update with no observed effect may still be applied by Fly
# (a timed-out write has landed minutes later). Until then a clean read of the
# machine at the same version does not release the reservation.
LOGIN_PENDING_WRITE_SECONDS = 900
# Fly can refuse the start that follows a config update with 412 while it is
# still building the new version; the start is sent again after each of these
# waits (about 50 seconds, five starts in all).
LOGIN_START_BACKOFF_SECONDS = (2.0, 5.0, 15.0, 30.0)


def _start_not_ready(exc: "FlyApiError") -> bool:
    """Fly's "not built yet, retry the start request" refusal, and no other."""
    return exc.status == 412 and "machine build not ready" in exc.detail.lower()


def _lease_description(run_id: str) -> str:
    return f"ateles-fly-runner {run_id}"


def _login_machine_volumes(machine_id: str, record: object) -> set[str]:
    """The volumes a configured login machine mounts. A record that is
    absent, of another machine, or not readable as mounts raises FlyRefusal:
    an unknown is never "shares nothing"."""
    if record is None:
        raise FlyRefusal(f"configured login machine {machine_id} is absent; "
                         "nothing was launched", "")
    if not isinstance(record, dict) or "id" not in record:
        raise FlyRefusal(f"configured login machine {machine_id} answered with a "
                         "record with no machine id; nothing was launched", "")
    if record["id"] != machine_id:
        raise FlyRefusal(f"configured login machine {machine_id} answered with an "
                         "unexpected record; nothing was launched", "")
    config = record.get("config")
    if not isinstance(config, dict):
        raise FlyRefusal(f"configured login machine {machine_id} has no readable "
                         "configuration; nothing was launched", "")
    if "mounts" not in config:
        return set()  # a machine with no mounts shares no volume
    mounts = config["mounts"]
    if not isinstance(mounts, list) or any(
            not isinstance(m, dict) or not isinstance(m.get("volume"), str)
            or not m["volume"] for m in mounts):
        raise FlyRefusal(f"configured login machine {machine_id} volume mounts are "
                         "unreadable; nothing was launched", "")
    return {m["volume"] for m in mounts}


def _login_machine_problem(machine: dict) -> str:
    """What is missing for a login machine's state to be trusted, or "".
    Absence is never availability: the config must be an object that is
    present, and the version a non-empty string."""
    if not isinstance(machine.get("config"), dict):
        return "its configuration is missing"
    version = machine.get("instance_id")
    if not isinstance(version, str) or not version:
        return "its version is missing"
    state = machine.get("state")
    if not isinstance(state, str) or not state:
        return "its state is missing"
    return ""


def _login_admission_refusal(machine: dict, run_id: str) -> str:
    """Why a login machine's live state forbids installing *run_id*'s job,
    or "" when it is free: completely known, stopped, with no job config or
    only this run's."""
    problem = _login_machine_problem(machine)
    if problem:
        return problem
    state = machine["state"]
    cfg = machine["config"]
    owner = _config_run_id(cfg)
    if state != "stopped":
        return f"it is {state}"
    if owner and owner != run_id:
        return "it holds another run's job"
    if not owner and _has_job_config(cfg):
        return "it holds a job nobody can attribute"
    return ""


def _config_run_id(config: dict) -> str:
    """The run a VALIDATED machine config belongs to: its metadata marker,
    else the non-secret run id in its environment, else "" (the config is
    present and carries no marker; that is a reading, not a default)."""
    if "metadata" in config and "ateles_run_id" in config["metadata"]:
        if config["metadata"]["ateles_run_id"]:
            return config["metadata"]["ateles_run_id"]
    if "env" in config and "ATELES_RUN_ID" in config["env"]:
        return config["env"]["ATELES_RUN_ID"]
    return ""


def _has_job_config(config: dict) -> bool:
    """Whether a VALIDATED machine config carries any job at all: job files,
    job environment, or a run marker."""
    return bool(
        ("files" in config and config["files"])
        or ("env" in config and config["env"])
        or _config_run_id(config)
    )


# ── Bounded public status of a login machine ──────────────────────────────────
#
# Lifecycle code keeps the rich machine objects. Anything printed for an
# operator or agent goes through ``project_machine_status`` instead: a FRESH
# record built from a closed vocabulary, never a copied machine dict with
# fields removed afterwards, so no API string (job files, env, metadata,
# names, ids, run ids, versions) can reach the output.

MACHINE_STATES: frozenset[str] = frozenset({
    "started", "stopped", "created", "starting", "stopping", "suspended", "suspending",
    "destroying", "destroyed", "replacing", "updating", "failed",
})  # fmt: skip
# Provider literals: the record carries the constant, never the caller's string.
_STATUS_PROVIDERS: dict[str, str] = {"claude": "claude", "codex": "codex", "cursor": "cursor"}


def status_row(provider: str, machine_state: str, run_marker: bool | None,
               job_config: bool | None) -> dict:  # fmt: skip
    """One closed status record. Every value is checked against its domain."""
    literal = _STATUS_PROVIDERS[provider]
    if machine_state not in MACHINE_STATES and machine_state not in ("absent", "unknown"):
        raise ValueError("machine_state outside the status vocabulary")
    for flag in (run_marker, job_config):
        if flag is not None and not isinstance(flag, bool):
            raise ValueError("job predicate is not a boolean or null")
    return {"provider": literal, "machine_state": machine_state,
            "run_marker_present": run_marker, "job_config_present": job_config}  # fmt: skip


def project_machine_status(provider: str, machine: Any, *, absent: bool = False) -> dict:
    """The bounded status of *provider*'s login machine.

    ``absent=True`` is an explicit 404: ``absent`` with null job predicates.
    Otherwise *machine* must pass the ``machine`` validator with a recognized
    state; anything else (malformed, unknown state, non-object config) is
    ``unknown`` with null predicates, never a false "nothing there". The job
    predicates are derived from presence only (``_config_run_id`` and
    ``_has_job_config``); no value from *machine* is copied into the record.
    """
    if absent:
        return status_row(provider, "absent", None, None)
    try:
        machine = validate("machine", machine)
    except FlyInvalid:
        return status_row(provider, "unknown", None, None)
    state = machine["state"]
    if state not in MACHINE_STATES:
        return status_row(provider, "unknown", None, None)
    config = machine["config"]
    return status_row(provider, state, bool(_config_run_id(config)),
                      bool(_has_job_config(config)))  # fmt: skip


DISPATCH_TIMEOUT_DEFAULT = 1800


def _charged_seconds(entry: dict, now: float,
                     default_timeout: int = DISPATCH_TIMEOUT_DEFAULT) -> float:  # fmt: skip
    """Machine-seconds to charge for an entry released after the fact: its
    elapsed time, capped at its reserved window. An entry whose times cannot
    be read is charged the whole default window (default_timeout plus
    the grace), never nothing."""
    try:
        entry = validate("ledger_entry", entry)
    except FlyInvalid:
        return float(default_timeout + APIS_DEADLINE_GRACE_SECONDS)
    window = entry["deadline"] - entry["started_at"]  # not negative: validated
    if not now >= entry["started_at"]:
        # The clock reads earlier than the start: the elapsed time is
        # unknown, so the whole reserved window is charged, never nothing.
        return float(window)
    return min(now, entry["deadline"]) - entry["started_at"]


def _parse_ts(raw: Any) -> float | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_EXECUTOR: FlyExecutor | None = None


def get_executor() -> FlyExecutor:
    """The process-wide executor, built from the environment on first use."""
    global _EXECUTOR
    if _EXECUTOR is None:
        config = FlyConfig.from_env()
        log_limit_check(config)
        _EXECUTOR = FlyExecutor(config)
    return _EXECUTOR


# Failures that mean nothing ran on Fly; while paused they leave run() as
# FlyPaused even when a create/start had been attempted.
_NOTHING_RAN = (FlyRefusal, FlyIneligible, FlyLaunchError)


def _pause_behind(exc: BaseException, config: FlyConfig,
                  role: str) -> "fly_pause.PauseState | None":  # fmt: skip
    """The pause that caused *exc* (a ``FlyPausedError`` in its cause or
    context chain, even one ``raise ... from None`` hid), else the halt in
    force now for *role* (pause or role block), else None."""
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        if isinstance(link, FlyPausedError):
            return link.state
        link = link.__cause__ or link.__context__
    state = config.launch_halt(role)
    return state if state.paused else None


def pause_state() -> "fly_pause.PauseState":
    """The host-wide Fly pause, for callers that hold no executor. Its path
    is fixed, so no configuration is read (an invalid one cannot hide it)."""
    return fly_pause.read_pause(fly_pause.pause_file())


def refuse_if_paused() -> None:
    """Raise ``FlyPaused`` while the host-wide pause is in force."""
    state = pause_state()
    if state.paused:
        raise FlyPaused(state)


def launch_halt(role: str) -> "fly_pause.PauseState":
    """``fly_pause.launch_halt`` for callers that hold no executor."""
    return fly_pause.launch_halt(role)


def refuse_if_halted(role: str) -> None:
    """Raise ``FlyPaused`` or ``FlyRoleBlocked`` while *role* may not launch."""
    state = launch_halt(role)
    if state.paused:
        raise _halt_refusal(state)


async def settle_marked_reservations() -> list[str]:
    """``FlyExecutor.settle_marked`` for Apis's periodic sweep. Does nothing
    while no class is opted onto Fly and no executor was built in this
    process. Never raises: a failed pass settles nothing and every
    reservation stays held for the next pass or the reaper."""
    if _EXECUTOR is None and not runner_classes():
        return []
    try:
        return await get_executor().settle_marked()
    except Exception as exc:  # noqa: BLE001 — a failed pass releases nothing
        log.warning(f"[fly] periodic settlement of marked reservations failed: "
                    f"{type(exc).__name__}")  # fmt: skip
        return []


def log_limit_check(config: FlyConfig | None = None) -> list[str]:
    """Validate the cost, capacity and time settings once and log the result
    (at startup). Returns the problems; every launch refuses while any
    remain, so this is a report, not the guard."""
    config = config if config is not None else FlyConfig.from_env()
    problems = config.limit_problems()
    if problems:
        log.error("[fly] Fly is disabled until fixed: " + "; ".join(problems))
    else:
        log.info(
            f"[fly] limits ok: budget ${config.budget_usd:.2f}/month, "
            f"{config.max_per_day} machines/day, {config.max_concurrent} concurrent"
        )
    return problems
