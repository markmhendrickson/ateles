"""Offline contract tests for the payment answer CLI."""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from subprocess import CompletedProcess

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import payment_answer  # noqa: E402
from lib.daemon_runtime.neotoma_signed import TRUSTED_ATTRIBUTION_TIERS


# Neotoma openapi.yaml, operationId: correct, commit 160aa270134e3b55e03fe313641254d9e10fe7b5.
CORRECT_REQUEST_SCHEMA = json.loads('''{"type":"object","additionalProperties":false,"required":["entity_id","entity_type","field","value","idempotency_key"],"properties":{"entity_id":{"type":"string"},"entity_type":{"type":"string"},"field":{"type":"string"},"value":{},"idempotency_key":{"type":"string"},"user_id":{"type":"string"},"expected_version":{"type":"string"},"overwrite":{"type":"boolean"}}}''')
TEST_JKT = "synthetic-thumbprint"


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
        self.fail_write_number = None
        self.fail_readback = False
        self.timeout_write_number = None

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
                else {
                    "agent_sub": sub,
                    "attribution_tier": "software",
                    "agent_thumbprint": TEST_JKT,
                }
            ),
        }

    def __call__(self, argv, *, env, timeout=None):
        assert timeout == 60
        operation = argv[argv.index("--operation") + 1]
        body = json.loads(argv[-1])
        self.calls.append((operation, body, argv, env))
        if operation == self.fail_operation:
            return CompletedProcess(
                argv, 17, "synthetic-secret-token", "synthetic-key-path"
            )
        if operation == "correct" and self.timeout_write_number == len(self.writes) + 1:
            from subprocess import TimeoutExpired

            raise TimeoutExpired(argv, timeout)
        if operation == "correct" and self.fail_write_number == len(self.writes) + 1:
            return CompletedProcess(argv, 17, "", "")
        if operation == "listObservationsForEntity" and self.fail_readback and self.writes:
            return CompletedProcess(argv, 17, "", "")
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
            assert set(CORRECT_REQUEST_SCHEMA["required"]) <= set(body)
            assert set(body) <= set(CORRECT_REQUEST_SCHEMA["properties"])
            for key, spec in CORRECT_REQUEST_SCHEMA["properties"].items():
                if key in body and spec.get("type") == "string":
                    assert isinstance(body[key], str)
                if key in body and spec.get("type") == "boolean":
                    assert isinstance(body[key], bool)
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
        == 1
    )
    assert (
        payment_answer.main(
            ["bad", "yes", "approved"], runner=fake, environ=configured_env()
        )
        == 1
    )
    for name in configured_env():
        env = configured_env()
        del env[name]
        assert (
            payment_answer.main(
                ["ent_123", "yes", "approved"], runner=fake, environ=env
            )
            == 1
        )
        assert name in capsys.readouterr().err
    assert not fake.calls


def test_missing_cli_argument_refuses_before_write(capsys):
    fake = FakeNeotoma()
    assert payment_answer.main(["ent_123"], runner=fake, environ=configured_env()) == 1
    assert "Nothing was written" in capsys.readouterr().err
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
        assert set(CORRECT_REQUEST_SCHEMA["required"]) <= set(body)
        assert set(body) <= set(CORRECT_REQUEST_SCHEMA["properties"])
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


@pytest.mark.parametrize(
    "answer,status,accepted",
    [
        ("attended session", "approved", True),
        ("YES SESSION", "approved", True),
        ("no", "rejected", True),
        ("NO, wrong session, don't pay", "rejected", True),
        ("No wrong session", "rejected", True),
        ("no!", "rejected", True),
        ("not this one", "rejected", False),
        ("nobody", "rejected", False),
        ("", "rejected", False),
        ("no\nwrong session", "rejected", False),
        ("yes session\n", "approved", False),
        ("yes", "approved", False),
        ("no", "approved", False),
        ("attended session", "rejected", False),
        ("yes other", "approved", False),
    ],
)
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
        ("NO, wrong session, don't pay", "rejected", set()),
        ("No wrong session", "rejected", set()),
        ("no!", "rejected", set()),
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
    assert invoke(fake) == 3
    assert len(fake.writes) == 2


@pytest.mark.parametrize("failed_write,expected", [(1, "operator_answer"), (2, "status")])
def test_write_failure_reports_partial_state(failed_write, expected, capsys):
    fake = FakeNeotoma()
    fake.fail_write_number = failed_write
    assert invoke(fake) == 3
    error = capsys.readouterr().err
    assert "NOT CONFIRMED" in error
    assert expected in error
    assert "Read the record before doing anything else" in error
    assert f"{expected} write unknown result" in error
    assert "write failed" not in error


