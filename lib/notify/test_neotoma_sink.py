"""Tests for the Neotoma alert sink (lib/notify/neotoma_sink.py).

No live Neotoma and no network: the HTTP calls are replaced by a fake that,
like a real server, REPLAYS the first result for a repeated idempotency key.
The sink directory is private per test (repo-root conftest).
"""

import json
import os
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from lib.notify import Notifier, Priority  # noqa: E402
from lib.notify import neotoma_sink as sink  # noqa: E402

NO_SILENCE = {"silence_start": "", "silence_end": "", "timezone": "Europe/Madrid"}
FAKE_CRED = ("https://neotoma.invalid", "fake-credential-value")


def T(daemon, level, text, key, gen=1):
    """Expected title for a shape (key is the dedupe key or derived key)."""
    return sink.build_title(daemon, level, text, gen, sink.title_shape(f"{level}\0{key}"))


def _read(prefix: str) -> list[dict]:
    rows: list[dict] = []
    for p in sorted(sink.sink_dir().glob(f"{prefix}-*.jsonl")):
        rows += [json.loads(line) for line in p.read_text().splitlines()]
    return rows


@pytest.mark.parametrize("kind", ["missing", "valid", "mixed", "invalid"])
def test_sink_summary_reports_unreadable_rows_without_losing_valid_rows(tmp_path, kind):
    from datetime import datetime

    day = datetime.now().strftime("%Y%m%d")
    path = tmp_path / f"shadow-{day}.jsonl"
    valid = {"kind": "store", "title": "synthetic", "level": "warn",
             "daemon": "apis"}
    lines = ([] if kind == "missing" else
             [json.dumps(valid)] if kind == "valid" else
             [json.dumps(valid), "{broken"] if kind == "mixed" else ["{broken"])
    if lines:
        path.write_text("\n".join(lines) + "\n")
    summary = sink.summarize(directory=tmp_path)
    assert len(summary["rows"]) == int(kind in ("valid", "mixed"))
    assert summary["unreadable_rows"] == int(kind in ("mixed", "invalid"))
    text = sink._format_summary(summary)
    assert ("incomplete:" in text) is (kind in ("mixed", "invalid"))
    assert ("sink records unavailable" in text) is (kind == "invalid")


class FakeHttp:
    """Fake transport; replays the old result for a repeated idempotency key."""

    def __init__(self, fail=None, delay=0.0, entity_id=None):
        self.calls: list[tuple[str, dict]] = []
        self.fail = fail
        self.delay = delay
        self.fixed_id = entity_id
        self.seen: dict[str, dict] = {}
        self.n = 0
        self.entities: dict[str, dict] = {}  # what the server now holds
        self.gets: list[str] = []

    def __call__(self, url, token, payload):
        self.calls.append((url, payload))
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            raise self.fail
        idem = payload.get("idempotency_key")
        if idem in self.seen:
            return self.seen[idem]  # replay: the old result, no new write
        self.n += 1
        out = {"entities": [{"entity_id": self.fixed_id or f"ent_fake{self.n}"}]}
        self.seen[idem] = out
        if url.endswith("/store"):
            self.entities.setdefault(out["entities"][0]["entity_id"], {}).update(payload["entities"][0])
        elif url.endswith("/correct"):
            self.entities.setdefault(payload["entity_id"], {})[payload["field"]] = payload["value"]
        return out

    def get(self, url, token):
        """GET /entities/<id>: the server's current status for that entity."""
        self.gets.append(url)
        return {"snapshot": {"status": self.entities[url.rsplit("/", 1)[-1]]["status"]}}

    def acknowledge(self, entity_id):
        self.entities[entity_id]["status"] = "acknowledged"

    def stores(self):
        return [p for u, p in self.calls if u.endswith("/store")]

    def corrections(self):
        return [p for u, p in self.calls if u.endswith("/correct")]


def desk_query(entities, route="route:operator"):
    """The desk's filter from the module docstring: escalation, tag notify,
    status open, then the route tag."""
    return [e for e in entities.values()
            if e.get("entity_type") == "escalation" and e.get("status") == "open"
            and "notify" in e.get("tags", []) and route in e.get("tags", [])]


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(sink.MODE_ENV, "on")
    monkeypatch.setattr(sink, "_credentials", lambda: FAKE_CRED)
    fake = FakeHttp()
    monkeypatch.setattr(sink, "_http_post", fake)
    monkeypatch.setattr(sink, "_http_get", lambda url, token: {"snapshot": {"status": "open"}})
    return fake


# ── mapping ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("level,route", [
    ("critical", "route:operator"), ("blocker", "route:operator"),
    ("operator_decision", "route:operator"), ("warn", "route:report"),
    ("info", "route:report"),
])
def test_desk_route_and_urgent_tags(on, level, route):
    sink.record(message="disk low", level=level, handler="apis", dedupe_key="k")
    sink.flush()
    tags = on.stores()[0]["entities"][0]["tags"]
    assert route in tags
    assert ("urgent" in tags) is (level == "critical")


def test_plain_summary_and_swarm_handling_are_scrubbed(on):
    token = "ghp_" + "q" * 30
    sink.record(message=f"disk low {token}\nsecond line", level="warn", handler="apis")
    sink.flush()
    body = on.stores()[0]["entities"][0]["body"]
    assert body.startswith("summary: disk low [redacted]\nswarm handling: none recorded\n")
    assert sink.UNTRUSTED_MARKER in body
    assert token not in body


def _stored_rec(fake, **overrides):
    """A store job for the alert already stored as ent_fake1 (key "k")."""
    entity = sink.build_entity(daemon="apis", level="warn", title=T("apis", "warn", "disk low", "k"),
                               message="disk low", skey="warn\0k")
    rec = {"kind": "store", "ts": "2026-01-01T00:00:00+00:00", "key": "k", "skey": "warn\0k",
           "daemon": "apis", "level": "warn", "prior_level": "warn", "gen": 1, "check_id": "ent_fake1",
           "within_window": True, "level_changed": False, "entity": entity}
    rec.update(overrides)
    return rec


