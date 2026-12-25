"""Skill-directory config loader: config.toml (settings) + credentials.toml (isolated keys).

Zero environment variables, zero multi-location priority chains:
every setting and key is loaded exclusively from the single active config directory.
"""

from __future__ import annotations

import os
import re
import stat
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONFIG_TEMPLATE = """\
# searchmux 非敏感配置文件（Agent 可安全读取；密钥请单独放在同目录 credentials.toml 中）

default_region = "auto"          # "auto" | "cn" | "global"
allow_paid = false               # 全局默认付费开关（false = 免费额度用完即停；可在下方 [providers.<id>] 按服务单独覆盖）
# state_db = "./state.db"        # 可选：本地账本与缓存库路径（相对路径相对本目录解析）

fetch_cache_ttl_seconds = 3600   # URL 抓取缓存有效期（秒）
search_cache_ttl_seconds = 300   # 搜索结果短缓存有效期（秒；0 = 关闭）
doctor_cache_ttl_seconds = 600   # doctor 探活缓存有效期（秒）
circuit_breaker_threshold = 3    # 连续可重试失败次数达到阈值后熔断
circuit_breaker_seconds = 300    # 熔断持续时长（秒）
chain_deadline_seconds = 35.0    # 单次命令总墙钟超时预算（秒）
fanout_soft_deadline_seconds = 3.0  # --fanout 软超时：达到 >=2 家成功返回后不再死等慢引擎
default_snippet_max_chars = 700     # 搜索摘要默认字符上限（balanced=700, fast=400, deep=不限；0 = 不限制）
default_fetch_max_chars = 18000     # 抓取输出默认字符上限（防宿主工具截断；完整正文仍存缓存，可用 --offset 零耗时翻页；0 = 不限制）
default_output_format = "md"        # 默认输出格式："md"（AI 省 token 首选）| "json"（脚本解析可用 -f json）

# 可选：自定义服务商优先级（按从高到低排列，同时作用于 search 与 fetch；留空则按「带 Key 免费优先 → 无 Key 免费 → 付费兜底」）
# 也可用 `searchmux config set-priority keenable,exa,yuanbao,tavily,anysearch` 快捷设置
# provider_priority = ["keenable", "exa", "yuanbao", "tavily", "anysearch", "deepseek"]
# 可选：分别覆盖 search / fetch 回退链（优先级高于 provider_priority）
# default_search_chain = ["keenable", "exa", "yuanbao", "tavily", "anysearch", "deepseek"]
# default_fetch_chain = ["keenable", "exa", "tavily", "anysearch", "deepseek"]
# disabled_providers = []          # 也可用 `searchmux config disable/enable <provider>` 快捷开关

# ---------------------------------------------------------------------------
# 各服务商免费额度与超额付费策略（支持按月 /month 与按天 /day；按金额计费直接标币种 USD / CNY）
# - free_quota: 带 Key 免费额度（次数/积分如 "1000/day"、"2000/month"；金额如 "10 USD/month"、"50 CNY/month"；无免费额度填 ""）
# - anonymous_quota: 可选，无 Key 免费额度（如 "20/day"、"1000/month"）
# - allow_paid: 免费额度用完后是否继续付费（true / false；注释或省略则继承顶层 allow_paid）
# - consume_order: 可选，"free_first"（先扣免费）或 "paid_first"（先扣付费包，如 AnySearch 购有 Pro 包）
# ---------------------------------------------------------------------------

[providers.keenable]
free_quota = "100000/month"      # 官方默认 100,000 次/月（临时/隐私邮箱未绑卡为 1000/month）；超出 $0.004/次或页
# allow_paid = false

[providers.exa]
free_quota = "10 USD/month"      # 官方默认 $10/月（每月 1 日重置，按 USD 扣减）；超出搜索 $0.004-$0.012、抓取 $0.001/页
# allow_paid = false

[providers.yuanbao]
free_quota = "2000/month"        # 官方默认 2,000 次/月（自然月）；超出标准版 ¥0.02/次
# allow_paid = false

[providers.tavily]
free_quota = "1000/month"        # 官方默认 1,000 credits/月（基础搜索 1cr、deep 2cr、抓取 0.2cr/页）；超出 $0.008/cr
# allow_paid = false

[providers.anysearch]
free_quota = "1000/day"          # 官方默认 1,000 次/天（按天算，00:00 UTC 重置；认证账号可改为 "2000/day"）；超出 $0.003/次
anonymous_quota = "20/day"       # 无 Key 默认 20 次/天
# allow_paid = false
# consume_order = "free_first"   # 若账号购有 Pro 预付费包且上游优先扣 Pro，可改为 "paid_first"

[providers.context7]
free_quota = "1000/month"        # 官方默认 1,000 次/月（仅官方文档，需 -p context7）；超出 $0.005/次
# allow_paid = false

[providers.deepseek]
free_quota = ""                  # 官方无免费额度（纯付费：¥0.005/次，即 5 元/千次）
# allow_paid = false             # 如需仅对 DeepSeek 开放付费调用，取消注释并设为 true

[base_urls]
# 可选：覆盖内置厂商的 API 根地址（例如自建中转）
# deepseek = "https://api.deepseek.com"
# yuanbao = "https://api.wsa.cloud.tencent.com"
"""

