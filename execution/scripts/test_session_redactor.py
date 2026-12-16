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
import io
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


def make_layout(tmp_path: Path) -> Path:
    """A fake home with one folder per harness."""
    home = tmp_path / "home"
    (home / ".claude" / "projects" / "proj").mkdir(parents=True)
    (home / ".cursor" / "projects" / "proj" / "agent-transcripts" / "a1").mkdir(
        parents=True
    )
    (home / ".codex" / "sessions").mkdir(parents=True)
    return home


def write(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def snapshot(root: Path) -> list[tuple]:
    """Every entry under ``root``: name, mode, size and mtime, links unfollowed."""
    entries = []
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        entries.append(
            (path.relative_to(root).as_posix(), st.st_mode, st.st_size, st.st_mtime_ns)
        )
    return entries


def run_unchanged(root: Path, inputs: list[Path], **kwargs) -> dict:
    """``sr.run``, asserting that it left everything under ``root`` as it was."""
    before = snapshot(root)
    report = sr.run(inputs, **kwargs)
    assert snapshot(root) == before
    return report


def leaked(text: str) -> list[str]:
    """Names of canaries present in ``text`` (case-insensitive for the word)."""
    lowered = text.lower()
    return sorted(
        name
        for name, value in CANARIES.items()
        if value in text or value.lower() in lowered
    ) + (["CANARY"] if "canary" in lowered else [])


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


def test_slipped_secret_quarantines_whole_session_and_writes_nothing(tmp_path, capsys):
    home = make_layout(tmp_path)
    session = write(
        home / ".claude" / "projects" / "proj" / "11111111-aaaa.jsonl",
        [*benign_lines(), claude_line(f"output: {slipped_secret()}")],
    )
    report = run_unchanged(tmp_path, [home])
    bucket = report["harnesses"]["claude"]
    assert (bucket["quarantined"], bucket["passed"]) == (1, 0)
    assert bucket["quarantine_kinds"] == {"high_entropy": 1}
    entry = report["quarantined_sessions"][0]
    assert set(entry) == {"harness", "session_id", "kind"}
    assert entry["session_id"].startswith("11111111-aaaa-")
    assert leaked(json.dumps(report) + capsys.readouterr().out) == []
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
def test_credential_file_read_quarantines(tmp_path, line):
    home = make_layout(tmp_path)
    write(
        home / ".codex" / "sessions" / "rollout-2026-12-16-abcdef12.jsonl",
        [*benign_lines(), line],
    )
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["codex"]["quarantine_kinds"] == {
        "credential_file_read": 1
    }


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


def test_unparsable_session_is_quarantined(tmp_path):
    home = make_layout(tmp_path)
    write(
        home / ".claude" / "projects" / "proj" / "garbage-0001.jsonl",
        ["{not json", "also not {"],
    )
    report = run_unchanged(tmp_path, [home])
    bucket = report["harnesses"]["claude"]
    assert bucket["quarantine_kinds"] == {"unparsable": 1}
    assert bucket["lines_unparsable"] == 2


def test_malformed_lines_are_counted_not_fatal(tmp_path):
    home = make_layout(tmp_path)
    write(
        home / ".claude" / "projects" / "proj" / "mixed-0001.jsonl",
        [
            *benign_lines(),
            '{"truncated": "line with ' + CANARIES["github_token"],
            claude_line(secret_text()),
        ],
    )
    write(home / ".claude" / "projects" / "proj" / "clean-0002.jsonl", benign_lines())
    report = run_unchanged(tmp_path, [home])
    bucket = report["harnesses"]["claude"]
    assert (bucket["sessions_seen"], bucket["passed"], bucket["quarantined"]) == (
        2,
        2,
        0,
    )
    assert bucket["lines_unparsable"] == 1
    assert bucket["lines"] == 2 * len(benign_lines()) + 2
    assert leaked(json.dumps(report)) == []


# ---------------------------------------------------------------------------
# A whole run.
# ---------------------------------------------------------------------------


def test_run_counts_each_harness_and_leaves_originals_untouched(tmp_path, capsys):
    home = make_layout(tmp_path)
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
    report = run_unchanged(tmp_path, [home])
    for name in ("claude", "cursor", "codex"):
        bucket = report["harnesses"][name]
        assert (bucket["sessions_seen"], bucket["passed"], bucket["quarantined"]) == (
            1,
            1,
            0,
        ), name
        assert bucket["bytes_in"] > 0
        assert bucket["redactions_by_kind"]["github_token"] >= 1, name
    assert {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in sessions} == before
    # No copy and no harness folder: run_unchanged saw nothing written.
    text = json.dumps(report)
    assert leaked(text + capsys.readouterr().out) == []
    assert str(tmp_path) not in text and "proj" not in text


def test_sample_processes_only_n_sessions(tmp_path):
    home = make_layout(tmp_path)
    for i in range(5):
        write(
            home / ".claude" / "projects" / "proj" / f"sess{i:04d}-sample.jsonl",
            benign_lines(),
        )
    report = run_unchanged(tmp_path, [home], sample=2, seed=7)
    assert report["harnesses"]["claude"]["sessions_seen"] == 2
    assert report["harnesses"]["claude"]["passed"] == 2


def test_zst_without_any_decompressor_is_skipped_and_announced(tmp_path, monkeypatch):
    home = make_layout(tmp_path)
    (
        home / ".codex" / "sessions" / "rollout-2026-12-16-dddd4444.jsonl.zst"
    ).write_bytes(b"\x28\xb5\x2f\xfd")
    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "zstandard", None)
    monkeypatch.setattr(sr.shutil, "which", lambda name: None)
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["codex"]["skip_kinds"] == {"zstd_unavailable": 1}
    assert any(n.startswith("zstd_unavailable") for n in report["notices"])


