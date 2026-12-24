"""Tests verifying full official provider capabilities, zero-loss parsing, and parallel aggregation."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from searchmux.core.doctor import run_doctor
from searchmux.core.http import HttpRequest, HttpResponse
from searchmux.core.models import ExitCode, FetchRequest, OpRequest, SearchRequest
from tests.conftest import make_runtime


def test_tavily_full_official_capabilities_research_chunking_and_raw_content(isolated_env: Path) -> None:
    captured: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured.append({"method": request.method, "path": request.url.path, "query": request.url.query, "body": body})
        if request.url.path == "/search":
            return HttpResponse(
                200,
                json={
                    "answer": "Short answer",
                    "follow_up_questions": ["Q1?"],
                    "auto_parameters": {"topic": "news"},
                    "usage": {"credits": 1},
                    "results": [
                        {
                            "title": "Tavily Full",
                            "url": "https://docs.python.org/3/",
                            "content": "Concise snippet",
                            "raw_content": "# Full Page Markdown Content\n" + ("A" * 500),
                            "score": 0.99,
                        }
                    ],
                },
            )
        if request.url.path == "/extract":
            urls = body["urls"]
            return HttpResponse(
                200,
                json={"results": [{"url": u, "title": f"T:{u}", "raw_content": f"Body:{u}"} for u in urls]},
            )
        if request.url.path == "/research":
            return HttpResponse(200, json={"request_id": "res_abc123", "status": "pending"})
        if request.url.path == "/research/res_abc123":
            return HttpResponse(200, json={"request_id": "res_abc123", "status": "completed", "content": "# Final Report"})
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"tavily": "tvly-key-123"})

    # 1. Multi-domain site + include_raw_content + ultra-fast + rich meta
    s_resp = rt.router.search(
        SearchRequest(
            query="python release",
            site="docs.python.org,peps.python.org",
            use="tavily",
            provider_opts={"search_depth": "ultra-fast", "include_raw_content": "markdown"},
        )
    )
    assert s_resp.ok is True
    assert captured[0]["body"]["include_domains"] == ["docs.python.org", "peps.python.org"]
    assert captured[0]["body"]["search_depth"] == "ultra-fast"
    assert s_resp.results[0].content is not None and len(s_resp.results[0].content) > 500
    assert s_resp.meta == {
        "answer": "Short answer",
        "follow_up_questions": ["Q1?"],
        "auto_parameters": {"topic": "news"},
        "usage": {"credits": 1},
    }

    # 2. Chunked batch fetch (>20 URLs -> [20, 5])
    urls = [f"https://1.1.1.1/t{i}" for i in range(25)]
    payload, exit_code = rt.router.fetch_many(urls, FetchRequest(url=urls[0], use="tavily"))
    assert exit_code == ExitCode.OK
    assert payload["succeeded"] == 25 and payload["failed"] == 0
    extract_sizes = sorted(len(c["body"]["urls"]) for c in captured if c["path"] == "/extract")
    assert extract_sizes == [5, 20]

    # 3. Research & research-status ops (accepts query alias for input; status polling is 0 credits)
    r_op = rt.router.execute_op(
        OpRequest(provider="tavily", op="research", params={"query": "Rust async runtimes", "model": "mini"})
    )
    assert r_op.ok is True
    assert r_op.data["request_id"] == "res_abc123"
    assert r_op.cost.quota_units == 4.0
    research_req = next(c for c in captured if c["path"] == "/research")
    assert research_req["body"] == {"input": "Rust async runtimes", "model": "mini", "stream": False}

    st_op = rt.router.execute_op(
        OpRequest(provider="tavily", op="research-status", params={"request_id": "res_abc123", "include_usage": "true"})
    )
    assert st_op.ok is True
    assert st_op.data["status"] == "completed"
    assert st_op.cost.amount == 0.0 and st_op.cost.quota_units == 0.0
    status_req = next(c for c in captured if c["path"] == "/research/res_abc123")
    assert status_req["method"] == "GET"
    assert "include_usage=true" in status_req["query"]

    # Keyless research is rejected
    r_anon = rt.router.execute_op(OpRequest(provider="tavily", op="research", params={"input": "test"}, no_key=True))
    assert r_anon.ok is False and r_anon.exit_code == ExitCode.AUTH_OR_BALANCE


def test_exa_zero_truncation_summary_fetch_and_chunked_batch(isolated_env: Path) -> None:
    captured: list[dict] = []
    long_text = "E" * 1200

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"path": request.url.path, "body": body})
        if request.url.path == "/search":
            return HttpResponse(
                200,
                json={
                    "context": "Unified context block",
                    "costDollars": {"total": 0.007},
                    "results": [
                        {
                            "title": "Exa Text Only",
                            "url": "https://docs.exa.ai/a",
                            "text": long_text,
                        },
                        {
                            "title": "Exa Highlights + Text",
                            "url": "https://docs.exa.ai/b",
                            "highlights": ["Key passage"],
                            "text": long_text,
                        },
                    ],
                },
            )
        if request.url.path == "/contents":
            urls = body["urls"]
            if len(urls) == 1 and urls[0].endswith("/summary-only"):
                return HttpResponse(
                    200,
                    json={
                        "results": [
                            {
                                "id": urls[0],
                                "url": urls[0],
                                "title": "Summary Page",
                                "summary": "Concise AI summary",
                                "author": "Ada",
                                "subpages": [{"url": "https://1.1.1.1/sub"}],
                            }
                        ]
                    },
                )
            return HttpResponse(
                200,
                json={"results": [{"id": u, "url": u, "title": "T", "text": f"Body {u}"} for u in urls]},
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"exa": "exa-key-123"})

    # 1. Zero truncation on search text + multi-domain site + context/costDollars meta
    s_resp = rt.router.search(
        SearchRequest(query="exa", site="docs.exa.ai,exa.ai", use="exa", provider_opts={"contents": '{"text": true}'})
    )
    assert s_resp.ok is True
    assert captured[0]["body"]["includeDomains"] == ["docs.exa.ai", "exa.ai"]
    assert len(s_resp.results[0].snippet) == 1200
    assert s_resp.results[1].snippet == "Key passage"
    assert s_resp.results[1].content == long_text
    assert s_resp.meta == {"context": "Unified context block", "cost_dollars": {"total": 0.007}}

    # 2. Fetch with summary-only (no text field) succeeds and preserves rich meta
    f_resp = rt.router.fetch(
        FetchRequest(url="https://1.1.1.1/summary-only", use="exa", provider_opts={"text": "false", "summary": "true"})
    )
    assert f_resp.ok is True and f_resp.result is not None
    assert f_resp.result.content == "Concise AI summary"
    assert f_resp.result.meta == {"subpages": [{"url": "https://1.1.1.1/sub"}], "author": "Ada"}

    # 3. Chunked batch fetch (>25 URLs -> [25, 5])
    urls = [f"https://1.1.1.1/e{i}" for i in range(30)]
    payload, exit_code = rt.router.fetch_many(urls, FetchRequest(url=urls[0], use="exa"))
    assert exit_code == ExitCode.OK
    assert payload["succeeded"] == 30
    chunk_sizes = sorted(len(c["body"]["urls"]) for c in captured if c["path"] == "/contents" and len(c["body"]["urls"]) > 1)
    assert chunk_sizes == [5, 25]


def test_keenable_deepseek_anysearch_yuanbao_context7_full_options(isolated_env: Path) -> None:
    captured: list[dict] = []
    long_md = "# Detailed Markdown\n" + ("M" * 900)

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        captured.append({"host": request.url.host, "path": request.url.path, "params": request.url.params, "body": body})
        if request.url.host == "api.keenable.ai":
            return HttpResponse(200, json={"results": [{"title": "K", "url": "https://k.test/1", "snippet": "rich"}]})
        if request.url.host == "api.deepseek.com":
            return HttpResponse(
                200,
                json={"results": [{"title": "DS", "url": "https://ds.test/1", "summary": "sum", "content": long_md}]},
            )
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={
                    "code": 0,
                    "data": {
                        "metadata": {"total_results": 2, "search_time_ms": 120},
                        "results": [
                            {"title": "Vert1", "url": "https://as.test/1", "snippet": "short", "content": long_md},
                            {"title": "Vert2", "url": "https://as.test/2", "snippet": "", "content": long_md},
                        ],
                    },
                },
            )
        if request.url.host == "api.wsa.cloud.tencent.com":
            return HttpResponse(
                200,
                json={
                    "Version": "flagship",
                    "Msg": "ok",
                    "Pages": [
                        json.dumps(
                            {
                                "title": "YB",
                                "url": "https://yb.test/1",
                                "passage": "core passage",
                                "content": long_md,
                            },
                            ensure_ascii=False,
                        )
                    ],
                },
            )
        if request.url.host == "context7.com" and request.url.path == "/api/v3/fetch":
            return HttpResponse(200, json={"url": "https://1.1.1.1/c7", "title": "C7", "highlights": [{"text": "ans"}]})
        return HttpResponse(404)

    rt = make_runtime(
        isolated_env,
        handler,
        keys={"keenable": "k", "deepseek": "d", "anysearch": "a", "yuanbao": "y", "context7": "c"},
        config_overrides={"allow_paid": True},
    )

    # Keenable --quality deep keeps official dynamic snippet sizing (no artificial 2000 cap)
    k_resp = rt.router.search(SearchRequest(query="q", quality="deep", use="keenable"))
    assert k_resp.ok is True
    assert captured[-1]["body"]["mode"] == "pro"
    assert "snippet_max_length" not in captured[-1]["body"]

    # DeepSeek --quality deep auto-sets need_content=True, forwards arbitrary -o opts, preserves SearchItem.content
    ds_resp = rt.router.search(
        SearchRequest(query="q", quality="deep", use="deepseek", provider_opts={"custom_flag": "true"})
    )
    assert ds_resp.ok is True
    assert captured[-1]["body"]["need_content"] is True
    assert captured[-1]["body"]["custom_flag"] is True
    assert ds_resp.results[0].content == long_md

    # AnySearch preserves full vertical content without 300-char truncation, preserves metadata, and rejects unsupported queries arrays
    as_resp = rt.router.search(
        SearchRequest(query="q", use="anysearch", provider_opts={"tag": "code.qa"})
    )
    assert as_resp.ok is True
    assert captured[-1]["body"]["query"] == "q"
    assert captured[-1]["body"]["tag"] == "code.qa"
    assert as_resp.results[0].content == long_md
    assert as_resp.results[1].snippet == long_md
    assert as_resp.meta == {"total_results": 2, "search_time_ms": 120}

    as_bad = rt.router.search(
        SearchRequest(query="q", use="anysearch", provider_opts={"queries": '["q1","q2"]'})
    )
    assert as_bad.ok is False
    assert as_bad.exit_code == ExitCode.AUTH_OR_BALANCE
    assert "does not support 'queries'" in (as_bad.error or "")

    # Yuanbao NeedContent=true separates passage snippet & full content, preserves Version in meta
    yb_resp = rt.router.search(SearchRequest(query="q", use="yuanbao", provider_opts={"NeedContent": "true"}))
    assert yb_resp.ok is True
    assert yb_resp.results[0].snippet == "core passage"
    assert yb_resp.results[0].content == long_md
    assert yb_resp.meta == {"version": "flagship"}

    # Context7 fetch supports -o question=... alias and forwards extra opts
    c7_resp = rt.router.fetch(
        FetchRequest(url="https://1.1.1.1/c7", use="context7", provider_opts={"question": "how to auth", "extra": "1"})
    )
    assert c7_resp.ok is True
    assert captured[-1]["params"]["query"] == "how to auth"
    assert captured[-1]["params"]["extra"] == "1"


def test_fanout_enriches_utm_duplicates_preserves_meta_and_converts_mixed_currency(isolated_env: Path) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.wsa.cloud.tencent.com":
            return HttpResponse(
                200,
                json={
                    "Version": "flagship",
                    "Pages": [
                        json.dumps(
                            {
                                "title": "Short",
                                "url": "https://example.com/article?utm_source=wechat&ref=abc",
                                "passage": "short snippet",
                                "date": "2026-12-20",
                            }
                        )
                    ],
                },
            )
        if request.url.host == "api.tavily.com":
            return HttpResponse(
                200,
                json={
                    "answer": "Unified answer from Tavily",
                    "results": [
                        {
                            "title": "Complete Official Article Title",
                            "url": "https://example.com/article/",
                            "content": "Much richer and longer markdown snippet from Tavily",
                            "score": 0.97,
                        }
                    ],
                },
            )
        return HttpResponse(404)

    rt = make_runtime(
        isolated_env,
        handler,
        keys={"yuanbao": "yb-k", "tavily": "tv-k"},
        config_overrides={"allow_paid": True, "usd_to_cny": 7.2},
    )
    # Exhaust free quotas so both providers bill in different currencies (CNY vs USD)
    rt.store.record_usage(provider="yuanbao", op="search", mode="keyed", ok=True, latency_ms=50, cost_amount=0.0, cost_currency="CNY", quota_units=2000.0)
    rt.store.record_usage(provider="tavily", op="search", mode="keyed", ok=True, latency_ms=50, cost_amount=0.0, cost_currency="USD", quota_units=1000.0)

    resp = rt.router.search(SearchRequest(query="test", chain=["yuanbao", "tavily"], fanout=True, limit=5))
    assert resp.ok is True
    # UTM-stripped URL dedup collapsed both into 1 enriched item
    assert len(resp.results) == 1
    item = resp.results[0]
    assert item.title == "Complete Official Article Title"
    assert item.snippet == "Much richer and longer markdown snippet from Tavily"
    assert item.published == "2026-12-20"
    assert item.score == 0.97
    # Meta from both providers preserved cleanly
    assert resp.meta == {"version": "flagship", "answer": "Unified answer from Tavily"}
    # Mixed currency accurately converted to USD: (0.02 / 7.2) + 0.008 = 0.010778 USD
    expected_usd = round(0.02 / 7.2 + 0.008, 6)
    assert resp.cost.currency == "USD"
    assert abs(resp.cost.amount - expected_usd) < 0.00001


def test_fetch_many_batch_failover_and_parallel_doctor(isolated_env: Path) -> None:
    calls: list[str] = []
    lock = threading.Lock()

    def handler(request: HttpRequest) -> HttpResponse:
        with lock:
            calls.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "api.keenable.ai":
            return HttpResponse(503, text="overloaded")
        if request.url.host == "api.tavily.com" and request.url.path == "/extract":
            body = json.loads(request.content.decode("utf-8"))
            return HttpResponse(
                200,
                json={"results": [{"url": u, "title": "TV", "raw_content": f"OK:{u}"} for u in body["urls"]]},
            )
        if request.method == "HEAD":
            time.sleep(0.02)
            return HttpResponse(200)
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"keenable": "k", "tavily": "t"})
    urls = ["https://1.1.1.1/a", "https://1.1.1.1/b", "https://1.1.1.1/c"]
    payload, exit_code = rt.router.fetch_many(urls, FetchRequest(url=urls[0], chain=["keenable", "tavily"]))
    assert exit_code == ExitCode.OK
    assert payload["succeeded"] == 3
    # Keenable batch failed with 503 -> seamlessly failed over to Tavily native batch (1 call, NOT 3 serial calls!)
    assert calls == ["api.keenable.ai/v1/fetch", "api.tavily.com/extract"]

    # Parallel doctor preserves manifest ordering
    manifests = rt.registry.all_manifests()
    report = run_doctor(
        manifests,
        store=rt.store,
        config=rt.config,
        client_factory=rt.client_factory,
        direct=True,
        use_cache=False,
    )
    assert [p["provider"] for p in report["probes"]] == [m.id for m in manifests]
