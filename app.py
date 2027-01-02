#!/usr/bin/env python3
"""
app.py
Standalone Flask application entrypoint for AvGas Map.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlencode

from flask import Flask, Response, g, jsonify, request, send_from_directory, session
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix


def _load_local_env() -> None:
    """Load local .env settings if present (skipped under pytest for hermetic offline runs)."""
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as env_f:
            for raw_line in env_f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k.startswith("export "):
                    k = k[7:].strip()
                v = v.strip().strip("'\"")
                if k:
                    os.environ.setdefault(k, v)
    except OSError:
        pass


_load_local_env()

import aerofuel.core as _aerofuel_core
import aerofuel.routes as _aerofuel_routes
from admin_insights import admin_insights_bp
from aerofuel.auth import get_rotating_file_logger
from aerofuel.core import DATA_DIR, cache_warmer, prewarm_summary_catalog_async
from aerofuel.db import connect_db, get_default_db_path, write_tx
from aerofuel.routes import aerofuel_bp, get_client_ip

APP_VERSION = "4.13.0"
_DEFAULT_DATA_DIR = os.path.abspath(DATA_DIR)
_DEFAULT_CORE_DB_PATH = os.path.abspath(getattr(_aerofuel_core, "DB_PATH", get_default_db_path(DATA_DIR)))
_SENSITIVE_QS_KEYS = frozenset({"token", "code", "password", "secret", "key"})
_FBO_UPDATE_TOKEN_RE = re.compile(r"(/fbo/update/+)[^/\s?#]+", flags=re.IGNORECASE)

_SCANNER_EXACT_PATHS = frozenset({
    "/openapi.json",
    "/swagger.json",
    "/swagger-ui.html",
    "/v2/api-docs",
    "/v3/api-docs",
    "/api-docs",
    "/config.json",
    "/config.js",
    "/firebase-config.json",
    "/runtime-config.json",
    "/runtime-config.js",
    "/env.json",
    "/env.js",
    "/env-config.js",
    "/settings.json",
    "/package.json",
    "/asset-manifest.json",
    "/ngsw.json",
    "/xmlrpc.php",
    "/server-status",
    "/llms.txt",
    "/.well-known/openid-configuration",
    "/.well-known/oauth-authorization-server",
})
_SCANNER_PREFIX_PATHS = (
    "/.env",
    "/.git",
    "/.vite/",
    "/wp-admin",
    "/wp-login",
    "/wp-content",
    "/wp-includes",
    "/phpmyadmin",
    "/actuator",
    "/swagger/",
    "/cgi-bin/",
)
_SCANNER_SUFFIX_EXTS = (
    ".php",
    ".asp",
    ".aspx",
    ".jsp",
    ".sql",
    ".bak",
    ".old",
    ".swp",
    ".yml",
    ".yaml",
    ".toml",
    ".ini",
)
_LOOPBACK_IPS = frozenset({"127.0.0.1", "::1", "localhost"})


def _is_loopback_ip(ip: str) -> bool:
    """Return True if ip represents a loopback address (IPv4 127/8, IPv6 ::1, IPv4-mapped loopback, or localhost)."""
    raw = str(ip or "").strip()
    if not raw:
        return False
    if raw.lower() in _LOOPBACK_IPS:
        return True
    candidate = raw
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(addr.is_loopback)


def _normalize_ip_key(ip: str) -> str:
    """Normalize client IP for scanner-shield tracking.

    Strips IPv6 brackets and zone IDs, unwraps IPv4-mapped IPv6 addresses to IPv4,
    collapses non-loopback IPv6 addresses to their /64 prefix to defeat IPv6 rotation,
    and preserves IPv4 addresses unchanged.
    """
    raw = str(ip or "").strip()
    if not raw:
        return ""
    candidate = raw
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if "%" in candidate:
        candidate = candidate.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return candidate
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        if addr.is_loopback:
            return str(addr)
        return str(ipaddress.IPv6Network((addr, 64), strict=False))
    return str(addr)


def _resolve_runtime_scanner_db_path() -> Optional[str]:
    """Resolve the active SQLite DB path for the module-level scanner shield.

    Uses aerofuel.db under DATA_DIR in production so strikes and bans are shared
    across all Gunicorn workers and survive worker recycles. Under pytest, falls back
    to in-memory unless a test redirects DATA_DIR or aerofuel.core.DB_PATH away from
    the default repository database path.
    """
    current_data_dir = os.path.abspath(DATA_DIR)
    if current_data_dir != _DEFAULT_DATA_DIR:
        return get_default_db_path(current_data_dir)
    current_db = getattr(_aerofuel_core, "DB_PATH", None)
    if not current_db:
        return None
    norm_db = os.path.abspath(current_db)
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        if norm_db == _DEFAULT_CORE_DB_PATH:
            return None
    return norm_db


def _is_scanner_probe_path(path: str) -> bool:
    """Return True for unambiguous automated vulnerability/config recon probe paths."""
    if not path or path.startswith("/static/"):
        return False
    low = path.lower()
    if low in _SCANNER_EXACT_PATHS:
        return True
    if low.startswith(_SCANNER_PREFIX_PATHS):
        return True
    if low.endswith(_SCANNER_SUFFIX_EXTS):
        return True
    return False


class _ScannerShield:
    """Sliding-window ban shield against 404/recon scanners.

    Persists strikes and active bans in SQLite (`scanner_shield_state`) when a
    `db_path` (or dynamic resolver) is configured so state is shared across all
    Gunicorn workers and survives `--max-requests` worker recycles, with an
    in-memory fast path / automatic fallback when `db_path` is None or unwritable.
    IPv6 clients are normalized to their /64 prefix to prevent address rotation bypass.
    """

    _normalize_ip_key = staticmethod(_normalize_ip_key)

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        ban_threshold: int = 12,
        max_strikes: Optional[int] = None,
        ban_seconds: float = 900.0,
        max_tracked_ips: int = 4096,
        db_path: Optional[str] = None,
        db_path_resolver: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        self.window_seconds = float(window_seconds)
        self.ban_threshold = int(max_strikes if max_strikes is not None else ban_threshold)
        self.ban_seconds = float(ban_seconds)
        self.max_tracked_ips = int(max_tracked_ips)
        self._fixed_db_path = os.path.abspath(db_path) if db_path else None
        self._db_path_resolver = db_path_resolver
        self._lock = threading.Lock()
        self._strikes: dict[str, deque[tuple[float, int]]] = {}
        self._banned_until: dict[str, float] = {}
        self._initialized_dbs: set[str] = set()
        self._ops_since_prune: int = 0
        self._last_prune_ts: float = 0.0

    @property
    def max_strikes(self) -> int:
        return self.ban_threshold

    @max_strikes.setter
    def max_strikes(self, value: int) -> None:
        self.ban_threshold = int(value)

    @property
    def db_path(self) -> Optional[str]:
        return self._get_db_path()

    def _get_db_path(self) -> Optional[str]:
        if self._fixed_db_path:
            return self._fixed_db_path
        if self._db_path_resolver is not None:
            try:
                return self._db_path_resolver()
            except Exception:
                return None
        return None

    @staticmethod
    def _create_table_sql(conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS scanner_shield_state ("
            "ip_key TEXT PRIMARY KEY, "
            "strikes_json TEXT NOT NULL DEFAULT '[]', "
            "banned_until REAL NOT NULL DEFAULT 0.0, "
            "updated_at REAL NOT NULL DEFAULT 0.0)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanner_shield_banned_until "
            "ON scanner_shield_state(banned_until)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scanner_shield_updated_at "
            "ON scanner_shield_state(updated_at)"
        )

    def _ensure_table(self, db_path: str) -> None:
        with self._lock:
            if db_path in self._initialized_dbs:
                return
        with write_tx(db_path) as conn:
            self._create_table_sql(conn)
        with self._lock:
            self._initialized_dbs.add(db_path)

    def _prune_sqlite_tx(self, conn: sqlite3.Connection, now_ts: float, cutoff: float) -> None:
        conn.execute(
            "DELETE FROM scanner_shield_state WHERE banned_until <= ? AND updated_at < ?",
            (now_ts, cutoff),
        )
        row_cnt = conn.execute("SELECT COUNT(*) FROM scanner_shield_state").fetchone()[0]
        if row_cnt > self.max_tracked_ips:
            excess = int(row_cnt - self.max_tracked_ips)
            conn.execute(
                "DELETE FROM scanner_shield_state WHERE ip_key IN ("
                "SELECT ip_key FROM scanner_shield_state ORDER BY updated_at ASC LIMIT ?)",
                (excess,),
            )

    def reset(self) -> None:
        with self._lock:
            self._strikes.clear()
            self._banned_until.clear()
            self._ops_since_prune = 0
            self._last_prune_ts = 0.0
        db_path = self._get_db_path()
        if db_path and (os.path.exists(db_path) or db_path in self._initialized_dbs):
            try:
                with write_tx(db_path) as conn:
                    conn.execute("DELETE FROM scanner_shield_state")
            except Exception:
                pass

    def _prune_if_needed(self, now: float) -> None:
        if len(self._banned_until) > self.max_tracked_ips:
            expired = [ip for ip, until in self._banned_until.items() if until <= now]
            for ip in expired:
                self._banned_until.pop(ip, None)
            while len(self._banned_until) > self.max_tracked_ips:
                self._banned_until.pop(next(iter(self._banned_until)), None)
        if len(self._strikes) > self.max_tracked_ips:
            cutoff = now - self.window_seconds
            stale = [ip for ip, dq in self._strikes.items() if not dq or dq[-1][0] < cutoff]
            for ip in stale:
                self._strikes.pop(ip, None)
            while len(self._strikes) > self.max_tracked_ips:
                self._strikes.pop(next(iter(self._strikes)), None)

    def get_ban_remaining(self, ip: str, now: float | None = None) -> int:
        if not ip or _is_loopback_ip(ip):
            return 0
        ip_key = _normalize_ip_key(ip)
        if not ip_key:
            return 0
        now_ts = time.time() if now is None else float(now)

        db_path = self._get_db_path()
        if db_path:
            if not os.path.exists(db_path) and db_path not in self._initialized_dbs:
                with self._lock:
                    until = self._banned_until.get(ip_key, 0.0)
                    if until > now_ts:
                        return max(1, int(until - now_ts))
                    if until:
                        self._banned_until.pop(ip_key, None)
                return 0
            try:
                conn = connect_db(db_path)
                try:
                    row = conn.execute(
                        "SELECT banned_until FROM scanner_shield_state WHERE ip_key = ?",
                        (ip_key,),
                    ).fetchone()
                finally:
                    conn.close()
                if row:
                    until = float(row[0] or 0.0)
                    if until > now_ts:
                        return max(1, int(until - now_ts))
                return 0
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    with self._lock:
                        self._initialized_dbs.discard(db_path)
                    return 0
            except Exception:
                pass

        with self._lock:
            until = self._banned_until.get(ip_key, 0.0)
            if until > now_ts:
                return max(1, int(until - now_ts))
            if until:
                self._banned_until.pop(ip_key, None)
            return 0

    def is_banned(self, ip: str, now: float | None = None) -> bool:
        """Return True if the client IP (or its IPv6 /64 prefix) currently has an active ban."""
        return self.get_ban_remaining(ip, now=now) > 0

    def record_strike(self, ip: str, weight: int = 1, now: float | None = None) -> tuple[bool, int, int]:
        """Record a probe/404 strike. Returns (newly_banned, total_score, retry_after)."""
        if not ip or _is_loopback_ip(ip):
            return (False, 0, 0)
        ip_key = _normalize_ip_key(ip)
        if not ip_key:
            return (False, 0, 0)
        now_ts = time.time() if now is None else float(now)
        cutoff = now_ts - self.window_seconds

        db_path = self._get_db_path()
        if db_path:
            for attempt in range(2):
                try:
                    self._ensure_table(db_path)
                    with write_tx(db_path) as conn:
                        should_prune = False
                        with self._lock:
                            self._ops_since_prune += 1
                            if self._ops_since_prune >= 64 or (now_ts - self._last_prune_ts) >= 300.0:
                                should_prune = True
                                self._ops_since_prune = 0
                                self._last_prune_ts = now_ts
                        if should_prune:
                            self._prune_sqlite_tx(conn, now_ts, cutoff)

                        row = conn.execute(
                            "SELECT strikes_json, banned_until FROM scanner_shield_state WHERE ip_key = ?",
                            (ip_key,),
                        ).fetchone()
                        existing_banned_until = float(row[1] or 0.0) if row else 0.0
                        strikes: list[list[float | int]] = []
                        if row and row[0]:
                            try:
                                parsed = json.loads(row[0])
                                if isinstance(parsed, list):
                                    for item in parsed:
                                        if isinstance(item, (list, tuple)) and len(item) == 2:
                                            ts_val = float(item[0])
                                            if ts_val >= cutoff:
                                                strikes.append([ts_val, int(item[1])])
                            except Exception:
                                strikes = []

                        strikes.append([now_ts, int(weight)])
                        total = sum(int(item[1]) for item in strikes)
                        if total >= self.ban_threshold:
                            already_banned = existing_banned_until > now_ts
                            new_banned_until = now_ts + self.ban_seconds
                            conn.execute(
                                "INSERT INTO scanner_shield_state(ip_key, strikes_json, banned_until, updated_at) "
                                "VALUES (?, '[]', ?, ?) "
                                "ON CONFLICT(ip_key) DO UPDATE SET "
                                "strikes_json = '[]', "
                                "banned_until = excluded.banned_until, "
                                "updated_at = excluded.updated_at",
                                (ip_key, new_banned_until, now_ts),
                            )
                            with self._lock:
                                self._banned_until[ip_key] = new_banned_until
                                self._strikes.pop(ip_key, None)
                            return (not already_banned, total, int(self.ban_seconds))

                        kept_banned_until = existing_banned_until if existing_banned_until > now_ts else 0.0
                        conn.execute(
                            "INSERT INTO scanner_shield_state(ip_key, strikes_json, banned_until, updated_at) "
                            "VALUES (?, ?, ?, ?) "
                            "ON CONFLICT(ip_key) DO UPDATE SET "
                            "strikes_json = excluded.strikes_json, "
                            "banned_until = excluded.banned_until, "
                            "updated_at = excluded.updated_at",
                            (ip_key, json.dumps(strikes, separators=(",", ":")), kept_banned_until, now_ts),
                        )
                        return (False, total, 0)
                except sqlite3.OperationalError as exc:
                    if attempt == 0 and "no such table" in str(exc).lower():
                        with self._lock:
                            self._initialized_dbs.discard(db_path)
                        continue
                    break
                except Exception:
                    break

        with self._lock:
            self._prune_if_needed(now_ts)
            dq = self._strikes.get(ip_key)
            if dq is None:
                dq = deque()
                self._strikes[ip_key] = dq
            while dq and dq[0][0] < cutoff:
                dq.popleft()
            dq.append((now_ts, int(weight)))
            total = sum(w for _, w in dq)
            if total >= self.ban_threshold:
                already_banned = self._banned_until.get(ip_key, 0.0) > now_ts
                self._banned_until[ip_key] = now_ts + self.ban_seconds
                dq.clear()
                return (not already_banned, total, int(self.ban_seconds))
            return (False, total, 0)

    def record_recon_strike(self, ip: str, now: float | None = None) -> tuple[bool, int, int]:
        """Record a high-confidence scanner recon probe strike (weight=3)."""
        return self.record_strike(ip, weight=3, now=now)

    def record_404_strike(self, ip: str, now: float | None = None) -> tuple[bool, int, int]:
        """Record a standard 404/405 miss strike (weight=1)."""
        return self.record_strike(ip, weight=1, now=now)

    def get_stats(self, now: float | None = None) -> dict[str, int]:
        """Return live scanner shield counts for admin diagnostics."""
        now_ts = time.time() if now is None else float(now)
        cutoff = now_ts - self.window_seconds

        db_path = self._get_db_path()
        if db_path and (os.path.exists(db_path) or db_path in self._initialized_dbs):
            try:
                conn = connect_db(db_path)
                try:
                    active_bans = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM scanner_shield_state WHERE banned_until > ?",
                            (now_ts,),
                        ).fetchone()[0]
                    )
                    strike_rows = conn.execute(
                        "SELECT strikes_json FROM scanner_shield_state "
                        "WHERE strikes_json != '[]' AND updated_at >= ?",
                        (cutoff,),
                    ).fetchall()
                finally:
                    conn.close()
                active_strikes = 0
                for (raw_json,) in strike_rows:
                    try:
                        parsed = json.loads(raw_json)
                        if isinstance(parsed, list) and any(
                            isinstance(item, (list, tuple)) and len(item) == 2 and float(item[0]) >= cutoff
                            for item in parsed
                        ):
                            active_strikes += 1
                    except Exception:
                        continue
                return {
                    "active_bans": active_bans,
                    "tracked_ips": active_strikes,
                    "ban_threshold": int(self.ban_threshold),
                    "ban_seconds": int(self.ban_seconds),
                }
            except sqlite3.OperationalError as exc:
                if "no such table" in str(exc).lower():
                    with self._lock:
                        self._initialized_dbs.discard(db_path)
            except Exception:
                pass

        with self._lock:
            expired = [ip for ip, until in self._banned_until.items() if until <= now_ts]
            for ip in expired:
                self._banned_until.pop(ip, None)
            active_strikes = sum(
                1 for dq in self._strikes.values() if dq and dq[-1][0] >= cutoff
            )
            return {
                "active_bans": len(self._banned_until),
                "tracked_ips": active_strikes,
                "ban_threshold": int(self.ban_threshold),
                "ban_seconds": int(self.ban_seconds),
            }


scanner_shield = _ScannerShield(db_path_resolver=_resolve_runtime_scanner_db_path)
_HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://challenges.cloudflare.com; "
    "worker-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: https://*.basemaps.cartocdn.com https://*.tile.openstreetmap.org "
    "https://server.arcgisonline.com https://tiles.arcgis.com https://mesonet.agron.iastate.edu; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "frame-src https://challenges.cloudflare.com; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)
_STRICT_HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "frame-src 'none'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)
_API_CSP = "default-src 'none'; frame-ancestors 'none'"


class _PreservePeerAddrMiddleware:
    """Capture the raw TCP peer REMOTE_ADDR before ProxyFix rewrites it."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        environ["aerofuel.peer_addr"] = environ.get("REMOTE_ADDR", "")
        return self.wsgi_app(environ, start_response)


