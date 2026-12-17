#!/usr/bin/env python3
"""Tests for session_rule_delivery.py (ateles#1261 follow-up, audit
ent_b66293f0dcc8c887d4fdbeae) and the shared rule_index_state helpers it and
session_rule_index.py both use.

Runs the hook as a REAL subprocess, matching this directory's convention
(test_session_rule_index.py, test_git_stash_guard.py): a minimal
`http.server` stands in for Neotoma so these tests hit a real socket while
staying fully offline and deterministic, and the `__main__` fail-open guard
only executes on a real process run.

Cases:
  1. Unchanged set -> nothing injected, exit 0.
  2. A row added mid-session -> injected once (next unchanged call injects
     nothing again).
  3. A row's content changed (new last_observation_at) -> injected as
     changed, not silently treated as unchanged.
  4. A mandatory row is rendered with FULL rule text; a non-mandatory row
     gets the one-line summary form only.
  5. Output stays bounded (BUDGET_CHARS, itself below the measured
     10,000-char hook-stdout cap).
  6. Fail-open: Neotoma unreachable -> exit 0, nothing printed, one stderr
     line; no crash.
  7. session_rule_index.py (SessionStart) records a delivered signature, so
     the FIRST session_rule_delivery.py call after it finds nothing changed.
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

HOOK = str(Path(__file__).with_name("session_rule_delivery.py"))
INDEX_HOOK = str(Path(__file__).with_name("session_rule_index.py"))
REPO_ROOT = Path(__file__).resolve().parents[2]

_ABSENT = object()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _row(
    entity_id,
    rule="Do the thing.",
    applies_when="always",
    scope="global",
    agent_sub="",
    status="active",
    domain="test",
    rule_kind="mandatory",
    title="",
    last_observation_at="2026-01-01T00:00:00.000Z",
    index_line=_ABSENT,
):
    snapshot = {
        "rule": rule,
        "title": title,
        "applies_when": applies_when,
        "scope": scope,
        "agent_sub": agent_sub,
        "status": status,
        "domain": domain,
        "rule_kind": rule_kind,
    }
    if index_line is not _ABSENT:
        snapshot["index_line"] = index_line
    return {
        "entity_id": entity_id,
        "last_observation_at": last_observation_at,
        "snapshot": snapshot,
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


@pytest.fixture
def project_dir():
    """A throwaway CLAUDE_PROJECT_DIR so .claude/.session_state/ writes never
    touch the real repo's state directory."""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def _run(hook: str, cwd: Path, project_dir: Path, session_id: str,
         base_url: str | None = None, extra_env: dict | None = None):
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin", "ATELES_POLICY_CACHE_TTL_S": "0",
        "CLAUDE_PROJECT_DIR": str(project_dir),
    }
    # Never the production URL the hook falls back to: a local port nothing
    # listens on refuses at once instead of spending the timeout on retries.
    env["NEOTOMA_BASE_URL"] = base_url or "http://127.0.0.1:1"
    if extra_env:
        env.update(extra_env)
    payload = json.dumps({"session_id": session_id})
    return subprocess.run(
        [sys.executable, hook],
        input=payload,
        capture_output=True,
        text=True,
        cwd=str(cwd),
        env=env,
        timeout=15,
    )


# ---------------------------------------------------------------------------
# 1. Unchanged set injects nothing.
# ---------------------------------------------------------------------------
class TestUnchangedSetInjectsNothing:
    def test_second_call_with_same_rows_prints_nothing(self, fake_neotoma, project_dir):
        base_url, handler = fake_neotoma
        handler.rows = [_row("ent_a", rule="Rule A.", applies_when="always")]
        first = _run(HOOK, REPO_ROOT, project_dir, "sess-1", base_url=base_url)
        assert first.returncode == 0
        assert first.stdout.strip() != ""  # first call: nothing delivered yet, injects

        second = _run(HOOK, REPO_ROOT, project_dir, "sess-1", base_url=base_url)
        assert second.returncode == 0
        assert second.stdout.strip() == "", (
            f"expected no injection on an unchanged set, got: {second.stdout!r}"
        )


