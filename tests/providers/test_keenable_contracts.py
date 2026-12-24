"""Offline contract tests for the built-in Keenable provider (/v1/search, /v1/fetch, /public twins)."""

from __future__ import annotations

import json
from pathlib import Path

from searchmux.cli.app import cli
from searchmux.core.http import HttpRequest, HttpResponse
from searchmux.core.models import ErrorKind, ExitCode, FetchRequest, SearchRequest
from tests.conftest import CliRunner, make_runtime


def test_keenable_keyed_and_keyless_search_contract(isolated_env: Path) -> None:
    captured: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8"))
        captured.append(
            {
                "path": request.url.path,
                "headers": {k.lower(): v for k, v in request.headers.items()},
                "body": body,
            }
        )
        return HttpResponse(
            200,
            json={
                "id": "srh_test",
                "query": body["query"],
                "mode": body.get("mode", "pro"),
                "results": [
                    {
                        "title": "Keenable Hit",
                        "url": "https://docs.keenable.ai/api-reference/search",
                        "snippet": "Ranked markdown excerpt",
                        "published_at": "2026-10-30T00:00:00Z",
                        "acquired_at": "2026-11-03T08:57:22Z",
                    }
                ],
                "usage": {"sku": "search.realtime", "amount": 1, "credits": 1, "paid": False},
            },
        )

    # 1. Keyless search -> POST /v1/search/public with X-Keenable-Title header
    rt_anon = make_runtime(isolated_env, handler)
    r_anon = rt_anon.router.search(
        SearchRequest(
            query="python uv",
            limit=3,
            quality="fast",
            site="docs.astral.sh",
            recency="week",
            use="keenable",
            no_key=True,
        )
    )
    assert r_anon.ok is True
    assert r_anon.mode == "anonymous"
    assert r_anon.cost.amount == 0.0
    assert r_anon.results[0].published == "2026-10-30T00:00:00Z"
    assert captured[0]["path"] == "/v1/search/public"
    assert captured[0]["headers"].get("x-keenable-title") == "searchmux"
    assert "x-api-key" not in captured[0]["headers"]
    assert captured[0]["body"]["mode"] == "realtime"
    assert captured[0]["body"]["site"] == "docs.astral.sh"
    assert captured[0]["body"]["published_after"] == "7d"
    assert captured[0]["body"]["max_results"] == 3

    # 2. Keyed search -> POST /v1/search with X-API-Key header and 100k/mo free allowance
    rt_keyed = make_runtime(isolated_env, handler, keys={"keenable": "keen_secret_12345"})
    r_keyed = rt_keyed.router.search(
        SearchRequest(
            query="llm quantization",
            limit=5,
            quality="balanced",
            use="keenable",
            provider_opts={"snippet_max_length": "400", "exclude_domains": '["pinterest.com"]'},
            raw=True,
        )
    )
    assert r_keyed.ok is True
    assert r_keyed.mode == "keyed"
    assert r_keyed.cost.amount == 0.0
    assert captured[1]["path"] == "/v1/search"
    assert captured[1]["headers"].get("x-api-key") == "keen_secret_12345"
    assert "x-keenable-title" not in captured[1]["headers"]
    assert captured[1]["body"]["mode"] == "pro"
    assert captured[1]["body"]["snippet_max_length"] == 400
    assert captured[1]["body"]["exclude_domains"] == ["pinterest.com"]
    assert r_keyed.raw is not None and r_keyed.raw["id"] == "srh_test"


