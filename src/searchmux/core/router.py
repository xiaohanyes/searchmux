"""Core routing engine: pin (-p P), explicit chain (-p P1,P2), auto chain, failover, and opt-in fanout."""

from __future__ import annotations

import concurrent.futures
import json
import re
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from searchmux.core.config import AppConfig
from searchmux.core.http import HttpClientFactory, TimeBudget
from searchmux.core.models import (
    AttemptRecord,
    CostInfo,
    ErrorKind,
    ExitCode,
    FetchItem,
    FetchRequest,
    FetchResponse,
    InputError,
    OpRequest,
    OpResponse,
    PaidNotAllowedError,
    ProviderError,
    SearchItem,
    SearchRequest,
    SearchResponse,
)
from searchmux.core.pricing import check_paid_allowed, convert_currency, estimate_cost, parse_quota
from searchmux.core.security import check_fetch_url
from searchmux.core.store import StateStore
from searchmux.providers.base import BaseAdapter, detect_antibot_challenge
from searchmux.providers.registry import ProviderRegistry

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ASCII_ALPHA_RE = re.compile(r"[A-Za-z]")


def _is_non_zh_query(query: str, lang: str | None, region: str | None) -> bool:
    """Return True when the search query clearly targets non-Chinese content."""
    if region and region.strip().lower() == "cn":
        return False
    if lang and lang.strip():
        return not lang.strip().lower().startswith("zh")
    if query:
        return not _CJK_RE.search(query) and bool(_ASCII_ALPHA_RE.search(query))
    return False


def _fetch_cache_key(url: str, provider_opts: dict[str, str] | None) -> str:
    """Build deterministic fetch cache key incorporating provider_opts (e.g. Context7 query/offset)."""
    if not provider_opts:
        return url
    normalized = {str(k): str(v) for k, v in provider_opts.items()}
    return f"{url}\x00{json.dumps(normalized, sort_keys=True, ensure_ascii=False)}"


def _anonymous_quota_available(adapter: BaseAdapter, store: StateStore | None) -> bool:
    """Return True if anonymous mode is supported and not exhausted in the local ledger."""
    if not adapter.manifest.auth.supports_anonymous():
        return False
    if store is None or not adapter.manifest.quota.anonymous:
        return True
    parsed = parse_quota(adapter.manifest.quota.anonymous)
    if parsed is None:
        return True
    limit_units, period = parsed
    anon_unit = adapter.manifest.pricing.unit or "request"
    used_anon = store.sum_recent_quota_units(
        adapter.id,
        period=period,
        mode="anonymous",
        quota_unit=anon_unit,
    )
    return used_anon < limit_units


_TRACKING_QUERY_PARAMS = frozenset(
    {
        "ref",
        "ref_src",
        "ref_url",
        "_hsenc",
        "_hsmi",
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "yclid",
        "mc_cid",
        "mc_eid",
        "igshid",
        "spm",
        "scm",
        "from",
        "vd_source",
        "share_token",
        "s_cid",
        "mkt_tok",
        "trk",
    }
)


def _reconcile_actual_cost(cost: CostInfo, actual: tuple[float, str] | None) -> CostInfo:
    """Calibrate local CostInfo & quota_units with upstream-reported actual spend when available."""
    if actual is None:
        return cost
    raw_amount, raw_currency = actual
    if raw_currency.upper() != cost.currency.upper():
        return cost
    actual_amount = round(max(0.0, float(raw_amount)), 6)
    new_quota_units = (
        actual_amount
        if cost.quota_unit and cost.quota_unit.upper() == raw_currency.upper()
        else cost.quota_units
    )
    new_amount = actual_amount if cost.amount > 0.0 else cost.amount
    new_estimated = False if cost.amount > 0.0 else cost.estimated
    return CostInfo(
        amount=new_amount,
        currency=cost.currency,
        estimated=new_estimated,
        catalog_amount=actual_amount,
        quota_units=new_quota_units,
        quota_unit=cost.quota_unit,
    )


def _normalize_url(url: str) -> str:
    """Canonical URL key stripping marketing/tracking query params, trailing slash, and fragment."""
    try:
        p = urlsplit(url.strip())
        path = p.path.rstrip("/") or "/"
        kept = [
            (k, v)
            for k, v in parse_qsl(p.query, keep_blank_values=False)
            if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_QUERY_PARAMS)
        ]
        kept.sort()
        query = urlencode(kept, doseq=True)
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, query, ""))
    except ValueError:
        return url.strip().lower()


def _merge_search_item(primary: SearchItem, other: SearchItem) -> SearchItem:
    """Enrich a deduplicated SearchItem with missing/richer fields from another provider."""
    title = primary.title if len(primary.title.strip()) >= len(other.title.strip()) else other.title
    snippet = primary.snippet if len(primary.snippet.strip()) >= len(other.snippet.strip()) else other.snippet
    published = primary.published or other.published
    if primary.score is not None and other.score is not None:
        score: float | None = max(primary.score, other.score)
    else:
        score = primary.score if primary.score is not None else other.score
    if primary.content and other.content:
        content: str | None = primary.content if len(primary.content) >= len(other.content) else other.content
    else:
        content = primary.content or other.content
    return SearchItem(
        provider=primary.provider,
        title=title,
        url=primary.url,
        snippet=snippet,
        published=published,
        score=score,
        via=primary.via or other.via,
        content=content,
    )


def resolve_auth_mode(
    adapter: BaseAdapter,
    *,
    no_key: bool,
    prefer_free: bool,
    store: StateStore | None = None,
) -> tuple[str | None, str | None]:
    """Select 'keyed' or 'anonymous' per policy: keyed first unless --free / auth.prefer_free / no_key."""
    auth = adapter.manifest.auth
    has_key = bool(auth.api_key())
    can_anon = auth.supports_anonymous()
    can_keyed = auth.supports_keyed()

    if no_key:
        return ("anonymous", None) if can_anon else (None, "no_anonymous_mode")
    if prefer_free or auth.prefer_free:
        if can_anon:
            # If local ledger shows anonymous quota is exhausted and a key is available, promote to keyed
            if store is not None and can_keyed and has_key and adapter.manifest.quota.anonymous:
                parsed = parse_quota(adapter.manifest.quota.anonymous)
                if parsed is not None:
                    limit_units, period = parsed
                    anon_unit = adapter.manifest.pricing.unit or "request"
                    used_anon = store.sum_recent_quota_units(
                        adapter.id,
                        period=period,
                        mode="anonymous",
                        quota_unit=anon_unit,
                    )
                    if used_anon >= limit_units:
                        return "keyed", None
            return "anonymous", None
        if can_keyed and has_key:
            return "keyed", None
        return None, "not_configured"
    if can_keyed and has_key:
        return "keyed", None
    if can_anon:
        return "anonymous", None
    return None, "not_configured"


