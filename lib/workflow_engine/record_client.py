"""Fail-closed Neotoma HTTP adapters for the workflow engine record seam.

The caller supplies the token and transport. Neither adapter discovers credentials.
A writer also needs a disposable-instance attestation and the engine's existing
NonProductionCheckpointWriter wrapper.
"""

from __future__ import annotations

from dataclasses import dataclass
from time import sleep
from typing import Callable

import httpx

from lib.workflow_engine.record import (
    EMPTY,
    UNKNOWN,
    CheckpointRaised,
    Empty,
    ProductionWriteRefused,
    StepDeclaration,
    Unknown,
    WorkflowDeclaration,
    guess_instance_label,
)

REQUEST_TIMEOUT_SECONDS = 10.0
REQUEST_PACE_SECONDS = 0.5
QUERY_PAGE_SIZE = 100
# The store still uses this retired name for held-action records until migration.md runs.
LIVE_CHECKPOINT_TYPE = "checkpoint_brief"


@dataclass(frozen=True)
class NonProductionMarker:
    """Explicit caller attestation for a disposable Neotoma instance."""

    instance_label: str


class _NeotomaHTTP:
    def __init__(
        self,
        base_url: str,
        token_provider: Callable[[], str],
        *,
        http: httpx.BaseTransport,
        pace_seconds: float = REQUEST_PACE_SECONDS,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.startswith(("https://", "http://127.0.0.1:", "http://localhost:")):
            raise ValueError("a secure Neotoma base URL is required")
        if not callable(token_provider) or not isinstance(pace_seconds, (int, float)) or pace_seconds < 0:
            raise ValueError("invalid Neotoma client configuration")
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        self._http = httpx.Client(transport=http, timeout=REQUEST_TIMEOUT_SECONDS, follow_redirects=False)
        self._pace_seconds = pace_seconds
        self._requests_made = 0

    def __repr__(self) -> str:
        return f"{type(self).__name__}(base_url=<redacted>)"

    def _request(self, method: str, path: str, *, body: dict | None = None) -> httpx.Response:
        if self._requests_made and self._pace_seconds:
            sleep(self._pace_seconds)
        self._requests_made += 1
        try:
            token = self._token_provider()
            if not isinstance(token, str) or not token:
                raise ValueError("missing token")
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
            for attempt in range(2):
                try:
                    response = self._http.request(method, self._base_url + path, headers=headers, json=body)
                    if not 200 <= response.status_code < 300:
                        raise ValueError("non-success response")
                    return response
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    if attempt:
                        raise
        except Exception:
            # Never chain a transport exception: request URLs and server bodies
            # may contain credentials, including credentials echoed by a proxy.
            raise RuntimeError("Neotoma request failed") from None
        raise RuntimeError("Neotoma request failed")

    def _json(self, method: str, path: str, *, body: dict | None = None) -> dict:
        try:
            data = self._request(method, path, body=body).json()
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        raise RuntimeError("Neotoma response unreadable") from None

    def _query(self, entity_type: str) -> list[dict] | Empty | Unknown:
        found: list[dict] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None
        total: int | None = None
        try:
            while True:
                body = {"entity_type": entity_type, "include_snapshots": True, "limit": QUERY_PAGE_SIZE}
                if cursor is not None:
                    body["cursor"] = cursor
                data = self._json("POST", "/entities/query", body=body)
                rows = data.get("entities")
                page_total = data.get("total")
                next_cursor = data.get("next_cursor")
                has_more = data.get("has_more")
                if (not isinstance(rows, list) or not isinstance(page_total, int)
                    or isinstance(page_total, bool) or page_total < 0
                    or (total is not None and total != page_total)
                    or next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors)
                    or has_more is not None and (not isinstance(has_more, bool) or has_more != (next_cursor is not None))):
                    return UNKNOWN
                total = page_total
                for item in rows:
                    if not isinstance(item, dict):
                        return UNKNOWN
                    entity_id = item.get("entity_id")
                    if (not isinstance(entity_id, str) or not entity_id or entity_id != entity_id.strip()
                        or entity_id in seen_ids or item.get("entity_type", entity_type) != entity_type):
                        return UNKNOWN
                    seen_ids.add(entity_id)
                    snapshot = _snapshot(item)
                    if not isinstance(snapshot, dict):
                        return UNKNOWN
                    found.append({"entity_id": entity_id, **snapshot})
                if len(found) > total or next_cursor is None and len(found) != total:
                    return UNKNOWN
                if next_cursor is None:
                    return found if found else EMPTY
                if not rows or len(found) == total:
                    return UNKNOWN
                seen_cursors.add(next_cursor)
                cursor = next_cursor
        except Exception:
            return UNKNOWN


