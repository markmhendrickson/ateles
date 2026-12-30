#!/usr/bin/env python3
"""Installed in place of gws; guarded Gmail calls consume one approval each.

Every other call goes to the original program as it is. A guarded call without
its approval ends with exit code 2 and says why and what to do; nothing is sent.
"""
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REINSTALL = f"Run execution/scripts/install_gws_gate.py --dir {HERE} again."


def _refusal(args, original):
    """Why this call may not run, or None. Uses up the approval of a guarded call that may."""
    try:
        from gmail_calls import gated_action
        action = gated_action(args)
    except Exception as exc:  # noqa: BLE001 — without the list, no Gmail call can be told apart
        if any(arg == "gmail" or arg.startswith("gmail:") for arg in args):
            return f"The mail check cannot read its list of calls ({type(exc).__name__}), so it stops every Gmail call. {REINSTALL}"
        return None
    if action is None:
        return None
    value = os.environ.get("ATELES_ALLOW_GMAIL_SEND")
    if value != "1":
        return (f"This Gmail call ({action}) needs its own approval; one approval covers one call. Show the operator exactly what it does; "
                "after their yes, start the command with ATELES_ALLOW_GMAIL_SEND=1 in front of it.")
    session = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
    if not session:
        return (f"This Gmail call ({action}) has no session, and an approval belongs to a session. "
                "Run it from the Claude or Codex session in which the operator approved it.")
    if not os.access(original, os.X_OK):
        return None  # the start below reports it; the approval is not used up
    try:
        from gmail_approval import use_approval
        approved = use_approval(action, session_id=session, approval_value=value)
    except ImportError:
        return f"The mail check cannot load its approval record, so it stops this Gmail call ({action}). {REINSTALL}"
    except Exception as exc:  # noqa: BLE001 — any doubt about the approval stops the call
        if type(exc).__name__ == "DamagedApprovalError":
            return ("The approval record of this session is damaged. Wait ten minutes, "
                    "then ask the operator again and start the command again.")
        return (f"The approval record cannot be used ({exc}). Check the folder ~/.local/state/ateles/gmail-gate, "
                "then ask the operator again and start the command again.")
    if not approved:
        return (f"No open approval covers this Gmail call ({action}). One approval covers one call of the kind that "
                "the approved command shows, for ten minutes. Ask the operator again and start the command again.")
    return None


def main():
    args = sys.argv[1:]
    original = HERE / "gws.ateles-original"
    sys.dont_write_bytecode = True  # leave nothing beside the installed programs
    refusal = _refusal(args, original)
    if refusal:
        print(refusal + " Nothing was sent or changed.", file=sys.stderr)
        return 2
    try:
        os.execv(str(original), [str(original)] + args)
    except OSError as exc:
        print(f"The original gws program cannot be started ({exc}). Install gws again with npm. {REINSTALL}", file=sys.stderr)
        return 127


if __name__ == "__main__":
    sys.exit(main())
