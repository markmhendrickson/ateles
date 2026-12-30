"""Effect tests for releasing an operator-approved checkpoint (ateles#1141).

The MCP tool is the public surface, so these tests enter through
``server._resolve_checkpoint``.  The release itself must still travel through
Apis's existing ``handle_checkpoint_brief`` consumer; the test never invokes
that consumer directly.

Before the fix, ``test_approve_releases_task_and_marks_brief_consumed`` failed
because ``dispatch_task`` was never called and the task stayed
``awaiting_approval`` with its hold reason intact.  A test that asserted only
the brief's new ``approved`` status passed on the broken implementation.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import importlib.util
import json
import logging
import plistlib
import sys
import types
from pathlib import Path

import pytest
import yaml

_HERE = Path(__file__).resolve().parent
_MCP_DIR = _HERE.parent.parent / "mcp" / "ateles"
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_MCP_DIR))

# The daemon test lane intentionally does not install the MCP SDK.  The release
# logic exercised here is a plain function in server.py, so provide only the
# import-time shapes that module needs.  The dedicated MCP lane still runs the
# real SDK and its stdio smoke tests.
if importlib.util.find_spec("mcp") is None:
    mcp_module = types.ModuleType("mcp")
    server_module = types.ModuleType("mcp.server")
    stdio_module = types.ModuleType("mcp.server.stdio")
    types_module = types.ModuleType("mcp.types")

    class _Shape:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    server_module.Server = _Shape
    stdio_module.stdio_server = None
    types_module.TextContent = _Shape
    types_module.Tool = _Shape
    types_module.CallToolResult = _Shape
    types_module.Resource = _Shape
    lowlevel = types.ModuleType("mcp.server.lowlevel")
    helper = types.ModuleType("mcp.server.lowlevel.helper_types")
    helper.ReadResourceContents = _Shape
    sys.modules.update(
        {
            "mcp": mcp_module,
            "mcp.server": server_module,
            "mcp.server.stdio": stdio_module,
            "mcp.types": types_module,
            "mcp.server.lowlevel": lowlevel,
            "mcp.server.lowlevel.helper_types": helper,
        }
    )

import apis  # noqa: E402
import server  # noqa: E402
from lib.daemon_runtime import gating as gating_module  # noqa: E402
from lib.daemon_runtime.gating import (  # noqa: E402
    ExecutionPolicy,
    build_checkpoint_authorization_envelope,
    evaluate_gate,
)

TEST_RESOLVER_JKT = "A" * 43
TEST_OWNER = "11111111-1111-4111-8111-111111111111"
TEST_OTHER_OWNER = "22222222-2222-4222-8222-222222222222"

CHECKPOINT_TYPE = "checkpoint_" + "brief"
REAL_READ_AUTHENTICATED_RESOLUTION = (
    gating_module.read_authenticated_checkpoint_resolution
)
REAL_READ_AUTHORIZATION = gating_module.read_authenticated_checkpoint_authorization
REAL_FETCH_ENTITY_USER_ID = gating_module.fetch_entity_user_id
REAL_RESOLVER_AUTHORITY = server._checkpoint_resolver_authority
REAL_AUTHENTICATE_RESOLVER = server._authenticate_checkpoint_resolver
REAL_CORRECT = server._correct


class _Notifier:
    def __init__(self):
        self.sent: list[str] = []

    def send(self, message, priority=None, handler=None, **kwargs):
        self.sent.append(message)

    def clear_dedupe(self, key):
        pass


@pytest.mark.asyncio
async def test_startup_replays_approved_checkpoint_once(
    monkeypatch, release_store, caplog
):
    records, brief_id, task_id = release_store
    records[brief_id]["snapshot"]["status"] = "approved"
    queries = []

    def query(entity_type, *, snapshot_filters, limit, strict):
        queries.append((entity_type, snapshot_filters, limit, strict))
        return [records[brief_id]]

    monkeypatch.setattr(apis, "query_all_entities", query)
    notifier = _Notifier()
    caplog.set_level(logging.INFO)

    first = await apis.replay_approved_checkpoints_startup(notifier)
    second = await apis.replay_approved_checkpoints_startup(notifier)

    assert first == (1, 1)
    assert second == (0, 0)
    assert records[task_id]["snapshot"]["status"] == "routed"
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is True
    assert len(queries) == 2
    assert queries[0] == (
        CHECKPOINT_TYPE,
        {"status": {"op": "eq", "value": "approved"}},
        apis.APPROVED_CHECKPOINT_STARTUP_CAP,
        True,
    )
    assert "approved-but-undispatched checkpoints found=1 dispatched=1" in caplog.text


@pytest.mark.asyncio
async def test_startup_does_not_release_changed_task(monkeypatch, release_store):
    records, brief_id, task_id = release_store
    records[brief_id]["snapshot"]["status"] = "approved"
    records[task_id]["snapshot"]["body"] = "Changed after approval"
    monkeypatch.setattr(
        apis, "query_all_entities", lambda *args, **kwargs: [records[brief_id]]
    )
    dispatches = []

    async def dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", dispatch)

    assert await apis.replay_approved_checkpoints_startup(_Notifier()) == (1, 0)
    assert dispatches == []
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
    assert records[brief_id]["snapshot"]["status"] == "approved_requires_fresh_approval"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["blocked", "done"])
async def test_startup_skips_tasks_outside_approval_hold(
    status, monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    records[brief_id]["snapshot"]["status"] = "approved"
    records[task_id]["snapshot"]["status"] = status
    monkeypatch.setattr(
        apis, "query_all_entities", lambda *args, **kwargs: [records[brief_id]]
    )

    assert await apis.replay_approved_checkpoints_startup(_Notifier()) == (0, 0)
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is False


@pytest.mark.asyncio
async def test_startup_unknown_checkpoint_list_dispatches_nothing(
    monkeypatch, release_store, caplog
):
    records, brief_id, task_id = release_store
    records[brief_id]["snapshot"]["status"] = "approved"
    monkeypatch.setattr(apis, "query_all_entities", lambda *args, **kwargs: None)

    assert await apis.replay_approved_checkpoints_startup(_Notifier()) is None
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is False
    assert "found=unknown dispatched=0" in caplog.text


async def _resolve(
    checkpoint_id: str,
    action: str,
    resolver_aauth_headers: dict[str, str] | None = None,
) -> dict:
    """Accept both the old sync shape and the fixed async implementation."""
    if resolver_aauth_headers is None:
        resolver_aauth_headers = {
            "signature-key": "caller-proof",
            "signature-input": "caller-proof",
            "signature": "caller-proof",
            "content-digest": "caller-proof",
            "content-type": "application/json",
        }
    result = server._resolve_checkpoint(
        checkpoint_id, action, resolver_aauth_headers=resolver_aauth_headers
    )
    if inspect.isawaitable(result):
        return await result
    return result


@pytest.fixture
def release_store(monkeypatch, tmp_path):
    brief_id = "ent_cp1"
    task_id = "ent_task_1"
    records = {
        brief_id: {
            "entity_id": brief_id,
            "entity_type": CHECKPOINT_TYPE,
            "observation_count": 1,
            "last_observation_at": "2026-09-21T00:00:00Z",
            "entity_version": "v1",
            "snapshot": {
                "status": "awaiting_operator",
                "resolved_dispatched": False,
                "task_entity_id": task_id,
                "gate_action": "checkpoint_plan_approval",
                "blast_radius": "low",
                "policy_entity_id": "default",
                "title": "Approve the bounded implementation",
            },
        },
        task_id: {
            "entity_id": task_id,
            "entity_type": "task",
            "observation_count": 1,
            "last_observation_at": "2026-09-21T00:00:00Z",
            "snapshot": {
                "status": "awaiting_approval",
                "blocked_reason": "waiting for operator approval",
                "assigned_to": "cicada",
                "repo": "markmhendrickson/ateles",
                "title": "Implement the bounded change",
                "body": "Engineering work in the dispatcher.",
                "action_type": "local_edit",
                "confidence": 0.3,
            },
        },
    }
    observations = {
        brief_id: [{"id": "obs-brief-create", "user_id": TEST_OWNER}],
        task_id: [{"id": "obs-task-create", "user_id": TEST_OWNER}],
    }
    records["_observations"] = observations

    def get(path, params=None):
        return records.get(path.rsplit("/", 1)[-1])

    def _bump_version(record):
        # Each committed write moves the entity version, as Neotoma's does.
        version = record.get("entity_version")
        if isinstance(version, str) and version.startswith("v"):
            record["entity_version"] = f"v{int(version[1:]) + 1}"

    def correct(entity_id, entity_type, field, value, idempotency_key, **kwargs):
        record = records.get(entity_id)
        if record is None or record["entity_type"] != entity_type:
            return False
        expected = kwargs.get("expected_version")
        if expected and expected != record.get("entity_version"):
            # 409 ERR_FIELD_VERSION_CONFLICT: nothing written.
            return False
        record["snapshot"][field] = value
        _bump_version(record)
        return True

    def fetch_task(task_entity_id):
        record = records.get(task_entity_id)
        if record is None or record["entity_type"] != "task":
            return None
        return record["snapshot"]

    def set_status(task_entity_id, status, *, reason=None, **kwargs):
        value = status.value if hasattr(status, "value") else str(status)
        records[task_entity_id]["snapshot"]["status"] = value
        if reason is not None:
            records[task_entity_id]["snapshot"]["blocked_reason"] = reason
        return True

    def stamp(checkpoint_entity_id, *, handler, expected_version=None):
        # Models the /correct the real stamp sends: a stale expected_version is
        # refused (409 ERR_FIELD_VERSION_CONFLICT) and writes nothing; a
        # committed write bumps the version. The idempotent path is modelled as
        # returning a non-null snapshot, so it alone never refuses a claim.
        record = records[checkpoint_entity_id]
        if expected_version and expected_version != record.get("entity_version"):
            return False
        record["snapshot"]["resolved_dispatched"] = True
        _bump_version(record)
        return True

    def close_without_release(checkpoint_entity_id, *, handler, reason):
        records[checkpoint_entity_id]["snapshot"]["status"] = "approved_no_release"
        return True

    def require_fresh(checkpoint_entity_id, *, handler, reason):
        records[checkpoint_entity_id]["snapshot"]["status"] = (
            "approved_requires_fresh_approval"
        )
        return True

    monkeypatch.setattr(server, "_get", get)
    monkeypatch.setattr(server, "_correct", correct)
    monkeypatch.setattr(
        server,
        "_checkpoint_resolver_authority",
        lambda checkpoint_id, record: (
            "ateles@ateles-swarm",
            TEST_RESOLVER_JKT,
            TEST_OWNER,
        ),
    )
    monkeypatch.setattr(
        server,
        "_authenticate_checkpoint_resolver",
        lambda *args, **kwargs: {"sub": "ateles@ateles-swarm"},
    )
    monkeypatch.setattr(apis, "fetch_task_snapshot", fetch_task)
    monkeypatch.setattr(
        apis,
        "fetch_task_record",
        lambda entity_id: (
            records.get(entity_id)
            if records.get(entity_id, {}).get("entity_type") == "task"
            else None
        ),
    )
    monkeypatch.setattr(
        apis,
        "fetch_checkpoint_record",
        lambda entity_id: (
            records.get(entity_id)
            if records.get(entity_id, {}).get("entity_type") == CHECKPOINT_TYPE
            else None
        ),
    )
    monkeypatch.setattr(
        gating_module,
        "_fetch_entity_observations",
        lambda entity_id: observations.get(entity_id, []),
    )
    monkeypatch.setattr(apis, "fetch_entity_user_id", REAL_FETCH_ENTITY_USER_ID)
    monkeypatch.setattr(
        gating_module, "fetch_entity_user_id", REAL_FETCH_ENTITY_USER_ID
    )
    # The scope gate reads the observation history strictly; serve the same
    # observations the fixture serves to every other reader.
    monkeypatch.setattr(
        apis,
        "fetch_entity_observations_strict",
        lambda entity_id: list(gating_module._fetch_entity_observations(entity_id)),
    )
    policy = ExecutionPolicy(
        entity_id="default",
        low_blast_action_types=frozenset({"local_edit"}),
        high_blast_action_types=frozenset(),
        loaded=True,
    )
    decision = evaluate_gate(confidence=0.3, action_type="local_edit", policy=policy)
    encoded_authority = build_checkpoint_authorization_envelope(
        task_record=records[task_id],
        policy=policy,
        decision=decision,
        action_type="local_edit",
        user_id=TEST_OWNER,
        required_approver_jkt=TEST_RESOLVER_JKT,
    )
    authority = json.loads(encoded_authority)
    records[brief_id]["snapshot"]["body"] = encoded_authority
    monkeypatch.setattr(
        apis,
        "read_authenticated_checkpoint_authorization",
        lambda checkpoint_id, record: (
            dict(authority)
            if (record.get("snapshot") or {}).get("body") == encoded_authority
            else None
        ),
    )

    def read_matching_approval(
        checkpoint_id,
        record,
        *,
        required_approver_sub,
        required_approver_jkt,
        expected_user_id,
        expected_resolution="approved",
    ):
        assert checkpoint_id == brief_id
        assert required_approver_sub == "ateles@ateles-swarm"
        assert required_approver_jkt == TEST_RESOLVER_JKT
        assert expected_user_id == TEST_OWNER
        return {
            "principal_sub": "ateles@ateles-swarm",
            "observation_id": "obs-approval",
        }

    monkeypatch.setattr(
        gating_module,
        "read_authenticated_checkpoint_resolution",
        read_matching_approval,
    )
    monkeypatch.setattr(
        apis,
        "read_authenticated_checkpoint_resolution",
        read_matching_approval,
        raising=False,
    )
    monkeypatch.setattr(apis, "resolve_policy_for_agent", lambda skill: policy)
    monkeypatch.setattr(apis, "set_task_status", set_status)
    monkeypatch.setattr(
        apis,
        "mark_task_declined",
        lambda entity_id, **kwargs: set_status(entity_id, "declined"),
    )
    monkeypatch.setattr(apis, "stamp_checkpoint_dispatched", stamp)
    monkeypatch.setattr(
        apis,
        "close_checkpoint_without_release",
        close_without_release,
        raising=False,
    )
    monkeypatch.setattr(apis, "require_fresh_checkpoint_approval", require_fresh)
    monkeypatch.setattr(
        apis, "_file_fresh_checkpoint", lambda **kwargs: "ent_fresh_checkpoint"
    )
    monkeypatch.setattr(apis, "DRY_RUN", True)
    monkeypatch.setenv(
        "APIS_CHECKPOINT_DENIAL_DIR", str(tmp_path / "checkpoint-denials")
    )
    monkeypatch.setattr(apis.Notifier, "from_neotoma", lambda: _Notifier())

    # Keep the effect test hermetic: ActivityLogger is observability, not the
    # release mechanism under test.
    class _Job:
        def finished(self, message):
            return None

    monkeypatch.setattr(apis._activity, "started", lambda message: _Job())

    return records, brief_id, task_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "approval_failure",
    ["missing", "unreadable", "mismatched"],
)
async def test_unattributed_approval_never_reaches_gate_override(
    approval_failure, monkeypatch, release_store
):
    """The actual override sink must fail closed on approval attribution."""
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief["status"] = "approved"
    records[brief_id]["provenance"] = {"status": "obs-approval"}
    observations = [
        {
            "id": "obs-approval",
            "fields": {"status": "approved"},
            "user_id": TEST_OWNER,
            "provenance": {
                "agent_sub": "ateles@ateles-swarm",
                "agent_thumbprint": TEST_RESOLVER_JKT,
                "attribution_tier": "software",
            },
        }
    ]
    if approval_failure == "missing":
        records[brief_id]["provenance"] = {}
    elif approval_failure == "unreadable":
        observations = []
    else:
        observations[0]["provenance"]["agent_sub"] = "other@ateles-swarm"
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)
    monkeypatch.setattr(
        apis,
        "read_authenticated_checkpoint_resolution",
        REAL_READ_AUTHENTICATED_RESOLUTION,
    )
    monkeypatch.setattr(
        gating_module,
        "_fetch_entity_observations",
        lambda entity_id: (
            records["_observations"][entity_id] + observations
            if entity_id == brief_id
            else records["_observations"].get(entity_id, [])
        ),
    )

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
    assert brief["resolved_dispatched"] is False
    assert brief["status"] == "approved_requires_fresh_approval"


@pytest.mark.asyncio
@pytest.mark.parametrize("resolver_failure", ["missing", "mismatched"])
async def test_unattributed_rejection_never_declines_task(
    resolver_failure, monkeypatch, release_store
):
    """The reject consumer is a task-decline sink and authenticates its caller."""
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief["status"] = "rejected"
    records[brief_id]["provenance"] = {"status": "obs-rejection"}
    observations = [
        {
            "id": "obs-rejection",
            "fields": {"status": "rejected"},
            "user_id": TEST_OWNER,
            "provenance": {
                "agent_sub": "ateles@ateles-swarm",
                "agent_thumbprint": TEST_RESOLVER_JKT,
                "attribution_tier": "software",
            },
        }
    ]
    if resolver_failure == "missing":
        records[brief_id]["provenance"] = {}
    else:
        observations[0]["provenance"]["agent_sub"] = "other@ateles-swarm"
    declines: list[str] = []

    monkeypatch.setattr(
        apis,
        "read_authenticated_checkpoint_resolution",
        REAL_READ_AUTHENTICATED_RESOLUTION,
    )
    monkeypatch.setattr(
        gating_module,
        "_fetch_entity_observations",
        lambda entity_id: (
            records["_observations"][entity_id] + observations
            if entity_id == brief_id
            else records["_observations"].get(entity_id, [])
        ),
    )
    monkeypatch.setattr(
        apis,
        "mark_task_declined",
        lambda entity_id, **kwargs: declines.append(entity_id) or True,
    )

    consumed = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert consumed is False
    assert declines == []
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"


@pytest.mark.asyncio
async def test_authenticated_rejection_declines_task(monkeypatch, release_store):
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief["status"] = "rejected"
    records[brief_id]["provenance"] = {"status": "obs-rejection"}
    observations = [
        {
            "id": "obs-rejection",
            "fields": {"status": "rejected"},
            "user_id": TEST_OWNER,
            "provenance": {
                "agent_sub": "ateles@ateles-swarm",
                "agent_thumbprint": TEST_RESOLVER_JKT,
                "attribution_tier": "software",
            },
        }
    ]

    monkeypatch.setattr(
        apis,
        "read_authenticated_checkpoint_resolution",
        REAL_READ_AUTHENTICATED_RESOLUTION,
    )
    monkeypatch.setattr(
        gating_module,
        "_fetch_entity_observations",
        lambda entity_id: (
            records["_observations"][entity_id] + observations
            if entity_id == brief_id
            else records["_observations"].get(entity_id, [])
        ),
    )

    def decline(entity_id, **kwargs):
        records[entity_id]["snapshot"]["status"] = "declined"
        return True

    monkeypatch.setattr(apis, "mark_task_declined", decline)

    consumed = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert consumed is True
    assert records[task_id]["snapshot"]["status"] == "declined"


@pytest.mark.asyncio
async def test_unloaded_current_policy_never_reaches_gate_override(
    monkeypatch, release_store
):
    """A fallback policy cannot authorize the take even after approval."""
    records, brief_id, task_id = release_store
    fallback = ExecutionPolicy(
        entity_id="default",
        low_blast_action_types=frozenset({"local_edit"}),
        high_blast_action_types=frozenset(),
        loaded=False,
    )
    _bind_v2_authorization(
        monkeypatch,
        records,
        brief_id,
        task_id,
        action_type="local_edit",
        policy=fallback,
    )
    brief = records[brief_id]["snapshot"]
    brief["status"] = "approved"
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
    assert brief["resolved_dispatched"] is False


def _authorization_digest(
    *,
    task_id: str,
    user_id: str,
    action_type: str,
    gate_action: str,
    blast_radius: str,
    policy_id: str,
) -> str:
    canonical = json.dumps(
        {
            "action_type": action_type,
            "blast_radius": blast_radius,
            "gate_action": gate_action,
            "policy_id": policy_id,
            "task_entity_id": task_id,
            "user_id": user_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _bind_v2_authorization(
    monkeypatch,
    records: dict,
    brief_id: str,
    task_id: str,
    *,
    action_type: str,
    policy: ExecutionPolicy,
    declared: bool = True,
) -> dict:
    """Model a creation-observation authority, frozen before later mutation."""
    task_record = records[task_id]
    if declared:
        task_record["snapshot"]["action_type"] = action_type
    decision = evaluate_gate(
        confidence=float(task_record["snapshot"].get("confidence", 0.5)),
        action_type=action_type,
        policy=policy,
    )
    encoded = build_checkpoint_authorization_envelope(
        task_record=task_record,
        policy=policy,
        decision=decision,
        action_type=action_type,
        user_id=TEST_OWNER,
        required_approver_jkt=TEST_RESOLVER_JKT,
    )
    authority = json.loads(encoded)
    brief = records[brief_id]["snapshot"]
    brief.update(
        {
            "body": encoded,
            "gate_action": decision.action.value,
            "blast_radius": decision.blast_radius.value,
            "policy_entity_id": policy.entity_id,
        }
    )
    monkeypatch.setattr(
        apis,
        "read_authenticated_checkpoint_authorization",
        lambda checkpoint_id, record: dict(authority),
    )
    monkeypatch.setattr(apis, "resolve_policy_for_agent", lambda skill: policy)
    return authority


@pytest.mark.asyncio
async def test_approve_releases_task_and_marks_brief_consumed(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    original_dispatch = apis.dispatch_task
    dispatches: list[dict] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append({"args": args, "kwargs": kwargs})
        await original_dispatch(*args, **kwargs)

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    result = await _resolve(brief_id, "approve")

    assert len(dispatches) == 1
    assert dispatches[0]["args"][:2] == (
        task_id,
        records[task_id]["snapshot"],
    )
    assert dispatches[0]["kwargs"]["trigger"] == "approved"
    assert dispatches[0]["kwargs"]["gate_override"] is True
    assert records[task_id]["snapshot"]["status"] == "routed"
    assert records[task_id]["snapshot"]["blocked_reason"] == ""
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is True
    assert "re-dispatched" in result["action_taken"]

    replay = await _resolve(brief_id, "approve")
    assert "not 'awaiting_operator'" in replay["error"]
    assert len(dispatches) == 1

    # The consumer's independent replay guard also remains binding.
    await apis.handle_checkpoint_brief(
        brief_id, records[brief_id]["snapshot"], _Notifier()
    )
    assert len(dispatches) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "neotoma_shape",
        "snapshot_only",
        "conflict",
        "cross_tenant",
        "missing",
        "malformed",
        "wrong_key",
        "wrong_body",
        "wrong_producer",
        "direct_neotoma_shape",
        "direct_snapshot_conflict",
        "direct_task_snapshot_conflict",
        "direct_noncanonical_owner",
    ],
)
async def test_authoritative_owner_signed_resolution_releases_exactly_once(
    monkeypatch, release_store, mode
):
    """Real authority/signature readers + consumer; hermetic persistence adapter.

    The adapter models Neotoma's immutable attributed observations, not a live
    transport or deployed Neotoma signature verifier. No production keys exist.
    """
    from test_server import _resolver_proof

    records, brief_id, task_id = release_store
    owner = (
        "tenant-a"
        if mode == "direct_noncanonical_owner"
        else "11111111-1111-4111-8111-111111111111"
    )
    headers, resolver_jkt = _resolver_proof(checkpoint_id=brief_id)
    producer_jkt = "P" * 43
    monkeypatch.setattr(gating_module, "CHECKPOINT_PRODUCER_JKT", producer_jkt)
    # Both task and checkpoint GET responses omit owner metadata; only the
    # server-owned observations supply it. Preserve explicit-conflict cases.
    records[task_id]["snapshot"].pop("user_id", None)
    if mode == "direct_task_snapshot_conflict":
        records[task_id]["snapshot"]["user_id"] = None
    records[brief_id]["snapshot"].pop("user_id", None)
    policy = ExecutionPolicy(
        entity_id="default",
        low_blast_action_types=frozenset({"local_edit"}),
        high_blast_action_types=frozenset(),
        loaded=True,
    )
    decision = evaluate_gate(confidence=0.3, action_type="local_edit", policy=policy)
    fields = records[brief_id]["snapshot"]
    fields["handler"] = "apis"
    fields["body"] = build_checkpoint_authorization_envelope(
        task_record=records[task_id],
        policy=policy,
        decision=decision,
        action_type="local_edit",
        user_id=owner,
        required_approver_jkt=resolver_jkt,
        producer_jkt=producer_jkt,
    )
    protected = (
        "body",
        "task_entity_id",
        "policy_entity_id",
        "blast_radius",
        "gate_action",
        "handler",
    )
    records[brief_id]["provenance"] = {field: "obs-create" for field in protected}
    observations = [
        {
            "id": "obs-create",
            "fields": dict(fields),
            "user_id": owner,
            "provenance": {
                "agent_sub": "apis@ateles-swarm",
                "agent_thumbprint": producer_jkt,
                "attribution_tier": "software",
            },
        }
    ]
    monkeypatch.setattr(
        gating_module,
        "_fetch_entity_observations",
        lambda entity_id: (
            observations if entity_id == brief_id else [{"user_id": owner}]
        ),
    )
    monkeypatch.setattr(
        gating_module,
        "read_authenticated_checkpoint_authorization",
        REAL_READ_AUTHORIZATION,
    )
    monkeypatch.setattr(
        apis, "read_authenticated_checkpoint_authorization", REAL_READ_AUTHORIZATION
    )
    monkeypatch.setattr(
        gating_module,
        "read_authenticated_checkpoint_resolution",
        REAL_READ_AUTHENTICATED_RESOLUTION,
    )
    monkeypatch.setattr(
        apis,
        "read_authenticated_checkpoint_resolution",
        REAL_READ_AUTHENTICATED_RESOLUTION,
    )
    monkeypatch.setattr(
        server, "_checkpoint_resolver_authority", REAL_RESOLVER_AUTHORITY
    )
    monkeypatch.setattr(
        server, "_authenticate_checkpoint_resolver", REAL_AUTHENTICATE_RESOLVER
    )
    monkeypatch.setattr(server, "_correct", REAL_CORRECT)
    monkeypatch.setattr(
        gating_module, "fetch_entity_user_id", REAL_FETCH_ENTITY_USER_ID
    )
    monkeypatch.setattr(
        apis, "fetch_entity_user_id", gating_module.fetch_entity_user_id
    )
    writes = []

    def persisted_correction(path, body, *, extra_headers, encoded_body):
        assert path == "/correct"
        assert encoded_body == server._canonical_body_bytes(body)
        claims = REAL_AUTHENTICATE_RESOLVER(
            extra_headers,
            body=encoded_body,
            required_principal_sub="ateles@ateles-swarm",
            required_principal_jkt=resolver_jkt,
        )
        assert claims is not None
        writes.append(body)
        fields["status"] = body["value"]
        records[brief_id]["provenance"]["status"] = "obs-resolution"
        observations.append(
            {
                "id": "obs-resolution",
                "fields": {"status": body["value"]},
                "user_id": owner,
                "provenance": {
                    "agent_sub": claims["sub"],
                    "agent_thumbprint": resolver_jkt,
                    "attribution_tier": "software",
                },
            }
        )
        return {"success": True}

    monkeypatch.setattr(server, "_post", persisted_correction)
    dispatches = []
    original_dispatch = apis.dispatch_task

    async def counted_dispatch(*args, **kwargs):
        dispatches.append(args)
        await original_dispatch(*args, **kwargs)

    monkeypatch.setattr(apis, "dispatch_task", counted_dispatch)
    if mode == "snapshot_only":
        observations[0].pop("user_id")
        fields["user_id"] = owner
    elif mode == "conflict":
        fields["user_id"] = None
    elif mode == "cross_tenant":
        observations[0]["user_id"] = "22222222-2222-4222-8222-222222222222"
    elif mode == "missing":
        observations[0].pop("user_id")
    elif mode == "malformed":
        observations[0]["user_id"] = " " + owner
    elif mode == "wrong_key":
        headers, _ = _resolver_proof(checkpoint_id=brief_id)
    elif mode == "wrong_body":
        headers, _ = _resolver_proof(checkpoint_id=brief_id, action="reject")
    elif mode == "wrong_producer":
        observations[0]["provenance"]["agent_thumbprint"] = "Q" * 43
    if mode.startswith("direct_"):
        fields["status"] = "approved"
        records[brief_id]["provenance"]["status"] = "obs-direct-resolution"
        observations.append(
            {
                "id": "obs-direct-resolution",
                "fields": {"status": "approved"},
                "user_id": owner,
                "provenance": {
                    "agent_sub": "ateles@ateles-swarm",
                    "agent_thumbprint": resolver_jkt,
                    "attribution_tier": "software",
                },
            }
        )
        if mode == "direct_snapshot_conflict":
            fields["user_id"] = None
        consumed = await apis.handle_checkpoint_brief(brief_id, fields, _Notifier())
        if mode == "direct_neotoma_shape":
            assert consumed is True
            assert len(dispatches) == 1
            assert records[task_id]["snapshot"]["status"] == "routed"
        else:
            assert consumed is False
            assert dispatches == []
            assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
            assert fields["resolved_dispatched"] is False
        return
    result = await _resolve(brief_id, "approve", headers)
    if mode != "neotoma_shape":
        assert "error" in result
        assert writes == dispatches == []
        assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
        assert fields["resolved_dispatched"] is False
        return
    assert "error" not in result
    assert result["action_taken"] == "approved — task re-dispatched"
    for record in (records[brief_id], records[task_id]):
        assert "user_id" not in record
        assert "user_id" not in record["snapshot"]
    assert len(writes) == len(dispatches) == 1
    assert records[task_id]["snapshot"]["status"] == "routed"
    assert fields["resolved_dispatched"] is True
    assert (
        REAL_READ_AUTHENTICATED_RESOLUTION(
            brief_id,
            records[brief_id],
            required_approver_sub="ateles@ateles-swarm",
            required_approver_jkt=resolver_jkt,
            expected_user_id=owner,
        )["observation_id"]
        == "obs-resolution"
    )
    assert "error" in await _resolve(brief_id, "approve", headers)
    await apis.handle_checkpoint_brief(brief_id, fields, _Notifier())
    assert len(writes) == len(dispatches) == 1


@pytest.mark.asyncio
async def test_stale_sse_snapshot_cannot_dispatch_after_inline_consumer(
    monkeypatch, release_store
):
    records, brief_id, _task_id = release_store
    stale_approved_snapshot = {
        **records[brief_id]["snapshot"],
        "status": "approved",
        "resolved_dispatched": False,
    }
    original_dispatch = apis.dispatch_task
    dispatches: list[str] = []

    async def spy_dispatch(entity_id, *args, **kwargs):
        dispatches.append(entity_id)
        await original_dispatch(entity_id, *args, **kwargs)

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    await _resolve(brief_id, "approve")
    await apis.handle_checkpoint_brief(brief_id, stale_approved_snapshot, _Notifier())

    assert len(dispatches) == 1


@pytest.mark.asyncio
async def test_failed_stamp_does_not_dispatch(monkeypatch, release_store):
    records, brief_id, task_id = release_store
    dispatches: list[tuple] = []
    notifier = _Notifier()

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)
    monkeypatch.setattr(
        apis, "stamp_checkpoint_dispatched", lambda checkpoint_id, *, handler, expected_version: False
    )
    monkeypatch.setattr(apis.Notifier, "from_neotoma", lambda: notifier)

    result = await _resolve(brief_id, "approve")

    assert dispatches == []
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is False
    assert "re-dispatched" not in result["action_taken"]
    assert not any("re-dispatch" in message for message in notifier.sent)


@pytest.mark.asyncio
async def test_two_consumers_reading_same_version_release_once(
    monkeypatch, release_store
):
    """Two consumers that read the same checkpoint version: one release only.

    Both reads return the pre-stamp record, and the stamp's idempotent path
    returns a non-null snapshot both times, so nothing but the version check
    tells the second consumer it lost. Before the version-checked stamp, both
    consumers stamped and both dispatched.
    """
    records, brief_id, _task_id = release_store
    records[brief_id]["snapshot"]["status"] = "approved"
    pre_stamp = json.loads(json.dumps(records[brief_id]))
    monkeypatch.setattr(apis, "fetch_checkpoint_record", lambda entity_id: pre_stamp)
    dispatches: list[str] = []

    async def spy_dispatch(entity_id, *args, **kwargs):
        dispatches.append(entity_id)

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    await apis.handle_checkpoint_brief(brief_id, pre_stamp["snapshot"], _Notifier())
    await apis.handle_checkpoint_brief(brief_id, pre_stamp["snapshot"], _Notifier())

    assert len(dispatches) == 1


@pytest.mark.asyncio
async def test_checkpoint_without_version_is_not_stamped_or_released(
    monkeypatch, release_store
):
    """No entity_version means no version-checked claim: hold, never release."""
    records, brief_id, _task_id = release_store
    records[brief_id]["snapshot"]["status"] = "approved"
    del records[brief_id]["entity_version"]
    stamps: list[str] = []
    dispatches: list[str] = []

    def spy_stamp(checkpoint_id, *, handler, expected_version=None):
        stamps.append(checkpoint_id)
        return True

    async def spy_dispatch(entity_id, *args, **kwargs):
        dispatches.append(entity_id)

    monkeypatch.setattr(apis, "stamp_checkpoint_dispatched", spy_stamp)
    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(
        brief_id, records[brief_id]["snapshot"], _Notifier()
    )

    assert released is False
    assert stamps == []
    assert dispatches == []


_CICADA_PR_HEADER = (
    "[cicada] pull_request_link: https://github.com/markmhendrickson/ateles/pull/999"
)


def _cicada_delivers_a_pr(monkeypatch, records):
    """Cicada's run now has to NAME its PR to reach DONE (ateles#1155).

    Returns the successful spawn result carrying the header, resolves the ref as
    real, and routes the artifact completion's result/status writes at the same
    in-memory task record the read-back reads.
    """
    from lib.daemon_runtime import task_lifecycle

    class _Success:
        ok = True
        error = None
        returncode = 0
        stdout = _CICADA_PR_HEADER + "\n"
        stderr = ""

    def post(url, headers=None, json=None, timeout=None):
        records[json["entity_id"]]["snapshot"][json["field"]] = json["value"]

        class _Ok:
            def raise_for_status(self):
                return None

        return _Ok()

    monkeypatch.setattr(apis, "resolve_artifact_ref", lambda *a, **k: True)
    monkeypatch.setattr(task_lifecycle, "NEOTOMA_BEARER_TOKEN", "test-token")
    monkeypatch.setattr(task_lifecycle.httpx, "post", post)
    return _Success


@pytest.mark.asyncio
async def test_resolve_acknowledges_before_slow_agent_completion(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    finish_spawn = asyncio.Event()
    spawn_started = asyncio.Event()
    monkeypatch.setattr(apis, "DRY_RUN", False)
    monkeypatch.setattr(apis, "RUN_CONVERSATIONS", False)
    monkeypatch.setattr(apis, "RUN_EMAIL", False)

    _Success = _cicada_delivers_a_pr(monkeypatch, records)

    async def slow_spawn(*args, **kwargs):
        spawn_started.set()
        await finish_spawn.wait()
        return _Success()

    monkeypatch.setattr(apis, "_spawn_harness_skill", slow_spawn)

    try:
        result = await asyncio.wait_for(_resolve(brief_id, "approve"), timeout=0.02)
        await asyncio.wait_for(spawn_started.wait(), timeout=0.02)
    finally:
        finish_spawn.set()

    assert result["action_taken"] == "approved — task re-dispatched"
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is True
    assert records[task_id]["snapshot"]["status"] == "executing"

    background = list(getattr(apis, "_background_dispatch_tasks", ()))
    if background:
        await asyncio.gather(*background)


@pytest.mark.asyncio
async def test_cancelled_mcp_waiter_does_not_cancel_release_consumer(
    monkeypatch, release_store
):
    _records, brief_id, _task_id = release_store
    consumer_started = asyncio.Event()
    let_consumer_finish = asyncio.Event()
    consumer_finished = asyncio.Event()
    consumer_cancelled = False

    async def cancellable_consumer(checkpoint_id, snapshot):
        nonlocal consumer_cancelled
        consumer_started.set()
        try:
            await let_consumer_finish.wait()
        except asyncio.CancelledError:
            consumer_cancelled = True
            raise
        consumer_finished.set()
        return True

    monkeypatch.setattr(server, "_consume_checkpoint_resolution", cancellable_consumer)

    waiter = asyncio.create_task(_resolve(brief_id, "approve"))
    await consumer_started.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    let_consumer_finish.set()
    await asyncio.wait_for(consumer_finished.wait(), timeout=0.02)
    assert consumer_cancelled is False


@pytest.mark.asyncio
async def test_unmaterialized_stamp_never_claims_release(monkeypatch, release_store):
    """A 2xx-like True without a read-back is not a replay claim."""
    records, brief_id, task_id = release_store
    monkeypatch.setattr(
        apis, "stamp_checkpoint_dispatched", lambda checkpoint_id, *, handler, expected_version: True
    )

    result = await _resolve(brief_id, "approve")

    assert records[task_id]["snapshot"]["status"] == "routed"
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is False
    assert "re-dispatched" not in result["action_taken"]


@pytest.mark.asyncio
async def test_fast_successful_run_is_confirmed_after_reaching_done(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    monkeypatch.setattr(apis, "DRY_RUN", False)
    monkeypatch.setattr(apis, "RUN_CONVERSATIONS", False)
    monkeypatch.setattr(apis, "RUN_EMAIL", False)

    _Success = _cicada_delivers_a_pr(monkeypatch, records)

    async def succeed(*args, **kwargs):
        return _Success()

    monkeypatch.setattr(apis, "_spawn_harness_skill", succeed)

    result = await _resolve(brief_id, "approve")

    assert records[task_id]["snapshot"]["status"] == "done"
    assert records[task_id]["snapshot"]["result"] == _CICADA_PR_HEADER
    assert records[task_id]["snapshot"]["blocked_reason"] == ""
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is True
    assert "re-dispatched" in result["action_taken"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_write", ["routed", "blocked_reason", "executing"])
async def test_release_does_not_spawn_until_lifecycle_writes_are_proven(
    failed_write, monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    task = records[task_id]["snapshot"]
    spawned: list[str] = []

    def selectively_write(task_entity_id, status, *, reason=None, **kwargs):
        value = status.value if hasattr(status, "value") else str(status)
        if failed_write == "routed" and value == "routed":
            return False
        if value == "routed":
            task["status"] = value
            if failed_write != "blocked_reason" and reason is not None:
                task["blocked_reason"] = reason
            return True
        if failed_write == "executing" and value == "executing":
            return False
        task["status"] = value
        if reason is not None:
            task["blocked_reason"] = reason
        return True

    class _Success:
        ok = True
        error = None
        returncode = 0

    async def capture_spawn(skill, entity_id, *args, **kwargs):
        spawned.append(entity_id)
        return _Success()

    monkeypatch.setattr(apis, "set_task_status", selectively_write)
    monkeypatch.setattr(apis, "DRY_RUN", False)
    monkeypatch.setattr(apis, "RUN_CONVERSATIONS", False)
    monkeypatch.setattr(apis, "RUN_EMAIL", False)
    monkeypatch.setattr(apis, "_spawn_harness_skill", capture_spawn)

    result = await _resolve(brief_id, "approve")

    assert spawned == []
    assert "re-dispatched" not in result["action_taken"]


@pytest.mark.asyncio
@pytest.mark.parametrize("gate_action", ["operator_only", "", "unrecognized"])
async def test_non_swarm_gate_actions_never_dispatch(
    gate_action, monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    records[brief_id]["snapshot"]["gate_action"] = gate_action
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    result = await _resolve(brief_id, "approve")

    assert result["new_status"] == "approved"
    assert dispatches == []
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is False
    assert "re-dispatched" not in result["action_taken"]


@pytest.mark.asyncio
async def test_operator_only_producer_shape_never_releases(monkeypatch, release_store):
    records, brief_id, task_id = release_store
    decision = evaluate_gate(
        confidence=1.0,
        action_type="operator_only",
        policy=ExecutionPolicy(entity_id="default", loaded=False),
    )
    brief = records[brief_id]["snapshot"]
    brief["gate_action"] = decision.action.value
    brief["blast_radius"] = decision.blast_radius.value
    brief["reason"] = decision.reason
    records[task_id]["snapshot"]["action_type"] = "operator_only"
    brief["status"] = "approved"
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert decision.action.value == "checkpoint_plan_approval"
    assert decision.blast_radius.value == "never"
    assert released is False
    assert dispatches == []
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is False
    assert records[brief_id]["snapshot"]["status"] == "approved_no_release"
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"


@pytest.mark.asyncio
async def test_unknown_current_classification_requires_fresh_policy_brief(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    policy = ExecutionPolicy(entity_id="default", loaded=False)
    task = records[task_id]["snapshot"]
    task["action_type"] = "future_external_action"
    decision = evaluate_gate(
        confidence=1.0,
        action_type=task["action_type"],
        policy=policy,
    )
    brief = records[brief_id]["snapshot"]
    brief.update(
        {
            "status": "approved",
            "gate_action": "checkpoint_plan_approval",
            "blast_radius": "low",
        }
    )
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert decision.blast_radius.value == "never"
    assert released is False
    assert dispatches == []
    assert brief["resolved_dispatched"] is False
    assert brief["status"] == "approved_requires_fresh_approval"


@pytest.mark.asyncio
async def test_failed_nonrelease_close_cannot_make_approval_reusable(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief.update(
        {
            "status": "approved",
            "gate_action": "operator_only",
            "resolved_dispatched": False,
        }
    )
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)
    monkeypatch.setattr(
        apis,
        "close_checkpoint_without_release",
        lambda *args, **kwargs: False,
    )

    first = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())
    brief.update(
        {
            "gate_action": "checkpoint_plan_approval",
            "blast_radius": "low",
        }
    )
    records[task_id]["snapshot"]["action_type"] = "local_edit"
    second = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert first is False
    assert second is False
    assert dispatches == []
    assert brief["resolved_dispatched"] is True


@pytest.mark.asyncio
async def test_failed_close_and_stamp_denial_survives_consumer_restart(
    monkeypatch, release_store, tmp_path
):
    """A failed Neotoma terminal write still cannot make approval reusable."""
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief.update(
        {
            "status": "approved",
            "gate_action": "operator_only",
            "resolved_dispatched": False,
        }
    )
    dispatches: list[tuple] = []
    stamp_attempts = 0

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    def fail_denial_stamp_then_allow_release(
        checkpoint_id, *, handler, expected_version
    ):
        nonlocal stamp_attempts
        stamp_attempts += 1
        if stamp_attempts == 1:
            return False
        brief["resolved_dispatched"] = True
        return True

    monkeypatch.setenv("APIS_CHECKPOINT_DENIAL_DIR", str(tmp_path / "denials"))
    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)
    monkeypatch.setattr(
        apis, "close_checkpoint_without_release", lambda *args, **kwargs: False
    )
    monkeypatch.setattr(
        apis, "stamp_checkpoint_dispatched", fail_denial_stamp_then_allow_release
    )

    first = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    # Model a different consumer process: module-local memory is absent, while
    # the host-persistent denial record remains.  Then mutate the old approval
    # into a superficially releasable shape.
    quarantine = getattr(apis, "_nonreleasable_checkpoint_quarantine", None)
    if quarantine is not None:
        quarantine.clear()
    brief.update(
        {
            "gate_action": "checkpoint_plan_approval",
            "blast_radius": "low",
        }
    )
    records[task_id]["snapshot"]["action_type"] = "local_edit"
    second = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert first is False
    assert second is False
    assert dispatches == []
    assert brief["resolved_dispatched"] is False
    assert stamp_attempts == 1


@pytest.mark.asyncio
async def test_current_high_requires_fresh_approval_instead_of_stale_low_authority(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief.update(
        {
            "status": "approved",
            "blast_radius": "low",
            "authorization_action_type": "local_edit",
            "authorization_context_version": 1,
            "policy_entity_id": "default",
            "authorization_context_digest": _authorization_digest(
                task_id=task_id,
                user_id=TEST_OWNER,
                action_type="local_edit",
                gate_action="checkpoint_plan_approval",
                blast_radius="low",
                policy_id="default",
            ),
        }
    )
    records[task_id]["snapshot"]["action_type"] = "payment"
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert brief["resolved_dispatched"] is False
    assert brief["status"] == "approved_requires_fresh_approval"


@pytest.mark.asyncio
async def test_bound_approval_rejects_same_action_task_payload_mutation(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    policy = ExecutionPolicy(
        entity_id="default",
        confidence_threshold=0.95,
        high_blast_action_types=frozenset({"open_or_merge_pr"}),
        low_blast_action_types=frozenset(),
        loaded=True,
    )
    _bind_v2_authorization(
        monkeypatch,
        records,
        brief_id,
        task_id,
        action_type="open_or_merge_pr",
        policy=policy,
    )
    brief["status"] = "approved"
    records[task_id]["snapshot"]["body"] = "Changed recipient and amount"
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert brief["status"] == "approved_requires_fresh_approval"


@pytest.mark.asyncio
async def test_bound_approval_rejects_same_policy_id_content_reclassification(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    original_policy = ExecutionPolicy(
        entity_id="default",
        confidence_threshold=1.0,
        high_blast_action_types=frozenset(),
        low_blast_action_types=frozenset({"local_edit"}),
        loaded=True,
    )
    _bind_v2_authorization(
        monkeypatch,
        records,
        brief_id,
        task_id,
        action_type="local_edit",
        policy=original_policy,
    )
    brief["status"] = "approved"
    changed_policy = ExecutionPolicy(
        entity_id="default",
        high_blast_action_types=frozenset({"local_edit"}),
        low_blast_action_types=frozenset(),
        loaded=True,
    )
    monkeypatch.setattr(apis, "resolve_policy_for_agent", lambda skill: changed_policy)
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert brief["status"] == "approved_requires_fresh_approval"


@pytest.mark.asyncio
async def test_recomputed_sibling_digest_cannot_rewrite_approved_authority(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    policy = ExecutionPolicy(
        entity_id="default",
        confidence_threshold=1.0,
        high_blast_action_types=frozenset({"payment"}),
        low_blast_action_types=frozenset({"local_edit"}),
        loaded=True,
    )
    _bind_v2_authorization(
        monkeypatch,
        records,
        brief_id,
        task_id,
        action_type="local_edit",
        policy=policy,
    )
    brief.update(
        {
            "status": "approved",
            "blast_radius": "high",
            "authorization_action_type": "payment",
            "authorization_context_version": 1,
            "authorization_context_digest": "attacker-recomputed",
        }
    )
    records[task_id]["snapshot"]["action_type"] = "payment"
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert brief["status"] == "approved_requires_fresh_approval"


@pytest.mark.asyncio
async def test_live_policy_custom_low_authorization_is_not_guessed_never(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    action_type = "tenant_bounded_local_transform"
    policy_id = "ent_custom_policy"
    brief = records[brief_id]["snapshot"]
    policy = ExecutionPolicy(
        entity_id=policy_id,
        confidence_threshold=1.0,
        low_blast_action_types=frozenset({action_type}),
        high_blast_action_types=frozenset(),
        loaded=True,
    )
    _bind_v2_authorization(
        monkeypatch,
        records,
        brief_id,
        task_id,
        action_type=action_type,
        policy=policy,
    )
    brief["status"] = "approved"
    original_dispatch = apis.dispatch_task
    dispatches: list[str] = []

    async def spy_dispatch(entity_id, *args, **kwargs):
        dispatches.append(entity_id)
        await original_dispatch(entity_id, *args, **kwargs)

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is True
    assert dispatches == [task_id]
    assert brief["resolved_dispatched"] is True
    assert brief["status"] == "approved"


@pytest.mark.asyncio
async def test_legacy_unknown_classification_requests_fresh_approval_non_destructively(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief.update({"status": "approved", "blast_radius": "low"})
    records[task_id]["snapshot"]["action_type"] = "tenant_bounded_local_transform"
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert brief["resolved_dispatched"] is False
    assert brief["status"] == "approved_requires_fresh_approval"


def test_replacement_checkpoint_uses_current_live_policy(monkeypatch):
    action_type = "tenant_bounded_local_transform"
    task = {
        "title": "Bounded transform",
        "assigned_to": "cicada",
        "action_type": action_type,
        "confidence": 0.99,
        "user_id": TEST_OWNER,
    }
    policy = ExecutionPolicy(
        entity_id="ent_current_policy",
        low_blast_action_types=frozenset({action_type}),
        high_blast_action_types=frozenset(),
        loaded=True,
    )
    writes: list[dict] = []
    notifier = _Notifier()
    task_record = {
        "entity_id": "ent_task",
        "entity_type": "task",
        "observation_count": 1,
        "last_observation_at": "2026-09-21T00:00:00Z",
        "snapshot": task,
    }

    monkeypatch.setattr(apis, "resolve_policy_for_agent", lambda skill: policy)
    monkeypatch.setattr(apis, "fetch_task_record", lambda task_id: task_record)
    monkeypatch.setattr(apis, "fetch_entity_user_id", lambda task_id: TEST_OWNER)
    monkeypatch.setattr(
        apis,
        "write_checkpoint_brief",
        lambda **kwargs: writes.append(kwargs) or "ent_fresh",
    )

    apis._file_fresh_checkpoint(
        prior_checkpoint_id="ent_old",
        task_id="ent_task",
        task_snapshot=task,
        notifier=notifier,
    )

    assert len(writes) == 1
    assert writes[0]["action_type"] == action_type
    assert writes[0]["decision"].blast_radius.value == "low"
    assert writes[0]["decision"].action.value == "checkpoint_plan_approval"
    assert writes[0]["decision"].policy_id == "ent_current_policy"
    assert writes[0]["idempotency_context"].startswith("fresh-")
    assert any("Fresh approval required" in message for message in notifier.sent)


def test_failed_replacement_write_leaves_old_approval_retriable_and_visible(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief["status"] = "approved"
    notifier = _Notifier()
    monkeypatch.setattr(apis, "_file_fresh_checkpoint", lambda **kwargs: None)

    apis._require_fresh_release_authority(
        brief_id,
        task_id=task_id,
        task_snapshot=records[task_id]["snapshot"],
        notifier=notifier,
        reason="task changed",
    )

    assert brief["status"] == "approved"
    assert any("retry" in message.lower() for message in notifier.sent)


def test_denial_marker_rejects_relative_state_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APIS_CHECKPOINT_DENIAL_DIR", "relative/denials")

    assert apis._persist_checkpoint_denial("ent_cp") is False


@pytest.mark.parametrize("entry_kind", ["directory", "symlink"])
def test_denial_marker_rejects_non_regular_existing_entry(
    entry_kind, monkeypatch, tmp_path
):
    root = tmp_path / "denials"
    monkeypatch.setenv("APIS_CHECKPOINT_DENIAL_DIR", str(root))
    marker = apis._checkpoint_denial_marker("ent_cp")
    marker.parent.mkdir(parents=True)
    if entry_kind == "directory":
        marker.mkdir()
    else:
        target = tmp_path / "target"
        target.write_text("denied\n")
        marker.symlink_to(target)

    assert apis._persist_checkpoint_denial("ent_cp") is False
    assert apis._checkpoint_denial_persisted("ent_cp") is False


def test_apis_denial_marker_matches_shared_store(monkeypatch, tmp_path):
    """The daemon and the resolver CLI share one marker rule; pin agreement."""
    import checkpoint_denial_store

    root = tmp_path / "denials"
    monkeypatch.setenv("APIS_CHECKPOINT_DENIAL_DIR", str(root))
    marker = apis._checkpoint_denial_marker("ent_cp")
    assert marker == checkpoint_denial_store.checkpoint_denial_marker("ent_cp")
    marker.parent.mkdir(parents=True)
    marker.write_text("denied\n")
    assert apis._checkpoint_denial_persisted("ent_cp") is True
    assert checkpoint_denial_store.checkpoint_denial_persisted("ent_cp") is True


@pytest.mark.parametrize(
    ("configured", "expected_reason"),
    [("", "is not configured"), ("relative/denials", "must be an absolute")],
)
def test_apis_denial_marker_logs_critical_when_unbound(
    configured, expected_reason, monkeypatch, caplog
):
    monkeypatch.setenv("APIS_CHECKPOINT_DENIAL_DIR", configured)
    with caplog.at_level("CRITICAL"):
        assert apis._checkpoint_denial_marker("ent_cp") is None
    assert any(
        record.levelname == "CRITICAL" and expected_reason in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_already_approved_unstamped_checkpoint_releases_task(
    monkeypatch, release_store
):
    """A v2-authorized approval may recover after its original consumer stopped."""
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief.update({"status": "approved", "resolved_dispatched": False})
    original_dispatch = apis.dispatch_task
    dispatches: list[str] = []

    async def spy_dispatch(entity_id, *args, **kwargs):
        dispatches.append(entity_id)
        await original_dispatch(entity_id, *args, **kwargs)

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is True
    assert dispatches == [task_id]
    assert brief["resolved_dispatched"] is True
    assert records[task_id]["snapshot"]["status"] == "routed"


@pytest.mark.asyncio
async def test_unsigned_generic_approved_checkpoint_never_dispatches(
    monkeypatch, release_store
):
    records, brief_id, _task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief.update({"status": "approved", "resolved_dispatched": False})
    brief.pop("body", None)
    monkeypatch.setattr(
        apis, "read_authenticated_checkpoint_authorization", lambda *args: None
    )
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert brief["resolved_dispatched"] is False
    assert brief["status"] == "approved_requires_fresh_approval"


@pytest.mark.asyncio
async def test_unsigned_legacy_approval_cannot_authorize_mutated_task_revision(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief.update({"status": "approved", "resolved_dispatched": False})
    brief.pop("body", None)
    records[task_id]["snapshot"]["body"] = "changed after operator approval"
    monkeypatch.setattr(
        apis, "read_authenticated_checkpoint_authorization", lambda *args: None
    )
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert brief["status"] == "approved_requires_fresh_approval"


def test_legacy_migration_creates_fresh_v2_approval_without_dispatch(
    monkeypatch, release_store
):
    records, brief_id, _task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief.update({"status": "approved", "resolved_dispatched": False})
    brief.pop("body", None)
    monkeypatch.setattr(
        apis, "read_authenticated_checkpoint_authorization", lambda *args: None
    )
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    replacement_id = apis.migrate_checkpoint_authority(brief_id, notifier=_Notifier())

    assert replacement_id == "ent_fresh_checkpoint"
    assert brief["status"] == "approved_requires_fresh_approval"
    assert brief["resolved_dispatched"] is False
    assert dispatches == []


def test_automatic_release_has_no_operator_specific_legacy_allowlist():
    assert not hasattr(apis, "_LEGACY_CHECKPOINT_RELEASES")


def test_runtime_configs_bind_absolute_persistent_denial_store():
    plist_path = _HERE / "com.ateles.apis.plist"
    plist = plistlib.loads(plist_path.read_bytes())
    assert plist["EnvironmentVariables"]["APIS_CHECKPOINT_DENIAL_DIR"] == (
        "/var/tmp/ateles/checkpoint-denials"
    )

    compose_path = (
        _HERE.parent.parent.parent / "deploy" / "cloud" / "docker-compose.yml"
    )
    compose = yaml.safe_load(compose_path.read_text())
    apis_service = compose["services"]["apis"]
    assert apis_service["environment"]["APIS_CHECKPOINT_DENIAL_DIR"] == (
        "/var/lib/ateles/checkpoint-denials"
    )
    assert (
        "apis-checkpoint-denials:/var/lib/ateles/checkpoint-denials"
        in apis_service["volumes"]
    )
    assert "apis-checkpoint-denials" in compose["volumes"]

    # One shared default, exported by the bootstrap both checkpoint-resolving
    # launchers source; the launched value itself is exercised end to end in
    # execution/mcp/ateles/test_resolve_checkpoint.py.
    mcp_dir = _HERE.parent.parent / "mcp" / "ateles"
    bootstrap = (mcp_dir / "ateles_mcp_bootstrap.sh").read_text()
    assert (
        'ATELES_DEFAULT_CHECKPOINT_DENIAL_DIR="/var/tmp/ateles/checkpoint-denials"'
        in bootstrap
    )
    assert "export APIS_CHECKPOINT_DENIAL_DIR" in bootstrap
    for launcher in (
        mcp_dir / "run_ateles_mcp.sh",
        _HERE.parent.parent / "scripts" / "resolve_checkpoint.sh",
    ):
        assert "ateles_export_checkpoint_denial_dir" in launcher.read_text()


def test_mcp_startup_proves_checkpoint_denial_store(monkeypatch, tmp_path):
    root = tmp_path / "mcp-checkpoint-denials"
    monkeypatch.setenv("APIS_CHECKPOINT_DENIAL_DIR", str(root))
    monkeypatch.setattr(
        server,
        "_load_apis_daemon",
        lambda: pytest.fail(
            "MCP startup imported the full Apis daemon dependency tree"
        ),
    )

    assert server._require_checkpoint_release_state() == root
    assert root.is_dir()


def test_denial_store_startup_fails_closed_when_unconfigured(monkeypatch):
    monkeypatch.delenv("APIS_CHECKPOINT_DENIAL_DIR", raising=False)

    with pytest.raises(RuntimeError, match="APIS_CHECKPOINT_DENIAL_DIR"):
        apis._require_checkpoint_denial_store()


@pytest.mark.asyncio
async def test_main_refuses_to_start_without_denial_store(monkeypatch):
    monkeypatch.delenv("APIS_CHECKPOINT_DENIAL_DIR", raising=False)
    monkeypatch.setattr(
        apis,
        "load_agent_definition_or_exit",
        lambda name: pytest.fail("startup advanced past denial-store validation"),
    )

    with pytest.raises(RuntimeError, match="APIS_CHECKPOINT_DENIAL_DIR"):
        await apis.main()


def test_denial_store_startup_proves_writable_directory(monkeypatch, tmp_path):
    root = tmp_path / "checkpoint-denials"
    monkeypatch.setenv("APIS_CHECKPOINT_DENIAL_DIR", str(root))

    assert apis._require_checkpoint_denial_store() == root
    assert root.is_dir()
    assert list(root.iterdir()) == []


@pytest.mark.parametrize("bad_kind", ["relative", "file", "symlink"])
def test_denial_store_startup_rejects_unusable_binding(bad_kind, monkeypatch, tmp_path):
    if bad_kind == "relative":
        configured = "relative/checkpoint-denials"
    elif bad_kind == "file":
        configured_path = tmp_path / "not-a-directory"
        configured_path.write_text("no\n")
        configured = str(configured_path)
    else:
        target = tmp_path / "target"
        target.mkdir()
        configured_path = tmp_path / "linked"
        configured_path.symlink_to(target, target_is_directory=True)
        configured = str(configured_path)
    monkeypatch.setenv("APIS_CHECKPOINT_DENIAL_DIR", configured)

    with pytest.raises(RuntimeError):
        apis._require_checkpoint_denial_store()


@pytest.mark.asyncio
@pytest.mark.parametrize("blast_radius", [None, "", "never", "critical"])
async def test_absent_never_or_unknown_blast_radius_never_releases(
    blast_radius, monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    if blast_radius is None:
        records[brief_id]["snapshot"].pop("blast_radius")
    else:
        records[brief_id]["snapshot"]["blast_radius"] = blast_radius
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    result = await _resolve(brief_id, "approve")

    assert dispatches == []
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is False
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
    assert "re-dispatched" not in result["action_taken"]


@pytest.mark.asyncio
async def test_cross_tenant_task_is_not_dispatched(monkeypatch, release_store):
    records, brief_id, task_id = release_store
    records["_observations"][task_id][0]["user_id"] = TEST_OTHER_OWNER
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    result = await _resolve(brief_id, "approve")

    assert dispatches == []
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is False
    assert "re-dispatched" not in result["action_taken"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("brief_user_id", "task_user_id", "should_dispatch"),
    [
        (None, None, False),
        (None, TEST_OWNER, False),
        (TEST_OWNER, None, False),
        (TEST_OWNER, TEST_OTHER_OWNER, False),
        (TEST_OWNER, TEST_OWNER, True),
    ],
)
async def test_release_requires_matching_present_tenant_provenance(
    brief_user_id,
    task_user_id,
    should_dispatch,
    monkeypatch,
    release_store,
):
    records, brief_id, task_id = release_store
    brief = records["_observations"][brief_id][0]
    task = records["_observations"][task_id][0]
    if brief_user_id is None:
        brief.pop("user_id")
    else:
        brief["user_id"] = brief_user_id
    if task_user_id is None:
        task.pop("user_id")
    else:
        task["user_id"] = task_user_id
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    await _resolve(brief_id, "approve")

    assert bool(dispatches) is should_dispatch
    if not should_dispatch:
        assert records[brief_id]["snapshot"]["resolved_dispatched"] is False
        assert records[task_id]["snapshot"]["status"] == "awaiting_approval"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("brief_owner", "should_dispatch"),
    [
        ("absent", False),
        ("", False),
        (None, False),
        (TEST_OTHER_OWNER, False),
        (TEST_OWNER, True),
    ],
)
async def test_direct_consumer_delivery_requires_matching_owner(
    brief_owner, should_dispatch, monkeypatch, release_store
):
    """An approved brief delivered straight to the consumer (SSE, no MCP
    resolve) must still bind to the brief's ownership, not bypass it."""
    records, brief_id, task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief["status"] = "approved"
    creation = records["_observations"][brief_id][0]
    if brief_owner == "absent":
        creation.pop("user_id")
    else:
        creation["user_id"] = brief_owner
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    await apis.handle_checkpoint_brief(brief_id, dict(brief), _Notifier())

    assert bool(dispatches) is should_dispatch
    if not should_dispatch:
        assert records[brief_id]["snapshot"]["resolved_dispatched"] is False
        assert records[task_id]["snapshot"]["status"] == "awaiting_approval"


