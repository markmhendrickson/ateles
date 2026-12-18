"""Tests for sync_whisper_models.py: the internal-disk copy of the speech models.

Synthetic only: small byte files stand in for models; no download, no network.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import local_whisper as lw  # noqa: E402
import sync_whisper_models as swm  # noqa: E402

DEFAULT = lw.DEFAULT_MODEL_NAME


@pytest.fixture
def folders(tmp_path, monkeypatch):
    """An unmounted-drive link, a source folder, and the internal folder."""
    dangling = tmp_path / "cache-link"
    dangling.symlink_to(tmp_path / "unmounted")
    source = tmp_path / "source"
    source.mkdir()
    internal = tmp_path / "internal"
    monkeypatch.setattr(lw, "INTERNAL_MODEL_DIR", internal)
    monkeypatch.setattr(lw, "MODEL_SEARCH_DIRS", (dangling, internal, source))
    return source, internal


def _run(argv, env=None):
    lines: list[str] = []
    code = swm.main(argv, env=env or {}, out=lines.append)
    return code, lines


def test_copies_the_models_from_the_first_source_with_a_size_check(folders):
    source, internal = folders
    (source / DEFAULT).write_bytes(b"m" * 100)
    (source / "ggml-medium.bin").write_bytes(b"d" * 40)

    code, lines = _run([])

    assert code == 0
    assert (internal / DEFAULT).read_bytes() == b"m" * 100
    assert (internal / "ggml-medium.bin").read_bytes() == b"d" * 40
    assert not (internal / "ggml-small.bin").exists()  # absent in every source
    assert f"copied: {DEFAULT} (100 bytes)" in lines
    # No temporary file is left behind.
    assert sorted(p.name for p in internal.iterdir()) == sorted([DEFAULT, "ggml-medium.bin"])
    # Output names files and sizes only, never a folder.
    assert not any(str(source) in line or str(internal) in line for line in lines)


def test_named_model_is_copied_too(folders):
    source, internal = folders
    (source / DEFAULT).write_bytes(b"m" * 10)
    (source / "ggml-synthetic.bin").write_bytes(b"s" * 5)
    code, _ = _run([], env={lw.MODEL_NAME_ENV_VAR: "ggml-synthetic.bin"})
    assert code == 0
    assert (internal / "ggml-synthetic.bin").read_bytes() == b"s" * 5


def test_a_short_copy_is_discarded_not_kept(folders, monkeypatch):
    source, internal = folders
    (source / DEFAULT).write_bytes(b"m" * 100)

    def short_copy(fin, fout, _chunk):
        fout.write(fin.read(10))

    monkeypatch.setattr(swm.shutil, "copyfileobj", short_copy)
    code, lines = _run([])
    assert code == 1
    assert not (internal / DEFAULT).exists()
    assert list(internal.iterdir()) == []
    assert any(line.startswith(f"copy failed: {DEFAULT}") for line in lines)


def test_skips_a_file_already_present_with_the_same_size(folders, monkeypatch):
    source, internal = folders
    (source / DEFAULT).write_bytes(b"m" * 100)
    internal.mkdir()
    (internal / DEFAULT).write_bytes(b"k" * 100)

    def no_copy(*_a, **_k):
        raise AssertionError("an equal file must not be copied again")

    monkeypatch.setattr(swm, "_copy_into_place", no_copy)
    code, lines = _run([])
    assert code == 0
    assert (internal / DEFAULT).read_bytes() == b"k" * 100
    assert f"already present: {DEFAULT} (100 bytes)" in lines


def test_never_overwrites_a_present_file_of_another_size(folders):
    source, internal = folders
    (source / DEFAULT).write_bytes(b"m" * 100)
    internal.mkdir()
    (internal / DEFAULT).write_bytes(b"k" * 7)
    code, lines = _run([])
    assert (internal / DEFAULT).read_bytes() == b"k" * 7
    assert any(line.startswith(f"left as is: {DEFAULT}") for line in lines)
    assert code == 0  # the required model is present, if not recopied


def test_a_file_appearing_during_the_copy_is_not_overwritten(folders, monkeypatch):
    source, internal = folders
    (source / DEFAULT).write_bytes(b"m" * 100)
    real_link = swm.os.link

    def racing_link(src, dst):
        Path(dst).write_bytes(b"other")
        return real_link(src, dst)

    monkeypatch.setattr(swm.os, "link", racing_link)
    _run([])
    assert (internal / DEFAULT).read_bytes() == b"other"
    assert [p.name for p in internal.iterdir()] == [DEFAULT]


def test_check_reports_and_copies_nothing(folders):
    source, internal = folders
    (source / DEFAULT).write_bytes(b"m" * 100)
    code, lines = _run(["--check"])
    assert code == 1
    assert f"missing: {DEFAULT} (required)" in lines
    assert "missing: ggml-small.bin" in lines
    assert not internal.exists()


def test_check_exits_zero_when_the_default_model_is_present(folders):
    _, internal = folders
    internal.mkdir()
    (internal / DEFAULT).write_bytes(b"m" * 100)
    code, lines = _run(["--check"])
    assert code == 0
    assert f"present: {DEFAULT} (100 bytes)" in lines
    assert "missing: ggml-medium.bin" in lines


def test_sync_without_any_source_reports_and_exits_one(folders):
    code, lines = _run([])
    assert code == 1
    assert f"not found in any source folder: {DEFAULT}" in lines
