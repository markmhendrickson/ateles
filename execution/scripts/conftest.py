"""Script tests run under ``lib/offline_test_guard.py``: no network, no secret tool."""

from __future__ import annotations

import pytest

from lib.offline_test_guard import (  # noqa: F401 - hooks and fixtures for pytest
    blocked_attempts,
    pytest_configure,
    pytest_sessionfinish,
    pytest_terminal_summary,
)

# These start the real ``sops``, which the guard does not allow.
_NEEDS_REAL_SOPS = "test_secrets_keys.py"


def pytest_collection_modifyitems(items):
    skip = pytest.mark.skip(reason="needs the real sops, which the test guard does not start")
    for item in items:
        if item.path.name == _NEEDS_REAL_SOPS:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _no_private_review_flag(monkeypatch):
    """Script tests never read the live private-review flag from Neotoma.

    The shared lookup (`lib.daemon_runtime.private_review`) answers "unknown"
    without Neotoma configuration, and unknown posts nothing. Here it reads an
    empty, complete result instead, so a verdict poster under test behaves as it
    does for an unflagged PR. Any other Neotoma call (a private-record store)
    fails, so nothing can be written by accident. Tests of the private path
    replace this fake after the fixture runs.
    """
    from lib.daemon_runtime import private_review

    def _inert(method, path, body=None, **_kwargs):
        if method == "POST" and path == "/entities/query":
            return {"entities": [{"entity_id": "ent_index", "entity_type": "private_review_flag",
                                  "snapshot": {"flag_key": "private_review_flag_index",
                                               "index_marker": True, "record_version": "1.0"}}],
                    "total": 1}
        raise RuntimeError("no Neotoma in script tests")

    monkeypatch.setattr(private_review, "_default_request", _inert)
