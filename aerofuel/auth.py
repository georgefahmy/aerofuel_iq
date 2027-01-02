#!/usr/bin/env python3
"""
auth.py
Email + password authentication, 6-digit email verification, password reset,
profile activity tracking, and audit store for AvGas Map.
Verification uses a single-use 6-digit code sent via SMTP (or logged locally when SMTP is unset)
and grants a signed HTTP-only session cookie so verified pilots can manage fuel price updates.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import threading
import time
from contextlib import contextmanager
from email import policy as email_policy
from email.message import EmailMessage
from html import escape
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, List, Optional, Tuple

from werkzeug.security import check_password_hash, generate_password_hash

try:
    from .db import (
        connect_db,
        get_db_lock,
        get_default_db_path,
        rate_limit_ip_key,
        reserve_smtp_slot,
    )
except ImportError:
    from db import (
        connect_db,
        get_db_lock,
        get_default_db_path,
        rate_limit_ip_key,
        reserve_smtp_slot,
    )

AUTH_CODE_TTL_SECONDS = int(os.environ.get("AUTH_CODE_TTL_SECONDS", "900"))
AUTH_CODE_MAX_ATTEMPTS = int(os.environ.get("AUTH_CODE_MAX_ATTEMPTS", "5"))
AUTH_EMAIL_WINDOW_LIMIT = int(os.environ.get("AUTH_EMAIL_WINDOW_LIMIT", "3"))
AUTH_EMAIL_WINDOW_SECONDS = int(os.environ.get("AUTH_EMAIL_WINDOW_SECONDS", "900"))
AUTH_IP_HOURLY_LIMIT = int(os.environ.get("AUTH_IP_HOURLY_LIMIT", "10"))
AUTH_PASSWORD_MIN_LEN = 8
AUTH_PASSWORD_MAX_LEN = 128
AUTH_LOGIN_FAIL_WINDOW_SECONDS = 60
AUTH_LOGIN_FAIL_LIMIT = 15
AUTH_LOGIN_EMAIL_FAIL_WINDOW_SECONDS = int(os.environ.get("AUTH_LOGIN_EMAIL_FAIL_WINDOW_SECONDS", "900"))
AUTH_LOGIN_EMAIL_FAIL_LIMIT = int(os.environ.get("AUTH_LOGIN_EMAIL_FAIL_LIMIT", "10"))
AUTH_VERIFY_IP_WINDOW_SECONDS = int(os.environ.get("AUTH_VERIFY_IP_WINDOW_SECONDS", "300"))
AUTH_VERIFY_IP_LIMIT = int(os.environ.get("AUTH_VERIFY_IP_LIMIT", "25"))
AUTH_ACCOUNT_SENSITIVE_IP_WINDOW_SECONDS = int(os.environ.get("AUTH_ACCOUNT_SENSITIVE_IP_WINDOW_SECONDS", "900"))
AUTH_ACCOUNT_SENSITIVE_IP_LIMIT = int(os.environ.get("AUTH_ACCOUNT_SENSITIVE_IP_LIMIT", "10"))
AUTH_ACCOUNT_SENSITIVE_USER_WINDOW_SECONDS = int(os.environ.get("AUTH_ACCOUNT_SENSITIVE_USER_WINDOW_SECONDS", "900"))
AUTH_ACCOUNT_SENSITIVE_USER_LIMIT = int(os.environ.get("AUTH_ACCOUNT_SENSITIVE_USER_LIMIT", "5"))
DEFAULT_ADMIN_EMAILS = ""
AUTH_PASSWORD_HASH_METHOD = "scrypt:16384:8:1"
_KDF_SEMAPHORE = threading.BoundedSemaphore(2)
_OTP_HMAC_PREFIX = "hmac-sha256:"
_OTP_HMAC_DOMAIN = b"aerofuel-otp-hmac-v1"
_OTP_FALLBACK_KEY_LOCK = threading.Lock()
_OTP_FALLBACK_KEY: Optional[bytes] = None
_OTP_FILE_KEY_CACHE_LOCK = threading.Lock()
_OTP_FILE_KEY_CACHE: Dict[str, Tuple[int, bytes]] = {}
_SUPPRESSED_CODE_EVENTS = ("CODE_REQUEST_SUPPRESSED", "PASSWORD_RESET_SUPPRESSED")
_DUMMY_PASSWORD_HASH: Optional[str] = None
_DUMMY_HASH_LOCK = threading.Lock()
_LOG_ROTATION_LOCK = threading.Lock()
_ROTATING_LOGGERS: Dict[str, logging.Logger] = {}
DEFAULT_PRIORITY_FUEL = "100LL"
VALID_PRIORITY_FUELS = ("100LL", "94UL", "100UL", "100R", "Mogas", "Jet-A", "SAF", "none")
VALID_SERVICE_TYPES = ("any", "self", "full")
VALID_MIN_RUNWAY_FILTERS = ("0", "paved", "2500", "3000", "4000", "5000")
VALID_DISTANCE_UNITS = ("NM", "mi", "km")
_DISTANCE_UNIT_LOOKUP = {"nm": "NM", "mi": "mi", "km": "km"}
VALID_PRICE_DISPLAYS = ("usd_gal", "cad_l")
VALID_NEARBY_SORTS = ("eff_price", "net_savings", "pump_price", "distance")
_HOME_AIRPORT_RE = re.compile(r"^[A-Z0-9]{3,5}$")
DEFAULT_AIRCRAFT_PREFS = {
    "tas": 155,
    "gph": 9.0,
    "usableGal": 42,
    "reserveMin": 45,
    "maxLegHrs": None,
    "cruiseAltFt": None,
    "maxCeilingFt": None,
    "buyGal": 30,
    "opCostPerHr": 0,
    "pavedOnly": True,
    "fuelType": "all",
}
VALID_AIRPLANE_FUELS = ("all", "100LL", "94UL", "100UL", "100R", "Mogas", "Jet-A", "SAF")
_AIRPLANE_FUEL_LOOKUP = {f.lower(): f for f in VALID_AIRPLANE_FUELS}
_AIRPLANE_FUEL_LOOKUP.update({
    "any": "all",
    "none": "all",
    "ul94": "94UL",
    "g100ul": "100UL",
    "jeta": "Jet-A",
    "jet a": "Jet-A",
})
_AIRPLANE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
MAX_AIRPLANE_PROFILES = 15
CANONICAL_FUEL_PROGRAMS: Tuple[str, ...] = (
    "avfuel",
    "titan",
    "phillips66",
    "worldfuel",
    "aeg",
    "shell",
    "caa",
)
_FUEL_DISCOUNT_PROGRAM_LOOKUP: Dict[str, str] = {
    "avfuel": "avfuel",
    "titan": "titan",
    "phillips66": "phillips66",
    "phillips 66": "phillips66",
    "worldfuel": "worldfuel",
    "world fuel": "worldfuel",
    "world fuel services": "worldfuel",
    "ascent": "worldfuel",
    "aeg": "aeg",
    "aeg fuels": "aeg",
    "shell": "shell",
    "caa": "caa",
    "caa preferred": "caa",
}
MAX_AIRPORT_DISCOUNTS = 25
_PRIORITY_FUEL_LOOKUP = {f.lower(): f for f in VALID_PRIORITY_FUELS}
_PRIORITY_FUEL_LOOKUP.update({
    "ul94": "94UL",
    "g100ul": "100UL",
    "jeta": "Jet-A",
    "jet a": "Jet-A",
    "any": "none",
    "lowest": "none",
})


def normalize_priority_fuel(raw: Any) -> Optional[str]:
    """Normalize user priority fuel preference, returning None when invalid."""
    if raw is None or not isinstance(raw, str):
        return None
    return _PRIORITY_FUEL_LOOKUP.get(raw.strip().lower())


def normalize_airplane_fuel(raw: Any) -> Optional[str]:
    """Normalize airplane fuelType preference, returning None when invalid."""
    if raw is None or not isinstance(raw, str):
        return None
    return _AIRPLANE_FUEL_LOOKUP.get(raw.strip().lower())


def normalize_discount_rule(raw: Any, *, strict: bool = False) -> Optional[Dict[str, Any]]:
    """
    Normalize a fuel discount rule to {"type": "flat"|"pct", "value": float} or None (clear).
    - flat: 0.01..5.00 rounded to 2 decimals
    - pct: 0.5..50.0 rounded to 1 decimal
    - bare positive number (or numeric string) normalized as flat
    - 0 / empty / None / {} -> None (remove/clear)
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        if strict:
            raise ValueError("Invalid discount rule value.")
        return None

    if isinstance(raw, (int, float)):
        num = float(raw)
        if not math.isfinite(num):
            if strict:
                raise ValueError("Invalid discount value.")
            return None
        if num == 0.0:
            return None
        if num < 0.01 or num > 5.00:
            if strict:
                raise ValueError("Flat fuel discount must be between $0.01 and $5.00/gal.")
            return None
        return {"type": "flat", "value": round(num, 2)}

    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            num = float(stripped)
        except (TypeError, ValueError):
            if strict:
                raise ValueError(f"Invalid discount value '{stripped}'.")
            return None
        if not math.isfinite(num):
            if strict:
                raise ValueError("Invalid discount value.")
            return None
        if num == 0.0:
            return None
        if num < 0.01 or num > 5.00:
            if strict:
                raise ValueError("Flat fuel discount must be between $0.01 and $5.00/gal.")
            return None
        return {"type": "flat", "value": round(num, 2)}

    if isinstance(raw, dict):
        if not raw:
            return None
        raw_type_val = raw.get("type")
        if raw_type_val is None or (isinstance(raw_type_val, str) and not raw_type_val.strip()):
            norm_type = "flat"
        elif isinstance(raw_type_val, str):
            low_t = raw_type_val.strip().lower()
            if low_t == "flat":
                norm_type = "flat"
            elif low_t in ("pct", "percent", "%"):
                norm_type = "pct"
            else:
                if strict:
                    raise ValueError(f"Invalid discount type '{raw_type_val}'. Use 'flat' or 'pct'.")
                return None
        else:
            if strict:
                raise ValueError("Discount type must be 'flat' or 'pct'.")
            return None

        raw_val = raw.get("value")
        if raw_val is None or (isinstance(raw_val, str) and not raw_val.strip()):
            return None
        if isinstance(raw_val, bool):
            if strict:
                raise ValueError("Invalid discount value.")
            return None
        try:
            num = float(raw_val)
        except (TypeError, ValueError):
            if strict:
                raise ValueError(f"Invalid discount value '{raw_val}'.")
            return None
        if not math.isfinite(num):
            if strict:
                raise ValueError("Invalid discount value.")
            return None
        if num == 0.0:
            return None

        raw_ft = raw.get("fuel_type") if "fuel_type" in raw else raw.get("fuelType")
        norm_ft = "all"
        if raw_ft is not None and str(raw_ft).strip():
            parsed_ft = normalize_airplane_fuel(str(raw_ft))
            if not parsed_ft:
                if strict:
                    raise ValueError(f"Invalid discount fuel_type '{raw_ft}'.")
                return None
            norm_ft = parsed_ft

        if norm_type == "flat":
            if num < 0.01 or num > 5.00:
                if strict:
                    raise ValueError("Flat fuel discount must be between $0.01 and $5.00/gal.")
                return None
            out_rule: Dict[str, Any] = {"type": "flat", "value": round(num, 2)}
            if norm_ft != "all":
                out_rule["fuel_type"] = norm_ft
            return out_rule

        if num < 0.5 or num > 50.0:
            if strict:
                raise ValueError("Percentage fuel discount must be between 0.5% and 50.0%.")
            return None
        out_rule = {"type": "pct", "value": round(num, 1)}
        if norm_ft != "all":
            out_rule["fuel_type"] = norm_ft
        return out_rule

    if strict:
        raise ValueError("Discount rule must be a number or object with 'type' and 'value'.")
    return None


def normalize_fuel_discounts(raw: Any, *, strict: bool = False) -> Dict[str, Dict[str, Any]]:
    """Normalize per-program fuel card discounts keyed by CANONICAL_FUEL_PROGRAMS."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("fuel_discounts must be an object mapping program keys to discount rules.")
        return {}

    out: Dict[str, Dict[str, Any]] = {}
    for raw_key, raw_rule in raw.items():
        cleaned_key = re.sub(r"\s+", " ", str(raw_key or "")).strip().lower()
        canon_key = _FUEL_DISCOUNT_PROGRAM_LOOKUP.get(cleaned_key)
        if not canon_key:
            compact_key = re.sub(r"[^a-z0-9]+", "", cleaned_key)
            canon_key = _FUEL_DISCOUNT_PROGRAM_LOOKUP.get(compact_key)
        if not canon_key:
            if strict:
                raise ValueError(
                    f"Unsupported fuel discount program '{raw_key}'. Choose from: {', '.join(CANONICAL_FUEL_PROGRAMS)}."
                )
            continue
        rule = normalize_discount_rule(raw_rule, strict=strict)
        if rule is not None:
            out[canon_key] = rule
        else:
            out.pop(canon_key, None)

    return {k: out[k] for k in CANONICAL_FUEL_PROGRAMS if k in out}


def normalize_airport_discounts(raw: Any, *, strict: bool = False) -> Dict[str, Dict[str, Any]]:
    """Normalize per-airport fuel discounts keyed by 3–5 char uppercase ICAO/FAA codes (max 25)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("airport_discounts must be an object mapping airport codes to discount rules.")
        return {}

    out: Dict[str, Dict[str, Any]] = {}
    for raw_code, raw_rule in raw.items():
        code = str(raw_code or "").strip().upper()
        if not code or not _HOME_AIRPORT_RE.match(code):
            if strict:
                raise ValueError(
                    f"Invalid airport code '{raw_code}' in airport_discounts. Must be 3–5 alphanumeric characters."
                )
            continue
        rule = normalize_discount_rule(raw_rule, strict=strict)
        if rule is not None:
            if code not in out and len(out) >= MAX_AIRPORT_DISCOUNTS:
                if strict:
                    raise ValueError(
                        f"You can save at most {MAX_AIRPORT_DISCOUNTS} airport-specific discounts."
                    )
                continue
            out[code] = rule
        else:
            out.pop(code, None)

    return out


