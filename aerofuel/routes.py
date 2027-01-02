#!/usr/bin/env python3
"""
routes.py
Flask Blueprint for AvGas Map radar and API endpoints in N890GF Tracker.
"""

from __future__ import annotations

import gzip
import hashlib
import hmac
import ipaddress
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import urllib.request
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from flask import Blueprint, Response, current_app, jsonify, redirect, render_template, request, send_from_directory, session

from . import core as _core_mod
from .core import (
    CACHE_DIR,
    DATA_DIR,
    DB_PATH,
    airnav,
    apply_confirmation_fields_to_airport,
    apply_confirmations_to_catalog,
    apply_direct_fbo_prices,
    apply_pilot_reports_to_catalog,
    auth_store,
    cache_warmer,
    coarsen_public_timestamp,
    compute_best_piston_price,
    confirmation_matches_current_price,
    fbo_comments,
    fbo_directory,
    feedback_store,
    find_catalog_airport,
    get_airport_details,
    get_cached_nearby_airports,
    get_private_fueled_airports,
    get_private_map_index,
    get_public_ourairports_lookup,
    get_summary_catalog_bundle,
    get_summary_catalog_bytes,
    invalidate_summary_cache,
    load_catalog,
    merge_public_fbo_contacts,
    pilot_reports,
    price_intel,
    sanitize_public_airport_dict,
    sanitize_public_source,
    search_airports,
    update_stored_fuel_data,
)
try:
    from .core import apply_fbo_directory_update_to_catalog
except ImportError:
    apply_fbo_directory_update_to_catalog = None  # type: ignore[assignment]
from .airnav_client import DEFAULT_USER_AGENT, _urlopen_with_ssl_fallback
from .airnav_guard import (
    AirNavGuardBlocked,
    AirNavUpstreamStatusError,
    DEFAULT_MIN_REQUEST_DELAY,
    DEFAULT_SYNC_MAX_BATCH,
    DEFAULT_SYNC_MIN_DELAY,
)
from .auth import (
    AUTH_CODE_TTL_SECONDS,
    AccountExistsError,
    AuthRateLimitError,
    append_audit_log,
    is_smtp_configured,
    sanitize_audit_value,
    send_verification_email,
    validate_email_address,
)
from .db import get_default_db_path, rate_limit_ip_key
from .fbo_comments import FBOCommentRateLimitError
from .fbo_directory import normalize_fbo_key, validate_price_submission
try:
    from .fbo_directory import FBOSuggestionRateLimitError
except ImportError:
    class FBOSuggestionRateLimitError(RuntimeError):  # type: ignore[no-redef]
        def __init__(self, message: str, retry_after: int = 60):
            super().__init__(message)
            self.retry_after = int(retry_after)
from .feedback import FeedbackRateLimitError, FeedbackValidationError
from .fetch_fuel_data import ALLOWED_OURAIRPORTS_HOSTS
from .local_router import (
    MAX_VIA_WAYPOINTS,
    _normalize_airport_discounts,
    _normalize_program_discounts,
    compute_local_route,
    normalize_via_waypoints,
)
from .pilot_reports import (
    PILOT_REPORT_MAX_PRICE,
    PILOT_REPORT_MAX_PRICE_CAD_L,
    PILOT_REPORT_MIN_PRICE,
    PILOT_REPORT_MIN_PRICE_CAD_L,
    PilotReportRateLimitError,
    evaluate_airnav_baseline,
    merge_pilot_reports_into_airport,
    normalize_currency_and_unit,
)
try:
    from .fx import (
        DEFAULT_USD_CAD_RATE,
        LITRES_PER_US_GAL,
        cad_per_litre_to_usd_per_gal,
        get_fx_snapshot,
        usd_per_gal_to_cad_per_litre,
    )
except ImportError:
    LITRES_PER_US_GAL = 3.785411784
    DEFAULT_USD_CAD_RATE = 1.38

    def cad_per_litre_to_usd_per_gal(cad_per_litre: float, usd_cad: float = DEFAULT_USD_CAD_RATE) -> float:
        rate = float(usd_cad) if usd_cad else DEFAULT_USD_CAD_RATE
        return round((float(cad_per_litre) * LITRES_PER_US_GAL) / rate, 4)

    def usd_per_gal_to_cad_per_litre(usd_per_gal: float, usd_cad: float = DEFAULT_USD_CAD_RATE) -> float:
        rate = float(usd_cad) if usd_cad else DEFAULT_USD_CAD_RATE
        return round((float(usd_per_gal) * rate) / LITRES_PER_US_GAL, 3)

    def get_fx_snapshot(db_path=None, allow_network: bool = False):
        return {
            "usd_cad": DEFAULT_USD_CAD_RATE,
            "as_of": None,
            "source": "fallback",
            "litres_per_us_gal": LITRES_PER_US_GAL,
        }
try:
    from .ca_fuel_feed import sync_canada_fuel_feed
except ImportError:
    sync_canada_fuel_feed = None  # type: ignore[assignment]
from .price_intelligence import PISTON_FUEL_GRADES, PriceConfirmationRateLimitError, _normalize_fuel_grade, _normalize_service
from .turnstile import (
    get_turnstile_site_key,
    require_turnstile_for_request,
    require_turnstile_for_request_with_reason,
)

aerofuel_bp = Blueprint("aerofuel", __name__)
_INITIAL_DATA_DIR = DATA_DIR
_IDENT_RE = re.compile(r"^[A-Z0-9]{3,5}$")
_DEFAULT_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.1/32"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("172.16.0.0/12"),
)
_LOCAL_ROUTE_RATE_LOCK = threading.Lock()
_LOCAL_ROUTE_IP_BUCKETS: OrderedDict[str, deque] = OrderedDict()
_LOCAL_ROUTE_IP_MAX_KEYS = 4096
_LOCAL_ROUTE_WINDOW_SECONDS = int(os.environ.get("AEROFUEL_LOCAL_ROUTE_WINDOW_SECONDS", "60"))
_LOCAL_ROUTE_IP_LIMIT = int(os.environ.get("AEROFUEL_LOCAL_ROUTE_IP_LIMIT", "30"))
_DETAIL_RATE_LOCK = threading.Lock()
_DETAIL_IP_BUCKETS: OrderedDict[str, deque] = OrderedDict()
_DETAIL_IP_MAX_KEYS = 4096
_DETAIL_WINDOW_SECONDS = 60
_DETAIL_RATE_LIMIT_PER_MIN = int(os.environ.get("AEROFUEL_DETAIL_RATE_LIMIT_PER_MIN", "120"))
_ADMIN_AUTH_FAIL_LOCK = threading.Lock()
_ADMIN_AUTH_FAIL_BUCKETS: OrderedDict[str, deque] = OrderedDict()
_ADMIN_AUTH_FAIL_MAX_KEYS = 4096
_ADMIN_AUTH_FAIL_WINDOW_SECONDS = int(os.environ.get("AEROFUEL_ADMIN_AUTH_FAIL_WINDOW_SECONDS", "900"))
_ADMIN_AUTH_FAIL_LIMIT = int(os.environ.get("AEROFUEL_ADMIN_AUTH_FAIL_LIMIT", "20"))
_PREFS_RATE_LOCK = threading.Lock()
_PREFS_USER_BUCKETS: OrderedDict[str, deque] = OrderedDict()
_PREFS_MAX_KEYS = 4096
_PREFS_WINDOW_SECONDS = 60
_PREFS_LIMIT_PER_MIN = int(os.environ.get("AEROFUEL_PREFS_RATE_LIMIT_PER_MIN", "30"))
_FBO_UPDATE_RATE_LOCK = threading.Lock()
_FBO_UPDATE_IP_BUCKETS: OrderedDict[str, deque] = OrderedDict()
_FBO_UPDATE_MAX_KEYS = 4096
_FBO_UPDATE_WINDOW_SECONDS = 60
_FBO_UPDATE_LIMIT_PER_MIN = int(os.environ.get("AEROFUEL_FBO_UPDATE_RATE_LIMIT_PER_MIN", "30"))
_CSRF_GUARDED_PREFIXES = (
    "/api/auth/",
    "/api/account",
    "/api/admin/",
    "/api/airports/",
    "/api/reports/",
    "/api/airnav/",
    "/api/ourairports/sync",
    "/api/faa-nasr/sync",
    "/api/feedback",
    "/api/route/plan",
)
_GENERIC_FBO_PLACEHOLDERS = frozenset({
    "local fuel",
    "self-serve island",
    "local fuel / self-serve",
    "pilot reported pump",
    "airpark / self-serve",
})


def _get_trusted_proxy_networks():
    raw = os.environ.get("AEROFUEL_TRUSTED_PROXIES", "").strip()
    if raw:
        nets = []
        for token in re.split(r"[\s,]+", raw):
            token = token.strip()
            if not token:
                continue
            try:
                nets.append(ipaddress.ip_network(token, strict=False))
            except ValueError:
                continue
        return nets
    return list(_DEFAULT_TRUSTED_PROXY_NETS)


def _trust_cf_header() -> bool:
    raw = os.environ.get("AEROFUEL_TRUST_CF_HEADER", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _parse_valid_ip(raw_ip: str | None) -> str | None:
    if not raw_ip:
        return None
    candidate = str(raw_ip).strip().strip("[]")
    if not candidate:
        return None
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _is_trusted_proxy(ip_str: str | None) -> bool:
    parsed_str = _parse_valid_ip(ip_str)
    if not parsed_str:
        return False
    ip_obj = ipaddress.ip_address(parsed_str)
    return any(ip_obj in net for net in _get_trusted_proxy_networks())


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


def _has_machine_admin_auth() -> bool:
    """Return True when portal proxy secret or admin bearer/header token verifies."""
    proxy_secret = _get_proxy_secret()
    admin_token = os.environ.get("AEROFUEL_ADMIN_TOKEN", "").strip()

    req_secret = request.headers.get("X-Auth-Proxy-Secret", "")
    req_role = request.headers.get("X-Auth-User-Role", "")
    if proxy_secret and hmac.compare_digest(req_secret, proxy_secret) and req_role == "admin":
        return True

    bearer = request.headers.get("Authorization", "")
    bearer_token = bearer[7:].strip() if bearer.startswith("Bearer ") else ""
    req_token = request.headers.get("X-Admin-Token", "").strip() or bearer_token
    if admin_token and req_token and hmac.compare_digest(req_token, admin_token):
        return True

    return False


def _is_admin_request() -> bool:
    """Return True when portal proxy secret, admin token header, or verified admin user session verifies."""
    if _has_machine_admin_auth():
        return True

    current_user = _get_current_user()
    if current_user and current_user.get("is_admin"):
        return True

    return False


def _check_admin_auth_fail_throttle(ip: str, *, record_failure: bool = False) -> tuple[bool, int]:
    """Per-IP (/64 for IPv6) bounded-LRU throttle for repeated failed admin authorization attempts."""
    if _is_loopback_client(ip):
        return True, 0
    limit = max(0, int(_ADMIN_AUTH_FAIL_LIMIT))
    window = max(0, int(_ADMIN_AUTH_FAIL_WINDOW_SECONDS))
    if limit <= 0 or window <= 0:
        return True, 0
    now = time.time()
    cutoff = now - float(window)
    key = rate_limit_ip_key(ip)
    max_keys = max(1, int(_ADMIN_AUTH_FAIL_MAX_KEYS))
    with _ADMIN_AUTH_FAIL_LOCK:
        bucket = _ADMIN_AUTH_FAIL_BUCKETS.get(key)
        if bucket is not None:
            _ADMIN_AUTH_FAIL_BUCKETS.move_to_end(key)
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, int((bucket[0] + window) - now + 0.999))
                return False, retry_after
        if record_failure:
            if bucket is None:
                while len(_ADMIN_AUTH_FAIL_BUCKETS) >= max_keys:
                    _ADMIN_AUTH_FAIL_BUCKETS.popitem(last=False)
                bucket = deque()
                _ADMIN_AUTH_FAIL_BUCKETS[key] = bucket
            bucket.append(now)
            if len(bucket) >= limit:
                retry_after = max(1, int((bucket[0] + window) - now + 0.999))
                return False, retry_after
    return True, 0


