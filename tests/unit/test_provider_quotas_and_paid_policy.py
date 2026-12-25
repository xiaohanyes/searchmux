"""Tests for per-provider free_quota (daily/monthly, count/native currency) and per-provider allow_paid policies."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from searchmux.cli.app import cli
from searchmux.core.config import load_config
from searchmux.core.http import HttpRequest, HttpResponse
from searchmux.core.models import ExitCode, FetchRequest, SearchRequest
from searchmux.core.pricing import estimate_cost, get_quota_status, parse_quota_spec
from searchmux.core.store import StateStore
from tests.conftest import CliRunner, make_runtime


def test_parse_quota_spec_supports_count_credit_and_native_currencies() -> None:
    assert parse_quota_spec("1000/day") == (1000.0, "day", None)
    assert parse_quota_spec("100000/month") == (100000.0, "month", None)
    assert parse_quota_spec("1000 credits/month") == (1000.0, "month", None)
    assert parse_quota_spec("500 calls/d") == (500.0, "day", None)
    assert parse_quota_spec("10 USD/month") == (10.0, "month", "USD")
    assert parse_quota_spec("$10/mo") == (10.0, "month", "USD")
    assert parse_quota_spec("50 CNY/month") == (50.0, "month", "CNY")
    assert parse_quota_spec("¥20/day") == (20.0, "day", "CNY")
    assert parse_quota_spec("￥15.5/month") == (15.5, "month", "CNY")
    assert parse_quota_spec("30 RMB/day") == (30.0, "day", "CNY")
    assert parse_quota_spec("") is None
    assert parse_quota_spec("not-a-quota") is None


def test_per_provider_allow_paid_and_free_quota_overrides_from_config(isolated_env: Path) -> None:
    skill_dir = isolated_env / "policy-skill"
    skill_dir.mkdir()
    (skill_dir / "config.toml").write_text(
        """\
default_region = "auto"
allow_paid = false

[providers.deepseek]
allow_paid = true

[providers.exa]
free_quota = "0.01 USD/month"
allow_paid = false

[providers.anysearch]
free_quota = "2/day"
anonymous_quota = ""
allow_paid = false
""",
        encoding="utf-8",
    )

    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "api.exa.ai":
            return HttpResponse(200, json={"results": [{"title": "Exa", "url": "https://exa.ai/1", "highlights": ["ok"]}]})
        if request.url.host == "api.deepseek.com" and request.url.path == "/v1/tools/search":
            return HttpResponse(200, json={"results": [{"title": "DS", "url": "https://ds.example/1", "summary": "ok"}]})
        if request.url.host == "api.deepseek.com" and request.url.path == "/v1/tools/fetch":
            return HttpResponse(200, json={"url": "https://1.1.1.1/ds", "title": "DS Fetch", "content": "body"})
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={"code": 0, "data": {"results": [{"title": "AS", "url": "https://as.example/1", "snippet": "ok"}]}},
            )
        return HttpResponse(404)

    rt = make_runtime(
        isolated_env,
        handler,
        config_file=skill_dir,
        keys={"exa": "exa-k", "deepseek": "ds-k", "anysearch": "as-k"},
        config_overrides={"disabled_providers": {"keenable", "tavily", "yuanbao"}},
    )

    # 1. Global allow_paid=false, but [providers.deepseek].allow_paid=true allows DeepSeek paid search & fetch!
    ds_s = rt.router.search(SearchRequest(query="paid ds", use="deepseek"))
    assert ds_s.ok is True and ds_s.cost.amount == 0.005 and ds_s.cost.currency == "CNY"
    ds_f = rt.router.fetch(FetchRequest(url="https://1.1.1.1/ds", use="deepseek"))
    assert ds_f.ok is True and ds_f.cost.amount == 0.005 and ds_f.cost.currency == "CNY"

    # --free still overrides per-provider allow_paid=true
    ds_free = rt.router.search(SearchRequest(query="blocked", use="deepseek", prefer_free=True))
    assert ds_free.ok is False and ds_free.exit_code == ExitCode.PAID_DISABLED

    # 2. Exa has 0.01 USD/month free pool (balanced = $0.007) -> 1st call free, 2nd call blocked (allow_paid=false)
    ex1 = rt.router.search(SearchRequest(query="first exa", use="exa"))
    assert ex1.ok is True and ex1.cost.amount == 0.0 and ex1.cost.currency == "USD"
    ex2 = rt.router.search(SearchRequest(query="second exa", use="exa"))
    assert ex2.ok is False and ex2.exit_code == ExitCode.PAID_DISABLED
    assert "[providers.exa].allow_paid = true" in (ex2.error or "")

    # 3. AnySearch has 2/day free quota -> 2 calls free, 3rd call falls back to anonymous (since anonymous_quota=""),
    #    wait: when pinned with allow_paid=false, anonymous fallback is allowed; if anonymous disabled via no_key=False &
    #    anonymous_quota="0/day" test below checks strict paid stop. Here verify daily count tracked accurately.
    as1 = rt.router.search(SearchRequest(query="as1", use="anysearch"))
    as2 = rt.router.search(SearchRequest(query="as2", use="anysearch"))
    assert as1.ok and as1.mode == "keyed" and as1.cost.amount == 0.0
    assert as2.ok and as2.mode == "keyed" and as2.cost.amount == 0.0

    # Auto mode: Exa ($0.007 used of $0.01, allow_paid=false) is skipped as paid_disabled,
    # AnySearch (2/2 keyed used, anonymous free still available) or DeepSeek (allow_paid=true) takes over cleanly.
    rt2 = make_runtime(
        isolated_env,
        handler,
        config_file=skill_dir,
        keys={"exa": "exa-k", "deepseek": "ds-k"},
        config_overrides={"disabled_providers": {"keenable", "tavily", "yuanbao", "anysearch"}},
    )
    # In auto mode with only Exa (exhausted, allow_paid=false) & DeepSeek (allow_paid=true), auto runs DeepSeek!
    auto_res = rt2.router.search(SearchRequest(query="fallback to paid deepseek"))
    assert auto_res.ok is True and auto_res.provider == "deepseek" and auto_res.cost.amount == 0.005


def test_global_allow_paid_true_but_per_provider_allow_paid_false_blocks_overage(isolated_env: Path) -> None:
    skill_dir = isolated_env / "opt-out-skill"
    skill_dir.mkdir()
    (skill_dir / "config.toml").write_text(
        """\
