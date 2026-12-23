"""Tests for the review-comment upsert logic (in-place update instead of one
comment per push, per reviewer). Loads loxia_review as a module and stubs
urlopen so no network or env config is required."""

import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import loxia_review as lx


@pytest.fixture(autouse=True)
def _pr_identity(monkeypatch):
    """The workflow always names the PR; the private-review lookup needs it."""
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "REPO", "owner/repo")


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def _resp(payload):
    return _FakeResp(json.dumps(payload).encode())


def test_marker_is_per_reviewer():
    # Each reviewer's marker matches its own `## {display} Review {emoji}`
    # heading so they never collide on a multi-reviewer PR.
    assert lx.review_comment_marker(lx.LOXIA) == "## Loxia Review 🪶"
    markers = {lx.review_comment_marker(r) for r in lx.DOMAIN_REVIEWERS.values()}
    markers.add(lx.review_comment_marker(lx.LOXIA))
    assert len(markers) == len(lx.DOMAIN_REVIEWERS) + 1  # all distinct


def test_find_existing_returns_latest_matching_marker(monkeypatch):
    loxia = lx.review_comment_marker(lx.LOXIA)
    comments = [
        {"id": 1, "body": "unrelated comment"},
        {"id": 2, "body": f"{loxia}\n\nVerdict: COMMENT"},
        {"id": 3, "body": "## Monedula Review 🪙\n\nVerdict: APPROVE"},
        {"id": 4, "body": f"{loxia}\n\nVerdict: REQUEST_CHANGES"},
    ]
    monkeypatch.setattr(lx, "GITHUB_TOKEN", "t")
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "REPO", "owner/repo")
    monkeypatch.setattr(lx.urllib.request, "urlopen", lambda *a, **k: _resp(comments))
    # Loxia matches only its own comments, ignores Monedula's.
    assert lx.find_existing_review_comment(loxia) == 4


def test_find_existing_none_when_marker_absent(monkeypatch):
    comments = [{"id": 1, "body": "## Loxia Review 🪶 — old"}]
    monkeypatch.setattr(lx, "GITHUB_TOKEN", "t")
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "REPO", "owner/repo")
    monkeypatch.setattr(lx.urllib.request, "urlopen", lambda *a, **k: _resp(comments))
    assert lx.find_existing_review_comment("## Monedula Review 🪙") is None


def test_post_preserves_existing_review(monkeypatch):
    captured = {}

    def fake_urlopen(req, *a, **k):
        captured["method"] = req.get_method()
        captured["url"] = req.full_url
        return _resp({"html_url": "https://example/c"})

    monkeypatch.setattr(lx, "GITHUB_TOKEN", "t")
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "REPO", "owner/repo")
    monkeypatch.setattr(lx, "find_existing_review_comment", lambda m: 4242)
    monkeypatch.setattr(lx.urllib.request, "urlopen", fake_urlopen)

    lx.post_github_comment("body", marker="## Loxia Review 🪶")

    assert captured["method"] == "POST"
    assert captured["url"].endswith("/issues/87/comments")


def test_post_creates_when_no_existing(monkeypatch):
    captured = {}

    def fake_urlopen(req, *a, **k):
        captured["method"] = req.get_method()
        captured["url"] = req.full_url
        return _resp({"html_url": "https://example/c"})

    monkeypatch.setattr(lx, "GITHUB_TOKEN", "t")
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "REPO", "owner/repo")
    monkeypatch.setattr(lx, "find_existing_review_comment", lambda m: None)
    monkeypatch.setattr(lx.urllib.request, "urlopen", fake_urlopen)

    lx.post_github_comment("body", marker="## Loxia Review 🪶")

    assert captured["method"] == "POST"
    assert captured["url"].endswith("/issues/87/comments")