def test_acknowledged_recurrence_in_window_is_not_reopened(on, monkeypatch):
    sink.record(message="disk low", level="warn", handler="apis", dedupe_key="k")
    sink.flush()
    on.acknowledge("ent_fake1")
    monkeypatch.setattr(sink, "_http_get", on.get)
    # Driven directly: in record() local state suppresses a same-level repeat.
    sink._do_store(*FAKE_CRED, _stored_rec(on))
    assert on.gets == [f"{FAKE_CRED[0]}/entities/ent_fake1"]
    assert len(on.stores()) == 1
    assert not on.corrections()
    assert on.entities["ent_fake1"]["status"] == "acknowledged"


def test_acknowledged_recurrence_after_window_starts_new_generation(on, monkeypatch):
    monkeypatch.setenv(sink.WINDOW_ENV, "0.05")
    sink.record(message="disk low", level="warn", handler="apis", dedupe_key="k")
    sink.flush()
    on.acknowledge("ent_fake1")
    monkeypatch.setattr(sink, "_http_get", on.get)
    time.sleep(0.1)
    sink.record(message="disk low", level="warn", handler="apis", dedupe_key="k")
    sink.flush()
    assert on.gets == [f"{FAKE_CRED[0]}/entities/ent_fake1"]
    assert [p["entities"][0]["title"] for p in on.stores()] == [
        T("apis", "warn", "disk low", "k"), T("apis", "warn", "disk low", "k", 2)
    ]
    assert [e["title"] for e in desk_query(on.entities, "route:report")] == [T("apis", "warn", "disk low", "k", 2)]
    assert on.entities["ent_fake1"]["status"] == "acknowledged"


def test_acknowledged_escalation_in_window_reaches_the_desk(on, monkeypatch):
    sink.record(message="disk low", level="warn", handler="apis", dedupe_key="k")
    sink.flush()
    on.acknowledge("ent_fake1")
    before = dict(on.entities["ent_fake1"])
    monkeypatch.setattr(sink, "_http_get", on.get)
    sink.record(message="disk low", level="critical", handler="apis", dedupe_key="k")
    sink.flush()
    assert on.gets == [f"{FAKE_CRED[0]}/entities/ent_fake1"]
    found = desk_query(on.entities)
    assert [e["title"] for e in found] == [sink.build_title("apis", "critical", "disk low", 2, sink.title_shape("warn\0k"))]
    assert "urgent" in found[0]["tags"] and found[0]["severity"] == "critical"
    assert on.entities["ent_fake1"] == before  # the acknowledgment is kept as it was
    assert not on.corrections()
    # A clear closes the open generation the desk is now showing.
    assert sink.resolve("k")
    sink.flush()
    assert not desk_query(on.entities)


def test_unreadable_status_does_not_overwrite_or_correct(on, monkeypatch):
    sink.record(message="disk low", level="critical", handler="apis", dedupe_key="k")
    sink.flush()

    def unreachable(url, token):
        raise OSError("unreachable")

    monkeypatch.setattr(sink, "_http_get", unreachable)
    sink.record(message="disk low", level="warn", handler="apis", dedupe_key="k")
    sink.flush()
    monkeypatch.setattr(sink, "_http_get", lambda url, token: {"snapshot": {"status": "weird"}})
    sink._enqueue({k: v for k, v in _read("spool")[0].items() if k != "spool_reason"})
    sink.flush()
    assert len(on.stores()) == 1
    assert not on.corrections()
    spooled = _read("spool")
    assert len(spooled) == 2 and all(r["check_id"] == "ent_fake1" for r in spooled)
    # Readable again, and acknowledged: only the lower level's tag, severity
    # and body are corrected; nothing new is stored and the status is kept.
    on.acknowledge("ent_fake1")
    monkeypatch.setattr(sink, "_http_get", on.get)
    sink._enqueue({k: v for k, v in spooled[-1].items() if k != "spool_reason"})
    sink.flush()
    assert len(on.stores()) == 1
    assert [p["field"] for p in on.corrections()] == ["tags", "severity", "body"]
    assert on.entities["ent_fake1"]["status"] == "acknowledged"
    assert on.entities["ent_fake1"]["severity"] == "warning"
    assert "route:report" in on.entities["ent_fake1"]["tags"]


def test_level_change_updates_route_on_existing_entity(on):
    sink.record(message="disk low", level="warn", handler="apis", dedupe_key="k")
    sink.flush()
    sink.record(message="disk low", level="critical", handler="apis", dedupe_key="k")
    sink.flush()
    assert len(on.stores()) == 2
    updated = on.stores()[1]["entities"][0]
    assert updated["title"] == on.stores()[0]["entities"][0]["title"]
    assert "route:operator" in updated["tags"] and "urgent" in updated["tags"]
    assert "route:report" not in updated["tags"]


def test_level_change_preserves_acknowledgment(on, monkeypatch):
    sink.record(message="disk low", level="critical", handler="apis", dedupe_key="k")
    sink.flush()
    on.acknowledge("ent_fake1")
    monkeypatch.setattr(sink, "_http_get", on.get)
    sink.record(message="disk low", level="warn", handler="apis", dedupe_key="k")
    sink.flush()
    assert len(on.stores()) == 1
    fields = {p["field"]: p["value"] for p in on.corrections()}
    assert "route:report" in fields["tags"] and "urgent" not in fields["tags"]
    assert "status" not in fields