@pytest.mark.asyncio
async def test_non_releasable_approval_cannot_be_reclassified_and_replayed(
    monkeypatch, release_store
):
    records, brief_id, _task_id = release_store
    brief = records[brief_id]["snapshot"]
    brief.update(
        {
            "status": "approved",
            "gate_action": "operator_only",
            "resolved_dispatched": False,
        }
    )
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    first = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())
    brief["gate_action"] = "checkpoint_plan_approval"
    second = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert first is False
    assert second is False
    assert dispatches == []
    assert brief["resolved_dispatched"] is False
    assert brief["status"] == "approved_no_release"


@pytest.mark.asyncio
async def test_missing_task_does_not_claim_release(monkeypatch, release_store):
    records, brief_id, task_id = release_store
    del records[task_id]
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    result = await _resolve(brief_id, "approve")

    assert dispatches == []
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is False
    assert "re-dispatched" not in result["action_taken"]


@pytest.mark.asyncio
async def test_task_without_route_keeps_existing_hold_without_reporting_release(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    task = records[task_id]["snapshot"]
    task.update(
        {
            "title": "Unclassified work",
            "body": "No domain signal is present.",
            "assigned_to": "",
            "tags": [],
        }
    )
    policy = ExecutionPolicy(
        entity_id="default",
        low_blast_action_types=frozenset({"local_edit"}),
        high_blast_action_types=frozenset(),
        loaded=True,
    )
    _bind_v2_authorization(
        monkeypatch,
        records,
        brief_id,
        task_id,
        action_type="local_edit",
        policy=policy,
    )
    monkeypatch.setattr(
        apis._activity,
        "started",
        lambda message: pytest.fail(
            "unroutable task must not start a dispatch activity"
        ),
    )

    result = await _resolve(brief_id, "approve")

    # This task was already held before approval. The no-owner block is only
    # for a newly filed task, so the hold and its reason are left as they are.
    assert records[task_id]["snapshot"]["status"] == "awaiting_approval"
    assert records[task_id]["snapshot"]["blocked_reason"] == "waiting for operator approval"
    assert records[brief_id]["snapshot"]["resolved_dispatched"] is True
    assert "re-dispatched" not in result["action_taken"]


@pytest.mark.asyncio
async def test_non_checkpoint_entity_fails_closed(monkeypatch, release_store):
    records, brief_id, _task_id = release_store
    records[brief_id]["entity_type"] = "task"

    result = await _resolve(brief_id, "approve")

    assert "not a checkpoint_brief" in result["error"]


@pytest.mark.asyncio
async def test_reject_still_declines_without_dispatch(monkeypatch, release_store):
    records, brief_id, task_id = release_store
    dispatches: list[tuple] = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)

    result = await _resolve(brief_id, "reject")

    assert result["new_status"] == "rejected"
    assert records[task_id]["snapshot"]["status"] == "declined"
    assert dispatches == []