def test_post_without_marker_always_creates(monkeypatch):
    # Backward-compatible: no marker → no lookup, always POST.
    captured = {}

    def fake_urlopen(req, *a, **k):
        captured["method"] = req.get_method()
        return _resp({"html_url": "https://example/c"})

    monkeypatch.setattr(lx, "GITHUB_TOKEN", "t")
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "REPO", "owner/repo")
    monkeypatch.setattr(lx.urllib.request, "urlopen", fake_urlopen)

    lx.post_github_comment("body")
    assert captured["method"] == "POST"


# ── Review-failure handling (no false-green) ────────────────────────────────


def test_run_reviewer_returns_false_and_posts_failure_on_error(monkeypatch):
    # On a failed review: returns False (so main() exits non-zero) AND posts a
    # clearly-marked failure comment (so the PR shows the reviewer is broken).
    posted = {}
    monkeypatch.setattr(lx, "DRY_RUN", False)
    monkeypatch.setattr(lx, "HEAD_SHA", "abcdef123456")

    def boom(_prompt, **kwargs):
        raise lx.ReviewError("Claude API HTTP 400 — credit too low")

    monkeypatch.setattr(lx, "call_review", boom)
    monkeypatch.setattr(
        lx, "post_github_comment",
        lambda body, marker=None: posted.update(body=body, marker=marker),
    )

    outcome = lx.run_reviewer(lx.LOXIA, "diff", ["f.py"])
    assert outcome is lx.ReviewOutcome.FAILED
    assert "Review could not run" in posted["body"]
    assert "NOT an approval" in posted["body"]


def test_run_reviewer_returns_true_on_success(monkeypatch):
    monkeypatch.setattr(lx, "DRY_RUN", True)  # skip posting
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "REPO", "owner/repo")
    monkeypatch.setattr(lx, "call_review", lambda _p, **kw: "## Loxia Review 🪶\nVerdict: APPROVE")
    assert lx.run_reviewer(lx.LOXIA, "diff", ["f.py"]) is lx.ReviewOutcome.REVIEWED


def test_call_review_preserves_requested_role(monkeypatch):
    import types
    calls = []
    async def run(**kwargs):
        calls.append(kwargs)
        return types.SimpleNamespace(ok=True, stdout="Verdict: APPROVE", provider="codex", attempted_providers=("claude", "codex"))
    monkeypatch.setitem(sys.modules, "skill_runner", types.SimpleNamespace(run_review_prompt=run))
    assert lx.call_review("role-specific input", role="monedula") == "Verdict: APPROVE"
    assert calls == [{"role":"monedula", "prompt":"role-specific input", "pr": f"{lx.REPO}#{lx.PR_NUMBER}"}]


def test_main_sets_process_caller_before_review(monkeypatch, capsys):
    daemon_dir = Path(__file__).resolve().parents[1] / "daemons" / "apis"
    monkeypatch.syspath_prepend(str(daemon_dir))
    import model_tiering

    monkeypatch.setenv("GITHUB_RUN_ID", "321")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setattr(model_tiering, "_PROCESS_CALLER", (None, None))
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "REPO", "owner/repo")
    monkeypatch.setattr(lx, "get_pr_diff", lambda: "diff")
    monkeypatch.setattr(lx, "get_changed_files", lambda: ["f.py"])
    monkeypatch.setattr(lx, "select_reviewers", lambda files: [lx.LOXIA])
    seen = []

    def call_review(prompt, *, role):
        seen.append(model_tiering.current_attribution().as_fields())
        return "Verdict: APPROVE"

    def reviewer(reviewer, diff, changed_files):
        lx.call_review("review input", role=reviewer.skill)
        return lx.ReviewOutcome.REVIEWED

    monkeypatch.setattr(lx, "call_review", call_review)
    monkeypatch.setattr(lx, "run_reviewer", reviewer)
    lx.main()
    assert seen[0]["caller_kind"] == "daemon"
    assert seen[0]["caller"] == "loxia owner/repo#87 run 321/2"


