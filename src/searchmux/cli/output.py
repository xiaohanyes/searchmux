"""Output contract: stdout pure JSON, stderr warnings/diagnostics, fixed exit codes."""

from __future__ import annotations

import json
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