def test_zst_streams_through_the_zstd_binary_with_an_argument_list(
    tmp_path, monkeypatch
):
    home = make_layout(tmp_path)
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
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["codex"]["passed"] == 1
    assert report["harnesses"]["codex"]["redactions_by_kind"]["github_token"] >= 1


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
        "sys.exit(session_redactor.main([sys.argv[2]]))"
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            code,
            str(SCRIPT.parent),
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=60,
        check=False,
    )
    assert result.returncode == 2
    assert "network module loaded" in result.stderr
    assert result.stdout == ""


def test_cli_prints_the_counts_report_as_json_only(tmp_path):
    home = make_layout(tmp_path)
    write(
        home / ".claude" / "projects" / "proj" / "ffff6666-cli.jsonl",
        [*benign_lines(), claude_line(secret_text())],
    )
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), str(home)],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=120,
        check=False,
    )
    assert result.returncode == 0
    report = json.loads(result.stdout)
    bucket = report["harnesses"]["claude"]
    assert (bucket["sessions_seen"], bucket["passed"], bucket["quarantined"]) == (
        1,
        1,
        0,
    )
    assert bucket["redactions_by_kind"]["github_token"] >= 1
    assert leaked(result.stdout + result.stderr) == []
    assert str(tmp_path) not in result.stdout + result.stderr
    assert "proj" not in result.stdout + result.stderr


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
    home = make_layout(tmp_path)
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
        "r = sr.run([sr.Path(sys.argv[2])]); "
        "b = r['harnesses']['claude']; "
        + _PEAK_RSS
        + "print(b['passed'], b['bytes_in'], peak)"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(SCRIPT.parent), str(home)],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=280,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-300:]
    passed, bytes_in, peak = (int(x) for x in result.stdout.split())
    assert passed == 1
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