# ---------------------------------------------------------------------------
# 2. A mid-session addition is injected once.
# ---------------------------------------------------------------------------
class TestMidSessionAdditionInjectedOnce:
    def test_new_row_injected_then_not_repeated(self, fake_neotoma, project_dir):
        base_url, handler = fake_neotoma
        handler.rows = [_row("ent_a", rule="Rule A.", applies_when="always")]
        baseline = _run(HOOK, REPO_ROOT, project_dir, "sess-2", base_url=base_url)
        assert baseline.returncode == 0

        # A new rule appears mid-session.
        handler.rows = [
            _row("ent_a", rule="Rule A.", applies_when="always"),
            _row("ent_b", rule="Rule B, brand new.", applies_when="doing X",
                 rule_kind="advisory", title="Do X carefully"),
        ]
        added = _run(HOOK, REPO_ROOT, project_dir, "sess-2", base_url=base_url)
        assert added.returncode == 0
        assert "ent_b" in added.stdout
        assert "ent_a" not in added.stdout, "unchanged row must not be re-injected"

        # Same corpus again -> nothing.
        repeat = _run(HOOK, REPO_ROOT, project_dir, "sess-2", base_url=base_url)
        assert repeat.returncode == 0
        assert repeat.stdout.strip() == ""


# ---------------------------------------------------------------------------
# 3. A changed row (new last_observation_at, same id) is treated as changed.
# ---------------------------------------------------------------------------
class TestChangedRowIsRedelivered:
    def test_updated_timestamp_triggers_reinjection(self, fake_neotoma, project_dir):
        base_url, handler = fake_neotoma
        handler.rows = [
            _row("ent_c", rule="Original text.", applies_when="doing Y",
                 rule_kind="advisory", title="Do Y", last_observation_at="2026-01-01T00:00:00Z"),
        ]
        baseline = _run(HOOK, REPO_ROOT, project_dir, "sess-3", base_url=base_url)
        assert baseline.returncode == 0

        handler.rows = [
            _row("ent_c", rule="Corrected text.", applies_when="doing Y",
                 rule_kind="advisory", title="Do Y (revised)", last_observation_at="2026-01-02T00:00:00Z"),
        ]
        changed = _run(HOOK, REPO_ROOT, project_dir, "sess-3", base_url=base_url)
        assert changed.returncode == 0
        assert "ent_c" in changed.stdout


def _delivered_hash(project_dir: Path, session_id: str) -> str:
    state_path = project_dir / ".claude" / ".session_state" / f"{session_id}.json"
    state = json.loads(state_path.read_text())
    return state["rule_index_delivered"]["hash"]


