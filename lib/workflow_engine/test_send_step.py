"""Isolated customer-reply send tests; all mail and ledger state is in memory."""

from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from threading import Barrier

import pytest

import lib.workflow_engine.send_step as send_module
from lib.workflow_engine.send_step import send_step


NOW = datetime(2026, 12, 25, 14, 7, tzinfo=timezone.utc)
LANGUAGE_TABLE = {
    "en": {"sent": "Sent at {time}.", "not_sent": "Not sent: {reason}.",
           "unknown": "Unknown: do not resend."},
    "es": {"sent": "Enviado a las {time}.", "not_sent": "No enviado: {reason}.",
           "unknown": "Desconocido: no reenviar."},
    "ca": {"sent": "Enviat a les {time}.", "not_sent": "No enviat: {reason}.",
           "unknown": "Desconegut: no reenviar."},
}
DRAFT = {"draft_id": "draft-a", "draft_version": 3,
         "message": {"to": "staff-a@example.test", "body": "Fictitious reply."}}
APPROVAL = {"kind": "approve", "draft_id": "draft-a", "draft_version": 3,
            "content_hash": sha256(json.dumps(DRAFT["message"], sort_keys=True,
                                               separators=(",", ":"), ensure_ascii=False
                                               ).encode("utf-8")).hexdigest()}


def test_module_documents_complete_ledger_record_boundary():
    description = send_module.__doc__
    assert description is not None
    assert "SHA-256" in description
    assert "one-way digest" in description
    assert "ids, version, key, result, time, reason category, and content digest" in description
    assert "approved content itself is never stored" in description


@pytest.mark.parametrize("mode", ["success", "raises"])
def test_reserved_and_final_records_hold_digest_without_approved_text(mode):
    class ObservedLedger(dict):
        def __init__(self):
            super().__init__()
            self.writes = []

        def setdefault(self, key, value):
            self.writes.append(value.copy())
            return super().setdefault(key, value)

        def __setitem__(self, key, value):
            self.writes.append(value.copy())
            return super().__setitem__(key, value)

    message = {"to": "unique-recipient@example.test",
               "body": "Distinctive approved response with private words."}
    draft = {**DRAFT, "message": message}
    digest = sha256(json.dumps(message, sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False).encode("utf-8")).hexdigest()
    approval = {**APPROVAL, "content_hash": digest}
    ledger = ObservedLedger()

    run(adapter=FakeMailAdapter(mode), ledger=ledger, draft=draft, approval=approval)

    assert ledger.writes
    assert ledger.writes[0]["result"] == "unknown"
    assert set(ledger.writes[-1]) == {"draft_id", "draft_version", "key",
                                     "content_hash", "result", "time",
                                     "reason_category"}
    for record in [*ledger.writes, *ledger.values()]:
        assert record["content_hash"] == digest
        serialized = repr(record)
        for value in message.values():
            assert all(value[start:end] not in serialized
                       for start in range(len(value))
                       for end in range(start + 8, len(value) + 1))

    changed = {**message, "body": "Another approved response with private words."}
    changed_digest = sha256(json.dumps(changed, sort_keys=True,
                                       separators=(",", ":"),
                                       ensure_ascii=False).encode("utf-8")).hexdigest()
    assert changed_digest != digest


class FakeMailAdapter:
    """Fault-injecting adapter; no network or actual mailbox."""

    def __init__(self, mode="success"):
        self.mode = mode
        self.sends = []
        self.reads = []

    def send(self, message):
        self.sends.append(message)
        if self.mode == "raises":
            raise TimeoutError("provider free text must not escape")
        if self.mode == "refused":
            return None
        return "provider-a"

    def read_back(self, provider_id):
        self.reads.append(provider_id)
        if self.mode == "read_back_missing":
            return None
        if self.mode == "read_back_timeout":
            raise TimeoutError("provider free text must not escape")
        if self.mode == "read_back_contradicts":
            return {"provider_id": "another-id", "status": "sent"}
        if self.mode == "provider_refused":
            return {"provider_id": provider_id, "status": "refused",
                    "detail": "provider free text must not escape"}
        return {"provider_id": provider_id, "status": "sent"}


