#!/usr/bin/env python3
"""
fbo_directory.py
SQLite-backed FBO directory, contact management, outreach email engine,
and tokenized self-service/admin direct fuel price updates for AvGas Map.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
import urllib.parse
from contextlib import contextmanager
from email import policy as email_policy
from email.message import EmailMessage
from html import escape
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

try:
    from .airnav_client import _get_ssl_context
    from .auth import is_smtp_configured, validate_email_address
    from .db import connect_db, get_db_lock, get_default_db_path, hmac_ip_hash
    from .fx import (
        DEFAULT_USD_CAD_RATE,
        cad_per_litre_to_usd_per_gal,
        get_usd_cad_rate,
    )
    from .pilot_reports import (
        _canonical_fuel_key_and_label,
        _normalize_fuel_grade,
        _normalize_service,
        normalize_currency_and_unit,
    )
except ImportError:
    from airnav_client import _get_ssl_context
    from auth import is_smtp_configured, validate_email_address
    from db import connect_db, get_db_lock, get_default_db_path, hmac_ip_hash
    from fx import (
        DEFAULT_USD_CAD_RATE,
        cad_per_litre_to_usd_per_gal,
        get_usd_cad_rate,
    )
    from pilot_reports import (
        _canonical_fuel_key_and_label,
        _normalize_fuel_grade,
        _normalize_service,
        normalize_currency_and_unit,
    )

MIN_FBO_PRICE = 2.00
MAX_FBO_PRICE = 20.00
MIN_FBO_PRICE_CAD_L = 0.50
MAX_FBO_PRICE_CAD_L = 6.00
MAX_PRICE_ENTRIES_PER_UPDATE = 20
DEFAULT_OUTREACH_COOLDOWN_DAYS = 14
DEFAULT_UPDATE_TOKEN_TTL_DAYS = 7
FBO_SUGGESTION_DAILY_LIMIT = 10
FBO_SUGGESTION_WINDOW_SECONDS = 86400.0

CANONICAL_FUEL_PROGRAMS: Tuple[str, ...] = (
    "avfuel",
    "titan",
    "phillips66",
    "worldfuel",
    "aeg",
    "shell",
    "caa",
)

FUEL_PROGRAM_LABELS: Dict[str, str] = {
    "avfuel": "Avfuel",
    "titan": "Titan",
    "phillips66": "Phillips 66",
    "worldfuel": "World Fuel",
    "aeg": "AEG Fuels",
    "shell": "Shell",
    "caa": "CAA Preferred",
}

_FUEL_PROGRAM_ALIASES: Dict[str, str] = {
    "avfuel": "avfuel",
    "avfuel corporation": "avfuel",
    "avfuel pro card": "avfuel",
    "titan": "titan",
    "titan aviation": "titan",
    "titan aviation fuels": "titan",
    "phillips66": "phillips66",
    "phillips 66": "phillips66",
    "phillips 66 aviation": "phillips66",
    "phillips": "phillips66",
    "worldfuel": "worldfuel",
    "world fuel": "worldfuel",
    "world fuel services": "worldfuel",
    "world fuel contract": "worldfuel",
    "ascent": "worldfuel",
    "ascent aviation": "worldfuel",
    "aeg": "aeg",
    "aeg fuels": "aeg",
    "aeg fuel": "aeg",
    "shell": "shell",
    "shell aviation": "shell",
    "aeroshell": "shell",
    "aero shell": "shell",
    "caa": "caa",
    "caa preferred": "caa",
    "corporate aircraft association": "caa",
}

_BRAND_PROGRAM_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("avfuel", re.compile(r"\bavfuel\b", re.IGNORECASE)),
    ("titan", re.compile(r"\btitan\b", re.IGNORECASE)),
    ("phillips66", re.compile(r"\bphillips\s*66\b", re.IGNORECASE)),
    ("worldfuel", re.compile(r"\b(?:world\s*fuel(?:\s*services)?|ascent)\b", re.IGNORECASE)),
    ("aeg", re.compile(r"\baeg(?:\s+fuels?)?\b", re.IGNORECASE)),
    ("shell", re.compile(r"\bshell\b", re.IGNORECASE)),
    ("caa", re.compile(r"\bcaa\b", re.IGNORECASE)),
)


class FBOSuggestionRateLimitError(RuntimeError):
    """Raised when a pilot or IP exceeds the daily FBO suggestion limit."""

    def __init__(self, message: str, retry_after: int = 3600):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after or 1))


def derive_programs_from_brand(brand: str) -> List[str]:
    """Map known FBO fuel brand strings case-insensitively to canonical program keys."""
    if not brand or not isinstance(brand, str):
        return []
    cleaned = re.sub(r"\s+", " ", brand).strip().lower()
    if not cleaned or cleaned in ("independent", "none", "n/a", "unknown", "-"):
        return []
    direct = _FUEL_PROGRAM_ALIASES.get(cleaned)
    if direct:
        return [direct]
    compact = re.sub(r"[^a-z0-9]+", "", cleaned)
    if compact in _FUEL_PROGRAM_ALIASES:
        return [_FUEL_PROGRAM_ALIASES[compact]]
    found = [prog for prog, pat in _BRAND_PROGRAM_PATTERNS if pat.search(cleaned)]
    return [p for p in CANONICAL_FUEL_PROGRAMS if p in found]


def normalize_fuel_programs(programs: Any, brand: str = "") -> List[str]:
    """Normalize a list/set/comma-string/JSON-string of program keys or labels, merged with brand."""
    raw_items: List[Any] = []
    if isinstance(programs, str):
        stripped = programs.strip()
        if stripped:
            parsed_json = None
            if stripped.startswith("["):
                try:
                    parsed_json = json.loads(stripped)
                except Exception:
                    parsed_json = None
            if isinstance(parsed_json, list):
                raw_items = parsed_json
            else:
                raw_items = [part for part in re.split(r"[,;]+", stripped) if part.strip()]
    elif isinstance(programs, (list, tuple, set, frozenset)):
        raw_items = list(programs)

    found: set[str] = set()
    for item in raw_items:
        if item is None or isinstance(item, bool):
            continue
        cleaned = re.sub(r"\s+", " ", str(item)).strip().lower()
        if not cleaned or cleaned in ("independent", "none", "n/a"):
            continue
        mapped = _FUEL_PROGRAM_ALIASES.get(cleaned)
        if not mapped:
            compact = re.sub(r"[^a-z0-9]+", "", cleaned)
            mapped = _FUEL_PROGRAM_ALIASES.get(compact)
        if mapped:
            found.add(mapped)

    if brand:
        found.update(derive_programs_from_brand(str(brand)))

    return [p for p in CANONICAL_FUEL_PROGRAMS if p in found]

# 26 verified Canadian FBO / airport fuel operator contacts from Phase F4.1 discovery audit.
VERIFIED_CA_FBO_SEEDS: Tuple[Dict[str, str], ...] = (
    {
        "icao": "CYAM",
        "name": "Executive Aviation Services",
        "email": "bmackinnon@executiveaviation.ca",
        "website": "https://saultairport.com/",
    },
    {
        "icao": "CYFD",
        "name": "Brantford Municipal Airport",
        "email": "airportinquiries@brantford.ca",
        "website": "https://www.brantford.ca/transportation/brantford-airport/",
    },
    {
        "icao": "CYKF",
        "name": "Waterloo Wellington Flight Centre",
        "email": "info@wwfc.ca",
        "website": "https://wwfc.ca/",
    },
    {
        "icao": "CYPQ",
        "name": "Peterborough Regional Airport",
        "email": "airportcontact@peterborough.ca",
        "website": "https://www.peterborough.ca/business-building-development/airport/",
    },
    {
        "icao": "CYQG",
        "name": "Windsor International Airport",
        "email": "info@yqg.ca",
        "website": "https://flyyqg.ca/",
    },
    {
        "icao": "CYRI",
        "name": "Rivière-du-Loup Airport",
        "email": "service.technique@villerdl.ca",
        "website": "https://villerdl.ca/fr",
    },
    {
        "icao": "CYTA",
        "name": "Pembroke Airport",
        "email": "info@flycyta.ca",
        "website": "https://www.flycyta.ca/",
    },
    {
        "icao": "CYVO",
        "name": "Val-d'Or Airport",
        "email": "info@arvo.qc.ca",
        "website": "https://www.arvo.qc.ca/",
    },
    {
        "icao": "CYYT",
        "name": "St. John's International Airport",
        "email": "marketing@stjohnsairport.com",
        "website": "https://stjohnsairport.com/",
    },
    {
        "icao": "CYZH",
        "name": "Slave Lake Airport",
        "email": "info@slavelakeairport.ca",
        "website": "https://slavelakeairport.com/",
    },
    {
        "icao": "CBS8",
        "name": "Alberni Valley Regional Airport",
        "email": "airports@acrd.bc.ca",
        "website": "https://www.acrd.bc.ca/avra",
    },
    {
        "icao": "CYAZ",
        "name": "Tofino / Long Beach Airport",
        "email": "administration@acrd.bc.ca",
        "website": "https://www.acrd.bc.ca/",
    },
    {
        "icao": "CYBW",
        "name": "Calgary Flying Club",
        "email": "cfcdispatch@calgaryflyingclub.com",
        "website": "https://calgaryflyingclub.com/",
    },
    {
        "icao": "CYCD",
        "name": "Nanaimo Flying Club",
        "email": "fuel@nanaimoflyingclub.org",
        "website": "https://www.nanaimoflyingclub.org/",
    },
    {
        "icao": "CYCG",
        "name": "Castlegar / West Kootenay Regional",
        "email": "apm@castlegar.ca",
        "website": "https://www.wkrairport.ca/",
    },
    {
        "icao": "CYHU",
        "name": "Montréal / Saint-Hubert Airport",
        "email": "administration@metmtl.com",
        "website": "https://metmtl.com/fr",
    },
    {
        "icao": "CYLS",
        "name": "Chartright Air Group (Barrie-Lake Simcoe)",
        "email": "ylsfrontdesk@chartright.com",
        "website": "https://lakesimcoeairport.com/",
    },
    {
        "icao": "CYOO",
        "name": "Oshawa Executive Airport",
        "email": "airport@oshawa.ca",
        "website": "https://www.oshawa.ca/business-development/oshawa-executive-airport/",
    },
    {
        "icao": "CYPK",
        "name": "Pitt Meadows Regional Airport",
        "email": "info@flyypk.ca",
        "website": "https://www.flyypk.ca/",
    },
    {
        "icao": "CYQU",
        "name": "Executive Flight Centre (Grande Prairie)",
        "email": "fuel.yqu@efcaviation.ca",
        "website": "https://grandeprairieairport.com/",
    },
    {
        "icao": "CYRO",
        "name": "Rockcliffe Flying Club",
        "email": "dispatch@rfc.ca",
        "website": "https://www.rfc.ca/",
    },
    {
        "icao": "CYTZ",
        "name": "Billy Bishop Toronto City Airport",
        "email": "bbtca@blackandmcdonald.com",
        "website": "https://www.billybishopairport.com/",
    },
    {
        "icao": "CYYB",
        "name": "North Bay Jack Garland Airport",
        "email": "airportmanager@yyb.ca",
        "website": "https://yyb.ca/",
    },
    {
        "icao": "CZBA",
        "name": "Burlington Executive Airpark",
        "email": "info@burlingtonairpark.com",
        "website": "http://burlingtonairpark.com/",
    },
    {
        "icao": "CZBB",
        "name": "Alpha Aviation (Boundary Bay)",
        "email": "info@alpha-aviation.ca",
        "website": "https://czbb.com/",
    },
    {
        "icao": "CYND",
        "name": "Gatineau-Ottawa Executive Airport",
        "email": "info@aeroportdegatineau.com",
        "website": "https://www.aeroportdegatineau.com/",
    },
)

_HTML_TAG_RE = re.compile(r"<[^>]*>")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def sanitize_plain_text(raw_val: Any, max_len: int = 500) -> str:
    """Strip HTML tags and ASCII control characters from a plain-text field."""
    text = str(raw_val or "")
    prev = None
    while prev != text:
        prev = text
        text = _HTML_TAG_RE.sub("", text)
    text = text.replace("<", "").replace(">", "")
    text = _CTRL_CHARS_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def sanitize_website(raw_website: Any, strict: bool = True) -> str:
    """
    Validate and normalize an FBO website URL.
    Only allows http:// or https:// URLs with a non-empty host and no control chars.
    When strict=True, raises ValueError on invalid schemes (e.g. javascript:, data:);
    when strict=False, returns empty string for untrusted third-party inputs.
    """
    val = str(raw_website or "").strip()
    if not val:
        return ""
    if _CTRL_CHARS_RE.search(val) or any(ch.isspace() for ch in val):
        if strict:
            raise ValueError("Website URL must not contain whitespace or control characters.")
        return ""
    parsed = urllib.parse.urlsplit(val)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        if strict:
            raise ValueError("Website URL must use http:// or https:// with a valid host.")
        return ""
    return val[:255]


def _assert_no_header_crlf(value: str, field: str = "header") -> str:
    s = str(value or "")
    if "\r" in s or "\n" in s or "\x00" in s:
        raise ValueError(f"Email {field} header contains illegal control characters.")
    return s


def sanitize_fbo_name(raw_name: Any) -> str:
    """Normalize an FBO display name without HTML tags, control chars, or third-party boilerplate."""
    text = sanitize_plain_text(raw_name, max_len=240)
    text = re.sub(r"\bAirNav Reported Fuel Island\b", "Airport Fuel Island", text, flags=re.IGNORECASE)
    text = re.sub(r"\bAirNav\s+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    return (text or "Airport Fuel Facility")[:120]


def normalize_fbo_key(raw_name: Any) -> str:
    """Deterministic key used to deduplicate FBOs at the same airport."""
    cleaned = sanitize_fbo_name(raw_name).lower()
    key = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    return (key or "airport fuel facility")[:120]


def sanitize_phone(raw_phone: Any) -> str:
    val = sanitize_plain_text(raw_phone, max_len=48)
    if not val or val.upper() in ("N/A", "NONE", "UNKNOWN", "-"):
        return ""
    return val[:48]


def _extract_unicom_from_notes(notes: str) -> str:
    if not notes:
        return ""
    m = re.search(r"UNICOM\s*:\s*([1-9]\d{2}\.\d{1,3})", notes, flags=re.IGNORECASE)
    return m.group(1).strip() if m else ""


def _parse_iso_to_ts(iso_val: Any) -> Optional[float]:
    if not iso_val or not isinstance(iso_val, str):
        return None
    s = iso_val.strip()
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return float(time.mktime(time.strptime(s, fmt))) - time.timezone
        except Exception:
            continue
    return None


def _parse_optional_bool(raw_val: Any) -> Optional[bool]:
    if raw_val is None:
        return None
    if isinstance(raw_val, bool):
        return raw_val
    if isinstance(raw_val, (int, float)):
        return bool(raw_val)
    if isinstance(raw_val, str):
        low = raw_val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
        return None
    return bool(raw_val)


def validate_price_submission(
    item: Dict[str, Any],
    *,
    db_path: Optional[str] = None,
    usd_cad_rate: Optional[float] = None,
    default_currency: Optional[str] = None,
    default_unit: Optional[str] = None,
    default_tax_included: Optional[bool] = None,
) -> Tuple[str, Dict[str, Any], str]:
    """
    Validate and normalize a single FBO fuel price entry.
    Supports canonical USD/gal (2.00..20.00) and native CAD/L (0.50..6.00 -> converted to USD/gal
    while preserving native_price, native_currency, native_unit, tax_included, and fx_usd_cad).
    """
    if not isinstance(item, dict):
        raise ValueError("Invalid fuel price entry.")

    grade = _normalize_fuel_grade(item.get("fuel_type", ""))
    if not grade:
        raise ValueError(f"Unsupported fuel grade: {item.get('fuel_type')!r}")
    svc = _normalize_service(item.get("service_type", "Self-Serve"))

    raw_cur = item.get("currency") if item.get("currency") is not None else default_currency
    raw_unit = item.get("unit") if item.get("unit") is not None else default_unit
    norm_cur, norm_unit = normalize_currency_and_unit(raw_cur, raw_unit)

    raw_tax = item.get("tax_included") if "tax_included" in item and item.get("tax_included") is not None else default_tax_included
    tax_included = _parse_optional_bool(raw_tax)

    raw_price = item.get("price")
    if isinstance(raw_price, bool):
        raise ValueError(f"Invalid price value for {grade}: {raw_price!r}")
    try:
        num = float(raw_price)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid price value for {grade}: {raw_price!r}")
    if not math.isfinite(num):
        raise ValueError(f"Invalid price value for {grade}: {raw_price!r}")

    fkey, label = _canonical_fuel_key_and_label(grade, svc)

    if norm_cur == "CAD" and norm_unit == "L":
        native_price = round(num, 3)
        if not (MIN_FBO_PRICE_CAD_L <= native_price <= MAX_FBO_PRICE_CAD_L):
            raise ValueError(
                f"Fuel price for {grade} must be between CA${MIN_FBO_PRICE_CAD_L:.2f} and CA${MAX_FBO_PRICE_CAD_L:.2f}/L."
            )
        fx_rate = (
            float(usd_cad_rate)
            if usd_cad_rate is not None
            else float(get_usd_cad_rate(db_path=db_path, allow_network=False) or DEFAULT_USD_CAD_RATE)
        )
        usd_gal = round(float(cad_per_litre_to_usd_per_gal(native_price, fx_rate)), 2)
        fuel_obj: Dict[str, Any] = {
            "type": grade,
            "service": svc,
            "label": label,
            "price": usd_gal,
            "native_price": native_price,
            "native_currency": "CAD",
            "native_unit": "L",
            "fx_usd_cad": round(fx_rate, 4),
        }
        if tax_included is not None:
            fuel_obj["tax_included"] = tax_included
        summary = f"{grade} {svc} CA${native_price:.3f}/L (${usd_gal:.2f}/gal)"
        return fkey, fuel_obj, summary

    pnum = round(num, 2)
    if not (MIN_FBO_PRICE <= pnum <= MAX_FBO_PRICE):
        raise ValueError(
            f"Fuel price for {grade} must be between ${MIN_FBO_PRICE:.2f} and ${MAX_FBO_PRICE:.2f}/gal."
        )
    fuel_obj = {
        "type": grade,
        "service": svc,
        "label": label,
        "price": pnum,
    }
    if tax_included is not None:
        fuel_obj["tax_included"] = tax_included
    summary = f"{grade} {svc} ${pnum:.2f}"
    return fkey, fuel_obj, summary


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()


class FBODirectoryStore:
    """Thread- and multi-worker-safe SQLite store for FBO contacts, prices, outreach, and update tokens."""

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self._lock = get_db_lock(self.db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return connect_db(self.db_path)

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

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS fbos ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "icao TEXT NOT NULL, "
                    "name TEXT NOT NULL, "
                    "name_key TEXT NOT NULL, "
                    "brand TEXT NOT NULL DEFAULT '', "
                    "phone TEXT NOT NULL DEFAULT '', "
                    "email TEXT NOT NULL DEFAULT '', "
                    "website TEXT NOT NULL DEFAULT '', "
                    "unicom_freq TEXT NOT NULL DEFAULT '', "
                    "contact_name TEXT NOT NULL DEFAULT '', "
                    "notes TEXT NOT NULL DEFAULT '', "
                    "fuels_json TEXT NOT NULL DEFAULT '{}', "
                    "last_price_updated_at REAL, "
                    "last_price_updated_iso TEXT NOT NULL DEFAULT '', "
                    "last_price_source TEXT NOT NULL DEFAULT 'feed', "
                    "last_contacted_at REAL, "
                    "last_contacted_iso TEXT NOT NULL DEFAULT '', "
                    "contact_count INTEGER NOT NULL DEFAULT 0, "
                    "opt_out INTEGER NOT NULL DEFAULT 0, "
                    "status TEXT NOT NULL DEFAULT 'active', "
                    "contact_checked_at REAL, "
                    "source TEXT NOT NULL DEFAULT '', "
                    "programs_json TEXT NOT NULL DEFAULT '[]', "
                    "created_at REAL NOT NULL, "
                    "created_iso TEXT NOT NULL, "
                    "updated_at REAL NOT NULL, "
                    "updated_iso TEXT NOT NULL, "
                    "UNIQUE(icao, name_key))"
                )
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(fbos)").fetchall()
                }
                if "contact_checked_at" not in cols:
                    conn.execute("ALTER TABLE fbos ADD COLUMN contact_checked_at REAL")
                if "source" not in cols:
                    conn.execute("ALTER TABLE fbos ADD COLUMN source TEXT NOT NULL DEFAULT ''")
                if "programs_json" not in cols:
                    conn.execute("ALTER TABLE fbos ADD COLUMN programs_json TEXT NOT NULL DEFAULT '[]'")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fbos_icao ON fbos(icao)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fbos_email ON fbos(email)")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_fbos_outreach ON fbos(status, opt_out, last_price_updated_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_fbos_contact_backfill ON fbos(contact_checked_at, icao)"
                )

                conn.execute(
                    "CREATE TABLE IF NOT EXISTS fbo_outreach_log ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "fbo_id INTEGER, "
                    "icao TEXT NOT NULL DEFAULT '', "
                    "fbo_name TEXT NOT NULL DEFAULT '', "
                    "recipient_email TEXT NOT NULL DEFAULT '', "
                    "channel TEXT NOT NULL DEFAULT 'email', "
                    "status TEXT NOT NULL, "
                    "detail TEXT NOT NULL DEFAULT '', "
                    "created_at REAL NOT NULL, "
                    "created_iso TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_fbo_outreach_fbo ON fbo_outreach_log(fbo_id, created_at)"
                )

                conn.execute(
                    "CREATE TABLE IF NOT EXISTS fbo_update_tokens ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "fbo_id INTEGER NOT NULL, "
                    "token_hash TEXT UNIQUE NOT NULL, "
                    "created_at REAL NOT NULL, "
                    "expires_at REAL NOT NULL, "
                    "used_at REAL, "
                    "created_by TEXT NOT NULL DEFAULT 'admin')"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_fbo_tokens_fbo ON fbo_update_tokens(fbo_id, expires_at)"
                )

                conn.execute(
                    "CREATE TABLE IF NOT EXISTS fbo_suggestions ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "icao TEXT NOT NULL, "
                    "name TEXT NOT NULL, "
                    "brand TEXT NOT NULL DEFAULT '', "
                    "programs_json TEXT NOT NULL DEFAULT '[]', "
                    "phone TEXT NOT NULL DEFAULT '', "
                    "website TEXT NOT NULL DEFAULT '', "
                    "notes TEXT NOT NULL DEFAULT '', "
                    "submitter_user_id INTEGER, "
                    "submitter_email TEXT NOT NULL DEFAULT '', "
                    "submitter_ip_hash TEXT NOT NULL DEFAULT '', "
                    "status TEXT NOT NULL DEFAULT 'pending', "
                    "created_at REAL NOT NULL, "
                    "created_iso TEXT NOT NULL, "
                    "reviewed_at REAL, "
                    "reviewed_by TEXT NOT NULL DEFAULT '')"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_fbo_suggestions_status_created "
                    "ON fbo_suggestions(status, created_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_fbo_suggestions_icao_status "
                    "ON fbo_suggestions(icao, status)"
                )
            finally:
                conn.close()

    _COLS = (
        "id, icao, name, name_key, brand, phone, email, website, unicom_freq, "
        "contact_name, notes, fuels_json, last_price_updated_at, last_price_updated_iso, "
        "last_price_source, last_contacted_at, last_contacted_iso, contact_count, "
        "opt_out, status, created_at, created_iso, updated_at, updated_iso, contact_checked_at, source, programs_json"
    )

    _SUGGESTION_COLS = (
        "id, icao, name, brand, programs_json, phone, website, notes, "
        "submitter_user_id, submitter_email, status, created_at, created_iso, reviewed_at, reviewed_by"
    )

    @staticmethod
    def _row_to_dict(row) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        try:
            fuels = json.loads(row[11] or "{}")
            if not isinstance(fuels, dict):
                fuels = {}
        except Exception:
            fuels = {}

        best_100ll = None
        best_piston = None
        for _fk, fobj in fuels.items():
            if not isinstance(fobj, dict):
                continue
            ftype = fobj.get("type")
            pval = fobj.get("price")
            if ftype in ("Jet-A", "SAF") or pval is None:
                continue
            try:
                pnum = round(float(pval), 2)
            except (TypeError, ValueError):
                continue
            if ftype == "100LL":
                if best_100ll is None or pnum < best_100ll:
                    best_100ll = pnum
            if best_piston is None or pnum < best_piston:
                best_piston = pnum

        brand_val = row[4] or ""
        raw_programs_json = row[26] if len(row) > 26 and row[26] else "[]"

        return {
            "id": int(row[0]),
            "icao": row[1],
            "name": row[2],
            "name_key": row[3],
            "brand": brand_val,
            "programs": normalize_fuel_programs(raw_programs_json, brand=brand_val),
            "phone": row[5] or "",
            "email": row[6] or "",
            "website": row[7] or "",
            "unicom_freq": row[8] or "",
            "contact_name": row[9] or "",
            "notes": row[10] or "",
            "fuels": fuels,
            "best_price": best_100ll if best_100ll is not None else best_piston,
            "last_price_updated_at": float(row[12]) if row[12] is not None else None,
            "last_price_updated_iso": row[13] or "",
            "last_price_source": row[14] or "feed",
            "last_contacted_at": float(row[15]) if row[15] is not None else None,
            "last_contacted_iso": row[16] or "",
            "contact_count": int(row[17] or 0),
            "opt_out": bool(row[18]),
            "status": row[19] or "active",
            "created_at": float(row[20]),
            "created_iso": row[21],
            "updated_at": float(row[22]),
            "updated_iso": row[23],
            "contact_checked_at": float(row[24]) if len(row) > 24 and row[24] is not None else None,
            "source": (row[25] if len(row) > 25 and row[25] else (row[14] or "feed")),
        }

    @staticmethod
    def _suggestion_row_to_dict(row) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        brand_val = row[3] or ""
        return {
            "id": int(row[0]),
            "icao": row[1],
            "name": row[2],
            "brand": brand_val,
            "programs": normalize_fuel_programs(row[4] or "[]", brand=brand_val),
            "phone": row[5] or "",
            "website": row[6] or "",
            "notes": row[7] or "",
            "submitter_user_id": int(row[8]) if row[8] is not None else None,
            "submitter_email": row[9] or "",
            "status": row[10] or "pending",
            "created_at": float(row[11]),
            "created_iso": row[12] or "",
            "reviewed_at": float(row[13]) if row[13] is not None else None,
            "reviewed_by": row[14] or "",
        }

    def count_fbos(self) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COUNT(*) FROM fbos WHERE status = 'active'").fetchone()
            return int(row[0] or 0) if row else 0
        finally:
            conn.close()

    def _upsert_fbo_in_tx(
        self,
        conn: sqlite3.Connection,
        icao: str,
        fbo_obj: Dict[str, Any],
        source: str = "feed",
        record_ts: Optional[float] = None,
        now: Optional[float] = None,
    ) -> int:
        ts_now = time.time() if now is None else float(now)
        iso_now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts_now))
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao or not isinstance(fbo_obj, dict):
            return 0

        name = sanitize_fbo_name(fbo_obj.get("name"))
        name_key = normalize_fbo_key(name)
        brand = sanitize_plain_text(fbo_obj.get("brand"), max_len=64)
        phone = sanitize_phone(fbo_obj.get("phone"))
        email_raw = str(fbo_obj.get("email") or "").strip().lower()
        email = ""
        if email_raw:
            ok_e, norm_e = validate_email_address(email_raw)
            if ok_e:
                email = norm_e
        website = sanitize_website(fbo_obj.get("website"), strict=False)
        notes_raw = sanitize_plain_text(fbo_obj.get("notes"), max_len=500)
        notes_clean = re.sub(r"\bAirNav Public Retail Fuel Feed\b", "Public Retail Fuel Feed", notes_raw, flags=re.IGNORECASE)
        notes_clean = re.sub(r"\bAirNav Local Fuel Feed\b", "Retail FBO Fuel Feed", notes_clean, flags=re.IGNORECASE)
        notes_clean = re.sub(r"\bAirNav\s+", "", notes_clean, flags=re.IGNORECASE).strip()[:500]

        unicom = sanitize_plain_text(fbo_obj.get("unicom_freq"), max_len=16) or _extract_unicom_from_notes(notes_clean)
        fuels = fbo_obj.get("fuels") if isinstance(fbo_obj.get("fuels"), dict) else {}
        fuels_json = json.dumps(fuels, separators=(",", ":"))

        price_ts = float(record_ts) if (record_ts and fuels) else (ts_now if fuels else None)
        price_iso = (
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(price_ts))
            if price_ts is not None
            else ""
        )

        existing = conn.execute(
            "SELECT id, brand, phone, email, website, unicom_freq, contact_name, notes, "
            "fuels_json, last_price_updated_at, last_price_updated_iso, last_price_source, programs_json "
            "FROM fbos WHERE icao = ? AND name_key = ?",
            (clean_icao, name_key),
        ).fetchone()

        incoming_programs = normalize_fuel_programs(fbo_obj.get("programs"))

        if existing:
            fbo_id = int(existing[0])
            new_brand = brand or (existing[1] or "")
            new_phone = existing[2] or phone
            new_email = existing[3] or email
            new_website = existing[4] or website
            new_unicom = existing[5] or unicom
            new_notes = existing[7] or notes_clean
            existing_progs = normalize_fuel_programs(existing[12] or "[]")
            merged_progs = normalize_fuel_programs(existing_progs + incoming_programs)
            final_programs_json = json.dumps(merged_progs, separators=(",", ":"))

            existing_src = existing[11] or "feed"
            existing_price_ts = float(existing[9]) if existing[9] is not None else 0.0
            keep_existing_direct = (
                source == "feed"
                and existing_src in ("admin_direct", "fbo_direct")
                and (ts_now - existing_price_ts) < 14 * 86400
            )
            if keep_existing_direct or not fuels:
                final_fuels_json = existing[8] or "{}"
                final_price_ts = existing[9]
                final_price_iso = existing[10] or ""
                final_price_src = existing_src
            else:
                final_fuels_json = fuels_json
                final_price_ts = price_ts
                final_price_iso = price_iso
                final_price_src = source

            conn.execute(
                "UPDATE fbos SET name = ?, brand = ?, phone = ?, email = ?, website = ?, "
                "unicom_freq = ?, notes = ?, fuels_json = ?, last_price_updated_at = ?, "
                "last_price_updated_iso = ?, last_price_source = ?, programs_json = ?, "
                "updated_at = ?, updated_iso = ? "
                "WHERE id = ?",
                (
                    name,
                    new_brand,
                    new_phone,
                    new_email,
                    new_website,
                    new_unicom,
                    new_notes,
                    final_fuels_json,
                    final_price_ts,
                    final_price_iso,
                    final_price_src,
                    final_programs_json,
                    ts_now,
                    iso_now,
                    fbo_id,
                ),
            )
            return fbo_id

        cur = conn.execute(
            "INSERT INTO fbos ("
            "icao, name, name_key, brand, phone, email, website, unicom_freq, contact_name, notes, "
            "fuels_json, last_price_updated_at, last_price_updated_iso, last_price_source, programs_json, "
            "created_at, created_iso, updated_at, updated_iso"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clean_icao,
                name,
                name_key,
                brand,
                phone,
                email,
                website,
                unicom,
                notes_clean,
                fuels_json,
                price_ts,
                price_iso,
                source if fuels else "none",
                json.dumps(incoming_programs, separators=(",", ":")),
                ts_now,
                iso_now,
                ts_now,
                iso_now,
            ),
        )
        return int(cur.lastrowid)

    def sync_from_airport_record(
        self,
        icao: str,
        airport_dict: Dict[str, Any],
        source: str = "feed",
        record_ts: Optional[float] = None,
    ) -> int:
        """Upsert non-pilot-reported FBO cards from an airport record into fbos."""
        if not isinstance(airport_dict, dict):
            return 0
        fbos = airport_dict.get("fbos") or []
        if not isinstance(fbos, list) or not fbos:
            return 0

        eff_ts = record_ts or _parse_iso_to_ts(airport_dict.get("fetched_at")) or _parse_iso_to_ts(airport_dict.get("last_updated"))
        synced = 0
        now = time.time()
        with self._write_tx() as conn:
            for fbo in fbos:
                if not isinstance(fbo, dict) or fbo.get("pilot_reported"):
                    continue
                if self._upsert_fbo_in_tx(conn, icao, fbo, source=source, record_ts=eff_ts, now=now):
                    synced += 1
        return synced

    def seed_canadian_fbo_contacts(self) -> Dict[str, int]:
        """
        Idempotently seed the 26 verified Canadian FBO/airport contacts.
        - Inserts missing records with source='ca_fbo_seed'.
        - Never overwrites existing non-empty email, phone, or website fields.
        - Never queues or sends any outreach email.
        """
        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        inserted = 0
        updated = 0
        skipped = 0

        with self._write_tx() as conn:
            for seed in VERIFIED_CA_FBO_SEEDS:
                clean_icao = re.sub(r"[^A-Z0-9]", "", str(seed.get("icao") or "").upper().strip())
                if not clean_icao:
                    continue
                clean_name = sanitize_fbo_name(seed.get("name"))
                name_key = normalize_fbo_key(clean_name)
                clean_email = ""
                raw_email = str(seed.get("email") or "").strip().lower()
                if raw_email:
                    ok_e, norm_e = validate_email_address(raw_email)
                    if ok_e:
                        clean_email = norm_e
                clean_website = sanitize_website(seed.get("website"), strict=False)

                existing = conn.execute(
                    "SELECT id, email, website, source FROM fbos WHERE icao = ? AND name_key = ?",
                    (clean_icao, name_key),
                ).fetchone()
                if existing:
                    fbo_id = int(existing[0])
                    ex_email = str(existing[1] or "").strip()
                    ex_website = str(existing[2] or "").strip()
                    ex_source = str(existing[3] or "").strip()

                    new_email = ex_email or clean_email
                    new_website = ex_website or clean_website
                    new_source = ex_source or "ca_fbo_seed"

                    if new_email != ex_email or new_website != ex_website:
                        conn.execute(
                            "UPDATE fbos SET email = ?, website = ?, source = ?, "
                            "updated_at = ?, updated_iso = ? WHERE id = ?",
                            (new_email, new_website, new_source, now, iso, fbo_id),
                        )
                        updated += 1
                    else:
                        skipped += 1
                else:
                    conn.execute(
                        "INSERT INTO fbos ("
                        "icao, name, name_key, brand, phone, email, website, unicom_freq, contact_name, notes, "
                        "fuels_json, last_price_updated_at, last_price_updated_iso, last_price_source, source, "
                        "created_at, created_iso, updated_at, updated_iso"
                        ") VALUES (?, ?, ?, '', '', ?, ?, '', '', ?, '{}', NULL, '', 'ca_fbo_seed', 'ca_fbo_seed', ?, ?, ?, ?)",
                        (
                            clean_icao,
                            clean_name,
                            name_key,
                            clean_email,
                            clean_website,
                            "Verified Canadian FBO contact seed",
                            now,
                            iso,
                            now,
                            iso,
                        ),
                    )
                    inserted += 1

            total_row = conn.execute("SELECT COUNT(*) FROM fbos WHERE status = 'active'").fetchone()
            total_fbos = int(total_row[0] or 0) if total_row else 0

        return {
            "total_seeds": len(VERIFIED_CA_FBO_SEEDS),
            "inserted": inserted,
            "updated": updated,
            "skipped": skipped,
            "total_fbos": total_fbos,
        }

    def backfill_from_airnav_cache(self, *, seed_canadian_contacts: bool = False) -> Dict[str, int]:
        """Populate/sync FBO directory from all positive entries in airnav_cache in one transaction."""
        conn_read = self._connect()
        try:
            tables = {
                r[0]
                for r in conn_read.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            has_cache_table = "airnav_cache" in tables
            rows = (
                conn_read.execute(
                    "SELECT icao, data_json, cached_at FROM airnav_cache WHERE is_negative = 0"
                ).fetchall()
                if has_cache_table
                else []
            )
        finally:
            conn_read.close()

        airports_scanned = 0
        fbos_synced = 0
        if rows:
            now = time.time()
            with self._write_tx() as conn:
                for row_icao, data_json, cached_at in rows:
                    airports_scanned += 1
                    try:
                        data = json.loads(data_json)
                    except Exception:
                        continue
                    if not isinstance(data, dict):
                        continue
                    canon = re.sub(r"[^A-Z0-9]", "", str(data.get("icao") or row_icao or "").upper().strip())
                    if not canon:
                        continue
                    rec_ts = float(cached_at) if cached_at else _parse_iso_to_ts(data.get("fetched_at"))
                    for fbo in data.get("fbos") or []:
                        if not isinstance(fbo, dict) or fbo.get("pilot_reported"):
                            continue
                        if self._upsert_fbo_in_tx(conn, canon, fbo, source="feed", record_ts=rec_ts, now=now):
                            fbos_synced += 1

        summary: Dict[str, int] = {
            "airports_scanned": airports_scanned,
            "fbos_synced": fbos_synced,
            "total_fbos": self.count_fbos(),
        }
        if seed_canadian_contacts:
            ca_res = self.seed_canadian_fbo_contacts()
            summary["ca_fbos_inserted"] = ca_res["inserted"]
            summary["ca_fbos_updated"] = ca_res["updated"]
            summary["ca_fbos_skipped"] = ca_res["skipped"]
            summary["total_fbos"] = ca_res["total_fbos"]
        return summary

    def get_fbo(self, fbo_id: Any) -> Optional[Dict[str, Any]]:
        try:
            fid = int(fbo_id)
        except (TypeError, ValueError):
            return None
        conn = self._connect()
        try:
            row = conn.execute(f"SELECT {self._COLS} FROM fbos WHERE id = ?", (fid,)).fetchone()
        finally:
            conn.close()
        return self._row_to_dict(row)

    def get_fbos_for_icao(self, icao: str, include_inactive: bool = False) -> List[Dict[str, Any]]:
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao:
            return []
        conn = self._connect()
        try:
            status_clause = "" if include_inactive else " AND status = 'active'"
            rows = conn.execute(
                f"SELECT {self._COLS} FROM fbos WHERE icao = ?{status_clause} ORDER BY name ASC",
                (clean_icao,),
            ).fetchall()
        finally:
            conn.close()
        return [d for d in (self._row_to_dict(r) for r in rows) if d]

    def list_fbos(
        self,
        icao: str = "",
        q: str = "",
        has_email: Optional[bool] = None,
        stale_days: Optional[int] = None,
        include_inactive: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        where: List[str] = []
        params: List[Any] = []
        if not include_inactive:
            where.append("status = 'active'")
        if icao:
            clean_icao = re.sub(r"[^A-Z0-9]", "", icao.upper().strip())
            where.append("icao = ?")
            params.append(clean_icao)
        if q:
            like_q = f"%{q.strip()}%"
            where.append(
                "(icao LIKE ? OR name LIKE ? OR email LIKE ? OR phone LIKE ? OR contact_name LIKE ? OR brand LIKE ?)"
            )
            params.extend([like_q, like_q, like_q, like_q, like_q, like_q])
        if has_email is True:
            where.append("email != ''")
        elif has_email is False:
            where.append("email = ''")
        if stale_days is not None and int(stale_days) > 0:
            cutoff = time.time() - (int(stale_days) * 86400.0)
            where.append("(last_price_updated_at IS NULL OR last_price_updated_at < ?)")
            params.append(cutoff)

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        lim = max(1, min(500, int(limit)))
        off = max(0, int(offset))

        conn = self._connect()
        try:
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM fbos {where_sql}", tuple(params)).fetchone()[0] or 0
            )
            rows = conn.execute(
                f"SELECT {self._COLS} FROM fbos {where_sql} "
                "ORDER BY (CASE WHEN email != '' THEN 0 ELSE 1 END) ASC, "
                "COALESCE(last_price_updated_at, 0) DESC, icao ASC, name ASC "
                "LIMIT ? OFFSET ?",
                tuple(params) + (lim, off),
            ).fetchall()
        finally:
            conn.close()

        return {
            "total": total,
            "limit": lim,
            "offset": off,
            "fbos": [d for d in (self._row_to_dict(r) for r in rows) if d],
        }

    def upsert_fbo(
        self,
        icao: str,
        name: str,
        brand: str = "",
        phone: str = "",
        email: str = "",
        website: str = "",
        unicom_freq: str = "",
        contact_name: str = "",
        notes: str = "",
        opt_out: bool = False,
        programs: Any = None,
        source: str = "",
    ) -> Dict[str, Any]:
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao or len(clean_icao) < 3:
            raise ValueError("Valid airport ICAO/ident is required.")
        clean_name = sanitize_fbo_name(name)
        if not clean_name:
            raise ValueError("FBO name is required.")
        clean_email = ""
        if email and str(email).strip():
            ok_e, err_or_email = validate_email_address(email)
            if not ok_e:
                raise ValueError(err_or_email)
            clean_email = err_or_email
        clean_brand = sanitize_plain_text(brand, max_len=64)
        clean_phone = sanitize_phone(phone)
        clean_website = sanitize_website(website, strict=True)
        clean_unicom = sanitize_plain_text(unicom_freq, max_len=16)
        clean_contact = sanitize_plain_text(contact_name, max_len=100)
        clean_notes = sanitize_plain_text(notes, max_len=500)
        clean_source = sanitize_plain_text(source, max_len=32)

        name_key = normalize_fbo_key(clean_name)
        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))

        with self._write_tx() as conn:
            existing = conn.execute(
                "SELECT id, programs_json, source FROM fbos WHERE icao = ? AND name_key = ?",
                (clean_icao, name_key),
            ).fetchone()
            if existing:
                fbo_id = int(existing[0])
                if programs is not None:
                    prog_list = normalize_fuel_programs(programs)
                else:
                    prog_list = normalize_fuel_programs(existing[1] or "[]")
                prog_json = json.dumps(prog_list, separators=(",", ":"))
                final_source = clean_source or (existing[2] or "")
                conn.execute(
                    "UPDATE fbos SET name = ?, brand = ?, phone = ?, email = ?, website = ?, "
                    "unicom_freq = ?, contact_name = ?, notes = ?, opt_out = ?, status = 'active', "
                    "programs_json = ?, source = ?, updated_at = ?, updated_iso = ? WHERE id = ?",
                    (
                        clean_name,
                        clean_brand,
                        clean_phone,
                        clean_email,
                        clean_website,
                        clean_unicom,
                        clean_contact,
                        clean_notes,
                        1 if opt_out else 0,
                        prog_json,
                        final_source,
                        now,
                        iso,
                        fbo_id,
                    ),
                )
            else:
                prog_list = normalize_fuel_programs(programs)
                prog_json = json.dumps(prog_list, separators=(",", ":"))
                cur = conn.execute(
                    "INSERT INTO fbos ("
                    "icao, name, name_key, brand, phone, email, website, unicom_freq, contact_name, notes, "
                    "fuels_json, opt_out, status, source, programs_json, created_at, created_iso, updated_at, updated_iso"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, 'active', ?, ?, ?, ?, ?, ?)",
                    (
                        clean_icao,
                        clean_name,
                        name_key,
                        clean_brand,
                        clean_phone,
                        clean_email,
                        clean_website,
                        clean_unicom,
                        clean_contact,
                        clean_notes,
                        1 if opt_out else 0,
                        clean_source,
                        prog_json,
                        now,
                        iso,
                        now,
                        iso,
                    ),
                )
                fbo_id = int(cur.lastrowid)

        return self.get_fbo(fbo_id)

    def update_fbo(self, fbo_id: Any, **fields: Any) -> Optional[Dict[str, Any]]:
        """Update editable metadata/contact fields on an existing FBO record."""
        try:
            fid = int(fbo_id)
        except (TypeError, ValueError):
            raise ValueError("Invalid FBO id.")

        updates: List[str] = []
        params: List[Any] = []

        if "name" in fields and fields["name"] is not None:
            clean_name = sanitize_fbo_name(fields["name"])
            updates.extend(["name = ?", "name_key = ?"])
            params.extend([clean_name, normalize_fbo_key(clean_name)])

        if "email" in fields and fields["email"] is not None:
            raw_e = str(fields["email"]).strip()
            if raw_e:
                ok_e, norm_e = validate_email_address(raw_e)
                if not ok_e:
                    raise ValueError(norm_e)
                updates.append("email = ?")
                params.append(norm_e)
            else:
                updates.append("email = ''")

        if "phone" in fields and fields["phone"] is not None:
            updates.append("phone = ?")
            params.append(sanitize_phone(fields["phone"]))

        if "website" in fields and fields["website"] is not None:
            updates.append("website = ?")
            params.append(sanitize_website(fields["website"], strict=True))

        for col, max_len in (
            ("brand", 64),
            ("unicom_freq", 16),
            ("contact_name", 100),
            ("notes", 500),
        ):
            if col in fields and fields[col] is not None:
                updates.append(f"{col} = ?")
                params.append(sanitize_plain_text(fields[col], max_len=max_len))

        if "programs" in fields and fields["programs"] is not None:
            norm_progs = normalize_fuel_programs(fields["programs"])
            updates.append("programs_json = ?")
            params.append(json.dumps(norm_progs, separators=(",", ":")))

        if "opt_out" in fields and fields["opt_out"] is not None:
            updates.append("opt_out = ?")
            params.append(1 if bool(fields["opt_out"]) else 0)

        if "status" in fields and fields["status"] is not None:
            st = str(fields["status"]).strip().lower()
            if st not in ("active", "inactive"):
                raise ValueError("status must be 'active' or 'inactive'.")
            updates.append("status = ?")
            params.append(st)

        if not updates:
            return self.get_fbo(fid)

        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        updates.extend(["updated_at = ?", "updated_iso = ?"])
        params.extend([now, iso, fid])

        with self._write_tx() as conn:
            cur = conn.execute(
                f"UPDATE fbos SET {', '.join(updates)} WHERE id = ?",
                tuple(params),
            )
            if cur.rowcount == 0:
                return None

        return self.get_fbo(fid)

    def record_direct_prices(
        self,
        fbo_id: Any,
        price_entries: List[Dict[str, Any]],
        notes: str = "",
        source: str = "admin_direct",
        currency: Optional[str] = None,
        unit: Optional[str] = None,
        tax_included: Optional[bool] = None,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Validate & persist one or more direct fuel price updates on an FBO."""
        try:
            fid = int(fbo_id)
        except (TypeError, ValueError):
            raise ValueError("Invalid FBO id.")
        if not isinstance(price_entries, list) or not price_entries:
            raise ValueError("At least one fuel price entry is required.")
        if len(price_entries) > MAX_PRICE_ENTRIES_PER_UPDATE:
            raise ValueError(
                f"Too many fuel price entries (maximum {MAX_PRICE_ENTRIES_PER_UPDATE} per update)."
            )

        parsed_updates: Dict[str, Dict[str, Any]] = {}
        summary_parts: List[str] = []

        for item in price_entries:
            if not isinstance(item, dict):
                continue
            fkey, fuel_obj, summary_part = validate_price_submission(
                item,
                db_path=self.db_path,
                default_currency=currency,
                default_unit=unit,
                default_tax_included=tax_included,
            )
            parsed_updates[fkey] = fuel_obj
            summary_parts.append(summary_part)

        if not parsed_updates:
            raise ValueError("At least one valid fuel price entry is required.")

        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        clean_src = sanitize_plain_text(source or "admin_direct", max_len=32) or "admin_direct"
        clean_notes = sanitize_plain_text(notes, max_len=500)

        with self._write_tx() as conn:
            row = conn.execute(f"SELECT {self._COLS} FROM fbos WHERE id = ?", (fid,)).fetchone()
            existing = self._row_to_dict(row)
            if not existing:
                raise LookupError(f"FBO #{fid} not found.")

            merged_fuels = dict(existing["fuels"] or {})
            merged_fuels.update(parsed_updates)
            fuels_json = json.dumps(merged_fuels, separators=(",", ":"))
            new_notes = clean_notes if clean_notes else existing["notes"]

            conn.execute(
                "UPDATE fbos SET fuels_json = ?, notes = ?, last_price_updated_at = ?, "
                "last_price_updated_iso = ?, last_price_source = ?, updated_at = ?, updated_iso = ? "
                "WHERE id = ?",
                (fuels_json, new_notes, now, iso, clean_src, now, iso, fid),
            )
            conn.execute(
                "INSERT INTO fbo_outreach_log "
                "(fbo_id, icao, fbo_name, recipient_email, channel, status, detail, created_at, created_iso) "
                "VALUES (?, ?, ?, ?, ?, 'price_updated', ?, ?, ?)",
                (
                    fid,
                    existing["icao"],
                    existing["name"],
                    existing["email"],
                    clean_src,
                    ", ".join(summary_parts)[:240],
                    now,
                    iso,
                ),
            )

        updated = self.get_fbo(fid)
        return updated, parsed_updates

    def create_update_token(
        self,
        fbo_id: Any,
        ttl_days: int = DEFAULT_UPDATE_TOKEN_TTL_DAYS,
        created_by: str = "admin",
    ) -> Dict[str, Any]:
        """Create a single-use URL token allowing an FBO to submit updated fuel prices directly."""
        fbo = self.get_fbo(fbo_id)
        if not fbo or fbo["status"] != "active":
            raise LookupError(f"FBO #{fbo_id} not found or inactive.")

        raw_token = secrets.token_urlsafe(24)
        token_hash = _hash_token(raw_token)
        now = time.time()
        expires_at = now + max(1, int(ttl_days)) * 86400.0
        expires_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at))

        with self._write_tx() as conn:
            conn.execute(
                "INSERT INTO fbo_update_tokens (fbo_id, token_hash, created_at, expires_at, created_by) "
                "VALUES (?, ?, ?, ?, ?)",
                (fbo["id"], token_hash, now, expires_at, str(created_by or "admin")[:64]),
            )

        return {
            "token": raw_token,
            "fbo_id": fbo["id"],
            "expires_at": expires_at,
            "expires_iso": expires_iso,
        }

    def resolve_update_token(self, raw_token: str) -> Optional[Dict[str, Any]]:
        if not raw_token or not isinstance(raw_token, str):
            return None
        thash = _hash_token(raw_token.strip())
        now = time.time()
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, fbo_id, expires_at, used_at FROM fbo_update_tokens WHERE token_hash = ?",
                (thash,),
            ).fetchone()
        finally:
            conn.close()

        if not row:
            return None
        token_id, fbo_id, expires_at, used_at = int(row[0]), int(row[1]), float(row[2]), row[3]
        if used_at is not None or now >= expires_at:
            return None
        fbo = self.get_fbo(fbo_id)
        if not fbo or fbo["status"] != "active":
            return None
        return {
            "token_id": token_id,
            "fbo": fbo,
            "expires_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires_at)),
        }

    def consume_update_token(self, raw_token: str) -> bool:
        if not raw_token or not isinstance(raw_token, str):
            return False
        thash = _hash_token(raw_token.strip())
        now = time.time()
        with self._write_tx() as conn:
            cur = conn.execute(
                "UPDATE fbo_update_tokens SET used_at = ? "
                "WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
                (now, thash, now),
            )
            return cur.rowcount == 1

    @staticmethod
    def compose_outreach_email(
        fbo: Dict[str, Any],
        update_url: Optional[str] = None,
        custom_note: str = "",
    ) -> Tuple[str, str, str]:
        """Build clean outreach email subject, text body, and HTML body for an FBO."""
        icao = fbo.get("icao", "")
        name = fbo.get("name", "FBO Team")
        contact = fbo.get("contact_name", "").strip()
        greeting = f"Hi {contact}," if contact else f"Hello {name} team,"

        current_lines = []
        for _fk, fobj in sorted((fbo.get("fuels") or {}).items()):
            if isinstance(fobj, dict) and fobj.get("price") is not None:
                current_lines.append(
                    f"  - {fobj.get('type', _fk)} ({fobj.get('service', 'Self-Serve')}): ${float(fobj['price']):.2f}/gal"
                )
        current_block = (
            "\n".join(current_lines)
            if current_lines
            else "  (No current retail fuel rates listed yet)"
        )

        link_text = (
            f"\nYou can update your published prices directly in under 30 seconds here:\n{update_url}\n"
            if update_url
            else "\nSimply reply to this email with your current self-serve and/or full-serve per-gallon prices (and any fee/hours notes) and we will update your listing right away.\n"
        )
        note_text = f"\nNote: {custom_note.strip()}\n" if custom_note and custom_note.strip() else ""

        subject = sanitize_plain_text(f"{icao} Fuel Price Check — {name} (AvGas Map)", max_len=200)
        text_body = (
            f"{greeting}\n\n"
            f"We maintain live general aviation fuel pricing for {icao} on AvGas Map (https://avgas-map.com) "
            f"to help local and visiting pilots plan fuel stops.\n\n"
            f"Currently listed rates for {name}:\n"
            f"{current_block}\n"
            f"{link_text}"
            f"{note_text}\n"
            "If you prefer not to receive periodic fuel price check emails, reply with OPTOUT and we will disable outreach immediately.\n\n"
            "Blue skies,\n"
            "AvGas Map (avgas-map.com)\n"
        )

        current_html = (
            "".join(
                f"<li><strong>{escape(fobj.get('type', fk))}</strong> ({escape(fobj.get('service', 'Self-Serve'))}): "
                f"<strong>${float(fobj['price']):.2f}/gal</strong></li>"
                for fk, fobj in sorted((fbo.get("fuels") or {}).items())
                if isinstance(fobj, dict) and fobj.get("price") is not None
            )
            or "<li>No current retail fuel rates listed yet</li>"
        )
        link_html = (
            f'<p style="margin: 16px 0;"><a href="{escape(update_url)}" '
            'style="display:inline-block;background:#0284c7;color:#ffffff;text-decoration:none;'
            'padding:10px 18px;border-radius:8px;font-weight:700;">Update Fuel Prices Direct Link</a></p>'
            if update_url
            else "<p>Simply reply to this email with your current retail pump/truck prices and we'll update your listing immediately.</p>"
        )
        note_html = (
            f'<p style="padding:10px 12px;background:#1e293b;border-left:3px solid #38bdf8;color:#e2e8f0;">'
            f"{escape(custom_note.strip())}</p>"
            if custom_note and custom_note.strip()
            else ""
        )
        html_body = f"""
        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 560px; margin: 0 auto; padding: 24px; background: #0f172a; color: #e2e8f0; border-radius: 12px; border: 1px solid #334155;">
          <div style="font-size: 16px; font-weight: 700; color: #38bdf8; margin-bottom: 12px;">✈️ AvGas Map — {escape(icao)} Fuel Price Update</div>
          <p style="font-size: 14px; line-height: 1.5; color: #cbd5e1;">{escape(greeting)}</p>
          <p style="font-size: 14px; line-height: 1.5; color: #cbd5e1;">
            We list live aviation fuel pricing for <strong>{escape(name)}</strong> at <strong>{escape(icao)}</strong> on AvGas Map (<a href="https://avgas-map.com" style="color:#38bdf8;">avgas-map.com</a>) to help visiting pilots plan fuel stops.
          </p>
          <div style="background:#1e293b;border:1px solid #334155;border-radius:8px;padding:12px 16px;margin:14px 0;">
            <div style="font-size:12px;font-weight:700;color:#94a3b8;margin-bottom:6px;">CURRENTLY LISTED RATES</div>
            <ul style="margin:0;padding-left:18px;color:#f8fafc;font-size:14px;">{current_html}</ul>
          </div>
          {note_html}
          {link_html}
          <p style="margin-top: 16px; font-size: 12px; color: #94a3b8;">
            Reply with OPTOUT anytime to stop receiving fuel price check requests.
          </p>
        </div>
        """
        return subject, text_body, html_body

    def send_outreach_email(
        self,
        fbo_id: Any,
        send: bool = False,
        include_update_link: bool = False,
        base_url: str = "https://avgas-map.com",
        custom_note: str = "",
        force: bool = False,
        cooldown_days: int = DEFAULT_OUTREACH_COOLDOWN_DAYS,
    ) -> Dict[str, Any]:
        """Preview (dry-run) or send a fuel price inquiry email to an FBO via configured SMTP."""
        fbo = self.get_fbo(fbo_id)
        if not fbo:
            raise LookupError(f"FBO #{fbo_id} not found.")
        if fbo["opt_out"] and not force:
            raise ValueError(f"{fbo['name']} ({fbo['icao']}) has opted out of outreach.")
        if not fbo["email"]:
            raise ValueError(f"{fbo['name']} ({fbo['icao']}) does not have an email address on file.")

        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        if send and not force and fbo["last_contacted_at"]:
            elapsed_days = (now - float(fbo["last_contacted_at"])) / 86400.0
            if elapsed_days < float(cooldown_days):
                wait_days = max(1, int(float(cooldown_days) - elapsed_days + 0.999))
                raise ValueError(
                    f"{fbo['name']} ({fbo['icao']}) was contacted recently; cooldown active ({wait_days}d remaining, pass force=True to override)."
                )

        clean_base = str(base_url or "https://avgas-map.com").rstrip("/")
        update_url = None
        if include_update_link:
            if send:
                tok_info = self.create_update_token(fbo["id"], ttl_days=DEFAULT_UPDATE_TOKEN_TTL_DAYS, created_by="outreach")
                update_url = f"{clean_base}/fbo/update/{tok_info['token']}"
            else:
                update_url = f"{clean_base}/fbo/update/<7-day-token-preview>"

        subject, text_body, html_body = self.compose_outreach_email(
            fbo, update_url=update_url, custom_note=custom_note
        )

        if not send:
            return {
                "ok": True,
                "dry_run": True,
                "sent": False,
                "fbo_id": fbo["id"],
                "icao": fbo["icao"],
                "fbo_name": fbo["name"],
                "recipient": fbo["email"],
                "subject": subject,
                "text_body": text_body,
                "update_url": update_url,
            }

        if not is_smtp_configured():
            raise RuntimeError("SMTP credentials (SMTP_USER / SMTP_PASSWORD) are not configured.")

        smtp_user = os.environ.get("SMTP_USER", "").strip()
        smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip()
        smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
        try:
            smtp_port = int(os.environ.get("SMTP_PORT", "587").strip() or "587")
        except ValueError:
            smtp_port = 587
        smtp_from = os.environ.get("SMTP_FROM", "").strip() or f"AvGas Map <{smtp_user}>"

        msg = EmailMessage(policy=email_policy.SMTP)
        msg["From"] = _assert_no_header_crlf(smtp_from, "From")
        msg["To"] = _assert_no_header_crlf(fbo["email"], "To")
        msg["Subject"] = _assert_no_header_crlf(subject, "Subject")
        msg.set_content(text_body, subtype="plain", charset="utf-8")
        msg.add_alternative(html_body, subtype="html", charset="utf-8")

        try:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=12) as server:
                server.starttls(context=_get_ssl_context(verify=True))
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        except Exception as exc:
            logger.exception(
                "FBO outreach email delivery failed for fbo_id=%s (%s)",
                fbo["id"],
                fbo["icao"],
            )
            err_kind = f"smtp_error:{type(exc).__name__}"[:240]
            with self._write_tx() as conn:
                conn.execute(
                    "INSERT INTO fbo_outreach_log "
                    "(fbo_id, icao, fbo_name, recipient_email, channel, status, detail, created_at, created_iso) "
                    "VALUES (?, ?, ?, ?, 'email', 'failed', ?, ?, ?)",
                    (fbo["id"], fbo["icao"], fbo["name"], fbo["email"], err_kind, now, iso),
                )
            return {
                "ok": False,
                "dry_run": False,
                "sent": False,
                "fbo_id": fbo["id"],
                "icao": fbo["icao"],
                "fbo_name": fbo["name"],
                "recipient": fbo["email"],
                "error": "Failed to send outreach email via SMTP.",
            }

        with self._write_tx() as conn:
            conn.execute(
                "UPDATE fbos SET last_contacted_at = ?, last_contacted_iso = ?, "
                "contact_count = contact_count + 1, updated_at = ?, updated_iso = ? WHERE id = ?",
                (now, iso, now, iso, fbo["id"]),
            )
            conn.execute(
                "INSERT INTO fbo_outreach_log "
                "(fbo_id, icao, fbo_name, recipient_email, channel, status, detail, created_at, created_iso) "
                "VALUES (?, ?, ?, ?, 'email', 'sent', ?, ?, ?)",
                (
                    fbo["id"],
                    fbo["icao"],
                    fbo["name"],
                    fbo["email"],
                    ("with_self_update_link" if update_url else "reply_requested"),
                    now,
                    iso,
                ),
            )

        return {
            "ok": True,
            "dry_run": False,
            "sent": True,
            "fbo_id": fbo["id"],
            "icao": fbo["icao"],
            "fbo_name": fbo["name"],
            "recipient": fbo["email"],
            "subject": subject,
            "update_url": update_url,
            "fbo": self.get_fbo(fbo["id"]),
        }

    def get_outreach_log(self, fbo_id: Optional[int] = None, limit: int = 50) -> List[Dict[str, Any]]:
        lim = max(1, min(500, int(limit)))
        conn = self._connect()
        try:
            if fbo_id is not None:
                rows = conn.execute(
                    "SELECT id, fbo_id, icao, fbo_name, recipient_email, channel, status, detail, created_iso "
                    "FROM fbo_outreach_log WHERE fbo_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                    (int(fbo_id), lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, fbo_id, icao, fbo_name, recipient_email, channel, status, detail, created_iso "
                    "FROM fbo_outreach_log ORDER BY created_at DESC, id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        finally:
            conn.close()

        return [
            {
                "id": int(r[0]),
                "fbo_id": int(r[1]) if r[1] is not None else None,
                "icao": r[2],
                "fbo_name": r[3],
                "recipient_email": r[4],
                "channel": r[5],
                "status": r[6],
                "detail": r[7],
                "created_iso": r[8],
            }
            for r in rows
        ]

    @staticmethod
    def _ident_aliases(icao: str) -> List[str]:
        clean = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean:
            return []
        aliases = [clean]
        if clean.startswith("K") and len(clean) == 4 and clean[1:].isalpha():
            aliases.append(clean[1:])
        elif len(clean) == 3 and clean.isalpha():
            aliases.append("K" + clean)
        return aliases

    def get_airports_needing_contact_backfill(self, limit: int = 50) -> List[str]:
        """
        Return distinct active-FBO airport ICAOs that have not yet had their
        single-airport contact page checked and are missing phone or email.
        Prioritizes airports with active fuel prices and missing phone numbers.
        """
        lim = max(1, min(1000, int(limit)))
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT icao "
                "FROM fbos "
                "WHERE status = 'active' "
                "  AND contact_checked_at IS NULL "
                "  AND (phone = '' OR email = '') "
                "GROUP BY icao "
                "ORDER BY "
                "  MAX(CASE WHEN fuels_json != '{}' AND fuels_json != '' AND last_price_updated_at IS NOT NULL THEN 1 ELSE 0 END) DESC, "
                "  MAX(CASE WHEN phone = '' THEN 1 ELSE 0 END) DESC, "
                "  MAX(COALESCE(last_price_updated_at, 0)) DESC, "
                "  icao ASC "
                "LIMIT ?",
                (lim,),
            ).fetchall()
        finally:
            conn.close()
        return [str(r[0]) for r in rows if r and r[0]]

    def mark_airport_contacts_checked(self, icao: str, checked_at: Optional[float] = None) -> int:
        """
        Stamp contact_checked_at on all FBO rows for an airport so it is retired
        from future contact backfill sweeps even if AirNav publishes no phone/email.
        """
        aliases = self._ident_aliases(icao)
        if not aliases:
            return 0
        ts = time.time() if checked_at is None else float(checked_at)
        placeholders = ",".join("?" for _ in aliases)
        with self._write_tx() as conn:
            cur = conn.execute(
                f"UPDATE fbos SET contact_checked_at = ? WHERE icao IN ({placeholders})",
                (ts, *aliases),
            )
            return int(cur.rowcount or 0)

    def get_contact_backfill_stats(self) -> Dict[str, int]:
        """Return summary counts tracking FBO contact backfill progress."""
        conn = self._connect()
        try:
            airports_needing_backfill = conn.execute(
                "SELECT COUNT(DISTINCT icao) FROM fbos "
                "WHERE status = 'active' AND contact_checked_at IS NULL AND (phone = '' OR email = '')"
            ).fetchone()[0]
            airports_checked = conn.execute(
                "SELECT COUNT(DISTINCT icao) FROM fbos "
                "WHERE status = 'active' AND contact_checked_at IS NOT NULL"
            ).fetchone()[0]
            fbos_with_phone = conn.execute(
                "SELECT COUNT(*) FROM fbos WHERE status = 'active' AND phone != ''"
            ).fetchone()[0]
            fbos_with_email = conn.execute(
                "SELECT COUNT(*) FROM fbos WHERE status = 'active' AND email != ''"
            ).fetchone()[0]
            fbos_total = conn.execute(
                "SELECT COUNT(*) FROM fbos WHERE status = 'active'"
            ).fetchone()[0]
        finally:
            conn.close()
        return {
            "airports_needing_backfill": int(airports_needing_backfill or 0),
            "airports_checked": int(airports_checked or 0),
            "fbos_with_phone": int(fbos_with_phone or 0),
            "fbos_with_email": int(fbos_with_email or 0),
            "fbos_total": int(fbos_total or 0),
        }

    def get_public_contacts_for_icao(self, icao: str) -> Dict[str, Dict[str, Any]]:
        """
        Return public-safe FBO contact, brand, and program fields keyed by name_key for an airport.
        Explicitly excludes email addresses so private outreach contacts never leak publicly.
        """
        aliases = self._ident_aliases(icao)
        if not aliases:
            return {}
        placeholders = ",".join("?" for _ in aliases)
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT name_key, phone, website, unicom_freq, brand, programs_json FROM fbos "
                f"WHERE status = 'active' AND icao IN ({placeholders}) "
                f"  AND (phone != '' OR website != '' OR unicom_freq != '' OR brand != '' OR (programs_json != '' AND programs_json != '[]'))",
                tuple(aliases),
            ).fetchall()
        finally:
            conn.close()

        contacts: Dict[str, Dict[str, Any]] = {}
        for name_key, phone, website, unicom_freq, brand, programs_json in rows:
            if not name_key:
                continue
            entry = contacts.setdefault(
                str(name_key),
                {"phone": "", "website": "", "unicom_freq": "", "brand": "", "programs": []},
            )
            if not entry["phone"] and phone:
                entry["phone"] = str(phone)
            if not entry["website"] and website:
                entry["website"] = str(website)
            if not entry["unicom_freq"] and unicom_freq:
                entry["unicom_freq"] = str(unicom_freq)
            brand_str = str(brand or "").strip()
            if brand_str and brand_str.lower() != "independent" and not entry["brand"]:
                entry["brand"] = brand_str
            row_progs = normalize_fuel_programs(programs_json or "[]", brand=brand_str)
            entry["programs"] = normalize_fuel_programs(
                list(entry["programs"]) + row_progs,
                brand=entry["brand"],
            )
        return contacts

    def get_all_public_contacts_by_icao(self) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """Bulk-load public-safe FBO contacts, brand, and programs (never email) keyed by ICAO."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT icao, name_key, phone, website, unicom_freq, brand, programs_json FROM fbos "
                "WHERE status = 'active' "
                "  AND (phone != '' OR website != '' OR unicom_freq != '' OR brand != '' OR (programs_json != '' AND programs_json != '[]'))"
            ).fetchall()
        finally:
            conn.close()

        by_icao: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for icao, name_key, phone, website, unicom_freq, brand, programs_json in rows:
            if not icao or not name_key:
                continue
            apt_map = by_icao.setdefault(str(icao).upper(), {})
            entry = apt_map.setdefault(
                str(name_key),
                {"phone": "", "website": "", "unicom_freq": "", "brand": "", "programs": []},
            )
            if not entry["phone"] and phone:
                entry["phone"] = str(phone)
            if not entry["website"] and website:
                entry["website"] = str(website)
            if not entry["unicom_freq"] and unicom_freq:
                entry["unicom_freq"] = str(unicom_freq)
            brand_str = str(brand or "").strip()
            if brand_str and brand_str.lower() != "independent" and not entry["brand"]:
                entry["brand"] = brand_str
            row_progs = normalize_fuel_programs(programs_json or "[]", brand=brand_str)
            entry["programs"] = normalize_fuel_programs(
                list(entry["programs"]) + row_progs,
                brand=entry["brand"],
            )
        return by_icao

    def submit_fbo_suggestion(
        self,
        icao: str,
        name: str,
        *,
        brand: str = "",
        programs: Any = None,
        phone: str = "",
        website: str = "",
        notes: str = "",
        user_id: Optional[int] = None,
        user_email: str = "",
        ip: str = "",
    ) -> Dict[str, Any]:
        """Submit a pilot FBO suggestion with input sanitization, rate limiting, and pending dedup."""
        clean_icao = re.sub(r"[^A-Z0-9]", "", (icao or "").upper().strip())
        if not clean_icao or not (3 <= len(clean_icao) <= 5):
            raise ValueError("Valid 3–5 character airport ICAO/ident is required.")
        raw_name = sanitize_plain_text(name, max_len=120)
        if not raw_name or len(raw_name) < 2:
            raise ValueError("FBO name is required (at least 2 characters).")
        clean_name = sanitize_fbo_name(raw_name)
        name_key = normalize_fbo_key(clean_name)

        clean_brand = sanitize_plain_text(brand, max_len=64)
        norm_programs = normalize_fuel_programs(programs, brand=clean_brand)
        programs_json = json.dumps(norm_programs, separators=(",", ":"))
        clean_phone = sanitize_phone(phone)
        clean_website = sanitize_website(website, strict=True)
        clean_notes = sanitize_plain_text(notes, max_len=500)

        clean_email = ""
        if user_email and str(user_email).strip():
            ok_e, norm_e = validate_email_address(user_email)
            clean_email = norm_e if ok_e else sanitize_plain_text(user_email, max_len=160).lower()

        uid: Optional[int] = None
        if user_id is not None:
            try:
                uid = int(user_id)
            except (TypeError, ValueError):
                uid = None

        ip_hash = (
            hmac_ip_hash("fbo_suggestion", ip, db_path=self.db_path)
            if ip and str(ip).strip()
            else ""
        )

        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        cutoff = now - FBO_SUGGESTION_WINDOW_SECONDS

        with self._write_tx() as conn:
            # Check for duplicate pending suggestion for the same (icao, name_key)
            pending_rows = conn.execute(
                f"SELECT {self._SUGGESTION_COLS} FROM fbo_suggestions "
                "WHERE icao = ? AND status = 'pending' ORDER BY id ASC",
                (clean_icao,),
            ).fetchall()
            for prow in pending_rows:
                if normalize_fbo_key(prow[2]) == name_key:
                    sid = int(prow[0])
                    ex_brand = prow[3] or ""
                    ex_progs = normalize_fuel_programs(prow[4] or "[]", brand=ex_brand)
                    ex_phone = prow[5] or ""
                    ex_website = prow[6] or ""
                    ex_notes = prow[7] or ""

                    merged_brand = ex_brand or clean_brand
                    merged_progs = normalize_fuel_programs(ex_progs + norm_programs, brand=merged_brand)
                    merged_phone = ex_phone or clean_phone
                    merged_website = ex_website or clean_website
                    merged_notes = ex_notes or clean_notes
                    merged_progs_json = json.dumps(merged_progs, separators=(",", ":"))

                    if (
                        merged_brand != ex_brand
                        or merged_progs_json != (prow[4] or "[]")
                        or merged_phone != ex_phone
                        or merged_website != ex_website
                        or merged_notes != ex_notes
                    ):
                        conn.execute(
                            "UPDATE fbo_suggestions SET brand = ?, programs_json = ?, phone = ?, "
                            "website = ?, notes = ? WHERE id = ?",
                            (merged_brand, merged_progs_json, merged_phone, merged_website, merged_notes, sid),
                        )
                    refreshed = conn.execute(
                        f"SELECT {self._SUGGESTION_COLS} FROM fbo_suggestions WHERE id = ?",
                        (sid,),
                    ).fetchone()
                    result = self._suggestion_row_to_dict(refreshed)
                    if result is not None:
                        result["deduplicated"] = True
                    return result

            # Enforce daily rate limit (max 10/day per user or IP)
            if uid is not None:
                rl_rows = conn.execute(
                    "SELECT created_at FROM fbo_suggestions "
                    "WHERE submitter_user_id = ? AND created_at >= ? "
                    "ORDER BY created_at ASC",
                    (uid, cutoff),
                ).fetchall()
                if len(rl_rows) >= FBO_SUGGESTION_DAILY_LIMIT:
                    oldest_ts = float(rl_rows[0][0])
                    retry_after = max(1, int(oldest_ts + FBO_SUGGESTION_WINDOW_SECONDS - now))
                    raise FBOSuggestionRateLimitError(
                        "Daily FBO suggestion limit reached. Please try again later.",
                        retry_after=retry_after,
                    )

            if ip_hash:
                rl_rows = conn.execute(
                    "SELECT created_at FROM fbo_suggestions "
                    "WHERE submitter_ip_hash = ? AND created_at >= ? "
                    "ORDER BY created_at ASC",
                    (ip_hash, cutoff),
                ).fetchall()
                if len(rl_rows) >= FBO_SUGGESTION_DAILY_LIMIT:
                    oldest_ts = float(rl_rows[0][0])
                    retry_after = max(1, int(oldest_ts + FBO_SUGGESTION_WINDOW_SECONDS - now))
                    raise FBOSuggestionRateLimitError(
                        "Daily FBO suggestion limit reached. Please try again later.",
                        retry_after=retry_after,
                    )

            cur = conn.execute(
                "INSERT INTO fbo_suggestions ("
                "icao, name, brand, programs_json, phone, website, notes, "
                "submitter_user_id, submitter_email, submitter_ip_hash, status, "
                "created_at, created_iso, reviewed_at, reviewed_by"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL, '')",
                (
                    clean_icao,
                    clean_name,
                    clean_brand,
                    programs_json,
                    clean_phone,
                    clean_website,
                    clean_notes,
                    uid,
                    clean_email,
                    ip_hash,
                    now,
                    iso,
                ),
            )
            new_id = int(cur.lastrowid)
            created_row = conn.execute(
                f"SELECT {self._SUGGESTION_COLS} FROM fbo_suggestions WHERE id = ?",
                (new_id,),
            ).fetchone()

        return self._suggestion_row_to_dict(created_row)

    def list_fbo_suggestions(
        self,
        status: Optional[str] = None,
        limit: int = 150,
    ) -> List[Dict[str, Any]]:
        """List pilot FBO suggestions optionally filtered by status ('pending', 'approved', 'rejected')."""
        lim = max(1, min(500, int(limit)))
        clean_status = str(status or "").strip().lower()
        if clean_status and clean_status not in ("all", "pending", "approved", "rejected"):
            raise ValueError("status must be 'pending', 'approved', 'rejected', or 'all'.")

        conn = self._connect()
        try:
            if clean_status and clean_status != "all":
                rows = conn.execute(
                    f"SELECT {self._SUGGESTION_COLS} FROM fbo_suggestions "
                    "WHERE status = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                    (clean_status, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {self._SUGGESTION_COLS} FROM fbo_suggestions "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        finally:
            conn.close()
        return [d for d in (self._suggestion_row_to_dict(r) for r in rows) if d]

    def count_fbo_suggestions_by_status(self) -> Dict[str, int]:
        """Return counts of FBO suggestions grouped by status."""
        counts = {"pending": 0, "approved": 0, "rejected": 0, "total": 0}
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT status, COUNT(*) FROM fbo_suggestions GROUP BY status"
            ).fetchall()
        finally:
            conn.close()
        total = 0
        for st, cnt in rows:
            n = int(cnt or 0)
            total += n
            key = str(st or "").strip().lower()
            if key in counts:
                counts[key] = n
        counts["total"] = total
        return counts

    def approve_fbo_suggestion(
        self,
        suggestion_id: Any,
        *,
        reviewer: str = "admin",
        overrides: Optional[Dict[str, Any]] = None,
    ) -> Optional[Tuple[Dict[str, Any], Dict[str, Any]]]:
        """Approve a suggestion, upsert into fbos with source='pilot_suggestion', and return (suggestion, fbo)."""
        try:
            sid = int(suggestion_id)
        except (TypeError, ValueError):
            return None

        ov = overrides if isinstance(overrides, dict) else {}
        clean_reviewer = sanitize_plain_text(reviewer or "admin", max_len=120) or "admin"
        now = time.time()
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))

        with self._write_tx() as conn:
            row = conn.execute(
                f"SELECT {self._SUGGESTION_COLS} FROM fbo_suggestions WHERE id = ?",
                (sid,),
            ).fetchone()
            if not row:
                return None
            sug = self._suggestion_row_to_dict(row)

            final_icao = re.sub(r"[^A-Z0-9]", "", str(ov.get("icao") if ov.get("icao") is not None else sug["icao"]).upper().strip())
            if not final_icao or not (3 <= len(final_icao) <= 5):
                raise ValueError("Valid airport ICAO/ident is required.")
            raw_final_name = ov.get("name") if ov.get("name") is not None else sug["name"]
            if not sanitize_plain_text(raw_final_name, max_len=120):
                raise ValueError("FBO name is required.")
            final_name = sanitize_fbo_name(raw_final_name)
            name_key = normalize_fbo_key(final_name)
            final_brand = sanitize_plain_text(
                ov.get("brand") if ov.get("brand") is not None else sug["brand"],
                max_len=64,
            )
            final_phone = sanitize_phone(
                ov.get("phone") if ov.get("phone") is not None else sug["phone"]
            )
            final_website = sanitize_website(
                ov.get("website") if ov.get("website") is not None else sug["website"],
                strict=True,
            )
            final_notes = sanitize_plain_text(
                ov.get("notes") if ov.get("notes") is not None else sug["notes"],
                max_len=500,
            )
            final_unicom = sanitize_plain_text(ov.get("unicom_freq") or "", max_len=16)
            final_contact = sanitize_plain_text(ov.get("contact_name") or "", max_len=100)
            final_email = ""
            if ov.get("email") and str(ov.get("email")).strip():
                ok_e, norm_e = validate_email_address(ov.get("email"))
                if not ok_e:
                    raise ValueError(norm_e)
                final_email = norm_e

            if "programs" in ov and ov["programs"] is not None:
                explicit_progs = normalize_fuel_programs(ov["programs"])
            else:
                explicit_progs = normalize_fuel_programs(sug["programs"])
            sug_progs_json = json.dumps(
                normalize_fuel_programs(explicit_progs, brand=final_brand),
                separators=(",", ":"),
            )

            existing = conn.execute(
                "SELECT id, brand, phone, email, website, unicom_freq, contact_name, notes, programs_json "
                "FROM fbos WHERE icao = ? AND name_key = ?",
                (final_icao, name_key),
            ).fetchone()
            if existing:
                fbo_id = int(existing[0])
                merged_brand = final_brand or (existing[1] or "")
                merged_phone = final_phone or (existing[2] or "")
                merged_email = final_email or (existing[3] or "")
                merged_website = final_website or (existing[4] or "")
                merged_unicom = final_unicom or (existing[5] or "")
                merged_contact = final_contact or (existing[6] or "")
                merged_notes = final_notes or (existing[7] or "")
                if "programs" in ov and ov["programs"] is not None:
                    fbo_progs = explicit_progs
                else:
                    fbo_progs = normalize_fuel_programs(
                        normalize_fuel_programs(existing[8] or "[]") + explicit_progs
                    )
                conn.execute(
                    "UPDATE fbos SET name = ?, brand = ?, phone = ?, email = ?, website = ?, "
                    "unicom_freq = ?, contact_name = ?, notes = ?, programs_json = ?, "
                    "source = 'pilot_suggestion', status = 'active', updated_at = ?, updated_iso = ? "
                    "WHERE id = ?",
                    (
                        final_name,
                        merged_brand,
                        merged_phone,
                        merged_email,
                        merged_website,
                        merged_unicom,
                        merged_contact,
                        merged_notes,
                        json.dumps(fbo_progs, separators=(",", ":")),
                        now,
                        iso,
                        fbo_id,
                    ),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO fbos ("
                    "icao, name, name_key, brand, phone, email, website, unicom_freq, contact_name, notes, "
                    "fuels_json, opt_out, status, source, programs_json, created_at, created_iso, updated_at, updated_iso"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 0, 'active', 'pilot_suggestion', ?, ?, ?, ?, ?)",
                    (
                        final_icao,
                        final_name,
                        name_key,
                        final_brand,
                        final_phone,
                        final_email,
                        final_website,
                        final_unicom,
                        final_contact,
                        final_notes,
                        json.dumps(explicit_progs, separators=(",", ":")),
                        now,
                        iso,
                        now,
                        iso,
                    ),
                )
                fbo_id = int(cur.lastrowid)

            conn.execute(
                "UPDATE fbo_suggestions SET icao = ?, name = ?, brand = ?, programs_json = ?, "
                "phone = ?, website = ?, notes = ?, status = 'approved', reviewed_at = ?, reviewed_by = ? "
                "WHERE id = ?",
                (
                    final_icao,
                    final_name,
                    final_brand,
                    sug_progs_json,
                    final_phone,
                    final_website,
                    final_notes,
                    now,
                    clean_reviewer,
                    sid,
                ),
            )
            updated_sug_row = conn.execute(
                f"SELECT {self._SUGGESTION_COLS} FROM fbo_suggestions WHERE id = ?",
                (sid,),
            ).fetchone()
            fbo_row = conn.execute(
                f"SELECT {self._COLS} FROM fbos WHERE id = ?",
                (fbo_id,),
            ).fetchone()

        return self._suggestion_row_to_dict(updated_sug_row), self._row_to_dict(fbo_row)

    def reject_fbo_suggestion(
        self,
        suggestion_id: Any,
        *,
        reviewer: str = "admin",
    ) -> Optional[Dict[str, Any]]:
        """Mark a pilot FBO suggestion as rejected and return the updated suggestion dict."""
        try:
            sid = int(suggestion_id)
        except (TypeError, ValueError):
            return None

        clean_reviewer = sanitize_plain_text(reviewer or "admin", max_len=120) or "admin"
        now = time.time()

        with self._write_tx() as conn:
            cur = conn.execute(
                "UPDATE fbo_suggestions SET status = 'rejected', reviewed_at = ?, reviewed_by = ? "
                "WHERE id = ?",
                (now, clean_reviewer, sid),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                f"SELECT {self._SUGGESTION_COLS} FROM fbo_suggestions WHERE id = ?",
                (sid,),
            ).fetchone()
        return self._suggestion_row_to_dict(row)

    def get_stats(self) -> Dict[str, Any]:
        cutoff_30d = time.time() - 30 * 86400.0
        conn = self._connect()
        try:
            total_fbos = conn.execute("SELECT COUNT(*) FROM fbos WHERE status = 'active'").fetchone()[0]
            with_phone = conn.execute(
                "SELECT COUNT(*) FROM fbos WHERE status = 'active' AND phone != ''"
            ).fetchone()[0]
            with_email = conn.execute(
                "SELECT COUNT(*) FROM fbos WHERE status = 'active' AND email != ''"
            ).fetchone()[0]
            with_website = conn.execute(
                "SELECT COUNT(*) FROM fbos WHERE status = 'active' AND website != ''"
            ).fetchone()[0]
            direct_updated = conn.execute(
                "SELECT COUNT(*) FROM fbos WHERE status = 'active' AND last_price_source IN ('admin_direct', 'fbo_direct')"
            ).fetchone()[0]
            outreach_30d = conn.execute(
                "SELECT COUNT(*) FROM fbo_outreach_log WHERE status = 'sent' AND created_at >= ?",
                (cutoff_30d,),
            ).fetchone()[0]
            airports_needing_backfill = conn.execute(
                "SELECT COUNT(DISTINCT icao) FROM fbos "
                "WHERE status = 'active' AND contact_checked_at IS NULL AND (phone = '' OR email = '')"
            ).fetchone()[0]
            airports_checked = conn.execute(
                "SELECT COUNT(DISTINCT icao) FROM fbos "
                "WHERE status = 'active' AND contact_checked_at IS NOT NULL"
            ).fetchone()[0]
        finally:
            conn.close()

        return {
            "total_fbos": int(total_fbos or 0),
            "with_phone": int(with_phone or 0),
            "with_email": int(with_email or 0),
            "with_website": int(with_website or 0),
            "direct_updated": int(direct_updated or 0),
            "outreach_30d": int(outreach_30d or 0),
            "airports_needing_backfill": int(airports_needing_backfill or 0),
            "airports_checked": int(airports_checked or 0),
            "smtp_configured": is_smtp_configured(),
        }


def seed_canadian_fbo_contacts(db_path: Optional[str] = None) -> Dict[str, int]:
    """Module-level helper to idempotently seed verified Canadian FBO contacts."""
    resolved_db = os.path.abspath(db_path) if db_path else get_default_db_path()
    store = FBODirectoryStore(resolved_db)
    return store.seed_canadian_fbo_contacts()


def _main(argv: Optional[List[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="AvGas Map FBO Directory CLI")
    parser.add_argument(
        "--seed-ca",
        action="store_true",
        help="Idempotently seed the 26 verified Canadian FBO/airport contacts.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to SQLite database (defaults to data/aerofuel.db).",
    )
    args = parser.parse_args(argv)

    if args.seed_ca:
        res = seed_canadian_fbo_contacts(db_path=args.db)
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
