"""Apus webhook admission fails closed when the signing secret is not configured."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import pathlib
import sys

import pytest

_HERE = pathlib.Path(__file__).resolve().parent
_ROOT = _HERE.parent.parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

pytest.importorskip("aiohttp")

_spec = importlib.util.spec_from_file_location("apus_under_test", _HERE / "apus.py")
apus = importlib.util.module_from_spec(_spec)
sys.modules["apus_under_test"] = apus
_spec.loader.exec_module(apus)


@pytest.mark.parametrize("secret", ["", "   "])
def test_verify_signature_refuses_without_secret(monkeypatch, secret):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", secret)
    assert apus._verify_signature(b"{}", "") is False
    assert apus._verify_signature(b"{}", "sha256=anything") is False


def test_verify_signature_requires_header_and_match(monkeypatch):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", "s3cret")
    body = b'{"files": []}'
    good = "sha256=" + hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert apus._verify_signature(body, good) is True
    assert apus._verify_signature(body, "") is False
    assert apus._verify_signature(body, "sha256=bad") is False


class _Req:
    def __init__(self, body=b'{"profile": "x", "files": []}'):
        self.headers = {}
        self.app = {"notifier": object()}
        self._body = body

    async def read(self):
        return self._body


def test_unset_secret_refuses_unsigned_delivery(monkeypatch):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", "")
    resp = asyncio.run(apus.handle_webhook(_Req()))
    assert resp.status == 503


def test_whitespace_only_secret_refuses_delivery(monkeypatch):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", "   ")
    resp = asyncio.run(apus.handle_webhook(_Req()))
    assert resp.status == 503


def test_non_ascii_signature_header_is_denied_not_raised(monkeypatch):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", "s3cret")
    assert apus._verify_signature(b"{}", "sha256=\u00e9\u4e2d") is False


def _signed_probe(secret: str) -> _Req:
    req = _Req(b'{"profile":"rotation-verify"}')
    req.headers = {
        "X-Neotoma-Signature": "sha256=" + hmac.new(
            secret.encode(), req._body, hashlib.sha256
        ).hexdigest(),
        "X-Apus-Rotation-Probe": "1",
    }
    return req


def test_primary_signed_probe_accepted(monkeypatch):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", "primary-fixture")
    monkeypatch.setattr(apus, "WEBHOOK_SECRET_NEXT", "")
    assert asyncio.run(apus.handle_webhook(_signed_probe("primary-fixture"))).status == 200


def test_staged_signed_probe_accepted(monkeypatch):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", "primary-fixture")
    monkeypatch.setattr(apus, "WEBHOOK_SECRET_NEXT", "staged-fixture")
    assert asyncio.run(apus.handle_webhook(_signed_probe("staged-fixture"))).status == 200


def test_wrong_signed_probe_refused(monkeypatch):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", "primary-fixture")
    monkeypatch.setattr(apus, "WEBHOOK_SECRET_NEXT", "staged-fixture")
    assert asyncio.run(apus.handle_webhook(_signed_probe("staged-fixture"))).status == 200
    assert asyncio.run(apus.handle_webhook(_signed_probe("wrong-fixture"))).status == 401


def test_staged_without_primary_refuses_every_delivery(monkeypatch):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", "")
    monkeypatch.setattr(apus, "WEBHOOK_SECRET_NEXT", "staged-fixture")
    assert apus._webhook_secret_next() == "staged-fixture"
    assert asyncio.run(apus.handle_webhook(_signed_probe("staged-fixture"))).status == 503
    assert asyncio.run(apus.handle_webhook(_signed_probe("wrong-fixture"))).status == 503


def test_whitespace_staged_value_is_not_configured(monkeypatch):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", "primary-fixture")
    monkeypatch.setattr(apus, "WEBHOOK_SECRET_NEXT", "   ")
    assert apus._webhook_secret_next() == ""
    assert asyncio.run(apus.handle_webhook(_signed_probe("wrong-fixture"))).status == 401


def test_both_values_compared_even_when_primary_matches(monkeypatch):
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", "primary-fixture")
    monkeypatch.setattr(apus, "WEBHOOK_SECRET_NEXT", "staged-fixture")
    req = _signed_probe("primary-fixture")
    real_compare = hmac.compare_digest
    compared = []

    def recording_compare(left, right):
        compared.append((left, right))
        return real_compare(left, right)

    monkeypatch.setattr(apus.hmac, "compare_digest", recording_compare)
    assert asyncio.run(apus.handle_webhook(req)).status == 200
    assert len(compared) == 2
    assert compared[0][0] != compared[1][0]


def test_auth_logs_do_not_contain_secret_values(monkeypatch, caplog):
    primary = "primary-fixture"
    staged = "staged-fixture"
    monkeypatch.setattr(apus, "WEBHOOK_SECRET", primary)
    monkeypatch.setattr(apus, "WEBHOOK_SECRET_NEXT", staged)
    apus._log_webhook_secret_status()
    for signed_by in (primary, staged, "wrong-fixture"):
        req = _signed_probe(signed_by)
        req.headers["X-Delivery-Id"] = staged
        asyncio.run(apus.handle_webhook(req))
    text = caplog.text
    assert primary not in text and staged not in text
    assert "staged webhook secret present: yes" in text
