"""Built-in provider registry (loads packaged builtin providers and binds config.toml keys)."""

from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path
from typing import Any

from searchmux.providers.base import BaseAdapter
from searchmux.providers.manifest import ProviderManifest, load_manifest_file


def _resolve_builtin_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidate = Path(meipass) / "searchmux" / "providers" / "builtin"
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parent / "builtin"


BUILTIN_DIR = _resolve_builtin_dir()


def _load_adapter(adapter_file: Path, manifest: ProviderManifest) -> BaseAdapter:
    module_name = f"searchmux_builtin_provider_{manifest.id}_{abs(hash(str(adapter_file)))}"
    spec = importlib.util.spec_from_file_location(module_name, adapter_file)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load adapter module from {adapter_file}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    factory = getattr(module, "create_adapter", None)
    if callable(factory):
        return factory(manifest)

    for _name, obj in inspect.getmembers(module, inspect.isclass):
        if issubclass(obj, BaseAdapter) and obj is not BaseAdapter:
            return obj(manifest)

    raise RuntimeError(f"{adapter_file} must define a BaseAdapter subclass or create_adapter(manifest)")


class ProviderRegistry:
    """Discovers packaged built-in providers and binds keys, base_urls, and quota policies from config.toml."""

    def __init__(
        self,
        *,
        builtin_dir: Path | None = None,
        config_keys: dict[str, str] | None = None,
        base_urls: dict[str, str] | None = None,
        provider_policies: dict[str, Any] | None = None,
    ) -> None:
        self._adapters: dict[str, BaseAdapter] = {}
        self._builtin_dir = builtin_dir or BUILTIN_DIR
        self._config_keys = config_keys if config_keys is not None else {}
        self._base_urls = base_urls if base_urls is not None else {}
        self._provider_policies = provider_policies if provider_policies is not None else {}
        self.reload()

    def _apply_policy(self, manifest: ProviderManifest) -> None:
        policy = self._provider_policies.get(manifest.id)
        if policy is None:
            return
        original_account = manifest.quota.account
        original_order = manifest.quota.consume_order
        if getattr(policy, "free_quota", None) is not None:
            manifest.quota.account = policy.free_quota
            # If a previously paid-only provider (e.g. deepseek) is granted a free_quota by the user,
            # default its consume_order to free_first unless the user explicitly configured consume_order.
            if (
                getattr(policy, "consume_order", None) is None
                and policy.free_quota
                and not original_account
                and original_order == "paid_first"
            ):
                manifest.quota.consume_order = "free_first"
        if getattr(policy, "anonymous_quota", None) is not None:
            manifest.quota.anonymous = policy.anonymous_quota
        if getattr(policy, "consume_order", None) is not None:
            manifest.quota.consume_order = policy.consume_order

    def reload(self) -> None:
        self._adapters.clear()
        if not self._builtin_dir.is_dir():
            return
        for manifest_file in sorted(self._builtin_dir.glob("*/manifest.toml")):
            manifest = load_manifest_file(manifest_file, builtin=True)
            manifest.auth.bind_keys(manifest.id, self._config_keys)
            if manifest.id in self._base_urls:
                manifest.base_url = self._base_urls[manifest.id].rstrip("/")
            self._apply_policy(manifest)
            adapter_file = manifest_file.parent / "adapter.py"
            if not adapter_file.is_file():
                raise RuntimeError(f"Built-in provider '{manifest.id}' is missing adapter.py")
            self._adapters[manifest.id] = _load_adapter(adapter_file, manifest)

    def register(self, adapter: BaseAdapter) -> None:
        """Programmatic registration hook (useful for tests)."""
        adapter.manifest.auth.bind_keys(adapter.id, self._config_keys)
        self._apply_policy(adapter.manifest)
        self._adapters[adapter.id] = adapter

    def get(self, provider_id: str) -> BaseAdapter | None:
        return self._adapters.get(provider_id.strip().lower())

    def all_adapters(self) -> list[BaseAdapter]:
        return sorted(self._adapters.values(), key=lambda a: (a.manifest.priority, a.id))

    def all_manifests(self) -> list[ProviderManifest]:
        return [a.manifest for a in self.all_adapters()]

    def list_summaries(
        self,
        *,
        capability: str | None = None,
        region: str | None = None,
        disabled_providers: set[str] | None = None,
        provider_priority: list[str] | None = None,
        enabled_only: bool = False,
        health_lookup: Any = None,
        allow_paid_lookup: Any = None,
        quota_lookup: Any = None,
    ) -> list[dict[str, Any]]:
        disabled = disabled_providers or set()
        adapters = self.all_adapters()
        if provider_priority:
            rank_map = {pid.strip().lower(): i for i, pid in enumerate(provider_priority) if pid.strip()}
            adapters = sorted(
                adapters,
                key=lambda a: (0, rank_map[a.id]) if a.id in rank_map else (1, a.manifest.priority, a.id),
            )
        out: list[dict[str, Any]] = []
        for adapter in adapters:
            m = adapter.manifest
            is_enabled = m.id not in disabled
            if enabled_only and not is_enabled:
                continue
            if capability and not m.supports(capability.lower()):
                continue
            if region and m.region != region.lower():
                continue
            health = health_lookup(m.id) if callable(health_lookup) else None
            allow_paid = allow_paid_lookup(m.id) if callable(allow_paid_lookup) else None
            quota_status = quota_lookup(m) if callable(quota_lookup) else None
            out.append(
                m.to_summary(
                    enabled=is_enabled,
                    health=health,
                    allow_paid=allow_paid,
                    quota_status=quota_status,
                )
            )
        return out
