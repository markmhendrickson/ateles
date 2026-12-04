#!/usr/bin/env python3
"""Block named roles from launching on Fly, or lift the block.

While a role is blocked, every launch for that role through the Fly runner
(Apis dispatch, ``dispatch_role.py --runner fly``, ``fly_lens_review.py``)
refuses with "Fly blocked for role <role>" and does not run locally instead;
every other role runs as usual. Unlike the host-wide pause there is no expiry:
the block holds until it is cleared. A record that cannot be read blocks every
role (fail closed) until it is cleared with ``clear --all``.

    python3 execution/scripts/fly_role_block.py set --role pavo --reason "read limit not enforced"
    python3 execution/scripts/fly_role_block.py show
    python3 execution/scripts/fly_role_block.py clear --role pavo
    python3 execution/scripts/fly_role_block.py clear --all

The record lives at one fixed path, ``~/.config/ateles/fly-runner-role-block.json``
in the account's home directory, which no environment or ledger setting moves;
``set`` prints it. The host-wide pause (``fly_pause.py``) is a separate switch
and is not changed by this command.
Exit codes: 0 done (``show``: nothing blocked); 1 ``show``: something blocked;
2 refused. Standard library only. See docs/cloud_hosting.md.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

APIS_DIR = Path(__file__).resolve().parent.parent / "daemons" / "apis"
if str(APIS_DIR) not in sys.path:
    sys.path.insert(0, str(APIS_DIR))

import fly_pause  # noqa: E402 - daemon module, stdlib only


def main(argv: list[str] | None = None, *, block_file: Path | None = None) -> int:
    """*block_file* is for tests only; the command never takes it from the
    environment."""
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    set_p = sub.add_parser("set", help="block one or more roles")
    set_p.add_argument(
        "--role", action="append", required=True, help="role to block (repeatable)"
    )
    set_p.add_argument(
        "--reason", required=True, help="short reason, shown by `show` and the logs"
    )
    clear_p = sub.add_parser("clear", help="lift the block for some roles or all")
    clear_p.add_argument("--role", action="append", help="role to unblock (repeatable)")
    clear_p.add_argument("--all", action="store_true", help="remove the whole record")
    sub.add_parser("show", help="print the roles blocked, if any")
    args = p.parse_args(argv)

    path = Path(block_file) if block_file is not None else fly_pause.role_block_file()
    if args.command == "set":
        try:
            block = fly_pause.block_roles(path, args.role, reason=args.reason)
        except (ValueError, OSError) as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 2
        print(
            f"Fly blocked for roles: {', '.join(sorted(block.roles))} (record {path})"
        )
        return 0
    if args.command == "clear":
        if bool(args.all) == bool(args.role):
            print("refused: give --all or at least one --role", file=sys.stderr)
            return 2
        try:
            changed = fly_pause.unblock_roles(path, None if args.all else args.role)
        except OSError as exc:
            print(f"refused: could not change {path} ({type(exc).__name__}); remove it by hand. "
                  "The block stays until it is gone.", file=sys.stderr)  # fmt: skip
            return 2
        print("Fly role block updated" if changed else f"nothing to clear ({path})")
        return 0
    block = fly_pause.read_role_block(path)
    if block.unreadable:
        print(
            f"Fly role block record cannot be read ({block.detail}); every role is blocked ({path})"
        )
        return 1
    if block.roles:
        print(
            f"Fly blocked for roles: {', '.join(sorted(block.roles))}: {block.reason}"
        )
        return 1
    print(f"No role is blocked ({path})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
