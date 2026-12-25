"""Tests for search-to-fetch affinity, multi-agent SQLite concurrency, and audit fixes (A1-A4, C5)."""

from __future__ import annotations

import concurrent.futures
import json
import sqlite3
from pathlib import Path

from searchmux.core.http import HttpRequest, HttpResponse
from searchmux.core.models import ExitCode, FetchRequest, OpRequest, SearchRequest
from searchmux.core.store import StateStore
from tests.conftest import make_runtime


# ---------------------------------------------------------------------------
# 1. Search-to-Fetch Affinity (single + batch + fallback + context7 + yuanbao)
# ---------------------------------------------------------------------------
def test_single_fetch_affinity_prefers_search_origin_and_falls_back(isolated_env: Path) -> None:
    calls: list[tuple[str, str]] = []
    fail_exa_fetch = False

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append((request.url.host, request.url.path))
        if request.url.host == "api.exa.ai" and request.url.path == "/search":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {
                            "title": "Paper",
                            "url": "https://1.1.1.1/paper/?utm_source=exa&trk=123#intro",
                            "highlights": ["h"],
                        }
                    ],
                    "costDollars": {"total": 0.007},
                },
            )
        if request.url.host == "api.exa.ai" and request.url.path == "/contents":
            if fail_exa_fetch:
                return HttpResponse(503, text="upstream busy")
            return HttpResponse(
                200,
                json={
                    "results": [{"id": "https://1.1.1.1/paper", "url": "https://1.1.1.1/paper", "title": "Paper", "text": "Exa cached full text"}],
                    "costDollars": {"total": 0.001},
                },
            )
        if request.url.host == "api.keenable.ai" and request.url.path == "/v1/fetch":
            return HttpResponse(
                200,
                json={
                    "results": [{"url": "https://1.1.1.1/paper", "status": "ok", "title": "Paper", "content": "Keenable fallback text"}]
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"keenable": "k", "exa": "e"})

    # Step 1: Search via Exa (records normalized origin even with tracking params & trailing slash)
    s_resp = rt.router.search(SearchRequest(query="paper", use="exa"))
    assert s_resp.ok is True

    # Step 2: Auto fetch (omit -p) should prefer Exa ahead of default #1 Keenable!
    calls.clear()
    f_resp = rt.router.fetch(FetchRequest(url="https://1.1.1.1/paper", no_cache=True))
    assert f_resp.ok is True
    assert f_resp.provider == "exa"
    assert calls == [("api.exa.ai", "/contents")]

    # Step 3: If Exa fails, auto fetch seamlessly falls back to Keenable!
    fail_exa_fetch = True
    calls.clear()
    f_fb = rt.router.fetch(FetchRequest(url="https://1.1.1.1/paper", no_cache=True))
    assert f_fb.ok is True
    assert f_fb.provider == "keenable"
    assert calls == [("api.exa.ai", "/contents"), ("api.keenable.ai", "/v1/fetch")]

    # Step 4: Explicit pin (-p keenable) overrides affinity
    fail_exa_fetch = False
    calls.clear()
    f_pin = rt.router.fetch(FetchRequest(url="https://1.1.1.1/paper", use="keenable", no_cache=True))
    assert f_pin.ok is True
    assert f_pin.provider == "keenable"
    assert calls == [("api.keenable.ai", "/v1/fetch")]


