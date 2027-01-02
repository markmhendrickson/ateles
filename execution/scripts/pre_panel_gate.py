#!/usr/bin/env python3
"""Read-only pre-panel checks for one pull request head.

Configure with --repo, --expected-head, --scan-tree, --size-limit (default 1200), and
ATELES_GH_TOKEN. The scan tree must be a dedicated checkout whose origin is
the configured repository's HTTPS URL on github.com. Exit 0 and "GATE PASS <sha>" mean
every check passed; any other exit is a refusal with its reasons on stdout. This
command only reports: a launcher that starts a review panel must itself treat a
non-zero exit as a refusal. It does not count or limit panels. No credential
lookup occurs here. Normal completion creates no persistent state. Paths named in the
pull request body are NOT checked by this command.
Catchable termination signals stop the running child and remove the disposable scan
repository. SIGKILL and power loss cannot run cleanup: they may leave one
pre-panel-scan- directory under the system temporary directory until the operating
system's temporary-file cleanup removes it. That directory holds only objects of
pull requests already public in this repository, and no credentials.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from threading import current_thread, main_thread
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "daemons" / "apis"))
import check_pr_design_basis as design  # noqa: E402

GOOD = frozenset({"SUCCESS"})
RUN_STATUSES = frozenset({"QUEUED", "IN_PROGRESS", "COMPLETED", "WAITING", "REQUESTED", "PENDING"})
RUN_CONCLUSIONS = frozenset({"SUCCESS", "FAILURE", "NEUTRAL", "CANCELLED", "SKIPPED",
                             "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"})
STATUS_CONCLUSIONS = frozenset({"SUCCESS", "FAILURE", "ERROR", "PENDING"})
SCAN_TEMP_PREFIX = "pre-panel-scan-"
TERMINATION_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class Interrupted(BaseException):
    def __init__(self, signum: int):
        self.signum = signum


@contextmanager
def termination_handlers():
    if current_thread() is not main_thread():
        yield
        return
    previous = {signum: signal.getsignal(signum) for signum in TERMINATION_SIGNALS}
    interrupted = False

    def interrupt(signum, _frame):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise Interrupted(signum)

    try:
        with defer_termination():
            for signum in TERMINATION_SIGNALS:
                signal.signal(signum, interrupt)
        yield
    finally:
        with defer_termination():
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            if current_thread() is main_thread():
                for signum in signal.sigpending().intersection(TERMINATION_SIGNALS):
                    signal.sigwait({signum})


@contextmanager
def defer_termination():
    """Finish child creation or temporary-directory removal before handling a signal."""
    if current_thread() is main_thread() and hasattr(signal, "pthread_sigmask"):
        previous = signal.pthread_sigmask(signal.SIG_BLOCK, TERMINATION_SIGNALS)
        try:
            yield
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    else:
        yield


@contextmanager
def scan_directory():
    directory = None
    try:
        with defer_termination():
            directory = tempfile.TemporaryDirectory(prefix=SCAN_TEMP_PREFIX)
            path = directory.__enter__()
        yield path
    finally:
        if directory is not None:
            with defer_termination():
                directory.__exit__(*sys.exc_info())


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
    unreadable id, or conflicting content for one (kind, id) makes the history
    unresolved. A commit status and a check run have separate id namespaces."""
    latest: dict[tuple[str, str], dict] = {}
    seen: dict[tuple[str, int], tuple[str, str, str | None]] = {}
    for check in checks:
        kind, name = _validate_check(check)
        key = (kind, name)
        order = _creation_order(check)
        identity = (kind, order)
        content = (name, check["status"], check["conclusion"])
        if identity in seen and seen[identity] != content:
            raise ValueError(f"check {name} has conflicting content for the same record")
        seen[identity] = content
        if key not in latest:
            latest[key] = check
            continue
        earlier = _creation_order(latest[key])
        if order > earlier:
            latest[key] = check
    return latest


