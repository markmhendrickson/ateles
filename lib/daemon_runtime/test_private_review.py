"""Tests for lib/daemon_runtime/private_review.py: the private-review flag
lookup and the private verdict record.

Every Neotoma call is a fake passed as ``request`` (or the module's default
transport, replaced). Nothing here reaches a network.

Run: pytest lib/daemon_runtime/test_private_review.py -v
"""

from __future__ import annotations

import hashlib

import pytest

from lib.daemon_runtime import private_review as pr_mod

REPO = "owner/app"
PR = 12
HEAD = "b" * 40
BODY = "<!-- review:arch commit=" + HEAD + " -->\nfull reviewer text\n"


def _task(*, repo=REPO, pr=PR, tags=("private-review",)):
    snap = {"repository": repo, "pr_number": pr}
    if tags is not None:
        snap["tags"] = list(tags) if isinstance(tags, tuple) else tags
    return {"entity_id": "ent_flag", "snapshot": snap}


def _answer(rows, **extra):
    data = {"entities": rows, "total": len(rows), **extra}
    return pr_mod.private_review_status(REPO, PR, request=lambda *a, **k: data)


# ── the flag lookup ─────────────────────────────────────────────────────────


def test_flag_task_with_integer_pr_number_is_private():
    answer = _answer([_task(pr=PR)])
    assert answer.status == pr_mod.PRIVATE
    assert not answer.may_post_reviewer_text


def test_flag_task_with_string_pr_number_is_unknown():
    """A numeric-looking string is not compared as a number: the flag's shape
    is unexpected, so the lookup withholds posting rather than reading public."""
    assert _answer([_task(pr=str(PR))]).status == pr_mod.UNKNOWN


def test_no_flag_task_is_public():
    answer = _answer([])
    assert answer.status == pr_mod.PUBLIC
    assert answer.may_post_reviewer_text


@pytest.mark.parametrize(
    "row",
    [
        _task(repo="owner/app2"),
        _task(pr=PR + 1),
        _task(tags=("private-review-later",)),
        _task(tags=("other",)),
        _task(tags=None),
    ],
)
def test_only_an_exact_match_flags(row):
    """Another repository, another PR, a near-miss tag: not this PR's flag."""
    assert _answer([row]).status == pr_mod.PUBLIC


def test_query_has_no_snapshot_filter_that_can_hide_a_malformed_flag():
    seen = []

    def request(method, path, body=None, **_kw):
        seen.append((method, path, body))
        return {"entities": [], "total": 0}

    pr_mod.private_review_status(REPO, PR, request=request)
    method, path, body = seen[0]
    assert (method, path) == ("POST", "/entities/query")
    assert body["entity_type"] == "task"
    assert "snapshot_filters" not in body
    assert "search" not in body
    assert "status" not in body


# ── repository identity: one normalized spelling ────────────────────────────


@pytest.mark.parametrize("stored", ["Owner/App", "OWNER/APP", "owner/App", REPO])
@pytest.mark.parametrize("asked", ["Owner/App", "OWNER/app", REPO])
def test_case_variants_of_the_repository_name_the_same_flag(stored, asked):
    """GitHub resolves every case variant to the same PR, so a flag stored in
    one spelling flags the PR asked about in any other."""
    data = {"entities": [_task(repo=stored)], "total": 1}
    answer = pr_mod.private_review_status(asked, PR, request=lambda *a, **k: data)
    assert answer.status == pr_mod.PRIVATE
    assert not answer.may_post_reviewer_text


def test_normalize_repository():
    assert pr_mod.normalize_repository("Owner/App") == "owner/app"
    for bad in (None, "", "owner", "a/b/c", "own er/app", 7):
        assert pr_mod.normalize_repository(bad) is None


@pytest.mark.parametrize("repository", ["not a repo", "a/b/c", ""])
def test_a_row_whose_repository_does_not_normalize_is_unknown(repository):
    assert _answer([_task(repo=repository)]).status == pr_mod.UNKNOWN


# ── completeness: public needs an explicit signal ───────────────────────────


@pytest.mark.parametrize(
    "data",
    [
        {"entities": []},
        {"entities": [], "has_more": None},
        {"entities": [], "next_cursor": None},
        {"entities": [_task(tags=("other",))]},
    ],
)
def test_a_result_without_a_completeness_signal_is_unknown(data):
    """No integer total and no has_more: false. The rows cannot establish
    that no flag task exists, so the answer is never public."""
    answer = pr_mod.private_review_status(REPO, PR, request=lambda *a, **k: data)
    assert answer.status == pr_mod.UNKNOWN
    assert not answer.may_post_reviewer_text


def test_has_more_false_is_a_completeness_signal():
    data = {"entities": [], "has_more": False}
    assert pr_mod.private_review_status(REPO, PR, request=lambda *a, **k: data).status == pr_mod.PUBLIC


def test_a_full_page_is_unknown_even_with_a_matching_total():
    rows = [_task(repo="x/y", tags=("other",))] * pr_mod.QUERY_LIMIT
    assert _answer(rows).status == pr_mod.UNKNOWN


def test_lookup_error_is_unknown():
    def request(*_a, **_k):
        raise TimeoutError("slow")

    answer = pr_mod.private_review_status(REPO, PR, request=request)
    assert answer.status == pr_mod.UNKNOWN
    assert not answer.may_post_reviewer_text


def test_missing_neotoma_configuration_is_unknown(monkeypatch):
    """The real default transport, with no Neotoma configured: unknown, and
    no network call is attempted."""
    monkeypatch.delenv("NEOTOMA_BASE_URL", raising=False)
    monkeypatch.delenv("NEOTOMA_BEARER_TOKEN", raising=False)
    assert pr_mod.private_review_status(REPO, PR).status == pr_mod.UNKNOWN


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        {"total": 0},
        {"entities": "nope", "total": 0},
        {"entities": [], "total": 1},
        {"entities": [], "total": "0"},
        {"entities": [], "total": 0, "next_cursor": "abc"},
        {"entities": [], "has_more": True},
        {"entities": [], "has_more": "no"},
        {"entities": [{"snapshot": {"repository": "x/y", "pr_number": 1}}] * pr_mod.QUERY_LIMIT},
        {"entities": ["not a row"], "total": 1},
    ],
)
def test_truncated_or_malformed_result_is_unknown(data):
    answer = pr_mod.private_review_status(REPO, PR, request=lambda *a, **k: data)
    assert answer.status == pr_mod.UNKNOWN


@pytest.mark.parametrize(
    "row",
    [
        # A flag task returned without its snapshot: its fields are unread.
        {"entity_id": "ent_flag", "repository": REPO, "pr_number": PR,
         "tags": ["private-review"]},
        {"entity_id": "ent_flag"},
        {"entity_id": "ent_flag", "snapshot": None},
        {"entity_id": "ent_flag", "snapshot": "private-review"},
        {"entity_id": "ent_flag", "snapshot": ["private-review"]},
        {"entity_id": "ent_flag", "snapshot": {"snapshot": None}},
        {"entity_id": "ent_flag", "snapshot": {"pr_number": PR, "tags": ["private-review"]}},
        {"entity_id": "ent_flag", "snapshot": {"repository": REPO, "tags": ["private-review"]}},
        {"entity_id": "ent_flag", "snapshot": {"repository": None, "pr_number": PR,
                                               "tags": ["private-review"]}},
    ],
)
def test_a_row_without_a_well_formed_snapshot_is_unknown(row):
    """A returned row whose snapshot is missing, not an object, or lacks the
    repository or PR number was not read, so it cannot vouch for public."""
    answer = _answer([row])
    assert answer.status == pr_mod.UNKNOWN
    assert not answer.may_post_reviewer_text


