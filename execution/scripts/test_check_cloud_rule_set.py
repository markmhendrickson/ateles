"""The drift check and hash maintenance for the short cloud rule set. Offline: Neotoma is a stand-in."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import check_cloud_rule_set as check  # noqa: E402
from lib.daemon_runtime import cloud_rule_set as crs  # noqa: E402


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _rules(texts: dict[str, str]) -> list[dict]:
    return [{"name": f"rule_{i}", "source_policy_id": pid, "canonical_sha256": _sha(text)}
            for i, (pid, text) in enumerate(texts.items(), 1)]


A, B, C, D = (f"ent_{c * 24}" for c in "abcd")
RULES = _rules({A: "alpha", B: "beta", C: "gamma", D: "delta"})


def _fetch(snapshots):
    return lambda policy_id: snapshots.get(policy_id)


def test_each_state_is_reported():
    results = check.check(RULES, _fetch({
        A: {"status": "active", "rule": "alpha"},
        B: {"status": "active", "rule": "beta changed"},
        C: {"status": "retired", "rule": "gamma"},
    }))
    assert [r[2] for r in results] == ["ok", "drift", "retired", "missing"]


def test_a_provisional_policy_counts_as_live():
    assert check.check(RULES[:1], _fetch({A: {"status": "Provisional", "rule": "alpha"}}))[0][2] == "ok"


def test_a_policy_without_rule_text_is_drift_not_ok():
    assert check.check(RULES[:1], _fetch({A: {"status": "active"}}))[0][2] == "drift"


def test_the_check_is_red_when_a_rule_changes():
    changed = check.check(RULES[:1], _fetch({A: {"status": "active", "rule": "alpha!"}}))
    assert changed[0][2] != "ok"


def _ok_snapshots():
    return {pid: {"status": "active", "rule": t} for pid, t in zip((A, B, C, D), ("alpha", "beta", "gamma", "delta"))}


def test_main_exits_zero_one_and_two(monkeypatch, capsys):
    monkeypatch.setattr(crs, "load", lambda path=None: RULES)
    ok = _ok_snapshots()
    assert check.main([], fetch=_fetch(ok)) == 0
    assert check.main([], fetch=_fetch({**ok, B: {"status": "active", "rule": "x"}})) == 1

    def boom(_):
        raise RuntimeError("Neotoma answered HTTP 500")
    assert check.main([], fetch=boom) == 2
    monkeypatch.setattr(crs, "load", lambda path=None: (_ for _ in ()).throw(crs.CloudRuleSetError("empty")))
    assert check.main([], fetch=_fetch(ok)) == 2
    capsys.readouterr()


def test_a_not_ok_line_says_what_to_do_next_and_prints_no_rule_text(monkeypatch, capsys):
    monkeypatch.setattr(crs, "load", lambda path=None: RULES)
    check.main([], fetch=_fetch({A: {"status": "active", "rule": "SECRET alpha text changed"}}))
    out = capsys.readouterr().out
    assert "drift" in out and "re-condense the entry" in out and "missing" in out
    assert "SECRET" not in out


def test_no_credentials_is_a_failure_to_run_not_a_pass(monkeypatch, capsys):
    monkeypatch.delenv("NEOTOMA_BASE_URL", raising=False)
    monkeypatch.delenv("NEOTOMA_BEARER_TOKEN", raising=False)
    monkeypatch.setattr(crs, "load", lambda path=None: RULES)
    assert check.main([]) == 2
    assert "source ~/.config/neotoma/.env" in capsys.readouterr().err


def test_the_committed_set_records_a_canonical_hash_for_every_entry():
    for rule in crs.load():
        assert len(rule["canonical_sha256"]) == 64 and rule["canonical_sha256"] != "0" * 64


# ── transport: the bearer token must never reach output, nor leave over a redirect ──


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Opener:
    def __init__(self, result):
        self.result = result
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        if isinstance(self.result, Exception):
            raise self.result
        return _Response(self.result)


def _opener(monkeypatch, result):
    opener = _Opener(result)
    monkeypatch.setattr(check.urllib.request, "build_opener", lambda *handlers: opener)
    return opener


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://neotoma.example.test")
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "tok-SENTINEL-1234567890")


def test_fetch_policy_unwraps_a_nested_snapshot_and_keeps_the_token_out_of_the_url(env, monkeypatch):
    opener = _opener(monkeypatch, json.dumps({"snapshot": {"snapshot": {"status": "active", "rule": "r"}}}).encode())
    assert check.fetch_policy(A) == {"status": "active", "rule": "r"}
    assert opener.requests[0].full_url == f"https://neotoma.example.test/entities/{A}"
    assert "SENTINEL" not in opener.requests[0].full_url


def test_a_404_is_missing_and_other_http_errors_are_a_failure_to_run(env, monkeypatch):
    _opener(monkeypatch, urllib.error.HTTPError("u", 404, "nf", {}, None))
    assert check.fetch_policy(A) is None
    _opener(monkeypatch, urllib.error.HTTPError("u", 500, "err", {}, None))
    with pytest.raises(RuntimeError, match="HTTP 500"):
        check.fetch_policy(A)


@pytest.mark.parametrize("failure", [ValueError("Invalid header value b'Bearer tok-SENTINEL-1234567890'"),
                                     http.client.IncompleteRead(b"x"), urllib.error.URLError("down")])
def test_a_transport_failure_never_prints_the_token_and_exits_two(env, monkeypatch, capsys, failure):
    _opener(monkeypatch, failure)
    monkeypatch.setattr(crs, "load", lambda path=None: RULES)
    assert check.main([]) == 2
    captured = capsys.readouterr()
    assert "SENTINEL" not in captured.out + captured.err


def test_a_response_that_is_not_json_is_a_failure_to_run_not_drift(env, monkeypatch, capsys):
    _opener(monkeypatch, b"<html>proxy page</html>")
    monkeypatch.setattr(crs, "load", lambda path=None: RULES)
    assert check.main([]) == 2
    capsys.readouterr()


@pytest.mark.parametrize("token", ["tokSENTINEL\n", "tok SENTINEL", "tokSENTINEL\tx"])
def test_a_token_with_a_control_character_is_refused_before_any_request(monkeypatch, capsys, token):
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://neotoma.example.test")
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", token)
    opener = _opener(monkeypatch, b"{}")
    monkeypatch.setattr(crs, "load", lambda path=None: RULES)
    assert check.main([]) == 2
    assert not opener.requests
    captured = capsys.readouterr()
    assert "SENTINEL" not in captured.out + captured.err


def test_a_plain_http_base_url_is_refused_except_for_loopback(monkeypatch):
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "tok-SENTINEL-1234567890")
    monkeypatch.setenv("NEOTOMA_BASE_URL", "http://neotoma.example.test")
    with pytest.raises(RuntimeError, match="https"):
        check._target()
    monkeypatch.setenv("NEOTOMA_BASE_URL", "http://127.0.0.1:3080")
    assert check._target()[2] == "127.0.0.1"


def test_the_instance_host_is_printed_so_a_wrong_instance_is_visible(env, monkeypatch, capsys):
    monkeypatch.setattr(crs, "load", lambda path=None: RULES)
    monkeypatch.setattr(check, "fetch_policy", _fetch(_ok_snapshots()))
    assert check.main([], fetch=check.fetch_policy) == 0
    assert "instance: neotoma.example.test" in capsys.readouterr().out


def test_the_redirect_handler_refuses_every_redirect():
    assert check._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.test") is None


# ── hash maintenance ────────────────────────────────────────────────────────


def _file(tmp_path, texts=("alpha", "beta")):
    rules = []
    for i, text in enumerate(texts, 1):
        rule = {"source_policy_id": f"ent_{str(i) * 24}", "name": f"rule_{i}", "applies_when": "a job runs",
                "text": text, "entry_sha256": "0" * 64, "canonical_sha256": _sha(text)}
        rule["entry_sha256"] = crs.entry_hash(rule)
        rules.append(rule)
    path = tmp_path / "set.json"
    path.write_text(json.dumps({"version": 1, "rules": rules}))
    return path


def test_rehash_after_an_edit_makes_the_file_load_and_names_the_changed_entry(tmp_path):
    path = _file(tmp_path)
    data = json.loads(path.read_text())
    data["rules"][1]["text"] = "beta, reworded"
    path.write_text(json.dumps(data))
    with pytest.raises(crs.CloudRuleSetError, match="reviewed hash"):
        crs.load(path)
    assert check.rehash(path) == ["rule_2"]
    crs.load(path)
    assert check.rehash(path) == []


def test_accept_canonical_records_the_live_hash_for_the_named_entry_only(tmp_path):
    path = _file(tmp_path)
    live = {"ent_" + "1" * 24: {"status": "active", "rule": "alpha v2"}}
    assert check.rehash(path, accept=["rule_1"], fetch=_fetch(live)) == ["rule_1"]
    rules = {r["name"]: r for r in crs.load(path)}
    assert rules["rule_1"]["canonical_sha256"] == _sha("alpha v2")
    assert rules["rule_2"]["canonical_sha256"] == _sha("beta")


@pytest.mark.parametrize("name,snapshot", [("nope", {"status": "active", "rule": "x"}),
                                           ("rule_1", None), ("rule_1", {"status": "retired", "rule": "x"}),
                                           ("rule_1", {"status": "active"})])
def test_accept_canonical_refuses_and_changes_nothing_for_a_bad_name_or_a_policy_not_live(tmp_path, name, snapshot):
    path = _file(tmp_path)
    before = path.read_text()
    with pytest.raises(RuntimeError):
        check.rehash(path, accept=[name], fetch=lambda _pid: snapshot)
    assert path.read_text() == before


def test_a_rewrite_that_would_not_load_leaves_the_file_alone(tmp_path):
    path = _file(tmp_path)
    data = json.loads(path.read_text())
    data["rules"][0]["applies_when"] = "two\nlines"
    path.write_text(json.dumps(data))
    before = path.read_text()
    with pytest.raises(crs.CloudRuleSetError):
        check.rehash(path)
    assert path.read_text() == before and not (tmp_path / "set.json.new").exists()


def test_main_runs_rehash_and_accept_canonical(tmp_path, capsys):
    path = _file(tmp_path)
    assert check.main(["--rehash"], path=path) == 0
    assert check.main(["--accept-canonical"], path=path) == 2
    assert check.main(["--bogus"], path=path) == 2
    live = {"ent_" + "2" * 24: {"status": "active", "rule": "beta v2"}}
    assert check.main(["--accept-canonical", "rule_2"], fetch=_fetch(live), path=path) == 0
    capsys.readouterr()
