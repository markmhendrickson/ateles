"""Private reviews: is this pull request flagged private-review, and where its
full verdict text is kept.

One question, asked by every path that posts reviewer text to a PR: "is this
PR private-review?" The flag is a Neotoma ``task`` carrying the tag
``private-review`` with a ``repository`` (``owner/name``, compared
case-insensitively, see below) and an
integer ``pr_number``. It is never a
GitHub label: a label is visible on the PR and anyone with triage rights can
remove it.

Repository identity. GitHub resolves ``Owner/App`` and ``owner/app`` to the
same pull request, so the flag is keyed on ONE normalized spelling: lowercase
``owner/name`` (`normalize_repository`). The lookup does not filter on
``repository`` server-side (an exact ``eq`` would miss a flag stored in another
case); it reads task pages without snapshot filters and compares each row's
normalized repository and PR number locally. A stored repository that does not
normalize is a malformed row: UNKNOWN. Every pattern is applied to the
whole value (``re.fullmatch``), so surrounding whitespace or a trailing line
boundary is malformed, never trimmed.

PUBLIC has one positive path (`_answer_public`): it is returned only when
every check of a `_PublicProof` is explicitly true. Every other outcome,
including an exception anywhere in the lookup, is UNKNOWN.

The answer has three values, and only one of them allows posting:

* ``public``  — the lookup completed and found no flag. Post as today.
* ``private`` — a flag task matches exactly. Post no reviewer text; only the
  stub `post_lens_verdict.py` composes from structured values.
* ``unknown`` — the lookup could not be completed: no Neotoma configuration,
  an HTTP or transport error, a timeout, a truncated or malformed result, a
  page saying ``has_more: true`` with no cursor, a cursor that is not a
  non-empty bounded string of printable ASCII without spaces, a repeated
  cursor, a row identity of the same shape that is malformed, a scan that lost or repeated rows on every one of its attempts
  (`private_review_status`), a task tagged private-review whose repository is
  not a string or whose PR number is not a strict integer (a tagged task with
  NEITHER key names no pull request and is ignored), or a task whose ``tags``
  value is present but unreadable (``null`` included; `task_tags`). A string
  ``tags`` value is read only as a JSON array of strings or as a plain
  comma-separated list of simple tags; any other string syntax is unreadable.
  The private-review tag must be a whole element, spelled exactly; an
  element that reads as it in another spelling (case, whitespace, fullwidth
  or other compatibility forms, another dash) is unreadable. Only an absent ``tags`` key,
  an empty list or a blank string means no tags. A task whose tags are valid
  and lack the private-review tag is unrelated, whatever its repository or PR
  number (`classify_task_row`). Post NOTHING.

Completion. The task query pages by a keyset cursor; the first page fixes one
completeness contract for the whole scan (`_scan_tasks`). When it carries a
``total``, every page must carry one, totals never decrease, and the unique rows
read when the cursor ends must equal the final total exactly: ``total`` grows
while tasks are created mid-scan, and a task created BEFORE the cursor (ids are
hash-based) is never read, so the rows read fall short of the total. A short
count, a surplus or a decreasing total restarts the scan (bounded by
``MAX_SCAN_RESTARTS``, then UNKNOWN). A total that appears or disappears
mid-scan is UNKNOWN. When the first page has no ``total``, only a single short
page with ``has_more: false`` is complete; a scan that pages on is UNKNOWN.

Every PR number read back from Neotoma is compared as a strict integer
(`is_strict_int`): a boolean (``True == 1`` in Python), a numeric-looking
string, a float or None never matches. A flag row carrying such a value makes
the lookup UNKNOWN rather than skipping the row, so a flag stored in an
unexpected shape withholds posting instead of reading as public.

Unknown is never treated as public (docs/foundation/principles.md, fail closed
on the field that carries the safety meaning): a lookup failure that read as
"not flagged" would publish exactly the text the flag exists to hold back.

The full text of a flagged PR's verdict goes into the EXISTING ``pr_review``
entity type, with the fields the dispatcher already writes and reads back
(``store_private_verdict``). ``finding_ids`` is reserved for parsed review
findings, so this writer leaves it empty. The SHA-256 of the body is verified
against the read-back ``content``; no new schema or field is introduced. A
store that reports any undeclared field, or whose read-back differs from what
was sent, raises, and the caller posts nothing.

Read the flag at the sink. A posting path asks again immediately before each
call that publishes, never reusing an earlier answer across writes
(`post_lens_verdict.post_verdict` before its POST/PATCH,
`harness_lens_runner.post_verdict` before every attempt, the dispatcher's
`_publish_reviewer_text` before each comment write and its formal-review
payload builder at the review POST, and `loxia_review` at its comment write). The boundary that
remains is the gap between that last read and GitHub accepting the write: a flag
added inside it is not seen. Nothing in this module can close that gap, because
the flag store and GitHub share no transaction.

Transport is ``lib.capabilities.neotoma_http`` (no hardcoded host, never
follows a redirect, never prints the token). Callers may pass ``request`` to
substitute it; tests do.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote

PRIVATE_REVIEW_TAG = "private-review"

PUBLIC = "public"
PRIVATE = "private"
UNKNOWN = "unknown"

# Neotoma's query page size. A full last page needs a total (or has_more:
# false) to prove the read complete.
QUERY_LIMIT = 100
# An unbounded or cyclic continuation must never keep a posting path waiting.
MAX_QUERY_PAGES = 500
# A scan that lost or repeated rows is re-run from the first page this many
# more times before the answer is UNKNOWN.
MAX_SCAN_RESTARTS = 2
# Above JSON's interoperable integer range, a numeric identity is not safe to
# compare across the Neotoma and GitHub surfaces.
MAX_PR_NUMBER = 2**53 - 1
LOOKUP_TIMEOUT_SECONDS = 15.0

PRIVATE_DETAILS_SENTENCE = "Details held privately."

# Every pattern below is applied with ``fullmatch`` only: the whole value must
# match, with nothing before or after it (no trailing line boundary).
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_SHA40_RE = re.compile(r"[0-9a-f]{40}")
# An opaque continuation cursor or a row identity: printable ASCII with no
# space, bounded.
_CURSOR_RE = re.compile(r"[\x21-\x7e]{1,1024}")
_ENTITY_ID_RE = re.compile(r"[\x21-\x7e]{1,256}")
# One item of a legacy comma-separated tags string. ASCII only, so no other
# punctuation, quote, bracket, brace, backslash or whitespace can appear.
_SIMPLE_TAG_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
MAX_LEGACY_TAGS = 64
# One element of a list-typed ``tags`` value: non-empty and bounded.
MAX_TAG_CHARS = 256
MAX_LEGACY_TAGS_CHARS = 4096

Request = Callable[..., Any]


class PrivateReviewError(RuntimeError):
    """The private record could not be written and confirmed; post nothing."""


@dataclass(frozen=True)
class Answer:
    """The flag lookup's answer for one PR, and why."""

    status: str
    reason: str

    @property
    def may_post_reviewer_text(self) -> bool:
        """True only when the lookup completed and found no flag."""
        return self.status == PUBLIC

    @property
    def is_private(self) -> bool:
        return self.status == PRIVATE


