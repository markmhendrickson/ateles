#!/usr/bin/env python3
"""Collect five complete weeks of approved KPIs each Monday and write a private summary.

Requires METRICS_NPM_PACKAGE, METRICS_REPOS, METRICS_SWARM_ARTIFACT and
METRICS_SWARM_LOGINS from the daemon environment. Neotoma and App credentials
are supplied by the host; this file never persists them.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import statistics
import sys
import tempfile
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from execution.scripts.metrics import definitions, neotoma_io, repo_baseline, swarm_ops_baseline, weekly  # noqa: E402
from lib import github_app_token  # noqa: E402
from lib.capabilities import neotoma_http  # noqa: E402
from lib.daemon_runtime.neotoma_signed import DEFAULT_NEOTOMA_BASE_URL  # noqa: E402

SUMMARY_PATH = Path.home() / ".local/state/ateles/kpi-weekly-summary.md"
STATUS_PATH = SUMMARY_PATH.with_name("kpi-weekly-status.txt")
METRICS = ("D1_npm_downloads_weekly", "D2_github_stars", "D4_external_issues_opened",
           "D5_external_contributors", "S1_time_to_completion", "S2_dispatch_failure_rate",
           "S3p_operator_intervention_proxy", "S4_reviewed_heads_per_pr", "S5_cost_per_task")


def metric_request(method, path, body=None, **kwargs):
    """The job may write only metric records; all other Neotoma calls are reads."""
    if method == "POST" and path == "/store":
        rows = (body or {}).get("entities") or []
        if not rows or any(r.get("entity_type") not in {"metric_definition", "metric_reading"} for r in rows):
            raise PermissionError("KPI job may store metric records only")
    elif method == "POST" and path not in {"/entities/query", "/observations/query"}:
        raise PermissionError("KPI job refused a non-metric write")
    elif method != "GET" and method != "POST":
        raise PermissionError("KPI job refused a non-read method")
    assert_prod_target()
    return neotoma_io.request(method, path, body, **kwargs)


def assert_prod_target() -> None:
    approved = os.environ.get("NEOTOMA_PROD_BASE_URL", "")
    target = os.environ.get("NEOTOMA_BASE_URL", "")
    neotoma_http.base_url()  # validate the transport setting before considering credentials
    def origin(value: str) -> tuple[str, str, int]:
        parsed = urllib.parse.urlsplit(value)
        host = parsed.hostname or ""
        if (not value or value != value.strip() or parsed.scheme != "https" or
                not host or parsed.username is not None or parsed.password is not None or
                parsed.path or parsed.query or parsed.fragment or
                not host.isascii() or host.endswith(".") or "%" in parsed.netloc or
                parsed.netloc != host and parsed.netloc != f"{host}:{parsed.port or 443}"):
            raise ValueError("non-production Neotoma target")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError("non-production Neotoma target")
        if (host == "localhost" or "." not in host or host.rsplit(".", 1)[-1].isdigit() or
                any(not part or not part.replace("-", "").isalnum() for part in host.split("."))):
            raise ValueError("non-production Neotoma target")
        return parsed.scheme, host, parsed.port or 443
    if (origin(target) != origin(approved) or target != approved or
            target != DEFAULT_NEOTOMA_BASE_URL):
        raise ValueError("non-production Neotoma target")
    if production_health(target).get("environment") != "production":
        raise ValueError("non-production Neotoma identity")
    neotoma_http.bearer_token()


def production_health(target: str) -> dict:
    """Check the target's unauthenticated identity before reading any bearer."""
    req = urllib.request.Request(target + "/health", headers={"Accept": "application/json"})
    with urllib.request.build_opener(neotoma_http._NoRedirect).open(req, timeout=10) as response:
        result = json.load(response)
    return result if isinstance(result, dict) else {}


