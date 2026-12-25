"""Keenable official HTTP API adapter (/v1/search, /v1/fetch + keyless /public twins)."""

from __future__ import annotations

import concurrent.futures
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
from searchmux.core.security import safe_error_body
from searchmux.providers.base import (
    BaseAdapter,
    clean_fetch_markdown,
    clean_text_snippet,
    clean_raw_payload,
    normalize_published_date,
    parse_json_response,
    parse_opt_value,
    result_container,
)

_RECENCY_TO_DELTA = {
    "day": "1d",
    "week": "7d",
    "month": "30d",
    "year": "1y",
}
_CONTENT_OPTS = frozenset({"prompt", "max_chars", "schema", "links", "images"})
_RETRIEVAL_OPTS = frozenset({"max_age_hours"})
_POLICY_ERROR_CODES = frozenset(
    {
        "target_blocked",
        "private_url_not_allowed",
        "page_not_found",
        "not_stored",
        "target_paywalled",
        "content_not_extracted",
        "target_wrong_page",
        "target_http_error",
    }
)
_RATE_LIMIT_ERROR_CODES = frozenset(
    {
        "fetch_rate_limited",
        "target_rate_limited",
        "public_domain_requires_api_key",
        "rate_limit_per_second",
        "public_rate_limit_per_second",
        "public_rate_limit_hourly",
        "keyless_monthly_budget_exhausted",
    }
)


