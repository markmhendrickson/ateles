"""Per-job browser egress proxy and isolated Chromium launcher.

Only the browser UID is constrained here. The model CLI keeps its existing
provider transport. A failed kernel rule or browser start refuses the job.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import re
import select
import shutil
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlsplit

_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*")
_METADATA = frozenset({"metadata.google.internal", "metadata", "metadata.internal"})


class BrowserDenied(ValueError):
    """The request or browser isolation could not be admitted."""


def checked_hosts(hosts):
    if not isinstance(hosts, (list, tuple)) or len(hosts) > 16:
        raise BrowserDenied("browser origins must be a short list")
    if any(not isinstance(h, str) or not _HOST.fullmatch(h) or h in _METADATA
           or "." not in h or not any(c.isalpha() for c in h)
           or h.endswith(".localhost") for h in hosts):
        raise BrowserDenied("browser origin is not an exact DNS hostname")
    return tuple(dict.fromkeys(hosts))


@dataclass(frozen=True)
class BrowserPolicy:
    hosts: tuple[str, ...]
    loopback_port: int

    def __post_init__(self):
        checked_hosts(self.hosts)
        if type(self.loopback_port) is not int or not 1 <= self.loopback_port <= 65535:
            raise BrowserDenied("browser loopback port is invalid")

    def admit(self, host: str, port: int, scheme: str) -> bool:
        if host == "127.0.0.1" and port == self.loopback_port and scheme == "http":
            return True
        if scheme != "https" or port != 443 or host not in self.hosts:
            raise BrowserDenied("browser origin refused")
        return True

    def resolve(self, host: str):
        self.admit(host, 443, "https")
        try:
            rows = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError:
            raise BrowserDenied("browser DNS lookup failed") from None
        if not rows:
            raise BrowserDenied("browser DNS lookup returned no addresses")
        addresses = []
        for family, kind, proto, _, addr in rows:
            try:
                ip = ipaddress.ip_address(addr[0])
            except (ValueError, IndexError, TypeError):
                raise BrowserDenied("browser DNS answer was malformed") from None
            if not ip.is_global:
                raise BrowserDenied("browser DNS resolved to a non-public address")
            addresses.append((family, kind, proto, addr))
        return addresses


class _Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, policy):
        self.policy = policy
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def _refuse(self):
        self.send_error(403, "browser origin refused")

    def do_CONNECT(self):
        host, sep, port_text = self.path.rpartition(":")
        try:
            if not sep or not port_text.isdecimal():
                raise BrowserDenied("invalid authority")
            self.server.policy.admit(host, int(port_text), "https")
            rows = self.server.policy.resolve(host)
            upstream = None
            for family, kind, proto, addr in rows:
                try:
                    upstream = socket.socket(family, kind, proto)
                    upstream.settimeout(8)
                    upstream.connect(addr)  # DNS-pinned address; TLS remains end-to-end.
                    break
                except OSError:
                    if upstream:
                        upstream.close()
                    upstream = None
            if upstream is None:
                raise BrowserDenied("origin connection failed")
        except BrowserDenied:
            self._refuse()
            return
        self.send_response(200, "Connection established")
        self.end_headers()
        with upstream:
            self.connection.settimeout(30)
            upstream.settimeout(30)
            sockets = (self.connection, upstream)
            while True:
                try:
                    ready, _, _ = select.select(sockets, (), (), 30)
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        (upstream if source is self.connection else self.connection).sendall(data)
                except OSError:
                    return

    def do_GET(self):
        self._loopback()

    def do_HEAD(self):
        self._loopback()

    def do_POST(self):
        self._loopback()

    def _loopback(self):
        url = urlsplit(self.path)
        try:
            if url.username or url.password or url.hostname is None:
                raise BrowserDenied("invalid URL")
            self.server.policy.admit(url.hostname, url.port, url.scheme)
            length = int(self.headers.get("Content-Length", "0"))
            if length < 0 or length > 1024 * 1024:
                raise BrowserDenied("request too large")
        except (BrowserDenied, ValueError):
            self._refuse()
            return
        body = self.rfile.read(length) if length else None
        path = url.path or "/"
        if url.query:
            path += "?" + url.query
        try:
            client = http.client.HTTPConnection("127.0.0.1", self.server.policy.loopback_port,
                                                timeout=10)
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in {"host", "connection", "proxy-authorization"}}
            client.request(self.command, path, body=body, headers=headers)
            response = client.getresponse()
            data = response.read(8 * 1024 * 1024 + 1)
            if len(data) > 8 * 1024 * 1024:
                raise OSError("page too large")
            self.send_response(response.status)
            for k, v in response.getheaders():
                if k.lower() not in {"connection", "transfer-encoding", "content-length",
                                     "set-cookie", "location"}:
                    self.send_header(k, v)
                elif k.lower() == "location":
                    self.send_header(k, v)  # next navigation is separately admitted
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            client.close()
        except OSError:
            self.send_error(502, "local page unavailable")


class BrowserSession:
    def __init__(self, policy: BrowserPolicy):
        self.policy = policy
        self.server = None
        self.thread = None
        self.process = None
        self.rules = []
        self.profile = None
        self.cdp_url = None

    def start(self):
        if os.geteuid() != 0:
            raise BrowserDenied("browser network isolation requires root")
        import pwd
        try:
            user = pwd.getpwnam("browser")
            self.server = _Server(self.policy)
            port = self.server.server_address[1]
            # Browser UID can reach only this proxy. IPv6 is denied entirely.
            for binary, args in (("iptables", ["-j", "REJECT"]),
                                 ("iptables", ["-d", "127.0.0.1/32", "-p", "tcp",
                                                "--dport", str(port), "-j", "ACCEPT"]),
                                 ("iptables", ["-m", "conntrack", "--ctstate",
                                                "ESTABLISHED,RELATED", "-j", "ACCEPT"]),
                                 ("ip6tables", ["-j", "REJECT"])):
                if not shutil.which(binary):
                    raise BrowserDenied("browser egress firewall unavailable")
                rule = [binary, "-w", "-m", "owner", "--uid-owner", str(user.pw_uid), *args]
                subprocess.run([binary, "-w", "-I", "OUTPUT", "1", *rule[2:]],
                               check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.rules.append(rule)
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.thread.start()
            self.profile = Path(tempfile.mkdtemp(prefix="browser-", dir="/tmp"))
            os.chown(self.profile, user.pw_uid, user.pw_gid)
            cmd = ["/opt/playwright/chrome", "--headless=new",
                   "--disable-gpu", "--disable-background-networking",
                   "--no-first-run", "--no-default-browser-check",
                   f"--user-data-dir={self.profile}", "--remote-debugging-address=127.0.0.1",
                   "--remote-debugging-port=0",
                   f"--proxy-server=http://127.0.0.1:{port}",
                   "--proxy-bypass-list=<-loopback>", "about:blank"]
            def drop():
                os.setgroups([])
                os.setgid(user.pw_gid)
                os.setuid(user.pw_uid)
            self.process = subprocess.Popen(cmd, preexec_fn=drop, stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            env={"HOME": str(self.profile), "TMPDIR": "/tmp",
                                                 "PATH": "/usr/bin:/bin"})
            active = self.profile / "DevToolsActivePort"
            for _ in range(50):
                if active.is_file():
                    try:
                        lines = active.read_text().splitlines()
                    except OSError:
                        lines = []
                    if lines and lines[0].isdecimal() and 1 <= int(lines[0]) <= 65535:
                        cdp_port = int(lines[0])
                        if cdp_port == self.policy.loopback_port:
                            raise BrowserDenied("browser port is a control endpoint")
                        try:
                            check = http.client.HTTPConnection("127.0.0.1", cdp_port, timeout=1)
                            check.request("GET", "/json/version")
                            response = check.getresponse()
                            response.read(4096)
                            check.close()
                            if response.status == 200:
                                self.cdp_url = f"http://127.0.0.1:{cdp_port}"
                                return self.cdp_url
                        except (OSError, http.client.HTTPException):
                            pass
                if self.process.poll() is not None:
                    break
                time.sleep(0.1)
            raise BrowserDenied("browser did not start")
        except (OSError, KeyError, subprocess.CalledProcessError) as exc:
            self.stop()
            raise BrowserDenied("browser isolation could not be established") from None
        except BrowserDenied:
            self.stop()
            raise

    def stop(self):
        if self.process is not None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        if self.server is not None:
            self.server.shutdown() if self.thread is not None else None
            self.server.server_close()
        for rule in reversed(self.rules):
            binary = rule[0]
            subprocess.run([binary, "-w", "-D", "OUTPUT", *rule[2:]],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.rules.clear()
        if self.profile:
            shutil.rmtree(self.profile, ignore_errors=True)
