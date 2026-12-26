"""Offline tests of the dedicated private-review flag lookup and verdict store."""

from __future__ import annotations

import hashlib

import pytest

from lib.daemon_runtime import private_review as pr_mod

REPO = "owner/app"
PR = 12
HEAD = "b" * 40
BODY = "<!-- review:arch commit=" + HEAD + " -->\nfull reviewer text\n"


def _sentinel():
    return {"entity_id": "ent_index", "entity_type": "private_review_flag",
            "snapshot": {"flag_key": "private_review_flag_index",
                         "index_marker": True, "record_version": "1.0"}}


def _flag(*, repo=REPO, pr=PR, status="active"):
    return {"entity_id": "ent_flag", "entity_type": "private_review_flag",
            "snapshot": {"flag_key": f"{repo.lower() if isinstance(repo, str) else repo}#{pr}", "repository": repo,
                         "pr_number": pr, "status": status, "record_version": "1.0"}}


def _answer(rows=None, **extra):
    rows = [_sentinel(), *(rows or [])]
    return pr_mod.answer_from_response(REPO, PR,
        {"entities": rows, "total": len(rows), **extra})


def test_query_targets_small_dedicated_type_without_filter():
    query = pr_mod.flag_query(REPO, PR)
    assert query == {"entity_type": "private_review_flag", "include_snapshots": True,
                     "limit": 100}


def test_complete_sentinel_only_is_public():
    assert _answer().status == pr_mod.PUBLIC
    assert _answer().may_post_reviewer_text


def test_active_flag_is_private():
    assert _answer([_flag()]).status == pr_mod.PRIVATE


def test_other_or_released_flag_is_public():
    assert _answer([_flag(pr=PR + 1)]).status == pr_mod.PUBLIC
    assert _answer([_flag(status="released")]).status == pr_mod.PUBLIC


@pytest.mark.parametrize("status, expected", [
    ("released", pr_mod.PUBLIC),
    ("active", pr_mod.PRIVATE),
])
def test_stored_record_version_rows_decide_review_status(status, expected):
    sentinel = {"entity_id": "ent_index", "entity_type": "private_review_flag",
                "snapshot": {"flag_key": "private_review_flag_index",
                             "index_marker": True, "record_version": "1.0"}}
    flag = {"entity_id": "ent_flag", "entity_type": "private_review_flag",
            "snapshot": {"flag_key": "owner/app#12", "repository": REPO,
                         "pr_number": PR, "status": status, "record_version": "1.0"}}
    answer = pr_mod.answer_from_response(REPO, PR,
        {"entities": [sentinel, flag], "total": 2})
    assert answer.status == expected
    assert answer.may_post_reviewer_text is (expected == pr_mod.PUBLIC)


def test_old_shape_sentinel_without_record_version_is_unknown():
    sentinel = {"entity_id": "ent_index", "entity_type": "private_review_flag",
                "snapshot": {"flag_key": "private_review_flag_index",
                             "index_marker": True, "schema_version": "1.0"}}
    answer = pr_mod.answer_from_response(REPO, PR,
        {"entities": [sentinel], "total": 1})
    assert answer.status == pr_mod.UNKNOWN
    assert not answer.may_post_reviewer_text


def test_old_shape_flag_without_record_version_is_unknown():
    flag = _flag()
    del flag["snapshot"]["record_version"]
    flag["snapshot"]["schema_version"] = "1.0"
    answer = _answer([flag])
    assert answer.status == pr_mod.UNKNOWN
    assert not answer.may_post_reviewer_text


@pytest.mark.parametrize("payload, expected", [
    ({"entities": [{"entity_type": "private_review_flag", "flag_key": "owner/app#12",
                    "repository": "owner/app", "pr_number": 12, "status": "active",
                    "record_version": "1.0"}]},
     pr_mod.PRIVATE),
    ({"entities": [{"entity_type": "private_review_flag", "flag_key": "owner/app#12",
                    "repository": "owner/app", "pr_number": 12, "status": "released",
                    "record_version": "1.0"}]},
     pr_mod.PUBLIC),
])
def test_documented_store_payloads_are_readable(payload, expected):
    stored = payload["entities"][0]
    row = {"entity_id": "ent_flag", "entity_type": stored["entity_type"],
           "snapshot": {key: value for key, value in stored.items() if key != "entity_type"}}
    answer = _answer([row])
    assert answer.status == expected
    assert answer.may_post_reviewer_text is (expected == pr_mod.PUBLIC)