allow_paid = true

[providers.exa]
free_quota = ""
allow_paid = false
""",
        encoding="utf-8",
    )

    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.deepseek.com":
            return HttpResponse(200, json={"results": [{"title": "DS", "url": "https://ds.example/1", "summary": "ok"}]})
        return HttpResponse(500)

    rt = make_runtime(
        isolated_env,
        handler,
        config_file=skill_dir,
        keys={"exa": "exa-k", "deepseek": "ds-k"},
        config_overrides={"disabled_providers": {"keenable", "tavily", "yuanbao", "anysearch"}},
    )

    # Exa free_quota="" + allow_paid=false blocks Exa even though global allow_paid=true
    ex_res = rt.router.search(SearchRequest(query="test", use="exa"))
    assert ex_res.ok is False and ex_res.exit_code == ExitCode.PAID_DISABLED

    # Auto skips Exa and succeeds on DeepSeek (which inherits global allow_paid=true)
    auto_res = rt.router.search(SearchRequest(query="test"))
    assert auto_res.ok is True and auto_res.provider == "deepseek"


def test_daily_quota_reset_and_granting_cny_free_quota_to_deepseek(isolated_env: Path) -> None:
    skill_dir = isolated_env / "daily-and-cny"
    skill_dir.mkdir()
    (skill_dir / "config.toml").write_text(
        """\
allow_paid = false

[providers.anysearch]
free_quota = "2000/day"

