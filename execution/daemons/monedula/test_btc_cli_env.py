# ruff: noqa: F811  (shared fixture is imported, not redefined)
"""The BTC handler's claude CLI runs on the subscription login, not a metered key.

Regression: the handler passed the daemon's whole environment to `claude
--print`. Monedula loads the shared dotenv, which defines ANTHROPIC_API_KEY, so
the CLI billed an exhausted metered account, printed only "Credit balance is too
low", and the payment failed with no classification of whether money moved.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest
from handlers import btc_transfer
from handler_base import OUTCOME_UNKNOWN
from handlers.payment_profile import PaymentProfile
from test_payment_approval import env  # noqa: F401 - pytest fixture

SKILL_RUNNER = Path(__file__).resolve().parents[1] / "apis" / "skill_runner.py"


def _handler() -> btc_transfer.BtcTransferHandler:
    return btc_transfer.BtcTransferHandler(
        PaymentProfile(
            prefix="YOGA",
            label="Yoga",
            calendar_keywords=["yoga"],
            payment_type="btc",
            amount_eur=60,
            btc_address="bc1qtestaddressxxxxxxxxxxxxxxxxxxxxxxxx",
        )
    )


@pytest.fixture
def fake_cli(monkeypatch):
    """Capture the subprocess call; never launch a real CLI or touch a wallet."""
    calls: list[dict] = []
    reply = {"stdout": "", "stderr": ""}

    def run(args, **kwargs):
        calls.append({"args": args, **kwargs})
        return subprocess.CompletedProcess(
            args, 0, stdout=reply["stdout"], stderr=reply["stderr"]
        )

    monkeypatch.setattr(btc_transfer, "_find_claude", lambda: "/usr/bin/claude")
    monkeypatch.setattr(btc_transfer.subprocess, "run", run)
    return calls, reply


@pytest.mark.parametrize("name", btc_transfer._METERED_CREDENTIALS)
def test_child_env_drops_each_metered_key(monkeypatch, fake_cli, name):
    calls, _ = fake_cli
    for key in btc_transfer._METERED_CREDENTIALS:
        monkeypatch.setenv(key, "metered-test-value")

    _handler().execute({"summary": "Yoga"})

    assert len(calls) == 1
    assert name not in calls[0]["env"]


def test_child_env_keeps_unrelated_variables(monkeypatch, fake_cli):
    calls, _ = fake_cli
    monkeypatch.setenv("ANTHROPIC_API_KEY", "metered-test-value")
    monkeypatch.setenv("BTC_WALLET_TEST_SETTING", "keep-me")

    _handler().execute({"summary": "Yoga"})

    assert calls[0]["env"]["BTC_WALLET_TEST_SETTING"] == "keep-me"


# The refusal is matched without regard to case: a casing variant must still be
# the unknown case, never a terminal "failed".
REFUSAL_VARIANTS = [
    "Credit balance is too low",
    "credit balance is too low",
    "CREDIT BALANCE IS TOO LOW",
    "Error: Credit Balance Is Too Low.",
]


@pytest.mark.parametrize("refusal", REFUSAL_VARIANTS)
def test_credit_balance_output_is_an_unknown_outcome(fake_cli, refusal):
    # --print shows no tool calls, so the refusal cannot prove nothing was sent.
    _, reply = fake_cli
    reply["stdout"] = refusal + "\n"

    assert _handler().execute({"summary": "Yoga"})["status"] == OUTCOME_UNKNOWN


@pytest.mark.parametrize("refusal", REFUSAL_VARIANTS)
def test_credit_balance_on_stderr_is_an_unknown_outcome(fake_cli, refusal):
    _, reply = fake_cli
    reply["stderr"] = refusal + "\n"

    assert _handler().execute({"summary": "Yoga"})["status"] == OUTCOME_UNKNOWN


@pytest.mark.parametrize("refusal", REFUSAL_VARIANTS)
def test_credit_refusal_holds_the_obligation_as_unknown(env, monkeypatch, refusal):
    """Through the payment loop, with the real handler and a CLI that prints
    only the refusal: the journal keeps the intent with no outcome, and the
    next tick neither closes nor re-executes it."""
    import payment_journal

    w, neo = env
    real = _handler()
    w.tick()
    key = neo.only["payment_key"]
    neo.resolve(key, "approved", "attended yoga")

    def refusing_cli(args, **kwargs):
        return subprocess.CompletedProcess(
            args, 0, stdout=refusal + "\n", stderr=""
        )

    def refuse(match):
        w.handler.execute_calls.append(match)
        # The fake CLI is scoped to the handler call; the loop's own
        # subprocesses are left alone.
        with monkeypatch.context() as m:
            m.setattr(btc_transfer, "_find_claude", lambda: "/usr/bin/claude")
            m.setattr(btc_transfer.subprocess, "run", refusing_cli)
            return real.execute({"summary": "Yoga"})

    monkeypatch.setattr(w.handler, "execute", refuse)
    w.tick(minutes=15)
    assert payment_journal.obligation_state(w.journal, key) == "intent"
    w.tick(minutes=15)
    assert len(w.handler.execute_calls) == 1
    assert payment_journal.obligation_state(w.journal, key) == "intent"


@pytest.mark.parametrize("failure", ["timeout", "subprocess_error", "malformed", "non_dict_json", "missing"])
def test_unproven_cli_outcome_is_unknown(fake_cli, monkeypatch, failure):
    _, reply = fake_cli
    if failure == "malformed":
        reply["stdout"] = "PAYMENT_RESULT: {bad json}\n"
    elif failure == "non_dict_json":
        reply["stdout"] = "PAYMENT_RESULT: []\n"
    elif failure == "missing":
        reply["stdout"] = "no result\n"
    else:
        def broken_run(*args, **kwargs):
            if failure == "timeout":
                raise subprocess.TimeoutExpired("claude", 300)
            raise OSError("synthetic subprocess failure")
        monkeypatch.setattr(btc_transfer.subprocess, "run", broken_run)
    assert _handler().execute({"summary": "Yoga"})["status"] == OUTCOME_UNKNOWN


@pytest.mark.parametrize("failure", ["timeout", "subprocess_error", "malformed", "non_dict_json", "missing"])
def test_unproven_cli_outcome_holds_without_stopping_next_payment(env, monkeypatch, failure):
    import monedula
    import payment_journal
    from test_session_payments import _event

    w, neo = env
    w.handler.profile.payment_type = "btc"
    w.calendars["primary"] = [_event("evt-1"), _event("evt-2")]
    w.tick()
    for key in list(neo.rows):
        neo.resolve(key, "approved", "attended yoga")
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append(message))
    real = _handler()

    def cli(args, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired("claude", 300)
        if failure == "subprocess_error":
            raise OSError("synthetic subprocess failure")
        output = ({"malformed": "PAYMENT_RESULT: {bad json}\n",
                   "non_dict_json": "PAYMENT_RESULT: []\n"}.get(failure, "no result\n"))
        return subprocess.CompletedProcess(args, 0, stdout=output, stderr="")

    def execute(match):
        w.handler.execute_calls.append(match)
        if len(w.handler.execute_calls) == 2:
            return {"status": "sent"}
        with monkeypatch.context() as m:
            m.setattr(btc_transfer, "_find_claude", lambda: "/usr/bin/claude")
            m.setattr(btc_transfer.subprocess, "run", cli)
            return real.execute(match)

    monkeypatch.setattr(w.handler, "execute", execute)
    assert w.tick(minutes=15) is False
    assert len(w.handler.execute_calls) == 2
    assert payment_journal.session_state(w.journal, "yoga:evt-1") == "pending"
    assert payment_journal.session_state(w.journal, "yoga:evt-2") == "settled"
    assert sum(entry["state"] == "intent" for entry in w.journal["obligations"].values()) == 1
    assert any("payment outcome UNKNOWN" in message for message in alerts)
    assert all("did NOT complete" not in message for message in alerts)
    w.tick(minutes=15)
    assert len(w.handler.execute_calls) == 2


def test_missing_cli_is_proven_pre_submission(monkeypatch):
    monkeypatch.setattr(btc_transfer, "_find_claude", lambda: None)
    result = _handler().execute({"summary": "Yoga"})
    assert result["status"] == "failed"
    assert result["failure_stage"] == "pre_submission"


def test_missing_cli_is_recorded_as_failed(env, monkeypatch):
    import payment_journal

    w, neo = env
    w.handler.profile.payment_type = "btc"
    w.tick()
    key = neo.only["payment_key"]
    neo.resolve(key, "approved", "attended yoga")
    real = _handler()
    monkeypatch.setattr(btc_transfer, "_find_claude", lambda: None)
    monkeypatch.setattr(w.handler, "execute", real.execute)
    w.tick(minutes=15)
    assert payment_journal.obligation_state(w.journal, key) == "failed"
    assert w.journal["obligations"][key]["outcome_status"] == "failed"


@pytest.mark.parametrize("channel", ["payment_approval", "telegram"])
@pytest.mark.parametrize("result", [{"status": OUTCOME_UNKNOWN}, {"status": "unexpected"},
                                    {"status": None}, None])
def test_unknown_return_holds_session_and_other_payment_runs(env, monkeypatch, channel, result):
    import monedula
    import payment_journal
    from test_session_payments import _event

    w, neo = env
    w.handler.profile.payment_type = "btc"
    w.calendars["primary"] = [_event("evt-1"), _event("evt-2")]
    monkeypatch.setenv("MONEDULA_CONSENT_CHANNEL", channel)
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append((message, kwargs)))
    recorded = []
    original_record_outcome = payment_journal.record_outcome

    def record_outcome(path, obligation, status):
        recorded.append(status)
        return original_record_outcome(path, obligation, status)

    monkeypatch.setattr(payment_journal, "record_outcome", record_outcome)
    if channel == "telegram":
        monkeypatch.setattr(monedula, "telegram_poll_approval", lambda **kwargs:
                            monedula.TelegramPollResult(kind="reply", text="attended yoga"))
    else:
        w.tick()
        for key in list(neo.rows):
            neo.resolve(key, "approved", "attended yoga")

    def execute(match):
        w.handler.execute_calls.append(match)
        return result if len(w.handler.execute_calls) == 1 else {"status": "sent"}

    monkeypatch.setattr(w.handler, "execute", execute)
    assert w.tick(minutes=15) is False
    assert len(w.handler.execute_calls) == 2
    assert recorded == ["sent"]
    assert payment_journal.session_state(w.journal, "yoga:evt-1") == "pending"
    assert payment_journal.session_state(w.journal, "yoga:evt-2") == "settled"
    assert sum(entry["state"] == "intent" for entry in w.journal["obligations"].values()) == 1
    assert any("payment outcome UNKNOWN" in message for message, _ in alerts)
    assert not any("did NOT complete" in message for message, _ in alerts)
    assert sum("monedula:payment_outcome:" in str(kwargs.get("dedupe_key"))
               for _, kwargs in alerts) == (1 if channel == "payment_approval" else 0)
    w.tick(minutes=15)
    assert len(w.handler.execute_calls) == 2


@pytest.mark.parametrize("status", ["sent", "manual_required", "failed"])
def test_recognised_return_records_outcome(env, monkeypatch, status):
    import payment_journal

    w, neo = env
    w.handler.profile.payment_type = "btc"
    w.tick()
    neo.resolve(neo.only["payment_key"], "approved", "attended yoga")
    monkeypatch.setattr(w.handler, "execute", lambda match: {"status": status})
    w.tick(minutes=15)
    assert payment_journal.obligation_state(w.journal, neo.only["payment_key"]) in ("done", "failed")


def test_telegram_credit_refusal_holds_and_alerts_on_later_tick(env, monkeypatch):
    """A Telegram-approved BTC attempt remains unknown across a new reply."""
    import monedula
    import payment_journal

    w, _ = env
    w.handler.profile.payment_type = "btc"
    monkeypatch.setenv("MONEDULA_CONSENT_CHANNEL", "telegram")
    monkeypatch.setattr(
        monedula,
        "telegram_poll_approval",
        lambda **kwargs: monedula.TelegramPollResult(kind="reply", text="attended yoga"),
    )
    alerts = []
    monkeypatch.setattr(
        monedula,
        "_notify",
        lambda message, **kwargs: alerts.append((message, kwargs)),
    )

    def unknown(match):
        w.handler.execute_calls.append(match)
        raise RuntimeError("synthetic credit refusal")

    monkeypatch.setattr(w.handler, "execute", unknown)
    with pytest.raises(RuntimeError, match="synthetic credit refusal"):
        w.tick()

    (obligation,) = w.journal["obligations"]
    assert payment_journal.obligation_state(w.journal, obligation) == "intent"
    assert payment_journal.session_state(w.journal, "yoga:evt-1") == "pending"
    assert not (w.tmp_path / "last_run").exists()
    assert any("payment outcome UNKNOWN" in message for message, _ in alerts)

    monkeypatch.setattr(
        monedula,
        "telegram_poll_approval",
        lambda **kwargs: monedula.TelegramPollResult(kind="reply", text="no"),
    )
    assert w.tick(minutes=15) is False
    assert len(w.handler.execute_calls) == 1
    assert payment_journal.obligation_state(w.journal, obligation) == "intent"
    assert payment_journal.session_state(w.journal, "yoga:evt-1") == "pending"
    assert any("payment outcome UNKNOWN" in message for message, _ in alerts)


@pytest.mark.parametrize("channel", ["payment_approval", "telegram"])
def test_lost_journal_after_unknown_outcome_holds_each_route(env, monkeypatch, channel):
    import monedula
    import consent_email

    w, neo = env
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **k: alerts.append(message))
    monkeypatch.setenv("MONEDULA_CONSENT_CHANNEL", channel)
    if channel == "telegram":
        monkeypatch.setattr(
            monedula,
            "telegram_poll_approval",
            lambda **k: monedula.TelegramPollResult(kind="reply", text="attended yoga"),
        )
        monkeypatch.setattr(monedula, "telegram_send", lambda *a, **k: None)
    else:
        w.tick()
        neo.resolve(neo.only["payment_key"], "approved", "attended yoga")

    def unknown(match):
        w.handler.execute_calls.append(match)
        raise RuntimeError("synthetic unknown outcome")

    monkeypatch.setattr(w.handler, "execute", unknown)
    with pytest.raises(RuntimeError, match="synthetic unknown outcome"):
        w.tick(minutes=15)
    path = consent_email.journal_path()
    marker = path.with_name(".monedula_payment_journal.initialized")
    assert marker.is_file()
    saved = path.read_bytes()
    assert len(w.handler.execute_calls) == 1

    path.unlink()
    alerts.clear()
    assert w.tick(minutes=15) is False
    assert len(w.handler.execute_calls) == 1
    assert any("payment journal missing after first use" in a for a in alerts)
    assert all("synthetic unknown outcome" not in a for a in alerts)

    path.write_bytes(saved)
    alerts.clear()
    assert w.tick(minutes=15) is False
    assert len(w.handler.execute_calls) == 1
    assert any("payment outcome UNKNOWN" in a for a in alerts)


def test_payment_result_wins_over_credit_balance_text(fake_cli):
    _, reply = fake_cli
    reply["stdout"] = 'PAYMENT_RESULT: {"status": "failed", "error": "synthetic"}\n'
    reply["stderr"] = "Credit balance is too low\n"

    result = _handler().execute({"summary": "Yoga"})

    assert result["error"] == "synthetic"
    assert "failure_stage" not in result


def test_metered_names_match_skill_runner():
    """The local tuple must cover the Apis runner's list, plus the auth token.

    Read from source rather than imported: importing skill_runner pulls in the
    whole Apis runner.
    """
    tree = ast.parse(SKILL_RUNNER.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_METERED_CREDENTIALS"
            for t in node.targets
        ):
            runner = set(ast.literal_eval(node.value))
            assert runner <= set(btc_transfer._METERED_CREDENTIALS)
            assert "ANTHROPIC_AUTH_TOKEN" in btc_transfer._METERED_CREDENTIALS
            return
    pytest.fail("_METERED_CREDENTIALS not found in skill_runner.py")
