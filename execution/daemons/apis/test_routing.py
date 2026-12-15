"""
Unit tests for Apis domain routing — both the task-text inference used by the
SSE/A2A dispatch path and the PR-path inference used by Loxia per-domain review.

Run with: pytest execution/daemons/apis/test_routing.py -v
"""

from __future__ import annotations

from pathlib import Path

import pytest

from routing import (
    ASSIGNED_TO_ROUTES,
    DOMAIN_ROUTES,
    HUMAN_OWNED,
    canonical_assignee,
    infer_domains_from_paths,
    infer_tags_from_text,
    resolve_reviewers,
    resolve_role,
    resolve_skill,
)

# ── Task-text routing (existing behavior — regression guard) ──────────────────


def test_assigned_to_wins_over_tags() -> None:
    assert resolve_skill(["health"], assigned_to="monedula") == "monedula"


def test_tag_fallback_when_assignee_unset() -> None:
    assert resolve_skill(["health"]) == "gorilla"


def test_apis_self_assignment_falls_back_to_tags() -> None:
    assert resolve_skill(["finance"], assigned_to="apis") == "monedula"


def test_text_inference_picks_finance() -> None:
    assert "finance" in infer_tags_from_text("Pay the rent invoice")


# ── PR-path → domain inference (new — Loxia per-domain routing) ───────────────


def test_finance_path_routes_to_monedula() -> None:
    paths = ["execution/daemons/monedula/handlers/wise_transfer.py"]
    assert infer_domains_from_paths(paths) == ["finance"]
    assert resolve_reviewers(paths) == ["monedula"]


def test_payment_keyword_in_path_routes_to_finance() -> None:
    assert resolve_reviewers(["lib/payment_profile.py"]) == ["monedula"]


def test_health_path_routes_to_gorilla() -> None:
    assert resolve_reviewers(["execution/daemons/gorilla/workout.py"]) == ["gorilla"]


def test_non_domain_path_has_no_specialist_reviewer() -> None:
    # Generalist/baseline-only paths must NOT pull in a domain reviewer; Loxia
    # covers them. resolve_reviewers returns [] (caller still runs Loxia).
    assert resolve_reviewers([".github/workflows/loxia-pr-review.yml"]) == []
    assert resolve_reviewers(["docs/pr_review_routing.md"]) == []


def test_multiple_domains_deduplicated_and_order_stable() -> None:
    paths = [
        "execution/daemons/monedula/monedula.py",  # finance
        "execution/daemons/gorilla/workout.py",  # health
        "lib/invoice_writer.py",  # finance again
    ]
    assert infer_domains_from_paths(paths) == ["finance", "health"]
    assert resolve_reviewers(paths) == ["monedula", "gorilla"]


def test_empty_changeset_returns_no_reviewers() -> None:
    assert resolve_reviewers([]) == []


# ── Agent-metadata path exclusion (PR #107 regression guard) ─────────────────
# docs/agents/<agent>.md and .claude/skills/<agent>/SKILL.md are generated
# mirrors/documentation — they carry no domain-code signal. A PR that only
# touches these files must not summon domain specialists; Loxia covers it.


def test_agent_doc_paths_do_not_summon_specialist() -> None:
    """Regression for PR #107 — mass agent-doc regeneration must not invite
    Monedula, Gorilla, or Fringilla as reviewers."""
    paths = [
        "docs/agents/monedula.md",
        "docs/agents/gorilla.md",
        "docs/agents/fringilla.md",
    ]
    assert infer_domains_from_paths(paths) == []
    assert resolve_reviewers(paths) == []


def test_skill_mirror_paths_do_not_summon_specialist() -> None:
    assert resolve_reviewers([".claude/skills/lanius/SKILL.md"]) == []