[providers.deepseek]
free_quota = "0.01 CNY/month"
""",
        encoding="utf-8",
    )

    rt = make_runtime(isolated_env, lambda _r: HttpResponse(200), config_file=skill_dir, keys={"anysearch": "as-k", "deepseek": "ds-k"})
    store = rt.store

    # 1. AnySearch daily quota overridden to 2000/day, resets at 00:00 UTC next day
    as_m = rt.registry.get("anysearch").manifest
    day1 = datetime(2026, 12, 24, 15, 0, tzinfo=UTC).timestamp()
    day1_later = datetime(2026, 12, 24, 23, 30, tzinfo=UTC).timestamp()
    day2 = datetime(2026, 12, 25, 0, 5, tzinfo=UTC).timestamp()

    store.record_usage(
        provider="anysearch",
        op="search",
        mode="keyed",
        ok=True,
        latency_ms=50,
        cost_amount=0.0,
        cost_currency="USD",
        quota_units=2000.0,
        quota_unit="request",
        ts=day1,
    )
    assert estimate_cost(as_m, operation="search", mode="keyed", store=store, now=day1_later).amount == 0.003
    assert estimate_cost(as_m, operation="search", mode="keyed", store=store, now=day2).amount == 0.0

    # 2. DeepSeek granted 0.01 CNY/month -> auto switches consume_order to free_first (2 free calls @ ¥0.005, 3rd paid)
    ds_m = rt.registry.get("deepseek").manifest
    assert ds_m.quota.consume_order == "free_first"
    c1 = estimate_cost(ds_m, operation="search", mode="keyed", store=store, now=day1)
    assert c1.amount == 0.0 and c1.currency == "CNY" and c1.quota_units == 0.005 and c1.quota_unit == "CNY"
    store.record_usage(
        provider="deepseek",
        op="search",
        mode="keyed",
        ok=True,
        latency_ms=50,
        cost_amount=0.0,
        cost_currency="CNY",
        quota_units=0.01,
        quota_unit="CNY",
        ts=day1,
    )
    c_over = estimate_cost(ds_m, operation="search", mode="keyed", store=store, now=day1_later)
    assert c_over.amount == 0.005 and c_over.currency == "CNY"


def test_currency_mismatch_no_fx_conversion_and_unit_isolation(isolated_env: Path) -> None:
    skill_dir = isolated_env / "mismatch-skill"
    skill_dir.mkdir()
    (skill_dir / "config.toml").write_text(
        """\
[providers.exa]
free_quota = "100 CNY/month"
""",
        encoding="utf-8",
    )

    rt = make_runtime(isolated_env, lambda _r: HttpResponse(200), config_file=skill_dir, keys={"exa": "exa-k"})
    exa_m = rt.registry.get("exa").manifest

    # Currency mismatch (CNY quota on USD provider) must NOT apply FX conversion; fail-safe to paid + emit warning
    c = estimate_cost(exa_m, operation="search", mode="keyed", results=5, store=rt.store)
    assert c.amount == 0.007 and c.currency == "USD"
    status = get_quota_status(exa_m, store=rt.store, allow_paid=False)
    assert "warning" in status and "does not match provider billing currency" in status["warning"]

    # Unit isolation: recording 500 "request" units does NOT exhaust a "USD" currency pool
    unit_store = StateStore(isolated_env / "units.db")
    unit_store.record_usage(
        provider="exa",
        op="search",
        mode="keyed",
        ok=True,
        latency_ms=50,
        cost_amount=0.0,
        cost_currency="USD",
        quota_units=500.0,
        quota_unit="request",
    )
    exa_usd_rt = make_runtime(isolated_env, lambda _r: HttpResponse(200), keys={"exa": "exa-k"})
    exa_usd_m = exa_usd_rt.registry.get("exa").manifest
    c_usd = estimate_cost(exa_usd_m, operation="search", mode="keyed", results=5, store=unit_store)
    assert c_usd.amount == 0.0 and c_usd.quota_unit == "USD"


def test_legacy_state_db_migrates_quota_unit_column(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE usage_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                provider TEXT NOT NULL,
                op TEXT NOT NULL,
                mode TEXT NOT NULL,
                ok INTEGER NOT NULL,
                latency_ms INTEGER NOT NULL,
                cost_amount REAL NOT NULL,
                cost_currency TEXT NOT NULL,
                estimated INTEGER NOT NULL DEFAULT 1,
                quota_units REAL NOT NULL DEFAULT 1.0,
                target TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute(
            """
            INSERT INTO usage_ledger
                (ts, provider, op, mode, ok, latency_ms, cost_amount, cost_currency, estimated, quota_units, target)
            VALUES (?, 'exa', 'search', 'keyed', 1, 100, 0.0, 'USD', 1, 3.5, 'legacy')
            """,
            (datetime.now(UTC).timestamp(),),
        )

    store = StateStore(db_path)
    used = store.sum_recent_quota_units("exa", period="month", mode="keyed", quota_unit="USD")
    assert used == 3.5

    # Switching a provider from its legacy default unit (keenable: request) to USD must NOT
    # count legacy empty-unit request rows as USD dollars!
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO usage_ledger
                (ts, provider, op, mode, ok, latency_ms, cost_amount, cost_currency, estimated, quota_units, quota_unit, target)
            VALUES (?, 'keenable', 'search', 'keyed', 1, 100, 0.0, 'USD', 1, 59.0, '', 'legacy-req')
            """,
            (datetime.now(UTC).timestamp(),),
        )
    skill_dir = tmp_path / "keen-usd"
    skill_dir.mkdir()
    (skill_dir / "config.toml").write_text('[providers.keenable]\nfree_quota = "400 USD/month"\n', encoding="utf-8")
    rt_keen = make_runtime(tmp_path, lambda _r: HttpResponse(200), config_file=skill_dir, keys={"keenable": "k"})
    keen_m = rt_keen.registry.get("keenable").manifest
    status = get_quota_status(keen_m, store=store, allow_paid=False)
    assert status["unit"] == "USD" and status["used"] == 0.0 and status["remaining"] == 400.0


