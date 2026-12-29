#!/usr/bin/env python3
"""Installed in place of gws; guarded Gmail calls consume one approval pass."""
import os
import sys
from pathlib import Path

def main():
    def refuse():
        print("This Gmail message needs its own approval. One approval covers one call. "
              "Prefix the command that starts it with ATELES_ALLOW_GMAIL_SEND=1.", file=sys.stderr)
        return 2

    args = sys.argv[1:]
    real = Path(__file__).resolve().with_name("gws.ateles-original")
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from gmail_gate import DamagedPassError, use_approval, is_gated_call
        gated = is_gated_call(args)
    except Exception:
        gated = any(arg == "gmail" or arg.startswith("gmail:") for arg in args)
    if gated:
        try:
            approved = use_approval(args, session_id=(os.environ.get("CLAUDE_CODE_SESSION_ID")
                                                      or os.environ.get("CODEX_THREAD_ID")),
                                    approval_value=os.environ.get("ATELES_ALLOW_GMAIL_SEND"))
        except Exception as exc:
            if type(exc).__name__ != "DamagedPassError":
                return refuse()
            print("An approval record is damaged. Nothing was sent. The record is cleared when "
                  "the next command ends; then approve again.", file=sys.stderr)
            return 2
        if not approved:
            return refuse()
    os.execv(str(real), [str(real)] + args)


if __name__ == "__main__":
    sys.exit(main())
