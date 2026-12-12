"""Admin Insights v1 Blueprint for AeroFuel IQ."""

from __future__ import annotations

import hmac
import json
import os
from pathlib import Path

from flask import Blueprint, abort, current_app, jsonify, request

from aerofuel.core import CACHE_DIR, DATA_DIR, airnav, load_catalog

VIEWS = [
    {
        "id": "status",
        "label": "Dataset & Cache",
        "type": "report",
    },
    {
        "id": "access",
        "label": "Access Logs",
        "type": "logs",
        "default_lines": 100,
        "supports_follow": False,
        "supports_search": True,
    },
]

admin_insights_bp = Blueprint("admin_insights", __name__, url_prefix="/api/admin")


def _get_proxy_secret() -> str:
    env_val = os.environ.get("PORTAL_PROXY_SECRET", "").strip()
    if env_val:
        return env_val
    for raw_path in (
        os.environ.get("PORTAL_PROXY_SECRET_FILE", "").strip(),
        "/app/.proxy_secret",
        "/app/hub/.proxy_secret",
    ):
        if raw_path and os.path.isfile(raw_path):
            try:
                val = Path(raw_path).read_text(encoding="utf-8").strip()
                if val:
                    return val
            except OSError:
                continue
    return ""


def _require_portal_admin() -> None:
    secret = _get_proxy_secret()
    req_secret = request.headers.get("X-Auth-Proxy-Secret", "")
    req_role = request.headers.get("X-Auth-User-Role", "")
    if not secret or not hmac.compare_digest(req_secret, secret) or req_role != "admin":
        abort(403)


def _read_log_lines(log_path: str, q: str, limit: int) -> tuple[list[str], int]:
    if not log_path or not os.path.isfile(log_path):
        return [], 0
    needle = q.strip().lower()
    entries: list[str] = []
    with open(log_path, "r", encoding="utf-8", errors="ignore") as fh:
        for raw in fh:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            if needle and needle not in line.lower():
                continue
            entries.append(line)
    return entries[-limit:], len(entries)


def _build_status_report() -> dict:
    catalog = load_catalog(directory=DATA_DIR) or {}
    airports = catalog.get("airports", [])
    priced_count = sum(1 for a in airports if a.get("best_price") is not None)

    cached_count = 0
    if os.path.isdir(CACHE_DIR):
        try:
            cached_count = sum(
                1 for entry in os.scandir(CACHE_DIR) if entry.is_file() and entry.name.endswith(".json")
            )
        except OSError:
            cached_count = 0

    meta_path = os.path.join(DATA_DIR, ".ourairports_meta.json")
    last_synced = "Unknown"
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            last_synced = meta.get("last_synced_human") or meta.get("last_synced_iso") or "Unknown"
        except Exception:
            pass

    return {
        "type": "report",
        "sections": [
            {
                "title": "Dataset & Cache Summary",
                "items": [
                    {"label": "App Version", "value": str(current_app.config.get("APP_VERSION", "2.6.0"))},
                    {"label": "Public Airports", "value": f"{len(airports):,}"},
                    {"label": "Priced Airports", "value": f"{priced_count:,}"},
                    {"label": "Cached AirNav JSONs", "value": f"{cached_count:,}"},
                    {"label": "OurAirports Last Synced", "value": last_synced},
                    {"label": "AirNav Cache TTL", "value": f"{airnav.cache_ttl:,}s"},
                ],
            }
        ],
    }


@admin_insights_bp.route("/views", methods=["GET"])
def list_views():
    _require_portal_admin()
    return jsonify({"views": VIEWS})


@admin_insights_bp.route("/views/<view_id>", methods=["GET"])
def get_view(view_id: str):
    _require_portal_admin()
    if view_id == "status":
        return jsonify(_build_status_report())
    if view_id == "access":
        q = request.args.get("q", "")
        try:
            limit = max(1, min(int(request.args.get("lines", "100")), 1000))
        except ValueError:
            limit = 100
        log_path = current_app.config.get("AEROFUEL_LOG_FILE") or os.path.join(DATA_DIR, "aerofuel.log")
        lines, total = _read_log_lines(log_path, q=q, limit=limit)
        return jsonify({
            "type": "logs",
            "lines": lines,
            "total": total,
        })
    abort(404)
