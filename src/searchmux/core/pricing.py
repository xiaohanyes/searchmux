"""4-term cost estimation formula, native-currency/count quota tracking, and pre-flight paid-call gate."""

from __future__ import annotations

import re
from typing import Any

from searchmux.core.models import CostInfo, PaidNotAllowedError
from searchmux.core.store import StateStore
from searchmux.providers.manifest import PricingTier, ProviderManifest

_COUNT_QUOTA_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(?:(?:credits?|cr|requests?|req|calls?)\s*)?/\s*(day|d|month|mo)\s*$",
    re.IGNORECASE,
)
_CURRENCY_QUOTA_RE = re.compile(
    r"^\s*(?:([\$¥￥])\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(USD|CNY|RMB|\$|¥|￥))\s*/\s*(day|d|month|mo)\s*$",
    re.IGNORECASE,
)


def _normalize_period(raw: str) -> str:
    p = raw.strip().lower()
    return "day" if p in ("day", "d") else "month"


def _normalize_currency(raw: str) -> str:
    c = raw.strip().upper()
    if c in ("$", "USD"):
        return "USD"
    if c in ("¥", "￥", "CNY", "RMB"):
        return "CNY"
    return c


def parse_quota_spec(spec: str) -> tuple[float, str, str | None] | None:
    """Parse count/credit quotas ('1000/day', '100000/month') or currency pools ('10 USD/month', '¥20/day').

    Returns (limit_value, period, currency_or_none).
    """
    text = (spec or "").strip()
    if not text:
        return None
    cm = _CURRENCY_QUOTA_RE.match(text)
    if cm:
        if cm.group(1):
            currency = _normalize_currency(cm.group(1))
            amount = float(cm.group(2))
        else:
            amount = float(cm.group(3))
            currency = _normalize_currency(cm.group(4))
        return amount, _normalize_period(cm.group(5)), currency
    m = _COUNT_QUOTA_RE.match(text)
    if m:
        return float(m.group(1)), _normalize_period(m.group(2)), None
    return None


def parse_quota(spec: str) -> tuple[float, str] | None:
    """Parse quota strings like '1000/day', '1000/month', or '10 USD/month' -> (limit, period)."""
    parsed = parse_quota_spec(spec)
    if parsed is None:
        return None
    return parsed[0], parsed[1]


def quota_unit_for_manifest(manifest: ProviderManifest) -> str:
    """Return human-readable unit for ledger `quota_units` (e.g. 'USD', 'CNY', 'credit', or 'request')."""
    if manifest.quota.account:
        parsed = parse_quota_spec(manifest.quota.account)
        if parsed is not None and parsed[2] is not None:
            return parsed[2]
    return manifest.pricing.unit or "request"


def legacy_quota_unit_for_manifest(manifest: ProviderManifest) -> str:
    """Return the built-in manifest's default unit for interpreting legacy ledger rows with empty quota_unit."""
    if manifest.quota.default_account:
        parsed = parse_quota_spec(manifest.quota.default_account)
        if parsed is not None and parsed[2] is not None:
            return parsed[2]
    return manifest.pricing.unit or "request"


def quota_config_warning(manifest: ProviderManifest) -> str | None:
    """Return a human-readable warning if `manifest.quota.account` is malformed or currency-mismatched."""
    spec = (manifest.quota.account or "").strip()
    if not spec:
        return None
    parsed = parse_quota_spec(spec)
    if parsed is None:
        return (
            f"{manifest.id}: invalid free_quota '{spec}' "
            "(expected e.g. '1000/day', '2000/month', '10 USD/month', or '50 CNY/month')"
        )
    _limit, _period, quota_currency = parsed
    if quota_currency is not None and quota_currency != manifest.pricing.currency.upper():
        return (
            f"{manifest.id}: free_quota currency '{quota_currency}' does not match provider billing currency "
            f"'{manifest.pricing.currency.upper()}' (no FX conversion applied; set quota in {manifest.pricing.currency.upper()} or by count)"
        )
    return None


def get_quota_status(
    manifest: ProviderManifest,
    *,
    store: StateStore | None,
    allow_paid: bool,
    now: float | None = None,
) -> dict[str, Any]:
    """Return current-period quota status (period, unit/currency, limit, used, remaining, allow_paid)."""
    spec = (manifest.quota.account or "").strip()
    parsed = parse_quota_spec(spec) if spec else None
    unit = quota_unit_for_manifest(manifest)
    warning = quota_config_warning(manifest)

    status: dict[str, Any] = {
        "anonymous": manifest.quota.anonymous or None,
        "account": spec or None,
        "consume_order": manifest.quota.consume_order,
        "period": None,
        "unit": unit,
        "limit": None,
        "used": None,
        "remaining": None,
        "allow_paid": allow_paid,
    }
    if parsed is not None and warning is None:
        limit_units, period, quota_currency = parsed
        effective_unit = quota_currency or (manifest.pricing.unit or "request")
        used_units = (
            store.sum_recent_quota_units(
                manifest.id,
                period=period,
                mode="keyed",
                quota_unit=effective_unit,
                include_legacy_empty=(effective_unit == legacy_quota_unit_for_manifest(manifest)),
                now=now,
            )
            if store is not None
            else 0.0
        )
        status["period"] = period
        status["unit"] = effective_unit
        status["limit"] = round(limit_units, 6)
        status["used"] = round(used_units, 6)
        status["remaining"] = round(max(0.0, limit_units - used_units), 6)
    if warning:
        status["warning"] = warning
    return status


