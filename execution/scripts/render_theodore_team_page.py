#!/usr/bin/env python3
"""Render the Theodore team page DRAFT from tagged Neotoma task records.

The team page is generated from task records, not edited by hand. This script
reads the tasks that are PART_OF the given plan, keeps only those the plan's
owners opted in with the ``team-page`` tag, and renders a read-only Spanish
HTML body grouped by state.

What it reads from each task, and nothing else (``TASK_FIELDS``):

* ``tags`` -- for the ``team-page`` opt-in tag and one ``team-state:<word>``
  tag, where ``<word>`` is one of ``STATES``;
* ``summary`` -- a short team-safe line in Spanish;
* ``due_date`` -- shown as the date.

The task's record identity is kept only to order ties and to name an excluded
task in the operator's private report; it never appears in the page.
Description, notes, blocked reason, result, owner, assignee, repository and
every other field are never read: ``project_task`` is the only place a task
record is looked at, and it copies the allowed fields out before anything
else happens.

Fail closed. A tagged task is left off the page and listed in the private
report (stderr, or ``--private-report PATH``) when its summary is empty or
too long, its state tag is missing, repeated or unknown, its date is
malformed, or its summary matches the private-content check (ids, URLs,
emails, token-like strings, provider or budget words). An incomplete or
unreadable relationship listing aborts the run with nothing written.

Where it writes. ONLY to a separate draft ``rendered_page`` that this script
creates on the first run (linked REFERS_TO the plan and carrying
``DRAFT_KEY``), then updates. The shared team page (``--shared-page``) is
never written: its edits need the operator's publication review. Every write
goes through ``_guard_target``, which refuses the shared page and any page
that is not this script's draft. Each write is read back and compared.

Modes:
  (default)  create or update the draft, then read it back
  --check    print what would change; write nothing (exit 1 if it would change)
  --stdout   print the rendered body; write nothing

There is no scheduler: it runs when asked. Stdlib plus the shared
``lib/capabilities/neotoma_http`` helper (``NEOTOMA_BASE_URL`` and
``NEOTOMA_BEARER_TOKEN`` from the calling process).
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import hashlib
import html
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

JsonRequest = Callable[..., dict]

TEAM_PAGE_TAG = "team-page"
STATE_TAG_PREFIX = "team-state:"
# Display order on the page: what the team can use now, then what is being
# validated, then what waits on a decision, then what is still planned.
STATES: dict[str, str] = {
    "disponible": "Disponible",
    "disponible-con-limitaciones": "Disponible con limitaciones",
    "en-pruebas": "En pruebas",
    "pendiente-de-decision": "Pendiente de decisión",
    "en-preparacion": "En preparación",
}
STATE_NOTES: dict[str, str] = {
    "disponible": "Se puede usar ya.",
    "disponible-con-limitaciones": "Se puede usar ya, con las limitaciones indicadas.",
    "en-pruebas": "Se está validando; todavía puede cambiar.",
    "pendiente-de-decision": "Aún no está decidido; no lo deis por cerrado.",
    "en-preparacion": "Planificado; todavía no está disponible.",
}
TASK_FIELDS = ("tags", "summary", "due_date")
MAX_SUMMARY_CHARS = 280

DRAFT_KEY = "theodore_team_page_draft"
PAGE_TITLE = "Theodore: estado para el equipo (borrador)"

ENTITY_ID_RE = re.compile(r"^ent_[0-9a-f]{24}$")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:$|T)")
MONTHS = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)

# Private-content check on the summary. A match leaves the task off the page.
PRIVATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("id", re.compile(r"\bent_[0-9a-z]{4,}", re.IGNORECASE)),
    (
        "id",
        re.compile(
            r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
            re.IGNORECASE,
        ),
    ),
    ("id", re.compile(r"#\d+")),
    ("id", re.compile(r"\b(?:task|tarea|issue|pr)[ _-]?\d{2,}\b", re.IGNORECASE)),
    (
        "url",
        re.compile(
            r"https?://|www\.|\b[\w-]+\.(?:com|net|org|io|dev|app|es|ai|sh)\b",
            re.IGNORECASE,
        ),
    ),
    ("email", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    (
        "token",
        re.compile(
            r"\b(?:sk|pk|ghp|gho|ghs|github_pat|xox[abpr])[-_][\w-]{6,}", re.IGNORECASE
        ),
    ),
    ("token", re.compile(r"[A-Za-z0-9_\-+/=]{24,}")),
    (
        "provider_or_budget",
        re.compile(
            r"\b(?:anthropic|openai|claude|gpt|gemini|mistral|fly(?:\.io)?|flyio|"
            r"aws|gcp|azure|api|tokens?|cuotas?|quotas?|budgets?|presupuestos?|"
            r"costes?|costos?|proveedor(?:es)?|providers?|usd|eur|euros?|"
            r"d[oó]lar(?:es)?|factura(?:ci[oó]n)?|billing)\b",
            re.IGNORECASE,
        ),
    ),
    ("provider_or_budget", re.compile(r"[$€£]")),
)


class RenderError(RuntimeError):
    """The run cannot proceed safely; nothing was written."""


# --- reading ----------------------------------------------------------------


def _snapshot(record: Any) -> dict:
    """The field map of a GET /entities/:id response (both nesting shapes)."""
    if not isinstance(record, dict):
        return {}
    snap = record.get("snapshot")
    if isinstance(snap, dict):
        nested = snap.get("snapshot")
        return nested if isinstance(nested, dict) else snap
    return {}


def project_task(entity_id: str, record: Any) -> dict:
    """Copy ONLY the allowed fields out of a task record.

    This is the single place a task record is read. Nothing downstream sees
    the record itself, so no other field can reach the page or the report.
    """
    snap = _snapshot(record)
    projected: dict[str, Any] = {"entity_id": entity_id}
    for name in TASK_FIELDS:
        projected[name] = snap.get(name)
    return projected


def _relationships(request: JsonRequest, entity_id: str) -> list[dict]:
    data = request("GET", f"/entities/{entity_id}/relationships")
    if not isinstance(data, dict) or not isinstance(data.get("relationships"), list):
        raise RenderError("relationships_unreadable")
    rels = data["relationships"]
    if any(not isinstance(r, dict) for r in rels):
        raise RenderError("relationships_malformed")
    outgoing, incoming = data.get("outgoing"), data.get("incoming")
    full_arrays = (
        isinstance(outgoing, list)
        and isinstance(incoming, list)
        and outgoing + incoming == rels
    )
    total = data.get("total")
    counted = type(total) is int and total == len(rels)
    incomplete = (
        data.get("next_cursor") is not None
        or ("has_more" in data and data["has_more"] is not False)
        or ("complete" in data and data["complete"] is not True)
        or ("total" in data and not counted)
    )
    if incomplete or not (full_arrays or counted):
        # A partial listing would silently drop tasks from the page.
        raise RenderError("relationships_incomplete")
    live = []
    for rel in rels:
        flag = rel.get("is_live", 1)
        if flag not in (0, 1) or isinstance(flag, float):
            raise RenderError("relationship_liveness_unknown")
        if flag == 1:
            live.append(rel)
    return live


def plan_task_ids(request: JsonRequest, plan_id: str) -> list[str]:
    ids = set()
    for rel in _relationships(request, plan_id):
        if (
            str(rel.get("relationship_type", "")).upper() == "PART_OF"
            and rel.get("target_entity_id") == plan_id
        ):
            source = rel.get("source_entity_id")
            if isinstance(source, str) and ENTITY_ID_RE.match(source):
                ids.add(source)
    return sorted(ids)


def read_tasks(request: JsonRequest, plan_id: str) -> list[dict]:
    tasks = []
    for entity_id in plan_task_ids(request, plan_id):
        record = request("GET", f"/entities/{entity_id}")
        if not isinstance(record, dict) or record.get("entity_id") != entity_id:
            raise RenderError("task_read_mismatch")
        if record.get("entity_type") != "task":
            continue
        tasks.append(project_task(entity_id, record))
    return tasks


# --- selection --------------------------------------------------------------


def private_match(summary: str) -> str | None:
    for kind, pattern in PRIVATE_PATTERNS:
        if pattern.search(summary):
            return kind
    return None


def _date_parts(value: str) -> tuple[int, int, int] | None:
    match = DATE_RE.match(value)
    if not match:
        return None
    year, month, day = (int(g) for g in match.groups())
    try:
        datetime.date(year, month, day)
    except ValueError:
        return None
    return year, month, day


def classify(task: dict) -> tuple[dict | None, dict | None]:
    """Return (shown_item, None), (None, excluded_entry), or (None, None) if untagged."""
    tags = task.get("tags")
    if not isinstance(tags, list) or TEAM_PAGE_TAG not in tags:
        return None, None  # opt-in: untagged tasks never appear and are not reported

    def exclude(reason: str) -> tuple[None, dict]:
        return None, {"entity_id": task["entity_id"], "reason": reason}

    states = [
        t[len(STATE_TAG_PREFIX) :]
        for t in tags
        if isinstance(t, str) and t.startswith(STATE_TAG_PREFIX)
    ]
    if not states:
        return exclude("missing_state")
    if len(set(states)) != 1:
        return exclude("multiple_states")
    state = states[0]
    if state not in STATES:
        return exclude("unknown_state")

    summary = task.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return exclude("empty_summary")
    summary = " ".join(summary.split())
    if len(summary) > MAX_SUMMARY_CHARS:
        return exclude("summary_too_long")
    kind = private_match(summary)
    if kind:
        return exclude(f"private_content:{kind}")

    due = task.get("due_date")
    parts = None
    if due not in (None, ""):
        parts = _date_parts(due) if isinstance(due, str) else None
        if parts is None:
            return exclude("invalid_due_date")
    return {
        "entity_id": task["entity_id"],
        "state": state,
        "summary": summary,
        "date": parts,
    }, None


def select(tasks: list[dict]) -> tuple[list[dict], list[dict]]:
    shown, excluded = [], []
    for task in tasks:
        item, dropped = classify(task)
        if item:
            shown.append(item)
        elif dropped:
            excluded.append(dropped)
    order = list(STATES)
    shown.sort(
        key=lambda i: (
            order.index(i["state"]),
            i["date"] is None,
            i["date"] or (0, 0, 0),
            i["summary"],
            i["entity_id"],
        )
    )
    excluded.sort(key=lambda e: (e["entity_id"], e["reason"]))
    return shown, excluded


# --- rendering --------------------------------------------------------------


def _format_date(parts: tuple[int, int, int] | None) -> str:
    if parts is None:
        return "Fecha por confirmar"
    year, month, day = parts
    return f"Fecha: {day} de {MONTHS[month - 1]} de {year}"


def render(shown: list[dict]) -> str:
    """Deterministic HTML body (no <html>/<head>/<body> wrappers)."""
    out = [
        "<h1>Theodore: estado para el equipo</h1>",
        (
            "<p>Página de solo lectura. Resume qué se puede usar ya, qué se está "
            "probando, qué está pendiente de decisión y qué está en preparación. "
            "Lo que aún no está decidido se indica como tal: no lo deis por cerrado.</p>"
        ),
    ]
    if not shown:
        out.append("<p>De momento no hay novedades publicadas para el equipo.</p>")
    for state, label in STATES.items():
        items = [i for i in shown if i["state"] == state]
        if not items:
            continue
        out.append(f"<h2>{html.escape(label)}</h2>")
        out.append(f"<p><em>{html.escape(STATE_NOTES[state])}</em></p>")
        out.append("<ul>")
        for item in items:
            out.append(
                f"<li>{html.escape(item['summary'])} "
                f"<small>({html.escape(_format_date(item['date']))})</small></li>"
            )
        out.append("</ul>")
    return "\n".join(out) + "\n"


# --- the draft page ---------------------------------------------------------


def _guard_target(target_id: str, shared_page_id: str, record: Any) -> None:
    """Refuse any write that is not to this script's own draft page."""
    if target_id == shared_page_id:
        raise RenderError("refusing_to_write_shared_page")
    if not isinstance(record, dict) or record.get("entity_type") != "rendered_page":
        raise RenderError("draft_not_a_rendered_page")
    if _snapshot(record).get("draft_key") != DRAFT_KEY:
        raise RenderError("draft_marker_missing")