def test_keenable_fetch_ergonomic_opts_and_error_classification(isolated_env: Path) -> None:
    captured: list[dict] = []

    def handler(request: HttpRequest) -> HttpResponse:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"path": request.url.path, "body": body})
        url = body["urls"][0]
        if url.endswith("/ok"):
            return HttpResponse(
                200,
                json={
                    "status": "ok",
                    "results": [
                        {
                            "status": "ok",
                            "url": "https://1.1.1.1/ok/",
                            "title": "OK Page",
                            "content": "# Markdown Content",
                            "structured": {"version": "2.0"},
                            "truncated": False,
                            "total_chars": 18,
                        }
                    ],
                },
            )
        if url.endswith("/blocked-403"):
            return HttpResponse(
                403,
                json={"error": "Target blocked", "code": "target_blocked", "type": "target_error"},
            )
        if url.endswith("/revoked-403"):
            return HttpResponse(
                403,
                json={"error": "Forbidden", "code": "revoked_api_key", "type": "auth_error"},
            )
        if url.endswith("/paywalled"):
            return HttpResponse(
                200,
                json={
                    "status": "failed",
                    "results": [
                        {
                            "url": url,
                            "status": "no_content",
                            "error": {
                                "status": 422,
                                "code": "target_paywalled",
                                "message": "Requires subscription",
                            },
                        }
                    ],
                },
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"keenable": "keen_key_999"})

    # Ergonomic flat opts route into `content` and `retrieval` nested objects
    ok_resp = rt.router.fetch(
        FetchRequest(
            url="https://1.1.1.1/ok",
            use="keenable",
            provider_opts={"prompt": "Summarize", "max_chars": "2000", "max_age_hours": "0"},
        )
    )
    assert ok_resp.ok is True
    assert ok_resp.result is not None
    assert ok_resp.result.content == "# Markdown Content"
    assert ok_resp.result.meta == {"structured": {"version": "2.0"}}
    assert captured[0]["path"] == "/v1/fetch"
    assert captured[0]["body"] == {
        "urls": ["https://1.1.1.1/ok"],
        "content": {"prompt": "Summarize", "max_chars": 2000},
        "retrieval": {"max_age_hours": 0},
    }

    # HTTP 403 target_blocked -> POLICY_REJECTED (fallback-eligible -> ALL_FAILED in pin, NOT AUTH_OR_BALANCE)
    blk = rt.router.fetch(FetchRequest(url="https://1.1.1.1/blocked-403", use="keenable"))
    assert blk.ok is False
    assert blk.exit_code == ExitCode.ALL_FAILED
    assert blk.attempts[0].outcome == f"error:{ErrorKind.POLICY_REJECTED.value}"

    # HTTP 403 revoked_api_key -> AUTH_ERROR (fatal -> AUTH_OR_BALANCE)
    rev = rt.router.fetch(FetchRequest(url="https://1.1.1.1/revoked-403", use="keenable"))
    assert rev.ok is False
    assert rev.exit_code == ExitCode.AUTH_OR_BALANCE
    assert rev.attempts[0].outcome == f"error:{ErrorKind.AUTH_ERROR.value}"

    # HTTP 200 per-item error (422 target_paywalled) -> POLICY_REJECTED
    pw = rt.router.fetch(FetchRequest(url="https://1.1.1.1/paywalled", use="keenable"))
    assert pw.ok is False
    assert pw.exit_code == ExitCode.ALL_FAILED
    assert pw.attempts[0].outcome == f"error:{ErrorKind.POLICY_REJECTED.value}"


def test_keenable_native_batch_fetch_chunks_keyless_and_maps_positionally(isolated_env: Path) -> None:
    batch_sizes: list[int] = []

    def handler(request: HttpRequest) -> HttpResponse:
        assert request.url.path == "/v1/fetch/public"
        body = json.loads(request.content.decode("utf-8"))
        batch_sizes.append(len(body["urls"]))
        results = []
        for u in body["urls"]:
            # Simulate trailing-slash normalization by upstream
            results.append(
                {
                    "status": "ok",
                    "url": u + "/",
                    "title": f"Title {u}",
                    "content": f"Body for {u}",
                }
            )
        return HttpResponse(200, json={"status": "ok", "results": results})

    rt = make_runtime(isolated_env, handler)
    urls = [f"https://1.1.1.1/p{i}" for i in range(12)]
    runner = CliRunner()
    res = runner.invoke(cli, ["fetch", *urls, "-p", "keenable", "--free"], obj=rt)
    assert res.exit_code == int(ExitCode.OK)
    data = json.loads(res.stdout)
    assert data["batch"] is True
    assert data["succeeded"] == 12 and data["failed"] == 0
    # Keyless /v1/fetch/public limit is 10 URLs per call -> auto-chunked into [10, 2]
    assert batch_sizes == [10, 2]
