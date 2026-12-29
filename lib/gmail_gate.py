"""One-use approval passes for calls to the Gmail command-line client.

This module uses only the Python 3.9 standard library. The pass is deliberately
not a secret: it prevents accidental reuse, not a deliberate local bypass.
Two approved scripts running together in one session can use each other's passes
if one starts more gated calls than approved. Deliberate bypass is not covered.
"""
import hashlib
import json
import os
import secrets
import shutil
import stat
import time
from pathlib import Path

GATED_CALLS = (
    (("gws", "gmail", "users", "drafts", "update"), "drafts update",
     "`drafts update` can consume a draft and deliver it. An inline approval for this draft is required."),
    (("gws", "gmail", "users", "drafts", "send"), "drafts send", "This delivers the draft."),
    (("gws", "gmail", "users", "drafts", "delete"), "drafts delete", "This permanently removes the draft."),
    (("gws", "gmail", "users", "messages", "send"), "messages send", "This delivers a message."),
    (("gws", "gmail", "+"), "gmail helper send", "The Gmail send and reply helpers deliver mail."),
)
HELPERS = frozenset(("+send", "+reply", "+reply-all", "+forward"))
MAX_AGE = 600
VALUE_OPTIONS = frozenset((
    "--params --json --sanitize --format --output -o --upload --api-version "
    "--page-limit --page-delay --page-size --page-token --max --query --id "
    "--to --cc --bcc --subject --body --from --attach --message-id --fields "
    "--user --account --project --upload-content-type --raw"
).split())
SWITCH_OPTIONS = frozenset((
    "--page-all --dry-run --help -h --html --headers --labels --verbose -v"
).split())


def state_dir():
    return Path.home() / ".local" / "state" / "ateles" / "gmail-gate"


def argument_digest(args):
    encoded = json.dumps(list(args), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _words(args):
    """Keep whole argv values, skipping options and their known values."""
    result = []
    unknown_option = False
    preview = False
    options_end = False
    index = 0
    while index < len(args):
        value = args[index]
        if value == "--" and not options_end:
            options_end = True
            index += 1
            continue
        if value.startswith("-") and not options_end:
            if value in VALUE_OPTIONS:
                index += 2
                unknown_option = False
            elif value in SWITCH_OPTIONS:
                if value in ("--help", "--dry-run", "-h") and not unknown_option:
                    preview = True
                unknown_option = False
                index += 1
            elif "=" in value:
                unknown_option = False
                index += 1
            else:
                unknown_option = True
                index += 1
            continue
        result.append(value)
        unknown_option = False
        index += 1
    return result, preview


def gated_action(args):
    """Name the ordered Gmail action, excluding known option values."""
    words, preview = _words(args)
    service = next((index for index, word in enumerate(words)
                    if word == "gmail" or word.startswith("gmail:")), None)
    if service is None:
        return None
    if preview:
        return None
    words = words[service:]
    for call, label, _ in GATED_CALLS:
        target = call[1:]
        if target[-1] == "+":
            if any(word in HELPERS for word in words[1:]):
                return label
        elif _ordered(words[1:], target[1:]):
            return label
    return None


def is_gated_call(args):
    return gated_action(args) is not None


def _ordered(words, target):
    remaining = iter(words)
    return all(any(word == expected for word in remaining) for expected in target)


def _secure_dir(folder):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        raise OSError("approval folder is not a directory")
    os.chmod(folder, 0o700)


def write_pass(session_id=None, background=False, args=None, folder=None, tool_use_id=None,
               actions=None):
    """Write a random, private pass without retaining command text."""
    if args is None and (not isinstance(session_id, str) or not session_id):
        raise ValueError("a session id is required for a command approval")
    folder = Path(folder) if folder is not None else state_dir()
    _secure_dir(folder)
    record = {"time": time.time(), "session_id": session_id, "background": bool(background),
              "actions": list(actions or [])}
    if tool_use_id is not None: record["tool_use_id"] = tool_use_id
    if args is not None: record["digest"] = argument_digest(args)
    token = secrets.token_hex(16)
    name = folder / ("pass-" + token)
    temporary = folder / ("new-" + token)
    descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(record, stream, separators=(",", ":"))
        os.rename(temporary, name)
        return name
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


class DamagedPassError(ValueError):
    """An approval record is damaged; no approval may be claimed."""


def _read_pass(path):
    try:
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise DamagedPassError("wrong approval record type or mode")
        with path.open(encoding="utf-8") as stream:
            record = json.load(stream)
    except FileNotFoundError: raise
    except (OSError, ValueError, UnicodeError, TypeError, RecursionError) as exc:
        raise DamagedPassError("unreadable approval record") from exc
    if (not isinstance(record, dict) or type(record.get("time")) not in (int, float)
            or not 0 <= record["time"] <= time.time() + 5
            or type(record.get("background")) is not bool
            or "session_id" not in record
            or record["session_id"] is not None and not isinstance(record["session_id"], str)
            or not isinstance(record.get("actions"), list)
            or any(not isinstance(action, str) for action in record["actions"])
            or "tool_use_id" in record and not isinstance(record["tool_use_id"], str)
            or "digest" in record and (not isinstance(record["digest"], str)
                or len(record["digest"]) != 64
                or any(char not in "0123456789abcdef" for char in record["digest"]))
            or "digest" not in record and not record["session_id"]):
        raise DamagedPassError("invalid approval record")
    return record


def consume_pass(args, session_id=None, folder=None, approval_value=None):
    """Claim by atomic rename; exactly one concurrent caller can win."""
    folder = Path(folder) if folder is not None else state_dir()
    try:
        candidates = sorted(folder.glob("pass-*"))
    except OSError:
        return False
    records = []
    for candidate in candidates:
        try:
            records.append((candidate, _read_pass(candidate)))
        except FileNotFoundError:
            continue
    for candidate, record in records:
        digest = record.get("digest")
        owner = record["session_id"]
        if time.time() - record["time"] > MAX_AGE:
            continue
        matches = (digest == argument_digest(args) and not (owner and session_id and owner != session_id)
                   if digest is not None else approval_value == "1" and session_id and owner == session_id
                   and (not record["actions"] or gated_action(args) in record["actions"]))
        if not matches:
            continue
        claimed = folder / ("claimed-" + secrets.token_hex(16))
        try:
            os.rename(candidate, claimed)
        except FileNotFoundError:
            continue
        claimed.unlink(missing_ok=True)
        return True
    return False


def cleanup_session(session_id, folder=None, tool_use_id=None):
    """Remove unused foreground passes belonging to a completed command."""
    if not session_id and not tool_use_id:
        return
    folder = Path(folder) if folder is not None else state_dir()
    for pattern in ("new-*", "claimed-*"):
        for temporary in folder.glob(pattern):
            try:
                if time.time() - temporary.lstat().st_mtime > MAX_AGE:
                    temporary.unlink()
            except OSError:
                pass
    try:
        candidates = list(folder.glob("pass-*"))
    except OSError:
        return
    for candidate in candidates:
        try:
            record = _read_pass(candidate)
            if time.time() - record["time"] > MAX_AGE:
                candidate.unlink()
                continue
            same_command = (record.get("tool_use_id") == tool_use_id if tool_use_id and
                            record.get("tool_use_id") else record.get("session_id") == session_id)
            if same_command and not record["background"]:
                candidate.unlink()
        except FileNotFoundError:
            continue
        except DamagedPassError:
            try:
                shutil.rmtree(candidate) if stat.S_ISDIR(candidate.lstat().st_mode) else candidate.unlink()
            except OSError:
                pass