def test_a_malformed_row_among_well_formed_ones_is_unknown():
    assert _answer([_task(tags=("other",)), {"entity_id": "x"}]).status == pr_mod.UNKNOWN


def test_an_ordinary_task_without_flag_fields_is_not_a_flag():
    row = {"entity_id": "ordinary", "snapshot": {"title": "other work", "tags": []}}
    assert _answer([row]).status == pr_mod.PUBLIC


def test_well_formed_rows_keep_their_answer():
    assert _answer([_task(tags=("other",))]).status == pr_mod.PUBLIC
    assert _answer([_task(tags=None)]).status == pr_mod.PUBLIC
    assert _answer([_task()]).status == pr_mod.PRIVATE
    nested = {"entity_id": "ent_flag", "snapshot": {"snapshot": {
        "repository": REPO, "pr_number": PR, "tags": ["private-review"]}}}
    assert _answer([nested]).status == pr_mod.PRIVATE


@pytest.mark.parametrize(
    "tags",
    [
        ["other", 7],
        ["other", None],
        [["private-review"]],
        ["other", {"tag": "private-review"}],
        ["private-review", None],
        {"tags": ["private-review"]},
        7,
        "[private-review",
        True,
    ],
    ids=["non-string-element", "none-element", "nested-list", "dict-element",
         "flag-beside-malformed-element", "dict", "number", "bracketed-non-json", "bool"],
)
def test_malformed_tags_on_a_matching_task_is_unknown(tags):
    """Every element of a matching task's tags must be a string; any other
    shape was not read with confidence and withholds publication."""
    answer = _answer([_task(tags=tags)])
    assert answer.status == pr_mod.UNKNOWN
    assert not answer.may_post_reviewer_text


def test_empty_tags_on_a_matching_task_is_public():
    assert _answer([_task(tags=[])]).status == pr_mod.PUBLIC


@pytest.mark.parametrize(
    "pr_number",
    [True, False, 12.0, None, [12], {"n": 12}, "12", "120", "012", " 12", 10**30],
    ids=["true", "false", "float", "none", "list", "dict", "str", "str-near",
         "str-zero", "str-space", "huge"],
)
def test_malformed_pr_number_is_unknown(pr_number):
    """A PR number that is not a strict integer cannot be compared with
    confidence, so it cannot vouch for public."""
    row = {"entity_id": "ent_flag", "snapshot": {
        "repository": REPO, "pr_number": pr_number, "tags": ["private-review"]}}
    assert _answer([row]).status == pr_mod.UNKNOWN


@pytest.mark.parametrize("repository", [7, ["owner/app"], {"r": "owner/app"}, True])
def test_malformed_repository_is_unknown(repository):
    row = {"entity_id": "ent_flag", "snapshot": {
        "repository": repository, "pr_number": PR, "tags": ["private-review"]}}
    assert _answer([row]).status == pr_mod.UNKNOWN


@pytest.mark.parametrize("cursor", [0, False, [], {}, ["abc"], 1])
def test_malformed_next_cursor_is_unknown(cursor):
    assert _answer([], next_cursor=cursor).status == pr_mod.UNKNOWN


def test_an_absent_next_cursor_keeps_the_answer():
    assert _answer([], next_cursor=None).status == pr_mod.PUBLIC


def test_an_empty_next_cursor_is_unknown():
    """An empty cursor is neither a continuation nor its absence."""
    assert _answer([], next_cursor="").status == pr_mod.UNKNOWN


def test_flag_found_among_unrelated_rows():
    rows = [_task(tags=("other",)), _task(repo="x/y"), _task()]
    for i, row in enumerate(rows):
        row["entity_id"] = f"ent_{i}"
    assert _answer(rows).status == pr_mod.PRIVATE


@pytest.mark.parametrize("bad_pr", [True, 1.0, None, "12 ", ["12"], 10**30])
def test_server_filter_cannot_turn_a_malformed_flag_into_public(bad_pr):
    row = _task(pr=bad_pr)

    def request(method, path, body=None, **_kw):
        # Neotoma applies text snapshot filters before returning rows. This
        # models a flag that the old PR-number predicate hid entirely.
        rows = [row] if "snapshot_filters" not in body else []
        return {"entities": rows, "total": len(rows)}

    answer = pr_mod.private_review_status(REPO, PR, request=request)
    assert answer.status == pr_mod.UNKNOWN
    assert not answer.may_post_reviewer_text


def _paged_request(second, *, total=101):
    first = [_task(repo=REPO, pr=PR + i + 1, tags=("other",))
             for i in range(pr_mod.QUERY_LIMIT)]
    for i, row in enumerate(first):
        row["entity_id"] = f"ent_{i}"

    def request(method, path, body=None, **_kw):
        assert "snapshot_filters" not in body
        if "cursor" not in body:
            return {"entities": first, "total": total, "has_more": True,
                    "next_cursor": "page-2"}
        assert body["cursor"] == "page-2"
        if isinstance(second, Exception):
            raise second
        return second

    return request


@pytest.mark.parametrize("second", [TimeoutError("page failed"),
                                  {"entities": [], "total": 101, "has_more": False},
                                  {"entities": [_task(pr=PR + 101, tags=("other",))],
                                   "total": 101, "truncated": True}])
def test_second_page_failure_or_truncation_is_unknown(second):
    assert pr_mod.private_review_status(REPO, PR, request=_paged_request(second)).status == pr_mod.UNKNOWN


@pytest.mark.parametrize("cursor", [None, ""])
def test_missing_next_page_cursor_is_unknown(cursor):
    rows = [_task(pr=PR + i + 1, tags=("other",))
            for i in range(pr_mod.QUERY_LIMIT)]
    for i, row in enumerate(rows):
        row["entity_id"] = f"ent_{i}"
    data = {"entities": rows, "total": len(rows) + 1, "has_more": True,
            "next_cursor": cursor}
    assert pr_mod.private_review_status(
        REPO, PR, request=lambda *a, **k: data).status == pr_mod.UNKNOWN


@pytest.mark.parametrize("cursor", [None])
def test_complete_pages_with_only_valid_nonmatching_rows_are_public(cursor):
    second = {"entities": [_task(pr=PR + 101, tags=("other",))],
              "total": 101, "has_more": False, "next_cursor": cursor}
    assert pr_mod.private_review_status(REPO, PR, request=_paged_request(second)).status == pr_mod.PUBLIC


@pytest.mark.parametrize("cursor", [None])
def test_matching_private_flag_on_second_page_is_private(cursor):
    second = {"entities": [_task()], "total": 101, "has_more": False,
              "next_cursor": cursor}
    assert pr_mod.private_review_status(REPO, PR, request=_paged_request(second)).status == pr_mod.PRIVATE


@pytest.mark.parametrize(
    "repo,pr",
    [("not-a-repo", PR), (REPO, 0), (REPO, "12"), (REPO, True), (REPO, 12.0), (REPO, None)],
)
def test_bad_inputs_are_unknown_without_a_lookup(repo, pr):
    def request(*_a, **_k):
        raise AssertionError("no lookup for a malformed target")

    assert pr_mod.private_review_status(repo, pr, request=request).status == pr_mod.UNKNOWN


# ── the private record ─────────────────────────────────────────────────────


