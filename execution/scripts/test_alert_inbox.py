"""Offline effect tests for the reports-session alert inbox."""

from datetime import datetime, timedelta, timezone

import pytest

from execution.scripts import alert_inbox as inbox


def row(entity_id, level="warn", status="open", *, minutes=0, notify=True):
    tags = (["notify"] if notify else []) + [f"level:{level}", "daemon:apis"]
    return {"entity_id": entity_id, "entity_type": "escalation",
            "created_at": (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(),
            "snapshot": {"entity_type": "escalation", "title": f"alert {entity_id}",
                         "body": "message", "status": status, "tags": tags}}


def fake_query(monkeypatch, rows):
    def request(method, path, payload=None):
        assert method == "POST" and path == "/entities/query"
        assert payload["limit"] == inbox.PAGE_SIZE
        assert payload["snapshot_filters"] == {"status": {"op": "eq", "value": "open"}}
        offset = payload["offset"]
        eligible = [r for r in rows if r["snapshot"]["status"] == "open"]
        return {"entities": eligible[offset:offset + inbox.PAGE_SIZE], "total": len(eligible)}
    monkeypatch.setattr(inbox, "_request", request)


def test_list_orders_newest_first_and_counts_only_open_notify(monkeypatch, capsys):
    fake_query(monkeypatch, [row("ent_old", minutes=30), row("ent_new", "blocker"),
                            row("ent_closed", status="resolved"), row("ent_other", notify=False),
                            row("ent_info", "info")])
    inbox.list_alerts("warn")
    lines = capsys.readouterr().out.splitlines()
    assert "ent_new" in lines[0] and lines[0].startswith("BLOCKER")
    assert "ent_old" in lines[1] and lines[1].startswith("WARN")
    assert lines[2] == "counts info=0 warn=1 operator_decision=0 blocker=1 critical=0"


def test_watch_prints_once_across_polls_and_recovers_after_store_error(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    calls = iter([RuntimeError("store unavailable"), [row("ent_a")], [row("ent_a"), row("ent_b")]])
    def query(_minimum):
        value = next(calls)
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(inbox, "_open_alerts", query)
    sleep_calls = []
    def sleep(_interval):
        sleep_calls.append(1)
        if len(sleep_calls) == 3:
            raise KeyboardInterrupt
    monkeypatch.setattr(inbox.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        inbox.watch("warn", 1)
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("alert inbox watch started (minimum level warn)")
    assert out.count("ent_a") == 2  # once in title, once as id
    assert out.count("ent_b") == 2
    assert "alert inbox error (RuntimeError); retrying" in out
    assert inbox._state_path().stat().st_mode & 0o777 == 0o600


def test_ack_corrects_and_reads_back_and_refuses_other_escalation(monkeypatch, capsys):
    data = row("ent_a")
    calls = []
    def request(method, path, payload=None):
        calls.append((method, path, payload))
        if method == "GET":
            return data
        assert path == "/correct"
        data["snapshot"][payload["field"]] = payload["value"]
        return {"ok": True}
    monkeypatch.setattr(inbox, "_request", request)
    inbox.ack("ent_a", "reviewed")
    assert data["snapshot"]["status"] == "resolved"
    assert "resolution:acknowledged" in data["snapshot"]["tags"]
    assert "reviewed" in data["snapshot"]["body"]
    assert "status=resolved" in capsys.readouterr().out
    other = row("ent_other", notify=False)
    monkeypatch.setattr(inbox, "_request", lambda *a, **k: other)
    with pytest.raises(RuntimeError, match="not a notify"):
        inbox.ack("ent_other")


def _paged(monkeypatch, pages):
    """Answer each query with the next page; `pages` is a list of (entities, total)."""
    answers = iter(pages)

    def request(method, path, payload=None):
        entities, total = next(answers)
        return {"entities": entities, "total": total}
    monkeypatch.setattr(inbox, "_request", request)


@pytest.mark.parametrize("fault", ["duplicate_across_pages", "total_changes", "malformed_row",
                                   "malformed_level", "offset_limit", "missing_status",
                                   "non_open_status", "snapshot_other_type", "row_other_type"])
def test_list_fails_closed_without_printing_any_alert(monkeypatch, capsys, fault):
    if fault == "duplicate_across_pages":
        _paged(monkeypatch, [([row("ent_a")], 2), ([row("ent_a")], 2)])
        monkeypatch.setattr(inbox, "PAGE_SIZE", 1)
    elif fault == "total_changes":
        _paged(monkeypatch, [([row("ent_a")], 2), ([row("ent_b")], 3)])
        monkeypatch.setattr(inbox, "PAGE_SIZE", 1)
    elif fault == "malformed_row":
        _paged(monkeypatch, [([row("ent_a"), "not a row"], 2)])
    elif fault == "malformed_level":
        bad = row("ent_b")
        bad["snapshot"]["tags"] = ["notify", "level:unknown"]
        _paged(monkeypatch, [([row("ent_a"), bad], 2)])
    elif fault in ("missing_status", "non_open_status", "snapshot_other_type", "row_other_type"):
        bad = row("ent_b")
        if fault == "missing_status":
            del bad["snapshot"]["status"]
        elif fault == "non_open_status":
            bad["snapshot"]["status"] = "resolved"
        elif fault == "snapshot_other_type":
            bad["snapshot"]["entity_type"] = "task"
        else:
            bad["entity_type"] = "task"
            del bad["snapshot"]["entity_type"]
        _paged(monkeypatch, [([row("ent_a"), bad], 2)])
    else:
        _paged(monkeypatch, [([row("ent_a")], 5)])
        monkeypatch.setattr(inbox, "MAX_OFFSET", 0)
        monkeypatch.setattr(inbox, "PAGE_SIZE", 1)
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert "ent_a" not in captured.out and "counts" not in captured.out
    assert "alert inbox error" in captured.err


def _ack_world(monkeypatch, data, *, fail_on=None, drop=None):
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path, payload))
        if method == "GET":
            return data
        if fail_on and payload["field"] == fail_on:
            raise RuntimeError("correction failed")
        if drop and payload["field"] == drop:
            return {"ok": True}  # accepted but never lands: the read-back must catch it
        data["snapshot"][payload["field"]] = payload["value"]
        return {"ok": True}
    monkeypatch.setattr(inbox, "_request", request)
    return calls


def test_ack_sends_tags_before_status_and_status_last(monkeypatch):
    data = row("ent_a")
    calls = _ack_world(monkeypatch, data)
    inbox.ack("ent_a", "reviewed")
    fields = [payload["field"] for method, _path, payload in calls if method == "POST"]
    assert fields.index("tags") < fields.index("status") and fields[-1] == "status"


def test_ack_fails_when_a_correction_fails_and_prints_no_success(monkeypatch, capsys):
    data = row("ent_a")
    _ack_world(monkeypatch, data, fail_on="status")
    with pytest.raises(RuntimeError, match="correction failed"):
        inbox.ack("ent_a")
    assert "status=resolved" not in capsys.readouterr().out


def test_ack_fails_when_the_read_back_does_not_match(monkeypatch, capsys):
    data = row("ent_a")
    _ack_world(monkeypatch, data, drop="status")
    with pytest.raises(RuntimeError, match="readback did not match"):
        inbox.ack("ent_a")
    assert "status=resolved" not in capsys.readouterr().out


def test_ack_refuses_an_escalation_resolved_for_another_reason(monkeypatch):
    data = row("ent_a", status="resolved")
    calls = _ack_world(monkeypatch, data)
    with pytest.raises(RuntimeError, match="not open"):
        inbox.ack("ent_a")
    assert not [c for c in calls if c[0] == "POST"]


def test_ack_of_an_already_acknowledged_escalation_succeeds_without_writing(monkeypatch, capsys):
    data = row("ent_a", status="resolved")
    data["snapshot"]["tags"].append("resolution:acknowledged")
    calls = _ack_world(monkeypatch, data)
    inbox.ack("ent_a")
    assert not [c for c in calls if c[0] == "POST"]
    assert "status=resolved" in capsys.readouterr().out


@pytest.mark.parametrize("missing", ["entity_type", "status"])
def test_ack_refuses_a_record_that_does_not_name_its_type_or_status(monkeypatch, missing):
    data = row("ent_a")
    data.pop("entity_type")
    data["snapshot"].pop("entity_type")
    if missing == "status":
        data["snapshot"]["entity_type"] = "escalation"
        data["snapshot"].pop("status")
    calls = _ack_world(monkeypatch, data)
    with pytest.raises(RuntimeError, match="missing its type or status"):
        inbox.ack("ent_a")
    assert not [c for c in calls if c[0] == "POST"]


def test_watch_state_write_ignores_a_planted_temporary_name_and_a_symlink(monkeypatch, tmp_path):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (tmp_path / "alert-inbox-seen.tmp").symlink_to(victim)  # the old fixed temporary name
    inbox._write_seen({"ent_a"})
    assert victim.read_text() == "keep"
    assert inbox._read_seen() == {"ent_a"}
    assert inbox._state_path().stat().st_mode & 0o777 == 0o600
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".alert-inbox-seen-")]


def test_credentials_never_appear_in_output(monkeypatch, capsys):
    leak_marker = "synthetic-private-value"
    monkeypatch.setattr(inbox.sink, "_credentials", lambda: ("https://fake.invalid", leak_marker))
    def broken(*_args, **_kwargs):
        raise RuntimeError(f"request failed with {leak_marker}")
    import httpx
    monkeypatch.setattr(httpx, "request", broken)
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert leak_marker not in captured.out + captured.err


def test_watch_says_it_started_even_when_the_inbox_is_empty(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    monkeypatch.setattr(inbox, "_open_alerts", lambda _minimum: [])
    def sleep(_interval):
        raise KeyboardInterrupt
    monkeypatch.setattr(inbox.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        inbox.watch("blocker", 1)
    assert capsys.readouterr().out.splitlines() == [
        "alert inbox watch started (minimum level blocker); new alerts print here"]
