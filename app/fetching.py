# Copyright (c) 2026 Daniil Apukhtin. Provided for evaluation purposes only. All rights reserved. See LICENSE.
"""SSRF-safe outbound fetching.

Supplier pages are downloaded from URLs that came out of a search result, so
they are attacker-controlled. Rules:

  * only http/https;
  * resolve the host and reject any non-global address - checked on the
    resolved IP, not on the hostname text;
  * connect to the IP that was checked, so a DNS answer that changes between
    the check and the connection (DNS rebinding) cannot slip through;
  * re-check after every redirect, so a redirect to 127.0.0.1 is rejected too;
  * stream the response and abort as soon as the byte budget is exceeded, so a
    huge body is never fully materialised in memory;
  * no credentials in the URL, no non-standard ports.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Iterable
from urllib.parse import urljoin, urlparse

import httpx

ALLOWED_SCHEMES = {"http", "https"}
ALLOWED_PORTS = {80, 443}
MAX_CONTENT_LENGTH = 2 * 1024 * 1024  # 2 MiB
MAX_REDIRECTS = 5


class UnsafeURLError(ValueError):
    """Raised when a URL points at a non-public or otherwise disallowed target."""


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Reject everything that is not a globally routable address.

    `is_global` is the precise check: it covers private ranges, loopback,
    link-local (169.254.x), multicast, reserved and the CGNAT range
    100.64.0.0/10, which `is_private` alone lets through.
    """
    return not ip.is_global


def validate_url(url: str) -> str:
    """Validate a URL and its resolved addresses. Raises UnsafeURLError."""
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise UnsafeURLError(f"scheme not allowed: {parsed.scheme!r}")
    if not parsed.hostname:
        raise UnsafeURLError("no host in URL")
    if parsed.username or parsed.password:
        raise UnsafeURLError("credentials in URL are not allowed")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    if port not in ALLOWED_PORTS:
        raise UnsafeURLError(f"port {port} is not allowed")

    addresses = resolve_addresses(parsed.hostname)
    if not addresses:
        raise UnsafeURLError(f"cannot resolve host {parsed.hostname!r}")
    for address in addresses:
        if _is_blocked_ip(address):
            raise UnsafeURLError(f"host {parsed.hostname!r} resolves to a blocked address")
    return url.strip()


def resolve_addresses(hostname: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve a hostname to IP addresses, tolerating DNS failure."""
    try:
        infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return []
    addresses = []
    for info in infos:
        address = info[4][0]
        try:
            addresses.append(ipaddress.ip_address(address))
        except ValueError:
            continue
    return addresses


def _pinned_host(url: str) -> tuple[str, str, int | None]:
    """Return (connect_host, host_header, port) for a URL.

    The connect target is an IP that validate_url() already approved, so the
    name cannot be re-resolved to something else between the check and the
    connection (DNS rebinding). The Host header keeps the original hostname,
    so the server still routes the request correctly.
    """
    parsed = urlparse(url)
    hostname = parsed.hostname or ""
    addresses = resolve_addresses(hostname)
    if not addresses:
        raise UnsafeURLError(f"cannot resolve host {hostname!r}")
    chosen = next((a for a in addresses if not _is_blocked_ip(a)), None)
    if chosen is None:
        raise UnsafeURLError(f"host {hostname!r} resolves to a blocked address")
    connect_host = f"[{chosen}]" if chosen.version == 6 else str(chosen)
    return connect_host, hostname, parsed.port


async def safe_fetch(url: str, timeout: float = 10.0, max_bytes: int = MAX_CONTENT_LENGTH) -> tuple[str, str]:
    """Fetch a URL safely.

    Returns (text, final_url). The final URL is validated too, so a redirect
    to a private address raises instead of returning content. The body is
    streamed and truncated at `max_bytes` while reading, not after - a huge
    body never sits in memory in full.
    """
    current = validate_url(url)

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            connect_host, host_header, port = _pinned_host(current)

            # Connect to the validated IP, with the original hostname in the
            # Host header and in SNI. The name is never resolved again, so a
            # rebinding answer cannot redirect us to a private address.
            scheme = urlparse(current).scheme.lower()
            if port:
                target = f"{scheme}://{connect_host}:{port}{urlparse(current).path or '/'}"
            else:
                target = f"{scheme}://{connect_host}{urlparse(current).path or '/'}"

            async with client.stream(
                "GET", target,
                headers={"Host": host_header, "User-Agent": "food-supplier-finder/0.1 (+demo)"},
                # The URL holds an IP literal, so the TLS client would have no
                # name to send in SNI and would check the certificate against
                # that IP - which fails on every real host. The name goes
                # through sni_hostname, which httpcore passes to the TLS layer
                # as server_hostname: the same value is used for the SNI
                # extension and for the certificate hostname check, so the
                # verification stays intact.
                extensions={"sni_hostname": host_header},
            ) as response:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise UnsafeURLError("redirect without location header")
                    # The redirect is joined against the URL with the
                    # HOSTNAME, not against response.url - that one holds the
                    # pinned IP, and joining a relative location to it would
                    # turn the hostname into an IP literal. The next request
                    # would then send that IP in SNI and the certificate
                    # check would fail against the wrong name.
                    base = f"{scheme}://{host_header}"
                    if port:
                        base = f"{base}:{port}"
                    current = validate_url(str(urljoin(base, location)))
                    continue

                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                if content_type and not any(
                    ok in content_type.lower() for ok in ("text/html", "text/plain", "application/json")
                ):
                    raise UnsafeURLError(f"content type not allowed: {content_type}")

                # Stream and abort: the body is never fully in memory.
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > max_bytes:
                        break
                body = b"".join(chunks)[:max_bytes]
                encoding = response.encoding or "utf-8"
                return body.decode(encoding, errors="replace"), current

    raise UnsafeURLError("too many redirects")


def apply_crawl_rules(url: str, robots_patterns: Iterable[str]) -> str:
    """Apply site-specific crawl restrictions.

    satom.ru (and similar catalogs) forbid URLs with a query string, the
    `/search/` path and the `/poisk/` path. The rule is applied to the clean
    catalog URL only.
    """
    parsed = urlparse(url.strip())
    if parsed.query:
        raise UnsafeURLError("query strings are not allowed for this source")
    path = parsed.path.lower()
    if "/search/" in path or path.startswith("/search") or "/poisk/" in path or path.startswith("/poisk"):
        raise UnsafeURLError("search paths are not allowed for this source")
    for pattern in robots_patterns:
        if pattern and pattern.lower() in path:
            raise UnsafeURLError(f"path blocked by robots rules: {pattern}")
    return url.strip()
