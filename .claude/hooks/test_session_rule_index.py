#!/usr/bin/env python3
"""Tests for session_rule_index.py (ateles#1261).

Runs the hook as a REAL subprocess (matching this directory's convention in
test_git_stash_guard.py / test_gh_identity_guard.py) rather than importing
it, for two reasons specific to this hook: (1) the coordinator's scope
addition requires proving cwd-independence, which only a real subprocess
with a different `cwd` can demonstrate — an in-process import always runs
with pytest's own cwd and would pass vacuously if the hook secretly depended
on it; (2) the `__main__` fail-open guard (the bare `except Exception:
sys.exit(0)` at the bottom of the file) only executes on a real process
run, not on an imported `main()` call.

A minimal `http.server` stands in for Neotoma so these tests hit a real
socket (proving the hook's actual HTTP path, not a monkeypatched stub) while
staying fully offline and deterministic.

Cases:
  1. Happy path, cwd INSIDE the repo — sanity baseline.
  2. Happy path, cwd OUTSIDE the repo entirely (a bare tmp dir with no
     .git) — the coordinator's required cwd-independence proof: the hook
     still renders the full index because it resolves `lib/` from
     `Path(__file__)`, never from cwd or CLAUDE_PROJECT_DIR.
  3. Unreachable Neotoma (NEOTOMA_BASE_URL pointed at a closed port) — one
     stderr line, stdout carries the fail-open notice, exit 0.
  3b. A 302 from Neotoma to another host is refused: the other host never
      receives a request (so never the bearer token), and the hook falls open.
  4. Preamble-first ordering survives the actual subprocess/JSON round trip.
"""

from __future__ import annotations

import http.server
import json
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

HOOK = str(Path(__file__).with_name("session_rule_index.py"))
REINJECT_HOOK = str(Path(__file__).with_name("reinject_working_method.py"))
REPO_ROOT = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(REPO_ROOT))

import session_rule_index as rule_index_hook  # noqa: E402
from lib.daemon_runtime.policy_skill_renderer import (  # noqa: E402
    render_index_text_with_ids,
    render_skills,
)

DECISION_POLICY_ID = "ent_985436c69e2170aeba3287de"
DECISION_POLICY_TRIGGER = (
    "replying to the operator or a decision is new or changed; except zero "
    "open decisions and unchanged background or PR notifications"
)
DECISION_POLICY_ACTION = (
    "restate every open decision in full; otherwise omit the decision list "
    "and count line"
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _row(
    entity_id,
    rule="Do the thing.",
    applies_when="",
    scope="global",
    agent_sub="",
    status="active",
    domain="test",
    title="",
):
    return {
        "entity_id": entity_id,
        "snapshot": {
            "rule": rule,
            "applies_when": applies_when,
            "scope": scope,
            "agent_sub": agent_sub,
            "status": status,
            "domain": domain,
            "rule_kind": "mandatory",
            "title": title,
        },
    }


class _FakeNeotomaHandler(http.server.BaseHTTPRequestHandler):
    rows: list[dict] = []

    def do_POST(self):  # noqa: N802 — stdlib method name
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)  # drain body, unused
        body = json.dumps({"entities": self.rows}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # noqa: A003 — silence test output
        pass


@pytest.fixture
def fake_neotoma():
    """Start a throwaway HTTP server that answers /entities/query with a
    fixed corpus; yields its base_url. Torn down after the test.
    """
    handler = type("Handler", (_FakeNeotomaHandler,), {"rows": []})
    port = _free_port()
    server = http.server.HTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", handler
    finally:
        server.shutdown()
        thread.join(timeout=5)


def _run(cwd: Path, base_url: str | None = None, extra_env: dict | None = None):
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "ATELES_POLICY_CACHE_TTL_S": "0"}
    # Never the production URL the hook falls back to: a local port nothing
    # listens on refuses at once instead of spending the timeout on retries.
    env["NEOTOMA_BASE_URL"] = base_url or "http://127.0.0.1:1"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, HOOK],
        input="{}",
        capture_output=True,
        text=True,
        cwd=str(cwd),
        env=env,
        timeout=15,
    )


