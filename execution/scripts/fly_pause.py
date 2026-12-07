#!/usr/bin/env python3
"""Pause, resume or show the host-wide Fly switch.

While paused, no code on this host that goes through the Fly runner makes a
Fly Machines API call: Apis's periodic settlement and reaper skip, running
jobs are left alone, and new launches (Apis dispatch, ``dispatch_role.py
--runner fly``, ``fly_lens_review.py``) refuse with "Fly paused until <time>"
(the reason is shown by ``show`` and the logs, never in a refusal) and do not
run locally instead. Use it to hold a production deploy
window without unloading Apis.

    python3 execution/scripts/fly_pause.py set --reason "neotoma deploy" [--minutes 60]
    python3 execution/scripts/fly_pause.py show
    python3 execution/scripts/fly_pause.py clear

The default duration is 60 minutes; over 12 hours is refused. The record lives
at one fixed path, ``~/.config/ateles/fly-runner-pause.json`` in the account's
home directory, which no environment or ledger setting moves: the path this
command writes is the path Apis, ``dispatch_role.py`` and ``fly_lens_review.py``
read, and ``set`` prints it.
Exit codes: 0 done (``show``: not paused); 1 ``show``: paused; 2 refused
(including a ``clear`` that could not remove what is at the record path).
``show`` also names any role block in force (``fly_role_block.py``), which this
command neither sets nor clears and which does not change its exit code.
Standard library only. See docs/cloud_hosting.md.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

APIS_DIR = Path(__file__).resolve().parent.parent / "daemons" / "apis"
if str(APIS_DIR) not in sys.path:
    sys.path.insert(0, str(APIS_DIR))

import fly_pause  # noqa: E402 - daemon module, stdlib only


def main(argv: list[str] | None = None, *, pause_file: Path | None = None) -> int:
    """*pause_file* is for tests only; the command never takes it from the
    environment."""
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    set_p = sub.add_parser("set", help="pause Fly calls from this host")
    set_p.add_argument(
        "--reason", required=True, help="short reason, shown to every caller"
    )
    set_p.add_argument(
        "--minutes",
        type=float,
        default=fly_pause.DEFAULT_PAUSE_SECONDS / 60,
        help="duration in minutes (default 60, at most 720)",
    )
    sub.add_parser("clear", help="end the pause now")
    sub.add_parser("show", help="print the pause in force, if any")
    args = p.parse_args(argv)

    path = Path(pause_file) if pause_file is not None else fly_pause.pause_file()
    if args.command == "set":
        try:
            state = fly_pause.set_pause(
                path, seconds=args.minutes * 60, reason=args.reason
            )
        except (ValueError, OSError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
        print(f"{state.message()} (record {path})")
        return 0
    if args.command == "clear":
        try:
            removed = fly_pause.clear_pause(path)
        except OSError as exc:
            print(f"refused: could not remove {path} ({type(exc).__name__}); "
                  "remove it by hand. Fly stays paused until it is gone.",
                  file=sys.stderr)  # fmt: skip
            return 2
        print("Fly pause cleared" if removed else f"no Fly pause was set ({path})")
        return 0
    state = fly_pause.read_pause(path)
    print(state.message() if state.paused else f"Fly is not paused ({path})")
    _mention_role_block()
    return 1 if state.paused else 0


def _mention_role_block() -> None:
    """Say that roles are also held, so "not paused" is not read as "all clear".
    The exit code still answers for the pause alone."""
    block = fly_pause.read_role_block(fly_pause.role_block_file())
    if not (block.unreadable or block.roles):
        return
    who = ("every role (its record cannot be read)" if block.unreadable
           else ", ".join(sorted(block.roles)))  # fmt: skip
    print(f"A role block is also in force for {who}: "
          f"`{fly_pause.ROLE_BLOCK_SHOW_COMMAND}`")  # fmt: skip


if __name__ == "__main__":
    raise SystemExit(main())
