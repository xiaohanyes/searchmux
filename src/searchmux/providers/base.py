"""Base provider adapter interface and shared response parsing helpers."""

from __future__ import annotations

from abc import ABC
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import re
import threading
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from searchmux.core.http import HttpClientFactory, HttpResponse, request_json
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
from searchmux.providers.manifest import ProviderManifest


def extract_path(payload: Any, path: str) -> Any:
    """Traverse a dotted path like 'data.results' inside a JSON object."""
    if not path:
        return payload
    node: Any = payload
    for key in path.split("."):
        if not isinstance(node, dict) or key not in node:
            return _MISSING
        node = node[key]
    return node


_MISSING = object()


def result_container(payload: Any, path: str, *, provider: str) -> list[Any]:
    """Strictly separate 'honest empty list' from 'malformed/missing/null response'."""
    node = extract_path(payload, path)
    if node is _MISSING:
        raise ProviderError(
            f"{provider}: malformed response (missing '{path}')",
            kind=ErrorKind.MALFORMED_RESPONSE,
            provider=provider,
        )
    if node is None:
        raise ProviderError(
            f"{provider}: malformed response ('{path}' is null, expected list)",
            kind=ErrorKind.MALFORMED_RESPONSE,
            provider=provider,
        )
    if not isinstance(node, list):
        raise ProviderError(
            f"{provider}: malformed response ('{path}' is {type(node).__name__}, expected list)",
            kind=ErrorKind.MALFORMED_RESPONSE,
            provider=provider,
        )
    return node


_NOISE_KEYS = frozenset({"site_icon", "siteIcon", "favicon", "favicons", "images", "pics"})
_INT_RE = re.compile(r"^-?(?:0|[1-9]\d*)$")
_FLOAT_RE = re.compile(r"^-?(?:0|[1-9]\d*)\.\d+$")
_DATE_ONLY_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_SLASH_DATETIME_RE = re.compile(
    r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?(?:\.\d+)?$"
)
_GOOGLE_HOST_RE = re.compile(r"(?:^|\.)google\.[a-z.]+$", re.IGNORECASE)
_GOOGLE_REDIRECT_PATHS = frozenset({"/goto", "/url"})

_ANTIBOT_MAX_CHARS = 2500
_ANTIBOT_TITLE_MARKERS = (
    "安全验证",
    "请进行安全验证",
    "人机验证",
    "访问验证",
    "just a moment...",
    "attention required! | cloudflare",
    "verify you are human",
    "are you a robot",
    "robot or human",
    "checking your browser",
    "ddos-guard",
)
_ANTIBOT_CONTENT_MARKERS = (
    "zhihu.com/account/unhuman",
    "系统监测到您的网络环境存在异常",
    "enable javascript and cookies to continue",
    "verify you are human by completing the action",
    "checking if the site connection is secure",
    "please verify you are a human",
    "cf-browser-verification",
    "access to this page has been denied",
    "performing security verification",
)