def test_mixed_agent_doc_and_real_code_selects_specialist() -> None:
    """When a PR touches both a doc mirror AND real domain code, the specialist
    IS selected — because of the code file, not the doc file."""
    paths = [
        "docs/agents/monedula.md",  # agent metadata — must be ignored
        "lib/payment_profile.py",  # real finance code — must select monedula
    ]
    assert resolve_reviewers(paths) == ["monedula"]


# ── #597: routing coverage for the 12 unreachable T4 agents ──────────────────
#
# Every one of these agents is fully built (complete prompt_markdown + rendered
# .claude/skills/<name>/SKILL.md mirror, loadable by skill_runner) and was
# unreachable purely because no tag named it. See ateles#597.
#
# NOTE: these routes are INERT until Apis's task-event subscription is restored
# (ateles#589) — a merged routing table does not by itself make dispatch work.


# The 13 work descriptions that resolved to NO owner (or the WRONG owner) on
# main, each with the agent that owns that role on the swarm roster.
PREVIOUSLY_UNOWNED: list[tuple[str, str]] = [
    ("Prepare tax return materials for 2025", "picus"),
    ("Draft a blog post about memory systems", "corvus"),
    ("Rewrite the headline and positioning on the landing page", "manucode"),
    ("Choose a brand colour palette", "aythya"),
    ("Plan the launch campaign for the new product", "ciconia"),
    ("Audit the README and onboarding path for new developers", "regulus"),
    ("Synthesize ICP from customer interviews", "hirundo"),
    ("Cut the v0.22 release", "struthio"),
    ("Run a session audit for compliance last week", "robin"),
    ("Escalate a constitution policy question", "columba"),
    ("Book a dentist appointment", "nucifraga"),
    ("Deliver the anchor customer milestone", "ploceus"),
    ("Update the CRM contact records", "sturnus"),
]


@pytest.mark.parametrize("text,expected", PREVIOUSLY_UNOWNED)
def test_previously_unowned_work_now_resolves(text: str, expected: str) -> None:
    tags = infer_tags_from_text(text)
    assert resolve_skill(tags) == expected, f"{text!r} -> {tags}"


def test_all_twelve_new_tags_are_routed() -> None:
    """Every tag #597 asked for exists and names its roster owner."""
    expected = {
        "tax": "picus",
        "content": "corvus",
        "copy": "manucode",
        "design": "aythya",
        "gtm": "ciconia",
        "devrel": "regulus",
        "customer_intel": "hirundo",
        "release": "struthio",
        "compliance": "robin",
        "policy": "columba",
        "personal": "nucifraga",
        "anchor_delivery": "ploceus",
        "crm": "sturnus",
    }
    for tag, owner in expected.items():
        assert DOMAIN_ROUTES.get(tag) == owner, tag


def test_every_domain_owner_is_addressable_by_name() -> None:
    """An agent that owns a domain must also be reachable via assigned_to.

    This is the drift guard: a tag added to DOMAIN_ROUTES without a matching
    ASSIGNED_TO_ROUTES entry would leave the owner reachable by inference but
    not by an explicit assignment from Sylvia/Turdus.
    """
    for tag, skill in DOMAIN_ROUTES.items():
        assert ASSIGNED_TO_ROUTES.get(skill) == skill, f"{tag} -> {skill}"
        assert resolve_skill([], assigned_to=skill) == skill


def test_specialist_tags_precede_generalist_tags() -> None:
    """Specialist domains must sort ahead of the cicada-owned generalists.

    resolve_skill takes the FIRST matching tag, so a specialist declared after
    `product`/`comms`/`agents` would be swallowed by the generalist.
    """
    order = list(DOMAIN_ROUTES)
    generalists = [t for t in order if DOMAIN_ROUTES[t] == "cicada"]
    specialists = [t for t in order if DOMAIN_ROUTES[t] != "cicada"]
    assert max(order.index(t) for t in specialists) < min(
        order.index(t) for t in generalists
    )


# ── Existing routing must not regress ────────────────────────────────────────

