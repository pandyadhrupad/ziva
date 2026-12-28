"""SSRF guard for outbound staff notification webhooks."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlparse

from app.core.errors import SSRFBlockedError

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata",
    }
)

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


def _is_forbidden_ip(ip: IPAddress) -> bool:
    """Reject loopback, RFC1918 private, link-local, metadata, ULA, multicast, reserved."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_forbidden_ip(ip.ipv4_mapped)
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_url_syntax(url: str, *, require_https: bool = False) -> tuple[str, int]:
    """Validate URL scheme, hostname, and port syntactically before DNS resolution."""
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFBlockedError("Webhook URL must use http or https scheme.")
    if require_https and scheme != "https":
        raise SSRFBlockedError("HTTPS is required for webhook URLs in production.")
    if parsed.username or parsed.password:
        raise SSRFBlockedError("Credentials embedded in webhook URL are forbidden.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SSRFBlockedError("Webhook URL is missing a valid hostname.")
    if (
        hostname in _BLOCKED_HOSTNAMES
        or hostname.endswith(".local")
        or hostname.endswith(".internal")
    ):
        raise SSRFBlockedError("Webhook hostname is blocked by SSRF policy.")

    # Direct IP literal check
    try:
        ip_lit = ipaddress.ip_address(hostname)
    except ValueError:
        ip_lit = None
    if ip_lit is not None and _is_forbidden_ip(ip_lit):
        raise SSRFBlockedError("Webhook IP address is blocked by SSRF policy.")

    port = parsed.port or (443 if scheme == "https" else 80)
    return hostname, port


def _resolve_host_ips(hostname: str, port: int) -> list[IPAddress]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    ips: list[IPAddress] = []
    for info in infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        ips.append(ipaddress.ip_address(raw_ip))
    return ips


async def validate_webhook_url_safe(url: str, *, require_https: bool = False) -> list[str]:
    """Validate URL syntax and re-check all resolved DNS IPs immediately before connect."""
    hostname, port = validate_url_syntax(url, require_https=require_https)
    try:
        ips = await asyncio.to_thread(_resolve_host_ips, hostname, port)
    except (socket.gaierror, OSError) as exc:
        raise SSRFBlockedError("Unable to resolve webhook hostname safely.") from exc

    if not ips:
        raise SSRFBlockedError("Webhook hostname resolved to zero IP addresses.")
    for ip in ips:
        if _is_forbidden_ip(ip):
            raise SSRFBlockedError("Webhook hostname resolved to a blocked IP range.")
    return [str(ip) for ip in ips]