def test_workflow_shaped_loxia_main_attributes_both_rows_and_alert(monkeypatch, tmp_path):
    """The workflow's run and PR environment reaches real ledger writes."""
    import asyncio
    from datetime import datetime, timedelta, timezone

    daemon_dir = Path(__file__).resolve().parents[1] / "daemons" / "apis"
    monkeypatch.syspath_prepend(str(daemon_dir))
    import model_tiering
    import skill_runner
    import usage_alerts

    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("APIS_TIER_LEDGER_FILE", str(ledger))
    monkeypatch.setenv("GITHUB_RUN_ID", "321")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    monkeypatch.setenv("APIS_REVIEW_MODELS", '{"codex":"qualified-model"}')
    monkeypatch.setattr(model_tiering, "_PROCESS_CALLER", (None, None))
    monkeypatch.setattr(lx, "REPO", "owner/repo")
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "DRY_RUN", True)
    monkeypatch.setattr(lx, "get_pr_diff", lambda: "diff")
    monkeypatch.setattr(lx, "get_changed_files", lambda: ["f.py"])
    monkeypatch.setattr(lx, "select_reviewers", lambda _: [lx.LOXIA])
    monkeypatch.setattr(skill_runner, "_provider_binaries", lambda: {"codex": "fake-codex"})
    monkeypatch.setattr(usage_alerts, "schedule_dispatch_check", lambda *a, **k: None)

    async def one_attempt(skill, attempt, **kwargs):
        return await attempt("codex")

    async def no_event(**kwargs):
        return None

    class Process:
        returncode = 0

        async def communicate(self, input=None):
            return b"Verdict: APPROVE", b"tokens used: 12"

    async def spawn(*cmd, **kwargs):
        return Process()

    monkeypatch.setattr(skill_runner, "_run_provider_attempts", one_attempt)
    monkeypatch.setattr(skill_runner, "_emit_harness_event", no_event)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    lx.main()
    rows = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert [row["event"] for row in rows] == ["dispatch", "usage"]
    assert all(row["caller_kind"] == "daemon" for row in rows)
    assert all(row["caller"] == "loxia owner/repo#87 run 321/2" for row in rows)
    assert all(row["pr"] == "owner/repo#87" for row in rows)
    callers = model_tiering.top_callers(
        since=datetime.now(timezone.utc) - timedelta(hours=1), provider="codex", limit=3,
    )
    message = usage_alerts.build_message(
        provider="codex", window="weekly", used_percent=75,
        thresholds=[50, 75], resets_at=None, callers=callers, span_known=True,
    )
    assert "loxia owner/repo#87 run 321/2" in message


def test_capacity_failure_does_not_publish_review(monkeypatch):
    import types
    async def run(**kwargs):
        return types.SimpleNamespace(ok=False, stdout="", error="no qualified capacity", provider="", attempted_providers=())
    monkeypatch.setitem(sys.modules, "skill_runner", types.SimpleNamespace(run_review_prompt=run))
    with pytest.raises(lx.ReviewError, match="no qualified capacity"):
        lx.call_review("input", role="loxia")


# ── Usage-gate refusal: reported, not failed (never an approval) ────────────


def _skill_runner_returning(monkeypatch, **fields):
    import types

    base = dict(ok=False, stdout="", error="", provider="", attempted_providers=(), cooled_until="")
    base.update(fields)

    async def run(**kwargs):
        return types.SimpleNamespace(**base)

    monkeypatch.setitem(sys.modules, "skill_runner", types.SimpleNamespace(run_review_prompt=run))


def _run_main(monkeypatch, capsys):
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "get_pr_diff", lambda: "diff")
    monkeypatch.setattr(lx, "get_changed_files", lambda: ["f.py"])
    monkeypatch.setattr(lx, "select_reviewers", lambda _f: [lx.LOXIA])
    code = 0
    try:
        lx.main()
    except SystemExit as exc:
        code = exc.code
    return code, capsys.readouterr()