EXISTING_ROUTES: list[tuple[str, str]] = [
    ("Fix the deploy pipeline bug", "cicada"),
    ("Pay the rent invoice", "monedula"),
    ("Transfer this month's wage", "monedula"),
    ("Log my workout at the gym", "gorilla"),
    ("Quarterly review of fixed costs", "fringilla"),
    ("Reconcile the portfolio statements", "fringilla"),
    ("Free up disk space on the host", "cicada"),
    ("Add an entity schema migration to neotoma", "cicada"),
    ("Draft a reply email to the landlord", "cicada"),
]


@pytest.mark.parametrize("text,expected", EXISTING_ROUTES)
def test_existing_routes_do_not_regress(text: str, expected: str) -> None:
    tags = infer_tags_from_text(text)
    assert resolve_skill(tags) == expected, f"{text!r} -> {tags}"


# ── Over-broad patterns: what each tag must NOT claim ────────────────────────
#
# A tag that over-matches is a NEW silent misroute. `\baudit\b` routing "Audit
# the README" to fringilla (the financial analyst) is the defect #597 named:
# it reads as covered and would produce a confident answer from the wrong
# specialist. Every entry below is a description that must NOT carry the tag.

MUST_NOT_MATCH: list[tuple[str, str]] = [
    # the #597 headline defect
    ("Audit the README and onboarding path for new developers", "finance_analysis"),
    ("Security audit of the auth flow", "finance_analysis"),
    ("Audit accessibility of the dashboard", "finance_analysis"),
    ("Run a session audit for compliance last week", "finance_analysis"),
    ("Audit the routing test coverage", "finance_analysis"),
    # finance vs ordinary English
    ("Pay attention to the flaky test", "finance"),
    ("Update the payload parser", "finance"),
    # agents vs human intermediaries
    ("Email our insurance agent about the claim", "agents"),
    ("Talk to the real estate agent", "agents"),
    # health vs docs / ML
    ("Write training documentation for new hires", "health"),
    ("Model training pipeline is slow", "health"),
    # the second #597 misroute
    ("Install certificate for Social Security", "comms"),
    # new tags must not over-claim
    ("Copy the config file to the new host", "copy"),
    ("Design the database schema", "design"),
    ("Design the retry backoff algorithm", "design"),
    ("Release the deposit back to the tenant", "release"),
    ("Release the hold on the booking", "release"),
    ("Update the job post description", "content"),
    ("Fix the postgres connection", "content"),
    ("Fix the tax calculation rounding bug in the invoice module", "personal"),
    ("Set the retention policy on the log bucket", "policy"),
    ("Plan the office migration", "neotoma"),
    ("Build a relationship with the anchor customer", "ops"),
]


@pytest.mark.parametrize("text,forbidden", MUST_NOT_MATCH)
def test_tags_do_not_overmatch(text: str, forbidden: str) -> None:
    tags = infer_tags_from_text(text)
    assert forbidden not in tags, f"{text!r} over-matched {forbidden}: {tags}"


# ── The body argument (ateles#607 qa lens) ──────────────────────────────────
#
# Both production callers pass a BODY — apis.py `_infer_tags_from_text(title,
# body)` and a2a_executor.py `infer_tags_from_text(title, body)` — while every
# corpus above passes a title alone. That gap hid a guard wide enough to fire on
# an incidental body word:
#
#   ("Reconcile the portfolio statements", "Numbers are in the shared docs
#    folder.")                                  -> [] (route lost entirely)
#   ("Reconcile the Q3 portfolio", "Cross-check against the invoice test
#    data.")                                    -> ['finance'] -> MONEDULA
#
# The second is the worse half: a reconciliation task reaching the payment
# EXECUTOR — a brand-new silent misroute created by the fix for silent
# misroutes. Guards are now bound to the ambiguous word they qualify, and these
# cases pin that a body cannot steal or destroy a route the title earned.

