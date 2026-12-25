"""Exa official API adapter (/search, /contents, /answer)."""

from __future__ import annotations

import concurrent.futures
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
    clean_fetch_markdown,
    clean_raw_payload,
    clean_text_snippet,
    normalize_published_date,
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

    def _capture_actual_cost(self, data: Any) -> None:
        if not isinstance(data, dict):
            return
        cd = data.get("costDollars")
        if isinstance(cd, dict):
            total = cd.get("total")
            if isinstance(total, (int, float)) and total >= 0:
                self._last_actual_cost = (round(float(total), 6), "USD")
        elif isinstance(cd, (int, float)) and cd >= 0:
            self._last_actual_cost = (round(float(cd), 6), "USD")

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

        hl_chars = {"fast": 400, "balanced": 700, "deep": 1600}.get(req.quality.lower(), 700)
        contents: dict[str, Any] = {"highlights": {"maxCharacters": hl_chars}}

        payload: dict[str, Any] = {
            "query": req.query.strip(),
            "type": search_type,
            "numResults": limit,
            "contents": contents,
        }
        if req.site:
            domains = [d.strip() for d in req.site.split(",") if d.strip()]
            if domains:
                payload["includeDomains"] = domains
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
        self._capture_actual_cost(data)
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
            if data.get("context"):
                meta["context"] = data["context"]
            if data.get("costDollars") is not None:
                meta["cost_dollars"] = data["costDollars"]
            self._last_meta = meta or None

        items: list[SearchItem] = []
        for row in rows_raw[:limit]:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            highlights = row.get("highlights")
            full_text = str(row.get("text") or "").strip()
            snippet = ""
            content_out: str | None = None
            if isinstance(highlights, list) and highlights:
                snippet = " ... ".join(str(h).strip() for h in highlights if h)
                if full_text:
                    content_out = full_text
            elif row.get("summary"):
                snippet = str(row["summary"])
                if full_text:
                    content_out = full_text
            elif full_text:
                snippet = full_text

            score_raw = row.get("score")
            published = row.get("publishedDate") or row.get("published")
            title = clean_text_snippet(str(row.get("title") or ""))
            items.append(
                SearchItem(
                    provider=self.id,
                    title=title,
                    url=url,
                    snippet=clean_text_snippet(snippet, title=title),
                    published=normalize_published_date(published),
                    score=float(score_raw) if isinstance(score_raw, (int, float)) else None,
                    via=None,
                    content=content_out,
                )
            )
        return items, warnings

    def _row_to_fetch_item(self, row: dict[str, Any], requested_url: str) -> FetchItem:
        title = str(row.get("title") or "")
        text = clean_fetch_markdown(str(row.get("text") or ""))
        highlights = row.get("highlights")
        summary = row.get("summary")
        if not text.strip():
            if isinstance(summary, str) and summary.strip():
                text = summary.strip()
            elif isinstance(highlights, list) and highlights:
                text = "\n\n".join(str(h).strip() for h in highlights if h)
        if not text.strip():
            raise ProviderError("exa fetch: empty content returned", kind=ErrorKind.UPSTREAM_ERROR, provider=self.id)

        meta: dict[str, Any] = {}
        if summary and str(summary).strip() != text.strip():
            meta["summary"] = summary
        if isinstance(highlights, list) and highlights and row.get("text"):
            meta["highlights"] = highlights
        if row.get("subpages"):
            meta["subpages"] = row["subpages"]
        if row.get("extras"):
            meta["extras"] = row["extras"]
        if row.get("author"):
            meta["author"] = row["author"]
        if row.get("publishedDate"):
            meta["published_date"] = row["publishedDate"]

        return FetchItem(
            provider=self.id,
            url=str(row.get("url") or row.get("id") or requested_url),
            title=title,
            content=text,
            meta=meta or None,
        )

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
        self._capture_actual_cost(data)
        rows = result_container(data, "results", provider=self.id)
        if not rows:
            statuses = data.get("statuses") or []
            st0 = statuses[0] if statuses and isinstance(statuses[0], dict) else {}
            err_obj = st0.get("error")
            reason = str(err_obj or "no contents returned") if st0 else "no results"
            err_http = err_obj.get("httpStatusCode") if isinstance(err_obj, dict) else st0.get("httpStatusCode")
            err_tag = str(err_obj.get("tag") or "").upper() if isinstance(err_obj, dict) else ""
            is_target_reject = (
                err_http in (403, 404, 410, 422, 451)
                or err_tag in ("SOURCE_NOT_AVAILABLE", "CRAWL_NOT_FOUND", "CRAWL_FORBIDDEN", "CRAWL_BLOCKED")
            )
            raise ProviderError(
                f"exa fetch: {reason}",
                kind=ErrorKind.POLICY_REJECTED if is_target_reject else ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
                status_code=err_http if isinstance(err_http, int) else None,
            )
        first = rows[0] if isinstance(rows[0], dict) else {}
        if req.raw:
            self._last_raw = clean_raw_payload(first)
        return self._row_to_fetch_item(first, req.url), []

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
        max_chunk = 25
        chunks = [urls[i : i + max_chunk] for i in range(0, len(urls), max_chunk)]

        def _fetch_chunk(chunk: list[str]) -> tuple[dict[str, FetchItem], dict[str, str], float | None]:
            payload: dict[str, Any] = {
                "urls": list(chunk),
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
            chunk_cost: float | None = None
            if isinstance(data, dict):
                cd = data.get("costDollars")
                if isinstance(cd, dict) and isinstance(cd.get("total"), (int, float)):
                    chunk_cost = float(cd["total"])
                elif isinstance(cd, (int, float)):
                    chunk_cost = float(cd)
            rows = result_container(data, "results", provider=self.id)
            chunk_ok: dict[str, FetchItem] = {}
            chunk_fail: dict[str, str] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                req_key = str(row.get("id") or row.get("url") or "").strip()
                if not req_key:
                    continue
                try:
                    chunk_ok[req_key] = self._row_to_fetch_item(row, req_key)
                except ProviderError as exc:
                    chunk_fail[req_key] = exc.message
            for st in (data.get("statuses") or []):
                if isinstance(st, dict) and st.get("status") != "success":
                    f_url = str(st.get("id") or "").strip()
                    if f_url and f_url not in chunk_ok:
                        chunk_fail[f_url] = str(st.get("error") or f"HTTP {st.get('httpStatusCode', 'error')}")
            for u in chunk:
                if u not in chunk_ok and u not in chunk_fail:
                    chunk_fail[u] = "no content returned"
            return chunk_ok, chunk_fail, chunk_cost

        succeeded: dict[str, FetchItem] = {}
        failed: dict[str, str] = {}
        total_actual = 0.0
        saw_actual = False
        if len(chunks) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(chunks), 4)) as pool:
                for c_ok, c_fail, c_cost in pool.map(_fetch_chunk, chunks):
                    succeeded.update(c_ok)
                    failed.update(c_fail)
                    if c_cost is not None:
                        total_actual += c_cost
                        saw_actual = True
        elif chunks:
            c_ok, c_fail, c_cost = _fetch_chunk(chunks[0])
            succeeded.update(c_ok)
            failed.update(c_fail)
            if c_cost is not None:
                total_actual += c_cost
                saw_actual = True
        if saw_actual:
            self._last_actual_cost = (round(total_actual, 6), "USD")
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
            parsed_resp = parse_json_response(resp, provider=self.id)
            self._capture_actual_cost(parsed_resp)
            return parsed_resp, []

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
            parsed_resp = parse_json_response(resp, provider=self.id)
            self._capture_actual_cost(parsed_resp)
            return parsed_resp, []

        return super().execute_op(req, mode=mode, timeout=timeout, client_factory=client_factory)
