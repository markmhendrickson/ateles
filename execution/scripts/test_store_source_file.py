"""Tests for store_source_file.py, with the signer and the transport faked.

Nothing here reads a real key or reaches a server: ``agent_identity`` and
``signed_request`` are replaced, and every other HTTP path is made to fail loudly
so a fallback transport would show up as a test failure.
"""

from __future__ import annotations

import base64
import hashlib
import os
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import store_source_file as ssf  # noqa: E402
from lib.daemon_runtime import neotoma_signed as ns  # noqa: E402

PDF = b"%PDF-1.4 synthetic test document body\n"
OK_RESPONSE = {
    "source_id": "src_abc123",
    "entities": [{"entity_id": "ent_one"}, {"entity_id": "ent_two"}],
}


@pytest.fixture
def calls(monkeypatch):
    """Fake signer and transport; record every signed request."""
    recorded = []

    def identity(agent_name, *, sub=None, keys_dir=None):
        return {"key": "/fake/filer.jwk.json", "sub": sub, "kid": "kid-1"} \
            if agent_name == "filer" else None

    def signed_request(method, url, body=None, agent_name="", timeout=20, **kw):
        recorded.append({"method": method, "url": url, "body": body, "agent_name": agent_name,
                         "sub": kw.get("sub"), "env": dict(os.environ)})
        return 200, OK_RESPONSE

    def no_other_transport(*a, **k):
        raise AssertionError("a transport other than signed_request was used")

    monkeypatch.setattr(ns, "agent_identity", identity)
    monkeypatch.setattr(ns, "signed_request", signed_request)
    monkeypatch.setattr(ns.httpx, "request", no_other_transport)
    monkeypatch.setattr(ns.httpx, "post", no_other_transport)
    monkeypatch.setattr("urllib.request.urlopen", no_other_transport)
    monkeypatch.setenv("NEOTOMA_BASE_URL", "https://neotoma.example.test")
    monkeypatch.setenv("NEOTOMA_BEARER_TOKEN", "bearer-must-not-travel")
    monkeypatch.setenv("NEOTOMA_AAUTH_SUB", "someone-else@ateles-swarm")
    return recorded


def _write(tmp_path, name, content=PDF):
    path = tmp_path / name
    path.write_bytes(content)
    return path


# Red without the fix: with a bearer fallback in place of the hard stop, the
# no-key case returned 0 and recorded a request; here it must send nothing.
def test_refuses_when_filer_has_no_key(tmp_path, calls, monkeypatch, capsys):
    monkeypatch.setattr(ns, "agent_identity", lambda *a, **k: None)
    rc = ssf.main([str(_write(tmp_path, "doc.pdf"))])
    err = capsys.readouterr().err
    assert rc == ssf.EXIT_CANNOT_SIGN
    assert calls == []
    assert "cannot sign as filer@ateles-swarm" in err
    assert "no other identity" in err


# Red without the fix: catching the signing error and retrying with the bearer
# made a second request (or returned 0); here exactly one signed attempt is made.
def test_signing_failure_does_not_fall_back(tmp_path, calls, monkeypatch, capsys):
    def failing(method, url, body=None, agent_name="", timeout=20, **kw):
        calls.append(agent_name)
        raise ns.SignedRequestError("detail that must not be printed /secret/path", "no_key",
                                    response_received=False)

    monkeypatch.setattr(ns, "signed_request", failing)
    rc = ssf.main([str(_write(tmp_path, "doc.pdf"))])
    err = capsys.readouterr().err
    assert rc == ssf.EXIT_CANNOT_SIGN
    assert calls == ["filer"]
    assert "(no_key)" in err and "nothing was sent" in err
    assert "/secret/path" not in err


# Red without the fix: the signer hands its environment to the helper, so with no
# withholding the bearer token was present in the recorded environment, and an
# ambient NEOTOMA_AAUTH_SUB chose the subject when sub was not passed explicitly.
def test_signs_as_filer_with_no_bearer_in_environment(tmp_path, calls):
    rc = ssf.main([str(_write(tmp_path, "doc.pdf"))])
    assert rc == 0
    (call,) = calls
    assert call["agent_name"] == "filer"
    assert call["sub"] == "filer@ateles-swarm"
    assert call["method"] == "POST"
    assert call["url"] == "https://neotoma.example.test/store"
    assert "NEOTOMA_BEARER_TOKEN" not in call["env"]
    assert not any("TOKEN" in name.upper() for name in call["env"])
    # The withheld variables come back once the call is over.
    assert os.environ["NEOTOMA_BEARER_TOKEN"] == "bearer-must-not-travel"


