"""Pure, fail-closed interpretation of a staff reply to one approval message.

Within an action, the longest matching vocabulary word wins; equal lengths sort
by the folded word for deterministic precedence.
"""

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


def _fold(value: str) -> str | None:
    if any(unicodedata.decomposition(character).startswith("<") for character in value):
        return None
    return "".join(
        character for character in unicodedata.normalize("NFD", value.casefold())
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
    if folded is None:
        return None
    tokens = sorted(
        (token for word in words if isinstance(word, str) and word.strip()
         if (token := _fold(word))),
        key=lambda token: (-len(token), token),
    )
    for token in tokens:
        if folded == token:
            return ""
        if allow_suffix:
            for boundary, character in enumerate(line):
                if character == " " and _fold(line[:boundary]) == token:
                    return line[boundary:].strip()
    return None


def _valid_vocabulary(vocabulary: Any) -> bool:
    if not isinstance(vocabulary, Mapping):
        return False
    seen: dict[str, str] = {}
    for action in ("approve", "reject", "correct"):
        words = vocabulary.get(action)
        if not isinstance(words, (list, tuple, set)) or not words:
            return False
        for word in words:
            if not isinstance(word, str):
                return False
            token = _fold(word)
            if not token or (token in seen and seen[token] != action):
                return False
            seen[token] = action
    return True


def _aligned_domain(auth: Mapping[str, Any], method: str, sender_address: Any) -> bool:
    if not isinstance(sender_address, str) or sender_address.count("@") != 1:
        return False
    sender_domain = _canonical_domain(sender_address.rsplit("@", 1)[1])
    authenticated_domain = auth.get(method + "_domain")
    return (auth.get(method) == "pass" and sender_domain is not None
            and _canonical_domain(authenticated_domain) == sender_domain)


def _canonical_domain(domain: Any) -> str | None:
    if not isinstance(domain, str):
        return None
    name = domain
    if not name:
        return None
    try:
        ascii_name = name.encode("idna").decode("ascii")
        decoded_name = ascii_name.encode("ascii").decode("idna")
    except UnicodeError:
        return None
    # The standard codec applies compatibility mappings. Reject lossy mappings
    # so distinct names (such as sharp s and ss) cannot share an identity.
    ascii_lower = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
    if (not name.isascii()
            and unicodedata.normalize("NFC", decoded_name).translate(ascii_lower) !=
            unicodedata.normalize("NFC", name).translate(ascii_lower)):
        return None
    canonical = ascii_name.translate(ascii_lower)
    if len(canonical) > 253:
        return None
    for label in canonical.split("."):
        if (not 1 <= len(label) <= 63 or label[0] == "-" or label[-1] == "-"
                or re.fullmatch(r"[a-z0-9-]+", label) is None):
            return None
    return canonical


def _registered_approver(addresses: Any, sender_address: str) -> Any:
    if not isinstance(addresses, Mapping):
        return None
    local, domain = sender_address.rsplit("@", 1)
    sender_domain = _canonical_domain(domain)
    if sender_domain is None:
        return None
    matches = []
    for address, approver in addresses.items():
        if not _valid_sender_address(address):
            return None
        registered_local, registered_domain = address.rsplit("@", 1)
        canonical_registered = _canonical_domain(registered_domain)
        if (not isinstance(approver, Mapping)
                or type(approver.get("approver_id")) is not str
                or not approver["approver_id"].strip()
                or type(approver.get("display_name")) is not str
                or not approver["display_name"].strip()):
            return None
        if registered_local == local and canonical_registered == sender_domain:
            matches.append(approver)
    return matches[0] if len(matches) == 1 else None


def _valid_sender_address(sender_address: Any) -> bool:
    if type(sender_address) is not str or sender_address.count("@") != 1:
        return False
    local, domain = sender_address.rsplit("@", 1)
    return bool(local and not any(character.isspace() for character in local)
                and _canonical_domain(domain) is not None)


def interpret_approval_reply(
    reply: Mapping[str, Any],
    approval: Mapping[str, Any],
    binding: Mapping[str, Any],
    vocabulary: Mapping[str, Any],
    staleness: Mapping[str, Any],
    now: datetime,
) -> ApprovalReplyResult:
    """Decide one reply; the caller alone may resolve a checkpoint or create a draft."""
    if not isinstance(reply, Mapping):
        return ApprovalReplyResult("refused_unauthenticated")
    sender_address = reply.get("sender_address")
    if not _valid_sender_address(sender_address):
        return ApprovalReplyResult("refused_unauthenticated")
    auth = reply.get("auth_results")
    if not isinstance(auth, Mapping) or any(
        not isinstance(auth.get(field), str)
        or auth.get(field) not in {"pass", "fail", "none", "unreadable"}
        for field in ("spf", "dkim", "dmarc")
    ) or any(
        field in auth and _canonical_domain(auth[field]) is None
        for field in ("spf_domain", "dkim_domain")
    ):
        return ApprovalReplyResult("refused_unauthenticated")
    if auth["dmarc"] in {"fail", "unreadable"}:
        return ApprovalReplyResult("refused_unauthenticated")
    if not (auth["dmarc"] == "pass"
            or (_aligned_domain(auth, "spf", sender_address)
                and _aligned_domain(auth, "dkim", sender_address))):
        return ApprovalReplyResult("refused_unauthenticated")

    if not isinstance(binding, Mapping):
        return ApprovalReplyResult("refused_not_approver")
    addresses = binding.get("registered_addresses")
    allowed = binding.get("resolve_allowed")
    if (not isinstance(allowed, (set, frozenset, list, tuple))
            or any(type(value) is not str or not value.strip() for value in allowed)):
        return ApprovalReplyResult("refused_not_approver")
    approver = _registered_approver(addresses, sender_address)
    approver_id = approver.get("approver_id") if isinstance(approver, Mapping) else None
    name = approver.get("display_name") if isinstance(approver, Mapping) else None
    if (not isinstance(approver_id, str) or not approver_id
            or not isinstance(name, str) or not name
            or approver_id not in allowed):
        return ApprovalReplyResult("refused_not_approver")

    if not isinstance(approval, Mapping):
        return ApprovalReplyResult("observation_unknown", "missing_or_wrong_correlation")
    correlation = reply.get("correlates_to")
    if (not isinstance(correlation, Mapping)
            or not isinstance(correlation.get("approval_message_id"), str)
            or not correlation["approval_message_id"]
            or not isinstance(correlation.get("draft_id"), str)
            or not correlation["draft_id"]
            or type(correlation.get("draft_version")) is not int
            or not isinstance(approval.get("draft_id"), str)
            or not approval["draft_id"]
            or type(approval.get("draft_version")) is not int
            or correlation["approval_message_id"] != approval.get("approval_message_id")
            or correlation["draft_id"] != approval["draft_id"]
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
    if not _valid_vocabulary(vocabulary):
        return ApprovalReplyResult("observation_unknown", "invalid_vocabulary")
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
    if not isinstance(staleness, Mapping):
        return ApprovalReplyResult("refused_stale", "invalid_staleness_data")
    created = staleness.get("draft_created_at")
    last_message = staleness.get("patient_last_message_at")
    max_age = staleness.get("max_draft_age")
    if staleness.get("draft_inputs_changed") is not False:
        return ApprovalReplyResult("refused_stale", "draft_inputs_changed")
    if (not isinstance(created, datetime) or not isinstance(last_message, datetime)
            or not isinstance(now, datetime)
            or not isinstance(max_age, timedelta) or max_age < timedelta(0)):
        return ApprovalReplyResult("refused_stale", "invalid_staleness_data")
    try:
        if created > now:
            return ApprovalReplyResult("refused_stale", "invalid_staleness_data")
        if now - created > max_age:
            return ApprovalReplyResult("refused_stale", "draft_too_old")
        if last_message > created:
            return ApprovalReplyResult("refused_stale", "new_patient_message")
    except (TypeError, ValueError):
        return ApprovalReplyResult("refused_stale", "invalid_staleness_data")
    return ApprovalReplyResult(action, resolved_by_name=name)