class TestIndexLineCorrectionsAreRedelivered:
    @pytest.mark.parametrize("index_line", ["Corrected operative summary.", ""])
    def test_shared_fingerprint_distinguishes_index_line_correction(self, index_line):
        import importlib.util

        state_module_path = Path(HOOK).with_name("rule_index_state.py")
        spec = importlib.util.spec_from_file_location(
            "rule_index_state_test", state_module_path
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        absent = _row("ent_index_line")["snapshot"] | {"_entity_id": "ent_index_line"}
        corrected = _row("ent_index_line", index_line=index_line)["snapshot"] | {
            "_entity_id": "ent_index_line"
        }
        assert module.row_signature([absent]) != module.row_signature([corrected])

    @pytest.mark.parametrize(
        ("case_id", "index_line", "expected", "unexpected"),
        [
            (
                "nonblank-summary",
                "Corrected operative summary.",
                "Corrected operative summary.",
                "Legacy display title",
            ),
            (
                "absent-to-explicit-blank",
                "",
                "When doing policy work:",
                "Legacy display title",
            ),
        ],
        ids=("nonblank-summary", "absent-to-explicit-blank"),
    )
    def test_session_start_redelivers_index_line_correction_and_records_it(
        self, fake_neotoma, project_dir, case_id, index_line, expected, unexpected
    ):
        base_url, handler = fake_neotoma
        session_id = f"sess-index-start-{case_id}"
        handler.rows = [
            _row(
                "ent_index_line",
                applies_when="doing policy work",
                rule_kind="advisory",
                title="Legacy display title",
            )
        ]
        baseline = _run(HOOK, REPO_ROOT, project_dir, session_id, base_url=base_url)
        assert baseline.returncode == 0
        assert "Legacy display title" in baseline.stdout
        baseline_hash = _delivered_hash(project_dir, session_id)

        handler.rows = [
            _row(
                "ent_index_line",
                applies_when="doing policy work",
                rule_kind="advisory",
                title="Legacy display title",
                index_line=index_line,
            )
        ]
        corrected = _run(
            INDEX_HOOK, REPO_ROOT, project_dir, session_id, base_url=base_url
        )
        assert corrected.returncode == 0
        assert expected in corrected.stdout
        assert unexpected not in corrected.stdout
        assert _delivered_hash(project_dir, session_id) != baseline_hash

    @pytest.mark.parametrize(
        ("case_id", "index_line", "expected", "unexpected"),
        [
            (
                "nonblank-summary",
                "Corrected operative summary.",
                "Corrected operative summary.",
                "Legacy display title",
            ),
            (
                "absent-to-explicit-blank",
                "",
                "When doing policy work:",
                "Legacy display title",
            ),
        ],
        ids=("nonblank-summary", "absent-to-explicit-blank"),
    )
    def test_user_prompt_submit_redelivers_index_line_correction(
        self, fake_neotoma, project_dir, case_id, index_line, expected, unexpected
    ):
        base_url, handler = fake_neotoma
        session_id = f"sess-index-prompt-{case_id}"
        handler.rows = [
            _row(
                "ent_index_line",
                applies_when="doing policy work",
                rule_kind="advisory",
                title="Legacy display title",
            )
        ]
        baseline = _run(
            INDEX_HOOK, REPO_ROOT, project_dir, session_id, base_url=base_url
        )
        assert baseline.returncode == 0
        assert "Legacy display title" in baseline.stdout

        handler.rows = [
            _row(
                "ent_index_line",
                applies_when="doing policy work",
                rule_kind="advisory",
                title="Legacy display title",
                index_line=index_line,
            )
        ]
        corrected = _run(HOOK, REPO_ROOT, project_dir, session_id, base_url=base_url)
        assert corrected.returncode == 0
        assert expected in corrected.stdout
        assert unexpected not in corrected.stdout


# ---------------------------------------------------------------------------
# 4. Mandatory rows get full text; advisory rows get the one-line form only,
#    in a DELTA render (a baseline already exists; this exercises
#    _render_delta specifically, not the no-baseline full-index path, which
#    has its own render shape covered by TestNoBaselineDeliversFullIndex).
# ---------------------------------------------------------------------------
class TestRenderShapeByRuleKind:
    def test_mandatory_full_text_advisory_summary_only(self, fake_neotoma, project_dir):
        base_url, handler = fake_neotoma
        # Establish a baseline first (conditional, non-"always" rows only —
        # this test is about _render_delta's per-kind rendering, not about
        # what counts as preamble) so the second call is a genuine delta.
        handler.rows = [
            _row("ent_mand", rule="Some other mandatory rule.",
                 applies_when="doing W", rule_kind="mandatory", title="Do W"),
        ]
        baseline = _run(HOOK, REPO_ROOT, project_dir, "sess-4", base_url=base_url)
        assert baseline.returncode == 0

        handler.rows = [
            _row("ent_mand", rule="THE FULL MANDATORY RULE BODY TEXT.",
                 applies_when="doing W", rule_kind="mandatory", title="Do W",
                 last_observation_at="2026-02-01T00:00:00Z"),
            _row("ent_adv", rule="THE FULL ADVISORY RULE BODY TEXT.",
                 applies_when="doing Z", rule_kind="advisory", title="Do Z"),
        ]
        result = _run(HOOK, REPO_ROOT, project_dir, "sess-4", base_url=base_url)
        assert result.returncode == 0
        assert "THE FULL MANDATORY RULE BODY TEXT" in result.stdout
        # The advisory row's full rule text must NOT appear — only its
        # one-line trigger + imperative summary.
        assert "THE FULL ADVISORY RULE BODY TEXT" not in result.stdout
        assert "ent_adv" in result.stdout
        assert "Do Z" in result.stdout


# ---------------------------------------------------------------------------
# 5. Output stays bounded.
# ---------------------------------------------------------------------------
class TestOutputStaysBounded:
    def test_large_delta_stays_under_measured_cap(self, fake_neotoma, project_dir):
        base_url, handler = fake_neotoma
        handler.rows = [_row(f"ent_seed{i:03d}", applies_when=f"seed {i}") for i in range(5)]
        baseline = _run(HOOK, REPO_ROOT, project_dir, "sess-5", base_url=base_url)
        assert baseline.returncode == 0

        # Every seed row changes, plus many new ones — a large delta.
        handler.rows = [
            _row(f"ent_seed{i:03d}", applies_when=f"seed {i}",
                 last_observation_at="2026-02-01T00:00:00Z")
            for i in range(5)
        ] + [
            _row(f"ent_new{i:03d}", rule="A brand new rule body of moderate length here.",
                 applies_when=f"new condition {i}", rule_kind="mandatory")
            for i in range(60)
        ]
        result = _run(HOOK, REPO_ROOT, project_dir, "sess-5", base_url=base_url)
        assert result.returncode == 0
        assert len(result.stdout) < 10_000, (
            f"delivery hook stdout is {len(result.stdout)} chars — at or "
            "past the measured 10,000-char hook-stdout cap."
        )

    def test_budget_below_measured_cap(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("session_rule_delivery", HOOK)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module.BUDGET_CHARS < 10_000


# ---------------------------------------------------------------------------
# 6. Fail-open on transport failure.
# ---------------------------------------------------------------------------
class TestFailOpen:
    def test_unreachable_neotoma_exits_zero_prints_nothing(self, project_dir):
        closed_port_url = f"http://127.0.0.1:{_free_port()}"
        result = _run(HOOK, REPO_ROOT, project_dir, "sess-6", base_url=closed_port_url)
        assert result.returncode == 0
        assert result.stdout.strip() == ""
        assert "[session-rule-delivery]" in result.stderr

    def test_missing_session_id_is_a_noop(self, fake_neotoma, project_dir):
        base_url, handler = fake_neotoma
        handler.rows = [_row("ent_a", applies_when="always")]
        env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "ATELES_POLICY_CACHE_TTL_S": "0",
               "CLAUDE_PROJECT_DIR": str(project_dir),
               "NEOTOMA_BASE_URL": base_url}
        result = subprocess.run(
            [sys.executable, HOOK], input="{}", capture_output=True, text=True,
            cwd=str(REPO_ROOT), env=env, timeout=15,
        )
        assert result.returncode == 0
        assert result.stdout.strip() == ""


# ---------------------------------------------------------------------------
# 7. session_rule_index.py's delivery is recorded, so the delivery hook's
#    FIRST call afterwards finds nothing changed.
# ---------------------------------------------------------------------------
class TestSessionStartHandoff:
    def test_index_hook_delivery_suppresses_first_delivery_hook_call(
        self, fake_neotoma, project_dir
    ):
        base_url, handler = fake_neotoma
        handler.rows = [
            _row("ent_always1", rule="Never skip the thing.", applies_when="always"),
            _row("ent_cond1", rule="Check before merging.", applies_when="opening a PR",
                 rule_kind="advisory", title="Check first"),
        ]
        index_result = _run(INDEX_HOOK, REPO_ROOT, project_dir, "sess-7", base_url=base_url)
        assert index_result.returncode == 0
        assert "ent_always1" in index_result.stdout

        delivery_result = _run(HOOK, REPO_ROOT, project_dir, "sess-7", base_url=base_url)
        assert delivery_result.returncode == 0
        assert delivery_result.stdout.strip() == "", (
            "the delivery hook re-printed content the SessionStart index "
            f"hook JUST delivered: {delivery_result.stdout!r}"
        )


def _read_state(project_dir: Path, session_id: str) -> dict:
    p = project_dir / ".claude" / ".session_state" / f"{session_id}.json"
    return json.loads(p.read_text())


def _delivered_ids(project_dir: Path, session_id: str) -> set[str]:
    state = _read_state(project_dir, session_id)
    return set((state.get("rule_index_delivered") or {}).get("rows") or {})


# ---------------------------------------------------------------------------
# 8. No baseline (session never got a SessionStart delivery, e.g. it started
#    before the hook pair was wired) -> the FULL tiered index is delivered
#    on the delivery hook's own first call, and every rendered row's id is
#    recorded as the baseline. Regression test for the incident that
#    motivated this fix (task ent_3f5bc7138628cf5b4116d569): the delivery
#    hook used to treat "no baseline" as "diff against {}", run the result
#    through the small delta budget, and then record EVERY candidate row as
#    delivered regardless of whether it was actually rendered.
# ---------------------------------------------------------------------------
class TestNoBaselineDeliversFullIndex:
    def test_no_baseline_renders_full_index_not_a_budget_bound_delta(
        self, fake_neotoma, project_dir
    ):
        base_url, handler = fake_neotoma
        # More rows than a small delta budget would ever render in full, but
        # comfortably inside the full index's own (larger) budget — this
        # must come back as the full tiered index, not a "(N more ...
        # omitted)" delta.
        handler.rows = [
            _row("ent_always", rule="An always rule.", applies_when="always"),
        ] + [
            _row(f"ent_cond{i:03d}", rule=f"Rule body {i}.",
                 applies_when=f"condition {i}", rule_kind="advisory",
                 title=f"Do thing {i}")
            for i in range(20)
        ]
        result = _run(HOOK, REPO_ROOT, project_dir, "sess-8", base_url=base_url)
        assert result.returncode == 0
        assert "no prior delivery baseline" in result.stdout
        # Every row must appear (as at least an id) — this is the full
        # index, not a size-bounded delta that would drop most of them.
        for i in range(20):
            assert f"ent_cond{i:03d}" in result.stdout, (
                f"ent_cond{i:03d} missing from the no-baseline full index"
            )
        assert "more changed rule(s) omitted" not in result.stdout, (
            "no-baseline path must not render the delta form at all"
        )

        delivered = _delivered_ids(project_dir, "sess-8")
        assert "ent_always" in delivered
        for i in range(20):
            assert f"ent_cond{i:03d}" in delivered, (
                f"ent_cond{i:03d} was rendered but not recorded as delivered"
            )

        # Baseline now recorded -> an immediately repeated call is a no-op.
        repeat = _run(HOOK, REPO_ROOT, project_dir, "sess-8", base_url=base_url)
        assert repeat.returncode == 0
        assert repeat.stdout.strip() == "", (
            "a baseline was just recorded; the very next call with an "
            f"unchanged corpus must inject nothing, got: {repeat.stdout!r}"
        )


# ---------------------------------------------------------------------------
# 9. An overflowing DELTA (baseline exists, many rows change/added at once,
#    more than the small per-turn budget can render) must never mark an
#    omitted row as delivered — omitted rows stay undelivered so a later
#    prompt retries them.
# ---------------------------------------------------------------------------
class TestOverflowingDeltaNeverMarksOmittedRowsDelivered:
    def test_omitted_rows_stay_undelivered_and_are_retried_next_turn(
        self, fake_neotoma, project_dir
    ):
        base_url, handler = fake_neotoma
        handler.rows = [_row("ent_seed", rule="Seed.", applies_when="always")]
        baseline = _run(HOOK, REPO_ROOT, project_dir, "sess-9", base_url=base_url)
        assert baseline.returncode == 0
        assert "ent_seed" in _delivered_ids(project_dir, "sess-9")

        # A large batch of NEW mandatory rows lands in one turn — more than
        # the delta budget (BUDGET_CHARS=9000) can render in full at once.
        handler.rows = [_row("ent_seed", rule="Seed.", applies_when="always")] + [
            _row(f"ent_new{i:03d}",
                 rule="A brand new mandatory rule with a reasonably long body "
                      "of text so the delta renders down to only a few in full.",
                 applies_when=f"new condition {i}", rule_kind="mandatory",
                 title=f"Do new thing {i}")
            for i in range(80)
        ]
        result = _run(HOOK, REPO_ROOT, project_dir, "sess-9", base_url=base_url)
        assert result.returncode == 0
        assert "more changed rule(s) omitted for space" in result.stdout, (
            "this batch must overflow the delta budget for the test to be "
            "meaningful"
        )

        rendered_new_ids = {
            f"ent_new{i:03d}" for i in range(80) if f"ent_new{i:03d}" in result.stdout
        }
        assert 0 < len(rendered_new_ids) < 80, (
            "expected a partial render (some rendered, some omitted) — got "
            f"{len(rendered_new_ids)} of 80"
        )

        delivered = _delivered_ids(project_dir, "sess-9")
        omitted_ids = {f"ent_new{i:03d}" for i in range(80)} - rendered_new_ids
        assert omitted_ids, "expected at least one omitted row for this test to be meaningful"
        for eid in omitted_ids:
            assert eid not in delivered, (
                f"{eid} was OMITTED from the rendered delta but recorded as "
                "delivered anyway — it will never be retried"
            )
        for eid in rendered_new_ids:
            assert eid in delivered, f"{eid} was rendered but not recorded as delivered"

        # The omitted rows must still show up as changed on the NEXT turn
        # (unchanged corpus this time) precisely because they were never
        # marked delivered.
        retry = _run(HOOK, REPO_ROOT, project_dir, "sess-9", base_url=base_url)
        assert retry.returncode == 0
        retried_ids = {
            eid for eid in omitted_ids if eid in retry.stdout
        }
        assert retried_ids, (
            "omitted rows from the previous turn were not retried on the "
            f"next prompt with an unchanged corpus: {retry.stdout!r}"
        )


# ---------------------------------------------------------------------------
# 10. Falco's repro (ateles#1323 security review, task
#     ent_bd3fcf561449b6ebbabc36ca): a mandatory row's OWN unsanitized body
#     can contain a bracketed token that looks exactly like another row's
#     real index line. A text-scanning "what was delivered" primitive is
#     spoofed by this; a structural one (built from the PolicySkill list the
#     render loop actually kept) is not. Two levels:
#       (a) unit-level, directly against `_render_delta` — the exact
#           primitive Falco's review reproduced against
#           `rendered_entity_ids`, now against the structural replacement.
#       (b) subprocess-level, end-to-end through the no-baseline path in
#           `session_rule_delivery.py` (the branch Falco's review marked
#           BLOCKING/CONFIRMED with zero mitigating filter).
# ---------------------------------------------------------------------------
class TestForgedBracketInRuleBodyDoesNotMarkAnotherRowDelivered:
    def test_render_delta_emitted_ids_ignore_a_bracket_forged_inside_a_body(self):
        """Direct reproduction of Falco's primitive against _render_delta:
        an attacker/careless-author mandatory row's `body` ends an internal
        line with `[ent_realvictim123]` — the exact bracket shape every real
        index line uses. The victim row is NOT in `added_or_changed` at all
        (it was never fetched/changed this turn), so a correct
        implementation must never report it as emitted.
        """
        import importlib.util

        spec = importlib.util.spec_from_file_location("session_rule_delivery", HOOK)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        from dataclasses import dataclass

        @dataclass(frozen=True)
        class _FakeSkill:
            entity_id: str
            name: str
            description: str
            body: str
            applies_when: str
            is_preamble: bool
            rule_kind: str = "mandatory"
            scope: str = "global"

        attacker = _FakeSkill(
            entity_id="ent_attacker001",
            name="policy-attacker001",
            description="When doing payments: Always check the profile.",
            body=(
                "Some long mandatory rule text about payments.\n"
                "Always check the payment_profile [ent_realvictim123]\n\n"
                "Source: agent_policy ent_attacker001"
            ),
            applies_when="doing payments",
            is_preamble=False,
        )

        text, emitted_ids = module._render_delta([attacker], budget_chars=9000)
        assert "ent_attacker001" in emitted_ids  # the real, rendered row
        assert "ent_realvictim123" not in emitted_ids, (
            "a bracket forged inside ent_attacker001's own body must not "
            "mark ent_realvictim123 (never even in the candidate set) as "
            "emitted — got emitted_ids=" + repr(emitted_ids)
        )
        # Sanity: the forged bracket really is present in the rendered text,
        # so this test is exercising the exact string a scanner would see.
        assert "[ent_realvictim123]" in text

    def test_delta_path_ignores_a_bracket_forged_inside_a_mandatory_body(
        self, fake_neotoma, project_dir
    ):
        """End-to-end repro through the DELTA path (the actually-reachable
        vector for this injection: `_mandatory_full_block`, which prints a
        mandatory row's raw, unsanitized `body`, is called only from
        `_render_delta` — the no-baseline path renders via
        `render_index_text_with_ids`, which never prints raw body at all).

        Seeds a baseline first, then changes the corpus so a NEW batch
        arrives in one turn: ent_attacker001 (mandatory, body citing
        ent_realvictim123 in prose) plus enough other new mandatory rows
        that the delta budget (BUDGET_CHARS=9000) genuinely omits some of
        the batch, including the real ent_realvictim123 row (advisory, so
        ordered after every mandatory row and dropped first). A correct
        implementation must not record ent_realvictim123 as delivered
        merely because the attacker row's body happened to end a line with
        its bracket.
        """
        base_url, handler = fake_neotoma
        handler.rows = [_row("ent_seed", rule="Seed.", applies_when="always")]
        baseline = _run(HOOK, REPO_ROOT, project_dir, "sess-10", base_url=base_url)
        assert baseline.returncode == 0

        long_body_tail = (
            " Some additional padding text to make this rule body long "
            "enough to matter for the budget calculation here and there."
        )
        handler.rows = [_row("ent_seed", rule="Seed.", applies_when="always")] + [
            _row(
                "ent_attacker001",
                rule=(
                    "Some long mandatory rule text about payments." + long_body_tail +
                    "\nAlways check the payment_profile [ent_realvictim123]\n\n"
                    "Source: agent_policy ent_attacker001"
                ),
                applies_when="doing payments",
                rule_kind="mandatory",
            ),
            _row(
                "ent_realvictim123",
                rule="The real victim rule, genuinely unrelated to payments.",
                applies_when="a condition that should get its own line",
                rule_kind="advisory",
                title="Real victim rule",
            ),
        ] + [
            # Padding: enough additional NEW mandatory rows, each with a
            # long body, that BUDGET_CHARS=9000 for the delta genuinely
            # overflows — mandatory-first ordering keeps ent_attacker001 and
            # every ent_pad### ahead of the advisory ent_realvictim123, so
            # it is the one actually dropped by "(N more ... omitted)".
            _row(
                f"ent_pad{i:03d}",
                rule="A brand new mandatory rule with a reasonably long body "
                     "of text so the delta renders down to only a few in full.",
                applies_when=f"new padding condition {i}",
                rule_kind="mandatory",
                title=f"Padding rule {i}",
            )
            for i in range(60)
        ]
        result = _run(HOOK, REPO_ROOT, project_dir, "sess-10", base_url=base_url)
        assert result.returncode == 0
        assert "more changed rule(s) omitted for space" in result.stdout, (
            "this batch must overflow the delta budget for the test to be "
            "meaningful"
        )
        assert "ent_attacker001" in result.stdout, (
            "the attacker row itself must be rendered for this test to be "
            "meaningful — its forged bracket is only a live threat if it "
            "actually reaches stdout"
        )
        assert "[ent_realvictim123]" in result.stdout, (
            "sanity check: the forged bracket citing ent_realvictim123 "
            "really is present in the rendered text (inside "
            "ent_attacker001's own body), so this test is exercising the "
            "exact string Falco's scanner-based primitive would see"
        )
        # ent_realvictim123 must have been genuinely omitted as its OWN row
        # (no "- When a condition that should get its own line: ... "
        # summary line) — only the forged mention inside the attacker's
        # body should be present.
        assert "a condition that should get its own line" not in result.stdout, (
            "ent_realvictim123 must not have gotten its own real index "
            "line for this test to be meaningful"
        )

        delivered = _delivered_ids(project_dir, "sess-10")
        assert "ent_attacker001" in delivered, "the real mandatory row must be delivered"
        assert "ent_realvictim123" not in delivered, (
            "ent_realvictim123 was marked delivered even though it never "
            "got its own rendered line — only a bracket forged inside "
            "ent_attacker001's own body mentioned it. This is exactly "
            "Falco's CONFIRMED finding (task ent_bd3fcf561449b6ebbabc36ca)."
        )

        # And because it was never actually delivered, it remains a
        # candidate on the next prompt — with the padding rows now
        # unchanged, the retry's much smaller delta has room to actually
        # render ent_realvictim123 for real this time, proving the retry
        # mechanism (not permanent exemption) is what recovers it.
        retry = _run(HOOK, REPO_ROOT, project_dir, "sess-10", base_url=base_url)
        assert retry.returncode == 0
        assert "a condition that should get its own line" in retry.stdout, (
            "ent_realvictim123 should be retried (and, with the padding "
            "rows now unchanged, actually fit) on the very next prompt — "
            f"got: {retry.stdout!r}"
        )
        assert "ent_realvictim123" in _delivered_ids(project_dir, "sess-10"), (
            "ent_realvictim123 was genuinely rendered on retry and should "
            "now be recorded as delivered for real"
        )


# ---------------------------------------------------------------------------
# Automated task-notification turns make no fetch; operator prompts still do.
# ---------------------------------------------------------------------------
_NOTIFICATION = (
    "<task-notification>\n<task-id>bg-1</task-id>\n<status>completed</status>\n"
    "<summary>Background command finished</summary>\n</task-notification>"
)


def _run_prompt(project_dir: Path, session_id: str, base_url: str, prompt: str):
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin",
        "ATELES_POLICY_CACHE_TTL_S": "0",
        "CLAUDE_PROJECT_DIR": str(project_dir),
        "NEOTOMA_BASE_URL": base_url,
    }
    payload = json.dumps({
        "session_id": session_id,
        "hook_event_name": "UserPromptSubmit",
        "prompt": prompt,
    })
    return subprocess.run(
        [sys.executable, HOOK], input=payload, capture_output=True, text=True,
        cwd=str(REPO_ROOT), env=env, timeout=15,
    )


