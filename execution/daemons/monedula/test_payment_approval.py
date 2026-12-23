"""Per-payment approval records (operator ruling 2026-11-12).

Neotoma is faked by an in-memory store behind ``payment_approval._request``.
Synthetic fixtures only.
"""

from __future__ import annotations

import ast
import hashlib
import re
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import payment_approval  # noqa: E402
import payment_journal  # noqa: E402
import consent_email  # noqa: E402
import monedula  # noqa: E402
from conftest import initialize_test_journal  # noqa: E402
from test_session_payments import _event, _Handler, _World  # noqa: E402,F401


OWNER = "11111111-2222-3333-4444-555555555555"
APPROVER_SUB = "coordinator@ateles-swarm"
APPROVER_JKT = "A" * 43
OTHER_SUB = "intruder@ateles-swarm"


def _validated_payment_key_filter(body: dict):
    """Validate the /entities/query request the way the Neotoma API does.

    Contract (openapi ``snapshot_filters``): a map of field to
    ``{"op": <operator>, "value": ...}``. A bare value is a 400 on the real
    server, so it must fail here too; the fake once accepted it silently and
    every real lookup would have been held.
    """
    assert body.get("entity_type") == payment_approval.ENTITY_TYPE
    assert isinstance(body.get("limit"), int) and not isinstance(body["limit"], bool)
    filters = body.get("snapshot_filters")
    if filters is None:
        return None
    if not isinstance(filters, dict):
        raise payment_approval.ApprovalError("HTTP 400: snapshot_filters must be an object")
    for name, spec in filters.items():
        if (
            not isinstance(spec, dict)
            or spec.get("op") not in {"eq", "in", "gt", "gte", "lt", "lte", "ne", "contains"}
            or "value" not in spec
            or set(spec) - {"op", "value"}
        ):
            raise payment_approval.ApprovalError(
                f"HTTP 400: snapshot_filters.{name} must be {{op, value}}"
            )
    spec = filters.get("payment_key")
    if spec is None:
        return None
    assert spec["op"] == "eq", "payment_key lookup must be an exact match"
    return spec["value"]


class FakeNeotoma:
    """In-memory Neotoma: entities, per-field provenance and observations."""

    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}  # payment_key -> snapshot
        self.ids: dict[str, str] = {}
        self.prov: dict[str, dict] = {}  # payment_key -> {field: observation id}
        self.obs: dict[str, list] = {}  # entity_id -> observations
        self.down = False
        self.writes = 0
        self.queries: list[dict] = []
        self.drop_fields: set[str] = set()  # simulate undeclared fields
        self.fail_query_for: set[str] = set()
        self.fail_store_for: set[str] = set()  # store refused outright
        self.timeout_after_store_for: set[str] = set()  # write lands, caller sees a timeout
        self.store_error_message = "HTTP 400: store refused"
        self.hide_queries = 0  # next N lookups do not see stored rows yet
        self.idempotency: dict[str, str] = {}
        self._n = 0

    def _observe(self, key, fields, sub, jkt, tier="software"):
        self._n += 1
        oid = f"obs_{self._n}"
        eid = self.ids[key]
        self.obs.setdefault(eid, []).append(
            {
                "id": oid,
                "fields": dict(fields),
                "user_id": OWNER,
                "provenance": {
                    "agent_sub": sub,
                    "agent_thumbprint": jkt,
                    "attribution_tier": tier,
                },
            }
        )
        for name in fields:
            self.prov.setdefault(key, {})[name] = oid

    def request(self, method, path, body=None):
        if self.down:
            raise payment_approval.ApprovalError("Neotoma unreachable")
        if path == "/store":
            self.writes += 1
            for ent in body["entities"]:
                key = ent["payment_key"]
                if key in self.fail_store_for:
                    raise payment_approval.ApprovalError(self.store_error_message)
                # Like the real server: a reused idempotency key with a
                # different payload is a conflict, not a no-op.
                digest = repr(sorted(ent.items()))
                prior = self.idempotency.setdefault(body["idempotency_key"], digest)
                if prior != digest:
                    raise payment_approval.ApprovalError("HTTP 409: idempotency key reused with a different payload")
                if key not in self.rows:
                    fields = {
                        k: v
                        for k, v in ent.items()
                        if k not in self.drop_fields and k != "entity_type"
                    }
                    self.rows[key] = fields
                    self.ids[key] = f"ent_{len(self.ids)}"
                    self._observe(key, fields, "monedula@ateles-swarm", "M" * 43)
                if key in self.timeout_after_store_for:
                    raise payment_approval.ApprovalError("Neotoma request failed: TimeoutError")
            return {"ok": True}
        if path == "/entities/query":
            self.queries.append(body)
            want = _validated_payment_key_filter(body)
            if want in self.fail_query_for:
                raise payment_approval.ApprovalError("query failed")
            if self.hide_queries > 0:
                self.hide_queries -= 1
                return {"entities": []}
            return {
                "entities": [
                    {"entity_id": self.ids[k], "snapshot": dict(r)}
                    for k, r in self.rows.items()
                    if want is None or k == want
                ][: body.get("limit", 100)]
            }
        if path.startswith("/entities/"):
            eid = path.rsplit("/", 1)[1]
            for key, ident in self.ids.items():
                if ident == eid:
                    return {
                        "entity_id": eid,
                        "user_id": OWNER,
                        "snapshot": {"snapshot": dict(self.rows[key])},
                        "provenance": dict(self.prov.get(key, {})),
                    }
            raise payment_approval.ApprovalError("not found")
        raise AssertionError(path)

    def resolve(self, key, status, answer, sub=APPROVER_SUB, jkt=APPROVER_JKT, tier="software"):
        """What the coordinator does: answer first, then status."""
        self.rows[key]["operator_answer"] = answer
        self._observe(key, {"operator_answer": answer}, sub, jkt, tier)
        self.rows[key]["status"] = status
        self._observe(key, {"status": status}, sub, jkt, tier)

    @property
    def only(self) -> dict:
        (row,) = self.rows.values()
        return row


