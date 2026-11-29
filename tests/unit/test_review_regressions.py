"""Regression tests covering contract, paid-gate, and security review fixes."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from searchmux.core.http import HttpRequest, HttpResponse
import pytest

from searchmux.core.doctor import run_doctor
from searchmux.core.models import ErrorKind, ExitCode, FetchRequest, SearchRequest
from searchmux.core.pricing import estimate_cost
from searchmux.core.security import redact_url_userinfo, scrub_payload
from searchmux.core.store import StateStore
from searchmux.providers.registry import ProviderRegistry
from tests.conftest import make_runtime


# Fix #1: Yuanbao REST /SearchPro Cnt must be int (Standard ¥0.02), and express edition must omit Cnt/Mode/Industry
def test_yuanbao_standard_int_cnt_pricing_and_express_edition_omits_cnt(isolated_env: Path) -> None:
    seen_args: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.path == "/SearchPro":
            body = json.loads(request.content.decode("utf-8"))
            seen_args.append(body)
            return HttpResponse(
                200,
                json={"Pages": [{"title": "T", "url": "https://example.cn/1", "passage": "p", "site": "站点名"}]},
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"yuanbao": "yb-key-123"})
    # Standard catalog price must be ¥0.02 (consistent with Cnt/Mode support)
    yb_manifest = rt.registry.get("yuanbao").manifest
    assert yb_manifest.pricing.search.base == 0.02

    # Standard mode sends integer Cnt and leaves via=None
    r_std = rt.router.search(SearchRequest(query="test", limit=15, use="yuanbao"))
    assert r_std.ok is True
    assert seen_args[0]["Cnt"] == 20 and type(seen_args[0]["Cnt"]) is int
    assert r_std.results[0].via is None

    # Express edition omits Cnt, Mode, Industry
    r_exp = rt.router.search(
        SearchRequest(
            query="test",
            limit=5,
            quality="deep",
            use="yuanbao",
            provider_opts={"edition": "express", "Industry": "finance"},
        )
    )
    assert r_exp.ok is True
    assert "Cnt" not in seen_args[1]
    assert "Mode" not in seen_args[1]
    assert "Industry" not in seen_args[1]


# Fix #3: --fanout must interleave/RRF across providers instead of slicing only the first provider
def test_fanout_interleaves_multiple_providers_when_first_fills_limit(isolated_env: Path) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                json={
                    "code": 0,
                    "data": {
                        "results": [
                            {"title": f"A{i}", "url": f"https://example.com/a{i}", "snippet": f"a{i}"}
                            for i in range(5)
                        ]
                    },
                },
            )
        if request.url.host == "api.tavily.com":
            return HttpResponse(
                200,
                json={
                    "results": [
                        {"title": f"T{i}", "url": f"https://example.com/t{i}", "content": f"t{i}"}
                        for i in range(5)
                    ]
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler)
    resp = rt.router.search(
        SearchRequest(query="multi", chain=["anysearch", "tavily"], fanout=True, no_key=True, limit=5)
    )
    assert resp.ok is True
    assert len(resp.results) == 5
    returned_providers = {r.provider for r in resp.results}
    assert returned_providers == {"anysearch", "tavily"}
    assert resp.provider == "mixed"

    # When limit=1, only one provider appears in final results -> top-level provider must NOT falsely say "mixed"
    resp1 = rt.router.search(
        SearchRequest(query="single", chain=["anysearch", "tavily"], fanout=True, no_key=True, limit=1)
    )
    assert resp1.ok is True
    assert len(resp1.results) == 1
    assert resp1.provider == resp1.results[0].provider


# Fix #4: Calendar month reset, credit-based quota units, and Context7 keyed-first + anon exhaustion promotion
def test_calendar_month_and_credit_unit_quota_accounting(tmp_path: Path) -> None:
    reg = ProviderRegistry()
    store = StateStore(tmp_path / "state.db")
    tv = reg.get("tavily").manifest

    # 500 Tavily `deep` searches consume 500 * 2 = 1000 credits (exhausts 1000/month free tier!)
    nov_15 = datetime(2026, 11, 15, 12, 0, tzinfo=timezone.utc).timestamp()
    for _ in range(500):
        store.record_usage(
            provider="tavily",
            op="search",
            mode="keyed",
            ok=True,
            latency_ms=100,
            cost_amount=0.0,
            cost_currency="USD",
            quota_units=2.0,
            ts=nov_15,
        )

    # On Nov 20 (same calendar month): 1000 credits already spent -> next deep call MUST be billed $0.016!
    nov_20 = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc).timestamp()
    over_cost = estimate_cost(tv, operation="search", mode="keyed", results=5, quality="deep", store=store, now=nov_20)
    assert over_cost.amount == 0.016
    assert over_cost.quota_units == 2.0

    # On Dec 1 (new calendar month, only 16 days later, NOT 30 rolling days!): quota MUST reset to $0.0!
    dec_1 = datetime(2026, 12, 1, 0, 5, tzinfo=timezone.utc).timestamp()
    reset_cost = estimate_cost(tv, operation="search", mode="keyed", results=5, quality="deep", store=store, now=dec_1)
    assert reset_cost.amount == 0.0

    # Tavily fetch consumes 0.2 credit/page (5 URLs = 1 credit)
    fetch_cost = estimate_cost(tv, operation="fetch", mode="keyed", pages=5, store=store, now=dec_1)
    assert fetch_cost.quota_units == 1.0


def test_context7_prefers_key_when_configured_and_promotes_when_anon_exhausted(isolated_env: Path) -> None:
    seen_auth: list[str | None] = []

    def handler(request: HttpRequest) -> HttpResponse:
        seen_auth.append(request.headers.get("authorization"))
        return HttpResponse(200, json={"results": [{"title": "Doc", "url": "https://nextjs.org/docs", "content": "hi"}]})

    rt = make_runtime(isolated_env, handler, keys={"context7": "ctx7sk-real-key"})
    # Default (no --prefer-free): with CONTEXT7_API_KEY configured, MUST use keyed mode!
    r_keyed = rt.router.search(SearchRequest(query="streaming", use="context7"))
    assert r_keyed.ok is True
    assert r_keyed.mode == "keyed"
    assert seen_auth[-1] == "Bearer ctx7sk-real-key"

    # Even with --prefer-free, once anonymous quota (1000/month) is locally exhausted, promote to keyed!
    for _ in range(1000):
        rt.store.record_usage(
            provider="context7",
            op="search",
            mode="anonymous",
            ok=True,
            latency_ms=50,
            cost_amount=0.0,
            cost_currency="USD",
            quota_units=1.0,
        )
    r_promoted = rt.router.search(SearchRequest(query="streaming", use="context7", prefer_free=True))
    assert r_promoted.ok is True
    assert r_promoted.mode == "keyed"
    assert seen_auth[-1] == "Bearer ctx7sk-real-key"


# Fix #5: Batch fetch respects allow_paid=False AND rechecks reported URLs against SSRF
def test_batch_fetch_blocks_paid_fallback_when_allow_paid_false_and_blocks_private_redirect(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(f"{request.url.host}{request.url.path}")
        if request.url.host == "api.exa.ai" and request.url.path == "/contents":
            # URL 1 redirects to loopback 127.0.0.1 (must be rejected by post-fetch SSRF check!)
            # URL 2 fails extraction and falls through to step 3 loop
            return HttpResponse(
                200,
                json={
                    "results": [
                        {
                            "id": "https://1.1.1.1/u1",
                            "url": "http://127.0.0.1/secret",
                            "title": "Admin",
                            "text": "internal secret",
                        },
                    ],
                    "statuses": [
                        {"id": "https://1.1.1.1/u2", "status": "error", "error": "failed"},
                    ],
                },
            )
        if request.url.host == "api.deepseek.com" and request.url.path == "/v1/tools/fetch":
            return HttpResponse(200, json={"title": "DS", "content": "should not run when allow_paid=False"})
        return HttpResponse(404)

    # With allow_paid=False: Exa runs within $10/mo free pool, while paid DeepSeek MUST NOT be called!
    rt = make_runtime(isolated_env, handler, keys={"exa": "exa-key-123", "deepseek": "ds-key-123"})
    req = FetchRequest(
        url="https://1.1.1.1/u1",
        chain=["exa", "deepseek"],
        allow_private=False,
    )
    payload, exit_code = rt.router.fetch_many(["https://1.1.1.1/u1", "https://1.1.1.1/u2"], req)

    # URL 1 was blocked on private redirect (NOT returned, NOT cached!)
    item1 = payload["items"][0]
    assert item1["ok"] is False
    assert item1["attempts"][0]["outcome"] == f"error:{ErrorKind.POLICY_REJECTED.value}"
    assert rt.store.get_cached_fetch("https://1.1.1.1/u1") is None

    # URL 2 could NOT call paid DeepSeek because allow_paid=False!
    assert "api.deepseek.com/v1/tools/fetch" not in calls
    item2 = payload["items"][1]
    assert item2["ok"] is False
    assert exit_code in (ExitCode.ALL_FAILED, ExitCode.PAID_DISABLED)


# Fix #6: searchmux doctor and scrub_payload must redact proxy URL userinfo passwords
def test_doctor_redacts_proxy_credentials(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://alice:super_secret_pw@proxy.corp.local:8080")
    assert redact_url_userinfo("http://alice:super_secret_pw@proxy.corp.local:8080") == "http://***@proxy.corp.local:8080"
    assert redact_url_userinfo("socks5h://bob:p@ss@127.0.0.1:1080") == "socks5h://***@127.0.0.1:1080"

    def handler(request: HttpRequest) -> HttpResponse:
        return HttpResponse(200)

    rt = make_runtime(isolated_env, handler)
    report = run_doctor(
        [rt.registry.get("deepseek").manifest],
        store=rt.store,
        config=rt.config,
        client_factory=rt.client_factory,
        proxy=True,
        use_cache=False,
    )
    serialized = json.dumps(report)
    assert "super_secret_pw" not in serialized
    assert "alice" not in serialized
    assert report["proxy_env"]["HTTPS_PROXY"] == "http://***@proxy.corp.local:8080"

    # Defense-in-depth inside scrub_payload as well
    scrubbed = scrub_payload({"proxy_env": {"HTTP_PROXY": "http://u:pw123@127.0.0.1:7890"}})
    assert "pw123" not in json.dumps(scrubbed)
    assert scrubbed["proxy_env"]["HTTP_PROXY"] == "http://***@127.0.0.1:7890"


# Fix #7: AnySearch HTTP 200 body non-0 codes (401/402) stop chain immediately and drop 402 body
def test_anysearch_http_200_body_401_and_402_are_fatal_and_402_scrubbed(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler_402(request: HttpRequest) -> HttpResponse:
        calls.append(request.url.host)
        if request.url.host == "api.anysearch.com":
            return HttpResponse(
                200,
                headers={"x-request-id": "req-body-402"},
                json={"code": 402, "message": "auto_key=as_secret_leaked_in_200_body"},
            )
        return HttpResponse(200, json={"results": [{"title": "Should Not Fallback", "url": "https://x.com", "content": "x"}]})

    rt402 = make_runtime(isolated_env, handler_402)
    resp = rt402.router.search(SearchRequest(query="q", chain=["anysearch", "tavily"], no_key=True))
    assert resp.ok is False
    assert resp.exit_code == ExitCode.AUTH_OR_BALANCE
    assert calls == ["api.anysearch.com"]  # Stopped immediately, no fallback to tavily!
    serialized = json.dumps(resp.to_dict())
    assert "as_secret_leaked_in_200_body" not in serialized
    assert "req-body-402" in serialized

    calls.clear()

    def handler_401(request: HttpRequest) -> HttpResponse:
        calls.append(request.url.host)
        if request.url.host == "api.anysearch.com":
            return HttpResponse(200, json={"code": 401, "message": "invalid token"})
        return HttpResponse(200, json={"results": []})

    rt401 = make_runtime(isolated_env, handler_401)
    resp401 = rt401.router.search(SearchRequest(query="q", chain=["anysearch", "tavily"], no_key=True))
    assert resp401.ok is False
    assert resp401.exit_code == ExitCode.AUTH_OR_BALANCE
    assert calls == ["api.anysearch.com"]