class KeenableAdapter(BaseAdapter):
    """Official Keenable Search & Fetch REST API with keyed + keyless (/public) support."""

    def classify_http_error(
        self,
        resp: HttpResponse,
        *,
        mode: str,
        operation: str,
    ) -> ProviderError:
        """Distinguish target-page 403/404/422 errors on /v1/fetch from API key auth errors."""
        status = resp.status_code
        request_id = resp.headers.get("x-request-id") or resp.headers.get("request-id")
        code = ""
        err_type = ""
        try:
            body = resp.json()
            if isinstance(body, dict):
                code = str(body.get("code") or "").strip().lower()
                err_type = str(body.get("type") or "").strip().lower()
        except ValueError:
            pass

        if operation == "fetch" and (
            code in _POLICY_ERROR_CODES
            or err_type == "target_error"
            or status in (404, 422)
        ):
            msg = safe_error_body(
                status,
                resp.text,
                sensitive_statuses=self.manifest.safety.sensitive_error_statuses,
                request_id=request_id,
            )
            return ProviderError(
                f"{self.id} {operation}: {msg}",
                kind=ErrorKind.POLICY_REJECTED,
                provider=self.id,
                status_code=status,
                request_id=request_id,
            )

        return super().classify_http_error(resp, mode=mode, operation=operation)

    def _endpoint(self, base_path: str, mode: str) -> str:
        return f"{base_path}/public" if mode == "anonymous" else base_path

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
        if req.limit > self.manifest.limits.max_results:
            warnings.append(f"keenable: limit capped at {self.manifest.limits.max_results}")

        search_mode = req.provider_opts.get("mode") or (
            "realtime" if req.quality.lower() == "fast" else "pro"
        )
        if req.quality.lower() == "deep" and "mode" not in req.provider_opts:
            warnings.append("keenable: --quality=deep uses 'pro' mode (same tier as balanced)")
        payload: dict[str, Any] = {
            "query": req.query.strip(),
            "max_results": limit,
            "mode": search_mode,
        }
        if "snippet_max_length" not in req.provider_opts and req.quality.lower() != "deep":
            payload["snippet_max_length"] = 400 if req.quality.lower() == "fast" else 700
        if req.site:
            payload["site"] = req.site
        if req.recency:
            delta = _RECENCY_TO_DELTA.get(req.recency.lower())
            if delta:
                payload["published_after"] = delta
            else:
                warnings.append(
                    f"keenable: unsupported --recency={req.recency} (expected day/week/month/year)"
                )
        if req.lang:
            warnings.append(f"keenable: --lang={req.lang} is not directly supported")

        for k, v in req.provider_opts.items():
            if k == "mode":
                continue
            parsed = parse_opt_value(v)
            if k == "snippet_max_length" and parsed == 0:
                payload.pop("snippet_max_length", None)
                continue
            payload[k] = parsed

        resp = self.send(
            client_factory,
            "POST",
            self._endpoint("/v1/search", mode),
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
            if isinstance(data.get("warning"), str) and data["warning"].strip():
                warnings.append(f"keenable: {data['warning'].strip()}")
            if isinstance(data.get("warnings"), list):
                for w in data["warnings"]:
                    if isinstance(w, dict) and w.get("message"):
                        warnings.append(f"keenable: {w['message']}")
                    elif isinstance(w, str) and w.strip():
                        warnings.append(f"keenable: {w.strip()}")

        items: list[SearchItem] = []
        for row in rows_raw[:limit]:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            published = row.get("published_at") or row.get("published")
            title = clean_text_snippet(str(row.get("title") or ""))
            items.append(
                SearchItem(
                    provider=self.id,
                    title=title,
                    url=url,
                    snippet=clean_text_snippet(str(row.get("snippet") or ""), title=title),
                    published=normalize_published_date(published),
                    score=None,
                    via=None,
                )
            )
        return items, warnings

    def _build_fetch_payload(
        self,
        urls: list[str],
        provider_opts: dict[str, str],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"urls": list(urls)}
        content_cfg: dict[str, Any] = {}
        retrieval_cfg: dict[str, Any] = {}

        for k, v in provider_opts.items():
            parsed = parse_opt_value(v)
            if k == "content" and isinstance(parsed, dict):
                content_cfg.update(parsed)
            elif k == "retrieval" and isinstance(parsed, dict):
                retrieval_cfg.update(parsed)
            elif k in _CONTENT_OPTS:
                content_cfg[k] = parsed
            elif k in _RETRIEVAL_OPTS:
                retrieval_cfg[k] = parsed
            else:
                payload[k] = parsed

        if content_cfg:
            payload["content"] = content_cfg
        if retrieval_cfg:
            payload["retrieval"] = retrieval_cfg
        return payload

    def _classify_item_error(self, err: dict[str, Any]) -> ProviderError:
        code = str(err.get("code") or "").strip().lower()
        status = err.get("status") if isinstance(err.get("status"), int) else None
        msg = str(err.get("message") or err.get("error") or code or "extraction failed")[:300]

        if status == 429 or code in _RATE_LIMIT_ERROR_CODES:
            kind = ErrorKind.RATE_LIMIT
        elif status == 504 or code == "target_timeout":
            kind = ErrorKind.TIMEOUT
        elif status in (500, 502, 503) or code in (
            "fetcher_unavailable",
            "fetch_mode_unavailable",
            "target_unreachable",
        ):
            kind = ErrorKind.SERVER_ERROR
        elif status == 400 or code in ("invalid_parameter", "zdr_prompt_unsupported"):
            kind = ErrorKind.BAD_REQUEST
        elif status in (403, 404, 422) or code in _POLICY_ERROR_CODES:
            kind = ErrorKind.POLICY_REJECTED
        else:
            kind = ErrorKind.UPSTREAM_ERROR

        detail = f"{code}: {msg}" if code and code not in msg.lower() else msg
        return ProviderError(
            f"keenable fetch: {detail}",
            kind=kind,
            provider=self.id,
            status_code=status,
        )

    def _row_to_fetch_item(self, row: dict[str, Any], requested_url: str) -> FetchItem:
        final_url = str(row.get("url") or requested_url).strip() or requested_url
        title = str(row.get("title") or "")
        text = clean_fetch_markdown(str(row.get("content") or ""))

        meta: dict[str, Any] = {}
        if row.get("structured") is not None:
            meta["structured"] = row["structured"]
        if row.get("links"):
            meta["links"] = row["links"]
        if row.get("images"):
            meta["images"] = row["images"]
        if row.get("answer_error"):
            meta["answer_error"] = row["answer_error"]
        if row.get("truncated") is True:
            meta["truncated"] = True
            if row.get("total_chars") is not None:
                meta["total_chars"] = row["total_chars"]

        if not text.strip() and "structured" not in meta:
            raise ProviderError(
                "keenable fetch: empty content returned",
                kind=ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
            )

        return FetchItem(
            provider=self.id,
            url=final_url,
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
        payload = self._build_fetch_payload([req.url], req.provider_opts)
        resp = self.send(
            client_factory,
            "POST",
            self._endpoint("/v1/fetch", mode),
            mode=mode,
            operation="fetch",
            timeout=timeout,
            direct=req.direct,
            json_body=payload,
        )
        data = parse_json_response(resp, provider=self.id)
        rows = result_container(data, "results", provider=self.id)
        if not rows or not isinstance(rows[0], dict):
            raise ProviderError(
                "keenable fetch: no results returned",
                kind=ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
            )
        first = rows[0]
        if isinstance(first.get("error"), dict):
            raise self._classify_item_error(first["error"])
        if first.get("status") not in (None, "ok"):
            raise ProviderError(
                f"keenable fetch: status={first.get('status')}",
                kind=ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
            )
        if req.raw:
            self._last_raw = clean_raw_payload(first)
        item = self._row_to_fetch_item(first, req.url)
        fetch_warnings: list[str] = []
        if item.meta and item.meta.get("truncated"):
            total = item.meta.get("total_chars")
            detail = f"{len(item.content)}/{total}" if total is not None else f"{len(item.content)}"
            fetch_warnings.append(
                f"keenable fetch: content truncated at {detail} chars (see result.meta.truncated)"
            )
        return item, fetch_warnings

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
        # Keyed /v1/fetch allows up to 20 URLs/call; keyless /v1/fetch/public allows up to 10 URLs/call
        max_chunk = 10 if mode == "anonymous" else 20
        endpoint = self._endpoint("/v1/fetch", mode)
        chunks = [urls[i : i + max_chunk] for i in range(0, len(urls), max_chunk)]

        def _fetch_chunk(chunk: list[str]) -> tuple[dict[str, FetchItem], dict[str, str]]:
            payload = self._build_fetch_payload(chunk, req_template.provider_opts)
            resp = self.send(
                client_factory,
                "POST",
                endpoint,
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

            for idx, req_url in enumerate(chunk):
                if idx >= len(rows) or not isinstance(rows[idx], dict):
                    chunk_fail[req_url] = "no content returned"
                    continue
                row = rows[idx]
                if isinstance(row.get("error"), dict):
                    err = row["error"]
                    code = str(err.get("code") or "").strip()
                    msg = str(err.get("message") or err.get("error") or "extraction failed").strip()
                    chunk_fail[req_url] = f"{code}: {msg}" if code and code not in msg else msg
                    continue
                if row.get("status") not in (None, "ok"):
                    chunk_fail[req_url] = f"status={row.get('status')}"
                    continue
                try:
                    chunk_ok[req_url] = self._row_to_fetch_item(row, req_url)
                except ProviderError as exc:
                    chunk_fail[req_url] = exc.message
            return chunk_ok, chunk_fail

        succeeded: dict[str, FetchItem] = {}
        failed: dict[str, str] = {}
        warnings: list[str] = []

        if len(chunks) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(chunks), 4)) as pool:
                for c_ok, c_fail in pool.map(_fetch_chunk, chunks):
                    succeeded.update(c_ok)
                    failed.update(c_fail)
        elif chunks:
            c_ok, c_fail = _fetch_chunk(chunks[0])
            succeeded.update(c_ok)
            failed.update(c_fail)

        for req_url, item in succeeded.items():
            if item.meta and item.meta.get("truncated"):
                total = item.meta.get("total_chars")
                detail = f"{len(item.content)}/{total}" if total is not None else f"{len(item.content)}"
                warnings.append(
                    f"keenable fetch ({req_url}): content truncated at {detail} chars (see result.meta.truncated)"
                )

        return succeeded, failed, warnings
