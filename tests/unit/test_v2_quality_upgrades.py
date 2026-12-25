"""Regression tests for quality upgrades: intent routing, circuit isolation, fanout soft deadline, cleaning, paging, and md output."""

from __future__ import annotations

import json
import time
from pathlib import Path

from searchmux.cli.app import cli
from searchmux.cli.output import format_fetch_markdown
from searchmux.core.http import HttpRequest, HttpResponse
from searchmux.core.models import ExitCode, FetchRequest, SearchRequest
from searchmux.core.router import _dedup_url_key, _normalize_url
from searchmux.providers.base import clean_fetch_markdown, clean_text_snippet, close_unbalanced_fences
from tests.conftest import CliRunner, make_runtime


def test_intent_aware_auto_search_routing_and_quota_buffer_fallback(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(request.url.host)
        if request.url.host == "api.exa.ai":
            return HttpResponse(200, json={"results": [{"title": "Exa", "url": "https://docs.python.org/3/", "highlights": ["ok"]}]})
        if request.url.host == "api.wsa.cloud.tencent.com":
            return HttpResponse(200, json={"Pages": [{"title": "YB", "url": "https://finance.sina.com.cn/1", "passage": "ok"}]})
        if request.url.host == "api.keenable.ai":
            return HttpResponse(200, json={"results": [{"title": "Keen", "url": "https://k.ex/1", "snippet": "ok"}]})
        return HttpResponse(404)

    rt = make_runtime(
        isolated_env,
        handler,
        keys={"keenable": "k", "exa": "e", "yuanbao": "y"},
        config_overrides={"search_cache_ttl_seconds": 0},
    )

    # 1. English docs query -> Exa beats Keenable
    r_en = rt.router.search(SearchRequest(query="Python asyncio TaskGroup"))
    assert r_en.ok and r_en.provider == "exa"

    # 2. Chinese freshness/live query -> Yuanbao beats Exa & Keenable
    r_zh_live = rt.router.search(SearchRequest(query="今天黄金价格 实时行情"))
    assert r_zh_live.ok and r_zh_live.provider == "yuanbao"

    # 3. Chinese general technical query -> Exa beats Keenable
    r_zh_gen = rt.router.search(SearchRequest(query="MCP 传输协议 中文解读"))
    assert r_zh_gen.ok and r_zh_gen.provider == "exa"

    # 4. Once Exa free pool drops below safety buffer ($1.5 remaining of $10), auto shifts gracefully to Keenable!
    rt.store.record_usage(
        provider="exa",
        op="search",
        mode="keyed",
        ok=True,
        latency_ms=100,
        cost_amount=0.0,
        cost_currency="USD",
        quota_units=9.0,
        quota_unit="USD",
    )
    r_buf = rt.router.search(SearchRequest(query="Rust tokio select cancellation"))
    assert r_buf.ok and r_buf.provider == "keenable"


def test_policy_rejected_fetch_never_trips_circuit_and_fail_fast_short_circuits(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "api.keenable.ai" and request.url.path == "/v1/fetch":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {
                            "url": "https://1.1.1.1/paywall",
                            "status": "no_content",
                            "error": {"status": 422, "code": "target_paywalled", "message": "Login required"},
                        }
                    ]
                },
            )
        if request.url.host == "api.exa.ai" and request.url.path == "/contents":
            return HttpResponse(
                200,
                json={
                    "results": [],
                    "statuses": [{"id": "https://1.1.1.1/paywall", "status": "error", "error": {"httpStatusCode": 403, "tag": "SOURCE_NOT_AVAILABLE"}}],
                },
            )
        if request.url.host == "api.tavily.com":
            return HttpResponse(200, json={"results": [], "failed_results": [{"url": "https://1.1.1.1/paywall", "error": "blocked"}]})
        if request.url.host == "api.keenable.ai" and request.url.path == "/v1/search":
            return HttpResponse(200, json={"results": [{"title": "Search OK", "url": "https://example.com", "snippet": "ok"}]})
        return HttpResponse(404)

    rt = make_runtime(
        isolated_env,
        handler,
        keys={"keenable": "k", "exa": "e", "tavily": "t", "anysearch": "a"},
        config_overrides={"circuit_breaker_threshold": 2},
    )

    # Repeat 3 paywalled fetches: must short-circuit after 2 POLICY_REJECTED (keenable + exa),
    # never call tavily/anysearch, surface keenable's paywall reason, AND never trip circuit breakers!
    for _ in range(3):
        calls.clear()
        f_resp = rt.router.fetch(FetchRequest(url="https://1.1.1.1/paywall", no_cache=True))
        assert f_resp.ok is False
        assert f_resp.exit_code == ExitCode.ALL_FAILED
        assert "target_paywalled" in (f_resp.error or "")
        assert calls == ["api.keenable.ai/v1/fetch", "api.exa.ai/contents"]

    assert not rt.store.is_circuit_open("keenable", "proxy", op_kind="fetch")
    assert not rt.store.is_circuit_open("exa", "proxy", op_kind="fetch")
    assert not rt.store.is_circuit_open("keenable", "proxy", op_kind="search")

    # Even if fetch circuit IS opened via 503s, search circuit remains completely isolated and open!
    for _ in range(2):
        rt.store.record_call_outcome(provider="keenable", channel="proxy", ok=False, op_kind="fetch", threshold=2)
    assert rt.store.is_circuit_open("keenable", "proxy", op_kind="fetch")
    assert not rt.store.is_circuit_open("keenable", "proxy", op_kind="search")