def find_draft(request: JsonRequest, plan_id: str, shared_page_id: str) -> dict | None:
    """The one draft linked REFERS_TO the plan, or None before the first run."""
    candidates = []
    for rel in _relationships(request, plan_id):
        if (
            str(rel.get("relationship_type", "")).upper() == "REFERS_TO"
            and rel.get("target_entity_id") == plan_id
        ):
            source = rel.get("source_entity_id")
            if not isinstance(source, str) or not ENTITY_ID_RE.match(source):
                continue
            record = request("GET", f"/entities/{source}")
            if (
                isinstance(record, dict)
                and record.get("entity_type") == "rendered_page"
                and _snapshot(record).get("draft_key") == DRAFT_KEY
            ):
                if source == shared_page_id:
                    raise RenderError("shared_page_carries_draft_marker")
                candidates.append(record)
    if len(candidates) > 1:
        raise RenderError("multiple_drafts")
    return candidates[0] if candidates else None


def _readback(request: JsonRequest, entity_id: str, body: str) -> dict:
    record = request("GET", f"/entities/{entity_id}")
    if not isinstance(record, dict) or record.get("entity_id") != entity_id:
        raise RenderError("draft_readback_mismatch")
    if _snapshot(record).get("html_body") != body:
        raise RenderError("draft_write_not_verified")
    return record