def _default_request(method: str, path: str, body: dict | None = None, **kwargs: Any) -> Any:
    # Looked up at call time so a test (or the apis conftest) that replaces
    # `neotoma_http.request_json` is honoured.
    from lib.capabilities import neotoma_http  # noqa: PLC0415

    return neotoma_http.request_json(method, path, body, timeout=LOOKUP_TIMEOUT_SECONDS, **kwargs)


def normalize_repository(repo: object) -> str | None:
    """The one spelling of a repository: lowercase ``owner/name``.

    GitHub owner and repository names are case-insensitive, so every case
    variant names the same pull request. None when *repo* is not a string of
    the ``owner/name`` shape."""
    if not isinstance(repo, str) or not _REPO_RE.fullmatch(repo):
        return None
    return repo.lower()


def flag_query(repo: str, pr: int) -> dict:
    """Unfiltered task query; no server predicate may hide a malformed flag."""
    return {
        "entity_type": "task",
        "include_snapshots": True,
        "limit": QUERY_LIMIT,
    }


def snapshot_of(row: object) -> dict | None:
    """The field map of a Neotoma entity row, or None when it has none."""
    if not isinstance(row, dict):
        return None
    outer = row.get("snapshot", row)
    if not isinstance(outer, dict):
        return None
    inner = outer.get("snapshot")
    return inner if isinstance(inner, dict) else outer


