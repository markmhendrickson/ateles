"""Browser dispatch admission and the runner's outbound browser proxy."""

import importlib.util
import http.client
import http.server
import json
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "execution" / "daemons" / "apis"))
import fly_runner  # noqa: E402


def _browser_module():
    path = ROOT / "deploy" / "fly-runner" / "browser_proxy.py"
    spec = importlib.util.spec_from_file_location("browser_proxy", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _runner_module():
    path = ROOT / "deploy" / "fly-runner" / "run_job.py"
    spec = importlib.util.spec_from_file_location("fly_browser_run_job", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_browser_default_off_keeps_job_files_identical(monkeypatch):
    monkeypatch.delenv("APIS_FLY_BROWSER_ROLES", raising=False)
    assert fly_runner.browser_roles() == frozenset()
    job = fly_runner.FlyJob(
        run_id="x", role="cicada", provider="codex", repository="o/r", argv=["x"],
        stdin=b"", timeout=60, needs_github=False)
    files = fly_runner.job_files(job, fly_runner.FlyConfig(
        app="a", api_token="not-used", image="i", region="r"))
    spec = json.loads(next(
        __import__("base64").b64decode(row["raw_value"])
        for row in files if row["guest_path"].endswith("/job.json")))
    assert "browser" not in spec


@pytest.mark.parametrize("value", ["*", "all", "cicada,", "cicada, Waxwing", "Cicada"])
def test_browser_role_list_fails_closed(monkeypatch, value):
    monkeypatch.setenv("APIS_FLY_BROWSER_ROLES", value)
    assert fly_runner.browser_roles() == frozenset()


def test_browser_roles_are_exact(monkeypatch):
    monkeypatch.setenv("APIS_FLY_BROWSER_ROLES", "cicada,waxwing")
    assert fly_runner.browser_roles() == frozenset({"cicada", "waxwing"})
    assert "pavo" not in fly_runner.browser_roles()


def test_runner_rejects_malformed_browser_before_credentials(tmp_path):
    runner = _runner_module()
    (tmp_path / "job.json").write_text(json.dumps({
        "browser": {"origins": ["*"], "loopback_port": 8765,
                    "public_data": True}}))
    (tmp_path / "argv.json").write_text('["claude"]')
    with pytest.raises(runner.JobError, match="browser job contract"):
        runner.load_job(tmp_path)


def test_runner_rejects_null_browser_instead_of_running_unprotected(tmp_path):
    runner = _runner_module()
    (tmp_path / "job.json").write_text('{"browser": null}')
    (tmp_path / "argv.json").write_text('["claude"]')
    with pytest.raises(runner.JobError, match="browser job contract"):
        runner.load_job(tmp_path)


def test_proxy_refuses_disallowed_and_redirect_target():
    proxy = _browser_module()
    allowed = proxy.BrowserPolicy(("preview.example",), 8765)
    assert allowed.admit("preview.example", 443, "https")
    with pytest.raises(proxy.BrowserDenied):
        allowed.admit("elsewhere.example", 443, "https")
    # A browser following a redirect makes a new request to the proxy.
    with pytest.raises(proxy.BrowserDenied):
        allowed.admit("redirect-target.example", 443, "https")


@pytest.mark.parametrize("host", ["127.0.0.1", "10.0.0.1", "169.254.169.254",
                                   "172.16.0.1", "192.168.1.1", "::1", "metadata.google.internal"])
def test_proxy_refuses_private_and_metadata(host):
    proxy = _browser_module()
    policy = proxy.BrowserPolicy(("preview.example",), 8765)
    with pytest.raises(proxy.BrowserDenied):
        policy.admit(host, 443, "https")


def test_loopback_only_has_one_served_port():
    proxy = _browser_module()
    policy = proxy.BrowserPolicy((), 8765)
    assert policy.admit("127.0.0.1", 8765, "http")
    with pytest.raises(proxy.BrowserDenied):
        policy.admit("127.0.0.1", 8766, "http")


def test_ip_literal_cannot_be_an_origin():
    proxy = _browser_module()
    with pytest.raises(proxy.BrowserDenied):
        proxy.BrowserPolicy(("8.8.8.8",), 8765)


def test_named_host_resolving_to_metadata_is_refused(monkeypatch):
    import socket

    proxy = _browser_module()
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))])
    with pytest.raises(proxy.BrowserDenied):
        proxy.BrowserPolicy(("preview.example",), 8765).resolve("preview.example")


def test_proxy_start_failure_refuses_browser(monkeypatch):
    import os
    import pwd
    from types import SimpleNamespace

    proxy = _browser_module()
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(pwd, "getpwnam", lambda _name: SimpleNamespace(pw_uid=10002, pw_gid=10002))

    def unavailable(_policy):
        raise OSError("socket unavailable")

    monkeypatch.setattr(proxy, "_Server", unavailable)
    with pytest.raises(proxy.BrowserDenied, match="isolation could not"):
        proxy.BrowserSession(proxy.BrowserPolicy((), 8765)).start()


def test_proxy_serves_loopback_and_refuses_redirect_target():
    proxy = _browser_module()

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "https://blocked.example/")
            self.end_headers()

        def log_message(self, *_):
            pass

    page = http.server.HTTPServer(("127.0.0.1", 0), Page)
    thread = threading.Thread(target=page.serve_forever, daemon=True)
    thread.start()
    server = proxy._Server(proxy.BrowserPolicy((), page.server_port))
    proxy_thread = threading.Thread(target=server.serve_forever, daemon=True)
    proxy_thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
        connection.request("GET", f"http://127.0.0.1:{page.server_port}/")
        response = connection.getresponse()
        assert response.status == 302
        assert response.getheader("Location") == "https://blocked.example/"
        response.read()
        connection.close()

        connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
        connection.request("CONNECT", "blocked.example:443")
        response = connection.getresponse()
        assert response.status == 403
        response.read()
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        page.shutdown()
        page.server_close()


def test_browser_is_baked_into_image_not_installed_by_runner():
    docker = (ROOT / "deploy" / "fly-runner" / "Dockerfile").read_text()
    runner = (ROOT / "deploy" / "fly-runner" / "run_job.py").read_text()
    assert "playwright==" in docker and "playwright install --with-deps chromium" in docker
    assert "playwright install" not in runner
