#!/usr/bin/env python3
"""
faa_sua.py
100% stdlib FAA Special Use Airspace (SUA) ingester, 3D altitude filter, and
pure-Python dogleg avoidance router for AvGas Map (Phase D1).

Data source: Official FAA AIS ArcGIS FeatureServer (Special_Use_Airspace).
Zero external geospatial dependencies (no shapely/pyproj/scipy).
"""

from __future__ import annotations

import heapq
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)

try:
    from .airnav_client import (
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
        validate_allowed_https_url,
    )
    from .build_airport_database import DATA_DIR
    from .faa_nasr import _fallback_nasr_cycle, get_local_nasr_meta
except ImportError:
    from airnav_client import (
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
        validate_allowed_https_url,
    )
    from build_airport_database import DATA_DIR
    from faa_nasr import _fallback_nasr_cycle, get_local_nasr_meta

SUA_QUERY_URL = (
    "https://services6.arcgis.com/ssFJjBXIUyZDrSYZ/arcgis/rest/services/"
    "Special_Use_Airspace/FeatureServer/0/query"
)
ALLOWED_SUA_HOSTS = frozenset({"services6.arcgis.com"})
MAX_SUA_PAGE_BYTES = 30 * 1024 * 1024  # 30 MB per page
MAX_SUA_PAGES = 20
SUA_PAGE_SIZE = 500
SUA_USER_AGENT = "AvGas-Map/4.11"
SUA_FILENAME = "faa_sua.json"
CA_SUA_FILENAME = "ca_sua.json"
SUA_SOURCE_LABEL = "FAA AIS Special Use Airspace"
SUA_FRESH_TTL_SECONDS = 28 * 86400  # 28-day AIRAC cadence
_EARTH_RADIUS_NM = 3440.065

RESTRICTED_TYPE_CODES = frozenset({"P", "R", "W", "CYR", "CYD"})
MOA_ADVISORY_TYPE_CODES = frozenset({"MOA", "M", "CYA"})

_NUM_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)")
_FL_RE = re.compile(r"^FL\s*([0-9]+(?:\.[0-9]+)?)$")

# Thread-safe in-memory cache keyed by ((us_path, mtime_ns, size), (ca_path, mtime_ns, size))
_SUA_CACHE_LOCK = threading.Lock()
_SUA_CACHE_KEY: Optional[Tuple[Any, ...]] = None
_SUA_CACHE_DATA: Optional[Dict[str, Any]] = None


def get_sua_path(data_dir: Optional[str] = None) -> str:
    """Return path to <data_dir>/faa_sua.json."""
    resolved = data_dir or DATA_DIR
    return os.path.join(resolved, SUA_FILENAME)


def get_ca_sua_path(data_dir: Optional[str] = None) -> str:
    """Return path to <data_dir>/ca_sua.json."""
    resolved = data_dir or DATA_DIR
    return os.path.join(resolved, CA_SUA_FILENAME)


def clear_sua_cache() -> None:
    """Clear the in-memory SUA dataset cache (e.g. for tests or post-sync reload)."""
    global _SUA_CACHE_KEY, _SUA_CACHE_DATA
    with _SUA_CACHE_LOCK:
        _SUA_CACHE_KEY = None
        _SUA_CACHE_DATA = None


def _empty_sua_payload() -> Dict[str, Any]:
    return {
        "effective_date": None,
        "fetched_at": None,
        "ca_generated_at": None,
        "source": SUA_SOURCE_LABEL,
        "us_count": 0,
        "ca_count": 0,
        "count": 0,
        "airspaces": [],
    }


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = phi2 - phi1
    d_lam = math.radians(lon2 - lon1)
    sin_dp = math.sin(d_phi * 0.5)
    sin_dl = math.sin(d_lam * 0.5)
    a = sin_dp * sin_dp + math.cos(phi1) * math.cos(phi2) * sin_dl * sin_dl
    a = max(0.0, min(1.0, a))
    return 2.0 * _EARTH_RADIUS_NM * math.asin(math.sqrt(a))


def parse_sua_altitude_ft(
    val: Any,
    uom: Any = None,
    code: Any = None,
    *,
    default_ft: int = 0,
) -> Tuple[int, bool]:
    """
    Parse FAA AIS SUA altitude fields into (altitude_ft, is_agl).

    Handles:
      - SFC / SURFACE / GND / 0 -> (0, is_agl)
      - UNL / UNLIMITED -> (60000, False)
      - FL in uom, code, or "FL180" string -> (int * 100, False)
      - Numeric feet (int/float/string with commas or FT/MSL/AGL suffix) -> (int(round(val)), is_agl)
      - AGL flag detected via code/uom/val ("AGL") -> is_agl = True
    """
    s_val = str(val).strip().upper() if val is not None else ""
    s_uom = str(uom).strip().upper() if uom is not None else ""
    s_code = str(code).strip().upper() if code is not None else ""

    is_agl = ("AGL" in s_code) or ("AGL" in s_uom) or ("AGL" in s_val)

    # Surface
    if s_val in ("SFC", "SURFACE", "GND", "GROUND") or s_code in ("SFC", "SURFACE", "GND", "GROUND"):
        return 0, False

    # Unlimited
    if (
        s_val in ("UNL", "UNLIMITED", "UNLTD")
        or s_code in ("UNL", "UNLIMITED", "UNLTD")
        or s_uom in ("UNL", "UNLIMITED", "UNLTD")
    ):
        return 60000, False

    # Explicit "FL180" string in value
    m_fl = _FL_RE.match(s_val)
    if m_fl:
        try:
            return int(round(float(m_fl.group(1)) * 100.0)), False
        except (TypeError, ValueError):
            pass

    # Extract numeric component from val
    num: Optional[float] = None
    if s_val:
        m_num = _NUM_RE.search(s_val.replace(",", ""))
        if m_num:
            try:
                num = float(m_num.group(1))
            except (TypeError, ValueError):
                num = None

    if num is None:
        return int(default_ft), bool(is_agl and default_ft > 0)

    # Flight Level via uom/code ("FL", or "STD" with < 1000 value like 180/240/600)
    if s_uom == "FL" or s_code == "FL" or (s_code == "STD" and s_uom != "FT" and num < 1000.0):
        return int(round(num * 100.0)), False

    alt_ft = int(round(num))
    if alt_ft <= 0:
        return 0, False
    return alt_ft, is_agl


def format_sua_altitude_label(
    lower_ft: int,
    upper_ft: int,
    *,
    lower_is_agl: bool = False,
    upper_is_agl: bool = False,
    lower_val: Any = None,
    lower_uom: Any = None,
    lower_code: Any = None,
    upper_val: Any = None,
    upper_uom: Any = None,
    upper_code: Any = None,
) -> str:
    """Build a concise human-readable aviation altitude band label, e.g. 'SFC – FL200'."""
    luom = str(lower_uom or "").strip().upper()
    lcode = str(lower_code or "").strip().upper()
    lval = str(lower_val or "").strip().upper()
    uuom = str(upper_uom or "").strip().upper()
    ucode = str(upper_code or "").strip().upper()
    uval = str(upper_val or "").strip().upper()

    low_is_fl = (
        not lower_is_agl
        and lower_ft >= 18000
        and (lower_ft % 100 == 0)
        and (luom == "FL" or lcode in ("FL", "STD") or lval.startswith("FL") or lower_ft >= 18000)
    )
    if lower_ft <= 0:
        low_str = "SFC"
    elif low_is_fl:
        low_str = f"FL{lower_ft // 100}"
    elif lower_is_agl:
        low_str = f"{lower_ft:,}' AGL"
    else:
        low_str = f"{lower_ft:,}'"

    high_is_unl = (
        upper_ft >= 60000
        or uval in ("UNL", "UNLIMITED", "UNLTD")
        or ucode in ("UNL", "UNLIMITED", "UNLTD")
    )
    high_is_fl = (
        not high_is_unl
        and not upper_is_agl
        and upper_ft >= 18000
        and (upper_ft % 100 == 0)
        and (uuom == "FL" or ucode in ("FL", "STD") or uval.startswith("FL") or upper_ft >= 18000)
    )
    if high_is_unl:
        high_str = "UNL"
    elif high_is_fl:
        high_str = f"FL{upper_ft // 100}"
    elif upper_is_agl:
        high_str = f"{upper_ft:,}' AGL"
    else:
        high_str = f"{upper_ft:,}' MSL"

    return f"{low_str} – {high_str}"


