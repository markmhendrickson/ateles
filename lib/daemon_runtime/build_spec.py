"""
lib/daemon_runtime/build_spec.py — the light spec a build task must carry.

Operator ruling, 15 Dec 2026 ("Spec before build"): every build task carries a
light spec of three things — the goal, what is out of scope, and how we will
know it works — and the dispatcher refuses a build task without one. An urgent
fix may carry a one-line spec instead.

A build is a task whose action_type is ``open_or_merge_pr``. Everything else
passes untouched. Tasks created before the rule's start date are exempt, so
work already filed is not refused retroactively.

``check_build_spec`` is a pure function of the task snapshot (plus the action
type and the start date), so the created path and an updated-task path can both
call it and reach the same verdict.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

BUILD_ACTION_TYPE = "open_or_merge_pr"
URGENT_FIX_TAG = "urgent-fix"

# The day this rule landed. Tasks created before it are exempt.
DEFAULT_REQUIRED_FROM = date(2026, 12, 15)
REQUIRED_FROM_ENV = "APIS_BUILD_SPEC_REQUIRED_FROM"

# Snapshot fields that may carry the task's creation stamp, in order.
_CREATED_FIELDS = ("created_at", "created_date", "created")

PART_GOAL = "goal"
PART_OUT_OF_SCOPE = "out of scope"
PART_DONE = "how we know it works"
PARTS = (PART_GOAL, PART_OUT_OF_SCOPE, PART_DONE)

# A label starts a line: optional indentation and markdown markers (heading,
# bullet, quote, bold) before it. Labels marked "loose" may run straight into
# their text ("Do not touch X", "Done when CI is green"); the rest need a
# separator (":" or a dash) or the end of the line, so an ordinary sentence
# that begins with "Goal" or "Limits" is not mistaken for a label.
_LEAD = r"(?:^|\n)[ \t]*(?:[#>*\-+][ \t#>*\-+]*|\d+[.)][ \t]*)?(?:\*\*|__)?"
_SEP = r"[ \t]*(?:\*\*|__)?[ \t]*(?::|—|–|-(?=\s)|$)"
_LABELS = {
    PART_GOAL: (r"spec for this task[ \t]*:[ \t]*goals?|goals?", ""),
    PART_OUT_OF_SCOPE: (r"out[ \t-]+of[ \t-]+scope|limits", r"do not|don't"),
    PART_DONE: (
        r"how we(?: will)? know(?: it works)?|acceptance(?: criteria| tests?)?|done",
        r"done when|done means",
    ),
}


def _label_re(strict: str, loose: str, lead: str) -> re.Pattern[str]:
    alternatives = [f"(?:{strict}){_SEP}"]
    if loose:
        alternatives.append(rf"(?:{loose})\b")
    return re.compile(lead + "(?:" + "|".join(alternatives) + ")", re.I | re.M)


_LINE_LABELS = {part: _label_re(s, l, _LEAD) for part, (s, l) in _LABELS.items()}
# Inside a "Spec for this task:" line the other two parts may follow on the same
# line, each after a sentence end ("GOAL: x. OUT OF SCOPE: y. HOW WE KNOW: z").
_SPEC_LINE = re.compile(r"(?:^|\n|[.;!?][ \t]+)[ \t]*spec for this task[ \t]*:([^\n]*)", re.I)
_INLINE_SEP = r"[ \t]*(?:\*\*|__)?[ \t]*(?::|—|–|-(?=\s))"
_INLINE_LABELS = {
    part: re.compile(r"(?:^|[.;!?][ \t]+)(?:" + _LABELS[part][0] + ")" + _INLINE_SEP, re.I)
    for part in (PART_OUT_OF_SCOPE, PART_DONE)
}
_INLINE_LABELS[PART_GOAL] = re.compile(r"^[ \t]*goals?" + _INLINE_SEP, re.I)
_URGENT_SPEC_LINE = re.compile(r"(?:^|\n)[ \t]*(?:\*\*)?spec(?:\*\*)?[ \t]*:[ \t]*\S", re.I)


@dataclass(frozen=True)
class BuildSpecVerdict:
    """``ok`` False only for a build task that must not be dispatched.

    ``applies`` is False when the rule does not cover the task at all (not a
    build, or created before the start date); ``missing`` names the absent
    parts in a fixed order; ``reason`` is one plain sentence for the notice.
    """

    ok: bool
    applies: bool
    missing: tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""


def required_from(env: dict | None = None) -> date | None:
    """The rule's start date from ``APIS_BUILD_SPEC_REQUIRED_FROM`` (YYYY-MM-DD),
    defaulting to the day it landed. A malformed value returns None, which
    exempts nothing: the rule then covers every build task (fail closed)."""
    raw = (os.environ if env is None else env).get(REQUIRED_FROM_ENV, "")
    raw = str(raw or "").strip()
    if not raw:
        return DEFAULT_REQUIRED_FROM
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def created_on(snapshot: dict, created_at: object = "") -> date | None:
    """The UTC date the task was created, or None when no stamp is readable.

    ``created_at`` is the entity's own stamp when the caller read it beside the
    snapshot (Neotoma returns it at the top level, not inside the snapshot); it
    wins over any creation field the snapshot itself carries."""
    for value in (created_at, *(snapshot.get(name) for name in _CREATED_FIELDS)):
        if isinstance(value, bool) or value in (None, ""):
            continue
        try:
            if isinstance(value, (int, float)):
                stamp = datetime.fromtimestamp(float(value), tz=timezone.utc)
            else:
                text = str(value).strip()
                if text.endswith("Z"):
                    text = text[:-1] + "+00:00"
                stamp = datetime.fromisoformat(text)
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
            return stamp.astimezone(timezone.utc).date()
        except (ValueError, OverflowError, OSError):
            continue
    return None


def _task_text(snapshot: dict) -> str:
    parts = [snapshot.get(name) for name in ("description", "body")]
    return "\n".join(p for p in parts if isinstance(p, str) and p.strip())


def _tags(snapshot: dict) -> set[str]:
    tags = snapshot.get("tags")
    if isinstance(tags, str):
        tags = [t for t in re.split(r"[,\s]+", tags) if t]
    if not isinstance(tags, list):
        return set()
    return {t.strip().lower() for t in tags if isinstance(t, str)}


def missing_parts(text: str) -> tuple[str, ...]:
    """Which of the three spec parts *text* lacks, in ``PARTS`` order."""
    inline = [m.group(1) for m in _SPEC_LINE.finditer(text)]
    found = set()
    for part in PARTS:
        if _LINE_LABELS[part].search(text) or any(
            _INLINE_LABELS[part].search(line) for line in inline
        ):
            found.add(part)
    return tuple(p for p in PARTS if p not in found)


_FROM_ENV = object()


def check_build_spec(
    snapshot: dict, action_type: str | None, *, created_at: object = "",
    required_from_date: "date | None | object" = _FROM_ENV,
) -> BuildSpecVerdict:
    """Whether a task may be dispatched as far as the light spec is concerned.

    ``action_type`` is the task's action as the dispatcher reads it (declared,
    else the owner's prior). Only ``open_or_merge_pr`` is covered. A task with
    no readable creation stamp is covered (fail closed): the exemption is for
    tasks known to predate the rule. ``required_from_date`` overrides the
    configured start date (None: no exemption).
    """
    if str(action_type or "").strip().lower() != BUILD_ACTION_TYPE:
        return BuildSpecVerdict(ok=True, applies=False)
    start = required_from() if required_from_date is _FROM_ENV else required_from_date
    created = created_on(snapshot, created_at)
    if start is not None and created is not None and created < start:
        return BuildSpecVerdict(ok=True, applies=False)

    text = _task_text(snapshot)
    missing = missing_parts(text)
    if not missing:
        return BuildSpecVerdict(ok=True, applies=True)
    urgent = URGENT_FIX_TAG in _tags(snapshot)
    if urgent and _URGENT_SPEC_LINE.search(text):
        return BuildSpecVerdict(ok=True, applies=True)
    if urgent:
        reason = ("an urgent fix needs a line starting 'Spec:' with one sentence, or the full "
                  "spec; missing: " + ", ".join(missing))
    else:
        reason = ("the description has no light spec: missing " + ", ".join(missing)
                  + ". Add a line for each, starting 'Goal:', 'Out of scope:' and "
                  "'How we know:'")
    return BuildSpecVerdict(ok=False, applies=True, missing=missing, reason=reason)
