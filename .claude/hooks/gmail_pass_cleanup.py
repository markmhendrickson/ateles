#!/usr/bin/env python3
"""PostToolUse Bash hook: remove unused foreground Gmail approval passes."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _session_integrity import read_hook_input  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))
from gmail_gate import close_approval  # noqa: E402


def main():
    if sys.argv[1:] == ["--close"]:  # by hand, for an approved command that was refused or cut off
        close_approval(os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID"), None)
        return 0
    payload = read_hook_input()
    if payload.get("tool_name") == "Bash":
        close_approval(payload.get("session_id"), tool_use_id=payload.get("tool_use_id"))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001 — cleanup must not interrupt a tool
        print(f"[gmail_pass_cleanup] cleanup failed: {exc}", file=sys.stderr)
        sys.exit(0)
