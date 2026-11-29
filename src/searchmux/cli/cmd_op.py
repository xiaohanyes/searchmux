"""`searchmux op [provider.op]` — list or invoke vendor-specific endpoints beyond search/fetch."""

from __future__ import annotations

import argparse

from searchmux.cli.context import RuntimeContext
from searchmux.cli.output import emit_error, emit_json, parse_kv_options
from searchmux.core.models import ExitCode, InputError, OpRequest


def register_op_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser("op", help="List all vendor ops (when TARGET omitted) or invoke <provider>.<op> (pinned).")
    p.add_argument("target", nargs="?", default=None, help="Target <provider>.<op> (omit to list available ops).")
    p.add_argument("-o", "--opt", dest="opts_raw", action="append", default=[], help="Operation parameter k=v (repeatable).")
    p.add_argument("--free", action="store_true", default=False, help="Force free-only mode.")
    p.add_argument("--direct", action="store_true", default=False, help="Bypass OS proxy.")
    p.add_argument("--all", dest="include_disabled", action="store_true", default=False, help="Include disabled providers when listing ops.")
    p.set_defaults(handler=handle_op)


def handle_op(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    if not args.target:
        ops_list = []
        for adapter in ctx.registry.all_adapters():
            m = adapter.manifest
            is_enabled = m.id not in ctx.config.disabled_providers
            if not is_enabled and not args.include_disabled:
                continue
            for op_name in m.ops:
                tier = m.pricing.ops.get(op_name)
                ops_list.append(
                    {
                        "op": f"{m.id}.{op_name}",
                        "provider": m.id,
                        "enabled": is_enabled,
                        "description": m.ops_help.get(op_name, ""),
                        "cost_base": tier.base if tier else 0.0,
                        "currency": m.pricing.currency,
                        "has_key": bool(m.auth.api_key()),
                    }
                )
        emit_json(
            {"ok": True, "count": len(ops_list), "ops": ops_list},
            exit_code=ExitCode.OK,
            secret_values=ctx.secret_values,
        )

    try:
        if "." not in args.target:
            raise InputError(f"Expected `<provider>.<op>` (run `searchmux op` to list all), got {args.target!r}")
        provider_id, op_name = args.target.split(".", 1)
        params = parse_kv_options(args.opts_raw)
        target_url = params.pop("url", None)
        req = OpRequest(
            provider=provider_id,
            op=op_name,
            url=target_url,
            params=params,
            no_key=False,
            prefer_free=args.free,
            direct=args.direct,
        )
        resp = ctx.router.execute_op(req)
    except InputError as exc:
        emit_error(str(exc), exit_code=exc.exit_code, secret_values=ctx.secret_values)

    emit_json(
        resp.to_dict(),
        exit_code=resp.exit_code,
        secret_values=ctx.secret_values,
        warnings=resp.warnings,
    )
