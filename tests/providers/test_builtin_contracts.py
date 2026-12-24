"""Offline contract tests for all 3 builtin providers: DeepSeek, AnySearch, Tavily."""

from __future__ import annotations

import json
from pathlib import Path

from searchmux.core.http import HttpRequest, HttpResponse
import pytest

from searchmux.core.models import ErrorKind, ExitCode, FetchRequest, OpRequest, SearchRequest
from tests.conftest import make_runtime


def test_deepseek_search_content_and_fetch_403_policy_semantics(isolated_env: Path) -> None:
    captured: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"path": request.url.path, "auth": request.headers.get("Authorization"), "body": body})
        if request.url.path == "/v1/tools/search":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {
                            "title": "DeepSeek Docs",
                            "url": "https://api-docs.deepseek.com/guides/search",
                            "snippet": "Official search guide",
                            "summary": "Longer summary",
                            "content": "# Full Page Markdown",
                            "date": "2026-10-17",
                            "rerank_score": 2.4,
                        }
                    ]
                },
            )
        if request.url.path == "/v1/tools/fetch":
            # DeepSeek fetch 403 = target rejected by policy (NOT auth failure!)
            return HttpResponse(403, text="blocked by fetch security policy")
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"deepseek": "sk-ds-test-999"}, config_overrides={"allow_paid": True})
    s_resp = rt.router.search(
        SearchRequest(query="search api", site="api-docs.deepseek.com", use="deepseek")
    )
    assert s_resp.ok is True
    assert s_resp.cost.amount == 0.005 and s_resp.cost.currency == "CNY"
    assert s_resp.results[0].snippet == "Longer summary"
    assert s_resp.results[0].score == 2.4
    assert captured[0]["auth"] == "Bearer sk-ds-test-999"
    assert captured[0]["body"]["need_content"] is False
    assert captured[0]["body"]["query"].startswith("site:api-docs.deepseek.com ")
    assert rt.registry.get("deepseek").manifest.limits.max_query_chars == 10000

    # Explicit -o need_content=true passes through for raw callers
    s_raw = rt.router.search(
        SearchRequest(query="search api", use="deepseek", provider_opts={"need_content": "true"}, raw=True)
    )
    assert s_raw.ok is True
    assert captured[1]["body"]["need_content"] is True

    # Fetch 403 on DeepSeek must be POLICY_REJECTED (fallback-eligible -> ExitCode.ALL_FAILED in pin, NOT AUTH_OR_BALANCE)
    f_resp = rt.router.fetch(FetchRequest(url="https://1.1.1.1/blocked", use="deepseek"))
    assert f_resp.ok is False
    assert f_resp.exit_code == ExitCode.ALL_FAILED
    assert f_resp.attempts[0].outcome == f"error:{ErrorKind.POLICY_REJECTED.value}"


