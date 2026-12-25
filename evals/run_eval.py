"""Repeatable 40-query evaluation runner for `searchmux`.

Measures all 6 metrics from the design spec across providers & categories:
  1. hit@5 (heuristic domain/keyword match + 20% stratified sample exported for human/LLM review)
  2. citation_ok_rate (non-empty snippet/content & keyword overlap sanity check)
  3. date_present_rate (published field presence on freshness-required queries)
  4. P50 / P95 latency (wall-clock CLI ms, tagged by direct/proxy network label)
  5. cost_per_success (total estimated spend / succeeded queries, per currency)
  6. failure_breakdown (exit codes & error kinds: 429, timeout, 5xx, auth, empty, paid_disabled)

Usage:
  uv run python evals/run_eval.py --dry-run
  uv run python evals/run_eval.py --config ./skill --providers anysearch,tavily --free --limit-cases 4
  uv run python evals/run_eval.py --config ./skill --providers anysearch,tavily,exa,yuanbao,deepseek,context7
"""

from __future__ import annotations

import argparse
import json
import math
import random
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_QUERIES = ROOT_DIR / "evals" / "queries.jsonl"
RESULTS_DIR = ROOT_DIR / "evals" / "results"

SEARCH_ONLY_PROVIDERS = frozenset({"yuanbao"})


def load_cases(path: Path, *, categories: set[str] | None = None, limit_cases: int | None = None) -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        item = json.loads(line)
        if categories and item.get("category") not in categories:
            continue
        cases.append(item)
        if limit_cases and len(cases) >= limit_cases:
            break
    return cases


def percentile(values: list[int], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(len(ordered) * pct / 100.0) - 1))
    return float(ordered[idx])


def _domain_matches(url: str, expected_domains: list[str]) -> bool:
    if not expected_domains:
        return False
    host = (urlsplit(url).hostname or "").lower()
    return any(host == d.lower() or host.endswith("." + d.lower()) for d in expected_domains)


