"""The Fly runner image context, its entrypoint and its child environment
(ateles#1456).

Lives beside the Apis suite so the required ``Run swarm daemon (apis) tests``
CI lane collects it: a test under ``deploy/`` would run in no lane.
"""

from __future__ import annotations

import fnmatch
import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

_DAEMON_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _DAEMON_DIR.parent.parent.parent
_RUNNER_DIR = _REPO_ROOT / "deploy" / "fly-runner"
for _p in (str(_REPO_ROOT), str(_DAEMON_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from lib import environment_allowlist as allow  # noqa: E402


def _load_run_job():
    spec = importlib.util.spec_from_file_location("fly_run_job", _RUNNER_DIR / "run_job.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["fly_run_job"] = module
    spec.loader.exec_module(module)
    return module


run_job = _load_run_job()


def test_nonbuild_output_returns_content_and_hash(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    data = b"complete research document, retained for the dispatcher\n"
    (output / "report.md").write_bytes(data)
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert reason == ""
    assert files == [{"name": "output/report.md", "size": len(data),
                      "sha256": hashlib.sha256(data).hexdigest(),
                      "content_base64": base64.b64encode(data).decode()}]


@pytest.mark.parametrize("data", [b"", b"x"])
def test_nonbuild_tiny_output_is_returned(tmp_path, data):
    output = tmp_path / "output"
    output.mkdir()
    (output / "report.md").write_bytes(data)
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert reason == ""
    assert files == [{"name": "output/report.md", "size": len(data),
                      "sha256": hashlib.sha256(data).hexdigest(),
                      "content_base64": base64.b64encode(data).decode()}]


def test_nonbuild_tiny_undeclared_file_is_refused(tmp_path):
    (tmp_path / "report.md").write_bytes(b"x")
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and "report.md" in reason


def test_nonbuild_tiny_secret_named_file_is_refused(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    (output / ".env.local").write_bytes(b"x")
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and ".env.local" in reason


def test_nonbuild_tiny_link_is_refused(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    (output / "report.md").symlink_to(tmp_path / "missing")
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and "output/report.md" in reason


def test_nonbuild_output_nested_runner_state_name_is_scanned(tmp_path):
    nested = tmp_path / "output" / ".cache"
    nested.mkdir(parents=True)
    (nested / "report.md").write_bytes(b"x")
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert reason == "" and [item["name"] for item in files] == ["output/.cache/report.md"]


def test_nonbuild_git_state_is_ignored_only_at_home_root(tmp_path):
    state = tmp_path / ".git"
    state.mkdir()
    (state / "index").write_bytes(b"runner state")
    nested = tmp_path / "output" / ".git"
    nested.mkdir(parents=True)
    (nested / "report.md").write_bytes(b"job output")
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert reason == ""
    assert [item["name"] for item in files] == ["output/.git/report.md"]


def test_nonbuild_output_total_cap_is_refused(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    for name in ("one", "two", "three"):
        (output / name).write_bytes(b"x" * (run_job.OUTPUT_FILE_CAP_BYTES - 1))
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and "output/three" in reason and "total cap exceeded" in reason


def test_nonbuild_output_containing_secret_is_refused(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    (output / "report.md").write_bytes(b"prefix made-up-secret-123456 suffix")
    files, reason = run_job.collect_output_files(tmp_path, {"token": "made-up-secret-123456"})
    assert files == [] and "output/report.md" in reason


@pytest.mark.parametrize("secret,encoded", [
    ("made-up-secret-123456", base64.b64encode(b"made-up-secret-123456").decode()),
    ("made/up secret-123456", "made%2Fup%20secret-123456"),
])
def test_nonbuild_output_containing_encoded_secret_is_refused(tmp_path, secret, encoded):
    output = tmp_path / "output"
    output.mkdir()
    (output / "report.md").write_text(f"prefix {encoded} suffix")
    files, reason = run_job.collect_output_files(tmp_path, {"token": secret})
    assert files == [] and "output/report.md" in reason


@pytest.mark.parametrize("in_directory", [False, True])
@pytest.mark.parametrize("encoded", [False, True])
def test_nonbuild_output_secret_in_path_is_refused_without_recording_it(
        tmp_path, in_directory, encoded):
    planted_value = "made-up-secret-123456"
    planted = base64.b64encode(planted_value.encode()).decode() if encoded else planted_value
    output = tmp_path / "output"
    output.mkdir()
    if in_directory:
        target_dir = output / f"draft-{planted}"
        target_dir.mkdir()
        target = target_dir / "report.md"
    else:
        target = output / f"draft-{planted}.md"
    target.write_bytes(b"safe content")
    files, reason = run_job.collect_output_files(tmp_path, {"token": planted_value})
    assert files == [] and "output left on the machine" in reason
    assert planted not in reason
    record = run_job.build_record(
        _job_with_secret(planted_value), exit_code=1, stdout=b"", stderr=b"",
        wall_ms=1, probe={"ok": False}, timed_out=False,
        refused=reason, output_files=files,
    )
    assert planted not in json.dumps(record)


def test_nonbuild_output_scan_limit_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(run_job, "OUTPUT_SCAN_FILE_LIMIT", 2)
    output = tmp_path / "output"
    output.mkdir()
    for name in ("one", "two", "three"):
        (output / name).write_bytes(b"x")
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and "too many files to scan" in reason


def test_nonbuild_output_read_race_is_refused(tmp_path, monkeypatch):
    output = tmp_path / "output"
    output.mkdir()
    target = output / "report.md"
    target.write_bytes(b"complete file before the read race")
    original_open = os.open

    def raced_open(path, *args, **kwargs):
        if Path(path) == target:
            target.unlink()
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(run_job.os, "open", raced_open)
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and "output/report.md" in reason


def test_nonbuild_output_requires_secrets_map(tmp_path):
    with pytest.raises(TypeError):
        run_job.collect_output_files(tmp_path)


def test_nonbuild_record_requires_output_inventory():
    job = _job_with_secret("fixture-planted-value-0123456789abcdef")
    with pytest.raises(ValueError, match="no output inventory"):
        run_job.build_record(
            job, exit_code=0, stdout=b"", stderr=b"", wall_ms=1,
            probe={"ok": True}, timed_out=False,
        )


def test_nonbuild_output_over_cap_is_refused(tmp_path):
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "report.md").write_bytes(b"x" * (run_job.OUTPUT_FILE_CAP_BYTES + 1))
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == []
    assert reason == ("output left on the machine: 1 file(s): output/report.md "
                      f"({run_job.OUTPUT_FILE_CAP_BYTES + 1} bytes; per-file cap exceeded)")


def test_nonbuild_output_in_undeclared_location_is_refused(tmp_path):
    (tmp_path / "report.md").write_bytes(b"full report in the wrong directory" * 2)
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and "report.md" in reason


def test_nonbuild_output_ignores_runner_state(tmp_path):
    for dirname in (".ateles", ".cache", ".codex", ".claude", "tmp"):
        directory = tmp_path / dirname
        directory.mkdir()
        (directory / "state.json").write_bytes(b"x" * 100)
    assert run_job.collect_output_files(tmp_path, {}) == ([], "")


def test_nonbuild_job_written_auth_json_outside_runner_state_is_refused(tmp_path):
    job_directory = tmp_path / "job-created"
    job_directory.mkdir()
    (job_directory / "auth.json").write_text("{}", encoding="utf-8")
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and "job-created/auth.json (2 bytes)" in reason


def test_nonbuild_small_unknown_home_file_is_refused(tmp_path):
    (tmp_path / "lock").write_bytes(b"x")
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and "lock" in reason


def test_nonbuild_output_refuses_link_outside_job(tmp_path):
    outside = tmp_path.parent / "outside-report.md"
    outside.write_bytes(b"private outside data" * 4)
    (tmp_path / "output").mkdir()
    (tmp_path / "output" / "report.md").symlink_to(outside)
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and "output left on the machine" in reason
    assert "report.md" in reason


def test_nonbuild_output_refuses_secret_pattern_without_reading(tmp_path, monkeypatch):
    (tmp_path / "output").mkdir()
    secret = tmp_path / "output" / ".env.local"
    secret.write_bytes(b"secret data" * 6)
    original_open = os.open

    def checked_open(path, *args, **kwargs):
        assert Path(path) != secret
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(run_job.os, "open", checked_open)
    files, reason = run_job.collect_output_files(tmp_path, {})
    assert files == [] and ".env.local" in reason

# Things that must never be part of the runner image or its build context.
FORBIDDEN_CONTEXT_PATTERNS = (
    re.compile(r"\bsops\b", re.IGNORECASE),
    re.compile(r"\bage\b.*\bkey", re.IGNORECASE),
    re.compile(r"keys\.txt"),
    re.compile(r"SOPS_AGE", re.IGNORECASE),
    re.compile(r"\.config/sops"),
    re.compile(r"deploy/cloud/entrypoint\.sh"),
    re.compile(r"ateles-private"),
    re.compile(r"\.sops\.enc"),
)


def _instruction_lines(path: Path) -> list[str]:
    """Dockerfile/TOML lines that are not comments (comments may name the
    forbidden things in order to forbid them)."""
    return [
        line for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]  # fmt: skip


def _dockerignore_context(tracked: list[str]) -> list[str]:
    """Which tracked files the runner's build context would contain, applying
    ``Dockerfile.dockerignore`` with Docker's last-match-wins semantics."""
    rules = []
    for raw in (_RUNNER_DIR / "Dockerfile.dockerignore").read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        rules.append((negate, line[1:] if negate else line))
    kept = []
    for path in tracked:
        included = True
        for negate, pattern in rules:
            if pattern in ("*", "**") or fnmatch.fnmatch(path, pattern):
                included = negate
        if included:
            kept.append(path)
    return kept


def _tracked_files() -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(_REPO_ROOT), "ls-files"], capture_output=True, text=True, check=True
    ).stdout.split()
    # Include the runner's own new files even before they are committed.
    extra = [str(p.relative_to(_REPO_ROOT)) for p in _RUNNER_DIR.iterdir() if p.is_file()]
    return sorted(set(out) | set(extra))


class TestImageContext:
    def test_legacy_daemon_runbook_stops_before_historical_provisioning(self):
        """The superseded host must be visible before its accepted runbook (#1008)."""
        readme = (_REPO_ROOT / "deploy/cloud/README.md").read_text()
        notice, _history = readme.split("## Accepted decisions (2026-06-23)", 1)
        assert "Superseded VM runbook" in notice
        assert "no longer\n> current; Fly is the current cloud-runner target" in notice
        assert "Do not provision the current" in notice
        assert "target using M1 or `bootstrap-host.sh`" in notice
        assert "../fly-runner/fly.toml" in notice
        assert "../../docs/cloud_hosting.md" in notice
        # The new stop has no instance binding or credential value.
        assert not re.search(r"https?://|/Users/|/home/|\.fly\.dev", notice)

    def test_dockerfile_and_fly_toml_carry_no_secret_tooling(self):
        for name in ("Dockerfile", "fly.toml"):
            for line in _instruction_lines(_RUNNER_DIR / name):
                for pattern in FORBIDDEN_CONTEXT_PATTERNS:
                    assert not pattern.search(line), f"{name}: {line!r} matches {pattern.pattern}"

    def test_build_context_is_an_allowlist_without_secret_paths(self):
        context = _dockerignore_context(_tracked_files())
        assert context, "the runner context lets nothing in"
        assert "deploy/cloud/entrypoint.sh" not in context
        for path in context:
            for pattern in FORBIDDEN_CONTEXT_PATTERNS:
                assert not pattern.search(path), f"{path} is in the runner context"
        assert set(context) == {
            "lib/environment_allowlist.py",
            "lib/credential_env_names.py",
            "lib/daemon_runtime/aauth_httpsig.py",
            "deploy/fly-runner/run_job.py",
            "deploy/fly-runner/repo_delivery.py",
            "deploy/fly-runner/neotoma_proxy.py",
            "pyproject.toml",
            "uv.lock",
        }

    def test_every_copy_source_is_in_the_context(self):
        context = set(_dockerignore_context(_tracked_files()))
        for line in _instruction_lines(_RUNNER_DIR / "Dockerfile"):
            if line.startswith("COPY"):
                sources = line.split()[1:-1]
                for src in sources:
                    assert src in context, f"COPY source {src} is not in the context"
                    assert not src.startswith("deploy/cloud"), src

    def test_the_context_files_themselves_never_shell_out_to_sops(self):
        for rel in _dockerignore_context(_tracked_files()):
            text = (_REPO_ROOT / rel).read_text()
            assert "sops --decrypt" not in text
            assert "deploy/cloud/entrypoint.sh" not in text or rel.endswith("run_job.py")

    def test_fly_toml_has_no_services_and_no_secrets(self):
        lines = _instruction_lines(_RUNNER_DIR / "fly.toml")
        for line in lines:
            assert not re.match(r"\[\[?(services|http_service|env|mounts)", line.strip()), line

    def test_the_check_would_catch_a_regression(self):
        bad = "RUN curl -o /usr/local/bin/sops https://example.invalid/sops"
        assert any(p.search(bad) for p in FORBIDDEN_CONTEXT_PATTERNS)
        assert any(p.search("COPY deploy/cloud/entrypoint.sh /x") for p in FORBIDDEN_CONTEXT_PATTERNS)


def _run_blocks(path: Path) -> list[str]:
    """Each Dockerfile instruction as one string, continuation lines joined."""
    blocks, current = [], ""
    for line in _instruction_lines(path):
        current += " " + line.strip().rstrip("\\").strip()
        if not line.rstrip().endswith("\\"):
            blocks.append(current.strip())
            current = ""
    return blocks


class TestLockedTestEnvironment:
    """A builder job has no network, so the image must already hold the
    repository's locked dev environment for ``python -m pytest`` to run."""

    def _blocks(self) -> list[str]:
        return _run_blocks(_RUNNER_DIR / "Dockerfile")

    def _sync(self) -> str:
        syncs = [b for b in self._blocks() if '/uv" sync' in b]
        assert len(syncs) == 1, "expected exactly one locked-environment install step"
        return syncs[0]

    def test_the_lock_inputs_are_copied_but_not_the_repository(self):
        copies = [b.split()[1:-1] for b in self._blocks() if b.startswith("COPY")]
        sources = {src for srcs in copies for src in srcs}
        assert {"pyproject.toml", "uv.lock"} <= sources
        assert not sources & {".", "./", "*"}

    def test_uv_and_its_python_are_pinned_and_uv_is_checksum_verified(self):
        blocks = self._blocks()
        assert any(re.fullmatch(r"ARG UV_VERSION=\d+\.\d+\.\d+", b) for b in blocks)
        assert any(re.fullmatch(r"ARG ATELES_TEST_PYTHON=3\.13\.\d+", b) for b in blocks)
        sync = self._sync()
        assert "releases/download/${UV_VERSION}/" in sync
        assert "sha256sum -c" in sync

    def test_the_locked_dev_environment_is_installed_to_a_fixed_location(self):
        sync = self._sync()
        for part in ("--locked", "--extra dev", "--no-install-project",
                     '--python "${ATELES_TEST_PYTHON}"',
                     "UV_PROJECT_ENVIRONMENT=/opt/ateles-venv",
                     "UV_PYTHON_INSTALL_DIR=/opt/ateles-python",
                     "UV_PYTHON_PREFERENCE=only-managed",
                     "/opt/ateles-venv/bin/python -m pytest --version"):
            assert part in sync, part

    def test_the_image_sync_rejects_a_stale_lockfile(self, tmp_path):
        uv = shutil.which("uv")
        assert uv is not None, "the CI test environment must provide uv"

        # A dependency-free project locks offline. Changing requires-python
        # afterwards makes its lock stale while frozen sync still succeeds.
        project = tmp_path / "pyproject.toml"
        project.write_text(
            '[project]\nname = "lock-check"\nversion = "0.1.0"\n'
            'requires-python = ">=3.13"\ndependencies = []\n'
            '[project.optional-dependencies]\ndev = []\n'
        )
        locked = subprocess.run(
            [uv, "lock", "--offline"], cwd=tmp_path, capture_output=True, text=True
        )
        assert locked.returncode == 0, locked.stderr
        project.write_text(
            project.read_text().replace('requires-python = ">=3.13"',
                                        'requires-python = ">=3.12"')
        )

        mode = re.search(r'/uv" sync (--(?:locked|frozen))\b', self._sync())
        assert mode is not None, "expected the image's uv sync lock mode"
        sync = [
            uv, "sync", mode.group(1), "--extra", "dev", "--no-install-project",
            "--no-default-groups", "--python", sys.executable, "--offline",
        ]
        env = {**os.environ, "UV_PROJECT_ENVIRONMENT": str(tmp_path / "venv")}
        frozen = subprocess.run(
            [*sync[:2], "--frozen", *sync[3:]], cwd=tmp_path, env=env,
            capture_output=True, text=True,
        )
        assert frozen.returncode == 0, frozen.stderr
        result = subprocess.run(sync, cwd=tmp_path, env=env, capture_output=True, text=True)
        assert result.returncode != 0, "the image's sync mode accepted a stale lockfile"
        assert "lockfile" in result.stderr.lower(), result.stderr

    def test_the_environment_is_root_owned_and_agent_readable(self):
        sync = self._sync()
        assert "chown -R root:root /opt/ateles-python /opt/ateles-venv" in sync
        assert "chmod -R a+rX,go-w /opt/ateles-python /opt/ateles-venv" in sync

    def test_the_child_path_starts_with_the_environment(self):
        envs = [b for b in self._blocks() if b.startswith("ENV")]
        assert any('PATH="/opt/ateles-venv/bin:${PATH}"' in b for b in envs), envs
        # PATH reaches the CLI child only because it is on the runner's subset.
        assert "PATH" in allow.RUNNER_ENVIRONMENT_NAMES

    def test_the_runner_stays_on_the_system_interpreter(self):
        # With the environment first on PATH, a bare `python3` would run the
        # root-held runner under the test interpreter instead.
        cmds = [b for b in self._blocks() if b.startswith("CMD")]
        assert len(cmds) == 1
        assert json.loads(cmds[0][len("CMD"):]) == ["/usr/local/bin/python3", "/opt/ateles/run_job.py"]


# ── The child environment allowlist ──────────────────────────────────────────

FORBIDDEN_NAMES = (
    "NEOTOMA_BEARER_TOKEN",
    "TELEGRAM_BOT_TOKEN",
    "APIS_GITHUB_WEBHOOK_SECRET",
    "PAVO_AGENT_PAT",
    "ATELES_AGENT_PAT",
    "ATELES_FLY_CANARY_SENTINEL",
    "APIS_FLY_API_TOKEN",
    "LANIUS_NEOTOMA_TOKEN",
    "NEOTOMA_AAUTH_PRIVATE_JWK",
    "SSH_AUTH_SOCK",
    "GIT_CONFIG_GLOBAL",
    "XDG_CONFIG_HOME",
    "APIS_DISPATCH_TIMEOUT",  # a daemon setting: allowed on the Mac, not on the runner
)


class TestRunnerChildEnvironment:
    def _ambient(self):
        env = {name: f"value-of-{name.lower()}" for name in FORBIDDEN_NAMES}
        env.update({"PATH": "/usr/bin", "LANG": "C.UTF-8", "HOME": "/root"})
        return env

    def test_forbidden_names_never_reach_the_child(self):
        child = allow.runner_child_environment(
            self._ambient(), {"GITHUB_TOKEN": "ghs_job", "GH_TOKEN": "ghs_job"},
            overrides={"HOME": "/dev/shm/h"},
        )  # fmt: skip
        for name in FORBIDDEN_NAMES:
            assert name not in child, name
        for value in self._ambient().values():
            if value.startswith("value-of-"):
                assert value not in child.values()
        assert child["GITHUB_TOKEN"] == "ghs_job"
        assert child["HOME"] == "/dev/shm/h"
        assert child["PATH"] == "/usr/bin"

    def test_a_forbidden_credential_cannot_be_declared_for_the_child(self):
        for name in ("NEOTOMA_BEARER_TOKEN", "ATELES_AGENT_PAT", "LANIUS_NEOTOMA_TOKEN",
                     "NEOTOMA_AAUTH_PRIVATE_JWK"):  # fmt: skip
            with pytest.raises(ValueError, match=name):
                allow.runner_child_environment({}, {name: "x"})

    def test_overrides_must_be_on_the_subset(self):
        with pytest.raises(ValueError):
            allow.runner_child_environment({}, {}, overrides={"NEOTOMA_BEARER_TOKEN": "x"})

    def test_the_subset_never_widens_the_shared_allowlist(self):
        for name in allow.RUNNER_ENVIRONMENT_NAMES:
            assert allow.is_allowed_environment_name(name), name
        assert allow.RUNNER_CHILD_CREDENTIAL_NAMES == {
            "GITHUB_TOKEN", "GH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
        }  # fmt: skip


# ── run_job.py ───────────────────────────────────────────────────────────────


def _write_job(job_dir: Path, *, secrets: dict[str, str], spec: dict | None = None,
               argv: list[str] | None = None) -> None:  # fmt: skip
    (job_dir / "secrets").mkdir(parents=True)
    base = {
        "run_id": "fly-test-1",
        "role": "lanius",
        "provider": "claude",
        "repository": "owner/repo",
        "launch_contract": run_job.MIN_LAUNCH_CONTRACT,
        "timeout_seconds": 30,
        "credential_names": sorted(secrets),
        "child_credential_names": [n for n in ("GITHUB_TOKEN", "GH_TOKEN") if n in secrets],
        "neotoma_token_name": "LANIUS_NEOTOMA_TOKEN" if "LANIUS_NEOTOMA_TOKEN" in secrets else "",
        "neotoma_jwk_name": (
            "NEOTOMA_AAUTH_PRIVATE_JWK" if "NEOTOMA_AAUTH_PRIVATE_JWK" in secrets else ""
        ),
        "neotoma_base_url": "https://neotoma.example.test",
        "probe_env_names": ["PAVO_AGENT_PAT", "ATELES_FLY_CANARY_SENTINEL"],
        "probe_paths": [],
        "child_user": "",
    }
    base.update(spec or {})
    (job_dir / "job.json").write_text(json.dumps(base))
    (job_dir / "argv.json").write_text(json.dumps(argv or ["claude", "--print"]))
    (job_dir / "stdin").write_bytes(b"the task")
    for name, value in secrets.items():
        (job_dir / "secrets" / name).write_text(value)


_ABSENT = object()


def _older_job(job_dir: Path, contract, **spec) -> None:
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"})
    written = json.loads((job_dir / "job.json").read_text())
    written.update(spec)
    if contract is _ABSENT:
        del written["launch_contract"]
    else:
        written["launch_contract"] = contract
    (job_dir / "job.json").write_text(json.dumps(written))


@pytest.mark.parametrize("contract", [_ABSENT, None, 0, -1, "1", True, 1.0])
def test_a_job_from_an_older_launcher_is_refused_before_any_credential_is_read(tmp_path, contract):
    job_dir = tmp_path / "job"
    # A credential that was never shipped: reading credentials first would
    # raise about that file instead.
    _older_job(job_dir, contract, credential_names=["NOT_SHIPPED"])
    with pytest.raises(run_job.JobError, match="older than this runner accepts"):
        run_job.load_job(job_dir)


def test_a_newer_launcher_is_accepted(tmp_path):
    job_dir = tmp_path / "job"
    _older_job(job_dir, run_job.MIN_LAUNCH_CONTRACT + 1)
    assert run_job.load_job(job_dir).run_id == "fly-test-1"


def test_a_refused_older_job_runs_nothing_writes_no_record_and_leaves_no_files(tmp_path):
    job_dir = tmp_path / "job"
    _older_job(job_dir, _ABSENT)
    rc = run_job.main(
        job_dir, writer=lambda *a, **k: pytest.fail("no record for a refused job"),
        runner=lambda *a, **k: pytest.fail("the CLI must not run"),
        hard_exit=lambda code: None,  # a failure stays a failure, not a dead test process
    )  # fmt: skip
    assert rc == run_job.EXIT_JOB_INVALID
    assert not job_dir.exists()


def _test_jwk() -> dict:
    from cryptography.hazmat.primitives.asymmetric import ec

    from lib.daemon_runtime.aauth_httpsig import _b64url_nopad

    key = ec.generate_private_key(ec.SECP256R1())
    nums = key.private_numbers()
    return {
        "kty": "EC", "crv": "P-256",
        "x": _b64url_nopad(nums.public_numbers.x.to_bytes(32, "big")),
        "y": _b64url_nopad(nums.public_numbers.y.to_bytes(32, "big")),
        "d": _b64url_nopad(nums.private_value.to_bytes(32, "big")),
        "sub": "lanius@ateles-swarm",
    }  # fmt: skip


@pytest.fixture(autouse=True)
def _probe_paths_in_tmp(monkeypatch, tmp_path):
    """Probe synthetic paths, never the test host's real credential files."""
    monkeypatch.setattr(
        run_job, "probe_paths_default",
        lambda: (str(tmp_path / "operator.env"), str(tmp_path / "age-keys.txt")),
    )  # fmt: skip
    # Every run carries its whole-entrypoint deadline, as Apis sets it.
    monkeypatch.setenv(run_job.DEADLINE_ENV, _deadline_in(600))


def _deadline_in(seconds: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(time.time() + seconds, tz=timezone.utc).isoformat()


class TestRunJob:
    def test_key_only_child_has_no_neotoma_mcp_and_probes_unshipped_role_token(
            self, tmp_path):
        token_name = "LANIUS_NEOTOMA_TOKEN"
        shared_bearer = "synthetic-shared-bearer"
        job_dir = tmp_path / "job"
        _write_job(
            job_dir,
            secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": json.dumps(_test_jwk())},
            spec={"probe_env_names": [token_name]},
            argv=["claude", "--print", "--mcp-config", run_job.MCP_CONFIG_PLACEHOLDER,
                  "--other"],
        )  # fmt: skip
        job = run_job.load_job(job_dir)
        child_home = tmp_path / "child-home"
        child_home.mkdir()
        argv, child_env = run_job.prepare_child(
            job, child_home,
            {"PATH": "/usr/bin", "NEOTOMA_BEARER_TOKEN": shared_bearer,
             token_name: shared_bearer},
        )  # fmt: skip
        assert argv == ["claude", "--print", "--other"]
        assert token_name not in child_env
        assert "NEOTOMA_BEARER_TOKEN" not in child_env
        assert all(shared_bearer not in arg for arg in argv)
        assert shared_bearer not in child_env.values()

        report = run_job.credential_probe(
            job, child_env, job_dir=tmp_path / "removed-job",
            own_env={token_name: shared_bearer},
        )
        assert report["env"][token_name] == "present"
        assert token_name in report["present"]
        assert report["ok"] is False

    def test_a_readable_secret_path_fails_the_probe(self, tmp_path, monkeypatch):
        for name in run_job.DEFAULT_PROBE_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        (tmp_path / "operator.env").write_text("SYNTHETIC=1\n")
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"})
        stored = {}
        rc = run_job.main(
            job_dir, writer=lambda b, a, r: stored.setdefault("r", r) is not None,
            runner=lambda *a, **k: pytest.fail("the CLI must not run"),
        )  # fmt: skip
        assert rc == run_job.EXIT_PROBE_FAILED
        assert str(tmp_path / "operator.env") in stored["r"]["refused"]

    def test_end_to_end_with_bearer_identity(self, tmp_path, monkeypatch):
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={
            "GITHUB_TOKEN": "ghs_jobtoken_value_123", "GH_TOKEN": "ghs_jobtoken_value_123",
            "LANIUS_NEOTOMA_TOKEN": "role-own-neotoma-token-xyz",
        }, argv=["claude", "--print", "--mcp-config", run_job.MCP_CONFIG_PLACEHOLDER])  # fmt: skip
        monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "shared-bearer-canary")
        monkeypatch.setenv("PAVO_AGENT_PAT", "pavo-pat-canary")
        seen = {}

        def fake_runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
            seen["argv"], seen["env"], seen["stdin"] = argv, env, stdin
            seen["job_dir_exists"] = job_dir.exists()
            cfg = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())
            seen["mcp_auth"] = cfg["mcpServers"]["mcpsrv_neotoma"]["headers"]["Authorization"]
            out = b"leaked ghs_jobtoken_value_123 here\nGATE_INHERITANCE: clear\n"
            return 0, out, b"", False

        stored = {}

        def fake_writer(base_url, auth, record):
            stored["record"] = record
            stored["headers"] = auth(f"{base_url}/store", b"{}")
            return True

        # Running as a non-root test user, the environment probe still fails
        # because NEOTOMA_BEARER_TOKEN is in THIS process's environment.
        rc = run_job.main(job_dir, writer=fake_writer, runner=fake_runner)
        assert rc == run_job.EXIT_PROBE_FAILED
        assert "NEOTOMA_BEARER_TOKEN" in stored["record"]["refused"]
        assert "PAVO_AGENT_PAT" in stored["record"]["refused"]
        assert "argv" not in seen  # the CLI never ran
        assert not job_dir.exists()

        # Clean runner process environment: the CLI runs.
        monkeypatch.delenv("NEOTOMA_BEARER_TOKEN")
        monkeypatch.delenv("PAVO_AGENT_PAT")
        _write_job(job_dir, secrets={
            "GITHUB_TOKEN": "ghs_jobtoken_value_123", "GH_TOKEN": "ghs_jobtoken_value_123",
            "LANIUS_NEOTOMA_TOKEN": "role-own-neotoma-token-xyz",
        }, argv=["claude", "--print", "--mcp-config", run_job.MCP_CONFIG_PLACEHOLDER])  # fmt: skip
        rc = run_job.main(job_dir, writer=fake_writer, runner=fake_runner)
        record = stored["record"]
        assert rc == 0, record["refused"]
        assert seen["job_dir_exists"] is False
        assert seen["stdin"] == b"the task"
        assert seen["env"]["GITHUB_TOKEN"] == "ghs_jobtoken_value_123"
        assert "LANIUS_NEOTOMA_TOKEN" not in seen["env"]
        assert seen["mcp_auth"] == "Bearer role-own-neotoma-token-xyz"
        assert "ghs_jobtoken_value_123" not in record["stdout"]
        assert "[redacted:" in record["stdout"]
        assert record["stdout"].rstrip().endswith("GATE_INHERITANCE: clear")
        assert record["probe_ok"] is True and record["exit_code"] == 0
        probe = json.loads(record["probe_report"])
        assert probe["env"]["NEOTOMA_BEARER_TOKEN"] == "absent"
        assert probe["env"]["ATELES_AGENT_PAT"] == "absent"
        assert probe["env"]["ATELES_FLY_CANARY_SENTINEL"] == "absent"
        assert probe["undeclared_child_env_names"] == []
        assert "role-own-neotoma-token-xyz" not in record["probe_report"]
        assert stored["headers"] == {"Authorization": "Bearer role-own-neotoma-token-xyz"}

    def test_aauth_key_signs_the_record_and_never_reaches_the_child(self, tmp_path, monkeypatch):
        pytest.importorskip("cryptography")
        pytest.importorskip("jwt")
        for name in run_job.DEFAULT_PROBE_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        jwk = _test_jwk()
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": json.dumps(jwk)},
                   argv=["claude", "--print", "--mcp-config", run_job.MCP_CONFIG_PLACEHOLDER,
                         "--other"])  # fmt: skip
        seen, stored = {}, {}

        def fake_runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
            seen["argv"], seen["env"] = argv, env
            return 0, f"echo {jwk['d']}".encode(), b"", False

        def fake_writer(base_url, auth, record):
            stored["record"] = record
            stored["headers"] = auth(f"{base_url}/store", b'{"a":1}')
            return True

        assert run_job.main(job_dir, writer=fake_writer, runner=fake_runner) == 0
        # No own bearer: no MCP server, and no shared bearer in its place.
        assert "--mcp-config" not in seen["argv"] and "--other" in seen["argv"]
        assert "NEOTOMA_AAUTH_PRIVATE_JWK" not in seen["env"]
        assert not any(jwk["d"] in v for v in seen["env"].values())
        assert jwk["d"] not in stored["record"]["stdout"]
        headers = {k.lower(): v for k, v in stored["headers"].items()}
        assert "authorization" not in headers
        assert headers["signature"].startswith("aasig=:")
        assert "signature-key" in headers

    def test_a_403_on_the_record_exits_92_and_another_failure_exits_95(self, tmp_path,
                                                                        monkeypatch):
        pytest.importorskip("cryptography")
        pytest.importorskip("jwt")
        for name in run_job.DEFAULT_PROBE_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        jwk = _test_jwk()

        def run(status):
            job_dir = tmp_path / f"job{status}"
            _write_job(job_dir, secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": json.dumps(jwk)})

            def writer(base_url, auth, record):
                run_job._last_refusal["status"] = status
                return False

            return run_job.main(job_dir, writer=writer,
                                runner=lambda *a, **k: (0, b"", b"", False))

        assert run(403) == run_job.EXIT_RECORD_REFUSED
        assert run(None) == run_job.EXIT_RECORD_FAILED

    def test_a_key_for_another_role_is_refused(self, tmp_path, monkeypatch):
        pytest.importorskip("cryptography")
        for name in run_job.DEFAULT_PROBE_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        jwk = dict(_test_jwk(), sub="pavo@ateles-swarm")
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": json.dumps(jwk)})
        rc = run_job.main(
            job_dir, writer=lambda *a: True,
            runner=lambda *a, **k: (0, b"", b"", False),
        )  # fmt: skip
        assert rc == run_job.EXIT_RECORD_FAILED

    def test_a_job_without_its_own_identity_is_refused_and_deleted(self, tmp_path):
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"GITHUB_TOKEN": "fixture-gh-value"})
        rc = run_job.main(job_dir, writer=lambda *a: True, runner=None)
        assert rc == run_job.EXIT_JOB_INVALID
        assert not job_dir.exists()

    def test_a_job_cannot_hand_the_shared_bearer_to_the_child(self, tmp_path):
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={
            "NEOTOMA_BEARER_TOKEN": "shared", "LANIUS_NEOTOMA_TOKEN": "own-token-123",
        }, spec={"child_credential_names": ["NEOTOMA_BEARER_TOKEN"]})  # fmt: skip
        with pytest.raises(run_job.JobError, match="NEOTOMA_BEARER_TOKEN"):
            run_job.load_job(job_dir)

    def test_hard_timeout_kills_the_cli(self, tmp_path):
        rc, out, err, timed_out = run_job.run_cli(
            [sys.executable, "-c", "import time; print('x', flush=True); time.sleep(30)"],
            {"PATH": os.environ.get("PATH", "")}, None, 1, str(tmp_path),
        )  # fmt: skip
        assert timed_out and rc == run_job.EXIT_TIMEOUT
        assert b"timed out" in err

    def test_stdout_cap_keeps_the_tail(self):
        data = b"a" * (run_job.STDOUT_CAP_BYTES + 10) + b"\nVERDICT"
        text, truncated = run_job.cap_stdout(data)
        assert truncated and text.endswith("VERDICT")
        assert len(text.encode()) == run_job.STDOUT_CAP_BYTES


