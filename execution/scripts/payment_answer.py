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
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lib.daemon_runtime.neotoma_signed import TRUSTED_ATTRIBUTION_TIERS  # noqa: E402

REQUIRED_ENV = (
    "ATELES_PAYMENT_APPROVER_JWK_PATH",
    "ATELES_PAYMENT_APPROVER_SUB",
    "ATELES_PAYMENT_APPROVER_ISS",
    "NEOTOMA_BASE_URL",
    "NEOTOMA_BEARER_TOKEN",
)

Runner = Callable[..., subprocess.CompletedProcess[str]]


class PaymentAnswerError(RuntimeError):
    """An expected refusal or unconfirmed result with safe diagnostic text."""


class RequestFailure(PaymentAnswerError):
    """A request did not return a confirmed response."""


class RefusingArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _run(
    argv: list[str], *, env: dict[str, str], timeout: int
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, env=env, capture_output=True, text=True, check=False, timeout=timeout
    )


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
    try:
        result = runner(argv, env=env, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise RequestFailure(f"{operation} timed out after 60 seconds") from exc
    if result.returncode != 0:
        raise RequestFailure(f"{operation} returned exit code {result.returncode}")
    try:
        payload = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise PaymentAnswerError(
            f"{operation} returned invalid JSON with exit code 0"
        ) from exc
    if not isinstance(payload, dict):
        raise PaymentAnswerError(f"{operation} returned an invalid response with exit code 0")
    return payload


def _read_observations(
    runner: Runner, base_url: str, entity_id: str, env: dict[str, str]
) -> list[dict]:
    observations: list[dict] = []
    seen_ids: set[str] = set()
    for _ in range(50):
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
            raise PaymentAnswerError("observation read returned an invalid response")
        for row in rows:
            row_id = row.get("id")
            if not isinstance(row_id, str) or not row_id or row_id in seen_ids:
                raise PaymentAnswerError("observation read repeated or omitted an id")
            seen_ids.add(row_id)
        observations.extend(rows)
        if len(rows) < 100:
            return observations
    raise PaymentAnswerError("observation read exceeded 50 pages")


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
    observations: list[dict], expected: dict[str, str], sub: str, expected_jkt: str | None
) -> None:
    for field, value in expected.items():
        row = _latest(observations, field)
        if row is None or row["fields"][field] != value:
            raise PaymentAnswerError(f"observation read did not confirm {field} value")
        provenance = row.get("provenance")
        if not isinstance(provenance, dict) or provenance.get("agent_sub") != sub:
            raise PaymentAnswerError(f"observation read did not confirm {field} writer")
        tier = provenance.get("attribution_tier")
        if not isinstance(tier, str) or tier not in TRUSTED_ATTRIBUTION_TIERS:
            raise PaymentAnswerError(f"observation read did not confirm {field} attribution tier")
        thumbprint = provenance.get("agent_thumbprint")
        if not isinstance(thumbprint, str) or not thumbprint.strip():
            raise PaymentAnswerError(f"observation read did not confirm {field} key thumbprint")
        if expected_jkt is not None and thumbprint != expected_jkt:
            raise PaymentAnswerError(f"observation read did not confirm {field} key thumbprint")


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
    parser = RefusingArgumentParser(
        description="Record a signed payment approval answer."
    )
    parser.add_argument("entity_id")
    parser.add_argument("answer")
    parser.add_argument("status")
    try:
        args = parser.parse_args(argv)
    except ValueError as exc:
        print(f"Refusing: {exc}. Nothing was written.", file=sys.stderr)
        return 1
    if not args.entity_id.startswith("ent_") or len(args.entity_id) <= 4:
        print(
            "Refusing: entity_id must start with ent_ and have an identifier. Nothing was written.",
            file=sys.stderr,
        )
        return 1
    if args.status not in ("approved", "rejected"):
        print("Refusing: status must be approved or rejected. Nothing was written.", file=sys.stderr)
        return 1
    config = os.environ if environ is None else environ
    for name in REQUIRED_ENV:
        if not config.get(name):
            print(f"Refusing: {name} is required. Nothing was written.", file=sys.stderr)
            return 1

    write_results = {"operator_answer": "not sent", "status": "not sent"}
    try:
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
            raise PaymentAnswerError("record must be a payment_approval awaiting_operator")
        handler = snapshot.get("handler")
        if not isinstance(handler, str) or not handler:
            raise PaymentAnswerError("record is missing handler")
        if handler != handler.strip().lower():
            raise PaymentAnswerError("record handler is not canonical")
        accepted = (f"attended {handler}", f"yes {handler}")
        normalized = args.answer.strip().lower()
        rejection = (
            args.answer.lower() == "no"
            or (
                len(args.answer) >= 3
                and args.answer[:2].lower() == "no"
                and (
                    args.answer[2] == " "
                    or unicodedata.category(args.answer[2]).startswith("P")
                )
            )
        )
        if "\n" in args.answer or "\r" in args.answer or (
            args.status == "approved" and normalized not in accepted
        ) or (
            args.status == "rejected" and not rejection
        ):
            raise PaymentAnswerError(
                "answer and status disagree; accepted forms: "
                f"{accepted[0]!r}, {accepted[1]!r} for approved; 'no' with optional reason for rejected"
            )
        before = _read_observations(runner, base_url, args.entity_id, process_env)
        latest = _latest(before)
        observation_id = latest.get("id") if latest is not None else None
        if not isinstance(observation_id, str) or not observation_id:
            raise PaymentAnswerError("record has no latest observation id")
        for field, value, prefix in (
            ("operator_answer", args.answer, "payment-answer"),
            ("status", args.status, "payment-status"),
        ):
            key_material = json.dumps(
                [args.entity_id, day, args.answer, args.status, observation_id, field],
                separators=(",", ":"),
            )
            digest = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:12]
            write_results[field] = "unknown result"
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
            write_results[field] = "succeeded"
        observations = _read_observations(
            runner, base_url, args.entity_id, process_env
        )
        _verify_readback(
            observations,
            {"operator_answer": args.answer, "status": args.status},
            config["ATELES_PAYMENT_APPROVER_SUB"],
            config.get("MONEDULA_PAYMENT_APPROVER_JKT"),
        )
        _print_observations(observations)
        if not config.get("MONEDULA_PAYMENT_APPROVER_JKT"):
            print("Key thumbprint was not compared with MONEDULA_PAYMENT_APPROVER_JKT.")
    except BaseException as exc:
        detail = str(exc) if isinstance(exc, PaymentAnswerError) else type(exc).__name__
        if write_results["operator_answer"] == "not sent":
            print(f"Refusing: {detail}. Nothing was written.", file=sys.stderr)
            return 1
        print(
            f"NOT CONFIRMED: {detail}; operator_answer write {write_results['operator_answer']}; "
            f"status write {write_results['status']}. Read the record before doing anything else.",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
