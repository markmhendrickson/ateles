#!/usr/bin/env python3
"""Record one signed payment approval answer and inspect its observations.

Each idempotency key binds the entity, UTC day, answer, status, field, and the
record's version immediately before that write. The answer correction is sent
before the status, so the status key binds the version that the answer produced.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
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


class VersionConflict(RequestFailure):
    """The server refused a correction against a changed record."""


VERSION_PATTERN = re.compile(r"[a-f0-9]{64}\Z")
STATUSES = ("awaiting_operator", "approved", "rejected")
REPAIR = (
    "Nothing is retried automatically, and this script will not send a second "
    "answer. Any repair is the operator's, with the current resolution script "
    "(answer.sh)."
)
USAGE = (
    "The answer is one argument, so put it in quotes when it has spaces: "
    "payment_answer.py <entity id> 'yes <handler>' approved, or "
    "payment_answer.py <entity id> 'no, wrong session' rejected."
)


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
    path: bool = False,
) -> dict:
    argv = ["neotoma", "--base-url", base_url, "--api-only", "request"]
    if signed:
        argv.append("--aauth")
    argv.extend(
        ["--operation", operation, "--path" if path else "--body", json.dumps(body)]
    )
    try:
        result = runner(argv, env=env, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise RequestFailure(f"{operation} timed out after 60 seconds") from exc
    if result.returncode != 0:
        if "ERR_FIELD_VERSION_CONFLICT" in (result.stderr or ""):
            raise VersionConflict(f"{operation} refused a changed record")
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
            fields = row.get("fields")
            if not isinstance(fields, dict) or row.get("entity_id") != entity_id:
                raise PaymentAnswerError("observation read returned invalid fields or another record")
            if (
                fields.get("status", STATUSES[0]) not in STATUSES
                or not isinstance(fields.get("operator_answer", ""), (str, type(None)))
                or not isinstance(fields.get("handler", ""), str)
            ):
                raise PaymentAnswerError("observation read returned an invalid status, answer or handler")
            for name in ("observed_at", "created_at"):
                _observation_time(row.get(name))
            if "provenance" not in row or (
                row["provenance"] is not None
                and not isinstance(row["provenance"], dict)
            ):
                raise PaymentAnswerError("observation read returned invalid provenance")
            seen_ids.add(row_id)
        observations.extend(rows)
        if len(rows) < 100:
            return observations
    raise PaymentAnswerError("observation read exceeded 50 pages")


def _observation_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise PaymentAnswerError("observation read returned an invalid time")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PaymentAnswerError("observation read returned an invalid time") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise PaymentAnswerError("observation read returned a time without a time zone")
    return parsed


def _latest(observations: list[dict], field: str) -> dict | None:
    candidates = [row for row in observations if field in row["fields"]]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda row: (
            _observation_time(row["observed_at"]),
            _observation_time(row["created_at"]),
            row["id"],
        ),
    )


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
        description="Record a signed payment approval answer. " + USAGE
    )
    parser.add_argument("entity_id")
    parser.add_argument("answer")
    parser.add_argument("status")
    try:
        args = parser.parse_args(argv)
    except ValueError as exc:
        print(f"Refusing: {exc}. Nothing was written. {USAGE}", file=sys.stderr)
        return 1
    if not args.entity_id.startswith("ent_") or len(args.entity_id) <= 4:
        print(
            "Refusing: entity_id must start with ent_ and have an identifier. Nothing was written.",
            file=sys.stderr,
        )
        return 1
    if args.status not in ("approved", "rejected"):
        print(f"Refusing: status must be approved or rejected. Nothing was written. {USAGE}", file=sys.stderr)
        return 1
    config = os.environ if environ is None else environ
    for name in REQUIRED_ENV:
        if not config.get(name):
            print(f"Refusing: {name} is required. Nothing was written.", file=sys.stderr)
            return 1
    # A blank or padded value would only show up as a failed read-back, after both writes.
    for name in (*REQUIRED_ENV, "MONEDULA_PAYMENT_APPROVER_JKT"):
        value = config.get(name)
        if value is not None and (not value or value != value.strip()):
            print(
                f"Refusing: {name} is blank or has spaces around it. Nothing was written.",
                file=sys.stderr,
            )
            return 1

    if not config["NEOTOMA_BASE_URL"].startswith("https://"):
        print("Refusing: NEOTOMA_BASE_URL must be an https address. Nothing was written.", file=sys.stderr)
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
            "getEntityById",
            {"id": args.entity_id},
            process_env,
            signed=False,
            path=True,
        )
        snapshot = record.get("snapshot")
        if (
            record.get("entity_id") != args.entity_id
            or record.get("entity_type") != "payment_approval"
            or not isinstance(snapshot, dict)
            or snapshot.get("status") != "awaiting_operator"
        ):
            raise PaymentAnswerError("record must be this payment_approval, awaiting_operator")
        if snapshot.get("operator_answer") not in (None, ""):
            raise PaymentAnswerError(f"the record already has an answer. {REPAIR}")
        version = record.get("entity_version")
        if not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version):
            raise PaymentAnswerError("record has no valid entity version")
        handler = snapshot.get("handler")
        if not isinstance(handler, str) or not handler:
            raise PaymentAnswerError("record is missing handler")
        if handler != handler.strip().lower():
            raise PaymentAnswerError("record handler is not canonical")
        accepted = (f"attended {handler}", f"yes {handler}")
        normalized = args.answer.strip().lower()
        reason = args.answer[3:]
        rejection = args.answer.lower() == "no" or (
            len(args.answer) >= 4
            and args.answer[:2].lower() == "no"
            and (
                args.answer[2] == " "
                or unicodedata.category(args.answer[2]).startswith("P")
            )
            and any(char.isalnum() for char in reason)
        )
        if "\n" in args.answer or "\r" in args.answer or (
            args.status == "approved" and normalized not in accepted
        ) or (
            args.status == "rejected" and not rejection
        ):
            raise PaymentAnswerError(
                "answer and status disagree; accepted forms: "
                f"{accepted[0]!r}, {accepted[1]!r} for approved; "
                "'no' or 'no' followed by a reason, e.g. 'no, wrong session', for rejected"
            )
        before = _read_observations(runner, base_url, args.entity_id, process_env)
        if any(row["fields"].get("operator_answer") not in (None, "") for row in before):
            raise PaymentAnswerError(f"the record already has an answer. {REPAIR}")
        newest = _latest(before, "status")
        if newest is None or newest["fields"]["status"] != "awaiting_operator":
            raise PaymentAnswerError("the observations do not show a record awaiting an answer")
        for field, value, prefix in (
            ("operator_answer", args.answer, "payment-answer"),
            ("status", args.status, "payment-status"),
        ):
            # The server changes the version with every observation it stores, so a key
            # holds the exact record state this write is allowed to change.
            key_material = json.dumps(
                [args.entity_id, day, args.answer, args.status, version, field],
                separators=(",", ":"),
            )
            digest = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:12]
            write_results[field] = "unknown result"
            try:
                response = _request(
                    runner,
                    base_url,
                    "correct",
                    {
                        "entity_id": args.entity_id,
                        "entity_type": "payment_approval",
                        "field": field,
                        "value": value,
                        "idempotency_key": f"{prefix}-{args.entity_id}-{day}-{digest}",
                        "expected_version": version,
                    },
                    process_env,
                    signed=True,
                )
            except VersionConflict:
                write_results[field] = "refused"
                raise
            write_results[field] = "succeeded"
            if field == "operator_answer":
                version = response.get("entity_version")
                if not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version):
                    raise PaymentAnswerError("answer response has no valid entity version")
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
        if isinstance(exc, VersionConflict) and write_results["operator_answer"] == "refused":
            print(
                "Refusing: the record changed after it was read. Nothing was written.",
                file=sys.stderr,
            )
            return 1
        if all(result in ("not sent", "refused") for result in write_results.values()):
            print(f"Refusing: {detail.rstrip('.')}. Nothing was written.", file=sys.stderr)
            return 1
        plain = ""
        if write_results["operator_answer"] == "succeeded" and write_results["status"] in (
            "not sent",
            "refused",
        ):
            plain = "The answer was recorded. The status was not. "
        print(
            f"NOT CONFIRMED: {plain}{detail}; "
            f"operator_answer write {write_results['operator_answer']}; "
            f"status write {write_results['status']}. "
            f"Read the record before doing anything else. {REPAIR}",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