BODY_MUST_NOT_CHANGE_ROUTE: list[tuple[str, str, str]] = [
    (
        "Reconcile the portfolio statements",
        "Numbers are in the shared docs folder.",
        "fringilla",
    ),
    (
        "Reconcile the Q3 portfolio",
        "Cross-check against the invoice test data.",
        "fringilla",
    ),
    (
        "Quarterly review of fixed costs",
        "See the onboarding docs and the accessibility notes for context.",
        "fringilla",
    ),
    (
        "Pay the rent invoice",
        "The tests for this live in the docs folder.",
        "monedula",
    ),
]


@pytest.mark.parametrize("title,body,expected", BODY_MUST_NOT_CHANGE_ROUTE)
def test_body_context_does_not_steal_the_title_route(
    title: str, body: str, expected: str
) -> None:
    """An incidental word in the body must not suppress the title's domain."""
    tags = infer_tags_from_text(title, body)
    assert resolve_skill(tags) == expected, f"{title!r} + {body!r} -> {tags}"


@pytest.mark.parametrize("text,expected", EXISTING_ROUTES + PREVIOUSLY_UNOWNED)
def test_routes_hold_when_the_body_carries_the_text(text: str, expected: str) -> None:
    """The same corpus through the two-argument production signature.

    Every caller passes a body; a corpus that only ever passes a title cannot
    catch a defect in how the two are combined.
    """
    assert resolve_skill(infer_tags_from_text(text, "")) == expected
    assert resolve_skill(infer_tags_from_text("", text)) == expected


@pytest.mark.parametrize("text,forbidden", MUST_NOT_MATCH)
def test_over_broad_guards_hold_from_the_body_too(text: str, forbidden: str) -> None:
    """A guard that only works on titles is not a guard."""
    assert forbidden not in infer_tags_from_text("", text), text


def test_unmatched_task_surfaces_as_unowned() -> None:
    """No route is better than a wrong route.

    resolve_skill returns None rather than falling through to a loose match, and
    apis.dispatch_task turns that None into BLOCKED + a BLOCKER page — visibly
    unowned. A misrouted task looks handled and never surfaces.
    """
    for text in (
        "Water the plants on the terrace",
        "Ponder the meaning of the universe",
    ):
        assert resolve_skill(infer_tags_from_text(text)) is None, text


# ── assigned_to canonicalization (ateles#682) ────────────────────────────────
#
# Stored tasks carry the same owner written several ways. These lock the
# reduction to the one form ASSIGNED_TO_ROUTES is keyed by, and — more
# importantly — lock the two behaviours a wrong reduction would silently break:
# an AAuth-suffixed owner must still route, and a sentinel must read as absence.


@pytest.mark.parametrize(
    "raw,expected",
    [
        # Absence, spelled every way it appears in stored data.
        (None, None),
        ("", None),
        ("   ", None),
        ("unassigned", None),
        ("Unassigned", None),
        ("N/A", None),
        # Mechanical variation on a real owner.
        ("cicada", "cicada"),
        ("Cicada", "cicada"),
        ("  CICADA  ", "cicada"),
        # AAuth subject forms — the local part IS the agent name.
        ("corvus@ateles-swarm", "corvus"),
        ("corvus@ateles", "corvus"),
        ("Corvus@Ateles-Swarm", "corvus"),
        # Not an agent: reduced in form, never guessed at or dropped.
        ("Mark", "mark"),
        ("neotoma coding agent", "neotoma coding agent"),
    ],
)
def test_canonical_assignee_reduces_form_without_inventing_owners(
    raw: str | None, expected: str | None
) -> None:
    assert canonical_assignee(raw) == expected