def default_user_preferences(priority_fuel: str = DEFAULT_PRIORITY_FUEL) -> Dict[str, Any]:
    pf = normalize_priority_fuel(priority_fuel) or DEFAULT_PRIORITY_FUEL
    return {
        "priority_fuel": pf,
        "home_airport": "",
        "service_type": "any",
        "min_runway": "0",
        "distance_unit": "NM",
        "price_display": "usd_gal",
        "default_radius": 50,
        "nearby_sort": "eff_price",
        "fresh_only": False,
        "show_eff_price_on_map": False,
        "aircraft": dict(DEFAULT_AIRCRAFT_PREFS),
        "airplanes": [],
        "default_airplane_id": "",
        "active_airplane_id": "",
        "fuel_discounts": {},
        "airport_discounts": {},
    }


DEFAULT_USER_PREFERENCES = default_user_preferences()


def parse_stored_preferences(raw_json: Any, priority_fuel: str = DEFAULT_PRIORITY_FUEL) -> Dict[str, Any]:
    """Parse stored preferences_json into a normalized dict merged with defaults."""
    base = default_user_preferences(priority_fuel)
    if not raw_json:
        return base
    try:
        parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
    except Exception:
        return base
    if not isinstance(parsed, dict):
        return base
    ok, _msg, merged = validate_and_merge_preferences(base, parsed, lenient=True)
    if ok and merged:
        merged["priority_fuel"] = base["priority_fuel"]
        return merged
    return base


def _parse_bool_pref(val: Any) -> Optional[bool]:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return None


def _parse_max_leg_hrs_pref(raw: Any, *, lenient: bool = False) -> Tuple[bool, str, Optional[float]]:
    """Validate optional maxLegHrs (None/''/0 -> None, otherwise float 0.5..24.0 rounded to 2 decimals)."""
    if raw is None:
        return True, "ok", None
    if isinstance(raw, bool):
        if lenient:
            return True, "ok", None
        return False, "Invalid aircraft value for maxLegHrs.", None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return True, "ok", None
        raw = stripped
    try:
        num = float(raw)
    except (TypeError, ValueError):
        if lenient:
            return True, "ok", None
        return False, "Invalid aircraft value for maxLegHrs.", None
    if not math.isfinite(num):
        if lenient:
            return True, "ok", None
        return False, "Invalid aircraft value for maxLegHrs.", None
    if num == 0.0:
        return True, "ok", None
    if not (0.5 <= num <= 24.0):
        if lenient:
            return True, "ok", None
        return False, "Aircraft maxLegHrs must be between 0.5 and 24 hours (or blank).", None
    return True, "ok", round(num, 2)


def _parse_cruise_alt_ft_pref(raw: Any, *, lenient: bool = False) -> Tuple[bool, str, Optional[int]]:
    """Validate optional cruiseAltFt (None/''/0 -> None, otherwise int 1000..45000)."""
    if raw is None:
        return True, "ok", None
    if isinstance(raw, bool):
        if lenient:
            return True, "ok", None
        return False, "Invalid aircraft value for cruiseAltFt.", None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return True, "ok", None
        raw = stripped
    try:
        num = float(raw)
    except (TypeError, ValueError):
        if lenient:
            return True, "ok", None
        return False, "Invalid aircraft value for cruiseAltFt.", None
    if not math.isfinite(num):
        if lenient:
            return True, "ok", None
        return False, "Invalid aircraft value for cruiseAltFt.", None
    if num == 0.0:
        return True, "ok", None
    if not (1000.0 <= num <= 45000.0):
        if lenient:
            return True, "ok", None
        return False, "Aircraft cruiseAltFt must be between 1000 and 45000 ft (or blank).", None
    return True, "ok", int(round(num))


def _parse_max_ceiling_ft_pref(raw: Any, *, lenient: bool = False) -> Tuple[bool, str, Optional[int]]:
    """Validate optional maxCeilingFt (None/''/0 -> None, otherwise int 2000..45000)."""
    if raw is None:
        return True, "ok", None
    if isinstance(raw, bool):
        if lenient:
            return True, "ok", None
        return False, "Invalid aircraft value for maxCeilingFt.", None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return True, "ok", None
        raw = stripped
    try:
        num = float(raw)
    except (TypeError, ValueError):
        if lenient:
            return True, "ok", None
        return False, "Invalid aircraft value for maxCeilingFt.", None
    if not math.isfinite(num):
        if lenient:
            return True, "ok", None
        return False, "Invalid aircraft value for maxCeilingFt.", None
    if num == 0.0:
        return True, "ok", None
    if not (2000.0 <= num <= 45000.0):
        if lenient:
            return True, "ok", None
        return False, "Aircraft maxCeilingFt must be between 2000 and 45000 ft (or blank).", None
    return True, "ok", int(round(num))


