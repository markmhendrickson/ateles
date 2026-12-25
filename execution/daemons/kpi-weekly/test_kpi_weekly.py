"""The weekly daemon's local effect and fail-closed paths, using fixtures only."""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("kpi_weekly", Path(__file__).with_name("kpi_weekly.py"))
assert SPEC and SPEC.loader
kpi = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(kpi)

NOW = datetime(2026, 12, 28, 6, tzinfo=timezone.utc)


def row(metric, artifact, end, value):
    return {"metric_ref": metric, "artifact_ref": artifact, "window_end": end,
            "value": value, "status": "ok"}


def test_summary_names_missing_feeds_and_stale_readings():
    doc = kpi.summary([row("D1_npm_downloads_weekly", "npm:product", "2026-12-21T00:00:00Z", 8)],
                      now=NOW, repos=["org/repo"], package="product", swarm_artifact="swarm:test")
    assert "not measured yet" in doc
    assert "D1_npm_downloads_weekly (npm:product; newest 2026-12-21T00:00:00Z)" in doc
    assert "repository traffic, website, newsletter" in doc
    assert "| D1_npm_downloads_weekly | npm:product | not measured yet | 8 | 8 (1/4 weeks) |" in doc


def test_pool_weights_rates_and_does_not_sum_them():
    rows = [row("S2_dispatch_failure_rate", "swarm:test", "2026-12-21T00:00:00Z", 0.1),
            row("S2_dispatch_failure_rate", "swarm:test", "2026-12-28T00:00:00Z", 0.5)]
    rows[0]["detail"] = {"completed_dispatches": 90}
    rows[1]["detail"] = {"completed_dispatches": 10}
    assert kpi.pool_value("S2_dispatch_failure_rate", rows) == pytest.approx(0.14)


def test_summary_is_atomic_and_owner_only(tmp_path):
    path = tmp_path / "private" / "kpi-weekly-summary.md"
    kpi.write_summary(path, "first")
    kpi.write_summary(path, "second")
    assert path.read_text() == "second"
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert list(path.parent.glob("*.tmp")) == []


