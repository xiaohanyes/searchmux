"""Tests for native/loop batch fetch, circuit breaker behavior, and 40-query eval dataset integrity."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from searchmux.core.http import HttpRequest, HttpResponse
import pytest
from tests.conftest import CliRunner

from searchmux.cli.app import cli
from searchmux.core.models import ExitCode, FetchRequest, SearchRequest
from tests.conftest import make_runtime


def test_tavily_native_batch_fetch_uses_single_http_call(isolated_env: Path) -> None:
    http_calls = 0

    def handler(request: HttpRequest) -> HttpResponse:
        nonlocal http_calls
        http_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        assert request.url.path == "/extract"
        assert body["urls"] == ["https://1.1.1.1/a", "https://1.1.1.1/b"]
        return HttpResponse(
            200,
            json={
                "results": [
                    {"url": "https://1.1.1.1/a", "title": "A", "raw_content": "# Content A"},
                    {"url": "https://1.1.1.1/b", "title": "B", "raw_content": "# Content B"},
                ]
            },
        )

    rt = make_runtime(isolated_env, handler)
    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["fetch", "https://1.1.1.1/a", "https://1.1.1.1/b", "-p", "tavily", "--free"],
        obj=rt,
    )
    assert res.exit_code == int(ExitCode.OK)
    data = json.loads(res.output)
    assert data["batch"] is True
    assert data["succeeded"] == 2 and data["failed"] == 0
    assert http_calls == 1  # Single batched HTTP call!

    # Second batch call hits SQLite cache with 0 additional HTTP calls
    res2 = runner.invoke(
        cli,
        ["fetch", "https://1.1.1.1/a", "https://1.1.1.1/b", "-p", "tavily", "--free"],
        obj=rt,
    )
    assert res2.exit_code == 0
    data2 = json.loads(res2.output)
    assert all(item["cached"] is True for item in data2["items"])
    assert http_calls == 1


def test_exa_native_batch_fetch_and_urls_file(isolated_env: Path) -> None:
    http_calls = 0

    def handler(request: HttpRequest) -> HttpResponse:
        nonlocal http_calls
        http_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        assert request.url.path == "/contents"
        assert len(body["urls"]) == 2
        return HttpResponse(
            200,
            json={
                "results": [
                    {"url": "https://1.1.1.1/x", "title": "X", "text": "Body X"},
                    {"url": "https://1.1.1.1/y", "title": "Y", "text": "Body Y"},
                ]
            },
        )

    urls_file = isolated_env / "urls.txt"
    urls_file.write_text("# comment\nhttps://1.1.1.1/x\nhttps://1.1.1.1/y\n", encoding="utf-8")

    rt = make_runtime(isolated_env, handler, keys={"exa": "exa-batch-key"})
    runner = CliRunner()
    res = runner.invoke(
        cli,
        ["fetch", "--urls-file", str(urls_file), "-p", "exa"],
        obj=rt,
    )
    assert res.exit_code == 0
    data = json.loads(res.output)
    assert data["succeeded"] == 2
    assert http_calls == 1


def test_circuit_breaker_skips_in_chain_but_allows_explicit_pin(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(request.url.host)
        if request.url.host == "api.anysearch.com":
            return HttpResponse(503, text="service unavailable")
        if request.url.host == "api.tavily.com":
            return HttpResponse(
                200,
                json={"results": [{"title": "Tavily OK", "url": "https://example.com/tv", "content": "ok"}]},
            )
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler)
    # 3 consecutive failures open the circuit for anysearch
    for _ in range(3):
        r = rt.router.search(SearchRequest(query="q", chain=["anysearch", "tavily"], no_key=True))
        assert r.ok is True and r.provider == "tavily"

    # 4th chain call skips anysearch immediately without hitting network
    calls.clear()
    r4 = rt.router.search(SearchRequest(query="q", chain=["anysearch", "tavily"], no_key=True))
    assert r4.ok is True and r4.provider == "tavily"
    assert calls == ["api.tavily.com"]
    assert r4.attempts[0].outcome == "skipped:circuit_open"

    # Explicit --use pin still attempts anysearch despite open circuit
    calls.clear()
    r_pin = rt.router.search(SearchRequest(query="q", use="anysearch", no_key=True))
    assert r_pin.ok is False
    assert calls == ["api.anysearch.com"]


def test_eval_dataset_has_40_balanced_cases_and_dry_run_works() -> None:
    root = Path(__file__).resolve().parents[2]
    queries_path = root / "evals" / "queries.jsonl"
    assert queries_path.is_file()
    rows = [json.loads(line) for line in queries_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 40
    by_cat: dict[str, int] = {}
    for row in rows:
        by_cat[row["category"]] = by_cat.get(row["category"], 0) + 1
    assert by_cat == {"cn_freshness": 10, "en_docs": 10, "long_tail": 10, "url_fetch": 10}

    proc = subprocess.run(
        [
            sys.executable,
            str(root / "evals" / "run_eval.py"),
            "--providers",
            "deepseek,yuanbao,anysearch,context7",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["ok"] is True
    assert out["case_count"] == 40
    # deepseek=40, yuanbao=30 (search-only), anysearch=40, context7=20 (en_docs + url_fetch) => 130
    assert out["planned_runs"] == 130