@pytest.mark.asyncio
async def test_release_rechecks_inferred_action_under_changed_effective_policy(
    monkeypatch, release_store
):
    # Same task text and policy identity, but the effective action sets changed
    # since approval. Recompute inference under the new policy, then require
    # fresh authority before any dispatch can reach the spawn sink.
    records, brief_id, task_id = release_store
    task = records[task_id]["snapshot"]
    task.update(assigned_to="fringilla", title="Open a PR for the change")
    task.pop("action_type")
    original = gating_module._parse_policy("default", {
        "confidence_threshold": 1.0,
        "low_blast_action_types": ["compute_only_analysis", "open_or_merge_pr"],
        "high_blast_action_types": ["payment"],
    })
    assert apis._resolve_gate_action_type("fringilla", task, original).value == "compute_only_analysis"
    _bind_v2_authorization(
        monkeypatch, records, brief_id, task_id,
        action_type="compute_only_analysis", policy=original, declared=False,
    )
    current = gating_module._parse_policy("default", {
        "confidence_threshold": 1.0,
        "low_blast_action_types": ["compute_only_analysis"],
        "high_blast_action_types": ["open_or_merge_pr"],
    })
    monkeypatch.setattr(apis, "resolve_policy_for_agent", lambda skill: current)
    resolved = []
    real_resolve = apis._resolve_gate_action_type

    def observe(skill, snapshot, policy):
        result = real_resolve(skill, snapshot, policy)
        resolved.append((result.value, result.source, policy.blast_radius_for(result.value).value))
        return result

    monkeypatch.setattr(apis, "_resolve_gate_action_type", observe)
    dispatches = []

    async def spy_dispatch(*args, **kwargs):
        dispatches.append((args, kwargs))

    monkeypatch.setattr(apis, "dispatch_task", spy_dispatch)
    brief = records[brief_id]["snapshot"]
    brief["status"] = "approved"
    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())
    assert released is False
    assert dispatches == []
    assert resolved == [("open_or_merge_pr", "content", "high")]
    assert brief["resolved_dispatched"] is False
    assert brief["status"] == "approved_requires_fresh_approval"


