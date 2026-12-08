"""How a background Claude Code launch is isolated, declared once.

A background launch loads only what its own command gives it:

* MCP servers: only the ``--mcp-config`` it passes, with
  ``--strict-mcp-config``. No config to give means an empty one.
* Settings: no user, project or local setting source, so no user settings,
  plugins or saved allow rules. Auto memory is switched off separately.
* Hooks: the repo's deny-only safety hooks, re-supplied through ``--settings``
  from the checkout this module runs from, whatever the working directory.
* Built-in tools: only the ones the job needs (``--tools``).
* Permissions: ``dontAsk``, so a call that nothing approves is denied.
  Permission checks are never skipped.
* Environment: built from an allowlist, never the parent's whole environment.

A restricted shell rule is not a sandbox. A job with ``Bash`` rules can run
the named commands plus the CLI's built-in read-only ones, which the CLI
approves itself.

Stdlib-only; ``lib`` has no package ``__init__``.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from lib.credential_scrub import AGENT_CHILD_MARKER_ENV

log = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[1]

NEOTOMA_SERVER = "mcpsrv_neotoma"
NEOTOMA_TOKEN_NAME = "NEOTOMA_BEARER_TOKEN"
EMPTY_MCP_CONFIG = '{"mcpServers":{}}'

# Flags every launch carries besides its own MCP config. ``--no-chrome`` is
# last and takes no value, so a positional prompt may follow these.
ISOLATION_FLAGS: tuple[str, ...] = (
    "--setting-sources", "",
    "--permission-mode", "dontAsk",
    "--no-chrome",
)

# For a launch with no tool: nothing to guard, only auto memory to switch off.
NO_MEMORY_SETTINGS = '{"autoMemoryEnabled":false}'

# The project hooks a headless launch keeps. Only hooks that deny are carried,
# so no hook can widen the allow list.
SAFETY_HOOKS: tuple[str, ...] = (
    "credential_read_guard.py",
    "git_stash_guard.py",
    "gmail_send_gate.py",
    "sibling_repo_worktree_guard.py",
    "gh_identity_guard.py",
)

# What any launch's child may inherit. A subset of the dispatcher's
# ``CHILD_ENV_ALLOWLIST`` (a test keeps it so).
BASE_ENV_NAMES: tuple[str, ...] = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TMP", "TEMP",
    "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "NO_COLOR",
    "__CF_USER_TEXT_ENCODING", "DEVELOPER_DIR", "SDKROOT",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
    "https_proxy", "http_proxy", "no_proxy",
    "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR", "NEOTOMA_BASE_URL",
)
# Extra names the dispatched repo roles (issue worker, PR steward) read.
ROLE_ENV_NAMES: tuple[str, ...] = (
    "GH_TOKEN", "GITHUB_TOKEN",
    "ATELES_REPO_PATH", "NEOTOMA_REPO_PATH",
    "APIS_AUTONOMY_AUTO_MERGE",
)
_PROXY_NAMES = frozenset({"HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"})

_HOOK_SCRIPT_RE = re.compile(r"/\.claude/hooks/([A-Za-z0-9_.-]+)")


class LaunchRefused(RuntimeError):
    """The launch cannot be isolated, so nothing is started."""


def safety_settings(repo_root: Path = REPO_ROOT) -> str:
    """The ``--settings`` JSON: the safety hooks, and auto memory off.

    Raises ``LaunchRefused`` when any safety hook is unwired or missing, so a
    launch never runs without one. No permission rule, environment value or
    plugin is ever copied from the project settings file.
    """
    root = Path(repo_root).resolve()
    if any(ch in str(root) for ch in '"$`\\'):
        raise LaunchRefused("the checkout path cannot be quoted into a hook command")
    try:
        settings = json.loads((root / ".claude" / "settings.json").read_bytes())
        wired = (settings.get("hooks") or {}).get("PreToolUse") or []
        entries: list[dict] = []
        bound: set[str] = set()
        for entry in wired:
            hooks = []
            for hook in entry.get("hooks") or []:
                command = str(hook.get("command") or "")
                match = _HOOK_SCRIPT_RE.search(command)
                name = match.group(1) if match else ""
                if name not in SAFETY_HOOKS:
                    continue
                if not (root / ".claude" / "hooks" / name).is_file():
                    raise LaunchRefused(f"safety hook missing on disk: {name}")
                bound.add(name)
                hooks.append({**hook, "command": command.replace("$CLAUDE_PROJECT_DIR", str(root))})
            if hooks:
                entries.append({**entry, "hooks": hooks})
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise LaunchRefused(
            f"the repo's hook wiring cannot be read ({type(exc).__name__})"
        ) from None
    missing = [name for name in SAFETY_HOOKS if name not in bound]
    if missing:
        raise LaunchRefused(f"safety hooks not wired: {', '.join(missing)}")
    return json.dumps({"autoMemoryEnabled": False, "hooks": {"PreToolUse": entries}})


def builtin_tools(allowed: Sequence[str]) -> str:
    """The ``--tools`` value for an allow list: its built-in tool names.

    A registered ``*`` keeps the CLI's default built-in set; it grants nothing
    by itself, because the CLI rejects a bare ``*`` allow rule.
    """
    if "*" in allowed:
        return "default"
    names = (rule.split("(", 1)[0].strip() for rule in allowed if not rule.startswith("mcp__"))
    return ",".join(dict.fromkeys(name for name in names if name))


def local_role_flags(cmd: Sequence[str], allowed: Sequence[str]) -> list[str]:
    """What a role run adds to its built command at the local spawn.

    Loads the server already named in ``cmd`` (or none) and the role's
    built-ins, no ambient settings, deny by default, and the safety hooks. A
    flag ``cmd`` already carries is left as it is. Never applied to the built
    command itself, which a remote runner receives unchanged.
    """
    extra: list[str] = []
    if "--mcp-config" not in cmd:
        extra += ["--mcp-config", EMPTY_MCP_CONFIG]
    if "--strict-mcp-config" not in cmd:
        extra.append("--strict-mcp-config")
    if "--tools" not in cmd:
        extra += ["--tools", builtin_tools(allowed)]
    return [*extra, *ISOLATION_FLAGS, "--settings", safety_settings()]


def neotoma_tools(*names: str) -> tuple[str, ...]:
    """Allow rules for named tools of the Neotoma server."""
    return tuple(f"mcp__{NEOTOMA_SERVER}__{name}" for name in names)


def wants_neotoma(allowed: Sequence[str]) -> bool:
    return any(r == "*" or r.startswith(f"mcp__{NEOTOMA_SERVER}__") for r in allowed)


def mcp_config(allowed: Sequence[str], env: Mapping[str, str]) -> str:
    """The inline ``--mcp-config`` for an allow list.

    The bearer is named, not written: the CLI expands it from the child's
    environment, so it is neither in argv nor in a file. A launch with no
    Neotoma tool, or no configured endpoint and token, gets an empty set.
    """
    if not wants_neotoma(allowed):
        return EMPTY_MCP_CONFIG
    base = (env.get("NEOTOMA_BASE_URL") or "").strip().rstrip("/")
    if not base or not (env.get(NEOTOMA_TOKEN_NAME) or "").strip():
        log.warning("[claude-launch] no Neotoma endpoint or token: launching with no MCP server")
        return EMPTY_MCP_CONFIG
    return json.dumps({"mcpServers": {NEOTOMA_SERVER: {
        "type": "http",
        "url": f"{base}/mcp",
        "headers": {"Authorization": "Bearer ${" + NEOTOMA_TOKEN_NAME + "}"},
    }}})


def _proxy_has_credentials(value: str) -> bool:
    return "@" in value.split("://", 1)[-1].split("/", 1)[0]


def child_env(
    pass_names: Iterable[str] = (),
    *,
    overrides: Mapping[str, str] | None = None,
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """A child environment built from nothing.

    ``pass_names`` are the job's own extra names, passed only when non-empty.
    ``overrides`` are values the caller sets itself.
    """
    parent = os.environ if source is None else source
    extra = frozenset(pass_names)
    child = {
        name: value
        for name, value in parent.items()
        if (name in BASE_ENV_NAMES or name.startswith("LC_") or (name in extra and value))
        and not (name in _PROXY_NAMES and _proxy_has_credentials(value))
    }
    child.update(overrides or {})
    child[AGENT_CHILD_MARKER_ENV] = "1"
    return child


def job_launch(
    binary: str,
    *,
    allowed: Sequence[str],
    builtins: Sequence[str] | None = None,
    system_prompt: str | None = None,
    pass_env: Iterable[str] = (),
    env_overrides: Mapping[str, str] | None = None,
    repo_root: Path = REPO_ROOT,
    serve_neotoma: bool = True,
) -> tuple[list[str], dict[str, str]]:
    """argv and environment for one daemon job. Feed the prompt on stdin.

    ``allowed`` is the list the job pre-approves; for ``Bash`` rules the CLI's
    built-in read-only commands run as well. ``builtins`` names the
    built-in tools to load when the rules alone do not (a path-scoped ``Edit``
    rule still needs ``Write`` loaded). ``serve_neotoma=False`` gives no MCP
    server and no bearer even when the list names Neotoma tools.
    """
    names = list(pass_env)
    served = allowed if serve_neotoma else ()
    if wants_neotoma(served):
        names.append(NEOTOMA_TOKEN_NAME)
    env = child_env(names, overrides=env_overrides)
    tools = ",".join(builtins) if builtins is not None else builtin_tools(allowed)
    cmd = [
        binary,
        "--print",
        *(["--append-system-prompt", system_prompt] if system_prompt else []),
        "--strict-mcp-config",
        "--mcp-config", mcp_config(served, env),
        "--settings", safety_settings(repo_root),
        "--tools", tools,
        *(["--allowed-tools", ",".join(allowed)] if allowed else ["--disable-slash-commands"]),
        *ISOLATION_FLAGS,
    ]
    return cmd, env