def app_fetch(repos: list[str]):
    """Mint a repository-scoped App token at call time, without changing process env."""
    api = urllib.parse.urlsplit(repo_baseline.GITHUB_API)
    def fetch(url: str, accept: str = "application/json"):
        parsed = urllib.parse.urlsplit(url)
        repo = next((r for r in repos if parsed.scheme == api.scheme and parsed.netloc == api.netloc and
                     parsed.path.startswith(f"/repos/{r}/")), None)
        token = github_app_token.installation_token(repo) if repo else ""
        return repo_baseline.http_get(url, accept, token=token)
    return fetch


def summary(readings: list[dict[str, Any]], *, now: datetime, repos: list[str],
            package: str, swarm_artifact: str,
            decision_rows: list[dict[str, Any]] | None = None) -> str:
    latest = weekly.iso(weekly.week_start(now))
    previous = weekly.iso(weekly.week_start(now) - timedelta(weeks=1))
    expected = [("D1_npm_downloads_weekly", f"npm:{package}")]
    expected += [(metric, f"github:{repo}") for repo in repos
                 for metric in ("D2_github_stars", "D4_external_issues_opened",
                                "D5_external_contributors", "S4_reviewed_heads_per_pr")]
    expected += [(metric, swarm_artifact) for metric in METRICS if metric.startswith("S") and metric != "S4_reviewed_heads_per_pr"]
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in readings:
        by_key[(row["metric_ref"], row["artifact_ref"])].append(row)
    lines = ["# Weekly KPI summary", "", f"last successful collection: {now.astimezone(timezone.utc):%Y-%m-%d} UTC", "",
             f"Last complete week ends {latest} (UTC).", "",
             "| Metric | Artifact | Last week | Previous week | Four-week pool |",
             "| --- | --- | ---: | ---: | ---: |"]
    stale = []
    for metric, artifact in expected:
        rows = by_key.get((metric, artifact), [])
        by_end = {r["window_end"]: r for r in rows if r.get("status") == "ok"}
        pool = [r for r in rows if r.get("status") == "ok" and
                ((r.get("detail") or {}).get("definition_version") or "1") == definitions.definition_version(metric) and
                weekly.parse_ts(latest) - timedelta(weeks=4) < weekly.parse_ts(r["window_end"]) <= weekly.parse_ts(latest)]
        newest = max((r["window_end"] for r in rows), default=None)
        if newest and newest < latest:
            stale.append(f"{metric} ({artifact}; newest {newest})")
        def shown(row):
            if not row:
                return "not measured yet"
            version = (row.get("detail") or {}).get("definition_version") or "1"
            label = f" [definition v{version}]" if version != definitions.definition_version(metric) else ""
            return f"{row['value']:g}{label}"
        pooled = pool_value(metric, pool)
        pool_text = f"{pooled:g} ({len(pool)}/4 weeks)" if pooled is not None else "not measured yet"
        lines.append(f"| {metric} | {artifact} | {shown(by_end.get(latest))} | "
                     f"{shown(by_end.get(previous))} | {pool_text} |")
    lines += ["", "Feeds older than the last complete week: " + (", ".join(stale) if stale else "none"), "",
              "No feed yet: repository traffic, website, newsletter, product usage, billing.", "",
              "Four-week pool uses totals for counts, weighted averages for rates and duration, and the median for S1. "
              "D5 is already a trailing 28-day count. Missing weeks are not imputed.", ""]
    decisions = [r for r in by_key.get(("S3p_operator_intervention_proxy", swarm_artifact), [])
                 if weekly.parse_ts(latest) - timedelta(weeks=5) < weekly.parse_ts(r["window_end"]) <= weekly.parse_ts(latest)]
    missing = sum((r.get("detail") or {}).get("missing_answered_at", 0) for r in decisions)
    lines.append("Decision requests answered or closed without answered_at in five-week read: " +
                 (str(missing) if decision_rows is not None else "not measured yet"))
    lines.append("Requests without a recorded answer time: " +
                 (f"{swarm_ops_baseline.untimed_decision_quality_count(decision_rows)}, all history "
                  "(no usable request date)"
                  if decision_rows is not None else "not measured yet"))
    lines.append("")
    return "\n".join(lines)