# ── Neotoma signing proxy for a key-only Claude job (slice 3c) ───────────────


class _FakeProxyModule:
    """Stands in for neotoma_proxy: records construction, start and stop."""

    def __init__(self, health=None, port=43210):
        self.health, self.port = health, port
        self.constructed, self.stopped, self.signs, self.allowed_tools = [], [], [], []
        self.allow_all_tools, self.run_ids = [], []
        module = self

        class Proxy:
            def __init__(self, upstream_base, sign, *, allowed_peer_uid=None, **kw):
                module.constructed.append((upstream_base, allowed_peer_uid))
                module.signs.append(sign)
                module.allowed_tools.append(kw.get("allowed_tools"))
                module.allow_all_tools.append(kw.get("allow_all_tools"))
                module.run_ids.append(kw.get("run_id"))

            def start(self):
                return module.port

            def stop(self):
                module.stopped.append(True)

        self.NeotomaSigningProxy = Proxy

    def health_check(self, upstream_base, sign):
        return self.health


_PROXY_ARGV = ["claude", "--print", "--mcp-config", run_job.MCP_CONFIG_PLACEHOLDER, "--other"]


@pytest.fixture
def proxy_job(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    pytest.importorskip("jwt")
    for name in run_job.DEFAULT_PROBE_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    job_dir = tmp_path / "job"
    _write_job(job_dir, secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": json.dumps(_test_jwk())},
               spec={"neotoma_mcp": "proxy"}, argv=list(_PROXY_ARGV))  # fmt: skip
    return job_dir


# The test process's own uid stands in for the child's (so the CLI's HOME can
# be chowned to it without root); the "parent" is then reported as another uid.
_CHILD_IDENT = (os.getuid(), os.getgid())


def _use_proxy(monkeypatch, module, *, ident=_CHILD_IDENT, parent_euid=None):
    monkeypatch.setattr(run_job, "_neotoma_proxy", lambda: module)
    monkeypatch.setattr(run_job, "child_identity", lambda name: ident)
    if parent_euid is None:
        parent_euid = _CHILD_IDENT[0] + 1
    monkeypatch.setattr(run_job, "_parent_euid", lambda: parent_euid)


_UPSTREAM_MCP_REPLY = b'{"jsonrpc":"2.0","id":7,"result":{"tools":[{"name":"store"}]}}'


def _loopback_tls_cert(tmp_path: Path) -> tuple[Path, Path]:
    """A self-signed certificate for 127.0.0.1, so the stand-in upstream can
    serve the https origin the proxy insists on."""
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName(
            [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )  # fmt: skip
    cert_path, key_path = tmp_path / "upstream.crt", tmp_path / "upstream.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))  # fmt: skip
    return cert_path, key_path


def _start_stand_in_neotoma(cert_path: Path, key_path: Path):
    """A loopback https server that records every request and answers like an
    admitting Neotoma: /session admits the key, POST /mcp returns a fixed MCP
    reply. Returns ``(server, port, requests)``."""
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    requests: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            return

        def _answer(self, status, body=b"", headers=None):
            self.send_response(status)
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _record(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            requests.append({"method": self.command, "path": self.path, "body": body,
                             "headers": {k.lower(): v for k, v in self.headers.items()}})  # fmt: skip
            return body

        def do_GET(self):
            self._record()
            if self.path == "/session":
                return self._answer(200, b'{"aauth":{"admitted":true}}',
                                    {"content-type": "application/json"})  # fmt: skip
            self._answer(404)

        def do_POST(self):
            self._record()
            if self.path != "/mcp":
                return self._answer(404)
            self._answer(200, _UPSTREAM_MCP_REPLY,
                         {"content-type": "application/json", "mcp-session-id": "sess-1"})  # fmt: skip

        def do_DELETE(self):
            self._record()
            self._answer(200)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert_path), str(key_path))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, server.server_address[1], requests


def _assert_role_signed(request: dict, jwk: dict, authority: str) -> None:
    """Verify the request's AAuth signature against the role's public key and
    that its agent token names the role."""
    import base64
    import hashlib

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    from lib.daemon_runtime import aauth_httpsig as httpsig

    headers, body = request["headers"], request["body"]
    assert headers["content-digest"] == (
        "sha-256=:" + base64.b64encode(hashlib.sha256(body).digest()).decode() + ":")
    sig_params = headers["signature-input"].split("=", 1)[1]
    components = [c.strip('"') for c in sig_params[1:sig_params.index(")")].split()]
    values = {"@method": request["method"], "@authority": authority, "@path": request["path"]}
    lines = [f'"{c}": {values[c] if c in values else headers[c]}' for c in components]
    lines.append(f'"@signature-params": {sig_params}')
    raw = base64.b64decode(headers["signature"].split("=:", 1)[1].rstrip(":"))
    public = ec.EllipticCurvePublicNumbers(
        httpsig._b64url_to_int(jwk["x"]), httpsig._b64url_to_int(jwk["y"]), ec.SECP256R1(),
    ).public_key()  # fmt: skip
    public.verify(encode_dss_signature(int.from_bytes(raw[:32], "big"),
                                       int.from_bytes(raw[32:], "big")),
                  "\n".join(lines).encode(), ec.ECDSA(hashes.SHA256()))  # fmt: skip
    token = headers["signature-key"].split('jwt="', 1)[1].rstrip('"')
    claims_b64 = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(claims_b64 + "=" * (-len(claims_b64) % 4)))
    assert claims["sub"] == "lanius@ateles-swarm"


