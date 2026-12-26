#!/usr/bin/env python3
"""Log data-volume capacity and warn the operator when free space is low."""

from __future__ import annotations

import csv
import fcntl
import math
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

GIB = 1024**3
DATA_VOLUME = Path("/System/Volumes/Data")
LOG_FILE = Path.home() / "Library" / "Logs" / "ateles" / "disk-watch.csv"
WORK_DIRS = tuple(
    Path.home() / name for name in (".ateles-work", "repos", ".codex", ".claude")
)
SUPPRESS_SECONDS = 12 * 3600
RECEIPT_CLOCK_SKEW_SECONDS = 5
RECEIPT_KINDS = frozenset(("0", "alert", "card", "read_error"))


class NoNotificationTransport(RuntimeError):
    """The daemon has no configured route for an operator alert."""


def threshold(name: str, default: float) -> float:
    value = float(os.environ.get(name, str(default)))
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a nonnegative finite number")
    return value


def free_and_used() -> tuple[float, float]:
    volume = Path(os.environ.get("ATELES_DISK_WATCH_DATA_VOLUME", str(DATA_VOLUME)))
    if not volume.is_absolute() or not volume.exists():
        raise ValueError(f"data volume unavailable: {volume}")
    usage = shutil.disk_usage(volume)
    return usage.free / GIB, usage.used / GIB


def directory_sizes() -> list[tuple[str, str]]:
    known: list[tuple[str, float]] = []
    unknown: list[tuple[str, str]] = []
    for folder in WORK_DIRS:
        if not folder.exists():
            unknown.append((folder.name, "unknown (missing)"))
            continue
        try:
            result = subprocess.run(
                ["du", "-sk", str(folder)],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
            kib = int(result.stdout.split()[0])
            known.append((folder.name, kib / 1024**2))
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            unknown.append((folder.name, "unknown (du failed or timed out)"))
    known.sort(key=lambda item: item[1], reverse=True)
    # An unmeasured directory cannot be ranked, but must remain visible.
    return [(name, f"{size:.1f} GB") for name, size in known[:3]] + unknown


def send_alert(message: str) -> bool:
    repo = Path(__file__).resolve().parents[2]
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    # The launchd plist contains no transport settings. Like the other daemon
    # entry points, load the materialized shared environment before lib.notify.
    import lib.daemon_runtime  # noqa: F401,PLC0415
    from lib.notify import Notifier, Priority  # noqa: PLC0415

    notifier = Notifier()
    if not notifier.has_transport():
        raise NoNotificationTransport("no configured notification transport")
    return notifier.send(message, Priority.CRITICAL, handler="disk-watch") is True


def _valid_capacity(value: str) -> bool:
    if value == "unknown":
        return True
    try:
        number = float(value)
    except ValueError:
        return False
    return math.isfinite(number) and number >= 0


def needs_notice(free_gb: float, alert_gb: float, card_gb: float) -> bool:
    return free_gb < alert_gb or free_gb < card_gb


def last_sent_at(handle, level: str, now: float) -> float | None:
    handle.seek(0)
    last = None
    for row in csv.reader(handle):
        if len(row) != 4:
            raise ValueError("unreadable disk watch history")
        try:
            stamp = datetime.fromisoformat(row[0])
            if stamp.tzinfo is None:
                raise ValueError("timestamp lacks timezone")
            sent_at = stamp.timestamp()
        except (ValueError, OverflowError) as exc:
            raise ValueError("unreadable disk watch history") from exc
        if (
            not math.isfinite(sent_at)
            or not _valid_capacity(row[1])
            or not _valid_capacity(row[2])
            or (row[1] == "unknown") != (row[2] == "unknown")
            or row[3] not in RECEIPT_KINDS
        ):
            raise ValueError("unreadable disk watch history")
        if row[3] == level:
            if sent_at <= now + RECEIPT_CLOCK_SKEW_SECONDS:
                last = sent_at
    return last


def _run_logged(now: float | None = None) -> None:
    now = time.time() if now is None else now
    alert_gb = threshold("ATELES_DISK_WATCH_ALERT_GB", 30)
    card_gb = threshold("ATELES_DISK_WATCH_CARD_GB", 15)
    if alert_gb < card_gb:
        raise ValueError("alert threshold must be at least the card threshold")
    try:
        free_gb, used_gb = free_and_used()
        problem = needs_notice(free_gb, alert_gb, card_gb)
    except OSError:
        free_gb = used_gb = None
        problem = True

    level = (
        "read_error" if free_gb is None else "card" if free_gb < card_gb else "alert"
    )
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a+", newline="") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            try:
                previous = last_sent_at(handle, level, now)
            except (ValueError, csv.Error, UnicodeError):
                # A damaged history cannot prove that a notice was delivered.
                previous = None
            delivered = False
            delivery_failure = None
            if problem and (previous is None or now - previous >= SUPPRESS_SECONDS):
                capacity = "unknown" if free_gb is None else f"{free_gb:.1f} GB"
                kind = (
                    "CARD NEEDED: " if free_gb is not None and free_gb < card_gb else ""
                )
                largest = ", ".join(
                    f"{name}: {size}" for name, size in directory_sizes()
                )
                message = f"{kind}Mac data volume free space: {capacity}. Work directories: {largest}."
                try:
                    delivered = send_alert(message)
                except Exception as exc:
                    delivery_failure = (
                        "no configured notification transport"
                        if isinstance(exc, NoNotificationTransport)
                        else type(exc).__name__
                    )
                if not delivered and delivery_failure is None:
                    delivery_failure = "delivery not confirmed"
            handle.seek(0, os.SEEK_END)
            csv.writer(handle).writerow(
                [
                    datetime.fromtimestamp(now, timezone.utc).isoformat(),
                    "unknown" if free_gb is None else f"{free_gb:.1f}",
                    "unknown" if used_gb is None else f"{used_gb:.1f}",
                    level if delivered else "0",
                ]
            )
            handle.flush()
            os.fsync(handle.fileno())
            if delivery_failure is not None:
                raise RuntimeError(
                    f"disk-watch notification failed: {delivery_failure}"
                )
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def run(now: float | None = None) -> None:
    try:
        _run_logged(now)
    except (OSError, ValueError):
        # An unreadable journal or invalid threshold leaves suppression and
        # capacity status unknowable; send a direct operator notice.
        try:
            send_alert(
                "Disk watch could not evaluate or record free space; status unknown."
            )
        except Exception as notify_exc:
            reason = (
                "no configured notification transport"
                if isinstance(notify_exc, NoNotificationTransport)
                else type(notify_exc).__name__
            )
            print(
                f"disk-watch fallback notification failed: {reason}",
                file=sys.stderr,
            )
        raise


if __name__ == "__main__":
    run()
