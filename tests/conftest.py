"""Shared pytest fixtures for isolated offline testing (zero third-party runtime deps)."""

from __future__ import annotations

import contextlib
import io
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import pytest

from searchmux.cli.app import run_cli
from searchmux.cli.context import RuntimeContext, build_runtime
from searchmux.core.config import load_config
from searchmux.core.http import HttpClientFactory, HttpRequest, HttpResponse, MockTransport
from searchmux.core.store import StateStore
from searchmux.providers.registry import ProviderRegistry


@dataclass
class CliResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


class CliRunner:
    """Stdlib in-process CLI runner capturing stdout, stderr, and exit_code."""

    def invoke(
        self,
        _cli: Any,
        args: list[str],
        *,
        obj: RuntimeContext | None = None,
        input: str | None = None,
    ) -> CliResult:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        old_stdin = sys.stdin
        if input is not None:
            sys.stdin = io.StringIO(input)
        try:
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                code = run_cli(list(args), ctx=obj)
        finally:
            sys.stdin = old_stdin
        return CliResult(exit_code=code, stdout=out_buf.getvalue(), stderr=err_buf.getvalue())


@pytest.fixture()
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Clear OS proxy vars so tests are isolated and return a clean tmp_path."""
    for var in (
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "https_proxy",
        "http_proxy",
        "all_proxy",
    ):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def make_runtime(
    tmp_path: Path,
    handler: Callable[[HttpRequest], HttpResponse] | None = None,
    *,
    keys: dict[str, str] | None = None,
    base_urls: dict[str, str] | None = None,
    config_file: Path | None = None,
    config_overrides: dict | None = None,
) -> RuntimeContext:
    cfg_dir = config_file or tmp_path
    cfg = load_config(cfg_dir)
    if keys:
        cfg.keys.update(keys)
    if base_urls:
        cfg.base_urls.update({k: v.rstrip("/") for k, v in base_urls.items()})
    for k, v in (config_overrides or {}).items():
        setattr(cfg, k, v)
    reg = ProviderRegistry(
        config_keys=cfg.keys,
        base_urls=cfg.base_urls,
        provider_policies=cfg.providers,
    )
    store = StateStore(cfg.db_path)
    transport = MockTransport(handler) if handler is not None else None
    cf = HttpClientFactory(transport=transport)
    return build_runtime(config=cfg, registry=reg, store=store, client_factory=cf)