def _query_row_snapshot(row: object) -> dict | None:
    """The field map of a query row, or None when the snapshot is unreadable."""
    if not isinstance(row, dict):
        return None
    snap = row.get("snapshot")
    if not isinstance(snap, dict):
        return None
    if "snapshot" in snap:
        snap = snap["snapshot"]
        if not isinstance(snap, dict):
            return None
    return snap


def task_tags(snap: dict) -> list[str] | None:
    """The tags of a task snapshot, or None when the field is unreadable.

    The one rule both response validation paths apply: an ABSENT ``tags`` key
    or an empty list means no tags; a list of strings is the tags. Older tasks
    store a string, read in exactly two syntaxes (`_legacy_string_tags`).
    Anything else (``None``, a number, a dict, bytes, a list holding a
    non-string, any other string syntax) is unreadable, so a row carrying it
    makes the lookup UNKNOWN rather than reading as untagged and therefore
    PUBLIC."""
    if "tags" not in snap:
        return []
    tags = snap["tags"]
    if isinstance(tags, str):
        parsed = _legacy_string_tags(tags)
    elif isinstance(tags, list) and all(
        isinstance(tag, str) and 0 < len(tag) <= MAX_TAG_CHARS and _is_one_clean_line(tag)
        for tag in tags
    ):
        parsed = tags
    else:
        return None
    if parsed is None or any(_is_near_flag_tag(tag) for tag in parsed):
        return None
    return parsed


def _is_near_flag_tag(tag: str) -> bool:
    """True when *tag* is not exactly the private-review tag but reads as it.

    The flag tag is compared by exact string equality, so a spelling that a
    person would read as the same tag (other case, surrounding or inner
    whitespace, compatibility forms such as fullwidth letters, another dash
    or an underscore, any control or format character) is unreadable rather
    than unrelated: the row makes the lookup UNKNOWN. Two spellings read the
    same when their letters and digits agree after compatibility
    normalization and case folding."""
    if tag == PRIVATE_REVIEW_TAG:
        return False
    return _letters_and_digits(tag) == _letters_and_digits(PRIVATE_REVIEW_TAG)