class _Store:
    """A fake Neotoma that keeps what /store received and serves it back."""

    def __init__(self, *, store_result=None, readback=None, fail=None):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.stored: dict | None = None
        self.store_result = store_result
        self.readback = readback
        self.fail = fail

    def __call__(self, method, path, body=None, **_kw):
        self.calls.append((method, path, body))
        if self.fail == (method, path):
            raise ConnectionError("down")
        if method == "POST" and path == "/store":
            self.stored = dict(body["entities"][0])
            if self.store_result is not None:
                return self.store_result
            return {"entities": [{"entity_id": "ent_private", "observation_index": 0}]}
        if method == "GET" and path == "/entities/ent_private":
            if self.readback is not None:
                return self.readback
            snap = {k: v for k, v in self.stored.items() if k != "entity_type"}
            return {"entity_id": "ent_private", "snapshot": snap}
        raise AssertionError(f"unexpected {method} {path}")


def _store(fake):
    return pr_mod.store_private_verdict(
        repo=REPO, pr=PR, head=HEAD, lens="arch", agent="waxwing",
        verdict="signed_off", body=BODY, request=fake,
    )


def test_store_writes_existing_type_and_confirms_text_and_hash():
    fake = _Store()
    entity_id, digest = _store(fake)
    assert entity_id == "ent_private"
    assert digest == hashlib.sha256(BODY.encode("utf-8")).hexdigest()
    assert fake.stored["entity_type"] == "pr_review"
    assert fake.stored["content"] == BODY
    assert fake.stored["repository"] == REPO and fake.stored["pr_number"] == PR
    assert fake.stored["head_sha"] == HEAD and fake.stored["review_lens"] == "arch"
    assert fake.stored["reviewer_agent"] == fake.stored["generated_by"] == "waxwing"
    assert fake.stored["finding_ids"] == []
    assert [c[:2] for c in fake.calls] == [("POST", "/store"), ("GET", "/entities/ent_private")]


@pytest.mark.parametrize(
    "result",
    [
        {"entities": [{"entity_id": "ent_private"}], "unknown_fields_count": 1},
        {"entities": [{"entity_id": "ent_private", "unknown_fields": ["x"]}]},
        {"success": False},
        {"entities": []},
        {"entities": [{"entity_id": "a"}, {"entity_id": "b"}]},
        "not a dict",
    ],
)
def test_store_refuses_a_partial_or_lossy_write(result):
    with pytest.raises(pr_mod.PrivateReviewError):
        _store(_Store(store_result=result))


@pytest.mark.parametrize(
    "readback",
    [
        {"snapshot": {"content": BODY + "x"}},
        {"snapshot": None},
        "nope",
    ],
)
def test_store_refuses_a_readback_that_differs(readback):
    with pytest.raises(pr_mod.PrivateReviewError):
        _store(_Store(readback=readback))


def test_store_refuses_a_readback_with_unexpected_finding_ids():
    fake = _Store()

    def request(method, path, body=None, **kw):
        out = fake(method, path, body, **kw)
        if method == "GET":
            out["snapshot"]["finding_ids"] = ["not-a-finding"]
        return out

    with pytest.raises(pr_mod.PrivateReviewError, match="finding_ids"):
        _store(request)


@pytest.mark.parametrize("field", [
    "review_lens", "reviewer_agent", "head_sha", "verdict", "status",
    "generated_by",
])
def test_store_refuses_a_readback_with_a_changed_record_field(field):
    fake = _Store()

    def request(method, path, body=None, **kw):
        out = fake(method, path, body, **kw)
        if method == "GET":
            out["snapshot"][field] = "changed"
        return out

    with pytest.raises(pr_mod.PrivateReviewError, match=field):
        _store(request)


def test_store_refuses_a_one_byte_content_change_even_with_matching_finding_ids():
    fake = _Store()

    def request(method, path, body=None, **kw):
        out = fake(method, path, body, **kw)
        if method == "GET":
            out["snapshot"]["content"] = BODY[:-1] + ("x" if BODY[-1] != "x" else "y")
        return out

    with pytest.raises(pr_mod.PrivateReviewError, match="text or hash"):
        _store(request)
    assert fake.stored["finding_ids"] == []


@pytest.mark.parametrize("where", [("POST", "/store"), ("GET", "/entities/ent_private")])
def test_store_transport_failure_raises(where):
    with pytest.raises(pr_mod.PrivateReviewError):
        _store(_Store(fail=where))


def test_store_refuses_a_short_head():
    with pytest.raises(pr_mod.PrivateReviewError):
        pr_mod.store_private_verdict(
            repo=REPO, pr=PR, head="abc", lens="arch", agent="waxwing",
            verdict="signed_off", body=BODY, request=_Store(),
        )


def test_a_rerun_sends_the_identical_store_payload():
    """A crash between store and post is retried as a replay, not a conflict."""
    first, second = _Store(), _Store()
    _store(first)
    _store(second)
    assert first.calls[0] == second.calls[0]
    assert first.calls[0][2]["idempotency_key"].startswith("private-review-findings-v2-")


# ── strict integer PR numbers on every read-back comparison ────────────────
# PR 1 is where a boolean slips through: ``True == 1`` in Python.

NOT_AN_INT = [True, "1", 1.0, None]
NOT_AN_INT_IDS = ["bool-true", "str", "float", "none"]


@pytest.mark.parametrize("value", NOT_AN_INT, ids=NOT_AN_INT_IDS)
def test_pr_matches_requires_a_strict_integer(value):
    assert pr_mod._pr_matches(1, 1)
    assert not pr_mod._pr_matches(value, 1)
    assert not pr_mod._pr_matches(1, value)


@pytest.mark.parametrize("value", NOT_AN_INT, ids=NOT_AN_INT_IDS)
def test_flag_row_for_pr_1_with_a_non_integer_number_is_unknown(value):
    row = {"entity_id": "ent_flag", "snapshot": {
        "repository": REPO, "pr_number": value, "tags": ["private-review"]}}
    answer = pr_mod.private_review_status(
        REPO, 1, request=lambda *a, **k: {"entities": [row], "total": 1})
    assert answer.status == pr_mod.UNKNOWN


@pytest.mark.parametrize("value", NOT_AN_INT, ids=NOT_AN_INT_IDS)
def test_store_refuses_a_readback_pr_number_that_is_not_a_strict_integer(value):
    fake = _Store()

    def request(method, path, body=None, **kw):
        out = fake(method, path, body, **kw)
        if method == "GET":
            out["snapshot"]["pr_number"] = value
        return out

    with pytest.raises(pr_mod.PrivateReviewError, match="pr_number"):
        pr_mod.store_private_verdict(
            repo=REPO, pr=1, head=HEAD, lens="arch", agent="waxwing",
            verdict="signed_off", body=BODY, request=request,
        )


def test_store_accepts_an_integer_readback_for_pr_1():
    entity_id, _digest = pr_mod.store_private_verdict(
        repo=REPO, pr=1, head=HEAD, lens="arch", agent="waxwing",
        verdict="signed_off", body=BODY, request=_Store(),
    )
    assert entity_id == "ent_private"


@pytest.mark.parametrize("value", NOT_AN_INT + [0], ids=NOT_AN_INT_IDS + ["zero"])
def test_store_refuses_a_pr_number_input_that_is_not_a_positive_integer(value):
    fake = _Store()
    with pytest.raises(pr_mod.PrivateReviewError, match="PR number"):
        pr_mod.store_private_verdict(
            repo=REPO, pr=value, head=HEAD, lens="arch", agent="waxwing",
            verdict="signed_off", body=BODY, request=fake,
        )
    assert fake.calls == []


# ── the whole response is validated before any row is classified ───────────


