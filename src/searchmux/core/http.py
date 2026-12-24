"""Zero-dependency stdlib HTTP client with proxy control, --direct bypass, TimeBudget, and MockTransport."""

from __future__ import annotations

import functools
import gzip
import http.client
import json as _json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
import zlib
from collections.abc import Callable, Iterator, Mapping
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from searchmux import __version__
from searchmux.core.models import ErrorKind, ProviderError

MIN_REQUEST_SECONDS = 0.25
_CHARSET_RE = re.compile(r"charset=([^\s;]+)", re.IGNORECASE)


class HttpError(Exception):
    """Base network/transport error raised by HttpClient."""


class HttpTimeoutError(HttpError):
    """Timeout error raised when a request exceeds its socket deadline."""


class CaseInsensitiveHeaders(Mapping[str, str]):
    """Minimal case-insensitive HTTP header container."""

    def __init__(self, data: Mapping[str, str] | list[tuple[str, str]] | None = None) -> None:
        self._store: dict[str, tuple[str, str]] = {}
        if isinstance(data, Mapping):
            for k, v in data.items():
                self._store[str(k).lower()] = (str(k), str(v))
        elif data is not None:
            for k, v in data:
                self._store[str(k).lower()] = (str(k), str(v))

    def __getitem__(self, key: str) -> str:
        return self._store[key.lower()][1]

    def __iter__(self) -> Iterator[str]:
        return iter(self._store)

    def __len__(self) -> int:
        return len(self._store)

    def get(self, key: str, default: Any = None) -> Any:
        item = self._store.get(key.lower())
        return item[1] if item is not None else default

    def items_raw(self) -> list[tuple[str, str]]:
        return list(self._store.values())


class HttpURL:
    """Parsed URL view exposing `.scheme`, `.host`, `.path`, `.query`, and string form."""

    def __init__(self, raw: str) -> None:
        self._raw = raw
        self._parts = urlsplit(raw)

    @property
    def scheme(self) -> str:
        return self._parts.scheme

    @property
    def host(self) -> str:
        return self._parts.hostname or ""

    @property
    def path(self) -> str:
        return self._parts.path or "/"

    @property
    def query(self) -> str:
        return self._parts.query

    @property
    def params(self) -> dict[str, str]:
        return dict(parse_qsl(self._parts.query, keep_blank_values=True))

    def __str__(self) -> str:
        return self._raw

    def __repr__(self) -> str:
        return f"HttpURL({self._raw!r})"


class HttpRequest:
    """Structured HTTP request passed to transports and test mock handlers."""

    def __init__(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        content: bytes = b"",
    ) -> None:
        self.method = method.upper()
        self.url = HttpURL(url)
        self.headers = CaseInsensitiveHeaders(headers)
        self.content = content


class HttpResponse:
    """Structured HTTP response returned by HttpClient and MockTransport."""

    def __init__(
        self,
        status_code: int,
        *,
        headers: Mapping[str, str] | list[tuple[str, str]] | None = None,
        text: str | None = None,
        content: bytes | None = None,
        json: Any = None,
        url: str = "",
    ) -> None:
        self.status_code = int(status_code)
        hdrs = CaseInsensitiveHeaders(headers)
        if json is not None:
            raw_bytes = _json.dumps(json, ensure_ascii=False).encode("utf-8")
            if hdrs.get("content-type") is None:
                raw_items = hdrs.items_raw() + [("content-type", "application/json")]
                hdrs = CaseInsensitiveHeaders(raw_items)
        elif content is not None:
            raw_bytes = content
        elif text is not None:
            raw_bytes = text.encode("utf-8")
        else:
            raw_bytes = b""

        self.headers = hdrs
        self.content = raw_bytes
        self.url = url

    @property
    def text(self) -> str:
        encoding = "utf-8"
        ctype = self.headers.get("content-type") or ""
        m = _CHARSET_RE.search(ctype)
        if m:
            encoding = m.group(1).strip("\"'")
        try:
            return self.content.decode(encoding, errors="replace")
        except LookupError:
            return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return _json.loads(self.text)


class MockTransport:
    """Offline test transport calling a user-provided `(HttpRequest) -> HttpResponse` handler."""

    def __init__(self, handler: Callable[[HttpRequest], HttpResponse]) -> None:
        self._handler = handler

    def handle_request(self, request: HttpRequest) -> HttpResponse:
        return self._handler(request)


def _merge_query_params(url: str, params: dict[str, Any] | None) -> str:
    if not params:
        return url
    parts = urlsplit(url)
    pairs: list[tuple[str, Any]] = list(parse_qsl(parts.query, keep_blank_values=True))
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, (list, tuple)):
            for item in v:
                pairs.append((str(k), str(item)))
        else:
            pairs.append((str(k), str(v)))
    new_query = urlencode(pairs, doseq=True)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def _decompress_body(raw: bytes, encoding: str) -> bytes:
    if not raw or not encoding:
        return raw
    enc = encoding.lower()
    try:
        if "gzip" in enc:
            return gzip.decompress(raw)
        if "deflate" in enc:
            try:
                return zlib.decompress(raw)
            except zlib.error:
                return zlib.decompress(raw, -zlib.MAX_WBITS)
    except (OSError, zlib.error):
        return raw
    return raw


def _is_timeout_exc(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError):
        return True
    return "timed out" in str(exc).lower()


def detect_proxy_env() -> dict[str, str]:
    """Read standard proxy environment variables without mutating them."""
    found: dict[str, str] = {}
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(key, "").strip()
        if val:
            found[key] = val
    return found