def pool_value(metric: str, rows: list[dict]) -> float | None:
    if not rows:
        return None
    if metric == "D5_external_contributors":
        return max(rows, key=lambda r: r["window_end"])["value"]
    if metric == "S1_time_to_completion":
        return statistics.median(r["value"] for r in rows)
    weights = {"S2_dispatch_failure_rate": "completed_dispatches",
               "S4_reviewed_heads_per_pr": "reviewed_prs",
               "S5_cost_per_task": "timed_dispatches"}
    if metric in weights:
        key = weights[metric]
        weighted = [(r["value"], (r.get("detail") or {}).get(key)) for r in rows]
        if any(not isinstance(n, (int, float)) or n <= 0 for _, n in weighted):
            return None
        return sum(v * n for v, n in weighted) / sum(n for _, n in weighted)
    return sum(r["value"] for r in rows)


def write_summary(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path.parent, 0o700)
    fd, temp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(content)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def failure_guidance(exc: Exception) -> tuple[str, str]:
    message = str(exc).lower()
    if isinstance(exc, neotoma_io.ReadLimitError):
        return "capacity", "inspect the bounded Neotoma read and its page limit"
    if "read-back" in message:
        return "read-back", "inspect Neotoma read-back and retry after the store is healthy"
    if "decision feed unavailable" in message:
        return "source availability", "rerun the decision feed fetch after checking Neotoma availability"
    if isinstance(exc, neotoma_http.NeotomaConfigError) and "token" in message:
        return "credentials", "repair the host's materialized credentials and retry"
    if isinstance(exc, (ValueError, neotoma_http.NeotomaConfigError)):
        return "configuration", "check the KPI targets and production identity configuration"
    return "source availability", "check the source service and rerun collection"


def report_failure(exc: Exception, *, now: datetime, status_path: Path | None = None) -> None:
    category, recovery = failure_guidance(exc)
    print(f"KPI weekly run failed: {category}; {recovery}", file=sys.stderr)
    try:
        write_summary(status_path or STATUS_PATH,
                      f"last run failed: {now.astimezone(timezone.utc):%Y-%m-%d} UTC, {category}\n")
    except OSError:
        print("KPI weekly status unavailable: inspect the private status directory before relying on "
              "the previous summary", file=sys.stderr)


def run(*, now: datetime, package: str, repos: list[str], swarm_artifact: str,
        swarm_logins: set[str], cache_dir: Path, summary_path: Path = SUMMARY_PATH,
        status_path: Path | None = None) -> None:
    status_path = status_path or summary_path.with_name("kpi-weekly-status.txt")
    if not package or not repos or not swarm_artifact or not swarm_logins:
        raise ValueError("npm package, repos, swarm artifact and swarm logins are required")
    assert_prod_target()
    repo_baseline.validate_targets(package, repos)
    cutoff = weekly.week_start(now) - timedelta(weeks=5)
    fetch = app_fetch(repos)
    swarm_ops_baseline.fetch_weekly_sources(cache_dir, cutoff, repos=repos, fetch=fetch,
                                            requester=metric_request)
    cache = swarm_ops_baseline.load_cache(cache_dir)
    ops = swarm_ops_baseline.build_readings(
        subprocess_rows=cache["subprocess"], task_rows=cache["tasks"],
        checkpoint_rows=cache["checkpoints"], shape_rows=cache["shape_checks"],
        decision_rows=cache["decisions"], review_prs=cache["reviews"], now=now,
        swarm_artifact=swarm_artifact, fetched_at=swarm_ops_baseline.stream_fetched_at(cache_dir),
        first_week=cutoff)
    repo = repo_baseline.collect(package=package, repos=repos, weeks=5,
                                 swarm_logins=swarm_logins, now=now, fetch=fetch, lag_days=0)
    all_readings = [r for r in repo + ops if r["metric_ref"] in METRICS and
                    weekly.parse_ts(r["window_end"]) > cutoff]
    if not all_readings:
        raise RuntimeError("no complete KPI readings; refusing an empty run")
    # Update the two corrected definitions without resetting operator ratification or weights.
    existing = {neotoma_io.snapshot_fields(r).get("metric_id"): neotoma_io.snapshot_fields(r)
                for r in neotoma_io.query_all("metric_definition", requester=metric_request)}
    records = [r for r in definitions.build_definitions()
               if r["metric_id"] in {"S3p_operator_intervention_proxy", "S4_reviewed_heads_per_pr"}]
    for record in records:
        prior = existing.get(record["metric_id"]) or {}
        for field in ("status", "strategy_weight", "default_for_kinds"):
            if field in prior:
                record[field] = prior[field]
    problems = neotoma_io.store_and_verify(records, "kpi-weekly-definitions", "metric_id",
                                           requester=metric_request)
    if problems:
        raise RuntimeError(f"definition read-back failed ({len(problems)} problems)")
    problems = neotoma_io.store_and_verify(all_readings, "kpi-weekly-readings", "reading_key",
                                           requester=metric_request)
    if problems:
        raise RuntimeError(f"reading read-back failed ({len(problems)} problems)")
    write_summary(summary_path, summary(all_readings, now=now, repos=repos,
                                        package=package, swarm_artifact=swarm_artifact,
                                        decision_rows=cache["decisions"]))
    write_summary(status_path, f"last run succeeded: {now.astimezone(timezone.utc):%Y-%m-%d} UTC\n")


