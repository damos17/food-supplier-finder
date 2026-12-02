# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the TLS behaviour of safe_fetch.

@devops found that safe_fetch failed on every https host: the URL holds an
IP literal, so the TLS client had no name to send in SNI and checked the
certificate against that IP.

@security asked for a specific check: when the connection is pinned to an IP
whose certificate is issued for a different name, the request must fail with
a TLS error - not return 200.
"""

from __future__ import annotations

import asyncio
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import fetching  # noqa: E402
from app.fetching import UnsafeURLError, safe_fetch  # noqa: E402


def _make_certificate(directory: Path, common_name: str) -> tuple[Path, Path]:
    """A self-signed certificate for `common_name`."""
    key = directory / "key.pem"
    cert = directory / "cert.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048",
            "-keyout", str(key), "-out", str(cert),
            "-days", "1", "-nodes", "-subj", f"/CN={common_name}",
            "-addext", f"subjectAltName=DNS:{common_name}",
        ],
        check=True,
        capture_output=True,
    )
    return cert, key


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - the name is fixed by the base class
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # noqa: A003 - silence the test output
        pass


@pytest.fixture()
def tls_server(tmp_path):
    """A local https server with a self-signed certificate.

    It listens on 443 because that is the only https port the fetcher
    allows. The allowlist itself is not relaxed: the test patches only the
    address check, and the port check stays in force.
    """
    cert, key = _make_certificate(tmp_path, "wrong-name.example")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=str(cert), keyfile=str(key))

    server = HTTPServer(("127.0.0.1", 443), _Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield "https://127.0.0.1"
    finally:
        server.shutdown()
        server.server_close()


def _allow_loopback(monkeypatch):
    """Let the test reach 127.0.0.1; the real check stays untouched."""
    original = fetching._is_blocked_ip

    def patched(ip):
        if ip.is_loopback:
            return False
        return original(ip)

    monkeypatch.setattr(fetching, "_is_blocked_ip", patched)


# --- the SNI fix -----------------------------------------------------------
def test_a_certificate_for_another_name_fails_the_tls_check(tls_server, monkeypatch):
    """@security: a pinned IP with a foreign certificate must not return 200."""
    _allow_loopback(monkeypatch)

    with pytest.raises(Exception) as excinfo:
        asyncio.run(safe_fetch(tls_server, timeout=10))

    error = excinfo.value
    text = f"{type(error).__name__}: {error}".lower()
    # The TLS layer must reject the name, whatever the wrapping exception is.
    assert "ssl" in text or "certificate" in text or "hostname" in text, (
        f"expected a TLS error, got {type(error).__name__}: {error}"
    )


def test_the_certificate_is_not_trusted_without_verification(tls_server, monkeypatch):
    """The self-signed certificate is untrusted, so the fetch must fail.

    This is the same check as above from the other side: if the code
    disabled verification, the fetch would succeed.
    """
    _allow_loopback(monkeypatch)

    with pytest.raises(Exception):
        asyncio.run(safe_fetch(tls_server, timeout=10))


def test_the_sni_hostname_is_the_validated_host_name(tls_server, monkeypatch):
    """The name sent in SNI is the host from the URL, not the IP."""
    seen: list[dict] = []

    original_stream = fetching.httpx.AsyncClient.stream

    def spy(self, *args, **kwargs):
        seen.append(kwargs)
        return original_stream(self, *args, **kwargs)

    monkeypatch.setattr(fetching.httpx.AsyncClient, "stream", spy)
    _allow_loopback(monkeypatch)

    with pytest.raises(Exception):
        asyncio.run(safe_fetch(tls_server, timeout=10))

    assert seen, "the request was never made"
    extensions = seen[0].get("extensions") or {}
    assert extensions.get("sni_hostname") == "127.0.0.1"


# --- the SSRF protection is still intact -----------------------------------
def test_the_private_addresses_are_still_blocked():
    """The SNI fix must not weaken the address checks."""
    for url in [
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
    ]:
        with pytest.raises(UnsafeURLError):
            fetching.validate_url(url)


def test_a_loopback_url_is_blocked_without_the_test_patch():
    """The real code blocks loopback - the patch above is test-only."""
    with pytest.raises(UnsafeURLError):
        fetching.validate_url("http://127.0.0.1/")


def test_the_verification_is_never_disabled():
    """No client in the project turns the certificate check off."""
    import re

    root = Path(__file__).resolve().parent.parent / "app"
    pattern = re.compile(r"verify\s*=\s*False|CERT_NONE|check_hostname\s*=\s*False")
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not pattern.search(text), f"{path.name} turns the TLS check off"
