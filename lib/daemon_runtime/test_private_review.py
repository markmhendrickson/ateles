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


def _status(data):
    return pr_mod.private_review_status(REPO, PR, request=lambda *a, **k: data).status


@pytest.mark.parametrize(
    "data",
    [{"entities": [], "has_more": False},
     {"entities": [_task(tags=("other",))], "has_more": False},
     {"entities": [_task(tags=("other",))], "has_more": False, "total": 1}],
    ids=["no-total", "no-total-one-row", "matching-total"],
)
def test_has_more_false_on_one_response_is_public(data):
    """One read that says nothing is left to page is complete; a total is not
    required, and a present total that matches keeps it complete."""
    assert _status(data) == pr_mod.PUBLIC


def test_has_more_false_still_finds_a_flag():
    assert _status({"entities": [_task()], "has_more": False}) == pr_mod.PRIVATE


@pytest.mark.parametrize(
    "data",
    [{"entities": [], "has_more": False, "total": 1},
     {"entities": [_task(tags=("other",))], "has_more": False, "total": 0},
     {"entities": [], "has_more": False, "total": "0"},
     {"entities": [], "has_more": False, "total": None},
     {"entities": [], "has_more": True},
     {"entities": [], "has_more": True, "total": 0},
     {"entities": []},
     {"entities": [], "has_more": "false"},
     {"entities": [], "has_more": 0},
     {"entities": [], "has_more": False, "next_cursor": "abc"},
     {"entities": [], "has_more": False, "next_offset": 100},
     {"entities": [], "has_more": False, "next_offset": 0},
     {"entities": [], "total": 0, "next_offset": 100},
     {"entities": "nope", "has_more": False}],
    ids=["mismatched-total-above", "mismatched-total-below", "total-string",
         "total-null", "has-more-true", "has-more-true-with-total", "has-more-absent",
         "has-more-string", "has-more-zero", "cursor", "offset", "offset-zero",
         "offset-with-total", "rows-malformed"],
)
def test_has_more_rule_fails_closed(data):
    assert _status(data) == pr_mod.UNKNOWN


def test_has_more_false_over_one_page_of_rows_is_unknown():
    rows = [{**_task(repo="x/y", tags=("other",)), "entity_id": f"ent_{i}"}
            for i in range(pr_mod.QUERY_LIMIT + 1)]
    assert _status({"entities": rows[:-1], "has_more": False}) == pr_mod.PUBLIC
    assert _status({"entities": rows, "has_more": False}) == pr_mod.UNKNOWN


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


def test_lookup_makes_exactly_one_request():
    calls = []

    def request(method, path, body=None, **_kw):
        calls.append((method, path))
        return {"entities": [], "total": 0}

    assert pr_mod.private_review_status(REPO, PR, request=request).status == pr_mod.PUBLIC
    assert calls == [("POST", "/entities/query")]