def test_fetch_affinity_handles_context7_and_search_only_yuanbao(isolated_env: Path) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append((request.url.host, request.url.path))
        if request.url.host == "context7.com" and request.url.path == "/api/v3/search":
            return HttpResponse(
                200,
                json={"infoSnippets": [{"breadcrumb": "App Router", "pageId": "https://1.1.1.1/docs/app", "content": "doc"}]},
            )
        if request.url.host == "context7.com" and request.url.path == "/api/v3/fetch":
            return HttpResponse(
                200,
                json={"url": "https://1.1.1.1/docs/app", "title": "App Router", "highlights": [{"text": "Context7 doc chunk"}]},
            )
        if request.url.host == "api.wsa.cloud.tencent.com" and request.url.path == "/SearchPro":
            return HttpResponse(
                200,
                json={"Pages": [{"title": "CN", "url": "https://1.1.1.2/cn?trk=abc", "passage": "cn snippet"}]},
            )
        if request.url.host == "api.keenable.ai" and request.url.path == "/v1/fetch":
            return HttpResponse(
                200,
                json={"results": [{"url": "https://1.1.1.2/cn", "status": "ok", "title": "CN", "content": "Keenable CN body"}]},
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"keenable": "k", "context7": "c", "yuanbao": "y"})

    # 1. Context7 search -> auto fetch promotes context7 (even though corpus='docs' is excluded from default auto)
    assert rt.router.search(SearchRequest(query="App Router", use="context7")).ok is True
    calls.clear()
    f_c7 = rt.router.fetch(FetchRequest(url="https://1.1.1.1/docs/app", no_cache=True))
    assert f_c7.ok is True and f_c7.provider == "context7"
    assert calls == [("context7.com", "/api/v3/fetch")]

    # 2. Yuanbao search (search-only) -> auto fetch skips yuanbao and uses Keenable
    assert rt.router.search(SearchRequest(query="中文", use="yuanbao")).ok is True
    calls.clear()
    f_yb = rt.router.fetch(FetchRequest(url="https://1.1.1.2/cn", no_cache=True))
    assert f_yb.ok is True and f_yb.provider == "keenable"
    assert calls == [("api.keenable.ai", "/v1/fetch")]


def test_batch_fetch_affinity_and_no_duplicate_retry_on_partial_failure(isolated_env: Path) -> None:
    calls: list[tuple[str, str, list[str]]] = []

    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.exa.ai" and request.url.path == "/search":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {"title": "E1", "url": "https://1.1.1.1/e1", "highlights": ["h1"]},
                        {"title": "E2", "url": "https://1.1.1.2/e2", "highlights": ["h2"]},
                    ]
                },
            )
        if request.url.host == "api.exa.ai" and request.url.path == "/contents":
            body = json.loads(request.content.decode("utf-8"))
            urls = body["urls"]
            calls.append(("exa", "/contents", urls))
            # e1 succeeds, e2 fails on Exa
            return HttpResponse(
                200,
                json={
                    "results": [{"id": "https://1.1.1.1/e1", "url": "https://1.1.1.1/e1", "title": "E1", "text": "Exa E1"}],
                    "statuses": [{"id": "https://1.1.1.2/e2", "status": "error", "error": "blocked"}],
                    "costDollars": {"total": 0.001},
                },
            )
        if request.url.host == "api.keenable.ai" and request.url.path == "/v1/fetch":
            body = json.loads(request.content.decode("utf-8"))
            urls = body["urls"]
            calls.append(("keenable", "/v1/fetch", urls))
            return HttpResponse(
                200,
                json={
                    "results": [
                        {"url": u, "status": "ok", "title": "K", "content": f"Keenable body for {u}"}
                        for u in urls
                    ]
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"keenable": "k", "exa": "e"})

    # Search via Exa so both URLs have Exa affinity
    assert rt.router.search(SearchRequest(query="test", use="exa")).ok is True
    calls.clear()

    payload, code = rt.router.fetch_many(
        ["https://1.1.1.1/e1", "https://1.1.1.2/e2"],
        FetchRequest(url="https://1.1.1.1/e1", no_cache=True),
    )
    assert code == ExitCode.OK
    assert payload["succeeded"] == 2 and payload["failed"] == 0
    assert payload["items"][0]["provider"] == "exa"
    assert payload["items"][1]["provider"] == "keenable"

    # Crucial A2 check: Exa was called ONLY ONCE (batch); e2 fell back directly to Keenable without retrying Exa!
    exa_calls = [c for c in calls if c[0] == "exa"]
    assert len(exa_calls) == 1
    assert exa_calls[0][2] == ["https://1.1.1.1/e1", "https://1.1.1.2/e2"]
    assert any(c[0] == "keenable" and c[2] == ["https://1.1.1.2/e2"] for c in calls)