def test_fanout_soft_deadline_dedup_normalization_and_domain_diversity(isolated_env: Path) -> None:
    assert _normalize_url("https://kjj.wuhan.gov.cn//xwzx_8/a.html") == "https://kjj.wuhan.gov.cn/xwzx_8/a.html"
    assert _dedup_url_key("http://www.news.cn/a/") == _dedup_url_key("https://news.cn/a")

    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.keenable.ai":
            # Simulate slow straggler exceeding soft deadline
            time.sleep(2.0)
            return HttpResponse(200, json={"results": [{"title": "Slow", "url": "https://slow.ex/1", "snippet": "slow"}]})
        if request.url.host == "api.exa.ai":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {"title": "Wuhan A", "url": "https://kjj.wuhan.gov.cn/xwzx_8/a.html", "highlights": ["official"]},
                        {"title": "Noise", "url": "https://www.facebook.com/fb-answers/fake", "highlights": ["junk"]},
                        {"title": "Spam 1", "url": "https://spam.ex/1", "highlights": ["s1"]},
                        {"title": "Spam 2", "url": "https://spam.ex/2", "highlights": ["s2"]},
                        {"title": "Spam 3", "url": "https://spam.ex/3", "highlights": ["s3"]},
                    ]
                },
            )
        if request.url.host == "api.wsa.cloud.tencent.com":
            return HttpResponse(
                200,
                json={
                    "Pages": [
                        {"title": "Wuhan Dup", "url": "https://kjj.wuhan.gov.cn//xwzx_8/a.html", "passage": "官方详细摘要文本" * 15},
                        {"title": "Unique", "url": "https://other.gov.cn/policy", "passage": "policy detail"},
                    ]
                },
            )
        return HttpResponse(404)

    rt = make_runtime(
        isolated_env,
        handler,
        keys={"keenable": "k", "exa": "e", "yuanbao": "y"},
        config_overrides={"fanout_soft_deadline_seconds": 0.5, "search_cache_ttl_seconds": 0},
    )

    t0 = time.monotonic()
    resp = rt.router.search(SearchRequest(query="政策", chain=["exa", "yuanbao", "keenable"], fanout=True, limit=4))
    elapsed = time.monotonic() - t0
    assert resp.ok is True
    assert elapsed < 1.5  # Did NOT wait 2.0s for slow keenable straggler
    assert any(a.provider == "keenable" and a.outcome == "skipped:soft_deadline" for a in resp.attempts)

    urls = [r.url for r in resp.results]
    # Duplicate // URL was merged into a single top result
    assert sum("kjj.wuhan.gov.cn" in u for u in urls) == 1
    assert "kjj.wuhan.gov.cn" in urls[0]
    # Domain diversity cap keeps spam.ex <= 2 and pushes facebook.com/fb-answers out of Top 4
    assert sum("spam.ex" in u for u in urls) <= 2
    assert not any("facebook.com/fb-answers" in u for u in urls)


