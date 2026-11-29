"""Tavily official API adapter (/search, /extract, /map) with keyless support."""

from __future__ import annotations

from typing import Any

from searchmux.core.http import HttpClientFactory
from searchmux.core.models import (
    ErrorKind,
    FetchItem,
    FetchRequest,
    OpRequest,
    ProviderError,
    SearchItem,
    SearchRequest,
)
from searchmux.providers.base import (
    BaseAdapter,
    clean_raw_payload,
    parse_json_response,
    parse_opt_value,
    result_container,
)

_QUALITY_TO_DEPTH = {
    "fast": "fast",
    "balanced": "basic",
    "deep": "advanced",
}
_VALID_RECENCY = frozenset({"day", "week", "month", "year"})


class TavilyAdapter(BaseAdapter):
    """Official Tavily Search, Extract, and Map API."""

    def search(
        self,
        req: SearchRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[list[SearchItem], list[str]]:
        warnings: list[str] = []
        limit = max(1, min(req.limit, self.manifest.limits.max_results))
        depth = _QUALITY_TO_DEPTH.get(req.quality.lower(), "basic")

        payload: dict[str, Any] = {
            "query": req.query.strip(),
            "max_results": limit,
            "search_depth": depth,
            "include_raw_content": False,
            "include_images": False,
        }
        if req.site:
            payload["include_domains"] = [req.site]
        if req.recency:
            rec = req.recency.lower()
            if rec in _VALID_RECENCY:
                payload["time_range"] = rec
            else:
                warnings.append(f"tavily: unsupported --recency={req.recency} (expected day/week/month/year)")
        if req.lang:
            warnings.append(f"tavily: --lang={req.lang} is not directly supported")

        for k, v in req.provider_opts.items():
            payload[k] = parse_opt_value(v)

        resp = self.send(
            client_factory,
            "POST",
            "/search",
            mode=mode,
            operation="search",
            timeout=timeout,
            direct=req.direct,
            json_body=payload,
        )
        data = parse_json_response(resp, provider=self.id)
        rows_raw = result_container(data, "results", provider=self.id)
        if req.raw:
            raw_obj = dict(data) if isinstance(data, dict) else {"results": rows_raw[:limit]}
            raw_obj["results"] = rows_raw[:limit]
            self._last_raw = clean_raw_payload(raw_obj)
        if isinstance(data, dict) and data.get("answer"):
            self._last_meta = {"answer": data["answer"]}

        items: list[SearchItem] = []
        for row in rows_raw[:limit]:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            score_raw = row.get("score")
            published = row.get("published_date") or row.get("published")
            items.append(
                SearchItem(
                    provider=self.id,
                    title=str(row.get("title") or ""),
                    url=url,
                    snippet=str(row.get("content") or row.get("snippet") or ""),
                    published=str(published) if published else None,
                    score=float(score_raw) if isinstance(score_raw, (int, float)) else None,
                    via=None,
                )
            )
        return items, warnings

    def fetch(
        self,
        req: FetchRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[FetchItem, list[str]]:
        payload: dict[str, Any] = {
            "urls": [req.url],
            "include_images": False,
        }
        for k, v in req.provider_opts.items():
            payload[k] = parse_opt_value(v)

        resp = self.send(
            client_factory,
            "POST",
            "/extract",
            mode=mode,
            operation="fetch",
            timeout=timeout,
            direct=req.direct,
            json_body=payload,
        )
        data = parse_json_response(resp, provider=self.id)
        rows = result_container(data, "results", provider=self.id)
        if not rows:
            failed = data.get("failed_results") or data.get("failed_urls") or []
            reason = str(failed[0].get("error", "extraction failed")) if failed and isinstance(failed[0], dict) else "no results"
            raise ProviderError(
                f"tavily fetch: {reason}",
                kind=ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
            )
        first = rows[0] if isinstance(rows[0], dict) else {}
        if req.raw:
            self._last_raw = clean_raw_payload(first)
        title = str(first.get("title") or "")
        text = str(first.get("raw_content") or first.get("content") or "")
        if not text.strip():
            raise ProviderError(
                "tavily fetch: empty content returned",
                kind=ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
            )
        return (
            FetchItem(
                provider=self.id,
                url=str(first.get("url") or req.url),
                title=title,
                content=text,
            ),
            [],
        )

    def supports_batch_fetch(self) -> bool:
        return True

    def fetch_batch(
        self,
        urls: list[str],
        req_template: FetchRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[dict[str, FetchItem], dict[str, str], list[str]]:
        payload: dict[str, Any] = {
            "urls": list(urls),
            "include_images": False,
        }
        for k, v in req_template.provider_opts.items():
            payload[k] = parse_opt_value(v)
        resp = self.send(
            client_factory,
            "POST",
            "/extract",
            mode=mode,
            operation="fetch",
            timeout=timeout,
            direct=req_template.direct,
            json_body=payload,
        )
        data = parse_json_response(resp, provider=self.id)
        rows = result_container(data, "results", provider=self.id)
        succeeded: dict[str, FetchItem] = {}
        failed: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            r_url = str(row.get("url") or "").strip()
            text = str(row.get("raw_content") or row.get("content") or "")
            if not r_url or not text.strip():
                continue
            succeeded[r_url] = FetchItem(
                provider=self.id,
                url=r_url,
                title=str(row.get("title") or ""),
                content=text,
            )
        for fail in (data.get("failed_results") or data.get("failed_urls") or []):
            if isinstance(fail, dict):
                f_url = str(fail.get("url") or "").strip()
                if f_url:
                    failed[f_url] = str(fail.get("error") or "extraction failed")
        for u in urls:
            if u not in succeeded and u not in failed:
                failed[u] = "no content returned"
        return succeeded, failed, []

    def execute_op(
        self,
        req: OpRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[Any, list[str]]:
        if req.op not in ("map", "crawl"):
            return super().execute_op(req, mode=mode, timeout=timeout, client_factory=client_factory)
        if mode != "keyed":
            raise ProviderError(
                f"tavily.{req.op} requires an API key in credentials.toml ([keys].tavily); keyless only covers search/extract",
                kind=ErrorKind.AUTH_ERROR,
                provider=self.id,
            )
        target_url = req.url or str(req.params.get("url") or "").strip()
        if not target_url:
            raise ProviderError(
                f"tavily.{req.op} requires -o url=https://...",
                kind=ErrorKind.BAD_REQUEST,
                provider=self.id,
            )
        payload: dict[str, Any] = {"url": target_url}
        for k, v in req.params.items():
            if k == "url":
                continue
            payload[k] = parse_opt_value(v)
        resp = self.send(
            client_factory,
            "POST",
            f"/{req.op}",
            mode=mode,
            operation=f"op:{req.op}",
            timeout=timeout,
            direct=req.direct,
            json_body=payload,
        )
        return parse_json_response(resp, provider=self.id), []
