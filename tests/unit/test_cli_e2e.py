"""End-to-end CLI contract tests via in-process CliRunner for the slim flag surface."""

from __future__ import annotations

import json
from pathlib import Path

from searchmux.core.http import HttpRequest, HttpResponse
from tests.conftest import CliRunner

from searchmux.cli.app import cli
from searchmux.core.models import ExitCode
from tests.conftest import make_runtime


def test_cli_guide_providers_ops_search_fetch_and_usage(isolated_env: Path) -> None:
    def handler(request: HttpRequest) -> HttpResponse:
        if request.url.host == "api.anysearch.com" and request.url.path == "/v1/search":
            return HttpResponse(
                200,
                json={
                    "code": 0,
                    "data": {
                        "results": [
                            {
                                "title": "CLI Result",
                                "url": "https://1.1.1.1/article",
                                "snippet": "snippet",
                            }
                        ]
                    },
                },
            )
        if request.url.host == "api.anysearch.com" and request.url.path == "/v1/extract":
            return HttpResponse(
                200,
                json={
                    "code": 0,
                    "data": {
                        "url": "https://1.1.1.1/article",
                        "title": "CLI Article",
                        "content": "# Full Article",
                    },
                },
            )
        if request.url.host == "api.tavily.com" and request.url.path == "/crawl":
            return HttpResponse(200, json={"base_url": "https://docs.example.com", "results": [{"url": "https://docs.example.com/a"}]})
        if request.url.host == "api.exa.ai" and request.url.path == "/findSimilar":
            return HttpResponse(200, json={"results": [{"url": "https://arxiv.org/abs/2601.00002", "title": "Related"}]})
        return HttpResponse(404)

    rt = make_runtime(isolated_env, handler, keys={"tavily": "tvly-key", "exa": "exa-key"})
    runner = CliRunner()

    # 1. searchmux guide <= 20 lines
    g_res = runner.invoke(cli, ["guide"], obj=rt)
    assert g_res.exit_code == 0
    assert len(g_res.output.strip().splitlines()) <= 20

    # 2. searchmux providers
    p_res = runner.invoke(cli, ["providers"], obj=rt)
    assert p_res.exit_code == 0
    p_data = json.loads(p_res.output)
    assert p_data["ok"] is True and p_data["count"] == 7

    # 3. searchmux op (no args) lists all 8 vendor ops
    ops_res = runner.invoke(cli, ["op"], obj=rt)
    assert ops_res.exit_code == 0
    ops_data = json.loads(ops_res.output)
    op_names = {item["op"] for item in ops_data["ops"]}
    assert op_names == {
        "anysearch.domains",
        "anysearch.sub-domains",
        "tavily.map",
        "tavily.crawl",
        "tavily.research",
        "tavily.research-status",
        "exa.answer",
        "exa.similar",
    }

    # 4. searchmux search with slim -p (single=pin), -n, --free, -o site=...
    s_res = runner.invoke(cli, ["search", "test query", "-p", "anysearch", "-n", "3", "--free", "-o", "site=python.org"], obj=rt)
    assert s_res.exit_code == int(ExitCode.OK)
    s_data = json.loads(s_res.output)
    assert s_data["ok"] is True
    assert s_data["results"][0]["provider"] == "anysearch"

    # 5. searchmux fetch using same provider via -p anysearch
    f_res = runner.invoke(cli, ["fetch", "https://1.1.1.1/article", "-p", "anysearch", "--free"], obj=rt)
    assert f_res.exit_code == int(ExitCode.OK)
    f_data = json.loads(f_res.output)
    assert f_data["provider"] == "anysearch"
    assert f_data["result"]["content"] == "# Full Article"

    # 6. New ops: tavily.crawl and exa.similar via -o url=... (both within free tiers)
    crawl_res = runner.invoke(cli, ["op", "tavily.crawl", "-o", "url=https://docs.example.com", "-o", "limit=5"], obj=rt)
    assert crawl_res.exit_code == 0
    assert json.loads(crawl_res.output)["data"]["results"][0]["url"] == "https://docs.example.com/a"

    sim_res = runner.invoke(cli, ["op", "exa.similar", "-o", "url=https://arxiv.org/abs/2601.00001", "-o", "numResults=3"], obj=rt)
    assert sim_res.exit_code == 0
    assert json.loads(sim_res.output)["data"]["results"][0]["title"] == "Related"

    # 7. searchmux usage records search and fetch
    u_res = runner.invoke(cli, ["usage", "-p", "anysearch"], obj=rt)
    assert u_res.exit_code == 0
    u_data = json.loads(u_res.output)
    assert {row["op"] for row in u_data["usage"]} == {"search", "fetch"}


def test_cli_allow_paid_false_exits_with_code_5_and_comma_provider_chains(isolated_env: Path) -> None:
    calls: list[str] = []

    def handler(request: HttpRequest) -> HttpResponse:
        calls.append(request.url.host)
        if request.url.host == "api.anysearch.com":
            return HttpResponse(200, json={"code": 0, "data": {"results": [{"title": "OK", "url": "https://x.com", "snippet": "ok"}]}})
        return HttpResponse(200, json={"results": []})

    rt = make_runtime(isolated_env, handler, keys={"deepseek": "sk-real-key"})
    runner = CliRunner()

    # Single -p deepseek with default allow_paid=False -> ExitCode.PAID_DISABLED (5) pre-flight
    res = runner.invoke(cli, ["search", "expensive", "-p", "deepseek"], obj=rt)
    assert res.exit_code == int(ExitCode.PAID_DISABLED)
    assert calls == []

    # Comma -p deepseek,anysearch -> skips paid deepseek and falls back to free anysearch!
    res_chain = runner.invoke(cli, ["search", "fallback", "-p", "deepseek,anysearch"], obj=rt)
    assert res_chain.exit_code == int(ExitCode.OK)
    assert json.loads(res_chain.output)["provider"] == "anysearch"
    assert calls == ["api.anysearch.com"]
