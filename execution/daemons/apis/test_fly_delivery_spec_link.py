"""A new build pull request links the task that carries its light spec.

Operator ruling, 15 Dec 2026 ("Spec before build"). The delivery plan names its
task; the launcher sends it to the runner as job.json's top-level
``task_entity_id`` (never inside ``delivery``, whose exact key set an older
runner image enforces); the runner adds the link line to the description
(test_fly_run_job_delivery.py covers that end).

Run: pytest execution/daemons/apis/test_fly_delivery_spec_link.py -v
"""

from __future__ import annotations

import base64
import json

import pytest

import build_delivery
import fly_runner
from test_fly_runner import fly_env as _fly_env_fixture  # noqa: F401

fly_env = _fly_env_fixture
TASK = "ent_75c64aed3cd038aefe91ee30"


@pytest.fixture
def launcher(fly_env, monkeypatch):
    monkeypatch.setenv("APIS_FLY_CLAUDE_MACHINE_ID", "m-claude")


def _plan(**kw):
    return build_delivery.FlyDeliveryPlan(
        repository="owner/repo", branch="cicada/x", base_branch="main",
        key="owner/repo#task:x", issue_number=None, **kw)


def _job(delivery):
    return fly_runner.build_job(
        provider="claude", role="lanius", cmd=["/x/claude", "--print"],
        stdin=b"build it; write " + fly_runner.PR_FILE_PLACEHOLDER.encode(),
        timeout=600, repository="owner/repo", github_requested=False,
        mcp_config_path=None, delivery=delivery,
    )  # fmt: skip


def _job_json(job):
    files = {f["guest_path"]: base64.b64decode(f["raw_value"])
             for f in fly_runner.job_files(job, fly_runner.FlyConfig.from_env())}
    return json.loads(files["/run/job/job.json"])


def test_the_plan_names_its_task_only_for_a_new_pull_request():
    assert _plan(task_id=TASK).spec()["task_entity_id"] == TASK
    assert "task_entity_id" not in _plan().spec()
    target = build_delivery.ExistingPRTarget.__new__(build_delivery.ExistingPRTarget)
    object.__setattr__(target, "number", 5)
    object.__setattr__(target, "head_sha", "a" * 40)
    assert "task_entity_id" not in _plan(task_id=TASK, target=target).spec()


def test_the_task_id_reaches_the_job_top_level_not_the_delivery(launcher):
    spec = _job_json(_job(_plan(task_id=TASK).spec()))
    assert spec["task_entity_id"] == TASK
    assert set(spec["delivery"]) == set(fly_runner.DELIVERY_SPEC_KEYS)


def test_a_delivery_without_a_task_ships_no_task_key(launcher):
    spec = _job_json(_job(_plan().spec()))
    assert "task_entity_id" not in spec


@pytest.mark.parametrize("bad", ["", "nope", "ent_x\nCloses #1", 7])
def test_a_malformed_task_id_is_ineligible(launcher, bad):
    delivery = {**_plan().spec(), "task_entity_id": bad}
    with pytest.raises(fly_runner.FlyIneligible, match="task id|empty field"):
        _job(delivery)
