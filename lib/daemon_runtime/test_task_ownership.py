"""The session-ownership recognizer: what it must and must not match."""

from __future__ import annotations

import pytest

from lib.daemon_runtime.task_ownership import (
    SENTINEL_ASSIGNEES,
    SESSION_WORDS,
    canonical_assignee,
    names_a_session,
    session_owned,
)

SESSIONS = [
    "Codex session billing",
    "Codex session",
    "reports session (Claude Code)",
    "session subagent (web session)",
    "session-subagent",
    "session-root",
    "subagent",
    "claude:acme-session-subagent",
    "Claude session 'reports' (local_ab12cd34)",
    "codex-subagent:parents_meeting",
    "codex_subagent:lens_review",
    "codex:/root/audit_reviewer",
    "codex",
    "operator_session",
    "claude-code-session",
    "ateles session",
    "coordinator: Claude Code platform session (worktree x); operator ruling relayed by another session",
    "Codex coordinator0a1b2c3d-1111-2222-3333-444444444444",
    "codex:0a1b2c3d-1111-2222-3333-444444444444",
    "Foundation coordinator0a1b2c3d-1111-2222-3333-444444444444",
    "Coordinator Codex 0a1b2c3d-1111",
    "Root0a1b2c3d coordinator; independent reviewer",
    "Codex street coordinator chat0a1b2c3d-1111-2222-3333-444444444444",
    "Codex reliability chat 0a1b2c3d-1111",
    "root0a1b2c3d",
    "root 0a1b2c3d",
    "session",
    "session-email-review",
    "harness subagent (opus)",
    "Codex root",
    "codex_resume_audit",
    "Foundation coordinator 0a1b2c3d-1111",
    "theodore session (Claude Code)",
    "local_117abff0-4498-445c-858d-2c9da04b86a1",
    "constara (Claude local_77de7679)",
    "Logik client lead — Claude Code (from 2026-11-12, under ateles inbox "
    "local_117abff0-4498-445c-858d-2c9da04b86a1); previously Codex 01a186bf",
    "Platform lead",
    "Finances lead",
    "Platform desk",
]

# A session verdict silences the dispatcher's only escalation, so a person, a
# vendor, a job title or prose holding one marker word must stay unroutable.
SINGLE_MARKER_WORD_IS_NOT_A_SESSION = [
    "Claude Martin",
    "claude",
    "Marcus Chat",
    "chat",
    "Customer chat support",
    "Chat support vendor",
    "pavo chat",
    "Session Bank",
    "operator session notes",
    "a session took this on",
    "Marketing coordinator",
    "pavo lead",
    "cicada desk",
    "coordinator",
    "Existing platform coordinator; maintenance queue",
    "operator (separate session)",
    "operator (not performable in-session)",
    # Ordinary words spelled in a-f are not ids.
    "coordinator facade",
    "chat decade",
    "root facade",
    # `local` is a session marker only with an id.
    "local",
    "local facade",
    "local clinic",
    "Claude local office",
    "local 2026",
]

NOT_SESSIONS = [
    "",
    None,
    42,
    "root",
    "swarm",
    "payments",
    "planner",
    "ateles",
    "pavo",
    "operator",
    "mark",
    "Jane Doe",
    "meeting: acme",
    "pavo independent SOURCE lens",
    "Lanius source assessment; root coordinates recording",
    "falco independent review; root verifies",
    "operator confirms identity and assigns license; Codex provisions and verifies",
    "Operator rehearsal now; later reconcile through the governed path",
    "operator, Jane Doe, John Roe",
    "swarm (draft); operator (review and approval)",
]


@pytest.mark.parametrize("value", SESSIONS)
def test_names_a_session(value):
    assert names_a_session(value) is True


@pytest.mark.parametrize("value", SESSIONS)
def test_every_accepted_session_contains_a_search_word(value):
    # A server-side `contains` narrowing on SESSION_WORDS must never miss a
    # value the recognizer accepts.
    assert names_a_session(value) is True
    assert any(word in value.lower() for word in SESSION_WORDS)


def test_session_words_are_lowercase_sorted_and_unique():
    assert list(SESSION_WORDS) == sorted(set(SESSION_WORDS))
    assert all(w == w.lower() for w in SESSION_WORDS)
    assert {"session", "subagent", "codex", "root", "lead", "desk"} <= set(SESSION_WORDS)


