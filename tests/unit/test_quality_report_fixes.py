"""Regression tests for P1-P3 quality report findings."""

from __future__ import annotations

import json
from pathlib import Path

from searchmux.cli.app import cli
from searchmux.core.http import HttpRequest, HttpResponse
from searchmux.core.models import ExitCode, FetchRequest, OpRequest, SearchRequest
from searchmux.providers.base import detect_antibot_challenge, normalize_published_date, sanitize_search_url
from tests.conftest import CliRunner, make_runtime


def test_anysearch_url_sanitization_unwraps_and_filters_google_goto(isolated_env: Path) -> None:
    assert sanitize_search_url("https://www.google.com/url?q=https://docs.python.org/3/")[0] == "https://docs.python.org/3/"
    assert sanitize_search_url("https://www.google.com/goto?url=CAESeAHEIkXXueiBBFXWrxUW&gsessionid=abc") == (None, True)
    assert sanitize_search_url("https://docs.python.org/3/") == ("https://docs.python.org/3/", False)

    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={
                    "code": 0,
                    "data": {
                        "results": [
                            {"title": "Good", "url": "https://docs.python.org/3/whatsnew/3.14.html", "snippet": "ok"},
                            {
                                "title": "Opaque",
                                "url": "https://www.google.com/goto?url=CAESeAHEIkXX&gsessionid=xyz",
                                "snippet": "opaque",
                            },
                            {
                                "title": "Wrapped",
                                "url": "https://www.google.com/url?q=https://peps.python.org/pep-0703/&sa=U",
                                "snippet": "wrapped",
                            },
                        ]
                    },
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"anysearch": "as-k"})
    resp = rt.router.search(SearchRequest(query="python 3.14", use="anysearch", limit=5))
    assert resp.ok is True
    assert [r.url for r in resp.results] == [
        "https://docs.python.org/3/whatsnew/3.14.html",
        "https://peps.python.org/pep-0703/",
    ]
    assert any("filtered 1 unresolvable redirect URL" in w for w in resp.warnings)


def test_truncation_warnings_and_meta_consistent_for_keenable_and_anysearch(isolated_env: Path) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.keenable.ai" and request.url.path == "/v1/fetch":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {
                            "url": "https://1.1.1.1/paper.pdf",
                            "status": "ok",
                            "title": "Paper",
                            "content": "A" * 50000,
                            "truncated": True,
                            "total_chars": 70895,
                        }
                    ]
                },
            )
        if request.url.host == "api.anysearch.com" and request.url.path == "/v1/extract":
            return HttpResponse(
                200,
                json={
                    "code": 0,
                    "data": {
                        "url": "https://1.1.1.1/paper.pdf",
                        "title": "Paper",
                        "content": ("B" * 49975) + "\n\n...(content truncated)",
                    },
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"keenable": "k", "anysearch": "a"}, config_overrides={"default_fetch_max_chars": 0})
    k_resp = rt.router.fetch(FetchRequest(url="https://1.1.1.1/paper.pdf", use="keenable", no_cache=True))
    assert k_resp.ok is True and k_resp.result is not None
    assert k_resp.result.meta == {"truncated": True, "total_chars": 70895}
    assert any("truncated at 50000/70895 chars" in w for w in k_resp.warnings)

    a_resp = rt.router.fetch(FetchRequest(url="https://1.1.1.1/paper.pdf", use="anysearch", no_cache=True))
    assert a_resp.ok is True and a_resp.result is not None
    assert a_resp.result.meta == {"truncated": True}
    assert any("truncated" in w for w in a_resp.warnings)