class SearchRouter:
    """Executes search, fetch, and provider ops under strict routing, paid-gate, and safety rules."""

    def __init__(
        self,
        *,
        registry: ProviderRegistry,
        store: StateStore,
        config: AppConfig,
        client_factory: HttpClientFactory | None = None,
    ) -> None:
        self.registry = registry
        self.store = store
        self.config = config
        self.client_factory = client_factory or HttpClientFactory()

    # ---- chain resolution ---------------------------------------------
    def resolve_chain(
        self,
        capability: str,
        *,
        use: str | None = None,
        chain: list[str] | None = None,
        region: str | None = None,
    ) -> tuple[list[BaseAdapter], bool, list[str]]:
        """Resolve ordered adapters. Returns (adapters, is_pin, warnings)."""
        warnings: list[str] = []
        if use and chain:
            raise InputError("Cannot specify both --use and --chain")

        if use:
            pid = use.strip().lower()
            adapter = self.registry.get(pid)
            if adapter is None:
                available = ", ".join(a.id for a in self.registry.all_adapters())
                raise InputError(f"Unknown provider '{pid}' (available: {available})")
            if pid in self.config.disabled_providers:
                raise InputError(
                    f"Provider '{pid}' is disabled in config.toml (run `searchmux config enable {pid}` to re-enable)",
                    exit_code=ExitCode.AUTH_OR_BALANCE,
                )
            if not adapter.manifest.supports(capability):
                raise InputError(f"Provider '{pid}' does not support '{capability}'")
            return [adapter], True, warnings

        if chain:
            selected: list[BaseAdapter] = []
            seen: set[str] = set()
            for raw_name in chain:
                pid = raw_name.strip().lower()
                if not pid or pid in seen:
                    continue
                adapter = self.registry.get(pid)
                if adapter is None:
                    warnings.append(f"Ignored unknown provider '{pid}' in --chain")
                    continue
                if pid in self.config.disabled_providers:
                    warnings.append(f"Ignored disabled provider '{pid}' in --chain")
                    continue
                if not adapter.manifest.supports(capability):
                    warnings.append(f"Ignored '{pid}' in --chain (does not support {capability})")
                    continue
                seen.add(pid)
                selected.append(adapter)
            if not selected:
                raise InputError(f"No enabled providers in --chain support '{capability}'")
            return selected, False, warnings

        # Auto chain selection: exclude non-general corpus (e.g. corpus="docs")
        configured_chain = (
            self.config.default_search_chain
            if capability == "search"
            else self.config.default_fetch_chain
        )
        explicit_order = configured_chain or self.config.provider_priority
        effective_region = (region or self.config.default_region or "auto").lower()

        candidates: list[BaseAdapter] = []
        seen_ids: set[str] = set()

        def _eligible(a: BaseAdapter) -> bool:
            m = a.manifest
            if m.id in self.config.disabled_providers:
                return False
            if not m.supports(capability):
                return False
            if m.corpus != "general":
                return False
            if effective_region in ("cn", "global") and m.region != effective_region:
                return False
            return True

        for pid in explicit_order:
            a = self.registry.get(pid)
            if a and a.id not in seen_ids and _eligible(a):
                seen_ids.add(a.id)
                candidates.append(a)

        for a in self.registry.all_adapters():
            if a.id not in seen_ids and _eligible(a):
                seen_ids.add(a.id)
                candidates.append(a)

        if not candidates:
            raise InputError(
                f"No eligible providers found for '{capability}' (region={effective_region})",
                exit_code=ExitCode.ALL_FAILED,
            )
        return candidates, False, warnings

    def _allow_paid_for(self, provider_id: str, *, prefer_free: bool, no_key: bool) -> bool:
        """Resolve effective paid permission for a specific provider."""
        if prefer_free or no_key:
            return False
        return self.config.is_paid_allowed(provider_id)

    def _resolve_mode_and_cost(
        self,
        adapter: BaseAdapter,
        *,
        operation: str,
        no_key: bool,
        prefer_free: bool,
        allow_paid: bool | None = None,
        is_auto: bool,
        results: int = 0,
        pages: int = 0,
        quality: str = "balanced",
        op_name: str | None = None,
    ) -> tuple[str | None, str | None, CostInfo]:
        """Resolve auth mode and estimated cost, preferring free anonymous over paid keyed when applicable."""
        effective_allow_paid = (
            self._allow_paid_for(adapter.id, prefer_free=prefer_free, no_key=no_key)
            if allow_paid is None
            else allow_paid
        )
        mode, skip_reason = resolve_auth_mode(
            adapter,
            no_key=no_key,
            prefer_free=prefer_free,
            store=self.store,
        )
        if mode is None:
            return None, skip_reason, CostInfo(0.0, adapter.manifest.pricing.currency, True)

        cost = estimate_cost(
            adapter.manifest,
            operation=operation,
            mode=mode,
            results=results,
            pages=pages,
            quality=quality,
            op_name=op_name,
            store=self.store,
        )
        # If keyed mode would cost money while anonymous free quota is still available,
        # prefer free anonymous in auto mode or when paid calls are disabled for this provider.
        if (
            mode == "keyed"
            and cost.amount > 0.0
            and (is_auto or not effective_allow_paid)
            and adapter.manifest.pricing.anonymous_free
            and _anonymous_quota_available(adapter, self.store)
        ):
            anon_cost = estimate_cost(
                adapter.manifest,
                operation=operation,
                mode="anonymous",
                results=results,
                pages=pages,
                quality=quality,
                op_name=op_name,
                store=self.store,
            )
            if anon_cost.amount <= 0.0:
                return "anonymous", None, anon_cost
        return mode, None, cost

    def _sort_auto_free_first(
        self,
        adapters: list[BaseAdapter],
        *,
        operation: str,
        no_key: bool,
        prefer_free: bool,
        results: int = 0,
        pages: int = 0,
        quality: str = "balanced",
        query: str = "",
        lang: str | None = None,
        region: str | None = None,
    ) -> list[BaseAdapter]:
        """Order auto-mode candidates: keyed free first, then anonymous free, then allowed paid cheapest-first."""
        demote_cn = operation == "search" and _is_non_zh_query(query, lang, region)
        scored: list[tuple[tuple[int, int, float, int, int], BaseAdapter]] = []
        for idx, adapter in enumerate(adapters):
            provider_allow_paid = self._allow_paid_for(adapter.id, prefer_free=prefer_free, no_key=no_key)
            mode, _skip, cost = self._resolve_mode_and_cost(
                adapter,
                operation=operation,
                no_key=no_key,
                prefer_free=prefer_free,
                allow_paid=provider_allow_paid,
                is_auto=True,
                results=results,
                pages=pages,
                quality=quality,
            )
            if mode is None:
                rank = (3, 0, 1e9, adapter.manifest.priority, idx)
            elif mode == "anonymous" and not _anonymous_quota_available(adapter, self.store):
                rank = (2, 0, 0.0, adapter.manifest.priority, idx)
            elif cost.amount <= 0.0:
                tier = 0 if mode == "keyed" else 1
                lang_penalty = 1 if (demote_cn and adapter.manifest.region == "cn") else 0
                rank = (tier, lang_penalty, 0.0, adapter.manifest.priority, idx)
            else:
                paid_blocked = 0 if provider_allow_paid else 1
                usd_cost = convert_currency(cost.amount, cost.currency, "USD", usd_to_cny=self.config.usd_to_cny)
                rank = (2, paid_blocked, round(usd_cost, 6), adapter.manifest.priority, idx)
            scored.append((rank, adapter))
        scored.sort(key=lambda pair: pair[0])
        return [adapter for _, adapter in scored]

    def _order_auto_adapters(
        self,
        adapters: list[BaseAdapter],
        *,
        capability: str,
        operation: str,
        no_key: bool,
        prefer_free: bool,
        results: int = 0,
        pages: int = 0,
        quality: str = "balanced",
        query: str = "",
        lang: str | None = None,
        region: str | None = None,
    ) -> list[BaseAdapter]:
        """Apply explicit config priority/chain first, sorting any unlisted tail via keyed-first free-first."""
        configured_chain = (
            self.config.default_search_chain
            if capability == "search"
            else self.config.default_fetch_chain
        )
        explicit_order = configured_chain or self.config.provider_priority
        if not explicit_order:
            return self._sort_auto_free_first(
                adapters,
                operation=operation,
                no_key=no_key,
                prefer_free=prefer_free,
                results=results,
                pages=pages,
                quality=quality,
                query=query,
                lang=lang,
                region=region,
            )
        explicit_set = set(explicit_order)
        head = [a for a in adapters if a.id in explicit_set]
        tail = [a for a in adapters if a.id not in explicit_set]
        if tail:
            tail = self._sort_auto_free_first(
                tail,
                operation=operation,
                no_key=no_key,
                prefer_free=prefer_free,
                results=results,
                pages=pages,
                quality=quality,
                query=query,
                lang=lang,
                region=region,
            )
        return head + tail

    def _promote_origin_adapters(
        self,
        adapters: list[BaseAdapter],
        origin_providers: list[str],
        *,
        capability: str = "fetch",
    ) -> list[BaseAdapter]:
        """Promote recent search-origin providers ahead of the default chain (with seamless fallback)."""
        if not origin_providers:
            return adapters
        promoted: list[BaseAdapter] = []
        seen: set[str] = set()
        for pid in origin_providers:
            if not pid or pid in seen or pid in self.config.disabled_providers:
                continue
            adapter = self.registry.get(pid)
            if adapter is None or not adapter.manifest.supports(capability):
                continue
            seen.add(pid)
            promoted.append(adapter)
        if not promoted:
            return adapters
        rest = [a for a in adapters if a.id not in seen]
        return promoted + rest

    # ---- search -------------------------------------------------------
    def search(self, req: SearchRequest) -> SearchResponse:
        if not req.query or not req.query.strip():
            raise InputError("Search query must not be empty")
        if req.limit < 1:
            raise InputError("--limit must be >= 1")

        is_auto = not req.use and not req.chain
        adapters, is_pin, warnings = self.resolve_chain(
            "search",
            use=req.use,
            chain=req.chain,
            region=req.region,
        )
        if is_auto:
            adapters = self._order_auto_adapters(
                adapters,
                capability="search",
                operation="search",
                no_key=req.no_key,
                prefer_free=req.prefer_free,
                results=req.limit,
                quality=req.quality,
                query=req.query,
                lang=req.lang,
                region=req.region,
            )
        if req.fanout and not is_pin and len(adapters) > 1:
            return self._search_fanout(req, adapters, warnings, is_auto=is_auto)
        return self._search_single_chain(req, adapters, is_pin=is_pin, is_auto=is_auto, warnings=warnings)

    def _search_single_chain(
        self,
        req: SearchRequest,
        adapters: list[BaseAdapter],
        *,
        is_pin: bool,
        is_auto: bool = False,
        warnings: list[str],
    ) -> SearchResponse:
        budget_timer = TimeBudget(self.config.chain_deadline_seconds)
        channel = "direct" if req.direct else "proxy"
        attempts: list[AttemptRecord] = []
        first_empty: SearchResponse | None = None
        had_paid_skip = False
        had_auth_skip = False
        had_auth_error = False
        had_transient_error = False
        last_error: str | None = None

        for adapter in adapters:
            pid = adapter.id
            if not is_pin and self.store.is_circuit_open(pid, channel):
                attempts.append(AttemptRecord(provider=pid, outcome="skipped:circuit_open"))
                warnings.append(f"{pid}: skipped (circuit breaker open)")
                continue

            provider_allow_paid = self._allow_paid_for(pid, prefer_free=req.prefer_free, no_key=req.no_key)
            mode, skip_reason, cost = self._resolve_mode_and_cost(
                adapter,
                operation="search",
                no_key=req.no_key,
                prefer_free=req.prefer_free,
                allow_paid=provider_allow_paid,
                is_auto=is_auto,
                results=req.limit,
                quality=req.quality,
            )
            if mode is None:
                attempts.append(AttemptRecord(provider=pid, outcome=f"skipped:{skip_reason}"))
                had_auth_skip = True
                if is_pin:
                    return SearchResponse(
                        ok=False,
                        provider=pid,
                        mode=None,
                        latency_ms=budget_timer.elapsed_ms(),
                        cost=CostInfo(0.0, adapter.manifest.pricing.currency, True),
                        attempts=attempts,
                        warnings=warnings,
                        error=f"{pid}: cannot run ({skip_reason}; set [keys].{pid} in credentials.toml or run `searchmux config set-key {pid}`)",
                        exit_code=ExitCode.AUTH_OR_BALANCE,
                    )
                continue

            try:
                check_paid_allowed(
                    cost,
                    provider=pid,
                    allow_paid=provider_allow_paid,
                    free_only=req.prefer_free,
                )
            except PaidNotAllowedError as exc:
                attempts.append(AttemptRecord(provider=pid, outcome="skipped:paid_disabled", mode=mode, error=str(exc)))
                had_paid_skip = True
                last_error = str(exc)
                if is_pin:
                    return SearchResponse(
                        ok=False,
                        provider=pid,
                        mode=mode,
                        latency_ms=budget_timer.elapsed_ms(),
                        cost=cost,
                        attempts=attempts,
                        warnings=warnings,
                        error=str(exc),
                        exit_code=ExitCode.PAID_DISABLED,
                    )
                continue

            if budget_timer.expired():
                attempts.append(AttemptRecord(provider=pid, outcome="skipped:deadline", mode=mode))
                break

            call_timeout = budget_timer.bounded_timeout(adapter.manifest.timeouts.search)
            call_start = time.monotonic()
            try:
                items, call_warnings = adapter.search(
                    req,
                    mode=mode,
                    timeout=call_timeout,
                    client_factory=self.client_factory,
                )
                call_ms = int((time.monotonic() - call_start) * 1000)
                warnings.extend(call_warnings)
                cost = _reconcile_actual_cost(cost, adapter.pop_last_actual_cost())
                self.store.record_call_outcome(
                    provider=pid,
                    channel=channel,
                    ok=True,
                    threshold=self.config.circuit_breaker_threshold,
                    open_seconds=self.config.circuit_breaker_seconds,
                )
                self.store.record_usage(
                    provider=pid,
                    op="search",
                    mode=mode,
                    ok=True,
                    latency_ms=call_ms,
                    cost_amount=cost.amount,
                    cost_currency=cost.currency,
                    estimated=cost.estimated,
                    quota_units=cost.quota_units,
                    quota_unit=cost.quota_unit,
                    target=req.query,
                )

                raw_payload = adapter.pop_last_raw() if req.raw else None
                meta_payload = adapter.pop_last_meta()
                if not items:
                    attempts.append(AttemptRecord(provider=pid, outcome="empty", mode=mode, latency_ms=call_ms))
                    resp = SearchResponse(
                        ok=True,
                        provider=pid,
                        mode=mode,
                        latency_ms=budget_timer.elapsed_ms(),
                        cost=cost,
                        attempts=list(attempts),
                        results=[],
                        meta=meta_payload,
                        warnings=list(warnings),
                        exit_code=ExitCode.EMPTY,
                    )
                    if is_pin:
                        return resp
                    if first_empty is None:
                        first_empty = resp
                    continue

                self.store.record_url_origins(
                    [(_normalize_url(it.url), pid) for it in items if it.url]
                )
                attempts.append(AttemptRecord(provider=pid, outcome="ok", mode=mode, latency_ms=call_ms))
                return SearchResponse(
                    ok=True,
                    provider=pid,
                    mode=mode,
                    latency_ms=budget_timer.elapsed_ms(),
                    cost=cost,
                    attempts=attempts,
                    results=items,
                    raw=raw_payload,
                    meta=meta_payload,
                    warnings=warnings,
                    exit_code=ExitCode.OK,
                )
            except ProviderError as exc:
                call_ms = int((time.monotonic() - call_start) * 1000)
                attempts.append(
                    AttemptRecord(
                        provider=pid,
                        outcome=f"error:{exc.kind.value}",
                        mode=mode,
                        latency_ms=call_ms,
                        status_code=exc.status_code,
                        error=exc.message,
                    )
                )
                last_error = exc.message
                self.store.record_usage(
                    provider=pid,
                    op="search",
                    mode=mode,
                    ok=False,
                    latency_ms=call_ms,
                    cost_amount=0.0,
                    cost_currency=cost.currency,
                    estimated=True,
                    quota_unit=cost.quota_unit,
                    target=req.query,
                )
                if exc.fallback_eligible:
                    had_transient_error = True
                    self.store.record_call_outcome(
                        provider=pid,
                        channel=channel,
                        ok=False,
                        threshold=self.config.circuit_breaker_threshold,
                        open_seconds=self.config.circuit_breaker_seconds,
                    )

                if not exc.fallback_eligible:
                    if is_auto and exc.kind in (ErrorKind.AUTH_ERROR, ErrorKind.BALANCE_ERROR):
                        had_auth_error = True
                        warnings.append(f"{pid}: {exc.kind.value} ({exc.message}); trying next provider in auto mode")
                        continue
                    return SearchResponse(
                        ok=False,
                        provider=pid,
                        mode=mode,
                        latency_ms=budget_timer.elapsed_ms(),
                        cost=CostInfo(0.0, cost.currency, True),
                        attempts=attempts,
                        warnings=warnings,
                        error=exc.message,
                        exit_code=ExitCode.AUTH_OR_BALANCE,
                    )
                if is_pin:
                    return SearchResponse(
                        ok=False,
                        provider=pid,
                        mode=mode,
                        latency_ms=budget_timer.elapsed_ms(),
                        cost=CostInfo(0.0, cost.currency, True),
                        attempts=attempts,
                        warnings=warnings,
                        error=exc.message,
                        exit_code=ExitCode.ALL_FAILED,
                    )

        if first_empty is not None:
            first_empty.attempts = attempts
            first_empty.warnings = warnings
            first_empty.latency_ms = budget_timer.elapsed_ms()
            return first_empty

        if had_auth_error and not had_transient_error:
            exit_code = ExitCode.AUTH_OR_BALANCE
            err = last_error or "All attempted providers failed auth/balance checks"
        elif had_paid_skip and not any(a.outcome.startswith("error:") for a in attempts):
            exit_code = ExitCode.PAID_DISABLED
            err = last_error or "All eligible providers require paid access (set allow_paid = true in config.toml)"
        elif had_auth_skip and not any(a.outcome.startswith("error:") for a in attempts):
            exit_code = ExitCode.AUTH_OR_BALANCE
            err = "No configured providers available (missing API keys or anonymous mode)"
        else:
            exit_code = ExitCode.ALL_FAILED
            err = last_error or "All providers failed"

        return SearchResponse(
            ok=False,
            provider=None,
            mode=None,
            latency_ms=budget_timer.elapsed_ms(),
            cost=CostInfo(0.0, "USD", True),
            attempts=attempts,
            warnings=warnings,
            error=err,
            exit_code=exit_code,
        )

    def _search_fanout(
        self,
        req: SearchRequest,
        adapters: list[BaseAdapter],
        warnings: list[str],
        *,
        is_auto: bool = False,
    ) -> SearchResponse:
        """Explicit opt-in parallel search across eligible providers with URL dedup."""
        budget_timer = TimeBudget(self.config.chain_deadline_seconds)
        channel = "direct" if req.direct else "proxy"
        attempts: list[AttemptRecord] = []
        plan: list[tuple[BaseAdapter, str, CostInfo]] = []
        budget_currency = "USD"

        for adapter in adapters:
            pid = adapter.id
            if self.store.is_circuit_open(pid, channel):
                attempts.append(AttemptRecord(provider=pid, outcome="skipped:circuit_open"))
                continue
            provider_allow_paid = self._allow_paid_for(pid, prefer_free=req.prefer_free, no_key=req.no_key)
            mode, skip_reason, cost = self._resolve_mode_and_cost(
                adapter,
                operation="search",
                no_key=req.no_key,
                prefer_free=req.prefer_free,
                allow_paid=provider_allow_paid,
                is_auto=is_auto,
                results=req.limit,
                quality=req.quality,
            )
            if mode is None:
                attempts.append(AttemptRecord(provider=pid, outcome=f"skipped:{skip_reason}"))
                continue
            try:
                check_paid_allowed(
                    cost,
                    provider=pid,
                    allow_paid=provider_allow_paid,
                    free_only=req.prefer_free,
                )
            except PaidNotAllowedError as exc:
                attempts.append(AttemptRecord(provider=pid, outcome="skipped:paid_disabled", mode=mode, error=str(exc)))
                continue
            plan.append((adapter, mode, cost))

        if not plan:
            has_paid_skip = any(a.outcome == "skipped:paid_disabled" for a in attempts)
            return SearchResponse(
                ok=False,
                provider=None,
                mode=None,
                latency_ms=budget_timer.elapsed_ms(),
                cost=CostInfo(0.0, budget_currency, True),
                attempts=attempts,
                warnings=warnings,
                error="No providers eligible for --fanout (check allow_paid or API keys)",
                exit_code=ExitCode.PAID_DISABLED if has_paid_skip else ExitCode.AUTH_OR_BALANCE,
            )

        def _run_one(item: tuple[BaseAdapter, str, CostInfo]) -> dict[str, Any]:
            adapter, mode, cost = item
            call_start = time.monotonic()
            timeout = budget_timer.bounded_timeout(adapter.manifest.timeouts.search)
            try:
                rows, w = adapter.search(req, mode=mode, timeout=timeout, client_factory=self.client_factory)
                meta = adapter.pop_last_meta()
                actual_cost = adapter.pop_last_actual_cost()
                return {
                    "ok": True,
                    "adapter": adapter,
                    "mode": mode,
                    "cost": _reconcile_actual_cost(cost, actual_cost),
                    "rows": rows,
                    "meta": meta,
                    "warnings": w,
                    "latency_ms": int((time.monotonic() - call_start) * 1000),
                }
            except ProviderError as exc:
                return {
                    "ok": False,
                    "adapter": adapter,
                    "mode": mode,
                    "cost": cost,
                    "error": exc,
                    "latency_ms": int((time.monotonic() - call_start) * 1000),
                }

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(plan)) as pool:
            outcomes = list(pool.map(_run_one, plan))

        # RRF (k=60) + round-robin rank interleave so multiple providers contribute fairly before [:limit]
        rrf_k = 60
        url_entries: dict[str, dict[str, Any]] = {}
        ok_providers: list[str] = []
        mode_by_provider: dict[str, str] = {}
        ok_modes: set[str] = set()
        cost_entries: list[tuple[float, str]] = []
        currencies: set[str] = set()
        provider_metas: dict[str, dict[str, Any]] = {}
        origin_entries: list[tuple[str, str]] = []

        for provider_idx, res in enumerate(outcomes):
            adapter: BaseAdapter = res["adapter"]
            pid = adapter.id
            mode = res["mode"]
            cost: CostInfo = res["cost"]
            latency_ms = res["latency_ms"]
            if res["ok"]:
                rows: list[SearchItem] = res["rows"]
                warnings.extend(res["warnings"])
                if isinstance(res.get("meta"), dict) and res["meta"]:
                    provider_metas[pid] = res["meta"]
                self.store.record_call_outcome(provider=pid, channel=channel, ok=True)
                self.store.record_usage(
                    provider=pid,
                    op="search",
                    mode=mode,
                    ok=True,
                    latency_ms=latency_ms,
                    cost_amount=cost.amount,
                    cost_currency=cost.currency,
                    estimated=cost.estimated,
                    quota_units=cost.quota_units,
                    quota_unit=cost.quota_unit,
                    target=req.query,
                )
                ok_providers.append(pid)
                mode_by_provider[pid] = mode
                ok_modes.add(mode)
                currencies.add(cost.currency)
                cost_entries.append((cost.amount, cost.currency))
                attempts.append(
                    AttemptRecord(
                        provider=pid,
                        outcome="ok" if rows else "empty",
                        mode=mode,
                        latency_ms=latency_ms,
                    )
                )
                seen_in_provider: set[str] = set()
                for rank, row in enumerate(rows):
                    key = _normalize_url(row.url)
                    if key in seen_in_provider:
                        continue
                    seen_in_provider.add(key)
                    origin_entries.append((key, pid))
                    contrib = 1.0 / (rrf_k + rank + 1)
                    if key not in url_entries:
                        url_entries[key] = {
                            "item": row,
                            "rrf": contrib,
                            "best_rank": rank,
                            "provider_idx": provider_idx,
                        }
                    else:
                        entry = url_entries[key]
                        entry["rrf"] += contrib
                        entry["item"] = _merge_search_item(entry["item"], row)
                        if rank < entry["best_rank"]:
                            entry["best_rank"] = rank
            else:
                exc: ProviderError = res["error"]
                self.store.record_usage(
                    provider=pid,
                    op="search",
                    mode=mode,
                    ok=False,
                    latency_ms=latency_ms,
                    cost_amount=0.0,
                    cost_currency=cost.currency,
                    quota_units=0.0,
                    quota_unit=cost.quota_unit,
                    target=req.query,
                )
                if exc.fallback_eligible:
                    self.store.record_call_outcome(
                        provider=pid,
                        channel=channel,
                        ok=False,
                        threshold=self.config.circuit_breaker_threshold,
                        open_seconds=self.config.circuit_breaker_seconds,
                    )
                attempts.append(
                    AttemptRecord(
                        provider=pid,
                        outcome=f"error:{exc.kind.value}",
                        mode=mode,
                        latency_ms=latency_ms,
                        status_code=exc.status_code,
                        error=exc.message,
                    )
                )

        if not ok_providers:
            return SearchResponse(
                ok=False,
                provider=None,
                mode=None,
                latency_ms=budget_timer.elapsed_ms(),
                cost=CostInfo(0.0, budget_currency, True),
                attempts=attempts,
                warnings=warnings,
                error="All providers failed in --fanout mode",
                exit_code=ExitCode.ALL_FAILED,
            )

        if origin_entries:
            self.store.record_url_origins(origin_entries)

        ranked_entries = sorted(
            url_entries.values(),
            key=lambda e: (-e["rrf"], e["best_rank"], e["provider_idx"]),
        )
        final_rows = [e["item"] for e in ranked_entries[: req.limit]]

        out_currency = next(iter(currencies)) if len(currencies) == 1 else budget_currency
        total_cost = sum(
            convert_currency(amt, cur, out_currency, usd_to_cny=self.config.usd_to_cny)
            for amt, cur in cost_entries
        )
        merged_meta: dict[str, Any] | None = None
        if provider_metas:
            if len(provider_metas) == 1:
                merged_meta = next(iter(provider_metas.values()))
            else:
                all_keys = [k for m in provider_metas.values() for k in m]
                if len(all_keys) == len(set(all_keys)):
                    merged_meta = {}
                    for m in provider_metas.values():
                        merged_meta.update(m)
                else:
                    merged_meta = {"by_provider": provider_metas}

        if final_rows:
            final_providers = list(dict.fromkeys(r.provider for r in final_rows))
            top_provider = final_providers[0] if len(final_providers) == 1 else "mixed"
            final_modes = {mode_by_provider[p] for p in final_providers if p in mode_by_provider}
            top_mode = next(iter(final_modes)) if len(final_modes) == 1 else "mixed"
        else:
            top_provider = ok_providers[0] if len(ok_providers) == 1 else "mixed"
            top_mode = next(iter(ok_modes)) if len(ok_modes) == 1 else "mixed"
        return SearchResponse(
            ok=True,
            provider=top_provider,
            mode=top_mode,
            latency_ms=budget_timer.elapsed_ms(),
            cost=CostInfo(round(total_cost, 6), out_currency, True),
            attempts=attempts,
            results=final_rows,
            meta=merged_meta,
            warnings=warnings,
            exit_code=ExitCode.OK if final_rows else ExitCode.EMPTY,
        )

    # ---- fetch --------------------------------------------------------
    def fetch(
        self,
        req: FetchRequest,
        *,
        _exclude_providers: frozenset[str] | None = None,
    ) -> FetchResponse:
        if not req.url or not req.url.strip():
            raise InputError("URL must not be empty")
        url = req.url.strip()
        check_fetch_url(url, allow_private=req.allow_private, dns_timeout=self.config.dns_timeout_seconds)

        is_auto = not req.use and not req.chain
        adapters, is_pin, warnings = self.resolve_chain(
            "fetch",
            use=req.use,
            chain=req.chain,
        )
        if is_auto:
            adapters = self._order_auto_adapters(
                adapters,
                capability="fetch",
                operation="fetch",
                no_key=req.no_key,
                prefer_free=req.prefer_free,
                pages=1,
            )
            origins = self.store.get_url_origins(_normalize_url(url))
            adapters = self._promote_origin_adapters(adapters, origins, capability="fetch")
        if _exclude_providers:
            adapters = [a for a in adapters if a.id not in _exclude_providers]
            if not adapters:
                return FetchResponse(
                    ok=False,
                    provider=None,
                    mode=None,
                    latency_ms=0,
                    cost=CostInfo(0.0, "USD", True),
                    attempts=[
                        AttemptRecord(provider=p, outcome="error:batch_failed")
                        for p in sorted(_exclude_providers)
                    ],
                    warnings=warnings,
                    error="All fetch providers failed for URL",
                    exit_code=ExitCode.ALL_FAILED,
                )

        # Check URL+options-scoped fetch cache first unless --no-cache or --raw
        cache_key = _fetch_cache_key(url, req.provider_opts)
        if not req.no_cache and not req.raw:
            cached = self.store.get_cached_fetch(url, cache_key=cache_key)
            if cached is not None and (not req.use or cached.provider == req.use.strip().lower()):
                return FetchResponse(
                    ok=True,
                    provider=cached.provider,
                    mode="cached",
                    latency_ms=0,
                    cached=True,
                    cost=CostInfo(0.0, "USD", estimated=False),
                    attempts=[AttemptRecord(provider=cached.provider, outcome="cache_hit")],
                    result=FetchItem(
                        provider=cached.provider,
                        url=cached.url,
                        title=cached.title,
                        content=cached.content,
                        meta=cached.meta,
                    ),
                    exit_code=ExitCode.OK,
                )

        budget_timer = TimeBudget(self.config.chain_deadline_seconds)
        channel = "direct" if req.direct else "proxy"
        attempts: list[AttemptRecord] = []
        had_paid_skip = False
        had_auth_skip = False
        had_auth_error = False
        had_transient_error = False
        last_error: str | None = None

        for adapter in adapters:
            pid = adapter.id
            if not is_pin and self.store.is_circuit_open(pid, channel):
                attempts.append(AttemptRecord(provider=pid, outcome="skipped:circuit_open"))
                warnings.append(f"{pid}: skipped (circuit breaker open)")
                continue

            provider_allow_paid = self._allow_paid_for(pid, prefer_free=req.prefer_free, no_key=req.no_key)
            mode, skip_reason, cost = self._resolve_mode_and_cost(
                adapter,
                operation="fetch",
                no_key=req.no_key,
                prefer_free=req.prefer_free,
                allow_paid=provider_allow_paid,
                is_auto=is_auto,
                pages=1,
            )
            if mode is None:
                attempts.append(AttemptRecord(provider=pid, outcome=f"skipped:{skip_reason}"))
                had_auth_skip = True
                if is_pin:
                    return FetchResponse(
                        ok=False,
                        provider=pid,
                        mode=None,
                        latency_ms=budget_timer.elapsed_ms(),
                        cost=CostInfo(0.0, adapter.manifest.pricing.currency, True),
                        attempts=attempts,
                        warnings=warnings,
                        error=f"{pid}: cannot run ({skip_reason}; set [keys].{pid} in credentials.toml or run `searchmux config set-key {pid}`)",
                        exit_code=ExitCode.AUTH_OR_BALANCE,
                    )
                continue

            try:
                check_paid_allowed(
                    cost,
                    provider=pid,
                    allow_paid=provider_allow_paid,
                    free_only=req.prefer_free,
                )
            except PaidNotAllowedError as exc:
                attempts.append(AttemptRecord(provider=pid, outcome="skipped:paid_disabled", mode=mode, error=str(exc)))
                had_paid_skip = True
                last_error = str(exc)
                if is_pin:
                    return FetchResponse(
                        ok=False,
                        provider=pid,
                        mode=mode,
                        latency_ms=budget_timer.elapsed_ms(),
                        cost=cost,
                        attempts=attempts,
                        warnings=warnings,
                        error=str(exc),
                        exit_code=ExitCode.PAID_DISABLED,
                    )
                continue

            if budget_timer.expired():
                attempts.append(AttemptRecord(provider=pid, outcome="skipped:deadline", mode=mode))
                break

            call_timeout = budget_timer.bounded_timeout(adapter.manifest.timeouts.fetch)
            call_start = time.monotonic()
            try:
                call_req = FetchRequest(
                    url=url,
                    provider_opts=dict(req.provider_opts),
                    use=req.use,
                    chain=req.chain,
                    no_key=req.no_key,
                    prefer_free=req.prefer_free,
                    direct=req.direct,
                    no_cache=req.no_cache,
                    allow_private=req.allow_private,
                    raw=req.raw,
                )
                raw_item, call_warnings = adapter.fetch(
                    call_req,
                    mode=mode,
                    timeout=call_timeout,
                    client_factory=self.client_factory,
                )
                call_ms = int((time.monotonic() - call_start) * 1000)
                warnings.extend(call_warnings)
                cost = _reconcile_actual_cost(cost, adapter.pop_last_actual_cost())

                # Post-fetch reported-URL check against private redirects
                if raw_item.url and raw_item.url != url and not req.allow_private:
                    try:
                        check_fetch_url(raw_item.url, allow_private=False, dns_timeout=self.config.dns_timeout_seconds)
                    except InputError as exc:
                        raise ProviderError(
                            f"{pid}: redirected to disallowed host ({exc})",
                            kind=ErrorKind.POLICY_REJECTED,
                            provider=pid,
                        ) from exc

                # Reject short anti-bot/verification challenge pages so they never poison cache or report false ok
                if not req.raw:
                    challenge = detect_antibot_challenge(raw_item.title, raw_item.content, raw_item.url or url)
                    if challenge:
                        raise ProviderError(
                            f"{pid} fetch: {challenge}",
                            kind=ErrorKind.POLICY_REJECTED,
                            provider=pid,
                        )

                self.store.record_call_outcome(provider=pid, channel=channel, ok=True)
                self.store.record_usage(
                    provider=pid,
                    op="fetch",
                    mode=mode,
                    ok=True,
                    latency_ms=call_ms,
                    cost_amount=cost.amount,
                    cost_currency=cost.currency,
                    estimated=cost.estimated,
                    quota_units=cost.quota_units,
                    quota_unit=cost.quota_unit,
                    target=url,
                )
                self.store.put_cached_fetch(
                    url=url,
                    provider=pid,
                    title=raw_item.title,
                    content=raw_item.content,
                    original_length=len(raw_item.content),
                    ttl_seconds=self.config.fetch_cache_ttl_seconds,
                    cache_key=cache_key,
                    meta=raw_item.meta,
                )
                attempts.append(AttemptRecord(provider=pid, outcome="ok", mode=mode, latency_ms=call_ms))
                raw_payload = adapter.pop_last_raw() if req.raw else None
                return FetchResponse(
                    ok=True,
                    provider=pid,
                    mode=mode,
                    latency_ms=budget_timer.elapsed_ms(),
                    cached=False,
                    cost=cost,
                    attempts=attempts,
                    result=raw_item,
                    raw=raw_payload,
                    warnings=warnings,
                    exit_code=ExitCode.OK,
                )
            except ProviderError as exc:
                call_ms = int((time.monotonic() - call_start) * 1000)
                attempts.append(
                    AttemptRecord(
                        provider=pid,
                        outcome=f"error:{exc.kind.value}",
                        mode=mode,
                        latency_ms=call_ms,
                        status_code=exc.status_code,
                        error=exc.message,
                    )
                )
                last_error = exc.message
                self.store.record_usage(
                    provider=pid,
                    op="fetch",
                    mode=mode,
                    ok=False,
                    latency_ms=call_ms,
                    cost_amount=0.0,
                    cost_currency=cost.currency,
                    quota_unit=cost.quota_unit,
                    target=url,
                )
                if exc.fallback_eligible:
                    had_transient_error = True
                    self.store.record_call_outcome(
                        provider=pid,
                        channel=channel,
                        ok=False,
                        threshold=self.config.circuit_breaker_threshold,
                        open_seconds=self.config.circuit_breaker_seconds,
                    )
                if not exc.fallback_eligible:
                    if is_auto and exc.kind in (ErrorKind.AUTH_ERROR, ErrorKind.BALANCE_ERROR):
                        had_auth_error = True
                        warnings.append(f"{pid}: {exc.kind.value} ({exc.message}); trying next provider in auto mode")
                        continue
                    return FetchResponse(
                        ok=False,
                        provider=pid,
                        mode=mode,
                        latency_ms=budget_timer.elapsed_ms(),
                        cost=CostInfo(0.0, cost.currency, True),
                        attempts=attempts,
                        warnings=warnings,
                        error=exc.message,
                        exit_code=ExitCode.AUTH_OR_BALANCE,
                    )
                if is_pin:
                    return FetchResponse(
                        ok=False,
                        provider=pid,
                        mode=mode,
                        latency_ms=budget_timer.elapsed_ms(),
                        cost=CostInfo(0.0, cost.currency, True),
                        attempts=attempts,
                        warnings=warnings,
                        error=exc.message,
                        exit_code=ExitCode.ALL_FAILED,
                    )

        if had_auth_error and not had_transient_error:
            exit_code = ExitCode.AUTH_OR_BALANCE
            err = last_error or "All attempted fetch providers failed auth/balance checks"
        elif had_paid_skip and not any(a.outcome.startswith("error:") for a in attempts):
            exit_code = ExitCode.PAID_DISABLED
            err = last_error or "All eligible fetch providers require paid access (set allow_paid = true in config.toml)"
        elif had_auth_skip and not any(a.outcome.startswith("error:") for a in attempts):
            exit_code = ExitCode.AUTH_OR_BALANCE
            err = "No configured fetch providers available"
        else:
            exit_code = ExitCode.ALL_FAILED
            err = last_error or "All fetch providers failed"

        return FetchResponse(
            ok=False,
            provider=None,
            mode=None,
            latency_ms=budget_timer.elapsed_ms(),
            cost=CostInfo(0.0, "USD", True),
            attempts=attempts,
            warnings=warnings,
            error=err,
            exit_code=exit_code,
        )

    def fetch_many(self, urls: list[str], template: FetchRequest) -> tuple[dict[str, Any], ExitCode]:
        """Batch fetch multiple URLs: uses native single-call batching when supported, else loops."""
        cleaned_urls: list[str] = []
        seen: set[str] = set()
        for raw in urls:
            u = raw.strip()
            if u and u not in seen:
                seen.add(u)
                cleaned_urls.append(u)
        if not cleaned_urls:
            raise InputError("At least one URL is required for batch fetch")

        # Validate routing & disabled providers upfront before cache or network
        is_auto = not template.use and not template.chain
        adapters, is_pin, chain_warnings = self.resolve_chain("fetch", use=template.use, chain=template.chain)

        # Pre-flight SSRF check on every target before any network call
        for u in cleaned_urls:
            check_fetch_url(u, allow_private=template.allow_private, dns_timeout=self.config.dns_timeout_seconds)

        started = time.monotonic()
        responses: dict[str, FetchResponse] = {}
        pending: list[str] = []

        # 1. Serve cached URLs first (unless --no-cache or --raw)
        for u in cleaned_urls:
            if not template.no_cache and not template.raw:
                c_key = _fetch_cache_key(u, template.provider_opts)
                cached = self.store.get_cached_fetch(u, cache_key=c_key)
                if cached is not None and (not template.use or cached.provider == template.use.strip().lower()):
                    responses[u] = FetchResponse(
                        ok=True,
                        provider=cached.provider,
                        mode="cached",
                        latency_ms=0,
                        cached=True,
                        cost=CostInfo(0.0, "USD", estimated=False),
                        attempts=[AttemptRecord(provider=cached.provider, outcome="cache_hit")],
                        result=FetchItem(
                            provider=cached.provider,
                            url=cached.url,
                            title=cached.title,
                            content=cached.content,
                            meta=cached.meta,
                        ),
                        exit_code=ExitCode.OK,
                    )
                    continue
            pending.append(u)

        # 2. Try native single-request batching across eligible healthy providers in priority order
        #    (Skip native batching when --raw is requested so single-URL path returns full cleaned raw JSON.)
        warnings: list[str] = list(chain_warnings)
        budget_timer = TimeBudget(self.config.chain_deadline_seconds)
        failed_providers: dict[str, set[str]] = {}
        channel = "direct" if template.direct else "proxy"
        origins_by_norm: dict[str, list[str]] = {}
        if is_auto and pending:
            adapters = self._order_auto_adapters(
                adapters,
                capability="fetch",
                operation="fetch",
                no_key=template.no_key,
                prefer_free=template.prefer_free,
                pages=len(pending),
            )
            origins_by_norm = self.store.get_url_origins_many([_normalize_url(u) for u in pending])

        def _try_batch_on(
            candidate: BaseAdapter,
            target_urls: list[str],
        ) -> tuple[list[str], tuple[dict[str, Any], ExitCode] | None]:
            """Execute native batch fetch on `candidate` for `target_urls`, returning (remaining, abort_result)."""
            if not target_urls or budget_timer.expired():
                return target_urls, None
            candidate_allow_paid = self._allow_paid_for(
                candidate.id,
                prefer_free=template.prefer_free,
                no_key=template.no_key,
            )
            if not is_pin and self.store.is_circuit_open(candidate.id, channel):
                return target_urls, None
            mode, _skip_reason, batch_cost = self._resolve_mode_and_cost(
                candidate,
                operation="fetch",
                no_key=template.no_key,
                prefer_free=template.prefer_free,
                allow_paid=candidate_allow_paid,
                is_auto=is_auto,
                pages=len(target_urls),
            )
            if mode is None:
                return target_urls, None
            try:
                check_paid_allowed(
                    batch_cost,
                    provider=candidate.id,
                    allow_paid=candidate_allow_paid,
                    free_only=template.prefer_free,
                )
            except PaidNotAllowedError as exc:
                if is_pin:
                    return (
                        target_urls,
                        (
                            {
                                "ok": False,
                                "batch": True,
                                "count": len(cleaned_urls),
                                "succeeded": len(responses),
                                "failed": len(pending),
                                "error": str(exc),
                                "cost": batch_cost.to_dict(),
                                "items": [responses[u].to_dict() for u in cleaned_urls if u in responses],
                            },
                            ExitCode.PAID_DISABLED,
                        ),
                    )
                return target_urls, None

            call_start = time.monotonic()
            raw_req = FetchRequest(
                url=target_urls[0],
                provider_opts=dict(template.provider_opts),
                use=candidate.id,
                no_key=template.no_key,
                prefer_free=template.prefer_free,
                direct=template.direct,
                no_cache=template.no_cache,
                allow_private=template.allow_private,
                raw=template.raw,
            )
            try:
                ok_map, err_map, b_warnings = candidate.fetch_batch(
                    target_urls,
                    raw_req,
                    mode=mode,
                    timeout=budget_timer.bounded_timeout(candidate.manifest.timeouts.fetch),
                    client_factory=self.client_factory,
                )
                call_ms = int((time.monotonic() - call_start) * 1000)
                warnings.extend(b_warnings)
                batch_cost = _reconcile_actual_cost(batch_cost, candidate.pop_last_actual_cost())
                if ok_map:
                    self.store.record_call_outcome(
                        provider=candidate.id,
                        channel=channel,
                        ok=True,
                        threshold=self.config.circuit_breaker_threshold,
                        open_seconds=self.config.circuit_breaker_seconds,
                    )
                billed_amount = batch_cost.amount if ok_map else 0.0
                per_url_cost = round(batch_cost.amount / max(1, len(target_urls)), 6)
                self.store.record_usage(
                    provider=candidate.id,
                    op="fetch_batch",
                    mode=mode,
                    ok=bool(ok_map),
                    latency_ms=call_ms,
                    cost_amount=billed_amount,
                    cost_currency=batch_cost.currency,
                    estimated=batch_cost.estimated,
                    quota_units=batch_cost.quota_units if ok_map else 0.0,
                    quota_unit=batch_cost.quota_unit,
                    target=f"batch:{len(target_urls)}",
                )
                remaining_after_batch: list[str] = []
                for u in target_urls:
                    if u in ok_map:
                        raw_item = ok_map[u]
                        # Post-fetch SSRF redirect recheck (identical to single fetch)
                        if raw_item.url and raw_item.url != u and not template.allow_private:
                            try:
                                check_fetch_url(
                                    raw_item.url,
                                    allow_private=False,
                                    dns_timeout=self.config.dns_timeout_seconds,
                                )
                            except InputError as exc:
                                msg = f"{candidate.id}: redirected to disallowed host ({exc})"
                                responses[u] = FetchResponse(
                                    ok=False,
                                    provider=candidate.id,
                                    mode=mode,
                                    latency_ms=call_ms,
                                    cost=CostInfo(per_url_cost, batch_cost.currency, batch_cost.estimated),
                                    attempts=[
                                        AttemptRecord(
                                            provider=candidate.id,
                                            outcome=f"error:{ErrorKind.POLICY_REJECTED.value}",
                                            mode=mode,
                                            error=msg,
                                        )
                                    ],
                                    error=msg,
                                    exit_code=ExitCode.ALL_FAILED,
                                )
                                continue
                        if not template.raw:
                            challenge = detect_antibot_challenge(
                                raw_item.title,
                                raw_item.content,
                                raw_item.url or u,
                            )
                            if challenge:
                                msg = f"{candidate.id} fetch: {challenge}"
                                if is_pin:
                                    responses[u] = FetchResponse(
                                        ok=False,
                                        provider=candidate.id,
                                        mode=mode,
                                        latency_ms=call_ms,
                                        cost=CostInfo(per_url_cost, batch_cost.currency, batch_cost.estimated),
                                        attempts=[
                                            AttemptRecord(
                                                provider=candidate.id,
                                                outcome=f"error:{ErrorKind.POLICY_REJECTED.value}",
                                                mode=mode,
                                                error=msg,
                                            )
                                        ],
                                        error=msg,
                                        exit_code=ExitCode.ALL_FAILED,
                                    )
                                else:
                                    warnings.append(f"{msg}; trying next provider for {u}")
                                    failed_providers.setdefault(u, set()).add(candidate.id)
                                    remaining_after_batch.append(u)
                                continue
                        self.store.put_cached_fetch(
                            url=u,
                            provider=candidate.id,
                            title=raw_item.title,
                            content=raw_item.content,
                            original_length=len(raw_item.content),
                            ttl_seconds=self.config.fetch_cache_ttl_seconds,
                            cache_key=_fetch_cache_key(u, template.provider_opts),
                            meta=raw_item.meta,
                        )
                        responses[u] = FetchResponse(
                            ok=True,
                            provider=candidate.id,
                            mode=mode,
                            latency_ms=call_ms,
                            cached=False,
                            cost=CostInfo(per_url_cost, batch_cost.currency, batch_cost.estimated),
                            attempts=[AttemptRecord(provider=candidate.id, outcome="ok:batch", mode=mode, latency_ms=call_ms)],
                            result=raw_item,
                            exit_code=ExitCode.OK,
                        )
                    elif is_pin:
                        responses[u] = FetchResponse(
                            ok=False,
                            provider=candidate.id,
                            mode=mode,
                            latency_ms=call_ms,
                            cost=CostInfo(0.0, batch_cost.currency, True),
                            attempts=[AttemptRecord(provider=candidate.id, outcome="error:upstream_error", mode=mode, error=err_map.get(u, "failed"))],
                            error=err_map.get(u, "extraction failed"),
                            exit_code=ExitCode.ALL_FAILED,
                        )
                    else:
                        failed_providers.setdefault(u, set()).add(candidate.id)
                        remaining_after_batch.append(u)
                return remaining_after_batch, None
            except ProviderError as exc:
                call_ms = int((time.monotonic() - call_start) * 1000)
                self.store.record_usage(
                    provider=candidate.id,
                    op="fetch_batch",
                    mode=mode,
                    ok=False,
                    latency_ms=call_ms,
                    cost_amount=0.0,
                    cost_currency=batch_cost.currency,
                    quota_units=0.0,
                    quota_unit=batch_cost.quota_unit,
                    target=f"batch:{len(target_urls)}",
                )
                if exc.fallback_eligible:
                    self.store.record_call_outcome(
                        provider=candidate.id,
                        channel=channel,
                        ok=False,
                        threshold=self.config.circuit_breaker_threshold,
                        open_seconds=self.config.circuit_breaker_seconds,
                    )
                for u in target_urls:
                    failed_providers.setdefault(u, set()).add(candidate.id)
                if not exc.fallback_eligible or is_pin:
                    if is_auto and exc.kind in (ErrorKind.AUTH_ERROR, ErrorKind.BALANCE_ERROR):
                        warnings.append(f"{candidate.id}: {exc.kind.value} ({exc.message}); falling back in auto batch fetch")
                        return target_urls, None
                    code = ExitCode.AUTH_OR_BALANCE if not exc.fallback_eligible else ExitCode.ALL_FAILED
                    return (
                        target_urls,
                        (
                            {
                                "ok": False,
                                "batch": True,
                                "count": len(cleaned_urls),
                                "succeeded": len(responses),
                                "failed": len(pending),
                                "error": exc.message,
                                "items": [responses[u].to_dict() for u in cleaned_urls if u in responses],
                            },
                            code,
                        ),
                    )
                warnings.append(f"{candidate.id}: batch fetch failed ({exc.message}); trying next provider")
                return target_urls, None

        single_affinity_pending: list[str] = []
        if len(pending) > 1 and not template.raw:
            # 2a. Search-to-Fetch Affinity in auto mode: batch URLs grouped by their search origin first
            if is_auto and origins_by_norm:
                top_default_id = adapters[0].id if adapters else None
                origin_groups: dict[str, list[str]] = {}
                remaining_for_default_batch: list[str] = []
                for u in pending:
                    u_origins = origins_by_norm.get(_normalize_url(u), [])
                    primary_origin: BaseAdapter | None = None
                    for pid in u_origins:
                        if pid in self.config.disabled_providers:
                            continue
                        a = self.registry.get(pid)
                        if a is None or not a.manifest.supports("fetch"):
                            continue
                        if self.store.is_circuit_open(pid, channel):
                            continue
                        p_allow_paid = self._allow_paid_for(
                            pid,
                            prefer_free=template.prefer_free,
                            no_key=template.no_key,
                        )
                        p_mode, _p_skip, p_cost = self._resolve_mode_and_cost(
                            a,
                            operation="fetch",
                            no_key=template.no_key,
                            prefer_free=template.prefer_free,
                            allow_paid=p_allow_paid,
                            is_auto=True,
                            pages=1,
                        )
                        if p_mode is not None and (p_cost.amount <= 0.0 or (p_allow_paid and not template.prefer_free)):
                            primary_origin = a
                            break
                    if primary_origin is not None and primary_origin.id != top_default_id:
                        origin_groups.setdefault(primary_origin.id, []).append(u)
                    else:
                        remaining_for_default_batch.append(u)

                for origin_pid, grp_urls in origin_groups.items():
                    origin_adapter = self.registry.get(origin_pid)
                    if origin_adapter is not None and origin_adapter.supports_batch_fetch() and len(grp_urls) > 1:
                        leftover, abort_res = _try_batch_on(origin_adapter, grp_urls)
                        if abort_res is not None:
                            return abort_res
                        remaining_for_default_batch.extend(leftover)
                    else:
                        # Non-batch origin (e.g. context7/anysearch) or singleton origin -> handle concurrently in Step 3
                        single_affinity_pending.extend(grp_urls)
                pending = remaining_for_default_batch

            # 2b. Standard batch loop across ordered providers
            for candidate in adapters:
                if len(pending) <= 1 or budget_timer.expired():
                    break
                candidate_allow_paid = self._allow_paid_for(
                    candidate.id,
                    prefer_free=template.prefer_free,
                    no_key=template.no_key,
                )
                if not candidate.supports_batch_fetch():
                    # Preserve priority order: if the top eligible provider doesn't support native batch,
                    # fall through to concurrent single-URL fetch rather than skipping ahead of it.
                    if is_pin:
                        break
                    c_mode, _c_skip, c_cost = self._resolve_mode_and_cost(
                        candidate,
                        operation="fetch",
                        no_key=template.no_key,
                        prefer_free=template.prefer_free,
                        allow_paid=candidate_allow_paid,
                        is_auto=is_auto,
                        pages=len(pending),
                    )
                    if (
                        not self.store.is_circuit_open(candidate.id, channel)
                        and c_mode is not None
                        and (c_cost.amount <= 0.0 or (candidate_allow_paid and not template.prefer_free))
                    ):
                        break
                    continue

                eligible_urls = [u for u in pending if candidate.id not in failed_providers.get(u, ())]
                skipped_urls = [u for u in pending if candidate.id in failed_providers.get(u, ())]
                if len(eligible_urls) <= 1 and not is_pin:
                    continue
                leftover, abort_res = _try_batch_on(candidate, eligible_urls)
                if abort_res is not None:
                    return abort_res
                pending = leftover + skipped_urls
                if is_pin:
                    break

        if single_affinity_pending:
            pending = pending + single_affinity_pending

        # 3. Fetch remaining URLs concurrently (single-URL fallback, --raw, or non-batch providers)
        def _fetch_one_pending(u: str) -> tuple[str, FetchResponse]:
            failed_set = failed_providers.get(u)
            sub_req = FetchRequest(
                url=u,
                provider_opts=dict(template.provider_opts),
                use=template.use,
                chain=list(template.chain) if template.chain else None,
                no_key=template.no_key,
                prefer_free=template.prefer_free,
                direct=template.direct,
                no_cache=template.no_cache,
                allow_private=template.allow_private,
                raw=template.raw,
            )
            excluded = frozenset(failed_set) if (failed_set and not template.use) else None
            return u, self.fetch(sub_req, _exclude_providers=excluded)

        if len(pending) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(pending), 6)) as pool:
                for u, resp_item in pool.map(_fetch_one_pending, pending):
                    responses[u] = resp_item
        else:
            for u in pending:
                _, resp_item = _fetch_one_pending(u)
                responses[u] = resp_item

        ordered = [responses[u] for u in cleaned_urls]
        for r in ordered:
            for w in r.warnings:
                if w not in warnings:
                    warnings.append(w)
        ok_count = sum(1 for r in ordered if r.ok)
        fail_count = len(ordered) - ok_count
        currencies = {r.cost.currency for r in ordered if r.cost.amount > 0}
        out_currency = next(iter(currencies)) if len(currencies) == 1 else "USD"
        total_cost = round(
            sum(
                convert_currency(r.cost.amount, r.cost.currency, out_currency, usd_to_cny=self.config.usd_to_cny)
                for r in ordered
            ),
            6,
        )

        if ok_count > 0:
            exit_code = ExitCode.OK
        elif any(r.exit_code == ExitCode.PAID_DISABLED for r in ordered):
            exit_code = ExitCode.PAID_DISABLED
        elif any(r.exit_code == ExitCode.AUTH_OR_BALANCE for r in ordered):
            exit_code = ExitCode.AUTH_OR_BALANCE
        else:
            exit_code = ExitCode.ALL_FAILED

        payload: dict[str, Any] = {
            "ok": ok_count > 0,
            "batch": True,
            "count": len(ordered),
            "succeeded": ok_count,
            "failed": fail_count,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "cost": CostInfo(total_cost, out_currency, True).to_dict(),
            "items": [r.to_dict() for r in ordered],
        }
        if warnings:
            payload["warnings"] = warnings
        return payload, exit_code

    # ---- vendor-specific op (pinned, never falls back) ----------------
    def execute_op(self, req: OpRequest) -> OpResponse:
        pid = req.provider.strip().lower()
        op_name = req.op.strip().lower()
        adapter = self.registry.get(pid)
        if adapter is None:
            raise InputError(f"Unknown provider '{pid}'")
        if pid in self.config.disabled_providers:
            raise InputError(
                f"Provider '{pid}' is disabled in config.toml (run `searchmux config enable {pid}` to re-enable)",
                exit_code=ExitCode.AUTH_OR_BALANCE,
            )
        if not adapter.manifest.supports_op(op_name):
            available = ", ".join(adapter.manifest.ops) or "(none)"
            raise InputError(f"Provider '{pid}' does not support op '{op_name}' (supported: {available})")

        provider_allow_paid = self._allow_paid_for(pid, prefer_free=req.prefer_free, no_key=req.no_key)
        mode, skip_reason = resolve_auth_mode(adapter, no_key=req.no_key, prefer_free=req.prefer_free, store=self.store)
        if mode is None:
            return OpResponse(
                ok=False,
                provider=pid,
                op=op_name,
                mode=None,
                latency_ms=0,
                cost=CostInfo(0.0, adapter.manifest.pricing.currency, True),
                attempts=[AttemptRecord(provider=pid, outcome=f"skipped:{skip_reason}")],
                error=f"{pid}.{op_name}: cannot run ({skip_reason}; set [keys].{pid} in credentials.toml or run `searchmux config set-key {pid}`)",
                exit_code=ExitCode.AUTH_OR_BALANCE,
            )

        cost = estimate_cost(
            adapter.manifest,
            operation="op",
            op_name=op_name,
            mode=mode,
            store=self.store,
        )
        try:
            check_paid_allowed(
                cost,
                provider=pid,
                allow_paid=provider_allow_paid,
                free_only=req.prefer_free,
            )
        except PaidNotAllowedError as exc:
            return OpResponse(
                ok=False,
                provider=pid,
                op=op_name,
                mode=mode,
                latency_ms=0,
                cost=cost,
                attempts=[AttemptRecord(provider=pid, outcome="skipped:paid_disabled", mode=mode, error=str(exc))],
                error=str(exc),
                exit_code=ExitCode.PAID_DISABLED,
            )

        started = time.monotonic()
        try:
            data, warnings = adapter.execute_op(
                req,
                mode=mode,
                timeout=adapter.manifest.timeouts.op,
                client_factory=self.client_factory,
            )
            ms = int((time.monotonic() - started) * 1000)
            cost = _reconcile_actual_cost(cost, adapter.pop_last_actual_cost())
            self.store.record_usage(
                provider=pid,
                op=f"op:{op_name}",
                mode=mode,
                ok=True,
                latency_ms=ms,
                cost_amount=cost.amount,
                cost_currency=cost.currency,
                estimated=cost.estimated,
                quota_units=cost.quota_units,
                quota_unit=cost.quota_unit,
                target=req.url or op_name,
            )
            return OpResponse(
                ok=True,
                provider=pid,
                op=op_name,
                mode=mode,
                latency_ms=ms,
                cost=cost,
                data=data,
                attempts=[AttemptRecord(provider=pid, outcome="ok", mode=mode, latency_ms=ms)],
                warnings=warnings,
                exit_code=ExitCode.OK,
            )
        except ProviderError as exc:
            ms = int((time.monotonic() - started) * 1000)
            self.store.record_usage(
                provider=pid,
                op=f"op:{op_name}",
                mode=mode,
                ok=False,
                latency_ms=ms,
                cost_amount=0.0,
                cost_currency=cost.currency,
                quota_unit=cost.quota_unit,
                target=req.url or op_name,
            )
            exit_code = ExitCode.AUTH_OR_BALANCE if not exc.fallback_eligible else ExitCode.ALL_FAILED
            return OpResponse(
                ok=False,
                provider=pid,
                op=op_name,
                mode=mode,
                latency_ms=ms,
                cost=CostInfo(0.0, cost.currency, True),
                attempts=[
                    AttemptRecord(
                        provider=pid,
                        outcome=f"error:{exc.kind.value}",
                        mode=mode,
                        latency_ms=ms,
                        status_code=exc.status_code,
                        error=exc.message,
                    )
                ],
                error=exc.message,
                exit_code=exit_code,
            )
