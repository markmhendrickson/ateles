#!/usr/bin/env python3
"""Read-only pre-panel checks for one pull request head.

Configure with --repo, --expected-head, --scan-tree, --size-limit (default 1200), and
ATELES_GH_TOKEN. The scan tree must be a dedicated checkout whose origin is
exactly the configured repository on github.com. Exit 0 and "GATE PASS <sha>" mean
every check passed; any other exit is a refusal with its reasons on stdout. This
command only reports: a launcher that starts a review panel must itself treat a
non-zero exit as a refusal. It does not count or limit panels. No credential
lookup occurs here.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemons" / "apis"))
import check_pr_design_basis as design  # noqa: E402

GOOD = frozenset({"SUCCESS"})
PATH = re.compile(r"(?<![\w/])[^\s/`\"'<>()\[\]{},;:]+/[^\s`\"'<>()\[\]{},;:#]+(?: [^\s`\"'<>()\[\]{},;:#]+)*\.[A-Za-z0-9]+")
BACKTICK_FILE = re.compile(r"`([^`\n]+/[^`\n]+\.[A-Za-z0-9]+)`")
PATH_SHAPED = re.compile(r"(?<![\w/])/?[^\s/`\"'<>()\[\]{},;:]+/[^\n`\"'<>]*\.[A-Za-z0-9]+")
INTRODUCED_PATH = re.compile(r"(?im)\bchanged\s+([^\n`\"'<>\[\]{};:]*\.[A-Za-z0-9]+)")
RUN_STATUSES = frozenset({"QUEUED", "IN_PROGRESS", "COMPLETED", "WAITING", "REQUESTED", "PENDING"})
RUN_CONCLUSIONS = frozenset({"SUCCESS", "FAILURE", "NEUTRAL", "CANCELLED", "SKIPPED",
                             "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"})
STATUS_CONCLUSIONS = frozenset({"SUCCESS", "FAILURE", "ERROR", "PENDING"})
MAX_PERCENT_DECODE_PASSES = 4


def decoded_body_paths(body: str) -> str:
    """Decode bounded nested escapes before any path extraction."""
    decoded = body
    for _ in range(MAX_PERCENT_DECODE_PASSES):
        if not re.search(r"%[0-9A-Fa-f]{2}", decoded):
            return decoded
        decoded = unquote(decoded)
    if re.search(r"%[0-9A-Fa-f]{2}", decoded):
        named = PATH.findall(decoded) + BACKTICK_FILE.findall(decoded)
        detail = ", ".join(sorted(set(named))) if named else "body"
        raise ValueError(f"body path percent decoding exceeded {MAX_PERCENT_DECODE_PASSES} passes: {detail}")
    return decoded


def unvalidated_path_tokens(body: str, named: set[str]) -> list[str]:
    """Use a permissive scan to refuse path syntax the exact matcher missed."""
    unaccounted = set()
    for match in PATH_SHAPED.finditer(body):
        candidate = match.group()
        # A file-like extension can be only the first part of a name.
        if match.end() < len(body) and body[match.end()] in "()+,&":
            suffix = re.match(r"[^\s`\"'<>\[\]{};:]+", body[match.end():])
            if suffix and re.search(r"[A-Za-z0-9]", suffix.group()):
                candidate += suffix.group().rstrip(".")
        if candidate not in named:
            unaccounted.add(candidate)
    for match in INTRODUCED_PATH.finditer(body):
        candidate = match.group(1).strip()
        if candidate not in named:
            unaccounted.add(candidate)
    return sorted(unaccounted)


def _creation_order(check: dict) -> int:
    """Creation order of a check record: GitHub numbers runs and statuses in the order
    they were created, so the newest record has the highest id. A start time is not a
    creation order: an older run can start after a newer one was created, so a record
    without a usable id makes the history unreadable rather than guessed."""
    value = check.get("id")
    if type(value) is not int or value <= 0:
        raise ValueError("check id unreadable")
    return value


def _validate_check(check: dict) -> tuple[str, str]:
    """Reject every unreadable row before a newer record can supersede it."""
    if not isinstance(check, dict):
        raise ValueError("check row unreadable")
    name = check.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("check name unreadable")
    kind = check.get("kind", "check_run")
    if kind not in ("check_run", "status"):
        raise ValueError(f"check {name} has unreadable kind")
    status = check.get("status")
    if not isinstance(status, str) or status not in RUN_STATUSES:
        raise ValueError(f"check {name} has unreadable status")
    if "conclusion" not in check:
        raise ValueError(f"check {name} has unreadable conclusion")
    conclusion = check["conclusion"]
    if status == "COMPLETED":
        allowed = STATUS_CONCLUSIONS if kind == "status" else RUN_CONCLUSIONS
        if not isinstance(conclusion, str) or conclusion not in allowed:
            raise ValueError(f"check {name} has unreadable conclusion")
    elif conclusion not in (None, ""):
        raise ValueError(f"check {name} has unreadable conclusion")
    _creation_order(check)
    return kind, name


def latest_checks(checks: list[dict]) -> dict[tuple[str, str], dict]:
    """The newest record per check, newest by creation order. A malformed row, an
    unreadable id, or two different results with the same id makes the history
    unresolved. A commit status and a check run with the same name are separate checks."""
    latest: dict[tuple[str, str], dict] = {}
    for check in checks:
        kind, name = _validate_check(check)
        key = (kind, name)
        order = _creation_order(check)
        if key not in latest:
            latest[key] = check
            continue
        earlier = _creation_order(latest[key])
        if order == earlier:
            same = (check.get("status"), check.get("conclusion")) == (
                latest[key].get("status"), latest[key].get("conclusion"))
            if not same:
                raise ValueError(f"check {name} has conflicting results for the same record")
        elif order > earlier:
            latest[key] = check
    return latest


def check_state(checks: list[dict]) -> tuple[str, list[str]]:
    try:
        latest = latest_checks(checks)
    except (AttributeError, TypeError, ValueError) as exc:
        return "unreadable", [str(exc)]
    if not latest:
        return "pending", ["no checks reported"]
    labels = {"check_run": "check run", "status": "status"}
    pending = sorted(f"pending: {labels[kind]} '{name}'" for (kind, name), row in latest.items()
                     if row.get("status") != "COMPLETED")
    red = sorted(f"failed: {labels[kind]} '{name}'" for (kind, name), row in latest.items()
                 if row.get("status") == "COMPLETED" and row.get("conclusion") not in GOOD)
    return ("red" if red else "pending" if pending else "green"), red + pending


def _count(pr: dict, key: str) -> int | None:
    value = pr.get(key)
    return value if type(value) is int and value >= 0 else None


def evaluate(pr: dict, *, path_exists, scan_clean, size_limit: int = 1200) -> list[str]:
    """Return every reason this head cannot start the requested review."""
    reasons: list[str] = []
    head = pr.get("headRefOid") or ""
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        reasons.append("head unreadable")
    if pr.get("statusCheckRollup") is not None:  # None: the read failed and is reported by the caller
        state, names = check_state(pr["statusCheckRollup"])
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
    try:
        decoded_body = decoded_body_paths(body)
    except ValueError as exc:
        reasons.append(str(exc))
        decoded_body = body
    named = set(PATH.findall(decoded_body)) | set(BACKTICK_FILE.findall(decoded_body))
    unaccounted = unvalidated_path_tokens(decoded_body, named)
    if unaccounted:
        reasons.append("body path tokens unvalidated: " + ", ".join(unaccounted))
    for value in values:
        for citation in design.check_design_basis(value).citations:
            named.add(citation.split("#", 1)[0])
    missing = sorted(path for path in named if not path_exists(path)) if path_exists else []
    if missing:
        reasons.append("body paths missing on base: " + ", ".join(missing))
    additions, deletions = _count(pr, "additions"), _count(pr, "deletions")
    if additions is None or deletions is None:
        reasons.append("changed-line counts unreadable")
    elif additions + deletions > size_limit:
        reasons.append(f"size {additions + deletions} exceeds {size_limit} changed lines")
    if not scan_clean():
        reasons.append("secret and personal-data scan failed or unreadable")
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


def head_checks(repo: str, head: str) -> list[dict]:
    """Read all check runs and commit statuses, including paginated histories."""
    pages = gh_json(["api", f"repos/{repo}/commits/{head}/check-runs?per_page=100", "--paginate", "--slurp"])
    if not isinstance(pages, list) or not pages or not all(
            isinstance(page, dict) and isinstance(page.get("check_runs"), list) for page in pages):
        raise ValueError("check-run pages unreadable")
    runs = [row for page in pages for row in page["check_runs"]]
    if not all(isinstance(row, dict) for row in runs):
        raise ValueError("check-run rows unreadable")
    total = pages[0].get("total_count")
    if type(total) is not int or len(runs) != total:
        raise ValueError("check-run pages incomplete")
    status_pages = gh_json(["api", f"repos/{repo}/commits/{head}/statuses?per_page=100", "--paginate", "--slurp"])
    if not isinstance(status_pages, list) or not status_pages or not all(
            isinstance(page, list) for page in status_pages):
        raise ValueError("commit-status pages unreadable")
    if not all(isinstance(row, dict) for page in status_pages for row in page):
        raise ValueError("commit-status rows unreadable")
    checks = []
    for row in runs:
        if "status" not in row or "conclusion" not in row:
            raise ValueError("check-run status or conclusion unreadable")
        status, conclusion = row["status"], row["conclusion"]
        checks.append({"name": row.get("name"), "status": status.upper() if isinstance(status, str) else status,
                       "conclusion": conclusion.upper() if isinstance(conclusion, str) else conclusion,
                       "id": row.get("id")})
    for page in status_pages:
        for row in page:
            state = row.get("state")
            if not isinstance(state, str) or state.lower() not in {"success", "failure", "error", "pending"}:
                raise ValueError("commit status state unreadable")
            checks.append({"name": row.get("context"), "status": "PENDING" if state.lower() == "pending" else "COMPLETED",
                           "conclusion": None if state.lower() == "pending" else state.upper(),
                           "id": row.get("id"), "kind": "status"})
    for check in checks:
        _validate_check(check)
    return checks


def fetch_scan_refs(tree: Path, repo: str, number: int, base: str) -> tuple[str, str]:
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", base):
        raise ValueError("base branch invalid")
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo):
        raise ValueError("repository name invalid")
    remote = run(["git", "remote", "get-url", "origin"], cwd=tree).strip().removesuffix(".git")
    if remote not in (f"https://github.com/{repo}", f"git@github.com:{repo}", f"ssh://git@github.com/{repo}"):
        raise ValueError("scan tree origin is not the configured repository on github.com")
    base_ref = f"refs/pre-panel/base/{number}"
    head_ref = f"refs/pre-panel/head/{number}"
    run(["git", "fetch", "--quiet", "origin", f"refs/heads/{base}:{base_ref}",
         f"refs/pull/{number}/head:{head_ref}", "--force"], cwd=tree)
    return base_ref, head_ref


def scan_commits(tree: Path, base_ref: str, head_ref: str, head: str) -> bool:
    fetched = run(["git", "rev-parse", head_ref], cwd=tree).strip()
    if fetched != head:
        raise ValueError("PR head moved during scan")
    common = run(["git", "merge-base", base_ref, head_ref], cwd=tree).strip()
    # The scan configuration comes from the base revision, never from the tree's
    # checked-out files: a pull request cannot change the rules that scan its own commits.
    try:
        configuration = run(["git", "show", f"{base_ref}:.gitleaks.toml"], cwd=tree)
    except RuntimeError:
        raise ValueError("gitleaks configuration missing on base") from None
    if not configuration.strip():
        raise ValueError("gitleaks configuration empty on base")
    with tempfile.TemporaryDirectory() as scratch:
        config = Path(scratch) / "gitleaks.toml"
        config.write_text(configuration)
        run(["gitleaks", "git", str(tree), "--config", str(config),
             f"--log-opts={common}..{head_ref}", "--no-banner", "--redact"])
    return True


class RefusingArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(f"arguments invalid: {message}")


def main(argv: list[str] | None = None) -> int:
    parser = RefusingArgumentParser(description=__doc__)
    parser.add_argument("pr", type=int)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--expected-head", required=True, action="append")
    parser.add_argument("--scan-tree", required=True, type=Path)
    parser.add_argument("--size-limit", type=int, default=1200)
    reasons: list[str] = []
    try:
        args = parser.parse_args(argv)
        if args.pr < 1 or args.size_limit < 1:
            raise ValueError("PR number and size limit must be positive")
        if len(args.expected_head) != 1:
            raise ValueError("--expected-head must be supplied exactly once")
        args.expected_head = args.expected_head[0]
        if not re.fullmatch(r"[0-9a-f]{40}", args.expected_head):
            raise ValueError("arguments invalid: expected head must be a full 40-character lowercase SHA")
        data = gh_json(["pr", "view", str(args.pr), "--repo", args.repo, "--json",
                        "body,files,additions,deletions,headRefOid,baseRefName"])
        head = data["headRefOid"]
        base_name = data["baseRefName"]
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(str(exc))
        return 1
    # The remaining stages are independent: one failing must not hide another.
    if head != args.expected_head:
        reasons.append(f"PR head {head} differs from expected head {args.expected_head}")
    try:
        data["statusCheckRollup"] = head_checks(args.repo, head)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        data["statusCheckRollup"] = None
        reasons.append(f"checks unreadable: {exc}")
    base_ref = f"refs/pre-panel/base/{args.pr}"
    scan_result, scan_failed = False, False
    base_fetched = False
    try:
        base_ref, head_ref = fetch_scan_refs(args.scan_tree, args.repo, args.pr, base_name)
        base_fetched = True
        scan_result = scan_commits(args.scan_tree, base_ref, head_ref, head)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        scan_failed = True
        reasons.append(f"scan refused: {exc}")
    try:
        reasons += evaluate(
            data, path_exists=(lambda path: path_on_base(args.scan_tree, base_ref, path)) if base_fetched else None,
            scan_clean=lambda: scan_result or scan_failed, size_limit=args.size_limit)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        reasons.append(str(exc))
    try:
        live = gh_json(["pr", "view", str(args.pr), "--repo", args.repo, "--json", "headRefOid"])
        live_head = live["headRefOid"]
        if not isinstance(live_head, str) or not re.fullmatch(r"[0-9a-f]{40}", live_head):
            raise ValueError("head value malformed")
        if live_head != args.expected_head:
            reasons.append(f"PR head {live_head} differs from expected head {args.expected_head}")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        reasons.append(f"final PR head unreadable: {exc}")
    if reasons:
        for reason in reasons:
            print(reason)
        return 1
    print(f"GATE PASS {args.expected_head}")
    return 0


def path_on_base(tree: Path, base_ref: str, path: str) -> bool:
    if path.startswith("/") or ".." in Path(path).parts:
        return False
    for candidate in dict.fromkeys((path, unicodedata.normalize("NFC", path))):
        try:
            run(["git", "cat-file", "-e", f"{base_ref}:{candidate}"], cwd=tree)
            return True
        except RuntimeError:
            continue
    return False


if __name__ == "__main__":
    sys.exit(main())
