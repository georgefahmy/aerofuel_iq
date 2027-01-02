#!/usr/bin/env python3
"""
osm_fbo_enrich.py
Polite, stdlib-only OpenStreetMap Overpass API FBO enrichment utility for AvGas Map.

Discovers unpriced FBO names and optional contact metadata (`aeroway=fbo` and
aviation fuel operators) near US airports with FAA-reported fuel and unpriced
Canadian airports, then non-destructively seeds matched FBOs into
`FBODirectoryStore` with `source="osm_fbo_seed"`.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

try:
    from .airnav_client import (
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
        validate_allowed_https_url,
    )
    from .db import get_default_db_path
except ImportError:
    from airnav_client import (
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
        validate_allowed_https_url,
    )
    from db import get_default_db_path

OVERPASS_API_URL = "https://overpass-api.de/api/interpreter"
OVERPASS_ALLOWED_HOSTS = frozenset({"overpass-api.de", "overpass.kumi.systems"})
OSM_FBO_MAX_DIST_NM = 1.5
GENERIC_FBO_NAMES = frozenset(
    {
        "airport",
        "hangar",
        "terminal",
        "fbo",
        "fuel",
        "avgas",
        "100ll",
        "jet-a",
        "runway",
        "apron",
        "ramp",
        "self serve",
        "self-serve",
    }
)

OSM_USER_AGENT = "AvGas-Map/4.14 (+https://avgas-map.com)"
OVERPASS_AROUND_METERS = 2800  # ~1.51 NM
MAX_OVERPASS_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MB
_EARTH_RADIUS_NM = 3440.065

_AVIATION_FUEL_TAG_KEYS = (
    "fuel:avgas",
    "fuel:100ll",
    "fuel:jet_a",
    "fuel:jeta",
    "fuel:jet-a",
    "fuel:aviation",
)
_AVIATION_NAME_HINTS = (
    "aviation",
    "fbo",
    "flight",
    "aero",
    "airways",
    "air service",
    "air center",
    "air centre",
    "flying club",
    "jet center",
    "jet centre",
    "avgas",
    "skyservice",
    "signature",
    "atlantic",
    "million air",
    "sheltair",
    "modern aviation",
    "cutter",
    "tac air",
    "clay lacy",
)


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * (math.sin(dlam / 2.0) ** 2)
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return _EARTH_RADIUS_NM * c


def _safe_coord(val: Any, min_val: float, max_val: float) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or not (min_val <= num <= max_val):
        return None
    return num


def _extract_element_coords(elem: Dict[str, Any]) -> Optional[Tuple[float, float]]:
    """Extract (lat, lon) from an OSM node (`lat`/`lon`) or way/relation (`center`)."""
    etype = str(elem.get("type") or "").strip().lower()
    if etype == "node":
        lat = _safe_coord(elem.get("lat"), -90.0, 90.0)
        lon = _safe_coord(elem.get("lon"), -180.0, 180.0)
        if lat is not None and lon is not None:
            return (lat, lon)
        return None

    center = elem.get("center")
    if isinstance(center, dict):
        lat = _safe_coord(center.get("lat"), -90.0, 90.0)
        lon = _safe_coord(center.get("lon"), -180.0, 180.0)
        if lat is not None and lon is not None:
            return (lat, lon)

    # Graceful fallback if a way/relation payload already flattened lat/lon
    lat = _safe_coord(elem.get("lat"), -90.0, 90.0)
    lon = _safe_coord(elem.get("lon"), -180.0, 180.0)
    if lat is not None and lon is not None:
        return (lat, lon)
    return None


def _is_fbo_or_aviation_fuel_element(tags: Dict[str, Any]) -> bool:
    """Return True if OSM tags indicate an FBO or aviation fuel operator."""
    if not isinstance(tags, dict) or not tags:
        return False

    aeroway = str(tags.get("aeroway") or "").strip().lower()
    if aeroway in ("fbo", "fuel"):
        return True

    for key in _AVIATION_FUEL_TAG_KEYS:
        val = str(tags.get(key) or "").strip().lower()
        if val and val not in ("no", "false", "0"):
            return True

    amenity = str(tags.get("amenity") or "").strip().lower()
    if amenity == "fuel":
        if aeroway:
            return True
        combined = " ".join(
            str(tags.get(k) or "") for k in ("name", "operator", "brand", "description")
        ).lower()
        if any(hint in combined for hint in _AVIATION_NAME_HINTS):
            return True

    return False


_HTML_TAG_RE = re.compile(r"<[^>]*>")
_CTRL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_EMAIL_RE = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def _sanitize_plain_text(raw_val: Any, max_len: int = 120) -> str:
    text = str(raw_val or "")
    prev = None
    while prev != text:
        prev = text
        text = _HTML_TAG_RE.sub("", text)
    text = text.replace("<", "").replace(">", "")
    text = _CTRL_CHARS_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def _normalize_fbo_key(raw_name: Any) -> str:
    cleaned = _sanitize_plain_text(raw_name, max_len=120).lower()
    key = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    return key[:120]


def _sanitize_phone(raw_phone: Any) -> str:
    val = _sanitize_plain_text(raw_phone, max_len=48)
    if not val or val.upper() in ("N/A", "NONE", "UNKNOWN", "-"):
        return ""
    return val[:48]


def _sanitize_website(raw_website: Any) -> str:
    val = str(raw_website or "").strip()
    if not val:
        return ""
    if _CTRL_CHARS_RE.search(val) or any(ch.isspace() for ch in val):
        return ""
    parsed = urllib.parse.urlsplit(val)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return val[:255]


def _is_generic_or_short_fbo_name(clean_name: str) -> bool:
    """Filter out blank, short (< 3 chars), or generic non-FBO labels."""
    if not clean_name:
        return True
    stripped = clean_name.strip()
    if len(stripped) < 3:
        return True
    low = re.sub(r"\s+", " ", stripped.lower())
    if low in GENERIC_FBO_NAMES:
        return True
    normalized = _normalize_fbo_key(stripped)
    if not normalized or len(normalized) < 3 or normalized in GENERIC_FBO_NAMES:
        return True
    return False


def _sanitize_osm_email(raw_email: Any) -> str:
    text = str(raw_email or "").strip().lower()
    if not text:
        return ""
    if text.startswith("mailto:"):
        text = text[7:].strip()
    if len(text) > 254 or not _EMAIL_RE.match(text):
        return ""
    return text


def parse_overpass_fbo_elements(
    overpass_json: Dict[str, Any],
    target_airports: List[Dict[str, Any]],
    max_dist_nm: float = OSM_FBO_MAX_DIST_NM,
) -> List[Dict[str, Any]]:
    """
    Offline-testable parser for Overpass JSON responses.

    - Extracts `name` (and optional `phone`, `website`, `email`) from OSM `node`
      (`lat`/`lon`) and `way`/`relation` (`center.lat`/`center.lon`) elements
      tagged `aeroway=fbo` or aviation fuel operator.
    - Filters out generic/empty names (`len < 3` or in `GENERIC_FBO_NAMES`).
    - Matches each OSM FBO to its nearest airport in `target_airports` within
      `max_dist_nm` (great-circle NM) and deduplicates by `(icao, normalized_name)`.
    - Returns `[{"icao", "name", "phone", "website", "email", "dist_nm", "osm_id", "source": "osm_fbo_seed"}]`.
    """
    if not isinstance(overpass_json, dict) or not target_airports:
        return []
    elements = overpass_json.get("elements")
    if not isinstance(elements, list) or not elements:
        return []

    airports_clean: List[Tuple[str, float, float]] = []
    for apt in target_airports:
        if not isinstance(apt, dict):
            continue
        raw_icao = str(apt.get("icao") or apt.get("faa") or "").upper().strip()
        clean_icao = re.sub(r"[^A-Z0-9]", "", raw_icao)
        lat = _safe_coord(apt.get("lat"), -90.0, 90.0)
        lon = _safe_coord(apt.get("lon"), -180.0, 180.0)
        if clean_icao and lat is not None and lon is not None:
            airports_clean.append((clean_icao, lat, lon))

    if not airports_clean:
        return []

    max_dist = max(0.0, float(max_dist_nm))
    dedup: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for elem in elements:
        if not isinstance(elem, dict):
            continue
        tags = elem.get("tags")
        if not isinstance(tags, dict) or not _is_fbo_or_aviation_fuel_element(tags):
            continue

        coords = _extract_element_coords(elem)
        if coords is None:
            continue
        elat, elon = coords

        raw_name = tags.get("name") or tags.get("operator") or ""
        clean_name = _sanitize_plain_text(raw_name, max_len=120)
        if _is_generic_or_short_fbo_name(clean_name):
            continue
        display_name = clean_name
        name_key = _normalize_fbo_key(display_name)
        if _is_generic_or_short_fbo_name(display_name):
            continue

        best_icao: Optional[str] = None
        best_dist: Optional[float] = None
        for icao, alat, alon in airports_clean:
            # Fast bounding-box reject before haversine (~1 deg lat = 60 NM)
            if abs(elat - alat) > (max_dist / 60.0) + 0.05:
                continue
            d_nm = _haversine_nm(elat, elon, alat, alon)
            if best_dist is None or d_nm < best_dist:
                best_dist = d_nm
                best_icao = icao

        if best_icao is None or best_dist is None or best_dist > max_dist:
            continue

        phone = _sanitize_phone(tags.get("phone") or tags.get("contact:phone") or "")
        website = _sanitize_website(
            tags.get("website") or tags.get("contact:website") or tags.get("url") or ""
        )
        email = _sanitize_osm_email(tags.get("email") or tags.get("contact:email") or "")

        etype = str(elem.get("type") or "node").strip().lower()
        eid = elem.get("id")
        osm_id = f"{etype}/{eid}" if eid is not None else etype

        candidate = {
            "icao": best_icao,
            "name": display_name,
            "phone": phone,
            "website": website,
            "email": email,
            "dist_nm": round(best_dist, 3),
            "osm_id": osm_id,
            "source": "osm_fbo_seed",
        }

        dedup_key = (best_icao, name_key)
        existing = dedup.get(dedup_key)
        if existing is None:
            dedup[dedup_key] = candidate
        else:
            # Merge missing contact metadata and keep the closer coordinate match
            if candidate["dist_nm"] < existing["dist_nm"]:
                merged = dict(candidate)
                merged["phone"] = merged["phone"] or existing["phone"]
                merged["website"] = merged["website"] or existing["website"]
                merged["email"] = merged["email"] or existing["email"]
                dedup[dedup_key] = merged
            else:
                if not existing["phone"] and candidate["phone"]:
                    existing["phone"] = candidate["phone"]
                if not existing["website"] and candidate["website"]:
                    existing["website"] = candidate["website"]
                if not existing["email"] and candidate["email"]:
                    existing["email"] = candidate["email"]

    results = list(dedup.values())
    results.sort(key=lambda item: (item["icao"], item["dist_nm"], item["name"].lower()))
    return results


def seed_osm_fbo_matches(
    matches: List[Dict[str, Any]],
    db_path: Optional[str] = None,
) -> Dict[str, int]:
    """
    Non-destructively seed matched OSM FBOs into `FBODirectoryStore(db_path)`.
    - Never overwrites existing non-empty `email`, `phone`, or `website`.
    - Sets `source="osm_fbo_seed"` on inserted rows.
    - Never queues or sends any email.
    """
    try:
        from .fbo_directory import FBODirectoryStore, normalize_fbo_key, sanitize_fbo_name
    except ImportError:
        from fbo_directory import FBODirectoryStore, normalize_fbo_key, sanitize_fbo_name

    resolved_db = db_path or get_default_db_path()
    store = FBODirectoryStore(resolved_db)

    now = time.time()
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    inserted = 0
    updated = 0
    skipped = 0

    with store._write_tx() as conn:
        for match in matches or []:
            if not isinstance(match, dict):
                continue
            clean_icao = re.sub(r"[^A-Z0-9]", "", str(match.get("icao") or "").upper().strip())
            if not clean_icao or len(clean_icao) < 3:
                skipped += 1
                continue

            raw_name = _sanitize_plain_text(match.get("name"), max_len=120)
            if _is_generic_or_short_fbo_name(raw_name):
                skipped += 1
                continue
            clean_name = sanitize_fbo_name(raw_name)
            name_key = normalize_fbo_key(clean_name)

            clean_phone = _sanitize_phone(match.get("phone"))
            clean_website = _sanitize_website(match.get("website"))
            clean_email = _sanitize_osm_email(match.get("email"))
            osm_ref = _sanitize_plain_text(match.get("osm_id"), max_len=48)
            notes = f"OpenStreetMap FBO seed ({osm_ref})" if osm_ref else "OpenStreetMap FBO seed"

            existing = conn.execute(
                "SELECT id, phone, email, website, source FROM fbos WHERE icao = ? AND name_key = ?",
                (clean_icao, name_key),
            ).fetchone()
            if existing:
                fbo_id = int(existing[0])
                ex_phone = str(existing[1] or "").strip()
                ex_email = str(existing[2] or "").strip()
                ex_website = str(existing[3] or "").strip()
                ex_source = str(existing[4] or "").strip()

                new_phone = ex_phone or clean_phone
                new_email = ex_email or clean_email
                new_website = ex_website or clean_website
                new_source = ex_source or "osm_fbo_seed"

                if (
                    new_phone != ex_phone
                    or new_email != ex_email
                    or new_website != ex_website
                ):
                    conn.execute(
                        "UPDATE fbos SET phone = ?, email = ?, website = ?, source = ?, "
                        "updated_at = ?, updated_iso = ? WHERE id = ?",
                        (new_phone, new_email, new_website, new_source, now, iso, fbo_id),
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
                    ") VALUES (?, ?, ?, '', ?, ?, ?, '', '', ?, '{}', NULL, '', 'osm_fbo_seed', 'osm_fbo_seed', ?, ?, ?, ?)",
                    (
                        clean_icao,
                        clean_name,
                        name_key,
                        clean_phone,
                        clean_email,
                        clean_website,
                        notes,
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
        "total_matches": len(matches or []),
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "total_fbos": total_fbos,
    }


def _build_overpass_batch_query(batch_airports: List[Dict[str, Any]], around_m: int = OVERPASS_AROUND_METERS) -> str:
    """Build a compact Overpass QL query for `aeroway=fbo` around a batch of airports."""
    clauses: List[str] = []
    for apt in batch_airports:
        lat = _safe_coord(apt.get("lat"), -90.0, 90.0)
        lon = _safe_coord(apt.get("lon"), -180.0, 180.0)
        if lat is None or lon is None:
            continue
        clauses.append(f'  nwr(around:{int(around_m)},{lat:.5f},{lon:.5f})["aeroway"="fbo"];')
    if not clauses:
        return ""
    return "[out:json][timeout:25];\n(\n" + "\n".join(clauses) + "\n);\nout center tags;"


def fetch_osm_fbos_for_airports(
    target_airports: List[Dict[str, Any]],
    *,
    allow_network: bool = True,
    batch_size: int = 25,
    delay_s: float = 1.5,
    overpass_url: str = OVERPASS_API_URL,
    max_dist_nm: float = OSM_FBO_MAX_DIST_NM,
    timeout: int = 30,
) -> List[Dict[str, Any]]:
    """
    Query the OpenStreetMap Overpass API politely in batches for `aeroway=fbo`
    around `target_airports`.

    Always skips outbound network calls when `PYTEST_CURRENT_TEST` is set or
    `allow_network` is False.
    """
    if not allow_network or os.environ.get("PYTEST_CURRENT_TEST"):
        return []
    if not target_airports:
        return []

    validate_allowed_https_url(overpass_url, OVERPASS_ALLOWED_HOSTS)

    valid_airports = [
        apt
        for apt in target_airports
        if isinstance(apt, dict)
        and (apt.get("icao") or apt.get("faa"))
        and _safe_coord(apt.get("lat"), -90.0, 90.0) is not None
        and _safe_coord(apt.get("lon"), -180.0, 180.0) is not None
    ]
    if not valid_airports:
        return []

    step = max(1, min(100, int(batch_size)))
    all_dedup: Dict[Tuple[str, str], Dict[str, Any]] = {}
    num_batches = (len(valid_airports) + step - 1) // step

    for batch_idx in range(num_batches):
        batch = valid_airports[batch_idx * step : (batch_idx + 1) * step]
        ql = _build_overpass_batch_query(batch)
        if not ql:
            continue

        body = urllib.parse.urlencode({"data": ql}).encode("utf-8")
        req = urllib.request.Request(
            overpass_url,
            data=body,
            method="POST",
            headers={
                "User-Agent": OSM_USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "Accept": "application/json",
            },
        )

        try:
            with _urlopen_with_ssl_fallback(
                req,
                timeout=timeout,
                allowed_hosts=OVERPASS_ALLOWED_HOSTS,
            ) as resp:
                raw_bytes = _read_response_bounded(resp, MAX_OVERPASS_RESPONSE_BYTES)
            payload = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except Exception as exc:
            logger.warning(
                "OSM Overpass batch %d/%d failed: %s", batch_idx + 1, num_batches, exc
            )
            payload = None

        if isinstance(payload, dict):
            batch_matches = parse_overpass_fbo_elements(
                payload, batch, max_dist_nm=max_dist_nm
            )
            for item in batch_matches:
                key = (item["icao"], _normalize_fbo_key(item["name"]))
                existing = all_dedup.get(key)
                if existing is None or item["dist_nm"] < existing["dist_nm"]:
                    all_dedup[key] = item

        if delay_s > 0 and (batch_idx + 1) < num_batches:
            time.sleep(float(delay_s))

    results = list(all_dedup.values())
    results.sort(key=lambda item: (item["icao"], item["dist_nm"], item["name"].lower()))
    return results


def select_target_airports_for_osm_enrichment(
    airports: Iterable[Dict[str, Any]],
    *,
    limit: int = 300,
) -> List[Dict[str, Any]]:
    """
    Select US `faa_reports_fuel=True` airports with 0 priced FBOs plus unpriced
    Canadian airports for OSM FBO discovery.
    """
    targets: List[Dict[str, Any]] = []
    seen_icaos = set()

    for apt in airports or []:
        if not isinstance(apt, dict):
            continue
        icao = re.sub(r"[^A-Z0-9]", "", str(apt.get("icao") or "").upper().strip())
        if not icao or icao in seen_icaos:
            continue
        if apt.get("fbos"):
            continue
        if _safe_coord(apt.get("lat"), -90.0, 90.0) is None or _safe_coord(apt.get("lon"), -180.0, 180.0) is None:
            continue

        country = str(apt.get("country") or "US").upper().strip()
        is_us_fuel = country == "US" and bool(apt.get("faa_reports_fuel"))
        is_ca_unpriced = country == "CA" and not bool(apt.get("no_fuel_reported"))
        if is_us_fuel or is_ca_unpriced:
            seen_icaos.add(icao)
            targets.append(apt)

    targets.sort(key=lambda a: (0 if str(a.get("country") or "US").upper() == "US" else 1, str(a.get("icao") or "")))
    if limit and int(limit) > 0:
        return targets[: int(limit)]
    return targets


def _load_catalog_airports(data_dir: Optional[str] = None) -> List[Dict[str, Any]]:
    try:
        from . import core as core_mod
    except ImportError:
        import core as core_mod

    catalog = core_mod.load_catalog(directory=data_dir or core_mod.DATA_DIR)
    if isinstance(catalog, dict) and isinstance(catalog.get("airports"), list):
        return catalog["airports"]
    return []


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Discover and optionally seed OpenStreetMap FBOs into AvGas Map FBO Directory."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Query Overpass and print matched FBOs without writing to SQLite (default).",
    )
    mode.add_argument(
        "--seed",
        action="store_true",
        help="Non-destructively seed matched FBOs into FBODirectoryStore (source='osm_fbo_seed').",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=300,
        help="Maximum number of target airports to query (default: 300).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=25,
        help="Airports per Overpass batch query (default: 25).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=1.5,
        help="Seconds to sleep between Overpass batches (default: 1.5).",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Override AvGas Map data directory.",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Override SQLite DB path for --seed.",
    )
    args = parser.parse_args(argv)

    airports = _load_catalog_airports(data_dir=args.data_dir)
    targets = select_target_airports_for_osm_enrichment(airports, limit=args.limit)
    print(
        f"[osm_fbo_enrich] Selected {len(targets)} target airports "
        f"(limit={args.limit}, batch_size={args.batch_size}, delay={args.delay}s)"
    )

    matches = fetch_osm_fbos_for_airports(
        targets,
        allow_network=True,
        batch_size=args.batch_size,
        delay_s=args.delay,
    )
    print(f"[osm_fbo_enrich] Matched {len(matches)} OSM FBOs within {OSM_FBO_MAX_DIST_NM} NM")
    for m in matches[:25]:
        print(
            f"  {m['icao']}: {m['name']} ({m['dist_nm']:.2f} NM, {m['osm_id']})"
            + (f" | {m['phone']}" if m.get("phone") else "")
        )
    if len(matches) > 25:
        print(f"  ... and {len(matches) - 25} more")

    if args.seed and not args.dry_run:
        res = seed_osm_fbo_matches(matches, db_path=args.db_path)
        print(
            f"[osm_fbo_enrich] Seeded: inserted={res['inserted']} "
            f"updated={res['updated']} skipped={res['skipped']} total_fbos={res['total_fbos']}"
        )
    else:
        print("[osm_fbo_enrich] Dry run complete (pass --seed to write to SQLite).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
