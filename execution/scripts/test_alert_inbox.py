"""Offline effect tests for the reports-session alert inbox."""

from datetime import datetime, timedelta, timezone
import sys
from types import SimpleNamespace

import pytest

from execution.scripts import alert_inbox as inbox


def eid(suffix):
    return "ent_" + f"{suffix:024x}"


def row(number, level="warn", status="open", *, minutes=0, notify=True):
    entity_id = eid(number)
    return {
        "entity_id": entity_id,
        "entity_type": "escalation",
        "created_at": (
            datetime.now(timezone.utc) - timedelta(minutes=minutes)
        ).isoformat(),
        "snapshot": {
            "entity_type": "escalation",
            "title": f"alert {entity_id}",
            "body": "message",
            "status": status,
            "tags": (["notify"] if notify else []) + [f"level:{level}", "daemon:apis"],
        },
    }


def query(monkeypatch, response):
    calls = []

    def request(payload):
        calls.append(payload)
        assert payload["limit"] == 500 and payload["offset"] == 0
        assert payload["snapshot_filters"] == {"status": {"op": "eq", "value": "open"}}
        return response

    monkeypatch.setattr(inbox, "_query", request)
    return calls


def test_list_orders_newest_first_and_counts_only_open_notify(monkeypatch, capsys):
    calls = query(
        monkeypatch,
        {
            "entities": [
                row(1, minutes=30),
                row(2, "blocker"),
                row(3, notify=False),
                row(4, "info"),
            ],
            "total": 4,
        },
    )
    assert inbox.main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert eid(2) in lines[0] and lines[0].startswith("BLOCKER")
    assert eid(1) in lines[1] and lines[1].startswith("WARN")
    assert (
        lines[2]
        == "counts matching min-level=warn info=0 warn=1 operator_decision=0 blocker=1 critical=0"
    )
    assert len(calls) == 1


def test_list_info_filter_counts_info_alert(monkeypatch, capsys):
    query(monkeypatch, {"entities": [row(1, "info")], "total": 1})
    assert inbox.main(["list", "--min-level", "info"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and lines[0].startswith("WARN info")
    assert lines[1].startswith("counts matching min-level=info info=1 ")


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"cursor": None},
        {"continuation_token": None},
        {"next_cursor": None},
        {"hasMore": False},
        {"has_more": False},
        {"hasmore": False},
        {"offset": 0},
        {"page": 1},
        {"page_size": 500},
        {"limit_reached": False},
        {"truncated": False},
        {"unexpected": "opaque"},
    ],
)
def test_list_rejects_incomplete_or_extra_page_keys_without_output(
    monkeypatch, capsys, metadata
):
    total = 2 if not metadata else 1
    calls = query(monkeypatch, {"entities": [row(1)], "total": total, **metadata})
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "incomplete alert inbox page" in captured.err
    assert len(calls) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"total": 0},
        {"entities": []},
        {"entities": [row(1)], "total": 2},
        {"entities": [], "total": 0, "extra": None},
        {"entities": [row(i) for i in range(501)], "total": 501},
        [],
        {"entities": "bad", "total": 1},
    ],
)
def test_query_envelope_refuses_all_incomplete_shapes(monkeypatch, capsys, body):
    calls = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return body

    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return Response()

    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(request=request))
    monkeypatch.setattr(
        inbox.sink, "_credentials", lambda: ("https://fake.invalid", "synthetic-token")
    )
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "incomplete alert inbox page" in captured.err
    assert "connection unavailable" not in captured.err
    assert len(calls) == 1
    assert calls[0][0:2] == ("POST", "https://fake.invalid/entities/query")


def test_list_and_watch_only_request_query(monkeypatch, tmp_path, capsys):
    calls = []

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"entities": [row(1)], "total": 1}

    def request(method, url, **kwargs):
        calls.append((method, url))
        return Response()

    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(request=request))
    monkeypatch.setattr(
        inbox.sink, "_credentials", lambda: ("https://fake.invalid", "synthetic-token")
    )
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    assert inbox.main(["list"]) == 0
    inbox.watch_once("warn")
    assert calls == [("POST", "https://fake.invalid/entities/query")] * 2
    assert eid(1) in capsys.readouterr().out