def test_body_is_base64_file_content_with_mime_type(tmp_path, calls):
    ssf.main([str(_write(tmp_path, "scan.JPG", b"\xff\xd8\xff synthetic")), "--idempotency-key",
              "k-1"])
    body = calls[0]["body"]
    assert set(body) == {"file_content", "mime_type", "idempotency_key"}
    assert base64.b64decode(body["file_content"]) == b"\xff\xd8\xff synthetic"
    assert body["mime_type"] == "image/jpeg"
    assert body["idempotency_key"] == "k-1"


def test_default_idempotency_key_is_derived_from_content(tmp_path, calls):
    ssf.main([str(_write(tmp_path, "doc.pdf"))])
    assert calls[0]["body"]["idempotency_key"] == \
        f"store-source-file-{hashlib.sha256(PDF).hexdigest()}"


# Red without the fix: a mimetypes-based lookup accepted .html and .svg (active
# content) and sent them; here each is refused before any request.
@pytest.mark.parametrize("name", ["page.html", "logo.svg", "run.sh", "tool.exe", "bundle.zip",
                                  "noextension"])
def test_unsupported_type_is_refused_unsent(tmp_path, calls, capsys, name):
    rc = ssf.main([str(_write(tmp_path, name))])
    assert rc == ssf.EXIT_USAGE
    assert calls == []
    assert "unsupported file type" in capsys.readouterr().err


def test_oversized_file_is_refused_unsent(tmp_path, calls, monkeypatch, capsys):
    monkeypatch.setattr(ssf, "MAX_BYTES", 10)
    rc = ssf.main([str(_write(tmp_path, "doc.pdf"))])
    assert rc == ssf.EXIT_USAGE
    assert calls == []
    assert "limit" in capsys.readouterr().err


# Red without the fix: printing the response or the body put the file's bytes
# (or their base64) on stdout and omitted the hash; here only ids, size and hash.
def test_reports_ids_size_and_hash_only(tmp_path, calls, capsys):
    rc = ssf.main([str(_write(tmp_path, "doc.pdf"))])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.splitlines() == [
        "source_id: src_abc123",
        "entity_ids: ent_one, ent_two",
        f"bytes: {len(PDF)}",
        f"sha256: {hashlib.sha256(PDF).hexdigest()}",
    ]
    assert "synthetic test document" not in out
    assert base64.b64encode(PDF).decode() not in out
    assert "bearer-must-not-travel" not in out


def test_nested_response_shape_is_read_back(tmp_path, calls, monkeypatch, capsys):
    nested = {"unstructured": {"source_id": "src_nested",
                               "interpretation": {"entities": [{"entity_id": "ent_n"}]}}}
    monkeypatch.setattr(ns, "signed_request", lambda *a, **k: (200, nested))
    assert ssf.main([str(_write(tmp_path, "notes.md", b"# notes"))]) == 0
    out = capsys.readouterr().out
    assert "source_id: src_nested" in out and "entity_ids: ent_n" in out


@pytest.mark.parametrize("status,response", [
    (401, {"error": "signature not admitted"}),
    (200, {"entities": [{"entity_id": "ent_x"}]}),            # no source id
    (200, {"source_id": "<script>not an id</script>"}),        # malformed id
    (200, ["not", "an", "object"]),
])
def test_unconfirmed_store_exits_non_zero(tmp_path, calls, monkeypatch, capsys, status, response):
    monkeypatch.setattr(ns, "signed_request", lambda *a, **k: (status, response))
    rc = ssf.main([str(_write(tmp_path, "doc.pdf"))])
    captured = capsys.readouterr()
    assert rc == ssf.EXIT_REFUSED
    assert captured.out == ""
    assert "<script>" not in captured.err


def test_non_https_base_url_is_refused(tmp_path, calls, monkeypatch):
    monkeypatch.setenv("NEOTOMA_BASE_URL", "http://neotoma.example.test")
    assert ssf.main([str(_write(tmp_path, "doc.pdf"))]) == ssf.EXIT_USAGE
    assert calls == []
