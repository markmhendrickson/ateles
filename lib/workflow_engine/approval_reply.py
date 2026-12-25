"""Pure, fail-closed interpretation of a staff reply to one approval message."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
import unicodedata
from typing import Any, Mapping


@dataclass(frozen=True)
class ApprovalReplyResult:
    kind: str
    reason: str | None = None
    text: str | None = None
    resolved_by_name: str | None = None
    by_name: str | None = None


def _fold(value: str) -> str:
    return "".join(
        character for character in unicodedata.normalize("NFKD", value.casefold())
        if not unicodedata.combining(character)
    ).strip()


def _unquoted_lines(text: str) -> list[str]:
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if (stripped.startswith(">") or stripped.lower().startswith("-----original")
                or re.match(r"^On\s+.+\s+wrote:\s*$", stripped, re.IGNORECASE)):
            break
        if stripped:
            lines.append(stripped)
    return lines


def _word_match(line: str, words: Any, *, allow_suffix: bool) -> str | None:
    if not isinstance(words, (list, tuple, set)):
        return None
    folded = _fold(line)
    for word in words:
        if not isinstance(word, str) or not word.strip():
            continue
        token = _fold(word)
        if folded == token:
            return ""
        if allow_suffix and folded.startswith(token + " "):
            return line[len(word.strip()):].strip()
    return None


def interpret_approval_reply(
    reply: Mapping[str, Any],
    approval: Mapping[str, Any],
    binding: Mapping[str, Any],
    vocabulary: Mapping[str, Any],
    staleness: Mapping[str, Any],
    now: datetime,
) -> ApprovalReplyResult:
    """Decide one reply; the caller alone may resolve a checkpoint or create a draft."""
    auth = reply.get("auth_results")
    if not isinstance(auth, Mapping) or any(
        not isinstance(auth.get(field), str)
        or auth.get(field) not in {"pass", "fail", "none", "unreadable"}
        for field in ("spf", "dkim", "dmarc")
    ):
        return ApprovalReplyResult("refused_unauthenticated")
    if not (auth["dmarc"] == "pass" or auth["spf"] == auth["dkim"] == "pass"):
        return ApprovalReplyResult("refused_unauthenticated")

    addresses = binding.get("registered_addresses")
    allowed = binding.get("resolve_allowed")
    name = addresses.get(reply.get("sender_address")) if isinstance(addresses, Mapping) else None
    if (not isinstance(name, str) or not name
            or not isinstance(allowed, (set, frozenset, list, tuple))
            or name not in allowed):
        return ApprovalReplyResult("refused_not_approver")

    correlation = reply.get("correlates_to")
    if (not isinstance(correlation, Mapping)
            or not correlation.get("approval_message_id")
            or not correlation.get("draft_version")
            or correlation["approval_message_id"] != approval.get("approval_message_id")
            or correlation["draft_version"] != approval.get("draft_version")):
        return ApprovalReplyResult("observation_unknown", "missing_or_wrong_correlation")

    status = approval.get("status")
    if status == "resolved":
        return ApprovalReplyResult("already_handled", by_name=approval.get("resolved_by"))
    if status == "stale" or status == "timed_out":
        return ApprovalReplyResult("refused_stale", "approval_" + status)
    if status != "open":
        return ApprovalReplyResult("observation_unknown", "unknown_status")

    body = reply.get("text")
    lines = _unquoted_lines(body) if isinstance(body, str) else []
    if not lines:
        return ApprovalReplyResult("observation_unknown", "unrecognized_reply")
    first = lines[0]
    if _word_match(first, vocabulary.get("approve"), allow_suffix=False) is not None:
        action = "approve"
        payload = None
    else:
        rejection = _word_match(first, vocabulary.get("reject"), allow_suffix=True)
        correction = _word_match(first, vocabulary.get("correct"), allow_suffix=True)
        if rejection is not None:
            return ApprovalReplyResult("reject", reason=rejection or None, resolved_by_name=name)
        if correction:
            payload = "\n".join([correction, *lines[1:]])
            return ApprovalReplyResult("correct", text=payload, resolved_by_name=name)
        return ApprovalReplyResult("observation_unknown", "unrecognized_reply")

    if approval.get("urgent") is not False:
        return ApprovalReplyResult("refused_urgent_no_draft")
    created = staleness.get("draft_created_at")
    last_message = staleness.get("patient_last_message_at")
    max_age = staleness.get("max_draft_age")
    if staleness.get("draft_inputs_changed") is not False:
        return ApprovalReplyResult("refused_stale", "draft_inputs_changed")
    if (not isinstance(created, datetime) or not isinstance(now, datetime)
            or not isinstance(max_age, timedelta) or max_age < timedelta(0)):
        return ApprovalReplyResult("refused_stale", "invalid_staleness_data")
    try:
        if created > now:
            return ApprovalReplyResult("refused_stale", "invalid_staleness_data")
        if now - created > max_age:
            return ApprovalReplyResult("refused_stale", "draft_too_old")
        if not isinstance(last_message, datetime) or last_message > created:
            return ApprovalReplyResult("refused_stale", "new_patient_message")
    except (TypeError, ValueError):
        return ApprovalReplyResult("refused_stale", "invalid_staleness_data")
    return ApprovalReplyResult(action, resolved_by_name=name)