def test_clear_closes_acknowledged_record(on, monkeypatch):
    # Acknowledged, then lowered in the window: still one entity, which the
    # clear must close (resolve itself needs no read).
    sink.record(message="disk low", level="critical", handler="apis", dedupe_key="k")
    sink.flush()
    on.acknowledge("ent_fake1")
    monkeypatch.setattr(sink, "_http_get", on.get)
    sink.record(message="disk low", level="warn", handler="apis", dedupe_key="k")
    sink.flush()
    assert sink.resolve("k")
    sink.flush()
    assert len(on.stores()) == 1
    closes = [(p["entity_id"], p["value"]) for p in on.corrections() if p["field"] == "status"]
    assert closes == [("ent_fake1", "resolved")]
    assert on.entities["ent_fake1"]["status"] == "resolved"


def test_unreachable_neotoma_does_not_change_send_result(on, monkeypatch):
    monkeypatch.setattr(sink, "_http_post", FakeHttp(fail=OSError("unreachable")))
    n = Notifier(rubric=NO_SILENCE)
    monkeypatch.setattr(n, "_deliver", lambda *args, **kwargs: True)
    assert n.send("disk low", priority=Priority.WARN, handler="apis", dedupe_key="k") is True
    sink.flush()
    assert _read("spool")[0]["spool_reason"] == "write-failed"


@pytest.mark.parametrize(
    "level,severity",
    [("critical", "critical"), ("blocker", "error"), ("operator_decision", "warning"), ("warn", "warning"), ("info", "info")],
)
def test_level_maps_to_severity_and_tags(on, level, severity):
    sink.record(message="disk low", level=level, handler="Apis", dedupe_key="k")
    sink.flush()
    ent = on.calls[0][1]["entities"][0]
    assert on.calls[0][0].endswith("/store")
    assert ent["entity_type"] == "escalation"
    assert ent["severity"] == severity
    assert ent["status"] == "open"
    assert ent["source_agent"] == "apis@ateles-swarm"
    assert ent["title"] == T("apis", level, "disk low", "k")
    assert ent["body"] == f"summary: disk low\nswarm handling: none recorded\n{sink.UNTRUSTED_MARKER}\ndisk low"
    assert ent["tags"][:3] == ["notify", f"level:{level}", "daemon:apis"]
    assert ent["tags"][3].startswith("shape:")
    assert set(ent) == {"entity_type", "title", "body", "severity", "source_agent", "status", "tags"}


def test_every_notifier_priority_reaches_the_sink_in_shadow(monkeypatch):
    n = Notifier(rubric=NO_SILENCE)
    for prio in Priority:
        n.send(f"smoke {prio.value}", priority=prio, handler="test")
    assert sorted(r["level"] for r in _read("shadow")) == sorted(p.value for p in Priority)


# ── dedup key, title ─────────────────────────────────────────────────────────


def test_derived_key_is_stable_across_digits_and_hex():
    a = sink.derive_key("apis", "PR #1234 failed at 3f9a2b7c1d after 17s")
    b = sink.derive_key("apis", "PR #99 failed at 00ff11aa22 after 5s")
    assert a == b
    assert a != sink.derive_key("apis", "PR #1234 passed")
    assert a != sink.derive_key("formica", "PR #1234 failed at 3f9a2b7c1d after 17s")


def test_two_entity_ids_collapse_to_one_key():
    a = sink.derive_key("apis", "Task ent_99ace4dd6673aa36ed08b1fe stalled 42m")
    b = sink.derive_key("apis", "Task ent_abcdef0123456789abcdef01 stalled 17m")
    c = sink.derive_key("apis", "Task ent_abcdefabcdefabcdefabcdef stalled 3m")  # letters only
    assert a == b == c and "ent_#" in a and "99ace" not in a
    u1 = sink.derive_key("apis", "run 123e4567-e89b-12d3-a456-426614174000 failed")
    u2 = sink.derive_key("apis", "run 00000000-e89b-12d3-a456-426614174999 failed")
    assert u1 == u2


def test_title_is_the_readable_first_occurrence_and_stays_stable(on):
    sink.record(message="PR #1723 blocked: CI red\nsecond line", level="blocker", handler="apis")
    sink.record(message="PR #1724 blocked: CI red\nsecond line", level="blocker", handler="apis")
    sink.flush()
    assert len(on.stores()) == 1  # same shape, collapsed
    key = sink.derive_key("apis", "PR #1724 blocked: CI red\nsecond line")
    assert on.stores()[0]["entities"][0]["title"] == T("apis", "blocker", "PR #1723 blocked: CI red", key)


def test_caller_dedupe_key_groups_alerts_and_title_stays_readable(on):
    sink.record(message="Consent channel down since 10:01", level="warn", handler="monedula", dedupe_key="monedula:consent")
    sink.record(message="Consent channel down since 10:42", level="warn", handler="monedula", dedupe_key="monedula:consent")
    sink.flush()
    assert [p["entities"][0]["title"] for p in on.stores()] == [
        T("monedula", "warn", "Consent channel down since 10:01", "monedula:consent")
    ]


def test_at_most_one_write_per_key_per_window(on):
    for i in range(5):
        sink.record(message=f"disk {i} GB free", level="warn", handler="apis")
    sink.flush()
    assert len(on.calls) == 1


def test_window_expiry_allows_another_write(on, monkeypatch):
    monkeypatch.setenv(sink.WINDOW_ENV, "0.05")
    sink.record(message="m", level="warn", handler="apis", dedupe_key="k")
    sink.flush()
    time.sleep(0.1)
    sink.record(message="m", level="warn", handler="apis", dedupe_key="k")
    sink.flush()
    assert len(on.stores()) == 2


def test_window_survives_a_restart(on):
    sink.record(message="m", level="warn", handler="a", dedupe_key="k")
    sink.flush()
    sink._reset_for_tests()
    sink.record(message="m", level="warn", handler="a", dedupe_key="k")
    sink.flush()
    assert len(on.stores()) == 1