# ---------------------------------------------------------------------------
# 2. Multi-Agent Concurrency & Best-Effort Resilience for url_origins
# ---------------------------------------------------------------------------
def test_url_origins_composite_key_and_concurrent_multi_agent_safety(isolated_env: Path) -> None:
    db_path = isolated_env / "state.db"
    store = StateStore(db_path)

    # Composite PK (url_norm, provider): two agents searching the same URL preserve BOTH origins newest-first
    store.record_url_origins([("https://example.com/doc", "exa")], now=1000.0)
    store.record_url_origins([("https://example.com/doc", "keenable")], now=1010.0)
    assert store.get_url_origins("https://example.com/doc", now=1020.0) == ["keenable", "exa"]

    # Expired entries are ignored
    assert store.get_url_origins("https://example.com/doc", ttl_seconds=5, now=1020.0) == []

    # Multi-agent concurrent read/write stress across independent StateStore instances on the same WAL file
    errors: list[Exception] = []

    def agent_worker(agent_idx: int) -> None:
        try:
            agent_store = StateStore(db_path)
            provider = "exa" if agent_idx % 2 == 0 else "keenable"
            for j in range(15):
                url_norm = f"https://example.com/shared/{j % 5}"
                agent_store.record_url_origins([(url_norm, provider)])
                origins = agent_store.get_url_origins(url_norm)
                assert provider in origins
            batch = agent_store.get_url_origins_many([f"https://example.com/shared/{k}" for k in range(5)])
            assert len(batch) >= 1
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(agent_worker, range(8)))
    assert errors == []

    # Best-effort degradation: OperationalError on url_origins never crashes callers
    class _LockedStore(StateStore):
        def _connect(self) -> sqlite3.Connection:  # type: ignore[override]
            raise sqlite3.OperationalError("database is locked")

    locked = _LockedStore.__new__(_LockedStore)
    locked._write_lock = store._write_lock
    locked._last_origin_prune = 0.0
    locked.record_url_origins([("https://example.com/x", "exa")])
    assert locked.get_url_origins("https://example.com/x") == []
    assert locked.get_url_origins_many(["https://example.com/x"]) == {}


# ---------------------------------------------------------------------------
# 3. Audit Fixes: A1 (batch --raw), A3 (AnySearch dedup & sub_domain->tag),
#    A4 (Exa actual cost reconciliation), C5 (Tavily noise & Yuanbao trk)
# ---------------------------------------------------------------------------
def test_batch_fetch_raw_bypasses_cache_and_returns_raw_payload(isolated_env: Path) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.keenable.ai" and request.url.path == "/v1/fetch":
            body = json.loads(request.content.decode("utf-8"))
            return HttpResponse(
                200,
                json={
                    "results": [
                        {
                            "url": u,
                            "status": "ok",
                            "title": "Title",
                            "content": f"Body for {u}",
                            "vendor_extra": "kept_in_raw",
                            "favicon": "stripped_in_raw",
                        }
                        for u in body["urls"]
                    ]
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"keenable": "k"})
    urls = ["https://1.1.1.1/a", "https://1.1.1.2/b"]

    # Prime fetch cache with normal batch fetch
    p1, c1 = rt.router.fetch_many(urls, FetchRequest(url=urls[0]))
    assert c1 == ExitCode.OK and p1["succeeded"] == 2
    assert all("raw" not in it for it in p1["items"])

    # Now batch fetch with --raw MUST bypass cache and include cleaned `raw` on every item
    p2, c2 = rt.router.fetch_many(urls, FetchRequest(url=urls[0], raw=True))
    assert c2 == ExitCode.OK and p2["succeeded"] == 2
    for item in p2["items"]:
        assert item["cached"] is False
        assert "raw" in item
        assert item["raw"]["vendor_extra"] == "kept_in_raw"
        assert "favicon" not in item["raw"]


