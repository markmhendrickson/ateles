"""Read-only claimable step projection for the declared feature workflow."""

import copy
import json

import pytest

from lib.workflow_engine.claimable import open_claimable_work, read_claimable_work


FEATURE_GATES = [
    (1, "pm", "pavo"),
    (2, "ux", "accipiter"),
    (2, "arch", "waxwing"),
    (3, "impl", "cicada"),
    (4, "pr_review", "vanellus"),
    (5, "qa", "glareola"),
    (5, "legal", "buteo"),
    (6, "acceptance", "operator"),
    (7, "merge", "steward"),
]


def declaration():
    return {
        "project": "ateles",
        "workflow_type": "feature",
        "status": "active",
        "gates": [
            {"phase": phase, "gate_name": name, "owner_agent": owner, "required": True}
            for phase, name, owner in FEATURE_GATES
        ],
    }


def task(*signed):
    return {"project": "ateles", "gate_status": {name: "signed_off" for name in signed}}  # vocab-ok: live record field/type the daemons still read until the migration retires it


def test_each_feature_step_opens_for_its_declared_owner():
    workflow = declaration()
    for phase in sorted({p for p, _, _ in FEATURE_GATES}):
        done = [name for p, name, _ in FEATURE_GATES if p < phase]
        result = open_claimable_work(workflow, task(*done))
        expected = [(name, owner) for p, name, owner in FEATURE_GATES if p == phase]
        assert [(step.name, step.owner) for step in result.steps] == expected
        assert result.reason is None
    assert open_claimable_work(workflow, task(*(n for _, n, _ in FEATURE_GATES))).steps == ()


def test_parallel_join_waits_for_both_design_verdicts():
    result = open_claimable_work(declaration(), task("pm", "ux"))
    assert [(step.name, step.owner) for step in result.steps] == [("arch", "waxwing")]


def test_unmet_precondition_holds_the_step():
    workflow = declaration()
    workflow["gates"][3]["precondition"] = {"entity_type": "pull_request"}
    result = open_claimable_work(workflow, task("pm", "ux", "arch"), preconditions={"impl": False})
    assert result.steps == ()
    assert "precondition" in result.reason
    assert [(step.name, step.reason) for step in result.held_steps] == [
        ("impl", "precondition not met: impl")
    ]


def test_missing_precondition_result_holds_the_step():
    workflow = declaration()
    workflow["gates"][3]["precondition"] = {"entity_type": "pull_request"}
    result = open_claimable_work(workflow, task("pm", "ux", "arch"), preconditions={})
    assert result.steps == ()
    assert "unmet precondition" in result.reason
    assert [(step.name, step.reason) for step in result.held_steps] == [
        ("impl", "precondition missing: impl")
    ]


@pytest.mark.parametrize("preconditions", [1, "bad", ["impl"]])
def test_malformed_preconditions_hold_the_step(preconditions):
    workflow = declaration()
    workflow["gates"][3]["precondition"] = {"entity_type": "pull_request"}
    result = open_claimable_work(workflow, task("pm", "ux", "arch"), preconditions=preconditions)
    assert result.steps == ()
    assert "precondition" in result.reason
    assert [(step.name, step.reason) for step in result.held_steps] == [
        ("impl", "precondition unreadable: impl")
    ]


def test_unmet_peer_does_not_open_but_ready_peer_does():
    workflow = declaration()
    workflow["gates"][6]["precondition"] = {"entity_type": "legal_review"}
    done = [name for phase, name, _ in FEATURE_GATES if phase < 5]
    result = open_claimable_work(workflow, task(*done), preconditions={"legal": False})
    assert [(step.name, step.owner) for step in result.steps] == [("qa", "glareola")]
    assert result.reason is None
    assert [(step.name, step.reason) for step in result.held_steps] == [
        ("legal", "precondition not met: legal")
    ]


