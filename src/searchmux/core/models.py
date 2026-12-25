"""Core data models, exit codes, and error classification."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Any


class ExitCode(IntEnum):
    """Fixed CLI exit codes per contract."""

    OK = 0
    EMPTY = 2
    ALL_FAILED = 3
    AUTH_OR_BALANCE = 4
    PAID_DISABLED = 5


class ErrorKind(str, Enum):
    """Strict failure taxonomy separating fatal vs fallback-eligible errors."""

    # Fatal errors: stop immediately in pin/explicit chain (never fallback)
    AUTH_ERROR = "auth_error"            # 401 / keyed 403 / missing key in pin mode
    BALANCE_ERROR = "balance_error"      # 402 payment required / insufficient balance
    BAD_REQUEST = "bad_request"          # 400 invalid request / bad user input
    PAID_DISABLED = "paid_disabled"      # Paid call blocked by allow_paid = false in config.toml

    # Fallback-eligible errors: continue chain in auto/--chain (still stop in --use pin)
    RATE_LIMIT = "rate_limit"            # 429
    SERVER_ERROR = "server_error"        # 5xx
    TIMEOUT = "timeout"                  # connect/read/chain deadline timeout
    NETWORK_ERROR = "network_error"      # DNS / TLS / connection refused
    MALFORMED_RESPONSE = "malformed_response"  # missing/null results container, invalid JSON
    POLICY_REJECTED = "policy_rejected"  # e.g., DeepSeek fetch 403/404 target rejected
    UPSTREAM_ERROR = "upstream_error"    # Other provider-side runtime failures


FATAL_ERROR_KINDS = frozenset({
    ErrorKind.AUTH_ERROR,
    ErrorKind.BALANCE_ERROR,
    ErrorKind.BAD_REQUEST,
    ErrorKind.PAID_DISABLED,
})

# Target-page rejections (403/404/422 paywall/anti-bot) should fall back to another
# provider for the current URL, but must NEVER poison the provider's circuit breaker.
CIRCUIT_BREAKER_EXEMPT_KINDS = frozenset({
    ErrorKind.POLICY_REJECTED,
})


class InputError(Exception):
    """User CLI input or configuration error (maps to ExitCode.AUTH_OR_BALANCE or 3/4)."""

    def __init__(self, message: str, *, exit_code: ExitCode = ExitCode.AUTH_OR_BALANCE) -> None:
        super().__init__(message)
        self.exit_code = exit_code


class PaidNotAllowedError(Exception):
    """Raised pre-flight when a paid call is blocked by allow_paid = false or --free."""

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        cost: CostInfo,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.cost = cost


class ProviderError(Exception):
    """Structured error raised by a provider adapter."""

    def __init__(
        self,
        message: str,
        *,
        kind: ErrorKind,
        provider: str,
        status_code: int | None = None,
        request_id: str | None = None,
        fallback_eligible: bool | None = None,
        circuit_breaker_eligible: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.provider = provider
        self.status_code = status_code
        self.request_id = request_id
        self.fallback_eligible = (
            kind not in FATAL_ERROR_KINDS
            if fallback_eligible is None
            else fallback_eligible
        )
        self.circuit_breaker_eligible = (
            self.fallback_eligible and (kind not in CIRCUIT_BREAKER_EXEMPT_KINDS)
            if circuit_breaker_eligible is None
            else circuit_breaker_eligible
        )


@dataclass(slots=True)
class CostInfo:
    """Cost metadata attached to every response."""

    amount: float
    currency: str
    estimated: bool = True
    catalog_amount: float | None = None
    quota_units: float = 1.0
    quota_unit: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "amount": round(self.amount, 6),
            "currency": self.currency,
            "estimated": self.estimated,
        }


@dataclass(slots=True)
class AttemptRecord:
    """Per-provider execution trace entry."""

    provider: str
    outcome: str
    mode: str | None = None
    latency_ms: int | None = None
    status_code: int | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "provider": self.provider,
            "outcome": self.outcome,
        }
        if self.mode is not None:
            data["mode"] = self.mode
        if self.latency_ms is not None:
            data["latency_ms"] = self.latency_ms
        if self.status_code is not None:
            data["status_code"] = self.status_code
        if self.error is not None:
            data["error"] = self.error
        return data


@dataclass(slots=True)
class SearchRequest:
    query: str
    limit: int = 5
    quality: str = "balanced"  # fast | balanced | deep
    site: str | None = None
    recency: str | None = None  # day | week | month | year
    lang: str | None = None
    region: str | None = None
    provider_opts: dict[str, str] = field(default_factory=dict)
    use: str | None = None
    chain: list[str] | None = None
    fanout: bool = False
    no_key: bool = False
    prefer_free: bool = False
    direct: bool = False
    no_cache: bool = False
    raw: bool = False


@dataclass(slots=True)
class FetchRequest:
    url: str
    provider_opts: dict[str, str] = field(default_factory=dict)
    use: str | None = None
    chain: list[str] | None = None
    no_key: bool = False
    prefer_free: bool = False
    direct: bool = False
    no_cache: bool = False
    allow_private: bool = False
    raw: bool = False
    max_chars: int | None = None
    offset: int = 0


@dataclass(slots=True)
class OpRequest:
    provider: str
    op: str
    url: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    no_key: bool = False
    prefer_free: bool = False
    direct: bool = False


@dataclass(slots=True)
class SearchItem:
    provider: str
    title: str
    url: str
    snippet: str
    published: str | None = None
    score: float | None = None
    via: str | None = None
    content: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "provider": self.provider,
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "published": self.published,
            "score": self.score,
            "via": self.via,
        }
        if self.content is not None:
            data["content"] = self.content
        return data


@dataclass(slots=True)
class FetchItem:
    provider: str
    url: str
    title: str
    content: str
    meta: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "provider": self.provider,
            "url": self.url,
            "title": self.title,
            "content": self.content,
        }
        if self.meta:
            data["meta"] = self.meta
        return data


@dataclass(slots=True)
class SearchResponse:
    ok: bool
    provider: str | None
    mode: str | None
    latency_ms: int
    cost: CostInfo
    cached: bool = False
    attempts: list[AttemptRecord] = field(default_factory=list)
    results: list[SearchItem] = field(default_factory=list)
    raw: Any = None
    meta: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    exit_code: ExitCode = ExitCode.OK

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "provider": self.provider,
            "mode": self.mode,
            "latency_ms": self.latency_ms,
            "cost": self.cost.to_dict(),
            "attempts": [a.to_dict() for a in self.attempts],
        }
        if self.cached:
            payload["cached"] = True
        if self.raw is not None:
            payload["raw"] = self.raw
        else:
            payload["results"] = [r.to_dict() for r in self.results]
        if self.meta:
            payload["meta"] = self.meta
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass(slots=True)
class FetchResponse:
    ok: bool
    provider: str | None
    mode: str | None
    latency_ms: int
    cost: CostInfo
    cached: bool = False
    attempts: list[AttemptRecord] = field(default_factory=list)
    result: FetchItem | None = None
    raw: Any = None
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    exit_code: ExitCode = ExitCode.OK

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "provider": self.provider,
            "mode": self.mode,
            "latency_ms": self.latency_ms,
            "cached": self.cached,
            "cost": self.cost.to_dict(),
            "attempts": [a.to_dict() for a in self.attempts],
        }
        if self.raw is not None:
            payload["raw"] = self.raw
        else:
            payload["result"] = self.result.to_dict() if self.result else None
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass(slots=True)
class OpResponse:
    ok: bool
    provider: str
    op: str
    mode: str | None
    latency_ms: int
    cost: CostInfo
    data: Any = None
    attempts: list[AttemptRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    exit_code: ExitCode = ExitCode.OK

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "provider": self.provider,
            "op": self.op,
            "mode": self.mode,
            "latency_ms": self.latency_ms,
            "cost": self.cost.to_dict(),
            "attempts": [a.to_dict() for a in self.attempts],
            "data": self.data,
        }
        if self.warnings:
            payload["warnings"] = list(self.warnings)
        if self.error is not None:
            payload["error"] = self.error
        return payload
