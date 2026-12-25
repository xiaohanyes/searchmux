"""Tencent Cloud Yuanbao Search (元宝搜索 / wsa) adapter via direct REST POST /SearchPro."""

from __future__ import annotations

from datetime import timedelta, timezone
import json
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from searchmux.core.http import HttpClientFactory
from searchmux.core.models import (
    ErrorKind,
    ProviderError,
    SearchItem,
    SearchRequest,
)
from searchmux.providers.base import (
    BaseAdapter,
    clean_raw_payload,
    clean_text_snippet,
    normalize_published_date,
    parse_json_response,
    parse_opt_value,
)

_CST = timezone(timedelta(hours=8))

ALLOWED_CNT = (10, 20, 30, 40, 50)
PAGE_CONTAINER_KEYS = ("Pages", "pages", "Results", "results", "Data", "data")
_RECENCY_MAP = {
    "day": "d1",
    "week": "d7",
    "month": "m1",
    "year": "y1",
}
_TRACKING_PARAMS = frozenset(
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


def _cnt_bucket(limit: int) -> int:
    for bucket in ALLOWED_CNT:
        if limit <= bucket:
            return bucket
    return ALLOWED_CNT[-1]


def _canonical_dedup_key(url: str) -> str:
    """Normalize URL for deduplication by stripping marketing/tracking params and fragments."""
    raw = url.strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.lower()
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path.rstrip("/") or "/"
    kept_params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_PARAMS)
    ]
    kept_params.sort()
    query = urlencode(kept_params, doseq=True)
    return urlunsplit((scheme, netloc, path, query, ""))


def _classify_api_error(payload: dict[str, Any], *, provider: str, status: int | None = None) -> ProviderError:
    err = payload.get("Error") or payload.get("error")
    text = json.dumps(err if err is not None else payload, ensure_ascii=False)[:260]
    low = text.lower()
    if status in (401, 403) or any(k in low for k in ("unauthorizedoperation", "authfailure", "unauthorized")):
        return ProviderError(f"{provider}: unauthorized ({text})", kind=ErrorKind.AUTH_ERROR, provider=provider, status_code=status)
    if "resourceunavailable" in low or "arrears" in low or status == 402:
        return ProviderError(f"{provider}: account unavailable/arrears ({text})", kind=ErrorKind.BALANCE_ERROR, provider=provider, status_code=status)
    if "invalidparameter" in low or status == 400:
        return ProviderError(f"{provider}: invalid parameters ({text})", kind=ErrorKind.BAD_REQUEST, provider=provider, status_code=status)
    if "requestlimitexceeded" in low or status == 429:
        return ProviderError(f"{provider}: rate limited ({text})", kind=ErrorKind.RATE_LIMIT, provider=provider, status_code=status)
    return ProviderError(f"{provider}: API error ({text})", kind=ErrorKind.UPSTREAM_ERROR, provider=provider, status_code=status)


def _extract_pages(payload: dict[str, Any], provider: str) -> list[dict[str, Any]]:
    raw: Any = None
    found_key: str | None = None
    for key in PAGE_CONTAINER_KEYS:
        if key in payload:
            found_key = key
            raw = payload[key]
            break
    if found_key is None:
        raise ProviderError(f"{provider}: malformed response (missing Pages container)", kind=ErrorKind.MALFORMED_RESPONSE, provider=provider)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise ProviderError(f"{provider}: malformed response (Pages string is not valid JSON)", kind=ErrorKind.MALFORMED_RESPONSE, provider=provider) from exc
    if not isinstance(raw, list):
        raise ProviderError(
            f"{provider}: malformed response ({found_key} is {'null' if raw is None else type(raw).__name__}, expected list)",
            kind=ErrorKind.MALFORMED_RESPONSE,
            provider=provider,
        )
    pages: list[dict[str, Any]] = []
    for entry in raw:
        if isinstance(entry, dict):
            pages.append(entry)
        elif isinstance(entry, str):
            try:
                decoded = json.loads(entry)
                if isinstance(decoded, dict):
                    pages.append(decoded)
            except ValueError:
                continue
    return pages


