<div align="center">

# searchmux

**A standalone search & fetch multiplexer CLI for AI agents — collapse N search APIs into 2 clean primitives.**

[![Zero Runtime Deps](https://img.shields.io/badge/Runtime%20Deps-0%20(Stdlib%20Only)-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22c55e?style=flat-square)](LICENSE)
[![Providers: 7 Built-in](https://img.shields.io/badge/Providers-7%20Built--in-6366f1?style=flat-square)](#built-in-providers)
[![Routing: Free-First](https://img.shields.io/badge/Routing-Free--First-f59e0b?style=flat-square)](#auto-routing--paid-gate)
[![Agent Skill](https://img.shields.io/badge/Agent%20Skill-Standalone%20Binary-0ea5e9?style=flat-square)](#self-contained-skill-folder)

**English** · [简体中文](README.zh-CN.md)

</div>

---

## Why `searchmux`?

Connecting an AI agent to 5–6 web search and extraction APIs via separate MCP servers or CLIs bloats the prompt with redundant tool schemas and forces the model to juggle incompatible flags, quotas, and error formats.

`searchmux` collapses them into **1 standalone CLI binary** + **2 orthogonal primitives**:

- **`search`**: Query the web (or official docs via Context7) → structured JSON (`title`, `url`, `snippet`, `published`, `score`).
- **`fetch`**: Extract one or more URLs → provider-native full Markdown (automatic batching + local SQLite cache, zero artificial truncation).
- **`op`**: Opt-in access to vendor-specific capabilities beyond search/fetch (`domains`, `sub-domains`, `map`, `crawl`, `answer`, `similar`).

### Highlights

- **Zero-install standalone Skill bundle**: Download a single release archive for Windows, macOS, or Linux — no Python, no `uv`, no `pip`, no `config init`. Unzip, optionally paste your API keys, and run.
- **Keyed-first, free-first automatic routing**: Omit `-p` and `searchmux` honors custom `provider_priority` if configured, otherwise prioritizes configured keyed free quotas first (`keenable` → `exa` → `yuanbao` → `tavily` → `anysearch`, with non-Chinese queries automatically preferring global providers before `yuanbao`), then keyless free quotas (`keenable` → `tavily` → `anysearch`), with automatic failover on rate limits, timeouts, or upstream errors.
- **Human-controlled quotas & paid gate**: Configure each provider's free quota (`/day` or `/month`, by count/credits or native currency such as `10 USD/month` / `50 CNY/month`) and post-quota `allow_paid` toggle under `[providers.<id>]` in `config.toml` (falling back to global `allow_paid = false`). Blocked paid calls are stopped pre-flight (exit code `5`); agents cannot override billing via CLI flags.
- **Self-bound & secure**: The executable automatically binds `config.toml`, isolated `credentials.toml` (zero env vars), and `state.db` in its own folder, scrubs secrets from all output, and blocks private/loopback SSRF on `fetch`.

---

## Built-in Providers

All 6 general providers can search any web topic and support `fetch` (except `yuanbao`, which is search-only). Only `context7` is scoped to official code/framework documentation.

| Provider | Quota / Pricing | Fetch | Extra Ops (`searchmux op`) | Additional Strengths |
|---|---|:---:|---|---|
| **`keenable`** | **100,000 req/mo free w/ key** *(then `$0.004`/req)*; **keyless `/public` free** *(per-IP pool)* | Yes *(batch: 20 keyed / 10 keyless)* | — | Default top priority; semantic search up to `-n 50`, `realtime`/`pro` modes, date/site filters, LLM prompt/schema fetch extraction |
| **`anysearch`** | **1,000/day free w/ key** *(2,000/day w/ GitHub/`.edu`; Pro pack deducts first if purchased)*; **20/day keyless** | Yes | `anysearch.domains`, `anysearch.sub-domains` *(free)* | 20+ structured vertical domains (academic, finance, CVEs, code, flights) |
| **`tavily`** | **1,000 credits/mo free** *(then `$0.008`/cr)* | Yes *(chunked batch)* | `tavily.map`, `tavily.crawl`, `tavily.research`, `tavily.research-status` | JS-heavy extraction, site Map → Crawl, autonomous Research Agent, `ultra-fast` depth, `include_answer`, `include_raw_content` |
| **`exa`** | **`$10`/mo free** *(then `$0.004–$0.012`)* | Yes *(batch)* | `exa.answer`, `exa.similar` | Semantic/neural ranking, category filters, similar pages, cited Q&A |
| **`yuanbao`** | **2,000/mo free** *(then `¥0.02`)* | — | — | Fast direct REST (`~350ms`), CN/WeChat coverage, live vertical cards (`Mode=1`), automatic UTM dedup |
| **`deepseek`** | **Paid `¥0.005`/call** *(`allow_paid = true`)* | Yes | — | Flat rate up to `-n 50`, rich LLM `summary`, reliable dates, search operators |
| **`context7`** | **1,000/mo free** *(then `$0.005`)* | Yes *(targeted)* | — *(must pin `-p context7`)* | **Official library/framework docs only** (`-o library=next.js`, up to `-n 20`) |

---

## Quick Start

### Option 1: Ask Your AI Agent to Install It (One Prompt — Recommended)

Copy and send this prompt to your AI coding agent (Claude Code, Cursor, Antigravity, Codex, OpenCode, etc.):

```text
Install the searchmux skill from https://github.com/xiaohanyes/searchmux/releases/latest:
1. Detect my OS/architecture and download the matching release archive (searchmux-windows-x64.zip, searchmux-macos-arm64.tar.gz, or searchmux-linux-x64.tar.gz).
2. Extract the archive so the `searchmux/` folder (containing the standalone binary, SKILL.md, config.toml, and credentials.toml.example) is placed inside your skills directory, and ensure the binary is executable on macOS/Linux.
3. Verify the installation by running `<skill_dir>/searchmux --version` (or `searchmux.exe --version` on Windows) and `<skill_dir>/searchmux providers`.
4. Do NOT ask me to paste API keys in chat — just show me the exact path to `credentials.toml` (or the `config set-key` command) so I can add optional keys myself.
```

### Option 2: Manual Download (Standalone Release Bundle — No Python Needed)

1. Download the archive for your OS from **[GitHub Releases](https://github.com/xiaohanyes/searchmux/releases/latest)** (`searchmux-windows-x64.zip`, `searchmux-macos-arm64.tar.gz`, or `searchmux-linux-x64.tar.gz`) and extract it.
2. **Ready out of the box** (works immediately with zero API keys via free `keenable` / `anysearch`, no `config init` required):
   ```bash
   # Windows (inside the extracted searchmux/ folder)
   .\searchmux.exe search "Python uv workspace lockfile"

   # macOS / Linux
   ./searchmux search "Python uv workspace lockfile"
   ```
3. **Add API keys (optional)** — copy `credentials.toml.example` to `credentials.toml` and fill in your keys, or save them interactively:
   ```bash
   .\searchmux.exe config set-key tavily
   .\searchmux.exe config set-key exa
   .\searchmux.exe config set-key yuanbao
   .\searchmux.exe config show
   ```
4. **Use as an AI Agent Skill**: Copy the extracted `searchmux/` folder directly into your agent's skills directory (e.g. `~/.claude/skills/searchmux/`). The binary automatically reads `config.toml` and `credentials.toml` next to itself.

### Option 3: Build Standalone Binary Locally / Install from Source

Requires Python 3.11+ (`searchmux` itself has **0 third-party runtime dependencies**):

```bash
# Build a standalone single-file binary straight into ./skill/
uv run --with pyinstaller --with certifi python scripts/build_binary.py

# Or install as a normal Python CLI (stores default config in ~/.searchmux)
uv tool install .    # or: pip install .
```

---

## CLI Usage

```bash
# Default free-first web search (omit -p for auto routing)
.\searchmux.exe search "Python uv workspace lockfile"

# Pin a provider (-p P) or fallback chain (-p P1,P2)
.\searchmux.exe search "AI agent frameworks" -p tavily,exa -n 5 --recency month --quality fast

# Official library/framework docs via Context7
.\searchmux.exe search "App Router streaming" -p context7 -o library=next.js -o version=15.0.0 -n 10

# Fetch single or multiple URLs as clean Markdown (batches & caches automatically)
.\searchmux.exe fetch https://docs.astral.sh/uv/getting-started/installation/
.\searchmux.exe fetch https://a.com https://b.com

# Targeted section fetch on long docs pages via Context7
.\searchmux.exe fetch https://docs.astral.sh/uv/getting-started/installation/ -p context7 -o query="install on windows"

# List or run provider-specific ops
.\searchmux.exe op
.\searchmux.exe op anysearch.domains
.\searchmux.exe op anysearch.sub-domains -o domain=code,academic
.\searchmux.exe op tavily.map -o url=https://docs.example.com
.\searchmux.exe op tavily.crawl -o url=https://docs.example.com -o limit=10
.\searchmux.exe op exa.answer -o query="How does RRF ranking work?"
.\searchmux.exe op exa.similar -o url=https://arxiv.org/abs/2601.00001 -o numResults=5

# Manage providers, priority, diagnostics & usage ledger (zero cost)
.\searchmux.exe config set-priority keenable,tavily,exa
.\searchmux.exe config disable exa
.\searchmux.exe config enable exa
.\searchmux.exe providers
.\searchmux.exe doctor --direct
.\searchmux.exe usage
.\searchmux.exe guide
```

> **Tip**: `-o k=v` automatically parses `true`/`false`, integers, floats, and JSON arrays/objects (e.g. `-o exclude_domains='["pinterest.com"]'`). Add `--raw` for lightly cleaned vendor JSON, or `--fanout` with `-p a,b` for parallel RRF-merged results.

---

## Self-Contained Skill Folder

Each release archive extracts to a ready-to-use Skill folder:

```text
searchmux/
├── searchmux.exe (or searchmux)  # Standalone binary (auto-binds this folder, zero runtime deps)
├── SKILL.md                      # Concise agent prompt + strict no-read rule for credentials.toml
├── config.toml                   # Ready-to-use non-sensitive settings (`allow_paid`, `disabled_providers`)
├── credentials.toml.example      # Copy to credentials.toml and add API keys (gitignored)
└── state.db                      # Auto-created SQLite usage ledger, fetch cache & health state (gitignored)
```

---

## Auto Routing & Paid Gate

1. **Custom priority or keyed-first free tier**: When `-p` is omitted, `auto` filters out disabled providers and `context7` (`corpus="docs"`). If `provider_priority` (or capability-specific `default_search_chain` / `default_fetch_chain`) is set in `config.toml`, listed providers run first in that exact order. Otherwise, providers with a configured API key in `credentials.toml` and remaining free quota run first (`keenable` → `exa` → `yuanbao` → `tavily` → `anysearch`; non-Chinese queries automatically prefer global providers before `yuanbao`), followed by keyless free providers (`keenable` → `tavily` → `anysearch`).
2. **Paid fallback (opt-in only)**: Paid providers (e.g. `deepseek`, or overage beyond free quotas) are only considered when `allow_paid = true` is set by the human in `config.toml` (ordered cheapest first). Passing `--free` forces free-only even when `allow_paid = true`.
3. **Failover**: Retryable failures (429, 5xx, timeout, network error, 0 results) — and single-provider 401/402 in `auto` mode — transparently fall back to the next provider. Pinning a single provider (`-p X`) never falls back.

---

## Exit Codes

| Code | Meaning |
|:---:|---|
| `0` | Success with results |
| `2` | Request succeeded, 0 results returned |
| `3` | All candidate providers failed (network / timeout / 429 / 5xx) |
| `4` | Auth error (401), balance error (402), disabled provider, or invalid input |
| `5` | Paid call blocked (`allow_paid = false` or `--free`) |

---

## Development & Release

```bash
uv sync --dev
uv run pytest -v

# Tagging v* triggers GitHub Actions to build & publish Windows/macOS/Linux release bundles
git tag v0.1.0 && git push origin v0.1.0
```

## License

MIT