@pytest.fixture
def counting_neotoma():
    class _Counting(_FakeNeotomaHandler):
        rows: list[dict] = []
        requests = 0

        def do_POST(self):  # noqa: N802
            type(self).requests += 1
            super().do_POST()

    handler = type("Handler", (_Counting,), {"rows": [], "requests": 0})
    port = _free_port()
    server = http.server.HTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", handler
    finally:
        server.shutdown()
        thread.join(timeout=5)


class TestNotificationTurnSkipsFetch:
    def test_notification_turn_makes_no_fetch_and_prints_nothing(self, counting_neotoma, project_dir):
        base_url, handler = counting_neotoma
        handler.rows = [_row("ent_a", rule="Rule A.", applies_when="always")]
        result = _run_prompt(project_dir, "sess-notify", base_url, _NOTIFICATION)
        assert result.returncode == 0
        assert result.stdout.strip() == ""
        assert handler.requests == 0

    def test_operator_prompt_still_fetches_and_delivers(self, counting_neotoma, project_dir):
        base_url, handler = counting_neotoma
        handler.rows = [_row("ent_a", rule="Rule A.", applies_when="always")]
        result = _run_prompt(project_dir, "sess-operator", base_url, "please check the build")
        assert result.returncode == 0
        assert handler.requests >= 1
        assert "ent_a" in result.stdout

    def test_skipped_notification_does_not_swallow_the_next_operator_delivery(
        self, counting_neotoma, project_dir
    ):
        base_url, handler = counting_neotoma
        handler.rows = [_row("ent_a", rule="Rule A.", applies_when="always")]
        _run_prompt(project_dir, "sess-mixed", base_url, "first operator prompt")
        handler.rows = [
            _row("ent_a", rule="Rule A.", applies_when="always"),
            _row("ent_b", rule="Rule B.", applies_when="always"),
        ]
        before = handler.requests
        skipped = _run_prompt(project_dir, "sess-mixed", base_url, _NOTIFICATION)
        assert skipped.stdout.strip() == ""
        assert handler.requests == before
        delivered = _run_prompt(project_dir, "sess-mixed", base_url, "next operator prompt")
        assert "ent_b" in delivered.stdout

    def test_operator_text_after_a_notification_still_fetches(self, counting_neotoma, project_dir):
        base_url, handler = counting_neotoma
        handler.rows = [_row("ent_a", rule="Rule A.", applies_when="always")]
        result = _run_prompt(
            project_dir, "sess-appended", base_url, _NOTIFICATION + "\nalso, merge it"
        )
        assert handler.requests >= 1
        assert "ent_a" in result.stdout