class YuanbaoAdapter(BaseAdapter):
    """Tencent Yuanbao Search (wsa) via direct 1-RTT REST POST /SearchPro."""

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

        limit = max(1, min(req.limit, self.manifest.limits.max_results))
        edition = req.provider_opts.get("edition", "standard").strip().lower()
        body: dict[str, Any] = {
            "Query": query,
        }
        if edition != "express":
            # Standard edition (¥0.02/call after 2,000/mo free) supports integer Cnt (10/20/30/40/50), Mode, and Industry
            body["Cnt"] = _cnt_bucket(limit)
        if req.site:
            body["Site"] = req.site
        if req.recency:
            mapped = _RECENCY_MAP.get(req.recency.lower(), req.recency)
            body["Freshness"] = mapped
        if req.lang:
            warnings.append(f"yuanbao: --lang={req.lang} is not directly supported")
        if edition != "express" and "Mode" not in req.provider_opts:
            if req.quality == "fast":
                body["Mode"] = 0
                warnings.append("yuanbao: --quality=fast sets Mode=0 (natural web); use -o Mode=0|1|2 for explicit source control")
            elif req.quality == "deep":
                body["Mode"] = 2
                warnings.append("yuanbao: --quality=deep sets Mode=2 (mixed web+vertical); use -o Mode=0|1|2 for explicit source control")

        for k, v in req.provider_opts.items():
            if k.lower() == "edition":
                continue
            if edition == "express" and k in ("Cnt", "Mode", "Industry", "Deeplinks"):
                warnings.append(f"yuanbao: express edition ignores {k}")
                continue
            body[k] = parse_opt_value(v)

        resp = self.send(
            client_factory,
            "POST",
            "/SearchPro",
            mode=mode,
            operation="search",
            timeout=timeout,
            direct=req.direct,
            json_body=body,
        )
        data = parse_json_response(resp, provider=self.id)
        if not isinstance(data, dict):
            raise ProviderError(
                f"{self.id}: malformed response (expected JSON object)",
                kind=ErrorKind.MALFORMED_RESPONSE,
                provider=self.id,
            )
        payload = data["Response"] if isinstance(data.get("Response"), dict) else data
        if payload.get("Error") or payload.get("error"):
            raise _classify_api_error(payload, provider=self.id, status=resp.status_code)

        pages = _extract_pages(payload, self.id)
        meta: dict[str, Any] = {}
        if payload.get("Version"):
            meta["version"] = payload["Version"]
        if payload.get("Msg") and str(payload["Msg"]).strip().lower() not in ("ok", "success"):
            meta["msg"] = payload["Msg"]
        self._last_meta = meta or None

        need_content = bool(body.get("NeedContent"))
        seen_urls: set[str] = set()
        kept_pages: list[dict[str, Any]] = []
        items: list[SearchItem] = []
        for page in pages:
            url = str(page.get("url") or "").strip()
            if not url:
                continue
            dedup_key = _canonical_dedup_key(url)
            if dedup_key in seen_urls:
                continue
            seen_urls.add(dedup_key)
            kept_pages.append(page)

            title = str(page.get("title") or "")
            passage = str(page.get("passage") or "").strip()
            content_txt = str(page.get("content") or "").strip()
            content_out: str | None = None
            if need_content and content_txt:
                snippet_out = clean_text_snippet(passage or content_txt, title=title)
                if (
                    passage
                    and len(content_txt) > len(passage)
                    and " ".join(content_txt.split()) != " ".join(passage.split())
                ):
                    content_out = clean_text_snippet(content_txt, title=title)
            else:
                # Prefer concise `passage` over multi-KB `content` to prevent context bloat,
                # falling back to truncated `content` only when `passage` is empty or ultra-short.
                raw_snip = passage if len(passage) >= 80 or len(passage) >= len(content_txt) else content_txt
                cap = 0 if req.quality.lower() == "deep" else (400 if req.quality.lower() == "fast" else 700)
                snippet_out = clean_text_snippet(raw_snip, title=title, max_chars=cap)
            score_raw = page.get("score")
            items.append(
                SearchItem(
                    provider=self.id,
                    title=clean_text_snippet(title),
                    url=url,
                    snippet=snippet_out,
                    published=normalize_published_date(page.get("date"), default_tz=_CST),
                    score=float(score_raw) if isinstance(score_raw, (int, float)) else None,
                    via=None,
                    content=content_out,
                )
            )

        if req.raw:
            self._last_raw = clean_raw_payload({"pages": kept_pages[:limit]})
        # Return all deduplicated pages (router applies noise demotion, domain diversity, and [:limit])
        return items, warnings