def nested_record(number, types):
    item = row(number)
    inner = item["snapshot"]
    item["snapshot"] = {"entity_type": types[1], "snapshot": inner}
    item["entity_type"] = types[0]
    inner["entity_type"] = types[2]
    return item


def wrapped_record(number):
    item = row(number)
    leaf = item["snapshot"]
    item["snapshot"] = {
        "entity_type": "escalation",
        "observation": {"entity_type": "escalation", "fields": leaf},
    }
    return item


def layered_record(number):
    item = wrapped_record(number)
    layers = [item, item["snapshot"], item["snapshot"]["observation"]]
    leaf = layers[-1]["fields"]
    for layer in layers:
        for field in (
            "entity_id", "status", "tags", "level", "title", "created_at", "updated_at"
        ):
            if field == "level":
                layer[field] = "warn"
            elif field == "updated_at":
                layer[field] = item["created_at"]
            else:
                layer[field] = leaf.get(field, item.get(field))
    leaf["entity_id"] = item["entity_id"]
    leaf["level"] = "warn"
    leaf["created_at"] = item["created_at"]
    leaf["updated_at"] = item["created_at"]
    return item, [*layers, leaf]


@pytest.mark.parametrize("command", ["list", "watch"])
@pytest.mark.parametrize(
    "field",
    [
        "entity_id", "entity_type", "status", "tags", "level", "title",
        "created_at", "updated_at",
    ],
)
@pytest.mark.parametrize("layer", range(4))
@pytest.mark.parametrize("fault", ["conflict", "malformed", "missing"])
def test_every_layer_refuses_inconsistent_fields_before_output(
    monkeypatch, capsys, command, field, layer, fault
):
    bad, layers = layered_record(2)
    target = layers[layer]
    if fault == "missing":
        target.pop(field)
    elif fault == "malformed":
        target[field] = 17
    elif field == "entity_id":
        target[field] = eid(3)
    elif field == "entity_type":
        target[field] = "task"
    elif field == "tags":
        target[field] = ["notify", "level:blocker", "daemon:apis"]
    elif field in ("created_at", "updated_at"):
        target[field] = "2020-01-01T00:00:00Z"
    else:
        target[field] = "resolved" if field == "status" else "different"
    query(monkeypatch, {"entities": [row(1), bad], "total": 2})
    if command == "watch":
        monkeypatch.setattr(
            inbox, "watch", lambda level, interval: inbox.watch_once(level)
        )
        monkeypatch.setattr(inbox, "_read_seen", lambda: set())
    assert inbox.main([command]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    if fault == "missing":
        problem = "missing"
    elif fault == "malformed" or field == "entity_type":
        problem = "malformed"
    elif field == "entity_id":
        problem = "conflicting"
    else:
        problem = "mismatched"
    assert captured.err == f"alert inbox error: {problem} escalation {field}\n"


def test_resolved_outer_open_inner_is_refused(monkeypatch, capsys):
    bad, layers = layered_record(2)
    layers[0]["status"] = "resolved"
    query(monkeypatch, {"entities": [row(1), bad], "total": 2})
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "mismatched escalation status" in captured.err


@pytest.mark.parametrize("layer", range(4))
@pytest.mark.parametrize("bad_type", [None, "task"])
def test_snapshot_observation_and_fields_each_require_type(
    monkeypatch, capsys, layer, bad_type
):
    data = wrapped_record(1)
    targets = [data]
    for key in ("snapshot", "observation", "fields"):
        targets.append(targets[-1][key])
    if bad_type is None:
        targets[layer].pop("entity_type")
    else:
        targets[layer]["entity_type"] = bad_type
    query(monkeypatch, {"entities": [data], "total": 1})
    assert inbox.main(["list"]) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "types",
    [
        ("task", "escalation", "escalation"),
        ("escalation", "task", "escalation"),
        ("escalation", "escalation", "task"),
    ],
)
def test_list_rejects_conflict_at_every_layer_before_any_output(
    monkeypatch, capsys, types
):
    query(monkeypatch, {"entities": [row(1), nested_record(2, types)], "total": 2})
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "malformed escalation entity_type" in captured.err


