"""Effect tests for declaration-driven routing of one enquiry."""

from __future__ import annotations

from dataclasses import replace

import pytest

from lib.workflow_engine.intake import Routed, Unknown, Unrouted, route_enquiry
from lib.workflow_engine.record import (
    FakeRecordClient,
    StepDeclaration,
    WorkflowDeclaration,
)


def _reader(*workflows: tuple[str, dict, str, tuple[str, ...]]) -> FakeRecordClient:
    reader = FakeRecordClient()
    rows = []
    for name, conditions, version, allowed in workflows:
        reader.register_declaration(
            WorkflowDeclaration(
                entity_id=f"wf-{name}",
                declaration_scope="scope-a",
                workflow_type=name,
                steps=(StepDeclaration(name="first", owner_role="worker"),),
                version=version,
            )
        )
        rows.append(
            {
                "entity_id": f"wf-{name}",
                "declaration_scope": "scope-a",
                "workflow_type": name,
                "version": version,
                "intake": conditions,
                "allowed_task_fields": allowed,
            }
        )
    reader.seed_rows("workflow", rows)
    return reader


TASK = {
    "entity_id": "task-1",
    "declaration_scope": "scope-a",
    "channel": "email",
    "task_type": "enquiry",
    "language": "en",
    "subject": "Hello",
    "private_note": "do not copy",
}
MATCH = {"channel": "email", "task_type": "enquiry", "language": "en"}


def test_one_match_routes_with_engine_inputs_and_invented_workflow_name():
    reader = _reader(("invented_moonlight", MATCH, "v3", ("subject",)))
    result = route_enquiry(TASK, reader)
    assert isinstance(result, Routed)
    assert result.workflow_ref == "wf-invented_moonlight"
    assert result.batch.task_ref == "task-1"
    assert result.batch.workflow_ref == result.workflow_ref
    assert result.batch.declaration_version == "v3"
    assert result.batch.declaration_scope == "scope-a"
    assert result.batch.workflow_type == "invented_moonlight"
    assert result.batch.task_fields == (("subject", "Hello"),)
    assert reader.write_call_count == 0


def test_no_match_is_unrouted():
    assert route_enquiry(
        TASK, _reader(("other", {"channel": "web", "task_type": "enquiry"}, "v1", ()))
    ) == Unrouted("no_matching_workflow")


def test_language_is_optional_when_declaration_does_not_name_it():
    task = {key: value for key, value in TASK.items() if key != "language"}
    reader = _reader(("one", {"channel": "email", "task_type": "enquiry"}, "v1", ()))
    assert isinstance(route_enquiry(task, reader), Routed)


def test_two_matches_are_ambiguous_without_batch():
    reader = _reader(("one", MATCH, "v1", ()), ("two", MATCH, "v1", ()))
    assert route_enquiry(TASK, reader) == Unrouted(
        "ambiguous_match", ("wf-one", "wf-two")
    )
    assert reader.write_call_count == 0


def test_unreadable_declaration_is_unknown_even_if_another_matches():
    reader = _reader(("one", MATCH, "v1", ()), ("two", MATCH, "v1", ()))
    reader.unreadable_workflows.add(("scope-a", "two"))
    assert route_enquiry(TASK, reader) == Unknown("unreadable_declaration")


def test_unreadable_inventory_is_unknown():
    reader = FakeRecordClient()
    reader.unreadable_read_types.add("workflow")
    assert route_enquiry(TASK, reader) == Unknown("unreadable_declarations")


def test_empty_declaration_set_is_unrouted():
    assert route_enquiry(TASK, FakeRecordClient()) == Unrouted("no_matching_workflow")


def test_malformed_candidate_refuses_instead_of_skipping_it():
    reader = _reader(("one", MATCH, "v1", ()))
    reader.rows["workflow"].append({"workflow_type": "partial"})
    assert route_enquiry(TASK, reader) == Unknown("invalid_declaration")


def test_duplicate_candidate_refuses_instead_of_routing_first():
    reader = _reader(("one", MATCH, "v1", ()))
    reader.rows["workflow"].append(dict(reader.rows["workflow"][0]))
    assert route_enquiry(TASK, reader) == Unknown("duplicate_declaration")


@pytest.mark.parametrize("alongside_match", [False, True])
def test_out_of_scope_inventory_row_is_unknown(alongside_match):
    reader = _reader(("one", MATCH, "v1", ()))
    row = {**reader.rows["workflow"][0], "declaration_scope": "scope-b"}
    reader.rows["workflow"] = (
        [reader.rows["workflow"][0]] if alongside_match else []
    ) + [row]
    assert route_enquiry(TASK, reader) == Unknown("inconsistent_inventory")
    assert reader.write_call_count == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("entity_id", "wf-other"),
        ("declaration_scope", "scope-b"),
        ("workflow_type", "other"),
        ("version", "v2"),
    ],
)
def test_candidate_reader_identity_mismatch_is_unknown(field, value):
    reader = _reader(("one", MATCH, "v1", ()))
    key = ("scope-a", "one")
    reader.declarations[key] = replace(reader.declarations[key], **{field: value})
    assert route_enquiry(TASK, reader) == Unknown("inconsistent_declaration")
    assert reader.write_call_count == 0


def test_duplicate_id_across_types_is_unknown():
    reader = _reader(
        ("one", MATCH, "v1", ()),
        ("two", {"channel": "web", "task_type": "enquiry"}, "v1", ()),
    )
    reader.rows["workflow"][1]["entity_id"] = "wf-one"
    assert route_enquiry(TASK, reader) == Unknown("duplicate_declaration")
    assert reader.write_call_count == 0


@pytest.mark.parametrize(
    "field",
    [
        "entity_id", "declaration_scope", "workflow_type", "version",
        "intake", "allowed_task_fields",
    ],
)
def test_missing_required_inventory_field_is_unknown(field):
    reader = _reader(("one", MATCH, "v1", ()))
    del reader.rows["workflow"][0][field]
    assert route_enquiry(TASK, reader) == Unknown("invalid_declaration")
    assert reader.write_call_count == 0


def test_missing_reader_version_is_unknown():
    reader = _reader(("one", MATCH, "v1", ()))
    key = ("scope-a", "one")
    reader.declarations[key] = replace(reader.declarations[key], version=None)
    assert route_enquiry(TASK, reader) == Unknown("inconsistent_declaration")
    assert reader.write_call_count == 0


@pytest.mark.parametrize("missing", ["channel", "task_type", "language"])
def test_missing_intake_field_never_matches(missing):
    task = {key: value for key, value in TASK.items() if key != missing}
    assert route_enquiry(task, _reader(("one", MATCH, "v1", ()))) == Unrouted(
        "no_matching_workflow"
    )


def test_extra_task_content_never_enters_batch():
    result = route_enquiry(TASK, _reader(("one", MATCH, "v1", ("subject",))))
    assert isinstance(result, Routed)
    assert "private_note" not in repr(result.batch)
    assert "do not copy" not in repr(result.batch)


def test_same_input_twice_yields_equal_batch():
    reader = _reader(("one", MATCH, "v1", ("subject",)))
    first = route_enquiry(TASK, reader)
    second = route_enquiry(TASK, reader)
    assert isinstance(first, Routed) and isinstance(second, Routed)
    assert first.batch == second.batch
    assert reader.write_call_count == 0
