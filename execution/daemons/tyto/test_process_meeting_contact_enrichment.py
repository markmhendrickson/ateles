"""The process-meeting skill carries a participant contact-enrichment phase.

Tyto feeds process-meeting/SKILL.md to the run as its instructions, so the
rules for enriching a participant's contact record only bind if they are in
that text. These tests read the phase back and check each rule is stated,
and that the public skill text names no real person, address or record.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_SKILL = (
    Path(__file__).resolve().parents[3] / ".claude" / "skills" / "process-meeting" / "SKILL.md"
)
_HEADING = "## Phase 6b: Enrich participant contacts"


@pytest.fixture(scope="module")
def phase() -> str:
    text = _SKILL.read_text(encoding="utf-8")
    assert _HEADING in text, "process-meeting has no contact-enrichment phase"
    body = text.split(_HEADING, 1)[1]
    return body.split("\n## ", 1)[0]


def test_phase_is_on_the_phase_map():
    text = _SKILL.read_text(encoding="utf-8")
    phase_map = text.split("## Phase map", 1)[1].split("\n---", 1)[0]
    assert "| 6b. Enrich participant contacts |" in phase_map


def test_every_fact_is_one_dated_line_with_its_source(phase):
    assert "`YYYY-MM-DD: <short fact> (source: <transcription entity id>)`" in phase
    assert "one dated line per fact" in phase.lower()
    assert "newest last" in phase
    assert "`enriched_at`" in phase
    assert "`enrichment_source`" in phase
    assert "`meeting:<transcription entity id>`" in phase


def test_notes_replace_on_write_so_read_append_write_and_read_back(phase):
    lowered = phase.lower()
    assert "replaces" in lowered and "`notes`" in phase
    for step in (
        "read the current `notes`",
        "append",
        "write the whole value back",
        "read it back",
        "old text is still there",
    ):
        assert step in lowered, step
    # Duplicate guard: same fact and same source is not appended twice.
    assert "same fact and the same source" in lowered


def test_structured_fields_change_only_when_clearly_more_current(phase):
    for field in (
        "title", "company", "role", "location",
        "linkedin_url", "x_handle", "github_handle", "website",
    ):
        assert f"`{field}`" in phase, field
    assert "clearly more current" in phase
    assert "old value" in phase and "dated `notes` line" in phase
    for unused in ("enrichment_notes", "enrichment_confidence", "persona_tags"):
        assert f"`{unused}`" in phase, unused
    assert "do not use" in phase.lower()


def test_relationships_reuse_existing_types_only(phase):
    lowered = phase.lower()
    assert "existing relationship type" in lowered
    assert "never mint a new relationship type" in lowered


def test_minimization_list_objection_and_no_outward_publication(phase):
    lowered = phase.lower()
    for category in (
        "health", "finances", "family situations", "political", "religious",
    ):
        assert category in lowered, category
    assert "even when the person volunteered" in lowered
    assert "enrichment_objection" in phase
    assert "tell the operator" in lowered
    assert "never publish" in lowered


def test_no_second_creation_path(phase):
    lowered = phase.lower()
    assert "phase 4" in lowered
    assert "do not create a contact here" in lowered


def test_phase_text_contains_no_operator_specific_data(phase):
    assert not re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", phase), "email address"
    assert not re.search(r"\bent_[0-9a-f]{8,}\b", phase), "real entity id"
    assert not re.search(r"https?://", phase), "URL"
    assert not re.search(r"\+?\d[\d ()-]{7,}\d", phase), "phone number"
    assert not re.search(r"\b\d{4}-\d{2}-\d{2}\b", phase), "concrete date"
    # Placeholders stand in for every value a real run fills in.
    assert "<transcription entity id>" in phase
