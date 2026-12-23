#!/usr/bin/env python3
"""Print the default Neotoma swarm roster as a Markdown table for workflows section 6."""

from __future__ import annotations

import sys

from render_agent_docs import _load_env, fetch_agents, fetch_roster, roster_fields


def table_md(roster: dict, agents: list[dict]) -> str:
    roles, names = roster_fields(roster)
    statuses = {agent["name"]: agent.get("status") or "unknown" for agent in agents}
    lines = [
        "| Role display name | Role key | Agent call sign | Status |",
        "| --- | --- | --- | --- |",
    ]
    for role, agent in sorted(roles.items()):
        lines.append(f"| {names.get(role) or role} | {role} | {agent} | {statuses.get(agent, 'unknown')} |")
    if not roles:
        lines.append("| No roster entries | — | — | — |")
    return "\n".join(lines) + "\n"


def main() -> int:
    base_url, token = _load_env()
    print(table_md(fetch_roster(base_url, token), fetch_agents(base_url, token)), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
