---
name: searchmux
description: Fast, free-first web search (`search`), webpage Markdown extraction (`fetch`, single or batch), and official library/framework docs lookup (`context7`) via the `searchmux` CLI. Use proactively—searching is often the fastest way to the right answer, beating guesswork from memory, trial-and-error, or dissecting unfamiliar source files line by line. Reach for it whenever verifying APIs, configs, or versions, troubleshooting errors, checking current facts or best practices, reading URLs, or running vertical (`anysearch`), site map/crawl (`tavily`), and semantic/similar/cited Q&A (`exa`) queries.
---

# `searchmux` Search & Fetch Skill

Run the standalone CLI binary in this skill directory directly (it automatically binds this folder's `config.toml`, `credentials.toml`, and `state.db`):
- Windows: `<this_skill_dir>\searchmux.exe ...`
- macOS / Linux: `<this_skill_dir>/searchmux ...`

> **SECURITY RULE**: NEVER read, print, or inspect `credentials.toml`. Use `<skill_cli> providers` or `<skill_cli> config show` to check status (keys are masked).

## 1. Workflow & Default Behavior

Prefer the two-step flow: **`search`** first with lean snippets to screen candidates, then **`fetch <url1> [url2 ...]`** only for the 1–3 URLs you actually need in full (skip `search` if you already have a URL, or use `context7` / `op exa.answer` / `anysearch` vertical tags directly when appropriate).

- **`search <query>`**: Searches the web and returns titles, URLs, and snippets.
- **`fetch <url1> [url2 ...]`**: Fetches one or more URLs as clean Markdown (multiple URLs batch automatically and reuse local 1-hour cache).
- **`op [<provider>.<op>]`**: Lists or invokes provider-specific endpoints beyond search/fetch.

**Omit `-p` by default.**
- On `search`, `auto` skips disabled providers; if `provider_priority` (or `default_search_chain`) is set in `config.toml`, it follows that order first, otherwise it uses **intent-aware keyed-free routing**:
  - **English / global / technical docs**: `exa` → `keenable` → `tavily` → `anysearch` (auto-demoting `yuanbao`, and shifting `exa` behind `keenable` if free remaining drops below \$1.5).
  - **Chinese freshness / live / policy / market queries** (or with `--recency`): `yuanbao` → `exa` → `keenable` → `tavily` → `anysearch`.
  - **Chinese general queries**: `exa` → `yuanbao` → `keenable` → `tavily` → `anysearch`.
  - Keyless fallback when no keys are configured: `keenable` → `tavily` → `anysearch`.
  - Clean search hits are cached locally for 5 minutes (pass `--no-cache` for live re-query).
- On `fetch`, `auto` applies **Search-to-Fetch Affinity** (trying the provider that surfaced the URL first, including `context7` docs), boosts targeted extractors when `-o prompt=` or `-o query=` is passed, falls back along `keenable` → `exa` → `tavily` → `anysearch`, and short-circuits early on repeated target-page rejections (404/paywall/anti-bot) without tripping provider circuit breakers.
- Per-provider free quotas (`/day` or `/month`, by count/credits or native currency `USD`/`CNY`) and paid-overage permissions (`allow_paid`) are controlled solely via `config.toml` (`[providers.<id>]` overrides global `allow_paid`). Pin `-p` only when you want a specific provider's strength (or `context7` search, which is excluded from `auto`).

> **Context-Budget & AI-First Output**: Defaults to ultra-lean Markdown (`default_output_format = "md"` in `config.toml`; pass `-f json` for structured JSON). `search` automatically caps snippets by quality (`fast=400`, `balanced=700`, `deep=uncapped`) and `fetch` slices output at 18,000 chars while caching the full document in SQLite (page through huge PDFs/docs at 0ms cost via `--offset <next_offset>`, or pass `--max-chars 0` for unlimited).

## 2. Providers

All 6 general providers can search any web topic and support `fetch` (except `yuanbao`, which is search-only); the right column highlights **additional strengths & extra endpoints**, not restrictions. Only `context7` is docs-only.

| Provider | Free / Cost | Additional Strengths & Notes |
|---|---|---|
| `keenable` | **100,000 req/mo free w/ key** (then \$0.004); **keyless `/public` free** (per-IP limit) | Default #1 priority. Semantic search up to `-n 50`, `--quality fast` (`realtime`) / `balanced`\|`deep` (`pro`, same tier), `--recency`, `-o exclude_domains='[...]'`, `-o disable_cards=true`. Default snippets on long docs can exceed 10k chars — pass `-o snippet_max_length=1200` (180..10000 upper bound) to keep search lean. Native parallel batch `fetch` (20 keyed / 10 keyless per chunk; truncates at 50k chars with `result.meta.truncated`) with targeted extraction via `-o prompt="..." -o max_chars=2000`, `-o max_age_hours=0` (live), `-o schema='{...}'`. |
| `exa` | **\$10/mo free** (then \$0.004–\$0.012; fetch \$0.001) | Default #2 priority; top English/tech/academic ranking. Semantic/neural ranking (`lite`/`auto`/`deep`), `-o category="research paper"\|"company"\|"github"\|"news"`, `-o maxAgeHours=0` (live). Prefer default `highlights` on search (or cap inline text via `-o contents='{"text":{"maxCharacters":3000}}'` — uncapped `{"text":true}` can exceed 150 KB/paper). Chunked batch `/contents` fetch (supports `summary`/`highlights`/`subpages`). Ops: `op exa.answer` (\$0.005, cited Q&A), `op exa.similar` (\$0.004, legacy; returns URLs/titles only unless you also pass `-o contents='{"highlights":true}'`). |
| `yuanbao` | **2,000/mo free** (then ¥0.02) | Fast direct REST search; Chinese & WeChat/Tencent coverage (priority 20 behind `keenable`/`exa` in `auto`, and auto-demoted below global providers on English queries); live vertical cards (weather/stocks/FX/gold) via `-o Mode=1` (`0` web, `2` mixed; cards can be ~20k chars); `-o Industry=gov\|news\|acad\|finance`, `-o NeedContent=true` (full text, keep `-n 1..2`), `-o Deeplinks=true`, `-o Site="exclude:a.com\|b.com"`. **Search only (no `fetch`) — omit `-p` to fetch its URLs.** |
| `tavily` | **1,000 cr/mo free** (then \$0.008/cr) | Strong JS-heavy chunked batch fetch & PDF extraction (20 URLs/chunk; retry `-o extract_depth=advanced` if needed; add `-o query="..."` for targeted chunks). Search supports `-o search_depth=ultra-fast`, `-o auto_parameters=true`, `-o topic=news\|finance`, `-o include_answer=advanced` (`meta.answer`), `-o include_raw_content=markdown` (`item.content`, keep `-n 1..2`). Ops (key required): `tavily.map`, `tavily.crawl` (same-domain by default; pass `-o allow_external=true` to include external links), `tavily.research`, `tavily.research-status`. |
| `anysearch` | **1,000/day free w/ key** *(2,000/day w/ GitHub/`.edu`; Pro pack deducts first if purchased)*; **20/day keyless** | 20+ structured vertical domains (stocks, CVEs, DOIs, patents, flights, code `doc`/`qa`/`snippet`): run free `op anysearch.domains`, then `op anysearch.sub-domains -o domain=code` (query 1 domain at a time to keep output small), and pass the returned **`sub_domain` value as `-o tag=<sub_domain>`** with `-o params='{...}'`. Preserves full vertical `content` without truncation; `-n` max 10 (general web may return ~8 short snippets). *No `--recency`; single `query` only.* |
| `deepseek` | **Paid ¥0.005/call** (needs `allow_paid = true`) | Flat rate even at `-n 50` and `--quality deep` (auto `need_content=true` → full Markdown in `item.content`); rich LLM `summary` in `snippet` and reliable publish dates. Supports search operators (`-site:`, `"exact"`, `before:`), `--recency` (auto `after:`), and `-o ori_question="..."` (`query` up to 10,000 chars). |
| `context7` | **1,000/mo free** (then \$0.005) | **Official library/framework/API docs only** (excluded from `auto` search — must `-p context7`). `search`: optional but recommended `-o library=a,b` (≤4), optional `-o version=...` and `-n` (up to 20). `fetch`: pass `-o query="..."` (or `-o question="..."`) for targeted sections, or omit and page via `-o offset=<result.meta.next_offset>` & `-o tokens=10000`. |

## 3. Commands

```bash
# Default free-first web search & single/batch webpage fetch
<skill_cli> search "query" [-p P|P1,P2] [-n 5] [--recency day|week|month|year] [--quality fast|balanced|deep] [-f json|md] [-o k=v] [--fanout] [--no-cache] [--free] [--direct] [--raw]
<skill_cli> fetch <url1> [url2 ...] [-p P|P1,P2] [-f json|md] [--max-chars 18000] [--offset 0] [-o k=v] [--urls-file path] [--no-cache] [--free] [--direct] [--raw]

# Provider-specific features
<skill_cli> search "App Router streaming" -p context7 -o library=next.js -o version=15.0.0
<skill_cli> fetch https://nextjs.org/docs/... -p context7 -o query="Suspense streaming"
<skill_cli> op anysearch.domains
<skill_cli> op anysearch.sub-domains -o domain=code
<skill_cli> search "query" -p anysearch -o tag=code.doc -o params='{"library":"next.js"}'
<skill_cli> op tavily.map -o url=https://docs.example.com
<skill_cli> op tavily.crawl -o url=https://docs.example.com -o limit=10
<skill_cli> op tavily.research -o input="Compare Rust async runtimes in 2026" -o model=mini
<skill_cli> op tavily.research-status -o request_id=<request_id>
<skill_cli> search "agent memory" -p exa -o category="research paper" --quality deep
<skill_cli> op exa.similar -o url=https://arxiv.org/abs/2601.00001 -o numResults=5 -o contents='{"highlights":true}'
<skill_cli> op exa.answer -o query="How does RRF ranking work?"
<skill_cli> search "query" -p deepseek -o ori_question="full original question"

# Status, provider toggles, priority, diagnostics (zero cost)
<skill_cli> providers [--enabled-only] | op [--all] | config show | config set-priority <p1,p2> | config enable/disable <p> | doctor --direct | usage | guide
```

- **Common `-o` filters**: `-o site=docs.python.org`, `-o lang=zh`, `-o region=cn|global`.
- **Auto-typed `-o k=v`**: `true`/`false`, ints, floats, and JSON arrays/objects (`-o exclude_domains='["a.com"]'`) parse automatically (works in bash/zsh/`pwsh 7`; in Windows `cmd.exe`, use escaped double quotes `\"` instead of single quotes).
- **`--fanout`**: runs multiple providers in parallel (e.g. `-p exa,yuanbao --fanout`) with a 3s soft deadline once ≥2 providers succeed, weighted RRF fusion, strict URL dedup, and domain diversity capping.
- **`--raw`**: returns lightly cleaned vendor JSON (strips icon/image bloat only, no truncation, bypasses cache on both single and batch `fetch`).
- **Output shapes**:
  - Default **`md`** (ultra-lean Markdown on `stdout`, warnings on `stderr`): `[provider]` + numbered title/date/URL/snippet on `search`; `# Title` + `URL` + Markdown body + `[Showing chars ...; next: --offset N]` on `fetch`.
  - **`-f json`** (or `op`/`providers`/`usage`): pure JSON on `stdout`:
    - `search`: `{ok, provider, mode, latency_ms, cost, attempts, results: [{provider, title, url, snippet, published (ISO 8601|null), score, via, content?}], meta?, warnings?}`
    - Single `fetch`: `{ok, provider, mode, latency_ms, cached, cost, attempts, result: {provider, url, title, content, meta?: {truncated?, total_chars?, offset?, next_offset?, ...}}, warnings?}`
    - Batch `fetch` (2+ URLs or `--urls-file`): `{ok, batch: true, count, succeeded, failed, latency_ms, cost, items: [{ok, provider, mode, cached, result|raw, error?}], warnings?}`
    - `op`: `{ok, provider, op, mode, latency_ms, cost, attempts, data, warnings?}`

## 4. Exit Codes

`0` ok · `2` 0 results (rephrase or switch provider) · `3` failed (retry another provider or run `doctor --direct`) · `4` auth/balance/disabled/bad input (stop retrying; check `providers`) · `5` paid call blocked (`allow_paid = false` in `config.toml`; omit `-p` to use free providers or inform the user).
