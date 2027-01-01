#!/usr/bin/env python3
"""
db.py
Unified SQLite storage layer, connection/lock coordinator, and one-time legacy
JSON/DB migrator for AvGas Map (single-file persistence in data/aerofuel.db).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple

_REGISTRY_LOCK = threading.Lock()
_DB_LOCKS: Dict[str, threading.RLock] = {}

_SMTP_CAPACITY_MESSAGE = "Email delivery is temporarily at capacity. Please try again shortly."
_IP_HMAC_DOMAIN = b"aerofuel-ip-hmac-v1"
_IP_HMAC_FALLBACK_LOCK = threading.Lock()
_IP_HMAC_FALLBACK_KEY: Optional[bytes] = None
_IP_HMAC_FILE_CACHE_LOCK = threading.Lock()
_IP_HMAC_FILE_CACHE: Dict[str, Tuple[int, bytes]] = {}


def rate_limit_ip_key(ip: str) -> str:
    """
    Normalize a client IP address into a stable rate-limit bucket key:
    - Strips surrounding whitespace, brackets ([...]), optional :port, and IPv6 zone IDs (%...).
    - Unwraps IPv4-mapped IPv6 addresses (::ffff:1.2.3.4 -> 1.2.3.4).
    - Collapses IPv6 addresses to their /64 CIDR network prefix (2001:db8:1:2::/64).
    - Keeps IPv4 addresses unchanged.
    - Returns "unknown" for empty or invalid input.
    """
    if not ip or not isinstance(ip, str):
        return "unknown"
    raw = ip.strip()
    if not raw:
        return "unknown"
    if raw.startswith("["):
        end_bracket = raw.find("]")
        if end_bracket != -1:
            raw = raw[1:end_bracket]
        else:
            raw = raw[1:]
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    raw = raw.strip()
    if not raw:
        return "unknown"
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        if raw.count(":") == 1:
            host, _port = raw.rsplit(":", 1)
            try:
                addr = ipaddress.ip_address(host)
            except ValueError:
                return "unknown"
        else:
            return "unknown"

    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def _env_nonneg_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _derive_ip_hmac_key(secret_material: bytes) -> bytes:
    """Derive a domain-separated HMAC-SHA256 key for keyed IP hashing."""
    return hmac.new(secret_material, _IP_HMAC_DOMAIN, hashlib.sha256).digest()


def _get_ip_hmac_key(db_path: Optional[str] = None) -> bytes:
    """Derive a deterministic IP HMAC key from AEROFUEL_SECRET_KEY / SECRET_KEY / .secret_key, with process fallback."""
    env_key = os.environ.get("AEROFUEL_SECRET_KEY", "").strip() or os.environ.get("SECRET_KEY", "").strip()
    if env_key:
        return _derive_ip_hmac_key(env_key.encode("utf-8"))

    candidates: List[str] = []
    if db_path:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(db_path)), ".secret_key"))
    data_dir = os.environ.get("AEROFUEL_DATA_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "data"
    )
    default_key_path = os.path.join(os.path.abspath(data_dir), ".secret_key")
    if default_key_path not in candidates:
        candidates.append(default_key_path)

    for key_path in candidates:
        try:
            st = os.stat(key_path)
        except OSError:
            continue
        mtime_ns = int(st.st_mtime_ns)
        with _IP_HMAC_FILE_CACHE_LOCK:
            cached = _IP_HMAC_FILE_CACHE.get(key_path)
            if cached is not None and cached[0] == mtime_ns:
                return cached[1]
        try:
            with open(key_path, "r", encoding="utf-8") as fh:
                raw_secret = fh.read().strip()
        except OSError:
            continue
        if raw_secret:
            derived = _derive_ip_hmac_key(raw_secret.encode("utf-8"))
            with _IP_HMAC_FILE_CACHE_LOCK:
                _IP_HMAC_FILE_CACHE[key_path] = (mtime_ns, derived)
            return derived

    global _IP_HMAC_FALLBACK_KEY
    if _IP_HMAC_FALLBACK_KEY is None:
        with _IP_HMAC_FALLBACK_LOCK:
            if _IP_HMAC_FALLBACK_KEY is None:
                _IP_HMAC_FALLBACK_KEY = _derive_ip_hmac_key(secrets.token_bytes(32))
    return _IP_HMAC_FALLBACK_KEY


def hmac_ip_hash(purpose: str, ip: str, db_path: Optional[str] = None) -> str:
    """Compute a keyed, domain-separated HMAC-SHA256 digest (24 hex chars) of a normalized IP."""
    clean_purpose = str(purpose or "default").strip().lower() or "default"
    norm_ip = rate_limit_ip_key(ip)
    key = _get_ip_hmac_key(db_path=db_path)
    return hmac.new(key, f"{clean_purpose}:{norm_ip}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]


def prune_expired_pii_and_tokens(db_path: str, now: Optional[float] = None) -> Dict[str, int]:
    """
    Prune expired OTPs, expired/used FBO update tokens, stale unverified non-admin accounts,
    and old auth_events rows inside a single write transaction. Skips any tables not yet created.
    """
    ts_now = time.time() if now is None else float(now)
    otp_cutoff = ts_now - 86400.0
    token_cutoff = ts_now - (7.0 * 86400.0)
    unverified_user_cutoff = ts_now - (7.0 * 86400.0)
    retention_days = max(1, _env_nonneg_int("AEROFUEL_AUTH_EVENTS_RETENTION_DAYS", 90))
    auth_events_cutoff = ts_now - (float(retention_days) * 86400.0)

    pruned: Dict[str, int] = {
        "email_verification_codes": 0,
        "fbo_update_tokens": 0,
        "unverified_users": 0,
        "auth_events": 0,
    }

    with write_tx(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }

        if "email_verification_codes" in tables:
            cur = conn.execute(
                "DELETE FROM email_verification_codes WHERE expires_at < ?",
                (otp_cutoff,),
            )
            pruned["email_verification_codes"] = max(0, int(cur.rowcount or 0))

        if "fbo_update_tokens" in tables:
            cur = conn.execute(
                "DELETE FROM fbo_update_tokens "
                "WHERE expires_at < ? OR (used_at IS NOT NULL AND used_at < ?)",
                (token_cutoff, token_cutoff),
            )
            pruned["fbo_update_tokens"] = max(0, int(cur.rowcount or 0))

        if "users" in tables:
            user_cols = {
                row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
            }
            if "role" in user_cols:
                cur = conn.execute(
                    "DELETE FROM users "
                    "WHERE email_verified = 0 AND LOWER(COALESCE(role, 'user')) != 'admin' AND created_at < ?",
                    (unverified_user_cutoff,),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM users WHERE email_verified = 0 AND created_at < ?",
                    (unverified_user_cutoff,),
                )
            pruned["unverified_users"] = max(0, int(cur.rowcount or 0))

        if "auth_events" in tables:
            cur = conn.execute(
                "DELETE FROM auth_events WHERE created_at < ?",
                (auth_events_cutoff,),
            )
            pruned["auth_events"] = max(0, int(cur.rowcount or 0))

    return pruned


def _ensure_smtp_outbound_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS smtp_outbound_log ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "category TEXT NOT NULL, "
        "recipient_hash TEXT NOT NULL, "
        "sent_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_smtp_outbound_cat_time "
        "ON smtp_outbound_log(category, sent_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_smtp_outbound_time "
        "ON smtp_outbound_log(sent_at)"
    )


def reserve_smtp_slot(
    db_path: str,
    category: str,
    recipient: str = "",
    hourly_limit: Optional[int] = None,
    daily_limit: Optional[int] = None,
    global_daily_limit: Optional[int] = None,
) -> Tuple[bool, str]:
    """
    Atomically check and reserve an outbound SMTP slot in SQLite (BEGIN IMMEDIATE).
    Enforces per-category hourly/daily limits plus a global 24h ceiling across all categories.
    Prunes rows older than 48h. Returns (True, "ok") if reserved, or (False, message) if over budget.
    """
    clean_cat = (category or "general").strip().lower()[:32] or "general"

    if hourly_limit is not None:
        eff_hourly = max(0, int(hourly_limit))
    elif clean_cat == "auth":
        eff_hourly = _env_nonneg_int("AEROFUEL_SMTP_AUTH_HOURLY_LIMIT", 30)
    elif clean_cat == "feedback":
        eff_hourly = _env_nonneg_int("AEROFUEL_SMTP_FEEDBACK_HOURLY_LIMIT", 15)
    else:
        eff_hourly = _env_nonneg_int(f"AEROFUEL_SMTP_{clean_cat.upper()}_HOURLY_LIMIT", 15)

    if daily_limit is not None:
        eff_daily = max(0, int(daily_limit))
    elif clean_cat == "auth":
        eff_daily = _env_nonneg_int("AEROFUEL_SMTP_AUTH_DAILY_LIMIT", 200)
    elif clean_cat == "feedback":
        eff_daily = _env_nonneg_int("AEROFUEL_SMTP_FEEDBACK_DAILY_LIMIT", 60)
    else:
        eff_daily = _env_nonneg_int(f"AEROFUEL_SMTP_{clean_cat.upper()}_DAILY_LIMIT", 60)

    if global_daily_limit is not None:
        eff_global_daily = max(0, int(global_daily_limit))
    else:
        eff_global_daily = _env_nonneg_int("AEROFUEL_SMTP_GLOBAL_DAILY_LIMIT", 300)

    now = time.time()
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    cutoff_1h = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3600.0))
    cutoff_24h = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 86400.0))
    cutoff_48h = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 172800.0))

    clean_recip = str(recipient or "").strip().lower()
    recipient_hash = (
        hashlib.sha256(f"aerofuel-smtp:{clean_recip}".encode("utf-8")).hexdigest()[:24]
        if clean_recip
        else ""
    )

    with write_tx(db_path) as conn:
        _ensure_smtp_outbound_table(conn)
        conn.execute("DELETE FROM smtp_outbound_log WHERE sent_at < ?", (cutoff_48h,))

        cat_hourly = int(
            conn.execute(
                "SELECT COUNT(*) FROM smtp_outbound_log WHERE category = ? AND sent_at >= ?",
                (clean_cat, cutoff_1h),
            ).fetchone()[0]
        )
        if cat_hourly >= eff_hourly:
            return False, _SMTP_CAPACITY_MESSAGE

        cat_daily = int(
            conn.execute(
                "SELECT COUNT(*) FROM smtp_outbound_log WHERE category = ? AND sent_at >= ?",
                (clean_cat, cutoff_24h),
            ).fetchone()[0]
        )
        if cat_daily >= eff_daily:
            return False, _SMTP_CAPACITY_MESSAGE

        global_daily = int(
            conn.execute(
                "SELECT COUNT(*) FROM smtp_outbound_log WHERE sent_at >= ?",
                (cutoff_24h,),
            ).fetchone()[0]
        )
        if global_daily >= eff_global_daily:
            return False, _SMTP_CAPACITY_MESSAGE

        conn.execute(
            "INSERT INTO smtp_outbound_log (category, recipient_hash, sent_at) VALUES (?, ?, ?)",
            (clean_cat, recipient_hash, now_iso),
        )
        return True, "ok"


def get_default_db_path(data_dir: Optional[str] = None) -> str:
    """Return the unified SQLite database path (default: <DATA_DIR>/aerofuel.db)."""
    env_db = os.environ.get("AEROFUEL_DB_PATH", "").strip()
    if env_db:
        return os.path.abspath(env_db)
    base_dir = os.path.dirname(os.path.abspath(__file__))
    resolved_data = data_dir or os.environ.get("AEROFUEL_DATA_DIR") or os.path.join(base_dir, "..", "data")
    return os.path.abspath(os.path.join(resolved_data, "aerofuel.db"))


def get_db_lock(db_path: str) -> threading.RLock:
    """Return a shared re-entrant lock per normalized database file path."""
    norm = os.path.abspath(db_path)
    with _REGISTRY_LOCK:
        lock = _DB_LOCKS.get(norm)
        if lock is None:
            lock = threading.RLock()
            _DB_LOCKS[norm] = lock
        return lock


def connect_db(db_path: str) -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection with generous busy timeout."""
    norm = os.path.abspath(db_path)
    parent = os.path.dirname(norm)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(norm, timeout=15.0, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def write_tx(db_path: str):
    """Serialize write transactions per DB path inside the process and across workers."""
    lock = get_db_lock(db_path)
    with lock:
        conn = connect_db(db_path)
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


def init_cache_tables(db_path: str) -> None:
    """Create unified cache and state tables if they do not exist."""
    with get_db_lock(db_path):
        conn = connect_db(db_path)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS airnav_cache ("
                "icao TEXT PRIMARY KEY, "
                "faa TEXT NOT NULL DEFAULT '', "
                "iata TEXT NOT NULL DEFAULT '', "
                "cached_at REAL NOT NULL, "
                "is_negative INTEGER NOT NULL DEFAULT 0, "
                "best_price REAL, "
                "primary_fuel TEXT, "
                "fetched_at TEXT, "
                "last_updated TEXT, "
                "data_json TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_airnav_cache_cached_at "
                "ON airnav_cache(cached_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_airnav_cache_faa "
                "ON airnav_cache(faa)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS route_cache ("
                "cache_key TEXT PRIMARY KEY, "
                "kind TEXT NOT NULL, "
                "cached_at REAL NOT NULL, "
                "data_json TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_route_cache_cached_at "
                "ON route_cache(cached_at)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS kv_state ("
                "key TEXT PRIMARY KEY, "
                "value TEXT NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS price_history ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "icao TEXT NOT NULL, "
                "fuel_type TEXT NOT NULL, "
                "service_type TEXT NOT NULL DEFAULT 'Any', "
                "price REAL NOT NULL, "
                "source TEXT NOT NULL DEFAULT 'airnav', "
                "recorded_day TEXT NOT NULL, "
                "recorded_at REAL NOT NULL, "
                "UNIQUE(icao, fuel_type, service_type, recorded_day, source))"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_price_history_icao_day "
                "ON price_history(icao, fuel_type, recorded_at)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS price_confirmations ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "icao TEXT NOT NULL, "
                "fuel_type TEXT NOT NULL, "
                "service_type TEXT NOT NULL DEFAULT 'Any', "
                "price REAL NOT NULL, "
                "confirmer_ip_hash TEXT NOT NULL, "
                "confirmed_at REAL NOT NULL, "
                "confirmed_iso TEXT NOT NULL, "
                "confirmer_user_id INTEGER, "
                "confirmer_email TEXT NOT NULL DEFAULT '')"
            )
            pc_cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(price_confirmations)").fetchall()
            }
            if "confirmer_user_id" not in pc_cols:
                conn.execute(
                    "ALTER TABLE price_confirmations ADD COLUMN confirmer_user_id INTEGER"
                )
            if "confirmer_email" not in pc_cols:
                conn.execute(
                    "ALTER TABLE price_confirmations ADD COLUMN confirmer_email TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_price_confirmations_icao "
                "ON price_confirmations(icao, confirmed_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_price_confirmations_ip "
                "ON price_confirmations(confirmer_ip_hash, icao, confirmed_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_price_confirmations_user "
                "ON price_confirmations(confirmer_user_id, confirmed_at)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS warmer_no_fuel_flags ("
                "icao TEXT PRIMARY KEY, "
                "flagged_at REAL NOT NULL, "
                "reason TEXT NOT NULL DEFAULT 'no_fuel_reported')"
            )
            conn.execute(
                "INSERT OR IGNORE INTO warmer_no_fuel_flags (icao, flagged_at, reason) "
                "SELECT icao, cached_at, 'no_fuel_reported' "
                "FROM airnav_cache WHERE is_negative = 1"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS pilot_feedback ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "category TEXT NOT NULL DEFAULT 'general', "
                "message TEXT NOT NULL, "
                "contact_email TEXT NOT NULL DEFAULT '', "
                "user_id INTEGER, "
                "airport_icao TEXT NOT NULL DEFAULT '', "
                "page_context TEXT NOT NULL DEFAULT '', "
                "ip TEXT NOT NULL DEFAULT '', "
                "ip_hash TEXT NOT NULL DEFAULT '', "
                "content_hash TEXT NOT NULL DEFAULT '', "
                "created_at REAL NOT NULL, "
                "emailed INTEGER NOT NULL DEFAULT 0)"
            )
            pf_cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(pilot_feedback)").fetchall()
            }
            if "content_hash" not in pf_cols:
                conn.execute(
                    "ALTER TABLE pilot_feedback ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pilot_feedback_created "
                "ON pilot_feedback(created_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pilot_feedback_ip "
                "ON pilot_feedback(ip_hash, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pilot_feedback_content_hash "
                "ON pilot_feedback(content_hash, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pilot_feedback_ip_content "
                "ON pilot_feedback(ip_hash, content_hash, created_at)"
            )
            _ensure_smtp_outbound_table(conn)
        finally:
            conn.close()