def _letters_and_digits(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(ch for ch in folded if ch.isalnum())


def _is_one_clean_line(text: str) -> bool:
    """True only when *text* holds no line boundary and no control, format or
    separator character.

    One check for every tag reader: ``str.splitlines`` names every line
    boundary Python knows (LF, CR, VT, FF, FS, GS, RS, NEL, LS, PS), and the
    category test covers every other control (Cc), format (Cf), line (Zl) and
    paragraph (Zp) separator character."""
    if text and text.splitlines() != [text]:
        return False
    return not any(unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") for ch in text)


def _legacy_string_tags(text: str) -> list[str] | None:
    """A string-typed ``tags`` value, or None when its syntax is unsupported.

    Fail closed: only two syntaxes are read. (1) A JSON array whose elements
    are all strings, written without escape sequences. (2) A plain
    comma-separated list in which every item, trimmed, is a simple tag
    (`_SIMPLE_TAG_RE`). Either holds at most `MAX_LEGACY_TAGS` items and the
    whole string at most `MAX_LEGACY_TAGS_CHARS` characters; a blank string is
    no tags. Every other form (another bracket or brace form, quoting, escapes,
    empty items, nested or non-string JSON, any line boundary or control,
    format or separator character (`_is_one_clean_line`, checked on the whole
    string before either syntax is parsed)) is None."""
    if len(text) > MAX_LEGACY_TAGS_CHARS or not _is_one_clean_line(text):
        return None
    # Only the ASCII space is trimmed; any other whitespace fails the item
    # pattern below.
    text = text.strip(" ")
    if not text:
        return []
    if text.startswith("["):
        if "\\" in text:
            return None
        try:
            parsed = json.loads(text)
        except ValueError:
            return None
        if (
            not isinstance(parsed, list)
            or len(parsed) > MAX_LEGACY_TAGS
            or not all(isinstance(tag, str) and 0 < len(tag) <= MAX_TAG_CHARS for tag in parsed)
        ):
            return None
        return parsed
    items = [item.strip(" ") for item in text.split(",")]
    if len(items) > MAX_LEGACY_TAGS or not all(_SIMPLE_TAG_RE.fullmatch(item) for item in items):
        return None
    return items


def classify_task_row(snap: dict) -> tuple[str | None, str | None, list[str]]:
    """The one row rule both validation paths apply.

    Returns ``(problem, repository, tags)``. A task can flag a PR only if its
    tags carry the private-review tag, so a task whose tags are valid and do
    not carry it is unrelated (``repository`` None, no problem) whatever its
    ``repository`` or ``pr_number`` say. Malformed tags, or a flagged task
    whose repository or PR number is malformed or missing, is a ``problem``:
    the lookup is UNKNOWN; a flagged task with neither key names no PR and is
    unrelated. Otherwise ``repository`` is the normalized one."""
    tags = task_tags(snap)
    if tags is None:
        return "flag lookup returned a row with a malformed tags field", None, []
    if PRIVATE_REVIEW_TAG not in tags:
        return None, None, tags
    if "repository" not in snap and "pr_number" not in snap:
        # A tagged task with neither identity key names no pull request (a
        # private operational task can carry the tag): unrelated.
        return None, None, tags
    stored = normalize_repository(snap.get("repository"))
    if stored is None:
        return "flag lookup returned a row with a malformed repository", None, tags
    if not _valid_pr_number(snap.get("pr_number")):
        return "flag lookup returned a row with a malformed PR number", None, tags
    return None, stored, tags


def is_strict_int(value: object) -> bool:
    """True only for a real ``int``: never a bool, a string, a float or None."""
    return type(value) is int


def _valid_pr_number(value: object) -> bool:
    return is_strict_int(value) and 1 <= value <= MAX_PR_NUMBER


def _pr_matches(value: object, pr: int) -> bool:
    """An exact PR-number match on a value read back from Neotoma.

    ``True == 1`` and ``1.0 == 1`` in Python, and ``"1"`` is the same number
    to a reader, so each is refused rather than compared."""
    return _valid_pr_number(value) and _valid_pr_number(pr) and value == pr


@dataclass(frozen=True)
class _PublicProof:
    """Every check a PUBLIC answer needs, each recorded as an explicit True.

    `_answer_public` is the ONE place that builds a PUBLIC answer, and it does
    so only when every field here is the literal ``True``; any other value,
    including a check left at its default, is UNKNOWN."""

    repository_canonical: bool = False
    flag_repositories_canonical: bool = False
    pr_number_valid: bool = False
    tags_well_formed: bool = False
    page_complete: bool = False
    flag_absent: bool = False


def _answer_public(proof: _PublicProof) -> Answer:
    """The single positive path to PUBLIC. Anything short of a fully proven
    read is UNKNOWN."""
    if type(proof) is _PublicProof and all(
        getattr(proof, name) is True for name in _PublicProof.__dataclass_fields__
    ):
        return Answer(PUBLIC, "no private-review task names this PR")
    return Answer(UNKNOWN, "flag lookup could not prove this PR unflagged")


def answer_from_response(repo: str, pr: int, data: object) -> Answer:
    """Classify one query response. Never raises. Anything short of a complete,
    well-formed read is UNKNOWN; PUBLIC is reached only through
    `_answer_public`."""
    try:
        return _answer_from_response(repo, pr, data)
    except Exception as exc:  # noqa: BLE001 — an unreadable answer is UNKNOWN
        return Answer(UNKNOWN, f"flag lookup could not be classified ({type(exc).__name__})")


def _answer_from_response(repo: str, pr: int, data: object) -> Answer:
    if not isinstance(data, dict):
        return Answer(UNKNOWN, "flag lookup returned a malformed response")
    rows = data.get("entities")
    if not isinstance(rows, list):
        return Answer(UNKNOWN, "flag lookup returned no entity list")
    total = data.get("total")
    has_more = data.get("has_more")
    next_cursor = data.get("next_cursor")
    if next_cursor is not None:
        if isinstance(next_cursor, str) and _CURSOR_RE.fullmatch(next_cursor):
            return Answer(UNKNOWN, "flag lookup result is truncated")
        return Answer(UNKNOWN, "flag lookup result is malformed (next_cursor)")
    if has_more is not None and type(has_more) is not bool:
        return Answer(UNKNOWN, "flag lookup result is malformed (has_more)")
    if has_more is True:
        return Answer(UNKNOWN, "flag lookup result is truncated")
    if total is not None:
        if type(total) is not int or total != len(rows):
            return Answer(UNKNOWN, "flag lookup result is truncated or malformed (total)")
    elif has_more is not False:
        # Neither an integer total nor an explicit has_more: false. Nothing says
        # these rows are all of them, so "no flag among them" proves nothing.
        return Answer(UNKNOWN, "flag lookup result carries no completeness signal")
    if len(rows) >= QUERY_LIMIT and total is None:
        return Answer(UNKNOWN, "flag lookup result may be truncated")
    page_complete = (
        (type(total) is int and total == len(rows))
        or (total is None and has_more is False and len(rows) < QUERY_LIMIT)
    )
    want = normalize_repository(repo)
    if want is None:
        return Answer(UNKNOWN, "repository is not owner/name")
    if not _valid_pr_number(pr):
        return Answer(UNKNOWN, "PR number is not a positive integer")
    # Validate every row before classifying any of them: a matching flag
    # followed by a malformed row is still an incomplete read, so it must be
    # UNKNOWN rather than a short-circuited PRIVATE.
    checked: list[tuple[str, dict, list[str]]] = []
    tags_read = 0
    for row in rows:
        snap = _query_row_snapshot(row)
        if snap is None:
            return Answer(UNKNOWN, "flag lookup returned a malformed row")
        problem, stored, tags = classify_task_row(snap)
        if problem is not None:
            return Answer(UNKNOWN, problem)
        tags_read += 1
        if stored is None:
            continue  # unrelated: valid tags without the private-review tag
        checked.append((stored, snap, tags))
    matches = [
        tags for stored, snap, tags in checked
        if stored == want and _pr_matches(snap.get("pr_number"), pr)
    ]
    if matches:
        if all(PRIVATE_REVIEW_TAG in tags for tags in matches):
            return Answer(PRIVATE, f"a task tagged {PRIVATE_REVIEW_TAG} names {want}#{pr}")
        return Answer(UNKNOWN, "flag lookup matched a row it could not classify")
    return _answer_public(_PublicProof(
        repository_canonical=normalize_repository(want) == want,
        flag_repositories_canonical=all(
            normalize_repository(stored) == stored for stored, _snap, _tags in checked
        ),
        pr_number_valid=_valid_pr_number(pr),
        tags_well_formed=tags_read == len(rows),
        page_complete=page_complete,
        flag_absent=not matches,
    ))


def private_review_status(repo: str, pr: int, *, request: Request | None = None) -> Answer:
    """Is ``repo``#``pr`` private-review? Never raises; failure is UNKNOWN.

    The task query pages by a keyset cursor, so the end of the cursor is the
    end of the scan (`_scan_tasks`). A scan that lost rows or repeated one is
    restarted from the first page, at most `MAX_SCAN_RESTARTS` times."""
    try:
        return _private_review_status(repo, pr, request)
    except Exception as exc:  # noqa: BLE001 — an unreadable answer is UNKNOWN
        return Answer(UNKNOWN, f"flag lookup failed ({type(exc).__name__})")


def _private_review_status(repo: str, pr: int, request: Request | None) -> Answer:
    repo = normalize_repository(repo)
    if repo is None:
        return Answer(UNKNOWN, "repository is not owner/name")
    if not _valid_pr_number(pr):
        return Answer(UNKNOWN, "PR number is not a positive integer")
    call = request or _default_request
    for _attempt in range(1 + MAX_SCAN_RESTARTS):
        outcome = _scan_tasks(call, repo, pr)
        if isinstance(outcome, Answer):
            return outcome
        reason = outcome
    return Answer(UNKNOWN, f"{reason}, after {MAX_SCAN_RESTARTS} restarts")


def _scan_tasks(call: Request, repo: str, pr: int) -> Answer | str:
    """One full scan of the task query. Returns the final Answer, or a reason
    string when the scan should be restarted (rows lost or repeated).

    Completion contract, fixed by the FIRST page for the whole scan:

    * Counted scan (the first page carries ``total``): every page carries an
      integer ``total``; totals never decrease; the unique rows read never
      exceed the current page's total; and when a page with no ``next_cursor``
      and no ``has_more: true`` ends the scan, the unique rows read equal the
      final page's total exactly. ``total`` grows while tasks are created
      mid-scan, and the cursor orders by hash-based entity id, so a task created
      mid-scan is either above the cursor (read, and counted in both numbers) or
      below it (unread, so the rows read fall short of the final total). A
      short count, a surplus or a decreasing total restarts the scan.
    * Uncounted scan (the first page has no ``total``): only a single page with
      no ``next_cursor``, ``has_more: false`` and fewer than `QUERY_LIMIT` rows
      is complete. A page that continues, or a later page that adds a total,
      has no proof of completeness: UNKNOWN.

    Cursors are opaque, so "backwards" is observed as a repeated cursor
    (UNKNOWN) or a repeated row identity (restart)."""
    rows: list = []
    seen_ids: set[str] = set()
    seen_cursors: set[str] = set()
    cursor: str | None = None
    counted = False
    last_total: int | None = None
    page_count = 0
    while True:
        page_count += 1
        if page_count > MAX_QUERY_PAGES:
            return Answer(UNKNOWN, "flag lookup exceeded the page budget")
        body = flag_query(repo, pr)
        if cursor is not None:
            body["cursor"] = cursor
        try:
            data = call("POST", "/entities/query", body)
        except Exception as exc:  # noqa: BLE001 — any failed page is unknown
            return Answer(UNKNOWN, f"flag lookup failed ({type(exc).__name__})")
        if not isinstance(data, dict) or not isinstance(data.get("entities"), list):
            return Answer(UNKNOWN, "flag lookup returned a malformed page")
        page = data["entities"]
        if len(page) > QUERY_LIMIT or (
            data.get("truncated") is not None and data["truncated"] is not False
        ):
            return Answer(UNKNOWN, "flag lookup returned a truncated page")
        if data.get("complete") is not None and data["complete"] is not True:
            return Answer(UNKNOWN, "flag lookup returned an incomplete page")
        total = data.get("total")
        if total is not None and (type(total) is not int or total < 0):
            return Answer(UNKNOWN, "flag lookup returned a malformed total")
        if page_count == 1:
            counted = total is not None
        elif counted != (total is not None):
            # The first page fixes the contract for the whole scan: a total
            # that appears or disappears later proves nothing about the rows.
            return Answer(UNKNOWN, "flag lookup total appeared or disappeared mid-scan")
        if counted:
            if last_total is not None and total < last_total:
                return "flag lookup total decreased mid-scan"
            last_total = total
        has_more = data.get("has_more")
        if has_more is not None and type(has_more) is not bool:
            return Answer(UNKNOWN, "flag lookup returned a malformed has_more")
        next_cursor = data.get("next_cursor")
        if next_cursor is not None and not (
            isinstance(next_cursor, str) and _CURSOR_RE.fullmatch(next_cursor)
        ):
            return Answer(UNKNOWN, "flag lookup returned a malformed cursor")
        if has_more is False and next_cursor is not None:
            return Answer(UNKNOWN, "flag lookup continuation disagrees with has_more")
        for row in page:
            if not isinstance(row, dict) or row.get("entity_type", "task") != "task":
                return Answer(UNKNOWN, "flag lookup returned a non-task row")
            snap = _query_row_snapshot(row)
            if snap is None:
                return Answer(UNKNOWN, "flag lookup returned a malformed row")
            problem, _stored, _tags = classify_task_row(snap)
            if problem is not None:
                return Answer(UNKNOWN, problem)
            row_id = row.get("entity_id")
            if not isinstance(row_id, str) or not _ENTITY_ID_RE.fullmatch(row_id):
                return Answer(UNKNOWN, "flag lookup returned a row with no identity")
            if row_id in seen_ids:
                return "flag lookup returned a repeated row identity"
            seen_ids.add(row_id)
        rows.extend(page)
        if counted and len(rows) > last_total:
            return "flag lookup returned more rows than its total"
        if next_cursor is None:
            if has_more is True:
                return Answer(UNKNOWN, "flag lookup says there is more but gives no cursor")
            if not counted and (has_more is not False or page_count > 1 or len(page) >= QUERY_LIMIT):
                # Without a total, only one short page that says has_more:
                # false proves the read complete.
                return Answer(UNKNOWN, "flag lookup has no completeness signal")
            if counted and len(rows) != last_total:
                return "flag lookup missed rows (fewer than the final total)"
            return answer_from_response(repo, pr, {"entities": rows, "total": len(rows)})
        if not counted:
            return Answer(UNKNOWN, "flag lookup pages on without a total")
        if next_cursor in seen_cursors or not page:
            return Answer(UNKNOWN, "flag lookup continuation is empty or repeated")
        seen_cursors.add(next_cursor)
        cursor = next_cursor


# ── the private record ─────────────────────────────────────────────────────


def body_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _has_unknown_fields(value: object) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "unknown_fields_count" and not (item is None or type(item) is int and item == 0):
                return True
            if key == "unknown_fields" and item:
                return True
            if _has_unknown_fields(item):
                return True
    elif isinstance(value, list):
        return any(_has_unknown_fields(item) for item in value)
    return False


def private_verdict_entity(
    *, repo: str, pr: int, head: str, lens: str, agent: str, verdict: str,
    body: str,
) -> dict:
    """The ``pr_review`` row holding a flagged PR's full verdict text.

    Deterministic (no timestamp): a rerun after a crash between the store and
    the post sends the same payload under the same idempotency key, so it is
    a replay rather than a conflicting write."""
    return {
        "entity_type": "pr_review",
        "repository": repo,
        "pr_number": pr,
        "review_lens": lens,
        "reviewer_agent": agent,
        "head_sha": head,
        "verdict": verdict,
        "status": "live",
        "content": body,
        "finding_ids": [],
        "generated_by": agent,
    }


def store_private_verdict(
    *, repo: str, pr: int, head: str, lens: str, agent: str, verdict: str,
    body: str, request: Request | None = None,
) -> tuple[str, str]:
    """Store the full verdict and confirm it by reading it back.

    Returns ``(entity_id, sha256_hex)``. Raises `PrivateReviewError` on any
    failure: a failed or partial store, an undeclared field, a missing entity
    id, a failed read-back, or a read-back whose text, hash or identifying
    fields differ from what was sent.
    """
    repo = normalize_repository(repo)
    if repo is None:
        raise PrivateReviewError("repository is not owner/name")
    if not _valid_pr_number(pr):
        raise PrivateReviewError("PR number is not a positive integer")
    if not isinstance(head, str) or not _SHA40_RE.fullmatch(head):
        raise PrivateReviewError("head is not a full 40-hex commit SHA")
    if not body:
        raise PrivateReviewError("the verdict body is empty")
    call = request or _default_request
    entity = private_verdict_entity(
        repo=repo, pr=pr, head=head, lens=lens, agent=agent, verdict=verdict,
        body=body,
    )
    digest = body_sha256(body)
    # Keep retries of this record shape separate from earlier writes that put
    # the digest in finding_ids under the same body-based key.
    key = f"private-review-findings-v2-{repo}-{pr}-{lens}-{head[:12]}-{digest[:16]}"
    try:
        result = call("POST", "/store", {"entities": [entity], "idempotency_key": key})
    except Exception as exc:  # noqa: BLE001
        raise PrivateReviewError(f"the private record could not be stored ({type(exc).__name__})") from None
    if not isinstance(result, dict) or result.get("success") is False:
        raise PrivateReviewError("the private record store did not succeed")
    if _has_unknown_fields(result):
        raise PrivateReviewError("the private record store reported undeclared fields")
    rows = result.get("entities")
    entity_id = rows[0].get("entity_id") if isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict) else None
    if not isinstance(entity_id, str) or not entity_id:
        raise PrivateReviewError("the private record store returned no single entity id")
    try:
        back = call("GET", "/entities/" + quote(entity_id, safe=""))
    except Exception as exc:  # noqa: BLE001
        raise PrivateReviewError(f"the private record read-back failed ({type(exc).__name__})") from None
    snap = snapshot_of(back)
    if snap is None:
        raise PrivateReviewError("the private record read-back is malformed")
    content = snap.get("content")
    if not isinstance(content, str) or body_sha256(content) != digest or content != body:
        raise PrivateReviewError("the private record read-back text or hash does not match")
    if normalize_repository(snap.get("repository")) != repo:
        raise PrivateReviewError("the private record read-back repository does not match")
    for field in (
        "review_lens", "reviewer_agent", "head_sha", "verdict", "status",
        "generated_by", "finding_ids",
    ):
        if snap.get(field) != entity[field]:
            raise PrivateReviewError(f"the private record read-back {field} does not match")
    if not _pr_matches(snap.get("pr_number"), pr):
        raise PrivateReviewError("the private record read-back pr_number does not match")
    return entity_id, digest


def is_sha256_hex(value: str) -> bool:
    return isinstance(value, str) and bool(_HEX64_RE.fullmatch(value))
