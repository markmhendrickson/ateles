#!/usr/bin/env python3
"""Record one signed payment approval answer and inspect its observations.

Idempotency keys are ``payment-answer-<entity>-<UTC day>-<first 12 hex of
sha256(answer)>`` and ``payment-status-<entity>-<UTC day>-<first 12 hex of
sha256(status)>``. The answer correction is sent before the status correction.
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
        raise RuntimeError(f"{operation} failed")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{operation} returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"{operation} returned an invalid response")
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
        total = page.get("total")
        if total is None:
            return observations
        if not isinstance(total, int) or total < len(observations):
            raise RuntimeError("observation read returned an invalid total")
        if len(observations) == total:
            return observations
        if not rows:
            raise RuntimeError("observation read stopped before all rows arrived")


def _print_observations(observations: list[dict]) -> None:
    for field in ("operator_answer", "status"):
        candidates = [
            row
            for row in observations
            if isinstance(row.get("fields"), dict) and field in row["fields"]
        ]
        latest = (
            max(
                enumerate(candidates),
                key=lambda pair: (
                    pair[1].get("observed_at") or pair[1].get("created_at") or "",
                    pair[0],
                ),
            )[1]
            if candidates
            else None
        )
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
        for field, value, prefix in (
            ("operator_answer", args.answer, "payment-answer"),
            ("status", args.status, "payment-status"),
        ):
            digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
            _request(
                runner,
                base_url,
                "correct",
                {
                    "entity_id": args.entity_id,
                    "fields": {field: value},
                    "idempotency_key": f"{prefix}-{args.entity_id}-{day}-{digest}",
                },
                process_env,
                signed=True,
            )
        observations = _read_observations(
            runner, base_url, args.entity_id, process_env
        )
        _print_observations(observations)
    except (OSError, RuntimeError) as exc:
        print(f"Refusing: {exc}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
