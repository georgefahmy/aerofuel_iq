#!/usr/bin/env python3
"""
airnav_guard.py
Cross-worker SQLite-backed rate limiter, global budget tracker, singleflight
request coalescer, and circuit breaker for AirNav upstream requests.
"""

from __future__ import annotations

import email.utils
import os
import random
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Optional

try:
    from .db import connect_db, get_db_lock
except ImportError:
    from db import connect_db, get_db_lock

DEFAULT_CACHE_TTL = int(os.environ.get("AIRNAV_CACHE_TTL", "259200"))  # 72 hours
DEFAULT_NEGATIVE_CACHE_TTL = int(os.environ.get("AIRNAV_NEGATIVE_CACHE_TTL", "604800"))  # 7 days
DEFAULT_REFRESH_COOLDOWN = int(os.environ.get("AIRNAV_REFRESH_COOLDOWN", "21600"))  # 6 hours
DEFAULT_ROUTE_CACHE_TTL = int(os.environ.get("AIRNAV_ROUTE_CACHE_TTL", "86400"))  # Deprecated (AirNav routing retired)
DEFAULT_MIN_REQUEST_DELAY = float(os.environ.get("AIRNAV_MIN_REQUEST_DELAY", "2.0"))
DEFAULT_GLOBAL_MAX_PER_MINUTE = int(os.environ.get("AIRNAV_GLOBAL_MAX_PER_MINUTE", "15"))
DEFAULT_GLOBAL_MAX_PER_HOUR = int(os.environ.get("AIRNAV_GLOBAL_MAX_PER_HOUR", "250"))
DEFAULT_IP_WINDOW_SECONDS = int(os.environ.get("AIRNAV_IP_WINDOW_SECONDS", "600"))  # 10 minutes
DEFAULT_IP_LIVE_LIMIT = int(os.environ.get("AIRNAV_IP_LIVE_LIMIT", "10"))
DEFAULT_IP_ROUTE_LIMIT = int(os.environ.get("AIRNAV_IP_ROUTE_LIMIT", "5"))  # Deprecated (AirNav routing retired)
DEFAULT_SYNC_MIN_DELAY = float(os.environ.get("AIRNAV_SYNC_MIN_DELAY", "1.5"))
DEFAULT_SYNC_MAX_BATCH = int(os.environ.get("AIRNAV_SYNC_MAX_BATCH", "25"))
DEFAULT_MAX_QUEUE_WAIT_SECONDS = float(os.environ.get("AIRNAV_MAX_QUEUE_WAIT_SECONDS", "4.0"))

_BACKOFF_SCHEDULE = (300, 900, 3600)


class AirNavGuardBlocked(RuntimeError):
    """Raised when an AirNav upstream call is blocked by guardrails."""

    def __init__(self, message: str, retry_after: int = 60, code: str = "blocked"):
        super().__init__(message)
        self.reason = message
        self.retry_after = max(1, int(retry_after or 1))
        self.code = code


class AirNavCircuitOpenError(AirNavGuardBlocked):
    """Raised when the AirNav circuit breaker is open."""

    def __init__(self, message: str, retry_after: int = 300):
        super().__init__(message, retry_after=retry_after, code="circuit_open")


class AirNavBudgetExceededError(AirNavGuardBlocked):
    """Raised when the global or per-IP AirNav request budget is exhausted."""

    def __init__(self, message: str, retry_after: int = 60, code: str = "global_budget"):
        super().__init__(message, retry_after=retry_after, code=code)


class AirNavUpstreamStatusError(RuntimeError):
    """Raised when AirNav responds with 429, 403, or 5xx and retries must stop."""

    def __init__(self, message: str, status_code: int, retry_after: Optional[int] = None):
        super().__init__(message)
        self.status_code = int(status_code)
        self.retry_after = retry_after


def parse_retry_after(value: Optional[str]) -> Optional[int]:
    """Parse HTTP Retry-After header (seconds or HTTP-date), clamped to [1, 7200]."""
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        secs = int(float(raw))
        return max(1, min(secs, 7200))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(raw)
        if dt is not None:
            delta = int(dt.timestamp() - time.time())
            return max(1, min(delta, 7200))
    except Exception:
        pass
    return None