def check_state(checks: list[dict]) -> tuple[str, list[str]]:
    if not isinstance(checks, list):
        return "unreadable", ["check list unreadable"]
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


def evaluate(pr: dict, *, scan_clean, size_limit: int = 1200) -> list[str]:
    """Return every reason this head cannot start the requested review."""
    if not isinstance(pr, dict):
        return ["pull request unreadable"]
    reasons: list[str] = []
    head = pr.get("headRefOid")
    if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head):
        reasons.append("head unreadable")
    state, names = check_state(pr.get("statusCheckRollup"))
    if state != "green":
        reasons.append(f"checks {state}: {', '.join(names)}")
    body = pr.get("body")
    if not isinstance(body, str):
        reasons.append("Design basis: body unreadable")
    else:
        values = design.design_basis_lines(body)
        if not values:
            reasons.append("Design basis: line missing")
        else:
            judged = [design.judge_value(value) for value in values]
            if not any(ok for ok, _ in judged):
                reasons.append("Design basis: " + "; ".join(why for _, why in judged))
    additions, deletions = _count(pr, "additions"), _count(pr, "deletions")
    if additions is None or deletions is None:
        reasons.append("changed-line counts unreadable")
    elif type(size_limit) is not int or size_limit < 0:
        reasons.append("size limit unreadable")
    elif additions + deletions > size_limit:
        reasons.append(f"size {additions + deletions} exceeds {size_limit} changed lines")
    try:
        scan_passed = scan_clean() is True
    except Exception:
        scan_passed = False
    if not scan_passed:
        reasons.append("secret and personal-data scan failed or unreadable")
    return reasons


def run(command: list[str], *, cwd: Path | None = None, env: dict | None = None,
        pass_fds: tuple[int, ...] = ()) -> str:
    process = None
    finished = False
    try:
        with defer_termination():
            process = subprocess.Popen(command, cwd=cwd, env=env, text=True,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       start_new_session=True, pass_fds=pass_fds)
        stdout, _stderr = process.communicate()
        finished = True
        if process.returncode:
            raise RuntimeError(f"{command[0]} failed (exit {process.returncode})")
        return stdout
    finally:
        if process is not None and not finished:
            with defer_termination():
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.communicate()


def github_env() -> dict:
    token = os.environ.get("ATELES_GH_TOKEN", "")
    if not token:
        raise RuntimeError("ATELES_GH_TOKEN is unset")
    return {"GH_TOKEN": token, "PATH": os.environ.get("PATH", "")}


def git_env(*, authenticate: bool = False) -> dict:
    """Use a controlled Git configuration and no inherited credential channels."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("GIT_", "SSH_", "GH_")) and
           key not in ("ATELES_GH_TOKEN", "HOME", "XDG_CONFIG_HOME", "ASKPASS")}
    env.update(HOME="/dev/null", XDG_CONFIG_HOME="/dev/null",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false", SSH_ASKPASS="/bin/false")
    settings = [("credential.helper", ""), ("core.askPass", "/bin/false")]
    if authenticate:
        token = os.environ.get("ATELES_GH_TOKEN", "")
        if not token:
            raise RuntimeError("ATELES_GH_TOKEN is unset")
        authorization = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        settings.append(("http.https://github.com/.extraheader", f"AUTHORIZATION: basic {authorization}"))
    env["GIT_CONFIG_COUNT"] = str(len(settings))
    for index, (key, value) in enumerate(settings):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def git_run(args: list[str], *, cwd: Path | None = None, authenticate: bool = False) -> str:
    return run(["git", *args], cwd=cwd, env=git_env(authenticate=authenticate))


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


@contextmanager
def fetch_scan_refs(tree: Path, repo: str, number: int, base: str):
    """Fetch into an isolated bare repository that borrows only the tree's objects."""
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", base):
        raise ValueError("base branch invalid")
    if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo):
        raise ValueError("repository name invalid")
    if not tree.is_dir():
        raise ValueError("scan tree missing")
    remote_url = git_run(["remote", "get-url", "origin"], cwd=tree).strip()
    if remote_url not in (f"https://github.com/{repo}", f"https://github.com/{repo}.git"):
        raise ValueError("scan tree origin is not the configured repository on github.com")
    try:
        common_dir = Path(git_run(["rev-parse", "--git-common-dir"], cwd=tree).strip())
    except RuntimeError:
        raise ValueError("scan tree object directory missing or unreadable") from None
    if not common_dir.is_absolute():
        common_dir = tree / common_dir
    objects = (common_dir / "objects").resolve()
    if not objects.is_dir():
        raise ValueError("scan tree object directory missing")
    base_ref = f"refs/pre-panel/base/{number}"
    head_ref = f"refs/pre-panel/head/{number}"
    with scan_directory() as scratch:
        scan_repo = Path(scratch) / "repo.git"
        git_run(["init", "--bare", str(scan_repo)])
        alternate = scan_repo / "objects" / "info" / "alternates"
        alternate.write_text(f"{objects}\n")
        git_run(["fetch", "--quiet", "--no-write-fetch-head", "--force", remote_url,
                 f"refs/heads/{base}:{base_ref}", f"refs/pull/{number}/head:{head_ref}"],
                cwd=scan_repo, authenticate=True)
        base_commit = git_run(["rev-parse", base_ref], cwd=scan_repo).strip()
        yield scan_repo, base_ref, head_ref, base_commit


