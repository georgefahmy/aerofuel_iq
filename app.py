#!/usr/bin/env python3
"""
app.py
Standalone Flask application entrypoint for AeroFuel IQ.
"""

from __future__ import annotations

import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode

from flask import Flask, request
from werkzeug.middleware.proxy_fix import ProxyFix


def _load_local_env() -> None:
    """Load local .env settings if present (skipped under pytest for hermetic offline runs)."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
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
                v = v.strip().strip("'\"")
                if k and k not in os.environ:
                    os.environ[k] = v
    except OSError:
        pass


_load_local_env()

from admin_insights import admin_insights_bp
from aerofuel.auth import get_rotating_file_logger
from aerofuel.core import DATA_DIR, cache_warmer, prewarm_summary_catalog_async
from aerofuel.routes import aerofuel_bp, get_client_ip

APP_VERSION = "4.0.3"
_SENSITIVE_QS_KEYS = frozenset({"token", "code", "password", "secret", "key"})
_HTML_CSP = (
    "default-src 'self'; "
    "script-src 'self' https://unpkg.com; "
    "style-src 'self' 'unsafe-inline' https://unpkg.com; "
    "img-src 'self' data: https://unpkg.com https://*.basemaps.cartocdn.com https://*.tile.openstreetmap.org "
    "https://server.arcgisonline.com https://tiles.arcgis.com https://mesonet.agron.iastate.edu; "
    "connect-src 'self'; "
    "font-src 'self'; "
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

app.register_blueprint(aerofuel_bp)
app.register_blueprint(admin_insights_bp)

if (
    not os.environ.get("PYTEST_CURRENT_TEST")
    and not app.config.get("TESTING")
    and not (os.environ.get("FLASK_DEBUG") == "1" and os.environ.get("WERKZEUG_RUN_MAIN") != "true")
):
    prewarm_summary_catalog_async(DATA_DIR)
    cache_warmer.start()


@app.route("/favicon.ico", methods=["GET"])
def favicon_empty():
    """Return empty 204 so browser favicon probes do not generate 404 log noise."""
    return ("", 204)


@app.after_request
def _log_request(response):
    path = request.path or ""

    # Standard HTTP security headers
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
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
        path == "/api/health"
        or path == "/robots.txt"
        or path == "/favicon.ico"
        or path.startswith("/static/")
        or (path.startswith("/api/admin/") and response.status_code < 400)
    ):
        return response

    log_file = app.config.get("AEROFUEL_LOG_FILE")
    if not log_file:
        return response

    try:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        remote_ip = _sanitize_log_field(get_client_ip()) or "-"
        method = _sanitize_log_field(request.method)
        clean_path = _sanitize_log_field(path)
        qs = _sanitize_log_field(_redact_query_string(request.query_string))
        line = f"{ts} | [ACCESS] | ip={remote_ip} | {method} {clean_path}{qs} | {response.status_code}"
        logger = get_rotating_file_logger(log_file, max_bytes=5 * 1024 * 1024, backup_count=5)
        logger.info(line)
    except OSError:
        pass
    return response


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5009"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host=host, port=port, debug=debug)
