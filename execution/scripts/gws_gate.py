#!/usr/bin/env python3
"""Installed in place of gws: asks whether a call may run, then starts the original program.

Which calls need an approval, and whether one is open, is decided in
gmail_call_check.py. A call that may not run ends with exit code 2 and says why
and what to do. A program that cannot be started ends with exit code 127.
"""
import os
import shlex
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REINSTALL = f"In the main folder of an ateles checkout, run again: python3 execution/scripts/install_gws_gate.py --dir {shlex.quote(str(HERE))}"


def _names_gmail(args):
    """For use without the check. The service is found as gws finds it: the first word that does not start with two dashes.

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


def _ask(args):
    """(why this call may not run, or None; whether it used up an approval)."""
    try:
        from gmail_call_check import check
        session = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
        return check(args, os.environ.get("ATELES_ALLOW_GMAIL_SEND"), session)
    except Exception as exc:  # noqa: BLE001 — without the check, no Gmail call can be told apart
        if _names_gmail(args):
            return f"The mail check does not work ({type(exc).__name__}), so it stops every Gmail call. {REINSTALL}", False
        return None, False


def _cannot_start(reason, used=False):
    again = " The approval of this call is used up: after the repair, ask the operator for a new one." if used else ""
    print(f"The original gws program cannot be started ({reason}). Move {HERE / 'gws'} away and install gws again with `npm install -g @googleworkspace/cli`. Then: {REINSTALL}{again}", file=sys.stderr)
    return 127


def main():
    args = sys.argv[1:]
    original = HERE / "gws.ateles-original"
    sys.dont_write_bytecode = True  # leave nothing beside the installed programs
    if not os.access(original, os.X_OK):  # comes first, so that no approval is used up
        return _cannot_start("it is missing or not executable")
    refusal, used = _ask(args)
    if refusal:
        print("This call was not run. Calls before it in the same command or script may have been. " + refusal, file=sys.stderr)
        return 2
    try:
        os.execv(str(original), [str(original)] + args)
    except OSError as exc:
        return _cannot_start(exc, used)


if __name__ == "__main__":
    sys.exit(main())
