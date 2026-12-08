"""Library tests run under ``lib/offline_test_guard.py``: no network, no secret tool."""

from __future__ import annotations

from lib.offline_test_guard import (  # noqa: F401 - hooks and fixtures for pytest
    blocked_attempts,
    pytest_configure,
    pytest_sessionfinish,
    pytest_terminal_summary,
)