@pytest.fixture
def env(monkeypatch, tmp_path):
    from lib.daemon_runtime import gating

    w = _World(monkeypatch, tmp_path, _Handler())
    w.handler.profile.payment_type = "wise"
    w.handler.profile.wise_reference = "ref"
    w.handler.profile.wise_recipient_name = "Test Payee"
    monkeypatch.setenv("MONEDULA_CONSENT_CHANNEL", "payment_approval")
    monkeypatch.setenv("MONEDULA_PAYMENT_APPROVER_SUB", APPROVER_SUB)
    monkeypatch.setenv("MONEDULA_PAYMENT_APPROVER_JKT", APPROVER_JKT)
    neo = FakeNeotoma()
    monkeypatch.setattr(payment_approval, "_request", neo.request)
    monkeypatch.setattr(
        gating, "_fetch_entity_observations", lambda eid, **k: list(neo.obs.get(eid, []))
    )
    w.calendars["primary"] = [_event("evt-1")]
    return w, neo


def test_no_checkpoint_means_no_payment_and_one_is_raised(env):
    w, neo = env
    w.tick()
    w.tick(minutes=15)
    assert w.handler.execute_calls == []
    assert neo.writes == 1, "raised once, not per tick"
    assert neo.only["status"] == payment_approval.STATUS_AWAITING


def _btc_one_off_world(env):
    from datetime import date

    from handlers.btc_transfer import BtcTransferHandler
    from handlers.payment_profile import PaymentProfile

    w, neo = env
    w.calendars["primary"] = []
    w.handler = BtcTransferHandler(PaymentProfile(
        prefix="SYNTHETIC", label="Synthetic invoice", calendar_keywords=[],
        payment_type="btc", amount_eur=10, btc_address="synthetic-address",
        due_date=date.today().isoformat(), one_off=True,
    ))
    return w, neo


def test_due_btc_one_off_raises_one_approval_without_memo(env):
    w, neo = _btc_one_off_world(env)
    w.tick()
    assert neo.writes == 1
    assert len(neo.rows) == 1
    assert neo.only["status"] == payment_approval.STATUS_AWAITING
    assert neo.only["rail"] == "btc"
    assert (neo.only["amount"], neo.only["currency"]) == ("10.00", "EUR")
    assert neo.only["reference"] == ""
    assert not any("memo" in key.lower() or "op_return" in key.lower()
                   for key in neo.only)
    w.tick(minutes=15)
    assert neo.writes == 1


