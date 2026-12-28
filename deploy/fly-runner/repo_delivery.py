"""Repository work for a Fly job that delivers a branch: the clone, and the
import of the agent's commits into a repository the agent cannot touch.

Not wired into ``run_job.py`` yet: nothing here runs until a later change
hands a job a delivery and an operator opts in.

The trust boundary
------------------
``run_job.py`` runs as root and is the only process that ever holds the job's
GitHub token. The CLI runs as an unprivileged user and never sees it. This
module keeps that boundary for the repository itself:

* ``origin.git`` is a bare repository owned by root that the agent cannot
  read or write. It is fetched from GitHub with the token passed in the
  fetching process's environment only (never written to any config file or
  URL).
* The agent works in ``checkout/``, a plain clone of ``origin.git`` that it
  owns. Everything in it, including its ``.git`` directory, is treated as
  hostile once the agent has run.
* The agent's work comes back as a git bundle written by a process running as
  the agent. Root reads that one file without following links, then fetches
  it into a quarantine ref in ``origin.git`` with fsck on, hooks off, and no
  system, global or agent configuration. Before the branch is updated, root
  checks that the bundle names only the assigned branch, that its head
  descends from the base, that it adds no more than a fixed number of
  commits, has no merges (with the one exception below), adds no submodule,
  ``.gitmodules``, path that escapes the repository or link that points
  outside it, and no oversized object.

One merge of the base branch, for a correction only
---------------------------------------------------
A correction to an existing pull request may need to merge the PR's base
branch to resolve a conflict; a rebase is impossible, since the branch must
stay a fast-forward of the admitted head. Exactly one shape is accepted: one
merge, with exactly two parents, whose first parent descends from the
admitted head and whose second parent is a commit root itself confirms, from
GitHub's compare API, is reachable from the PR's base branch. The bundle must
name that commit as a prerequisite (it carries none of the base branch's
history); root fetches it alone, depth 1, after the confirmation, and checks
the clone cap again. The merge result is checked against BOTH parents, so
conflict resolutions and any edit made inside the merge are judged like any
other change. The commit cap counts only what lies beyond the base and that
commit; the file-size cap applies to every new object AND to the content of
every path the delivered commits add or change (the merge judged against its
base-branch parent), whether or not that content is already in the
repository, so a path pointed at an oversized blob the base branch already
holds is refused like a new one. Every other merge shape, a merge on a new-PR job, and any
case root cannot establish, is refused as before.

Path names are raw bytes
------------------------
Every git output that feeds a decision is read NUL-terminated (``-z``) or as
fixed-format object ids, and path names and link targets are parsed and
compared as bytes. Nothing is decoded or unquoted, and no path is passed back
to git as an argument.

Limits, stated plainly
----------------------
* The clone cap (``MAX_ORIGIN_BYTES``) is checked after the fetch: it decides
  whether the clone is accepted, it does not bound peak disk use while the
  fetch runs.
* Paths and links are checked on the entries the agent's commits add or
  change. A changed link's target is checked lexically and, in addition, every
  component it passes through is looked up in the commit's tree: a target that
  passes through any link (one inherited from the base included), or names a
  link, is refused. A changed ordinary path cannot pass through a link: a git
  tree cannot hold a link and a path below it at once.
* The file-size cap (``MAX_BLOB_BYTES``) applies to every object the range
  adds AND to the content of every entry an agent commit adds or changes,
  including a mode change, a link and a merge's result against its
  base-branch parent, even when that content is an object the repository
  already holds. Content the merge only brings in from the base branch,
  unchanged, is not the agent's and is not sized.

Errors
------
Every failure an exported function reports is a ``RepoWorkError`` with a
fixed category (``clone_failed``, ``import_refused``, ...), a fixed reason
and, for a git failure, only the class of its exit status. Git's output and
arguments, and the file names and messages of filesystem errors, are never
forwarded, and no error is chained to one that carries them. Nothing is kept
for debugging.

Import contract
---------------
``import_agent_work`` returns ``Imported`` only when the branch is recorded
in ``origin.git`` AND the quarantine ref is confirmed gone. ANY
``RepoWorkError`` means nothing may be pushed, whatever state it reports. If
the quarantine ref cannot be removed after the branch was recorded, the
branch record is deleted and read back: the error says the withdrawal was
confirmed only when the branch was read back absent, and otherwise that it is
unresolved.

Each import attempt copies the agent's bundle to a private file in the job
directory, replacing any copy a previous attempt left, and removes it on every
exit path of the attempt, including a refusal or failure while copying. A
failed removal never replaces the error already being raised; after an
otherwise successful import it is ``import_failed``. ``remove_work`` removes
the copy with everything else.
"""

from __future__ import annotations

import base64
import contextlib
import functools
import json
import os
import re
import shutil
import stat
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

GIT = shutil.which("git", path="/usr/local/bin:/usr/bin:/bin") or "/usr/bin/git"
WORK_ROOT = Path("/work")
# Never under the login volume or the job's credential directory.
FORBIDDEN_ROOTS = ("/data", "/run/job")

# Branches a builder may deliver to: <builder>/<slug>-<YYYYmmddTHHMMSS>-<6 hex>,
# the same shape local builds use. Anything else (the default branch, a
# release branch, a ref path, an uppercase or dotted name) is refused.
BUILDER_PREFIXES = ("cicada",)
BRANCH_RE = re.compile(
    r"(?:%s)/[a-z0-9]+(?:-[a-z0-9]+)*-[0-9]{8}T[0-9]{6}-[0-9a-f]{6}" % "|".join(BUILDER_PREFIXES),
    re.ASCII,
)
BASE_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", re.ASCII)
_OID_RE = re.compile(rb"[0-9a-f]{40}")

MAX_ORIGIN_BYTES = 300 * 1024 * 1024
# A conservative 2 GB decimal rootfs is 1907 MiB. At this ceiling,
# 3 * 512 MiB (bare origin, checkout Git objects, checkout files) plus
# 2 * 50 MiB (export and private import bundles) = 1636 MiB, leaving
# 271 MiB for the runner and transient work. This is a planning bound:
# a checkout with unusually high decompression can still exhaust disk and
# fail the job safely.
ABSOLUTE_ORIGIN_CEILING_BYTES = 512 * 1024 * 1024
MAX_BUNDLE_BYTES = 50 * 1024 * 1024
MAX_BLOB_BYTES = 10 * 1024 * 1024
MAX_COMMITS = 50
GIT_TIMEOUT_SECONDS = 300

QUARANTINE_REF = "refs/ateles/incoming"
# A correction's one allowed merge: its second parent, fetched from GitHub by
# root (depth 1) once the importer has confirmed it is on the PR's base branch.
BASE_PARENT_REF = "refs/ateles/base-parent"
MAX_BUNDLE_HEADER_BYTES = 64 * 1024
BUNDLE_NAME = "work.bundle"
IMPORT_COPY_NAME = "import.bundle"
_GITLINK_MODE = b"160000"
_SYMLINK_MODE = b"120000"
_ZERO = "0" * 40

# Error categories: what the caller acts on.
WORK_ROOT_REFUSED = "work_root_refused"
WORK_FAILED = "work_failed"
BRANCH_REFUSED = "branch_refused"
CLONE_FAILED = "clone_failed"
CLONE_REFUSED = "clone_refused"
CHECKOUT_FAILED = "checkout_failed"
EXPORT_FAILED = "export_failed"
IMPORT_FAILED = "import_failed"
IMPORT_REFUSED = "import_refused"
QUARANTINE_FAILED = "quarantine_failed"
PUSH_REFUSED = "push_refused"
PUSH_FAILED = "push_failed"
PR_FAILED = "pr_failed"
NO_TIME = "no_time"
NO_TIME_REASON = "the delivery deadline has passed; the step was not started"
# A git or API call is started only with at least this much time left.
MIN_CALL_SECONDS = 1.0

# Delivery to GitHub: the push target and API. Fixed in code; a job cannot
# name another host. Tests replace them with local stand-ins.
GITHUB_REMOTE = "https://github.com/{repository}.git"
GITHUB_REMOTE_TRANSPORT = "https"
GITHUB_API = "https://api.github.com"
# A release-looking or default-looking branch is never pushed, whatever the
# builder pattern says.
_PROTECTED_BRANCH_RE = re.compile(r"(?i)(?:main|master|trunk|develop|release(?:[/_-].*)?|releases(?:/.*)?"
                                  r"|hotfix(?:/.*)?|v?[0-9]+(?:\.[0-9]+)*)")  # fmt: skip
