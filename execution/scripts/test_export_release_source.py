"""Behavioral tests for the standalone release source export command."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import export_release_source as exporter  # noqa: E402


@pytest.fixture
def source_repo(tmp_path):
    repo = tmp_path / "sample-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "plain.txt").write_text("hello\n")
    (repo / "run.sh").write_text("#!/bin/sh\nexit 0\n")
    (repo / "run.sh").chmod(0o755)
    (repo / "link").symlink_to("plain.txt")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    env = dict(os.environ, GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fixture"], check=True, env=env)
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return repo, sha


def run_export(repo, sha, dest_root):
    return subprocess.run(
        [sys.executable, str(Path(exporter.__file__)), str(repo), sha,
         "--dest-root", str(dest_root)], capture_output=True, text=True
    )


def test_exports_named_commit_with_verified_file_count_and_modes(source_repo, tmp_path):
    repo, sha = source_repo
    result = run_export(repo, sha, tmp_path / "out")
    assert result.returncode == 0, result.stderr
    dest = tmp_path / "out" / f"sample-repo-release-{sha[:8]}-{exporter.date.today():%Y%m%d}" / "source"
    assert result.stdout.splitlines() == [str(dest), sha, "3"]
    assert (dest / "plain.txt").read_text() == "hello\n"
    assert (dest / "link").is_symlink()
    assert os.readlink(dest / "link") == "plain.txt"
    assert (dest / "run.sh").stat().st_mode & 0o111


def test_refuses_short_sha(source_repo, tmp_path):
    repo, sha = source_repo
    result = run_export(repo, sha[:8], tmp_path / "out")
    assert result.returncode != 0
    assert "40" in result.stderr
    assert not (tmp_path / "out").exists()


def test_refuses_non_hex_sha(source_repo, tmp_path):
    repo, _ = source_repo
    result = run_export(repo, "z" * 40, tmp_path / "out")
    assert result.returncode != 0
    assert "hexadecimal" in result.stderr.lower()
    assert not (tmp_path / "out").exists()


def test_refuses_unknown_sha(source_repo, tmp_path):
    repo, _ = source_repo
    result = run_export(repo, "0" * 40, tmp_path / "out")
    assert result.returncode != 0
    assert "commit" in result.stderr.lower()
    assert not (tmp_path / "out").exists()


def test_refuses_annotated_tag_object_without_creating_destination(source_repo, tmp_path):
    repo, _ = source_repo
    env = dict(os.environ, GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
    subprocess.run(["git", "-C", str(repo), "tag", "-am", "release", "v1"], check=True, env=env)
    tag_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "refs/tags/v1"], text=True
    ).strip()
    result = run_export(repo, tag_sha, tmp_path / "out")
    assert result.returncode != 0
    assert "commit" in result.stderr.lower()
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("link_at", ["root", "dated_parent"])
def test_refuses_symlinked_destination_without_writing_target(source_repo, tmp_path, link_at):
    repo, sha = source_repo
    target = tmp_path / "elsewhere"
    target.mkdir()
    root = tmp_path / "out"
    dated_parent = root / f"sample-repo-release-{sha[:8]}-{exporter.date.today():%Y%m%d}"
    if link_at == "root":
        root.symlink_to(target, target_is_directory=True)
    else:
        root.mkdir()
        dated_parent.symlink_to(target, target_is_directory=True)

    result = run_export(repo, sha, root)
    assert result.returncode != 0
    assert "symlink" in result.stderr.lower()
    assert list(target.iterdir()) == []


def test_refuses_existing_destination_without_changing_it(source_repo, tmp_path):
    repo, sha = source_repo
    dest = tmp_path / "out" / f"sample-repo-release-{sha[:8]}-{exporter.date.today():%Y%m%d}" / "source"
    dest.mkdir(parents=True)
    marker = dest / "keep.txt"
    marker.write_text("untouched")
    result = run_export(repo, sha, tmp_path / "out")
    assert result.returncode != 0
    assert "exists" in result.stderr.lower()
    assert marker.read_text() == "untouched"
    assert sorted(p.name for p in dest.iterdir()) == ["keep.txt"]


def test_verification_detects_extra_file(source_repo, tmp_path):
    repo, sha = source_repo
    assert run_export(repo, sha, tmp_path / "out").returncode == 0
    dest = tmp_path / "out" / f"sample-repo-release-{sha[:8]}-{exporter.date.today():%Y%m%d}" / "source"
    (dest / "extra.txt").write_text("extra")
    with pytest.raises(exporter.ExportError, match="extra.txt"):
        exporter.verify_export(repo, sha, dest)


def test_verification_detects_changed_file(source_repo, tmp_path):
    repo, sha = source_repo
    assert run_export(repo, sha, tmp_path / "out").returncode == 0
    dest = tmp_path / "out" / f"sample-repo-release-{sha[:8]}-{exporter.date.today():%Y%m%d}" / "source"
    (dest / "plain.txt").write_text("changed")
    with pytest.raises(exporter.ExportError, match="plain.txt"):
        exporter.verify_export(repo, sha, dest)


def test_verification_detects_changed_symlink_and_executable_bit(source_repo, tmp_path):
    repo, sha = source_repo
    assert run_export(repo, sha, tmp_path / "out").returncode == 0
    dest = tmp_path / "out" / f"sample-repo-release-{sha[:8]}-{exporter.date.today():%Y%m%d}" / "source"
    (dest / "link").unlink()
    (dest / "link").symlink_to("run.sh")
    with pytest.raises(exporter.ExportError, match="link"):
        exporter.verify_export(repo, sha, dest)
    (dest / "link").unlink()
    (dest / "link").symlink_to("plain.txt")
    (dest / "run.sh").chmod(0o644)
    with pytest.raises(exporter.ExportError, match="run.sh"):
        exporter.verify_export(repo, sha, dest)
