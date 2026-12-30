"""Offline effect tests for the reports-session alert inbox."""

from datetime import datetime, timedelta, timezone

import pytest

from execution.scripts import alert_inbox as inbox


def row(entity_id, level="warn", status="open", *, minutes=0, notify=True):
    tags = (["notify"] if notify else []) + [f"level:{level}", "daemon:apis"]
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
            "tags": tags,
        },
    }


def fake_query(monkeypatch, rows):
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path, payload))
        assert method == "POST" and path == "/entities/query"
        assert payload["snapshot_filters"] == {"status": {"op": "eq", "value": "open"}}
        eligible = [r for r in rows if r["snapshot"]["status"] == "open"]
        offset = payload.get("offset", 0)
        return {
            "entities": eligible[offset : offset + payload["limit"]],
            "total": len(eligible),
        }

    monkeypatch.setattr(inbox, "_request", request)
    return calls


def test_list_orders_newest_first_and_counts_only_open_notify(monkeypatch, capsys):
    calls = fake_query(
        monkeypatch,
        [
            row("ent_old", minutes=30),
            row("ent_new", "blocker"),
            row("ent_closed", status="resolved"),
            row("ent_other", notify=False),
            row("ent_info", "info"),
        ],
    )
    assert inbox.main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "ent_new" in lines[0] and lines[0].startswith("BLOCKER")
    assert "ent_old" in lines[1] and lines[1].startswith("WARN")
    assert lines[2] == "counts info=0 warn=1 operator_decision=0 blocker=1 critical=0"
    assert len(calls) == 1
    assert calls[0][2]["limit"] >= 500


@pytest.mark.parametrize("metadata", [{}, {"has_more": False}, {"next_cursor": None}])
def test_list_rejects_truncated_or_cursor_page_without_alert_output(
    monkeypatch, capsys, metadata
):
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path, payload))
        return {"entities": [row("ent_a")], "total": 2, **metadata}

    monkeypatch.setattr(inbox, "_request", request)
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert "ent_a" not in captured.out and "counts" not in captured.out
    assert "incomplete alert inbox" in captured.err
    assert len(calls) == 1


def test_watch_truncated_page_keeps_seen_file_untouched(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    seen = tmp_path / "alert-inbox-seen.json"
    seen.write_text('["ent_old"]')
    original = seen.read_bytes()
    monkeypatch.setattr(
        inbox,
        "_request",
        lambda *_args, **_kwargs: {"entities": [row("ent_new")], "total": 2},
    )
    with pytest.raises(RuntimeError, match="incomplete alert inbox"):
        inbox.watch_once("warn")
    assert seen.read_bytes() == original
    assert "ent_new" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "metadata",
    [{"has_more": False}, {"next_cursor": None}, {"next_page_cursor": "page-two"}],
)
def test_list_rejects_cursor_fields_even_when_total_matches(
    monkeypatch, capsys, metadata
):
    monkeypatch.setattr(
        inbox,
        "_request",
        lambda *_args, **_kwargs: {"entities": [row("ent_a")], "total": 1, **metadata},
    )
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert "ent_a" not in captured.out and "counts" not in captured.out
    assert "incomplete alert inbox" in captured.err


@pytest.mark.parametrize(
    "row_type,snapshot_type", [("task", "escalation"), ("escalation", "task")]
)
def test_list_rejects_conflicting_record_types_without_alert_output(
    monkeypatch, capsys, row_type, snapshot_type
):
    bad = row("ent_bad")
    bad["entity_type"] = row_type
    bad["snapshot"]["entity_type"] = snapshot_type
    monkeypatch.setattr(
        inbox,
        "_request",
        lambda *_args, **_kwargs: {"entities": [row("ent_good"), bad], "total": 2},
    )
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert "ent_good" not in captured.out and "ent_bad" not in captured.out
    assert "counts" not in captured.out
    assert "conflicting" in captured.err


@pytest.mark.parametrize(
    "row_type,snapshot_type", [("task", "escalation"), ("escalation", "task")]
)
def test_ack_rejects_conflicting_record_types_before_correct(
    monkeypatch, capsys, row_type, snapshot_type
):
    bad = row("ent_bad")
    bad["entity_type"] = row_type
    bad["snapshot"]["entity_type"] = snapshot_type
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path, payload))
        assert method == "GET"
        return bad

    monkeypatch.setattr(inbox, "_request", request)
    assert inbox.main(["ack", "ent_bad"]) == 1
    assert not [call for call in calls if call[0] == "POST"]
    assert "conflicting" in capsys.readouterr().err


