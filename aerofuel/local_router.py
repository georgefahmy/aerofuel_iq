#!/usr/bin/env python3
"""
local_router.py
100% self-hosted multi-stop aviation fuel & tankering route optimizer (local_v2).
Computes optimal total-trip-cost tankering plans, direct-vs-stop comparisons,
corridor geometry, and clickable alternate fuel stops purely from local catalog
and cached fuel data with zero upstream AirNav calls.
"""

from __future__ import annotations

from collections import OrderedDict
import copy
import math
import os
import re
import statistics
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

try:
    from .customs_aoe import (
        compact_customs_badge,
        get_customs_aoe,
        is_valid_border_aoe,
        load_customs_aoe_map,
    )
    from .faa_sua import (
        filter_suas_for_flight,
        find_intersecting_suas,
        format_sua_altitude_label,
        load_sua_data,
        route_leg_around_suas,
    )
    from .terrain import (
        load_terrain_grid,
        route_leg_around_terrain_and_suas,
    )
except ImportError:
    from customs_aoe import (
        compact_customs_badge,
        get_customs_aoe,
        is_valid_border_aoe,
        load_customs_aoe_map,
    )
    from faa_sua import (
        filter_suas_for_flight,
        find_intersecting_suas,
        format_sua_altitude_label,
        load_sua_data,
        route_leg_around_suas,
    )
    from terrain import (
        load_terrain_grid,
        route_leg_around_terrain_and_suas,
    )

PISTON_FUELS = ("100LL", "94UL", "100UL", "100R", "Mogas")
_EARTH_RADIUS_NM = 3440.065
_CARDINALS = (
    "N", "NNE", "NE", "ENE",
    "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW",
    "W", "WNW", "NW", "NNW",
)
_PAVED_SURFACES = frozenset({
    "asphalt",
    "concrete",
    "asphalt/concrete",
    "concrete/asphalt",
    "paved",
    "treated",
    "oil/chip",
})
_MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_QUOTE_DM_RE = re.compile(r"^(\d{1,2})[-/\s]([A-Za-z]{3})(?:[-/\s](\d{2,4}))?$")
_QUOTE_MD_RE = re.compile(r"^([A-Za-z]{3})[-/\s](\d{1,2})(?:,?\s*(\d{2,4}))?$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_OVERRIDE_ICAO_RE = re.compile(r"^[A-Z0-9]{3,5}$")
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
_CANONICAL_PROGRAM_SET = frozenset(CANONICAL_FUEL_PROGRAMS)
_MAX_AIRPORT_DISCOUNTS = 25
MAX_VIA_WAYPOINTS = 8
_VIA_HTML_TAG_RE = re.compile(r"<[^>]*>")
_VIA_CTRL_RE = re.compile(r"[\x00-\x1f\x7f<>]+")


def normalize_via_waypoints(raw_waypoints: Any) -> List[Dict[str, Any]]:
    """
    Validate and normalize up to 8 custom via-waypoints for shaped corridor routing.
    Each valid waypoint requires finite lat in [-90, 90] and lon in [-180, 180],
    with optional sanitized label (<= 24 chars, default icao or WPT1/WPT2/...),
    optional 3-5 char alphanumeric uppercase icao, and kind ('airport' or 'custom').
    Invalid entries are skipped cleanly.
    """
    if raw_waypoints is None or isinstance(raw_waypoints, (str, bytes, dict)):
        return []
    if not isinstance(raw_waypoints, Sequence):
        return []

    out: List[Dict[str, Any]] = []
    for item in raw_waypoints:
        if len(out) >= MAX_VIA_WAYPOINTS:
            break
        if not isinstance(item, dict):
            continue
        raw_lat = item.get("lat")
        raw_lon = item.get("lon")
        if raw_lat is None or raw_lon is None or isinstance(raw_lat, bool) or isinstance(raw_lon, bool):
            continue
        try:
            f_lat = float(raw_lat)
            f_lon = float(raw_lon)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(f_lat) and math.isfinite(f_lon)):
            continue
        if not (-90.0 <= f_lat <= 90.0 and -180.0 <= f_lon <= 180.0):
            continue

        clean_icao: Optional[str] = None
        raw_icao = item.get("icao")
        if isinstance(raw_icao, str) and raw_icao.strip():
            cand_icao = raw_icao.strip().upper()
            if _OVERRIDE_ICAO_RE.match(cand_icao):
                clean_icao = cand_icao

        clean_label = ""
        raw_label = item.get("label")
        if raw_label is not None and not isinstance(raw_label, (dict, list, bool)):
            lbl = str(raw_label)
            prev = None
            while prev != lbl:
                prev = lbl
                lbl = _VIA_HTML_TAG_RE.sub("", lbl)
            lbl = _VIA_CTRL_RE.sub(" ", lbl)
            lbl = re.sub(r"\s+", " ", lbl).strip()
            clean_label = lbl[:24]

        final_label = clean_label or clean_icao or f"WPT{len(out) + 1}"
        out.append({
            "lat": round(f_lat, 5),
            "lon": round(f_lon, 5),
            "label": final_label,
            "icao": clean_icao,
            "kind": "airport" if clean_icao else "custom",
        })
    return out

# Cached spatial + static runway index keyed by lightweight catalog fingerprint.
# Fuel prices & freshness are always read live from each airport dict so in-place
# cache updates are reflected immediately without rebuilding geometry.
_SPATIAL_CACHE_LOCK = threading.Lock()
_SPATIAL_CACHE_KEY: Optional[Tuple[Any, ...]] = None
_SPATIAL_CACHE_ITEMS: List[Tuple[Any, ...]] = []

# Thread-safe bounded short-TTL LRU response cache for compute_local_route().
_DEFAULT_ROUTE_CACHE_MAX = 256
_DEFAULT_ROUTE_CACHE_TTL_SECONDS = 300.0
_ROUTE_CACHE_LOCK = threading.Lock()
_ROUTE_CACHE: "OrderedDict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]]" = OrderedDict()


def _get_route_cache_max() -> int:
    raw = os.environ.get("AEROFUEL_ROUTE_CACHE_MAX")
    if raw is not None and str(raw).strip() != "":
        try:
            return max(0, int(str(raw).strip()))
        except (TypeError, ValueError):
            pass
    return _DEFAULT_ROUTE_CACHE_MAX


def _get_route_cache_ttl_seconds() -> float:
    raw = os.environ.get("AEROFUEL_ROUTE_CACHE_TTL_SECONDS")
    if raw is not None and str(raw).strip() != "":
        try:
            return max(0.0, float(str(raw).strip()))
        except (TypeError, ValueError):
            pass
    return _DEFAULT_ROUTE_CACHE_TTL_SECONDS


def clear_route_plan_cache() -> None:
    """Clear the bounded LRU route plan response cache (e.g. for tests)."""
    with _ROUTE_CACHE_LOCK:
        _ROUTE_CACHE.clear()


def _airport_route_fingerprint(apt: Any) -> Tuple[Any, ...]:
    """Build a compact value fingerprint for a single airport dict."""
    if not isinstance(apt, dict):
        return ()
    fbo_sig = []
    for fbo in apt.get("fbos") or ():
        if not isinstance(fbo, dict):
            continue
        fuels_sig = []
        fuels_dict = fbo.get("fuels")
        if isinstance(fuels_dict, dict):
            for fkey, fobj in sorted(fuels_dict.items()):
                if isinstance(fobj, dict):
                    fuels_sig.append((
                        fkey,
                        fobj.get("type"),
                        fobj.get("service"),
                        fobj.get("price"),
                        fobj.get("reported_at"),
                        bool(fobj.get("pilot_reported")),
                    ))
        fbo_sig.append((
            fbo.get("name"),
            fbo.get("quote_date"),
            bool(fbo.get("pilot_reported")),
            tuple(fuels_sig),
        ))
    runways_sig = tuple(
        (r.get("length"), r.get("surface"), bool(r.get("lighted")))
        for r in (apt.get("runways") or ())
        if isinstance(r, dict)
    )
    aoe_raw = apt.get("customs_aoe")
    aoe_sig = (
        (
            aoe_raw.get("agency"),
            aoe_raw.get("label") or aoe_raw.get("aoe_label"),
            bool(aoe_raw.get("canpass_only")),
            bool(aoe_raw.get("seaplane_only")),
            bool(aoe_raw.get("user_fee")),
        )
        if isinstance(aoe_raw, dict)
        else None
    )
    return (
        (apt.get("icao") or "").upper().strip(),
        (apt.get("country") or "US").upper().strip(),
        apt.get("lat"),
        apt.get("lon"),
        apt.get("best_price"),
        apt.get("primary_fuel"),
        apt.get("last_updated"),
        apt.get("fetched_at"),
        apt.get("last_confirmed_at"),
        apt.get("confirm_count"),
        bool(apt.get("no_fuel_reported")),
        bool(apt.get("faa_reports_fuel")),
        bool(apt.get("is_private")),
        apt.get("facility_type"),
        apt.get("runway_length_ft"),
        runways_sig,
        tuple(fbo_sig),
        aoe_sig,
    )


def _get_core_catalog_generation() -> int:
    core_mod = sys.modules.get("aerofuel.core") or sys.modules.get("core")
    if core_mod is not None:
        getter = getattr(core_mod, "get_catalog_generation", None)
        if callable(getter):
            try:
                return int(getter())
            except Exception:
                return 0
    return 0


