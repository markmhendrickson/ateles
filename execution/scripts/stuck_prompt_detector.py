#!/usr/bin/env python3
"""Find unanswered Claude tool calls in recent transcript tails."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

TAIL_BYTES = 200 * 1024
MODIFIED_WINDOW = timedelta(hours=24)
STUCK_AFTER = timedelta(minutes=20)
STUCK_REPEAT = timedelta(hours=2)


class DetectorUnavailable(Exception):
    def __init__(self, action: str, source: Path | str):
        super().__init__(f"{action}: {source}")


class MalformedTailUnavailable(DetectorUnavailable):
    pass


@dataclass(frozen=True)
class Pending:
    session_id: str
    project: str
    tool_use_id: str
    tool_name: str
    started: datetime


@dataclass
class ScanResult:
    findings: list[Pending]
    scanned: int = 0
    outside_window: int = 0
    malformed_files: int = 0
    unavailable: int = 0
    unconfirmed: int = 0


def _instant(value: object, action: str, source: Path | str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None and parsed.utcoffset() is not None:
            return parsed
    except (AttributeError, TypeError, ValueError):
        pass
    raise DetectorUnavailable(action, source)


def _paths(root: Path):
    try:
        with os.scandir(root) as projects:
            project_paths = [Path(entry.path) for entry in projects if entry.is_dir()]
    except OSError as exc:
        raise DetectorUnavailable("read projects root", root) from exc
    for project in project_paths:
        try:
            with os.scandir(project) as transcripts:
                paths = [Path(entry.path) for entry in transcripts if entry.name.endswith(".jsonl")]
        except OSError as exc:
            raise DetectorUnavailable("read project directory", project) from exc
        yield from paths


def _tail_lines(path: Path) -> tuple[list[bytes], bool]:
    try:
        with path.open("rb") as handle:
            size = os.fstat(handle.fileno()).st_size
            start = max(0, size - TAIL_BYTES)
            handle.seek(start)
            data = handle.read(size - start)
    except OSError as exc:
        raise DetectorUnavailable("read transcript", path) from exc
    if len(data) != size - start:
        raise DetectorUnavailable("read transcript", path)
    lines = data.splitlines()
    return (lines[1:] if start and lines else lines), start == 0


def _parse_calls(path: Path) -> tuple[list[Pending], set[str], bool, bool]:
    lines, whole_file = _tail_lines(path)
    pending: dict[str, Pending] = {}
    resolved: set[str] = set()
    malformed = 0
    for raw in lines:
        try:
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise ValueError("row is not an object")
            kind = row.get("type")
            if not isinstance(kind, str) or not kind:
                raise ValueError("missing event type")
            if kind not in {"assistant", "user"}:
                continue
            message = row.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, str):
                continue
            if not isinstance(content, list) or any(not isinstance(part, dict) for part in content):
                raise ValueError("invalid message content")
            if kind == "assistant":
                for part in content:
                    if part.get("type") != "tool_use":
                        continue
                    ident, name = part.get("id"), part.get("name")
                    if not isinstance(ident, str) or not ident or not isinstance(name, str) or not name:
                        raise ValueError("invalid tool call")
                    stamp = _instant(row.get("timestamp"), "read transcript timestamp", path)
                    pending[ident] = Pending(path.stem, path.parent.name, ident, name, stamp)
            else:
                for part in content:
                    if part.get("type") == "tool_result":
                        ident = part.get("tool_use_id")
                        if not isinstance(ident, str) or not ident:
                            raise ValueError("invalid tool result")
                        pending.pop(ident, None)
                        resolved.add(ident)
        except DetectorUnavailable:
            raise
        except (UnicodeError, ValueError, TypeError):
            malformed += 1
    if malformed:
        print(f"stuck-prompt detector malformed lines: {path} count={malformed}", file=sys.stderr)
    if lines and malformed == len(lines):
        raise MalformedTailUnavailable("read transcript (all tail lines malformed)", path)
    return list(pending.values()), resolved, bool(malformed), whole_file


def _load_state(path: Path) -> dict[str, str]:
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, ValueError) as exc:
        raise DetectorUnavailable("read state", path) from exc
    if not isinstance(state, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in state.items()):
        raise DetectorUnavailable("read state", path)
    for value in state.values():
        _instant(value, "read state", path)
    return state


def _save_state(path: Path, state: dict[str, str]) -> None:
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".stuck-prompt-", dir=path.parent)
        with os.fdopen(descriptor, "w") as handle:
            os.fchmod(handle.fileno(), 0o600)
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise DetectorUnavailable("write state", path) from exc
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def _key(path: Path, ident: str) -> str:
    return f"{path.parent.name}:{path.stem}:{ident}"


def scan_projects(root: Path, state_path: Path, now: datetime, report=None) -> ScanResult:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise DetectorUnavailable("read scan time", "now")
    state = _load_state(state_path) if report is not None else {}
    result = ScanResult([])
    for path in _paths(root):
        try:
            modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
            if now - modified > MODIFIED_WINDOW:
                result.outside_window += 1
                continue
            result.scanned += 1
            calls, resolved, malformed, whole_file = _parse_calls(path)
        except (DetectorUnavailable, OSError, ValueError, OverflowError) as exc:
            result.unavailable += 1
            if isinstance(exc, MalformedTailUnavailable):
                result.malformed_files += 1
            print(f"stuck-prompt detector unavailable: {path}", file=sys.stderr)
            continue
        if malformed:
            result.malformed_files += 1
        if report is not None:
            active = {_key(path, call.tool_use_id) for call in calls}
            prefix = f"{path.parent.name}:{path.stem}:"
            for key in list(state):
                if key.startswith(prefix) and (
                    key[len(prefix):] in resolved
                    or (whole_file and not malformed and key not in active)
                ):
                    del state[key]
        for call in calls:
            if now - call.started <= STUCK_AFTER:
                continue
            key = _key(path, call.tool_use_id)
            if report is not None and key in state and now - _instant(state[key], "read state", state_path) < STUCK_REPEAT:
                continue
            result.findings.append(call)
            if report is not None:
                try:
                    confirmed = report(call, now) is True
                except Exception:
                    confirmed = False
                if confirmed:
                    state[key] = now.isoformat()
                else:
                    result.unconfirmed += 1
                    print(f"stuck-prompt detector unconfirmed alert: {path}", file=sys.stderr)
    if report is not None:
        _save_state(state_path, state)
    return result


def _notify(message: str) -> bool:
    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    import lib.daemon_runtime  # noqa: F401,PLC0415
    from lib.notify import Notifier, Priority  # noqa: PLC0415

    notifier = Notifier()
    if not notifier.has_transport():
        return False
    return notifier.send(message, Priority.CRITICAL, handler="stuck-prompt") is True


def _finding_line(call: Pending, now: datetime) -> str:
    age = int((now - call.started).total_seconds() // 60)
    return f"session={call.session_id} project={call.project} tool={call.tool_name} age_minutes={age}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--projects-root", type=Path, default=Path.home() / ".claude" / "projects")
    parser.add_argument("--state", type=Path, default=Path.home() / ".local" / "state" / "ateles" / "stuck-prompts.json")
    parser.add_argument("--notify", action="store_true")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    try:
        report = (lambda call, moment: _notify(_finding_line(call, moment))) if args.notify else None
        result = scan_projects(args.projects_root, args.state, now, report)
        for call in result.findings:
            print(_finding_line(call, now))
    except DetectorUnavailable as exc:
        print(f"stuck-prompt detector unavailable: {exc}", file=sys.stderr)
        result = ScanResult([], unavailable=1)
    print(
        f"stuck-prompt scan: files_scanned={result.scanned} outside_window={result.outside_window} "
        f"malformed_files={result.malformed_files} unavailable={result.unavailable} unconfirmed={result.unconfirmed}"
    )
    return 1 if result.unavailable or result.unconfirmed else 0


if __name__ == "__main__":
    raise SystemExit(main())