def main(argv: list[str] | None = None) -> int:
    import lib.daemon_runtime  # noqa: F401 - loads the host's materialized environment
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--npm-package", default=os.environ.get("METRICS_NPM_PACKAGE", ""))
    parser.add_argument("--repo", action="append")
    parser.add_argument("--swarm-artifact", default=os.environ.get("METRICS_SWARM_ARTIFACT", ""))
    parser.add_argument("--swarm-login", action="append")
    parser.add_argument("--cache-dir", type=Path, default=neotoma_io.default_cache_dir())
    args = parser.parse_args(argv)
    repos = args.repo or repo_baseline.env_list("METRICS_REPOS")
    logins = {x.lower() for x in (args.swarm_login or repo_baseline.env_list("METRICS_SWARM_LOGINS"))}
    missing = [name for name, value in (("METRICS_NPM_PACKAGE", args.npm_package),
               ("METRICS_REPOS", repos), ("METRICS_SWARM_ARTIFACT", args.swarm_artifact),
               ("METRICS_SWARM_LOGINS", logins),
               ("NEOTOMA_PROD_BASE_URL", os.environ.get("NEOTOMA_PROD_BASE_URL")),
               ("NEOTOMA_BASE_URL", os.environ.get("NEOTOMA_BASE_URL"))) if not value]
    invalid = []
    if args.npm_package and not repo_baseline.PACKAGE_RE.fullmatch(args.npm_package):
        invalid.append("METRICS_NPM_PACKAGE (npm package format)")
    if repos and any(not repo_baseline.REPO_RE.fullmatch(repo) for repo in repos):
        invalid.append("METRICS_REPOS (owner/repository format)")
    if logins and any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*(?:\[bot\])?", login)
                      for login in logins):
        invalid.append("METRICS_SWARM_LOGINS (GitHub login format)")
    if missing or invalid:
        print("KPI weekly configuration failed: " +
              ("missing " + ", ".join(missing) + "; " if missing else "") +
              ("invalid " + ", ".join(invalid) + "; " if invalid else "") +
              "update the host's materialized daemon environment as described in "
              "execution/daemons/kpi-weekly/install.sh", file=sys.stderr)
        report_failure(ValueError("configuration"), now=datetime.now(timezone.utc))
        return 1
    try:
        assert_prod_target()
    except Exception as exc:  # noqa: BLE001 - never include untrusted response text
        report_failure(exc, now=datetime.now(timezone.utc))
        return 1
    try:
        run(now=datetime.now(timezone.utc), package=args.npm_package, repos=repos,
            swarm_artifact=args.swarm_artifact, swarm_logins=logins, cache_dir=args.cache_dir)
    except Exception as exc:  # noqa: BLE001 - report type only, never a response or credential
        report_failure(exc, now=datetime.now(timezone.utc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