def _catalog_route_fingerprint(catalog_airports: List[Dict[str, Any]]) -> Tuple[Any, ...]:
    """Compute a lightweight catalog fingerprint so route cache invalidates when catalog updates."""
    n = len(catalog_airports)
    if n == 0:
        return (0, _get_core_catalog_generation())
    if n <= 500:
        return (
            n,
            _get_core_catalog_generation(),
            tuple(_airport_route_fingerprint(a) for a in catalog_airports),
        )

    first_icao = (catalog_airports[0].get("icao") or "") if isinstance(catalog_airports[0], dict) else ""
    mid_icao = (catalog_airports[n // 2].get("icao") or "") if isinstance(catalog_airports[n // 2], dict) else ""
    last_icao = (catalog_airports[-1].get("icao") or "") if isinstance(catalog_airports[-1], dict) else ""

    max_updated = ""
    max_fetched = ""
    max_confirmed = ""
    priced_count = 0
    price_sum = 0.0
    confirm_sum = 0
    pilot_rep_sum = 0

    for apt in catalog_airports:
        if not isinstance(apt, dict):
            continue
        bp = apt.get("best_price")
        if bp is not None:
            try:
                price_sum += float(bp)
                priced_count += 1
            except (TypeError, ValueError):
                pass
        lu = apt.get("last_updated")
        if isinstance(lu, str) and lu > max_updated:
            max_updated = lu
        fa = apt.get("fetched_at")
        if isinstance(fa, str) and fa > max_fetched:
            max_fetched = fa
        lc = apt.get("last_confirmed_at")
        if isinstance(lc, str) and lc > max_confirmed:
            max_confirmed = lc
        cc = apt.get("confirm_count")
        if cc:
            try:
                confirm_sum += int(cc)
            except (TypeError, ValueError):
                pass
        pr = apt.get("pilot_report_count")
        if pr:
            try:
                pilot_rep_sum += int(pr)
            except (TypeError, ValueError):
                pass

    return (
        id(catalog_airports),
        n,
        _get_core_catalog_generation(),
        first_icao,
        mid_icao,
        last_icao,
        max_updated,
        max_fetched,
        max_confirmed,
        priced_count,
        round(price_sum, 2),
        confirm_sum,
        pilot_rep_sum,
    )


def _latlon_to_ecef(lat_deg: float, lon_deg: float) -> Tuple[float, float, float]:
    lat_r = math.radians(lat_deg)
    lon_r = math.radians(lon_deg)
    cos_lat = math.cos(lat_r)
    return (
        cos_lat * math.cos(lon_r),
        cos_lat * math.sin(lon_r),
        math.sin(lat_r),
    )


def _ecef_to_latlon(x: float, y: float, z: float) -> Tuple[float, float]:
    norm = math.sqrt(x * x + y * y + z * z)
    if norm <= 0.0:
        return 0.0, 0.0
    lat = math.degrees(math.asin(max(-1.0, min(1.0, z / norm))))
    lon = math.degrees(math.atan2(y, x))
    return round(lat, 4), round(lon, 4)


def _vec_dist_nm(x1: float, y1: float, z1: float, x2: float, y2: float, z2: float) -> float:
    """Exact great-circle distance in NM via unit-sphere chord length (fast & stable at small angles)."""
    dx = x1 - x2
    dy = y1 - y2
    dz = z1 - z2
    half_chord = 0.5 * math.sqrt(dx * dx + dy * dy + dz * dz)
    if half_chord >= 1.0:
        return math.pi * _EARTH_RADIUS_NM
    return 2.0 * _EARTH_RADIUS_NM * math.asin(half_chord)


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles."""
    x1, y1, z1 = _latlon_to_ecef(lat1, lon1)
    x2, y2, z2 = _latlon_to_ecef(lat2, lon2)
    return _vec_dist_nm(x1, y1, z1, x2, y2, z2)


def _initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    """Initial true bearing in whole degrees [0, 359]."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_lam = math.radians(lon2 - lon1)
    y = math.sin(d_lam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lam)
    bearing = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    return int(round(bearing)) % 360


def _cardinal_dir(deg: int) -> str:
    idx = int((deg + 11.25) // 22.5) % 16
    return _CARDINALS[idx]


def _normalize_max_leg_hours(raw: Any) -> Optional[float]:
    """Normalize optional airborne max leg endurance in hours (0.5..24.0, 2 dec) or None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return round(max(0.5, min(val, 24.0)), 2)


def _normalize_cruise_alt_ft(raw: Any) -> Optional[int]:
    """Normalize optional cruise altitude in feet (1000..45000) or None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return int(round(max(1000.0, min(val, 45000.0))))


def _normalize_max_ceiling_ft(raw: Any) -> Optional[int]:
    """Normalize optional aircraft max service ceiling in feet (2000..45000) or None."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0.0:
        return None
    return int(round(max(2000.0, min(val, 45000.0))))


def _normalize_terrain_buffer_ft(raw: Any) -> int:
    """Normalize terrain clearance buffer in feet (500..4000, default 1000)."""
    if raw is None or isinstance(raw, bool):
        return 1000
    if isinstance(raw, str) and not raw.strip():
        return 1000
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 1000
    if not math.isfinite(val) or val <= 0.0:
        return 1000
    return int(round(max(500.0, min(val, 4000.0))))


def _normalize_country(apt: Optional[Dict[str, Any]]) -> str:
    """Normalize airport ISO country code (defaulting to 'US')."""
    if isinstance(apt, dict):
        raw = str(apt.get("country") or "").strip().upper()
        if raw:
            return raw
    return "US"


def _customs_aoe_fingerprint(customs_aoe_map: Optional[Dict[str, Dict[str, Any]]]) -> Tuple[Any, ...]:
    """Compact cache-key fingerprint for customs AOE records (auto-loaded or injected)."""
    src_tag = "auto" if customs_aoe_map is None else "custom"
    mapping = load_customs_aoe_map() if customs_aoe_map is None else customs_aoe_map
    if not mapping:
        return (src_tag, 0)
    sig = tuple(
        (
            k,
            v.get("country"),
            v.get("label") or v.get("aoe_label"),
            bool(v.get("canpass_only")),
            bool(v.get("seaplane_only")),
            bool(v.get("user_fee")),
        )
        for k, v in sorted(mapping.items())
        if isinstance(v, dict)
    )
    return (src_tag, len(sig), hash(sig))


def _resolve_apt_customs_aoe(
    apt: Dict[str, Any],
    aoe_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve an airport's customs AOE record from inline `apt['customs_aoe']` or `aoe_map`."""
    if not isinstance(apt, dict):
        return None
    apt_country = _normalize_country(apt)

    inline = apt.get("customs_aoe")
    if isinstance(inline, dict) and (inline.get("label") or inline.get("aoe_label") or inline.get("agency")):
        rec_country = (
            inline.get("country")
            or ("CA" if (inline.get("agency") or "").upper() == "CBSA" else "US")
        ).upper().strip()
        if rec_country == apt_country:
            return inline

    if not aoe_map:
        return None
    for fk in ("icao", "faa", "raw_ident"):
        code = (apt.get(fk) or "").upper().strip()
        if not code:
            continue
        cand = get_customs_aoe(code, aoe_map=aoe_map)
        if cand is not None:
            rec_country = (
                cand.get("country")
                or ("CA" if (cand.get("agency") or "").upper() == "CBSA" else "US")
            ).upper().strip()
            if rec_country == apt_country:
                return cand
    return None


def _is_apt_qualifying_aoe(
    apt: Dict[str, Any],
    target_country: str,
    has_canpass: bool,
    aoe_map: Optional[Dict[str, Dict[str, Any]]] = None,
    allow_seaplane: bool = False,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """Return `(qualifies, aoe_rec)` for clearing customs at `apt` upon entering `target_country`."""
    if not isinstance(apt, dict):
        return False, None
    apt_country = _normalize_country(apt)
    if target_country and apt_country != target_country.upper().strip():
        return False, None
    rec = _resolve_apt_customs_aoe(apt, aoe_map=aoe_map)
    if rec is None:
        return False, None
    if rec.get("seaplane_only") and not allow_seaplane:
        return False, rec
    if rec.get("canpass_only") and not has_canpass:
        return False, rec
    return True, rec


def _normalize_price_overrides(raw: Optional[Dict[str, Any]]) -> Dict[str, float]:
    """Normalize optional What-If price_overrides map (3-5 char code -> float 0.50..30.00, max 15)."""
    if not isinstance(raw, dict) or not raw:
        return {}
    out: Dict[str, float] = {}
    for raw_k, raw_v in raw.items():
        if len(out) >= 15:
            break
        if not isinstance(raw_k, str):
            continue
        code = raw_k.strip().upper()
        if not _OVERRIDE_ICAO_RE.match(code):
            continue
        if raw_v is None or isinstance(raw_v, bool):
            continue
        try:
            val = float(raw_v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val) or val <= 0.0:
            continue
        out[code] = round(max(0.50, min(val, 30.00)), 2)
    return out


def _match_override_price(apt: Dict[str, Any], eff_overrides: Dict[str, float]) -> Optional[float]:
    """Return simulated override price if airport ICAO or FAA ident matches eff_overrides."""
    if not eff_overrides or not isinstance(apt, dict):
        return None
    icao = (apt.get("icao") or "").upper().strip()
    if icao and icao in eff_overrides:
        return eff_overrides[icao]
    faa = (apt.get("faa") or "").upper().strip()
    if faa and faa in eff_overrides:
        return eff_overrides[faa]
    return None


def _canonical_program_key(raw: Any) -> Optional[str]:
    """Map a raw fuel program key or brand label to a canonical program key (or None)."""
    if raw is None or isinstance(raw, (bool, dict, list)):
        return None
    s = str(raw).strip().lower()
    if not s or s in ("independent", "none", "n/a", "other", "unbranded"):
        return None
    compact = re.sub(r"[^a-z0-9]+", "", s)
    if compact in _CANONICAL_PROGRAM_SET:
        return compact
    if "avfuel" in compact:
        return "avfuel"
    if "titan" in compact:
        return "titan"
    if "phillips" in compact or compact == "p66":
        return "phillips66"
    if "worldfuel" in compact or "ascent" in compact:
        return "worldfuel"
    if compact in ("aeg", "aegfuels", "aegfuel") or "aegfuel" in compact or re.search(r"\baeg\b", s):
        return "aeg"
    if "shell" in compact:
        return "shell"
    if compact in ("caa", "caapreferred") or re.search(r"\bcaa\b", s) or "corporateaircraftassociation" in compact:
        return "caa"
    return None


def _derive_fbo_programs(fbo: Any) -> List[str]:
    """Derive deduplicated canonical program keys from fbo['programs'] and fbo['brand']."""
    if not isinstance(fbo, dict):
        return []
    found: Set[str] = set()

    raw_programs = fbo.get("programs")
    tokens: List[Any] = []
    if isinstance(raw_programs, str):
        stripped = raw_programs.strip()
        if stripped.startswith("["):
            try:
                import json as _json
                parsed = _json.loads(stripped)
                if isinstance(parsed, list):
                    tokens.extend(parsed)
                else:
                    tokens.append(stripped)
            except Exception:
                tokens.extend(re.split(r"[,;]+", stripped))
        elif stripped:
            tokens.extend(re.split(r"[,;]+", stripped))
    elif isinstance(raw_programs, (list, tuple, set)):
        tokens.extend(raw_programs)

    raw_brand = fbo.get("brand")
    if isinstance(raw_brand, str) and raw_brand.strip():
        tokens.append(raw_brand)
        if any(sep in raw_brand for sep in (",", "/", ";", "|")):
            tokens.extend(re.split(r"[,/;|]+", raw_brand))

    for tok in tokens:
        canon = _canonical_program_key(tok)
        if canon:
            found.add(canon)

    return [p for p in CANONICAL_FUEL_PROGRAMS if p in found]


def _normalize_discount_rule(raw: Any) -> Optional[Dict[str, Any]]:
    """
    Normalize a manual fuel discount rule to {'type': 'flat' | 'pct', 'value': float} or None.
    - flat: 0.01..5.00 US$/gal (2 decimals)
    - pct: 0.5..50.0 % (1 decimal)
    - bare positive number -> {'type': 'flat', 'value': round(v, 2)}
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        fval = float(raw)
        if not math.isfinite(fval) or fval <= 0.0:
            return None
        rounded = round(fval, 2)
        if rounded < 0.01:
            return None
        return {"type": "flat", "value": min(rounded, 5.00)}
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            fval = float(s)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fval) or fval <= 0.0:
            return None
        rounded = round(fval, 2)
        if rounded < 0.01:
            return None
        return {"type": "flat", "value": min(rounded, 5.00)}
    if not isinstance(raw, dict):
        return None

    raw_type = str(raw.get("type") or "flat").strip().lower()
    if raw_type in ("flat", "usd", "dollar", "dollars", "$/gal"):
        norm_type = "flat"
    elif raw_type in ("pct", "percent", "percentage", "%"):
        norm_type = "pct"
    else:
        return None

    raw_val = raw.get("value")
    if raw_val is None or isinstance(raw_val, bool):
        return None
    if isinstance(raw_val, str) and not raw_val.strip():
        return None
    try:
        fval = float(raw_val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fval) or fval <= 0.0:
        return None

    raw_ft = raw.get("fuel_type") if "fuel_type" in raw else raw.get("fuelType")
    norm_ft = "all"
    if raw_ft is not None and str(raw_ft).strip():
        cand_ft = _normalize_fuel_filter(str(raw_ft))
        if cand_ft:
            norm_ft = cand_ft

    if norm_type == "flat":
        rounded = round(fval, 2)
        if rounded < 0.01:
            return None
        rule_out: Dict[str, Any] = {"type": "flat", "value": min(rounded, 5.00)}
        if norm_ft != "all":
            rule_out["fuel_type"] = norm_ft
        return rule_out

    rounded_pct = round(fval, 1)
    if rounded_pct < 0.5:
        return None
    rule_out = {"type": "pct", "value": min(rounded_pct, 50.0)}
    if norm_ft != "all":
        rule_out["fuel_type"] = norm_ft
    return rule_out


def _discount_rule_matches_fuel(rule: Optional[Dict[str, Any]], fuel_grade: str) -> bool:
    """Return True when a discount rule's optional fuel_type applies to fuel_grade."""
    if not isinstance(rule, dict):
        return False
    rule_ft = str(rule.get("fuel_type") or "all").strip()
    if not rule_ft or rule_ft.lower() == "all":
        return True
    grade = str(fuel_grade or "").strip()
    if not grade:
        return False
    return grade.lower() == rule_ft.lower()


def _normalize_program_discounts(raw: Any) -> Dict[str, Dict[str, Any]]:
    """Normalize optional program_discounts map (canonical fuel program keys only)."""
    if not isinstance(raw, dict) or not raw:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for raw_k, raw_v in raw.items():
        canon = _canonical_program_key(raw_k)
        if not canon:
            continue
        rule = _normalize_discount_rule(raw_v)
        if rule is not None:
            out[canon] = rule
    return out


def _normalize_airport_discounts(raw: Any) -> Dict[str, Dict[str, Any]]:
    """Normalize optional airport_discounts map (3-5 char uppercase alphanumeric codes, max 25)."""
    if not isinstance(raw, dict) or not raw:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for raw_k, raw_v in raw.items():
        if len(out) >= _MAX_AIRPORT_DISCOUNTS:
            break
        if not isinstance(raw_k, str):
            continue
        code = raw_k.strip().upper()
        if not _OVERRIDE_ICAO_RE.match(code):
            continue
        rule = _normalize_discount_rule(raw_v)
        if rule is not None:
            out[code] = rule
    return out


def _apply_discount_rule(retail_price: float, rule: Dict[str, Any]) -> Tuple[float, float]:
    """
    Apply a normalized discount rule to a retail price.
    Returns (net_price, savings_per_gal).
    """
    retail = round(float(retail_price), 2)
    if not isinstance(rule, dict) or retail <= 0.0:
        return retail, 0.0
    rtype = rule.get("type")
    try:
        val = float(rule.get("value") or 0.0)
    except (TypeError, ValueError):
        return retail, 0.0
    if not math.isfinite(val) or val <= 0.0:
        return retail, 0.0

    if rtype == "pct":
        net = max(0.50, round(retail * (1.0 - val / 100.0), 2))
    else:
        net = max(0.50, round(retail - val, 2))
    savings = round(max(0.0, retail - net), 2)
    return net, savings


def _format_discount_label(rule: Dict[str, Any], scope_label: str) -> str:
    """Format a compact display label like '-$0.35 Airport' or '-3% Phillips 66'."""
    val = float(rule.get("value") or 0.0)
    if rule.get("type") == "pct":
        pct_str = f"{val:.1f}".rstrip("0").rstrip(".")
        return f"-{pct_str}% {scope_label}"
    return f"-${val:.2f} {scope_label}"


def _match_airport_discount(
    apt: Dict[str, Any],
    eff_airport_discounts: Optional[Dict[str, Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    """Return matching per-airport discount rule by ICAO or FAA ident (or None)."""
    if not eff_airport_discounts or not isinstance(apt, dict):
        return None
    icao = (apt.get("icao") or "").upper().strip()
    if icao and icao in eff_airport_discounts:
        return eff_airport_discounts[icao]
    faa = (apt.get("faa") or "").upper().strip()
    if faa and faa in eff_airport_discounts:
        return eff_airport_discounts[faa]
    return None


def _apply_price_override_copy(
    apt: Dict[str, Any],
    ov_price: float,
    req_fuel: str,
    req_service: str,
    now_ts: float,
) -> Dict[str, Any]:
    """Return a non-mutating shallow copy of apt with a synthetic What-If fuel quote."""
    copied = dict(apt)
    target_fuel = "100LL" if req_fuel == "all" else req_fuel
    today_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    today_date = today_iso[:10]
    if req_service == "Self-Serve":
        services: Tuple[str, ...] = ("Self-Serve",)
    elif req_service == "Full-Serve":
        services = ("Full-Serve",)
    else:
        services = ("Self-Serve", "Full-Serve")
    synth_fuels: Dict[str, Dict[str, Any]] = {}
    for svc in services:
        suffix = "SS" if svc == "Self-Serve" else "FS"
        synth_fuels[f"{target_fuel}_{suffix}"] = {
            "type": target_fuel,
            "service": svc,
            "price": ov_price,
            "label": f"{target_fuel} ({svc})",
            "reported_at": today_iso,
        }
    copied["fbos"] = [
        {
            "name": "What-If Simulated Price",
            "quote_date": today_date,
            "fuels": synth_fuels,
        }
    ]
    copied["best_price"] = ov_price
    copied["primary_fuel"] = target_fuel
    copied["no_fuel_reported"] = False
    copied["last_updated"] = "Today"
    copied["fetched_at"] = today_iso
    copied["price_simulated"] = True
    copied["source"] = "What-If Simulation"
    return copied


def _terrain_grid_fingerprint(terrain_grid: Optional[Any]) -> Tuple[Any, ...]:
    """Build a compact cache key fingerprint for the terrain grid (auto-loaded or injected)."""
    if terrain_grid is None:
        g = load_terrain_grid()
        if g is None:
            return ("auto", None)
        return ("auto", g.fingerprint())
    fp_fn = getattr(terrain_grid, "fingerprint", None)
    if callable(fp_fn):
        return ("custom", fp_fn())
    return ("custom", id(terrain_grid))


def _estimate_terrain_crossing_detour_nm(peak_ft: int, max_allowed_ft: int) -> float:
    """Smooth Stage-1 detour penalty estimate (NM) for a graph edge crossing high terrain."""
    excess = max(0.0, float(peak_ft) - float(max_allowed_ft))
    return max(12.0, min(75.0, 12.0 + (excess / 500.0) * 6.0))


def _sua_airspaces_fingerprint(sua_airspaces: Optional[List[Dict[str, Any]]]) -> Tuple[Any, ...]:
    """Build a compact cache key fingerprint for SUA polygons (auto-loaded or injected)."""
    if sua_airspaces is None:
        data = load_sua_data() or {}
        return (
            "auto",
            data.get("effective_date"),
            data.get("fetched_at"),
            int(data.get("count") or len(data.get("airspaces") or ())),
        )
    sigs: List[Tuple[Any, ...]] = []
    for s in sua_airspaces:
        if not isinstance(s, dict):
            continue
        rings = s.get("rings") or ()
        first_pt = tuple(rings[0][0]) if (rings and rings[0]) else ()
        sigs.append((
            s.get("name"),
            s.get("type_code"),
            s.get("lower_ft"),
            s.get("upper_ft"),
            bool(s.get("lower_is_agl", False)),
            tuple(s.get("bbox") or ()),
            len(rings),
            first_pt,
        ))
    return ("custom", len(sigs), tuple(sigs))


def _sua_bbox_tuple(sua: Dict[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    bb = sua.get("bbox")
    if isinstance(bb, (list, tuple)) and len(bb) == 4:
        try:
            return float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
        except (TypeError, ValueError):
            pass
    min_lat = float("inf")
    min_lon = float("inf")
    max_lat = float("-inf")
    max_lon = float("-inf")
    found = False
    for ring in sua.get("rings") or ():
        for pt in ring:
            if len(pt) < 2:
                continue
            la, lo = float(pt[0]), float(pt[1])
            if la < min_lat:
                min_lat = la
            if la > max_lat:
                max_lat = la
            if lo < min_lon:
                min_lon = lo
            if lo > max_lon:
                max_lon = lo
            found = True
    return (min_lat, min_lon, max_lat, max_lon) if found else None


def _estimate_sua_crossing_detour_nm(hits: Sequence[Dict[str, Any]], cos_mid: float) -> float:
    """Fast Stage-1 detour penalty estimate (NM) for a graph edge crossing active SUAs."""
    est = 0.0
    for s in hits:
        bb = _sua_bbox_tuple(s)
        if bb is None:
            est += 8.0
            continue
        lat_nm = max(2.0, (bb[2] - bb[0]) * 60.0)
        lon_nm = max(2.0, (bb[3] - bb[1]) * 60.0 * cos_mid)
        est += min(lat_nm, lon_nm) * 0.45 + 4.0
    return max(6.0, min(90.0, est))


def _format_flight_time_label(hours: float) -> str:
    """Format airborne duration in hours as e.g. '2h 48m' or '42m'."""
    total_min = max(0, int(round(float(hours) * 60.0)))
    h = total_min // 60
    m = total_min % 60
    if h <= 0:
        return f"{m}m"
    if m == 0:
        return f"{h}h"
    return f"{h}h {m:02d}m"


def _is_paved_surface(surface: Any) -> bool:
    if not surface:
        return True
    s = str(surface).strip().lower()
    if not s:
        return True
    if s in _PAVED_SURFACES:
        return True
    return any(tok in s for tok in ("asph", "conc", "paved", "bit"))


def _extract_runway_summary(apt: Dict[str, Any]) -> Tuple[int, int, int, int, bool, bool]:
    """
    Return (max_any_ft, max_paved_ft, max_lighted_any_ft, max_lighted_paved_ft, has_paved, has_lighted).
    Falls back cleanly to legacy scalar `runway_length_ft` when `runways` list is absent.
    """
    rwys = apt.get("runways")
    if not rwys or not isinstance(rwys, list):
        fallback_len = 0
        try:
            fallback_len = int(float(apt.get("runway_length_ft") or 0))
        except (TypeError, ValueError):
            fallback_len = 0
        return fallback_len, fallback_len, fallback_len, fallback_len, True, True

    max_any = 0
    max_paved = 0
    max_lighted_any = 0
    max_lighted_paved = 0
    has_paved = False
    has_lighted = False

    for rwy in rwys:
        if not isinstance(rwy, dict):
            continue
        try:
            length = int(float(rwy.get("length") or 0))
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            continue
        paved = _is_paved_surface(rwy.get("surface"))
        lighted = bool(rwy.get("lighted"))

        if length > max_any:
            max_any = length
        if paved:
            has_paved = True
            if length > max_paved:
                max_paved = length
        if lighted:
            has_lighted = True
            if length > max_lighted_any:
                max_lighted_any = length
            if paved and length > max_lighted_paved:
                max_lighted_paved = length

    return max_any, max_paved, max_lighted_any, max_lighted_paved, has_paved, has_lighted


def _longest_runway_ft(apt: Dict[str, Any]) -> int:
    return _extract_runway_summary(apt)[0]


def _get_spatial_index(catalog_airports: List[Dict[str, Any]]) -> List[Tuple[Any, ...]]:
    """
    Build or reuse cached ECEF + static runway metadata index for catalog_airports.
    Item tuple:
      (apt, icao, lat, lon, x, y, z, is_public_land,
       max_any_ft, max_paved_ft, max_lighted_any_ft, max_lighted_paved_ft,
       has_paved, has_lighted)
    """
    global _SPATIAL_CACHE_KEY, _SPATIAL_CACHE_ITEMS
    n = len(catalog_airports)
    if n == 0:
        return []
    first_icao = (catalog_airports[0].get("icao") or "") if isinstance(catalog_airports[0], dict) else ""
    last_icao = (catalog_airports[-1].get("icao") or "") if isinstance(catalog_airports[-1], dict) else ""
    mid_icao = (catalog_airports[n // 2].get("icao") or "") if isinstance(catalog_airports[n // 2], dict) else ""
    key = (id(catalog_airports), n, first_icao, mid_icao, last_icao)
    with _SPATIAL_CACHE_LOCK:
        if _SPATIAL_CACHE_KEY == key and _SPATIAL_CACHE_ITEMS:
            return _SPATIAL_CACHE_ITEMS

    items: List[Tuple[Any, ...]] = []
    for apt in catalog_airports:
        if not isinstance(apt, dict):
            continue
        icao = (apt.get("icao") or "").upper().strip()
        if not icao:
            continue
        lat = apt.get("lat")
        lon = apt.get("lon")
        if lat is None or lon is None:
            continue
        try:
            f_lat = float(lat)
            f_lon = float(lon)
        except (TypeError, ValueError):
            continue
        x, y, z = _latlon_to_ecef(f_lat, f_lon)
        fac = (apt.get("facility_type") or "public").strip().lower()
        is_public_land = (
            fac not in ("military", "seaplane", "private")
            and not apt.get("is_private")
            and (apt.get("facility_use_code") or "").strip().upper() != "PR"
        )
        max_any, max_paved, max_l_any, max_l_paved, has_paved, has_lighted = _extract_runway_summary(apt)
        items.append((
            apt, icao, f_lat, f_lon, x, y, z, is_public_land,
            max_any, max_paved, max_l_any, max_l_paved, has_paved, has_lighted,
        ))

    with _SPATIAL_CACHE_LOCK:
        _SPATIAL_CACHE_KEY = key
        _SPATIAL_CACHE_ITEMS = items
        return _SPATIAL_CACHE_ITEMS


def _normalize_service_filter(service_type: str) -> str:
    s = (service_type or "any").strip().lower()
    if s in ("self", "ss", "self-serve", "self_serve"):
        return "Self-Serve"
    if s in ("full", "fs", "full-serve", "full_serve"):
        return "Full-Serve"
    return "any"


def _normalize_fuel_filter(fuel_type: str) -> str:
    f = (fuel_type or "all").strip()
    if not f or f.lower() == "all":
        return "all"
    fl = f.lower()
    mapping = {
        "100ll": "100LL",
        "94ul": "94UL",
        "ul94": "94UL",
        "100ul": "100UL",
        "g100ul": "100UL",
        "100r": "100R",
        "mogas": "Mogas",
        "jet-a": "Jet-A",
        "jeta": "Jet-A",
        "saf": "SAF",
    }
    return mapping.get(fl, f)


def _parse_iso_ts(val: Any) -> Optional[float]:
    if not val or not isinstance(val, str):
        return None
    s = val.strip()
    if not s:
        return None
    m = _ISO_DATE_RE.match(s)
    if not m:
        return None
    try:
        if "T" in s or " " in s:
            clean = s.replace("Z", "+00:00")
            dt = datetime.fromisoformat(clean)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _parse_quote_date_ts(quote_date: Any, ref_ts: float) -> Optional[float]:
    if not quote_date or not isinstance(quote_date, str):
        return None
    s = quote_date.strip()
    if not s:
        return None
    iso_ts = _parse_iso_ts(s)
    if iso_ts is not None:
        return iso_ts

    ref_dt = datetime.fromtimestamp(ref_ts, tz=timezone.utc)
    day = month = year = None

    m1 = _QUOTE_DM_RE.match(s)
    if m1:
        day = int(m1.group(1))
        month = _MONTH_MAP.get(m1.group(2).lower())
        if m1.group(3):
            y = int(m1.group(3))
            year = 2000 + y if y < 100 else y
    else:
        m2 = _QUOTE_MD_RE.match(s)
        if m2:
            month = _MONTH_MAP.get(m2.group(1).lower())
            day = int(m2.group(2))
            if m2.group(3):
                y = int(m2.group(3))
                year = 2000 + y if y < 100 else y

    if not month or not day:
        return None

    if year is None:
        year = ref_dt.year
        try:
            cand = datetime(year, month, day, tzinfo=timezone.utc)
        except ValueError:
            return None
        if cand.timestamp() > ref_ts + 7 * 86400:
            try:
                cand = datetime(year - 1, month, day, tzinfo=timezone.utc)
            except ValueError:
                return None
        return cand.timestamp()

    try:
        return datetime(year, month, day, tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _compute_price_freshness(
    apt: Dict[str, Any],
    fbo: Optional[Dict[str, Any]],
    fobj: Optional[Dict[str, Any]],
    now_ts: float,
) -> Tuple[Optional[int], str, float]:
    """
    Compute (price_age_days, price_freshness, stale_solver_penalty_per_gal).
    Uses the freshest verified timestamp among pilot report, confirmation, FBO quote_date,
    last_updated, and fetched_at.
    """
    candidates_ts: List[float] = []
    if fobj and fobj.get("reported_at"):
        ts = _parse_iso_ts(fobj.get("reported_at"))
        if ts is not None:
            candidates_ts.append(ts)
    if apt.get("last_confirmed_at"):
        ts = _parse_iso_ts(apt.get("last_confirmed_at"))
        if ts is not None:
            candidates_ts.append(ts)

    fetched_ts = _parse_iso_ts(apt.get("fetched_at"))
    updated_ts = _parse_iso_ts(apt.get("last_updated"))
    ref_ts = fetched_ts or updated_ts or now_ts

    quote_ts = _parse_quote_date_ts(fbo.get("quote_date"), ref_ts) if isinstance(fbo, dict) else None
    if quote_ts is not None:
        candidates_ts.append(quote_ts)
    elif updated_ts is not None:
        candidates_ts.append(updated_ts)
    elif fetched_ts is not None:
        candidates_ts.append(fetched_ts)

    if not candidates_ts:
        return None, "unknown", 0.0

    best_ts = max(candidates_ts)
    age_days = max(0, int((now_ts - best_ts) // 86400))
    if age_days <= 7:
        return age_days, "fresh", 0.0
    if age_days <= 30:
        return age_days, "recent", 0.0
    if age_days <= 90:
        return age_days, "aging", 0.10
    if age_days <= 180:
        return age_days, "stale", 0.25
    if age_days <= 365:
        return age_days, "stale", 0.65
    return age_days, "stale", 1.25


def _best_matching_fuel_details(
    apt: Dict[str, Any],
    fuel_type: str = "all",
    service_type: str = "any",
    now_ts: Optional[float] = None,
    program_discounts: Optional[Dict[str, Dict[str, Any]]] = None,
    airport_discounts: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Find the lowest net price at an airport matching fuel_type and service_type along with
    service, FBO name, freshness, solver staleness penalty, and optional personal discount metadata.
    Precedence (zero double-stacking):
      1. What-If price_overrides (apt['price_simulated']) -> no discount applied.
      2. Per-airport discount (airport_discounts[icao] or [faa]) -> applies to lowest matching retail price.
      3. Best matching program discount per eligible FBO -> pick FBO yielding lowest net price.
    """
    ts_now = now_ts if now_ts is not None else time.time()
    req_fuel = _normalize_fuel_filter(fuel_type)
    req_service = _normalize_service_filter(service_type)
    is_simulated = bool(apt.get("price_simulated"))
    airport_rule = None if is_simulated else _match_airport_discount(apt, airport_discounts)
    eff_prog_disc = None if (is_simulated or airport_rule is not None or not program_discounts) else program_discounts

    best_ll: Optional[Dict[str, Any]] = None
    best_other: Optional[Dict[str, Any]] = None

    for fbo in apt.get("fbos") or []:
        if not isinstance(fbo, dict):
            continue
        is_pilot = bool(fbo.get("pilot_reported"))
        fbo_programs = _derive_fbo_programs(fbo) if eff_prog_disc else []
        for _key, f_obj in (fbo.get("fuels") or {}).items():
            if not isinstance(f_obj, dict):
                continue
            pval = f_obj.get("price")
            if pval is None:
                continue
            try:
                pnum = float(pval)
            except (TypeError, ValueError):
                continue
            if pnum <= 0:
                continue

            ftype = f_obj.get("type") or ""
            fsvc = f_obj.get("service") or "Self-Serve"

            if req_fuel == "all":
                if ftype not in PISTON_FUELS:
                    continue
            elif ftype.lower() != req_fuel.lower():
                continue

            if req_service != "any" and fsvc != req_service:
                continue

            retail = round(pnum, 2)
            net_price = retail
            disc_savings = 0.0
            disc_label: Optional[str] = None
            disc_scope: Optional[str] = None

            if eff_prog_disc and fbo_programs:
                best_prog_savings = 0.0
                best_prog_net = retail
                best_prog_key: Optional[str] = None
                best_prog_rule: Optional[Dict[str, Any]] = None
                for prog_key in fbo_programs:
                    rule = eff_prog_disc.get(prog_key)
                    if not rule or not _discount_rule_matches_fuel(rule, ftype):
                        continue
                    cand_net, cand_sav = _apply_discount_rule(retail, rule)
                    if cand_sav > best_prog_savings + 1e-6:
                        best_prog_savings = cand_sav
                        best_prog_net = cand_net
                        best_prog_key = prog_key
                        best_prog_rule = rule
                if best_prog_savings > 0.0 and best_prog_key and best_prog_rule:
                    net_price = best_prog_net
                    disc_savings = best_prog_savings
                    disc_label = _format_discount_label(
                        best_prog_rule,
                        FUEL_PROGRAM_LABELS.get(best_prog_key, best_prog_key),
                    )
                    disc_scope = "program"

            label = f_obj.get("label") or f"{ftype} ({fsvc})"
            source = (
                "Pilot Reported"
                if (is_pilot or f_obj.get("pilot_reported"))
                else (apt.get("source") or "Local Cache")
            )
            age_days, freshness, stale_pen = _compute_price_freshness(apt, fbo, f_obj, ts_now)
            rec = {
                "price": net_price,
                "retail_price": retail,
                "discount_applied": disc_savings,
                "discount_label": disc_label,
                "discount_scope": disc_scope,
                "fuel_type": ftype,
                "label": label,
                "service": fsvc,
                "self_serve": fsvc == "Self-Serve",
                "source": source,
                "fbo_name": fbo.get("name") or "",
                "age_days": age_days,
                "freshness": freshness,
                "stale_penalty": stale_pen,
                "is_100ll": ftype.upper() == "100LL",
            }

            if req_fuel == "all" and ftype.upper() == "100LL":
                if best_ll is None or net_price < best_ll["price"] or (
                    net_price == best_ll["price"] and rec["self_serve"] and not best_ll["self_serve"]
                ):
                    best_ll = rec
            else:
                if best_other is None or net_price < best_other["price"] or (
                    net_price == best_other["price"] and rec["self_serve"] and not best_other["self_serve"]
                ):
                    best_other = rec

    chosen: Optional[Dict[str, Any]] = None
    if req_fuel == "all" and best_ll is not None:
        chosen = best_ll
    elif best_other is not None:
        chosen = best_other

    if chosen is not None:
        if airport_rule is not None:
            retail = float(chosen["retail_price"])
            net_price, disc_savings = _apply_discount_rule(retail, airport_rule)
            chosen["price"] = net_price
            chosen["discount_applied"] = disc_savings
            if disc_savings > 0.0:
                chosen["discount_label"] = _format_discount_label(airport_rule, "Airport")
                chosen["discount_scope"] = "airport"
            else:
                chosen["discount_label"] = None
                chosen["discount_scope"] = None
        return chosen

    fallback_price = apt.get("best_price")
    if fallback_price is not None and req_fuel in ("all", "100LL") and req_service == "any":
        try:
            retail = round(float(fallback_price), 2)
            if retail > 0:
                prim = apt.get("primary_fuel") or "100LL"
                age_days, freshness, stale_pen = _compute_price_freshness(apt, None, None, ts_now)
                net_price = retail
                disc_savings = 0.0
                disc_label = None
                disc_scope = None
                if airport_rule is not None:
                    net_price, disc_savings = _apply_discount_rule(retail, airport_rule)
                    if disc_savings > 0.0:
                        disc_label = _format_discount_label(airport_rule, "Airport")
                        disc_scope = "airport"
                return {
                    "price": net_price,
                    "retail_price": retail,
                    "discount_applied": disc_savings,
                    "discount_label": disc_label,
                    "discount_scope": disc_scope,
                    "fuel_type": prim,
                    "label": prim,
                    "service": "Self-Serve",
                    "self_serve": True,
                    "source": apt.get("source") or "Local Cache",
                    "fbo_name": "",
                    "age_days": age_days,
                    "freshness": freshness,
                    "stale_penalty": stale_pen,
                    "is_100ll": prim.upper() == "100LL",
                }
        except (TypeError, ValueError):
            pass

    return {
        "price": None,
        "retail_price": None,
        "discount_applied": 0.0,
        "discount_label": None,
        "discount_scope": None,
        "fuel_type": None,
        "label": None,
        "service": None,
        "self_serve": False,
        "source": None,
        "fbo_name": "",
        "age_days": None,
        "freshness": "unknown",
        "stale_penalty": 0.0,
        "is_100ll": False,
    }


def _best_matching_fuel_price(
    apt: Dict[str, Any],
    fuel_type: str = "all",
    service_type: str = "any",
) -> Tuple[Optional[float], Optional[str], Optional[str]]:
    """
    Backwards-compatible helper returning (price, fuel_label, source_label).
    """
    info = _best_matching_fuel_details(apt, fuel_type=fuel_type, service_type=service_type)
    return info["price"], info["label"], info["source"]


def _build_great_circle_frame(
    o_vec: Tuple[float, float, float],
    d_vec: Tuple[float, float, float],
) -> Tuple[Tuple[float, float, float], Tuple[float, float, float], float]:
    """
    Compute orthonormal great-circle basis (normal n, start tangent t) and angular span delta_rad.
    """
    ox, oy, oz = o_vec
    dx, dy, dz = d_vec
    nx = oy * dz - oz * dy
    ny = oz * dx - ox * dz
    nz = ox * dy - oy * dx
    n_len = math.sqrt(nx * nx + ny * ny + nz * nz)
    if n_len < 1e-12:
        # Degenerate (identical or antipodal): pick arbitrary perpendicular axis
        if abs(ox) < 0.9:
            nx, ny, nz = 0.0, -oz, oy
        else:
            nx, ny, nz = -oz, 0.0, ox
        n_len = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
    nx /= n_len
    ny /= n_len
    nz /= n_len

    # t = n x o (tangent at origin pointing toward destination)
    tx = ny * oz - nz * oy
    ty = nz * ox - nx * oz
    tz = nx * oy - ny * ox
    t_len = math.sqrt(tx * tx + ty * ty + tz * tz) or 1.0
    tx /= t_len
    ty /= t_len
    tz /= t_len

    delta_rad = _vec_dist_nm(ox, oy, oz, dx, dy, dz) / _EARTH_RADIUS_NM
    return (nx, ny, nz), (tx, ty, tz), delta_rad


def _project_onto_track(
    p_vec: Tuple[float, float, float],
    o_vec: Tuple[float, float, float],
    n_vec: Tuple[float, float, float],
    t_vec: Tuple[float, float, float],
) -> Tuple[float, float]:
    """Return exact spherical (along_track_nm, signed_cross_track_nm)."""
    px, py, pz = p_vec
    nx, ny, nz = n_vec
    ox, oy, oz = o_vec
    tx, ty, tz = t_vec

    p_dot_n = px * nx + py * ny + pz * nz
    cross_nm = math.asin(max(-1.0, min(1.0, p_dot_n))) * _EARTH_RADIUS_NM

    # Project p onto great-circle plane
    par_x = px - p_dot_n * nx
    par_y = py - p_dot_n * ny
    par_z = pz - p_dot_n * nz
    along_nm = math.atan2(
        par_x * tx + par_y * ty + par_z * tz,
        par_x * ox + par_y * oy + par_z * oz,
    ) * _EARTH_RADIUS_NM
    return along_nm, cross_nm


def _build_corridor_geometry(
    o_vec: Tuple[float, float, float],
    n_vec: Tuple[float, float, float],
    t_vec: Tuple[float, float, float],
    direct_nm: float,
    corridor_nm: float,
    safe_leg_nm: float,
    leg0_max_nm: float,
) -> Dict[str, Any]:
    """Generate centerline, closed ribbon_polygon [[lat, lon], ...], and viable fuel windows."""
    steps = max(12, min(40, int(direct_nm / 45.0) + 2))
    delta_rad = direct_nm / _EARTH_RADIUS_NM
    w_rad = min(0.45, corridor_nm / _EARTH_RADIUS_NM)
    cos_w = math.cos(w_rad)
    sin_w = math.sin(w_rad)

    ox, oy, oz = o_vec
    nx, ny, nz = n_vec
    tx, ty, tz = t_vec

    centerline: List[List[float]] = []
    left_edge: List[List[float]] = []
    right_edge: List[List[float]] = []

    for i in range(steps + 1):
        alpha = (i / steps) * delta_rad
        ca = math.cos(alpha)
        sa = math.sin(alpha)
        cx = ca * ox + sa * tx
        cy = ca * oy + sa * ty
        cz = ca * oz + sa * tz

        lat_c, lon_c = _ecef_to_latlon(cx, cy, cz)
        centerline.append([lat_c, lon_c])

        lx = cos_w * cx + sin_w * nx
        ly = cos_w * cy + sin_w * ny
        lz = cos_w * cz + sin_w * nz
        lat_l, lon_l = _ecef_to_latlon(lx, ly, lz)
        left_edge.append([lat_l, lon_l])

        rx = cos_w * cx - sin_w * nx
        ry = cos_w * cy - sin_w * ny
        rz = cos_w * cz - sin_w * nz
        lat_r, lon_r = _ecef_to_latlon(rx, ry, rz)
        right_edge.append([lat_r, lon_r])

    ribbon_polygon = left_edge + list(reversed(right_edge))
    if ribbon_polygon:
        ribbon_polygon.append(ribbon_polygon[0])

    # Build viable fuel-stop windows along the track
    fuel_windows: List[Dict[str, Any]] = []
    if direct_nm > 25.0 and safe_leg_nm > 0.0:
        cur_max = min(direct_nm, max(25.0, leg0_max_nm))
        leg_idx = 0
        while cur_max < direct_nm and leg_idx < 8:
            win_min = max(0.0, round(cur_max - 0.55 * safe_leg_nm, 1))
            win_max = round(min(direct_nm, cur_max), 1)
            arc_pts: List[List[float]] = []
            for k in range(9):
                nm_pos = win_min + (win_max - win_min) * (k / 8.0)
                ang = nm_pos / _EARTH_RADIUS_NM
                ca, sa = math.cos(ang), math.sin(ang)
                lat_p, lon_p = _ecef_to_latlon(ca * ox + sa * tx, ca * oy + sa * ty, ca * oz + sa * tz)
                arc_pts.append([lat_p, lon_p])
            fuel_windows.append({
                "leg_idx": leg_idx,
                "min_nm": int(round(win_min)),
                "max_nm": int(round(win_max)),
                "arc_points": arc_pts,
            })
            cur_max += safe_leg_nm * 0.85
            leg_idx += 1

        # If direct is reachable, still expose one convenient enroute window (middle 60%)
        if not fuel_windows:
            win_min = round(direct_nm * 0.25, 1)
            win_max = round(direct_nm * 0.85, 1)
            arc_pts = []
            for k in range(9):
                nm_pos = win_min + (win_max - win_min) * (k / 8.0)
                ang = nm_pos / _EARTH_RADIUS_NM
                ca, sa = math.cos(ang), math.sin(ang)
                lat_p, lon_p = _ecef_to_latlon(ca * ox + sa * tx, ca * oy + sa * ty, ca * oz + sa * tz)
                arc_pts.append([lat_p, lon_p])
            fuel_windows.append({
                "leg_idx": 0,
                "min_nm": int(round(win_min)),
                "max_nm": int(round(win_max)),
                "arc_points": arc_pts,
            })

    return {
        "centerline": centerline,
        "ribbon_polygon": ribbon_polygon,
        "corridor_nm": int(round(corridor_nm)),
        "fuel_windows": fuel_windows,
    }


def _build_shaped_polyline(
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
    via_waypoints: Sequence[Dict[str, Any]],
) -> Tuple[
    List[Tuple[float, float]],
    List[Tuple[float, float, float]],
    List[Tuple[Tuple[float, float, float], Tuple[float, float, float], Tuple[float, float, float], Tuple[float, float, float], float, float, float]],
    List[float],
    float,
    List[float],
    List[Tuple[float, float, float]],
]:
    """
    Build the shaped reference polyline S = [origin, W1, ..., Wk, dest] with
    per-segment great-circle frames and cumulative along-polyline distances.
    """
    pts: List[Tuple[float, float]] = (
        [(origin_lat, origin_lon)]
        + [(float(w["lat"]), float(w["lon"])) for w in via_waypoints]
        + [(dest_lat, dest_lon)]
    )
    vecs = [_latlon_to_ecef(la, lo) for la, lo in pts]
    segments: List[
        Tuple[
            Tuple[float, float, float],
            Tuple[float, float, float],
            Tuple[float, float, float],
            Tuple[float, float, float],
            float,
            float,
            float,
        ]
    ] = []
    cum_nm: List[float] = [0.0]
    running = 0.0
    for i in range(len(vecs) - 1):
        a_vec = vecs[i]
        b_vec = vecs[i + 1]
        seg_len = _vec_dist_nm(*a_vec, *b_vec)
        n_seg, t_seg, _ = _build_great_circle_frame(a_vec, b_vec)
        cum_start = running
        running += seg_len
        cum_nm.append(running)
        segments.append((a_vec, b_vec, n_seg, t_seg, seg_len, cum_start, running))

    via_progress_nm = [cum_nm[k + 1] for k in range(len(via_waypoints))]
    via_vecs = [vecs[k + 1] for k in range(len(via_waypoints))]
    return pts, vecs, segments, cum_nm, running, via_progress_nm, via_vecs


def _project_onto_polyline(
    p_vec: Tuple[float, float, float],
    segments: Sequence[
        Tuple[
            Tuple[float, float, float],
            Tuple[float, float, float],
            Tuple[float, float, float],
            Tuple[float, float, float],
            float,
            float,
            float,
        ]
    ],
) -> Tuple[float, float, float]:
    """
    Project a unit-sphere point onto the closest segment of a piecewise great-circle polyline.
    Returns (progress_nm, signed_cross_nm, abs_dist_nm).
    """
    best_dist = float("inf")
    best_prog = 0.0
    best_signed = 0.0
    best_is_interior = False
    last_idx = len(segments) - 1

    for seg_i, (a_vec, b_vec, n_seg, t_seg, seg_len, cum_start, cum_end) in enumerate(segments):
        if seg_len < 1e-6:
            d_a = _vec_dist_nm(*p_vec, *a_vec)
            cand_dist = d_a
            cand_prog = cum_start
            cand_signed = d_a
            is_interior = False
        else:
            along_s, cross_s = _project_onto_track(p_vec, a_vec, n_seg, t_seg)
            if 0.0 <= along_s <= seg_len:
                cand_dist = abs(cross_s)
                cand_prog = cum_start + along_s
                cand_signed = cross_s
                is_interior = True
            elif along_s < 0.0:
                cand_dist = _vec_dist_nm(*p_vec, *a_vec)
                cand_prog = along_s if seg_i == 0 else cum_start
                cand_signed = cross_s if abs(cross_s) > 1e-6 else cand_dist
                is_interior = False
            else:
                cand_dist = _vec_dist_nm(*p_vec, *b_vec)
                cand_prog = (cum_start + along_s) if seg_i == last_idx else cum_end
                cand_signed = cross_s if abs(cross_s) > 1e-6 else cand_dist
                is_interior = False

        if (cand_dist < best_dist - 1e-6) or (
            abs(cand_dist - best_dist) <= 1e-6 and is_interior and not best_is_interior
        ):
            best_dist = cand_dist
            best_prog = cand_prog
            best_signed = cand_signed
            best_is_interior = is_interior

    return best_prog, best_signed, best_dist


def _sample_point_along_polyline(
    segments: Sequence[
        Tuple[
            Tuple[float, float, float],
            Tuple[float, float, float],
            Tuple[float, float, float],
            Tuple[float, float, float],
            float,
            float,
            float,
        ]
    ],
    nm_pos: float,
) -> Tuple[float, float]:
    """Sample [lat, lon] at arc-length nm_pos along a piecewise great-circle polyline."""
    if not segments:
        return 0.0, 0.0
    for a_vec, _b_vec, _n_seg, t_seg, seg_len, cum_start, cum_end in segments:
        if nm_pos <= cum_end + 1e-6 and seg_len > 1e-6:
            local_nm = max(0.0, min(seg_len, nm_pos - cum_start))
            ang = local_nm / _EARTH_RADIUS_NM
            ca, sa = math.cos(ang), math.sin(ang)
            ax, ay, az = a_vec
            tx, ty, tz = t_seg
            return _ecef_to_latlon(ca * ax + sa * tx, ca * ay + sa * ty, ca * az + sa * tz)
    b_last = segments[-1][1]
    return _ecef_to_latlon(*b_last)


def _build_shaped_corridor_geometry(
    segments: Sequence[
        Tuple[
            Tuple[float, float, float],
            Tuple[float, float, float],
            Tuple[float, float, float],
            Tuple[float, float, float],
            float,
            float,
            float,
        ]
    ],
    total_shaped_nm: float,
    corridor_nm: float,
    safe_leg_nm: float,
    leg0_max_nm: float,
) -> Dict[str, Any]:
    """Generate centerline, closed ribbon_polygon, and fuel windows along a bent polyline S."""
    w_rad = min(0.45, corridor_nm / _EARTH_RADIUS_NM)
    cos_w = math.cos(w_rad)
    sin_w = math.sin(w_rad)

    centerline: List[List[float]] = []
    left_edge: List[List[float]] = []
    right_edge: List[List[float]] = []

    for seg_i, (a_vec, _b_vec, n_seg, t_seg, seg_len, _c0, _c1) in enumerate(segments):
        if seg_len < 1e-3:
            continue
        steps = max(4, min(20, int(seg_len / 40.0) + 2))
        delta_rad = seg_len / _EARTH_RADIUS_NM
        ax, ay, az = a_vec
        nx, ny, nz = n_seg
        tx, ty, tz = t_seg
        start_k = 0 if not centerline else 1
        for k in range(start_k, steps + 1):
            alpha = (k / steps) * delta_rad
            ca, sa = math.cos(alpha), math.sin(alpha)
            cx = ca * ax + sa * tx
            cy = ca * ay + sa * ty
            cz = ca * az + sa * tz

            lat_c, lon_c = _ecef_to_latlon(cx, cy, cz)
            centerline.append([lat_c, lon_c])

            lx = cos_w * cx + sin_w * nx
            ly = cos_w * cy + sin_w * ny
            lz = cos_w * cz + sin_w * nz
            lat_l, lon_l = _ecef_to_latlon(lx, ly, lz)
            left_edge.append([lat_l, lon_l])

            rx = cos_w * cx - sin_w * nx
            ry = cos_w * cy - sin_w * ny
            rz = cos_w * cz - sin_w * nz
            lat_r, lon_r = _ecef_to_latlon(rx, ry, rz)
            right_edge.append([lat_r, lon_r])

    ribbon_polygon = left_edge + list(reversed(right_edge))
    if ribbon_polygon:
        ribbon_polygon.append(ribbon_polygon[0])

    fuel_windows: List[Dict[str, Any]] = []
    if total_shaped_nm > 25.0 and safe_leg_nm > 0.0:
        cur_max = min(total_shaped_nm, max(25.0, leg0_max_nm))
        leg_idx = 0
        while cur_max < total_shaped_nm and leg_idx < 8:
            win_min = max(0.0, round(cur_max - 0.55 * safe_leg_nm, 1))
            win_max = round(min(total_shaped_nm, cur_max), 1)
            arc_pts = [
                list(_sample_point_along_polyline(segments, win_min + (win_max - win_min) * (k / 8.0)))
                for k in range(9)
            ]
            fuel_windows.append({
                "leg_idx": leg_idx,
                "min_nm": int(round(win_min)),
                "max_nm": int(round(win_max)),
                "arc_points": arc_pts,
            })
            cur_max += safe_leg_nm * 0.85
            leg_idx += 1

        if not fuel_windows:
            win_min = round(total_shaped_nm * 0.25, 1)
            win_max = round(total_shaped_nm * 0.85, 1)
            arc_pts = [
                list(_sample_point_along_polyline(segments, win_min + (win_max - win_min) * (k / 8.0)))
                for k in range(9)
            ]
            fuel_windows.append({
                "leg_idx": 0,
                "min_nm": int(round(win_min)),
                "max_nm": int(round(win_max)),
                "arc_points": arc_pts,
            })

    return {
        "centerline": centerline,
        "ribbon_polygon": ribbon_polygon,
        "corridor_nm": int(round(corridor_nm)),
        "fuel_windows": fuel_windows,
    }


def _pareto_insert(
    frontier: List[Tuple[int, float, float, float, int, int, float, int, int]],
    b_new: int,
    fuel_gal: float,
    obj_cost: float,
    real_cost: float,
    stops_cnt: int,
    prev_node: int,
    buy_at_prev: float,
    prev_state_id: int,
    state_id: int,
) -> bool:
    """
    Maintain a compact Pareto frontier sorted by descending fuel bucket b_idx:
      (b_idx, fuel_gal, obj_cost, real_cost, stops_cnt, prev_node, buy_at_prev, prev_state_id, state_id)
    A state (b1, c1) dominates (b2, c2) if b1 >= b2 and c1 <= c2 + eps.
    """
    eps = 1e-5
    for st in frontier:
        if st[0] >= b_new:
            if st[2] <= obj_cost + eps:
                return False
        else:
            break

    new_item = (b_new, fuel_gal, obj_cost, real_cost, stops_cnt, prev_node, buy_at_prev, prev_state_id, state_id)
    new_list: List[Tuple[int, float, float, float, int, int, float, int, int]] = []
    inserted = False
    for st in frontier:
        b_ex = st[0]
        if b_ex <= b_new and st[2] >= obj_cost - eps:
            continue
        if not inserted and b_new > b_ex:
            new_list.append(new_item)
            inserted = True
        new_list.append(st)
    if not inserted:
        new_list.append(new_item)
    frontier[:] = new_list
    return True


def _solve_tankering_dag(
    n_nodes: int,
    adj: List[List[Tuple[int, float, float]]],
    pump_prices: List[float],
    solver_prices: List[float],
    usable_gal: float,
    reserve_gal: float,
    start_gal: float,
    can_fuel_at_origin: bool,
    dest_fuel_mode: str,
    stop_overhead_min: float,
    time_value_per_hr: float,
    gs_kts: float,
    mode: str = "cost",
    excluded_nodes: Optional[Set[int]] = None,
    required_seq: Optional[List[int]] = None,
    max_leg_nm: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Exact Pareto Tankering DP on the forward corridor DAG (or along a fixed/pinned stop sequence).
    adj[u] contains tuples (v, leg_nm, leg_burn_gal) for feasible forward legs.
    Returns structured plan with path, per-stop buy/arrival/departure fuel, costs, and timing.
    """
    dest_idx = n_nodes - 1
    excl = excluded_nodes or set()
    stop_time_cost = (stop_overhead_min / 60.0) * time_value_per_hr
    max_leg_fuel = usable_gal - reserve_gal
    inv_bucket = 1.0 / max(1.0, round(max_leg_fuel / 32.0, 2))
    is_fastest = (mode == "fastest")
    is_top_off = (dest_fuel_mode == "top_off_at_dest")
    has_time_val = time_value_per_hr > 0.0
    time_cost_per_nm = (time_value_per_hr / gs_kts) if has_time_val else 0.0
    b_reserve = int(reserve_gal * inv_bucket + 0.5)

    # When evaluating a fixed sequence [0, s1, ..., dest_idx], build a tiny linear adjacency list
    if required_seq is not None:
        seq_edges: Optional[Dict[int, List[Tuple[int, float, float]]]] = {}
        for idx in range(len(required_seq) - 1):
            u = required_seq[idx]
            v = required_seq[idx + 1]
            found = None
            for nb, d_nm, b_gal in adj[u]:
                if nb == v and (max_leg_nm is None or d_nm <= max_leg_nm + 1e-6):
                    found = (v, d_nm, b_gal)
                    break
            if found is None:
                return None
            seq_edges[u] = [found]
        iter_nodes = required_seq[:-1]
    else:
        seq_edges = None
        iter_nodes = range(dest_idx)

    # dp[u]: Pareto-sorted list of states; state_records[state_id] allows O(1) backtracking
    dp: List[List[Tuple[int, float, float, float, int, int, float, int, int]]] = [[] for _ in range(n_nodes)]
    # state_records[sid] = (node_u, fuel_gal, prev_node, buy_at_prev, prev_sid)
    state_records: List[Tuple[int, float, int, float, int]] = []
    init_fuel = min(usable_gal, max(0.0, start_gal))
    init_b = int(init_fuel * inv_bucket + 0.5)
    state_records.append((0, init_fuel, -1, 0.0, -1))
    dp[0].append((init_b, init_fuel, 0.0, 0.0, 0, -1, 0.0, -1, 0))

    p_solv_origin = solver_prices[0]
    best_min_obj = [float("inf")] * n_nodes
    best_min_obj[0] = 0.0

    for u in iter_nodes:
        states_u = dp[u]
        if not states_u:
            continue
        if u != 0 and u in excl:
            continue

        edges_u = seq_edges.get(u, ()) if seq_edges is not None else adj[u]
        if not edges_u:
            continue

        p_real_u = pump_prices[u]
        p_solv_u = solver_prices[u]
        is_origin = (u == 0)
        can_buy_u = can_fuel_at_origin if is_origin else True
        cheaper_than_origin = (not is_origin and p_solv_u < p_solv_origin - 1e-4)

        # Precompute the single optimal state at u for TANKER-FULL (independent of v!)
        best_full = None
        if not is_fastest and can_buy_u:
            best_full_obj = float("inf")
            for _bu, f_arr, obj_u, real_u, stops_u, _pu, _bpu, _psid, sid_u in states_u:
                buy_full = usable_gal - f_arr
                if buy_full <= 0.5:
                    continue
                cand_obj = obj_u + buy_full * p_solv_u
                if cand_obj < best_full_obj:
                    best_full_obj = cand_obj
                    best_full = (cand_obj, real_u + buy_full * p_real_u, stops_u, buy_full, sid_u)

        for v, leg_nm, leg_burn in edges_u:
            if v != dest_idx and v in excl:
                continue
            if max_leg_nm is not None and leg_nm > max_leg_nm + 1e-6:
                continue
            if leg_burn > max_leg_fuel + 1e-6:
                continue

            min_dep_fuel = leg_burn + reserve_gal
            is_dest_v = (v == dest_idx)
            inc_stop = 0 if is_dest_v else 1
            extra_cost = (leg_nm * time_cost_per_nm if has_time_val else 0.0) + (0.0 if is_dest_v else stop_time_cost)
            fastest_base = (inc_stop * 100000.0 + leg_nm * 10.0) if is_fastest else 0.0
            dp_v = dp[v]

            # Candidate 1a: MIN-BUY arriving at v with reserve_gal (pick best single state at u with f_arr <= min_dep_fuel)
            if can_buy_u and min_dep_fuel <= usable_gal + 1e-6:
                best_mb_obj = best_min_obj[v]
                best_mb = None
                for _bu, f_arr, obj_u, real_u, stops_u, _pu, _bpu, _psid, sid_u in states_u:
                    if f_arr > min_dep_fuel:
                        continue
                    buy_1 = min_dep_fuel - f_arr
                    if is_fastest:
                        cand_obj = obj_u + fastest_base + buy_1 * p_solv_u * 0.05
                    else:
                        cand_obj = obj_u + buy_1 * p_solv_u + extra_cost
                    if cand_obj < best_mb_obj - 1e-5:
                        best_mb_obj = cand_obj
                        best_mb = (cand_obj, real_u + buy_1 * p_real_u, stops_u + inc_stop, buy_1, sid_u)
                if best_mb is not None:
                    c_obj, c_real, c_stops, c_buy, c_sid = best_mb
                    new_sid = len(state_records)
                    if _pareto_insert(
                        dp_v, b_reserve, reserve_gal, c_obj, c_real,
                        c_stops, u, c_buy, c_sid, new_sid,
                    ):
                        state_records.append((v, reserve_gal, u, c_buy, c_sid))
                        if c_obj < best_min_obj[v]:
                            best_min_obj[v] = c_obj

            # Candidate 1b: ZERO-BUY fly-through from states with f_arr > min_dep_fuel
            for _bu, f_arr, obj_u, real_u, stops_u, _pu, _bpu, _psid, sid_u in states_u:
                if f_arr < min_dep_fuel - 1e-6:
                    break  # states_u is sorted by descending fuel
                f_arr_v = f_arr - leg_burn
                if f_arr_v < reserve_gal:
                    f_arr_v = reserve_gal
                cand_obj = obj_u + (fastest_base if is_fastest else extra_cost)
                b_v = int(f_arr_v * inv_bucket + 0.5)
                new_sid = len(state_records)
                if _pareto_insert(
                    dp_v, b_v, f_arr_v, cand_obj, real_u,
                    stops_u + inc_stop, u, 0.0, sid_u, new_sid,
                ):
                    state_records.append((v, f_arr_v, u, 0.0, sid_u))
                    if cand_obj < best_min_obj[v]:
                        best_min_obj[v] = cand_obj

            # Candidate 2: TANKER-FULL (O(1) per edge using precomputed best_full!)
            if (
                best_full is not None
                and usable_gal > min_dep_fuel + 0.5
                and (
                    p_solv_u < solver_prices[v] - 1e-4
                    or (is_dest_v and is_top_off)
                    or cheaper_than_origin
                )
            ):
                f_arr_v2 = usable_gal - leg_burn
                if f_arr_v2 >= reserve_gal - 1e-5:
                    if f_arr_v2 < reserve_gal:
                        f_arr_v2 = reserve_gal
                    bf_obj, bf_real, bf_stops, bf_buy, bf_sid = best_full
                    cand_obj2 = bf_obj + extra_cost
                    b_v2 = int(f_arr_v2 * inv_bucket + 0.5)
                    new_sid = len(state_records)
                    if _pareto_insert(
                        dp_v, b_v2, f_arr_v2, cand_obj2, bf_real,
                        bf_stops + inc_stop, u, bf_buy, bf_sid, new_sid,
                    ):
                        state_records.append((v, f_arr_v2, u, bf_buy, bf_sid))
                        if cand_obj2 < best_min_obj[v]:
                            best_min_obj[v] = cand_obj2

    if not dp[dest_idx]:
        return None

    # Evaluate terminal fuel accounting at destination
    p_real_dest = pump_prices[dest_idx]
    p_solv_dest = solver_prices[dest_idx]
    p_real_orig = pump_prices[0]

    best_final = None
    best_final_obj = float("inf")

    for _bd, f_arr_d, obj_d, real_d, stops_d, prev_d, buy_prev_d, prev_sid_d, sid_d in dp[dest_idx]:
        if is_top_off:
            dest_buy = max(0.0, usable_gal - f_arr_d)
            term_real = dest_buy * p_real_dest
            term_solv = dest_buy * p_solv_dest
        else:
            dest_buy = 0.0
            net_start_depletion = max(0.0, init_fuel - f_arr_d)
            term_real = net_start_depletion * p_real_orig
            term_solv = net_start_depletion * p_solv_origin

        final_obj = obj_d + (term_solv * 0.05 if is_fastest else term_solv)
        if final_obj < best_final_obj:
            best_final_obj = final_obj
            best_final = (f_arr_d, real_d + term_real, dest_buy, prev_d, buy_prev_d, prev_sid_d)

    if best_final is None:
        return None

    # Backtrack path and exact fuel actions via O(1) state_records lookup
    f_arr_d, total_fuel_cost, dest_buy, prev_u, buy_at_prev, prev_sid = best_final
    rev_nodes = [dest_idx]
    rev_arr_fuel = [f_arr_d]
    rev_buy = [dest_buy]

    cur_sid = prev_sid
    pending_buy = buy_at_prev
    while cur_sid != -1:
        u_node, u_fuel, u_prev, u_prev_buy, u_prev_sid = state_records[cur_sid]
        rev_nodes.append(u_node)
        rev_arr_fuel.append(u_fuel)
        rev_buy.append(pending_buy)
        pending_buy = u_prev_buy
        cur_sid = u_prev_sid

    path = list(reversed(rev_nodes))
    arr_fuels = list(reversed(rev_arr_fuel))
    buy_gals = list(reversed(rev_buy))

    # Build leg metrics
    total_nm = 0.0
    max_leg_nm = 0.0
    total_burn_gal = 0.0
    leg_nms: List[float] = []
    leg_burns: List[float] = []

    for i in range(len(path) - 1):
        u, v = path[i], path[i + 1]
        d_nm = b_gal = 0.0
        for nb, d_val, b_val in adj[u]:
            if nb == v:
                d_nm, b_gal = d_val, b_val
                break
        total_nm += d_nm
        if d_nm > max_leg_nm:
            max_leg_nm = d_nm
        total_burn_gal += b_gal
        leg_nms.append(d_nm)
        leg_burns.append(b_gal)

    stops_count = max(0, len(path) - 2)
    flight_time_min = int(round((total_nm / gs_kts) * 60.0))
    stop_time_min = int(round(stops_count * stop_overhead_min))
    total_time_min = flight_time_min + stop_time_min
    total_bought_gal = sum(buy_gals)
    pump_cash_cost = sum(buy_gals[i] * pump_prices[path[i]] for i in range(len(path)))
    eff_denom = total_bought_gal if is_top_off and total_bought_gal > 0.1 else max(0.1, total_burn_gal)

    return {
        "path": path,
        "arr_fuels": arr_fuels,
        "buy_gals": buy_gals,
        "leg_nms": leg_nms,
        "leg_burns": leg_burns,
        "stops_count": stops_count,
        "total_nm": total_nm,
        "max_leg_nm": max_leg_nm,
        "flight_time_min": flight_time_min,
        "stop_time_min": stop_time_min,
        "total_time_min": total_time_min,
        "total_burn_gal": round(total_burn_gal, 1),
        "total_fuel_bought_gal": round(total_bought_gal, 1),
        "total_fuel_cost": round(total_fuel_cost, 2),
        "pump_cash_cost": round(pump_cash_cost, 2),
        "effective_price_per_gal": round(total_fuel_cost / eff_denom, 2),
    }


def _solve_pinned_sequence(
    pin_node_indices: List[int],
    n_nodes: int,
    adj: List[List[Tuple[int, float, float]]],
    pump_prices: List[float],
    solver_prices: List[float],
    usable_gal: float,
    reserve_gal: float,
    start_gal: float,
    can_fuel_at_origin: bool,
    dest_fuel_mode: str,
    stop_overhead_min: float,
    time_value_per_hr: float,
    gs_kts: float,
    mode: str = "cost",
    excluded_nodes: Optional[Set[int]] = None,
    max_leg_nm: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Solve optimal tankering while forcing passage through ordered pinned node indices.
    Partitions the forward DAG into segments [0 -> p1 -> p2 -> ... -> dest], passing
    exact fuel-feasible paths across each pin cleanly.
    """
    dest_idx = n_nodes - 1
    if not pin_node_indices:
        return _solve_tankering_dag(
            n_nodes, adj, pump_prices, solver_prices, usable_gal, reserve_gal,
            start_gal, can_fuel_at_origin, dest_fuel_mode, stop_overhead_min,
            time_value_per_hr, gs_kts, mode=mode, excluded_nodes=excluded_nodes,
            max_leg_nm=max_leg_nm,
        )

    # Filter adjacency so edges cannot skip past a pinned node in along-track order
    ordered_pins = sorted(set(p for p in pin_node_indices if 0 < p < dest_idx))
    if not ordered_pins:
        return _solve_tankering_dag(
            n_nodes, adj, pump_prices, solver_prices, usable_gal, reserve_gal,
            start_gal, can_fuel_at_origin, dest_fuel_mode, stop_overhead_min,
            time_value_per_hr, gs_kts, mode=mode, excluded_nodes=excluded_nodes,
            max_leg_nm=max_leg_nm,
        )

    # Restrict edges so each segment u in [seg_start, seg_end) only transitions to v <= seg_end
    boundaries = [0] + ordered_pins + [dest_idx]
    seg_end_for_node = [dest_idx] * n_nodes
    for bi in range(len(boundaries) - 1):
        lo = boundaries[bi]
        hi = boundaries[bi + 1]
        for node_i in range(lo, hi):
            seg_end_for_node[node_i] = hi

    pin_adj: List[List[Tuple[int, float, float]]] = [[] for _ in range(n_nodes)]
    for u in range(dest_idx):
        hi = seg_end_for_node[u]
        for v, d_nm, b_gal in adj[u]:
            if v <= hi and (max_leg_nm is None or d_nm <= max_leg_nm + 1e-6):
                pin_adj[u].append((v, d_nm, b_gal))

    return _solve_tankering_dag(
        n_nodes, pin_adj, pump_prices, solver_prices, usable_gal, reserve_gal,
        start_gal, can_fuel_at_origin, dest_fuel_mode, stop_overhead_min,
        time_value_per_hr, gs_kts, mode=mode, excluded_nodes=excluded_nodes,
        max_leg_nm=max_leg_nm,
    )


def compute_local_route(
    origin_apt: Dict[str, Any],
    dest_apt: Dict[str, Any],
    catalog_airports: List[Dict[str, Any]],
    range_nm: Optional[float] = None,
    speed_kts: Optional[float] = None,
    gph: float = 9.0,
    fuel_type: str = "all",
    service_type: str = "any",
    min_runway_ft: int = 0,
    selected_route: int = 0,
    max_routes: int = 5,
    # v2 aircraft & mission parameters
    usable_gal: Optional[float] = None,
    reserve_min: float = 45.0,
    start_gal: Optional[float] = None,
    can_fuel_at_origin: bool = True,
    dest_fuel_mode: str = "top_off_at_dest",
    tas_kts: Optional[float] = None,
    headwind_kts: float = 0.0,
    taxi_climb_gal: Optional[float] = None,
    stop_overhead_min: float = 20.0,
    time_value_per_hr: float = 0.0,
    paved_only: bool = True,
    lighted_only: bool = False,
    exclude_military_seaplane: bool = True,
    max_price_age_days: Optional[int] = None,
    corridor_nm: Optional[float] = None,
    pin_stops: Optional[Sequence[str]] = None,
    avoid_stops: Optional[Sequence[str]] = None,
    max_leg_hours: Optional[float] = None,
    avoid_restricted: bool = True,
    avoid_moa: bool = False,
    cruise_alt_ft: Optional[int] = None,
    sua_airspaces: Optional[List[Dict[str, Any]]] = None,
    avoid_terrain: bool = True,
    max_ceiling_ft: Optional[int] = None,
    terrain_buffer_ft: int = 1000,
    terrain_grid: Optional[Any] = None,
    price_overrides: Optional[Dict[str, float]] = None,
    program_discounts: Optional[Dict[str, Any]] = None,
    airport_discounts: Optional[Dict[str, Any]] = None,
    require_customs_aoe: bool = False,
    has_canpass: bool = False,
    customs_aoe_map: Optional[Dict[str, Dict[str, Any]]] = None,
    via_waypoints: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Compute optimal multi-stop fuel & tankering routes purely from local catalog & cached data.
    Results are cached in a thread-safe bounded short-TTL LRU cache keyed by all mission inputs
    and a lightweight catalog fingerprint. When temporary What-If price_overrides or personal
    program/airport discounts are active, the shared LRU cache is bypassed completely so
    personalized prices never leak between users.
    """
    eff_max_leg_hours = _normalize_max_leg_hours(max_leg_hours)
    eff_cruise_alt_ft = _normalize_cruise_alt_ft(cruise_alt_ft)
    eff_avoid_restricted = bool(avoid_restricted)
    eff_avoid_moa = bool(avoid_moa)
    eff_avoid_terrain = bool(avoid_terrain)
    eff_max_ceiling_ft = _normalize_max_ceiling_ft(max_ceiling_ft)
    eff_terrain_buffer_ft = _normalize_terrain_buffer_ft(terrain_buffer_ft)
    eff_overrides = _normalize_price_overrides(price_overrides)
    eff_program_discounts = _normalize_program_discounts(program_discounts)
    eff_airport_discounts = _normalize_airport_discounts(airport_discounts)
    eff_require_customs_aoe = bool(require_customs_aoe)
    eff_has_canpass = bool(has_canpass)
    eff_via_waypoints = normalize_via_waypoints(via_waypoints)
    max_entries = _get_route_cache_max()
    ttl_seconds = _get_route_cache_ttl_seconds()
    cache_enabled = (
        (max_entries > 0 and ttl_seconds > 0.0)
        and (not eff_overrides)
        and (not eff_program_discounts)
        and (not eff_airport_discounts)
    )
    cache_key: Optional[Tuple[Any, ...]] = None

    if cache_enabled:
        norm_pins = tuple(sorted(str(c).strip().upper() for c in (pin_stops or ()) if str(c).strip()))
        norm_avoids = tuple(sorted(str(c).strip().upper() for c in (avoid_stops or ()) if str(c).strip()))
        norm_via_key = tuple(
            (round(w["lat"], 4), round(w["lon"], 4), w.get("icao") or "")
            for w in eff_via_waypoints
        )
        cache_key = (
            _airport_route_fingerprint(origin_apt),
            _airport_route_fingerprint(dest_apt),
            _catalog_route_fingerprint(catalog_airports),
            range_nm,
            speed_kts,
            gph,
            fuel_type,
            service_type,
            min_runway_ft,
            selected_route,
            max_routes,
            usable_gal,
            reserve_min,
            start_gal,
            bool(can_fuel_at_origin),
            str(dest_fuel_mode or ""),
            tas_kts,
            headwind_kts,
            taxi_climb_gal,
            stop_overhead_min,
            time_value_per_hr,
            bool(paved_only),
            bool(lighted_only),
            bool(exclude_military_seaplane),
            max_price_age_days,
            corridor_nm,
            norm_pins,
            norm_avoids,
            eff_max_leg_hours,
            eff_avoid_restricted,
            eff_avoid_moa,
            eff_cruise_alt_ft,
            _sua_airspaces_fingerprint(sua_airspaces),
            eff_avoid_terrain,
            eff_max_ceiling_ft,
            eff_terrain_buffer_ft,
            _terrain_grid_fingerprint(terrain_grid),
            eff_require_customs_aoe,
            eff_has_canpass,
            _customs_aoe_fingerprint(customs_aoe_map),
            norm_via_key,
        )
        hit_result: Optional[Dict[str, Any]] = None
        now_mono = time.monotonic()
        with _ROUTE_CACHE_LOCK:
            cached = _ROUTE_CACHE.get(cache_key)
            if cached is not None:
                stored_at, cached_result = cached
                if (now_mono - stored_at) <= ttl_seconds:
                    _ROUTE_CACHE.move_to_end(cache_key)
                    hit_result = cached_result
                else:
                    del _ROUTE_CACHE[cache_key]
        if hit_result is not None:
            return copy.deepcopy(hit_result)

    result = _compute_local_route_uncached(
        origin_apt=origin_apt,
        dest_apt=dest_apt,
        catalog_airports=catalog_airports,
        range_nm=range_nm,
        speed_kts=speed_kts,
        gph=gph,
        fuel_type=fuel_type,
        service_type=service_type,
        min_runway_ft=min_runway_ft,
        selected_route=selected_route,
        max_routes=max_routes,
        usable_gal=usable_gal,
        reserve_min=reserve_min,
        start_gal=start_gal,
        can_fuel_at_origin=can_fuel_at_origin,
        dest_fuel_mode=dest_fuel_mode,
        tas_kts=tas_kts,
        headwind_kts=headwind_kts,
        taxi_climb_gal=taxi_climb_gal,
        stop_overhead_min=stop_overhead_min,
        time_value_per_hr=time_value_per_hr,
        paved_only=paved_only,
        lighted_only=lighted_only,
        exclude_military_seaplane=exclude_military_seaplane,
        max_price_age_days=max_price_age_days,
        corridor_nm=corridor_nm,
        pin_stops=pin_stops,
        avoid_stops=avoid_stops,
        max_leg_hours=eff_max_leg_hours,
        avoid_restricted=eff_avoid_restricted,
        avoid_moa=eff_avoid_moa,
        cruise_alt_ft=eff_cruise_alt_ft,
        sua_airspaces=sua_airspaces,
        avoid_terrain=eff_avoid_terrain,
        max_ceiling_ft=eff_max_ceiling_ft,
        terrain_buffer_ft=eff_terrain_buffer_ft,
        terrain_grid=terrain_grid,
        price_overrides=eff_overrides or None,
        program_discounts=eff_program_discounts or None,
        airport_discounts=eff_airport_discounts or None,
        require_customs_aoe=eff_require_customs_aoe,
        has_canpass=eff_has_canpass,
        customs_aoe_map=customs_aoe_map,
        via_waypoints=eff_via_waypoints or None,
    )

    if cache_enabled and cache_key is not None:
        now_mono = time.monotonic()
        cached_copy = copy.deepcopy(result)
        with _ROUTE_CACHE_LOCK:
            _ROUTE_CACHE[cache_key] = (now_mono, cached_copy)
            _ROUTE_CACHE.move_to_end(cache_key)
            while len(_ROUTE_CACHE) > max_entries:
                _ROUTE_CACHE.popitem(last=False)

    return result


def _compute_local_route_uncached(
    origin_apt: Dict[str, Any],
    dest_apt: Dict[str, Any],
    catalog_airports: List[Dict[str, Any]],
    range_nm: Optional[float] = None,
    speed_kts: Optional[float] = None,
    gph: float = 9.0,
    fuel_type: str = "all",
    service_type: str = "any",
    min_runway_ft: int = 0,
    selected_route: int = 0,
    max_routes: int = 5,
    # v2 aircraft & mission parameters
    usable_gal: Optional[float] = None,
    reserve_min: float = 45.0,
    start_gal: Optional[float] = None,
    can_fuel_at_origin: bool = True,
    dest_fuel_mode: str = "top_off_at_dest",
    tas_kts: Optional[float] = None,
    headwind_kts: float = 0.0,
    taxi_climb_gal: Optional[float] = None,
    stop_overhead_min: float = 20.0,
    time_value_per_hr: float = 0.0,
    paved_only: bool = True,
    lighted_only: bool = False,
    exclude_military_seaplane: bool = True,
    max_price_age_days: Optional[int] = None,
    corridor_nm: Optional[float] = None,
    pin_stops: Optional[Sequence[str]] = None,
    avoid_stops: Optional[Sequence[str]] = None,
    max_leg_hours: Optional[float] = None,
    avoid_restricted: bool = True,
    avoid_moa: bool = False,
    cruise_alt_ft: Optional[int] = None,
    sua_airspaces: Optional[List[Dict[str, Any]]] = None,
    avoid_terrain: bool = True,
    max_ceiling_ft: Optional[int] = None,
    terrain_buffer_ft: int = 1000,
    terrain_grid: Optional[Any] = None,
    price_overrides: Optional[Dict[str, float]] = None,
    program_discounts: Optional[Dict[str, Any]] = None,
    airport_discounts: Optional[Dict[str, Any]] = None,
    require_customs_aoe: bool = False,
    has_canpass: bool = False,
    customs_aoe_map: Optional[Dict[str, Dict[str, Any]]] = None,
    via_waypoints: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Uncached implementation of compute_local_route()."""
    now_ts = time.time()
    eff_overrides = _normalize_price_overrides(price_overrides)
    eff_program_discounts = _normalize_program_discounts(program_discounts)
    eff_airport_discounts = _normalize_airport_discounts(airport_discounts)
    discounts_active = bool(eff_program_discounts or eff_airport_discounts)
    eff_require_customs_aoe = bool(require_customs_aoe)
    eff_has_canpass = bool(has_canpass)
    eff_via_waypoints = normalize_via_waypoints(via_waypoints)
    has_via = bool(eff_via_waypoints)
    active_aoe_map = customs_aoe_map if customs_aoe_map is not None else load_customs_aoe_map()
    origin_icao = (origin_apt.get("icao") or "").upper().strip()
    dest_icao = (dest_apt.get("icao") or "").upper().strip()
    origin_country = _normalize_country(origin_apt)
    dest_country = _normalize_country(dest_apt)
    is_cross_border_od = (origin_country != dest_country)
    allow_seaplane_aoe = not bool(exclude_military_seaplane)
    dest_qualifies_aoe, _dest_aoe_rec = _is_apt_qualifying_aoe(
        dest_apt,
        dest_country,
        eff_has_canpass,
        aoe_map=active_aoe_map,
        allow_seaplane=allow_seaplane_aoe,
    )

    if origin_icao == dest_icao:
        return {
            "success": False,
            "error": "Origin and destination airports must be different.",
            "engine": "local_v2",
            "routes": [],
            "stops": [],
            "route_string": "",
        }

    o_lat, o_lon = origin_apt.get("lat"), origin_apt.get("lon")
    d_lat, d_lon = dest_apt.get("lat"), dest_apt.get("lon")
    if o_lat is None or o_lon is None or d_lat is None or d_lon is None:
        return {
            "success": False,
            "error": "Origin or destination airport is missing coordinates.",
            "engine": "local_v2",
            "routes": [],
            "stops": [],
            "route_string": "",
        }

    o_lat_f, o_lon_f = float(o_lat), float(o_lon)
    d_lat_f, d_lon_f = float(d_lat), float(d_lon)

    # Normalize mission physics (uncapped fuel burn / tank capacity for turbine & jet aircraft)
    raw_tas = float(tas_kts if tas_kts is not None else (speed_kts if speed_kts is not None else 155.0))
    eff_tas = max(40.0, min(raw_tas if math.isfinite(raw_tas) else 155.0, 650.0))
    raw_gph = float(gph if gph is not None else 9.0)
    eff_gph = max(1.0, raw_gph if math.isfinite(raw_gph) else 9.0)
    eff_hw = max(-150.0, min(float(headwind_kts or 0.0), 150.0))
    gs_kts = max(30.0, eff_tas - eff_hw)
    eff_res_min = max(15.0, min(float(reserve_min if reserve_min is not None else 45.0), 180.0))
    reserve_gal = round((eff_res_min / 60.0) * eff_gph, 2)
    raw_taxi = float(taxi_climb_gal) if taxi_climb_gal is not None else None
    eff_taxi_climb = round(
        max(0.0, raw_taxi)
        if (raw_taxi is not None and math.isfinite(raw_taxi))
        else max(1.0, 0.20 * eff_gph),
        2,
    )
    eff_stop_min = max(0.0, min(float(stop_overhead_min if stop_overhead_min is not None else 20.0), 120.0))
    raw_tv = float(time_value_per_hr or 0.0)
    eff_time_val = max(0.0, raw_tv if math.isfinite(raw_tv) else 0.0)

    if usable_gal is not None and math.isfinite(float(usable_gal)):
        eff_usable = max(reserve_gal + eff_taxi_climb + 2.0, float(usable_gal))
        safe_leg_fuel = eff_usable - reserve_gal
        fuel_safe_leg_nm = max(25.0, ((safe_leg_fuel - eff_taxi_climb) / eff_gph) * gs_kts)
    elif range_nm is not None:
        fuel_safe_leg_nm = max(25.0, min(float(range_nm), 3000.0))
        eff_usable = round((fuel_safe_leg_nm / gs_kts) * eff_gph + eff_taxi_climb + reserve_gal, 2)
        safe_leg_fuel = eff_usable - reserve_gal
    else:
        eff_usable = 42.0
        safe_leg_fuel = max(2.0, eff_usable - reserve_gal)
        fuel_safe_leg_nm = max(25.0, ((safe_leg_fuel - eff_taxi_climb) / eff_gph) * gs_kts)

    eff_max_leg_hours = _normalize_max_leg_hours(max_leg_hours)
    max_leg_nm_endurance: Optional[float] = (
        round(gs_kts * eff_max_leg_hours, 2) if eff_max_leg_hours is not None else None
    )
    effective_safe_leg_nm = (
        min(fuel_safe_leg_nm, max_leg_nm_endurance)
        if max_leg_nm_endurance is not None
        else fuel_safe_leg_nm
    )
    safe_leg_nm = effective_safe_leg_nm
    aircraft_endurance_limited = bool(
        max_leg_nm_endurance is not None and max_leg_nm_endurance < fuel_safe_leg_nm
    )

    if start_gal is not None:
        eff_start_gal = max(0.0, min(float(start_gal), eff_usable))
    else:
        eff_start_gal = eff_usable

    eff_dest_mode = "min_reserve" if str(dest_fuel_mode or "").strip().lower() == "min_reserve" else "top_off_at_dest"
    eff_min_rwy = max(0, int(min_runway_ft or 0))
    req_fuel = _normalize_fuel_filter(fuel_type)
    req_service = _normalize_service_filter(service_type)
    origin_ov = _match_override_price(origin_apt, eff_overrides)
    if origin_ov is not None:
        origin_apt = _apply_price_override_copy(origin_apt, origin_ov, req_fuel, req_service, now_ts)
    dest_ov = _match_override_price(dest_apt, eff_overrides)
    if dest_ov is not None:
        dest_apt = _apply_price_override_copy(dest_apt, dest_ov, req_fuel, req_service, now_ts)
    eff_max_age: Optional[int] = None
    if max_price_age_days is not None and str(max_price_age_days).strip() != "":
        try:
            parsed_age = int(max_price_age_days)
            if parsed_age > 0:
                eff_max_age = parsed_age
        except (TypeError, ValueError):
            eff_max_age = None

    pin_set: Set[str] = {
        str(c).strip().upper()
        for c in (pin_stops or [])
        if str(c).strip() and str(c).strip().upper() not in (origin_icao, dest_icao)
    }
    avoid_set: Set[str] = {
        str(c).strip().upper()
        for c in (avoid_stops or [])
        if str(c).strip() and str(c).strip().upper() not in (origin_icao, dest_icao) and str(c).strip().upper() not in pin_set
    }

    # Build great-circle geometry (and shaped reference polyline S when via_waypoints are active)
    o_vec = _latlon_to_ecef(o_lat_f, o_lon_f)
    d_vec = _latlon_to_ecef(d_lat_f, d_lon_f)
    direct_nm = _vec_dist_nm(*o_vec, *d_vec)
    n_vec, t_vec, _delta_rad = _build_great_circle_frame(o_vec, d_vec)

    if has_via:
        (
            shaped_pts,
            _shaped_vecs,
            shaped_segs,
            _shaped_cum_nm,
            total_shaped_nm,
            via_progress_nm,
            via_vecs,
        ) = _build_shaped_polyline(o_lat_f, o_lon_f, d_lat_f, d_lon_f, eff_via_waypoints)
        ref_total_nm = total_shaped_nm if total_shaped_nm > 1e-3 else direct_nm
    else:
        shaped_pts = [(o_lat_f, o_lon_f), (d_lat_f, d_lon_f)]
        shaped_segs = []
        total_shaped_nm = direct_nm
        via_progress_nm = []
        via_vecs = []
        ref_total_nm = direct_nm

    eff_corridor_nm = (
        max(15.0, min(float(corridor_nm), 250.0))
        if corridor_nm is not None
        else max(35.0, min(ref_total_nm * 0.12, 110.0))
    )

    # Fast lat/lon bounding box pre-filter (generous padding to handle curvature + corridor)
    aoe_corridor_nm = max(eff_corridor_nm * 1.5, 120.0) if is_cross_border_od else eff_corridor_nm
    pad_deg = (aoe_corridor_nm / 60.0) + max(2.5, (ref_total_nm / 60.0) * 0.16)
    all_ref_lats = [p[0] for p in shaped_pts]
    all_ref_lons = [p[1] for p in shaped_pts]
    min_lat_bb = min(all_ref_lats) - pad_deg
    max_lat_bb = max(all_ref_lats) + pad_deg
    if has_via:
        cos_mid = max(0.15, min(math.cos(math.radians(la)) for la in all_ref_lats))
    else:
        cos_mid = max(0.15, math.cos(math.radians(0.5 * (o_lat_f + d_lat_f))))
    lon_pad = pad_deg / cos_mid
    min_lon_bb = min(all_ref_lons) - lon_pad
    max_lon_bb = max(all_ref_lons) + lon_pad
    crosses_dateline = any(
        abs(shaped_pts[k][1] - shaped_pts[k + 1][1]) > 180.0
        for k in range(len(shaped_pts) - 1)
    )

    spatial_items = _get_spatial_index(catalog_airports)

    # Collect priced corridor candidates + unpriced fuel-capable bridge candidates + pinned stops
    # + qualifying cross-border AOE stops (for suggestions & require_customs_aoe enforcement)
    priced_candidates: List[Dict[str, Any]] = []
    bridge_candidates: List[Dict[str, Any]] = []
    pinned_records: List[Dict[str, Any]] = []
    corridor_aoe_candidates: List[Dict[str, Any]] = []
    seen_icaos: Set[str] = {origin_icao, dest_icao}

    for (
        apt, icao, f_lat, f_lon, ax, ay, az, is_public_land,
        max_any_ft, max_paved_ft, max_l_any_ft, max_l_paved_ft,
        has_paved, has_lighted,
    ) in spatial_items:
        if icao in seen_icaos:
            continue
        is_pinned = icao in pin_set or ((apt.get("faa") or "").upper().strip() in pin_set)
        if not is_pinned:
            if (
                apt.get("is_private")
                or (apt.get("facility_type") or "").strip().lower() == "private"
                or (apt.get("facility_use_code") or "").strip().upper() == "PR"
            ):
                continue
            if icao in avoid_set or ((apt.get("faa") or "").upper().strip() in avoid_set):
                continue
            if exclude_military_seaplane and not is_public_land:
                continue
            if not crosses_dateline:
                if f_lat < min_lat_bb or f_lat > max_lat_bb or f_lon < min_lon_bb or f_lon > max_lon_bb:
                    continue

            # Runway surface / lighting / length checks
            if paved_only and lighted_only:
                qual_rwy = max_l_paved_ft
                if not has_paved or not has_lighted or (eff_min_rwy > 0 and qual_rwy < eff_min_rwy):
                    continue
            elif paved_only:
                qual_rwy = max_paved_ft
                if not has_paved or (eff_min_rwy > 0 and qual_rwy < eff_min_rwy):
                    continue
            elif lighted_only:
                qual_rwy = max_l_any_ft
                if not has_lighted or (eff_min_rwy > 0 and qual_rwy < eff_min_rwy):
                    continue
            else:
                qual_rwy = max_any_ft
                if eff_min_rwy > 0 and qual_rwy < eff_min_rwy:
                    continue
        else:
            qual_rwy = max_paved_ft if paved_only else max_any_ft

        if has_via:
            along_nm, cross_nm, abs_cross = _project_onto_polyline((ax, ay, az), shaped_segs)
        else:
            along_nm, cross_nm = _project_onto_track((ax, ay, az), o_vec, n_vec, t_vec)
            abs_cross = abs(cross_nm)

        apt_country = _normalize_country(apt)
        is_entry_aoe_cand = False
        aoe_cand_rec: Optional[Dict[str, Any]] = None
        if is_cross_border_od and apt_country != origin_country:
            qual_aoe, aoe_rec = _is_apt_qualifying_aoe(
                apt,
                apt_country,
                eff_has_canpass,
                aoe_map=active_aoe_map,
                allow_seaplane=allow_seaplane_aoe,
            )
            if qual_aoe and aoe_rec is not None:
                if abs_cross <= aoe_corridor_nm and -30.0 <= along_nm <= ref_total_nm + 45.0:
                    is_entry_aoe_cand = True
                    aoe_cand_rec = aoe_rec

        in_normal_corridor = True
        if not is_pinned:
            if abs_cross > eff_corridor_nm or along_nm < -15.0 or along_nm > ref_total_nm + 15.0:
                in_normal_corridor = False
            else:
                # Avoid micro-hops right next to origin or destination
                d_o = _vec_dist_nm(*o_vec, ax, ay, az)
                d_d = _vec_dist_nm(ax, ay, az, *d_vec)
                if d_o <= 8.0 or d_d <= 8.0:
                    in_normal_corridor = False
            if not in_normal_corridor and not is_entry_aoe_cand:
                continue

        ov_price = _match_override_price(apt, eff_overrides)
        if ov_price is not None:
            apt = _apply_price_override_copy(apt, ov_price, req_fuel, req_service, now_ts)

        finfo = _best_matching_fuel_details(
            apt,
            fuel_type=req_fuel,
            service_type=req_service,
            now_ts=now_ts,
            program_discounts=eff_program_discounts,
            airport_discounts=eff_airport_discounts,
        )
        rec = {
            "apt": apt,
            "icao": icao,
            "lat": f_lat,
            "lon": f_lon,
            "vec": (ax, ay, az),
            "along_nm": along_nm,
            "cross_nm": cross_nm,
            "abs_cross": abs_cross,
            "longest_runway_ft": max_any_ft,
            "qual_rwy_ft": qual_rwy,
            "paved": has_paved,
            "lighted": has_lighted,
            "fuel": finfo,
            "is_pinned": is_pinned,
            "price_estimated": finfo["price"] is None,
            "price_simulated": ov_price is not None,
            "aoe_rec": aoe_cand_rec,
        }

        if is_entry_aoe_cand:
            corridor_aoe_candidates.append(rec)

        if is_pinned:
            seen_icaos.add(icao)
            pinned_records.append(rec)
            continue

        if not in_normal_corridor:
            continue

        if finfo["price"] is not None:
            if eff_max_age is not None:
                if finfo["age_days"] is None or finfo["age_days"] > eff_max_age:
                    continue
            seen_icaos.add(icao)
            priced_candidates.append(rec)
        elif (
            not apt.get("no_fuel_reported")
            and abs_cross <= min(eff_corridor_nm, 45.0)
            and (
                apt.get("faa_reports_fuel")
                or (apt_country == "CA" and max_any_ft >= 3000)
            )
        ):
            rec["price_estimated"] = True
            bridge_candidates.append(rec)

    # Compute origin / destination fuel details & corridor baseline price
    origin_finfo = _best_matching_fuel_details(
        origin_apt,
        fuel_type=req_fuel,
        service_type=req_service,
        now_ts=now_ts,
        program_discounts=eff_program_discounts,
        airport_discounts=eff_airport_discounts,
    )
    dest_finfo = _best_matching_fuel_details(
        dest_apt,
        fuel_type=req_fuel,
        service_type=req_service,
        now_ts=now_ts,
        program_discounts=eff_program_discounts,
        airport_discounts=eff_airport_discounts,
    )

    origin_no_fuel = bool(
        origin_finfo["price"] is None
        and not (origin_apt.get("fbos") or origin_apt.get("known_fbos"))
        and origin_apt.get("no_fuel_reported")
    )
    dest_no_fuel = bool(
        dest_finfo["price"] is None
        and not (dest_apt.get("fbos") or dest_apt.get("known_fbos"))
        and dest_apt.get("no_fuel_reported")
    )
    if origin_no_fuel:
        can_fuel_at_origin = False
    if dest_no_fuel:
        eff_dest_mode = "min_reserve"

    known_prices = [c["fuel"]["price"] for c in priced_candidates if c["fuel"]["price"] is not None]
    if origin_finfo["price"] is not None:
        known_prices.append(origin_finfo["price"])
    if dest_finfo["price"] is not None:
        known_prices.append(dest_finfo["price"])
    baseline_price = round(statistics.median(known_prices), 2) if known_prices else 6.50

    # Along-track stratified pruning: NEVER truncate globally by price!
    bin_nm = max(35.0, min(75.0, safe_leg_nm / 4.0))
    num_bins = max(1, int(math.ceil(max(1.0, ref_total_nm) / bin_nm)))
    per_bin_cap = max(4, min(10, 155 // num_bins))

    bins: Dict[int, List[Dict[str, Any]]] = {}
    for rec in priced_candidates:
        b_idx = int(max(0.0, min(ref_total_nm, rec["along_nm"])) // bin_nm)
        bins.setdefault(b_idx, []).append(rec)

    selected_candidates: List[Dict[str, Any]] = []
    selected_icaos: Set[str] = set()

    def _eff_rank_price(r: Dict[str, Any]) -> float:
        p = float(r["fuel"]["price"])
        pen = float(r["fuel"]["stale_penalty"])
        # In default "all" mode, prioritize 100LL ahead of unleaded-only stops
        ul_pen = 3.0 if (req_fuel == "all" and not r["fuel"]["is_100ll"]) else 0.0
        return p + pen + ul_pen

    for b_idx in range(num_bins + 1):
        b_items = bins.get(b_idx)
        if not b_items:
            continue
        picked: List[Dict[str, Any]] = []
        picked_ids: Set[str] = set()

        def _take(items_sorted: List[Dict[str, Any]], quota: int) -> None:
            for it in items_sorted:
                if len(picked) >= per_bin_cap or quota <= 0:
                    break
                if it["icao"] not in picked_ids:
                    picked.append(it)
                    picked_ids.add(it["icao"])
                    quota -= 1

        by_price = sorted(b_items, key=lambda r: (_eff_rank_price(r), r["abs_cross"]))
        by_center = sorted(b_items, key=lambda r: (r["abs_cross"], _eff_rank_price(r)))
        by_verified = sorted(
            b_items,
            key=lambda r: (
                0 if r["fuel"]["self_serve"] else 1,
                0 if (r["fuel"]["age_days"] is not None and r["fuel"]["age_days"] <= 30) else 1,
                _eff_rank_price(r),
            ),
        )

        cheap_quota = max(2, int(math.ceil(per_bin_cap * 0.5)))
        _take(by_price, cheap_quota)
        _take(by_center, 2)
        _take(by_verified, per_bin_cap)
        _take(by_price, per_bin_cap)

        for it in picked:
            selected_candidates.append(it)
            selected_icaos.add(it["icao"])

    # Retain any What-If overridden or per-airport discounted corridor candidates so bin caps never drop them
    if eff_overrides:
        for rec in priced_candidates:
            if rec.get("price_simulated") and rec["icao"] not in selected_icaos:
                selected_candidates.append(rec)
                selected_icaos.add(rec["icao"])
    if eff_airport_discounts:
        for rec in priced_candidates:
            if rec["fuel"].get("discount_scope") == "airport" and rec["icao"] not in selected_icaos:
                selected_candidates.append(rec)
                selected_icaos.add(rec["icao"])

    # Add pinned records
    for pr in pinned_records:
        if pr["icao"] not in selected_icaos:
            selected_candidates.append(pr)
            selected_icaos.add(pr["icao"])

    # When require_customs_aoe=True on a cross-border trip, ensure qualifying AOE airports
    # in the entry country are available as stops even if unpriced or outside strict fuel bins
    if eff_require_customs_aoe and is_cross_border_od and corridor_aoe_candidates:
        aoe_sorted = sorted(
            corridor_aoe_candidates,
            key=lambda r: (
                r["abs_cross"],
                0 if r["fuel"]["price"] is not None else 1,
                float(r["fuel"]["price"]) if r["fuel"]["price"] is not None else 999.0,
            ),
        )
        injected_aoes = 0
        for aoe_rec_item in aoe_sorted:
            if injected_aoes >= 24:
                break
            if aoe_rec_item["icao"] in selected_icaos:
                continue
            d_o_aoe = _vec_dist_nm(*o_vec, *aoe_rec_item["vec"])
            d_d_aoe = _vec_dist_nm(*aoe_rec_item["vec"], *d_vec)
            min_dest_sep = 1.0 if not dest_qualifies_aoe else 5.0
            if d_o_aoe <= 5.0 or d_d_aoe <= min_dest_sep:
                continue
            selected_candidates.append(aoe_rec_item)
            selected_icaos.add(aoe_rec_item["icao"])
            injected_aoes += 1

    # Unpriced bridge fallback ONLY if an along-track gap exceeds safe_leg_nm * 0.88
    def _inject_bridges_for_gaps() -> None:
        if not bridge_candidates:
            return
        all_along = sorted([0.0, ref_total_nm] + [c["along_nm"] for c in selected_candidates])
        gap_spans: List[Tuple[float, float]] = []
        for gi in range(len(all_along) - 1):
            if all_along[gi + 1] - all_along[gi] > safe_leg_nm * 0.88:
                gap_spans.append((all_along[gi], all_along[gi + 1]))
        if not gap_spans:
            return
        for lo_s, hi_s in gap_spans:
            in_gap = [
                b for b in bridge_candidates
                if lo_s + 10.0 <= b["along_nm"] <= hi_s - 10.0 and b["icao"] not in selected_icaos
            ]
            if not in_gap:
                continue
            # Pick evenly spaced centerline bridges across the gap
            gap_bins: Dict[int, List[Dict[str, Any]]] = {}
            step_g = max(40.0, safe_leg_nm * 0.45)
            for b in in_gap:
                gb = int((b["along_nm"] - lo_s) // step_g)
                gap_bins.setdefault(gb, []).append(b)
            for gb in sorted(gap_bins.keys()):
                best_b = min(gap_bins[gb], key=lambda r: r["abs_cross"])
                selected_candidates.append(best_b)
                selected_icaos.add(best_b["icao"])

    _inject_bridges_for_gaps()

    # Sort intermediate candidates strictly by along-track position so nodes[0..N-1] form a DAG
    selected_candidates.sort(key=lambda r: (r["along_nm"], r["abs_cross"], r["icao"]))

    origin_rwy = _extract_runway_summary(origin_apt)
    dest_rwy = _extract_runway_summary(dest_apt)
    origin_node = {
        "apt": origin_apt,
        "icao": origin_icao,
        "lat": o_lat_f,
        "lon": o_lon_f,
        "vec": o_vec,
        "along_nm": 0.0,
        "cross_nm": 0.0,
        "abs_cross": 0.0,
        "longest_runway_ft": origin_rwy[0],
        "paved": origin_rwy[4],
        "lighted": origin_rwy[5],
        "fuel": origin_finfo,
        "is_pinned": False,
        "no_fuel_reported": origin_no_fuel,
        "price_estimated": (origin_finfo["price"] is None and not origin_no_fuel),
        "price_simulated": origin_ov is not None,
    }
    dest_node = {
        "apt": dest_apt,
        "icao": dest_icao,
        "lat": d_lat_f,
        "lon": d_lon_f,
        "vec": d_vec,
        "along_nm": ref_total_nm,
        "cross_nm": 0.0,
        "abs_cross": 0.0,
        "longest_runway_ft": dest_rwy[0],
        "paved": dest_rwy[4],
        "lighted": dest_rwy[5],
        "fuel": dest_finfo,
        "is_pinned": False,
        "no_fuel_reported": dest_no_fuel,
        "price_estimated": (dest_finfo["price"] is None and not dest_no_fuel),
        "price_simulated": dest_ov is not None,
    }

    nodes = [origin_node] + selected_candidates + [dest_node]
    n_nodes = len(nodes)
    dest_idx = n_nodes - 1

    # Real pump prices vs solver prices (includes soft staleness penalty & 100LL preference)
    pump_prices: List[float] = []
    solver_prices: List[float] = []
    pin_indices: List[int] = []

    for idx, nd in enumerate(nodes):
        if nd["is_pinned"]:
            pin_indices.append(idx)
        raw_p = nd["fuel"]["price"]
        if raw_p is not None:
            p_real = float(raw_p)
            p_solv = p_real + float(nd["fuel"]["stale_penalty"])
            if req_fuel == "all" and 0 < idx < dest_idx and not nd["fuel"]["is_100ll"] and not nd["is_pinned"]:
                # Strong preference for 100LL in "all" mode unless unreachable
                p_solv += 8.0
        else:
            p_real = baseline_price
            # Unpriced bridge stops carry an uncertainty premium so priced stops win when reachable
            p_solv = baseline_price + (0.75 if 0 < idx < dest_idx else 0.0)
        pump_prices.append(round(p_real, 2))
        solver_prices.append(round(p_solv, 3))

    # Build sparse forward DAG adjacency list (only pairs with forward progress & within effective_safe_leg_nm)
    eff_avoid_restricted = bool(avoid_restricted)
    eff_avoid_moa = bool(avoid_moa)
    eff_cruise_alt_ft = _normalize_cruise_alt_ft(cruise_alt_ft)
    eff_avoid_terrain = bool(avoid_terrain)
    eff_max_ceiling_ft = _normalize_max_ceiling_ft(max_ceiling_ft)
    eff_terrain_buffer_ft = _normalize_terrain_buffer_ft(terrain_buffer_ft)
    _alt_cap_vals = [v for v in (eff_cruise_alt_ft, eff_max_ceiling_ft) if v is not None]
    eff_alt_cap_ft: Optional[int] = max(_alt_cap_vals) if _alt_cap_vals else None
    active_terrain_grid = terrain_grid if terrain_grid is not None else load_terrain_grid()
    max_allowed_terrain_ft: Optional[int] = (
        (eff_alt_cap_ft - eff_terrain_buffer_ft)
        if (eff_avoid_terrain and eff_alt_cap_ft is not None)
        else None
    )

    # Pre-filter FAA SUA polygons once for the corridor bbox (+80 NM margin) and flight altitude/type prefs
    raw_suas = (
        list(sua_airspaces)
        if sua_airspaces is not None
        else list((load_sua_data() or {}).get("airspaces") or ())
    )
    bbox_suas: List[Dict[str, Any]] = []
    if raw_suas:
        sua_pad_deg = (eff_corridor_nm + 80.0) / 60.0
        sua_min_lat = min(all_ref_lats) - sua_pad_deg
        sua_max_lat = max(all_ref_lats) + sua_pad_deg
        sua_lon_pad = sua_pad_deg / cos_mid
        sua_min_lon = min(all_ref_lons) - sua_lon_pad
        sua_max_lon = max(all_ref_lons) + sua_lon_pad
        for s in raw_suas:
            if not isinstance(s, dict):
                continue
            bb = _sua_bbox_tuple(s)
            if bb is None:
                continue
            if not crosses_dateline:
                if bb[2] < sua_min_lat or bb[0] > sua_max_lat or bb[3] < sua_min_lon or bb[1] > sua_max_lon:
                    continue
            bbox_suas.append(s)

    corridor_suas = filter_suas_for_flight(
        bbox_suas,
        avoid_restricted=eff_avoid_restricted,
        avoid_moa=eff_avoid_moa,
        cruise_alt_ft=eff_cruise_alt_ft,
    )

    vecs = [nd["vec"] for nd in nodes]
    alongs = [nd["along_nm"] for nd in nodes]

    def _get_leg_via_waypoints(u_id: int, v_id: int) -> List[Tuple[int, Dict[str, Any]]]:
        if not has_via:
            return []
        p_a = alongs[u_id]
        p_b = alongs[v_id]
        if p_b <= p_a + 1e-6:
            return []
        icao_a = nodes[u_id]["icao"]
        icao_b = nodes[v_id]["icao"]
        vec_a = vecs[u_id]
        vec_b = vecs[v_id]
        selected_vias: List[Tuple[int, Dict[str, Any]]] = []
        for wi, w in enumerate(eff_via_waypoints):
            p_w = via_progress_nm[wi]
            if not (p_a <= p_w < p_b):
                continue
            w_icao = w.get("icao")
            if w_icao and (w_icao == icao_a or w_icao == icao_b):
                continue
            wv = via_vecs[wi]
            if _vec_dist_nm(*vec_a, *wv) <= 1.0 or _vec_dist_nm(*vec_b, *wv) <= 1.0:
                continue
            selected_vias.append((wi, w))
        return selected_vias

    def _compute_leg_shaped_nm(u_id: int, v_id: int) -> float:
        leg_vias = _get_leg_via_waypoints(u_id, v_id)
        if not leg_vias:
            return _vec_dist_nm(*vecs[u_id], *vecs[v_id])
        chain_vecs = [vecs[u_id]] + [via_vecs[wi] for wi, _ in leg_vias] + [vecs[v_id]]
        total_seg = 0.0
        for ci in range(len(chain_vecs) - 1):
            total_seg += _vec_dist_nm(*chain_vecs[ci], *chain_vecs[ci + 1])
        return total_seg

    leg_avoid_cache: Dict[Tuple[int, int, bool], Dict[str, Any]] = {}

    def _route_single_subsegment(
        la1: float,
        lo1: float,
        la2: float,
        lo2: float,
        allow_lowest_pass: bool = True,
    ) -> Dict[str, Any]:
        if not corridor_suas and active_terrain_grid is None:
            straight_nm = _haversine_nm(la1, lo1, la2, lo2)
            return {
                "rerouted": False,
                "terrain_rerouted": False,
                "airspace_rerouted": False,
                "terrain_impassable": False,
                "min_required_alt_ft": None,
                "max_terrain_ft": None,
                "direct_max_terrain_ft": None,
                "path_coords": [[round(la1, 5), round(lo1, 5)], [round(la2, 5), round(lo2, 5)]],
                "dogleg_waypoints": [],
                "distance_nm": round(straight_nm, 2),
                "detour_nm": 0.0,
                "terrain_detour_nm": 0.0,
                "airspace_detour_nm": 0.0,
                "avoided_names": [],
            }
        return route_leg_around_terrain_and_suas(
            la1,
            lo1,
            la2,
            lo2,
            terrain_grid=active_terrain_grid,
            max_allowed_terrain_ft=max_allowed_terrain_ft,
            suas=corridor_suas,
            buffer_nm=2.0,
            endpoint_exempt_nm=8.0,
            terrain_buffer_ft=eff_terrain_buffer_ft,
            allow_lowest_pass_fallback=allow_lowest_pass,
        )

    def _get_exact_leg_avoidance(
        u_id: int, v_id: int, allow_lowest_pass: bool = True
    ) -> Dict[str, Any]:
        key = (u_id, v_id, allow_lowest_pass)
        cached = leg_avoid_cache.get(key)
        if cached is not None:
            return cached
        # Reuse a full lowest-pass result if already computed
        if not allow_lowest_pass:
            full_cached = leg_avoid_cache.get((u_id, v_id, True))
            if full_cached is not None:
                return full_cached
        nu = nodes[u_id]
        nv = nodes[v_id]
        lat_u, lon_u = nu["lat"], nu["lon"]
        lat_v, lon_v = nv["lat"], nv["lon"]
        leg_vias = _get_leg_via_waypoints(u_id, v_id)

        if not leg_vias:
            res = dict(_route_single_subsegment(lat_u, lon_u, lat_v, lon_v, allow_lowest_pass=allow_lowest_pass))
            res["has_via_waypoints"] = False
            res["via_waypoints"] = []
            res["turning_waypoints"] = [dict(wp) for wp in (res.get("dogleg_waypoints") or ())]
            leg_avoid_cache[key] = res
            return res

        chain: List[Tuple[float, float, Optional[Tuple[int, Dict[str, Any]]]]] = (
            [(lat_u, lon_u, None)]
            + [(w["lat"], w["lon"], (wi, w)) for wi, w in leg_vias]
            + [(lat_v, lon_v, None)]
        )
        stitched_coords: List[List[float]] = []
        agg_doglegs: List[Dict[str, Any]] = []
        agg_turnings: List[Dict[str, Any]] = []
        agg_vias: List[Dict[str, Any]] = []
        agg_avoided: List[str] = []
        seen_avoided: Set[str] = set()
        total_dist_nm = 0.0
        total_detour_nm = 0.0
        total_terrain_detour_nm = 0.0
        total_airspace_detour_nm = 0.0
        any_rerouted = False
        any_terrain_rerouted = False
        any_airspace_rerouted = False
        any_impassable = False
        max_terr_vals: List[int] = []
        direct_terr_vals: List[int] = []
        impass_reqs: List[int] = []

        for ci in range(len(chain) - 1):
            la1, lo1, _ = chain[ci]
            la2, lo2, end_via = chain[ci + 1]
            sub = _route_single_subsegment(la1, lo1, la2, lo2, allow_lowest_pass=allow_lowest_pass)
            sub_coords = sub.get("path_coords") or [[round(la1, 5), round(lo1, 5)], [round(la2, 5), round(lo2, 5)]]
            for pt in sub_coords:
                if not stitched_coords:
                    stitched_coords.append([round(float(pt[0]), 5), round(float(pt[1]), 5)])
                else:
                    prev_pt = stitched_coords[-1]
                    if abs(prev_pt[0] - float(pt[0])) > 1e-5 or abs(prev_pt[1] - float(pt[1])) > 1e-5:
                        stitched_coords.append([round(float(pt[0]), 5), round(float(pt[1]), 5)])

            for wp in sub.get("dogleg_waypoints") or ():
                wp_copy = dict(wp)
                agg_doglegs.append(wp_copy)
                agg_turnings.append(dict(wp_copy))

            if end_via is not None:
                wi, w = end_via
                via_turn = {
                    "lat": w["lat"],
                    "lon": w["lon"],
                    "label": w["label"],
                    "icao": w.get("icao"),
                    "kind": "custom_via",
                    "via_index": wi,
                }
                agg_vias.append(dict(via_turn))
                agg_turnings.append(via_turn)

            sub_dist = float(sub.get("distance_nm") or _haversine_nm(la1, lo1, la2, lo2))
            total_dist_nm += sub_dist
            total_detour_nm += float(sub.get("detour_nm") or 0.0)
            total_terrain_detour_nm += float(sub.get("terrain_detour_nm") or 0.0)
            total_airspace_detour_nm += float(sub.get("airspace_detour_nm") or 0.0)
            if sub.get("rerouted"):
                any_rerouted = True
            if sub.get("terrain_rerouted"):
                any_terrain_rerouted = True
            if sub.get("airspace_rerouted"):
                any_airspace_rerouted = True
            if sub.get("terrain_impassable"):
                any_impassable = True
                if sub.get("min_required_alt_ft") is not None:
                    impass_reqs.append(int(sub["min_required_alt_ft"]))
            if sub.get("max_terrain_ft") is not None:
                max_terr_vals.append(int(sub["max_terrain_ft"]))
            if sub.get("direct_max_terrain_ft") is not None:
                direct_terr_vals.append(int(sub["direct_max_terrain_ft"]))
            for nm in sub.get("avoided_names") or ():
                if nm and nm not in seen_avoided:
                    seen_avoided.add(nm)
                    agg_avoided.append(nm)

        res = {
            "rerouted": any_rerouted,
            "has_via_waypoints": True,
            "terrain_rerouted": any_terrain_rerouted,
            "airspace_rerouted": any_airspace_rerouted,
            "terrain_impassable": any_impassable,
            "min_required_alt_ft": max(impass_reqs) if impass_reqs else None,
            "max_terrain_ft": max(max_terr_vals) if max_terr_vals else None,
            "direct_max_terrain_ft": max(direct_terr_vals) if direct_terr_vals else None,
            "path_coords": stitched_coords,
            "dogleg_waypoints": agg_doglegs,
            "turning_waypoints": agg_turnings,
            "via_waypoints": agg_vias,
            "distance_nm": round(total_dist_nm, 2),
            "detour_nm": round(total_detour_nm, 2),
            "terrain_detour_nm": round(total_terrain_detour_nm, 2),
            "airspace_detour_nm": round(total_airspace_detour_nm, 2),
            "avoided_names": agg_avoided,
        }
        leg_avoid_cache[key] = res
        return res

    adj: List[List[Tuple[int, float, float]]] = [[] for _ in range(n_nodes)]
    node_countries = [_normalize_country(nd["apt"]) for nd in nodes]
    node_is_qualifying_aoe = [
        _is_apt_qualifying_aoe(
            nd["apt"],
            node_countries[nid],
            eff_has_canpass,
            aoe_map=active_aoe_map,
            allow_seaplane=allow_seaplane_aoe,
        )[0]
        for nid, nd in enumerate(nodes)
    ]
    burn_per_nm = eff_gph / gs_kts

    direct_edge_nm = _compute_leg_shaped_nm(0, dest_idx) if has_via else direct_nm
    da_margin = 25.0 if has_via else 15.0
    for i in range(dest_idx):
        xi, yi, zi = vecs[i]
        ai = alongs[i]
        adj_i = adj[i]
        lat_i, lon_i = nodes[i]["lat"], nodes[i]["lon"]
        country_i = node_countries[i]
        for j in range(i + 1, n_nodes):
            # Fast along-track filter before vector distance
            da = alongs[j] - ai
            if da > effective_safe_leg_nm + da_margin:
                break
            country_j = node_countries[j]
            is_border_edge = (country_i != country_j)
            if eff_require_customs_aoe and is_border_edge and not node_is_qualifying_aoe[j]:
                continue
            if (
                j != dest_idx
                and da < 5.0
                and not (nodes[i]["is_pinned"] or nodes[j]["is_pinned"])
                and not (eff_require_customs_aoe and is_border_edge and node_is_qualifying_aoe[j])
            ):
                continue
            leg_vias = _get_leg_via_waypoints(i, j) if has_via else []
            if leg_vias:
                sub_pts = (
                    [(lat_i, lon_i, (xi, yi, zi))]
                    + [(w["lat"], w["lon"], via_vecs[wi]) for wi, w in leg_vias]
                    + [(nodes[j]["lat"], nodes[j]["lon"], vecs[j])]
                )
                d_nm = sum(
                    _vec_dist_nm(*sub_pts[k][2], *sub_pts[k + 1][2])
                    for k in range(len(sub_pts) - 1)
                )
            else:
                sub_pts = None
                d_nm = _vec_dist_nm(xi, yi, zi, *vecs[j])
            if d_nm <= 0.5:
                continue
            if max_leg_nm_endurance is not None and d_nm > max_leg_nm_endurance + 1e-6:
                continue
            if d_nm * burn_per_nm + eff_taxi_climb > safe_leg_fuel + 1e-5:
                continue

            # Stage 1: SUA & terrain crossing detour penalty / exact check on direct or range-boundary edges
            lat_j, lon_j = nodes[j]["lat"], nodes[j]["lon"]
            est_detour = 0.0
            has_obstacle = False
            seg_pairs = (
                [(sub_pts[k][0], sub_pts[k][1], sub_pts[k + 1][0], sub_pts[k + 1][1]) for k in range(len(sub_pts) - 1)]
                if sub_pts is not None
                else [(lat_i, lon_i, lat_j, lon_j)]
            )
            for s_la1, s_lo1, s_la2, s_lo2 in seg_pairs:
                if corridor_suas:
                    hits = find_intersecting_suas(s_la1, s_lo1, s_la2, s_lo2, corridor_suas)
                    if hits:
                        has_obstacle = True
                        est_detour += _estimate_sua_crossing_detour_nm(hits, cos_mid)

                if (
                    eff_avoid_terrain
                    and max_allowed_terrain_ft is not None
                    and active_terrain_grid is not None
                ):
                    interior_fn = getattr(active_terrain_grid, "sample_leg_interior_max_ft", None)
                    if callable(interior_fn):
                        interior_peak = interior_fn(
                            s_la1, s_lo1, s_la2, s_lo2, endpoint_exempt_nm=8.0, step_nm=4.0
                        )
                    else:
                        interior_peak = active_terrain_grid.sample_leg_terrain(
                            s_la1, s_lo1, s_la2, s_lo2, step_nm=4.0
                        ).get("max_terrain_ft")
                    if interior_peak is not None and interior_peak > max_allowed_terrain_ft:
                        has_obstacle = True
                        est_detour += _estimate_terrain_crossing_detour_nm(
                            interior_peak, max_allowed_terrain_ft
                        )

            if has_obstacle:
                if i == 0 and j == dest_idx:
                    exact_res = _get_exact_leg_avoidance(i, j, allow_lowest_pass=False)
                    if exact_res["rerouted"]:
                        d_nm = float(exact_res["distance_nm"])
                else:
                    d_est = d_nm + est_detour
                    b_est = d_est * burn_per_nm + eff_taxi_climb
                    if (
                        (max_leg_nm_endurance is not None and d_est > max_leg_nm_endurance + 1e-6)
                        or b_est > safe_leg_fuel + 1e-5
                    ):
                        exact_res = _get_exact_leg_avoidance(i, j, allow_lowest_pass=False)
                        if exact_res["rerouted"]:
                            d_nm = float(exact_res["distance_nm"])
                    else:
                        d_nm = d_est

            if max_leg_nm_endurance is not None and d_nm > max_leg_nm_endurance + 1e-6:
                continue
            leg_burn = d_nm * burn_per_nm + eff_taxi_climb
            if leg_burn <= safe_leg_fuel + 1e-5:
                adj_i.append((j, d_nm, leg_burn))
                if i == 0 and j == dest_idx:
                    direct_edge_nm = d_nm

    # Solve semantic route options
    solutions: List[Tuple[str, str, Dict[str, Any]]] = []
    seen_paths: Set[Tuple[int, ...]] = set()

    def _add_solution(tag: str, label: str, sol: Optional[Dict[str, Any]]) -> None:
        if not sol:
            return
        pkey = tuple(sol["path"])
        if pkey in seen_paths:
            return
        seen_paths.add(pkey)
        sol["tag"] = tag
        sol["label"] = label
        solutions.append((tag, label, sol))

    # 1. Optimal Total Cost (Cheapest Total with exact tankering)
    sol_opt = _solve_pinned_sequence(
        pin_indices, n_nodes, adj, pump_prices, solver_prices,
        eff_usable, reserve_gal, eff_start_gal, can_fuel_at_origin,
        eff_dest_mode, eff_stop_min, eff_time_val, gs_kts, mode="cost",
        max_leg_nm=max_leg_nm_endurance,
    )
    _add_solution("optimal_cost", "Cheapest Total", sol_opt)

    # 2. Direct Nonstop (ALWAYS compute & include when feasible and no pins force a stop!)
    sol_direct: Optional[Dict[str, Any]] = None
    direct_burn = direct_edge_nm * burn_per_nm + eff_taxi_climb
    direct_within_endurance = (
        max_leg_nm_endurance is None or direct_edge_nm <= max_leg_nm_endurance + 1e-6
    )
    if not pin_indices and direct_within_endurance and direct_burn <= safe_leg_fuel + 1e-5:
        sol_direct = _solve_tankering_dag(
            n_nodes, adj, pump_prices, solver_prices,
            eff_usable, reserve_gal, eff_start_gal, can_fuel_at_origin,
            eff_dest_mode, eff_stop_min, eff_time_val, gs_kts,
            mode="cost", required_seq=[0, dest_idx],
            max_leg_nm=max_leg_nm_endurance,
        )
        _add_solution("direct", "Direct — Nonstop", sol_direct)

    # 3. Fastest / Fewest Stops
    sol_fastest = _solve_pinned_sequence(
        pin_indices, n_nodes, adj, pump_prices, solver_prices,
        eff_usable, reserve_gal, eff_start_gal, can_fuel_at_origin,
        eff_dest_mode, eff_stop_min, eff_time_val, gs_kts, mode="fastest",
        max_leg_nm=max_leg_nm_endurance,
    )
    _add_solution("fastest", "Fastest / Shortest", sol_fastest)

    # If optimal was direct (no intermediate stops), explicitly find best 1-stop / fuel-stop option!
    if sol_opt and len(sol_opt["path"]) == 2 and not pin_indices:
        best_stop_sol = None
        for mid in range(1, dest_idx):
            cand_sol = _solve_tankering_dag(
                n_nodes, adj, pump_prices, solver_prices,
                eff_usable, reserve_gal, eff_start_gal, can_fuel_at_origin,
                eff_dest_mode, eff_stop_min, eff_time_val, gs_kts,
                mode="cost", required_seq=[0, mid, dest_idx],
                max_leg_nm=max_leg_nm_endurance,
            )
            if cand_sol and cand_sol["total_nm"] <= ref_total_nm * 1.18 + 20.0:
                if best_stop_sol is None or cand_sol["total_fuel_cost"] < best_stop_sol["total_fuel_cost"]:
                    best_stop_sol = cand_sol
        _add_solution("fuel_stop", "Best Fuel Stop", best_stop_sol)

    # 4. 2–3 Distinct Corridor Alternatives via single-stop exclusion (<= +15% detour NM relative to ref_total_nm)
    max_alt_nm = max(ref_total_nm * 1.15 + 25.0, (sol_opt["total_nm"] * 1.15) if sol_opt else ref_total_nm * 1.2)
    base_mids = [m for m in (sol_opt["path"][1:-1] if sol_opt else []) if m not in pin_indices]
    alt_idx = 1
    excl_accum: Set[int] = set()
    for mid_to_skip in base_mids:
        if len(solutions) >= max_routes:
            break
        alt_sol = _solve_pinned_sequence(
            pin_indices, n_nodes, adj, pump_prices, solver_prices,
            eff_usable, reserve_gal, eff_start_gal, can_fuel_at_origin,
            eff_dest_mode, eff_stop_min, eff_time_val, gs_kts,
            mode="cost", excluded_nodes={mid_to_skip},
            max_leg_nm=max_leg_nm_endurance,
        )
        if alt_sol and alt_sol["total_nm"] <= max_alt_nm:
            _add_solution(f"alt_{alt_idx}", f"Alt Corridor #{alt_idx}", alt_sol)
            alt_idx += 1
        excl_accum.add(mid_to_skip)

    # Try excluding all optimal stops together for a completely disjoint corridor option
    if len(solutions) < max_routes and excl_accum:
        alt_sol = _solve_pinned_sequence(
            pin_indices, n_nodes, adj, pump_prices, solver_prices,
            eff_usable, reserve_gal, eff_start_gal, can_fuel_at_origin,
            eff_dest_mode, eff_stop_min, eff_time_val, gs_kts,
            mode="cost", excluded_nodes=excl_accum,
            max_leg_nm=max_leg_nm_endurance,
        )
        if alt_sol and alt_sol["total_nm"] <= max_alt_nm:
            _add_solution(f"alt_{alt_idx}", f"Alt Corridor #{alt_idx}", alt_sol)
            alt_idx += 1

    # If still < max_routes and direct was optimal, add top distinct 1-stop options
    if len(solutions) < max_routes and sol_opt and len(sol_opt["path"]) == 2 and not pin_indices:
        one_stops: List[Dict[str, Any]] = []
        for mid in range(1, dest_idx):
            if (0, mid, dest_idx) in seen_paths:
                continue
            cand_sol = _solve_tankering_dag(
                n_nodes, adj, pump_prices, solver_prices,
                eff_usable, reserve_gal, eff_start_gal, can_fuel_at_origin,
                eff_dest_mode, eff_stop_min, eff_time_val, gs_kts,
                mode="cost", required_seq=[0, mid, dest_idx],
                max_leg_nm=max_leg_nm_endurance,
            )
            if cand_sol and cand_sol["total_nm"] <= max_alt_nm:
                one_stops.append(cand_sol)
        one_stops.sort(key=lambda s: (s["total_fuel_cost"], s["total_nm"]))
        for os_sol in one_stops:
            if len(solutions) >= max_routes:
                break
            _add_solution(f"alt_{alt_idx}", f"Fuel Stop Alt #{alt_idx}", os_sol)
            alt_idx += 1

    if not solutions:
        endur_note = (
            f" ({eff_max_leg_hours:g}h max leg)"
            if aircraft_endurance_limited and eff_max_leg_hours is not None
            else ""
        )
        aoe_note = (
            " with a qualifying Customs Airport of Entry (AOE)"
            if (eff_require_customs_aoe and is_cross_border_od)
            else ""
        )
        return {
            "success": False,
            "error": f"No reachable fuel route found{aoe_note} within {int(round(effective_safe_leg_nm))} nm safe leg range{endur_note} with current filters.",
            "engine": "local_v2",
            "routes": [],
            "stops": [],
            "route_string": "",
            "what_if_active": bool(eff_overrides),
            "price_overrides": dict(eff_overrides),
            "discounts_active": discounts_active,
        }

    # Stage 2: Exact combined Terrain + SUA dogleg geometry, fuel/endurance verification, and tankering re-solve
    refined_solutions: List[Tuple[str, str, Dict[str, Any]]] = []
    fallback_capped: List[Tuple[str, str, Dict[str, Any]]] = []
    for tag, label, sol in solutions:
        path = sol["path"]
        leg_suas: List[Dict[str, Any]] = []
        exact_leg_nms: List[float] = []
        exact_leg_burns: List[float] = []
        exceeds_cap = False
        exact_adj: List[List[Tuple[int, float, float]]] = [[] for _ in range(n_nodes)]

        for li in range(len(path) - 1):
            u_id = path[li]
            v_id = path[li + 1]
            ls = _get_exact_leg_avoidance(u_id, v_id)
            leg_suas.append(ls)
            exact_nm = (
                float(ls["distance_nm"])
                if (ls["rerouted"] or ls.get("has_via_waypoints"))
                else _vec_dist_nm(*vecs[u_id], *vecs[v_id])
            )
            exact_burn = exact_nm * burn_per_nm + eff_taxi_climb
            exact_leg_nms.append(exact_nm)
            exact_leg_burns.append(exact_burn)
            if (
                (max_leg_nm_endurance is not None and exact_nm > max_leg_nm_endurance + 1e-6)
                or exact_burn > safe_leg_fuel + 1e-5
            ):
                exceeds_cap = True
            exact_adj[u_id].append((v_id, exact_nm, exact_burn))

        need_resync = any(ls["rerouted"] for ls in leg_suas) or any(
            abs(exact_leg_nms[li] - sol["leg_nms"][li]) > 0.05 for li in range(len(exact_leg_nms))
        )
        if need_resync:
            re_sol = None
            if not exceeds_cap:
                re_sol = _solve_tankering_dag(
                    n_nodes, exact_adj, pump_prices, solver_prices,
                    eff_usable, reserve_gal, eff_start_gal, can_fuel_at_origin,
                    eff_dest_mode, eff_stop_min, eff_time_val, gs_kts,
                    mode="cost", required_seq=path,
                    max_leg_nm=max_leg_nm_endurance,
                )
            if re_sol is not None:
                for k in (
                    "arr_fuels", "buy_gals", "leg_nms", "leg_burns",
                    "total_nm", "max_leg_nm", "flight_time_min", "stop_time_min",
                    "total_time_min", "total_burn_gal", "total_fuel_bought_gal",
                    "total_fuel_cost", "pump_cash_cost", "effective_price_per_gal",
                ):
                    sol[k] = re_sol[k]
            else:
                tot_nm = sum(exact_leg_nms)
                sol["leg_nms"] = exact_leg_nms
                sol["leg_burns"] = exact_leg_burns
                sol["total_nm"] = tot_nm
                sol["max_leg_nm"] = max(exact_leg_nms, default=0.0)
                sol["flight_time_min"] = int(round((tot_nm / gs_kts) * 60.0))
                sol["total_time_min"] = sol["flight_time_min"] + sol["stop_time_min"]
                sol["total_burn_gal"] = round(sum(exact_leg_burns), 1)

        route_avoided_names: List[str] = []
        seen_av: Set[str] = set()
        for ls in leg_suas:
            for nm in ls.get("avoided_names") or ():
                if nm and nm not in seen_av:
                    seen_av.add(nm)
                    route_avoided_names.append(nm)

        leg_peaks = [ls["max_terrain_ft"] for ls in leg_suas if ls.get("max_terrain_ft") is not None]
        impass_reqs = [
            ls["min_required_alt_ft"]
            for ls in leg_suas
            if ls.get("terrain_impassable") and ls.get("min_required_alt_ft") is not None
        ]

        sol["leg_suas"] = leg_suas
        sol["airspace_rerouted"] = any(bool(ls.get("airspace_rerouted")) for ls in leg_suas)
        sol["airspace_detour_nm"] = round(sum(float(ls.get("airspace_detour_nm") or 0.0) for ls in leg_suas), 1)
        sol["airspace_avoided_names"] = route_avoided_names
        sol["max_terrain_ft"] = max(leg_peaks) if leg_peaks else None
        sol["terrain_rerouted"] = any(bool(ls.get("terrain_rerouted")) for ls in leg_suas)
        sol["terrain_detour_nm"] = round(sum(float(ls.get("terrain_detour_nm") or 0.0) for ls in leg_suas), 1)
        sol["terrain_impassable"] = any(bool(ls.get("terrain_impassable")) for ls in leg_suas)
        sol["min_required_alt_ft"] = max(impass_reqs) if impass_reqs else None

        if exceeds_cap:
            fallback_capped.append((tag, label, sol))
        else:
            refined_solutions.append((tag, label, sol))

    solutions = refined_solutions if refined_solutions else fallback_capped

    # Sort returned routes: Cheapest Total first (with 100LL & passable-terrain priority), then cost, then NM
    def _route_sort_key(item: Tuple[str, str, Dict[str, Any]]) -> Tuple[int, int, int, float, float]:
        tag, _lbl, sol = item
        non_100ll = (
            sum(1 for m in sol["path"][1:-1] if not nodes[m]["fuel"]["is_100ll"] and not nodes[m]["is_pinned"])
            if req_fuel == "all"
            else 0
        )
        impass_pen = 1 if sol.get("terrain_impassable") else 0
        # Keep optimal_cost at idx 0
        prio = 0 if tag == "optimal_cost" else 1
        return (non_100ll, impass_pen, prio, sol["total_fuel_cost"], sol["total_nm"])

    solutions.sort(key=_route_sort_key)
    solutions = solutions[:max_routes]

    # Honest reference baselines for savings
    fastest_cost = sol_fastest["total_fuel_cost"] if sol_fastest else solutions[0][2]["total_fuel_cost"]
    direct_cost = sol_direct["total_fuel_cost"] if sol_direct else None
    origin_ref_cost = round((ref_total_nm * burn_per_nm + eff_taxi_climb) * pump_prices[0], 2)

    formatted_routes: List[Dict[str, Any]] = []
    for idx, (tag, label, sol) in enumerate(solutions):
        codes = [nodes[nid]["icao"] for nid in sol["path"]]
        detour_nm = max(0.0, sol["total_nm"] - ref_total_nm)
        detour_pct = round((detour_nm / ref_total_nm) * 100.0, 1) if ref_total_nm > 0.1 else 0.0
        sav_fastest = round(fastest_cost - sol["total_fuel_cost"], 2)
        sav_direct = round(direct_cost - sol["total_fuel_cost"], 2) if direct_cost is not None else None
        sav_origin = round(origin_ref_cost - sol["total_fuel_cost"], 2)
        stale_cnt = sum(
            1 for nid in sol["path"][1:-1]
            if nodes[nid]["fuel"]["freshness"] in ("aging", "stale") or nodes[nid]["price_estimated"]
        )
        # Legacy `savings` field: honest positive savings vs fastest/direct
        legacy_savings = max(0.0, sav_direct if sav_direct is not None else sav_fastest)

        legs_out: List[Dict[str, Any]] = []
        sol_leg_suas = sol.get("leg_suas") or []
        for li in range(len(sol["path"]) - 1):
            u_id = sol["path"][li]
            v_id = sol["path"][li + 1]
            leg_nm_f = sol["leg_nms"][li]
            leg_burn_f = sol["leg_burns"][li]
            leg_hr_exact = leg_nm_f / gs_kts
            ls = sol_leg_suas[li] if li < len(sol_leg_suas) else None
            path_coords = (
                ls["path_coords"]
                if ls
                else [
                    [round(nodes[u_id]["lat"], 5), round(nodes[u_id]["lon"], 5)],
                    [round(nodes[v_id]["lat"], 5), round(nodes[v_id]["lon"], 5)],
                ]
            )
            leg_max_terr = ls.get("max_terrain_ft") if ls else None
            leg_direct_terr = ls.get("direct_max_terrain_ft") if ls else None
            leg_terr_clr = (
                int(eff_alt_cap_ft - leg_max_terr)
                if (eff_alt_cap_ft is not None and leg_max_terr is not None)
                else None
            )
            leg_terr_impass = bool(ls.get("terrain_impassable")) if ls else False
            legs_out.append({
                "leg_index": li,
                "from_icao": nodes[u_id]["icao"],
                "to_icao": nodes[v_id]["icao"],
                "distance_nm": int(round(leg_nm_f)),
                "burn_gal": round(leg_burn_f, 1),
                "flight_time_min": int(round(leg_hr_exact * 60.0)),
                "flight_time_hr": round(leg_hr_exact, 2),
                "flight_time_label": _format_flight_time_label(leg_hr_exact),
                "endurance_capped": bool(
                    eff_max_leg_hours is not None and leg_hr_exact >= eff_max_leg_hours * 0.90
                ),
                "path_coords": path_coords,
                "leg_geometry": path_coords,
                "dogleg_waypoints": list(ls["dogleg_waypoints"]) if ls else [],
                "turning_waypoints": (
                    list(ls.get("turning_waypoints") or ls.get("dogleg_waypoints") or [])
                    if ls
                    else []
                ),
                "via_waypoints": list(ls.get("via_waypoints") or []) if ls else [],
                "airspace_avoided": list(ls["avoided_names"]) if ls else [],
                "airspace_detour_nm": round(float(ls.get("airspace_detour_nm") or 0.0), 1) if ls else 0.0,
                "airspace_rerouted": bool(ls.get("airspace_rerouted")) if ls else False,
                "max_terrain_ft": leg_max_terr,
                "direct_max_terrain_ft": leg_direct_terr,
                "terrain_clearance_ft": leg_terr_clr,
                "terrain_rerouted": bool(ls.get("terrain_rerouted")) if ls else False,
                "terrain_detour_nm": round(float(ls.get("terrain_detour_nm") or 0.0), 1) if ls else 0.0,
                "terrain_impassable": leg_terr_impass,
                "min_required_alt_ft": ls.get("min_required_alt_ft") if (ls and leg_terr_impass) else None,
            })
        longest_leg_hours = round(max((lg["flight_time_hr"] for lg in legs_out), default=0.0), 2)
        route_endurance_limited = bool(
            eff_max_leg_hours is not None
            and max_leg_nm_endurance is not None
            and max_leg_nm_endurance < fuel_safe_leg_nm
            and (sol["stops_count"] > 0 or ref_total_nm > max_leg_nm_endurance)
        )

        route_countries = sorted({_normalize_country(nodes[nid]["apt"]) for nid in sol["path"]})
        route_cross_border = len(route_countries) > 1

        route_customs_status: Optional[Dict[str, Any]] = None
        if route_cross_border:
            entry_nid: Optional[int] = None
            for nid in sol["path"][1:]:
                if _normalize_country(nodes[nid]["apt"]) != origin_country:
                    entry_nid = nid
                    break
            if entry_nid is not None:
                entry_nd = nodes[entry_nid]
                entry_apt = entry_nd["apt"]
                entry_icao = entry_nd["icao"]
                entry_country = _normalize_country(entry_apt)
                entry_aoe = _resolve_apt_customs_aoe(entry_apt, aoe_map=active_aoe_map)
                entry_is_aoe = bool(
                    entry_aoe is not None
                    and (not entry_aoe.get("seaplane_only") or allow_seaplane_aoe)
                )
                entry_canpass_only = bool(entry_aoe.get("canpass_only")) if entry_aoe else False
                entry_user_fee = bool(entry_aoe.get("user_fee")) if entry_aoe else False
                entry_aoe_label = (
                    (entry_aoe.get("label") or entry_aoe.get("aoe_label"))
                    if entry_aoe
                    else None
                )
                is_compliant = bool(entry_is_aoe and (not entry_canpass_only or eff_has_canpass))
                suggested_aoe_stops: List[Dict[str, Any]] = []
                if not is_compliant:
                    cands_for_country = [
                        c for c in corridor_aoe_candidates
                        if _normalize_country(c["apt"]) == entry_country and c["icao"] != entry_icao
                    ]
                    if not cands_for_country and entry_country != dest_country:
                        for (
                            s_apt, s_icao, s_lat, s_lon, sx, sy, sz, s_pub,
                            _s_ma, _s_mp, _s_mla, _s_mlp, _s_hp, _s_hl,
                        ) in spatial_items:
                            if s_icao in (origin_icao, dest_icao, entry_icao):
                                continue
                            if exclude_military_seaplane and not s_pub:
                                continue
                            if _normalize_country(s_apt) != entry_country:
                                continue
                            s_qual, s_aoe = _is_apt_qualifying_aoe(
                                s_apt,
                                entry_country,
                                eff_has_canpass,
                                aoe_map=active_aoe_map,
                                allow_seaplane=allow_seaplane_aoe,
                            )
                            if not s_qual or s_aoe is None:
                                continue
                            if has_via:
                                s_along, _s_cross, s_abs_cross = _project_onto_polyline((sx, sy, sz), shaped_segs)
                            else:
                                s_along, s_cross = _project_onto_track((sx, sy, sz), o_vec, n_vec, t_vec)
                                s_abs_cross = abs(s_cross)
                            if s_abs_cross <= aoe_corridor_nm and -30.0 <= s_along <= ref_total_nm + 45.0:
                                s_finfo = _best_matching_fuel_details(
                                    s_apt,
                                    fuel_type=req_fuel,
                                    service_type=req_service,
                                    now_ts=now_ts,
                                    program_discounts=eff_program_discounts,
                                    airport_discounts=eff_airport_discounts,
                                )
                                cands_for_country.append({
                                    "apt": s_apt,
                                    "icao": s_icao,
                                    "vec": (sx, sy, sz),
                                    "abs_cross": s_abs_cross,
                                    "fuel": s_finfo,
                                    "aoe_rec": s_aoe,
                                })
                    cands_for_country.sort(
                        key=lambda c: (
                            round(float(c["abs_cross"]), 2),
                            _vec_dist_nm(*c["vec"], *entry_nd["vec"]),
                            c["icao"],
                        )
                    )
                    seen_sugg: Set[str] = set()
                    for c_aoe in cands_for_country:
                        if len(suggested_aoe_stops) >= 3:
                            break
                        if c_aoe["icao"] in seen_sugg:
                            continue
                        seen_sugg.add(c_aoe["icao"])
                        c_rec = c_aoe.get("aoe_rec") or {}
                        c_price = (
                            c_aoe["fuel"]["price"]
                            if c_aoe["fuel"]["price"] is not None
                            else c_aoe["apt"].get("best_price")
                        )
                        suggested_aoe_stops.append({
                            "icao": c_aoe["icao"],
                            "name": c_aoe["apt"].get("name") or f"{c_aoe['icao']} Airport",
                            "aoe_label": c_rec.get("label") or c_rec.get("aoe_label"),
                            "dist_off_track_nm": round(float(c_aoe["abs_cross"]), 1),
                            "best_price": c_price,
                        })

                route_customs_status = {
                    "border_crossed": True,
                    "origin_country": origin_country,
                    "entry_country": entry_country,
                    "entry_icao": entry_icao,
                    "entry_name": entry_apt.get("name") or f"{entry_icao} Airport",
                    "entry_is_aoe": entry_is_aoe,
                    "entry_canpass_only": entry_canpass_only,
                    "entry_user_fee": entry_user_fee,
                    "entry_aoe_label": entry_aoe_label,
                    "compliant": is_compliant,
                    "has_canpass": eff_has_canpass,
                    "require_customs_aoe": eff_require_customs_aoe,
                    "suggested_aoe_stops": suggested_aoe_stops,
                }

        route_entry: Dict[str, Any] = {
            "idx": idx,
            "tag": tag,
            "label": label,
            "url": None,
            "route": " ".join(codes),
            "countries": route_countries,
            "cross_border": route_cross_border,
            "stops_count": sol["stops_count"],
            "total_nm": int(round(sol["total_nm"])),
            "detour_nm": int(round(detour_nm)),
            "detour_pct": detour_pct,
            "longest_leg_nm": int(round(sol["max_leg_nm"])),
            "longest_leg_hours": longest_leg_hours,
            "max_leg_hours": eff_max_leg_hours,
            "endurance_limited": route_endurance_limited,
            "airspace_rerouted": bool(sol.get("airspace_rerouted", False)),
            "airspace_detour_nm": round(float(sol.get("airspace_detour_nm") or 0.0), 1),
            "airspace_avoided_names": list(sol.get("airspace_avoided_names") or []),
            "avoid_terrain": eff_avoid_terrain,
            "max_ceiling_ft": eff_max_ceiling_ft,
            "terrain_buffer_ft": eff_terrain_buffer_ft,
            "eff_alt_cap_ft": eff_alt_cap_ft,
            "max_terrain_ft": sol.get("max_terrain_ft"),
            "terrain_rerouted": bool(sol.get("terrain_rerouted", False)),
            "terrain_detour_nm": round(float(sol.get("terrain_detour_nm") or 0.0), 1),
            "terrain_impassable": bool(sol.get("terrain_impassable", False)),
            "min_required_alt_ft": sol.get("min_required_alt_ft"),
            "via_waypoints": [dict(w) for w in eff_via_waypoints],
            "total_shaped_nm": round(ref_total_nm, 1),
            "legs": legs_out,
            "flight_time_min": sol["flight_time_min"],
            "stop_time_min": sol["stop_time_min"],
            "total_time_min": sol["total_time_min"],
            "total_burn_gal": sol["total_burn_gal"],
            "total_fuel_bought_gal": sol["total_fuel_bought_gal"],
            "total_fuel_cost": sol["total_fuel_cost"],
            "pump_cash_cost": sol["pump_cash_cost"],
            "effective_price_per_gal": sol["effective_price_per_gal"],
            "savings_vs_fastest": sav_fastest,
            "savings_vs_direct": sav_direct,
            "savings_vs_origin_price": sav_origin,
            "stale_stop_count": stale_cnt,
            # Legacy fields for backward compatibility
            "distance": f"{int(round(sol['total_nm']))} nm",
            "longest_leg": f"{int(round(sol['max_leg_nm']))} nm",
            "savings": round(legacy_savings, 2),
            "est_fuel_cost": sol["total_fuel_cost"],
            "est_fuel_gal": sol["total_burn_gal"],
        }
        if route_customs_status is not None:
            route_entry["customs_status"] = route_customs_status
        formatted_routes.append(route_entry)

    sel_idx = max(0, min(int(selected_route or 0), len(solutions) - 1))
    _sel_tag, _sel_lbl, chosen = solutions[sel_idx]
    chosen_meta = formatted_routes[sel_idx]
    chosen_path = chosen["path"]

    # Build rich stop breakdown
    stops_out: List[Dict[str, Any]] = []
    for stop_i, nid in enumerate(chosen_path):
        nd = nodes[nid]
        apt = nd["apt"]
        icao = nd["icao"]
        finfo = nd["fuel"]
        p_val = finfo["price"]
        p_used = pump_prices[nid]
        nd_no_fuel = bool(nd.get("no_fuel_reported"))
        price_str = "" if nd_no_fuel else (f"${p_val:.2f}" if p_val is not None else (f"~${p_used:.2f}" if nd["price_estimated"] else ""))
        city = apt.get("city") or ""
        state = apt.get("state") or ""
        location = f"{city}, {state}".strip(", ")

        arr_f = round(chosen["arr_fuels"][stop_i], 1)
        buy_g = 0.0 if nd_no_fuel else round(chosen["buy_gals"][stop_i], 1)
        dep_f = round(min(eff_usable, arr_f + buy_g), 1)
        stop_cost = 0.0 if (nd_no_fuel or buy_g <= 0.0) else round(buy_g * p_used, 2)

        is_first = (stop_i == 0)
        is_last = (stop_i == len(chosen_path) - 1)
        if is_last:
            fuel_action = "top_off" if (eff_dest_mode == "top_off_at_dest" and buy_g > 0.1) else "arrive"
        elif is_first:
            if buy_g <= 0.1:
                fuel_action = "depart_existing"
            elif dep_f >= eff_usable - 0.3:
                fuel_action = "tanker_full"
            else:
                fuel_action = "min_buy"
        else:
            if buy_g <= 0.1:
                fuel_action = "no_buy"
            elif dep_f >= eff_usable - 0.3:
                fuel_action = "tanker_full"
            else:
                fuel_action = "min_buy"

        dist_next_nm: Optional[int] = None
        dist_next_str: Optional[str] = None
        heading_next: Optional[str] = None
        leg_time_min: Optional[int] = None
        leg_burn_gal: Optional[float] = None
        leg_flight_time_hr: Optional[float] = None
        leg_flight_time_label: Optional[str] = None
        leg_endurance_capped = False
        leg_path_coords: Optional[List[List[float]]] = None
        leg_dogleg_wps: List[Dict[str, Any]] = []
        leg_turning_wps: List[Dict[str, Any]] = []
        leg_via_wps: List[Dict[str, Any]] = []
        leg_airspace_avoided: List[str] = []
        leg_airspace_detour_nm: float = 0.0
        leg_airspace_rerouted = False
        leg_max_terrain_ft: Optional[int] = None
        leg_direct_max_terrain_ft: Optional[int] = None
        leg_terrain_clearance_ft: Optional[int] = None
        leg_terrain_rerouted = False
        leg_terrain_detour_nm: float = 0.0
        leg_terrain_impassable = False
        leg_min_required_alt_ft: Optional[int] = None
        if not is_last:
            next_nd = nodes[chosen_path[stop_i + 1]]
            leg_nm_f = chosen["leg_nms"][stop_i]
            leg_burn_f = chosen["leg_burns"][stop_i]
            leg_hr_exact = leg_nm_f / gs_kts
            chosen_ls = (
                chosen["leg_suas"][stop_i]
                if chosen.get("leg_suas") and stop_i < len(chosen["leg_suas"])
                else None
            )
            if chosen_ls and (chosen_ls.get("rerouted") or chosen_ls.get("has_via_waypoints")) and len(chosen_ls.get("path_coords") or ()) >= 2:
                first_wp = chosen_ls["path_coords"][1]
                deg = _initial_bearing_deg(nd["lat"], nd["lon"], first_wp[0], first_wp[1])
            else:
                deg = _initial_bearing_deg(nd["lat"], nd["lon"], next_nd["lat"], next_nd["lon"])
            dist_next_nm = int(round(leg_nm_f))
            dist_next_str = f"{dist_next_nm} nm"
            heading_next = f"{deg:03d}° {_cardinal_dir(deg)}"
            leg_time_min = int(round(leg_hr_exact * 60.0))
            leg_burn_gal = round(leg_burn_f, 1)
            leg_flight_time_hr = round(leg_hr_exact, 2)
            leg_flight_time_label = _format_flight_time_label(leg_hr_exact)
            leg_endurance_capped = bool(
                eff_max_leg_hours is not None and leg_hr_exact >= eff_max_leg_hours * 0.90
            )
            if chosen_ls:
                leg_path_coords = chosen_ls["path_coords"]
                leg_dogleg_wps = list(chosen_ls["dogleg_waypoints"])
                leg_turning_wps = list(chosen_ls.get("turning_waypoints") or chosen_ls["dogleg_waypoints"])
                leg_via_wps = list(chosen_ls.get("via_waypoints") or [])
                leg_airspace_avoided = list(chosen_ls["avoided_names"])
                leg_airspace_detour_nm = round(float(chosen_ls.get("airspace_detour_nm") or 0.0), 1)
                leg_airspace_rerouted = bool(chosen_ls.get("airspace_rerouted"))
                leg_max_terrain_ft = chosen_ls.get("max_terrain_ft")
                leg_direct_max_terrain_ft = chosen_ls.get("direct_max_terrain_ft")
                leg_terrain_clearance_ft = (
                    int(eff_alt_cap_ft - leg_max_terrain_ft)
                    if (eff_alt_cap_ft is not None and leg_max_terrain_ft is not None)
                    else None
                )
                leg_terrain_rerouted = bool(chosen_ls.get("terrain_rerouted"))
                leg_terrain_detour_nm = round(float(chosen_ls.get("terrain_detour_nm") or 0.0), 1)
                leg_terrain_impassable = bool(chosen_ls.get("terrain_impassable"))
                leg_min_required_alt_ft = (
                    chosen_ls.get("min_required_alt_ft") if leg_terrain_impassable else None
                )

        # Compute detour break-even gallons for intermediate stops
        detour_be_gal: Optional[float] = None
        if not is_first and not is_last:
            prev_nid = chosen_path[stop_i - 1]
            next_nid = chosen_path[stop_i + 1]
            skip_nm = _compute_leg_shaped_nm(prev_nid, next_nid) if has_via else _vec_dist_nm(*nodes[prev_nid]["vec"], *nodes[next_nid]["vec"])
            via_nm = chosen["leg_nms"][stop_i - 1] + chosen["leg_nms"][stop_i]
            det_nm = max(0.0, via_nm - skip_nm)
            extra_burn = det_nm * burn_per_nm + eff_taxi_climb
            extra_cost = extra_burn * p_used + (eff_stop_min / 60.0) * eff_time_val
            ref_p = max(pump_prices[0], pump_prices[dest_idx], pump_prices[chosen_path[stop_i + 1]])
            if ref_p > p_used + 0.01:
                detour_be_gal = round(extra_cost / (ref_p - p_used), 1)

        stop_entry: Dict[str, Any] = {
            "stop_index": stop_i,
            "airport_code": icao,
            "airport_name": apt.get("name") or f"{icao} Airport",
            "location": location,
            "country": _normalize_country(apt),
            "lat": nd["lat"],
            "lon": nd["lon"],
            "price": price_str,
            "price_num": None if nd_no_fuel else p_val,
            "price_estimated": bool(nd["price_estimated"]) and not nd_no_fuel,
            "no_fuel_reported": nd_no_fuel,
            "price_simulated": bool(nd.get("price_simulated") or (icao in eff_overrides)),
            "fuel_label": "" if nd_no_fuel else (finfo["label"] or (req_fuel if req_fuel != "all" else "100LL")),
            "service": "" if nd_no_fuel else (finfo["service"] or ("Self-Serve" if p_val is not None else "")),
            "self_serve": False if nd_no_fuel else bool(finfo["self_serve"]),
            "fbo_name": finfo["fbo_name"],
            "fuel_source": finfo["source"] or "Local Cache",
            "price_age_days": finfo["age_days"],
            "price_freshness": finfo["freshness"],
            "confirm_count": int(apt.get("confirm_count") or 0),
            "longest_runway_ft": nd["longest_runway_ft"],
            "paved": bool(nd["paved"]),
            "lighted": bool(nd["lighted"]),
            "is_private": bool(
                apt.get("is_private")
                or (apt.get("facility_type") or "").strip().lower() == "private"
                or (apt.get("facility_use_code") or "").strip().upper() == "PR"
            ),
            "is_pinned": bool(nd["is_pinned"]),
            "arrival_fuel_gal": arr_f,
            "buy_gal": buy_g,
            "departure_fuel_gal": dep_f,
            "fuel_action": fuel_action,
            "stop_cost_usd": stop_cost,
            "distance_to_next_nm": dist_next_nm,
            "distance_to_next": dist_next_str,
            "heading_to_next": heading_next,
            "leg_time_min": leg_time_min,
            "flight_time_hr": leg_flight_time_hr,
            "flight_time_label": leg_flight_time_label,
            "endurance_capped": leg_endurance_capped,
            "leg_burn_gal": leg_burn_gal,
            "detour_breakeven_gal": detour_be_gal,
            "path_coords": leg_path_coords,
            "leg_geometry": leg_path_coords,
            "dogleg_waypoints": leg_dogleg_wps,
            "turning_waypoints": leg_turning_wps,
            "via_waypoints": leg_via_wps,
            "airspace_avoided": leg_airspace_avoided,
            "airspace_detour_nm": leg_airspace_detour_nm,
            "airspace_rerouted": leg_airspace_rerouted,
            "max_terrain_ft": leg_max_terrain_ft,
            "direct_max_terrain_ft": leg_direct_max_terrain_ft,
            "terrain_clearance_ft": leg_terrain_clearance_ft,
            "terrain_rerouted": leg_terrain_rerouted,
            "terrain_detour_nm": leg_terrain_detour_nm,
            "terrain_impassable": leg_terrain_impassable,
            "min_required_alt_ft": leg_min_required_alt_ft,
        }
        disc_savings = float(finfo.get("discount_applied") or 0.0)
        if not nd_no_fuel and not nd.get("price_simulated") and disc_savings > 0.0:
            stop_entry["retail_price"] = finfo.get("retail_price")
            stop_entry["discount_applied"] = round(disc_savings, 2)
            stop_entry["discount_label"] = finfo.get("discount_label")
            stop_entry["discount_scope"] = finfo.get("discount_scope")
        stops_out.append(stop_entry)

    # Score top ~25 corridor alternate stops with exact 1D tankering swap deltas
    chosen_set = set(chosen_path)
    corridor_cands_out: List[Dict[str, Any]] = []
    cand_pool = [
        nid for nid in range(1, dest_idx)
        if nid not in chosen_set and nodes[nid]["fuel"]["price"] is not None
    ]

    # Spread candidate evaluation evenly across the corridor (cap at 50 evaluations for <4ms speed)
    if len(cand_pool) > 50:
        cand_pool.sort(key=lambda nid: (0 if nodes[nid].get("price_simulated") else 1, solver_prices[nid], nodes[nid]["abs_cross"]))
        cand_pool = cand_pool[:50]

    for nid in cand_pool:
        nd = nodes[nid]
        if len(chosen_path) > 2:
            # Find intermediate stop slot closest along track
            best_slot = min(
                range(1, len(chosen_path) - 1),
                key=lambda s_idx: abs(nd["along_nm"] - nodes[chosen_path[s_idx]]["along_nm"]),
            )
            swapped_seq = list(chosen_path)
            swapped_seq[best_slot] = nid
            swap_slot_idx = best_slot
        else:
            # Direct route: evaluate inserting as Stop #1
            swapped_seq = [0, nid, dest_idx]
            swap_slot_idx = 1

        # Verify leg feasibility for swapped_seq using shaped or direct vector distances
        feasible = True
        temp_adj_ok = True
        seq_dist = 0.0
        local_adj: List[List[Tuple[int, float, float]]] = [[] for _ in range(n_nodes)]
        for si in range(len(swapped_seq) - 1):
            u, v = swapped_seq[si], swapped_seq[si + 1]
            d_uv = _compute_leg_shaped_nm(u, v) if has_via else _vec_dist_nm(*vecs[u], *vecs[v])
            if max_leg_nm_endurance is not None and d_uv > max_leg_nm_endurance + 1e-6:
                feasible = False
                break
            b_uv = d_uv * burn_per_nm + eff_taxi_climb
            if b_uv > safe_leg_fuel + 1e-5:
                feasible = False
                break
            seq_dist += d_uv
            local_adj[u].append((v, d_uv, b_uv))
        if not feasible or not temp_adj_ok:
            continue

        swap_sol = _solve_tankering_dag(
            n_nodes, local_adj, pump_prices, solver_prices,
            eff_usable, reserve_gal, eff_start_gal, can_fuel_at_origin,
            eff_dest_mode, eff_stop_min, eff_time_val, gs_kts,
            mode="cost", required_seq=swapped_seq,
            max_leg_nm=max_leg_nm_endurance,
        )
        if not swap_sol:
            continue

        detour_delta_nm = round(swap_sol["total_nm"] - chosen["total_nm"], 1)
        extra_min = int(swap_sol["total_time_min"] - chosen["total_time_min"])
        delta_cost = round(swap_sol["total_fuel_cost"] - chosen["total_fuel_cost"], 2)
        cand_buy_gal = (
            float(swap_sol["buy_gals"][swap_slot_idx])
            if swap_slot_idx < len(swap_sol.get("buy_gals") or ())
            else 0.0
        )
        cand_price_num = nd["fuel"]["price"]
        breakeven_price: Optional[float] = None
        if cand_price_num is not None and delta_cost is not None and cand_buy_gal > 0.5:
            be_val = round(float(cand_price_num) - (float(delta_cost) / cand_buy_gal), 2)
            if be_val > 0.0:
                breakeven_price = be_val

        cand_entry: Dict[str, Any] = {
            "icao": nd["icao"],
            "name": nd["apt"].get("name") or f"{nd['icao']} Airport",
            "country": _normalize_country(nd["apt"]),
            "lat": nd["lat"],
            "lon": nd["lon"],
            "price_num": cand_price_num,
            "price_simulated": bool(nd.get("price_simulated") or (nd["icao"] in eff_overrides)),
            "age_days": nd["fuel"]["age_days"],
            "price_freshness": nd["fuel"]["freshness"],
            "along_nm": int(round(nd["along_nm"])),
            "cross_nm": int(round(nd["abs_cross"])),
            "detour_nm": int(round(detour_delta_nm)),
            "extra_min": extra_min,
            "swap_stop_idx": swap_slot_idx,
            "buy_gal": round(cand_buy_gal, 1),
            "delta_cost_usd": delta_cost,
            "breakeven_price": breakeven_price,
            "paved": bool(nd["paved"]),
            "lighted": bool(nd["lighted"]),
            "longest_runway_ft": nd["longest_runway_ft"],
            "self_serve": bool(nd["fuel"]["self_serve"]),
        }
        cand_disc = float(nd["fuel"].get("discount_applied") or 0.0)
        if not nd.get("price_simulated") and cand_disc > 0.0:
            cand_entry["retail_price"] = nd["fuel"].get("retail_price")
            cand_entry["discount_applied"] = round(cand_disc, 2)
            cand_entry["discount_label"] = nd["fuel"].get("discount_label")
            cand_entry["discount_scope"] = nd["fuel"].get("discount_scope")
        corridor_cands_out.append(cand_entry)

    corridor_cands_out.sort(key=lambda c: (c["delta_cost_usd"], abs(c["detour_nm"])))
    corridor_cands_out = corridor_cands_out[:24]

    leg0_avail_fuel = eff_usable if can_fuel_at_origin else eff_start_gal
    leg0_fuel_max_nm = max(25.0, ((max(0.0, leg0_avail_fuel - reserve_gal - eff_taxi_climb)) / eff_gph) * gs_kts)
    leg0_max_nm = (
        min(leg0_fuel_max_nm, max_leg_nm_endurance)
        if max_leg_nm_endurance is not None
        else leg0_fuel_max_nm
    )
    if has_via:
        corridor_geometry = _build_shaped_corridor_geometry(
            shaped_segs, ref_total_nm, eff_corridor_nm, effective_safe_leg_nm, leg0_max_nm,
        )
    else:
        corridor_geometry = _build_corridor_geometry(
            o_vec, n_vec, t_vec, direct_nm, eff_corridor_nm, effective_safe_leg_nm, leg0_max_nm,
        )

    max_leg_nm_endurance_out = (
        round(max_leg_nm_endurance, 1) if max_leg_nm_endurance is not None else None
    )

    # Build simplified corridor SUAs overlay (capped at 40 closest/most relevant to the route corridor)
    chosen_avoided_set: Set[str] = set(chosen_meta.get("airspace_avoided_names") or ())
    corridor_suas_scored: List[Tuple[int, int, float, Dict[str, Any]]] = []
    for sua in bbox_suas:
        tcode = str(sua.get("type_code") or "").strip().upper()
        name = str(sua.get("name") or "").strip()
        rings = sua.get("rings") or []
        if not name or not rings:
            continue
        is_avoided = name in chosen_avoided_set
        lower_ft = int(sua.get("lower_ft") or 0)
        raw_upper = sua.get("upper_ft")
        upper_ft = int(raw_upper) if raw_upper is not None else 60000
        lower_is_agl = bool(sua.get("lower_is_agl", False))

        # Keep altitude-relevant SUAs (and always keep SUAs actively avoided by this route)
        if not is_avoided:
            if eff_cruise_alt_ft is None:
                if lower_ft >= 18000:
                    continue
            else:
                eff_floor = 0 if lower_is_agl else lower_ft
                if eff_floor > eff_cruise_alt_ft + 1000 or upper_ft < eff_cruise_alt_ft - 1000:
                    continue

        bb = _sua_bbox_tuple(sua)
        if bb is not None:
            c_lat = 0.5 * (bb[0] + bb[2])
            c_lon = 0.5 * (bb[1] + bb[3])
            c_vec = _latlon_to_ecef(c_lat, c_lon)
            if has_via:
                c_along, _c_cross, c_abs_cross = _project_onto_polyline(c_vec, shaped_segs)
            else:
                c_along, c_cross = _project_onto_track(c_vec, o_vec, n_vec, t_vec)
                c_abs_cross = abs(c_cross)
            if not is_avoided:
                if c_abs_cross > eff_corridor_nm + 80.0:
                    continue
                if c_along < -80.0 or c_along > ref_total_nm + 80.0:
                    continue
            dist_score = c_abs_cross + max(0.0, -c_along) + max(0.0, c_along - ref_total_nm)
        else:
            dist_score = 9999.0

        alt_label = str(sua.get("altitude_label") or "").strip() or format_sua_altitude_label(
            lower_ft, upper_ft, lower_is_agl=lower_is_agl
        )
        sua_country = str(sua.get("country") or "US").strip().upper() or "US"
        type_prio = 0 if tcode in ("P", "R", "CYR", "CYD") else (1 if tcode in ("MOA", "M", "CYA") else 2)
        corridor_suas_scored.append((
            0 if is_avoided else 1,
            type_prio,
            dist_score,
            {
                "name": name,
                "type_code": tcode,
                "country": sua_country,
                "lower_ft": lower_ft,
                "upper_ft": upper_ft,
                "altitude_label": alt_label,
                "avoided_by_route": is_avoided,
                "rings": rings,
            },
        ))

    corridor_suas_scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]["name"]))
    corridor_suas_out: List[Dict[str, Any]] = [item[3] for item in corridor_suas_scored[:40]]

    aircraft_out = {
        "usable_gal": round(eff_usable, 1),
        "start_gal": round(eff_start_gal, 1),
        "reserve_gal": round(reserve_gal, 1),
        "reserve_min": int(round(eff_res_min)),
        "tas_kts": int(round(eff_tas)),
        "gs_kts": int(round(gs_kts)),
        "gph": round(eff_gph, 1),
        "headwind_kts": int(round(eff_hw)),
        "fuel_safe_leg_nm": int(round(fuel_safe_leg_nm)),
        "safe_leg_nm": int(round(effective_safe_leg_nm)),
        "max_leg_hours": eff_max_leg_hours,
        "max_leg_nm_endurance": max_leg_nm_endurance_out,
        "endurance_limited": aircraft_endurance_limited,
        "cruise_alt_ft": eff_cruise_alt_ft,
        "max_ceiling_ft": eff_max_ceiling_ft,
        "eff_alt_cap_ft": eff_alt_cap_ft,
    }

    mission_out = {
        "direct_nm": round(ref_total_nm, 1),
        "total_shaped_nm": round(ref_total_nm, 1),
        "straight_direct_nm": round(direct_nm, 1),
        "via_waypoints": [dict(w) for w in eff_via_waypoints],
        "safe_leg_nm": int(round(effective_safe_leg_nm)),
        "fuel_safe_leg_nm": int(round(fuel_safe_leg_nm)),
        "max_leg_hours": eff_max_leg_hours,
        "max_leg_nm_endurance": max_leg_nm_endurance_out,
        "endurance_limited": aircraft_endurance_limited,
        "usable_gal": round(eff_usable, 1),
        "start_gal": round(eff_start_gal, 1),
        "reserve_gal": round(reserve_gal, 1),
        "reserve_min": int(round(eff_res_min)),
        "tas_kts": int(round(eff_tas)),
        "gs_kts": int(round(gs_kts)),
        "gph": round(eff_gph, 1),
        "headwind_kts": int(round(eff_hw)),
        "taxi_climb_gal": round(eff_taxi_climb, 1),
        "stop_overhead_min": int(round(eff_stop_min)),
        "time_value_per_hr": round(eff_time_val, 2),
        "can_fuel_at_origin": bool(can_fuel_at_origin),
        "dest_fuel_mode": eff_dest_mode,
        "paved_only": bool(paved_only),
        "lighted_only": bool(lighted_only),
        "min_runway_ft": eff_min_rwy,
        "max_price_age_days": eff_max_age,
        "corridor_nm": int(round(eff_corridor_nm)),
        "pin_stops": sorted(pin_set),
        "avoid_stops": sorted(avoid_set),
        "avoid_restricted": eff_avoid_restricted,
        "avoid_moa": eff_avoid_moa,
        "cruise_alt_ft": eff_cruise_alt_ft,
        "avoid_terrain": eff_avoid_terrain,
        "max_ceiling_ft": eff_max_ceiling_ft,
        "terrain_buffer_ft": eff_terrain_buffer_ft,
        "eff_alt_cap_ft": eff_alt_cap_ft,
        "require_customs_aoe": eff_require_customs_aoe,
        "has_canpass": eff_has_canpass,
    }

    chosen_countries = sorted({_normalize_country(nodes[nid]["apt"]) for nid in chosen_path})
    cross_border = len(chosen_countries) > 1

    response_payload: Dict[str, Any] = {
        "status": "ok",
        "success": True,
        "engine": "local_v2",
        "from_cache": True,
        "what_if_active": bool(eff_overrides),
        "price_overrides": dict(eff_overrides),
        "discounts_active": discounts_active,
        "origin": origin_icao,
        "destination": dest_icao,
        "origin_country": origin_country,
        "destination_country": dest_country,
        "countries": chosen_countries,
        "cross_border": cross_border,
        "require_customs_aoe": eff_require_customs_aoe,
        "has_canpass": eff_has_canpass,
        "aircraft": aircraft_out,
        "mission": mission_out,
        "selected_route_idx": sel_idx,
        "via_waypoints": [dict(w) for w in eff_via_waypoints],
        "total_shaped_nm": round(ref_total_nm, 1),
        "routes": formatted_routes,
        "stops": stops_out,
        "corridor_geometry": corridor_geometry,
        "corridor_candidates": corridor_cands_out,
        "corridor_suas": corridor_suas_out,
        "avoid_restricted": eff_avoid_restricted,
        "avoid_moa": eff_avoid_moa,
        "cruise_alt_ft": eff_cruise_alt_ft,
        "airspace_rerouted": bool(chosen_meta["airspace_rerouted"]),
        "airspace_detour_nm": chosen_meta["airspace_detour_nm"],
        "airspace_avoided_names": list(chosen_meta["airspace_avoided_names"]),
        "avoid_terrain": eff_avoid_terrain,
        "max_ceiling_ft": eff_max_ceiling_ft,
        "terrain_buffer_ft": eff_terrain_buffer_ft,
        "eff_alt_cap_ft": eff_alt_cap_ft,
        "max_terrain_ft": chosen_meta["max_terrain_ft"],
        "terrain_rerouted": bool(chosen_meta["terrain_rerouted"]),
        "terrain_detour_nm": chosen_meta["terrain_detour_nm"],
        "terrain_impassable": bool(chosen_meta["terrain_impassable"]),
        "min_required_alt_ft": chosen_meta["min_required_alt_ft"],
        # Legacy top-level fields preserved for compatibility
        "range_nm": int(round(effective_safe_leg_nm)),
        "speed_kts": int(round(gs_kts)),
        "gph": round(eff_gph, 1),
        "fuel_type": req_fuel,
        "service_type": service_type,
        "min_runway_ft": eff_min_rwy,
        "route_string": chosen_meta["route"],
        "total_distance": chosen_meta["distance"],
        "longest_leg": chosen_meta["longest_leg"],
        "savings": chosen_meta["savings"],
        "est_fuel_cost": chosen_meta["est_fuel_cost"],
        "est_fuel_gal": chosen_meta["est_fuel_gal"],
    }
    if chosen_meta.get("customs_status") is not None:
        response_payload["customs_status"] = chosen_meta["customs_status"]
    return response_payload


# Convenience aliases
plan_optimal_fuel_route = compute_local_route
plan_optimal_route = compute_local_route