def test_secret_held_as_a_structured_key_value_is_redacted(tmp_path):
    home = make_layout(tmp_path)
    secret = CANARIES["env_secret"]
    write(
        home / ".claude" / "projects" / "proj" / "kv000001-struct.jsonl",
        [
            *benign_lines(),
            claude_tool_use("Deploy", {"env": {"DB_PASSWORD": secret, "region": "eu"}}),
        ],
    )
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["claude"]["passed"] == 1
    assert report["harnesses"]["claude"]["redactions_by_kind"]["env_secret"] == 1
    assert leaked(json.dumps(report)) == []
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


def test_zstd_failure_keeps_the_real_quarantine_reason(tmp_path, monkeypatch):
    home = make_layout(tmp_path)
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
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["codex"]["quarantine_kinds"] == {
        "credential_file_read": 1,
        "unparsable": 1,
    }


def test_zstandard_reader_without_readline_is_buffered(tmp_path, monkeypatch):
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
    home = make_layout(tmp_path)
    write(
        home / ".codex" / "sessions" / "rollout-2026-12-16-bbbb0001.jsonl.zst",
        [claude_line(secret_text())],
    )
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["codex"]["passed"] == 1
    assert report["harnesses"]["codex"]["redactions_by_kind"]["github_token"] >= 1


# ---------------------------------------------------------------------------
# Counts only: a run writes nothing at all.
# ---------------------------------------------------------------------------


def _claude_session(home: Path, name: str = "rerun001-copy.jsonl") -> Path:
    return write(home / ".claude" / "projects" / "proj" / name, benign_lines())


def _append(path: Path, line: str) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def test_a_run_opens_nothing_for_writing_and_makes_no_folder(tmp_path, monkeypatch):
    """Every write-mode open and every folder made during a run, recorded."""
    home = make_layout(tmp_path)
    session = _claude_session(home)
    _append(session, claude_line(secret_text()))
    _append(session, claude_tool_use("Deploy", {"env": {"DB_PASSWORD": 4321}}))
    opened: list[str] = []
    made: list[str] = []
    real_os_open, real_open = os.open, open

    def os_open(path, flags, *args, **kwargs):
        if flags & _WRITE_FLAGS:
            opened.append(os.fspath(path))
        return real_os_open(path, flags, *args, **kwargs)

    def py_open(file, mode="r", *args, **kwargs):
        if any(c in mode for c in "wax+"):
            opened.append("<fd>" if isinstance(file, int) else os.fspath(file))
        return real_open(file, mode, *args, **kwargs)

    def record(name):
        def make(path, *args, **kwargs):
            made.append(name)
            raise AssertionError("a run made a folder")

        return make

    monkeypatch.setattr(sr.os, "open", os_open)
    monkeypatch.setattr(sr.os, "mkdir", record("mkdir"))
    monkeypatch.setattr(sr.os, "makedirs", record("makedirs"))
    monkeypatch.setattr(Path, "mkdir", record("Path.mkdir"))
    monkeypatch.setattr("builtins.open", py_open)
    monkeypatch.setattr(io, "open", py_open)
    report = sr.run([home])
    monkeypatch.undo()
    bucket = report["harnesses"]["claude"]
    assert bucket["passed"] == 1
    # The secrets were found and counted, in memory ...
    assert bucket["redactions_by_kind"]["github_token"] >= 1
    assert bucket["redactions_by_kind"]["env_secret"] >= 2
    # ... and nothing was opened for writing or created.
    assert opened == [] and made == []
    assert leaked(json.dumps(report)) == []


@pytest.mark.parametrize(
    "spoil",
    ["slipped_secret", "credential_read", "unparsable", "error"],
)
def test_a_non_passing_session_is_counted_and_nothing_is_written(
    tmp_path, monkeypatch, spoil
):
    home = make_layout(tmp_path)
    session = _claude_session(home)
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
    report = run_unchanged(tmp_path, [home])
    bucket = report["harnesses"]["claude"]
    assert (bucket["passed"], bucket["quarantined"]) == (0, 1)


