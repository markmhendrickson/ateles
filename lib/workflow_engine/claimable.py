"""Read-only projection of claimable steps from stored workflow definitions.

This entry point does not write a lease, checkpoint, verdict, or task status.
It reads the current declaration on every call; the dispatcher may use this
shape later without adding a second step sequence to code.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ClaimableStep:
    name: str
    owner: str


@dataclass(frozen=True)
class HeldStep:
    name: str
    reason: str


@dataclass(frozen=True)
class ClaimableWork:
    steps: tuple[ClaimableStep, ...] = ()
    reason: str | None = None
    held_steps: tuple[HeldStep, ...] = ()


def _reject_repeated_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build an object from its pairs, refusing a repeated key at any depth.

    ``json.loads`` keeps only the last value of a repeated key, so a stored
    declaration could silently lose a precondition or change ``required``
    before it is checked. A repeated key makes the declaration unreadable.
    """
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError(f"repeated key {key!r} in a stored declaration")
        seen[key] = value
    return seen


def _gates(raw: Any) -> list[Mapping[str, Any]] | None:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw, object_pairs_hook=_reject_repeated_keys)
        except ValueError:
            return None
    if not isinstance(raw, list) or not raw:
        return None
    if not all(isinstance(gate, Mapping) for gate in raw):
        return None
    return raw


def _valid_gates(gates: list[Mapping[str, Any]]) -> bool:
    # A malformed gate declaration, including its owner or phase, holds the page.
    names: set[str] = set()
    for gate in gates:
        name, owner, phase = gate.get("gate_name"), gate.get("owner_agent"), gate.get("phase")
        if (
            not isinstance(name, str) or not name or name in names
            or not isinstance(owner, str) or not owner
            or type(phase) is not int or phase < 1
            or type(gate.get("required", True)) is not bool
            or (
                gate.get("precondition") is not None
                and not isinstance(gate["precondition"], Mapping)
            )
        ):
            return False
        names.add(name)
    return True


def open_claimable_work(
    workflow: Mapping[str, Any] | None,
    task: Any,
    *,
    preconditions: Mapping[str, bool] | None = None,
) -> ClaimableWork:
    """Project the earliest unfinished phase; its peers may open together.

    ``preconditions`` contains results already read by the caller. Missing,
    unreadable, or false results hold the step. No read is performed during
    this pure projection. Phase and owner come only from the declaration.
    """
    if workflow is None:
        return ClaimableWork(reason="undeclared workflow")
    if not isinstance(workflow, Mapping):
        return ClaimableWork(reason="malformed workflow: invalid record")
    if not isinstance(task, Mapping):
        return ClaimableWork(reason="unreadable task state: invalid record")
    project = workflow.get("project")
    if not isinstance(project, str) or not project or task.get("project") != project:
        return ClaimableWork(reason="malformed workflow: declaration scope mismatch")
    if workflow.get("status") != "active":
        return ClaimableWork(reason="undeclared workflow: no active declaration")
    gates = _gates(workflow.get("gates"))
    if gates is None:
        return ClaimableWork(reason="malformed workflow: gates must be a nonempty list")
    if not _valid_gates(gates):
        return ClaimableWork(reason="malformed workflow: invalid gate, owner, or phase")
    names = {gate["gate_name"] for gate in gates}
    statuses = task.get("gate_status")  # vocab-ok: live record field/type the daemons still read until the migration retires it
    # A malformed gate status holds the page because phase ordering depends on every status.
    if not isinstance(statuses, Mapping):
        return ClaimableWork(reason="unreadable task state: gate_status is missing or malformed")
    for name, status in statuses.items():
        if name not in names or not isinstance(status, str) or status not in (
            "pending", "signed_off", "skipped"
        ):
            return ClaimableWork(reason="unreadable task state: undeclared gate or status")
    for phase in sorted({gate["phase"] for gate in gates}):
        pending = [
            gate for gate in gates
            if gate["phase"] == phase
            and statuses.get(gate["gate_name"]) != "signed_off"
            and not (statuses.get(gate["gate_name"]) == "skipped" and gate.get("required") is False)
        ]
        if not pending:
            continue
        ready = []
        held = []
        for gate in pending:
            name = gate["gate_name"]
            if statuses.get(name) == "skipped":
                held.append(HeldStep(name, f"required gate skipped: {name}"))
            elif gate.get("precondition") is None:
                ready.append(gate)
            # A malformed precondition container or result holds only this dependent step.
            elif preconditions is not None and not isinstance(preconditions, Mapping):
                held.append(HeldStep(name, f"precondition unreadable: {name}"))
            elif preconditions is None or name not in preconditions:
                held.append(HeldStep(name, f"precondition missing: {name}"))
            elif type(preconditions[name]) is not bool:
                held.append(HeldStep(name, f"precondition unreadable: {name}"))
            elif preconditions[name] is True:
                ready.append(gate)
            else:
                held.append(HeldStep(name, f"precondition not met: {name}"))
        if not ready:
            if any(step.reason.startswith("required gate skipped:") for step in held):
                return ClaimableWork(
                    reason="; ".join(step.reason for step in held), held_steps=tuple(held)
                )
            names = ", ".join(gate["gate_name"] for gate in pending)
            return ClaimableWork(reason=f"unmet precondition for {names}", held_steps=tuple(held))
        return ClaimableWork(
            steps=tuple(ClaimableStep(gate["gate_name"], gate["owner_agent"]) for gate in ready),
            held_steps=tuple(held),
        )
    return ClaimableWork(reason="workflow complete")


