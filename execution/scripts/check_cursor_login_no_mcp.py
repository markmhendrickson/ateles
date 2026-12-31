#!/usr/bin/env python3
"""Read-only inspection of Cursor MCP configuration on a Fly login machine.

Cursor documents ``.cursor/mcp.json`` at user and project scope. The runner
also copies ``.config/cursor`` from the login volume. Inspect both roots and
both configuration shapes; uncertainty is a failed check.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


def _candidate(path: Path) -> bool:
    parts = path.parts
    return (path.name == "mcp.json" and len(parts) >= 2
            and (parts[-2] == ".cursor"
                 or (len(parts) >= 3 and parts[-3:-1] == (".config", "cursor"))))


def check(roots: tuple[Path, ...]) -> int:
    """Print counts and candidate file names only; return nonzero on uncertainty."""
    count = 0
    uncertain = False
    found: set[str] = set()
    for label, root in enumerate(roots, 1):
        root = Path(root)
        pending = [root]
        while pending:
            directory = pending.pop()
            try:
                with os.scandir(directory) as entries:
                    children = list(entries)
            except OSError:
                uncertain = True
                continue
            for entry in children:
                path = Path(entry.path)
                relative = path.relative_to(root)
                try:
                    if entry.is_symlink():
                        # A link can hide a project or a configuration file.
                        uncertain = True
                        if _candidate(relative):
                            found.add(f"root-{label}:{relative}")
                    elif entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif _candidate(relative):
                        name = f"root-{label}:{relative}"
                        if not entry.is_file(follow_symlinks=False):
                            uncertain = True
                            found.add(name)
                            continue
                        with path.open(encoding="utf-8") as source:
                            data = json.load(source)
                        if (not isinstance(data, dict)
                                or set(data) != {"mcpServers"}
                                or not isinstance(data["mcpServers"], dict)):
                            uncertain = True
                            found.add(name)
                        else:
                            count += len(data["mcpServers"])
                            if data["mcpServers"]:
                                found.add(name)
                except (OSError, UnicodeError, ValueError, TypeError):
                    uncertain = True
                    if _candidate(relative):
                        found.add(f"root-{label}:{relative}")
    print(f"Declared servers: {count}")
    for name in sorted(found):
        print(f"File: {json.dumps(name)}")
    result = "no-mcp" if count == 0 and not uncertain else "mcp-declared"
    print(f"RESULT: {result}")
    return 0 if result == "no-mcp" else 1


if __name__ == "__main__":
    raise SystemExit(check((Path("/data/cursor"), Path.home())))