@pytest.mark.parametrize("value", NOT_SESSIONS)
def test_does_not_name_a_session(value):
    assert names_a_session(value) is False


@pytest.mark.parametrize("value", SINGLE_MARKER_WORD_IS_NOT_A_SESSION)
def test_one_marker_word_alone_does_not_name_a_session(value):
    assert names_a_session(value) is False


def test_session_owned_assignee_decides_alone():
    assert session_owned("Codex session billing", None)
    # An assignee naming someone else: owner is not consulted.
    assert not session_owned("Jane Doe", "Codex session")
    assert not session_owned("pavo", "ateles session")


def test_session_owned_falls_back_to_owner_when_assignee_absent():
    assert session_owned(None, "Codex session")
    assert session_owned("", "Codex session")
    for sentinel in SENTINEL_ASSIGNEES:
        assert session_owned(sentinel, "Codex session")
    assert not session_owned(None, "meeting: acme")
    assert not session_owned(None, None)


@pytest.mark.parametrize(
    "dispatcher",
    ["apis", "APIS", " Apis ", "apis@ateles", "Apis@ateles-swarm", "@ateles-swarm"],
)
def test_session_owned_reads_the_dispatcher_as_no_assignee(dispatcher):
    assert session_owned(dispatcher, "Codex session")
    assert not session_owned(dispatcher, "Jane Doe")
    assert not session_owned(dispatcher, None)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("apis@ateles-swarm@ateles-swarm", "apis"),
        ("apis@ateles@ateles-swarm", "apis"),
        ("cicada @ateles-swarm", "cicada"),
        ("unassigned@ateles-swarm", None),
        ("None@ateles", None),
        ("@ateles@ateles-swarm", None),
        ("Codex session@ateles", "codex session"),
    ],
)
def test_canonical_assignee_reduces_all_the_way_in_one_pass(value, expected):
    # The dispatcher reduces and the router reduces again, while the delivery
    # check reduces once. A second pass must change nothing, or they disagree.
    assert canonical_assignee(value) == expected
    assert canonical_assignee(canonical_assignee(value)) == expected


@pytest.mark.parametrize(
    "value", [7, ["Codex session"], {"name": "Codex session"}, True]
)
def test_non_string_assignee_counts_as_absent(value):
    assert canonical_assignee(value) is None
    assert session_owned(value, "Codex session")
    assert not session_owned(value, None)


import pytest as _pytest_lead


@_pytest_lead.mark.parametrize("value", [
    "claude-theodore-lead", "Claude finances lead", "claude_ateles_lead",
    "claude-recordings-desk", "ops codex recordings desk", "CLAUDE-ateles-LEAD",
    "Claude finances lead (since 2026-11-12)",
    # Accepted: a person plus a role reads as a session (quiet direction).
    "Claude Martin lead",
])
def test_harness_marker_area_and_role_names_a_session(value):
    assert names_a_session(value)


def test_codex_leading_names_are_sessions():
    assert names_a_session("codex-recordings-desk")
    assert names_a_session("Codex lead")


@_pytest_lead.mark.parametrize("value", [
    "Claude", "Claude Martin", "desk", "Lead Claude",
    "Claude Leadbetter", "Claude Desk", "Claude lead", "x claude lead",
    "Claude Martin, Lead Engineer", "Claude Dupont, team lead",
])
def test_marker_or_role_word_alone_names_no_session(value):
    assert not names_a_session(value)


def _write_skill(root, name, frontmatter):
    skill = root / ".claude" / "skills" / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n\n# {name}\n")


def test_workflow_skill_is_not_an_agent_role(tmp_path, monkeypatch):
    """A workflow skill such as `loop-start` has a SKILL.md but is no agent.

    Admitting it would let a task assigned to `loop-start` route to Apis as a
    spawnable owner, and would hide `Loop-start lead` from session recognition.
    """
    from lib.daemon_runtime.task_ownership import available_agent_roles

    _write_skill(tmp_path, "pavo", "entity_type: agent_definition\nname: pavo")
    _write_skill(tmp_path, "loop-start", "name: loop-start\nuser_invocable: true")
    # The marker must sit in the frontmatter, not merely appear in the body.
    body = tmp_path / ".claude" / "skills" / "intake"
    body.mkdir(parents=True)
    (body / "SKILL.md").write_text(
        "---\nname: intake\n---\n\nentity_type: agent_definition\n"
    )
    monkeypatch.setenv("ATELES_REPO_PATH", str(tmp_path))

    assert available_agent_roles() == frozenset({"pavo"})


