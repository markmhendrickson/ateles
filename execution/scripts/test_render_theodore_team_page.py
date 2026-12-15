"""Tests for render_theodore_team_page.py against an in-memory fake Neotoma."""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render_theodore_team_page as page

PLAN = "ent_" + "a" * 24
SHARED = "ent_" + "b" * 24
NOTES_MARKER = "NOTES-MARKER-must-never-appear"


def tid(n: int) -> str:
    return f"ent_{n:024x}"


class SpyDict(dict):
    """A snapshot that records every key read from it."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.touched: set[str] = set()

    def get(self, key, default=None):
        self.touched.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.touched.add(key)
        return super().__getitem__(key)


class FakeNeotoma:
    def __init__(self, tasks: dict[str, dict], extra_rels=(), pages=None):
        self.entities: dict[str, dict] = {}
        self.rels: list[dict] = []
        self.writes: list[tuple[str, dict]] = []
        self.versions: dict[str, int] = {}
        for entity_id, fields in tasks.items():
            self.entities[entity_id] = {
                "entity_id": entity_id,
                "entity_type": "task",
                "snapshot": SpyDict(fields),
            }
            self.rels.append(self._rel(entity_id, PLAN, "PART_OF"))
        for entity_id, record in (pages or {}).items():
            self.entities[entity_id] = record
        self.rels.extend(extra_rels)
        self.counter = 0x100

    @staticmethod
    def _rel(source, target, kind):
        return {
            "source_entity_id": source,
            "target_entity_id": target,
            "relationship_type": kind,
            "is_live": 1,
        }

    def __call__(self, method, path, body=None, **_):
        if method == "GET" and path.endswith("/relationships"):
            entity_id = path.split("/")[2]
            out = [r for r in self.rels if r["source_entity_id"] == entity_id]
            inc = [r for r in self.rels if r["target_entity_id"] == entity_id]
            return {"relationships": out + inc, "outgoing": out, "incoming": inc}
        if method == "GET" and path.startswith("/entities/"):
            entity_id = path.split("/")[2]
            record = self.entities[entity_id]
            return {**record, "entity_version": self.versions.get(entity_id, 1)}
        self.writes.append((path, json.loads(json.dumps(body))))
        if path == "/store":
            self.counter += 1
            new_id = f"ent_{self.counter:024x}"
            fields = dict(body["entities"][0])
            etype = fields.pop("entity_type")
            self.entities[new_id] = {
                "entity_id": new_id,
                "entity_type": etype,
                "snapshot": fields,
            }
            for rel in body["relationships"]:
                self.rels.append(
                    self._rel(new_id, rel["target_entity_id"], rel["relationship_type"])
                )
            return {"entities": [{"entity_id": new_id, "entity_type": etype}]}
        if path == "/correct":
            self.entities[body["entity_id"]]["snapshot"][body["field"]] = body["value"]
            self.versions[body["entity_id"]] = (
                self.versions.get(body["entity_id"], 1) + 1
            )
            return {"success": True}
        raise AssertionError(f"unexpected {method} {path}")


def args(**kw):
    base = {
        "plan": PLAN,
        "shared_page": SHARED,
        "check": False,
        "stdout": False,
        "private_report": None,
    }
    base.update(kw)
    return argparse.Namespace(**base)


def task(summary, state="disponible", due="2026-12-20", tags=None, **extra):
    return {
        "tags": tags if tags is not None else ["team-page", f"team-state:{state}"],
        "summary": summary,
        "due_date": due,
        **extra,
    }


def stdout_body(fake, tmp_path=None):
    out = io.StringIO()
    report = str(tmp_path / "report.json") if tmp_path else None
    assert page.run(args(stdout=True, private_report=report), fake, out) == 0
    return out.getvalue()


def test_untagged_task_never_appears(tmp_path):
    fake = FakeNeotoma(
        {
            tid(1): task("Agenda compartida lista", tags=["team-state:disponible"]),
            tid(2): task("Plantillas de informe"),
        }
    )
    body = stdout_body(fake, tmp_path)
    assert "Agenda compartida lista" not in body
    assert "Plantillas de informe" in body
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["excluded_from_team_page"] == []


@pytest.mark.parametrize(
    "summary, kind",
    [
        (f"Revisar {tid(9)}", "id"),
        ("Ver https://ejemplo.invalid/x", "url"),
        ("Escribir a alguien@ejemplo.invalid", "email"),
        ("Clave sk-abcdefghijklmnop", "token"),
        ("Ampliar el presupuesto mensual", "provider_or_budget"),
        ("Cambiar a otro proveedor", "provider_or_budget"),
        ("Probar con Anthropic", "provider_or_budget"),
    ],
)
def test_private_looking_summary_is_excluded_and_reported(tmp_path, summary, kind):
    fake = FakeNeotoma({tid(1): task(summary), tid(2): task("Plantillas de informe")})
    body = stdout_body(fake, tmp_path)
    assert summary not in body
    assert "Plantillas de informe" in body
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["excluded_from_team_page"] == [
        {"entity_id": tid(1), "reason": f"private_content:{kind}"}
    ]


@pytest.mark.parametrize(
    "tags, reason",
    [
        (["team-page", "team-state:casi-listo"], "unknown_state"),
        (["team-page"], "missing_state"),
        (
            ["team-page", "team-state:disponible", "team-state:en-pruebas"],
            "multiple_states",
        ),
    ],
)
def test_unknown_or_missing_state_is_excluded(tmp_path, tags, reason):
    fake = FakeNeotoma({tid(1): task("Informe semanal", tags=tags)})
    body = stdout_body(fake, tmp_path)
    assert "Informe semanal" not in body
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["excluded_from_team_page"] == [
        {"entity_id": tid(1), "reason": reason}
    ]


def test_empty_summary_and_bad_date_are_excluded(tmp_path):
    fake = FakeNeotoma(
        {
            tid(1): task("   "),
            tid(2): task("Informe", due="pronto"),
            tid(3): task("Informe", due="2026-02-31"),
        }
    )
    stdout_body(fake, tmp_path)
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["excluded_from_team_page"] == [
        {"entity_id": tid(1), "reason": "empty_summary"},
        {"entity_id": tid(2), "reason": "invalid_due_date"},
        {"entity_id": tid(3), "reason": "invalid_due_date"},
    ]


def test_only_declared_fields_are_read(tmp_path, capsys):
    forbidden = {
        "description": NOTES_MARKER,
        "notes": NOTES_MARKER,
        "blocked_reason": NOTES_MARKER,
        "result": NOTES_MARKER,
        "owner": NOTES_MARKER,
        "assigned_to": NOTES_MARKER,
        "repository": NOTES_MARKER,
    }
    fake = FakeNeotoma(
        {
            tid(1): task("Plantillas de informe", **forbidden),
            tid(2): task("Revisar https://x.invalid", **forbidden),  # excluded path too
        }
    )
    out = io.StringIO()
    assert page.run(args(), fake, out) == 0
    for entity_id in (tid(1), tid(2)):
        # "snapshot" is the response-shape unwrap (nested snapshot), not a field.
        touched = fake.entities[entity_id]["snapshot"].touched - {"snapshot"}
        assert touched == set(page.TASK_FIELDS)
    everything = out.getvalue() + capsys.readouterr().err + json.dumps(fake.writes)
    everything += stdout_body(fake, tmp_path) + (tmp_path / "report.json").read_text()
    assert NOTES_MARKER not in everything


def test_output_is_deterministic_and_ordered():
    tasks = {
        tid(1): task("Zeta pendiente", state="pendiente-de-decision", due=None),
        tid(2): task("Beta en pruebas", state="en-pruebas", due="2026-12-01"),
        tid(3): task("Alfa disponible", state="disponible", due="2027-01-05"),
        tid(4): task("Gamma disponible", state="disponible", due="2026-12-10"),
        tid(5): task("Delta planificado", state="en-preparacion", due="2027-02-01"),
    }
    first = stdout_body(FakeNeotoma(tasks))
    reversed_tasks = dict(reversed(list(tasks.items())))
    assert stdout_body(FakeNeotoma(reversed_tasks)) == first
    order = [
        "Gamma disponible",
        "Alfa disponible",
        "Beta en pruebas",
        "Zeta pendiente",
        "Delta planificado",
    ]
    positions = [first.index(s) for s in order]
    assert positions == sorted(positions)
    assert "Fecha: 10 de diciembre de 2026" in first
    assert "Fecha por confirmar" in first
    assert "ent_" not in first


def test_creates_draft_then_updates_idempotently_and_reads_back():
    fake = FakeNeotoma({tid(1): task("Plantillas de informe")})
    out = io.StringIO()
    assert page.run(args(), fake, out) == 0
    result = json.loads(out.getvalue())
    assert result["action"] == "created"
    draft_id = result["draft_page"]
    assert fake.entities[draft_id]["snapshot"]["draft_key"] == page.DRAFT_KEY
    assert "Plantillas de informe" in fake.entities[draft_id]["snapshot"]["html_body"]

    writes_before = len(fake.writes)
    out = io.StringIO()
    assert page.run(args(), fake, out) == 0
    assert json.loads(out.getvalue())["action"] == "unchanged"
    assert len(fake.writes) == writes_before

    fake.entities[tid(1)]["snapshot"]["summary"] = "Plantillas de informe nuevas"
    out = io.StringIO()
    assert page.run(args(check=True), fake, out) == 1
    assert "would update" in out.getvalue()
    assert len(fake.writes) == writes_before
    out = io.StringIO()
    assert page.run(args(), fake, out) == 0
    assert json.loads(out.getvalue()) == {
        "draft_page": draft_id,
        "action": "updated",
        "items_shown": 1,
        "items_excluded": 0,
    }
    assert "nuevas" in fake.entities[draft_id]["snapshot"]["html_body"]
    # still exactly one draft, and one create
    assert sum(1 for path, _ in fake.writes if path == "/store") == 1


def _shared_page(**snap):
    return {
        SHARED: {
            "entity_id": SHARED,
            "entity_type": "rendered_page",
            "snapshot": {"html_body": "<p>x</p>", **snap},
        }
    }


def test_shared_page_is_never_written():
    # The shared page is linked to the plan like any page would be.
    rel = FakeNeotoma._rel(SHARED, PLAN, "REFERS_TO")
    fake = FakeNeotoma({tid(1): task("Plantillas de informe")}, [rel], _shared_page())
    for mode in ({}, {"check": True}, {}):
        page.run(args(**mode), fake, io.StringIO())
    assert all(body.get("entity_id") != SHARED for _, body in fake.writes)
    assert fake.entities[SHARED]["snapshot"]["html_body"] == "<p>x</p>"

    # Even if the shared page carried the draft marker, it is refused.
    fake = FakeNeotoma(
        {tid(1): task("Plantillas de informe")},
        [rel],
        _shared_page(draft_key=page.DRAFT_KEY),
    )
    with pytest.raises(page.RenderError, match="shared_page"):
        page.run(args(), fake, io.StringIO())
    assert fake.writes == []
    with pytest.raises(page.RenderError, match="refusing_to_write_shared_page"):
        page._guard_target(SHARED, SHARED, fake.entities[SHARED])


def test_incomplete_relationship_listing_writes_nothing():
    fake = FakeNeotoma({tid(1): task("Plantillas de informe")})
    real = fake.__call__

    def partial(method, path, body=None, **kw):
        data = real(method, path, body, **kw)
        if path.endswith("/relationships"):
            data = {**data, "has_more": True}
        return data

    with pytest.raises(page.RenderError, match="relationships_incomplete"):
        page.run(args(), partial, io.StringIO())
    assert fake.writes == []