_REPOSITORY_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}", re.ASCII)
# The agent's pull request text: <export>/pull_request.md, first line the title.
PR_TEXT_NAME = "pull_request.md"
PR_BODY_NAME = "pull_request_body.md"  # never applied; a correction that writes it is reported "ignored"
MAX_PR_TEXT_BYTES = 64 * 1024
MAX_PR_TITLE_CHARS = 256
API_TIMEOUT_SECONDS = 30
# GitHub moves a pull request's head shortly after a push, not at once. After
# our own push, a PR whose only difference is its head is read again every
# interval for at most this long in total, within the delivery deadline.
HEAD_CATCH_UP_SECONDS = 30.0
HEAD_CATCH_UP_INTERVAL_SECONDS = 5.0
# The clock and sleep the catch-up wait uses; tests replace them.
_clock = time.time
_sleep = time.sleep

WITHDRAWAL_CONFIRMED = ("the quarantine ref could not be removed; the branch record was withdrawn "
                        "and read back absent; nothing may be pushed")  # fmt: skip
WITHDRAWAL_UNRESOLVED = ("the quarantine ref could not be removed and the branch record could not "
                         "be confirmed withdrawn; nothing may be pushed")  # fmt: skip


class RepoWorkError(Exception):
    """A step was refused or failed. Carries a fixed category, a fixed reason
    and at most the class of a git exit status; never a value."""

    def __init__(self, category: str, reason: str, status: str = "") -> None:
        self.category, self.reason, self.status = category, reason, status
        super().__init__(f"{category}: {reason}" + (f" [{status}]" if status else ""))


def _boundary(category: str):
    """Exported functions report every failure as ``RepoWorkError``: an
    unexpected filesystem or parsing error becomes *category* with a fixed
    reason, raised OUTSIDE the handler so it is chained to nothing."""

    def wrap(fn):
        @functools.wraps(fn)
        def guarded(*args, **kwargs):
            failed = False
            try:
                return fn(*args, **kwargs)
            except RepoWorkError:
                raise
            except (OSError, ValueError, TypeError, UnicodeError):
                failed = True
            if failed:
                raise RepoWorkError(category, "a filesystem or parsing step failed", "os_error")
            raise AssertionError("unreachable")  # pragma: no cover

        return guarded

    return wrap


@dataclass(frozen=True)
class Work:
    root: Path
    job: Path
    origin: Path
    checkout: Path
    export: Path
    home: Path


@dataclass(frozen=True)
class Imported:
    head: str
    commits: int


# ── Work roots: one guard for every entry point ──────────────────────────────


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


@_boundary(WORK_ROOT_REFUSED)
def check_work_root(root: Path) -> Path:
    """*root* as given, when it is absolute, normalised, free of links in
    every component and outside the login volume and the job directory.
    Every entry point that deletes or creates under a work root applies it."""
    text = str(root)
    if not os.path.isabs(text) or os.path.normpath(text) != text:
        raise RepoWorkError(WORK_ROOT_REFUSED, "not an absolute, normalised path")
    if os.path.realpath(text) != text:
        raise RepoWorkError(WORK_ROOT_REFUSED, "passes through a link")
    for bad in FORBIDDEN_ROOTS:
        if _under(text, bad) or _under(bad, text):
            raise RepoWorkError(WORK_ROOT_REFUSED, "overlaps the login volume or the job directory")
    return root


def _check_work(work: Work) -> Work:
    """A ``Work`` is accepted only with the layout ``prepare_work`` gives."""
    check_work_root(work.root)
    job = work.job
    if job.parent != work.root or not job.name.startswith("job-") or work != _layout(work.root, job):
        raise RepoWorkError(WORK_ROOT_REFUSED, "not a prepared job layout")
    if os.path.realpath(job) != str(job):
        raise RepoWorkError(WORK_ROOT_REFUSED, "passes through a link")
    return work


def _layout(root: Path, job: Path) -> Work:
    return Work(root=root, job=job, origin=job / "origin.git", checkout=job / "checkout",
                export=job / "export", home=job / "home")  # fmt: skip


def _remove(path: Path) -> None:
    """Remove *path* without following a link at any level."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        os.unlink(path)


def _clear(root: Path) -> None:
    """Delete everything under an ALREADY GUARDED *root*, never following a
    link. Private: every exported caller applies ``check_work_root`` first."""
    if os.path.islink(root) or not root.is_dir():
        raise RepoWorkError(WORK_ROOT_REFUSED, "not a plain directory")
    for entry in os.listdir(root):
        _remove(root / entry)


@_boundary(WORK_FAILED)
def clear_work_root(root: Path) -> None:
    """Delete everything under *root*, never following a link. A refused
    root deletes nothing."""
    _clear(check_work_root(root))


@_boundary(WORK_FAILED)
def prepare_work(root: Path = WORK_ROOT, *, run_id: str) -> Work:
    """Clear any leftover work and lay out this job's directories (root-owned;
    the agent can traverse the job directory but write only its checkout and
    its export directory, which ``make_checkout`` hands over)."""
    check_work_root(root)
    root.mkdir(mode=0o711, parents=True, exist_ok=True)
    _clear(root)
    safe = "".join(c for c in run_id if c.isalnum() or c in "-_")[:40] or "run"
    job = root / f"job-{safe}"
    job.mkdir(mode=0o711)
    work = _layout(root, job)
    work.home.mkdir(mode=0o700)
    return work


@_boundary(WORK_FAILED)
def remove_work(root: Path = WORK_ROOT) -> None:
    """The job's ``finally``: nothing of the clone outlives the job. A
    refused root deletes nothing."""
    check_work_root(root)
    if os.path.lexists(root):
        _clear(root)


# ── Git, with nothing inherited ──────────────────────────────────────────────


def auth_config(token: str) -> list[tuple[str, str]]:
    """The one setting that authenticates a fetch or push to GitHub, for a
    process environment only: an ``Authorization`` header, never a URL or a
    config file."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return [("http.https://github.com/.extraheader", f"AUTHORIZATION: basic {basic}")]


def git_env(home: Path, *, allow: str, config: list[tuple[str, str]] = ()) -> dict[str, str]:
    """A git environment built from scratch: no system or global config, no
    replace objects, no prompts, hooks off, only the named transports."""
    settings = [
        ("core.hooksPath", "/dev/null"),
        ("credential.helper", ""),
        ("core.fsmonitor", "false"),
        ("transfer.fsckObjects", "true"),
        ("fetch.fsckObjects", "true"),
        # No automatic maintenance: git 2.47+ runs it detached after fetch and
        # commit, and a background git still writing (its lock file, a repack)
        # makes ``remove_work`` fail with the work directory left behind.
        ("maintenance.auto", "false"),
        ("gc.auto", "0"),
        ("protocol.allow", "never"),
        *[(f"protocol.{name}.allow", "always") for name in allow.split(":")],
        *config,
    ]
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_LITERAL_PATHSPECS": "1",
        "GIT_ALLOW_PROTOCOL": allow,
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "GIT_CONFIG_COUNT": str(len(settings)),
    }
    for i, (key, value) in enumerate(settings):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


# The wall-clock time by which every git and API call must have finished,
# while a ``bounded_by`` block is active; None outside one.
_DEADLINE: list[float] = []


@contextlib.contextmanager
def bounded_by(deadline: float):
    """Bound every git and API call made inside the block by *deadline*."""
    _DEADLINE.append(deadline)
    try:
        yield
    finally:
        _DEADLINE.pop()


def _call_timeout(limit: float) -> float | None:
    """How long the next git or API call may take, or None when the active
    deadline leaves less than ``MIN_CALL_SECONDS``: the call is then not
    started at all (never a fresh minimum allowance)."""
    if not _DEADLINE:
        return limit
    left = _DEADLINE[-1] - time.time()
    if left < MIN_CALL_SECONDS:
        return None
    return min(limit, left)


def _run(args: list[str], *, env: dict[str, str], ident: tuple[int, int] | None = None,
         stdin: bytes | None = None) -> subprocess.CompletedProcess | str:  # fmt: skip
    """Run git; the completed process, or the class of why it did not run or
    finish (``no_time`` when the deadline leaves no time to start it)."""
    drop = {} if ident is None else {"user": ident[0], "group": ident[1], "extra_groups": []}
    limit = _call_timeout(GIT_TIMEOUT_SECONDS)
    if limit is None:
        return NO_TIME
    outcome: subprocess.CompletedProcess | str = "not_started"
    try:
        outcome = subprocess.run([GIT, *args], env=env, capture_output=True, input=stdin,
                                 timeout=limit, check=False,
                                 **drop)  # fmt: skip
    except subprocess.TimeoutExpired:
        outcome = "timed_out"
    except (OSError, subprocess.SubprocessError):
        outcome = "not_started"
    return outcome