@pytest.mark.parametrize(
    "later",
    [
        {"entity_id": "x"},
        "not a row",
        {"entity_id": "x", "snapshot": {"repository": REPO, "pr_number": "12",
                                        "tags": ["private-review"]}},
        {"entity_id": "x", "snapshot": {"repository": 7, "pr_number": PR,
                                        "tags": ["private-review"]}},
        _task(tags=["private-review", 7]),
        _task(repo="x/y", tags=[None]),
        _task(repo="x/y", tags="private-review"),
    ],
    ids=["no-snapshot", "non-dict", "string-pr", "bad-repository",
         "matching-malformed-tags", "other-row-malformed-tag-element",
         "other-row-tags-not-a-list"],
)
@pytest.mark.parametrize("flag_first", [True, False], ids=["flag-first", "flag-last"])
def test_a_flag_beside_a_malformed_row_is_unknown_in_either_order(later, flag_first):
    """A matching flag does not short-circuit the read: a malformed row
    anywhere in the result makes it UNKNOWN, never a PRIVATE that skipped
    the rows after the flag."""
    rows = [_task(), later] if flag_first else [later, _task()]
    answer = _answer(rows)
    assert answer.status == pr_mod.UNKNOWN
    assert not answer.may_post_reviewer_text


@pytest.mark.parametrize(
    "data",
    [
        {"entities": [_task()], "total": 2},
        {"entities": [_task()], "total": True},
        {"entities": [_task()], "total": 1, "has_more": True},
        {"entities": [_task()], "total": 1, "has_more": "false"},
        {"entities": [_task()], "total": 1, "next_cursor": "abc"},
        {"entities": [_task()]},
        {"entities": {"0": _task()}, "total": 1},
        {"entities": (_task(),), "total": 1},
        {"entities": None, "total": 0},
    ],
    ids=["total-above-rows", "total-bool", "has-more",
         "has-more-string", "cursor", "no-completeness-signal",
         "entities-dict", "entities-tuple", "entities-none"],
)
def test_a_flag_in_an_inconsistent_envelope_is_unknown(data):
    answer = pr_mod.private_review_status(REPO, PR, request=lambda *a, **k: data)
    assert answer.status == pr_mod.UNKNOWN


# ── one tags rule for both validation paths ─────────────────────────────────

_MALFORMED_TAGS = [None, "[private-review", '["other", 7]', 7, 7.5, True,
                   {"tag": "other"}, ["other", 7], ["other", None], [["other"]]]
_MALFORMED_IDS = ["null", "bracketed-non-json", "json-text-int-element", "int",
                  "float", "bool", "dict", "int-element", "null-element", "nested-list"]


def _task_with_raw_tags(tags, *, pr=PR, entity_id="ent_flag"):
    return {"entity_id": entity_id,
            "snapshot": {"repository": REPO, "pr_number": pr, "tags": tags}}


@pytest.mark.parametrize("tags", _MALFORMED_TAGS, ids=_MALFORMED_IDS)
def test_present_malformed_tags_on_a_task_naming_the_pr_is_unknown_direct(tags):
    """The direct-response path: a tags value present but not a list of
    strings is never read as "no tags", so it can never yield PUBLIC."""
    row = _task_with_raw_tags(tags)
    via_entry = _answer([row])
    assert via_entry.status == pr_mod.UNKNOWN
    assert not via_entry.may_post_reviewer_text
    direct = pr_mod.answer_from_response(REPO, PR, {"entities": [row], "total": 1})
    assert direct.status == pr_mod.UNKNOWN


@pytest.mark.parametrize("tags", _MALFORMED_TAGS, ids=_MALFORMED_IDS)
def test_present_malformed_tags_on_a_task_naming_the_pr_is_unknown_paged(tags):
    """The page-by-page path applies the same rule on a later page."""
    second = {"entities": [_task_with_raw_tags(tags, entity_id="ent_last")],
              "total": 101, "has_more": False}
    answer = pr_mod.private_review_status(REPO, PR, request=_paged_request(second))
    assert answer.status == pr_mod.UNKNOWN
    assert not answer.may_post_reviewer_text


@pytest.mark.parametrize(
    "snap_tags,expected",
    [(["other"], pr_mod.PUBLIC), ([], pr_mod.PUBLIC), ("absent", pr_mod.PUBLIC),
     (["private-review"], pr_mod.PRIVATE)],
    ids=["valid-list", "empty-list", "absent-key", "flag"],
)
def test_well_formed_tags_keep_their_answer_in_both_paths(snap_tags, expected):
    if snap_tags == "absent":
        row = {"entity_id": "ent_last", "snapshot": {"repository": REPO, "pr_number": PR}}
    else:
        row = _task_with_raw_tags(snap_tags, entity_id="ent_last")
    assert _answer([row]).status == expected
    assert pr_mod.answer_from_response(
        REPO, PR, {"entities": [row], "total": 1}).status == expected
    second = {"entities": [row], "total": 101, "has_more": False}
    assert pr_mod.private_review_status(
        REPO, PR, request=_paged_request(second)).status == expected


def test_task_tags_is_the_single_rule():
    assert pr_mod.task_tags({}) == []
    assert pr_mod.task_tags({"tags": []}) == []
    assert pr_mod.task_tags({"tags": ["a"]}) == ["a"]
    for bad in _MALFORMED_TAGS:
        assert pr_mod.task_tags({"tags": bad}) is None


# ── only a task carrying the private-review tag can flag a PR ───────────────

_WRONG_PR = ["absent", "12", 12.0, True, None, 0]
_WRONG_PR_IDS = ["absent", "str", "float", "bool", "none", "zero"]


def _ordinary(pr="absent", *, entity_id="ent_ordinary", tags="absent", repo=REPO):
    snap = {"repository": repo, "title": "build work"}
    if pr != "absent":
        snap["pr_number"] = pr
    if tags != "absent":
        snap["tags"] = tags
    return {"entity_id": entity_id, "snapshot": snap}


def _both_paths(rows):
    """The answer from the whole-response path, the entry point, and the paged
    path with ``rows`` arriving on the second page."""
    direct = pr_mod.answer_from_response(
        REPO, PR, {"entities": rows, "total": len(rows)})
    via_entry = _answer(rows)
    total = pr_mod.QUERY_LIMIT + len(rows)
    second = {"entities": rows, "total": total, "has_more": False}
    paged = pr_mod.private_review_status(
        REPO, PR, request=_paged_request(second, total=total))
    return direct.status, via_entry.status, paged.status


@pytest.mark.parametrize("pr", _WRONG_PR, ids=_WRONG_PR_IDS)
@pytest.mark.parametrize("tags", ["absent", [], ["build"]], ids=["no-tags", "empty", "other"])
def test_an_untagged_task_with_a_repository_is_unrelated_in_both_paths(pr, tags):
    assert _both_paths([_ordinary(pr, tags=tags)]) == (pr_mod.PUBLIC,) * 3


@pytest.mark.parametrize("pr", ["absent", "12", None, 0], ids=["absent", "str", "none", "zero"])
def test_a_flagged_task_without_a_valid_pr_number_is_unknown(pr):
    row = _ordinary(pr, tags=["private-review"])
    assert _both_paths([row]) == (pr_mod.UNKNOWN,) * 3


@pytest.mark.parametrize("repo", [None, 7, "not a repo"], ids=["none", "int", "not-owner-name"])
def test_a_flagged_task_with_a_malformed_repository_is_unknown(repo):
    row = _ordinary(PR, tags=["private-review"], repo=repo)
    assert _both_paths([row]) == (pr_mod.UNKNOWN,) * 3


@pytest.mark.parametrize("tags", ['["build", 7]', None, ["build", 7]],
                         ids=["json-text-non-string", "none", "non-string-element"])
def test_malformed_tags_on_a_task_with_a_repository_is_unknown(tags):
    assert _both_paths([_ordinary(tags=tags)]) == (pr_mod.UNKNOWN,) * 3


