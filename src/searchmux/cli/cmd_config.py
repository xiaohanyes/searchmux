"""`searchmux config` subcommand group: init, set-key, unset-key, enable, disable, and show for Skill directory."""

from __future__ import annotations

import argparse
import getpass
import sys

from searchmux.cli.context import RuntimeContext
from searchmux.cli.output import emit_error, emit_json
from searchmux.core.config import (
    init_skill_config,
    mask_secret,
    set_provider_disabled,
    set_provider_priority,
    write_credential_key,
)
from searchmux.core.models import ExitCode
from searchmux.core.pricing import get_quota_status


def register_config_parser(subparsers: argparse._SubParsersAction) -> None:
    p_cfg = subparsers.add_parser("config", help="Manage Skill folder config.toml (settings) and credentials.toml (isolated keys).")
    cfg_sub = p_cfg.add_subparsers(dest="config_action")

    p_init = cfg_sub.add_parser("init", help="Create config.toml and isolated credentials.toml inside the active Skill directory.")
    p_init.add_argument("--force", action="store_true", default=False, help="Overwrite existing config.toml / credentials.toml.")
    p_init.set_defaults(handler=handle_config_init, needs_runtime=True)

    p_set = cfg_sub.add_parser("set-key", help="Save a provider API key strictly into credentials.toml.")
    p_set.add_argument("provider", help="Provider ID (e.g. keenable, tavily, exa, yuanbao, deepseek, context7, anysearch).")
    p_set.add_argument("--value", default=None, help="API key value (omit for hidden interactive prompt).")
    p_set.add_argument("--stdin", dest="from_stdin", action="store_true", default=False, help="Read API key from stdin.")
    p_set.set_defaults(handler=handle_config_set_key, needs_runtime=True)

    p_unset = cfg_sub.add_parser("unset-key", help="Remove a provider API key from credentials.toml.")
    p_unset.add_argument("provider", help="Provider ID.")
    p_unset.set_defaults(handler=handle_config_unset_key, needs_runtime=True)

    p_en = cfg_sub.add_parser("enable", help="Enable a provider by removing it from disabled_providers in config.toml.")
    p_en.add_argument("provider", help="Provider ID.")
    p_en.set_defaults(handler=handle_config_enable, needs_runtime=True)

    p_dis = cfg_sub.add_parser("disable", help="Disable a provider by adding it to disabled_providers in config.toml.")
    p_dis.add_argument("provider", help="Provider ID.")
    p_dis.set_defaults(handler=handle_config_disable, needs_runtime=True)

    p_prio = cfg_sub.add_parser(
        "set-priority",
        help="Set provider_priority order in config.toml (comma- or space-separated, or --clear to reset).",
    )
    p_prio.add_argument("providers", nargs="*", help="Ordered provider IDs (e.g. keenable,tavily,exa).")
    p_prio.add_argument("--clear", action="store_true", default=False, help="Clear custom provider_priority back to auto routing.")
    p_prio.set_defaults(handler=handle_config_set_priority, needs_runtime=True)

    p_show = cfg_sub.add_parser("show", help="Show active Skill directory paths, non-sensitive settings, and masked key status.")
    p_show.set_defaults(handler=handle_config_show, needs_runtime=True)

    p_cfg.set_defaults(handler=lambda _a, _c, _p=p_cfg: (_p.print_help(), sys.exit(0)), needs_runtime=False)