@pytest.mark.parametrize(
    "raw", ["corvus@ateles-swarm", "corvus@ateles", "Corvus", " corvus "]
)
def test_aauth_and_case_variants_route_like_the_bare_name(raw: str) -> None:
    """Every spelling of an owner must reach that owner's skill.

    Before canonicalization `corvus@ateles-swarm` resolved to None and fell
    through to tag inference — an owner the creating agent had explicitly named
    was silently ignored.
    """
    assert resolve_skill([], assigned_to=raw) == resolve_skill([], assigned_to="corvus")


def test_sentinel_assignee_is_absence_not_an_owner() -> None:
    """"unassigned" must behave exactly like an empty field.

    It is worse than absence when treated as a value: it is truthy, so it
    satisfies a `bool(assigned_to)` owner check while naming nobody. Tag
    inference must still get its turn, exactly as it does for an empty field.
    """
    assert resolve_skill([], assigned_to="unassigned") is None
    assert resolve_skill(["finance"], assigned_to="unassigned") == resolve_skill(
        ["finance"], assigned_to=None
    )


# ── unrecognized assignees must NOT fall through to tags (ateles#702) ────────
#
# This block replaces `test_unknown_assignee_still_falls_through_to_tags`, which
# asserted the fallthrough as intended behaviour and so pinned the bug: it
# passed for exactly as long as the defect existed. The fallthrough IS the
# silent misroute that resolve_skill's own docstring disclaimed.


@pytest.mark.parametrize(
    "assignee",
    # Real roster agents that own no domain must keep their explicit owner.
    ["pavo", "apus", "turdus", "waxwing", "lanius", "sylvia", "tyto", "formica"],
)
def test_unrouted_roster_agent_does_not_reach_the_payment_executor(
    assignee: str,
) -> None:
    """The blast-radius case, asserted as the misroute rather than around it.

    A finance-tagged task assigned to ANY non-domain-owning agent used to fall
    through to `DOMAIN_ROUTES["finance"]` and reach `monedula`, the payment
    EXECUTOR. Naming monedula explicitly is the point: a test that merely
    checked a known-good assignee routes correctly passes against the live bug.
    """
    assert resolve_skill(["finance"], assigned_to=assignee) != "monedula"
    assert resolve_skill(["finance"], assigned_to=assignee) == assignee


def test_pm_assignee_does_not_become_a_code_change() -> None:
    """`pavo` (PM) + a product tag used to resolve to `cicada`, the issue worker.

    A design task silently became a code change by a different agent.
    """
    assert resolve_skill(["product"], assigned_to="pavo") != "cicada"
    assert resolve_skill(["product"], assigned_to="pavo") == "pavo"


@pytest.mark.parametrize("assignee", ["vanellus", "sitta", "struthio"])
def test_non_domain_roles_route_to_themselves(assignee: str) -> None:
    assert resolve_skill(["finance"], assigned_to=assignee) == assignee


@pytest.mark.parametrize("assignee", ["not-on-roster", "gryllus"])
def test_unroutable_assignee_never_replaces_owner_with_tag(assignee: str) -> None:
    assert resolve_skill(["finance"], assigned_to=assignee) is None


def test_every_roster_role_with_skill_routes() -> None:
    root = Path(__file__).resolve().parents[3]
    for role_file in (root / "docs" / "agents").glob("*.md"):
        role = role_file.stem
        if role == "apis":  # Dispatcher self-assignment is an ownership sentinel.
            continue
        if (root / ".claude" / "skills" / role / "SKILL.md").is_file():
            if "dispatchable: false" in role_file.read_text(encoding="utf-8"):
                assert resolve_skill([], assigned_to=role) is None
            else:
                assert resolve_skill([], assigned_to=role) == role