def _snapshot(data: dict) -> dict | None:
    snapshot = data.get("snapshot")
    if isinstance(snapshot, dict) and isinstance(snapshot.get("snapshot"), dict):
        return snapshot["snapshot"]
    return snapshot if isinstance(snapshot, dict) else None


class NeotomaRecordReader(_NeotomaHTTP):
    """Read-only RecordReader implementation."""

    def read_rows(self, entity_type: str, *, scope: str) -> list[dict] | Empty | Unknown:
        # `scope` identifies the engine step requesting the read. The record
        # protocol's fake returns all rows of the requested entity type too.
        return self._query(entity_type)

    def get_workflow_declaration(self, declaration_scope: str, workflow_type: str) -> WorkflowDeclaration | Unknown:
        rows = self._query("workflow_declaration")
        if rows is UNKNOWN or rows is EMPTY:
            return UNKNOWN
        matches = [row for row in rows if row.get("declaration_scope") == declaration_scope and row.get("workflow_type") == workflow_type]
        if len(matches) != 1:
            return UNKNOWN
        item = matches[0]
        raw_steps = item.get("steps")
        if not isinstance(raw_steps, list):
            return UNKNOWN
        try:
            steps = tuple(_step(raw) for raw in raw_steps)
            if len({step.name for step in steps}) != len(steps):
                return UNKNOWN
            return WorkflowDeclaration(item["entity_id"], declaration_scope, workflow_type, steps)
        except (KeyError, TypeError, ValueError):
            return UNKNOWN


def _step(raw: object) -> StepDeclaration:
    if not isinstance(raw, dict):
        raise ValueError("invalid step")
    name = raw.get("name")
    owner = raw.get("owner_role")
    reads = raw.get("reads_to_enter", [])
    successors = raw.get("successors", [])
    none_permitted = raw.get("none_permitted", False)
    if (not isinstance(name, str) or not name or not isinstance(owner, str) or not owner
        or not isinstance(reads, list) or not all(isinstance(value, str) and value for value in reads)
        or not isinstance(successors, list) or not all(isinstance(value, str) and value for value in successors)
        or not isinstance(none_permitted, bool)):
        raise ValueError("invalid step")
    return StepDeclaration(name, owner, tuple(reads), tuple(successors), none_permitted)


class NeotomaCheckpointWriter(_NeotomaHTTP):
    """CheckpointWriter for a caller-attested disposable instance only."""

    def __init__(self, base_url: str, token_provider: Callable[[], str], *, http: httpx.BaseTransport,
                 non_production: NonProductionMarker | None = None,
                 pace_seconds: float = REQUEST_PACE_SECONDS) -> None:
        if (
            not isinstance(non_production, NonProductionMarker)
            or non_production.instance_label != "disposable"
            or guess_instance_label(base_url) != "disposable"
        ):
            raise ProductionWriteRefused("a disposable instance marker is required")
        super().__init__(base_url, token_provider, http=http, pace_seconds=pace_seconds)
        self.instance_label = non_production.instance_label

    def raise_checkpoint(self, task_id: str, reason: str, *, idempotency_key: str,
                         needed_input: str | None = None) -> CheckpointRaised:
        fields = {"entity_type": LIVE_CHECKPOINT_TYPE, "task_id": task_id, "reason": reason,
                  "idempotency_key": idempotency_key, "needed_input": needed_input}
        data = self._json("POST", "/store", body={"entities": [fields], "idempotency_key": idempotency_key,
                                                    "observation_source": "workflow_state"})
        entities = data.get("entities")
        if not isinstance(entities, list) or len(entities) != 1 or not isinstance(entities[0], dict):
            raise RuntimeError("Neotoma write read-back failed")
        entity_id = entities[0].get("entity_id")
        if not isinstance(entity_id, str) or not entity_id:
            raise RuntimeError("Neotoma write read-back failed")
        snapshot = _snapshot(self._json("GET", f"/entities/{entity_id}"))
        if not isinstance(snapshot, dict) or any(snapshot.get(key, object()) != value for key, value in fields.items()):
            raise RuntimeError("Neotoma write read-back failed")
        return CheckpointRaised(task_id, reason, idempotency_key, needed_input)

    def open_checkpoints_for_task(self, task_id: str) -> list[CheckpointRaised]:
        rows = self._query(LIVE_CHECKPOINT_TYPE)
        if rows is UNKNOWN:
            raise RuntimeError("Neotoma checkpoint read failed")
        if rows is EMPTY:
            return []
        result = []
        for row in rows:
            if row.get("task_id") != task_id or row.get("status", "open") != "open":
                continue
            if not all(isinstance(row.get(key), str) and row[key] for key in ("reason", "idempotency_key")):
                raise RuntimeError("Neotoma checkpoint read failed")
            result.append(CheckpointRaised(task_id, row["reason"], row["idempotency_key"], row.get("needed_input")))
        return result