def scan_commits(tree: Path, base_ref: str, head_ref: str, head: str) -> bool:
    fetched = git_run(["rev-parse", head_ref], cwd=tree).strip()
    if fetched != head:
        raise ValueError("PR head moved during scan")
    common = git_run(["merge-base", base_ref, head_ref], cwd=tree).strip()
    # The scan configuration comes from the base revision, never from the tree's
    # checked-out files: a pull request cannot change the rules that scan its own commits.
    try:
        configuration = git_run(["show", f"{base_ref}:.gitleaks.toml"], cwd=tree)
    except RuntimeError:
        raise ValueError("gitleaks configuration missing on base") from None
    if not configuration.strip():
        raise ValueError("gitleaks configuration empty on base")
    # An unlinked file cannot survive process death as a second temporary directory.
    with tempfile.TemporaryFile(mode="w+t") as config:
        config.write(configuration)
        config.flush()
        run(["gitleaks", "git", str(tree), "--config", f"/proc/self/fd/{config.fileno()}",
             f"--log-opts={common}..{head_ref}", "--no-banner", "--redact"],
            env=git_env(), pass_fds=(config.fileno(),))
    return True


class RefusingArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(f"arguments invalid: {message}")


class VerdictWriter:
    """Buffer print's pieces until its complete verdict line can be committed."""

    def __init__(self):
        self.parts: list[str] = []
        self.committed = False

    def write(self, text: str) -> int:
        self.parts.append(text)
        if "\n" in text:
            sys.stdout.write("".join(self.parts))
            self.committed = True
            self.parts.clear()
        return len(text)

    def flush(self) -> None:
        if self.committed:
            sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    result, verdict = 1, "GATE REFUSE command did not complete"
    writer = VerdictWriter()
    try:
        with termination_handlers():
            try:
                result, verdict = _main(argv)
            except Interrupted as exc:
                result, verdict = 128 + exc.signum, f"GATE REFUSE run interrupted by {signal.Signals(exc.signum).name}"
            except (Exception, SystemExit) as exc:
                result, verdict = 1, f"GATE REFUSE command failed: {exc}"
            try:
                # The handler remains active through the verdict write. A signal
                # injected immediately before it replaces a prospective pass.
                print(verdict, file=writer, flush=True)
            except Interrupted as exc:
                if not writer.committed:
                    result = 128 + exc.signum
                    verdict = f"GATE REFUSE run interrupted by {signal.Signals(exc.signum).name}"
                    writer.parts.clear()
                    print(verdict, file=writer, flush=True)
            if result == 0:
                print("No persistent state remains after normal completion.", flush=True)
                print(f"SIGKILL or power loss may leave one {SCAN_TEMP_PREFIX} directory under the system "
                      "temporary directory until operating-system temporary-file cleanup; it contains "
                      "only already-public pull request objects and no credentials.", flush=True)
                print("Paths named in the pull request body are NOT checked by this command.", flush=True)
    except Interrupted as exc:
        if not writer.committed:
            result, verdict = 128 + exc.signum, f"GATE REFUSE run interrupted by {signal.Signals(exc.signum).name}"
            writer.parts.clear()
            print(verdict, file=writer, flush=True)
    except (Exception, SystemExit) as exc:
        if not writer.committed:
            result, verdict = 1, f"GATE REFUSE command failed: {exc}"
            writer.parts.clear()
            print(verdict, file=writer, flush=True)
    return result


