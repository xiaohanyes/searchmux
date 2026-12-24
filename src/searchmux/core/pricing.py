"""4-term cost estimation formula and pre-flight paid-call gate."""

from __future__ import annotations

import re

from searchmux.core.models import CostInfo, PaidNotAllowedError
from searchmux.core.store import StateStore
from searchmux.providers.manifest import PricingTier, ProviderManifest

_COUNT_QUOTA_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*/\s*(day|month)\s*$", re.IGNORECASE)
_CURRENCY_QUOTA_RE = re.compile(
    r"^\s*(?:(\$)\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(USD|CNY))\s*/\s*(day|month)\s*$",
    re.IGNORECASE,
)


def parse_quota_spec(spec: str) -> tuple[float, str, str | None] | None:
    """Parse count/credit quotas ('1000/month') or currency credit pools ('10 USD/month', '$10/month').

    Returns (limit_value, period, currency_or_none).
    """
    text = spec or ""
    cm = _CURRENCY_QUOTA_RE.match(text)
    if cm:
        if cm.group(1) == "$":
            amount = float(cm.group(2))
            currency = "USD"
        else:
            amount = float(cm.group(3))
            currency = cm.group(4).upper()
        return amount, cm.group(5).lower(), currency
    m = _COUNT_QUOTA_RE.match(text)
    if m:
        return float(m.group(1)), m.group(2).lower(), None
    return None


def parse_quota(spec: str) -> tuple[float, str] | None:
    """Parse quota strings like '1000/day', '1000/month', or '10 USD/month' -> (limit, period)."""
    parsed = parse_quota_spec(spec)
    if parsed is None:
        return None
    return parsed[0], parsed[1]


def quota_unit_for_manifest(manifest: ProviderManifest) -> str:
    """Return human-readable unit for ledger `quota_units` (e.g. 'USD', 'credit', or 'request')."""
    if manifest.quota.account:
        parsed = parse_quota_spec(manifest.quota.account)
        if parsed is not None and parsed[2] is not None:
            return parsed[2]
    return manifest.pricing.unit or "request"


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
    """Estimate out-of-pocket cost before making an HTTP request."""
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

    if mode == "anonymous" and pricing.anonymous_free:
        return CostInfo(
            amount=0.0,
            currency=pricing.currency,
            estimated=True,
            catalog_amount=catalog,
            quota_units=units,
        )

    # Check account free quota (count/credit units OR currency credit pool like '10 USD/month')
    if mode == "keyed" and manifest.quota.account and manifest.quota.consume_order == "free_first":
        parsed = parse_quota_spec(manifest.quota.account)
        if parsed is not None:
            limit_units, period, quota_currency = parsed
            effective_units = (
                round(convert_currency(catalog, pricing.currency, quota_currency), 6)
                if quota_currency is not None
                else units
            )
            used_units = (
                store.sum_recent_quota_units(manifest.id, period=period, mode="keyed", now=now)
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
                )
            return CostInfo(
                amount=catalog,
                currency=pricing.currency,
                estimated=True,
                catalog_amount=catalog,
                quota_units=effective_units,
            )

    return CostInfo(
        amount=catalog,
        currency=pricing.currency,
        estimated=True,
        catalog_amount=catalog,
        quota_units=units,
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
    """Reject paid calls pre-flight unless allowed by config.toml (`allow_paid = true`) and not `--free`."""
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
            "(set allow_paid = true in config.toml to enable paid providers)",
            provider=provider,
            cost=cost,
        )