def test_an_interrupted_run_leaves_the_filesystem_unchanged(tmp_path, monkeypatch):
    home = make_layout(tmp_path)
    _claude_session(home)
    before = snapshot(tmp_path)

    def interrupt(obj, counts):
        raise KeyboardInterrupt

    monkeypatch.setattr(sr, "_walk_redact", interrupt)
    with pytest.raises(KeyboardInterrupt):
        sr.run([home])
    assert snapshot(tmp_path) == before


def test_skipped_session_is_counted(tmp_path, monkeypatch):
    home = make_layout(tmp_path)
    monkeypatch.setitem(sys.modules, "compression", None)
    monkeypatch.setitem(sys.modules, "zstandard", None)
    monkeypatch.setattr(sr.shutil, "which", lambda name: None)
    write(
        home / ".codex" / "sessions" / "rollout-2026-12-16-ffff0001.jsonl.zst",
        benign_lines(),
    )
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["codex"]["skip_kinds"] == {"zstd_unavailable": 1}


def test_the_cli_leaves_the_filesystem_unchanged(tmp_path):
    """The whole command, in a child with its own home and working directory."""
    home = make_layout(tmp_path)
    session = _claude_session(home)
    _append(session, claude_line(secret_text()))
    other = _claude_session(home, "rerun002-slip.jsonl")
    _append(other, claude_line(f"output: {slipped_secret()}"))
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    env = {**_child_env(), "HOME": str(fake_home), "TMPDIR": str(workdir)}
    before = snapshot(tmp_path)
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), str(home)],
        capture_output=True,
        text=True,
        env=env,
        cwd=workdir,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-300:]
    assert snapshot(tmp_path) == before
    bucket = json.loads(result.stdout)["harnesses"]["claude"]
    assert (bucket["passed"], bucket["quarantined"]) == (1, 1)


@pytest.mark.parametrize("option", ["--output", "--counts-only", "--write"])
def test_the_cli_has_no_output_or_copy_options(tmp_path, option):
    with pytest.raises(SystemExit):
        sr.main([str(tmp_path), option, str(tmp_path / "o")])
    assert not (tmp_path / "o").exists()


# ---------------------------------------------------------------------------
# Values loaded from another file, and credential paths in every alias form.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        '"~/.netrc"',
        "{'~/.netrc'}",
        "{'~/.netrc': 1}",
        "None",
        "3",
        "[]",
        "()",
        "['']",
        "['~/.netrc', '']",
        "['~/.netrc', 3]",
        "[['~/.netrc']]",
        "b'~/.netrc'",
    ],
    ids=[
        "bare-string",
        "set",
        "dict",
        "none",
        "int",
        "empty-list",
        "empty-tuple",
        "empty-string-item",
        "one-empty-item",
        "non-string-item",
        "nested-list",
        "bytes",
    ],
)
def test_a_malformed_credential_path_list_refuses_to_run(tmp_path, value):
    guard = tmp_path / "guard.py"
    guard.write_text(f"CREDENTIAL_PATH_GLOBS = {value}\n", encoding="utf-8")
    with pytest.raises(sr.RedactorError, match="malformed"):
        sr.load_credential_globs(guard)


@pytest.mark.parametrize("value", ["['~/.netrc', '*.env']", "('~/.netrc', '*.env')"])
def test_a_list_or_tuple_of_credential_paths_is_accepted(tmp_path, value):
    guard = tmp_path / "guard.py"
    guard.write_text(f"CREDENTIAL_PATH_GLOBS = {value}\n", encoding="utf-8")
    assert sr.load_credential_globs(guard) == ("~/.netrc", "*.env")