# ── Unscored high-blast task: hold and release must judge the same confidence ──
#
# A task nobody scored is held on the mechanical estimate (`_resolve_confidence`).
# The release of the approved checkpoint used to re-judge it on the raw field,
# which reads 0.0 for an unscored task, so the recomputed decision was "propose
# alternatives" against an approval granted for "plan approval" and the approval
# was thrown away for a fresh one, every time.


def _unscored_high_blast_policy() -> ExecutionPolicy:
    # Threshold below the mechanical estimate (0.76 for this task), so the hold
    # is a plain plan-approval checkpoint rather than one with alternatives.
    return ExecutionPolicy(
        entity_id="default",
        confidence_threshold=0.7,
        high_blast_action_types=frozenset({"open_or_merge_pr"}),
        low_blast_action_types=frozenset(),
        loaded=True,
    )


def _hold_unscored_high_blast(
    monkeypatch, records, brief_id, task_id, *, bind_confidence=True
):
    """File the approval the way dispatch_task holds an unscored high-blast task."""
    policy = _unscored_high_blast_policy()
    task = records[task_id]["snapshot"]
    task.pop("confidence", None)
    task.pop("confidence_score", None)
    task["action_type"] = "open_or_merge_pr"
    confidence, unscored = apis._resolve_confidence(
        task, has_owner=True, action_type_recognized=True
    )
    assert unscored is True
    hold = evaluate_gate(
        confidence=confidence,
        action_type="open_or_merge_pr",
        policy=policy,
        confidence_unscored=True,
    )
    assert hold.action.value == "checkpoint_plan_approval"
    encoded = build_checkpoint_authorization_envelope(
        task_record=records[task_id],
        policy=policy,
        decision=hold,
        action_type="open_or_merge_pr",
        user_id=TEST_OWNER,
        required_approver_jkt=TEST_RESOLVER_JKT,
    )
    authority = json.loads(encoded)
    if not bind_confidence:
        # An approval filed before the hold bound its confidence.
        authority.pop("confidence", None)
        authority.pop("confidence_unscored", None)
    brief = records[brief_id]["snapshot"]
    brief.update(
        {
            "status": "approved",
            "body": encoded,
            "gate_action": hold.action.value,
            "blast_radius": hold.blast_radius.value,
            "policy_entity_id": policy.entity_id,
        }
    )
    monkeypatch.setattr(
        apis,
        "read_authenticated_checkpoint_authorization",
        lambda checkpoint_id, record: dict(authority),
    )
    monkeypatch.setattr(apis, "resolve_policy_for_agent", lambda skill: policy)
    return policy, authority


