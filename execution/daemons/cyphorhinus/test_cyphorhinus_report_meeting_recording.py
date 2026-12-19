"""Effect tests for cyphorhinus report_meeting_recording sidecar Path (ateles#1029).

Phase 14 writes `<stem>_meeting_processed.md`. Watchers must treat that as
ready, still accept legacy `_meeting_analysis.md` during cutover, and not
notify when the transcript is absent.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))


def _load_watch():
    """Import cyphorhinus/watch.py without its import-time secret bootstrap.

    The module refreshes the Neotoma token at import: it reads the env file
    under HOME, decrypts a sops snapshot if one exists, then runs `op read`.
    Load it under a scratch HOME with subprocess.run faked, so no secret tool
    starts and no real env file is read or rewritten. A unique module name
    keeps it apart from piculet's `watch` when both suites share a session."""
    started: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        started.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    path = Path(__file__).resolve().parent / "watch.py"
    spec = importlib.util.spec_from_file_location("cyphorhinus_watch", path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, {"HOME": tempfile.mkdtemp()}), mock.patch.object(
        subprocess, "run", fake_run
    ):
        spec.loader.exec_module(module)
    assert ["op", "read", module._OP_REF] in started  # the fake caught it
    return module


watch = _load_watch()


def _wav(tmp_path: Path, stem: str = "20260101 1200 meeting") -> Path:
    wav = tmp_path / f"{stem}.wav"
    wav.write_bytes(b"RIFF")
    return wav


def test_processed_sidecar_notifies_complete(tmp_path, monkeypatch):
    wav = _wav(tmp_path)
    (tmp_path / f"{wav.stem}.txt").write_text("transcript")
    (tmp_path / f"{wav.stem}_meeting_processed.md").write_text("report")
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(watch, "notify", lambda title, message: calls.append((title, message)))

    watch.report_meeting_recording(wav)

    assert len(calls) == 1
    assert "analysis complete" in calls[0][1]


def test_legacy_analysis_sidecar_still_notifies_complete(tmp_path, monkeypatch):
    wav = _wav(tmp_path)
    (tmp_path / f"{wav.stem}.txt").write_text("transcript")
    (tmp_path / f"{wav.stem}_meeting_analysis.md").write_text("legacy report")
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(watch, "notify", lambda title, message: calls.append((title, message)))

    watch.report_meeting_recording(wav)

    assert len(calls) == 1
    assert "analysis complete" in calls[0][1]


def test_transcript_only_notifies_pending(tmp_path, monkeypatch):
    wav = _wav(tmp_path)
    (tmp_path / f"{wav.stem}.txt").write_text("transcript")
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(watch, "notify", lambda title, message: calls.append((title, message)))

    watch.report_meeting_recording(wav)

    assert len(calls) == 1
    assert "analysis pending" in calls[0][1]


def test_no_transcript_skips_notify(tmp_path, monkeypatch):
    wav = _wav(tmp_path)
    (tmp_path / f"{wav.stem}_meeting_processed.md").write_text("report")
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(watch, "notify", lambda title, message: calls.append((title, message)))

    watch.report_meeting_recording(wav)

    assert calls == []
