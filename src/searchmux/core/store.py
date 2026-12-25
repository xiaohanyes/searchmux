"""Single SQLite (WAL) local state store: usage ledger, fetch cache, health & circuit breaker."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _calendar_period_start(period: str, ts: float) -> float:
    """Return UTC calendar day or calendar month start timestamp for `ts`."""
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    if period == "day":
        return datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc).timestamp()
    return datetime(dt.year, dt.month, 1, tzinfo=timezone.utc).timestamp()


@dataclass(slots=True)
class CachedFetch:
    url: str
    provider: str
    title: str
    content: str
    original_length: int
    fetched_at: float
    meta: dict[str, Any] | None = None


@dataclass(slots=True)
class HealthRecord:
    provider: str
    channel: str
    reachable: bool
    dns_ok: bool
    tcp_ok: bool
    https_ok: bool
    is_fake_ip: bool
    latency_ms: int
    error: str | None
    checked_at: float
    consecutive_failures: int
    circuit_open_until: float

    def to_dict(self, *, now: float | None = None) -> dict[str, Any]:
        ts = time.time() if now is None else now
        return {
            "provider": self.provider,
            "channel": self.channel,
            "reachable": self.reachable,
            "dns_ok": self.dns_ok,
            "tcp_ok": self.tcp_ok,
            "https_ok": self.https_ok,
            "is_fake_ip": self.is_fake_ip,
            "latency_ms": self.latency_ms,
            "error": self.error,
            "checked_at": int(self.checked_at),
            "consecutive_failures": self.consecutive_failures,
            "circuit_open": self.circuit_open_until > ts,
        }


class StateStore:
    """Concurrency-safe SQLite store for ledger, URL fetch cache, and provider health."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        self._last_origin_prune: float = 0.0
        self._last_search_cache_prune: float = 0.0
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS usage_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    provider TEXT NOT NULL,
                    op TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    ok INTEGER NOT NULL,
                    latency_ms INTEGER NOT NULL,
                    cost_amount REAL NOT NULL,
                    cost_currency TEXT NOT NULL,
                    estimated INTEGER NOT NULL DEFAULT 1,
                    quota_units REAL NOT NULL DEFAULT 1.0,
                    quota_unit TEXT NOT NULL DEFAULT '',
                    target TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_usage_provider_ts
                    ON usage_ledger(provider, ts);

                CREATE TABLE IF NOT EXISTS fetch_cache (
                    url_hash TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    original_length INTEGER NOT NULL,
                    fetched_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_fetch_cache_expires
                    ON fetch_cache(expires_at);

                CREATE TABLE IF NOT EXISTS health_state (
                    provider TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    reachable INTEGER NOT NULL DEFAULT 1,
                    dns_ok INTEGER NOT NULL DEFAULT 1,
                    tcp_ok INTEGER NOT NULL DEFAULT 1,
                    https_ok INTEGER NOT NULL DEFAULT 1,
                    is_fake_ip INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    checked_at REAL NOT NULL DEFAULT 0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    circuit_open_until REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (provider, channel)
                );

                CREATE TABLE IF NOT EXISTS url_origins (
                    url_norm TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (url_norm, provider)
                );
                CREATE INDEX IF NOT EXISTS idx_url_origins_updated_at
                    ON url_origins(updated_at);

                CREATE TABLE IF NOT EXISTS search_cache (
                    cache_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    cached_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_search_cache_expires
                    ON search_cache(expires_at);
                """
            )
            # Transparent migration for existing SQLite databases created before quota_units / quota_unit / meta_json existed
            cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(usage_ledger)").fetchall()}
            if "quota_units" not in cols:
                conn.execute("ALTER TABLE usage_ledger ADD COLUMN quota_units REAL NOT NULL DEFAULT 1.0")
            if "quota_unit" not in cols:
                conn.execute("ALTER TABLE usage_ledger ADD COLUMN quota_unit TEXT NOT NULL DEFAULT ''")
            fcols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(fetch_cache)").fetchall()}
            if "meta_json" not in fcols:
                conn.execute("ALTER TABLE fetch_cache ADD COLUMN meta_json TEXT")

    # ---- usage ledger -------------------------------------------------
    def record_usage(
        self,
        *,
        provider: str,
        op: str,
        mode: str,
        ok: bool,
        latency_ms: int,
        cost_amount: float,
        cost_currency: str,
        estimated: bool = True,
        quota_units: float = 1.0,
        quota_unit: str = "",
        target: str = "",
        ts: float | None = None,
    ) -> None:
        now = time.time() if ts is None else ts
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO usage_ledger
                    (ts, provider, op, mode, ok, latency_ms, cost_amount, cost_currency, estimated, quota_units, quota_unit, target)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    provider,
                    op,
                    mode,
                    1 if ok else 0,
                    int(latency_ms),
                    float(cost_amount),
                    cost_currency,
                    1 if estimated else 0,
                    float(quota_units) if ok else 0.0,
                    str(quota_unit or ""),
                    target[:256],
                ),
            )

    def count_recent_usage(
        self,
        provider: str,
        *,
        period: str,
        mode: str | None = None,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else now
        since = _calendar_period_start(period, ts)
        with self._connect() as conn:
            if mode:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM usage_ledger
                    WHERE provider = ? AND mode = ? AND ok = 1 AND ts >= ?
                    """,
                    (provider, mode, since),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM usage_ledger
                    WHERE provider = ? AND ok = 1 AND ts >= ?
                    """,
                    (provider, since),
                ).fetchone()
        return int(row["cnt"]) if row else 0

    def sum_recent_quota_units(
        self,
        provider: str,
        *,
        period: str,
        mode: str | None = None,
        quota_unit: str | None = None,
        include_legacy_empty: bool = True,
        now: float | None = None,
    ) -> float:
        """Sum consumed quota units (requests, credits, or native currency) within the current UTC calendar day/month."""
        ts = time.time() if now is None else now
        since = _calendar_period_start(period, ts)
        clauses = ["provider = ?", "ok = 1", "ts >= ?"]
        params: list[Any] = [provider, since]
        if mode:
            clauses.append("mode = ?")
            params.append(mode)
        if quota_unit:
            if include_legacy_empty:
                clauses.append("(quota_unit = ? OR quota_unit = '')")
            else:
                clauses.append("quota_unit = ?")
            params.append(quota_unit)
        sql = f"SELECT COALESCE(SUM(quota_units), 0.0) AS units FROM usage_ledger WHERE {' AND '.join(clauses)}"
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
        return float(row["units"]) if row and row["units"] is not None else 0.0

    def query_usage(
        self,
        *,
        provider: str | None = None,
        days: int = 30,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        ts = time.time() if now is None else now
        since = ts - max(1, days) * 86400.0
        sql = """
            SELECT
                provider,
                op,
                mode,
                cost_currency,
                quota_unit,
                COUNT(*) AS calls,
                SUM(ok) AS ok_calls,
                ROUND(AVG(latency_ms), 1) AS avg_latency_ms,
                ROUND(SUM(quota_units), 4) AS quota_units,
                ROUND(SUM(cost_amount), 6) AS total_cost
            FROM usage_ledger
            WHERE ts >= ?
        """
        params: list[Any] = [since]
        if provider:
            sql += " AND provider = ?"
            params.append(provider.strip().lower())
        sql += " GROUP BY provider, op, mode, cost_currency, quota_unit ORDER BY provider, op, mode, quota_unit"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    # ---- fetch cache --------------------------------------------------
    @staticmethod
    def _url_hash(url: str) -> str:
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    def get_cached_fetch(
        self,
        url: str,
        *,
        cache_key: str | None = None,
        now: float | None = None,
    ) -> CachedFetch | None:
        ts = time.time() if now is None else now
        key = self._url_hash(cache_key if cache_key is not None else url)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT url, provider, title, content, original_length, fetched_at, meta_json
                FROM fetch_cache
                WHERE url_hash = ? AND expires_at > ?
                """,
                (key, ts),
            ).fetchone()
        if row is None:
            return None
        meta: dict[str, Any] | None = None
        if row["meta_json"]:
            try:
                parsed_meta = json.loads(str(row["meta_json"]))
                if isinstance(parsed_meta, dict):
                    meta = parsed_meta
            except ValueError:
                meta = None
        return CachedFetch(
            url=str(row["url"]),
            provider=str(row["provider"]),
            title=str(row["title"]),
            content=str(row["content"]),
            original_length=int(row["original_length"]),
            fetched_at=float(row["fetched_at"]),
            meta=meta,
        )

    def put_cached_fetch(
        self,
        *,
        url: str,
        provider: str,
        title: str,
        content: str,
        original_length: int | None = None,
        ttl_seconds: int,
        cache_key: str | None = None,
        meta: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> None:
        if ttl_seconds <= 0:
            return
        ts = time.time() if now is None else now
        key = self._url_hash(cache_key if cache_key is not None else url)
        orig_len = len(content) if original_length is None else int(original_length)
        meta_json = json.dumps(meta, ensure_ascii=False) if meta else None
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO fetch_cache
                    (url_hash, url, provider, title, content, original_length, fetched_at, expires_at, meta_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(url_hash) DO UPDATE SET
                    url = excluded.url,
                    provider = excluded.provider,
                    title = excluded.title,
                    content = excluded.content,
                    original_length = excluded.original_length,
                    fetched_at = excluded.fetched_at,
                    expires_at = excluded.expires_at,
                    meta_json = excluded.meta_json
                """,
                (key, url, provider, title, content, orig_len, ts, ts + ttl_seconds, meta_json),
            )

    # ---- search cache -------------------------------------------------
    def get_cached_search(
        self,
        cache_key: str,
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if not cache_key:
            return None
        ts = time.time() if now is None else now
        key = self._url_hash(cache_key)
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT provider, mode, payload_json, cached_at
                    FROM search_cache
                    WHERE cache_key = ? AND expires_at > ?
                    """,
                    (key, ts),
                ).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        try:
            payload = json.loads(str(row["payload_json"]))
            if not isinstance(payload, dict):
                return None
        except ValueError:
            return None
        return {
            "provider": str(row["provider"]),
            "mode": str(row["mode"]),
            "payload": payload,
            "cached_at": float(row["cached_at"]),
        }

    def put_cached_search(
        self,
        *,
        cache_key: str,
        provider: str,
        mode: str,
        payload: dict[str, Any],
        ttl_seconds: int,
        now: float | None = None,
    ) -> None:
        if not cache_key or ttl_seconds <= 0:
            return
        ts = time.time() if now is None else now
        key = self._url_hash(cache_key)
        payload_json = json.dumps(payload, ensure_ascii=False)
        try:
            with self._write_lock, self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO search_cache
                        (cache_key, provider, mode, payload_json, cached_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        provider = excluded.provider,
                        mode = excluded.mode,
                        payload_json = excluded.payload_json,
                        cached_at = excluded.cached_at,
                        expires_at = excluded.expires_at
                    """,
                    (key, provider, mode, payload_json, ts, ts + ttl_seconds),
                )
                if ts - self._last_search_cache_prune >= 300.0:
                    conn.execute("DELETE FROM search_cache WHERE expires_at <= ?", (ts,))
                    self._last_search_cache_prune = ts
        except sqlite3.OperationalError:
            return

    # ---- health & circuit breaker -------------------------------------
    def get_health(self, provider: str, channel: str) -> HealthRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM health_state WHERE provider = ? AND channel = ?",
                (provider, channel),
            ).fetchone()
        if row is None:
            return None
        return HealthRecord(
            provider=str(row["provider"]),
            channel=str(row["channel"]),
            reachable=bool(row["reachable"]),
            dns_ok=bool(row["dns_ok"]),
            tcp_ok=bool(row["tcp_ok"]),
            https_ok=bool(row["https_ok"]),
            is_fake_ip=bool(row["is_fake_ip"]),
            latency_ms=int(row["latency_ms"]),
            error=row["error"],
            checked_at=float(row["checked_at"]),
            consecutive_failures=int(row["consecutive_failures"]),
            circuit_open_until=float(row["circuit_open_until"]),
        )

    def save_probe_result(
        self,
        *,
        provider: str,
        channel: str,
        reachable: bool,
        dns_ok: bool,
        tcp_ok: bool,
        https_ok: bool,
        is_fake_ip: bool,
        latency_ms: int,
        error: str | None,
        circuit_threshold: int = 3,
        circuit_seconds: int = 300,
        now: float | None = None,
    ) -> HealthRecord:
        ts = time.time() if now is None else now
        with self._write_lock:
            existing = self.get_health(provider, channel)
            failures = 0 if reachable else ((existing.consecutive_failures if existing else 0) + 1)
            open_until = ts + circuit_seconds if (not reachable and failures >= circuit_threshold) else 0.0
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO health_state
                        (provider, channel, reachable, dns_ok, tcp_ok, https_ok, is_fake_ip,
                         latency_ms, error, checked_at, consecutive_failures, circuit_open_until)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(provider, channel) DO UPDATE SET
                        reachable = excluded.reachable,
                        dns_ok = excluded.dns_ok,
                        tcp_ok = excluded.tcp_ok,
                        https_ok = excluded.https_ok,
                        is_fake_ip = excluded.is_fake_ip,
                        latency_ms = excluded.latency_ms,
                        error = excluded.error,
                        checked_at = excluded.checked_at,
                        consecutive_failures = excluded.consecutive_failures,
                        circuit_open_until = excluded.circuit_open_until
                    """,
                    (
                        provider,
                        channel,
                        1 if reachable else 0,
                        1 if dns_ok else 0,
                        1 if tcp_ok else 0,
                        1 if https_ok else 0,
                        1 if is_fake_ip else 0,
                        int(latency_ms),
                        error,
                        ts,
                        failures,
                        open_until,
                    ),
                )
            return self.get_health(provider, channel)  # type: ignore[return-value]

    @staticmethod
    def _circuit_channel(channel: str, op_kind: str | None = None) -> str:
        if op_kind:
            return f"{channel}:{op_kind}"
        return channel

    def record_call_outcome(
        self,
        *,
        provider: str,
        channel: str,
        ok: bool,
        op_kind: str | None = None,
        threshold: int = 3,
        open_seconds: int = 300,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else now
        ch_key = self._circuit_channel(channel, op_kind)
        with self._write_lock:
            existing = self.get_health(provider, ch_key)
            failures = 0 if ok else ((existing.consecutive_failures if existing else 0) + 1)
            open_until = ts + open_seconds if (not ok and failures >= threshold) else 0.0
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO health_state
                        (provider, channel, reachable, checked_at, consecutive_failures, circuit_open_until)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(provider, channel) DO UPDATE SET
                        reachable = CASE WHEN excluded.consecutive_failures = 0 THEN 1 ELSE health_state.reachable END,
                        consecutive_failures = excluded.consecutive_failures,
                        circuit_open_until = excluded.circuit_open_until
                    """,
                    (provider, ch_key, 1 if ok else 0, existing.checked_at if existing else 0.0, failures, open_until),
                )
                # Keep base channel healthy when an op succeeds (clears stale base-channel circuit)
                if ok and op_kind is not None:
                    conn.execute(
                        """
                        UPDATE health_state
                        SET reachable = 1, consecutive_failures = 0, circuit_open_until = 0
                        WHERE provider = ? AND channel = ?
                        """,
                        (provider, channel),
                    )

    def is_circuit_open(
        self,
        provider: str,
        channel: str,
        *,
        op_kind: str | None = None,
        now: float | None = None,
    ) -> bool:
        ts = time.time() if now is None else now
        if op_kind:
            op_rec = self.get_health(provider, self._circuit_channel(channel, op_kind))
            if op_rec and op_rec.circuit_open_until > ts:
                return True
        rec = self.get_health(provider, channel)
        return bool(rec and rec.circuit_open_until > ts)

    # ---- search-to-fetch URL origin hints (best-effort, multi-agent safe) ---
    def record_url_origins(
        self,
        entries: list[tuple[str, str]],
        *,
        ttl_seconds: int = 7200,
        now: float | None = None,
    ) -> None:
        """Record (url_norm, provider) pairs in one short transaction; never fail main flow on lock contention."""
        if not entries or ttl_seconds <= 0:
            return
        ts = time.time() if now is None else now
        deduped = list(dict.fromkeys((u, p) for u, p in entries if u and p))
        if not deduped:
            return
        rows = [(u, p, ts) for u, p in deduped]
        try:
            with self._write_lock, self._connect() as conn:
                conn.executemany(
                    """
                    INSERT INTO url_origins (url_norm, provider, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(url_norm, provider) DO UPDATE SET
                        updated_at = excluded.updated_at
                    """,
                    rows,
                )
                # Throttled index-backed cleanup of expired hints (at most once per 5 min per process)
                if ts - self._last_origin_prune >= 300.0:
                    conn.execute("DELETE FROM url_origins WHERE updated_at < ?", (ts - ttl_seconds,))
                    self._last_origin_prune = ts
        except sqlite3.OperationalError:
            # Hints are strictly best-effort; never interrupt search if another agent holds a brief write lock
            return

    def get_url_origins(
        self,
        url_norm: str,
        *,
        ttl_seconds: int = 7200,
        now: float | None = None,
    ) -> list[str]:
        """Return recent providers that surfaced `url_norm`, ordered newest-first."""
        if not url_norm or ttl_seconds <= 0:
            return []
        ts = time.time() if now is None else now
        cutoff = ts - ttl_seconds
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT provider FROM url_origins
                    WHERE url_norm = ? AND updated_at >= ?
                    ORDER BY updated_at DESC
                    """,
                    (url_norm, cutoff),
                ).fetchall()
            return [str(r["provider"]) for r in rows]
        except sqlite3.OperationalError:
            return []

    def get_url_origins_many(
        self,
        url_norms: list[str],
        *,
        ttl_seconds: int = 7200,
        now: float | None = None,
    ) -> dict[str, list[str]]:
        """Batch lookup recent search origins for multiple normalized URLs in a single query."""
        unique = list(dict.fromkeys(u for u in url_norms if u))
        if not unique or ttl_seconds <= 0:
            return {}
        ts = time.time() if now is None else now
        cutoff = ts - ttl_seconds
        out: dict[str, list[str]] = {}
        try:
            with self._connect() as conn:
                # Chunk IN-clause to stay well below SQLite's parameter limit
                for i in range(0, len(unique), 200):
                    chunk = unique[i : i + 200]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"""
                        SELECT url_norm, provider FROM url_origins
                        WHERE url_norm IN ({placeholders}) AND updated_at >= ?
                        ORDER BY updated_at DESC
                        """,
                        (*chunk, cutoff),
                    ).fetchall()
                    for r in rows:
                        out.setdefault(str(r["url_norm"]), []).append(str(r["provider"]))
            return out
        except sqlite3.OperationalError:
            return {}
