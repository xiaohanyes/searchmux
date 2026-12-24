"""Runtime dual-channel network doctor (--direct / --proxy) with fake-IP detection."""

from __future__ import annotations

import concurrent.futures
import socket
import time
from typing import Any
from urllib.parse import urlsplit

from searchmux.core.config import AppConfig
from searchmux.core.http import HttpClientFactory, HttpError, detect_proxy_env
from searchmux.core.security import is_fake_ip, redact_url_userinfo
from searchmux.core.store import HealthRecord, StateStore
from searchmux.providers.manifest import ProviderManifest


def probe_provider(
    manifest: ProviderManifest,
    *,
    channel: str,
    store: StateStore,
    config: AppConfig,
    client_factory: HttpClientFactory,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Probe DNS, TCP, and HTTPS reachability for a single provider over 'direct' or 'proxy'."""
    now = time.time()
    if use_cache and config.doctor_cache_ttl_seconds > 0:
        cached = store.get_health(manifest.id, channel)
        if cached and cached.checked_at > 0 and (now - cached.checked_at) < config.doctor_cache_ttl_seconds:
            out = cached.to_dict(now=now)
            out["cached"] = True
            return out

    parts = urlsplit(manifest.base_url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    probe_url = f"{manifest.base_url}{manifest.probe_path}"
    direct = channel == "direct"
    timeout = min(manifest.timeouts.search, 6.0 if manifest.region == "cn" else 10.0)

    started = time.monotonic()
    dns_ok = False
    tcp_ok = False
    https_ok = False
    fake_ip_detected = False
    resolved_ips: list[str] = []
    error_msg: str | None = None

    # 1. DNS check
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        for _fam, _typ, _proto, _canon, sockaddr in infos:
            addr = str(sockaddr[0])
            if addr not in resolved_ips:
                resolved_ips.append(addr)
        dns_ok = bool(resolved_ips)
        fake_ip_detected = any(is_fake_ip(ip) for ip in resolved_ips)
    except OSError as exc:
        error_msg = f"DNS failed: {exc}"

    # 2. TCP check (meaningful for direct; skipped if proxy handles DNS/TCP)
    if direct and dns_ok:
        try:
            with socket.create_connection((host, port), timeout=min(timeout, 4.0)):
                tcp_ok = True
        except OSError as exc:
            error_msg = f"TCP {port} failed: {exc}"
    elif not direct:
        tcp_ok = dns_ok

    # 3. HTTPS check (any response < 500 or 401/403/405 proves TLS + endpoint reachability)
    if tcp_ok or not direct:
        try:
            with client_factory.create(timeout=timeout, direct=direct) as client:
                resp = client.head(probe_url)
                if resp.status_code == 405:
                    # Endpoint rejects HEAD -> still proves TLS + API routing works
                    https_ok = True
                else:
                    https_ok = resp.status_code < 500
                    if not https_ok:
                        error_msg = f"HTTPS returned {resp.status_code}"
                if not direct:
                    tcp_ok = True
        except HttpError as exc:
            error_msg = f"HTTPS probe failed: {exc}"

    latency_ms = int((time.monotonic() - started) * 1000)
    reachable = https_ok
    record: HealthRecord = store.save_probe_result(
        provider=manifest.id,
        channel=channel,
        reachable=reachable,
        dns_ok=dns_ok,
        tcp_ok=tcp_ok,
        https_ok=https_ok,
        is_fake_ip=fake_ip_detected,
        latency_ms=latency_ms,
        error=error_msg,
        circuit_threshold=config.circuit_breaker_threshold,
        circuit_seconds=config.circuit_breaker_seconds,
        now=now,
    )
    out = record.to_dict(now=now)
    out["cached"] = False
    out["resolved_ips"] = resolved_ips[:4]
    if fake_ip_detected and direct:
        out["warning"] = (
            "DNS returned fake-IP (198.18.x.x); system TUN/transparent proxy is active, "
            "so --direct reflects transparent proxy rather than true direct routing"
        )
    return out


def run_doctor(
    manifests: list[ProviderManifest],
    *,
    store: StateStore,
    config: AppConfig,
    client_factory: HttpClientFactory,
    direct: bool = False,
    proxy: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Run dual-channel probes across selected providers."""
    proxy_env = detect_proxy_env()
    if direct and not proxy:
        channels = ["direct"]
    elif proxy and not direct:
        channels = ["proxy"]
    else:
        channels = ["direct", "proxy"] if proxy_env else ["direct"]

    tasks = [(manifest, ch) for manifest in manifests for ch in channels]
    results: list[dict[str, Any]] = []
    if len(tasks) > 1:
        def _run_probe(pair: tuple[ProviderManifest, str]) -> dict[str, Any]:
            m, ch = pair
            return probe_provider(
                m,
                channel=ch,
                store=store,
                config=config,
                client_factory=client_factory,
                use_cache=use_cache,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(len(tasks), 8)) as pool:
            results = list(pool.map(_run_probe, tasks))
    else:
        for manifest, ch in tasks:
            results.append(
                probe_provider(
                    manifest,
                    channel=ch,
                    store=store,
                    config=config,
                    client_factory=client_factory,
                    use_cache=use_cache,
                )
            )

    any_fake_ip = any(bool(res.get("is_fake_ip")) for res in results)

    warnings: list[str] = []
    if any_fake_ip:
        warnings.append(
            "Detected 198.18.x.x fake-IP DNS answers: a transparent TUN proxy (e.g. sing-box/v2rayN/Clash) "
            "is intercepting DNS/TCP on this machine."
        )
    if "proxy" in channels and not proxy_env:
        warnings.append("Requested --proxy probe, but no HTTP_PROXY/HTTPS_PROXY/ALL_PROXY env vars are set.")

    return {
        "ok": True,
        "channels": channels,
        "proxy_env": {k: redact_url_userinfo(v) for k, v in proxy_env.items()},
        "warnings": warnings,
        "probes": results,
    }