def write_draft(
    request: JsonRequest,
    plan_id: str,
    shared_page_id: str,
    draft: dict | None,
    body: str,
) -> tuple[str, str]:
    """Create or update the draft; return (entity_id, action)."""
    digest = hashlib.sha256(body.encode()).hexdigest()[:16]
    if draft is None:
        stored = request(
            "POST",
            "/store",
            {
                # Fixed per plan: a re-run after an interrupted create replays
                # the same store instead of minting a second draft.
                "idempotency_key": f"theodore-team-page-draft-create-{plan_id}",
                "observation_source": "workflow_state",
                "entities": [
                    {
                        "entity_type": "rendered_page",
                        "title": PAGE_TITLE,
                        "draft_key": DRAFT_KEY,
                        "html_body": body,
                    }
                ],
                "relationships": [
                    {
                        "source_index": 0,
                        "target_entity_id": plan_id,
                        "relationship_type": "REFERS_TO",
                    }
                ],
            },
        )
        entity_id = next(
            (
                row.get("entity_id")
                for row in (stored or {}).get("entities", [])
                if isinstance(row, dict) and row.get("entity_type") == "rendered_page"
            ),
            None,
        )
        if not isinstance(entity_id, str) or not ENTITY_ID_RE.match(entity_id):
            raise RenderError("draft_store_returned_no_id")
        record = request("GET", f"/entities/{entity_id}")
        _guard_target(entity_id, shared_page_id, record)
        if _snapshot(record).get("html_body") == body:
            return entity_id, "created"
        draft = record  # an earlier create replayed with an older body; update it
    entity_id = draft["entity_id"]
    _guard_target(entity_id, shared_page_id, draft)
    if _snapshot(draft).get("html_body") == body:
        return entity_id, "unchanged"
    request(
        "POST",
        "/correct",
        {
            "entity_id": entity_id,
            "entity_type": "rendered_page",
            "field": "html_body",
            "value": body,
            "expected_version": draft.get("entity_version"),
            "idempotency_key": f"theodore-team-page-draft-{entity_id}-{digest}",
        },
    )
    _readback(request, entity_id, body)
    return entity_id, "updated"


