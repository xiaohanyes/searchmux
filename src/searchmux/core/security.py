"""Security primitives: SSRF pre-flight URL guard and two-tier secret redaction."""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from searchmux.core.models import ExitCode, InputError

REDACTED = "[REDACTED]"
URL_REDACTED = "<redacted>"
_PROXY_USERINFO_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/@\s]+)@")

DEFAULT_PORTS = {"http": 80, "https": 443}
_LOOPBACK_NAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
})
_NUMERIC_HOST_RE = re.compile(
    r"^(?:0[xX][0-9a-fA-F]+|\d+)(?:\.(?:0[xX][0-9a-fA-F]+|\d+))*\.?$"
)
_PART_WIDTHS = {1: (32,), 2: (8, 24), 3: (8, 8, 16), 4: (8, 8, 8, 8)}

# RFC 2544 benchmark block widely used by sing-box / v2rayN / Clash fake-IP TUN proxies
FAKE_IP_NETWORK = ipaddress.IPv4Network("198.18.0.0/15")

_URL_CREDENTIAL_RE = re.compile(
    r"(?i)([?&](?:token|api_key|apikey|key|secret|password|sig|signature|"
    r"access_token|auth|session|sessionid|code)=)([^&\s]+)"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9\-._~+/]{12,}={0,2})")