class TestNeotomaProxyJob:
    @pytest.mark.parametrize("grant,expected", [
        (["retrieve_entities", "store"], ("retrieve_entities", "store")),
        ("tools_only", None),
        ("all", None),
    ])
    def test_job_grant_is_carried_to_proxy_constructor(self, tmp_path, monkeypatch, grant, expected):
        job_dir = tmp_path / "job"
        spec = {"neotoma_mcp": "proxy", "provider": "codex"}
        spec["neotoma_tool_allowlist"] = grant
        _write_job(job_dir, secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": "synthetic-key"}, spec=spec)
        job = run_job.load_job(job_dir)
        module = _FakeProxyModule()
        _use_proxy(monkeypatch, module)
        monkeypatch.setattr(run_job, "_role_signer", lambda job: type(
            "Signer", (), {"sign_headers": lambda self, **kw: {}})())
        proxy, port, problem = run_job.start_neotoma_proxy(job, _CHILD_IDENT)
        assert problem == "" and port == module.port and proxy is not None
        assert module.allowed_tools == [expected]
        assert module.allow_all_tools == [grant in ("all", "tools_only")]
        proxy.stop()

    def test_codex_proxy_job_without_grant_is_refused_before_proxy_start(self, tmp_path, monkeypatch):
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": "synthetic-key"},
                   spec={"neotoma_mcp": "proxy", "provider": "codex"})
        starts = []
        monkeypatch.setattr(run_job, "_neotoma_proxy", lambda: starts.append(True))
        with pytest.raises(run_job.JobError, match="explicit tool grant"):
            run_job.load_job(job_dir)
        assert starts == []

    def test_claude_proxy_job_without_grant_keeps_whole_server_access(self, proxy_job, monkeypatch):
        job = run_job.load_job(proxy_job)
        module = _FakeProxyModule()
        _use_proxy(monkeypatch, module)
        monkeypatch.setattr(run_job, "_role_signer", lambda job: type(
            "Signer", (), {"sign_headers": lambda self, **kw: {}})())
        proxy, port, problem = run_job.start_neotoma_proxy(job, _CHILD_IDENT)
        assert problem == "" and port == module.port and proxy is not None
        assert module.allowed_tools == [None]
        assert module.allow_all_tools == [True]
        proxy.stop()

    def test_proxy_is_given_the_jobs_run_id(self, proxy_job, monkeypatch):
        job = run_job.load_job(proxy_job)
        module = _FakeProxyModule()
        _use_proxy(monkeypatch, module)
        monkeypatch.setattr(run_job, "_role_signer", lambda job: type(
            "Signer", (), {"sign_headers": lambda self, **kw: {}})())
        proxy, _, problem = run_job.start_neotoma_proxy(job, _CHILD_IDENT)
        assert problem == "" and job.run_id
        assert module.run_ids == [job.run_id]
        proxy.stop()

    @pytest.mark.parametrize("grant", [None, "ALL", {}, {"all": True}, 1])
    def test_codex_proxy_job_rejects_malformed_whole_server_marker(self, tmp_path, grant):
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": "synthetic-key"},
                   spec={"neotoma_mcp": "proxy", "provider": "codex",
                         "neotoma_tool_allowlist": grant})
        with pytest.raises(run_job.JobError, match="neotoma_tool_allowlist"):
            run_job.load_job(job_dir)

    def test_a_request_through_the_configured_url_reaches_neotoma_role_signed(
            self, tmp_path, monkeypatch):
        """The job's own proxy start and CLI config, end to end: a request sent
        to the URL the job wrote for the CLI reaches Neotoma signed with the
        role's key, carries no bearer, and the CLI gets Neotoma's answer.
        Faked: only the Claude CLI and the separate-uid switch."""
        import http.client
        import ssl
        from urllib.parse import urlsplit

        pytest.importorskip("cryptography")
        pytest.importorskip("jwt")
        if not Path("/proc/net/tcp").exists():
            pytest.skip("the proxy's peer-uid check reads /proc/net/tcp")
        for name in run_job.DEFAULT_PROBE_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        cert_path, key_path = _loopback_tls_cert(tmp_path)
        server, upstream_port, upstream_seen = _start_stand_in_neotoma(cert_path, key_path)
        # The proxy's https client trusts the stand-in's certificate.
        trusting = ssl.create_default_context(cafile=str(cert_path))
        monkeypatch.setattr(ssl, "_create_default_https_context", lambda *a, **k: trusting)
        jwk = _test_jwk()
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": json.dumps(jwk)},
                   spec={"neotoma_mcp": "proxy",
                         "neotoma_base_url": f"https://127.0.0.1:{upstream_port}"},
                   argv=list(_PROXY_ARGV))  # fmt: skip
        # The real proxy module; the test's own uid is the allowed peer.
        monkeypatch.setattr(run_job, "child_identity", lambda name: _CHILD_IDENT)
        monkeypatch.setattr(run_job, "_parent_euid", lambda: _CHILD_IDENT[0] + 1)
        cli_request = b'{"jsonrpc":"2.0","id":7,"method":"tools/list"}'
        seen, stored = {}, {}

        def fake_cli(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
            cfg = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())
            server_cfg = cfg["mcpServers"]["mcpsrv_neotoma"]
            seen["cfg"] = server_cfg
            url = urlsplit(server_cfg["url"])
            conn = http.client.HTTPConnection(url.hostname, url.port, timeout=10)
            try:
                conn.request("POST", url.path, body=cli_request,
                             headers={"content-type": "application/json",
                                      "accept": "application/json, text/event-stream",
                                      **server_cfg.get("headers", {})})  # fmt: skip
                resp = conn.getresponse()
                seen["status"], seen["body"] = resp.status, resp.read()
            except OSError as exc:  # a CLI that cannot reach its server
                seen["status"], seen["body"] = type(exc).__name__, b""
            finally:
                conn.close()
            return 0, b"ok", b"", False

        try:
            rc = run_job.main(job_dir, writer=lambda b, a, r: stored.setdefault("r", r) is not None,
                              runner=fake_cli, hard_exit=lambda code: None)  # fmt: skip
        finally:
            server.shutdown()
            server.server_close()
        assert rc == 0, stored["r"]["refused"]
        assert "headers" not in seen["cfg"]
        # The caller gets the upstream's answer, relayed by the proxy.
        assert seen["status"] == 200
        assert seen["body"] == _UPSTREAM_MCP_REPLY
        # The upstream saw the CLI's request, role-signed, with no bearer.
        relayed = [r for r in upstream_seen if r["method"] == "POST" and r["body"] == cli_request]
        assert len(relayed) == 1, [(r["method"], r["path"]) for r in upstream_seen]
        request = relayed[0]
        assert request["path"] == "/mcp"
        assert "authorization" not in request["headers"]
        assert not any("bearer" in v.lower() for v in request["headers"].values())
        _assert_role_signed(request, jwk, f"127.0.0.1:{upstream_port}")

    def test_neotoma_mcp_must_be_empty_or_proxy(self, tmp_path):
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": json.dumps(_test_jwk())},
                   spec={"neotoma_mcp": "bearer"})  # fmt: skip
        with pytest.raises(run_job.JobError, match="neotoma_mcp"):
            run_job.load_job(job_dir)

    def test_proxy_needs_the_role_key(self, tmp_path):
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"},
                   spec={"neotoma_mcp": "proxy"})  # fmt: skip
        with pytest.raises(run_job.JobError, match="AAuth key"):
            run_job.load_job(job_dir)

    def test_healthy_proxy_is_the_clis_mcp_server_with_no_credential(
            self, proxy_job, monkeypatch):
        module = _FakeProxyModule()
        _use_proxy(monkeypatch, module)
        seen, stored = {}, {}

        def fake_runner(argv, env, stdin, timeout, cwd, ident=None, collect_by=None):
            path = Path(argv[argv.index("--mcp-config") + 1])
            seen["mode"] = stat.S_IMODE(path.stat().st_mode)
            seen["cfg"] = json.loads(path.read_text())
            seen["stopped_before_cli_ended"] = list(module.stopped)
            return 0, b"ok", b"", False

        rc = run_job.main(proxy_job, writer=lambda b, a, r: stored.setdefault("r", r) is not None,
                          runner=fake_runner)  # fmt: skip
        assert rc == 0, stored["r"]["refused"]
        server = seen["cfg"]["mcpServers"]["mcpsrv_neotoma"]
        assert server["url"] == "http://127.0.0.1:43210/mcp"
        assert server["url"].startswith("http://127.0.0.1:")
        assert "headers" not in server
        assert seen["mode"] == 0o600
        assert module.constructed == [("https://neotoma.example.test", _CHILD_IDENT[0])]
        # The proxy's signer signs with the role's key.
        headers = {k.lower(): v for k, v in
                   module.signs[0]("POST", "https://neotoma.example.test/mcp", b"{}",
                                   "application/json").items()}  # fmt: skip
        assert headers["signature"].startswith("aasig=:")
        assert seen["stopped_before_cli_ended"] == []
        assert module.stopped == [True]

    def test_unhealthy_proxy_refuses_and_never_runs_the_cli(self, proxy_job, monkeypatch):
        module = _FakeProxyModule(health="Neotoma /mcp answered 401")
        _use_proxy(monkeypatch, module)
        stored = {}
        rc = run_job.main(
            proxy_job, writer=lambda b, a, r: stored.setdefault("r", r) is not None,
            runner=lambda *a, **k: pytest.fail("the CLI must not run"),
        )  # fmt: skip
        assert rc == run_job.EXIT_NEOTOMA_UNAVAILABLE
        assert stored["r"]["refused"] == "Neotoma proxy not healthy: Neotoma /mcp answered 401"
        assert not proxy_job.exists()
        assert module.stopped == [True]

    def test_a_proxy_that_cannot_be_built_is_a_recorded_refusal(self, proxy_job, monkeypatch):
        module = _FakeProxyModule()

        def refuse(*a, **k):
            raise ValueError("upstream base must be a bare https origin")

        module.NeotomaSigningProxy = refuse
        _use_proxy(monkeypatch, module)
        stored = {}
        rc = run_job.main(
            proxy_job, writer=lambda b, a, r: stored.setdefault("r", r) is not None,
            runner=lambda *a, **k: pytest.fail("the CLI must not run"),
        )  # fmt: skip
        assert rc == run_job.EXIT_NEOTOMA_UNAVAILABLE
        assert stored["r"]["refused"] == "Neotoma proxy not healthy: check failed (ValueError)"

    def test_without_a_separate_child_uid_the_proxy_never_starts(self, proxy_job, monkeypatch):
        module = _FakeProxyModule()
        _use_proxy(monkeypatch, module, ident=None)
        stored = {}
        rc = run_job.main(
            proxy_job, writer=lambda b, a, r: stored.setdefault("r", r) is not None,
            runner=lambda *a, **k: pytest.fail("the CLI must not run"),
        )  # fmt: skip
        assert rc != 0
        assert "the Neotoma proxy needs a separate child uid" in stored["r"]["refused"]
        assert module.constructed == []
        assert not proxy_job.exists()

    @pytest.mark.parametrize("child_uid,parent_euid", [(0, 1000), (1000, 1000)],
                             ids=["child_is_root", "child_is_the_parent"])  # fmt: skip
    def test_a_child_uid_that_is_not_separate_and_unprivileged_is_refused(
            self, proxy_job, monkeypatch, child_uid, parent_euid):
        module = _FakeProxyModule()
        _use_proxy(monkeypatch, module, ident=(child_uid, child_uid), parent_euid=parent_euid)
        monkeypatch.setattr(run_job, "_role_signer",
                            lambda job: pytest.fail("no signer may be built"))  # fmt: skip
        # The record is still written as the role; only the proxy's signer is under test.
        monkeypatch.setattr(run_job, "auth_headers_for", lambda job: lambda url, body: {})
        monkeypatch.setattr(run_job, "_chown_tree", lambda root, ident: None)
        stored = {}
        rc = run_job.main(
            proxy_job, writer=lambda b, a, r: stored.setdefault("r", r) is not None,
            runner=lambda *a, **k: pytest.fail("the CLI must not run"),
            hard_exit=lambda code: None,
        )  # fmt: skip
        assert rc == run_job.EXIT_NEOTOMA_UNAVAILABLE
        assert stored["r"]["refused"] == "the Neotoma proxy needs a separate child uid"
        assert module.constructed == []
        assert module.stopped == []
        assert not proxy_job.exists()

    def test_a_proxy_job_with_no_running_proxy_gets_no_mcp_server(self, proxy_job, tmp_path):
        job = run_job.load_job(proxy_job)
        assert job.neotoma_mcp == "proxy"
        home = tmp_path / "home"
        home.mkdir()
        argv, env = run_job.prepare_child(job, home, {"PATH": "/usr/bin"},
                                          neotoma_proxy_port=None)  # fmt: skip
        assert "--mcp-config" not in argv
        assert run_job.MCP_CONFIG_PLACEHOLDER not in argv
        assert argv == ["claude", "--print", "--other"]
        assert not any(p.name.endswith(".json") and "mcp" in p.name.lower()
                       for p in home.rglob("*"))  # fmt: skip
        for path in home.rglob("*"):
            if path.is_file():
                assert "Bearer" not in path.read_text(errors="ignore"), path
        assert not any("Bearer" in str(v) for v in env.values())

    def test_the_proxy_stops_when_the_run_raises(self, proxy_job, monkeypatch):
        module = _FakeProxyModule()
        _use_proxy(monkeypatch, module)

        def broken_runner(*a, **k):
            raise RuntimeError("cli exploded")

        with pytest.raises(RuntimeError, match="cli exploded"):
            run_job._main(proxy_job, lambda *a: True, broken_runner, time.monotonic(),
                          time.time() + 600, "")  # fmt: skip
        assert module.stopped == [True]

    _CODEX_ARGV = ["codex", "exec", "-c", run_job.MCP_CONFIG_PLACEHOLDER,
                   "-c", "mcp_servers.mcpsrv_neotoma.required=true",
                   "-c", 'mcp_servers.mcpsrv_neotoma.default_tools_approval_mode="prompt"',
                   "--ephemeral", "-"]  # fmt: skip

    def _codex_proxy_job(self, tmp_path):
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"NEOTOMA_AAUTH_PRIVATE_JWK": json.dumps(_test_jwk())},
                   spec={"neotoma_mcp": "proxy", "provider": "codex",
                         "neotoma_tool_allowlist": ["retrieve_entities"]},
                   argv=list(self._CODEX_ARGV))  # fmt: skip
        home = tmp_path / "home"
        home.mkdir()
        return run_job.load_job(job_dir), home

    def test_a_codex_proxy_job_gets_the_loopback_proxy_as_a_config_override(self, tmp_path):
        pytest.importorskip("cryptography")
        job, home = self._codex_proxy_job(tmp_path)
        argv, env = run_job.prepare_child(job, home, {"PATH": "/usr/bin"},
                                          neotoma_proxy_port=48123)  # fmt: skip
        assert argv == ["codex", "exec",
                        "-c", 'mcp_servers.mcpsrv_neotoma.url="http://127.0.0.1:48123/mcp"',
                        *self._CODEX_ARGV[4:]]  # fmt: skip
        assert not any("Bearer" in a or "bearer" in a for a in argv)
        assert not any("Bearer" in str(v) for v in env.values())

    def test_a_codex_proxy_job_with_no_running_proxy_gets_no_neotoma_server(self, tmp_path):
        pytest.importorskip("cryptography")
        job, home = self._codex_proxy_job(tmp_path)
        argv, _ = run_job.prepare_child(job, home, {"PATH": "/usr/bin"},
                                        neotoma_proxy_port=None)  # fmt: skip
        assert argv == ["codex", "exec", "--ephemeral", "-"]

    def test_the_legacy_token_job_still_gets_its_bearer_config(self, tmp_path):
        job_dir = tmp_path / "job"
        _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"},
                   argv=list(_PROXY_ARGV))  # fmt: skip
        job = run_job.load_job(job_dir)
        assert job.neotoma_mcp == ""
        home = tmp_path / "home"
        home.mkdir()
        argv, _ = run_job.prepare_child(job, home, {"PATH": "/usr/bin"})
        cfg = json.loads(Path(argv[argv.index("--mcp-config") + 1]).read_text())
        server = cfg["mcpServers"]["mcpsrv_neotoma"]
        assert server["headers"] == {"Authorization": "Bearer own-token-123"}


