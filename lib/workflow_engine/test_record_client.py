"""HTTP contract tests for the workflow engine record seam."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread

import httpx
import pytest

from lib.workflow_engine.record import EMPTY, UNKNOWN, ProductionWriteRefused
from lib.workflow_engine.record_client import (
    LIVE_CHECKPOINT_TYPE,
    REQUEST_PACE_SECONDS,
    NeotomaCheckpointWriter,
    NeotomaRecordReader,
    NonProductionMarker,
)

BASE = "https://disposable.example.invalid"
TOKEN = "synthetic-private-token"


def reader(handler, **kwargs):
    return NeotomaRecordReader(BASE, lambda: TOKEN, http=httpx.MockTransport(handler), **kwargs)


def page(rows, *, total=None, next_cursor=None):
    return httpx.Response(200, json={"entities": rows, "total": len(rows) if total is None else total, "next_cursor": next_cursor})


def row(name="one"):
    return {"entity_id": name, "entity_type": "task", "snapshot": {"entity_id": name}}


def test_failed_read_is_unknown():
    assert reader(lambda request: httpx.Response(503)).read_rows("task", scope="step") is UNKNOWN


def test_empty_200_is_empty():
    assert reader(lambda request: page([])).read_rows("task", scope="step") is EMPTY


def test_truncated_page_is_unknown():
    assert reader(lambda request: page([row()], total=2)).read_rows("task", scope="step") is UNKNOWN


def test_cursor_paging_reads_all_pages_in_order():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        return page([row("first")], total=2, next_cursor="cursor-2") if len(bodies) == 1 else page([row("second")], total=2)

    result = reader(handler, pace_seconds=0).read_rows("task", scope="step")
    assert [item["entity_id"] for item in result] == ["first", "second"]
    assert "offset" not in bodies[0] and bodies[1]["cursor"] == "cursor-2"


def test_redirect_never_forwards_token():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "https://another.invalid/steal"})

    assert reader(handler).read_rows("task", scope="step") is UNKNOWN
    assert len(calls) == 1


def test_write_requires_marker_before_request():
    calls = []
    with pytest.raises(ProductionWriteRefused):
        NeotomaCheckpointWriter(BASE, lambda: TOKEN, http=httpx.MockTransport(lambda request: calls.append(request)))
    assert calls == []


def test_production_url_refused_even_with_disposable_marker():
    with pytest.raises(ProductionWriteRefused):
        NeotomaCheckpointWriter(
            "https://records.example.invalid",
            lambda: TOKEN,
            http=httpx.MockTransport(lambda request: pytest.fail("request sent")),
            non_production=NonProductionMarker("disposable"),
        )


def test_write_readback_missing_field_fails():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/store":
            return httpx.Response(200, json={"entities": [{"entity_id": "checkpoint-1"}]})
        return httpx.Response(200, json={"snapshot": {"snapshot": {"task_id": "task-1"}}})

    writer = NeotomaCheckpointWriter(BASE, lambda: TOKEN, http=httpx.MockTransport(handler), non_production=NonProductionMarker("disposable"), pace_seconds=0)
    with pytest.raises(RuntimeError, match="read-back"):
        writer.raise_checkpoint("task-1", "missing", idempotency_key="key-1")
    assert [request.url.path for request in calls] == ["/store", "/entities/checkpoint-1"]


def test_write_matching_readback_succeeds():
    fields = {"entity_type": LIVE_CHECKPOINT_TYPE, "task_id": "task-1", "reason": "missing", "idempotency_key": "key-1", "needed_input": None}

    def handler(request):
        if request.url.path == "/store":
            return httpx.Response(200, json={"entities": [{"entity_id": "checkpoint-1"}]})
        return httpx.Response(200, json={"snapshot": {"snapshot": fields | {"status": "open"}}})

    writer = NeotomaCheckpointWriter(BASE, lambda: TOKEN, http=httpx.MockTransport(handler), non_production=NonProductionMarker("disposable"), pace_seconds=0)
    assert writer.raise_checkpoint("task-1", "missing", idempotency_key="key-1").task_id == "task-1"


def test_token_absent_from_repr_and_exception():
    client = reader(lambda request: (_ for _ in ()).throw(RuntimeError(TOKEN)))
    assert TOKEN not in repr(client)
    assert client.read_rows("task", scope="step") is UNKNOWN
    writer = NeotomaCheckpointWriter(BASE, lambda: TOKEN, http=httpx.MockTransport(lambda request: (_ for _ in ()).throw(RuntimeError(TOKEN))), non_production=NonProductionMarker("disposable"))
    assert TOKEN not in repr(writer)
    with pytest.raises(RuntimeError) as error:
        writer.raise_checkpoint("task-1", "reason", idempotency_key="key-1")
    assert TOKEN not in str(error.value)


def test_default_pacing_constant_honored(monkeypatch):
    times = []
    monkeypatch.setattr("lib.workflow_engine.record_client.sleep", times.append)
    client = reader(lambda request: page([row("one")], total=2, next_cursor="next") if not times else page([row("two")], total=2))
    assert len(client.read_rows("task", scope="step")) == 2
    assert times == [REQUEST_PACE_SECONDS]


def test_connect_failure_retried_once_read_timeout_not_retried():
    calls = []

    def connect(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ConnectError("before send")
        return page([])

    assert reader(connect).read_rows("task", scope="step") is EMPTY
    assert len(calls) == 2
    calls.clear()

    def timeout(request):
        calls.append(request)
        raise httpx.ReadTimeout("slow")

    assert reader(timeout).read_rows("task", scope="step") is UNKNOWN
    assert len(calls) == 1


def test_workflow_declaration_hydrates_ordered_steps():
    declaration = {
        "entity_id": "declaration-1",
        "entity_type": "workflow_declaration",
        "snapshot": {
            "declaration_scope": "sample",
            "workflow_type": "simple",
            "steps": [
                {"name": "first", "owner_role": "worker", "successors": ["second"]},
                {"name": "second", "owner_role": "worker", "reads_to_enter": ["task"]},
            ],
        },
    }
    client = reader(lambda request: page([declaration]))
    result = client.get_workflow_declaration("sample", "simple")
    assert [step.name for step in result.steps] == ["first", "second"]
    assert result.steps[1].reads_to_enter == ("task",)


def test_loopback_http_server_reads_genuine_empty_result():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            self.rfile.read(length)
            body = json.dumps({"entities": [], "total": 0, "next_cursor": None}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 2
        thread = Thread(target=server.handle_request)
        thread.start()
        try:
            client = NeotomaRecordReader(f"http://127.0.0.1:{server.server_port}", lambda: TOKEN, http=httpx.HTTPTransport(), pace_seconds=0)
            assert client.read_rows("task", scope="step") is EMPTY
        finally:
            thread.join(timeout=3)