def test_new_roster_role_needs_no_route_table_edit(tmp_path: Path) -> None:
    from routing import _assigned_to_routes

    agents = tmp_path / "docs" / "agents"
    agents.mkdir(parents=True)
    skills = tmp_path / ".claude" / "skills" / "newagent"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text("# newagent\n", encoding="utf-8")
    record = agents / "newagent.md"
    record.write_text(
        "---\nname: newagent\nstatus: active\n---\n", encoding="utf-8"
    )
    assert _assigned_to_routes(tmp_path) == {"newagent": "newagent"}
    record.write_text(
        "---\nname: newagent\nstatus: active\ndispatchable: false\n---\n",
        encoding="utf-8",
    )
    assert _assigned_to_routes(tmp_path) == {}
    record.write_text(
        "---\nname: newagent\nstatus: retired\n---\n", encoding="utf-8"
    )
    assert _assigned_to_routes(tmp_path) == {}
    record.write_text(
        "---\nname: newagent\nstatus: active\n---\n", encoding="utf-8"
    )
    (skills / "SKILL.md").unlink()
    assert _assigned_to_routes(tmp_path) == {}


def test_unknown_assignee_is_terminal_not_a_lookup_miss() -> None:
    """An owner nobody can spawn must block visibly, not be silently replaced.

    Contrast with an ABSENT assignee, where tag inference is correct: the
    difference between "no owner named" and "an owner named that we cannot
    resolve" is exactly what the old code collapsed.
    """
    assert resolve_skill(["finance"], assigned_to="not-on-roster") is None
    # ...while genuine absence still infers.
    assert resolve_skill(["finance"], assigned_to=None) == "monedula"


def test_human_assignee_is_owned_not_unowned() -> None:
    """`operator` is a valid owner, not an unknown name.

    It must be distinguishable from `None` so dispatch can park it for the
    operator instead of paging about it as an unroutable defect.
    """
    assert resolve_skill(["engineering"], assigned_to="operator") == HUMAN_OWNED
    assert resolve_skill(["engineering"], assigned_to=" Operator ") == HUMAN_OWNED
    # Never a spawnable skill, and never a fake agent in the routing table.
    assert HUMAN_OWNED not in ASSIGNED_TO_ROUTES
    assert HUMAN_OWNED not in DOMAIN_ROUTES.values()


def test_env_operator_login_is_human_owned(monkeypatch) -> None:
    """Operator identity is env-sourced — never a hardcoded login in routing.py."""
    monkeypatch.setenv("APIS_OPERATOR_LOGIN", "Some-Operator")
    assert resolve_skill(["finance"], assigned_to="some-operator") == HUMAN_OWNED
    # A login absent from env is NOT silently treated as human-owned.
    assert resolve_skill(["finance"], assigned_to="someone-else") is None


def test_role_and_skill_agree_on_all_three_outcomes() -> None:
    """resolve_role mirrors resolve_skill across the full three-way contract."""
    for tags, assignee in (
        (["finance"], "monedula"),
        (["finance"], "operator"),
        (["finance"], "not-on-roster"),
        (["finance"], None),
    ):
        assert resolve_role(tags, assigned_to=assignee) == resolve_skill(
            tags, assigned_to=assignee
        )


# ── unmapped tags must not suppress inference (ateles#702, defect b) ──────────


def test_bookkeeping_tags_do_not_suppress_text_inference() -> None:
    """Tags that route nowhere are the same state of knowledge as no tags.

    Reproduced on this plan's own step-1 task: a well-formed task
    (action_type=fix, confidence=0.9) carrying five bookkeeping tags blocked,
    because `dispatch_task` only consulted the text when `tags` was EMPTY. Tags
    a human wrote for their own filing are not a routing decision, so having
    them was strictly worse than having none.

    This asserts the routing table's half of the fix — that none of those tags
    maps to a route, so inference is the only thing that can rescue the task.
    `test_noowner_escalation` asserts the dispatcher half through dispatch_task.
    """
    stored = ["apis", "swarm", "gates", "observability", "ateles-682"]
    assert resolve_skill(stored) is None, "a stored tag unexpectedly routes"
    inferred = infer_tags_from_text("Make swarm dispatch gates observable")
    assert resolve_skill(inferred) is not None, "inference cannot rescue the task"


