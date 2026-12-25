"""Output contract: stdout pure JSON, stderr warnings/diagnostics, fixed exit codes."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable
from typing import Any, NoReturn

from searchmux.core.models import ExitCode, InputError
from searchmux.core.security import scrub_diagnostic, scrub_exact_secrets, scrub_payload


def parse_kv_options(pairs: Iterable[str]) -> dict[str, str]:
    """Parse repeatable -o/--opt k=v flags."""
    parsed: dict[str, str] = {}
    for item in pairs:
        if "=" not in item:
            raise InputError(f"Expected key=value format, got {item!r}")
        k, v = item.split("=", 1)
        key = k.strip()
        if not key:
            raise InputError(f"Empty key in {item!r}")
        parsed[key] = v
    return parsed


def emit_warnings(warnings: Iterable[str], *, secret_values: Iterable[str] = ()) -> None:
    secrets = list(secret_values)
    for w in warnings:
        print(f"warning: {scrub_diagnostic(w, secrets)}", file=sys.stderr)


def emit_json(
    payload: dict[str, Any],
    *,
    exit_code: ExitCode = ExitCode.OK,
    pretty: bool = False,
    secret_values: Iterable[str] = (),
    warnings: Iterable[str] = (),
) -> NoReturn:
    """Write strictly scrubbed JSON to stdout, warnings to stderr, and exit with fixed code."""
    secrets = list(secret_values)
    if warnings:
        emit_warnings(warnings, secret_values=secrets)

    cleaned = scrub_payload(payload, secrets)
    text = json.dumps(
        cleaned,
        ensure_ascii=False,
        indent=2 if pretty else None,
        separators=None if pretty else (",", ":"),
    )
    text = scrub_exact_secrets(text, secrets)
    print(text)
    sys.exit(int(exit_code))


def format_search_markdown(payload: dict[str, Any]) -> str:
    """Render an ultra-lean, zero-noise Markdown view of a search response for AI agents."""
    if not payload.get("ok"):
        err = payload.get("error") or "Search failed"
        return f"ERROR: {err}"
    prov = payload.get("provider") or "unknown"
    results = payload.get("results") or []
    cached_tag = ", cached" if payload.get("cached") else ""
    lines = [f"[{prov}{cached_tag}]"]
    meta = payload.get("meta")
    if isinstance(meta, dict):
        ans = meta.get("answer") or meta.get("output")
        if ans:
            lines.append("")
            lines.append(f"Answer: {ans}")
    if not results:
        lines.append("No results found.")
        return "\n".join(lines)
    for idx, item in enumerate(results, start=1):
        title = str(item.get("title") or "(untitled)").strip()
        url = str(item.get("url") or "").strip()
        pub = str(item.get("published") or "").strip()
        snip = str(item.get("snippet") or "").strip()
        pub_tag = f" ({pub[:10]})" if pub else ""
        lines.append("")
        lines.append(f"{idx}. **{title}**{pub_tag}")
        lines.append(f"   {url}")
        if snip:
            lines.append(f"   {snip}")
        content = item.get("content")
        if isinstance(content, str) and content.strip():
            lines.append("")
            lines.append(content.strip())
    return "\n".join(lines)


_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _plain_heading(text: str) -> str:
    s = text.strip().lstrip("#").strip()
    s = _MD_LINK_RE.sub(r"\1", s)
    s = s.replace("`", "").replace("¶", "")
    return " ".join(s.split()).lower()


def _content_starts_with_title(title: str, content: str) -> bool:
    """Return True if content's first non-empty line is an H1 already matching `title`."""
    norm_title = _plain_heading(title)
    if not norm_title:
        return False
    for line in content.splitlines():
        s = line.strip()
        if not s:
            continue
        if not s.startswith("# "):
            return False
        norm_h1 = _plain_heading(s)
        if not norm_h1:
            return False
        return norm_h1 == norm_title or norm_title.startswith(norm_h1) or norm_h1.startswith(norm_title)
    return False


def format_fetch_markdown(payload: dict[str, Any]) -> str:
    """Render an ultra-lean Markdown view of a single or batch fetch response."""
    if payload.get("batch"):
        lines = [f"[batch: {payload.get('succeeded', 0)}/{payload.get('count', 0)} ok]"]
        for idx, item in enumerate(payload.get("items") or [], start=1):
            lines.append("")
            lines.append(f"--- [{idx}] ---")
            lines.append(format_fetch_markdown(item))
        return "\n".join(lines)
    if not payload.get("ok"):
        err = payload.get("error") or "Fetch failed"
        return f"ERROR: {err}"
    res = payload.get("result") or {}
    prov = payload.get("provider") or "unknown"
    cached_tag = ", cached" if payload.get("cached") else ""
    content = str(res.get("content") or "")
    title = str(res.get("title") or "").strip()
    url = str(res.get("url") or "").strip()
    lines = [f"[{prov}{cached_tag}]"]
    if title and not _content_starts_with_title(title, content):
        lines.append(f"# {title}")
    if url:
        lines.append(f"URL: {url}")
    meta = res.get("meta")
    trunc_note = ""
    if isinstance(meta, dict) and meta.get("next_offset") is not None:
        trunc_note = (
            f"[Showing chars {meta.get('offset', 0)}..{meta['next_offset']} of {meta.get('total_chars', '?')}; "
            f"next: --offset {meta['next_offset']}]"
        )
        lines.append(trunc_note)
    lines.append("")
    lines.append(content)
    if trunc_note:
        lines.append("")
        lines.append(trunc_note)
    return "\n".join(lines)


def emit_markdown(
    text: str,
    *,
    exit_code: ExitCode = ExitCode.OK,
    secret_values: Iterable[str] = (),
    warnings: Iterable[str] = (),
) -> NoReturn:
    """Write strictly scrubbed Markdown to stdout, warnings to stderr, and exit with fixed code."""
    secrets = list(secret_values)
    if warnings:
        emit_warnings(warnings, secret_values=secrets)
    print(scrub_exact_secrets(text, secrets))
    sys.exit(int(exit_code))


def emit_error(
    message: str,
    *,
    exit_code: ExitCode,
    pretty: bool = False,
    secret_values: Iterable[str] = (),
) -> NoReturn:
    """Emit structured JSON error envelope to stdout and exit."""
    emit_json(
        {
            "ok": False,
            "error": message,
            "exit_code": int(exit_code),
        },
        exit_code=exit_code,
        pretty=pretty,
        secret_values=secret_values,
    )
