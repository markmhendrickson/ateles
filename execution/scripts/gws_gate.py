#!/usr/bin/env python3
"""Installed in place of gws; guarded Gmail calls consume one approval pass."""
import os
import sys
from pathlib import Path

def main():
    args = sys.argv[1:]
    real = Path(__file__).resolve().with_name("gws.ateles-original")
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from gmail_gate import consume_pass, is_gated_call
        gated = is_gated_call(args)
    except Exception:
        gated = True if "gmail" in args else False
    if gated:
        try:
            approved = consume_pass(args)
        except Exception:
            approved = False
        if not approved:
            print("This Gmail message needs its own approval. One approval covers one call. "
                  "Prefix the command that starts it with ATELES_ALLOW_GMAIL_SEND=1.", file=sys.stderr)
            return 2
    os.execv(str(real), [str(real)] + args)


if __name__ == "__main__":
    sys.exit(main())
