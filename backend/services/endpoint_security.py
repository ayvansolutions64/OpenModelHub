"""
OpenModelHub - Runtime Endpoint Security & Destination Policy (Milestone 112 Phase 112B)

Validates, resolves, and classifies candidate runtime base URLs to mitigate
Server-Side Request Forgery (SSRF) and restrict access to dangerous network destinations
(such as cloud instance metadata services, link-local addresses, unspecified addresses,
and broadcast/multicast networks) while preserving legitimate access to localhost,
private networks (WSL/Docker/LAN), and public remote APIs.
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import socket
from typing import Callable
import urllib.parse

from config import ConfigValidationError


class EndpointSecurityError(ConfigValidationError):
    """Base error for runtime endpoint security violations."""


class BlockedDestinationError(EndpointSecurityError):
    """Raised when a candidate destination IP or resolved address is prohibited."""


class ResolutionError(EndpointSecurityError):
    """Raised when a hostname cannot be resolved during security validation."""


# Explicitly blocked specific addresses (e.g. cloud metadata services in ULA ranges)
BLOCKED_EXPLICIT_IPS: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = {
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("fd00:ec2::254"),  # AWS Nitro IMDS IPv6
}

# Network ranges blocked universally
BLOCKED_IPV4_NETWORKS = [
    ipaddress.IPv4Network("0.0.0.0/8"),      # Unspecified / "this" network (RFC 1122)
    ipaddress.IPv4Network("169.254.0.0/16"),  # Link-local / metadata (RFC 3927)
    ipaddress.IPv4Network("224.0.0.0/4"),    # Multicast (RFC 5771)
]

BLOCKED_IPV6_NETWORKS = [
    ipaddress.IPv6Network("fe80::/10"),      # Link-local (RFC 4291)
    ipaddress.IPv6Network("ff00::/8"),       # Multicast (RFC 4291)
]

IPV4_BROADCAST = ipaddress.IPv4Address("255.255.255.255")
IPV6_UNSPECIFIED = ipaddress.IPv6Address("::")


def is_ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> tuple[bool, str | None]:
    """
    Evaluate whether a single IP address belongs to a prohibited destination class.

    Returns:
        tuple[bool, str | None]: (True, reason) if blocked, (False, None) if permitted.
    """
    if ip in BLOCKED_EXPLICIT_IPS:
        return True, f"Prohibited cloud metadata address ({ip})"

    if isinstance(ip, ipaddress.IPv4Address):
        if ip == IPV4_BROADCAST:
            return True, "IPv4 limited broadcast address (255.255.255.255) is prohibited."
        if ip.is_unspecified or ip in BLOCKED_IPV4_NETWORKS[0]:
            return True, f"IPv4 unspecified/source-only address ({ip}) is prohibited."
        if ip.is_link_local:
            return True, f"IPv4 link-local/metadata address ({ip}) is prohibited."
        if ip.is_multicast:
            return True, f"IPv4 multicast address ({ip}) is prohibited."

    elif isinstance(ip, ipaddress.IPv6Address):
        if ip.is_unspecified or ip == IPV6_UNSPECIFIED:
            return True, "IPv6 unspecified address (::) is prohibited."
        if ip.is_link_local:
            return True, f"IPv6 link-local address ({ip}) is prohibited."
        if ip.is_multicast:
            return True, f"IPv6 multicast address ({ip}) is prohibited."

    return False, None


def extract_host_and_port(url: str) -> tuple[str, int | None]:
    """
    Extract the clean hostname and optional port from a validated runtime URL.
    Validates authority syntax, non-empty host, whitespace absence, and port range (1-65535).
    """
    try:
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise ConfigValidationError(f"Invalid authority in runtime base URL: {exc}") from exc

    if not hostname or not hostname.strip():
        raise ConfigValidationError("Runtime base URL must include a valid host or IP address.")

    if any(c.isspace() for c in hostname):
        raise ConfigValidationError("Hostname cannot contain whitespace.")

    if port is not None and (port < 1 or port > 65535):
        raise ConfigValidationError(f"Port {port} is out of valid range (1-65535).")

    return hostname, port


def try_parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """
    Attempt to parse host as an IPv4 or IPv6 literal.
    Returns None if host is a DNS hostname.
    """
    clean_host = host.strip("[]")
    try:
        return ipaddress.ip_address(clean_host)
    except ValueError:
        return None


def default_dns_resolver(
    hostname: str,
    port: int = 80,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """
    Deterministic DNS resolution via standard OS resolver.
    Returns all unique resolved IP addresses.
    """
    try:
        results = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
        addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
        seen: set[str] = set()
        for item in results:
            ip_str = item[4][0]
            if ip_str not in seen:
                seen.add(ip_str)
                addresses.append(ipaddress.ip_address(ip_str))
        if not addresses:
            raise ResolutionError(f"DNS resolution for '{hostname}' returned no addresses.")
        return addresses
    except (socket.gaierror, socket.herror) as exc:
        raise ResolutionError(f"Could not resolve hostname '{hostname}': {exc}") from exc
    except Exception as exc:
        if isinstance(exc, ResolutionError):
            raise
        raise ResolutionError(f"DNS resolution failed for '{hostname}': {exc}") from exc


DNSResolver = Callable[[str, int], list[ipaddress.IPv4Address | ipaddress.IPv6Address]]


def classify_destination(
    hostname: str,
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address],
) -> str:
    """
    Classify a destination into 'local', 'private_network', or 'public_remote'
    based on verified IP semantics and well-known local/container names.
    """
    h = hostname.lower()
    if h in ("host.docker.internal", "gateway.docker.internal"):
        return "private_network"
    if all(a.is_loopback for a in addresses) or h == "localhost":
        return "local"
    if any(a.is_private for a in addresses):
        return "private_network"
    return "public_remote"


@dataclass(frozen=True)
class DestinationValidationResult:
    url: str
    hostname: str
    port: int | None
    is_literal_ip: bool
    addresses: tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ...]
    destination_class: str
    is_encrypted: bool


def validate_runtime_destination(
    url: str,
    resolver: DNSResolver | None = None,
) -> DestinationValidationResult:
    """
    Validate a runtime URL against destination security policies:
    1. Parse and extract hostname and port.
    2. Check literal IP or resolve DNS hostname to all bound IP addresses.
    3. Reject if ANY IP is in a prohibited class.
    4. Compute destination classification.
    """
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ConfigValidationError(
            f"Invalid URL scheme '{parsed.scheme}'. Only 'http' and 'https' are allowed for local/network runtimes."
        )

    hostname, port = extract_host_and_port(url)
    effective_port = port or (443 if scheme == "https" else 80)
    ip_literal = try_parse_ip(hostname)

    if ip_literal is not None:
        blocked, reason = is_ip_blocked(ip_literal)
        if blocked:
            raise BlockedDestinationError(
                f"Runtime destination IP '{ip_literal}' is blocked by security policy: {reason}"
            )
        addresses = [ip_literal]
        is_literal = True
    else:
        resolve = resolver or default_dns_resolver
        addresses = resolve(hostname, effective_port)
        if not addresses:
            raise ResolutionError(f"DNS resolution for '{hostname}' returned no addresses.")

        # Evaluate ALL returned IP addresses. If ANY is blocked, reject.
        for addr in addresses:
            blocked, reason = is_ip_blocked(addr)
            if blocked:
                raise BlockedDestinationError(
                    f"Runtime destination '{hostname}' resolved to blocked address '{addr}': {reason}"
                )
        is_literal = False

    dest_class = classify_destination(hostname, addresses)
    return DestinationValidationResult(
        url=url,
        hostname=hostname,
        port=port,
        is_literal_ip=is_literal,
        addresses=tuple(addresses),
        destination_class=dest_class,
        is_encrypted=(scheme == "https"),
    )


def check_destination_safety(
    url: str,
    resolver: DNSResolver | None = None,
    allow_unresolved: bool = False,
) -> tuple[bool, str | None]:
    """
    Check if a runtime URL is safe without throwing exceptions.
    Used for safe startup auditing of existing configuration files.

    Returns:
        tuple[bool, str | None]: (True, None) if safe, (False, reason) if blocked.
    """
    try:
        validate_runtime_destination(url, resolver=resolver)
        return True, None
    except BlockedDestinationError as exc:
        return False, str(exc)
    except ResolutionError as exc:
        if allow_unresolved:
            # On startup, do not fail purely because of DNS resolution errors
            # (e.g. offline machine reading pre-stored external hostname)
            return True, None
        return False, str(exc)
    except Exception as exc:
        return False, str(exc)
