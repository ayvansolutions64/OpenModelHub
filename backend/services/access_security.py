"""
OpenModelHub - Request Integrity Policy (Milestone 113 Phase 113B)

Independently testable Host, Origin, and Fetch-Metadata (CSRF) validation
components designed for local-first desktop deployment:
- Strict Host authority parsing (IPv4, hostname, bracketed IPv6, port bounds).
- Local-only default host allowlist; ignores X-Forwarded-Host / Forwarded headers.
- Explicit Origin validation rejecting disallowed or null origins.
- Fetch Metadata (Sec-Fetch-Site) enforcement rejecting cross-site browser requests.
- Rejects cookie-authenticated state-changing requests lacking trusted Origin/Sec-Fetch-Site.
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import re
import urllib.parse

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

DEFAULT_ALLOWED_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

DEFAULT_ALLOWED_ORIGINS: frozenset[str] = frozenset({
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "http://[::1]:5173",
    "http://[::1]:5174",
    "http://[::1]:8000",
})

_STATE_CHANGING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ALLOWED_FETCH_SITES = frozenset({"same-origin", "same-site", "none"})
_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


class AccessPolicyError(Exception):
    """Raised when an incoming request violates Host, Origin, or CSRF integrity policy."""

    def __init__(
        self,
        detail: str,
        *,
        error_code: str,
        status_code: int = 403,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.error_code = error_code
        self.status_code = status_code


@dataclass(frozen=True)
class ParsedAuthority:
    host: str
    port: int | None
    is_ipv6: bool


def _parse_strict_port(port_text: str) -> int:
    if not port_text or not port_text.isdigit():
        raise AccessPolicyError(
            "Malformed port in Host/Origin authority.",
            error_code="malformed_authority",
        )
    port = int(port_text)
    if port < 1 or port > 65535:
        raise AccessPolicyError(
            "Port out of valid range (1-65535) in Host/Origin authority.",
            error_code="malformed_authority",
        )
    return port


def _validate_hostname_syntax(hostname: str) -> str:
    lowered = hostname.lower()
    if not lowered or len(lowered) > 253 or lowered.endswith("."):
        raise AccessPolicyError(
            "Malformed hostname in authority header.",
            error_code="malformed_authority",
        )
    try:
        ipv4 = ipaddress.IPv4Address(lowered)
        return str(ipv4)
    except ValueError:
        pass

    labels = lowered.split(".")
    for label in labels:
        if not _HOSTNAME_LABEL_RE.fullmatch(label):
            raise AccessPolicyError(
                "Invalid hostname character sequence in authority header.",
                error_code="malformed_authority",
            )
    return lowered


def parse_host_header(raw_host: str | None) -> ParsedAuthority:
    """
    Strictly parse an HTTP Host authority header without trusting forwarded headers.
    Supports IPv4, hostnames, and bracketed IPv6 addresses with optional numeric ports.
    """
    if not isinstance(raw_host, str) or not raw_host:
        raise AccessPolicyError("Missing Host header.", error_code="missing_host")

    if any(ch.isspace() or ord(ch) < 32 for ch in raw_host):
        raise AccessPolicyError("Malformed whitespace in Host header.", error_code="malformed_host")

    if any(ch in raw_host for ch in ("@", "/", "?", "#", "\\", ",")):
        raise AccessPolicyError("Disallowed character in Host header.", error_code="malformed_host")

    if raw_host.startswith("["):
        close_idx = raw_host.find("]")
        if close_idx == -1:
            raise AccessPolicyError("Unclosed IPv6 bracket in Host header.", error_code="malformed_host")
        ipv6_text = raw_host[1:close_idx]
        remainder = raw_host[close_idx + 1 :]
        if not ipv6_text:
            raise AccessPolicyError("Empty IPv6 literal in Host header.", error_code="malformed_host")
        try:
            ipv6_addr = ipaddress.IPv6Address(ipv6_text)
        except ValueError as exc:
            raise AccessPolicyError("Invalid IPv6 address in Host header.", error_code="malformed_host") from exc

        port: int | None = None
        if remainder:
            if not remainder.startswith(":"):
                raise AccessPolicyError("Unexpected trailing characters after IPv6 Host literal.", error_code="malformed_host")
            port = _parse_strict_port(remainder[1:])
        return ParsedAuthority(host=str(ipv6_addr), port=port, is_ipv6=True)

    if "[" in raw_host or "]" in raw_host:
        raise AccessPolicyError("Unexpected bracket in non-IPv6 Host header.", error_code="malformed_host")

    colon_count = raw_host.count(":")
    if colon_count == 0:
        clean_host = _validate_hostname_syntax(raw_host)
        return ParsedAuthority(host=clean_host, port=None, is_ipv6=False)

    if colon_count == 1:
        host_part, port_part = raw_host.split(":", 1)
        clean_host = _validate_hostname_syntax(host_part)
        port = _parse_strict_port(port_part)
        return ParsedAuthority(host=clean_host, port=port, is_ipv6=False)

    raise AccessPolicyError(
        "Unbracketed IPv6 or multiple colons are invalid in Host header.",
        error_code="malformed_host",
    )


def canonicalize_origin(raw_origin: str) -> str:
    """Strictly parse and normalize an HTTP Origin header into canonical scheme://authority form."""
    if not isinstance(raw_origin, str) or not raw_origin:
        raise AccessPolicyError("Empty Origin header.", error_code="disallowed_origin")

    if raw_origin.strip().lower() == "null":
        raise AccessPolicyError("Opaque 'null' Origin is not permitted.", error_code="disallowed_origin")

    if any(ch.isspace() or ord(ch) < 32 for ch in raw_origin):
        raise AccessPolicyError("Malformed whitespace in Origin header.", error_code="disallowed_origin")

    try:
        parsed = urllib.parse.urlsplit(raw_origin)
    except ValueError as exc:
        raise AccessPolicyError("Malformed Origin URL.", error_code="disallowed_origin") from exc

    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise AccessPolicyError("Origin scheme must be http or https.", error_code="disallowed_origin")

    if parsed.username is not None or parsed.password is not None:
        raise AccessPolicyError("Origin must not contain credentials.", error_code="disallowed_origin")

    if parsed.path != "" or parsed.query != "" or parsed.fragment != "":
        raise AccessPolicyError("Origin must not include path, query, or fragment.", error_code="disallowed_origin")

    authority = parse_host_header(parsed.netloc)
    host_str = f"[{authority.host}]" if authority.is_ipv6 else authority.host
    port_suffix = f":{authority.port}" if authority.port is not None else ""
    return f"{scheme}://{host_str}{port_suffix}"