def test_usage_gate_refusal_posts_comment_and_does_not_fail(monkeypatch, capsys):
    # The dispatcher's usage-gate refusal: nothing ran, cooled_until set.
    _skill_runner_returning(
        monkeypatch,
        error="frontier dispatch refused by the usage gate (claude: stale); retry after 22:00",
        cooled_until="2026-11-05T22:00:00+01:00",
    )
    posted = []
    filed = []
    monkeypatch.setattr(lx, "DRY_RUN", False)
    monkeypatch.setattr(lx, "HEAD_SHA", "abcdef123456")
    monkeypatch.setattr(lx, "post_github_comment", lambda body, marker=None: posted.append(body))
    monkeypatch.setattr(lx, "file_neotoma_issue", lambda **kw: filed.append(kw))

    assert lx.run_reviewer(lx.LOXIA, "diff", ["f.py"]) is lx.ReviewOutcome.NOT_RUN_CAPACITY
    out = capsys.readouterr().out
    assert "::warning " in out and "not an approval" in out

    posted.clear()
    code, captured = _run_main(monkeypatch, capsys)
    assert code == 0  # the job does not fail on the refusal
    body = posted[0]
    assert "Review could not run" in body
    assert "usage gate" in body  # the reason is shown
    assert "NOT an approval" in body
    assert "The check fails" not in body
    assert "Verdict" not in body  # no verdict of any kind is emitted
    assert filed == []
    assert "::warning " in captured.out


def test_other_review_error_still_fails(monkeypatch, capsys):
    # A provider failure after dispatch carries no cooled_until: still fails.
    _skill_runner_returning(monkeypatch, error="review timed out after 180s", provider="claude")
    posted = []
    monkeypatch.setattr(lx, "DRY_RUN", False)
    monkeypatch.setattr(lx, "post_github_comment", lambda body, marker=None: posted.append(body))
    code, captured = _run_main(monkeypatch, capsys)
    assert code == 1
    assert "The check fails" in posted[0]
    assert "::warning " not in captured.out


def test_capacity_refusal_requires_typed_field_not_text(monkeypatch):
    # Text that looks like a refusal but without cooled_until is a plain error.
    _skill_runner_returning(monkeypatch, error="frontier dispatch refused by the usage gate")
    with pytest.raises(lx.ReviewError) as info:
        lx.call_review("input", role="loxia")
    assert not isinstance(info.value, lx.ReviewCapacityRefused)


def test_request_changes_outcome_unchanged(monkeypatch, capsys):
    # A completed REQUEST_CHANGES review takes the reviewed path exactly as
    # before: verdict posted, Neotoma issue filed, no refusal warning.
    _skill_runner_returning(
        monkeypatch, ok=True, stdout="## Loxia Review 🪶\nVerdict: REQUEST_CHANGES", provider="codex",
    )
    posted, filed = [], []
    monkeypatch.setattr(lx, "DRY_RUN", False)
    monkeypatch.setattr(lx, "post_github_comment", lambda body, marker=None: posted.append(body))
    monkeypatch.setattr(lx, "file_neotoma_issue", lambda **kw: filed.append(kw))
    assert lx.run_reviewer(lx.LOXIA, "diff", ["f.py"]) is lx.ReviewOutcome.REVIEWED
    assert "REQUEST_CHANGES" in posted[0]
    assert len(filed) == 1
    assert "::warning " not in capsys.readouterr().out


# ── cooled_until alone is not proof nothing ran ─────────────────────────────


def test_attempted_provider_failure_with_cooling_still_fails(monkeypatch, capsys):
    # A provider was launched and failed, and the pool was then cooled, so
    # cooled_until is set. Something ran: this must fail the job, not warn.
    _skill_runner_returning(
        monkeypatch,
        error="all eligible subscription-backed harness providers were exhausted after attempts: claude",
        provider="claude",
        attempted_providers=("claude",),
        cooled_until="2026-11-05T22:00:00+01:00",
    )
    posted = []
    monkeypatch.setattr(lx, "DRY_RUN", False)
    monkeypatch.setattr(lx, "post_github_comment", lambda body, marker=None: posted.append(body))
    code, captured = _run_main(monkeypatch, capsys)
    assert code == 1
    assert "Review could not run" in posted[0]
    assert "The check fails" in posted[0]
    assert "::warning " not in captured.out