def _require_strict_admin(message: str = "Admin authorization required"):
    """Strictly require verified admin credentials (fail-closed) with failure audit logging & throttling."""
    client_ip = _get_client_ip()
    allowed, retry_after = _check_admin_auth_fail_throttle(client_ip, record_failure=False)
    if not allowed:
        resp = jsonify({
            "status": "error",
            "rate_limited": True,
            "retry_after": retry_after,
            "message": f"Too many failed admin authorization attempts. Try again in {retry_after}s.",
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry_after)
        return resp
    if _is_admin_request():
        return None
    safe_ip = sanitize_audit_value(client_ip, max_len=64)
    safe_path = sanitize_audit_value(request.path or "", max_len=160)
    _audit_log("AUTH", f"ADMIN_AUTH_FAILED | ip={safe_ip} | path={safe_path}")
    still_ok, retry_after = _check_admin_auth_fail_throttle(client_ip, record_failure=True)
    if not still_ok:
        resp = jsonify({
            "status": "error",
            "rate_limited": True,
            "retry_after": retry_after,
            "message": f"Too many failed admin authorization attempts. Try again in {retry_after}s.",
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry_after)
        return resp
    return jsonify({"status": "error", "message": message}), 403


_require_sync_admin = _require_strict_admin


def _get_client_ip() -> str:
    """Resolve real client IP, trusting proxy headers only when peer is a configured trusted proxy."""
    raw_peer = request.environ.get("aerofuel.peer_addr") or request.remote_addr
    valid_peer = _parse_valid_ip(raw_peer)
    if valid_peer and _is_trusted_proxy(valid_peer):
        if _trust_cf_header():
            cf_ip = _parse_valid_ip(request.headers.get("CF-Connecting-IP"))
            if cf_ip:
                return cf_ip
        proxied_remote = _parse_valid_ip(request.remote_addr)
        if proxied_remote:
            return proxied_remote
        return valid_peer
    return valid_peer or "unknown"


get_client_ip = _get_client_ip


def _is_loopback_client(ip: str | None) -> bool:
    """Return True when resolved client IP is loopback (IPv4 127/8, ::1, IPv4-mapped loopback, or localhost)."""
    if not ip:
        return False
    raw = str(ip).strip().strip("[]")
    if not raw:
        return False
    if raw.lower() == "localhost":
        return True
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(addr.is_loopback)


def _check_local_route_rate_limit(ip: str) -> tuple[bool, int]:
    """Lightweight sliding-window per-IP (/64 for IPv6) throttle with hard-capped LRU buckets."""
    if _LOCAL_ROUTE_IP_LIMIT <= 0 or _LOCAL_ROUTE_WINDOW_SECONDS <= 0:
        return True, 0
    now = time.time()
    cutoff = now - float(_LOCAL_ROUTE_WINDOW_SECONDS)
    key = rate_limit_ip_key(ip)
    max_keys = max(1, int(_LOCAL_ROUTE_IP_MAX_KEYS))
    with _LOCAL_ROUTE_RATE_LOCK:
        bucket = _LOCAL_ROUTE_IP_BUCKETS.get(key)
        if bucket is None:
            while len(_LOCAL_ROUTE_IP_BUCKETS) >= max_keys:
                _LOCAL_ROUTE_IP_BUCKETS.popitem(last=False)
            bucket = deque()
            _LOCAL_ROUTE_IP_BUCKETS[key] = bucket
        else:
            _LOCAL_ROUTE_IP_BUCKETS.move_to_end(key)
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= _LOCAL_ROUTE_IP_LIMIT:
            retry_after = max(1, int((bucket[0] + _LOCAL_ROUTE_WINDOW_SECONDS) - now + 0.999))
            return False, retry_after
        bucket.append(now)
    return True, 0


def _get_detail_rate_limit_per_min() -> int:
    raw = os.environ.get("AEROFUEL_DETAIL_RATE_LIMIT_PER_MIN")
    if raw is not None and str(raw).strip() != "":
        try:
            return max(0, int(str(raw).strip()))
        except ValueError:
            pass
    return int(_DETAIL_RATE_LIMIT_PER_MIN)


def _check_detail_rate_limit(ip: str) -> tuple[bool, int]:
    """Lightweight hard-capped LRU per-IP (/64 for IPv6) rate limiter for airport detail/history endpoints."""
    limit = _get_detail_rate_limit_per_min()
    if limit <= 0 or _DETAIL_WINDOW_SECONDS <= 0:
        return True, 0
    now = time.time()
    cutoff = now - float(_DETAIL_WINDOW_SECONDS)
    key = rate_limit_ip_key(ip)
    max_keys = max(1, int(_DETAIL_IP_MAX_KEYS))
    with _DETAIL_RATE_LOCK:
        bucket = _DETAIL_IP_BUCKETS.get(key)
        if bucket is None:
            while len(_DETAIL_IP_BUCKETS) >= max_keys:
                _DETAIL_IP_BUCKETS.popitem(last=False)
            bucket = deque()
            _DETAIL_IP_BUCKETS[key] = bucket
        else:
            _DETAIL_IP_BUCKETS.move_to_end(key)
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int((bucket[0] + _DETAIL_WINDOW_SECONDS) - now + 0.999))
            return False, retry_after
        bucket.append(now)
    return True, 0


def _enforce_detail_rate_limit():
    """Apply per-IP (/64) detail/history rate limit for non-admin, non-loopback callers."""
    if _is_admin_request():
        return None
    client_ip = _get_client_ip()
    if _is_loopback_client(client_ip):
        return None
    allowed, retry_after = _check_detail_rate_limit(client_ip)
    if not allowed:
        resp = jsonify({
            "status": "error",
            "rate_limited": True,
            "retry_after": retry_after,
            "message": f"Airport detail rate limit reached. Please try again in {retry_after}s.",
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry_after)
        return resp
    return None


def _check_bounded_rate_limit(
    lock: threading.Lock,
    buckets: OrderedDict,
    key: str,
    limit: int,
    window: int,
    max_keys: int,
) -> tuple[bool, int]:
    """Generic sliding-window bounded-LRU rate limiter."""
    if limit <= 0 or window <= 0:
        return True, 0
    now = time.time()
    cutoff = now - float(window)
    cap = max(1, int(max_keys))
    with lock:
        bucket = buckets.get(key)
        if bucket is None:
            while len(buckets) >= cap:
                buckets.popitem(last=False)
            bucket = deque()
            buckets[key] = bucket
        else:
            buckets.move_to_end(key)
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int((bucket[0] + window) - now + 0.999))
            return False, retry_after
        bucket.append(now)
    return True, 0


def _check_prefs_rate_limit(user_id: int) -> tuple[bool, int]:
    return _check_bounded_rate_limit(
        _PREFS_RATE_LOCK,
        _PREFS_USER_BUCKETS,
        str(int(user_id)),
        int(_PREFS_LIMIT_PER_MIN),
        int(_PREFS_WINDOW_SECONDS),
        int(_PREFS_MAX_KEYS),
    )


def _check_fbo_update_rate_limit(ip: str) -> tuple[bool, int]:
    return _check_bounded_rate_limit(
        _FBO_UPDATE_RATE_LOCK,
        _FBO_UPDATE_IP_BUCKETS,
        rate_limit_ip_key(ip),
        int(_FBO_UPDATE_LIMIT_PER_MIN),
        int(_FBO_UPDATE_WINDOW_SECONDS),
        int(_FBO_UPDATE_MAX_KEYS),
    )


def _parse_json_dict_body():
    """Parse optional JSON request body, ensuring non-empty JSON payloads are JSON objects (dicts)."""
    raw = request.get_json(silent=True)
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return None, (
            jsonify({"status": "error", "message": "Request body must be a JSON object."}),
            400,
        )
    return raw, None


def _resolve_safe_outreach_base_url(raw_base_url: str) -> str:
    """Validate outreach base_url against canonical AEROFUEL_PUBLIC_BASE_URL (or localhost/127.0.0.1)."""
    canonical = (
        os.environ.get("AEROFUEL_PUBLIC_BASE_URL", "https://avgas-map.com").strip()
        or "https://avgas-map.com"
    ).rstrip("/")
    candidate = str(raw_base_url or "").strip().rstrip("/")
    if not candidate:
        return canonical
    parsed_cand = urlsplit(candidate)
    parsed_canon = urlsplit(canonical)
    if (
        parsed_cand.scheme not in ("http", "https")
        or not parsed_cand.netloc
        or parsed_cand.username
        or parsed_cand.password
        or parsed_cand.query
        or parsed_cand.fragment
    ):
        raise ValueError("Invalid base_url: must be a clean http(s) origin.")
    cand_host = (parsed_cand.hostname or "").lower()
    if cand_host in ("localhost", "127.0.0.1"):
        return f"{parsed_cand.scheme}://{parsed_cand.netloc}"
    if (
        parsed_cand.scheme == parsed_canon.scheme
        and parsed_cand.netloc.lower() == parsed_canon.netloc.lower()
    ):
        return f"{parsed_cand.scheme}://{parsed_cand.netloc}"
    raise ValueError("Invalid base_url: origin must match configured public URL.")


def _csrf_protect_mutations():
    """Enforce same-origin Origin/Referer/Sec-Fetch-Site checks on mutating requests (invoked app-wide by app.py)."""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    path = request.path or ""
    if path.startswith("/fbo/update/"):
        return None
    if _has_machine_admin_auth():
        return None

    has_session_cookie = bool(session.get("user_id"))
    is_guarded_path = any(path == p or path.startswith(p) for p in _CSRF_GUARDED_PREFIXES)
    if not has_session_cookie and not is_guarded_path:
        return None

    sec_fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
        return jsonify({"status": "error", "message": "Cross-site request blocked."}), 403

    expected_host = (request.host or "").strip().lower()
    origin = (request.headers.get("Origin") or "").strip()
    referer = (request.headers.get("Referer") or "").strip()
    allowed_schemes = ("https",) if request.is_secure else ("http", "https")

    if origin:
        parsed = urlsplit(origin)
        if parsed.scheme not in allowed_schemes or (parsed.netloc or "").lower() != expected_host:
            return jsonify({"status": "error", "message": "Invalid request origin."}), 403
        return None

    if referer:
        parsed = urlsplit(referer)
        if parsed.scheme not in allowed_schemes or (parsed.netloc or "").lower() != expected_host:
            return jsonify({"status": "error", "message": "Invalid request referer."}), 403
        return None

    if sec_fetch_site:
        return None

    if not current_app.testing:
        has_xrw = bool((request.headers.get("X-Requested-With") or "").strip())
        if not request.is_json and not has_xrw:
            return jsonify({"status": "error", "message": "Missing same-origin verification header."}), 403
    return None


def _get_current_user():
    uid = session.get("user_id")
    sv = session.get("session_version")
    if not uid or sv is None:
        if uid:
            session.clear()
        return None
    user = auth_store.get_user_by_id(uid, expected_session_version=sv)
    if not user:
        session.clear()
        return None
    return user


def _audit_log(tag: str, detail: str) -> None:
    try:
        log_file = current_app.config.get("AEROFUEL_LOG_FILE")
    except RuntimeError:
        log_file = None
    append_audit_log(log_file, tag, detail)


def _establish_user_session(user: dict) -> None:
    session.clear()
    session.permanent = True
    session["user_id"] = user["id"]
    session["user_email"] = user["email"]
    session["session_version"] = auth_store.get_session_version(user["id"])


def _dev_log_codes_allowed() -> bool:
    if os.environ.get("AEROFUEL_DEV_LOG_CODES", "").strip().lower() in ("1", "true", "yes"):
        return True
    try:
        return bool(current_app.debug or current_app.testing)
    except RuntimeError:
        return False


def _send_or_log_code(
    issued: dict,
    ip: str,
    purpose: str = "verify",
    log_prefix: str = "CODE",
):
    email = issued["email"]
    code = issued["code"]
    expires_in = int(issued.get("expires_in", AUTH_CODE_TTL_SECONDS))
    ttl_minutes = max(1, round(expires_in / 60))

    if is_smtp_configured():
        sent, send_msg = send_verification_email(
            email,
            code,
            ttl_minutes=ttl_minutes,
            purpose=purpose,
            db_path=getattr(auth_store, "db_path", None),
        )
        if not sent:
            _audit_log(
                "AUTH",
                f"{log_prefix}_SEND_FAILED | ip={sanitize_audit_value(ip, 64)} | email={sanitize_audit_value(email)} | err={sanitize_audit_value(send_msg)}",
            )
            auth_store.record_event(
                f"{log_prefix}_SEND_FAILED",
                email=email,
                user_id=issued["user_id"],
                ip=ip,
                detail=send_msg,
            )
            return jsonify({
                "status": "error",
                "message": "Unable to deliver verification email right now. Please try again later.",
            }), 503
        _audit_log(
            "AUTH",
            f"{log_prefix}_SENT | ip={sanitize_audit_value(ip, 64)} | email={sanitize_audit_value(email)} | delivered=true",
        )
        if purpose == "reset":
            msg_text = "If an account exists for that email, a password reset code has been sent."
        elif log_prefix == "CODE":
            msg_text = "If an unverified account exists for that email, a verification code has been sent."
        else:
            msg_text = "Verification code sent! Check your email inbox."
        return jsonify({
            "status": "ok",
            "email": email,
            "expires_in": expires_in,
            "delivered": True,
            "dev_log_only": False,
            "verification_required": purpose != "reset",
            "message": msg_text,
        })

    if not _dev_log_codes_allowed():
        _audit_log(
            "AUTH",
            f"{log_prefix}_SMTP_UNCONFIGURED | ip={sanitize_audit_value(ip, 64)} | email={sanitize_audit_value(email)}",
        )
        return jsonify({
            "status": "error",
            "message": "Email delivery is not configured on this server.",
        }), 503

    _audit_log(
        "AUTH",
        f"DEV_{log_prefix}_CODE | ip={sanitize_audit_value(ip, 64)} | email={sanitize_audit_value(email)} | code={sanitize_audit_value(code, 16)}",
    )
    print(f"[AUTH] DEV_{log_prefix}_CODE for {email}: {code}", file=sys.stderr)
    return jsonify({
        "status": "ok",
        "email": email,
        "expires_in": expires_in,
        "delivered": False,
        "dev_log_only": True,
        "verification_required": purpose != "reset",
        "message": "SMTP is not configured on this local server. Check the server log for your 6-digit verification code.",
    })


def _rate_limit_response(ip: str, action_tag: str, rl_err: AuthRateLimitError):
    _audit_log(
        "AUTH",
        f"{action_tag} | ip={sanitize_audit_value(ip, 64)} | reason={sanitize_audit_value(rl_err)}",
    )
    resp = jsonify({
        "status": "error",
        "rate_limited": True,
        "retry_after": rl_err.retry_after,
        "message": str(rl_err),
    })
    resp.status_code = 429
    resp.headers["Retry-After"] = str(rl_err.retry_after)
    return resp


@aerofuel_bp.route("/api/auth/me", methods=["GET"])
def api_auth_status():
    """Return current pilot authentication state."""
    user = _get_current_user()
    payload = {
        "status": "ok",
        "authenticated": bool(user),
        "user": user,
    }
    if user:
        if user.get("is_admin"):
            payload["smtp_configured"] = is_smtp_configured()
        payload["quarantined_reports"] = pilot_reports.get_user_quarantined_reports(
            user["id"],
            user.get("email", ""),
        )
    return jsonify(payload)


@aerofuel_bp.route("/api/auth/register", methods=["POST"])
def api_auth_register():
    """Register a pilot account with email + password and send a 6-digit email verification code."""
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("website"):
        return jsonify({"status": "error", "message": "Invalid request"}), 400

    ip = _get_client_ip()
    ok_ts, ts_reason, ts_err = require_turnstile_for_request_with_reason(payload, "register", remote_ip=ip)
    if not ok_ts:
        _audit_log(
            "AUTH",
            f"REGISTER_TURNSTILE_FAILED | ip={sanitize_audit_value(ip, 64)} | reason={sanitize_audit_value(ts_reason)}",
        )
        return ts_err

    try:
        issued = auth_store.register_with_password(
            payload.get("email", ""),
            payload.get("password", ""),
            ip=ip,
        )
    except AuthRateLimitError as rl_err:
        return _rate_limit_response(ip, "REGISTER_RATE_LIMITED", rl_err)
    except AccountExistsError as exists_err:
        return jsonify({"status": "error", "account_exists": True, "message": str(exists_err)}), 409
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400

    _audit_log(
        "AUTH",
        f"ACCOUNT_REGISTERED | ip={sanitize_audit_value(ip, 64)} | email={sanitize_audit_value(issued['email'])} | id={issued['user_id']}",
    )
    return _send_or_log_code(issued, ip=ip, purpose="verify", log_prefix="VERIFY")


@aerofuel_bp.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    """Sign in with email + password after email verification."""
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("website"):
        return jsonify({"status": "error", "message": "Invalid request"}), 400

    ip = _get_client_ip()
    try:
        ok, msg, user, err_code = auth_store.login_with_password(
            payload.get("email", ""),
            payload.get("password", ""),
            ip=ip,
        )
    except AuthRateLimitError as rl_err:
        return _rate_limit_response(ip, "LOGIN_RATE_LIMITED", rl_err)

    ok_email, clean_email_or_err = validate_email_address(payload.get("email"))
    clean_email = clean_email_or_err if ok_email else str(payload.get("email") or "").strip().lower()

    if not ok or not user:
        _audit_log(
            "AUTH",
            f"LOGIN_FAILED | ip={sanitize_audit_value(ip, 64)} | email={sanitize_audit_value(clean_email)} | code={sanitize_audit_value(err_code, 64)}",
        )
        if err_code == "verification_required":
            return jsonify({
                "status": "error",
                "verification_required": True,
                "email": clean_email,
                "message": msg,
            }), 403
        status_code = 403 if err_code == "account_disabled" else (400 if err_code == "invalid_input" else 401)
        return jsonify({"status": "error", "message": msg}), status_code

    _establish_user_session(user)
    _audit_log(
        "AUTH",
        f"LOGIN_PASSWORD | ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(user['email'])} | id={user['id']}",
    )
    return jsonify({
        "status": "ok",
        "authenticated": True,
        "user": user,
    })


@aerofuel_bp.route("/api/auth/request-code", methods=["POST"])
def api_auth_request_code():
    """Resend a single-use 6-digit email verification code for an existing unverified account."""
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("website"):
        return jsonify({"status": "error", "message": "Invalid request"}), 400

    ip = _get_client_ip()
    raw_email = payload.get("email", "")
    ok_email, clean_email_or_err = validate_email_address(raw_email)
    clean_email = clean_email_or_err if ok_email else str(raw_email or "").strip().lower()

    if not is_smtp_configured() and not _dev_log_codes_allowed():
        return jsonify({
            "status": "error",
            "message": "Email delivery is not configured on this server.",
        }), 503

    try:
        issued = auth_store.create_verification_code(raw_email, ip=ip)
    except AuthRateLimitError as rl_err:
        return _rate_limit_response(ip, "CODE_RATE_LIMITED", rl_err)
    except LookupError:
        # Generic 200 prevents account/verification-state enumeration
        _audit_log(
            "AUTH",
            f"CODE_REQUEST_SUPPRESSED | ip={sanitize_audit_value(ip, 64)} | email={sanitize_audit_value(clean_email)}",
        )
        return jsonify({
            "status": "ok",
            "email": clean_email,
            "expires_in": AUTH_CODE_TTL_SECONDS,
            "delivered": is_smtp_configured(),
            "dev_log_only": not is_smtp_configured(),
            "verification_required": True,
            "message": "If an unverified account exists for that email, a verification code has been sent.",
        })
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400

    return _send_or_log_code(issued, ip=ip, purpose="verify", log_prefix="CODE")


@aerofuel_bp.route("/api/auth/verify-code", methods=["POST"])
def api_auth_verify_code():
    """Verify 6-digit email code and establish a signed pilot session cookie."""
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("website"):
        return jsonify({"status": "error", "message": "Invalid request"}), 400

    ip = _get_client_ip()
    ok_email, clean_email_or_err = validate_email_address(payload.get("email"))
    clean_email = clean_email_or_err if ok_email else str(payload.get("email") or "").strip().lower()

    try:
        ok, msg, user = auth_store.verify_code(payload.get("email"), payload.get("code"), ip=ip)
    except AuthRateLimitError as rl_err:
        return _rate_limit_response(ip, "VERIFY_RATE_LIMITED", rl_err)
    if not ok or not user:
        _audit_log(
            "AUTH",
            f"CODE_FAILED | ip={sanitize_audit_value(ip, 64)} | email={sanitize_audit_value(clean_email)} | reason={sanitize_audit_value(msg)}",
        )
        return jsonify({"status": "error", "message": msg}), 400

    _establish_user_session(user)
    _audit_log(
        "AUTH",
        f"LOGIN_VERIFIED | ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(user['email'])} | id={user['id']}",
    )
    return jsonify({
        "status": "ok",
        "authenticated": True,
        "user": user,
    })


@aerofuel_bp.route("/api/auth/forgot-password", methods=["POST"])
def api_auth_forgot_password():
    """Send a 6-digit password-reset verification code to an existing account email."""
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("website"):
        return jsonify({"status": "error", "message": "Invalid request"}), 400

    ip = _get_client_ip()
    ok_ts, ts_reason, ts_err = require_turnstile_for_request_with_reason(payload, "forgot_password", remote_ip=ip)
    if not ok_ts:
        _audit_log(
            "AUTH",
            f"RESET_TURNSTILE_FAILED | ip={sanitize_audit_value(ip, 64)} | reason={sanitize_audit_value(ts_reason)}",
        )
        return ts_err

    raw_email = payload.get("email", "")
    ok_email, clean_email_or_err = validate_email_address(raw_email)
    clean_email = clean_email_or_err if ok_email else str(raw_email or "").strip().lower()

    if not is_smtp_configured() and not _dev_log_codes_allowed():
        return jsonify({
            "status": "error",
            "message": "Email delivery is not configured on this server.",
        }), 503

    try:
        issued = auth_store.create_verification_code(
            raw_email,
            ip=ip,
            require_existing=True,
            event_type="PASSWORD_RESET_REQUESTED",
            purpose="reset",
        )
    except AuthRateLimitError as rl_err:
        return _rate_limit_response(ip, "RESET_RATE_LIMITED", rl_err)
    except LookupError:
        # Generic 200 prevents account enumeration while preserving identical response shape
        _audit_log(
            "AUTH",
            f"RESET_UNKNOWN_EMAIL | ip={sanitize_audit_value(ip, 64)} | email={sanitize_audit_value(clean_email)}",
        )
        return jsonify({
            "status": "ok",
            "email": clean_email,
            "expires_in": AUTH_CODE_TTL_SECONDS,
            "delivered": is_smtp_configured(),
            "dev_log_only": not is_smtp_configured(),
            "verification_required": False,
            "message": "If an account exists for that email, a password reset code has been sent.",
        })
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400

    return _send_or_log_code(issued, ip=ip, purpose="reset", log_prefix="RESET")


@aerofuel_bp.route("/api/auth/reset-password", methods=["POST"])
def api_auth_reset_password():
    """Verify a 6-digit reset code, set a new password, and sign in."""
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("website"):
        return jsonify({"status": "error", "message": "Invalid request"}), 400

    ip = _get_client_ip()
    ok_email, clean_email_or_err = validate_email_address(payload.get("email"))
    clean_email = clean_email_or_err if ok_email else str(payload.get("email") or "").strip().lower()

    new_pw = payload.get("password") or payload.get("newPassword") or ""
    try:
        ok, msg, user = auth_store.reset_password_with_code(
            payload.get("email"),
            payload.get("code"),
            new_pw,
            ip=ip,
        )
    except AuthRateLimitError as rl_err:
        return _rate_limit_response(ip, "RESET_VERIFY_RATE_LIMITED", rl_err)
    if not ok or not user:
        _audit_log(
            "AUTH",
            f"PASSWORD_RESET_FAILED | ip={sanitize_audit_value(ip, 64)} | email={sanitize_audit_value(clean_email)} | reason={sanitize_audit_value(msg)}",
        )
        return jsonify({"status": "error", "message": msg}), 400

    _establish_user_session(user)
    _audit_log(
        "AUTH",
        f"PASSWORD_RESET | ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(user['email'])} | id={user['id']}",
    )
    return jsonify({
        "status": "ok",
        "authenticated": True,
        "user": user,
        "message": msg,
    })


@aerofuel_bp.route("/api/account/profile", methods=["GET"])
def api_account_profile():
    """Return signed-in pilot profile details plus reported & confirmed airport history."""
    user = _get_current_user()
    if not user:
        return jsonify({"status": "error", "auth_required": True, "message": "Please sign in first."}), 401
    activity = auth_store.get_user_activity(user["id"], limit=60)
    return jsonify({
        "status": "ok",
        "user": user,
        "activity": activity,
    })


@aerofuel_bp.route("/api/account/preferences", methods=["GET", "PUT", "PATCH", "POST"])
def api_account_preferences():
    """Read or save profile preferences (priority fuel, home airport, discounts, runway/service/map/aircraft defaults)."""
    user = _get_current_user()
    if not user:
        return jsonify({"status": "error", "auth_required": True, "message": "Please sign in first."}), 401

    if request.method == "GET":
        resp = jsonify({
            "status": "ok",
            "preferences": user.get("preferences") or {},
            "user": user,
        })
        resp.headers["Cache-Control"] = "no-store, private"
        return resp

    if not user.get("is_admin") and not _has_machine_admin_auth():
        allowed, retry_after = _check_prefs_rate_limit(user["id"])
        if not allowed:
            resp = jsonify({
                "status": "error",
                "rate_limited": True,
                "retry_after": retry_after,
                "message": f"Preferences update rate limit reached. Try again in {retry_after}s.",
            })
            resp.status_code = 429
            resp.headers["Retry-After"] = str(retry_after)
            return resp

    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err

    prefs_updates = dict(payload)
    # Canonicalize home_airport against our US airport catalog (including private airparks) when provided
    for home_key in ("home_airport", "homeAirport"):
        if home_key in prefs_updates:
            raw_home = str(prefs_updates[home_key] or "").strip().upper()
            if raw_home:
                matched_home = find_catalog_airport(raw_home, directory=DATA_DIR, include_private=True)
                if not matched_home:
                    return jsonify({
                        "status": "error",
                        "message": f"Home airport '{raw_home}' was not found in the airport catalog.",
                    }), 400
                prefs_updates["home_airport"] = (matched_home.get("icao") or raw_home).upper()
            else:
                prefs_updates["home_airport"] = ""
            if home_key != "home_airport":
                prefs_updates.pop(home_key, None)

    ip = _get_client_ip()
    ok, msg, updated_user = auth_store.update_user_preferences(
        user["id"],
        ip=ip,
        preferences=prefs_updates,
    )
    if not ok or not updated_user:
        return jsonify({"status": "error", "message": msg}), 400

    saved_prefs = updated_user.get("preferences") or {}
    _audit_log(
        "AUTH",
        f"PREFERENCES_UPDATED | ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(user['email'])} "
        f"| priority_fuel={sanitize_audit_value(updated_user['priority_fuel'], 32)} "
        f"| home={sanitize_audit_value(saved_prefs.get('home_airport') or '-', 16)} "
        f"| svc={sanitize_audit_value(saved_prefs.get('service_type') or 'any', 32)} "
        f"| rwy={sanitize_audit_value(saved_prefs.get('min_runway') or '0', 16)}",
    )
    resp = jsonify({
        "status": "ok",
        "message": msg,
        "preferences": saved_prefs,
        "user": updated_user,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/account/password", methods=["POST"])
def api_account_password():
    """Change password for the currently signed-in pilot."""
    user = _get_current_user()
    if not user:
        return jsonify({"status": "error", "auth_required": True, "message": "Please sign in first."}), 401

    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    current_pw = payload.get("currentPassword")
    if current_pw is None:
        current_pw = payload.get("current_password", "")
    new_pw = payload.get("newPassword")
    if new_pw is None:
        new_pw = payload.get("new_password", "")

    ip = _get_client_ip()
    try:
        ok, msg = auth_store.change_password(user["id"], current_pw, new_pw, ip=ip)
    except AuthRateLimitError as rl_err:
        return _rate_limit_response(ip, "PASSWORD_CHANGE_RATE_LIMITED", rl_err)
    if not ok:
        status_code = 401 if "incorrect" in msg.lower() else 400
        return jsonify({"status": "error", "message": msg}), status_code

    # Refresh caller's own session_version while revoking all other existing session cookies
    session["session_version"] = auth_store.get_session_version(user["id"])
    _audit_log(
        "AUTH",
        f"PASSWORD_CHANGED | ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(user['email'])} | id={user['id']}",
    )
    fresh_user = auth_store.get_user_by_id(user["id"]) or user
    return jsonify({
        "status": "ok",
        "message": msg,
        "user": fresh_user,
    })


@aerofuel_bp.route("/api/account", methods=["DELETE"])
def api_account_delete():
    """Permanently delete the signed-in pilot's profile and anonymize historical community contributions."""
    user = _get_current_user()
    if not user:
        return jsonify({"status": "error", "auth_required": True, "message": "Please sign in first."}), 401

    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    confirm = payload.get("confirm", "")
    current_pw = payload.get("currentPassword")
    if current_pw is None:
        current_pw = payload.get("current_password", "")

    ip = _get_client_ip()
    try:
        ok, msg, _deleted_email = auth_store.delete_account(
            user["id"],
            confirm_text=confirm,
            current_password=current_pw,
            ip=ip,
        )
    except AuthRateLimitError as rl_err:
        return _rate_limit_response(ip, "ACCOUNT_DELETE_RATE_LIMITED", rl_err)
    if not ok:
        status_code = 401 if "incorrect" in msg.lower() else 400
        return jsonify({"status": "error", "message": msg}), status_code

    _audit_log("AUTH", f"ACCOUNT_DELETED | user_id={user['id']}")
    session.clear()
    return jsonify({
        "status": "ok",
        "authenticated": False,
        "message": msg,
    })


@aerofuel_bp.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    """Clear current pilot session cookie and invalidate existing sessions server-side."""
    user = _get_current_user()
    ip = _get_client_ip()
    if user:
        auth_store.bump_session_version(user["id"])
        auth_store.record_event("LOGOUT", email=user["email"], user_id=user["id"], ip=ip, detail="manual_logout")
        _audit_log(
            "AUTH",
            f"LOGOUT | ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(user['email'])}",
        )
    session.clear()
    return jsonify({
        "status": "ok",
        "authenticated": False,
    })


def _count_cached_airports() -> int:
    try:
        return airnav.count_cached_airports()
    except Exception:
        return 0


@aerofuel_bp.route("/")
def index():
    """Renders the AvGas Map interactive radar dashboard."""
    return render_template("index.html", turnstile_site_key=get_turnstile_site_key())


@aerofuel_bp.route("/robots.txt", methods=["GET"])
def robots_txt():
    """Disallow search engines from internal endpoints and block aggressive AI/SEO scrapers."""
    body = (
        "# AvGas Map robots policy\n"
        "User-agent: GPTBot\n"
        "User-agent: ChatGPT-User\n"
        "User-agent: CCBot\n"
        "User-agent: ClaudeBot\n"
        "User-agent: anthropic-ai\n"
        "User-agent: Bytespider\n"
        "User-agent: Amazonbot\n"
        "User-agent: PerplexityBot\n"
        "User-agent: Google-Extended\n"
        "User-agent: Meta-ExternalAgent\n"
        "User-agent: Applebot-Extended\n"
        "User-agent: PetalBot\n"
        "User-agent: SemrushBot\n"
        "User-agent: AhrefsBot\n"
        "User-agent: MJ12bot\n"
        "User-agent: DotBot\n"
        "Disallow: /\n\n"
        "User-agent: *\n"
        "Disallow: /api/\n"
        "Allow: /\n\n"
        "Sitemap: https://avgas-map.com/sitemap.xml\n"
    )
    resp = Response(body, mimetype="text/plain; charset=utf-8")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@aerofuel_bp.route("/sitemap.xml", methods=["GET"])
def sitemap_xml():
    """Serve XML sitemap listing the canonical public landing page."""
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        "    <loc>https://avgas-map.com/</loc>\n"
        "    <changefreq>daily</changefreq>\n"
        "    <priority>1.0</priority>\n"
        "  </url>\n"
        "</urlset>\n"
    )
    resp = Response(body, mimetype="application/xml; charset=utf-8")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


def _resolve_fx_db_path() -> str:
    if DATA_DIR != _INITIAL_DATA_DIR:
        return get_default_db_path(DATA_DIR)
    return DB_PATH


def _is_testing_env() -> bool:
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return True
    try:
        return bool(current_app.testing)
    except RuntimeError:
        return False


def _convert_submitted_fuel_price(
    raw_price,
    raw_currency=None,
    raw_unit=None,
    *,
    allow_network: bool = False,
):
    """Validate and convert an incoming fuel price (USD/gal or CAD/L) to canonical USD/gal."""
    norm_currency, norm_unit = normalize_currency_and_unit(raw_currency, raw_unit)
    if isinstance(raw_price, bool):
        raise ValueError("Price must be a valid dollar amount.")
    try:
        num = float(raw_price)
    except (TypeError, ValueError):
        raise ValueError("Price must be a valid dollar amount.")
    if not math.isfinite(num):
        raise ValueError("Price must be a valid dollar amount.")

    if norm_currency == "CAD" and norm_unit == "L":
        native_price = round(num, 3)
        if not (PILOT_REPORT_MIN_PRICE_CAD_L <= native_price <= PILOT_REPORT_MAX_PRICE_CAD_L):
            raise ValueError(
                f"Fuel price must be between CA${PILOT_REPORT_MIN_PRICE_CAD_L:.2f} and CA${PILOT_REPORT_MAX_PRICE_CAD_L:.2f}/L."
            )
        fx_snap = get_fx_snapshot(_resolve_fx_db_path(), allow_network=allow_network)
        usd_cad = float(fx_snap.get("usd_cad") or DEFAULT_USD_CAD_RATE)
        usd_gal = round(float(cad_per_litre_to_usd_per_gal(native_price, usd_cad)), 2)
        if not (PILOT_REPORT_MIN_PRICE <= usd_gal <= PILOT_REPORT_MAX_PRICE):
            raise ValueError(
                f"Converted fuel price (${usd_gal:.2f}/gal) must be between ${PILOT_REPORT_MIN_PRICE:.2f} and ${PILOT_REPORT_MAX_PRICE:.2f}/gal."
            )
        return usd_gal, native_price, "CAD", "L", round(usd_cad, 4)

    usd_gal = round(num, 2)
    if not (PILOT_REPORT_MIN_PRICE <= usd_gal <= PILOT_REPORT_MAX_PRICE):
        raise ValueError(
            f"Fuel price must be between ${PILOT_REPORT_MIN_PRICE:.2f} and ${PILOT_REPORT_MAX_PRICE:.2f}/gal."
        )
    return usd_gal, usd_gal, "USD", "gal", None


@aerofuel_bp.route("/api/fx", methods=["GET"])
def api_fx():
    """Return active USD/CAD exchange rate snapshot and conversion constants."""
    allow_net = not _is_testing_env()
    snap = get_fx_snapshot(_resolve_fx_db_path(), allow_network=allow_net)
    resp = jsonify({"status": "ok", **snap})
    resp.headers["Cache-Control"] = "public, max-age=3600"
    return resp


@aerofuel_bp.route("/api/health", methods=["GET"])
def api_health():
    """Service health check endpoint for Docker, reverse proxy, and n890gf-home."""
    has_cf_header = bool((request.headers.get("CF-Connecting-IP") or "").strip())
    client_ip = _get_client_ip()
    is_internal = (not has_cf_header) and (_is_loopback_client(client_ip) or _is_trusted_proxy(client_ip))
    if is_internal or _is_admin_request():
        catalog = load_catalog(directory=DATA_DIR) or {}
        payload = {
            "status": "ok",
            "service": "AvGas Map",
            "version": current_app.config.get("APP_VERSION", "2.6.0"),
            "total_airports": len(catalog.get("airports", [])),
            "cached_airports": _count_cached_airports(),
        }
    else:
        payload = {"status": "ok"}
    resp = jsonify(payload)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@aerofuel_bp.route("/api/feedback", methods=["POST"])
def api_submit_feedback():
    """Accept pilot bug reports, feature ideas, or airport data feedback."""
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err

    # Silent honeypot trap for automated form bots
    if str(payload.get("website") or "").strip():
        return jsonify({"status": "ok", "message": "Thank you for your feedback!"}), 200

    client_ip = _get_client_ip()
    ok_ts, ts_reason, ts_err = require_turnstile_for_request_with_reason(payload, "feedback", remote_ip=client_ip)
    if not ok_ts:
        _audit_log(
            "FEEDBACK",
            f"TURNSTILE_FAILED | ip={sanitize_audit_value(client_ip, 64)} | reason={sanitize_audit_value(ts_reason)}",
        )
        return ts_err

    current_user = _get_current_user()
    user_id = current_user.get("id") if current_user else None
    contact_email = str(payload.get("contact_email") or "").strip()
    if not contact_email and current_user:
        contact_email = str(current_user.get("email") or "").strip()

    try:
        entry = feedback_store.submit_feedback(
            category=str(payload.get("category") or "general"),
            message=str(payload.get("message") or ""),
            contact_email=contact_email,
            airport_icao=str(payload.get("airport_icao") or ""),
            page_context=str(payload.get("page_context") or ""),
            user_id=user_id,
            ip=client_ip,
        )
    except FeedbackValidationError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    except FeedbackRateLimitError as exc:
        resp = jsonify({"status": "error", "message": str(exc), "retry_after": exc.retry_after})
        resp.headers["Retry-After"] = str(exc.retry_after)
        return resp, 429

    feedback_store.notify_async(entry)
    _audit_log(
        "FEEDBACK",
        f"id={entry['id']} | ip={sanitize_audit_value(client_ip, 64)} | cat={sanitize_audit_value(entry['category'], 40)} "
        f"| icao={sanitize_audit_value(entry['airport_icao'] or '-', 16)} | from={sanitize_audit_value(entry['contact_email'] or 'anon')}",
    )
    return jsonify({
        "status": "ok",
        "id": entry["id"],
        "message": "Thanks! Your feedback has been received.",
    }), 201


@aerofuel_bp.route("/api/airports", methods=["GET"])
def api_airports():
    """Streams pre-compressed compact JSON summary of all US public airports with ETag/304 support."""
    allow_stale = (
        not current_app.testing
        and not os.environ.get("PYTEST_CURRENT_TEST")
    )
    raw_bytes, gzip_bytes, etag = get_summary_catalog_bundle(
        directory=DATA_DIR,
        force_reload=False,
        allow_stale=allow_stale,
    )
    include_private_fueled = _parse_bool_param(
        request.args.get("include_private_fueled"), default=False
    )
    if include_private_fueled:
        payload_obj = json.loads(raw_bytes.decode("utf-8"))
        payload_obj["private_fueled_airports"] = get_private_fueled_airports(directory=DATA_DIR)
        raw_bytes = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
        etag = f'"{hashlib.sha256(raw_bytes).hexdigest()[:16]}"'
        gzip_bytes = None

    cache_ctrl = "public, max-age=60, stale-while-revalidate=300"

    inm = request.headers.get("If-None-Match", "")
    if inm:
        candidates = [part.strip() for part in inm.split(",") if part.strip()]
        weak_etag = f"W/{etag}"
        if "*" in candidates or etag in candidates or weak_etag in candidates:
            resp_304 = Response(status=304)
            resp_304.headers["ETag"] = etag
            resp_304.headers["Cache-Control"] = cache_ctrl
            resp_304.headers["Vary"] = "Accept-Encoding"
            return resp_304

    accept_enc = request.headers.get("Accept-Encoding", "").lower()
    if "gzip" in accept_enc:
        if gzip_bytes is None:
            gzip_bytes = gzip.compress(raw_bytes, compresslevel=6)
        resp = Response(gzip_bytes, mimetype="application/json; charset=utf-8")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(gzip_bytes))
    else:
        resp = Response(raw_bytes, mimetype="application/json; charset=utf-8")

    resp.headers["ETag"] = etag
    resp.headers["Vary"] = "Accept-Encoding"
    resp.headers["Cache-Control"] = cache_ctrl
    return resp


@aerofuel_bp.route("/api/airports/private-fueled", methods=["GET"])
def api_private_airports_fueled():
    """Return compact gzipped/ETag-cached list of private airports that currently have fuel prices or reports."""
    rl_resp = _enforce_detail_rate_limit()
    if rl_resp is not None:
        return rl_resp

    airports = get_private_fueled_airports(directory=DATA_DIR)
    payload_obj = {
        "status": "ok",
        "count": len(airports),
        "private_fueled_airports": airports,
    }
    raw_bytes = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
    etag = f'"privfuel-{hashlib.sha256(raw_bytes).hexdigest()[:16]}"'
    cache_ctrl = "public, max-age=60, stale-while-revalidate=300"

    if_none_match = (request.headers.get("If-None-Match") or "").strip()
    if if_none_match and (if_none_match == etag or if_none_match == f"W/{etag}"):
        resp = Response(status=304)
        resp.headers["ETag"] = etag
        resp.headers["Vary"] = "Accept-Encoding"
        resp.headers["Cache-Control"] = cache_ctrl
        return resp

    accept_enc = (request.headers.get("Accept-Encoding") or "").lower()
    if "gzip" in accept_enc:
        gz_bytes = gzip.compress(raw_bytes, compresslevel=5)
        resp = Response(gz_bytes, mimetype="application/json; charset=utf-8")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(gz_bytes))
    else:
        resp = Response(raw_bytes, mimetype="application/json; charset=utf-8")
    resp.headers["ETag"] = etag
    resp.headers["Vary"] = "Accept-Encoding"
    resp.headers["Cache-Control"] = cache_ctrl
    return resp


