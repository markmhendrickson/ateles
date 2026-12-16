"""Tests for session_redactor.py: synthetic fixtures only.

Every fake secret is assembled at run time from pieces, so no complete
key-shaped string sits in this file for a secret scanner to flag, and each
carries a canary (``CANARY`` or a fixed fake digit run) whose absence is
checked. Assertions compare names and counts, never whole lines, so a failure
message cannot echo fixture text.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import session_redactor as sr

SCRIPT = Path(__file__).resolve().parent / "session_redactor.py"

# The digits of non-secret canaries are fixed fakes: a published test card
# number, the textbook example IBAN, and made-up addresses.
CARD = "4111" + " 1111" * 3
IBAN = "GB82 WEST " + "1234 5698 7654 32"
BTC = "bc1q" + "canary" + "x" * 30
ETH = "0x" + "ca" * 20

CANARIES = {
    "github_token": "gh" + "p_CANARYgithub" + "a" * 24,
    "github_pat": "github" + "_pat_CANARYfinegrained" + "b" * 20,
    "aws_key": "AK" + "IACANARYAWS" + "ABCDEFGH",
    "gcp_key": "AI" + "zaCANARYgcp" + "c" * 28,
    "slack_token": "xo" + "xb-CANARYslack-" + "1" * 12,
    "stripe_key": "sk" + "_live_CANARYstripe" + "d" * 10,
    "anthropic_key": "sk" + "-ant-CANARYanthropic" + "e" * 20,
    "jwt": "ey" + "JCANARYheader01.ey" + "JCANARYpayload01.CANARYsignature01",
    "bearer": "CANARYbearer" + "f" * 20,
    "cookie": "session=CANARYcookie" + "g" * 10,
    "url_password": "CANARYurlpass",
    "env_secret": "CANARYenvsecret",
    "json_secret": "CANARYjsonsecret",
    "private_key_body": "CANARYprivatekeybody" + "h" * 40,
    "card": CARD,
    "iban": IBAN,
    "btc": BTC,
    "eth": ETH,
    "seed_word": "canary",
}

SEED_PHRASE = "canary " + " ".join(
    [
        "abandon",
        "ability",
        "able",
        "about",
        "above",
        "absent",
        "absorb",
        "abstract",
        "absurd",
        "abuse",
        "access",
        "accident",
    ][:11]
)


def secret_text() -> str:
    c = CANARIES
    return "\n".join(
        [
            f"export GITHUB_TOKEN={c['github_token']}",
            f"fine grained {c['github_pat']} here",
            f"aws id {c['aws_key']} gcp {c['gcp_key']}",
            f"slack {c['slack_token']} stripe {c['stripe_key']} model {c['anthropic_key']}",
            f"token {c['jwt']}",
            f"curl -H 'Authorization: Bearer {c['bearer']}' https://example.invalid",
            f"Cookie: {c['cookie']}",
            f"git clone https://user:{c['url_password']}@example.invalid/repo.git",
            f"DB_PASSWORD={c['env_secret']}",
            f'{{"api_key": "{c["json_secret"]}"}}',
            "-----BEGIN " + "RSA PRIVATE KEY-----",
            c["private_key_body"],
            "-----END " + "RSA PRIVATE KEY-----",
            f"pay card {c['card']} or iban {c['iban']}",
            f"wallets {c['btc']} and {c['eth']}",
            f"my seed phrase is: {SEED_PHRASE}",
        ]
    )


def claude_line(text: str, role: str = "user") -> str:
    return json.dumps(
        {
            "type": role,
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
        }
    )


def claude_tool_use(name: str, tool_input: dict) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": name, "input": tool_input}
                ]
            },
        }
    )


def codex_call(command: list[str]) -> str:
    return json.dumps(
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "shell",
                "arguments": json.dumps({"command": command}),
            },
        }
    )


def benign_lines() -> list[str]:
    return [
        claude_line("Please fix the failing test in execution/scripts/test_foo.py"),
        claude_line(
            "Commit 9ec7af6d1e2f3a4b5c6d7e8f9a0b1c2d3e4f5a6b on main; entity ent_d7b02c5a82f4f5638608788d; "
            "uuid 3f2b8c1e-9a7d-4e6f-b5c4-1d2e3f4a5b6c; path /home/someone/repos/ateles/execution/scripts/x.py",
            "assistant",
        ),
        claude_tool_use("Read", {"file_path": "/home/someone/repos/ateles/README.md"}),
        claude_tool_use("Bash", {"command": "cat .env.example && python -m pytest -x"}),
        claude_line(
            "The test_session_redactor_streams_large_file_under_memory_bound case passed in 12.5 seconds."
        ),
    ]


def make_layout(tmp_path: Path) -> tuple[Path, Path]:
    """A fake home with one folder per harness, and an output folder outside it."""
    home = tmp_path / "home"
    (home / ".claude" / "projects" / "proj").mkdir(parents=True)
    (home / ".cursor" / "projects" / "proj" / "agent-transcripts" / "a1").mkdir(
        parents=True
    )
    (home / ".codex" / "sessions").mkdir(parents=True)
    out = tmp_path / "out"
    return home, out


def write(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def all_output_text(out: Path) -> str:
    return "\n".join(
        p.read_text(encoding="utf-8") for p in sorted(out.rglob("*")) if p.is_file()
    )


def leaked(text: str) -> list[str]:
    """Names of canaries present in ``text`` (case-insensitive for the word)."""
    lowered = text.lower()
    return sorted(
        name
        for name, value in CANARIES.items()
        if value in text or value.lower() in lowered
    ) + (["CANARY"] if "canary" in lowered else [])


@pytest.fixture
def no_git(monkeypatch):
    """tmp_path may sit under a git checkout on a developer machine."""
    monkeypatch.setattr(sr, "inside_git_repo", lambda path: False)


# ---------------------------------------------------------------------------
# Pass one.
# ---------------------------------------------------------------------------


def test_every_canary_is_redacted_and_reported_by_kind():
    counts = sr.Counter()
    out = sr.redact_text(secret_text(), counts)
    assert leaked(out) == []
    assert sr.second_pass(out) is None
    expected = {
        "github_token",
        "cloud_key",
        "slack_token",
        "stripe_key",
        "ai_api_key",
        "jwt",
        "auth_header",
        "cookie_header",
        "url_credentials",
        "env_secret",
        "private_key",
        "card_number",
        "iban",
        "crypto_address",
        "seed_phrase",
    }
    assert expected <= set(counts)


def test_same_value_gives_same_marker_and_different_values_differ():
    token = CANARIES["github_token"]
    out = sr.redact_text(f"first {token} then {token} and {token[:-1]}z")
    markers = sr.MARKER_RE.findall(out)
    assert len(markers) == 3
    assert markers[0] == markers[1]
    assert markers[2] != markers[0]
    assert (
        markers[0]
        == f"[REDACTED:github_token:{hashlib.sha256(token.encode()).hexdigest()[:8]}]"
    )


def test_redaction_is_idempotent_on_its_own_output():
    once = sr.redact_text(secret_text())
    stable = sr.redact_text(once) == once
    assert stable


def test_luhn_and_iban_checks_spare_ordinary_numbers():
    text = "timestamp 1734355200000 order 4234567890123 ref ES00 1234 5678 9012 3456 78"
    changed = sr.redact_text(text) != text
    assert not changed


def test_benign_transcript_text_is_untouched_and_not_quarantined():
    for line in benign_lines():
        for text in sr._walk_strings(json.loads(line)):
            changed = sr.redact_text(text) != text
            assert not changed
            assert sr.second_pass(text) is None


# ---------------------------------------------------------------------------
# Pass two and quarantine.
# ---------------------------------------------------------------------------


def slipped_secret() -> str:
    """Random base62 with no known prefix and no secret-like name: pass one misses it."""
    rng = random.Random(1216)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    return "CANARY" + "".join(rng.choice(alphabet) for _ in range(34))


def test_second_pass_catches_a_high_entropy_value_pass_one_missed():
    text = f"the deploy said {slipped_secret()} and then stopped"
    missed = sr.redact_text(text) == text  # constructed to slip past pass one
    assert missed
    assert sr.second_pass(text) == "high_entropy"


def test_second_pass_rescans_output_with_pass_one_patterns():
    token = CANARIES["stripe_key"]
    assert sr.second_pass(f"left behind: {token}") == "residual_stripe_key"


def test_slipped_secret_quarantines_whole_session_and_writes_nothing(
    tmp_path, no_git, capsys
):
    home, out = make_layout(tmp_path)
    session = write(
        home / ".claude" / "projects" / "proj" / "11111111-aaaa.jsonl",
        [*benign_lines(), claude_line(f"output: {slipped_secret()}")],
    )
    report = sr.run([home], out)
    printed = sr.format_report(report)
    bucket = report["harnesses"]["claude"]
    assert (bucket["quarantined"], bucket["redacted"]) == (1, 0)
    assert bucket["quarantine_kinds"] == {"high_entropy": 1}
    assert [p for p in out.rglob("*") if p.is_file()] == []
    entry = report["quarantined_sessions"][0]
    assert set(entry) == {"harness", "session_id", "kind"}
    assert entry["session_id"].startswith("11111111-aaaa-")
    assert f"quarantined: high_entropy {entry['session_id']}" in printed
    assert leaked(printed + json.dumps(report) + capsys.readouterr().out) == []
    assert str(session.parent) not in json.dumps(report)


@pytest.mark.parametrize(
    "line",
    [
        claude_tool_use("Read", {"file_path": "~/.config/neotoma/.env"}),
        claude_tool_use("Bash", {"command": "grep TOKEN /srv/app/prod.env | head"}),
        codex_call(["bash", "-lc", "cat ~/.netrc"]),
        json.dumps(
            {
                "type": "tool_call",
                "name": "read_file",
                "arguments": {"path": "/x/.config/sops/age/keys.txt"},
            }
        ),
    ],
    ids=["claude-read", "claude-bash", "codex-shell", "cursor-style"],
)
def test_credential_file_read_quarantines_without_output(tmp_path, no_git, line):
    home, out = make_layout(tmp_path)
    write(
        home / ".codex" / "sessions" / "rollout-2026-12-16-abcdef12.jsonl",
        [*benign_lines(), line],
    )
    report = sr.run([home], out)
    assert report["harnesses"]["codex"]["quarantine_kinds"] == {
        "credential_file_read": 1
    }
    assert [p for p in out.rglob("*") if p.is_file()] == []


def test_template_and_tool_result_mentions_are_not_credential_reads():
    matcher = sr.CredentialMatcher(
        sr.load_credential_globs(), sr.load_template_suffixes()
    )
    assert not matcher.reads_credential(
        json.loads(claude_tool_use("Bash", {"command": "cat .env.example"}))
    )
    # A path named in text or a tool RESULT is not a tool call reading it.
    assert not matcher.reads_credential(
        json.loads(claude_line("never read ~/.config/neotoma/.env"))
    )
    assert matcher.reads_credential(
        json.loads(claude_tool_use("Read", {"file_path": "/a/b/.env"}))
    )


def test_credential_globs_are_the_guards_own_list():
    tree = ast.parse(sr.CREDENTIAL_GUARD.read_text(encoding="utf-8"))
    guard = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(getattr(t, "id", "") == "CREDENTIAL_PATH_GLOBS" for t in node.targets)
    )
    assert sr.load_credential_globs() == tuple(guard)


def test_missing_credential_list_refuses_to_run(tmp_path):
    with pytest.raises(sr.RedactorError):
        sr.load_credential_globs(tmp_path / "absent.py")
    assert sr.load_template_suffixes(tmp_path / "absent.py") == ()


def test_unparsable_session_is_quarantined(tmp_path, no_git):
    home, out = make_layout(tmp_path)
    write(
        home / ".claude" / "projects" / "proj" / "garbage-0001.jsonl",
        ["{not json", "also not {"],
    )
    report = sr.run([home], out)
    bucket = report["harnesses"]["claude"]
    assert bucket["quarantine_kinds"] == {"unparsable": 1}
    assert bucket["lines_unparsable"] == 2


def test_malformed_lines_are_counted_not_fatal(tmp_path, no_git):
    home, out = make_layout(tmp_path)
    write(
        home / ".claude" / "projects" / "proj" / "mixed-0001.jsonl",
        [
            *benign_lines(),
            '{"truncated": "line with ' + CANARIES["github_token"],
            claude_line(secret_text()),
        ],
    )
    write(home / ".claude" / "projects" / "proj" / "clean-0002.jsonl", benign_lines())
    report = sr.run([home], out)
    bucket = report["harnesses"]["claude"]
    assert (bucket["sessions_seen"], bucket["redacted"], bucket["quarantined"]) == (
        2,
        2,
        0,
    )
    assert bucket["lines_unparsable"] == 1
    text = all_output_text(out)
    assert leaked(text) == []
    line_count = sum(len(p.read_bytes().splitlines()) for p in out.rglob("*.jsonl"))
    assert line_count == 2 * len(benign_lines()) + 2


# ---------------------------------------------------------------------------
# A whole run.
# ---------------------------------------------------------------------------


def test_run_redacts_each_harness_and_leaves_originals_untouched(
    tmp_path, no_git, capsys
):
    home, out = make_layout(tmp_path)
    sessions = [
        write(
            home / ".claude" / "projects" / "proj" / "aaaa1111-claude.jsonl",
            [*benign_lines(), claude_line(secret_text())],
        ),
        write(
            home
            / ".cursor"
            / "projects"
            / "proj"
            / "agent-transcripts"
            / "a1"
            / "bbbb2222-cursor.jsonl",
            [
                json.dumps(
                    {
                        "role": "user",
                        "message": {
                            "content": [{"type": "text", "text": secret_text()}]
                        },
                    }
                )
            ],
        ),
        write(
            home / ".codex" / "sessions" / "rollout-2026-12-16-cccc3333.jsonl",
            [
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {"type": "message", "content": secret_text()},
                    }
                )
            ],
        ),
    ]
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in sessions}
    report = sr.run([home], out)
    target = sr.write_report(report, out)
    for name in ("claude", "cursor", "codex"):
        bucket = report["harnesses"][name]
        assert (bucket["sessions_seen"], bucket["redacted"], bucket["quarantined"]) == (
            1,
            1,
            0,
        ), name
        assert bucket["bytes_in"] > 0 and bucket["bytes_out"] > 0
    assert {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in sessions} == before
    copies = sorted(p for p in out.rglob("*.jsonl"))
    assert [p.parent.name for p in copies] == ["claude", "codex", "cursor"]
    assert all(oct(p.stat().st_mode & 0o777) == "0o600" for p in copies)
    for copy in copies:  # every redacted line is still valid JSON
        for line in copy.read_text(encoding="utf-8").splitlines():
            json.loads(line)
    report_text = target.read_text(encoding="utf-8")
    assert (
        leaked(
            all_output_text(out) + sr.format_report(report) + capsys.readouterr().out
        )
        == []
    )
    assert str(tmp_path) not in report_text and "proj" not in report_text


def test_sample_processes_only_n_sessions(tmp_path, no_git):
    home, out = make_layout(tmp_path)
    for i in range(5):
        write(
            home / ".claude" / "projects" / "proj" / f"sess{i:04d}-sample.jsonl",
            benign_lines(),
        )
    report = sr.run([home], out, sample=2, seed=7, counts_only=True)
    assert report["harnesses"]["claude"]["sessions_seen"] == 2
    assert report["harnesses"]["claude"]["redacted"] == 2
    assert [p for p in out.rglob("*.jsonl")] == []


def test_output_inside_git_repository_is_refused(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    inputs = tmp_path / "in"
    inputs.mkdir()
    with pytest.raises(sr.RedactorError):
        sr.run([inputs], repo / "nested" / "out")


def test_output_inside_input_folder_is_refused(tmp_path, no_git):
    home, _ = make_layout(tmp_path)
    with pytest.raises(sr.RedactorError):
        sr.run([home], home / "redacted")


def test_zst_without_any_decompressor_is_skipped_and_announced(
    tmp_path, no_git, monkeypatch
):
    home, out = make_layout(tmp_path)
    (
        home / ".codex" / "sessions" / "rollout-2026-12-16-dddd4444.jsonl.zst"
    ).write_bytes(b"\x28\xb5\x2f\xfd")
    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "zstandard", None)
    monkeypatch.setattr(sr.shutil, "which", lambda name: None)
    report = sr.run([home], out)
    assert report["harnesses"]["codex"]["skip_kinds"] == {"zstd_unavailable": 1}
    assert any(n.startswith("zstd_unavailable") for n in report["notices"])


def test_zst_streams_through_the_zstd_binary_with_an_argument_list(
    tmp_path, no_git, monkeypatch
):
    home, out = make_layout(tmp_path)
    fake = tmp_path / "bin" / "zstd"
    fake.parent.mkdir()
    # Stands in for zstd: checks the argument list, then emits the "decompressed" text.
    fake.write_text(
        '#!/bin/sh\n[ "$1" = -dc ] && [ "$2" = -- ] || exit 9\nexec cat "$3"\n'
    )
    fake.chmod(0o755)
    session = home / ".codex" / "sessions" / "rollout-2026-12-16-eeee5555.jsonl.zst"
    write(
        session,
        [json.dumps({"type": "response_item", "payload": {"content": secret_text()}})],
    )
    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "zstandard", None)
    monkeypatch.setattr(sr.shutil, "which", lambda name: str(fake))
    report = sr.run([home], out)
    assert report["harnesses"]["codex"]["redacted"] == 1
    assert leaked(all_output_text(out)) == []


# ---------------------------------------------------------------------------
# Process-level safety: memory, network, command line.
# ---------------------------------------------------------------------------


def _child_env() -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("PATH", "HOME", "LANG", "SYSTEMROOT", "TMPDIR")
    }
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def test_module_imports_no_network_library():
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import session_redactor; "
        f"print(','.join(m for m in {sr.NETWORK_MODULES!r} if m in sys.modules))"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(SCRIPT.parent)],
        check=False,
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=60,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == ""


def test_main_refuses_when_a_network_module_is_loaded(tmp_path):
    code = (
        "import sys, socket; sys.path.insert(0, sys.argv[1]); import session_redactor; "
        "sys.exit(session_redactor.main([sys.argv[2], '--output', sys.argv[3]]))"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            code,
            str(SCRIPT.parent),
            str(tmp_path),
            str(tmp_path / "o"),
        ],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert "network module loaded" in result.stderr
    assert not (tmp_path / "o").exists()


def test_cli_prints_counts_only(tmp_path):
    home, out = make_layout(tmp_path)
    write(
        home / ".claude" / "projects" / "proj" / "ffff6666-cli.jsonl",
        [*benign_lines(), claude_line(secret_text())],
    )
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(home), "--output", str(out)],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=120,
        check=False,
    )
    if result.returncode == 2 and "git repository" in result.stderr:
        pytest.skip("tmp_path is inside a git checkout on this machine")
    assert result.returncode == 0
    assert "claude: seen=1 redacted=1 quarantined=0" in result.stdout
    assert leaked(result.stdout + result.stderr) == []
    assert str(tmp_path) not in result.stdout + result.stderr
    assert len(list(out.glob("report-*.json"))) == 1


# Printed by the child as its own peak, in bytes. Linux keeps ru_maxrss across
# exec, so there it also counts the parent test process (about 350 MiB late in a
# full suite). VmHWM belongs to the child's own address space.
_PEAK_RSS = (
    "st = open('/proc/self/status').read() if sys.platform == 'linux' else ''; "
    "peak = int(st.split('VmHWM:')[1].split()[0]) * 1024 if st else "
    "resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * "
    "(1 if sys.platform == 'darwin' else 1024); "
)


def test_large_file_streams_under_a_fixed_memory_bound(tmp_path):
    """A 100 MB transcript is processed with peak memory far below its size."""
    home, out = make_layout(tmp_path)
    big = home / ".claude" / "projects" / "proj" / "big00000-stream.jsonl"
    # Mostly ordinary prose, as in a real transcript, with secrets throughout.
    filler = "ordinary words about the build and the plan " * 80
    lines = [
        claude_line(filler + " " + secret_text()),
        *benign_lines(),
        *[claude_line(filler, "assistant")] * 30,
    ]
    block = ("\n".join(lines) + "\n").encode("utf-8")
    target = 100 * 1024 * 1024
    with open(big, "wb") as handle:
        written = 0
        while written < target:
            handle.write(block)
            written += len(block)
    code = (
        "import sys, resource; sys.path.insert(0, sys.argv[1]); import session_redactor as sr; "
        "sr.inside_git_repo = lambda p: False; "
        "r = sr.run([sr.Path(sys.argv[2])], sr.Path(sys.argv[3]), counts_only=True); "
        "b = r['harnesses']['claude']; "
        + _PEAK_RSS
        + "print(b['redacted'], b['bytes_in'], peak)"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(SCRIPT.parent), str(home), str(out)],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=280,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-300:]
    redacted, bytes_in, peak = (int(x) for x in result.stdout.split())
    assert redacted == 1
    assert bytes_in >= target
    print(
        f"peak rss {peak // (1024 * 1024)} MiB for {bytes_in // (1024 * 1024)} MiB in"
    )
    # Measured flat at ~54 MiB on Linux whatever the input size; below the
    # 100 MiB that reading the file whole would need on its own.
    assert peak < 80 * 1024 * 1024


# ---------------------------------------------------------------------------
# Regressions from the pre-PR self-review.
# ---------------------------------------------------------------------------


def test_secret_held_as_a_structured_key_value_is_redacted(tmp_path, no_git):
    home, out = make_layout(tmp_path)
    secret = CANARIES["env_secret"]
    write(
        home / ".claude" / "projects" / "proj" / "kv000001-struct.jsonl",
        [
            *benign_lines(),
            claude_tool_use("Deploy", {"env": {"DB_PASSWORD": secret, "region": "eu"}}),
        ],
    )
    report = sr.run([home], out)
    assert report["harnesses"]["claude"]["redacted"] == 1
    assert leaked(all_output_text(out)) == []
    assert sr._residual_secret_value({"vars": {"API-KEY": "x" * 8}})
    assert not sr._residual_secret_value(
        {"vars": {"API-KEY": sr.marker("env_secret", "x" * 8)}}
    )


def test_relative_credential_path_counts_as_a_read():
    matcher = sr.CredentialMatcher(
        sr.load_credential_globs(), sr.load_template_suffixes()
    )
    assert matcher.reads_credential(
        json.loads(claude_tool_use("Bash", {"command": "cd ~ && cat .netrc"}))
    )


def _fake_zstd(tmp_path: Path, exit_code: int) -> Path:
    fake = tmp_path / "bin" / "zstd"
    fake.parent.mkdir(exist_ok=True)
    fake.write_text(f'#!/bin/sh\ncat "$3"\nexit {exit_code}\n')
    fake.chmod(0o755)
    return fake


def test_zstd_failure_keeps_the_real_quarantine_reason(tmp_path, no_git, monkeypatch):
    home, out = make_layout(tmp_path)
    fake = _fake_zstd(tmp_path, 1)
    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "zstandard", None)
    monkeypatch.setattr(sr.shutil, "which", lambda name: str(fake))
    sessions = home / ".codex" / "sessions"
    write(
        sessions / "rollout-2026-12-16-aaaa0001.jsonl.zst",
        [codex_call(["cat", "/x/.env"]), *benign_lines()],
    )
    write(sessions / "rollout-2026-12-16-aaaa0002.jsonl.zst", benign_lines())
    report = sr.run([home], out)
    assert report["harnesses"]["codex"]["quarantine_kinds"] == {
        "credential_file_read": 1,
        "unparsable": 1,
    }


def test_zstandard_reader_without_readline_is_buffered(tmp_path, no_git, monkeypatch):
    import io
    import types

    class NoReadline(io.RawIOBase):
        """Like zstandard's reader: bytes in, no line support."""

        def __init__(self, raw):
            self._raw = raw

        def readable(self):
            return True

        def readinto(self, buffer):
            data = self._raw.read(len(buffer))
            buffer[: len(data)] = data
            return len(data)

        def readline(self, size=-1):
            raise io.UnsupportedOperation("readline")

    fake = types.SimpleNamespace(
        ZstdDecompressor=lambda: types.SimpleNamespace(
            stream_reader=lambda raw: NoReadline(raw)
        )
    )
    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "zstandard", fake)
    home, out = make_layout(tmp_path)
    write(
        home / ".codex" / "sessions" / "rollout-2026-12-16-bbbb0001.jsonl.zst",
        [claude_line(secret_text())],
    )
    report = sr.run([home], out)
    assert report["harnesses"]["codex"]["redacted"] == 1
    assert leaked(all_output_text(out)) == []