# --- entry point ------------------------------------------------------------


def _report(excluded: list[dict], path: str | None) -> None:
    text = (
        json.dumps({"excluded_from_team_page": excluded}, ensure_ascii=False, indent=2)
        + "\n"
    )
    if path:
        Path(path).write_text(text, encoding="utf-8")
    elif excluded:
        sys.stderr.write(text)


def run(args: argparse.Namespace, request: JsonRequest, out=sys.stdout) -> int:
    for name in ("plan", "shared_page"):
        if not ENTITY_ID_RE.match(getattr(args, name)):
            raise RenderError(f"invalid_{name}_id")
    if args.plan == args.shared_page:
        raise RenderError("plan_and_shared_page_are_the_same")
    shown, excluded = select(read_tasks(request, args.plan))
    body = render(shown)
    _report(excluded, args.private_report)
    if args.stdout:
        out.write(body)
        return 0
    draft = find_draft(request, args.plan, args.shared_page)
    if args.check:
        if draft is not None:
            _guard_target(draft["entity_id"], args.shared_page, draft)
        current = _snapshot(draft).get("html_body") if draft else None
        if current == body:
            out.write("unchanged\n")
            return 0
        out.write(
            "would create the draft page\n"
            if draft is None
            else "would update the draft page\n"
        )
        out.writelines(
            difflib.unified_diff(
                (current or "").splitlines(keepends=True),
                body.splitlines(keepends=True),
                "current",
                "rendered",
            )
        )
        return 1
    entity_id, action = write_draft(request, args.plan, args.shared_page, draft, body)
    out.write(
        json.dumps(
            {
                "draft_page": entity_id,
                "action": action,
                "items_shown": len(shown),
                "items_excluded": len(excluded),
            }
        )
        + "\n"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render the Theodore team page draft.")
    parser.add_argument("--plan", required=True, help="the Theodore plan entity id")
    parser.add_argument(
        "--shared-page",
        required=True,
        help="the shared team page entity id (never written)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check", action="store_true", help="print what would change; write nothing"
    )
    mode.add_argument(
        "--stdout", action="store_true", help="print the rendered body; write nothing"
    )
    parser.add_argument(
        "--private-report", help="write the excluded-task report here instead of stderr"
    )
    args = parser.parse_args(argv)
    from lib.capabilities import neotoma_http

    try:
        return run(args, neotoma_http.request_json)
    except RenderError as exc:
        sys.stderr.write(f"render_theodore_team_page: {exc}; nothing written\n")
        return 2
    except (
        neotoma_http.NeotomaConfigError,
        neotoma_http.NeotomaRequestError,
        OSError,
    ) as exc:
        sys.stderr.write(
            f"render_theodore_team_page: {type(exc).__name__}; outcome unknown, re-run --check\n"
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
