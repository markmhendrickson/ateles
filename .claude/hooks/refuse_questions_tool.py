#!/usr/bin/env python3
"""PreToolUse: route assigned sessions' questions to the Decisions desk.

For this exact session id: a missing role record allows AskUserQuestion; a
valid Decisions desk record allows it; a valid other-role record refuses it.
An existing but damaged record (including unreadable, malformed, oversized,
missing fields, a directory, or a different session id) refuses it with the
record path and repair instructions. Unreadable hook input and internal errors
also refuse it. A session without a role record is outside this rule.
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


QUESTION_TOOL = "AskUserQuestion"
DESK_ROLE = "Decisions desk"
GUIDANCE = (
    "AskUserQuestion is reserved for the Decisions desk. Create a Neotoma "
    "decision_request with the full question, options, implications, and "
    "recommendation; send a message to the Decisions desk with that request. "
    "End this turn with the exact line [decisions-unposed] sent to decisions."
)


def deny(reason: str) -> int:
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }))
    return 2


def _absent(path: Path) -> bool:
    """True only when the lookup itself says there is no such file."""
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    except OSError:  # e.g. a folder this process may not search
        return False
    return False


def main() -> int:
    from _session_integrity import read_hook_input, state_path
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
    if not isinstance(session_id, str) or not session_id:
        return deny("Hook event has no session id; AskUserQuestion is denied. " + GUIDANCE)
    try:
        path = state_path(session_id + "-role")
        record, invalid = assigned_role_record(session_id)
    except OSError:
        root = os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).resolve().parent.parent.parent
        safe = "".join(c for c in session_id + "-role" if c.isalnum() or c in "-_")
        path = Path(root) / ".claude" / ".session_state" / f"{safe}.json"
        record, invalid = None, True
    if invalid or (record is None and not _absent(path)):
        return deny(
            f"The assigned-role record is damaged at {path}. The Decisions desk "
            "must repair that record before asking through this tool; any other "
            "session must send its question to the Decisions desk. " + GUIDANCE
        )
    if record is None or record["role"] == DESK_ROLE:
        return 0
    return deny(GUIDANCE)


def run() -> None:
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001 — this hook only guards the matched tool
        sys.exit(deny("AskUserQuestion denied after an internal error. " + GUIDANCE))


if __name__ == "__main__":
    run()
