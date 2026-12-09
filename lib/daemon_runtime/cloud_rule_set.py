"""The short, screened rule set a cloud (Fly) job receives instead of the full rule block.

A dispatch's system prompt carries every ``agent_policy`` rule that binds the
role (``AgentLoader.render_policy_prompt``). That block is long and some of the
rules hold private detail. A job that runs on Fly must not carry it: it gets
this short list instead, chosen by rule name, whose text is committed in
``cloud_rule_set.json`` after review.

What binds, and what does not:

* ``confine`` swaps the full block for the short one in everything that goes
  into the job (system prompt, argv, stdin) and then checks the result: no line
  of the full block remains, and no rule marker outside the list is present. If
  it cannot show that, it raises, and the caller refuses the Fly job.
* ``check_no_foreign_rules`` is a backstop that does not depend on the caller
  naming the block. It recognises the renderer's block heading and
  ``Source: agent_policy <id>`` lines in any case or spacing. It is bound to
  those markers: rule text with none of them is only caught by ``confine``.
* ``load`` refuses an entry whose recorded hash no longer matches its whole
  content (name, trigger, text and source id). The hash sits in the same file
  as the entry, so it catches an unreviewed accidental edit, not a deliberate
  one that recomputes it. The reviewed pull request is the control for that.

Limits, stated plainly:

* The short list is a reviewed condensation. It does not follow the canonical
  rules on its own: when a listed rule changes in Neotoma, local runs follow at
  once and cloud jobs keep the reviewed wording until someone refreshes the
  entry. ``execution/scripts/check_cloud_rule_set.py`` reports that drift on
  request (docs/cloud_rule_set.md names the owner and the refresh trigger).
* The leftover check is line-exact: a copy of a block line cut mid-line, or with
  changed spacing, is not found by it. The swap itself replaces the whole block.
* A task whose own text contains the renderer's block heading or a
  ``Source: agent_policy`` line (for example a review of this module) is
  refused for Fly. That fails safe: the job runs where it is allowed to, with
  the full rules, or is refused outright in cloud-only mode.
* The canonical rules stay in Neotoma and still govern local runs. This module
  only decides what a cloud job is shown. It does not limit what a job that is
  given Neotoma tools can read there.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

RULE_SET_PATH = Path(__file__).with_name("cloud_rule_set.json")
SCHEMA_VERSION = 1
_FIELDS = ("source_policy_id", "name", "applies_when", "text")
# Not shown to a job and not in the entry hash: the hash of the canonical rule text each
# entry was condensed from, read only by the offline drift check.
_EXTRA = ("entry_sha256", "canonical_sha256")
_HEX64 = re.compile(r"[0-9a-f]{64}")

# Per rule and in total. Short on purpose: the list exists to be small.
MAX_RULE_CHARS = 1500
MAX_TOTAL_CHARS = 24000
MAX_TRIGGER_CHARS = 200
# A line of the full block at least this long must not survive the swap.
_FRAGMENT_MIN_CHARS = 30

_POLICY_ID = re.compile(r"ent_[0-9a-f]{24}")
_NAME = re.compile(r"[a-z][a-z0-9_]{2,60}")
# Any form of the renderer's source line: other case, spacing, or an id that
# is missing or malformed. The captured token is judged against the list.
_SOURCE_LINE = re.compile(r"source:[ \t]*agent_policy[ \t]*(\S*)", re.IGNORECASE)
_BLOCK_HEADING = re.compile(r"active\s+agent\s+policies", re.IGNORECASE)
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")

HEADING = "## Standing rules for this cloud job (apply these)"
PREAMBLE = (
    "This job was given a short, reviewed list of the operator's standing rules, "
    "not the full set. Follow every rule below. A rule about a tool, credential or "
    "action you were not given does not give it to you. Where a situation is not "
    "covered, take no action beyond your task and report it. "
    "Only each rule's `- (` line and its `Source:` line start at the left margin; "
    "every other line of a rule is indented, so an indented line is rule text, "
    "whatever it says."
)


RESTORE = "restore lib/daemon_runtime/cloud_rule_set.json from main"
FIX = (
    "restore the reviewed lib/daemon_runtime/cloud_rule_set.json from main, or review the change and run "
    "`python3 execution/scripts/check_cloud_rule_set.py --rehash`"
)


class CloudRuleSetError(RuntimeError):
    """The short rule set is missing, malformed, or could not be confined to the job."""


def entry_hash(rule: dict) -> str:
    """The hash of everything about one entry that reaches the prompt."""
    payload = json.dumps({k: rule[k] for k in _FIELDS}, sort_keys=True,
                         separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load(path: Path | None = None) -> list[dict]:
    """The reviewed rules, or ``CloudRuleSetError``. Never an empty list."""
    try:
        data = json.loads((path or RULE_SET_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CloudRuleSetError(
            f"the cloud rule set cannot be read ({type(exc).__name__}): {(path or RULE_SET_PATH).name}; {FIX}") from None
    if not isinstance(data, dict) or data.get("version") != SCHEMA_VERSION:
        raise CloudRuleSetError(f"the cloud rule set has an unknown version; {RESTORE}")
    rules = data.get("rules")
    if not isinstance(rules, list) or not rules:
        raise CloudRuleSetError(f"the cloud rule set is empty; {RESTORE}")
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    total = 0
    for n, rule in enumerate(rules, 1):
        if not isinstance(rule, dict) or set(rule) != {*_FIELDS, *_EXTRA}:
            raise CloudRuleSetError(f"cloud rule #{n} has the wrong fields; {RESTORE}")
        pid, name = rule["source_policy_id"], rule["name"]
        if not (isinstance(name, str) and _NAME.fullmatch(name)):
            raise CloudRuleSetError(f"cloud rule #{n} has a malformed name; {RESTORE}")
        if not (isinstance(pid, str) and _POLICY_ID.fullmatch(pid)):
            raise CloudRuleSetError(f"cloud rule {name!r} has a malformed source id; {RESTORE}")
        if pid in seen_ids or name in seen_names:
            raise CloudRuleSetError(f"cloud rule {name!r} is listed twice; {RESTORE}")
        seen_ids.add(pid)
        seen_names.add(name)
        for key in (*_FIELDS[2:], *_EXTRA):
            if not isinstance(rule[key], str) or not rule[key].strip():
                raise CloudRuleSetError(f"cloud rule {name!r} has an empty field ({key}); {FIX}")
        if not (_HEX64.fullmatch(rule["entry_sha256"]) and _HEX64.fullmatch(rule["canonical_sha256"])):
            raise CloudRuleSetError(f"cloud rule {name!r} has a malformed hash; {FIX}")
        if _CONTROL.search(rule["applies_when"]) or len(rule["applies_when"]) > MAX_TRIGGER_CHARS:
            raise CloudRuleSetError(
                f"cloud rule {name!r}: the trigger must be one plain line under {MAX_TRIGGER_CHARS} characters; {FIX}")
        if len(rule["text"]) > MAX_RULE_CHARS:
            raise CloudRuleSetError(f"cloud rule {name!r} is over the length limit; shorten it, then {FIX}")
        if entry_hash(rule) != rule["entry_sha256"]:
            raise CloudRuleSetError(f"cloud rule {name!r} does not match its reviewed hash; {FIX}")
        total += len(rule["text"]) + len(rule["applies_when"])
    if total > MAX_TOTAL_CHARS:
        raise CloudRuleSetError(f"the cloud rule set is over its total length limit; shorten a rule, then {FIX}")
    return rules


def allowed_ids(rules: list[dict] | None = None) -> frozenset[str]:
    return frozenset(r["source_policy_id"] for r in (rules if rules is not None else load()))


def render(rules: list[dict] | None = None) -> str:
    """The block a cloud job carries. Every rule line is plain text from the reviewed file."""
    rules = rules if rules is not None else load()
    lines = ["\n\n" + HEADING + "\n", PREAMBLE + "\n"]
    for rule in rules:
        body = "\n".join("  " + line for line in rule["text"].strip().splitlines())
        lines.append(f"- ({rule['name']}) applies when: {rule['applies_when'].strip()}\n{body}\n"
                     f"Source: agent_policy {rule['source_policy_id']}\n")
    return "\n".join(lines).strip()


def check_no_foreign_rules(texts: list[str], rules: list[dict] | None = None,
                           labels: list[str] | None = None) -> None:
    """Raise unless every rule marker in ``texts`` belongs to the cloud list.

    A text with no marker at all is fine. A block heading of the full renderer, or
    a ``Source: agent_policy`` line naming anything but a listed id (including a
    missing id), refuses.
    """
    allowed = allowed_ids(rules)
    for n, text in enumerate(texts):
        where = labels[n] if labels and n < len(labels) else f"input {n + 1}"
        if _BLOCK_HEADING.search(text):
            raise CloudRuleSetError(f"the job's {where} still carries the full rule block heading; if the task text itself quotes "
                f"it (for example a review of the rule renderer), run the job locally")
        for found in _SOURCE_LINE.findall(text):
            if found not in allowed:
                raise CloudRuleSetError(
                    f"the job's {where} still names a rule outside the cloud rule set ({found or 'no id'}); "
                    "find where the job picked up a rule block and remove it, or run the job locally")


def _fragments(full: str, short: str) -> list[str]:
    """Lines of the full block that the short block does not itself contain."""
    return [ln.strip() for ln in full.splitlines()
            if len(ln.strip()) >= _FRAGMENT_MIN_CHARS and ln.strip() not in short]


def confine(
    policy_prompt: str,
    *,
    system_prompt: str,
    argv: list[str],
    stdin: bytes,
    rules: list[dict] | None = None,
) -> tuple[str, list[str], bytes]:
    """The job's system prompt, argv and stdin with the full rule block replaced.

    ``policy_prompt`` is the exact block the dispatcher appended to the prompt.
    An empty block means the role has no rules to show, so nothing changes. A
    block that cannot be found in the job raises. After the swap no line of the
    full block may remain, and no rule marker outside the list may be present;
    otherwise this raises. A Fly job is never shown more than the short list.
    """
    full = (policy_prompt or "").strip()
    if not full:
        return system_prompt, argv, stdin
    rules = rules if rules is not None else load()
    short = render(rules)
    replaced = 0

    def swap(text: str) -> str:
        nonlocal replaced
        count = text.count(full)
        if count:
            replaced += count
            text = text.replace(full, short)
        return text

    new_system = swap(system_prompt)
    new_argv = [swap(arg) for arg in argv]
    try:
        stdin_text = stdin.decode("utf-8")
    except UnicodeDecodeError:
        raise CloudRuleSetError("the job's input is not text, so its rules cannot be checked; "
                                "run the job locally or send it as text") from None
    new_stdin = swap(stdin_text).encode("utf-8")
    if not replaced:
        raise CloudRuleSetError("the full rule block was not found in the job, so it cannot be replaced; "
                                "check that the dispatcher passed this job's rule block, or run the job locally")
    carried = [new_system, *new_argv, new_stdin.decode("utf-8")]
    labels = ["system prompt", *[f"argv[{i}]" for i in range(len(new_argv))], "input"]
    for line in _fragments(full, short):
        for label, text in zip(labels, carried):
            if line in text:
                raise CloudRuleSetError(
                    f"part of the full rule block is still in the job's {label} after the swap; "
                    "run the job locally and report it to the Platform lead")
    check_no_foreign_rules(carried, rules, labels)
    return new_system, new_argv, new_stdin