def _require_time() -> None:
    """Refuse to start an external step once the active deadline is spent."""
    if _call_timeout(GIT_TIMEOUT_SECONDS) is None:
        raise RepoWorkError(NO_TIME, NO_TIME_REASON)


def _status_class(done: subprocess.CompletedProcess | str) -> str:
    if isinstance(done, str):
        return done
    return "killed_by_signal" if done.returncode < 0 else "exit_nonzero"


def _git(args: list[str], *, env: dict[str, str], category: str, reason: str,
         ident: tuple[int, int] | None = None, stdin: bytes | None = None) -> bytes:  # fmt: skip
    """Run git and return its raw output; on failure raise *category*/*reason*
    with only the class of the exit status. Git's stderr is discarded."""
    done = _run(args, env=env, ident=ident, stdin=stdin)
    if done == NO_TIME:
        raise RepoWorkError(NO_TIME, NO_TIME_REASON)
    if isinstance(done, str) or done.returncode != 0:
        raise RepoWorkError(category, reason, _status_class(done))
    return done.stdout


def _oid(raw: bytes, category: str, reason: str) -> str:
    """One object id from git's output, or *category*/*reason*."""
    value = raw.strip()
    if not _OID_RE.fullmatch(value):
        raise RepoWorkError(category, reason)
    return value.decode("ascii")


def _ref_present(origin: list[str], env: dict[str, str], ref: str) -> bool | None:
    """True or False when git answered; None when it could not say."""
    check = _run([*origin, "rev-parse", "--verify", "-q", ref], env=env)
    if isinstance(check, str) or check.returncode not in (0, 1):
        return None
    return check.returncode == 0


def _size(path: Path) -> int:
    total = 0
    for dirpath, _, files in os.walk(path):
        for name in files:
            total += os.lstat(os.path.join(dirpath, name)).st_size
    return total


# ── The clone ────────────────────────────────────────────────────────────────


@_boundary(CLONE_FAILED)
def clone_origin(work: Work, *, url: str, base_branch: str, token: str,
                 allow: str = "https", max_bytes: int = MAX_ORIGIN_BYTES,
                 expected_head: str = "") -> str:  # fmt: skip
    """Fetch the base branch (depth 1) into a fresh root-owned ``origin.git``
    and return its commit. The token reaches only the fetching process."""
    # A cap that is not a positive integer, or that exceeds the absolute
    # ceiling, is not honoured at all: it falls to the default, never upward
    # (the same rule Apis applies when it chooses the cap).
    if type(max_bytes) is not int or not 0 < max_bytes <= ABSOLUTE_ORIGIN_CEILING_BYTES:
        max_bytes = MAX_ORIGIN_BYTES
    _check_work(work)
    if expected_head:
        if not isinstance(expected_head, str) or not _OID_RE.fullmatch(expected_head.encode("ascii", "replace")):
            raise RepoWorkError(CLONE_REFUSED, "the admitted head is not an object id")
        check_branch(base_branch, existing=True)
    if (not expected_head and (not isinstance(base_branch, str) or not BASE_BRANCH_RE.fullmatch(base_branch)
                              or ".." in base_branch)):  # fmt: skip
        raise RepoWorkError(CLONE_REFUSED, "the base branch name is not acceptable")
    _require_time()
    plain = git_env(work.home, allow=allow)
    origin = ["-C", str(work.origin)]
    _git(["init", "-q", "--bare", str(work.origin)], env=plain, category=CLONE_FAILED,
         reason="creating the origin repository")  # fmt: skip
    os.chmod(work.origin, 0o700)  # root's alone
    _git([*origin, "fetch", "-q", "--depth=1", "--no-tags", "--no-write-fetch-head", url,
          f"+refs/heads/{base_branch}:refs/heads/{base_branch}"],
         env=git_env(work.home, allow=allow, config=auth_config(token)),
         category=CLONE_FAILED, reason="fetching the base branch")  # fmt: skip
    _git([*origin, "symbolic-ref", "HEAD", f"refs/heads/{base_branch}"], env=plain,
         category=CLONE_FAILED, reason="setting the origin head")  # fmt: skip
    if _size(work.origin) > max_bytes:
        raise RepoWorkError(CLONE_REFUSED, "the clone is larger than the accepted size")
    head = _oid(_git([*origin, "rev-parse", "--verify", f"refs/heads/{base_branch}^{{commit}}"],
                     env=plain, category=CLONE_FAILED, reason="reading the base"),
                CLONE_FAILED, "reading the base")  # fmt: skip
    if expected_head and head != expected_head:
        raise RepoWorkError(CLONE_REFUSED, "the existing branch moved from its admitted head")
    return head


@_boundary(CHECKOUT_FAILED)
def make_checkout(work: Work, *, branch: str, base_branch: str, repository: str,
                  ident: tuple[int, int] | None, author: tuple[str, str],
                  existing: bool = False) -> None:  # fmt: skip
    """The agent's checkout of ``origin.git`` on its assigned branch, handed to
    the agent's user with its export directory. Its remote names the plain
    https URL; it carries no credential."""
    _check_work(work)
    check_branch(branch, existing=existing)
    env = git_env(work.home, allow="file")
    checkout = ["-C", str(work.checkout)]
    _require_time()
    _git(["clone", "-q", "--no-hardlinks", "--branch", base_branch, str(work.origin),
          str(work.checkout)], env=env, category=CHECKOUT_FAILED,
         reason="cloning the origin repository")  # fmt: skip
    for key, value in (("remote.origin.url", f"https://github.com/{repository}.git"),
                       ("user.name", author[0]), ("user.email", author[1])):  # fmt: skip
        _git([*checkout, "config", key, value], env=env, category=CHECKOUT_FAILED,
             reason="configuring the checkout")  # fmt: skip
    if not existing:
        _git([*checkout, "checkout", "-q", "-b", branch], env=env, category=CHECKOUT_FAILED,
             reason="creating the assigned branch")  # fmt: skip
    work.export.mkdir(mode=0o700)
    if ident is not None:
        for path in (work.checkout, work.export):
            for dirpath, dirnames, filenames in os.walk(path):
                os.chown(dirpath, *ident)
                for name in [*dirnames, *filenames]:
                    os.chown(os.path.join(dirpath, name), *ident, follow_symlinks=False)


# An existing pull request's head may be any well-formed branch of the same
# repository (a session opens PRs on branches of its own choosing), not only a
# builder branch. Every other existing-PR check still applies: the PR must be
# open, unmerged, same-repository, on exactly this head, and the push is a
# lease-guarded fast-forward. The default and release-looking names are refused
# by ``check_push_branch``. Kept equal to ``build_delivery.EXISTING_BRANCH_RE``.
EXISTING_BRANCH_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", re.ASCII)


def existing_branch_name_ok(branch: object) -> bool:
    return bool(isinstance(branch, str) and EXISTING_BRANCH_RE.fullmatch(branch)
                and not branch.startswith(("refs/", "HEAD"))
                and not any(x in branch for x in ("..", "//"))
                and not branch.endswith(("/", ".", ".lock"))
                and not any(p.startswith(".") or p.endswith(".lock") for p in branch.split("/")))


def check_branch(branch: str, *, existing: bool = False) -> str:
    matched = isinstance(branch, str) and BRANCH_RE.fullmatch(branch)
    if existing:
        matched = existing_branch_name_ok(branch)
    if not matched:
        raise RepoWorkError(BRANCH_REFUSED, "the branch name does not match the builder pattern")
    return branch


# ── The import ───────────────────────────────────────────────────────────────