@pytest.mark.parametrize(
    "data",
    [{"entities": [], "total": 1, "has_more": True, "next_cursor": "page-2"},
     {"entities": [], "total": 0, "next_cursor": "page-2"},
     {"entities": [], "total": 0, "has_more": True},
     {"entities": [], "total": 0, "truncated": True},
     {"entities": [], "total": 0, "complete": False},
     {"entities": [], "total": 0, "has_more": None}],
    ids=["more-pages", "cursor", "has-more", "truncated", "incomplete", "has-more-null"],
)
def test_a_response_that_continues_is_unknown_never_paged(data):
    """No answer is assembled from more than one response."""
    calls = []

    def request(method, path, body=None, **_kw):
        calls.append(body)
        return data

    assert pr_mod.private_review_status(REPO, PR, request=request).status == pr_mod.UNKNOWN
    assert len(calls) == 1 and "cursor" not in calls[0]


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
        {"entities": [_task()], "total": 0},
        {"entities": [_task()], "total": True},
        {"entities": [_task()], "total": 1, "has_more": True},
        {"entities": [_task()], "total": 1, "has_more": "false"},
        {"entities": [_task()], "total": 1, "next_cursor": "abc"},
        {"entities": [_task()]},
        {"entities": {"0": _task()}, "total": 1},
        {"entities": (_task(),), "total": 1},
        {"entities": None, "total": 0},
    ],
    ids=["total-above-rows", "total-below-rows", "total-bool", "has-more",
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
    """The answer from the whole-response path and from the entry point."""
    direct = pr_mod.answer_from_response(
        REPO, PR, {"entities": rows, "total": len(rows)})
    return direct.status, _answer(rows).status


@pytest.mark.parametrize("pr", _WRONG_PR, ids=_WRONG_PR_IDS)
@pytest.mark.parametrize("tags", ["absent", [], ["build"]], ids=["no-tags", "empty", "other"])
def test_an_untagged_task_with_a_repository_is_unrelated_in_both_paths(pr, tags):
    assert _both_paths([_ordinary(pr, tags=tags)]) == (pr_mod.PUBLIC,) * 2


@pytest.mark.parametrize("pr", ["absent", "12", None, 0], ids=["absent", "str", "none", "zero"])
def test_a_flagged_task_without_a_valid_pr_number_is_unknown(pr):
    row = _ordinary(pr, tags=["private-review"])
    assert _both_paths([row]) == (pr_mod.UNKNOWN,) * 2


@pytest.mark.parametrize("repo", [None, 7, "not a repo"], ids=["none", "int", "not-owner-name"])
def test_a_flagged_task_with_a_malformed_repository_is_unknown(repo):
    row = _ordinary(PR, tags=["private-review"], repo=repo)
    assert _both_paths([row]) == (pr_mod.UNKNOWN,) * 2


@pytest.mark.parametrize("tags", ['["build", 7]', None, ["build", 7]],
                         ids=["json-text-non-string", "none", "non-string-element"])
def test_malformed_tags_on_a_task_with_a_repository_is_unknown(tags):
    assert _both_paths([_ordinary(tags=tags)]) == (pr_mod.UNKNOWN,) * 2


def test_a_flag_naming_this_pr_is_private_and_another_pr_public():
    assert _both_paths([_task()]) == (pr_mod.PRIVATE,) * 2
    assert _both_paths([_task(pr=PR + 1)]) == (pr_mod.PUBLIC,) * 2


def test_a_flag_among_twelve_ordinary_build_tasks_is_private():
    rows = [_ordinary(entity_id=f"ent_build_{i}") for i in range(12)] + [_task()]
    assert _both_paths(rows) == (pr_mod.PRIVATE,) * 2


# ── one validation, one PUBLIC path ─────────────────────────────────────────


@pytest.mark.parametrize(
    "rows",
    [[{"snapshot": {"tags": ["build"]}}],
     [{"entity_id": "", "snapshot": {}}],
     [{"entity_id": "ent 1", "snapshot": {}}],
     [{"entity_id": "ent_1", "snapshot": {}}, {"entity_id": "ent_1", "snapshot": {}}],
     [{"entity_id": "ent_1", "entity_type": "pr_review", "snapshot": {}}],
     ["ent_1"]],
    ids=["no-identity", "empty-identity", "spaced-identity", "repeated-identity",
         "not-a-task", "not-an-object"],
)
def test_every_entry_point_checks_row_identity_and_type(rows):
    """The exported single-response function applies the same row checks as
    the lookup: neither can read these rows as PUBLIC."""
    assert _both_paths(rows) == (pr_mod.UNKNOWN,) * 2


def test_both_entry_points_call_the_one_validation(monkeypatch):
    seen = []
    real = pr_mod._validate_response
    monkeypatch.setattr(pr_mod, "_validate_response", lambda data: seen.append(data) or real(data))
    _both_paths([])
    assert len(seen) == 2


def test_public_is_built_in_exactly_one_place():
    """Fails if any other code path can construct a PUBLIC answer."""
    import ast
    import inspect

    source = inspect.getsource(pr_mod)
    builders = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Answer":
                args = list(node.args) + [k.value for k in node.keywords]
                if any((isinstance(a, ast.Name) and a.id == "PUBLIC")
                       or (isinstance(a, ast.Constant) and a.value == pr_mod.PUBLIC)
                       for a in args):
                    builders.append(fn.name)
    assert builders == ["_answer_public"]
    assert source.count(f'"{pr_mod.PUBLIC}"') == 1  # the constant itself


def test_public_needs_every_proof_field(monkeypatch):
    fields = list(pr_mod._PublicProof.__dataclass_fields__)
    every = dict.fromkeys(fields, True)
    assert pr_mod._answer_public(pr_mod._PublicProof(**every)).status == pr_mod.PUBLIC
    for name in fields:
        proof = pr_mod._PublicProof(**{**every, name: False})
        assert pr_mod._answer_public(proof).status == pr_mod.UNKNOWN
    assert pr_mod._answer_public(pr_mod._PublicProof(**dict.fromkeys(fields, 1))).status == pr_mod.UNKNOWN
    monkeypatch.setattr(pr_mod, "_answer_public", lambda proof: pr_mod.Answer(pr_mod.UNKNOWN, "x"))
    assert _both_paths([]) == (pr_mod.UNKNOWN,) * 2


def test_an_exception_while_classifying_is_unknown(monkeypatch):
    def boom(_snap):
        raise ValueError("boom")

    monkeypatch.setattr(pr_mod, "classify_task_row", boom)
    assert _both_paths([_task(pr=PR + 1)]) == (pr_mod.UNKNOWN,) * 2


# ── legacy string tags refuse every line boundary before parsing ────────────

_LINE_BREAKS = {"lf": "\n", "cr": "\r", "vt": "\x0b", "ff": "\x0c", "fs": "\x1c",
                "gs": "\x1d", "rs": "\x1e", "nel": "\x85", "ls": " ", "ps": " "}
_CONTROLS = {"nul": "\x00", "soh": "\x01", "esc": "\x1b", "del": "\x7f", "c1": "\x9b",
             "zwsp": "​"}
_SEPARATORS = {**_LINE_BREAKS, **_CONTROLS, "tab": "\t"}


@pytest.mark.parametrize("sep", list(_SEPARATORS.values()), ids=list(_SEPARATORS))
@pytest.mark.parametrize(
    "template", ["build,{}private-review", "build,private-review{}", '["build",{}"private-review"]'],
    ids=["comma-inner", "comma-trailing", "json-between-tokens"],
)
def test_legacy_string_tags_with_a_separator_are_unknown(sep, template):
    tags = template.format(sep)
    assert pr_mod.task_tags({"tags": tags}) is None
    assert _both_paths([_task_with_raw_tags(tags, pr=PR + 1)]) == (pr_mod.UNKNOWN,) * 2


@pytest.mark.parametrize("tags", ["build,private-review", '["build", "private-review"]'])
def test_clean_legacy_string_tags_flag_the_pr(tags):
    assert _both_paths([_task_with_raw_tags(tags)]) == (pr_mod.PRIVATE,) * 2


# ── malformed input through the whole pipeline ──────────────────────────────


def _fullwidth(text):
    return "".join(chr(ord(ch) + 0xFEE0) if "!" <= ch <= "~" else ch for ch in text)


_MUTATIONS = [
    ("leading-space", lambda c: " " + c),
    ("trailing-space", lambda c: c + " "),
    ("leading-tab", lambda c: "\t" + c),
    ("trailing-tab", lambda c: c + "\t"),
    ("trailing-newline", lambda c: c + "\n"),
    *[(f"inner-{n}", lambda c, ch=ch: c[:3] + ch + c[3:]) for n, ch in _LINE_BREAKS.items()],
    *[(f"trailing-{n}", lambda c, ch=ch: c + ch) for n, ch in _LINE_BREAKS.items()],
    *[(f"inner-{n}", lambda c, ch=ch: c[:3] + ch + c[3:]) for n, ch in _CONTROLS.items()],
    ("fullwidth", _fullwidth),
    ("empty", lambda c: ""),
    ("very-long", lambda c: c + "a" * 5000),
    ("type-none", lambda c: None),
    ("type-int", lambda c: 7),
    ("type-list", lambda c: [c]),
    ("type-dict", lambda c: {"value": c}),
    ("type-bytes", lambda c: c.encode()),
]
_CASE_MUTATIONS = [
    ("upper", str.upper),
    ("title", str.title),
    ("first-upper", lambda c: c[0].upper() + c[1:]),
    ("unicode-dash", lambda c: c.replace("-", "‐")),
]


def _pipeline(*, repo=REPO, entity_id="ent_flag", repository=REPO, tag="private-review"):
    """A flag on ANOTHER PR of this repository: clean, it reads PUBLIC."""
    row = {"entity_id": entity_id,
           "snapshot": {"repository": repository, "pr_number": PR + 1, "tags": ["build", tag]}}
    data = {"entities": [row], "total": 1}
    via_entry = pr_mod.private_review_status(repo, PR, request=lambda *a, **k: data)
    direct = pr_mod.answer_from_response(repo, PR, data)
    return via_entry.status, direct.status


# Case variants apply to the flag tag only: a repository's case names the same
# GitHub repository by design (test_case_variants_of_the_repository_name_the_same_flag),
# and an entity id is opaque.
_FIELDS = {"tag": "private-review", "repository": REPO, "entity_id": "ent_flag", "repo": REPO}
_TABLE = [
    (f"{field}-{name}", field, fn(clean))
    for field, clean in _FIELDS.items()
    for name, fn in _MUTATIONS + (_CASE_MUTATIONS if field == "tag" else [])
]


def test_the_canonical_clean_input_is_public():
    assert _pipeline() == (pr_mod.PUBLIC,) * 2


@pytest.mark.parametrize("field,value", [(f, v) for _i, f, v in _TABLE],
                         ids=[i for i, _f, _v in _TABLE])
def test_every_malformed_input_is_unknown_through_the_pipeline(field, value):
    assert _pipeline(**{field: value}) == (pr_mod.UNKNOWN,) * 2


def test_the_malformed_table_size():
    assert len(_MUTATIONS) == 39
    assert len(_TABLE) == 4 * 39 + len(_CASE_MUTATIONS)