# ---------------------------------------------------------------------------
# Review round 1: earlier copies, credential aliases, malformed tool calls,
# run-together secret names.
# ---------------------------------------------------------------------------


def _copies(out: Path) -> list[Path]:
    return sorted(p for p in out.rglob("*") if p.is_file() and "report-" not in p.name)


def _claude_session(home: Path, name: str = "rerun001-copy.jsonl") -> Path:
    return write(home / ".claude" / "projects" / "proj" / name, benign_lines())


def _append(path: Path, line: str) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


@pytest.mark.parametrize("counts_only", [False, True], ids=["full", "counts-only"])
@pytest.mark.parametrize(
    "spoil",
    ["slipped_secret", "credential_read", "unparsable", "error"],
)
def test_rerun_with_a_non_success_outcome_leaves_no_earlier_copy(
    tmp_path, no_git, monkeypatch, spoil, counts_only
):
    home, out = make_layout(tmp_path)
    session = _claude_session(home)
    first = sr.run([home], out)
    assert first["harnesses"]["claude"]["redacted"] == 1
    assert len(_copies(out)) == 1
    if spoil == "slipped_secret":
        _append(session, claude_line(f"output: {slipped_secret()}"))
    elif spoil == "credential_read":
        _append(session, claude_tool_use("Read", {"file_path": "/x/.netrc"}))
    elif spoil == "unparsable":
        session.write_text("{not json\n", encoding="utf-8")
    else:

        def boom(obj, counts):
            raise RuntimeError("synthetic")

        monkeypatch.setattr(sr, "_walk_redact", boom)
    second = sr.run([home], out, counts_only=counts_only)
    bucket = second["harnesses"]["claude"]
    assert (bucket["redacted"], bucket["quarantined"]) == (0, 1)
    assert _copies(out) == []


