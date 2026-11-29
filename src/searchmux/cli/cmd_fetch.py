"""`searchmux fetch` command — slim flag surface for single or batch URL fetching."""

from __future__ import annotations

import argparse
from pathlib import Path

from searchmux.cli.cmd_search import _split_provider_spec
from searchmux.cli.context import RuntimeContext
from searchmux.cli.output import emit_error, emit_json, parse_kv_options
from searchmux.core.models import FetchRequest, InputError


def register_fetch_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser("fetch", help="Fetch clean Markdown for one or more URLs.")
    p.add_argument("urls", nargs="*", help="Target URL(s) to fetch.")
    p.add_argument("-p", "--provider", dest="provider_spec", default=None, help="Pin one provider (tavily) or chain (anysearch,tavily).")
    p.add_argument("-o", "--opt", dest="opts_raw", action="append", default=[], help="Provider option k=v (repeatable).")
    p.add_argument("--free", action="store_true", default=False, help="Force free-only mode (even when allow_paid = true).")
    p.add_argument("--urls-file", dest="urls_file", default=None, help="Read target URLs (one per line) for batch fetch.")
    p.add_argument("--no-cache", dest="no_cache", action="store_true", default=False, help="Bypass local URL cache.")
    p.add_argument("--allow-private", dest="allow_private", action="store_true", default=False, help="Allow private/loopback URLs.")
    p.add_argument("--direct", action="store_true", default=False, help="Bypass OS proxy.")
    p.add_argument("--raw", action="store_true", default=False, help="Return lightly-cleaned raw vendor JSON.")
    p.set_defaults(handler=handle_fetch)


def handle_fetch(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    try:
        all_urls = [u.strip() for u in args.urls if u.strip()]
        if args.urls_file:
            p = Path(args.urls_file)
            if not p.is_file():
                raise InputError(f"--urls-file not found: {args.urls_file}")
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    all_urls.append(line)

        if not all_urls:
            raise InputError("Provide at least one URL argument or --urls-file")

        opts = parse_kv_options(args.opts_raw)
        use_provider, chain_list = _split_provider_spec(args.provider_spec)
        req = FetchRequest(
            url=all_urls[0],
            provider_opts=opts,
            use=use_provider,
            chain=chain_list,
            no_key=False,
            prefer_free=args.free,
            direct=args.direct,
            no_cache=args.no_cache,
            allow_private=args.allow_private,
            raw=args.raw,
        )
        if len(all_urls) > 1 or bool(args.urls_file):
            payload, exit_code = ctx.router.fetch_many(all_urls, req)
            emit_json(
                payload,
                exit_code=exit_code,
                secret_values=ctx.secret_values,
                warnings=payload.get("warnings") or (),
            )
        resp = ctx.router.fetch(req)
    except InputError as exc:
        emit_error(str(exc), exit_code=exc.exit_code, secret_values=ctx.secret_values)

    emit_json(
        resp.to_dict(),
        exit_code=resp.exit_code,
        secret_values=ctx.secret_values,
        warnings=resp.warnings,
    )