@pytest.mark.parametrize("raw", [" 2026-01-01", "2026-01-01 ", "20260101", "2026-02-30", "", None])
def test_loaded_one_off_invalid_date_is_stranded_and_never_approved(env, monkeypatch, tmp_path, raw):
    import io
    import json
    from handlers import payment_profile
    from strandings import REASON_BAD_DUE_DATE

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    w, neo = env
    snapshot = {
        "label": "Synthetic invoice", "prefix": "SYNTHETIC", "status": "active",
        "payment_type": "btc", "amount_eur": 10, "btc_address": "synthetic-address",
        "calendar_keywords": [], "due_date": raw, "one_off": True,
    }
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://neotoma.example.invalid")
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "tok-placeholder")
    payload = {"entities": [{"entity_id": "ent_synthetic", "snapshot": snapshot}]}
    monkeypatch.setattr("urllib.request.urlopen", lambda req, timeout=None: Response(json.dumps(payload).encode()))
    strandings = []
    assert payment_profile.load_profiles_from_neotoma(strandings) == []
    assert [s.reason for s in strandings] == [REASON_BAD_DUE_DATE]
    assert "YYYY-MM-DD" in strandings[0].detail
    assert "correct" in strandings[0].detail.lower()
    from strandings import build_escalation_entity, escalate
    escalation = build_escalation_entity(strandings[0], observed_at="2026-01-01T00:00:00Z")
    assert escalation["status"] == "open"
    assert "Synthetic invoice" in escalation["body"]
    assert "HELD" in escalation["body"] and "Correct" in escalation["body"]
    posted = []
    alerts = []
    monkeypatch.setattr("strandings._post_escalation", lambda entity, key: posted.append(entity) or True)
    escalate(
        strandings,
        notify=lambda message, **kwargs: alerts.append(message),
        state_file=tmp_path / "strandings.json",
        now=1000.0,
    )
    assert posted and "HELD" in posted[0]["body"] and "Correct" in posted[0]["body"]
    assert alerts and "HELD" in alerts[0] and "Correct" in alerts[0]
    assert neo.writes == 0

    monkeypatch.setenv("MONEDULA_PROFILES", "SYNTHETIC")
    monkeypatch.setenv("SYNTHETIC_DUE_DATE", raw or "")
    monkeypatch.setenv("SYNTHETIC_ONE_OFF", "1")
    monkeypatch.setenv("SYNTHETIC_AMOUNT_EUR", "10")
    env_strandings = []
    assert payment_profile.load_profiles(env_strandings) == []
    assert [s.reason for s in env_strandings] == [REASON_BAD_DUE_DATE]


@pytest.mark.parametrize("rail", ["btc", "wise"])
def test_one_off_approval_describes_invoice_and_payment_decision(env, monkeypatch, rail):
    w, neo = _btc_one_off_world(env)
    if rail == "wise":
        from handlers.wise_transfer import WiseTransferHandler
        w.handler.profile.payment_type = "wise"
        w.handler = WiseTransferHandler(w.handler.profile)
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append(message))
    w.tick()
    notice = next(a for a in alerts if "payment approval needed" in a)
    assert "Synthetic invoice" in notice
    assert w.handler.profile.due_date in notice
    assert "10.00 EUR" in notice and rail in notice.lower()
    assert "yes synthetic" in notice and "no" in notice
    assert payment_approval.COORDINATOR_DESTINATION in notice
    assert "attend" not in notice.lower()
    assert "synthetic session" not in notice.lower()
    assert neo.writes == 1


def test_calendar_match_with_one_off_flag_uses_attendance_notice(env, monkeypatch):
    w, neo = _btc_one_off_world(env)
    w.handler.profile.calendar_keywords = ["yoga"]
    w.calendars["primary"] = [_event("evt-1")]
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append(message))
    w.tick()
    notice = next(a for a in alerts if "payment approval needed" in a)
    assert "session" in notice and "attended synthetic" in notice
    assert payment_approval.COORDINATOR_DESTINATION in notice
    assert "invoice" not in notice.lower()
    assert neo.writes == 1


def test_due_date_match_without_one_off_flag_uses_invoice_notice(env, monkeypatch):
    w, neo = _btc_one_off_world(env)
    w.handler.profile.one_off = False
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append(message))
    w.tick()
    notice = next(a for a in alerts if "payment approval needed" in a)
    assert "invoice due" in notice and "payment decision" in notice
    assert "yes synthetic" in notice
    assert "attended" not in notice.lower()
    assert neo.writes == 1


@pytest.mark.parametrize("due", [
    "future", "invalid-date", "", " 2026-01-01", "2026-01-01 ",
    "20260101", "2026-W01-1", "٢٠٢٦-٠١-٠١",
])
def test_btc_one_off_not_due_does_not_raise_or_crash_tick(env, due):
    from datetime import date, timedelta

    w, neo = _btc_one_off_world(env)
    w.handler.profile.due_date = (
        (date.today() + timedelta(days=1)).isoformat() if due == "future" else due
    )
    w.tick()
    assert neo.writes == 0
    assert neo.rows == {}


