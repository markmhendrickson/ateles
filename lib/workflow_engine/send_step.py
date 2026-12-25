"""Customer-reply send with injected adapter and ledger.

The mapping ledger is keyed by ``(draft_id, draft_version)``. A provisional
unknown record prevents retry after an interrupted send. A real integration
must provide durable, atomic ledger semantics.
"""

from __future__ import annotations

from typing import Protocol


class MailAdapter(Protocol):
    def send(self, message: object) -> str | None: ...

    def read_back(self, provider_id: str) -> dict | None: ...


def _confirmation(record: dict, policy: dict) -> str:
    templates = policy["language_table"][policy["language"]]
    outcome = record["result"]
    if outcome == "sent":
        return templates["sent"].format(time=record["time"][11:16])
    if outcome == "not_sent":
        return templates["not_sent"].format(reason=record["reason_category"])
    return templates["unknown"]


def _response(record: dict, policy: dict) -> dict:
    outcome = record["result"]
    return {"result": outcome, "reason_category": record["reason_category"],
            "time": record["time"], "do_not_resend": outcome == "unknown",
            "confirmation": _confirmation(record, policy)}


def send_step(approval_decision: dict, draft: dict, policy: dict,
              adapter: MailAdapter, ledger: dict, now) -> dict:
    """Send only an exactly approved draft; return only categorized outcomes."""
    # Validate the presentation input before the irreversible operation.
    templates = policy["language_table"][policy["language"]]
    for outcome in ("sent", "not_sent", "unknown"):
        if not isinstance(templates[outcome], str):
            raise ValueError("invalid language table")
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

    key = (draft_id, version)
    if key in ledger:
        prior = ledger[key]
        if (not isinstance(prior, dict) or prior.get("key") != key or
                prior.get("result") not in ("sent", "not_sent", "unknown") or
                "reason_category" not in prior or "time" not in prior or
                prior["reason_category"] not in
                (None, "adapter_refused", "provider_refused", "send_unknown",
                 "read_back_unknown") or
                (prior["result"] == "sent" and not isinstance(prior["time"], str))):
            return _response({"result": "unknown", "reason_category": "ledger_unknown",
                              "time": None}, policy)
        return _response(prior, policy)

    # Reserve before the irreversible operation. Failure here propagates and
    # prevents any adapter call. An interrupted or failed final write stays unknown.
    record = {"draft_id": draft_id, "draft_version": version, "key": key,
              "provider_id": None, "result": "unknown", "time": None,
              "reason_category": "send_unknown"}
    ledger[key] = record.copy()

    try:
        provider_id = adapter.send(draft["message"])
    except Exception:
        return _response(record, policy)

    if provider_id is None:
        record.update(result="not_sent", reason_category="adapter_refused")
    elif isinstance(provider_id, str) and provider_id:
        record["provider_id"] = provider_id
        record["reason_category"] = "read_back_unknown"
        try:
            read_back = adapter.read_back(provider_id)
        except Exception:
            read_back = None
        if (isinstance(read_back, dict) and
                read_back.get("provider_id") == provider_id):
            if read_back.get("status") == "sent":
                record.update(result="sent", time=now.isoformat(),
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