@pytest.mark.parametrize("counts_only", [False, True], ids=["full", "counts-only"])
def test_interrupted_session_leaves_no_earlier_copy(
    tmp_path, no_git, monkeypatch, counts_only
):
    home, out = make_layout(tmp_path)
    _claude_session(home)
    sr.run([home], out)
    assert len(_copies(out)) == 1

    def interrupt(obj, counts):
        raise KeyboardInterrupt

    monkeypatch.setattr(sr, "_walk_redact", interrupt)
    with pytest.raises(KeyboardInterrupt):
        sr.run([home], out, counts_only=counts_only)
    assert _copies(out) == []


@pytest.mark.parametrize("counts_only", [False, True], ids=["full", "counts-only"])
def test_skipped_session_leaves_no_earlier_copy(
    tmp_path, no_git, monkeypatch, counts_only
):
    home, out = make_layout(tmp_path)
    fake = _fake_zstd(tmp_path, 0)
    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "zstandard", None)
    monkeypatch.setattr(sr.shutil, "which", lambda name: str(fake))
    write(
        home / ".codex" / "sessions" / "rollout-2026-12-16-ffff0001.jsonl.zst",
        benign_lines(),
    )
    assert sr.run([home], out)["harnesses"]["codex"]["redacted"] == 1
    assert len(_copies(out)) == 1
    monkeypatch.setattr(sr.shutil, "which", lambda name: None)
    report = sr.run([home], out, counts_only=counts_only)
    assert report["harnesses"]["codex"]["skip_kinds"] == {"zstd_unavailable": 1}
    assert _copies(out) == []


