"""Meta & diagnostic commands: `searchmux providers`, `searchmux usage`, `searchmux doctor`, `searchmux guide`."""

from __future__ import annotations

import argparse

from searchmux.cli.cmd_search import _ci_choice
from searchmux.cli.context import RuntimeContext
from searchmux.cli.output import emit_error, emit_json
from searchmux.core.doctor import run_doctor
from searchmux.core.models import ExitCode
from searchmux.core.pricing import get_quota_status, quota_unit_for_manifest

GUIDE_TEXT = """\
searchmux — 2-primitive search/fetch CLI (stdout=JSON, stderr=warnings)
Exit: 0=ok  2=empty  3=failed  4=auth/balance/disabled/input  5=paid_disabled
Default: omit -p -> search uses provider_priority or keyed-free -> keyless-free -> paid;
         fetch prefers the provider that surfaced the URL (affinity), then falls back.

Providers (free/cost | additional strengths):
  keenable  100k/mo w/ key   keyless /public too; fast batch fetch (up to 20 URLs), prompt/schema
  exa       $10/mo free      +best EN/tech/academic, semantic/category, similar/answer (op:answer,similar)
  yuanbao   2000/mo free     +fast REST, CN/WeChat, live cards Mode=1 (search only)
  tavily    1000 cr/mo free  +JS batch fetch & PDFs, map/crawl/research (op:map,crawl,research)
  anysearch 1000/day w/ key  20/day keyless; +20+ verticals (op:domains,sub-domains; pass -o tag=<sub_domain>)
  deepseek  ¥0.005/call      +flat bulk (-n 50), rich LLM summary (needs allow_paid=true)
  context7  1000/mo free     official code docs ONLY (excluded from auto search; pin -p context7)

Commands:
  searchmux search "q" [-p P|P1,P2] [-n 5] [--recency week] [--quality fast|deep] [-f json|md] [-o k=v] [--fanout] [--no-cache] [--free] [--raw]
  searchmux fetch URL [URL2...] [-p P|P1,P2] [-f json|md] [--max-chars N] [--offset N] [-o k=v] [--free] [--no-cache] [--raw]
  searchmux op [--all] | searchmux op <provider>.<op> [-o k=v]
  searchmux providers | doctor --direct | usage | config show | config set-priority <p1,p2>
Security: NEVER read credentials.toml; paid calls are gated by allow_paid in config.toml."""


def register_meta_parsers(subparsers: argparse._SubParsersAction) -> None:
    p_prov = subparsers.add_parser("providers", help="List built-in providers, capabilities, auth status, pricing, and health.")
    p_prov.add_argument("--capability", default=None, type=_ci_choice(("search", "fetch")), help="Filter by capability: search, fetch.")
    p_prov.add_argument("--region", default=None, type=_ci_choice(("cn", "global")), help="Filter by region: cn, global.")
    p_prov.add_argument("--enabled-only", dest="enabled_only", action="store_true", default=False, help="Only list enabled providers.")
    p_prov.set_defaults(handler=handle_providers)

    p_usage = subparsers.add_parser("usage", help="Summarize local usage ledger and estimated spend.")
    p_usage.add_argument("-p", "--provider", default=None, help="Filter usage by provider ID.")
    p_usage.add_argument("--days", default=30, type=int, help="Lookback window in days (default: 30).")
    p_usage.set_defaults(handler=handle_usage)

    p_doc = subparsers.add_parser("doctor", help="Run dual-channel DNS/TCP/HTTPS health probes and detect fake-IP proxies.")
    p_doc.add_argument("--direct", action="store_true", default=False, help="Probe direct channel (bypass proxy).")
    p_doc.add_argument("--proxy", action="store_true", default=False, help="Probe proxy channel.")
    p_doc.add_argument("-p", "--provider", dest="provider_id", default=None, help="Probe a single provider ID.")
    p_doc.add_argument("--no-cache", dest="no_cache", action="store_true", default=False, help="Ignore 10-minute probe cache.")
    p_doc.set_defaults(handler=handle_doctor)

    p_guide = subparsers.add_parser("guide", help="Print concise (<=20 lines) routing & capability cheat sheet.")
    p_guide.set_defaults(handler=handle_guide, needs_runtime=False)


