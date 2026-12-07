"""Synthetic ``GET /v1/transfers/{id}`` body for tests.

The field names are the ones Wise returns; every value is made up. The only
timestamp is ``created``: the response has no status history and no status time.
"""

from __future__ import annotations


def transfer_body(status: str, transfer_id: int = 3) -> dict:
    return {
        "id": transfer_id,
        "user": 1,
        "targetAccount": 2,
        "sourceAccount": None,
        "quote": None,
        "quoteUuid": "00000000-0000-0000-0000-000000000001",
        "status": status,
        "reference": "synthetic reference",
        "rate": 1.0,
        "created": "2020-01-01 00:00:00",
        "business": None,
        "details": {"reference": "synthetic reference"},
        "hasActiveIssues": False,
        "sourceCurrency": "EUR",
        "sourceValue": 1.0,
        "targetCurrency": "EUR",
        "targetValue": 1.0,
        "customerTransactionId": "00000000-0000-0000-0000-000000000002",
        "payinSessionId": None,
        "transferRequest": None,
        "type": "BALANCE",
    }