def _validate_airplane_profile(
    raw_item: Any,
    idx: int,
    seen_ids: set[str],
    *,
    lenient: bool = False,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Validate and normalize a single saved airplane profile dict."""
    if not isinstance(raw_item, dict):
        if lenient:
            return True, "skip", None
        return False, f"Airplane profile #{idx + 1} must be an object.", None

    raw_id = str(raw_item.get("id") or "").strip()
    if not raw_id or not _AIRPLANE_ID_RE.match(raw_id) or raw_id in seen_ids:
        if not lenient:
            if not raw_id or not _AIRPLANE_ID_RE.match(raw_id):
                return False, f"Airplane #{idx + 1} id must be 1–40 alphanumeric, '-', or '_' characters.", None
            return False, f"Duplicate airplane id '{raw_id}'.", None
        base_idx = idx + 1
        cand_id = f"plane-{base_idx}"
        while cand_id in seen_ids:
            base_idx += 1
            cand_id = f"plane-{base_idx}"
        clean_id = cand_id
    else:
        clean_id = raw_id
    seen_ids.add(clean_id)

    raw_name = raw_item.get("name")
    clean_name = _CONTROL_CHARS_RE.sub("", str(raw_name if raw_name is not None else "")).strip()
    if not clean_name or len(clean_name) > 48:
        if not lenient:
            return False, f"Airplane '{clean_id}' name must be between 1 and 48 characters.", None
        clean_name = (clean_name[:48].strip() if clean_name else f"Airplane {idx + 1}")

    raw_ft = raw_item.get("fuelType")
    if raw_ft is None or (isinstance(raw_ft, str) and not raw_ft.strip()):
        clean_ft = "all"
    else:
        norm_ft = normalize_airplane_fuel(raw_ft)
        if not norm_ft:
            if not lenient:
                return False, f"Invalid airplane fuelType '{raw_ft}'. Choose one of: {', '.join(VALID_AIRPLANE_FUELS)}.", None
            clean_ft = "all"
        else:
            clean_ft = norm_ft

    profile: Dict[str, Any] = {
        "id": clean_id,
        "name": clean_name,
        "fuelType": clean_ft,
        "tas": DEFAULT_AIRCRAFT_PREFS["tas"],
        "gph": DEFAULT_AIRCRAFT_PREFS["gph"],
        "usableGal": DEFAULT_AIRCRAFT_PREFS["usableGal"],
        "reserveMin": DEFAULT_AIRCRAFT_PREFS["reserveMin"],
        "maxLegHrs": DEFAULT_AIRCRAFT_PREFS["maxLegHrs"],
        "cruiseAltFt": DEFAULT_AIRCRAFT_PREFS["cruiseAltFt"],
        "maxCeilingFt": DEFAULT_AIRCRAFT_PREFS["maxCeilingFt"],
        "buyGal": DEFAULT_AIRCRAFT_PREFS["buyGal"],
        "opCostPerHr": DEFAULT_AIRCRAFT_PREFS["opCostPerHr"],
        "pavedOnly": DEFAULT_AIRCRAFT_PREFS["pavedOnly"],
    }

    numeric_bounds = (
        ("tas", 40.0, 650.0, True),
        ("gph", 1.0, None, False),
        ("usableGal", 8.0, None, True),
        ("reserveMin", 15.0, 180.0, True),
        ("buyGal", 1.0, None, True),
        ("opCostPerHr", 0.0, None, True),
    )
    for field, lo, hi, as_int in numeric_bounds:
        if field not in raw_item or raw_item[field] is None or raw_item[field] == "":
            continue
        if isinstance(raw_item[field], bool):
            if not lenient:
                return False, f"Invalid airplane value for {field}.", None
            continue
        try:
            num = float(raw_item[field])
        except (TypeError, ValueError):
            if not lenient:
                return False, f"Invalid airplane value for {field}.", None
            continue
        if not math.isfinite(num) or num < lo or (hi is not None and num > hi):
            if not lenient:
                if hi is None:
                    return False, f"Airplane {field} must be at least {int(lo)}.", None
                return False, f"Airplane {field} must be between {int(lo)} and {int(hi)}.", None
            continue
        profile[field] = int(round(num)) if as_int else round(num, 1)

    if "maxLegHrs" in raw_item:
        ok_ml, err_ml, ml_val = _parse_max_leg_hrs_pref(raw_item["maxLegHrs"], lenient=lenient)
        if not ok_ml:
            return False, err_ml, None
        profile["maxLegHrs"] = ml_val

    if "cruiseAltFt" in raw_item:
        ok_ca, err_ca, ca_val = _parse_cruise_alt_ft_pref(raw_item["cruiseAltFt"], lenient=lenient)
        if not ok_ca:
            return False, err_ca, None
        profile["cruiseAltFt"] = ca_val

    if "maxCeilingFt" in raw_item:
        ok_mc, err_mc, mc_val = _parse_max_ceiling_ft_pref(raw_item["maxCeilingFt"], lenient=lenient)
        if not ok_mc:
            return False, err_mc, None
        profile["maxCeilingFt"] = mc_val

    if "pavedOnly" in raw_item and raw_item["pavedOnly"] is not None:
        parsed_paved = _parse_bool_pref(raw_item["pavedOnly"])
        if parsed_paved is None:
            if not lenient:
                return False, "Airplane pavedOnly must be a boolean.", None
        else:
            profile["pavedOnly"] = parsed_paved

    return True, "ok", profile


def _aircraft_dict_from_airplane(plane: Dict[str, Any]) -> Dict[str, Any]:
    """Extract legacy aircraft dict fields from a normalized airplane profile."""
    return {
        "tas": plane["tas"],
        "gph": plane["gph"],
        "usableGal": plane["usableGal"],
        "reserveMin": plane["reserveMin"],
        "maxLegHrs": plane.get("maxLegHrs"),
        "cruiseAltFt": plane.get("cruiseAltFt"),
        "maxCeilingFt": plane.get("maxCeilingFt"),
        "buyGal": plane["buyGal"],
        "opCostPerHr": plane["opCostPerHr"],
        "pavedOnly": bool(plane.get("pavedOnly", True)),
        "fuelType": plane.get("fuelType", "all"),
    }


def validate_and_merge_preferences(
    existing: Dict[str, Any],
    updates: Dict[str, Any],
    *,
    lenient: bool = False,
) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    """Validate incoming preference fields and merge into existing normalized preferences."""
    if not isinstance(updates, dict):
        return False, "Invalid preferences payload.", None

    merged = default_user_preferences(existing.get("priority_fuel", DEFAULT_PRIORITY_FUEL))
    for k in (
        "home_airport",
        "service_type",
        "min_runway",
        "distance_unit",
        "price_display",
        "default_radius",
        "nearby_sort",
        "fresh_only",
        "show_eff_price_on_map",
    ):
        if k in existing:
            merged[k] = existing[k]
    if isinstance(existing.get("aircraft"), dict):
        merged["aircraft"] = dict(DEFAULT_AIRCRAFT_PREFS)
        merged["aircraft"].update(existing["aircraft"])
    if isinstance(existing.get("airplanes"), list):
        merged["airplanes"] = [dict(p) for p in existing["airplanes"] if isinstance(p, dict)]
    if isinstance(existing.get("default_airplane_id"), str):
        merged["default_airplane_id"] = existing["default_airplane_id"]
    if isinstance(existing.get("active_airplane_id"), str):
        merged["active_airplane_id"] = existing["active_airplane_id"]
    if isinstance(existing.get("fuel_discounts"), dict):
        merged["fuel_discounts"] = normalize_fuel_discounts(existing["fuel_discounts"], strict=False)
    if isinstance(existing.get("airport_discounts"), dict):
        merged["airport_discounts"] = normalize_airport_discounts(existing["airport_discounts"], strict=False)

    def _pick(*keys: str):
        for k in keys:
            if k in updates:
                return True, updates[k]
        return False, None

    has_pf, raw_pf = _pick("priority_fuel", "priorityFuel")
    if has_pf:
        norm_pf = normalize_priority_fuel(raw_pf)
        if not norm_pf:
            if not lenient:
                return False, f"Invalid priority fuel. Choose one of: {', '.join(VALID_PRIORITY_FUELS)}.", None
        else:
            merged["priority_fuel"] = norm_pf

    has_home, raw_home = _pick("home_airport", "homeAirport")
    if has_home:
        clean_home = str(raw_home or "").strip().upper()
        if clean_home and not _HOME_AIRPORT_RE.match(clean_home):
            if not lenient:
                return False, "Home airport must be a valid 3–5 character ICAO/FAA identifier (or blank).", None
        else:
            merged["home_airport"] = clean_home

    has_svc, raw_svc = _pick("service_type", "serviceType")
    if has_svc:
        clean_svc = str(raw_svc or "").strip().lower()
        if clean_svc not in VALID_SERVICE_TYPES:
            if not lenient:
                return False, f"Invalid service mode. Choose one of: {', '.join(VALID_SERVICE_TYPES)}.", None
        else:
            merged["service_type"] = clean_svc

    has_rwy, raw_rwy = _pick("min_runway", "minRunway")
    if has_rwy:
        clean_rwy = str(raw_rwy if raw_rwy is not None else "").strip().lower()
        if clean_rwy not in VALID_MIN_RUNWAY_FILTERS:
            if not lenient:
                return False, f"Invalid minimum runway filter. Choose one of: {', '.join(VALID_MIN_RUNWAY_FILTERS)}.", None
        else:
            merged["min_runway"] = clean_rwy

    has_unit, raw_unit = _pick("distance_unit", "distanceUnit")
    if has_unit:
        clean_unit = _DISTANCE_UNIT_LOOKUP.get(str(raw_unit or "").strip().lower())
        if not clean_unit:
            if not lenient:
                return False, f"Invalid distance unit. Choose one of: {', '.join(VALID_DISTANCE_UNITS)}.", None
        else:
            merged["distance_unit"] = clean_unit

    has_pd, raw_pd = _pick("price_display", "priceDisplay")
    if has_pd:
        clean_pd = str(raw_pd or "").strip().lower()
        if clean_pd not in VALID_PRICE_DISPLAYS:
            if not lenient:
                return False, f"Invalid price display mode. Choose one of: {', '.join(VALID_PRICE_DISPLAYS)}.", None
        else:
            merged["price_display"] = clean_pd

    has_rad, raw_rad = _pick("default_radius", "defaultRadius")
    if has_rad:
        try:
            rad_val = int(round(float(raw_rad)))
        except (TypeError, ValueError):
            rad_val = -1
        if not (10 <= rad_val <= 500):
            if not lenient:
                return False, "Default scan radius must be between 10 and 500.", None
        else:
            merged["default_radius"] = rad_val

    has_sort, raw_sort = _pick("nearby_sort", "nearbySort")
    if has_sort:
        clean_sort = str(raw_sort or "").strip().lower()
        if clean_sort not in VALID_NEARBY_SORTS:
            if not lenient:
                return False, f"Invalid default sort. Choose one of: {', '.join(VALID_NEARBY_SORTS)}.", None
        else:
            merged["nearby_sort"] = clean_sort

    has_fresh, raw_fresh = _pick("fresh_only", "freshOnly")
    if has_fresh:
        parsed_b = _parse_bool_pref(raw_fresh)
        if parsed_b is None:
            if not lenient:
                return False, "fresh_only must be a boolean.", None
        else:
            merged["fresh_only"] = parsed_b

    has_eff, raw_eff = _pick("show_eff_price_on_map", "showEffPriceOnMap")
    if has_eff:
        parsed_b = _parse_bool_pref(raw_eff)
        if parsed_b is None:
            if not lenient:
                return False, "show_eff_price_on_map must be a boolean.", None
        else:
            merged["show_eff_price_on_map"] = parsed_b

    has_airplanes, raw_airplanes = _pick("airplanes")
    if has_airplanes and raw_airplanes is not None:
        if not isinstance(raw_airplanes, list):
            if not lenient:
                return False, "airplanes must be a list of airplane profiles.", None
        else:
            if len(raw_airplanes) > MAX_AIRPLANE_PROFILES:
                if not lenient:
                    return False, f"You can save at most {MAX_AIRPLANE_PROFILES} airplane profiles.", None
                raw_airplanes = raw_airplanes[:MAX_AIRPLANE_PROFILES]
            validated_planes: List[Dict[str, Any]] = []
            seen_ids: set[str] = set()
            for idx, item in enumerate(raw_airplanes):
                ok_p, err_p, clean_p = _validate_airplane_profile(item, idx, seen_ids, lenient=lenient)
                if not ok_p:
                    return False, err_p, None
                if clean_p is not None:
                    validated_planes.append(clean_p)
            merged["airplanes"] = validated_planes

    valid_plane_ids = {p["id"] for p in merged["airplanes"]}
    first_plane_id = merged["airplanes"][0]["id"] if merged["airplanes"] else ""

    has_def_ap, raw_def_ap = _pick("default_airplane_id", "defaultAirplaneId")
    if has_def_ap:
        clean_def_ap = str(raw_def_ap or "").strip()
        if clean_def_ap and clean_def_ap not in valid_plane_ids:
            if not lenient:
                return False, "default_airplane_id must match one of your saved airplanes.", None
            merged["default_airplane_id"] = first_plane_id
        else:
            merged["default_airplane_id"] = clean_def_ap
    elif merged["default_airplane_id"] and merged["default_airplane_id"] not in valid_plane_ids:
        merged["default_airplane_id"] = first_plane_id
    elif lenient and not merged["default_airplane_id"] and first_plane_id:
        merged["default_airplane_id"] = first_plane_id

    has_act_ap, raw_act_ap = _pick("active_airplane_id", "activeAirplaneId")
    if has_act_ap:
        clean_act_ap = str(raw_act_ap or "").strip()
        if clean_act_ap and clean_act_ap not in valid_plane_ids:
            if not lenient:
                return False, "active_airplane_id must match one of your saved airplanes.", None
            merged["active_airplane_id"] = merged["default_airplane_id"] or first_plane_id
        else:
            merged["active_airplane_id"] = clean_act_ap
    elif merged["active_airplane_id"] and merged["active_airplane_id"] not in valid_plane_ids:
        merged["active_airplane_id"] = merged["default_airplane_id"] or first_plane_id
    elif lenient and not merged["active_airplane_id"] and first_plane_id:
        merged["active_airplane_id"] = merged["default_airplane_id"] or first_plane_id

    has_ac, raw_ac = _pick("aircraft")
    if has_ac and raw_ac is not None:
        if not isinstance(raw_ac, dict):
            if not lenient:
                return False, "aircraft must be an object.", None
        else:
            ac_bounds = (
                ("tas", 40.0, 650.0, True),
                ("gph", 1.0, None, False),
                ("usableGal", 8.0, None, True),
                ("reserveMin", 15.0, 180.0, True),
                ("buyGal", 1.0, None, True),
                ("opCostPerHr", 0.0, None, True),
            )
            next_ac = dict(merged["aircraft"])
            for field, lo, hi, as_int in ac_bounds:
                if field not in raw_ac or raw_ac[field] is None or raw_ac[field] == "":
                    continue
                if isinstance(raw_ac[field], bool):
                    if not lenient:
                        return False, f"Invalid aircraft value for {field}.", None
                    continue
                try:
                    num = float(raw_ac[field])
                except (TypeError, ValueError):
                    if not lenient:
                        return False, f"Invalid aircraft value for {field}.", None
                    continue
                if not math.isfinite(num) or num < lo or (hi is not None and num > hi):
                    if not lenient:
                        if hi is None:
                            return False, f"Aircraft {field} must be at least {int(lo)}.", None
                        return False, f"Aircraft {field} must be between {int(lo)} and {int(hi)}.", None
                    continue
                next_ac[field] = int(round(num)) if as_int else round(num, 1)

            if "maxLegHrs" in raw_ac:
                ok_ml, err_ml, ml_val = _parse_max_leg_hrs_pref(raw_ac["maxLegHrs"], lenient=lenient)
                if not ok_ml:
                    return False, err_ml, None
                next_ac["maxLegHrs"] = ml_val

            if "cruiseAltFt" in raw_ac:
                ok_ca, err_ca, ca_val = _parse_cruise_alt_ft_pref(raw_ac["cruiseAltFt"], lenient=lenient)
                if not ok_ca:
                    return False, err_ca, None
                next_ac["cruiseAltFt"] = ca_val

            if "maxCeilingFt" in raw_ac:
                ok_mc, err_mc, mc_val = _parse_max_ceiling_ft_pref(raw_ac["maxCeilingFt"], lenient=lenient)
                if not ok_mc:
                    return False, err_mc, None
                next_ac["maxCeilingFt"] = mc_val

            if "pavedOnly" in raw_ac and raw_ac["pavedOnly"] is not None:
                parsed_paved = _parse_bool_pref(raw_ac["pavedOnly"])
                if parsed_paved is None:
                    if not lenient:
                        return False, "Aircraft pavedOnly must be a boolean.", None
                else:
                    next_ac["pavedOnly"] = parsed_paved

            if "fuelType" in raw_ac:
                raw_ac_ft = raw_ac["fuelType"]
                if raw_ac_ft is None or (isinstance(raw_ac_ft, str) and not raw_ac_ft.strip()):
                    next_ac["fuelType"] = "all"
                else:
                    norm_ac_ft = normalize_airplane_fuel(raw_ac_ft)
                    if not norm_ac_ft:
                        if not lenient:
                            return False, f"Invalid aircraft fuelType '{raw_ac_ft}'.", None
                    else:
                        next_ac["fuelType"] = norm_ac_ft

            merged["aircraft"] = next_ac
    elif (has_airplanes or has_act_ap or has_def_ap) and merged["airplanes"]:
        # Sync legacy `aircraft` dict from active (or default/first) airplane when `aircraft` wasn't explicitly sent
        target_id = merged["active_airplane_id"] or merged["default_airplane_id"] or first_plane_id
        selected_plane = next((p for p in merged["airplanes"] if p["id"] == target_id), merged["airplanes"][0])
        merged["aircraft"] = _aircraft_dict_from_airplane(selected_plane)

    has_fd, raw_fd = _pick("fuel_discounts", "fuelDiscounts")
    if has_fd:
        if raw_fd is None:
            merged["fuel_discounts"] = {}
        else:
            try:
                merged["fuel_discounts"] = normalize_fuel_discounts(raw_fd, strict=not lenient)
            except ValueError as exc:
                return False, str(exc), None

    has_ad, raw_ad = _pick("airport_discounts", "airportDiscounts")
    if has_ad:
        if raw_ad is None:
            merged["airport_discounts"] = {}
        else:
            try:
                merged["airport_discounts"] = normalize_airport_discounts(raw_ad, strict=not lenient)
            except ValueError as exc:
                return False, str(exc), None

    return True, "ok", merged


def get_configured_admin_emails() -> frozenset[str]:
    """Return the normalized set of configured admin email addresses."""
    raw = os.environ.get("AEROFUEL_ADMIN_EMAILS", DEFAULT_ADMIN_EMAILS)
    emails = []
    for part in re.split(r"[,;\s]+", str(raw or "")):
        clean = part.strip().lower()
        if clean:
            emails.append(clean)
    return frozenset(emails)


def is_configured_admin_email(raw_email: Any) -> bool:
    """Return True when the given email belongs to the configured admin allowlist."""
    clean = str(raw_email or "").strip().lower()
    if not clean:
        return False
    return clean in get_configured_admin_emails()

_EMAIL_RE = re.compile(
    r"^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)

DISPOSABLE_EMAIL_DOMAINS = frozenset({
    "mailinator.com",
    "guerrillamail.com",
    "10minutemail.com",
    "tempmail.com",
    "temp-mail.org",
    "yopmail.com",
    "throwaway.email",
    "sharklasers.com",
    "trashmail.com",
    "dispostable.com",
    "maildrop.cc",
    "fakeinbox.com",
    "getnada.com",
    "example.com",
    "example.org",
    "example.net",
    "test.com",
    "localhost",
    "invalid",
})


class AuthRateLimitError(RuntimeError):
    """Raised when verification code or login requests exceed email or IP rate limits."""

    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after or 1))


class AccountExistsError(ValueError):
    """Raised when registering an email that already belongs to a verified account."""


class VerificationNotEligibleError(LookupError):
    """Raised when a verification or password-reset code cannot be issued for an email."""

    def __init__(self, message: str, reason: str = "not_eligible"):
        super().__init__(message)
        self.reason = str(reason or "not_eligible")


def _hash_password(password: str) -> str:
    """Hash a user password using scrypt:16384:8:1 gated by the bounded KDF semaphore."""
    with _KDF_SEMAPHORE:
        return generate_password_hash(password, method=AUTH_PASSWORD_HASH_METHOD)


def _verify_password(pwhash: str, password: str) -> bool:
    """Verify a password hash (scrypt:16384:8:1 or legacy scrypt:32768:8:1) under the KDF semaphore."""
    with _KDF_SEMAPHORE:
        return check_password_hash(pwhash, password)


def _derive_otp_hmac_key(secret_material: bytes) -> bytes:
    """Derive a domain-separated HMAC-SHA256 key for short-lived 6-digit OTPs."""
    return hmac.new(secret_material, _OTP_HMAC_DOMAIN, hashlib.sha256).digest()


def _get_otp_hmac_key(db_path: Optional[str] = None) -> bytes:
    """Derive a deterministic OTP HMAC key from AEROFUEL_SECRET_KEY / .secret_key, with process fallback."""
    env_key = os.environ.get("AEROFUEL_SECRET_KEY", "").strip() or os.environ.get("SECRET_KEY", "").strip()
    if env_key:
        return _derive_otp_hmac_key(env_key.encode("utf-8"))

    candidates: List[str] = []
    if db_path:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(db_path)), ".secret_key"))
    data_dir = os.environ.get("AEROFUEL_DATA_DIR") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
    )
    default_key_path = os.path.join(os.path.abspath(data_dir), ".secret_key")
    if default_key_path not in candidates:
        candidates.append(default_key_path)

    for key_path in candidates:
        try:
            st = os.stat(key_path)
        except OSError:
            continue
        mtime_ns = int(st.st_mtime_ns)
        with _OTP_FILE_KEY_CACHE_LOCK:
            cached = _OTP_FILE_KEY_CACHE.get(key_path)
            if cached is not None and cached[0] == mtime_ns:
                return cached[1]
        try:
            with open(key_path, "r", encoding="utf-8") as fh:
                raw_secret = fh.read().strip()
        except OSError:
            continue
        if raw_secret:
            derived = _derive_otp_hmac_key(raw_secret.encode("utf-8"))
            with _OTP_FILE_KEY_CACHE_LOCK:
                _OTP_FILE_KEY_CACHE[key_path] = (mtime_ns, derived)
            return derived

    global _OTP_FALLBACK_KEY
    if _OTP_FALLBACK_KEY is None:
        with _OTP_FALLBACK_KEY_LOCK:
            if _OTP_FALLBACK_KEY is None:
                _OTP_FALLBACK_KEY = _derive_otp_hmac_key(secrets.token_bytes(32))
    return _OTP_FALLBACK_KEY


def _hash_otp_code(code: str, db_path: Optional[str] = None) -> str:
    """Compute a fast keyed HMAC-SHA256 digest for a short-lived 6-digit OTP."""
    key = _get_otp_hmac_key(db_path)
    digest = hmac.new(key, code.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{_OTP_HMAC_PREFIX}{digest}"


def _verify_otp_hmac(code_hash: str, code: str, db_path: Optional[str] = None) -> bool:
    """Constant-time verification for an HMAC-SHA256 OTP digest."""
    expected = _hash_otp_code(code, db_path)
    return hmac.compare_digest(code_hash, expected)


def _get_dummy_password_hash() -> str:
    """Return a lazily-initialized scrypt hash for constant-time unknown-account login checks."""
    global _DUMMY_PASSWORD_HASH
    if _DUMMY_PASSWORD_HASH is None:
        with _DUMMY_HASH_LOCK:
            if _DUMMY_PASSWORD_HASH is None:
                _DUMMY_PASSWORD_HASH = _hash_password(
                    "aerofuel-constant-time-dummy-password-v1"
                )
    return _DUMMY_PASSWORD_HASH


def _is_password_within_limit(raw_password: Any) -> bool:
    return isinstance(raw_password, str) and 0 < len(raw_password) <= AUTH_PASSWORD_MAX_LEN


class _LockedRotatingFileHandler(RotatingFileHandler):
    """Multi-process-safe RotatingFileHandler guarded by POSIX fcntl.flock and inode verification."""

    def __init__(self, filename: str, *args: Any, **kwargs: Any) -> None:
        self._lock_path = f"{filename}.lock"
        super().__init__(filename, *args, **kwargs)
        try:
            if os.path.exists(self.baseFilename):
                os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass

    def _reopen_if_rotated(self) -> None:
        if self.stream is None:
            self.stream = self._open()
            return
        try:
            path_stat = os.stat(self.baseFilename)
            stream_stat = os.fstat(self.stream.fileno())
            if path_stat.st_ino != stream_stat.st_ino or path_stat.st_dev != stream_stat.st_dev:
                self.stream.close()
                self.stream = self._open()
        except OSError:
            try:
                self.stream.close()
            except Exception:
                pass
            self.stream = self._open()

    def doRollover(self) -> None:
        super().doRollover()
        try:
            if os.path.exists(self.baseFilename):
                os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass

    def emit(self, record: logging.LogRecord) -> None:
        lock_fd = None
        try:
            import fcntl

            lock_fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            self._reopen_if_rotated()
            super().emit(record)
        except ImportError:
            super().emit(record)
        except Exception:
            self.handleError(record)
        finally:
            if lock_fd is not None:
                try:
                    import fcntl

                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass


def get_rotating_file_logger(
    log_file: str,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
) -> logging.Logger:
    """Return a thread- and multi-process-safe RotatingFileHandler logger writing raw lines to log_file."""
    abs_path = os.path.abspath(log_file)
    with _LOG_ROTATION_LOCK:
        existing = _ROTATING_LOGGERS.get(abs_path)
        if existing is not None:
            return existing
        log_dir = os.path.dirname(abs_path)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        logger = logging.getLogger(f"aerofuel.file.{abs_path}")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        for h in list(logger.handlers):
            logger.removeHandler(h)
        handler = _LockedRotatingFileHandler(
            abs_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        _ROTATING_LOGGERS[abs_path] = logger
        return logger


def validate_password_strength(raw_password: Any) -> Tuple[bool, str]:
    """Validate pilot account password length and basic character mix."""
    if not raw_password or not isinstance(raw_password, str):
        return False, "Password is required."
    if len(raw_password) < AUTH_PASSWORD_MIN_LEN:
        return False, f"Password must be at least {AUTH_PASSWORD_MIN_LEN} characters."
    if len(raw_password) > AUTH_PASSWORD_MAX_LEN:
        return False, f"Password must be at most {AUTH_PASSWORD_MAX_LEN} characters."
    if not re.search(r"[A-Za-z]", raw_password) or not re.search(r"[0-9]", raw_password):
        return False, "Password must include at least one letter and one number."
    return True, raw_password


def validate_email_address(raw_email: Any) -> Tuple[bool, str]:
    """Validate, normalize, and screen an email address against disposable/fake domains."""
    if not raw_email or not isinstance(raw_email, str):
        return False, "Email address is required."
    clean = raw_email.strip().lower()
    if not clean:
        return False, "Email address is required."
    if len(clean) > 254:
        return False, "Email address is too long."
    local, _, domain = clean.partition("@")
    if not local or not domain or len(local) > 64 or ".." in clean or not _EMAIL_RE.match(clean):
        return False, "Please enter a valid email address."
    if domain in DISPOSABLE_EMAIL_DOMAINS or any(
        domain.endswith("." + blocked) for blocked in DISPOSABLE_EMAIL_DOMAINS
    ):
        return False, "Please use a real, non-disposable email address."
    return True, clean


def is_smtp_configured() -> bool:
    """Return True when SMTP credentials are configured for outbound verification emails."""
    return bool(
        os.environ.get("SMTP_USER", "").strip()
        and os.environ.get("SMTP_PASSWORD", "").strip()
    )


def send_verification_email(
    recipient_email: str,
    code: str,
    ttl_minutes: int = 15,
    purpose: str = "verify",
    db_path: Optional[str] = None,
) -> Tuple[bool, str]:
    """Send a 6-digit verification code via SMTP TLS (matching sky_art configuration)."""
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASSWORD", "").strip()
    smtp_host = os.environ.get("SMTP_HOST", "smtp.gmail.com").strip() or "smtp.gmail.com"
    try:
        smtp_port = int(os.environ.get("SMTP_PORT", "587").strip() or "587")
    except ValueError:
        smtp_port = 587
    smtp_from = os.environ.get("SMTP_FROM", "").strip() or f"AvGas Map <{smtp_user}>"

    if not (smtp_user and smtp_pass):
        return False, "SMTP credentials not configured."

    clean_purpose = (purpose or "verify").strip().lower()
    if clean_purpose == "reset":
        subject = f"AvGas Map Password Reset Code: {code}"
        headline = "AvGas Map — Password Reset"
        lead_text = (
            f"Enter this 6-digit code to reset the password for <strong>{escape(recipient_email)}</strong>:"
        )
        plain_action = "reset your AvGas Map password"
    else:
        subject = f"AvGas Map Verification Code: {code}"
        headline = "AvGas Map — Pilot Verification"
        lead_text = (
            f"Enter this 6-digit code to verify <strong>{escape(recipient_email)}</strong> "
            "and activate your AvGas Map pilot account:"
        )
        plain_action = "verify your email for AvGas Map"

    text_body = (
        f"Your AvGas Map verification code is: {code}\n\n"
        f"Use this code to {plain_action}. This code expires in {ttl_minutes} minutes and works once.\n"
        "If you did not request this code, you can safely ignore this email.\n"
    )
    html_body = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 480px; margin: 0 auto; padding: 24px; background: #0f172a; color: #e2e8f0; border-radius: 12px; border: 1px solid #334155;">
      <div style="font-size: 16px; font-weight: 700; color: #38bdf8; margin-bottom: 12px;">✈️ {headline}</div>
      <p style="margin: 0 0 16px; font-size: 14px; line-height: 1.5; color: #cbd5e1;">
        {lead_text}
      </p>
      <div style="font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 28px; font-weight: 800; letter-spacing: 6px; text-align: center; padding: 14px 16px; margin: 0 0 16px; background: #1e293b; color: #34d399; border-radius: 8px; border: 1px solid rgba(16, 185, 129, 0.4);">
        {escape(code)}
      </div>
      <p style="margin: 0; font-size: 12px; color: #94a3b8;">
        Expires in {int(ttl_minutes)} minutes. Single use only. If you did not request this code, ignore this message.
      </p>
    </div>
    """

    try:
        for hdr_val in (smtp_from, recipient_email, subject):
            if "\r" in str(hdr_val) or "\n" in str(hdr_val):
                return False, "Invalid characters in email header."

        resolved_db_path = db_path or get_default_db_path()
        slot_ok, slot_msg = reserve_smtp_slot(
            resolved_db_path,
            category="auth",
            recipient=recipient_email,
        )
        if not slot_ok:
            return False, slot_msg

        msg = EmailMessage(policy=email_policy.SMTP)
        msg["From"] = smtp_from
        msg["To"] = recipient_email
        msg["Subject"] = subject
        msg.set_content(text_body, subtype="plain", charset="utf-8")
        msg.add_alternative(html_body, subtype="html", charset="utf-8")

        try:
            from .airnav_client import _get_ssl_context
        except ImportError:
            try:
                from airnav_client import _get_ssl_context
            except ImportError:
                _get_ssl_context = None
        tls_ctx = _get_ssl_context(verify=True) if _get_ssl_context else ssl.create_default_context()
        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
            server.starttls(context=tls_ctx)
            server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        return True, "Verification email sent."
    except Exception as exc:
        return False, str(exc)


def send_password_reset_email(
    recipient_email: str,
    code: str,
    ttl_minutes: int = 15,
    db_path: Optional[str] = None,
) -> Tuple[bool, str]:
    """Send a 6-digit password reset code via SMTP TLS (subject to global SMTP budget)."""
    return send_verification_email(
        recipient_email=recipient_email,
        code=code,
        ttl_minutes=ttl_minutes,
        purpose="reset",
        db_path=db_path,
    )


def sanitize_audit_value(value: Any, max_len: int = 200) -> str:
    """Sanitize a dynamic value before interpolating into pipe-delimited audit log lines."""
    cleaned = re.sub(r"[\r\n|\x00]+", " ", str(value or "")).strip()
    if max_len > 0:
        return cleaned[:max_len]
    return cleaned


def append_audit_log(log_file: Optional[str], tag: str, detail: str) -> None:
    """Append a structured audit event line to AEROFUEL_LOG_FILE safely with rotation."""
    if not log_file:
        return
    clean_tag = re.sub(r"[^A-Z0-9_-]", "", (tag or "AUDIT").upper()) or "AUDIT"
    clean_detail = re.sub(r"[\r\n]+", " ", str(detail or "")).strip()
    ts = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    line = f"{ts} | [{clean_tag}] | {clean_detail}"
    try:
        logger = get_rotating_file_logger(log_file)
        logger.info(line)
    except OSError:
        pass


_USER_COLUMNS = (
    "id, email, email_verified, created_at, created_iso, verified_at, verified_iso, "
    "last_login_at, last_login_iso, last_ip, report_count, status, password_hash, role, "
    "priority_fuel, session_version, preferences_json"
)


class AuthStore:
    """Thread- and multi-worker-safe SQLite store for pilot accounts, passwords, OTP codes, and audit events."""

    def __init__(
        self,
        db_path: str,
        code_ttl_seconds: Optional[int] = None,
        max_attempts: Optional[int] = None,
        email_window_limit: Optional[int] = None,
        email_window_seconds: Optional[int] = None,
        ip_hourly_limit: Optional[int] = None,
    ):
        self.db_path = os.path.abspath(db_path)
        db_dir = os.path.dirname(self.db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self.code_ttl_seconds = AUTH_CODE_TTL_SECONDS if code_ttl_seconds is None else int(code_ttl_seconds)
        self.max_attempts = AUTH_CODE_MAX_ATTEMPTS if max_attempts is None else int(max_attempts)
        self.email_window_limit = (
            AUTH_EMAIL_WINDOW_LIMIT if email_window_limit is None else int(email_window_limit)
        )
        self.email_window_seconds = (
            AUTH_EMAIL_WINDOW_SECONDS if email_window_seconds is None else int(email_window_seconds)
        )
        self.ip_hourly_limit = AUTH_IP_HOURLY_LIMIT if ip_hourly_limit is None else int(ip_hourly_limit)
        self._lock = get_db_lock(self.db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        return connect_db(self.db_path)

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS users ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "email TEXT UNIQUE NOT NULL, "
                    "email_verified INTEGER NOT NULL DEFAULT 0, "
                    "created_at REAL NOT NULL, "
                    "created_iso TEXT NOT NULL, "
                    "verified_at REAL, "
                    "verified_iso TEXT, "
                    "last_login_at REAL, "
                    "last_login_iso TEXT, "
                    "last_ip TEXT NOT NULL DEFAULT '', "
                    "report_count INTEGER NOT NULL DEFAULT 0, "
                    "status TEXT NOT NULL DEFAULT 'active', "
                    "password_hash TEXT NOT NULL DEFAULT '', "
                    "role TEXT NOT NULL DEFAULT 'user', "
                    "priority_fuel TEXT NOT NULL DEFAULT '100LL', "
                    "session_version INTEGER NOT NULL DEFAULT 1, "
                    "preferences_json TEXT NOT NULL DEFAULT '{}')"
                )
                cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(users)").fetchall()
                }
                if "password_hash" not in cols:
                    conn.execute(
                        "ALTER TABLE users ADD COLUMN password_hash TEXT NOT NULL DEFAULT ''"
                    )
                migrated_role_col = "role" not in cols
                if migrated_role_col:
                    conn.execute(
                        "ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'user'"
                    )
                if "priority_fuel" not in cols:
                    conn.execute(
                        "ALTER TABLE users ADD COLUMN priority_fuel TEXT NOT NULL DEFAULT '100LL'"
                    )
                if "session_version" not in cols:
                    conn.execute(
                        "ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 1"
                    )
                if "preferences_json" not in cols:
                    conn.execute(
                        "ALTER TABLE users ADD COLUMN preferences_json TEXT NOT NULL DEFAULT '{}'"
                    )
                if migrated_role_col:
                    admin_emails = sorted(get_configured_admin_emails())
                    if admin_emails:
                        placeholders = ",".join("?" for _ in admin_emails)
                        conn.execute(
                            f"UPDATE users SET role = 'admin' "
                            f"WHERE LOWER(email) IN ({placeholders}) "
                            f"AND email_verified = 1 AND status = 'active' AND role != 'admin'",
                            admin_emails,
                        )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS email_verification_codes ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "email TEXT NOT NULL, "
                    "code_hash TEXT NOT NULL, "
                    "purpose TEXT NOT NULL DEFAULT 'verify', "
                    "created_at REAL NOT NULL, "
                    "expires_at REAL NOT NULL, "
                    "attempts INTEGER NOT NULL DEFAULT 0, "
                    "used INTEGER NOT NULL DEFAULT 0, "
                    "ip_address TEXT NOT NULL DEFAULT '')"
                )
                code_cols = {
                    row[1]
                    for row in conn.execute("PRAGMA table_info(email_verification_codes)").fetchall()
                }
                if "purpose" not in code_cols:
                    conn.execute(
                        "ALTER TABLE email_verification_codes ADD COLUMN purpose TEXT NOT NULL DEFAULT 'verify'"
                    )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_verif_email_created "
                    "ON email_verification_codes(email, created_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_verif_ip_created "
                    "ON email_verification_codes(ip_address, created_at)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS auth_events ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "event_type TEXT NOT NULL, "
                    "email TEXT NOT NULL DEFAULT '', "
                    "user_id INTEGER, "
                    "ip_address TEXT NOT NULL DEFAULT '', "
                    "detail TEXT NOT NULL DEFAULT '', "
                    "created_at REAL NOT NULL, "
                    "created_iso TEXT NOT NULL)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_auth_events_created "
                    "ON auth_events(created_at, event_type)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_auth_events_ip_created "
                    "ON auth_events(ip_address, event_type, created_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_auth_events_email_created "
                    "ON auth_events(email, event_type, created_at)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_auth_events_user_created "
                    "ON auth_events(user_id, event_type, created_at)"
                )
            finally:
                conn.close()

    def ensure_configured_admins_bootstrapped(self) -> int:
        """Promote verified active users matching AEROFUEL_ADMIN_EMAILS to role='admin'. Returns rows updated."""
        admin_emails = sorted(get_configured_admin_emails())
        if not admin_emails:
            return 0
        placeholders = ",".join("?" for _ in admin_emails)
        with self._write_tx() as conn:
            cur = conn.execute(
                f"UPDATE users SET role = 'admin' "
                f"WHERE LOWER(email) IN ({placeholders}) "
                f"AND email_verified = 1 AND status = 'active' AND role != 'admin'",
                admin_emails,
            )
            return max(0, int(cur.rowcount or 0))

    bootstrap_configured_admins = ensure_configured_admins_bootstrapped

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
    def _user_row_to_dict(row) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        pw_hash = row[12] or "" if len(row) > 12 else ""
        email = row[1]
        email_verified = bool(row[2])
        status = row[11]
        raw_role = (row[13] or "user").strip().lower() if len(row) > 13 else "user"
        raw_pf = row[14] if len(row) > 14 else DEFAULT_PRIORITY_FUEL
        priority_fuel = normalize_priority_fuel(raw_pf) or DEFAULT_PRIORITY_FUEL
        session_version = int(row[15]) if (len(row) > 15 and row[15] is not None) else 1
        raw_prefs_json = row[16] if len(row) > 16 else "{}"
        preferences = parse_stored_preferences(raw_prefs_json, priority_fuel=priority_fuel)
        is_admin = bool(
            email_verified
            and status == "active"
            and raw_role == "admin"
        )
        return {
            "id": int(row[0]),
            "email": email,
            "email_verified": email_verified,
            "created_at": float(row[3]),
            "created_iso": row[4],
            "verified_at": float(row[5]) if row[5] is not None else None,
            "verified_iso": row[6],
            "last_login_at": float(row[7]) if row[7] is not None else None,
            "last_login_iso": row[8],
            "last_ip": row[9] or "",
            "report_count": int(row[10] or 0),
            "status": status,
            "has_password": bool(pw_hash),
            "password_hash": pw_hash,
            "role": "admin" if is_admin else "user",
            "is_admin": is_admin,
            "priority_fuel": priority_fuel,
            "preferences": preferences,
            "session_version": session_version,
        }

    @staticmethod
    def _public_user_dict(user: Dict[str, Any]) -> Dict[str, Any]:
        pf = user.get("priority_fuel") or DEFAULT_PRIORITY_FUEL
        prefs = user.get("preferences")
        if not isinstance(prefs, dict):
            prefs = default_user_preferences(pf)
        return {
            "id": user["id"],
            "email": user["email"],
            "email_verified": user["email_verified"],
            "has_password": bool(user.get("has_password")),
            "created_iso": user.get("created_iso"),
            "verified_iso": user["verified_iso"],
            "last_login_iso": user["last_login_iso"],
            "report_count": user["report_count"],
            "role": user.get("role", "user"),
            "is_admin": bool(user.get("is_admin", False)),
            "priority_fuel": pf,
            "preferences": prefs,
        }

    @staticmethod
    def _insert_event(
        conn: sqlite3.Connection,
        event_type: str,
        email: str = "",
        user_id: Optional[int] = None,
        ip: str = "",
        detail: str = "",
        now: Optional[float] = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
        raw_ip = str(ip or "").strip()
        ip_key = rate_limit_ip_key(raw_ip) if raw_ip else ""
        safe_email = sanitize_audit_value(str(email or "").strip().lower(), max_len=254)
        conn.execute(
            "INSERT INTO auth_events "
            "(event_type, email, user_id, ip_address, detail, created_at, created_iso) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                str(event_type or "").strip().upper()[:40],
                safe_email,
                int(user_id) if user_id is not None else None,
                ip_key[:64],
                re.sub(r"[\r\n\x00]+", " ", str(detail or "")).strip()[:240],
                ts,
                ts_iso,
            ),
        )

    def record_event(
        self,
        event_type: str,
        email: str = "",
        user_id: Optional[int] = None,
        ip: str = "",
        detail: str = "",
    ) -> None:
        with self._write_tx() as conn:
            self._insert_event(
                conn,
                event_type=event_type,
                email=email,
                user_id=user_id,
                ip=ip,
                detail=detail,
            )

    def _enforce_code_rate_limits(self, conn: sqlite3.Connection, email: str, clean_ip: str, now: float) -> None:
        suppressed_placeholders = ",".join("?" for _ in _SUPPRESSED_CODE_EVENTS)
        if self.email_window_limit > 0:
            cutoff_email = now - self.email_window_seconds
            email_ts = [
                float(row[0])
                for row in conn.execute(
                    "SELECT created_at FROM email_verification_codes "
                    "WHERE email = ? AND created_at >= ?",
                    (email, cutoff_email),
                ).fetchall()
            ]
            email_ts.extend(
                float(row[0])
                for row in conn.execute(
                    f"SELECT created_at FROM auth_events "
                    f"WHERE email = ? AND event_type IN ({suppressed_placeholders}) AND created_at >= ?",
                    (email, *_SUPPRESSED_CODE_EVENTS, cutoff_email),
                ).fetchall()
            )
            if len(email_ts) >= self.email_window_limit:
                oldest = min(email_ts)
                retry_after = max(1, int((oldest + self.email_window_seconds) - now + 0.999))
                raise AuthRateLimitError(
                    f"Too many verification codes sent to this email. Please try again in {retry_after}s.",
                    retry_after=retry_after,
                )

        if self.ip_hourly_limit > 0:
            ip_key = rate_limit_ip_key(clean_ip)
            cutoff_ip = now - 3600.0
            ip_ts = [
                float(row[0])
                for row in conn.execute(
                    "SELECT created_at FROM email_verification_codes "
                    "WHERE ip_address = ? AND created_at >= ?",
                    (ip_key, cutoff_ip),
                ).fetchall()
            ]
            ip_ts.extend(
                float(row[0])
                for row in conn.execute(
                    f"SELECT created_at FROM auth_events "
                    f"WHERE ip_address = ? AND event_type IN ({suppressed_placeholders}) AND created_at >= ?",
                    (ip_key, *_SUPPRESSED_CODE_EVENTS, cutoff_ip),
                ).fetchall()
            )
            if len(ip_ts) >= self.ip_hourly_limit:
                oldest = min(ip_ts)
                retry_after = max(1, int((oldest + 3600.0) - now + 0.999))
                raise AuthRateLimitError(
                    f"Too many verification requests from your network. Please try again in {retry_after}s.",
                    retry_after=retry_after,
                )

    def _enforce_login_rate_limits(self, conn: sqlite3.Connection, email: str, clean_ip: str, now: float) -> None:
        ip_key = rate_limit_ip_key(clean_ip)
        cutoff_fail = now - AUTH_LOGIN_FAIL_WINDOW_SECONDS
        fail_rows = conn.execute(
            "SELECT created_at FROM auth_events "
            "WHERE ip_address = ? AND event_type = 'LOGIN_FAILED' AND created_at >= ? "
            "ORDER BY created_at ASC",
            (ip_key, cutoff_fail),
        ).fetchall()
        if len(fail_rows) >= AUTH_LOGIN_FAIL_LIMIT:
            oldest = float(fail_rows[0][0])
            retry_after = max(1, int((oldest + AUTH_LOGIN_FAIL_WINDOW_SECONDS) - now + 0.999))
            raise AuthRateLimitError(
                f"Too many failed sign-in attempts. Please wait {retry_after}s and try again.",
                retry_after=retry_after,
            )

        if AUTH_LOGIN_EMAIL_FAIL_LIMIT > 0:
            cutoff_email_fail = now - AUTH_LOGIN_EMAIL_FAIL_WINDOW_SECONDS
            email_fail_rows = conn.execute(
                "SELECT created_at FROM auth_events "
                "WHERE email = ? AND event_type = 'LOGIN_FAILED' AND created_at >= ? "
                "ORDER BY created_at ASC",
                (email, cutoff_email_fail),
            ).fetchall()
            if len(email_fail_rows) >= AUTH_LOGIN_EMAIL_FAIL_LIMIT:
                oldest_e = float(email_fail_rows[0][0])
                retry_after_e = max(
                    1,
                    int((oldest_e + AUTH_LOGIN_EMAIL_FAIL_WINDOW_SECONDS) - now + 0.999),
                )
                raise AuthRateLimitError(
                    f"Too many failed sign-in attempts for this account. Please wait {retry_after_e}s and try again.",
                    retry_after=retry_after_e,
                )

    def _enforce_ip_event_limit(
        self,
        conn: sqlite3.Connection,
        clean_ip: str,
        event_types: Tuple[str, ...],
        window_seconds: int,
        limit: int,
        now: float,
        message_prefix: str = "Too many attempts",
    ) -> None:
        if limit <= 0 or window_seconds <= 0:
            return
        ip_key = rate_limit_ip_key(clean_ip)
        cutoff = now - float(window_seconds)
        placeholders = ",".join("?" for _ in event_types)
        rows = conn.execute(
            f"SELECT created_at FROM auth_events "
            f"WHERE ip_address = ? AND event_type IN ({placeholders}) AND created_at >= ? "
            f"ORDER BY created_at ASC",
            (ip_key, *event_types, cutoff),
        ).fetchall()
        if len(rows) >= limit:
            oldest = float(rows[0][0])
            retry_after = max(1, int((oldest + window_seconds) - now + 0.999))
            raise AuthRateLimitError(
                f"{message_prefix}. Please wait {retry_after}s and try again.",
                retry_after=retry_after,
            )

    def _enforce_user_event_limit(
        self,
        conn: sqlite3.Connection,
        user_id: int,
        event_types: Tuple[str, ...],
        window_seconds: int,
        limit: int,
        now: float,
        message_prefix: str = "Too many attempts",
    ) -> None:
        if limit <= 0 or window_seconds <= 0:
            return
        cutoff = now - float(window_seconds)
        placeholders = ",".join("?" for _ in event_types)
        rows = conn.execute(
            f"SELECT created_at FROM auth_events "
            f"WHERE user_id = ? AND event_type IN ({placeholders}) AND created_at >= ? "
            f"ORDER BY created_at ASC",
            (int(user_id), *event_types, cutoff),
        ).fetchall()
        if len(rows) >= limit:
            oldest = float(rows[0][0])
            retry_after = max(1, int((oldest + window_seconds) - now + 0.999))
            raise AuthRateLimitError(
                f"{message_prefix}. Please wait {retry_after}s and try again.",
                retry_after=retry_after,
            )

    def _preverify_legacy_otp_if_needed(
        self,
        email: str,
        code_clean: str,
        expected_purpose: str,
    ) -> Optional[Tuple[int, str, bool]]:
        """Pre-verify any legacy scrypt OTP hash outside SQLite write locks."""
        clean_purpose = "reset" if str(expected_purpose or "").strip().lower() == "reset" else "verify"
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, code_hash FROM email_verification_codes "
                "WHERE email = ? AND purpose = ? AND used = 0 "
                "ORDER BY id DESC LIMIT 1",
                (email, clean_purpose),
            ).fetchone()
        finally:
            conn.close()
        if not row or not row[1]:
            return None
        code_id = int(row[0])
        code_hash = str(row[1])
        if code_hash.startswith(_OTP_HMAC_PREFIX):
            return None
        matched = _verify_password(code_hash, code_clean)
        return (code_id, code_hash, bool(matched))

    def _issue_code_in_tx(
        self,
        conn: sqlite3.Connection,
        email: str,
        user_id: int,
        clean_ip: str,
        now: float,
        event_type: str = "CODE_REQUESTED",
        detail: Optional[str] = None,
        purpose: str = "verify",
    ) -> str:
        clean_purpose = "reset" if str(purpose or "").strip().lower() == "reset" else "verify"
        ip_key = rate_limit_ip_key(clean_ip)
        code = f"{secrets.randbelow(1_000_000):06d}"
        code_hash = _hash_otp_code(code, self.db_path)
        expires_at = now + self.code_ttl_seconds
        conn.execute(
            "UPDATE email_verification_codes SET used = 1 WHERE email = ? AND purpose = ? AND used = 0",
            (email, clean_purpose),
        )
        conn.execute(
            "INSERT INTO email_verification_codes "
            "(email, code_hash, purpose, created_at, expires_at, attempts, used, ip_address) "
            "VALUES (?, ?, ?, ?, ?, 0, 0, ?)",
            (email, code_hash, clean_purpose, now, expires_at, ip_key),
        )
        self._insert_event(
            conn,
            event_type=event_type,
            email=email,
            user_id=user_id,
            ip=ip_key,
            detail=detail or f"purpose={clean_purpose} expires_in={self.code_ttl_seconds}s",
            now=now,
        )
        return code

    def _consume_code_in_tx(
        self,
        conn: sqlite3.Connection,
        email: str,
        code_clean: str,
        clean_ip: str,
        now: float,
        expected_purpose: str = "verify",
        preverified_legacy: Optional[Tuple[int, str, bool]] = None,
    ) -> Tuple[bool, str]:
        clean_purpose = "reset" if str(expected_purpose or "").strip().lower() == "reset" else "verify"
        self._enforce_ip_event_limit(
            conn,
            clean_ip=clean_ip,
            event_types=("CODE_FAILED", "PASSWORD_RESET_FAILED"),
            window_seconds=AUTH_VERIFY_IP_WINDOW_SECONDS,
            limit=AUTH_VERIFY_IP_LIMIT,
            now=now,
            message_prefix="Too many failed verification attempts",
        )
        code_row = conn.execute(
            "SELECT id, code_hash, expires_at, attempts, used "
            "FROM email_verification_codes "
            "WHERE email = ? AND purpose = ? AND used = 0 "
            "ORDER BY id DESC LIMIT 1",
            (email, clean_purpose),
        ).fetchone()

        if not code_row:
            self._insert_event(
                conn,
                event_type="CODE_FAILED",
                email=email,
                ip=clean_ip,
                detail="no_active_code",
                now=now,
            )
            return False, "No active verification code found. Request a new code."

        code_id, code_hash, expires_at, attempts, _used = (
            int(code_row[0]),
            code_row[1],
            float(code_row[2]),
            int(code_row[3] or 0),
            int(code_row[4] or 0),
        )

        if now >= expires_at:
            conn.execute(
                "UPDATE email_verification_codes SET used = 1 WHERE id = ?",
                (code_id,),
            )
            self._insert_event(
                conn,
                event_type="CODE_FAILED",
                email=email,
                ip=clean_ip,
                detail="expired",
                now=now,
            )
            return False, "Verification code expired. Request a new code."

        if attempts >= self.max_attempts:
            conn.execute(
                "UPDATE email_verification_codes SET used = 1 WHERE id = ?",
                (code_id,),
            )
            self._insert_event(
                conn,
                event_type="CODE_FAILED",
                email=email,
                ip=clean_ip,
                detail="max_attempts_exceeded",
                now=now,
            )
            return False, "Too many incorrect attempts. Request a new verification code."

        if isinstance(code_hash, str) and code_hash.startswith(_OTP_HMAC_PREFIX):
            code_ok = _verify_otp_hmac(code_hash, code_clean, self.db_path)
        elif (
            preverified_legacy is not None
            and preverified_legacy[0] == code_id
            and preverified_legacy[1] == code_hash
        ):
            code_ok = preverified_legacy[2]
        else:
            code_ok = _verify_password(code_hash, code_clean)

        if not code_ok:
            new_attempts = attempts + 1
            lock_used = 1 if new_attempts >= self.max_attempts else 0
            conn.execute(
                "UPDATE email_verification_codes SET attempts = ?, used = ? WHERE id = ?",
                (new_attempts, lock_used, code_id),
            )
            self._insert_event(
                conn,
                event_type="CODE_FAILED",
                email=email,
                ip=clean_ip,
                detail=f"mismatch attempt={new_attempts}/{self.max_attempts}",
                now=now,
            )
            if lock_used:
                return False, "Too many incorrect attempts. Request a new verification code."
            remaining = self.max_attempts - new_attempts
            return False, f"Incorrect verification code ({remaining} attempt{'s' if remaining != 1 else ''} left)."

        conn.execute(
            "UPDATE email_verification_codes SET used = 1 WHERE id = ?",
            (code_id,),
        )
        return True, ""

    def create_verification_code(
        self,
        raw_email: Any,
        ip: str = "unknown",
        require_existing: bool = True,
        event_type: str = "CODE_REQUESTED",
        purpose: str = "verify",
        require_unverified_existing: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Issue a 6-digit OTP for an existing eligible account without ever creating users rows.

        - When purpose == 'verify': ONLY issues for existing, active, unverified (email_verified == 0)
          accounts. Raises VerificationNotEligibleError (a LookupError subclass) otherwise.
        - When purpose == 'reset': ONLY issues for existing, active accounts. Raises
          VerificationNotEligibleError (LookupError) otherwise.
        - Per-email and per-IP rate limits are enforced and tracked even for suppressed requests.
        """
        ok, email_or_err = validate_email_address(raw_email)
        if not ok:
            raise ValueError(email_or_err)

        email = email_or_err
        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        clean_purpose = "reset" if str(purpose or "").strip().lower() == "reset" else "verify"
        # Verification resend NEVER creates users and NEVER issues codes for verified/admin accounts
        enforce_unverified = True if clean_purpose == "verify" else bool(require_unverified_existing)
        suppressed_event_type = (
            "PASSWORD_RESET_SUPPRESSED" if clean_purpose == "reset" else "CODE_REQUEST_SUPPRESSED"
        )
        now = time.time()

        user_id: Optional[int] = None
        code: Optional[str] = None
        suppressed_reason: Optional[str] = None
        suppressed_msg = ""

        with self._write_tx() as conn:
            self._enforce_code_rate_limits(conn, email, clean_ip, now)

            user_row = conn.execute(
                "SELECT id, status, email_verified FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            if not user_row:
                self._insert_event(
                    conn,
                    event_type=suppressed_event_type,
                    email=email,
                    ip=clean_ip,
                    detail=f"purpose={clean_purpose} reason=unknown_email",
                    now=now,
                )
                suppressed_reason = "unknown_email"
                suppressed_msg = "No account found with that email address."
            else:
                user_id = int(user_row[0])
                status = (user_row[1] or "active")
                already_verified = bool(user_row[2])
                if status != "active":
                    self._insert_event(
                        conn,
                        event_type=suppressed_event_type,
                        email=email,
                        user_id=user_id,
                        ip=clean_ip,
                        detail=f"purpose={clean_purpose} reason=account_disabled",
                        now=now,
                    )
                    suppressed_reason = "account_disabled"
                    suppressed_msg = "This account is disabled."
                elif enforce_unverified and already_verified:
                    self._insert_event(
                        conn,
                        event_type=suppressed_event_type,
                        email=email,
                        user_id=user_id,
                        ip=clean_ip,
                        detail=f"purpose={clean_purpose} reason=already_verified",
                        now=now,
                    )
                    suppressed_reason = "already_verified"
                    suppressed_msg = "This account is already verified. Please sign in with your password."
                else:
                    code = self._issue_code_in_tx(
                        conn,
                        email=email,
                        user_id=user_id,
                        clean_ip=clean_ip,
                        now=now,
                        event_type=event_type,
                        purpose=clean_purpose,
                    )

        if suppressed_reason is not None:
            raise VerificationNotEligibleError(suppressed_msg, reason=suppressed_reason)

        return {
            "user_id": user_id,
            "email": email,
            "code": code,
            "expires_in": self.code_ttl_seconds,
        }

    def resend_verification_code(
        self,
        raw_email: Any,
        ip: str = "unknown",
    ) -> Dict[str, Any]:
        """Resend a 6-digit email verification code for an existing, active, unverified account."""
        return self.create_verification_code(
            raw_email,
            ip=ip,
            require_existing=True,
            event_type="CODE_REQUESTED",
            purpose="verify",
            require_unverified_existing=True,
        )

    def register_with_password(
        self,
        raw_email: Any,
        raw_password: Any,
        ip: str = "unknown",
    ) -> Dict[str, Any]:
        """Create or update an unverified pilot account with password + email OTP verification."""
        ok_email, email_or_err = validate_email_address(raw_email)
        if not ok_email:
            raise ValueError(email_or_err)
        ok_pw, pw_or_err = validate_password_strength(raw_password)
        if not ok_pw:
            raise ValueError(pw_or_err)

        email = email_or_err
        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        now = time.time()

        # Pre-check rate limits and account state BEFORE calling scrypt KDF
        conn = self._connect()
        try:
            self._enforce_code_rate_limits(conn, email, clean_ip, now)
            user_row = conn.execute(
                "SELECT id, status, email_verified FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            if user_row:
                status = (user_row[1] or "active")
                already_verified = bool(user_row[2])
                if status != "active":
                    raise ValueError("This account is disabled.")
                if already_verified:
                    raise AccountExistsError(
                        "An account with this email is already verified. Please sign in or reset your password."
                    )
        finally:
            conn.close()

        # Run password KDF completely outside any SQLite transaction/lock
        pw_hash = _hash_password(pw_or_err)

        now_write = time.time()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_write))
        with self._write_tx() as conn:
            self._enforce_code_rate_limits(conn, email, clean_ip, now_write)

            user_row = conn.execute(
                "SELECT id, status, email_verified, password_hash FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            if user_row:
                user_id = int(user_row[0])
                status = (user_row[1] or "active")
                already_verified = bool(user_row[2])
                if status != "active":
                    raise ValueError("This account is disabled.")
                if already_verified:
                    raise AccountExistsError(
                        "An account with this email is already verified. Please sign in or reset your password."
                    )
                conn.execute(
                    "UPDATE users SET password_hash = ?, last_ip = ? WHERE id = ?",
                    (pw_hash, clean_ip, user_id),
                )
            else:
                initial_role = "admin" if is_configured_admin_email(email) else "user"
                cur_u = conn.execute(
                    "INSERT INTO users (email, email_verified, created_at, created_iso, last_ip, status, password_hash, role) "
                    "VALUES (?, 0, ?, ?, ?, 'active', ?, ?)",
                    (email, now_write, now_iso, clean_ip, pw_hash, initial_role),
                )
                user_id = int(cur_u.lastrowid)

            code = self._issue_code_in_tx(
                conn,
                email=email,
                user_id=user_id,
                clean_ip=clean_ip,
                now=now_write,
                event_type="ACCOUNT_REGISTERED",
                detail=f"pending_email_verification expires_in={self.code_ttl_seconds}s",
                purpose="verify",
            )

        return {
            "user_id": user_id,
            "email": email,
            "code": code,
            "expires_in": self.code_ttl_seconds,
        }

    def login_with_password(
        self,
        raw_email: Any,
        raw_password: Any,
        ip: str = "unknown",
    ) -> Tuple[bool, str, Optional[Dict[str, Any]], str]:
        """Verify email + password for an already verified pilot account."""
        ok_email, email_or_err = validate_email_address(raw_email)
        if not ok_email:
            return False, email_or_err, None, "invalid_input"
        if not raw_password or not isinstance(raw_password, str):
            return False, "Password is required.", None, "invalid_input"

        email = email_or_err
        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        now = time.time()

        # Short read: enforce rate limits and fetch stored password hash outside any write lock
        conn = self._connect()
        try:
            self._enforce_login_rate_limits(conn, email, clean_ip, now)
            row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            user = self._user_row_to_dict(row)
        finally:
            conn.close()

        if not _is_password_within_limit(raw_password):
            with self._write_tx() as conn:
                self._enforce_login_rate_limits(conn, email, clean_ip, now)
                self._insert_event(
                    conn,
                    event_type="LOGIN_FAILED",
                    email=email,
                    user_id=user["id"] if user else None,
                    ip=clean_ip,
                    detail="password_too_long",
                    now=now,
                )
            return False, "Invalid email or password.", None, "invalid_credentials"

        pw_hash_snapshot = user["password_hash"] if user else ""
        if not user or not pw_hash_snapshot:
            # Constant-time dummy scrypt check outside any DB lock to avoid account-existence timing oracle
            _verify_password(_get_dummy_password_hash(), raw_password)
            pw_ok = False
        else:
            pw_ok = _verify_password(pw_hash_snapshot, raw_password)

        now_write = time.time()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_write))
        with self._write_tx() as conn:
            self._enforce_login_rate_limits(conn, email, clean_ip, now_write)

            if not pw_ok:
                self._insert_event(
                    conn,
                    event_type="LOGIN_FAILED",
                    email=email,
                    user_id=user["id"] if user else None,
                    ip=clean_ip,
                    detail="invalid_password_or_missing",
                    now=now_write,
                )
                return False, "Invalid email or password.", None, "invalid_credentials"

            current_row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            current_user = self._user_row_to_dict(current_row)
            if not current_user or not current_user["password_hash"] or current_user["password_hash"] != pw_hash_snapshot:
                self._insert_event(
                    conn,
                    event_type="LOGIN_FAILED",
                    email=email,
                    user_id=current_user["id"] if current_user else None,
                    ip=clean_ip,
                    detail="password_changed_concurrently",
                    now=now_write,
                )
                return False, "Invalid email or password.", None, "invalid_credentials"

            if (current_user["status"] or "active") != "active":
                return False, "This account is disabled.", None, "account_disabled"

            if not current_user["email_verified"]:
                self._insert_event(
                    conn,
                    event_type="LOGIN_UNVERIFIED",
                    email=email,
                    user_id=current_user["id"],
                    ip=clean_ip,
                    detail="email_not_verified",
                    now=now_write,
                )
                return (
                    False,
                    "Please verify your email address with your 6-digit verification code before signing in.",
                    None,
                    "verification_required",
                )

            conn.execute(
                "UPDATE users SET last_login_at = ?, last_login_iso = ?, last_ip = ? WHERE id = ?",
                (now_write, now_iso, clean_ip, current_user["id"]),
            )
            self._insert_event(
                conn,
                event_type="LOGIN_PASSWORD",
                email=email,
                user_id=current_user["id"],
                ip=clean_ip,
                detail="session_started",
                now=now_write,
            )
            fresh_row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ?",
                (current_user["id"],),
            ).fetchone()
            fresh_user = self._user_row_to_dict(fresh_row)

        return True, "Signed in", self._public_user_dict(fresh_user), ""

    def verify_code(
        self,
        raw_email: Any,
        raw_code: Any,
        ip: str = "unknown",
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        ok_email, email_or_err = validate_email_address(raw_email)
        if not ok_email:
            return False, email_or_err, None

        email = email_or_err
        code_clean = re.sub(r"[\s-]+", "", str(raw_code or ""))
        if not re.fullmatch(r"\d{6}", code_clean):
            return False, "Please enter the 6-digit verification code.", None

        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        preverified_legacy = self._preverify_legacy_otp_if_needed(email, code_clean, "verify")
        now = time.time()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))

        with self._write_tx() as conn:
            ok_code, err_msg = self._consume_code_in_tx(
                conn,
                email,
                code_clean,
                clean_ip,
                now,
                expected_purpose="verify",
                preverified_legacy=preverified_legacy,
            )
            if not ok_code:
                return False, err_msg, None

            user_row = conn.execute(
                "SELECT id, status, email_verified, verified_at, verified_iso FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            if not user_row or (user_row[1] or "active") != "active":
                return False, "Account unavailable.", None

            user_id = int(user_row[0])
            already_verified = bool(user_row[2])
            if already_verified:
                conn.execute(
                    "UPDATE email_verification_codes SET used = 1 "
                    "WHERE email = ? AND purpose = 'verify' AND used = 0",
                    (email,),
                )
                self._insert_event(
                    conn,
                    event_type="CODE_FAILED",
                    email=email,
                    user_id=user_id,
                    ip=clean_ip,
                    detail="already_verified",
                    now=now,
                )
                return False, "This account is already verified. Please sign in with your password.", None

            verified_at = user_row[3] if user_row[3] is not None else now
            verified_iso = user_row[4] if user_row[4] else now_iso

            conn.execute(
                "UPDATE users SET email_verified = 1, verified_at = ?, verified_iso = ?, "
                "last_login_at = ?, last_login_iso = ?, last_ip = ? WHERE id = ?",
                (verified_at, verified_iso, now, now_iso, clean_ip, user_id),
            )
            self._insert_event(
                conn,
                event_type="LOGIN_VERIFIED",
                email=email,
                user_id=user_id,
                ip=clean_ip,
                detail="session_started",
                now=now,
            )

            fresh_row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            user_dict = self._user_row_to_dict(fresh_row)

        return True, "Verified", self._public_user_dict(user_dict)

    def reset_password_with_code(
        self,
        raw_email: Any,
        raw_code: Any,
        new_password: Any,
        ip: str = "unknown",
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Verify a 6-digit reset code, set a new password, and mark email verified."""
        ok_email, email_or_err = validate_email_address(raw_email)
        if not ok_email:
            return False, email_or_err, None

        code_clean = re.sub(r"[\s-]+", "", str(raw_code or ""))
        if not re.fullmatch(r"\d{6}", code_clean):
            return False, "Please enter the 6-digit verification code.", None

        ok_pw, pw_or_err = validate_password_strength(new_password)
        if not ok_pw:
            return False, pw_or_err, None

        email = email_or_err
        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        preverified_legacy = self._preverify_legacy_otp_if_needed(email, code_clean, "reset")
        now = time.time()

        # Tx 1: Rate-limit, verify & atomically consume reset OTP, and confirm active user BEFORE scrypt
        with self._write_tx() as conn:
            ok_code, err_msg = self._consume_code_in_tx(
                conn,
                email,
                code_clean,
                clean_ip,
                now,
                expected_purpose="reset",
                preverified_legacy=preverified_legacy,
            )
            if not ok_code:
                return False, err_msg, None

            user_row = conn.execute(
                "SELECT id, status FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            if not user_row or (user_row[1] or "active") != "active":
                return False, "Account unavailable.", None
            user_id = int(user_row[0])

        # Hash new password outside any SQLite transaction/lock under bounded KDF concurrency
        pw_hash = _hash_password(pw_or_err)

        # Tx 2: Persist new password hash, invalidate any stray verify codes, and rotate session_version
        now_done = time.time()
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_done))
        with self._write_tx() as conn:
            user_row = conn.execute(
                "SELECT id, status, verified_at, verified_iso FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not user_row or (user_row[1] or "active") != "active":
                return False, "Account unavailable.", None

            verified_at = user_row[2] if user_row[2] is not None else now_done
            verified_iso = user_row[3] if user_row[3] else now_iso

            conn.execute(
                "UPDATE users SET password_hash = ?, email_verified = 1, "
                "verified_at = ?, verified_iso = ?, last_login_at = ?, last_login_iso = ?, last_ip = ?, "
                "session_version = session_version + 1 WHERE id = ?",
                (pw_hash, verified_at, verified_iso, now_done, now_iso, clean_ip, user_id),
            )
            conn.execute(
                "UPDATE email_verification_codes SET used = 1 "
                "WHERE email = ? AND purpose = 'verify' AND used = 0",
                (email,),
            )
            self._insert_event(
                conn,
                event_type="PASSWORD_RESET",
                email=email,
                user_id=user_id,
                ip=clean_ip,
                detail="reset_via_email_code",
                now=now_done,
            )
            fresh_row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            user_dict = self._user_row_to_dict(fresh_row)

        return True, "Password updated. You are now signed in.", self._public_user_dict(user_dict)

    def change_password(
        self,
        user_id: Any,
        current_password: Any,
        new_password: Any,
        ip: str = "unknown",
    ) -> Tuple[bool, str]:
        """Update password for a signed-in verified pilot."""
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False, "Invalid account session."

        ok_pw, pw_or_err = validate_password_strength(new_password)
        if not ok_pw:
            return False, pw_or_err

        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        now = time.time()

        # Short read: enforce rate limits and fetch current hash outside any write lock
        conn = self._connect()
        try:
            self._enforce_ip_event_limit(
                conn,
                clean_ip=clean_ip,
                event_types=("PASSWORD_CHANGE_FAILED",),
                window_seconds=AUTH_ACCOUNT_SENSITIVE_IP_WINDOW_SECONDS,
                limit=AUTH_ACCOUNT_SENSITIVE_IP_LIMIT,
                now=now,
                message_prefix="Too many failed password change attempts",
            )
            self._enforce_user_event_limit(
                conn,
                user_id=uid,
                event_types=("PASSWORD_CHANGE_FAILED",),
                window_seconds=AUTH_ACCOUNT_SENSITIVE_USER_WINDOW_SECONDS,
                limit=AUTH_ACCOUNT_SENSITIVE_USER_LIMIT,
                now=now,
                message_prefix="Too many failed password change attempts",
            )
            row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ? AND status = 'active' AND email_verified = 1",
                (uid,),
            ).fetchone()
            user = self._user_row_to_dict(row)
        finally:
            conn.close()

        if not user:
            return False, "Account unavailable."

        pw_hash_snapshot = user["password_hash"]
        if pw_hash_snapshot:
            if not current_password or not isinstance(current_password, str):
                return False, "Current password is required."
            if not _is_password_within_limit(current_password) or not _verify_password(
                pw_hash_snapshot, current_password
            ):
                with self._write_tx() as conn:
                    self._insert_event(
                        conn,
                        event_type="PASSWORD_CHANGE_FAILED",
                        email=user["email"],
                        user_id=uid,
                        ip=clean_ip,
                        detail="incorrect_current_password",
                        now=time.time(),
                    )
                return False, "Current password is incorrect."

        # Hash new password outside any SQLite lock AFTER current password verified
        new_hash = _hash_password(pw_or_err)

        now_write = time.time()
        with self._write_tx() as conn:
            self._enforce_ip_event_limit(
                conn,
                clean_ip=clean_ip,
                event_types=("PASSWORD_CHANGE_FAILED",),
                window_seconds=AUTH_ACCOUNT_SENSITIVE_IP_WINDOW_SECONDS,
                limit=AUTH_ACCOUNT_SENSITIVE_IP_LIMIT,
                now=now_write,
                message_prefix="Too many failed password change attempts",
            )
            self._enforce_user_event_limit(
                conn,
                user_id=uid,
                event_types=("PASSWORD_CHANGE_FAILED",),
                window_seconds=AUTH_ACCOUNT_SENSITIVE_USER_WINDOW_SECONDS,
                limit=AUTH_ACCOUNT_SENSITIVE_USER_LIMIT,
                now=now_write,
                message_prefix="Too many failed password change attempts",
            )
            fresh_row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ? AND status = 'active' AND email_verified = 1",
                (uid,),
            ).fetchone()
            fresh_user = self._user_row_to_dict(fresh_row)
            if not fresh_user:
                return False, "Account unavailable."
            if fresh_user["password_hash"] != pw_hash_snapshot:
                self._insert_event(
                    conn,
                    event_type="PASSWORD_CHANGE_FAILED",
                    email=fresh_user["email"],
                    user_id=uid,
                    ip=clean_ip,
                    detail="password_changed_concurrently",
                    now=now_write,
                )
                return False, "Current password is incorrect."

            conn.execute(
                "UPDATE users SET password_hash = ?, last_ip = ?, session_version = session_version + 1 WHERE id = ?",
                (new_hash, clean_ip, uid),
            )
            self._insert_event(
                conn,
                event_type="PASSWORD_CHANGED",
                email=fresh_user["email"],
                user_id=uid,
                ip=clean_ip,
                detail="self_service_update",
                now=now_write,
            )

        return True, "Password updated successfully."

    def delete_account(
        self,
        user_id: Any,
        confirm_text: Any,
        current_password: Any = "",
        ip: str = "unknown",
    ) -> Tuple[bool, str, str]:
        """Permanently delete a pilot account and anonymize linked community reports/confirmations."""
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False, "Invalid account session.", ""

        if str(confirm_text or "").strip().upper() != "DELETE":
            return False, "Please type DELETE to confirm permanent account deletion.", ""

        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        now = time.time()

        # Short read: enforce rate limits and fetch current hash outside any write lock
        conn = self._connect()
        try:
            self._enforce_ip_event_limit(
                conn,
                clean_ip=clean_ip,
                event_types=("ACCOUNT_DELETE_FAILED",),
                window_seconds=AUTH_ACCOUNT_SENSITIVE_IP_WINDOW_SECONDS,
                limit=AUTH_ACCOUNT_SENSITIVE_IP_LIMIT,
                now=now,
                message_prefix="Too many failed account deletion attempts",
            )
            self._enforce_user_event_limit(
                conn,
                user_id=uid,
                event_types=("ACCOUNT_DELETE_FAILED",),
                window_seconds=AUTH_ACCOUNT_SENSITIVE_USER_WINDOW_SECONDS,
                limit=AUTH_ACCOUNT_SENSITIVE_USER_LIMIT,
                now=now,
                message_prefix="Too many failed account deletion attempts",
            )
            row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ? AND status = 'active'",
                (uid,),
            ).fetchone()
            user = self._user_row_to_dict(row)
        finally:
            conn.close()

        if not user:
            return False, "Account not found.", ""

        pw_hash_snapshot = user["password_hash"]
        if pw_hash_snapshot:
            if not current_password or not isinstance(current_password, str):
                return False, "Current password is required to delete your account.", ""
            if not _is_password_within_limit(current_password) or not _verify_password(
                pw_hash_snapshot, current_password
            ):
                with self._write_tx() as conn:
                    self._insert_event(
                        conn,
                        event_type="ACCOUNT_DELETE_FAILED",
                        email=user["email"],
                        user_id=uid,
                        ip=clean_ip,
                        detail="incorrect_password",
                        now=time.time(),
                    )
                return False, "Current password is incorrect.", ""

        now_write = time.time()
        with self._write_tx() as conn:
            self._enforce_ip_event_limit(
                conn,
                clean_ip=clean_ip,
                event_types=("ACCOUNT_DELETE_FAILED",),
                window_seconds=AUTH_ACCOUNT_SENSITIVE_IP_WINDOW_SECONDS,
                limit=AUTH_ACCOUNT_SENSITIVE_IP_LIMIT,
                now=now_write,
                message_prefix="Too many failed account deletion attempts",
            )
            self._enforce_user_event_limit(
                conn,
                user_id=uid,
                event_types=("ACCOUNT_DELETE_FAILED",),
                window_seconds=AUTH_ACCOUNT_SENSITIVE_USER_WINDOW_SECONDS,
                limit=AUTH_ACCOUNT_SENSITIVE_USER_LIMIT,
                now=now_write,
                message_prefix="Too many failed account deletion attempts",
            )
            fresh_row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ? AND status = 'active'",
                (uid,),
            ).fetchone()
            fresh_user = self._user_row_to_dict(fresh_row)
            if not fresh_user:
                return False, "Account not found.", ""
            if fresh_user["password_hash"] != pw_hash_snapshot:
                self._insert_event(
                    conn,
                    event_type="ACCOUNT_DELETE_FAILED",
                    email=fresh_user["email"],
                    user_id=uid,
                    ip=clean_ip,
                    detail="password_changed_concurrently",
                    now=now_write,
                )
                return False, "Current password is incorrect.", ""

            email = fresh_user["email"]
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "pilot_reports" in tables:
                pr_cols = {r[1] for r in conn.execute("PRAGMA table_info(pilot_reports)").fetchall()}
                if "reporter_user_id" in pr_cols and "reporter_email" in pr_cols:
                    conn.execute(
                        "UPDATE pilot_reports SET reporter_user_id = NULL, reporter_email = '' "
                        "WHERE reporter_user_id = ? OR LOWER(reporter_email) = LOWER(?)",
                        (uid, email),
                    )
            if "pilot_report_corroborations" in tables:
                prc_cols = {
                    r[1]
                    for r in conn.execute("PRAGMA table_info(pilot_report_corroborations)").fetchall()
                }
                if "confirmer_user_id" in prc_cols and "confirmer_email" in prc_cols:
                    conn.execute(
                        "UPDATE pilot_report_corroborations SET confirmer_user_id = NULL, confirmer_email = '' "
                        "WHERE confirmer_user_id = ? OR LOWER(confirmer_email) = LOWER(?)",
                        (uid, email),
                    )
            if "price_confirmations" in tables:
                pc_cols = {r[1] for r in conn.execute("PRAGMA table_info(price_confirmations)").fetchall()}
                if "confirmer_user_id" in pc_cols and "confirmer_email" in pc_cols:
                    conn.execute(
                        "UPDATE price_confirmations SET confirmer_user_id = NULL, confirmer_email = '' "
                        "WHERE confirmer_user_id = ? OR LOWER(confirmer_email) = LOWER(?)",
                        (uid, email),
                    )
            if "fbo_comments" in tables:
                fc_cols = {r[1] for r in conn.execute("PRAGMA table_info(fbo_comments)").fetchall()}
                if "user_id" in fc_cols and "user_email" in fc_cols:
                    conn.execute(
                        "UPDATE fbo_comments SET user_id = NULL, user_email = '' "
                        "WHERE user_id = ? OR LOWER(user_email) = LOWER(?)",
                        (uid, email),
                    )
            if "pilot_feedback" in tables:
                pf_cols = {r[1] for r in conn.execute("PRAGMA table_info(pilot_feedback)").fetchall()}
                if "user_id" in pf_cols and "contact_email" in pf_cols:
                    if "ip" in pf_cols:
                        conn.execute(
                            "UPDATE pilot_feedback SET user_id = NULL, contact_email = '', ip = '' "
                            "WHERE user_id = ? OR LOWER(contact_email) = LOWER(?)",
                            (uid, email),
                        )
                    else:
                        conn.execute(
                            "UPDATE pilot_feedback SET user_id = NULL, contact_email = '' "
                            "WHERE user_id = ? OR LOWER(contact_email) = LOWER(?)",
                            (uid, email),
                        )
            if "auth_events" in tables:
                conn.execute(
                    "UPDATE auth_events SET user_id = NULL, email = '', ip_address = '' "
                    "WHERE user_id = ? OR LOWER(email) = LOWER(?)",
                    (uid, email),
                )

            conn.execute("DELETE FROM email_verification_codes WHERE LOWER(email) = LOWER(?)", (email,))
            conn.execute("DELETE FROM users WHERE id = ?", (uid,))
            self._insert_event(
                conn,
                event_type="ACCOUNT_DELETED",
                email="",
                user_id=None,
                ip="",
                detail=f"deleted_user_id={uid}",
                now=now_write,
            )

        return True, "Your account has been permanently deleted.", email

    def get_user_activity(self, user_id: Any, limit: int = 50) -> Dict[str, Any]:
        """Return airports and fuel actions reported or confirmed by the given user."""
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return {
                "reports": [],
                "confirmations": [],
                "reports_total": 0,
                "confirmations_total": 0,
                "unique_airports_count": 0,
            }

        lim = max(1, min(200, int(limit)))
        reports: List[Dict[str, Any]] = []
        confirmations: List[Dict[str, Any]] = []
        comments: List[Dict[str, Any]] = []
        reports_total = 0
        confirmations_total = 0
        comments_total = 0
        unique_icaos = set()

        conn = self._connect()
        try:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "pilot_reports" in tables:
                pr_cols = {r[1] for r in conn.execute("PRAGMA table_info(pilot_reports)").fetchall()}
                if "reporter_user_id" in pr_cols:
                    reports_total = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM pilot_reports WHERE reporter_user_id = ?",
                            (uid,),
                        ).fetchone()[0]
                        or 0
                    )
                    has_corrob_col = "corroboration_count" in pr_cols
                    select_cols = (
                        "id, icao, fuel_type, service_type, price, fbo_name, notes, reported_iso, status, corroboration_count"
                        if has_corrob_col
                        else "id, icao, fuel_type, service_type, price, fbo_name, notes, reported_iso, status"
                    )
                    pr_rows = conn.execute(
                        f"SELECT {select_cols} "
                        "FROM pilot_reports WHERE reporter_user_id = ? "
                        "ORDER BY reported_at DESC, id DESC LIMIT ?",
                        (uid, lim),
                    ).fetchall()
                    for r in pr_rows:
                        icao = str(r[1] or "").upper()
                        if icao:
                            unique_icaos.add(icao)
                        reports.append({
                            "id": int(r[0]),
                            "icao": icao,
                            "fuel_type": r[2],
                            "service_type": r[3],
                            "price": float(r[4]),
                            "fbo_name": r[5] or "",
                            "notes": r[6] or "",
                            "created_iso": r[7],
                            "status": r[8] or "active",
                            "corroboration_count": int(r[9] or 0) if has_corrob_col else 0,
                        })

            if "price_confirmations" in tables:
                pc_cols = {r[1] for r in conn.execute("PRAGMA table_info(price_confirmations)").fetchall()}
                if "confirmer_user_id" in pc_cols:
                    confirmations_total = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM price_confirmations WHERE confirmer_user_id = ?",
                            (uid,),
                        ).fetchone()[0]
                        or 0
                    )
                    pc_rows = conn.execute(
                        "SELECT id, icao, fuel_type, service_type, price, confirmed_iso "
                        "FROM price_confirmations WHERE confirmer_user_id = ? "
                        "ORDER BY confirmed_at DESC, id DESC LIMIT ?",
                        (uid, lim),
                    ).fetchall()
                    for r in pc_rows:
                        icao = str(r[1] or "").upper()
                        if icao:
                            unique_icaos.add(icao)
                        confirmations.append({
                            "id": int(r[0]),
                            "icao": icao,
                            "fuel_type": r[2],
                            "service_type": r[3],
                            "price": float(r[4]),
                            "confirmed_iso": r[5],
                        })

            if "fbo_comments" in tables:
                fc_cols = {r[1] for r in conn.execute("PRAGMA table_info(fbo_comments)").fetchall()}
                if "user_id" in fc_cols:
                    comments_total = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM fbo_comments WHERE user_id = ? AND status = 'active'",
                            (uid,),
                        ).fetchone()[0]
                        or 0
                    )
                    fc_rows = conn.execute(
                        "SELECT id, icao, fbo_name, comment, created_iso "
                        "FROM fbo_comments WHERE user_id = ? AND status = 'active' "
                        "ORDER BY created_at DESC, id DESC LIMIT ?",
                        (uid, lim),
                    ).fetchall()
                    for r in fc_rows:
                        icao = str(r[1] or "").upper()
                        if icao:
                            unique_icaos.add(icao)
                        comments.append({
                            "id": int(r[0]),
                            "icao": icao,
                            "fbo_name": r[2] or "",
                            "comment": r[3] or "",
                            "created_iso": r[4],
                        })
        finally:
            conn.close()

        return {
            "reports": reports,
            "confirmations": confirmations,
            "comments": comments,
            "reports_total": reports_total,
            "confirmations_total": confirmations_total,
            "comments_total": comments_total,
            "unique_airports_count": len(unique_icaos),
        }

    def get_user_auth_events(
        self,
        user_id: Any = None,
        email: str = "",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Return recent auth_events rows associated with a user ID or email address."""
        uid: Optional[int] = None
        if user_id is not None:
            try:
                uid = int(user_id)
            except (TypeError, ValueError):
                uid = None
        clean_email = str(email or "").strip().lower()
        if uid is None and not clean_email:
            return []

        lim = max(1, min(200, int(limit)))
        conn = self._connect()
        try:
            if uid is not None and clean_email:
                rows = conn.execute(
                    "SELECT id, event_type, email, user_id, ip_address, detail, created_at, created_iso "
                    "FROM auth_events WHERE user_id = ? OR LOWER(email) = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (uid, clean_email, lim),
                ).fetchall()
            elif uid is not None:
                rows = conn.execute(
                    "SELECT id, event_type, email, user_id, ip_address, detail, created_at, created_iso "
                    "FROM auth_events WHERE user_id = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (uid, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, event_type, email, user_id, ip_address, detail, created_at, created_iso "
                    "FROM auth_events WHERE LOWER(email) = ? "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (clean_email, lim),
                ).fetchall()
        finally:
            conn.close()

        return [
            {
                "id": int(r[0]),
                "event_type": r[1] or "",
                "email": r[2] or "",
                "user_id": int(r[3]) if r[3] is not None else None,
                "ip": r[4] or "",
                "detail": r[5] or "",
                "created_at": float(r[6]) if r[6] is not None else 0.0,
                "created_iso": r[7] or "",
            }
            for r in rows
        ]

    def get_session_version(self, user_id: Any) -> int:
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return 1
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT session_version FROM users WHERE id = ?",
                (uid,),
            ).fetchone()
        finally:
            conn.close()
        if not row or row[0] is None:
            return 1
        return int(row[0])

    def bump_session_version(self, user_id: Any) -> int:
        """Increment session_version to invalidate existing signed session cookies server-side."""
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return 1
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE users SET session_version = session_version + 1 WHERE id = ?",
                (uid,),
            )
            row = conn.execute(
                "SELECT session_version FROM users WHERE id = ?",
                (uid,),
            ).fetchone()
        return int(row[0]) if (row and row[0] is not None) else 1

    def get_user_by_id(
        self,
        user_id: Any,
        public_only: bool = True,
        expected_session_version: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return None
        conn = self._connect()
        try:
            row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ? AND status = 'active' AND email_verified = 1",
                (uid,),
            ).fetchone()
        finally:
            conn.close()
        user_dict = self._user_row_to_dict(row)
        if not user_dict:
            return None
        if expected_session_version is not None:
            try:
                if int(expected_session_version) != int(user_dict.get("session_version", 1)):
                    return None
            except (TypeError, ValueError):
                return None
        return self._public_user_dict(user_dict) if public_only else user_dict

    def get_user_by_email(self, raw_email: str) -> Optional[Dict[str, Any]]:
        clean = str(raw_email or "").strip().lower()
        if not clean:
            return None
        conn = self._connect()
        try:
            row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE email = ?",
                (clean,),
            ).fetchone()
        finally:
            conn.close()
        return self._user_row_to_dict(row)

    def increment_report_count(self, user_id: Any, ip: str = "") -> None:
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return
        with self._write_tx() as conn:
            if ip:
                conn.execute(
                    "UPDATE users SET report_count = report_count + 1, last_ip = ? WHERE id = ?",
                    (str(ip).strip()[:64], uid),
                )
            else:
                conn.execute(
                    "UPDATE users SET report_count = report_count + 1 WHERE id = ?",
                    (uid,),
                )

    def set_user_role(self, raw_email: Any, role: str, actor: str = "system") -> Tuple[bool, str]:
        """Set a user's stored role ('admin' or 'user') and record an audit event."""
        clean_role = str(role or "").strip().lower()
        if clean_role not in ("admin", "user"):
            return False, "Role must be 'admin' or 'user'."
        ok_email, email_or_err = validate_email_address(raw_email)
        if not ok_email:
            return False, email_or_err
        email = email_or_err
        clean_actor = sanitize_audit_value(actor or "system", max_len=64) or "system"
        now = time.time()

        with self._write_tx() as conn:
            row = conn.execute(
                "SELECT id, status FROM users WHERE email = ?",
                (email,),
            ).fetchone()
            if not row:
                return False, f"No user found with email {email}."
            user_id = int(row[0])
            conn.execute(
                "UPDATE users SET role = ? WHERE id = ?",
                (clean_role, user_id),
            )
            self._insert_event(
                conn,
                event_type="ROLE_UPDATED",
                email=email,
                user_id=user_id,
                detail=f"role={clean_role} by={clean_actor}",
                now=now,
            )
        return True, f"Updated {email} role to {clean_role}."

    def update_user_preferences(
        self,
        user_id: Any,
        priority_fuel: Any = None,
        ip: str = "unknown",
        preferences: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Persist user preferences (priority fuel, home airport, runway/service/map/aircraft defaults)."""
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False, "Invalid account session.", None

        updates: Dict[str, Any] = dict(preferences) if isinstance(preferences, dict) else {}
        if priority_fuel is not None:
            updates["priority_fuel"] = priority_fuel
        if not updates:
            return False, "No preference fields provided.", None

        clean_ip = str(ip or "unknown").strip()[:64] or "unknown"
        now = time.time()

        with self._write_tx() as conn:
            row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ? AND status = 'active' AND email_verified = 1",
                (uid,),
            ).fetchone()
            user = self._user_row_to_dict(row)
            if not user:
                return False, "Account unavailable.", None

            ok_v, err_v, merged_prefs = validate_and_merge_preferences(user["preferences"], updates)
            if not ok_v or not merged_prefs:
                return False, err_v, None

            norm_fuel = merged_prefs["priority_fuel"]
            prefs_json = json.dumps(merged_prefs, separators=(",", ":"))
            conn.execute(
                "UPDATE users SET priority_fuel = ?, preferences_json = ?, last_ip = ? WHERE id = ?",
                (norm_fuel, prefs_json, clean_ip, uid),
            )
            detail_parts = [
                f"priority_fuel={norm_fuel}",
                f"home={merged_prefs.get('home_airport') or '-'}",
                f"svc={merged_prefs.get('service_type')}",
                f"rwy={merged_prefs.get('min_runway')}",
            ]
            self._insert_event(
                conn,
                event_type="PREFERENCES_UPDATED",
                email=user["email"],
                user_id=uid,
                ip=clean_ip,
                detail=" ".join(detail_parts),
                now=now,
            )
            fresh_row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = ?",
                (uid,),
            ).fetchone()
            fresh_user = self._user_row_to_dict(fresh_row)

        return True, "Preferences saved.", self._public_user_dict(fresh_user)

    def list_users(self, limit: int = 200) -> List[Dict[str, Any]]:
        lim = max(1, min(1000, int(limit)))
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users ORDER BY COALESCE(last_login_at, created_at) DESC, id DESC LIMIT ?",
                (lim,),
            ).fetchall()
        finally:
            conn.close()
        return [u for u in (self._user_row_to_dict(r) for r in rows) if u]

    def touch_user_ip(self, user_id: int, ip: str) -> None:
        """Keep users.last_ip fresh when an authenticated session visits from a new non-loopback IP."""
        clean_ip = sanitize_audit_value(ip, max_len=64)
        if not clean_ip or clean_ip in ("unknown", "-", "127.0.0.1", "::1"):
            return
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE users SET last_ip = ? WHERE id = ? AND status = 'active' AND COALESCE(last_ip, '') != ?",
                (clean_ip, uid, clean_ip),
            )

    def get_ip_to_users_map(self, limit: int = 1000) -> Dict[str, List[str]]:
        """Map known non-loopback IP addresses to active registered user email(s) for Admin Insights."""
        lim = max(1, min(5000, int(limit)))
        ignored = {"", "-", "unknown", "127.0.0.1", "::1"}
        ip_to_emails: Dict[str, List[str]] = {}
        active_emails: Dict[str, str] = {}

        def _add(ip_val: Any, email_val: Any) -> None:
            clean_ip = str(ip_val or "").strip()
            clean_email = str(email_val or "").strip()
            if not clean_ip or clean_ip in ignored or not clean_email:
                return
            bucket = ip_to_emails.setdefault(clean_ip, [])
            if clean_email not in bucket:
                bucket.append(clean_email)

        conn = self._connect()
        try:
            user_rows = conn.execute(
                "SELECT email, last_ip FROM users WHERE status = 'active' "
                "ORDER BY COALESCE(last_login_at, created_at) DESC, id DESC LIMIT ?",
                (lim,),
            ).fetchall()
            for email_val, last_ip in user_rows:
                clean_email = str(email_val or "").strip()
                if clean_email:
                    active_emails[clean_email.lower()] = clean_email
                    _add(last_ip, clean_email)

            if active_emails:
                ev_rows = conn.execute(
                    "SELECT email, ip_address FROM auth_events "
                    "WHERE event_type IN ('LOGIN_VERIFIED', 'LOGIN_PASSWORD', 'ACCOUNT_REGISTERED') "
                    "AND COALESCE(email, '') != '' AND COALESCE(ip_address, '') != '' "
                    "ORDER BY created_at DESC LIMIT ?",
                    (lim * 2,),
                ).fetchall()
                for ev_email, ev_ip in ev_rows:
                    canon_email = active_emails.get(str(ev_email or "").strip().lower())
                    if canon_email:
                        _add(ev_ip, canon_email)
        finally:
            conn.close()
        return ip_to_emails

    def get_stats(self) -> Dict[str, Any]:
        cutoff_24h = time.time() - 86400.0
        conn = self._connect()
        try:
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            verified_users = conn.execute(
                "SELECT COUNT(*) FROM users WHERE email_verified = 1 AND status = 'active'"
            ).fetchone()[0]
            logins_24h = conn.execute(
                "SELECT COUNT(*) FROM auth_events WHERE event_type IN ('LOGIN_VERIFIED', 'LOGIN_PASSWORD') AND created_at >= ?",
                (cutoff_24h,),
            ).fetchone()[0]
            price_updates_24h = conn.execute(
                "SELECT COUNT(*) FROM auth_events WHERE event_type = 'PRICE_REPORTED' AND created_at >= ?",
                (cutoff_24h,),
            ).fetchone()[0]
        finally:
            conn.close()
        return {
            "total_users": int(total_users or 0),
            "verified_users": int(verified_users or 0),
            "logins_24h": int(logins_24h or 0),
            "price_updates_24h": int(price_updates_24h or 0),
            "smtp_configured": is_smtp_configured(),
        }