def _main(argv: list[str] | None = None) -> int:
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
                        "body,additions,deletions,headRefOid,baseRefName,baseRefOid"])
        head = data["headRefOid"]
        base_name = data["baseRefName"]
        base_commit = data["baseRefOid"]
        if not isinstance(base_commit, str) or not re.fullmatch(r"[0-9a-f]{40}", base_commit):
            raise ValueError("base commit unreadable")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        return 1, f"GATE REFUSE {exc}"
    # The remaining stages are independent: one failing must not hide another.
    if head != args.expected_head:
        reasons.append(f"PR head {head} differs from expected head {args.expected_head}")
    try:
        data["statusCheckRollup"] = head_checks(args.repo, head)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        data["statusCheckRollup"] = None
        reasons.append(f"checks unreadable: {exc}")
    scan_result, scan_failed = False, False
    try:
        with fetch_scan_refs(args.scan_tree, args.repo, args.pr, base_name) as (scan_repo, base_ref, head_ref, fetched_base):
            if fetched_base != base_commit:
                raise ValueError("PR base commit moved before scan")
            scan_result = scan_commits(scan_repo, base_ref, head_ref, head)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        scan_failed = True
        reasons.append(f"scan refused: {exc}")
    try:
        reasons += evaluate(
            data, scan_clean=lambda: scan_result or scan_failed, size_limit=args.size_limit)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        reasons.append(str(exc))
    try:
        # Re-read the complete snapshot used to decide and scan. Any movement
        # invalidates the scan, including movement to another otherwise-green state.
        live = gh_json(["pr", "view", str(args.pr), "--repo", args.repo, "--json",
                        "body,additions,deletions,headRefOid,baseRefName,baseRefOid"])
        live_head = live["headRefOid"]
        if not isinstance(live_head, str) or not re.fullmatch(r"[0-9a-f]{40}", live_head):
            raise ValueError("head value malformed")
        if live_head != args.expected_head:
            reasons.append(f"PR head {live_head} differs from expected head {args.expected_head}")
        if live.get("baseRefName") != base_name:
            reasons.append("PR base changed during scan")
        if live.get("baseRefOid") != base_commit:
            reasons.append("PR base commit changed during scan")
        for field in ("body", "additions", "deletions"):
            if live.get(field) != data.get(field) or type(live.get(field)) is not type(data.get(field)):
                reasons.append(f"PR {field} changed during scan")
        try:
            live["statusCheckRollup"] = head_checks(args.repo, live_head)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            live["statusCheckRollup"] = None
            reasons.append(f"final checks unreadable: {exc}")
        if live["statusCheckRollup"] != data["statusCheckRollup"]:
            reasons.append("PR checks changed during scan")
        reasons += evaluate(live, scan_clean=lambda: scan_result or scan_failed,
                            size_limit=args.size_limit)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        reasons.append(f"final PR head unreadable: {exc}")
    if reasons:
        return 1, "GATE REFUSE " + "; ".join(dict.fromkeys(reasons))
    return 0, f"GATE PASS {args.expected_head}"


if __name__ == "__main__":
    sys.exit(main())
