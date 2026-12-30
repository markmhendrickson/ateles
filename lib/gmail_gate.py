"""One-use approval passes for calls to the Gmail command-line client.

This module uses only the Python 3.9 standard library. The pass is deliberately
not a secret: it prevents accidental reuse, not a deliberate local bypass.
One open approval per session gives one gated call until the command ends.
Deliberate bypass and processes left running after their command ends are not covered.
"""
import hashlib
from contextlib import contextmanager
import fcntl
import json
import os
import secrets
import shutil
import re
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


class DamagedPassError(ValueError):
    """The session approval record cannot be trusted."""


class ApprovalOpen(ValueError):
    """No new approval for this session before ends_at, or before a close by hand."""

    def __init__(self, ends_at, damaged=False):
        self.ends_at = ends_at
        self.damaged = damaged
        super().__init__("the approval record of this session is damaged" if damaged
                         else "another approved command of this session is still running")


def _approval_path(folder, session_id):
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return folder / ("approval-" + digest)


def _remove(path):
    try:
        if stat.S_ISDIR(path.lstat().st_mode):
            shutil.rmtree(path)
        else:
            path.unlink()
    except FileNotFoundError:
        pass


def _is_id(value):
    return isinstance(value, str) and bool(value)


def _read_approval(path, session_id):
    try:
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
            raise DamagedPassError("wrong approval record type or mode")
        with path.open(encoding="utf-8") as stream:
            record = json.load(stream)
    except FileNotFoundError:
        raise
    except (OSError, ValueError, UnicodeError, TypeError, RecursionError) as exc:
        raise DamagedPassError("unreadable approval record") from exc
    if (not isinstance(record, dict) or type(record.get("time")) not in (int, float)
            or not 0 <= record["time"] <= time.time() + 5
            or record.get("session_id") != session_id
            or not _is_id(record.get("tool_use_id"))
            or not isinstance(record.get("actions"), list)
            or any(not isinstance(action, str) for action in record["actions"])
            or not isinstance(record.get("token"), str)
            or re.fullmatch(r"[0-9a-f]{32}", record["token"]) is None):
        raise DamagedPassError("invalid approval record")
    return record


@contextmanager
def _locked(folder):
    """Let one open or close run at a time; the lock ends with the process."""
    with open(folder / "lock", "a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def open_approval(session_id, tool_use_id, actions, folder=None):
    """Open the one window of this session for one command, or raise ApprovalOpen."""
    if not _is_id(session_id) or not _is_id(tool_use_id):
        raise ValueError("an approval needs the ids of its session and its command")
    folder = Path(folder) if folder is not None else state_dir()
    _secure_dir(folder)
    approval = _approval_path(folder, session_id)
    with _locked(folder):
        try:
            existing = _read_approval(approval, session_id)
        except FileNotFoundError:
            existing = None
        except DamagedPassError:
            existing = None
            written = approval.lstat().st_mtime
            # A date in the future (the clock was set back) gives no age; waiting for it would not end.
            if -5 <= time.time() - written <= MAX_AGE:
                raise ApprovalOpen(written + MAX_AGE, damaged=True)
            _remove(approval)
        if existing is not None:
            if time.time() - existing["time"] <= MAX_AGE:
                raise ApprovalOpen(existing["time"] + MAX_AGE)
            _remove(folder / ("pass-" + existing["token"]))
        token = secrets.token_hex(16)
        temporary = folder / ("new-" + token)
        for path, text in ((folder / ("pass-" + token), ""), (temporary, json.dumps(
                {"time": time.time(), "session_id": session_id, "tool_use_id": tool_use_id,
                 "actions": list(actions), "token": token}))):
            descriptor = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(text)
        os.replace(temporary, approval)
    return approval


def use_approval(args, session_id, approval_value, folder=None):
    """Claim only this session's pass, exactly once."""
    if approval_value != "1" or not session_id:
        return False
    folder = Path(folder) if folder is not None else state_dir()
    try:
        record = _read_approval(_approval_path(folder, session_id), session_id)
    except FileNotFoundError:
        return False
    if record["actions"] and gated_action(args) not in record["actions"]:
        return False
    claimed = folder / ("claimed-" + secrets.token_hex(16))
    try:
        os.rename(folder / ("pass-" + record["token"]), claimed)
    except FileNotFoundError:
        return False
    mode = claimed.lstat().st_mode
    _remove(claimed)
    if not stat.S_ISREG(mode) or stat.S_IMODE(mode) != 0o600:
        raise DamagedPassError("wrong pass type or mode")
    # After the claim, so that no pause before it can stretch the limit.
    return time.time() - record["time"] <= MAX_AGE


def close_approval(session_id, tool_use_id, folder=None):
    """Close this command's window and collect old temporary files.

    No tool_use_id (None) means a close by hand, which ends the session's
    approval in any state. A command that ends closes only its own approval;
    a damaged record names no owner, so it stays until then or MAX_AGE.
    """
    folder = Path(folder) if folder is not None else state_dir()
    if not session_id or not folder.is_dir():
        return
    approval = _approval_path(folder, session_id)
    with _locked(folder):
        try:
            record = _read_approval(approval, session_id)
        except FileNotFoundError:
            record = None
        except DamagedPassError:
            record = None
            if tool_use_id is None:
                _remove(approval)
        if record is not None and (
                tool_use_id is None
                or record["tool_use_id"] == tool_use_id
                or time.time() - record["time"] > MAX_AGE):
            _remove(folder / ("pass-" + record["token"]))
            _remove(approval)
        for prefix in ("approval-", "pass-", "new-", "claimed-"):
            for path in folder.glob(prefix + "*"):
                try:
                    if time.time() - path.lstat().st_mtime > MAX_AGE:
                        _remove(path)
                except OSError:
                    pass
