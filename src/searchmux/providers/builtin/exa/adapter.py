"""Exa official API adapter (/search, /contents, /answer)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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

_QUALITY_TO_TYPE = {
    "fast": "lite",
    "balanced": "auto",
    "deep": "deep",
}
_RECENCY_DAYS = {
    "day": 1,
    "week": 7,
    "month": 30,
    "year": 365,
}


class ExaAdapter(BaseAdapter):
    """Official Exa Search, Contents, and Answer API."""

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
        search_type = req.provider_opts.get("type") or _QUALITY_TO_TYPE.get(req.quality.lower(), "auto")

        contents: dict[str, Any] = {"highlights": True}

        payload: dict[str, Any] = {
            "query": req.query.strip(),
            "type": search_type,
            "numResults": limit,
            "contents": contents,
        }
        if req.site:
            payload["includeDomains"] = [req.site]
        if req.recency:
            days = _RECENCY_DAYS.get(req.recency.lower())
            if days:
                since = datetime.now(timezone.utc) - timedelta(days=days)
                payload["startPublishedDate"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
            else:
                warnings.append(f"exa: unsupported --recency={req.recency} (expected day/week/month/year)")
        if req.lang:
            warnings.append(f"exa: --lang={req.lang} is not directly mapped")

        for k, v in req.provider_opts.items():
            if k == "type":
                continue
            parsed = parse_opt_value(v)
            if k == "contents" and isinstance(parsed, dict):
                payload["contents"].update(parsed)
            else:
                payload[k] = parsed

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
        if isinstance(data, dict):
            meta: dict[str, Any] = {}
            if data.get("output") is not None:
                meta["output"] = data["output"]
            if data.get("autopromptString"):
                meta["autoprompt"] = data["autopromptString"]
            self._last_meta = meta or None

        items: list[SearchItem] = []
        for row in rows_raw[:limit]:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            highlights = row.get("highlights")
            snippet = ""
            if isinstance(highlights, list) and highlights:
                snippet = " ... ".join(str(h).strip() for h in highlights if h)
            elif row.get("summary"):
                snippet = str(row["summary"])
            elif row.get("text"):
                snippet = str(row["text"])[:300]

            score_raw = row.get("score")
            published = row.get("publishedDate") or row.get("published")
            items.append(
                SearchItem(
                    provider=self.id,
                    title=str(row.get("title") or ""),
                    url=url,
                    snippet=snippet,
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
            "text": True,
        }
        for k, v in req.provider_opts.items():
            payload[k] = parse_opt_value(v)

        resp = self.send(
            client_factory,
            "POST",
            "/contents",
            mode=mode,
            operation="fetch",
            timeout=timeout,
            direct=req.direct,
            json_body=payload,
        )
        data = parse_json_response(resp, provider=self.id)
        rows = result_container(data, "results", provider=self.id)
        if not rows:
            statuses = data.get("statuses") or []
            reason = str(statuses[0].get("error", "no contents returned")) if statuses and isinstance(statuses[0], dict) else "no results"
            raise ProviderError(f"exa fetch: {reason}", kind=ErrorKind.UPSTREAM_ERROR, provider=self.id)
        first = rows[0] if isinstance(rows[0], dict) else {}
        if req.raw:
            self._last_raw = clean_raw_payload(first)
        title = str(first.get("title") or "")
        text = str(first.get("text") or "")
        if not text.strip():
            raise ProviderError("exa fetch: empty content returned", kind=ErrorKind.UPSTREAM_ERROR, provider=self.id)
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
            "text": True,
        }
        for k, v in req_template.provider_opts.items():
            payload[k] = parse_opt_value(v)
        resp = self.send(
            client_factory,
            "POST",
            "/contents",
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
            req_key = str(row.get("id") or row.get("url") or "").strip()
            final_url = str(row.get("url") or row.get("id") or "").strip()
            text = str(row.get("text") or "")
            if not req_key or not text.strip():
                continue
            succeeded[req_key] = FetchItem(
                provider=self.id,
                url=final_url,
                title=str(row.get("title") or ""),
                content=text,
            )
        for st in (data.get("statuses") or []):
            if isinstance(st, dict) and st.get("status") != "success":
                f_url = str(st.get("id") or "").strip()
                if f_url and f_url not in succeeded:
                    failed[f_url] = str(st.get("error") or f"HTTP {st.get('httpStatusCode', 'error')}")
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
        if req.op == "answer":
            query = str(req.params.get("query") or "").strip()
            if not query:
                raise ProviderError('exa.answer requires -o query="..."', kind=ErrorKind.BAD_REQUEST, provider=self.id)
            payload: dict[str, Any] = {"query": query}
            for k, v in req.params.items():
                if k != "query":
                    payload[k] = parse_opt_value(v)
            resp = self.send(
                client_factory,
                "POST",
                "/answer",
                mode=mode,
                operation="op:answer",
                timeout=timeout,
                direct=req.direct,
                json_body=payload,
            )
            return parse_json_response(resp, provider=self.id), []

        if req.op == "similar":
            target_url = req.url or str(req.params.get("url") or "").strip()
            if not target_url:
                raise ProviderError("exa.similar requires -o url=https://...", kind=ErrorKind.BAD_REQUEST, provider=self.id)
            payload = {"url": target_url}
            for k, v in req.params.items():
                if k == "url":
                    continue
                payload[k] = parse_opt_value(v)
            resp = self.send(
                client_factory,
                "POST",
                "/findSimilar",
                mode=mode,
                operation="op:similar",
                timeout=timeout,
                direct=req.direct,
                json_body=payload,
            )
            return parse_json_response(resp, provider=self.id), []

        return super().execute_op(req, mode=mode, timeout=timeout, client_factory=client_factory)
