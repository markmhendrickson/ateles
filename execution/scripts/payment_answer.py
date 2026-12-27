#!/usr/bin/env python3
"""Record one signed payment approval answer and inspect its observations.

Both idempotency keys bind the entity, UTC day, answer, status, and latest
pre-write observation id. The answer correction is sent before the status.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from typing import Callable, Mapping

REQUIRED_ENV = (
    "ATELES_PAYMENT_APPROVER_JWK_PATH",
    "ATELES_PAYMENT_APPROVER_SUB",
    "ATELES_PAYMENT_APPROVER_ISS",
    "NEOTOMA_BASE_URL",
    "NEOTOMA_BEARER_TOKEN",
)

Runner = Callable[..., subprocess.CompletedProcess[str]]


def _run(argv: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, env=env, capture_output=True, text=True, check=False)


def _request(
    runner: Runner,
    base_url: str,
    operation: str,
    body: dict,
    env: dict[str, str],
    *,
    signed: bool,
) -> dict:
    argv = ["neotoma", "--base-url", base_url, "--api-only", "request"]
    if signed:
        argv.append("--aauth")
    argv.extend(["--operation", operation, "--body", json.dumps(body)])
    result = runner(argv, env=env)
    if result.returncode != 0:
        raise RuntimeError(f"{operation} failed with exit code {result.returncode}")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            f"{operation} returned invalid JSON with exit code 0"
        ) from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{operation} returned an invalid response with exit code 0")
    return payload


def _read_observations(
    runner: Runner, base_url: str, entity_id: str, env: dict[str, str]
) -> list[dict]:
    observations: list[dict] = []
    while True:
        page = _request(
            runner,
            base_url,
            "listObservationsForEntity",
            {"entity_id": entity_id, "limit": 100, "offset": len(observations)},
            env,
            signed=False,
        )
        rows = page.get("observations")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise RuntimeError("observation read returned an invalid response")
        observations.extend(rows)
        if len(rows) < 100:
            return observations


def _latest(observations: list[dict], field: str | None = None) -> dict | None:
    candidates = [
        (index, row)
        for index, row in enumerate(observations)
        if field is None
        or isinstance(row.get("fields"), dict)
        and field in row["fields"]
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda pair: (
            pair[1].get("observed_at") or pair[1].get("created_at") or "",
            pair[0],
        ),
    )[1]


def _verify_readback(
    observations: list[dict], expected: dict[str, str], sub: str
) -> None:
    for field, value in expected.items():
        row = _latest(observations, field)
        if row is None or row["fields"][field] != value:
            raise RuntimeError(f"observation read did not confirm {field} value")
        provenance = row.get("provenance")
        if not isinstance(provenance, dict) or provenance.get("agent_sub") != sub:
            raise RuntimeError(f"observation read did not confirm {field} writer")


def _print_observations(observations: list[dict]) -> None:
    for field in ("operator_answer", "status"):
        latest = _latest(observations, field)
        if latest is None:
            print(f"{field}: MISSING")
            continue
        provenance = latest.get("provenance")
        if not isinstance(provenance, dict):
            provenance = {}
        print(
            f"{field}: {latest['fields'][field]}; "
            f"agent_sub: {provenance.get('agent_sub', 'MISSING')}; "
            f"attribution_tier: {provenance.get('attribution_tier', 'MISSING')}"
        )


def main(
    argv: list[str] | None = None,
    *,
    runner: Runner = _run,
    environ: Mapping[str, str] | None = None,
    now: datetime | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description="Record a signed payment approval answer."
    )
    parser.add_argument("entity_id")
    parser.add_argument("answer")
    parser.add_argument("status")
    args = parser.parse_args(argv)
    if not args.entity_id.startswith("ent_") or len(args.entity_id) <= 4:
        print(
            "Refusing: entity_id must start with ent_ and have an identifier.",
            file=sys.stderr,
        )
        return 2
    if args.status not in ("approved", "rejected"):
        print("Refusing: status must be approved or rejected.", file=sys.stderr)
        return 2
    config = os.environ if environ is None else environ
    for name in REQUIRED_ENV:
        if not config.get(name):
            print(f"Refusing: {name} is required.", file=sys.stderr)
            return 2

    process_env = dict(config)
    process_env.update(
        {
            "NEOTOMA_AAUTH_PRIVATE_JWK_PATH": config[
                "ATELES_PAYMENT_APPROVER_JWK_PATH"
            ],
            "NEOTOMA_AAUTH_SUB": config["ATELES_PAYMENT_APPROVER_SUB"],
            "NEOTOMA_AAUTH_ISS": config["ATELES_PAYMENT_APPROVER_ISS"],
        }
    )
    day = (
        (now or datetime.now(timezone.utc)).astimezone(timezone.utc).date().isoformat()
    )
    base_url = config["NEOTOMA_BASE_URL"]
    try:
        record = _request(
            runner,
            base_url,
            "getEntitySnapshot",
            {"entity_id": args.entity_id},
            process_env,
            signed=False,
        )
        snapshot = record.get("snapshot")
        if (
            record.get("entity_type") != "payment_approval"
            or not isinstance(snapshot, dict)
            or snapshot.get("status") != "awaiting_operator"
        ):
            raise RuntimeError("record must be a payment_approval awaiting_operator")
        handler = snapshot.get("handler")
        if not isinstance(handler, str) or not handler:
            raise RuntimeError("record is missing handler")
        if handler != handler.strip().lower():
            raise RuntimeError("record handler is not canonical")
        accepted = (f"attended {handler}", f"yes {handler}")
        normalized = args.answer.strip().lower()
        if (args.status == "approved" and normalized not in accepted) or (
            args.status == "rejected" and normalized != "no"
        ):
            raise RuntimeError(
                "answer and status disagree; accepted forms: "
                f"{accepted[0]!r}, {accepted[1]!r} for approved; 'no' for rejected"
            )
        before = _read_observations(runner, base_url, args.entity_id, process_env)
        latest = _latest(before)
        observation_id = latest.get("id") if latest is not None else None
        if not isinstance(observation_id, str) or not observation_id:
            raise RuntimeError("record has no latest observation id")
        for field, value, prefix in (
            ("operator_answer", args.answer, "payment-answer"),
            ("status", args.status, "payment-status"),
        ):
            key_material = json.dumps(
                [args.entity_id, day, args.answer, args.status, observation_id, field],
                separators=(",", ":"),
            )
            digest = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:12]
            _request(
                runner,
                base_url,
                "correct",
                {
                    "entity_id": args.entity_id,
                    "entity_type": "payment_approval",
                    "field": field,
                    "value": value,
                    "idempotency_key": f"{prefix}-{args.entity_id}-{day}-{digest}",
                },
                process_env,
                signed=True,
            )
        observations = _read_observations(
            runner, base_url, args.entity_id, process_env
        )
        _verify_readback(
            observations,
            {"operator_answer": args.answer, "status": args.status},
            config["ATELES_PAYMENT_APPROVER_SUB"],
        )
        _print_observations(observations)
    except (OSError, RuntimeError) as exc:
        print(f"Refusing: {exc}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