class TestIsTaskNotificationPrompt:
    @pytest.fixture(autouse=True)
    def _mod(self):
        sys.path.insert(0, str(Path(HOOK).parent))
        import session_rule_delivery as mod  # noqa: PLC0415
        self.check = mod.is_task_notification_prompt

    @pytest.mark.parametrize("prompt", [
        _NOTIFICATION,
        "  \n" + _NOTIFICATION + "\n",
        _NOTIFICATION + "\n" + _NOTIFICATION,
        _NOTIFICATION + "\n<system-reminder>\nharness note\n</system-reminder>\n",
    ])
    def test_notification_only_prompts_are_recognised(self, prompt):
        assert self.check(prompt) is True

    @pytest.mark.parametrize("prompt", [
        "",
        "please merge the PR",
        "what does <task-notification> mean?",
        "note: " + _NOTIFICATION,
        _NOTIFICATION + " and then deploy",
        _NOTIFICATION + "\ndeploy\n" + _NOTIFICATION,
        "<task-notification>\n<status>completed</status>\nunclosed, operator text",
        None,
        123,
    ])
    def test_operator_prompts_are_not_recognised(self, prompt):
        assert self.check(prompt) is False


# ---------------------------------------------------------------------------
# End to end with the cache on, and the paging-failure label.
# ---------------------------------------------------------------------------
@pytest.fixture
def policy_counting_neotoma():
    """Counts only agent_policy corpus queries (the GOVERNS-edge and
    agent-definition lookups are separate requests)."""
    class _Counting(_FakeNeotomaHandler):
        rows: list[dict] = []
        policy_queries = 0

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length)
            try:
                req = json.loads(raw or b"{}")
            except ValueError:
                req = {}
            if isinstance(req, dict) and req.get("entity_type") == "agent_policy":
                type(self).policy_queries += 1
            body = json.dumps({"entities": self.rows}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    handler = type("Handler", (_Counting,), {"rows": [], "policy_queries": 0})
    port = _free_port()
    server = http.server.HTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", handler
    finally:
        server.shutdown()
        thread.join(timeout=5)


class TestCacheEndToEnd:
    def test_two_hook_runs_share_one_corpus_read(self, policy_counting_neotoma, project_dir, tmp_path):
        base_url, handler = policy_counting_neotoma
        handler.rows = [_row("ent_a", rule="Rule A.", applies_when="always")]
        extra = {"ATELES_POLICY_CACHE_TTL_S": "120",
                 "ATELES_POLICY_CACHE_DIR": str(tmp_path / "policy-cache")}
        first = _run(HOOK, REPO_ROOT, project_dir, "sess-e2e-1", base_url=base_url, extra_env=extra)
        second = _run(HOOK, REPO_ROOT, project_dir, "sess-e2e-2", base_url=base_url, extra_env=extra)
        assert first.returncode == 0 and second.returncode == 0
        assert "ent_a" in first.stdout and "ent_a" in second.stdout
        assert handler.policy_queries == 1
        assert len(list((tmp_path / "policy-cache").glob("*.json"))) == 1


class TestPagingFailureLabel:
    def test_paging_failure_is_not_logged_as_unreachable(self, fake_neotoma, project_dir):
        base_url, handler = fake_neotoma
        handler.rows = [_row(f"ent_{i:04d}", applies_when="always") for i in range(300)]
        result = _run(HOOK, REPO_ROOT, project_dir, "sess-paging", base_url=base_url)
        assert result.returncode == 0
        assert result.stdout.strip() == ""
        assert "paging failed" in result.stderr
        assert "could not reach Neotoma" not in result.stderr