def read_claimable_work(
    query: Callable[[str, str], Mapping[str, Any] | None],
    project: str,
    workflow_type: str,
    task: Mapping[str, Any],
    *,
    preconditions: Mapping[str, bool] | None = None,
) -> ClaimableWork:
    """Adapt a scoped record query to the pure projection.

    ``query`` performs the existing workflow_definition record read and
    returns its entities/query envelope. Incomplete pages are unknown. The
    adapter checks scope again so a broad record query cannot select another
    project's declaration.
    """
    if not project or not workflow_type:
        return ClaimableWork(reason="undeclared workflow: missing lookup key")
    try:
        page = query("workflow_definition", project)  # vocab-ok: live record field/type the daemons still read until the migration retires it
    except Exception:
        return ClaimableWork(reason="unreadable workflow definition")
    if not isinstance(page, Mapping):
        return ClaimableWork(reason="unreadable workflow definition")
    rows = page.get("entities")
    total, offset = page.get("total"), page.get("offset")
    if (
        not isinstance(rows, Sequence) or isinstance(rows, (str, bytes))
        or type(total) is not int or type(offset) is not int
        or offset != 0 or total != len(rows)
    ):
        return ClaimableWork(reason="unreadable workflow definition")
    matches = []
    for row in rows:
        if not isinstance(row, Mapping) or not isinstance(row.get("snapshot"), Mapping):
            return ClaimableWork(reason="unreadable workflow definition")
        snapshot = row["snapshot"]
        if any(
            not isinstance(snapshot.get(field), str) or not snapshot[field]
            for field in ("project", "workflow_type")
        ):
            return ClaimableWork(reason="unreadable workflow definition")
        if snapshot.get("status") not in ("draft", "active", "retired"):
            return ClaimableWork(reason="unreadable workflow definition")
        gates = _gates(snapshot.get("gates"))
        if gates is None or not _valid_gates(gates):
            return ClaimableWork(reason="unreadable workflow definition")
        if snapshot["project"] != project or snapshot["workflow_type"] != workflow_type:
            continue
        if snapshot["status"] == "active":
            matches.append(snapshot)
    if not matches:
        return ClaimableWork(reason="undeclared workflow: no active declaration")
    if len(matches) != 1:
        return ClaimableWork(reason="ambiguous workflow: multiple active declarations")
    return open_claimable_work(matches[0], task, preconditions=preconditions)
