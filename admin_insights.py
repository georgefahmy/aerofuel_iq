"""Admin Insights v1 Blueprint for AvGas Map."""

from __future__ import annotations

import hmac
import json
import os
import re
import shutil
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlsplit

try:
    import resource as _resource
except ImportError:  # pragma: no cover - non-POSIX fallback
    _resource = None

from flask import Blueprint, abort, current_app, jsonify, request, session

from aerofuel.auth import append_audit_log
from aerofuel.core import DATA_DIR, DB_PATH, airnav, auth_store, cache_warmer, fbo_comments, fbo_directory, feedback_store, load_catalog, pilot_reports, price_intel
from aerofuel.routes import get_client_ip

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
        "detail_view": "user_detail",
        "detail_key": "email",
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
        "id": "traffic",
        "label": "Traffic & Load",
        "type": "report",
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


def _sanitize_audit_field(val: str, max_len: int = 200) -> str:
    cleaned = re.sub(r"[\r\n|]+", " ", str(val or "")).strip()
    return cleaned[:max_len]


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
    log_path = current_app.config.get("AEROFUEL_LOG_FILE") or os.path.join(DATA_DIR, "aerofuel.log")
    safe_ip = _sanitize_audit_field(get_client_ip(), max_len=64) or "unknown"
    safe_path = _sanitize_audit_field(request.path or "", max_len=200) or "/"
    append_audit_log(log_path, "AUTH", f"ADMIN_AUTH_FAILED | ip={safe_ip} | path={safe_path}")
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


_AUDIT_LOG_RE = re.compile(
    r"\[(AUTH|PRICE_UPDATE|PRICE_CONFIRM|FEEDBACK|SCANNER_BLOCK|"
    r"FBO_ADMIN|FBO_PRICE_UPDATE|FBO_OUTREACH|FBO_SELF_UPDATE|FBO_COMMENT|SYNC_ERROR)\]"
)
_IP_FIELD_RE = re.compile(r"(\|\s*ip=)([^|\s]+)")


def _format_ip_users(emails: list[str]) -> str:
    if not emails:
        return ""
    if len(emails) <= 2:
        return ", ".join(emails)
    return f"{emails[0]}, {emails[1]} +{len(emails) - 2}"


def _build_ip_to_users_map() -> dict[str, list[str]]:
    try:
        return auth_store.get_ip_to_users_map(limit=1000)
    except Exception:
        return {}


def _annotate_log_line_with_user(line: str, ip_map: dict[str, list[str]]) -> str:
    """Append associated user email(s) next to ip=<ip> for Admin Insights display when not already present."""
    if not ip_map or not line:
        return line
    if " user=" in line or " email=" in line or "| user=" in line or "| email=" in line:
        return line

    m_ip = _IP_FIELD_RE.search(line)
    if m_ip:
        ip_val = m_ip.group(2).strip()
        emails = ip_map.get(ip_val)
        if not emails:
            return line
        label = _format_ip_users(emails)
        return f"{line[:m_ip.end()]} ({label}){line[m_ip.end():]}"

    m_legacy = _LEGACY_LOG_RE.match(line)
    if m_legacy:
        ip_val = m_legacy.group(2).strip()
        emails = ip_map.get(ip_val)
        if emails:
            label = _format_ip_users(emails)
            return line.replace(f"| {ip_val} |", f"| {ip_val} ({label}) |", 1)
    return line


def _read_log_lines(
    log_path: str,
    q: str,
    limit: int,
    errors_only: bool = False,
    audit_only: bool = False,
) -> tuple[list[str], int]:
    needle = q.strip().lower()
    ip_map = _build_ip_to_users_map()
    matched: list[str] = []
    for line in _iter_log_lines(log_path):
        if errors_only:
            parsed = _parse_log_line(line)
            if not parsed or parsed[4] < 400:
                continue
        if audit_only and not _AUDIT_LOG_RE.search(line):
            continue
        display_line = _annotate_log_line_with_user(line, ip_map)
        if needle and needle not in display_line.lower():
            continue
        matched.append(display_line)
    return matched[-limit:], len(matched)