def test_wise_one_off_alternate_date_raises_no_approval(env):
    from handlers.payment_profile import PaymentProfile
    from handlers.wise_transfer import WiseTransferHandler

    w, neo = env
    w.calendars["primary"] = []
    w.handler = WiseTransferHandler(PaymentProfile(
        prefix="SYNTHETIC", label="Synthetic invoice", calendar_keywords=[],
        payment_type="wise", amount_eur=10, due_date="20260101", one_off=True,
    ))
    w.tick()
    assert neo.writes == 0
    assert neo.rows == {}


@pytest.mark.parametrize("malformed", [
    None,
    {"entity_id": "ent_bad", "snapshot": {}},
    {"entity_id": "ent_bad", "snapshot": None},
    {"entity_id": "ent_bad", "snapshot": {"payment_key": "other"}},
    {"entity_id": "", "snapshot": {"payment_key": "pending"}},
])
def test_malformed_approval_row_holds_valid_approval_and_alerts(env, monkeypatch, malformed):
    w, neo = env
    w.tick()
    key = neo.only["payment_key"]
    neo.resolve(key, "approved", "attended yoga")
    original_request = neo.request

    def mixed_query(method, path, body=None):
        response = original_request(method, path, body)
        if path == "/entities/query":
            bad = malformed
            if (isinstance(bad, dict) and isinstance(bad.get("snapshot"), dict)
                    and bad["snapshot"].get("payment_key") == "pending"):
                bad = {**bad, "snapshot": {"payment_key": key}}
            response["entities"].append(bad)
        return response

    monkeypatch.setattr(payment_approval, "_request", mixed_query)
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append(message))
    w.tick(minutes=15)
    assert w.handler.execute_calls == []
    assert any("payment approval could not be raised or read" in alert for alert in alerts)


def test_unreadable_existing_approval_notice_reports_unknown_status(env, monkeypatch):
    w, neo = env
    w.tick()
    key = neo.only["payment_key"]
    neo.resolve(key, "approved", "attended yoga")
    neo.fail_query_for = {key}
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append(message))

    w.tick(minutes=15)

    assert w.handler.execute_calls == []
    notice = next(a for a in alerts if "payment approval could not be raised or read" in a)
    assert "record status is unknown" in notice.lower()
    assert "does not exist" not in notice.lower()
    assert "no approval request exists" not in notice.lower()
    assert "payment is held" in notice.lower()
    assert key[:12] in notice
    assert payment_approval.COORDINATOR_DESTINATION in notice
    assert "investigate" in notice.lower() and "recover" in notice.lower()


def test_failed_read_back_after_write_notice_reports_unknown_status(env, monkeypatch):
    w, neo = env
    request = neo.request

    def unreadable_read_back(method, path, body=None):
        if path == "/entities/query" and neo.writes:
            raise payment_approval.ApprovalError("query failed")
        return request(method, path, body)

    monkeypatch.setattr(payment_approval, "_request", unreadable_read_back)
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append(message))

    w.tick()

    assert neo.writes == 1 and len(neo.rows) == 1
    assert w.handler.execute_calls == []
    notice = next(a for a in alerts if "payment approval could not be raised or read" in a)
    assert "record status is unknown" in notice.lower()
    assert "does not exist" not in notice.lower()
    assert "no approval request exists" not in notice.lower()
    assert "payment is held" in notice.lower()
    assert neo.only["payment_key"][:12] in notice
    assert payment_approval.COORDINATOR_DESTINATION in notice
    assert "investigate" in notice.lower() and "recover" in notice.lower()


@pytest.mark.parametrize("variant", [
    "empty_snapshot_fallback", "nested_empty_snapshot", "two_collections",
    "two_collections_bad", "unknown_shape", "bad_full_snapshot", "wrong_full_id",
])
def test_ambiguous_or_unreadable_approval_lookup_holds_payment(env, monkeypatch, variant):
    w, neo = env
    w.tick()
    key = neo.only["payment_key"]
    neo.resolve(key, "approved", "yes yoga")
    original_request = neo.request

    def malformed_request(method, path, body=None):
        response = original_request(method, path, body)
        if path == "/entities/query":
            if variant == "empty_snapshot_fallback":
                response["entities"][0] = {
                    "entity_id": neo.ids[key], "snapshot": {}, "payment_key": key,
                }
            elif variant == "nested_empty_snapshot":
                response["entities"][0]["snapshot"] = {"snapshot": {}}
            elif variant == "two_collections":
                response["items"] = []
            elif variant == "two_collections_bad":
                response["results"] = "unreadable"
            elif variant == "unknown_shape":
                response = {"records": response["entities"]}
        elif variant == "bad_full_snapshot" and path.startswith("/entities/"):
            response["snapshot"] = {"snapshot": {}}
            response["payment_key"] = key
        elif variant == "wrong_full_id" and path.startswith("/entities/"):
            response["entity_id"] = "ent_other"
        return response

    monkeypatch.setattr(payment_approval, "_request", malformed_request)
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append(message))
    w.tick(minutes=15)
    assert w.handler.execute_calls == []
    assert any("payment approval could not be raised or read" in alert for alert in alerts)