def test_cli_init_providers_usage_and_config_show_surface_quotas_and_allow_paid(isolated_env: Path) -> None:
    runner = CliRunner()
    skill_dir = isolated_env / "cli-quota-skill"

    init_res = runner.invoke(cli, ["-c", str(skill_dir), "config", "init"])
    assert init_res.exit_code == 0
    cfg_text = (skill_dir / "config.toml").read_text(encoding="utf-8")
    assert "usd_to_cny" not in cfg_text
    assert "[providers.anysearch]" in cfg_text and 'free_quota = "1000/day"' in cfg_text
    assert "[providers.exa]" in cfg_text and 'free_quota = "10 USD/month"' in cfg_text

    # Override deepseek allow_paid=true and anysearch free_quota="2000/day"
    cfg_text = cfg_text.replace('free_quota = "1000/day"', 'free_quota = "2000/day"')
    cfg_text = cfg_text.replace(
        "[providers.deepseek]\nfree_quota = \"\"                  # 官方无免费额度（纯付费：¥0.005/次，即 5 元/千次）\n# allow_paid = false",
        "[providers.deepseek]\nfree_quota = \"\"\nallow_paid = true",
    )
    (skill_dir / "config.toml").write_text(cfg_text, encoding="utf-8")

    loaded = load_config(skill_dir)
    assert loaded.is_paid_allowed("deepseek") is True
    assert loaded.is_paid_allowed("exa") is False
    assert loaded.providers["anysearch"].free_quota == "2000/day"

    # config show
    show = json.loads(runner.invoke(cli, ["-c", str(skill_dir), "config", "show"]).stdout)
    by_pid = {p["provider"]: p for p in show["providers"]}
    assert by_pid["anysearch"]["period"] == "day" and by_pid["anysearch"]["limit"] == 2000.0
    assert by_pid["exa"]["period"] == "month" and by_pid["exa"]["unit"] == "USD" and by_pid["exa"]["limit"] == 10.0
    assert by_pid["deepseek"]["allow_paid"] is True and by_pid["deepseek"]["allow_paid_override"] is True
    assert by_pid["exa"]["allow_paid"] is False and by_pid["exa"]["allow_paid_override"] is None

    # providers
    provs = json.loads(runner.invoke(cli, ["-c", str(skill_dir), "providers"]).stdout)
    p_map = {p["id"]: p for p in provs["providers"]}
    assert p_map["deepseek"]["allow_paid"] is True
    assert p_map["anysearch"]["quota"]["period"] == "day"
    assert p_map["anysearch"]["quota"]["limit"] == 2000.0
    assert p_map["exa"]["quota"]["unit"] == "USD"

    # usage
    usage = json.loads(runner.invoke(cli, ["-c", str(skill_dir), "usage"]).stdout)
    q_map = {q["provider"]: q for q in usage["quotas"]}
    assert q_map["exa"]["unit"] == "USD" and q_map["exa"]["remaining"] == 10.0
    assert q_map["anysearch"]["period"] == "day" and q_map["anysearch"]["remaining"] == 2000.0
    assert q_map["deepseek"]["currency"] == "CNY" and q_map["deepseek"]["allow_paid"] is True
