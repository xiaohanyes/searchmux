"""AnySearch official API adapter (/v1/search, /v1/extract, /v1/domains, /v1/sub-domains)."""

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
from searchmux.core.security import safe_error_body
from searchmux.providers.base import (
    BaseAdapter,
    clean_raw_payload,
    parse_json_response,
    parse_opt_value,
    result_container,
)


class AnySearchAdapter(BaseAdapter):
    """Official AnySearch API with strict HTTP 402 credential-body suppression."""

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

        for k, v in req.provider_opts.items():
            payload[k] = parse_opt_value(v)
        if isinstance(payload.get("queries"), list) and payload["queries"]:
            payload.pop("query", None)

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
        for row in rows_raw[:limit]:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            if not url:
                continue
            snippet = str(row.get("snippet") or row.get("summary") or "")
            raw_content = str(row.get("content") or "").strip()
            content_out: str | None = None
            if not snippet and raw_content:
                snippet = raw_content
            elif raw_content and raw_content != snippet.strip():
                content_out = raw_content
            score_raw = row.get("score")
            via_raw = row.get("source") or row.get("engine") or row.get("via")
            published_raw = row.get("published_at") or row.get("published")
            items.append(
                SearchItem(
                    provider=self.id,
                    title=str(row.get("title") or ""),
                    url=url,
                    snippet=snippet,
                    published=str(published_raw) if published_raw else None,
                    score=float(score_raw) if isinstance(score_raw, (int, float)) else None,
                    via=str(via_raw) if via_raw else None,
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
        text = str(inner.get("content") or "")
        if not text.strip():
            raise ProviderError(
                "anysearch fetch: empty content returned",
                kind=ErrorKind.UPSTREAM_ERROR,
                provider=self.id,
            )
        return (
            FetchItem(
                provider=self.id,
                url=str(inner.get("url") or req.url),
                title=title,
                content=text,
            ),
            [],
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