@pytest.mark.parametrize(
    "title",
    [
        "Add dispatch gate sequencing to workflow_definition",
        "Route tasks by claim predicate instead of assigner",
        "Make swarm dispatch gates observable",
    ],
)
def test_swarm_mechanics_work_is_routable(title: str) -> None:
    """Work ON the dispatcher must itself be dispatchable.

    Added from measured misses: the first two inferred NO tags at all, so a
    task about the routing table could not be routed by the routing table.
    """
    assert resolve_skill(infer_tags_from_text(title)) is not None, title


@pytest.mark.parametrize(
    "text",
    [
        "Gate the release behind a manual approval",
        "Claim expenses for the trip",
        "Find the best route to the airport",
    ],
)
def test_swarm_mechanics_pattern_does_not_overmatch(text: str) -> None:
    """The new terms are qualified, not bare — ordinary English must not match.

    "gate", "route" and "claim" alone are exactly the over-broad single words
    this module's own docstring warns produce silent misroutes.
    """
    assert "agents" not in infer_tags_from_text(text), text


# ── session ownership: the four-way contract ─────────────────────────────────


def test_session_assignee_is_session_owned_not_unroutable() -> None:
    from routing import SESSION_OWNED

    assert resolve_skill([], assigned_to="Codex session billing") == SESSION_OWNED
    assert resolve_role([], assigned_to="Codex session billing") == SESSION_OWNED


def test_session_owner_without_assignee_is_session_owned_and_beats_tags() -> None:
    from routing import SESSION_OWNED

    assert resolve_skill([], owner="ateles session") == SESSION_OWNED
    assert resolve_skill(["ops"], owner="Codex session") == SESSION_OWNED
    assert resolve_skill(["ops"], assigned_to="unassigned", owner="Codex session") == SESSION_OWNED
    assert resolve_role(["ops"], owner="Codex session") == SESSION_OWNED


# Every spelling the two readers must agree on. Includes the dispatcher's own
# name, which is an assignee in form but names no owner.
_PARITY_ASSIGNEES = (
    None,
    "",
    "  ",
    "unassigned",
    "TBD",
    "apis",
    "APIS",
    " Apis ",
    "apis@ateles",
    "Apis@ateles-swarm",
    "@ateles-swarm",
    "operator",
    "Jane Doe",
    "Session Bank",
    "Claude Martin",
    "apis session",
    "Codex session billing",
    "ateles session",
    "coordinator chat0a1b2c3d",
    "Codex session@ateles-swarm",
    "ateles session@ateles-swarm",
    "apis@ateles-swarm@ateles-swarm",
    "apis@ateles@ateles-swarm",
    "unassigned@ateles-swarm",
    "none@ateles",
    "ateles session@ateles-swarm@ateles",
)
_PARITY_OWNERS = (
    None,
    "",
    "operator",
    "Jane Doe",
    "Session Bank",
    "Codex session",
    "ateles session",
    "coordinator chat0a1b2c3d",
)


@pytest.mark.parametrize("tags", [[], ["ops"]])
def test_router_and_shared_reader_agree_on_every_assignee_and_owner(tags) -> None:
    """The dispatcher and the delivery check must never answer differently.

    A task the router leaves as filed but the delivery check does not call
    session-owned gets neither the block nor the due-date finding: it vanishes.
    """
    from lib.daemon_runtime.task_ownership import session_owned
    from routing import ASSIGNED_TO_ROUTES, SESSION_OWNED

    assignees = (*_PARITY_ASSIGNEES, *sorted(ASSIGNED_TO_ROUTES))
    # `dispatch_task` reduces the assignee before asking the router; the delivery
    # check hands over the stored value. Both forms must give the same answer.
    disagreements = [
        (form, owner)
        for assignee in assignees
        for form in (assignee, canonical_assignee(assignee))
        for owner in _PARITY_OWNERS
        if (resolve_skill(tags, assigned_to=form, owner=owner) == SESSION_OWNED)
        != session_owned(assignee, owner)
    ]
    assert disagreements == []


