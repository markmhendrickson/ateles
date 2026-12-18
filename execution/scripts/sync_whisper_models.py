#!/usr/bin/env python3
"""Keep an internal-disk copy of the whisper.cpp models the pipeline uses.

The default model folder (~/.cache/whisper-cpp) may be a link to an external
drive. When that drive is not mounted the link dangles and local transcription
stops. local_whisper.py searches an internal folder right after it
(INTERNAL_MODEL_DIR); this tool fills that folder.

Copies, from the first source folder that has each one:
  - the default model (DEFAULT_MODEL_NAME), required;
  - TRANSCRIBE_WHISPER_MODEL_NAME when set, required;
  - ggml-small.bin and ggml-medium.bin, when a source has them.

Safety: each file is copied to a temporary name in the internal folder, its
byte size is checked against the source, and only then is it linked into place.
A file already present with the same size is skipped. A present file is never
deleted or overwritten, whatever its size. Output names only files and sizes.

Usage:
    python3 sync_whisper_models.py          # copy what is missing
    python3 sync_whisper_models.py --check  # report only; exit 1 if a required model is missing

Exit codes: 0 when every required model is present in the internal folder
afterwards, 1 otherwise.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import local_whisper as lw  # noqa: E402

OPTIONAL_MODEL_NAMES = ("ggml-small.bin", "ggml-medium.bin")
_COPY_CHUNK = 8 * 1024 * 1024


def required_model_names(env: dict[str, str]) -> list[str]:
    names = [lw.DEFAULT_MODEL_NAME]
    override = (env.get(lw.MODEL_NAME_ENV_VAR) or "").strip()
    if override and override not in names:
        names.append(override)
    return names


def model_names(env: dict[str, str]) -> list[str]:
    names = required_model_names(env)
    names.extend(n for n in OPTIONAL_MODEL_NAMES if n not in names)
    return names


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def source_dirs(env: dict[str, str], dest: Path) -> list[Path]:
    """The model search folders, minus the internal folder itself (and any
    folder that is a link to it)."""
    return [d for d in lw.model_search_dirs(env) if not _same_dir(d, dest)]


def _size(path: Path) -> int | None:
    """Byte size of a readable regular file, or None when absent/unreadable."""
    if not lw._readable_file(path):
        return None
    try:
        return path.stat().st_size
    except OSError:
        return None


def _copy_into_place(src: Path, dest_file: Path, expected_size: int) -> str:
    """Copy to a temporary name, check the size, then link into place.

    Linking (not renaming) refuses an existing target, so a file that appears
    at ``dest_file`` meanwhile is never overwritten. Returns an outcome label.
    """
    tmp = dest_file.with_name(f".{dest_file.name}.partial-{os.getpid()}")
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            shutil.copyfileobj(fin, fout, _COPY_CHUNK)
            fout.flush()
            os.fsync(fout.fileno())
        if tmp.stat().st_size != expected_size:
            return "size_mismatch"
        try:
            os.link(tmp, dest_file)
        except FileExistsError:
            return "appeared"
        return "copied"
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def sync(env: dict[str, str], dest: Path, out=print) -> int:
    dest.mkdir(parents=True, exist_ok=True)
    sources = source_dirs(env, dest)
    for name in model_names(env):
        dest_file = dest / name
        src = next((d / name for d in sources if _size(d / name) is not None), None)
        present = _size(dest_file)
        if src is None:
            if present is None:
                out(f"not found in any source folder: {name}")
            else:
                out(f"present: {name} ({present} bytes)")
            continue
        src_size = _size(src)
        if src_size is None:
            out(f"source unreadable: {name}")
            continue
        if dest_file.exists() or dest_file.is_symlink():
            if present == src_size:
                out(f"already present: {name} ({present} bytes)")
            else:
                out(
                    f"left as is: {name} ({present} bytes here, {src_size} bytes "
                    "in the source); remove it by hand to recopy"
                )
            continue
        try:
            outcome = _copy_into_place(src, dest_file, src_size)
        except OSError as exc:
            out(f"copy failed: {name} ({type(exc).__name__})")
            continue
        if outcome == "copied":
            out(f"copied: {name} ({src_size} bytes)")
        elif outcome == "size_mismatch":
            out(f"copy failed: {name} (size did not match {src_size} bytes; nothing kept)")
        else:
            out(f"left as is: {name} (appeared during the copy)")
    return check(env, dest, out=lambda _line: None)


def check(env: dict[str, str], dest: Path, out=print) -> int:
    missing_required = False
    required = set(required_model_names(env))
    for name in model_names(env):
        size = _size(dest / name)
        if size is None:
            out(f"missing: {name}{' (required)' if name in required else ''}")
            missing_required = missing_required or name in required
        else:
            out(f"present: {name} ({size} bytes)")
    return 1 if missing_required else 0


def main(
    argv: list[str] | None = None, env: dict[str, str] | None = None, out=print
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="Report which models are present in the internal folder; copy nothing.",
    )
    args = parser.parse_args(argv)
    env = dict(os.environ) if env is None else env
    dest = lw.INTERNAL_MODEL_DIR
    if args.check:
        return check(env, dest, out=out)
    return sync(env, dest, out=out)


if __name__ == "__main__":
    sys.exit(main())