def test_a_flag_naming_this_pr_is_private_and_another_pr_public():
    assert _both_paths([_task()]) == (pr_mod.PRIVATE,) * 3
    assert _both_paths([_task(pr=PR + 1)]) == (pr_mod.PUBLIC,) * 3


def test_a_flag_among_twelve_ordinary_build_tasks_is_private():
    rows = [_ordinary(entity_id=f"ent_build_{i}") for i in range(12)] + [_task()]
    assert _both_paths(rows) == (pr_mod.PRIVATE,) * 3


# ── legacy string-typed tags ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw,parsed",
    [("", []), ("   ", []), ("evaluator,higher_ed", ["evaluator", "higher_ed"]),
     (" build , private-review ", ["build", "private-review"]),
     ('["swarm", "infra"]', ["swarm", "infra"]), (" [] ", [])],
    ids=["empty", "blank", "comma", "comma-spaces", "json-text", "json-empty"],
)
def test_task_tags_reads_legacy_strings(raw, parsed):
    assert pr_mod.task_tags({"tags": raw}) == parsed


@pytest.mark.parametrize(
    "tags",
    ["[not json", '["swarm", 7]', '["swarm", null]', '[["swarm"]]', None, 5,
     {"tags": "private-review"}, ["swarm", 5]],
    ids=["bracketed-non-json", "json-int-element", "json-null-element",
         "json-nested", "none", "int", "dict", "list-int-element"],
)
def test_malformed_legacy_and_non_string_tags_stay_unknown(tags):
    assert pr_mod.task_tags({"tags": tags}) is None
    assert _both_paths([_ordinary(PR, tags=tags)]) == (pr_mod.UNKNOWN,) * 3


@pytest.mark.parametrize(
    "tags",
    ["evaluator,higher_ed,swarm", '["swarm", "infra", "build"]', "",
     "not-private-review-x, private-review-notes",
     '["not-private-review-x", "private-review-notes"]'],
    ids=["comma", "json-text", "empty", "comma-substring", "json-substring"],
)
def test_legacy_string_tags_without_the_tag_are_unrelated(tags):
    assert _both_paths([_ordinary(PR, tags=tags)]) == (pr_mod.PUBLIC,) * 3


@pytest.mark.parametrize(
    "tags", ["evaluator , private-review , infra", '["swarm", "private-review"]'],
    ids=["comma-spaces", "json-text"],
)
def test_legacy_string_tags_with_the_tag_flag_the_pr(tags):
    assert _both_paths([_ordinary(PR, tags=tags)]) == (pr_mod.PRIVATE,) * 3
    assert _both_paths([_ordinary(PR + 1, tags=tags)]) == (pr_mod.PUBLIC,) * 3


def test_a_page_of_legacy_string_rows_beside_a_flag():
    rows = [_ordinary(entity_id="ent_comma", tags="evaluator,higher_ed"),
            _ordinary(PR, entity_id="ent_json", tags='["swarm", "infra"]'),
            _ordinary(entity_id="ent_blank", tags=""),
            _task()]
    assert _both_paths(rows) == (pr_mod.PRIVATE,) * 3
    total = pr_mod.QUERY_LIMIT + len(rows)
    second = {"entities": rows, "total": total, "has_more": False}
    other = pr_mod.private_review_status(
        REPO, PR + 1, request=_paged_request(second, total=total))
    assert other.status == pr_mod.PUBLIC


# ── legacy string tags: only two syntaxes are read (fail closed) ────────────

# Neutral probes, one per rejected syntax class. Each would split on commas
# into items that are not simple tags, so before the fail-closed rule each read
# as "valid tags without the flag" and so as unrelated (PUBLIC).
_UNSUPPORTED_STRING_TAGS = {
    "brace-form": "{alpha,beta}",
    "paren-form": "(alpha,beta)",
    "single-quoted-items": "'alpha','beta'",
    "double-quoted-items": '"alpha","beta"',
    "mixed-quoting": "\"alpha\",'beta'",
    "backslash-escape": "alpha\\,beta",
    "json-escape-in-array": '["alph\\u0061"]',
    "empty-item": "alpha,,beta",
    "trailing-empty-item": "alpha,beta,",
    "inner-whitespace": "alpha beta,gamma",
    "other-punctuation": "alpha;beta",
    "embedded-newline": "alpha,\nbeta",
    "embedded-cr": "alpha,\rbeta",
    "json-object": '{"tags": "alpha"}',
    "json-nested-array": '[["alpha"]]',
    "json-non-string-element": '["alpha", 7]',
    "json-unterminated": '["alpha"',
    "item-too-long": "a" * 65,
    "too-many-items": ",".join(["t"] * 65),
    "too-long-string": ",".join(["abcdefgh"] * 64) + " " * 4000,
}


@pytest.mark.parametrize("tags", list(_UNSUPPORTED_STRING_TAGS.values()),
                         ids=list(_UNSUPPORTED_STRING_TAGS))
def test_unsupported_string_tag_syntax_is_unreadable_and_unknown(tags):
    assert pr_mod.task_tags({"tags": tags}) is None
    assert _both_paths([_ordinary(PR, tags=tags)]) == (pr_mod.UNKNOWN,) * 3


@pytest.mark.parametrize("tags", [b"alpha,beta", bytearray(b"alpha")], ids=["bytes", "bytearray"])
def test_bytes_tags_are_unreadable(tags):
    assert pr_mod.task_tags({"tags": tags}) is None
    assert _both_paths([_ordinary(PR, tags=tags)]) == (pr_mod.UNKNOWN,) * 3


@pytest.mark.parametrize(
    "raw,parsed",
    [("alpha", ["alpha"]),
     ("a-b, c_d , e:f, g.h, 0x9", ["a-b", "c_d", "e:f", "g.h", "0x9"]),
     ("a" * 64, ["a" * 64]),
     (",".join(["t"] * 64), ["t"] * 64),
     ('["alpha", "beta gamma"]', ["alpha", "beta gamma"]),
     ('[]', [])],
    ids=["one", "all-allowed-characters", "64-char-item", "64-items", "json-array", "json-empty"],
)
def test_accepted_string_tag_forms_are_read(raw, parsed):
    assert pr_mod.task_tags({"tags": raw}) == parsed


@pytest.mark.parametrize("tags", ["{alpha,beta}", "alpha,,beta", '["alpha", 7]'],
                         ids=["brace-form", "empty-item", "json-non-string"])
def test_unreadable_tags_on_a_row_naming_another_repository_is_unknown(tags):
    """Unreadable tags cannot prove the row is not a flag, so a different
    repository does not make it unrelated: still UNKNOWN."""
    row = _ordinary(PR + 5, tags=tags, repo="someone/else")
    assert _both_paths([row]) == (pr_mod.UNKNOWN,) * 3
    no_identity = {"entity_id": "ent_x", "snapshot": {"title": "t", "tags": tags}}
    assert _both_paths([no_identity]) == (pr_mod.UNKNOWN,) * 3


# ── a tagged task with no PR identity names no pull request ────────────────


def _tagged_snapshot(**fields):
    return {"entity_id": "ent_ops", "snapshot": {"title": "ops", "tags": ["private-review"], **fields}}


def test_a_tagged_task_with_neither_repository_nor_pr_number_is_ignored():
    assert _both_paths([_tagged_snapshot()]) == (pr_mod.PUBLIC,) * 3
    legacy = {"entity_id": "ent_ops", "snapshot": {"tags": "ops,private-review"}}
    assert _both_paths([legacy]) == (pr_mod.PUBLIC,) * 3
    # it does not hide a real flag beside it
    assert _both_paths([_tagged_snapshot(), _task()]) == (pr_mod.PRIVATE,) * 3


