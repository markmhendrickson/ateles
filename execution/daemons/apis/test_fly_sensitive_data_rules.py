"""Keep the Fly private-record rules visible and pin existing cleanup behavior."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RUNNER_DIR = ROOT / "deploy" / "fly-runner"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


run_job = _load("fly_sensitive_run_job", RUNNER_DIR / "run_job.py")
repo_delivery = run_job._repo_delivery()


def test_sensitive_data_section_keeps_all_six_rules():
    text = (ROOT / "docs" / "cloud_hosting.md").read_text(encoding="utf-8")
    section = text.split("## Sensitive data on Fly runs\n", 1)[1].split("\n## ", 1)[0]
    headings = [line for line in section.splitlines() if line.startswith("### ")]
    assert headings == [
        "### Masking",
        "### Logs",
        "### Volume",
        "### Providers and regions",
        "### Standing holds",
        "### Stored record bodies in briefs",
    ]
    assert section.count("Enforced today:") == 6


def test_job_files_are_removed_and_failed_removal_is_reported(tmp_path, monkeypatch):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "job.json").write_text("sample")
    assert run_job.delete_job_dir(job_dir) is True
    assert not job_dir.exists()

    job_dir.mkdir()
    monkeypatch.setattr(run_job.shutil, "rmtree", lambda *a, **k: None)
    assert run_job.delete_job_dir(job_dir) is False


def test_delivery_workspace_is_cleared_between_runs(tmp_path):
    root = tmp_path / "work"
    work = repo_delivery.prepare_work(root, run_id="first")
    copy = work.home / "private-copy"
    copy.write_text("sample")

    repo_delivery.remove_work(root)
    assert not copy.exists()

    second = repo_delivery.prepare_work(root, run_id="second")
    assert not copy.exists()
    assert second.home.exists()
    repo_delivery.remove_work(root)


def test_job_secret_is_scrubbed_before_result_is_capped():
    secret = "example-secret-value-1234"
    output = ("prefix " + secret + " suffix").encode()
    text, truncated = run_job.sanitize_and_cap(output, 24, {"example": secret})
    assert secret not in text
    assert truncated is True