def test_text_cleaning_search_cache_fetch_paging_and_markdown_output(isolated_env: Path) -> None:
    assert clean_text_snippet("标题很长测试 标题很长测试 正文内容｡还有､&amp;实体", title="标题很长测试") == "标题很长测试\n正文内容。还有、&实体"
    cleaned_md = clean_fetch_markdown("[Skip to content](https://x.com#main)\n[](https://x.com)\n# Real Title &gt; Docs\nBody")
    assert cleaned_md.startswith("# Real Title > Docs")
    # Unclosed code fences are closed cleanly; dangling trailing fence is stripped; pilcrows & leading orphan '-' stripped
    assert close_unbalanced_fences("```python\nx = 1").endswith("\n```")
    assert close_unbalanced_fences("Intro text\n\n```") == "Intro text"
    assert clean_text_snippet("-\n\n### `Stream`¶\n\n```python\nyield 1") == "### `Stream`\n\n```python\nyield 1\n```"
    # Duplicate H1 title in fetch Markdown is suppressed when content already starts with matching H1
    dedup_fetch_md = format_fetch_markdown(
        {
            "ok": True,
            "provider": "keenable",
            "result": {
                "title": "tomllib — Parse TOML files",
                "url": "https://docs.python.org/3/library/tomllib.html",
                "content": "# `tomllib` — Parse TOML files\n\nBody text",
            },
        }
    )
    assert dedup_fetch_md.count("Parse TOML files") == 1

    search_hits = 0
    fetch_hits = 0

    def handler(request: HttpRequest) -> HttpResponse:
        nonlocal search_hits, fetch_hits
        if request.url.host == "api.exa.ai" and request.url.path == "/search":
            search_hits += 1
            return HttpResponse(
                200,
                json={"results": [{"title": "Doc &amp; Guide", "url": "https://docs.example.com/1", "highlights": ["Clean body"], "publishedDate": "2026-12-01T00:00:00Z"}]},
            )
        if request.url.host == "api.keenable.ai" and request.url.path == "/v1/fetch":
            fetch_hits += 1
            return HttpResponse(
                200,
                json={"results": [{"status": "ok", "url": "https://1.1.1.1/long", "title": "Long Doc", "content": "0123456789" * 100}]},
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"exa": "e", "keenable": "k"})
    runner = CliRunner()

    # 1. Search with -f md hits upstream once, then hits search_cache on repeat, bypassed by --no-cache
    s1 = runner.invoke(cli, ["search", "guide", "-p", "exa", "-f", "md"], obj=rt)
    assert s1.exit_code == 0
    assert "**Doc & Guide** (2026-12-01)" in s1.stdout
    assert "latency_ms" not in s1.stdout and "cost_dollars" not in s1.stdout
    assert search_hits == 1

    s2 = runner.invoke(cli, ["search", "guide", "-p", "exa", "-f", "md"], obj=rt)
    assert s2.exit_code == 0 and "[exa, cached]" in s2.stdout
    assert search_hits == 1

    s3 = runner.invoke(cli, ["search", "guide", "-p", "exa", "--no-cache"], obj=rt)
    assert s3.exit_code == 0 and search_hits == 2

    # 2. Fetch --max-chars 300 + --offset 300 pages cleanly from 0ms SQLite cache!
    f1 = runner.invoke(cli, ["fetch", "https://1.1.1.1/long", "-p", "keenable", "--max-chars", "300", "-f", "md"], obj=rt)
    assert f1.exit_code == 0
    assert "next: --offset 300" in f1.stdout
    assert fetch_hits == 1

    f2 = runner.invoke(cli, ["fetch", "https://1.1.1.1/long", "-p", "keenable", "--max-chars", "300", "--offset", "300"], obj=rt)
    assert f2.exit_code == 0
    f2_data = json.loads(f2.stdout)
    assert f2_data["cached"] is True
    assert f2_data["result"]["meta"]["offset"] == 300
    assert f2_data["result"]["meta"]["next_offset"] == 600
    assert len(f2_data["result"]["content"]) == 300
    assert fetch_hits == 1