def test_partial_copy_left_by_a_killed_run_is_removed(tmp_path, no_git):
    home, out = make_layout(tmp_path)
    _claude_session(home)
    stale = out / "claude" / ".partial-killed.jsonl"
    stale.parent.mkdir(parents=True)
    stale.write_text("{}\n", encoding="utf-8")
    sr.run([home], out, counts_only=True)
    assert not stale.exists()


def test_an_earlier_copy_that_cannot_be_removed_fails_the_run(
    tmp_path, no_git, monkeypatch, capsys
):
    home, out = make_layout(tmp_path)
    session = _claude_session(home)
    sr.run([home], out)
    _append(session, claude_line(f"output: {slipped_secret()}"))
    real_unlink = os.unlink

    def refuse(path, *args, **kwargs):
        if str(path).endswith(".jsonl") and os.path.lexists(path):
            raise PermissionError("synthetic")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(sr.os, "unlink", refuse)
    report = sr.run([home], out)
    assert report["harnesses"]["claude"]["redacted"] == 0
    assert report["stale_copies_left"] == 1
    assert any(n.startswith("stale_copies_left") for n in report["notices"])
    monkeypatch.setattr(sr, "run", lambda *a, **k: report)
    monkeypatch.setattr(sr, "network_modules_loaded", lambda: [])  # conftest loads one
    assert sr.main([str(home), "--output", str(out)]) == 1