class TimeBudget:
    """Wall-clock time budget shared across all attempts in a single CLI invocation."""

    def __init__(
        self,
        total_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._started = clock()
        self._total = max(0.0, float(total_seconds))

    @property
    def total(self) -> float:
        return self._total

    def elapsed_ms(self) -> int:
        return int(max(0.0, self._clock() - self._started) * 1000)

    def remaining(self) -> float:
        return max(0.0, self._total - (self._clock() - self._started))

    def expired(self) -> bool:
        return self.remaining() < MIN_REQUEST_SECONDS

    def bounded_timeout(self, configured: float) -> float:
        return max(MIN_REQUEST_SECONDS, min(float(configured), self.remaining()))


@functools.lru_cache(maxsize=1)
def _create_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if getattr(sys, "frozen", False):
        try:
            import certifi  # type: ignore[import-not-found]

            ctx.load_verify_locations(cafile=certifi.where())
        except Exception:
            pass
    return ctx


@functools.lru_cache(maxsize=1)
def _direct_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=_create_ssl_context()),
    )


class HttpClient:
    """Context-managed stdlib HTTP client honoring --direct, timeouts, and MockTransport."""

    def __init__(
        self,
        *,
        timeout: float,
        direct: bool = False,
        transport: MockTransport | Callable[[HttpRequest], HttpResponse] | None = None,
    ) -> None:
        self._timeout = float(timeout)
        self._direct = direct
        self._transport = transport

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def head(self, url: str, *, headers: dict[str, str] | None = None) -> HttpResponse:
        return self.request("HEAD", url, headers=headers)

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
    ) -> HttpResponse:
        full_url = _merge_query_params(url, params)
        req_headers: dict[str, str] = {}
        if headers:
            req_headers.update(headers)
        lower_keys = {k.lower() for k in req_headers}
        if "user-agent" not in lower_keys:
            req_headers["User-Agent"] = f"searchmux/{__version__}"
        if "accept-encoding" not in lower_keys:
            req_headers["Accept-Encoding"] = "gzip, deflate"

        body_bytes = b""
        if json is not None:
            body_bytes = _json.dumps(json, ensure_ascii=False).encode("utf-8")
            if "content-type" not in lower_keys:
                req_headers["Content-Type"] = "application/json"

        http_req = HttpRequest(method, full_url, headers=req_headers, content=body_bytes)
        if self._transport is not None:
            if isinstance(self._transport, MockTransport):
                resp = self._transport.handle_request(http_req)
            else:
                resp = self._transport(http_req)
            if not resp.url:
                resp.url = full_url
            return resp

        if self._direct:
            opener = _direct_opener()
        else:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler(),
                urllib.request.HTTPSHandler(context=_create_ssl_context()),
            )

        url_req = urllib.request.Request(
            full_url,
            data=body_bytes if json is not None else None,
            headers=req_headers,
            method=method.upper(),
        )
        try:
            with opener.open(url_req, timeout=self._timeout) as raw_resp:
                status = int(getattr(raw_resp, "status", 200))
                hdr_list = list(raw_resp.headers.items())
                raw_data = b"" if method.upper() == "HEAD" else raw_resp.read()
                content_enc = raw_resp.headers.get("Content-Encoding", "")
                final_url = raw_resp.geturl() or full_url
                return HttpResponse(
                    status,
                    headers=hdr_list,
                    content=_decompress_body(raw_data, content_enc),
                    url=final_url,
                )
        except urllib.error.HTTPError as exc:
            try:
                raw_data = b"" if method.upper() == "HEAD" else exc.read()
            except OSError:
                raw_data = b""
            hdr_list = list(exc.headers.items()) if exc.headers else []
            content_enc = exc.headers.get("Content-Encoding", "") if exc.headers else ""
            final_url = exc.geturl() or full_url
            exc.close()
            return HttpResponse(
                int(exc.code),
                headers=hdr_list,
                content=_decompress_body(raw_data, content_enc),
                url=final_url,
            )
        except (TimeoutError, urllib.error.URLError, http.client.HTTPException, OSError) as exc:
            if _is_timeout_exc(exc):
                raise HttpTimeoutError(str(exc)) from exc
            raise HttpError(f"{exc.__class__.__name__}: {exc}") from exc


class HttpClientFactory:
    """Creates HttpClient instances honoring --direct, timeouts, and test transport hooks."""

    def __init__(self, transport: MockTransport | Callable[[HttpRequest], HttpResponse] | None = None) -> None:
        self._transport = transport

    def create(self, *, timeout: float, direct: bool = False) -> HttpClient:
        return HttpClient(timeout=timeout, direct=direct, transport=self._transport)


def request_json(
    client_factory: HttpClientFactory,
    method: str,
    url: str,
    *,
    provider: str,
    timeout: float,
    direct: bool = False,
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> HttpResponse:
    """Execute an HTTP request and translate transport exceptions into ProviderError."""
    try:
        with client_factory.create(timeout=timeout, direct=direct) as client:
            return client.request(
                method.upper(),
                url,
                headers=headers,
                params=params,
                json=json_body,
            )
    except HttpTimeoutError as exc:
        raise ProviderError(
            f"{provider}: request timed out after {timeout:.1f}s ({exc.__class__.__name__})",
            kind=ErrorKind.TIMEOUT,
            provider=provider,
        ) from exc
    except HttpError as exc:
        raise ProviderError(
            f"{provider}: network error ({exc})",
            kind=ErrorKind.NETWORK_ERROR,
            provider=provider,
        ) from exc
