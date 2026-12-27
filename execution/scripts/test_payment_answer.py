"""Offline contract tests for the payment answer CLI."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from subprocess import CompletedProcess

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import payment_answer  # noqa: E402


def configured_env():
    return {
        "ATELES_PAYMENT_APPROVER_JWK_PATH": "synthetic-key-path",
        "ATELES_PAYMENT_APPROVER_SUB": "synthetic-sub",
        "ATELES_PAYMENT_APPROVER_ISS": "synthetic-issuer",
        "NEOTOMA_BASE_URL": "https://synthetic.invalid",
        "NEOTOMA_BEARER_TOKEN": "synthetic-secret-token",
    }


class FakeNeotoma:
    def __init__(
        self,
        *,
        entity_type="payment_approval",
        status="awaiting_operator",
        handler="session",
    ):
        self.snapshot = {
            "entity_type": entity_type,
            "snapshot": {"status": status, "handler": handler},
        }
        self.observations = [self.row("initial", {"status": status}, None)]
        self.calls = []
        self.writes = []
        self.override_readback = None
        self.fail_operation = None

    @staticmethod
    def row(row_id, fields, sub):
        return {
            "id": row_id,
            "observed_at": (
                f"2026-12-27T00:00:{int(row_id.split('-')[-1]):02d}Z"
                if row_id.startswith("write-")
                else "2026-12-26T00:00:00Z"
            ),
            "created_at": "2026-12-27T00:00:00Z",
            "fields": fields,
            "provenance": (
                None
                if sub is None
                else {"agent_sub": sub, "attribution_tier": "signed"}
            ),
        }

    def __call__(self, argv, *, env):
        operation = argv[argv.index("--operation") + 1]
        body = json.loads(argv[-1])
        self.calls.append((operation, body, argv, env))
        if operation == self.fail_operation:
            return CompletedProcess(
                argv, 17, "synthetic-secret-token", "synthetic-key-path"
            )
        if operation == "getEntitySnapshot":
            assert body == {"entity_id": "ent_123"}
            response = self.snapshot
        elif operation == "listObservationsForEntity":
            assert set(body) == {"entity_id", "limit", "offset"}
            rows = (
                self.override_readback
                if self.override_readback is not None and self.writes
                else self.observations
            )
            response = {
                "observations": rows[body["offset"] : body["offset"] + body["limit"]]
            }
        elif operation == "correct":
            if set(body) != {
                "entity_id", "entity_type", "field", "value", "idempotency_key"
            }:
                return CompletedProcess(argv, 17, "invalid body", "")
            assert body["entity_id"] == "ent_123"
            assert body["entity_type"] == "payment_approval"
            self.writes.append(body)
            self.observations.append(
                self.row(
                    f"write-{len(self.writes)}",
                    {body["field"]: body["value"]},
                    env["NEOTOMA_AAUTH_SUB"],
                )
            )
            response = {}
        else:
            raise AssertionError(operation)
        return CompletedProcess(argv, 0, json.dumps(response), "")


def invoke(fake, answer="attended session", status="approved"):
    return payment_answer.main(
        ["ent_123", answer, status],
        runner=fake,
        environ=configured_env(),
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )


def test_invalid_input_and_missing_configuration_make_no_calls(capsys):
    fake = FakeNeotoma()
    assert (
        payment_answer.main(
            ["ent_123", "yes", "pending"], runner=fake, environ=configured_env()
        )
        == 2
    )
    assert (
        payment_answer.main(
            ["bad", "yes", "approved"], runner=fake, environ=configured_env()
        )
        == 2
    )
    for name in configured_env():
        env = configured_env()
        del env[name]
        assert (
            payment_answer.main(
                ["ent_123", "yes", "approved"], runner=fake, environ=env
            )
            == 2
        )
        assert name in capsys.readouterr().err
    assert not fake.calls


def test_correct_body_order_identity_and_literal_answer():
    fake = FakeNeotoma()
    assert invoke(fake, "  YES SESSION  ") == 0
    assert [call[0] for call in fake.calls if call[0] == "correct"] == [
        "correct", "correct"
    ]
    assert fake.writes[0]["field"] == "operator_answer"
    assert fake.writes[0]["value"] == "  YES SESSION  "
    assert fake.writes[1]["field"] == "status"
    assert fake.writes[1]["value"] == "approved"
    for body in fake.writes:
        assert set(body) == {
            "entity_id", "entity_type", "field", "value", "idempotency_key"
        }
    for operation, _, argv, env in fake.calls:
        assert argv[:3] == ["neotoma", "--base-url", "https://synthetic.invalid"]
        assert ("--aauth" in argv) == (operation == "correct")
        assert env["NEOTOMA_AAUTH_SUB"] == "synthetic-sub"
        assert env["NEOTOMA_AAUTH_ISS"] == "synthetic-issuer"


@pytest.mark.parametrize(
    "entity_type,status,handler",
    [
        ("other", "awaiting_operator", "session"),
        ("payment_approval", "approved", "session"),
        ("payment_approval", "awaiting_operator", None),
        ("payment_approval", "awaiting_operator", "Session"),
    ],
)
def test_record_guard_refuses_without_writes(entity_type, status, handler):
    fake = FakeNeotoma(entity_type=entity_type, status=status, handler=handler)
    assert invoke(fake) == 1
    assert fake.calls[0][0] == "getEntitySnapshot"
    assert not fake.writes


@pytest.mark.parametrize("answer,status,accepted", [
    ("attended session", "approved", True),
    ("YES SESSION", "approved", True),
    ("no", "rejected", True),
    ("yes", "approved", False),
    ("no", "approved", False),
    ("attended session", "rejected", False),
    ("yes other", "approved", False),
])
def test_answer_status_agreement(answer, status, accepted, capsys):
    fake = FakeNeotoma()
    assert (invoke(fake, answer, status) == 0) == accepted
    if not accepted:
        assert not fake.writes
        error = capsys.readouterr().err
        assert "attended session" in error
        assert "yes session" in error
        assert "no" in error


def test_accepted_forms_agree_with_real_parser():
    sys.path.insert(
        0, str(Path(__file__).resolve().parents[1] / "daemons" / "monedula")
    )
    import monedula

    for answer, status, expected in (
        ("attended session", "approved", {"session"}),
        ("YES SESSION", "approved", {"session"}),
        ("no", "rejected", set()),
    ):
        fake = FakeNeotoma()
        assert invoke(fake, answer, status) == 0
        assert monedula._parse_reply(answer, ["session"]) == expected


def test_keys_include_answer_status_and_latest_prewrite_observation():
    keys = []
    for answer, status, observation_id in (
        ("attended session", "approved", "initial"),
        ("yes session", "approved", "initial"),
        ("attended session", "approved", "initial"),
        ("no", "rejected", "changed"),
        ("attended session", "approved", "changed-again"),
        ("attended session", "approved", "changed-again"),
    ):
        fake = FakeNeotoma()
        fake.observations[0]["id"] = observation_id
        assert invoke(fake, answer, status) == 0
        keys.append(tuple(body["idempotency_key"] for body in fake.writes))
    assert keys[0] != keys[1]
    assert keys[0] == keys[2]
    assert len(set((keys[0], keys[3], keys[4]))) == 3
    assert keys[4] == keys[5]
    assert keys[0][0] != keys[0][1]


@pytest.mark.parametrize(
    "field,fault",
    [
        (field, fault)
        for field in ("operator_answer", "status")
        for fault in ("wrong_value", "wrong_writer", "null_provenance", "missing_field")
    ],
)
def test_readback_refuses_each_field_failure(field, fault):
    fake = FakeNeotoma()
    answer_row = fake.row(
        "write-1", {"operator_answer": "attended session"}, "synthetic-sub"
    )
    status_row = fake.row("write-2", {"status": "approved"}, "synthetic-sub")
    target = answer_row if field == "operator_answer" else status_row
    if fault == "wrong_value":
        target["fields"][field] = "wrong"
    elif fault == "wrong_writer":
        target["provenance"]["agent_sub"] = "other"
    elif fault == "null_provenance":
        target["provenance"] = None
    else:
        target["fields"] = {}
    fake.override_readback = [fake.observations[0], answer_row, status_row]
    assert invoke(fake) == 1
    assert len(fake.writes) == 2


def test_readback_fetches_all_pages_without_total():
    fake = FakeNeotoma()
    fake.observations = [
        fake.row(f"old-{n}", {"status": "awaiting_operator"}, None)
        for n in range(101)
    ]
    assert invoke(fake) == 0
    offsets = [
        body["offset"]
        for operation, body, _, _ in fake.calls
        if operation == "listObservationsForEntity"
    ]
    assert offsets == [0, 100, 0, 100]


@pytest.mark.parametrize(
    "operation", ["getEntitySnapshot", "listObservationsForEntity", "correct"]
)
def test_failure_reports_operation_and_exit_code_without_output(operation, capsys):
    fake = FakeNeotoma()
    fake.fail_operation = operation
    assert invoke(fake) == 1
    result = capsys.readouterr()
    assert operation in result.err
    assert "17" in result.err
    assert "synthetic-secret-token" not in result.out + result.err
    assert "synthetic-key-path" not in result.out + result.err
