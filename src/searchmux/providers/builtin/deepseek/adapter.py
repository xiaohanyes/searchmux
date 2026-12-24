"""DeepSeek Search & Fetch official API adapter (/v1/tools/search, /v1/tools/fetch)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from searchmux.core.http import HttpClientFactory, HttpResponse
from searchmux.core.models import (
    ErrorKind,
    FetchItem,
    FetchRequest,
    ProviderError,
    SearchItem,
    SearchRequest,
)
from searchmux.providers.base import (
    BaseAdapter,
    clean_raw_payload,
    normalize_published_date,
    parse_json_response,
    parse_opt_value,
    result_container,
)

_RECENCY_DAYS = {
    "day": 1,
    "week": 7,
    "month": 30,
    "year": 365,
}


class DeepSeekAdapter(BaseAdapter):
    """Official DeepSeek Search & Fetch API."""

    def _endpoint(self, path: str) -> str:
        return f"{self.manifest.base_url}{path}"

    def classify_http_error(
        self,
        resp: HttpResponse,
        *,
        mode: str,
        operation: str,
    ) -> ProviderError:
        # Per DeepSeek official docs, fetch 403 = target rejected by security policy,
        # 404 = nothing retrievable, 408 = body read timeout, 413 = body too large.
        # None of these are credential errors.
        if operation == "fetch" and resp.status_code in (403, 404):
            return ProviderError(
                f"deepseek fetch: HTTP {resp.status_code} ({resp.text[:200]})",
                kind=ErrorKind.POLICY_REJECTED,
                provider=self.id,
                status_code=resp.status_code,
            )
        if resp.status_code == 408:
            return ProviderError(
                f"deepseek {operation}: HTTP 408 read timeout",
                kind=ErrorKind.TIMEOUT,
                provider=self.id,
                status_code=408,
            )
        if resp.status_code == 413:
            return ProviderError(
                f"deepseek {operation}: HTTP 413 body too large",
                kind=ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
                status_code=413,
            )
        return super().classify_http_error(resp, mode=mode, operation=operation)

    def search(
        self,
        req: SearchRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[list[SearchItem], list[str]]:
        warnings: list[str] = []
        query = req.query.strip()
        if req.site:
            query = f"site:{req.site} {query}"
        if req.lang:
            query = f"lang:{req.lang} {query}"
        if req.recency:
            days = _RECENCY_DAYS.get(req.recency.lower())
            if days:
                since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
                query = f"after:{since} {query}"
            else:
                warnings.append(f"deepseek: unsupported --recency={req.recency} (expected day/week/month/year)")

        quality = req.quality.lower()
        if quality == "fast":
            warnings.append("deepseek: --quality=fast has no distinct tier; using standard search")

        count = max(1, min(req.limit, self.manifest.limits.max_results))
        if "need_content" in req.provider_opts:
            need_content = bool(parse_opt_value(req.provider_opts["need_content"]))
        else:
            # DeepSeek /v1/tools/search is flat-rate even with need_content=true; enable automatically on --quality deep
            need_content = quality == "deep"
        payload: dict[str, Any] = {
            "query": query,
            "count": count,
            "need_content": need_content,
        }
        for k, v in req.provider_opts.items():
            if k == "need_content":
                continue
            payload[k] = parse_opt_value(v)

        resp = self.send(
            client_factory,
            "POST",
            self._endpoint("/v1/tools/search"),
            mode=mode,
            operation="search",
            timeout=timeout,
            direct=req.direct,
            json_body=payload,
        )
        data = parse_json_response(resp, provider=self.id)
        rows_raw = result_container(data, "results", provider=self.id)
        if req.raw:
            self._last_raw = clean_raw_payload({"results": rows_raw[:count]})

        items: list[SearchItem] = []
        for row in rows_raw[:count]:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            score_val = row.get("rerank_score")
            # DeepSeek provides a rich LLM-oriented `summary` alongside short UI `snippet`
            best_snippet = str(row.get("summary") or row.get("snippet") or "")
            raw_content = row.get("content")
            content_out = str(raw_content) if isinstance(raw_content, str) and raw_content.strip() else None
            items.append(
                SearchItem(
                    provider=self.id,
                    title=str(row.get("title") or ""),
                    url=url,
                    snippet=best_snippet,
                    published=normalize_published_date(row.get("date")),
                    score=float(score_val) if isinstance(score_val, (int, float)) else None,
                    via=None,
                    content=content_out,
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
        resp = self.send(
            client_factory,
            "POST",
            self._endpoint("/v1/tools/fetch"),
            mode=mode,
            operation="fetch",
            timeout=timeout,
            direct=req.direct,
            json_body={"url": req.url},
        )
        data = parse_json_response(resp, provider=self.id)
        if not isinstance(data, dict):
            raise ProviderError(
                "deepseek fetch: malformed response (expected JSON object)",
                kind=ErrorKind.MALFORMED_RESPONSE,
                provider=self.id,
            )
        if req.raw:
            self._last_raw = clean_raw_payload(data)
        title = str(data.get("title") or "")
        text = str(data.get("content") or "")
        if not text.strip():
            raise ProviderError(
                "deepseek fetch: empty content returned",
                kind=ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
            )
        return (
            FetchItem(
                provider=self.id,
                url=str(data.get("url") or req.url),
                title=title,
                content=text,
            ),
            [],
        )
