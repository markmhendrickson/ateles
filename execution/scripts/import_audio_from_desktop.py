#!/usr/bin/env python3
"""
Import Audio Files from Desktop and Voice Memos

Scans Desktop and macOS Voice Memos for audio files, copies/moves them to
data/imports/, transcribes them, and emits ANALYZE_MEETING_TRIGGER lines for
the calling agent. Structured analysis (action items, recap email drafts,
proposed issues) is handled by the /analyze-meeting skill, auto-invoked by
/import-audio on each transcript.

The local FluidAudio route compares two extracted 16 kHz channels before
transcription. When both channels carry the same speech (a two-microphone voice
memo or a duplicated mono recording: zero-lag correlation of at least 0.70 and at most
10% of the speech energy in seconds that differ between the channels) the clip is transcribed once from the equal-weight
downmix of both channels and marked in the speaker header; distinct channels keep
separate labels. Adjust the similarity bounds in local_fluid.py only with
synthetic boundary cases and a check that independent voices still split.

Default scan sources (in order):
  1. ~/Desktop
  2. ~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings/

Usage:
    python import_audio_from_desktop.py [--source <path>] [--file <path>] [--no-analyze] [--limit N]

Examples:
    python import_audio_from_desktop.py
    python import_audio_from_desktop.py --source ~/Desktop
    python import_audio_from_desktop.py --source ~/Desktop --source /path/to/more
    python import_audio_from_desktop.py --no-analyze
    python import_audio_from_desktop.py --limit 3
    python import_audio_from_desktop.py --file /path/to/memo.m4a --file /path/to/other.m4a
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from dotenv import load_dotenv

# Add project root to path
PROJECT_ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "execution" / "scripts"))

from lib.daemon_runtime.pinned_cli_identity import (  # noqa: E402
    cli_isolation_prefix,
    load_dotenv_unless_pinned_bearer,
    pinned_child_problem,
)
from lib.daemon_runtime.neotoma_store_guard import EXIT_STORE_DEFERRED  # noqa: E402

# Load environment variables (a pinned run takes no bearer from the file)
load_dotenv_unless_pinned_bearer(load_dotenv, PROJECT_ROOT / ".env")

# Configuration
from ateles.runtime_paths import get_data_dir, is_cloud_evicted  # noqa: E402

DATA_DIR = get_data_dir()
IMPORTS_DIR = DATA_DIR / "imports"
AUDIO_IMPORTS_DIR = IMPORTS_DIR / "audio"
TRANSCRIBE_SCRIPT = PROJECT_ROOT / "execution" / "scripts" / "transcribe_audio.py"

# Audio file extensions to process
AUDIO_EXTENSIONS = {
    ".wav",
    ".mp3",
    ".m4a",
    ".ogg",
    ".flac",
    ".aac",
    ".wma",
    ".mp4",
    ".webm",
    ".qta",  # macOS Voice Memos format (QuickTime Audio; contains AAC stream)
}


VOICE_MEMOS_PATH = (
    Path.home()
    / "Library"
    / "Group Containers"
    / "group.com.apple.VoiceMemos.shared"
    / "Recordings"
)


def get_default_source_paths() -> list[Path]:
    """Return default audio source directories: Desktop + Voice Memos (if present)."""
    home = Path.home()
    sources = []

    # Desktop
    for candidate in [
        home / "Desktop",
        home / "desktop",
        home / "Documents" / "Desktop",
    ]:
        if candidate.exists() and candidate.is_dir():
            sources.append(candidate.resolve())
            break

    # macOS Voice Memos
    if VOICE_MEMOS_PATH.exists() and VOICE_MEMOS_PATH.is_dir():
        sources.append(VOICE_MEMOS_PATH.resolve())

    # Fallback: at least return Desktop even if missing (will error later with clear message)
    if not sources:
        sources.append(home / "Desktop")

    return sources


def find_audio_files(directory: Path) -> list[Path]:
    """Find all audio files in a directory (non-recursive)."""
    audio_files = []
    if not directory.exists():
        return audio_files

    for file_path in directory.iterdir():
        if file_path.is_file() and file_path.suffix.lower() in AUDIO_EXTENSIONS:
            audio_files.append(file_path)

    return sorted(audio_files)


def find_audio_files_in_sources(sources: list[Path]) -> list[tuple[Path, Path]]:
    """
    Find all audio files across multiple source directories.
    Returns list of (source_dir, file_path) tuples.
    """
    results = []
    for source in sources:
        for f in find_audio_files(source):
            results.append((source, f))
    return results


# Staged-copy names: "<YYYY-mm-dd-HHMMSS>_<original>" (current) and the
# older "<YYYYmmdd>_<HHMMSS>_voicememo_<original>" form.
_STAGED_NAME_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}-\d{6}|\d{8}_\d{6}_voicememo)_(?P<original>.+)$"
)


def find_existing_staged_copy(audio_file: Path, destination_dir: Path) -> Path | None:
    """Return an already-staged copy of ``audio_file`` that can be reused.

    A staged copy matches when its name is a timestamped form of the same
    original name and both its size and its modification time equal the
    source's. ``shutil.copy2`` sets the copy's mtime only after all the data is
    written, so the mtime match rejects an interrupted copy as well as a source
    edited since. A copy that cloud storage has evicted to a placeholder is not
    reused: its bytes are not on disk, so transcribing it would fail exactly as
    the original eviction did. When several copies match, a current-format
    name is preferred over the legacy form, then the latest name.
    """
    if not destination_dir.is_dir():
        return None
    try:
        source_st = audio_file.stat()
    except OSError:
        return None
    matches = []
    for candidate in destination_dir.iterdir():
        m = _STAGED_NAME_RE.match(candidate.name)
        if not m or m.group("original") != audio_file.name:
            continue
        try:
            st = candidate.stat()
        except OSError:
            continue
        if not candidate.is_file() or st.st_size != source_st.st_size:
            continue
        if st.st_mtime_ns != source_st.st_mtime_ns:
            continue
        if is_cloud_evicted(st):
            continue
        matches.append(candidate)
    if not matches:
        return None
    return max(matches, key=lambda c: ("_voicememo_" not in c.name, c.name))


# Exit code when every named Voice Memo was refused because it may still be
# recording (modified within the settle interval, or changed during the copy)
# and nothing was staged. A caller (piculet) retries it later.
EXIT_SOURCE_UNSETTLED = 77

DEFAULT_SOURCE_SETTLE_SECONDS = 120


def source_settle_seconds() -> int:
    """VOICE_MEMO_SETTLE_SECS (shared with piculet), default 120. Unparsable or
    negative reads as the default, never as "no wait"."""
    try:
        value = int(os.environ.get("VOICE_MEMO_SETTLE_SECS", "").strip())
    except ValueError:
        return DEFAULT_SOURCE_SETTLE_SECONDS
    return value if value >= 0 else DEFAULT_SOURCE_SETTLE_SECONDS


class SourceChangedError(RuntimeError):
    """The source's size or mtime changed while it was being copied: it is still
    being written (a Voice Memo still recording). The partial copy is removed."""


def source_recently_modified(audio_file: Path, now: float | None = None) -> float | None:
    """Seconds since ``audio_file`` was modified when that is under the settle
    interval (it may still be recording), else None."""
    now = datetime.now().timestamp() if now is None else now
    try:
        age = now - audio_file.stat().st_mtime
    except OSError:
        return None
    return age if age < source_settle_seconds() else None


def import_audio_file(
    audio_file: Path, destination_dir: Path, copy: bool = False
) -> Path:
    """
    Move or copy audio file to imports directory with timestamped name.

    Voice Memos files are copied (system-managed); Desktop files are moved.
    A copy reuses an existing staged copy of the same original (same name,
    size and modification time) rather than writing another one: before this, every run re-copied
    the whole unstored backlog, and thousands of duplicates accumulated.
    Returns the path in the imports directory.
    """
    destination_dir.mkdir(parents=True, exist_ok=True)

    if copy:
        existing = find_existing_staged_copy(audio_file, destination_dir)
        if existing is not None:
            return existing

    timestamp = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    new_name = f"{timestamp}_{audio_file.name}"
    destination_path = destination_dir / new_name

    if copy:
        before = audio_file.stat()
        shutil.copy2(str(audio_file), str(destination_path))
        after = audio_file.stat()
        try:
            copied_size = destination_path.stat().st_size
        except OSError:
            copied_size = -1
        if (
            (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
            or copied_size != after.st_size
        ):
            destination_path.unlink(missing_ok=True)
            raise SourceChangedError(audio_file.name)
    else:
        shutil.move(str(audio_file), str(destination_path))

    return destination_path


def move_audio_file_to_imports(audio_file: Path, destination_dir: Path) -> Path:
    """Legacy wrapper: move audio file to imports directory. Use import_audio_file instead."""
    return import_audio_file(audio_file, destination_dir, copy=False)


def _neotoma_prod_base_url() -> str:
    return os.environ.get("NEOTOMA_PROD_BASE_URL", "")


def _neotoma_cli_core() -> list[str]:
    script = os.environ.get("NEOTOMA_CLI_SCRIPT", "").strip()
    if script:
        return [os.environ.get("NODE_BIN", "node"), script]
    return ["neotoma"]


def _neotoma_cli_prefix() -> list[str]:
    """The deployed CLI a daemon pinned (NEOTOMA_CLI_SCRIPT), else `neotoma`.

    The lookup used to run the bare `neotoma` on PATH regardless, so a pinned
    run's lookups went out under whatever identity that binary defaulted to.
    In a pinned run only the CLI gets the private HOME and project root.
    """
    return [*cli_isolation_prefix(), *_neotoma_cli_core()]


def _neotoma_cli_available() -> bool:
    core = _neotoma_cli_core()
    return bool(shutil.which(core[0])) and (
        len(core) == 1 or Path(core[1]).is_file()
    )


def _lookup_timeout_seconds() -> float:
    try:
        return float(os.environ.get("IMPORT_LOOKUP_TIMEOUT_SECONDS", "").strip() or 15)
    except ValueError:
        return 15.0


# Outcomes of the already-imported lookup. UNKNOWN is a failed lookup — the CLI
# missing, a non-zero exit, empty or unparseable output, a timeout. It is NOT
# "not imported": treating it so re-copied the whole library during every
# Neotoma outage.
IMPORTED = "imported"
NOT_IMPORTED = "not_imported"
LOOKUP_UNKNOWN = "unknown"

# Exit code when the already-imported lookup failed for every candidate and
# nothing was staged (EX_TEMPFAIL). A caller can retry later instead of
# treating the files as processed.
EXIT_LOOKUP_UNAVAILABLE = 75


class LookupResult(NamedTuple):
    """Outcome of the already-imported lookup for one file.

    ``reason`` says how an UNKNOWN lookup failed: ``cli_missing``,
    ``nonzero_exit``, ``empty_output``, ``unparseable_output``, ``timeout`` or
    ``error``. Each points at a different fix (PATH, credentials, waiting).
    It is None for a lookup that answered.
    """

    status: str
    reason: str | None = None


def _lookup_argv(field: str, value: str) -> list[str]:
    """The neotoma CLI argv for one lookup.

    The value is passed as ``--identifier=<value>`` so a filename that starts
    with ``--`` is read as the identifier, never as a CLI option.
    """
    return [
        *_neotoma_cli_prefix(),
        "--json",
        "--api-only",
        "--base-url",
        _neotoma_prod_base_url(),
        "entities",
        "search",
        f"--identifier={value}",
        "--entity-type",
        "transcription",
        "--by",
        field,
        "--limit",
        "5",
    ]


def import_status(original_filename: str) -> LookupResult:
    """
    Return the IMPORTED, NOT_IMPORTED or LOOKUP_UNKNOWN status of an original file.

    Uses `neotoma entities search --by original_source_file` (exact match on new
    field) then falls back to `--by audio_file_name` with the filename stem (for
    rows imported before original_source_file was added).
    Passes the current environment so the auth token env var is available.

    Fails closed: only two clean, parseable "no match" answers make a file
    NOT_IMPORTED. Any failure to get an answer is LOOKUP_UNKNOWN, with the
    failure class as the reason, and the caller skips the file this run
    instead of treating it as new.
    """
    if not _neotoma_cli_available():
        return LookupResult(LOOKUP_UNKNOWN, "cli_missing")
    if pinned_child_problem():
        # A pinned run with a stray bearer or a wrong key must not look up (or
        # later store) under another identity: unknown, so the memo is skipped.
        return LookupResult(LOOKUP_UNKNOWN, "identity_refused")

    def _search(field: str, value: str) -> tuple[bool | None, str | None]:
        """(True, None) on a match, (False, None) on a clean miss, or
        (None, reason) when the lookup failed."""
        try:
            result = subprocess.run(
                _lookup_argv(field, value),
                capture_output=True,
                text=True,
                timeout=_lookup_timeout_seconds(),
                env=os.environ,
            )
        except subprocess.TimeoutExpired:
            return None, "timeout"
        except Exception:
            return None, "error"
        if result.returncode != 0:
            return None, "nonzero_exit"
        if not result.stdout.strip():
            return None, "empty_output"
        try:
            data = json.loads(result.stdout)
        except ValueError:
            return None, "unparseable_output"
        if not isinstance(data, dict):
            return None, "unparseable_output"
        entities = data.get("entities")
        if entities is None:
            entities = data.get("results")
        if not isinstance(entities, list):
            return None, "unparseable_output"
        return len(entities) > 0, None

    # Exact match on new field first
    first, first_reason = _search("original_source_file", original_filename)
    if first is True:
        return LookupResult(IMPORTED)
    # Stem-based fallback for pre-existing rows (audio_file_name stores renamed file
    # but includes the original stem e.g. "2026-05-20-100738_20250522 210022-0E6627E9.m4a")
    second, second_reason = _search("audio_file_name", Path(original_filename).stem)
    if second is True:
        return LookupResult(IMPORTED)
    if first is None or second is None:
        return LookupResult(LOOKUP_UNKNOWN, first_reason or second_reason)
    return LookupResult(NOT_IMPORTED)


def _describe_error(exc: BaseException) -> str:
    """A path-free description of an exception for operator output.

    OS errors often embed both file paths in their message, so only the errno
    is kept.
    """
    if isinstance(exc, OSError) and exc.errno is not None:
        import errno as _errno

        return f"{type(exc).__name__} errno={exc.errno} ({_errno.errorcode.get(exc.errno, 'UNKNOWN')})"
    return type(exc).__name__


def transcribe_file(
    audio_file: Path,
    language: str | None = None,
    original_source_file: str | None = None,
    capture_method: str | None = None,
) -> dict:
    """Transcribe an audio file using the transcribe_audio.py script."""
    print(f"  Transcribing: {audio_file.name}...")

    cmd = [sys.executable, str(TRANSCRIBE_SCRIPT), str(audio_file)]
    if capture_method:
        # Consent basis is deliberately not passed: it is never inferred
        # from how the audio was captured.
        cmd.extend(["--capture-method", capture_method])
    if language:
        cmd.extend(["--language", language])
    if original_source_file:
        cmd.extend(["--original-source-file", original_source_file])

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3600,  # 1 hour timeout
        )

        if result.returncode == 0:
            print("    ✓ Transcription complete")
            return {"success": True, "output": result.stdout}
        elif result.returncode == EXIT_STORE_DEFERRED:
            # The Neotoma store did not land and could not be confirmed (a
            # restarting server). Not a transcription failure: retry later.
            print("    ? Neotoma store deferred; will be retried")
            return {"success": False, "deferred": True, "error": result.stderr}
        else:
            print(f"    ✗ Transcription failed: {result.stderr}")
            return {"success": False, "error": result.stderr}

    except subprocess.TimeoutExpired:
        error_msg = "Transcription timeout (file may be very long)"
        print(f"    ✗ {error_msg}")
        return {"success": False, "error": error_msg}
    except Exception as e:
        error_msg = f"Transcription error: {e}"
        print(f"    ✗ {error_msg}")
        return {"success": False, "error": error_msg}


def summarize_run(
    imported_count: int,
    skipped: int,
    results: list[dict],
    analyze_hint: bool = False,
    lookup_unknown: int = 0,
    lookup_reasons: dict[str, int] | None = None,
) -> tuple[int, list[str]]:
    """Turn per-file transcription results into an exit code and summary lines.

    A run is a success only when every file that was imported was also
    transcribed and stored. Prior to this, the summary counted files *moved off
    the Desktop* and claimed Neotoma storage unconditionally — so on
    2026-09-12, when all 23 files failed with HTTP 429 and nothing was stored,
    the pipeline still printed "✓ Import complete: 23 file(s) processed /
    Transcriptions saved to Neotoma" and exited 0.

    Importing a file is not the accomplishment; transcribing and storing it is.
    Returns ``(exit_code, lines)`` rather than printing, so the contract is
    directly testable.
    """
    transcribed = sum(1 for r in results if r.get("transcription_result", {}).get("success"))
    failed = len(results) - transcribed
    ok = failed == 0 and transcribed > 0

    lines: list[str] = []
    if ok:
        lines.append(f"\n✓ Import complete: {transcribed} of {len(results)} file(s) transcribed")
    elif transcribed == 0:
        lines.append(
            f"\n✗ Import FAILED: 0 of {imported_count} file(s) transcribed."
            " Nothing was stored in Neotoma."
        )
    else:
        lines.append(
            f"\n✗ Import INCOMPLETE: {transcribed} of {len(results)} file(s) transcribed."
        )

    if failed:
        lines.append(f"  {failed} file(s) failed to transcribe.")
        # Surface the distinct reasons so a capped quota or a dead auth path is
        # named in the summary rather than buried in per-file output above.
        reasons: list[str] = []
        for r in results:
            tr = r.get("transcription_result", {})
            if tr.get("success"):
                continue
            reason = (tr.get("error") or "unknown error").strip().splitlines()
            reason = reason[-1] if reason else "unknown error"
            if reason not in reasons:
                reasons.append(reason)
        for reason in reasons[:5]:
            lines.append(f"    - {reason}")

    if skipped:
        lines.append(f"  {skipped} file(s) skipped (already imported).")

    if lookup_unknown:
        lines.append(
            f"  {lookup_unknown} file(s) skipped this run because the"
            f" already-imported lookup failed ({_format_reasons(lookup_reasons)})."
            " They were not treated as new and nothing was staged for them;"
            " the next run looks them up again."
        )

    if imported_count:
        lines.append(f"  Files imported to: {AUDIO_IMPORTS_DIR}")

    if transcribed:
        lines.append(
            f"  Transcriptions saved to Neotoma: {transcribed}"
            " (transcription entities + WAV)."
        )

    if failed:
        lines.append(
            "  The audio files are imported and still on disk — re-run once the"
            " transcription path is working to retry the failures."
        )

    if ok and analyze_hint:
        lines.append(
            "  Run /analyze-meeting on each ANALYZE_MEETING_TRIGGER line above"
            " for structured analysis (handled automatically when invoked via"
            " /import-audio)."
        )

    return (0 if ok else 1), lines


def _format_reasons(reasons: dict[str, int] | None) -> str:
    """'timeout: 2, cli_missing: 1' — failure classes with counts, no names."""
    if not reasons:
        return "reason unknown"
    return ", ".join(f"{k}: {v}" for k, v in sorted(reasons.items()))


def transcript_path_from_transcribe_stdout(stdout: str) -> str | None:
    """Parse the saved transcript file path emitted by transcribe_audio.py.

    transcribe_audio.py writes a sidecar transcript file alongside the WAV; the
    path is logged as ``Transcript written: <abs path>`` (when present). When
    no sidecar path is logged, return None and let the caller fall back to the
    ``last_meeting_transcription.txt`` path.
    """
    if not stdout:
        return None
    for prefix in ("Transcript written: ", "Transcript saved to: "):
        for line in stdout.splitlines():
            if line.startswith(prefix):
                return line[len(prefix):].strip() or None
    return None


def transcription_text_from_transcribe_stdout(stdout: str) -> str | None:
    """Parse plaintext transcription block from transcribe_audio.py stdout."""
    if not stdout:
        return None
    markers = ("\nTranscription text:\n", "Transcription text:\n")
    start_idx = -1
    for m in markers:
        i = stdout.find(m)
        if i != -1:
            start_idx = i + len(m)
            break
    if start_idx == -1:
        return None
    after = stdout[start_idx:]
    for end in ("\n\nSaved to Neotoma", "\nSaved to Neotoma"):
        j = after.find(end)
        if j != -1:
            after = after[:j]
            break
    text = after.strip()
    return text or None


def main():
    parser = argparse.ArgumentParser(
        description="Import audio files from Desktop and Voice Memos, transcribe, and analyze"
    )
    parser.add_argument(
        "--source",
        type=str,
        action="append",
        dest="sources",
        metavar="PATH",
        help=(
            "Source directory to scan (may be repeated). "
            "Default: Desktop + macOS Voice Memos."
        ),
    )
    parser.add_argument(
        "--file",
        type=str,
        action="append",
        dest="files",
        metavar="PATH",
        help=(
            "Import exactly this audio file (may be repeated). When given, no"
            " source directory is scanned, so a run triggered by N new files"
            " touches only those N. A file inside the Voice Memos directory is"
            " copied; any other file is moved, as with --source."
        ),
    )
    parser.add_argument(
        "--desktop-path",
        type=str,
        default=None,
        help="Deprecated: use --source instead. Kept for backward compatibility.",
    )
    parser.add_argument(
        "--no-analyze",
        action="store_true",
        help=(
            "Skip the post-transcribe /analyze-meeting hint lines. By default,"
            " each successfully transcribed file emits"
            " 'ANALYZE_MEETING_TRIGGER: <transcript_path>' for the calling"
            " agent to fan out structured analysis."
        ),
    )
    parser.add_argument(
        "--language",
        type=str,
        default=None,
        help="Language code for transcription (e.g., en, es). If not provided, auto-detect.",
    )
    parser.add_argument(
        "--reimport-grown",
        action="store_true",
        help=(
            "Re-import the named files even though they are already imported:"
            " the source grew after import (it was copied while still"
            " recording). Skips the already-imported lookup only."
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of new files to import in this run.",
    )

    args = parser.parse_args()

    # Explicit file list: import only these, scan nothing.
    if args.files:
        source_file_pairs = []
        for raw in args.files:
            # Do not resolve the file itself: a symlink must keep its own
            # directory (so the Voice Memos copy rule still applies) and is
            # always copied, never moved (see _import_pairs).
            f = Path(raw).expanduser().absolute()
            if not f.is_file():
                print(f"  ✗ Not a file, skipped: {f.name}", file=sys.stderr)
                continue
            if f.suffix.lower() not in AUDIO_EXTENSIONS:
                print(f"  ✗ Not an audio file, skipped: {f.name}", file=sys.stderr)
                continue
            source_file_pairs.append((f.parent.resolve(), f))
        print(f"Importing {len(source_file_pairs)} named file(s); no directory scan.")
        _import_pairs(source_file_pairs, args)
        return

    # Resolve source directories
    if args.sources:
        source_paths = [Path(s).expanduser().resolve() for s in args.sources]
    elif args.desktop_path:
        # Backward-compat: --desktop-path provided; also include Voice Memos
        source_paths = [Path(args.desktop_path).expanduser().resolve()]
        if VOICE_MEMOS_PATH.exists():
            source_paths.append(VOICE_MEMOS_PATH.resolve())
    else:
        source_paths = get_default_source_paths()

    print("Scanning for audio files in:")
    for p in source_paths:
        print(f"  {p}")

    # Find audio files across all sources
    source_file_pairs = find_audio_files_in_sources(source_paths)
    _import_pairs(source_file_pairs, args)


def _import_pairs(source_file_pairs: list[tuple[Path, Path]], args) -> None:
    """Dedup, stage, transcribe and summarise the given (source_dir, file) pairs.

    Returns nothing; a failed run ends the process with a non-zero exit.
    """
    if not source_file_pairs:
        print("\nNo audio files found.")
        return

    print(f"\nFound {len(source_file_pairs)} audio file(s):")
    for source_dir, f in source_file_pairs:
        label = (
            "Voice Memos"
            if source_dir == VOICE_MEMOS_PATH.resolve()
            else source_dir.name
        )
        print(f"  - {f.name}  [{label}]")

    # A Voice Memo modified within the settle interval may still be recording:
    # never copy it (2026-12-16: a memo copied 12 minutes into a 19-minute
    # recording was transcribed truncated). Checked before the lookup so a
    # recording in progress costs no Neotoma call.
    voice_memos_dir = VOICE_MEMOS_PATH.resolve()
    unsettled = 0
    settled_pairs = []
    for source_dir, audio_file in source_file_pairs:
        age = source_recently_modified(audio_file) if source_dir == voice_memos_dir else None
        if age is not None:
            unsettled += 1
            print(
                f"  ⏳ Possibly still recording (modified {int(age)}s ago), not staged:"
                f" {audio_file.name}"
            )
            continue
        settled_pairs.append((source_dir, audio_file))
    if unsettled and not settled_pairs:
        print("\n✗ Every file may still be recording. Nothing was copied; retry later.")
        sys.exit(EXIT_SOURCE_UNSETTLED)

    print("\nChecking for already-imported files...")
    skipped = 0
    lookup_unknown = 0
    lookup_reasons: dict[str, int] = {}
    to_import = []
    reimport = getattr(args, "reimport_grown", False)
    for source_dir, audio_file in settled_pairs:
        if reimport:
            print(f"  ↻ Re-importing (source grew after import): {audio_file.name}")
            to_import.append((source_dir, audio_file))
            continue
        status, reason = import_status(audio_file.name)
        if status == IMPORTED:
            print(f"  ↷ Already imported: {audio_file.name}")
            skipped += 1
        elif status == NOT_IMPORTED:
            to_import.append((source_dir, audio_file))
        else:
            lookup_unknown += 1
            reason = reason or "error"
            lookup_reasons[reason] = lookup_reasons.get(reason, 0) + 1
            print(f"  ? Lookup failed ({reason}), not staged: {audio_file.name}")
    if skipped:
        print(f"  Skipping {skipped} already-imported file(s).")
    if lookup_unknown:
        print(
            f"  Skipping {lookup_unknown} file(s) this run: already-imported"
            f" lookup failed ({_format_reasons(lookup_reasons)}); status unknown,"
            " not treated as new."
        )

    if not to_import:
        if lookup_unknown:
            print(
                "\n✗ Already-imported lookup failed for every candidate file"
                f" ({_format_reasons(lookup_reasons)}). Nothing was copied."
                " Retry once the lookup works."
            )
            sys.exit(EXIT_LOOKUP_UNAVAILABLE)
        print("\nAll files already imported. Nothing to do.")
        return

    if args.limit and len(to_import) > args.limit:
        print(f"  Limiting to {args.limit} file(s) (of {len(to_import)} new).")
        to_import = to_import[: args.limit]

    print(f"\nImporting {len(to_import)} new file(s) to {AUDIO_IMPORTS_DIR}...")

    # (source_dir, original_name, destination_path)
    moved_files: list[tuple[Path, str, Path]] = []
    changed_during_copy = 0
    for source_dir, audio_file in to_import:
        try:
            is_voice_memo = source_dir == VOICE_MEMOS_PATH.resolve()
            # Voice Memos originals are system-managed, and a symlink must
            # never have its target moved: both are copied.
            copy = is_voice_memo or audio_file.is_symlink()
            destination = import_audio_file(audio_file, AUDIO_IMPORTS_DIR, copy=copy)
            moved_files.append((source_dir, audio_file.name, destination))
            verb = "Copied" if copy else "Moved"
            print(f"  ✓ {verb}: {audio_file.name} → {destination.name}")
        except SourceChangedError:
            changed_during_copy += 1
            print(
                f"  ⏳ Source changed during the copy (still recording?); copy"
                f" discarded, not staged: {audio_file.name}"
            )
        except Exception as e:
            print(
                f"  ✗ Failed to import {audio_file.name}: {_describe_error(e)}",
                file=sys.stderr,
            )

    if not moved_files:
        print("\n✗ No files were imported successfully. Nothing was transcribed or stored.")
        if changed_during_copy == len(to_import):
            sys.exit(EXIT_SOURCE_UNSETTLED)
        sys.exit(1)

    print(f"\nTranscribing {len(moved_files)} file(s)...")

    transcription_results = []
    for source_dir, original_name, audio_file in moved_files:
        # The same capture method Tyto stamps on the memos it imports, so the
        # row reads the same whichever importer stored it.
        is_voice_memo = source_dir == VOICE_MEMOS_PATH.resolve()
        result = transcribe_file(
            audio_file, language=args.language, original_source_file=original_name,
            capture_method="voice_memo" if is_voice_memo else None,
        )
        transcription_results.append(
            {"file": audio_file, "transcription_result": result}
        )

    # Emit analyze-meeting triggers for the calling agent unless suppressed.
    if not args.no_analyze:
        for item in transcription_results:
            audio_file = item["file"]
            trans_result = item["transcription_result"]
            if not trans_result.get("success"):
                continue
            out = (
                (trans_result.get("output") or "")
                if isinstance(trans_result, dict)
                else ""
            )
            transcript_path = transcript_path_from_transcribe_stdout(out)
            target = transcript_path or str(audio_file)
            print(f"ANALYZE_MEETING_TRIGGER: {target}")

    exit_code, summary_lines = summarize_run(
        imported_count=len(moved_files),
        skipped=skipped,
        results=transcription_results,
        analyze_hint=not args.no_analyze,
        lookup_unknown=lookup_unknown,
        lookup_reasons=lookup_reasons,
    )
    for line in summary_lines:
        print(line)
    if exit_code != 0:
        results = [i["transcription_result"] for i in transcription_results]
        if results and all(
            r.get("success") or r.get("deferred") for r in results
        ) and any(r.get("deferred") for r in results):
            # Every non-success was a deferred store: say so, so the caller
            # defers instead of treating the memo as imported.
            sys.exit(EXIT_STORE_DEFERRED)
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