def _build_users_table() -> dict:
    users = auth_store.list_users(limit=500)
    rows = []
    for u in users:
        prefs = u.get("preferences") if isinstance(u.get("preferences"), dict) else {}
        home_apt = str(prefs.get("home_airport") or "").strip().upper() or "-"
        rows.append(
            {
                "email": u["email"],
                "role": "Admin" if u.get("is_admin") else "Pilot",
                "verified": "Yes" if u["email_verified"] else "Pending",
                "home": home_apt,
                "reports": int(u.get("report_count", 0) or 0),
                "last_login": u.get("last_login_iso") or "-",
                "created": u.get("created_iso") or "-",
                "last_ip": u.get("last_ip") or "-",
            }
        )
    verified_count = sum(1 for u in users if u.get("email_verified"))
    return {
        "type": "table",
        "detail_view": "user_detail",
        "detail_key": "email",
        "columns": [
            {"key": "email", "label": "Email"},
            {"key": "role", "label": "Role"},
            {"key": "verified", "label": "Verified"},
            {"key": "home", "label": "Home"},
            {"key": "reports", "label": "Price Updates"},
            {"key": "last_login", "label": "Last Login"},
            {"key": "created", "label": "Created"},
            {"key": "last_ip", "label": "Last IP"},
        ],
        "rows": rows,
        "summary": f"{verified_count} verified / {len(rows)} total user(s) • Click a row for details",
    }


def _collect_user_log_lines(
    log_path: str,
    email: str,
    known_ips: set[str],
    limit: int = 100,
) -> tuple[list[str], int]:
    """Return recent aerofuel.log entries matching a user's email or known IP(s)."""
    clean_email = email.strip().lower()
    clean_ips = {ip.strip() for ip in known_ips if ip and ip.strip() not in ("-", "unknown")}
    ip_needles = []
    for ip in sorted(clean_ips):
        ip_needles.append(f"ip={ip} |")
        ip_needles.append(f"| {ip} |")

    matched: list[str] = []
    for line in _iter_log_lines(log_path):
        low = line.lower()
        if clean_email and clean_email in low:
            matched.append(line)
            continue
        if clean_ips:
            parsed = _parse_log_line(line)
            if parsed and parsed[1] in clean_ips:
                matched.append(line)
                continue
            if any(needle in line for needle in ip_needles) or any(
                line.endswith(f"ip={ip}") for ip in clean_ips
            ):
                matched.append(line)
    return matched[-limit:], len(matched)


