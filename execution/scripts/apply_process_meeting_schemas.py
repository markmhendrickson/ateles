#!/usr/bin/env python3
"""Register and read back the two versioned process-meeting schemas.

Dry run prints only the declared shape. ``--apply`` requires the configured
Neotoma instance and refuses a conflicting existing registration. It never
prints record values or credentials.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from lib.capabilities import neotoma_http  # noqa: E402

SCHEMA_DIR = _ROOT / "execution" / "schemas"
TYPES = ("transcription_profile", "meeting_topic_read")
Requester = Callable[[str, str, dict[str, Any] | None], Any]


def load_definition(entity_type: str) -> dict[str, Any]:
    definition = json.loads((SCHEMA_DIR / f"{entity_type}.json").read_text())
    if definition["entity_type"] != entity_type:
        raise ValueError(f"{entity_type}: definition has a different entity type")
    fields = definition["schema_definition"]["fields"]
    policies = definition["reducer_config"]["merge_policies"]
    if set(fields) != set(policies) or any(
        policy != {"strategy": "last_write"} for policy in policies.values()
    ):
        raise ValueError(f"{entity_type}: every field must have a replacement policy")
    return definition


def fetch(request: Requester, entity_type: str) -> dict[str, Any] | None:
    try:
        result = request("GET", f"/schemas/{entity_type}", None)
    except neotoma_http.NeotomaRequestError as exc:
        if exc.status == 404:
            return None
        raise
    if not isinstance(result, dict):
        raise ValueError(f"{entity_type}: unreadable schema response")
    if "schema" in result:
        result = result["schema"]
    if not isinstance(result, dict) or not isinstance(result.get("schema_definition"), dict):
        raise ValueError(f"{entity_type}: unreadable schema definition")
    return result


def mismatches(live: dict[str, Any], wanted: dict[str, Any]) -> list[str]:
    problems = []
    if live.get("entity_type") != wanted["entity_type"]:
        problems.append("entity type")
    if live.get("schema_version") != wanted["schema_version"]:
        problems.append("schema version")
    if live.get("active") is not True:
        problems.append("active status")
    actual = live["schema_definition"]
    expected = wanted["schema_definition"]
    if "identity_opt_out" in actual:
        problems.append("identity opt-out")
    for key in ("canonical_name_fields", "canonical_name_strict"):
        if actual.get(key) != expected[key]:
            problems.append(key)
    actual_fields = actual.get("fields")
    if not isinstance(actual_fields, dict) or set(actual_fields) != set(expected["fields"]):
        problems.append("field names")
    else:
        for name, spec in expected["fields"].items():
            if not isinstance(actual_fields[name], dict) or any(
                actual_fields[name].get(key) != spec[key] for key in ("type", "required")
            ):
                problems.append(f"field {name} type or required flag")
    if live.get("reducer_config") != wanted["reducer_config"]:
        problems.append("reducer policies")
    return problems


def apply(request: Requester) -> int:
    # Inspect both types before registering either one.
    definitions = {name: load_definition(name) for name in TYPES}
    live = {name: fetch(request, name) for name in TYPES}
    for name in TYPES:
        if live[name] is not None:
            problems = mismatches(live[name], definitions[name])
            if problems:
                print(f"REFUSED {name}: existing schema differs in {', '.join(problems)}", file=sys.stderr)
                return 1
    for name in TYPES:
        if live[name] is None:
            definition = definitions[name]
            request("POST", "/register_schema", {**definition, "user_specific": False, "activate": True})
        read_back = fetch(request, name)
        if read_back is None:
            print(f"READ-BACK FAILED {name}: no schema", file=sys.stderr)
            return 1
        problems = mismatches(read_back, definitions[name])
        if problems:
            print(f"READ-BACK FAILED {name}: {', '.join(problems)}", file=sys.stderr)
            return 1
        print(f"verified {name} v{definitions[name]['schema_version']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="register missing types and verify by readback")
    args = parser.parse_args(argv)
    try:
        definitions = {name: load_definition(name) for name in TYPES}
    except (OSError, ValueError, KeyError) as exc:
        print(f"Invalid local schema: {exc}", file=sys.stderr)
        return 2
    if not args.apply:
        for name, definition in definitions.items():
            print(f"{name} v{definition['schema_version']}: {', '.join(definition['schema_definition']['fields'])}")
        return 0
    try:
        neotoma_http.base_url()
        neotoma_http.bearer_token()
        return apply(neotoma_http.request_json)
    except (neotoma_http.NeotomaConfigError, neotoma_http.NeotomaRequestError, ValueError) as exc:
        print(f"Schema registration failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