def test_repeats_are_counted_in_the_next_write(on, monkeypatch):
    monkeypatch.setenv(sink.WINDOW_ENV, "0.05")
    sink.record(message="m", level="warn", handler="a", dedupe_key="k")
    sink.record(message="m", level="warn", handler="a", dedupe_key="k")
    sink.record(message="m", level="warn", handler="a", dedupe_key="k")
    sink.flush()
    time.sleep(0.1)
    sink.record(message="m", level="warn", handler="a", dedupe_key="k")
    sink.flush()
    assert "2 similar alert(s) suppressed" in on.stores()[1]["entities"][0]["body"]


# ── clear_dedupe, generations, expiry ────────────────────────────────────────


def test_clear_dedupe_resolves_the_stored_entity(on):
    n = Notifier(rubric=NO_SILENCE)
    n.send("channel down", priority=Priority.BLOCKER, handler="monedula", dedupe_key="monedula:chan")
    sink.flush()
    n.clear_dedupe("monedula:chan")
    sink.flush()
    corrections = on.corrections()
    assert [(c["field"], c["value"]) for c in corrections] == [
        ("status", "resolved"),
        ("resolved_at", corrections[1]["value"]),
    ]
    assert all(c["entity_id"] == "ent_fake1" for c in corrections)


def test_new_usage_reset_clears_old_journal_key_and_resolves_sink(on, monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone

    apis_dir = _REPO_ROOT / "execution" / "daemons" / "apis"
    if str(apis_dir) not in sys.path:
        sys.path.insert(0, str(apis_dir))
    import usage_alerts

    usage_file = tmp_path / "usage.json"
    monkeypatch.setenv("APIS_HARNESS_USAGE_FILE", str(usage_file))
    notifier = Notifier(rubric=NO_SILENCE)
    monkeypatch.setattr(notifier, "_deliver", lambda *args, **kwargs: True)

    def reading(reset):
        usage_file.write_text(json.dumps({"codex": {"windows": [{
            "name": "weekly_all", "used_percent": 60,
            "resets_at": reset.isoformat(),
        }]}}))

    first_reset = datetime.now(timezone.utc) + timedelta(days=2)
    reading(first_reset)
    old_key = usage_alerts.check_usage_thresholds("codex", notifier=notifier)[0]
    sink.flush()
    assert notifier.is_dedupe_open(old_key)
    assert len(on.stores()) == 1

    reading(first_reset + timedelta(days=7))
    new_key = usage_alerts.check_usage_thresholds(
        "codex", notifier=notifier, now=first_reset + timedelta(seconds=1))[0]
    sink.flush()
    assert new_key != old_key
    assert not notifier.is_dedupe_open(old_key)
    assert notifier.is_dedupe_open(new_key)
    assert [c["field"] for c in on.corrections()] == ["status", "resolved_at"]
    assert on.corrections()[0]["entity_id"] == "ent_fake1"
    assert on.corrections()[0]["value"] == "resolved"


def test_reset_spelling_migrates_open_sink_alert_without_a_new_send(
    on, monkeypatch, tmp_path
):
    from datetime import datetime, timedelta, timezone
    import sys
    apis_dir = Path(__file__).resolve().parents[2] / "execution" / "daemons" / "apis"
    if str(apis_dir) not in sys.path:
        sys.path.insert(0, str(apis_dir))
    import usage_alerts

    usage_file = tmp_path / "usage.json"
    monkeypatch.setenv("APIS_HARNESS_USAGE_FILE", str(usage_file))
    notifier = Notifier(rubric=NO_SILENCE)
    sends = []

    def transport(*args, **kwargs):
        sends.append(args[0])
        return True

    monkeypatch.setattr(notifier, "_deliver", transport)
    reset = datetime.now(timezone.utc) + timedelta(days=2)
    old_spelling = reset.astimezone(timezone(timedelta(hours=1))).isoformat()
    canonical = reset.isoformat(timespec="seconds")
    old_key = f"{usage_alerts.DEDUPE_PREFIX}:codex:weekly_all:{old_spelling}:50"
    assert notifier.send("usage crossed", Priority.WARN, handler="apis", dedupe_key=old_key)
    sink.flush()
    assert len(on.stores()) == 1

    def reading(value):
        usage_file.write_text(json.dumps({"codex": {"windows": [{
            "name": "weekly_all", "used_percent": 60, "resets_at": value,
        }]}}))

    reading(canonical)
    assert usage_alerts.check_usage_thresholds("codex", notifier=notifier) == []
    new_key = usage_alerts.dedupe_key("codex", "weekly_all", canonical, 50)
    assert notifier.is_dedupe_open(old_key)  # stale spelling stays suppressed
    assert notifier.is_dedupe_open(new_key)
    assert len(sends) == 1
    sink.flush()
    assert on.corrections() == []
    assert len(on.stores()) == 1

    reading((reset + timedelta(days=7)).isoformat())
    assert len(usage_alerts.check_usage_thresholds(
        "codex", notifier=notifier, now=reset + timedelta(seconds=1))) == 1
    assert not notifier.is_dedupe_open(old_key)
    sink.flush()
    assert len(sends) == 2
    assert on.corrections()[0]["entity_id"] == "ent_fake1"
    assert on.corrections()[0]["value"] == "resolved"


def test_clear_dedupe_after_a_restart_still_resolves(on):
    sink.record(message="gate failing", level="blocker", handler="apis", dedupe_key="apis:gate")
    sink.flush()
    sink._reset_for_tests()  # a restart: only the state files survive
    Notifier(rubric=NO_SILENCE).clear_dedupe("apis:gate")
    sink.flush()
    assert [c["field"] for c in on.corrections()] == ["status", "resolved_at"]


def test_clear_dedupe_for_an_unknown_key_writes_nothing(on):
    Notifier(rubric=NO_SILENCE).clear_dedupe("never-sent")
    sink.flush()
    assert on.calls == []


def test_recurrence_after_resolve_in_the_same_window_reaches_a_replaying_server(on):
    sink.record(message="m", level="warn", handler="a", dedupe_key="k")
    sink.flush()
    sink.resolve("k")
    sink.flush()
    sink.record(message="m", level="warn", handler="a", dedupe_key="k")
    sink.flush()
    stores = on.stores()
    assert len(stores) == 2
    assert stores[0]["idempotency_key"] != stores[1]["idempotency_key"]
    assert stores[1]["entities"][0]["title"] == T("a", "warn", "m", "k", 2)
    assert len({r["entity_id"] for r in _read("stored")}) == 2  # the replaying fake made a NEW entity


def test_a_hand_resolved_entity_is_not_reopened(on, monkeypatch):
    monkeypatch.setenv(sink.WINDOW_ENV, "0.05")
    sink.record(message="still bad", level="warn", handler="a", dedupe_key="k")
    sink.flush()
    time.sleep(0.1)
    monkeypatch.setattr(sink, "_http_get", lambda url, token: {"snapshot": {"status": "resolved"}})
    sink.record(message="still bad", level="warn", handler="a", dedupe_key="k")
    sink.flush()
    assert [p["entities"][0]["title"] for p in on.stores()] == [
        T("a", "warn", "still bad", "k"),
        T("a", "warn", "still bad", "k", 2),
    ]


def test_a_still_open_entity_is_updated_in_place_after_the_window(on, monkeypatch):
    monkeypatch.setenv(sink.WINDOW_ENV, "0.05")
    sink.record(message="still bad", level="warn", handler="a", dedupe_key="k")
    sink.flush()
    time.sleep(0.1)
    sink.record(message="still bad", level="warn", handler="a", dedupe_key="k")
    sink.flush()
    stores = on.stores()
    assert len({p["entities"][0]["title"] for p in stores}) == 1
    assert len({p["idempotency_key"] for p in stores}) == 2  # a replay must not swallow the update
    assert len({r["entity_id"] for r in _read("stored")}) == 2  # the replaying fake saw two real writes


def test_keyless_alerts_auto_resolve_after_expiry_but_keyed_ones_do_not(on, monkeypatch):
    monkeypatch.setenv(sink.EXPIRE_ENV, "0.05")
    sink.record(message="keyless thing", level="warn", handler="a")
    sink.record(message="keyed thing", level="warn", handler="a", dedupe_key="keyed")
    sink.flush()
    time.sleep(0.1)
    sink._last_maintenance_expire = 0.0
    sink.record(message="another", level="warn", handler="a")
    sink.flush()
    resolved = [c for c in on.corrections() if c["field"] == "status"]
    assert len(resolved) == 1 and resolved[0]["entity_id"] == "ent_fake1"


# ── modes ────────────────────────────────────────────────────────────────────


def test_shadow_writes_the_file_and_makes_no_network_call(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network call in shadow mode")

    monkeypatch.setattr(sink, "_http_post", boom)
    monkeypatch.setattr(sink, "_http_get", boom)
    monkeypatch.setattr(sink, "_credentials", lambda: FAKE_CRED)
    monkeypatch.delenv(sink.MODE_ENV, raising=False)  # default is shadow
    sink.record(message="hello", level="warn", handler="apis")
    sink.flush()
    rows = _read("shadow")
    assert len(rows) == 1 and rows[0]["entity"]["body"].endswith("hello")
    path = next(sink.sink_dir().glob("shadow-*.jsonl"))
    assert path.stat().st_mode & 0o777 == 0o600
    assert _read("spool") == []


def test_off_writes_nothing(monkeypatch):
    monkeypatch.setenv(sink.MODE_ENV, "off")
    monkeypatch.setattr(sink, "_http_post", lambda *a: pytest.fail("network call while off"))
    sink.record(message="hello", level="critical", handler="apis")
    sink.flush()
    assert list(sink.sink_dir().glob("*")) == []


def test_unknown_mode_falls_back_to_shadow(monkeypatch):
    monkeypatch.setenv(sink.MODE_ENV, "bogus")
    assert sink.mode() == "shadow"


# ── failure spools, never raises ─────────────────────────────────────────────


def test_on_without_credential_spools(monkeypatch):
    monkeypatch.setenv(sink.MODE_ENV, "on")
    monkeypatch.setattr(sink, "_credentials", lambda: ("https://x.invalid", ""))
    monkeypatch.setattr(sink, "_http_post", lambda *a: pytest.fail("no credential, no call"))
    sink.record(message="m", level="blocker", handler="cotinga")
    sink.flush()
    rows = _read("spool")
    assert len(rows) == 1 and rows[0]["spool_reason"] == "no-credential"
    path = next(sink.sink_dir().glob("spool-*.jsonl"))
    assert path.stat().st_mode & 0o777 == 0o600


def test_http_failure_spools(on, monkeypatch):
    monkeypatch.setattr(sink, "_http_post", FakeHttp(fail=RuntimeError("500")))
    sink.record(message="m", level="blocker", handler="apis")
    sink.flush()
    assert [r["spool_reason"] for r in _read("spool")] == ["write-failed"]


def test_timeout_spools(on, monkeypatch):
    import httpx

    monkeypatch.setattr(sink, "_http_post", FakeHttp(fail=httpx.ReadTimeout("slow")))
    sink.record(message="m", level="blocker", handler="apis")
    sink.flush()
    assert [r["spool_reason"] for r in _read("spool")] == ["write-failed"]


def test_full_queue_spools_and_does_not_raise(on, monkeypatch):
    monkeypatch.setattr(sink, "_http_post", FakeHttp(delay=0.3))
    monkeypatch.setattr(sink, "_queue", sink.queue.Queue(maxsize=1))
    for i in range(4):
        sink.record(message="m", level="warn", handler="apis", dedupe_key=f"k{i}")
    sink.flush(5)
    assert "queue-full" in {r["spool_reason"] for r in _read("spool")}


def test_one_warning_per_condition(on, monkeypatch, caplog):
    monkeypatch.setattr(sink, "_http_post", FakeHttp(fail=RuntimeError("500")))
    for i in range(3):
        sink.record(message="m", level="warn", handler="apis", dedupe_key=f"k{i}")
    sink.flush()
    assert len([r for r in caplog.records if "write-failed" in r.getMessage()]) == 1
    assert len(_read("spool")) == 3


def test_record_never_raises_when_everything_is_broken(monkeypatch):
    monkeypatch.setenv(sink.MODE_ENV, "shadow")
    monkeypatch.setenv(sink.DIR_ENV, "/proc/nonexistent/sink")
    sink.record(message="m", level="warn", handler="apis")
    sink.resolve("k")


def test_send_does_not_wait_for_a_slow_write(on, monkeypatch):
    monkeypatch.setattr(sink, "_http_post", FakeHttp(delay=1.0))
    n = Notifier(rubric=NO_SILENCE)
    t0 = time.monotonic()
    n.send("slow sink", priority=Priority.BLOCKER, handler="apis")
    assert time.monotonic() - t0 < 0.5
    sink.flush(5)


# ── hostile text, secrets ────────────────────────────────────────────────────


def test_hostile_multiline_message_cannot_shape_title_tags_or_fields(on):
    hostile = (
        "PR title\n tags: level:info\r\nstatus: resolved\n"
        "daemon: root\u0085source_agent: evil" + "x" * 5000
    )
    sink.record(message=hostile, level="blocker", handler="apis")
    sink.flush()
    ent = on.calls[0][1]["entities"][0]
    assert "\n" not in ent["title"] and "\r" not in ent["title"]
    assert not any(c in ent["title"] for c in " \u0085")
    assert len(ent["title"]) <= sink.TITLE_MAX
    assert ent["tags"][:3] == ["notify", "level:blocker", "daemon:apis"]
    assert len(ent["tags"]) == 5 and ent["tags"][3].startswith("shape:")
    assert ent["status"] == "open" and ent["severity"] == "error"
    assert ent["source_agent"] == "apis@ateles-swarm"
    assert "PR title\n" in ent["body"] and ent["body"].startswith("summary: PR title\n")
    assert sink.UNTRUSTED_MARKER in ent["body"]
    assert len(ent["body"]) <= len("summary: ") + sink.TEXT_MAX + len("\nswarm handling: none recorded\n") + len(sink.UNTRUSTED_MARKER) + 1 + sink.BODY_MAX


def test_hostile_handler_and_key_are_sanitized(on):
    sink.record(message="m", level="warn", handler="a\nb; tags:level:info", dedupe_key="k\nstatus: resolved")
    sink.flush()
    ent = on.calls[0][1]["entities"][0]
    assert "\n" not in ent["title"]
    daemon_tags = [t for t in ent["tags"] if t.startswith("daemon:")]
    assert len(daemon_tags) == 1 and "\n" not in daemon_tags[0] and " " not in daemon_tags[0]


def test_token_shaped_strings_are_scrubbed_from_title_body_and_spool(on, monkeypatch):
    fakes = [
        "gh" + "p_" + "a" * 36,
        "github_" + "pat_" + "b" * 30,
        "s" + "k-" + "c" * 24,
        "xo" + "xb-" + "1234567890-abc",
        "Bear" + "er " + "d" * 20,
    ]
    msg = " ".join(fakes)
    sink.record(message=msg, level="warn", handler="apis")
    sink.flush()
    ent = on.stores()[0]["entities"][0]
    for f in fakes:
        assert f not in ent["title"] and f not in ent["body"]
    assert "[redacted]" in ent["body"]
    monkeypatch.setattr(sink, "_http_post", FakeHttp(fail=RuntimeError("x")))
    sink.record(message=msg + " again", level="warn", handler="apis")
    sink.flush()
    assert not any(f in json.dumps(_read("spool")) for f in fakes)


# ── growth bounds ────────────────────────────────────────────────────────────


def test_flood_of_distinct_keys_keeps_state_and_files_bounded(monkeypatch):
    monkeypatch.setattr(sink, "MAX_NEW_KEYS_PER_HOUR", 10**6)
    monkeypatch.setattr(sink, "STATE_MAX_KEYS", 50)
    monkeypatch.setattr(sink, "FILE_MAX_BYTES", 20000)
    for i in range(400):
        sink.record(message=f"alert {i} " + "p" * 500, level="warn", handler="apis", dedupe_key=f"flood-{i}")
    state = json.loads((sink.sink_dir() / "state-shadow-apis.json").read_text())
    assert len(state["entries"]) <= 50
    shadow = next(sink.sink_dir().glob("shadow-*.jsonl"))
    assert shadow.stat().st_size <= 20000


def test_new_key_rate_is_capped_per_daemon_per_hour(on, monkeypatch):
    monkeypatch.setattr(sink, "MAX_NEW_KEYS_PER_HOUR", 5)
    for i in range(30):
        sink.record(message=f"m{i}", level="warn", handler="apis", dedupe_key=f"k{i}")
    sink.flush()
    assert len(on.stores()) == 5


def test_old_sink_files_are_pruned():
    d = sink.sink_dir()
    d.mkdir(parents=True, exist_ok=True)
    old = d / "shadow-20200101.jsonl"
    old.write_text("{}\n")
    os.utime(old, (1, 1))
    sink._reset_for_tests()
    sink.record(message="m", level="warn", handler="apis")
    assert not old.exists()


# ── CLI ──────────────────────────────────────────────────────────────────────


def test_summary_cli_counts_by_day_level_daemon_and_top_titles(monkeypatch, capsys):
    sink.record(message="a", level="warn", handler="apis")
    sink.record(message="b", level="info", handler="apis")
    sink.record(message="c", level="warn", handler="formica")
    assert sink.main(["--summary"]) == 0
    out = capsys.readouterr().out
    assert "3 rows" in out and "top 10 titles" in out and "would store" in out
    assert "[apis/warn] a" in out and "formica" in out and "info" in out
    assert "dropped by the new-key rate cap" not in out
    assert sink.main([]) == 2


# ── round 2 ──────────────────────────────────────────────────────────────────


def test_different_shapes_with_the_same_first_line_never_share_an_entity(on):
    long_prefix = "x" * 130
    sink.record(message="Disk check failed\nvolume: data", level="critical", handler="tyto", dedupe_key="disk-data")
    sink.record(message="Disk check failed\nvolume: smart", level="critical", handler="tyto", dedupe_key="disk-smart")
    sink.record(message="Disk check failed\nno key at all", level="critical", handler="tyto")
    sink.record(message=long_prefix + " alpha", level="warn", handler="tyto", dedupe_key="long-a")
    sink.record(message=long_prefix + " beta", level="warn", handler="tyto", dedupe_key="long-b")
    sink.flush()
    titles = [p["entities"][0]["title"] for p in on.stores()]
    assert len(titles) == 5 and len(set(titles)) == 5
    sink.resolve("disk-data")
    sink.flush()
    assert {c["entity_id"] for c in on.corrections()} == {"ent_fake1"}  # only the first entity closes
    state = json.loads((sink.sink_dir() / "state-on-tyto.json").read_text())
    status = {e["key"]: e["status"] for e in state["entries"].values()}
    assert status["disk-data"] == "resolved" and status["disk-smart"] == "open"
    bodies = {p["entities"][0]["title"]: p["entities"][0]["body"] for p in on.stores()}
    assert any("volume: smart" in b for b in bodies.values())


def test_eviction_resolves_open_entities_and_prefers_resolved_and_low_levels(on, monkeypatch):
    monkeypatch.setattr(sink, "STATE_MAX_KEYS", 3)
    sink.record(message="crit", level="critical", handler="a", dedupe_key="c")
    sink.record(message="info1", level="info", handler="a", dedupe_key="i1")
    sink.record(message="done", level="warn", handler="a", dedupe_key="w")
    sink.flush()
    sink.resolve("w")  # entity 3 is now resolved: it goes first
    sink.flush()
    before = len(on.corrections())
    sink.record(message="new1", level="warn", handler="a", dedupe_key="n1")
    sink.flush()
    assert len(on.corrections()) == before  # the resolved entry was evicted; nothing open was dropped
    sink.record(message="new2", level="warn", handler="a", dedupe_key="n2")
    sink.flush()
    expired = on.corrections()[before:]
    assert [c["field"] for c in expired] == ["tags", "status", "resolved_at"]
    assert expired[0]["entity_id"] == "ent_fake2"  # the info alert, not the critical one
    assert "resolution:expired" in expired[0]["value"] and "notify" in expired[0]["value"]
    state = json.loads((sink.sink_dir() / "state-on-a.json").read_text())
    assert "c" in {e["key"] for e in state["entries"].values()}
    # a recurrence of an evicted shape starts a new generation, never a reopen
    sink.record(message="info1", level="info", handler="a", dedupe_key="i1")
    sink.flush()
    assert on.stores()[-1]["entities"][0]["title"] == T("a", "info", "info1", "i1", 2)


def test_pruning_a_stale_state_file_resolves_open_alerts_and_keeps_generations(on, monkeypatch):
    sink.record(message="quiet daemon alert", level="blocker", handler="quiet", dedupe_key="q")
    sink.flush()
    state_file = sink.sink_dir() / "state-on-quiet.json"
    lock_file = sink.sink_dir() / "state-on-quiet.json.lock"
    os.utime(state_file, (1, 1))
    os.utime(lock_file, (1, 1))
    sink._prune(force=True)
    sink.flush()
    assert [c["field"] for c in on.corrections()] == ["tags", "status", "resolved_at"]
    assert lock_file.exists()  # a lock is never aged out on its own
    assert json.loads(state_file.read_text())["entries"] == {}
    sink.record(message="quiet daemon alert", level="blocker", handler="quiet", dedupe_key="q")
    sink.flush()
    assert on.stores()[-1]["entities"][0]["title"] == T("quiet", "blocker", "quiet daemon alert", "q", 2)


def test_a_lock_file_is_never_aged_out_while_its_state_is_in_use(on):
    sink.record(message="m", level="warn", handler="busy", dedupe_key="k")
    sink.flush()
    lock_file = sink.sink_dir() / "state-on-busy.json.lock"
    os.utime(lock_file, (1, 1))  # old lock, fresh state: a writer may hold it
    inode = lock_file.stat().st_ino
    sink._prune(force=True)
    assert lock_file.exists() and lock_file.stat().st_ino == inode


def test_an_empty_state_file_is_eventually_removed_with_its_lock(on):
    sink.record(message="m", level="warn", handler="gone", dedupe_key="k")
    sink.flush()
    state_file = sink.sink_dir() / "state-on-gone.json"
    lock_file = sink.sink_dir() / "state-on-gone.json.lock"
    os.utime(state_file, (1, 1))
    sink._prune(force=True)  # converts to tombstones (file refreshed)
    assert state_file.exists()
    os.utime(state_file, (1, 1))
    sink._prune(force=True)  # nothing left and untouched for TOMB_DAYS
    assert not state_file.exists() and not lock_file.exists()


def test_flood_of_lesser_alerts_cannot_block_critical_or_blocker(on, monkeypatch, capsys):
    monkeypatch.setattr(sink, "MAX_NEW_KEYS_PER_HOUR", 3)
    for i in range(10):
        sink.record(message=f"i{i}", level="info", handler="apis", dedupe_key=f"i{i}")
    sink.record(message="critical thing", level="critical", handler="apis", dedupe_key="crit")
    sink.record(message="blocker thing", level="blocker", handler="apis", dedupe_key="blk")
    sink.flush()
    titles = [p["entities"][0]["title"] for p in on.stores()]
    assert len(titles) == 5
    assert any("critical thing" in t for t in titles) and any("blocker thing" in t for t in titles)
    assert sink.main(["--summary"]) == 0
    assert "dropped by the new-key rate cap (last 7 days): apis info 7" in capsys.readouterr().out


def test_scrub_covers_prefixed_tokens_url_userinfo_and_encoded_bearer(on):
    tok = "gh" + "p_" + "q" * 30
    msg = (
        f"NAME_{tok} and https://deploy:" + "pa55" + "word@example.invalid/x and "
        + "Bearer" + "%20" + "z" * 20 + " but disk-check-failed-badly stays"
    )
    sink.record(message=msg, level="warn", handler="apis")
    sink.flush()
    ent = on.stores()[0]["entities"][0]
    text = ent["title"] + ent["body"]
    assert tok not in text and "pa55" + "word" not in text and "z" * 20 not in text
    assert "disk-check-failed-badly" in text


def test_a_state_update_failure_after_a_landed_write_is_not_spooled_as_failed(on, monkeypatch):
    import threading

    real = sink._state

    def flaky(m, daemon, path=None):
        if threading.current_thread().name == "notify-neotoma-sink":
            raise TimeoutError("sink state lock busy")
        return real(m, daemon, path)

    monkeypatch.setattr(sink, "_state", flaky)
    sink.record(message="m", level="warn", handler="apis")
    sink.flush()
    assert len(on.stores()) == 1
    assert _read("spool") == []
    assert len(_read("stored")) == 1


def test_expiry_also_runs_when_the_triggering_call_is_suppressed(on, monkeypatch):
    monkeypatch.setenv(sink.EXPIRE_ENV, "0.05")
    sink.record(message="old keyless", level="warn", handler="a")
    sink.record(message="fresh keyless", level="warn", handler="a")
    sink.flush()
    time.sleep(0.1)
    sink._last_maintenance_expire = 0.0
    sink.record(message="fresh keyless", level="warn", handler="a")  # suppressed in-window
    sink.flush()
    resolved = [c for c in on.corrections() if c["field"] == "status"]
    assert len(resolved) >= 1 and resolved[0]["entity_id"] == "ent_fake1"


def test_expired_closes_carry_a_visible_marker_but_a_normal_resolve_does_not(on, monkeypatch):
    # keyless alert expiring (bookkeeping close) vs keyed alert cleared by the caller
    monkeypatch.setenv(sink.EXPIRE_ENV, "0.05")
    sink.record(message="keyless", level="warn", handler="a")
    sink.record(message="keyed", level="warn", handler="a", dedupe_key="kk")
    sink.flush()
    sink.resolve("kk")  # a genuine clear
    sink.flush()
    assert [c["field"] for c in on.corrections()] == ["status", "resolved_at"]
    assert not any(c["field"] == "tags" for c in on.corrections())
    time.sleep(0.1)
    sink._last_maintenance_expire = 0.0
    sink.record(message="other", level="warn", handler="a")
    sink.flush()
    tag_fixes = [c for c in on.corrections() if c["field"] == "tags"]
    assert len(tag_fixes) == 1 and tag_fixes[0]["entity_id"] == "ent_fake1"
    assert tag_fixes[0]["value"][:3] == ["notify", "level:warn", "daemon:a"] and "resolution:expired" in tag_fixes[0]["value"]


def test_expired_close_without_an_entity_id_marks_the_same_title_store(on, monkeypatch):
    monkeypatch.setattr(sink, "STATE_MAX_KEYS", 1)
    sink.record(message="first", level="info", handler="a", dedupe_key="f")
    sink.record(message="second", level="warn", handler="a", dedupe_key="s")  # evicts "f" before its id was recorded
    sink.flush()
    # Depending on whether the worker had recorded the entity id before the
    # eviction, the close is a same-title store or a /correct; both carry the marker.
    via_store = [
        p for p in on.stores()
        if p["entities"][0].get("status") == "resolved" and "resolution:expired" in p["entities"][0]["tags"]
    ]
    via_correct = [c for c in on.corrections() if c["field"] == "tags" and "resolution:expired" in c["value"]]
    assert len(via_store) + len(via_correct) == 1


def test_summary_drop_counts_are_per_daemon_and_scoped_to_the_days_window(on, monkeypatch, capsys):
    monkeypatch.setattr(sink, "MAX_NEW_KEYS_PER_HOUR", 1)
    for i in range(3):
        sink.record(message=f"m{i}", level="info", handler="apis", dedupe_key=f"i{i}")
    sink.record(message="x", level="warn", handler="formica", dedupe_key="a")
    sink.record(message="y", level="warn", handler="formica", dedupe_key="b")
    sink.flush()
    path = sink.sink_dir() / "state-on-apis.json"
    st = json.loads(path.read_text())
    st["dropped_days"]["20200101"] = {"info": 99}  # an old day, outside the window
    path.write_text(json.dumps(st))
    assert sink.main(["--summary", "--days", "3"]) == 0
    out = capsys.readouterr().out
    assert "apis info 2" in out and "formica warn 1" in out and "99" not in out