def test_the_cli_refuses_when_the_credential_path_list_is_a_bare_string(
    tmp_path, monkeypatch
):
    home = make_layout(tmp_path)
    _claude_session(home)
    guard = tmp_path / "guard.py"
    guard.write_text('CREDENTIAL_PATH_GLOBS = "~/.netrc"\n', encoding="utf-8")
    monkeypatch.setattr(sr.load_credential_globs, "__defaults__", (guard,))
    monkeypatch.setattr(sr, "network_modules_loaded", list)  # conftest loads one
    before = snapshot(tmp_path)
    assert sr.main([str(home)]) == 2
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize(
    "value",
    ['".example"', '"."', "('.',)", "('.example', 'sample')", "{'.example'}", "None"],
    ids=["bare-string", "bare-dot", "lone-dot", "no-leading-dot", "set", "none"],
)
def test_a_malformed_template_suffix_list_exempts_nothing(tmp_path, value):
    source = tmp_path / "templates.py"
    source.write_text(f"PLACEHOLDER_TEMPLATE_SUFFIXES = {value}\n", encoding="utf-8")
    assert sr.load_template_suffixes(source) == ()


def _matcher() -> sr.CredentialMatcher:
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


# Each enters a directory that is not itself a credential path, so the read is
# a credential read only if the directory change is followed. The forms are
# those credential_read_guard._track_directory_change judges.
_DIRECTORY_CHANGES = [
    "pushd ~/.config/sops && cat age/keys.txt",
    "pushd ~/.config >/dev/null; cat neotoma/backup.bak",
    "cd ~/.config/sops && cat age/keys.txt",
    "cd -P ~/.config/sops && cat age/keys.txt",
    "pushd -- ~/.config/sops; cat age/keys.txt",
    'cd "$HOME/.config/sops" && cat age/keys.txt',
    "bash -lc 'pushd ~/.config/sops && cat age/keys.txt'",
    'sh -c "cd ~/.config/sops; cat age/keys.txt"',
    "(pushd ~/.config/sops; cat age/keys.txt)",
    "{ pushd ~/.config/sops; cat age/keys.txt; }",
    "if true; then pushd ~/.config/sops; fi\ncat age/keys.txt",
    "cat age/keys.txt; pushd ~/.config/sops",  # order is not tracked, as in the guard
    # A redirection before the directory is not the directory.
    "cd 2>/dev/null ~/.config/sops && cat age/keys.txt",
    "cd 2> /dev/null ~/.config/sops && cat age/keys.txt",
    "pushd >/dev/null ~/.config/sops; cat age/keys.txt",
    "cd>/dev/null ~/.config/sops; cat age/keys.txt",
    "pushd 2>&1 ~/.config/sops; cat age/keys.txt",
    "pushd &>/dev/null ~/.config/sops; cat age/keys.txt",
]


@pytest.mark.parametrize("command", _DIRECTORY_CHANGES)
def test_a_relative_read_after_a_directory_change_is_a_credential_read(
    tmp_path, monkeypatch, command
):
    home = tmp_path / "h"
    (home / ".config" / "sops" / "age").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    matcher = _matcher()
    assert matcher.reads_credential(
        json.loads(claude_tool_use("Bash", {"command": command}))
    )
    assert matcher.reads_credential(json.loads(codex_call(["bash", "-lc", command])))
    # The same read from a directory that holds no credentials is not one.
    harmless = command.replace("~/.config/sops", "/tmp/work").replace(
        "~/.config", "/tmp/work"
    )
    harmless = harmless.replace("$HOME/.config/sops", "/tmp/work")
    assert not matcher.reads_credential(
        json.loads(claude_tool_use("Bash", {"command": harmless}))
    )


def test_a_pushd_only_session_is_quarantined_end_to_end(tmp_path, monkeypatch):
    """Both a well-formed call and a truncated (unparsable) one."""
    fake = tmp_path / "h"
    (fake / ".config" / "sops").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake))
    home = make_layout(tmp_path)
    command = "pushd ~/.config/sops && cat age/keys.txt"
    whole = claude_tool_use("Bash", {"command": command})
    write(home / ".claude" / "projects" / "proj" / "pushd001-whole.jsonl", [whole])
    write(
        home / ".claude" / "projects" / "proj" / "pushd002-cut.jsonl",
        [*benign_lines(), whole[: whole.index(command) + len(command)]],
    )
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["claude"]["quarantine_kinds"] == {
        "credential_file_read": 1,
        "credential_path_unparsable_line": 1,
    }