def _build_user_detail_report(target: str, log_path: str) -> Optional[dict]:
    """Build a detailed report modal payload for a single pilot account."""
    clean_target = (target or "").strip()
    if not clean_target:
        return None

    user = auth_store.get_user_by_email(clean_target)
    if not user and clean_target.isdigit():
        user = auth_store.get_user_by_id(int(clean_target), public_only=False)
    if not user:
        return None

    prefs = user.get("preferences") if isinstance(user.get("preferences"), dict) else {}
    ac = prefs.get("aircraft") if isinstance(prefs.get("aircraft"), dict) else {}
    activity = auth_store.get_user_activity(user["id"], limit=50)
    auth_events = auth_store.get_user_auth_events(user["id"], user["email"], limit=40)

    known_ips: set[str] = set()
    if user.get("last_ip") and user["last_ip"] not in ("-", "unknown"):
        known_ips.add(str(user["last_ip"]).strip())
    for ev in auth_events:
        ev_ip = str(ev.get("ip") or "").strip()
        if ev_ip and ev_ip not in ("-", "unknown"):
            known_ips.add(ev_ip)

    recent_logs, total_logs = _collect_user_log_lines(
        log_path,
        email=user["email"],
        known_ips=known_ips,
        limit=100,
    )

    reports = activity.get("reports") or []
    confirmations = activity.get("confirmations") or []
    comments = activity.get("comments") or []

    svc_labels = {"any": "Any Service", "self": "Self-Serve", "full": "Full-Serve"}
    sort_labels = {
        "eff_price": "Effective $/gal",
        "net_savings": "Net Savings",
        "pump_price": "Pump Price",
        "distance": "Distance",
    }
    rwy_val = str(prefs.get("min_runway") or "0")
    rwy_label = "Any Runway" if rwy_val == "0" else ("Paved Only" if rwy_val == "paved" else f"{int(rwy_val):,}'+ Paved" if rwy_val.isdigit() else rwy_val)

    ac_perf = (
        f"{int(ac.get('tas', 155))} kt • {float(ac.get('gph', 9.0)):.1f} GPH • "
        f"{int(ac.get('usableGal', 42))} gal usable"
    )
    ac_ops = (
        f"{int(ac.get('reserveMin', 45))}m reserve • {int(ac.get('buyGal', 30))} gal fill • "
        f"${int(ac.get('opCostPerHr', 0))}/hr op cost"
    )

    contrib_summary = (
        f"{activity.get('reports_total', 0)} report(s) • "
        f"{activity.get('confirmations_total', 0)} confirm(s) • "
        f"{activity.get('comments_total', 0)} comment(s) "
        f"({activity.get('unique_airports_count', 0)} airport(s))"
    )

    report_rows = [
        {
            "icao": r.get("icao") or "-",
            "fuel": r.get("fuel_type") or "-",
            "service": r.get("service_type") or "-",
            "price": f"${float(r['price']):.2f}" if r.get("price") is not None else "-",
            "fbo": r.get("fbo_name") or "-",
            "status": r.get("status") or "active",
            "created": r.get("created_iso") or "-",
        }
        for r in reports
    ]
    confirm_rows = [
        {
            "icao": c.get("icao") or "-",
            "fuel": c.get("fuel_type") or "-",
            "service": c.get("service_type") or "-",
            "price": f"${float(c['price']):.2f}" if c.get("price") is not None else "-",
            "confirmed": c.get("confirmed_iso") or "-",
        }
        for c in confirmations
    ]
    comment_rows = [
        {
            "icao": cm.get("icao") or "-",
            "fbo": cm.get("fbo_name") or "-",
            "comment": cm.get("comment") or "",
            "created": cm.get("created_iso") or "-",
        }
        for cm in comments
    ]
    event_rows = [
        {
            "created": ev.get("created_iso") or "-",
            "event": ev.get("event_type") or "-",
            "ip": ev.get("ip") or "-",
            "detail": ev.get("detail") or "-",
        }
        for ev in auth_events
    ]

    sections = [
        {
            "title": "Profile",
            "type": "kv",
            "items": [
                {"label": "User ID", "value": f"#{user['id']}"},
                {"label": "Email", "value": user["email"]},
                {"label": "Role", "value": "Admin" if user.get("is_admin") else "Pilot"},
                {"label": "Status", "value": (user.get("status") or "active").title()},
                {"label": "Email Verified", "value": f"Yes ({user.get('verified_iso') or '-'})" if user.get("email_verified") else "Pending"},
                {"label": "Password Set", "value": "Yes" if user.get("has_password") else "No (OTP only)"},
                {"label": "Home Airport", "value": str(prefs.get("home_airport") or "").strip().upper() or "-"},
                {"label": "Priority Fuel", "value": user.get("priority_fuel") or "100LL"},
                {"label": "Created", "value": user.get("created_iso") or "-"},
                {"label": "Last Login", "value": user.get("last_login_iso") or "-"},
                {"label": "Last IP", "value": user.get("last_ip") or "-"},
                {"label": "Known IPs", "value": ", ".join(sorted(known_ips)) if known_ips else "-"},
                {"label": "Contributions", "value": contrib_summary},
            ],
        },
        {
            "title": "Saved Preferences & Aircraft",
            "type": "kv",
            "items": [
                {"label": "Home Airport", "value": str(prefs.get("home_airport") or "").strip().upper() or "Not set"},
                {"label": "Priority Fuel", "value": str(prefs.get("priority_fuel") or user.get("priority_fuel") or "100LL")},
                {"label": "Service Mode", "value": svc_labels.get(str(prefs.get("service_type") or "any"), str(prefs.get("service_type") or "any"))},
                {"label": "Minimum Runway", "value": rwy_label},
                {"label": "Scan Radius", "value": f"{int(prefs.get('default_radius', 50))} {prefs.get('distance_unit', 'NM')}"},
                {"label": "Nearby Sort", "value": sort_labels.get(str(prefs.get("nearby_sort") or "eff_price"), str(prefs.get("nearby_sort") or "eff_price"))},
                {"label": "Fresh Only / Eff Map", "value": f"{'Yes' if prefs.get('fresh_only') else 'No'} / {'Yes' if prefs.get('show_eff_price_on_map') else 'No'}"},
                {"label": "Aircraft Performance", "value": ac_perf},
                {"label": "Fuel & Operating Defaults", "value": ac_ops},
            ],
        },
        {
            "title": f"Price Reports ({activity.get('reports_total', 0)})",
            "type": "table",
            "columns": [
                {"key": "icao", "label": "Airport"},
                {"key": "fuel", "label": "Fuel"},
                {"key": "service", "label": "Service"},
                {"key": "price", "label": "Price"},
                {"key": "fbo", "label": "FBO"},
                {"key": "status", "label": "Status"},
                {"key": "created", "label": "Submitted"},
            ],
            "rows": report_rows,
        },
        {
            "title": f"Price Confirmations ({activity.get('confirmations_total', 0)})",
            "type": "table",
            "columns": [
                {"key": "icao", "label": "Airport"},
                {"key": "fuel", "label": "Fuel"},
                {"key": "service", "label": "Service"},
                {"key": "price", "label": "Price"},
                {"key": "confirmed", "label": "Confirmed"},
            ],
            "rows": confirm_rows,
        },
        {
            "title": f"FBO Comments ({activity.get('comments_total', 0)})",
            "type": "table",
            "columns": [
                {"key": "icao", "label": "Airport"},
                {"key": "fbo", "label": "FBO"},
                {"key": "comment", "label": "Comment"},
                {"key": "created", "label": "Posted"},
            ],
            "rows": comment_rows,
        },
        {
            "title": f"Auth & Account Events ({len(event_rows)})",
            "type": "table",
            "columns": [
                {"key": "created", "label": "Time (UTC)"},
                {"key": "event", "label": "Event"},
                {"key": "ip", "label": "IP"},
                {"key": "detail", "label": "Detail"},
            ],
            "rows": event_rows,
        },
        {
            "title": f"Recent Activity Logs ({total_logs})",
            "type": "logs",
            "lines": recent_logs,
            "total": total_logs,
        },
    ]

    return {
        "type": "report",
        "title": f"Pilot: {user['email']}",
        "sections": sections,
    }