# ── Sanitize job output before recording it (round 5) ────────────────────────


def _job_with_secret(secret: str):
    return run_job.Job(
        run_id="r", role="lanius", provider="claude", repository="o/r", timeout_seconds=5,
        origin_cap_bytes=300 * 1024 * 1024,
        argv=["claude"], stdin=None, secrets={"GITHUB_TOKEN": secret},
        child_credential_names=("GITHUB_TOKEN",), neotoma_token_name="",
        neotoma_jwk_name="", neotoma_base_url="https://neotoma.example.test",
    )  # fmt: skip


def _fragments(secret: str, length: int = 8) -> list[str]:
    return [secret[i:i + length] for i in range(len(secret) - length + 1)]


@pytest.mark.parametrize("stream,cap", [("stdout", run_job.STDOUT_CAP_BYTES),
                                        ("stderr", run_job.STDERR_TAIL_BYTES)])  # fmt: skip
def test_a_secret_straddling_the_cap_leaves_no_fragment(stream, cap):
    planted = "fixture-planted-value-0123456789abcdef"
    secret = planted
    job = _job_with_secret(secret)
    # The cap falls inside the secret: its tail half lands in the kept part.
    data = b"x" * 100 + secret.encode() + b"y" * (cap - len(secret) // 2)
    record = run_job.build_record(
        job, exit_code=0, stdout=data if stream == "stdout" else b"",
        stderr=data if stream == "stderr" else b"", wall_ms=1, probe={"ok": True},
        timed_out=False, output_files=[],
    )  # fmt: skip
    kept = record["stdout" if stream == "stdout" else "stderr_tail"]
    assert not any(f in kept for f in _fragments(secret)), "a fragment of the secret survived"


def test_encoded_copies_of_a_secret_are_redacted():
    import base64
    import urllib.parse

    planted = "fixture/planted+value=0123456789"
    secret = planted
    job = _job_with_secret(secret)
    encodings = [
        base64.b64encode(secret.encode()).decode(),
        base64.urlsafe_b64encode(secret.encode()).decode().rstrip("="),
        urllib.parse.quote(secret, safe=""),
        json.dumps(secret)[1:-1],
    ]
    out = ("\n".join(encodings) + "\n" + secret).encode()
    record = run_job.build_record(
        job, exit_code=0, stdout=out, stderr=out, wall_ms=1, probe={"ok": True},
        timed_out=False, refused=f"probe saw {secret}", output_files=[],
    )  # fmt: skip
    for field in ("stdout", "stderr_tail", "refused"):
        assert secret not in record[field]
        for enc in encodings:
            assert enc not in record[field], (field, enc)


@pytest.mark.parametrize("value", [0, -30, 30.0, True, "30", None, 10**9, "NaN"], ids=repr)
def test_a_job_timeout_that_is_not_a_bounded_integer_is_refused(tmp_path, value):
    job_dir = tmp_path / "job"
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"},
               spec={"timeout_seconds": value})  # fmt: skip
    with pytest.raises(run_job.JobError, match="timeout_seconds"):
        run_job.load_job(job_dir)