@pytest.mark.parametrize(
    ("malformed_field", "malformed_value", "expected_steps", "expected_held"),
    [
        ("preconditions", [], ["qa"], [("legal", "precondition unreadable: legal")]),
        ("preconditions", 7, ["qa"], [("legal", "precondition unreadable: legal")]),
        ("preconditions", "bad", ["qa"], [("legal", "precondition unreadable: legal")]),
        ("preconditions", {"legal": []}, ["qa"], [("legal", "precondition unreadable: legal")]),
        ("preconditions", {"legal": None}, ["qa"], [("legal", "precondition unreadable: legal")]),
        ("gate_status", 7, [], []),  # vocab-ok: live record field the daemons still read until the migration retires it
        ("owner_agent", 7, [], []),
        ("phase", "5", [], []),
        ("precondition", [], [], []),
        ("required", 0, [], []),
        ("gate_name", [], [], []),
    ],
)
def test_malformed_step_inputs_respect_parallel_peer_boundary(
    malformed_field, malformed_value, expected_steps, expected_held
):
    workflow = declaration()
    workflow["gates"][6]["precondition"] = {"entity_type": "legal_review"}
    done = [name for phase, name, _ in FEATURE_GATES if phase < 5]
    current_task = task(*done)
    if malformed_field == "preconditions":
        preconditions = malformed_value
    elif malformed_field == "gate_status":  # vocab-ok: live record field the daemons still read until the migration retires it
        current_task["gate_status"]["legal"] = malformed_value  # vocab-ok: live record field/type the daemons still read until the migration retires it
        preconditions = {"legal": True}
    else:
        workflow["gates"][6][malformed_field] = malformed_value
        preconditions = {"legal": True}

    result = open_claimable_work(workflow, current_task, preconditions=preconditions)
    assert [step.name for step in result.steps] == expected_steps
    assert [(step.name, step.reason) for step in result.held_steps] == expected_held
    if expected_steps:
        assert result.reason is None
    else:
        assert result.reason is not None


@pytest.mark.parametrize("gate_status", [None, [], {"pm": 1}, {"pm": "unknown"}])  # vocab-ok: live record field/type the daemons still read until the migration retires it
def test_unreadable_task_gate_status_refuses_all_steps(gate_status):
    current_task = task()
    current_task["gate_status"] = gate_status  # vocab-ok: live record field/type the daemons still read until the migration retires it
    result = open_claimable_work(declaration(), current_task)
    assert result.steps == ()
    assert result.held_steps == ()
    assert "unreadable task state" in result.reason


@pytest.mark.parametrize("current_task", [None, [], [task()], "invalid", 0])
def test_non_mapping_task_refuses_all_steps(current_task):
    result = open_claimable_work(declaration(), current_task)
    assert result.steps == ()
    assert result.held_steps == ()
    assert "unreadable task state" in result.reason


def test_missing_task_gate_status_refuses_all_steps():
    current_task = {"project": "ateles"}
    result = open_claimable_work(declaration(), current_task)
    assert result.steps == ()
    assert result.held_steps == ()
    assert "unreadable task state" in result.reason


def test_required_gate_skipped_holds_later_phase():
    current_task = task()
    current_task["gate_status"]["pm"] = "skipped"  # vocab-ok: live record field/type the daemons still read until the migration retires it
    result = open_claimable_work(declaration(), current_task)
    assert result.steps == ()
    assert result.reason == "required gate skipped: pm"
    assert [(step.name, step.reason) for step in result.held_steps] == [
        ("pm", "required gate skipped: pm")
    ]


def test_optional_gate_skipped_opens_later_phase():
    workflow = declaration()
    workflow["gates"][0]["required"] = False
    current_task = task()
    current_task["gate_status"]["pm"] = "skipped"  # vocab-ok: live record field/type the daemons still read until the migration retires it
    result = open_claimable_work(workflow, current_task)
    assert [(step.name, step.owner) for step in result.steps] == [
        ("ux", "accipiter"), ("arch", "waxwing")
    ]
    assert result.reason is None