@aerofuel_bp.route("/api/airports/private-index", methods=["GET"])
def api_private_airports_index():
    """Return compact gzipped/ETag-cached index of operational US private airports for map dots."""
    rl_resp = _enforce_detail_rate_limit()
    if rl_resp is not None:
        return rl_resp

    rows = get_private_map_index(directory=DATA_DIR)
    payload_obj = {
        "status": "ok",
        "count": len(rows),
        "airports": rows,
    }
    raw_bytes = json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")
    etag = f'"prividx-{hashlib.sha256(raw_bytes).hexdigest()[:16]}"'
    cache_ctrl = "public, max-age=3600, stale-while-revalidate=600"

    if_none_match = (request.headers.get("If-None-Match") or "").strip()
    if if_none_match and (if_none_match == etag or if_none_match == f"W/{etag}"):
        resp = Response(status=304)
        resp.headers["ETag"] = etag
        resp.headers["Vary"] = "Accept-Encoding"
        resp.headers["Cache-Control"] = cache_ctrl
        return resp

    accept_enc = (request.headers.get("Accept-Encoding") or "").lower()
    if "gzip" in accept_enc:
        gz_bytes = gzip.compress(raw_bytes, compresslevel=5)
        resp = Response(gz_bytes, mimetype="application/json; charset=utf-8")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(gz_bytes))
    else:
        resp = Response(raw_bytes, mimetype="application/json; charset=utf-8")
    resp.headers["ETag"] = etag
    resp.headers["Vary"] = "Accept-Encoding"
    resp.headers["Cache-Control"] = cache_ctrl
    return resp


@aerofuel_bp.route("/api/airports/search", methods=["GET"])
def api_search_airports():
    """Search public and (optionally) private US airports by code, name, or city."""
    rl_resp = _enforce_detail_rate_limit()
    if rl_resp is not None:
        return rl_resp

    raw_q = (request.args.get("q") or "").strip()
    cache_ctrl = "public, max-age=60, stale-while-revalidate=30"
    if not raw_q:
        resp = jsonify({"status": "ok", "query": "", "results": []})
        resp.headers["Cache-Control"] = cache_ctrl
        return resp

    q = raw_q[:60]
    include_private = _parse_bool_param(request.args.get("include_private"), default=True)
    limit = _parse_opt_int_param(request.args.get("limit"), 1, 50, default=20)
    results = search_airports(
        q,
        include_private=include_private,
        limit=limit,
        directory=DATA_DIR,
    )
    results = [
        {**r, "country": (r.get("country") or "US")} if isinstance(r, dict) else r
        for r in results
    ]
    resp = jsonify({
        "status": "ok",
        "query": q,
        "results": results,
    })
    resp.headers["Cache-Control"] = cache_ctrl
    return resp