@pytest.mark.parametrize(
    "field,value",
    [
        ("entity_id", "ent_000000000000000000000001\n\x1b\x00"),
        ("title", "safe\n\x1b[31m\x00other"),
    ],
)
def test_list_rejects_bad_id_or_sanitizes_title(monkeypatch, capsys, field, value):
    data = row(1)
    if field == "title":
        data["snapshot"][field] = value
    else:
        data[field] = value
    query(monkeypatch, {"entities": [data], "total": 1})
    result = inbox.main(["list"])
    captured = capsys.readouterr()
    assert "\x1b" not in captured.out + captured.err
    assert "\x00" not in captured.out + captured.err
    if field == "entity_id":
        assert result == 1 and captured.out == ""
    else:
        assert result == 0 and "safe" in captured.out and "other" in captured.out
        assert len(captured.out.splitlines()) == 2


@pytest.mark.parametrize("interval", ["nan", "inf", "0", "-1"])
def test_watch_rejects_invalid_interval_before_start(monkeypatch, capsys, interval):
    monkeypatch.setattr(inbox, "watch", lambda *_: pytest.fail("watch started"))
    with pytest.raises(SystemExit) as exc:
        inbox.main(["watch", "--interval", interval])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--interval must be finite and positive" in captured.err


@pytest.mark.parametrize(
    "failure,reason",
    [
        (inbox.IncompletePage, "incomplete query"),
        (inbox.SeenStateError, "unreadable seen-state file; check the watch state"),
        (inbox.SeenStateWriteError, "seen-state write failed; check state storage"),
        (inbox.ConnectionUnavailable, "connection unavailable"),
    ],
)
def test_watch_reports_safe_specific_reason_and_retries(
    monkeypatch, capsys, failure, reason
):
    marker = "secret-token?access_token=hidden"
    calls = []

    def once(_minimum):
        calls.append(1)
        if len(calls) == 1:
            raise failure(marker)

    monkeypatch.setattr(inbox, "watch_once", once)

    def sleep(_interval):
        if len(calls) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(inbox.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        inbox.watch("warn", 1)
    out = capsys.readouterr().out
    assert len(calls) == 2 and f"alert inbox error: {reason}; retrying" in out
    assert marker not in out and "access_token" not in out


def test_watch_retries_malformed_page_then_prints_valid_page(monkeypatch, tmp_path, capsys):
    bad, layers = layered_record(2)
    layers[0]["status"] = "resolved"
    pages = iter([
        {"entities": [row(1), bad], "total": 2},
        {"entities": [row(3)], "total": 1},
    ])
    calls = []
    monkeypatch.setattr(inbox, "_query", lambda _: (calls.append(1), next(pages))[1])
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)

    def sleep(_interval):
        if len(calls) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(inbox.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        inbox.watch("warn", 1)
    captured = capsys.readouterr()
    assert len(calls) == 2
    assert eid(1) not in captured.out
    assert eid(3) in captured.out
    assert captured.err == "alert inbox error: mismatched escalation status; retrying\n"


def test_watch_reports_each_malformed_cause_once(monkeypatch, capsys):
    bad_status, layers = layered_record(2)
    layers[0]["status"] = "resolved"
    bad_level = row(3)
    bad_level["snapshot"]["tags"] = ["notify", "level:unknown"]
    pages = iter([bad_status, bad_status, bad_level])
    calls = []

    def request(_payload):
        calls.append(1)
        return {"entities": [row(1), next(pages)], "total": 2}

    monkeypatch.setattr(inbox, "_query", request)
    monkeypatch.setattr(inbox, "_read_seen", lambda: set())

    def sleep(_interval):
        if len(calls) == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(inbox.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        inbox.watch("warn", 1)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        "alert inbox error: mismatched escalation status; retrying",
        "alert inbox error: malformed escalation level; retrying",
    ]


def test_watch_truncated_page_keeps_seen_file_untouched(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    seen = tmp_path / "alert-inbox-seen.json"
    seen.write_text(f'["{eid(3)}"]')
    original = seen.read_bytes()
    query(monkeypatch, {"entities": [row(1)], "total": 2})
    with pytest.raises(inbox.IncompletePage):
        inbox.watch_once("warn")
    assert seen.read_bytes() == original and capsys.readouterr().out == ""


def test_watch_prints_once_across_polls(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    batches = iter([[row(1)], [row(1), row(2)]])
    monkeypatch.setattr(inbox, "_open_alerts", lambda _: next(batches))
    inbox.watch_once("warn")
    inbox.watch_once("warn")
    out = capsys.readouterr().out
    assert out.count(eid(1)) == 2 and out.count(eid(2)) == 2
    assert inbox._state_path().stat().st_mode & 0o777 == 0o600


def test_watch_state_write_ignores_planted_temporary_name_and_symlink(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (tmp_path / "alert-inbox-seen.tmp").symlink_to(victim)
    inbox._write_seen({eid(1)})
    assert victim.read_text() == "keep"
    assert inbox._read_seen() == {eid(1)}


def test_watch_state_write_failure_reports_safe_reason_and_may_repeat_alert(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    query(monkeypatch, {"entities": [row(1)], "total": 1})
    marker = "secret-token?access_token=hidden"
    real_replace = inbox.os.replace
    attempts = []

    def replace(src, dst):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError(marker)
        return real_replace(src, dst)

    monkeypatch.setattr(inbox.os, "replace", replace)

    def sleep(_interval):
        if len(attempts) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(inbox.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        inbox.watch("warn", 1)
    captured = capsys.readouterr()
    out = captured.out
    assert len(attempts) == 2
    assert (
        "alert inbox error: seen-state write failed; check state storage; retrying"
        in out
    )
    assert out.count(eid(1)) == 4  # each printed attempt contains title and ID
    assert marker not in captured.out + captured.err
    assert inbox._read_seen() == {eid(1)}


@pytest.mark.parametrize("command", ["list", "watch"])
@pytest.mark.parametrize("notify", [True, False])
@pytest.mark.parametrize("problem", ["missing", "duplicate", "unrecognised", "malformed_tags"])
def test_every_row_level_tag_refuses_whole_page_before_output(
    monkeypatch, capsys, command, notify, problem
):
    bad = row(2, notify=notify)
    tags = bad["snapshot"]["tags"]
    if problem == "missing":
        tags.remove("level:warn")
    elif problem == "duplicate":
        tags.append("level:blocker")
    elif problem == "unrecognised":
        tags[tags.index("level:warn")] = "level:unknown"
    else:
        tags.append(17)
    query(monkeypatch, {"entities": [row(1), bad], "total": 2})
    if command == "watch":
        monkeypatch.setattr(inbox, "watch", lambda level, interval: inbox.watch_once(level))
        monkeypatch.setattr(inbox, "_read_seen", lambda: set())
    assert inbox.main([command]) == 1
    captured = capsys.readouterr()
    field = "tags" if problem == "malformed_tags" else "level"
    assert captured.out == ""
    assert captured.err == f"alert inbox error: malformed escalation {field}\n"


def test_layered_snapshot_updated_at_controls_age_and_sort(monkeypatch, capsys):
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    recent = row(1)
    recent["created_at"] = (now - timedelta(days=3)).isoformat()
    recent["snapshot"]["updated_at"] = (now - timedelta(minutes=2)).isoformat()
    older = row(2)
    older["created_at"] = (now - timedelta(hours=1)).isoformat()
    created_only = row(3)
    created_only["created_at"] = (now - timedelta(minutes=30)).isoformat()
    invalid_update = row(4)
    invalid_update["created_at"] = (now - timedelta(minutes=45)).isoformat()
    invalid_update["snapshot"]["updated_at"] = "broken"
    query(
        monkeypatch,
        {"entities": [older, recent, created_only, invalid_update], "total": 4},
    )

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 1, tzinfo=tz)

    monkeypatch.setattr(inbox, "datetime", Clock)
    assert inbox.main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert eid(1) in lines[0] and lines[0].endswith("2m")
    assert eid(3) in lines[1] and lines[1].endswith("30m")
    assert eid(4) in lines[2] and lines[2].endswith("45m")
    assert eid(2) in lines[3] and lines[3].endswith("60m")


def test_credentials_never_appear_in_output(monkeypatch, capsys):
    marker = "synthetic-private-value"
    monkeypatch.setattr(
        inbox.sink,
        "_credentials",
        lambda: ("https://fake.invalid?secret=hidden", marker),
    )
    monkeypatch.setitem(
        sys.modules,
        "httpx",
        SimpleNamespace(
            request=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError(marker))
        ),
    )
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert (
        marker not in captured.out + captured.err
        and "secret=hidden" not in captured.err
    )


@pytest.mark.parametrize(
    "fault",
    [
        "malformed_row",
        "malformed_level",
        "missing_status",
        "non_open_status",
        "snapshot_other_type",
        "row_other_type",
        "duplicate_id",
        "non_string_tag",
        "non_string_title",
    ],
)
def test_list_fails_closed_on_bad_row(monkeypatch, capsys, fault):
    bad = row(2)
    if fault == "malformed_row":
        bad = "not a row"
    elif fault == "malformed_level":
        bad["snapshot"]["tags"] = ["notify", "level:unknown"]
    elif fault == "missing_status":
        bad["snapshot"].pop("status")
    elif fault == "non_open_status":
        bad["snapshot"]["status"] = "resolved"
    elif fault == "snapshot_other_type":
        bad["snapshot"]["entity_type"] = "task"
    elif fault == "row_other_type":
        bad["entity_type"] = "task"
        bad["snapshot"].pop("entity_type")
    elif fault == "duplicate_id":
        bad["entity_id"] = eid(1)
    elif fault == "non_string_title":
        bad["snapshot"]["title"] = 17
    else:
        bad["snapshot"]["tags"].append(17)
    query(monkeypatch, {"entities": [row(1), bad], "total": 2})
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "alert inbox error" in captured.err


def test_watch_unreadable_state_has_safe_reason(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    (tmp_path / "alert-inbox-seen.json").write_text("bad json secret-token")

    def sleep(_interval):
        raise KeyboardInterrupt

    monkeypatch.setattr(inbox.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        inbox.watch("warn", 1)
    out = capsys.readouterr().out
    assert "unreadable seen-state file" in out and "secret-token" not in out


def test_watch_state_read_oserror_has_safe_reason(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    marker = "secret-token?access_token=hidden"
    real_read = inbox.Path.read_text

    def unreadable(path, *args, **kwargs):
        if path.name == "alert-inbox-seen.json":
            raise OSError(marker)
        return real_read(path, *args, **kwargs)

    monkeypatch.setattr(inbox.Path, "read_text", unreadable)
    monkeypatch.setattr(
        inbox.time, "sleep", lambda _: (_ for _ in ()).throw(KeyboardInterrupt)
    )
    with pytest.raises(KeyboardInterrupt):
        inbox.watch("warn", 1)
    captured = capsys.readouterr()
    assert "unreadable seen-state file; check the watch state" in captured.out
    assert marker not in captured.out + captured.err


def test_print_failure_does_not_save_seen_id(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    monkeypatch.setattr(inbox, "_open_alerts", lambda _: [row(1)])
    real_print = print
    calls = []

    def failing_print(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("private-sentinel")
        return real_print(*args, **kwargs)

    monkeypatch.setattr("builtins.print", failing_print)
    with pytest.raises(OSError):
        inbox.watch_once("warn")
    assert inbox._read_seen() == set()
    assert capsys.readouterr().out == ""
    inbox.watch_once("warn")
    assert inbox._read_seen() == {eid(1)}
    assert eid(1) in capsys.readouterr().out


@pytest.mark.parametrize(
    "timestamp,age",
    [
        (None, "age unknown"),
        ("broken", "age unknown"),
        ("2030-01-01T00:00:00Z", "0m"),
        ("2027-01-01T00:00:00", "age unknown"),
    ],
)
def test_age_unknown_or_future_with_pinned_clock(monkeypatch, capsys, timestamp, age):
    item = row(1)
    if timestamp is None:
        item.pop("created_at")
    else:
        item["created_at"] = timestamp
    query(monkeypatch, {"entities": [row(2, minutes=10), item], "total": 2})

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 1, tzinfo=tz)

    monkeypatch.setattr(inbox, "datetime", Clock)
    assert inbox.main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert eid(1) in lines[0] and lines[0].endswith(age)
