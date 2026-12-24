"""Tests for 4-term pricing formula, paid-call gate, and SQLite state store."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from searchmux.core.models import CostInfo, PaidNotAllowedError
from searchmux.core.pricing import check_paid_allowed, compute_tier_cost, estimate_cost
from searchmux.core.store import StateStore
from searchmux.providers.manifest import PricingTier
from searchmux.providers.registry import ProviderRegistry


def test_four_term_pricing_formula() -> None:
    tier = PricingTier(
        base=0.007,
        included=10,
        per_result=0.001,
        per_page=0.001,
        per_token=0.000001,
        quality_multipliers={"fast": 0.5, "balanced": 1.0, "deep": 2.0},
    )
    # 5 results + 1 page, balanced: 0.007 + 0 + 0.001 = 0.008
    assert compute_tier_cost(tier, results=5, pages=1, quality="balanced") == 0.008
    # 15 results + 2 pages + 1000 tokens, deep: 0.007*2 + 5*0.001 + 2*0.001 + 0.001 = 0.022
    assert compute_tier_cost(tier, results=15, pages=2, tokens=1000, quality="deep") == 0.022


def test_builtin_provider_pricing_matches_research_doc(tmp_path: Path) -> None:
    reg = ProviderRegistry()
    store = StateStore(tmp_path / "state.db")

    # DeepSeek: search 0.005 CNY + fetch 0.005 CNY = 0.010 CNY
    ds = reg.get("deepseek").manifest
    ds_s = estimate_cost(ds, operation="search", mode="keyed", results=5, store=store)
    ds_f = estimate_cost(ds, operation="fetch", mode="keyed", pages=1, store=store)
    assert ds_s.currency == "CNY" and ds_s.amount == 0.005
    assert ds_f.currency == "CNY" and ds_f.amount == 0.005

    # Tavily: anonymous is $0; keyed within 1000/month free_first is $0;
    # catalog basic = $0.008, deep = $0.016, extract 1 page = $0.0016 -> basic+extract = $0.0096
    tv = reg.get("tavily").manifest
    assert estimate_cost(tv, operation="search", mode="anonymous", results=5, store=store).amount == 0.0
    tv_basic = estimate_cost(tv, operation="search", mode="keyed", results=5, quality="balanced", store=store)
    tv_deep = estimate_cost(tv, operation="search", mode="keyed", results=5, quality="deep", store=store)
    tv_fetch = estimate_cost(tv, operation="fetch", mode="keyed", pages=1, store=store)
    assert tv_basic.catalog_amount == 0.008
    assert tv_deep.catalog_amount == 0.016
    assert tv_fetch.catalog_amount == 0.0016
    assert round((tv_basic.catalog_amount or 0) + (tv_fetch.catalog_amount or 0), 4) == 0.0096

    # AnySearch: anonymous is $0; keyed within 1000/day free_first is $0 ($0.003 catalog/overage); ops are $0
    any_m = reg.get("anysearch").manifest
    assert estimate_cost(any_m, operation="search", mode="anonymous", results=5, store=store).amount == 0.0
    any_free = estimate_cost(any_m, operation="search", mode="keyed", results=5, store=store)
    assert any_free.amount == 0.0 and any_free.catalog_amount == 0.003
    store.record_usage(
        provider="anysearch",
        op="search",
        mode="keyed",
        ok=True,
        latency_ms=100,
        cost_amount=0.0,
        cost_currency="USD",
        quota_units=1000.0,
    )
    assert estimate_cost(any_m, operation="search", mode="keyed", results=5, store=store).amount == 0.003
    assert estimate_cost(any_m, operation="op", op_name="domains", mode="keyed", store=store).amount == 0.0
    assert estimate_cost(any_m, operation="op", op_name="sub-domains", mode="keyed", store=store).amount == 0.0


def test_paid_guard_blocks_when_allow_paid_false_or_free_flag() -> None:
    paid = CostInfo(amount=0.005, currency="CNY", estimated=True)
    free = CostInfo(amount=0.0, currency="USD", estimated=True)

    check_paid_allowed(free, provider="anysearch", allow_paid=False)

    with pytest.raises(PaidNotAllowedError):
        check_paid_allowed(paid, provider="deepseek", allow_paid=False)

    # Passes when allow_paid=True in config.toml
    check_paid_allowed(paid, provider="deepseek", allow_paid=True)

    # Blocked when --free is passed even if allow_paid=True
    with pytest.raises(PaidNotAllowedError):
        check_paid_allowed(paid, provider="deepseek", allow_paid=True, free_only=True)


def test_state_store_ledger_cache_and_circuit_breaker(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")

    # Ledger
    store.record_usage(
        provider="deepseek",
        op="search",
        mode="keyed",
        ok=True,
        latency_ms=420,
        cost_amount=0.005,
        cost_currency="CNY",
        target="hello",
    )
    rows = store.query_usage(provider="deepseek", days=30)
    assert len(rows) == 1
    assert rows[0]["calls"] == 1
    assert rows[0]["total_cost"] == 0.005

    # Fetch cache
    now = time.time()
    store.put_cached_fetch(
        url="https://example.com/a",
        provider="anysearch",
        title="Example",
        content="# Hello World",
        original_length=13,
        ttl_seconds=60,
        now=now,
    )
    hit = store.get_cached_fetch("https://example.com/a", now=now + 10)
    assert hit is not None and hit.content == "# Hello World"
    miss = store.get_cached_fetch("https://example.com/a", now=now + 120)
    assert miss is None

    # Circuit breaker opens on 3rd failure, closes on success
    assert not store.is_circuit_open("tavily", "proxy", now=now)
    store.record_call_outcome(provider="tavily", channel="proxy", ok=False, threshold=3, open_seconds=300, now=now)
    store.record_call_outcome(provider="tavily", channel="proxy", ok=False, threshold=3, open_seconds=300, now=now + 1)
    assert not store.is_circuit_open("tavily", "proxy", now=now + 2)
    store.record_call_outcome(provider="tavily", channel="proxy", ok=False, threshold=3, open_seconds=300, now=now + 2)
    assert store.is_circuit_open("tavily", "proxy", now=now + 10)
    assert not store.is_circuit_open("tavily", "proxy", now=now + 310)
    store.record_call_outcome(provider="tavily", channel="proxy", ok=True, threshold=3, open_seconds=300, now=now + 15)
    assert not store.is_circuit_open("tavily", "proxy", now=now + 16)