@pytest.mark.parametrize(
    "fields",
    [{"repository": REPO}, {"pr_number": PR}, {"repository": None},
     {"pr_number": None}, {"repository": None, "pr_number": None},
     {"repository": REPO, "pr_number": "12"}, {"repository": 7, "pr_number": PR}],
    ids=["repository-only", "pr-only", "repository-null", "pr-null", "both-null",
         "pr-string", "repository-int"],
)
def test_a_tagged_task_with_a_partial_or_malformed_identity_is_unknown(fields):
    assert _both_paths([_tagged_snapshot(**fields)]) == (pr_mod.UNKNOWN,) * 3


# ── keyset paging: the end of the cursor completes the scan ────────────────


class _KeysetServer:
    """Behaves like the measured live task query: a keyset cursor over rows
    sorted by entity_id; every page but the last carries ``next_cursor``; the
    last page carries neither ``next_cursor`` nor ``has_more``; ``total`` is
    on every page and may grow mid-scan."""

    def __init__(self, n_rows, *, grow_per_page=0, flag_index=None, drop=0,
                 repeat_id=False, repeat_cursor=False, has_more_no_cursor=False,
                 grow_limit=None):
        self.rows = [_ordinary(entity_id=f"ent_{i:06d}", tags=["build"]) for i in range(n_rows)]
        if flag_index is not None:
            flag = _task()
            flag["entity_id"] = f"ent_{flag_index:06d}"
            self.rows[flag_index] = flag
        self.grow = grow_per_page
        self.grow_limit = grow_limit
        self.grown = 0
        self.drop = drop
        self.repeat_id = repeat_id
        self.repeat_cursor = repeat_cursor
        self.has_more_no_cursor = has_more_no_cursor
        self.calls = 0
        self.scans = 0

    def __call__(self, method, path, body=None, **_kw):
        assert method == "POST" and path == "/entities/query"
        assert "snapshot_filters" not in body
        self.calls += 1
        start = int(body["cursor"]) if "cursor" in body else 0
        if start == 0:
            self.scans += 1
        total = len(self.rows)
        if self.drop and start == 0:
            total += self.drop  # rows that existed at the first page vanish
        page = self.rows[start:start + pr_mod.QUERY_LIMIT]
        if self.repeat_id and start > 0:
            page = [self.rows[0]] + page[1:]
        data = {"entities": page, "total": total}
        end = start + len(page)
        if end < len(self.rows):
            data["next_cursor"] = "0" if self.repeat_cursor and start > 0 else str(end)
        elif self.has_more_no_cursor:
            data["has_more"] = True
        # Growth lands above the cursor (new ids sort last), as live.
        for _ in range(self.grow):
            if self.grow_limit is not None and self.grown >= self.grow_limit:
                break
            self.grown += 1
            i = len(self.rows)
            self.rows.append(_ordinary(entity_id=f"ent_{i:06d}", tags=["build"]))
        return data


def test_last_page_without_next_cursor_or_has_more_completes():
    server = _KeysetServer(250)
    assert pr_mod.private_review_status(REPO, PR, request=server).status == pr_mod.PUBLIC
    assert server.calls == 3


def test_a_total_growing_between_pages_completes():
    server = _KeysetServer(250, grow_per_page=2, flag_index=180)
    assert pr_mod.private_review_status(REPO, PR, request=server).status == pr_mod.PRIVATE
    assert server.scans == 1


def test_fewer_rows_than_the_largest_total_restarts_then_is_unknown():
    server = _KeysetServer(250, drop=3)
    answer = pr_mod.private_review_status(REPO, PR, request=server)
    assert answer.status == pr_mod.UNKNOWN
    assert server.scans == 1 + pr_mod.MAX_SCAN_RESTARTS


def test_lost_rows_on_one_scan_recover_on_restart():
    server = _KeysetServer(250, drop=3)
    real = server.__call__

    def request(method, path, body=None, **kw):
        if server.scans >= 1 and "cursor" not in body:
            server.drop = 0
        return real(method, path, body, **kw)

    assert pr_mod.private_review_status(REPO, PR, request=request).status == pr_mod.PUBLIC
    assert server.scans == 2


def test_a_repeated_cursor_is_unknown():
    server = _KeysetServer(350, repeat_cursor=True)
    assert pr_mod.private_review_status(REPO, PR, request=server).status == pr_mod.UNKNOWN


def test_a_repeated_entity_id_is_unknown_after_restarts():
    server = _KeysetServer(250, repeat_id=True)
    assert pr_mod.private_review_status(REPO, PR, request=server).status == pr_mod.UNKNOWN
    assert server.scans == 1 + pr_mod.MAX_SCAN_RESTARTS


def test_has_more_true_without_a_cursor_is_unknown():
    server = _KeysetServer(250, has_more_no_cursor=True)
    assert pr_mod.private_review_status(REPO, PR, request=server).status == pr_mod.UNKNOWN
    assert server.scans == 1


def test_the_measured_322_page_scan_completes_with_bounded_calls():
    """322 pages as measured live, while the swarm creates a few tasks
    mid-scan (total grows by 4): one scan, one call per page."""
    n_rows = 321 * pr_mod.QUERY_LIMIT + 37
    server = _KeysetServer(n_rows, grow_per_page=1, grow_limit=4, flag_index=n_rows - 1)
    assert pr_mod.private_review_status(REPO, PR, request=server).status == pr_mod.PRIVATE
    assert server.calls == 322 and server.scans == 1
    other = _KeysetServer(n_rows, grow_per_page=1, grow_limit=4)
    assert pr_mod.private_review_status(REPO, PR, request=other).status == pr_mod.PUBLIC
    assert other.calls == 322 and other.scans == 1


class _IdKeysetServer:
    """A keyset cursor over rows sorted by entity_id, where the cursor is the
    last id served (as live: ids are hash-based, so a task created mid-scan can
    sort BEFORE the cursor). ``insert_before_cursor`` creates a private-review
    flag after the first page, on the first ``insert_scans`` scans, with an id
    that sorts before everything already served."""

    def __init__(self, n_rows, *, insert_scans=1):
        self.rows = {f"ent_{i:06d}": _ordinary(entity_id=f"ent_{i:06d}", tags=["build"])
                     for i in range(1, n_rows + 1)}
        self.insert_scans = insert_scans
        self.scans = 0
        self.calls = 0

    def __call__(self, method, path, body=None, **_kw):
        assert method == "POST" and path == "/entities/query"
        self.calls += 1
        after = body.get("cursor")
        if after is None:
            self.scans += 1
        ids = sorted(i for i in self.rows if after is None or i > after)
        page_ids = ids[:pr_mod.QUERY_LIMIT]
        data = {"entities": [self.rows[i] for i in page_ids], "total": len(self.rows)}
        if len(ids) > len(page_ids):
            data["next_cursor"] = page_ids[-1]
        if after is None and self.scans <= self.insert_scans:
            flag = _task()
            flag["entity_id"] = f"ent_000000_{self.scans}"
            self.rows[flag["entity_id"]] = flag
        return data


def test_a_flag_created_before_the_cursor_mid_scan_restarts_and_is_found():
    """The flag is created after page one and sorts before the cursor, so the
    first scan never reads it; its total grew. Accepting the scan on the FIRST
    page's total would answer PUBLIC and post the text the flag holds back."""
    server = _IdKeysetServer(250)
    answer = pr_mod.private_review_status(REPO, PR, request=server)
    assert answer.status == pr_mod.PRIVATE
    assert server.scans == 2


