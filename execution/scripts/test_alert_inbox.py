"""Offline effect tests for the reports-session alert inbox."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from execution.scripts import alert_inbox as inbox


def eid(suffix):
    return "ent_" + f"{suffix:024x}"


def row(number, level="warn", status="open", *, minutes=0, notify=True):
    entity_id = eid(number)
    return {
        "entity_id": entity_id,
        "entity_type": "escalation",
        "created_at": (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(),
        "snapshot": {
            "entity_type": "escalation", "title": f"alert {entity_id}", "body": "message",
            "status": status,
            "tags": (["notify"] if notify else []) + [f"level:{level}", "daemon:apis"],
        },
    }


def query(monkeypatch, response):
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path, payload))
        assert method == "POST" and path == "/entities/query"
        assert payload["limit"] == 500 and payload["offset"] == 0
        assert payload["snapshot_filters"] == {"status": {"op": "eq", "value": "open"}}
        return response

    monkeypatch.setattr(inbox, "_request", request)
    return calls


def test_list_orders_newest_first_and_counts_only_open_notify(monkeypatch, capsys):
    calls = query(monkeypatch, {"entities": [row(1, minutes=30), row(2, "blocker"),
                                          row(3, notify=False), row(4, "info")], "total": 4})
    assert inbox.main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert eid(2) in lines[0] and lines[0].startswith("BLOCKER")
    assert eid(1) in lines[1] and lines[1].startswith("WARN")
    assert lines[2] == "counts matching min-level=warn info=0 warn=1 operator_decision=0 blocker=1 critical=0"
    assert len(calls) == 1


def test_list_info_filter_counts_info_alert(monkeypatch, capsys):
    query(monkeypatch, {"entities": [row(1, "info")], "total": 1})
    assert inbox.main(["list", "--min-level", "info"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and lines[0].startswith("WARN info")
    assert lines[1].startswith("counts matching min-level=info info=1 ")


@pytest.mark.parametrize("metadata", [
    {}, {"cursor": None}, {"continuation_token": None}, {"next_cursor": None},
    {"hasMore": False}, {"has_more": False}, {"hasmore": False},
    {"offset": 0}, {"page": 1}, {"page_size": 500},
    {"limit_reached": False}, {"truncated": False}, {"unexpected": "opaque"},
])
def test_list_rejects_incomplete_or_extra_page_keys_without_output(monkeypatch, capsys, metadata):
    total = 2 if not metadata else 1
    calls = query(monkeypatch, {"entities": [row(1)], "total": total, **metadata})
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "incomplete alert inbox page" in captured.err
    assert len(calls) == 1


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


@pytest.mark.parametrize("layer", range(3))
@pytest.mark.parametrize("bad_type", [None, "task"])
def test_each_record_layer_requires_escalation_for_list_and_ack(
    monkeypatch, capsys, layer, bad_type
):
    data = nested_record(1, ("escalation",) * 3)
    target = [data, data["snapshot"], data["snapshot"]["snapshot"]][layer]
    if bad_type is None:
        target.pop("entity_type")
    else:
        target["entity_type"] = bad_type
    query(monkeypatch, {"entities": [data], "total": 1})
    assert inbox.main(["list"]) == 1
    assert capsys.readouterr().out == ""
    calls = ack_world(monkeypatch, data)
    assert inbox.main(["ack", eid(1)]) == 1
    assert [method for method, _, _ in calls] == ["GET"]
    assert capsys.readouterr().out == ""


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
    calls = ack_world(monkeypatch, data)
    assert inbox.main(["ack", eid(1)]) == 1
    assert [method for method, _, _ in calls] == ["GET"]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("types", [
    ("task", "escalation", "escalation"),
    ("escalation", "task", "escalation"),
    ("escalation", "escalation", "task"),
])
def test_list_rejects_conflict_at_every_layer_before_any_output(monkeypatch, capsys, types):
    query(monkeypatch, {"entities": [row(1), nested_record(2, types)], "total": 2})
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "malformed escalation record type" in captured.err


@pytest.mark.parametrize("types", [
    ("task", "escalation", "escalation"),
    ("escalation", "task", "escalation"),
    ("escalation", "escalation", "task"),
])
def test_ack_rejects_conflict_at_every_layer_before_post(monkeypatch, capsys, types):
    data = nested_record(1, types)
    calls = []

    def request(method, path, payload=None):
        calls.append(method)
        return data

    monkeypatch.setattr(inbox, "_request", request)
    assert inbox.main(["ack", eid(1)]) == 1
    assert calls == ["GET"]
    assert capsys.readouterr().out == ""


def ack_world(monkeypatch, data, *, ignored=None, readback=None):
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path, payload))
        if method == "GET":
            return readback if readback is not None and len([c for c in calls if c[0] == "GET"]) > 1 else data
        assert path == "/correct"
        if payload["field"] != ignored:
            data["snapshot"][payload["field"]] = payload["value"]
        return {"ok": True}

    monkeypatch.setattr(inbox, "_request", request)
    return calls


@pytest.mark.parametrize("fault", ["id", "type", "tags"])
def test_ack_rejects_malformed_or_mismatched_readback(monkeypatch, capsys, fault):
    data = row(1)
    returned = deepcopy(data)
    returned["snapshot"].update({"status": "resolved", "tags": [*data["snapshot"]["tags"], "resolution:acknowledged"]})
    if fault == "id":
        returned["entity_id"] = eid(2)
    elif fault == "type":
        returned["snapshot"]["entity_type"] = "task"
    else:
        returned["snapshot"]["tags"] = "notify resolution:acknowledged"
    calls = ack_world(monkeypatch, data, readback=returned)
    assert inbox.main(["ack", eid(1)]) == 1
    assert "status=resolved" not in capsys.readouterr().out
    assert calls[-1][0] == "GET"


@pytest.mark.parametrize("fault", ["id", "type", "tags"])
def test_ack_rejects_malformed_or_mismatched_initial_get_before_post(monkeypatch, capsys, fault):
    data = row(1)
    if fault == "id":
        data["entity_id"] = eid(2)
    elif fault == "type":
        data["snapshot"]["entity_type"] = "task"
    else:
        data["snapshot"]["tags"] = "notify level:warn"
    calls = ack_world(monkeypatch, data)
    assert inbox.main(["ack", eid(1)]) == 1
    assert [call[0] for call in calls] == ["GET"]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("field,value", [
    ("entity_id", "ent_000000000000000000000001\n\x1b\x00"),
    ("title", "safe\n\x1b[31m\x00other"),
])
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


def test_ack_corrects_and_reads_back(monkeypatch, capsys):
    data = row(1)
    calls = ack_world(monkeypatch, data)
    inbox.ack(eid(1), "reviewed")
    fields = [payload["field"] for method, _, payload in calls if method == "POST"]
    assert fields[-1] == "status" and "body" in fields and "tags" in fields
    assert "reviewed" in data["snapshot"]["body"]
    assert "status=resolved" in capsys.readouterr().out


@pytest.mark.parametrize("body", [12, ["message"], None])
def test_ack_rejects_non_string_body_before_post(monkeypatch, capsys, body):
    data = row(1)
    data["snapshot"]["body"] = body
    calls = ack_world(monkeypatch, data)
    assert inbox.main(["ack", eid(1), "--note", "reviewed"]) == 1
    assert [method for method, _, _ in calls] == ["GET"]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("missing,field,message", [
    ("status", "status", "resolved status"),
    ("notify", "tags", "notify tag"),
    ("level", "tags", "valid level tag"),
    ("acknowledgement", "tags", "acknowledgement tag"),
    ("resolved_at", "resolved_at", "resolved_at value"),
    ("note", "body", "requested note"),
])
def test_ack_requires_each_effect_on_readback(monkeypatch, capsys, missing, field, message):
    data = row(1)
    calls = ack_world(monkeypatch, data, ignored=field if missing in {"status", "resolved_at", "note"} else None)
    if missing in {"notify", "level", "acknowledgement"}:
        original_request = inbox._request
        reads = 0

        def altered_request(method, path, payload=None):
            nonlocal reads
            result = original_request(method, path, payload)
            if method == "GET":
                reads += 1
                if reads == 2:
                    result = deepcopy(result)
                    tag = {"notify": "notify", "level": "level:warn",
                           "acknowledgement": "resolution:acknowledged"}[missing]
                    result["snapshot"]["tags"].remove(tag)
            return result

        monkeypatch.setattr(inbox, "_request", altered_request)
    assert inbox.main(["ack", eid(1), "--note", "reviewed"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert f"acknowledgement readback missing {message}" in captured.err
    assert calls[-1][0] == "GET"


@pytest.mark.parametrize("interval", ["nan", "inf", "0", "-1"])
def test_watch_rejects_invalid_interval_before_start(monkeypatch, capsys, interval):
    monkeypatch.setattr(inbox, "watch", lambda *_: pytest.fail("watch started"))
    with pytest.raises(SystemExit) as exc:
        inbox.main(["watch", "--interval", interval])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--interval must be finite and positive" in captured.err


def test_ack_already_acknowledged_writes_and_verifies_new_note(monkeypatch, capsys):
    data = row(1, status="resolved")
    data["snapshot"]["tags"].append("resolution:acknowledged")
    calls = ack_world(monkeypatch, data)
    inbox.ack(eid(1), "reviewed")
    assert [p["field"] for m, _, p in calls if m == "POST"] == ["body"]
    assert "[acknowledgement] reviewed" in data["snapshot"]["body"]
    assert "status=resolved" in capsys.readouterr().out


def test_ack_ignored_note_fails_then_retry_fixes_it(monkeypatch, capsys):
    data = row(1, status="resolved")
    data["snapshot"]["tags"].append("resolution:acknowledged")
    calls = ack_world(monkeypatch, data, ignored="body")
    assert inbox.main(["ack", eid(1), "--note", "reviewed"]) == 1
    assert "status=resolved" not in capsys.readouterr().out
    assert [p["field"] for m, _, p in calls if m == "POST"] == ["body"]
    ack_world(monkeypatch, data)
    assert inbox.main(["ack", eid(1), "--note", "reviewed"]) == 0
    assert "reviewed" in data["snapshot"]["body"]


def test_ack_ignored_note_after_status_write_fails_then_retry_fixes_it(monkeypatch, capsys):
    data = row(1)
    ack_world(monkeypatch, data, ignored="body")
    assert inbox.main(["ack", eid(1), "--note", "reviewed"]) == 1
    assert data["snapshot"]["status"] == "resolved"
    assert "status=resolved" not in capsys.readouterr().out
    ack_world(monkeypatch, data)
    assert inbox.main(["ack", eid(1), "--note", "reviewed"]) == 0


@pytest.mark.parametrize("failure,reason", [
    (inbox.IncompletePage, "incomplete query"),
    (inbox.MalformedRecord, "malformed record"),
    (inbox.SeenStateError, "unreadable seen-state file"),
    (inbox.ConnectionUnavailable, "connection unavailable"),
])
def test_watch_reports_safe_specific_reason_and_retries(monkeypatch, capsys, failure, reason):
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


def test_watch_state_write_ignores_planted_temporary_name_and_symlink(monkeypatch, tmp_path):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (tmp_path / "alert-inbox-seen.tmp").symlink_to(victim)
    inbox._write_seen({eid(1)})
    assert victim.read_text() == "keep"
    assert inbox._read_seen() == {eid(1)}


def test_credentials_never_appear_in_output(monkeypatch, capsys):
    marker = "synthetic-private-value"
    monkeypatch.setattr(inbox.sink, "_credentials", lambda: ("https://fake.invalid?secret=hidden", marker))
    import httpx
    monkeypatch.setattr(httpx, "request", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError(marker)))
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err and "secret=hidden" not in captured.err


@pytest.mark.parametrize("fault", [
    "malformed_row", "malformed_level", "missing_status", "non_open_status",
    "snapshot_other_type", "row_other_type", "duplicate_id", "non_string_tag",
])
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
    else:
        bad["snapshot"]["tags"].append(17)
    query(monkeypatch, {"entities": [row(1), bad], "total": 2})
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "alert inbox error" in captured.err


@pytest.mark.parametrize("fault", [
    "dropped_status", "resolved_other", "missing_type", "missing_status", "not_notify",
])
def test_ack_failure_paths_never_print_success(monkeypatch, capsys, fault):
    data = row(1, status="resolved" if fault == "resolved_other" else "open",
               notify=fault != "not_notify")
    if fault == "missing_type":
        data.pop("entity_type")
        data["snapshot"].pop("entity_type")
    if fault == "missing_status":
        data["snapshot"].pop("status")
    calls = ack_world(monkeypatch, data, ignored="status" if fault == "dropped_status" else None)
    assert inbox.main(["ack", eid(1)]) == 1
    assert "status=resolved" not in capsys.readouterr().out
    if fault != "dropped_status":
        assert not [call for call in calls if call[0] == "POST"]


def test_ack_already_acknowledged_without_note_does_not_write(monkeypatch, capsys):
    data = row(1, status="resolved")
    data["snapshot"]["tags"].append("resolution:acknowledged")
    calls = ack_world(monkeypatch, data)
    assert inbox.main(["ack", eid(1)]) == 0
    assert not [call for call in calls if call[0] == "POST"]
    assert "status=resolved" in capsys.readouterr().out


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
