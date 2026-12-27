"""Offline contract tests for the payment answer CLI."""

import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from subprocess import CompletedProcess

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


def fake_runner(calls, observations=None):
    def run(argv, *, env):
        calls.append((argv, env))
        if "listObservationsForEntity" in argv:
            return CompletedProcess(
                argv, 0, json.dumps({"observations": observations or []}), ""
            )
        return CompletedProcess(argv, 0, "{}", "")

    return run


def test_invalid_status_and_entity_refused_without_calls():
    calls = []
    run = fake_runner(calls)
    assert (
        payment_answer.main(
            ["ent_123", "yes", "pending"], runner=run, environ=configured_env()
        )
        == 2
    )
    assert (
        payment_answer.main(
            ["bad", "yes", "approved"], runner=run, environ=configured_env()
        )
        == 2
    )
    assert not calls


def test_each_missing_variable_is_named_and_nothing_is_sent(capsys):
    for name in configured_env():
        env = configured_env()
        del env[name]
        calls = []
        assert (
            payment_answer.main(
                ["ent_123", "yes", "approved"],
                runner=fake_runner(calls),
                environ=env,
            )
            == 2
        )
        assert name in capsys.readouterr().err
        assert not calls


def test_order_keys_and_identity_are_explicit(capsys):
    calls = []
    now = datetime(2026, 12, 27, 23, 30, tzinfo=timezone.utc)
    observations = [
        {
            "fields": {"operator_answer": "attended session"},
            "provenance": {"agent_sub": "synthetic-sub", "attribution_tier": "signed"},
        },
        {
            "fields": {"status": "approved"},
            "provenance": {"agent_sub": "synthetic-sub", "attribution_tier": "signed"},
        },
    ]
    assert (
        payment_answer.main(
            ["ent_123", "attended session", "approved"],
            runner=fake_runner(calls, observations),
            environ=configured_env(),
            now=now,
        )
        == 0
    )
    writes = [json.loads(call[0][-1]) for call in calls[:2]]
    assert [body["fields"] for body in writes] == [
        {"operator_answer": "attended session"},
        {"status": "approved"},
    ]
    for argv, env in calls[:2]:
        assert argv[:3] == ["neotoma", "--base-url", "https://synthetic.invalid"]
        assert argv[3:7] == ["--api-only", "request", "--aauth", "--operation"]
        assert argv[7:9] == ["correct", "--body"]
        assert env["NEOTOMA_AAUTH_PRIVATE_JWK_PATH"] == "synthetic-key-path"
        assert env["NEOTOMA_AAUTH_SUB"] == "synthetic-sub"
        assert env["NEOTOMA_AAUTH_ISS"] == "synthetic-issuer"
    assert writes[0]["idempotency_key"] == (
        "payment-answer-ent_123-2026-12-27-"
        + hashlib.sha256(b"attended session").hexdigest()[:12]
    )
    assert writes[1]["idempotency_key"] == (
        "payment-status-ent_123-2026-12-27-"
        + hashlib.sha256(b"approved").hexdigest()[:12]
    )
    output = capsys.readouterr().out
    assert (
        "operator_answer: attended session; agent_sub: synthetic-sub; "
        "attribution_tier: signed" in output
    )
    assert (
        "status: approved; agent_sub: synthetic-sub; attribution_tier: signed"
        in output
    )


def test_different_answers_have_different_keys_and_repeat_is_stable():
    keys = []
    for answer in ("one", "two", "one"):
        calls = []
        assert (
            payment_answer.main(
                ["ent_123", answer, "rejected"],
                runner=fake_runner(calls),
                environ=configured_env(),
                now=datetime(2026, 12, 27, tzinfo=timezone.utc),
            )
            == 0
        )
        keys.append(json.loads(calls[0][0][-1])["idempotency_key"])
    assert keys[0] != keys[1]
    assert keys[0] == keys[2]


def test_missing_readback_and_secrets_never_print(capsys):
    calls = []
    assert (
        payment_answer.main(
            ["ent_123", "answer", "rejected"],
            runner=fake_runner(calls),
            environ=configured_env(),
        )
        == 0
    )
    output = capsys.readouterr()
    assert "operator_answer: MISSING" in output.out
    assert "status: MISSING" in output.out
    assert "synthetic-key-path" not in output.out + output.err
    assert "synthetic-secret-token" not in output.out + output.err


def test_failed_answer_write_stops_before_status_and_hides_subprocess_output(capsys):
    calls = []

    def failing_runner(argv, *, env):
        calls.append(argv)
        return CompletedProcess(argv, 1, "synthetic-secret-token", "synthetic-key-path")

    assert (
        payment_answer.main(
            ["ent_123", "answer", "approved"],
            runner=failing_runner,
            environ=configured_env(),
        )
        == 1
    )
    assert len(calls) == 1
    output = capsys.readouterr()
    assert "synthetic-key-path" not in output.out + output.err
    assert "synthetic-secret-token" not in output.out + output.err


def test_readback_fetches_all_pages_before_reporting(capsys):
    calls = []

    def paged_runner(argv, *, env):
        calls.append(argv)
        if "listObservationsForEntity" not in argv:
            return CompletedProcess(argv, 0, "{}", "")
        offset = json.loads(argv[-1])["offset"]
        field = "operator_answer" if offset == 0 else "status"
        row = {"fields": {field: "recorded"}, "provenance": {"agent_sub": "sub"}}
        return CompletedProcess(
            argv, 0, json.dumps({"observations": [row], "total": 2}), ""
        )

    assert (
        payment_answer.main(
            ["ent_123", "recorded", "approved"],
            runner=paged_runner,
            environ=configured_env(),
        )
        == 0
    )
    assert len(calls) == 4
    output = capsys.readouterr().out
    assert "operator_answer: recorded" in output
    assert "status: recorded" in output


def test_partial_readback_is_an_error(capsys):
    def partial_runner(argv, *, env):
        if "listObservationsForEntity" in argv:
            return CompletedProcess(
                argv, 0, json.dumps({"observations": [], "total": 1}), ""
            )
        return CompletedProcess(argv, 0, "{}", "")

    assert (
        payment_answer.main(
            ["ent_123", "answer", "approved"],
            runner=partial_runner,
            environ=configured_env(),
        )
        == 1
    )
    assert "MISSING" not in capsys.readouterr().out