def test_watch_prints_once_across_polls_and_recovers_after_store_error(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    calls = iter(
        [
            RuntimeError("store unavailable"),
            [row("ent_a")],
            [row("ent_a"), row("ent_b")],
        ]
    )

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
    assert out.count("ent_a") == 2
    assert out.count("ent_b") == 2
    assert "alert inbox error (RuntimeError); retrying" in out
    assert inbox._state_path().stat().st_mode & 0o777 == 0o600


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
    ],
)
def test_list_fails_closed_on_bad_row(monkeypatch, capsys, fault):
    bad = row("ent_bad")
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
    else:
        bad["entity_id"] = "ent_good"
    monkeypatch.setattr(
        inbox,
        "_request",
        lambda *_args, **_kwargs: {"entities": [row("ent_good"), bad], "total": 2},
    )
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert "ent_good" not in captured.out and "counts" not in captured.out
    assert "alert inbox error" in captured.err


def _ack_world(monkeypatch, data, *, fail_on=None, drop=None):
    calls = []

    def request(method, path, payload=None):
        calls.append((method, path, payload))
        if method == "GET":
            return data
        assert path == "/correct"
        if fail_on and payload["field"] == fail_on:
            raise RuntimeError("correction failed")
        if drop != payload["field"]:
            data["snapshot"][payload["field"]] = payload["value"]
        return {"ok": True}

    monkeypatch.setattr(inbox, "_request", request)
    return calls


def test_ack_corrects_and_reads_back(monkeypatch, capsys):
    data = row("ent_a")
    calls = _ack_world(monkeypatch, data)
    inbox.ack("ent_a", "reviewed")
    fields = [payload["field"] for method, _path, payload in calls if method == "POST"]
    assert fields[0] == "tags" and fields[-1] == "status"
    assert data["snapshot"]["status"] == "resolved"
    assert "resolution:acknowledged" in data["snapshot"]["tags"]
    assert "reviewed" in data["snapshot"]["body"]
    assert "status=resolved" in capsys.readouterr().out


@pytest.mark.parametrize(
    "fault",
    [
        "failed_write",
        "dropped_write",
        "resolved_other",
        "missing_type",
        "missing_status",
        "not_notify",
    ],
)
def test_ack_failure_paths_never_print_success(monkeypatch, capsys, fault):
    data = row(
        "ent_a",
        status="resolved" if fault == "resolved_other" else "open",
        notify=fault != "not_notify",
    )
    if fault == "missing_type":
        data.pop("entity_type")
        data["snapshot"].pop("entity_type")
    if fault == "missing_status":
        data["snapshot"].pop("status")
    calls = _ack_world(
        monkeypatch,
        data,
        fail_on="status" if fault == "failed_write" else None,
        drop="status" if fault == "dropped_write" else None,
    )
    with pytest.raises(RuntimeError):
        inbox.ack("ent_a")
    assert "status=resolved" not in capsys.readouterr().out
    if fault in {"resolved_other", "missing_type", "missing_status", "not_notify"}:
        assert not [call for call in calls if call[0] == "POST"]


def test_ack_already_acknowledged_does_not_write(monkeypatch, capsys):
    data = row("ent_a", status="resolved")
    data["snapshot"]["tags"].append("resolution:acknowledged")
    calls = _ack_world(monkeypatch, data)
    inbox.ack("ent_a")
    assert not [call for call in calls if call[0] == "POST"]
    assert "status=resolved" in capsys.readouterr().out


def test_credentials_never_appear_in_output(monkeypatch, capsys):
    leak_marker = "synthetic-private-value"
    monkeypatch.setattr(
        inbox.sink, "_credentials", lambda: ("https://fake.invalid", leak_marker)
    )

    def broken(*_args, **_kwargs):
        raise RuntimeError(f"request failed with {leak_marker}")

    import httpx

    monkeypatch.setattr(httpx, "request", broken)
    assert inbox.main(["list"]) == 1
    captured = capsys.readouterr()
    assert leak_marker not in captured.out + captured.err


def test_watch_state_write_ignores_planted_temporary_name_and_symlink(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (tmp_path / "alert-inbox-seen.tmp").symlink_to(victim)
    inbox._write_seen({"ent_a"})
    assert victim.read_text() == "keep"
    assert inbox._read_seen() == {"ent_a"}
    assert inbox._state_path().stat().st_mode & 0o777 == 0o600
    assert not [
        path
        for path in tmp_path.iterdir()
        if path.name.startswith(".alert-inbox-seen-")
    ]


def test_watch_says_it_started_even_when_inbox_empty(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(inbox.sink, "sink_dir", lambda: tmp_path)
    monkeypatch.setattr(inbox, "_open_alerts", lambda _minimum: [])

    def sleep(_interval):
        raise KeyboardInterrupt

    monkeypatch.setattr(inbox.time, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        inbox.watch("blocker", 1)
    assert capsys.readouterr().out.splitlines() == [
        "alert inbox watch started (minimum level blocker); new alerts print here"
    ]
