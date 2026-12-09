#!/usr/bin/env python3
"""Check, and maintain the hashes of, the short cloud rule set.

Each entry in lib/daemon_runtime/cloud_rule_set.json records the hash of the
canonical ``agent_policy`` rule text it was condensed from. By default this
script reads each listed policy from Neotoma (read-only) and says, per entry:

  ok       the policy is live and its rule text is the one the entry was written from
  drift    the policy is live but its rule text changed since the entry was reviewed
           -> re-condense the entry (docs/cloud_rule_set.md, "Refreshing an entry")
  retired  the policy is no longer live (retired, disabled, deleted)
           -> decide whether the entry should leave the list
  missing  Neotoma has no such policy, or this token's scope cannot see it
           -> check the instance named in the first output line

A cloud job keeps the reviewed wording until someone refreshes the entry, so
``drift`` and ``retired`` mean the cloud copy may be weaker or stricter than
the rule that now governs local runs.

Usage:
    set -a; source ~/.config/neotoma/.env; set +a
    python3 execution/scripts/check_cloud_rule_set.py                 # drift report
    python3 execution/scripts/check_cloud_rule_set.py --rehash        # after a reviewed edit of rule text
    python3 execution/scripts/check_cloud_rule_set.py --accept-canonical NAME [NAME ...]
                                                                      # after re-condensing NAME, record the live rule hash

``--rehash`` recomputes every entry hash from the file as it stands; it is what a
reviewed edit of a rule's text ends with. ``--accept-canonical`` also reads the
live policy for the named entries and records its hash as the one the entry was
condensed from. Neither judges the wording: the reviewed pull request does.

Exit codes: 0 every entry ok (or the write succeeded); 1 at least one entry is
not ok; 2 the script could not run (no credentials, Neotoma unreachable or
answering something unreadable, unreadable rule file).

Reads NEOTOMA_BASE_URL and NEOTOMA_BEARER_TOKEN from the environment. It never
prints either, and prints no rule text: only the instance host, names, ids and
states.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from lib.daemon_runtime import cloud_rule_set as crs  # noqa: E402

LIVE_STATUSES = {"active", "provisional"}
USER_AGENT = "ateles-cloud-rule-check"
_BAD_CHARS = re.compile(r"[\x00-\x20\x7f-\x9f]")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never forward the bearer token elsewhere
        return None


def _target() -> tuple[str, str, str]:
    """``(base url, token, host)`` or ``RuntimeError`` with a fixed message. Never echoes a value."""
    base = os.environ.get("NEOTOMA_BASE_URL", "").strip().rstrip("/")
    token = os.environ.get("NEOTOMA_BEARER_TOKEN", "")
    if not base or not token:
        raise RuntimeError("NEOTOMA_BASE_URL and NEOTOMA_BEARER_TOKEN are not both set; "
                           "source ~/.config/neotoma/.env first")
    if _BAD_CHARS.search(token) or _BAD_CHARS.search(base):
        raise RuntimeError("the Neotoma base URL or token has a space or control character; fix the env file")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in _LOOPBACK):
        raise RuntimeError("the Neotoma base URL must be https (or loopback)")
    if not parts.hostname:
        raise RuntimeError("the Neotoma base URL has no host")
    return base, token, parts.hostname


def fetch_policy(policy_id: str) -> dict | None:
    """The policy's snapshot, or None when Neotoma says it does not exist."""
    base, token, _ = _target()
    request = urllib.request.Request(
        f"{base}/entities/{policy_id}",
        headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
        method="GET",
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=60) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise RuntimeError(f"Neotoma answered HTTP {exc.code}") from None
    except (ValueError, http.client.HTTPException, urllib.error.URLError, OSError):
        raise RuntimeError("Neotoma could not be read (connection or response problem)") from None
    snapshot = data.get("snapshot") if isinstance(data, dict) else None
    if isinstance(snapshot, dict) and isinstance(snapshot.get("snapshot"), dict):
        snapshot = snapshot["snapshot"]
    return snapshot if isinstance(snapshot, dict) else None