def test_successful_rerun_replaces_the_earlier_copy(tmp_path, no_git):
    home, out = make_layout(tmp_path)
    session = _claude_session(home)
    sr.run([home], out)
    _append(session, claude_line("one more ordinary line"))
    report = sr.run([home], out)
    assert report["harnesses"]["claude"]["redacted"] == 1
    (copy,) = _copies(out)
    assert len(copy.read_text(encoding="utf-8").splitlines()) == len(benign_lines()) + 1


def _matcher() -> "sr.CredentialMatcher":
    return sr.CredentialMatcher(sr.load_credential_globs(), sr.load_template_suffixes())


def test_symlink_to_a_credential_file_is_a_credential_read(tmp_path):
    secret_dir = tmp_path / "h" / ".config" / "sops" / "age"
    secret_dir.mkdir(parents=True)
    (secret_dir / "keys.txt").write_text("", encoding="utf-8")
    (tmp_path / "notes.txt").symlink_to(secret_dir / "keys.txt")
    (tmp_path / "plain").symlink_to(secret_dir)
    netrc = tmp_path / "h" / ".netrc"
    netrc.write_text("", encoding="utf-8")
    (tmp_path / "readme.md").symlink_to(netrc)
    matcher = _matcher()
    for alias in (
        tmp_path / "notes.txt",
        tmp_path / "plain" / "keys.txt",
        tmp_path / "readme.md",
    ):
        assert matcher.reads_credential(
            json.loads(claude_tool_use("Read", {"file_path": str(alias)}))
        ), alias.name
        assert matcher.reads_credential(
            json.loads(codex_call(["bash", "-lc", f"cat '{alias}'"]))
        ), alias.name