CREDENTIALS_TEMPLATE = """\
# searchmux 敏感密钥文件（严禁 Agent 读取或提交到 git；建议设权限 600）
# 也可通过 `searchmux config set-key <provider>` 交互写入

[keys]
# keenable = "keen_..."
# deepseek = "sk-..."
# yuanbao = "..."
# anysearch = "..."
# tavily = "tvly-..."
# exa = "..."
# context7 = "ctx7sk-..."
"""


def resolve_config_dir(explicit: Path | None = None) -> Path:
    """Resolve the single Skill/config directory (zero env vars).

    1. Explicit `-c <dir>` always wins.
    2. Frozen standalone binary (`searchmux.exe` / `searchmux`): bind the folder next to the executable.
    3. Running from source repo: bind the repo `skill/` folder.
    4. Globally installed Python CLI without `-c`: use `~/.searchmux` so working dirs stay clean.
    """
    if explicit is not None:
        p = explicit.expanduser().resolve()
        return p.parent if p.suffix.lower() == ".toml" else p
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    repo_skill = Path(__file__).resolve().parents[3] / "skill"
    if (repo_skill / "config.toml").is_file() or (repo_skill / "SKILL.md").is_file():
        return repo_skill
    return (Path.home() / ".searchmux").resolve()


@dataclass(slots=True)
class ProviderPolicyConfig:
    """Per-provider quota & paid-overage policy overrides loaded from [providers.<id>]."""

    free_quota: str | None = None        # None = inherit manifest default; "" = zero free quota
    anonymous_quota: str | None = None   # None = inherit manifest default; "" = clear anonymous cap
    allow_paid: bool | None = None       # None = inherit global allow_paid; True/False = override
    consume_order: str | None = None     # None = inherit manifest default ("free_first" | "paid_first")


@dataclass(slots=True)
class AppConfig:
    config_dir: Path = field(default_factory=lambda: Path.cwd().resolve())
    state_db: Path | None = None
    default_region: str = "auto"  # auto | cn | global
    allow_paid: bool = False
    usd_to_cny: float = 7.2
    fetch_cache_ttl_seconds: int = 3600
    search_cache_ttl_seconds: int = 300
    doctor_cache_ttl_seconds: int = 600
    circuit_breaker_threshold: int = 3
    circuit_breaker_seconds: int = 300
    chain_deadline_seconds: float = 35.0
    fanout_soft_deadline_seconds: float = 3.0
    default_snippet_max_chars: int = 700
    default_fetch_max_chars: int = 18000
    default_output_format: str = "json"
    dns_timeout_seconds: float = 2.0
    provider_priority: list[str] = field(default_factory=list)
    default_search_chain: list[str] = field(default_factory=list)
    default_fetch_chain: list[str] = field(default_factory=list)
    disabled_providers: set[str] = field(default_factory=set)
    providers: dict[str, ProviderPolicyConfig] = field(default_factory=dict)
    keys: dict[str, str] = field(default_factory=dict)
    base_urls: dict[str, str] = field(default_factory=dict)

    @property
    def config_file(self) -> Path:
        return self.config_dir / "config.toml"

    @property
    def credentials_file(self) -> Path:
        return self.config_dir / "credentials.toml"

    @property
    def db_path(self) -> Path:
        if self.state_db is not None:
            return self.state_db
        return self.config_dir / "state.db"

    def is_paid_allowed(self, provider_id: str) -> bool:
        """Return effective allow_paid for `provider_id` (per-provider override wins over global)."""
        policy = self.providers.get(provider_id.strip().lower())
        if policy is not None and policy.allow_paid is not None:
            return policy.allow_paid
        return self.allow_paid

    def all_secret_values(self) -> list[str]:
        vals = {v for v in self.keys.values() if len(v) >= 6}
        return sorted(vals, key=len, reverse=True)


