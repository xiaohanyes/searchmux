"""Tavily official API adapter (/search, /extract, /map, /crawl, /research) with keyless support."""

from __future__ import annotations

import concurrent.futures
from typing import Any
from urllib.parse import quote, urlsplit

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
    detect_antibot_challenge,
    normalize_published_date,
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


def _clean_tavily_text(text: str) -> str:
    """Strip harmless extractor artifacts (zero-width spaces, HTML entities/markers) without truncating content."""
    if not text:
        return ""
    return clean_text_snippet(text)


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
            domains = [d.strip() for d in req.site.split(",") if d.strip()]
            if domains:
                payload["include_domains"] = domains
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
        if isinstance(data, dict):
            meta: dict[str, Any] = {}
            if data.get("answer"):
                meta["answer"] = data["answer"]
            if data.get("follow_up_questions"):
                meta["follow_up_questions"] = data["follow_up_questions"]
            if data.get("auto_parameters"):
                meta["auto_parameters"] = data["auto_parameters"]
            if data.get("usage"):
                meta["usage"] = data["usage"]
            self._last_meta = meta or None

        items: list[SearchItem] = []
        for row in rows_raw[:limit]:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            score_raw = row.get("score")
            published = row.get("published_date") or row.get("published")
            raw_content = row.get("raw_content")
            content_out = (
                _clean_tavily_text(raw_content)
                if isinstance(raw_content, str) and raw_content.strip()
                else None
            )
            items.append(
                SearchItem(
                    provider=self.id,
                    title=_clean_tavily_text(str(row.get("title") or "")),
                    url=url,
                    snippet=_clean_tavily_text(str(row.get("content") or row.get("snippet") or "")),
                    published=normalize_published_date(published),
                    score=float(score_raw) if isinstance(score_raw, (int, float)) else None,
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
        text = clean_fetch_markdown(str(first.get("raw_content") or first.get("content") or ""))
        if not text.strip():
            raise ProviderError(
                "tavily fetch: empty content returned",
                kind=ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
            )
        final_url = str(first.get("url") or req.url)
        if not req.raw:
            challenge = detect_antibot_challenge(title, text, final_url)
            if challenge:
                raise ProviderError(
                    f"tavily fetch: {challenge}",
                    kind=ErrorKind.POLICY_REJECTED,
                    provider=self.id,
                )
        return (
            FetchItem(
                provider=self.id,
                url=final_url,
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
        # Official Tavily /extract limit is 20 URLs per request
        max_chunk = 20
        chunks = [urls[i : i + max_chunk] for i in range(0, len(urls), max_chunk)]

        def _fetch_chunk(chunk: list[str]) -> tuple[dict[str, FetchItem], dict[str, str]]:
            payload: dict[str, Any] = {
                "urls": list(chunk),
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
            chunk_ok: dict[str, FetchItem] = {}
            chunk_fail: dict[str, str] = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                r_url = str(row.get("url") or "").strip()
                text = clean_fetch_markdown(str(row.get("raw_content") or row.get("content") or ""))
                title = str(row.get("title") or "")
                if not r_url or not text.strip():
                    continue
                if not req_template.raw:
                    challenge = detect_antibot_challenge(title, text, r_url)
                    if challenge:
                        chunk_fail[r_url] = challenge
                        continue
                chunk_ok[r_url] = FetchItem(
                    provider=self.id,
                    url=r_url,
                    title=title,
                    content=text,
                )
            for fail in (data.get("failed_results") or data.get("failed_urls") or []):
                if isinstance(fail, dict):
                    f_url = str(fail.get("url") or "").strip()
                    if f_url:
                        chunk_fail[f_url] = str(fail.get("error") or "extraction failed")
            for u in chunk:
                if u not in chunk_ok and u not in chunk_fail:
                    chunk_fail[u] = "no content returned"
            return chunk_ok, chunk_fail

        succeeded: dict[str, FetchItem] = {}
        failed: dict[str, str] = {}
        if len(chunks) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(chunks), 4)) as pool:
                for c_ok, c_fail in pool.map(_fetch_chunk, chunks):
                    succeeded.update(c_ok)
                    failed.update(c_fail)
        elif chunks:
            c_ok, c_fail = _fetch_chunk(chunks[0])
            succeeded.update(c_ok)
            failed.update(c_fail)
        return succeeded, failed, []

    def execute_op(
        self,
        req: OpRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[Any, list[str]]:
        if req.op in ("map", "crawl"):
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
            payload: dict[str, Any] = {"url": target_url, "allow_external": False}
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
            data = parse_json_response(resp, provider=self.id)
            op_warnings: list[str] = []
            if payload.get("allow_external") is False and isinstance(data, dict) and isinstance(data.get("results"), list):
                base_host = (urlsplit(target_url).hostname or "").lower()
                if base_host:
                    def _same_domain(candidate_url: str) -> bool:
                        h = (urlsplit(candidate_url).hostname or "").lower()
                        return h == base_host or h.endswith(f".{base_host}")

                    kept_results: list[Any] = []
                    dropped = 0
                    for entry in data["results"]:
                        entry_url = (
                            entry
                            if isinstance(entry, str)
                            else str(entry.get("url") or "")
                            if isinstance(entry, dict)
                            else ""
                        )
                        if entry_url and not _same_domain(entry_url):
                            dropped += 1
                            continue
                        kept_results.append(entry)
                    if dropped:
                        data = dict(data)
                        data["results"] = kept_results
                        op_warnings.append(
                            f"tavily.{req.op}: filtered {dropped} external-domain result(s) (pass -o allow_external=true to keep)"
                        )
            return data, op_warnings

        if req.op == "research":
            if mode != "keyed":
                raise ProviderError(
                    "tavily.research requires an API key in credentials.toml ([keys].tavily); keyless only covers search/extract",
                    kind=ErrorKind.AUTH_ERROR,
                    provider=self.id,
                )
            topic = str(req.params.get("input") or req.params.get("query") or "").strip()
            if not topic:
                raise ProviderError(
                    'tavily.research requires -o input="..." (or -o query="...")',
                    kind=ErrorKind.BAD_REQUEST,
                    provider=self.id,
                )
            payload = {"input": topic, "stream": False}
            for k, v in req.params.items():
                if k in ("input", "query"):
                    continue
                payload[k] = parse_opt_value(v)
            resp = self.send(
                client_factory,
                "POST",
                "/research",
                mode=mode,
                operation="op:research",
                timeout=timeout,
                direct=req.direct,
                json_body=payload,
            )
            return parse_json_response(resp, provider=self.id), []

        if req.op == "research-status":
            if mode != "keyed":
                raise ProviderError(
                    "tavily.research-status requires an API key in credentials.toml ([keys].tavily)",
                    kind=ErrorKind.AUTH_ERROR,
                    provider=self.id,
                )
            request_id = str(req.params.get("request_id") or req.params.get("id") or "").strip()
            if not request_id:
                raise ProviderError(
                    "tavily.research-status requires -o request_id=<id>",
                    kind=ErrorKind.BAD_REQUEST,
                    provider=self.id,
                )
            query_params: dict[str, Any] = {}
            for k, v in req.params.items():
                if k in ("request_id", "id"):
                    continue
                query_params[k] = str(v)
            resp = self.send(
                client_factory,
                "GET",
                f"/research/{quote(request_id, safe='')}",
                mode=mode,
                operation="op:research-status",
                timeout=timeout,
                direct=req.direct,
                params=query_params or None,
            )
            return parse_json_response(resp, provider=self.id), []

        return super().execute_op(req, mode=mode, timeout=timeout, client_factory=client_factory)