@pytest.mark.parametrize("tags", [[], ["ops"]])
def test_router_and_decision_queue_agree_on_every_assignee_and_owner(
    tags, monkeypatch
) -> None:
    """The operator's daily count must not disagree with the dispatcher.

    A hold on a task the router leaves to a session is that session's, not a
    decision waiting on the operator, and a hold on anyone else's task is not to
    be filed away as a session's. The queue reads the raw stored values.
    """
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import decision_queue as dq
    from routing import ASSIGNED_TO_ROUTES, SESSION_OWNED

    reason = dq.AUTOMATIC_REASON_PREFIXES[0]
    brief = {
        "handler": dq.GATE_HANDLER,
        "checkpoint_name": dq.GATE_CHECKPOINT_NAME,
        "gate_action": sorted(dq.GATE_ACTIONS)[0],
        "reason": reason,
    }

    def queue_says_session(assignee, owner) -> bool:
        task = {
            "status": "awaiting_approval",
            "blocked_reason": reason,
            "title": "Tidy a helper",
            "assigned_to": assignee,
            "owner": owner,
        }
        return (
            dq.classify_one(
                brief, task, has_newer_open=False, person_owners=frozenset()
            )
            == dq.LIVE_SESSION_OWNED
        )

    disagreements = [
        (assignee, owner)
        for assignee in (*_PARITY_ASSIGNEES, *sorted(ASSIGNED_TO_ROUTES))
        for owner in _PARITY_OWNERS
        if (resolve_skill(tags, assigned_to=assignee, owner=owner) == SESSION_OWNED)
        != queue_says_session(assignee, owner)
    ]
    assert disagreements == []


@pytest.mark.parametrize(
    "dispatcher", ["apis", "APIS", " Apis ", "apis@ateles", "Apis@ateles-swarm"]
)
def test_task_assigned_to_the_dispatcher_is_decided_by_owner(dispatcher) -> None:
    from lib.daemon_runtime.task_ownership import session_owned
    from routing import SESSION_OWNED

    assert resolve_skill([], assigned_to=dispatcher, owner="Codex session") == SESSION_OWNED
    assert session_owned(dispatcher, "Codex session")
    assert resolve_skill([], assigned_to=dispatcher, owner="Jane Doe") is None
    assert not session_owned(dispatcher, "Jane Doe")


def test_owner_never_overrides_a_real_assignee() -> None:
    from routing import HUMAN_OWNED

    assert resolve_skill([], assigned_to="cicada", owner="Codex session") == "cicada"
    assert resolve_skill([], assigned_to="operator", owner="Codex session") == HUMAN_OWNED
    # Hard stop unchanged: a named non-agent, non-person, non-session assignee.
    assert resolve_skill(["ops"], assigned_to="Jane Doe", owner="Codex session") is None
    assert resolve_skill(["ops"], assigned_to="root", owner="Codex session") is None


def test_non_session_owner_is_ignored_and_tags_still_route() -> None:
    assert resolve_skill([], owner="meeting: acme") is None
    assert resolve_skill(["ops"], owner="meeting: acme") == resolve_skill(["ops"])


def test_sentinel_assignees_are_the_shared_set() -> None:
    import routing
    from lib.daemon_runtime.task_ownership import SENTINEL_ASSIGNEES

    assert routing.SENTINEL_ASSIGNEES is SENTINEL_ASSIGNEES


def test_area_lead_session_assignee_is_session_owned() -> None:
    from routing import SESSION_OWNED

    assert resolve_skill([], assigned_to="claude-theodore-lead") == SESSION_OWNED
    assert resolve_skill([], assigned_to="codex-recordings-desk") == SESSION_OWNED
    assert resolve_skill([], assigned_to="Claude") != SESSION_OWNED