def _spy_dispatch(monkeypatch) -> list:
    """Record dispatches and run the real one (it proves the lifecycle writes)."""
    dispatches: list[tuple] = []
    original = apis.dispatch_task

    async def spy(*args, **kwargs):
        dispatches.append((args, kwargs))
        await original(*args, **kwargs)

    monkeypatch.setattr(apis, "dispatch_task", spy)
    return dispatches


@pytest.mark.asyncio
@pytest.mark.parametrize("bind_confidence", [True, False])
async def test_approved_unscored_high_blast_task_is_released(
    monkeypatch, release_store, bind_confidence
):
    records, brief_id, task_id = release_store
    _hold_unscored_high_blast(
        monkeypatch, records, brief_id, task_id, bind_confidence=bind_confidence
    )
    brief = records[brief_id]["snapshot"]
    dispatches = _spy_dispatch(monkeypatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is True
    assert len(dispatches) == 1
    assert brief["status"] != "approved_requires_fresh_approval"


@pytest.mark.asyncio
@pytest.mark.parametrize("bind_confidence", [True, False])
async def test_unscored_high_blast_task_changed_after_approval_needs_fresh_approval(
    monkeypatch, release_store, bind_confidence
):
    records, brief_id, task_id = release_store
    _hold_unscored_high_blast(
        monkeypatch, records, brief_id, task_id, bind_confidence=bind_confidence
    )
    brief = records[brief_id]["snapshot"]
    records[task_id]["snapshot"]["body"] = "Changed recipient and amount"
    dispatches = _spy_dispatch(monkeypatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert brief["status"] == "approved_requires_fresh_approval"


@pytest.mark.asyncio
async def test_explicitly_scored_high_blast_task_still_releases_on_its_own_score(
    monkeypatch, release_store
):
    records, brief_id, task_id = release_store
    policy = _unscored_high_blast_policy()
    records[task_id]["snapshot"]["confidence"] = 0.9
    _bind_v2_authorization(
        monkeypatch,
        records,
        brief_id,
        task_id,
        action_type="open_or_merge_pr",
        policy=policy,
    )
    brief = records[brief_id]["snapshot"]
    brief["status"] = "approved"
    assert brief["gate_action"] == "checkpoint_plan_approval"
    dispatches = _spy_dispatch(monkeypatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is True
    assert len(dispatches) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("bound_unscored_estimate", [False, True])
async def test_confidence_lowered_after_approval_regates_even_if_revision_unchanged(
    monkeypatch, release_store, bound_unscored_estimate
):
    """The confidence axis alone must refuse, so the task revision check is held
    constant here; a bound estimate must never shield an explicit lower score."""
    records, brief_id, task_id = release_store
    policy = _unscored_high_blast_policy()
    if bound_unscored_estimate:
        _hold_unscored_high_blast(monkeypatch, records, brief_id, task_id)
    else:
        records[task_id]["snapshot"]["confidence"] = 0.9
        _bind_v2_authorization(
            monkeypatch,
            records,
            brief_id,
            task_id,
            action_type="open_or_merge_pr",
            policy=policy,
        )
        records[brief_id]["snapshot"]["status"] = "approved"
    brief = records[brief_id]["snapshot"]
    held_authority = apis.read_authenticated_checkpoint_authorization(
        brief_id, records[brief_id]
    )
    # Lowered below the threshold after approval; the revision check is held
    # constant so only the confidence axis can notice.
    records[task_id]["snapshot"]["confidence"] = 0.2
    monkeypatch.setattr(apis, "entity_record_digest", lambda record: "constant")
    monkeypatch.setattr(
        apis,
        "read_authenticated_checkpoint_authorization",
        lambda checkpoint_id, record: {**held_authority, "task_revision": "constant"},
    )
    dispatches = _spy_dispatch(monkeypatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert brief["status"] == "approved_requires_fresh_approval"


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatcher", ["apis", " APIS ", "Apis@ateles-swarm"])
async def test_approved_hold_on_a_task_assigned_to_the_dispatcher_releases(
    monkeypatch, release_store, dispatcher
):
    """`dispatch_task` routes it by its tags and holds it as that agent's work.

    The release re-check read the dispatcher's name as the skill, found no such
    agent's prior, and so saw a different action type from the one the hold bound:
    an approved task could never release, and came back as a fresh checkpoint.
    """
    records, brief_id, task_id = release_store
    task = records[task_id]["snapshot"]
    task.pop("action_type", None)
    task.update({"assigned_to": dispatcher, "tags": ["engineering"]})
    policy = ExecutionPolicy(
        entity_id="default",
        confidence_threshold=0.2,
        high_blast_action_types=frozenset({"open_or_merge_pr"}),
        low_blast_action_types=frozenset({"local_edit"}),
        loaded=True,
    )
    assert apis._task_gate_context(task)[1] == "open_or_merge_pr"
    _bind_v2_authorization(
        monkeypatch,
        records,
        brief_id,
        task_id,
        action_type="open_or_merge_pr",
        policy=policy,
        declared=False,
    )
    brief = records[brief_id]["snapshot"]
    brief["status"] = "approved"
    dispatches = _spy_dispatch(monkeypatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is True
    assert len(dispatches) == 1


def _words_only_payment_task(records, task_id, **over):
    """A task routed to the payment agent by its words alone, as dispatch does."""
    task = records[task_id]["snapshot"]
    for field in ("action_type", "assigned_to", "tags"):
        task.pop(field, None)
    task.update(
        {"title": "Pay the rent invoice", "body": "wire the payment", **over}
    )
    return task


def _per_skill_policies(monkeypatch, **strict_over):
    """A strict policy for the payment agent, as live, and another for the rest."""
    strict = ExecutionPolicy(
        **{
            "entity_id": "ent_strict_policy",
            "confidence_threshold": 0.2,
            "high_blast_action_types": frozenset({"payment"}),
            "low_blast_action_types": frozenset({"local_edit"}),
            "loaded": True,
            **strict_over,
        }
    )
    general = ExecutionPolicy(
        entity_id="default",
        confidence_threshold=0.2,
        high_blast_action_types=frozenset({"payment", "send_external_comms"}),
        low_blast_action_types=frozenset({"local_edit"}),
        loaded=True,
    )
    monkeypatch.setattr(
        apis,
        "resolve_policy_for_agent",
        lambda skill: strict if skill == "monedula" else general,
    )
    return strict, general


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "over",
    [{}, {"tags": ["bookkeeping"]}, {"assigned_to": "apis"}],
    ids=["no_tags", "unmapped_tags", "assigned_to_the_dispatcher"],
)
async def test_approved_hold_on_a_task_routed_by_its_words_releases(
    monkeypatch, release_store, over
):
    """It releases on the approval signed under the agent's own policy.

    `dispatch_task` held it under the payment agent's policy and action. The
    re-check read stored tags alone, so it saw no skill and the general policy,
    refused, and asked again under the general policy.
    """
    records, brief_id, task_id = release_store
    _words_only_payment_task(records, task_id, **over)
    strict, _general = _per_skill_policies(monkeypatch)
    _bind_v2_authorization(
        monkeypatch,
        records,
        brief_id,
        task_id,
        action_type="payment",
        policy=strict,
        declared=False,
    )
    _per_skill_policies(monkeypatch)
    brief = records[brief_id]["snapshot"]
    brief["status"] = "approved"
    dispatches = _spy_dispatch(monkeypatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is True
    assert len(dispatches) == 1
    assert brief["status"] != "approved_requires_fresh_approval"


@pytest.mark.asyncio
async def test_approval_signed_under_another_policy_does_not_release_a_word_routed_task(
    monkeypatch, release_store
):
    """The agent that would run the task decides which policy binds the release.

    The envelope reads as a replacement checkpoint filed before this change did:
    the task and its action as they are, under the general policy.
    """
    records, brief_id, task_id = release_store
    _words_only_payment_task(records, task_id)
    _strict, general = _per_skill_policies(monkeypatch)
    _bind_v2_authorization(
        monkeypatch,
        records,
        brief_id,
        task_id,
        action_type="payment",
        policy=general,
        declared=False,
    )
    _per_skill_policies(monkeypatch)
    brief = records[brief_id]["snapshot"]
    brief["status"] = "approved"
    dispatches = _spy_dispatch(monkeypatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is False
    assert dispatches == []
    assert brief["status"] == "approved_requires_fresh_approval"


def test_replacement_checkpoint_for_a_word_routed_task_binds_the_agents_policy(
    monkeypatch,
):
    strict, _general = _per_skill_policies(monkeypatch)
    task = {"title": "Pay the rent invoice", "body": "wire the payment"}

    skill, action_type, policy, _decision = apis._task_gate_context(task)

    assert (skill, action_type, policy) == ("monedula", "payment", strict)


def test_a_word_routed_task_is_judged_by_what_the_agents_policy_reserves(monkeypatch):
    # The agent's policy classifies nothing here, so approving could never
    # release it; the general policy would have called it an ordinary hold.
    _per_skill_policies(
        monkeypatch,
        high_blast_action_types=frozenset(),
        low_blast_action_types=frozenset({"local_edit"}),
    )
    task = {"title": "Pay the rent invoice", "body": "wire the payment"}

    assert apis._approval_cannot_release(task) == "unclassified"


def test_replacement_checkpoint_for_unscored_task_carries_the_hold_estimate(
    monkeypatch,
):
    policy = _unscored_high_blast_policy()
    monkeypatch.setattr(apis, "resolve_policy_for_agent", lambda skill: policy)
    task = {
        "assigned_to": "cicada",
        "title": "Implement the bounded change",
        "body": "Engineering work in the dispatcher.",
        "action_type": "open_or_merge_pr",
    }

    _skill, _action, _policy, decision = apis._task_gate_context(task)

    assert decision.confidence == pytest.approx(0.76)
    assert decision.confidence_unscored is True
    assert decision.action.value == "checkpoint_plan_approval"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bind_confidence, expect_release", [(True, True), (False, False)]
)
async def test_producer_scored_hold_releases_only_when_its_score_was_bound(
    monkeypatch, release_store, bind_confidence, expect_release
):
    """A producer score is not on the task, so the mechanical estimate (0.76)
    would read below this policy's 0.8 bar.  The hold that used the producer's
    0.9 releases when it bound that score, and fails closed when it did not."""
    records, brief_id, task_id = release_store
    policy = ExecutionPolicy(
        entity_id="default",
        confidence_threshold=0.8,
        high_blast_action_types=frozenset({"open_or_merge_pr"}),
        low_blast_action_types=frozenset(),
        loaded=True,
    )
    task = records[task_id]["snapshot"]
    task.pop("confidence", None)
    task["action_type"] = "open_or_merge_pr"
    hold = evaluate_gate(
        confidence=0.9,
        action_type="open_or_merge_pr",
        policy=policy,
        confidence_unscored=True,
    )
    assert hold.action.value == "checkpoint_plan_approval"
    encoded = build_checkpoint_authorization_envelope(
        task_record=records[task_id],
        policy=policy,
        decision=hold,
        action_type="open_or_merge_pr",
        user_id=TEST_OWNER,
        required_approver_jkt=TEST_RESOLVER_JKT,
    )
    authority = json.loads(encoded)
    if not bind_confidence:
        authority.pop("confidence", None)
        authority.pop("confidence_unscored", None)
    brief = records[brief_id]["snapshot"]
    brief.update(
        {
            "status": "approved",
            "body": encoded,
            "gate_action": hold.action.value,
            "blast_radius": hold.blast_radius.value,
            "policy_entity_id": policy.entity_id,
        }
    )
    monkeypatch.setattr(
        apis,
        "read_authenticated_checkpoint_authorization",
        lambda checkpoint_id, record: dict(authority),
    )
    monkeypatch.setattr(apis, "resolve_policy_for_agent", lambda skill: policy)
    dispatches = _spy_dispatch(monkeypatch)

    released = await apis.handle_checkpoint_brief(brief_id, brief, _Notifier())

    assert released is expect_release
    assert (len(dispatches) == 1) is expect_release
    if not expect_release:
        assert brief["status"] == "approved_requires_fresh_approval"


@pytest.mark.parametrize(
    "authority, expected",
    [
        ({"confidence": 0.76, "confidence_unscored": True}, 0.76),
        ({"confidence": 0.76}, None),
        ({"confidence": 0.76, "confidence_unscored": False}, None),
        ({"confidence": True, "confidence_unscored": True}, None),
        ({"confidence": "0.9", "confidence_unscored": True}, None),
        ({"confidence": 1.5, "confidence_unscored": True}, None),
        ({"confidence": float("nan"), "confidence_unscored": True}, None),
        (None, None),
    ],
)
def test_bound_hold_confidence_accepts_only_a_well_formed_unscored_estimate(
    authority, expected
):
    assert apis._bound_hold_confidence(authority) == expected


def _idempotent_set_status(records, writes):
    """A ``set_task_status`` fake with Neotoma's idempotency-key semantics.

    The real write keys on handler, task, status and ``key_suffix``; a second
    write under a key Neotoma has already seen is replayed, reports success and
    changes nothing. ``writes`` records only the writes that took effect.
    """
    seen: set[tuple] = set()

    def set_status(task_entity_id, status, *, handler=None, reason=None,
                   key_suffix="", **kwargs):
        value = status.value if hasattr(status, "value") else str(status)
        key = (handler, task_entity_id, value, key_suffix)
        if key in seen:
            return True
        seen.add(key)
        writes.append((value, key_suffix))
        records[task_entity_id]["snapshot"]["status"] = value
        if reason is not None:
            records[task_entity_id]["snapshot"]["blocked_reason"] = reason
        return True

    return set_status


@pytest.mark.asyncio
async def test_second_release_through_a_new_checkpoint_reenters_routed(
    monkeypatch, release_store
):
    """Released, failed before launch, re-held, released again: it must route.

    Red before the fix: both releases keyed the routed write on
    ``trigger="approved"`` alone, so the second release replayed the first
    one's key, the task stayed held, and the read-back refused to spawn.
    """
    records, brief_id, task_id = release_store
    task = records[task_id]["snapshot"]
    writes: list[tuple] = []
    monkeypatch.setattr(
        apis, "set_task_status", _idempotent_set_status(records, writes)
    )

    first = await _resolve(brief_id, "approve")
    assert "re-dispatched" in first["action_taken"]
    assert task["status"] == "routed"

    # The launch fails (e.g. no runner capacity); the watchdog retries it and
    # the gate holds it again at a NEW checkpoint.
    task["status"] = "failed"
    task["status"] = "awaiting_approval"
    task["blocked_reason"] = "waiting for operator approval"
    second_id = "ent_cp2"
    records[second_id] = json.loads(json.dumps(records[brief_id]))
    records[second_id]["entity_id"] = second_id
    records[second_id]["entity_version"] = "v1"
    records[second_id]["snapshot"].update(
        {"status": "awaiting_operator", "resolved_dispatched": False}
    )
    records["_observations"][second_id] = [
        {"id": "obs-brief2-create", "user_id": TEST_OWNER}
    ]

    def read_second_approval(checkpoint_id, record, **kwargs):
        assert checkpoint_id == second_id
        return {"principal_sub": "ateles@ateles-swarm", "observation_id": "obs-2"}

    monkeypatch.setattr(
        gating_module, "read_authenticated_checkpoint_resolution",
        read_second_approval,
    )
    monkeypatch.setattr(
        apis, "read_authenticated_checkpoint_resolution", read_second_approval,
        raising=False,
    )

    second = await _resolve(second_id, "approve")

    assert "re-dispatched" in second["action_taken"]
    assert task["status"] == "routed"
    assert task["blocked_reason"] == ""
    routed = [suffix for value, suffix in writes if value == "routed"]
    assert len(routed) == 2 and routed[0] != routed[1]
    assert brief_id in routed[0] and second_id in routed[1]


@pytest.mark.asyncio
async def test_replay_of_one_checkpoint_release_writes_routed_once(
    monkeypatch, release_store
):
    """Re-delivering the SAME checkpoint's release stays idempotent."""
    records, brief_id, task_id = release_store
    writes: list[tuple] = []
    monkeypatch.setattr(
        apis, "set_task_status", _idempotent_set_status(records, writes)
    )
    dispatches: list = []
    original_dispatch = apis.dispatch_task

    async def spy(*args, **kwargs):
        dispatches.append(kwargs)
        return await original_dispatch(*args, **kwargs)

    monkeypatch.setattr(apis, "dispatch_task", spy)

    result = await _resolve(brief_id, "approve")
    assert "re-dispatched" in result["action_taken"]
    released = records[task_id]["snapshot"]

    # A replayed delivery of the same checkpoint: the consumer's stamp refuses
    # to dispatch again ...
    await apis.handle_checkpoint_brief(
        brief_id, records[brief_id]["snapshot"], _Notifier()
    )
    assert len(dispatches) == 1

    # ... and even a duplicate dispatch for the same checkpoint replays the
    # same idempotency key rather than writing a second routed transition.
    await original_dispatch(
        task_id, dict(released), trigger="approved", notifier=_Notifier(),
        gate_override=True, release_key=brief_id,
    )
    assert [w for w in writes if w[0] == "routed"] == [
        ("routed", f"approved-{brief_id}")
    ]


# ── Original authenticated effect scope (restrictive envelope extension) ──────
#
# These tests drive the REAL sinks (status transitions, fallback stamp, host
# denial marker, replacement filing) against a stateful stand-in for Neotoma's
# HTTP surface, so they assert what actually changed rather than which helper
# was called.  Only the checkpoint store call is replaced, by a stand-in that
# persists a fresh ordinary checkpoint into the same store.

PRODUCER_JKT = "P" * 43
EXTENSION = {"effect_scope": "review_request_only"}


class _FakeNeotoma:
    """Entities, observations and corrections behind gating's httpx calls."""

    def __init__(self):
        self.entities: dict[str, dict] = {}
        self.observations: dict[str, list[dict]] = {}
        self.corrections: list[dict] = []
        self.fail_fields: set[str] = set()
        self.stored: list[str] = []

    def _response(self, method, url, payload, status=200):
        import httpx

        return httpx.Response(
            status, json=payload, request=httpx.Request(method, url)
        )

    def get(self, url, headers=None, params=None, timeout=None):
        path = url.split("/entities/", 1)[1]
        if path.endswith("/observations"):
            entity_id = path[: -len("/observations")]
            rows = self.observations.get(entity_id, [])
            limit, offset = params["limit"], params["offset"]
            return self._response(
                "GET",
                url,
                {
                    "observations": rows[offset : offset + limit],
                    "total": len(rows),
                    "limit": limit,
                    "offset": offset,
                },
            )
        record = self.entities.get(path)
        if record is None:
            return self._response("GET", url, {"error": "missing"}, status=404)
        return self._response("GET", url, record)

    def post(self, url, headers=None, json=None, content=None, timeout=None):
        body = json
        field = body["field"]
        if field in self.fail_fields:
            return self._response("POST", url, {"error": "down"}, status=500)
        record = self.entities[body["entity_id"]]
        record["snapshot"][field] = body["value"]
        self.corrections.append({"entity_id": body["entity_id"], "field": field})
        return self._response("POST", url, {"snapshot": dict(record["snapshot"])})

    def status(self, entity_id):
        return self.entities[entity_id]["snapshot"].get("status")


@pytest.fixture
def neotoma(monkeypatch, tmp_path):
    fake = _FakeNeotoma()
    monkeypatch.setattr(gating_module, "NEOTOMA_BEARER_TOKEN", "synthetic-token")
    monkeypatch.setattr(gating_module, "NEOTOMA_BASE_URL", "https://neotoma.test")
    monkeypatch.setattr(gating_module, "CHECKPOINT_PRODUCER_JKT", PRODUCER_JKT)
    monkeypatch.setattr(gating_module.httpx, "get", fake.get)
    monkeypatch.setattr(gating_module.httpx, "post", fake.post)
    monkeypatch.setenv("APIS_CHECKPOINT_DENIAL_DIR", str(tmp_path / "denials"))
    policy = ExecutionPolicy(
        entity_id="default",
        low_blast_action_types=frozenset({"local_edit"}),
        high_blast_action_types=frozenset(),
        loaded=True,
    )
    monkeypatch.setattr(apis, "resolve_policy_for_agent", lambda skill: policy)

    async def no_dispatch(*args, **kwargs):
        pytest.fail("a held or denied checkpoint must never dispatch work")

    monkeypatch.setattr(apis, "dispatch_task", no_dispatch)

    def write_brief(**kwargs):
        fake.stored.append(kwargs["task_entity_id"])
        new_id = f"ent_replacement_{len(fake.stored)}"
        _add_checkpoint(fake, new_id, kwargs["task_entity_id"], policy, status="awaiting_operator")
        return new_id

    monkeypatch.setattr(apis, "write_checkpoint_brief", write_brief)
    fake.policy = policy
    fake.write_brief = write_brief
    _add_task(fake, "ent_task_1")
    return fake


def _add_task(fake, task_id, **over):
    fake.entities[task_id] = {
        "entity_id": task_id,
        "entity_type": "task",
        "observation_count": 1,
        "last_observation_at": "2026-09-21T00:00:00Z",
        "snapshot": {
            "status": "awaiting_approval",
            "assigned_to": "cicada",
            "title": "Implement the bounded change",
            "body": "Engineering work.",
            "action_type": "local_edit",
            "confidence": 0.3,
            **over,
        },
    }
    fake.observations[task_id] = [{"id": f"obs-{task_id}", "user_id": TEST_OWNER}]


def _add_checkpoint(
    fake,
    checkpoint_id,
    task_id,
    policy,
    *,
    status="approved",
    extension=None,
    authenticated=True,
    legacy=False,
):
    """A checkpoint whose creation observation carries (or lacks) an envelope."""
    task = fake.entities[task_id]
    decision = evaluate_gate(confidence=0.3, action_type="local_edit", policy=policy)
    snapshot = {
        "status": status,
        "resolved_dispatched": False,
        "task_entity_id": task_id,
        "policy_entity_id": policy.entity_id,
        "gate_action": decision.action.value,
        "blast_radius": decision.blast_radius.value,
        "handler": "apis",
        "title": "Approve",
    }
    record = {
        "entity_id": checkpoint_id,
        "entity_type": CHECKPOINT_TYPE,
        "observation_count": 1,
        "last_observation_at": "2026-09-21T00:00:00Z",
        "entity_version": "v1",
        "snapshot": snapshot,
    }
    rows = [{"id": "obs-create", "user_id": TEST_OWNER}]
    if not legacy:
        payload = json.loads(
            build_checkpoint_authorization_envelope(
                task_record=task,
                policy=policy,
                decision=decision,
                action_type="local_edit",
                user_id=TEST_OWNER,
                required_approver_jkt=TEST_RESOLVER_JKT,
                producer_jkt=PRODUCER_JKT,
            )
        )
        payload.update(extension or {})
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        snapshot["body"] = encoded
        record["provenance"] = {
            f: "obs-create"
            for f in (
                "body",
                "task_entity_id",
                "policy_entity_id",
                "blast_radius",
                "gate_action",
                "handler",
            )
        }
        rows[0].update(
            {
                "fields": {"body": encoded},
                "provenance": {
                    "agent_sub": "apis@ateles-swarm",
                    "agent_thumbprint": (
                        PRODUCER_JKT if authenticated else "Q" * 43
                    ),
                    "attribution_tier": "software",
                },
            }
        )
    fake.entities[checkpoint_id] = record
    fake.observations[checkpoint_id] = rows
    return record


def _assert_untouched(fake, checkpoint_id, status, tmp_path):
    assert fake.status(checkpoint_id) == status
    assert fake.entities[checkpoint_id]["snapshot"]["resolved_dispatched"] is False
    assert fake.corrections == [], "a held checkpoint must take no consuming write"
    assert fake.stored == [], "a held checkpoint must file no replacement"
    assert not (tmp_path / "denials").exists() or not list(
        (tmp_path / "denials").iterdir()
    ), "a held checkpoint must leave no host denial marker"


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["task_kind_operator_only", "task_changed"])
async def test_restricted_scope_survives_current_task_drift(
    neotoma, tmp_path, drift
):
    _add_checkpoint(
        neotoma, "ent_cp", "ent_task_1", neotoma.policy, extension=EXTENSION
    )
    if drift == "task_kind_operator_only":
        neotoma.entities["ent_task_1"]["snapshot"]["action_type"] = "operator_only"
    else:
        neotoma.entities["ent_task_1"]["snapshot"]["body"] = "edited after approval"

    snapshot = neotoma.entities["ent_cp"]["snapshot"]
    consumed = await apis.handle_checkpoint_brief("ent_cp", snapshot, _Notifier())

    assert consumed is False
    _assert_untouched(neotoma, "ent_cp", "approved", tmp_path)


@pytest.mark.asyncio
async def test_restricted_scope_survives_invalid_rejection(neotoma, tmp_path):
    _add_checkpoint(
        neotoma,
        "ent_cp",
        "ent_task_1",
        neotoma.policy,
        status="rejected",
        extension=EXTENSION,
    )
    snapshot = neotoma.entities["ent_cp"]["snapshot"]

    consumed = await apis.handle_checkpoint_brief("ent_cp", snapshot, _Notifier())

    assert consumed is False
    _assert_untouched(neotoma, "ent_cp", "rejected", tmp_path)
    assert neotoma.entities["ent_task_1"]["snapshot"]["status"] == "awaiting_approval"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value", [("gate_action", "bogus"), ("blast_radius", "never")]
)
async def test_restricted_scope_survives_unknown_gate_or_blast(
    neotoma, tmp_path, field, value
):
    _add_checkpoint(
        neotoma, "ent_cp", "ent_task_1", neotoma.policy, extension=EXTENSION
    )
    neotoma.entities["ent_cp"]["snapshot"][field] = value
    snapshot = neotoma.entities["ent_cp"]["snapshot"]

    consumed = await apis.handle_checkpoint_brief("ent_cp", snapshot, _Notifier())

    assert consumed is False
    _assert_untouched(neotoma, "ent_cp", "approved", tmp_path)


@pytest.mark.asyncio
async def test_unauthenticated_extension_claim_is_held_not_ordinary(
    neotoma, tmp_path
):
    """An envelope that claims a restriction but fails authentication is unknown."""
    _add_checkpoint(
        neotoma,
        "ent_cp",
        "ent_task_1",
        neotoma.policy,
        extension=EXTENSION,
        authenticated=False,
    )
    neotoma.entities["ent_cp"]["snapshot"]["gate_action"] = "bogus"
    snapshot = neotoma.entities["ent_cp"]["snapshot"]

    consumed = await apis.handle_checkpoint_brief("ent_cp", snapshot, _Notifier())

    assert consumed is False
    _assert_untouched(neotoma, "ent_cp", "approved", tmp_path)


def test_restricted_scope_survives_notifier_failure_and_omitted_context(
    neotoma, tmp_path
):
    _add_checkpoint(
        neotoma, "ent_cp", "ent_task_1", neotoma.policy, extension=EXTENSION
    )

    class _BrokenNotifier:
        def send(self, *args, **kwargs):
            raise RuntimeError("no transport")

    # Called without the caller context handle_checkpoint_brief would carry
    # (no authorization, no snapshot): the sink qualifies the scope itself.
    assert (
        apis._require_fresh_release_authority(
            "ent_cp",
            task_id="ent_task_1",
            task_snapshot={},
            notifier=_BrokenNotifier(),
            reason="task changed",
        )
        is None
    )
    apis._deny_checkpoint_release("ent_cp", reason="anything")
    assert apis._persist_checkpoint_denial("ent_cp") is False
    for sink in (
        gating_module.close_checkpoint_without_release,
        gating_module.require_fresh_checkpoint_approval,
        gating_module.supersede_checkpoint,
    ):
        assert sink("ent_cp", handler="apis", reason="x") is False
    assert apis.migrate_checkpoint_authority("ent_cp", notifier=_Notifier()) is None
    _assert_untouched(neotoma, "ent_cp", "approved", tmp_path)


def test_unreadable_checkpoint_scope_takes_no_consuming_write(neotoma, tmp_path):
    # No such checkpoint: the scope cannot be qualified.
    apis._deny_checkpoint_release("ent_missing", reason="x")
    assert apis._persist_checkpoint_denial("ent_missing") is False
    assert neotoma.corrections == []
    assert not (tmp_path / "denials").exists()


@pytest.mark.asyncio
async def test_ordinary_replacement_readback_and_retirement_still_happen(
    neotoma, tmp_path
):
    _add_checkpoint(neotoma, "ent_cp", "ent_task_1", neotoma.policy)
    neotoma.entities["ent_task_1"]["snapshot"]["body"] = "edited after approval"
    snapshot = neotoma.entities["ent_cp"]["snapshot"]
    notifier = _Notifier()

    released = await apis.handle_checkpoint_brief("ent_cp", snapshot, notifier)

    assert released is False
    assert neotoma.stored == ["ent_task_1"]
    replacement = neotoma.entities["ent_replacement_1"]["snapshot"]
    assert replacement["status"] == "awaiting_operator"
    assert neotoma.status("ent_cp") == "approved_requires_fresh_approval"
    assert any("Fresh approval required" in m for m in notifier.sent)


def test_failed_replacement_leaves_ordinary_approval_retriable(
    neotoma, monkeypatch, tmp_path
):
    _add_checkpoint(neotoma, "ent_cp", "ent_task_1", neotoma.policy)
    monkeypatch.setattr(apis, "write_checkpoint_brief", lambda **kw: None)
    notifier = _Notifier()

    result = apis._require_fresh_release_authority(
        "ent_cp",
        task_id="ent_task_1",
        task_snapshot=neotoma.entities["ent_task_1"]["snapshot"],
        notifier=notifier,
        reason="task changed",
    )

    assert result is None
    assert neotoma.status("ent_cp") == "approved"
    assert neotoma.corrections == []
    assert any("retry" in m.lower() for m in notifier.sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("tags", ["not json", "7", '{"x": 1}', 7, True, ["a", 1]])
async def test_held_task_with_unreadable_tags_cannot_resolve_gate_skill(
    neotoma, tags,
):
    _add_checkpoint(neotoma, "ent_cp", "ent_task_1", neotoma.policy)
    neotoma.entities["ent_task_1"]["snapshot"]["tags"] = tags
    notifier = _Notifier()

    released = await apis.handle_checkpoint_brief(
        "ent_cp", neotoma.entities["ent_cp"]["snapshot"], notifier,
    )

    assert released is False
    assert neotoma.corrections == [] and neotoma.stored == []
    assert neotoma.status("ent_cp") == "approved"
    assert len(notifier.sent) == 1 and "ownership unknown" in notifier.sent[0]


@pytest.mark.parametrize("tag_fields", [{}, {"tags": None}, {"tags": ""},
                                       {"tags": []}, {"tags": '["a"]'}])
def test_held_task_with_readable_tags_keeps_assigned_skill(tag_fields):
    task = {"assigned_to": "cicada", "title": "Neutral task", **tag_fields}
    assert apis._gate_skill(task) == "cicada"


def test_same_id_replacement_is_not_retired(neotoma, monkeypatch):
    _add_checkpoint(neotoma, "ent_cp", "ent_task_1", neotoma.policy)
    monkeypatch.setattr(apis, "write_checkpoint_brief", lambda **kw: "ent_cp")

    result = apis._require_fresh_release_authority(
        "ent_cp",
        task_id="ent_task_1",
        task_snapshot=neotoma.entities["ent_task_1"]["snapshot"],
        notifier=_Notifier(),
        reason="x",
    )

    assert result is None
    assert neotoma.status("ent_cp") == "approved"
    assert neotoma.corrections == []


@pytest.mark.asyncio
async def test_ordinary_unauthenticated_rejection_still_closes(neotoma):
    _add_checkpoint(
        neotoma, "ent_cp", "ent_task_1", neotoma.policy, status="rejected"
    )
    snapshot = neotoma.entities["ent_cp"]["snapshot"]

    consumed = await apis.handle_checkpoint_brief("ent_cp", snapshot, _Notifier())

    assert consumed is False  # no authenticated resolver: nothing is declined
    assert neotoma.status("ent_cp") == "approved_no_release"
    assert neotoma.entities["ent_task_1"]["snapshot"]["status"] == "awaiting_approval"


def test_ordinary_forced_fallback_stamps_then_writes_host_marker(
    neotoma, tmp_path
):
    _add_checkpoint(neotoma, "ent_cp", "ent_task_1", neotoma.policy)
    neotoma.fail_fields = {"status"}  # the purpose-built close cannot land

    apis._deny_checkpoint_release("ent_cp", reason="x")

    assert neotoma.entities["ent_cp"]["snapshot"]["resolved_dispatched"] is True
    assert neotoma.status("ent_cp") == "approved"

    _add_checkpoint(neotoma, "ent_cp2", "ent_task_1", neotoma.policy)
    neotoma.fail_fields = {"status", "resolved_dispatched"}  # both writes fail

    apis._deny_checkpoint_release("ent_cp2", reason="x")

    assert apis._checkpoint_denial_persisted("ent_cp2") is True
    assert list((tmp_path / "denials").iterdir())


def test_supported_legacy_migration_still_replaces_and_retires(neotoma):
    _add_checkpoint(neotoma, "ent_legacy", "ent_task_1", neotoma.policy, legacy=True)

    replacement = apis.migrate_checkpoint_authority(
        "ent_legacy", notifier=_Notifier()
    )

    assert replacement == "ent_replacement_1"
    assert neotoma.status("ent_legacy") == "approved_requires_fresh_approval"
    assert neotoma.entities[replacement]["snapshot"]["status"] == "awaiting_operator"
    assert neotoma.entities["ent_legacy"]["snapshot"]["resolved_dispatched"] is False


# ── A later edit of a protected field cannot downgrade a restricted scope ────

def _edit_field(fake, checkpoint_id, field, value):
    """A later observation sets ``field``: provenance moves, creation stays."""
    record = fake.entities[checkpoint_id]
    obs_id = f"obs-edit-{field}-{len(fake.observations[checkpoint_id])}"
    fake.observations[checkpoint_id].append(
        {"id": obs_id, "user_id": TEST_OWNER, "fields": {field: value}}
    )
    record["provenance"][field] = obs_id
    if value is None:
        record["snapshot"].pop(field, None)
    else:
        record["snapshot"][field] = value


def _stripped_body(fake, checkpoint_id):
    payload = json.loads(fake.entities[checkpoint_id]["snapshot"]["body"])
    for key in EXTENSION:
        payload.pop(key)
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


_EDITS = [
    "ordinary_fields_json",
    "plain_text",
    "invalid_json",
    "removed",
    "handler",
    "blast_radius",
    "gate_action",
]


def _downgrade(fake, checkpoint_id, edit):
    if edit == "ordinary_fields_json":
        _edit_field(fake, checkpoint_id, "body", _stripped_body(fake, checkpoint_id))
    elif edit == "plain_text":
        _edit_field(fake, checkpoint_id, "body", "reviewed, nothing special")
    elif edit == "invalid_json":
        _edit_field(fake, checkpoint_id, "body", '{"version": 2, ')
    elif edit == "removed":
        _edit_field(fake, checkpoint_id, "body", None)
    else:
        original = fake.entities[checkpoint_id]["snapshot"][edit]
        _edit_field(fake, checkpoint_id, edit, str(original))


@pytest.fixture
def downgraded(neotoma, monkeypatch):
    def build(edit, status="approved"):
        _add_checkpoint(
            neotoma,
            "ent_cp",
            "ent_task_1",
            neotoma.policy,
            status=status,
            extension=EXTENSION,
        )
        _downgrade(neotoma, "ent_cp", edit)
        return neotoma

    return build


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", _EDITS)
@pytest.mark.parametrize("status", ["approved", "rejected"])
async def test_edited_restricted_checkpoint_is_not_consumed_by_the_consumer(
    downgraded, tmp_path, edit, status
):
    fake = downgraded(edit, status=status)
    snapshot = fake.entities["ent_cp"]["snapshot"]

    consumed = await apis.handle_checkpoint_brief("ent_cp", snapshot, _Notifier())

    assert consumed is False
    _assert_untouched(fake, "ent_cp", status, tmp_path)


@pytest.mark.parametrize("edit", _EDITS)
def test_edited_restricted_checkpoint_is_not_migrated(downgraded, tmp_path, edit):
    fake = downgraded(edit)

    assert apis.migrate_checkpoint_authority("ent_cp", notifier=_Notifier()) is None
    _assert_untouched(fake, "ent_cp", "approved", tmp_path)


@pytest.mark.parametrize("edit", _EDITS)
def test_edited_restricted_checkpoint_is_not_replaced_or_retired_by_reissue(
    downgraded, monkeypatch, tmp_path, edit
):
    fake = downgraded(edit, status="awaiting_operator")
    fake.entities["ent_task_1"]["snapshot"]["status"] = "awaiting_approval"
    monkeypatch.setattr(
        apis, "checkpoints_for_task", lambda task_id, strict=False: [fake.entities["ent_cp"]]
    )

    result = apis.reissue_held_task_checkpoint("ent_task_1", apply=True)

    assert result.outcome == "failed"
    _assert_untouched(fake, "ent_cp", "awaiting_operator", tmp_path)


@pytest.mark.parametrize("edit", _EDITS)
def test_edited_restricted_checkpoint_takes_no_effect_from_any_sink(
    downgraded, tmp_path, edit
):
    fake = downgraded(edit)

    assert (
        apis._require_fresh_release_authority(
            "ent_cp",
            task_id="ent_task_1",
            task_snapshot=fake.entities["ent_task_1"]["snapshot"],
            notifier=_Notifier(),
            reason="x",
        )
        is None
    )
    apis._deny_checkpoint_release("ent_cp", reason="x")
    assert apis._persist_checkpoint_denial("ent_cp") is False
    for sink in (
        gating_module.close_checkpoint_without_release,
        gating_module.require_fresh_checkpoint_approval,
        gating_module.supersede_checkpoint,
    ):
        assert sink("ent_cp", handler="apis", reason="x") is False
    _assert_untouched(fake, "ent_cp", "approved", tmp_path)


def test_unreadable_observation_history_is_unknown_not_legacy(
    neotoma, monkeypatch, tmp_path
):
    _add_checkpoint(neotoma, "ent_cp", "ent_task_1", neotoma.policy, legacy=True)
    monkeypatch.setattr(apis, "fetch_entity_observations_strict", lambda cid: None)

    apis._deny_checkpoint_release("ent_cp", reason="x")

    _assert_untouched(neotoma, "ent_cp", "approved", tmp_path)


def test_envelope_field_set_covers_everything_the_builder_emits():
    task = {"entity_id": "ent_t", "snapshot": {"status": "x"}}
    policy = ExecutionPolicy(entity_id="p", loaded=True)
    for unscored in (False, True):
        decision = evaluate_gate(confidence=0.3, action_type="local_edit", policy=policy)
        if unscored:
            import dataclasses

            decision = dataclasses.replace(decision, confidence_unscored=True)
        payload = json.loads(
            build_checkpoint_authorization_envelope(
                task_record=task,
                policy=policy,
                decision=decision,
                action_type="local_edit",
                user_id=TEST_OWNER,
                required_approver_jkt=TEST_RESOLVER_JKT,
            )
        )
        assert set(payload) <= gating_module.CHECKPOINT_ORDINARY_ENVELOPE_FIELDS


# -- A held checkpoint says so: one notice, a plain cause, a next step ---------


CP_ID = "ent_cccccccccccccccccccccccc"
TASK_ID = "ent_dddddddddddddddddddddddd"


class _RecordingNotifier:
    def __init__(self):
        self.sent: list[tuple[str, object]] = []
        self._told: set[str] = set()

    def send(self, message, priority=None, handler=None, **kwargs):
        # Honors the notifier's dedupe_key contract; the real journal-backed
        # behavior is exercised against the real Notifier (_JournalNotifier).
        key = kwargs.get("dedupe_key")
        if key is not None:
            if key in self._told:
                return False
            self._told.add(key)
        self.sent.append((message, priority))
        return True


class _JournalNotifier:
    """The REAL notifier (its own journal-backed dedupe), transport stubbed."""

    def __init__(self, tmp_path):
        from lib.notify import Notifier

        self.sent: list[tuple[str, object]] = []
        self._n = Notifier(rubric={"silence_start": "", "silence_end": "",
                                   "timezone": "Europe/Madrid"})
        self._n._digest_path = tmp_path / "digest.json"
        self._n._dedupe_path = tmp_path / "dedupe.json"  # the shared store
        self._n._apprise = object()
        self._n._email_primary = False
        self._n._deliver = lambda m, force=False, email_eligible=True: (
            self.sent.append((m, apis.Priority.WARN)),
            True,
        )[1]

    def send(self, *args, **kwargs):
        return self._n.send(*args, **kwargs)


def _only_notice(notifier):
    assert len(notifier.sent) == 1, notifier.sent
    return notifier.sent[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["approved", "rejected"])
async def test_restricted_decision_notifies_once_with_cause_and_next_step(
    neotoma, tmp_path, status
):
    _add_task(neotoma, TASK_ID)
    _add_checkpoint(
        neotoma,
        CP_ID,
        TASK_ID,
        neotoma.policy,
        status=status,
        extension=EXTENSION,
    )
    notifier = _JournalNotifier(tmp_path)
    snapshot = neotoma.entities[CP_ID]["snapshot"]

    for _ in range(3):  # a poll loop re-delivers the same decision
        assert await apis.handle_checkpoint_brief(CP_ID, snapshot, notifier) is False

    message, priority = _only_notice(notifier)
    assert priority == apis.Priority.WARN
    assert CP_ID in message and TASK_ID in message
    assert f"{status} decision was NOT applied" in message
    assert "authenticated_extension" in message
    assert "review path that issued it" in message
    _assert_untouched(neotoma, CP_ID, status, tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["plain_text", "removed", "handler"])
async def test_unknown_decision_notifies_with_its_own_cause(
    downgraded, tmp_path, edit
):
    fake = downgraded(edit)
    notifier = _RecordingNotifier()

    await apis.handle_checkpoint_brief(
        "ent_cp", fake.entities["ent_cp"]["snapshot"], notifier
    )

    message, _ = _only_notice(notifier)
    assert "extension_in_history_envelope_changed" in message
    assert "an earlier version of it carried a restriction" in message
    assert "re-read or re-file" in message and "swarm operator" in message
    _assert_untouched(fake, "ent_cp", "approved", tmp_path)


@pytest.mark.asyncio
async def test_unreadable_history_notice_names_the_unreadable_history(
    neotoma, monkeypatch
):
    _add_checkpoint(neotoma, "ent_cp", "ent_task_1", neotoma.policy, legacy=True)
    monkeypatch.setattr(apis, "fetch_entity_observations_strict", lambda cid: None)
    notifier = _RecordingNotifier()

    await apis.handle_checkpoint_brief(
        "ent_cp", neotoma.entities["ent_cp"]["snapshot"], notifier
    )

    message, _ = _only_notice(notifier)
    assert "history_unreadable" in message
    assert "change history could not be read" in message


@pytest.mark.parametrize("sink", ["deny", "fresh", "migrate"])
def test_every_sink_sends_exactly_one_deduplicated_notice(neotoma, tmp_path, sink):
    _add_task(neotoma, TASK_ID)
    _add_checkpoint(
        neotoma, CP_ID, TASK_ID, neotoma.policy, extension=EXTENSION
    )
    notifier = _RecordingNotifier()
    for _ in range(2):
        if sink == "deny":
            apis._deny_checkpoint_release(
                CP_ID, reason="x", notifier=notifier, task_id=TASK_ID
            )
        elif sink == "fresh":
            apis._require_fresh_release_authority(
                CP_ID,
                task_id=TASK_ID,
                task_snapshot={},
                notifier=notifier,
                reason="x",
            )
        else:
            apis.migrate_checkpoint_authority(CP_ID, notifier=notifier)
    message, priority = _only_notice(notifier)
    assert priority == apis.Priority.WARN
    assert CP_ID in message and TASK_ID in message
    assert "authenticated_extension" in message
    _assert_untouched(neotoma, CP_ID, "approved", tmp_path)


def test_a_failed_notice_never_widens_a_held_checkpoint(neotoma, tmp_path):
    _add_checkpoint(
        neotoma, "ent_cp", "ent_task_1", neotoma.policy, extension=EXTENSION
    )

    class _Broken:
        def send(self, *args, **kwargs):
            raise RuntimeError("no transport")

    assert (
        apis._require_fresh_release_authority(
            "ent_cp",
            task_id="ent_task_1",
            task_snapshot={},
            notifier=_Broken(),
            reason="x",
        )
        is None
    )
    apis._deny_checkpoint_release("ent_cp", reason="x", notifier=_Broken())
    _assert_untouched(neotoma, "ent_cp", "approved", tmp_path)


@pytest.mark.asyncio
async def test_ordinary_checkpoint_sends_no_held_notice(neotoma):
    _add_checkpoint(neotoma, "ent_cp", "ent_task_1", neotoma.policy, status="rejected")
    notifier = _RecordingNotifier()

    await apis.handle_checkpoint_brief(
        "ent_cp", neotoma.entities["ent_cp"]["snapshot"], notifier
    )

    assert not any("is held" in message for message, _ in notifier.sent)


@pytest.mark.asyncio
async def test_untrusted_snapshot_text_never_reaches_the_notice_or_the_log(
    neotoma, caplog, tmp_path
):
    hostile = (
        "ent_task_1\nCRITICAL forged log line http://evil.example/steal "
        + "free text " * 200
    )
    _add_checkpoint(
        neotoma, CP_ID, "ent_task_1", neotoma.policy, extension=EXTENSION
    )
    neotoma.entities[CP_ID]["snapshot"]["task_entity_id"] = hostile
    notifier = _RecordingNotifier()
    caplog.set_level("WARNING")

    consumed = await apis.handle_checkpoint_brief(
        CP_ID, neotoma.entities[CP_ID]["snapshot"], notifier
    )
    apis.migrate_checkpoint_authority(CP_ID, notifier=notifier)

    assert consumed is False
    message, _ = _only_notice(notifier)
    assert f"Checkpoint {CP_ID} (task unknown) is held" in message
    leaked = ("forged", "evil.example", "free text", "\n", "ent_task_1")
    for text in [message] + [r.getMessage() for r in caplog.records]:
        assert not any(token in text for token in leaked), text
    assert any("task unknown" in message for message, _ in notifier.sent)
    _assert_untouched(neotoma, CP_ID, "approved", tmp_path)


def test_a_malformed_checkpoint_id_is_never_echoed(neotoma, caplog):
    notifier = _RecordingNotifier()
    caplog.set_level("WARNING")

    apis._notify_held_checkpoint(
        notifier,
        "ent_x\nforged http://evil.example",
        task_id=None,
        scope="restricted",
        reason="authenticated_extension",
        effect="test",
    )

    message, _ = _only_notice(notifier)
    assert message.startswith("Checkpoint unknown (task unknown)")
    assert "evil" not in message
    assert not any("evil" in r.getMessage() for r in caplog.records)


def _notify(notifier, raw_id):
    apis._notify_held_checkpoint(
        notifier,
        raw_id,
        task_id=None,
        scope="restricted",
        reason="authenticated_extension",
        effect="test",
    )


def test_two_malformed_ids_each_get_their_own_notice(tmp_path):
    notifier = _JournalNotifier(tmp_path)

    _notify(notifier, "bad id one")
    _notify(notifier, "bad\nid two")
    _notify(notifier, "bad id one")  # a repeat of the first stays suppressed

    assert len(notifier.sent) == 2
    assert all("Checkpoint unknown" in m for m, _ in notifier.sent)


def test_a_restart_does_not_rewarn_a_held_checkpoint(tmp_path):
    first = _JournalNotifier(tmp_path)
    _notify(first, "ent_cp")
    assert len(first.sent) == 1

    restarted = _JournalNotifier(tmp_path)  # fresh process state, same journal
    _notify(restarted, "ent_cp")
    assert restarted.sent == []


def test_a_cleared_key_allows_a_later_recurrence(tmp_path):
    notifier = _JournalNotifier(tmp_path)
    _notify(notifier, "ent_cp")
    notifier._n.clear_dedupe(apis._held_checkpoint_dedupe_key("ent_cp"))
    _notify(notifier, "ent_cp")
    assert len(notifier.sent) == 2


def test_a_send_that_raises_does_not_mark_the_checkpoint_told(tmp_path):
    notifier = _JournalNotifier(tmp_path)
    real = notifier._n.send

    def boom(*a, **k):
        raise RuntimeError("no transport")

    notifier._n.send = boom
    _notify(notifier, "ent_cp")  # swallowed, never widens scope
    notifier._n.send = real
    _notify(notifier, "ent_cp")
    assert len(notifier.sent) == 1