def test_flags_created_before_the_cursor_on_every_scan_are_unknown():
    server = _IdKeysetServer(250, insert_scans=99)
    answer = pr_mod.private_review_status(REPO, PR, request=server)
    assert answer.status == pr_mod.UNKNOWN
    assert server.scans == 1 + pr_mod.MAX_SCAN_RESTARTS


def test_a_total_that_disappears_mid_scan_is_unknown():
    server = _KeysetServer(250)
    real = server.__call__

    def request(method, path, body=None, **kw):
        data = real(method, path, body, **kw)
        if "cursor" in body:
            data.pop("total")
        return data

    assert pr_mod.private_review_status(REPO, PR, request=request).status == pr_mod.UNKNOWN


# ── one completeness contract per scan ─────────────────────────────────────


def _scripted(page_specs):
    """A server replaying fixed pages. Each spec is ``(n_rows, extra)``; rows
    get unique ids across the scan, every page but the last carries
    ``next_cursor``, and ``extra`` is merged last (a ``None`` value removes
    the key). Every scan replays the same pages."""
    pages = []
    serial = 0
    for index, (n_rows, extra) in enumerate(page_specs):
        rows = []
        for _ in range(n_rows):
            rows.append(_ordinary(entity_id=f"ent_{serial:06d}", tags=["build"]))
            serial += 1
        data = {"entities": rows}
        if index < len(page_specs) - 1:
            data["next_cursor"] = f"c{index + 1}"
        for key, value in extra.items():
            if value is None:
                data.pop(key, None)
            else:
                data[key] = value
        pages.append(data)
    state = {"calls": 0, "scans": 0}

    def request(method, path, body=None, **_kw):
        state["calls"] += 1
        cursor = body.get("cursor")
        if cursor is None:
            state["scans"] += 1
            return pages[0]
        return pages[int(cursor[1:])]

    request.state = state
    return request


def _status(request):
    return pr_mod.private_review_status(REPO, PR, request=request).status


def test_clean_counted_scan_without_a_flag_is_public():
    request = _scripted([(100, {"total": 250}), (100, {"total": 250}), (50, {"total": 250})])
    assert _status(request) == pr_mod.PUBLIC
    assert request.state["scans"] == 1


def test_a_total_present_only_on_a_middle_page_is_unknown():
    """The arch round-2 sequence: total absent, 250, absent; has_more false."""
    request = _scripted([(100, {}), (100, {"total": 250}), (50, {"has_more": False})])
    assert _status(request) == pr_mod.UNKNOWN


def test_a_total_that_appears_late_is_unknown():
    request = _scripted([(100, {}), (100, {"total": 200})])
    assert _status(request) == pr_mod.UNKNOWN


def test_an_uncounted_scan_that_pages_on_is_unknown():
    request = _scripted([(100, {"has_more": True}), (50, {"has_more": False})])
    assert _status(request) == pr_mod.UNKNOWN


def test_an_uncounted_single_short_page_with_has_more_false_is_public():
    assert _status(_scripted([(50, {"has_more": False})])) == pr_mod.PUBLIC


def test_a_total_that_disappears_on_the_last_page_is_unknown():
    request = _scripted([(100, {"total": 250}), (100, {"total": 250}),
                         (50, {"has_more": False})])
    assert _status(request) == pr_mod.UNKNOWN


def test_a_total_that_decreases_mid_scan_is_unknown_after_restarts():
    request = _scripted([(100, {"total": 251}), (100, {"total": 250}), (50, {"total": 250})])
    assert _status(request) == pr_mod.UNKNOWN
    assert request.state["scans"] == 1 + pr_mod.MAX_SCAN_RESTARTS


def test_a_total_that_grows_without_the_new_row_being_read_is_unknown():
    request = _scripted([(100, {"total": 250}), (100, {"total": 251}), (50, {"total": 251})])
    assert _status(request) == pr_mod.UNKNOWN
    assert request.state["scans"] == 1 + pr_mod.MAX_SCAN_RESTARTS


def test_a_short_count_with_has_more_false_is_unknown():
    request = _scripted([(100, {"total": 251}), (100, {"total": 251}),
                         (50, {"total": 251, "has_more": False})])
    assert _status(request) == pr_mod.UNKNOWN


@pytest.mark.parametrize("last_total", [249, 200])
def test_more_rows_than_the_total_is_unknown(last_total):
    request = _scripted([(100, {"total": last_total}), (100, {"total": last_total}),
                         (50, {"total": last_total})])
    assert _status(request) == pr_mod.UNKNOWN


def test_a_repeated_cursor_in_a_scripted_scan_is_unknown():
    request = _scripted([(100, {"total": 300}), (100, {"total": 300, "next_cursor": "c1"}),
                         (100, {"total": 300})])
    assert _status(request) == pr_mod.UNKNOWN


# ── tag text: one clean line, every reader ─────────────────────────────────

_LINE_BREAKS = ["\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e",
                "\x85", " ", " "]
_OTHER_CONTROLS = ["\x00", "\t", "​", "﻿"]


def _breaking_forms(sep):
    return [
        f'["build", "private-review{sep}"]',
        f'["build",{sep}"private-review"]',
        f"build,private-review{sep}",
        f"build,{sep}private-review",
        f"{sep}private-review",
    ]


@pytest.mark.parametrize("sep", _LINE_BREAKS + _OTHER_CONTROLS)
def test_any_line_boundary_or_control_in_a_legacy_tags_string_is_unreadable(sep):
    for raw in _breaking_forms(sep):
        assert pr_mod.task_tags({"tags": raw}) is None, repr(raw)
        problem, _repo, _tags = pr_mod.classify_task_row(
            {"repository": REPO, "pr_number": PR, "tags": raw})
        assert problem is not None, repr(raw)
        assert _both_paths([_task_with_raw_tags(raw)]) == (pr_mod.UNKNOWN,) * 3, repr(raw)


@pytest.mark.parametrize("sep", _LINE_BREAKS + _OTHER_CONTROLS)
def test_any_line_boundary_or_control_in_a_tag_list_element_is_unreadable(sep):
    tags = ["build", f"private-review{sep}"]
    assert pr_mod.task_tags({"tags": tags}) is None
    assert _both_paths([_task_with_raw_tags(tags)]) == (pr_mod.UNKNOWN,) * 3


@pytest.mark.parametrize("raw,parsed", [
    ('["build", "private-review"]', ["build", "private-review"]),
    ("build, private-review", ["build", "private-review"]),
    (["build", "private-review"], ["build", "private-review"]),
])
def test_clean_tags_still_classify(raw, parsed):
    assert pr_mod.task_tags({"tags": raw}) == parsed
    assert _both_paths([_task_with_raw_tags(raw)]) == (pr_mod.PRIVATE,) * 3


# ── one table of malformed inputs, through the whole pipeline ───────────────
#
# For every input the reader consumes (repository, tags, the flag tag itself,
# total, cursor), each malformed variant is run through classify_task_row (row
# inputs), answer_from_response and private_review_status, and must be
# UNKNOWN. The one clean canonical input of each kind yields PUBLIC (or
# PRIVATE for a flag row naming this PR), so the table cannot pass by
# rejecting everything.

_ALL_BREAKS = ["\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e",
               "\x85", " ", " "]
_CONTROLS = ["\x00", "\x01", "\x07", "\x1b", "\x7f", "​", "﻿", " "]
_WRONG_TYPES = [None, 7, 0, True, ["x"], {"x": 1}, b"owner/app", 1.5]


def _fullwidth(text):
    return "".join(chr(ord(ch) + 0xFEE0) if "!" <= ch <= "~" else ch for ch in text)