def test_relative_home_and_variable_forms_are_credential_reads(tmp_path, monkeypatch):
    home = tmp_path / "h"
    (home / ".config" / "sops" / "age").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    matcher = _matcher()
    commands = [
        "cat $HOME/.config/sops/age/keys.txt",
        "cat ${HOME}/.config/sops/age/keys.txt",
        "cat ~/.config/sops/age/keys.txt",
        "cd ~/.config/sops/age && cat keys.txt",
        "cd $HOME/.config && cat sops/age/keys.txt",
        "pushd ~/.config/neotoma; cat backup.bak",
        "cat ./x/../.netrc",
    ]
    for command in commands:
        assert matcher.reads_credential(
            json.loads(claude_tool_use("Bash", {"command": command}))
        ), commands.index(command)
    # A bare name read from a session whose working directory is a credential
    # directory: the cwd is on the transcript line itself.
    line = json.loads(claude_tool_use("Bash", {"command": "cat keys.txt"}))
    line["cwd"] = str(home / ".config" / "sops" / "age")
    assert matcher.reads_credential(line, matcher.bases_from(line))
    assert not matcher.reads_credential(
        json.loads(claude_tool_use("Bash", {"command": "cd /tmp/work && cat keys.txt"}))
    )


def test_session_cwd_makes_a_later_bare_read_a_credential_read(tmp_path, no_git):
    home, out = make_layout(tmp_path)
    cwd = json.loads(claude_line("ok"))
    cwd["cwd"] = "/x/.config/sops/age"
    write(
        home / ".claude" / "projects" / "proj" / "cwd00001-bare.jsonl",
        [
            json.dumps(cwd),
            claude_tool_use("Bash", {"command": "cat keys.txt"}),
            *benign_lines(),
        ],
    )
    report = sr.run([home], out)
    assert report["harnesses"]["claude"]["quarantine_kinds"] == {
        "credential_file_read": 1
    }
    assert _copies(out) == []


