#!/usr/bin/env python3
"""
core.py
Core data layer and master catalog management for AvGas Map in N890GF Tracker.
Provides in-memory caching, OurAirports CSV parsing, AirNav cache indexing,
and lightweight pre-serialized JSON streaming.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Tuple

try:
    from .airnav_client import AirNavClient
    from .airnav_guard import DEFAULT_CACHE_TTL, DEFAULT_MIN_REQUEST_DELAY
    from .auth import AuthStore
    from .ca_fuel_feed import (
        CA_100LL_SOURCE_DISPLAY,
        CA_AIRNAV_HUB_ALLOWLIST,
        CanadaFuelStore,
    )
    from .cache_warmer import AirNavCacheWarmer
    from .customs_aoe import compact_customs_badge, get_customs_aoe, load_customs_aoe_map
    from .db import connect_db, get_default_db_path, migrate_legacy_files_to_db, sanitize_cached_fuel_data
    from .fbo_comments import FBOCommentStore
    from .fbo_directory import FBODirectoryStore, normalize_fbo_key, normalize_fuel_programs
    from .feedback import FeedbackStore
    from .fx import FXStore, get_fx_snapshot
    from .pilot_reports import PilotReportStore, merge_pilot_reports_into_airport
    from .price_intelligence import PriceIntelligenceStore, _normalize_fuel_grade, _normalize_service
except ImportError:
    from airnav_client import AirNavClient
    from airnav_guard import DEFAULT_CACHE_TTL, DEFAULT_MIN_REQUEST_DELAY
    from auth import AuthStore
    from ca_fuel_feed import (
        CA_100LL_SOURCE_DISPLAY,
        CA_AIRNAV_HUB_ALLOWLIST,
        CanadaFuelStore,
    )
    from cache_warmer import AirNavCacheWarmer
    from customs_aoe import compact_customs_badge, get_customs_aoe, load_customs_aoe_map
    from db import connect_db, get_default_db_path, migrate_legacy_files_to_db, sanitize_cached_fuel_data
    from fbo_comments import FBOCommentStore
    from fbo_directory import FBODirectoryStore, normalize_fbo_key, normalize_fuel_programs
    from feedback import FeedbackStore
    from fx import FXStore, get_fx_snapshot
    from pilot_reports import PilotReportStore, merge_pilot_reports_into_airport
    from price_intelligence import PriceIntelligenceStore, _normalize_fuel_grade, _normalize_service

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
DATA_DIR = os.environ.get("AEROFUEL_DATA_DIR") or os.path.join(PROJECT_ROOT, "data")
CACHE_DIR = os.path.join(DATA_DIR, ".airnav_cache")  # Legacy path kept for backward compatibility
DB_PATH = get_default_db_path(DATA_DIR)
os.makedirs(DATA_DIR, exist_ok=True)

CATALOG_SCHEMA_VERSION = "3.10.0"

# One-time automatic migration from legacy .airnav_cache/*.json / .pilot_reports.db / .airnav_guard.db
try:
    migrate_legacy_files_to_db(DB_PATH, DATA_DIR)
except Exception as _mig_err:
    print(f"Notice: Legacy DB migration skipped ({_mig_err})", file=sys.stderr)

# One-time idempotent sanitization of corrupt cached fuel records & history
try:
    sanitize_cached_fuel_data(DB_PATH)
except Exception as _san_err:
    print(f"Notice: DB fuel sanitizer skipped ({_san_err})", file=sys.stderr)

# Global AirNav client, pilot reports store, and background warmer sharing unified SQLite DB
airnav = AirNavClient(
    db_path=DB_PATH,
    cache_ttl=DEFAULT_CACHE_TTL,
    request_delay=DEFAULT_MIN_REQUEST_DELAY,
    guard_db_path=DB_PATH,
)
_INITIAL_AIRNAV = airnav

pilot_reports = PilotReportStore(DB_PATH)
_INITIAL_PILOT_REPORTS = pilot_reports
price_intel = PriceIntelligenceStore(DB_PATH)
auth_store = AuthStore(DB_PATH)
fbo_directory = FBODirectoryStore(DB_PATH)
_INITIAL_FBO_DIRECTORY = fbo_directory
fbo_comments = FBOCommentStore(DB_PATH)
feedback_store = FeedbackStore(DB_PATH)
fx_store = FXStore(DB_PATH)
ca_fuel_store = CanadaFuelStore(DB_PATH)
_INITIAL_CA_FUEL_STORE = ca_fuel_store
if not os.environ.get("PYTEST_CURRENT_TEST") and fbo_directory.count_fbos() == 0:
    try:
        fbo_directory.backfill_from_airnav_cache()
    except Exception as _fbo_bf_err:
        print(f"Notice: FBO directory backfill skipped ({_fbo_bf_err})", file=sys.stderr)
try:
    price_intel.seed_history_from_cache()
except Exception as _seed_err:
    print(f"Notice: Price history seed skipped ({_seed_err})", file=sys.stderr)
cache_warmer = AirNavCacheWarmer(airnav_client=airnav, data_dir=DATA_DIR, fbo_directory=fbo_directory)

# In-memory master catalog cache & fast identifier index
_catalog_cache = None
_cached_directory = None
_catalog_ident_index: Dict[str, Dict[str, Any]] = {}
_private_catalog_cache = None
_private_catalog_dir = None
_private_ident_index: Dict[str, Dict[str, Any]] = {}
_catalog_generation = 0
_summary_dirty = False
_summary_build_lock = threading.Lock()
_summary_rebuild_lock = threading.Lock()
_summary_rebuild_inflight = False
_summary_rebuild_pending = False
_summary_rebuild_dirty = False
_summary_rebuild_timer: Optional[threading.Timer] = None
_summary_rebuild_timer_deadline: float = 0.0
_summary_rebuild_target_dir: str = DATA_DIR
_summary_rebuild_force_reload: bool = False
_summary_rebuild_pending_debounce: Optional[float] = None


def get_catalog_generation() -> int:
    """Return a monotonic counter incremented whenever in-memory catalog data changes."""
    return _catalog_generation


def load_all_airnav_cache(cache_dir: Optional[str] = None) -> Dict[str, Any]:
    """
    Loads all cached airport fuel entries from the unified SQLite database
    (or legacy JSON folder if an explicit legacy directory is passed).
    """
    if cache_dir is None:
        return airnav.load_all_cached_airports()

    if not os.path.exists(cache_dir):
        return {}

    cache_map = {}
    try:
        filenames = os.listdir(cache_dir)
    except Exception:
        return {}

    for fname in filenames:
        if not fname.endswith(".json"):
            continue
        ident_from_filename = fname[:-5].upper().strip()
        fpath = os.path.join(cache_dir, fname)
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                obj = json.load(f)
            data = obj.get("data") if isinstance(obj, dict) else None
            if not data or not isinstance(data, dict):
                continue

            icao = (data.get("icao") or "").upper().strip()
            faa = (data.get("faa") or "").upper().strip()
            iata = (data.get("iata") or "").upper().strip()

            keys = set(filter(None, [ident_from_filename, icao, faa, iata]))
            for k in list(keys):
                if k.startswith("K") and len(k) == 4:
                    keys.add(k[1:])
                elif len(k) == 3:
                    keys.add("K" + k)

            for k in keys:
                if k not in cache_map:
                    cache_map[k] = data
        except Exception:
            continue

    return cache_map


def _rebuild_ident_index(airports: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    idx: Dict[str, Dict[str, Any]] = {}
    for field in ("icao", "faa", "iata"):
        for a in airports:
            val = (a.get(field) or "").upper().strip()
            if val and val not in idx:
                idx[val] = a
    return idx


def _rebuild_private_ident_index(airports: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    idx: Dict[str, Dict[str, Any]] = {}
    for field in ("icao", "faa", "raw_ident"):
        for a in airports:
            val = (a.get(field) or "").upper().strip()
            if val and val not in idx:
                idx[val] = a
    for a in airports:
        if (a.get("country") or "US").upper().strip() != "US":
            continue
        for field in ("icao", "faa", "raw_ident"):
            val = (a.get(field) or "").upper().strip()
            if not val:
                continue
            if val.startswith("K") and len(val) == 4 and val[1:].isalpha():
                alias = val[1:]
                if alias not in idx:
                    idx[alias] = a
            elif len(val) == 3 and val.isalpha():
                alias = "K" + val
                if alias not in idx:
                    idx[alias] = a
    return idx


_PAVED_SURFACE_TOKENS = ("asph", "conc", "paved", "bit", "treated", "oil/chip")


def _runway_length_and_paved(apt: Dict[str, Any]) -> Tuple[int, bool]:
    """Return (longest_runway_ft, paved_bool) from an airport's runways list."""
    rwys = apt.get("runways") or []
    max_len = 0
    has_paved = False
    for r in rwys:
        if not isinstance(r, dict):
            continue
        try:
            ln = int(float(r.get("length") or 0))
        except (TypeError, ValueError):
            ln = 0
        if ln > max_len:
            max_len = ln
        surf = str(r.get("surface") or "").strip().lower()
        if surf and any(tok in surf for tok in _PAVED_SURFACE_TOKENS):
            has_paved = True
    return max_len, has_paved


_ISO_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T\s].*)?$")


def coarsen_public_timestamp(ts: Any) -> Any:
    """Coarsen ISO-8601 timestamps to date-only YYYY-MM-DD for public responses."""
    if not ts or not isinstance(ts, str):
        return ts
    cleaned = ts.strip()
    if not cleaned:
        return ts
    m = _ISO_DATE_PREFIX_RE.match(cleaned)
    if m:
        return m.group(1)
    return cleaned


def sanitize_public_source(raw_source: Any) -> str:
    """Normalize public airport/fuel source labels so internal upstream names never leak."""
    if not raw_source or not isinstance(raw_source, str):
        return ""
    stripped = raw_source.strip()
    low = stripped.lower()
    if "100ll.ca" in low or "airnav" in low:
        return "Live Fuel Feed"
    return stripped


def _resolve_ca_fuel_store(directory: str = DATA_DIR) -> Optional[CanadaFuelStore]:
    """Resolve the active CanadaFuelStore matching DB_PATH/directory without cross-DB leaks in tests."""
    cur_store = ca_fuel_store
    if cur_store is None:
        return None
    if cur_store is not _INITIAL_CA_FUEL_STORE:
        return cur_store
    try:
        store_db = os.path.abspath(cur_store.db_path)
        target_db = os.path.abspath(DB_PATH)
        if directory == DATA_DIR:
            if store_db == target_db:
                return cur_store
            return CanadaFuelStore(target_db)
        if _db_matches_dir(cur_store, directory):
            return cur_store
    except Exception:
        return None
    return None


def _get_latest_fuel_cache_timestamp(directory: str = DATA_DIR) -> float:
    """Return max last-update timestamp across airnav_cache, ca_fuel_cache, pilot_reports, confirmations, and fbos."""
    latest = 0.0
    try:
        latest = max(latest, float(airnav.get_latest_cache_timestamp() or 0.0))
    except Exception:
        pass
    try:
        ca_store = _resolve_ca_fuel_store(directory)
        if ca_store is not None:
            latest = max(latest, float(ca_store.get_last_sync_ts() or 0.0))
    except Exception:
        pass
    try:
        target_db = DB_PATH if directory == DATA_DIR else get_default_db_path(directory)
        if target_db and os.path.exists(target_db):
            conn = connect_db(target_db)
            try:
                for sql in (
                    "SELECT MAX(COALESCE(promoted_at, reported_at)) FROM pilot_reports",
                    "SELECT MAX(confirmed_at) FROM price_confirmations",
                    "SELECT MAX(updated_at) FROM fbos",
                ):
                    try:
                        row = conn.execute(sql).fetchone()
                        if row and row[0] is not None:
                            latest = max(latest, float(row[0]))
                    except Exception:
                        pass
            finally:
                conn.close()
    except Exception:
        pass
    return latest