@aerofuel_bp.route("/api/admin/airports/reload", methods=["POST"])
def api_admin_reload_airports():
    """Admin-only POST endpoint to force-reload the airport catalog and summary bundle."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    catalog = load_catalog(directory=DATA_DIR, force_reload=True) or {}
    _raw_bytes, _gzip_bytes, etag = get_summary_catalog_bundle(
        directory=DATA_DIR,
        force_reload=True,
        allow_stale=False,
    )
    total = len(catalog.get("airports", []))
    _audit_log(
        "ADMIN",
        f"CATALOG_RELOAD | ip={sanitize_audit_value(_get_client_ip(), 64)} | total_airports={total}",
    )
    resp = jsonify({
        "status": "ok",
        "reloaded": True,
        "total_airports": total,
        "etag": etag,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/airport/<target_code>", methods=["GET"])
def api_single_airport(target_code):
    """Returns detailed airport metadata and cached FBO fuel details for a single airport."""
    rl_resp = _enforce_detail_rate_limit()
    if rl_resp is not None:
        return rl_resp

    clean_code = target_code.strip().upper()
    matched = find_catalog_airport(clean_code, directory=DATA_DIR, include_private=True)

    if matched:
        matched = dict(matched)
        apt_country = (matched.get("country") or "US").strip().upper() or "US"
        matched["country"] = apt_country
        current_user = _get_current_user()
        is_adm_viewer = _is_admin_request()
        viewer_uid = current_user["id"] if current_user else None
        viewer_email = current_user["email"] if current_user else ""
        pending_reports = pilot_reports.get_quarantined_reports_for_icao(
            matched["icao"],
            viewer_user_id=viewer_uid,
            viewer_email=viewer_email,
            include_reporter_email=is_adm_viewer,
        )
        my_quarantined = [r for r in pending_reports if r.get("is_mine")] if current_user else []
        if apt_country == "CA":
            ca_resolved = get_airport_details(
                matched["icao"],
                directory=DATA_DIR,
                include_private=True,
                personal_quarantined=my_quarantined,
            )
            if ca_resolved:
                matched = ca_resolved
        else:
            cached_fuel = airnav.get_from_cache(matched["icao"], allow_expired=True)
            if matched.get("is_private") and not cached_fuel and matched.get("best_price") is None:
                try:
                    cache_warmer.enqueue_demand(matched["icao"])
                except Exception:
                    pass
            if cached_fuel and cached_fuel.get("fbos"):
                matched = {
                    **matched,
                    "fbos": cached_fuel["fbos"],
                    "best_price": cached_fuel.get("best_price", matched.get("best_price")),
                    "primary_fuel": cached_fuel.get("primary_fuel", matched.get("primary_fuel")),
                    "fuels_available": cached_fuel.get("fuels_available", matched.get("fuels_available")),
                    "fetched_at": cached_fuel.get("fetched_at", matched.get("fetched_at")),
                    "last_updated": cached_fuel.get("last_updated", matched.get("last_updated")),
                }
            if matched.get("fbos"):
                matched = {
                    **matched,
                    "fbos": merge_public_fbo_contacts(matched["icao"], matched["fbos"], directory=DATA_DIR),
                }
            if matched.get("source"):
                matched = {**matched, "source": sanitize_public_source(matched["source"])}
            rep_list = pilot_reports.get_active_reports_for_icao(matched["icao"])
            if rep_list or my_quarantined:
                matched = merge_pilot_reports_into_airport(
                    matched,
                    rep_list,
                    personal_quarantined=my_quarantined,
                )
            conf_summary = price_intel.get_confirmation_summary(matched["icao"])
            apply_confirmation_fields_to_airport(matched, conf_summary)
            if "fetched_at" in matched:
                matched["fetched_at"] = coarsen_public_timestamp(matched["fetched_at"])
        comments_map = fbo_comments.get_comments_for_icao(
            matched["icao"],
            viewer_user_id=viewer_uid,
            viewer_is_admin=is_adm_viewer,
        )
        resp = jsonify({
            "status": "ok",
            "airport": matched,
            "pending_reports": pending_reports,
            "fbo_comments": comments_map,
        })
        if my_quarantined or pending_reports or current_user or is_adm_viewer:
            resp.headers["Cache-Control"] = "private, no-store"
        else:
            resp.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=30"
        return resp
    return jsonify({"status": "error", "message": f"Airport '{clean_code}' not found in catalog"}), 404


@aerofuel_bp.route("/api/airports/<target_code>/reports", methods=["GET"])
def api_get_pilot_reports(target_code):
    """Return active pilot-submitted fuel price reports for an airport."""
    clean_code = target_code.strip().upper()
    matched = find_catalog_airport(clean_code, directory=DATA_DIR, include_private=True)
    if not matched:
        return jsonify({"status": "error", "message": f"Airport '{clean_code}' not found in catalog"}), 404
    canon = matched["icao"]
    reports = pilot_reports.get_active_reports_for_icao(canon)
    return jsonify({"status": "ok", "icao": canon, "reports": reports})


@aerofuel_bp.route("/api/airports/<target_code>/report-price", methods=["POST"])
def api_submit_pilot_report(target_code):
    """Accept a crowdsourced pilot fuel price report from a verified signed-in pilot."""
    clean_code = target_code.strip().upper()
    matched = find_catalog_airport(clean_code, directory=DATA_DIR, include_private=True)
    if not matched:
        return jsonify({"status": "error", "message": f"Airport '{clean_code}' not found in catalog"}), 404

    ip = _get_client_ip()
    current_user = _get_current_user()
    is_admin = _is_admin_request()
    if not current_user and not is_admin:
        auth_store.record_event(
            "PRICE_UPDATE_DENIED",
            email="",
            ip=ip,
            detail=f"icao={clean_code}",
        )
        _audit_log(
            "AUTH",
            f"PRICE_UPDATE_DENIED | ip={sanitize_audit_value(ip, 64)} | icao={sanitize_audit_value(clean_code, 16)}",
        )
        return jsonify({
            "status": "error",
            "auth_required": True,
            "message": "Please sign in with a verified email to update fuel prices.",
        }), 401

    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("website"):
        return jsonify({"status": "error", "message": "Invalid submission"}), 400

    canon = matched["icao"]
    actor_email = current_user["email"] if current_user else "admin"
    actor_user_id = current_user["id"] if current_user else None

    # Evaluate existing non-pilot AirNav/feed baseline to decide immediate publish vs quarantine
    baseline_apt = dict(matched)
    cached_feed = airnav.get_from_cache(canon, allow_expired=True)
    if cached_feed and cached_feed.get("fbos"):
        baseline_apt = {
            **baseline_apt,
            "fbos": cached_feed["fbos"],
            "last_updated": cached_feed.get("last_updated", baseline_apt.get("last_updated")),
            "fetched_at": cached_feed.get("fetched_at", baseline_apt.get("fetched_at")),
        }
    baseline_apt = sanitize_public_airport_dict(baseline_apt, icao=canon, directory=DATA_DIR)
    baseline = evaluate_airnav_baseline(
        baseline_apt,
        payload.get("fuel_type", ""),
        payload.get("service_type", "Self-Serve"),
    )
    has_known_fuel = bool(
        (cached_feed and cached_feed.get("fbos"))
        or matched.get("has_pilot_reports")
        or (matched.get("fbos") and not matched.get("no_fuel_reported"))
    )
    airport_is_no_fuel = (not has_known_fuel) and (
        bool(matched.get("no_fuel_reported")) or not bool(matched.get("faa_reports_fuel"))
    )

    apt_country = (matched.get("country") or "US").strip().upper() or "US"
    submitted_fbo_name = str(payload.get("fbo_name") or "").strip()
    has_known_fbos = bool(
        (cached_feed and cached_feed.get("fbos"))
        or matched.get("fbos")
    )
    if not submitted_fbo_name and not has_known_fbos:
        if matched.get("is_private"):
            submitted_fbo_name = "Airpark / Self-Serve"
        elif apt_country == "CA":
            submitted_fbo_name = "Local Fuel / Self-Serve"

    raw_currency = payload.get("currency")
    if raw_currency is None:
        raw_currency = payload.get("native_currency")
    raw_unit = payload.get("unit")
    if raw_unit is None:
        raw_unit = payload.get("native_unit")

    try:
        usd_price, native_price_val, norm_currency, norm_unit, fx_rate_val = _convert_submitted_fuel_price(
            payload.get("price"),
            raw_currency,
            raw_unit,
            allow_network=not _is_testing_env(),
        )
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400

    try:
        report = pilot_reports.submit_report(
            icao=canon,
            fuel_type=payload.get("fuel_type", ""),
            service_type=payload.get("service_type", "Self-Serve"),
            price=usd_price,
            fbo_name=submitted_fbo_name,
            notes=payload.get("notes", ""),
            ip=ip,
            is_admin=is_admin,
            user_id=actor_user_id,
            reporter_email=actor_email,
            baseline=baseline,
            airport_no_fuel=airport_is_no_fuel,
            native_price=native_price_val,
            native_currency=norm_currency,
            native_unit=norm_unit,
            fx_usd_cad=fx_rate_val,
            country=apt_country,
            is_private=bool(matched.get("is_private")),
        )
    except PilotReportRateLimitError as rl_err:
        resp = jsonify({
            "status": "error",
            "rate_limited": True,
            "retry_after": rl_err.retry_after,
            "message": str(rl_err),
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(rl_err.retry_after)
        return resp
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400

    is_quarantined = report.get("status") == "quarantined"
    promoted_by_consensus = bool(report.get("promoted_by_consensus"))
    if current_user:
        auth_store.increment_report_count(current_user["id"], ip=ip)

    event_name = "PRICE_REPORTED_QUARANTINED" if is_quarantined else (
        "PRICE_PROMOTED_CONSENSUS" if promoted_by_consensus else "PRICE_REPORTED"
    )
    auth_store.record_event(
        event_name,
        email=actor_email,
        user_id=actor_user_id,
        ip=ip,
        detail=f"{canon} {report['fuel_type']} {report['service_type']} ${report['price']:.2f} ({report['fbo_name']}) status={report['status']}",
    )
    _audit_log(
        "PRICE_UPDATE",
        f"ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(actor_email)} | icao={sanitize_audit_value(canon, 16)} "
        f"| {sanitize_audit_value(report['fuel_type'], 24)} {sanitize_audit_value(report['service_type'], 24)} ${report['price']:.2f} "
        f"| status={sanitize_audit_value(report['status'], 24)} | fbo={sanitize_audit_value(report['fbo_name'], 100)}",
    )

    pending_reports = pilot_reports.get_quarantined_reports_for_icao(
        canon,
        viewer_user_id=actor_user_id,
        viewer_email=actor_email if current_user else "",
    )

    if not is_quarantined:
        try:
            price_intel.record_point(
                icao=canon,
                fuel_type=report["fuel_type"],
                service_type=report["service_type"],
                price=report["price"],
                source="pilot",
            )
        except Exception:
            pass
        updated_apt = apply_pilot_reports_to_catalog(canon, directory=DATA_DIR)
        if not updated_apt:
            active_reps = pilot_reports.get_active_reports_for_icao(canon)
            updated_apt = merge_pilot_reports_into_airport(
                sanitize_public_airport_dict(baseline_apt, icao=canon, directory=DATA_DIR),
                active_reps,
            )
            conf_summary = price_intel.get_confirmation_summary(canon)
            apply_confirmation_fields_to_airport(updated_apt, conf_summary)
            if "fetched_at" in updated_apt:
                updated_apt["fetched_at"] = coarsen_public_timestamp(updated_apt["fetched_at"])
        if apt_country != "CA" and (matched.get("no_fuel_reported") or not matched.get("faa_reports_fuel")):
            try:
                cache_warmer.enqueue_demand(canon)
            except Exception:
                pass
        msg = (
            f"Consensus reached! ${report['price']:.2f}/gal for {canon} is now live for everyone."
            if promoted_by_consensus
            else f"Reported ${report['price']:.2f}/gal for {canon}."
        )
        return jsonify({
            "status": "ok",
            "quarantined": False,
            "promoted_by_consensus": promoted_by_consensus,
            "message": msg,
            "report": report,
            "airport": updated_apt,
            "pending_reports": pending_reports,
        }), 201

    # Quarantined: do NOT alter public catalog, price_history, or demand queue; return personalized view for reporter
    my_quarantined = [r for r in pending_reports if r.get("is_mine")] or [report]
    active_reps = pilot_reports.get_active_reports_for_icao(canon)
    viewer_apt = merge_pilot_reports_into_airport(
        baseline_apt,
        active_reps,
        personal_quarantined=my_quarantined,
    )
    conf_summary = price_intel.get_confirmation_summary(canon)
    apply_confirmation_fields_to_airport(viewer_apt, conf_summary)
    if "fetched_at" in viewer_apt:
        viewer_apt["fetched_at"] = coarsen_public_timestamp(viewer_apt["fetched_at"])
    return jsonify({
        "status": "ok",
        "quarantined": True,
        "promoted_by_consensus": False,
        "message": report.get("quarantine_reason") or "Saved for your view — awaiting confirmation by another pilot or a feed update.",
        "report": report,
        "airport": viewer_apt,
        "pending_reports": pending_reports,
    }), 201


@aerofuel_bp.route("/api/airports/<target_code>/quarantined-reports/<int:report_id>/confirm", methods=["POST"])
def api_confirm_quarantined_report(target_code, report_id):
    """Allow another verified pilot (or admin) to confirm a quarantined price report and promote it live."""
    clean_code = target_code.strip().upper()
    matched = find_catalog_airport(clean_code, directory=DATA_DIR, include_private=True)
    if not matched:
        return jsonify({"status": "error", "message": f"Airport '{clean_code}' not found in catalog"}), 404

    ip = _get_client_ip()
    current_user = _get_current_user()
    is_admin = _is_admin_request()
    if not current_user and not is_admin:
        return jsonify({
            "status": "error",
            "auth_required": True,
            "message": "Please sign in with a verified email to confirm a pending price update.",
        }), 401

    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("website") or payload.get("_hp"):
        return jsonify({"status": "error", "message": "Invalid submission"}), 400

    canon = matched["icao"]
    apt_country = (matched.get("country") or "US").strip().upper() or "US"
    actor_email = current_user["email"] if current_user else "admin"
    actor_user_id = current_user["id"] if current_user else None

    try:
        report, promoted = pilot_reports.corroborate_report(
            report_id=report_id,
            confirmer_user_id=actor_user_id,
            confirmer_email=actor_email,
            ip=ip,
            is_admin=is_admin,
            expected_icao=canon,
        )
    except PilotReportRateLimitError as rl_err:
        resp = jsonify({
            "status": "error",
            "rate_limited": True,
            "retry_after": rl_err.retry_after,
            "message": str(rl_err),
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(rl_err.retry_after)
        return resp
    except LookupError as lk_err:
        return jsonify({"status": "error", "message": str(lk_err)}), 404
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400

    if report["icao"] != canon:
        return jsonify({"status": "error", "message": "Report does not belong to this airport."}), 400

    auth_store.record_event(
        "QUARANTINE_PROMOTED" if promoted else "QUARANTINE_CORROBORATED",
        email=actor_email,
        user_id=actor_user_id,
        ip=ip,
        detail=f"report_id={report_id} {canon} {report['fuel_type']} ${report['price']:.2f} promoted={promoted}",
    )
    _audit_log(
        "PRICE_CONFIRM",
        f"ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(actor_email)} | icao={sanitize_audit_value(canon, 16)} | quarantined_id={report_id} | promoted={promoted}",
    )

    updated_apt = sanitize_public_airport_dict(matched, icao=canon, directory=DATA_DIR)
    if promoted:
        try:
            price_intel.record_point(
                icao=canon,
                fuel_type=report["fuel_type"],
                service_type=report["service_type"],
                price=report["price"],
                source="pilot",
            )
        except Exception:
            pass
        catalog_updated = apply_pilot_reports_to_catalog(canon, directory=DATA_DIR)
        if catalog_updated:
            updated_apt = catalog_updated
        else:
            base_for_merge = dict(matched)
            cached_feed = airnav.get_from_cache(canon, allow_expired=True)
            if cached_feed and cached_feed.get("fbos"):
                base_for_merge = _merge_catalog_with_cached(matched, cached_feed)
            base_for_merge = sanitize_public_airport_dict(base_for_merge, icao=canon, directory=DATA_DIR)
            active_reps = pilot_reports.get_active_reports_for_icao(canon)
            updated_apt = merge_pilot_reports_into_airport(base_for_merge, active_reps)
            conf_summary = price_intel.get_confirmation_summary(canon)
            apply_confirmation_fields_to_airport(updated_apt, conf_summary)
            if "fetched_at" in updated_apt:
                updated_apt["fetched_at"] = coarsen_public_timestamp(updated_apt["fetched_at"])
        if apt_country != "CA" and (matched.get("no_fuel_reported") or not matched.get("faa_reports_fuel")):
            try:
                cache_warmer.enqueue_demand(canon)
            except Exception:
                pass

    pending_reports = pilot_reports.get_quarantined_reports_for_icao(
        canon,
        viewer_user_id=actor_user_id,
        viewer_email=actor_email if current_user else "",
    )
    return jsonify({
        "status": "ok",
        "promoted": promoted,
        "report": report,
        "airport": updated_apt,
        "pending_reports": pending_reports,
        "message": (
            f"Confirmed! ${report['price']:.2f}/gal for {canon} is now live for everyone."
            if promoted
            else "Confirmation recorded; awaiting additional confirmation."
        ),
    }), 200


@aerofuel_bp.route("/api/airports/<target_code>/fbo-comments", methods=["GET"])
def api_get_fbo_comments(target_code):
    """Return active pilot comments grouped by normalized FBO key for an airport."""
    clean_code = target_code.strip().upper()
    matched = find_catalog_airport(clean_code, directory=DATA_DIR, include_private=True)
    if not matched:
        return jsonify({"status": "error", "message": f"Airport '{clean_code}' not found in catalog"}), 404
    canon = matched["icao"]
    current_user = _get_current_user()
    is_admin = _is_admin_request()
    grouped = fbo_comments.get_comments_for_icao(
        canon,
        viewer_user_id=current_user["id"] if current_user else None,
        viewer_is_admin=is_admin,
    )
    total = sum(len(v) for v in grouped.values())
    resp = jsonify({
        "status": "ok",
        "icao": canon,
        "comments_by_fbo": grouped,
        "total": total,
    })
    if current_user or is_admin:
        resp.headers["Cache-Control"] = "private, no-store"
    else:
        resp.headers["Cache-Control"] = "public, max-age=30"
    return resp


@aerofuel_bp.route("/api/airports/<target_code>/fbo-comments", methods=["POST"])
def api_post_fbo_comment(target_code):
    """Allow a verified logged-in pilot (or admin) to post a comment for a specific FBO."""
    clean_code = target_code.strip().upper()
    matched = find_catalog_airport(clean_code, directory=DATA_DIR, include_private=True)
    if not matched:
        return jsonify({"status": "error", "message": f"Airport '{clean_code}' not found in catalog"}), 404

    ip = _get_client_ip()
    current_user = _get_current_user()
    is_admin = _is_admin_request()
    if not current_user and not is_admin:
        return jsonify({
            "status": "error",
            "auth_required": True,
            "message": "Please sign in with a verified email to post an FBO comment.",
        }), 401

    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("website"):
        return jsonify({"status": "error", "message": "Invalid submission"}), 400

    canon = matched["icao"]
    actor_email = current_user["email"] if current_user else "admin"
    actor_uid = current_user["id"] if current_user else None

    known_fbo_names: list[str] = []
    for fbo in matched.get("fbos") or []:
        if isinstance(fbo, dict) and fbo.get("name"):
            known_fbo_names.append(str(fbo["name"]))
    cached_fuel = airnav.get_from_cache(canon, allow_expired=True)
    if cached_fuel and cached_fuel.get("fbos"):
        for fbo in cached_fuel["fbos"]:
            if isinstance(fbo, dict) and fbo.get("name"):
                known_fbo_names.append(str(fbo["name"]))
    try:
        dir_res = fbo_directory.list_fbos(icao=canon, limit=100)
        for fbo in dir_res.get("fbos") or []:
            if isinstance(fbo, dict) and fbo.get("name"):
                known_fbo_names.append(str(fbo["name"]))
    except Exception:
        pass
    try:
        for rep in pilot_reports.get_active_reports_for_icao(canon) or []:
            if isinstance(rep, dict) and rep.get("fbo_name"):
                known_fbo_names.append(str(rep["fbo_name"]))
    except Exception:
        pass

    try:
        created = fbo_comments.add_comment(
            icao=canon,
            fbo_name=payload.get("fbo_name", ""),
            comment=payload.get("comment", ""),
            user_id=actor_uid,
            user_email=actor_email,
            ip=ip,
            is_admin=is_admin,
            allowed_fbo_names=(known_fbo_names if known_fbo_names else None),
        )
    except FBOCommentRateLimitError as rl_err:
        resp = jsonify({
            "status": "error",
            "rate_limited": True,
            "retry_after": rl_err.retry_after,
            "message": str(rl_err),
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(rl_err.retry_after)
        return resp
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400

    auth_store.record_event(
        "FBO_COMMENT_ADDED",
        email=actor_email,
        user_id=actor_uid,
        ip=ip,
        detail=f"{canon} | {sanitize_audit_value(created['fbo_name'], 100)} | id={created['id']}",
    )
    _audit_log(
        "FBO_COMMENT",
        f"ADD | ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(actor_email)} | icao={sanitize_audit_value(canon, 16)} | fbo={sanitize_audit_value(created['fbo_name'], 100)} | id={created['id']}",
    )
    grouped = fbo_comments.get_comments_for_icao(
        canon,
        viewer_user_id=actor_uid,
        viewer_is_admin=is_admin,
    )
    return jsonify({
        "status": "ok",
        "comment": created,
        "comments_by_fbo": grouped,
        "total": sum(len(v) for v in grouped.values()),
    }), 201


@aerofuel_bp.route("/api/airports/<target_code>/fbo-comments/<int:comment_id>", methods=["DELETE"])
def api_delete_fbo_comment(target_code, comment_id: int):
    """Allow the comment author or an admin to delete an FBO comment."""
    clean_code = target_code.strip().upper()
    matched = find_catalog_airport(clean_code, directory=DATA_DIR, include_private=True)
    if not matched:
        return jsonify({"status": "error", "message": f"Airport '{clean_code}' not found in catalog"}), 404

    ip = _get_client_ip()
    current_user = _get_current_user()
    is_admin = _is_admin_request()
    if not current_user and not is_admin:
        return jsonify({
            "status": "error",
            "auth_required": True,
            "message": "Please sign in to delete an FBO comment.",
        }), 401

    canon = matched["icao"]
    actor_email = current_user["email"] if current_user else "admin"
    actor_uid = current_user["id"] if current_user else None
    try:
        removed = fbo_comments.delete_comment(
            comment_id,
            icao=canon,
            actor_user_id=actor_uid,
            is_admin=is_admin,
        )
    except LookupError as not_found:
        return jsonify({"status": "error", "message": str(not_found)}), 404
    except PermissionError as perm_err:
        return jsonify({"status": "error", "message": str(perm_err)}), 403

    _audit_log(
        "FBO_COMMENT",
        f"DELETE | ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(actor_email)} | icao={sanitize_audit_value(canon, 16)} | id={comment_id}",
    )
    grouped = fbo_comments.get_comments_for_icao(
        canon,
        viewer_user_id=actor_uid,
        viewer_is_admin=is_admin,
    )
    return jsonify({
        "status": "ok",
        "removed_id": removed["id"],
        "comments_by_fbo": grouped,
        "total": sum(len(v) for v in grouped.values()),
    }), 200


def _apply_fbo_directory_update(icao: str):
    """Best-effort live catalog refresh after an FBO directory program/brand/suggestion update."""
    canon = str(icao or "").strip().upper()
    if not canon:
        return None
    fn = apply_fbo_directory_update_to_catalog or getattr(_core_mod, "apply_fbo_directory_update_to_catalog", None)
    if callable(fn):
        try:
            return fn(canon, directory=DATA_DIR)
        except Exception:
            current_app.logger.exception("Failed to apply FBO directory update to catalog for %s", canon)
    return None


@aerofuel_bp.route("/api/airports/<target_code>/suggest-fbo", methods=["POST"])
def api_suggest_fbo(target_code):
    """Allow an authenticated, email-verified pilot to suggest an FBO or brand/program update for an airport."""
    current_user = _get_current_user()
    is_admin = _is_admin_request()
    if not current_user and not is_admin:
        resp = jsonify({
            "status": "error",
            "auth_required": True,
            "message": "Please sign in with a verified email to suggest an FBO.",
        })
        resp.status_code = 401
        resp.headers["Cache-Control"] = "no-store, private"
        return resp
    if current_user and not current_user.get("email_verified") and not is_admin:
        resp = jsonify({
            "status": "error",
            "verification_required": True,
            "message": "Please verify your email address before suggesting an FBO.",
        })
        resp.status_code = 403
        resp.headers["Cache-Control"] = "no-store, private"
        return resp

    clean_code = target_code.strip().upper()
    matched = find_catalog_airport(clean_code, directory=DATA_DIR, include_private=True)
    if not matched:
        return jsonify({"status": "error", "message": f"Airport '{clean_code}' not found in catalog"}), 404

    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("_hp"):
        return jsonify({"status": "error", "message": "Invalid submission"}), 400

    canon = matched["icao"]
    ip = _get_client_ip()
    actor_email = current_user["email"] if current_user else "admin"
    actor_uid = current_user["id"] if current_user else None

    try:
        suggestion = fbo_directory.submit_fbo_suggestion(
            icao=canon,
            name=payload.get("name", ""),
            brand=payload.get("brand", ""),
            programs=payload.get("programs"),
            phone=payload.get("phone", ""),
            website=payload.get("website", ""),
            notes=payload.get("notes", ""),
            user_id=actor_uid,
            user_email=actor_email,
            ip=ip,
        )
    except FBOSuggestionRateLimitError as rl_err:
        retry_after = int(getattr(rl_err, "retry_after", 60) or 60)
        resp = jsonify({
            "status": "error",
            "rate_limited": True,
            "retry_after": retry_after,
            "message": str(rl_err),
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry_after)
        resp.headers["Cache-Control"] = "no-store, private"
        return resp
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400
    except RuntimeError as rt_err:
        if hasattr(rt_err, "retry_after"):
            retry_after = int(getattr(rt_err, "retry_after", 60) or 60)
            resp = jsonify({
                "status": "error",
                "rate_limited": True,
                "retry_after": retry_after,
                "message": str(rt_err),
            })
            resp.status_code = 429
            resp.headers["Retry-After"] = str(retry_after)
            resp.headers["Cache-Control"] = "no-store, private"
            return resp
        raise

    _audit_log(
        "FBO_SUGGESTION",
        f"FBO_SUGGESTION_SUBMIT | ip={sanitize_audit_value(ip, 64)} | user={sanitize_audit_value(actor_email)} "
        f"| icao={sanitize_audit_value(canon, 16)} | id={suggestion.get('id')} "
        f"| name={sanitize_audit_value(suggestion.get('name', ''), 100)}",
    )
    resp = jsonify({
        "status": "ok",
        "suggestion": suggestion,
        "message": f"Thanks! Your FBO suggestion for {canon} has been submitted for admin review.",
    })
    resp.status_code = 201
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/airports/<target_code>/history", methods=["GET"])
def api_get_airport_history(target_code):
    """Return historical daily fuel price trend and confirmation summary for an airport."""
    rl_resp = _enforce_detail_rate_limit()
    if rl_resp is not None:
        return rl_resp

    clean_code = target_code.strip().upper()
    matched = find_catalog_airport(clean_code, directory=DATA_DIR, include_private=True)
    if not matched:
        return jsonify({"status": "error", "message": f"Airport '{clean_code}' not found in catalog"}), 404
    canon = matched["icao"]
    try:
        days = int(request.args.get("days", "90"))
    except ValueError:
        days = 90
    days = max(7, min(365, days))
    fuel_type = (request.args.get("fuel_type", "all") or "all").strip()
    history = price_intel.get_airport_history(canon, fuel_type=fuel_type, days=days)
    confirmations = price_intel.get_confirmation_summary(canon)
    live_apt = dict(matched)
    cached_fuel = airnav.get_from_cache(canon, allow_expired=True)
    if cached_fuel and cached_fuel.get("fbos"):
        live_apt = _merge_catalog_with_cached(matched, cached_fuel)
    if not confirmation_matches_current_price(live_apt, confirmations):
        confirmations = {
            "confirm_count": 0,
            "last_confirmed_at": None,
            "last_confirmed_iso": None,
            "confirmed_price": None,
            "confirmed_fuel_type": None,
            "confirmed_service_type": None,
        }
    resp = jsonify({
        "status": "ok",
        **history,
        "confirmations": confirmations,
    })
    if _get_current_user() or _has_machine_admin_auth():
        resp.headers["Cache-Control"] = "private, no-store"
    else:
        resp.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=30"
    return resp


def _infer_effective_piston_fuel(apt_obj):
    """Pick default (fuel_type, service_type, price) matching 100LL-priority rules."""
    ll_best = None
    other_best = None
    for fbo in apt_obj.get("fbos") or []:
        if not isinstance(fbo, dict):
            continue
        for _fk, fobj in (fbo.get("fuels") or {}).items():
            if not isinstance(fobj, dict):
                continue
            ftype = fobj.get("type")
            pval = fobj.get("price")
            if ftype not in PISTON_FUEL_GRADES or pval is None:
                continue
            try:
                pnum = round(float(pval), 2)
            except (TypeError, ValueError):
                continue
            if pnum <= 0:
                continue
            svc = fobj.get("service") or "Self-Serve"
            cand = (pnum, ftype, svc)
            if ftype == "100LL":
                if ll_best is None or pnum < ll_best[0]:
                    ll_best = cand
            elif other_best is None or pnum < other_best[0]:
                other_best = cand
    chosen = ll_best or other_best
    if chosen:
        return chosen[1], chosen[2], chosen[0]
    fallback_price = apt_obj.get("best_price")
    if fallback_price is None:
        fallback_price = compute_best_piston_price(apt_obj.get("fbos"))
    if fallback_price is not None:
        prim = apt_obj.get("primary_fuel") or "100LL"
        if prim not in PISTON_FUEL_GRADES:
            prim = "100LL"
        return prim, "Self-Serve", round(float(fallback_price), 2)
    return None, None, None


def _collect_active_published_quotes(apt_obj: dict) -> list[tuple[str, str, float]]:
    """Collect active published (fuel_type, service_type, price) tuples from an airport's FBOs/cache."""
    quotes: list[tuple[str, str, float]] = []
    for fbo in apt_obj.get("fbos") or []:
        if not isinstance(fbo, dict):
            continue
        for _fk, fobj in (fbo.get("fuels") or {}).items():
            if not isinstance(fobj, dict):
                continue
            ftype = _normalize_fuel_grade(str(fobj.get("type") or ""))
            pval = fobj.get("price")
            if not ftype or pval is None:
                continue
            try:
                pnum = round(float(pval), 2)
            except (TypeError, ValueError):
                continue
            if pnum <= 0:
                continue
            svc = _normalize_service(str(fobj.get("service") or "Self-Serve"))
            quotes.append((ftype, svc, pnum))

    if not quotes:
        fallback_price = apt_obj.get("best_price")
        if fallback_price is None:
            fallback_price = compute_best_piston_price(apt_obj.get("fbos"))
        if fallback_price is not None:
            try:
                pnum = round(float(fallback_price), 2)
                if pnum > 0:
                    prim = _normalize_fuel_grade(str(apt_obj.get("primary_fuel") or "100LL")) or "100LL"
                    quotes.append((prim, "Self-Serve", pnum))
                    quotes.append((prim, "Any", pnum))
            except (TypeError, ValueError):
                pass
    return quotes