def _string_variants(clean):
    """Every malformed spelling of the clean string ``clean``."""
    out = [f" {clean}", f"{clean} ", f"\t{clean}", f"{clean}\t", f"{clean}\n"]
    for ch in _ALL_BREAKS + _CONTROLS:
        out += [f"{clean}{ch}", f"{ch}{clean}", clean[:3] + ch + clean[3:]]
    out += [_fullwidth(clean), _fullwidth(clean[:1]) + clean[1:],
            clean[:-1] + _fullwidth(clean[-1]), "", "x" * 5000 + clean]
    return out


def _flag_row(**snap):
    base = {"repository": REPO, "pr_number": PR, "tags": ["private-review"]}
    base.update(snap)
    return {"entity_id": "ent_flag", "snapshot": base}


def _pipeline(rows, **extra):
    """(classify problem or None per row, direct answer, entry-point answer)."""
    problems = tuple(pr_mod.classify_task_row(r["snapshot"])[0] is not None for r in rows)
    data = {"entities": rows, "total": len(rows), **extra}
    for key, value in extra.items():
        if value is _ABSENT:
            del data[key]
    direct = pr_mod.answer_from_response(REPO, PR, dict(data)).status
    entry = pr_mod.private_review_status(REPO, PR, request=lambda *a, **k: dict(data)).status
    return problems, direct, entry


_ABSENT = object()


def _malformed_cases():
    cases = []
    for v in _string_variants(REPO) + _WRONG_TYPES + ["owner", "/app", "owner/", "o/a/b"]:
        cases.append(("repository", repr(v)[:40], [_flag_row(repository=v)], {}))
    tag_variants = (_string_variants("private-review")
                    + ["Private-Review", "PRIVATE-REVIEW", "private_review",
                       "private‐review", "private−review", "private review"])
    for v in tag_variants:
        cases.append(("flag", repr(v)[:40], [_flag_row(tags=["build", v])], {}))
        if isinstance(v, str) and "," not in v and '"' not in v and "\\" not in v:
            cases.append(("flag-str", repr(v)[:40], [_flag_row(tags=f"build,{v}")], {}))
    for v in [None, 7, True, {"x": 1}, b"private-review", [7], [None], [["private-review"]]]:
        cases.append(("tags", repr(v)[:40], [_flag_row(tags=v)], {}))
    for v in _string_variants("1") + [None, True, False, -1, 2, 1.0, "1", [1], {"t": 1}, b"1"]:
        if v is None:
            # An absent total needs has_more: false to prove completeness.
            cases.append(("total", "None", [_task(tags=("other",))], {"total": _ABSENT}))
            continue
        cases.append(("total", repr(v)[:40], [_task(tags=("other",))], {"total": v}))
    for v in _string_variants("abc") + [7, True, ["abc"], {"c": 1}, b"abc", "abc"]:
        cases.append(("cursor", repr(v)[:40], [_task(tags=("other",))], {"next_cursor": v}))
    return cases


_MALFORMED_CASES = _malformed_cases()


def test_malformed_case_table_is_large():
    """The count stated in the PR text; a shrinking table is a lost case."""
    assert len(_MALFORMED_CASES) >= 380


@pytest.mark.parametrize(
    "kind,label,rows,extra", _MALFORMED_CASES,
    ids=[f"{c[0]}-{i}" for i, c in enumerate(_MALFORMED_CASES)])
def test_every_malformed_input_is_unknown_through_the_whole_pipeline(kind, label, rows, extra):
    problems, direct, entry = _pipeline(rows, **extra)
    raw = rows[0]["snapshot"].get("tags") if rows else None
    if kind == "flag-str" and raw.split(",", 1)[1].strip(" ") == "private-review":
        # The comma-separated syntax trims ASCII spaces around each item: the
        # flag is read, never skipped.
        assert (direct, entry) == (pr_mod.PRIVATE, pr_mod.PRIVATE), label
        return
    assert direct == pr_mod.UNKNOWN, (kind, label)
    assert entry == pr_mod.UNKNOWN, (kind, label)
    if kind in ("repository", "flag", "flag-str", "tags"):
        assert problems == (True,), (kind, label)


@pytest.mark.parametrize("rows,expected", [
    ([_task(tags=("other",))], pr_mod.PUBLIC),
    ([], pr_mod.PUBLIC),
    ([_flag_row()], pr_mod.PRIVATE),
    ([_flag_row(tags="build,private-review")], pr_mod.PRIVATE),
    ([_flag_row(repository="Owner/App")], pr_mod.PRIVATE),  # case-insensitive by design
])
def test_the_clean_canonical_inputs_classify(rows, expected):
    problems, direct, entry = _pipeline(rows)
    assert problems == (False,) * len(rows)
    assert (direct, entry) == (expected, expected)


def test_repository_with_trailing_newline_does_not_normalize():
    assert pr_mod.normalize_repository(REPO + "\n") is None
    assert pr_mod.normalize_repository(REPO) == REPO


def test_whole_value_patterns_on_sha_and_digest():
    assert pr_mod.is_sha256_hex("a" * 64)
    for bad in ["a" * 64 + "\n", " " + "a" * 64, "a" * 65, None, 7]:
        assert not pr_mod.is_sha256_hex(bad)
    with pytest.raises(pr_mod.PrivateReviewError, match="40-hex"):
        pr_mod.store_private_verdict(repo=REPO, pr=PR, head=HEAD + "\n", lens="arch",
                                     agent="waxwing", verdict="approve", body=BODY,
                                     request=lambda *a, **k: pytest.fail("no call"))


@pytest.mark.parametrize("row_id", ["", " ent_1", "ent_1\n", "ent\x001", "x" * 300, 7, None])
def test_malformed_row_identity_is_unknown(row_id):
    row = _task(tags=("other",))
    row["entity_id"] = row_id
    assert _answer([row]).status == pr_mod.UNKNOWN


# ── PUBLIC has exactly one positive path ────────────────────────────────────


def test_public_is_built_in_one_place_only():
    """Fails if any new branch constructs a PUBLIC answer outside
    `_answer_public`: the PUBLIC constant may appear only in its own
    definition, the `may_post_reviewer_text` comparison and that one return."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(pr_mod))
    uses = []

    class Visitor(ast.NodeVisitor):
        stack: list = []

        def _visit_def(self, node):
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        visit_FunctionDef = visit_ClassDef = _visit_def

        def visit_Name(self, node):
            if node.id == "PUBLIC":
                uses.append((tuple(self.stack), type(node.ctx).__name__))

        def visit_Constant(self, node):
            if node.value == "public":
                uses.append((tuple(self.stack), "literal"))

    Visitor().visit(tree)
    assert sorted(uses) == sorted([
        ((), "Store"),
        ((), "literal"),
        (("Answer", "may_post_reviewer_text"), "Load"),
        (("_answer_public",), "Load"),
    ]), uses


@pytest.mark.parametrize("field", list(pr_mod._PublicProof.__dataclass_fields__))
def test_every_proof_check_is_required(field):
    full = {name: True for name in pr_mod._PublicProof.__dataclass_fields__}
    assert pr_mod._answer_public(pr_mod._PublicProof(**full)).status == pr_mod.PUBLIC
    for value in (False, None, 1, "yes"):
        proof = pr_mod._PublicProof(**{**full, field: value})
        assert pr_mod._answer_public(proof).status == pr_mod.UNKNOWN


def test_an_exception_inside_the_lookup_is_unknown(monkeypatch):
    def boom(*_a, **_k):
        raise ValueError("synthetic")
    monkeypatch.setattr(pr_mod, "classify_task_row", boom)
    assert _answer([_task(tags=("other",))]).status == pr_mod.UNKNOWN
    assert pr_mod.answer_from_response(
        REPO, PR, {"entities": [_task(tags=("other",))], "total": 1}).status == pr_mod.UNKNOWN