def test_main_capacity_refusal_exit_zero_warning_comment_no_approval(monkeypatch, capsys):
    _skill_runner_returning(
        monkeypatch, error="usage gate refused", cooled_until="2026-11-05T22:00:00+01:00",
    )
    posted, filed = [], []
    monkeypatch.setattr(lx, "DRY_RUN", False)
    monkeypatch.setattr(lx, "post_github_comment", lambda body, marker=None: posted.append(body))
    monkeypatch.setattr(lx, "file_neotoma_issue", lambda **kw: filed.append(kw))
    code, captured = _run_main(monkeypatch, capsys)
    assert code == 0
    assert "::warning " in captured.out
    assert len(posted) == 1
    body = posted[0]
    assert "NOT an approval" in body
    assert "opportunity, not proof of recovery" in body
    assert "credentials" in body and "waiting alone will not fix" in body
    assert "APPROVE" not in body
    assert filed == []


def test_main_completed_request_changes_posts_review_and_exits_zero(monkeypatch, capsys):
    # Pins current behaviour: a completed REQUEST_CHANGES review is posted and
    # filed but does NOT fail the job. Only a review that could not run does.
    _skill_runner_returning(
        monkeypatch, ok=True, stdout="## Loxia Review 🪶\nVerdict: REQUEST_CHANGES",
        provider="codex", attempted_providers=("codex",),
    )
    posted, filed = [], []
    monkeypatch.setattr(lx, "DRY_RUN", False)
    monkeypatch.setattr(lx, "post_github_comment", lambda body, marker=None: posted.append(body))
    monkeypatch.setattr(lx, "file_neotoma_issue", lambda **kw: filed.append(kw))
    code, captured = _run_main(monkeypatch, capsys)
    assert code == 0
    assert "REQUEST_CHANGES" in posted[0]
    assert len(filed) == 1
    assert "::warning " not in captured.out


# ── The real producer: skill_runner's attempt path, provider launches stubbed ─


def _daemon_modules():
    daemon_dir = str(Path(lx.__file__).resolve().parents[1] / "daemons" / "apis")
    if daemon_dir not in sys.path:
        sys.path.insert(0, daemon_dir)
    import harness_router
    import skill_runner

    return skill_runner, harness_router


def _producer_result(monkeypatch, *, candidates, gates, attempt):
    """Drive the real skill_runner._run_provider_attempts, stubbing only the
    selection inputs and the provider launch, and return its SkillResult."""
    import asyncio
    import time as _time

    sr, _hr = _daemon_modules()
    cooled = {}
    monkeypatch.setattr(sr, "_refresh_usage_snapshot", lambda b: None)
    monkeypatch.setattr(sr, "provider_candidates", lambda *a, **k: list(candidates))
    monkeypatch.setattr(sr, "usage_gate_refusals_all", lambda *a, **k: gates)
    monkeypatch.setattr(sr, "provider_exclusion_reasons", lambda *a, **k: {})
    monkeypatch.setattr(sr, "cooled_until_all", lambda *a, **k: dict(cooled))
    monkeypatch.setattr(sr, "cooling_providers", lambda *a, **k: set(cooled))
    monkeypatch.setattr(sr, "notify_dispatch_failure", lambda *a, **k: None)

    def fake_cool(provider, *a, **k):
        cooled[provider] = {"until": _time.time() + 3600, "reason": "session limit"}

    monkeypatch.setattr(sr, "cool_down", fake_cool)
    monkeypatch.setattr(
        sr, "_cool_after_capacity_failure",
        lambda p, r, *, model_fallback=False: fake_cool(p),
    )  # fmt: skip
    return asyncio.run(
        sr._run_provider_attempts(
            "loxia", attempt, binaries={"claude": "/bin/claude"}, role="loxia", retry_safe=True,
        )
    )


