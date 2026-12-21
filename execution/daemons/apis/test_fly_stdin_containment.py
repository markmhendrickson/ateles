"""A Fly launch refuses a stdin that holds anything shaped like a credential.

Every credential below is synthetic and assembled from fragments at run time,
so no secret-shaped literal sits in this file. Each is placed where a
dispatcher puts task-derived text (title, body, brief block) and the complete
stdin goes through ``FlyExecutor.run``, the one launch entry point.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import logging
import sys
from pathlib import Path

import pytest

_DAEMON_DIR = Path(__file__).resolve().parent
if str(_DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(_DAEMON_DIR))

import fly_pause  # noqa: E402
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
    assert fly_runner.refuse_uncontained_job(_job_with_stdin(None)) is None


@pytest.mark.parametrize("stdin", [123, ["prompt"], bytearray(b"prompt")])
def test_a_job_whose_stdin_is_not_bytes_or_text_is_refused(fly_env, stdin):
    with pytest.raises(fly_runner.FlyIneligible) as refused:
        fly_runner.refuse_uncontained_job(_job_with_stdin(stdin))
    assert refused.value.never_local
    assert "neither bytes nor text" in str(refused.value)


def test_an_empty_stdin_scans_clean(fly_env):
    assert fly_runner.refuse_uncontained_job(_job_with_stdin(b"")) is None


@pytest.mark.parametrize("as_text", [False, True])
def test_a_stdin_with_a_credential_form_is_refused_by_the_scan_step(fly_env, as_text):
    stdin = _place("body", CREDENTIALS["github_token"][0])
    with pytest.raises(fly_runner.FlyIneligible) as refused:
        fly_runner.refuse_uncontained_job(
            _job_with_stdin(stdin.decode() if as_text else stdin))
    assert refused.value.never_local
    assert CREDENTIALS["github_token"][1] not in str(refused.value)


# ── Every channel the launch sends ───────────────────────────────────────────


def test_every_job_field_is_scanned_or_listed_as_not_task_derived():
    names = {f.name for f in dataclasses.fields(fly_runner.FlyJob)}
    scanned = set(fly_runner.SCANNED_JOB_FIELDS)
    not_scanned = set(fly_runner.JOB_FIELDS_NOT_SCANNED)
    assert not scanned & not_scanned
    assert scanned | not_scanned == names, (
        f"unclassified FlyJob fields: {sorted(names - scanned - not_scanned)}; "
        "scan each new field or list it with a reason")
    assert all(reason.strip() for reason in fly_runner.JOB_FIELDS_NOT_SCANNED.values())


_TOKEN = CREDENTIALS["github_token"][0]


def _set_stdin(job):
    job.stdin = _place("body", _TOKEN)


def _set_system_prompt(job):
    job.system_prompt = f"You are lanius.\n{_TOKEN}\n"


def _set_argument(job):
    job.argv = [*job.argv, "--note", _TOKEN]


def _set_delivery(job):
    job.delivery = {"branch": "feature/x", "commit_message": f"fix {_TOKEN}"}


def _set_repository(job):
    job.repository = f"owner/{_TOKEN}"


def _set_task_id(job):
    job.task_id = _TOKEN


def _set_probe_names(job):
    job.probe_env_names = ["PATH", _TOKEN]


def _set_child_names(job):
    job.child_credential_names = [_TOKEN]


def _set_tool_allowlist(job):
    job.neotoma_tool_allowlist = ("retrieve_entities", _TOKEN)


CHANNELS = {
    "stdin": _set_stdin,
    "system_prompt": _set_system_prompt,
    "argv": _set_argument,
    "delivery": _set_delivery,
    "repository": _set_repository,
    "task_id": _set_task_id,
    "probe_env_names": _set_probe_names,
    "child_credential_names": _set_child_names,
    "neotoma_tool_allowlist": _set_tool_allowlist,
}


@pytest.mark.parametrize("channel", sorted(CHANNELS))
def test_a_credential_in_any_channel_refuses_the_launch(fly_env, caplog, channel):
    job = _build(_stdin())
    CHANNELS[channel](job)
    fake = FakeFly()
    executor, minted, _ = make_executor(fake)
    with caplog.at_level(logging.DEBUG), pytest.raises(fly_runner.FlyIneligible) as refused:
        asyncio.run(executor.run(job))
    assert refused.value.never_local
    assert fake.requests == [] and minted == []
    assert f"field={channel}" in caplog.text
    for shown in (caplog.text, str(refused.value)):
        assert CREDENTIALS["github_token"][1] not in shown


def test_every_string_field_on_the_scanned_list_is_actually_scanned(fly_env):
    for name in fly_runner.SCANNED_JOB_FIELDS:
        job = _build(_stdin())
        current = getattr(job, name)
        if isinstance(current, (list, tuple)):
            setattr(job, name, [*current, _TOKEN])
        elif isinstance(current, dict) or current is None and name == "delivery":
            setattr(job, name, {"note": _TOKEN})
        elif isinstance(current, bytes):
            setattr(job, name, _TOKEN.encode())
        else:
            setattr(job, name, _TOKEN)
        with pytest.raises(fly_runner.FlyIneligible):
            fly_runner.refuse_uncontained_job(job)


def test_the_externalized_system_prompt_is_scanned_before_launch(fly_env):
    job = fly_runner.build_job(
        provider="claude", role="lanius",
        cmd=["/opt/homebrew/bin/claude", "--print", "--append-system-prompt",
             f"You are lanius. {_TOKEN}", "--mcp-config", "/tmp/apis_mcp_x.json"],
        stdin=_stdin(), timeout=60, repository="owner/repo", github_requested=True,
        mcp_config_path="/tmp/apis_mcp_x.json", role_tools=NO_NETWORK_ROLE_TOOLS)
    assert _TOKEN in job.system_prompt and all(_TOKEN not in a for a in job.argv)
    fake = FakeFly()
    executor, minted, _ = make_executor(fake)
    with pytest.raises(fly_runner.FlyIneligible):
        asyncio.run(executor.run(job))
    assert fake.requests == [] and minted == []


def test_a_field_of_an_unknown_kind_is_refused(fly_env):
    job = _build(_stdin())
    job.delivery = {"branch": object()}
    with pytest.raises(fly_runner.FlyIneligible) as refused:
        fly_runner.refuse_uncontained_job(job)
    assert "cannot be shown clean" in str(refused.value)


# ── Encodings, decoded to a fixed point ──────────────────────────────────────


def _pct(text: str) -> str:
    return "".join(f"%{b:02X}" for b in text.encode())


def _html(text: str) -> str:
    return "".join(f"&#{ord(c)};" for c in text)


def _uesc(text: str) -> str:
    return "".join(f"\\u{ord(c):04x}" for c in text)


def _xesc(text: str) -> str:
    return "".join(f"\\x{ord(c):02x}" for c in text)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _hex(text: str) -> str:
    return text.encode().hex()


ENCODINGS = {"percent": _pct, "html": _html, "unicode_escape": _uesc,
             "byte_escape": _xesc, "base64": _b64, "base64url": _b64url, "hex": _hex}
# A credential no single shape rule matches until decoded: a labelled value.
_LABELLED = CREDENTIALS["labelled_value"][0]


@pytest.mark.parametrize("times", [1, 2, 3])
@pytest.mark.parametrize("encoding", sorted(ENCODINGS))
@pytest.mark.parametrize("secret", [_TOKEN, _LABELLED], ids=["token", "labelled"])
def test_each_encoding_nested_is_decoded_and_found(encoding, times, secret):
    text = secret
    for _ in range(times):
        text = ENCODINGS[encoding](text)
    assert credential_scan.scan(_stdin(body=f"see {text} here")) is not None


@pytest.mark.parametrize("chain", [
    ("percent", "base64"), ("base64", "percent"), ("hex", "html"),
    ("unicode_escape", "base64url", "percent"), ("html", "hex", "base64"),
])
def test_mixed_nested_encodings_are_decoded_and_found(chain):
    text = _TOKEN
    for encoding in chain:
        text = ENCODINGS[encoding](text)
    assert credential_scan.scan(_stdin(body=f"see {text} here")) is not None


def test_text_still_changing_at_the_depth_bound_is_refused():
    text = "ok"
    for _ in range(credential_scan.MAX_DECODE_DEPTH + 1):
        text = _pct(text)
    finding = credential_scan.scan(_stdin(body=text))
    assert finding is not None and finding.rule == "decoding_depth_exceeded"


def test_encoded_clean_text_within_the_bound_passes():
    text = "plain words"
    for _ in range(3):
        text = _pct(text)
    assert credential_scan.scan(_stdin(body=text)) is None


# ── Values in an explicit credential context ─────────────────────────────────

_CONTEXT_LABELS = ["password", "passphrase", "secret", "token", "api_key", "api key",
                   "private_key", "key", "bearer", "authorization", "connection_string",
                   "connection string", "DB_PASSWORD", "githubToken"]
_SEPARATORS = [": ", "=", " = ", ":\n  "]
_VALUES = {
    "lower_letters": _j("qwer", "tyui", "op"),
    "upper_letters": _j("QWER", "TYUI", "OP"),
    "digits": _j("4815", "1623", "42"),
    "mixed": _j("Qz7v", "Lm2R", "t9x"),
    "symbols": _j("a!b@", "c#d$", "e%f"),
}


@pytest.mark.parametrize("separator", _SEPARATORS, ids=["colon", "equals", "spaced_equals",
                                                        "next_line"])
@pytest.mark.parametrize("label", _CONTEXT_LABELS)
@pytest.mark.parametrize("kind", sorted(_VALUES))
def test_a_value_of_any_class_after_a_credential_label_is_found(label, separator, kind):
    assert credential_scan.scan(f"brief\n{label}{separator}{_VALUES[kind]}\n") is not None


@pytest.mark.parametrize("quote", ['"', "'", "`"])
@pytest.mark.parametrize("label", ["password", "token", "key"])
def test_a_short_quoted_value_after_a_credential_label_is_found(label, quote):
    assert credential_scan.scan(f"{label}: {quote}{_j('ab', 'c')}{quote}") is not None


@pytest.mark.parametrize("label", ["password", "token", "secret", "bearer"])
@pytest.mark.parametrize("kind", ["digits", "mixed"])
def test_an_opaque_value_after_a_credential_word_and_whitespace_is_found(label, kind):
    assert credential_scan.scan(f"the {label} {_VALUES[kind]} is attached") is not None


def test_an_authorization_scheme_value_of_letters_only_is_found():
    assert credential_scan.scan(
        _j("Authorization: Bas", "ic ", _VALUES["lower_letters"])) is not None


@pytest.mark.parametrize("placeholder", [
    "redacted", "REDACTED", "none", "null", "example", "required", "your-token-here",
    "GH_TOKEN", "NEOTOMA_BEARER_TOKEN", "${GH_TOKEN}", "$API_KEY", "<your token>",
    "{{ secrets.TOKEN }}", "****", "op://vault/item/field", '""',
])
@pytest.mark.parametrize("label", ["password", "token", "api_key", "key"])
def test_an_allowed_placeholder_after_a_credential_label_still_launches(label, placeholder):
    assert credential_scan.scan(f"Set {label}: {placeholder} before running.") is None


def test_the_allow_list_is_small_and_named():
    assert len(credential_scan.ALLOWED_PLACEHOLDER_WORDS) <= 20
    assert credential_scan.is_allowed_placeholder("GH_TOKEN")
    assert not credential_scan.is_allowed_placeholder(_VALUES["lower_letters"])
    assert not credential_scan.is_allowed_placeholder(_VALUES["upper_letters"])


@pytest.mark.parametrize("text", [
    "Use idempotency_key: task-abc-2026-12-21 for the write.",
    "Retry the token refresh once on a 401.",
    "the token `test_plan` is the gate identifier",
    "Credential Extraction: see the script",
])
def test_ordinary_prose_around_credential_words_still_launches(text):
    assert credential_scan.scan(text) is None


@pytest.mark.parametrize("marker", ["<x>", "{a}", "(", "()"])
def test_a_value_with_a_template_or_call_marker_attached_is_still_found(marker):
    assert credential_scan.scan(f"password={_VALUES['mixed']}{marker}") is not None
    assert credential_scan.scan(f"token: {_VALUES['lower_letters']}{marker}") is not None


@pytest.mark.parametrize("text", [
    "the idempotency key update_plan_todos_2026_12_21_run4 is reused",
    "Use idempotency_key: `update-plan-<field>-<YYYY-MM-DD>`.",
    "credential = os.getenv(\"SERVICE_API_TOKEN\")",
    "Turn key: `conversation-{conversation_id}-{turn_id}`",
])
def test_identifiers_templates_and_calls_after_credential_words_still_launch(text):
    assert credential_scan.scan(text) is None


def test_a_labelled_bytes_value_in_a_map_is_judged_as_text(fly_env):
    job = _build(_stdin())
    job.delivery = {"password": _VALUES["lower_letters"].encode()}
    with pytest.raises(fly_runner.FlyIneligible):
        fly_runner.refuse_uncontained_job(job)


# ── Explicit credential contexts: no length floor ────────────────────────────
#
# Each context form with a one-character, a one-digit and a short mixed value
# (all hits), and an allow-listed placeholder (no hit). The PR text carries the
# same table. Values are built from fragments at run time.
_ONE_CHAR, _ONE_DIGIT, _SHORT_MIXED = "q", "7", _j("a", "B", "3")
CONTEXT_FORMS = {
    "label_colon": "pass" "word: {v}",
    "label_equals": "pass" "word={v}",
    "label_space_netrc": "machine host.test login deploy pass" "word {v}",
    "label_fat_arrow": "'pass" "word' => '{v}'",
    "json_key": '{{"pass' 'word":"{v}"}}',
    "yaml_key": "db:\n  pass" "word: {v}\n",
    "flag_space": "tool --tok" "en {v}",
    "flag_equals": "tool --pass" "word={v}",
    "user_flag": "curl " + "-" + "u deploy:{v} https://example.test",
    "export_statement": "export API_TOK" "EN={v}",
    "set_statement": "set -x API_TOK" "EN {v}",
    "setenv_statement": "setenv DB_PASS" "WORD {v}",
    "authorization_header": "Author" "ization: Basic {v}",
    "authorization_bearer": "Author" "ization: Bearer {v}",
    "url_userinfo": "https://deploy:{v}@db.example.test/x",
    "connection_string": "Server=db;User Id=app;Pass" "word={v};",
    "connection_string_pwd": "Server=db;Uid=app;Pw" "d={v};",
}
ALLOWED_PLACEHOLDERS = ("redacted", "<redacted>", "[REDACTED]", "${DB_PASS}", "$DB_PASS",
                        "DB_PASSWORD", "***", "example", "placeholder", "null", "none")


@pytest.mark.parametrize("value", [_ONE_CHAR, _ONE_DIGIT, _SHORT_MIXED])
@pytest.mark.parametrize("form", sorted(CONTEXT_FORMS))
def test_a_short_value_in_an_explicit_credential_context_is_found(form, value):
    text = CONTEXT_FORMS[form].format(v=value)
    assert credential_scan.scan(text) is not None, (form, value)


@pytest.mark.parametrize("form", sorted(CONTEXT_FORMS))
def test_an_allowed_placeholder_in_an_explicit_credential_context_is_not_found(form):
    text = CONTEXT_FORMS[form].format(v="<redacted>")
    assert credential_scan.scan(text) is None, form


@pytest.mark.parametrize("placeholder", ALLOWED_PLACEHOLDERS)
def test_every_named_placeholder_is_allowed(placeholder):
    assert credential_scan.scan(CONTEXT_FORMS["label_colon"].format(v=placeholder)) is None


@pytest.mark.parametrize("mask", ["*", "x", "X", "**", "xx"])
def test_fewer_than_three_mask_characters_are_a_value(mask):
    assert credential_scan.scan(CONTEXT_FORMS["label_colon"].format(v=mask)) is not None


# ── No unchecked job field in any diagnostic before the scan ─────────────────

_CANARY_SECRET = "A1b2" * 9
_CANARY = _j("g", "hp_", _CANARY_SECRET)  # an identifier the scan flags


def _assert_no_canary(*shown: str) -> None:
    for text in shown:
        assert _CANARY not in text and _CANARY_SECRET not in text
        assert _CANARY_SECRET[:12] not in text


def test_safe_ref_shows_only_checked_identifiers():
    assert fly_runner.safe_ref("fly-0123abcd") == "fly-0123abcd"
    for unsafe in (_CANARY, "a b", "x" * 65, "", None, b"fly-1", 7, "run\nid"):
        shown = fly_runner.safe_ref(unsafe)
        assert shown.startswith("<unchecked:") and len(shown) == len("<unchecked:>") + 12
        _assert_no_canary(shown)


def _canary_job():
    job = _build(_place("body", _CANARY))
    for f in dataclasses.fields(job):
        value = getattr(job, f.name)
        if isinstance(value, str) and f.name not in ("remote_state", "machine_id"):
            setattr(job, f.name, _CANARY)
        elif isinstance(value, list) and all(isinstance(v, str) for v in value):
            setattr(job, f.name, [_CANARY])
    job.delivery = {"branch": _CANARY}
    return job


def _paused_state(tmp_path):
    path = tmp_path / "pause.json"
    fly_pause.set_pause(path, seconds=600, reason="maintenance")
    return fly_pause.read_pause(path)


@pytest.mark.parametrize("path", ["refusal", "pause_before_start", "pause_at_boundary"])
def test_no_job_field_reaches_a_diagnostic_before_the_scan(fly_env, caplog, tmp_path, path):
    fake = FakeFly()
    executor, minted, _ = make_executor(fake)
    paused = _paused_state(tmp_path)
    calls = []

    def halt(role):
        calls.append(role)
        if path == "pause_before_start" or (path == "pause_at_boundary" and len(calls) > 1):
            return paused
        return fly_pause.NOT_PAUSED

    executor.config.launch_halt = halt
    with caplog.at_level(logging.DEBUG), pytest.raises(Exception) as refused:
        asyncio.run(executor.run(_canary_job()))
    assert fake.requests == [] and minted == []
    if path != "refusal":
        assert isinstance(refused.value, fly_runner.FlyPaused)
    assert "run=<unchecked:" in caplog.text
    _assert_no_canary(caplog.text, str(refused.value), repr(refused.value),
                      *(r.getMessage() for r in caplog.records))


def test_no_job_field_reaches_a_build_job_refusal(fly_env, caplog):
    with caplog.at_level(logging.DEBUG), pytest.raises(fly_runner.FlyIneligible) as refused:
        fly_runner.build_job(
            provider=_CANARY, role=_CANARY, cmd=["claude", "--print"], stdin=b"x",
            timeout=None, default_timeout=600, repository=_CANARY, github_requested=False,
            mcp_config_path=None, role_tools=NO_NETWORK_ROLE_TOOLS)
    _assert_no_canary(caplog.text, str(refused.value))


# The launch functions run between job creation and the end of the scan. A job
# field may reach their diagnostics only through ``safe_ref``.
_LAUNCH_FUNCTIONS = ("build_job", "_command_too_large", "refuse_uncontained_job",
                     "run", "_refuse_if_halted", "_run_unguarded")
_JOB_FIELD_NAMES = frozenset(f.name for f in dataclasses.fields(fly_runner.FlyJob)) | {
    "token_name"}


def _raw_job_field_uses(source: str) -> list[str]:
    import ast  # noqa: PLC0415

    def raw(node) -> bool:
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return node.value.id == "job" and node.attr in _JOB_FIELD_NAMES
        return isinstance(node, ast.Name) and node.id in _JOB_FIELD_NAMES

    found = []
    for fn in ast.walk(ast.parse(source)):
        if not (isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                and fn.name in _LAUNCH_FUNCTIONS):
            continue
        for node in ast.walk(fn):
            parts = []
            if isinstance(node, ast.JoinedStr):
                parts = [v.value for v in node.values if isinstance(v, ast.FormattedValue)]
            elif (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod)
                  and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str)):
                parts = list(node.right.elts) if isinstance(node.right, ast.Tuple) else [node.right]
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and isinstance(node.func.value, ast.Name) and node.func.value.id == "log"):
                parts = list(node.args[1:])
            found += [f"{fn.name}:{p.lineno}" for p in parts if raw(p)]
    return found


def test_launch_diagnostics_take_job_fields_only_through_safe_ref():
    source = Path(fly_runner.__file__).read_text()
    assert _raw_job_field_uses(source) == []
    assert _raw_job_field_uses(
        'def run(self, job):\n    log.warning(f"[fly] run={job.run_id}")\n') == ["run:2"]
    assert _raw_job_field_uses('def build_job(role):\n    raise E("r %s" % role)\n') \
        == ["build_job:2"]
