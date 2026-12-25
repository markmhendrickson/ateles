#!/usr/bin/env python3
"""PreToolUse: route questions to the assigned Decisions desk session.

Only a valid role record matched by the hook's exact session id can identify
the desk or a different role. Unknown records fail open with the other hooks.
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


QUESTION_TOOL = "AskUserQuestion"
DESK_ROLE_RE = re.compile(r"^(?:you are (?:the )?|the )?decisions desk\b", re.I)
GUIDANCE = (
    "AskUserQuestion is reserved for the Decisions desk. Create a Neotoma "
    "decision_request with the full question, options, implications, and "
    "recommendation; send a message to the Decisions desk with that request. "
    "End this turn with the exact line [decisions-unposed] sent to decisions."
)


def main() -> int:
    from _session_integrity import read_hook_input
    from reinject_working_method import assigned_role_record

    event = read_hook_input()
    if event.get("tool_name") != QUESTION_TOOL:
        return 0
    session_id = event.get("session_id")
    record, _ = assigned_role_record(session_id)
    if record is None or DESK_ROLE_RE.search(record["role"].strip()):
        return 0
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": GUIDANCE,
        }
    }))
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 — fail open on any hook error
        sys.exit(0)
