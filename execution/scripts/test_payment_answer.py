"""Offline contract tests for the payment answer CLI."""

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from subprocess import CompletedProcess

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import payment_answer  # noqa: E402
from lib.daemon_runtime.neotoma_signed import TRUSTED_ATTRIBUTION_TIERS


# Neotoma openapi.yaml, operationId: correct, commit 7666e64b6b446b673a56cf107576b2b276de5344.
CORRECT_REQUEST_SCHEMA = json.loads('''{"type":"object","additionalProperties":false,"required":["entity_id","entity_type","field","value","idempotency_key"],"properties":{"entity_id":{"type":"string"},"entity_type":{"type":"string"},"field":{"type":"string"},"value":{},"idempotency_key":{"type":"string"},"user_id":{"type":"string"},"expected_version":{"type":"string"},"overwrite":{"type":"boolean"}}}''')
# All that this script may send, out of the fields defined above.
CORRECT_FIELDS = {"entity_id", "entity_type", "field", "value", "idempotency_key", "expected_version"}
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
            "entity_id": "ent_123",
            "entity_type": entity_type,
            "snapshot": {"status": status, "handler": handler},
        }
        self.version_number = 0
        self.snapshot["entity_version"] = self.version
        self.observations = [self.row("initial", {"status": status}, None)]
        self.calls = []
        self.writes = []
        self.override_readback = None
        self.fail_operation = None
        self.fail_write_number = None
        self.fail_readback = False
        self.timeout_write_number = None
        self.race_at = None
        self.answer_version_override = "valid"

    @property
    def version(self):
        return hashlib.sha256(f"synthetic-version-{self.version_number}".encode()).hexdigest()

    def other_writer_resolves(self):
        self.snapshot["snapshot"]["status"] = "rejected"
        self.version_number += 1
        self.snapshot["entity_version"] = self.version

    @staticmethod
    def row(row_id, fields, sub):
        return {
            "id": row_id,
            "entity_id": "ent_123",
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
        if operation == "getEntityById":
            assert "--path" in argv and "--body" not in argv
            assert body == {"id": "ent_123"}
            response = json.loads(json.dumps(self.snapshot))
            if self.race_at == "after_first_read":
                self.other_writer_resolves()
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
            assert set(body) == CORRECT_FIELDS
            assert set(CORRECT_REQUEST_SCHEMA["required"]) <= set(body) <= set(CORRECT_REQUEST_SCHEMA["properties"])
            assert all(isinstance(value, str) for value in body.values())  # the type each of them has there
            assert body["entity_id"] == "ent_123"
            assert body["entity_type"] == "payment_approval"
            if self.race_at == "before_answer" and not self.writes:
                self.other_writer_resolves()
            if self.race_at == "before_status" and len(self.writes) == 1:
                self.other_writer_resolves()
            if body["expected_version"] != self.version:
                return CompletedProcess(
                    argv,
                    17,
                    "",
                    "neotoma: Request failed: ERR_FIELD_VERSION_CONFLICT: synthetic-secret-token",
                )
            self.writes.append(body)
            self.snapshot["snapshot"][body["field"]] = body["value"]
            self.version_number += 1
            self.snapshot["entity_version"] = self.version
            self.observations.append(
                self.row(
                    f"write-{len(self.writes)}",
                    {body["field"]: body["value"]},
                    env["NEOTOMA_AAUTH_SUB"],
                )
            )
            response = {"entity_version": self.version}
            if len(self.writes) == 1 and self.answer_version_override != "valid":
                response = (
                    {} if self.answer_version_override == "missing"
                    else {"entity_version": self.answer_version_override}
                )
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
    for typed in (["ent_123", "yes", "pending"], ["bad", "yes", "approved"]):
        assert payment_answer.main(typed, runner=fake, environ=configured_env()) == 1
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


@pytest.mark.parametrize("typed", ["", "yes session approved", "attended session", "no, wrong session rejected", "yes session"])
def test_an_answer_without_quotes_refuses_and_shows_how_to_quote(typed, capsys):
    fake = FakeNeotoma()
    assert payment_answer.main(["ent_123", *typed.split()], runner=fake, environ=configured_env()) == 1
    message = capsys.readouterr().err
    assert "Nothing was written" in message
    assert "in quotes" in message and "'yes <handler>' approved" in message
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
    assert fake.writes[0]["expected_version"] == hashlib.sha256(
        b"synthetic-version-0"
    ).hexdigest()
    assert fake.writes[1]["expected_version"] == hashlib.sha256(
        b"synthetic-version-1"
    ).hexdigest()
    assert [set(body) for body in fake.writes] == [CORRECT_FIELDS, CORRECT_FIELDS]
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
def test_record_guard_refuses_without_writes(entity_type, status, handler, capsys):
    fake = FakeNeotoma(entity_type=entity_type, status=status, handler=handler)
    assert invoke(fake) == 1 and invoke(fake, "no", "rejected") == 1
    assert {call[0] for call in fake.calls} == {"getEntityById"}
    assert capsys.readouterr().err.count("Nothing was written") == 2


@pytest.mark.parametrize(
    "answer,status,accepted",
    [
        ("attended session", "approved", True),
        ("YES SESSION", "approved", True),
        ("no", "rejected", True),
        ("NO, wrong session, don't pay", "rejected", True),
        ("No wrong session", "rejected", True),
        ("no!", "rejected", False),
        ("no ", "rejected", False),
        ("no -", "rejected", False),
        ("no ...", "rejected", False),
        ("NO", "rejected", True),
        ("no! wrong session", "rejected", True),
        ("no, wrong session", "rejected", True),
        ("no wrong session", "rejected", True),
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
    if accepted:
        assert fake.writes[0]["value"] == answer
    else:
        assert not fake.writes
        error = capsys.readouterr().err
        assert "attended session" in error
        assert "yes session" in error
        assert "no" in error
        assert "no, wrong session" in error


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
        ("no! wrong session", "rejected", set()),
    ):
        fake = FakeNeotoma()
        assert invoke(fake, answer, status) == 0
        assert monedula._parse_reply(answer, ["session"]) == expected


def test_keys_differ_by_answer_status_and_record_version():
    keys = []
    for answer, status, version_number in (
        ("attended session", "approved", 0),
        ("yes session", "approved", 0),
        ("attended session", "approved", 0),
        ("no", "rejected", 2),
        ("attended session", "approved", 4),
        ("attended session", "approved", 4),
    ):
        fake = FakeNeotoma()
        fake.version_number = version_number
        fake.snapshot["entity_version"] = fake.version
        assert invoke(fake, answer, status) == 0
        keys.append(tuple(body["idempotency_key"] for body in fake.writes))
    assert keys[0] != keys[1]
    assert keys[0] == keys[2]
    assert len(set((keys[0], keys[3], keys[4]))) == 3
    assert keys[4] == keys[5]
    assert keys[0][0] != keys[0][1]


def test_each_key_binds_the_record_state_right_before_its_own_write():
    fake = FakeNeotoma()
    assert invoke(fake) == 0
    before_answer, before_status = (
        hashlib.sha256(f"synthetic-version-{n}".encode()).hexdigest() for n in (0, 1)
    )

    def digest(version, field):
        material = json.dumps(
            ["ent_123", "2026-12-27", "attended session", "approved", version, field],
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode()).hexdigest()[:12]

    answer_key, status_key = (body["idempotency_key"] for body in fake.writes)
    assert answer_key.endswith("-" + digest(before_answer, "operator_answer"))
    assert status_key.endswith("-" + digest(before_status, "status"))
    assert not status_key.endswith("-" + digest(before_answer, "status"))


@pytest.mark.parametrize("fields", [None, {}, {"status": "approved"}, {"status": "rejected"}])
def test_observations_that_do_not_show_a_waiting_record_are_refused(fields, capsys):
    fake = FakeNeotoma()
    fake.observations = [] if fields is None else [fake.row("only", fields, None)]
    assert invoke(fake) == 1
    assert "awaiting an answer. Nothing was written" in capsys.readouterr().err
    assert not fake.writes


def test_a_reply_about_another_record_is_refused():
    fake = FakeNeotoma()
    fake.snapshot["entity_id"] = "ent_456"
    assert invoke(fake) == 1
    assert [call[0] for call in fake.calls] == ["getEntityById"]


@pytest.mark.parametrize("address", ["http://synthetic.invalid", "synthetic.invalid"])
def test_an_address_without_encryption_is_refused_before_any_call(address, capsys):
    fake = FakeNeotoma()
    config = {**configured_env(), "NEOTOMA_BASE_URL": address}
    assert payment_answer.main(["ent_123", "no", "rejected"], runner=fake, environ=config) == 1
    assert "https address. Nothing was written" in capsys.readouterr().err
    assert not fake.calls


@pytest.mark.parametrize("fault", ["timeout_write_number", "fail_write_number"])
@pytest.mark.parametrize("number", [1, 2])
def test_a_write_without_a_clear_reply_is_never_sent_again(fault, number, capsys):
    """A second try would carry a new key, so the server could store the write twice."""
    fake = FakeNeotoma()
    setattr(fake, fault, number)
    assert invoke(fake) == 3
    sent = [body["field"] for operation, body, *_ in fake.calls if operation == "correct"]
    assert sent == ["operator_answer", "status"][:number]
    assert fake.calls[-1][0] == "correct"  # the run ends there, without another read
    assert f"{sent[-1]} write unknown result" in capsys.readouterr().err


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


def test_readback_failure_reports_both_writes_unknown(capsys):
    fake = FakeNeotoma()
    fake.fail_readback = True
    assert invoke(fake) == 3
    assert len(fake.writes) == 2
    assert "NOT CONFIRMED" in capsys.readouterr().err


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


@pytest.mark.parametrize("name", [*payment_answer.REQUIRED_ENV, "MONEDULA_PAYMENT_APPROVER_JKT"])
@pytest.mark.parametrize("value", ["", " ", " padded", "padded\n"])
def test_blank_or_padded_setting_is_refused_before_any_call(name, value, capsys):
    fake = FakeNeotoma()
    assert payment_answer.main(
        ["ent_123", "attended session", "approved"],
        runner=fake,
        environ={**configured_env(), name: value},
    ) == 1
    error = capsys.readouterr().err
    assert name in error and "Nothing was written" in error
    assert not fake.calls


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
    "operation", ["getEntityById", "listObservationsForEntity", "correct"]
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


@pytest.mark.parametrize("race_at,expected_exit,expected_fields", [
    ("after_first_read", 1, []),
    ("before_answer", 1, []),
    ("before_status", 3, ["operator_answer"]),
])
def test_changed_record_refuses_without_overwriting_other_writer(
    race_at, expected_exit, expected_fields, capsys
):
    fake = FakeNeotoma()
    fake.race_at = race_at
    assert invoke(fake) == expected_exit
    assert [body["field"] for body in fake.writes] == expected_fields
    attempted_fields = [
        body["field"] for operation, body, _, _ in fake.calls if operation == "correct"
    ]
    assert attempted_fields == (
        ["operator_answer"] if expected_exit == 1 else ["operator_answer", "status"]
    )
    assert fake.snapshot["snapshot"]["status"] == "rejected"
    output = capsys.readouterr()
    assert "synthetic-secret-token" not in output.out + output.err
    if expected_exit == 1:
        assert "record changed after it was read" in output.err
        assert "Nothing was written" in output.err
    else:
        assert "The answer was recorded. The status was not." in output.err
        assert "status write refused" in output.err
        assert "Read the record before doing anything else" in output.err
        assert "Nothing is retried automatically" in output.err
        assert "the operator's, with the current resolution script (answer.sh)" in output.err


@pytest.mark.parametrize("stop", ["changed", "refused_status", "unknown_status", "no_version", "unknown_answer"])
@pytest.mark.parametrize("answer,status", [("attended session", "approved"), ("no", "rejected")])
def test_run_after_a_stop_never_sends_a_second_answer(stop, answer, status, capsys):
    fake = FakeNeotoma()
    if stop == "changed":  # another writer touches the record, which stays awaiting_operator
        original = fake.other_writer_resolves

        def touch():
            original()
            fake.snapshot["snapshot"]["status"] = "awaiting_operator"

        fake.other_writer_resolves = touch
        fake.race_at = "before_status"
    elif stop == "refused_status":
        fake.race_at = "before_status"
    elif stop == "unknown_status":
        fake.fail_write_number = 2
    elif stop == "no_version":
        fake.answer_version_override = "missing"
    else:
        fake.timeout_write_number = 1
    assert invoke(fake, answer, status) == 3
    capsys.readouterr()
    fake.race_at = fake.fail_write_number = fake.timeout_write_number = None
    fake.answer_version_override = "valid"
    if stop == "unknown_answer":  # the server stored the answer although the reply was lost
        fake.snapshot["snapshot"]["operator_answer"] = answer
        fake.observations.append(
            fake.row("late", {"operator_answer": answer}, "synthetic-sub")
        )
    sent = len([call for call in fake.calls if call[0] == "correct"])
    stored = list(fake.writes)
    assert invoke(fake, answer, status) == 1
    assert len([call for call in fake.calls if call[0] == "correct"]) == sent
    assert fake.writes == stored
    assert "Nothing was written" in capsys.readouterr().err


@pytest.mark.parametrize("place", ["snapshot", "observations"])
def test_waiting_record_with_an_answer_is_refused(place, capsys):
    fake = FakeNeotoma()
    if place == "snapshot":
        fake.snapshot["snapshot"]["operator_answer"] = "attended session"
    else:
        fake.observations.append(
            fake.row("earlier", {"operator_answer": "attended session"}, "synthetic-sub")
        )
    assert invoke(fake) == 1
    assert "correct" not in [call[0] for call in fake.calls]
    error = capsys.readouterr().err
    assert "already has an answer" in error
    assert "Nothing is retried automatically" in error


@pytest.mark.parametrize("empty", [None, ""])
def test_empty_answer_field_is_not_an_answer(empty):
    fake = FakeNeotoma()
    fake.snapshot["snapshot"]["operator_answer"] = empty
    fake.observations[0]["fields"]["operator_answer"] = empty
    assert invoke(fake, "no", "rejected") == 0
    assert [body["value"] for body in fake.writes] == ["no", "rejected"]


@pytest.mark.parametrize("bad_version", ["missing", None, "v1", "A" * 64, "g" * 64])
def test_invalid_answer_response_version_stops_status(bad_version, capsys):
    fake = FakeNeotoma()
    fake.answer_version_override = bad_version
    assert invoke(fake) == 3
    assert [body["field"] for body in fake.writes] == ["operator_answer"]
    assert "status write not sent" in capsys.readouterr().err


@pytest.mark.parametrize("bad_version", [None, "v1", "A" * 64, "g" * 64])
def test_invalid_record_version_refuses_before_write(bad_version):
    fake = FakeNeotoma()
    fake.snapshot["entity_version"] = bad_version
    assert invoke(fake) == 1
    assert not fake.writes


@pytest.mark.parametrize(
    "damage",
    [
        "missing_id", "duplicate_id", "missing_fields", "bad_fields",
        "missing_observed_at", "bad_observed_at", "naive_observed_at",
        "missing_created_at", "bad_created_at", "naive_created_at",
        "missing_provenance", "bad_provenance", "missing_entity_id", "bad_entity_id",
        *(("status", value) for value in (None, "", [], 1, "Approved", "waiting")),
        *(("operator_answer", value) for value in ([], {}, 0, False)), ("handler", None), ("handler", []),
    ],
)
@pytest.mark.parametrize("readback", [False, True])
def test_damaged_newer_observation_fails_whole_read(damage, readback, capsys):
    fake = FakeNeotoma()
    bad = fake.row("damaged", {"status": "rejected"}, None)
    bad["observed_at"] = "2026-12-28T00:00:00Z"
    if isinstance(damage, tuple):
        bad["fields"] = {"status": "awaiting_operator", damage[0]: damage[1]}
    elif damage == "missing_id":
        bad.pop("id")
    elif damage == "duplicate_id":
        bad["id"] = "initial"
    elif damage == "missing_fields":
        bad.pop("fields")
    elif damage == "bad_fields":
        bad["fields"] = []
    elif damage.startswith("missing_"):
        bad.pop(damage.removeprefix("missing_"))
    elif damage.startswith("bad_"):
        bad[damage.removeprefix("bad_")] = (
            "not-a-time" if damage != "bad_provenance" else []
        )
    elif damage.startswith("naive_"):
        bad[damage.removeprefix("naive_")] = "2026-12-28T00:00:00"
    if readback:
        fake.override_readback = [
            fake.observations[0],
            bad,
            fake.row("write-1", {"operator_answer": "attended session"}, "synthetic-sub"),
            fake.row("write-2", {"status": "approved"}, "synthetic-sub"),
        ]
    else:
        fake.observations.append(bad)
    assert invoke(fake) == (3 if readback else 1)
    assert len(fake.writes) == (2 if readback else 0)
    assert "observation read" in capsys.readouterr().err


@pytest.mark.parametrize("reverse", [False, True])
def test_latest_observation_uses_time_then_created_time_then_id(reverse):
    fake = FakeNeotoma()
    older = fake.row("aaa", {"status": "rejected"}, None)
    newer = fake.row("zzz", {"status": "awaiting_operator"}, None)
    older["observed_at"] = newer["observed_at"] = "2026-12-26T00:00:00Z"
    older["created_at"] = "2026-12-26T00:00:01Z"
    newer["created_at"] = "2026-12-26T00:00:02Z"
    rows = [older, newer]
    if reverse:
        rows.reverse()
    assert payment_answer._latest(rows, "status")["id"] == "zzz"
    older["created_at"] = newer["created_at"]
    assert payment_answer._latest(rows, "status")["id"] == "zzz"