_BROKEN_TOOL_CALLS = {
    "truncated-read": claude_tool_use("Read", {"file_path": "/x/.netrc"})[:-3].encode(),
    "truncated-codex": codex_call(["bash", "-lc", "cat ~/.config/neotoma/.env"])[
        :-2
    ].encode(),
    "escaped-slashes": claude_tool_use("Bash", {"command": "cat /srv/app/prod.env"})
    .replace("/", "\\/")[:-1]
    .encode(),
    "unicode-escapes": b'{"type":"tool_use","input":{"file_path":"\\u002fx\\u002f.netrc"',
    "bad-utf8": b'{"type":"tool_use","input":{"file_path":"/x/.netrc"}} \xff',
}


@pytest.mark.parametrize("broken", _BROKEN_TOOL_CALLS.values(), ids=_BROKEN_TOOL_CALLS)
def test_malformed_tool_call_naming_a_credential_quarantines(tmp_path, no_git, broken):
    home, out = make_layout(tmp_path)
    path = home / ".claude" / "projects" / "proj" / "broken01-tool.jsonl"
    good = "\n".join(benign_lines()).encode() + b"\n"
    path.write_bytes(good + broken + b"\n" + good)
    report = sr.run([home], out)
    bucket = report["harnesses"]["claude"]
    assert bucket["lines_unparsable"] == 1
    assert bucket["quarantined"] == 1
    assert _copies(out) == []