@pytest.mark.parametrize("stored", ["Owner/App", "OWNER/APP", REPO])
def test_repository_case_variants_name_same_flag(stored):
    assert _answer([_flag(repo=stored)]).status == pr_mod.PRIVATE


@pytest.mark.parametrize("value", [True, str(PR), float(PR), None, 0])
def test_non_strict_pr_number_is_unknown(value):
    assert _answer([_flag(pr=value)]).status == pr_mod.UNKNOWN


@pytest.mark.parametrize("change", [
    {"flag_key": None},
    {"repository": "owner /app"}, {"repository": None},
    {"status": "ACTIVE"}, {"status": "active "}, {"status": None},
])
def test_malformed_or_ambiguous_flag_is_unknown(change):
    row = _flag()
    row["snapshot"].update(change)
    assert _answer([row]).status == pr_mod.UNKNOWN


@pytest.mark.parametrize("defect", [
    "key_pr_mismatch", "key_repository_mismatch", "record_version_2",
    "record_version_missing", "extra_field", "reason_label", "tags",
])
@pytest.mark.parametrize("placement", ["later_page", "different_pr"])
def test_malformed_flag_anywhere_withholds_reviewer_text(defect, placement):
    bad = _flag(pr=PR + 1 if placement == "different_pr" else PR)
    bad["entity_id"] = "ent_bad"
    snap = bad["snapshot"]
    if defect == "key_pr_mismatch":
        snap["flag_key"] = f"{REPO}#{snap['pr_number'] + 1}"
    elif defect == "key_repository_mismatch":
        snap["flag_key"] = f"other/app#{snap['pr_number']}"
    elif defect == "record_version_2":
        snap["record_version"] = "2.0"
    elif defect == "record_version_missing":
        del snap["record_version"]
    elif defect == "extra_field":
        snap["undeclared"] = "value"
    elif defect == "reason_label":
        snap["reason_label"] = "private"
    else:
        snap["tags"] = ["ordinary"]
    if placement == "later_page":
        answer, _ = _paged_lookup([
            {"entities": [_sentinel()], "total": 2, "next_cursor": "next"},
            {"entities": [bad], "total": 2, "next_cursor": None},
        ])
    else:
        answer = _answer([bad])
    assert answer.status == pr_mod.UNKNOWN
    assert not answer.may_post_reviewer_text


def test_malformed_row_beside_active_flag_is_unknown():
    bad = _flag(pr=PR + 1)
    bad["entity_id"] = "ent_bad"
    bad["snapshot"]["pr_number"] = "13"
    assert _answer([_flag(), bad]).status == pr_mod.UNKNOWN


@pytest.mark.parametrize("row", [
    {"entity_id": "ent_bad"},
    {"entity_id": "", "snapshot": {}},
    {"entity_id": "ent bad", "snapshot": {}},
    {"entity_id": "ent_bad", "entity_type": "task", "snapshot": {}},
    "not a row",
])
def test_unreadable_row_identity_or_type_is_unknown(row):
    assert _answer([row]).status == pr_mod.UNKNOWN


def test_duplicate_row_identity_is_unknown():
    assert _answer([_flag(), _flag()]).status == pr_mod.UNKNOWN


def _paged_lookup(pages):
    calls = []
    def request(method, path, body):
        assert (method, path) == ("POST", "/entities/query")
        calls.append(body)
        return pages[len(calls) - 1]
    answer = pr_mod.private_review_status(REPO, PR, request=request)
    return answer, calls


def test_three_pages_together_prove_public():
    pages = [
        {"entities": [_sentinel()], "total": 3, "next_cursor": "c1"},
        {"entities": [_flag(pr=PR + 1)], "total": 3, "next_cursor": "c2"},
        {"entities": [_flag(pr=PR + 2)], "total": 3, "next_cursor": None},
    ]
    pages[2]["entities"][0]["entity_id"] = "ent_other_2"
    answer, calls = _paged_lookup(pages)
    assert answer.status == pr_mod.PUBLIC and answer.may_post_reviewer_text
    assert [body.get("cursor") for body in calls] == [None, "c1", "c2"]


def test_later_page_active_flag_is_private():
    answer, _ = _paged_lookup([
        {"entities": [_sentinel()], "total": 2, "next_cursor": "c1"},
        {"entities": [_flag()], "total": 2, "next_cursor": None},
    ])
    assert answer.status == pr_mod.PRIVATE and not answer.may_post_reviewer_text


