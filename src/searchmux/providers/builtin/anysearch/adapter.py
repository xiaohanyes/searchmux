"""AnySearch official API adapter (/v1/search, /v1/extract, /v1/domains, /v1/sub-domains)."""

from __future__ import annotations

import re
from typing import Any

from searchmux.core.http import HttpClientFactory, HttpResponse
from searchmux.core.models import (
    ErrorKind,
    FetchItem,
    FetchRequest,
    OpRequest,
    ProviderError,
    SearchItem,
    SearchRequest,
)
from searchmux.core.security import safe_error_body
from searchmux.providers.base import (
    BaseAdapter,
    clean_fetch_markdown,
    clean_raw_payload,
    clean_text_snippet,
    normalize_published_date,
    parse_json_response,
    parse_opt_value,
    result_container,
    sanitize_search_url,
)


_TRAILING_DATE_RE = re.compile(r"\s+date:\s*[^\n]+$", re.IGNORECASE)


def _is_redundant_content(snippet: str, raw_content: str) -> bool:
    """Return True when AnySearch `content` merely echoes `snippet` (optionally with a trailing `date: ...`)."""
    s_norm = " ".join(snippet.split())
    c_norm = " ".join(raw_content.split())
    if not s_norm or not c_norm:
        return True
    if c_norm == s_norm:
        return True
    c_stripped = _TRAILING_DATE_RE.sub("", c_norm).strip()
    return c_stripped == s_norm