def test_run_stores_readings_before_publishing_summary(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    path = tmp_path / "summary.md"
    events = []
    def fetched(*args, **kwargs):
        events.append("fetch")
        cache.mkdir()
    monkeypatch.setattr(kpi.swarm_ops_baseline, "fetch_recent", fetched)
    monkeypatch.setattr(kpi.swarm_ops_baseline, "load_cache", lambda _: {
        name: [] for name in kpi.swarm_ops_baseline.STREAMS})
    monkeypatch.setattr(kpi.swarm_ops_baseline, "stream_fetched_at", lambda _: {})
    monkeypatch.setattr(kpi.swarm_ops_baseline, "build_readings", lambda **kw: [])
    monkeypatch.setattr(kpi.repo_baseline, "collect", lambda **kw: [
        row("D1_npm_downloads_weekly", "npm:product", "2026-12-28T00:00:00Z", 12)])
    monkeypatch.setattr(kpi, "app_fetch", lambda repos: None)
    monkeypatch.setattr(kpi.neotoma_io, "query_all", lambda *a, **k: [])
    def stored(records, label, identity, **kw):
        events.append(label)
        return []
    monkeypatch.setattr(kpi.neotoma_io, "store_and_verify", stored)
    kpi.run(now=NOW, package="product", repos=["org/repo"], swarm_artifact="swarm:test",
            swarm_logins={"agent"}, cache_dir=cache, summary_path=path)
    assert events == ["fetch", "kpi-weekly-definitions", "kpi-weekly-readings"]
    assert "| D1_npm_downloads_weekly | npm:product | 12 |" in path.read_text()


def test_failed_read_back_never_publishes_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(kpi.swarm_ops_baseline, "fetch_recent", lambda *a, **k: None)
    monkeypatch.setattr(kpi.swarm_ops_baseline, "load_cache", lambda _: {
        name: [] for name in kpi.swarm_ops_baseline.STREAMS})
    monkeypatch.setattr(kpi.swarm_ops_baseline, "stream_fetched_at", lambda _: {})
    monkeypatch.setattr(kpi.swarm_ops_baseline, "build_readings", lambda **kw: [])
    monkeypatch.setattr(kpi.repo_baseline, "collect", lambda **kw: [
        row("D1_npm_downloads_weekly", "npm:product", "2026-12-28T00:00:00Z", 12)])
    monkeypatch.setattr(kpi, "app_fetch", lambda repos: None)
    monkeypatch.setattr(kpi.neotoma_io, "query_all", lambda *a, **k: [])
    monkeypatch.setattr(kpi.neotoma_io, "store_and_verify", lambda *a, **k: ["short read"])
    path = tmp_path / "summary.md"
    with pytest.raises(RuntimeError, match="read-back failed"):
        kpi.run(now=NOW, package="product", repos=["org/repo"], swarm_artifact="swarm:test",
                swarm_logins={"agent"}, cache_dir=tmp_path / "cache", summary_path=path)
    assert not path.exists()


def test_request_guard_rejects_non_metric_write(monkeypatch):
    monkeypatch.setattr(kpi.neotoma_io, "request", lambda *a, **k: {"success": True})
    with pytest.raises(PermissionError):
        kpi.metric_request("POST", "/store", {"entities": [{"entity_type": "task"}]})
    with pytest.raises(PermissionError):
        kpi.metric_request("POST", "/correct", {})


def test_non_production_target_is_refused(monkeypatch):
    monkeypatch.setenv("NEOTOMA_PROD_BASE_URL", "https://neotoma.example.org")
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://dev.example.test")
    with pytest.raises(ValueError, match="non-production"):
        kpi.assert_prod_target()
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://neotoma.example.org")
    monkeypatch.setattr(kpi.neotoma_http, "bearer_token", lambda: "inert-test-value")
    kpi.assert_prod_target()


@pytest.mark.parametrize("target", [
    "http://localhost", "https://LOCALHOST", "https://localhost.", "https://127.0.0.1",
    "https://127.1", "https://127.0.0.2", "https://[::1]", "https://0.0.0.0",
    "https://2130706433", "https://0177.0.0.1", "https://neotoma.example.org.",
    "https://NEOTOMA.example.org", "https://user@neotoma.example.org",
    "https://neotoma.example.org.evil.test", "https://%6e eotoma.example.org",
])
def test_prod_origin_guard_refuses_variants_before_credential(target, monkeypatch):
    monkeypatch.setenv("NEOTOMA_PROD_BASE_URL", "https://neotoma.example.org")
    monkeypatch.setenv("NEOTOMA_BASE_URL", target)
    monkeypatch.setattr(kpi.neotoma_http, "base_url", lambda: target)
    monkeypatch.setattr(kpi.neotoma_http, "bearer_token", lambda: pytest.fail("credential obtained"))
    with pytest.raises(ValueError):
        kpi.assert_prod_target()


def test_main_keeps_all_four_allowlisted_inputs_to_collector(monkeypatch, tmp_path):
    from lib.environment_allowlist import is_allowed_environment_name
    configured = {"METRICS_NPM_PACKAGE": "sample-package", "METRICS_REPOS": "example/sample",
                  "METRICS_SWARM_ARTIFACT": "swarm:sample", "METRICS_SWARM_LOGINS": "sample-agent[bot]",
                  "NEOTOMA_BASE_URL": "https://neotoma.example.org",
                  "NEOTOMA_PROD_BASE_URL": "https://neotoma.example.org"}
    for name, value in configured.items():
        assert is_allowed_environment_name(name)
        monkeypatch.setenv(name, value)
    seen = {}
    monkeypatch.setattr(kpi, "assert_prod_target", lambda: None)
    monkeypatch.setattr(kpi, "app_fetch", lambda repos: None)
    monkeypatch.setattr(kpi.swarm_ops_baseline, "fetch_recent",
                        lambda cache, cutoff, **kw: seen.update(fetch_repos=kw["repos"]))
    monkeypatch.setattr(kpi.swarm_ops_baseline, "load_cache", lambda _: {
        name: [] for name in kpi.swarm_ops_baseline.STREAMS})
    monkeypatch.setattr(kpi.swarm_ops_baseline, "stream_fetched_at", lambda _: {})
    monkeypatch.setattr(kpi.swarm_ops_baseline, "build_readings",
                        lambda **kw: seen.update(swarm_artifact=kw["swarm_artifact"]) or [])
    monkeypatch.setattr(kpi.repo_baseline, "collect", lambda **kw: (
        seen.update(package=kw["package"], repos=kw["repos"], logins=kw["swarm_logins"]) or
        [row("D1_npm_downloads_weekly", "npm:sample-package", "2026-12-28T00:00:00Z", 1)]))
    monkeypatch.setattr(kpi.neotoma_io, "query_all", lambda *a, **k: [])
    monkeypatch.setattr(kpi.neotoma_io, "store_and_verify", lambda *a, **k: [])
    monkeypatch.setattr(kpi, "write_summary", lambda *a: None)
    assert kpi.main(["--cache-dir", str(tmp_path)]) == 0
    assert seen == {"fetch_repos": ["example/sample"], "swarm_artifact": "swarm:sample",
                    "package": "sample-package", "repos": ["example/sample"],
                    "logins": {"sample-agent[bot]"}}


def test_main_names_missing_and_invalid_configuration_without_values(monkeypatch, capsys):
    for name in ("METRICS_NPM_PACKAGE", "METRICS_REPOS", "METRICS_SWARM_ARTIFACT",
                 "METRICS_SWARM_LOGINS", "NEOTOMA_BASE_URL", "NEOTOMA_PROD_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    assert kpi.main([]) == 1
    err = capsys.readouterr().err
    assert all(name in err for name in ("METRICS_NPM_PACKAGE", "METRICS_REPOS", "METRICS_SWARM_ARTIFACT",
                                        "METRICS_SWARM_LOGINS", "NEOTOMA_PROD_BASE_URL"))
    assert "install.sh" in err and "missing" in err
    monkeypatch.setenv("METRICS_NPM_PACKAGE", "secret bad package")
    monkeypatch.setenv("METRICS_REPOS", "bad/repo slug")
    assert kpi.main([]) == 1
    err = capsys.readouterr().err
    assert "invalid METRICS_NPM_PACKAGE" in err and "METRICS_REPOS" in err
    assert "secret bad package" not in err and "bad/repo slug" not in err


def test_summary_labels_previous_definition_version():
    old = row("S3p_operator_intervention_proxy", "swarm:test", "2026-12-28T00:00:00Z", 3)
    old["detail"] = {"definition_version": "1"}
    doc = kpi.summary([old], now=NOW, repos=[], package="product", swarm_artifact="swarm:test")
    assert "3 [definition v1]" in doc
    assert "not measured yet" in doc  # old meaning does not enter the current-version pool