def compute_tier_cost(
    tier: PricingTier,
    *,
    results: int = 0,
    pages: int = 0,
    tokens: int = 0,
    quality: str = "balanced",
) -> float:
    """Evaluate: base*mult + max(0, results - included)*per_result + pages*per_page + tokens*per_token."""
    multiplier = tier.quality_multipliers.get(quality.lower(), 1.0)
    extra_results = max(0, int(results) - int(tier.included))
    total = (
        tier.base * multiplier
        + extra_results * tier.per_result
        + max(0, int(pages)) * tier.per_page
        + max(0, int(tokens)) * tier.per_token
    )
    return round(max(0.0, total), 6)


def compute_quota_units(
    tier: PricingTier,
    *,
    operation: str,
    pages: int = 0,
    quality: str = "balanced",
) -> float:
    """Compute free-tier quota consumption units (e.g. credits for Tavily, requests otherwise)."""
    multiplier = tier.quality_multipliers.get(quality.lower(), 1.0)
    if tier.quota_units_base > 0.0 or tier.quota_units_per_page > 0.0:
        units = tier.quota_units_base * multiplier + max(0, int(pages)) * tier.quota_units_per_page
        return round(max(0.0, units), 6)
    if (
        operation == "op"
        and tier.base == 0.0
        and tier.per_result == 0.0
        and tier.per_page == 0.0
        and tier.per_token == 0.0
    ):
        return 0.0
    if operation == "fetch" and pages > 0:
        return float(pages)
    return 1.0


def estimate_cost(
    manifest: ProviderManifest,
    *,
    operation: str,
    mode: str,
    results: int = 0,
    pages: int = 0,
    tokens: int = 0,
    quality: str = "balanced",
    op_name: str | None = None,
    store: StateStore | None = None,
    now: float | None = None,
) -> CostInfo:
    """Estimate out-of-pocket cost before making an HTTP request (no FX conversion on quotas)."""
    pricing = manifest.pricing
    if operation == "search":
        tier = pricing.search
    elif operation == "fetch":
        tier = pricing.fetch
    elif operation == "op" and op_name:
        tier = pricing.ops.get(op_name.lower(), PricingTier())
    else:
        tier = PricingTier()

    catalog = compute_tier_cost(
        tier,
        results=results,
        pages=pages,
        tokens=tokens,
        quality=quality,
    )
    units = compute_quota_units(
        tier,
        operation=operation,
        pages=pages,
        quality=quality,
    )
    default_unit = pricing.unit or "request"

    if mode == "anonymous" and pricing.anonymous_free:
        return CostInfo(
            amount=0.0,
            currency=pricing.currency,
            estimated=True,
            catalog_amount=catalog,
            quota_units=units,
            quota_unit=default_unit,
        )

    # Check account free quota (count/credit units OR native-currency pool like '10 USD/month' / '50 CNY/month')
    if mode == "keyed" and manifest.quota.account and manifest.quota.consume_order == "free_first":
        parsed = parse_quota_spec(manifest.quota.account)
        if parsed is not None:
            limit_units, period, quota_currency = parsed
            if quota_currency is not None:
                # Match native billing currency directly with zero exchange-rate conversion.
                # If mismatched, fail safe (do not treat as free).
                if quota_currency != pricing.currency.upper():
                    return CostInfo(
                        amount=catalog,
                        currency=pricing.currency,
                        estimated=True,
                        catalog_amount=catalog,
                        quota_units=units,
                        quota_unit=default_unit,
                    )
                effective_units = round(catalog, 6)
                effective_unit = quota_currency
            else:
                effective_units = units
                effective_unit = default_unit

            used_units = (
                store.sum_recent_quota_units(
                    manifest.id,
                    period=period,
                    mode="keyed",
                    quota_unit=effective_unit,
                    include_legacy_empty=(effective_unit == legacy_quota_unit_for_manifest(manifest)),
                    now=now,
                )
                if store
                else 0.0
            )
            if used_units + effective_units <= limit_units + 1e-9:
                return CostInfo(
                    amount=0.0,
                    currency=pricing.currency,
                    estimated=True,
                    catalog_amount=catalog,
                    quota_units=effective_units,
                    quota_unit=effective_unit,
                )
            return CostInfo(
                amount=catalog,
                currency=pricing.currency,
                estimated=True,
                catalog_amount=catalog,
                quota_units=effective_units,
                quota_unit=effective_unit,
            )

    return CostInfo(
        amount=catalog,
        currency=pricing.currency,
        estimated=True,
        catalog_amount=catalog,
        quota_units=units,
        quota_unit=default_unit,
    )


def convert_currency(amount: float, from_currency: str, to_currency: str, *, usd_to_cny: float = 7.2) -> float:
    src = from_currency.upper()
    dst = to_currency.upper()
    if src == dst or amount == 0.0:
        return amount
    if src == "USD" and dst == "CNY":
        return amount * usd_to_cny
    if src == "CNY" and dst == "USD":
        return amount / usd_to_cny
    return amount


def check_paid_allowed(
    cost: CostInfo,
    *,
    provider: str,
    allow_paid: bool,
    free_only: bool = False,
) -> None:
    """Reject paid calls pre-flight unless allowed by config.toml (`allow_paid` or `[providers.<id>].allow_paid`) and not `--free`."""
    if cost.amount <= 0.0:
        return
    if free_only:
        raise PaidNotAllowedError(
            f"{provider}: paid call ({cost.amount:.6g} {cost.currency}) blocked by --free",
            provider=provider,
            cost=cost,
        )
    if not allow_paid:
        raise PaidNotAllowedError(
            f"{provider}: paid call ({cost.amount:.6g} {cost.currency}) blocked "
            f"(set [providers.{provider}].allow_paid = true or allow_paid = true in config.toml)",
            provider=provider,
            cost=cost,
        )