def test_anysearch_dedup_content_and_sub_domain_compat(isolated_env: Path) -> None:
    captured: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.anysearch.com" and request.url.path == "/v1/search":
            captured.append(json.loads(request.content.decode("utf-8")))
            return HttpResponse(
                200,
                json={
                    "code": 0,
                    "data": {
                        "results": [
                            {
                                "title": "Redundant",
                                "url": "https://example.com/1",
                                "snippet": "MCP is an open protocol.",
                                "content": "MCP is an open protocol. date: Jul 28, 2026",
                            },
                            {
                                "title": "Rich Vertical",
                                "url": "https://example.com/2",
                                "snippet": "Short preview",
                                "content": "Full structured code documentation with examples and API signatures.",
                            },
                        ]
                    },
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"anysearch": "a"})
    resp = rt.router.search(
        SearchRequest(
            query="streaming",
            use="anysearch",
            provider_opts={"sub_domain": "code.doc"},
        )
    )
    assert resp.ok is True
    # Auto-mapped sub_domain -> tag with helpful warning
    assert captured[-1]["tag"] == "code.doc"
    assert "sub_domain" not in captured[-1]
    assert any("mapped -o sub_domain=code.doc to tag=code.doc" in w for w in resp.warnings)

    # Item 0: content was merely snippet + trailing date -> omitted
    assert "content" not in resp.results[0].to_dict()
    # Item 1: rich vertical content -> preserved
    assert resp.results[1].content == "Full structured code documentation with examples and API signatures."


def test_exa_actual_cost_reconciliation_and_tavily_yuanbao_hygiene(isolated_env: Path) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.exa.ai" and request.url.path == "/findSimilar":
            return HttpResponse(
                200,
                json={
                    "results": [{"id": "https://example.com/sim", "title": "Sim", "url": "https://example.com/sim"}],
                    "costDollars": {"total": 0.004},
                },
            )
        if request.url.host == "api.tavily.com" and request.url.path == "/search":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {
                            "title": "MCP",
                            "url": "https://example.com/mcp",
                            "content": "## \u200b Key Details\n<!--THE END-->\nClean body",
                        }
                    ]
                },
            )
        if request.url.host == "api.wsa.cloud.tencent.com" and request.url.path == "/SearchPro":
            return HttpResponse(
                200,
                json={
                    "Pages": [
                        {"title": "Doc", "url": "https://docs.python.org/3/whatsnew/3.14.html", "passage": "first"},
                        {"title": "Doc Dup", "url": "https://docs.python.org/3/whatsnew/3.14.html?trk=feed_item", "passage": "dup"},
                    ]
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"exa": "e", "tavily": "t", "yuanbao": "y"})

    # A4: exa.similar manifest & actual upstream cost = $0.004
    sim = rt.router.execute_op(OpRequest(provider="exa", op="similar", url="https://example.com/a"))
    assert sim.ok is True
    assert sim.cost.quota_units == 0.004
    usage_rows = rt.store.query_usage(provider="exa")
    assert usage_rows[0]["quota_units"] == 0.004

    # C5: Tavily strips zero-width space and <!--THE END-->
    tv = rt.router.search(SearchRequest(query="mcp", use="tavily"))
    assert "\u200b" not in tv.results[0].snippet
    assert "<!--THE END-->" not in tv.results[0].snippet

    # C5: Yuanbao strips ?trk=... for URL dedup
    yb = rt.router.search(SearchRequest(query="python 3.14", use="yuanbao"))
    assert len(yb.results) == 1