def test_antibot_challenge_rejected_in_tavily_batch_and_falls_back_in_auto(isolated_env: Path) -> None:
    zhihu_block = (
        "# 安全验证 - 知乎\n\n"
        "[![Image 1](https://www.zhihu.com/account/unhuman?type=S6E3V1)](javascript:void(0))\n"
        "系统监测到您的网络环境存在异常，为保证您的正常访问，请点击下方验证按钮进行验证。"
    )
    assert detect_antibot_challenge("安全验证 - 知乎", zhihu_block, "https://zhuanlan.zhihu.com/p/1") is not None
    # Long legitimate article discussing CAPTCHA/anti-bot must NOT trigger false positives
    long_article = "# How Cloudflare Turnstile and 安全验证 work\n\n" + ("Detailed technical analysis. " * 150)
    assert detect_antibot_challenge("How Cloudflare works", long_article, "https://blog.example/cf") is None

    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.tavily.com" and request.url.path == "/extract":
            body = json.loads(request.content.decode("utf-8"))
            rows = []
            for u in body["urls"]:
                if "1.1.1.2" in u:
                    rows.append({"url": u, "title": "安全验证 - 知乎", "raw_content": zhihu_block})
                else:
                    rows.append({"url": u, "title": "Docs", "raw_content": "Real documentation body."})
            return HttpResponse(200, json={"results": rows, "failed_results": []})
        if request.url.host == "api.keenable.ai" and request.url.path == "/v1/fetch":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {
                            "url": "https://1.1.1.2/p/1",
                            "status": "ok",
                            "title": "Zhihu Full Article",
                            "content": "Full real Zhihu article body extracted cleanly.",
                        }
                    ]
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"tavily": "t", "keenable": "k"})

    # 1. Pinned -p tavily batch must mark the Zhihu block page as failed (not ok: true) and never cache it
    payload_pin, code_pin = rt.router.fetch_many(
        ["https://1.1.1.1/doc", "https://1.1.1.2/p/1"],
        FetchRequest(url="https://1.1.1.1/doc", use="tavily", no_cache=True),
    )
    assert code_pin == ExitCode.OK
    assert payload_pin["succeeded"] == 1 and payload_pin["failed"] == 1
    assert payload_pin["items"][0]["ok"] is True
    assert payload_pin["items"][1]["ok"] is False
    assert "anti-bot" in (payload_pin["items"][1]["error"] or "")
    assert rt.store.get_cached_fetch("https://1.1.1.2/p/1") is None

    # 2. Chain tavily,keenable falls back to keenable for the blocked URL!
    payload_chain, code_chain = rt.router.fetch_many(
        ["https://1.1.1.1/doc", "https://1.1.1.2/p/1"],
        FetchRequest(url="https://1.1.1.1/doc", chain=["tavily", "keenable"], no_cache=True),
    )
    assert code_chain == ExitCode.OK
    assert payload_chain["succeeded"] == 2 and payload_chain["failed"] == 0
    assert payload_chain["items"][0]["provider"] == "tavily"
    assert payload_chain["items"][1]["provider"] == "keenable"
    assert "Full real Zhihu article" in payload_chain["items"][1]["result"]["content"]


def test_published_dates_normalized_to_iso_8601_across_providers(isolated_env: Path) -> None:
    assert normalize_published_date("2026-10-06T00:00:00.000Z") == "2026-10-06T00:00:00Z"
    assert normalize_published_date("Wed, 23 Dec 2026 00:00:00 GMT") == "2026-12-23T00:00:00Z"
    assert normalize_published_date("2026/10/07") == "2026-10-07"
    assert normalize_published_date("") is None

    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.exa.ai":
            return HttpResponse(
                200,
                json={"results": [{"title": "E", "url": "https://e.ex", "highlights": ["x"], "publishedDate": "2026-10-06T00:00:00.000Z"}]},
            )
        if request.url.host == "api.wsa.cloud.tencent.com":
            return HttpResponse(
                200,
                json={"Pages": [{"title": "Y", "url": "https://y.ex", "passage": "x", "date": "2026/10/07 15:33:00"}]},
            )
        if request.url.host == "api.tavily.com":
            return HttpResponse(
                200,
                json={"results": [{"title": "T", "url": "https://t.ex", "content": "x", "published_date": "Wed, 23 Dec 2026 00:00:00 GMT"}]},
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"exa": "e", "yuanbao": "y", "tavily": "t"})
    assert rt.router.search(SearchRequest(query="q", use="exa")).results[0].published == "2026-10-06T00:00:00Z"
    assert rt.router.search(SearchRequest(query="q", use="yuanbao")).results[0].published == "2026-10-07T15:33:00+08:00"
    assert rt.router.search(SearchRequest(query="q", use="tavily")).results[0].published == "2026-12-23T00:00:00Z"


