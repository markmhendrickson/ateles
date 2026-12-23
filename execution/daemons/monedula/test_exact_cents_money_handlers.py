"""Exact cents at the Wise request, reconciliation, and approval boundaries."""

from __future__ import annotations

import io
import json
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

import payment_approval  # noqa: E402
from fake_wise import transfer_body  # noqa: E402
from handlers import wise_transfer as wise  # noqa: E402
from test_payment_approval import env as approval_env  # noqa: E402,F401
from test_wise_status_read import Rail, SENT  # noqa: E402


def test_wise_quote_posts_exact_cents(monkeypatch):
    sent = []

    def post(request, timeout):
        sent.append(json.loads(request.data, parse_float=Decimal))
        return io.BytesIO(b'{"id":"synthetic-quote"}')

    monkeypatch.setattr("urllib.request.urlopen", post)
    assert wise._create_quote("synthetic-token", 1, Decimal("10.01")) == "synthetic-quote"
    assert sent[0]["sourceAmount"] == Decimal("10.01")


@pytest.mark.parametrize("funded,paid", [("10.01", True), ("10.00", False)])
def test_wise_reconcile_only_pays_exact_cents(tmp_path, monkeypatch, funded, paid):
    rail = Rail(tmp_path, monkeypatch, Decimal("10.01"))
    rail.body = {**transfer_body(SENT), "sourceValue": funded}
    before = rail.path.read_bytes()
    assert rail.tick() is paid
    assert (rail.row().get("effects_applied") is True) is paid
    assert (rail.neotoma.entities["synthetic-task"]["status"] == "done") is paid
    if not paid:
        assert rail.path.read_bytes() == before
        assert rail.neotoma.posts == []


def test_approval_preserves_cents_and_blocks_changed_amount(approval_env):
    w, neo = approval_env
    w.handler.profile.amount_eur = Decimal("10.01")
    w.tick()
    assert neo.only["amount"] == "10.01"
    neo.resolve(neo.only["payment_key"], "approved", "yes synthetic")
    w.handler.profile.amount_eur = Decimal("10.02")
    w.tick(minutes=15)
    assert w.handler.execute_calls == []
    assert not payment_approval._amount_matches(10, "10.01")
