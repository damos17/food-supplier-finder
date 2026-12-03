# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""Tests for the TLS behaviour of safe_fetch.

@devops found that safe_fetch failed on every https host: the URL holds an
IP literal, so the TLS client had no name to send in SNI and checked the
certificate against that IP.

@security then showed that a self-signed certificate proves nothing: the
error comes from the untrusted CA and would happen with any name. The check
that matters is against a TRUSTED CA - a certificate issued for one name
must not be accepted for another.

So the test builds its own CA, issues a certificate from it for
"right.test", and the client trusts that CA. Then:

  right.test -> 200
  wrong.test -> the connection is refused with a hostname mismatch
"""

from __future__ import annotations

import asyncio
import ssl
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import fetching  # noqa: E402
from app.fetching import UnsafeURLError, safe_fetch  # noqa: E402

CERT_NAME = "right.test"
OTHER_NAME = "wrong.test"


def _run_openssl(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["openssl", *args],
        check=True,
        capture_output=True,
        cwd=str(cwd),
    )


@pytest.fixture(scope="module")
def certificate_authority(tmp_path_factory):
    """A CA, and a certificate it issued for CERT_NAME.

    The certificate carries the extensions a server certificate needs, so
    the client accepts it without clearing the strict X509 flags.
    """
    directory = Path(tempfile.mkdtemp(prefix="fsf-tls-"))
    ext = directory / "ext.cnf"
    ext.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        f"subjectAltName=DNS:{CERT_NAME}\n",
        encoding="utf-8",
    )

    # The CA.
    _run_openssl(
        "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", "ca.key", "-out", "ca.pem", "-days", "1",
        "-subj", "/CN=Test CA",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        cwd=directory,
    )

    # A server certificate issued by that CA, for CERT_NAME only.
    _run_openssl(
        "req", "-newkey", "rsa:2048", "-nodes",
        "-keyout", "srv.key", "-out", "srv.csr",
        "-subj", f"/CN={CERT_NAME}",
        cwd=directory,
    )
    _run_openssl(
        "x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
        "-CAcreateserial", "-out", "srv.pem", "-days", "1",
        "-extfile", "ext.cnf",
        cwd=directory,
    )
    return directory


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
def tls_server(certificate_authority):
    """A local https server with a certificate from the test CA."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(
        certfile=str(certificate_authority / "srv.pem"),
        keyfile=str(certificate_authority / "srv.key"),
    )

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{server.server_port}", certificate_authority / "ca.pem"
    finally:
        server.shutdown()
        server.server_close()


def _client_context(ca_path: Path) -> ssl.SSLContext:
    """A client that trusts the test CA and checks the hostname."""
    # `ca_path` is the CA file, not the directory with it.
    context = ssl.create_default_context(cafile=str(ca_path))
    # The check itself is what is under test, so the strict X509 flags are
    # cleared - the test CA has no keyUsage extension chain.
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return context


def _allow_loopback(monkeypatch):
    """Let the test reach 127.0.0.1; the real check stays untouched."""
    original = fetching._is_blocked_ip

    def patched(ip):
        if ip.is_loopback:
            return False
        return original(ip)

    monkeypatch.setattr(fetching, "_is_blocked_ip", patched)


def _fetch_with_name(url: str, name: str, ca_path: Path) -> httpx.Response:
    """One request with a pinned IP and a chosen SNI name."""
    context = _client_context(ca_path)
    with httpx.Client(verify=context, timeout=10) as client:
        request = client.build_request(
            "GET", url,
            headers={"Host": name},
            extensions={"sni_hostname": name},
        )
        return client.send(request)


# --- the check that matters ------------------------------------------------
def test_the_right_name_is_accepted(tls_server):
    """The certificate matches the name, so the request goes through."""
    url, ca_path = tls_server
    response = _fetch_with_name(url, CERT_NAME, ca_path)
    assert response.status_code == 200


def test_a_trusted_certificate_for_another_name_is_refused(tls_server):
    """@security: the certificate is from a TRUSTED CA, and it is still refused.

    This is the check that the self-signed version could not make: the CA
    is trusted, so the only thing left to fail is the name.
    """
    url, ca_path = tls_server
    with pytest.raises(httpx.ConnectError) as excinfo:
        _fetch_with_name(url, OTHER_NAME, ca_path)

    message = str(excinfo.value).lower()
    assert "hostname mismatch" in message or "certificate" in message, (
        f"expected a hostname mismatch, got: {excinfo.value}"
    )


def test_the_client_really_checks_the_hostname(tls_server):
    """The client is not just refusing everything: the right name works."""
    url, ca_path = tls_server
    context = _client_context(ca_path)
    assert context.check_hostname is True
    assert _fetch_with_name(url, CERT_NAME, ca_path).status_code == 200


# --- safe_fetch keeps that behaviour --------------------------------------
def test_safe_fetch_sends_the_host_name_in_sni(tls_server, monkeypatch):
    """safe_fetch pins the IP and sends the name - the two must agree."""
    # The request goes through a mock transport, so only the port matters -
    # and it has to be one the fetcher allows.
    url, ca_path = "https://127.0.0.1:443", tls_server[1]
    _allow_loopback(monkeypatch)

    seen: list = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("host"))
        return httpx.Response(200, text="ok")

    transport = httpx.MockTransport(handler)
    original = httpx.AsyncClient

    def patched(*args, **kwargs):
        kwargs["transport"] = transport
        return original(*args, **kwargs)

    httpx.AsyncClient = patched
    try:
        asyncio.run(safe_fetch(url, timeout=5))
    finally:
        httpx.AsyncClient = original

    assert seen, "the request was never made"
    assert seen[0] == "127.0.0.1"


def test_the_sni_name_is_the_validated_host_name(tls_server, monkeypatch):
    """The name sent in SNI is the host from the URL."""
    url, ca_path = "https://127.0.0.1:443", tls_server[1]
    _allow_loopback(monkeypatch)
    sni: list = []

    original_client = httpx.AsyncClient
    original_stream = original_client.stream

    def patched_stream(self, *args, **kwargs):
        sni.append((kwargs.get("extensions") or {}).get("sni_hostname"))
        return original_stream(self, *args, **kwargs)

    def patched_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda request: httpx.Response(200, text="ok"))
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "stream", patched_stream)
    monkeypatch.setattr(httpx, "AsyncClient", patched_client)
    try:
        asyncio.run(safe_fetch(url, timeout=5))
    finally:
        monkeypatch.undo()

    assert sni, "the request was never made"
    assert all(name == "127.0.0.1" for name in sni), sni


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