@pytest.mark.parametrize(
    ("text", "entered"),
    [
        ("pushd /srv/a", ["/srv/a"]),
        ("cd /srv/a", ["/srv/a"]),
        ("cd -L /srv/a", ["/srv/a"]),
        ("cd", ["~"]),
        ("cd && ls", ["~"]),
        ("cd; ls", ["~"]),
        ("cd 2>/dev/null /srv/a", ["/srv/a"]),
        ("cd > /dev/null", ["~"]),
        ("pushd /srv/a 2>&1", ["/srv/a"]),
        ("popd", []),
        ("cd -", []),
        ("pushd", []),
        ("pushd +1", []),
        ("pushd -n", []),
        ("cd `pwd`/x", []),
        ("abcd /srv/a", []),
        ("echo pushdx /srv/a", []),
        ("git log --format=%cd /srv/a", []),
    ],
)
def test_directory_changes_enter_what_the_guard_says_they_enter(
    tmp_path, monkeypatch, text, entered
):
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    matcher = _matcher()
    base = "/w"
    expected = {base}
    for target in entered:
        expected.update(matcher._absolute_bases(target, (base,)))
    assert matcher._text_bases(text, {base}) == expected


def test_a_chain_of_relative_directory_changes_quarantines_rather_than_grow(
    tmp_path,
):
    """Each relative change doubles the directories; past the cap the session
    is quarantined, quickly, and none is dropped."""
    home = make_layout(tmp_path)
    command = " && ".join(f"cd d{i}" for i in range(40)) + " && ls"
    write(
        home / ".claude" / "projects" / "proj" / "chain001-cd.jsonl",
        [claude_tool_use("Bash", {"command": command})],
    )
    write(
        home / ".claude" / "projects" / "proj" / "chain002-cut.jsonl",
        [*benign_lines(), claude_tool_use("Bash", {"command": command})[:-3]],
    )
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["claude"]["quarantine_kinds"] == {
        "too_many_working_directories": 2
    }
    assert report["harnesses"]["claude"]["wall_time_s"] < 5
    # A short chain stays under the cap and is judged as usual.
    short = " && ".join(f"cd d{i}" for i in range(4)) + " && ls"
    assert not _matcher().reads_credential(
        json.loads(claude_tool_use("Bash", {"command": short}))
    )


def test_session_cwd_makes_a_later_bare_read_a_credential_read(tmp_path):
    home = make_layout(tmp_path)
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
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["claude"]["quarantine_kinds"] == {
        "credential_file_read": 1
    }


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
def test_malformed_tool_call_naming_a_credential_quarantines(tmp_path, broken):
    home = make_layout(tmp_path)
    path = home / ".claude" / "projects" / "proj" / "broken01-tool.jsonl"
    good = "\n".join(benign_lines()).encode() + b"\n"
    path.write_bytes(good + broken + b"\n" + good)
    report = run_unchanged(tmp_path, [home])
    bucket = report["harnesses"]["claude"]
    assert bucket["lines_unparsable"] == 1
    assert bucket["quarantine_kinds"] == {"credential_path_unparsable_line": 1}


def test_an_early_working_directory_is_never_dropped(tmp_path):
    home = make_layout(tmp_path)
    first = json.loads(claude_line("start"))
    first["cwd"] = "/x/.config/sops/age"
    later = []
    for i in range(20):
        line = json.loads(claude_line("moved"))
        line["cwd"] = f"/work/dir{i:02d}"
        later.append(json.dumps(line))
    write(
        home / ".claude" / "projects" / "proj" / "cwd00002-many.jsonl",
        [
            json.dumps(first),
            *later,
            claude_tool_use("Bash", {"command": "cat keys.txt"}),
        ],
    )
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["claude"]["quarantine_kinds"] == {
        "credential_file_read": 1
    }