def handle_config_init(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    result = init_skill_config(ctx.config.config_dir, force=args.force)
    emit_json(
        {"ok": True, **result},
        exit_code=ExitCode.OK,
        secret_values=ctx.secret_values,
    )


def handle_config_set_key(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    pid = args.provider.strip().lower()
    adapter = ctx.registry.get(pid)
    if adapter is None:
        available = ", ".join(a.id for a in ctx.registry.all_adapters())
        emit_error(
            f"Unknown provider '{pid}' (available: {available})",
            exit_code=ExitCode.AUTH_OR_BALANCE,
            secret_values=ctx.secret_values,
        )

    if args.value is not None and args.from_stdin:
        emit_error(
            "Cannot pass both --value and --stdin",
            exit_code=ExitCode.AUTH_OR_BALANCE,
            secret_values=ctx.secret_values,
        )

    if args.from_stdin:
        raw_key = sys.stdin.read().strip()
    elif args.value is not None:
        raw_key = args.value.strip()
    else:
        raw_key = getpass.getpass(f"API key for {pid}: ").strip()

    if not raw_key:
        emit_error(
            "API key must not be empty",
            exit_code=ExitCode.AUTH_OR_BALANCE,
            secret_values=ctx.secret_values,
        )

    write_credential_key(ctx.config.credentials_file, pid, raw_key)
    ctx.config.keys[pid] = raw_key
    emit_json(
        {
            "ok": True,
            "provider": pid,
            "masked": mask_secret(raw_key),
            "credentials_file": str(ctx.config.credentials_file),
        },
        exit_code=ExitCode.OK,
        secret_values=[*ctx.secret_values, raw_key],
    )


def handle_config_unset_key(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    pid = args.provider.strip().lower()
    write_credential_key(ctx.config.credentials_file, pid, None)
    ctx.config.keys.pop(pid, None)
    emit_json(
        {
            "ok": True,
            "provider": pid,
            "removed": True,
            "credentials_file": str(ctx.config.credentials_file),
        },
        exit_code=ExitCode.OK,
        secret_values=ctx.secret_values,
    )


def handle_config_enable(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    pid = args.provider.strip().lower()
    if ctx.registry.get(pid) is None:
        available = ", ".join(a.id for a in ctx.registry.all_adapters())
        emit_error(
            f"Unknown provider '{pid}' (available: {available})",
            exit_code=ExitCode.AUTH_OR_BALANCE,
            secret_values=ctx.secret_values,
        )
    updated = set_provider_disabled(ctx.config.config_file, pid, disabled=False)
    ctx.config.disabled_providers = set(updated)
    emit_json(
        {
            "ok": True,
            "provider": pid,
            "enabled": True,
            "disabled_providers": updated,
            "config_file": str(ctx.config.config_file),
        },
        exit_code=ExitCode.OK,
        secret_values=ctx.secret_values,
    )


def handle_config_disable(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    pid = args.provider.strip().lower()
    if ctx.registry.get(pid) is None:
        available = ", ".join(a.id for a in ctx.registry.all_adapters())
        emit_error(
            f"Unknown provider '{pid}' (available: {available})",
            exit_code=ExitCode.AUTH_OR_BALANCE,
            secret_values=ctx.secret_values,
        )
    updated = set_provider_disabled(ctx.config.config_file, pid, disabled=True)
    ctx.config.disabled_providers = set(updated)
    emit_json(
        {
            "ok": True,
            "provider": pid,
            "enabled": False,
            "disabled_providers": updated,
            "config_file": str(ctx.config.config_file),
        },
        exit_code=ExitCode.OK,
        secret_values=ctx.secret_values,
    )


def handle_config_set_priority(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    if args.clear:
        updated = set_provider_priority(ctx.config.config_file, [])
        ctx.config.provider_priority = updated
        emit_json(
            {
                "ok": True,
                "provider_priority": updated,
                "config_file": str(ctx.config.config_file),
            },
            exit_code=ExitCode.OK,
            secret_values=ctx.secret_values,
        )
        return

    parsed: list[str] = []
    for raw in args.providers or []:
        for part in str(raw).split(","):
            pid = part.strip().lower()
            if pid:
                parsed.append(pid)

    if not parsed:
        emit_error(
            "Provide at least one provider ID (e.g. `searchmux config set-priority keenable,tavily`) or pass --clear",
            exit_code=ExitCode.AUTH_OR_BALANCE,
            secret_values=ctx.secret_values,
        )

    available = ", ".join(a.id for a in ctx.registry.all_adapters())
    for pid in parsed:
        if ctx.registry.get(pid) is None:
            emit_error(
                f"Unknown provider '{pid}' (available: {available})",
                exit_code=ExitCode.AUTH_OR_BALANCE,
                secret_values=ctx.secret_values,
            )

    updated = set_provider_priority(ctx.config.config_file, parsed)
    ctx.config.provider_priority = updated
    emit_json(
        {
            "ok": True,
            "provider_priority": updated,
            "config_file": str(ctx.config.config_file),
        },
        exit_code=ExitCode.OK,
        secret_values=ctx.secret_values,
    )


def handle_config_show(_args: argparse.Namespace, ctx: RuntimeContext) -> None:
    keys_status = []
    provider_policies = []
    for adapter in ctx.registry.all_adapters():
        m = adapter.manifest
        key_val = m.auth.api_key()
        effective_allow_paid = ctx.config.is_paid_allowed(m.id)
        policy = ctx.config.providers.get(m.id)
        q_status = get_quota_status(m, store=ctx.store, allow_paid=effective_allow_paid)
        keys_status.append(
            {
                "provider": m.id,
                "enabled": m.id not in ctx.config.disabled_providers,
                "configured": m.auth.is_configured(),
                "has_key": bool(key_val),
                "masked": mask_secret(key_val) if key_val else None,
                "supports_anonymous": m.auth.supports_anonymous(),
            }
        )
        provider_policies.append(
            {
                "provider": m.id,
                "currency": m.pricing.currency,
                "free_quota": q_status["account"],
                "anonymous_quota": q_status["anonymous"],
                "period": q_status["period"],
                "unit": q_status["unit"],
                "limit": q_status["limit"],
                "used": q_status["used"],
                "remaining": q_status["remaining"],
                "allow_paid": effective_allow_paid,
                "allow_paid_override": policy.allow_paid if policy is not None else None,
                "consume_order": q_status["consume_order"],
                **({"warning": q_status["warning"]} if "warning" in q_status else {}),
            }
        )

    emit_json(
        {
            "ok": True,
            "paths": {
                "config_dir": str(ctx.config.config_dir),
                "config_file": str(ctx.config.config_file),
                "config_file_exists": ctx.config.config_file.is_file(),
                "credentials_file": str(ctx.config.credentials_file),
                "credentials_file_exists": ctx.config.credentials_file.is_file(),
                "state_db": str(ctx.config.db_path),
            },
            "settings": {
                "default_region": ctx.config.default_region,
                "allow_paid": ctx.config.allow_paid,
                "provider_priority": list(ctx.config.provider_priority),
                "default_search_chain": list(ctx.config.default_search_chain),
                "default_fetch_chain": list(ctx.config.default_fetch_chain),
                "disabled_providers": sorted(ctx.config.disabled_providers),
                "fetch_cache_ttl_seconds": ctx.config.fetch_cache_ttl_seconds,
                "doctor_cache_ttl_seconds": ctx.config.doctor_cache_ttl_seconds,
            },
            "providers": provider_policies,
            "keys": keys_status,
        },
        exit_code=ExitCode.OK,
        secret_values=ctx.secret_values,
    )
