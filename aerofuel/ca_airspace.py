#!/usr/bin/env python3
"""
ca_airspace.py
100% Python stdlib parser and 56-day AIRAC syncer for Canadian Class F
Special Use Airspace (CYR Restricted, CYA Advisory, CYD Danger) from the
CanadaRASP NAV CANADA Designated Airspace Handbook (DAH) OpenAir feed.

Stores simplified [lat, lon] polygon rings and [min_lat, min_lon, max_lat, max_lon]
bounding boxes in data/ca_sua.json — 100% schema-compatible with aerofuel/faa_sua.py.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

try:
    from .airnav_client import (
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
        validate_allowed_https_url,
    )
    from .build_airport_database import DATA_DIR
    from .faa_sua import (
        _compute_rings_bbox,
        _haversine_nm,
        clear_sua_cache,
        format_sua_altitude_label,
        simplify_ring_dp,
    )
except ImportError:
    from airnav_client import (
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
        validate_allowed_https_url,
    )
    from build_airport_database import DATA_DIR
    from faa_sua import (
        _compute_rings_bbox,
        _haversine_nm,
        clear_sua_cache,
        format_sua_altitude_label,
        simplify_ring_dp,
    )

CA_AIRSPACE_URL = "https://airspace.canadarasp.com/OpenAirFiles/canadian_airspace.air"
CA_AIRSPACE_ALLOWED_HOSTS = frozenset({"airspace.canadarasp.com"})
CA_AIRSPACE_SYNC_INTERVAL_SECONDS = 56 * 86400  # 56-day NAV CANADA AIRAC cycle
CA_SUA_FILENAME = "ca_sua.json"
CA_AIRSPACE_SOURCE_LABEL = "NAV CANADA DAH (CanadaRASP OpenAir)"
CA_AIRSPACE_USER_AGENT = "AvGas-Map/4.11"
MAX_CA_AIRSPACE_BYTES = 20 * 1024 * 1024  # 20 MB cap

_EARTH_RADIUS_NM = 3440.065

CA_PROVINCE_CODES = frozenset({
    "AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT",
})

# Matches DD:MM:SS(.s) N/S DDD:MM:SS(.s) E/W and DD:MM(.m) N/S DDD:MM(.m) E/W
_OPENAIR_COORD_DMS_RE = re.compile(
    r"(\d{1,2})\s*:\s*(\d{1,2}(?:\.\d+)?)(?:\s*:\s*(\d{1,2}(?:\.\d+)?))?\s*([NS])"
    r"[\s,]+"
    r"(\d{1,3})\s*:\s*(\d{1,2}(?:\.\d+)?)(?:\s*:\s*(\d{1,2}(?:\.\d+)?))?\s*([EW])",
    re.IGNORECASE,
)
_OPENAIR_COORD_DEC_RE = re.compile(
    r"(\d{1,2}(?:\.\d+)?)\s*([NS])[\s,]+(\d{1,3}(?:\.\d+)?)\s*([EW])",
    re.IGNORECASE,
)
_CLASS_F_TYPE_RE = re.compile(r"\b(CYR|CYA|CYD)\s*-?\s*\d*", re.IGNORECASE)
_FL_ALT_RE = re.compile(r"\bFL\s*(\d+(?:\.\d+)?)\b", re.IGNORECASE)
_NUM_ALT_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)")
_PROV_PAREN_OR_COMMA_RE = re.compile(
    r"(?:[(,]\s*|\s+)(AB|BC|MB|NB|NL|NS|NT|NU|ON|PE|QC|SK|YT)\s*\)?\s*$"
)
_PROV_PAREN_ANY_RE = re.compile(
    r"\(\s*(AB|BC|MB|NB|NL|NS|NT|NU|ON|PE|QC|SK|YT)\s*\)"
)


def get_ca_sua_path(directory: Optional[str] = None) -> str:
    """Return path to <directory>/ca_sua.json."""
    resolved = directory or DATA_DIR
    return os.path.join(resolved, CA_SUA_FILENAME)


def _strip_openair_comment(line: str) -> str:
    """Strip OpenAir '*' comments and surrounding whitespace."""
    idx = line.find("*")
    if idx >= 0:
        line = line[:idx]
    return line.strip()


def parse_openair_coord(text: str) -> Optional[Tuple[float, float]]:
    """
    Parse a single OpenAir coordinate string into (lat, lon) decimal degrees.
    Supports DD:MM:SS(.s) N/S DDD:MM:SS(.s) E/W, decimal minutes DD:MM.m N/S,
    and decimal degrees DD.ddd N/S.
    """
    if not text:
        return None
    m = _OPENAIR_COORD_DMS_RE.search(text)
    if m:
        lat_d = float(m.group(1))
        lat_m = float(m.group(2))
        lat_s = float(m.group(3)) if m.group(3) is not None else 0.0
        lat_h = m.group(4).upper()

        lon_d = float(m.group(5))
        lon_m = float(m.group(6))
        lon_s = float(m.group(7)) if m.group(7) is not None else 0.0
        lon_h = m.group(8).upper()

        lat = lat_d + lat_m / 60.0 + lat_s / 3600.0
        lon = lon_d + lon_m / 60.0 + lon_s / 3600.0
        if lat_h == "S":
            lat = -lat
        if lon_h == "W":
            lon = -lon
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return (lat, lon)
        return None

    m2 = _OPENAIR_COORD_DEC_RE.search(text)
    if m2:
        lat = float(m2.group(1))
        if m2.group(2).upper() == "S":
            lat = -lat
        lon = float(m2.group(3))
        if m2.group(4).upper() == "W":
            lon = -lon
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return (lat, lon)
    return None


def parse_openair_altitude(raw: str, *, default_ft: int = 0) -> Tuple[int, bool]:
    """
    Parse an OpenAir AL/AH altitude string into (altitude_ft, is_agl).

    Handles:
      - SFC / GND / SURFACE / GROUND -> (0, False)
      - UNL / UNLIMITED / UNLTD -> (60000, False)
      - FLxxx -> (int(round(xxx * 100)), False)
      - xxxxMSL / xxxxAMSL / xxxxFT MSL / xxxx -> (int, False)
      - xxxxAGL / xxxxFT AGL -> (int, True)
    """
    s = (raw or "").strip().upper()
    if not s:
        return int(default_ft), False

    if any(tok in s for tok in ("UNL", "UNLIMITED", "UNLTD")):
        return 60000, False

    if s in ("SFC", "GND", "SURFACE", "GROUND", "0", "0FT", "0 FT") or re.match(
        r"^(?:SFC|GND|SURFACE|GROUND)\b", s
    ):
        return 0, False

    m_fl = _FL_ALT_RE.search(s)
    if m_fl:
        try:
            return int(round(float(m_fl.group(1)) * 100.0)), False
        except (TypeError, ValueError):
            pass

    is_agl = "AGL" in s
    m_num = _NUM_ALT_RE.search(s)
    if not m_num:
        return int(default_ft), False

    try:
        alt_val = int(round(float(m_num.group(1).replace(",", ""))))
    except (TypeError, ValueError):
        return int(default_ft), False

    if alt_val <= 0:
        return 0, False
    return alt_val, is_agl


def _dest_point_nm(
    lat_deg: float, lon_deg: float, bearing_deg: float, dist_nm: float
) -> Tuple[float, float]:
    """Spherical great-circle destination (lat, lon) from origin, true bearing, and NM distance."""
    ang = float(dist_nm) / _EARTH_RADIUS_NM
    lat1 = math.radians(lat_deg)
    lon1 = math.radians(lon_deg)
    brg = math.radians(bearing_deg)
    sin_lat1 = math.sin(lat1)
    cos_lat1 = math.cos(lat1)
    sin_ang = math.sin(ang)
    cos_ang = math.cos(ang)

    sin_lat2 = max(-1.0, min(1.0, sin_lat1 * cos_ang + cos_lat1 * sin_ang * math.cos(brg)))
    lat2 = math.asin(sin_lat2)
    y = math.sin(brg) * sin_ang * cos_lat1
    x = cos_ang - sin_lat1 * sin_lat2
    lon2 = lon1 + math.atan2(y, x)
    lon_out = ((math.degrees(lon2) + 180.0) % 360.0) - 180.0
    return (math.degrees(lat2), lon_out)


def _initial_bearing_deg(
    lat1_deg: float, lon1_deg: float, lat2_deg: float, lon2_deg: float
) -> float:
    """Initial spherical great-circle true bearing in degrees [0, 360)."""
    lat1 = math.radians(lat1_deg)
    lat2 = math.radians(lat2_deg)
    dlon = math.radians(lon2_deg - lon1_deg)
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _discretize_circle(
    center_lat: float,
    center_lon: float,
    radius_nm: float,
    num_vertices: int = 36,
) -> List[List[float]]:
    """Discretize an OpenAir DC circle into `num_vertices` spherical great-circle vertices (closed)."""
    n = max(12, int(num_vertices))
    step = 360.0 / n
    ring: List[List[float]] = []
    for i in range(n):
        la, lo = _dest_point_nm(center_lat, center_lon, i * step, radius_nm)
        ring.append([round(la, 4), round(lo, 4)])
    if ring:
        ring.append([ring[0][0], ring[0][1]])
    return ring


def _discretize_arc_db(
    center: Tuple[float, float],
    pt1: Tuple[float, float],
    pt2: Tuple[float, float],
    direction: str = "+",
    step_deg: float = 5.0,
) -> List[Tuple[float, float]]:
    """
    Discretize an OpenAir DB arc from `pt1` to `pt2` about `center` along
    direction '+' (clockwise) or '-' (counter-clockwise) at ~`step_deg` increments.
    """
    c_lat, c_lon = center
    brg1 = _initial_bearing_deg(c_lat, c_lon, pt1[0], pt1[1])
    brg2 = _initial_bearing_deg(c_lat, c_lon, pt2[0], pt2[1])
    r1 = _haversine_nm(c_lat, c_lon, pt1[0], pt1[1])
    r2 = _haversine_nm(c_lat, c_lon, pt2[0], pt2[1])

    if r1 <= 1e-4 and r2 <= 1e-4:
        return [pt1, pt2]

    same_endpoints = _haversine_nm(pt1[0], pt1[1], pt2[0], pt2[1]) < 0.01 and r1 > 0.1
    is_ccw = direction == "-"
    if same_endpoints:
        sweep = 360.0
    elif is_ccw:
        sweep = (brg1 - brg2) % 360.0
    else:
        sweep = (brg2 - brg1) % 360.0

    eff_step = max(1.0, float(step_deg))
    steps = max(2, int(math.ceil(sweep / eff_step)))
    pts: List[Tuple[float, float]] = [pt1]
    for k in range(1, steps):
        t = k / steps
        brg = (brg1 - sweep * t) % 360.0 if is_ccw else (brg1 + sweep * t) % 360.0
        r = r1 + (r2 - r1) * t
        pts.append(_dest_point_nm(c_lat, c_lon, brg, r))
    pts.append(pt2)
    return pts


def _discretize_arc_da(
    center: Tuple[float, float],
    radius_nm: float,
    start_brg: float,
    end_brg: float,
    direction: str = "+",
    step_deg: float = 5.0,
) -> List[Tuple[float, float]]:
    """Discretize an OpenAir DA radius/angle arc."""
    c_lat, c_lon = center
    is_ccw = direction == "-"
    if is_ccw:
        sweep = (start_brg - end_brg) % 360.0
    else:
        sweep = (end_brg - start_brg) % 360.0
    if sweep < 1e-6:
        sweep = 360.0
    eff_step = max(1.0, float(step_deg))
    steps = max(2, int(math.ceil(sweep / eff_step)))
    pts: List[Tuple[float, float]] = []
    for k in range(steps + 1):
        t = k / steps
        brg = (start_brg - sweep * t) % 360.0 if is_ccw else (start_brg + sweep * t) % 360.0
        pts.append(_dest_point_nm(c_lat, c_lon, brg, radius_nm))
    return pts


def _extract_class_f_type_code(name: str) -> str:
    """Extract CYR, CYA, or CYD from a Canadian Class F AN label."""
    m = _CLASS_F_TYPE_RE.search(name or "")
    if m:
        return m.group(1).upper()
    upper = (name or "").upper()
    if "RESTRICTED" in upper:
        return "CYR"
    if "DANGER" in upper:
        return "CYD"
    return "CYA"


def _extract_province_code(name: str) -> str:
    """Extract 2-letter Canadian province/territory code from an AN label if present."""
    if not name:
        return ""
    m_end = _PROV_PAREN_OR_COMMA_RE.search(name)
    if m_end:
        code = m_end.group(1).upper()
        if code in CA_PROVINCE_CODES:
            return code
    m_par = _PROV_PAREN_ANY_RE.search(name)
    if m_par:
        code = m_par.group(1).upper()
        if code in CA_PROVINCE_CODES:
            return code
    return ""


def _finalize_block(
    block: Dict[str, Any],
    *,
    tolerance_deg: float = 0.0025,
) -> Optional[Dict[str, Any]]:
    """Finalize one parsed OpenAir AC F block into a compact SUA record dict."""
    if block.get("ac") != "F":
        return None
    raw_name = " ".join((block.get("an") or "").split()).strip()
    if not raw_name:
        return None

    rings: List[List[List[float]]] = []
    # Circles from DC commands (already closed 36-vertex rings)
    for c_ring in block.get("circle_rings") or ():
        if len(c_ring) >= 4:
            rings.append(c_ring)

    # Polygon vertices accumulated from DP / DB / DA commands
    poly_pts: List[Tuple[float, float]] = block.get("poly_pts") or []
    if len(poly_pts) >= 3:
        raw_ring = [[la, lo] for la, lo in poly_pts]
        # Only simplify moderately when tolerance_deg > 0; preserves smooth DB arcs
        tol = float(tolerance_deg) if len(raw_ring) > 12 else 0.0
        simplified = simplify_ring_dp(raw_ring, tolerance_deg=tol)
        if len(simplified) >= 4:
            rings.append(simplified)

    if not rings:
        return None

    bbox = _compute_rings_bbox(rings)
    if bbox is None:
        return None

    lower_raw = block.get("al") or ""
    upper_raw = block.get("ah") or ""
    lower_ft, lower_is_agl = parse_openair_altitude(lower_raw, default_ft=0)
    upper_ft, upper_is_agl = parse_openair_altitude(upper_raw, default_ft=60000)
    if upper_ft < lower_ft and not lower_is_agl:
        upper_ft = max(lower_ft, upper_ft)

    alt_label = format_sua_altitude_label(
        lower_ft,
        upper_ft,
        lower_is_agl=lower_is_agl,
        upper_is_agl=upper_is_agl,
        lower_val=lower_raw,
        upper_val=upper_raw,
    )

    type_code = _extract_class_f_type_code(raw_name)
    state = _extract_province_code(raw_name)

    return {
        "name": raw_name,
        "type_code": type_code,
        "lower_ft": int(lower_ft),
        "upper_ft": int(upper_ft),
        "lower_is_agl": bool(lower_is_agl),
        "altitude_label": alt_label,
        "state": state,
        "country": "CA",
        "times_of_use": "",
        "bbox": bbox,
        "rings": rings,
    }


def parse_openair_class_f(
    text: str,
    *,
    tolerance_deg: float = 0.0025,
) -> List[Dict[str, Any]]:
    """
    Parse every Canadian Class F (`AC F`) airspace block (`CYR`, `CYA`, `CYD`)
    from an OpenAir file (e.g. CanadaRASP NAV CANADA DAH `canadian_airspace.air`).

    Supports all OpenAir geometry primitives:
      - `DP` polygon vertices (DMS and decimal minutes)
      - `V X=...` + `DC <radius_nm>` circles (36 spherical great-circle vertices)
      - `V D=+/-` + `V X=...` + `DB <pt1>, <pt2>` arcs (~5° steps along CW/CCW)
      - `DA <radius_nm>, <angleStart>, <angleEnd>` arcs

    Returns records with `[lat, lon]` closed rings and `[min_lat, min_lon, max_lat, max_lon]`
    bboxes, matching `aerofuel/faa_sua.py`.
    """
    if not text or not isinstance(text, str):
        return []

    records: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    center: Optional[Tuple[float, float]] = None
    direction = "+"

    def _flush() -> None:
        nonlocal cur
        if cur is not None:
            rec = _finalize_block(cur, tolerance_deg=tolerance_deg)
            if rec is not None:
                records.append(rec)
            cur = None

    for raw_line in text.splitlines():
        line = _strip_openair_comment(raw_line)
        if not line:
            continue

        parts = line.split(None, 1)
        cmd = parts[0].upper()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "AC":
            _flush()
            ac_class = arg.split()[0].upper() if arg else ""
            cur = {
                "ac": ac_class,
                "an": "",
                "al": "",
                "ah": "",
                "poly_pts": [],
                "circle_rings": [],
            }
            center = None
            direction = "+"
            continue

        if cur is None or cur.get("ac") != "F":
            continue

        if cmd == "AN":
            cur["an"] = arg
        elif cmd == "AL":
            cur["al"] = arg
        elif cmd == "AH":
            cur["ah"] = arg
        elif cmd == "V":
            # Variable assignment: V X=<coord> or V D=+ / V D=-
            if "=" in arg:
                vkey, vval = arg.split("=", 1)
                vkey = vkey.strip().upper()
                vval = vval.strip()
                if vkey == "X":
                    pt = parse_openair_coord(vval)
                    if pt is not None:
                        center = pt
                elif vkey == "D":
                    if vval.startswith("-"):
                        direction = "-"
                    else:
                        direction = "+"
        elif cmd == "DP":
            pt = parse_openair_coord(arg)
            if pt is not None:
                cur["poly_pts"].append(pt)
        elif cmd == "DC":
            if center is not None:
                m_rad = _NUM_ALT_RE.search(arg)
                if m_rad:
                    try:
                        rad_nm = float(m_rad.group(1).replace(",", ""))
                    except (TypeError, ValueError):
                        rad_nm = 0.0
                    if rad_nm > 0.0:
                        cur["circle_rings"].append(
                            _discretize_circle(center[0], center[1], rad_nm, num_vertices=36)
                        )
        elif cmd == "DB":
            if center is not None and "," in arg:
                p1_str, p2_str = arg.split(",", 1)
                pt1 = parse_openair_coord(p1_str)
                pt2 = parse_openair_coord(p2_str)
                if pt1 is not None and pt2 is not None:
                    arc_pts = _discretize_arc_db(
                        center, pt1, pt2, direction=direction, step_deg=5.0
                    )
                    cur["poly_pts"].extend(arc_pts)
        elif cmd == "DA":
            if center is not None:
                da_parts = [p.strip() for p in arg.split(",")]
                if len(da_parts) >= 3:
                    try:
                        rad_nm = float(da_parts[0])
                        a1 = float(da_parts[1])
                        a2 = float(da_parts[2])
                    except (TypeError, ValueError):
                        rad_nm = 0.0
                    if rad_nm > 0.0:
                        cur["poly_pts"].extend(
                            _discretize_arc_da(
                                center, rad_nm, a1, a2, direction=direction, step_deg=5.0
                            )
                        )

    _flush()

    type_order = {"CYR": 0, "CYD": 1, "CYA": 2}
    records.sort(key=lambda r: (type_order.get(r["type_code"], 9), r["name"], r["lower_ft"]))
    return records


def _atomic_write_json(dest_path: str, payload: Dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(parent, exist_ok=True)
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(prefix=".ca_sua_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _parse_iso_ts(val: Any) -> Optional[float]:
    if not val or not isinstance(val, str):
        return None
    try:
        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def sync_canada_airspace(
    directory: str = DATA_DIR,
    force: bool = False,
    allow_network: bool = True,
    *,
    tolerance_deg: float = 0.0025,
    timeout: int = 30,
) -> Dict[str, Any]:
    """
    Sync Canadian Class F Special Use Airspace (CYR/CYA/CYD) from CanadaRASP
    NAV CANADA DAH OpenAir file and write atomically to <directory>/ca_sua.json.

    Skips network fetches automatically under PYTEST_CURRENT_TEST or when
    allow_network=False.
    """
    dest_path = get_ca_sua_path(directory)
    now_ts = time.time()

    existing_doc: Optional[Dict[str, Any]] = None
    if os.path.isfile(dest_path):
        try:
            with open(dest_path, "r", encoding="utf-8") as fh:
                parsed_existing = json.load(fh)
            if isinstance(parsed_existing, dict) and isinstance(parsed_existing.get("airspaces"), list):
                existing_doc = parsed_existing
        except Exception:
            existing_doc = None

    if not force and existing_doc is not None:
        existing_count = int(existing_doc.get("count") or len(existing_doc.get("airspaces") or ()))
        gen_ts = _parse_iso_ts(existing_doc.get("generated_at") or existing_doc.get("fetched_at"))
        if existing_count > 0 and gen_ts is not None and (now_ts - gen_ts) < CA_AIRSPACE_SYNC_INTERVAL_SECONDS:
            return {
                "updated": False,
                "reason": "already_current",
                "generated_at": existing_doc.get("generated_at") or existing_doc.get("fetched_at"),
                "source": existing_doc.get("source") or CA_AIRSPACE_SOURCE_LABEL,
                "count": existing_count,
                "path": dest_path,
            }

    if not allow_network or os.environ.get("PYTEST_CURRENT_TEST"):
        return {
            "updated": False,
            "reason": "network_disabled" if not allow_network else "pytest_skipped",
            "generated_at": (existing_doc or {}).get("generated_at"),
            "source": CA_AIRSPACE_SOURCE_LABEL,
            "count": int((existing_doc or {}).get("count") or 0),
            "path": dest_path,
        }

    validated_url = validate_allowed_https_url(CA_AIRSPACE_URL, CA_AIRSPACE_ALLOWED_HOSTS)
    req = urllib.request.Request(
        validated_url,
        headers={
            "User-Agent": CA_AIRSPACE_USER_AGENT,
            "Accept": "text/plain, */*",
        },
    )
    with _urlopen_with_ssl_fallback(
        req, timeout=timeout, allowed_hosts=CA_AIRSPACE_ALLOWED_HOSTS
    ) as resp:
        raw_bytes = _read_response_bounded(resp, MAX_CA_AIRSPACE_BYTES)

    text = raw_bytes.decode("utf-8", errors="ignore")
    airspaces = parse_openair_class_f(text, tolerance_deg=tolerance_deg)
    if not airspaces:
        raise RuntimeError("Parsed 0 Canadian Class F airspaces from OpenAir payload.")

    generated_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out_doc: Dict[str, Any] = {
        "generated_at": generated_iso,
        "source": CA_AIRSPACE_SOURCE_LABEL,
        "url": CA_AIRSPACE_URL,
        "count": len(airspaces),
        "airspaces": airspaces,
    }
    _atomic_write_json(dest_path, out_doc)
    clear_sua_cache()

    return {
        "updated": True,
        "generated_at": generated_iso,
        "source": CA_AIRSPACE_SOURCE_LABEL,
        "count": len(airspaces),
        "size_bytes": os.path.getsize(dest_path),
        "path": dest_path,
    }


def _main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sync Canadian Class F Special Use Airspace (CYR/CYA/CYD) to data/ca_sua.json."
    )
    parser.add_argument("--force", action="store_true", help="Force re-download even if current.")
    parser.add_argument("--data-dir", default=DATA_DIR, help=f"Target data directory (default: {DATA_DIR}).")
    args = parser.parse_args(argv)

    meta = sync_canada_airspace(directory=args.data_dir, force=args.force, allow_network=True)
    print(
        f"Canadian Class F airspace {'updated' if meta.get('updated') else 'up-to-date'}: "
        f"{meta.get('path')} ({meta.get('count', 0)} airspaces)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
