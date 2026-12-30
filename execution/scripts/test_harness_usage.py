"""Tests for the harness_usage recording CLI (ent_0c213a308b74c1216b241a6e)."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import harness_usage  # noqa: E402
from harness_usage import harness_router  # noqa: E402
from usage_history_report import report  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("APIS_HARNESS_USAGE_FILE", str(tmp_path / "usage.json"))
    monkeypatch.setenv("APIS_HARNESS_HEADROOM_FILE", str(tmp_path / "absent.json"))
    monkeypatch.delenv("APIS_HARNESS_HEADROOM", raising=False)
    monkeypatch.delenv("APIS_HARNESS_PROVIDERS", raising=False)


def test_usage_command_makes_selection_use_live_headroom(capsys) -> None:
    resets = harness_router._iso_from_wall(time.time() + 86400)
    assert (
        harness_usage.main(
            [
                "usage",
                "claude",
                "--window",
                f"weekly=3@{resets}",
                "--window",
                "five_hour=8",
            ]
        )
        == 0
    )
    shown = json.loads(capsys.readouterr().out)
    assert shown["claude"]["headroom"] == pytest.approx(0.92)
    assert harness_router.configured_headroom()["claude"] == pytest.approx(0.92)


def test_successful_probe_keeps_weekly_history_and_report(tmp_path) -> None:
    now = time.time()
    reset = harness_router._iso_from_wall(now + 86400)
    for percent in (12, 31, 25):
        harness_router.record_usage(
            "claude", [{"name": "weekly_all", "used_percent": percent,
                        "resets_at": reset}], observed_at=now,
            provider_probe=True, probe_source="claude_rate_limit_event",
        )
    path = harness_router.usage_history_path()
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row["used_percent"] for row in rows] == [12, 31, 25]
    assert all(row["source"] == "claude_rate_limit_event" for row in rows)
    from datetime import datetime, timezone
    lines = report(path, now=datetime.fromtimestamp(now + 3600, timezone.utc))
    assert "first=12% peak=31% last=25% readings=3 NO_FRESH_READING" in lines[0]


def test_fly_reading_is_a_separate_history_series(tmp_path) -> None:
    now = time.time()
    reset = harness_router._iso_from_wall(now + 86400)
    window = {"name": "weekly_all", "used_percent": 7, "resets_at": reset}
    harness_router.append_usage_history("claude", [window], now, "fly-claude")
    harness_router.record_usage("claude", [window], observed_at=now,
                                provider_probe=True, probe_source="claude_rate_limit_event")
    lines = report(harness_router.usage_history_path())
    assert len(lines) == 2
    assert any(line.startswith("claude/fly-claude ") for line in lines)


def test_weekly_names_with_same_reset_stay_separate() -> None:
    now = time.time()
    reset = harness_router._iso_from_wall(now + 86400)
    harness_router.append_usage_history("codex", [
        {"name": "weekly", "used_percent": 4, "resets_at": reset},
        {"name": "weekly_all", "used_percent": 6, "resets_at": reset},
    ], now, "codex_app_server_rate_limits")
    lines = report(harness_router.usage_history_path())
    assert len(lines) == 2
    assert any(" weekly reset=" in line for line in lines)
    assert any(" weekly_all reset=" in line for line in lines)


def test_history_rotates_and_unreadable_row_is_reported(tmp_path, capsys) -> None:
    now = time.time()
    path = harness_router.usage_history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        handle.truncate(10 * 1024 * 1024)
    harness_router.append_usage_history("claude", [{
        "name": "weekly_all", "used_percent": 8,
        "resets_at": harness_router._iso_from_wall(now + 86400),
    }], now, "fly-claude")
    assert path.with_name(path.name + ".1").exists()
    assert harness_usage.main(["history"]) == 1
    assert "usage history unknown" in capsys.readouterr().err


def test_show_keeps_valid_window_visible_from_incomplete_snapshot(capsys, tmp_path) -> None:
    path = tmp_path / "usage.json"
    reset = harness_router._iso_from_wall(time.time() + 86400)
    path.write_text(json.dumps({"claude": {
        "observed_at": harness_router._iso_from_wall(time.time()),
        "windows": [
            {"name": "five_hour", "used_percent": 80, "resets_at": reset},
            {"name": "weekly_all", "used_percent": "invalid", "resets_at": reset},
        ],
    }}))
    assert harness_usage.main(["show"]) == 0
    shown = json.loads(capsys.readouterr().out)["claude"]
    assert [window["name"] for window in shown["windows"]] == ["five_hour"]
    assert shown["unreadable_windows"] == 1
    assert shown["reading"]["state"] == harness_router.READING_UNKNOWN
    assert shown["live"] is None


def test_exhausted_command_holds_provider_out(capsys) -> None:
    until = harness_router._iso_from_wall(time.time() + 3 * 86400)
    assert harness_usage.main(["exhausted", "codex", "--until", until]) == 0
    assert json.loads(capsys.readouterr().out)["codex"]["headroom"] == 0.0
    available = {"claude": "/bin/claude", "codex": "/bin/codex", "cursor": "/bin/c"}
    assert "codex" not in harness_router.usable_provider_names(available)


def test_malformed_window_is_rejected() -> None:
    with pytest.raises(SystemExit):
        harness_usage.main(["usage", "claude", "--window", "weekly=lots"])
    with pytest.raises(SystemExit):
        harness_usage.main(["exhausted", "claude", "--until", "next tuesday"])


def test_tiers_command_reports_dispatch_counts_per_tier(capsys, monkeypatch, tmp_path) -> None:
    """`harness_usage.py tiers` reads the ledger every dispatch writes, so the
    per-tier spend can be read against the weekly budget."""
    import model_tiering

    monkeypatch.setenv("APIS_TIER_LEDGER_FILE", str(tmp_path / "ledger.jsonl"))
    for tier, klass in (("top", "build"), ("mid", "lens_review:pm"), ("mid", "lens_review:qa")):
        model_tiering.record_dispatch(
            skill="x", provider="claude",
            resolved=model_tiering.ResolvedTier(tier, "policy", klass), model="m",
        )
    model_tiering.record_dispatch(skill="x", provider="claude", resolved=None, model=None)

    assert harness_usage.main(["tiers"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["total"] == 4
    assert report["by_tier"] == {"top": 1, "mid": 2, "untiered": 1}
    assert report["by_class"]["lens_review:pm"] == {"mid": 1}

    assert harness_usage.main(["tiers", "--since-hours", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 4


def test_tiers_command_on_a_missing_ledger_is_an_empty_report(capsys, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("APIS_TIER_LEDGER_FILE", str(tmp_path / "absent.jsonl"))
    assert harness_usage.main(["tiers"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0


@pytest.mark.parametrize("kind", ["invalid", "mixed"])
def test_spend_and_tiers_cli_report_partial_ledger(capsys, monkeypatch, tmp_path, kind) -> None:
    from datetime import datetime, timezone
    import model_tiering

    path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("APIS_TIER_LEDGER_FILE", str(path))
    good = {"ts": datetime.now(timezone.utc).isoformat(), "event": "usage",
            "tier": "top", "provider": "codex", "total_tokens": 12}
    lines = ["{broken"] if kind == "invalid" else [json.dumps(good), "{broken"]
    path.write_text("\n".join(lines) + "\n")
    for command in ("spend", "tiers"):
        assert harness_usage.main([command]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["unreadable_rows"] == 1
        assert report["attribution_available"] is (kind == "mixed")
        if command == "spend":
            assert report["rows"] == int(kind == "mixed")
    assert model_tiering.main(["--summary", "--since-hours", "0"]) == 0
    text = capsys.readouterr().out
    assert ("attribution unavailable" in text) is (kind == "invalid")
    assert ("totals are incomplete" in text) is (kind == "mixed")


def test_show_surfaces_a_spent_session_window(capsys) -> None:
    """Weekly headroom reads healthy while the 5-hour window is spent."""
    until = time.time() + 2 * 3600
    harness_router.record_usage("claude", [{"name": "weekly", "used_percent": 35}])
    harness_router.record_cooling("claude", until, reason="session_limit")

    assert harness_usage.main(["show"]) == 0
    claude = json.loads(capsys.readouterr().out)["claude"]

    assert claude["headroom"] == pytest.approx(0.65)
    assert claude["cooling"]["reason"] == "session_limit"
    assert claude["cooling"]["until"] == harness_router._iso_from_wall(until)
    assert 7100 < claude["cooling"]["remaining_seconds"] <= 7200
    assert claude["windows"][0]["name"] == "weekly"


def test_show_reports_no_cooling_once_the_window_has_passed(capsys) -> None:
    harness_router.record_cooling("claude", time.time() - 10, reason="session_limit")
    assert harness_usage.main(["show"]) == 0
    assert json.loads(capsys.readouterr().out)["claude"]["cooling"] is None


def test_tiers_reasons_flag_reports_why_dispatches_were_raised(capsys, monkeypatch, tmp_path) -> None:
    """`--reasons` is how a change to the escalation signals is measured."""
    import model_tiering

    monkeypatch.setenv("APIS_TIER_LEDGER_FILE", str(tmp_path / "ledger.jsonl"))
    model_tiering.record_dispatch(
        skill="x", provider="claude", model="m",
        resolved=model_tiering.ResolvedTier(
            "top", "escalated", "lens_review:pm", ("diff_lines_changed=1054>400",)
        ),
    )
    assert harness_usage.main(["tiers"]) == 0
    assert "by_reason" not in json.loads(capsys.readouterr().out)

    assert harness_usage.main(["tiers", "--reasons"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["by_reason"] == {
        "diff_lines_changed": {"total": 1, "by_class": {"lens_review:pm": 1}}
    }


# --- usage gate view in `show` (ent_1e50b009d88b08e47963f847 / ent_63b22ea0d13109238c0a00bf)


def _gate(capsys, provider: str = "claude") -> dict:
    capsys.readouterr()
    assert harness_usage.main(["show"]) == 0
    return json.loads(capsys.readouterr().out)[provider]["usage_gate"]


def test_show_reports_age_ceiling_pace_line_and_allowed(monkeypatch, capsys) -> None:
    monkeypatch.setenv("APIS_USAGE_GATE", "on")
    now = time.time()
    week_start = now - 0.5 * harness_router.WEEK_SECONDS
    resets = harness_router._iso_from_wall(week_start + harness_router.WEEK_SECONDS)
    harness_usage.main(["usage", "claude", "--window", f"weekly_all=35@{resets}"])
    gate = _gate(capsys)
    assert gate["dispatch_allowed"] is True and gate["gated"] is True
    assert gate["weekly_ceiling_percent"] == 60.0
    assert gate["pace_line_percent"] == pytest.approx(40.0, abs=0.5)
    assert gate["snapshot_age_seconds"] < 60
    assert "ALLOWED" in gate["summary"]


def test_show_reports_refused_when_over_pace_or_stale(monkeypatch, capsys) -> None:
    monkeypatch.setenv("APIS_USAGE_GATE", "on")
    resets = harness_router._iso_from_wall(time.time() + 6 * 86400)
    harness_usage.main(["usage", "claude", "--window", f"weekly_all=66@{resets}"])
    gate = _gate(capsys)
    assert gate["dispatch_allowed"] is False and gate["code"] == "paced"
    assert gate["retry_or_capacity_returns_at"]
    harness_router.record_usage(
        "claude",
        [{"name": "weekly_all", "used_percent": 1, "resets_at": resets}],
        observed_at=time.time() - 3 * 3600,
    )
    stale = _gate(capsys)
    assert stale["dispatch_allowed"] is False and stale["code"] == "stale"
    assert stale["snapshot_age_seconds"] >= 3 * 3600 - 5
    assert stale["stale_after_seconds"] == 1800


def test_show_marks_ungated_provider_by_headroom(monkeypatch, capsys) -> None:
    monkeypatch.setenv("APIS_USAGE_GATE", "on")
    monkeypatch.setenv("APIS_USAGE_GATED_PROVIDERS", "claude")
    gate = _gate(capsys, "codex")
    assert gate["gated"] is False and gate["dispatch_allowed"] is True


def test_usage_command_refuses_a_malformed_window(capsys) -> None:
    with pytest.raises(SystemExit):
        harness_usage.main(["usage", "claude", "--window", "weekly_all=inf"])
    assert harness_router.usage_windows("claude") == []


def test_refresh_command_feeds_the_snapshot(monkeypatch, capsys) -> None:
    monkeypatch.setattr(harness_usage.shutil, "which", lambda name: f"/bin/{name}")
    for provider in ("CLAUDE", "CODEX", "CURSOR"):
        monkeypatch.delenv(f"APIS_{provider}_BIN", raising=False)
    seen: dict = {}

    def fake_refresh(binaries, *, env, force, **_kw):
        seen.update(binaries=binaries, force=force, names=sorted(env))
        return {name: "refreshed" for name in binaries}

    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key")
    monkeypatch.setenv("CURSOR_API_KEY", "not-a-real-key")
    monkeypatch.setattr(harness_usage.usage_probe, "refresh_usage_if_stale", fake_refresh)
    assert harness_usage.main(["refresh"]) == 0
    assert seen["force"] is True and seen["binaries"] == {
        "claude": "/bin/claude",
        "codex": "/bin/codex",
        "cursor": "/bin/cursor-agent",
    }
    assert "ANTHROPIC_API_KEY" not in seen["names"]
    assert "OPENAI_API_KEY" not in seen["names"]
    assert "CURSOR_API_KEY" not in seen["names"]


def test_show_surfaces_why_the_last_refresh_failed(monkeypatch, capsys) -> None:
    monkeypatch.setenv("APIS_USAGE_GATE", "on")
    harness_router.record_probe_failure("claude", "probe exit 1 ...; CLI said: Not logged in")
    gate = _gate(capsys)
    assert gate["dispatch_allowed"] is False
    assert "Not logged in" in gate["last_refresh_failure"]
    assert "harness_usage.py refresh" in gate["reason"]


def test_refresh_command_says_it_ran_under_the_operators_login(monkeypatch, capsys) -> None:
    monkeypatch.setattr(harness_usage.shutil, "which", lambda name: f"/bin/{name}")
    for provider in ("CLAUDE", "CODEX", "CURSOR"):
        monkeypatch.delenv(f"APIS_{provider}_BIN", raising=False)
    monkeypatch.setattr(
        harness_usage.usage_probe, "refresh_usage_if_stale",
        lambda binaries, **kw: {name: "refreshed" for name in binaries},
    )
    harness_usage.main(["refresh"])
    err = capsys.readouterr().err
    assert "YOUR login" in err and "can still fail there" in err
