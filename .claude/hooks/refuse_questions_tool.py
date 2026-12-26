#!/usr/bin/env python3
"""PreToolUse: route questions to the assigned Decisions desk session.

Only a valid role record matched by the hook's exact session id can authorize
the desk. Unknown or unreadable authorization state denies the tool call.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


QUESTION_TOOL = "AskUserQuestion"
DESK_ROLE = "decisions desk"
GUIDANCE = (
    "AskUserQuestion is reserved for the Decisions desk. Create a Neotoma "
    "decision_request with the full question, options, implications, and "
    "recommendation; send a message to the Decisions desk with that request. "
    "End this turn with the exact line [decisions-unposed] sent to decisions."
)


def is_decisions_desk_role(role: object) -> bool:
    return isinstance(role, str) and role.strip().casefold() == DESK_ROLE


def deny(reason: str = GUIDANCE) -> int:
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))
    return 2


def main() -> int:
    from _session_integrity import read_hook_input
    from reinject_working_method import assigned_role_record

    try:
        event = read_hook_input(strict=True)
    except ValueError:
        return deny("Could not parse hook stdin; AskUserQuestion is denied. " + GUIDANCE)
    tool_name = event.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name:
        return deny("Hook event has no tool name; AskUserQuestion is denied. " + GUIDANCE)
    if tool_name != QUESTION_TOOL:
        return 0
    session_id = event.get("session_id")
    record, _ = assigned_role_record(session_id)
    if record is not None and is_decisions_desk_role(record.get("role")):
        return 0
    return deny()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 — unknown authorization must fail closed
        sys.exit(deny())
