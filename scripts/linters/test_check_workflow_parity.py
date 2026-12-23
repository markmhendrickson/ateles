"""Offline feature workflow parity fixtures."""

import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import check_workflow_parity as parity  # noqa: E402


def matching_gates():
    roles = ["pm", "ux", "architect", "code", "pr_steward", "qa", "legal", "acceptance", "pr_steward"]
    classes = ["work", "review", "review", "work", "review", "review", "review", "work", "work"]
    phases = [1, 2, 2, 3, 4, 5, 5, 6, 7]
    rows = parity.read_table(parity.DOC)
    return [
        {"gate_name": row["name"], "owner_role": role, "required": row["required"],
         "parallel_group": row["group"], "join_gate": row["join"],
         "phase": phase, "class": step_class}
        for row, role, step_class, phase in zip(rows, roles, classes, phases, strict=True)
    ]


def run(tmp_path, capsys, gates):
    path = tmp_path / "record.json"
    path.write_text(json.dumps({"workflow_type": "feature", "gates": gates}), encoding="utf-8")
    status = parity.main(["--record", str(path)])
    return status, capsys.readouterr().out


def test_matching_record_passes(tmp_path, capsys):
    status, output = run(tmp_path, capsys, matching_gates())
    assert status == 0
    assert output == ""


def test_missing_acceptance_fails(tmp_path, capsys):
    gates = [g for g in matching_gates() if g["gate_name"] != "acceptance"]
    status, output = run(tmp_path, capsys, gates)
    assert status == 1
    assert "acceptance: missing" in output


def test_missing_classes_fail_with_step_names(tmp_path, capsys):
    gates = matching_gates()
    for gate in gates:
        del gate["class"]
    status, output = run(tmp_path, capsys, gates)
    assert status == 1
    assert "pm: class None" in output
    assert "merge: class None" in output


def test_wrong_role_fails(tmp_path, capsys):
    gates = matching_gates()
    gates[2]["owner_role"] = "code"
    status, output = run(tmp_path, capsys, gates)
    assert status == 1
    assert "arch: owner role" in output


def test_old_role_aliases_match_documented_slots(tmp_path, capsys):
    gates = matching_gates()
    assert gates[2]["owner_role"] == "architect"
    assert gates[3]["owner_role"] == "code"
    assert gates[4]["owner_role"] == "pr_steward"
    assert run(tmp_path, capsys, gates)[0] == 0


def test_acceptance_cannot_be_implemented_by_builder(tmp_path, capsys):
    gates = matching_gates()
    gates[7]["owner_role"] = "code"
    status, output = run(tmp_path, capsys, gates)
    assert status == 1
    assert "acceptance: implementer cannot own acceptance" in output


def test_unknown_class_fails(tmp_path, capsys):
    gates = matching_gates()
    gates[0]["class"] = "other"
    status, output = run(tmp_path, capsys, gates)
    assert status == 1
    assert "pm: class 'other'" in output


def test_parallel_join_and_order_fail(tmp_path, capsys):
    gates = copy.deepcopy(matching_gates())
    gates[1]["join_gate"] = None
    gates[7]["phase"] = 5
    gates[5], gates[6] = gates[6], gates[5]
    status, output = run(tmp_path, capsys, gates)
    assert status == 1
    assert "ux: join_gate" in output
    assert "acceptance: phase must follow the verification join" in output
    assert "qa: order" in output


def test_unreadable_record_exits_two(tmp_path, capsys):
    status = parity.main(["--record", str(tmp_path / "absent.json")])
    assert status == 2
    assert "cannot check workflow parity" in capsys.readouterr().out


def test_unreadable_doc_exits_two(tmp_path, capsys):
    path = tmp_path / "record.json"
    path.write_text(json.dumps({"workflow_type": "feature", "gates": matching_gates()}))
    status = parity.main(["--record", str(path), "--doc", str(tmp_path / "absent.md")])
    assert status == 2
    assert "cannot check workflow parity" in capsys.readouterr().out
