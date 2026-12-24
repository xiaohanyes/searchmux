"""Context7 v3 Official Docs provider adapter (GET /api/v3/search, GET /api/v3/fetch)."""

from __future__ import annotations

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
)


def _format_code_snippet(row: dict[str, Any]) -> tuple[str, str, str, str | None]:
    """Convert a Context7 v3 `codeSnippets` entry into (title, url, markdown_body, published)."""
    title = str(row.get("codeTitle") or row.get("pageTitle") or row.get("title") or "")
    url = str(row.get("codeId") or row.get("url") or row.get("source") or "")
    desc = str(row.get("codeDescription") or "").strip()
    parts: list[str] = [desc] if desc else []
    for block in row.get("codeList") or []:
        if not isinstance(block, dict):
            continue
        code = str(block.get("code") or "").strip()
        if not code:
            continue
        lang = str(block.get("language") or row.get("codeLanguage") or "").strip()
        parts.append(f"```{lang}\n{code}\n```")
    body = "\n\n".join(parts)
    published = normalize_published_date(row.get("generationDate"))
    return title, url, body, published


def _format_info_snippet(row: dict[str, Any]) -> tuple[str, str, str, str | None]:
    """Convert a Context7 v3 `infoSnippets` entry into (title, url, markdown_body, published)."""
    title = str(row.get("breadcrumb") or row.get("title") or row.get("libraryId") or "")
    url = str(row.get("pageId") or row.get("url") or row.get("source") or "")
    body = str(row.get("content") or row.get("text") or "").strip()
    return title, url, body, None