@_boundary(EXPORT_FAILED)
def export_agent_work(work: Work, *, branch: str, base: str,
                      ident: tuple[int, int] | None, existing: bool = False) -> bool:  # fmt: skip
    """Run AS THE AGENT: bundle the assigned branch's commits after *base*
    into the export directory. False when the branch adds nothing. What it
    writes is untrusted; ``import_agent_work`` checks all of it."""
    _check_work(work)
    check_branch(branch, existing=existing)
    env = git_env(work.home, allow="file")
    env["HOME"] = str(work.export)
    checkout = ["-C", str(work.checkout)]
    _require_time()
    head = _oid(_git([*checkout, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}"],
                     env=env, ident=ident, category=EXPORT_FAILED,
                     reason="reading the assigned branch"),
                EXPORT_FAILED, "reading the assigned branch")  # fmt: skip
    if head == base:
        return False
    # A fetched branch based on an ancestor outside the depth-1 clone is not
    # an extension of the admitted head. Bundling ^base in that case walks the
    # fetched branch's other ancestry and can include its entire old tree.
    # Refuse before making a large bundle; the importer requires this same
    # ancestry and cannot safely push a divergent head.
    ancestor = _run([*checkout, "merge-base", "--is-ancestor", base, head], env=env, ident=ident)
    if isinstance(ancestor, str) or ancestor.returncode != 0:
        raise RepoWorkError(EXPORT_FAILED, "the branch does not descend from the admitted base")
    # A branch that descends from the base can still merge in unrelated history,
    # which `^base` would bundle whole. The importer refuses every merge but the
    # one shape ``_base_merge_parent`` describes, so refuse the same here, before
    # a bundle is built. The allowed merge's second parent is excluded from the
    # bundle: the base branch's history never travels in it.
    second = _export_merge_parent(checkout, env, ident, branch, base) if existing else ""
    if not second:
        merges = _git([*checkout, "rev-list", "--min-parents=2", f"{base}..refs/heads/{branch}"],
                      env=env, ident=ident, category=EXPORT_FAILED, reason="looking for merges")
        if merges.strip():
            raise RepoWorkError(EXPORT_FAILED, "the branch contains a merge commit")
    _git([*checkout, "bundle", "create", "-q", str(work.export / BUNDLE_NAME),
          f"refs/heads/{branch}", f"^{base}", *([f"^{second}"] if second else [])],
         env=env, ident=ident, category=EXPORT_FAILED,
         reason="bundling the agent's work")  # fmt: skip
    return True


def _parents(repo: list[str], env: dict[str, str], commit: str, category: str,
             ident: tuple[int, int] | None = None) -> list[str]:
    """*commit*'s parents, in order, as object ids."""
    raw = _git([*repo, "rev-list", "--parents", "-n", "1", commit], env=env, ident=ident,
               category=category, reason="reading a commit's parents").split()  # fmt: skip
    if not raw or not all(_OID_RE.fullmatch(o) for o in raw) or raw[0].decode("ascii") != commit:
        raise RepoWorkError(category, "reading a commit's parents")
    return [o.decode("ascii") for o in raw[1:]]


def _export_merge_parent(checkout: list[str], env: dict[str, str], ident: tuple[int, int] | None,
                         branch: str, base: str) -> str:
    """For a correction: the second parent of the branch's one merge of
    another line of history, or ``""`` when the branch has no merge on its
    first-parent line. Any other merge shape is refused here; whether that
    parent is on the pull request's base branch is the importer's to confirm
    (the agent's checkout cannot vouch for it)."""
    first = _git([*checkout, "rev-list", "--first-parent", "--min-parents=2",
                  f"{base}..refs/heads/{branch}"], env=env, ident=ident, category=EXPORT_FAILED,
                 reason="looking for merges").split()  # fmt: skip
    if not first:
        return ""
    refused = RepoWorkError(EXPORT_FAILED, "the branch contains a merge commit other than one "
                            "merge of the base branch")  # fmt: skip
    if len(first) != 1 or not _OID_RE.fullmatch(first[0]):
        raise refused
    merge = first[0].decode("ascii")
    parents = _parents(checkout, env, merge, EXPORT_FAILED, ident)
    if len(parents) != 2:
        raise refused
    on_line = _run([*checkout, "merge-base", "--is-ancestor", base, parents[0]], env=env, ident=ident)
    if isinstance(on_line, str) or on_line.returncode != 0:
        raise refused
    others = _git([*checkout, "rev-list", "--min-parents=2", f"{base}..refs/heads/{branch}",
                   f"^{parents[1]}"], env=env, ident=ident, category=EXPORT_FAILED,
                  reason="looking for merges").split()  # fmt: skip
    if others != first:
        raise refused
    return parents[1]


def count_new_commits(work: Work, branch: str, base: str,
                      ident: tuple[int, int] | None = None) -> int | str:
    """A bounded numeric count from the checkout, or unknown if unreadable.

    The checkout belongs to the agent user, so git runs AS the agent, with the same
    environment ``export_agent_work`` uses: run as root it would refuse the repository
    ("dubious ownership") and the count would always read unknown."""
    if not base or not isinstance(branch, str) or not isinstance(base, str):
        return "unknown"
    env = git_env(work.home, allow="file")
    env["HOME"] = str(work.export)
    done = _run(["-C", str(work.checkout), "rev-list", "--count", f"{base}..refs/heads/{branch}"],
                env=env, ident=ident)
    if isinstance(done, str) or done.returncode != 0:
        return "unknown"
    raw = done.stdout.strip()
    if not raw.isdigit() or len(raw) > 5:
        return "unknown"
    count = int(raw)
    return count if count <= 10000 else "unknown"


def _open_export(work: Work) -> int:
    """The agent's bundle, opened without following a link at either level;
    a descriptor, or a refusal raised outside any handler."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    reason = ""
    dfd = fd = -1
    try:
        dfd = os.open(work.export, os.O_RDONLY | os.O_DIRECTORY | nofollow)
    except OSError:
        reason = "the export directory is missing or is a link"
    if not reason:
        try:
            fd = os.open(BUNDLE_NAME, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0),
                         dir_fd=dfd)  # fmt: skip
        except OSError:
            reason = "the bundle is missing or is a link"
        finally:
            os.close(dfd)
    if reason:
        raise RepoWorkError(IMPORT_REFUSED, reason)
    return fd


def _copy_export(work: Work, max_bytes: int, copy: Path) -> None:
    """Copy the agent's bundle into *copy*, the job directory's private copy
    (root's, mode 0600), replacing any copy an earlier attempt left. The
    caller removes *copy* on every exit path."""
    fd = _open_export(work)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RepoWorkError(IMPORT_REFUSED, "the bundle is not a regular file")
        _remove(copy)
        out_fd = os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(out_fd, "wb") as out:
            total = 0
            while chunk := os.read(fd, 1024 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise RepoWorkError(IMPORT_REFUSED, "the bundle is larger than accepted")
                out.write(chunk)
    finally:
        os.close(fd)


def _removed(path: Path) -> bool:
    """Remove *path*; True when it is gone. Never raises, so a failed removal
    cannot mask the error that is already propagating."""
    try:
        _remove(path)
    except OSError:
        return False
    return not os.path.lexists(path)


def _bad_path(path: bytes) -> str:
    """Why a path an agent commit adds or changes is refused, or ``""``.
    Compared as bytes; ASCII case folding only."""
    for part in path.split(b"/"):
        folded = part.lower().rstrip(b". ")
        if part in (b"", b".", b"..") or folded in (b".git", b"git~1"):
            return "a path leaves the repository or enters .git"
        if folded == b".gitmodules":
            return "a submodule definition is added"
    return ""


def _link_target_path(path: bytes, target: bytes) -> bytes | None:
    """The repository path (bytes) a link's target names, or None when it is
    absolute, climbs above the root, or has a ``..`` after an ordinary name
    (that name may itself be a link)."""
    if not target or target.startswith(b"/") or b"\0" in target:
        return None
    parts = [p for p in target.split(b"/") if p not in (b"", b".")]
    ups = 0
    while ups < len(parts) and parts[ups] == b"..":
        ups += 1
    rest = parts[ups:]
    base = [p for p in path.split(b"/")[:-1] if p]
    if ups > len(base) or b".." in rest:
        return None
    resolved = b"/".join(base[:len(base) - ups] + rest)
    return None if resolved and _bad_path(resolved) else resolved


def _links_in(origin: list[str], env: dict[str, str], commit: str) -> set[bytes]:
    """Every link path in *commit*'s tree, as raw bytes (``ls-tree -r -z``,
    no path arguments)."""
    raw = _git([*origin, "ls-tree", "-r", "-z", "--full-tree", commit], env=env,
               category=IMPORT_FAILED, reason="reading a commit's tree")  # fmt: skip
    links = set()
    for entry in raw.split(b"\0"):
        meta, tab, name = entry.partition(b"\t")
        if not tab:
            continue
        if meta.split(b" ", 1)[0] == _SYMLINK_MODE:
            links.add(name)
    return links


def _passes_through_a_link(links: set[bytes], resolved: bytes) -> bool:
    """Whether *resolved*, or any directory it passes through, is a link."""
    parts = resolved.split(b"/") if resolved else []
    return any(b"/".join(parts[:i]) in links for i in range(1, len(parts) + 1))


def _drop_quarantine(origin: list[str], env: dict[str, str]) -> bool:
    """Remove the quarantine ref; True only when it is read back absent."""
    for _ in range(2):
        _run([*origin, "update-ref", "-d", QUARANTINE_REF], env=env)
        if _ref_present(origin, env, QUARANTINE_REF) is False:
            return True
    return False


@dataclass(frozen=True)
class _BaseSource:
    """Where a correction's one allowed merge parent must be confirmed and
    fetched from: the PR's base branch on the target repository."""
    repository: str
    base_branch: str
    token: str
    home: Path
    max_origin_bytes: int


