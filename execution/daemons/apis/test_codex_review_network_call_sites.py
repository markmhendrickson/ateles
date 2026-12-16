"""Which `run_skill` sites carrying the GitHub contract are pull request reviews.

A site that passes ``include_github_contract=True`` used to open Codex network
unconditionally. A review of a pull request now names it (``review_pr``), and
`skill_runner._codex_network_decision` grants network only to a Fly job holding
the minted read-class token, for an allowed author of a same-repository PR; a
local review never gets it, and a delivery names no pull request and is
unchanged.

Each test drives a real dispatch site, captures the kwargs it hands to
`run_skill`, and feeds them to the real choke point as a Fly read-class job,
with a stubbed PR read. The repository is the captured one, never substituted:
a site that does not pass it gets network off.
"""

from __future__ import annotations

import asyncio

import pytest

import skill_runner
import swarm_dispatch
from test_swarm_dispatch import _empty_spec_state, _issue_trigger
from test_tiering_call_sites import (  # noqa: F401 — fixtures used by name
    _Recorder,
    _dispatcher,
    _readable_fly_ledger,
    _run_handle_pr,
    _run_missing_lens,
    _run_route_findings,
    UX_FINDING,
    world,
)


def _network_for(kwargs: dict, author: str, monkeypatch, executor: str = "fly"
                 ) -> tuple[bool, str]:
    """The choke point's decision for one captured dispatch, run on `executor`
    with the read-class job token, the PR authored by `author`."""
    monkeypatch.setenv("APIS_OPERATOR_LOGIN", "operator-test")
    monkeypatch.setattr(
        skill_runner._github_app_token, "identity_bot_login",
        lambda identity: "ateles-pr-opener[bot]",
    )
    monkeypatch.setattr(
        skill_runner, "_review_pr_metadata",
        lambda repo, number: {
            "number": number,
            "user": {"login": author},
            "head": {"repo": {"full_name": "owner/repo"}},
            "base": {"repo": {"full_name": "owner/repo"}},
        },
    )
    return skill_runner._codex_network_decision(
        executor=executor,
        job_token_read_class=True,
        repository=kwargs.get("repository"),
        review_pr=kwargs.get("review_pr"),
        github_read_only=kwargs.get("github_read_only", False),
        action_class=kwargs.get("action_class"),
        include_github_contract=kwargs.get("include_github_contract", False),
    )


@pytest.mark.parametrize(
    ("author", "allowed"),
    [
        ("stranger", False),
        ("operator-test", True),
        ("ateles-agent", True),
        ("ateles-pr-opener[bot]", True),
    ],
)
def test_missing_lens_review_gets_network_only_for_an_allowed_author(
    monkeypatch, world, author, allowed
):
    rec = _run_missing_lens(monkeypatch, "security")
    falco = rec.only("falco")
    assert falco["include_github_contract"] is True
    assert falco["review_pr"] == "owner/repo#87"
    assert falco["repository"] == "owner/repo"
    assert _network_for(falco, author, monkeypatch)[0] is allowed
    assert _network_for(falco, author, monkeypatch, executor="local")[0] is False


def test_every_pr_panel_dispatch_carrying_the_contract_names_its_pr(monkeypatch, world):
    """Lanius's carry-forward check, every panel lens and Vanellus: all reviews,
    each passing its repository itself."""
    rec = _run_handle_pr(monkeypatch, world)
    contract_runs = [
        (skill, kw) for skill, kw in rec.calls if kw.get("include_github_contract")
    ]
    assert {skill for skill, _ in contract_runs} >= {"lanius", "vanellus", "pavo"}
    for skill, kw in contract_runs:
        assert kw.get("review_pr") == "owner/repo#87", skill
        assert kw.get("repository") == "owner/repo", skill
        assert _network_for(kw, "stranger", monkeypatch) == (
            False, "pull request author is not allowed"
        ), skill
        assert _network_for(kw, "ateles-agent", monkeypatch) == (
            True, "allowed same-repository pull request"
        ), skill
        assert _network_for(kw, "ateles-agent", monkeypatch, executor="local") == (
            False, "a Codex review gets network only on the Fly executor"
        ), skill


def test_vanellus_panel_dispatch_passes_the_repository_with_the_pr(monkeypatch, world):
    rec = _run_handle_pr(monkeypatch, world)
    vanellus = rec.only("vanellus")
    assert vanellus["repository"] == "owner/repo"
    assert vanellus["review_pr"] == "owner/repo#87"
    # Without the repository the same dispatch gets network off, never on.
    forgot = {k: v for k, v in vanellus.items() if k != "repository"}
    assert _network_for(forgot, "ateles-agent", monkeypatch) == (
        False, "repository is missing or malformed")


def test_fix_guidance_is_a_review_and_the_repair_a_delivery(monkeypatch, world):
    async def no_escalation(self, *a, **k):
        return None

    # The recorded repair pushes nothing; its no-op escalation is not under test.
    monkeypatch.setattr(
        swarm_dispatch.SwarmDispatcher, "_escalate_noop_fix_round", no_escalation
    )
    rec = _run_route_findings(monkeypatch, UX_FINDING)
    guidance = rec.only("accipiter")
    assert guidance["review_pr"] == "owner/repo#87"
    assert guidance["repository"] == "owner/repo"
    assert _network_for(guidance, "stranger", monkeypatch)[0] is False
    assert _network_for(guidance, "ateles-agent", monkeypatch)[0] is True
    assert _network_for(guidance, "ateles-agent", monkeypatch, executor="local")[0] is False
    repair = rec.only("cicada")
    assert repair["include_github_contract"] is True
    assert repair.get("review_pr") is None


def test_build_delivery_keeps_network_unchanged(monkeypatch, world):
    rec = _Recorder(
        monkeypatch,
        stdout={"cicada": "Built https://github.com/owner/repo/pull/1910"},
    )
    asyncio.run(
        _dispatcher()._open_implementation_pr(_issue_trigger(), _empty_spec_state())
    )
    cicada = rec.only("cicada")
    assert cicada["include_github_contract"] is True
    assert cicada.get("review_pr") is None
    monkeypatch.setattr(
        skill_runner, "_review_pr_metadata", lambda *a: pytest.fail("no PR read")
    )
    for executor in ("local", "fly"):
        assert skill_runner._codex_network_decision(
            executor=executor, job_token_read_class=False,
            repository=cicada.get("repository"), review_pr=cicada.get("review_pr"),
            github_read_only=cicada.get("github_read_only", False),
            action_class=cicada.get("action_class"),
            include_github_contract=True,
        ) == (True, "GitHub delivery contract")


def test_review_pr_ref_is_never_none():
    assert swarm_dispatch._review_pr_ref("owner/repo", 87) == "owner/repo#87"
    assert swarm_dispatch._review_pr_ref("owner/repo", None) == "owner/repo#None"