def normalize_published_date(raw: Any, *, default_tz: timezone | None = None) -> str | None:
    """Normalize provider publish timestamps into consistent ISO 8601 strings (or None)."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None

    m_date = _DATE_ONLY_RE.match(text)
    if m_date:
        try:
            y, mo, d = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
            dt = datetime(y, mo, d)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            return text

    m_slash = _SLASH_DATETIME_RE.match(text)
    if m_slash:
        try:
            y, mo, d = int(m_slash.group(1)), int(m_slash.group(2)), int(m_slash.group(3))
            hh, mm = int(m_slash.group(4)), int(m_slash.group(5))
            ss = int(m_slash.group(6) or 0)
            dt = datetime(y, mo, d, hh, mm, ss, tzinfo=default_tz)
            if dt.tzinfo == timezone.utc:
                return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            return dt.isoformat(timespec="seconds")
        except ValueError:
            return text

    # Standard ISO 8601 (including trailing 'Z' and fractional '.000Z')
    try:
        iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None and default_tz is not None:
            dt = dt.replace(tzinfo=default_tz)
        dt = dt.replace(microsecond=0)
        if dt.tzinfo is not None and dt.utcoffset() == timezone.utc.utcoffset(None):
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return dt.isoformat(timespec="seconds")
    except ValueError:
        pass

    # RFC 2822 / HTTP-date (e.g. Tavily topic=news: "Wed, 23 Dec 2026 00:00:00 GMT")
    try:
        dt = parsedate_to_datetime(text)
        dt = dt.replace(microsecond=0)
        if dt.tzinfo is not None and dt.utcoffset() == timezone.utc.utcoffset(None):
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return dt.isoformat(timespec="seconds")
    except (TypeError, ValueError, IndexError):
        return text


def sanitize_search_url(url: str) -> tuple[str | None, bool]:
    """Unwrap resolvable redirect URLs or drop opaque/unresolvable redirect wrappers.

    Returns (cleaned_url_or_none, was_redirect_wrapper).
    """
    cleaned = url.strip()
    if not cleaned:
        return None, False
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return cleaned, False
    host = (parts.hostname or "").lower()
    path = (parts.path or "").rstrip("/").lower()
    if _GOOGLE_HOST_RE.search(host) and path in _GOOGLE_REDIRECT_PATHS:
        params = dict(parse_qsl(parts.query, keep_blank_values=False))
        target = (params.get("url") or params.get("q") or "").strip()
        if target.startswith(("http://", "https://")):
            return target, True
        return None, True
    return cleaned, False


def detect_antibot_challenge(title: str, content: str, url: str = "") -> str | None:
    """Detect short anti-bot / CAPTCHA / security-verification interstitial pages."""
    body = content.strip()
    if not body or len(body) >= _ANTIBOT_MAX_CHARS:
        return None
    low_title = title.strip().lower()
    low_body = body.lower()
    low_url = url.strip().lower()

    for marker in _ANTIBOT_TITLE_MARKERS:
        if marker in low_title:
            return f"anti-bot/verification challenge page detected (title matches '{marker}')"
    for marker in _ANTIBOT_CONTENT_MARKERS:
        if marker in low_body or marker in low_url:
            return f"anti-bot/verification challenge page detected (matched '{marker}')"
    return None


def parse_opt_value(value: Any) -> Any:
    """Coerce CLI `-o k=v` string values into native bool/int/float/JSON list/dict when unambiguous."""
    if not isinstance(value, str):
        return value
    s = value.strip()
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if _INT_RE.match(s):
        return int(s)
    if _FLOAT_RE.match(s):
        return float(s)
    if (s.startswith("[") and s.endswith("]")) or (s.startswith("{") and s.endswith("}")):
        try:
            return json.loads(s)
        except ValueError:
            return value
    return value


def clean_raw_payload(data: Any) -> Any:
    """Light-clean vendor payload for --raw: strip icon/image bloat without truncating text."""
    if isinstance(data, dict):
        out: dict[str, Any] = {}
        for k, v in data.items():
            if k in _NOISE_KEYS:
                continue
            out[k] = clean_raw_payload(v)
        return out
    if isinstance(data, list):
        return [clean_raw_payload(item) for item in data]
    return data


def parse_json_response(resp: HttpResponse, *, provider: str) -> Any:
    """Decode JSON body or raise MALFORMED_RESPONSE."""
    try:
        return resp.json()
    except ValueError as exc:
        raise ProviderError(
            f"{provider}: invalid JSON response (HTTP {resp.status_code})",
            kind=ErrorKind.MALFORMED_RESPONSE,
            provider=provider,
            status_code=resp.status_code,
        ) from exc


class BaseAdapter(ABC):
    """Standard plugin interface for all search/fetch providers."""

    def __init__(self, manifest: ProviderManifest) -> None:
        self.manifest = manifest
        self._tls = threading.local()

    @property
    def _last_raw(self) -> Any:
        return getattr(self._tls, "last_raw", None)

    @_last_raw.setter
    def _last_raw(self, value: Any) -> None:
        self._tls.last_raw = value

    @property
    def _last_meta(self) -> dict[str, Any] | None:
        return getattr(self._tls, "last_meta", None)

    @_last_meta.setter
    def _last_meta(self, value: dict[str, Any] | None) -> None:
        self._tls.last_meta = value

    @property
    def _last_actual_cost(self) -> tuple[float, str] | None:
        return getattr(self._tls, "last_actual_cost", None)

    @_last_actual_cost.setter
    def _last_actual_cost(self, value: tuple[float, str] | None) -> None:
        self._tls.last_actual_cost = value

    def pop_last_raw(self) -> Any:
        val = self._last_raw
        self._last_raw = None
        return val

    def pop_last_meta(self) -> dict[str, Any] | None:
        val = self._last_meta
        self._last_meta = None
        return val

    def pop_last_actual_cost(self) -> tuple[float, str] | None:
        val = self._last_actual_cost
        self._last_actual_cost = None
        return val

    @property
    def id(self) -> str:
        return self.manifest.id

    def build_auth(self, mode: str) -> tuple[dict[str, str], dict[str, str]]:
        """Build (headers, query_params) for the chosen auth mode ('keyed' or 'anonymous')."""
        auth = self.manifest.auth
        headers: dict[str, str] = {"Content-Type": "application/json"}
        params: dict[str, str] = {}

        if mode == "anonymous":
            headers.update(auth.keyless_headers)
            return headers, params

        key = auth.api_key()
        if not key:
            raise ProviderError(
                f"{self.id}: missing API key (set [keys].{self.id} in credentials.toml or run `config set-key {self.id}`)",
                kind=ErrorKind.AUTH_ERROR,
                provider=self.id,
            )

        if auth.type == "bearer":
            headers[auth.header_name] = f"{auth.header_prefix}{key}"
        elif auth.type == "header":
            headers[auth.header_name] = f"{auth.header_prefix}{key}" if auth.header_prefix else key
        elif auth.type == "query":
            params[auth.query_param] = key
        return headers, params

    def classify_http_error(
        self,
        resp: HttpResponse,
        *,
        mode: str,
        operation: str,
    ) -> ProviderError:
        """Map HTTP status to strict fatal vs retryable ProviderError."""
        status = resp.status_code
        request_id = (
            resp.headers.get("x-request-id")
            or resp.headers.get("request-id")
            or resp.headers.get("x-amzn-requestid")
        )
        msg = safe_error_body(
            status,
            resp.text,
            sensitive_statuses=self.manifest.safety.sensitive_error_statuses,
            request_id=request_id,
        )
        if status == 400:
            kind = ErrorKind.BAD_REQUEST
        elif status == 401:
            kind = ErrorKind.AUTH_ERROR
        elif status == 402:
            kind = ErrorKind.BALANCE_ERROR
        elif status == 403:
            kind = ErrorKind.AUTH_ERROR if mode == "keyed" else ErrorKind.UPSTREAM_ERROR
        elif status == 429:
            kind = ErrorKind.RATE_LIMIT
        elif 500 <= status < 600:
            kind = ErrorKind.SERVER_ERROR
        else:
            kind = ErrorKind.UPSTREAM_ERROR

        return ProviderError(
            f"{self.id} {operation}: {msg}",
            kind=kind,
            provider=self.id,
            status_code=status,
            request_id=request_id,
        )

    def send(
        self,
        client_factory: HttpClientFactory,
        method: str,
        path: str,
        *,
        mode: str,
        operation: str,
        timeout: float,
        direct: bool = False,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> HttpResponse:
        auth_headers, auth_params = self.build_auth(mode)
        if headers:
            auth_headers.update(headers)
        merged_params: dict[str, Any] = dict(auth_params)
        if params:
            merged_params.update(params)

        url = path if path.startswith(("http://", "https://")) else f"{self.manifest.base_url}{path}"
        resp = request_json(
            client_factory,
            method,
            url,
            provider=self.id,
            timeout=timeout,
            direct=direct,
            headers=auth_headers,
            params=merged_params or None,
            json_body=json_body,
        )
        if resp.status_code >= 400:
            raise self.classify_http_error(resp, mode=mode, operation=operation)
        return resp

    def search(
        self,
        req: SearchRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[list[SearchItem], list[str]]:
        """Execute search; returns (items, warnings)."""
        raise ProviderError(
            f"{self.id}: does not implement search",
            kind=ErrorKind.BAD_REQUEST,
            provider=self.id,
        )

    def fetch(
        self,
        req: FetchRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[FetchItem, list[str]]:
        """Execute fetch; returns (item, warnings)."""
        raise ProviderError(
            f"{self.id}: does not implement fetch",
            kind=ErrorKind.BAD_REQUEST,
            provider=self.id,
        )

    def supports_batch_fetch(self) -> bool:
        """Override and return True when the vendor supports native multi-URL fetch in one HTTP call."""
        return False

    def fetch_batch(
        self,
        urls: list[str],
        req_template: FetchRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[dict[str, FetchItem], dict[str, str], list[str]]:
        """Native multi-URL fetch returning (url->FetchItem, url->error_msg, warnings)."""
        raise NotImplementedError(f"{self.id}: native batch fetch not implemented")

    def execute_op(
        self,
        req: OpRequest,
        *,
        mode: str,
        timeout: float,
        client_factory: HttpClientFactory,
    ) -> tuple[Any, list[str]]:
        """Execute vendor-specific op; returns (data, warnings)."""
        raise ProviderError(
            f"{self.id}: unsupported op '{req.op}'",
            kind=ErrorKind.BAD_REQUEST,
            provider=self.id,
        )
