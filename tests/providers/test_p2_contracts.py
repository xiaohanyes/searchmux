"""Offline contract tests for P2 providers: Yuanbao, Exa, and Context7."""

from __future__ import annotations

import json
from pathlib import Path

from searchmux.core.http import HttpRequest, HttpResponse

from searchmux.core.models import ErrorKind, ExitCode, FetchRequest, OpRequest, SearchRequest
from tests.conftest import make_runtime


def test_yuanbao_rest_search_free_quota_int_cnt_and_utm_dedup(isolated_env: Path) -> None:
    calls: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8"))
        calls.append({"path": request.url.path, "auth": request.headers.get("authorization"), "body": body})
        assert request.url.path == "/SearchPro"
        assert request.headers.get("authorization") == "Bearer wsa-test-token-12345"
        assert body["Cnt"] == 10 and type(body["Cnt"]) is int
        assert body["Freshness"] == "d7"
        pages = [
            json.dumps(
                {
                    "title": "DeepSeek 定价 (UTM 1)",
                    "url": "https://api-docs.deepseek.com/quick_start/pricing?utm_source=mail&utm_campaign=a",
                    "passage": "首次出现的官方定价页正文",
                    "content": "较短摘要",
                    "date": "2026/11/06 00:00:00",
                    "site": "DeepSeek",
                    "score": 0.95,
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "title": "DeepSeek 定价 (ref dup)",
                    "url": "https://api-docs.deepseek.com/quick_start/pricing?ref=aidatahub",
                    "passage": "重复页面1",
                    "date": "",
                    "score": 0.94,
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "title": "DeepSeek 定价 (_hsenc dup)",
                    "url": "https://api-docs.deepseek.com/quick_start/pricing/?_hsenc=abc123&utm_medium=email",
                    "passage": "重复页面2",
                    "date": "",
                    "score": 0.93,
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "title": "文章 A (id=1)",
                    "url": "https://example.cn/post?id=1&utm_source=x",
                    "passage": "短",
                    "content": "保留更长的 content 字段作为摘要",
                    "date": "2026/11/07 00:00:00",
                    "score": 0.90,
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "title": "文章 B (id=2)",
                    "url": "https://example.cn/post?id=2&utm_source=x",
                    "passage": "有意义查询参数 id=2 不可被误去重",
                    "date": "2026/11/08 00:00:00",
                    "score": 0.88,
                },
                ensure_ascii=False,
            ),
        ]
        return HttpResponse(200, json={"RequestId": "req-1", "Query": body["Query"], "Pages": pages})

    rt = make_runtime(isolated_env, handler, keys={"yuanbao": "wsa-test-token-12345"})
    resp = rt.router.search(SearchRequest(query="元宝搜索", limit=3, recency="week", use="yuanbao"))
    assert resp.ok is True
    assert resp.provider == "yuanbao"
    assert resp.cost.amount == 0.0 and resp.cost.currency == "CNY"
    assert len(calls) == 1  # Single 1-RTT direct REST call
    assert [r.title for r in resp.results] == ["DeepSeek 定价 (UTM 1)", "文章 A (id=1)", "文章 B (id=2)"]
    assert resp.results[0].snippet == "首次出现的官方定价页正文"
    assert resp.results[1].snippet == "保留更长的 content 字段作为摘要"
    assert resp.results[0].via is None