def test_auto_routing_demotes_yuanbao_for_english_queries_and_keeps_it_for_chinese(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(request.url.host)
        if request.url.host == "api.tavily.com":
            return HttpResponse(200, json={"results": [{"title": "T", "url": "https://t.ex", "content": "ok"}]})
        if request.url.host == "api.wsa.cloud.tencent.com":
            return HttpResponse(200, json={"Pages": [{"title": "Y", "url": "https://y.ex", "passage": "ok"}]})
        return HttpResponse(404)

    rt = make_runtime(
        isolated_env,
        handler,
        keys={"yuanbao": "yb-k", "tavily": "tv-k"},
        config_overrides={"disabled_providers": {"keenable", "exa"}},
    )

    # English query -> global Tavily beats CN Yuanbao
    r_en = rt.router.search(SearchRequest(query="Python 3.14 free threading"))
    assert r_en.ok and r_en.provider == "tavily"
    assert calls == ["api.tavily.com"]

    # Chinese query -> Yuanbao (priority 20) beats Tavily (priority 25)
    calls.clear()
    r_zh = rt.router.search(SearchRequest(query="成都地铁13号线开通时间"))
    assert r_zh.ok and r_zh.provider == "yuanbao"
    assert calls == ["api.wsa.cloud.tencent.com"]


def test_tavily_map_and_crawl_default_same_domain_and_filter_external(isolated_env: Path) -> None:
    captured_bodies: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        if request.url.path == "/map":
            return HttpResponse(
                200,
                json={
                    "base_url": "https://docs.astral.sh/uv/",
                    "results": [
                        "https://docs.astral.sh/uv",
                        "https://docs.astral.sh/uv/concepts/",
                        "https://squidfunk.github.io/mkdocs-material",
                        "https://github.com/astral-sh/uv",
                    ],
                },
            )
        if request.url.path == "/crawl":
            return HttpResponse(
                200,
                json={
                    "base_url": "https://docs.astral.sh/uv/",
                    "results": [
                        {"url": "https://docs.astral.sh/uv", "raw_content": "uv docs"},
                        {"url": "https://github.com/astral-sh/ruff", "raw_content": "ruff"},
                    ],
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"tavily": "tv-k"})
    m_default = rt.router.execute_op(OpRequest(provider="tavily", op="map", params={"url": "https://docs.astral.sh/uv/"}))
    assert m_default.ok is True
    assert captured_bodies[-1]["allow_external"] is False
    assert m_default.data["results"] == ["https://docs.astral.sh/uv", "https://docs.astral.sh/uv/concepts/"]
    assert any("filtered 2 external-domain" in w for w in m_default.warnings)

    m_ext = rt.router.execute_op(
        OpRequest(provider="tavily", op="map", params={"url": "https://docs.astral.sh/uv/", "allow_external": "true"})
    )
    assert m_ext.ok is True
    assert captured_bodies[-1]["allow_external"] is True
    assert len(m_ext.data["results"]) == 4

    c_default = rt.router.execute_op(OpRequest(provider="tavily", op="crawl", params={"url": "https://docs.astral.sh/uv/"}))
    assert c_default.ok is True
    assert [r["url"] for r in c_default.data["results"]] == ["https://docs.astral.sh/uv"]


def test_keenable_deep_warning_and_usage_quota_unit(isolated_env: Path) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.keenable.ai":
            return HttpResponse(200, json={"results": [{"title": "K", "url": "https://k.ex", "snippet": "ok"}]})
        if request.url.host == "api.exa.ai":
            return HttpResponse(200, json={"results": [{"title": "E", "url": "https://e.ex", "highlights": ["ok"]}]})
        if request.url.host == "api.tavily.com":
            return HttpResponse(200, json={"results": [{"title": "T", "url": "https://t.ex", "content": "ok"}]})
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"keenable": "k", "exa": "e", "tavily": "t"})
    k_resp = rt.router.search(SearchRequest(query="test", use="keenable", quality="deep"))
    assert k_resp.ok is True
    assert any("same tier as balanced" in w for w in k_resp.warnings)

    assert rt.router.search(SearchRequest(query="test", use="exa")).ok is True
    assert rt.router.search(SearchRequest(query="test", use="tavily")).ok is True

    runner = CliRunner()
    res = runner.invoke(cli, ["usage"], obj=rt)
    assert res.exit_code == 0
    rows = {row["provider"]: row for row in json.loads(res.stdout)["usage"]}
    assert rows["exa"]["quota_unit"] == "USD"
    assert rows["tavily"]["quota_unit"] == "credit"
    assert rows["keenable"]["quota_unit"] == "request"
