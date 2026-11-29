"""Tests for routing semantics, error policies, fanout, and fetch caching."""

from __future__ import annotations

from pathlib import Path

from searchmux.core.http import HttpRequest, HttpResponse

from searchmux.core.models import ExitCode, FetchRequest, SearchRequest
from tests.conftest import make_runtime


def test_pin_never_falls_back_while_chain_falls_back_on_retryable_only(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(request.url.host)
        if request.url.host == "api.deepseek.com":
            return HttpResponse(429, text="rate limited")
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={"code": 0, "data": {"results": [{"title": "Fallback OK", "url": "https://example.com/ok", "snippet": "ok"}]}},
            )
        return HttpResponse(500, text="boom")

    rt = make_runtime(isolated_env, handler, keys={"deepseek": "sk-test-deepseek"}, config_overrides={"allow_paid": True})

    pin_resp = rt.router.search(SearchRequest(query="test", use="deepseek"))
    assert pin_resp.ok is False
    assert pin_resp.exit_code == ExitCode.ALL_FAILED
    assert calls == ["api.deepseek.com"]

    calls.clear()
    chain_resp = rt.router.search(SearchRequest(query="test", chain=["deepseek", "anysearch"]))
    assert chain_resp.ok is True
    assert chain_resp.provider == "anysearch"
    assert calls == ["api.deepseek.com", "api.anysearch.com"]


def test_fatal_401_and_402_stop_chain_immediately(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(request.url.host)
        if request.url.host == "api.deepseek.com":
            return HttpResponse(401, text="invalid api key")
        return HttpResponse(200, json={"code": 0, "data": {"results": []}})

    rt = make_runtime(isolated_env, handler, keys={"deepseek": "sk-bad-key"}, config_overrides={"allow_paid": True})
    resp = rt.router.search(SearchRequest(query="test", chain=["deepseek", "anysearch"]))
    assert resp.ok is False
    assert resp.exit_code == ExitCode.AUTH_OR_BALANCE
    assert calls == ["api.deepseek.com"]


def test_empty_vs_malformed_response_distinction(isolated_env: Path) -> None:
    def empty_handler(request: HttpRequest) -> HttpResponse:
        return HttpResponse(200, json={"code": 0, "data": {"results": []}})

    rt_empty = make_runtime(isolated_env, empty_handler)
    resp = rt_empty.router.search(SearchRequest(query="obscure", use="anysearch", no_key=True))
    assert resp.ok is True
    assert resp.exit_code == ExitCode.EMPTY
    assert resp.results == []

    def malformed_handler(request: HttpRequest) -> HttpResponse:
        return HttpResponse(200, json={"code": 0, "data": {"results": None}})

    rt_bad = make_runtime(isolated_env, malformed_handler)
    bad_resp = rt_bad.router.search(SearchRequest(query="obscure", use="anysearch", no_key=True))
    assert bad_resp.ok is False
    assert bad_resp.exit_code == ExitCode.ALL_FAILED


def test_fanout_merges_and_deduplicates_with_mixed_provider(isolated_env: Path) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={
                    "code": 0,
                    "data": {
                        "results": [
                            {"title": "Shared", "url": "https://example.com/shared/", "snippet": "from anysearch"},
                            {"title": "Only A", "url": "https://example.com/a", "snippet": "a"},
                        ]
                    },
                },
            )
        if request.url.host == "api.tavily.com":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {"title": "Shared Dup", "url": "https://example.com/shared", "content": "from tavily"},
                        {"title": "Only T", "url": "https://example.com/t", "content": "t"},
                    ]
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler)
    resp = rt.router.search(
        SearchRequest(query="python", chain=["anysearch", "tavily"], fanout=True, no_key=True, limit=5)
    )
    assert resp.ok is True
    assert resp.provider == "mixed"
    urls = [r.url for r in resp.results]
    assert len(urls) == 3
    providers_by_url = {r.url: r.provider for r in resp.results}
    assert providers_by_url["https://example.com/a"] == "anysearch"
    assert providers_by_url["https://example.com/t"] == "tavily"


def test_fetch_caches_full_untruncated_content(isolated_env: Path) -> None:
    network_calls = 0
    full_body = "A" * 12000

    def handler(request: HttpRequest) -> HttpResponse:
        nonlocal network_calls
        network_calls += 1
        return HttpResponse(
            200,
            json={"code": 0, "data": {"url": "https://1.1.1.1/doc", "title": "Doc", "content": full_body}},
        )

    rt = make_runtime(isolated_env, handler)
    first = rt.router.fetch(FetchRequest(url="https://1.1.1.1/doc", use="anysearch", no_key=True))
    assert first.ok is True and first.cached is False
    assert first.result is not None and len(first.result.content) == 12000

    second = rt.router.fetch(FetchRequest(url="https://1.1.1.1/doc", use="anysearch", no_key=True))
    assert second.ok is True and second.cached is True and second.cost.amount == 0.0
    assert second.result is not None and second.result.content == full_body
    assert network_calls == 1
