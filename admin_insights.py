"""Admin Insights v1 Blueprint for AvGas Map."""

from __future__ import annotations

import hmac
import json
import os
import re
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlsplit

from flask import Blueprint, abort, current_app, jsonify, request, session

from aerofuel.core import DATA_DIR, DB_PATH, airnav, auth_store, cache_warmer, fbo_comments, fbo_directory, feedback_store, load_catalog, pilot_reports, price_intel

VIEWS = [
    {
        "id": "access",
        "label": "Access Logs",
        "type": "logs",
        "default_lines": 100,
        "supports_follow": False,
        "supports_search": True,
    },
    {
        "id": "errors",
        "label": "Errors (4xx/5xx)",
        "type": "logs",
        "default_lines": 100,
        "supports_follow": False,
        "supports_search": True,
    },
    {
        "id": "auth",
        "label": "Auth & Price Logs",
        "type": "logs",
        "default_lines": 100,
        "supports_follow": False,
        "supports_search": True,
    },
    {
        "id": "users",
        "label": "Users",
        "type": "table",
    },
    {
        "id": "fbos",
        "label": "FBO Directory",
        "type": "table",
    },
    {
        "id": "feedback",
        "label": "Feedback",
        "type": "table",
    },
    {
        "id": "airports",
        "label": "Top Airports",
        "type": "table",
    },
    {
        "id": "ips",
        "label": "IP Stats",
        "type": "table",
    },
    {
        "id": "status",
        "label": "Dataset & Cache",
        "type": "report",
    },
]

_NEW_LOG_RE = re.compile(
    r"^(.+?)\s*\|\s*\[ACCESS\]\s*\|\s*ip=([^|]+?)\s*\|\s*([A-Z]+)\s+(\S+)\s*\|\s*(\d{3})\s*$"
)
_LEGACY_LOG_RE = re.compile(
    r"^(.+?)\s*\|\s*([^|\[\]]+?)\s*\|\s*([A-Z]+)\s+(\S+)\s*\|\s*(\d{3})\s*$"
)
_AIRNAV_NON_CODES = {"HEALTH", "SYNC", "ROUTE"}
_CODE_RE = re.compile(r"^[A-Z0-9]{3,5}$")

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
    if secret and hmac.compare_digest(req_secret, secret) and req_role == "admin":
        return
    uid = session.get("user_id")
    sv = session.get("session_version")
    if uid and sv is not None:
        user = auth_store.get_user_by_id(uid, expected_session_version=sv)
        if user and user.get("is_admin"):
            return
        if not user:
            session.clear()
    abort(403)


def _parse_log_line(line: str) -> Optional[tuple[str, str, str, str, int]]:
    """Parse new or legacy 2.6.0 access log lines into (ts, ip, method, path_qs, status)."""
    m = _NEW_LOG_RE.match(line) or _LEGACY_LOG_RE.match(line)
    if not m:
        return None
    ts, ip, method, path_qs, status_str = m.groups()
    try:
        status_code = int(status_str)
    except ValueError:
        return None
    return ts.strip(), ip.strip(), method.strip(), path_qs.strip(), status_code


_MAX_LOG_READ_BYTES = 2 * 1024 * 1024  # Bound RAM usage to last ~2 MB of aerofuel.log


