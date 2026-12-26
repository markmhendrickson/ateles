"""Cloud-only mode: an operating option for the Apis dispatcher.

With ``APIS_CLOUD_ONLY`` on, this dispatcher

* starts no model or agent process on the host it runs on. Each spawn point
  refuses before it spawns, and a Fly run that would have fallen back to the
  host is refused too. Fly launches are otherwise unchanged, with their own
  gates;
* runs no catch-up that launches work. The bounded old-pending-task pass may
  create approval records, but cannot start a model or agent. Live events are
  still handled.

Off means the variable is unset or exactly ``""``, ``"0"`` or ``"false"``. Any
other value turns the mode on, so a mistyped value restricts rather than
permits. This module is the only reader of the variable.

Design basis: docs/foundation/principles.md#1-a-mechanism-that-does-not-bind-is-not-a-control
"""

from __future__ import annotations

import logging
import os

ENV_VAR = "APIS_CLOUD_ONLY"
_OFF_VALUES = ("", "0", "false")

# The public-safe class of a review run this mode refused. It is not a
# self-clearing class, so a panel that has one stops for the operator instead of
# scheduling a resume.
FAILURE_CLASS = "local launch refused (cloud-only mode)"

# Said wherever a notice would otherwise promise an automatic resume or retry.
NO_RESUME_NOTE = (
    f"Cloud-only mode ({ENV_VAR}) runs no automatic resume or retry, so while "
    "it is on this needs a re-run by hand."
)

LAUNCHES_REFUSED = (
    "local Claude, Codex, Cursor and local-model runs",
    "the fallback from a Fly run to a local run",
    "usage probes that start a model CLI",
    "confidence scoring that would run here (the task is held for approval)",
    "review-prompt runs",
    "release preparation and publish",
)

CATCH_UP_SWITCHED_OFF = (
    "task watchdog (retries, verified-run reconcile, escalations)",
    "task reconciliation sweep",
    "deferred-build recovery, at start-up and on build release",
    "report of Fly deliveries cut off before launch",
    "issue-pipeline resume",
    "closed-issue marker clean-up",
    "labelled-PR review panel restore and its repeating sweep",
    "review sweep (marked Fly reservations, stale verdicts, deferred, stalled, "
    "missing-lens and revision resumes, PR queue report)",
    "held-checkpoint sweep",
)


def enabled() -> bool:
    """True when the mode is on. Read on every call, never cached."""
    return os.environ.get(ENV_VAR, "") not in _OFF_VALUES


def refusal_reason(what: str) -> str:
    """The plain reason recorded wherever a launch is refused."""
    return (
        f"{what} was not started: cloud-only mode ({ENV_VAR}) is on, so this "
        "dispatcher starts no model or agent process on this host"
    )


class LocalLaunchRefused(RuntimeError):
    """A spawn point refused to start its process."""

    def __init__(self, what: str):
        super().__init__(refusal_reason(what))


def check_spawn(what: str) -> None:
    """Raise ``LocalLaunchRefused`` when the mode is on. Called at each model
    or release spawn point, immediately before the spawn."""
    if enabled():
        raise LocalLaunchRefused(what)


def skip_catch_up(name: str, log: logging.Logger) -> bool:
    """True when the catch-up *name* must not run; says so in the log."""
    if not enabled():
        return False
    log.warning(f"cloud-only mode ({ENV_VAR}): not running the {name}")
    return True


def log_startup(log: logging.Logger, prefix: str) -> None:
    """Say at start-up that the mode is on and what it switches off."""
    if not enabled():
        return
    log.warning(
        f"[{prefix}] CLOUD-ONLY MODE IS ON ({ENV_VAR}). This dispatcher starts "
        "no model or agent process on this host. Fly launches and live events "
        "are handled as usual."
    )
    log.warning(f"[{prefix}] cloud-only mode refuses: " + "; ".join(LAUNCHES_REFUSED))
    log.warning(
        f"[{prefix}] cloud-only mode switches off: " + "; ".join(CATCH_UP_SWITCHED_OFF)
    )