def test_the_runner_and_executor_agree_on_the_longest_job_timeout():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import fly_runner

    assert run_job.MAX_JOB_TIMEOUT_SECONDS == fly_runner.MAX_JOB_TIMEOUT_SECONDS



# ── The whole-entrypoint deadline (round 14) ────────────────────────────────


@pytest.mark.parametrize("raw", [None, "", "soon", "2030-01-01", "2030-01-01T00:00:00",
                                 "\uff12030-01-01T00:00:00+00:00", "nan", "inf",
                                 "2000-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00"],
                         ids=repr)  # fmt: skip
def test_a_missing_or_malformed_deadline_is_refused(raw):
    with pytest.raises(run_job.JobError, match=run_job.DEADLINE_ENV):
        run_job.parse_deadline(raw, time.time())


def test_a_valid_deadline_is_parsed():
    now = time.time()
    assert abs(run_job.parse_deadline(_deadline_in(60), now) - (now + 60)) < 1


def test_without_a_deadline_nothing_runs(tmp_path, monkeypatch):
    monkeypatch.delenv(run_job.DEADLINE_ENV)
    job_dir = tmp_path / "job"
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"})
    stored, ran = {}, []

    def writer(base_url, auth, record):
        stored.update(record)
        return True

    rc = run_job.main(job_dir, writer=writer, runner=lambda *a, **k: ran.append(a))
    assert rc == run_job.EXIT_JOB_INVALID and ran == []
    assert run_job.DEADLINE_ENV in stored["refused"] and not job_dir.exists()