class Context7Adapter(BaseAdapter):
    """Official Context7 v3 docs search & question-focused webpage fetch (corpus='docs')."""

    def classify_http_error(
        self,
        resp: HttpResponse,
        *,
        mode: str,
        operation: str,
    ) -> ProviderError:
        # Per Context7 v3/fetch docs: 404 = no_relevant_content, 422 = unsafe_content
        if operation == "fetch" and resp.status_code in (404, 422):
            return ProviderError(
                f"context7 fetch: HTTP {resp.status_code} ({resp.text[:200]})",
                kind=ErrorKind.POLICY_REJECTED,
                provider=self.id,
                status_code=resp.status_code,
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
        limit = max(1, min(req.limit, self.manifest.limits.max_results))

        # Build query params (supports up to 4 comma-separated library hints via --provider-opt library=a,b)
        params: dict[str, Any] = {
            "query": req.query.strip(),
            "type": "json",
        }
        if lib_opt := req.provider_opts.get("library"):
            libs = [x.strip() for x in lib_opt.split(",") if x.strip()][:4]
            params["library"] = libs if len(libs) > 1 else libs[0]
        if ver_opt := req.provider_opts.get("version"):
            params["version"] = ver_opt.strip()
        lang = req.provider_opts.get("language") or req.lang
        if lang:
            params["language"] = lang.strip()
        for k, v in req.provider_opts.items():
            if k in ("library", "version", "language"):
                continue
            params[k] = str(v).strip()

        resp = self.send(
            client_factory,
            "GET",
            "/api/v3/search",
            mode=mode,
            operation="search",
            timeout=timeout,
            direct=req.direct,
            params=params,
        )

        # Handle plain-text fallback gracefully
        ctype = (resp.headers.get("content-type") or "").lower()
        if "json" not in ctype and not resp.text.lstrip().startswith(("{", "[")):
            text = resp.text.strip()
            if not text:
                return [], warnings
            if req.raw:
                self._last_raw = clean_raw_payload({"text": text})
            return (
                [
                    SearchItem(
                        provider=self.id,
                        title=req.provider_opts.get("library") or "Context7 Documentation",
                        url=str(resp.url),
                        snippet=text,
                    )
                ],
                warnings,
            )

        data = parse_json_response(resp, provider=self.id)

        # Primary live Context7 v3 JSON format: {"codeSnippets": [...], "infoSnippets": [...]}
        if isinstance(data, dict) and ("codeSnippets" in data or "infoSnippets" in data):
            code_list = data.get("codeSnippets") or []
            info_list = data.get("infoSnippets") or []
            if not isinstance(code_list, list) or not isinstance(info_list, list):
                raise ProviderError(
                    "context7: malformed response (codeSnippets/infoSnippets must be lists)",
                    kind=ErrorKind.MALFORMED_RESPONSE,
                    provider=self.id,
                )
            ranked: list[tuple[int, int, str, dict[str, Any]]] = []
            seq = 0
            for entry in code_list:
                if isinstance(entry, dict):
                    r_val = entry.get("rank")
                    rank_num = int(r_val) if isinstance(r_val, (int, float)) else 999
                    ranked.append((rank_num, seq, "code", entry))
                    seq += 1
            for entry in info_list:
                if isinstance(entry, dict):
                    r_val = entry.get("rank")
                    rank_num = int(r_val) if isinstance(r_val, (int, float)) else 999
                    ranked.append((rank_num, seq, "info", entry))
                    seq += 1
            ranked.sort(key=lambda t: (t[0], t[1]))
            top_ranked = ranked[:limit]

            if req.raw:
                self._last_raw = clean_raw_payload(
                    {
                        "codeSnippets": [e for _, _, kind, e in top_ranked if kind == "code"],
                        "infoSnippets": [e for _, _, kind, e in top_ranked if kind == "info"],
                    }
                )

            items: list[SearchItem] = []
            for _rank_num, _seq, kind, entry in top_ranked:
                title, url, body, published = (
                    _format_code_snippet(entry) if kind == "code" else _format_info_snippet(entry)
                )
                if not url and not body:
                    continue
                snippet = body if body else title
                items.append(
                    SearchItem(
                        provider=self.id,
                        title=title,
                        url=url,
                        snippet=snippet,
                        published=published,
                        score=None,
                        via=None,
                    )
                )
            return items, warnings

        # Fallback generic JSON list shapes (results/snippets/chunks/data)
        rows_raw: list[Any] | None = None
        if isinstance(data, list):
            rows_raw = data
        elif isinstance(data, dict):
            for key in ("results", "snippets", "chunks", "data"):
                if key in data:
                    val = data[key]
                    if val is None or not isinstance(val, list):
                        raise ProviderError(
                            f"context7: malformed response ('{key}' is not a list)",
                            kind=ErrorKind.MALFORMED_RESPONSE,
                            provider=self.id,
                        )
                    rows_raw = val
                    break
        if rows_raw is None:
            raise ProviderError(
                "context7: malformed response (missing codeSnippets/infoSnippets/results container)",
                kind=ErrorKind.MALFORMED_RESPONSE,
                provider=self.id,
            )
        if req.raw:
            self._last_raw = clean_raw_payload({"results": rows_raw[:limit]})

        items = []
        for row in rows_raw[:limit]:
            if not isinstance(row, dict):
                continue
            body = str(row.get("content") or row.get("snippet") or row.get("text") or "")
            title = str(row.get("title") or row.get("library") or row.get("libraryId") or "")
            url = str(row.get("url") or row.get("source") or row.get("sourceUrl") or "")
            if not url and not body:
                continue
            snippet = body if body else title
            score_raw = row.get("score")
            items.append(
                SearchItem(
                    provider=self.id,
                    title=title,
                    url=url,
                    snippet=snippet,
                    published=None,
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
        params: dict[str, Any] = {
            "url": req.url,
            "type": "json",
        }
        q = req.provider_opts.get("query") or req.provider_opts.get("question")
        if q:
            params["query"] = q
        if tok := req.provider_opts.get("tokens"):
            try:
                tok_int = max(100, min(10000, int(tok)))
                params["tokens"] = tok_int
            except ValueError:
                pass
        if off := req.provider_opts.get("offset"):
            if off.isdigit():
                params["offset"] = int(off)
        for k, v in req.provider_opts.items():
            if k in ("query", "question", "tokens", "offset"):
                continue
            params[k] = str(v).strip()

        resp = self.send(
            client_factory,
            "GET",
            "/api/v3/fetch",
            mode=mode,
            operation="fetch",
            timeout=timeout,
            direct=req.direct,
            params=params,
        )

        ctype = (resp.headers.get("content-type") or "").lower()
        if "json" not in ctype and not resp.text.lstrip().startswith("{"):
            text = resp.text.strip()
            if not text:
                raise ProviderError("context7 fetch: empty content", kind=ErrorKind.UPSTREAM_ERROR, provider=self.id)
            if req.raw:
                self._last_raw = clean_raw_payload({"text": text})
            return FetchItem(provider=self.id, url=req.url, title="", content=text), []

        data = parse_json_response(resp, provider=self.id)
        if not isinstance(data, dict):
            raise ProviderError("context7 fetch: malformed response", kind=ErrorKind.MALFORMED_RESPONSE, provider=self.id)
        if req.raw:
            self._last_raw = clean_raw_payload(data)

        # Live Context7 v3/fetch returns `highlights: [{text}]` (also support `sections`)
        blocks = data.get("highlights") if isinstance(data.get("highlights"), list) else data.get("sections")
        if isinstance(blocks, list):
            text = "\n\n".join(
                str(sec.get("text") or "").strip()
                for sec in blocks
                if isinstance(sec, dict) and str(sec.get("text") or "").strip()
            )
        else:
            text = str(data.get("content") or data.get("text") or "").strip()
        if not text:
            raise ProviderError("context7 fetch: no extractable highlights returned", kind=ErrorKind.UPSTREAM_ERROR, provider=self.id)

        meta: dict[str, Any] = {}
        if data.get("nextOffset") is not None:
            meta["next_offset"] = data["nextOffset"]
        if data.get("totalTokens") is not None:
            meta["total_tokens"] = data["totalTokens"]
        if data.get("hasMore") is not None:
            meta["has_more"] = bool(data["hasMore"])

        return (
            FetchItem(
                provider=self.id,
                url=str(data.get("url") or req.url),
                title=str(data.get("title") or ""),
                content=text,
                meta=meta or None,
            ),
            [],
        )
