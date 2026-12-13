#!/usr/bin/env python3
"""
app.py
Standalone Flask application entrypoint for AeroFuel IQ.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from flask import Flask, request

from admin_insights import admin_insights_bp
from aerofuel.core import DATA_DIR, cache_warmer
from aerofuel.routes import aerofuel_bp

APP_VERSION = "3.3.1"

app = Flask(__name__)
app.config["APP_VERSION"] = APP_VERSION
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