# Names built from pieces so no assignment-shaped literal sits in the source.
_RUN_TOGETHER = [
    "API" + "KEY",
    "GITHUB" + "TOKEN",
    "api" + "Key",
    "my" + "Auth" + "Token",
    "client" + "Secret",
    "DB" + "PASSWORD",
    "wallet" + "Passphrase",
    "BACKUP" + "MNEMONIC" + "WORDS",
    "wallet" + "Seed",
    "ACCESS" + "KEY" + "ID",
    "x" + "SECRET" + "y",
]
# Hex only: the high-entropy check exempts hex runs, so only the name catches it.
HEX_VALUE = "c0ffee" + "0123456789abcdef" * 2


def _hex_absent(text: str) -> bool:
    return HEX_VALUE not in text and HEX_VALUE.upper() not in text


@pytest.mark.parametrize("name", _RUN_TOGETHER)
def test_run_together_and_camel_secret_names_are_redacted_in_text(name):
    for text in (
        f"{name}={HEX_VALUE}",
        f"export {name}='{HEX_VALUE}' && run",
        f'{name}: "{HEX_VALUE}"',
        json.dumps({name: HEX_VALUE}),
        f"{name}={HEX_VALUE.upper()}",
    ):
        out = sr.redact_text(text)
        assert _hex_absent(out), _RUN_TOGETHER.index(name)
        assert sr.second_pass(out) is None
        # Pass two on its own catches the same name form.
        assert sr.second_pass(text) == "residual_env_secret"


@pytest.mark.parametrize("name", _RUN_TOGETHER)
def test_run_together_and_camel_secret_names_are_redacted_when_structured(name):
    counts = sr.Counter()
    clean = sr._walk_redact({"env": {name: HEX_VALUE}}, counts)
    assert _hex_absent(json.dumps(clean))
    assert counts["env_secret"] == 1
    assert sr._residual_secret_value({"env": {name: HEX_VALUE}})
    assert not sr._residual_secret_value(clean)


def test_a_secret_name_of_any_length_is_redacted():
    name = "MNEMONIC_" + "FOR_THE_COLD_WALLET_" * 6 + "X"
    for text in (f"{name}={HEX_VALUE}", f'{name}="word word word"'):
        out = sr.redact_text(text)
        assert out != text and _hex_absent(out)
        assert sr.second_pass(text) == "residual_env_secret"


def test_a_long_name_full_of_secret_words_is_scanned_in_linear_time():
    import time

    started = time.monotonic()
    sr.redact_text("key" * 100_000)
    sr.second_pass("key" * 100_000 + ": " + HEX_VALUE)
    # Quadratic rescanning from each word took minutes here.
    assert time.monotonic() - started < 10


def test_an_early_working_directory_is_never_dropped(tmp_path, no_git):
    home, out = make_layout(tmp_path)
    first = json.loads(claude_line("start"))
    first["cwd"] = "/x/.config/sops/age"
    later = []
    for i in range(20):
        line = json.loads(claude_line("moved"))
        line["cwd"] = f"/work/dir{i:02d}"
        later.append(json.dumps(line))
    write(
        home / ".claude" / "projects" / "proj" / "cwd00002-many.jsonl",
        [json.dumps(first), *later, claude_tool_use("Bash", {"command": "cat keys.txt"})],
    )
    report = sr.run([home], out)
    assert report["harnesses"]["claude"]["quarantine_kinds"] == {
        "credential_file_read": 1
    }


def test_too_many_working_directories_quarantine_rather_than_forget(
    tmp_path, no_git
):
    home, out = make_layout(tmp_path)
    lines = []
    for i in range(sr.MAX_BASES + 1):
        line = json.loads(claude_line("moved"))
        line["cwd"] = f"/work/dir{i:04d}"
        lines.append(json.dumps(line))
    write(home / ".claude" / "projects" / "proj" / "cwd00003-over.jsonl", lines)
    report = sr.run([home], out)
    assert report["harnesses"]["claude"]["quarantine_kinds"] == {
        "too_many_working_directories": 1
    }
    assert _copies(out) == []


def test_run_together_secret_names_are_redacted_end_to_end(tmp_path, no_git):
    home, out = make_layout(tmp_path)
    write(
        home / ".claude" / "projects" / "proj" / "names001-run.jsonl",
        [
            *benign_lines(),
            claude_tool_use("Deploy", {"env": {n: HEX_VALUE for n in _RUN_TOGETHER}}),
            claude_line(" ".join(f"{n}={HEX_VALUE}" for n in _RUN_TOGETHER)),
        ],
    )
    report = sr.run([home], out)
    assert report["harnesses"]["claude"]["redacted"] == 1
    assert _hex_absent(all_output_text(out))