def _through_call_review(monkeypatch, result):
    import types

    async def run(**kwargs):
        return result

    monkeypatch.setitem(sys.modules, "skill_runner", types.SimpleNamespace(run_review_prompt=run))
    return lx.call_review("input", role="loxia")


def test_real_producer_usage_gate_refusal_has_no_attempts_and_is_capacity_refusal(monkeypatch):
    import time as _time

    _sr, hr = _daemon_modules()

    async def never(selected, **kw):  # pragma: no cover
        raise AssertionError("provider launched despite a pre-launch refusal")

    # Unknown capacity (stale reading) is a usage-gate refusal too.
    gate = hr.UsageGate(
        provider="claude", allowed=False, code="stale",
        message="usage reading unknown (stale); capacity cannot be established",
        returns_at=_time.time() + 3600,
    )
    result = _producer_result(monkeypatch, candidates=[], gates={"claude": gate}, attempt=never)
    assert not result.ok
    assert result.cooled_until
    assert tuple(result.attempted_providers) == ()
    with pytest.raises(lx.ReviewCapacityRefused):
        _through_call_review(monkeypatch, result)


def test_real_producer_launched_capacity_failure_has_attempts_and_is_plain_failure(monkeypatch):
    sr, _hr = _daemon_modules()

    async def attempt(selected, **kw):
        return sr.SkillResult(
            "loxia", False, 1, "", "You've hit your usage limit. Try again later.",
            error="usage limit reached", provider=selected,
        )

    result = _producer_result(monkeypatch, candidates=["claude"], gates=None, attempt=attempt)
    assert not result.ok
    assert result.cooled_until, "the producer sets cooled_until after cooling the pool"
    assert tuple(result.attempted_providers) == ("claude",)
    with pytest.raises(lx.ReviewError) as info:
        _through_call_review(monkeypatch, result)
    assert not isinstance(info.value, lx.ReviewCapacityRefused)


def test_diff_reads_pr_head_ref_without_touching_worktree(tmp_path, monkeypatch):
    """The working tree is the trusted base; the PR is read only as a ref."""
    import subprocess

    def run(*args):
        subprocess.run(args, cwd=tmp_path, check=True, capture_output=True)

    run("git", "init", "-q", "-b", "main")
    run("git", "config", "user.email", "t@example.invalid")
    run("git", "config", "user.name", "t")
    run("git", "config", "commit.gpgsign", "false")
    (tmp_path / "a.txt").write_text("base\n")
    run("git", "add", "a.txt")
    run("git", "commit", "-q", "-m", "base")
    run("git", "update-ref", "refs/remotes/origin/main", "HEAD")
    run("git", "checkout", "-q", "-b", "pr")
    (tmp_path / "a.txt").write_text("changed\n")
    (tmp_path / "b.txt").write_text("new\n")
    run("git", "add", "-A")
    run("git", "commit", "-q", "-m", "pr")
    run("git", "update-ref", "refs/loxia/pr-head", "HEAD")
    run("git", "checkout", "-q", "main")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(lx, "HEAD_REF", "refs/loxia/pr-head")
    assert sorted(lx.get_changed_files()) == ["a.txt", "b.txt"]
    assert "+changed" in lx.get_pr_diff()
    assert (tmp_path / "a.txt").read_text() == "base\n"


# ── Private review: only a PUBLIC answer publishes review text ──────────────

_PRIVATE_REVIEW_TEXT = "## Loxia Review 🪶\nVerdict: REQUEST_CHANGES\n- reviewer-finding-marker-4f9c2a71 in lib/hidden_path.py"


