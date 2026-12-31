#!/usr/bin/env python3
"""Installed in place of gws; guarded Gmail calls consume one approval each.

Every other call goes to the original program as it is. A guarded call without
its approval is not run: it ends with exit code 2 and says why and what to do.
"""
import os
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REINSTALL = f"In the main folder of an ateles checkout, run again: python3 execution/scripts/install_gws_gate.py --dir {shlex.quote(str(HERE))}"


def _names_gmail(args):
    """For use without the list. The service is found as gws finds it: the first word that does not start with two dashes.

    Before the service only --api-version has a value. After any other option gws takes the next word as the service:
    `gws --format gmail drive` is a Gmail call, and to read gmail as a value there would let Gmail calls through.
    """
    words = iter(args)
    for word in words:
        if word == "--api-version":
            next(words, None)
        elif not word.startswith("--"):
            return word == "gmail" or word.startswith("gmail:")
    return False


def _refusal(args):
    """Why this call may not run, or None. Uses up the approval of a guarded call that may."""
    try:
        from gmail_calls import gated_action
        action = gated_action(args)
    except Exception as exc:  # noqa: BLE001 — without the list, no Gmail call can be told apart
        if _names_gmail(args):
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
    try:
        from gmail_approval import use_approval
    except Exception:  # noqa: BLE001 — a broken module is as good as a missing one
        return f"The mail check cannot load its approval record, so it stops this Gmail call ({action}). {REINSTALL}"
    try:
        approved = use_approval(action, session_id=session, approval_value=value)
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


def _cannot_start(reason):
    print(f"The original gws program cannot be started ({reason}). Install gws again with npm. Then: {REINSTALL}", file=sys.stderr)
    return 127


def main():
    args = sys.argv[1:]
    original = HERE / "gws.ateles-original"
    sys.dont_write_bytecode = True  # leave nothing beside the installed programs
    if not os.access(original, os.X_OK):  # comes first, so that no approval is used up
        return _cannot_start("it is missing or not executable")
    refusal = _refusal(args)
    if refusal:
        print("This call was not run. Calls before it in the same command or script may have been. " + refusal, file=sys.stderr)
        return 2
    try:
        os.execv(str(original), [str(original)] + args)
    except OSError as exc:
        return _cannot_start(exc)


if __name__ == "__main__":
    sys.exit(main())