def _evaluate_search_payload(case: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    results = data.get("results") or []
    top5 = results[:5]
    top3 = results[:3]
    expected_domains = case.get("expected_domains") or []
    expected_keywords = [k.lower() for k in (case.get("expected_keywords") or [])]

    domain_hit = any(_domain_matches(str(r.get("url") or ""), expected_domains) for r in top5)
    official_domain_hit_at_3 = any(_domain_matches(str(r.get("url") or ""), expected_domains) for r in top3)
    hosts = {
        (urlsplit(str(r.get("url") or "")).hostname or "").lower().removeprefix("www.")
        for r in top5
        if str(r.get("url") or "").strip()
    }
    snippet_lens = [len(str(r.get("snippet") or "")) for r in top5]
    keyword_hit = False
    citation_ok = False
    date_present = False

    for r in top5:
        text = " ".join(
            str(r.get(f) or "") for f in ("title", "snippet", "content", "url")
        ).lower()
        if expected_keywords and sum(1 for kw in expected_keywords if kw in text) >= max(1, min(2, len(expected_keywords))):
            keyword_hit = True
        if str(r.get("snippet") or r.get("content") or "").strip() and str(r.get("url") or "").startswith("http"):
            citation_ok = True
        if str(r.get("published") or "").strip():
            date_present = True

    return {
        "hit_at_5": bool(domain_hit or keyword_hit),
        "domain_hit": domain_hit,
        "official_domain_hit_at_3": official_domain_hit_at_3,
        "unique_domains_at_5": len(hosts),
        "avg_snippet_chars": round(sum(snippet_lens) / len(snippet_lens), 1) if snippet_lens else 0.0,
        "keyword_hit": keyword_hit,
        "citation_ok": citation_ok,
        "date_present": date_present,
        "result_count": len(results),
    }


def _evaluate_fetch_payload(case: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    result = data.get("result") or {}
    content = str(result.get("content") or "")
    low = (str(result.get("title") or "") + " " + content).lower()
    expected_keywords = [k.lower() for k in (case.get("expected_keywords") or [])]
    matched = sum(1 for kw in expected_keywords if kw in low)
    hit = bool(content.strip()) and (not expected_keywords or matched >= max(1, math.ceil(len(expected_keywords) / 2)))
    return {
        "hit_at_5": hit,
        "domain_hit": bool(result.get("url")),
        "keyword_hit": hit,
        "citation_ok": len(content.strip()) >= 80,
        "date_present": False,
        "result_count": 1 if content.strip() else 0,
    }


def build_cli_command(
    case: dict[str, Any],
    *,
    provider: str,
    cli_cmd: list[str],
    direct: bool,
    free: bool,
    no_cache: bool,
) -> list[str]:
    action = case["action"]
    cmd = list(cli_cmd)
    if action == "search":
        cmd.extend(["search", case["query"], "-n", "5", "-f", "json"])
        if provider != "auto":
            cmd.extend(["-p", provider])
        if no_cache:
            cmd.append("--no-cache")
        if provider == "context7" and case.get("library"):
            cmd.extend(["-o", f"library={case['library']}"])
    else:
        cmd.extend(["fetch", case["url"], "-f", "json"])
        if provider != "auto":
            cmd.extend(["-p", provider])
        if no_cache:
            cmd.append("--no-cache")
        if provider == "context7" and case.get("expected_keywords"):
            cmd.extend(["-o", f"query={' '.join(case['expected_keywords'])}"])

    if free:
        cmd.append("--free")
    if direct:
        cmd.append("--direct")
    return cmd


def classify_failure(exit_code: int, data: dict[str, Any]) -> str:
    if exit_code == 2:
        return "empty"
    if exit_code == 4:
        return "auth_or_balance"
    if exit_code == 5:
        return "paid_disabled"
    attempts = data.get("attempts") or []
    for att in reversed(attempts):
        outcome = str(att.get("outcome") or "")
        status = att.get("status_code")
        if status == 429 or "rate_limit" in outcome:
            return "429"
        if "timeout" in outcome:
            return "timeout"
        if (isinstance(status, int) and 500 <= status < 600) or "server_error" in outcome:
            return "5xx"
        if "malformed" in outcome:
            return "malformed"
    return f"exit_{exit_code}"


def summarize_provider(provider: str, records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    succeeded = [r for r in records if r["ok"] and r["exit_code"] == 0]
    latencies = [r["wall_ms"] for r in records if r["wall_ms"] is not None]
    hits = [r for r in records if r.get("eval", {}).get("hit_at_5")]
    citations = [r for r in succeeded if r.get("eval", {}).get("citation_ok")]
    date_cases = [r for r in succeeded if r["require_date"]]
    date_ok = [r for r in date_cases if r.get("eval", {}).get("date_present")]

    cost_by_currency: dict[str, float] = defaultdict(float)
    for r in records:
        c = r.get("cost") or {}
        amt = float(c.get("amount") or 0.0)
        cur = str(c.get("currency") or "USD")
        if amt > 0:
            cost_by_currency[cur] += amt

    cost_per_success = {
        cur: round(amt / max(1, len(succeeded)), 6)
        for cur, amt in cost_by_currency.items()
    }
    failures = Counter(r["failure_kind"] for r in records if r.get("failure_kind"))

    search_recs = [r for r in succeeded if r["action"] == "search"]
    official_hits = [r for r in search_recs if r.get("eval", {}).get("official_domain_hit_at_3")]
    uniq_domains = [r.get("eval", {}).get("unique_domains_at_5", 0) for r in search_recs]
    avg_snips = [r.get("eval", {}).get("avg_snippet_chars", 0.0) for r in search_recs]
    payload_sizes = [r["stdout_bytes"] for r in succeeded if isinstance(r.get("stdout_bytes"), int)]

    return {
        "provider": provider,
        "total": total,
        "succeeded": len(succeeded),
        "success_rate": round(len(succeeded) / max(1, total), 4),
        "hit_at_5_rate": round(len(hits) / max(1, total), 4),
        "official_domain_hit_at_3": round(len(official_hits) / max(1, len(search_recs)), 4) if search_recs else None,
        "avg_unique_domains_at_5": round(sum(uniq_domains) / len(uniq_domains), 2) if uniq_domains else None,
        "avg_snippet_chars": round(sum(avg_snips) / len(avg_snips), 1) if avg_snips else None,
        "median_payload_bytes": round(percentile(payload_sizes, 50), 0) if payload_sizes else 0,
        "citation_ok_rate": round(len(citations) / max(1, len(succeeded)), 4) if succeeded else 0.0,
        "date_present_rate": round(len(date_ok) / max(1, len(date_cases)), 4) if date_cases else None,
        "p50_ms": round(percentile(latencies, 50), 1),
        "p95_ms": round(percentile(latencies, 95), 1),
        "total_cost": {k: round(v, 6) for k, v in cost_by_currency.items()},
        "cost_per_success": cost_per_success,
        "failure_breakdown": dict(failures),
    }


def render_markdown(meta: dict[str, Any], summaries: list[dict[str, Any]]) -> str:
    lines = [
        f"# searchmux 评测报告 ({meta['run_id']})",
        "",
        f"- **网络标签**：`{meta['network_label']}` (`direct={meta['direct']}`)",
        f"- **样本数**：{meta['case_count']} 条 · **仅免费模式**：`{meta['free']}`",
        "",
        "| Provider | 成功/总数 | hit@5 | 官域@3 | 均域数@5 | 均摘要字 | 中位体积(B) | 日期率 | P50 (ms) | P95 (ms) | 失败分布 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for s in summaries:
        date_str = f"{s['date_present_rate']*100:.1f}%" if s["date_present_rate"] is not None else "N/A"
        off_str = f"{s['official_domain_hit_at_3']*100:.1f}%" if s.get("official_domain_hit_at_3") is not None else "N/A"
        dom_str = f"{s['avg_unique_domains_at_5']:.1f}" if s.get("avg_unique_domains_at_5") is not None else "N/A"
        snip_str = f"{s['avg_snippet_chars']:.0f}" if s.get("avg_snippet_chars") is not None else "N/A"
        fail_str = ", ".join(f"{k}:{v}" for k, v in s["failure_breakdown"].items()) or "-"
        lines.append(
            f"| `{s['provider']}` | {s['succeeded']}/{s['total']} | {s['hit_at_5_rate']*100:.1f}% | "
            f"{off_str} | {dom_str} | {snip_str} | {s.get('median_payload_bytes', 0):.0f} | "
            f"{date_str} | {s['p50_ms']:.0f} | {s['p95_ms']:.0f} | {fail_str} |"
        )
    lines.append("")
    lines.append("> 注：`hit@5` 与引用可用率为启发式初判，已自动抽样 20% 写入 `*_review_20pct.jsonl` 供人工或 LLM 复核。")
    return "\n".join(lines) + "\n"


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = argparse.ArgumentParser(description="Run 40-query evaluation benchmark against `searchmux`.")
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES, help="Path to queries.jsonl.")
    parser.add_argument("--providers", default="auto", help="Comma-separated providers (e.g. deepseek,yuanbao,anysearch,tavily) or 'auto'.")
    parser.add_argument("--categories", default="", help="Filter categories (cn_freshness,en_docs,long_tail,url_fetch).")
    parser.add_argument("--limit-cases", type=int, default=None, help="Run only first N matching cases.")
    parser.add_argument("--direct", action="store_true", help="Pass --direct to searchmux.")
    parser.add_argument("--free", action="store_true", help="Pass --free to searchmux (free-only mode).")
    parser.add_argument("--no-cache", action="store_true", default=True, help="Pass --no-cache to searchmux fetch during benchmark.")
    parser.add_argument("--network-label", default="auto", help="Label for report (e.g. direct, proxy, cn-office).")
    parser.add_argument("--bin", default="", help="Override searchmux binary (default: current Python `-m searchmux`).")
    parser.add_argument("--config", dest="config_file", default="", help="Path to config.toml passed to `searchmux -c`.")
    parser.add_argument("--review-sample", type=float, default=0.2, help="Fraction sampled for double-check review (default 0.2).")
    parser.add_argument("--dry-run", action="store_true", help="Print planned commands without calling APIs.")
    args = parser.parse_args()

    cat_filter = {c.strip() for c in args.categories.split(",") if c.strip()} or None
    cases = load_cases(args.queries, categories=cat_filter, limit_cases=args.limit_cases)
    providers = [p.strip().lower() for p in args.providers.split(",") if p.strip()]
    cli_cmd = [args.bin] if args.bin else [sys.executable, "-m", "searchmux"]
    if args.config_file:
        cli_cmd.extend(["-c", args.config_file])

    plan: list[tuple[str, dict[str, Any], list[str]]] = []
    for prov in providers:
        for case in cases:
            if case["action"] == "fetch" and prov in SEARCH_ONLY_PROVIDERS:
                continue
            if prov == "context7" and case["category"] in ("cn_freshness", "long_tail"):
                # Context7 is corpus='docs'; evaluate it on en_docs and url_fetch
                continue
            cmd = build_cli_command(
                case,
                provider=prov,
                cli_cmd=cli_cmd,
                direct=args.direct,
                free=args.free,
                no_cache=args.no_cache,
            )
            plan.append((prov, case, cmd))

    if args.dry_run:
        print(json.dumps({
            "ok": True,
            "dry_run": True,
            "providers": providers,
            "case_count": len(cases),
            "planned_runs": len(plan),
            "sample_commands": [" ".join(c) for _, _, c in plan[:5]],
        }, ensure_ascii=False, indent=2))
        return 0

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    records_by_provider: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for idx, (prov, case, cmd) in enumerate(plan, start=1):
        started = time.monotonic()
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
        wall_ms = int((time.monotonic() - started) * 1000)
        try:
            data = json.loads(proc.stdout) if proc.stdout.strip() else {}
        except ValueError:
            data = {"ok": False, "error": f"non-JSON stdout: {proc.stdout[:200]}"}

        ok = bool(data.get("ok")) and proc.returncode == 0
        eval_scores = (
            _evaluate_search_payload(case, data)
            if case["action"] == "search"
            else _evaluate_fetch_payload(case, data)
        ) if ok else {"hit_at_5": False, "citation_ok": False, "date_present": False, "result_count": 0}
        failure_kind = None if ok else classify_failure(proc.returncode, data)

        rec = {
            "provider": prov,
            "case_id": case["id"],
            "category": case["category"],
            "action": case["action"],
            "require_date": bool(case.get("require_date", False)),
            "exit_code": proc.returncode,
            "ok": ok,
            "failure_kind": failure_kind,
            "wall_ms": wall_ms,
            "stdout_bytes": len(proc.stdout.encode("utf-8")),
            "provider_latency_ms": data.get("latency_ms"),
            "cost": data.get("cost"),
            "eval": eval_scores,
            "error": data.get("error"),
            "top_results": (data.get("results") or [])[:3] if case["action"] == "search" else None,
        }
        records_by_provider[prov].append(rec)
        print(f"[{idx}/{len(plan)}] {prov:10s} {case['id']:8s} rc={proc.returncode} {wall_ms:5d}ms hit={eval_scores['hit_at_5']}", file=sys.stderr)

    summaries = [summarize_provider(p, records_by_provider[p]) for p in providers if records_by_provider[p]]
    meta = {
        "run_id": run_id,
        "network_label": args.network_label,
        "direct": args.direct,
        "free": args.free,
        "case_count": len(cases),
        "providers": providers,
    }

    json_out = RESULTS_DIR / f"{run_id}.json"
    md_out = RESULTS_DIR / f"{run_id}.md"
    review_out = RESULTS_DIR / f"{run_id}_review_20pct.jsonl"

    json_out.write_text(
        json.dumps({"meta": meta, "summaries": summaries, "records": dict(records_by_provider)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    md_text = render_markdown(meta, summaries)
    md_out.write_text(md_text, encoding="utf-8")

    # Export stratified 20% sample for human / LLM double-check
    rng = random.Random(42)
    sample_rows: list[dict[str, Any]] = []
    for prov, recs in records_by_provider.items():
        k = max(1, math.ceil(len(recs) * args.review_sample)) if recs else 0
        sample_rows.extend(rng.sample(recs, min(k, len(recs))))
    review_out.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in sample_rows) + ("\n" if sample_rows else ""),
        encoding="utf-8",
    )

    print(md_text)
    print(f"Saved JSON:   {json_out}", file=sys.stderr)
    print(f"Saved MD:     {md_out}", file=sys.stderr)
    print(f"Saved Review: {review_out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