def _point_line_dist_sq(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> float:
    """Squared perpendicular distance from point (px, py) to segment (ax, ay)-(bx, by)."""
    dx = bx - ax
    dy = by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-18:
        ex = px - ax
        ey = py - ay
        return ex * ex + ey * ey
    t = ((px - ax) * dx + (py - ay) * dy) / seg_len_sq
    if t <= 0.0:
        cx, cy = ax, ay
    elif t >= 1.0:
        cx, cy = bx, by
    else:
        cx = ax + t * dx
        cy = ay + t * dy
    ex = px - cx
    ey = py - cy
    return ex * ex + ey * ey


def _dp_simplify_open(pts: Sequence[Tuple[float, float]], tol: float) -> List[Tuple[float, float]]:
    """Iterative Douglas-Peucker simplification for an open polyline."""
    n = len(pts)
    if n <= 2 or tol <= 0.0:
        return list(pts)
    tol_sq = tol * tol
    keep = [False] * n
    keep[0] = True
    keep[n - 1] = True
    stack: List[Tuple[int, int]] = [(0, n - 1)]

    while stack:
        lo, hi = stack.pop()
        if hi - lo <= 1:
            continue
        ax, ay = pts[lo]
        bx, by = pts[hi]
        max_d2 = -1.0
        far_i = -1
        for i in range(lo + 1, hi):
            px, py = pts[i]
            d2 = _point_line_dist_sq(px, py, ax, ay, bx, by)
            if d2 > max_d2:
                max_d2 = d2
                far_i = i
        if far_i != -1 and max_d2 > tol_sq:
            keep[far_i] = True
            stack.append((lo, far_i))
            stack.append((far_i, hi))

    return [pts[i] for i in range(n) if keep[i]]


def simplify_ring_dp(
    ring: Sequence[Sequence[float]],
    tolerance_deg: float = 0.008,
) -> List[List[float]]:
    """
    Simplify a polygon outer ring in [lat, lon] order using Douglas-Peucker.
    Splits closed rings at the farthest vertex from ring[0] so hull shape is preserved.
    Returns a closed ring with >= 4 points (coordinates rounded to 4 decimals), or [] if degenerate.
    """
    if not ring or len(ring) < 3:
        return []

    raw_pts: List[Tuple[float, float]] = []
    for coord in ring:
        if not isinstance(coord, (list, tuple)) or len(coord) < 2:
            continue
        try:
            lat = float(coord[0])
            lon = float(coord[1])
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(lat) and math.isfinite(lon)):
            continue
        if not raw_pts or abs(lat - raw_pts[-1][0]) > 1e-9 or abs(lon - raw_pts[-1][1]) > 1e-9:
            raw_pts.append((lat, lon))

    if len(raw_pts) >= 2 and abs(raw_pts[0][0] - raw_pts[-1][0]) <= 1e-9 and abs(raw_pts[0][1] - raw_pts[-1][1]) <= 1e-9:
        raw_pts.pop()

    n = len(raw_pts)
    if n < 3:
        return []

    if n <= 4 or tolerance_deg <= 0.0:
        simplified = raw_pts
    else:
        lat0, lon0 = raw_pts[0]
        far_i = 1
        max_d2 = -1.0
        for i in range(1, n):
            dlat = raw_pts[i][0] - lat0
            dlon = raw_pts[i][1] - lon0
            d2 = dlat * dlat + dlon * dlon
            if d2 > max_d2:
                max_d2 = d2
                far_i = i
        half1 = _dp_simplify_open(raw_pts[: far_i + 1], tolerance_deg)
        half2 = _dp_simplify_open(raw_pts[far_i:] + [raw_pts[0]], tolerance_deg)
        simplified = half1[:-1] + half2[:-1]

    if len(simplified) < 3:
        simplified = [raw_pts[0], raw_pts[n // 3], raw_pts[(2 * n) // 3]]

    out: List[List[float]] = []
    for lat, lon in simplified:
        pt = [round(lat, 4), round(lon, 4)]
        if not out or pt != out[-1]:
            out.append(pt)

    if len(out) >= 2 and out[-1] == out[0]:
        out.pop()
    if len(out) < 3:
        # Try preserving distinct rounded vertices from original ring
        fallback_out: List[List[float]] = []
        for lat, lon in raw_pts:
            pt = [round(lat, 4), round(lon, 4)]
            if pt not in fallback_out:
                fallback_out.append(pt)
            if len(fallback_out) >= 3:
                break
        if len(fallback_out) < 3:
            return []
        out = fallback_out

    out.append([out[0][0], out[0][1]])
    return out


def _compute_rings_bbox(rings: Sequence[Sequence[Sequence[float]]]) -> Optional[List[float]]:
    """Compute [min_lat, min_lon, max_lat, max_lon] across a list of [lat, lon] rings."""
    min_lat = float("inf")
    min_lon = float("inf")
    max_lat = float("-inf")
    max_lon = float("-inf")
    found = False
    for ring in rings:
        for pt in ring:
            if len(pt) < 2:
                continue
            lat, lon = float(pt[0]), float(pt[1])
            if lat < min_lat:
                min_lat = lat
            if lat > max_lat:
                max_lat = lat
            if lon < min_lon:
                min_lon = lon
            if lon > max_lon:
                max_lon = lon
            found = True
    if not found:
        return None
    return [round(min_lat, 4), round(min_lon, 4), round(max_lat, 4), round(max_lon, 4)]


def _get_sua_bbox(sua: Dict[str, Any]) -> Optional[Tuple[float, float, float, float]]:
    """Return (min_lat, min_lon, max_lat, max_lon) from sua['bbox'] or compute from rings."""
    bb = sua.get("bbox")
    if isinstance(bb, (list, tuple)) and len(bb) == 4:
        try:
            return float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
        except (TypeError, ValueError):
            pass
    computed = _compute_rings_bbox(sua.get("rings") or ())
    if computed is None:
        return None
    return computed[0], computed[1], computed[2], computed[3]


def _extract_geojson_outer_rings(geometry: Any, tolerance_deg: float = 0.008) -> List[List[List[float]]]:
    """Convert GeoJSON Polygon / MultiPolygon ([lon, lat]) to simplified [lat, lon] outer rings."""
    if not isinstance(geometry, dict):
        return []
    gtype = (geometry.get("type") or "").strip()
    coords = geometry.get("coordinates")
    if not coords or not isinstance(coords, list):
        return []

    raw_outer_rings: List[Sequence[Sequence[Any]]] = []
    if gtype == "Polygon":
        if coords and isinstance(coords[0], list):
            raw_outer_rings.append(coords[0])
    elif gtype == "MultiPolygon":
        for poly in coords:
            if isinstance(poly, list) and poly and isinstance(poly[0], list):
                raw_outer_rings.append(poly[0])
    else:
        return []

    rings_out: List[List[List[float]]] = []
    for raw_ring in raw_outer_rings:
        latlon_ring: List[List[float]] = []
        for c in raw_ring:
            if isinstance(c, (list, tuple)) and len(c) >= 2:
                try:
                    lon = float(c[0])
                    lat = float(c[1])
                except (TypeError, ValueError):
                    continue
                if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
                    latlon_ring.append([lat, lon])
        simplified = simplify_ring_dp(latlon_ring, tolerance_deg=tolerance_deg)
        if len(simplified) >= 4:
            rings_out.append(simplified)
    return rings_out


def _parse_geojson_feature(feature: Dict[str, Any], tolerance_deg: float = 0.008) -> Optional[Dict[str, Any]]:
    """Parse one FAA AIS ArcGIS GeoJSON feature into our compact SUA record format."""
    if not isinstance(feature, dict):
        return None
    props = feature.get("properties")
    if not isinstance(props, dict):
        return None

    type_code = str(props.get("TYPE_CODE") or "").strip().upper()
    if type_code not in ("P", "R", "MOA", "W"):
        return None

    name = str(props.get("NAME") or "").strip()
    if not name:
        return None

    rings = _extract_geojson_outer_rings(feature.get("geometry"), tolerance_deg=tolerance_deg)
    if not rings:
        return None

    bbox = _compute_rings_bbox(rings)
    if bbox is None:
        return None

    lower_val = props.get("LOWER_VAL")
    lower_uom = props.get("LOWER_UOM")
    lower_code = props.get("LOWER_CODE")
    upper_val = props.get("UPPER_VAL")
    upper_uom = props.get("UPPER_UOM")
    upper_code = props.get("UPPER_CODE")

    lower_ft, lower_is_agl = parse_sua_altitude_ft(lower_val, lower_uom, lower_code, default_ft=0)
    upper_ft, upper_is_agl = parse_sua_altitude_ft(upper_val, upper_uom, upper_code, default_ft=60000)
    if upper_ft < lower_ft and not lower_is_agl:
        upper_ft = max(lower_ft, upper_ft)

    alt_label = format_sua_altitude_label(
        lower_ft,
        upper_ft,
        lower_is_agl=lower_is_agl,
        upper_is_agl=upper_is_agl,
        lower_val=lower_val,
        lower_uom=lower_uom,
        lower_code=lower_code,
        upper_val=upper_val,
        upper_uom=upper_uom,
        upper_code=upper_code,
    )

    state = str(props.get("STATE") or "").strip().upper()
    times_of_use = str(props.get("TIMESOFUSE") or "").strip()

    return {
        "name": name,
        "type_code": type_code,
        "lower_ft": int(lower_ft),
        "upper_ft": int(upper_ft),
        "lower_is_agl": bool(lower_is_agl),
        "altitude_label": alt_label,
        "state": state,
        "country": "US",
        "times_of_use": times_of_use,
        "bbox": bbox,
        "rings": rings,
    }


def _atomic_write_json(dest_path: str, payload: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(parent, exist_ok=True)
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(prefix=".sua_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _parse_iso_ts_simple(val: Any) -> Optional[float]:
    if not val or not isinstance(val, str):
        return None
    try:
        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def sync_faa_sua_data(
    data_dir: str = DATA_DIR,
    force: bool = False,
    *,
    tolerance_deg: float = 0.008,
    timeout: int = 30,
) -> Dict[str, Any]:
    """
    Sync FAA Special Use Airspace (P, R, MOA, W) polygons from the official FAA AIS
    ArcGIS FeatureServer and write atomically to <data_dir>/faa_sua.json.

    When force=False and an existing faa_sua.json matches the current 28-day cycle
    and was fetched within 28 days, returns existing metadata without hitting the network.
    """
    dest_path = get_sua_path(data_dir)
    now_dt = datetime.now(timezone.utc)
    now_ts = time.time()

    nasr_meta = get_local_nasr_meta(data_dir)
    active_eff = nasr_meta.get("effective_date") or _fallback_nasr_cycle(now_dt)[0]

    if not force and os.path.isfile(dest_path):
        existing = load_sua_data(data_dir=data_dir, force_reload=False)
        existing_count = int(existing.get("us_count", existing.get("count") or 0))
        existing_eff = existing.get("effective_date")
        fetched_ts = _parse_iso_ts_simple(existing.get("fetched_at"))
        is_recent = fetched_ts is not None and (now_ts - fetched_ts) < SUA_FRESH_TTL_SECONDS
        if existing_count > 0 and is_recent and (not active_eff or existing_eff == active_eff):
            return {
                "updated": False,
                "reason": "already_current",
                "effective_date": existing_eff,
                "fetched_at": existing.get("fetched_at"),
                "count": existing_count,
                "path": dest_path,
            }

    headers = {
        "User-Agent": SUA_USER_AGENT,
        "Accept": "application/geo+json, application/json",
    }

    airspaces: List[Dict[str, Any]] = []
    offset = 0
    pages_fetched = 0

    for _page in range(MAX_SUA_PAGES):
        params = {
            "where": "TYPE_CODE IN ('P','R','MOA','W')",
            "outFields": "NAME,TYPE_CODE,UPPER_VAL,UPPER_UOM,UPPER_CODE,LOWER_VAL,LOWER_UOM,LOWER_CODE,STATE,TIMESOFUSE",
            "outSR": "4326",
            "f": "geojson",
            "resultRecordCount": str(SUA_PAGE_SIZE),
            "resultOffset": str(offset),
        }
        url = f"{SUA_QUERY_URL}?{urllib.parse.urlencode(params)}"
        validated_url = validate_allowed_https_url(url, ALLOWED_SUA_HOSTS)
        req = urllib.request.Request(validated_url, headers=headers)

        with _urlopen_with_ssl_fallback(req, timeout=timeout, allowed_hosts=ALLOWED_SUA_HOSTS) as resp:
            raw_bytes = _read_response_bounded(resp, MAX_SUA_PAGE_BYTES)

        payload = json.loads(raw_bytes.decode("utf-8", errors="ignore"))
        if not isinstance(payload, dict):
            raise RuntimeError("Unexpected non-object response from FAA AIS SUA FeatureServer.")
        if "error" in payload and payload["error"]:
            raise RuntimeError(f"FAA AIS SUA API error: {payload['error']}")

        features = payload.get("features")
        if not isinstance(features, list):
            features = []

        pages_fetched += 1
        for feat in features:
            rec = _parse_geojson_feature(feat, tolerance_deg=tolerance_deg)
            if rec is not None:
                airspaces.append(rec)

        exceeded = bool(
            payload.get("exceededTransferLimit")
            or (
                isinstance(payload.get("properties"), dict)
                and payload["properties"].get("exceededTransferLimit")
            )
        )
        if len(features) < SUA_PAGE_SIZE or not exceeded:
            break
        offset += len(features)

    # Deterministic ordering: P, R, MOA, W, then by name
    type_order = {"P": 0, "R": 1, "MOA": 2, "W": 3}
    airspaces.sort(key=lambda s: (type_order.get(s["type_code"], 9), s["name"], s["lower_ft"]))

    fetched_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    out_doc: Dict[str, Any] = {
        "effective_date": active_eff,
        "fetched_at": fetched_iso,
        "source": SUA_SOURCE_LABEL,
        "count": len(airspaces),
        "airspaces": airspaces,
    }
    _atomic_write_json(dest_path, out_doc)
    clear_sua_cache()

    return {
        "updated": True,
        "effective_date": active_eff,
        "fetched_at": fetched_iso,
        "source": SUA_SOURCE_LABEL,
        "count": len(airspaces),
        "pages_fetched": pages_fetched,
        "path": dest_path,
    }


def _stat_sig(path: str) -> Tuple[str, int, int]:
    try:
        st = os.stat(path)
        return (path, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (path, 0, 0)


def _normalize_loaded_airspaces(
    raw_list: Sequence[Any],
    default_country: str,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in raw_list or ():
        if not isinstance(item, dict):
            continue
        if item.get("country"):
            out.append(item)
        else:
            copied = dict(item)
            copied["country"] = default_country
            out.append(copied)
    return out


def load_sua_data(
    data_dir: str = DATA_DIR,
    force_reload: bool = False,
    *,
    directory: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Load cached FAA SUA polygons (<dir>/faa_sua.json) merged automatically with
    Canadian Class F Special Use Airspace (<dir>/ca_sua.json) when present, using a
    thread-safe in-memory cache keyed by both files' (abs_path, mtime_ns, size).
    Returns an empty payload gracefully when both files are missing or unreadable.
    """
    global _SUA_CACHE_KEY, _SUA_CACHE_DATA
    resolved_dir = directory if directory is not None else data_dir
    us_path = os.path.abspath(get_sua_path(resolved_dir))
    ca_path = os.path.abspath(get_ca_sua_path(resolved_dir))

    us_sig = _stat_sig(us_path)
    ca_sig = _stat_sig(ca_path)
    if us_sig[2] == 0 and ca_sig[2] == 0:
        return _empty_sua_payload()

    cache_key = (us_sig, ca_sig)
    if not force_reload:
        with _SUA_CACHE_LOCK:
            if _SUA_CACHE_KEY == cache_key and _SUA_CACHE_DATA is not None:
                return _SUA_CACHE_DATA

    us_doc: Optional[Dict[str, Any]] = None
    us_airspaces: List[Dict[str, Any]] = []
    if us_sig[2] > 0:
        try:
            with open(us_path, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
            if isinstance(parsed, dict) and isinstance(parsed.get("airspaces"), list):
                us_doc = parsed
                us_airspaces = _normalize_loaded_airspaces(parsed["airspaces"], "US")
        except Exception as exc:
            logger.warning("Failed to read FAA SUA data from %s: %s", us_path, exc)

    ca_doc: Optional[Dict[str, Any]] = None
    ca_airspaces: List[Dict[str, Any]] = []
    if ca_sig[2] > 0:
        try:
            with open(ca_path, "r", encoding="utf-8") as fh:
                parsed_ca = json.load(fh)
            if isinstance(parsed_ca, dict) and isinstance(parsed_ca.get("airspaces"), list):
                ca_doc = parsed_ca
                ca_airspaces = _normalize_loaded_airspaces(parsed_ca["airspaces"], "CA")
        except Exception as exc:
            logger.warning("Failed to read Canadian Class F SUA data from %s: %s", ca_path, exc)

    if not us_airspaces and not ca_airspaces and us_doc is None and ca_doc is None:
        return _empty_sua_payload()

    merged = us_airspaces + ca_airspaces
    ca_gen = (ca_doc or {}).get("generated_at") or (ca_doc or {}).get("fetched_at")
    source_label = (us_doc or {}).get("source") or SUA_SOURCE_LABEL
    if ca_airspaces:
        ca_src = (ca_doc or {}).get("source") or "NAV CANADA DAH"
        source_label = f"{source_label} + {ca_src}" if us_airspaces else ca_src

    data: Dict[str, Any] = {
        "effective_date": (us_doc or {}).get("effective_date"),
        "fetched_at": (us_doc or {}).get("fetched_at") or ca_gen,
        "ca_generated_at": ca_gen,
        "source": source_label,
        "us_count": len(us_airspaces),
        "ca_count": len(ca_airspaces),
        "count": len(merged),
        "airspaces": merged,
    }

    with _SUA_CACHE_LOCK:
        _SUA_CACHE_KEY = cache_key
        _SUA_CACHE_DATA = data
        return _SUA_CACHE_DATA


def get_local_sua_meta(data_dir: str = DATA_DIR) -> Dict[str, Any]:
    """Return lightweight metadata (effective_date, fetched_at, counts) for local SUA datasets."""
    data = load_sua_data(data_dir=data_dir, force_reload=False)
    return {
        "effective_date": data.get("effective_date"),
        "fetched_at": data.get("fetched_at"),
        "ca_generated_at": data.get("ca_generated_at"),
        "source": data.get("source") or SUA_SOURCE_LABEL,
        "us_count": int(data.get("us_count") or 0),
        "ca_count": int(data.get("ca_count") or 0),
        "count": int(data.get("count") or len(data.get("airspaces") or ())),
    }


def active_sua_types(
    avoid_restricted: bool = True,
    avoid_moa: bool = False,
) -> Set[str]:
    """
    Return the active SUA/Class-F type codes for the given avoidance preferences:
      - avoid_restricted=True -> {'P', 'R', 'W', 'CYR', 'CYD'}
      - avoid_moa=True        -> {'MOA', 'M', 'CYA'}
    """
    allowed: Set[str] = set()
    if avoid_restricted:
        allowed.update(RESTRICTED_TYPE_CODES)
    if avoid_moa:
        allowed.update(MOA_ADVISORY_TYPE_CODES)
    return allowed


def polygon_matches_filter(
    sua: Dict[str, Any],
    avoid_restricted: bool = True,
    avoid_moa: bool = False,
    cruise_alt_ft: Optional[int] = None,
    *,
    allowed_types: Optional[Set[str]] = None,
) -> bool:
    """Return True if a single SUA / Canadian Class F polygon matches type and 3D altitude filters."""
    if not isinstance(sua, dict):
        return False
    types = allowed_types if allowed_types is not None else active_sua_types(
        avoid_restricted=avoid_restricted, avoid_moa=avoid_moa
    )
    if not types:
        return False
    tcode = str(sua.get("type_code") or "").strip().upper()
    if tcode not in types:
        return False
    rings = sua.get("rings")
    if not rings or not isinstance(rings, list):
        return False

    lower_ft = int(sua.get("lower_ft") or 0)
    raw_upper = sua.get("upper_ft")
    upper_ft = int(raw_upper) if raw_upper is not None else 60000
    lower_is_agl = bool(sua.get("lower_is_agl", False))

    eff_alt: Optional[int] = None
    if cruise_alt_ft is not None and not isinstance(cruise_alt_ft, bool):
        try:
            num = float(cruise_alt_ft)
            if math.isfinite(num) and num > 0:
                eff_alt = int(round(num))
        except (TypeError, ValueError):
            eff_alt = None

    if eff_alt is None:
        return lower_ft < 18000
    eff_floor = 0 if lower_is_agl else lower_ft
    if eff_floor > eff_alt + 1000:
        return False
    if upper_ft < eff_alt - 1000:
        return False
    return True


def filter_suas_for_flight(
    airspaces: Sequence[Dict[str, Any]],
    avoid_restricted: bool = True,
    avoid_moa: bool = False,
    cruise_alt_ft: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """
    Filter US FAA SUA and Canadian Class F airspace records by type preference and 3D cruise altitude.

    Type rules:
      - avoid_restricted=True -> includes TYPE_CODE in ('P', 'R', 'W', 'CYR', 'CYD')
      - avoid_moa=True        -> includes TYPE_CODE in ('MOA', 'M', 'CYA')

    Altitude rules:
      - cruise_alt_ft is None -> keep SUAs with lower_ft < 18000 (conservative GA default)
      - cruise_alt_ft is int  -> keep SUAs where
            effective_floor (0 if lower_is_agl else lower_ft) <= cruise_alt_ft + 1000
        AND upper_ft >= cruise_alt_ft - 1000
    """
    allowed_types = active_sua_types(avoid_restricted=avoid_restricted, avoid_moa=avoid_moa)
    if not allowed_types:
        return []

    eff_alt: Optional[int] = None
    if cruise_alt_ft is not None and not isinstance(cruise_alt_ft, bool):
        try:
            num = float(cruise_alt_ft)
            if math.isfinite(num) and num > 0:
                eff_alt = int(round(num))
        except (TypeError, ValueError):
            eff_alt = None

    out: List[Dict[str, Any]] = []
    for sua in airspaces or ():
        if polygon_matches_filter(
            sua,
            avoid_restricted=avoid_restricted,
            avoid_moa=avoid_moa,
            cruise_alt_ft=eff_alt,
            allowed_types=allowed_types,
        ):
            out.append(sua)
    return out


class SUAIndex:
    """
    In-memory merged index of US FAA SUAs (`faa_sua.json`) and Canadian Class F
    airspaces (`ca_sua.json`) with type/altitude filtering and corridor queries.
    """

    def __init__(self, payload: Optional[Dict[str, Any]] = None) -> None:
        doc = payload if isinstance(payload, dict) else _empty_sua_payload()
        self.airspaces: List[Dict[str, Any]] = list(doc.get("airspaces") or ())
        self.effective_date: Optional[str] = doc.get("effective_date")
        self.fetched_at: Optional[str] = doc.get("fetched_at")
        self.ca_generated_at: Optional[str] = doc.get("ca_generated_at")
        self.source: str = str(doc.get("source") or SUA_SOURCE_LABEL)
        self.us_count: int = int(doc.get("us_count") or sum(1 for s in self.airspaces if (s.get("country") or "US") == "US"))
        self.ca_count: int = int(doc.get("ca_count") or sum(1 for s in self.airspaces if s.get("country") == "CA"))
        self.count: int = len(self.airspaces)

    def __len__(self) -> int:
        return len(self.airspaces)

    def __bool__(self) -> bool:
        return bool(self.airspaces)

    def __iter__(self):
        return iter(self.airspaces)

    @staticmethod
    def active_types(avoid_restricted: bool = True, avoid_moa: bool = False) -> Set[str]:
        return active_sua_types(avoid_restricted=avoid_restricted, avoid_moa=avoid_moa)

    @staticmethod
    def polygon_matches_filter(
        sua: Dict[str, Any],
        avoid_restricted: bool = True,
        avoid_moa: bool = False,
        cruise_alt_ft: Optional[int] = None,
    ) -> bool:
        return polygon_matches_filter(
            sua,
            avoid_restricted=avoid_restricted,
            avoid_moa=avoid_moa,
            cruise_alt_ft=cruise_alt_ft,
        )

    def filter_for_flight(
        self,
        avoid_restricted: bool = True,
        avoid_moa: bool = False,
        cruise_alt_ft: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        return filter_suas_for_flight(
            self.airspaces,
            avoid_restricted=avoid_restricted,
            avoid_moa=avoid_moa,
            cruise_alt_ft=cruise_alt_ft,
        )

    def query_corridor(
        self,
        lat1: float,
        lon1: float,
        lat2: float,
        lon2: float,
        *,
        avoid_restricted: bool = True,
        avoid_moa: bool = False,
        cruise_alt_ft: Optional[int] = None,
        pad_deg: float = 1.5,
    ) -> List[Dict[str, Any]]:
        """Return filtered US+CA airspace polygons overlapping the leg corridor bbox."""
        min_lat = min(lat1, lat2) - pad_deg
        max_lat = max(lat1, lat2) + pad_deg
        cos_mid = max(0.2, math.cos(math.radians(0.5 * (lat1 + lat2))))
        lon_pad = pad_deg / cos_mid
        min_lon = min(lon1, lon2) - lon_pad
        max_lon = max(lon1, lon2) + lon_pad
        allowed_types = active_sua_types(avoid_restricted=avoid_restricted, avoid_moa=avoid_moa)
        if not allowed_types:
            return []
        hits: List[Dict[str, Any]] = []
        for sua in self.airspaces:
            bb = _get_sua_bbox(sua)
            if bb is None:
                continue
            if bb[2] < min_lat or bb[0] > max_lat or bb[3] < min_lon or bb[1] > max_lon:
                continue
            if polygon_matches_filter(
                sua,
                avoid_restricted=avoid_restricted,
                avoid_moa=avoid_moa,
                cruise_alt_ft=cruise_alt_ft,
                allowed_types=allowed_types,
            ):
                hits.append(sua)
        return hits

    def find_intersecting(
        self,
        lat1: float,
        lon1: float,
        lat2: float,
        lon2: float,
        *,
        avoid_restricted: bool = True,
        avoid_moa: bool = False,
        cruise_alt_ft: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        filtered = self.filter_for_flight(
            avoid_restricted=avoid_restricted,
            avoid_moa=avoid_moa,
            cruise_alt_ft=cruise_alt_ft,
        )
        return find_intersecting_suas(lat1, lon1, lat2, lon2, filtered)


def load_sua_index(
    directory: str = DATA_DIR,
    force_reload: bool = False,
    *,
    data_dir: Optional[str] = None,
) -> SUAIndex:
    """Load merged US FAA SUA + Canadian Class F airspaces into a SUAIndex."""
    resolved = data_dir if data_dir is not None else directory
    return SUAIndex(load_sua_data(data_dir=resolved, force_reload=force_reload))


# ---------------------------------------------------------------------------
# Pure-Python 2D computational geometry helpers
# ---------------------------------------------------------------------------

def point_in_ring(lat: float, lon: float, ring: Sequence[Sequence[float]]) -> bool:
    """Ray-casting point-in-polygon test for a ring of [lat, lon] points."""
    n = len(ring)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = float(ring[i][0]), float(ring[i][1])
        yj, xj = float(ring[j][0]), float(ring[j][1])
        if (yi > lat) != (yj > lat):
            x_int = (xj - xi) * (lat - yi) / (yj - yi) + xi
            if lon < x_int:
                inside = not inside
        j = i
    return inside


def _point_in_ring_xy(x: float, y: float, ring_xy: Sequence[Tuple[float, float]]) -> bool:
    """Ray-casting point-in-polygon test in local (x_nm, y_nm) plane."""
    n = len(ring_xy)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = ring_xy[i]
        xj, yj = ring_xy[j]
        if (yi > y) != (yj > y):
            x_int = (xj - xi) * (y - yi) / (yj - yi) + xi
            if x < x_int:
                inside = not inside
        j = i
    return inside


def _segments_intersect_2d(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
    dx: float,
    dy: float,
    eps: float = 1e-11,
) -> bool:
    """Return True if closed 2D segments AB and CD intersect (including collinear overlap)."""
    # Fast bbox check
    if max(ax, bx) < min(cx, dx) - eps or max(cx, dx) < min(ax, bx) - eps:
        return False
    if max(ay, by) < min(cy, dy) - eps or max(cy, dy) < min(ay, by) - eps:
        return False

    def _cross(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> float:
        return (qx - px) * (ry - py) - (qy - py) * (rx - px)

    o1 = _cross(ax, ay, bx, by, cx, cy)
    o2 = _cross(ax, ay, bx, by, dx, dy)
    o3 = _cross(cx, cy, dx, dy, ax, ay)
    o4 = _cross(cx, cy, dx, dy, bx, by)

    if ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and (
        (o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)
    ):
        return True

    def _on_seg(px: float, py: float, qx: float, qy: float, rx: float, ry: float) -> bool:
        return (
            min(px, rx) - eps <= qx <= max(px, rx) + eps
            and min(py, ry) - eps <= qy <= max(py, ry) + eps
        )

    if abs(o1) <= eps and _on_seg(ax, ay, cx, cy, bx, by):
        return True
    if abs(o2) <= eps and _on_seg(ax, ay, dx, dy, bx, by):
        return True
    if abs(o3) <= eps and _on_seg(cx, cy, ax, ay, dx, dy):
        return True
    if abs(o4) <= eps and _on_seg(cx, cy, bx, by, dx, dy):
        return True
    return False


def segment_intersects_ring(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    ring: Sequence[Sequence[float]],
) -> bool:
    """
    Return True if segment (lat1, lon1)-(lat2, lon2) intersects or lies inside `ring`.
    Performs fast bbox rejection, endpoint containment, midpoint containment, and edge checks.
    """
    n = len(ring)
    if n < 3:
        return False

    s_min_lat = min(lat1, lat2)
    s_max_lat = max(lat1, lat2)
    s_min_lon = min(lon1, lon2)
    s_max_lon = max(lon1, lon2)

    r_min_lat = float("inf")
    r_max_lat = float("-inf")
    r_min_lon = float("inf")
    r_max_lon = float("-inf")
    for pt in ring:
        rlat, rlon = float(pt[0]), float(pt[1])
        if rlat < r_min_lat:
            r_min_lat = rlat
        if rlat > r_max_lat:
            r_max_lat = rlat
        if rlon < r_min_lon:
            r_min_lon = rlon
        if rlon > r_max_lon:
            r_max_lon = rlon

    if s_max_lat < r_min_lat or s_min_lat > r_max_lat or s_max_lon < r_min_lon or s_min_lon > r_max_lon:
        return False

    if point_in_ring(lat1, lon1, ring) or point_in_ring(lat2, lon2, ring):
        return True
    if point_in_ring(0.5 * (lat1 + lat2), 0.5 * (lon1 + lon2), ring):
        return True

    for i in range(n - 1):
        y1, x1 = float(ring[i][0]), float(ring[i][1])
        y2, x2 = float(ring[i + 1][0]), float(ring[i + 1][1])
        if _segments_intersect_2d(lon1, lat1, lon2, lat2, x1, y1, x2, y2):
            return True
    # Ensure closure edge checked if ring wasn't explicitly closed
    y_last, x_last = float(ring[-1][0]), float(ring[-1][1])
    y_first, x_first = float(ring[0][0]), float(ring[0][1])
    if abs(y_last - y_first) > 1e-12 or abs(x_last - x_first) > 1e-12:
        if _segments_intersect_2d(lon1, lat1, lon2, lat2, x_last, y_last, x_first, y_first):
            return True

    return False


def _point_in_sua(lat: float, lon: float, sua: Dict[str, Any]) -> bool:
    bb = _get_sua_bbox(sua)
    if bb is not None:
        if lat < bb[0] - 1e-7 or lat > bb[2] + 1e-7 or lon < bb[1] - 1e-7 or lon > bb[3] + 1e-7:
            return False
    for ring in sua.get("rings") or ():
        if point_in_ring(lat, lon, ring):
            return True
    return False


def find_intersecting_suas(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    suas: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Find all SUAs intersected by the straight segment (lat1, lon1)->(lat2, lon2).
    Excludes any SUA that contains (lat1, lon1) or (lat2, lon2) so routes departing
    from or arriving at an airport inside/touching a polygon don't fail.
    """
    if not suas:
        return []

    s_min_lat = min(lat1, lat2)
    s_max_lat = max(lat1, lat2)
    s_min_lon = min(lon1, lon2)
    s_max_lon = max(lon1, lon2)

    hits: List[Dict[str, Any]] = []
    for sua in suas:
        bb = _get_sua_bbox(sua)
        if bb is not None:
            if s_max_lat < bb[0] or s_min_lat > bb[2] or s_max_lon < bb[1] or s_min_lon > bb[3]:
                continue
        rings = sua.get("rings") or ()
        if not rings:
            continue

        # Exclude SUAs that contain either endpoint
        contains_endpoint = False
        for ring in rings:
            if point_in_ring(lat1, lon1, ring) or point_in_ring(lat2, lon2, ring):
                contains_endpoint = True
                break
        if contains_endpoint:
            continue

        for ring in rings:
            if segment_intersects_ring(lat1, lon1, lat2, lon2, ring):
                hits.append(sua)
                break
    return hits


# ---------------------------------------------------------------------------
# Local NM plane dogleg avoidance router (Visibility Graph + Grid A* fallback)
# ---------------------------------------------------------------------------

def _segment_intersects_ring_xy(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    ring_xy: Sequence[Tuple[float, float]],
    bbox_xy: Tuple[float, float, float, float],
) -> bool:
    """Return True if XY segment AB penetrates or touches ring_xy."""
    if max(ax, bx) < bbox_xy[0] or min(ax, bx) > bbox_xy[2]:
        return False
    if max(ay, by) < bbox_xy[1] or min(ay, by) > bbox_xy[3]:
        return False
    if _point_in_ring_xy(0.5 * (ax + bx), 0.5 * (ay + by), ring_xy):
        return True
    n = len(ring_xy)
    for i in range(n):
        x1, y1 = ring_xy[i]
        x2, y2 = ring_xy[(i + 1) % n]
        if _segments_intersect_2d(ax, ay, bx, by, x1, y1, x2, y2, eps=1e-7):
            return True
    return False


def _segment_clear_xy(
    ax: float,
    ay: float,
    bx: float,
    by: float,
    rings_with_bb: Sequence[Tuple[List[Tuple[float, float]], Tuple[float, float, float, float]]],
) -> bool:
    for ring_xy, bb_xy in rings_with_bb:
        if _segment_intersects_ring_xy(ax, ay, bx, by, ring_xy, bb_xy):
            return False
    return True


def _point_clear_xy(
    x: float,
    y: float,
    rings_with_bb: Sequence[Tuple[List[Tuple[float, float]], Tuple[float, float, float, float]]],
) -> bool:
    for ring_xy, bb_xy in rings_with_bb:
        if bb_xy[0] <= x <= bb_xy[2] and bb_xy[1] <= y <= bb_xy[3]:
            if _point_in_ring_xy(x, y, ring_xy):
                return False
    return True


def _ring_outward_offset_vertices(
    ring_xy: Sequence[Tuple[float, float]],
    buffer_nm: float = 2.0,
    max_miter_nm: float = 3.5,
) -> List[Tuple[float, float]]:
    """
    Compute outward-offset vertices around a simple polygon ring in local NM plane.
    Miter length is clamped to `max_miter_nm` (default <= 3.5 NM), adding bevel pairs
    at acute corners so clearance never collapses on sharp spikes.
    """
    n = len(ring_xy)
    if n < 3:
        return []

    # Signed area: >0 => CCW, <0 => CW
    area2 = 0.0
    for i in range(n):
        x1, y1 = ring_xy[i]
        x2, y2 = ring_xy[(i + 1) % n]
        area2 += x1 * y2 - x2 * y1
    if abs(area2) < 1e-6:
        return []
    is_ccw = area2 > 0.0

    # Unit outward normal per edge i -> (i+1)%n
    normals: List[Tuple[float, float]] = []
    for i in range(n):
        x1, y1 = ring_xy[i]
        x2, y2 = ring_xy[(i + 1) % n]
        dx = x2 - x1
        dy = y2 - y1
        seg_len = math.hypot(dx, dy)
        if seg_len < 1e-6:
            normals.append((0.0, 0.0))
        elif is_ccw:
            normals.append((dy / seg_len, -dx / seg_len))
        else:
            normals.append((-dy / seg_len, dx / seg_len))

    miter_cap = max(buffer_nm, max_miter_nm) if buffer_nm > max_miter_nm else max_miter_nm
    offsets: List[Tuple[float, float]] = []
    for i in range(n):
        nx1, ny1 = normals[(i - 1) % n]
        nx2, ny2 = normals[i]
        if (nx1 == 0.0 and ny1 == 0.0) and (nx2 == 0.0 and ny2 == 0.0):
            continue
        vx, vy = ring_xy[i]
        bx = nx1 + nx2
        by = ny1 + ny2
        blen = math.hypot(bx, by)
        if blen < 1e-6:
            ux, uy = (nx2, ny2) if (nx2 != 0.0 or ny2 != 0.0) else (nx1, ny1)
            offsets.append((vx + ux * buffer_nm, vy + uy * buffer_nm))
            continue
        ux, uy = bx / blen, by / blen
        denom = ux * nx2 + uy * ny2
        if denom < 0.55:
            # Acute spike: emit bevel pair + clamped miter
            offsets.append((vx + nx1 * buffer_nm, vy + ny1 * buffer_nm))
            offsets.append((vx + nx2 * buffer_nm, vy + ny2 * buffer_nm))
        miter = min(buffer_nm / max(0.30, abs(denom)), miter_cap)
        offsets.append((vx + ux * miter, vy + uy * miter))
    return offsets


def _dijkstra_visibility_path(
    nodes_xy: List[Tuple[float, float]],
    rings_with_bb: Sequence[Tuple[List[Tuple[float, float]], Tuple[float, float, float, float]]],
) -> Optional[List[Tuple[float, float]]]:
    """
    Lazy A*-guided Dijkstra on the visibility graph of `nodes_xy` where node 0 is start
    and node 1 is goal. Only checks segment visibility when a neighbor can improve g-cost.
    """
    n = len(nodes_xy)
    if n < 2:
        return None
    gx, gy = nodes_xy[1]

    dist = [float("inf")] * n
    parent = [-1] * n
    visited = [False] * n
    dist[0] = 0.0
    h0 = math.hypot(nodes_xy[0][0] - gx, nodes_xy[0][1] - gy)
    heap: List[Tuple[float, float, int]] = [(h0, 0.0, 0)]

    vis_cache: Dict[Tuple[int, int], bool] = {}

    def _is_visible(u: int, v: int) -> bool:
        key = (u, v) if u < v else (v, u)
        cached = vis_cache.get(key)
        if cached is not None:
            return cached
        ax, ay = nodes_xy[u]
        bx, by = nodes_xy[v]
        ok = _segment_clear_xy(ax, ay, bx, by, rings_with_bb)
        vis_cache[key] = ok
        return ok

    while heap:
        _f, g_u, u = heapq.heappop(heap)
        if visited[u]:
            continue
        visited[u] = True
        if u == 1:
            path: List[Tuple[float, float]] = []
            cur = 1
            while cur != -1:
                path.append(nodes_xy[cur])
                cur = parent[cur]
            path.reverse()
            return path

        ux, uy = nodes_xy[u]
        for v in range(1, n):
            if visited[v]:
                continue
            vx, vy = nodes_xy[v]
            step = math.hypot(vx - ux, vy - uy)
            cand_g = g_u + step
            if cand_g >= dist[v] - 1e-6:
                continue
            if not _is_visible(u, v):
                continue
            dist[v] = cand_g
            parent[v] = u
            h_v = math.hypot(vx - gx, vy - gy)
            heapq.heappush(heap, (cand_g + h_v, cand_g, v))

    return None


def _grid_astar_fallback(
    start_xy: Tuple[float, float],
    end_xy: Tuple[float, float],
    rings_with_bb: Sequence[Tuple[List[Tuple[float, float]], Tuple[float, float, float, float]]],
    step_nm: float = 5.0,
    margin_nm: float = 45.0,
) -> Optional[List[Tuple[float, float]]]:
    """
    Fast local 5 NM grid A* fallback bounded to corridor + 45 NM margin, smoothed with
    visibility string-pulling and Douglas-Peucker (~1.5 NM tolerance).
    """
    min_x = min(start_xy[0], end_xy[0])
    max_x = max(start_xy[0], end_xy[0])
    min_y = min(start_xy[1], end_xy[1])
    max_y = max(start_xy[1], end_xy[1])
    for _r, bb in rings_with_bb:
        if bb[0] < min_x:
            min_x = bb[0]
        if bb[1] < min_y:
            min_y = bb[1]
        if bb[2] > max_x:
            max_x = bb[2]
        if bb[3] > max_y:
            max_y = bb[3]

    min_x -= margin_nm
    max_x += margin_nm
    min_y -= margin_nm
    max_y += margin_nm

    span_x = max(10.0, max_x - min_x)
    span_y = max(10.0, max_y - min_y)
    # Keep total grid cells bounded (~<= 30,000) for guaranteed fast runtime
    eff_step = float(step_nm)
    while (span_x / eff_step) * (span_y / eff_step) > 30000.0:
        eff_step *= 1.25

    nx = int(math.ceil(span_x / eff_step)) + 1
    ny = int(math.ceil(span_y / eff_step)) + 1

    def _cell_xy(ix: int, iy: int) -> Tuple[float, float]:
        return (min_x + ix * eff_step, min_y + iy * eff_step)

    def _nearest_cell(pt: Tuple[float, float]) -> Tuple[int, int]:
        ix = max(0, min(nx - 1, int(round((pt[0] - min_x) / eff_step))))
        iy = max(0, min(ny - 1, int(round((pt[1] - min_y) / eff_step))))
        return ix, iy

    s_cell = _nearest_cell(start_xy)
    e_cell = _nearest_cell(end_xy)

    blocked_cache: Dict[Tuple[int, int], bool] = {}

    def _is_blocked(ix: int, iy: int) -> bool:
        if (ix, iy) == s_cell or (ix, iy) == e_cell:
            return False
        key = (ix, iy)
        cached = blocked_cache.get(key)
        if cached is not None:
            return cached
        cx, cy = _cell_xy(ix, iy)
        blk = not _point_clear_xy(cx, cy, rings_with_bb)
        blocked_cache[key] = blk
        return blk

    diag_cost = eff_step * math.sqrt(2.0)
    neighbors = (
        (1, 0, eff_step), (-1, 0, eff_step), (0, 1, eff_step), (0, -1, eff_step),
        (1, 1, diag_cost), (1, -1, diag_cost), (-1, 1, diag_cost), (-1, -1, diag_cost),
    )

    g_score: Dict[Tuple[int, int], float] = {s_cell: 0.0}
    came_from: Dict[Tuple[int, int], Tuple[int, int]] = {}
    closed: Set[Tuple[int, int]] = set()
    h_start = math.hypot((e_cell[0] - s_cell[0]) * eff_step, (e_cell[1] - s_cell[1]) * eff_step)
    open_heap: List[Tuple[float, float, Tuple[int, int]]] = [(h_start, 0.0, s_cell)]

    max_expansions = 18000
    expansions = 0
    found = False

    while open_heap and expansions < max_expansions:
        _f, g_cur, cur = heapq.heappop(open_heap)
        if cur in closed:
            continue
        closed.add(cur)
        expansions += 1
        if cur == e_cell:
            found = True
            break

        cx, cy = cur
        cur_pt = start_xy if cur == s_cell else _cell_xy(cx, cy)
        for dx, dy, step_c in neighbors:
            nx_i = cx + dx
            ny_i = cy + dy
            if not (0 <= nx_i < nx and 0 <= ny_i < ny):
                continue
            nxt = (nx_i, ny_i)
            if nxt in closed or _is_blocked(nx_i, ny_i):
                continue
            cand_g = g_cur + step_c
            if cand_g >= g_score.get(nxt, float("inf")):
                continue
            nxt_pt = end_xy if nxt == e_cell else _cell_xy(nx_i, ny_i)
            if not _segment_clear_xy(cur_pt[0], cur_pt[1], nxt_pt[0], nxt_pt[1], rings_with_bb):
                continue
            g_score[nxt] = cand_g
            came_from[nxt] = cur
            h_nxt = math.hypot((e_cell[0] - nx_i) * eff_step, (e_cell[1] - ny_i) * eff_step)
            heapq.heappush(open_heap, (cand_g + h_nxt, cand_g, nxt))

    if not found:
        return None

    raw_cells: List[Tuple[int, int]] = []
    cur = e_cell
    while cur != s_cell:
        raw_cells.append(cur)
        cur = came_from[cur]
    raw_cells.append(s_cell)
    raw_cells.reverse()

    raw_pts: List[Tuple[float, float]] = [start_xy]
    for c in raw_cells[1:-1]:
        raw_pts.append(_cell_xy(c[0], c[1]))
    raw_pts.append(end_xy)

    # Smooth with Douglas-Peucker (~1.5 NM) if segments stay clear, then string-pull
    dp_pts = _dp_simplify_open(raw_pts, tol=1.5)
    dp_valid = all(
        _segment_clear_xy(dp_pts[i][0], dp_pts[i][1], dp_pts[i + 1][0], dp_pts[i + 1][1], rings_with_bb)
        for i in range(len(dp_pts) - 1)
    )
    smoothed = dp_pts if dp_valid else raw_pts
    return _string_pull_path_xy(smoothed, rings_with_bb)


def _string_pull_path_xy(
    pts: List[Tuple[float, float]],
    rings_with_bb: Sequence[Tuple[List[Tuple[float, float]], Tuple[float, float, float, float]]],
) -> List[Tuple[float, float]]:
    """Greedily shortcut consecutive turns when the direct chord is obstacle-free."""
    if len(pts) <= 2:
        return list(pts)
    out = [pts[0]]
    i = 0
    n = len(pts)
    while i < n - 1:
        best_j = i + 1
        for j in range(n - 1, i + 1, -1):
            if _segment_clear_xy(pts[i][0], pts[i][1], pts[j][0], pts[j][1], rings_with_bb):
                best_j = j
                break
        out.append(pts[best_j])
        i = best_j
    return out


def _cap_turning_waypoints_xy(
    pts: List[Tuple[float, float]],
    rings_with_bb: Sequence[Tuple[List[Tuple[float, float]], Tuple[float, float, float, float]]],
    max_turns: int = 6,
) -> List[Tuple[float, float]]:
    """
    Prune low-deviation intermediate turns safely (never violating obstacle clearance)
    so dogleg paths stay crisp and clean (<= max_turns when possible).
    """
    cur = list(pts)
    while len(cur) - 2 > max_turns:
        best_idx = -1
        best_dev = float("inf")
        for i in range(1, len(cur) - 1):
            ax, ay = cur[i - 1]
            px, py = cur[i]
            bx, by = cur[i + 1]
            if not _segment_clear_xy(ax, ay, bx, by, rings_with_bb):
                continue
            dev = _point_line_dist_sq(px, py, ax, ay, bx, by)
            if dev < best_dev:
                best_dev = dev
                best_idx = i
        if best_idx == -1:
            break
        cur.pop(best_idx)
    return cur


def route_leg_around_suas(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    suas: Sequence[Dict[str, Any]],
    buffer_nm: float = 2.0,
) -> Dict[str, Any]:
    """
    Compute a clean dogleg path around any SUAs intersecting the leg (lat1, lon1)->(lat2, lon2).

    Returns:
      {
        "rerouted": bool,
        "path_coords": [[lat, lon], ...],
        "dogleg_waypoints": [{"lat": ..., "lon": ..., "label": "WP1", "reason": "Avoid ..."}, ...],
        "distance_nm": float,
        "detour_nm": float,
        "avoided_names": [str, ...],
      }
    """
    direct_nm = _haversine_nm(lat1, lon1, lat2, lon2)
    direct_result = {
        "rerouted": False,
        "path_coords": [[round(lat1, 5), round(lon1, 5)], [round(lat2, 5), round(lon2, 5)]],
        "dogleg_waypoints": [],
        "distance_nm": round(direct_nm, 2),
        "detour_nm": 0.0,
        "avoided_names": [],
        "avoided_airspaces": [],
    }
    if not suas or direct_nm < 0.5:
        return direct_result

    initial_hits = find_intersecting_suas(lat1, lon1, lat2, lon2, suas)
    if not initial_hits:
        return direct_result

    # Eligible obstacle universe: exclude any SUA containing start or end
    eligible_suas: List[Dict[str, Any]] = [
        s for s in suas if not _point_in_sua(lat1, lon1, s) and not _point_in_sua(lat2, lon2, s)
    ]

    # Expand blocking cluster with nearby/overlapping SUAs (up to 3 passes, cap 28 polygons)
    blocking: List[Dict[str, Any]] = list(initial_hits)
    blocking_ids: Set[int] = {id(s) for s in blocking}
    cluster_margin_deg = 0.25  # ~15 NM

    for _pass in range(3):
        if len(blocking) >= 28:
            break
        u_min_lat = min(lat1, lat2)
        u_max_lat = max(lat1, lat2)
        u_min_lon = min(lon1, lon2)
        u_max_lon = max(lon1, lon2)
        for s in blocking:
            bb = _get_sua_bbox(s)
            if bb is not None:
                u_min_lat = min(u_min_lat, bb[0])
                u_min_lon = min(u_min_lon, bb[1])
                u_max_lat = max(u_max_lat, bb[2])
                u_max_lon = max(u_max_lon, bb[3])
        added = False
        for cand in eligible_suas:
            if id(cand) in blocking_ids:
                continue
            bb = _get_sua_bbox(cand)
            if bb is None:
                continue
            if (
                bb[2] >= u_min_lat - cluster_margin_deg
                and bb[0] <= u_max_lat + cluster_margin_deg
                and bb[3] >= u_min_lon - cluster_margin_deg
                and bb[1] <= u_max_lon + cluster_margin_deg
            ):
                blocking.append(cand)
                blocking_ids.add(id(cand))
                added = True
                if len(blocking) >= 28:
                    break
        if not added:
            break

    # Local NM tangent plane centered at midpoint
    ref_lat = 0.5 * (lat1 + lat2)
    ref_lon = 0.5 * (lon1 + lon2)
    cos_ref = max(0.15, math.cos(math.radians(ref_lat)))

    def _to_xy(la: float, lo: float) -> Tuple[float, float]:
        return ((lo - ref_lon) * 60.0 * cos_ref, (la - ref_lat) * 60.0)

    def _to_ll(x: float, y: float) -> Tuple[float, float]:
        return (ref_lat + y / 60.0, ref_lon + x / (60.0 * cos_ref))

    start_xy = _to_xy(lat1, lon1)
    end_xy = _to_xy(lat2, lon2)

    def _build_rings_xy(
        sua_list: Sequence[Dict[str, Any]],
    ) -> List[Tuple[List[Tuple[float, float]], Tuple[float, float, float, float]]]:
        result: List[Tuple[List[Tuple[float, float]], Tuple[float, float, float, float]]] = []
        for s in sua_list:
            for ring in s.get("rings") or ():
                pts_xy: List[Tuple[float, float]] = []
                for pt in ring:
                    if len(pt) < 2:
                        continue
                    xy = _to_xy(float(pt[0]), float(pt[1]))
                    if not pts_xy or math.hypot(xy[0] - pts_xy[-1][0], xy[1] - pts_xy[-1][1]) > 0.02:
                        pts_xy.append(xy)
                if len(pts_xy) >= 2 and math.hypot(pts_xy[0][0] - pts_xy[-1][0], pts_xy[0][1] - pts_xy[-1][1]) <= 0.02:
                    pts_xy.pop()
                if len(pts_xy) < 3:
                    continue
                xs = [p[0] for p in pts_xy]
                ys = [p[1] for p in pts_xy]
                result.append((pts_xy, (min(xs), min(ys), max(xs), max(ys))))
        return result

    def _solve_for_blocking(
        block_list: List[Dict[str, Any]],
    ) -> Optional[List[Tuple[float, float]]]:
        rings_with_bb = _build_rings_xy(block_list)
        if not rings_with_bb:
            return None

        # Collect outward-offset candidate vertices outside every blocking polygon
        raw_candidates: List[Tuple[float, float]] = []
        for ring_xy, _bb in rings_with_bb:
            for ov in _ring_outward_offset_vertices(ring_xy, buffer_nm=buffer_nm, max_miter_nm=3.5):
                if _point_clear_xy(ov[0], ov[1], rings_with_bb):
                    raw_candidates.append(ov)

        # Deduplicate closely spaced candidate vertices (< 0.4 NM) and cap for speed
        valid_vertices: List[Tuple[float, float]] = []
        for cand in raw_candidates:
            cx, cy = cand
            too_close = False
            for vx, vy in valid_vertices:
                if (cx - vx) * (cx - vx) + (cy - vy) * (cy - vy) < 0.16:
                    too_close = True
                    break
            if not too_close:
                valid_vertices.append(cand)

        if len(valid_vertices) > 140:
            # Prefer vertices closest to the straight start-end segment
            valid_vertices.sort(
                key=lambda p: _point_line_dist_sq(p[0], p[1], start_xy[0], start_xy[1], end_xy[0], end_xy[1])
            )
            valid_vertices = valid_vertices[:140]

        nodes_xy = [start_xy, end_xy] + valid_vertices
        path_xy = _dijkstra_visibility_path(nodes_xy, rings_with_bb)
        if path_xy is None:
            path_xy = _grid_astar_fallback(start_xy, end_xy, rings_with_bb, step_nm=5.0, margin_nm=45.0)
        if path_xy is None or len(path_xy) < 3:
            return None

        path_xy = _string_pull_path_xy(path_xy, rings_with_bb)
        path_xy = _cap_turning_waypoints_xy(path_xy, rings_with_bb, max_turns=6)
        return path_xy

    # Solve and verify against any additional eligible SUAs not yet in blocking (up to 2 extra passes)
    path_xy: Optional[List[Tuple[float, float]]] = None
    avoided_suas: List[Dict[str, Any]] = list(initial_hits)
    avoided_ids: Set[int] = {id(s) for s in avoided_suas}

    for _verify_pass in range(3):
        path_xy = _solve_for_blocking(blocking)
        if path_xy is None:
            break
        # Check if any segment of path_xy clips an eligible SUA outside `blocking`
        path_ll_tmp = [_to_ll(px, py) for px, py in path_xy]
        new_hits: List[Dict[str, Any]] = []
        for si in range(len(path_ll_tmp) - 1):
            a_ll = path_ll_tmp[si]
            b_ll = path_ll_tmp[si + 1]
            for cand in eligible_suas:
                if id(cand) in blocking_ids:
                    continue
                for ring in cand.get("rings") or ():
                    if segment_intersects_ring(a_ll[0], a_ll[1], b_ll[0], b_ll[1], ring):
                        new_hits.append(cand)
                        blocking.append(cand)
                        blocking_ids.add(id(cand))
                        if id(cand) not in avoided_ids:
                            avoided_suas.append(cand)
                            avoided_ids.add(id(cand))
                        break
        if not new_hits:
            break

    if path_xy is None or len(path_xy) < 3:
        return direct_result

    # Convert back to [lat, lon] preserving exact start/end coordinates
    path_coords: List[List[float]] = [[round(lat1, 5), round(lon1, 5)]]
    intermediate_pts: List[Tuple[float, float]] = []
    for px, py in path_xy[1:-1]:
        la, lo = _to_ll(px, py)
        la_r, lo_r = round(la, 5), round(lo, 5)
        intermediate_pts.append((la_r, lo_r))
        path_coords.append([la_r, lo_r])
    path_coords.append([round(lat2, 5), round(lon2, 5)])

    # Compute exact summed great-circle distance along path_coords
    total_dist_nm = 0.0
    for i in range(len(path_coords) - 1):
        total_dist_nm += _haversine_nm(
            path_coords[i][0],
            path_coords[i][1],
            path_coords[i + 1][0],
            path_coords[i + 1][1],
        )
    detour_nm = max(0.0, total_dist_nm - direct_nm)

    # Deduplicated avoided airspace names & metadata (order preserved)
    avoided_names: List[str] = []
    avoided_airspaces: List[Dict[str, Any]] = []
    seen_names: Set[str] = set()
    for s in avoided_suas:
        nm = str(s.get("name") or "").strip()
        if nm and nm not in seen_names:
            seen_names.add(nm)
            avoided_names.append(nm)
            avoided_airspaces.append({
                "name": nm,
                "type_code": str(s.get("type_code") or "").strip().upper(),
                "country": str(s.get("country") or "US").strip().upper(),
                "altitude_label": str(s.get("altitude_label") or "").strip(),
            })

    if len(avoided_names) <= 3:
        reason_str = f"Avoid {', '.join(avoided_names)}" if avoided_names else "Avoid SUA"
    else:
        reason_str = f"Avoid {', '.join(avoided_names[:2])} +{len(avoided_names) - 2}"

    dogleg_waypoints = [
        {
            "lat": round(pt[0], 5),
            "lon": round(pt[1], 5),
            "label": f"WP{idx}",
            "reason": reason_str,
        }
        for idx, pt in enumerate(intermediate_pts, start=1)
    ]

    return {
        "rerouted": True,
        "path_coords": path_coords,
        "dogleg_waypoints": dogleg_waypoints,
        "distance_nm": round(total_dist_nm, 2),
        "detour_nm": round(detour_nm, 2),
        "avoided_names": avoided_names,
        "avoided_airspaces": avoided_airspaces,
    }
