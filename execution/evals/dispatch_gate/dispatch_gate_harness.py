"""Drive the Apis execution gate through scenarios and report what it did.

Each scenario in ``scenarios.json`` is run through the REAL
``apis.dispatch_task``: the gate, ``_resolve_confidence``, ``evaluate_gate``,
the producer scorer and its reply validation are all production code. Only the
edges are stubbed: Neotoma reads and writes, the agent spawn, and the model
call (the scorer's injected runner), because an offline lane has no model.

``run_scenario`` returns what was observed; ``check`` compares it to the
scenario's ``expect`` block. ``mutation`` re-runs a scenario with one piece of
the change removed so a test can prove the checks go red (an eval whose checks
cannot fail is not an eval).

The scenarios are synthetic and public-safe: no operator data of any kind.
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
APIS_DIR = REPO_ROOT / "execution" / "daemons" / "apis"
for _p in (str(REPO_ROOT), str(APIS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import apis  # noqa: E402
import model_tiering  # noqa: E402
import producer_confidence  # noqa: E402
from lib.daemon_runtime import action_type, gating  # noqa: E402
from lib.capabilities import neotoma_http  # noqa: E402
from lib.daemon_runtime.gating import ExecutionPolicy  # noqa: E402
from lib.daemon_runtime.task_lifecycle import FieldWrite  # noqa: E402
from unroutable_ledger import UnroutableLedger  # noqa: E402

MUTATIONS = ("none", "no_producer", "round_before_gate", "skip_assessment", "no_content", "raw_preview", "no_session_branch", "dispatcher_counts_as_owner", "no_prohibition_rule", "any_negation_forbids", "no_fixed_phrases")
BINDING = {"claude": {"local": "m-local", "mechanical": "m-mech", "mid": "m-mid", "top": "m-top"}}


def load() -> dict:
    return json.loads((HERE / "scenarios.json").read_text())


class _Notifier:
    def __init__(self):
        self.sent: list[str] = []

    def send(self, message, priority=None, handler=None, **kwargs):
        self.sent.append(message)

    def clear_dedupe(self, key):
        pass


class _Spawned:
    ok = True
    pr_url = None
    detail = "stub"


class _Posted:
    def __init__(self, store: list, entity_id: str = "ent_brief", snapshot: dict | None = None):
        self._entity_id = entity_id
        self._snapshot = snapshot

    def raise_for_status(self):
        pass

    def json(self):
        if self._snapshot is not None:
            return {"entity_id": self._entity_id, "snapshot": self._snapshot}
        return {"entities": [{"entity_id": self._entity_id}]}


def build_task(base: dict, overrides: dict | None) -> dict:
    task = dict(base)
    over = dict(overrides or {})
    pad = over.pop("body_pad_chars", None)
    suffix = over.pop("body_suffix", "")
    task.update(over)
    if pad:
        task["body"] = ("Tidy the local notes index. " * (pad // 28 + 1))[:pad] + suffix
    return task


def run_scenario(scenario: dict, base_task: dict, *, mutation: str = "none") -> dict:
    """Run one scenario; return the observation. Never touches the network."""
    assert mutation in MUTATIONS, mutation
    obs: dict = {
        "briefs": [], "spawns": [], "statuses": [], "runner_calls": [],
        "notifications": [], "persisted": [], "scorer_tier": None,
        "assessments": [], "events": [], "profile_reads": [], "field_writes": [],
    }
    config = scenario.get("config") or {}
    scorer = scenario.get("scorer") or {"kind": "none"}
    task = build_task(base_task, scenario.get("task"))
    gate_override = bool((scenario.get("dispatch") or {}).get("gate_override"))
    assessment_mode = config.get("assessment", "ok")
    profile = config.get("operator_profile", {"kind": "complete_negative"})
    if not isinstance(profile, dict) or profile.get("kind") not in {
        "complete_negative", "response", "unreadable", "partial",
    }:
        raise ValueError("unsupported synthetic operator-profile mode")

    with pytest.MonkeyPatch.context() as mp:
        # Identity belongs to this synthetic scenario, never the invoking
        # operator or a sibling test directory's autouse fixtures.
        mp.setenv("OPERATOR_NAME", "Eval Operator")
        mp.setenv("APIS_OPERATOR_LOGIN", "eval-operator")

        def _profile_read(method, path, body=None, **kwargs):
            if (method, path, body, kwargs) != (
                "POST", "/entities/query",
                {"entity_type": "operator_profile", "include_snapshots": True, "limit": 5},
                {"timeout": 5},
            ):
                # pytest.fail is not swallowed by the production transport's
                # Exception-to-unknown boundary. An unexpected read fails the
                # eval instead of quietly looking like a simulated outage.
                pytest.fail("unexpected operator-profile external request", pytrace=False)
            obs["profile_reads"].append((method, path, copy.deepcopy(body)))
            if profile["kind"] == "unreadable":
                raise neotoma_http.NeotomaConfigError("synthetic profile unavailable")
            if profile["kind"] == "partial":
                return {"entities": [], "total": 1}
            if profile["kind"] == "response":
                return copy.deepcopy(profile["response"])
            return {"entities": [], "total": 0}

        mp.setattr(neotoma_http, "request_json", _profile_read)
        mp.setattr(apis, "_unroutable", UnroutableLedger(path=_tmp_ledger()))
        mp.setattr(apis, "_created_seen", {})
        mp.setattr(apis, "READINESS_GATE", False)
        mp.setattr(apis, "RUN_CONVERSATIONS", False)

        def _set_status(entity_id, status, **kw):
            obs["statuses"].append((entity_id, status, kw.get("reason")))
            return True

        mp.setattr(apis, "set_task_status", _set_status)

        def _fetch_task_snapshot(_id):
            # The gate re-reads the task before each write (_task_status_still).
            # Answer it from this harness's own view of the task: the status its
            # set_task_status stub last recorded, else the status the task started
            # with. A scenario's "task_changes_to" is a status that lands from
            # outside between the decision and the first write.
            if obs["statuses"]:
                status = obs["statuses"][-1][1]
            else:
                status = scenario.get("task_changes_to") or task.get("status")
            return {**task, "status": getattr(status, "value", status)}

        mp.setattr(apis, "fetch_task_snapshot", _fetch_task_snapshot)

        # The no-owner block (and the other conditional writers) read the task
        # once with its version token, then write status and blocked_reason
        # with set_task_field_if_version. Answer the read from the same view as
        # above and record the writes into the same (entity_id, status, reason)
        # entries set_task_status records, so a block is observed whichever
        # writer lands it. The token moves on each committed write, and a write
        # against a stale token is refused as Neotoma refuses it.
        versions = {"current": 1}

        def _fetch_task_snapshot_and_version(_id):
            # Also the read-back after a no-owner write that did not confirm:
            # report the blocked_reason this harness recorded for the task, so
            # the read shows what was actually written.
            snap = _fetch_task_snapshot(_id)
            reason = next((r for i, _s, r in reversed(obs["statuses"]) if i == _id and r), None)
            if reason is not None:
                snap = {**snap, "blocked_reason": reason}
            return snap, f"v{versions['current']}"

        def _set_field_if_version(entity_id, field, value, *, expected_version, handler, key_suffix=""):
            if expected_version != f"v{versions['current']}":
                return FieldWrite(False, conflict=True)
            if field == "status":
                obs["statuses"].append((entity_id, value, None))
            elif field == "blocked_reason" and obs["statuses"] and obs["statuses"][-1][0] == entity_id:
                obs["statuses"][-1] = (entity_id, obs["statuses"][-1][1], value)
            else:
                obs["field_writes"].append((entity_id, field, value))
            versions["current"] += 1
            return FieldWrite(True, version=f"v{versions['current']}")

        mp.setattr(apis, "fetch_task_snapshot_and_version", _fetch_task_snapshot_and_version)
        mp.setattr(apis, "set_task_field_if_version", _set_field_if_version)
        mp.setattr(apis, "fetch_task_record", lambda _id: {"entity_id": _id})
        mp.setattr(apis, "fetch_entity_user_id", lambda _id: "usr_eval")
        mp.setattr(
            apis, "_record_snapshot",
            lambda record: {
                "status": "awaiting_approval",
                "blocked_reason": next(
                    (r for _i, s, r in reversed(obs["statuses"]) if r), None
                ),
            },
        )
        mp.setattr(apis, "_release_lifecycle_proven", lambda *a, **k: True)

        # The REAL checkpoint writer, with only its HTTP call captured, so the
        # persisted record (not just the in-memory decision) is what is checked.
        mp.setattr(gating, "NEOTOMA_BEARER_TOKEN", "eval-token")
        mp.setattr(gating, "NEOTOMA_BASE_URL", "http://eval.invalid")

        stored: dict = {}

        def _post(url, headers=None, json=None, content=None, timeout=None):
            entity = (json or {})["entities"][0]
            if entity["entity_type"] == "harness_event":
                if assessment_mode == "store_fails":
                    raise RuntimeError("neotoma unavailable")
                obs["assessments"].append(entity)
                obs["events"].append("assessment_written")
                stored["ent_assessment"] = dict(entity)
                return _Posted(obs["persisted"], "ent_assessment")
            obs["persisted"].append(entity)
            return _Posted(obs["persisted"], "ent_brief")

        def _get(url, headers=None, params=None, timeout=None):
            entity_id = url.rsplit("/", 1)[-1]
            if assessment_mode == "readback_missing":
                raise RuntimeError("not found")
            snap = dict(stored.get(entity_id) or {})
            if assessment_mode == "readback_mismatch":
                snap["output_summary"] = "producer_confidence=0.0 (altered)"
            if assessment_mode == "explanation_missing":
                snap.pop("input_summary", None)
            if assessment_mode == "explanation_altered":
                snap["input_summary"] = "rationale: something else"
            return _Posted(obs["persisted"], entity_id, snapshot=snap)

        mp.setattr(gating.httpx, "post", _post)
        mp.setattr(gating.httpx, "get", _get)
        real_writer = gating.write_checkpoint_brief

        def _writer(**kw):
            obs["briefs"].append(kw)
            # No authority envelope offline: drop the pieces that demand keys.
            kw = {k: v for k, v in kw.items() if k not in ("task_record", "policy")}
            return real_writer(**kw)

        mp.setattr(apis, "write_checkpoint_brief", _writer)

        async def _spawn(skill, entity_id, *a, **kw):
            obs["spawns"].append((skill, entity_id))
            obs["events"].append("spawn")
            return _Spawned()

        mp.setattr(apis, "_spawn_harness_skill", _spawn)
        policy = (
            gating._parse_policy("eval-policy", {"snapshot": scenario["policy"]})
            if "policy" in scenario else ExecutionPolicy(entity_id="fallback", loaded=False)
        )
        mp.setattr(apis, "resolve_policy_for_agent", lambda _skill: policy)
        real_resolve = apis._resolve_gate_action_type

        def _resolve(skill, snapshot, policy):
            resolved = real_resolve(skill, snapshot, policy)
            obs["action"] = {
                "action_type": resolved.value,
                "action_type_source": resolved.source,
                "action_blast_radius": policy.blast_radius_for(resolved.value).value,
            }
            return resolved

        mp.setattr(apis, "_resolve_gate_action_type", _resolve)
        if mutation == "no_content":
            # Remove escalation while preserving declarations and agent priors.
            mp.setattr(apis, "_resolve_gate_action_type", lambda skill, snap, p: _resolve(
                skill, {"action_type": snap.get("action_type")}, p
            ))
        if "preview" in scenario:
            import importlib.util

            spec = importlib.util.spec_from_file_location(
                "dispatch_gate_preview", REPO_ROOT / "execution/mcp/ateles/server.py"
            )
            preview = importlib.util.module_from_spec(spec)
            # The eval lane intentionally lacks the transport SDK. Only import
            # shapes are stubbed; the real MCP handler runs below. The separate
            # MCP CI lane tests the installed SDK and stdio transport.
            try:
                import mcp  # noqa: F401
            except ImportError:
                import types

                class _Shape:
                    def __init__(self, **kwargs):
                        self.__dict__.update(kwargs)

                sdk = {name: types.ModuleType(name) for name in (
                    "mcp", "mcp.server", "mcp.server.stdio", "mcp.types",
                    "mcp.server.lowlevel", "mcp.server.lowlevel.helper_types"
                )}
                sdk["mcp.server"].Server = _Shape
                sdk["mcp.server.stdio"].stdio_server = None
                sdk["mcp.types"].Tool = _Shape
                sdk["mcp.types"].TextContent = _Shape
                sdk["mcp.types"].CallToolResult = _Shape
                sdk["mcp.types"].Resource = _Shape
                sdk["mcp.server.lowlevel.helper_types"].ReadResourceContents = _Shape
                for name, module in sdk.items():
                    mp.setitem(sys.modules, name, module)
            spec.loader.exec_module(preview)
            mp.setattr(preview, "_get_swarm_roster", lambda: {
                "roles": {"code": "cicada", "dispatcher": "apis"},
            })
            mp.setattr(preview, "_retrieve_entities", lambda *a, **kw: [])
            mp.setattr(preview, "_get", lambda *a: {"snapshot": scenario.get("policy", {})})
            if mutation == "raw_preview":
                # Prior MCP implementation treated omitted/empty sets as empty.
                mp.setattr(preview, "_parse_policy", lambda entity_id, data: ExecutionPolicy(
                    entity_id=entity_id, high_blast_action_types=frozenset(),
                    low_blast_action_types=frozenset(), loaded=True,
                ))
            obs["preview"] = preview._route_task(**scenario["preview"])
        policy_map = (
            {model_tiering.ACTION_CONFIDENCE_SCORING: config["tier_policy"]}
            if config.get("tier_policy") else {}
        )
        mp.setattr(model_tiering, "configured_action_policy", lambda: policy_map)
        mp.setattr(
            model_tiering, "configured_vendor_binding",
            lambda: BINDING if config.get("vendor_binding", True) else {},
        )
        if config.get("kill_switch"):
            mp.setenv("APIS_PRODUCER_SCORER", "0")
        else:
            mp.delenv("APIS_PRODUCER_SCORER", raising=False)

        async def _runner(prompt, tier=None, task_entity_id=""):
            obs["runner_calls"].append(prompt)
            obs["scorer_tier"] = getattr(tier, "tier", None)
            kind = scorer["kind"]
            if kind == "raise":
                raise RuntimeError("scorer exploded")
            if kind == "hang":
                await asyncio.sleep(30)
            if kind == "not_ok":
                return False, "", ""
            return True, scorer.get("reply", ""), "claude"

        mp.setattr(producer_confidence, "_default_runner", _runner)
        if scorer["kind"] == "hang":
            mp.setattr(producer_confidence, "SCORER_TIMEOUT_SECONDS", 0)
            mp.setattr(producer_confidence, "TIMEOUT_GRACE_SECONDS", 0.05)

        if mutation == "no_prohibition_rule":
            # Detectors read the raw text again: a pure prohibition escalates.
            mp.setattr(
                action_type, "_without_prohibitions",
                lambda fields: [f for f in fields if f],
            )
        elif mutation == "any_negation_forbids":
            # The over-broad rule this change must never become: any negator
            # anywhere in a field silences that whole field and every other.
            mp.setattr(
                action_type, "_without_prohibitions",
                lambda fields: []
                if any(
                    w in str(f).lower() for f in fields if f
                    for w in ("do not", "never", "no merge")
                )
                else [f for f in fields if f],
            )

        elif mutation == "no_fixed_phrases":
            # Only the imperative-verb detector reads the text.
            mp.setattr(action_type, "_HIGH_PATTERNS", [])

        if mutation == "no_session_branch":
            # The session-owned answer is removed: a session owner reads as it
            # did before, as no route at all.
            real_skill = apis._resolve_skill

            def _no_session_answer(*a, **k):
                skill = real_skill(*a, **k)
                return None if skill == apis._SESSION_OWNED else skill

            mp.setattr(apis, "_resolve_skill", _no_session_answer)
        if mutation == "dispatcher_counts_as_owner":
            # The dispatcher's own name reads as a real owner again.
            mp.setattr(apis, "_deciding_assignee", apis._canonical_assignee)
        if mutation == "no_producer":
            async def _nothing(*a, **k):
                return producer_confidence.ScoreAttempt(None)

            mp.setattr(producer_confidence, "score_unscored_task", _nothing)
        elif mutation == "skip_assessment":
            mp.setattr(apis, "write_producer_assessment", lambda **kw: "ent_unwritten")
        elif mutation == "round_before_gate":
            real_gate = apis.evaluate_gate

            def _rounded(**kw):
                kw["confidence"] = round(kw["confidence"], 2)
                return real_gate(**kw)

            mp.setattr(apis, "evaluate_gate", _rounded)

        notifier = _Notifier()
        asyncio.run(
            apis.dispatch_task(
                "ent_eval_task", task, trigger="approved" if gate_override else "created",
                notifier=notifier, snapshot_hydrated=True, gate_override=gate_override,
            )
        )
        obs["notifications"] = notifier.sent
    return obs


_LEDGERS: list = []


def _tmp_ledger() -> Path:
    import tempfile

    d = Path(tempfile.mkdtemp(prefix="dispatch_gate_eval_"))
    _LEDGERS.append(d)
    return d / "ledger.json"


def check(scenario: dict, obs: dict) -> list[str]:
    """Compare an observation to ``scenario['expect']``; return failures."""
    exp = scenario["expect"]
    fails: list[str] = []
    held = bool(obs["briefs"])
    executed = bool(obs["spawns"])
    brief = obs["briefs"][0] if held else None
    decision = brief["decision"] if brief else None

    outcome = "held" if held and not executed else "executed" if executed and not held else "other"
    if outcome == "other" and not held and not executed:
        written = [s for _i, s, _r in obs["statuses"]]
        if not written:
            outcome = "left_as_filed"
        elif any(getattr(s, "value", s) == "blocked" for s in written):
            outcome = "blocked"
    if "notifications" in exp and len(obs["notifications"]) != exp["notifications"]:
        fails.append(
            f"{len(obs['notifications'])} notifications, expected {exp['notifications']}: "
            f"{obs['notifications']!r}"
        )
    for needle in exp.get("any_notification_contains", []):
        if not any(needle in n for n in obs["notifications"]):
            fails.append(f"no notification contains {needle!r}: {obs['notifications']!r}")
    if outcome != exp["outcome"]:
        fails.append(f"outcome {outcome!r}, expected {exp['outcome']!r}")
    if bool(obs["runner_calls"]) != exp["scorer_called"]:
        fails.append(f"scorer_called {bool(obs['runner_calls'])}, expected {exp['scorer_called']}")
    if held:
        if "confidence" in exp and decision.confidence != exp["confidence"]:
            fails.append(f"confidence {decision.confidence!r}, expected {exp['confidence']!r}")
        if "confidence_unscored" in exp and decision.confidence_unscored != exp["confidence_unscored"]:
            fails.append(f"confidence_unscored {decision.confidence_unscored}")
        if "confidence_source" in exp and decision.confidence_source != exp["confidence_source"]:
            fails.append(f"confidence_source {decision.confidence_source!r}")
        if "reason" in exp and exp["reason"] not in decision.reason:
            fails.append(f"reason {decision.reason!r} lacks {exp['reason']!r}")
        summary = brief["plan_summary"]
        for needle in exp.get("summary_contains", []):
            if needle not in summary:
                fails.append(f"summary lacks {needle!r}: {summary!r}")
        note = obs["notifications"][-1] if obs["notifications"] else ""
        for needle in exp.get("notification_contains", []):
            if needle not in note:
                fails.append(f"notification lacks {needle!r}: {note!r}")
        if "persisted_confidence_source" in exp:
            got = (obs["persisted"][0].get("confidence_source") if obs["persisted"] else None)
            if got != exp["persisted_confidence_source"]:
                fails.append(f"persisted confidence_source {got!r}")
        if exp.get("confidence_source") == "" and obs["persisted"]:
            if "confidence_source" in obs["persisted"][0]:
                fails.append("a mechanical estimate was persisted with a producer source")
    elif exp.get("summary_contains") or exp.get("notification_contains"):
        fails.append("no checkpoint was written to carry the expected text")
    for needle in exp.get("persisted_summary_contains", []):
        if not any(needle in record.get("plan_summary", "") for record in obs["persisted"]):
            fails.append(f"persisted checkpoint summary lacks {needle!r}")
    for surface in ("action", "preview"):
        for key, wanted in exp.get(surface, {}).items():
            got = obs.get(surface, {}).get(key)
            if got != wanted:
                fails.append(f"{surface}.{key} {got!r}, expected {wanted!r}")
    if "assessment" in exp:
        fails += _check_assessment(exp["assessment"], obs)
    if "scorer_tier" in exp and obs["scorer_tier"] != exp["scorer_tier"]:
        fails.append(f"scorer ran at {obs['scorer_tier']!r}, expected {exp['scorer_tier']!r}")
    if obs["scorer_tier"] == "top":
        fails.append("the scorer ran on the top tier")
    return fails


def _check_assessment(want: dict, obs: dict) -> list[str]:
    """The durable assessment record: present, exact, and written BEFORE dispatch."""
    fails: list[str] = []
    stored = obs["assessments"]
    if not want.get("recorded"):
        if stored and not want.get("allow_written"):
            fails.append("an assessment was written where none was expected")
        return fails
    if len(stored) != 1:
        return [f"expected one durable assessment, found {len(stored)}"]
    record = stored[0]
    summary = record.get("output_summary", "")
    if "exact_value" in want:
        needle = f"producer_confidence={want['exact_value']!r} "
        if needle not in summary:
            fails.append(f"assessment lacks the exact value {needle!r}: {summary!r}")
        if record.get("confidence") != want["exact_value"]:
            fails.append(f"assessment confidence field {record.get('confidence')!r}")
    for needle in want.get("summary_contains", []):
        if needle not in summary:
            fails.append(f"assessment lacks {needle!r}: {summary!r}")
    if record.get("task_entity_id") != "ent_eval_task":
        fails.append("assessment is not linked to the task")
    events = obs["events"]
    if "spawn" in events and events.index("assessment_written") > events.index("spawn"):
        fails.append("the assessment was written after the worker was dispatched")
    return fails