def run(adapter=None, ledger=None, approval=None, draft=None, policy=None, now=NOW):
    adapter = adapter if adapter is not None else FakeMailAdapter()
    ledger = ledger if ledger is not None else {}
    policy = policy if policy is not None else {
        "send_external_comms": True, "language": "en", "language_table": LANGUAGE_TABLE}
    return send_step(approval if approval is not None else APPROVAL,
                     draft if draft is not None else DRAFT, policy, adapter, ledger, now)


@pytest.mark.parametrize("setting", [None, False, 1, "true"])
def test_sending_off_never_calls_adapter(setting):
    adapter = FakeMailAdapter()
    result = run(adapter=adapter, policy={"send_external_comms": setting,
                                         "language": "en", "language_table": LANGUAGE_TABLE})
    assert result == {"result": "not_sent", "reason_category": "sending_off",
                      "time": None, "do_not_resend": False,
                      "confirmation": "Not sent: sending_off."}
    assert adapter.sends == []
    assert adapter.reads == []


@pytest.mark.parametrize("approval", [
    {"kind": "reject", "draft_id": "draft-a", "draft_version": 3},
    {"kind": "approve", "draft_id": "other", "draft_version": 3},
    {"kind": "approve", "draft_id": "draft-a", "draft_version": 2},
    {"kind": "approve", "draft_id": "draft-a"},
])
def test_only_exact_approved_draft_sends(approval):
    adapter = FakeMailAdapter()
    result = run(adapter=adapter, approval=approval)
    assert result["result"] == "not_sent"
    assert result["reason_category"] == "approval_mismatch"
    assert adapter.sends == []


@pytest.mark.parametrize("message", [
    {**DRAFT["message"], "body": "Different reply."},
    {**DRAFT["message"], "to": "staff-b@example.test"},
])
def test_changed_content_with_same_id_and_version_never_sends(message):
    adapter = FakeMailAdapter()
    changed = {**DRAFT, "message": message}
    result = run(adapter=adapter, draft=changed)
    assert result["result"] == "not_sent"
    assert result["reason_category"] == "content_mismatch"
    assert adapter.sends == []


def test_approval_without_content_hash_never_sends():
    adapter = FakeMailAdapter()
    approval = {key: value for key, value in APPROVAL.items() if key != "content_hash"}
    result = run(adapter=adapter, approval=approval)
    assert result["reason_category"] == "content_mismatch"
    assert adapter.sends == []


