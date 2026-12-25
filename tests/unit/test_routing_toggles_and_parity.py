"""Tests for free-first auto routing, provider enable/disable toggles, clean CLI surface, and official API parity."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from searchmux.core.http import HttpRequest, HttpResponse
from tests.conftest import CliRunner

from searchmux.cli.app import cli
from searchmux.core.config import load_config
from searchmux.core.models import ExitCode, FetchRequest, SearchRequest
from searchmux.core.pricing import estimate_cost
from searchmux.core.store import StateStore
from tests.conftest import make_runtime


def test_removed_flags_rejected_and_long_content_not_truncated(isolated_env: Path) -> None:
    huge_text = "X" * 15000

    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "context7.com" and request.url.path == "/api/v3/search":
            return HttpResponse(
                200,
                json={"results": [{"title": "Big Doc", "url": "https://docs.example.com/big", "content": huge_text}]},
            )
        if request.url.host == "api.anysearch.com" and request.url.path == "/v1/extract":
            return HttpResponse(
                200,
                json={"code": 0, "data": {"url": "https://1.1.1.1/big", "title": "Big", "content": huge_text}},
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler)
    runner = CliRunner()

    # Removed legacy flags (-b/--budget, --content, search --max-chars) must be rejected by argparse
    for bad_args in (
        ["search", "q", "--max-chars", "100"],
        ["search", "q", "--content"],
        ["search", "q", "-b", "0.05"],
        ["fetch", "https://1.1.1.1/big", "-b", "0.05"],
        ["op", "anysearch.sub-domains", "-b", "0.05"],
    ):
        res = runner.invoke(cli, bad_args, obj=rt)
        assert res.exit_code == 2 and "unrecognized arguments" in res.output

    # fetch --max-chars and --offset cleanly slice output while caching the full document
    res_slice = runner.invoke(cli, ["fetch", "https://1.1.1.1/big", "-p", "anysearch", "--free", "--max-chars", "100"], obj=rt)
    assert res_slice.exit_code == 0
    slice_data = json.loads(res_slice.stdout)
    assert len(slice_data["result"]["content"]) == 100
    assert slice_data["result"]["meta"]["next_offset"] == 100
    assert slice_data["result"]["meta"]["total_chars"] == 15000

    # Context7 search & AnySearch fetch + --raw preserve full 15,000-char payload untouched
    c7 = rt.router.search(SearchRequest(query="big", use="context7", raw=True))
    assert c7.ok is True
    assert len(c7.results[0].snippet) == 15000
    assert "content" not in c7.results[0].to_dict()
    assert len(c7.raw["results"][0]["content"]) == 15000

    fetched = rt.router.fetch(FetchRequest(url="https://1.1.1.1/big", use="anysearch", no_key=True))
    assert fetched.ok is True and fetched.result is not None
    assert len(fetched.result.content) == 15000
    assert "truncated" not in fetched.result.to_dict()


def test_auto_mode_prefers_keyed_free_then_keyless_free_over_paid(isolated_env: Path) -> None:
    calls: list[tuple[str, str | None]] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append((request.url.host, request.headers.get("authorization") or request.headers.get("x-api-key")))
        if request.url.host == "api.exa.ai":
            return HttpResponse(
                200,
                json={"results": [{"title": "Free Keyed Exa", "url": "https://e.com", "highlights": ["ok"]}]},
            )
        if request.url.host == "api.tavily.com":
            return HttpResponse(
                200,
                json={"results": [{"title": "Free Tavily", "url": "https://t.com", "content": "ok"}]},
            )
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={"code": 0, "data": {"results": [{"title": "Free AnySearch", "url": "https://a.com", "snippet": "ok"}]}},
            )
        if request.url.host == "api.deepseek.com":
            return HttpResponse(
                200,
                json={"results": [{"title": "Paid DeepSeek", "url": "https://d.com", "summary": "paid"}]},
            )
        return HttpResponse(404)

    # 1. With DeepSeek (paid) + Exa (keyed free, priority 10) + AnySearch (keyed free, priority 35) AND allow_paid=True:
    # auto MUST pick keyed free Exa (#2 overall, ahead of AnySearch and paid DeepSeek)!
    rt = make_runtime(
        isolated_env,
        handler,
        keys={"deepseek": "sk-ds-key", "anysearch": "as-key-123", "exa": "exa-key-123"},
        config_overrides={"allow_paid": True},
    )
    resp = rt.router.search(SearchRequest(query="hello"))
    assert resp.ok is True
    assert resp.provider == "exa"
    assert resp.mode == "keyed"
    assert resp.cost.amount == 0.0
    assert calls == [("api.exa.ai", "exa-key-123")]

    # 2. Without any keyed free providers (only paid DeepSeek):
    # auto still picks free anonymous Tavily (keenable disabled, priority 25 < anysearch 35) over paid DeepSeek!
    calls.clear()
    rt_anon = make_runtime(
        isolated_env,
        handler,
        keys={"deepseek": "sk-ds-key"},
        config_overrides={"allow_paid": True, "disabled_providers": {"keenable"}},
    )
    resp2 = rt_anon.router.search(SearchRequest(query="hello"))
    assert resp2.ok is True
    assert resp2.provider == "tavily"
    assert resp2.mode == "anonymous"
    assert resp2.cost.amount == 0.0
    assert calls == [("api.tavily.com", None)]


def test_auto_mode_demotes_exhausted_free_provider_and_falls_back_on_401_402(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(request.url.host)
        if request.url.host == "api.tavily.com":
            return HttpResponse(402, text="quota exceeded")
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={"code": 0, "data": {"results": [{"title": "AnySearch Rescue", "url": "https://a.com", "snippet": "ok"}]}},
            )
        return HttpResponse(404)

    # With keenable disabled and no keys configured, keyless order is tavily -> anysearch; 402 on tavily falls back to anysearch
    rt = make_runtime(
        isolated_env,
        handler,
        config_overrides={"allow_paid": True, "disabled_providers": {"keenable"}},
    )
    resp = rt.router.search(SearchRequest(query="新闻"))
    assert resp.ok is True
    assert resp.provider == "anysearch"
    assert calls == ["api.tavily.com", "api.anysearch.com"]
    assert any("balance_error" in w and "auto mode" in w for w in resp.warnings)

    # Once Tavily's monthly 1000/month anonymous quota is exhausted, auto demotes it behind still-free AnySearch!
    calls.clear()
    rt.store.record_usage(
        provider="tavily",
        op="search",
        mode="anonymous",
        ok=True,
        latency_ms=100,
        cost_amount=0.0,
        cost_currency="USD",
        quota_units=1000.0,
    )
    resp2 = rt.router.search(SearchRequest(query="新闻"))
    assert resp2.ok is True
    assert resp2.provider == "anysearch"
    assert resp2.cost.amount == 0.0
    assert calls == ["api.anysearch.com"]


def test_enable_and_disable_provider_enforced_across_cli_and_router(isolated_env: Path) -> None:
    runner = CliRunner()
    skill_dir = isolated_env / "toggle-skill"
    assert runner.invoke(cli, ["-c", str(skill_dir), "config", "init"]).exit_code == 0

    d1 = runner.invoke(cli, ["-c", str(skill_dir), "config", "disable", "exa"])
    assert d1.exit_code == 0
    d1_data = json.loads(d1.stdout)
    assert d1_data["enabled"] is False and d1_data["disabled_providers"] == ["exa"]

    d2 = runner.invoke(cli, ["-c", str(skill_dir), "config", "disable", "deepseek"])
    assert d2.exit_code == 0
    assert load_config(skill_dir).disabled_providers == {"deepseek", "exa"}

    called_hosts: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        called_hosts.append(request.url.host)
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={"code": 0, "data": {"results": [{"title": "A", "url": "https://a.com", "snippet": "ok"}]}},
            )
        return HttpResponse(200)

    rt = make_runtime(
        isolated_env,
        handler,
        config_file=skill_dir,
        keys={"exa": "exa-key", "deepseek": "ds-key"},
        config_overrides={"allow_paid": True},
    )

    # 1. Pinning disabled provider fails with ExitCode.AUTH_OR_BALANCE (4) on both search and fetch (even if cached!)
    rt.store.put_cached_fetch(
        url="https://1.1.1.1/cached",
        provider="deepseek",
        title="Cached",
        content="cached body",
        ttl_seconds=3600,
    )
    pin_res = runner.invoke(cli, ["search", "test", "-p", "exa"], obj=rt)
    assert pin_res.exit_code == int(ExitCode.AUTH_OR_BALANCE)
    assert "disabled" in pin_res.stdout
    fetch_pin_res = runner.invoke(cli, ["fetch", "https://1.1.1.1/cached", "-p", "deepseek"], obj=rt)
    assert fetch_pin_res.exit_code == int(ExitCode.AUTH_OR_BALANCE)
    assert "disabled" in fetch_pin_res.stdout
    assert called_hosts == []

    # 2. Explicit chain ignores disabled provider and runs enabled fallback
    chain_res = runner.invoke(cli, ["search", "test", "-p", "exa,anysearch", "--free", "-f", "json"], obj=rt)
    assert chain_res.exit_code == 0
    chain_data = json.loads(chain_res.stdout)
    assert chain_data["provider"] == "anysearch"
    assert any("Ignored disabled provider 'exa'" in w for w in chain_data["warnings"])

    # 3. Op on disabled provider fails; `searchmux op` hides disabled by default and shows with --all
    op_fail = runner.invoke(cli, ["op", "exa.answer", "-o", "query=hi"], obj=rt)
    assert op_fail.exit_code == int(ExitCode.AUTH_OR_BALANCE)

    ops_default = json.loads(runner.invoke(cli, ["op"], obj=rt).stdout)
    assert all(item["provider"] != "exa" for item in ops_default["ops"])
    ops_all = json.loads(runner.invoke(cli, ["op", "--all"], obj=rt).stdout)
    exa_ops = [item for item in ops_all["ops"] if item["provider"] == "exa"]
    assert len(exa_ops) == 2 and all(item["enabled"] is False for item in exa_ops)

    # 4. `searchmux providers` exposes enabled flag and supports --enabled-only
    prov_all = json.loads(runner.invoke(cli, ["providers"], obj=rt).stdout)
    by_id = {p["id"]: p for p in prov_all["providers"]}
    assert by_id["exa"]["enabled"] is False
    assert by_id["anysearch"]["enabled"] is True

    prov_enabled = json.loads(runner.invoke(cli, ["providers", "--enabled-only"], obj=rt).stdout)
    assert all(p["enabled"] is True for p in prov_enabled["providers"])
    assert "exa" not in {p["id"] for p in prov_enabled["providers"]}

    # 5. `searchmux doctor` skips disabled providers by default
    doc = json.loads(runner.invoke(cli, ["doctor", "--direct"], obj=rt).stdout)
    assert set(doc.get("skipped_disabled", [])) == {"deepseek", "exa"}
    assert "exa" not in {p["provider"] for p in doc["probes"]}

    # 6. Re-enable exa restores it cleanly
    en = runner.invoke(cli, ["-c", str(skill_dir), "config", "enable", "exa"])
    assert en.exit_code == 0
    assert load_config(skill_dir).disabled_providers == {"deepseek"}


def test_context7_fetch_cache_respects_query_opts_and_preserves_next_offset(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(str(request.url))
        q = request.url.params.get("query")
        if q == "caching":
            return HttpResponse(
                200,
                json={"url": "https://1.1.1.1/docs", "title": "Docs", "highlights": [{"text": "Caching answer"}], "nextOffset": 1200},
            )
        if q == "streaming":
            return HttpResponse(
                200,
                json={"url": "https://1.1.1.1/docs", "title": "Docs", "highlights": [{"text": "Streaming answer"}], "hasMore": False},
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"context7": "ctx7-key"})

    r1 = rt.router.fetch(FetchRequest(url="https://1.1.1.1/docs", use="context7", provider_opts={"query": "caching"}))
    assert r1.ok and not r1.cached
    assert r1.result is not None and r1.result.content == "Caching answer"
    assert r1.result.meta == {"next_offset": 1200}

    # Same URL with DIFFERENT query must NOT return stale caching answer!
    r2 = rt.router.fetch(FetchRequest(url="https://1.1.1.1/docs", use="context7", provider_opts={"query": "streaming"}))
    assert r2.ok and not r2.cached
    assert r2.result is not None and r2.result.content == "Streaming answer"
    assert r2.result.meta == {"has_more": False}

    # Repeat first query hits cache and still preserves meta.next_offset
    r3 = rt.router.fetch(FetchRequest(url="https://1.1.1.1/docs", use="context7", provider_opts={"query": "caching"}))
    assert r3.ok and r3.cached is True
    assert r3.result is not None and r3.result.content == "Caching answer"
    assert r3.result.meta == {"next_offset": 1200}
    assert len(calls) == 2


def test_provider_parity_recency_quality_and_typed_options(isolated_env: Path) -> None:
    captured: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"host": request.url.host, "path": request.url.path, "body": body})
        if request.url.host == "api.deepseek.com":
            return HttpResponse(200, json={"results": [{"title": "DS", "url": "https://ds.example/1", "summary": "ok"}]})
        if request.url.host == "api.tavily.com" and request.url.path == "/search":
            return HttpResponse(
                200,
                json={"answer": "Synthesized answer", "results": [{"title": "TV", "url": "https://tv.example/1", "content": "c"}]},
            )
        if request.url.host == "api.tavily.com" and request.url.path == "/extract":
            return HttpResponse(200, json={"results": [{"url": "https://1.1.1.1/tv", "title": "TV", "raw_content": "body"}]})
        if request.url.host == "api.exa.ai" and request.url.path == "/search":
            return HttpResponse(
                200,
                json={"output": "Deep summary", "results": [{"title": "EX", "url": "https://ex.example/1", "highlights": ["h"]}]},
            )
        if request.url.host == "api.anysearch.com":
            return HttpResponse(200, json={"code": 0, "data": {"results": [{"title": "AS", "url": "https://as.example/1", "snippet": "s"}]}})
        return HttpResponse(404)

    rt = make_runtime(
        isolated_env,
        handler,
        keys={"deepseek": "ds-k", "tavily": "tv-k", "exa": "ex-k"},
        config_overrides={"allow_paid": True},
    )

    # DeepSeek auto-maps --recency to after:YYYY-MM-DD without truncating query
    ds = rt.router.search(SearchRequest(query="llm search", recency="week", use="deepseek"))
    assert ds.ok is True
    assert re.match(r"^after:\d{4}-\d{2}-\d{2} llm search$", captured[0]["body"]["query"])

    # Tavily fast maps to search_depth="fast", parses JSON list & int opts, and surfaces meta.answer
    tv = rt.router.search(
        SearchRequest(
            query="ai",
            quality="fast",
            use="tavily",
            provider_opts={"include_answer": "true", "chunks_per_source": "3", "exclude_domains": '["spam.com"]'},
        )
    )
    assert tv.ok is True
    assert captured[1]["body"]["search_depth"] == "fast"
    assert captured[1]["body"]["include_answer"] is True
    assert captured[1]["body"]["chunks_per_source"] == 3
    assert captured[1]["body"]["exclude_domains"] == ["spam.com"]
    assert tv.meta == {"answer": "Synthesized answer"}

    # Tavily fetch parses int/bool opts
    tv_f = rt.router.fetch(
        FetchRequest(url="https://1.1.1.1/tv", use="tavily", provider_opts={"chunks_per_source": "4", "include_images": "true"})
    )
    assert tv_f.ok is True
    assert captured[2]["body"]["chunks_per_source"] == 4
    assert captured[2]["body"]["include_images"] is True

    # Exa merges JSON contents dict, parses list/int opts, and surfaces meta.output
    ex = rt.router.search(
        SearchRequest(
            query="papers",
            quality="deep",
            use="exa",
            provider_opts={"excludeDomains": '["medium.com"]', "maxAgeHours": "24", "contents": '{"summary": true}'},
        )
    )
    assert ex.ok is True
    assert captured[3]["body"]["excludeDomains"] == ["medium.com"]
    assert captured[3]["body"]["maxAgeHours"] == 24
    assert captured[3]["body"]["contents"] == {"highlights": {"maxCharacters": 1600}, "summary": True}
    assert ex.meta == {"output": "Deep summary"}

    # AnySearch warns on unsupported --recency instead of silently ignoring
    as_r = rt.router.search(SearchRequest(query="news", recency="day", use="anysearch", no_key=True))
    assert as_r.ok is True
    assert any("--recency=day" in w for w in as_r.warnings)


def test_exa_currency_pool_free_quota_monthly_reset_and_auto_priority(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(request.url.host)
        if request.url.host == "api.exa.ai":
            return HttpResponse(200, json={"results": [{"title": "Exa Free", "url": "https://exa.ai/1", "highlights": ["ok"]}]})
        if request.url.host == "api.deepseek.com":
            return HttpResponse(200, json={"results": [{"title": "DS Paid", "url": "https://ds.example/1", "summary": "ok"}]})
        return HttpResponse(404)

    # Disable yuanbao/anysearch/tavily so auto compares Exa ($10/mo free) vs DeepSeek (paid)
    rt = make_runtime(
        isolated_env,
        handler,
        keys={"exa": "exa-k", "deepseek": "ds-k"},
        config_overrides={"disabled_providers": {"yuanbao", "anysearch", "tavily"}, "allow_paid": True},
    )
    auto_resp = rt.router.search(SearchRequest(query="semantic search"))
    assert auto_resp.ok is True
    assert auto_resp.provider == "exa"
    assert auto_resp.cost.amount == 0.0
    assert calls == ["api.exa.ai"]

    # Check calendar-month boundary on $10 USD/month credit pool in an isolated store
    month_store = StateStore(isolated_env / "exa_monthly.db")
    exa_m = rt.registry.get("exa").manifest
    nov_10 = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc).timestamp()
    nov_20 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc).timestamp()
    dec_01 = datetime(2026, 12, 1, 0, 10, tzinfo=timezone.utc).timestamp()

    month_store.record_usage(
        provider="exa",
        op="search",
        mode="keyed",
        ok=True,
        latency_ms=100,
        cost_amount=0.0,
        cost_currency="USD",
        quota_units=9.995,
        ts=nov_10,
    )
    c_fast = estimate_cost(exa_m, operation="search", mode="keyed", results=5, quality="fast", store=month_store, now=nov_20)
    c_bal = estimate_cost(exa_m, operation="search", mode="keyed", results=5, quality="balanced", store=month_store, now=nov_20)
    assert c_fast.amount == 0.0 and c_fast.quota_units == 0.004
    assert c_bal.amount == 0.007 and c_bal.quota_units == 0.007

    # On Dec 1, monthly $10 credit pool resets -> balanced is free again!
    c_reset = estimate_cost(exa_m, operation="search", mode="keyed", results=5, quality="balanced", store=month_store, now=dec_01)
    assert c_reset.amount == 0.0 and c_reset.quota_units == 0.007


def test_keyed_first_and_keenable_default_priority_in_auto_mode(isolated_env: Path) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append((request.url.host, request.url.path))
        if request.url.host == "api.keenable.ai":
            return HttpResponse(
                200,
                json={"results": [{"title": "Keen", "url": "https://k.example", "snippet": "k"}]},
            )
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={"code": 0, "data": {"results": [{"title": "Any", "url": "https://a.example", "snippet": "a"}]}},
            )
        if request.url.host == "api.tavily.com":
            return HttpResponse(
                200,
                json={"results": [{"title": "Tav", "url": "https://t.example", "content": "t"}]},
            )
        if request.url.host == "api.wsa.cloud.tencent.com":
            return HttpResponse(
                200,
                json={"Pages": [{"title": "YB", "url": "https://y.example", "passage": "y"}]},
            )
        return HttpResponse(404)

    # 1. No keys configured -> Keenable (priority 5) beats AnySearch (10) & Tavily (20) in anonymous mode
    rt_no_keys = make_runtime(isolated_env, handler)
    r0 = rt_no_keys.router.search(SearchRequest(query="q"))
    assert r0.ok and r0.provider == "keenable" and r0.mode == "anonymous"
    assert calls == [("api.keenable.ai", "/v1/search/public")]

    # 2. Only Yuanbao key configured -> keyed Yuanbao runs BEFORE keyless Keenable!
    calls.clear()
    rt_yb = make_runtime(isolated_env, handler, keys={"yuanbao": "yb-token"})
    r1 = rt_yb.router.search(SearchRequest(query="q"))
    assert r1.ok and r1.provider == "yuanbao" and r1.mode == "keyed"
    assert calls == [("api.wsa.cloud.tencent.com", "/SearchPro")]

    # 3. Keenable + AnySearch + Tavily keys -> Keenable (#1, priority 5) runs first
    calls.clear()
    rt_all = make_runtime(
        isolated_env,
        handler,
        keys={"keenable": "keen_k", "anysearch": "as_k", "tavily": "tvly_k"},
    )
    r2 = rt_all.router.search(SearchRequest(query="q"))
    assert r2.ok and r2.provider == "keenable" and r2.mode == "keyed"
    assert calls == [("api.keenable.ai", "/v1/search")]

    # 4. AnySearch + Tavily keys (no Keenable/Exa key) -> keyed Tavily (priority 25) beats keyed AnySearch (35) and keyless Keenable!
    calls.clear()
    rt_tv = make_runtime(isolated_env, handler, keys={"anysearch": "as_k", "tavily": "tvly_k"})
    r3 = rt_tv.router.search(SearchRequest(query="q"))
    assert r3.ok and r3.provider == "tavily" and r3.mode == "keyed"
    assert calls == [("api.tavily.com", "/search")]


def test_configurable_provider_priority_in_config_toml_and_cli(isolated_env: Path) -> None:
    runner = CliRunner()
    skill_dir = isolated_env / "prio-skill"
    assert runner.invoke(cli, ["-c", str(skill_dir), "config", "init"]).exit_code == 0

    # Set priority via CLI (comma-separated) and verify config.toml & config show & providers order
    p_set = runner.invoke(cli, ["-c", str(skill_dir), "config", "set-priority", "tavily,keenable"])
    assert p_set.exit_code == 0
    assert json.loads(p_set.stdout)["provider_priority"] == ["tavily", "keenable"]
    assert load_config(skill_dir).provider_priority == ["tavily", "keenable"]

    show_data = json.loads(runner.invoke(cli, ["-c", str(skill_dir), "config", "show"]).stdout)
    assert show_data["settings"]["provider_priority"] == ["tavily", "keenable"]

    prov_data = json.loads(runner.invoke(cli, ["-c", str(skill_dir), "providers"]).stdout)
    assert [p["id"] for p in prov_data["providers"][:2]] == ["tavily", "keenable"]

    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "api.tavily.com" and request.url.path == "/search":
            return HttpResponse(200, json={"results": [{"title": "T", "url": "https://t.ex", "content": "t"}]})
        if request.url.host == "api.tavily.com" and request.url.path == "/extract":
            return HttpResponse(200, json={"results": [{"url": "https://1.1.1.1/p", "title": "T", "raw_content": "body"}]})
        if request.url.host == "api.keenable.ai":
            return HttpResponse(503, text="down")
        if request.url.host == "api.exa.ai" and request.url.path == "/search":
            return HttpResponse(200, json={"results": [{"title": "E", "url": "https://e.ex", "highlights": ["e"]}]})
        return HttpResponse(404)

    # Even though Keenable has a key and Tavily does not, explicit provider_priority=["tavily", "keenable"] puts Tavily first for BOTH search and fetch!
    rt = make_runtime(isolated_env, handler, config_file=skill_dir, keys={"keenable": "keen_k", "exa": "exa_k"})
    s_res = rt.router.search(SearchRequest(query="hello"))
    assert s_res.ok and s_res.provider == "tavily"
    f_res = rt.router.fetch(FetchRequest(url="https://1.1.1.1/p"))
    assert f_res.ok and f_res.provider == "tavily"

    # Partial priority: provider_priority=["keenable"] where keenable fails -> unlisted tail still prefers keyed Exa over keyless AnySearch/Tavily!
    calls.clear()
    rt_partial = make_runtime(
        isolated_env,
        handler,
        keys={"keenable": "keen_k", "exa": "exa_k"},
        config_overrides={"provider_priority": ["keenable"]},
    )
    s_fb = rt_partial.router.search(SearchRequest(query="fallback"))
    assert s_fb.ok and s_fb.provider == "exa" and s_fb.mode == "keyed"
    assert calls == ["api.keenable.ai/v1/search", "api.exa.ai/search"]

    # Clear priority resets back to []
    p_clr = runner.invoke(cli, ["-c", str(skill_dir), "config", "set-priority", "--clear"])
    assert p_clr.exit_code == 0
    assert load_config(skill_dir).provider_priority == []