@_boundary(IMPORT_FAILED)
def import_agent_work(work: Work, *, branch: str, base: str,
                      max_bundle_bytes: int = MAX_BUNDLE_BYTES,
                      max_commits: int = MAX_COMMITS,
                      max_blob_bytes: int = MAX_BLOB_BYTES,
                      existing: bool = False, repository: str = "",
                      pr_base_branch: str = "", token: str = "",
                      max_origin_bytes: int = MAX_ORIGIN_BYTES) -> Imported:  # fmt: skip
    """Root's side: check the agent's bundle and, only if every check passes,
    point ``refs/heads/<branch>`` in ``origin.git`` at its head. See the
    module's import contract.

    A correction (*existing*) that is also given the PR's *repository*,
    *pr_base_branch* and *token* may carry ONE merge of the base branch; see
    ``_base_merge_parent``. Without all three, every merge is refused."""
    _check_work(work)
    check_branch(branch, existing=existing)
    if not isinstance(base, str) or not _OID_RE.fullmatch(base.encode("ascii", "replace")):
        raise RepoWorkError(IMPORT_REFUSED, "the base is not an object id")
    if type(max_origin_bytes) is not int or not 0 < max_origin_bytes <= ABSOLUTE_ORIGIN_CEILING_BYTES:
        max_origin_bytes = MAX_ORIGIN_BYTES
    source = None
    if existing and repository and pr_base_branch and token:
        source = _BaseSource(repository, pr_base_branch, token, work.home, max_origin_bytes)
    _require_time()
    env = git_env(work.home, allow="file")
    origin = ["-C", str(work.origin)]
    copy = work.job / IMPORT_COPY_NAME
    # The private copy is created inside this try, so it is removed on every
    # exit path: a refusal or failure while copying, an interrupt, or success.
    try:
        _copy_export(work, max_bundle_bytes, copy)
        imported = _import_copy(origin, env, copy, branch, base, max_commits, max_blob_bytes, existing,
                                source)  # fmt: skip
    finally:
        removed = _removed(copy)
        if source is not None:
            _run([*origin, "update-ref", "-d", BASE_PARENT_REF], env=env)  # best effort; never pushed
    if not removed:
        raise RepoWorkError(IMPORT_FAILED, "the private copy of the bundle could not be removed; "
                            "nothing may be pushed")  # fmt: skip
    return imported