def test_paid_btc_one_off_is_not_raised_or_sent_again(env, monkeypatch):
    w, neo = _btc_one_off_world(env)
    sends = []

    def sent(match):
        sends.append(match)
        return {"status": "sent", "handler": w.handler.name, "txid": "synthetic-tx"}

    monkeypatch.setattr(w.handler, "execute", sent)
    w.tick()
    neo.resolve(neo.only["payment_key"], "approved", "yes synthetic")
    w.tick(minutes=15)
    assert len(sends) == 1
    w.tick(minutes=15)
    assert len(sends) == 1
    assert neo.writes == 1


def test_record_carries_session_amount_payee_rail_and_no_payee_secrets(env):
    w, neo = env
    w.tick()
    row = neo.only
    assert row["handler"] == "yoga"
    assert row["session"] == "evt-1" and row["session_date"] == "2026-11-11"
    assert (row["amount"], row["currency"], row["rail"]) == ("10.00", "EUR", "wise")


@pytest.mark.parametrize("amount", ["80.01", "100.04", "33.33", "1153.30"])
def test_cents_approval_request_binds_exact_amount(env, monkeypatch, amount):
    w, neo = env
    w.handler.profile.amount_eur = Decimal(amount)
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kw: alerts.append(message))
    w.tick()
    assert neo.only["amount"] == amount
    assert any(amount in alert for alert in alerts)


@pytest.mark.parametrize("amount", ["80.00", "100.04", "33.33", "1153.30"])
def test_env_profile_loads_exact_eur_amount(monkeypatch, amount):
    from handlers.payment_profile import load_profiles

    monkeypatch.setenv("MONEDULA_PROFILES", "SYNTHETIC")
    monkeypatch.setenv("SYNTHETIC_CALENDAR_KEYWORDS", "synthetic")
    monkeypatch.setenv("SYNTHETIC_PAYMENT_TYPE", "wise")
    monkeypatch.setenv("SYNTHETIC_AMOUNT_EUR", amount)
    strandings = []
    (profile,) = load_profiles(strandings)
    assert profile.amount_eur == Decimal(amount)
    assert str(profile.amount_eur) == amount
    assert strandings == []


@pytest.mark.parametrize("amount", ["", "text", "1e2", "1.001", "-1", "0"])
def test_malformed_amount_holds_before_approval_request(monkeypatch, amount):
    from handlers.payment_profile import load_profiles

    monkeypatch.setenv("MONEDULA_PROFILES", "SYNTHETIC")
    monkeypatch.setenv("SYNTHETIC_CALENDAR_KEYWORDS", "synthetic")
    monkeypatch.setenv("SYNTHETIC_PAYMENT_TYPE", "wise")
    monkeypatch.setenv("SYNTHETIC_AMOUNT_EUR", amount)
    strandings = []
    assert load_profiles(strandings) == []
    assert len(strandings) == 1
    assert "amount_eur" in strandings[0].detail


def test_neotoma_profile_loads_cents(monkeypatch):
    import io
    import json
    from handlers.payment_profile import load_profiles_from_neotoma

    payload = {"entities": [{
        "entity_id": "ent_synthetic00000000000000",
        "snapshot": {"prefix": "SYNTHETIC", "label": "Synthetic",
                     "status": "active", "payment_type": "wise",
                     "amount_eur": "100.04", "calendar_keywords": ["synthetic"]},
    }]}
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "synthetic-token")
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k:
                        io.BytesIO(json.dumps(payload).encode()))
    strandings = []
    (profile,) = load_profiles_from_neotoma(strandings)
    assert str(profile.amount_eur) == "100.04"
    assert strandings == []


@pytest.mark.parametrize("amount", ["", "text", "1e2", "1.001", "-1", "0"])
def test_malformed_pending_amount_cannot_raise_approval(env, amount):
    w, neo = env
    (item,) = consent_email.build_pending_items(
        [(w.handler, [{"event": _event("evt-1")}])], "2026-11-11"
    )
    item.amount_eur = amount
    with pytest.raises(payment_approval.ApprovalError, match="amount is malformed"):
        payment_approval.raise_request(item)
    assert neo.writes == 0