def test_too_many_working_directories_quarantine_rather_than_forget(tmp_path):
    home = make_layout(tmp_path)
    lines = []
    for i in range(sr.MAX_BASES + 1):
        line = json.loads(claude_line("moved"))
        line["cwd"] = f"/work/dir{i:04d}"
        lines.append(json.dumps(line))
    write(home / ".claude" / "projects" / "proj" / "cwd00003-over.jsonl", lines)
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["claude"]["quarantine_kinds"] == {
        "too_many_working_directories": 1
    }


# ---------------------------------------------------------------------------
# Secret names: anywhere in a longer name, and any non-empty value.
# ---------------------------------------------------------------------------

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


def test_run_together_secret_names_are_counted_end_to_end(tmp_path):
    home = make_layout(tmp_path)
    write(
        home / ".claude" / "projects" / "proj" / "names001-run.jsonl",
        [
            *benign_lines(),
            claude_tool_use("Deploy", {"env": {n: HEX_VALUE for n in _RUN_TOGETHER}}),
            claude_line(" ".join(f"{n}={HEX_VALUE}" for n in _RUN_TOGETHER)),
        ],
    )
    report = run_unchanged(tmp_path, [home])
    bucket = report["harnesses"]["claude"]
    assert bucket["passed"] == 1
    assert bucket["redactions_by_kind"]["env_secret"] == 2 * len(_RUN_TOGETHER)
    assert _hex_absent(json.dumps(report))


# Short values, numbers included: the name, not the value, says it is a secret.
_SHORT_VALUES = ["x", "ab", "abc", 7, 0, -3, 1.5, 10**20]


@pytest.mark.parametrize("value", _SHORT_VALUES, ids=[repr(v) for v in _SHORT_VALUES])
def test_any_non_empty_value_under_a_secret_name_counts_when_structured(value):
    raw = {"env": {"DB" + "_PASSWORD": value, "region": "eu"}}
    counts = sr.Counter()
    clean = sr._walk_redact(raw, counts)
    assert counts["env_secret"] == 1
    assert sr.MARKER_RE.fullmatch(clean["env"]["DB_PASSWORD"])
    assert clean["env"]["region"] == "eu"
    assert sr._residual_secret_value(raw)
    assert not sr._residual_secret_value(clean)


_NOT_SECRETS = [True, False, None, ""]


@pytest.mark.parametrize("value", _NOT_SECRETS, ids=[repr(v) for v in _NOT_SECRETS])
def test_booleans_null_and_empty_under_a_secret_name_are_not_counted(value):
    raw = {"env": {"use" + "_token": value}}
    counts = sr.Counter()
    assert sr._walk_redact(raw, counts) == raw
    assert counts["env_secret"] == 0
    assert not sr._residual_secret_value(raw)


_SHORT_TEXT = [
    "DB" + "_PASSWORD=x",
    "api" + "Key: 7",
    "TOKEN" + '="ab"',
    "export SECRET" + "='z'",
    '{"api' + '_key": 12}',
    '{"api' + '_key": "q"}',
    "token" + "=0",
    "PASSWORD" + "=truex",
    "key" + "=-1.5",
]


@pytest.mark.parametrize("text", _SHORT_TEXT, ids=range(len(_SHORT_TEXT)))
def test_any_non_empty_value_under_a_secret_name_counts_in_text(text):
    counts = sr.Counter()
    out = sr.redact_text(text, counts)
    assert counts["env_secret"] == 1
    assert sr.MARKER_RE.search(out)
    assert sr.second_pass(out) is None
    # Left unredacted, pass two quarantines it.
    assert sr.second_pass(text) == "residual_env_secret"