def _iter_log_lines(log_path: str) -> list[str]:
    if not log_path or not os.path.isfile(log_path):
        return []
    entries: list[str] = []
    with open(log_path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        file_size = fh.tell()
        if file_size > _MAX_LOG_READ_BYTES:
            fh.seek(file_size - _MAX_LOG_READ_BYTES)
            fh.readline()  # Discard partial leading line
        else:
            fh.seek(0)
        raw_text = fh.read().decode("utf-8", errors="ignore")
    for raw in raw_text.splitlines():
        line = raw.rstrip("\r\n")
        if line:
            entries.append(line)
    return entries


_AUDIT_LOG_RE = re.compile(r"\[(AUTH|PRICE_UPDATE|PRICE_CONFIRM|FEEDBACK)\]")


def _read_log_lines(
    log_path: str,
    q: str,
    limit: int,
    errors_only: bool = False,
    audit_only: bool = False,
) -> tuple[list[str], int]:
    needle = q.strip().lower()
    matched: list[str] = []
    for line in _iter_log_lines(log_path):
        if errors_only:
            parsed = _parse_log_line(line)
            if not parsed or parsed[4] < 400:
                continue
        if audit_only and not _AUDIT_LOG_RE.search(line):
            continue
        if needle and needle not in line.lower():
            continue
        matched.append(line)
    return matched[-limit:], len(matched)


def _build_users_table() -> dict:
    users = auth_store.list_users(limit=500)
    rows = [
        {
            "email": u["email"],
            "role": "Admin" if u.get("is_admin") else "Pilot",
            "verified": "Yes" if u["email_verified"] else "Pending",
            "reports": int(u.get("report_count", 0) or 0),
            "last_login": u.get("last_login_iso") or "-",
            "created": u.get("created_iso") or "-",
            "last_ip": u.get("last_ip") or "-",
        }
        for u in users
    ]
    verified_count = sum(1 for u in users if u.get("email_verified"))
    return {
        "type": "table",
        "columns": [
            {"key": "email", "label": "Email"},
            {"key": "role", "label": "Role"},
            {"key": "verified", "label": "Verified"},
            {"key": "reports", "label": "Price Updates"},
            {"key": "last_login", "label": "Last Login"},
            {"key": "created", "label": "Created"},
            {"key": "last_ip", "label": "Last IP"},
        ],
        "rows": rows,
        "summary": f"{verified_count} verified / {len(rows)} total user(s)",
    }


def _build_fbos_table() -> dict:
    res = fbo_directory.list_fbos(limit=250)
    fbos = res.get("fbos", [])
    rows = [
        {
            "icao": f["icao"],
            "name": f["name"],
            "phone": f.get("phone") or "-",
            "email": f.get("email") or "-",
            "best_price": f"${f['best_price']:.2f}" if f.get("best_price") is not None else "-",
            "price_source": f.get("last_price_source") or "feed",
            "last_updated": f.get("last_price_updated_iso") or "-",
            "contact_count": int(f.get("contact_count") or 0),
            "opt_out": "Yes" if f.get("opt_out") else "No",
        }
        for f in fbos
    ]
    stats = fbo_directory.get_stats()
    return {
        "type": "table",
        "columns": [
            {"key": "icao", "label": "Airport"},
            {"key": "name", "label": "FBO"},
            {"key": "phone", "label": "Phone"},
            {"key": "email", "label": "Email"},
            {"key": "best_price", "label": "Best 100LL"},
            {"key": "price_source", "label": "Source"},
            {"key": "last_updated", "label": "Updated"},
            {"key": "contact_count", "label": "Emails Sent"},
            {"key": "opt_out", "label": "Opt-Out"},
        ],
        "rows": rows,
        "summary": f"{stats['total_fbos']:,} FBO(s) • {stats['with_email']:,} with email • {stats['with_phone']:,} with phone",
    }


def _build_feedback_table() -> dict:
    items = feedback_store.list_feedback(limit=250)
    rows = [
        {
            "created": item["created_iso"],
            "category": item["category_label"],
            "airport": item["airport_icao"] or "-",
            "contact": item["contact_email"] or "Anonymous",
            "message": item["message"],
            "emailed": "Yes" if item["emailed"] else "No",
        }
        for item in items
    ]
    return {
        "type": "table",
        "columns": [
            {"key": "created", "label": "Submitted"},
            {"key": "category", "label": "Category"},
            {"key": "airport", "label": "Airport"},
            {"key": "contact", "label": "Contact"},
            {"key": "message", "label": "Message"},
            {"key": "emailed", "label": "Emailed"},
        ],
        "rows": rows,
        "summary": f"{len(rows):,} feedback submission(s)",
    }


def _extract_airports_from_request(path_qs: str) -> list[str]:
    parsed = urlsplit(path_qs)
    path = parsed.path or ""
    query = parse_qs(parsed.query)
    codes: list[str] = []

    if path.startswith("/api/airport/"):
        candidate = path[len("/api/airport/"):].strip("/").upper()
        if _CODE_RE.match(candidate):
            codes.append(candidate)
    elif path.startswith("/api/airports/"):
        candidate = path[len("/api/airports/"):].strip("/").upper()
        if candidate and candidate != "SEARCH" and _CODE_RE.match(candidate):
            codes.append(candidate)
    elif path in ("/api/route/plan", "/api/airnav/route"):
        for key in ("origin", "destination"):
            val = (query.get(key) or [""])[0].strip().upper()
            if _CODE_RE.match(val):
                codes.append(val)
    elif path == "/api/airnav":
        for key in ("icao", "ident"):
            val = (query.get(key) or [""])[0].strip().upper()
            if _CODE_RE.match(val):
                codes.append(val)
    elif path.startswith("/api/airnav/"):
        candidate = path[len("/api/airnav/"):].strip("/").upper()
        if candidate not in _AIRNAV_NON_CODES and _CODE_RE.match(candidate):
            codes.append(candidate)

    return codes


def _build_airports_table(log_path: str) -> dict:
    counts: dict[str, dict] = {}
    for line in _iter_log_lines(log_path):
        parsed = _parse_log_line(line)
        if not parsed:
            continue
        ts, _ip, _method, path_qs, _status = parsed
        for code in _extract_airports_from_request(path_qs):
            entry = counts.setdefault(code, {"icao": code, "hits": 0, "last_seen": ts})
            entry["hits"] += 1
            entry["last_seen"] = ts

    rows = sorted(counts.values(), key=lambda r: (-r["hits"], r["icao"]))
    return {
        "type": "table",
        "columns": [
            {"key": "icao", "label": "Airport"},
            {"key": "hits", "label": "Lookups"},
            {"key": "last_seen", "label": "Last Seen"},
        ],
        "rows": rows,
        "summary": f"{len(rows)} airport(s)",
    }


def _build_ips_table(log_path: str) -> dict:
    stats: dict[str, dict] = {}
    for line in _iter_log_lines(log_path):
        parsed = _parse_log_line(line)
        if not parsed:
            continue
        ts, ip, _method, _path_qs, status_code = parsed
        entry = stats.setdefault(ip, {"ip": ip, "requests": 0, "errors": 0, "last_seen": ts})
        entry["requests"] += 1
        if status_code >= 400:
            entry["errors"] += 1
        entry["last_seen"] = ts

    rows = sorted(stats.values(), key=lambda r: (-r["requests"], r["ip"]))
    return {
        "type": "table",
        "columns": [
            {"key": "ip", "label": "IP Address"},
            {"key": "requests", "label": "Requests"},
            {"key": "errors", "label": "Errors"},
            {"key": "last_seen", "label": "Last Seen"},
        ],
        "rows": rows,
        "summary": f"{len(rows)} unique IP(s)",
    }


def _build_status_report() -> dict:
    catalog = load_catalog(directory=DATA_DIR) or {}
    airports = catalog.get("airports", [])
    priced_count = sum(1 for a in airports if a.get("best_price") is not None)

    try:
        cached_count = airnav.count_cached_airports()
    except Exception:
        cached_count = 0

    db_size_label = "0.0 MB"
    try:
        if os.path.isfile(DB_PATH):
            db_bytes = os.path.getsize(DB_PATH)
            for suffix in ("-wal", "-shm"):
                side = DB_PATH + suffix
                if os.path.isfile(side):
                    db_bytes += os.path.getsize(side)
            db_size_label = f"{db_bytes / (1024 * 1024):.2f} MB"
    except OSError:
        pass

    meta_path = os.path.join(DATA_DIR, ".ourairports_meta.json")
    last_synced = "Unknown"
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
            last_synced = meta.get("last_synced_human") or meta.get("last_synced_iso") or "Unknown"
        except Exception:
            pass

    guard_metrics = airnav.guard.get_metrics()
    warmer_status = cache_warmer.get_status()
    pilot_stats = pilot_reports.get_stats()
    intel_stats = price_intel.get_stats()
    fbo_stats = fbo_directory.get_stats()
    fbo_comment_stats = fbo_comments.get_stats()
    backfill_stats = fbo_directory.get_contact_backfill_stats()
    circuit_status = (
        f"OPEN (retry in {guard_metrics['circuit_retry_after']}s) — {guard_metrics['circuit_reason']}"
        if guard_metrics["circuit_open"]
        else "Closed"
    )

    return {
        "type": "report",
        "title": "AvGas Map — Dataset & Cache",
        "sections": [
            {
                "title": "Dataset & Cache Summary",
                "type": "kv",
                "items": [
                    {"label": "App Version", "value": str(current_app.config.get("APP_VERSION", "2.9.0"))},
                    {"label": "Public Airports", "value": f"{len(airports):,}"},
                    {"label": "Priced Airports", "value": f"{priced_count:,}"},
                    {"label": "Cached Airports (SQLite)", "value": f"{cached_count:,}"},
                    {"label": "Unified DB (aerofuel.db)", "value": db_size_label},
                    {"label": "OurAirports Last Synced", "value": last_synced},
                    {"label": "AirNav Cache TTL", "value": f"{airnav.cache_ttl:,}s"},
                ],
            },
            {
                "title": "AirNav Traffic & Guardrails",
                "type": "kv",
                "items": [
                    {
                        "label": "Outbound (1m / 1h / 24h)",
                        "value": f"{guard_metrics['outbound_1m']} / {guard_metrics['outbound_1h']} / {guard_metrics['outbound_24h']}",
                    },
                    {
                        "label": "Global Budget",
                        "value": f"{guard_metrics['global_max_per_minute']}/min, {guard_metrics['global_max_per_hour']}/hr",
                    },
                    {"label": "Upstream Errors (24h)", "value": str(guard_metrics["errors_24h"])},
                    {
                        "label": "Cache Hits / Hit Rate",
                        "value": f"{guard_metrics['cache_hits']:,} ({guard_metrics['cache_hit_rate_pct']}%)",
                    },
                    {
                        "label": "Coalesced Requests (Singleflight)",
                        "value": f"{guard_metrics['coalesced_waits']:,}",
                    },
                    {
                        "label": "Stale Fallbacks / Cooldown Skips",
                        "value": f"{guard_metrics['stale_fallbacks']:,} / {guard_metrics['cooldown_skips']:,}",
                    },
                    {
                        "label": "IP Rate Limits / Budget Blocks",
                        "value": f"{guard_metrics['rate_limited_ips']:,} / {guard_metrics['budget_rejects']:,}",
                    },
                    {"label": "Circuit Breaker", "value": circuit_status},
                    {
                        "label": "Min Delay / Refresh Cooldown",
                        "value": f"{airnav.request_delay:.1f}s / {airnav.refresh_cooldown:,}s",
                    },
                ],
            },
            {
                "title": "Background Cache Warmer",
                "type": "kv",
                "items": [
                    {
                        "label": "Mode / Running",
                        "value": (
                            f"{(warmer_status.get('mode') or ('in_process' if warmer_status['running'] else 'stopped')).replace('_', ' ').title()} / "
                            f"{'Running' if warmer_status['running'] else 'Stopped'}"
                        ),
                    },
                    {
                        "label": "Interval / Stale Threshold",
                        "value": f"{warmer_status['interval_seconds']}s / {round(warmer_status['stale_threshold_seconds'] / 3600, 1)}h",
                    },
                    {
                        "label": "Demand Queue / Grid Hubs",
                        "value": f"{warmer_status['queue_depth']:,} / {warmer_status['grid_hubs_count']:,}",
                    },
                    {
                        "label": "Total Runs / Airports Refreshed",
                        "value": f"{warmer_status['runs_total']:,} / {warmer_status['airports_refreshed_total']:,}",
                    },
                    {
                        "label": "Unsearched Remaining",
                        "value": (
                            f"{warmer_status.get('unsearched_remaining', 0):,} FAA-fuel "
                            f"({warmer_status.get('faa_no_fuel_preempted', 0):,} FAA no-fuel auto-marked No Fuel)"
                        ),
                    },
                    {
                        "label": "No-Fuel Retired / Audit Progress",
                        "value": (
                            f"{warmer_status.get('flagged_no_fuel_count', 0):,} retired • "
                            f"{warmer_status.get('unsearched_checked_total', 0):,} audited "
                            f"({warmer_status.get('unsearched_found_fuel_total', 0):,} fuel found)"
                        ),
                    },
                    {
                        "label": "Last Target / Status",
                        "value": f"{warmer_status['last_icao'] or 'None'} — {warmer_status['last_status']}",
                    },
                    {
                        "label": "Last Run At",
                        "value": warmer_status["last_run_at"] or "Never",
                    },
                ],
            },
            {
                "title": "Pilot Price Reports",
                "type": "kv",
                "items": [
                    {"label": "Verified Pilot Accounts", "value": f"{auth_store.get_stats()['verified_users']:,}"},
                    {"label": "Active Reports", "value": f"{pilot_stats['active_reports']:,}"},
                    {"label": "Airports with Pilot Reports", "value": f"{pilot_stats['airports_with_reports']:,}"},
                    {"label": "Reports (Last 24h)", "value": f"{pilot_stats['reports_24h']:,}"},
                    {"label": "Pilot FBO Comments", "value": f"{fbo_comment_stats['active_comments']:,} ({fbo_comment_stats['airports_with_comments']:,} airports)"},
                    {"label": "Retention TTL", "value": f"{pilot_stats['ttl_days']} days"},
                ],
            },
            {
                "title": "Price Intelligence",
                "type": "kv",
                "items": [
                    {"label": "Price History Points", "value": f"{intel_stats['history_points']:,}"},
                    {"label": "Airports Tracked in History", "value": f"{intel_stats['history_airports']:,}"},
                    {"label": "Pilot Confirmations (14d)", "value": f"{intel_stats['active_confirmations']:,}"},
                    {"label": "Confirmed Airports (14d)", "value": f"{intel_stats['confirmed_airports']:,}"},
                ],
            },
            {
                "title": "FBO Directory",
                "type": "kv",
                "items": [
                    {"label": "Tracked FBOs", "value": f"{fbo_stats['total_fbos']:,}"},
                    {"label": "With Phone", "value": f"{fbo_stats['with_phone']:,}"},
                    {"label": "With Email", "value": f"{fbo_stats['with_email']:,}"},
                    {
                        "label": "Contact Backfill Remaining / Checked",
                        "value": (
                            f"{backfill_stats['airports_needing_backfill']:,} remaining • "
                            f"{backfill_stats['airports_checked']:,} checked "
                            f"({warmer_status.get('fbo_backfill_enriched_total', 0):,} enriched)"
                        ),
                    },
                    {"label": "Direct FBO Updates", "value": f"{fbo_stats['direct_updated']:,}"},
                    {"label": "Outreach Sent (30d)", "value": f"{fbo_stats['outreach_30d']:,}"},
                ],
            },
        ],
    }


@admin_insights_bp.route("/views", methods=["GET"])
def list_views():
    _require_portal_admin()
    return jsonify({"views": VIEWS})


@admin_insights_bp.route("/views/<view_id>", methods=["GET"])
def get_view(view_id: str):
    _require_portal_admin()
    log_path = current_app.config.get("AEROFUEL_LOG_FILE") or os.path.join(DATA_DIR, "aerofuel.log")
    if view_id == "status":
        return jsonify(_build_status_report())
    if view_id in ("access", "errors", "auth"):
        q = request.args.get("q", "")
        try:
            limit = max(1, min(int(request.args.get("lines", "100")), 1000))
        except ValueError:
            limit = 100
        lines, total = _read_log_lines(
            log_path,
            q=q,
            limit=limit,
            errors_only=(view_id == "errors"),
            audit_only=(view_id == "auth"),
        )
        return jsonify({
            "type": "logs",
            "lines": lines,
            "total": total,
        })
    if view_id == "users":
        return jsonify(_build_users_table())
    if view_id == "fbos":
        return jsonify(_build_fbos_table())
    if view_id == "feedback":
        return jsonify(_build_feedback_table())
    if view_id == "airports":
        return jsonify(_build_airports_table(log_path))
    if view_id == "ips":
        return jsonify(_build_ips_table(log_path))
    abort(404)
