#!/usr/bin/env python3
"""Block named roles from running Fly-bound work, or lift the block.

While a role is blocked, that role's Fly-bound work does not run anywhere:
every dispatch that would go to Fly (Apis dispatch and delivery,
``dispatch_role.py --runner fly``, ``fly_lens_review.py``) refuses with "Fly
blocked for role <role>", including a job still queued, and never runs it
locally instead. A dispatch that never wanted Fly still runs locally. Every
other role runs as usual, and jobs already running are left alone. Unlike the
host-wide pause there is no expiry: the block holds until it is cleared. A
record that cannot be read blocks every role (fail closed), and only
``clear --all`` lifts it.

``--role`` takes the agent role name (``pavo``), not a lens name (``pm``).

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
import shlex
import sys
from pathlib import Path

APIS_DIR = Path(__file__).resolve().parent.parent / "daemons" / "apis"
if str(APIS_DIR) not in sys.path:
    sys.path.insert(0, str(APIS_DIR))

import fly_pause  # noqa: E402 - daemon module, stdlib only

_COMMAND = fly_pause.ROLE_BLOCK_COMMAND


def _clear_command(roles) -> str:
    return f"{_COMMAND} clear " + " ".join(f"--role {r}" for r in sorted(roles))


def _listing(block: fly_pause.RoleBlock) -> str:
    lines = []
    for role in sorted(block.roles):
        since = f" (since {block.since[role]})" if role in block.since else ""
        lines.append(f"  {role}: {block.reason_for(role)}{since}")
    return "\n".join(lines)


def _set(path: Path, roles: list[str], reason: str) -> int:
    try:
        block = fly_pause.block_roles(path, roles, reason=reason)
    except (ValueError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(f"Fly blocked for roles: {', '.join(sorted(block.roles))} (record {path})")
    print(_listing(block))
    if block.replaced:
        print(
            f"Already blocked, earlier reason replaced: {', '.join(sorted(block.replaced))}"
        )
    print("A blocked role's Fly-bound work does not run anywhere until cleared.")
    print(f"Undo: {_clear_command(set(roles))}")
    return 0


def _clear(path: Path, roles: list[str] | None) -> int:
    try:
        done = fly_pause.unblock_roles(path, roles)
    except fly_pause.RoleBlockUnreadable as exc:
        print(f"refused: {exc}. Nothing was changed.", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"refused: could not change {path} ({type(exc).__name__}). "
              f"Check `{fly_pause.ROLE_BLOCK_SHOW_COMMAND}`; if the record cannot be "
              "removed, remove it by hand.", file=sys.stderr)  # fmt: skip
        return 2
    if not done.changed:
        print(f"nothing to clear ({path})")
    elif done.was_unreadable:
        print("Removed an unreadable record; the roles it named could not be read.")
    else:
        print(f"Unblocked: {', '.join(done.removed)}")
    for name in done.not_blocked:
        agent = fly_pause.lens_agent(name)
        hint = f" ({name!r} is a lens; its role is {agent})" if agent else ""
        print(f"Was not blocked: {name}{hint}")
    if done.remaining:
        print(f"Still blocked: {', '.join(done.remaining)}")
        print(f"Lift those with: {_clear_command(done.remaining)}")
    else:
        print("No role is blocked now.")
    for role in done.removed:
        print(
            f"Undo: {_COMMAND} set --role {role} --reason {shlex.quote(done.reasons[role])}"
        )
    return 0


def _show(path: Path) -> int:
    block = fly_pause.read_role_block(path)
    if block.unreadable:
        print(f"Fly role block record cannot be read ({block.detail}); every role is "
              f"blocked ({path})")  # fmt: skip
        print(f"Only this lifts it: {fly_pause.ROLE_BLOCK_CLEAR_COMMAND}")
        return 1
    if not block.roles:
        print(f"No role is blocked ({path})")
        return 0
    print(f"Fly blocked for roles: {', '.join(sorted(block.roles))}")
    print(_listing(block))
    print(
        f"Undo: {_clear_command(block.roles)} (or `{fly_pause.ROLE_BLOCK_CLEAR_COMMAND}`)"
    )
    return 1


def main(argv: list[str] | None = None, *, block_file: Path | None = None) -> int:
    """*block_file* is for tests only; the command never takes it from the
    environment."""
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    set_p = sub.add_parser("set", help="block one or more roles")
    set_p.add_argument(
        "--role", action="append", required=True,
        help="agent role name to block, e.g. pavo (not a lens name; repeatable)",
    )  # fmt: skip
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
        return _set(path, args.role, args.reason)
    if args.command == "clear":
        if bool(args.all) == bool(args.role):
            print("refused: give --all or at least one --role", file=sys.stderr)
            return 2
        return _clear(path, None if args.all else args.role)
    return _show(path)


if __name__ == "__main__":
    raise SystemExit(main())