def test_anysearch_keyless_402_redaction_and_sub_domains_op(isolated_env: Path) -> None:
    seen_headers: list[dict] = []
    seen_queries: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        seen_headers.append(dict(request.headers))
        seen_queries.append(request.url.query)
        if request.url.path == "/v1/search":
            return HttpResponse(
                200,
                json={
                    "code": 0,
                    "data": {
                        "results": [
                            {
                                "title": "AnySearch Hit",
                                "url": "https://example.com/as",
                                "snippet": "short",
                                "content": "# Markdown Body",
                                "published_at": "2026-12-04T08:00:00Z",
                                "source": "google",
                            }
                        ]
                    },
                },
            )
        if request.url.path == "/v1/extract":
            # Simulate AnySearch HTTP 402 leaking an auto-generated API key
            return HttpResponse(
                402,
                headers={"x-request-id": "any-req-777"},
                json={"code": 402, "auto_account": "u_1", "api_key": "as_auto_leaked_secret_key"},
            )
        if request.url.path == "/v1/domains":
            return HttpResponse(
                200,
                json={
                    "code": 0,
                    "data": {"domains": [{"domain": "code", "sub_domain_count": 3}]},
                },
            )
        if request.url.path == "/v1/sub-domains":
            return HttpResponse(200, json={"code": 0, "data": {"domains": ["academic", "code.qa"]}})
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler)
    # Anonymous search must completely omit Authorization header and parse published_at
    s_resp = rt.router.search(SearchRequest(query="hello", use="anysearch", no_key=True))
    assert s_resp.ok is True
    assert s_resp.mode == "anonymous"
    assert s_resp.cost.amount == 0.0
    assert s_resp.results[0].snippet == "short"
    assert s_resp.results[0].published == "2026-12-04T08:00:00Z"
    assert s_resp.results[0].via == "google"
    assert "authorization" not in {k.lower() for k in seen_headers[0]}

    # 402 response must NOT leak auto-generated api_key anywhere
    f_resp = rt.router.fetch(FetchRequest(url="https://1.1.1.1/page", use="anysearch", no_key=True))
    assert f_resp.ok is False
    assert f_resp.exit_code == ExitCode.AUTH_OR_BALANCE
    serialized = json.dumps(f_resp.to_dict())
    assert "as_auto_leaked_secret_key" not in serialized
    assert "any-req-777" in serialized

    # Vendor op: anysearch.domains (zero cost, no params)
    dom_resp = rt.router.execute_op(OpRequest(provider="anysearch", op="domains", params={}, no_key=True))
    assert dom_resp.ok is True
    assert dom_resp.cost.amount == 0.0
    assert dom_resp.data == {"domains": [{"domain": "code", "sub_domain_count": 3}]}
    assert seen_queries[-1] == ""

    # Vendor op: anysearch.sub-domains (zero cost, repeated domain query params)
    op_resp = rt.router.execute_op(
        OpRequest(provider="anysearch", op="sub-domains", params={"domain": "code,finance"}, no_key=True)
    )
    assert op_resp.ok is True
    assert op_resp.cost.amount == 0.0
    assert op_resp.data == {"domains": ["academic", "code.qa"]}
    assert seen_queries[-1] == "domain=code&domain=finance"

    # Also accepts JSON array for domain param
    op_resp2 = rt.router.execute_op(
        OpRequest(provider="anysearch", op="sub-domains", params={"domain": '["academic","code"]'}, no_key=True)
    )
    assert op_resp2.ok is True
    assert seen_queries[-1] == "domain=academic&domain=code"


def test_tavily_keyless_quality_depth_extract_and_map_op(isolated_env: Path) -> None:
    captured: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"path": request.url.path, "headers": dict(request.headers), "body": body})
        if request.url.path == "/search":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {
                            "title": "Tavily Deep Result",
                            "url": "https://docs.tavily.com/test",
                            "content": "snippet text",
                            "raw_content": "# Raw Markdown",
                            "score": 0.98,
                        }
                    ]
                },
            )
        if request.url.path == "/extract":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {"url": "https://1.1.1.1/tv", "title": "TV", "raw_content": "Extracted Markdown"}
                    ]
                },
            )
        if request.url.path == "/map":
            return HttpResponse(200, json={"base_url": body["url"], "results": ["https://docs.example.com/a"]})
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler)
    # Keyless search must send X-Tavily-Access-Mode: keyless and map quality=deep -> search_depth=advanced
    s_resp = rt.router.search(
        SearchRequest(query="tavily", quality="deep", recency="week", use="tavily", no_key=True)
    )
    assert s_resp.ok is True
    assert s_resp.mode == "anonymous"
    assert s_resp.results[0].snippet == "snippet text"
    assert captured[0]["headers"].get("x-tavily-access-mode") == "keyless"
    assert captured[0]["body"]["search_depth"] == "advanced"
    assert captured[0]["body"]["time_range"] == "week"

    # Keyless extract works
    f_resp = rt.router.fetch(FetchRequest(url="https://1.1.1.1/tv", use="tavily", no_key=True))
    assert f_resp.ok is True
    assert f_resp.result is not None and f_resp.result.content == "Extracted Markdown"

    # tavily.map requires key (refused in keyless mode)
    op_no_key = rt.router.execute_op(OpRequest(provider="tavily", op="map", url="https://docs.example.com", no_key=True))
    assert op_no_key.ok is False
    assert op_no_key.exit_code == ExitCode.AUTH_OR_BALANCE

    # tavily.map succeeds with key in credentials.toml (within free 1000 cr/mo)
    rt_keyed = make_runtime(isolated_env, handler, keys={"tavily": "tvly-test-key"})
    op_keyed = rt_keyed.router.execute_op(OpRequest(provider="tavily", op="map", url="https://docs.example.com"))
    assert op_keyed.ok is True
    assert op_keyed.data["results"] == ["https://docs.example.com/a"]