def migrate_legacy_files_to_db(
    db_path: str,
    data_dir: str,
    force: bool = False,
) -> Dict[str, Any]:
    """
    One-time migration of legacy .airnav_cache/*.json, .airnav_route_cache/*.json,
    .pilot_reports.db, and .airnav_guard.db into the unified aerofuel.db SQLite file.
    """
    init_cache_tables(db_path)

    legacy_cache_dir = os.path.join(data_dir, ".airnav_cache")
    legacy_route_dir = os.path.join(data_dir, ".airnav_route_cache")
    legacy_reports_db = os.path.join(data_dir, ".pilot_reports.db")
    legacy_guard_db = os.path.join(data_dir, ".airnav_guard.db")

    conn_check = connect_db(db_path)
    try:
        flag_row = conn_check.execute(
            "SELECT value FROM kv_state WHERE key = 'migrated_legacy_files_v1'"
        ).fetchone()
        existing_airports = conn_check.execute("SELECT COUNT(*) FROM airnav_cache").fetchone()[0]
    finally:
        conn_check.close()

    has_legacy_json = os.path.isdir(legacy_cache_dir) and any(
        fn.endswith(".json") for fn in os.listdir(legacy_cache_dir)
    )
    if flag_row and not force and (existing_airports > 0 or not has_legacy_json):
        return {
            "skipped": True,
            "airports_migrated": 0,
            "routes_migrated": 0,
            "pilot_reports_migrated": 0,
        }

    airports_migrated = 0
    routes_migrated = 0
    pilot_reports_migrated = 0

    with write_tx(db_path) as conn:
        # 1. Legacy .airnav_cache/*.json
        if os.path.isdir(legacy_cache_dir):
            for fname in os.listdir(legacy_cache_dir):
                if not fname.endswith(".json"):
                    continue
                fpath = os.path.join(legacy_cache_dir, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as fh:
                        obj = json.load(fh)
                    data = obj.get("data") if isinstance(obj, dict) else None
                    if not isinstance(data, dict):
                        continue
                    icao = str(obj.get("icao") or data.get("icao") or fname[:-5]).upper().strip()
                    if not icao:
                        continue
                    cached_at = float(obj.get("_cached_at") or 0)
                    if cached_at <= 0:
                        cached_at = os.stat(fpath).st_mtime
                    is_negative = 1 if (
                        obj.get("_negative")
                        or (not data.get("fbos") and data.get("best_price") is None and bool(data.get("no_fuel_reported")))
                    ) else 0
                    faa = str(data.get("faa") or "").upper().strip()
                    iata = str(data.get("iata") or "").upper().strip()
                    best_price = data.get("best_price")
                    primary_fuel = data.get("primary_fuel")
                    fetched_at = data.get("fetched_at")
                    last_updated = data.get("last_updated")
                    conn.execute(
                        "INSERT INTO airnav_cache "
                        "(icao, faa, iata, cached_at, is_negative, best_price, primary_fuel, fetched_at, last_updated, data_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(icao) DO UPDATE SET "
                        "faa = excluded.faa, "
                        "iata = excluded.iata, "
                        "cached_at = excluded.cached_at, "
                        "is_negative = excluded.is_negative, "
                        "best_price = excluded.best_price, "
                        "primary_fuel = excluded.primary_fuel, "
                        "fetched_at = excluded.fetched_at, "
                        "last_updated = excluded.last_updated, "
                        "data_json = excluded.data_json "
                        "WHERE excluded.cached_at > airnav_cache.cached_at",
                        (
                            icao,
                            faa,
                            iata,
                            cached_at,
                            is_negative,
                            best_price,
                            primary_fuel,
                            fetched_at,
                            last_updated,
                            json.dumps(data, separators=(",", ":")),
                        ),
                    )
                    airports_migrated += 1
                except Exception:
                    continue

        # 2. Legacy .airnav_route_cache/*.json
        if os.path.isdir(legacy_route_dir):
            for fname in os.listdir(legacy_route_dir):
                if not fname.endswith(".json"):
                    continue
                fpath = os.path.join(legacy_route_dir, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as fh:
                        obj = json.load(fh)
                    data = obj.get("data") if isinstance(obj, dict) else None
                    if data is None:
                        continue
                    cache_key = fname[:-5]
                    kind = "plan" if cache_key.startswith("plan_") else "detail"
                    cached_at = float(obj.get("_cached_at") or os.stat(fpath).st_mtime)
                    conn.execute(
                        "INSERT INTO route_cache(cache_key, kind, cached_at, data_json) "
                        "VALUES (?, ?, ?, ?) "
                        "ON CONFLICT(cache_key) DO UPDATE SET "
                        "cached_at = excluded.cached_at, data_json = excluded.data_json "
                        "WHERE excluded.cached_at > route_cache.cached_at",
                        (cache_key, kind, cached_at, json.dumps(data, separators=(",", ":"))),
                    )
                    routes_migrated += 1
                except Exception:
                    continue

        # 3. Legacy .pilot_reports.db
        if os.path.isfile(legacy_reports_db):
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS pilot_reports ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "icao TEXT NOT NULL, "
                    "fbo_name TEXT NOT NULL, "
                    "fuel_type TEXT NOT NULL, "
                    "service_type TEXT NOT NULL, "
                    "price REAL NOT NULL, "
                    "notes TEXT NOT NULL DEFAULT '', "
                    "reporter_ip_hash TEXT NOT NULL, "
                    "reported_at REAL NOT NULL, "
                    "reported_iso TEXT NOT NULL, "
                    "status TEXT NOT NULL DEFAULT 'active')"
                )
                existing_rep = conn.execute("SELECT COUNT(*) FROM pilot_reports").fetchone()[0]
                if existing_rep == 0:
                    src_conn = sqlite3.connect(legacy_reports_db, timeout=5.0)
                    try:
                        rows = src_conn.execute(
                            "SELECT icao, fbo_name, fuel_type, service_type, price, notes, "
                            "reporter_ip_hash, reported_at, reported_iso, status FROM pilot_reports"
                        ).fetchall()
                        for r in rows:
                            conn.execute(
                                "INSERT INTO pilot_reports "
                                "(icao, fbo_name, fuel_type, service_type, price, notes, "
                                "reporter_ip_hash, reported_at, reported_iso, status) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                r,
                            )
                            pilot_reports_migrated += 1
                    finally:
                        src_conn.close()
            except Exception:
                pass

        # 4. Legacy .airnav_guard.db kv_state (preserve warmer stats/timestamps)
        if os.path.isfile(legacy_guard_db):
            try:
                src_guard = sqlite3.connect(legacy_guard_db, timeout=5.0)
                try:
                    kv_rows = src_guard.execute("SELECT key, value FROM kv_state").fetchall()
                    for k, v in kv_rows:
                        if k != "migrated_legacy_files_v1":
                            conn.execute(
                                "INSERT OR IGNORE INTO kv_state(key, value) VALUES (?, ?)",
                                (k, v),
                            )
                finally:
                    src_guard.close()
            except Exception:
                pass

        conn.execute(
            "INSERT INTO kv_state(key, value) VALUES ('migrated_legacy_files_v1', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(int(time.time())),),
        )

    return {
        "skipped": False,
        "airports_migrated": airports_migrated,
        "routes_migrated": routes_migrated,
        "pilot_reports_migrated": pilot_reports_migrated,
    }


def sanitize_cached_fuel_data(db_path: str, force: bool = False) -> Dict[str, Any]:
    """
    Idempotent SQLite data scrubber:
    - Removes corrupt fuel prices (< $2.25 or > $22.00) from airnav_cache & price_history
    - Removes empty FBO cards and section-heading FBO names
    - Clears invalid quote_date strings (e.g. '18/36')
    - Deletes cache rows that only existed due to bogus scraped prices so they re-fetch cleanly
    """
    if not os.path.isfile(db_path):
        return {"skipped": True, "rows_updated": 0, "rows_deleted": 0, "history_deleted": 0}

    init_cache_tables(db_path)

    conn_check = connect_db(db_path)
    try:
        flag_row = conn_check.execute(
            "SELECT value FROM kv_state WHERE key = 'data_sanitizer_version'"
        ).fetchone()
    finally:
        conn_check.close()

    if flag_row and flag_row[0] == "v1" and not force:
        return {"skipped": True, "rows_updated": 0, "rows_deleted": 0, "history_deleted": 0}

    try:
        from .airnav_client import AirNavClient
    except ImportError:
        from airnav_client import AirNavClient

    rows_updated = 0
    rows_deleted = 0
    history_deleted = 0

    with write_tx(db_path) as conn:
        rows = conn.execute(
            "SELECT icao, data_json, is_negative FROM airnav_cache"
        ).fetchall()

        for icao, raw_json, is_neg in rows:
            try:
                data = json.loads(raw_json)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue

            cleaned, was_modified, had_bogus_only = AirNavClient.sanitize_airport_record(data)
            if not was_modified:
                continue

            if had_bogus_only:
                conn.execute("DELETE FROM airnav_cache WHERE icao = ?", (icao,))
                rows_deleted += 1
            else:
                has_fuels = bool(cleaned.get("fbos")) or (cleaned.get("best_price") is not None)
                new_neg = 1 if (not has_fuels and (bool(is_neg) or bool(cleaned.get("no_fuel_reported")))) else 0
                conn.execute(
                    "UPDATE airnav_cache SET "
                    "is_negative = ?, best_price = ?, primary_fuel = ?, data_json = ? "
                    "WHERE icao = ?",
                    (
                        new_neg,
                        cleaned.get("best_price"),
                        cleaned.get("primary_fuel"),
                        json.dumps(cleaned, separators=(",", ":")),
                        icao,
                    ),
                )
                rows_updated += 1

        cur = conn.execute("DELETE FROM price_history WHERE price < 2.25 OR price > 22.0")
        history_deleted = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

        conn.execute(
            "INSERT INTO kv_state(key, value) VALUES ('data_sanitizer_version', 'v1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )

    return {
        "skipped": False,
        "rows_updated": rows_updated,
        "rows_deleted": rows_deleted,
        "history_deleted": history_deleted,
    }
