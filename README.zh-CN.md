<div align="center">

# searchmux

**面向 AI Agent 的独立多源搜索与网页抓取 CLI —— 把 N 个搜索 API 收敛成 2 个干净原语。**

[![零第三方依赖](https://img.shields.io/badge/%E8%BF%90%E8%A1%8C%E4%BE%9D%E8%B5%96-0%20(%E7%BA%AF%E6%A0%87%E5%87%86%E5%BA%93)-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22c55e?style=flat-square)](LICENSE)
[![内置服务商: 7 家](https://img.shields.io/badge/%E5%86%85%E7%BD%AE%E6%9C%8D%E5%8A%A1%E5%95%86-7%20%E5%AE%B6-6366f1?style=flat-square)](#内置服务商)
[![路由策略: 免费优先](https://img.shields.io/badge/%E8%B7%AF%E7%94%B1%E7%AD%96%E7%95%A5-%E5%85%8D%E8%B4%B9%E4%BC%98%E5%85%88-f59e0b?style=flat-square)](#自动路由与付费控制)
[![Agent Skill](https://img.shields.io/badge/Agent%20Skill-%E7%8B%AC%E7%AB%8B%E5%8D%95%E6%96%87%E4%BB%B6%E7%A8%8B%E5%BA%8F-0ea5e9?style=flat-square)](#自包含-skill-目录)

[English](README.md) · **简体中文**

</div>

---

## 为什么做 `searchmux`？

直接给 AI Agent 接入 5–6 家搜索/抓取的 MCP Server 或独立 CLI，会往上下文里塞进大量重复的工具定义，还让模型疲于应付各不相同的参数名、额度规则与错误格式。

`searchmux` 将它们收敛为 **1 个独立单文件 CLI 程序** + **2 个边界清晰的原语**：

- **`search`**：全网检索（或通过 Context7 查官方文档）→ 统一结构化 JSON（`title`、`url`、`snippet`、`published`、`score`）。
- **`fetch`**：单页或批量抓取网页 → 返回服务商原生完整 Markdown（自动合并批量请求 + 本地 SQLite 缓存，不做人为长度截断）。
- **`op`**：按需调用各家超出搜索/抓取的专属端点（`domains`、`sub-domains`、`map`、`crawl`、`answer`、`similar`）。

### 核心特性

- **零安装开箱即用**：直接从 GitHub Releases 下载对应系统的压缩包——**无需装 Python、无需 `uv`/`pip`、无需 `config init`**，解压后填上 Key（甚至不填也能先跑免费档）直接运行。
- **带 Key 免费优先与可配优先级**：默认省略 `-p` 时，若 `config.toml` 配置了 `provider_priority` 则按配置顺序优先尝试；留空则自动优先使用已配置 Key 的免费额度（`keenable` → `exa` → `yuanbao` → `tavily` → `anysearch`，英文/非中文查询自动将国际源排在 `yuanbao` 之前），再回退到无 Key 免费源（`keenable` → `tavily` → `anysearch`），遇限流/超时/异常自动无感切换。
- **人类掌控的额度与付费开关**：可在 `config.toml` 的 `[providers.<id>]` 中按服务商独立配置免费额度（支持按天 `/day` 与按月 `/month`，按次数/积分或按原币种金额如 `10 USD/month`、`50 CNY/month`）及超额后是否继续付费（`allow_paid`，不写则继承全局默认 `false`）；未放行的付费调用在发请求前直接拦截（退出码 `5`），Agent 无法通过命令行绕过。
- **自绑定与安全边界**：可执行程序自动绑定同目录下的 `config.toml`、隔离密钥文件 `credentials.toml`（零环境变量）与 `state.db`，自动对所有输出脱敏，且 `fetch` 默认拦截私网/回环防 SSRF。

---

## 内置服务商

前 6 家均为通用服务商，都能搜索任意全网主题且支持 `fetch`（仅 `yuanbao` 无抓取接口）；仅 `context7` 专注官方代码/框架文档。

| 服务商 | 免费额度 / 价格 | 网页抓取 | 专属能力 (`searchmux op`) | 额外擅长方向 |
|---|---|:---:|---|---|
| **`keenable`** | **带 Key 100,000 次/月免费** *（超出 `$0.004`/次）*；**无 Key `/public` 免费** *（按 IP 限流）* | 支持 *（批量：带 Key 20 / 无 Key 10）* | — | 默认最高优先级；语义搜索最高 `-n 50`、`realtime`/`pro` 模式、日期/站点过滤、支持 `prompt`/`schema` 抓取提炼 |
| **`anysearch`** | **带 Key 1,000 次/天免费** *（GitHub/`.edu` 认证 2,000 次/天；若购有 Pro 包则优先扣 Pro）*；**无 Key 20 次/天** | 支持 | `anysearch.domains`、`anysearch.sub-domains` *（免费）* | 20+ 个结构化垂类数据源（学术、金融、CVE、代码、航班等） |
| **`tavily`** | **1,000 credits/月免费** *（超出 `$0.008`/cr）* | 支持 *（自动分片批量）* | `tavily.map`、`tavily.crawl`、`tavily.research`、`tavily.research-status` | 重 JS 页面提取、整站 Map → Crawl、自主深度调研 Research、`ultra-fast` 极速档、`include_answer`、`include_raw_content` |
| **`exa`** | **`$10`/月免费池** *（超出 `$0.004–$0.012`）* | 支持 *（批量）* | `exa.answer`、`exa.similar` | 语义/神经排序、类别过滤、按 URL 找相似页、带引用问答 |
| **`yuanbao`** | **2,000 次/月免费** *（超出 `¥0.02`）* | — | — | 直连 REST 极速响应（`~350ms`）、中文/微信生态、实时垂直卡片（`Mode=1`）、自动 UTM 去重 |
| **`deepseek`** | **付费 `¥0.005`/次** *（需 `allow_paid = true`）* | 支持 | — | 一口价支持 `-n 50`、高密度长摘要 `summary`、精确发布日期、原生搜索算子 |
| **`context7`** | **1,000 次/月免费** *（超出 `$0.005`）* | 支持 *（定向抽段）* | — *（需 `-p context7`）* | **仅限官方库/框架文档**（`-o library=next.js`，`-n` 最高 20） |

---

## 快速开始

### 方式一：发一句话给 AI Agent 自动安装（推荐）

直接复制下面这段指令发给你的 AI Agent（Claude Code、Cursor、Antigravity、Codex、OpenCode 等）：

```text
帮我安装 searchmux Skill，发布地址：https://github.com/xiaohanyes/searchmux/releases/latest
1. 检测当前操作系统和架构，下载对应的 Release 压缩包（searchmux-windows-x64.zip / searchmux-macos-arm64.tar.gz / searchmux-linux-x64.tar.gz）。
2. 解压并把其中的 `searchmux/` 目录（包含独立可执行程序、SKILL.md、config.toml、credentials.toml.example）安装到你的 skills 目录中；macOS/Linux 请确认程序有可执行权限。
3. 运行 `<skill_dir>/searchmux --version`（Windows 为 `searchmux.exe`）与 `providers` 验证安装成功。
4. 不要让我把 API Key 发在对话里，安装完成后告诉我 `credentials.toml` 的路径（或 `config set-key` 命令），我自己按需填写即可。
```

### 方式二：手动下载预编译 Skill 包（无需安装 Python）

1. 前往 **[GitHub Releases](https://github.com/xiaohanyes/searchmux/releases/latest)** 下载对应系统的压缩包（`searchmux-windows-x64.zip`、`searchmux-macos-arm64.tar.gz` 或 `searchmux-linux-x64.tar.gz`）并解压。
2. **解压即用**（默认自带 `config.toml`，无需 `config init`；不填 Key 也可直接跑免费的 `keenable` / `anysearch`）：
   ```bash
   # Windows（在解压后的 searchmux/ 目录内直接运行）
   .\searchmux.exe search "Python uv workspace lockfile"

   # macOS / Linux
   ./searchmux search "Python uv workspace lockfile"
   ```
3. **填入你的 API Key（可选）**——将 `credentials.toml.example` 复制改名为 `credentials.toml` 填入 Key，或用命令行隐藏输入写入：
   ```bash
   .\searchmux.exe config set-key tavily
   .\searchmux.exe config set-key exa
   .\searchmux.exe config set-key yuanbao
   .\searchmux.exe config show
   ```
4. **接入 AI Agent Skill**：把解压出来的整个 `searchmux/` 文件夹直接拷进 Agent 的 skills 目录（例如 `~/.claude/skills/searchmux/`）即可。程序会自动绑定同目录下的配置文件和密钥，无需传 `-c`。

### 方式三：从源码本地编译单文件程序 / Python 安装（开发者）

需要 Python 3.11+（`searchmux` 本体**零第三方运行时依赖**）：

```bash
# 本地一键编译单文件程序并自动放到 ./skill/ 目录中
uv run --with pyinstaller --with certifi python scripts/build_binary.py

# 或直接作为普通 Python CLI 全局安装（默认配置存放在 ~/.searchmux）
uv tool install .    # 或：pip install .
```

---

## 常用命令

```bash
# 默认免费优先搜索（省略 -p 走自动路由）
.\searchmux.exe search "Python uv workspace lockfile"

# 指定单个服务商（-p P）或回退链（-p P1,P2）
.\searchmux.exe search "AI Agent 最新开源进展" -p tavily,exa -n 5 --recency month --quality fast

# 查官方框架/库文档（Context7）
.\searchmux.exe search "App Router streaming" -p context7 -o library=next.js -o version=15.0.0 -n 10

# 单页或批量抓取网页正文（自动批量合并 + 本地缓存）
.\searchmux.exe fetch https://docs.astral.sh/uv/getting-started/installation/
.\searchmux.exe fetch https://a.com https://b.com

# 超长技术文档按问题定向抽段（Context7 fetch）
.\searchmux.exe fetch https://docs.astral.sh/uv/getting-started/installation/ -p context7 -o query="install on windows"

# 查看或调用厂商专属能力
.\searchmux.exe op
.\searchmux.exe op anysearch.domains
.\searchmux.exe op anysearch.sub-domains -o domain=code,academic
.\searchmux.exe op tavily.map -o url=https://docs.example.com
.\searchmux.exe op tavily.crawl -o url=https://docs.example.com -o limit=10
.\searchmux.exe op exa.answer -o query="How does RRF ranking work?"
.\searchmux.exe op exa.similar -o url=https://arxiv.org/abs/2601.00001 -o numResults=5

# 开关服务商、设置优先级、网络诊断与本地用量账本（零费用）
.\searchmux.exe config set-priority keenable,tavily,exa
.\searchmux.exe config disable exa
.\searchmux.exe config enable exa
.\searchmux.exe providers
.\searchmux.exe doctor --direct
.\searchmux.exe usage
.\searchmux.exe guide
```

> **提示**：`-o k=v` 自动识别布尔值、整数、小数及 JSON 数组/对象（如 `-o exclude_domains='["pinterest.com"]'`）。加 `--raw` 可返回轻清洗后的厂商原始 JSON；搭配 `-p a,b --fanout` 可并发多源查询并用 RRF 融合排序。

---

## 自包含 Skill 目录

每个 Release 压缩包解压后都是一个开箱即用的完整 Skill 文件夹：

```text
searchmux/
├── searchmux.exe（或 searchmux）  # 独立单文件可执行程序（自动绑定本目录，零依赖）
├── SKILL.md                      # 精简 Agent 使用规范 + 严禁读取 credentials.toml 安全规则
├── config.toml                   # 开箱即用非敏感设置（allow_paid、disabled_providers 等）
├── credentials.toml.example      # 复制为 credentials.toml 后填入 Key（已加入 .gitignore）
└── state.db                      # 自动生成的本地用量账本、抓取缓存与探活记录（已加入 .gitignore）
```

---

## 自动路由与付费控制

1. **自定义优先级与带 Key 免费优先**：省略 `-p` 时，自动跳过已禁用服务商与文档专用的 `context7`。若 `config.toml` 配置了 `provider_priority`（或更细粒度的 `default_search_chain` / `default_fetch_chain`），优先按所列顺序尝试；否则优先使用已在 `credentials.toml` 配置 Key 且有免费额度的服务商（`keenable` → `exa` → `yuanbao` → `tavily` → `anysearch`，非中文查询自动将国际源排在 `yuanbao` 之前），其次使用无 Key 免费源（`keenable` → `tavily` → `anysearch`）。
2. **付费开关隔离**：仅当用户在 `config.toml` 手动开启 `allow_paid = true` 时，才允许付费源（如 `deepseek` 或超出免费额度后按低价兜底）；传 `--free` 可在单次调用中强制仅走免费。
3. **容错回退**：遇 429、5xx、超时、网络错误、0 结果或 `auto` 模式下单家 401/402 自动切换下一家；单家硬 pin（`-p X`）绝不静默切换。

---

## 退出码

| 退出码 | 含义 |
|:---:|---|
| `0` | 成功且有结果 |
| `2` | 调用成功，但合法返回 0 条结果 |
| `3` | 全部候选服务商均失败（网络 / 超时 / 429 / 5xx） |
| `4` | 鉴权失败（401）、余额不足（402）、厂商已禁用或参数错误 |
| `5` | 付费调用被拦截（`allow_paid = false` 或传入 `--free`） |

---

## 开发与发布

```bash
uv sync --dev
uv run pytest -v

# 打 v* 标签并推送即可触发 GitHub Actions 自动编译并发布 Win/macOS/Linux 三平台包
git tag v0.1.0 && git push origin v0.1.0
```

## 许可证

MIT
