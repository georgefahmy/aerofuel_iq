#!/usr/bin/env python3
"""
customs_aoe.py
Official CBSA (Canada) + US CBP (United States) Customs Airport of Entry (AOE)
parsers, local cache loader, and cross-border clearance helpers for AvGas Map.

100% offline-testable parsers for:
- CBSA Directory of Offices & Services JSON (AOE, AOE/15, AOE/CAN, AOE/15/SEAPL, NEXUS/AIR, AOE/CARGO, AOE/M)
- US CBP General Aviation Airports HTML table (with synthetic K/P prefix normalization & USDA preclearance)
- US eCFR Title 19 CFR § 122.13 (International Airports) & § 122.15 (User Fee Airports) XML
"""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from bs4 import BeautifulSoup

try:
    from .airnav_client import (
        DEFAULT_USER_AGENT,
        MAX_HTTP_TEXT_BYTES,
        _read_http_text,
        _urlopen_with_ssl_fallback,
    )
except ImportError:
    from airnav_client import (
        DEFAULT_USER_AGENT,
        MAX_HTTP_TEXT_BYTES,
        _read_http_text,
        _urlopen_with_ssl_fallback,
    )

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
DATA_DIR = os.environ.get("AEROFUEL_DATA_DIR") or os.path.join(PROJECT_ROOT, "data")

CBSA_OFFICES_URL = "https://www.cbsa-asfc.gc.ca/data/cbsa-offices-services-bureaux-asfc-en.json"
CBP_GA_AIRPORTS_URL = "https://www.cbp.gov/travel/general-aviation-processing/general-aviation-airports"
CBP_FACT_SHEETS_URL = "https://www.cbp.gov/newsroom/publications/general-aviation-airport-fact-sheets"
ECFR_BASE_URL = "https://www.ecfr.gov/api/versioner/v1/full"

CUSTOMS_AOE_ALLOWED_HOSTS = frozenset({
    "www.cbsa-asfc.gc.ca",
    "www.cbp.gov",
    "www.ecfr.gov",
})
CUSTOMS_AOE_FILENAME = "customs_aoe.json"
CUSTOMS_AOE_SYNC_INTERVAL_SECONDS = 30 * 86400
CBSA_TRC_PHONE = "1-888-226-7277"

# Aviation customs service codes recognized in CBSA directory JSON
_CBSA_ALL_AVIATION_CODES = frozenset({
    "AOE",
    "AOE/15",
    "AOE/CAN",
    "AOE/15/SEAPL",
    "NEXUS/AIR",
    "AOE/CARGO",
    "AOE/M",
})
_CBSA_GA_PASSENGER_CODES = frozenset({
    "AOE",
    "AOE/15",
    "AOE/CAN",
    "AOE/15/SEAPL",
})
_CBSA_LAND_NON_CANPASS_CODES = frozenset({"AOE", "AOE/15"})
_CBSA_NON_CANPASS_CODES = frozenset({"AOE", "AOE/15", "AOE/15/SEAPL"})
_CBSA_WATER_PREFIXES = ("CAP", "CPZ", "CPF", "CNV", "CRL", "CSA", "CAD")

_AIRPORT_CODE_RE = re.compile(r"^[A-Z0-9]{3,5}$")
_CA_PAREN_CODE_RE = re.compile(r"\(([A-Z0-9]{3,4}(?:\s*/\s*[A-Z0-9]{3,4})*)\)")
_ECFR_PAREN_CODE_RE = re.compile(r"\(([A-Z0-9]{3,4})\)")
_CLEAN_NAME_RE = re.compile(r"[^A-Z0-9]+")

_CACHE_LOCK = threading.Lock()
_CACHE_DIR_ABS: Optional[str] = None
_CACHE_MTIME_NS: Optional[int] = None
_CACHE_MAP: Dict[str, Dict[str, Any]] = {}


def _clean_ws(val: Any) -> str:
    return re.sub(r"\s+", " ", str(val or "")).strip()


def _normalize_airport_name_key(name: Any) -> str:
    """Normalize an airport name or location string into a comparable uppercase token."""
    cleaned = _CLEAN_NAME_RE.sub(" ", str(name or "").upper()).strip()
    return cleaned