@pytest.mark.parametrize(
    "stage", ["first_read", "write_one", "write_two", "readback"]
)
@pytest.mark.parametrize(
    "error_type", [UnicodeDecodeError, KeyboardInterrupt, OSError, RuntimeError]
)
def test_unexpected_error_preserves_write_state(stage, error_type, capsys):
    fake = FakeNeotoma()

    def interrupted_runner(argv, *, env, timeout=None):
        operation = argv[argv.index("--operation") + 1]
        if operation == "correct":
            current_stage = "write_two" if fake.writes else "write_one"
        elif operation == "listObservationsForEntity":
            current_stage = "readback" if fake.writes else "first_read"
        else:
            current_stage = None
        if current_stage == stage:
            if error_type is UnicodeDecodeError:
                raise UnicodeDecodeError(
                    "utf-8", b"\xff", 0, 1, "synthetic-secret-token"
                )
            raise error_type("synthetic-secret-token")
        return fake(argv, env=env, timeout=timeout)

    assert invoke(interrupted_runner) == (1 if stage == "first_read" else 3)
    error = capsys.readouterr().err
    assert error_type.__name__ in error
    assert "synthetic-secret-token" not in error
    assert "Traceback" not in error
    if stage == "first_read":
        assert "Nothing was written" in error
        assert not fake.writes
    else:
        assert "NOT CONFIRMED" in error
        answer_result = "unknown result" if stage == "write_one" else "succeeded"
        status_result = {
            "write_one": "not sent",
            "write_two": "unknown result",
            "readback": "succeeded",
        }[stage]
        assert f"operator_answer write {answer_result}" in error
        assert f"status write {status_result}" in error
        assert "Read the record before doing anything else" in error


def test_prewrite_failure_reports_nothing_written(capsys):
    fake = FakeNeotoma(status="approved")
    assert invoke(fake) == 1
    assert "Nothing was written" in capsys.readouterr().err


def test_readback_failure_reports_both_writes_unknown(capsys):
    fake = FakeNeotoma()
    fake.fail_readback = True
    assert invoke(fake) == 3
    assert len(fake.writes) == 2
    assert "NOT CONFIRMED" in capsys.readouterr().err


def test_write_timeout_reports_unknown(capsys):
    fake = FakeNeotoma()
    fake.timeout_write_number = 1
    assert invoke(fake) == 3
    assert "unknown" in capsys.readouterr().err


@pytest.mark.parametrize(
    "tier,jkt,accepted",
    [
        ("software", TEST_JKT, True),
        ("hardware", TEST_JKT, True),
        ("operator_attested", TEST_JKT, True),
        ("signed", TEST_JKT, False),
        ([], TEST_JKT, False),
        ("software", "", False),
        ("software", "different-thumbprint", False),
    ],
)
def test_readback_signature(tier, jkt, accepted, capsys):
    if isinstance(tier, str) and tier != "signed":
        assert tier in TRUSTED_ATTRIBUTION_TIERS
    fake = FakeNeotoma()

    def signed_row(row_id, field, value):
        row = fake.row(row_id, {field: value}, "synthetic-sub")
        row["provenance"].update(attribution_tier=tier, agent_thumbprint=jkt)
        return row

    fake.override_readback = [
        fake.observations[0],
        signed_row("write-1", "operator_answer", "attended session"),
        signed_row("write-2", "status", "approved"),
    ]
    env = configured_env()
    env["MONEDULA_PAYMENT_APPROVER_JKT"] = TEST_JKT
    result = payment_answer.main(
        ["ent_123", "attended session", "approved"],
        runner=fake,
        environ=env,
        now=datetime(2026, 12, 27, tzinfo=timezone.utc),
    )
    assert (result == 0) == accepted
    if not accepted:
        assert "NOT CONFIRMED" in capsys.readouterr().err


def test_unconfigured_key_comparison_is_reported(capsys):
    assert invoke(FakeNeotoma()) == 0
    assert "key thumbprint was not compared" in capsys.readouterr().out.lower()


def test_observation_pagination_refuses_repeated_id_and_excess_pages():
    for repeated in (True, False):

        class EndlessPages(FakeNeotoma):
            def __call__(self, argv, *, env, timeout=None):
                if "listObservationsForEntity" in argv:
                    offset = json.loads(argv[-1])["offset"]
                    rows = [
                        self.row(f"page-{0 if repeated else offset + n}", {}, None)
                        for n in range(100)
                    ]
                    return CompletedProcess(argv, 0, json.dumps({"observations": rows}), "")
                return super().__call__(argv, env=env, timeout=timeout)

        fake = EndlessPages()
        assert invoke(fake) == 1
        assert not fake.writes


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
    assert invoke(fake) == (3 if operation == "correct" else 1)
    result = capsys.readouterr()
    assert operation in result.err
    assert "17" in result.err
    assert "synthetic-secret-token" not in result.out + result.err
    assert "synthetic-key-path" not in result.out + result.err