def _live_hash(snapshot: dict) -> str:
    text = snapshot.get("rule")
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if isinstance(text, str) else ""


def check(rules: list[dict], fetch: Callable[[str], dict | None]) -> list[tuple[str, str, str]]:
    """One ``(name, policy id, state)`` per entry. Reads each policy once, in order."""
    results = []
    for rule in rules:
        snapshot = fetch(rule["source_policy_id"])
        if snapshot is None:
            state = "missing"
        elif str(snapshot.get("status", "")).strip().lower() not in LIVE_STATUSES:
            state = "retired"
        else:
            state = "ok" if _live_hash(snapshot) == rule["canonical_sha256"] else "drift"
        results.append((rule["name"], rule["source_policy_id"], state))
    return results


def rehash(path: Path, accept: list[str] | None = None,
           fetch: Callable[[str], dict | None] = fetch_policy) -> list[str]:
    """Rewrite entry hashes in place; for ``accept`` names also record the live canonical hash.

    Returns the names whose stored hashes changed. Raises ``RuntimeError`` for a bad name or a
    policy that is not live, and ``crs.CloudRuleSetError`` if the rewritten file would not load."""
    data = json.loads(path.read_text(encoding="utf-8"))
    by_name = {r["name"]: r for r in data["rules"]}
    for name in accept or []:
        rule = by_name.get(name)
        if rule is None:
            raise RuntimeError(f"no entry named {name!r}")
        snapshot = fetch(rule["source_policy_id"])
        if snapshot is None or str(snapshot.get("status", "")).strip().lower() not in LIVE_STATUSES:
            raise RuntimeError(f"the policy for {name!r} is not live; nothing recorded")
        live = _live_hash(snapshot)
        if not live:
            raise RuntimeError(f"the policy for {name!r} has no rule text; nothing recorded")
        rule["canonical_sha256"] = live
    changed = []
    for rule in data["rules"]:
        new = crs.entry_hash(rule)
        if new != rule["entry_sha256"] or rule["name"] in (accept or []):
            changed.append(rule["name"])
        rule["entry_sha256"] = new
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".new", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        crs.load(tmp)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return changed


def main(argv: list[str] | None = None, fetch: Callable[[str], dict | None] = fetch_policy,
         path: Path | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    path = path or crs.RULE_SET_PATH
    try:
        if args and args[0] == "--rehash":
            changed = rehash(path)
            print(f"rehashed; {len(changed)} entries changed: {', '.join(changed) or 'none'}")
            return 0
        if args and args[0] == "--accept-canonical":
            if len(args) < 2:
                raise RuntimeError("--accept-canonical needs at least one entry name")
            if fetch is fetch_policy:
                print(f"instance: {_target()[2]}")
            changed = rehash(path, accept=args[1:], fetch=fetch)
            print(f"recorded live rule hashes; entries changed: {', '.join(changed) or 'none'}")
            return 0
        if args:
            raise RuntimeError("usage: check_cloud_rule_set.py [--rehash | --accept-canonical NAME ...]")
        rules = crs.load(path)
        if fetch is fetch_policy:
            print(f"instance: {_target()[2]}")
        results = check(rules, fetch)
    except (crs.CloudRuleSetError, RuntimeError, OSError, KeyError, ValueError) as exc:
        print(f"check could not run: {exc}", file=sys.stderr)
        return 2
    steps = {"drift": "re-condense the entry", "retired": "decide whether it leaves the list",
             "missing": "check the instance above and the token's scope"}
    for name, policy_id, state in results:
        extra = f"  -> {steps[state]} (docs/cloud_rule_set.md)" if state in steps else ""
        print(f"{state:8} {name} ({policy_id}){extra}")
    bad = [r for r in results if r[2] != "ok"]
    print(f"{len(results) - len(bad)} of {len(results)} entries match their canonical rule")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