def test_live_roster_excludes_workflow_skills():
    """The checkout's own roster: agents in, workflow skills out."""
    from lib.daemon_runtime.task_ownership import available_agent_roles

    roles = available_agent_roles()
    assert {"pavo", "cicada", "accipiter"} <= roles
    assert not {"loop-start", "intake", "commit", "update-plan"} & roles


def test_unreadable_skill_file_admits_no_role(tmp_path, monkeypatch):
    from lib.daemon_runtime.task_ownership import available_agent_roles

    skill = tmp_path / ".claude" / "skills" / "pavo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(b"---\nentity_type: agent_definition\xff\n---\n")
    monkeypatch.setenv("ATELES_REPO_PATH", str(tmp_path))

    assert available_agent_roles() == frozenset()


def _write_mirror(root, name, heading, frontmatter_extra=""):
    skill = root / ".claude" / "skills" / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        f"<!-- generated -->\n\n---\nentity_type: agent_definition\nname: {name}\n"
        f"{frontmatter_extra}---\n\n# {heading}\n\nNOT yet active.\n"
    )


def test_only_active_or_undeclared_roles_are_available(tmp_path, monkeypatch):
    """A mirror declaring `planned` (heading or frontmatter) is no dispatchable role."""
    from lib.daemon_runtime.task_ownership import available_agent_roles

    _write_mirror(tmp_path, "pavo", "Pavo — PM")
    _write_mirror(tmp_path, "cicada", "Cicada", "status: active\n")
    _write_mirror(tmp_path, "concierge", "Concierge — Scheduling (DRAFT — status: planned)")
    _write_mirror(tmp_path, "ops", "Ops", "status: planned\n")
    _write_mirror(tmp_path, "odd", "Odd (status: )")
    monkeypatch.setenv("ATELES_REPO_PATH", str(tmp_path))

    assert available_agent_roles() == frozenset({"pavo", "cicada"})


def test_live_roster_excludes_planned_roles():
    """concierge and ops declare `status: planned` in their own mirrors."""
    from lib.daemon_runtime.task_ownership import available_agent_roles

    roles = available_agent_roles()
    assert not {"concierge", "ops"} & roles
    assert {"pavo", "cicada"} <= roles


def test_planned_agent_name_is_not_a_session_area(tmp_path, monkeypatch):
    """A planned agent is still an agent name: `Concierge lead` stays reported."""
    from lib.daemon_runtime.task_ownership import names_a_session

    _write_mirror(tmp_path, "concierge", "Concierge (DRAFT — status: planned)")
    monkeypatch.setenv("ATELES_REPO_PATH", str(tmp_path))

    assert not names_a_session("Concierge lead")
    assert names_a_session("Platform lead")


def test_missing_roster_does_not_make_area_leads_sessions(tmp_path, monkeypatch):
    """No readable roster: a role-shaped name cannot be ruled an area."""
    from lib.daemon_runtime.task_ownership import (
        available_agent_roles, names_a_session, session_owned,
    )

    monkeypatch.setenv("ATELES_REPO_PATH", str(tmp_path / "absent"))

    assert available_agent_roles() == frozenset()
    assert not names_a_session("Platform lead")
    assert not names_a_session("pavo desk")
    assert not session_owned("Platform lead", None)
    assert not session_owned(None, "Finances lead")
    # Recognition that does not consult the roster is unchanged.
    assert names_a_session("claude-theodore-lead")


def test_unreadable_skill_file_does_not_make_area_leads_sessions(tmp_path, monkeypatch):
    """One undecodable SKILL.md may be the agent the name refers to."""
    from lib.daemon_runtime.task_ownership import names_a_session

    _write_mirror(tmp_path, "cicada", "Cicada")
    skill = tmp_path / ".claude" / "skills" / "pavo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_bytes(b"---\nentity_type: agent_definition\xff\n---\n")
    monkeypatch.setenv("ATELES_REPO_PATH", str(tmp_path))

    assert not names_a_session("pavo lead")
    assert not names_a_session("Platform lead")