def _normalize_cbsa_service_code(raw: Any) -> Optional[str]:
    """Map a CBSA service code/description token to a canonical aviation service code."""
    s = _clean_ws(raw).upper()
    if not s:
        return None
    # Direct exact codes first
    if s in _CBSA_ALL_AVIATION_CODES:
        return s
    # Common hyphen/space variants
    compact = s.replace(" ", "").replace("-", "/")
    if compact in _CBSA_ALL_AVIATION_CODES:
        return compact
    if "AOE/15/SEAPL" in compact or "AOE/SEAPL" in compact or ("AOE/15" in compact and "SEAPL" in compact):
        return "AOE/15/SEAPL"
    if "AOE/CAN" in compact or "CANPASS" in s:
        return "AOE/CAN"
    if "AOE/CARGO" in compact:
        return "AOE/CARGO"
    if "NEXUS/AIR" in compact or ("NEXUS" in s and "AIR" in s):
        return "NEXUS/AIR"
    if "AOE/15" in compact:
        return "AOE/15"
    if compact == "AOE/M" or "AOE/M" in compact:
        return "AOE/M"
    if re.search(r"\bAOE\b", s):
        return "AOE"
    return None


def _build_cbsa_service_lookup(raw_services: Any) -> Dict[str, str]:
    """Normalize CBSA top-level `services` dict or list into {service_id_str: canonical_code}."""
    lookup: Dict[str, str] = {}
    if isinstance(raw_services, dict):
        for sid, val in raw_services.items():
            sid_key = str(sid).strip()
            code: Optional[str] = None
            if isinstance(val, str):
                code = _normalize_cbsa_service_code(val)
            elif isinstance(val, dict):
                for fk in ("code", "service_code", "serviceCode", "abbr", "short_name", "name", "label", "title", "en"):
                    if val.get(fk):
                        code = _normalize_cbsa_service_code(val.get(fk))
                        if code:
                            break
            if code:
                lookup[sid_key] = code
                lookup[sid_key.upper()] = code
    elif isinstance(raw_services, list):
        for item in raw_services:
            if not isinstance(item, dict):
                continue
            sid_raw = (
                item.get("number")
                if item.get("number") is not None
                else item.get("id")
                if item.get("id") is not None
                else item.get("service_id")
                if item.get("service_id") is not None
                else item.get("key")
                if item.get("key") is not None
                else item.get("code")
            )
            if sid_raw is None:
                continue
            sid_key = str(sid_raw).strip()
            code = None
            for fk in ("code", "service_code", "serviceCode", "abbr", "short_name", "name", "label", "title", "en"):
                if item.get(fk):
                    code = _normalize_cbsa_service_code(item.get(fk))
                    if code:
                        break
            if code:
                lookup[sid_key] = code
                lookup[sid_key.upper()] = code
    return lookup


def _extract_cbsa_office_services(office: Dict[str, Any], svc_lookup: Dict[str, str]) -> Set[str]:
    """Resolve an office's service IDs/codes against the CBSA service lookup."""
    raw = office.get("services")
    if raw is None:
        raw = office.get("service_ids") or office.get("serviceCodes") or []
    tokens: List[Any] = []
    if isinstance(raw, (list, tuple, set)):
        tokens = list(raw)
    elif isinstance(raw, str):
        tokens = [t.strip() for t in re.split(r"[,;]+", raw) if t.strip()]
    elif isinstance(raw, dict):
        tokens = list(raw.keys())

    matched: Set[str] = set()
    for tok in tokens:
        if isinstance(tok, dict):
            tid = tok.get("id") or tok.get("service_id") or tok.get("code") or tok.get("name")
            if tid is not None:
                sid_s = str(tid).strip()
                mapped = svc_lookup.get(sid_s) or svc_lookup.get(sid_s.upper()) or _normalize_cbsa_service_code(sid_s)
                if mapped:
                    matched.add(mapped)
            continue
        sid_s = str(tok).strip()
        if not sid_s:
            continue
        mapped = svc_lookup.get(sid_s) or svc_lookup.get(sid_s.upper()) or _normalize_cbsa_service_code(sid_s)
        if mapped:
            matched.add(mapped)
    return matched


def _extract_cbsa_codes(office: Dict[str, Any]) -> List[str]:
    """Extract one or more valid airport codes from a CBSA office dict (handling slash-joined codes)."""
    raw_candidates: List[str] = []
    for fk in ("icao", "airport_code", "airportCode", "ident", "loc_code", "code", "airport", "iata"):
        val = office.get(fk)
        if isinstance(val, str) and val.strip():
            raw_candidates.append(val.strip())

    # Fallback: scan office name / title for parenthesized codes like "Victoria International (CYYJ/CAP5)"
    if not raw_candidates:
        for fk in ("name", "office", "office_name", "title", "airport_name"):
            val = office.get(fk)
            if isinstance(val, str) and val:
                for m in _CA_PAREN_CODE_RE.finditer(val.upper()):
                    raw_candidates.append(m.group(1))

    codes: List[str] = []
    seen: Set[str] = set()
    for raw in raw_candidates:
        parts = re.split(r"[/,;|\s]+", raw.upper().strip())
        for part in parts:
            tok = part.strip("()[]{}")
            if not tok or not _AIRPORT_CODE_RE.match(tok):
                continue
            # Reject purely numeric CBSA office IDs (e.g. "0811", "497")
            if tok.isdigit() or not any(ch.isalpha() for ch in tok):
                continue
            if tok not in seen:
                seen.add(tok)
                codes.append(tok)
    return codes