@pytest.mark.parametrize("recipients", ["", [], [""]])
def test_empty_recipient_never_calls_adapter(recipients):
    message = {**DRAFT["message"], "to": recipients}
    draft = {**DRAFT, "message": message}
    approval = {**APPROVAL, "content_hash": sha256(json.dumps(
        message, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")).hexdigest()}
    adapter, ledger = FakeMailAdapter(), {}

    result = run(adapter=adapter, ledger=ledger, draft=draft, approval=approval)

    assert result["result"] == "not_sent"
    assert result["reason_category"] == "content_mismatch"
    assert adapter.sends == []
    assert ledger == {}


def test_send_uses_approved_message_snapshot():
    draft = {**DRAFT, "message": DRAFT["message"].copy()}

    class MutatingLedger(dict):
        def __setitem__(self, key, value):
            draft["message"]["body"] = "Changed after approval check."
            return super().__setitem__(key, value)

        def setdefault(self, key, value):
            draft["message"]["body"] = "Changed after approval check."
            return super().setdefault(key, value)

    adapter = FakeMailAdapter()
    result = run(adapter=adapter, draft=draft, ledger=MutatingLedger())
    assert result["result"] == "sent"
    assert adapter.sends == [DRAFT["message"]]


def test_read_back_confirms_send_and_ledger_precedes_confirmation():
    class ObservedLedger(dict):
        def __setitem__(self, key, value):
            assert "confirmation" not in value
            assert "Fictitious reply." not in repr(value)
            super().__setitem__(key, value)

    adapter, ledger = FakeMailAdapter(), ObservedLedger()
    result = run(adapter=adapter, ledger=ledger)
    assert result == {"result": "sent", "reason_category": None,
                      "time": NOW.isoformat(), "do_not_resend": False,
                      "confirmation": "Sent at 14:07."}
    assert adapter.sends == [DRAFT["message"]]
    assert adapter.reads == ["provider-a"]
    assert ledger[("draft-a", 3)] == {"draft_id": "draft-a", "draft_version": 3,
                                      "key": ("draft-a", 3),
                                      "content_hash": APPROVAL["content_hash"],
                                      "result": "sent", "time": NOW.isoformat(),
                                      "reason_category": None}


def test_two_calls_one_send_returns_stored_result():
    adapter, ledger = FakeMailAdapter(), {}
    first = run(adapter=adapter, ledger=ledger)
    second = run(adapter=adapter, ledger=ledger)
    assert second == first
    assert len(adapter.sends) == 1
    assert len(adapter.reads) == 1


def test_same_identifiers_with_new_approved_content_returns_unknown_without_resend():
    adapter, ledger = FakeMailAdapter(), {}
    first = run(adapter=adapter, ledger=ledger)
    changed = {**DRAFT, "message": {**DRAFT["message"], "body": "New approved reply."}}
    approval = {**APPROVAL, "content_hash": sha256(json.dumps(
        changed["message"], sort_keys=True, separators=(",", ":"),
        ensure_ascii=False).encode("utf-8")).hexdigest()}

    second = run(adapter=adapter, ledger=ledger, draft=changed, approval=approval)

    assert first["result"] == "sent"
    assert second["result"] == "unknown"
    assert second["do_not_resend"] is True
    assert adapter.sends == [DRAFT["message"]]
    assert adapter.reads == ["provider-a"]


def test_identical_approved_content_replays_without_resend():
    adapter, ledger = FakeMailAdapter(), {}
    first = run(adapter=adapter, ledger=ledger)

    second = run(adapter=adapter, ledger=ledger)

    assert second == first
    assert ledger[("draft-a", 3)]["content_hash"] == APPROVAL["content_hash"]
    assert adapter.sends == [DRAFT["message"]]
    assert adapter.reads == ["provider-a"]


def test_confirmation_is_built_after_final_ledger_write(monkeypatch):
    import lib.workflow_engine.send_step as module

    ledger = {}
    original = module._confirmation

    def checked_confirmation(record, policy):
        assert ledger[("draft-a", 3)]["result"] == "sent"
        return original(record, policy)

    monkeypatch.setattr(module, "_confirmation", checked_confirmation)
    assert run(ledger=ledger)["result"] == "sent"


VALID_RECORD = {"draft_id": "draft-a", "draft_version": 3, "key": ("draft-a", 3),
                "content_hash": APPROVAL["content_hash"],
                "result": "sent", "time": NOW.isoformat(),
                "reason_category": None}


@pytest.mark.parametrize("stored", [
    None, "bad", {"result": "sent"},
    {**VALID_RECORD, "time": "not-a-timestamp", "reason_category": "provider_refused"},
    {**VALID_RECORD, "time": "not-a-timestamp"},
    {**VALID_RECORD, "reason_category": "provider_refused"},
    {**VALID_RECORD, "result": "not_sent", "reason_category": None},
    {**VALID_RECORD, "result": "not_sent", "reason_category": "provider_refused",
     "time": "not-a-timestamp"},
    {**VALID_RECORD, "result": "unknown", "reason_category": "provider_refused",
     "time": None},
    {**VALID_RECORD, "result": "unknown", "reason_category": "send_unknown"},
    {**VALID_RECORD, "draft_id": "other"},
    {key: value for key, value in VALID_RECORD.items() if key != "draft_id"},
    {**VALID_RECORD, "draft_version": 4},
    {**VALID_RECORD, "draft_version": 3.0},
    {key: value for key, value in VALID_RECORD.items() if key != "draft_version"},
    {key: value for key, value in VALID_RECORD.items() if key != "content_hash"},
    {**VALID_RECORD, "content_hash": None},
    {**VALID_RECORD, "content_hash": "incorrect"},
    {**VALID_RECORD, "provider_id": "provider-a"},
])
def test_malformed_ledger_record_fails_closed(stored):
    adapter = FakeMailAdapter()
    result = run(adapter=adapter, ledger={("draft-a", 3): stored})
    assert result["result"] == "unknown"
    assert result["do_not_resend"] is True
    assert adapter.sends == []


def test_concurrent_calls_claim_one_key_before_send():
    barrier = Barrier(2)

    class RacingLedger(dict):
        def __contains__(self, key):
            present = super().__contains__(key)
            barrier.wait(timeout=5)
            return present

    adapter, ledger = FakeMailAdapter(), RacingLedger()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: run(adapter=adapter, ledger=ledger), range(2)))
    assert len(adapter.sends) == 1
    assert {result["result"] for result in results} <= {"sent", "unknown"}


@pytest.mark.parametrize("mode,expected,reason", [
    ("refused", "not_sent", "adapter_refused"),
    ("provider_refused", "not_sent", "provider_refused"),
    ("read_back_missing", "unknown", "read_back_unknown"),
    ("read_back_timeout", "unknown", "read_back_unknown"),
    ("read_back_contradicts", "unknown", "read_back_unknown"),
    ("raises", "unknown", "send_unknown"),
])
def test_faults_are_categorized_without_provider_text_and_never_resent(mode, expected, reason):
    adapter, ledger = FakeMailAdapter(mode), {}
    result = run(adapter=adapter, ledger=ledger)
    assert result["result"] == expected
    assert result["reason_category"] == reason
    assert result["do_not_resend"] is (expected == "unknown")
    assert result["confirmation"] == (
        "Unknown: do not resend." if expected == "unknown" else f"Not sent: {reason}.")
    assert "provider free text" not in repr(result) + repr(ledger)
    assert ledger[("draft-a", 3)]["result"] == expected
    assert run(adapter=adapter, ledger=ledger) == result
    assert len(adapter.sends) == 1


def test_ledger_reservation_blocks_retry_after_interruption():
    class InterruptedLedger(dict):
        def __setitem__(self, key, value):
            if key in self:
                raise OSError("final write failed")
            super().__setitem__(key, value)

    adapter, ledger = FakeMailAdapter(), InterruptedLedger()
    result = run(adapter=adapter, ledger=ledger)
    assert result["result"] == "unknown"
    assert result["do_not_resend"] is True
    assert ledger[("draft-a", 3)]["result"] == "unknown"
    assert run(adapter=adapter, ledger=ledger) == result
    assert len(adapter.sends) == 1


def test_failed_reservation_prevents_send():
    class BrokenLedger(dict):
        def setdefault(self, key, value):
            raise OSError("write failed")

    adapter = FakeMailAdapter()
    with pytest.raises(OSError):
        run(adapter=adapter, ledger=BrokenLedger())
    assert adapter.sends == []


@pytest.mark.parametrize("language,expected", [
    ("en", "Sent at 14:07."), ("es", "Enviado a las 14:07."),
    ("ca", "Enviat a les 14:07."),
])
def test_confirmation_uses_passed_language_table(language, expected):
    policy = {"send_external_comms": True, "language": language,
              "language_table": LANGUAGE_TABLE}
    assert run(policy=policy)["confirmation"] == expected


@pytest.mark.parametrize("outcome,template", [
    ("sent", "Sent at {missing}."),
    ("sent", "Sent at {reason}."),
    ("sent", "Sent at {time:invalid}."),
    ("sent", "Sent at {time[0]}"),
    ("not_sent", "Not sent: {missing}."),
    ("unknown", "Unknown: {missing}."),
    ("sent", "Sent at {time"),
])
def test_invalid_confirmation_template_prevents_send(outcome, template):
    adapter, ledger = FakeMailAdapter(), {}
    table = {**LANGUAGE_TABLE["en"], outcome: template}
    policy = {"send_external_comms": True, "language": "en",
              "language_table": {"en": table}}

    with pytest.raises(ValueError, match="invalid language table"):
        run(adapter=adapter, ledger=ledger, policy=policy)

    assert adapter.sends == []
    assert ledger == {}
