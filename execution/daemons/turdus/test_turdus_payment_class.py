"""Mail intake tells bills apart from receipts and notices.

The bug: `_is_invoice` matched plain keywords, so any subject containing
"receipt" or "statement", or any payment-service sender, became an urgent
payment task for Monedula. A tax adviser's deadline reminder and a receipt for
a purchase already paid each produced a pointless payment approval.

Now only a bill (a request to pay) reaches Monedula. A receipt is stored with
classification "receipt" and gets no task. A notice, and finance mail that is
unclear, become an ordinary "Email triage" task for the owner to read: never a
payment task and never dropped. All senders, amounts and names are synthetic.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from test_turdus_store_migration import (  # noqa: E402
    _install_fake_client,
    _load_turdus,
)

# ── table: (sender, subject, snippet, expected class) ────────────────────────

_CASES = [
    # bills: English, Spanish, Catalan
    ("Vendor <billing@vendor.example>", "Invoice #4411",
     "Amount due: EUR 120.00. Due date 30 Jan.", "bill"),
    ("Utility <invoices@utility.example>", "Your bill is ready",
     "Total 58,20 € - pay online by 5 Feb", "bill"),
    ("Proveedor <facturacion@proveedor.example>", "Factura F-2026-17",
     "Importe pendiente: 230,00 € con vencimiento el 15/01", "bill"),
    ("Proveïdor <admin@proveidor.example>", "Factura 2026/88",
     "Import pendent de 75,50 €. Data de venciment: 20/01", "bill"),
    ("Studio <accounts@studio.example>", "Payment due", "Please settle invoice 7",
     "bill"),
    # receipts
    ("A payment service <service@paypal.example>",
     "Receipt for your payment to a small shop", "You sent €18.90", "receipt"),
    ("Shop <orders@shop.example>", "Your order #5521",
     "Thanks for your purchase. Total $32.00", "receipt"),
    ("Tienda <pedidos@tienda.example>", "Recibo de tu compra",
     "Gracias por tu compra. Total 14,99 €", "receipt"),
    ("Botiga <comandes@botiga.example>", "Rebut de la teva comanda",
     "Gràcies per la teva compra. Total 9,95 €", "receipt"),
    ("A payment service <noreply@stripe.example>", "Payment confirmation",
     "", "receipt"),
    # notices
    ("Adviser <accounts@adviser.example>",
     "Reminder: quarterly tax filing deadline",
     "Your quarterly statement is ready. Filing closes on 20 Jan.", "notice"),
    ("Gestoría <facturacion@gestoria.example>",
     "Recordatorio: plazo del modelo trimestral",
     "El plazo termina el 20 de enero.", "notice"),
    ("Gestoria <billing@gestoria.example>", "Recordatori: termini trimestral",
     "El termini acaba el 20 de gener.", "notice"),
    ("Bank <billing@bank.example>", "Your statement is ready",
     "View your monthly statement online.", "notice"),
    # unclear: finance mail matching no rule
    ("Vendor <billing@vendor.example>", "Your invoice is ready", "", "unclear"),
    ("A payment service <service@paypal.example>", "Account update",
     "We changed our terms.", "unclear"),
    ("Proveedor <hola@proveedor.example>", "Factura", "Adjuntamos la factura.",
     "unclear"),
    # no payment cue at all: ordinary mail handling, unchanged
    ("Colleague <colleague@example.com>", "Can we meet on Thursday?",
     "Let me know.", "other"),
]


@pytest.mark.parametrize("sender,subject,snippet,expected", _CASES)
def test_classifies_bills_receipts_notices(monkeypatch, sender, subject, snippet,
                                           expected):
    turdus = _load_turdus(monkeypatch)
    assert turdus._classify_payment(sender, subject, snippet) == expected
    assert turdus._is_invoice(sender, subject, snippet) == (expected == "bill")


# ── both cues present ────────────────────────────────────────────────────────


@pytest.mark.parametrize("sender,subject,snippet,expected", [
    # A reminder's "if you have already paid" disclaimer is not a paid marker.
    ("Vendor <billing@vendor.example>", "Overdue invoice 31",
     "Amount due EUR 80.00. If this invoice has been paid, please disregard.",
     "bill"),
    ("Proveedor <facturacion@proveedor.example>", "Factura vencida",
     "Importe pendiente 80,00 €. Si ya has pagado, ignora este mensaje.", "bill"),
    # A weak due word with no money signal is not a bill.
    ("Tracker <notify@tracker.example>", "Task #12 is overdue", "", "other"),
    # Notice words with no money signal leave ordinary handling alone.
    ("Council <info@council.example>", "Aviso de corte de agua",
     "Plazo: mañana por la mañana.", "other"),
    # A receipt word with no transaction evidence is unclear, never a receipt.
    ("Colleague <colleague@example.com>",
     "Please review: missing receipt for the March expense report", "", "unclear"),
    ("Colleague <colleague@example.com>", "Draft", "You sent the wrong file.",
     "other"),
])
def test_review_regressions(monkeypatch, sender, subject, snippet, expected):
    turdus = _load_turdus(monkeypatch)
    assert turdus._classify_payment(sender, subject, snippet) == expected


@pytest.mark.parametrize("sender,subject,snippet,expected", [
    # A paid marker beats an explicit amount due.
    ("Vendor <billing@vendor.example>", "Invoice #9 - payment received",
     "Amount due: EUR 0.00. Paid in full, thank you.", "receipt"),
    # An explicit amount due beats a receipt cue when nothing says it is paid.
    ("Vendor <billing@vendor.example>", "Receipt and amount due",
     "Amount due: EUR 40.00", "bill"),
    # ...and beats a notice cue.
    ("Vendor <billing@vendor.example>", "Payment reminder",
     "Amount due: 40,00 € by 30 Jan", "bill"),
    # Without an amount, the receipt or notice cue wins over the bill cue.
    ("Vendor <billing@vendor.example>", "Reminder: payment due soon", "",
     "notice"),
    # A receipt cue with no amount is not evidence of a payment: unclear,
    # which still never becomes a bill.
    ("Tienda <pedidos@tienda.example>", "Recibo - pago pendiente", "", "unclear"),
    # A request phrased "to be paid" is not a paid marker.
    ("Vendor <billing@vendor.example>", "Invoice 12",
     "Amount due EUR 15.00, to be paid by 1 Feb", "bill"),
])
def test_both_cues_precedence(monkeypatch, sender, subject, snippet, expected):
    turdus = _load_turdus(monkeypatch)
    assert turdus._classify_payment(sender, subject, snippet) == expected


# ── effect through the poll cycle ────────────────────────────────────────────


class _StubNotifier:
    def __init__(self):
        self.sent = []

    def send(self, message, priority=None, handler=None, email_eligible=True):
        self.sent.append(message)
        return True


def _poll(monkeypatch, tmp_path, message):
    """Run one poll over `message` with only Neotoma's HTTP faked.

    Returns (store calls, notifier). The real `_store_email_entity` and
    `_create_task_for_email` run, so the captured payloads are what Neotoma
    would receive.
    """
    turdus = _load_turdus(monkeypatch)
    monkeypatch.setattr(turdus, "_STATE_FILE", tmp_path / "turdus-state.json")
    monkeypatch.setattr(turdus, "_save_state", lambda _state: True)
    monkeypatch.setattr(turdus, "_poll_gmail_messages", lambda *_: [dict(message)])
    monkeypatch.setattr(turdus, "_label_gmail_message", lambda *a, **k: True)

    async def _no_approval(_msg, _notifier):
        return False

    monkeypatch.setattr(turdus, "_maybe_handle_swarm_approval", _no_approval)
    monkeypatch.setattr(turdus, "_maybe_handle_release_approval", _no_approval)
    capture: dict = {}
    _install_fake_client(
        monkeypatch, payload={"entities": [{"entity_id": "ent_x"}]}, capture=capture
    )
    notifier = _StubNotifier()
    asyncio.run(turdus.poll_once(notifier, {"last_message_id": None}))
    stores = [c["json"]["entities"][0] for c in capture.get("calls", [])
              if c["url"].endswith("/store")]
    return stores, notifier


def _msg(mid, sender, subject, snippet):
    return {"id": mid, "sender": sender, "subject": subject, "snippet": snippet,
            "date_iso": "2026-12-18T09:00:00Z", "labels": ["INBOX"]}


# Synthetic copies of the two failures that became payment approvals.
_TAX_NOTICE = _msg(
    "n1", "Adviser <accounts@adviser.example>",
    "Reminder: quarterly tax filing deadline - statement ready",
    "Your quarterly statement is ready. Please send documents before 20 Jan.",
)
_SHOP_RECEIPT = _msg(
    "r1", "A payment service <service@paypal.example>",
    "Receipt for your payment to a small shop",
    "You sent €18.90 to a small shop. Thanks for your purchase.",
)


def test_tax_deadline_notice_is_a_triage_task_not_a_payment(monkeypatch, tmp_path):
    stores, notifier = _poll(monkeypatch, tmp_path, _TAX_NOTICE)
    tasks = [e for e in stores if e["entity_type"] == "task"]
    assert len(tasks) == 1
    task = tasks[0]
    assert task["title"].startswith("Email triage:")
    assert "assigned_to" not in task and "priority" not in task
    assert "notice, not a bill" in task["description"]
    assert [m for m in notifier.sent if "invoice(s)" in m] == []


def test_paid_receipt_is_stored_with_no_task(monkeypatch, tmp_path):
    stores, notifier = _poll(monkeypatch, tmp_path, _SHOP_RECEIPT)
    assert [e for e in stores if e["entity_type"] == "task"] == []
    [email] = [e for e in stores if e["entity_type"] == "email_message"]
    assert email["classification"] == "receipt"
    # Merchant, amount and date stay in the existing fields.
    assert email["sender"] == _SHOP_RECEIPT["sender"]
    assert "€18.90" in email["snippet"]
    assert email["date"] == _SHOP_RECEIPT["date_iso"]
    assert [m for m in notifier.sent if "invoice(s)" in m] == []


def test_unclear_is_handled_as_actionable_mail_never_dropped(monkeypatch, tmp_path):
    # No actionable keyword, so before this an unclear message with only a
    # finance sender went to monedula; now it must still reach the owner.
    unclear = _msg("u1", "A payment service <service@paypal.example>",
                   "Account update", "We changed our terms.")
    stores, notifier = _poll(monkeypatch, tmp_path, unclear)
    [task] = [e for e in stores if e["entity_type"] == "task"]
    assert task["title"].startswith("Email triage:")
    assert "assigned_to" not in task
    assert [m for m in notifier.sent if "invoice(s)" in m] == []
    assert [m for m in notifier.sent if "actionable" in m]


def test_bill_task_has_exactly_the_old_fields(monkeypatch, tmp_path):
    bill = _msg("b1", "Vendor <billing@vendor.example>", "Invoice #4411",
                "Amount due: EUR 120.00. Due date 30 Jan.")
    stores, notifier = _poll(monkeypatch, tmp_path, bill)
    [task] = [e for e in stores if e["entity_type"] == "task"]
    assert task == {
        "entity_type": "task",
        "canonical_name": "task:turdus:email:b1",
        "title": "Invoice/payment: Invoice #4411",
        "description": (
            "Invoice or payment request detected by Turdus.\n"
            "From: Vendor <billing@vendor.example>\n"
            "Subject: Invoice #4411\n"
            "Snippet: Amount due: EUR 120.00. Due date 30 Jan.\n"
            "Source: Gmail message ID b1"
        ),
        "audience": "agent",
        "assigned_to": "monedula",
        "priority": "urgent",
        "status": "open",
        "domain": "finance",
        "action_type": "compute_only_analysis",
        "confidence": 0.8,
    }
    assert len([m for m in notifier.sent if "invoice(s)" in m]) == 1


def test_create_task_called_directly_for_a_receipt_makes_no_task(monkeypatch):
    turdus = _load_turdus(monkeypatch)
    capture: dict = {}
    _install_fake_client(monkeypatch, payload={}, capture=capture)
    asyncio.run(turdus._create_task_for_email(_SHOP_RECEIPT, "ent_email_1"))
    assert capture.get("calls", []) == []