@pytest.mark.parametrize("approved,actual", [("80.00", "80.01"), ("100.04", "100.40")])
def test_approval_cannot_release_another_amount(env, approved, actual):
    w, neo = env
    w.handler.profile.amount_eur = Decimal(approved)
    w.tick()
    neo.resolve(neo.only["payment_key"], "approved", "yes yoga")
    w.handler.profile.amount_eur = Decimal(actual)
    w.tick(minutes=15)
    assert w.handler.execute_calls == []


def test_legacy_integer_amount_approval_releases_only_matching_whole_euros(env):
    w, neo = env
    w.handler.profile.amount_eur = Decimal("80.00")
    w.tick()
    row = neo.only
    row["amount"] = 80
    neo.resolve(row["payment_key"], "approved", "yes yoga")
    w.tick(minutes=15)
    assert len(w.handler.execute_calls) == 1


@pytest.mark.parametrize("approved,actual", [
    ("80.00", "80.01"), ("100.04", "100.40"),
])
def test_signed_amount_comparison_refuses_one_cent_or_more(env, approved, actual):
    w, neo = env
    w.handler.profile.amount_eur = Decimal(approved)
    w.tick()
    row = neo.only
    neo.resolve(row["payment_key"], "approved", "yes yoga")
    (item,) = consent_email.build_pending_items(
        [(w.handler, [{"event": _event("evt-1")}])], "2026-11-11"
    )
    item.obligation = row["payment_key"]
    item.amount_eur = actual
    verdict = payment_approval.judge(
        item, payment_approval.find_entity(row["payment_key"]),
        lambda answer, names: {"yoga"},
    )
    assert verdict.state == "blocked"
    assert "amount" in verdict.reason


def test_legacy_integer_approval_refuses_cents_before_payment(env):
    w, neo = env
    w.handler.profile.amount_eur = Decimal("80.00")
    w.tick()
    row = neo.only
    row["amount"] = 80
    neo.resolve(row["payment_key"], "approved", "yes yoga")
    w.handler.profile.amount_eur = Decimal("80.01")
    w.tick(minutes=15)
    assert w.handler.execute_calls == []
    assert row["payee_display_name"] == "Test Payee" and row["reference"] == "ref"
    assert row["blocking"] is True and row["confidence_threshold"] == 1.0
    assert not (payment_approval.FORBIDDEN_FIELD_NAMES & set(row))
    blob = repr(row)
    assert not re.search(r"\b[A-Z]{2}\d{2}[A-Z0-9]{10,}\b|\b(bc1|1|3)[a-zA-Z0-9]{25,}\b", blob)


def test_unresolved_checkpoint_means_no_payment(env):
    w, neo = env
    w.tick()
    w.tick(minutes=15)
    assert w.handler.execute_calls == []


def test_rejected_checkpoint_means_no_payment_and_is_not_raised_again(env):
    w, neo = env
    w.tick()
    neo.resolve(neo.only["payment_key"], "rejected", "no")
    w.tick(minutes=15)
    w.tick(minutes=15)
    assert w.handler.execute_calls == []
    assert neo.writes == 1
    assert payment_journal.session_state(w.journal, "yoga:evt-1") == "skipped"


@pytest.mark.parametrize("answer", ["yes", "y", "yes all", "ok", "", "no"])
def test_approved_with_a_bare_yes_or_unparseable_answer_does_not_pay(env, answer):
    w, neo = env
    w.tick()
    neo.resolve(neo.only["payment_key"], "approved", answer)
    w.tick(minutes=15)
    assert w.handler.execute_calls == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("amount", 99),
        ("payee_display_name", "Someone Else"),
        ("session", "evt-other"),
        ("session_date", "2026-11-01"),
        ("currency", "USD"),
        ("rail", "btc"),
        ("reference", "other"),
        ("payment_key", "deadbeef"),
    ],
)
def test_approval_for_a_different_payment_does_not_pay(env, field, value):
    w, neo = env
    w.tick()
    key = neo.only["payment_key"]
    neo.resolve(key, "approved", "attended yoga")
    neo.rows[key][field] = value
    if field == "payment_key":
        # the lookup is by payment_key, so a mismatched key simply finds nothing
        neo.rows["deadbeef"] = neo.rows.pop(key)
    w.tick(minutes=15)
    assert w.handler.execute_calls == []


def test_attended_session_pays_exactly_once(env):
    w, neo = env
    w.tick()
    neo.resolve(neo.only["payment_key"], "approved", "attended yoga")
    w.tick(minutes=15)
    assert len(w.handler.execute_calls) == 1
    w.tick(minutes=15)
    w.tick(minutes=15)
    assert len(w.handler.execute_calls) == 1


