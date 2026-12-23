"""Private-review lookup and private verdict storage.

A complete unfiltered ``private_review_flag`` query decides whether reviewer text
may be posted. The former ``private-review`` tag on ``task`` is no longer
consulted: a one-page task query cannot prove absence on the hosted store.
Only a complete response containing a well-formed index sentinel and entirely
well-formed flag rows can prove PUBLIC. Any error or ambiguity is UNKNOWN and
withholds reviewer text. An active flag for the PR proves PRIVATE. A released
flag is not active. The sentinel prevents an unregistered or empty entity type
from reading as PUBLIC. No Neotoma schema or data is written by the lookup.

Proposed POST /register_schema payload (Platform registration after review):
{"entity_type":"private_review_flag","schema_version":"1.0",
 "schema_definition":{"canonical_name_fields":["flag_key"],
 "canonical_name_strict":true,"fields":{
 "flag_key":{"type":"string"},"repository":{"type":"string"},
 "pr_number":{"type":"integer"},
 "status":{"type":"string","description":"Only active or released."},
 "reason_label":{"type":"string"},"index_marker":{"type":"boolean"},
 "schema_version":{"type":"string"}}},
 "reducer_config":{"merge_policies":{"flag_key":{"strategy":"last_write"},
 "repository":{"strategy":"last_write"},"pr_number":{"strategy":"last_write"},
 "status":{"strategy":"last_write"},"reason_label":{"strategy":"last_write"},
 "index_marker":{"strategy":"last_write"},
 "schema_version":{"strategy":"last_write"}}},
 "user_specific":false,"activate":true}
Proposed POST /store sentinel payload (after registration):
{"entities":[{"entity_type":"private_review_flag",
 "flag_key":"private_review_flag_index","index_marker":true,
 "schema_version":"1.0"}]}.

Rollout order:
1. The Platform lead session registers the schema above and stores the
   ``private_review_flag_index`` sentinel, then reads both back.
2. Immediately before merging, the Platform lead repeats the complete task
   scan for the private-review tag in any spelling and reads back zero. Any
   match is first converted to a ``private_review_flag`` and read back.
3. Only then merge this PR, update the deployment checkout, and restart the
   poster. Merging before steps 1 and 2 leaves posting refused (fail closed).
4. The Platform lead session reads back that a public PR now returns PUBLIC.

The full text of a private verdict remains in the existing ``pr_review`` type.
Callers re-read the decision immediately before posting; the gap between that
read and GitHub accepting the write cannot be atomic across the two systems.
Transport is ``lib.capabilities.neotoma_http``; tests substitute ``request``.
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

# Neotoma's query page size.
QUERY_LIMIT = 100
# Fifty pages allow 5,000 records, including the sentinel, while bounding a
# broken or endlessly growing cursor chain before it can permit posting.
MAX_QUERY_PAGES = 50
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
# A row identity: printable ASCII with no space, bounded.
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
    """Unfiltered flag query; no server predicate may hide a malformed flag."""
    return {
        "entity_type": "private_review_flag",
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


def classify_flag_row(snap: dict) -> tuple[str | None, str | None]:
    """Validate one dedicated flag row; return (problem, normalized repository)."""
    flag_key = snap.get("flag_key")
    if (
        not isinstance(flag_key, str)
        or not 0 < len(flag_key) <= 256
        or not _is_one_clean_line(flag_key)
    ):
        return "flag lookup returned a row with a malformed flag key", None
    stored = normalize_repository(snap.get("repository"))
    if stored is None:
        return "flag lookup returned a row with a malformed repository", None
    if not _valid_pr_number(snap.get("pr_number")):
        return "flag lookup returned a row with a malformed PR number", None
    status = snap.get("status")
    if status not in ("active", "released") or type(status) is not str:
        return "flag lookup returned a row with a malformed status", None
    label = snap.get("reason_label")
    if "reason_label" in snap and (
        not isinstance(label, str)
        or not 0 < len(label) <= 256
        or not _is_one_clean_line(label)
    ):
        return "flag lookup returned a row with a malformed reason label", None
    # A legacy-looking or near-spelled tag on a flag record is ambiguous.
    if "tags" in snap:
        tags = task_tags(snap)
        if tags is None or any(_is_near_flag_tag(t) or t == PRIVATE_REVIEW_TAG for t in tags):
            return "flag lookup returned an ambiguous legacy tag", None
    return None, stored


def _index_sentinel(snap: dict) -> bool:
    return (
        set(snap) == {"flag_key", "index_marker", "schema_version"}
        and snap["index_marker"] is True
        and snap["flag_key"] == "private_review_flag_index"
        and snap["schema_version"] == "1.0"
    )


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
    pr_number_valid: bool = False
    response_complete: bool = False
    rows_validated: bool = False
    index_present: bool = False
    flag_absent: bool = False


def _answer_public(proof: _PublicProof) -> Answer:
    """The single positive path to PUBLIC. Anything short of a fully proven
    read is UNKNOWN."""
    if type(proof) is _PublicProof and all(
        getattr(proof, name) is True for name in _PublicProof.__dataclass_fields__
    ):
        return Answer(PUBLIC, "no active private-review flag names this PR")
    return Answer(UNKNOWN, "flag lookup could not prove this PR unflagged")


# Keys that carry a continuation of the result; any non-None value means the
# response is not the whole result.
_CONTINUATION_KEYS = ("next_cursor", "next_offset")


def _response_complete(data: dict, rows: list, *, max_rows: int = QUERY_LIMIT) -> bool:
    """Whether a validated response or assembled result proves completion.

    Either an integer ``total`` equal to the rows returned, or an explicit
    ``has_more`` of ``False`` (one read with nothing left to page, so no total
    is needed). A total that is present must still equal the row count, so a
    disagreeing total is never rescued by ``has_more: false``. The caller has
    already refused any continuation key and any non-False ``has_more``."""
    if len(rows) > max_rows:
        return False
    if "total" in data:
        total = data["total"]
        return type(total) is int and total == len(rows)
    return "has_more" in data and data["has_more"] is False


def _validate_response(
    data: object, *, max_rows: int = QUERY_LIMIT
) -> Answer | tuple[list[tuple[str, dict]], bool]:
    """Validate the complete flag set and exactly one index sentinel."""
    if not isinstance(data, dict):
        return Answer(UNKNOWN, "flag lookup returned a malformed response")
    rows = data.get("entities")
    if not isinstance(rows, list):
        return Answer(UNKNOWN, "flag lookup returned no entity list")
    for key in _CONTINUATION_KEYS:
        if key in data and data[key] is not None:
            return Answer(UNKNOWN, "flag lookup result continues past this response")
    for key, complete in (("has_more", False), ("truncated", False), ("complete", True)):
        if key in data and data[key] is not complete:
            return Answer(UNKNOWN, f"flag lookup result is truncated or malformed ({key})")
    if not _response_complete(data, rows, max_rows=max_rows):
        return Answer(UNKNOWN, "flag lookup result is not complete in one response (total)")
    flagged: list[tuple[str, dict]] = []
    seen_ids: set[str] = set()
    seen_keys: set[str] = set()
    sentinel_count = 0
    for row in rows:
        if not isinstance(row, dict) or row.get("entity_type", "private_review_flag") != "private_review_flag":
            return Answer(UNKNOWN, "flag lookup returned a non-flag row")
        row_id = row.get("entity_id")
        if not isinstance(row_id, str) or not _ENTITY_ID_RE.fullmatch(row_id) or row_id in seen_ids:
            return Answer(UNKNOWN, "flag lookup returned a missing or repeated row identity")
        seen_ids.add(row_id)
        snap = _query_row_snapshot(row)
        if snap is None:
            return Answer(UNKNOWN, "flag lookup returned a malformed row")
        marker_key = snap.get("flag_key")
        if (
            "index_marker" in snap
            or isinstance(marker_key, str)
            and _letters_and_digits(marker_key) == _letters_and_digits("private_review_flag_index")
        ):
            if not _index_sentinel(snap):
                return Answer(UNKNOWN, "flag lookup returned a malformed index sentinel")
            sentinel_count += 1
            continue
        problem, stored = classify_flag_row(snap)
        if problem is not None:
            return Answer(UNKNOWN, problem)
        flag_key = snap["flag_key"]
        if flag_key in seen_keys:
            return Answer(UNKNOWN, "flag lookup returned a repeated flag key")
        seen_keys.add(flag_key)
        flagged.append((stored, snap))
    return flagged, sentinel_count == 1


def answer_from_response(
    repo: str, pr: int, data: object, *, max_rows: int = QUERY_LIMIT
) -> Answer:
    """Classify a complete response or assembled result. Never raises. Anything short of a complete,
    well-formed read is UNKNOWN; PUBLIC is reached only through
    `_answer_public`."""
    try:
        return _answer_from_response(repo, pr, data, max_rows=max_rows)
    except Exception as exc:  # noqa: BLE001 — an unreadable answer is UNKNOWN
        return Answer(UNKNOWN, f"flag lookup could not be classified ({type(exc).__name__})")


def _answer_from_response(repo: str, pr: int, data: object, *, max_rows: int) -> Answer:
    want = normalize_repository(repo)
    if want is None:
        return Answer(UNKNOWN, "repository is not owner/name")
    if not _valid_pr_number(pr):
        return Answer(UNKNOWN, "PR number is not a positive integer")
    validated = _validate_response(data, max_rows=max_rows)
    if isinstance(validated, Answer):
        return validated
    flagged, index_present = validated
    if not index_present:
        return Answer(UNKNOWN, "Platform lead must register private_review_flag and store and read back the private_review_flag_index sentinel before this reader is live")
    matches = [snap for stored, snap in flagged
               if stored == want and _pr_matches(snap.get("pr_number"), pr)]
    if any(snap["status"] == "active" for snap in matches):
        return Answer(PRIVATE, f"an active private-review flag names {want}#{pr}")
    return _answer_public(_PublicProof(
        repository_canonical=normalize_repository(want) == want,
        pr_number_valid=_valid_pr_number(pr),
        response_complete=_response_complete(data, data["entities"], max_rows=max_rows),
        rows_validated=isinstance(flagged, list),
        index_present=index_present,
        flag_absent=not any(snap["status"] == "active" for snap in matches),
    ))


def private_review_status(repo: str, pr: int, *, request: Request | None = None) -> Answer:
    """Is ``repo``#``pr`` private-review? Complete bounded read; never raises; failure
    is UNKNOWN."""
    try:
        want = normalize_repository(repo)
        if want is None:
            return Answer(UNKNOWN, "repository is not owner/name")
        if not _valid_pr_number(pr):
            return Answer(UNKNOWN, "PR number is not a positive integer")
        call = request or _default_request
        rows: list = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        expected_total: int | None = None
        for _page in range(MAX_QUERY_PAGES):
            query = flag_query(want, pr)
            if cursor is not None:
                query["cursor"] = cursor
            try:
                page = call("POST", "/entities/query", query)
            except Exception as exc:  # noqa: BLE001 — a failed lookup is unknown
                return Answer(UNKNOWN, f"flag lookup failed ({type(exc).__name__})")
            if not isinstance(page, dict) or not isinstance(page.get("entities"), list):
                return Answer(UNKNOWN, "flag lookup returned a malformed page")
            batch = page["entities"]
            if len(batch) > QUERY_LIMIT:
                return Answer(UNKNOWN, "flag lookup returned an oversized page")
            if "next_offset" in page and page["next_offset"] is not None:
                return Answer(UNKNOWN, "flag lookup returned an unsupported offset continuation")
            if "total" in page:
                total = page["total"]
                if type(total) is not int or total < len(rows) + len(batch):
                    return Answer(UNKNOWN, "flag lookup returned a malformed total")
                if expected_total is not None and total != expected_total:
                    return Answer(UNKNOWN, "flag lookup total changed during pagination")
                expected_total = total
            next_cursor = page.get("next_cursor")
            if next_cursor is not None and (
                not isinstance(next_cursor, str) or not next_cursor
                or next_cursor == cursor or next_cursor in seen_cursors or not batch
            ):
                return Answer(UNKNOWN, "flag lookup cursor did not advance")
            if "has_more" in page and page["has_more"] is not (next_cursor is not None):
                return Answer(UNKNOWN, "flag lookup has_more disagrees with cursor")
            if "truncated" in page and page["truncated"] is not (next_cursor is not None):
                return Answer(UNKNOWN, "flag lookup truncated disagrees with cursor")
            if "complete" in page and page["complete"] is not (next_cursor is None):
                return Answer(UNKNOWN, "flag lookup complete disagrees with cursor")
            rows.extend(batch)
            if next_cursor is None:
                if expected_total is not None and expected_total != len(rows):
                    return Answer(UNKNOWN, "flag lookup ended before its total")
                if expected_total is None and page.get("has_more") is not False:
                    return Answer(UNKNOWN, "flag lookup did not prove completion")
                return answer_from_response(
                    want, pr, {"entities": rows, "total": len(rows)},
                    max_rows=QUERY_LIMIT * MAX_QUERY_PAGES,
                )
            if expected_total is not None and len(rows) >= expected_total:
                return Answer(UNKNOWN, "flag lookup cursor continues past its total")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        return Answer(UNKNOWN, "flag lookup exceeded the page cap")
    except Exception as exc:  # noqa: BLE001 — an unreadable answer is UNKNOWN
        return Answer(UNKNOWN, f"flag lookup failed ({type(exc).__name__})")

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