@aerofuel_bp.route("/api/airports/<target_code>/confirm-price", methods=["POST"])
def api_confirm_airport_price(target_code):
    """Record a 1-click pilot confirmation that an airport's active published fuel price is accurate."""
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    if payload.get("website"):
        return jsonify({"status": "error", "message": "Invalid submission"}), 400

    client_ip = _get_client_ip()
    clean_code = target_code.strip().upper()
    ok_ts, ts_reason, ts_err = require_turnstile_for_request_with_reason(payload, "confirm_price", remote_ip=client_ip)
    if not ok_ts:
        safe_code = sanitize_audit_value(clean_code, 12)
        _audit_log(
            "PRICE_CONFIRM",
            f"TURNSTILE_FAILED | ip={sanitize_audit_value(client_ip, 64)} | icao={safe_code} | reason={sanitize_audit_value(ts_reason)}",
        )
        return ts_err

    matched = find_catalog_airport(clean_code, directory=DATA_DIR, include_private=True)
    if not matched:
        return jsonify({"status": "error", "message": f"Airport '{clean_code}' not found in catalog"}), 404

    canon = matched["icao"]
    # Build live view (catalog + cached AirNav FBOs + active pilot reports) so confirmation checks current quotes
    live_apt = dict(matched)
    cached_fuel = airnav.get_from_cache(canon, allow_expired=True)
    if cached_fuel and cached_fuel.get("fbos"):
        live_apt = _merge_catalog_with_cached(matched, cached_fuel)
    else:
        rep_list = pilot_reports.get_active_reports_for_icao(canon)
        if rep_list:
            live_apt = merge_pilot_reports_into_airport(live_apt, rep_list)

    published_quotes = _collect_active_published_quotes(live_apt)
    if not published_quotes:
        return jsonify({"status": "error", "message": f"No active fuel quote found to confirm for {canon}."}), 400

    raw_fuel = (payload.get("fuel_type") or "").strip()
    raw_service = (payload.get("service_type") or "").strip()
    raw_price = payload.get("price")

    if raw_price is None or not raw_fuel or not raw_service:
        eff_fuel, eff_svc, eff_price = _infer_effective_piston_fuel(live_apt)
        fuel_type = raw_fuel or (eff_fuel or published_quotes[0][0])
        service_type = raw_service or (eff_svc or published_quotes[0][1])
        price = eff_price if raw_price is None else raw_price
    else:
        fuel_type = raw_fuel
        service_type = raw_service
        price = raw_price

    norm_fuel = _normalize_fuel_grade(fuel_type)
    norm_svc = _normalize_service(service_type)
    try:
        submitted_price = round(float(price), 2)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Price must be a valid dollar amount."}), 400

    if not norm_fuel:
        return jsonify({"status": "error", "message": "Unsupported fuel type for confirmation."}), 400

    # Strictly verify submitted price matches an active published quote for this airport
    matching_quote = next(
        (
            q
            for q in published_quotes
            if q[0] == norm_fuel
            and (norm_svc == "Any" or q[1] == "Any" or q[1] == norm_svc)
            and abs(q[2] - submitted_price) <= 0.01
        ),
        None,
    )
    if matching_quote is None:
        return jsonify({
            "status": "error",
            "message": "Submitted price does not match the current published fuel price for this airport.",
        }), 400

    verified_fuel, verified_svc, verified_price = matching_quote
    confirm_user = _get_current_user()
    try:
        confirmation = price_intel.confirm_price(
            icao=canon,
            fuel_type=verified_fuel,
            service_type=verified_svc,
            price=verified_price,
            ip=_get_client_ip(),
            is_admin=_is_admin_request(),
            user_id=confirm_user["id"] if confirm_user else None,
            confirmer_email=confirm_user["email"] if confirm_user else "",
        )
    except PriceConfirmationRateLimitError as rl_err:
        resp = jsonify({
            "status": "error",
            "rate_limited": True,
            "retry_after": rl_err.retry_after,
            "message": str(rl_err),
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(rl_err.retry_after)
        return resp
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400

    updated_apt = apply_confirmations_to_catalog(canon, directory=DATA_DIR)
    if not updated_apt:
        updated_apt = sanitize_public_airport_dict(live_apt, icao=canon, directory=DATA_DIR)
        apply_confirmation_fields_to_airport(updated_apt, confirmation)
    confirm_actor = confirm_user["email"] if confirm_user else "anonymous"
    _audit_log(
        "PRICE_CONFIRM",
        f"ip={sanitize_audit_value(_get_client_ip(), 64)} | user={sanitize_audit_value(confirm_actor)} | icao={sanitize_audit_value(canon, 16)} "
        f"| {sanitize_audit_value(verified_fuel, 24)} {sanitize_audit_value(verified_svc, 24)} ${verified_price:.2f}",
    )
    return jsonify({
        "status": "ok",
        "confirmation": confirmation,
        "airport": updated_apt,
    }), 201


@aerofuel_bp.route("/api/admin/pilot-reports/<int:report_id>", methods=["DELETE"])
def api_delete_pilot_report(report_id: int):
    """Admin endpoint to remove a pilot fuel price report."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    affected_icao = pilot_reports.remove_report(report_id)
    if not affected_icao:
        return jsonify({"status": "error", "message": f"Pilot report #{report_id} not found"}), 404
    updated_apt = apply_pilot_reports_to_catalog(affected_icao, directory=DATA_DIR)
    invalidate_summary_cache(directory=DATA_DIR, force_catalog_reload=False)
    actor = (_get_current_user() or {}).get("email") or "admin"
    _audit_log(
        "ADMIN",
        f"ADMIN_REPORT_DELETE | ip={sanitize_audit_value(_get_client_ip(), 64)} "
        f"| actor={sanitize_audit_value(actor)} | id={report_id} | icao={sanitize_audit_value(affected_icao, 16)}",
    )
    resp = jsonify({
        "status": "ok",
        "deleted": True,
        "removed_id": report_id,
        "icao": affected_icao,
        "airport": updated_apt,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/reports/<int:report_id>", methods=["DELETE"])
def api_delete_report(report_id: int):
    """Allow admins to delete any pilot report (active or quarantined) or authors to withdraw their own pending report."""
    current_user = _get_current_user()
    is_admin = _is_admin_request()
    if not current_user and not is_admin:
        return jsonify({
            "status": "error",
            "auth_required": True,
            "message": "Please sign in to delete a fuel price report.",
        }), 401

    existing = pilot_reports.get_report_by_id(report_id)
    if not existing:
        return jsonify({"status": "error", "message": f"Pilot report #{report_id} not found"}), 404

    if not is_admin:
        is_owner = (
            (current_user is not None and existing.get("reporter_user_id") is not None and int(existing["reporter_user_id"]) == int(current_user["id"]))
            or bool(
                current_user
                and current_user.get("email")
                and existing.get("reporter_email")
                and str(current_user["email"]).strip().lower() == str(existing["reporter_email"]).strip().lower()
            )
        )
        if not is_owner or existing.get("status") != "quarantined":
            return jsonify({"status": "error", "message": "Forbidden."}), 403

    affected_icao = pilot_reports.remove_report(report_id)
    if not affected_icao:
        return jsonify({"status": "error", "message": f"Pilot report #{report_id} not found"}), 404
    updated_apt = apply_pilot_reports_to_catalog(affected_icao, directory=DATA_DIR)
    invalidate_summary_cache(directory=DATA_DIR, force_catalog_reload=False)
    actor = (current_user or {}).get("email") or "admin"
    _audit_log(
        "ADMIN" if is_admin else "PRICE_UPDATE",
        f"{'ADMIN_REPORT_DELETE' if is_admin else 'REPORT_DELETE'} "
        f"| ip={sanitize_audit_value(_get_client_ip(), 64)} | actor={sanitize_audit_value(actor)} "
        f"| id={report_id} | icao={sanitize_audit_value(affected_icao, 16)}",
    )
    resp = jsonify({
        "status": "ok",
        "deleted": True,
        "removed_id": report_id,
        "icao": affected_icao,
        "airport": updated_apt,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/admin/reports", methods=["GET"])
def api_admin_list_reports():
    """Admin endpoint to list and filter recent active/quarantined pilot fuel reports."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    status_param = (request.args.get("status") or "all").strip().lower()
    icao_param = (request.args.get("icao") or "").strip().upper() or None
    q_param = (request.args.get("q") or "").strip() or None
    limit = _parse_opt_int_param(request.args.get("limit"), 1, 300, default=100)
    reports, counts = pilot_reports.list_reports(
        status=status_param,
        icao=icao_param,
        limit=limit,
        q=q_param,
    )
    resp = jsonify({
        "status": "ok",
        "reports": reports,
        "counts": counts,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/admin/reports/<int:report_id>", methods=["PATCH"])
def api_admin_update_report(report_id: int):
    """Admin endpoint to edit or approve/quarantine a pilot fuel report and optionally save FBO to directory."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err

    raw_currency = payload.get("currency")
    if raw_currency is None and "native_currency" in payload:
        raw_currency = payload.get("native_currency")
    raw_unit = payload.get("unit")
    if raw_unit is None and "native_unit" in payload:
        raw_unit = payload.get("native_unit")

    usd_cad_val = payload.get("usd_cad")
    if usd_cad_val is None and payload.get("price") is not None:
        fx_snap = get_fx_snapshot(_resolve_fx_db_path(), allow_network=not _is_testing_env())
        usd_cad_val = float(fx_snap.get("usd_cad") or DEFAULT_USD_CAD_RATE)

    try:
        updated = pilot_reports.update_report(
            report_id,
            fbo_name=payload.get("fbo_name") if "fbo_name" in payload else None,
            fuel_type=payload.get("fuel_type") if "fuel_type" in payload else None,
            service_type=payload.get("service_type") if "service_type" in payload else None,
            price=payload.get("price") if "price" in payload else None,
            currency=raw_currency,
            unit=raw_unit,
            notes=payload.get("notes") if "notes" in payload else None,
            status=payload.get("status") if "status" in payload else None,
            usd_cad=usd_cad_val,
        )
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400

    if not updated:
        return jsonify({"status": "error", "message": f"Pilot report #{report_id} not found"}), 404

    saved_fbo = False
    if bool(payload.get("save_fbo_to_directory")):
        fbo_name_clean = str(updated.get("fbo_name") or "").strip()
        if fbo_name_clean and fbo_name_clean.lower() not in _GENERIC_FBO_PLACEHOLDERS:
            try:
                target_key = normalize_fbo_key(fbo_name_clean)
                existing_fbos = fbo_directory.get_fbos_for_icao(updated["icao"], include_inactive=True)
                matched_fbo = next(
                    (f for f in existing_fbos if normalize_fbo_key(f.get("name")) == target_key),
                    None,
                )
                if matched_fbo:
                    fbo_directory.update_fbo(matched_fbo["id"], name=fbo_name_clean, status="active")
                else:
                    fbo_directory.upsert_fbo(icao=updated["icao"], name=fbo_name_clean)
                saved_fbo = True
            except ValueError:
                pass

    updated_apt = apply_pilot_reports_to_catalog(updated["icao"], directory=DATA_DIR)
    invalidate_summary_cache(directory=DATA_DIR, force_catalog_reload=False)
    actor = (_get_current_user() or {}).get("email") or "admin"
    _audit_log(
        "ADMIN",
        f"ADMIN_REPORT_EDIT | ip={sanitize_audit_value(_get_client_ip(), 64)} "
        f"| actor={sanitize_audit_value(actor)} | id={report_id} "
        f"| icao={sanitize_audit_value(updated['icao'], 16)} "
        f"| fbo={sanitize_audit_value(updated['fbo_name'], 100)} "
        f"| {sanitize_audit_value(updated['fuel_type'], 24)} {sanitize_audit_value(updated['service_type'], 24)} "
        f"${updated['price']:.2f} | status={sanitize_audit_value(updated['status'], 24)} "
        f"| saved_fbo={saved_fbo}",
    )
    resp = jsonify({
        "status": "ok",
        "report": updated,
        "saved_fbo_to_directory": saved_fbo,
        "airport": updated_apt,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/admin/reports/<int:report_id>", methods=["DELETE"])
def api_admin_delete_report(report_id: int):
    """Admin endpoint to delete any pilot fuel report (active or quarantined)."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    affected_icao = pilot_reports.remove_report(report_id)
    if not affected_icao:
        return jsonify({"status": "error", "message": f"Pilot report #{report_id} not found"}), 404
    updated_apt = apply_pilot_reports_to_catalog(affected_icao, directory=DATA_DIR)
    invalidate_summary_cache(directory=DATA_DIR, force_catalog_reload=False)
    actor = (_get_current_user() or {}).get("email") or "admin"
    _audit_log(
        "ADMIN",
        f"ADMIN_REPORT_DELETE | ip={sanitize_audit_value(_get_client_ip(), 64)} "
        f"| actor={sanitize_audit_value(actor)} | id={report_id} | icao={sanitize_audit_value(affected_icao, 16)}",
    )
    resp = jsonify({
        "status": "ok",
        "deleted": True,
        "icao": affected_icao,
        "airport": updated_apt,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/admin/feedback", methods=["GET"])
def api_admin_list_feedback():
    """Admin endpoint to list pilot feedback submissions with status triage counts."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    status_param = (request.args.get("status") or "").strip().lower() or None
    limit = _parse_opt_int_param(request.args.get("limit"), 1, 300, default=100)
    try:
        items = feedback_store.list_feedback(limit=limit, status=status_param)
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400
    counts = feedback_store.count_feedback_by_status()
    resp = jsonify({
        "status": "ok",
        "feedback": items,
        "counts": counts,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/admin/feedback/<int:feedback_id>", methods=["PATCH"])
def api_admin_update_feedback(feedback_id: int):
    """Admin endpoint to update the triage status of a pilot feedback entry."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    new_status = payload.get("status")
    try:
        updated = feedback_store.update_feedback_status(feedback_id, str(new_status or ""))
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400
    if not updated:
        return jsonify({"status": "error", "message": f"Feedback #{feedback_id} not found"}), 404
    actor = (_get_current_user() or {}).get("email") or "admin"
    _audit_log(
        "ADMIN",
        f"ADMIN_FEEDBACK_UPDATE | ip={sanitize_audit_value(_get_client_ip(), 64)} "
        f"| actor={sanitize_audit_value(actor)} | id={feedback_id} "
        f"| status={sanitize_audit_value(updated['status'], 24)}",
    )
    counts = feedback_store.count_feedback_by_status()
    resp = jsonify({
        "status": "ok",
        "feedback": updated,
        "counts": counts,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/admin/feedback/<int:feedback_id>", methods=["DELETE"])
def api_admin_delete_feedback(feedback_id: int):
    """Admin endpoint to delete a pilot feedback submission."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    deleted = feedback_store.delete_feedback(feedback_id)
    if not deleted:
        return jsonify({"status": "error", "message": f"Feedback #{feedback_id} not found"}), 404
    actor = (_get_current_user() or {}).get("email") or "admin"
    _audit_log(
        "ADMIN",
        f"ADMIN_FEEDBACK_DELETE | ip={sanitize_audit_value(_get_client_ip(), 64)} "
        f"| actor={sanitize_audit_value(actor)} | id={feedback_id}",
    )
    counts = feedback_store.count_feedback_by_status()
    resp = jsonify({
        "status": "ok",
        "deleted": True,
        "counts": counts,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/admin/assets/admin_fbos.js", methods=["GET"])
def admin_asset_fbos_js():
    """Serve the admin FBO console script strictly behind admin authorization."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    static_js_dir = os.path.join(
        current_app.static_folder or os.path.join(current_app.root_path, "static"),
        "js",
    )
    resp = send_from_directory(
        static_js_dir,
        "admin_fbos.js",
        mimetype="application/javascript",
    )
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store, private"
    resp.headers["Pragma"] = "no-cache"
    return resp


@aerofuel_bp.route("/admin/fbos", methods=["GET"])
def admin_fbos_page():
    """Standalone out-of-band FBO Directory & Outreach console (strict admin only)."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    current_user = _get_current_user() or {}
    return render_template(
        "admin_fbos.html",
        fbo_stats=fbo_directory.get_stats(),
        admin_email=current_user.get("email", ""),
    )


@aerofuel_bp.route("/api/admin/fbos", methods=["GET"])
def api_admin_list_fbos():
    """List and filter FBO directory records with contact and fuel metadata."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    icao = request.args.get("icao", "").strip()
    q = request.args.get("q", "").strip()
    has_email_raw = request.args.get("has_email", "").strip().lower()
    has_email = True if has_email_raw in ("1", "true", "yes") else (False if has_email_raw in ("0", "false", "no") else None)
    stale_raw = request.args.get("stale_days", "").strip()
    stale_days = int(stale_raw) if stale_raw.isdigit() else None
    try:
        limit = int(request.args.get("limit", "100"))
        offset = int(request.args.get("offset", "0"))
    except ValueError:
        limit, offset = 100, 0
    include_inactive = request.args.get("include_inactive", "").lower() in ("1", "true")
    data = fbo_directory.list_fbos(
        icao=icao,
        q=q,
        has_email=has_email,
        stale_days=stale_days,
        include_inactive=include_inactive,
        limit=limit,
        offset=offset,
    )
    return jsonify({
        "status": "ok",
        "stats": fbo_directory.get_stats(),
        **data,
    })


@aerofuel_bp.route("/api/admin/fbos", methods=["POST"])
def api_admin_create_fbo():
    """Create or update an FBO entry in the directory."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    upsert_kwargs = {
        "icao": payload.get("icao", ""),
        "name": payload.get("name", ""),
        "brand": payload.get("brand", ""),
        "phone": payload.get("phone", ""),
        "email": payload.get("email", ""),
        "website": payload.get("website", ""),
        "unicom_freq": payload.get("unicom_freq", ""),
        "contact_name": payload.get("contact_name", ""),
        "notes": payload.get("notes", ""),
        "opt_out": bool(payload.get("opt_out", False)),
    }
    if "programs" in payload:
        upsert_kwargs["programs"] = payload.get("programs")
    try:
        fbo = fbo_directory.upsert_fbo(**upsert_kwargs)
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400
    _apply_fbo_directory_update(fbo["icao"])
    _audit_log(
        "FBO_ADMIN",
        f"UPSERT | ip={sanitize_audit_value(_get_client_ip(), 64)} | id={fbo['id']} | icao={sanitize_audit_value(fbo['icao'], 16)} | name={sanitize_audit_value(fbo['name'], 100)}",
    )
    return jsonify({"status": "ok", "fbo": fbo}), 201


@aerofuel_bp.route("/api/admin/fbos/<int:fbo_id>", methods=["PATCH"])
def api_admin_update_fbo(fbo_id: int):
    """Edit contact details, brand/programs, notes, or opt-out status on an FBO."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    allowed_keys = (
        "name",
        "brand",
        "programs",
        "phone",
        "email",
        "website",
        "unicom_freq",
        "contact_name",
        "notes",
        "opt_out",
        "status",
    )
    kwargs = {k: payload[k] for k in allowed_keys if k in payload}
    try:
        updated = fbo_directory.update_fbo(fbo_id, **kwargs)
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400
    if not updated:
        return jsonify({"status": "error", "message": f"FBO #{fbo_id} not found"}), 404
    if any(k in kwargs for k in ("programs", "brand", "name", "phone", "website", "status")):
        _apply_fbo_directory_update(updated["icao"])
    _audit_log(
        "FBO_ADMIN",
        f"EDIT | ip={sanitize_audit_value(_get_client_ip(), 64)} | id={updated['id']} | icao={sanitize_audit_value(updated['icao'], 16)}",
    )
    return jsonify({"status": "ok", "fbo": updated})


@aerofuel_bp.route("/api/admin/fbo-suggestions", methods=["GET"])
def api_admin_list_fbo_suggestions():
    """Admin endpoint to list community FBO suggestions with status triage counts."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    status_param = (request.args.get("status") or "").strip().lower()
    if status_param and status_param not in ("all", "pending", "approved", "rejected"):
        return jsonify({
            "status": "error",
            "message": "status must be one of: pending, approved, rejected, all.",
        }), 400
    query_status = None if (not status_param or status_param == "all") else status_param
    limit = _parse_opt_int_param(request.args.get("limit"), 1, 300, default=150)
    items = fbo_directory.list_fbo_suggestions(status=query_status, limit=limit)
    counts = fbo_directory.count_fbo_suggestions_by_status()
    resp = jsonify({
        "status": "ok",
        "suggestions": items,
        "counts": counts,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/admin/fbo-suggestions/<int:suggestion_id>/approve", methods=["POST"])
def api_admin_approve_fbo_suggestion(suggestion_id: int):
    """Admin endpoint to approve a community FBO suggestion and publish it to the FBO directory & live catalog."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    override_keys = ("name", "brand", "programs", "phone", "website", "notes")
    overrides = {k: payload[k] for k in override_keys if k in payload}
    actor = (_get_current_user() or {}).get("email") or "admin"
    try:
        result = fbo_directory.approve_fbo_suggestion(
            suggestion_id,
            reviewer=actor,
            overrides=(overrides or None),
        )
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400
    if not result:
        return jsonify({"status": "error", "message": f"FBO suggestion #{suggestion_id} not found"}), 404

    updated_suggestion, fbo_record = result
    canon_icao = str(fbo_record.get("icao") or updated_suggestion.get("icao") or "").strip().upper()
    updated_apt = _apply_fbo_directory_update(canon_icao)
    counts = fbo_directory.count_fbo_suggestions_by_status()
    _audit_log(
        "ADMIN",
        f"ADMIN_FBO_SUGGESTION_APPROVE | ip={sanitize_audit_value(_get_client_ip(), 64)} "
        f"| actor={sanitize_audit_value(actor)} | id={suggestion_id} "
        f"| icao={sanitize_audit_value(canon_icao, 16)} | fbo_id={fbo_record.get('id')} "
        f"| name={sanitize_audit_value(fbo_record.get('name', ''), 100)}",
    )
    resp = jsonify({
        "status": "ok",
        "suggestion": updated_suggestion,
        "fbo": fbo_record,
        "airport": updated_apt,
        "counts": counts,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/admin/fbo-suggestions/<int:suggestion_id>/reject", methods=["POST"])
def api_admin_reject_fbo_suggestion(suggestion_id: int):
    """Admin endpoint to reject a community FBO suggestion."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    actor = (_get_current_user() or {}).get("email") or "admin"
    rejected = fbo_directory.reject_fbo_suggestion(suggestion_id, reviewer=actor)
    if not rejected:
        return jsonify({"status": "error", "message": f"FBO suggestion #{suggestion_id} not found"}), 404
    counts = fbo_directory.count_fbo_suggestions_by_status()
    _audit_log(
        "ADMIN",
        f"ADMIN_FBO_SUGGESTION_REJECT | ip={sanitize_audit_value(_get_client_ip(), 64)} "
        f"| actor={sanitize_audit_value(actor)} | id={suggestion_id} "
        f"| icao={sanitize_audit_value(rejected.get('icao', ''), 16)}",
    )
    resp = jsonify({
        "status": "ok",
        "suggestion": rejected,
        "counts": counts,
    })
    resp.headers["Cache-Control"] = "no-store, private"
    return resp


@aerofuel_bp.route("/api/admin/fbos/<int:fbo_id>/prices", methods=["POST"])
def api_admin_update_fbo_prices(fbo_id: int):
    """Directly update an FBO's fuel prices in the database and propagate to live airport catalog."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    prices = payload.get("prices")
    if not prices and payload.get("fuel_type") and payload.get("price") is not None:
        prices = [{
            "fuel_type": payload.get("fuel_type"),
            "service_type": payload.get("service_type", "Self-Serve"),
            "price": payload.get("price"),
            "currency": payload.get("currency"),
            "unit": payload.get("unit"),
            "tax_included": payload.get("tax_included"),
        }]
    top_currency = payload.get("currency")
    top_unit = payload.get("unit")
    top_tax_included = payload.get("tax_included")
    normalized_entries = []
    for item in (prices or []):
        if not isinstance(item, dict):
            return jsonify({"status": "error", "message": "Invalid fuel price entry."}), 400
        entry = dict(item)
        if entry.get("currency") is None and top_currency is not None:
            entry["currency"] = top_currency
        if entry.get("unit") is None and top_unit is not None:
            entry["unit"] = top_unit
        if ("tax_included" not in entry or entry.get("tax_included") is None) and top_tax_included is not None:
            entry["tax_included"] = top_tax_included
        normalized_entries.append(entry)
    try:
        res = apply_direct_fbo_prices(
            fbo_id=fbo_id,
            price_entries=normalized_entries,
            notes=payload.get("notes", ""),
            source="admin_direct",
            directory=DATA_DIR,
        )
    except LookupError as not_found:
        return jsonify({"status": "error", "message": str(not_found)}), 404
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400
    actor = (_get_current_user() or {}).get("email") or "admin"
    _audit_log(
        "FBO_PRICE_UPDATE",
        f"ip={sanitize_audit_value(_get_client_ip(), 64)} | actor={sanitize_audit_value(actor)} | id={fbo_id} "
        f"| icao={sanitize_audit_value(res['fbo']['icao'], 16)} | name={sanitize_audit_value(res['fbo']['name'], 100)}",
    )
    return jsonify({"status": "ok", **res})


@aerofuel_bp.route("/api/admin/fbos/<int:fbo_id>/outreach", methods=["POST"])
def api_admin_outreach_fbo(fbo_id: int):
    """Preview (dry-run) or send a fuel price inquiry email to an FBO."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    send = bool(payload.get("send", False))
    include_link = bool(payload.get("include_update_link", False))
    force = bool(payload.get("force", False))
    custom_note = str(payload.get("custom_note", "") or "")
    try:
        base_url = _resolve_safe_outreach_base_url(str(payload.get("base_url", "") or ""))
    except ValueError as url_err:
        return jsonify({"status": "error", "message": str(url_err)}), 400
    try:
        res = fbo_directory.send_outreach_email(
            fbo_id=fbo_id,
            send=send,
            include_update_link=include_link,
            base_url=base_url,
            custom_note=custom_note,
            force=force,
        )
    except LookupError as not_found:
        return jsonify({"status": "error", "message": str(not_found)}), 404
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400
    except RuntimeError as rt_err:
        return jsonify({"status": "error", "message": str(rt_err)}), 503

    if not res.get("ok"):
        _audit_log(
            "FBO_OUTREACH_ERROR",
            f"ip={sanitize_audit_value(_get_client_ip(), 64)} | id={fbo_id} | err={sanitize_audit_value(res.get('error', 'unknown'))}",
        )
        safe_res = {k: v for k, v in res.items() if k != "error"}
        return jsonify({"status": "error", "message": "Email delivery failed. Check server logs for details.", **safe_res}), 502
    if res.get("sent"):
        actor = (_get_current_user() or {}).get("email") or "admin"
        _audit_log(
            "FBO_OUTREACH",
            f"ip={sanitize_audit_value(_get_client_ip(), 64)} | actor={sanitize_audit_value(actor)} | id={fbo_id} "
            f"| icao={sanitize_audit_value(res['icao'], 16)} | to={sanitize_audit_value(res['recipient'])}",
        )
    return jsonify({"status": "ok", **res})


@aerofuel_bp.route("/api/admin/fbos/<int:fbo_id>/outreach-log", methods=["GET"])
def api_admin_fbo_outreach_log(fbo_id: int):
    """Return outreach & direct update history for an FBO."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    return jsonify({
        "status": "ok",
        "log": fbo_directory.get_outreach_log(fbo_id=fbo_id, limit=50),
    })


@aerofuel_bp.route("/api/admin/fbos/backfill", methods=["POST"])
def api_admin_backfill_fbos():
    """Backfill FBO directory entries from cached airport fuel records and Canadian contact seeds."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    summary = fbo_directory.backfill_from_airnav_cache(seed_canadian_contacts=True)
    _audit_log(
        "FBO_ADMIN",
        f"BACKFILL | ip={sanitize_audit_value(_get_client_ip(), 64)} | synced={summary['fbos_synced']} | ca_inserted={summary.get('ca_fbos_inserted', 0)} | total={summary['total_fbos']}",
    )
    return jsonify({"status": "ok", **summary})


@aerofuel_bp.route("/api/admin/canada-fuel/sync", methods=["POST"])
def api_admin_canada_fuel_sync():
    """Admin-only endpoint to trigger a Canadian 100ll.ca fuel feed sync and refresh summary cache."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    try:
        sync_fn = sync_canada_fuel_feed
        if sync_fn is None:
            from .ca_fuel_feed import sync_canada_fuel_feed as sync_fn
        result = sync_fn(
            _resolve_fx_db_path(),
            force=True,
            allow_network=not current_app.testing,
        )
        invalidate_summary_cache(directory=DATA_DIR, force_catalog_reload=True)
        summary_dict = result if isinstance(result, dict) else {"result": result}
        _audit_log(
            "ADMIN",
            f"CANADA_FUEL_SYNC | ip={sanitize_audit_value(_get_client_ip(), 64)} "
            f"| synced={sanitize_audit_value(summary_dict.get('synced'), 16)} "
            f"| active={sanitize_audit_value(summary_dict.get('active_airports', 0), 16)}",
        )
        resp = jsonify({"status": "ok", **summary_dict})
        resp.headers["Cache-Control"] = "no-store, private"
        return resp
    except Exception as exc:
        current_app.logger.exception("Canada fuel feed sync failed")
        _audit_log(
            "SYNC_ERROR",
            f"CANADA_FUEL_SYNC_EXCEPTION | ip={sanitize_audit_value(_get_client_ip(), 64)} | err={sanitize_audit_value(exc)}",
        )
        return jsonify({"status": "error", "message": "Failed to sync Canadian fuel feed."}), 500


@aerofuel_bp.route("/fbo/update/<token>", methods=["GET", "POST"])
def fbo_self_service_update(token: str):
    """Tokenized direct fuel price update form for invited FBO contacts."""
    client_ip = _get_client_ip()
    if not _is_admin_request() and not _is_loopback_client(client_ip):
        allowed, retry_after = _check_fbo_update_rate_limit(client_ip)
        if not allowed:
            resp = jsonify({
                "status": "error",
                "rate_limited": True,
                "retry_after": retry_after,
                "message": f"Too many FBO update requests. Please try again in {retry_after}s.",
            })
            resp.status_code = 429
            resp.headers["Retry-After"] = str(retry_after)
            return resp

    resolved = fbo_directory.resolve_update_token(token)
    if not resolved:
        if request.method == "POST":
            return jsonify({"status": "error", "message": "This update link is invalid, expired, or has already been used."}), 404
        return (
            render_template(
                "fbo_update.html",
                error="This update link is invalid, expired, or has already been used.",
                fbo=None,
                current_prices={},
                airport_country="US",
                fx=None,
                expires_iso="",
                submitted=False,
            ),
            404,
        )

    fbo = resolved["fbo"]
    if request.method == "GET":
        fbo_icao = str(fbo.get("icao") or "").strip().upper()
        matched_apt = find_catalog_airport(fbo_icao, directory=DATA_DIR, include_private=True) if fbo_icao else None
        raw_country = (matched_apt.get("country") if isinstance(matched_apt, dict) else "") or ""
        if not raw_country and len(fbo_icao) == 4 and fbo_icao.startswith("C"):
            raw_country = "CA"
        airport_country = "CA" if str(raw_country).strip().upper() == "CA" else "US"
        fx = get_fx_snapshot(_resolve_fx_db_path(), allow_network=False)
        usd_cad = float(fx.get("usd_cad") or DEFAULT_USD_CAD_RATE)

        cur_prices = {}
        for fkey, fobj in (fbo.get("fuels") or {}).items():
            if isinstance(fobj, dict) and fobj.get("price") is not None:
                if airport_country == "CA":
                    if (
                        fobj.get("native_currency") == "CAD"
                        and fobj.get("native_unit") == "L"
                        and fobj.get("native_price") is not None
                    ):
                        nat_val = float(fobj["native_price"])
                    else:
                        nat_val = float(usd_per_gal_to_cad_per_litre(float(fobj["price"]), usd_cad))
                    cur_prices[fkey] = (
                        f"{nat_val:.3f}".rstrip("0").rstrip(".")
                        if round(nat_val, 3) != round(nat_val, 2)
                        else f"{nat_val:.2f}"
                    )
                else:
                    cur_prices[fkey] = f"{float(fobj['price']):.2f}"
        return render_template(
            "fbo_update.html",
            error=None,
            fbo=fbo,
            current_prices=cur_prices,
            airport_country=airport_country,
            fx=fx,
            expires_iso=resolved["expires_iso"],
            submitted=False,
        )

    payload, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    prices = payload.get("prices")
    if not isinstance(prices, list) or not prices:
        return jsonify({"status": "error", "message": "At least one fuel price entry is required."}), 400
    if len(prices) > 20:
        return jsonify({"status": "error", "message": "Too many fuel price entries (maximum 20)."}), 400

    # Pre-validate entries before atomically consuming the single-use token
    top_currency = payload.get("currency")
    top_unit = payload.get("unit")
    top_tax_included = payload.get("tax_included")
    fx_db_path = getattr(fbo_directory, "db_path", None) or _resolve_fx_db_path()
    valid_entries = []
    for item in prices:
        if not isinstance(item, dict):
            return jsonify({"status": "error", "message": "Invalid fuel price entry."}), 400
        grade = _normalize_fuel_grade(str(item.get("fuel_type") or ""))
        if not grade:
            return jsonify({"status": "error", "message": "Unsupported fuel grade in update payload."}), 400
        entry = {
            "fuel_type": grade,
            "service_type": str(item.get("service_type") or "Self-Serve"),
            "price": item.get("price"),
        }
        item_cur = item.get("currency") if item.get("currency") is not None else top_currency
        item_unit = item.get("unit") if item.get("unit") is not None else top_unit
        item_tax = item.get("tax_included") if "tax_included" in item and item.get("tax_included") is not None else top_tax_included
        if item_cur is not None:
            entry["currency"] = item_cur
        if item_unit is not None:
            entry["unit"] = item_unit
        if item_tax is not None:
            entry["tax_included"] = item_tax
        try:
            validate_price_submission(entry, db_path=fx_db_path)
        except ValueError as val_err:
            return jsonify({"status": "error", "message": f"{grade}: {val_err}"}), 400
        valid_entries.append(entry)

    has_programs_field = "programs" in payload and payload["programs"] is not None
    raw_programs = payload.get("programs") if has_programs_field else None
    if has_programs_field:
        if not isinstance(raw_programs, list) or len(raw_programs) > 20:
            return jsonify({"status": "error", "message": "Invalid 'programs' list."}), 400

    if not fbo_directory.consume_update_token(token):
        return jsonify({"status": "error", "message": "This update link is invalid, expired, or has already been used."}), 410

    if has_programs_field:
        try:
            fbo_directory.update_fbo(fbo["id"], programs=raw_programs)
        except ValueError as val_err:
            return jsonify({"status": "error", "message": str(val_err)}), 400

    notes = str(payload.get("notes", "") or "")
    try:
        res = apply_direct_fbo_prices(
            fbo_id=fbo["id"],
            price_entries=valid_entries,
            notes=notes,
            source="fbo_direct",
            directory=DATA_DIR,
        )
    except ValueError as val_err:
        return jsonify({"status": "error", "message": str(val_err)}), 400
    if has_programs_field:
        _apply_fbo_directory_update(fbo["icao"])

    _audit_log(
        "FBO_SELF_UPDATE",
        f"ip={sanitize_audit_value(_get_client_ip(), 64)} | id={fbo['id']} | icao={sanitize_audit_value(fbo['icao'], 16)} | name={sanitize_audit_value(fbo['name'], 100)}",
    )
    updated_fbo = res.get("fbo") or {}
    safe_fbo = {
        "id": updated_fbo.get("id", fbo["id"]),
        "icao": updated_fbo.get("icao", fbo["icao"]),
        "name": updated_fbo.get("name", fbo["name"]),
        "brand": updated_fbo.get("brand", fbo.get("brand") or ""),
        "programs": updated_fbo.get("programs", fbo.get("programs") or []),
        "best_price": updated_fbo.get("best_price"),
        "primary_fuel": updated_fbo.get("primary_fuel"),
        "fuels": updated_fbo.get("fuels") or {},
        "last_price_source": updated_fbo.get("last_price_source"),
        "last_price_update_iso": updated_fbo.get("last_price_update_iso"),
    }
    return jsonify({
        "status": "ok",
        "fbo": safe_fbo,
        "updated_at": safe_fbo["last_price_update_iso"],
    })


@aerofuel_bp.route("/api/airnav/health", methods=["GET"])
def api_airnav_health():
    """Admin-only feed health and guardrail telemetry endpoint."""
    auth_err = _require_strict_admin(message="Admin access required.")
    if auth_err is not None:
        return auth_err
    cached_count = _count_cached_airports()
    warmer_status = cache_warmer.get_status()
    return jsonify({
        "status": "ok",
        "service": "AvGas Map Live Fuel Proxy",
        "airnav_source": "https://www.airnav.com",
        "cached_airports": cached_count,
        "cache_ttl_seconds": airnav.cache_ttl,
        "negative_cache_ttl_seconds": airnav.negative_cache_ttl,
        "refresh_cooldown_seconds": airnav.refresh_cooldown,
        "request_delay_seconds": airnav.request_delay,
        "guard": airnav.guard.get_metrics(),
        "warmer": warmer_status,
        "pilot_reports": pilot_reports.get_stats(),
        "price_intelligence": price_intel.get_stats(),
        "auth": auth_store.get_stats(),
    })


@aerofuel_bp.route("/api/airnav/warmer/run", methods=["POST"])
def api_airnav_warmer_run():
    """Admin endpoint to trigger one immediate regional cache warmer tick."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    result = cache_warmer.run_once(force=True)
    return jsonify({"status": "ok", **result})


@aerofuel_bp.route("/api/ourairports/status", methods=["GET"])
def api_ourairports_status():
    """Returns minimal public catalog cycle info (full file/sync telemetry for verified admins)."""
    meta_path = os.path.join(DATA_DIR, ".ourairports_meta.json")
    meta = {}
    if os.path.exists(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
        except Exception:
            pass

    nasr_meta = {}
    nasr_meta_path = os.path.join(DATA_DIR, "faa_nasr", ".nasr_meta.json")
    if os.path.isfile(nasr_meta_path):
        try:
            with open(nasr_meta_path, "r", encoding="utf-8") as nf:
                nasr_meta = json.load(nf)
        except Exception:
            nasr_meta = {}

    catalog = load_catalog(DATA_DIR)
    total_airports = (len(catalog.get("airports", [])) if catalog else 0) or meta.get("total_airports") or 0
    try:
        from .faa_nasr import DEFAULT_FAA_NASR_AUTO_SYNC, DEFAULT_FAA_NASR_CHECK_INTERVAL_SECONDS
    except ImportError:
        from faa_nasr import DEFAULT_FAA_NASR_AUTO_SYNC, DEFAULT_FAA_NASR_CHECK_INTERVAL_SECONDS

    check_interval_hours = round(DEFAULT_FAA_NASR_CHECK_INTERVAL_SECONDS / 3600.0, 1)
    if not _is_admin_request():
        return jsonify({
            "status": "ok",
            "nasr_effective_date": nasr_meta.get("effective_date"),
            "total_airports": total_airports,
        })

    airports_csv_path = os.path.join(DATA_DIR, "airports.csv")
    freq_csv_path = os.path.join(DATA_DIR, "airport-frequencies.csv")
    runways_csv_path = os.path.join(DATA_DIR, "runways.csv")
    airports_mtime = os.path.getmtime(airports_csv_path) if os.path.exists(airports_csv_path) else None
    freq_mtime = os.path.getmtime(freq_csv_path) if os.path.exists(freq_csv_path) else None
    runways_mtime = os.path.getmtime(runways_csv_path) if os.path.exists(runways_csv_path) else None

    airports_mtime_human = (
        datetime.fromtimestamp(airports_mtime, tz=timezone.utc).strftime("%b %d, %Y %I:%M %p UTC")
        if airports_mtime
        else "Never"
    )

    return jsonify({
        "status": "ok",
        "service": "FAA 28-Day NASR & Airport Catalog Sync",
        "source_url": "https://www.faa.gov/air_traffic/flight_info/aeronav/aero_data/NASR_Subscription/",
        "last_synced_human": nasr_meta.get("synced_at_human") or meta.get("last_synced_human") or airports_mtime_human,
        "last_synced_iso": meta.get("last_synced_iso"),
        "airports_csv_mtime": airports_mtime,
        "airports_csv_mtime_human": airports_mtime_human,
        "frequencies_csv_mtime": freq_mtime,
        "runways_csv_mtime": runways_mtime,
        "total_airports": total_airports,
        "total_frequencies_indexed": meta.get("total_frequencies_indexed") or 0,
        "total_runways_indexed": meta.get("total_runways_indexed") or 0,
        "nasr_active": os.path.isfile(os.path.join(DATA_DIR, "faa_nasr", "APT_BASE.csv")),
        "nasr_effective_date": nasr_meta.get("effective_date"),
        "nasr_synced_human": nasr_meta.get("synced_at_human"),
        "nasr_auto_sync": DEFAULT_FAA_NASR_AUTO_SYNC,
        "nasr_check_interval_hours": check_interval_hours,
    })


@aerofuel_bp.route("/api/faa-nasr/sync", methods=["POST"])
def api_faa_nasr_sync():
    """Admin-protected endpoint to refresh the active FAA 28-Day NASR cycle immediately."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    try:
        res = cache_warmer.maybe_refresh_faa_nasr(force=True)
        if res.get("reason") == "error":
            _audit_log(
                "SYNC_ERROR",
                f"FAA_NASR_SYNC_FAILED | ip={sanitize_audit_value(_get_client_ip(), 64)} | err={sanitize_audit_value(res.get('error', 'unknown'))}",
            )
            return jsonify({"status": "error", "message": "FAA NASR sync failed."}), 500
        catalog = load_catalog(DATA_DIR, force_reload=True)
        get_summary_catalog_bytes(directory=DATA_DIR, force_reload=True)
        return jsonify({
            "status": "ok",
            "total_airports": len(catalog.get("airports", [])) if catalog else 0,
            **res,
        })
    except Exception as e:
        current_app.logger.exception("FAA NASR sync failed")
        _audit_log(
            "SYNC_ERROR",
            f"FAA_NASR_SYNC_EXCEPTION | ip={sanitize_audit_value(_get_client_ip(), 64)} | err={sanitize_audit_value(e)}",
        )
        return jsonify({"status": "error", "message": "Failed to sync FAA NASR data."}), 500


def _download_url_atomic(
    url: str,
    dest_path: str,
    timeout: int = 30,
    max_bytes: int = 50 * 1024 * 1024,
    allowed_hosts=None,
) -> None:
    """Download a remote URL with a strict size cap and atomic temp-file replacement."""
    req = urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT})
    parent = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".dl_", suffix=".tmp", dir=parent)
    total = 0
    try:
        with os.fdopen(fd, "wb") as f_out:
            with _urlopen_with_ssl_fallback(req, timeout=timeout, allowed_hosts=allowed_hosts) as resp:
                while True:
                    try:
                        chunk = resp.read(65536)
                    except TypeError:
                        chunk = resp.read()
                        if chunk:
                            if len(chunk) > max_bytes:
                                raise ValueError(f"Download exceeded {max_bytes} byte limit")
                            f_out.write(chunk)
                        break
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"Download exceeded {max_bytes} byte limit")
                    f_out.write(chunk)
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


@aerofuel_bp.route("/api/ourairports/sync", methods=["POST"])
def api_ourairports_sync():
    """Downloads authoritative OurAirports + FAA NASR CSV datasets and rebuilds local database."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    try:
        from . import build_airport_database
        from .faa_nasr import sync_faa_nasr_data

        _download_url_atomic(
            "https://davidmegginson.github.io/ourairports-data/airports.csv",
            os.path.join(DATA_DIR, "airports.csv"),
            timeout=30,
            allowed_hosts=ALLOWED_OURAIRPORTS_HOSTS,
        )
        _download_url_atomic(
            "https://davidmegginson.github.io/ourairports-data/airport-frequencies.csv",
            os.path.join(DATA_DIR, "airport-frequencies.csv"),
            timeout=30,
            allowed_hosts=ALLOWED_OURAIRPORTS_HOSTS,
        )
        _download_url_atomic(
            "https://davidmegginson.github.io/ourairports-data/runways.csv",
            os.path.join(DATA_DIR, "runways.csv"),
            timeout=60,
            allowed_hosts=ALLOWED_OURAIRPORTS_HOSTS,
        )

        nasr_warning = None
        try:
            sync_faa_nasr_data(DATA_DIR)
        except Exception as nasr_err:
            _audit_log(
                "SYNC_WARN",
                f"OURAIRPORTS_NASR_OVERLAY_FAILED | ip={sanitize_audit_value(_get_client_ip(), 64)} | err={sanitize_audit_value(nasr_err)}",
            )
            nasr_warning = "FAA NASR overlay refresh failed; retained previous NASR data."

        meta = build_airport_database.build_database()
        load_catalog(directory=DATA_DIR, force_reload=True)
        get_summary_catalog_bytes(directory=DATA_DIR, force_reload=True)

        return jsonify({
            "status": "ok",
            "message": "Successfully downloaded FAA NASR & OurAirports data and rebuilt airport database",
            **({"nasr_warning": nasr_warning} if nasr_warning else {}),
            **meta,
        })
    except Exception as e:
        current_app.logger.exception("OurAirports sync failed")
        _audit_log(
            "SYNC_ERROR",
            f"OURAIRPORTS_SYNC_EXCEPTION | ip={sanitize_audit_value(_get_client_ip(), 64)} | err={sanitize_audit_value(e)}",
        )
        return jsonify({"status": "error", "message": "Failed to sync OurAirports data."}), 500


def _parse_bool_param(raw_val, default: bool = False) -> bool:
    if raw_val is None or raw_val == "":
        return default
    if isinstance(raw_val, bool):
        return raw_val
    return str(raw_val).strip().lower() in ("1", "true", "yes", "on")


def _parse_opt_float_param(raw_val, lo: float, hi: float | None, default=None):
    if raw_val is None or str(raw_val).strip() == "":
        return default
    try:
        val = float(raw_val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(val):
        return default
    val = max(lo, val)
    if hi is not None:
        val = min(val, hi)
    return val


def _parse_opt_int_param(raw_val, lo: int, hi: int, default=None):
    if raw_val is None or str(raw_val).strip() == "":
        return default
    try:
        return max(lo, min(int(float(raw_val)), hi))
    except (TypeError, ValueError):
        return default


def _parse_icao_list_param(raw_val, max_items: int = 12) -> list[str]:
    if not raw_val:
        return []
    if isinstance(raw_val, str):
        tokens = re.split(r"[\s,;]+", raw_val)
    elif isinstance(raw_val, (list, tuple)):
        tokens = [str(x) for x in raw_val]
    else:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for tok in tokens:
        clean = tok.strip().upper()
        if clean and _IDENT_RE.match(clean) and clean not in seen:
            seen.add(clean)
            out.append(clean)
            if len(out) >= max_items:
                break
    return out


def _parse_via_waypoints_param(raw_val, *, from_query: bool = False):
    """
    Parse and strictly validate optional `via_waypoints` for /api/route/plan.
    Returns (normalized_list, error_message).
    """
    if raw_val is None:
        return [], None
    if from_query and isinstance(raw_val, str) and not raw_val.strip():
        return [], None
    if isinstance(raw_val, str):
        try:
            raw_val = json.loads(raw_val)
        except (TypeError, ValueError):
            return None, "Invalid 'via_waypoints' JSON payload."
    if not isinstance(raw_val, list):
        return None, "'via_waypoints' must be a list of waypoint objects."
    if len(raw_val) > MAX_VIA_WAYPOINTS:
        return None, f"At most {MAX_VIA_WAYPOINTS} via_waypoints are allowed."

    for idx, item in enumerate(raw_val):
        if not isinstance(item, dict):
            return None, f"Invalid via_waypoints[{idx}]: must be an object with 'lat' and 'lon'."
        raw_lat = item.get("lat")
        raw_lon = item.get("lon")
        if raw_lat is None or raw_lon is None or isinstance(raw_lat, bool) or isinstance(raw_lon, bool):
            return None, f"Invalid via_waypoints[{idx}]: 'lat' and 'lon' must be finite numbers."
        try:
            f_lat = float(raw_lat)
            f_lon = float(raw_lon)
        except (TypeError, ValueError):
            return None, f"Invalid via_waypoints[{idx}]: 'lat' and 'lon' must be finite numbers."
        if not (math.isfinite(f_lat) and math.isfinite(f_lon)):
            return None, f"Invalid via_waypoints[{idx}]: 'lat' and 'lon' must be finite numbers."
        if not (-90.0 <= f_lat <= 90.0 and -180.0 <= f_lon <= 180.0):
            return None, f"Invalid via_waypoints[{idx}]: lat must be in [-90, 90] and lon in [-180, 180]."
        raw_icao = item.get("icao")
        if raw_icao is not None and str(raw_icao).strip() != "":
            if not isinstance(raw_icao, str) or not _IDENT_RE.match(raw_icao.strip().upper()):
                return None, f"Invalid via_waypoints[{idx}]: 'icao' must be a 3-5 character alphanumeric code."
        raw_label = item.get("label")
        if raw_label is not None and isinstance(raw_label, (dict, list, bool)):
            return None, f"Invalid via_waypoints[{idx}]: 'label' must be a string."

    return normalize_via_waypoints(raw_val), None


@aerofuel_bp.route("/api/route/plan", methods=["GET", "POST"])
def api_route_plan():
    """Computes 100% local optimal cross-country fuel route between origin and destination."""
    if request.method == "POST":
        payload, body_err = _parse_json_dict_body()
        if body_err is not None:
            return body_err
    else:
        payload = {}

    def _p(key: str, *aliases: str, default=None):
        for k in (key, *aliases):
            if k in payload and payload[k] is not None:
                return payload[k]
            if k in request.args and request.args.get(k) is not None:
                return request.args.get(k)
        return default

    route_source = str(_p("source", default="local") or "local").strip().lower()
    if route_source == "airnav":
        return jsonify({
            "status": "error",
            "success": False,
            "message": "External fuel routing has been retired; use the local optimal fuel planner.",
        }), 410

    origin = str(_p("origin", default="") or "").strip().upper()
    destination = str(_p("destination", default="") or "").strip().upper()

    if not origin or not destination:
        return jsonify({
            "status": "error",
            "success": False,
            "message": "Both 'origin' and 'destination' parameters are required (e.g. /api/route/plan?origin=KSQL&destination=KDEN)",
        }), 400

    if not _IDENT_RE.match(origin) or not _IDENT_RE.match(destination):
        return jsonify({
            "status": "error",
            "success": False,
            "message": "Origin and destination must be valid 3-5 character airport codes.",
        }), 400

    origin_apt = find_catalog_airport(origin, directory=DATA_DIR, include_private=True)
    dest_apt = find_catalog_airport(destination, directory=DATA_DIR, include_private=True)
    if not origin_apt or not dest_apt:
        missing = origin if not origin_apt else destination
        return jsonify({
            "status": "error",
            "success": False,
            "message": f"Airport '{missing}' not found in airport catalog",
        }), 404

    raw_range = _p("range", "range_nm", default=None)
    range_nm_val = None
    if raw_range is not None and str(raw_range).strip() != "":
        try:
            range_int = int(float(raw_range))
        except (TypeError, ValueError):
            return jsonify({"status": "error", "success": False, "message": "Invalid 'range' parameter"}), 400
        if not (50 <= range_int <= 3000):
            return jsonify({"status": "error", "success": False, "message": "Range must be between 50 and 3000 nm"}), 400
        range_nm_val = float(range_int)

    parsed_overrides = None
    if request.method == "POST" and "price_overrides" in payload and payload["price_overrides"] is not None:
        raw_overrides = payload["price_overrides"]
        if raw_overrides != {}:
            if not _get_current_user():
                return jsonify({
                    "status": "error",
                    "success": False,
                    "code": "auth_required",
                    "message": "Sign in to a registered pilot account to use What-If pricing simulation.",
                }), 401
        if not isinstance(raw_overrides, dict):
            return jsonify({
                "status": "error",
                "success": False,
                "message": "'price_overrides' must be a JSON object mapping airport codes to prices.",
            }), 400
        if len(raw_overrides) > 15:
            return jsonify({
                "status": "error",
                "success": False,
                "message": "At most 15 What-If price overrides are allowed.",
            }), 400
        parsed_overrides = {}
        for raw_k, raw_v in raw_overrides.items():
            if not isinstance(raw_k, str):
                return jsonify({
                    "status": "error",
                    "success": False,
                    "message": "Airport codes in 'price_overrides' must be strings.",
                }), 400
            ov_code = raw_k.strip().upper()
            if not _IDENT_RE.match(ov_code):
                return jsonify({
                    "status": "error",
                    "success": False,
                    "message": f"Invalid airport code '{raw_k}' in price_overrides (must be 3-5 alphanumeric chars).",
                }), 400
            if raw_v is None or isinstance(raw_v, bool):
                return jsonify({
                    "status": "error",
                    "success": False,
                    "message": f"Invalid simulated price for {ov_code}; must be a number between 0.50 and 30.00.",
                }), 400
            try:
                ov_val = float(raw_v)
            except (TypeError, ValueError):
                return jsonify({
                    "status": "error",
                    "success": False,
                    "message": f"Invalid simulated price for {ov_code}; must be a number between 0.50 and 30.00.",
                }), 400
            if not math.isfinite(ov_val) or ov_val < 0.50 or ov_val > 30.00:
                return jsonify({
                    "status": "error",
                    "success": False,
                    "message": f"Simulated price for {ov_code} must be between $0.50 and $30.00.",
                }), 400
            parsed_overrides[ov_code] = round(ov_val, 2)

    parsed_program_discounts = {}
    raw_prog_disc = None
    if request.method == "POST":
        if "program_discounts" in payload and payload["program_discounts"] is not None:
            raw_prog_disc = payload["program_discounts"]
        elif "fuel_discounts" in payload and payload["fuel_discounts"] is not None:
            raw_prog_disc = payload["fuel_discounts"]
    else:
        q_prog = request.args.get("program_discounts")
        if q_prog is None:
            q_prog = request.args.get("fuel_discounts")
        if q_prog is not None and str(q_prog).strip() != "":
            try:
                raw_prog_disc = json.loads(q_prog)
            except (TypeError, ValueError):
                return jsonify({
                    "status": "error",
                    "success": False,
                    "message": "Invalid 'program_discounts' JSON payload.",
                }), 400
    if raw_prog_disc is not None:
        if not isinstance(raw_prog_disc, dict):
            return jsonify({
                "status": "error",
                "success": False,
                "message": "'program_discounts' must be a JSON object mapping fuel program keys to discount rules.",
            }), 400
        parsed_program_discounts = _normalize_program_discounts(raw_prog_disc)

    parsed_airport_discounts = {}
    raw_apt_disc = None
    if request.method == "POST":
        if "airport_discounts" in payload and payload["airport_discounts"] is not None:
            raw_apt_disc = payload["airport_discounts"]
    else:
        q_apt = request.args.get("airport_discounts")
        if q_apt is not None and str(q_apt).strip() != "":
            try:
                raw_apt_disc = json.loads(q_apt)
            except (TypeError, ValueError):
                return jsonify({
                    "status": "error",
                    "success": False,
                    "message": "Invalid 'airport_discounts' JSON payload.",
                }), 400
    if raw_apt_disc is not None:
        if not isinstance(raw_apt_disc, dict):
            return jsonify({
                "status": "error",
                "success": False,
                "message": "'airport_discounts' must be a JSON object mapping airport codes to discount rules.",
            }), 400
        parsed_airport_discounts = _normalize_airport_discounts(raw_apt_disc)

    parsed_via_waypoints = []
    if request.method == "POST" and "via_waypoints" in payload and payload["via_waypoints"] is not None:
        parsed_via_waypoints, via_err = _parse_via_waypoints_param(payload["via_waypoints"], from_query=False)
        if via_err:
            return jsonify({
                "status": "error",
                "success": False,
                "message": via_err,
            }), 400
    elif "via_waypoints" in request.args and request.args.get("via_waypoints") is not None:
        parsed_via_waypoints, via_err = _parse_via_waypoints_param(request.args.get("via_waypoints"), from_query=True)
        if via_err:
            return jsonify({
                "status": "error",
                "success": False,
                "message": via_err,
            }), 400

    if not _is_admin_request():
        allowed, retry_after = _check_local_route_rate_limit(_get_client_ip())
        if not allowed:
            resp = jsonify({
                "status": "error",
                "success": False,
                "rate_limited": True,
                "retry_after": retry_after,
                "message": f"Route planning rate limit reached. Please try again in {retry_after}s.",
            })
            resp.status_code = 429
            resp.headers["Retry-After"] = str(retry_after)
            return resp

    selected_idx = _parse_opt_int_param(_p("selected", "selected_route", default=0), 0, 9, default=0)
    usable_gal = _parse_opt_float_param(_p("usable_gal", default=None), 8.0, None, default=None)
    reserve_min = _parse_opt_float_param(_p("reserve_min", default=45.0), 15.0, 180.0, default=45.0)
    start_gal = _parse_opt_float_param(_p("start_gal", default=None), 0.0, None, default=None)
    max_leg_hours = _parse_opt_float_param(_p("max_leg_hours", "max_endurance_hours", default=None), 0.5, 24.0, default=None)
    can_fuel_at_origin = _parse_bool_param(_p("can_fuel_at_origin", default=True), default=True)
    dest_fuel_mode = str(_p("dest_fuel_mode", default="top_off_at_dest") or "top_off_at_dest").strip().lower()
    if dest_fuel_mode not in ("top_off_at_dest", "min_reserve"):
        dest_fuel_mode = "top_off_at_dest"

    tas_kts = _parse_opt_float_param(_p("tas_kts", "speed", default=155.0), 40.0, 650.0, default=155.0)
    gph = _parse_opt_float_param(_p("gph", "burn", default=9.0), 1.0, None, default=9.0)
    headwind_kts = _parse_opt_float_param(_p("headwind_kts", default=0.0), -150.0, 150.0, default=0.0)
    taxi_climb_gal = _parse_opt_float_param(_p("taxi_climb_gal", default=None), 0.0, None, default=None)
    stop_overhead_min = _parse_opt_float_param(_p("stop_overhead_min", default=20.0), 0.0, 120.0, default=20.0)
    time_value_per_hr = _parse_opt_float_param(_p("time_value_per_hr", default=0.0), 0.0, None, default=0.0)
    min_runway = _parse_opt_int_param(_p("min_runway", "min_runway_ft", default=0), 0, 15000, default=0)
    paved_only = _parse_bool_param(_p("paved_only", default=True), default=True)
    lighted_only = _parse_bool_param(_p("lighted_only", default=False), default=False)
    exclude_mil_sea = _parse_bool_param(_p("exclude_military_seaplane", default=True), default=True)
    avoid_restricted = _parse_bool_param(_p("avoid_restricted", default=True), default=True)
    avoid_moa = _parse_bool_param(_p("avoid_moa", default=False), default=False)
    cruise_alt_ft = _parse_opt_int_param(_p("cruise_alt_ft", "cruise_alt", default=None), 1000, 45000, default=None)
    avoid_terrain = _parse_bool_param(_p("avoid_terrain", default=True), default=True)
    max_ceiling_ft = _parse_opt_int_param(_p("max_ceiling_ft", "max_ceiling", default=None), 2000, 45000, default=None)
    terrain_buffer_ft = _parse_opt_int_param(_p("terrain_buffer_ft", "terrain_buffer", default=1000), 500, 4000, default=1000)
    require_customs_aoe = _parse_bool_param(_p("require_customs_aoe", default=False), default=False)
    has_canpass = _parse_bool_param(_p("has_canpass", default=False), default=False)
    max_price_age_days = _parse_opt_int_param(_p("max_price_age_days", default=None), 1, 365, default=None)
    corridor_nm = _parse_opt_float_param(_p("corridor_nm", default=None), 15.0, 250.0, default=None)
    fuel_type = str(_p("fuel_type", default="all") or "all").strip()
    service_type = str(_p("service", "service_type", default="any") or "any").strip()
    pin_stops = _parse_icao_list_param(_p("pin_stops", default=None), max_items=6)
    avoid_stops = _parse_icao_list_param(_p("avoid_stops", default=None), max_items=20)

    catalog = load_catalog(directory=DATA_DIR) or {}
    catalog_airports = list(catalog.get("airports", []))
    if pin_stops:
        existing_codes = set()
        for apt in catalog_airports:
            icao_u = (apt.get("icao") or "").upper()
            faa_u = (apt.get("faa") or "").upper()
            if icao_u:
                existing_codes.add(icao_u)
            if faa_u:
                existing_codes.add(faa_u)
        for pin_code in pin_stops:
            if pin_code not in existing_codes:
                pin_apt = find_catalog_airport(pin_code, directory=DATA_DIR, include_private=True)
                if pin_apt:
                    pin_icao = (pin_apt.get("icao") or "").upper()
                    if pin_icao and pin_icao not in existing_codes:
                        catalog_airports.append(pin_apt)
                        existing_codes.add(pin_icao)
                        pin_faa = (pin_apt.get("faa") or "").upper()
                        if pin_faa:
                            existing_codes.add(pin_faa)

    route_res = compute_local_route(
        origin_apt=origin_apt,
        dest_apt=dest_apt,
        catalog_airports=catalog_airports,
        range_nm=range_nm_val,
        tas_kts=tas_kts,
        gph=gph,
        fuel_type=fuel_type,
        service_type=service_type,
        min_runway_ft=min_runway,
        selected_route=selected_idx,
        usable_gal=usable_gal,
        reserve_min=reserve_min,
        start_gal=start_gal,
        can_fuel_at_origin=can_fuel_at_origin,
        dest_fuel_mode=dest_fuel_mode,
        headwind_kts=headwind_kts,
        taxi_climb_gal=taxi_climb_gal,
        stop_overhead_min=stop_overhead_min,
        time_value_per_hr=time_value_per_hr,
        paved_only=paved_only,
        lighted_only=lighted_only,
        exclude_military_seaplane=exclude_mil_sea,
        max_price_age_days=max_price_age_days,
        corridor_nm=corridor_nm,
        pin_stops=pin_stops,
        avoid_stops=avoid_stops,
        max_leg_hours=max_leg_hours,
        avoid_restricted=avoid_restricted,
        avoid_moa=avoid_moa,
        cruise_alt_ft=cruise_alt_ft,
        avoid_terrain=avoid_terrain,
        max_ceiling_ft=max_ceiling_ft,
        terrain_buffer_ft=terrain_buffer_ft,
        price_overrides=parsed_overrides or None,
        program_discounts=parsed_program_discounts or None,
        airport_discounts=parsed_airport_discounts or None,
        require_customs_aoe=require_customs_aoe,
        has_canpass=has_canpass,
        via_waypoints=parsed_via_waypoints or None,
    )
    if route_res.get("success"):
        resp = jsonify({"status": "ok", **route_res})
        if parsed_overrides or parsed_program_discounts or parsed_airport_discounts:
            resp.headers["Cache-Control"] = "no-store"
        elif request.method == "GET":
            resp.headers["Cache-Control"] = "public, max-age=60"
        return resp
    return jsonify({
        "status": "error",
        "message": route_res.get("error", "No reachable route found"),
        **route_res,
    }), 404


def _merge_catalog_with_cached(catalog_apt: dict, cached_data: dict) -> dict:
    merged = dict(catalog_apt)
    if isinstance(cached_data, dict):
        for key in (
            "fbos",
            "best_price",
            "primary_fuel",
            "fuels_available",
            "fetched_at",
            "last_updated",
            "source",
            "no_fuel_reported",
        ):
            if key in cached_data and cached_data[key] is not None:
                merged[key] = cached_data[key]
    canon = (merged.get("icao") or "").upper().strip()
    if merged.get("source"):
        merged["source"] = sanitize_public_source(merged["source"])
    if canon:
        if merged.get("fbos"):
            merged["fbos"] = merge_public_fbo_contacts(canon, merged["fbos"], directory=DATA_DIR)
        rep_list = pilot_reports.get_active_reports_for_icao(canon)
        if rep_list:
            merged = merge_pilot_reports_into_airport(merged, rep_list)
        conf_summary = price_intel.get_confirmation_summary(canon)
        apply_confirmation_fields_to_airport(merged, conf_summary)
    return merged


@aerofuel_bp.route("/api/admin/airports/<target_code>/refresh", methods=["POST"])
def api_admin_refresh_airport(target_code):
    """Admin-only live fuel refresh endpoint (neutral path used by the admin Inspector button)."""
    auth_err = _require_strict_admin(message="Admin access required.")
    if auth_err is not None:
        return auth_err
    return api_airnav(icao_param=target_code, allow_live_fetch=True)


@aerofuel_bp.route("/api/airnav", methods=["GET"])
def api_airnav(icao_param=None, *, allow_live_fetch: bool = False):
    """
    Admin-only fuel lookup endpoint for a validated public airport.
    GET /api/airnav is strictly read-only cached lookup (never triggers live fetches);
    live refresh is exclusively via POST /api/admin/airports/<icao>/refresh.
    Public visitors read strictly from local SQLite endpoints (/api/airports, /api/airport/<icao>).
    """
    if not allow_live_fetch:
        auth_err = _require_strict_admin(message="Admin access required.")
        if auth_err is not None:
            return auth_err

    icao = icao_param or request.args.get("icao") or request.args.get("ident")
    if not icao:
        return jsonify({
            "status": "error",
            "message": "Missing 'icao' or 'ident' parameter.",
        }), 400

    clean_icao = icao.strip().upper()
    if not _IDENT_RE.match(clean_icao):
        return jsonify({
            "status": "error",
            "icao": clean_icao,
            "message": f"Airport '{clean_icao}' is not a valid airport identifier",
        }), 404

    matched_apt = find_catalog_airport(clean_icao, directory=DATA_DIR)
    if not matched_apt:
        return jsonify({
            "status": "error",
            "icao": clean_icao,
            "message": f"Airport '{clean_icao}' not found in US public airport catalog",
        }), 404

    canonical_icao = matched_apt["icao"]
    force_refresh = bool(allow_live_fetch and request.method == "POST")
    cache_entry = airnav.get_cache_entry(canonical_icao)

    # 1. Admin fresh cache hit (read-only GET always serves cache and ignores ?refresh=1)
    if not force_refresh and cache_entry and not cache_entry["is_expired"]:
        airnav.guard.record_cache_hit()
        target_data = _merge_catalog_with_cached(matched_apt, cache_entry["data"])
        nearby = get_cached_nearby_airports(target_data, radius_miles=45.0, directory=DATA_DIR)
        return jsonify({
            "status": "ok",
            "success": True,
            "icao": canonical_icao,
            "source_airport": canonical_icao,
            "radius_miles": 45,
            "count": len(nearby),
            "data": target_data,
            "target": target_data,
            "airports": nearby,
            "fallback": False,
            "from_cache": True,
            "updated_stored": False,
        })

    # 2b. Admin expired cache hit on read-only GET -> Stale-While-Revalidate (0 synchronous live fetches)
    if not force_refresh and cache_entry and cache_entry.get("is_expired"):
        airnav.guard.record_stale_fallback()
        cache_warmer.enqueue_demand(canonical_icao)
        target_data = _merge_catalog_with_cached(matched_apt, cache_entry["data"])
        nearby = get_cached_nearby_airports(target_data, radius_miles=45.0, directory=DATA_DIR)
        return jsonify({
            "status": "ok",
            "success": True,
            "icao": canonical_icao,
            "source_airport": canonical_icao,
            "radius_miles": 45,
            "count": len(nearby),
            "data": target_data,
            "target": target_data,
            "airports": nearby,
            "fallback": False,
            "from_cache": True,
            "stale_fallback": True,
            "queued_refresh": True,
            "stale_reason": "Expired cache served immediately; background refresh queued.",
            "updated_stored": False,
        })

    # 2c. GET /api/airnav never performs live fetches even on cache miss (prevents GET admin CSRF)
    if not force_refresh:
        return jsonify({
            "status": "error",
            "icao": canonical_icao,
            "from_cache": False,
            "message": f"No cached fuel data found for {canonical_icao}. Use POST /api/admin/airports/{canonical_icao}/refresh for live fetch.",
        }), 404

    # 3. Synchronous live AirNav lookup (strictly POST /api/admin/airports/<icao>/refresh)
    cache_warmer.enqueue_demand(canonical_icao)

    try:
        local_res = airnav.fetch_local_fuel_prices(
            canonical_icao,
            force_refresh=force_refresh,
            use_cache=True,
            faa_reports_fuel=matched_apt.get("faa_reports_fuel"),
        )

        if local_res and local_res.get("airports"):
            airports_list = local_res.get("airports", [])
            is_fallback = bool(local_res.get("fallback", False))
            radius_val = (
                local_res.get("radius_miles")
                if local_res.get("radius_miles") is not None
                else (0 if is_fallback else 45)
            )

            matched_faa = (matched_apt.get("faa") or "").upper()
            filtered_airports_list = [
                a
                for a in airports_list
                if find_catalog_airport(a.get("icao") or a.get("faa") or "", directory=DATA_DIR) is not None
                or (a.get("icao") in (canonical_icao, clean_icao))
                or (matched_faa and a.get("faa") == matched_faa)
            ]

            updated_stored_icaos = []
            if not local_res.get("stale_fallback"):
                updated_stored_icaos = update_stored_fuel_data(filtered_airports_list, directory=DATA_DIR)
            else:
                cache_warmer.enqueue_demand(canonical_icao)

            # Attach any active pilot reports and confirmations to returned airports
            confirmations_map = price_intel.get_all_confirmation_summaries()
            merged_airports = []
            for a in filtered_airports_list:
                a_icao = (a.get("icao") or "").upper().strip()
                a_faa = (a.get("faa") or "").upper().strip()
                reps = pilot_reports.get_active_reports_for_icao(a_icao) if a_icao else []
                item = merge_pilot_reports_into_airport(a, reps) if reps else dict(a)
                conf_summary = confirmations_map.get(a_icao) or (confirmations_map.get(a_faa) if a_faa else None)
                apply_confirmation_fields_to_airport(item, conf_summary)
                merged_airports.append(item)

            target_data = next(
                (
                    a
                    for a in merged_airports
                    if a.get("icao") in (canonical_icao, clean_icao)
                    or (matched_faa and a.get("faa") == matched_faa)
                ),
                local_res.get("target") or (merged_airports[0] if merged_airports else matched_apt),
            )

            return jsonify({
                "status": "ok",
                "success": True,
                "icao": canonical_icao,
                "source_airport": canonical_icao,
                "radius_miles": radius_val,
                "count": len(merged_airports),
                "data": target_data,
                "target": target_data,
                "airports": merged_airports,
                "fallback": is_fallback,
                "from_cache": bool(local_res.get("from_cache", False)),
                "stale_fallback": bool(local_res.get("stale_fallback", False)),
                "stale_reason": local_res.get("stale_reason"),
                "updated_stored": bool(updated_stored_icaos),
            })

        return jsonify({
            "status": "error",
            "icao": canonical_icao,
            "message": f"No active fuel or FBO pricing data found for {canonical_icao}",
        }), 404
    except AirNavGuardBlocked as blk:
        cache_warmer.enqueue_demand(canonical_icao)
        resp = jsonify({
            "status": "error",
            "icao": canonical_icao,
            "queued": True,
            "rate_limited": True,
            "retry_after": blk.retry_after,
            "message": str(blk),
        })
        resp.status_code = 429 if blk.code == "ip_rate_limit" else 503
        resp.headers["Retry-After"] = str(blk.retry_after)
        return resp
    except AirNavUpstreamStatusError as up_err:
        resp = jsonify({
            "status": "error",
            "icao": canonical_icao,
            "retry_after": up_err.retry_after,
            "message": f"Live fuel feed temporarily unavailable (HTTP {up_err.status_code}).",
        })
        resp.status_code = 503
        if up_err.retry_after:
            resp.headers["Retry-After"] = str(up_err.retry_after)
        return resp
    except Exception as e:
        current_app.logger.exception("Live fuel data fetch failed for %s", canonical_icao)
        _audit_log(
            "AIRNAV_ERROR",
            f"ip={sanitize_audit_value(_get_client_ip(), 64)} | icao={sanitize_audit_value(canonical_icao, 16)} | err={sanitize_audit_value(e)}",
        )
        return jsonify({
            "status": "error",
            "icao": canonical_icao,
            "message": "Failed to fetch live fuel data.",
        }), 502


@aerofuel_bp.route("/api/airnav/sync", methods=["POST"])
def api_airnav_sync():
    """Batch fetch and persist latest AirNav fuel prices for a list of ICAOs."""
    auth_err = _require_strict_admin()
    if auth_err is not None:
        return auth_err
    req_data, body_err = _parse_json_dict_body()
    if body_err is not None:
        return body_err
    icaos = req_data.get("icaos", [])
    if not isinstance(icaos, list) or not icaos:
        return jsonify({
            "status": "error",
            "message": "Payload must include non-empty 'icaos' array (e.g. {\"icaos\": [\"KSQL\", \"KPAO\"]})",
        }), 400
    if len(icaos) > 100:
        return jsonify({
            "status": "error",
            "message": "Payload 'icaos' array exceeds maximum allowed length (100).",
        }), 400

    valid_icaos = []
    seen = set()
    for raw_code in icaos:
        if not isinstance(raw_code, str):
            continue
        code = raw_code.strip().upper()
        if not _IDENT_RE.match(code):
            continue
        apt = find_catalog_airport(code, directory=DATA_DIR)
        if apt:
            canon = apt["icao"]
            if canon not in seen:
                seen.add(canon)
                valid_icaos.append(canon)
        if len(valid_icaos) >= DEFAULT_SYNC_MAX_BATCH:
            break

    if not valid_icaos:
        return jsonify({
            "status": "error",
            "message": "No valid public airports found in 'icaos' payload",
        }), 400

    force_refresh = bool(req_data.get("force_refresh", False))
    try:
        req_delay = float(req_data.get("delay", DEFAULT_MIN_REQUEST_DELAY))
    except (TypeError, ValueError):
        req_delay = DEFAULT_MIN_REQUEST_DELAY
    delay = max(req_delay, DEFAULT_SYNC_MIN_DELAY)

    results = airnav.batch_get_fuel(valid_icaos, delay=delay, force_refresh=force_refresh)
    persist = bool(req_data.get("persist", True))
    updated_icaos = []
    if persist:
        updated_icaos = update_stored_fuel_data(results, directory=DATA_DIR)

    return jsonify({
        "status": "ok",
        "synced_count": len(results),
        "delay_seconds": delay,
        "updated_icaos": updated_icaos,
        "data": results,
    })
