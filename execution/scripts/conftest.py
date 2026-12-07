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