_LITERAL_TEXT = [
    "PASSWORD" + "=true",
    "password" + ": null",
    '{"api' + '_key": false}',
    '{"api' + '_key": ""}',
    "token" + "=None",
    "SECRET" + "=False",
    '{"use' + '_token": true, "n": 1}',
]


@pytest.mark.parametrize("text", _LITERAL_TEXT, ids=range(len(_LITERAL_TEXT)))
def test_booleans_null_and_empty_under_a_secret_name_are_not_counted_in_text(text):
    counts = sr.Counter()
    assert sr.redact_text(text, counts) == text
    assert counts["env_secret"] == 0
    assert sr.second_pass(text) is None


def test_short_and_numeric_secrets_are_counted_end_to_end(tmp_path):
    home = make_layout(tmp_path)
    write(
        home / ".claude" / "projects" / "proj" / "short001-values.jsonl",
        [
            *benign_lines(),
            claude_tool_use(
                "Deploy",
                {
                    "env": {
                        "DB" + "_PASSWORD": 4321,
                        "API" + "_KEY": "ab",
                        "DEBUG": True,
                    }
                },
            ),
            claude_line("then ran with TOKEN" + "=q and use_token" + "=false"),
        ],
    )
    report = run_unchanged(tmp_path, [home])
    bucket = report["harnesses"]["claude"]
    assert (bucket["passed"], bucket["quarantined"]) == (1, 0)
    assert bucket["redactions_by_kind"]["env_secret"] == 3


# ---------------------------------------------------------------------------
# Pre-PR self-review: seed phrase after a name, Codex local shell calls,
# lists and objects under a secret name.
# ---------------------------------------------------------------------------

_TWELVE_WORDS = " ".join(
    ["canary", "ability", "able", "about", "above", "absent"]
    + ["absorb", "abstract", "absurd", "abuse", "access", "accident"]
)


@pytest.mark.parametrize("lead", ["seed: ", "mnemonic=", "recovery phrase: "])
def test_a_seed_phrase_after_a_secret_name_is_redacted_whole(lead):
    counts = sr.Counter()
    out = sr.redact_text(lead + _TWELVE_WORDS, counts)
    assert counts["seed_phrase"] == 1
    assert "canary" not in out and "accident" not in out
    assert sr.second_pass(out) is None


def test_a_codex_local_shell_call_reading_a_credential_quarantines(tmp_path):
    home = make_layout(tmp_path)
    call = {
        "type": "response_item",
        "payload": {
            "type": "local_shell_call",
            "call_id": "c1",
            "action": {"type": "exec", "command": ["bash", "-lc", "cat ~/.netrc"]},
        },
    }
    write(
        home / ".codex" / "sessions" / "rollout-2026-12-16-aaaa0003.jsonl",
        [*benign_lines(), json.dumps(call)],
    )
    report = run_unchanged(tmp_path, [home])
    assert report["harnesses"]["codex"]["quarantine_kinds"] == {
        "credential_file_read": 1
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (["abc123x"], 1),
        (["a", 7], 2),
        ({"primary": "q"}, 1),
        ([{"v": 5}, "w"], 2),
        ([True, "z"], 1),
    ],
    ids=["list", "mixed-list", "object", "nested", "bool-and-string"],
)
def test_every_value_in_a_list_or_object_under_a_secret_name_counts(value, expected):
    raw = {"env": {"api" + "_keys": value}}
    counts = sr.Counter()
    clean = sr._walk_redact(raw, counts)
    assert counts["env_secret"] == expected
    assert sr._residual_secret_value(raw)
    assert not sr._residual_secret_value(clean)


def test_only_booleans_and_null_in_a_list_under_a_secret_name_are_not_counted():
    raw = {"env": {"api" + "_keys": [True, None, "", []]}}
    counts = sr.Counter()
    assert sr._walk_redact(raw, counts) == raw
    assert counts["env_secret"] == 0
    assert not sr._residual_secret_value(raw)
