"""SSRF-safe outbound fetching.

Supplier pages are downloaded from URLs that came out of a search result, so
they are attacker-controlled. Rules:

  * only http/https;
  * resolve the host and reject private, loopback, link-local, multicast and
    reserved ranges — checked on the resolved IP, not on the hostname text;
  * re-check after every redirect, so a redirect to 127.0.0.1 is rejected too;
  * cap response size and content type;
  * no credentials in the URL, no non-standard ports.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Iterable
from urllib.parse import urlparse

import httpx

ALLOWED_SCHEMES = {"http", "https"}
ALLOWED_PORTS = {80, 443}
MAX_CONTENT_LENGTH = 2 * 1024 * 1024  # 2 MiB
MAX_REDIRECTS = 5


class UnsafeURLError(ValueError):
    """Raised when a URL points at a non-public or otherwise disallowed target."""


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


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


async def safe_fetch(url: str, timeout: float = 10.0, max_bytes: int = MAX_CONTENT_LENGTH) -> tuple[str, str]:
    """Fetch a URL safely.

    Returns (text, final_url). The final URL is validated too, so a redirect
    to a private address raises instead of returning content.
    """
    current = validate_url(url)

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        headers={"User-Agent": "food-supplier-finder/0.1 (+demo)"},
    ) as client:
        for _ in range(MAX_REDIRECTS + 1):
            response = await client.get(current)
            if response.status_code in (301, 302, 303, 307, 308):
                location = response.headers.get("location")
                if not location:
                    raise UnsafeURLError("redirect without location header")
                current = validate_url(str(httpx.URL(current).join(location)))
                continue
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if content_type and not any(
                ok in content_type.lower() for ok in ("text/html", "text/plain", "application/json")
            ):
                raise UnsafeURLError(f"content type not allowed: {content_type}")
            body = response.content[:max_bytes]
            return body.decode(response.encoding or "utf-8", errors="replace"), current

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