def _run_reinject(cwd: Path):
    return subprocess.run(
        [sys.executable, REINJECT_HOOK],
        input="{}",
        capture_output=True,
        text=True,
        cwd=str(cwd),
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "ATELES_POLICY_CACHE_TTL_S": "0"},
        timeout=15,
    )


def _decision_policy(action: str = DECISION_POLICY_ACTION):
    return _row(
        DECISION_POLICY_ID,
        rule="Canonical decision cadence supplied by agent_policy.",
        applies_when=DECISION_POLICY_TRIGGER,
        title=action,
    )


def _render_supplied_policy(row: dict):
    flat_row = {**row["snapshot"], "_entity_id": row["entity_id"]}
    skills = render_skills([flat_row], agent_definition_id="", governs={})
    text, emitted_ids = render_index_text_with_ids(skills, rule_index_hook.BUDGET_CHARS)
    return text, emitted_ids, [flat_row], 0.0  # (index, ids, rows, read age in s)


class TestDecisionCadenceComesFromLivePolicy:
    def test_actual_hook_stdout_independently_covers_each_turn_outcome(
        self, monkeypatch, capsys
    ):
        monkeypatch.setattr(rule_index_hook, "read_hook_input", lambda: {})
        monkeypatch.setattr(
            rule_index_hook,
            "_render",
            lambda: _render_supplied_policy(_decision_policy()),
        )

        code = rule_index_hook.main()
        stdout = capsys.readouterr().out.lower()

        assert code == 0
        # Literal expectations are intentionally independent of a production
        # predicate/renderer: reversing either delivered action must fail.
        assert "replying to the operator" in stdout
        assert "restate every open decision in full" in stdout
        assert "unchanged background or pr notifications" in stdout
        assert "omit the decision list and count line" in stdout
        assert "a decision is new or changed" in stdout
        assert "zero open decisions" in stdout

    def test_amended_supplied_policy_changes_stdout_without_hook_edits(
        self, monkeypatch, capsys
    ):
        monkeypatch.setattr(rule_index_hook, "read_hook_input", lambda: {})
        monkeypatch.setattr(
            rule_index_hook,
            "_render",
            lambda: _render_supplied_policy(_decision_policy()),
        )
        assert rule_index_hook.main() == 0
        before = capsys.readouterr().out

        amended_action = (
            "restate every unresolved choice in full; otherwise omit the "
            "decision list and count line"
        )
        monkeypatch.setattr(
            rule_index_hook,
            "_render",
            lambda: _render_supplied_policy(_decision_policy(amended_action)),
        )
        assert rule_index_hook.main() == 0
        after = capsys.readouterr().out

        assert DECISION_POLICY_ACTION in before
        assert amended_action in after
        assert DECISION_POLICY_ACTION not in after
        assert before != after

    def test_compaction_has_no_contradictory_static_cadence(self, monkeypatch, capsys):
        monkeypatch.setattr(rule_index_hook, "read_hook_input", lambda: {})
        monkeypatch.setattr(
            rule_index_hook,
            "_render",
            lambda: _render_supplied_policy(_decision_policy()),
        )

        assert rule_index_hook.main() == 0
        live_index_stdout = capsys.readouterr().out
        compact_reminder = _run_reinject(REPO_ROOT)
        combined = live_index_stdout + compact_reminder.stdout

        assert compact_reminder.returncode == 0
        assert combined.count(DECISION_POLICY_ACTION) == 1
        assert "omit every open decision in full" not in combined.lower()

    def test_at_real_corpus_size_tier_b_drops_the_cadence_imperative(
        self, fake_neotoma
    ):
        """Pins a real gap, does not claim to close it (QA finding on PR
        #1307, head 2c109d76): the three tests above all monkeypatch
        `_render` with a synthetic single-row fixture, so none of them ever
        exercise tier selection against a corpus the size the live Neotoma
        instance actually has (69 conditional rows measured 2026-09-28,
        forcing tier B). At tier B every conditional line drops to trigger +
        id only (`_conditional_line_trigger_only`) — this decision-cadence
        row's imperative (the (a)/(b) triggers, the notification exemption,
        "nothing is dropped") is NOT delivered by the live-render path once
        the corpus is realistically sized, contrary to this PR's own
        commit-message and task-result claim that removing the static
        mirror was safe because `session_rule_index.py` "already" delivers
        the same content live. It does not, at tier B or C.

        This is run over the REAL subprocess path (not an in-process
        `_render` monkeypatch) specifically so it cannot be satisfied by a
        fixture immune to tiering, matching this class's other three tests'
        own standard for what counts as live coverage.

        Sizing: 61 conditional rows, each given a realistic-length `title`
        (`_row`'s own default is `title=""`, which renders a short "When
        trigger:" line at EVERY tier and never forces tier B no matter the
        row count — verified while writing this test: 120 empty-title rows
        still fit tier A at 9,453 chars). Real `agent_policy` rows carry
        real imperative sentences, which is what actually exhausts the
        budget on the live instance (69 conditional rows measured
        2026-09-28, tier B). Reliably forces tier B here too — verified
        locally before landing this test; if `BUDGET_CHARS` or the per-row
        rule shapes ever change enough to drop this back to tier A/A2, the
        assertion on the *absence* of the imperative would start failing
        loudly (a real regression signal), not silently pass.
        """
        base_url, handler = fake_neotoma
        handler.rows = [
            _decision_policy(),
        ] + [
            _row(
                f"ent_cond{i:03d}",
                rule="Rule body text here, long enough to resemble a real row.",
                applies_when=(
                    f"a realistic-length trigger condition number {i} fires "
                    "in the swarm workflow"
                ),
                title=(
                    f"Do a realistic-length imperative action for row {i}, "
                    "following the documented procedure exactly"
                ),
            )
            for i in range(61)
        ]
        result = _run(REPO_ROOT, base_url=base_url)

        assert result.returncode == 0
        assert "could not be loaded" not in result.stdout
        assert "<!-- tier: B -->" in result.stdout or "<!-- tier: C -->" in result.stdout
        # The row is still cited (trigger + id survive at both tiers) —
        # a session can still fetch the full rule by id.
        assert DECISION_POLICY_ID in result.stdout
        assert "replying to the operator" in result.stdout.lower()
        # But the imperative itself — what QA's finding says is silently
        # dropped — is NOT in the live-rendered index at this corpus size.
        assert DECISION_POLICY_ACTION not in result.stdout
        assert "restate every open decision in full" not in result.stdout.lower()