def _parse_log_timestamp(ts_str: str) -> Optional[datetime]:
    """Parse 'YYYY-MM-DD HH:MM:SS UTC' log timestamps into aware UTC datetimes."""
    clean = (ts_str or "").strip()
    if not clean:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(clean, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _normalize_endpoint_path(path_qs: str) -> str:
    """Group dynamic airport/token path segments for traffic aggregation."""
    path = (urlsplit(path_qs).path or "/").strip() or "/"
    if path.startswith("/api/airport/"):
        return "/api/airport/<ICAO>"
    if path.startswith("/api/airports/"):
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 4 and parts[2].upper() != "SEARCH":
            return f"/api/airports/<ICAO>/{'/'.join(parts[3:])}"
        if len(parts) == 3 and parts[2].upper() != "SEARCH":
            return "/api/airports/<ICAO>"
    if path.startswith("/api/admin/airports/"):
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 5:
            return f"/api/admin/airports/<ICAO>/{'/'.join(parts[4:])}"
    if path.startswith("/api/admin/fbos/"):
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 4 and parts[3].isdigit():
            suffix = f"/{'/'.join(parts[4:])}" if len(parts) > 4 else ""
            return f"/api/admin/fbos/<ID>{suffix}"
    if path.startswith("/fbo/update/"):
        return "/fbo/update/<TOKEN>"
    return path


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def _read_system_capacity_metrics(log_path: str) -> list[dict[str, str]]:
    """Collect lightweight host/container CPU, RAM, disk, DB, and process health metrics."""
    items: list[dict[str, str]] = []

    started_at = current_app.config.get("APP_STARTED_AT")
    if isinstance(started_at, (int, float)) and started_at > 0:
        items.append({"label": "Process Uptime", "value": _format_duration(time.time() - started_at)})

    cpu_cores = os.cpu_count() or 1
    try:
        l1, l5, l15 = os.getloadavg()
        ratio = l1 / max(1, cpu_cores)
        health = "Healthy" if ratio < 0.7 else ("Elevated" if ratio < 1.2 else "High")
        items.append({
            "label": f"CPU Load (1m / 5m / 15m • {cpu_cores} cores)",
            "value": f"{l1:.2f} / {l5:.2f} / {l15:.2f} ({health})",
        })
    except (OSError, AttributeError):
        items.append({"label": "CPU Cores", "value": str(cpu_cores)})

    # Host/container memory (Linux /proc/meminfo) + process RSS
    mem_val = ""
    try:
        if os.path.isfile("/proc/meminfo"):
            meminfo: dict[str, int] = {}
            with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                for ln in fh:
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        parts = v.strip().split()
                        if parts and parts[0].isdigit():
                            meminfo[k] = int(parts[0])
            total_kb = meminfo.get("MemTotal", 0)
            avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
            if total_kb > 0:
                used_kb = max(0, total_kb - avail_kb)
                used_pct = (used_kb / total_kb) * 100.0
                mem_val = f"{used_kb / 1024:.0f} MB / {total_kb / 1024:.0f} MB ({used_pct:.0f}% used)"
    except OSError:
        pass

    rss_mb: Optional[float] = None
    try:
        if os.path.isfile("/proc/self/status"):
            with open("/proc/self/status", "r", encoding="utf-8") as fh:
                for ln in fh:
                    if ln.startswith("VmRSS:"):
                        parts = ln.split()
                        if len(parts) >= 2 and parts[1].isdigit():
                            rss_mb = int(parts[1]) / 1024.0
                            break
        elif _resource is not None:
            ru_max = _resource.getrusage(_resource.RUSAGE_SELF).ru_maxrss
            rss_mb = (ru_max / (1024.0 * 1024.0)) if sys.platform == "darwin" else (ru_max / 1024.0)
    except OSError:
        pass

    if mem_val:
        items.append({"label": "System Memory", "value": mem_val})
    if rss_mb is not None:
        items.append({"label": "Worker Process RSS", "value": f"{rss_mb:.1f} MB"})

    try:
        disk_target = DATA_DIR if os.path.isdir(DATA_DIR) else "."
        du = shutil.disk_usage(disk_target)
        free_gb = du.free / (1024 ** 3)
        total_gb = du.total / (1024 ** 3)
        used_pct = ((du.total - du.free) / du.total * 100.0) if du.total > 0 else 0.0
        items.append({
            "label": "Data Storage (SSD)",
            "value": f"{free_gb:.1f} GB free / {total_gb:.1f} GB ({used_pct:.0f}% used)",
        })
    except OSError:
        pass

    db_bytes = 0
    try:
        if os.path.isfile(DB_PATH):
            db_bytes += os.path.getsize(DB_PATH)
            for suffix in ("-wal", "-shm"):
                side = DB_PATH + suffix
                if os.path.isfile(side):
                    db_bytes += os.path.getsize(side)
    except OSError:
        pass

    log_bytes = 0
    try:
        if log_path and os.path.isfile(log_path):
            log_bytes = os.path.getsize(log_path)
    except OSError:
        pass

    items.append({
        "label": "DB / Access Log Size",
        "value": f"{db_bytes / (1024 * 1024):.2f} MB / {log_bytes / (1024 * 1024):.2f} MB",
    })
    items.append({
        "label": "Active Threads (this worker)",
        "value": str(threading.active_count()),
    })
    return items


def _build_traffic_report(log_path: str) -> dict:
    """Build website traffic volume, error rates, top endpoints/IPs, and capacity health."""
    now_utc = datetime.now(timezone.utc)
    cutoff_15m = now_utc - timedelta(minutes=15)
    cutoff_1h = now_utc - timedelta(hours=1)
    cutoff_24h = now_utc - timedelta(hours=24)
    cutoff_7d = now_utc - timedelta(days=7)
    cutoff_14d = now_utc - timedelta(days=14)

    req_15m = req_1h = req_24h = req_7d = req_total = 0
    ips_1h: set[str] = set()
    ips_24h: set[str] = set()
    ips_7d: set[str] = set()
    pages_1h = pages_24h = pages_7d = 0
    status_24h = Counter()
    minute_counts_24h: Counter[str] = Counter()
    scanner_blocks_24h = 0

    hourly: dict[str, dict] = {}
    daily: dict[str, dict] = {}
    endpoints_24h: dict[str, dict] = {}
    ip_24h_stats: dict[str, dict] = {}

    first_ts_str = ""
    last_ts_str = ""

    for line in _iter_log_lines(log_path):
        if "[SCANNER_BLOCK]" in line:
            ts_part = line.split("|", 1)[0].strip()
            dt_blk = _parse_log_timestamp(ts_part)
            if dt_blk and dt_blk >= cutoff_24h:
                scanner_blocks_24h += 1
            continue

        parsed = _parse_log_line(line)
        if not parsed:
            continue
        ts_str, ip, method, path_qs, status_code = parsed
        req_total += 1
        if not first_ts_str:
            first_ts_str = ts_str
        last_ts_str = ts_str

        dt = _parse_log_timestamp(ts_str)
        if not dt:
            continue

        path_only = urlsplit(path_qs).path or "/"
        is_page = method == "GET" and path_only == "/"
        is_api = path_only.startswith("/api/")
        is_4xx = 400 <= status_code < 500
        is_5xx = status_code >= 500

        if dt >= cutoff_14d:
            day_key = dt.strftime("%Y-%m-%d")
            d_entry = daily.setdefault(
                day_key,
                {"date": day_key, "requests": 0, "ips": set(), "pages": 0, "err4": 0, "err5": 0},
            )
            d_entry["requests"] += 1
            d_entry["ips"].add(ip)
            if is_page:
                d_entry["pages"] += 1
            if is_4xx:
                d_entry["err4"] += 1
            elif is_5xx:
                d_entry["err5"] += 1

        if dt >= cutoff_7d:
            req_7d += 1
            ips_7d.add(ip)
            if is_page:
                pages_7d += 1

        if dt >= cutoff_24h:
            req_24h += 1
            ips_24h.add(ip)
            if is_page:
                pages_24h += 1
            status_24h[f"{status_code // 100}xx"] += 1

            min_key = dt.strftime("%Y-%m-%d %H:%M")
            minute_counts_24h[min_key] += 1

            hour_key = dt.strftime("%Y-%m-%d %H:00")
            h_entry = hourly.setdefault(
                hour_key,
                {
                    "hour": hour_key,
                    "requests": 0,
                    "ips": set(),
                    "pages": 0,
                    "api": 0,
                    "err4": 0,
                    "err5": 0,
                    "mins": Counter(),
                },
            )
            h_entry["requests"] += 1
            h_entry["ips"].add(ip)
            if is_page:
                h_entry["pages"] += 1
            if is_api:
                h_entry["api"] += 1
            if is_4xx:
                h_entry["err4"] += 1
            elif is_5xx:
                h_entry["err5"] += 1
            h_entry["mins"][min_key] += 1

            ep_key = f"{method} {_normalize_endpoint_path(path_qs)}"
            ep = endpoints_24h.setdefault(ep_key, {"endpoint": ep_key, "requests": 0, "errors": 0})
            ep["requests"] += 1
            if status_code >= 400:
                ep["errors"] += 1

            ip_stat = ip_24h_stats.setdefault(
                ip,
                {"ip": ip, "req_24h": 0, "req_1h": 0, "errors": 0, "last_seen": ts_str},
            )
            ip_stat["req_24h"] += 1
            if status_code >= 400:
                ip_stat["errors"] += 1
            ip_stat["last_seen"] = ts_str

        if dt >= cutoff_1h:
            req_1h += 1
            ips_1h.add(ip)
            if is_page:
                pages_1h += 1
            if ip in ip_24h_stats:
                ip_24h_stats[ip]["req_1h"] += 1

        if dt >= cutoff_15m:
            req_15m += 1

    rpm_15m = req_15m / 15.0
    if minute_counts_24h:
        peak_min_key, peak_rpm_24h = minute_counts_24h.most_common(1)[0]
        peak_rpm_label = f"{peak_rpm_24h} req/min (at {peak_min_key} UTC)"
    else:
        peak_rpm_24h = 0
        peak_rpm_label = "0 req/min"

    err_24h_total = status_24h["4xx"] + status_24h["5xx"]
    err_rate_24h = (err_24h_total / req_24h * 100.0) if req_24h > 0 else 0.0

    shield = current_app.config.get("SCANNER_SHIELD")
    shield_stats = shield.get_stats() if hasattr(shield, "get_stats") else None
    if shield_stats is not None:
        scanner_label = (
            f"{scanner_blocks_24h} ban(s) in 24h • "
            f"{shield_stats['active_bans']} active ban(s) / {shield_stats['tracked_ips']} watching"
        )
    else:
        scanner_label = f"{scanner_blocks_24h} ban(s) in 24h"

    hourly_rows = [
        {
            "hour": h["hour"],
            "requests": h["requests"],
            "unique_ips": len(h["ips"]),
            "pages": h["pages"],
            "api": h["api"],
            "err4": h["err4"],
            "err5": h["err5"],
            "peak_rpm": h["mins"].most_common(1)[0][1] if h["mins"] else 0,
        }
        for _, h in sorted(hourly.items(), key=lambda kv: kv[0], reverse=True)
    ]

    daily_rows = [
        {
            "date": d["date"],
            "requests": d["requests"],
            "unique_ips": len(d["ips"]),
            "pages": d["pages"],
            "err4": d["err4"],
            "err5": d["err5"],
        }
        for _, d in sorted(daily.items(), key=lambda kv: kv[0], reverse=True)
    ]

    top_ep_rows = [
        {
            "endpoint": ep["endpoint"],
            "requests": ep["requests"],
            "share": f"{(ep['requests'] / req_24h * 100.0):.1f}%" if req_24h > 0 else "0.0%",
            "errors": ep["errors"],
        }
        for ep in sorted(endpoints_24h.values(), key=lambda r: (-r["requests"], r["endpoint"]))[:20]
    ]

    top_ip_rows = sorted(
        ip_24h_stats.values(),
        key=lambda r: (-r["req_24h"], -r["req_1h"], r["ip"]),
    )[:20]

    return {
        "type": "report",
        "title": "AvGas Map — Traffic & System Load",
        "sections": [
            {
                "title": "Traffic Overview",
                "type": "kv",
                "items": [
                    {
                        "label": "Requests (15m / 1h / 24h / 7d)",
                        "value": f"{req_15m:,} / {req_1h:,} / {req_24h:,} / {req_7d:,}",
                    },
                    {
                        "label": "Current Rate (15m avg)",
                        "value": f"{rpm_15m:.1f} req/min",
                    },
                    {
                        "label": "Peak Rate (24h)",
                        "value": peak_rpm_label,
                    },
                    {
                        "label": "Unique IPs (1h / 24h / 7d)",
                        "value": f"{len(ips_1h):,} / {len(ips_24h):,} / {len(ips_7d):,}",
                    },
                    {
                        "label": "Page Loads GET / (1h / 24h / 7d)",
                        "value": f"{pages_1h:,} / {pages_24h:,} / {pages_7d:,}",
                    },
                    {
                        "label": "Status Codes 24h (2xx / 3xx / 4xx / 5xx)",
                        "value": (
                            f"{status_24h['2xx']:,} / {status_24h['3xx']:,} / "
                            f"{status_24h['4xx']:,} / {status_24h['5xx']:,} ({err_rate_24h:.1f}% err)"
                        ),
                    },
                    {
                        "label": "Scanner Shield",
                        "value": scanner_label,
                    },
                    {
                        "label": "Log Window (parsed)",
                        "value": (
                            f"{req_total:,} reqs ({first_ts_str} → {last_ts_str})"
                            if req_total
                            else "No access log entries yet"
                        ),
                    },
                ],
            },
            {
                "title": "System & Capacity Health",
                "type": "kv",
                "items": _read_system_capacity_metrics(log_path),
            },
            {
                "title": f"Hourly Traffic — Last 24h ({len(hourly_rows)} active hr)",
                "type": "table",
                "columns": [
                    {"key": "hour", "label": "Hour (UTC)"},
                    {"key": "requests", "label": "Requests"},
                    {"key": "unique_ips", "label": "Unique IPs"},
                    {"key": "pages", "label": "Page Loads"},
                    {"key": "api", "label": "API Calls"},
                    {"key": "err4", "label": "4xx"},
                    {"key": "err5", "label": "5xx"},
                    {"key": "peak_rpm", "label": "Peak/min"},
                ],
                "rows": hourly_rows,
            },
            {
                "title": f"Daily Traffic — Last 14 Days ({len(daily_rows)} day(s))",
                "type": "table",
                "columns": [
                    {"key": "date", "label": "Date (UTC)"},
                    {"key": "requests", "label": "Requests"},
                    {"key": "unique_ips", "label": "Unique IPs"},
                    {"key": "pages", "label": "Page Loads"},
                    {"key": "err4", "label": "4xx"},
                    {"key": "err5", "label": "5xx"},
                ],
                "rows": daily_rows,
            },
            {
                "title": f"Top Endpoints — Last 24h ({len(top_ep_rows)})",
                "type": "table",
                "columns": [
                    {"key": "endpoint", "label": "Endpoint"},
                    {"key": "requests", "label": "Requests"},
                    {"key": "share", "label": "Share"},
                    {"key": "errors", "label": "4xx/5xx"},
                ],
                "rows": top_ep_rows,
            },
            {
                "title": f"Top IPs — Last 24h ({len(top_ip_rows)})",
                "type": "table",
                "columns": [
                    {"key": "ip", "label": "IP Address"},
                    {"key": "req_24h", "label": "24h Reqs"},
                    {"key": "req_1h", "label": "1h Reqs"},
                    {"key": "errors", "label": "4xx/5xx"},
                    {"key": "last_seen", "label": "Last Seen"},
                ],
                "rows": top_ip_rows,
            },
        ],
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
    ip_map = _build_ip_to_users_map()
    stats: dict[str, dict] = {}
    for line in _iter_log_lines(log_path):
        parsed = _parse_log_line(line)
        if not parsed:
            continue
        ts, ip, _method, _path_qs, status_code = parsed
        entry = stats.setdefault(
            ip,
            {
                "ip": ip,
                "user": _format_ip_users(ip_map.get(ip, [])) or "-",
                "requests": 0,
                "errors": 0,
                "last_seen": ts,
            },
        )
        entry["requests"] += 1
        if status_code >= 400:
            entry["errors"] += 1
        entry["last_seen"] = ts

    rows = sorted(stats.values(), key=lambda r: (-r["requests"], r["ip"]))
    return {
        "type": "table",
        "columns": [
            {"key": "ip", "label": "IP Address"},
            {"key": "user", "label": "User"},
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

    app_version = str(current_app.config.get("APP_VERSION", "unknown"))

    return {
        "type": "report",
        "title": "AvGas Map — Dataset & Cache",
        "app_version": app_version,
        "sections": [
            {
                "title": "Dataset & Cache Summary",
                "type": "kv",
                "items": [
                    {"label": "App Version", "value": f"v{app_version}"},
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
    if view_id == "user_detail":
        target = request.args.get("target", "").strip()
        detail = _build_user_detail_report(target, log_path)
        if detail is None:
            abort(404)
        return jsonify(detail)
    if view_id == "traffic":
        return jsonify(_build_traffic_report(log_path))
    if view_id == "fbos":
        return jsonify(_build_fbos_table())
    if view_id == "feedback":
        return jsonify(_build_feedback_table())
    if view_id == "airports":
        return jsonify(_build_airports_table(log_path))
    if view_id == "ips":
        return jsonify(_build_ips_table(log_path))
    abort(404)
