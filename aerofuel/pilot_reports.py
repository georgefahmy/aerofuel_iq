#!/usr/bin/env python3
"""
pilot_reports.py
SQLite-backed crowdsourced pilot fuel price reporting store for AvGas Map.
Allows pilots to submit verified pump price updates with sanity bounds,
honeypot spam checks, per-IP rate limiting, and non-destructive FBO merging.
"""

from __future__ import annotations

import hashlib
import ipaddress
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

try:
    from .db import connect_db, get_db_lock, hmac_ip_hash, rate_limit_ip_key
except ImportError:
    from db import connect_db, get_db_lock, hmac_ip_hash, rate_limit_ip_key

try:
    from .fx import (
        DEFAULT_USD_CAD_RATE,
        LITRES_PER_US_GAL,
        cad_per_litre_to_usd_per_gal,
    )
except ImportError:
    try:
        from fx import (
            DEFAULT_USD_CAD_RATE,
            LITRES_PER_US_GAL,
            cad_per_litre_to_usd_per_gal,
        )
    except ImportError:
        LITRES_PER_US_GAL = 3.785411784
        DEFAULT_USD_CAD_RATE = 1.38

        def cad_per_litre_to_usd_per_gal(cad_per_litre: float, usd_cad: float = DEFAULT_USD_CAD_RATE) -> float:
            rate = float(usd_cad) if usd_cad else DEFAULT_USD_CAD_RATE
            return round((float(cad_per_litre) * LITRES_PER_US_GAL) / rate, 4)

PILOT_REPORT_TTL_SECONDS = int(os.environ.get("PILOT_REPORT_TTL_SECONDS", str(14 * 86400)))
PILOT_REPORT_MIN_PRICE = float(os.environ.get("PILOT_REPORT_MIN_PRICE", "2.0"))
PILOT_REPORT_MAX_PRICE = float(os.environ.get("PILOT_REPORT_MAX_PRICE", "20.0"))
PILOT_REPORT_MIN_PRICE_CAD_L = float(os.environ.get("PILOT_REPORT_MIN_PRICE_CAD_L", "0.50"))
PILOT_REPORT_MAX_PRICE_CAD_L = float(os.environ.get("PILOT_REPORT_MAX_PRICE_CAD_L", "6.00"))
VALID_REPORT_CURRENCIES = ("USD", "CAD")
VALID_REPORT_UNITS = ("gal", "L")
_UNIT_LOOKUP = {
    "gal": "gal",
    "gallon": "gal",
    "gallons": "gal",
    "l": "L",
    "litre": "L",
    "litres": "L",
    "liter": "L",
    "liters": "L",
}
_BASE_REPORT_COLS = (
    "id, icao, fbo_name, fuel_type, service_type, price, notes, reported_at, reported_iso, status, "
    "native_price, native_currency, native_unit, fx_usd_cad"
)
_FULL_REPORT_COLS = (
    _BASE_REPORT_COLS + ", baseline_price, baseline_quote_date, quarantine_reason, corroboration_count"
)
_ADMIN_REPORT_COLS = (
    _FULL_REPORT_COLS + ", reporter_user_id, reporter_email, promoted_at"
)
VALID_ADMIN_REPORT_STATUSES = frozenset({"active", "quarantined"})
PILOT_REPORT_IP_HOURLY_LIMIT = int(os.environ.get("PILOT_REPORT_IP_HOURLY_LIMIT", "5"))
PILOT_REPORT_IP_DAILY_LIMIT = int(os.environ.get("PILOT_REPORT_IP_DAILY_LIMIT", "25"))
PILOT_REPORT_USER_HOURLY_LIMIT = int(os.environ.get("PILOT_REPORT_USER_HOURLY_LIMIT", "5"))
PILOT_REPORT_USER_DAILY_LIMIT = int(os.environ.get("PILOT_REPORT_USER_DAILY_LIMIT", "20"))
PILOT_REPORT_DUP_COOLDOWN_SECONDS = int(os.environ.get("PILOT_REPORT_DUP_COOLDOWN_SECONDS", "1800"))
PILOT_CORROBORATE_IP_HOURLY_LIMIT = int(os.environ.get("PILOT_CORROBORATE_IP_HOURLY_LIMIT", "15"))
PILOT_CORROBORATE_IP_DAILY_LIMIT = int(os.environ.get("PILOT_CORROBORATE_IP_DAILY_LIMIT", "50"))
PILOT_CORROBORATE_USER_HOURLY_LIMIT = int(os.environ.get("PILOT_CORROBORATE_USER_HOURLY_LIMIT", "15"))
PILOT_CORROBORATE_USER_DAILY_LIMIT = int(os.environ.get("PILOT_CORROBORATE_USER_DAILY_LIMIT", "50"))
PILOT_REPORT_QUARANTINE_FRESH_DAYS = int(os.environ.get("AEROFUEL_QUARANTINE_FRESH_DAYS", "14"))
PILOT_REPORT_QUARANTINE_TOLERANCE = float(os.environ.get("AEROFUEL_QUARANTINE_PRICE_TOLERANCE", "0.05"))
PILOT_REPORT_QUARANTINE_OUTLIER_DELTA = float(os.environ.get("AEROFUEL_QUARANTINE_OUTLIER_DELTA", "1.50"))
PILOT_REPORT_QUARANTINE_MIN_CONFIRMATIONS = max(
    1, int(os.environ.get("AEROFUEL_QUARANTINE_MIN_CONFIRMATIONS", "1"))
)

VALID_FUEL_TYPES = ("100LL", "94UL", "100UL", "100R", "Mogas", "Jet-A", "SAF")
_FUEL_LOOKUP = {f.lower(): f for f in VALID_FUEL_TYPES}
_FUEL_LOOKUP.update({"ul94": "94UL", "g100ul": "100UL", "jeta": "Jet-A", "jet a": "Jet-A"})


class PilotReportRateLimitError(RuntimeError):
    """Raised when a visitor exceeds pilot report rate or duplicate limits."""

    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after or 1))


def _strip_html(val: str) -> str:
    if not val:
        return ""
    cleaned = re.sub(r"<[^>]+>", " ", str(val))
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def _normalize_ip_for_rate_limit(ip: str) -> str:
    """Normalize client IP for hashing/rate-limiting: collapse IPv6 to /64 prefix, keep IPv4 unchanged."""
    return rate_limit_ip_key(ip)


def _canonical_sybil_email(email: str) -> str:
    """Canonicalize email for Sybil/self-corroboration checks (strip +tag; strip dots & unify gmail/googlemail)."""
    raw = str(email or "").strip().lower()
    if not raw or "@" not in raw:
        return raw
    local, domain = raw.rsplit("@", 1)
    if not local or not domain:
        return raw
    if "+" in local:
        local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        domain = "gmail.com"
        local = local.replace(".", "")
    return f"{local}@{domain}"


def _normalize_fuel_grade(raw: str) -> Optional[str]:
    if not raw:
        return None
    return _FUEL_LOOKUP.get(str(raw).strip().lower())


def _normalize_service(raw: str) -> str:
    s = (raw or "").strip().lower()
    if any(tok in s for tok in ("full", "fs", "truck")):
        return "Full-Serve"
    return "Self-Serve"


def normalize_currency_and_unit(
    currency: Optional[str] = None,
    unit: Optional[str] = None,
) -> Tuple[str, str]:
    """Validate and normalize optional fuel price currency ('USD'|'CAD') and unit ('gal'|'L')."""
    raw_cur = str(currency or "").strip().upper()
    raw_unit = str(unit or "").strip().lower()

    if not raw_cur:
        norm_unit = _UNIT_LOOKUP.get(raw_unit) if raw_unit else "gal"
        if not norm_unit:
            raise ValueError("Unsupported fuel unit. Choose 'gal' or 'L'.")
        norm_cur = "CAD" if norm_unit == "L" else "USD"
    else:
        if raw_cur not in VALID_REPORT_CURRENCIES:
            raise ValueError("Unsupported currency. Choose 'USD' or 'CAD'.")
        norm_cur = raw_cur
        if not raw_unit:
            norm_unit = "L" if norm_cur == "CAD" else "gal"
        else:
            norm_unit = _UNIT_LOOKUP.get(raw_unit)
            if not norm_unit:
                raise ValueError("Unsupported fuel unit. Choose 'gal' or 'L'.")

    if (norm_cur, norm_unit) not in (("USD", "gal"), ("CAD", "L")):
        raise ValueError("Supported currency and unit pairs are USD/gal and CAD/L.")
    return norm_cur, norm_unit