PRIVATE_REVIEW_INDEX_ROW = {"entity_id": "ent_index", "entity_type": "private_review_flag", "snapshot": {"flag_key": "private_review_flag_index", "index_marker": True, "schema_version": "1.0"}}

def _flag_lookup(*, flagged=False, error=False):
    def request(method, path, body=None, **_kw):
        assert (method, path) == ("POST", "/entities/query")
        if error:
            raise TimeoutError("lookup timed out")
        rows = [{"entity_id": "ent_flag", "snapshot": {"repository": "owner/repo", "pr_number": 87,
                              "flag_key": "owner/repo#87", "status": "active", "schema_version": "1.0"}}] if flagged else []
        return {"entities": [PRIVATE_REVIEW_INDEX_ROW, *rows], "total": len(rows) + 1}

    return request


def _run_with_flag(monkeypatch, capsys, **flag):
    from lib.daemon_runtime import private_review

    monkeypatch.setattr(private_review, "_default_request", _flag_lookup(**flag))
    monkeypatch.setattr(lx, "DRY_RUN", False)
    monkeypatch.setattr(lx, "PR_NUMBER", "87")
    monkeypatch.setattr(lx, "REPO", "owner/repo")
    monkeypatch.setattr(lx, "HEAD_SHA", "abcdef123456")
    monkeypatch.setattr(lx, "call_review", lambda _p, **kw: _PRIVATE_REVIEW_TEXT)
    posted, filed = [], []
    monkeypatch.setattr(lx, "post_github_comment", lambda body, marker=None: posted.append(body))
    monkeypatch.setattr(lx, "file_neotoma_issue", lambda **kw: filed.append(kw))
    outcome = lx.run_reviewer(lx.LOXIA, "diff", ["f.py"])
    return outcome, posted, filed, capsys.readouterr().out


def test_public_pr_posts_the_full_review(monkeypatch, capsys):
    outcome, posted, filed, out = _run_with_flag(monkeypatch, capsys)
    assert outcome is lx.ReviewOutcome.REVIEWED
    assert posted == [_PRIVATE_REVIEW_TEXT]
    assert "reviewer-finding-marker-4f9c2a71" in out
    assert filed


@pytest.mark.parametrize("flag,expected", [
    ({"flagged": True}, "REVIEWED"),
    ({"error": True}, "FAILED"),
])
def test_private_or_unknown_pr_publishes_no_review_text(monkeypatch, capsys, flag, expected):
    outcome, posted, filed, out = _run_with_flag(monkeypatch, capsys, **flag)
    assert outcome is getattr(lx.ReviewOutcome, expected)
    assert posted == []  # no comment at all, so no reviewer text in any body
    assert "reviewer-finding-marker-4f9c2a71" not in out and "hidden_path" not in out
    # The full text goes only to the private Neotoma record, and only when flagged.
    assert bool(filed) is bool(flag.get("flagged"))


@pytest.mark.parametrize("second,expected", [
    ({"flagged": True}, "REVIEWED"),
    ({"error": True}, "FAILED"),
])
def test_flag_change_after_the_first_read_withholds_the_comment(
    monkeypatch, capsys, second, expected,
):
    """The answer is read again at the comment write: a flag added (or a
    lookup that fails) after the first read posts nothing."""
    from lib.daemon_runtime import private_review

    first, later = _flag_lookup(), _flag_lookup(**second)
    reads = []

    def request(*a, **k):
        reads.append(1)
        return (first if len(reads) == 1 else later)(*a, **k)

    outcome, posted, _filed, _out = _run_with_flag(monkeypatch, capsys)
    assert posted  # unchanged PUBLIC posts
    monkeypatch.setattr(lx, "post_github_comment", lambda body, marker=None: posted.append(body))
    posted.clear()
    monkeypatch.setattr(private_review, "_default_request", request)
    outcome = lx.run_reviewer(lx.LOXIA, "diff", ["f.py"])
    assert len(reads) == 2
    assert posted == []
    assert outcome is getattr(lx.ReviewOutcome, expected)