class AnySearchAdapter(BaseAdapter):
    """Official AnySearch API with strict HTTP 402 credential-body suppression."""

    def classify_http_error(
        self,
        resp: HttpResponse,
        *,
        mode: str,
        operation: str,
    ) -> ProviderError:
        """Treat target-page 404/422 extraction failures on /v1/extract as POLICY_REJECTED."""
        if operation == "fetch" and resp.status_code in (404, 422):
            request_id = resp.headers.get("x-request-id") or resp.headers.get("request-id")
            msg = safe_error_body(
                resp.status_code,
                resp.text,
                sensitive_statuses=self.manifest.safety.sensitive_error_statuses,
                request_id=request_id,
            )
            return ProviderError(
                f"{self.id} {operation}: {msg}",
                kind=ErrorKind.POLICY_REJECTED,
                provider=self.id,
                status_code=resp.status_code,
                request_id=request_id,
            )
        return super().classify_http_error(resp, mode=mode, operation=operation)

    def _check_api_code(
        self,
        data: Any,
        operation: str,
        *,
        mode: str = "keyed",
        request_id: str | None = None,
    ) -> None:
        if not isinstance(data, dict):
            raise ProviderError(
                f"anysearch {operation}: malformed response (expected JSON object)",
                kind=ErrorKind.MALFORMED_RESPONSE,
                provider=self.id,
            )
        raw_code = data.get("code")
        code: int | Any = raw_code
        if isinstance(raw_code, str) and raw_code.isdigit():
            code = int(raw_code)
        if code is not None and code != 0:
            if code == 402:
                # Never echo body fields on 402 (may contain auto-generated credentials)
                msg = safe_error_body(402, "", sensitive_statuses=(402,), request_id=request_id)
                raise ProviderError(
                    f"anysearch {operation}: {msg}",
                    kind=ErrorKind.BALANCE_ERROR,
                    provider=self.id,
                    status_code=402,
                    request_id=request_id,
                )
            msg = str(data.get("message") or data.get("msg") or "unknown error")[:200]
            if code == 401 or (code == 403 and mode == "keyed"):
                kind = ErrorKind.AUTH_ERROR
            elif code == 400:
                kind = ErrorKind.BAD_REQUEST
            elif code == 429:
                kind = ErrorKind.RATE_LIMIT
            elif isinstance(code, int) and 500 <= code < 600:
                kind = ErrorKind.SERVER_ERROR
            else:
                kind = ErrorKind.UPSTREAM_ERROR
            raise ProviderError(
                f"anysearch {operation}: API code {code} ({msg})",
                kind=kind,
                provider=self.id,
                status_code=code if isinstance(code, int) else None,
                request_id=request_id,
            )

    def search(
        self,
        req: SearchRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[list[SearchItem], list[str]]:
        warnings: list[str] = []
        query = f"site:{req.site} {req.query.strip()}" if req.site else req.query.strip()
        limit = max(1, min(req.limit, self.manifest.limits.max_results))
        if req.limit > self.manifest.limits.max_results:
            warnings.append(f"anysearch: limit capped at {self.manifest.limits.max_results}")
        if req.quality != "balanced":
            warnings.append(f"anysearch: --quality={req.quality} is not supported; using standard search")
        if req.recency:
            warnings.append(f"anysearch: --recency={req.recency} is not directly supported by /v1/search")

        payload: dict[str, Any] = {
            "query": query,
            "max_results": limit,
        }
        if req.region:
            payload["zone"] = "cn" if req.region.lower() == "cn" else "intl"
        if req.lang:
            payload["language"] = req.lang

        if "queries" in req.provider_opts:
            raise ProviderError(
                "anysearch search: upstream /v1/search requires a single 'query' string and does not support 'queries' arrays",
                kind=ErrorKind.BAD_REQUEST,
                provider=self.id,
            )
        for k, v in req.provider_opts.items():
            if k == "sub_domain" and "tag" not in req.provider_opts:
                mapped_tag = parse_opt_value(v)
                payload["tag"] = mapped_tag
                warnings.append(
                    f"anysearch: mapped -o sub_domain={mapped_tag} to tag={mapped_tag} (prefer -o tag=<sub_domain>)"
                )
                continue
            payload[k] = parse_opt_value(v)

        resp = self.send(
            client_factory,
            "POST",
            "/v1/search",
            mode=mode,
            operation="search",
            timeout=timeout,
            direct=req.direct,
            json_body=payload,
        )
        data = parse_json_response(resp, provider=self.id)
        req_id = resp.headers.get("x-request-id") or resp.headers.get("request-id")
        self._check_api_code(data, "search", mode=mode, request_id=req_id)
        rows_raw = result_container(data, "data.results", provider=self.id)
        if req.raw:
            self._last_raw = clean_raw_payload({"results": rows_raw[:limit]})
        inner_data = data.get("data") if isinstance(data, dict) else None
        if isinstance(inner_data, dict) and isinstance(inner_data.get("metadata"), dict) and inner_data["metadata"]:
            self._last_meta = inner_data["metadata"]

        items: list[SearchItem] = []
        filtered_redirects = 0
        for row in rows_raw:
            if not isinstance(row, dict):
                continue
            raw_url = str(row.get("url") or "").strip()
            if not raw_url:
                continue
            url, was_redirect = sanitize_search_url(raw_url)
            if not url:
                if was_redirect:
                    filtered_redirects += 1
                continue
            snippet = str(row.get("snippet") or row.get("summary") or "")
            raw_content = str(row.get("content") or "").strip()
            content_out: str | None = None
            if not snippet and raw_content:
                snippet = raw_content
            elif raw_content and not _is_redundant_content(snippet, raw_content):
                content_out = raw_content
            score_raw = row.get("score")
            via_raw = row.get("source") or row.get("engine") or row.get("via")
            published_raw = row.get("published_at") or row.get("published")
            items.append(
                SearchItem(
                    provider=self.id,
                    title=clean_text_snippet(str(row.get("title") or "")),
                    url=url,
                    snippet=clean_text_snippet(snippet, title=str(row.get("title") or "")),
                    published=normalize_published_date(published_raw),
                    score=float(score_raw) if isinstance(score_raw, (int, float)) else None,
                    via=str(via_raw) if via_raw else None,
                    content=content_out,
                )
            )
            if len(items) >= limit:
                break
        if filtered_redirects:
            warnings.append(f"anysearch: filtered {filtered_redirects} unresolvable redirect URL(s)")
        return items, warnings

    def fetch(
        self,
        req: FetchRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[FetchItem, list[str]]:
        payload: dict[str, Any] = {"url": req.url}
        for k, v in req.provider_opts.items():
            payload[k] = parse_opt_value(v)
        resp = self.send(
            client_factory,
            "POST",
            "/v1/extract",
            mode=mode,
            operation="fetch",
            timeout=timeout,
            direct=req.direct,
            json_body=payload,
        )
        data = parse_json_response(resp, provider=self.id)
        req_id = resp.headers.get("x-request-id") or resp.headers.get("request-id")
        self._check_api_code(data, "fetch", mode=mode, request_id=req_id)
        inner = data.get("data")
        if not isinstance(inner, dict):
            raise ProviderError(
                "anysearch fetch: malformed response (missing data object)",
                kind=ErrorKind.MALFORMED_RESPONSE,
                provider=self.id,
            )
        if req.raw:
            self._last_raw = clean_raw_payload(inner)
        title = str(inner.get("title") or "")
        text = clean_fetch_markdown(str(inner.get("content") or ""))
        if not text.strip():
            raise ProviderError(
                "anysearch fetch: empty content returned",
                kind=ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
            )
        fetch_warnings: list[str] = []
        meta: dict[str, Any] = {}
        is_truncated = bool(inner.get("truncated")) or text.rstrip().endswith("(content truncated)")
        if is_truncated:
            meta["truncated"] = True
            fetch_warnings.append(
                f"anysearch fetch: content truncated at {len(text)} chars (see result.meta.truncated)"
            )
        return (
            FetchItem(
                provider=self.id,
                url=str(inner.get("url") or req.url),
                title=title,
                content=text,
                meta=meta or None,
            ),
            fetch_warnings,
        )

    def execute_op(
        self,
        req: OpRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[Any, list[str]]:
        if req.op == "domains":
            resp = self.send(
                client_factory,
                "GET",
                "/v1/domains",
                mode=mode,
                operation="op:domains",
                timeout=timeout,
                direct=req.direct,
            )
            data = parse_json_response(resp, provider=self.id)
            req_id = resp.headers.get("x-request-id") or resp.headers.get("request-id")
            self._check_api_code(data, "op:domains", mode=mode, request_id=req_id)
            return data.get("data", data), []

        if req.op != "sub-domains":
            return super().execute_op(req, mode=mode, timeout=timeout, client_factory=client_factory)

        params: dict[str, Any] = {}
        for k, v in req.params.items():
            if k == "domain":
                parsed = parse_opt_value(v)
                if isinstance(parsed, (list, tuple)):
                    domains = [str(item).strip() for item in parsed if str(item).strip()]
                else:
                    domains = [part.strip() for part in str(parsed).split(",") if part.strip()]
                if domains:
                    params[k] = domains if len(domains) > 1 else domains[0]
            else:
                params[k] = str(v)

        resp = self.send(
            client_factory,
            "GET",
            "/v1/sub-domains",
            mode=mode,
            operation="op:sub-domains",
            timeout=timeout,
            direct=req.direct,
            params=params or None,
        )
        data = parse_json_response(resp, provider=self.id)
        req_id = resp.headers.get("x-request-id") or resp.headers.get("request-id")
        self._check_api_code(data, "op:sub-domains", mode=mode, request_id=req_id)
        return data.get("data", data), []
