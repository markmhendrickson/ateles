"""
lib/daemon_runtime/sse_client.py — Neotoma SSE subscription for T3 daemons.

Subscribes to the Neotoma entity event stream. Daemons use this to react
to entity changes (tasks due, issues created, etc.) without polling.

Usage:

    async def handle_event(event: NeotomaEvent):
        if event.entity_type == "task" and event.action == "updated":
            ...

    sse = SSEClient(entity_types=["task", "event"])
    await sse.stream(handle_event)

The stream auto-reconnects with exponential backoff on disconnect.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

import httpx

log = logging.getLogger(__name__)

NEOTOMA_BASE_URL = os.environ.get(
    "NEOTOMA_BASE_URL", "https://neotoma.markmhendrickson.com"
)
NEOTOMA_BEARER_TOKEN = os.environ.get("NEOTOMA_BEARER_TOKEN", "")

SSE_RECONNECT_DELAY_BASE = 2  # seconds
SSE_RECONNECT_DELAY_MAX = 60  # seconds
# Longest the stream may go without delivering a single byte before it is
# treated as dead and reconnected. Neotoma writes an `event: ping` heartbeat
# every 25s on /events/stream, so a healthy quiet stream never comes close;
# 90s tolerates two missed heartbeats. Without a limit (the old timeout=None)
# a connection that went silent was never noticed: on 5 Nov 2026 Apis heard
# nothing for 15 minutes while tasks kept being filed. Only the read limit is
# set; connect, write and pool keep their previous (unlimited) behaviour. The
# limit applies to each socket read, so time a handler spends on an event does
# not count against it.
SSE_READ_TIMEOUT_SECONDS = 90.0


# Neotoma stamps ``action: "created"`` on BOTH ``entity.created`` and
# ``observation.created``. An observation is written for every store and every
# correction, and a correction to an existing entity emits ``observation.created``
# before ``entity.updated`` (neotoma src/services/correction.ts,
# src/events/substrate_store_emit.ts). Read as a creation, a correction to any
# task a daemon had not seen since its last restart re-ran the whole create path
# (13 Nov 2026: ~90 old tasks corrected, closures reverted, spurious PLAN
# checkpoints). A new entity still emits ``entity.created``, so nothing that is
# genuinely new is lost. Normalised here so every consumer keyed on
# ``action == "created"`` is fixed at once.
OBSERVED_ACTION = "observed"


def _action_of(data: dict) -> str:
    """The daemon-facing action: only an entity creation (or a legacy event that
    names no ``event_type``) counts as ``created``."""
    action = data.get("action", "")
    if action == "created" and data.get("event_type") == "observation.created":
        return OBSERVED_ACTION
    return action


@dataclass
class NeotomaEvent:
    """A single event from the Neotoma SSE stream."""

    event_type: str = ""  # e.g. "entity_updated", "entity_created"
    entity_type: str = ""  # e.g. "task", "event"
    entity_id: str = ""
    action: str = ""  # created | updated | deleted | observed (observation.created)
    snapshot: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)
    # True once ``snapshot`` is known to reflect what Neotoma actually holds:
    # either the stream embedded it, or hydrate_snapshot fetched it successfully.
    # False means "we do not know what is in this entity" — which is NOT the same
    # as "this entity is empty", and callers that route on snapshot fields must
    # not treat the two alike. See ateles no-owner loop: a 502 during hydration
    # left snapshot={} and Apis escalated a fully-tagged task as unroutable.
    hydrated: bool = False
    # The entity's own creation stamp from the hydrating read (top-level
    # ``created_at``, beside ``snapshot``), or "" when the read gave none. Kept
    # off ``snapshot`` so the snapshot stays exactly what Neotoma computed.
    created_at: str = ""

    @classmethod
    def from_raw(cls, data: dict) -> NeotomaEvent:
        return cls(
            event_type=data.get("event_type", ""),
            entity_type=data.get("entity_type", ""),
            entity_id=data.get("entity_id", ""),
            action=_action_of(data),
            snapshot=data.get("snapshot") or {},
            # A snapshot embedded in the event is authoritative; without one we
            # have not yet read the entity, so hydrated stays False until
            # hydrate_snapshot succeeds.
            hydrated=isinstance(data.get("snapshot"), dict)
            and bool(data.get("snapshot")),
            raw=data,
        )


async def hydrate_snapshot(event: NeotomaEvent) -> NeotomaEvent:
    """
    Ensure ``event.snapshot`` is populated by fetching the entity if needed.

    The Neotoma SSE stream delivers only event metadata (entity_id, entity_type,
    action) — it does NOT embed the entity snapshot. Daemons that route on
    snapshot fields (tags, assigned_to, labels, title) therefore see an empty
    dict and drop every event unless they re-fetch. This helper performs that
    fetch in place: it GETs ``/entities/{entity_id}`` and fills
    ``event.snapshot`` from the response.

    Async so the fetch never blocks the daemon event loop: a slow Neotoma
    response yields to other tasks instead of stalling the whole dispatch loop.
    ``await`` it at the top of each handler.

    Open-mode aware: sends a Bearer header only when NEOTOMA_BEARER_TOKEN is set,
    matching how the stream itself connects to an open-mode Neotoma.

    Idempotent and fail-soft: a no-op when the snapshot is already present or the
    event has no entity_id; on any fetch error it logs and returns the event
    unchanged (with an empty snapshot) rather than raising, so a transient
    Neotoma blip never crashes the dispatch loop.
    """
    if event.snapshot:
        event.hydrated = True
        return event
    if not event.entity_id:
        return event

    headers: dict = {}
    if NEOTOMA_BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {NEOTOMA_BEARER_TOKEN}"

    url = f"{NEOTOMA_BASE_URL}/entities/{event.entity_id}"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        # GET /entities/{id} returns the computed snapshot fields directly under
        # the top-level "snapshot" key (title, tags, assigned_to, ...).
        snapshot = data.get("snapshot")
        event.snapshot = snapshot if isinstance(snapshot, dict) else {}
        created_at = data.get("created_at")
        event.created_at = created_at if isinstance(created_at, str) else ""
        # The read succeeded, so the snapshot — even an empty one — is what
        # Neotoma holds. Only now may a caller route on its absence of fields.
        event.hydrated = True
    except Exception as exc:  # noqa: BLE001 — never crash the dispatch loop
        # Deliberately leave hydrated=False. Returning an empty snapshot with no
        # marker is what let a transient 502 be read as "this task has no tags".
        event.hydrated = False
        log.warning(
            f"[sse] could not hydrate snapshot for {event.entity_type}/"
            f"{event.entity_id}: {exc} — snapshot UNKNOWN (not empty); "
            "callers must not route on it"
        )
    return event


EventHandler = Callable[[NeotomaEvent], Awaitable[None]]


class SSEClient:
    """
    Async SSE client for the Neotoma entity event stream.

    entity_types: subscribe only to events for these entity types (empty = all)
    handler_name: used in log messages
    subscription_id: Neotoma SSE subscription UUID (required by the server).
        Pass the ID returned by POST /events/subscriptions (or the MCP
        `subscribe` tool with delivery_method="sse"). Set the env var
        NEOTOMA_SSE_SUBSCRIPTION_ID_<HANDLER_NAME_UPPER> to inject it at
        runtime without code changes.
    """

    def __init__(
        self,
        entity_types: list[str] | None = None,
        handler_name: str = "daemon",
        bearer_token: str | None = None,
        base_url: str | None = None,
        subscription_id: str | None = None,
    ) -> None:
        self.entity_types = entity_types or []
        self.handler_name = handler_name
        self._token = bearer_token or NEOTOMA_BEARER_TOKEN
        self._base_url = base_url or NEOTOMA_BASE_URL
        self._running = False
        # Allow per-daemon env-var override: NEOTOMA_SSE_SUBSCRIPTION_ID_ANTHUS etc.
        env_key = f"NEOTOMA_SSE_SUBSCRIPTION_ID_{handler_name.upper()}"
        self._subscription_id = (
            subscription_id
            or os.environ.get(env_key)
            or os.environ.get("NEOTOMA_SSE_SUBSCRIPTION_ID")
        )

    async def stream(
        self,
        handler: EventHandler,
        reconnect: bool = True,
    ) -> None:
        """
        Subscribe to Neotoma SSE stream and call handler for each event.
        Runs until stop() is called or reconnect=False and stream ends.
        """
        self._running = True
        delay = SSE_RECONNECT_DELAY_BASE

        while self._running:
            try:
                await self._connect_and_stream(handler)
                delay = SSE_RECONNECT_DELAY_BASE  # reset on clean disconnect
            except asyncio.CancelledError:
                break
            except httpx.ReadTimeout:
                # str(ReadTimeout) is often empty, so say what happened.
                log.warning(
                    f"[{self.handler_name}] SSE stream silent for "
                    f"{SSE_READ_TIMEOUT_SECONDS}s (no heartbeat) — "
                    f"reconnecting in {delay}s"
                )
                if not reconnect:
                    break
                await asyncio.sleep(delay)
                delay = min(delay * 2, SSE_RECONNECT_DELAY_MAX)
            except Exception as exc:
                log.warning(
                    f"[{self.handler_name}] SSE stream error: {exc} — "
                    f"reconnecting in {delay}s"
                )
                if not reconnect:
                    break
                await asyncio.sleep(delay)
                delay = min(delay * 2, SSE_RECONNECT_DELAY_MAX)

    def stop(self) -> None:
        self._running = False

    async def _connect_and_stream(self, handler: EventHandler) -> None:
        if not self._token:
            # Open-mode Neotoma instances (no NEOTOMA_BEARER_TOKEN configured
            # server-side) accept unauthenticated requests and reject any bearer
            # token. Connect without an Authorization header rather than skipping.
            log.info(
                f"[{self.handler_name}] NEOTOMA_BEARER_TOKEN not set — "
                "connecting to SSE stream without auth (open-mode Neotoma)"
            )

        if not self._subscription_id:
            log.warning(
                f"[{self.handler_name}] NEOTOMA_SSE_SUBSCRIPTION_ID not set — "
                "SSE subscription skipped (create a subscription via Neotoma MCP "
                "subscribe tool with delivery_method=sse and set "
                f"NEOTOMA_SSE_SUBSCRIPTION_ID_{self.handler_name.upper()})"
            )
            self._running = False
            return

        url = f"{self._base_url}/events/stream"
        params: dict[str, str] = {"subscription_id": self._subscription_id}
        if self.entity_types:
            params["entity_types"] = ",".join(self.entity_types)

        headers = {
            "Accept": "text/event-stream",
            "Cache-Control": "no-cache",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"

        log.info(
            f"[{self.handler_name}] Connecting to SSE stream "
            f"(entity_types={self.entity_types or 'all'})"
        )

        timeout = httpx.Timeout(None, read=SSE_READ_TIMEOUT_SECONDS)
        async with httpx.AsyncClient(timeout=timeout) as client:
            async with client.stream(
                "GET", url, headers=headers, params=params
            ) as resp:
                resp.raise_for_status()
                log.info(f"[{self.handler_name}] SSE stream connected.")
                async for event in _parse_sse(resp):
                    if not self._running:
                        break
                    if event:
                        try:
                            await handler(event)
                        except Exception as exc:
                            # exc_info: without the traceback this logs only
                            # the exception text, which names neither the file
                            # nor the line — a handler fault then has to be
                            # re-reproduced by hand before it can be read.
                            log.error(
                                f"[{self.handler_name}] Handler error for "
                                f"{event.entity_type}/{event.entity_id}: {exc}",
                                exc_info=True,
                            )


async def _parse_sse(resp: httpx.Response) -> AsyncIterator[NeotomaEvent | None]:
    """Parse SSE lines into NeotomaEvent objects."""
    data_lines: list[str] = []
    async for line in resp.aiter_lines():
        line = line.strip()
        if line.startswith("data:"):
            data_lines.append(line[5:].strip())
        elif line == "" and data_lines:
            raw_str = "\n".join(data_lines)
            data_lines = []
            if raw_str in ("", "ping", ":ping"):
                yield None
                continue
            try:
                data = json.loads(raw_str)
                yield NeotomaEvent.from_raw(data)
            except json.JSONDecodeError:
                log.debug(f"[sse] Non-JSON event data: {raw_str[:100]!r}")
                yield None
        elif line.startswith(":"):
            # SSE comment / heartbeat
            yield None