_DRIVER = """
import fcntl, importlib.util, json, os, sys, time
from pathlib import Path
spec = importlib.util.spec_from_file_location("run_job_entry", sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
m.probe_paths_default = lambda: ()
record_path, mode = Path(sys.argv[3]), sys.argv[4]
marker = record_path.with_name("cleanup-reached")
real_kill = m.kill_job_processes
def kill_and_mark(*a, **k):
    marker.write_text("1")
    return real_kill(*a, **k)
m.kill_job_processes = kill_and_mark
if mode in ("full-output", "output-held"):
    # Fill this process's stdout and stderr pipes (nobody reads them).
    for fd in (1, 2):
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        try:
            while True:
                os.write(fd, b"x" * 4096)
        except BlockingIOError:
            pass
        fcntl.fcntl(fd, fcntl.F_SETFL, flags)
def writer(base_url, auth, record):
    if mode in ("slow-record", "full-output"):
        time.sleep(60)
    if mode == "output-held":
        sys.stdout.write("y" * 1_000_000)  # blocks inside the stdout buffer
        sys.stdout.flush()
    record_path.write_text(json.dumps(record))
    return True
sys.exit(m.entrypoint(Path(sys.argv[2]), writer=writer))
"""

# A CLI that leaves a long-running process behind and exits.
_CLI = """
import subprocess, sys
p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                     start_new_session=True)
open(sys.argv[1], "w").write(str(p.pid))
print("cli started", flush=True)
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    status = Path(f"/proc/{pid}/status")
    if status.exists():
        return "\tZ" not in status.read_text().split("State:", 1)[-1][:6]
    return True


@pytest.mark.parametrize("mode", ["record", "slow-record"])
def test_the_entrypoint_exits_by_its_deadline(tmp_path, mode):
    """A real entrypoint process with a CLI that leaves work running, and
    (slow-record) a record write that never finishes. The entrypoint exits
    by its deadline either way."""
    job_dir = tmp_path / "job"
    pid_file = tmp_path / "descendant.pid"
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"},
               argv=[sys.executable, "-c", _CLI, str(pid_file)])  # fmt: skip
    driver = tmp_path / "driver.py"
    driver.write_text(_DRIVER)
    record = tmp_path / "record.json"
    budget = 4.0
    (tmp_path / "tmp").mkdir()
    child_vars = {"PATH": os.environ["PATH"], "TMPDIR": str(tmp_path / "tmp"),
                  run_job.DEADLINE_ENV: _deadline_in(budget)}  # fmt: skip
    started = time.monotonic()
    entry = subprocess.Popen(
        [sys.executable, str(driver), str(_RUNNER_DIR / "run_job.py"), str(job_dir), str(record), mode],
        env=child_vars, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        rc = entry.wait(timeout=budget + 6)
        elapsed = time.monotonic() - started
        assert elapsed < budget + 2, elapsed  # bounded by the deadline
        if mode == "record":
            data = json.loads(record.read_text())
            assert data["timed_out"] is True and "cli started" in data["stdout"]
            assert rc == run_job.EXIT_TIMEOUT
        else:
            assert rc == run_job.EXIT_DEADLINE and not record.exists()
        descendant = int(pid_file.read_text())
        if sys.platform.startswith("linux"):
            # Linux (the runner's platform): everything the job started is gone.
            for _ in range(40):
                if not _alive(descendant):
                    break
                time.sleep(0.05)
            assert not _alive(descendant)
    finally:
        if entry.poll() is None:
            entry.kill()
            entry.wait()
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), 9)
            except OSError:
                pass


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux process attribute")
def test_calling_main_never_changes_the_callers_process(tmp_path):
    """Only the machine's own entrypoint becomes a reaper of orphans; a
    process that calls ``main`` (a test, a tool) keeps its normal behaviour."""
    import ctypes

    job_dir = tmp_path / "job"
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"})
    run_job.main(job_dir, writer=lambda *a: True, runner=lambda *a, **k: (0, b"", b"", False))
    libc = ctypes.CDLL(None, use_errno=True)
    flag = ctypes.c_int(-1)
    assert libc.prctl(37, ctypes.byref(flag), 0, 0, 0) == 0  # PR_GET_CHILD_SUBREAPER
    assert flag.value == 0



@pytest.mark.parametrize("mode", ["full-output", "output-held"])
def test_the_deadline_exit_never_waits_on_output(tmp_path, mode):
    """A real entrypoint whose stdout and stderr nobody reads, full before
    the deadline (and, output-held, with the main thread inside a write).
    It still runs its cleanup and exits 98 by the deadline plus the
    cleanup tolerance."""
    job_dir = tmp_path / "job"
    pid_file = tmp_path / "descendant.pid"
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"},
               argv=[sys.executable, "-c", _CLI, str(pid_file)])  # fmt: skip
    driver = tmp_path / "driver.py"
    driver.write_text(_DRIVER)
    record = tmp_path / "record.json"
    budget = 3.0
    (tmp_path / "tmp").mkdir()
    child_vars = {"PATH": os.environ["PATH"], "TMPDIR": str(tmp_path / "tmp"),
                  run_job.DEADLINE_ENV: _deadline_in(budget)}  # fmt: skip
    started = time.monotonic()
    entry = subprocess.Popen(
        [sys.executable, str(driver), str(_RUNNER_DIR / "run_job.py"), str(job_dir), str(record),
         mode],
        env=child_vars, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )  # fmt: skip
    try:
        rc = entry.wait(timeout=budget + 8)
        elapsed = time.monotonic() - started
        assert rc == run_job.EXIT_DEADLINE
        assert elapsed < budget + run_job.HARD_EXIT_CLEANUP_SECONDS + 1.5, elapsed
        assert (tmp_path / "cleanup-reached").exists()  # the cleanup ran
        if sys.platform.startswith("linux") and pid_file.exists():
            descendant = int(pid_file.read_text())
            for _ in range(40):
                if not _alive(descendant):
                    break
                time.sleep(0.05)
            assert not _alive(descendant)
    finally:
        if entry.poll() is None:
            entry.kill()
            entry.wait()
        for stream in (entry.stdout, entry.stderr):
            stream.close()
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), 9)
            except OSError:
                pass


def test_a_cleanup_that_never_finishes_does_not_delay_the_exit():
    import threading

    release, exited = threading.Event(), threading.Event()
    codes = []

    def hard_exit(code):
        codes.append(code)
        exited.set()

    started = time.monotonic()
    timer = run_job.arm_hard_deadline(time.time() + 0.1, hard_exit=hard_exit,
                                      kill=lambda: release.wait(30))  # fmt: skip
    try:
        assert exited.wait(0.1 + run_job.HARD_EXIT_CLEANUP_SECONDS + 1.0)
        assert codes == [run_job.EXIT_DEADLINE]
        assert time.monotonic() - started < 0.1 + run_job.HARD_EXIT_CLEANUP_SECONDS + 0.5
    finally:
        release.set()
        timer.cancel()



def _probe():
    evals = _REPO_ROOT / "execution" / "evals" / "fly_runner"
    if str(evals) not in sys.path:
        sys.path.insert(0, str(evals))
    import entrypoint_probe

    return entrypoint_probe


@pytest.mark.parametrize("mode", ["exceptional-exit", "system-exit"])
def test_the_entrypoint_never_leaves_its_exit_to_interpreter_shutdown(tmp_path, mode):
    """A real entrypoint whose run raises (or asks to exit) part way while a
    non-daemon thread waits forever: it cleans up what the job started and
    exits 99 within the cleanup tolerance, instead of waiting on shutdown."""
    trace = _probe().run_entrypoint(mode, tmp_path / "entry", budget=3.0)
    assert trace.condition_reached, trace
    assert trace.exit_code == run_job.EXIT_ABORTED, trace
    assert trace.exit_after_condition <= run_job.HARD_EXIT_CLEANUP_SECONDS + 1.5, trace
    assert trace.cleanup_reached, trace
    assert trace.descendant_alive_before is True, trace
    if sys.platform.startswith("linux"):
        assert trace.descendant_gone_after is True, trace


def test_a_normal_entrypoint_return_also_ends_in_an_explicit_exit(monkeypatch):
    """In-process, with every process-wide effect stubbed: the entrypoint's
    last step is the explicit exit, with the run's own code."""
    codes, cleaned = [], []
    monkeypatch.setattr(run_job, "become_subreaper", lambda: False)
    monkeypatch.setattr(run_job, "_kill_job_group", lambda: cleaned.append("group"))
    monkeypatch.setattr(run_job, "kill_job_processes", lambda: cleaned.append("all"))
    run_job.entrypoint(Path("/nonexistent-job-dir"), hard_exit=codes.append,
                       writer=lambda *a: True)  # fmt: skip
    assert codes == [run_job.EXIT_JOB_INVALID] and cleaned == ["group", "all"]