def _parse_float(value: Any, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return fallback


def _parse_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _load_toml_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("rb") as fh:
        loaded = tomllib.load(fh)
    return loaded if isinstance(loaded, dict) else {}


def _extract_str_table(raw: dict[str, Any], table_name: str) -> dict[str, str]:
    tbl = raw.get(table_name)
    if not isinstance(tbl, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in tbl.items():
        key = str(k).strip().lower()
        val = str(v).strip() if v is not None else ""
        if key and val:
            out[key] = val
    return out


def _normalize_quota_override(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "" if float(value) <= 0.0 else str(value)
    text = str(value).strip()
    if text in ("", "0", "0.0", "none", "null"):
        return ""
    return text


def _extract_provider_policies(raw: dict[str, Any]) -> dict[str, ProviderPolicyConfig]:
    tbl = raw.get("providers")
    if not isinstance(tbl, dict):
        return {}
    out: dict[str, ProviderPolicyConfig] = {}
    for k, v in tbl.items():
        pid = str(k).strip().lower()
        if not pid or not isinstance(v, dict):
            continue
        free_quota: str | None = None
        if "free_quota" in v:
            free_quota = _normalize_quota_override(v["free_quota"])
        elif "account_quota" in v:
            free_quota = _normalize_quota_override(v["account_quota"])

        anonymous_quota: str | None = None
        if "anonymous_quota" in v:
            anonymous_quota = _normalize_quota_override(v["anonymous_quota"])

        allow_paid: bool | None = None
        if "allow_paid" in v and isinstance(v["allow_paid"], bool):
            allow_paid = v["allow_paid"]

        consume_order: str | None = None
        if "consume_order" in v and v["consume_order"] is not None:
            co = str(v["consume_order"]).strip().lower()
            if co in ("free_first", "paid_first"):
                consume_order = co

        if any(x is not None for x in (free_quota, anonymous_quota, allow_paid, consume_order)):
            out[pid] = ProviderPolicyConfig(
                free_quota=free_quota,
                anonymous_quota=anonymous_quota,
                allow_paid=allow_paid,
                consume_order=consume_order,
            )
    return out


def _escape_toml_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _restrict_file_permissions(path: Path) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass


def init_skill_config(config_dir: Path, *, force: bool = False) -> dict[str, Any]:
    """Create config.toml (settings) and credentials.toml (isolated keys) inside `config_dir`."""
    config_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = config_dir / "config.toml"
    cred_path = config_dir / "credentials.toml"
    created: list[str] = []
    skipped: list[str] = []

    if force or not cfg_path.exists():
        cfg_path.write_text(CONFIG_TEMPLATE, encoding="utf-8")
        created.append(str(cfg_path))
    else:
        skipped.append(str(cfg_path))

    if force or not cred_path.exists():
        cred_path.write_text(CREDENTIALS_TEMPLATE, encoding="utf-8")
        _restrict_file_permissions(cred_path)
        created.append(str(cred_path))
    else:
        skipped.append(str(cred_path))

    return {
        "config_dir": str(config_dir),
        "config_file": str(cfg_path),
        "credentials_file": str(cred_path),
        "state_db": str(config_dir / "state.db"),
        "created": created,
        "skipped": skipped,
    }


def write_credential_key(credentials_path: Path, provider_id: str, api_key: str | None) -> None:
    """Save or remove a provider key strictly inside credentials.toml."""
    pid = provider_id.strip().lower()
    credentials_path.parent.mkdir(parents=True, exist_ok=True)
    raw = _load_toml_dict(credentials_path)
    keys = _extract_str_table(raw, "keys")

    if api_key is None or not api_key.strip():
        keys.pop(pid, None)
    else:
        keys[pid] = api_key.strip()

    lines = [
        "# searchmux 敏感密钥文件（严禁 Agent 读取或提交到 git）",
        "",
        "[keys]",
    ]
    for k in sorted(keys):
        lines.append(f'{k} = "{_escape_toml_string(keys[k])}"')
    lines.append("")

    credentials_path.write_text("\n".join(lines), encoding="utf-8")
    _restrict_file_permissions(credentials_path)


_DISABLED_LINE_RE = re.compile(r"^\s*#?\s*disabled_providers\s*=.*$")
_PRIORITY_LINE_RE = re.compile(r"^\s*#?\s*provider_priority\s*=.*$")
_TABLE_HEADER_RE = re.compile(r"^\s*\[.+\]\s*$")


def _update_top_level_list_setting(
    config_path: Path,
    key: str,
    line_re: re.Pattern[str],
    values: list[str],
) -> None:
    """Update a top-level string-array key in config.toml while preserving comments and tables."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if not config_path.is_file():
        config_path.write_text(CONFIG_TEMPLATE, encoding="utf-8")

    rendered = f"{key} = [" + ", ".join(f'"{_escape_toml_string(p)}"' for p in values) + "]"
    lines = config_path.read_text(encoding="utf-8").splitlines()
    first_table_idx = next((i for i, ln in enumerate(lines) if _TABLE_HEADER_RE.match(ln)), len(lines))

    # Look only in the top-level section (before the first [table]) so we never mutate inside [base_urls]
    active_idx: int | None = None
    commented_idx: int | None = None
    for i in range(first_table_idx):
        ln = lines[i]
        if line_re.match(ln):
            if ln.lstrip().startswith("#"):
                if commented_idx is None:
                    commented_idx = i
            else:
                active_idx = i
                break

    if active_idx is not None:
        lines[active_idx] = rendered
    elif commented_idx is not None:
        lines[commented_idx] = rendered
    else:
        lines.insert(first_table_idx, rendered)

    new_text = "\n".join(lines) + "\n"
    tomllib.loads(new_text)
    config_path.write_text(new_text, encoding="utf-8")


def set_provider_disabled(config_path: Path, provider_id: str, *, disabled: bool) -> list[str]:
    """Enable or disable a provider in config.toml while preserving comments and other settings."""
    pid = provider_id.strip().lower()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if not config_path.is_file():
        config_path.write_text(CONFIG_TEMPLATE, encoding="utf-8")

    raw = _load_toml_dict(config_path)
    current = {
        str(x).strip().lower()
        for x in (raw.get("disabled_providers") or [])
        if str(x).strip()
    } if isinstance(raw.get("disabled_providers"), list) else set()

    if disabled:
        current.add(pid)
    else:
        current.discard(pid)
    updated = sorted(current)
    _update_top_level_list_setting(config_path, "disabled_providers", _DISABLED_LINE_RE, updated)
    return updated


def set_provider_priority(config_path: Path, providers: list[str]) -> list[str]:
    """Set or clear provider_priority in config.toml while preserving comments and other settings."""
    updated = list(dict.fromkeys(p.strip().lower() for p in providers if p.strip()))
    _update_top_level_list_setting(config_path, "provider_priority", _PRIORITY_LINE_RE, updated)
    return updated


def mask_secret(value: str) -> str:
    """Mask an API key for safe display (never prints full secret)."""
    if not value:
        return ""
    if len(value) <= 8:
        return "***"
    return f"{value[:3]}***{value[-4:]}"


def load_config(config_dir: Path | None = None) -> AppConfig:
    """Load settings from <dir>/config.toml and keys exclusively from <dir>/credentials.toml."""
    base_dir = resolve_config_dir(config_dir)
    cfg = AppConfig(config_dir=base_dir)
    raw = _load_toml_dict(cfg.config_file)

    if "state_db" in raw and str(raw["state_db"]).strip():
        db_raw = Path(str(raw["state_db"]).strip()).expanduser()
        cfg.state_db = db_raw if db_raw.is_absolute() else (base_dir / db_raw).resolve()
    if "default_region" in raw:
        cfg.default_region = str(raw["default_region"]).strip().lower()
    if "allow_paid" in raw:
        cfg.allow_paid = bool(raw["allow_paid"])
    elif "default_budget" in raw:
        # Backward compatibility with older config.toml files using default_budget
        cfg.allow_paid = _parse_float(raw["default_budget"], 0.0) > 0.0
    if "usd_to_cny" in raw:
        cfg.usd_to_cny = max(0.1, _parse_float(raw["usd_to_cny"], 7.2))
    if "fetch_cache_ttl_seconds" in raw:
        cfg.fetch_cache_ttl_seconds = max(0, _parse_int(raw["fetch_cache_ttl_seconds"], 3600))
    if "search_cache_ttl_seconds" in raw:
        cfg.search_cache_ttl_seconds = max(0, _parse_int(raw["search_cache_ttl_seconds"], 300))
    if "doctor_cache_ttl_seconds" in raw:
        cfg.doctor_cache_ttl_seconds = max(0, _parse_int(raw["doctor_cache_ttl_seconds"], 600))
    if "circuit_breaker_threshold" in raw:
        cfg.circuit_breaker_threshold = max(1, _parse_int(raw["circuit_breaker_threshold"], 3))
    if "circuit_breaker_seconds" in raw:
        cfg.circuit_breaker_seconds = max(1, _parse_int(raw["circuit_breaker_seconds"], 300))
    if "chain_deadline_seconds" in raw:
        cfg.chain_deadline_seconds = max(1.0, _parse_float(raw["chain_deadline_seconds"], 35.0))
    if "fanout_soft_deadline_seconds" in raw:
        cfg.fanout_soft_deadline_seconds = max(0.5, _parse_float(raw["fanout_soft_deadline_seconds"], 3.0))
    if "default_snippet_max_chars" in raw:
        cfg.default_snippet_max_chars = max(0, _parse_int(raw["default_snippet_max_chars"], 700))
    if "default_fetch_max_chars" in raw:
        cfg.default_fetch_max_chars = max(0, _parse_int(raw["default_fetch_max_chars"], 18000))
    if "default_output_format" in raw:
        fmt = str(raw["default_output_format"]).strip().lower()
        if fmt in ("json", "md"):
            cfg.default_output_format = fmt
    if isinstance(raw.get("provider_priority"), list):
        cfg.provider_priority = list(
            dict.fromkeys(str(x).strip().lower() for x in raw["provider_priority"] if str(x).strip())
        )
    if isinstance(raw.get("default_search_chain"), list):
        cfg.default_search_chain = list(
            dict.fromkeys(str(x).strip().lower() for x in raw["default_search_chain"] if str(x).strip())
        )
    if isinstance(raw.get("default_fetch_chain"), list):
        cfg.default_fetch_chain = list(
            dict.fromkeys(str(x).strip().lower() for x in raw["default_fetch_chain"] if str(x).strip())
        )
    if isinstance(raw.get("disabled_providers"), list):
        cfg.disabled_providers = {str(x).strip().lower() for x in raw["disabled_providers"] if str(x).strip()}

    cfg.base_urls = {k: v.rstrip("/") for k, v in _extract_str_table(raw, "base_urls").items()}
    cfg.providers = _extract_provider_policies(raw)

    # Keys are loaded EXCLUSIVELY from credentials.toml (never from config.toml or env vars)
    cred_raw = _load_toml_dict(cfg.credentials_file)
    cfg.keys = _extract_str_table(cred_raw, "keys")
    return cfg
