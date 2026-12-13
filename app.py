#!/usr/bin/env python3
"""
app.py
Standalone Flask application entrypoint for AeroFuel IQ.
"""

from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta, timezone

from flask import Flask, request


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
from aerofuel.core import DATA_DIR, cache_warmer
from aerofuel.routes import aerofuel_bp

APP_VERSION = "3.6.0"


def _load_or_create_secret_key() -> str:
    env_key = os.environ.get("AEROFUEL_SECRET_KEY", "").strip() or os.environ.get("SECRET_KEY", "").strip()
    if env_key:
        return env_key
    key_path = os.path.join(DATA_DIR, ".secret_key")
    try:
        if os.path.isfile(key_path):
            val = open(key_path, "r", encoding="utf-8").read().strip()
            if val:
                return val
    except OSError:
        pass
    generated = secrets.token_hex(32)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, generated.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        pass
    return generated


app = Flask(__name__)
app.config["APP_VERSION"] = APP_VERSION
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
    cache_warmer.start()


@app.after_request
def _log_request(response):
    path = request.path or ""
    if path.startswith("/api/"):
        response.headers.setdefault("X-Robots-Tag", "noindex, nofollow")

    if (
        path == "/api/health"
        or path == "/robots.txt"
        or path.startswith("/static/")
        or (path.startswith("/api/admin/") and response.status_code < 400)
    ):
        return response

    log_file = app.config.get("AEROFUEL_LOG_FILE")
    if not log_file:
        return response

    try:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        remote_ip = (
            request.headers.get("CF-Connecting-IP")
            or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.remote_addr
            or "-"
        )
        qs = f"?{request.query_string.decode('utf-8', errors='ignore')}" if request.query_string else ""
        line = f"{ts} | [ACCESS] | ip={remote_ip} | {request.method} {path}{qs} | {response.status_code}\n"
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(line)
    except OSError:
        pass
    return response


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5009"))
    debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    app.run(host=host, port=port, debug=debug)