# A CLI stand-in that reports what it received: the size and digest of its
# stdin, its longest argument, and any system prompt file it was given.
_ECHO_CLI = r"""
import hashlib, json, sys
data = sys.stdin.buffer.read()
args = sys.argv[1:]
out = {"stdin_len": len(data), "stdin_sha": hashlib.sha256(data).hexdigest(),
       "argv_max": max(len(a) for a in sys.argv)}
if "--append-system-prompt-file" in args:
    text = open(args[args.index("--append-system-prompt-file") + 1], encoding="utf-8").read()
    out["system_len"] = len(text)
    out["system_sha"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
print(json.dumps(out))
"""


@pytest.mark.parametrize("provider", ["cursor", "claude"])
def test_a_prompt_over_the_argument_cap_reaches_the_cli_intact(tmp_path, provider):
    """A real entrypoint process: a 250 KB prompt reaches the CLI on stdin,
    and (claude) a 250 KB system prompt reaches it as a file, never as one
    argument (Linux refuses a single argument over 128 KB)."""
    import hashlib

    prompt = ("prompt line é\n" * 20_000).encode("utf-8")  # over 250 KB
    system = "system rule é\n" * 20_000
    argv = [sys.executable, "-c", _ECHO_CLI, "--print"]
    if provider == "claude":
        argv += ["--append-system-prompt-file", run_job.SYSTEM_PROMPT_PLACEHOLDER]
    job_dir = tmp_path / "job"
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"}, argv=argv)
    (job_dir / "stdin").write_bytes(prompt)
    if provider == "claude":
        (job_dir / run_job.SYSTEM_PROMPT_JOB_FILE).write_text(system, encoding="utf-8")
    driver = tmp_path / "driver.py"
    driver.write_text(_DRIVER)
    record = tmp_path / "record.json"
    (tmp_path / "tmp").mkdir()
    child_vars = {"PATH": os.environ["PATH"], "TMPDIR": str(tmp_path / "tmp"),
                  run_job.DEADLINE_ENV: _deadline_in(60)}  # fmt: skip
    entry = subprocess.Popen(
        [sys.executable, str(driver), str(_RUNNER_DIR / "run_job.py"), str(job_dir), str(record),
         "record"],
        env=child_vars, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        assert entry.wait(timeout=60) == 0
    finally:
        if entry.poll() is None:
            entry.kill()
            entry.wait()
    data = json.loads(record.read_text())
    assert data["exit_code"] == 0, data["stderr_tail"]
    seen = json.loads(data["stdout"].strip().splitlines()[-1])
    assert seen["stdin_len"] == len(prompt)
    assert seen["stdin_sha"] == hashlib.sha256(prompt).hexdigest()
    assert seen["argv_max"] < 10_000
    if provider == "claude":
        assert seen["system_len"] == len(system)
        assert seen["system_sha"] == hashlib.sha256(system.encode("utf-8")).hexdigest()


def test_a_system_prompt_placeholder_without_its_file_is_refused(tmp_path):
    job_dir = tmp_path / "job"
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"},
               argv=["claude", "--append-system-prompt-file", run_job.SYSTEM_PROMPT_PLACEHOLDER])
    with pytest.raises(run_job.JobError, match="system prompt"):
        run_job.load_job(job_dir)



