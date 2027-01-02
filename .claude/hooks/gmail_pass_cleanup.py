#!/usr/bin/env python3
"""PostToolUse and PostToolUseFailure hook: close the Gmail approval of a Bash command that ended.

By hand, with --close, it ends the approval of this session whatever its state:
for an approved command that was refused or cut off, which no hook reports.
"""
import os
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
sys.path[:0] = [str(HERE.parent), str(HERE.parents[2] / "lib")]
COMMAND = f"python3 {shlex.quote(str(HERE))} --close"


def by_hand(args):
    session = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
    if args != ["--close"] or not session:
        print(f"Nothing was closed. Run this inside the session whose approval is to end: `{COMMAND}`", file=sys.stderr)
        return 1
    try:
        from gmail_approval import close_approval
        close_approval(session, None)
    except Exception as exc:  # noqa: BLE001 — whatever stands in the way, the reader learns that the approval may still be there
        print(f"Not closed: {exc}. If this session has an open Gmail approval, it ends ten minutes after it was opened. To end it at once, "
              "put right what this error says, then run this command again.", file=sys.stderr)
        return 1
    print("This session has no open Gmail approval now.")
    return 0


def main(args):
    if args:
        return by_hand(args)
    try:
        from _session_integrity import read_hook_input
        from gmail_approval import close_approval
        payload = read_hook_input()
        if payload.get("tool_name") == "Bash" and payload.get("tool_use_id"):  # without an id it would close any
            close_approval(payload.get("session_id"), payload["tool_use_id"])
    except Exception as exc:  # noqa: BLE001 — never disturb a command that already ran; the approval ends after ten minutes
        print(f"[gmail_pass_cleanup] not closed: {exc}. If this session has an open Gmail approval, it ends ten minutes after it was opened. To end "
              f"it at once, first put right what this error says, then run `{COMMAND}` while no approved command of this session is running. "
              "It says whether the approval is closed.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
