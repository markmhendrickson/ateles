"""Customer-reply send with injected adapter and ledger.

The mapping ledger is keyed by ``(draft_id, draft_version)``. Each reserved or
final record holds ids, version, key, result, time, reason category, and content digest.
The content digest is a one-way digest computed with SHA-256 over the approved
content; the approved content itself is never stored. It binds a recorded outcome
to that content so a changed message cannot replay the prior outcome. The ledger's
``setdefault`` must atomically create the provisional unknown record or return
the existing record. A real integration must provide durable, atomic claim semantics.
"""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from hmac import compare_digest
import json
from string import Formatter
from typing import Protocol


class MailAdapter(Protocol):
    def send(self, message: object) -> str | None: ...

    def read_back(self, provider_id: str) -> dict | None: ...


def _approved_message_snapshot(message: object) -> tuple[str, dict] | None:
    if not isinstance(message, dict) or not isinstance(message.get("body"), str):
        return None
    recipients = message.get("to")
    if not (isinstance(recipients, str) and bool(recipients) or
            isinstance(recipients, list) and bool(recipients) and
            all(isinstance(item, str) and bool(item) for item in recipients)):
        return None
    try:
        content = json.dumps(message, sort_keys=True, separators=(",", ":"),
                             ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError, UnicodeError):
        return None
    return sha256(content).hexdigest(), json.loads(content)


def _valid_time(value: object) -> bool:
    if not isinstance(value, str) or "T" not in value:
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _valid_record(record: object, key: tuple, draft_id: object,
                  version: object, content_hash: str) -> bool:
    if (not isinstance(record, dict) or
            set(record) != {"draft_id", "draft_version", "key", "result",
                            "time", "reason_category", "content_hash"} or
            record.get("key") != key):
        return False
    if (type(record.get("draft_id")) is not type(draft_id) or
            record.get("draft_id") != draft_id or
            type(record.get("draft_version")) is not type(version) or
            record.get("draft_version") != version):
        return False
    stored_hash = record.get("content_hash")
    if not isinstance(stored_hash, str) or not compare_digest(stored_hash, content_hash):
        return False
    result = record.get("result")
    reason = record.get("reason_category")
    time = record.get("time")
    if result == "sent":
        return reason is None and _valid_time(time)
    if result == "not_sent":
        return (reason in ("adapter_refused", "provider_refused") and
                (time is None or _valid_time(time)))
    if result == "unknown":
        return reason in ("send_unknown", "read_back_unknown") and time is None
    return False


def _confirmation(record: dict, policy: dict) -> str:
    templates = policy["language_table"][policy["language"]]
    outcome = record["result"]
    if outcome == "sent":
        return templates["sent"].format(time=record["time"][11:16])
    if outcome == "not_sent":
        return templates["not_sent"].format(reason=record["reason_category"])
    return templates["unknown"]


def _validate_templates(templates: dict) -> None:
    allowed_fields = {"sent": "time", "not_sent": "reason", "unknown": None}
    formatter = Formatter()
    try:
        for outcome, allowed_field in allowed_fields.items():
            template = templates[outcome]
            if not isinstance(template, str):
                raise ValueError("invalid language table")
            for _, field, format_spec, conversion in formatter.parse(template):
                if field is not None and (field != allowed_field or
                                          format_spec or conversion):
                    raise ValueError("invalid language table")
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("invalid language table") from exc


def _response(record: dict, policy: dict) -> dict:
    outcome = record["result"]
    return {"result": outcome, "reason_category": record["reason_category"],
            "time": record["time"], "do_not_resend": outcome == "unknown",
            "confirmation": _confirmation(record, policy)}


def send_step(approval_decision: dict, draft: dict, policy: dict,
              adapter: MailAdapter, ledger: dict, now) -> dict:
    """Send only an exactly approved draft; return only categorized outcomes."""
    # Validate the presentation input before the irreversible operation.
    _validate_templates(policy["language_table"][policy["language"]])
    if policy.get("send_external_comms") is not True:
        return _response({"result": "not_sent", "reason_category": "sending_off",
                          "time": None}, policy)

    draft_id, version = draft.get("draft_id"), draft.get("draft_version")
    if (approval_decision.get("kind") != "approve" or not draft_id or
            version is None or
            type(approval_decision.get("draft_id")) is not type(draft_id) or
            approval_decision.get("draft_id") != draft_id or
            type(approval_decision.get("draft_version")) is not type(version) or
            approval_decision.get("draft_version") != version):
        return _response({"result": "not_sent", "reason_category": "approval_mismatch",
                          "time": None}, policy)

    approved_hash = approval_decision.get("content_hash")
    snapshot = _approved_message_snapshot(draft.get("message"))
    if (not isinstance(approved_hash, str) or snapshot is None or
            not compare_digest(approved_hash, snapshot[0])):
        return _response({"result": "not_sent", "reason_category": "content_mismatch",
                          "time": None}, policy)

    content_digest = snapshot[0]
    sent_time = now.isoformat()
    if not _valid_time(sent_time):
        raise ValueError("invalid send time")

    key = (draft_id, version)
    # A failed claim prevents any adapter call. An interrupted or failed final
    # write leaves the claimed unknown record in place.
    record = {"draft_id": draft_id, "draft_version": version, "key": key,
              "content_hash": content_digest,
              "result": "unknown", "time": None, "reason_category": "send_unknown"}
    claim = record.copy()
    prior = ledger.setdefault(key, claim)
    if prior is not claim:
        if not _valid_record(prior, key, draft_id, version, content_digest):
            return _response({"result": "unknown", "reason_category": "ledger_unknown",
                              "time": None}, policy)
        return _response(prior, policy)

    try:
        provider_id = adapter.send(snapshot[1])
    except Exception:
        return _response(record, policy)

    if provider_id is None:
        record.update(result="not_sent", reason_category="adapter_refused")
    elif isinstance(provider_id, str) and provider_id:
        record["reason_category"] = "read_back_unknown"
        try:
            read_back = adapter.read_back(provider_id)
        except Exception:
            read_back = None
        if (isinstance(read_back, dict) and
                read_back.get("provider_id") == provider_id):
            if read_back.get("status") == "sent":
                record.update(result="sent", time=sent_time,
                              reason_category=None)
            elif read_back.get("status") == "refused":
                record.update(result="not_sent", reason_category="provider_refused")

    try:
        ledger[key] = record.copy()
    except Exception:
        # The prior reservation is the only safely repeatable result.
        record = {"result": "unknown", "reason_category": "send_unknown",
                  "time": None}
    return _response(record, policy)