_KEY_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Z0-9_]+_(?:API_KEY|KEY|TOKEN|SECRET))(\s*[=:]\s*)([^\s,;\"']+)"
)
_DIAGNOSTIC_KEYS = frozenset({"error", "errors", "message", "detail", "reason", "warning", "warnings"})


class _ResolveTimeout(Exception):
    pass


def is_fake_ip(address: str) -> bool:
    """Return True if address falls in the 198.18.0.0/15 fake-IP proxy range."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return isinstance(ip, ipaddress.IPv4Address) and ip in FAKE_IP_NETWORK


def _is_loopback_name(host: str) -> bool:
    name = host.rstrip(".").lower()
    return name in _LOOPBACK_NAMES or name.endswith(".localhost")


def _decode_legacy_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Decode legacy inet_aton spellings (127.1, 0177.0.0.1, 0x7f000001, 2130706433)."""
    text = host[:-1] if host.endswith(".") else host
    raw_parts = text.split(".")
    widths = _PART_WIDTHS.get(len(raw_parts))
    if widths is None:
        return None
    values: list[int] = []
    for part, width in zip(raw_parts, widths):
        try:
            if part.lower().startswith("0x"):
                value = int(part, 16)
            elif len(part) > 1 and part.startswith("0"):
                value = int(part, 8)
            else:
                value = int(part, 10)
        except ValueError:
            return None
        if value < 0 or value >= (1 << width):
            return None
        values.append(value)
    number = 0
    for value, width in zip(values, widths):
        number = (number << width) | value
    return ipaddress.IPv4Address(number)


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    candidate = host
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
        try:
            return ipaddress.ip_address(candidate)
        except ValueError as exc:
            raise InputError(f"Refusing URL with invalid IPv6 literal: {host}") from exc
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        pass
    if _NUMERIC_HOST_RE.match(host):
        addr = _decode_legacy_ipv4(host)
        if addr is None:
            raise InputError(f"Refusing URL with ambiguous numeric host: {host}")
        return addr
    return None


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _resolve_bounded(host: str, port: int, timeout: float) -> list[str]:
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            seen: list[str] = []
            for _fam, _typ, _proto, _canon, sockaddr in infos:
                addr = str(sockaddr[0])
                if addr not in seen:
                    seen.append(addr)
            outcome["addresses"] = seen
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=worker, name="searchmux-dns-guard", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise _ResolveTimeout()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("addresses", [])


def validate_url_syntax(url: str) -> tuple[str, str, int]:
    """Validate basic HTTP(S) syntax and reject embedded credentials."""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise InputError(f"Invalid URL: {url[:80]}") from exc
    scheme = (parts.scheme or "").lower()
    if scheme not in DEFAULT_PORTS:
        raise InputError(f"Unsupported URL scheme '{scheme or '(none)'}'; only http/https allowed")
    if parts.username is not None or parts.password is not None:
        raise InputError("Refusing URL containing embedded userinfo credentials")
    host = parts.hostname
    if not host:
        raise InputError("URL is missing a host")
    try:
        port = parts.port or DEFAULT_PORTS[scheme]
    except ValueError as exc:
        raise InputError("URL has an invalid port") from exc
    return scheme, host, port


def check_fetch_url(
    url: str,
    *,
    allow_private: bool = False,
    dns_timeout: float = 2.0,
) -> None:
    """Validate fetch target URL and block private/loopback hosts by default.

    Note: Because fetching executes on remote provider infrastructure, this is a
    pre-flight boundary against obvious private/loopback targets (plus post-fetch
    reported-URL recheck), not a substitute for provider-side egress isolation.
    """
    _scheme, host, port = validate_url_syntax(url)
    if allow_private:
        return

    literal = _parse_ip_literal(host)
    if literal is not None:
        if not _is_public_ip(literal):
            raise InputError(
                f"Refusing non-public target {host} ({literal}); pass --allow-private to override",
                exit_code=ExitCode.AUTH_OR_BALANCE,
            )
        return

    if _is_loopback_name(host):
        raise InputError(
            f"Refusing loopback target {host}; pass --allow-private to override",
            exit_code=ExitCode.AUTH_OR_BALANCE,
        )

    try:
        addresses = _resolve_bounded(host, port, dns_timeout)
    except _ResolveTimeout:
        raise InputError(
            f"Refusing {host}: DNS check timed out after {dns_timeout:.1f}s (pass --allow-private to override)",
            exit_code=ExitCode.AUTH_OR_BALANCE,
        ) from None
    except (socket.gaierror, UnicodeError, OSError):
        # Host does not resolve locally (provider resolves on its own network)
        return

    for addr in addresses:
        if is_fake_ip(addr):
            # Local transparent proxy fake-IP (198.18.x.x) represents a proxied external domain
            continue
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            raise InputError(f"Refusing {host}: unparseable DNS answer {addr!r}") from None
        if not _is_public_ip(ip):
            raise InputError(
                f"Refusing {host}: resolves to non-public address {ip} (pass --allow-private to override)",
                exit_code=ExitCode.AUTH_OR_BALANCE,
            )


def safe_error_body(
    status_code: int,
    body: str,
    *,
    sensitive_statuses: Iterable[int] = (),
    request_id: str | None = None,
    max_len: int = 240,
) -> str:
    """Format an upstream HTTP error body safely, dropping sensitive bodies (e.g. AnySearch 402)."""
    if status_code in set(sensitive_statuses):
        suffix = f" (request_id={request_id})" if request_id else ""
        return f"HTTP {status_code}: response body omitted for credential safety{suffix}"
    snippet = " ".join((body or "").split())[:max_len]
    suffix = f" [request_id={request_id}]" if request_id else ""
    return f"HTTP {status_code}: {snippet}{suffix}" if snippet else f"HTTP {status_code}{suffix}"


def scrub_exact_secrets(text: str, secret_values: Iterable[str]) -> str:
    """Remove only exact configured credential values (preserves legitimate signed URLs)."""
    out = text or ""
    for secret in secret_values:
        if secret and secret in out:
            out = out.replace(secret, REDACTED)
    return out


def scrub_diagnostic(text: str, secret_values: Iterable[str] = ()) -> str:
    """Aggressive redaction for error messages, attempt trails, and stderr logs."""
    out = scrub_exact_secrets(str(text or ""), secret_values)
    out = _KEY_ASSIGN_RE.sub(r"\1\2" + REDACTED, out)
    out = _BEARER_RE.sub(r"\1" + REDACTED, out)
    return _URL_CREDENTIAL_RE.sub(r"\1" + URL_REDACTED, out)


def _scrub_diagnostic_tree(value: Any, secret_values: list[str]) -> Any:
    if isinstance(value, str):
        return scrub_diagnostic(value, secret_values)
    if isinstance(value, Mapping):
        return {k: _scrub_diagnostic_tree(v, secret_values) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_diagnostic_tree(v, secret_values) for v in value]
    return value


def redact_url_userinfo(url: str) -> str:
    """Mask embedded `user:pass@` credentials in proxy or service URLs."""
    text = (url or "").strip()
    if not text or "@" not in text:
        return text
    try:
        parts = urlsplit(text)
        if parts.username is not None or parts.password is not None:
            host = parts.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            netloc = f"***@{host}"
            if parts.port is not None:
                netloc = f"{netloc}:{parts.port}"
            return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except ValueError:
        pass
    return _PROXY_USERINFO_RE.sub(r"\1***@", text)


def scrub_payload(payload: Any, secret_values: Iterable[str] = ()) -> Any:
    """Scrub diagnostic subtrees and proxy credentials while leaving result URLs intact."""
    secrets = list(secret_values)
    if isinstance(payload, Mapping):
        out: dict[Any, Any] = {}
        for key, value in payload.items():
            if isinstance(key, str) and key in _DIAGNOSTIC_KEYS:
                out[key] = _scrub_diagnostic_tree(value, secrets)
            elif key == "attempts" and isinstance(value, (list, tuple)):
                out[key] = [_scrub_diagnostic_tree(item, secrets) for item in value]
            elif key == "proxy_env" and isinstance(value, Mapping):
                out[key] = {k: redact_url_userinfo(str(v)) for k, v in value.items()}
            else:
                out[key] = scrub_payload(value, secrets)
        return out
    if isinstance(payload, (list, tuple)):
        return [scrub_payload(item, secrets) for item in payload]
    return payload