class AirNavGuard:
    """
    SQLite-coordinated guardrail manager shared across Gunicorn workers and threads.
    """

    def __init__(
        self,
        db_path: str,
        min_request_delay: Optional[float] = None,
        global_max_per_minute: Optional[int] = None,
        global_max_per_hour: Optional[int] = None,
        ip_window_seconds: Optional[int] = None,
        ip_live_limit: Optional[int] = None,
        ip_route_limit: Optional[int] = None,
        jitter_max: float = 0.35,
        max_queue_wait: Optional[float] = None,
    ):
        self.db_path = os.path.abspath(db_path)
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)

        self.min_request_delay = float(
            DEFAULT_MIN_REQUEST_DELAY if min_request_delay is None else min_request_delay
        )
        self.global_max_per_minute = int(
            DEFAULT_GLOBAL_MAX_PER_MINUTE if global_max_per_minute is None else global_max_per_minute
        )
        self.global_max_per_hour = int(
            DEFAULT_GLOBAL_MAX_PER_HOUR if global_max_per_hour is None else global_max_per_hour
        )
        self.ip_window_seconds = int(
            DEFAULT_IP_WINDOW_SECONDS if ip_window_seconds is None else ip_window_seconds
        )
        self.ip_live_limit = int(
            DEFAULT_IP_LIVE_LIMIT if ip_live_limit is None else ip_live_limit
        )
        self.ip_route_limit = int(
            DEFAULT_IP_ROUTE_LIMIT if ip_route_limit is None else ip_route_limit
        )
        self.jitter_max = max(0.0, float(jitter_max))
        self.max_queue_wait = float(
            DEFAULT_MAX_QUEUE_WAIT_SECONDS if max_queue_wait is None else max_queue_wait
        )
        self._thread_lock = get_db_lock(self.db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return connect_db(self.db_path)

    def _init_db(self) -> None:
        with self._thread_lock:
            conn = self._connect()
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS kv_state ("
                    "key TEXT PRIMARY KEY, "
                    "value TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS outbound_requests ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "ts REAL NOT NULL, "
                    "endpoint TEXT NOT NULL, "
                    "target TEXT NOT NULL, "
                    "status_code INTEGER, "
                    "ok INTEGER NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_outbound_ts ON outbound_requests(ts)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ip_events ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "ip TEXT NOT NULL, "
                    "bucket TEXT NOT NULL, "
                    "ts REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ip_events ON ip_events(ip, bucket, ts)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS inflight_locks ("
                    "lock_key TEXT PRIMARY KEY, "
                    "owner TEXT NOT NULL, "
                    "expires_at REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS outbound_reservations ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "ts REAL NOT NULL, "
                    "endpoint TEXT NOT NULL, "
                    "target TEXT NOT NULL, "
                    "expires_at REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_outbound_res_ts "
                    "ON outbound_reservations(ts, expires_at)"
                )
            finally:
                conn.close()

    @contextmanager
    def _write_tx(self):
        with self._thread_lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()

    @staticmethod
    def _get_kv(conn: sqlite3.Connection, key: str, default: str = "") -> str:
        row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    @staticmethod
    def _set_kv(conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO kv_state(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )

    @staticmethod
    def _inc_kv(conn: sqlite3.Connection, key: str, delta: int = 1) -> int:
        row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
        cur = int(row[0]) if row else 0
        new_val = cur + delta
        conn.execute(
            "INSERT INTO kv_state(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(new_val)),
        )
        return new_val

    def check_circuit(self) -> tuple[bool, int, str]:
        """Return (is_open, retry_after_seconds, reason)."""
        now = time.time()
        conn = self._connect()
        try:
            open_until = float(self._get_kv(conn, "circuit_open_until", "0") or 0)
            if open_until > now:
                reason = self._get_kv(conn, "circuit_reason", "Live fuel feed cooldown")
                return True, max(1, int(open_until - now + 0.999)), reason
            return False, 0, ""
        finally:
            conn.close()

    def check_and_consume_ip_budget(self, ip: str, bucket: str = "airport") -> tuple[bool, int]:
        """Enforce per-IP rate limit for live AirNav cache-miss or route requests."""
        clean_ip = (ip or "unknown").strip()[:128] or "unknown"
        clean_bucket = (bucket or "airport").strip().lower()
        limit = self.ip_route_limit if clean_bucket == "route" else self.ip_live_limit
        if limit <= 0:
            return True, 0

        now = time.time()
        window_start = now - self.ip_window_seconds
        prune_before = now - max(7200, self.ip_window_seconds * 2)

        with self._write_tx() as conn:
            conn.execute("DELETE FROM ip_events WHERE ts < ?", (prune_before,))
            rows = conn.execute(
                "SELECT ts FROM ip_events WHERE ip = ? AND bucket = ? AND ts >= ? ORDER BY ts ASC",
                (clean_ip, clean_bucket, window_start),
            ).fetchall()
            if len(rows) >= limit:
                self._inc_kv(conn, "rate_limited_ips", 1)
                oldest_ts = float(rows[0][0])
                retry_after = max(1, int((oldest_ts + self.ip_window_seconds) - now + 0.999))
                return False, retry_after
            conn.execute(
                "INSERT INTO ip_events(ip, bucket, ts) VALUES (?, ?, ?)",
                (clean_ip, clean_bucket, now),
            )
            return True, 0

    def acquire_upstream_slot(
        self,
        endpoint: str,
        target: str,
        min_delay: Optional[float] = None,
        max_queue_wait: Optional[float] = None,
    ) -> float:
        """
        Check circuit breaker, combined live+reserved global budgets, and pacing queue wait;
        reserve a spaced upstream slot atomically and sleep outside the DB lock if needed.
        """
        delay = max(self.min_request_delay, float(min_delay or 0.0))
        wait_limit = self.max_queue_wait if max_queue_wait is None else float(max_queue_wait)
        clean_ep = str(endpoint)[:64]
        clean_target = str(target)[:64]
        scheduled = 0.0
        now = time.time()
        blocked_exc: Optional[AirNavGuardBlocked] = None

        with self._write_tx() as conn:
            open_until = float(self._get_kv(conn, "circuit_open_until", "0") or 0)
            if open_until > now:
                retry_after = max(1, int(open_until - now + 0.999))
                reason = self._get_kv(conn, "circuit_reason", "upstream cooldown")
                blocked_exc = AirNavCircuitOpenError(
                    f"Live fuel feed temporarily cooling down ({reason}); retry in {retry_after}s",
                    retry_after=retry_after,
                )
            else:
                conn.execute("DELETE FROM outbound_reservations WHERE expires_at <= ?", (now,))

                if self.global_max_per_minute > 0:
                    min_rows = conn.execute(
                        "SELECT ts FROM outbound_requests WHERE ts >= ? ORDER BY ts ASC",
                        (now - 60.0,),
                    ).fetchall()
                    res_min_rows = conn.execute(
                        "SELECT ts FROM outbound_reservations WHERE ts >= ? AND expires_at > ? ORDER BY ts ASC",
                        (now - 60.0, now),
                    ).fetchall()
                    combined_min = sorted(float(r[0]) for r in (min_rows + res_min_rows))
                    if len(combined_min) >= self.global_max_per_minute:
                        self._inc_kv(conn, "budget_rejects", 1)
                        oldest = combined_min[0]
                        retry_after = max(1, int((oldest + 60.0) - now + 0.999))
                        blocked_exc = AirNavBudgetExceededError(
                            f"Live fuel lookup per-minute budget exhausted ({self.global_max_per_minute}/min)",
                            retry_after=retry_after,
                            code="global_budget",
                        )

                if blocked_exc is None and self.global_max_per_hour > 0:
                    hr_rows = conn.execute(
                        "SELECT ts FROM outbound_requests WHERE ts >= ? ORDER BY ts ASC",
                        (now - 3600.0,),
                    ).fetchall()
                    res_hr_rows = conn.execute(
                        "SELECT ts FROM outbound_reservations WHERE ts >= ? AND expires_at > ? ORDER BY ts ASC",
                        (now - 3600.0, now),
                    ).fetchall()
                    combined_hr = sorted(float(r[0]) for r in (hr_rows + res_hr_rows))
                    if len(combined_hr) >= self.global_max_per_hour:
                        self._inc_kv(conn, "budget_rejects", 1)
                        oldest = combined_hr[0]
                        retry_after = max(1, int((oldest + 3600.0) - now + 0.999))
                        blocked_exc = AirNavBudgetExceededError(
                            f"Live fuel lookup hourly budget exhausted ({self.global_max_per_hour}/hr)",
                            retry_after=retry_after,
                            code="global_budget",
                        )

                if blocked_exc is None:
                    next_allowed = float(self._get_kv(conn, "next_allowed_at", "0") or 0)
                    scheduled = max(now, next_allowed)
                    planned_wait = max(0.0, scheduled - now)
                    if wait_limit >= 0 and planned_wait > wait_limit:
                        self._inc_kv(conn, "budget_rejects", 1)
                        blocked_exc = AirNavBudgetExceededError(
                            f"Live fuel lookup queue busy (estimated wait {planned_wait:.1f}s exceeds {wait_limit:.1f}s limit)",
                            retry_after=max(1, int(planned_wait + 0.999)),
                            code="queue_busy",
                        )
                    else:
                        jitter = (
                            random.uniform(0.0, self.jitter_max)
                            if (delay > 0 and self.jitter_max > 0)
                            else 0.0
                        )
                        self._set_kv(conn, "next_allowed_at", f"{scheduled + delay + jitter:.6f}")
                        conn.execute(
                            "INSERT INTO outbound_reservations(ts, endpoint, target, expires_at) VALUES (?, ?, ?, ?)",
                            (now, clean_ep, clean_target, scheduled + 60.0),
                        )

        if blocked_exc is not None:
            raise blocked_exc

        wait_seconds = max(0.0, scheduled - time.time())
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        return wait_seconds

    def record_upstream_result(
        self,
        endpoint: str,
        target: str,
        status_code: Optional[int],
        ok: bool,
        retry_after: Optional[int] = None,
        error_msg: str = "",
    ) -> None:
        """Record an outbound AirNav request, release its reservation, and update circuit breaker state."""
        now = time.time()
        prune_before = now - 7 * 86400
        clean_ep = str(endpoint)[:64]
        clean_target = str(target)[:64]

        with self._write_tx() as conn:
            conn.execute(
                "DELETE FROM outbound_reservations WHERE id = ("
                "SELECT id FROM outbound_reservations WHERE endpoint = ? AND target = ? ORDER BY id ASC LIMIT 1"
                ")",
                (clean_ep, clean_target),
            )
            conn.execute("DELETE FROM outbound_reservations WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO outbound_requests(ts, endpoint, target, status_code, ok) VALUES (?, ?, ?, ?, ?)",
                (now, clean_ep, clean_target, status_code, 1 if ok else 0),
            )
            conn.execute("DELETE FROM outbound_requests WHERE ts < ?", (prune_before,))

            if ok:
                self._set_kv(conn, "circuit_failures", "0")
                self._set_kv(conn, "circuit_open_until", "0")
                self._set_kv(conn, "circuit_reason", "")
                return

            if status_code == 404:
                return

            failures = int(self._get_kv(conn, "circuit_failures", "0") or 0) + 1
            self._set_kv(conn, "circuit_failures", str(failures))
            self._set_kv(conn, "last_error_at", f"{now:.3f}")
            self._set_kv(conn, "last_error_msg", str(error_msg or "")[:200])

            idx = min(failures - 1, len(_BACKOFF_SCHEDULE) - 1)
            backoff = _BACKOFF_SCHEDULE[idx]

            if status_code in (429, 403):
                cooldown = max(int(retry_after or 0), backoff)
                self._set_kv(conn, "circuit_open_until", f"{now + cooldown:.3f}")
                self._set_kv(conn, "circuit_reason", f"HTTP {status_code}")
            elif failures >= 3:
                cooldown = max(int(retry_after or 0), backoff)
                reason = f"HTTP {status_code}" if status_code else "Network error"
                self._set_kv(conn, "circuit_open_until", f"{now + cooldown:.3f}")
                self._set_kv(conn, "circuit_reason", reason)

    def acquire_inflight(
        self, lock_key: str, ttl: float = 30.0, wait_timeout: float = 15.0
    ) -> tuple[Optional[str], bool]:
        """
        Coordinate concurrent fetches for the same key across threads/workers.
        Returns (owner_token, waited_for_leader).
        If owner_token is None, another leader finished (or timed out) and the
        caller should re-check the cache.
        """
        clean_key = str(lock_key)[:128]
        owner = uuid.uuid4().hex
        deadline = time.time() + max(0.5, float(wait_timeout))
        waited = False

        while True:
            now = time.time()
            acquired = False
            with self._write_tx() as conn:
                conn.execute("DELETE FROM inflight_locks WHERE expires_at <= ?", (now,))
                row = conn.execute(
                    "SELECT owner FROM inflight_locks WHERE lock_key = ?", (clean_key,)
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO inflight_locks(lock_key, owner, expires_at) VALUES (?, ?, ?)",
                        (clean_key, owner, now + max(5.0, float(ttl))),
                    )
                    acquired = True

            if acquired:
                return owner, waited

            waited = True
            if time.time() >= deadline:
                with self._write_tx() as conn:
                    self._inc_kv(conn, "coalesced_waits", 1)
                return None, True

            time.sleep(0.15)
            # Check if leader finished while we slept
            conn = self._connect()
            try:
                still_held = conn.execute(
                    "SELECT 1 FROM inflight_locks WHERE lock_key = ? AND expires_at > ?",
                    (clean_key, time.time()),
                ).fetchone()
            finally:
                conn.close()

            if still_held is None:
                with self._write_tx() as conn:
                    self._inc_kv(conn, "coalesced_waits", 1)
                return None, True

    def release_inflight(self, lock_key: str, owner: Optional[str]) -> None:
        if not owner:
            return
        clean_key = str(lock_key)[:128]
        with self._write_tx() as conn:
            conn.execute(
                "DELETE FROM inflight_locks WHERE lock_key = ? AND owner = ?",
                (clean_key, owner),
            )

    @contextmanager
    def singleflight(self, lock_key: str, ttl: float = 30.0, wait_timeout: float = 15.0):
        """Context manager yielding (is_leader, waited_for_leader)."""
        owner, waited = self.acquire_inflight(lock_key, ttl=ttl, wait_timeout=wait_timeout)
        try:
            yield (owner is not None), waited
        finally:
            if owner is not None:
                self.release_inflight(lock_key, owner)

    def record_cache_hit(self) -> None:
        with self._write_tx() as conn:
            self._inc_kv(conn, "cache_hits", 1)

    def record_stale_fallback(self) -> None:
        with self._write_tx() as conn:
            self._inc_kv(conn, "stale_fallbacks", 1)

    def record_cooldown_skip(self) -> None:
        with self._write_tx() as conn:
            self._inc_kv(conn, "cooldown_skips", 1)

    def get_metrics(self) -> dict:
        """Return live guardrail counters, outbound volumes, and circuit breaker state."""
        now = time.time()
        conn = self._connect()
        try:
            outbound_1m = conn.execute(
                "SELECT COUNT(*) FROM outbound_requests WHERE ts >= ?", (now - 60.0,)
            ).fetchone()[0]
            outbound_1h = conn.execute(
                "SELECT COUNT(*) FROM outbound_requests WHERE ts >= ?", (now - 3600.0,)
            ).fetchone()[0]
            outbound_24h = conn.execute(
                "SELECT COUNT(*) FROM outbound_requests WHERE ts >= ?", (now - 86400.0,)
            ).fetchone()[0]
            errors_24h = conn.execute(
                "SELECT COUNT(*) FROM outbound_requests WHERE ts >= ? AND ok = 0 AND (status_code IS NULL OR status_code != 404)",
                (now - 86400.0,),
            ).fetchone()[0]
            inflight_reservations = conn.execute(
                "SELECT COUNT(*) FROM outbound_reservations WHERE expires_at > ?",
                (now,),
            ).fetchone()[0]

            kv = dict(conn.execute("SELECT key, value FROM kv_state").fetchall())
        finally:
            conn.close()

        open_until = float(kv.get("circuit_open_until", "0") or 0)
        circuit_open = open_until > now
        circuit_retry_after = max(0, int(open_until - now + 0.999)) if circuit_open else 0
        circuit_failures = int(kv.get("circuit_failures", "0") or 0)
        circuit_reason = kv.get("circuit_reason", "") if circuit_open else ""

        last_err_ts = float(kv.get("last_error_at", "0") or 0)
        last_error_at = (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(last_err_ts))
            if last_err_ts > 0
            else None
        )

        cache_hits = int(kv.get("cache_hits", "0") or 0)
        total_outbound = conn_total = int(outbound_24h)
        denom = cache_hits + conn_total
        cache_hit_rate_pct = round((cache_hits / denom) * 100.0, 1) if denom > 0 else 100.0

        return {
            "outbound_1m": int(outbound_1m),
            "outbound_1h": int(outbound_1h),
            "outbound_24h": int(outbound_24h),
            "errors_24h": int(errors_24h),
            "global_max_per_minute": self.global_max_per_minute,
            "global_max_per_hour": self.global_max_per_hour,
            "ip_window_seconds": self.ip_window_seconds,
            "ip_live_limit": self.ip_live_limit,
            "ip_route_limit": self.ip_route_limit,
            "min_request_delay": self.min_request_delay,
            "max_queue_wait": self.max_queue_wait,
            "inflight_reservations": int(inflight_reservations or 0),
            "circuit_open": circuit_open,
            "circuit_retry_after": circuit_retry_after,
            "circuit_failures": circuit_failures,
            "circuit_reason": circuit_reason,
            "last_error_at": last_error_at,
            "last_error_msg": kv.get("last_error_msg", "") or None,
            "cache_hits": cache_hits,
            "stale_fallbacks": int(kv.get("stale_fallbacks", "0") or 0),
            "cooldown_skips": int(kv.get("cooldown_skips", "0") or 0),
            "rate_limited_ips": int(kv.get("rate_limited_ips", "0") or 0),
            "budget_rejects": int(kv.get("budget_rejects", "0") or 0),
            "coalesced_waits": int(kv.get("coalesced_waits", "0") or 0),
            "cache_hit_rate_pct": cache_hit_rate_pct,
        }
