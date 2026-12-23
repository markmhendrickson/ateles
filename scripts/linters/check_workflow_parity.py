#!/usr/bin/env python3
"""Compare an exported feature workflow declaration with its rendered step table.

This check is deliberately offline. The export is an input, not a live record read.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


DOC = Path(__file__).resolve().parents[2] / "docs/foundation/workflows.md"
START = "<!-- rendered: workflow=<declaration_scope>|feature steps -->"
END = "<!-- /rendered -->"
CLASSES = {"review", "work", "deterministic"}

# The retired declaration's roster role names mapped to the example slots in
# workflows.md. migration.md#the-gate-model specifies that the migration
# resolves roles through the roster; swarm_role_set.md names these slots.
ROLE_NAMES = {
    "pm": "pm", "ux": "ux", "architect": "arch", "arch": "arch",
    "code": "implementer", "implementer": "implementer",
    "pr_review": "pr_review",
    "qa": "qa", "legal": "legal", "acceptance": "acceptance",
    "steward": "steward",
}


def read_table(path: Path) -> list[dict]:
    source = path.read_text(encoding="utf-8")
    if source.count(START) != 1:
        raise ValueError("feature steps: expected exactly one start marker")
    section = source.split(START, 1)[1]
    if END not in section:
        raise ValueError("feature steps: missing end marker")
    section = section.split(END, 1)[0]
    rows = []
    for line in section.splitlines():
        if not re.match(r"^\|\s*\d+\s*\|", line):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 6:
            raise ValueError("feature steps: malformed table row")
        number, raw_name, raw_owner, raw_required, raw_parallel, _ = cells
        name = raw_name.strip("`")
        if not name or int(number) != len(rows) + 1:
            raise ValueError("feature steps: invalid step numbering or name")
        owner = raw_owner.split(" step owner", 1)[0].strip("` ")
        owner = owner.split(",", 1)[0]
        if raw_required not in {"yes", "no"}:
            raise ValueError(f"{name}: invalid required value")
        group = re.search(r"group `([^`]+)`", raw_parallel)
        joins = re.search(r"joins `([^`]+)`", raw_parallel)
        after = re.search(r"after the `([^`]+)` group joins", raw_parallel)
        if raw_parallel and not (group or after):
            raise ValueError(f"{name}: unrecognized parallel / join value")
        rows.append({"name": name, "owner": owner, "required": raw_required == "yes",
                     "group": group.group(1) if group else None,
                     "join": joins.group(1) if joins else None,
                     "after_join": after.group(1) if after else None})
    if not rows:
        raise ValueError("feature steps: no table rows")
    if len({row["name"] for row in rows}) != len(rows):
        raise ValueError("feature steps: duplicate step")
    return rows


def read_record(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("record: expected object")
    data = data.get("snapshot", data)
    if not isinstance(data, dict) or data.get("workflow_type") != "feature":
        raise ValueError("record: expected feature workflow")
    gates = data.get("gates")
    if isinstance(gates, str):  # Neotoma exports may encode list fields as JSON strings.
        gates = json.loads(gates)
    if not isinstance(gates, list) or not all(isinstance(g, dict) for g in gates):
        raise ValueError("record: gates must be an array of objects")
    for index, gate in enumerate(gates, start=1):
        name = gate.get("gate_name", gate.get("step_name"))
        role = gate.get("owner_role", gate.get("owner_agent"))
        if not isinstance(name, str) or not name:
            raise ValueError(f"record: gate {index} has no step name")
        if role is not None and not isinstance(role, str):
            raise ValueError(f"{name}: owner role must be a string")
        if not isinstance(gate.get("required"), bool):
            raise ValueError(f"{name}: required must be boolean")
        for field in ("parallel_group", "join_gate", "class"):
            value = gate.get(field)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name}: {field} must be a string or null")
        if "phase" in gate and (not isinstance(gate["phase"], int) or isinstance(gate["phase"], bool)):
            raise ValueError(f"{name}: phase must be an integer")
    if any("phase" in gate for gate in gates) and not all("phase" in gate for gate in gates):
        raise ValueError("record: phase must be present on every gate or none")
    return gates


def compare(table: list[dict], gates: list[dict]) -> list[str]:
    errors = []
    names = [g.get("gate_name", g.get("step_name")) for g in gates]
    expected_names = [row["name"] for row in table]
    for name in expected_names:
        if name not in names:
            errors.append(f"{name}: missing from record")
    for name in names:
        if name not in expected_names:
            errors.append(f"{name}: unexpected record step")
    if names != expected_names:
        for index, name in enumerate(names):
            if name in expected_names and index != expected_names.index(name):
                errors.append(f"{name}: order {index + 1} != table {expected_names.index(name) + 1}")
    rows_by_name = {row["name"]: row for row in table}
    for gate in gates:
        name = gate.get("gate_name", gate.get("step_name"))
        if name not in rows_by_name:
            continue
        row = rows_by_name[name]
        for field, key in (("required", "required"), ("group", "parallel_group"),
                           ("join", "join_gate")):
            actual = gate.get(key)
            if actual != row[field]:
                errors.append(f"{name}: {key} {actual!r} != table {row[field]!r}")
        role = gate.get("owner_role", gate.get("owner_agent"))
        # The retired pr_steward seat covered both PR review and merge.
        mapped = ("pr_review" if name == "pr_review" else "steward") if role == "pr_steward" else ROLE_NAMES.get(role)
        if mapped is None:
            errors.append(f"{name}: unknown owner role {role!r}")
        elif mapped != row["owner"]:
            errors.append(f"{name}: owner role {role!r} maps to {mapped!r}, table {row['owner']!r}")
        step_class = gate.get("class")
        if step_class not in CLASSES:
            errors.append(f"{name}: class {step_class!r} is not review, work, or deterministic")
        if name == "acceptance" and mapped == "implementer":
            errors.append("acceptance: implementer cannot own acceptance")
    by_name = {g.get("gate_name", g.get("step_name")): g for g in gates}
    if gates and all("phase" in g for g in gates):
        for previous, current in zip(gates, gates[1:]):
            if current["phase"] < previous["phase"]:
                errors.append(f"{current.get('gate_name', current.get('step_name'))}: phase precedes prior step")
        for group in {r["group"] for r in table if r["group"]}:
            members = [r["name"] for r in table if r["group"] == group and r["name"] in by_name]
            if len({by_name[member]["phase"] for member in members}) > 1:
                errors.append(f"{members[0]}: {group} group must share a phase")
    for row in table:
        group = row["after_join"]
        if group and row["name"] in names:
            members = [r["name"] for r in table if r["group"] == group]
            if any(member not in names or names.index(row["name"]) <= names.index(member)
                   for member in members):
                errors.append(f"{row['name']}: must follow the {group} join")
            if all("phase" in g for g in gates) and members:
                if any(by_name[row["name"]]["phase"] <= by_name[member]["phase"]
                       for member in members if member in by_name):
                    errors.append(f"{row['name']}: phase must follow the {group} join")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--doc", type=Path, default=DOC)
    args = parser.parse_args(argv)
    try:
        table = read_table(args.doc)
        gates = read_record(args.record)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        print(f"cannot check workflow parity: {exc}")
        return 2
    errors = compare(table, gates)
    for error in errors:
        print(error)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