def test_later_page_changed_total_is_unknown():
    answer, _ = _paged_lookup([
        {"entities": [_sentinel()], "total": 2, "next_cursor": "c1"},
        {"entities": [_flag(pr=PR + 1)], "total": 3, "next_cursor": None},
    ])
    assert answer.status == pr_mod.UNKNOWN and not answer.may_post_reviewer_text


def test_terminal_page_short_of_total_is_unknown():
    answer, _ = _paged_lookup([
        {"entities": [_sentinel()], "total": 3, "next_cursor": "c1"},
        {"entities": [_flag(pr=PR + 1)], "total": 3, "next_cursor": None},
    ])
    assert answer.status == pr_mod.UNKNOWN and not answer.may_post_reviewer_text


@pytest.mark.parametrize("later_page", [{"total": 2, "next_cursor": None},
                                      {"entities": None, "total": 2, "next_cursor": None},
                                      {"entities": {}, "total": 2, "next_cursor": None}])
def test_later_page_without_entity_list_is_unknown(later_page):
    answer, _ = _paged_lookup([
        {"entities": [_sentinel()], "total": 2, "next_cursor": "c1"},
        later_page,
    ])
    assert answer.status == pr_mod.UNKNOWN and not answer.may_post_reviewer_text


def test_repeated_entity_identity_across_pages_is_unknown():
    repeated = _flag(pr=PR + 1)
    repeated["entity_id"] = _sentinel()["entity_id"]
    answer, _ = _paged_lookup([
        {"entities": [_sentinel()], "total": 2, "next_cursor": "c1"},
        {"entities": [repeated], "total": 2, "next_cursor": None},
    ])
    assert answer.status == pr_mod.UNKNOWN and not answer.may_post_reviewer_text


@pytest.mark.parametrize("cursor", ["c1", "c0"])
def test_repeated_or_non_advancing_cursor_is_unknown(cursor):
    answer, _ = _paged_lookup([
        {"entities": [_sentinel()], "total": 4, "next_cursor": "c0"},
        {"entities": [_flag(pr=PR + 1)], "total": 4, "next_cursor": "c1"},
        {"entities": [_flag(pr=PR + 2)], "total": 4, "next_cursor": cursor},
    ])
    assert answer.status == pr_mod.UNKNOWN and not answer.may_post_reviewer_text


def test_exceeding_page_cap_is_unknown():
    pages = [
        {"entities": [_sentinel()] if n == 0 else [_flag(pr=PR + n)],
         "total": pr_mod.MAX_QUERY_PAGES + 1, "next_cursor": f"c{n}"}
        for n in range(pr_mod.MAX_QUERY_PAGES)
    ]
    for n, page in enumerate(pages[1:], 1):
        page["entities"][0]["entity_id"] = f"ent_{n}"
    answer, calls = _paged_lookup(pages)
    assert answer.status == pr_mod.UNKNOWN and not answer.may_post_reviewer_text
    assert len(calls) == pr_mod.MAX_QUERY_PAGES


def test_five_thousand_records_are_readable():
    rows = [_sentinel()] + [
        {"entity_id": f"ent_{n}", "snapshot": _flag(pr=PR + n + 1)["snapshot"]}
        for n in range(pr_mod.QUERY_LIMIT * pr_mod.MAX_QUERY_PAGES - 1)
    ]
    pages = [
        {"entities": rows[start:start + pr_mod.QUERY_LIMIT],
         "total": len(rows),
         "next_cursor": f"c{start}" if start + pr_mod.QUERY_LIMIT < len(rows) else None}
        for start in range(0, len(rows), pr_mod.QUERY_LIMIT)
    ]
    answer, calls = _paged_lookup(pages)
    assert answer.status == pr_mod.PUBLIC
    assert len(calls) == pr_mod.MAX_QUERY_PAGES


def test_page_request_error_midway_is_unknown():
    calls = 0
    def request(method, path, body):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise TimeoutError("offline fake timeout")
        return {"entities": [_sentinel()], "total": 2, "next_cursor": "next"}
    answer = pr_mod.private_review_status(REPO, PR, request=request)
    assert calls == 2
    assert answer.status == pr_mod.UNKNOWN and not answer.may_post_reviewer_text


def _duplicate_flags():
    first = _flag(status="active")
    second = _flag(repo="OWNER/APP", status="released")
    second["entity_id"] = "ent_second"
    assert first["entity_id"] != second["entity_id"]
    assert first["snapshot"]["flag_key"] == second["snapshot"]["flag_key"]
    for row in (first, second):
        assert pr_mod.classify_flag_row(row["snapshot"]) == (None, REPO)
    return first, second


