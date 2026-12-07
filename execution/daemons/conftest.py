"""Daemon tests run under ``lib/offline_test_guard.py``: no network, no secret tool."""

from __future__ import annotations

from pathlib import Path

from lib.offline_test_guard import (  # noqa: F401 - hooks and fixtures for pytest
    blocked_attempts,
    offline_for,
    pytest_configure,
    pytest_sessionfinish,
    pytest_terminal_summary,
)

# These files exercise how the code behaves when a hosted service cannot be
# reached. Remove a file once its tests stub that call themselves; do not add
# new ones.
_offline_for_listed_files = offline_for(
    Path(__file__).parent,
    (
        "apis/" + name
        for name in (
            "test_clean_no_blocking_line.py",
            "test_dispatch_role.py",
            "test_fix_round_git_identity.py",
            "test_fly_fix_rounds.py",
            "test_fly_read_only_call_sites.py",
            "test_fly_role_block.py",
            "test_foundation_binding.py",
            "test_gate_block_comment.py",
            "test_gate_sign_off.py",
            "test_gate_sign_off_fail_closed.py",
            "test_gate_sign_off_own_header.py",
            "test_gate_sign_off_reply_shape.py",
            "test_gate_sign_off_residuals.py",
            "test_label_gate_entry_paths.py",
            "test_lens_return_only_publication.py",
            "test_merge_carrier.py",
            "test_merge_path.py",
            "test_missing_lens_review_recovery.py",
            "test_notify_dedupe_call_sites.py",
            "test_panel_check_hold.py",
            "test_panel_neotoma_resume.py",
            "test_panel_sweep_repeat.py",
            "test_release_review_wiring.py",
            "test_session_provenance.py",
            "test_stalled_review_recovery.py",
            "test_swarm_dispatch.py",
            "test_tiering_call_sites.py",
        )
    ),
)