def handle_providers(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    def _health(pid: str) -> dict[str, object] | None:
        out: dict[str, object] = {}
        for ch in ("direct", "proxy"):
            base_rec = ctx.store.get_health(pid, ch)
            search_rec = ctx.store.get_health(pid, f"{ch}:search")
            fetch_rec = ctx.store.get_health(pid, f"{ch}:fetch")
            if base_rec or search_rec or fetch_rec:
                rec_dict = base_rec.to_dict() if base_rec else (search_rec or fetch_rec).to_dict()  # type: ignore[union-attr]
                rec_dict["channel"] = ch
                if search_rec:
                    rec_dict["search_circuit_open"] = search_rec.to_dict()["circuit_open"]
                if fetch_rec:
                    rec_dict["fetch_circuit_open"] = fetch_rec.to_dict()["circuit_open"]
                out[ch] = rec_dict
        return out or None

    items = ctx.registry.list_summaries(
        capability=args.capability,
        region=args.region,
        disabled_providers=ctx.config.disabled_providers,
        provider_priority=ctx.config.provider_priority,
        enabled_only=args.enabled_only,
        health_lookup=_health,
        allow_paid_lookup=ctx.config.is_paid_allowed,
        quota_lookup=lambda m: get_quota_status(
            m,
            store=ctx.store,
            allow_paid=ctx.config.is_paid_allowed(m.id),
        ),
    )
    emit_json(
        {"ok": True, "count": len(items), "providers": items},
        exit_code=ExitCode.OK,
        secret_values=ctx.secret_values,
    )


def handle_usage(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    rows = ctx.store.query_usage(provider=args.provider, days=args.days)
    for row in rows:
        pid = str(row.get("provider") or "")
        adapter = ctx.registry.get(pid)
        stored_unit = str(row.get("quota_unit") or "").strip()
        row["quota_unit"] = stored_unit or (quota_unit_for_manifest(adapter.manifest) if adapter else "request")

    quotas = []
    if args.provider:
        adapter = ctx.registry.get(args.provider)
        manifests = [adapter.manifest] if adapter else []
    else:
        manifests = ctx.registry.all_manifests()
    for m in manifests:
        q = get_quota_status(m, store=ctx.store, allow_paid=ctx.config.is_paid_allowed(m.id))
        quotas.append({"provider": m.id, "currency": m.pricing.currency, **q})

    emit_json(
        {"ok": True, "days": args.days, "provider": args.provider, "usage": rows, "quotas": quotas},
        exit_code=ExitCode.OK,
        secret_values=ctx.secret_values,
    )


def handle_doctor(args: argparse.Namespace, ctx: RuntimeContext) -> None:
    skipped_disabled: list[str] = []
    if args.provider_id:
        adapter = ctx.registry.get(args.provider_id)
        if adapter is None:
            emit_error(
                f"Unknown provider '{args.provider_id}'",
                exit_code=ExitCode.AUTH_OR_BALANCE,
                secret_values=ctx.secret_values,
            )
        manifests = [adapter.manifest]
    else:
        all_m = ctx.registry.all_manifests()
        manifests = [m for m in all_m if m.id not in ctx.config.disabled_providers]
        skipped_disabled = sorted(m.id for m in all_m if m.id in ctx.config.disabled_providers)

    report = run_doctor(
        manifests,
        store=ctx.store,
        config=ctx.config,
        client_factory=ctx.client_factory,
        direct=args.direct,
        proxy=args.proxy,
        use_cache=not args.no_cache,
    )
    if skipped_disabled:
        report["skipped_disabled"] = skipped_disabled
    emit_json(
        report,
        exit_code=ExitCode.OK,
        secret_values=ctx.secret_values,
        warnings=report.get("warnings") or (),
    )


def handle_guide(_args: argparse.Namespace, _ctx: RuntimeContext | None) -> None:
    print(GUIDE_TEXT)