def test_completed_workflow_has_terminal_reason_distinct_from_unreadable_state():
    finished = open_claimable_work(declaration(), task(*(name for _, name, _ in FEATURE_GATES)))
    assert finished.steps == ()
    assert finished.held_steps == ()
    assert finished.reason == "workflow complete"
    unreadable = open_claimable_work(declaration(), {"project": "ateles"})
    assert unreadable.steps == ()
    assert unreadable.reason == "unreadable task state: gate_status is missing or malformed"  # vocab-ok: live record field/type the daemons still read until the migration retires it


def test_new_declared_step_opens_without_a_code_sequence_change():
    workflow = declaration()
    workflow["gates"].insert(3, {"phase": 3, "gate_name": "new_review", "owner_agent": "new_role"})
    for gate in workflow["gates"][4:]:
        gate["phase"] += 1
    result = open_claimable_work(workflow, task("pm", "ux", "arch"))
    assert [(step.name, step.owner) for step in result.steps] == [("new_review", "new_role")]


def test_undeclared_and_malformed_workflows_refuse_plainly():
    assert "undeclared" in open_claimable_work(None, task()).reason
    broken = declaration()
    broken["gates"] = "not json"
    assert "malformed" in open_claimable_work(broken, task()).reason
    broken = declaration()
    broken["gates"][1]["owner_agent"] = ""
    assert "malformed" in open_claimable_work(broken, task()).reason


@pytest.mark.parametrize("required", ["false", 0, 1, None, [], {}])
def test_malformed_required_flag_refuses_all_steps(required):
    workflow = declaration()
    workflow["gates"][0]["required"] = required
    result = open_claimable_work(workflow, task())
    assert result.steps == ()
    assert result.held_steps == ()
    assert "malformed workflow" in result.reason


@pytest.mark.parametrize("phase", [None, 0, -1, True, "1", 1.0])
def test_invalid_phase_refuses_all_steps(phase):
    workflow = declaration()
    workflow["gates"][0]["phase"] = phase
    result = open_claimable_work(workflow, task())
    assert result.steps == ()
    assert result.held_steps == ()
    assert "malformed workflow" in result.reason


def test_duplicate_gate_name_refuses_all_steps():
    workflow = declaration()
    workflow["gates"][1]["gate_name"] = workflow["gates"][0]["gate_name"]
    result = open_claimable_work(workflow, task())
    assert result.steps == ()
    assert result.held_steps == ()
    assert "malformed workflow" in result.reason


@pytest.mark.parametrize("precondition", [False, 0, "ready", [], ["ready"]])
def test_malformed_precondition_refuses_all_steps(precondition):
    workflow = declaration()
    workflow["gates"][0]["precondition"] = precondition
    result = open_claimable_work(workflow, task())
    assert result.steps == ()
    assert result.held_steps == ()
    assert "malformed workflow" in result.reason


def test_dispatcher_shaped_reader_uses_stored_declaration_without_writes():
    workflow = declaration()
    workflow["gates"] = json.dumps(workflow["gates"])
    calls = []

    def query(entity_type, project):
        calls.append((entity_type, project))
        return {
            "entities": [{"entity_id": "ent_wf", "snapshot": workflow}],
            "total": 1,
            "offset": 0,
        }

    original = copy.deepcopy(workflow)
    result = read_claimable_work(query, "ateles", "feature", task("pm", "ux", "arch"))
    assert calls == [("workflow_definition", "ateles")]  # vocab-ok: live record field/type the daemons still read until the migration retires it
    assert [(s.name, s.owner) for s in result.steps] == [("impl", "cicada")]
    assert workflow == original


@pytest.mark.parametrize("text", [
    # A repeated key would keep only its last value: the held step would open.
    '[{"phase": 1, "gate_name": "pm", "owner_agent": "pavo", "required": true,'
    ' "precondition": {"gate": "x"}, "precondition": null}]',
    '[{"phase": 1, "gate_name": "pm", "owner_agent": "pavo", "required": false, "required": true}]',
    '[{"phase": 1, "phase": 2, "gate_name": "pm", "owner_agent": "pavo"}]',
    # Also nested inside a precondition.
    '[{"phase": 1, "gate_name": "pm", "owner_agent": "pavo",'
    ' "precondition": {"gate": "a", "gate": "b"}}]',
])
def test_stored_declaration_with_a_repeated_key_refuses_all_steps(text):
    broken = declaration()
    broken["gates"] = text
    result = open_claimable_work(broken, task())
    assert result.steps == () and "malformed" in result.reason


