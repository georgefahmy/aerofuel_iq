#!/usr/bin/env python3
"""
app.py
Standalone Flask application entrypoint for AvGas Map.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode

from flask import Flask, Response, g, request, send_from_directory, session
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

from admin_insights import admin_insights_bp
from aerofuel.auth import get_rotating_file_logger
from aerofuel.core import DATA_DIR, cache_warmer, prewarm_summary_catalog_async
from aerofuel.routes import aerofuel_bp, get_client_ip

APP_VERSION = "4.3.0"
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
    """Lightweight in-memory sliding-window ban shield against 404/recon scanners.

    Suppresses repeat log flooding once a noisy external IP is temporarily banned.
    """

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        ban_threshold: int = 12,
        ban_seconds: float = 900.0,
        max_tracked_ips: int = 4096,
    ) -> None:
        self.window_seconds = window_seconds
        self.ban_threshold = ban_threshold
        self.ban_seconds = ban_seconds
        self.max_tracked_ips = max_tracked_ips
        self._lock = threading.Lock()
        self._strikes: dict[str, deque[tuple[float, int]]] = {}
        self._banned_until: dict[str, float] = {}

    def reset(self) -> None:
        with self._lock:
            self._strikes.clear()
            self._banned_until.clear()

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
        if not ip or ip in _LOOPBACK_IPS:
            return 0
        now_ts = time.monotonic() if now is None else now
        with self._lock:
            until = self._banned_until.get(ip, 0.0)
            if until > now_ts:
                return max(1, int(until - now_ts))
            if until:
                self._banned_until.pop(ip, None)
            return 0

    def record_strike(self, ip: str, weight: int = 1, now: float | None = None) -> tuple[bool, int, int]:
        """Record a probe/404 strike. Returns (newly_banned, total_score, retry_after)."""
        if not ip or ip in _LOOPBACK_IPS:
            return (False, 0, 0)
        now_ts = time.monotonic() if now is None else now
        cutoff = now_ts - self.window_seconds
        with self._lock:
            self._prune_if_needed(now_ts)
            dq = self._strikes.get(ip)
            if dq is None:
                dq = deque()
                self._strikes[ip] = dq
            while dq and dq[0][0] < cutoff:
                dq.popleft()
            dq.append((now_ts, int(weight)))
            total = sum(w for _, w in dq)
            if total >= self.ban_threshold:
                already_banned = self._banned_until.get(ip, 0.0) > now_ts
                self._banned_until[ip] = now_ts + self.ban_seconds
                dq.clear()
                return (not already_banned, total, int(self.ban_seconds))
            return (False, total, 0)

    def get_stats(self, now: float | None = None) -> dict[str, int]:
        """Return live scanner shield counts for admin diagnostics."""
        now_ts = time.monotonic() if now is None else now
        cutoff = now_ts - self.window_seconds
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


scanner_shield = _ScannerShield()
_HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://unpkg.com https://challenges.cloudflare.com; "
    "worker-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://unpkg.com; "
    "img-src 'self' data: https://unpkg.com https://*.basemaps.cartocdn.com https://*.tile.openstreetmap.org "
    "https://server.arcgisonline.com https://tiles.arcgis.com https://mesonet.agron.iastate.edu; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "frame-src https://challenges.cloudflare.com; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)


class _PreservePeerAddrMiddleware:
    """Capture the raw TCP peer REMOTE_ADDR before ProxyFix rewrites it."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        environ["aerofuel.peer_addr"] = environ.get("REMOTE_ADDR", "")
        return self.wsgi_app(environ, start_response)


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
app.wsgi_app = _PreservePeerAddrMiddleware(ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1))
app.config["APP_VERSION"] = APP_VERSION
app.config["MAX_CONTENT_LENGTH"] = 256 * 1024
app.secret_key = _load_or_create_secret_key()
app.config["SESSION_COOKIE_NAME"] = "aerofuel_session"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = (
    os.environ.get("AEROFUEL_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes")
)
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


@app.before_request
def _shield_scanner_probes():
    """Short-circuit known recon probes and temporarily block aggressive 404/probe scanners."""
    path = request.path or ""
    if path in (
        "/api/health",
        "/robots.txt",
        "/sitemap.xml",
        "/favicon.ico",
        "/apple-touch-icon.png",
        "/apple-touch-icon-precomposed.png",
        "/manifest.webmanifest",
        "/sw.js",
    ) or path.startswith("/static/"):
        return None

    remote_ip = get_client_ip()
    if not remote_ip or remote_ip in _LOOPBACK_IPS:
        return None
    if session.get("user_id"):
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
def apple_touch_icon():
    """Serve root Apple touch icon probes from iOS/macOS Safari cleanly without 404 log noise."""
    resp = send_from_directory(
        os.path.join(app.static_folder, "icons"),
        "apple-touch-icon.png",
        mimetype="image/png",
    )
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


@app.after_request
def _log_request(response):
    path = request.path or ""

    # Standard HTTP security headers
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(self), payment=(), usb=()",
    )
    if path.startswith("/admin") or path.startswith("/fbo/update"):
        response.headers["Referrer-Policy"] = "no-referrer"
    else:
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")

    if request.is_secure or app.config.get("SESSION_COOKIE_SECURE"):
        response.headers.setdefault(
            "Strict-Transport-Security",
            "max-age=31536000; includeSubDomains",
        )

    if path.startswith("/api/"):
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

    if (response.mimetype or "").lower() == "text/html":
        response.headers.setdefault("Content-Security-Policy", _HTML_CSP)

    if (
        response.status_code in (404, 405)
        and not getattr(g, "_scanner_probe_counted", False)
        and not getattr(g, "_suppress_access_log", False)
        and not session.get("user_id")
    ):
        remote_ip = get_client_ip()
        if remote_ip and remote_ip not in _LOOPBACK_IPS:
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
        or path == "/apple-touch-icon.png"
        or path == "/apple-touch-icon-precomposed.png"
        or path == "/manifest.webmanifest"
        or path == "/sw.js"
        or path.startswith("/static/")
        or (path.startswith("/api/admin/") and response.status_code < 400)
    ):
        return response

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    remote_ip = _sanitize_log_field(get_client_ip()) or "-"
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
