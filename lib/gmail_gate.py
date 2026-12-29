"""One-use approval passes for calls to the Gmail command-line client.

This module uses only the Python 3.9 standard library. The pass is deliberately
not a secret: it prevents accidental reuse, not a deliberate local bypass.
"""
import hashlib
import json
import os
import secrets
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


def is_gated_call(args):
    """Gate only ordered Gmail action words, excluding known option values."""
    words, preview = _words(args)
    service = next((index for index, word in enumerate(words)
                    if word == "gmail" or word.startswith("gmail:")), None)
    if service is None:
        return False
    if preview:
        return False
    words = words[service:]
    for call, _, _ in GATED_CALLS:
        target = call[1:]
        if target[-1] == "+":
            if any(word in HELPERS for word in words[1:]):
                return True
        elif _ordered(words[1:], target[1:]):
            return True
    return False


def _ordered(words, target):
    remaining = iter(words)
    return all(any(word == expected for word in remaining) for expected in target)


def _secure_dir(folder):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or not folder.is_dir():
        raise OSError("approval folder is not a directory")
    os.chmod(folder, 0o700)


def write_pass(session_id=None, background=False, args=None, folder=None, tool_use_id=None):
    """Write a random, private pass without retaining command text."""
    folder = Path(folder) if folder is not None else state_dir()
    _secure_dir(folder)
    record = {"time": time.time(), "session_id": session_id, "background": bool(background)}
    if tool_use_id is not None:
        record["tool_use_id"] = tool_use_id
    if args is not None:
        record["digest"] = argument_digest(args)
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


def _valid(record, session_id, args):
    if not isinstance(record, dict) or type(record.get("time")) not in (int, float):
        return False
    age = time.time() - record["time"]
    if age < 0 or age > MAX_AGE or not isinstance(record.get("background"), bool):
        return False
    stored_session = record.get("session_id")
    if stored_session is not None and not isinstance(stored_session, str):
        return False
    if stored_session and session_id and stored_session != session_id:
        return False
    digest = record.get("digest")
    if digest is not None and (not isinstance(digest, str) or digest != argument_digest(args)):
        return False
    return True


def consume_pass(args, session_id=None, folder=None):
    """Claim by atomic rename; exactly one concurrent caller can win."""
    folder = Path(folder) if folder is not None else state_dir()
    try:
        candidates = sorted(folder.glob("pass-*"))
    except OSError:
        return False
    for candidate in candidates:
        claimed = folder / ("claimed-" + secrets.token_hex(16))
        try:
            try:
                record = _read_pass(candidate)
            except (ValueError, UnicodeError, TypeError):
                record = None
            if _belongs_elsewhere(record, session_id, args):
                continue
            os.rename(candidate, claimed)
        except OSError:
            continue
        try:
            record = _read_pass(claimed)
            if not _belongs_elsewhere(record, session_id, args) and _valid(record, session_id, args):
                return True
        except (OSError, ValueError, UnicodeError, TypeError):
            pass
        finally:
            try:
                claimed.unlink(missing_ok=True)
            except IsADirectoryError:
                claimed.rmdir()  # only an empty malformed entry may be removed
    return False


def _read_pass(path):
    mode = path.lstat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o077 or mode & 0o600 != 0o600:
        return None
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def _belongs_elsewhere(record, session_id, args):
    if not isinstance(record, dict):
        return False
    owner = record.get("session_id")
    digest = record.get("digest")
    return (isinstance(owner, str) and owner and session_id and owner != session_id or
            isinstance(digest, str) and len(digest) == 64 and
            all(char in "0123456789abcdef" for char in digest) and digest != argument_digest(args))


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
            if candidate.is_symlink():
                candidate.unlink()
                continue
            with candidate.open(encoding="utf-8") as stream:
                record = json.load(stream)
            timestamp = record.get("time") if isinstance(record, dict) else None
            age = time.time() - timestamp if type(timestamp) in (int, float) else -1
            invalid = (not isinstance(record, dict) or age < 0 or age > MAX_AGE
                       or not isinstance(record.get("background"), bool))
            if invalid:
                candidate.unlink()
                continue
            same_command = (record.get("tool_use_id") == tool_use_id if tool_use_id and
                            record.get("tool_use_id") else record.get("session_id") == session_id)
            if same_command and not record["background"]:
                candidate.unlink()
        except (OSError, ValueError, UnicodeError, TypeError):
            candidate.unlink(missing_ok=True)
