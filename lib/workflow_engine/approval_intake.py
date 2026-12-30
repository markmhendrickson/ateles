"""Pure intake decision for one staff reply and one current draft."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

from lib.workflow_engine.approval_reply import (
    _unquoted_lines,
    _valid_sender_address,
    interpret_approval_reply,
)


@dataclass(frozen=True)
class ApprovalIntakeResult:
    kind: str
    reason: str
    approver: str | None = None
    text: str | None = None
    draft_id: str | None = None
    draft_version: int | None = None
    content_digest: str | None = None


def _refuse(reason: str) -> ApprovalIntakeResult:
    return ApprovalIntakeResult("refused", reason)


def _accept(
    message: Any,
    draft: Any,
    staff_registry: Any,
    now: Any,
    max_age: Any,
    vocabulary: Any,
) -> ApprovalIntakeResult:
    if not isinstance(message, dict):
        return _refuse("malformed_message")
    sender = message.get("from_address")
    auth = message.get("authentication_results")
    received = message.get("received_at")
    body = message.get("body")
    reference = message.get("draft_reference")
    if (not _valid_sender_address(sender) or "+" in sender.split("@", 1)[0]
            or not isinstance(auth, dict)
            or not isinstance(received, datetime)
            or not isinstance(body, str)
            or not isinstance(reference, dict)
            or type(reference.get("draft_id")) is not str
            or not reference["draft_id"]
            or type(reference.get("draft_version")) is not int):
        return _refuse("malformed_message")

    if not isinstance(staff_registry, Mapping):
        return _refuse("invalid_staff_registry")
    normalized: dict[str, dict[str, str]] = {}
    for address, name in staff_registry.items():
        if (not _valid_sender_address(address)
                or "+" in address.split("@", 1)[0]
                or type(name) is not str or not name.strip()
                or address.lower() in normalized):
            return _refuse("invalid_staff_registry")
        normalized[address.lower()] = {
            "approver_id": address.lower(), "display_name": name,
        }
    approver = normalized.get(sender.lower())
    if approver is None:
        return _refuse("sender_not_registered")
    if any(auth.get(method) != "pass" for method in ("spf", "dkim", "dmarc")):
        return _refuse("authentication_failed")

    if (not isinstance(draft, dict)
            or type(draft.get("draft_id")) is not str or not draft["draft_id"]
            or type(draft.get("draft_version")) is not int
            or draft.get("state") != "awaiting_approval"
            or type(draft.get("content_digest")) is not str
            or len(draft["content_digest"]) != 64
            or any(character not in "0123456789abcdef" for character in draft["content_digest"])
            or not isinstance(draft.get("approval_requested_at"), datetime)):
        return _refuse("invalid_draft")
    if reference["draft_id"] != draft["draft_id"]:
        return _refuse("draft_mismatch")
    if reference["draft_version"] != draft["draft_version"]:
        return _refuse("stale_draft")

    requested = draft["approval_requested_at"]
    if (not isinstance(now, datetime) or not isinstance(max_age, timedelta)
            or max_age <= timedelta(0)):
        return _refuse("invalid_freshness")
    try:
        if any(value.utcoffset() is None for value in (requested, received, now)):
            return _refuse("invalid_freshness")
        if requested > now or received > now:
            return _refuse("future_message")
        if received <= requested or now - received > max_age:
            return _refuse("stale_message")
    except (TypeError, ValueError, OverflowError):
        return _refuse("malformed_message")

    # The existing interpreter owns vocabulary, quote boundaries, and action
    # interpretation. The synthetic correlation token is local to this pure
    # call; equality of the actual draft id and version was checked above.
    token = "approval-intake"
    interpreted = interpret_approval_reply(
        {"sender_address": sender.lower(), "auth_results": auth, "text": body,
         "correlates_to": {"approval_message_id": token,
                           "draft_id": draft["draft_id"],
                           "draft_version": draft["draft_version"]}},
        {"approval_message_id": token, "draft_id": draft["draft_id"],
         "draft_version": draft["draft_version"], "status": "open",
         "urgent": False},
        {"registered_addresses": normalized,
         "resolve_allowed": {approver["approver_id"]}},
        vocabulary,
        {"draft_created_at": requested, "patient_last_message_at": requested,
         "draft_inputs_changed": False, "max_draft_age": max_age},
        now,
    )
    if interpreted.kind == "approve":
        # A second line or a quoted approval creates ambiguity even when the
        # interpreter correctly identified the first unquoted word.
        if len(_unquoted_lines(body)) != 1 or len(body.splitlines()) != 1:
            return _refuse("ambiguous_reply")
        return ApprovalIntakeResult(
            "approved", "approved", approver["display_name"],
            draft_id=draft["draft_id"], draft_version=draft["draft_version"],
            content_digest=draft["content_digest"],
        )
    if interpreted.kind == "correct" and interpreted.text:
        return ApprovalIntakeResult(
            "revise", "change_requested", approver["display_name"],
            text=interpreted.text, draft_id=draft["draft_id"],
            draft_version=draft["draft_version"],
            content_digest=draft["content_digest"],
        )
    return _refuse("unrecognized_reply")


def accept_approval_message(
    message: dict,
    draft: dict,
    staff_registry: Mapping[str, str],
    now: datetime,
    *,
    max_age: timedelta,
    vocabulary: Mapping[str, Any],
) -> ApprovalIntakeResult:
    """Decide one already-parsed reply without side effects or raw-body output."""
    try:
        return _accept(message, draft, staff_registry, now, max_age, vocabulary)
    except Exception:
        return _refuse("malformed_message")