class _TrustedProxyFixMiddleware:
    """Apply ProxyFix (with x_host=0) ONLY when the raw peer address is a trusted proxy."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app
        self.proxy_fix = ProxyFix(wsgi_app, x_for=1, x_proto=1, x_host=0)

    def __call__(self, environ, start_response):
        peer_addr = environ.get("aerofuel.peer_addr") or environ.get("REMOTE_ADDR", "")
        if _aerofuel_routes._is_trusted_proxy(peer_addr):
            return self.proxy_fix(environ, start_response)
        return self.wsgi_app(environ, start_response)


def _resolve_session_cookie_secure(flask_app: Optional[Flask] = None) -> bool:
    """Resolve SESSION_COOKIE_SECURE, failing closed (True) in production when unset."""
    raw = os.environ.get("AEROFUEL_COOKIE_SECURE")
    if raw is not None:
        val = raw.strip().lower()
        if val in ("1", "true", "yes"):
            return True
        if val in ("0", "false", "no"):
            return False
        if val != "":
            return True
    if (
        (flask_app is not None and (flask_app.debug or flask_app.testing))
        or os.environ.get("FLASK_DEBUG", "").strip().lower() in ("1", "true", "yes")
        or bool(os.environ.get("PYTEST_CURRENT_TEST"))
        or "pytest" in sys.modules
    ):
        return False
    return True


def _redact_request_path(path: str) -> str:
    """Replace single-use FBO update path bearer tokens with [REDACTED] before logging."""
    if not path:
        return ""
    return _FBO_UPDATE_TOKEN_RE.sub(r"\1[REDACTED]", str(path))


def _redact_query_string(raw_qs: bytes) -> str:
    if not raw_qs:
        return ""
    decoded = raw_qs.decode("utf-8", errors="ignore")
    try:
        pairs = parse_qsl(decoded, keep_blank_values=True)
    except Exception:
        return "?[REDACTED]"
    redacted = [
        (k, "REDACTED" if k.strip().lower() in _SENSITIVE_QS_KEYS else v)
        for k, v in pairs
    ]
    return f"?{urlencode(redacted)}" if redacted else ""


def _sanitize_log_field(val: str) -> str:
    return re.sub(r"[\r\n|]+", " ", str(val or "")).strip()


def _load_or_create_secret_key() -> str:
    env_key = os.environ.get("AEROFUEL_SECRET_KEY", "").strip() or os.environ.get("SECRET_KEY", "").strip()
    if env_key:
        return env_key
    key_path = os.path.join(DATA_DIR, ".secret_key")
    try:
        if os.path.isfile(key_path):
            with open(key_path, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
            if val:
                return val
    except OSError:
        pass
    generated = secrets.token_hex(32)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        try:
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, generated.encode("utf-8"))
            finally:
                os.close(fd)
        except FileExistsError:
            # Another Gunicorn worker won the cold-start creation race; use its key.
            with open(key_path, "r", encoding="utf-8") as fh:
                existing = fh.read().strip()
            if existing:
                return existing
    except OSError:
        pass
    return generated


app = Flask(__name__)
app.wsgi_app = _PreservePeerAddrMiddleware(_TrustedProxyFixMiddleware(app.wsgi_app))
app.config["APP_VERSION"] = APP_VERSION
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024
app.secret_key = _load_or_create_secret_key()
app.config["SESSION_COOKIE_NAME"] = "aerofuel_session"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = _resolve_session_cookie_secure(app)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
app.config["AEROFUEL_LOG_FILE"] = os.environ.get(
    "AEROFUEL_LOG_FILE",
    os.path.join(DATA_DIR, "aerofuel.log"),
)
app.config["SCANNER_SHIELD"] = scanner_shield
app.config["APP_STARTED_AT"] = time.time()

app.register_blueprint(aerofuel_bp)
app.register_blueprint(admin_insights_bp)

if (
    not os.environ.get("PYTEST_CURRENT_TEST")
    and not app.config.get("TESTING")
    and not (os.environ.get("FLASK_DEBUG") == "1" and os.environ.get("WERKZEUG_RUN_MAIN") != "true")
):
    prewarm_summary_catalog_async(DATA_DIR)
    cache_warmer.start()


def _write_app_log(line: str) -> None:
    log_file = app.config.get("AEROFUEL_LOG_FILE")
    if not log_file:
        return
    try:
        logger = get_rotating_file_logger(log_file, max_bytes=5 * 1024 * 1024, backup_count=5)
        logger.info(line)
    except OSError:
        pass


_API_ERROR_MESSAGES = {
    400: "Bad request.",
    403: "Forbidden.",
    404: "Not found.",
    405: "Method not allowed.",
    413: "Request payload too large.",
    429: "Too many requests.",
    500: "Internal server error.",
}


def _handle_http_error(err):
    """Return structured JSON errors for /api/* paths while preserving default HTML errors elsewhere."""
    status_code = getattr(err, "code", None)
    if not isinstance(status_code, int) or status_code not in _API_ERROR_MESSAGES:
        status_code = 500
    if (request.path or "").startswith("/api/"):
        resp = jsonify({
            "status": "error",
            "message": _API_ERROR_MESSAGES[status_code],
        })
        resp.status_code = status_code
        if status_code == 405:
            valid_methods = getattr(err, "valid_methods", None)
            if valid_methods:
                resp.headers["Allow"] = ", ".join(sorted(valid_methods))
        return resp
    if isinstance(err, HTTPException):
        return err
    return Response("Internal Server Error\n", status=500, mimetype="text/plain; charset=utf-8")


for _err_code in (400, 403, 404, 405, 413, 429, 500):
    app.register_error_handler(_err_code, _handle_http_error)


@app.before_request
def _block_direct_admin_static_assets():
    """Block direct public access to admin-only JS bundles under /static/."""
    path_low = (request.path or "").rstrip("/").lower()
    if path_low == "/static/js/admin_fbos.js" or (
        path_low.startswith("/static/") and "admin_fbos.js" in path_low
    ):
        resp = Response("Not Found\n", status=404, mimetype="text/plain; charset=utf-8")
        resp.headers["Cache-Control"] = "no-store"
        return resp
    return None


_APPLE_TOUCH_ICON_PATHS = frozenset({
    "/apple-touch-icon.png",
    "/apple-touch-icon-precomposed.png",
    "/apple-touch-icon-120x120.png",
    "/apple-touch-icon-120x120-precomposed.png",
    "/apple-touch-icon-152x152.png",
    "/apple-touch-icon-152x152-precomposed.png",
    "/apple-touch-icon-167x167.png",
    "/apple-touch-icon-167x167-precomposed.png",
    "/apple-touch-icon-180x180.png",
    "/apple-touch-icon-180x180-precomposed.png",
})
_BENIGN_METADATA_404_PATHS = frozenset({
    "/ads.txt",
    "/humans.txt",
    "/.well-known/ucp",
})
_SECURITY_TXT_PATHS = frozenset({
    "/.well-known/security.txt",
    "/security.txt",
})


@app.before_request
def _shield_scanner_probes():
    """Short-circuit known recon probes and temporarily block aggressive 404/probe scanners."""
    path = request.path or ""
    if (
        path in (
            "/api/health",
            "/robots.txt",
            "/sitemap.xml",
            "/favicon.ico",
            "/manifest.webmanifest",
            "/sw.js",
        )
        or path in _APPLE_TOUCH_ICON_PATHS
        or path in _SECURITY_TXT_PATHS
        or path in _BENIGN_METADATA_404_PATHS
        or path.startswith("/static/")
    ):
        return None

    remote_ip = get_client_ip()
    if not remote_ip or _is_loopback_ip(remote_ip):
        return None
    if _aerofuel_routes._is_admin_request():
        return None

    ban_rem = scanner_shield.get_ban_remaining(remote_ip)
    if ban_rem > 0:
        g._suppress_access_log = True
        resp = Response("Too Many Requests\n", status=429, mimetype="text/plain; charset=utf-8")
        resp.headers["Retry-After"] = str(ban_rem)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    if _is_scanner_probe_path(path):
        g._scanner_probe_counted = True
        newly_banned, score, retry_after = scanner_shield.record_strike(remote_ip, weight=3)
        if newly_banned:
            g._suppress_access_log = True
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            _write_app_log(
                f"{ts} | [SCANNER_BLOCK] | ip={_sanitize_log_field(remote_ip)} "
                f"| banned={retry_after}s | trigger={_sanitize_log_field(request.method)} "
                f"{_sanitize_log_field(_redact_request_path(path))} | strikes={score}"
            )
            resp = Response("Too Many Requests\n", status=429, mimetype="text/plain; charset=utf-8")
            resp.headers["Retry-After"] = str(retry_after)
            resp.headers["Cache-Control"] = "no-store"
            return resp
        resp = Response("Not Found\n", status=404, mimetype="text/plain; charset=utf-8")
        resp.headers["Cache-Control"] = "no-store"
        return resp
    return None


@app.before_request
def _enforce_app_csrf():
    """Enforce same-origin CSRF checks app-wide across all blueprints."""
    return _aerofuel_routes._csrf_protect_mutations()


@app.route("/favicon.ico", methods=["GET"])
def favicon_ico():
    """Serve multi-resolution AvGas Map favicon.ico without polluting access logs."""
    resp = send_from_directory(
        os.path.join(app.static_folder, "icons"),
        "favicon.ico",
        mimetype="image/x-icon",
    )
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/apple-touch-icon.png", methods=["GET"])
@app.route("/apple-touch-icon-precomposed.png", methods=["GET"])
@app.route("/apple-touch-icon-120x120.png", methods=["GET"])
@app.route("/apple-touch-icon-120x120-precomposed.png", methods=["GET"])
@app.route("/apple-touch-icon-152x152.png", methods=["GET"])
@app.route("/apple-touch-icon-152x152-precomposed.png", methods=["GET"])
@app.route("/apple-touch-icon-167x167.png", methods=["GET"])
@app.route("/apple-touch-icon-167x167-precomposed.png", methods=["GET"])
@app.route("/apple-touch-icon-180x180.png", methods=["GET"])
@app.route("/apple-touch-icon-180x180-precomposed.png", methods=["GET"])
def apple_touch_icon():
    """Serve root Apple touch icon probes (unsized & iOS/iPadOS sizes) without 404 log noise."""
    resp = send_from_directory(
        os.path.join(app.static_folder, "icons"),
        "apple-touch-icon.png",
        mimetype="image/png",
    )
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/.well-known/security.txt", methods=["GET"])
def security_txt():
    """Serve RFC 9116 security.txt metadata without exposing personal contact emails."""
    body = (
        "Contact: https://avgas-map.com/\n"
        "Canonical: https://avgas-map.com/.well-known/security.txt\n"
        "Preferred-Languages: en\n"
        "Expires: 2028-01-01T00:00:00Z\n"
    )
    resp = Response(body, status=200, mimetype="text/plain; charset=utf-8")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/security.txt", methods=["GET"])
def legacy_security_txt_redirect():
    """Redirect legacy /security.txt probes to the canonical RFC 9116 path."""
    resp = Response("", status=301)
    resp.headers["Location"] = "/.well-known/security.txt"
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/sw.js", methods=["GET"])
def service_worker_js():
    """Serve root-scoped offline PWA Service Worker with no-cache revalidation."""
    resp = send_from_directory(
        app.static_folder,
        "sw.js",
        mimetype="application/javascript; charset=utf-8",
    )
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/manifest.webmanifest", methods=["GET"])
def web_app_manifest():
    """Serve W3C Web App Manifest for Chrome App / PWA installation and home screen icons."""
    ver = app.config.get("APP_VERSION", APP_VERSION)
    manifest = {
        "id": "/",
        "name": "AvGas Map",
        "short_name": "AvGas Map",
        "description": "US General Aviation Fuel Prices & Optimal Route Planner",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0c1421",
        "theme_color": "#0f172a",
        "icons": [
            {
                "src": f"/static/icons/icon-192.png?v={ver}",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": f"/static/icons/icon-512.png?v={ver}",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": f"/static/icons/icon-192-maskable.png?v={ver}",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "maskable",
            },
            {
                "src": f"/static/icons/icon-512-maskable.png?v={ver}",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }
    resp = Response(
        json.dumps(manifest, separators=(",", ":")),
        mimetype="application/manifest+json; charset=utf-8",
    )
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


_LAST_SEEN_USER_IP_LOCK = threading.Lock()
_LAST_SEEN_USER_IP: dict[int, tuple[str, float]] = {}
_LAST_SEEN_USER_IP_MAX = 1024
_LAST_SEEN_USER_IP_TTL = 300.0


def _maybe_touch_session_ip(remote_ip: str) -> None:
    """Throttled update of users.last_ip when a signed-in session visits from a new non-loopback IP."""
    if not remote_ip or remote_ip in ("-", "unknown") or _is_loopback_ip(remote_ip):
        return
    raw_uid = session.get("user_id")
    if raw_uid is None:
        return
    try:
        uid = int(raw_uid)
    except (TypeError, ValueError):
        return
    now = time.monotonic()
    with _LAST_SEEN_USER_IP_LOCK:
        prev = _LAST_SEEN_USER_IP.get(uid)
        if prev and prev[0] == remote_ip and (now - prev[1]) < _LAST_SEEN_USER_IP_TTL:
            return
        if len(_LAST_SEEN_USER_IP) >= _LAST_SEEN_USER_IP_MAX and uid not in _LAST_SEEN_USER_IP:
            _LAST_SEEN_USER_IP.clear()
        _LAST_SEEN_USER_IP[uid] = (remote_ip, now)
    try:
        _aerofuel_routes.auth_store.touch_user_ip(uid, remote_ip)
    except Exception:
        pass


@app.after_request
def _log_request(response):
    path = request.path or ""

    # Standard HTTP security headers
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    is_admin_or_fbo = path.startswith("/admin") or path.startswith("/fbo/") or path == "/fbo"
    if is_admin_or_fbo:
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
        )
        response.headers["Referrer-Policy"] = "no-referrer"
    else:
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=(self), payment=(), usb=()",
        )
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

    if request.is_secure or app.config.get("SESSION_COOKIE_SECURE"):
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )

    if path.startswith("/api/") or is_admin_or_fbo:
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")

    if (
        path.startswith("/api/auth/")
        or path == "/api/account"
        or path.startswith("/api/account/")
        or path.startswith("/api/admin/")
        or path == "/admin"
        or path.startswith("/admin/")
        or path.startswith("/fbo/update/")
    ):
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"

    resp_mime = (response.mimetype or "").lower()
    if path.startswith("/api/"):
        response.headers.setdefault("Content-Security-Policy", _API_CSP)
    elif resp_mime == "text/html":
        if is_admin_or_fbo:
            response.headers.setdefault("Content-Security-Policy", _STRICT_HTML_CSP)
        else:
            response.headers.setdefault("Content-Security-Policy", _HTML_CSP)
        response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")

    if (
        response.status_code in (404, 405)
        and path != "/api/route/plan"
        and path not in _BENIGN_METADATA_404_PATHS
        and not getattr(g, "_scanner_probe_counted", False)
        and not getattr(g, "_suppress_access_log", False)
        and not _aerofuel_routes._is_admin_request()
    ):
        remote_ip = get_client_ip()
        if remote_ip and not _is_loopback_ip(remote_ip):
            newly_banned, score, retry_after = scanner_shield.record_strike(remote_ip, weight=1)
            if newly_banned:
                ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                _write_app_log(
                    f"{ts} | [SCANNER_BLOCK] | ip={_sanitize_log_field(remote_ip)} "
                    f"| banned={retry_after}s | trigger={_sanitize_log_field(request.method)} "
                    f"{_sanitize_log_field(_redact_request_path(path))} | strikes={score}"
                )

    if (
        getattr(g, "_suppress_access_log", False)
        or path == "/api/health"
        or path == "/robots.txt"
        or path == "/sitemap.xml"
        or path == "/favicon.ico"
        or path in _APPLE_TOUCH_ICON_PATHS
        or path in _SECURITY_TXT_PATHS
        or (path in _BENIGN_METADATA_404_PATHS and response.status_code == 404)
        or path == "/manifest.webmanifest"
        or path == "/sw.js"
        or path.startswith("/static/")
        or (path.startswith("/api/admin/") and response.status_code < 400)
    ):
        return response

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    remote_ip = _sanitize_log_field(get_client_ip()) or "-"
    _maybe_touch_session_ip(remote_ip)
    method = _sanitize_log_field(request.method)
    clean_path = _sanitize_log_field(_redact_request_path(path))
    qs = _sanitize_log_field(_redact_query_string(request.query_string))
    line = f"{ts} | [ACCESS] | ip={remote_ip} | {method} {clean_path}{qs} | {response.status_code}"
    _write_app_log(line)
    return response


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5009"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host=host, port=port, debug=debug)