def test_duplicate_flag_key_is_unknown():
    first, second = _duplicate_flags()
    answer = _answer([first, second])
    assert answer.status == pr_mod.UNKNOWN and not answer.may_post_reviewer_text


def test_duplicate_flag_key_across_pages_is_unknown():
    first, second = _duplicate_flags()
    paged, _ = _paged_lookup([
        {"entities": [_sentinel(), first], "total": 3, "next_cursor": "next"},
        {"entities": [second], "total": 3, "next_cursor": None},
    ])
    assert paged.status == pr_mod.UNKNOWN and not paged.may_post_reviewer_text


def test_missing_or_malformed_sentinel_is_unknown():
    flag = _flag(pr=PR + 1)
    missing = pr_mod.answer_from_response(REPO, PR, {"entities": [flag], "total": 1})
    assert missing.status == pr_mod.UNKNOWN
    assert "Platform lead must register private_review_flag" in missing.reason
    assert "private_review_flag_index sentinel" in missing.reason
    assert pr_mod.answer_from_response(REPO, PR,
        {"entities": [_flag()], "total": 1}).status == pr_mod.UNKNOWN
    marker = _sentinel()
    marker["snapshot"]["record_version"] = "2.0"
    assert pr_mod.answer_from_response(REPO, PR, {"entities": [marker], "total": 1}).status == pr_mod.UNKNOWN
    marker = _sentinel()
    marker["snapshot"]["flag_key"] = "Private Review Flag Index"
    assert pr_mod.answer_from_response(REPO, PR,
        {"entities": [marker], "total": 1}).status == pr_mod.UNKNOWN


def test_two_sentinels_are_unknown():
    second = _sentinel()
    second["entity_id"] = "ent_index_2"
    assert _answer([second]).status == pr_mod.UNKNOWN


@pytest.mark.parametrize("extra", [
    {"next_cursor": "next"}, {"has_more": True}, {"total": 0},
    {"has_more": "false"}, {"truncated": True}, {"complete": False},
])
def test_incomplete_response_is_unknown(extra):
    assert _answer(**extra).status == pr_mod.UNKNOWN


def test_explicit_has_more_false_without_total_is_public():
    rows = [_sentinel()]
    assert pr_mod.answer_from_response(REPO, PR,
        {"entities": rows, "has_more": False}).status == pr_mod.PUBLIC


def test_request_error_is_unknown():
    def fail(*args, **kwargs):
        raise TimeoutError("offline fake timeout")
    assert pr_mod.private_review_status(REPO, PR, request=fail).status == pr_mod.UNKNOWN


def test_lookup_one_request_and_same_answer_as_direct():
    rows = [_sentinel(), _flag()]
    data = {"entities": rows, "total": len(rows)}
    calls = []
    def fake(method, path, body):
        calls.append((method, path, body))
        return data
    assert pr_mod.private_review_status(REPO, PR, request=fake).status == pr_mod.PRIVATE
    assert len(calls) == 1
    assert pr_mod.answer_from_response(REPO, PR, data).status == pr_mod.PRIVATE


def test_public_requires_every_proof_field():
    fields = pr_mod._PublicProof.__dataclass_fields__
    all_true = dict.fromkeys(fields, True)
    assert pr_mod._answer_public(pr_mod._PublicProof(**all_true)).status == pr_mod.PUBLIC
    for field in fields:
        proof = pr_mod._PublicProof(**{**all_true, field: False})
        assert pr_mod._answer_public(proof).status == pr_mod.UNKNOWN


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




def test_pr_matches_requires_strict_integer():
    assert pr_mod._pr_matches(1, 1)
    for value in (True, "1", 1.0, None):
        assert not pr_mod._pr_matches(value, 1)
        assert not pr_mod._pr_matches(1, value)


def test_store_refuses_non_integer_readback():
    fake = _Store()
    def request(method, path, body=None, **kw):
        out = fake(method, path, body, **kw)
        if method == "GET":
            out["snapshot"]["pr_number"] = "1"
        return out
    with pytest.raises(pr_mod.PrivateReviewError, match="pr_number"):
        pr_mod.store_private_verdict(repo=REPO, pr=1, head=HEAD, lens="arch",
            agent="waxwing", verdict="signed_off", body=BODY, request=request)
