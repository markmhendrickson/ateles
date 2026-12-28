#!/usr/bin/env python3
"""Read-only pre-panel checks for one pull request head.

Configure with --repo, --scan-tree, --size-limit (default 1200), and
ATELES_GH_TOKEN. The scan tree must be a dedicated checkout with origin set to
the configured repository. A full panel is gated once per head; --lens permits
an individual lens to re-review that head. No credential lookup occurs here.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemons" / "apis"))
import check_pr_design_basis as design  # noqa: E402

LENSES = frozenset({"pm", "arch", "qa", "security", "ux"})
GOOD = frozenset({"SUCCESS"})
PATH = re.compile(r"(?<![\w/])(?:docs/[\w./-]+|[\w.-]+/[\w./-]+\.[A-Za-z0-9]+)")
BACKTICK_FILE = re.compile(r"`([A-Za-z0-9_./-]+\.[A-Za-z0-9]+)`")


def latest_checks(checks: list[dict]) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    for check in checks:
        name = check.get("name") or check.get("context")
        stamp = check.get("startedAt") or check.get("createdAt")
        if not name or not stamp:
            raise ValueError("check name or timestamp unreadable")
        if name not in latest or stamp >= (latest[name].get("startedAt") or latest[name].get("createdAt")):
            latest[name] = check
    return latest


def check_state(checks: list[dict]) -> tuple[str, list[str]]:
    try:
        latest = latest_checks(checks)
    except (AttributeError, TypeError, ValueError) as exc:
        return "unreadable", [str(exc)]
    if not latest:
        return "pending", ["no checks reported"]
    pending = sorted(name for name, row in latest.items() if row.get("status") != "COMPLETED")
    red = sorted(name for name, row in latest.items()
                 if row.get("status") == "COMPLETED" and row.get("conclusion") not in GOOD)
    return ("red" if red else "pending" if pending else "green"), red + pending


def evaluate(pr: dict, *, path_exists, scan_clean, panel_exists, size_limit: int = 1200,
             lens: str | None = None) -> list[str]:
    """Return every reason this head cannot start the requested review."""
    reasons: list[str] = []
    head = pr.get("headRefOid") or ""
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        reasons.append("head unreadable")
    state, names = check_state(pr.get("statusCheckRollup") or [])
    if state != "green":
        reasons.append(f"checks {state}: {', '.join(names)}")
    body = pr.get("body") or ""
    values = design.design_basis_lines(body)
    if not values:
        reasons.append("Design basis: line missing")
    else:
        judged = [design.judge_value(value) for value in values]
        if not any(ok for ok, _ in judged):
            reasons.append("Design basis: " + "; ".join(why for _, why in judged))
    named = set(PATH.findall(body)) | set(BACKTICK_FILE.findall(body))
    for value in values:
        for citation in design.check_design_basis(value).citations:
            named.add(citation.split("#", 1)[0])
    missing = sorted(path for path in named if not path_exists(path))
    if missing:
        reasons.append("body paths missing on base: " + ", ".join(missing))
    size = int(pr.get("additions") or 0) + int(pr.get("deletions") or 0)
    if size > size_limit:
        reasons.append(f"size {size} exceeds {size_limit} changed lines")
    if not scan_clean():
        reasons.append("secret and personal-data scan failed or unreadable")
    if lens is None and head and panel_exists(head):
        reasons.append("full panel already exists on this head")
    return reasons


def run(command: list[str], *, cwd: Path | None = None, env: dict | None = None) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{command[0]} failed (exit {result.returncode})")
    return result.stdout


def github_env() -> dict:
    token = os.environ.get("ATELES_GH_TOKEN", "")
    if not token:
        raise RuntimeError("ATELES_GH_TOKEN is unset")
    return {"GH_TOKEN": token, "PATH": os.environ.get("PATH", "")}


def gh_json(args: list[str]):
    return json.loads(run(["gh", *args], env=github_env()))


def comments(repo: str, number: int) -> list[dict]:
    pages = gh_json(["api", f"repos/{repo}/issues/{number}/comments?per_page=100", "--paginate", "--slurp"])
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise ValueError("comment pages unreadable")
    return [comment for page in pages for comment in page]


def head_checks(repo: str, head: str) -> list[dict]:
    """Read all check runs and commit statuses, including paginated histories."""
    pages = gh_json(["api", f"repos/{repo}/commits/{head}/check-runs?per_page=100", "--paginate", "--slurp"])
    if not isinstance(pages, list) or not all(isinstance(page, dict) and isinstance(page.get("check_runs"), list)
                                             for page in pages):
        raise ValueError("check-run pages unreadable")
    runs = [row for page in pages for row in page["check_runs"]]
    if pages and len(runs) != pages[0].get("total_count"):
        raise ValueError("check-run pages incomplete")
    status_pages = gh_json(["api", f"repos/{repo}/commits/{head}/statuses?per_page=100", "--paginate", "--slurp"])
    if not isinstance(status_pages, list) or not all(isinstance(page, list) for page in status_pages):
        raise ValueError("commit-status pages unreadable")
    checks = [{"name": row.get("name"), "status": str(row.get("status") or "").upper(),
               "conclusion": str(row.get("conclusion") or "").upper(),
               "startedAt": row.get("started_at") or row.get("created_at")}
              for row in runs]
    checks += [{"name": row.get("context"), "status": "COMPLETED" if row.get("state") != "pending" else "PENDING",
                "conclusion": str(row.get("state") or "").upper(), "createdAt": row.get("created_at")}
               for page in status_pages for row in page]
    return checks


def panel_on_head(rows: list[dict], head: str) -> bool:
    from lens_authors import scope_lens_comments
    from swarm_dispatch import lens_records

    authors = frozenset(x.lower() for x in re.split(r"[,\s]+", os.environ.get("ATELES_LENS_COMMENT_AUTHORS", "")) if x)
    if not authors:
        raise ValueError("ATELES_LENS_COMMENT_AUTHORS is unset")
    records = lens_records(scope_lens_comments(rows, authors))
    return LENSES <= {lens for lens, items in records.items() if any(item.head == head for item in items)}


def scan_commits(tree: Path, repo: str, number: int, base: str, head: str) -> bool:
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", base):
        raise ValueError("base branch invalid")
    remote = run(["git", "remote", "get-url", "origin"], cwd=tree).strip().removesuffix(".git")
    if not remote.endswith("/" + repo) and not remote.endswith(":" + repo):
        raise ValueError("scan tree origin does not match --repo")
    base_ref = f"refs/pre-panel/base/{number}"
    head_ref = f"refs/pre-panel/head/{number}"
    run(["git", "fetch", "--quiet", "origin", f"refs/heads/{base}:{base_ref}",
         f"refs/pull/{number}/head:{head_ref}", "--force"], cwd=tree)
    fetched = run(["git", "rev-parse", head_ref], cwd=tree).strip()
    if fetched != head:
        raise ValueError("PR head moved during scan")
    common = run(["git", "merge-base", base_ref, head_ref], cwd=tree).strip()
    config = tree / ".gitleaks.toml"
    if not config.is_file():
        raise ValueError("gitleaks configuration missing")
    run(["gitleaks", "git", str(tree), "--config", str(config),
         f"--log-opts={common}..{head_ref}", "--no-banner", "--redact"])
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--scan-tree", required=True, type=Path)
    parser.add_argument("--size-limit", type=int, default=1200)
    parser.add_argument("--lens", choices=sorted(LENSES))
    args = parser.parse_args(argv)
    try:
        if args.pr < 1 or args.size_limit < 1:
            raise ValueError("PR number and size limit must be positive")
        data = gh_json(["pr", "view", str(args.pr), "--repo", args.repo, "--json",
                        "body,files,additions,deletions,headRefOid,baseRefName"])
        data["statusCheckRollup"] = head_checks(args.repo, data["headRefOid"])
        base_ref = f"refs/pre-panel/base/{args.pr}"
        # Fetch before validating base paths. A failed fetch makes the gate fail closed.
        scan_result = scan_commits(args.scan_tree, args.repo, args.pr, data["baseRefName"], data["headRefOid"])
        rows = comments(args.repo, args.pr) if args.lens is None else []
        reasons = evaluate(data, path_exists=lambda path: path_on_base(args.scan_tree, base_ref, path),
                           scan_clean=lambda: scan_result,
                           panel_exists=lambda head: panel_on_head(rows, head),
                           size_limit=args.size_limit, lens=args.lens)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        reasons = [str(exc)]
    if reasons:
        for reason in reasons:
            print(reason)
        return 1
    print("GATE PASS")
    return 0


def path_on_base(tree: Path, base_ref: str, path: str) -> bool:
    if path.startswith("/") or ".." in Path(path).parts:
        return False
    try:
        run(["git", "cat-file", "-e", f"{base_ref}:{path}"], cwd=tree)
        return True
    except RuntimeError:
        return False


if __name__ == "__main__":
    sys.exit(main())