def _import_copy(origin: list[str], env: dict[str, str], bundle: Path, branch: str, base: str,
                 max_commits: int, max_blob_bytes: int, existing: bool = False,
                 source: _BaseSource | None = None) -> Imported:  # fmt: skip
    heads = _git([*origin, "bundle", "list-heads", str(bundle)], env=env,
                 category=IMPORT_REFUSED, reason="the bundle could not be read")  # fmt: skip
    lines = [line for line in heads.split(b"\n") if line]
    listed = lines[0].split(b" ", 1) if len(lines) == 1 else []
    if len(listed) != 2 or listed[1] != f"refs/heads/{branch}".encode("ascii") \
            or not _OID_RE.fullmatch(listed[0]):  # fmt: skip
        raise RepoWorkError(IMPORT_REFUSED, "the bundle carries refs other than the assigned branch")
    second = _base_merge_parent(origin, bundle, base, source) if source is not None else ""
    refused = True
    try:
        imported = _validate_and_record(origin, env, bundle, branch, base,
                                        listed[0].decode("ascii"), max_commits,
                                        max_blob_bytes, existing, second)  # fmt: skip
        refused = False
    finally:
        if refused:
            _drop_quarantine(origin, env)  # nothing was recorded; nothing may be pushed
    if _drop_quarantine(origin, env):
        return imported
    # Recorded but not clean: delete the branch record and read it back. The
    # error says "withdrawn" only when the branch was read back absent.
    if existing:
        # Restore only our own imported ref; preserve the original admitted WIP.
        restored = _run([*origin, "update-ref", f"refs/heads/{branch}", base, imported.head], env=env)
        readback = _run([*origin, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"], env=env)
        gone = (not isinstance(restored, str) and restored.returncode == 0
                and not isinstance(readback, str) and readback.returncode == 0
                and readback.stdout.strip() == base.encode("ascii"))
    else:
        _run([*origin, "update-ref", "-d", f"refs/heads/{branch}", imported.head], env=env)
        gone = _ref_present(origin, env, f"refs/heads/{branch}") is False
    if existing and gone:
        raise RepoWorkError(QUARANTINE_FAILED, "the quarantine ref could not be removed; the original admitted branch was restored and read back")
    raise RepoWorkError(QUARANTINE_FAILED, WITHDRAWAL_CONFIRMED if gone else WITHDRAWAL_UNRESOLVED)


def _bundle_prerequisites(bundle: Path) -> set[str]:
    """The commits the bundle names as prerequisites (``-<oid>`` header
    lines), parsed from its header as bytes. Anything but a well-formed v2 or
    v3 SHA-1 header is refused."""
    unreadable = RepoWorkError(IMPORT_REFUSED, "the bundle could not be read")
    with open(bundle, "rb") as f:
        header = f.read(MAX_BUNDLE_HEADER_BYTES)
    end = header.find(b"\n\n")
    if end < 0:
        raise unreadable
    lines = header[:end].split(b"\n")
    version = {b"# v2 git bundle": 2, b"# v3 git bundle": 3}.get(lines[0])
    if version is None:
        raise unreadable
    rest = lines[1:]
    while version == 3 and rest and rest[0].startswith(b"@"):
        if rest[0] != b"@object-format=sha1":
            raise unreadable
        rest = rest[1:]
    prereqs = set()
    for line in rest:
        if line.startswith(b"-"):
            oid = line[1:41]
            if not _OID_RE.fullmatch(oid) or line[41:42] not in (b"", b" "):
                raise unreadable
            prereqs.add(oid.decode("ascii"))
        elif not _OID_RE.fullmatch(line[:40]) or line[40:41] != b" ":
            raise unreadable
    return prereqs


def _base_merge_parent(origin: list[str], bundle: Path, base: str, source: _BaseSource) -> str:
    """The second parent a correction's one allowed merge may have, or ``""``.

    The bundle may need at most one commit besides *base*. When it needs one,
    root itself asks GitHub whether that commit is reachable from the PR's base
    branch (the compare API: the base branch is ahead of or identical to it,
    and it is their merge base), and only then fetches that one commit, depth
    1, into ``origin.git`` so the bundle's history stops there. The clone cap
    is checked again after the fetch. ``_validate_and_record`` then requires
    the branch to merge exactly this commit, once, as a second parent."""
    extra = _bundle_prerequisites(bundle) - {base}
    if not extra:
        return ""
    refused = RepoWorkError(IMPORT_REFUSED, "the branch merges history that is not confirmed on "
                            "the pull request's base branch")  # fmt: skip
    if len(extra) != 1:
        raise refused
    second = extra.pop()
    check_repository(source.repository)
    branch = source.base_branch
    if not isinstance(branch, str) or not BASE_BRANCH_RE.fullmatch(branch) or ".." in branch:
        raise refused
    _require_time()
    status, payload = _api("GET", f"/repos/{source.repository}/compare/{second}..."
                           f"{urllib.parse.quote(branch, safe='')}?per_page=1", source.token)  # fmt: skip
    if not isinstance(payload, dict):
        raise refused
    merge_base = payload.get("merge_base_commit")
    if (status != 200 or payload.get("status") not in ("ahead", "identical")
            or payload.get("behind_by") != 0 or not isinstance(merge_base, dict)
            or merge_base.get("sha") != second):
        raise refused
    _git([*origin, "fetch", "-q", "--depth=1", "--no-tags", "--no-write-fetch-head",
          GITHUB_REMOTE.format(repository=source.repository), f"+{second}:{BASE_PARENT_REF}"],
         env=git_env(source.home, allow=GITHUB_REMOTE_TRANSPORT, config=auth_config(source.token)),
         category=IMPORT_FAILED, reason="fetching the merged base-branch commit")  # fmt: skip
    if _size(Path(origin[1])) > source.max_origin_bytes:
        raise RepoWorkError(IMPORT_REFUSED, "the clone is larger than the accepted size")
    plain = git_env(source.home, allow="file")
    fetched = _git([*origin, "rev-parse", "--verify", f"{BASE_PARENT_REF}^{{commit}}"], env=plain,
                   category=IMPORT_FAILED, reason="reading the merged base-branch commit")  # fmt: skip
    if _oid(fetched, IMPORT_FAILED, "reading the merged base-branch commit") != second:
        raise refused
    return second


def _validate_and_record(origin: list[str], env: dict[str, str], bundle: Path, branch: str,
                         base: str, listed_head: str, max_commits: int,
                         max_blob_bytes: int, existing: bool = False,
                         second: str = "") -> Imported:  # fmt: skip
    _git([*origin, "fetch", "-q", "--no-tags", "--no-write-fetch-head", str(bundle),
          f"+refs/heads/{branch}:{QUARANTINE_REF}"], env=env, category=IMPORT_REFUSED,
         reason="the bundle could not be imported")  # fmt: skip
    head = _oid(_git([*origin, "rev-parse", "--verify", f"{QUARANTINE_REF}^{{commit}}"], env=env,
                     category=IMPORT_FAILED, reason="reading the imported head"),
                IMPORT_FAILED, "reading the imported head")  # fmt: skip
    if head != listed_head:
        raise RepoWorkError(IMPORT_REFUSED, "the imported head is not the bundle's head")
    descends = _run([*origin, "merge-base", "--is-ancestor", base, head], env=env)
    if descends == NO_TIME:
        raise RepoWorkError(NO_TIME, NO_TIME_REASON)
    if isinstance(descends, str) or descends.returncode != 0:
        raise RepoWorkError(IMPORT_REFUSED, "the branch does not descend from the base")
    # The allowed merge's second parent bounds the commit and object walks: the
    # base branch's history is neither counted nor sized as the agent's. What
    # the agent's commits point a path at is still sized in _check_changes,
    # even when the object came from the base branch.
    bound = [f"^{second}"] if second else []
    commits = _git([*origin, "rev-list", f"{base}..{head}", *bound], env=env, category=IMPORT_FAILED,
                   reason="listing the commits").split()  # fmt: skip
    if not all(_OID_RE.fullmatch(c) for c in commits):
        raise RepoWorkError(IMPORT_FAILED, "listing the commits")
    if not 1 <= len(commits) <= max_commits:
        raise RepoWorkError(IMPORT_REFUSED, "the branch adds more commits than accepted")
    merges = _git([*origin, "rev-list", "--min-parents=2", f"{base}..{head}", *bound], env=env,
                  category=IMPORT_FAILED, reason="looking for merges").split()  # fmt: skip
    merge = None
    if second:
        merge = _the_base_merge(origin, env, base, merges, second)
    elif merges:
        raise RepoWorkError(IMPORT_REFUSED, "the branch contains a merge commit")
    _check_changes(origin, env, [c.decode("ascii") for c in commits], merge, max_blob_bytes)
    _check_objects(origin, env, base, head, max_blob_bytes, second)
    _git([*origin, "update-ref", f"refs/heads/{branch}", head, base if existing else _ZERO], env=env,
         category=IMPORT_FAILED, reason="recording the branch")  # fmt: skip
    return Imported(head=head, commits=len(commits))


def _the_base_merge(origin: list[str], env: dict[str, str], base: str, merges: list[bytes],
                    second: str) -> tuple[str, list[str]]:
    """The one allowed merge: exactly one merge in the range, with exactly two
    parents, the first descending from *base* and the second *second*."""
    refused = RepoWorkError(IMPORT_REFUSED, "the branch contains a merge commit other than one "
                            "merge of the base branch")  # fmt: skip
    if len(merges) != 1 or not _OID_RE.fullmatch(merges[0]):
        raise refused
    merge = merges[0].decode("ascii")
    parents = _parents(origin, env, merge, IMPORT_FAILED)
    if len(parents) != 2 or parents[1] != second:
        raise refused
    on_line = _run([*origin, "merge-base", "--is-ancestor", base, parents[0]], env=env)
    if on_line == NO_TIME:
        raise RepoWorkError(NO_TIME, NO_TIME_REASON)
    if isinstance(on_line, str) or on_line.returncode != 0:
        raise refused
    return merge, parents


def _check_changes(origin: list[str], env: dict[str, str], commits: list[str],
                   merge: tuple[str, list[str]] | None = None,
                   max_blob_bytes: int = MAX_BLOB_BYTES) -> None:  # fmt: skip
    """Every path an agent commit adds or changes, and its mode, as raw bytes
    from ``diff-tree -z``. The allowed merge is checked against EACH parent:
    against the base-branch parent, that is everything its result holds that
    the base branch does not (the branch's work, conflict resolutions and any
    edit made inside the merge); against the first, what it brings in.

    The content of every such entry is also held to the file-size cap, new
    object or not: an object already reachable from the base or the merged
    commit is excluded from ``_check_objects``, so without this a path could
    be pointed at an oversized blob the base branch holds. The merge's
    content is sized against its base-branch parent only; what it brings in
    from the base branch unchanged is the base branch's, not the agent's."""
    sized: dict[bytes, None] = {}
    for commit in commits:
        against = [[commit]] if merge is None or commit != merge[0] else \
            [[parent, commit] for parent in reversed(merge[1])]  # fmt: skip
        for pair in against:
            content = _check_diff(origin, env, commit, pair)
            if merge is None or commit != merge[0] or pair[0] == merge[1][1]:
                sized.update(dict.fromkeys(content))
    _check_sizes(origin, env, list(sized), max_blob_bytes, "sizing the changed files")


def _check_diff(origin: list[str], env: dict[str, str], commit: str, pair: list[str]) -> list[bytes]:
    """One diff's changed paths, checked as ``_check_changes`` describes; the
    object ids of the content they now hold."""
    raw = _git([*origin, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id",
                *(["--root"] if len(pair) == 1 else []), *pair], env=env, category=IMPORT_FAILED,
               reason="reading a commit's changes")  # fmt: skip
    fields = raw.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 2:
        raise RepoWorkError(IMPORT_FAILED, "a commit's changes could not be read")
    links: set[bytes] | None = None
    content: list[bytes] = []
    for i in range(0, len(fields), 2):
        meta, path = fields[i].split(b" "), fields[i + 1]
        if len(meta) != 5 or not meta[0].startswith(b":"):
            raise RepoWorkError(IMPORT_FAILED, "a commit's changes could not be read")
        new_mode, new_oid, status = meta[1], meta[3], meta[4]
        if status.startswith(b"D"):
            continue
        why = _bad_path(path)
        if why:
            raise RepoWorkError(IMPORT_REFUSED, why)
        if new_mode == _GITLINK_MODE:
            raise RepoWorkError(IMPORT_REFUSED, "a submodule entry is added")
        if not _OID_RE.fullmatch(new_oid) or new_oid == _ZERO.encode("ascii"):
            raise RepoWorkError(IMPORT_FAILED, "a commit's changes could not be read")
        content.append(new_oid)
        if new_mode == _SYMLINK_MODE:
            target = _git([*origin, "cat-file", "blob", new_oid.decode("ascii")], env=env,
                          category=IMPORT_FAILED, reason="reading a link")  # fmt: skip
            resolved = _link_target_path(path, target)
            if resolved is not None and links is None:
                links = _links_in(origin, env, commit)
            if resolved is None or _passes_through_a_link(links, resolved):
                raise RepoWorkError(IMPORT_REFUSED, "a link points outside the repository")
    return content


def _check_objects(origin: list[str], env: dict[str, str], base: str, head: str,
                   max_blob_bytes: int, second: str = "") -> None:  # fmt: skip
    bound = [f"^{second}"] if second else []
    listed = _git([*origin, "rev-list", "--objects", "--no-object-names", head, f"^{base}", *bound],
                  env=env, category=IMPORT_FAILED, reason="listing the new objects")  # fmt: skip
    oids = listed.split()
    if not oids:
        return
    if not all(_OID_RE.fullmatch(o) for o in oids):
        raise RepoWorkError(IMPORT_FAILED, "listing the new objects")
    _check_sizes(origin, env, oids, max_blob_bytes, "sizing the new objects")


def _check_sizes(origin: list[str], env: dict[str, str], oids: list[bytes], max_blob_bytes: int,
                 reason: str) -> None:  # fmt: skip
    """Refuse when any blob among *oids* is larger than *max_blob_bytes*. An
    object that cannot be read or sized fails the import."""
    if not oids:
        return
    sizes = _git([*origin, "cat-file", "--batch-check=%(objecttype) %(objectsize)"], env=env,
                 stdin=b"\n".join(oids) + b"\n", category=IMPORT_FAILED, reason=reason)  # fmt: skip
    rows = sizes.split(b"\n")
    if rows and rows[-1] == b"":
        rows.pop()
    if len(rows) != len(oids):
        raise RepoWorkError(IMPORT_FAILED, reason)
    for row in rows:
        kind, _, size = row.partition(b" ")
        if not size.isdigit():
            raise RepoWorkError(IMPORT_FAILED, reason)
        if kind == b"blob" and int(size) > max_blob_bytes:
            raise RepoWorkError(IMPORT_REFUSED, "a file is larger than accepted")


# ── Push: one explicit refspec, from origin.git only ─────────────────────────


def check_repository(repository: str) -> str:
    if not isinstance(repository, str) or not _REPOSITORY_RE.fullmatch(repository) \
            or repository.split("/", 1)[1] in (".", ".."):  # fmt: skip
        raise RepoWorkError(PUSH_REFUSED, "the repository is not one owner/name")
    return repository


def check_push_branch(branch: str, default_branch: str, *, existing: bool = False) -> str:
    """The branch a delivery may push: the builder pattern, never the
    repository's default branch, never a release-looking name."""
    check_branch(branch, existing=existing)
    leaf = branch.split("/", 1)[-1]
    if branch == default_branch or _PROTECTED_BRANCH_RE.fullmatch(branch) \
            or _PROTECTED_BRANCH_RE.fullmatch(leaf):  # fmt: skip
        raise RepoWorkError(PUSH_REFUSED, "the branch is a default or release branch")
    return branch


@_boundary(PUSH_FAILED)
def push_branch(work: Work, *, repository: str, branch: str, default_branch: str,
                head: str, token: str, expected_head: str = "") -> None:  # fmt: skip
    """Push exactly ``refs/heads/<branch>`` from ``origin.git`` to GitHub: no
    unconditional force: new deliveries use an ordinary push; corrections
    require both ancestry and an exact-old-ref lease. No tags, no other
    ref. Refused while the quarantine ref exists or when the branch does not
    point at *head*. One retry when git reports a connection-level failure."""
    _check_work(work)
    check_repository(repository)
    check_push_branch(branch, default_branch, existing=bool(expected_head))
    if not isinstance(head, str) or not _OID_RE.fullmatch(head.encode("ascii", "replace")):
        raise RepoWorkError(PUSH_REFUSED, "the head is not an object id")
    _require_time()
    plain = git_env(work.home, allow="file")
    origin = ["-C", str(work.origin)]
    if _ref_present(origin, plain, QUARANTINE_REF) is not False:
        raise RepoWorkError(PUSH_REFUSED, "the quarantine ref is not confirmed gone")
    recorded = _git([*origin, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"],
                    env=plain, category=PUSH_REFUSED, reason="the branch is not recorded")  # fmt: skip
    if _oid(recorded, PUSH_REFUSED, "the branch is not recorded") != head:
        raise RepoWorkError(PUSH_REFUSED, "the recorded branch is not the imported head")
    if expected_head:
        if not _OID_RE.fullmatch(expected_head.encode("ascii", "replace")):
            raise RepoWorkError(PUSH_REFUSED, "the admitted head is not an object id")
        if expected_head == head:
            raise RepoWorkError(PUSH_REFUSED, "the correction adds no commits")
        ancestry = _run([*origin, "merge-base", "--is-ancestor", expected_head, head], env=plain)
        if ancestry == NO_TIME:
            raise RepoWorkError(NO_TIME, NO_TIME_REASON)
        if isinstance(ancestry, str) or ancestry.returncode != 0:
            raise RepoWorkError(PUSH_REFUSED, "the correction is not a fast-forward of the admitted head")
    env = git_env(work.home, allow=GITHUB_REMOTE_TRANSPORT,
                  config=[("push.followTags", "false"), ("push.recurseSubmodules", "no"),
                          *auth_config(token)])  # fmt: skip
    url = GITHUB_REMOTE.format(repository=repository)
    args = [*origin, "push", "--no-verify", "--quiet", url,
            f"refs/heads/{branch}:refs/heads/{branch}"]  # fmt: skip
    if expected_head:
        # The ancestry check above forbids rewinds. An explicit lease makes the
        # fast-forward conditional on the EXACT admitted remote ref, including
        # a competing update after the final PR read; no tracking-ref inference.
        args.insert(-2, f"--force-with-lease=refs/heads/{branch}:{expected_head}")
    for attempt in range(1 if expected_head else 2):
        done = _run(args, env=env)
        if done == NO_TIME:
            raise RepoWorkError(NO_TIME, NO_TIME_REASON)
        if not isinstance(done, str) and done.returncode == 0:
            return
        if attempt or isinstance(done, str) or done.returncode != 128:
            break
    raise RepoWorkError(PUSH_FAILED, "the push was not accepted", _status_class(done))


# ── The pull request: found by its head branch, else opened ──────────────────


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str
    action: str  # "opened" or "updated"


def _api(method: str, path: str, token: str, body: dict | None = None) -> tuple[int, object]:
    """One GitHub API call: ``(status, parsed JSON or None)``. Never raises
    for an HTTP or network failure, and never returns a response body as text."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"{GITHUB_API}{path}", data=data, method=method,
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}",
                 "User-Agent": "ateles-fly-runner/1.0", "X-GitHub-Api-Version": "2022-11-28",
                 **({"Content-Type": "application/json"} if data else {})},
    )  # fmt: skip
    limit = _call_timeout(API_TIMEOUT_SECONDS)
    if limit is None:
        raise RepoWorkError(NO_TIME, NO_TIME_REASON)
    status, payload = 0, None
    try:
        with urllib.request.urlopen(request, timeout=limit) as resp:
            status, raw = resp.status, resp.read(1024 * 1024)
        payload = json.loads(raw or b"null")
    except urllib.error.HTTPError as exc:
        status = exc.code
    except (urllib.error.URLError, OSError, ValueError):
        status = 0
    return status, payload


def _status_word(status: int) -> str:
    return f"http_{status}" if status else "unreachable"


def _pr_from(payload: object, repository: str, branch: str, default_branch: str) -> PullRequest | None:
    if not isinstance(payload, dict):
        return None
    number, url = payload.get("number"), payload.get("html_url")
    head, base = payload.get("head"), payload.get("base")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        return None
    if not isinstance(url, str) or url != f"https://github.com/{repository}/pull/{number}":
        return None
    if not isinstance(head, dict) or head.get("ref") != branch:
        return None
    repo = head.get("repo")
    if not isinstance(repo, dict) or str(repo.get("full_name", "")).lower() != repository.lower():
        return None
    if not isinstance(base, dict) or base.get("ref") != default_branch:
        return None
    return PullRequest(number=number, url=url, action="")



@_boundary(PR_FAILED)
def require_existing_pr(*, repository: str, number: int, branch: str,
                        base_branch: str, head: str, token: str,
                        wait_for_head: bool = False) -> PullRequest:
    """Read one exact, open, same-repository PR; never create or edit its text.

    With *wait_for_head* (only after this run's own push), a PR that matches
    in every way but its head is re-read for up to ``HEAD_CATCH_UP_SECONDS``
    while GitHub catches up; every other mismatch refuses at once."""
    check_repository(repository)
    check_push_branch(branch, base_branch, existing=True)
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise RepoWorkError(PR_FAILED, "the existing PR number is invalid")
    if not isinstance(head, str) or not _OID_RE.fullmatch(head.encode("ascii", "replace")):
        raise RepoWorkError(PR_FAILED, "the existing PR head is invalid")
    _require_time()
    status, repo = _api("GET", f"/repos/{repository}", token)
    if (status != 200 or not isinstance(repo, dict)
            or str(repo.get("full_name", "")).lower() != repository.lower()
            or not isinstance(repo.get("default_branch"), str) or not repo["default_branch"]
            or branch == repo["default_branch"]):
        raise RepoWorkError(PR_FAILED, "the existing PR source is not confirmed distinct from the default branch")
    mismatch = RepoWorkError(PR_FAILED, "the existing PR no longer matches the admitted open target")
    started = _clock()
    retries = int(HEAD_CATCH_UP_SECONDS // HEAD_CATCH_UP_INTERVAL_SECONDS)
    while True:
        _require_time()
        status, payload = _api("GET", f"/repos/{repository}/pulls/{number}", token)
        pr = _pr_from(payload, repository, branch, base_branch) if status == 200 else None
        if (pr is None or pr.number != number or payload.get("state") != "open"
                or payload.get("merged") is not False
                or not isinstance(payload["base"].get("repo"), dict)
                or str(payload["base"]["repo"].get("full_name", "")).lower() != repository.lower()):
            raise mismatch
        if payload["head"].get("sha") == head:
            return PullRequest(pr.number, pr.url, "updated")
        # Only the head differs. Before our push that is a refusal; after it,
        # GitHub may not have caught up yet, so wait a bounded time. A head
        # that never arrives may be someone else's push: refuse as before.
        if not wait_for_head or retries <= 0:
            raise mismatch
        elapsed = _clock() - started
        if elapsed + HEAD_CATCH_UP_INTERVAL_SECONDS > HEAD_CATCH_UP_SECONDS:
            raise mismatch
        if _DEADLINE and (_DEADLINE[-1] - _clock() - HEAD_CATCH_UP_INTERVAL_SECONDS
                          < MIN_CALL_SECONDS):
            raise mismatch
        retries -= 1
        _sleep(HEAD_CATCH_UP_INTERVAL_SECONDS)

@_boundary(PR_FAILED)
def open_or_update_pr(*, repository: str, branch: str, default_branch: str, token: str,
                      title: str, body: str, draft: bool = False) -> PullRequest:  # fmt: skip
    """The open pull request whose head is *branch* (updated with the agent's
    text when it gave one), or a new one against the default branch."""
    check_repository(repository)
    check_push_branch(branch, default_branch)
    owner = repository.split("/", 1)[0]
    _require_time()
    head = urllib.parse.quote(f"{owner}:{branch}", safe="")
    status, found = _api("GET", f"/repos/{repository}/pulls?head={head}&state=open", token)
    if status != 200 or not isinstance(found, list):
        raise RepoWorkError(PR_FAILED, "the open pull requests could not be read",
                            _status_word(status))  # fmt: skip
    if len(found) > 1:
        raise RepoWorkError(PR_FAILED, "more than one open pull request has this head")
    if found:
        existing = _pr_from(found[0], repository, branch, default_branch)
        if existing is None:
            raise RepoWorkError(PR_FAILED, "the open pull request is not this branch's")
        if title:
            status, _ = _api("PATCH", f"/repos/{repository}/pulls/{existing.number}", token,
                             {"title": title, "body": body})  # fmt: skip
            if status != 200:
                raise RepoWorkError(PR_FAILED, "the pull request could not be updated",
                                    _status_word(status))  # fmt: skip
        return PullRequest(number=existing.number, url=existing.url, action="updated")
    payload = {"title": title or f"Changes on {branch}", "head": branch,
               "base": default_branch, "body": body}
    if draft:
        payload["draft"] = True
    status, made = _api("POST", f"/repos/{repository}/pulls", token, payload)
    created = _pr_from(made, repository, branch, default_branch) if status == 201 else None
    if created is None:
        raise RepoWorkError(PR_FAILED, "the pull request could not be opened", _status_word(status))
    if draft:
        # A successful create response does not prove that GitHub kept the
        # requested review state. Read the created PR by its number.
        read_status, read_payload = _api("GET", f"/repos/{repository}/pulls/{created.number}", token)
        read_pr = (_pr_from(read_payload, repository, branch, default_branch)
                   if read_status == 200 else None)
        if (read_pr is None or read_pr.number != created.number
                or not isinstance(read_payload, dict)
                or not isinstance(read_payload.get("draft"), bool)
                or read_payload["draft"] is not True):
            # The pull request this call just created may be ready for review, or
            # its state is unknown. Close it so a ready one cannot stay open, and
            # say whether that worked.
            closed, closed_payload = _api(
                "PATCH", f"/repos/{repository}/pulls/{created.number}", token,
                {"state": "closed"})  # fmt: skip
            # A 200 alone is not proof: the answer must itself say the PR is closed.
            shut = (closed == 200 and isinstance(closed_payload, dict)
                    and closed_payload.get("state") == "closed")
            outcome = "and was closed" if shut else "and could not be closed; close it by hand"
            if read_pr is None or not isinstance(read_payload, dict) \
                    or not isinstance(read_payload.get("draft"), bool):
                raise RepoWorkError(
                    PR_FAILED, f"the created pull request draft state could not be read back, {outcome}")
            raise RepoWorkError(
                PR_FAILED, f"the created pull request is ready for review despite the draft request, {outcome}")
    return PullRequest(number=created.number, url=created.url, action="opened")


def _read_export_text(work: Work, name: str) -> str:
    """The agent's text file *name* in ``<export>``, read without following a
    link, only as a regular file and size-capped. Missing, oversized, not
    UTF-8, or unreadable text gives ``""``."""
    _check_work(work)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        dfd = os.open(work.export, os.O_RDONLY | os.O_DIRECTORY | nofollow)
        try:
            fd = os.open(name, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0),
                         dir_fd=dfd)  # fmt: skip
        finally:
            os.close(dfd)
    except OSError:
        fd = -1
    if fd < 0:
        return ""
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return ""
        raw = os.read(fd, MAX_PR_TEXT_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_PR_TEXT_BYTES:
        return ""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return ""


@_boundary(PR_FAILED)
def read_pr_text(work: Work) -> tuple[str, str]:
    """The agent's pull request text from ``<export>/pull_request.md``: the
    first line (``# `` stripped) is the title, the rest the body. Read without
    following a link and size-capped. Missing, oversized, not UTF-8, or
    unreadable text gives ``("", "")``: the delivery goes ahead with a
    default title."""
    text = _read_export_text(work, PR_TEXT_NAME)
    if not text:
        return "", ""
    first, _, rest = text.strip().partition("\n")
    title = first.lstrip("#").strip()[:MAX_PR_TITLE_CHARS]
    return title, rest.strip()


@_boundary(PR_FAILED)
def read_pr_body(work: Work) -> str:
    """Whatever a builder wrote to ``<export>/pull_request_body.md``, read
    the same way as ``read_pr_text``. The runner never applies it to a pull
    request; it is read only so a correction can report it was ignored."""
    return _read_export_text(work, PR_BODY_NAME).strip()


@_boundary(PR_FAILED)
def read_change_summary(work: Work) -> str:
    """The builder's whole change summary, ``<export>/pull_request.md``, read
    the same way as ``read_pr_text``. Missing, empty, oversized, not UTF-8, or
    unreadable gives ``""``."""
    return _read_export_text(work, PR_TEXT_NAME).strip()


@_boundary(PR_FAILED)
def post_pr_comment(*, repository: str, number: int, token: str, body: str) -> bool:
    """Add *body* as one comment on PR *number*; the description and title are
    never touched. The comment is then read back by the id GitHub returned:
    ``True`` only when its body equals *body*. A refused POST raises. Neither
    text is ever printed or raised."""
    check_repository(repository)
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise RepoWorkError(PR_FAILED, "the existing PR number is invalid")
    _require_time()
    status, made = _api("POST", f"/repos/{repository}/issues/{number}/comments", token, {"body": body})
    if status != 201:
        raise RepoWorkError(PR_FAILED, "the pull request comment could not be posted",
                            _status_word(status))  # fmt: skip
    comment_id = made.get("id") if isinstance(made, dict) else None
    if isinstance(comment_id, bool) or not isinstance(comment_id, int) or comment_id <= 0:
        return False
    _require_time()
    status, payload = _api("GET", f"/repos/{repository}/issues/comments/{comment_id}", token)
    return status == 200 and isinstance(payload, dict) and payload.get("body") == body
