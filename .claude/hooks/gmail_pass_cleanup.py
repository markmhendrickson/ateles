#!/usr/bin/env python3
"""PostToolUse and PostToolUseFailure hook: close the Gmail approval of a Bash command that ended.

By hand, with --close, it ends the approval of this session whatever its state:
for an approved command that was refused or cut off, which no hook reports.
"""
import os
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import read_hook_input  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))


def main(args):
    if args:
        session = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
        if args != ["--close"] or not session:
            print("Usage, in the session whose approval is to end: gmail_pass_cleanup.py --close", file=sys.stderr)
            return 1
        from gmail_approval import close_approval
        close_approval(session, None)
        print("This session has no open Gmail approval now.")
        return 0
    try:
        from gmail_approval import close_approval
        payload = read_hook_input()
        if payload.get("tool_name") == "Bash" and payload.get("tool_use_id"):  # without an id it would close any
            close_approval(payload.get("session_id"), payload["tool_use_id"])
    except Exception as exc:  # noqa: BLE001 — never disturb a command that already ran; the approval ends after ten minutes
        print(f"[gmail_pass_cleanup] the approval was not closed: {exc}. It ends ten minutes after it was opened. To end it now, run "
              f"`python3 {shlex.quote(str(Path(__file__).resolve()))} --close` while no approved command of this session is running.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
