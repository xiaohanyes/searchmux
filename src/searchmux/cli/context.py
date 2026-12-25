"""Shared CLI runtime context for dependency injection and clean testing."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from searchmux.core.config import AppConfig, load_config
from searchmux.core.http import HttpClientFactory
from searchmux.core.router import SearchRouter
from searchmux.core.store import StateStore
from searchmux.providers.registry import ProviderRegistry


@dataclass
class RuntimeContext:
    config: AppConfig
    registry: ProviderRegistry
    store: StateStore
    client_factory: HttpClientFactory
    router: SearchRouter

    @property
    def secret_values(self) -> list[str]:
        return self.config.all_secret_values()


def build_runtime(
    *,
    config_path: Path | None = None,
    config: AppConfig | None = None,
    registry: ProviderRegistry | None = None,
    store: StateStore | None = None,
    client_factory: HttpClientFactory | None = None,
) -> RuntimeContext:
    cfg = config or load_config(config_path)
    reg = registry or ProviderRegistry(
        config_keys=cfg.keys,
        base_urls=cfg.base_urls,
        provider_policies=cfg.providers,
    )
    st = store or StateStore(cfg.db_path)
    cf = client_factory or HttpClientFactory()
    router = SearchRouter(registry=reg, store=st, config=cfg, client_factory=cf)
    return RuntimeContext(
        config=cfg,
        registry=reg,
        store=st,
        client_factory=cf,
        router=router,
    )