def _canonical_fuel_key_and_label(fuel_type: str, service_type: str):
    svc_code = "SS" if service_type == "Self-Serve" else "FS"
    if fuel_type == "100LL":
        return f"100LL_{svc_code}", f"100LL Avgas ({service_type})"
    if fuel_type == "94UL":
        return f"94UL_{svc_code}", f"94UL Unleaded ({service_type})"
    if fuel_type == "100UL":
        return f"100UL_{svc_code}", f"100UL Unleaded ({service_type})"
    if fuel_type == "100R":
        return f"100R_{svc_code}", f"100R Swift Fuel ({service_type})"
    if fuel_type == "Mogas":
        return f"MOGAS_{svc_code}", f"Mogas (Ethanol-Free {service_type})"
    if fuel_type == "SAF":
        return "SAF", f"SAF Sustainable Aviation Fuel ({service_type})"
    if fuel_type == "Jet-A":
        return "JET_A", f"Jet-A Turbine Fuel ({service_type})"
    return f"{fuel_type}_{svc_code}", f"{fuel_type} ({service_type})"


def _parse_quote_timestamp(raw: Any, now_ts: Optional[float] = None) -> Optional[float]:
    """Parse AirNav/catalog date strings ('23-Dec', '2026-12-23', 'Dec 23, 2026', ISO) into UTC epoch seconds."""
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    now_dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), tz=timezone.utc)

    # ISO-8601 full timestamp or YYYY-MM-DD
    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?", s)
    if m_iso:
        try:
            dt = datetime(
                int(m_iso.group(1)),
                int(m_iso.group(2)),
                int(m_iso.group(3)),
                int(m_iso.group(4) or 12),
                int(m_iso.group(5) or 0),
                int(m_iso.group(6) or 0),
                tzinfo=timezone.utc,
            )
            return dt.timestamp()
        except ValueError:
            return None

    # 'Dec 23, 2026' or '23-Dec-2026'
    for fmt in ("%b %d, %Y", "%d-%b-%Y", "%B %d, %Y", "%m/%d/%Y"):
        try:
            dt = datetime.strptime(s, fmt).replace(hour=12, tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass

    # '23-Dec' (no year: infer current year, or previous year if > 7 days in the future)
    m_dm = re.match(r"^(\d{1,2})-([A-Za-z]{3})$", s)
    if m_dm:
        try:
            parsed = datetime.strptime(f"{m_dm.group(1)}-{m_dm.group(2)}-{now_dt.year}", "%d-%b-%Y").replace(
                hour=12, tzinfo=timezone.utc
            )
            if (parsed - now_dt).total_seconds() > 7 * 86400:
                parsed = parsed.replace(year=now_dt.year - 1)
            return parsed.timestamp()
        except ValueError:
            return None

    return None


def evaluate_airnav_baseline(
    apt_record: Optional[Dict[str, Any]],
    fuel_type: str,
    service_type: str,
    now_ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Extract the current non-pilot-reported (AirNav/feed) baseline price and quote age
    for a given (fuel_type, service_type) on an airport record.
    """
    if not isinstance(apt_record, dict):
        return None
    norm_fuel = _normalize_fuel_grade(fuel_type)
    if not norm_fuel:
        return None
    norm_service = _normalize_service(service_type)
    now_val = time.time() if now_ts is None else float(now_ts)

    matches: List[Tuple[float, Optional[float], str]] = []
    for fbo in apt_record.get("fbos") or []:
        if not isinstance(fbo, dict) or fbo.get("pilot_reported"):
            continue
        fbo_qdate = fbo.get("quote_date") or apt_record.get("last_updated") or apt_record.get("fetched_at") or ""
        q_ts = _parse_quote_timestamp(fbo_qdate, now_ts=now_val)
        for _fk, fobj in (fbo.get("fuels") or {}).items():
            if not isinstance(fobj, dict) or fobj.get("pilot_reported"):
                continue
            ft = _normalize_fuel_grade(fobj.get("type") or "")
            sv = _normalize_service(fobj.get("service") or "")
            pval = fobj.get("price")
            if ft == norm_fuel and sv == norm_service and pval is not None:
                try:
                    matches.append((round(float(pval), 2), q_ts, str(fbo_qdate or "")))
                except (TypeError, ValueError):
                    pass

    if not matches:
        return None

    # Prefer the freshest quote; break ties by lowest price
    matches.sort(key=lambda item: (-(item[1] if item[1] is not None else -1.0), item[0]))
    best_price, best_ts, best_qdate = matches[0]
    age_days = max(0.0, (now_val - best_ts) / 86400.0) if best_ts is not None else None
    return {
        "baseline_price": best_price,
        "baseline_quote_date": best_qdate,
        "baseline_quote_ts": best_ts,
        "age_days": round(age_days, 2) if age_days is not None else None,
    }


def should_quarantine_price(
    baseline: Optional[Dict[str, Any]],
    reported_price: float,
    is_admin: bool = False,
    airport_no_fuel: bool = False,
) -> Tuple[bool, str]:
    """
    All non-admin single-pilot price reports are quarantined until a second
    verified pilot confirms the price (or the fuel feed updates / an admin approves).
    """
    if is_admin:
        return False, ""

    if airport_no_fuel:
        return (
            True,
            "This airport is currently listed as No Fuel — held until another verified pilot confirms it (or our fuel feed updates).",
        )

    return (
        True,
        "Saved for your view — another verified pilot must confirm this price (or our fuel feed must update) before it goes live for everyone.",
    )


class PilotReportStore:
    """Thread- and multi-worker-safe SQLite store for pilot-submitted fuel reports."""

    def __init__(
        self,
        db_path: str,
        ttl_seconds: Optional[int] = None,
        ip_hourly_limit: Optional[int] = None,
        dup_cooldown_seconds: Optional[int] = None,
        ip_daily_limit: Optional[int] = None,
        user_hourly_limit: Optional[int] = None,
        user_daily_limit: Optional[int] = None,
        corrob_ip_hourly_limit: Optional[int] = None,
        corrob_ip_daily_limit: Optional[int] = None,
        corrob_user_hourly_limit: Optional[int] = None,
        corrob_user_daily_limit: Optional[int] = None,
    ):
        self.db_path = os.path.abspath(db_path)
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self.ttl_seconds = PILOT_REPORT_TTL_SECONDS if ttl_seconds is None else int(ttl_seconds)
        self.ip_hourly_limit = PILOT_REPORT_IP_HOURLY_LIMIT if ip_hourly_limit is None else int(ip_hourly_limit)
        self.ip_daily_limit = PILOT_REPORT_IP_DAILY_LIMIT if ip_daily_limit is None else int(ip_daily_limit)
        self.user_hourly_limit = PILOT_REPORT_USER_HOURLY_LIMIT if user_hourly_limit is None else int(user_hourly_limit)
        self.user_daily_limit = PILOT_REPORT_USER_DAILY_LIMIT if user_daily_limit is None else int(user_daily_limit)
        self.dup_cooldown_seconds = (
            PILOT_REPORT_DUP_COOLDOWN_SECONDS if dup_cooldown_seconds is None else int(dup_cooldown_seconds)
        )
        self.corrob_ip_hourly_limit = (
            PILOT_CORROBORATE_IP_HOURLY_LIMIT if corrob_ip_hourly_limit is None else int(corrob_ip_hourly_limit)
        )
        self.corrob_ip_daily_limit = (
            PILOT_CORROBORATE_IP_DAILY_LIMIT if corrob_ip_daily_limit is None else int(corrob_ip_daily_limit)
        )
        self.corrob_user_hourly_limit = (
            PILOT_CORROBORATE_USER_HOURLY_LIMIT if corrob_user_hourly_limit is None else int(corrob_user_hourly_limit)
        )
        self.corrob_user_daily_limit = (
            PILOT_CORROBORATE_USER_DAILY_LIMIT if corrob_user_daily_limit is None else int(corrob_user_daily_limit)
        )
        self._lock = get_db_lock(self.db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return connect_db(self.db_path)

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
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
                    "reporter_user_id INTEGER, "
                    "reporter_email TEXT NOT NULL DEFAULT '', "
                    "reported_at REAL NOT NULL, "
                    "reported_iso TEXT NOT NULL, "
                    "status TEXT NOT NULL DEFAULT 'active')"
                )
                cols = {r[1] for r in conn.execute("PRAGMA table_info(pilot_reports)").fetchall()}
                if "reporter_user_id" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN reporter_user_id INTEGER")
                if "reporter_email" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN reporter_email TEXT NOT NULL DEFAULT ''")
                if "baseline_price" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN baseline_price REAL")
                if "baseline_quote_date" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN baseline_quote_date TEXT NOT NULL DEFAULT ''")
                if "quarantine_reason" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN quarantine_reason TEXT NOT NULL DEFAULT ''")
                if "corroboration_count" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN corroboration_count INTEGER NOT NULL DEFAULT 0")
                if "promoted_at" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN promoted_at REAL")
                if "native_price" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN native_price REAL")
                if "native_currency" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN native_currency TEXT NOT NULL DEFAULT 'USD'")
                if "native_unit" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN native_unit TEXT NOT NULL DEFAULT 'gal'")
                if "fx_usd_cad" not in cols:
                    conn.execute("ALTER TABLE pilot_reports ADD COLUMN fx_usd_cad REAL")

                conn.execute(
                    "CREATE TABLE IF NOT EXISTS pilot_report_corroborations ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "report_id INTEGER NOT NULL, "
                    "confirmer_user_id INTEGER, "
                    "confirmer_email TEXT NOT NULL DEFAULT '', "
                    "confirmer_ip_hash TEXT NOT NULL, "
                    "confirmed_at REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pr_corrob_report "
                    "ON pilot_report_corroborations(report_id, confirmer_user_id)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pilot_reports_icao "
                    "ON pilot_reports(icao, status, reported_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pilot_reports_ip "
                    "ON pilot_reports(reporter_ip_hash, reported_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pilot_reports_user_status "
                    "ON pilot_reports(reporter_user_id, status, reported_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pilot_reports_user_time "
                    "ON pilot_reports(reporter_user_id, reported_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pr_corrob_ip_time "
                    "ON pilot_report_corroborations(confirmer_ip_hash, confirmed_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_pr_corrob_user_time "
                    "ON pilot_report_corroborations(confirmer_user_id, confirmed_at)"
                )
            finally:
                conn.close()

    @contextmanager
    def _write_tx(self):
        with self._lock:
            conn = self._connect()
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

    @staticmethod
    def _hash_ip(ip: str) -> str:
        return hmac_ip_hash("pilot_report", ip)

    @staticmethod
    def _raise_if_window_exceeded(
        rows: List[Tuple[Any, ...]],
        limit: int,
        window_seconds: float,
        now: float,
        label: str,
    ) -> None:
        if limit > 0 and len(rows) >= limit:
            oldest = float(rows[0][0])
            retry_after = max(1, int((oldest + window_seconds) - now + 0.999))
            period = "hour" if window_seconds <= 3600.0 else "day"
            raise PilotReportRateLimitError(
                f"{label} limit reached ({limit}/{period}). Try again in {retry_after}s.",
                retry_after=retry_after,
            )

    def _check_submit_rate_limits_tx(
        self,
        conn: sqlite3.Connection,
        ip_hash: str,
        uid_int: Optional[int],
        clean_icao: str,
        norm_fuel: str,
        norm_service: str,
        now: float,
    ) -> None:
        if self.ip_hourly_limit > 0:
            hr_rows = conn.execute(
                "SELECT reported_at FROM pilot_reports "
                "WHERE reporter_ip_hash = ? AND reported_at >= ? ORDER BY reported_at ASC",
                (ip_hash, now - 3600.0),
            ).fetchall()
            self._raise_if_window_exceeded(hr_rows, self.ip_hourly_limit, 3600.0, now, "Pilot price report")

        if self.ip_daily_limit > 0:
            day_rows = conn.execute(
                "SELECT reported_at FROM pilot_reports "
                "WHERE reporter_ip_hash = ? AND reported_at >= ? ORDER BY reported_at ASC",
                (ip_hash, now - 86400.0),
            ).fetchall()
            self._raise_if_window_exceeded(day_rows, self.ip_daily_limit, 86400.0, now, "Pilot price report")

        if uid_int is not None:
            if self.user_hourly_limit > 0:
                u_hr_rows = conn.execute(
                    "SELECT reported_at FROM pilot_reports "
                    "WHERE reporter_user_id = ? AND reported_at >= ? ORDER BY reported_at ASC",
                    (uid_int, now - 3600.0),
                ).fetchall()
                self._raise_if_window_exceeded(u_hr_rows, self.user_hourly_limit, 3600.0, now, "Pilot price report")

            if self.user_daily_limit > 0:
                u_day_rows = conn.execute(
                    "SELECT reported_at FROM pilot_reports "
                    "WHERE reporter_user_id = ? AND reported_at >= ? ORDER BY reported_at ASC",
                    (uid_int, now - 86400.0),
                ).fetchall()
                self._raise_if_window_exceeded(u_day_rows, self.user_daily_limit, 86400.0, now, "Pilot price report")

        if self.dup_cooldown_seconds > 0:
            dup_row = conn.execute(
                "SELECT reported_at FROM pilot_reports "
                "WHERE reporter_ip_hash = ? AND icao = ? AND fuel_type = ? AND service_type = ? "
                "AND reported_at >= ? ORDER BY reported_at DESC LIMIT 1",
                (ip_hash, clean_icao, norm_fuel, norm_service, now - self.dup_cooldown_seconds),
            ).fetchone()
            if not dup_row and uid_int is not None:
                dup_row = conn.execute(
                    "SELECT reported_at FROM pilot_reports "
                    "WHERE reporter_user_id = ? AND icao = ? AND fuel_type = ? AND service_type = ? "
                    "AND reported_at >= ? ORDER BY reported_at DESC LIMIT 1",
                    (uid_int, clean_icao, norm_fuel, norm_service, now - self.dup_cooldown_seconds),
                ).fetchone()
            if dup_row:
                retry_after = max(1, int((float(dup_row[0]) + self.dup_cooldown_seconds) - now + 0.999))
                raise PilotReportRateLimitError(
                    f"You recently reported {norm_fuel} ({norm_service}) for {clean_icao}. Try again in {retry_after}s.",
                    retry_after=retry_after,
                )

    def _check_corroborate_rate_limits_tx(
        self,
        conn: sqlite3.Connection,
        ip_hash: str,
        uid_int: Optional[int],
        now: float,
    ) -> None:
        if self.corrob_ip_hourly_limit > 0:
            hr_rows = conn.execute(
                "SELECT confirmed_at FROM pilot_report_corroborations "
                "WHERE confirmer_ip_hash = ? AND confirmed_at >= ? ORDER BY confirmed_at ASC",
                (ip_hash, now - 3600.0),
            ).fetchall()
            self._raise_if_window_exceeded(hr_rows, self.corrob_ip_hourly_limit, 3600.0, now, "Price confirmation")

        if self.corrob_ip_daily_limit > 0:
            day_rows = conn.execute(
                "SELECT confirmed_at FROM pilot_report_corroborations "
                "WHERE confirmer_ip_hash = ? AND confirmed_at >= ? ORDER BY confirmed_at ASC",
                (ip_hash, now - 86400.0),
            ).fetchall()
            self._raise_if_window_exceeded(day_rows, self.corrob_ip_daily_limit, 86400.0, now, "Price confirmation")

        if uid_int is not None:
            if self.corrob_user_hourly_limit > 0:
                u_hr_rows = conn.execute(
                    "SELECT confirmed_at FROM pilot_report_corroborations "
                    "WHERE confirmer_user_id = ? AND confirmed_at >= ? ORDER BY confirmed_at ASC",
                    (uid_int, now - 3600.0),
                ).fetchall()
                self._raise_if_window_exceeded(
                    u_hr_rows, self.corrob_user_hourly_limit, 3600.0, now, "Price confirmation"
                )

            if self.corrob_user_daily_limit > 0:
                u_day_rows = conn.execute(
                    "SELECT confirmed_at FROM pilot_report_corroborations "
                    "WHERE confirmer_user_id = ? AND confirmed_at >= ? ORDER BY confirmed_at ASC",
                    (uid_int, now - 86400.0),
                ).fetchall()
                self._raise_if_window_exceeded(
                    u_day_rows, self.corrob_user_daily_limit, 86400.0, now, "Price confirmation"
                )

    @staticmethod
    def _row_to_dict(row) -> Dict[str, Any]:
        price_val = round(float(row[5]), 2)
        d = {
            "id": int(row[0]),
            "icao": row[1],
            "fbo_name": row[2],
            "fuel_type": row[3],
            "service_type": row[4],
            "price": price_val,
            "notes": row[6] or "",
            "reported_at": float(row[7]),
            "reported_iso": row[8],
            "status": row[9],
        }
        if len(row) >= 14:
            raw_nat_p = row[10]
            nat_cur = str(row[11] or "USD").strip().upper() or "USD"
            nat_unit = str(row[12] or "gal").strip() or "gal"
            raw_fx = row[13]
            d["native_price"] = round(float(raw_nat_p), 3) if raw_nat_p is not None else price_val
            d["native_currency"] = nat_cur
            d["native_unit"] = nat_unit
            d["fx_usd_cad"] = round(float(raw_fx), 4) if raw_fx is not None else None
        else:
            d["native_price"] = price_val
            d["native_currency"] = "USD"
            d["native_unit"] = "gal"
            d["fx_usd_cad"] = None
        if len(row) >= 18:
            d["baseline_price"] = round(float(row[14]), 2) if row[14] is not None else None
            d["baseline_quote_date"] = row[15] or ""
            d["quarantine_reason"] = row[16] or ""
            d["corroboration_count"] = int(row[17] or 0)
            d["needed_confirmations"] = PILOT_REPORT_QUARANTINE_MIN_CONFIRMATIONS
        return d

    @staticmethod
    def _admin_row_to_dict(row) -> Dict[str, Any]:
        d = PilotReportStore._row_to_dict(row[:18])
        d["reporter_user_id"] = int(row[18]) if len(row) > 18 and row[18] is not None else None
        d["reporter_email"] = str(row[19] or "") if len(row) > 19 else ""
        d["promoted_at"] = float(row[20]) if len(row) > 20 and row[20] is not None else None
        return d

    def submit_report(
        self,
        icao: str,
        fuel_type: str,
        service_type: str,
        price: Any,
        fbo_name: str = "",
        notes: str = "",
        ip: str = "unknown",
        is_admin: bool = False,
        user_id: Optional[int] = None,
        reporter_email: str = "",
        baseline: Optional[Dict[str, Any]] = None,
        airport_no_fuel: bool = False,
        native_price: Any = None,
        native_currency: Optional[str] = None,
        native_unit: Optional[str] = None,
        fx_usd_cad: Any = None,
        currency: Optional[str] = None,
        unit: Optional[str] = None,
        country: Optional[str] = None,
        is_private: bool = False,
    ) -> Dict[str, Any]:
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            raise ValueError("Invalid airport ICAO code.")

        norm_fuel = _normalize_fuel_grade(fuel_type)
        if not norm_fuel:
            raise ValueError(f"Unsupported fuel type. Choose one of: {', '.join(VALID_FUEL_TYPES)}.")

        norm_service = _normalize_service(service_type)
        eff_currency, eff_unit = normalize_currency_and_unit(
            native_currency if native_currency is not None else currency,
            native_unit if native_unit is not None else unit,
        )

        if eff_currency == "CAD" and eff_unit == "L":
            raw_native = native_price if native_price is not None else price
            if isinstance(raw_native, bool):
                raise ValueError("Price must be a valid dollar amount.")
            try:
                nat_val_f = float(raw_native)
            except (TypeError, ValueError):
                raise ValueError("Price must be a valid dollar amount.")
            if not math.isfinite(nat_val_f):
                raise ValueError("Price must be a valid dollar amount.")
            stored_native_price = round(nat_val_f, 3)
            if not (PILOT_REPORT_MIN_PRICE_CAD_L <= stored_native_price <= PILOT_REPORT_MAX_PRICE_CAD_L):
                raise ValueError(
                    f"Price must be between CA${PILOT_REPORT_MIN_PRICE_CAD_L:.2f} and CA${PILOT_REPORT_MAX_PRICE_CAD_L:.2f}/L."
                )
            if fx_usd_cad is not None:
                if isinstance(fx_usd_cad, bool):
                    raise ValueError("Invalid FX exchange rate.")
                try:
                    fx_rate_f = float(fx_usd_cad)
                except (TypeError, ValueError):
                    raise ValueError("Invalid FX exchange rate.")
                if not math.isfinite(fx_rate_f) or not (0.80 <= fx_rate_f <= 2.50):
                    raise ValueError("FX exchange rate out of valid range.")
            else:
                fx_rate_f = float(DEFAULT_USD_CAD_RATE)
            stored_fx_usd_cad: Optional[float] = round(fx_rate_f, 4)
            price_val = round(float(cad_per_litre_to_usd_per_gal(stored_native_price, fx_rate_f)), 2)
            if not (PILOT_REPORT_MIN_PRICE <= price_val <= PILOT_REPORT_MAX_PRICE):
                raise ValueError(
                    f"Converted price (${price_val:.2f}/gal) must be between ${PILOT_REPORT_MIN_PRICE:.2f} and ${PILOT_REPORT_MAX_PRICE:.2f}/gal."
                )
        else:
            if isinstance(price, bool):
                raise ValueError("Price must be a valid dollar amount.")
            try:
                price_f = float(price)
            except (TypeError, ValueError):
                raise ValueError("Price must be a valid dollar amount.")
            if not math.isfinite(price_f):
                raise ValueError("Price must be a valid dollar amount.")
            price_val = round(price_f, 2)
            if not (PILOT_REPORT_MIN_PRICE <= price_val <= PILOT_REPORT_MAX_PRICE):
                raise ValueError(
                    f"Price must be between ${PILOT_REPORT_MIN_PRICE:.2f} and ${PILOT_REPORT_MAX_PRICE:.2f}/gal."
                )
            if native_price is not None and not isinstance(native_price, bool):
                try:
                    np_f = float(native_price)
                    stored_native_price = round(np_f, 3) if math.isfinite(np_f) else price_val
                except (TypeError, ValueError):
                    stored_native_price = price_val
            else:
                stored_native_price = price_val
            if fx_usd_cad is not None and not isinstance(fx_usd_cad, bool):
                try:
                    fx_f = float(fx_usd_cad)
                    stored_fx_usd_cad = round(fx_f, 4) if (math.isfinite(fx_f) and 0.80 <= fx_f <= 2.50) else None
                except (TypeError, ValueError):
                    stored_fx_usd_cad = None
            else:
                stored_fx_usd_cad = None

        default_fbo = (
            "Airpark / Self-Serve"
            if is_private
            else ("Local Fuel / Self-Serve" if str(country or "").strip().upper() == "CA" else "Pilot Reported Pump")
        )
        clean_fbo = _strip_html(fbo_name)[:80] or default_fbo
        clean_notes = _strip_html(notes)[:160]
        ip_hash = self._hash_ip(ip)
        now = time.time()
        reported_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        clean_reporter_email = str(reporter_email or "").strip().lower()[:254]
        canon_reporter_email = _canonical_sybil_email(clean_reporter_email)
        uid_int = int(user_id) if user_id is not None else None

        quarantine, q_reason = should_quarantine_price(
            baseline,
            price_val,
            is_admin=is_admin,
            airport_no_fuel=airport_no_fuel,
        )
        base_price_val = round(float(baseline["baseline_price"]), 2) if (baseline and baseline.get("baseline_price") is not None) else None
        base_qdate_val = str(baseline.get("baseline_quote_date") or "")[:40] if baseline else ""

        with self._write_tx() as conn:
            if not is_admin:
                self._check_submit_rate_limits_tx(
                    conn, ip_hash, uid_int, clean_icao, norm_fuel, norm_service, now
                )

            # Check if a DIFFERENT pilot already has a matching quarantined report -> auto-corroborate & promote!
            cutoff = now - self.ttl_seconds
            q_matches = conn.execute(
                f"SELECT {_FULL_REPORT_COLS}, reporter_user_id, reporter_email, reporter_ip_hash "
                "FROM pilot_reports "
                "WHERE icao = ? AND fuel_type = ? AND service_type = ? AND status = 'quarantined' AND reported_at >= ? "
                "ORDER BY reported_at DESC",
                (clean_icao, norm_fuel, norm_service, cutoff),
            ).fetchall()

            for qrow in q_matches:
                q_price = float(qrow[5])
                if abs(q_price - price_val) > PILOT_REPORT_QUARANTINE_TOLERANCE:
                    continue
                q_uid = qrow[18]
                q_email = str(qrow[19] or "").strip().lower()
                q_canon_email = _canonical_sybil_email(q_email)
                q_ip = str(qrow[20] or "")
                same_person = (
                    (uid_int is not None and q_uid is not None and int(q_uid) == uid_int)
                    or bool(canon_reporter_email and q_canon_email and canon_reporter_email == q_canon_email)
                    or bool(q_ip and ip_hash and q_ip == ip_hash)
                )
                if same_person:
                    continue

                q_id = int(qrow[0])
                existing_corrobs = conn.execute(
                    "SELECT confirmer_user_id, confirmer_email, confirmer_ip_hash "
                    "FROM pilot_report_corroborations WHERE report_id = ?",
                    (q_id,),
                ).fetchall()
                already = any(
                    (uid_int is not None and c_uid is not None and int(c_uid) == uid_int)
                    or bool(canon_reporter_email and _canonical_sybil_email(c_email or "") == canon_reporter_email)
                    or bool(c_ip and ip_hash and str(c_ip) == ip_hash)
                    for c_uid, c_email, c_ip in existing_corrobs
                )
                if not already:
                    if not is_admin:
                        self._check_corroborate_rate_limits_tx(conn, ip_hash, uid_int, now)
                    conn.execute(
                        "INSERT INTO pilot_report_corroborations "
                        "(report_id, confirmer_user_id, confirmer_email, confirmer_ip_hash, confirmed_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (q_id, uid_int, clean_reporter_email, ip_hash, now),
                    )
                    new_corrob = int(qrow[17] or 0) + 1
                    promote = is_admin or new_corrob >= PILOT_REPORT_QUARANTINE_MIN_CONFIRMATIONS
                    new_status = "active" if promote else "quarantined"
                    conn.execute(
                        "UPDATE pilot_reports SET corroboration_count = ?, status = ?, promoted_at = ? WHERE id = ?",
                        (new_corrob, new_status, now if promote else None, q_id),
                    )
                    if promote:
                        self._clear_no_fuel_flags_tx(conn, clean_icao)
                    promoted_dict = self._row_to_dict(qrow[:18])
                    promoted_dict["status"] = new_status
                    promoted_dict["quarantine_reason"] = "" if promote else (qrow[16] or "")
                    promoted_dict["corroboration_count"] = new_corrob
                    promoted_dict["promoted_by_consensus"] = promote
                    return promoted_dict

            # Supersede any prior quarantined draft from this same user for the same (icao, fuel, service)
            if uid_int is not None:
                conn.execute(
                    "UPDATE pilot_reports SET status = 'superseded' "
                    "WHERE reporter_user_id = ? AND icao = ? AND fuel_type = ? AND service_type = ? AND status = 'quarantined'",
                    (uid_int, clean_icao, norm_fuel, norm_service),
                )

            initial_status = "quarantined" if quarantine else "active"
            cur = conn.execute(
                "INSERT INTO pilot_reports "
                "(icao, fbo_name, fuel_type, service_type, price, notes, reporter_ip_hash, reporter_user_id, reporter_email, "
                "reported_at, reported_iso, status, baseline_price, baseline_quote_date, quarantine_reason, corroboration_count, promoted_at, "
                "native_price, native_currency, native_unit, fx_usd_cad) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
                (
                    clean_icao,
                    clean_fbo,
                    norm_fuel,
                    norm_service,
                    price_val,
                    clean_notes,
                    ip_hash,
                    uid_int,
                    clean_reporter_email,
                    now,
                    reported_iso,
                    initial_status,
                    base_price_val,
                    base_qdate_val,
                    q_reason,
                    now if initial_status == "active" else None,
                    stored_native_price,
                    eff_currency,
                    eff_unit,
                    stored_fx_usd_cad,
                ),
            )
            new_id = cur.lastrowid
            if initial_status == "active":
                self._clear_no_fuel_flags_tx(conn, clean_icao)

        return {
            "id": int(new_id),
            "icao": clean_icao,
            "fbo_name": clean_fbo,
            "fuel_type": norm_fuel,
            "service_type": norm_service,
            "price": price_val,
            "native_price": stored_native_price,
            "native_currency": eff_currency,
            "native_unit": eff_unit,
            "fx_usd_cad": stored_fx_usd_cad,
            "notes": clean_notes,
            "reported_at": now,
            "reported_iso": reported_iso,
            "status": initial_status,
            "baseline_price": base_price_val,
            "baseline_quote_date": base_qdate_val,
            "quarantine_reason": q_reason,
            "corroboration_count": 0,
            "needed_confirmations": PILOT_REPORT_QUARANTINE_MIN_CONFIRMATIONS,
            "promoted_by_consensus": False,
        }

    @staticmethod
    def _clear_no_fuel_flags_tx(conn: sqlite3.Connection, clean_icao: str) -> None:
        clear_keys = list({
            k
            for k in (
                clean_icao,
                clean_icao[1:] if clean_icao.startswith("K") and len(clean_icao) == 4 else f"K{clean_icao}" if len(clean_icao) == 3 else "",
            )
            if k
        })
        try:
            placeholders = ",".join("?" for _ in clear_keys)
            conn.execute(
                f"DELETE FROM warmer_no_fuel_flags WHERE icao IN ({placeholders})",
                tuple(clear_keys),
            )
        except Exception:
            pass

    def corroborate_report(
        self,
        report_id: int,
        confirmer_user_id: Optional[int],
        confirmer_email: str = "",
        ip: str = "unknown",
        is_admin: bool = False,
        expected_icao: Optional[str] = None,
    ) -> Tuple[Dict[str, Any], bool]:
        """Confirm/corroborate a quarantined pilot report and promote it when consensus is reached."""
        now = time.time()
        cutoff = now - self.ttl_seconds
        ip_hash = self._hash_ip(ip)
        clean_email = str(confirmer_email or "").strip().lower()[:254]
        canon_email = _canonical_sybil_email(clean_email)
        uid_int = int(confirmer_user_id) if confirmer_user_id is not None else None
        clean_expected_icao = (
            re.sub(r"[^A-Z0-9]", "", str(expected_icao).upper().strip())
            if expected_icao is not None
            else None
        )

        with self._write_tx() as conn:
            row = conn.execute(
                f"SELECT {_FULL_REPORT_COLS}, reporter_user_id, reporter_email, reporter_ip_hash "
                "FROM pilot_reports WHERE id = ?",
                (int(report_id),),
            ).fetchone()
            if not row:
                raise LookupError("Pending report not found.")
            if clean_expected_icao is not None:
                row_icao = re.sub(r"[^A-Z0-9]", "", str(row[1] or "").upper().strip())
                if not clean_expected_icao or row_icao != clean_expected_icao:
                    raise ValueError("Report does not belong to that airport.")
            if row[9] != "quarantined":
                raise ValueError(f"Report is no longer pending (status: {row[9]}).")
            if float(row[7]) < cutoff:
                conn.execute("UPDATE pilot_reports SET status = 'expired' WHERE id = ?", (int(report_id),))
                raise ValueError("This pending report has expired.")

            if not is_admin:
                rep_uid = row[18]
                rep_email = str(row[19] or "").strip().lower()
                rep_canon_email = _canonical_sybil_email(rep_email)
                rep_ip = str(row[20] or "")
                is_self = (
                    (uid_int is not None and rep_uid is not None and int(rep_uid) == uid_int)
                    or bool(canon_email and rep_canon_email and canon_email == rep_canon_email)
                    or bool(rep_ip and ip_hash and rep_ip == ip_hash)
                )
                if is_self:
                    raise ValueError("You cannot confirm your own pending report — another pilot must confirm it.")

                existing_corrobs = conn.execute(
                    "SELECT confirmer_user_id, confirmer_email, confirmer_ip_hash "
                    "FROM pilot_report_corroborations WHERE report_id = ?",
                    (int(report_id),),
                ).fetchall()
                dup = any(
                    (uid_int is not None and c_uid is not None and int(c_uid) == uid_int)
                    or bool(canon_email and _canonical_sybil_email(c_email or "") == canon_email)
                    or bool(c_ip and ip_hash and str(c_ip) == ip_hash)
                    for c_uid, c_email, c_ip in existing_corrobs
                )
                if dup:
                    raise ValueError("You have already confirmed this pending report.")

                self._check_corroborate_rate_limits_tx(conn, ip_hash, uid_int, now)

            conn.execute(
                "INSERT INTO pilot_report_corroborations "
                "(report_id, confirmer_user_id, confirmer_email, confirmer_ip_hash, confirmed_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (int(report_id), uid_int, clean_email, ip_hash, now),
            )
            new_count = int(row[17] or 0) + 1
            promoted = bool(is_admin or new_count >= PILOT_REPORT_QUARANTINE_MIN_CONFIRMATIONS)
            new_status = "active" if promoted else "quarantined"
            conn.execute(
                "UPDATE pilot_reports SET corroboration_count = ?, status = ?, promoted_at = ? WHERE id = ?",
                (new_count, new_status, now if promoted else None, int(report_id)),
            )
            if promoted:
                self._clear_no_fuel_flags_tx(conn, row[1])

        rep_dict = self._row_to_dict(row[:18])
        rep_dict["corroboration_count"] = new_count
        rep_dict["status"] = new_status
        if promoted:
            rep_dict["quarantine_reason"] = ""
        return rep_dict, promoted

    def get_quarantined_reports_for_icao(
        self,
        icao: str,
        viewer_user_id: Optional[int] = None,
        viewer_email: str = "",
        include_reporter_email: bool = False,
    ) -> List[Dict[str, Any]]:
        """Return pending quarantined reports for an airport (never exposing reporter PII unless admin-requested)."""
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            return []
        cutoff = time.time() - self.ttl_seconds
        v_uid = int(viewer_user_id) if viewer_user_id is not None else None
        v_email = str(viewer_email or "").strip().lower()
        v_canon = _canonical_sybil_email(v_email)

        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT {_FULL_REPORT_COLS}, reporter_user_id, reporter_email "
                "FROM pilot_reports WHERE icao = ? AND status = 'quarantined' AND reported_at >= ? "
                "ORDER BY reported_at DESC, id DESC",
                (clean_icao, cutoff),
            ).fetchall()
            confirmed_ids = set()
            if v_uid is not None and rows:
                rids = [int(r[0]) for r in rows]
                ph = ",".join("?" for _ in rids)
                crows = conn.execute(
                    f"SELECT report_id FROM pilot_report_corroborations WHERE confirmer_user_id = ? AND report_id IN ({ph})",
                    (v_uid, *rids),
                ).fetchall()
                confirmed_ids = {int(cr[0]) for cr in crows}
        finally:
            conn.close()

        out: List[Dict[str, Any]] = []
        for row in rows:
            rep = self._row_to_dict(row[:18])
            rep_uid = row[18]
            rep_email = str(row[19] or "").strip().lower()
            rep_canon = _canonical_sybil_email(rep_email)
            is_mine = bool(
                (v_uid is not None and rep_uid is not None and int(rep_uid) == v_uid)
                or (v_email and rep_email and v_email == rep_email)
            )
            is_same_sybil = bool(v_canon and rep_canon and v_canon == rep_canon)
            already_confirmed = rep["id"] in confirmed_ids
            rep["is_mine"] = is_mine
            rep["already_confirmed"] = already_confirmed
            rep["can_confirm"] = (
                True
                if include_reporter_email
                else bool(not is_mine and not is_same_sybil and not already_confirmed)
            )
            if include_reporter_email:
                rep["reporter_email"] = rep_email
            out.append(rep)
        return out

    def get_user_quarantined_reports(
        self,
        user_id: Optional[int],
        email: str = "",
    ) -> List[Dict[str, Any]]:
        """Return all unexpired quarantined reports authored by a specific signed-in user."""
        if user_id is None and not email:
            return []
        cutoff = time.time() - self.ttl_seconds
        clean_email = str(email or "").strip().lower()
        conn = self._connect()
        try:
            if user_id is not None:
                rows = conn.execute(
                    f"SELECT {_FULL_REPORT_COLS} "
                    "FROM pilot_reports "
                    "WHERE (reporter_user_id = ? OR (reporter_email != '' AND reporter_email = ?)) "
                    "AND status = 'quarantined' AND reported_at >= ? "
                    "ORDER BY reported_at DESC, id DESC",
                    (int(user_id), clean_email, cutoff),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_FULL_REPORT_COLS} "
                    "FROM pilot_reports "
                    "WHERE reporter_email = ? AND status = 'quarantined' AND reported_at >= ? "
                    "ORDER BY reported_at DESC, id DESC",
                    (clean_email, cutoff),
                ).fetchall()
        finally:
            conn.close()

        seen = set()
        results: List[Dict[str, Any]] = []
        for row in rows:
            rep = self._row_to_dict(row)
            key = (rep["icao"], rep["fuel_type"], rep["service_type"])
            if key not in seen:
                seen.add(key)
                results.append(rep)
        return results

    def reconcile_quarantined_with_feed(
        self,
        icao: str,
        feed_apt: Dict[str, Any],
    ) -> Dict[str, int]:
        """
        Reconcile quarantined pilot reports for an airport when the background warmer
        fetches a fresh AirNav/feed record:
          - If feed now matches the quarantined price (±$0.05) -> status='confirmed_by_feed'.
          - If feed quote date advanced past both baseline_quote_date and reported_at -> status='superseded'.
        """
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao or not isinstance(feed_apt, dict):
            return {"confirmed_by_feed": 0, "superseded": 0}

        now = time.time()
        cutoff = now - self.ttl_seconds
        confirmed_n = 0
        superseded_n = 0

        with self._write_tx() as conn:
            rows = conn.execute(
                "SELECT id, fuel_type, service_type, price, reported_at, baseline_quote_date "
                "FROM pilot_reports WHERE icao = ? AND status = 'quarantined' AND reported_at >= ?",
                (clean_icao, cutoff),
            ).fetchall()
            if not rows:
                return {"confirmed_by_feed": 0, "superseded": 0}

            for row in rows:
                rid, ftype, stype, q_price, rep_at, base_qdate = row
                new_base = evaluate_airnav_baseline(feed_apt, ftype, stype, now_ts=now)
                if not new_base:
                    continue
                if abs(float(new_base["baseline_price"]) - float(q_price)) <= PILOT_REPORT_QUARANTINE_TOLERANCE:
                    conn.execute(
                        "UPDATE pilot_reports SET status = 'confirmed_by_feed', promoted_at = ? WHERE id = ?",
                        (now, int(rid)),
                    )
                    confirmed_n += 1
                    continue

                new_ts = new_base.get("baseline_quote_ts")
                old_ts = _parse_quote_timestamp(base_qdate, now_ts=now) if base_qdate else None
                if (
                    new_ts is not None
                    and new_ts > float(rep_at) + 12 * 3600
                    and (old_ts is None or new_ts > old_ts + 12 * 3600)
                ):
                    conn.execute(
                        "UPDATE pilot_reports SET status = 'superseded' WHERE id = ?",
                        (int(rid),),
                    )
                    superseded_n += 1

        return {"confirmed_by_feed": confirmed_n, "superseded": superseded_n}

    def get_active_reports_for_icao(self, icao: str) -> List[Dict[str, Any]]:
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            return []
        cutoff = time.time() - self.ttl_seconds
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT {_BASE_REPORT_COLS} "
                "FROM pilot_reports WHERE icao = ? AND status = 'active' AND reported_at >= ? "
                "ORDER BY reported_at DESC, id DESC",
                (clean_icao, cutoff),
            ).fetchall()
        finally:
            conn.close()

        seen = set()
        deduped: List[Dict[str, Any]] = []
        for row in rows:
            rep = self._row_to_dict(row)
            key = (rep["fbo_name"].lower(), rep["fuel_type"], rep["service_type"])
            if key not in seen:
                seen.add(key)
                deduped.append(rep)
        return deduped

    def get_all_active_reports_by_icao(self) -> Dict[str, List[Dict[str, Any]]]:
        cutoff = time.time() - self.ttl_seconds
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT {_BASE_REPORT_COLS} "
                "FROM pilot_reports WHERE status = 'active' AND reported_at >= ? "
                "ORDER BY reported_at DESC, id DESC",
                (cutoff,),
            ).fetchall()
        finally:
            conn.close()

        grouped: Dict[str, List[Dict[str, Any]]] = {}
        seen_per_icao: Dict[str, set] = {}
        for row in rows:
            rep = self._row_to_dict(row)
            icao = rep["icao"]
            seen = seen_per_icao.setdefault(icao, set())
            key = (rep["fbo_name"].lower(), rep["fuel_type"], rep["service_type"])
            if key not in seen:
                seen.add(key)
                grouped.setdefault(icao, []).append(rep)
        return grouped

    def get_report_by_id(self, report_id: int) -> Optional[Dict[str, Any]]:
        """Fetch a single pilot report by primary key (includes admin metadata)."""
        try:
            rid = int(report_id)
        except (TypeError, ValueError):
            return None
        conn = self._connect()
        try:
            row = conn.execute(
                f"SELECT {_ADMIN_REPORT_COLS} FROM pilot_reports WHERE id = ?",
                (rid,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return None
        return self._admin_row_to_dict(row)

    def list_reports(
        self,
        status: str = "all",
        icao: Optional[str] = None,
        limit: int = 150,
        q: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        """List recent non-expired active/quarantined pilot reports with status counts for admin triage."""
        norm_status = str(status or "all").strip().lower()
        if norm_status == "pending":
            norm_status = "quarantined"
        if norm_status not in ("all", "active", "quarantined"):
            norm_status = "all"

        clean_icao = re.sub(r"[^A-Z0-9]", "", str(icao or "").upper().strip()) if icao else ""
        safe_limit = max(1, min(300, int(limit or 150)))
        cutoff = time.time() - self.ttl_seconds

        conn = self._connect()
        try:
            count_where = ["status IN ('active', 'quarantined')", "reported_at >= ?"]
            count_params: List[Any] = [cutoff]
            if clean_icao:
                count_where.append("icao = ?")
                count_params.append(clean_icao)
            count_rows = conn.execute(
                f"SELECT status, COUNT(*) FROM pilot_reports WHERE {' AND '.join(count_where)} GROUP BY status",
                tuple(count_params),
            ).fetchall()

            active_cnt = 0
            quarantined_cnt = 0
            for st_val, cnt_val in count_rows:
                if st_val == "active":
                    active_cnt = int(cnt_val or 0)
                elif st_val == "quarantined":
                    quarantined_cnt = int(cnt_val or 0)
            counts = {
                "all": active_cnt + quarantined_cnt,
                "active": active_cnt,
                "quarantined": quarantined_cnt,
            }

            where = ["reported_at >= ?"]
            params: List[Any] = [cutoff]
            if norm_status == "all":
                where.append("status IN ('active', 'quarantined')")
            else:
                where.append("status = ?")
                params.append(norm_status)
            if clean_icao:
                where.append("icao = ?")
                params.append(clean_icao)
            clean_q = str(q or "").strip().lower()
            if clean_q:
                needle = f"%{clean_q}%"
                where.append(
                    "(LOWER(icao) LIKE ? OR LOWER(fbo_name) LIKE ? "
                    "OR LOWER(reporter_email) LIKE ? OR LOWER(notes) LIKE ? OR LOWER(fuel_type) LIKE ?)"
                )
                params.extend([needle, needle, needle, needle, needle])
            params.append(safe_limit)

            rows = conn.execute(
                f"SELECT {_ADMIN_REPORT_COLS} FROM pilot_reports "
                f"WHERE {' AND '.join(where)} "
                "ORDER BY reported_at DESC, id DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        finally:
            conn.close()

        return [self._admin_row_to_dict(r) for r in rows], counts

    def update_report(
        self,
        report_id: int,
        *,
        fbo_name: Optional[str] = None,
        fuel_type: Optional[str] = None,
        service_type: Optional[str] = None,
        price: Optional[float] = None,
        currency: Optional[str] = None,
        unit: Optional[str] = None,
        notes: Optional[str] = None,
        status: Optional[str] = None,
        usd_cad: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Atomically edit fields and/or status on an existing pilot report."""
        try:
            rid = int(report_id)
        except (TypeError, ValueError):
            raise ValueError("Invalid report ID.")

        with self._write_tx() as conn:
            row = conn.execute(
                f"SELECT {_ADMIN_REPORT_COLS} FROM pilot_reports WHERE id = ?",
                (rid,),
            ).fetchone()
            if not row:
                return None

            cur_icao = str(row[1])
            new_fbo = str(row[2])
            new_fuel = str(row[3])
            new_service = str(row[4])
            new_price = round(float(row[5]), 2)
            new_notes = str(row[6] or "")
            new_reported_at = float(row[7])
            new_reported_iso = str(row[8])
            cur_status = str(row[9])
            new_status = cur_status
            new_native_price = round(float(row[10]), 3) if row[10] is not None else new_price
            new_native_currency = str(row[11] or "USD").strip().upper() or "USD"
            new_native_unit = str(row[12] or "gal").strip() or "gal"
            new_fx: Optional[float] = round(float(row[13]), 4) if row[13] is not None else None
            new_q_reason = str(row[16] or "")
            new_promoted_at: Optional[float] = float(row[20]) if row[20] is not None else None

            if fbo_name is not None:
                cleaned_fbo = _strip_html(str(fbo_name))[:80]
                if not cleaned_fbo:
                    raise ValueError("FBO / pump name cannot be empty.")
                new_fbo = cleaned_fbo

            if fuel_type is not None:
                norm_fuel = _normalize_fuel_grade(str(fuel_type))
                if not norm_fuel:
                    raise ValueError(
                        f"Unsupported fuel type. Choose one of: {', '.join(VALID_FUEL_TYPES)}."
                    )
                new_fuel = norm_fuel

            if service_type is not None:
                raw_svc = str(service_type).strip()
                if not raw_svc:
                    raise ValueError("Service type cannot be empty.")
                new_service = _normalize_service(raw_svc)

            if notes is not None:
                new_notes = _strip_html(str(notes))[:160]

            if price is not None:
                if currency is None and unit is None:
                    eff_cur, eff_unit = normalize_currency_and_unit(
                        new_native_currency, new_native_unit
                    )
                else:
                    eff_cur, eff_unit = normalize_currency_and_unit(currency, unit)

                if isinstance(price, bool):
                    raise ValueError("Price must be a valid dollar amount.")
                try:
                    price_f = float(price)
                except (TypeError, ValueError):
                    raise ValueError("Price must be a valid dollar amount.")
                if not math.isfinite(price_f):
                    raise ValueError("Price must be a valid dollar amount.")

                if eff_cur == "CAD" and eff_unit == "L":
                    nat_val = round(price_f, 3)
                    if not (PILOT_REPORT_MIN_PRICE_CAD_L <= nat_val <= PILOT_REPORT_MAX_PRICE_CAD_L):
                        raise ValueError(
                            f"Price must be between CA${PILOT_REPORT_MIN_PRICE_CAD_L:.2f} "
                            f"and CA${PILOT_REPORT_MAX_PRICE_CAD_L:.2f}/L."
                        )
                    if usd_cad is not None:
                        if isinstance(usd_cad, bool):
                            raise ValueError("Invalid FX exchange rate.")
                        try:
                            fx_rate_f = float(usd_cad)
                        except (TypeError, ValueError):
                            raise ValueError("Invalid FX exchange rate.")
                        if not math.isfinite(fx_rate_f) or not (0.80 <= fx_rate_f <= 2.50):
                            raise ValueError("FX exchange rate out of valid range.")
                    elif new_fx is not None and 0.80 <= new_fx <= 2.50:
                        fx_rate_f = float(new_fx)
                    else:
                        fx_rate_f = float(DEFAULT_USD_CAD_RATE)
                    usd_val = round(float(cad_per_litre_to_usd_per_gal(nat_val, fx_rate_f)), 2)
                    if not (PILOT_REPORT_MIN_PRICE <= usd_val <= PILOT_REPORT_MAX_PRICE):
                        raise ValueError(
                            f"Converted price (${usd_val:.2f}/gal) must be between "
                            f"${PILOT_REPORT_MIN_PRICE:.2f} and ${PILOT_REPORT_MAX_PRICE:.2f}/gal."
                        )
                    new_price = usd_val
                    new_native_price = nat_val
                    new_native_currency = "CAD"
                    new_native_unit = "L"
                    new_fx = round(fx_rate_f, 4)
                else:
                    usd_val = round(price_f, 2)
                    if not (PILOT_REPORT_MIN_PRICE <= usd_val <= PILOT_REPORT_MAX_PRICE):
                        raise ValueError(
                            f"Price must be between ${PILOT_REPORT_MIN_PRICE:.2f} "
                            f"and ${PILOT_REPORT_MAX_PRICE:.2f}/gal."
                        )
                    new_price = usd_val
                    new_native_price = usd_val
                    new_native_currency = "USD"
                    new_native_unit = "gal"
                    new_fx = None
            elif currency is not None or unit is not None:
                normalize_currency_and_unit(currency, unit)

            now = time.time()
            if status is not None:
                norm_st = str(status).strip().lower()
                if norm_st not in VALID_ADMIN_REPORT_STATUSES:
                    raise ValueError("Status must be 'active' or 'quarantined'.")
                new_status = norm_st
                if new_status == "active":
                    new_q_reason = ""
                    if cur_status != "active" or new_promoted_at is None:
                        new_promoted_at = now
                    if new_reported_at < now - self.ttl_seconds:
                        new_reported_at = now
                        new_reported_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
                else:
                    new_promoted_at = None
                    if not new_q_reason:
                        new_q_reason = "Held for admin review."

            conn.execute(
                "UPDATE pilot_reports SET "
                "fbo_name = ?, fuel_type = ?, service_type = ?, price = ?, notes = ?, "
                "reported_at = ?, reported_iso = ?, status = ?, "
                "native_price = ?, native_currency = ?, native_unit = ?, fx_usd_cad = ?, "
                "quarantine_reason = ?, promoted_at = ? "
                "WHERE id = ?",
                (
                    new_fbo,
                    new_fuel,
                    new_service,
                    new_price,
                    new_notes,
                    new_reported_at,
                    new_reported_iso,
                    new_status,
                    new_native_price,
                    new_native_currency,
                    new_native_unit,
                    new_fx,
                    new_q_reason,
                    new_promoted_at,
                    rid,
                ),
            )
            if new_status == "active":
                self._clear_no_fuel_flags_tx(conn, cur_icao)

            updated_row = conn.execute(
                f"SELECT {_ADMIN_REPORT_COLS} FROM pilot_reports WHERE id = ?",
                (rid,),
            ).fetchone()

        return self._admin_row_to_dict(updated_row) if updated_row else None

    def remove_report(self, report_id: int) -> Optional[str]:
        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT icao FROM pilot_reports WHERE id = ?",
                (int(report_id),),
            ).fetchone()
            if not row:
                return None
            conn.execute(
                "DELETE FROM pilot_report_corroborations WHERE report_id = ?",
                (int(report_id),),
            )
            conn.execute(
                "DELETE FROM pilot_reports WHERE id = ?",
                (int(report_id),),
            )
            return row[0]

    def get_stats(self) -> Dict[str, Any]:
        now = time.time()
        cutoff = now - self.ttl_seconds
        conn = self._connect()
        try:
            active_reports = conn.execute(
                "SELECT COUNT(*) FROM pilot_reports WHERE status = 'active' AND reported_at >= ?",
                (cutoff,),
            ).fetchone()[0]
            airports_with_reports = conn.execute(
                "SELECT COUNT(DISTINCT icao) FROM pilot_reports WHERE status = 'active' AND reported_at >= ?",
                (cutoff,),
            ).fetchone()[0]
            reports_24h = conn.execute(
                "SELECT COUNT(*) FROM pilot_reports WHERE status = 'active' AND reported_at >= ?",
                (now - 86400.0,),
            ).fetchone()[0]
            quarantined_reports = conn.execute(
                "SELECT COUNT(*) FROM pilot_reports WHERE status = 'quarantined' AND reported_at >= ?",
                (cutoff,),
            ).fetchone()[0]
            total_reports = conn.execute("SELECT COUNT(*) FROM pilot_reports").fetchone()[0]
        finally:
            conn.close()

        return {
            "active_reports": int(active_reports),
            "quarantined_reports": int(quarantined_reports),
            "airports_with_reports": int(airports_with_reports),
            "reports_24h": int(reports_24h),
            "total_reports": int(total_reports),
            "ttl_days": round(self.ttl_seconds / 86400.0, 1),
        }


def merge_pilot_reports_into_airport(
    apt: Dict[str, Any],
    reports: Optional[List[Dict[str, Any]]],
    personal_quarantined: Optional[List[Dict[str, Any]]] = None,
    include_reporter_email: bool = False,
) -> Dict[str, Any]:
    """
    Idempotently merge active pilot reports onto an airport dict without mutating
    the underlying AirNav FBO records.

    When personal_quarantined is provided (ONLY for the reporting pilot's own response,
    never stored in shared catalog/cache), overlays their pending quarantined prices so
    they see their exact reported value even if higher or lower than AirNav.
    """
    merged = dict(apt)
    personal_list = personal_quarantined or []
    personal_override_keys = {
        (_normalize_fuel_grade(r.get("fuel_type") or ""), _normalize_service(r.get("service_type") or ""))
        for r in personal_list
    }

    base_fbos = []
    for fbo in merged.get("fbos") or []:
        if not isinstance(fbo, dict) or fbo.get("pilot_reported"):
            continue
        fbo_copy = dict(fbo)
        if personal_override_keys and isinstance(fbo_copy.get("fuels"), dict):
            kept_fuels = {}
            for fk, fobj in fbo_copy["fuels"].items():
                if not isinstance(fobj, dict):
                    continue
                pair = (_normalize_fuel_grade(fobj.get("type") or ""), _normalize_service(fobj.get("service") or ""))
                if pair in personal_override_keys:
                    continue
                kept_fuels[fk] = fobj
            fbo_copy["fuels"] = kept_fuels
        base_fbos.append(fbo_copy)

    active = reports or []
    combined_input = list(personal_list) + list(active)
    pilot_fbos: List[Dict[str, Any]] = []
    if combined_input:
        by_fbo: Dict[Tuple[str, bool], List[Dict[str, Any]]] = {}
        for rep in combined_input:
            is_q = rep.get("status") == "quarantined"
            fname = rep.get("fbo_name") or "Pilot Reported Pump"
            by_fbo.setdefault((fname, is_q), []).append(rep)

        for (fname, is_q), reps in by_fbo.items():
            fuels_dict: Dict[str, Any] = {}
            newest_iso = ""
            extra_notes = []
            for rep in reps:
                fkey, flabel = _canonical_fuel_key_and_label(rep["fuel_type"], rep["service_type"])
                fuel_entry: Dict[str, Any] = {
                    "price": round(float(rep["price"]), 2),
                    "type": rep["fuel_type"],
                    "service": rep["service_type"],
                    "label": flabel,
                    "pilot_reported": True,
                    "quarantined": is_q,
                    "reported_at": rep["reported_iso"],
                    "notes": str(rep.get("notes") or ""),
                }
                if rep.get("id") is not None:
                    fuel_entry["report_id"] = int(rep["id"])
                if include_reporter_email and rep.get("reporter_email"):
                    fuel_entry["reported_by_email"] = str(rep["reporter_email"])
                if rep.get("native_price") is not None:
                    fuel_entry["native_price"] = round(float(rep["native_price"]), 3)
                if rep.get("native_currency"):
                    fuel_entry["native_currency"] = rep["native_currency"]
                if rep.get("native_unit"):
                    fuel_entry["native_unit"] = rep["native_unit"]
                if rep.get("fx_usd_cad") is not None:
                    fuel_entry["fx_usd_cad"] = round(float(rep["fx_usd_cad"]), 4)
                fuels_dict[fkey] = fuel_entry
                if rep["reported_iso"] > newest_iso:
                    newest_iso = rep["reported_iso"]
                if rep.get("notes") and rep["notes"] not in extra_notes:
                    extra_notes.append(rep["notes"])

            note_parts = ["Your Pending Report (awaiting confirmation)" if is_q else "Pilot Reported"]
            if newest_iso:
                note_parts.append(f"Reported: {newest_iso[:10]}")
            if extra_notes:
                note_parts.append(extra_notes[0])

            pilot_fbos.append({
                "name": fname,
                "brand": "Pending Confirmation" if is_q else "Pilot Reported",
                "phone": "N/A",
                "notes": " • ".join(note_parts),
                "quote_date": newest_iso[:10] if newest_iso else None,
                "pilot_reported": True,
                "quarantined": is_q,
                "fuels": fuels_dict,
            })

    combined_fbos = pilot_fbos + base_fbos
    merged["fbos"] = combined_fbos

    ll_prices: List[float] = []
    piston_prices: List[float] = []
    avail = set()
    for fbo in combined_fbos:
        for _fk, fobj in (fbo.get("fuels") or {}).items():
            if not isinstance(fobj, dict):
                continue
            ftype = fobj.get("type")
            pval = fobj.get("price")
            if ftype and pval is not None:
                avail.add(ftype)
                if ftype not in ("Jet-A", "SAF"):
                    pnum = float(pval)
                    piston_prices.append(pnum)
                    if ftype == "100LL":
                        ll_prices.append(pnum)

    merged["fuels_available"] = sorted(avail)
    best_pool = ll_prices or piston_prices
    merged["best_price"] = round(min(best_pool), 2) if best_pool else None
    if "100LL" in avail:
        merged["primary_fuel"] = "100LL"
    elif piston_prices:
        piston_only = [f for f in merged["fuels_available"] if f not in ("Jet-A", "SAF")]
        merged["primary_fuel"] = piston_only[0] if piston_only else "None"
    else:
        merged["primary_fuel"] = "None"

    if active or personal_list:
        merged["no_fuel_reported"] = False
        merged["has_pilot_reports"] = bool(active)
        merged["pilot_report_count"] = len(active)
        merged["has_personal_quarantined"] = bool(personal_list)
        newest_rep_iso = max(r["reported_iso"] for r in combined_input)
        cur_fetched = merged.get("fetched_at") or ""
        if newest_rep_iso > cur_fetched:
            merged["fetched_at"] = newest_rep_iso
            merged["last_updated"] = newest_rep_iso[:10]
    else:
        merged["has_pilot_reports"] = False
        merged["pilot_report_count"] = 0
        merged["has_personal_quarantined"] = False

    return merged