# ---------------------------------------------------------------------------
# 1 & 2. cwd independence
# ---------------------------------------------------------------------------
class TestCwdIndependence:
    def test_happy_path_cwd_inside_repo(self, fake_neotoma):
        base_url, handler = fake_neotoma
        handler.rows = [
            _row("ent_always1", rule="Never skip the thing.", applies_when="always"),
            _row(
                "ent_cond1", rule="Check before merging.", applies_when="opening a PR"
            ),
        ]
        result = _run(REPO_ROOT, base_url=base_url)
        assert result.returncode == 0
        assert "ent_always1" in result.stdout
        assert "ent_cond1" in result.stdout

    def test_happy_path_cwd_outside_any_ateles_checkout(self, fake_neotoma):
        """The coordinator's required proof: cwd is a bare tmp dir with no
        .git and no relationship to any ateles checkout at all. The hook
        must still render the full index, because it resolves `lib/`
        relative to its OWN file location, not cwd or CLAUDE_PROJECT_DIR —
        exactly what makes it safe to wire from a user-level
        ~/.claude/settings.json by absolute path into ~/ateles-rc-src.
        """
        base_url, handler = fake_neotoma
        handler.rows = [
            _row("ent_always1", rule="Never skip the thing.", applies_when="always"),
            _row(
                "ent_cond1", rule="Check before merging.", applies_when="opening a PR"
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "nowhere-near-a-repo"
            outside.mkdir()
            result = _run(outside, base_url=base_url)
        assert result.returncode == 0
        assert "ent_always1" in result.stdout
        assert "ent_cond1" in result.stdout
        # Prove it is the SAME rendered content as the in-repo run, not a
        # degraded stub — both must carry the preamble heading.
        assert "## Always-applies rules" in result.stdout

    def test_outside_cwd_result_matches_inside_cwd_result(self, fake_neotoma):
        base_url, handler = fake_neotoma
        handler.rows = [_row("ent_x", rule="Rule X.", applies_when="always")]
        inside = _run(REPO_ROOT, base_url=base_url)
        with tempfile.TemporaryDirectory() as tmp:
            outside_dir = Path(tmp) / "elsewhere"
            outside_dir.mkdir()
            outside = _run(outside_dir, base_url=base_url)
        assert inside.stdout == outside.stdout


# ---------------------------------------------------------------------------
# 3. Unreachable Neotoma
# ---------------------------------------------------------------------------
class TestUnreachableNeotomaFallsOpen:
    def test_closed_port_prints_one_line_notice_and_exits_zero(self):
        closed_port_url = f"http://127.0.0.1:{_free_port()}"  # nothing listening
        result = _run(REPO_ROOT, base_url=closed_port_url)
        assert result.returncode == 0
        assert "could not be loaded" in result.stdout
        assert "[agent_policy]" in result.stdout
        # Fail-open diagnostics go to stderr, not stdout, and the failure
        # reason is logged there (not swallowed entirely).
        assert "[session-rule-index]" in result.stderr

    def test_fail_open_notice_never_includes_a_rule_body(self):
        """Even the fail-open path must not have leaked a rule's `rule` text
        anywhere — there is none to leak (transport never succeeded), but
        this pins that the notice text itself is a fixed, generic string.
        """
        closed_port_url = f"http://127.0.0.1:{_free_port()}"
        result = _run(REPO_ROOT, base_url=closed_port_url)
        assert "operator" not in result.stdout.lower()
        assert "payment" not in result.stdout.lower()


# ---------------------------------------------------------------------------
# 3b. A redirect is refused, so the bearer token never reaches another host
#     (Falco, ateles#1268 round 3). The fake Neotoma answers 302 pointing at
#     a second server on another port, which records any request it gets.
# ---------------------------------------------------------------------------
class TestRedirectIsRefusedOverSubprocess:
    def test_bearer_token_never_follows_a_redirect_to_another_host(self):
        seen: list[dict] = []

        class Sink(http.server.BaseHTTPRequestHandler):
            def _answer(self):
                seen.append(dict(self.headers))
                body = json.dumps(
                    {"entities": [_row("ent_from_sink", applies_when="x")]}
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _answer  # noqa: N815

            def log_message(self, *a):  # noqa: A003
                pass

        sink = http.server.HTTPServer(("127.0.0.1", 0), Sink)
        sink_url = f"http://127.0.0.1:{sink.server_address[1]}"

        class Redirector(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(302)
                self.send_header("Location", f"{sink_url}/entities/query")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):  # noqa: A003
                pass

        origin = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
        threads = [
            threading.Thread(target=srv.serve_forever, daemon=True)
            for srv in (sink, origin)
        ]
        for t in threads:
            t.start()
        try:
            result = _run(
                REPO_ROOT,
                base_url=f"http://127.0.0.1:{origin.server_address[1]}",
                extra_env={"NEOTOMA_BEARER_TOKEN": "fake-token-for-test"},
            )
        finally:
            origin.shutdown()
            sink.shutdown()
        assert result.returncode == 0
        assert seen == [], "the hook followed the redirect to another host"
        assert "ent_from_sink" not in result.stdout
        assert "could not be loaded" in result.stdout  # fail-open notice
        assert "fake-token-for-test" not in result.stdout + result.stderr


# ---------------------------------------------------------------------------
# 4. Preamble-first, over the real subprocess/JSON path
# ---------------------------------------------------------------------------
class TestPreambleFirstOverSubprocess:
    def test_always_rule_appears_before_conditional_in_subprocess_output(
        self, fake_neotoma
    ):
        base_url, handler = fake_neotoma
        handler.rows = [
            _row("ent_conditional_first_in_feed", applies_when="doing X"),
            _row("ent_always_rule", applies_when="always"),
        ]
        result = _run(REPO_ROOT, base_url=base_url)
        assert result.returncode == 0
        assert result.stdout.index("ent_always_rule") < result.stdout.index(
            "ent_conditional_first_in_feed"
        )


# ---------------------------------------------------------------------------
# 5. A large corpus degrades (tiers), it does not fail open.
# ---------------------------------------------------------------------------
class TestLargeCorpusDegradesRatherThanFailsOpen:
    def test_60_rules_over_the_real_subprocess_path_still_renders_a_tier(
        self, fake_neotoma
    ):
        base_url, handler = fake_neotoma
        handler.rows = [
            _row(
                "ent_always1",
                rule="Never skip the safety check.",
                applies_when="always",
            ),
        ] + [
            _row(
                f"ent_cond{i:03d}",
                rule="Rule body text here.",
                applies_when=f"condition {i}",
            )
            for i in range(60)
        ]
        result = _run(REPO_ROOT, base_url=base_url)
        assert result.returncode == 0
        # NOT the fail-open notice — a real rendered index, some tier.
        assert "could not be loaded" not in result.stdout
        assert "<!-- tier:" in result.stdout
        assert "ent_always1" in result.stdout


# ---------------------------------------------------------------------------
# Settings-contract: the hook is actually wired at repo level.
# ---------------------------------------------------------------------------
class TestSettingsContract:
    @pytest.fixture
    def settings(self):
        return json.loads((REPO_ROOT / ".claude" / "settings.json").read_text())

    def test_session_rule_index_wired_for_startup_resume_clear_compact(self, settings):
        entries = [
            entry
            for entry in settings["hooks"]["SessionStart"]
            if any(
                "session_rule_index.py" in h.get("command", "")
                for h in entry.get("hooks", [])
            )
        ]
        assert entries, "no SessionStart entry wires session_rule_index.py"
        matchers = {e.get("matcher", "") for e in entries}
        assert any(
            set(m.split("|")) >= {"startup", "resume", "clear", "compact"}
            for m in matchers
        )


# ---------------------------------------------------------------------------
# 6. Budget — measured against the real Claude Code hook-output cap
#    (ateles#1254 follow-up, task ent_3b6b010658ce88f6be9e19ac).
# ---------------------------------------------------------------------------
class TestBudgetIsMeasuredAndSafelyBelowTheHardCap:
    """The 10,000-char hook-stdout cap this pins is a DIRECT measurement,
    not a cited figure: a throwaway probe hook was driven headless via
    `claude -p --settings <scratch settings.json>` at several sizes, and the
    session's own transcript (`hook_success` attachment's `content` field —
    what actually reached context) was read back and binary-searched. 10,000
    chars reached context byte-for-byte; 10,001 was replaced with a
    `<persisted-output>` pointer + ~2KB preview. See
    session_rule_index.py's module docstring for the full method. These
    tests do not re-run that probe (it needs a live `claude` binary and
    network access this suite should not depend on) — they pin the BUDGET
    this hook sets FROM that measurement, so a future edit that widens
    BUDGET_CHARS past the safety margin is caught here rather than only
    being caught by a truncated session in the field.
    """

    def test_budget_leaves_margin_below_the_measured_10000_char_cap(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("session_rule_index", HOOK)
        module = importlib.util.module_from_spec(spec)
        # session_rule_index.py resolves lib/ relative to its OWN file path
        # at import time (`_LIB_DIR`), so a plain exec_module here is safe —
        # it does not need CLAUDE_PROJECT_DIR or any sys.path setup this
        # test would otherwise have to replicate.
        spec.loader.exec_module(module)
        measured_cap = 10_000
        assert module.BUDGET_CHARS < measured_cap, (
            "BUDGET_CHARS must stay below the measured 10,000-char hook "
            "stdout cap, or content beyond the cap silently becomes a "
            "<persisted-output> pointer + preview instead of reaching "
            "context."
        )
        # Margin covers the hook's own ~62-byte header
        # ("# Agent policy rule index...\n\n") plus the two print() trailing
        # newlines and a buffer for measurement variance — not a tight
        # equality, since the exact overhead is not the safety property;
        # staying clear of the cliff is.
        margin = measured_cap - module.BUDGET_CHARS
        assert 50 <= margin <= 1000, (
            f"BUDGET_CHARS margin below the hard cap is {margin} chars — "
            "expected a deliberate safety margin (roughly 50-1000 chars), "
            "not zero margin and not so much slack that tier A degrades "
            "long before it needs to."
        )

    def test_hook_header_and_budget_together_stay_under_the_measured_cap(
        self, fake_neotoma
    ):
        """End-to-end: the ACTUAL hook stdout (header + rendered index),
        not just the renderer's own budget parameter, must fit under the
        measured 10,000-char cap for a corpus sized right at the budget."""
        base_url, handler = fake_neotoma
        # A corpus intentionally larger than the budget so the renderer is
        # exercised at whichever tier it lands on — the assertion is on the
        # hook's TOTAL stdout, which must respect the cap regardless of tier.
        handler.rows = [
            _row("ent_always1", rule="Never skip the thing.", applies_when="always"),
        ] + [
            _row(
                f"ent_cond{i:03d}",
                rule="Rule body text here.",
                applies_when=f"condition {i}",
            )
            for i in range(80)
        ]
        result = _run(REPO_ROOT, base_url=base_url)
        assert result.returncode == 0
        assert len(result.stdout) < 10_000, (
            f"hook stdout is {len(result.stdout)} chars — at or past the "
            "measured 10,000-char cap, so Claude Code would replace it "
            "with a <persisted-output> pointer + preview instead of "
            "delivering the rendered rule index into context."
        )


# ---------------------------------------------------------------------------
# The header states how old the read is; a paging failure is labelled as one.
# ---------------------------------------------------------------------------
class TestHeaderAndFailureLabel:
    def test_header_states_the_read_age_not_live(self, fake_neotoma, tmp_path):
        base_url, handler = fake_neotoma
        handler.rows = [_row("ent_a", applies_when="always")]
        result = _run(tmp_path, base_url=base_url)
        assert result.returncode == 0
        assert "# Agent policy rule index (from Neotoma as of 0s ago, ateles#1261)" in result.stdout
        assert "live from Neotoma" not in result.stdout

    def test_header_reports_a_cached_age(self):
        assert rule_index_hook.index_header(42.7) == (
            "# Agent policy rule index (from Neotoma as of 42s ago, ateles#1261)\n"
        )

    def test_paging_failure_is_not_logged_as_unreachable(self, fake_neotoma, tmp_path):
        base_url, handler = fake_neotoma
        # 300 rows, offset ignored: page two repeats page one.
        handler.rows = [_row(f"ent_{i:04d}", applies_when="always") for i in range(300)]
        result = _run(tmp_path, base_url=base_url)
        assert result.returncode == 0
        assert "paging failed" in result.stderr
        assert "could not reach Neotoma" not in result.stderr
        assert "The rule index could not be loaded" in result.stdout