def _is_direct_fbo_cache_record(rec: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(rec, dict):
        return False
    if not (rec.get("fbos") or rec.get("best_price") is not None):
        return False
    return "direct fbo" in str(rec.get("source") or "").lower()


def _is_recent_ca_airnav_hub_record(icao: str, rec: Optional[Dict[str, Any]]) -> bool:
    """Return True if icao is an allowlisted CA hub with recent non-negative AirNav fuel data."""
    if (icao or "").upper().strip() not in CA_AIRNAV_HUB_ALLOWLIST:
        return False
    if not isinstance(rec, dict) or rec.get("no_fuel_reported"):
        return False
    if not rec.get("fbos") or rec.get("best_price") is None:
        return False
    if _is_direct_fbo_cache_record(rec):
        return False
    raw_ts = rec.get("last_updated") or rec.get("fetched_at")
    if isinstance(raw_ts, str) and len(raw_ts.strip()) >= 10:
        m = _ISO_DATE_PREFIX_RE.match(raw_ts.strip())
        if m:
            try:
                dt = datetime.strptime(m.group(1), "%Y-%m-%d").date()
                if (datetime.now(timezone.utc).date() - dt).days > 365:
                    return False
            except ValueError:
                pass
    return True


def _apply_airnav_cache_to_apt(
    apt: Dict[str, Any],
    cached_fuel: Dict[str, Any],
    icao: str,
    directory: str,
    apt_contacts: Dict[str, Dict[str, str]],
) -> None:
    apt["fbos"] = merge_public_fbo_contacts(
        icao,
        cached_fuel.get("fbos", []),
        directory=directory,
        contacts_by_key=apt_contacts,
    )
    apt["best_price"] = compute_best_piston_price(apt["fbos"], cached_fuel.get("best_price"))
    apt["primary_fuel"] = cached_fuel.get("primary_fuel")
    apt["fuels_available"] = cached_fuel.get("fuels_available", [])
    apt["last_updated"] = cached_fuel.get("last_updated")
    apt["fetched_at"] = coarsen_public_timestamp(cached_fuel.get("fetched_at"))
    if "no_fuel_reported" in cached_fuel:
        apt["no_fuel_reported"] = bool(cached_fuel["no_fuel_reported"])
    elif apt.get("fbos") or apt.get("best_price") is not None:
        apt["no_fuel_reported"] = False
    if cached_fuel.get("source"):
        apt["source"] = sanitize_public_source(cached_fuel.get("source"))


def _apply_ca_feed_record_to_apt(
    apt: Dict[str, Any],
    ca_rec: Dict[str, Any],
    icao: str,
    directory: str,
    apt_contacts: Dict[str, Dict[str, str]],
) -> None:
    raw_fbos = []
    for fbo in ca_rec.get("fbos") or []:
        if not isinstance(fbo, dict):
            continue
        fcopy = dict(fbo)
        if fcopy.get("source"):
            fcopy["source"] = sanitize_public_source(fcopy.get("source"))
        fcopy.pop("source_url", None)
        if isinstance(fcopy.get("fuels"), dict):
            sanitized_fuels = {}
            for fk, fv in fcopy["fuels"].items():
                if isinstance(fv, dict):
                    fv_copy = dict(fv)
                    if fv_copy.get("source"):
                        fv_copy["source"] = sanitize_public_source(fv_copy.get("source"))
                    fv_copy.pop("source_url", None)
                    sanitized_fuels[fk] = fv_copy
                else:
                    sanitized_fuels[fk] = fv
            fcopy["fuels"] = sanitized_fuels
        raw_fbos.append(fcopy)
    apt["fbos"] = merge_public_fbo_contacts(
        icao,
        raw_fbos,
        directory=directory,
        contacts_by_key=apt_contacts,
    )
    apt["best_price"] = compute_best_piston_price(apt["fbos"], ca_rec.get("best_price"))
    apt["primary_fuel"] = ca_rec.get("primary_fuel")
    apt["fuels_available"] = list(ca_rec.get("fuels_available") or [])
    apt["last_updated"] = ca_rec.get("last_updated")
    apt["fetched_at"] = coarsen_public_timestamp(ca_rec.get("fetched_at") or ca_rec.get("last_updated"))
    apt["source"] = sanitize_public_source(CA_100LL_SOURCE_DISPLAY)
    apt.pop("source_url", None)
    apt["ca_freshness"] = ca_rec.get("freshness") or ca_rec.get("ca_freshness")
    apt["no_fuel_reported"] = False


def _apply_canadian_fuel_precedence(
    apt: Dict[str, Any],
    icao: str,
    cached_fuel: Optional[Dict[str, Any]],
    ca_rec: Optional[Dict[str, Any]],
    active_reps: Optional[List[Dict[str, Any]]],
    directory: str,
    apt_contacts: Dict[str, Dict[str, str]],
    personal_quarantined: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Apply Canadian fuel source precedence for country == 'CA' airports:
      1. Direct FBO Update in airnav cache (highest)
      2. Active corroborated pilot_reports (merged via merge_pilot_reports_into_airport)
      3. Fresh 100ll.ca (freshness == 'fresh', <= 90d)
      4. Selective AirNav Hub cache (icao in CA_AIRNAV_HUB_ALLOWLIST with recent fbos & best_price)
      5. Aging 100ll.ca (freshness == 'aging', 91-365d)
      6. Historical 100ll.ca (> 365d): NEVER sets fbos or best_price; attaches
         historical_fuel_note and historical_updated only when no active fuel exists.
    """
    apt.pop("historical_fuel_note", None)
    apt.pop("historical_updated", None)
    apt.pop("known_fbos", None)
    apt.pop("ca_freshness", None)

    ca_freshness = (
        str(ca_rec.get("freshness") or ca_rec.get("ca_freshness") or "").lower()
        if isinstance(ca_rec, dict)
        else ""
    )
    ca_has_active = bool(isinstance(ca_rec, dict) and ca_rec.get("fbos") and ca_freshness in ("fresh", "aging"))
    has_direct_fbo = _is_direct_fbo_cache_record(cached_fuel)
    has_active_reps = bool(active_reps) or bool(personal_quarantined)
    has_fresh_100ll = bool(ca_has_active and ca_freshness == "fresh")
    has_airnav_hub = _is_recent_ca_airnav_hub_record(icao, cached_fuel)
    has_aging_100ll = bool(ca_has_active and ca_freshness == "aging")

    if has_direct_fbo:
        _apply_airnav_cache_to_apt(apt, cached_fuel, icao, directory, apt_contacts)
        direct_best = apt.get("best_price")
        direct_source = apt.get("source") or "Direct FBO Update"
        if has_active_reps:
            apt = merge_pilot_reports_into_airport(
                apt,
                active_reps or [],
                personal_quarantined=personal_quarantined,
            )
            if direct_best is not None:
                apt["best_price"] = direct_best
            apt["source"] = direct_source
    else:
        if has_fresh_100ll:
            _apply_ca_feed_record_to_apt(apt, ca_rec, icao, directory, apt_contacts)
        elif has_airnav_hub:
            _apply_airnav_cache_to_apt(apt, cached_fuel, icao, directory, apt_contacts)
        elif has_aging_100ll:
            _apply_ca_feed_record_to_apt(apt, ca_rec, icao, directory, apt_contacts)

        if has_active_reps:
            apt = merge_pilot_reports_into_airport(
                apt,
                active_reps or [],
                personal_quarantined=personal_quarantined,
            )
            pilot_only_fbos = [
                f for f in (apt.get("fbos") or [])
                if isinstance(f, dict) and f.get("pilot_reported")
            ]
            pilot_best = compute_best_piston_price(pilot_only_fbos)
            if pilot_best is not None:
                apt["best_price"] = pilot_best
            if active_reps:
                apt["source"] = "Pilot Reported"

    if (
        not apt.get("fbos")
        and apt.get("best_price") is None
        and isinstance(ca_rec, dict)
    ):
        if ca_rec.get("historical_fuel_note"):
            apt["historical_fuel_note"] = ca_rec["historical_fuel_note"]
            if ca_rec.get("historical_updated"):
                apt["historical_updated"] = ca_rec["historical_updated"]
        raw_known = ca_rec.get("known_fbos")
        if isinstance(raw_known, list) and raw_known:
            clean_known: List[Dict[str, Any]] = []
            for kf in raw_known:
                if not isinstance(kf, dict):
                    continue
                kname = str(kf.get("name") or "").strip() or "Local Fuel"
                ktypes = [str(ft).strip() for ft in (kf.get("fuel_types") or []) if str(ft).strip()]
                if not ktypes:
                    continue
                clean_known.append({
                    "name": kname,
                    "service": str(kf.get("service") or "Self-Serve").strip() or "Self-Serve",
                    "fuel_types": ktypes,
                    "notes": str(kf.get("notes") or "").strip(),
                })
            if clean_known:
                apt["known_fbos"] = clean_known
                apt["no_fuel_reported"] = False

    return apt


def _sanitize_public_fbo_strings(item: Dict[str, Any]) -> None:
    """Strip any upstream feed labels from public FBO name/notes fields server-side."""
    raw_name = item.get("name")
    if isinstance(raw_name, str) and "airnav" in raw_name.lower():
        cleaned = re.sub(r"\bAirNav Reported Fuel Island\b", "Airport Fuel Island", raw_name, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bAirNav\s+", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bAirNav\b", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        item["name"] = cleaned or "Airport Fuel Island"
    raw_notes = item.get("notes")
    if isinstance(raw_notes, str) and "airnav" in raw_notes.lower():
        cleaned = re.sub(r"\bAirNav Public Retail Fuel Feed\b", "Public Retail Fuel Feed", raw_notes, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bAirNav Local Fuel Feed\b", "Retail FBO Fuel Feed", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bAirNav\s+", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\bAirNav\b", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        item["notes"] = cleaned


def _normalize_public_brand(raw_brand: Any) -> str:
    """Return a clean public brand string, or empty string for blank/'Independent' placeholders."""
    val = str(raw_brand or "").strip()
    if not val or val.lower() in ("independent", "none", "n/a", "unknown", "-"):
        return ""
    return val


def merge_public_fbo_contacts(
    icao: str,
    fbos: Any,
    directory: str = DATA_DIR,
    contacts_by_key: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    Return public-safe copies of FBO dicts enriched with stored phone, website,
    unicom_freq, brand, and normalized fuel programs from fbo_directory so
    regional sweeps never revert contacts or program tags. Always strips private
    fields like email.
    """
    if not isinstance(fbos, list):
        return []
    if contacts_by_key is None and _should_use_fbo_directory(directory) and icao:
        try:
            contacts_by_key = fbo_directory.get_public_contacts_for_icao(icao)
        except Exception:
            contacts_by_key = {}
    contacts_map = contacts_by_key or {}

    enriched: List[Dict[str, Any]] = []
    for fbo in fbos:
        if not isinstance(fbo, dict):
            continue
        item = {k: v for k, v in fbo.items() if str(k).lower() != "email"}
        _sanitize_public_fbo_strings(item)

        clean_brand = _normalize_public_brand(item.get("brand"))
        raw_item_programs = item.get("programs")
        stored_programs: List[str] = []

        if not item.get("pilot_reported") and contacts_map:
            fkey = normalize_fbo_key(item.get("name"))
            stored = contacts_map.get(fkey)
            if stored:
                cur_phone = str(item.get("phone") or "").strip()
                if (not cur_phone or cur_phone.upper() in ("N/A", "NONE", "UNKNOWN", "-")) and stored.get("phone"):
                    item["phone"] = stored["phone"]
                if not str(item.get("website") or "").strip() and stored.get("website"):
                    item["website"] = stored["website"]
                if not str(item.get("unicom_freq") or "").strip() and stored.get("unicom_freq"):
                    item["unicom_freq"] = stored["unicom_freq"]
                stored_brand = _normalize_public_brand(stored.get("brand"))
                if stored_brand:
                    clean_brand = stored_brand
                if stored.get("programs"):
                    stored_programs = list(stored["programs"])

        merged_programs = normalize_fuel_programs(
            normalize_fuel_programs(raw_item_programs) + stored_programs,
            brand=clean_brand,
        )
        if clean_brand:
            item["brand"] = clean_brand
        else:
            item.pop("brand", None)
        item["programs"] = merged_programs
        enriched.append(item)
    return enriched


_GENERIC_KNOWN_FBO_PLACEHOLDERS = frozenset({
    "airport fuel facility",
    "airport fuel island",
    "fbo",
    "fuel",
})


def _should_use_fbo_directory(directory: str = DATA_DIR) -> bool:
    """Return True when fbo_directory matches the requested catalog directory or was swapped in tests."""
    cur_dir = fbo_directory
    if cur_dir is None:
        return False
    if cur_dir is not _INITIAL_FBO_DIRECTORY:
        return True
    return _db_matches_dir(cur_dir, directory)


def _ident_lookup_aliases(icao: str, faa: str = "", country: str = "US") -> List[str]:
    aliases: List[str] = []
    is_us = (country or "US").upper().strip() == "US"
    for code in (icao, faa):
        clean = (code or "").upper().strip()
        if clean and clean not in aliases:
            aliases.append(clean)
        if is_us and clean:
            if clean.startswith("K") and len(clean) == 4 and clean[1:].isalpha():
                alt = clean[1:]
                if alt not in aliases:
                    aliases.append(alt)
            elif len(clean) == 3 and clean.isalpha():
                alt = "K" + clean
                if alt not in aliases:
                    aliases.append(alt)
    return aliases


def _load_all_fbo_dir_entries_by_icao(directory: str = DATA_DIR) -> Dict[str, List[Dict[str, Any]]]:
    """
    Bulk-load all active public-safe FBO directory entries in ONE SQL query
    (never selects email or contact_name; zero N+1 queries).
    """
    if not _should_use_fbo_directory(directory):
        return {}
    dbp = getattr(fbo_directory, "db_path", None)
    if not dbp:
        return {}
    by_icao: Dict[str, List[Dict[str, Any]]] = {}
    try:
        conn = connect_db(dbp)
        try:
            try:
                rows = conn.execute(
                    "SELECT icao, name, name_key, brand, programs_json, phone, website, unicom_freq, notes "
                    "FROM fbos WHERE status = 'active' ORDER BY icao ASC, name ASC"
                ).fetchall()
            except Exception:
                legacy_rows = conn.execute(
                    "SELECT icao, name, name_key, brand, phone, website, unicom_freq, notes "
                    "FROM fbos WHERE status = 'active' ORDER BY icao ASC, name ASC"
                ).fetchall()
                rows = [(r[0], r[1], r[2], r[3], "[]", r[4], r[5], r[6], r[7]) for r in legacy_rows]
        finally:
            conn.close()
    except Exception:
        return {}

    for row_icao, name, name_key, brand, programs_json, phone, website, unicom_freq, notes in rows:
        clean_icao = str(row_icao or "").upper().strip()
        clean_name = str(name or "").strip()
        if not clean_icao or not clean_name:
            continue
        clean_brand = _normalize_public_brand(brand)
        progs = normalize_fuel_programs(programs_json or "[]", brand=str(brand or ""))
        item: Dict[str, Any] = {
            "name": clean_name,
            "name_key": str(name_key or "").strip() or normalize_fbo_key(clean_name),
            "brand": clean_brand,
            "programs": progs,
            "phone": str(phone or "").strip(),
            "website": str(website or "").strip(),
            "unicom_freq": str(unicom_freq or "").strip(),
            "notes": str(notes or "").strip(),
        }
        _sanitize_public_fbo_strings(item)
        by_icao.setdefault(clean_icao, []).append(item)
    return by_icao


def _lookup_fbo_dir_entries(
    fbo_dir_map: Dict[str, List[Dict[str, Any]]],
    icao: str,
    faa: str = "",
    country: str = "US",
) -> List[Dict[str, Any]]:
    if not fbo_dir_map:
        return []
    merged: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    for alias in _ident_lookup_aliases(icao, faa=faa, country=country):
        for entry in fbo_dir_map.get(alias) or []:
            key = str(entry.get("name_key") or "").strip() or normalize_fbo_key(entry.get("name"))
            if key and key not in seen_keys:
                seen_keys.add(key)
                merged.append(entry)
    return merged


def _load_fbo_dir_entries_for_icao(
    icao: str,
    faa: str = "",
    country: str = "US",
    directory: str = DATA_DIR,
) -> List[Dict[str, Any]]:
    """Load active public-safe FBO directory entries for a single airport (never selects email)."""
    if not _should_use_fbo_directory(directory):
        return []
    aliases = _ident_lookup_aliases(icao, faa=faa, country=country)
    if not aliases:
        return []
    dbp = getattr(fbo_directory, "db_path", None)
    if dbp:
        try:
            placeholders = ",".join("?" for _ in aliases)
            conn = connect_db(dbp)
            try:
                try:
                    rows = conn.execute(
                        f"SELECT name, name_key, brand, programs_json, phone, website, unicom_freq, notes "
                        f"FROM fbos WHERE status = 'active' AND icao IN ({placeholders}) "
                        f"ORDER BY name ASC",
                        tuple(aliases),
                    ).fetchall()
                except Exception:
                    legacy_rows = conn.execute(
                        f"SELECT name, name_key, brand, phone, website, unicom_freq, notes "
                        f"FROM fbos WHERE status = 'active' AND icao IN ({placeholders}) "
                        f"ORDER BY name ASC",
                        tuple(aliases),
                    ).fetchall()
                    rows = [(r[0], r[1], r[2], "[]", r[3], r[4], r[5], r[6]) for r in legacy_rows]
            finally:
                conn.close()
            out: List[Dict[str, Any]] = []
            seen_keys: set[str] = set()
            for name, name_key, brand, programs_json, phone, website, unicom_freq, notes in rows:
                clean_name = str(name or "").strip()
                if not clean_name:
                    continue
                k = str(name_key or "").strip() or normalize_fbo_key(clean_name)
                if k in seen_keys:
                    continue
                seen_keys.add(k)
                clean_brand = _normalize_public_brand(brand)
                progs = normalize_fuel_programs(programs_json or "[]", brand=str(brand or ""))
                item: Dict[str, Any] = {
                    "name": clean_name,
                    "name_key": k,
                    "brand": clean_brand,
                    "programs": progs,
                    "phone": str(phone or "").strip(),
                    "website": str(website or "").strip(),
                    "unicom_freq": str(unicom_freq or "").strip(),
                    "notes": str(notes or "").strip(),
                }
                _sanitize_public_fbo_strings(item)
                out.append(item)
            return out
        except Exception:
            pass
    try:
        raw_fbos = fbo_directory.get_fbos_for_icao(icao)
        out = []
        for row in raw_fbos or []:
            if not isinstance(row, dict):
                continue
            cname = str(row.get("name") or "").strip()
            if not cname:
                continue
            clean_brand = _normalize_public_brand(row.get("brand"))
            progs = normalize_fuel_programs(row.get("programs"), brand=str(row.get("brand") or ""))
            item = {
                "name": cname,
                "name_key": normalize_fbo_key(cname),
                "brand": clean_brand,
                "programs": progs,
                "phone": str(row.get("phone") or "").strip(),
                "website": str(row.get("website") or "").strip(),
                "unicom_freq": str(row.get("unicom_freq") or "").strip(),
                "notes": str(row.get("notes") or "").strip(),
            }
            _sanitize_public_fbo_strings(item)
            out.append(item)
        return out
    except Exception:
        return []


def _clean_known_phone(raw_phone: Any) -> str:
    val = str(raw_phone or "").strip()
    if not val or val.upper() in ("N/A", "NONE", "UNKNOWN", "-"):
        return ""
    return val


def _merge_known_fbos(
    apt: Dict[str, Any],
    icao: str,
    cached_fuel: Optional[Dict[str, Any]] = None,
    fbo_dir_entries: Optional[List[Dict[str, Any]]] = None,
    ca_known_fbos: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    Merge unpriced/directory known FBO metadata for US and Canadian airports from:
      1. fbo_directory entries (e.g. admin-added Skyservice at KBDN, seeded CA/OSM FBOs)
      2. AirNav unpriced FBOs preserved in cached_fuel.get("known_fbos")
      3. Canadian ca_fuel_store quarantined known_fbos
    Deduplicated by lowercase name / normalized key against each other AND against
    currently active priced apt.get("fbos") names. Never leaks private email fields.
    """
    active_priced_lower: set[str] = set()
    active_priced_keys: set[str] = set()
    for fbo in apt.get("fbos") or []:
        if not isinstance(fbo, dict):
            continue
        fname = str(fbo.get("name") or "").strip()
        if fname:
            active_priced_lower.add(fname.lower())
            active_priced_keys.add(normalize_fbo_key(fname))

    default_fuel_types = [
        str(ft).strip()
        for ft in (apt.get("faa_fuel_types") or [])
        if str(ft).strip()
    ]

    merged: List[Dict[str, Any]] = []
    by_lower: Dict[str, Dict[str, Any]] = {}
    by_key: Dict[str, Dict[str, Any]] = {}

    def _add_or_enrich(
        raw_name: Any,
        raw_phone: Any = "",
        raw_fuel_types: Any = None,
        raw_notes: Any = "",
        raw_service: Any = "",
        raw_brand: Any = "",
        raw_programs: Any = None,
        allow_generic: bool = False,
    ) -> None:
        name = str(raw_name or "").strip()
        if not name:
            return
        name_low = name.lower()
        name_key = normalize_fbo_key(name)
        if not allow_generic and name_low in _GENERIC_KNOWN_FBO_PLACEHOLDERS:
            return
        if name_low in active_priced_lower or (name_key and name_key in active_priced_keys):
            return

        phone = _clean_known_phone(raw_phone)
        notes = str(raw_notes or "").strip()
        service = str(raw_service or "").strip()
        brand = _normalize_public_brand(raw_brand)
        programs = normalize_fuel_programs(raw_programs, brand=brand)
        ftypes = [
            str(ft).strip()
            for ft in (raw_fuel_types or [])
            if str(ft).strip()
        ]
        if not ftypes and default_fuel_types:
            ftypes = list(default_fuel_types)

        existing = by_lower.get(name_low) or (by_key.get(name_key) if name_key else None)
        if existing is not None:
            if not existing.get("phone") and phone:
                existing["phone"] = phone
            if not existing.get("notes") and notes:
                existing["notes"] = notes
            if service and not existing.get("service"):
                existing["service"] = service
            if brand and not existing.get("brand"):
                existing["brand"] = brand
            merged_progs = normalize_fuel_programs(
                list(existing.get("programs") or []) + programs,
                brand=existing.get("brand") or brand,
            )
            if merged_progs:
                existing["programs"] = merged_progs
            if ftypes:
                cur_ft = list(existing.get("fuel_types") or [])
                for ft in ftypes:
                    if ft not in cur_ft:
                        cur_ft.append(ft)
                existing["fuel_types"] = cur_ft
            return

        item: Dict[str, Any] = {
            "name": name,
            "phone": phone,
            "fuel_types": ftypes,
            "notes": notes,
        }
        if service:
            item["service"] = service
        if brand:
            item["brand"] = brand
        if programs:
            item["programs"] = programs
        _sanitize_public_fbo_strings(item)
        item.pop("email", None)
        by_lower[name_low] = item
        if name_key:
            by_key[name_key] = item
        merged.append(item)

    # 1. FBO directory entries (admin-added, CA seeds, OSM seeds)
    for entry in fbo_dir_entries or []:
        if not isinstance(entry, dict):
            continue
        _add_or_enrich(
            raw_name=entry.get("name"),
            raw_phone=entry.get("phone"),
            raw_fuel_types=entry.get("fuel_types") or default_fuel_types,
            raw_notes=entry.get("notes"),
            raw_brand=entry.get("brand"),
            raw_programs=entry.get("programs"),
            allow_generic=False,
        )

    # 2. Unpriced FBOs preserved from AirNav cache
    cached_known = (
        cached_fuel.get("known_fbos")
        if isinstance(cached_fuel, dict) and isinstance(cached_fuel.get("known_fbos"), list)
        else []
    )
    for kf in cached_known:
        if not isinstance(kf, dict):
            continue
        _add_or_enrich(
            raw_name=kf.get("name"),
            raw_phone=kf.get("phone"),
            raw_fuel_types=kf.get("fuel_types") or default_fuel_types,
            raw_notes=kf.get("notes"),
            raw_brand=kf.get("brand"),
            raw_programs=kf.get("programs"),
            allow_generic=False,
        )

    # 3. Canadian ca_fuel_store quarantined known_fbos
    for kf in ca_known_fbos or []:
        if not isinstance(kf, dict):
            continue
        ktypes = [str(ft).strip() for ft in (kf.get("fuel_types") or []) if str(ft).strip()]
        if not ktypes:
            continue
        _add_or_enrich(
            raw_name=str(kf.get("name") or "").strip() or "Local Fuel",
            raw_phone=kf.get("phone"),
            raw_fuel_types=ktypes,
            raw_notes=kf.get("notes"),
            raw_service=str(kf.get("service") or "Self-Serve").strip() or "Self-Serve",
            raw_brand=kf.get("brand"),
            raw_programs=kf.get("programs"),
            allow_generic=True,
        )

    return merged


def _compact_summary_known_fbos(known_fbos: Any) -> List[Dict[str, Any]]:
    """Return a lean public-safe copy of known_fbos for /api/airports summary JSON."""
    if not isinstance(known_fbos, list):
        return []
    compact_list: List[Dict[str, Any]] = []
    for kf in known_fbos:
        if not isinstance(kf, dict):
            continue
        name = str(kf.get("name") or "").strip()
        if not name:
            continue
        item: Dict[str, Any] = {"name": name}
        phone = _clean_known_phone(kf.get("phone"))
        if phone:
            item["phone"] = phone
        brand = _normalize_public_brand(kf.get("brand"))
        if brand:
            item["brand"] = brand
        progs = normalize_fuel_programs(kf.get("programs"), brand=str(kf.get("brand") or ""))
        if progs:
            item["programs"] = progs
        service = str(kf.get("service") or "").strip()
        if service:
            item["service"] = service
        ftypes = [str(ft).strip() for ft in (kf.get("fuel_types") or []) if str(ft).strip()]
        if ftypes:
            item["fuel_types"] = ftypes
        notes = str(kf.get("notes") or "").strip()
        if notes:
            item["notes"] = notes
        compact_list.append(item)
    return compact_list


def sanitize_public_airport_dict(
    apt: Optional[Dict[str, Any]],
    icao: Optional[str] = None,
    directory: Optional[str] = None,
    contacts_by_key: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Return a public-safe shallow copy of an airport dict:
    - Enriches public FBO contacts, brand, and programs via merge_public_fbo_contacts()
    - Defensively strips private FBO 'email' fields from every FBO dict
    - Sanitizes 'source' and FBO display strings so raw upstream feed labels never leak
    - Coarsens 'fetched_at' to date-only YYYY-MM-DD for public metadata minimization
    """
    if not isinstance(apt, dict):
        return apt
    eff_dir = DATA_DIR if directory is None else directory
    sanitized = dict(apt)
    clean_icao = (icao or sanitized.get("icao") or sanitized.get("faa") or "").upper().strip()
    if "fbos" in sanitized and sanitized["fbos"] is not None:
        clean_fbos = merge_public_fbo_contacts(
            clean_icao,
            sanitized["fbos"],
            directory=eff_dir,
            contacts_by_key=contacts_by_key,
        )
        for fbo in clean_fbos:
            if isinstance(fbo, dict):
                for key in [k for k in fbo.keys() if str(k).lower() == "email"]:
                    fbo.pop(key, None)
        sanitized["fbos"] = clean_fbos
    if isinstance(sanitized.get("known_fbos"), list):
        clean_known = []
        for kf in sanitized["known_fbos"]:
            if isinstance(kf, dict):
                kf_copy = {k: v for k, v in kf.items() if str(k).lower() != "email"}
                _sanitize_public_fbo_strings(kf_copy)
                kf_brand = _normalize_public_brand(kf_copy.get("brand"))
                kf_progs = normalize_fuel_programs(kf_copy.get("programs"), brand=str(kf_copy.get("brand") or ""))
                if kf_brand:
                    kf_copy["brand"] = kf_brand
                else:
                    kf_copy.pop("brand", None)
                if kf_progs:
                    kf_copy["programs"] = kf_progs
                else:
                    kf_copy.pop("programs", None)
                clean_known.append(kf_copy)
        sanitized["known_fbos"] = clean_known
    if sanitized.get("source"):
        sanitized["source"] = sanitize_public_source(sanitized["source"])
    if sanitized.get("fetched_at"):
        sanitized["fetched_at"] = coarsen_public_timestamp(sanitized["fetched_at"])
    return sanitized


def compute_best_piston_price(fbos: Any, fallback: Optional[float] = None) -> Optional[float]:
    """
    Return lowest 100LL price across FBOs when available, otherwise lowest other
    non-jet/non-SAF piston fuel price, falling back to `fallback` if none found.
    """
    ll_prices: List[float] = []
    other_prices: List[float] = []
    for fbo in fbos or []:
        if not isinstance(fbo, dict):
            continue
        for _fkey, fobj in (fbo.get("fuels") or {}).items():
            if not isinstance(fobj, dict):
                continue
            ftype = fobj.get("type")
            pval = fobj.get("price")
            if ftype in ("Jet-A", "SAF") or pval is None:
                continue
            try:
                pnum = float(pval)
            except (TypeError, ValueError):
                continue
            if pnum <= 0:
                continue
            if ftype == "100LL":
                ll_prices.append(pnum)
            else:
                other_prices.append(pnum)
    if ll_prices:
        return round(min(ll_prices), 2)
    if other_prices:
        return round(min(other_prices), 2)
    return fallback


def _attach_customs_aoe_to_apt(
    apt: Dict[str, Any],
    directory: str = DATA_DIR,
    aoe_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> None:
    """Attach full `customs_aoe` dict to `apt` when matched in `customs_aoe.json` (zero bloat otherwise)."""
    if not isinstance(apt, dict):
        return
    mapping = aoe_map if aoe_map is not None else load_customs_aoe_map(directory=directory)
    if not mapping:
        return
    apt_country = (apt.get("country") or "US").upper().strip() or "US"
    rec = None
    for fk in ("icao", "faa", "raw_ident"):
        code = (apt.get(fk) or "").upper().strip()
        if not code:
            continue
        cand = get_customs_aoe(code, directory=directory, aoe_map=mapping)
        if cand is not None:
            rec_country = (
                cand.get("country")
                or ("CA" if (cand.get("agency") or "").upper() == "CBSA" else "US")
            ).upper().strip()
            if rec_country == apt_country:
                rec = cand
                break
    if rec is not None:
        apt["customs_aoe"] = dict(rec)


def load_catalog(directory: str = DATA_DIR, force_reload: bool = False) -> Dict[str, Any]:
    """
    Load or retrieve cached master public airport catalog directly from OurAirports CSVs in-memory.
    Attaches cached individual fuel JSONs if available in .airnav_cache/.
    """
    global _catalog_cache, _cached_directory, _catalog_ident_index, _catalog_generation
    global _private_catalog_cache, _private_catalog_dir, _private_ident_index
    if force_reload:
        _private_catalog_cache = None
        _private_catalog_dir = None
        _private_ident_index = {}
    if (
        _catalog_cache is not None
        and _cached_directory == directory
        and not force_reload
    ):
        return _catalog_cache

    # 1. First, check if fuel_data.json exists (for mock test fixtures in temporary directories)
    fuel_file = os.path.join(directory, "fuel_data.json")
    if os.path.exists(fuel_file) and directory != DATA_DIR:
        try:
            with open(fuel_file, "r", encoding="utf-8") as f:
                _catalog_cache = json.load(f)
                aoe_map = load_customs_aoe_map(directory=directory)
                fbo_dir_map_fixture = _load_all_fbo_dir_entries_by_icao(directory=directory)
                for apt_item in _catalog_cache.get("airports", []) if isinstance(_catalog_cache, dict) else []:
                    if isinstance(apt_item, dict):
                        if apt_item.get("fetched_at"):
                            apt_item["fetched_at"] = coarsen_public_timestamp(apt_item["fetched_at"])
                        if fbo_dir_map_fixture:
                            fix_icao = (apt_item.get("icao") or "").upper().strip()
                            fix_faa = (apt_item.get("faa") or "").upper().strip()
                            fix_country = (apt_item.get("country") or "US").upper().strip()
                            fix_entries = _lookup_fbo_dir_entries(fbo_dir_map_fixture, fix_icao, faa=fix_faa, country=fix_country)
                            merged_fix_known = _merge_known_fbos(
                                apt_item,
                                fix_icao,
                                cached_fuel=None,
                                fbo_dir_entries=fix_entries,
                                ca_known_fbos=apt_item.get("known_fbos"),
                            )
                            if merged_fix_known:
                                apt_item["known_fbos"] = merged_fix_known
                        if aoe_map:
                            _attach_customs_aoe_to_apt(apt_item, directory=directory, aoe_map=aoe_map)
                _cached_directory = directory
                _catalog_ident_index = _rebuild_ident_index(_catalog_cache.get("airports", []))
                _catalog_generation += 1
                return _catalog_cache
        except Exception:
            pass

    # 2. Build directly from authoritative OurAirports CSV dataset
    try:
        try:
            from . import fetch_fuel_data
        except ImportError:
            import fetch_fuel_data

        airports_list = fetch_fuel_data.build_dataset()
        cache_map = load_all_airnav_cache() if directory == DATA_DIR else load_all_airnav_cache(cache_dir=os.path.join(directory, ".airnav_cache"))
        active_reports_map = pilot_reports.get_all_active_reports_by_icao() if directory == DATA_DIR else {}
        confirmations_map = price_intel.get_all_confirmation_summaries() if directory == DATA_DIR else {}
        public_contacts_map = fbo_directory.get_all_public_contacts_by_icao() if _should_use_fbo_directory(directory) else {}
        fbo_dir_map = _load_all_fbo_dir_entries_by_icao(directory=directory)
        ca_store = _resolve_ca_fuel_store(directory)
        ca_fuel_map = ca_store.get_all_records() if ca_store is not None else {}
        customs_aoe_map = load_customs_aoe_map(directory=directory)
        for idx_apt, apt in enumerate(airports_list):
            icao = (apt.get("icao") or "").upper().strip()
            faa = (apt.get("faa") or "").upper().strip()
            raw_ident = (apt.get("raw_ident") or "").upper().strip()
            apt_country = (apt.get("country") or "US").upper().strip()
            cached_fuel = (
                cache_map.get(icao)
                or (cache_map.get(faa) if faa else None)
                or (cache_map.get(raw_ident) if raw_ident else None)
                or (cache_map.get(icao[1:]) if (apt_country == "US" and icao.startswith("K")) else None)
            )
            apt_contacts = (
                public_contacts_map.get(icao)
                or (public_contacts_map.get(faa) if faa else None)
                or (public_contacts_map.get(icao[1:]) if (apt_country == "US" and icao.startswith("K")) else None)
                or {}
            )
            fbo_dir_entries = _lookup_fbo_dir_entries(fbo_dir_map, icao, faa=faa, country=apt_country)
            ca_rec = None
            if apt_country == "CA":
                ca_rec = (
                    ca_fuel_map.get(icao)
                    or (ca_fuel_map.get(faa) if faa else None)
                    or (ca_fuel_map.get(raw_ident) if raw_ident else None)
                )
                rep_list = active_reports_map.get(icao) or (active_reports_map.get(faa) if faa else None)
                airports_list[idx_apt] = _apply_canadian_fuel_precedence(
                    apt=apt,
                    icao=icao,
                    cached_fuel=cached_fuel,
                    ca_rec=ca_rec,
                    active_reps=rep_list,
                    directory=directory,
                    apt_contacts=apt_contacts,
                )
            else:
                if cached_fuel:
                    _apply_airnav_cache_to_apt(apt, cached_fuel, icao, directory, apt_contacts)
                if icao in active_reports_map:
                    airports_list[idx_apt] = merge_pilot_reports_into_airport(apt, active_reports_map[icao])
            cur_apt = airports_list[idx_apt]
            merged_known = _merge_known_fbos(
                cur_apt,
                icao,
                cached_fuel=cached_fuel,
                fbo_dir_entries=fbo_dir_entries,
                ca_known_fbos=ca_rec.get("known_fbos") if isinstance(ca_rec, dict) else None,
            )
            if merged_known:
                cur_apt["known_fbos"] = merged_known
                if apt_country == "CA" and not cur_apt.get("fbos") and cur_apt.get("best_price") is None:
                    cur_apt["no_fuel_reported"] = False
            else:
                cur_apt.pop("known_fbos", None)
            if cur_apt.get("fetched_at"):
                cur_apt["fetched_at"] = coarsen_public_timestamp(cur_apt["fetched_at"])
            if (
                (cur_apt.get("country") or "US").upper() == "US"
                and not cur_apt.get("fbos")
                and cur_apt.get("best_price") is None
                and not cur_apt.get("faa_reports_fuel")
                and not cur_apt.get("has_pilot_reports")
            ):
                cur_apt["no_fuel_reported"] = True
            conf_summary = confirmations_map.get(icao) or (confirmations_map.get(faa) if faa else None)
            apply_confirmation_fields_to_airport(cur_apt, conf_summary)
            if customs_aoe_map:
                _attach_customs_aoe_to_apt(cur_apt, directory=directory, aoe_map=customs_aoe_map)
    except Exception as e:
        print(
            f"Notice: Error building in-memory catalog from CSV: {e}", file=sys.stderr
        )
        airports_list = []

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    now_human = time.strftime("%b %d, %Y %I:%M %p UTC", time.gmtime())

    _catalog_cache = {
        "version": CATALOG_SCHEMA_VERSION,
        "last_synced": now_iso,
        "last_synced_human": now_human,
        "source": "https://ourairports.com/data/",
        "total_airports": len(airports_list),
        "airports": airports_list,
    }
    _cached_directory = directory
    _catalog_ident_index = _rebuild_ident_index(airports_list)
    _catalog_generation += 1
    return _catalog_cache


def _db_matches_dir(store_obj: Any, directory: str) -> bool:
    """Return True if a SQLite store belongs to DATA_DIR or resides inside `directory`."""
    if directory == DATA_DIR:
        return True
    dbp = getattr(store_obj, "db_path", None)
    if not dbp:
        return False
    try:
        abs_dir = os.path.abspath(directory)
        abs_db = os.path.abspath(os.fspath(dbp))
        return abs_db == abs_dir or abs_db.startswith(abs_dir + os.sep)
    except Exception:
        return False


def load_private_catalog(directory: str = DATA_DIR, force_reload: bool = False) -> Dict[str, Any]:
    """
    Load or retrieve cached US (FAA NASR) and Canadian (OurAirports) operational
    private non-military fixed-wing airports, merged with runways, frequencies,
    cached fuel, active pilot reports, and confirmation summaries.
    """
    global _private_catalog_cache, _private_catalog_dir, _private_ident_index
    if (
        _private_catalog_cache is not None
        and _private_catalog_dir == directory
        and not force_reload
    ):
        return _private_catalog_cache

    airports_list: List[Dict[str, Any]] = []
    seen_private_icaos = set()
    nasr_eff = "2026"
    try:
        try:
            from .faa_nasr import load_faa_nasr_overlay
        except ImportError:
            from faa_nasr import load_faa_nasr_overlay

        cache_map = (
            load_all_airnav_cache()
            if _db_matches_dir(airnav, directory)
            else load_all_airnav_cache(cache_dir=os.path.join(directory, ".airnav_cache"))
        )
        active_reports_map = (
            pilot_reports.get_all_active_reports_by_icao()
            if _db_matches_dir(pilot_reports, directory)
            else {}
        )
        confirmations_map = (
            price_intel.get_all_confirmation_summaries()
            if _db_matches_dir(price_intel, directory)
            else {}
        )
        public_contacts_map = (
            fbo_directory.get_all_public_contacts_by_icao()
            if _should_use_fbo_directory(directory)
            else {}
        )
        fbo_dir_map = _load_all_fbo_dir_entries_by_icao(directory=directory)
        ca_store = _resolve_ca_fuel_store(directory)
        ca_fuel_map = ca_store.get_all_records() if ca_store is not None else {}

        def _attach_fuel_and_reports(apt: Dict[str, Any], icao: str, arpt_id: str) -> Dict[str, Any]:
            apt_country = (apt.get("country") or "US").upper().strip()
            is_us = apt_country == "US"
            cached_fuel = (
                cache_map.get(icao)
                or (cache_map.get(arpt_id) if arpt_id else None)
                or (cache_map.get(icao[1:]) if (is_us and icao.startswith("K")) else None)
            )
            apt_contacts = (
                public_contacts_map.get(icao)
                or (public_contacts_map.get(arpt_id) if arpt_id else None)
                or (public_contacts_map.get(icao[1:]) if (is_us and icao.startswith("K")) else None)
                or {}
            )
            fbo_dir_entries = _lookup_fbo_dir_entries(fbo_dir_map, icao, faa=arpt_id, country=apt_country)
            rep_list = active_reports_map.get(icao) or (
                active_reports_map.get(arpt_id) if arpt_id else None
            )
            ca_rec = None
            if apt_country == "CA":
                ca_rec = ca_fuel_map.get(icao) or (ca_fuel_map.get(arpt_id) if arpt_id else None)
                apt = _apply_canadian_fuel_precedence(
                    apt=apt,
                    icao=icao,
                    cached_fuel=cached_fuel,
                    ca_rec=ca_rec,
                    active_reps=rep_list,
                    directory=directory,
                    apt_contacts=apt_contacts,
                )
            else:
                if cached_fuel:
                    _apply_airnav_cache_to_apt(apt, cached_fuel, icao, directory, apt_contacts)
                if rep_list:
                    apt = merge_pilot_reports_into_airport(apt, rep_list)
            merged_known = _merge_known_fbos(
                apt,
                icao,
                cached_fuel=cached_fuel,
                fbo_dir_entries=fbo_dir_entries,
                ca_known_fbos=ca_rec.get("known_fbos") if isinstance(ca_rec, dict) else None,
            )
            if merged_known:
                apt["known_fbos"] = merged_known
            else:
                apt.pop("known_fbos", None)
            if apt.get("fetched_at"):
                apt["fetched_at"] = coarsen_public_timestamp(apt["fetched_at"])

            if (
                (apt.get("country") or "US").upper() != "US"
                or apt.get("has_pilot_reports")
                or apt.get("fbos")
                or apt.get("best_price") is not None
                or apt.get("faa_reports_fuel")
            ):
                apt["no_fuel_reported"] = False
            else:
                apt["no_fuel_reported"] = True

            conf_summary = confirmations_map.get(icao) or (
                confirmations_map.get(arpt_id) if arpt_id else None
            )
            apply_confirmation_fields_to_airport(apt, conf_summary)
            return apt

        overlay = load_faa_nasr_overlay(directory)
        if overlay and overlay.get("private_airports"):
            nasr_eff = overlay.get("effective_date") or "2026"
            runways_by_site = overlay.get("runways_by_site") or {}
            runways_by_ident = overlay.get("runways_by_ident") or {}
            freqs_by_ident = overlay.get("freqs_by_ident") or {}

            for prec in overlay.get("private_airports") or []:
                icao = (prec.get("icao") or "").upper().strip()
                if not icao or icao in seen_private_icaos:
                    continue
                arpt_id = (prec.get("arpt_id") or icao).upper().strip()
                site_no = (prec.get("site_no") or "").strip()

                rwys = list(
                    (runways_by_site.get(site_no) if site_no else None)
                    or (runways_by_ident.get(arpt_id) if arpt_id else None)
                    or prec.get("runways")
                    or []
                )
                freq_list = list(
                    (freqs_by_ident.get(icao) if icao else None)
                    or (freqs_by_ident.get(arpt_id) if arpt_id else None)
                    or []
                )
                ctaf_freq = prec.get("ctaf_base")
                unicom_freq = prec.get("unicom_base")
                tower_freq = None
                for f_item in freq_list:
                    ftype = (f_item.get("type") or "").upper()
                    fmhz = f_item.get("frequency_mhz")
                    if fmhz is None or not (108.0 <= float(fmhz) <= 137.0):
                        continue
                    if ftype == "CTAF" and ctaf_freq is None:
                        ctaf_freq = fmhz
                    elif ftype == "UNIC" and unicom_freq is None:
                        unicom_freq = fmhz
                    elif ftype == "TWR" and tower_freq is None:
                        tower_freq = fmhz
                if ctaf_freq is None and unicom_freq is not None:
                    ctaf_freq = unicom_freq
                elif unicom_freq is None and ctaf_freq is not None:
                    unicom_freq = ctaf_freq

                apt: Dict[str, Any] = {
                    "icao": icao,
                    "faa": arpt_id,
                    "iata": "",
                    "raw_ident": arpt_id,
                    "name": prec.get("name") or f"{icao} Airport",
                    "city": prec.get("city") or "",
                    "state": prec.get("state") or "",
                    "country": prec.get("country") or "US",
                    "lat": prec.get("lat"),
                    "lon": prec.get("lon"),
                    "elevation_ft": prec.get("elevation_ft"),
                    "is_private": True,
                    "facility_type": "private",
                    "facility_use_code": "PR",
                    "tower": bool(prec.get("tower", False)),
                    "tower_freq": round(float(tower_freq), 3) if tower_freq is not None else None,
                    "ctaf_freq": round(float(ctaf_freq), 3) if ctaf_freq is not None else None,
                    "unicom_freq": round(float(unicom_freq), 3) if unicom_freq is not None else None,
                    "frequencies": freq_list,
                    "runways": rwys,
                    "faa_fuel_types": list(prec.get("faa_fuel_types") or []),
                    "faa_reports_fuel": bool(prec.get("faa_reports_fuel", False)),
                    "fbos": [],
                    "best_price": None,
                    "primary_fuel": None,
                    "fuels_available": [],
                    "has_pilot_reports": False,
                    "pilot_report_count": 0,
                    "no_fuel_reported": False,
                    "last_updated": None,
                    "fetched_at": None,
                    "source": f"FAA NASR 28-Day Subscription ({nasr_eff})",
                }
                if prec.get("faa_fuel_remarks"):
                    apt["faa_fuel_remarks"] = list(prec["faa_fuel_remarks"])
                apt = _attach_fuel_and_reports(apt, icao, arpt_id)
                seen_private_icaos.add(icao)
                airports_list.append(apt)

        # Merge Canadian private fixed-wing airports from OurAirports CSVs
        ca_csv_path = (
            os.path.join(directory, "airports.csv")
            if os.path.exists(os.path.join(directory, "airports.csv"))
            else (None if directory != DATA_DIR else None)
        )
        if directory == DATA_DIR or ca_csv_path is not None:
            try:
                try:
                    from .build_airport_database import load_frequencies, load_runways
                    from .fetch_fuel_data import load_canadian_private_airports
                except ImportError:
                    from build_airport_database import load_frequencies, load_runways
                    from fetch_fuel_data import load_canadian_private_airports

                ca_priv_raw = load_canadian_private_airports(csv_path=ca_csv_path)
                if ca_priv_raw:
                    oa_rwys_ident, oa_rwys_ref = load_runways()
                    oa_freqs_ident, oa_freqs_ref = load_frequencies()
                    for prec in ca_priv_raw:
                        icao = (prec.get("icao") or "").upper().strip()
                        if not icao or icao in seen_private_icaos:
                            continue
                        faa_id = (prec.get("faa") or icao).upper().strip()
                        raw_id = (prec.get("raw_ident") or icao).upper().strip()
                        ref = (prec.get("airport_ref") or "").strip()

                        rwys = list(
                            (oa_rwys_ref.get(ref) if ref else None)
                            or oa_rwys_ident.get(icao)
                            or oa_rwys_ident.get(raw_id)
                            or oa_rwys_ident.get(faa_id)
                            or []
                        )
                        freq_list = list(
                            (oa_freqs_ref.get(ref) if ref else None)
                            or oa_freqs_ident.get(icao)
                            or oa_freqs_ident.get(raw_id)
                            or oa_freqs_ident.get(faa_id)
                            or []
                        )
                        clean_freq_list = []
                        ctaf_freq = None
                        unicom_freq = None
                        tower_freq = None
                        for f_item in freq_list:
                            ftype = (f_item.get("type") or "").upper()
                            fmhz = f_item.get("frequency_mhz")
                            if fmhz is None or not (108.0 <= float(fmhz) <= 137.0):
                                continue
                            clean_freq_list.append(f_item)
                            fdesc_u = (f_item.get("description") or ftype).upper()
                            if ("CTAF" in ftype or "CTAF" in fdesc_u) and ctaf_freq is None:
                                ctaf_freq = fmhz
                            elif ("UNIC" in ftype or "UNICOM" in fdesc_u) and unicom_freq is None:
                                unicom_freq = fmhz
                            elif (ftype in ("TWR", "TOWER") or "TOWER" in fdesc_u) and tower_freq is None:
                                tower_freq = fmhz
                        if ctaf_freq is None and unicom_freq is not None:
                            ctaf_freq = unicom_freq
                        elif unicom_freq is None and ctaf_freq is not None:
                            unicom_freq = ctaf_freq

                        apt = {
                            "icao": icao,
                            "faa": faa_id,
                            "iata": prec.get("iata") or "",
                            "raw_ident": raw_id,
                            "name": prec.get("name") or f"{icao} Airport",
                            "city": prec.get("city") or "",
                            "state": prec.get("state") or "",
                            "country": "CA",
                            "lat": prec.get("lat"),
                            "lon": prec.get("lon"),
                            "elevation_ft": prec.get("elevation_ft"),
                            "is_private": True,
                            "facility_type": "private",
                            "facility_use_code": "PR",
                            "tower": bool(tower_freq is not None),
                            "tower_freq": round(float(tower_freq), 3) if tower_freq is not None else None,
                            "ctaf_freq": round(float(ctaf_freq), 3) if ctaf_freq is not None else None,
                            "unicom_freq": round(float(unicom_freq), 3) if unicom_freq is not None else None,
                            "frequencies": clean_freq_list,
                            "runways": rwys,
                            "faa_fuel_types": [],
                            "faa_reports_fuel": False,
                            "fbos": [],
                            "best_price": None,
                            "primary_fuel": None,
                            "fuels_available": [],
                            "has_pilot_reports": False,
                            "pilot_report_count": 0,
                            "no_fuel_reported": False,
                            "last_updated": None,
                            "fetched_at": None,
                            "source": prec.get("source") or "OurAirports / NAV CANADA Directory",
                        }
                        apt = _attach_fuel_and_reports(apt, icao, faa_id)
                        seen_private_icaos.add(icao)
                        airports_list.append(apt)
            except Exception as ca_priv_err:
                print(f"Notice: Canadian private catalog merge skipped: {ca_priv_err}", file=sys.stderr)
    except Exception as e:
        print(f"Notice: Error building in-memory private catalog: {e}", file=sys.stderr)
        airports_list = []

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _private_catalog_cache = {
        "version": CATALOG_SCHEMA_VERSION,
        "effective_date": nasr_eff,
        "last_synced": now_iso,
        "total_airports": len(airports_list),
        "airports": airports_list,
    }
    _private_catalog_dir = directory
    _private_ident_index = _rebuild_private_ident_index(airports_list)
    return _private_catalog_cache


def find_catalog_airport(
    code: str,
    directory: str = DATA_DIR,
    include_private: bool = False,
) -> Optional[Dict[str, Any]]:
    """Fast lookup of an airport in the catalog by ICAO, FAA, or IATA code (optionally private)."""
    global _catalog_ident_index, _private_ident_index
    clean_code = (code or "").strip().upper()
    if not clean_code:
        return None
    catalog = load_catalog(directory=directory, force_reload=False)
    if not _catalog_ident_index and catalog:
        _catalog_ident_index = _rebuild_ident_index(catalog.get("airports", []))

    matched = _catalog_ident_index.get(clean_code)
    if not matched:
        if clean_code.startswith("K") and len(clean_code) in (4, 5):
            matched = _catalog_ident_index.get(clean_code[1:])
        elif len(clean_code) == 3:
            matched = _catalog_ident_index.get("K" + clean_code)
            if not matched and clean_code.isalpha():
                matched = _catalog_ident_index.get("C" + clean_code)

    if not matched and include_private:
        priv_catalog = load_private_catalog(directory=directory, force_reload=False)
        if not _private_ident_index and priv_catalog:
            _private_ident_index = _rebuild_private_ident_index(priv_catalog.get("airports", []))
        matched = _private_ident_index.get(clean_code)
        if not matched:
            if clean_code.startswith("K") and len(clean_code) in (4, 5):
                matched = _private_ident_index.get(clean_code[1:])
            elif len(clean_code) == 3:
                matched = _private_ident_index.get("K" + clean_code)
                if not matched and clean_code.isalpha():
                    matched = _private_ident_index.get("C" + clean_code)

    if matched:
        if matched.get("fbos"):
            matched["fbos"] = merge_public_fbo_contacts(
                matched.get("icao") or clean_code,
                matched.get("fbos"),
                directory=directory,
            )
        if matched.get("source"):
            matched["source"] = sanitize_public_source(matched.get("source"))
        if matched.get("fetched_at"):
            matched["fetched_at"] = coarsen_public_timestamp(matched.get("fetched_at"))
    return matched


def get_airport_details(
    code: str,
    directory: str = DATA_DIR,
    include_private: bool = True,
    personal_quarantined: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Resolve a single airport (public or private) with fresh SQLite cache overlay,
    Canadian fuel source precedence (Direct FBO > Pilot Reports > Fresh 100ll.ca
    > Selective AirNav Hub > Aging 100ll.ca > Historical reference), public FBO
    contacts, pilot confirmations, and public metadata sanitization.
    """
    matched = find_catalog_airport(code, directory=directory, include_private=include_private)
    if not matched:
        return None

    apt = dict(matched)
    canon_icao = (apt.get("icao") or code or "").upper().strip()
    apt_country = (apt.get("country") or "US").upper().strip() or "US"
    apt["country"] = apt_country

    cached_fuel = airnav.get_from_cache(canon_icao, allow_expired=True)
    rep_list = pilot_reports.get_active_reports_for_icao(canon_icao)
    apt_contacts: Dict[str, Dict[str, str]] = {}
    if _should_use_fbo_directory(directory) and canon_icao:
        try:
            apt_contacts = fbo_directory.get_public_contacts_for_icao(canon_icao) or {}
        except Exception:
            apt_contacts = {}
    fbo_dir_entries = _load_fbo_dir_entries_for_icao(
        canon_icao,
        faa=str(apt.get("faa") or ""),
        country=apt_country,
        directory=directory,
    )

    ca_rec = None
    if apt_country == "CA":
        ca_store = _resolve_ca_fuel_store(directory)
        ca_rec = ca_store.get_record(canon_icao) if ca_store is not None else None
        apt["fbos"] = []
        apt["best_price"] = None
        apt["primary_fuel"] = None
        apt["fuels_available"] = []
        apt = _apply_canadian_fuel_precedence(
            apt=apt,
            icao=canon_icao,
            cached_fuel=cached_fuel,
            ca_rec=ca_rec,
            active_reps=rep_list,
            directory=directory,
            apt_contacts=apt_contacts,
            personal_quarantined=personal_quarantined,
        )
    else:
        if cached_fuel and cached_fuel.get("fbos"):
            _apply_airnav_cache_to_apt(apt, cached_fuel, canon_icao, directory, apt_contacts)
        if rep_list or personal_quarantined:
            apt = merge_pilot_reports_into_airport(
                apt,
                rep_list,
                personal_quarantined=personal_quarantined,
            )

    merged_known = _merge_known_fbos(
        apt,
        canon_icao,
        cached_fuel=cached_fuel,
        fbo_dir_entries=fbo_dir_entries,
        ca_known_fbos=ca_rec.get("known_fbos") if isinstance(ca_rec, dict) else None,
    )
    if merged_known:
        apt["known_fbos"] = merged_known
        if apt_country == "CA" and not apt.get("fbos") and apt.get("best_price") is None:
            apt["no_fuel_reported"] = False
    else:
        apt.pop("known_fbos", None)

    apt = sanitize_public_airport_dict(
        apt,
        icao=canon_icao,
        directory=directory,
        contacts_by_key=apt_contacts,
    )
    conf_summary = price_intel.get_confirmation_summary(canon_icao)
    apply_confirmation_fields_to_airport(apt, conf_summary)
    _attach_customs_aoe_to_apt(apt, directory=directory)
    if apt.get("fetched_at"):
        apt["fetched_at"] = coarsen_public_timestamp(apt["fetched_at"])
    return apt


def search_airports(
    query: str,
    include_private: bool = True,
    limit: int = 20,
    directory: str = DATA_DIR,
) -> List[Dict[str, Any]]:
    """
    Fast case-insensitive airport search over public catalog + (when include_private)
    private catalog. Ranks: (0) exact ICAO/FAA match (public first), (1) ICAO/FAA prefix,
    (2) name/city substring match.
    """
    q_raw = (query or "").strip()
    if not q_raw:
        return []
    q_upper = q_raw.upper()
    q_lower = q_raw.lower()
    q_tokens = q_lower.split() if " " in q_lower else []
    try:
        eff_limit = max(1, min(int(limit), 50))
    except (TypeError, ValueError):
        eff_limit = 20

    pub_cat = load_catalog(directory=directory, force_reload=False) or {}
    pub_airports = pub_cat.get("airports", [])

    candidates: List[Tuple[Tuple[int, int, int, str], Dict[str, Any], bool]] = []
    seen_icaos = set()

    def _scan(airports_iter: List[Dict[str, Any]], is_priv_pool: bool) -> None:
        for apt in airports_iter:
            icao_u = (apt.get("icao") or "").upper().strip()
            if not icao_u or icao_u in seen_icaos:
                continue
            faa_u = (apt.get("faa") or "").upper().strip()
            iata_u = (apt.get("iata") or "").upper().strip()
            name_l = (apt.get("name") or "").lower()
            city_l = (apt.get("city") or "").lower()
            state_l = (apt.get("state") or "").lower()

            tier: Optional[int] = None
            if q_upper == icao_u or (faa_u and q_upper == faa_u) or (iata_u and q_upper == iata_u):
                tier = 0
            elif (icao_u.startswith(q_upper)) or (faa_u and faa_u.startswith(q_upper)):
                tier = 1
            elif q_lower in name_l or q_lower in city_l:
                tier = 2
            elif q_tokens:
                haystack = f"{icao_u.lower()} {faa_u.lower()} {name_l} {city_l} {state_l}"
                if all(tok in haystack for tok in q_tokens):
                    tier = 2

            if tier is None:
                continue

            seen_icaos.add(icao_u)
            is_priv = bool(is_priv_pool or apt.get("is_private") or apt.get("facility_type") == "private")
            sort_key = (
                tier,
                1 if is_priv else 0,
                0 if apt.get("best_price") is not None else 1,
                icao_u,
            )
            candidates.append((sort_key, apt, is_priv))

    _scan(pub_airports, False)
    if include_private:
        priv_cat = load_private_catalog(directory=directory, force_reload=False) or {}
        _scan(priv_cat.get("airports", []), True)

    candidates.sort(key=lambda item: item[0])
    results: List[Dict[str, Any]] = []
    for _sk, apt, is_priv in candidates[:eff_limit]:
        longest_rwy, paved = _runway_length_and_paved(apt)
        results.append({
            "icao": apt.get("icao") or "",
            "faa": apt.get("faa") or "",
            "name": apt.get("name") or "",
            "city": apt.get("city") or "",
            "state": apt.get("state") or "",
            "country": apt.get("country") or "US",
            "lat": apt.get("lat"),
            "lon": apt.get("lon"),
            "is_private": is_priv,
            "facility_type": "private" if is_priv else (apt.get("facility_type") or "public"),
            "best_price": apt.get("best_price"),
            "primary_fuel": apt.get("primary_fuel"),
            "faa_reports_fuel": bool(apt.get("faa_reports_fuel", False)),
            "has_pilot_reports": bool(apt.get("has_pilot_reports", False)),
            "no_fuel_reported": bool(apt.get("no_fuel_reported", False)),
            "longest_runway_ft": longest_rwy,
            "paved": paved,
        })
    return results


def get_private_map_index(directory: str = DATA_DIR) -> List[List[Any]]:
    """
    Return a compact array-of-arrays index of operational US & Canadian private airports
    for fast purple-dot Canvas map rendering:
      [icao, faa, name, city, state, lat, lon, best_price, longest_rwy_ft, paved, country]
    """
    priv_cat = load_private_catalog(directory=directory, force_reload=False) or {}
    priv_airports = priv_cat.get("airports", [])
    if not priv_airports:
        return []

    use_live_reports = _db_matches_dir(pilot_reports, directory)
    active_reports_map = (
        pilot_reports.get_all_active_reports_by_icao() if use_live_reports else {}
    )

    rows: List[List[Any]] = []
    for apt in priv_airports:
        lat = apt.get("lat")
        lon = apt.get("lon")
        if lat is None or lon is None:
            continue
        icao = (apt.get("icao") or "").upper().strip()
        if not icao:
            continue
        faa = (apt.get("faa") or icao).upper().strip()
        best_price = apt.get("best_price")
        if icao in active_reports_map:
            merged = merge_pilot_reports_into_airport(apt, active_reports_map[icao])
            best_price = merged.get("best_price")
        rwys = apt.get("runways") or []
        longest_rwy = 0
        paved = False
        for rw in rwys:
            if not isinstance(rw, dict):
                continue
            rlen = int(rw.get("length") or 0)
            if rlen > longest_rwy:
                longest_rwy = rlen
            surf = str(rw.get("surface") or "").lower()
            if any(k in surf for k in ("asphalt", "concrete", "paved", "bitum", "macadam")):
                paved = True
        rows.append([
            icao,
            faa,
            apt.get("name") or icao,
            apt.get("city") or "",
            apt.get("state") or "",
            round(float(lat), 4),
            round(float(lon), 4),
            round(float(best_price), 2) if isinstance(best_price, (int, float)) else None,
            longest_rwy,
            1 if paved else 0,
            apt.get("country") or "US",
        ])
    return rows


def get_private_fueled_airports(directory: str = DATA_DIR) -> List[Dict[str, Any]]:
    """
    Return private airports that currently have fuel prices, FBOs, or active
    pilot reports (with live pilot reports merged).
    """
    priv_cat = load_private_catalog(directory=directory, force_reload=False) or {}
    priv_airports = priv_cat.get("airports", [])
    if not priv_airports:
        return []

    use_live_reports = _db_matches_dir(pilot_reports, directory)
    active_reports_map = (
        pilot_reports.get_all_active_reports_by_icao() if use_live_reports else {}
    )
    confirmations_map = (
        price_intel.get_all_confirmation_summaries()
        if _db_matches_dir(price_intel, directory)
        else {}
    )

    fueled: List[Dict[str, Any]] = []
    for apt in priv_airports:
        icao = (apt.get("icao") or "").upper().strip()
        faa = (apt.get("faa") or "").upper().strip()
        rep_list = active_reports_map.get(icao) or (
            active_reports_map.get(faa) if faa else None
        )
        if not (
            apt.get("best_price") is not None
            or bool(apt.get("fbos"))
            or bool(apt.get("has_pilot_reports"))
            or bool(rep_list)
        ):
            continue

        item = sanitize_public_airport_dict(apt, icao=icao, directory=directory)
        if use_live_reports and (rep_list or item.get("has_pilot_reports")):
            item = merge_pilot_reports_into_airport(item, rep_list or [])
            if item.get("fetched_at"):
                item["fetched_at"] = coarsen_public_timestamp(item["fetched_at"])
        conf_summary = confirmations_map.get(icao) or (
            confirmations_map.get(faa) if faa else None
        )
        apply_confirmation_fields_to_airport(item, conf_summary)

        if (
            item.get("best_price") is not None
            or bool(item.get("fbos"))
            or bool(item.get("has_pilot_reports"))
        ):
            item["is_private"] = True
            item["facility_type"] = "private"
            item["no_fuel_reported"] = False
            fueled.append(item)
    return fueled


def _haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_miles = 3958.8
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2.0) ** 2
    return 2.0 * r_miles * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def get_cached_nearby_airports(
    target_apt: Dict[str, Any],
    radius_miles: float = 45.0,
    directory: str = DATA_DIR,
) -> List[Dict[str, Any]]:
    """
    Return the target airport plus nearby cached fuel airports within radius_miles
    using our local catalog and .airnav_cache (0 AirNav requests).
    """
    if not target_apt:
        return []
    t_lat = target_apt.get("lat")
    t_lon = target_apt.get("lon")
    target_copy = sanitize_public_airport_dict(target_apt, directory=directory)
    target_copy["distance_nm"] = 0.0

    if t_lat is None or t_lon is None:
        return [target_copy]

    catalog = load_catalog(directory=directory, force_reload=False) or {}
    airports = catalog.get("airports", [])
    target_icao = (target_copy.get("icao") or "").upper().strip()

    nearby = []
    for apt in airports:
        lat = apt.get("lat")
        lon = apt.get("lon")
        if lat is None or lon is None:
            continue
        icao = (apt.get("icao") or "").upper().strip()
        if not icao or icao == target_icao:
            continue
        dist_mi = _haversine_miles(float(t_lat), float(t_lon), float(lat), float(lon))
        if dist_mi > radius_miles:
            continue

        cached_fresh = airnav.get_from_cache(icao, allow_expired=True)
        merged = dict(apt)
        rep_list = pilot_reports.get_active_reports_for_icao(icao)
        if (merged.get("country") or "US").upper().strip() == "CA":
            ca_store = _resolve_ca_fuel_store(directory)
            ca_rec = ca_store.get_record(icao) if ca_store is not None else None
            merged["fbos"] = []
            merged["best_price"] = None
            merged = _apply_canadian_fuel_precedence(
                apt=merged,
                icao=icao,
                cached_fuel=cached_fresh,
                ca_rec=ca_rec,
                active_reps=rep_list,
                directory=directory,
                apt_contacts={},
            )
            merged = sanitize_public_airport_dict(merged, icao=icao, directory=directory)
        else:
            if cached_fresh:
                for k in ("fbos", "best_price", "primary_fuel", "fuels_available", "last_updated", "fetched_at", "source", "no_fuel_reported"):
                    if k in cached_fresh and cached_fresh[k] is not None:
                        merged[k] = cached_fresh[k]
            merged = sanitize_public_airport_dict(merged, icao=icao, directory=directory)
            if rep_list:
                merged = merge_pilot_reports_into_airport(merged, rep_list)
                if merged.get("fetched_at"):
                    merged["fetched_at"] = coarsen_public_timestamp(merged["fetched_at"])

        if merged.get("fbos") or merged.get("best_price") is not None:
            merged["distance_nm"] = round(dist_mi * 0.868976, 1)
            nearby.append((dist_mi, merged))

    nearby.sort(key=lambda item: item[0])
    return [target_copy] + [item[1] for item in nearby]


_summary_bytes_cache = None
_summary_gzip_cache = None
_summary_etag_cache = None
_summary_cached_dir = None
_summary_built_at_cache_ts = 0.0
_summary_disk_mtime_cache = 0.0
_summary_freshness_checked_at = 0.0
_SUMMARY_CROSS_PROCESS_POLL_SECONDS = 5.0


def _compact_summary_fbos(fbos: Any) -> List[Dict[str, Any]]:
    """Return a lean copy of FBO dicts for /api/airports (full details live in /api/airport/<icao>)."""
    if not isinstance(fbos, list):
        return []
    compact_list: List[Dict[str, Any]] = []
    for fbo in fbos:
        if not isinstance(fbo, dict):
            continue
        cf: Dict[str, Any] = {}
        for fk in ("name", "phone", "quote_date", "notes", "pilot_reported", "tax_included"):
            fv = fbo.get(fk)
            if fv is not None and fv != "" and fv is not False and not (fk == "phone" and fv == "N/A"):
                cf[fk] = fv
        clean_brand = _normalize_public_brand(fbo.get("brand"))
        if clean_brand:
            cf["brand"] = clean_brand
        progs = normalize_fuel_programs(fbo.get("programs"), brand=str(fbo.get("brand") or ""))
        if progs:
            cf["programs"] = progs
        fuels = fbo.get("fuels") or {}
        if isinstance(fuels, dict) and fuels:
            cfuels: Dict[str, Any] = {}
            for fuel_key, fobj in fuels.items():
                if not isinstance(fobj, dict):
                    continue
                co: Dict[str, Any] = {
                    "price": fobj.get("price"),
                    "type": fobj.get("type"),
                    "service": fobj.get("service"),
                }
                if fobj.get("pilot_reported"):
                    co["pilot_reported"] = True
                if fobj.get("reported_at"):
                    co["reported_at"] = fobj.get("reported_at")
                if fobj.get("tax_included"):
                    co["tax_included"] = True
                for nk in ("native_price", "native_currency", "native_unit", "fx_usd_cad"):
                    nv = fobj.get(nk)
                    if nv is not None and nv != "":
                        co[nk] = nv
                cfuels[fuel_key] = co
            if cfuels:
                cf["fuels"] = cfuels
        compact_list.append(cf)
    return compact_list


def _store_summary_bundle(
    raw_bytes: bytes,
    directory: str,
    gzip_bytes: Optional[bytes] = None,
    cache_ts: Optional[float] = None,
    disk_mtime: Optional[float] = None,
) -> Tuple[bytes, bytes, str]:
    """Compress (if not already compressed) and hash summary bytes once, caching in memory."""
    global _summary_bytes_cache, _summary_gzip_cache, _summary_etag_cache, _summary_cached_dir
    global _summary_built_at_cache_ts, _summary_disk_mtime_cache, _summary_freshness_checked_at
    gz = gzip_bytes if gzip_bytes is not None else gzip.compress(raw_bytes, compresslevel=6)
    etag = f'"{hashlib.sha256(raw_bytes).hexdigest()[:16]}"'
    _summary_bytes_cache = raw_bytes
    _summary_gzip_cache = gz
    _summary_etag_cache = etag
    _summary_cached_dir = directory
    if cache_ts is not None:
        _summary_built_at_cache_ts = float(cache_ts)
    elif directory == DATA_DIR:
        try:
            _summary_built_at_cache_ts = _get_latest_fuel_cache_timestamp(directory)
        except Exception:
            _summary_built_at_cache_ts = 0.0
    if disk_mtime is not None:
        _summary_disk_mtime_cache = float(disk_mtime)
    _summary_freshness_checked_at = time.monotonic()
    return raw_bytes, gz, etag


def _read_disk_summary_bundle(summary_file: str, directory: str) -> Optional[Tuple[bytes, bytes, str]]:
    """Load summary JSON (and matching pre-gzipped .gz sidecar if fresh) from disk into memory."""
    try:
        file_mtime = os.path.getmtime(summary_file)
        with open(summary_file, "rb") as f:
            disk_bytes = f.read()
        if not disk_bytes:
            return None
        gz_bytes = None
        gz_file = summary_file + ".gz"
        if os.path.exists(gz_file):
            try:
                if os.path.getmtime(gz_file) >= file_mtime - 1.0:
                    with open(gz_file, "rb") as gzf:
                        candidate_gz = gzf.read()
                    if candidate_gz.startswith(b"\x1f\x8b"):
                        gz_bytes = candidate_gz
            except OSError:
                gz_bytes = None
        return _store_summary_bundle(disk_bytes, directory, gzip_bytes=gz_bytes, disk_mtime=file_mtime)
    except Exception:
        return None


def _write_file_atomic(target_path: str, payload: bytes, prefix: str) -> None:
    target_dir = os.path.dirname(target_path) or DATA_DIR
    fd, tmp_path = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=target_dir)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _build_and_persist_summary_bundle(
    directory: str = DATA_DIR,
    force_catalog_reload: bool = False,
) -> Tuple[bytes, bytes, str]:
    """Synchronously assemble, gzip, cache, and atomically persist the summary catalog."""
    global _summary_dirty
    with _summary_build_lock:
        catalog = load_catalog(directory=directory, force_reload=force_catalog_reload)
        airports = catalog.get("airports", [])
        _omit_detail_keys = (
            "frequencies",
            "approach_desc",
            "departure_desc",
            "ground_desc",
            "clearance_desc",
            "weather_desc",
        )
        summary_airports = []
        for apt in airports:
            raw_summary = {
                "icao": apt.get("icao"),
                "faa": apt.get("faa"),
                "iata": apt.get("iata", ""),
                "name": apt.get("name"),
                "city": apt.get("city"),
                "state": apt.get("state"),
                "country": apt.get("country") or "US",
                "lat": apt.get("lat"),
                "lon": apt.get("lon"),
                "elevation_ft": apt.get("elevation_ft"),
                "facility_type": apt.get("facility_type", "public"),
                "faa_reports_fuel": bool(apt.get("faa_reports_fuel", False)),
                "tower": apt.get("tower", False),
                "tower_freq": apt.get("tower_freq"),
                "ctaf_freq": apt.get("ctaf_freq"),
                "unicom_freq": apt.get("unicom_freq"),
                "weather_freq": apt.get("weather_freq"),
                "weather_type": apt.get("weather_type"),
                "approach_freq": apt.get("approach_freq"),
                "departure_freq": apt.get("departure_freq"),
                "ground_freq": apt.get("ground_freq"),
                "clearance_freq": apt.get("clearance_freq"),
                "runways": apt.get("runways", []),
                "fbos": _compact_summary_fbos(apt.get("fbos")),
                "best_price": apt.get("best_price"),
                "primary_fuel": apt.get("primary_fuel"),
                "fuels_available": apt.get("fuels_available", []),
                "no_fuel_reported": bool(apt.get("no_fuel_reported", False)),
                "has_pilot_reports": bool(apt.get("has_pilot_reports", False)),
                "pilot_report_count": int(apt.get("pilot_report_count", 0) or 0),
                "confirm_count": int(apt.get("confirm_count", 0) or 0),
                "last_confirmed_at": apt.get("last_confirmed_at"),
                "last_updated": apt.get("last_updated"),
                "fetched_at": coarsen_public_timestamp(apt.get("fetched_at")),
                "ca_freshness": apt.get("ca_freshness"),
                "faa_fuel_types": apt.get("faa_fuel_types") if (not apt.get("fbos") and apt.get("faa_fuel_types")) else None,
                "known_fbos": _compact_summary_known_fbos(apt.get("known_fbos")) if (not apt.get("fbos") and apt.get("known_fbos")) else None,
                "historical_fuel_note": apt.get("historical_fuel_note"),
                "historical_updated": apt.get("historical_updated"),
                "customs_aoe": compact_customs_badge(apt.get("customs_aoe")),
            }
            summary_obj: Dict[str, Any] = {}
            for k, v in raw_summary.items():
                if k in _omit_detail_keys:
                    continue
                if v is None or v is False or v == "" or v == []:
                    continue
                if k in ("pilot_report_count", "confirm_count") and v == 0:
                    continue
                if k == "facility_type" and v == "public":
                    continue
                summary_obj[k] = v
            summary_airports.append(summary_obj)

        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        now_human = time.strftime("%b %d, %Y %I:%M %p UTC", time.gmtime())
        summary_payload = {
            "version": catalog.get("version", CATALOG_SCHEMA_VERSION),
            "last_synced": now_iso,
            "last_synced_human": now_human,
            "fx": get_fx_snapshot(DB_PATH, allow_network=False),
            "total_airports": len(summary_airports),
            "airports": summary_airports,
        }

        raw_bytes = json.dumps(summary_payload, separators=(",", ":")).encode("utf-8")
        raw_out, gzip_out, etag_out = _store_summary_bundle(raw_bytes, directory)
        _summary_dirty = False

        # Persist atomically to airports_summary.json + .gz sidecar if directory is DATA_DIR
        if directory == DATA_DIR:
            try:
                global _summary_disk_mtime_cache
                summary_file = os.path.join(DATA_DIR, "airports_summary.json")
                _write_file_atomic(summary_file, raw_out, ".airports_summary_")
                _write_file_atomic(summary_file + ".gz", gzip_out, ".airports_summary_gz_")
                _summary_disk_mtime_cache = os.path.getmtime(summary_file)
            except Exception:
                pass

        return raw_out, gzip_out, etag_out


def _get_summary_rebuild_debounce_seconds(debounce_seconds: Optional[float] = None) -> float:
    """Resolve summary rebuild debounce delay (0s under pytest unless env/arg overrides; 15s in prod)."""
    if debounce_seconds is not None:
        try:
            return max(0.0, float(debounce_seconds))
        except (TypeError, ValueError):
            pass
    raw_env = os.environ.get("AEROFUEL_SUMMARY_REBUILD_DEBOUNCE_SECONDS")
    if raw_env is not None and str(raw_env).strip() != "":
        try:
            return max(0.0, float(str(raw_env).strip()))
        except (TypeError, ValueError):
            pass
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return 0.0
    return 15.0


def _make_summary_rebuild_timer(delay: float) -> threading.Timer:
    holder: List[Optional[threading.Timer]] = [None]
    timer = threading.Timer(delay, lambda: _run_summary_rebuild_worker(expected_timer=holder[0]))
    holder[0] = timer
    timer.daemon = True
    timer.name = "summary-rebuild-timer"
    return timer


def _run_summary_rebuild_worker(expected_timer: Optional[threading.Timer] = None) -> None:
    """Execute one coalesced summary rebuild and schedule a single follow-up if marked dirty."""
    global _summary_rebuild_inflight, _summary_rebuild_pending, _summary_rebuild_dirty
    global _summary_rebuild_timer, _summary_rebuild_timer_deadline
    global _summary_rebuild_target_dir, _summary_rebuild_force_reload
    global _summary_rebuild_pending_debounce

    with _summary_rebuild_lock:
        if expected_timer is not None and _summary_rebuild_timer is not expected_timer:
            return
        _summary_rebuild_timer = None
        _summary_rebuild_timer_deadline = 0.0
        if _summary_rebuild_inflight:
            _summary_rebuild_dirty = True
            _summary_rebuild_pending = True
            return
        _summary_rebuild_inflight = True
        _summary_rebuild_pending = False
        _summary_rebuild_dirty = False
        run_dir = _summary_rebuild_target_dir
        run_force = _summary_rebuild_force_reload
        _summary_rebuild_force_reload = False

    try:
        _build_and_persist_summary_bundle(
            directory=run_dir,
            force_catalog_reload=run_force,
        )
    except Exception as exc:
        print(f"Notice: Background summary rebuild failed ({exc})", file=sys.stderr)
    finally:
        follow_up_timer: Optional[threading.Timer] = None
        follow_up_thread: Optional[threading.Thread] = None
        with _summary_rebuild_lock:
            _summary_rebuild_inflight = False
            if _summary_rebuild_dirty:
                _summary_rebuild_dirty = False
                follow_delay = (
                    _summary_rebuild_pending_debounce
                    if _summary_rebuild_pending_debounce is not None
                    else _get_summary_rebuild_debounce_seconds()
                )
                _summary_rebuild_pending_debounce = None
                _summary_rebuild_pending = True
                if follow_delay > 0.0:
                    follow_up_timer = _make_summary_rebuild_timer(follow_delay)
                    _summary_rebuild_timer = follow_up_timer
                    _summary_rebuild_timer_deadline = time.monotonic() + follow_delay
                else:
                    follow_up_thread = threading.Thread(
                        target=_run_summary_rebuild_worker,
                        name="summary-rebuild",
                        daemon=True,
                    )
            else:
                _summary_rebuild_pending_debounce = None
        if follow_up_timer is not None:
            follow_up_timer.start()
        elif follow_up_thread is not None:
            follow_up_thread.start()


def cancel_pending_summary_rebuild() -> None:
    """Cancel any scheduled debounced summary rebuild timer (useful for tests/shutdown)."""
    global _summary_rebuild_pending, _summary_rebuild_dirty
    global _summary_rebuild_timer, _summary_rebuild_timer_deadline
    global _summary_rebuild_pending_debounce
    with _summary_rebuild_lock:
        if _summary_rebuild_timer is not None:
            try:
                _summary_rebuild_timer.cancel()
            except Exception:
                pass
            _summary_rebuild_timer = None
        _summary_rebuild_timer_deadline = 0.0
        _summary_rebuild_pending = False
        _summary_rebuild_dirty = False
        _summary_rebuild_pending_debounce = None


def schedule_summary_rebuild(
    directory: str = DATA_DIR,
    force_catalog_reload: bool = False,
    debounce_seconds: Optional[float] = None,
) -> bool:
    """Trigger a debounced, deduplicated background summary rebuild so HTTP requests never stall.

    Returns True when a new rebuild/timer is scheduled, or False when coalesced onto an
    already pending or in-flight rebuild.
    """
    global _summary_rebuild_inflight, _summary_rebuild_pending, _summary_rebuild_dirty
    global _summary_rebuild_timer, _summary_rebuild_timer_deadline
    global _summary_rebuild_target_dir, _summary_rebuild_force_reload
    global _summary_rebuild_pending_debounce

    delay = _get_summary_rebuild_debounce_seconds(debounce_seconds)
    timer_to_start: Optional[threading.Timer] = None
    thread_to_start: Optional[threading.Thread] = None
    scheduled_new = False

    with _summary_rebuild_lock:
        _summary_rebuild_target_dir = directory
        _summary_rebuild_force_reload = _summary_rebuild_force_reload or bool(force_catalog_reload)

        if _summary_rebuild_inflight:
            _summary_rebuild_dirty = True
            _summary_rebuild_pending = True
            _summary_rebuild_pending_debounce = (
                delay
                if _summary_rebuild_pending_debounce is None
                else min(_summary_rebuild_pending_debounce, delay)
            )
            return False

        if _summary_rebuild_timer is not None:
            now_mono = time.monotonic()
            # Coalesce onto the active timer unless caller explicitly asks for an earlier deadline
            if debounce_seconds is not None and (now_mono + delay) < _summary_rebuild_timer_deadline:
                try:
                    _summary_rebuild_timer.cancel()
                except Exception:
                    pass
                _summary_rebuild_timer = None
                _summary_rebuild_timer_deadline = 0.0
                if delay > 0.0:
                    timer_to_start = _make_summary_rebuild_timer(delay)
                    _summary_rebuild_timer = timer_to_start
                    _summary_rebuild_timer_deadline = now_mono + delay
                else:
                    thread_to_start = threading.Thread(
                        target=_run_summary_rebuild_worker,
                        name="summary-rebuild",
                        daemon=True,
                    )
            scheduled_new = False
        elif _summary_rebuild_pending:
            # Immediate worker thread already spawned and about to pick up target_dir/force_reload
            scheduled_new = False
        else:
            _summary_rebuild_pending = True
            scheduled_new = True
            if delay > 0.0:
                timer_to_start = _make_summary_rebuild_timer(delay)
                _summary_rebuild_timer = timer_to_start
                _summary_rebuild_timer_deadline = time.monotonic() + delay
            else:
                thread_to_start = threading.Thread(
                    target=_run_summary_rebuild_worker,
                    name="summary-rebuild",
                    daemon=True,
                )

    if timer_to_start is not None:
        timer_to_start.start()
    elif thread_to_start is not None:
        thread_to_start.start()
    return scheduled_new


def invalidate_summary_cache(
    directory: str = DATA_DIR,
    force_catalog_reload: bool = True,
) -> None:
    """Invalidate in-memory summary/catalog caches so subsequent reads pick up fresh fuel data."""
    global _catalog_cache, _cached_directory, _catalog_ident_index, _catalog_generation
    global _private_catalog_cache, _private_catalog_dir, _private_ident_index
    global _summary_bytes_cache, _summary_gzip_cache, _summary_etag_cache, _summary_dirty
    if force_catalog_reload:
        _catalog_cache = None
        _cached_directory = None
        _catalog_ident_index = {}
        _private_catalog_cache = None
        _private_catalog_dir = None
        _private_ident_index = {}
    _summary_dirty = True
    _summary_bytes_cache = None
    _summary_gzip_cache = None
    _summary_etag_cache = None
    _catalog_generation += 1
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        schedule_summary_rebuild(directory=directory, force_catalog_reload=force_catalog_reload)


def prewarm_summary_catalog_async(directory: str = DATA_DIR) -> None:
    """Pre-load the summary JSON + gzip bundle into worker RAM on startup."""
    def _warm():
        try:
            get_summary_catalog_bundle(directory=directory, force_reload=False, allow_stale=True)
        except Exception as exc:
            print(f"Notice: Startup summary prewarm failed ({exc})", file=sys.stderr)

    threading.Thread(target=_warm, name="summary-prewarm", daemon=True).start()


def get_summary_catalog_bundle(
    directory: str = DATA_DIR,
    force_reload: bool = False,
    allow_stale: bool = False,
) -> Tuple[bytes, bytes, str]:
    """
    Return (raw_json_bytes, gzip_json_bytes, etag) for airports_summary.json.
    When allow_stale=True (production HTTP traffic), serves existing in-memory or
    on-disk pre-gzipped bytes immediately and refreshes dirty/newer caches in the
    background so visitors never hit a multi-second rebuild stall.
    """
    global _summary_bytes_cache, _summary_gzip_cache, _summary_etag_cache, _summary_cached_dir, _summary_dirty
    global _summary_freshness_checked_at
    if (
        _summary_bytes_cache is not None
        and _summary_gzip_cache is not None
        and _summary_etag_cache is not None
        and _summary_cached_dir == directory
        and not force_reload
    ):
        # Detect cross-process updates (peer Gunicorn workers writing airports_summary.json
        # after pilot reports/edits/confirmations, or avgas-warmer updating SQLite)
        if directory == DATA_DIR and not _summary_dirty:
            now_mono = time.monotonic()
            if (now_mono - _summary_freshness_checked_at) >= _SUMMARY_CROSS_PROCESS_POLL_SECONDS:
                _summary_freshness_checked_at = now_mono
                try:
                    peer_summary_file = os.path.join(directory, "airports_summary.json")
                    if os.path.exists(peer_summary_file):
                        disk_mtime = os.path.getmtime(peer_summary_file)
                        if disk_mtime > (_summary_disk_mtime_cache + 0.01):
                            disk_bundle = _read_disk_summary_bundle(peer_summary_file, directory)
                            if disk_bundle is not None:
                                global _catalog_cache, _cached_directory, _catalog_ident_index
                                _catalog_cache = None
                                _cached_directory = None
                                _catalog_ident_index = {}
                                return disk_bundle
                except Exception:
                    pass
                try:
                    latest_db_ts = _get_latest_fuel_cache_timestamp(directory)
                    if latest_db_ts > _summary_built_at_cache_ts:
                        if allow_stale:
                            schedule_summary_rebuild(directory=directory, force_catalog_reload=True)
                            return _summary_bytes_cache, _summary_gzip_cache, _summary_etag_cache
                        return _build_and_persist_summary_bundle(
                            directory=directory,
                            force_catalog_reload=True,
                        )
                except Exception:
                    pass
        if not _summary_dirty:
            return _summary_bytes_cache, _summary_gzip_cache, _summary_etag_cache
        if allow_stale:
            schedule_summary_rebuild(directory=directory, force_catalog_reload=False)
            return _summary_bytes_cache, _summary_gzip_cache, _summary_etag_cache

    summary_file = os.path.join(directory, "airports_summary.json")
    if not os.path.exists(summary_file):
        summary_file = os.path.join(DATA_DIR, "airports_summary.json")

    schema_mismatch = False
    cache_newer_than_summary = False
    if os.path.exists(summary_file):
        try:
            with open(summary_file, "rb") as fh_chk:
                hdr_bytes = fh_chk.read(256)
            expected_ver = f'"version":"{CATALOG_SCHEMA_VERSION}"'.encode("utf-8")
            if expected_ver not in hdr_bytes:
                schema_mismatch = True
                cache_newer_than_summary = True
            else:
                summary_mtime = os.path.getmtime(summary_file)
                if directory == DATA_DIR:
                    cache_newer_than_summary = _get_latest_fuel_cache_timestamp(directory) > summary_mtime
                else:
                    legacy_dir = os.path.join(directory, ".airnav_cache")
                    if os.path.isdir(legacy_dir):
                        cache_newer_than_summary = os.path.getmtime(legacy_dir) > summary_mtime
        except OSError:
            cache_newer_than_summary = False

    if os.path.exists(summary_file) and not force_reload and not schema_mismatch:
        if not _summary_dirty and not cache_newer_than_summary:
            disk_bundle = _read_disk_summary_bundle(summary_file, directory)
            if disk_bundle is not None:
                return disk_bundle
        elif allow_stale:
            disk_bundle = _read_disk_summary_bundle(summary_file, directory)
            if disk_bundle is not None:
                schedule_summary_rebuild(
                    directory=directory,
                    force_catalog_reload=cache_newer_than_summary,
                )
                return disk_bundle

    return _build_and_persist_summary_bundle(
        directory=directory,
        force_catalog_reload=force_reload or cache_newer_than_summary,
    )


def get_summary_catalog_bytes(directory: str = DATA_DIR, force_reload: bool = False) -> bytes:
    """
    Returns pre-encoded UTF-8 bytes for airports_summary.json.
    Regenerates automatically when cache updates occurred on disk or in-memory.
    """
    raw_bytes, _gzip_bytes, _etag = get_summary_catalog_bundle(
        directory=directory,
        force_reload=force_reload,
    )
    return raw_bytes


_ourairports_lookup_cache = None


def get_public_ourairports_lookup(directory: str = DATA_DIR) -> Dict[str, Any]:
    """
    Returns an index of authentic public airports parsed from data/aerofuel/airports.csv.
    Used to guarantee only genuine public airports are ever hydrated into the catalog.
    """
    global _ourairports_lookup_cache
    if _ourairports_lookup_cache is not None:
        return _ourairports_lookup_cache

    csv_path = os.path.join(directory, "airports.csv")
    if not os.path.exists(csv_path):
        csv_path = os.path.join(DATA_DIR, "airports.csv")

    lookup = {}
    if os.path.exists(csv_path):
        try:
            try:
                from .fetch_fuel_data import (
                    CA_PROVINCES,
                    classify_facility_type,
                    is_private_canadian_facility,
                    is_private_facility,
                    map_canadian_identifiers,
                )
            except ImportError:
                from fetch_fuel_data import (
                    CA_PROVINCES,
                    classify_facility_type,
                    is_private_canadian_facility,
                    is_private_facility,
                    map_canadian_identifiers,
                )

            with open(csv_path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for r in reader:
                    iso_c = (r.get("iso_country") or "").upper().strip()
                    iso_r = (r.get("iso_region") or "").upper().strip()
                    if r.get("type") not in (
                        "large_airport",
                        "medium_airport",
                        "small_airport",
                        "seaplane_base",
                    ):
                        continue
                    if iso_c == "US" or iso_r.startswith("US-"):
                        if not is_private_facility(r):
                            ident = (r.get("ident") or "").upper().strip()
                            icao = (r.get("icao_code") or "").upper().strip()
                            local = (r.get("local_code") or "").upper().strip()
                            iata = (r.get("iata_code") or "").upper().strip()
                            gps = (r.get("gps_code") or "").upper().strip()
                            elev_str = (r.get("elevation_ft") or "").strip()
                            apt_name = r.get("name") or f"{ident} Airport"
                            entry = {
                                "icao": icao or ident,
                                "faa": local
                                or (
                                    ident[1:]
                                    if ident.startswith("K")
                                    and len(ident) == 4
                                    and not ident[1:].isdigit()
                                    else ident
                                ),
                                "iata": iata,
                                "name": apt_name,
                                "city": r.get("municipality") or "",
                                "state": (
                                    r.get("iso_region", "").split("-")[-1]
                                    if r.get("iso_region")
                                    else ""
                                ),
                                "country": "US",
                                "lat": float(r.get("latitude_deg") or 0.0),
                                "lon": float(r.get("longitude_deg") or 0.0),
                                "elevation_ft": int(float(elev_str)) if elev_str else None,
                                "facility_type": classify_facility_type(apt_name, r.get("type", "")),
                                "ctaf_freq": None,
                                "unicom_freq": None,
                                "runways": [],
                            }
                            for k in (ident, icao, local, iata, gps):
                                if k and k not in lookup:
                                    lookup[k] = entry
                    elif iso_c == "CA" or iso_r.startswith("CA-"):
                        if not is_private_canadian_facility(r):
                            ca_icao, ca_faa, ca_iata, ca_prov = map_canadian_identifiers(r)
                            if not ca_icao or ca_prov not in CA_PROVINCES:
                                continue
                            elev_str = (r.get("elevation_ft") or "").strip()
                            apt_name = r.get("name") or f"{ca_icao} Airport"
                            entry = {
                                "icao": ca_icao,
                                "faa": ca_faa,
                                "iata": ca_iata,
                                "name": apt_name,
                                "city": r.get("municipality") or "",
                                "state": ca_prov,
                                "country": "CA",
                                "lat": float(r.get("latitude_deg") or 0.0),
                                "lon": float(r.get("longitude_deg") or 0.0),
                                "elevation_ft": int(float(elev_str)) if elev_str else None,
                                "facility_type": classify_facility_type(apt_name, r.get("type", "")),
                                "ctaf_freq": None,
                                "unicom_freq": None,
                                "runways": [],
                            }
                            for k in (ca_icao, ca_faa, ca_iata):
                                if k and k not in lookup:
                                    lookup[k] = entry
        except Exception:
            pass

    _ourairports_lookup_cache = lookup
    return lookup


def update_stored_fuel_data(
    airport_data: Any, directory: str = DATA_DIR, sync_fbo_directory: bool = True
) -> List[str]:
    """
    Updates the in-memory master dataset (and private catalog cache) and saves each
    airport directly to SQLite cache without rewriting monolithic disk files.
    """
    global _catalog_cache, _cached_directory, _private_ident_index
    catalog = load_catalog(directory=directory, force_reload=False)
    if catalog is None:
        return []

    airports = catalog.get("airports", [])
    apt_by_ident = {}
    for a in airports:
        if a.get("icao"):
            apt_by_ident[str(a["icao"]).upper().strip()] = a
        if a.get("faa"):
            apt_by_ident[str(a["faa"]).upper().strip()] = a
        if a.get("iata"):
            apt_by_ident[str(a["iata"]).upper().strip()] = a

    priv_catalog = load_private_catalog(directory=directory, force_reload=False)
    priv_airports = priv_catalog.get("airports", []) if isinstance(priv_catalog, dict) else []
    priv_by_ident: Dict[str, Dict[str, Any]] = {}
    for pa in priv_airports:
        for field in ("icao", "faa", "raw_ident"):
            val = (pa.get(field) or "").upper().strip()
            if val and val not in priv_by_ident:
                priv_by_ident[val] = pa

    # Normalize airport_data into a list of airport dicts
    items_to_process = []
    if isinstance(airport_data, dict):
        if "icao" in airport_data and (
            "fbos" in airport_data
            or "best_price" in airport_data
            or "name" in airport_data
        ):
            items_to_process.append(airport_data)
        else:
            for k, v in airport_data.items():
                if isinstance(v, dict) and not v.get("error"):
                    items_to_process.append(v)
    elif isinstance(airport_data, list):
        for v in airport_data:
            if isinstance(v, dict) and not v.get("error"):
                items_to_process.append(v)

    updated_icaos = []
    public_updated = False
    private_updated = False
    for scraped in items_to_process:
        if not scraped or scraped.get("error"):
            continue
        icao_code = str(scraped.get("icao") or "").upper().strip()
        faa_code = str(scraped.get("faa") or "").upper().strip()
        iata_code = str(scraped.get("iata") or "").upper().strip()

        if not icao_code and not faa_code:
            continue

        # Robust identifier matching across ICAO, FAA, IATA, and 3/4-letter K prefixes
        target_apt = None
        is_private_target = False
        for code in (icao_code, faa_code, iata_code):
            if code and code in apt_by_ident:
                target_apt = apt_by_ident[code]
                break

        if not target_apt and icao_code:
            if (
                icao_code.startswith("K")
                and len(icao_code) == 4
                and icao_code[1:] in apt_by_ident
            ):
                target_apt = apt_by_ident[icao_code[1:]]
            elif len(icao_code) == 3 and ("K" + icao_code) in apt_by_ident:
                target_apt = apt_by_ident["K" + icao_code]

        if not target_apt and priv_by_ident:
            for code in (icao_code, faa_code, iata_code):
                if code and code in priv_by_ident:
                    target_apt = priv_by_ident[code]
                    is_private_target = True
                    break
            if not target_apt and icao_code:
                if (
                    icao_code.startswith("K")
                    and len(icao_code) == 4
                    and icao_code[1:] in priv_by_ident
                ):
                    target_apt = priv_by_ident[icao_code[1:]]
                    is_private_target = True
                elif len(icao_code) == 3 and ("K" + icao_code) in priv_by_ident:
                    target_apt = priv_by_ident["K" + icao_code]
                    is_private_target = True

        if target_apt:
            clean_save_ident = (target_apt.get("icao") or icao_code).upper().strip()
            active_reps = pilot_reports.get_active_reports_for_icao(clean_save_ident) if clean_save_ident else []
            scraped_fbos = scraped.get("fbos") if isinstance(scraped.get("fbos"), list) else None
            scraped_is_empty_negative = (
                bool(scraped.get("no_fuel_reported"))
                and not scraped_fbos
                and scraped.get("best_price") is None
            )
            if scraped_is_empty_negative and active_reps:
                # Never overwrite active pilot-reported FBOs with an empty negative AirNav record
                merged_back = merge_pilot_reports_into_airport(target_apt, active_reps)
                merged_back["no_fuel_reported"] = False
                if is_private_target:
                    merged_back["is_private"] = True
                    merged_back["facility_type"] = "private"
                try:
                    conf_summary = price_intel.get_confirmation_summary(clean_save_ident)
                    apply_confirmation_fields_to_airport(merged_back, conf_summary)
                except Exception:
                    pass
                if merged_back.get("fetched_at"):
                    merged_back["fetched_at"] = coarsen_public_timestamp(merged_back["fetched_at"])
                target_apt.clear()
                target_apt.update(merged_back)
                if clean_save_ident and clean_save_ident not in updated_icaos:
                    updated_icaos.append(clean_save_ident)
                if is_private_target:
                    private_updated = True
                else:
                    public_updated = True
                continue

            if "fbos" in scraped and scraped["fbos"] is not None:
                target_apt["fbos"] = scraped["fbos"]
            if "known_fbos" in scraped and isinstance(scraped["known_fbos"], list):
                target_apt["known_fbos"] = scraped["known_fbos"]

            # Compute or update best_price (prioritize 100LL over UL when both are sold)
            if target_apt.get("fbos"):
                target_apt["best_price"] = compute_best_piston_price(
                    target_apt["fbos"],
                    scraped.get("best_price"),
                )
            elif "best_price" in scraped:
                target_apt["best_price"] = scraped.get("best_price")

            # Compute or update primary_fuel and fuels_available
            if "fuels_available" in scraped and scraped["fuels_available"] is not None:
                target_apt["fuels_available"] = scraped["fuels_available"]
            elif target_apt.get("fbos"):
                avail = set()
                for fbo in target_apt["fbos"]:
                    for fkey, fobj in fbo.get("fuels", {}).items():
                        if isinstance(fobj, dict) and fobj.get("type"):
                            avail.add(fobj["type"])
                target_apt["fuels_available"] = sorted(list(avail))

            if "primary_fuel" in scraped and scraped["primary_fuel"]:
                target_apt["primary_fuel"] = scraped["primary_fuel"]
            elif target_apt.get("fuels_available"):
                fuels_set = set(target_apt["fuels_available"])
                for pref in ("100LL", "94UL", "100UL", "100R", "Mogas"):
                    if pref in fuels_set:
                        target_apt["primary_fuel"] = pref
                        break
                if not target_apt.get("primary_fuel"):
                    target_apt["primary_fuel"] = "100LL" if target_apt.get("best_price") else "None"

            target_apt["fetched_at"] = scraped.get("fetched_at") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            target_apt["last_updated"] = scraped.get("last_updated") or time.strftime("%Y-%m-%d")
            if scraped.get("source"):
                target_apt["source"] = sanitize_public_source(scraped["source"])
            elif target_apt.get("source"):
                target_apt["source"] = sanitize_public_source(target_apt["source"])
            if "no_fuel_reported" in scraped:
                target_apt["no_fuel_reported"] = bool(scraped["no_fuel_reported"])
            elif target_apt.get("fbos") or target_apt.get("best_price") is not None:
                target_apt["no_fuel_reported"] = False

            if is_private_target:
                target_apt["is_private"] = True
                target_apt["facility_type"] = "private"

            if clean_save_ident:
                airnav.save_to_cache(clean_save_ident, target_apt)
                try:
                    pilot_reports.reconcile_quarantined_with_feed(clean_save_ident, target_apt)
                except Exception:
                    pass
                if sync_fbo_directory:
                    try:
                        fbo_directory.sync_from_airport_record(clean_save_ident, target_apt, source="feed")
                    except Exception:
                        pass
                if target_apt.get("fbos"):
                    target_apt["fbos"] = merge_public_fbo_contacts(
                        clean_save_ident, target_apt["fbos"], directory=directory
                    )
                rep_list = pilot_reports.get_active_reports_for_icao(clean_save_ident)
                if rep_list:
                    merged_back = merge_pilot_reports_into_airport(target_apt, rep_list)
                    merged_back["no_fuel_reported"] = False
                    if is_private_target:
                        merged_back["is_private"] = True
                        merged_back["facility_type"] = "private"
                    target_apt.clear()
                    target_apt.update(merged_back)
                try:
                    conf_summary = price_intel.get_confirmation_summary(clean_save_ident)
                    apply_confirmation_fields_to_airport(target_apt, conf_summary)
                except Exception:
                    pass
            if target_apt.get("fetched_at"):
                target_apt["fetched_at"] = coarsen_public_timestamp(target_apt["fetched_at"])

            recorded_ident = target_apt.get("icao") or icao_code
            if recorded_ident and recorded_ident not in updated_icaos:
                updated_icaos.append(recorded_ident)
            if is_private_target:
                private_updated = True
            else:
                public_updated = True
        else:
            # Check if airport is an authentic public airport in our authoritative OurAirports directory
            public_lookup = get_public_ourairports_lookup(directory)
            matched_meta = None
            for code in (icao_code, faa_code, iata_code):
                if code and code in public_lookup:
                    matched_meta = public_lookup[code]
                    break
            if not matched_meta and icao_code:
                if (
                    icao_code.startswith("K")
                    and len(icao_code) == 4
                    and icao_code[1:] in public_lookup
                ):
                    matched_meta = public_lookup[icao_code[1:]]
                elif len(icao_code) == 3 and ("K" + icao_code) in public_lookup:
                    matched_meta = public_lookup["K" + icao_code]

            if matched_meta:
                primary_fuel = scraped.get("primary_fuel")
                best_price = scraped.get("best_price")
                if not primary_fuel:
                    primary_fuel = "100LL" if best_price else "None"

                new_entry = {
                    "icao": matched_meta["icao"] or icao_code,
                    "faa": matched_meta["faa"] or faa_code,
                    "iata": matched_meta.get("iata") or iata_code,
                    "name": matched_meta.get("name")
                    or scraped.get("name", f"{icao_code} Airport"),
                    "city": matched_meta.get("city") or scraped.get("city", ""),
                    "state": matched_meta.get("state") or scraped.get("state", ""),
                    "country": matched_meta.get("country") or scraped.get("country") or "US",
                    "lat": matched_meta.get("lat") or scraped.get("lat", 0.0),
                    "lon": matched_meta.get("lon") or scraped.get("lon", 0.0),
                    "elevation_ft": matched_meta.get("elevation_ft", 0),
                    "ctaf_freq": matched_meta.get("ctaf_freq", 122.8),
                    "unicom_freq": matched_meta.get("unicom_freq", 122.8),
                    "runways": matched_meta.get(
                        "runways",
                        [{"id": "01/19", "length": 3000, "surface": "Asphalt"}],
                    ),
                    "fbos": scraped.get("fbos", []),
                    "best_price": best_price,
                    "primary_fuel": primary_fuel,
                    "fuels_available": scraped.get("fuels_available", []),
                    "last_updated": scraped.get(
                        "last_updated", time.strftime("%Y-%m-%d")
                    ),
                    "fetched_at": scraped.get(
                        "fetched_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    ),
                    "source": sanitize_public_source(scraped.get("source", "Live Fuel Feed")) or "Live Fuel Feed",
                }
                airports.append(new_entry)
                new_ident = new_entry["icao"]
                apt_by_ident[new_ident] = new_entry
                if new_entry.get("faa"):
                    apt_by_ident[new_entry["faa"]] = new_entry
                airnav.save_to_cache(new_ident, new_entry)
                if sync_fbo_directory:
                    try:
                        fbo_directory.sync_from_airport_record(new_ident, new_entry, source="feed")
                    except Exception:
                        pass
                if new_entry.get("fbos"):
                    new_entry["fbos"] = merge_public_fbo_contacts(
                        new_ident, new_entry["fbos"], directory=directory
                    )
                if new_entry.get("fetched_at"):
                    new_entry["fetched_at"] = coarsen_public_timestamp(new_entry["fetched_at"])
                if new_ident not in updated_icaos:
                    updated_icaos.append(new_ident)
                public_updated = True

    if updated_icaos:
        global _summary_dirty, _catalog_generation
        if public_updated:
            _summary_dirty = True
            if isinstance(catalog, dict):
                catalog["airports"] = airports
                catalog["total_airports"] = len(airports)
                catalog["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _catalog_cache = catalog
            _cached_directory = directory
            _catalog_ident_index = _rebuild_ident_index(airports)
        if private_updated:
            _private_ident_index = _rebuild_private_ident_index(priv_airports)
        _catalog_generation += 1
        if public_updated and not os.environ.get("PYTEST_CURRENT_TEST"):
            schedule_summary_rebuild(directory=directory, force_catalog_reload=False)

    return updated_icaos


def apply_pilot_reports_to_catalog(icao: str, directory: str = DATA_DIR) -> Optional[Dict[str, Any]]:
    """
    Re-merge active pilot reports onto the matching catalog airport (public or private)
    in memory and mark the summary catalog dirty when a public airport changed.
    """
    global _catalog_cache, _cached_directory, _catalog_ident_index, _private_ident_index
    global _catalog_generation, _summary_bytes_cache, _summary_gzip_cache, _summary_etag_cache, _summary_dirty
    clean_icao = (icao or "").upper().strip()
    if not clean_icao:
        return None
    catalog = load_catalog(directory=directory, force_reload=False)
    if not catalog:
        return None

    airports = catalog.get("airports", [])
    matched_idx = None
    is_private_match = False
    for idx, apt in enumerate(airports):
        if (apt.get("icao") or "").upper() == clean_icao or (apt.get("faa") or "").upper() == clean_icao:
            matched_idx = idx
            break

    target_list = airports
    if matched_idx is None:
        priv_catalog = load_private_catalog(directory=directory, force_reload=False)
        priv_airports = priv_catalog.get("airports", []) if isinstance(priv_catalog, dict) else []
        for idx, apt in enumerate(priv_airports):
            if (
                (apt.get("icao") or "").upper() == clean_icao
                or (apt.get("faa") or "").upper() == clean_icao
                or (apt.get("raw_ident") or "").upper() == clean_icao
            ):
                matched_idx = idx
                target_list = priv_airports
                is_private_match = True
                break
    if matched_idx is None:
        return None

    canon_icao = (target_list[matched_idx].get("icao") or clean_icao).upper()
    base_apt = dict(target_list[matched_idx])
    cached_airnav = airnav.get_from_cache(canon_icao, allow_expired=True)
    reports = pilot_reports.get_active_reports_for_icao(canon_icao)
    apt_country = (base_apt.get("country") or "US").upper().strip()
    ca_rec = None
    fbo_dir_entries = _load_fbo_dir_entries_for_icao(
        canon_icao,
        faa=str(base_apt.get("faa") or ""),
        country=apt_country,
        directory=directory,
    )
    if apt_country == "CA":
        ca_store = _resolve_ca_fuel_store(directory)
        ca_rec = ca_store.get_record(canon_icao) if ca_store is not None else None
        apt_contacts = {}
        if _should_use_fbo_directory(directory):
            try:
                apt_contacts = fbo_directory.get_public_contacts_for_icao(canon_icao) or {}
            except Exception:
                apt_contacts = {}
        base_apt["fbos"] = []
        base_apt["best_price"] = None
        base_apt["primary_fuel"] = None
        base_apt["fuels_available"] = []
        updated_apt = _apply_canadian_fuel_precedence(
            apt=base_apt,
            icao=canon_icao,
            cached_fuel=cached_airnav,
            ca_rec=ca_rec,
            active_reps=reports,
            directory=directory,
            apt_contacts=apt_contacts,
        )
        updated_apt = sanitize_public_airport_dict(updated_apt, icao=canon_icao, directory=directory, contacts_by_key=apt_contacts)
    else:
        if cached_airnav:
            for k in ("fbos", "best_price", "primary_fuel", "fuels_available", "last_updated", "fetched_at", "source", "no_fuel_reported"):
                if k in cached_airnav and cached_airnav[k] is not None:
                    base_apt[k] = cached_airnav[k]
        base_apt = sanitize_public_airport_dict(base_apt, icao=canon_icao, directory=directory)
        updated_apt = merge_pilot_reports_into_airport(base_apt, reports)
    merged_known = _merge_known_fbos(
        updated_apt,
        canon_icao,
        cached_fuel=cached_airnav,
        fbo_dir_entries=fbo_dir_entries,
        ca_known_fbos=ca_rec.get("known_fbos") if isinstance(ca_rec, dict) else None,
    )
    if merged_known:
        updated_apt["known_fbos"] = merged_known
    else:
        updated_apt.pop("known_fbos", None)
    if is_private_match:
        updated_apt["is_private"] = True
        updated_apt["facility_type"] = "private"
        if (
            updated_apt.get("has_pilot_reports")
            or updated_apt.get("fbos")
            or updated_apt.get("best_price") is not None
            or updated_apt.get("faa_reports_fuel")
        ):
            updated_apt["no_fuel_reported"] = False
    for fbo in updated_apt.get("fbos") or []:
        if isinstance(fbo, dict):
            for key in [k for k in fbo.keys() if str(k).lower() == "email"]:
                fbo.pop(key, None)
    if updated_apt.get("source"):
        updated_apt["source"] = sanitize_public_source(updated_apt["source"])
    if updated_apt.get("fetched_at"):
        updated_apt["fetched_at"] = coarsen_public_timestamp(updated_apt["fetched_at"])
    conf_summary = price_intel.get_confirmation_summary(canon_icao)
    apply_confirmation_fields_to_airport(updated_apt, conf_summary)
    target_list[matched_idx] = updated_apt
    if is_private_match:
        _private_ident_index = _rebuild_private_ident_index(target_list)
    else:
        _catalog_ident_index = _rebuild_ident_index(target_list)
        _summary_dirty = True
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            schedule_summary_rebuild(directory=directory, force_catalog_reload=False, debounce_seconds=1.0)
    _catalog_generation += 1
    return updated_apt


def apply_direct_fbo_prices(
    fbo_id: Any,
    price_entries: List[Dict[str, Any]],
    notes: str = "",
    source: str = "admin_direct",
    directory: str = DATA_DIR,
) -> Dict[str, Any]:
    """
    Update fuel prices on an FBO record directly in SQLite and propagate them to the
    cached/catalog airport record, price intelligence history, and no-fuel warmer flags.
    """
    updated_fbo, parsed_updates = fbo_directory.record_direct_prices(
        fbo_id=fbo_id,
        price_entries=price_entries,
        notes=notes,
        source=source,
    )
    icao = updated_fbo["icao"]
    matched = find_catalog_airport(icao, directory=directory)
    base_apt = dict(matched or {"icao": icao, "faa": icao[1:] if (icao.startswith("K") and len(icao) == 4) else icao})
    cached_rec = airnav.get_from_cache(icao, allow_expired=True)
    if cached_rec and not base_apt.get("fbos"):
        for k in ("fbos", "best_price", "primary_fuel", "fuels_available"):
            if k in cached_rec and cached_rec[k] is not None:
                base_apt[k] = cached_rec[k]

    now = time.time()
    today_iso = time.strftime("%Y-%m-%d", time.gmtime(now))
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    quote_date = time.strftime("%d-%b-%Y", time.gmtime(now))

    existing_fbos = [dict(f) for f in (base_apt.get("fbos") or []) if isinstance(f, dict) and not f.get("pilot_reported")]
    target_key = normalize_fbo_key(updated_fbo["name"])
    fbo_card = {
        "name": updated_fbo["name"],
        "brand": updated_fbo.get("brand", ""),
        "programs": updated_fbo.get("programs") or [],
        "phone": updated_fbo.get("phone") or "N/A",
        "notes": updated_fbo.get("notes") or "Direct FBO Fuel Update",
        "quote_date": quote_date,
        "fuels": updated_fbo.get("fuels") or {},
    }
    replaced = False
    for idx, f in enumerate(existing_fbos):
        if normalize_fbo_key(f.get("name", "")) == target_key:
            merged_card = dict(f)
            merged_fuels = dict(merged_card.get("fuels") or {})
            merged_fuels.update(fbo_card["fuels"])
            merged_card.update(fbo_card)
            merged_card["fuels"] = merged_fuels
            existing_fbos[idx] = merged_card
            replaced = True
            break
    if not replaced:
        existing_fbos.insert(0, fbo_card)

    payload = {
        **base_apt,
        "icao": base_apt.get("icao") or icao,
        "fbos": existing_fbos,
        "best_price": compute_best_piston_price(existing_fbos),
        "fetched_at": now_iso,
        "last_updated": today_iso,
        "source": "Direct FBO Update",
        "no_fuel_reported": False,
    }
    update_stored_fuel_data([payload], directory=directory, sync_fbo_directory=False)

    try:
        cache_warmer.clear_no_fuel_flag(icao)
    except Exception:
        pass

    for _fk, fobj in parsed_updates.items():
        try:
            price_intel.record_point(
                icao=icao,
                fuel_type=fobj["type"],
                service_type=fobj["service"],
                price=fobj["price"],
                source=source,
            )
        except Exception:
            pass

    updated_apt = apply_pilot_reports_to_catalog(icao, directory=directory) or sanitize_public_airport_dict(
        payload, icao=icao, directory=directory
    )
    return {
        "fbo": updated_fbo,
        "airport": updated_apt,
    }


def confirmation_matches_current_price(
    apt: Dict[str, Any],
    conf_summary: Optional[Dict[str, Any]],
) -> bool:
    """
    Return True only if the confirmed fuel price still matches an active published
    quote on `apt` (within $0.01). Automatically invalidates stale confirmations
    once a feed refresh or FBO update changes the airport's fuel price.
    """
    if not isinstance(apt, dict) or not isinstance(conf_summary, dict):
        return False
    raw_conf_price = conf_summary.get("confirmed_price")
    if raw_conf_price is None:
        return True
    try:
        conf_price = round(float(raw_conf_price), 2)
    except (TypeError, ValueError):
        return False

    conf_fuel = _normalize_fuel_grade(str(conf_summary.get("confirmed_fuel_type") or ""))
    conf_svc = _normalize_service(str(conf_summary.get("confirmed_service_type") or "Any"))

    found_any_fbo_quote = False
    for fbo in apt.get("fbos") or []:
        if not isinstance(fbo, dict) or fbo.get("quarantined"):
            continue
        for _fk, fobj in (fbo.get("fuels") or {}).items():
            if not isinstance(fobj, dict) or fobj.get("quarantined"):
                continue
            pval = fobj.get("price")
            if pval is None:
                continue
            try:
                pnum = round(float(pval), 2)
            except (TypeError, ValueError):
                continue
            if pnum <= 0:
                continue
            found_any_fbo_quote = True
            ftype = _normalize_fuel_grade(str(fobj.get("type") or ""))
            fsvc = _normalize_service(str(fobj.get("service") or "Self-Serve"))
            fuel_ok = (not conf_fuel) or (not ftype) or (ftype == conf_fuel)
            svc_ok = (conf_svc == "Any") or (fsvc == "Any") or (fsvc == conf_svc)
            if fuel_ok and svc_ok and abs(pnum - conf_price) <= 0.01:
                return True

    if found_any_fbo_quote:
        return False

    best_price = apt.get("best_price")
    if best_price is not None:
        try:
            if abs(round(float(best_price), 2) - conf_price) <= 0.01:
                return True
        except (TypeError, ValueError):
            pass
    return False


def apply_confirmation_fields_to_airport(
    apt: Dict[str, Any],
    conf_summary: Optional[Dict[str, Any]],
) -> None:
    """Attach confirmation summary onto an airport dict when it still matches the current price."""
    if not isinstance(apt, dict):
        return
    if not conf_summary or not confirmation_matches_current_price(apt, conf_summary):
        apt["confirm_count"] = 0
        apt["last_confirmed_at"] = None
        return

    apt["confirm_count"] = int(conf_summary.get("confirm_count", 0) or 0)
    last_confirmed_at = conf_summary.get("last_confirmed_at")
    apt["last_confirmed_at"] = last_confirmed_at
    if last_confirmed_at:
        conf_day = str(last_confirmed_at)[:10]
        if len(conf_day) == 10 and conf_day[4:5] == "-" and conf_day[7:8] == "-":
            existing_updated = str(apt.get("last_updated") or "")[:10]
            if not existing_updated or existing_updated < conf_day:
                apt["last_updated"] = conf_day


def apply_confirmations_to_catalog(icao: str, directory: str = DATA_DIR) -> Optional[Dict[str, Any]]:
    """
    Attach latest pilot price confirmation summary onto matching catalog airport
    (public or private) and mark summary catalog dirty when a public airport changed.
    """
    global _catalog_ident_index, _private_ident_index, _catalog_generation
    global _summary_bytes_cache, _summary_gzip_cache, _summary_etag_cache, _summary_dirty
    clean_icao = (icao or "").upper().strip()
    if not clean_icao:
        return None
    catalog = load_catalog(directory=directory, force_reload=False)
    if not catalog:
        return None

    airports = catalog.get("airports", [])
    matched_idx = None
    is_private_match = False
    for idx, apt in enumerate(airports):
        if (apt.get("icao") or "").upper() == clean_icao or (apt.get("faa") or "").upper() == clean_icao:
            matched_idx = idx
            break

    target_list = airports
    if matched_idx is None:
        priv_catalog = load_private_catalog(directory=directory, force_reload=False)
        priv_airports = priv_catalog.get("airports", []) if isinstance(priv_catalog, dict) else []
        for idx, apt in enumerate(priv_airports):
            if (
                (apt.get("icao") or "").upper() == clean_icao
                or (apt.get("faa") or "").upper() == clean_icao
                or (apt.get("raw_ident") or "").upper() == clean_icao
            ):
                matched_idx = idx
                target_list = priv_airports
                is_private_match = True
                break
    if matched_idx is None:
        return None

    canon_icao = (target_list[matched_idx].get("icao") or clean_icao).upper()
    target_apt = dict(target_list[matched_idx])
    cached_airnav = airnav.get_from_cache(canon_icao, allow_expired=True)
    reports = pilot_reports.get_active_reports_for_icao(canon_icao)
    ca_rec = None
    apt_country_conf = (target_apt.get("country") or "US").upper().strip()
    fbo_dir_entries = _load_fbo_dir_entries_for_icao(
        canon_icao,
        faa=str(target_apt.get("faa") or ""),
        country=apt_country_conf,
        directory=directory,
    )
    if apt_country_conf == "CA":
        ca_store = _resolve_ca_fuel_store(directory)
        ca_rec = ca_store.get_record(canon_icao) if ca_store is not None else None
        apt_contacts = {}
        if _should_use_fbo_directory(directory):
            try:
                apt_contacts = fbo_directory.get_public_contacts_for_icao(canon_icao) or {}
            except Exception:
                apt_contacts = {}
        target_apt["fbos"] = []
        target_apt["best_price"] = None
        target_apt["primary_fuel"] = None
        target_apt["fuels_available"] = []
        target_apt = _apply_canadian_fuel_precedence(
            apt=target_apt,
            icao=canon_icao,
            cached_fuel=cached_airnav,
            ca_rec=ca_rec,
            active_reps=reports,
            directory=directory,
            apt_contacts=apt_contacts,
        )
        target_apt = sanitize_public_airport_dict(target_apt, icao=canon_icao, directory=directory, contacts_by_key=apt_contacts)
    else:
        if cached_airnav and cached_airnav.get("fbos"):
            for k in ("fbos", "best_price", "primary_fuel", "fuels_available", "last_updated", "fetched_at", "source", "no_fuel_reported"):
                if k in cached_airnav and cached_airnav[k] is not None:
                    target_apt[k] = cached_airnav[k]
        target_apt = sanitize_public_airport_dict(target_apt, icao=canon_icao, directory=directory)
        if reports:
            target_apt = merge_pilot_reports_into_airport(target_apt, reports)
    merged_known = _merge_known_fbos(
        target_apt,
        canon_icao,
        cached_fuel=cached_airnav,
        fbo_dir_entries=fbo_dir_entries,
        ca_known_fbos=ca_rec.get("known_fbos") if isinstance(ca_rec, dict) else None,
    )
    if merged_known:
        target_apt["known_fbos"] = merged_known
    else:
        target_apt.pop("known_fbos", None)
    if is_private_match:
        target_apt["is_private"] = True
        target_apt["facility_type"] = "private"
    for fbo in target_apt.get("fbos") or []:
        if isinstance(fbo, dict):
            for key in [k for k in fbo.keys() if str(k).lower() == "email"]:
                fbo.pop(key, None)
    if target_apt.get("source"):
        target_apt["source"] = sanitize_public_source(target_apt["source"])
    if target_apt.get("fetched_at"):
        target_apt["fetched_at"] = coarsen_public_timestamp(target_apt["fetched_at"])

    conf_summary = price_intel.get_confirmation_summary(canon_icao)
    apply_confirmation_fields_to_airport(target_apt, conf_summary)
    target_list[matched_idx] = target_apt
    if is_private_match:
        _private_ident_index = _rebuild_private_ident_index(target_list)
    else:
        _catalog_ident_index = _rebuild_ident_index(target_list)
        _summary_dirty = True
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            schedule_summary_rebuild(directory=directory, force_catalog_reload=False, debounce_seconds=1.0)
    _catalog_generation += 1
    return target_list[matched_idx]


def apply_fbo_directory_update_to_catalog(
    icao: str,
    directory: str = DATA_DIR,
) -> Optional[Dict[str, Any]]:
    """
    Re-merge FBO directory brand, fuel programs, public contacts, and known_fbos
    onto the matching catalog airport (public or private) in memory and schedule a
    1.0s debounced summary rebuild so approving an FBO suggestion or editing FBO
    programs updates the live catalog immediately.
    """
    global _catalog_ident_index, _private_ident_index, _catalog_generation, _summary_dirty
    clean_icao = (icao or "").upper().strip()
    if not clean_icao:
        return None
    catalog = load_catalog(directory=directory, force_reload=False)
    if not catalog:
        return None

    lookup_codes = {clean_icao}
    if clean_icao.startswith("K") and len(clean_icao) == 4 and clean_icao[1:].isalpha():
        lookup_codes.add(clean_icao[1:])
    elif len(clean_icao) == 3 and clean_icao.isalpha():
        lookup_codes.add("K" + clean_icao)

    airports = catalog.get("airports", [])
    matched_idx = None
    is_private_match = False
    for idx, apt in enumerate(airports):
        if (apt.get("icao") or "").upper() in lookup_codes or (apt.get("faa") or "").upper() in lookup_codes:
            matched_idx = idx
            break

    target_list = airports
    if matched_idx is None:
        priv_catalog = load_private_catalog(directory=directory, force_reload=False)
        priv_airports = priv_catalog.get("airports", []) if isinstance(priv_catalog, dict) else []
        for idx, apt in enumerate(priv_airports):
            if (
                (apt.get("icao") or "").upper() in lookup_codes
                or (apt.get("faa") or "").upper() in lookup_codes
                or (apt.get("raw_ident") or "").upper() in lookup_codes
            ):
                matched_idx = idx
                target_list = priv_airports
                is_private_match = True
                break
    if matched_idx is None:
        return None

    canon_icao = (target_list[matched_idx].get("icao") or clean_icao).upper()
    base_apt = dict(target_list[matched_idx])
    apt_country = (base_apt.get("country") or "US").upper().strip() or "US"
    use_airnav = (airnav is not _INITIAL_AIRNAV) or _db_matches_dir(airnav, directory)
    use_reports = (pilot_reports is not _INITIAL_PILOT_REPORTS) or _db_matches_dir(pilot_reports, directory)
    cached_airnav = airnav.get_from_cache(canon_icao, allow_expired=True) if use_airnav else None
    reports = pilot_reports.get_active_reports_for_icao(canon_icao) if use_reports else []

    apt_contacts: Dict[str, Dict[str, Any]] = {}
    if _should_use_fbo_directory(directory):
        try:
            apt_contacts = fbo_directory.get_public_contacts_for_icao(canon_icao) or {}
        except Exception:
            apt_contacts = {}
    fbo_dir_entries = _load_fbo_dir_entries_for_icao(
        canon_icao,
        faa=str(base_apt.get("faa") or ""),
        country=apt_country,
        directory=directory,
    )

    ca_rec = None
    if apt_country == "CA":
        ca_store = _resolve_ca_fuel_store(directory)
        ca_rec = ca_store.get_record(canon_icao) if ca_store is not None else None
        base_apt["fbos"] = []
        base_apt["best_price"] = None
        base_apt["primary_fuel"] = None
        base_apt["fuels_available"] = []
        updated_apt = _apply_canadian_fuel_precedence(
            apt=base_apt,
            icao=canon_icao,
            cached_fuel=cached_airnav,
            ca_rec=ca_rec,
            active_reps=reports,
            directory=directory,
            apt_contacts=apt_contacts,
        )
        updated_apt = sanitize_public_airport_dict(
            updated_apt,
            icao=canon_icao,
            directory=directory,
            contacts_by_key=apt_contacts,
        )
    else:
        if cached_airnav and cached_airnav.get("fbos"):
            for k in (
                "fbos",
                "best_price",
                "primary_fuel",
                "fuels_available",
                "last_updated",
                "fetched_at",
                "source",
                "no_fuel_reported",
            ):
                if k in cached_airnav and cached_airnav[k] is not None:
                    base_apt[k] = cached_airnav[k]
        elif base_apt.get("fbos"):
            # Refresh in-place fixture FBOs so removed directory programs don't stick
            cleaned_fbos = []
            for fbo in base_apt["fbos"]:
                if isinstance(fbo, dict):
                    fc = dict(fbo)
                    if not fc.get("pilot_reported"):
                        fc.pop("programs", None)
                    cleaned_fbos.append(fc)
            base_apt["fbos"] = cleaned_fbos
        updated_apt = sanitize_public_airport_dict(
            base_apt,
            icao=canon_icao,
            directory=directory,
            contacts_by_key=apt_contacts,
        )
        if reports:
            updated_apt = merge_pilot_reports_into_airport(updated_apt, reports)

    merged_known = _merge_known_fbos(
        updated_apt,
        canon_icao,
        cached_fuel=cached_airnav,
        fbo_dir_entries=fbo_dir_entries,
        ca_known_fbos=ca_rec.get("known_fbos") if isinstance(ca_rec, dict) else None,
    )
    if merged_known:
        updated_apt["known_fbos"] = merged_known
        if apt_country == "CA" and not updated_apt.get("fbos") and updated_apt.get("best_price") is None:
            updated_apt["no_fuel_reported"] = False
    else:
        updated_apt.pop("known_fbos", None)

    if is_private_match:
        updated_apt["is_private"] = True
        updated_apt["facility_type"] = "private"
    for fbo in updated_apt.get("fbos") or []:
        if isinstance(fbo, dict):
            for key in [k for k in fbo.keys() if str(k).lower() == "email"]:
                fbo.pop(key, None)
    if updated_apt.get("source"):
        updated_apt["source"] = sanitize_public_source(updated_apt["source"])
    if updated_apt.get("fetched_at"):
        updated_apt["fetched_at"] = coarsen_public_timestamp(updated_apt["fetched_at"])

    conf_summary = price_intel.get_confirmation_summary(canon_icao)
    apply_confirmation_fields_to_airport(updated_apt, conf_summary)
    target_list[matched_idx] = updated_apt
    if is_private_match:
        _private_ident_index = _rebuild_private_ident_index(target_list)
    else:
        _catalog_ident_index = _rebuild_ident_index(target_list)
        _summary_dirty = True
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            schedule_summary_rebuild(directory=directory, force_catalog_reload=False, debounce_seconds=1.0)
    _catalog_generation += 1
    return updated_apt