def _format_cbsa_hours_summary(office: Dict[str, Any]) -> str:
    """Build a concise human-readable hours summary from CBSA office metadata."""
    for fk in ("hours_summary", "aoe_hours", "air_hours", "hours_of_service", "hours", "operating_hours", "schedule", "hrs"):
        val = office.get(fk)
        if isinstance(val, str) and val.strip():
            return _clean_ws(val)[:160]
        if isinstance(val, list) and val:
            parts = []
            for entry in val[:2]:
                if not isinstance(entry, dict):
                    continue
                desc = _clean_ws(entry.get("descriptionEn") or entry.get("description") or "")
                if desc:
                    parts.append(desc)
                for oh in (entry.get("officeHours") or [])[:2]:
                    if not isinstance(oh, dict):
                        continue
                    lbl = _clean_ws(oh.get("labelEn") or oh.get("label") or "")
                    st = _clean_ws(oh.get("start") or "")
                    en = _clean_ws(oh.get("end") or "")
                    if lbl and st and en:
                        parts.append(f"{lbl}: {st}-{en}")
                    elif lbl:
                        parts.append(lbl)
            if parts:
                return "; ".join(parts)[:160]
        if isinstance(val, dict) and val:
            # e.g. {"en": "08:00-20:00 daily"} or {"mon": "08:00-17:00", ...}
            en_val = val.get("en") or val.get("summary")
            if isinstance(en_val, str) and en_val.strip():
                return _clean_ws(en_val)[:160]
            parts = []
            for k, v in list(val.items())[:4]:
                sv = _clean_ws(v)
                if sv:
                    parts.append(f"{k}: {sv}")
            if parts:
                return "; ".join(parts)[:160]
    return ""


def _extract_cbsa_phone(office: Dict[str, Any]) -> str:
    raw_phone = office.get("phone") or office.get("trc_phone") or office.get("telephone")
    if isinstance(raw_phone, str) and raw_phone.strip():
        return _clean_ws(raw_phone)
    if isinstance(raw_phone, list):
        for item in raw_phone:
            if isinstance(item, dict):
                val = _clean_ws(item.get("value") or item.get("phone") or "")
                if val:
                    return val
            elif isinstance(item, str) and item.strip():
                return _clean_ws(item)
    return CBSA_TRC_PHONE


def _is_water_strip_code(code: str) -> bool:
    u = code.upper().strip()
    return any(u.startswith(pref) for pref in _CBSA_WATER_PREFIXES)


def _compute_cbsa_fields(code: str, svc_set: Set[str], office_name: str, is_split_sibling: bool) -> Dict[str, Any]:
    """Compute canpass_only, seaplane_only, clearance_limit, and aoe_label for a CBSA entry."""
    code_is_water = _is_water_strip_code(code)
    has_land_aoe = bool(svc_set & _CBSA_LAND_NON_CANPASS_CODES)
    has_seapl = "AOE/15/SEAPL" in svc_set
    has_can = "AOE/CAN" in svc_set
    has_non_canpass = bool(svc_set & _CBSA_NON_CANPASS_CODES)

    # Determine seaplane_only:
    # - Water strip code (CAP5, CPZ9, etc.) -> seaplane_only = True
    # - Office ONLY has AOE/15/SEAPL (no land AOE / AOE/15 / AOE/CAN) -> seaplane_only = True
    # - Office name explicitly water/seaplane aerodrome with no land sibling -> seaplane_only = True
    name_upper = office_name.upper()
    name_says_seaplane = (
        not is_split_sibling
        and not has_land_aoe
        and any(tok in name_upper for tok in ("SEAPLANE", "WATER AERODROME", "FLOATPLANE"))
    )
    seaplane_only = bool(
        code_is_water
        or (has_seapl and not has_land_aoe and not has_can)
        or name_says_seaplane
    )

    # canpass_only: True when office ONLY has AOE/CAN and lacks AOE / AOE/15 / AOE/15/SEAPL
    canpass_only = bool(has_can and not has_non_canpass)

    if seaplane_only:
        if has_seapl or "AOE/15" in svc_set:
            aoe_label = "CBSA Seaplane AOE/15"
            clearance_limit: Any = "Up to 15 passengers (seaplane)"
        elif canpass_only:
            aoe_label = "CANPASS Only"
            clearance_limit = "CANPASS members only (seaplane)"
        else:
            aoe_label = "CBSA Seaplane AOE"
            clearance_limit = "All seaplanes"
    elif canpass_only:
        aoe_label = "CANPASS Only"
        clearance_limit = "CANPASS members only (up to 15)"
    elif "AOE" in svc_set:
        aoe_label = "CBSA AOE"
        clearance_limit = "All aircraft"
    elif "AOE/15" in svc_set:
        aoe_label = "CBSA AOE/15"
        clearance_limit = "Up to 15 passengers"
    else:
        aoe_label = "CBSA AOE"
        clearance_limit = "Verify CBSA clearance"

    return {
        "canpass_only": canpass_only,
        "seaplane_only": seaplane_only,
        "clearance_limit": clearance_limit,
        "aoe_label": aoe_label,
        "label": aoe_label,
    }