def _normalize_allowed_hosts(hosts: frozenset[str] | set[str] | list[str]) -> frozenset[str]:
    normalized: set[str] = set()
    for item in hosts:
        if not isinstance(item, str) or not item.strip() or "*" in item:
            raise ValueError(f"Invalid trusted host entry: {item!r}")
        cleaned = item.strip()
        try:
            ipv6 = ipaddress.IPv6Address(cleaned)
            normalized.add(str(ipv6))
            continue
        except ValueError:
            pass
        parsed = parse_host_header(cleaned)
        if parsed.port is not None:
            raise ValueError(f"Trusted host entry must not include a port: {item!r}")
        normalized.add(parsed.host)
    return frozenset(normalized)


def _normalize_allowed_origins(origins: frozenset[str] | set[str] | list[str]) -> frozenset[str]:
    normalized: set[str] = set()
    for item in origins:
        if not isinstance(item, str) or not item.strip() or "*" in item:
            raise ValueError(f"Invalid trusted origin entry: {item!r}")
        normalized.add(canonicalize_origin(item.strip()))
    return frozenset(normalized)


class RequestIntegrityPolicy:
    """
    Validates Host, Origin, and Fetch-Metadata integrity invariants on HTTP requests.
    Defaults strictly to loopback hosts and local frontend origins.
    """

    def __init__(
        self,
        allowed_hosts: frozenset[str] | set[str] | list[str] = DEFAULT_ALLOWED_HOSTS,
        allowed_origins: frozenset[str] | set[str] | list[str] = DEFAULT_ALLOWED_ORIGINS,
        session_cookie_name: str = "omh_session",
    ) -> None:
        self.allowed_hosts = _normalize_allowed_hosts(allowed_hosts)
        self.allowed_origins = _normalize_allowed_origins(allowed_origins)
        self.session_cookie_name = session_cookie_name

    def validate_headers(
        self,
        *,
        method: str,
        host_header: str | None,
        origin_header: str | None = None,
        sec_fetch_site: str | None = None,
        has_session_cookie: bool = False,
        host_header_count: int = 1,
    ) -> ParsedAuthority:
        """
        Validate request integrity headers and return parsed Host authority.
        Raises AccessPolicyError on any policy violation.
        """
        if host_header_count > 1:
            raise AccessPolicyError(
                "Duplicate Host headers are not permitted.",
                error_code="malformed_host",
            )

        authority = parse_host_header(host_header)
        if authority.host not in self.allowed_hosts:
            raise AccessPolicyError(
                f"Host '{authority.host}' is not in the trusted local host allowlist.",
                error_code="untrusted_host",
            )

        normalized_fetch_site: str | None = None
        if sec_fetch_site is not None:
            normalized_fetch_site = sec_fetch_site.strip().lower()
            if normalized_fetch_site == "cross-site":
                raise AccessPolicyError(
                    "Cross-site browser requests are forbidden.",
                    error_code="cross_site_request",
                )
            if normalized_fetch_site not in _ALLOWED_FETCH_SITES:
                raise AccessPolicyError(
                    "Unrecognized Sec-Fetch-Site header.",
                    error_code="invalid_fetch_metadata",
                )

        normalized_origin: str | None = None
        if origin_header is not None:
            normalized_origin = canonicalize_origin(origin_header)
            if normalized_origin not in self.allowed_origins:
                raise AccessPolicyError(
                    "Origin header is not in the allowed local origins list.",
                    error_code="disallowed_origin",
                )

        # 'same-site' requests (e.g. different local port in dev) require explicit allowed Origin
        if normalized_fetch_site == "same-site" and normalized_origin is None:
            raise AccessPolicyError(
                "Same-site request without an explicit allowed Origin is forbidden.",
                error_code="disallowed_origin",
            )

        # Cookie-authenticated state mutations require explicit Origin or same-origin Fetch Metadata
        upper_method = method.strip().upper()
        if has_session_cookie and upper_method in _STATE_CHANGING_METHODS:
            has_same_origin_signal = (
                normalized_origin is not None or normalized_fetch_site == "same-origin"
            )
            if not has_same_origin_signal:
                raise AccessPolicyError(
                    "Cookie-authenticated state-changing requests require a verified Origin or same-origin Fetch Metadata.",
                    error_code="missing_csrf_origin",
                )

        return authority

    def validate_request(self, request: Request) -> ParsedAuthority:
        """Validate a Starlette/FastAPI Request directly."""
        host_values = request.headers.getlist("host")
        origin_values = request.headers.getlist("origin")
        if len(origin_values) > 1:
            raise AccessPolicyError(
                "Duplicate Origin headers are not permitted.",
                error_code="disallowed_origin",
            )
        return self.validate_headers(
            method=request.method,
            host_header=host_values[0] if host_values else None,
            origin_header=origin_values[0] if origin_values else None,
            sec_fetch_site=request.headers.get("sec-fetch-site"),
            has_session_cookie=bool(request.cookies.get(self.session_cookie_name)),
            host_header_count=len(host_values),
        )


class AccessIntegrityMiddleware(BaseHTTPMiddleware):
    """
    ASGI middleware enforcing RequestIntegrityPolicy across incoming HTTP requests.
    """

    def __init__(self, app, policy: RequestIntegrityPolicy | None = None) -> None:
        super().__init__(app)
        self.policy = policy or RequestIntegrityPolicy()

    async def dispatch(self, request: Request, call_next) -> Response:
        try:
            self.policy.validate_request(request)
        except AccessPolicyError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail, "error_code": exc.error_code},
            )
        return await call_next(request)
