"""A Fly launch refuses a stdin that holds anything shaped like a credential.

Every credential below is synthetic and assembled from fragments at run time,
so no secret-shaped literal sits in this file. Each is placed where a
dispatcher puts task-derived text (title, body, brief block) and the complete
stdin goes through ``FlyExecutor.run``, the one launch entry point.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import sys
from pathlib import Path

import pytest

_DAEMON_DIR = Path(__file__).resolve().parent
if str(_DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(_DAEMON_DIR))

import fly_runner  # noqa: E402
from lib.daemon_runtime import credential_scan  # noqa: E402
from test_fly_runner import (  # noqa: E402,F401 -- fixtures
    NO_NETWORK_ROLE_TOOLS,
    FakeFly,
    _claude_runs_per_job_unless_its_login_machine_is_tested,
    make_executor,
)
from test_fly_runner import fly_env as _fly_env_fixture  # noqa: E402

fly_env = _fly_env_fixture  # the shared fixture, re-exported so pytest finds it here


def _j(*parts: str) -> str:
    return "".join(parts)


# form -> (text placed in the task, the secret part that must never be logged)
_MIXED = _j("aB3d", "E5fG", "7hJ9", "kL1m", "N2pQ", "4rS6")
CREDENTIALS = {
    "labelled_value": (_j("pass", "word: ", "Qz7v", "Lm2R", "t9x"), _j("Qz7v", "Lm2R", "t9x")),
    "bearer_value": (_j("Auth", "orization: Bea", "rer ", _MIXED), _MIXED),
    "private_key_block": (_j("-----BEGIN ", "RSA PRIV", "ATE KEY-----\n", "MIIB", "q0x9"),
                          _j("MIIB", "q0x9")),
    "uri_userinfo": (_j("https://", "deploy", ":", "Pz4w", "q9k2", "@git.example.test/r"),
                     _j("Pz4w", "q9k2")),
    "github_token": (_j("g", "hp_", "A1b2" * 9), "A1b2" * 9),
    "github_pat": (_j("github", "_pat_", "B2c3" * 6), "B2c3" * 6),
    "provider_secret_key": (_j("s", "k-", "C3d4" * 5), "C3d4" * 5),
    "slack_token": (_j("xo", "xb-", "1234-abcd" * 2), "1234-abcd" * 2),
    "aws_access_key": (_j("AK", "IA", "Q7W" * 5, "Z"), _j("Q7W" * 5, "Z")),
    "fly_token": (_j("f", "m2_", "D5e6" * 6), "D5e6" * 6),
    "telegram_bot_token": (_j("1234", "5678", ":", "Ab3_" * 8, "xyz"), _j("Ab3_" * 8, "xyz")),
    "json_web_token": (_j("ey", "J", "hb" * 6, ".", "pl" * 6, ".", "sg" * 4), _j("pl" * 6)),
    "secret_environment_line": (_j("\nDEPLOY_", "TOK", "EN=", "plainvalue", "\n"), "plainvalue"),
    "high_entropy_near_word": (_j("the sec", "ret ", _MIXED, " is attached"), _MIXED),
}

CLEAN_TASK = {
    "title": "Fix the login retry",
    "body": ("Retry the token refresh once on a 401. Read GH_TOKEN from the job, "
             "never print it. See https://github.com/owner/repo/pull/12 and ent_"
             + "0" * 24 + "; head sha " + "ab12" * 10 + "."),
    "brief": "password: required by the form, supplied by the user at run time.",
}


def _stdin(title: str = CLEAN_TASK["title"], body: str = CLEAN_TASK["body"],
           brief: str = CLEAN_TASK["brief"]) -> bytes:
    """The complete input as a dispatcher assembles it: prompt plus task parts."""
    return (f"You are lanius. Do the task.\n\nTask: {title}\n\n{body}\n\n"
            f"## Task brief\n{brief}\n").encode()


def _place(where: str, text: str) -> bytes:
    return _stdin(**{where: f"{CLEAN_TASK[where]} {text}"})


def _build(stdin: bytes):
    return fly_runner.build_job(
        provider="claude",
        role="lanius",
        cmd=["/opt/homebrew/bin/claude", "--print", "--mcp-config", "/tmp/apis_mcp_x.json"],
        stdin=stdin,
        timeout=60,
        repository="owner/repo",
        github_requested=True,
        mcp_config_path="/tmp/apis_mcp_x.json",
        role_tools=NO_NETWORK_ROLE_TOOLS,
    )


def test_clean_task_text_passes_the_scan():
    assert credential_scan.scan(_stdin()) is None


@pytest.mark.parametrize("where", ["title", "body", "brief"])
@pytest.mark.parametrize("form", sorted(CREDENTIALS))
def test_every_credential_form_is_found_wherever_the_task_puts_it(form, where):
    assert credential_scan.scan(_place(where, CREDENTIALS[form][0])) is not None


def test_percent_encoded_credential_is_found():
    encoded = "".join(f"%{b:02X}" for b in CREDENTIALS["github_token"][0].encode())
    assert credential_scan.scan(_stdin(body=encoded)) is not None


def test_undecodable_input_is_refused():
    assert credential_scan.scan(b"task \xff\xfe").rule == "undecodable_input"


@pytest.mark.parametrize("form", sorted(CREDENTIALS))
def test_a_launch_carrying_a_credential_is_refused_before_any_machine_call(
    fly_env, caplog, form
):
    text, secret = CREDENTIALS[form]
    fake = FakeFly()
    executor, minted, _ = make_executor(fake)
    job = _build(_place("body", text))
    with caplog.at_level(logging.DEBUG), pytest.raises(fly_runner.FlyIneligible) as refused:
        asyncio.run(executor.run(job))
    assert refused.value.never_local
    assert fake.requests == [] and minted == []
    assert "credential scan" in caplog.text and "rule=" in caplog.text
    for shown in (caplog.text, str(refused.value)):
        assert secret not in shown and text.strip() not in shown


def test_a_clean_launch_sends_its_complete_stdin(fly_env):
    fake = FakeFly()
    executor, _, _ = make_executor(
        fake, record={"exit_code": 0, "stdout": "ok\n", "stderr_tail": ""})
    job = _build(_stdin())
    returncode, _, _ = asyncio.run(executor.run(job))
    assert returncode == 0
    (create,) = fake.calls("POST", "/machines")
    files = {f["guest_path"]: base64.b64decode(f["raw_value"])
             for f in json.loads(create.content)["config"]["files"]}
    assert files["/run/job/stdin"] == job.stdin
    assert CLEAN_TASK["title"].encode() in job.stdin


def _job_with_stdin(stdin):
    job = _build(_stdin())
    job.stdin = stdin
    return job


def test_a_job_with_no_stdin_passes_the_scan_step_explicitly(fly_env):
    assert fly_runner.refuse_uncontained_stdin(_job_with_stdin(None)) is None


@pytest.mark.parametrize("stdin", [123, ["prompt"], bytearray(b"prompt")])
def test_a_job_whose_stdin_is_not_bytes_or_text_is_refused(fly_env, stdin):
    with pytest.raises(fly_runner.FlyIneligible) as refused:
        fly_runner.refuse_uncontained_stdin(_job_with_stdin(stdin))
    assert refused.value.never_local
    assert "neither bytes nor text" in str(refused.value)


def test_an_empty_stdin_scans_clean(fly_env):
    assert fly_runner.refuse_uncontained_stdin(_job_with_stdin(b"")) is None


@pytest.mark.parametrize("as_text", [False, True])
def test_a_stdin_with_a_credential_form_is_refused_by_the_scan_step(fly_env, as_text):
    stdin = _place("body", CREDENTIALS["github_token"][0])
    with pytest.raises(fly_runner.FlyIneligible) as refused:
        fly_runner.refuse_uncontained_stdin(
            _job_with_stdin(stdin.decode() if as_text else stdin))
    assert refused.value.never_local
    assert CREDENTIALS["github_token"][1] not in str(refused.value)
