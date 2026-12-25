"""`searchmux search` command — slim, agent-friendly flag surface."""

from __future__ import annotations

import argparse

from searchmux.cli.context import RuntimeContext
from searchmux.cli.output import (
    emit_error,
    emit_json,
    emit_markdown,
    format_search_markdown,
    parse_kv_options,
)
from searchmux.core.models import InputError, SearchRequest


def _split_provider_spec(spec: str | None) -> tuple[str | None, list[str] | None]:
    """Single provider -> pin (`use`); comma-separated -> ordered fallback (`chain`)."""
    if not spec:
        return None, None
    parts = [p.strip().lower() for p in spec.split(",") if p.strip()]
    if not parts:
        return None, None
    if len(parts) == 1:
        return parts[0], None
    return None, parts


def _ci_choice(allowed: tuple[str, ...]):
    allowed_set = set(allowed)

    def _convert(value: str) -> str:
        low = value.strip().lower()
        if low not in allowed_set:
            raise argparse.ArgumentTypeError(f"invalid choice: {value!r} (choose from {', '.join(allowed)})")
        return low

    return _convert


def register_search_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser("search", help="Search web or official docs (-p context7).")
    p.add_argument("query", help="Search query text.")
    p.add_argument("-p", "--provider", dest="provider_spec", default=None, help="Pin one provider (tavily) or chain (anysearch,tavily).")
    p.add_argument("-n", "--limit", default=5, type=int, help="Max results (default: 5).")
    p.add_argument(
        "--quality",
        default="balanced",
        type=_ci_choice(("fast", "balanced", "deep")),
        help="Search depth/quality tier: fast, balanced, deep (default: balanced).",
    )
    p.add_argument(
        "--recency",
        default=None,
        type=_ci_choice(("day", "week", "month", "year")),
        help="Time range filter: day, week, month, year.",
    )
    p.add_argument("-o", "--opt", dest="opts_raw", action="append", default=[], help="Extra/vendor option k=v (repeatable).")
    p.add_argument("--free", action="store_true", default=False, help="Force free-only mode (even when allow_paid = true).")
    p.add_argument("--fanout", action="store_true", default=False, help="Query chain providers in parallel and RRF-merge.")
    p.add_argument("--no-cache", dest="no_cache", action="store_true", default=False, help="Bypass local search cache.")
    p.add_argument(
        "-f",
        "--format",
        dest="output_format",
        default=None,
        type=_ci_choice(("json", "md")),
        help="Output format: json or md (default: config.toml default_output_format or json).",
    )
    p.add_argument("--direct", action="store_true", default=False, help="Bypass OS proxy.")
    p.add_argument("--raw", action="store_true", default=False, help="Return lightly-cleaned raw vendor JSON.")
    p.set_defaults(handler=handle_search)


def handle_search(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    try:
        opts = parse_kv_options(args.opts_raw)
        site = opts.pop("site", None)
        lang = opts.pop("lang", None)
        region = opts.pop("region", None)
        use_provider, chain_list = _split_provider_spec(args.provider_spec)
        req = SearchRequest(
            query=args.query,
            limit=args.limit,
            quality=args.quality.lower(),
            site=site,
            recency=args.recency.lower() if args.recency else None,
            lang=lang,
            region=region,
            provider_opts=opts,
            use=use_provider,
            chain=chain_list,
            fanout=args.fanout,
            no_key=False,
            prefer_free=args.free,
            direct=args.direct,
            no_cache=args.no_cache,
            raw=args.raw,
        )
        resp = ctx.router.search(req)
    except InputError as exc:
        emit_error(str(exc), exit_code=exc.exit_code, secret_values=ctx.secret_values)

    fmt = (args.output_format or ctx.config.default_output_format or "json").lower()
    if fmt == "md" and not args.raw:
        emit_markdown(
            format_search_markdown(resp.to_dict()),
            exit_code=resp.exit_code,
            secret_values=ctx.secret_values,
            warnings=resp.warnings,
        )
    emit_json(
        resp.to_dict(),
        exit_code=resp.exit_code,
        secret_values=ctx.secret_values,
        warnings=resp.warnings,
    )
