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
allow_paid = false               # 是否允许使用付费调用（false = 仅走免费/免费额度；设为 true 后可用付费源）
usd_to_cny = 7.2                 # 币种换算汇率（用于多付费源按低价排序）
# state_db = "./state.db"        # 可选：本地账本与缓存库路径（相对路径相对本目录解析）

fetch_cache_ttl_seconds = 3600   # URL 抓取缓存有效期（秒）
doctor_cache_ttl_seconds = 600   # doctor 探活缓存有效期（秒）
circuit_breaker_threshold = 3    # 连续可重试失败次数达到阈值后熔断
circuit_breaker_seconds = 300    # 熔断持续时长（秒）
chain_deadline_seconds = 35.0    # 单次命令总墙钟超时预算（秒）

# 可选：自定义服务商优先级（按从高到低排列，同时作用于 search 与 fetch；留空则按「带 Key 免费优先 → 无 Key 免费 → 付费低价兜底」）
# 也可用 `searchmux config set-priority keenable,exa,yuanbao,tavily,anysearch` 快捷设置
# provider_priority = ["keenable", "exa", "yuanbao", "tavily", "anysearch", "deepseek"]
# 可选：分别覆盖 search / fetch 回退链（优先级高于 provider_priority）
# default_search_chain = ["keenable", "exa", "yuanbao", "tavily", "anysearch", "deepseek"]
# default_fetch_chain = ["keenable", "exa", "tavily", "anysearch", "deepseek"]
# disabled_providers = []          # 也可用 `searchmux config disable/enable <provider>` 快捷开关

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
class AppConfig:
    config_dir: Path = field(default_factory=lambda: Path.cwd().resolve())
    state_db: Path | None = None
    default_region: str = "auto"  # auto | cn | global
    allow_paid: bool = False
    usd_to_cny: float = 7.2
    fetch_cache_ttl_seconds: int = 3600
    doctor_cache_ttl_seconds: int = 600
    circuit_breaker_threshold: int = 3
    circuit_breaker_seconds: int = 300
    chain_deadline_seconds: float = 35.0
    dns_timeout_seconds: float = 2.0
    provider_priority: list[str] = field(default_factory=list)
    default_search_chain: list[str] = field(default_factory=list)
    default_fetch_chain: list[str] = field(default_factory=list)
    disabled_providers: set[str] = field(default_factory=set)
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
    if "doctor_cache_ttl_seconds" in raw:
        cfg.doctor_cache_ttl_seconds = max(0, _parse_int(raw["doctor_cache_ttl_seconds"], 600))
    if "circuit_breaker_threshold" in raw:
        cfg.circuit_breaker_threshold = max(1, _parse_int(raw["circuit_breaker_threshold"], 3))
    if "circuit_breaker_seconds" in raw:
        cfg.circuit_breaker_seconds = max(1, _parse_int(raw["circuit_breaker_seconds"], 300))
    if "chain_deadline_seconds" in raw:
        cfg.chain_deadline_seconds = max(1.0, _parse_float(raw["chain_deadline_seconds"], 35.0))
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

    # Keys are loaded EXCLUSIVELY from credentials.toml (never from config.toml or env vars)
    cred_raw = _load_toml_dict(cfg.credentials_file)
    cfg.keys = _extract_str_table(cred_raw, "keys")
    return cfg