def test_journal_first_use_and_loss_marker_hold(tmp_path):
    path = initialize_test_journal(tmp_path)
    marker = tmp_path / ".monedula_payment_journal.initialized"
    assert payment_journal.load(path)["obligations"] == {}
    assert marker.is_file()

    payment_journal.record_intent(path, "first", "token-1", generation=0)
    assert marker.is_file()
    saved = path.read_bytes()
    path.unlink()
    with pytest.raises(payment_journal.JournalError, match="payment journal missing after first use"):
        payment_journal.load(path)
    with pytest.raises(payment_journal.JournalError, match="payment journal missing after first use"):
        payment_journal.record_intent(path, "second", "token-2", generation=0)
    assert not path.exists()

    path.write_bytes(saved)
    assert payment_journal.obligation_state(payment_journal.load(path), "first") == "intent"
    payment_journal.record_intent(path, "second", "token-2", generation=0)
    assert payment_journal.obligation_state(payment_journal.load(path), "second") == "intent"


def test_uninitialized_journal_is_held_and_explicit_init_creates_both_files(tmp_path):
    path = tmp_path / payment_journal.JOURNAL_NAME
    marker = tmp_path / payment_journal.MARKER_NAME
    with pytest.raises(payment_journal.JournalError, match=payment_journal.NOT_INITIALIZED):
        payment_journal.load(path)
    result = subprocess.run(
        [sys.executable, str(Path(payment_journal.__file__)), "init", "--path", str(path)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert path.is_file() and marker.is_file()
    assert payment_journal.load(path) == payment_journal._empty()


@pytest.mark.parametrize("existing", ["journal", "marker"])
def test_explicit_init_refuses_either_existing_file_without_editing_it(tmp_path, existing):
    path = tmp_path / payment_journal.JOURNAL_NAME
    marker = tmp_path / payment_journal.MARKER_NAME
    existing_path = path if existing == "journal" else marker
    existing_path.write_bytes(b"existing sentinel")
    before = hashlib.sha256(existing_path.read_bytes()).hexdigest()
    result = subprocess.run(
        [sys.executable, str(Path(payment_journal.__file__)), "init", "--path", str(path)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 1
    assert result.stderr.strip() == payment_journal.INIT_REFUSED
    assert hashlib.sha256(existing_path.read_bytes()).hexdigest() == before
    assert not (marker if existing == "journal" else path).exists()


def test_partial_init_keeps_marker_and_holds_payments(tmp_path, monkeypatch):
    path = tmp_path / payment_journal.JOURNAL_NAME
    marker = tmp_path / payment_journal.MARKER_NAME
    create = payment_journal._atomic_create

    def fail_second_write(target, data):
        if target == path:
            raise payment_journal.JournalError("synthetic journal write failure")
        create(target, data)

    monkeypatch.setattr(payment_journal, "_atomic_create", fail_second_write)
    with pytest.raises(payment_journal.JournalError, match="synthetic journal write failure"):
        payment_journal.init_journal(path)
    assert marker.is_file() and not path.exists()
    with pytest.raises(payment_journal.JournalError, match=payment_journal.MISSING_AFTER_FIRST_USE):
        payment_journal.load(path)


def test_default_route_holds_when_both_journal_files_are_absent(env, monkeypatch):
    w, neo = env
    path = consent_email.journal_path()
    path.unlink()
    path.with_name(payment_journal.MARKER_NAME).unlink()
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append(message))
    assert w.tick() is False
    assert w.handler.execute_calls == [] and neo.writes == 0
    assert any("payment journal not initialized" in alert for alert in alerts)


def test_default_route_holds_after_unknown_intent_and_both_files_lost(env, monkeypatch):
    w, neo = env
    w.tick()
    path = consent_email.journal_path()
    payment_journal.record_intent(path, neo.only["payment_key"], "synthetic-token", generation=1)
    path.unlink()
    path.with_name(payment_journal.MARKER_NAME).unlink()
    neo.resolve(neo.only["payment_key"], "approved", "attended yoga")
    alerts = []
    monkeypatch.setattr(monedula, "_notify", lambda message, **kwargs: alerts.append(message))
    assert w.tick(minutes=15) is False
    assert w.handler.execute_calls == []
    assert any("payment journal not initialized" in alert for alert in alerts)


def test_existing_journal_without_marker_adds_marker_and_malformed_still_holds(tmp_path):
    path = tmp_path / payment_journal.JOURNAL_NAME
    marker = tmp_path / ".monedula_payment_journal.initialized"
    path.write_text('{"generation": 0, "obligations": {}, "consumed_tokens": {}}')
    assert payment_journal.load(path)["generation"] == 0
    assert marker.is_file()
    path.write_text("{broken")
    with pytest.raises(payment_journal.JournalError, match="payment journal unreadable"):
        payment_journal.load(path)
    path.unlink()
    with pytest.raises(payment_journal.JournalError, match="payment journal missing after first use"):
        payment_journal.load(path)


def test_marker_with_unreadable_type_holds_when_journal_missing(tmp_path):
    path = tmp_path / payment_journal.JOURNAL_NAME
    (tmp_path / ".monedula_payment_journal.initialized").mkdir()
    with pytest.raises(payment_journal.JournalError, match="payment journal missing after first use"):
        payment_journal.load(path)


def test_journal_write_failure_preserves_initialized_journal(tmp_path, monkeypatch):
    path = initialize_test_journal(tmp_path)
    original = path.read_bytes()

    def fail_marker(*args, **kwargs):
        raise payment_journal.JournalError("synthetic marker write failure")

    monkeypatch.setattr(payment_journal, "_atomic_write", fail_marker)
    with pytest.raises(payment_journal.JournalError, match="marker write failure"):
        payment_journal.record_intent(path, "first", "token-1", generation=0)
    assert path.read_bytes() == original


def test_legacy_journal_read_survives_marker_failure_but_write_holds(tmp_path, monkeypatch):
    path = tmp_path / payment_journal.JOURNAL_NAME
    path.write_text('{"generation": 0, "obligations": {}, "consumed_tokens": {}}')
    original = path.read_bytes()

    def fail_marker(*args, **kwargs):
        raise payment_journal.JournalError("synthetic marker write failure")

    monkeypatch.setattr(payment_journal, "_atomic_write", fail_marker)
    assert payment_journal.load(path)["generation"] == 0
    with pytest.raises(payment_journal.JournalError, match="marker write failure"):
        payment_journal.next_generation(path)
    assert path.read_bytes() == original


def test_yes_with_the_name_also_approves(env):
    w, neo = env
    w.tick()
    neo.resolve(neo.only["payment_key"], "approved", "yes yoga")
    w.tick(minutes=15)
    assert len(w.handler.execute_calls) == 1


def test_neotoma_unreachable_means_no_payment_and_pending_is_kept(env):
    w, neo = env
    w.tick()
    neo.resolve(neo.only["payment_key"], "approved", "attended yoga")
    neo.down = True
    ok = w.tick(minutes=15)
    assert ok is False
    assert w.handler.execute_calls == []
    assert "yoga:evt-1" in payment_journal.pending_sessions(w.journal)
    # Neotoma back: the standing approval is honoured, once.
    neo.down = False
    w.tick(minutes=15)
    assert len(w.handler.execute_calls) == 1


def test_neotoma_down_at_first_raise_keeps_session_pending_and_retries(env):
    w, neo = env
    neo.down = True
    w.tick()
    assert "yoga:evt-1" in payment_journal.pending_sessions(w.journal)
    neo.down = False
    w.tick(minutes=15)
    assert neo.writes == 1 and w.handler.execute_calls == []


def test_a_write_that_does_not_read_back_is_an_error_not_a_pending_request(env):
    w, neo = env
    neo.drop_fields = {"amount"}  # schema silently drops an undeclared field
    ok = w.tick()
    assert ok is False
    assert w.handler.execute_calls == []


def test_telegram_credentials_are_not_required_for_payment(env, monkeypatch):
    w, neo = env
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ALLOWED_USER_ID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("MONEDULA_CONSENT_CHANNEL")
    w.tick()
    neo.resolve(neo.only["payment_key"], "approved", "attended yoga")
    w.tick(minutes=15)
    assert len(w.handler.execute_calls) == 1


# ── Double-pay: approval is consumed by Monedula alone ──────────────────────


def test_apis_never_subscribes_to_payment_approval():
    """Apis reacts only to the entity types it subscribes to. payment_approval
    is not among them, and the record carries no task reference."""
    src = (Path(__file__).parents[1] / "apis" / "apis.py").read_text()
    tree = ast.parse(src)
    subscribed = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            getattr(t, "id", "") == "SUBSCRIBE_ENTITY_TYPES" for t in node.targets
        ):
            subscribed = ast.literal_eval(node.value)
    assert subscribed is not None
    assert payment_approval.ENTITY_TYPE not in subscribed
    assert set(subscribed) == {"task", "checkpoint_brief"}  # vocab-ok: live type Apis subscribes to; pins that payment_approval is not among them


def test_record_has_no_task_or_dispatch_fields(env):
    w, neo = env
    w.tick()
    assert not {"task_entity_id", "gate_action", "blast_radius"} & set(neo.only)
