"""Read-only routing of one enquiry against declared workflow intake rules.

Workflow rows provide the candidate inventory and intake metadata; the engine's
declaration reader confirms each candidate before it can match. No steps or
record writes occur here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from lib.workflow_engine.engine import read_workflow_declaration
from lib.workflow_engine.record import EMPTY, UNKNOWN, RecordReader, WorkflowDeclaration


@dataclass(frozen=True)
class Batch:
    task_ref: str
    workflow_ref: str
    declaration_version: str
    declaration_scope: str
    workflow_type: str
    task_fields: tuple[tuple[str, object], ...]


@dataclass(frozen=True)
class Routed:
    batch: Batch
    workflow_ref: str


@dataclass(frozen=True)
class Unrouted:
    reason: str
    matching_workflows: tuple[str, ...] = ()


@dataclass(frozen=True)
class Unknown:
    reason: str


def _valid_row(row: object) -> bool:
    if not isinstance(row, dict):
        return False
    if any(
        not isinstance(row.get(key), str) or not row[key]
        for key in ("entity_id", "declaration_scope", "workflow_type", "version")
    ):
        return False
    conditions = row.get("intake")
    if not isinstance(conditions, dict) or not conditions:
        return False
    if not {"channel", "task_type"}.issubset(conditions):
        return False
    if not set(conditions).issubset({"channel", "task_type", "language"}):
        return False
    if any(not isinstance(value, str) or not value for value in conditions.values()):
        return False
    allowed = row.get("allowed_task_fields")
    return isinstance(allowed, (tuple, list)) and all(
        isinstance(key, str) and key for key in allowed
    )


def route_enquiry(
    task: Mapping[str, object], reader: RecordReader
) -> Routed | Unrouted | Unknown:
    """Form an inert batch only when exactly one readable declaration matches."""
    if not isinstance(task, Mapping):
        return Unknown("invalid_task")
    task_ref = task.get("entity_id")
    scope = task.get("declaration_scope")
    if (
        not isinstance(task_ref, str)
        or not task_ref
        or not isinstance(scope, str)
        or not scope
    ):
        return Unknown("invalid_task")

    try:
        rows = reader.read_rows("workflow", scope=scope)
    except Exception:
        return Unknown("unreadable_declarations")
    if rows is UNKNOWN:
        return Unknown("unreadable_declarations")
    if rows is EMPTY:
        return Unrouted("no_matching_workflow")
    if not isinstance(rows, list):
        return Unknown("unreadable_declarations")

    matches: list[dict] = []
    seen: set[tuple[str, str]] = set()
    seen_ids: set[str] = set()
    for row in rows:
        if not _valid_row(row):
            return Unknown("invalid_declaration")
        if row["declaration_scope"] != scope:
            return Unknown("inconsistent_inventory")
        key = (scope, row["workflow_type"])
        if key in seen or row["entity_id"] in seen_ids:
            return Unknown("duplicate_declaration")
        seen.add(key)
        seen_ids.add(row["entity_id"])
        try:
            declaration = read_workflow_declaration(reader, *key)
        except Exception:
            return Unknown("unreadable_declaration")
        if declaration is UNKNOWN or not isinstance(declaration, WorkflowDeclaration):
            return Unknown("unreadable_declaration")
        if (
            declaration.entity_id != row["entity_id"]
            or declaration.declaration_scope != scope
            or declaration.workflow_type != row["workflow_type"]
            or declaration.version != row["version"]
        ):
            return Unknown("inconsistent_declaration")
        if all(
            task.get(field) == value and field in task
            for field, value in row["intake"].items()
        ):
            matches.append(row)

    if not matches:
        return Unrouted("no_matching_workflow")
    if len(matches) > 1:
        return Unrouted(
            "ambiguous_match", tuple(sorted(row["entity_id"] for row in matches))
        )

    row = matches[0]
    fields = tuple(
        (key, task[key]) for key in row["allowed_task_fields"] if key in task
    )
    batch = Batch(
        task_ref, row["entity_id"], row["version"], scope, row["workflow_type"], fields
    )
    return Routed(batch, row["entity_id"])
