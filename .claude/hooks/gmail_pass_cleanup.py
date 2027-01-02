#!/usr/bin/env python3
"""PostToolUse and PostToolUseFailure hook: close the Gmail approval of a Bash command that ended.

By hand, with --close, it ends the approval of this session whatever its state:
for an approved command that was refused or cut off, which no hook reports.
An event that does not name its command closes nothing. That, and a closing that
failed, is shown to the reader with the way to end the approval.
"""
import json
import os
import shlex
import sys
import time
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


def warn(what, first=""):
    """Show a warning to the reader, in the form that Claude Code and Codex both take from a hook."""
    print(json.dumps({"systemMessage": (
        f"[gmail_pass_cleanup] {what}. If this session has an open Gmail approval, it ends ten minutes after it was opened. To end it at once, "
        f"{first}run `{COMMAND}` while no approved command of this session is running. It says whether the approval is closed.")}))


def some_record():
    """Whether any session may have an open approval. An event that does not name its command may not name its session either."""
    from gmail_approval import MAX_AGE, state_dir
    return any(time.time() - path.lstat().st_mtime <= MAX_AGE for path in state_dir().glob("approval-*"))


def main(args):
    if args:
        return by_hand(args)
    try:
        from _session_integrity import read_hook_input
        from gmail_approval import close_approval
        event = read_hook_input()
        ids = event.get("session_id"), event.get("tool_use_id")
        if event.get("tool_name") not in (None, "Bash"):
            return 0
        if all(isinstance(one, str) and one for one in ids):
            close_approval(*ids)
        elif some_record():  # not closed: it may belong to a command that is still running
            warn("a command ended, but its event does not say which one, so no approval was closed")
    except Exception as exc:  # noqa: BLE001 — never disturb a command that already ran; the approval ends after ten minutes
        warn(f"not closed: {exc}", "first put right what this error says, then ")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