def test_exa_search_tiers_contents_fetch_and_answer_op(isolated_env: Path) -> None:
    captured: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"path": request.url.path, "x_api_key": request.headers.get("x-api-key"), "body": body})
        if request.url.path == "/search":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {
                            "title": "Exa Paper",
                            "url": "https://arxiv.org/abs/2601.00001",
                            "highlights": ["Highlight A", "Highlight B"],
                            "text": "# Full Paper Text",
                            "publishedDate": "2026-05-01T00:00:00Z",
                            "score": 0.91,
                        }
                    ]
                },
            )
        if request.url.path == "/contents":
            return HttpResponse(
                200,
                json={"results": [{"url": "https://1.1.1.1/exa", "title": "Exa Page", "text": "# Clean Markdown"}]},
            )
        if request.url.path == "/answer":
            return HttpResponse(200, json={"answer": "42", "citations": []})
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"exa": "exa-test-key-xyz"})
    # Within $10/month Starter free credits: works even with allow_paid=False and records catalog quota_units
    free_fast = rt.router.search(
        SearchRequest(query="rag survey", quality="fast", site="arxiv.org", use="exa")
    )
    assert free_fast.ok is True
    assert free_fast.cost.amount == 0.0
    assert abs((free_fast.cost.catalog_amount or 0.0) - 0.004) < 0.0001
    assert captured[0]["x_api_key"] == "exa-test-key-xyz"
    assert captured[0]["body"]["type"] == "lite"
    assert captured[0]["body"]["includeDomains"] == ["arxiv.org"]
    assert "Highlight A" in free_fast.results[0].snippet

    # Once $10/month free credit pool is exhausted, allow_paid=False blocks paid calls with PAID_DISABLED
    rt.store.record_usage(
        provider="exa",
        op="search",
        mode="keyed",
        ok=True,
        latency_ms=100,
        cost_amount=0.0,
        cost_currency="USD",
        quota_units=10.0,
    )
    blocked = rt.router.search(SearchRequest(query="rag survey", quality="deep", use="exa"))
    assert blocked.ok is False and blocked.exit_code == ExitCode.PAID_DISABLED

    # Enabling allow_paid=True in config allows paid calls at exact catalog rates
    rt.config.allow_paid = True
    paid_fast = rt.router.search(
        SearchRequest(query="rag survey", quality="fast", site="arxiv.org", use="exa")
    )
    assert paid_fast.ok is True
    assert abs(paid_fast.cost.amount - 0.004) < 0.0001

    f_resp = rt.router.fetch(FetchRequest(url="https://1.1.1.1/exa", use="exa"))
    assert f_resp.ok is True and f_resp.cost.amount == 0.001
    assert f_resp.result is not None and f_resp.result.content == "# Clean Markdown"

    op_resp = rt.router.execute_op(OpRequest(provider="exa", op="answer", params={"query": "meaning"}))
    assert op_resp.ok is True and op_resp.data["answer"] == "42"
    assert op_resp.cost.amount == 0.005


def test_context7_docs_corpus_exclusion_and_v3_search_fetch(isolated_env: Path) -> None:
    seen_urls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        seen_urls.append(str(request.url))
        if request.url.host == "context7.com" and request.url.path == "/api/v3/search":
            return HttpResponse(
                200,
                json={
                    "codeSnippets": [
                        {
                            "codeTitle": "Next.js Streaming",
                            "codeDescription": "Use loading.tsx and React Suspense for streaming.",
                            "codeLanguage": "tsx",
                            "codeId": "https://nextjs.org/docs/app/building-your-application/routing/loading-ui-and-streaming",
                            "codeList": [{"language": "tsx", "code": "export default function Loading() { return <div />; }"}],
                            "libraryId": "/websites/nextjs",
                            "rank": 1,
                        }
                    ],
                    "infoSnippets": [],
                },
            )
        if request.url.host == "context7.com" and request.url.path == "/api/v3/fetch":
            if "missing" in str(request.url):
                return HttpResponse(404, json={"error": "no_relevant_content"})
            return HttpResponse(
                200,
                json={
                    "url": "https://1.1.1.1/docs",
                    "title": "loading.js",
                    "highlights": [
                        {"text": "Section 1: Streaming with Suspense"},
                        {"text": "Section 2: loading.tsx convention"},
                    ],
                },
            )
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={"code": 0, "data": {"results": [{"title": "Web Hit", "url": "https://example.com", "snippet": "web"}]}},
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler)

    auto_resp = rt.router.search(SearchRequest(query="today weather", no_key=True))
    assert auto_resp.ok is True
    assert auto_resp.provider == "anysearch"
    assert all("context7.com" not in u for u in seen_urls)

    c7_search = rt.router.search(
        SearchRequest(
            query="streaming",
            use="context7",
            provider_opts={"library": "next.js", "version": "15.0.0"},
        )
    )
    assert c7_search.ok is True
    assert c7_search.provider == "context7"
    assert c7_search.cost.amount == 0.0
    assert "library=next.js" in seen_urls[-1]
    assert c7_search.results[0].via is None

    c7_fetch = rt.router.fetch(
        FetchRequest(
            url="https://1.1.1.1/docs",
            use="context7",
            provider_opts={"query": "streaming", "tokens": "1500"},
        )
    )
    assert c7_fetch.ok is True
    assert c7_fetch.result is not None
    assert "Section 1: Streaming with Suspense" in c7_fetch.result.content
    assert "tokens=1500" in seen_urls[-1]

    c7_miss = rt.router.fetch(FetchRequest(url="https://1.1.1.1/missing", use="context7"))
    assert c7_miss.ok is False
    assert c7_miss.exit_code == ExitCode.ALL_FAILED
    assert c7_miss.attempts[0].outcome == f"error:{ErrorKind.POLICY_REJECTED.value}"