def parse_cbsa_offices_json(data: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """
    Parse official CBSA offices/services JSON into a dictionary keyed by airport ICAO/LID.
    Handles top-level `services` ID lookup, slash-joined codes (e.g. `CYYJ/CAP5`, `CYTZ/CPZ9`),
    water-strip detection, `CANPASS Only`, `AOE/15`, and `AOE` designations.
    """
    if not data:
        return {}

    if isinstance(data, dict):
        svc_lookup = _build_cbsa_service_lookup(data.get("services"))
        offices = (
            data.get("offices")
            if isinstance(data.get("offices"), list)
            else data.get("data")
            if isinstance(data.get("data"), list)
            else data.get("results")
            if isinstance(data.get("results"), list)
            else []
        )
    elif isinstance(data, list):
        svc_lookup = {}
        offices = data
    else:
        return {}

    merged_by_code: Dict[str, Dict[str, Any]] = {}

    for office in offices:
        if not isinstance(office, dict):
            continue
        svc_set = _extract_cbsa_office_services(office, svc_lookup)
        # Keep offices with at least one GA/passenger customs AOE service
        if not (svc_set & _CBSA_GA_PASSENGER_CODES):
            continue

        codes = _extract_cbsa_codes(office)
        if not codes:
            continue

        office_name = _clean_ws(
            office.get("name")
            or office.get("office_name")
            or office.get("office")
            or office.get("title")
            or ""
        )
        province = _clean_ws(
            office.get("province")
            or office.get("prov")
            or office.get("province_code")
            or office.get("state")
            or ""
        ).upper()
        hours_summary = _format_cbsa_hours_summary(office)
        phone = _extract_cbsa_phone(office)
        is_split = len(codes) > 1

        for code in codes:
            existing = merged_by_code.get(code)
            if existing is not None:
                combined_svcs = set(existing.get("services") or ()) | svc_set
                comb_name = existing.get("office_name") or office_name
                comb_hours = existing.get("hours_summary") or hours_summary
                comb_prov = existing.get("province") or province
                computed = _compute_cbsa_fields(code, combined_svcs, comb_name, is_split_sibling=is_split)
                existing.update(computed)
                existing["services"] = sorted(combined_svcs)
                existing["office_name"] = comb_name
                existing["province"] = comb_prov
                existing["hours_summary"] = comb_hours
                existing["intl_aoe"] = "AOE" in combined_svcs
                existing["nexus_air"] = "NEXUS/AIR" in combined_svcs
                continue

            computed = _compute_cbsa_fields(code, svc_set, office_name, is_split_sibling=is_split)
            merged_by_code[code] = {
                "code": code,
                "agency": "CBSA",
                "country": "CA",
                "label": computed["label"],
                "aoe_label": computed["aoe_label"],
                "office_name": office_name,
                "province": province,
                "services": sorted(svc_set),
                "canpass_only": computed["canpass_only"],
                "seaplane_only": computed["seaplane_only"],
                "user_fee": False,
                "intl_aoe": "AOE" in svc_set,
                "nexus_air": "NEXUS/AIR" in svc_set,
                "clearance_limit": computed["clearance_limit"],
                "phone": phone,
                "hours_summary": hours_summary,
                "source": "CBSA",
            }

    return merged_by_code


def parse_ecfr_122_section_xml(xml_text: str) -> Set[str]:
    """
    Parse US eCFR Title 19 CFR § 122.13 (International Airports) or § 122.15 (User Fee Airports) XML
    and return a set of normalized uppercase airport codes and airport names for cross-tagging.
    """
    results: Set[str] = set()
    if not xml_text or not isinstance(xml_text, str):
        return results

    header_tokens = {"LOCATION", "NAME", "AIRPORT", "AIRPORT NAME", "CITY", "STATE", "CODE"}

    def _collect_text_tokens(text: str) -> None:
        clean = _clean_ws(text)
        if not clean:
            return
        upper = clean.upper()
        for m in _ECFR_PAREN_CODE_RE.finditer(upper):
            tok = m.group(1)
            if any(ch.isalpha() for ch in tok):
                results.add(tok)
        norm = _normalize_airport_name_key(clean)
        if norm and norm not in header_tokens and len(norm) >= 3:
            results.add(norm)
            if _AIRPORT_CODE_RE.match(norm) and any(ch.isalpha() for ch in norm):
                results.add(norm)

    try:
        root = ET.fromstring(xml_text)
        # Walk table rows (<ROW>/<ENT> or <TR>/<TD>) first
        for elem in root.iter():
            tag = elem.tag.split("}")[-1].upper()
            if tag in ("ROW", "TR"):
                cells = [
                    _clean_ws("".join(child.itertext()))
                    for child in elem
                    if child.tag.split("}")[-1].upper() in ("ENT", "TD")
                ]
                cells = [c for c in cells if c]
                if not cells:
                    continue
                if all(_normalize_airport_name_key(c) in header_tokens for c in cells):
                    continue
                for cell in cells:
                    _collect_text_tokens(cell)
                if len(cells) >= 2:
                    combo = _normalize_airport_name_key(f"{cells[0]} {cells[1]}")
                    if combo:
                        results.add(combo)
            elif tag in ("P", "FP", "LI"):
                txt = _clean_ws("".join(elem.itertext()))
                if txt:
                    for m in _ECFR_PAREN_CODE_RE.finditer(txt.upper()):
                        tok = m.group(1)
                        if any(ch.isalpha() for ch in tok):
                            results.add(tok)
    except ET.ParseError:
        # Resilient fallback for partial/non-strict XML snippets
        soup = BeautifulSoup(xml_text, "html.parser")
        for cell in soup.find_all(["ent", "td"]):
            _collect_text_tokens(cell.get_text(" ", strip=True))
        for m in _ECFR_PAREN_CODE_RE.finditer(xml_text.upper()):
            tok = m.group(1)
            if any(ch.isalpha() for ch in tok):
                results.add(tok)

    return results


def _matches_ecfr_set(
    codes: Iterable[str],
    description: str,
    city: str,
    state: str,
    ecfr_tokens: Set[str],
) -> bool:
    if not ecfr_tokens:
        return False
    for c in codes:
        cu = c.upper().strip()
        if cu and cu in ecfr_tokens:
            return True
    desc_norm = _normalize_airport_name_key(description)
    if desc_norm and desc_norm in ecfr_tokens:
        return True
    if desc_norm:
        # Also match stripped "AIRPORT" / "INTERNATIONAL" variants against eCFR names
        for suffix in (" INTERNATIONAL AIRPORT", " REGIONAL AIRPORT", " MUNICIPAL AIRPORT", " AIRPORT"):
            if desc_norm.endswith(suffix):
                stem = desc_norm[: -len(suffix)].strip()
                if stem and stem in ecfr_tokens:
                    return True
    city_state = _normalize_airport_name_key(f"{city} {state}")
    if city_state and desc_norm and f"{city_state} {desc_norm}" in ecfr_tokens:
        return True
    return False


def parse_cbp_ga_airports_html(
    html_text: str,
    known_idents: Optional[Set[str]] = None,
    intl_aoe_codes: Optional[Set[str]] = None,
    user_fee_codes: Optional[Set[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Parse the US CBP General Aviation Airports HTML table (5 columns:
    Airport Code, Description, City, State, USDA Preclear Yes/No).

    Normalizes synthetic K/P prefixes on 3-char FAA LIDs (e.g. K59B -> 59B, K0S9 -> 0S9)
    when `known_idents` is provided (or emits canonical stripped code + raw alias when omitted).
    Cross-tags `user_fee` (19 CFR § 122.15) and `intl_aoe` (19 CFR § 122.13).
    """
    if not html_text or not isinstance(html_text, str):
        return {}

    norm_known: Optional[Set[str]] = (
        {str(c).strip().upper() for c in known_idents if str(c).strip()}
        if known_idents is not None
        else None
    )
    norm_intl: Set[str] = {
        _normalize_airport_name_key(c) if " " in str(c).strip() else str(c).strip().upper()
        for c in (intl_aoe_codes or ())
        if str(c).strip()
    }
    norm_user_fee: Set[str] = {
        _normalize_airport_name_key(c) if " " in str(c).strip() else str(c).strip().upper()
        for c in (user_fee_codes or ())
        if str(c).strip()
    }

    soup = BeautifulSoup(html_text, "html.parser")
    results: Dict[str, Dict[str, Any]] = {}

    for table in soup.find_all("table"):
        for tr in table.find_all("tr"):
            tds = tr.find_all(["th", "td"])
            if len(tds) < 4:
                continue
            raw_code = _clean_ws(tds[0].get_text(" ", strip=True)).upper()
            if not raw_code or not _AIRPORT_CODE_RE.match(raw_code):
                continue
            if raw_code.isdigit() or not any(ch.isalpha() for ch in raw_code):
                continue

            description = _clean_ws(tds[1].get_text(" ", strip=True))
            city = _clean_ws(tds[2].get_text(" ", strip=True))
            state = _clean_ws(tds[3].get_text(" ", strip=True)).upper()
            usda_raw = _clean_ws(tds[4].get_text(" ", strip=True)).lower() if len(tds) >= 5 else ""
            usda_preclear = usda_raw in ("yes", "y", "true", "1")

            has_kp_prefix = len(raw_code) == 4 and raw_code[0] in ("K", "P")
            stripped = raw_code[1:] if has_kp_prefix else raw_code
            suffix_has_digit = has_kp_prefix and any(ch.isdigit() for ch in stripped)

            emit_keys: List[str] = []
            if norm_known is not None:
                if raw_code in norm_known:
                    canonical = raw_code
                elif has_kp_prefix and stripped in norm_known:
                    canonical = stripped
                elif suffix_has_digit:
                    canonical = stripped
                else:
                    canonical = raw_code
                emit_keys.append(canonical)
            else:
                if suffix_has_digit:
                    canonical = stripped
                    emit_keys.append(canonical)
                    if raw_code != canonical:
                        emit_keys.append(raw_code)
                else:
                    canonical = raw_code
                    emit_keys.append(canonical)

            match_codes = {canonical, raw_code}
            if has_kp_prefix:
                match_codes.add(stripped)

            is_user_fee = _matches_ecfr_set(match_codes, description, city, state, norm_user_fee)
            is_intl_aoe = _matches_ecfr_set(match_codes, description, city, state, norm_intl)

            desc_upper = description.upper()
            is_seaplane = any(tok in desc_upper for tok in ("SEAPLANE", "SPB", "WATER BASE", "FLOATPLANE"))

            if is_user_fee:
                aoe_label = "US CBP User Fee AOE"
            elif is_intl_aoe:
                aoe_label = "US CBP AOE"
            else:
                aoe_label = "US CBP GA Customs"

            record = {
                "code": canonical,
                "raw_code": raw_code,
                "agency": "CBP",
                "country": "US",
                "label": aoe_label,
                "aoe_label": aoe_label,
                "office_name": description,
                "city": city,
                "state": state,
                "canpass_only": False,
                "seaplane_only": is_seaplane,
                "user_fee": is_user_fee,
                "intl_aoe": is_intl_aoe,
                "usda_preclear_eligible": usda_preclear,
                "fact_sheet_url": CBP_FACT_SHEETS_URL,
                "source": "US CBP",
            }
            for ek in emit_keys:
                results[ek] = dict(record)

    return results


CUSTOMS_USER_AGENT = "AvGas-Map/4.11 (+https://avgas-map.com)"


def _load_known_catalog_idents(directory: str) -> Optional[Set[str]]:
    csv_path = os.path.join(directory, "airports.csv")
    if not os.path.isfile(csv_path):
        return None
    idents: Set[str] = set()
    try:
        with open(csv_path, "r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                for fk in ("ident", "icao_code", "gps_code", "local_code"):
                    v = (row.get(fk) or "").strip().upper()
                    if v:
                        idents.add(v)
    except OSError:
        return None
    return idents or None


def _fetch_text_url(url: str, timeout: int = 25) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in CUSTOMS_AOE_ALLOWED_HOSTS:
        raise ValueError(f"Disallowed customs AOE URL: {url}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": CUSTOMS_USER_AGENT,
            "Accept": "application/json, text/html, application/xml;q=0.9, */*;q=0.8",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with _urlopen_with_ssl_fallback(req, timeout=timeout, allowed_hosts=CUSTOMS_AOE_ALLOWED_HOSTS) as resp:
            return _read_http_text(resp, max_bytes=MAX_HTTP_TEXT_BYTES)
    except urllib.error.HTTPError as exc:
        # Some government CDNs (e.g. Akamai on www.cbp.gov) require HTTP/2; fall back to curl if present.
        curl_bin = shutil.which("curl")
        if exc.code == 403 and curl_bin:
            proc = subprocess.run(
                [curl_bin, "-fsSL", "--max-time", str(timeout), "--compressed", "-A", CUSTOMS_USER_AGENT, url],
                capture_output=True,
                timeout=timeout + 5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                if len(proc.stdout) > MAX_HTTP_TEXT_BYTES:
                    raise ValueError("Customs AOE upstream response exceeded max size") from exc
                return proc.stdout.decode("utf-8", errors="replace")
        raise


def _write_json_atomic(target_path: str, payload: Dict[str, Any]) -> None:
    target_dir = os.path.dirname(os.path.abspath(target_path))
    os.makedirs(target_dir, exist_ok=True)
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(prefix=".customs_aoe_", suffix=".tmp", dir=target_dir)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def sync_customs_aoe(
    directory: str = DATA_DIR,
    force: bool = False,
    allow_network: bool = True,
    known_idents: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """
    Sync official CBSA + US CBP + eCFR 19 CFR § 122.13/122.15 customs AOE records
    and write atomically to `<directory>/customs_aoe.json`.
    Always skips network under `PYTEST_CURRENT_TEST` or when `allow_network=False`.
    """
    target_path = os.path.join(directory, CUSTOMS_AOE_FILENAME)

    if not allow_network or os.environ.get("PYTEST_CURRENT_TEST"):
        return {
            "status": "skipped",
            "updated": False,
            "count": 0,
            "reason": "network_disabled" if not allow_network else "pytest_skipped",
            "path": target_path,
        }

    if not force and os.path.isfile(target_path):
        try:
            age_s = time.time() - os.path.getmtime(target_path)
            if age_s < CUSTOMS_AOE_SYNC_INTERVAL_SECONDS:
                existing_cnt = len(load_customs_aoe_map(directory=directory))
                return {
                    "status": "fresh",
                    "updated": False,
                    "count": existing_cnt,
                    "age_seconds": int(age_s),
                    "path": target_path,
                }
        except OSError:
            pass

    cbsa_records: Dict[str, Dict[str, Any]] = {}
    cbp_records: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []

    # 1. Fetch CBSA JSON
    try:
        cbsa_text = _fetch_text_url(CBSA_OFFICES_URL)
        cbsa_json = json.loads(cbsa_text)
        cbsa_records = parse_cbsa_offices_json(cbsa_json)
    except Exception as exc:
        errors.append(f"cbsa: {exc}")

    # 2. Fetch eCFR 19 CFR 122.13 & 122.15 XML (best-effort cross-tagging)
    ecfr_date = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
    intl_codes: Set[str] = set()
    user_fee_codes: Set[str] = set()
    for section, dest_set in (("122.13", intl_codes), ("122.15", user_fee_codes)):
        try:
            ecfr_url = f"{ECFR_BASE_URL}/{ecfr_date}/title-19.xml?chapter=I&part=122&subpart=B&section={section}"
            xml_text = _fetch_text_url(ecfr_url)
            dest_set.update(parse_ecfr_122_section_xml(xml_text))
        except Exception:
            pass

    if known_idents is None:
        known_idents = _load_known_catalog_idents(directory)

    # 3. Fetch US CBP GA Airports HTML
    try:
        cbp_html = _fetch_text_url(CBP_GA_AIRPORTS_URL)
        cbp_records = parse_cbp_ga_airports_html(
            cbp_html,
            known_idents=known_idents,
            intl_aoe_codes=intl_codes or None,
            user_fee_codes=user_fee_codes or None,
        )
    except Exception as exc:
        errors.append(f"cbp: {exc}")

    combined: Dict[str, Dict[str, Any]] = {}
    combined.update(cbp_records)
    combined.update(cbsa_records)

    if not combined:
        return {
            "status": "error",
            "updated": False,
            "count": 0,
            "errors": errors or ["No customs AOE records fetched"],
            "path": target_path,
        }

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = {
        "version": "1.0",
        "generated_at": now_iso,
        "sources": {
            "cbsa": CBSA_OFFICES_URL,
            "cbp": CBP_GA_AIRPORTS_URL,
            "ecfr": ECFR_BASE_URL,
        },
        "counts": {
            "total": len(combined),
            "cbsa": len(cbsa_records),
            "cbp": len(cbp_records),
        },
        "airports": combined,
    }
    _write_json_atomic(target_path, payload)
    load_customs_aoe_map(directory=directory, force_reload=True)

    return {
        "status": "ok",
        "updated": True,
        "count": len(combined),
        "path": target_path,
        "generated_at": now_iso,
        "counts": payload["counts"],
        "errors": errors,
    }


def load_customs_aoe_map(
    directory: str = DATA_DIR,
    force_reload: bool = False,
) -> Dict[str, Dict[str, Any]]:
    """
    Fast thread-safe cached loader for `<directory>/customs_aoe.json`.
    Automatically detects file mtime changes and returns `{}` cleanly if absent.
    """
    global _CACHE_DIR_ABS, _CACHE_MTIME_NS, _CACHE_MAP
    abs_dir = os.path.abspath(directory or DATA_DIR)
    fpath = os.path.join(abs_dir, CUSTOMS_AOE_FILENAME)

    try:
        st = os.stat(fpath)
        mtime_ns: Optional[int] = st.st_mtime_ns
    except OSError:
        mtime_ns = None

    with _CACHE_LOCK:
        if (
            not force_reload
            and _CACHE_DIR_ABS == abs_dir
            and _CACHE_MTIME_NS == mtime_ns
        ):
            return _CACHE_MAP

    if mtime_ns is None:
        loaded: Dict[str, Dict[str, Any]] = {}
    else:
        try:
            with open(fpath, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            airports = raw.get("airports") if isinstance(raw, dict) and isinstance(raw.get("airports"), dict) else (
                raw if isinstance(raw, dict) else {}
            )
            loaded = {
                str(k).strip().upper(): v
                for k, v in airports.items()
                if isinstance(v, dict) and str(k).strip()
            }
        except Exception:
            loaded = {}

    with _CACHE_LOCK:
        _CACHE_DIR_ABS = abs_dir
        _CACHE_MTIME_NS = mtime_ns
        _CACHE_MAP = loaded
        return _CACHE_MAP


def get_customs_aoe(
    code: str,
    directory: str = DATA_DIR,
    aoe_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Look up a customs AOE record by airport ICAO/FAA code (supporting K/P/C prefix aliases).
    """
    clean = (code or "").strip().upper()
    if not clean:
        return None
    mapping = aoe_map if aoe_map is not None else load_customs_aoe_map(directory=directory)
    if not mapping:
        return None

    rec = mapping.get(clean)
    if rec is not None:
        return rec

    if len(clean) == 4 and clean[0] in ("K", "P"):
        rec = mapping.get(clean[1:])
        if rec is not None:
            return rec
    elif len(clean) == 3:
        for pref in ("K", "P", "C"):
            rec = mapping.get(pref + clean)
            if rec is not None:
                return rec
    return None


def is_valid_border_aoe(
    code: str,
    country: str,
    has_canpass: bool = False,
    directory: str = DATA_DIR,
    aoe_map: Optional[Dict[str, Dict[str, Any]]] = None,
    allow_seaplane: bool = False,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """
    Return `(is_valid, aoe_rec)` indicating whether `code` is a qualifying Customs AOE
    for clearing entry into `country`:
      - Must have a customs AOE record matching `country`
      - Must not be `seaplane_only` (unless `allow_seaplane=True`)
      - Must not be `canpass_only` unless `has_canpass=True`
    """
    rec = get_customs_aoe(code, directory=directory, aoe_map=aoe_map)
    if not rec:
        return False, None

    target_country = (country or "").strip().upper()
    rec_country = (
        rec.get("country")
        or ("CA" if (rec.get("agency") or "").upper() == "CBSA" else "US")
    ).strip().upper()
    if target_country and rec_country != target_country:
        return False, rec

    if rec.get("seaplane_only") and not allow_seaplane:
        return False, rec

    if rec.get("canpass_only") and not has_canpass:
        return False, rec

    return True, rec


def compact_customs_badge(aoe_rec: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Build a compact summary badge dict for `/api/airports` summary JSON:
      {"agency", "label", ...} — omitting False booleans for zero bloat.
    """
    if not aoe_rec or not isinstance(aoe_rec, dict):
        return None
    agency = _clean_ws(aoe_rec.get("agency") or "")
    label = _clean_ws(aoe_rec.get("label") or aoe_rec.get("aoe_label") or "")
    if not agency and not label:
        return None
    out: Dict[str, Any] = {}
    if agency:
        out["agency"] = agency
    if label:
        out["label"] = label
    for flag in ("canpass_only", "user_fee", "seaplane_only"):
        if aoe_rec.get(flag):
            out[flag] = True
    return out


if __name__ == "__main__":  # pragma: no cover
    import argparse

    parser = argparse.ArgumentParser(description="Sync official CBSA + US CBP Customs AOE dataset.")
    parser.add_argument("--data-dir", default=DATA_DIR, help="Output data directory")
    parser.add_argument("--force", action="store_true", help="Force refresh even if cached file is fresh")
    args = parser.parse_args()
    res = sync_customs_aoe(directory=args.data_dir, force=args.force, allow_network=True)
    print(json.dumps(res, indent=2))

