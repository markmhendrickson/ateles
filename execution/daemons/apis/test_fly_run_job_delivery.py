"""A Fly job that delivers a branch and a pull request (deploy/fly-runner/run_job.py).

The runner clones one repository into a root-owned work directory, runs the
CLI in the agent's checkout, imports the agent's commits, pushes exactly the
job's branch, and finds or opens the pull request. These tests drive the real
entrypoint with a stand-in CLI, a local bare repository in GitHub's place and
a stand-in GitHub API. The job's token is a placeholder; nothing leaves the
machine.
"""

from __future__ import annotations

import importlib.util
import errno
import json
import os
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fly_cleanup_test_support import assert_cleanup, cleanup_details, cleanup_error

_RUNNER_DIR = Path(__file__).resolve().parents[3] / "deploy" / "fly-runner"


def _load_run_job():
    spec = importlib.util.spec_from_file_location("fly_run_job_delivery", _RUNNER_DIR / "run_job.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["fly_run_job_delivery"] = module
    spec.loader.exec_module(module)
    return module


run_job = _load_run_job()
rd = run_job._repo_delivery()

TOKEN = "ghs_placeholder_delivery_token_0077"
HEADER = rd.auth_config(TOKEN)[0][1]
REPO = "owner/repo"
BRANCH = "cicada/fix-the-gate-20261015T120000-a1b2c3"
DELIVERY = {"branch": BRANCH, "base_branch": "main", "author_name": "cicada",
            "author_email": "cicada@agents.example.invalid"}
ROLE_TOKEN = "lanius-own-neotoma-token-0099"


def _genv(home):
    return {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "LC_ALL": "C",
            # No detached auto-maintenance still writing when the job cleans up.
            "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "maintenance.auto",
            "GIT_CONFIG_VALUE_0": "false", "GIT_CONFIG_KEY_1": "gc.auto", "GIT_CONFIG_VALUE_1": "0"}


def git(cwd, *args, home):
    done = subprocess.run(["git", *args], cwd=cwd, env=_genv(home), capture_output=True)
    assert done.returncode == 0, done.stderr.decode()
    return done.stdout.decode().strip()


def _deadline_in(seconds: float) -> str:
    return datetime.fromtimestamp(time.time() + seconds, tz=timezone.utc).isoformat()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """GitHub's place taken by a local bare repository and a stand-in API."""
    home = tmp_path / "home"
    home.mkdir()
    src = tmp_path / "src"
    git(tmp_path, "init", "-q", "-b", "main", str(src), home=home)
    (src / "README").write_text("base\n")
    git(src, "add", ".", home=home)
    git(src, "commit", "-qm", "base", home=home)
    remote = tmp_path / "remote.git"
    git(tmp_path, "clone", "-q", "--bare", str(src), str(remote), home=home)
    work_root = tmp_path / "work"
    monkeypatch.setattr(run_job, "WORK_ROOT", work_root)
    monkeypatch.setattr(rd, "GITHUB_REMOTE", f"file://{remote}")
    monkeypatch.setattr(rd, "GITHUB_REMOTE_TRANSPORT", "file")
    monkeypatch.setattr(run_job, "probe_paths_default",
                        lambda: (str(tmp_path / "operator.env"),))
    monkeypatch.setenv(run_job.DEADLINE_ENV, _deadline_in(900))
    api = {"calls": [], "open": [], "fail": {}, "disk": []}
    cleanup_errors = []
    real_clear, real_remove = rd._clear, rd.remove_work

    def capture_clear(root):
        try:
            return real_clear(root)
        except (OSError, ValueError, TypeError, UnicodeError) as exc:
            cleanup_errors.append(cleanup_error(exc, boundary_error=rd.RepoWorkError))
            raise

    def capture_remove(root):
        try:
            return real_remove(root)
        except rd.RepoWorkError as exc:
            if not cleanup_errors:
                cleanup_errors.append(cleanup_error(exc, boundary_error=rd.RepoWorkError))
            raise

    monkeypatch.setattr(rd, "_clear", capture_clear)
    monkeypatch.setattr(rd, "remove_work", capture_remove)

    def fake_api(method, path, token, body=None):
        api["calls"].append((method, path, token, body))
        # What is on disk while the delivery runs: no token, no header.
        for dirpath, _, files in os.walk(work_root):
            for name in files:
                data = Path(dirpath, name).read_bytes()
                api["disk"].append(TOKEN.encode() in data or HEADER.encode() in data)
        if method in api["fail"]:
            return api["fail"][method], None
        if method == "GET":
            return 200, api["open"]
        number = 7 if method == "POST" else int(path.rsplit("/", 1)[1])
        return (201 if method == "POST" else 200), _pr(number)

    monkeypatch.setattr(rd, "_api", fake_api)
    return {"home": home, "remote": remote, "work_root": work_root, "api": api, "tmp": tmp_path, "cleanup_errors": cleanup_errors}


def _pr(number):
    return {"number": number, "html_url": f"https://github.com/{REPO}/pull/{number}",
            "head": {"ref": BRANCH, "repo": {"full_name": REPO}}, "base": {"ref": "main"}}


def _job(tmp_path, *, delivery=DELIVERY, secrets=None, argv=None, stdin=None, timeout=600,
         origin_cap_bytes=None):
    job_dir = tmp_path / "job"
    (job_dir / "secrets").mkdir(parents=True)
    secrets = {"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN, run_job.DELIVERY_TOKEN_NAME: TOKEN} \
        if secrets is None else secrets
    spec = {"run_id": "fly-deliver-1", "role": "lanius", "provider": "codex",
            "repository": REPO, "timeout_seconds": timeout,
            "launch_contract": run_job.MIN_LAUNCH_CONTRACT, "credential_names": sorted(secrets),
            "child_credential_names": [], "neotoma_token_name": "LANIUS_NEOTOMA_TOKEN",
            "neotoma_jwk_name": "", "neotoma_base_url": "https://neotoma.example.test",
            "probe_env_names": [], "probe_paths": [], "child_user": ""}
    if delivery is not None:
        spec["delivery"] = delivery
    if origin_cap_bytes is not None:
        spec["origin_cap_bytes"] = origin_cap_bytes
    (job_dir / "job.json").write_text(json.dumps(spec))
    if argv is None:
        argv = ["codex", "exec", "--cd", run_job.WORKSPACE_PLACEHOLDER, "-"] if delivery \
            else ["codex", "exec", "-"]
    (job_dir / "argv.json").write_text(json.dumps(argv))
    (job_dir / "stdin").write_bytes(stdin if stdin is not None else
                                    b"Do the task. Write the PR text to @@ATELES_JOB_PR_FILE@@.")
    for name, value in secrets.items():
        (job_dir / "secrets" / name).write_text(value)
    return job_dir


def _agent(world, *, commits=1, rc=0, pr_text="# Fix the gate\n\nWhat changed.\n", files=None,
           out=b"done\n", seen=None):
    """A stand-in CLI: commits in its working directory and writes the PR text
    where the prompt said."""
    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        if seen is not None:
            seen.update(argv=argv, env=env, stdin=stdin, timeout=timeout, cwd=cwd)
        for i in range(commits):
            for name, content in (files or {f"change-{i}.txt": "work\n"}).items():
                Path(cwd, name).write_text(content)
            git(cwd, "add", "-A", home=world["home"])
            git(cwd, "commit", "-qm", f"agent {i}", home=world["home"])
        marker = stdin.split(b"to ", 1)[1].rstrip(b".")
        assert os.path.isabs(marker), "the prompt must carry the absolute text path"
        if pr_text is not None:
            Path(marker.decode()).write_text(pr_text)
        return rc, out, b"", False
    return runner


def _run(job_dir, runner):
    stored = {}
    rc = run_job.main(job_dir, writer=lambda b, a, r: stored.setdefault("record", r) is not None,
                      runner=runner, hard_exit=lambda code: None)
    return rc, stored.get("record")


def _remote_ref(world, ref=f"refs/heads/{BRANCH}"):
    done = subprocess.run(["git", "-C", str(world["remote"]), "rev-parse", "--verify", "-q", ref],
                          env=_genv(world["home"]), capture_output=True)
    return done.stdout.decode().strip() or None


def _cleanup_details(world):
    return cleanup_details(world["work_root"], cleanup_errors=world["cleanup_errors"])


def _assert_cleanup(world, *, absent=False, present=False):
    assert_cleanup(world["work_root"], cleanup_errors=world["cleanup_errors"],
                   absent=absent, present=present)


def _no_secret_anywhere(record, world, *, disk=True):
    text = json.dumps(record)
    assert TOKEN not in text and HEADER not in text
    if disk:
        assert not any(world["api"]["disk"])  # never on disk while delivering
    _assert_cleanup(world)


@pytest.mark.parametrize("kind", ["file", "empty", "symlink", "broken_symlink", "git_root"])
def test_cursor_delivery_refuses_project_mcp_before_launch(world, monkeypatch, kind):
    source = world["tmp"] / "src"
    config = source / ".cursor" / "mcp.json"
    config.parent.mkdir()
    if kind in ("symlink", "broken_symlink"):
        if kind == "symlink":
            (source / "other.json").write_text("{}")
        config.symlink_to("../other.json" if kind == "symlink" else "missing.json")
    else:
        config.write_text("" if kind == "empty" else "{}")
    if kind == "git_root":
        (source / "nested").mkdir()
        (source / "nested" / "README").write_text("nested\n")
        original_make_checkout = rd.make_checkout

        def nested_checkout(work, **kwargs):
            original_make_checkout(work, **kwargs)
            object.__setattr__(work, "checkout", work.checkout / "nested")

        monkeypatch.setattr(rd, "make_checkout", nested_checkout)
    git(source, "add", "-A", home=world["home"])
    git(source, "commit", "-qm", "project config", home=world["home"])
    git(source, "push", "-q", str(world["remote"]), "main", home=world["home"])
    job_dir = _job(world["tmp"], argv=["cursor-agent", "--workspace",
                                       run_job.WORKSPACE_PLACEHOLDER])
    job_spec = json.loads((job_dir / "job.json").read_text())
    job_spec["provider"] = "cursor"
    (job_dir / "job.json").write_text(json.dumps(job_spec))
    calls = []

    def forbidden_runner(*args, **kwargs):
        calls.append((args, kwargs))
        return 0, b"", b"", False

    rc, record = _run(job_dir, forbidden_runner)
    assert rc == run_job.EXIT_DELIVERY_FAILED
    assert not calls
    assert record["refused"].startswith("Cursor project MCP configuration")
    assert record["delivery_status"] == "not_delivered"
    assert "mcp.json" in record["delivery_reason"]
    assert record["cli_exit_state"] == "unknown"
    assert world["api"]["calls"] == []
    _assert_cleanup(world)


def test_codex_delivery_does_not_apply_cursor_project_guard(world):
    source = world["tmp"] / "src"
    config = source / ".cursor" / "mcp.json"
    config.parent.mkdir()
    config.write_text("{}")
    git(source, "add", "-A", home=world["home"])
    git(source, "commit", "-qm", "project config", home=world["home"])
    git(source, "push", "-q", str(world["remote"]), "main", home=world["home"])
    seen = {}
    rc, record = _run(_job(world["tmp"]), _agent(world, seen=seen))
    assert rc == 0 and record["delivery_status"] == "opened"
    assert seen["cwd"].endswith("/checkout")
    _assert_cleanup(world)


def test_clean_cursor_delivery_launches(world):
    job_dir = _job(world["tmp"], argv=["cursor-agent", "--workspace",
                                       run_job.WORKSPACE_PLACEHOLDER])
    job_spec = json.loads((job_dir / "job.json").read_text())
    job_spec["provider"] = "cursor"
    (job_dir / "job.json").write_text(json.dumps(job_spec))
    seen = {}
    rc, record = _run(job_dir, _agent(world, seen=seen))
    assert rc == 0 and record["delivery_status"] == "opened"
    assert seen["cwd"].endswith("/checkout")
    _assert_cleanup(world)


@pytest.mark.parametrize("kind", ["clean", "workspace", "git_root", "empty",
                                  "symlink", "broken_symlink", "main_worktree"])
def test_fly_and_local_cursor_project_detection_agree(world, kind):
    daemon_dir = Path(__file__).resolve().parent
    if str(daemon_dir) not in sys.path:
        sys.path.insert(0, str(daemon_dir))
    import skill_runner

    main = world["tmp"] / "src"
    workspace = main
    if kind == "git_root":
        workspace = main / "nested"
        workspace.mkdir()
    elif kind == "main_worktree":
        workspace = world["tmp"] / "linked"
        git(main, "worktree", "add", "-q", "--detach", str(workspace), home=world["home"])
    if kind != "clean":
        target = main / ".cursor" / "mcp.json"
        if kind == "workspace":
            target = workspace / ".cursor" / "mcp.json"
        target.parent.mkdir(exist_ok=True)
        if kind in ("symlink", "broken_symlink"):
            if kind == "symlink":
                (main / "other.json").write_text("{}")
            target.symlink_to("../other.json" if kind == "symlink" else "missing.json")
        else:
            target.write_text("" if kind == "empty" else "{}")
    fly_files = run_job.cursor_project_mcp_files(str(workspace))
    assert fly_files == skill_runner.cursor_project_mcp_files(str(workspace))
    assert bool(fly_files) is (kind != "clean")


@pytest.mark.parametrize("linked", [False, True])
def test_fly_cursor_project_detection_uses_nearest_git_when_queries_fail(world, monkeypatch,
                                                                          linked):
    daemon_dir = Path(__file__).resolve().parent
    if str(daemon_dir) not in sys.path:
        sys.path.insert(0, str(daemon_dir))
    import skill_runner

    project = world["tmp"] / "src"
    if linked:
        project = world["tmp"] / "linked"
        git(world["tmp"] / "src", "worktree", "add", "-q", "--detach", str(project),
            home=world["home"])
    workspace = project / "nested"
    workspace.mkdir()
    config = project / ".cursor" / "mcp.json"
    config.parent.mkdir()
    config.write_text("{}")

    def failed_git(*args, **kwargs):
        raise OSError("git unavailable")

    monkeypatch.setattr(run_job.subprocess, "run", failed_git)
    assert run_job.cursor_project_mcp_files(str(workspace)) == [str(config)]
    assert skill_runner.cursor_project_mcp_files(str(workspace)) == [str(config)]


@pytest.mark.parametrize("failure", ["oserror", "timeout", "nonzero", "empty", "missing_dir"])
def test_fly_cursor_project_detection_refuses_unknown_main_worktree(world, monkeypatch,
                                                                     failure):
    daemon_dir = Path(__file__).resolve().parent
    if str(daemon_dir) not in sys.path:
        sys.path.insert(0, str(daemon_dir))
    import skill_runner

    main = world["tmp"] / "src"
    linked = world["tmp"] / "linked"
    git(main, "worktree", "add", "-q", "--detach", str(linked), home=world["home"])
    config = main / ".cursor" / "mcp.json"
    config.parent.mkdir()
    config.write_text("{}")
    real_run = subprocess.run

    def failed_common_dir(args, **kwargs):
        if args[-2:] == ["rev-parse", "--git-common-dir"]:
            if failure == "oserror":
                raise OSError("git unavailable")
            if failure == "timeout":
                raise subprocess.TimeoutExpired(args, 10)
            value = str(world["tmp"] / "missing.git") if failure == "missing_dir" else ""
            return subprocess.CompletedProcess(args, 1 if failure == "nonzero" else 0,
                                               stdout=value, stderr="")
        return real_run(args, **kwargs)

    monkeypatch.setattr(run_job.subprocess, "run", failed_common_dir)
    with pytest.raises(RuntimeError, match="main worktree"):
        run_job.cursor_project_mcp_files(str(linked))
    with pytest.raises(RuntimeError, match="main worktree"):
        skill_runner.cursor_project_mcp_files(str(linked))


def test_cursor_delivery_refuses_when_main_worktree_is_unknown(world, monkeypatch):
    job_dir = _job(world["tmp"], argv=["cursor-agent", "--workspace",
                                       run_job.WORKSPACE_PLACEHOLDER])
    job_spec = json.loads((job_dir / "job.json").read_text())
    job_spec["provider"] = "cursor"
    (job_dir / "job.json").write_text(json.dumps(job_spec))
    original_make_checkout = rd.make_checkout

    def linked_checkout(work, **kwargs):
        original_make_checkout(work, **kwargs)
        linked = work.checkout.parent / "linked"
        git(work.checkout, "worktree", "add", "-q", "--detach", str(linked),
            home=world["home"])
        object.__setattr__(work, "checkout", linked)

    monkeypatch.setattr(rd, "make_checkout", linked_checkout)
    real_run = subprocess.run

    def failed_common_dir(args, **kwargs):
        if args[-2:] == ["rev-parse", "--git-common-dir"]:
            raise OSError("git unavailable")
        return real_run(args, **kwargs)

    monkeypatch.setattr(run_job.subprocess, "run", failed_common_dir)
    calls = []

    def forbidden_runner(*args, **kwargs):
        calls.append((args, kwargs))
        return 0, b"", b"", False

    rc, record = _run(job_dir, forbidden_runner)
    assert rc == run_job.EXIT_DELIVERY_FAILED
    assert not calls
    assert record["delivery_status"] == "not_delivered"
    assert "main worktree" in record["delivery_reason"]
    _assert_cleanup(world)


# ── No delivery: unchanged ───────────────────────────────────────────────────


def test_a_job_without_a_delivery_is_unchanged(world):
    job_dir = _job(world["tmp"], delivery=None, secrets={"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN})
    seen = {}

    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        seen.update(cwd=cwd, argv=argv)
        return 0, b"ok\n", b"", False

    rc, record = _run(job_dir, runner)
    assert rc == 0 and not any(k.startswith(("delivery_", "pr_")) for k in record)
    _assert_cleanup(world, absent=True)
    assert world["api"]["calls"] == []
    assert seen["argv"] == ["codex", "exec", "-"]


def test_non_delivery_returns_complete_named_output(world):
    import base64
    import hashlib

    content = b"complete research result\n"

    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        (Path(env["HOME"]) / "output" / "report.md").write_bytes(content)
        return 0, b"[Report](output/report.md)\n", b"", False

    rc, record = _run(_job(world["tmp"], delivery=None,
                            secrets={"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN}), runner)
    assert rc == 0
    assert json.loads(record["probe_report"])["output_files"] == [{
        "name": "report.md", "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
        "content_base64": base64.b64encode(content).decode("ascii"),
    }]


def test_non_delivery_refuses_file_without_final_reply(world):
    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        (Path(env["HOME"]) / "output" / "report.md").write_text("complete report\n")
        return 0, b"", b"", False

    rc, record = _run(_job(world["tmp"], delivery=None,
                            secrets={"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN}), runner)
    assert rc == run_job.EXIT_JOB_INVALID
    assert record["refused"]
    assert json.loads(record["probe_report"])["output_files"] == []


@pytest.mark.parametrize("reply", [
    "Use /usr/bin/python3 to run the example.\n",
    "Read [Docs](/guide/setup) for setup instructions.\n",
    "Read [Docs](HTTPS://example.org/guide/setup) for setup instructions.\n",
    "Artifact: [Docs](HTTPS://example.org/guide/setup)\n",
])
def test_non_delivery_accepts_prose_and_web_links(world, reply):
    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        return 0, reply.encode(), b"", False

    rc, record = _run(_job(world["tmp"], delivery=None,
                            secrets={"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN}), runner)
    assert rc == 0
    assert record["refused"] == ""
    assert record["stdout"] == reply


def test_non_delivery_refuses_unreturned_explicit_artifact(world):
    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        return 0, b"Artifact: [Report](output/missing.md)\n", b"", False

    rc, record = _run(_job(world["tmp"], delivery=None,
                            secrets={"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN}), runner)
    assert rc == run_job.EXIT_JOB_INVALID
    assert "not returned" in record["refused"]
    assert json.loads(record["probe_report"])["output_files"] == []


@pytest.mark.parametrize("link", ["home", "file_uri", "encoded_absolute"])
def test_non_delivery_refuses_unreturned_local_link(world, link):
    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        missing = Path("/home/agent/missing.md")
        destination = {"home": str(missing),
                       "file_uri": missing.as_uri(),
                       "encoded_absolute": "%2F" + str(missing).lstrip("/")}[link]
        return 0, f"Artifact: [Report]({destination})\n".encode(), b"", False

    rc, record = _run(_job(world["tmp"], delivery=None,
                            secrets={"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN}), runner)
    assert rc == run_job.EXIT_JOB_INVALID
    assert "not returned" in record["refused"]
    assert json.loads(record["probe_report"])["output_files"] == []


@pytest.mark.parametrize("kind", ["oversized", "unreadable", "truncated", "local_path",
                                   "relative_path", "protected", "parent_link", "too_many"])
def test_non_delivery_refuses_missing_complete_output(world, kind):
    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        path = Path(env["HOME"]) / "output" / "report.md"
        if kind == "oversized":
            path.write_bytes(b"x" * (run_job.OUTPUT_TOTAL_CAP_BYTES + 1))
        elif kind == "unreadable":
            path.symlink_to(Path(env["HOME"]) / "tmp" / "missing.md")
        elif kind == "protected":
            path.write_bytes(ROLE_TOKEN.encode())
        elif kind == "parent_link":
            path.parent.rmdir()
            path.parent.symlink_to(Path(env["HOME"]) / "tmp")
        elif kind == "too_many":
            for index in range(run_job.OUTPUT_FILE_LIMIT + 1):
                (path.parent / f"item-{index}.txt").write_bytes(b"x")
        elif kind == "truncated":
            path.write_bytes(b"complete result\n")
        out = (b"x" * (run_job.STDOUT_CAP_BYTES + 1) if kind == "truncated" else
               b"Artifact: [Report](/tmp/report.md)\n" if kind == "local_path" else
               b"Artifact: [Report](report.md)\n" if kind == "relative_path" else b"summary\n")
        return 0, out, b"", False

    rc, record = _run(_job(world["tmp"], delivery=None,
                            secrets={"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN}), runner)
    assert rc != 0 and record["exit_code"] != 0
    assert "output_files" in json.loads(record["probe_report"])
    assert json.loads(record["probe_report"])["output_files"] == []
    assert record["refused"]


def test_non_delivery_output_parent_swap_cannot_read_outside_file(tmp_path, monkeypatch):
    import base64

    home = tmp_path / "home"
    output = home / "output"
    output.mkdir(parents=True)
    (output / "report.md").write_bytes(b"inside\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "report.md").write_bytes(b"outside\n")
    original_open = run_job.os.open
    swapped = False

    def swap_then_open(path, flags, *args, **kwargs):
        nonlocal swapped
        if path == "report.md" and kwargs.get("dir_fd") is not None and not swapped:
            swapped = True
            output.rename(home / "moved")
            output.symlink_to(outside)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(run_job.os, "open", swap_then_open)
    items, reason = run_job.collect_output_files(home, {})
    assert reason == "" and swapped
    assert base64.b64decode(items[0]["content_base64"]) == b"inside\n"


# ── Delivered ────────────────────────────────────────────────────────────────


def test_a_delivery_pushes_the_branch_and_opens_the_pull_request(world):
    seen = {}
    rc, record = _run(_job(world["tmp"]), _agent(world, commits=2, seen=seen))
    assert rc == 0
    assert record["delivery_status"] == "opened" and record["delivery_reason"] == ""
    assert record["delivery_branch"] == BRANCH and record["pr_number"] == 7
    assert record["pr_url"] == f"https://github.com/{REPO}/pull/7"
    assert _remote_ref(world) == record["delivery_commit"]
    assert _remote_ref(world, "refs/heads/main") == git(world["tmp"] / "src", "rev-parse", "HEAD",
                                                         home=world["home"])
    methods = [c[0] for c in world["api"]["calls"]]
    assert methods == ["GET", "POST"]
    post = world["api"]["calls"][1][3]
    assert post == {"title": "Fix the gate", "head": BRANCH, "base": "main", "body": "What changed."}
    # The CLI ran in its checkout, was told it, and never held the token.
    assert seen["cwd"].endswith("/checkout") and seen["argv"][3] == seen["cwd"]
    assert b"@@ATELES_JOB_PR_FILE@@" not in seen["stdin"]
    assert TOKEN not in json.dumps(seen["env"]) and HEADER not in json.dumps(seen["env"])
    _no_secret_anywhere(record, world)


def test_codex_grants_are_filled_with_the_checkout_git_dir_and_the_pr_text_dir(world):
    seen = {}
    argv = ["codex", "exec", "--sandbox", "workspace-write", "--cd", run_job.WORKSPACE_PLACEHOLDER,
            "--add-dir", run_job.GIT_DIR_PLACEHOLDER, "--add-dir", run_job.PR_DIR_PLACEHOLDER, "-"]
    rc, record = _run(_job(world["tmp"], argv=argv), _agent(world, seen=seen))
    assert rc == 0 and record["delivery_status"] == "opened"
    run_argv, checkout = seen["argv"], Path(seen["cwd"])
    grants = [run_argv[i + 1] for i, a in enumerate(run_argv) if a == "--add-dir"]
    pr_file = seen["stdin"].split(b"to ", 1)[1].rstrip(b".").decode()
    assert grants == [str(checkout / ".git"), str(Path(pr_file).parent)]
    assert run_argv[run_argv.index("--cd") + 1] == str(checkout)
    assert run_argv[-1] == "-" and not any(a.startswith("@@ATELES_JOB_") for a in run_argv)
    _no_secret_anywhere(record, world)


@pytest.mark.parametrize("name", ["GIT_DIR_PLACEHOLDER", "PR_DIR_PLACEHOLDER"])
def test_a_grant_placeholder_without_a_delivery_is_refused(world, name):
    job_dir = _job(world["tmp"], delivery=None, secrets={"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN},
                   argv=["codex", "exec", "--add-dir", getattr(run_job, name), "-"])
    rc, record = _run(job_dir, lambda *a, **k: pytest.fail("nothing may run"))
    assert rc == run_job.EXIT_JOB_INVALID


def test_an_open_pull_request_for_the_branch_is_updated_not_duplicated(world):
    world["api"]["open"] = [_pr(12)]
    rc, record = _run(_job(world["tmp"]), _agent(world))
    assert record["delivery_status"] == "updated" and record["pr_number"] == 12
    assert [c[0] for c in world["api"]["calls"]] == ["GET", "PATCH"]


RESERVES = run_job.DELIVERY_RESERVE_SECONDS + run_job.RECORD_RESERVE_SECONDS
APIS_GRACE = 120  # fly_runner.APIS_DEADLINE_GRACE_SECONDS


class _Clock:
    """The time module for one module under test, with a movable offset."""

    def __init__(self):
        import time as real

        self._real, self.offset = real, 0.0

    def time(self):
        return self._real.time() + self.offset

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.mark.parametrize("timeout", [60, 300, 600])
def test_with_ample_headroom_the_cli_gets_exactly_its_timeout(world, monkeypatch, timeout):
    # The deadline Apis sets for a delivering job: timeout + delivery reserve + grace.
    monkeypatch.setenv(run_job.DEADLINE_ENV,
                       _deadline_in(timeout + run_job.DELIVERY_RESERVE_SECONDS + APIS_GRACE))
    seen = {}
    rc, record = _run(_job(world["tmp"], timeout=timeout), _agent(world, seen=seen))
    assert seen["timeout"] == timeout
    assert record["delivery_status"] == "opened"
    assert _remote_ref(world) == record["delivery_commit"]


def test_a_tight_deadline_reduces_the_cli_budget_instead_of_refusing(world, monkeypatch):
    monkeypatch.setenv(run_job.DEADLINE_ENV, _deadline_in(600 + RESERVES - 100))
    seen = {}
    rc, record = _run(_job(world["tmp"], timeout=600), _agent(world, seen=seen))
    assert 495 <= seen["timeout"] <= 500
    assert record["delivery_status"] == "opened"


def test_a_deadline_too_short_for_any_cli_refuses_without_cloning(world, monkeypatch):
    monkeypatch.setenv(run_job.DEADLINE_ENV, _deadline_in(RESERVES + 0.5))
    rc, record = _run(_job(world["tmp"], timeout=600),
                      lambda *a, **k: pytest.fail("the CLI must not run"))
    assert record["delivery_status"] == "no_time"
    _assert_cleanup(world, absent=True)
    assert world["api"]["calls"] == []
    assert _remote_ref(world) is None
    # No CLI was started, so its exit state is unknown, never "timed_out".
    assert record["cli_exit_state"] == "unknown"


def test_a_slow_clone_shrinks_the_cli_budget(world, monkeypatch):
    monkeypatch.setenv(run_job.DEADLINE_ENV, _deadline_in(600 + RESERVES + 50))
    clock = _Clock()
    monkeypatch.setattr(run_job, "time", clock)
    real_clone = rd.clone_origin

    def slow_clone(*a, **k):
        clock.offset += 200  # the clone took 200 s
        return real_clone(*a, **k)

    monkeypatch.setattr(rd, "clone_origin", slow_clone)
    seen = {}
    rc, record = _run(_job(world["tmp"], timeout=600), _agent(world, seen=seen))
    assert 445 <= seen["timeout"] <= 450
    assert record["delivery_status"] == "opened"


# ── An exhausted deadline starts nothing further ─────────────────────────────


def _expire_after(monkeypatch, word):
    """Move repo_delivery's clock past every deadline right after the first
    git call whose argv holds *word*; record every git call started after."""
    clock = _Clock()
    monkeypatch.setattr(rd, "time", clock)
    real = subprocess.run
    after = []

    def spy(args, *a, **k):
        if clock.offset and args[0] == rd.GIT:  # only the runner's own git calls
            after.append(args)
        done = real(args, *a, **k)
        if word in args and not clock.offset:
            clock.offset = 10_000.0
        return done

    monkeypatch.setattr(rd.subprocess, "run", spy)
    return after


def test_a_deadline_that_expires_during_the_import_pushes_nothing(world, monkeypatch):
    after = _expire_after(monkeypatch, "list-heads")
    rc, record = _run(_job(world["tmp"]), _agent(world))
    assert record["delivery_status"] == "no_time"
    assert record["delivery_reason"] == f"no_time: {rd.NO_TIME_REASON}"
    assert after == []  # no git process started after the deadline
    assert world["api"]["calls"] == [] and _remote_ref(world) is None
    _assert_cleanup(world, present=True)


def test_a_deadline_that_expires_after_the_push_opens_no_pull_request(world, monkeypatch):
    after = _expire_after(monkeypatch, "push")
    rc, record = _run(_job(world["tmp"]), _agent(world))
    assert record["delivery_status"] == "no_time"
    assert record["delivery_reason"] == "the branch was pushed; no time was left for the pull request"
    assert _remote_ref(world) == record["delivery_commit"]  # the pushed branch stays visible
    assert "pr_number" not in record and record["pr_url"] == ""
    assert world["api"]["calls"] == [] and after == []


def test_a_deadline_spent_before_the_clone_never_starts_the_cli(world, monkeypatch):
    clock = _Clock()
    clock.offset = 10_000.0
    monkeypatch.setattr(rd, "time", clock)
    rc, record = _run(_job(world["tmp"]), lambda *a, **k: pytest.fail("the CLI must not run"))
    assert record["delivery_status"] == "no_time"
    assert rc == run_job.EXIT_DELIVERY_FAILED and world["api"]["calls"] == []
    _assert_cleanup(world, present=True)


# ── Not delivered ────────────────────────────────────────────────────────────


def test_no_commits_means_no_push_and_no_pull_request(world):
    rc, record = _run(_job(world["tmp"]), _agent(world, commits=0))
    assert record["delivery_status"] == "no_changes"
    assert _remote_ref(world) is None and world["api"]["calls"] == []
    _no_secret_anywhere(record, world)


def test_a_failed_cli_delivers_nothing(world):
    rc, record = _run(_job(world["tmp"]), _agent(world, rc=1))
    assert rc == 1 and record["delivery_status"] == "not_delivered"
    assert _remote_ref(world) is None and world["api"]["calls"] == []
    assert record["cli_exit_state"] == "exited_nonzero:1"
    assert record["stop_commit_count"] == 1
    assert type(record["stop_elapsed_ms"]) is int and record["stop_elapsed_ms"] >= 0
    assert record["last_tool_class"] == "unknown"
    assert json.loads(record["probe_report"])["delivery_stop"]["stop_commit_count"] == 1


def test_the_commit_count_runs_as_the_agent_with_the_exports_home(world, monkeypatch):
    # A root-run git refuses a repository owned by another user ("dubious ownership"),
    # which would make the count always read unknown in production; a non-root test run
    # cannot reproduce that refusal, so pin the identity and the environment instead.
    seen = {}
    real = rd._run

    def spy(args, *, env, ident=None, stdin=None):
        if "rev-list" in args and "--count" in args:
            seen.update(ident=ident, home=env.get("HOME"))
        return real(args, env=env, ident=ident, stdin=stdin)

    agent_ident = (os.getuid(), os.getgid())  # the same user: allowed without privileges
    monkeypatch.setattr(rd, "_run", spy)
    monkeypatch.setattr(run_job, "child_identity", lambda _name: agent_ident)
    rc, record = _run(_job(world["tmp"]), _agent(world, rc=1))
    assert seen.get("ident") == agent_ident, "the count must run as the agent user"
    assert seen["home"].endswith("export")  # the export directory's home, as export_agent_work uses
    # (the count itself is not asserted: dropping privileges needs root, which a test run lacks)


def test_a_failed_clone_never_runs_the_cli(world, monkeypatch):
    monkeypatch.setattr(rd, "GITHUB_REMOTE", f"file://{world['tmp']}/missing.git")
    rc, record = _run(_job(world["tmp"]),
                      lambda *a, **k: pytest.fail("the CLI must not run without its clone"))
    assert rc == run_job.EXIT_DELIVERY_FAILED
    assert record["delivery_status"] == "clone_failed"
    assert record["delivery_reason"].startswith("clone_failed: ")
    assert record["cli_exit_state"] == "unknown"
    assert record["stop_commit_count"] == "unknown"
    _no_secret_anywhere(record, world)


@pytest.mark.parametrize("code,timed_out,state", [(124, True, "timed_out"),
                                                   (-9, False, "killed"),
                                                   (7, False, "exited_nonzero:7")])
def test_failed_cli_exit_state_has_only_fixed_values(world, code, timed_out, state):
    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        return code, b"agent text stays out of diagnostic", b"", timed_out
    _, record = _run(_job(world["tmp"]), runner)
    assert record["cli_exit_state"] == state
    assert record["stop_commit_count"] == 0
    assert "agent text" not in json.dumps({k: record[k] for k in (
        "stop_elapsed_ms", "cli_exit_state", "stop_commit_count", "last_tool_class")})


def test_a_cli_that_cannot_be_started_is_unknown_not_an_exit(world):
    # The real run_cli, with an executable that does not exist: it returns its
    # start-failure code, which must not be presented as the CLI's own exit.
    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        return run_job.run_cli(["definitely-not-an-installed-cli", *argv[1:]], env, stdin, timeout,
                               cwd, ident, collect_by)
    _, record = _run(_job(world["tmp"]), runner)
    assert record["delivery_status"] == "not_delivered"
    assert record["cli_exit_state"] == "unknown"
    assert "exited_nonzero" not in json.dumps(record["probe_report"])


def test_a_real_cli_exit_127_is_still_reported_as_an_exit(world):
    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        return 127, b"", b"the agent's own message", False
    _, record = _run(_job(world["tmp"]), runner)
    assert record["cli_exit_state"] == "exited_nonzero:127"


def test_no_time_for_the_cli_after_the_clone_is_unknown_not_timed_out(world, monkeypatch):
    monkeypatch.setattr(run_job, "DELIVERY_RESERVE_SECONDS", 10_000.0)
    rc, record = _run(_job(world["tmp"]), lambda *a, **k: pytest.fail("the CLI must not run"))
    assert record["delivery_status"] == "no_time"
    assert record["cli_exit_state"] == "unknown"


@pytest.mark.parametrize("cap", [512 * 1024 * 1024 + 1, 513 * 1024 * 1024, 2**40, 0, -1, True, False,
                                 "536870912", 536870912.0, None])
def test_an_untrusted_job_origin_cap_never_raises_the_cap_above_the_default(world, monkeypatch, cap):
    # Apis is the only source of a cap above the default, through the job it writes (its own
    # table decides; the runner never reads the table). Whatever else the job file carries
    # (an oversized, zero, negative, boolean, string, float or null value) can only fall to
    # the 300 MiB default: a clone of 400 MiB, between the default and the ceiling, is refused.
    four_hundred = 400 * 1024 * 1024
    assert rd.MAX_ORIGIN_BYTES < four_hundred < rd.ABSOLUTE_ORIGIN_CEILING_BYTES
    monkeypatch.setattr(rd, "_size", lambda _path: four_hundred)
    rc, record = _run(_job(world["tmp"], origin_cap_bytes=cap),
                      lambda *a, **k: pytest.fail("the CLI must not run after a refused clone"))
    assert record["delivery_status"] == "clone_failed"
    assert record["delivery_reason"] == "clone_refused: the clone is larger than the accepted size"


def test_the_cap_apis_chose_is_honoured_up_to_the_ceiling(world, monkeypatch):
    four_hundred = 400 * 1024 * 1024
    monkeypatch.setattr(rd, "_size", lambda _path: four_hundred)
    rc, record = _run(_job(world["tmp"], origin_cap_bytes=rd.ABSOLUTE_ORIGIN_CEILING_BYTES),
                      _agent(world))
    assert record["delivery_status"] == "opened"


def test_a_rejected_push_never_forces_and_opens_no_pull_request(world):
    # The branch already exists on the remote with other history.
    src = world["tmp"] / "src"
    git(src, "checkout", "-q", "-b", BRANCH, home=world["home"])
    (src / "other.txt").write_text("someone else\n")
    git(src, "add", ".", home=world["home"])
    git(src, "commit", "-qm", "other", home=world["home"])
    git(src, "push", "-q", str(world["remote"]), BRANCH, home=world["home"])
    theirs = _remote_ref(world)
    rc, record = _run(_job(world["tmp"]), _agent(world))
    assert record["delivery_status"] == "push_failed"
    assert record["delivery_reason"].startswith("push_failed: ")
    assert _remote_ref(world) == theirs and world["api"]["calls"] == []


def test_a_failed_pull_request_step_keeps_the_pushed_branch(world):
    world["api"]["fail"] = {"GET": 500}
    rc, record = _run(_job(world["tmp"]), _agent(world))
    assert record["delivery_status"] == "pr_failed"
    assert record["delivery_reason"] == ("pr_failed: the open pull requests could not be read "
                                         "[http_500]")
    assert _remote_ref(world) == record["delivery_commit"] and "pr_number" not in record


def test_no_time_left_means_no_push(world, monkeypatch):
    monkeypatch.setattr(run_job, "DELIVERY_MIN_SECONDS", 10_000.0)
    rc, record = _run(_job(world["tmp"]), _agent(world))
    assert record["delivery_status"] == "no_time"
    assert _remote_ref(world) is None and world["api"]["calls"] == []


def test_a_refused_import_pushes_nothing(world):
    rc, record = _run(_job(world["tmp"]), _agent(world, files={
        ".gitmodules": '[submodule "x"]\n\tpath = x\n\turl = https://example.invalid/x\n'}))
    assert record["delivery_status"] == "not_delivered"
    assert record["delivery_reason"].startswith("import_refused: ")
    assert _remote_ref(world) is None and world["api"]["calls"] == []


# ── Secrets ──────────────────────────────────────────────────────────────────


def test_the_token_and_its_header_are_scrubbed_from_output_and_pr_text(world):
    rc, record = _run(_job(world["tmp"]), _agent(
        world, out=f"leak {TOKEN} and {HEADER}\n".encode(),
        pr_text=f"# Title {TOKEN}\n\nBody {HEADER}\n"))
    assert TOKEN not in record["stdout"] and HEADER not in record["stdout"]
    post = world["api"]["calls"][1][3]
    assert TOKEN not in json.dumps(post) and HEADER not in json.dumps(post)
    # The stand-in agent wrote the values into its own text file on purpose;
    # the record, the request and the cleanup are what this checks.
    _no_secret_anywhere(record, world, disk=False)


def test_the_work_directory_is_removed_when_the_cli_raises(world):
    def runner(*a, **k):
        assert os.listdir(world["work_root"])  # the clone exists while the CLI runs
        raise RuntimeError("stand-in crash")

    with pytest.raises(RuntimeError):
        run_job.main(_job(world["tmp"]), writer=lambda *a: True, runner=runner,
                     hard_exit=lambda code: None)
    _assert_cleanup(world, present=True)


# ── Job validation ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("change", [
    {"branch": "main"}, {"branch": "release/1.2"}, {"branch": "cicada/x"},
    {"branch": "cicada/main-20261015T120000-a1b2c3", "base_branch": "cicada/main-20261015T120000-a1b2c3"},
    {"base_branch": "../main"}, {"author_name": "a\nb"}, {"extra": "x"},
])
def test_an_unacceptable_delivery_is_refused_before_anything_runs(world, change):
    delivery = {**DELIVERY, **change}
    rc, record = _run(_job(world["tmp"], delivery=delivery),
                      lambda *a, **k: pytest.fail("nothing may run"))
    assert rc == run_job.EXIT_JOB_INVALID and record is None
    _assert_cleanup(world, absent=True)


def test_a_delivery_token_without_a_delivery_is_refused(world):
    job_dir = _job(world["tmp"], delivery=None)
    rc, record = _run(job_dir, lambda *a, **k: pytest.fail("nothing may run"))
    assert rc == run_job.EXIT_JOB_INVALID


def test_a_workspace_placeholder_without_a_delivery_is_refused(world):
    job_dir = _job(world["tmp"], delivery=None, secrets={"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN},
                   argv=["codex", "exec", "--cd", run_job.WORKSPACE_PLACEHOLDER, "-"])
    rc, record = _run(job_dir, lambda *a, **k: pytest.fail("nothing may run"))
    assert rc == run_job.EXIT_JOB_INVALID


def test_a_delivery_without_its_token_is_refused(world):
    job_dir = _job(world["tmp"], secrets={"LANIUS_NEOTOMA_TOKEN": ROLE_TOKEN})
    rc, record = _run(job_dir, lambda *a, **k: pytest.fail("nothing may run"))
    assert rc == run_job.EXIT_JOB_INVALID


def test_the_runner_keeps_the_same_delivery_reserve_the_token_life_assumes():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import fly_runner

    assert run_job.DELIVERY_RESERVE_SECONDS == fly_runner.DELIVERY_RESERVE_SECONDS


def test_the_header_form_of_the_token_is_a_job_secret(world):
    job = run_job.load_job(_job(world["tmp"]))
    assert job.secrets[run_job.DELIVERY_HEADER_SECRET_NAME] == HEADER
    assert run_job.DELIVERY_TOKEN_NAME not in job.child_credential_names


def test_failed_cleanup_diagnostics_are_bound_to_the_real_entrypoint_and_value_free(world, monkeypatch):
    real_remove = rd.shutil.rmtree

    def cannot_remove(path, *args, **kwargs):
        if Path(path) == world["work_root"] / "job-fly-deliver-1":
            (Path(path) / TOKEN).mkdir(exist_ok=True)
            raise OSError(errno.ENOTEMPTY, f"sensitive error {TOKEN}", str(path))
        return real_remove(path, *args, **kwargs)

    monkeypatch.setattr(rd.shutil, "rmtree", cannot_remove)
    rc, record = _run(_job(world["tmp"]), _agent(world))
    assert rc == 0 and record["delivery_status"] == "opened"
    with pytest.raises((AssertionError, pytest.fail.Exception)) as caught:
        _no_secret_anywhere(record, world)
    message = str(caught.value)
    assert message.startswith("delivery cleanup failed: ")
    details = json.loads(message.removeprefix("delivery cleanup failed: "))
    assert details["errors"] == [{"type": "OSError", "errno": errno.ENOTEMPTY}]
    # prepare_work respects the caller's umask; verify the actual planted mode.
    job_mode = stat.S_IMODE((world["work_root"] / "job-fly-deliver-1").lstat().st_mode)
    assert any(row["relative"] == "job-fly-deliver-1" and row["mode"] == f"{job_mode:04o}"
               and row["kind"] == "directory" for row in details["leftovers"])
    assert any("<entry>" in row["relative"] for row in details["leftovers"])
    assert all(secret not in message for secret in (TOKEN, HEADER, ROLE_TOKEN, str(world["tmp"])))


def test_cleanup_diagnostics_do_not_follow_a_link_at_the_work_root(world):
    outside = world["tmp"] / "outside"
    outside.mkdir()
    (outside / TOKEN).write_text(ROLE_TOKEN)
    world["work_root"].symlink_to(outside, target_is_directory=True)
    details = _cleanup_details(world)
    link_mode = stat.S_IMODE(world["work_root"].lstat().st_mode)
    assert details["leftovers"] == [{"relative": ".", "mode": f"{link_mode:04o}", "kind": "link"}]


# These controls drive the same assertion paths as delivery tests, not only the
# formatter. Synthetic filenames and error text must never reach their output.
def _assert_safe_cleanup_failure(call, world):
    with pytest.raises((OSError, AssertionError, pytest.fail.Exception)) as caught:
        call()
    message = str(caught.value)
    assert message.startswith("delivery cleanup failed: ")
    assert all(value not in message for value in (TOKEN, HEADER, ROLE_TOKEN, str(world["tmp"])))
    return json.loads(message.removeprefix("delivery cleanup failed: "))


@pytest.mark.parametrize("target_state", ["empty", "populated", "dangling"])
def test_cleanup_assertion_never_probes_a_linked_root(world, monkeypatch, target_state):
    outside = world["tmp"] / "outside"
    if target_state != "dangling":
        outside.mkdir()
        if target_state == "populated":
            (outside / TOKEN).write_text(ROLE_TOKEN)
    world["work_root"].symlink_to(outside, target_is_directory=True)
    real_listdir = os.listdir
    probes = []

    def listdir(path):
        if Path(path) == world["work_root"]:
            probes.append(True)
            raise OSError(errno.EACCES, TOKEN, str(path))
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", listdir)
    details = _assert_safe_cleanup_failure(lambda: _no_secret_anywhere({}, world), world)
    assert probes == []
    link_mode = stat.S_IMODE(world["work_root"].lstat().st_mode)
    assert details["leftovers"] == [{"relative": ".", "mode": f"{link_mode:04o}", "kind": "link"}]


@pytest.mark.parametrize("failure_site", ["root_lstat", "listdir", "entry_lstat", "walk", "walk_raise", "scandir"])
def test_cleanup_assertion_sanitizes_probe_and_traversal_errors(world, monkeypatch, failure_site):
    root = world["work_root"]
    root.mkdir()
    (root / TOKEN).touch()
    real_lstat, real_listdir, real_walk, real_scandir = Path.lstat, os.listdir, os.walk, os.scandir
    if failure_site == "scandir":
        (root / TOKEN).unlink()
        (root / TOKEN).mkdir()

    def fail(path):
        raise OSError(errno.EACCES, TOKEN + HEADER + ROLE_TOKEN, str(path))

    def lstat(path, *args, **kwargs):
        if (failure_site == "root_lstat" and path == root or
                failure_site == "entry_lstat" and path == root / TOKEN):
            return fail(path)
        return real_lstat(path, *args, **kwargs)

    def listdir(path):
        if Path(path) == root and failure_site == "listdir":
            return fail(path)
        return real_listdir(path)

    def walk(path, *args, **kwargs):
        if Path(path) == root and failure_site == "walk_raise":
            return fail(root / TOKEN)
        if Path(path) == root and failure_site == "walk":
            error = OSError(errno.EACCES, TOKEN, str(root / HEADER))
            if kwargs.get("onerror"):
                kwargs["onerror"](error)
            return iter(())
        return real_walk(path, *args, **kwargs)

    def scandir(path):
        if Path(path) == root / TOKEN and failure_site == "scandir":
            return fail(path)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(Path, "lstat", lstat)
    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(os, "walk", walk)
    details = _assert_safe_cleanup_failure(lambda: _no_secret_anywhere({}, world), world)
    assert details["incomplete"] is True
    errors = details["errors"] + details["leftovers"]
    assert any(row.get("type") == "PermissionError" and row.get("errno") == errno.EACCES
               for row in errors)


@pytest.mark.parametrize("test_name", [
    "test_a_deadline_that_expires_during_the_import_pushes_nothing",
    "test_a_deadline_spent_before_the_clone_never_starts_the_cli",
    "test_the_work_directory_is_removed_when_the_cli_raises",
])
def test_all_delivery_cleanup_assertion_sinks_use_safe_evidence(world, monkeypatch, test_name):
    real_main = run_job.main

    def leave_after_main(*args, **kwargs):
        try:
            return real_main(*args, **kwargs)
        finally:
            world["work_root"].mkdir(exist_ok=True)
            (world["work_root"] / TOKEN).touch()

    monkeypatch.setattr(run_job, "main", leave_after_main)
    test = globals()[test_name]
    def call():
        if "monkeypatch" in test.__code__.co_varnames[:test.__code__.co_argcount]:
            test(world, monkeypatch)
        else:
            test(world)
    details = _assert_safe_cleanup_failure(call, world)
    planted_mode = stat.S_IMODE((world["work_root"] / TOKEN).lstat().st_mode)
    assert details["leftovers"] == [{"relative": "<entry>", "mode": f"{planted_mode:04o}", "kind": "file"}]


@pytest.mark.parametrize("count", [64, 65, 200])
def test_cleanup_assertion_bounds_and_redacts_more_than_64_rows(world, count):
    root = world["work_root"]
    root.mkdir()
    for i in range(count):
        (root / f"{TOKEN}-{i:03}").touch()
    details = _assert_safe_cleanup_failure(lambda: _no_secret_anywhere({}, world), world)
    assert len(details["leftovers"]) == 64
    assert all(row["relative"] == "<entry>" for row in details["leftovers"])
    assert details["truncated"] is (count > 64)


def test_cleanup_assertion_preserves_missing_empty_and_absent_root_contracts(world):
    _assert_cleanup(world, absent=True)
    missing = _assert_safe_cleanup_failure(lambda: _assert_cleanup(world, present=True), world)
    assert missing["root"] is None
    world["work_root"].mkdir()
    _assert_cleanup(world)
    details = _assert_safe_cleanup_failure(lambda: _assert_cleanup(world, absent=True), world)
    assert details["root"]["kind"] == "directory" and details["leftovers"] == []


def test_cleanup_assertion_records_nested_links_without_reading_targets(world, monkeypatch):
    root = world["work_root"]
    root.mkdir()
    outside = world["tmp"] / TOKEN
    outside.mkdir()
    (outside / HEADER).write_text(ROLE_TOKEN)
    (root / "checkout").symlink_to(outside, target_is_directory=True)
    real_scandir = os.scandir
    def scandir(path):
        if Path(path) in (outside, root / "checkout"):
            pytest.fail("nested target was traversed")
        return real_scandir(path)
    monkeypatch.setattr(os, "scandir", scandir)
    details = _assert_safe_cleanup_failure(lambda: _no_secret_anywhere({}, world), world)
    assert len(details["leftovers"]) == 1 and details["leftovers"][0]["kind"] == "link"
    assert details["incomplete"] is False and details["truncated"] is False


# Existing-PR corrections retain the runner's custody, import checks and result
# channel, but can never call the create-or-edit-PR path.
@pytest.fixture
def existing_correction(world, monkeypatch, request):
    branch = getattr(request, "param", "codex/scoped-correction")
    src = world["tmp"] / "src"
    git(src, "checkout", "-qb", branch, home=world["home"])
    (src / "prior-wip.txt").write_text("preserved original work\n")
    git(src, "add", ".", home=world["home"])
    git(src, "commit", "-qm", "prior reviewed WIP", home=world["home"])
    head = git(src, "rev-parse", "HEAD", home=world["home"])
    git(src, "push", str(world["remote"]), f"HEAD:refs/heads/{branch}", home=world["home"])
    spec = {**DELIVERY, "branch": branch, "pr_number": "12", "head_sha": head}
    calls = []
    state = {"state": "open", "merged": False}
    comments = world.setdefault("comments", [])

    def api(method, path, token, body=None):
        # The change-summary comment is append-only; it is recorded apart
        # from the PR traffic, which must stay read-only.
        if method == "POST" and path == f"/repos/{REPO}/issues/12/comments":
            comments.append(("POST", token, body))
            return 201, {"id": 900 + len(comments)}
        if method == "GET" and path.startswith(f"/repos/{REPO}/issues/comments/"):
            comments.append(("GET", token, path))
            return 200, {"body": comments[-2][2]["body"]}
        calls.append((method, path))
        assert method == "GET", "an existing correction attempted PR publication"
        if path == f"/repos/{REPO}":
            return 200, {"full_name": REPO, "default_branch": "main"}
        assert path == f"/repos/{REPO}/pulls/12"
        return 200, {"number": 12, "html_url": f"https://github.com/{REPO}/pull/12",
                     "head": {"ref": branch, "sha": _remote_ref(world, f"refs/heads/{branch}"),
                              "repo": {"full_name": REPO}},
                     "base": {"ref": "main", "repo": {"full_name": REPO}}, **state}

    monkeypatch.setattr(rd, "_api", api)
    return spec, calls, state


def test_existing_correction_preserves_wip_and_updates_only_the_admitted_pr(world, existing_correction):
    spec, calls, _ = existing_correction
    rc, record = _run(_job(world["tmp"], delivery=spec), _agent(world))
    assert rc == 0 and record["delivery_status"] == "updated"
    assert record["pr_number"] == 12
    assert record["delivery_branch"] == spec["branch"]
    assert record["delivery_commit"] != spec["head_sha"]
    assert _remote_ref(world, f"refs/heads/{spec['branch']}") == record["delivery_commit"]
    assert git(world["remote"], "show", f"{spec['branch']}:prior-wip.txt", home=world["home"]) == "preserved original work"
    assert git(world["remote"], "merge-base", spec["head_sha"], record["delivery_commit"], home=world["home"]) == spec["head_sha"]
    assert calls == [("GET", f"/repos/{REPO}"), ("GET", f"/repos/{REPO}/pulls/12")] * 3
    assert git(world["remote"], "for-each-ref", "--format=%(refname)", "refs/heads/cicada", home=world["home"]) == ""


@pytest.mark.parametrize("existing_correction", ["feat/session-change", "fix-gate-wording"], indirect=True)
def test_existing_correction_on_a_session_branch_fast_forwards_that_branch(world, existing_correction):
    # A PR a session opened on its own branch: the job commits on top of it,
    # pushes the same branch as a fast-forward and reports the same PR.
    spec, calls, _ = existing_correction
    rc, record = _run(_job(world["tmp"], delivery=spec), _agent(world))
    assert rc == 0 and record["delivery_status"] == "updated"
    assert record["pr_number"] == 12 and record["delivery_branch"] == spec["branch"]
    assert _remote_ref(world, f"refs/heads/{spec['branch']}") == record["delivery_commit"]
    assert git(world["remote"], "merge-base", spec["head_sha"], record["delivery_commit"],
               home=world["home"]) == spec["head_sha"]
    assert git(world["remote"], "show", f"{spec['branch']}:prior-wip.txt", home=world["home"]) == "preserved original work"
    assert all(method == "GET" for method, _ in calls)


@pytest.mark.parametrize("existing_correction", ["feat/session-change"], indirect=True)
@pytest.mark.parametrize("change", [
    {"state": "closed"}, {"merged": True},
    {"head": {"ref": "feat/other", "sha": "a" * 40, "repo": {"full_name": REPO}}},
    {"head": {"ref": "feat/session-change", "sha": "a" * 40, "repo": {"full_name": "fork/repo"}}},
])
def test_existing_correction_on_a_session_branch_refuses_a_wrong_pr(world, existing_correction, change):
    spec, calls, state = existing_correction
    state.update(change)
    def never(*a, **kw):
        raise AssertionError("a wrong PR reached the model")
    _, record = _run(_job(world["tmp"], delivery=spec), never)
    assert record["delivery_status"] == "clone_failed"
    assert _remote_ref(world, f"refs/heads/{spec['branch']}") == spec["head_sha"]
    assert all(method == "GET" for method, _ in calls)


@pytest.mark.parametrize("when", ["before_clone", "after_model"])
def test_existing_correction_stale_head_never_pushes_or_creates_pr(world, existing_correction, when):
    spec, calls, _ = existing_correction
    old = git(world["remote"], "rev-parse", "main", home=world["home"])
    def move():
        git(world["remote"], "update-ref", f"refs/heads/{spec['branch']}", old, home=world["home"])
    agent = _agent(world)
    def run(*a, **kw):
        got = agent(*a, **kw)
        move()
        return got
    if when == "before_clone":
        move()
        def run(*a, **kw):
            raise AssertionError("a stale target reached the model")
    rc, record = _run(_job(world["tmp"], delivery=spec), run)
    assert record["delivery_status"] == ("clone_failed" if when == "before_clone" else "push_failed")
    assert _remote_ref(world, f"refs/heads/{spec['branch']}") == old
    assert all(method == "GET" for method, _ in calls)


def test_existing_correction_competing_update_after_final_read_is_not_overwritten(world, existing_correction, monkeypatch):
    spec, calls, _ = existing_correction
    original_push = rd.push_branch
    old = git(world["remote"], "rev-parse", "main", home=world["home"])
    def race(work, **kw):
        # The final GET just confirmed the admitted head. Another writer moves
        # the ref before send-pack; ordinary FF push would silently accept this
        # ancestor as a new base, but the exact-head conditional must reject it.
        # Hydrate this test's source ancestry so an ordinary push genuinely
        # could fast-forward the rewind. Otherwise the shallow boundary itself
        # rejects it, making removal of the exact-head guard inconclusive.
        git(work.origin, "fetch", "--unshallow", str(world["remote"]),
            f"refs/heads/{spec['branch']}", home=world["home"])
        git(world["remote"], "update-ref", f"refs/heads/{spec['branch']}", old, home=world["home"])
        return original_push(work, **kw)
    monkeypatch.setattr(rd, "push_branch", race)
    _, record = _run(_job(world["tmp"], delivery=spec), _agent(world))
    assert record["delivery_status"] == "push_failed"
    assert _remote_ref(world, f"refs/heads/{spec['branch']}") == old
    assert len(calls) == 4


def test_existing_correction_noop_keeps_the_original_head(world, existing_correction):
    spec, calls, _ = existing_correction
    _, record = _run(_job(world["tmp"], delivery=spec), _agent(world, commits=0))
    assert record["delivery_status"] == "no_changes"
    assert _remote_ref(world, f"refs/heads/{spec['branch']}") == spec["head_sha"]
    assert len(calls) == 2


@pytest.mark.parametrize("change", [
    {"state": "closed"}, {"merged": True},
    {"head": {"ref": "codex/other", "sha": "a" * 40, "repo": {"full_name": REPO}}},
    {"head": {"ref": "codex/scoped-correction", "sha": "a" * 40, "repo": {"full_name": "fork/repo"}}},
    {"base": {"ref": "other", "repo": {"full_name": REPO}}},
    {"base": {"ref": "main", "repo": {"full_name": "foreign/repo"}}},
    {"number": 13},
])
def test_existing_correction_wrong_source_refuses_before_model(world, existing_correction, change):
    spec, calls, state = existing_correction
    state.update(change)
    def never(*a, **kw):
        raise AssertionError("a wrong PR reached the model")
    _, record = _run(_job(world["tmp"], delivery=spec), never)
    assert record["delivery_status"] == "clone_failed"
    assert _remote_ref(world, f"refs/heads/{spec['branch']}") == spec["head_sha"]


@pytest.mark.parametrize("change", [
    {"pr_number": ""}, {"head_sha": ""}, {"pr_number": "0"}, {"head_sha": "abc"},
    {"branch": "codex/main"}, {"branch": "main"}, {"branch": "codex/release/v1"},
    {"branch": "feat/main"}, {"branch": "release-2"}, {"branch": "refs/heads/feat"},
])
def test_existing_correction_malformed_job_never_starts_model(world, existing_correction, change):
    spec, _, _ = existing_correction
    def never(*a, **kw):
        raise AssertionError("malformed correction reached the model")
    rc, _ = _run(_job(world["tmp"], delivery={**spec, **change}), never)
    assert rc == run_job.EXIT_JOB_INVALID


def test_existing_correction_rejects_fetch_race_before_model(world, existing_correction, monkeypatch):
    spec, calls, _ = existing_correction
    original_clone = rd.clone_origin
    old = git(world["remote"], "rev-parse", "main", home=world["home"])
    def race(*a, **kw):
        git(world["remote"], "update-ref", f"refs/heads/{spec['branch']}", old, home=world["home"])
        return original_clone(*a, **kw)
    monkeypatch.setattr(rd, "clone_origin", race)
    def never(*a, **kw):
        raise AssertionError("fetch race reached the model")
    _, record = _run(_job(world["tmp"], delivery=spec), never)
    assert record["delivery_status"] == "clone_failed"
    assert _remote_ref(world, f"refs/heads/{spec['branch']}") == old


@pytest.mark.parametrize("target", [
    {}, {"head_sha": "a" * 40}, {"pr_number": "12"},
    {"pr_number": "12", "head_sha": None},
    {"pr_number": "12", "head_sha": ""},
    {"pr_number": "12", "head_sha": 7},
    {"pr_number": "12", "head_sha": "a" * 39},
    {"pr_number": "12", "head_sha": "a" * 40},
])
def test_optional_exact_head_is_only_absent_for_legacy_new_delivery(target):
    raw = {**DELIVERY, **target}
    secrets = {run_job.DELIVERY_TOKEN_NAME: TOKEN}
    valid = target == {} or target == {"pr_number": "12", "head_sha": "a" * 40}
    if not valid:
        with pytest.raises(run_job.JobError):
            run_job._load_delivery(raw, REPO, secrets, ())
        return
    spec = run_job._load_delivery(raw, REPO, secrets, ())
    assert spec.pr_number == (12 if target else None)
    assert spec.head_sha == ("a" * 40 if target else "")


# ── A correction's change summary is a comment, never a description ──────────


def _with_body(world, body, **kw):
    """The stand-in CLI, also writing *body* to ``pull_request_body.md``
    beside the change summary."""
    agent = _agent(world, **kw)

    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        got = agent(argv, env, stdin, timeout, cwd, ident=ident, collect_by=collect_by)
        marker = stdin.split(b"to ", 1)[1].rstrip(b".").decode()
        Path(marker).parent.joinpath(rd.PR_BODY_NAME).write_text(body)
        return got
    return runner


def _comment_readback(monkeypatch, answer):
    """Make the comment read-back answer *answer* ``(status, payload)``."""
    inner = rd._api

    def api(method, path, token, body=None):
        got = inner(method, path, token, body)
        if method == "GET" and path.startswith(f"/repos/{REPO}/issues/comments/"):
            return answer
        return got
    monkeypatch.setattr(rd, "_api", api)


def test_a_correction_posts_its_summary_as_one_comment(world, existing_correction):
    # Red on main: no comment was posted (the summary reached nobody) and
    # pr_description was absent from the record.
    spec, calls, _ = existing_correction
    rc, record = _run(_job(world["tmp"], delivery=spec),
                      _agent(world, pr_text="# Round 2\n\nFinding 1: guarded the read.\n"))
    assert rc == 0 and record["delivery_status"] == "updated" and record["pr_number"] == 12
    posts = [c for c in world["comments"] if c[0] == "POST"]
    assert len(posts) == 1 and posts[0][1] == TOKEN
    head = record["delivery_commit"][:7]
    assert posts[0][2] == {"body": f"Correction round summary (run fly-deliver-1, head {head}):\n\n"
                                   "# Round 2\n\nFinding 1: guarded the read."}
    assert [c[0] for c in world["comments"]] == ["POST", "GET"]
    assert all(method == "GET" for method, _ in calls)  # the description is never written
    assert record["pr_description"] == "posted"


@pytest.mark.parametrize("answer", [(200, {"body": "Some other text."}), (404, None)])
def test_an_unconfirmed_comment_keeps_the_delivery_updated(world, existing_correction,
                                                           monkeypatch, answer):
    spec, _, _ = existing_correction
    _comment_readback(monkeypatch, answer)
    rc, record = _run(_job(world["tmp"], delivery=spec), _agent(world))
    assert rc == 0 and record["delivery_status"] == "updated" and record["pr_number"] == 12
    assert record["pr_description"] == "not_confirmed"
    assert "Some other text." not in record["stdout"]


def test_a_refused_comment_keeps_the_delivery_updated(world, existing_correction, monkeypatch):
    spec, _, _ = existing_correction
    inner = rd._api

    def api(method, path, token, body=None):
        if method == "POST":
            return 403, None
        return inner(method, path, token, body)
    monkeypatch.setattr(rd, "_api", api)
    rc, record = _run(_job(world["tmp"], delivery=spec), _agent(world))
    assert rc == 0 and record["delivery_status"] == "updated"
    assert record["pr_url"] == f"https://github.com/{REPO}/pull/12"
    assert record["pr_description"] == "not_confirmed"


@pytest.mark.parametrize("pr_text", [None, "   \n"])
def test_an_empty_summary_posts_nothing(world, existing_correction, pr_text):
    spec, calls, _ = existing_correction
    _, record = _run(_job(world["tmp"], delivery=spec), _agent(world, pr_text=pr_text))
    assert record["delivery_status"] == "updated"
    assert world["comments"] == [] and all(method == "GET" for method, _ in calls)
    assert "pr_description" not in record


@pytest.mark.parametrize("pr_text,expected", [(None, "ignored"),
                                              ("# Round\n\nFixed.\n", "posted+ignored")])
def test_a_builder_written_description_is_ignored(world, existing_correction, pr_text, expected):
    # Red on main: the runner PATCHed the PR description with this file, which
    # the fixture refuses ("an existing correction attempted PR publication").
    spec, calls, _ = existing_correction
    _, record = _run(_job(world["tmp"], delivery=spec),
                     _with_body(world, "# New description\n", pr_text=pr_text))
    assert record["delivery_status"] == "updated"
    assert all(method == "GET" for method, _ in calls)
    assert [c[0] for c in world["comments"]] == ([] if pr_text is None else ["POST", "GET"])
    assert record["pr_description"] == expected


def test_secrets_in_the_summary_are_scrubbed_before_posting(world, existing_correction):
    spec, _, _ = existing_correction
    _, record = _run(_job(world["tmp"], delivery=spec),
                     _agent(world, pr_text=f"# Round\n\nLeaked {TOKEN} here.\n"))
    posts = [c for c in world["comments"] if c[0] == "POST"]
    assert len(posts) == 1 and TOKEN not in posts[0][2]["body"]
    assert posts[0][2]["body"].endswith(" here.")
    assert record["pr_description"] == "posted"


def test_a_new_pull_request_ignores_the_body_file(world):
    rc, record = _run(_job(world["tmp"]), _with_body(world, "Not for a new PR.\n"))
    assert rc == 0 and record["delivery_status"] == "opened"
    assert [c[0] for c in world["api"]["calls"]] == ["GET", "POST"]
    assert world["api"]["calls"][1][3]["body"] == "What changed."


def test_existing_correction_delivers_one_merge_of_the_conflicting_base_branch(world, existing_correction,
                                                                              monkeypatch):
    # The PR's base branch moved on with a conflicting change. The job merges
    # it, resolves the conflict, and the runner delivers the merge: the
    # importer confirms the merged commit on main through GitHub itself.
    spec, calls, _ = existing_correction
    src, home = world["tmp"] / "src", world["home"]
    git(src, "checkout", "-q", "main", home=home)
    (src / "prior-wip.txt").write_text("main's conflicting line\n")
    git(src, "add", ".", home=home)
    git(src, "commit", "-qm", "conflicting change on main", home=home)
    git(src, "push", str(world["remote"]), "main", home=home)
    main = git(src, "rev-parse", "HEAD", home=home)
    pr_api, compares = rd._api, []

    def api(method, path, token, body=None):
        if path.startswith(f"/repos/{REPO}/compare/"):
            compares.append(path)
            assert path == f"/repos/{REPO}/compare/{main}...main?per_page=1"
            return 200, {"status": "identical", "behind_by": 0, "merge_base_commit": {"sha": main}}
        return pr_api(method, path, token, body)

    monkeypatch.setattr(rd, "_api", api)

    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        git(cwd, "fetch", "-q", "--unshallow", f"file://{world['remote']}",
            "+refs/heads/main:refs/remotes/gh/main", home=home)
        subprocess.run(["git", "merge", "-q", "--no-commit", "gh/main"], cwd=cwd, env=_genv(home),
                       capture_output=True)  # conflicts; resolved below
        Path(cwd, "prior-wip.txt").write_text("resolved\n")
        git(cwd, "add", "-A", home=home)
        git(cwd, "commit", "-qm", "merge main", home=home)
        return 0, b"done\n", b"", False

    rc, record = _run(_job(world["tmp"], delivery=spec), runner)
    assert rc == 0 and record["delivery_status"] == "updated", record.get("delivery_reason")
    head = _remote_ref(world, f"refs/heads/{spec['branch']}")
    assert head == record["delivery_commit"]
    assert git(world["remote"], "rev-parse", f"{head}^1", f"{head}^2", home=home).split() == [spec["head_sha"], main]
    assert git(world["remote"], "show", f"{head}:prior-wip.txt", home=home) == "resolved"
    assert len(compares) == 1


def test_existing_correction_merging_a_commit_off_the_base_branch_is_not_delivered(world, existing_correction,
                                                                                   monkeypatch):
    spec, calls, _ = existing_correction
    src, home = world["tmp"] / "src", world["home"]
    git(src, "checkout", "-qb", "elsewhere", "main", home=home)
    (src / "elsewhere.txt").write_text("not on main\n")
    git(src, "add", ".", home=home)
    git(src, "commit", "-qm", "elsewhere", home=home)
    git(src, "push", str(world["remote"]), "elsewhere", home=home)
    pr_api = rd._api

    def api(method, path, token, body=None):
        if "/compare/" in path:
            return 200, {"status": "diverged", "behind_by": 1, "merge_base_commit": {"sha": "0" * 40}}
        return pr_api(method, path, token, body)

    monkeypatch.setattr(rd, "_api", api)

    def runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
        git(cwd, "fetch", "-q", "--unshallow", f"file://{world['remote']}",
            "+refs/heads/elsewhere:refs/remotes/gh/elsewhere", home=home)
        git(cwd, "merge", "-q", "--no-ff", "-m", "merge elsewhere", "gh/elsewhere", home=home)
        return 0, b"done\n", b"", False

    rc, record = _run(_job(world["tmp"], delivery=spec), runner)
    assert record["delivery_status"] == "not_delivered"
    assert "not confirmed on the pull request's base branch" in record["delivery_reason"]
    assert _remote_ref(world, f"refs/heads/{spec['branch']}") == spec["head_sha"]
