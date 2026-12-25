"""Declarative TOML manifest schema and loader for providers."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

VALID_CAPABILITIES = frozenset({"search", "fetch"})
VALID_CORPUS = frozenset({"general", "docs"})
VALID_REGIONS = frozenset({"cn", "global"})
VALID_AUTH_MODES = frozenset({"anonymous", "keyed"})


class ManifestError(ValueError):
    """Raised when a provider manifest.toml is invalid."""


@dataclass(slots=True)
class AuthSpec:
    modes: tuple[str, ...] = ("keyed",)
    default: str = "keyed"
    prefer_free: bool = False
    type: str = "bearer"  # bearer | header | query | none
    header_name: str = "Authorization"
    header_prefix: str = "Bearer "
    query_param: str = "api_key"
    keyless_headers: dict[str, str] = field(default_factory=dict)
    _provider_id: str = ""
    _config_keys: dict[str, str] = field(default_factory=dict, repr=False)

    def api_key(self) -> str:
        """Resolve API key exclusively from credentials.toml [keys]."""
        if self._provider_id and self._provider_id in self._config_keys:
            return self._config_keys[self._provider_id].strip()
        return ""

    def bind_keys(self, provider_id: str, config_keys: dict[str, str]) -> None:
        self._provider_id = provider_id.strip().lower()
        self._config_keys = config_keys

    def supports_anonymous(self) -> bool:
        return "anonymous" in self.modes

    def supports_keyed(self) -> bool:
        return "keyed" in self.modes

    def is_keyed_only(self) -> bool:
        return self.supports_keyed() and not self.supports_anonymous()

    def is_configured(self) -> bool:
        return bool(self.api_key()) or self.supports_anonymous()


@dataclass(slots=True)
class QuotaSpec:
    anonymous: str = ""
    account: str = ""
    consume_order: str = "free_first"  # free_first | paid_first
    overage: str = ""
    default_account: str = ""


@dataclass(slots=True)
class PricingTier:
    base: float = 0.0
    included: int = 0
    per_result: float = 0.0
    per_page: float = 0.0
    per_token: float = 0.0
    quota_units_base: float = 0.0
    quota_units_per_page: float = 0.0
    quality_multipliers: dict[str, float] = field(default_factory=dict)


@dataclass(slots=True)
class PricingSpec:
    currency: str = "USD"
    unit: str = "request"
    anonymous_free: bool = True
    list_price: float | None = None
    search: PricingTier = field(default_factory=PricingTier)
    fetch: PricingTier = field(default_factory=PricingTier)
    ops: dict[str, PricingTier] = field(default_factory=dict)


@dataclass(slots=True)
class TimeoutSpec:
    search: float = 20.0
    fetch: float = 20.0
    op: float = 20.0


@dataclass(slots=True)
class LimitSpec:
    max_results: int = 20
    max_query_chars: int = 0
    max_url_chars: int = 0


@dataclass(slots=True)
class SafetySpec:
    sensitive_error_statuses: tuple[int, ...] = ()


@dataclass(slots=True)
class ProviderManifest:
    id: str
    display_name: str
    capabilities: tuple[str, ...]
    corpus: str = "general"
    ops: tuple[str, ...] = ()
    ops_help: dict[str, str] = field(default_factory=dict)
    region: str = "global"
    base_url: str = ""
    probe_path: str = "/"
    priority: int = 100
    auth: AuthSpec = field(default_factory=AuthSpec)
    quota: QuotaSpec = field(default_factory=QuotaSpec)
    pricing: PricingSpec = field(default_factory=PricingSpec)
    timeouts: TimeoutSpec = field(default_factory=TimeoutSpec)
    limits: LimitSpec = field(default_factory=LimitSpec)
    safety: SafetySpec = field(default_factory=SafetySpec)
    source_path: Path | None = None
    builtin: bool = True

    def supports(self, capability: str) -> bool:
        return capability in self.capabilities

    def supports_op(self, op_name: str) -> bool:
        return op_name in self.ops

    def to_summary(
        self,
        *,
        enabled: bool = True,
        health: dict[str, Any] | None = None,
        allow_paid: bool | None = None,
        quota_status: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        quota_payload: dict[str, Any] = (
            dict(quota_status)
            if quota_status is not None
            else {
                "anonymous": self.quota.anonymous or None,
                "account": self.quota.account or None,
                "consume_order": self.quota.consume_order,
            }
        )
        summary: dict[str, Any] = {
            "id": self.id,
            "display_name": self.display_name,
            "enabled": enabled,
            "priority": self.priority,
            "capabilities": list(self.capabilities),
            "corpus": self.corpus,
            "ops": list(self.ops),
            "region": self.region,
            "base_url": self.base_url,
            "auth": {
                "modes": list(self.auth.modes),
                "default": self.auth.default,
                "has_key": bool(self.auth.api_key()),
                "configured": self.auth.is_configured(),
            },
            "quota": quota_payload,
            "pricing": {
                "currency": self.pricing.currency,
                "unit": self.pricing.unit,
                "search_base": self.pricing.search.base,
                "fetch_per_page": self.pricing.fetch.per_page or self.pricing.fetch.base,
            },
            "timeouts": {
                "search": self.timeouts.search,
                "fetch": self.timeouts.fetch,
            },
            "builtin": self.builtin,
            "health": health,
        }
        if allow_paid is not None:
            summary["allow_paid"] = allow_paid
        return summary


def _parse_tier(raw: dict[str, Any] | None) -> PricingTier:
    if not isinstance(raw, dict):
        return PricingTier()
    mults: dict[str, float] = {}
    if isinstance(raw.get("quality_multipliers"), dict):
        for k, v in raw["quality_multipliers"].items():
            mults[str(k).lower()] = float(v)
    return PricingTier(
        base=float(raw.get("base", 0.0)),
        included=int(raw.get("included", 0)),
        per_result=float(raw.get("per_result", 0.0)),
        per_page=float(raw.get("per_page", 0.0)),
        per_token=float(raw.get("per_token", 0.0)),
        quota_units_base=float(raw.get("quota_units_base", 0.0)),
        quota_units_per_page=float(raw.get("quota_units_per_page", 0.0)),
        quality_multipliers=mults,
    )


def parse_manifest(data: dict[str, Any], *, source_path: Path | None = None, builtin: bool = True) -> ProviderManifest:
    """Validate and construct a ProviderManifest from parsed TOML dict."""
    pid = str(data.get("id", "")).strip().lower()
    if not pid:
        raise ManifestError(f"Manifest missing required 'id' ({source_path})")

    caps = tuple(str(c).strip().lower() for c in data.get("capabilities", []) if str(c).strip())
    if not caps or any(c not in VALID_CAPABILITIES for c in caps):
        raise ManifestError(f"Provider '{pid}': invalid capabilities {caps!r}")

    corpus = str(data.get("corpus", "general")).strip().lower()
    if corpus not in VALID_CORPUS:
        raise ManifestError(f"Provider '{pid}': invalid corpus {corpus!r}")

    region = str(data.get("region", "global")).strip().lower()
    if region not in VALID_REGIONS:
        raise ManifestError(f"Provider '{pid}': invalid region {region!r}")

    base_url = str(data.get("base_url", "")).strip().rstrip("/")
    if not base_url.startswith(("http://", "https://")):
        raise ManifestError(f"Provider '{pid}': base_url must start with http:// or https://")

    raw_auth = data.get("auth") or {}
    auth_modes = tuple(str(m).strip().lower() for m in raw_auth.get("modes", ["keyed"]) if str(m).strip())
    if not auth_modes or any(m not in VALID_AUTH_MODES for m in auth_modes):
        raise ManifestError(f"Provider '{pid}': invalid auth.modes {auth_modes!r}")
    auth_default = str(raw_auth.get("default", auth_modes[0])).strip().lower()
    if auth_default not in auth_modes:
        auth_default = auth_modes[0]
    keyless_headers = {str(k): str(v) for k, v in (raw_auth.get("keyless_headers") or {}).items()}
    auth = AuthSpec(
        modes=auth_modes,
        default=auth_default,
        prefer_free=bool(raw_auth.get("prefer_free", False)),
        type=str(raw_auth.get("type", "bearer")).strip().lower(),
        header_name=str(raw_auth.get("header_name", "Authorization")),
        header_prefix=str(raw_auth.get("header_prefix", "Bearer ")),
        query_param=str(raw_auth.get("query_param", "api_key")),
        keyless_headers=keyless_headers,
        _provider_id=pid,
    )

    raw_quota = data.get("quota") or {}
    account_spec = str(raw_quota.get("account", "")).strip()
    quota = QuotaSpec(
        anonymous=str(raw_quota.get("anonymous", "")).strip(),
        account=account_spec,
        consume_order=str(raw_quota.get("consume_order", "free_first")).strip().lower(),
        overage=str(raw_quota.get("overage", "")).strip(),
        default_account=account_spec,
    )

    raw_pricing = data.get("pricing") or {}
    op_tiers: dict[str, PricingTier] = {}
    if isinstance(raw_pricing.get("ops"), dict):
        for op_name, tier_raw in raw_pricing["ops"].items():
            op_tiers[str(op_name).strip().lower()] = _parse_tier(tier_raw)
    pricing = PricingSpec(
        currency=str(raw_pricing.get("currency", "USD")).strip().upper(),
        unit=str(raw_pricing.get("unit", "request")).strip().lower(),
        anonymous_free=bool(raw_pricing.get("anonymous_free", True)),
        list_price=float(raw_pricing["list_price"]) if "list_price" in raw_pricing else None,
        search=_parse_tier(raw_pricing.get("search")),
        fetch=_parse_tier(raw_pricing.get("fetch")),
        ops=op_tiers,
    )

    default_timeout = 8.0 if region == "cn" else 20.0
    raw_timeouts = data.get("timeouts") or {}
    timeouts = TimeoutSpec(
        search=float(raw_timeouts.get("search", default_timeout)),
        fetch=float(raw_timeouts.get("fetch", default_timeout)),
        op=float(raw_timeouts.get("op", default_timeout)),
    )

    raw_limits = data.get("limits") or {}
    limits = LimitSpec(
        max_results=int(raw_limits.get("max_results", 20)),
        max_query_chars=int(raw_limits.get("max_query_chars", 0)),
        max_url_chars=int(raw_limits.get("max_url_chars", 0)),
    )

    raw_safety = data.get("safety") or {}
    sensitive_statuses = tuple(int(s) for s in raw_safety.get("sensitive_error_statuses", []))
    safety = SafetySpec(sensitive_error_statuses=sensitive_statuses)

    ops = tuple(str(o).strip().lower() for o in data.get("ops", []) if str(o).strip())
    raw_ops_help = data.get("ops_help") or {}
    ops_help = {str(k).strip().lower(): str(v).strip() for k, v in raw_ops_help.items()} if isinstance(raw_ops_help, dict) else {}

    return ProviderManifest(
        id=pid,
        display_name=str(data.get("display_name", pid)),
        capabilities=caps,
        corpus=corpus,
        ops=ops,
        ops_help=ops_help,
        region=region,
        base_url=base_url,
        probe_path=str(data.get("probe_path", "/")),
        priority=int(data.get("priority", 100)),
        auth=auth,
        quota=quota,
        pricing=pricing,
        timeouts=timeouts,
        limits=limits,
        safety=safety,
        source_path=source_path,
        builtin=builtin,
    )


def load_manifest_file(path: Path, *, builtin: bool = True) -> ProviderManifest:
    with path.open("rb") as fh:
        data = tomllib.load(fh)
    if not isinstance(data, dict):
        raise ManifestError(f"Manifest must be a TOML table: {path}")
    return parse_manifest(data, source_path=path, builtin=builtin)