# ── Claude's token from the login volume (child only) ───────────────────────

_TOKEN = "sk-ant-oat01-runner-test-token-0123456789"


@pytest.mark.parametrize("content,why", [
    (None, "missing"), (b"", "empty"), (b"  \n", "empty"),
    (b"x" * 5000, "too large"), (b"sk-ant-\x00oops", "not a printable token"),
    (b"sk ant spaced", "not a printable token"),
], ids=["missing", "empty", "blank", "oversized", "control-byte", "inner-space"])
def test_a_bad_token_file_is_refused_without_its_contents(tmp_path, content, why):
    path = tmp_path / "oauth_token"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(run_job.JobError, match=why) as exc:
        run_job.read_token_file(path)
    if content:
        assert content.decode("latin-1").strip() not in str(exc.value) or not content.strip()


def test_a_token_file_that_is_a_link_is_refused(tmp_path):
    (tmp_path / "real").write_text(_TOKEN)
    (tmp_path / "oauth_token").symlink_to(tmp_path / "real")
    with pytest.raises(run_job.JobError):
        run_job.read_token_file(tmp_path / "oauth_token")


def test_a_good_token_file_is_read():
    import tempfile

    with tempfile.NamedTemporaryFile("w", delete=False) as fh:
        fh.write(_TOKEN + "\n")
    try:
        assert run_job.read_token_file(Path(fh.name)) == _TOKEN
    finally:
        os.unlink(fh.name)


def test_the_token_path_must_be_the_login_volume_path(tmp_path):
    job_dir = tmp_path / "job"
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"},
               spec={"claude_token_file": "/etc/shadow",
                     "child_credential_names": ["CLAUDE_CODE_OAUTH_TOKEN"]})  # fmt: skip
    with pytest.raises(run_job.JobError, match="token path"):
        run_job.load_job(job_dir)


def test_a_shipped_claude_token_is_refused_when_the_volume_supplies_it(tmp_path):
    job_dir = tmp_path / "job"
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123",
                                 "CLAUDE_CODE_OAUTH_TOKEN": _TOKEN},
               spec={"claude_token_file": run_job.CLAUDE_TOKEN_FILE,
                     "child_credential_names": ["CLAUDE_CODE_OAUTH_TOKEN"]})  # fmt: skip
    with pytest.raises(run_job.JobError, match="only from the login volume"):
        run_job.load_job(job_dir)


_TOKEN_DRIVER = """
import importlib.util, json, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("run_job_entry", sys.argv[1])
m = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = m
spec.loader.exec_module(m)
m.probe_paths_default = lambda: ()
m.CLAUDE_TOKEN_FILE = sys.argv[4]  # the login volume's path, on this host
record_path = Path(sys.argv[3])
def writer(base_url, auth, record):
    record["entrypoint_env_has_token"] = "CLAUDE_CODE_OAUTH_TOKEN" in os.environ
    record_path.write_text(json.dumps(record))
    return True
m.entrypoint(Path(sys.argv[2]), writer=writer)
"""

_TOKEN_CLI = r"""
import hashlib, json, os
token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
print(json.dumps({"received_sha": hashlib.sha256(token.encode()).hexdigest()}))
print("raw:" + token)
"""


def _run_with_token_file(tmp_path, content):
    import hashlib

    token_file = tmp_path / "volume" / "oauth_token"
    token_file.parent.mkdir()
    if content is not None:
        token_file.write_bytes(content)
        token_file.chmod(0o600)
    job_dir = tmp_path / "job"
    _write_job(job_dir, secrets={"LANIUS_NEOTOMA_TOKEN": "own-token-123"},
               argv=[sys.executable, "-c", _TOKEN_CLI],
               spec={"claude_token_file": str(token_file),
                     "child_credential_names": ["CLAUDE_CODE_OAUTH_TOKEN"]})  # fmt: skip
    driver = tmp_path / "driver.py"
    driver.write_text(_TOKEN_DRIVER)
    record = tmp_path / "record.json"
    (tmp_path / "tmp").mkdir()
    child_vars = {"PATH": os.environ["PATH"], "TMPDIR": str(tmp_path / "tmp"),
                  run_job.DEADLINE_ENV: _deadline_in(60)}  # fmt: skip
    entry = subprocess.Popen(
        [sys.executable, str(driver), str(_RUNNER_DIR / "run_job.py"), str(job_dir), str(record),
         str(token_file)],
        env=child_vars, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )  # fmt: skip
    try:
        out, err = entry.communicate(timeout=60)
    finally:
        if entry.poll() is None:
            entry.kill()
            entry.wait()
    return entry.returncode, out + err, json.loads(record.read_text()), hashlib


def test_the_volume_token_reaches_only_the_child_and_is_scrubbed(tmp_path):
    rc, logs, data, hashlib = _run_with_token_file(tmp_path, (_TOKEN + "\n").encode())
    assert rc == 0 and data["exit_code"] == 0, data["stderr_tail"]
    received = json.loads(data["stdout"].strip().splitlines()[0])
    assert received["received_sha"] == hashlib.sha256(_TOKEN.encode()).hexdigest()  # child got it
    assert data["probe_ok"] is True  # declared: the probe sees no undeclared credential
    assert data["entrypoint_env_has_token"] is False  # never this process's environment
    assert _TOKEN not in json.dumps(data)  # scrubbed from the record
    assert _TOKEN.encode() not in logs  # and from the entrypoint's own output


def test_a_bad_volume_token_is_a_refusal_record_that_runs_nothing(tmp_path):
    rc, logs, data, _ = _run_with_token_file(tmp_path, b"")
    assert rc == run_job.EXIT_JOB_INVALID
    assert "token file" in data["refused"] and data["stdout"] == ""
    assert _TOKEN.encode() not in logs


# ── The record write retries a temporary failure, within the deadline ───────


class _RecordWorld:
    """A fake clock, sleep and opener for ``write_record``."""

    def __init__(self, answers):
        self.now = 1000.0
        self.answers = list(answers)
        self.attempts = 0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def opener(self, req, timeout):
        import urllib.error

        self.attempts += 1
        answer = self.answers.pop(0) if self.answers else 503
        if answer == "timeout":
            raise TimeoutError("timed out")
        if answer >= 400:
            raise urllib.error.HTTPError(req.full_url, answer, "x", {}, None)

        class _Resp:
            status = answer

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        return _Resp()


def _write(world, deadline=None):
    return run_job.write_record(
        "https://neotoma.invalid", lambda url, body: {"Authorization": "Bearer t"},
        {"run_id": "r1", "stdout": "SECRET-RECORD-BODY"}, deadline=deadline,
        clock=world.clock, sleep=world.sleep, opener=world.opener)


def test_record_write_retries_a_503_then_stores(capsys):
    world = _RecordWorld([503, "timeout", 503, 201])
    assert _write(world) is True
    assert world.attempts == 4 and world.sleeps == [2.0, 4.0, 8.0]
    out = capsys.readouterr().out
    assert "HTTP 503" in out and "TimeoutError" in out and "HTTP 201" in out
    assert "SECRET-RECORD-BODY" not in out and "Bearer" not in out


def test_record_write_stops_on_a_403_at_once(capsys):
    world = _RecordWorld([403])
    assert _write(world) is False
    assert world.attempts == 1 and world.sleeps == []
    assert "HTTP 403; refused" in capsys.readouterr().out


def test_a_refused_record_write_logs_the_reason_and_exits_92(capsys):
    import io
    import urllib.error

    class World(_RecordWorld):
        def opener(self, req, timeout):
            self.attempts += 1
            body = io.BytesIO(b'{"error_code": "FORBIDDEN", "message": "agent grant lacks '
                              b'store_structured fly_runner_result", "token": "SECRET-TOKEN"}')
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden",
                                         {"Authorization": "Bearer t"}, body)

    world = World([])
    assert _write(world) is False
    out = capsys.readouterr().out
    assert "HTTP 403; refused" in out
    assert "FORBIDDEN" in out and "lacks store_structured fly_runner_result" in out
    assert "SECRET-TOKEN" not in out and "Bearer" not in out
    assert run_job._last_refusal["status"] == 403
    assert run_job.EXIT_RECORD_REFUSED == 92 and run_job.EXIT_RECORD_REFUSED != run_job.EXIT_RECORD_FAILED


def test_exit_record_refused_matches_the_parent_constant():
    import fly_runner

    assert run_job.EXIT_RECORD_REFUSED == fly_runner.EXIT_RECORD_REFUSED


def test_record_write_gives_up_after_about_three_minutes():
    world = _RecordWorld([])  # 503 forever
    assert _write(world) is False
    assert 170 <= world.now - 1000.0 <= run_job.RECORD_RETRY_SECONDS
    assert world.attempts > 3


def test_record_write_stops_at_its_deadline():
    world = _RecordWorld([])  # 503 forever
    deadline = 1000.0 + 20.0
    assert _write(world, deadline=deadline) is False
    assert world.now <= deadline - run_job.RECORD_DEADLINE_MARGIN_SECONDS
    assert world.attempts >= 2