def test_stored_declaration_without_repeated_keys_still_reads():
    ok = declaration()
    ok["gates"] = json.dumps(ok["gates"])
    assert open_claimable_work(ok, task()).steps


def test_reader_refuses_ambiguous_or_unreadable_declaration():
    row = {"entity_id": "ent_wf", "snapshot": declaration()}
    double_page = {"entities": [row, row], "total": 2, "offset": 0}
    assert "ambiguous" in read_claimable_work(
        lambda *_: double_page, "ateles", "feature", task()
    ).reason
    assert "unreadable" in read_claimable_work(lambda *_: None, "ateles", "feature", task()).reason
    partial_page = {"entities": [row], "total": 2, "offset": 0}
    assert "unreadable" in read_claimable_work(
        lambda *_: partial_page, "ateles", "feature", task()
    ).reason


def test_reader_refuses_raising_query_and_malformed_row():
    def raising_query(*_):
        raise RuntimeError("query failed")

    for query in (raising_query, lambda *_: {"entities": [None], "total": 1, "offset": 0}):
        result = read_claimable_work(query, "ateles", "feature", task())
        assert result.steps == ()
        assert result.reason == "unreadable workflow definition"


@pytest.mark.parametrize(
    ("bad_field", "bad_value"),
    [("status", None), ("status", "unknown"), ("project", None), ("workflow_type", None)],
)
def test_reader_refuses_malformed_competing_declaration(bad_field, bad_value):
    malformed = declaration()
    malformed[bad_field] = bad_value
    page = {
        "entities": [
            {"entity_id": "ent_valid", "snapshot": declaration()},
            {"entity_id": "ent_malformed", "snapshot": malformed},
        ],
        "total": 2,
        "offset": 0,
    }
    result = read_claimable_work(lambda *_: page, "ateles", "feature", task())
    assert result.steps == ()
    assert result.reason == "unreadable workflow definition"


@pytest.mark.parametrize("scope_field", ["project", "workflow_type"])
@pytest.mark.parametrize("bad_field", ["status", "gates", "gate_phase"])
def test_reader_refuses_malformed_out_of_scope_row(scope_field, bad_field):
    malformed = declaration()
    malformed[scope_field] = "other"
    if bad_field == "status":
        malformed["status"] = "unknown"
    elif bad_field == "gates":
        malformed["gates"] = "not json"
    else:
        malformed["gates"][0]["phase"] = "invalid"
    page = {
        "entities": [
            {"entity_id": "ent_valid", "snapshot": declaration()},
            {"entity_id": "ent_malformed", "snapshot": malformed},
        ],
        "total": 2,
        "offset": 0,
    }
    result = read_claimable_work(lambda *_: page, "ateles", "feature", task())
    assert result.steps == ()
    assert result.reason == "unreadable workflow definition"


def test_reader_does_not_take_a_workflow_from_another_scope():
    other = declaration()
    other["project"] = "other"
    page = {"entities": [{"entity_id": "ent_other", "snapshot": other}], "total": 1, "offset": 0}
    result = read_claimable_work(lambda *_: page, "ateles", "feature", task())
    assert result.steps == ()
    assert "undeclared" in result.reason


def test_reader_rejects_same_project_wrong_workflow_type():
    other = declaration()
    other["workflow_type"] = "bug"
    page = {"entities": [{"entity_id": "ent_other", "snapshot": other}], "total": 1, "offset": 0}
    result = read_claimable_work(lambda *_: page, "ateles", "feature", task())
    assert result.steps == ()
    assert "undeclared" in result.reason


def test_reader_refuses_missing_query_envelope():
    result = read_claimable_work(lambda *_: {}, "ateles", "feature", task())
    assert result.steps == ()
    assert result.held_steps == ()
    assert result.reason == "unreadable workflow definition"
