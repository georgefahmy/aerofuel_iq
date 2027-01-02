#!/usr/bin/env python3
"""
ca_fuel_feed.py
Compliant Canadian retail aviation fuel price feed (100ll.ca) for AvGas Map.
Performs at most one polite GET per 24 hours, parses the public GasTableData
table, applies strict Canadian-only filtering, separates member rates from
public retail rates, validates CAD/L bounds, converts to canonical USD/US-gal
via Bank of Canada FX rates, and quarantines stale (>365 day) quotes as
historical-only references so they never pollute map pills or route planning.
"""

from __future__ import annotations

import gzip
import io
import json
import math
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

try:
    from .airnav_client import (
        MAX_DECOMPRESSED_TEXT_BYTES,
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
    )
    from .db import connect_db, get_db_lock, get_default_db_path, write_tx
    from .fx import DEFAULT_USD_CAD_RATE, cad_per_litre_to_usd_per_gal, get_usd_cad_rate
except ImportError:
    from airnav_client import (
        MAX_DECOMPRESSED_TEXT_BYTES,
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
    )
    from db import connect_db, get_db_lock, get_default_db_path, write_tx
    from fx import DEFAULT_USD_CAD_RATE, cad_per_litre_to_usd_per_gal, get_usd_cad_rate

CA_100LL_URL = "https://100ll.ca/"
CA_100LL_ALLOWED_HOSTS = frozenset({"100ll.ca", "www.100ll.ca"})
CA_FUEL_SYNC_INTERVAL_SECONDS = 24 * 3600  # 1 polite GET per 24h (4,320x gentler than Crawl-Delay: 20)
CA_FRESH_DAYS = 90
CA_MAX_ACTIVE_AGE_DAYS = 365
CA_AIRNAV_HUB_ALLOWLIST = frozenset({"CYVR", "CYYZ", "CZBB"})

CA_100LL_USER_AGENT = "AvGas-Map/4.10 (+https://avgas-map.com)"
CA_100LL_MAX_RESPONSE_BYTES = 10 * 1024 * 1024
CA_100LL_SOURCE = "100ll.ca"
CA_100LL_SOURCE_DISPLAY = "100ll.ca (incl. local taxes)"
CA_MIN_RETAIL_CAD_L = 0.50
CA_MAX_RETAIL_CAD_L = 6.00

CA_PROVINCE_CODES = frozenset({
    "AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT",
})

_VALID_CA_CODE_RE = re.compile(r"^[A-Z0-9]{3,4}$")
_BRACKET_FBO_RE = re.compile(r"\[([^\]]+)\]")
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_PRICE_DOT_RE = re.compile(r"(?:CA?\$|\$)?\s*(\d+(?:\.\d{1,4})?)")
_PRICE_COMMA_RE = re.compile(r"(?:CA?\$|\$)?\s*(\d+,\d{1,4})")

_DISCONTINUED_PHRASES = (
    "stopped permanently",
    "unavailable",
    "no longer",
    "discontinued",
    "no fuel",
    "out of business",
)

_EXPLICIT_SELF_SERVE_TOKENS = (
    "self serve",
    "self-serve",
    "card lock",
    "cardlock",
)
_FULL_SERVE_TOKENS = (
    "truck",
    "full serve",
    "full-serve",
    "million air",
    "signature",
    "shell",
    "esso",
    "skyservice",
)
_SECONDARY_SELF_SERVE_TOKENS = ("pump",)


def _clean_ws(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _format_cad_litre(val: float) -> str:
    r3 = round(float(val), 3)
    r2 = round(float(val), 2)
    if abs(r3 - r2) < 1e-6:
        return f"CA${r2:.2f}/L"
    return f"CA${r3:.3f}/L"


def _collect_cell_titles(cell) -> str:
    """Collect unique non-empty title attributes from a table cell and its descendants."""
    titles: List[str] = []
    seen = set()
    raw_self = cell.get("title")
    if raw_self:
        cleaned = _clean_ws(raw_self)
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            titles.append(cleaned)
    for elem in cell.find_all(attrs={"title": True}):
        raw_t = elem.get("title")
        if not raw_t:
            continue
        cleaned = _clean_ws(raw_t)
        if cleaned and cleaned.lower() not in seen:
            seen.add(cleaned.lower())
            titles.append(cleaned)
    return " | ".join(titles)


def _is_discontinued(cell_text: str, tooltip_text: str) -> bool:
    haystack = f"{cell_text} {tooltip_text}".lower()
    return any(phrase in haystack for phrase in _DISCONTINUED_PHRASES)


def _parse_cad_price(cell_text: str) -> Optional[float]:
    cleaned = _clean_ws(cell_text)
    if not cleaned:
        return None
    low = cleaned.lower()
    if low in ("-", "--", "n/a", "na", "none", "tbd"):
        return None
    m = _PRICE_DOT_RE.search(cleaned)
    if m:
        try:
            val = float(m.group(1))
            if math.isfinite(val) and val > 0:
                return val
        except (TypeError, ValueError):
            pass
    m_comma = _PRICE_COMMA_RE.search(cleaned)
    if m_comma:
        try:
            val = float(m_comma.group(1).replace(",", "."))
            if math.isfinite(val) and val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return None


def _determine_service_type(fbo_name: str, tooltip_text: str, fallback_tooltips: str = "") -> str:
    """
    Infer Self-Serve vs Full-Serve from FBO name + cell tooltip:
    - Explicit self-serve / cardlock keywords -> Self-Serve
    - Full-serve / truck / major full-serve FBO brand keywords -> Full-Serve
    - Pump keyword -> Self-Serve
    - Default -> Self-Serve
    """
    primary = f"{fbo_name} {tooltip_text}".lower()
    combined = f"{primary} {fallback_tooltips}".lower()

    if any(tok in primary for tok in _EXPLICIT_SELF_SERVE_TOKENS):
        return "Self-Serve"
    if any(tok in primary for tok in _FULL_SERVE_TOKENS):
        return "Full-Serve"
    if any(tok in primary for tok in _SECONDARY_SELF_SERVE_TOKENS):
        return "Self-Serve"

    if fallback_tooltips:
        if any(tok in combined for tok in _EXPLICIT_SELF_SERVE_TOKENS):
            return "Self-Serve"
        if any(tok in combined for tok in _FULL_SERVE_TOKENS):
            return "Full-Serve"
        if any(tok in combined for tok in _SECONDARY_SELF_SERVE_TOKENS):
            return "Self-Serve"

    return "Self-Serve"


def _fuel_key_and_label(fuel_type: str, service_type: str) -> Tuple[str, str]:
    svc_code = "SS" if service_type == "Self-Serve" else "FS"
    if fuel_type == "100LL":
        return f"100LL_{svc_code}", f"100LL Avgas ({service_type})"
    if fuel_type == "Mogas":
        return f"MOGAS_{svc_code}", f"Mogas (Ethanol-Free {service_type})"
    if fuel_type == "Jet-A":
        return "JET_A", f"Jet-A Turbine Fuel ({service_type})"
    return f"{fuel_type}_{svc_code}", f"{fuel_type} ({service_type})"


def _resolve_100ll_source_url(icao_cell, airport_cell) -> str:
    """Extract a validated https://100ll.ca/... detail URL if present in the row, else root URL."""
    for cell in (icao_cell, airport_cell):
        link = cell.find("a", href=True)
        if not link:
            continue
        href = str(link.get("href") or "").strip()
        if not href or href.lower().startswith(("javascript:", "mailto:", "#")):
            continue
        resolved = urllib.parse.urljoin(CA_100LL_URL, href)
        parsed = urllib.parse.urlsplit(resolved)
        host = (parsed.hostname or "").lower()
        if parsed.scheme.lower() == "https" and host in CA_100LL_ALLOWED_HOSTS:
            return resolved
    return CA_100LL_URL


def _parse_iso_date(text: str) -> Tuple[Optional[str], Optional[date]]:
    m = _ISO_DATE_RE.search(str(text or ""))
    if not m:
        return None, None
    iso_str = m.group(1)
    try:
        parsed = datetime.strptime(iso_str, "%Y-%m-%d").date()
        return iso_str, parsed
    except ValueError:
        return None, None


def _compute_best_piston_price_ca(fbos: List[Dict[str, Any]]) -> Optional[float]:
    ll_prices: List[float] = []
    mogas_prices: List[float] = []
    for fbo in fbos:
        for fobj in (fbo.get("fuels") or {}).values():
            if not isinstance(fobj, dict):
                continue
            ftype = fobj.get("type")
            pval = fobj.get("price")
            if pval is None:
                continue
            try:
                pnum = float(pval)
            except (TypeError, ValueError):
                continue
            if pnum <= 0:
                continue
            if ftype == "100LL":
                ll_prices.append(pnum)
            elif ftype == "Mogas":
                mogas_prices.append(pnum)
    if ll_prices:
        return round(min(ll_prices), 2)
    if mogas_prices:
        return round(min(mogas_prices), 2)
    return None


_KNOWN_FUEL_ORDER = ("100LL", "Jet-A", "Mogas")
_KNOWN_FUEL_RANK = {ft: idx for idx, ft in enumerate(_KNOWN_FUEL_ORDER)}


def _build_known_fbos_from_historical(
    historical_fbos: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Build a compact, deduplicated known_fbos list from quarantined/historical FBOs
    (excluding discontinued grades already dropped during parsing) so the Inspector
    can list known fuel facilities and fuel types with 'Unknown' pricing without
    polluting active fbos or best_price.
    """
    if not historical_fbos:
        return []

    by_key: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    for fbo in historical_fbos:
        if not isinstance(fbo, dict):
            continue
        fuels = fbo.get("fuels") or {}
        if not isinstance(fuels, dict) or not fuels:
            continue

        raw_name = _clean_ws(fbo.get("name") or "") or "Local Fuel"
        key = raw_name.lower()

        fbo_fuel_types: List[str] = []
        primary_service: Optional[str] = None
        for preferred in _KNOWN_FUEL_ORDER:
            for fo in fuels.values():
                if isinstance(fo, dict) and fo.get("type") == preferred:
                    if preferred not in fbo_fuel_types:
                        fbo_fuel_types.append(preferred)
                    if primary_service is None and fo.get("service"):
                        primary_service = str(fo["service"])
        for fo in fuels.values():
            if not isinstance(fo, dict):
                continue
            ft = str(fo.get("type") or "").strip()
            if ft and ft not in fbo_fuel_types:
                fbo_fuel_types.append(ft)
            if primary_service is None and fo.get("service"):
                primary_service = str(fo["service"])

        if not fbo_fuel_types:
            continue

        service_str = primary_service or "Self-Serve"
        notes_str = _clean_ws(fbo.get("notes") or "")

        if key not in by_key:
            order.append(key)
            by_key[key] = {
                "name": raw_name,
                "service": service_str,
                "fuel_types": list(fbo_fuel_types),
                "notes": notes_str,
            }
        else:
            existing = by_key[key]
            merged_types = list(existing["fuel_types"])
            for ft in fbo_fuel_types:
                if ft not in merged_types:
                    merged_types.append(ft)
            merged_types.sort(key=lambda ft: (_KNOWN_FUEL_RANK.get(ft, 99), ft))
            existing["fuel_types"] = merged_types
            if existing["service"] == "Self-Serve" and service_str == "Full-Serve":
                existing["service"] = "Full-Serve"
            if notes_str:
                if not existing["notes"]:
                    existing["notes"] = notes_str
                elif notes_str.lower() not in existing["notes"].lower():
                    existing["notes"] = f"{existing['notes']} • {notes_str}"[:280]

    result: List[Dict[str, Any]] = []
    for key in order:
        item = by_key[key]
        item["fuel_types"] = sorted(
            item["fuel_types"],
            key=lambda ft: (_KNOWN_FUEL_RANK.get(ft, 99), ft),
        )
        result.append(item)
    return result


def _summarize_historical_fbos(
    historical_fbos: List[Dict[str, Any]],
) -> Tuple[Optional[str], Optional[str]]:
    """
    Build a concise historical reference note (e.g. 'CA$2.30/L (2019-01-22)')
    and ISO date string from quarantined (>365 day) FBO quotes.
    """
    if not historical_fbos:
        return None, None

    def _sort_key(fbo: Dict[str, Any]) -> Tuple[str, int]:
        qdate = str(fbo.get("quote_date") or "")
        fuels = fbo.get("fuels") or {}
        has_100ll = 1 if any(
            isinstance(fo, dict) and fo.get("type") == "100LL" for fo in fuels.values()
        ) else 0
        return (qdate, has_100ll)

    best_fbo = max(historical_fbos, key=_sort_key)
    qdate = best_fbo.get("quote_date") or None
    fuels = best_fbo.get("fuels") or {}

    chosen: Optional[Dict[str, Any]] = None
    for preferred_type in ("100LL", "Mogas", "Jet-A"):
        matches = [
            fo for fo in fuels.values()
            if isinstance(fo, dict) and fo.get("type") == preferred_type and fo.get("native_price") is not None
        ]
        if matches:
            chosen = min(matches, key=lambda fo: float(fo["native_price"]))
            break

    if not chosen:
        return None, qdate

    cad_str = _format_cad_litre(float(chosen["native_price"]))
    ftype = chosen.get("type") or "100LL"
    prefix = "" if ftype == "100LL" else f"{ftype} "
    if qdate:
        return f"{prefix}{cad_str} ({qdate})", qdate
    return f"{prefix}{cad_str}", None


def parse_100ll_ca_html(
    html_text: str,
    usd_cad: float = DEFAULT_USD_CAD_RATE,
    now_date: Optional[date] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Parse 100ll.ca HTML (<table id="GasTableData">) into per-ICAO Canadian fuel records.

    - Strictly filters to Canadian provinces/territories (excludes PR == "FR" / LFVP).
    - Separates 100LL Member (col 3) as operational note; never exposes it as public retail 100LL.
    - Drops discontinued/unavailable grades based on cell/tooltip phrases.
    - Validates retail CAD/L within [0.50, 6.00]; notes drum/Arctic outliers without polluting retail prices.
    - Classifies active FBOs into 'fresh' (<=90d) and 'aging' (91..365d).
    - Strictly quarantines >365d (or undated) FBOs into historical_fbos / historical_fuel_note
      so they NEVER populate active fbos or best_price.
    """
    if not html_text or not isinstance(html_text, str):
        return {}

    rate = float(usd_cad) if usd_cad else float(DEFAULT_USD_CAD_RATE)
    if not math.isfinite(rate) or rate <= 0:
        rate = float(DEFAULT_USD_CAD_RATE)

    if isinstance(now_date, datetime):
        ref_date = now_date.date()
    elif isinstance(now_date, date):
        ref_date = now_date
    else:
        ref_date = datetime.now(timezone.utc).date()

    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table", id="GasTableData")
    if table is None:
        return {}

    tbody = table.find("tbody") or table
    rows = tbody.find_all("tr")

    grouped: Dict[str, Dict[str, Any]] = {}

    for row in rows:
        tds = row.find_all("td")
        if len(tds) < 8:
            continue

        raw_icao = _clean_ws(tds[0].get_text(" ", strip=True)).upper()
        icao = re.sub(r"[^A-Z0-9]", "", raw_icao)
        pr = _clean_ws(tds[2].get_text(" ", strip=True)).upper()

        # Strict Canadian filter: reject FR (e.g. LFVP), non-Canadian provinces, and invalid codes
        if pr == "FR":
            continue
        if pr and pr not in CA_PROVINCE_CODES:
            continue
        if not icao or not _VALID_CA_CODE_RE.match(icao):
            continue
        if icao.startswith("LF"):
            continue
        if not pr and not icao.startswith("C"):
            continue

        col1_text = _clean_ws(tds[1].get_text(" ", strip=True))
        fbo_match = _BRACKET_FBO_RE.search(col1_text)
        fbo_name = _clean_ws(fbo_match.group(1)) if fbo_match else ""
        if not fbo_name:
            fbo_name = "Local Fuel"
        airport_name = _clean_ws(_BRACKET_FBO_RE.sub(" ", col1_text))

        source_url = _resolve_100ll_source_url(tds[0], tds[1])

        # Col 7: Latest Update YYYY-MM-DD
        latest_date_str, parsed_date = _parse_iso_date(tds[7].get_text(" ", strip=True))
        age_days: Optional[int] = None
        if parsed_date is not None:
            age_days = max(0, (ref_date - parsed_date).days)

        # Inspect tooltips across cols 1 and 3..6
        col1_tip = _collect_cell_titles(tds[1])
        member_text = _clean_ws(tds[3].get_text(" ", strip=True))
        member_tip = _collect_cell_titles(tds[3])
        pub_100ll_text = _clean_ws(tds[4].get_text(" ", strip=True))
        pub_100ll_tip = _collect_cell_titles(tds[4])
        jeta_text = _clean_ws(tds[5].get_text(" ", strip=True))
        jeta_tip = _collect_cell_titles(tds[5])
        mogas_text = _clean_ws(tds[6].get_text(" ", strip=True))
        mogas_tip = _collect_cell_titles(tds[6])

        # Collect non-discontinued operational notes & member-rate note
        note_parts: List[str] = []
        seen_notes = set()

        def _add_note(val: str) -> None:
            cleaned = _clean_ws(val)
            if not cleaned:
                return
            key = cleaned.lower()
            if key not in seen_notes:
                seen_notes.add(key)
                note_parts.append(cleaned)

        # Col 3: 100LL Member -> note ONLY, never public retail 100LL
        if not _is_discontinued(member_text, member_tip):
            member_price = _parse_cad_price(member_text)
            if member_price is not None and CA_MIN_RETAIL_CAD_L <= member_price <= CA_MAX_RETAIL_CAD_L:
                _add_note(f"Member rate: {_format_cad_litre(member_price)}")
            if member_tip:
                _add_note(member_tip)

        if col1_tip and not _is_discontinued("", col1_tip):
            _add_note(col1_tip)

        # Public retail fuel columns: (fuel_type, cell_text, cell_tip)
        public_cols = (
            ("100LL", pub_100ll_text, pub_100ll_tip),
            ("Jet-A", jeta_text, jeta_tip),
            ("Mogas", mogas_text, mogas_tip),
        )
        all_public_tips = " | ".join(
            tip for (_ft, txt, tip) in public_cols if tip and not _is_discontinued(txt, tip)
        )
        combined_tips = " | ".join(t for t in (col1_tip, member_tip, all_public_tips) if t)

        fuels_dict: Dict[str, Dict[str, Any]] = {}
        for fuel_type, cell_text, cell_tip in public_cols:
            if _is_discontinued(cell_text, cell_tip):
                continue
            if cell_tip:
                _add_note(cell_tip)

            cad_l = _parse_cad_price(cell_text)
            if cad_l is None:
                continue
            if cad_l > CA_MAX_RETAIL_CAD_L:
                _add_note(f"{fuel_type} drum/outlier: {_format_cad_litre(cad_l)}")
                continue
            if cad_l < CA_MIN_RETAIL_CAD_L:
                continue

            svc = _determine_service_type(fbo_name, cell_tip, fallback_tooltips=combined_tips)
            fkey, flabel = _fuel_key_and_label(fuel_type, svc)
            usd_gal = round(float(cad_per_litre_to_usd_per_gal(cad_l, rate)), 2)

            fuels_dict[fkey] = {
                "price": usd_gal,
                "type": fuel_type,
                "service": svc,
                "label": flabel,
                "native_price": round(cad_l, 3),
                "native_currency": "CAD",
                "native_unit": "L",
                "tax_included": True,
                "fx_usd_cad": round(rate, 4),
                "source": CA_100LL_SOURCE,
                "source_url": source_url,
            }

        if not fuels_dict:
            continue

        notes_str = " • ".join(note_parts)[:280]
        fbo_card: Dict[str, Any] = {
            "name": fbo_name,
            "brand": "",
            "phone": "N/A",
            "notes": notes_str,
            "quote_date": latest_date_str,
            "source": CA_100LL_SOURCE,
            "source_url": source_url,
            "tax_included": True,
            "age_days": age_days,
            "fuels": fuels_dict,
        }

        bucket = grouped.setdefault(
            icao,
            {
                "icao": icao,
                "province": pr,
                "airport_name": airport_name,
                "source_url": source_url,
                "active_fbos": [],
                "historical_fbos": [],
            },
        )
        if not bucket["province"] and pr:
            bucket["province"] = pr
        if not bucket["airport_name"] and airport_name:
            bucket["airport_name"] = airport_name

        if age_days is not None and age_days <= CA_MAX_ACTIVE_AGE_DAYS:
            bucket["active_fbos"].append(fbo_card)
        else:
            bucket["historical_fbos"].append(fbo_card)

    records_by_icao: Dict[str, Dict[str, Any]] = {}
    for icao, bucket in grouped.items():
        active_fbos: List[Dict[str, Any]] = bucket["active_fbos"]
        historical_fbos: List[Dict[str, Any]] = bucket["historical_fbos"]

        if not active_fbos and not historical_fbos:
            continue

        # Sort active FBOs freshest first, then name for deterministic output
        active_fbos.sort(key=lambda f: (int(f["age_days"]) if f.get("age_days") is not None else 99999, f.get("name", "")))
        historical_fbos.sort(key=lambda f: (str(f.get("quote_date") or ""), f.get("name", "")), reverse=True)

        hist_note, hist_updated = _summarize_historical_fbos(historical_fbos)
        known_fbos = _build_known_fbos_from_historical(historical_fbos)

        if active_fbos:
            min_age = min(int(f["age_days"]) for f in active_fbos if f.get("age_days") is not None)
            freshness = "fresh" if min_age <= CA_FRESH_DAYS else "aging"
            best_price = _compute_best_piston_price_ca(active_fbos)
            avail = sorted({
                fobj["type"]
                for fbo in active_fbos
                for fobj in (fbo.get("fuels") or {}).values()
                if isinstance(fobj, dict) and fobj.get("type")
            })
            if "100LL" in avail:
                primary_fuel: Optional[str] = "100LL"
            elif "Mogas" in avail:
                primary_fuel = "Mogas"
            else:
                primary_fuel = avail[0] if avail else None
            active_dates = [str(f["quote_date"]) for f in active_fbos if f.get("quote_date")]
            last_updated: Optional[str] = max(active_dates) if active_dates else None
        else:
            freshness = "historical"
            best_price = None
            avail = []
            primary_fuel = None
            last_updated = None

        records_by_icao[icao] = {
            "icao": icao,
            "province": bucket["province"],
            "airport_name": bucket["airport_name"],
            "country": "CA",
            "source": CA_100LL_SOURCE,
            "source_url": bucket["source_url"],
            "tax_included": True,
            "fx_usd_cad": round(rate, 4),
            "freshness": freshness,
            "ca_freshness": freshness,
            "fbos": active_fbos,
            "best_price": best_price,
            "primary_fuel": primary_fuel,
            "fuels_available": avail,
            "last_updated": last_updated,
            "historical_fbos": historical_fbos,
            "known_fbos": known_fbos,
            "historical_fuel_note": hist_note,
            "historical_updated": hist_updated,
        }

    return records_by_icao


class CanadaFuelStore:
    """SQLite-backed cache store for parsed Canadian 100ll.ca retail fuel quotes."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = os.path.abspath(db_path or get_default_db_path())
        self._init_db()

    def _init_db(self) -> None:
        with get_db_lock(self.db_path):
            conn = connect_db(self.db_path)
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ca_fuel_cache ("
                    "icao TEXT PRIMARY KEY, "
                    "payload_json TEXT NOT NULL, "
                    "latest_date TEXT, "
                    "freshness TEXT, "
                    "fetched_at REAL NOT NULL)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ca_fuel_meta ("
                    "key TEXT PRIMARY KEY, "
                    "value TEXT NOT NULL)"
                )
            finally:
                conn.close()

    def save_parsed_records(
        self,
        records_by_icao: Dict[str, Dict[str, Any]],
        fetched_at: Optional[float] = None,
        replace_all: bool = False,
    ) -> int:
        """Persist parsed Canadian fuel records to SQLite and update sync metadata."""
        ts = time.time() if fetched_at is None else float(fetched_at)
        iso_ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
        saved = 0

        with write_tx(self.db_path) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS ca_fuel_cache ("
                "icao TEXT PRIMARY KEY, "
                "payload_json TEXT NOT NULL, "
                "latest_date TEXT, "
                "freshness TEXT, "
                "fetched_at REAL NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS ca_fuel_meta ("
                "key TEXT PRIMARY KEY, "
                "value TEXT NOT NULL)"
            )
            if replace_all:
                conn.execute("DELETE FROM ca_fuel_cache")

            for raw_icao, rec in (records_by_icao or {}).items():
                if not isinstance(rec, dict):
                    continue
                icao = re.sub(r"[^A-Z0-9]", "", str(raw_icao or rec.get("icao") or "").upper().strip())
                if not icao:
                    continue
                payload = dict(rec)
                payload["icao"] = icao
                payload.setdefault("fetched_at", iso_ts)
                latest_date = payload.get("last_updated") or payload.get("historical_updated")
                freshness = payload.get("freshness") or payload.get("ca_freshness") or "historical"
                conn.execute(
                    "INSERT INTO ca_fuel_cache (icao, payload_json, latest_date, freshness, fetched_at) "
                    "VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(icao) DO UPDATE SET "
                    "payload_json = excluded.payload_json, "
                    "latest_date = excluded.latest_date, "
                    "freshness = excluded.freshness, "
                    "fetched_at = excluded.fetched_at",
                    (
                        icao,
                        json.dumps(payload, separators=(",", ":")),
                        str(latest_date) if latest_date else None,
                        str(freshness),
                        ts,
                    ),
                )
                saved += 1

            conn.execute(
                "INSERT INTO ca_fuel_meta (key, value) VALUES ('last_sync_ts', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (f"{ts:.3f}",),
            )
            conn.execute(
                "INSERT INTO ca_fuel_meta (key, value) VALUES ('last_sync_iso', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (iso_ts,),
            )
            conn.execute(
                "INSERT INTO ca_fuel_meta (key, value) VALUES ('total_airports', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(saved),),
            )

        return saved

    def get_all_records(self) -> Dict[str, Dict[str, Any]]:
        """Return all cached Canadian fuel records keyed by uppercase ICAO."""
        result: Dict[str, Dict[str, Any]] = {}
        try:
            with get_db_lock(self.db_path):
                conn = connect_db(self.db_path)
                try:
                    rows = conn.execute(
                        "SELECT icao, payload_json, latest_date, freshness, fetched_at FROM ca_fuel_cache"
                    ).fetchall()
                finally:
                    conn.close()
        except Exception:
            return result

        for icao, raw_json, latest_date, freshness, fetched_at in rows:
            try:
                payload = json.loads(raw_json)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            clean_icao = str(icao or payload.get("icao") or "").upper().strip()
            if not clean_icao:
                continue
            payload.setdefault("icao", clean_icao)
            if freshness:
                payload.setdefault("freshness", freshness)
                payload.setdefault("ca_freshness", freshness)
            if latest_date and not payload.get("last_updated") and payload.get("fbos"):
                payload["last_updated"] = latest_date
            if fetched_at and not payload.get("fetched_at"):
                payload["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(fetched_at)))
            result[clean_icao] = payload
        return result

    def get_record(self, icao: str) -> Optional[Dict[str, Any]]:
        """Return a single cached Canadian fuel record by ICAO, or None."""
        clean = re.sub(r"[^A-Z0-9]", "", str(icao or "").upper().strip())
        if not clean:
            return None
        try:
            with get_db_lock(self.db_path):
                conn = connect_db(self.db_path)
                try:
                    row = conn.execute(
                        "SELECT payload_json, latest_date, freshness, fetched_at "
                        "FROM ca_fuel_cache WHERE icao = ?",
                        (clean,),
                    ).fetchone()
                finally:
                    conn.close()
        except Exception:
            return None

        if not row:
            return None
        raw_json, latest_date, freshness, fetched_at = row
        try:
            payload = json.loads(raw_json)
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        payload.setdefault("icao", clean)
        if freshness:
            payload.setdefault("freshness", freshness)
            payload.setdefault("ca_freshness", freshness)
        if latest_date and not payload.get("last_updated") and payload.get("fbos"):
            payload["last_updated"] = latest_date
        if fetched_at and not payload.get("fetched_at"):
            payload["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(fetched_at)))
        return payload

    def get_last_sync_ts(self) -> float:
        """Return the Unix timestamp of the last completed Canadian fuel sync (0.0 if never)."""
        try:
            with get_db_lock(self.db_path):
                conn = connect_db(self.db_path)
                try:
                    row = conn.execute(
                        "SELECT value FROM ca_fuel_meta WHERE key = 'last_sync_ts'"
                    ).fetchone()
                    if row and row[0]:
                        return float(row[0])
                    row_max = conn.execute(
                        "SELECT MAX(fetched_at) FROM ca_fuel_cache"
                    ).fetchone()
                    if row_max and row_max[0] is not None:
                        return float(row_max[0])
                finally:
                    conn.close()
        except Exception:
            return 0.0
        return 0.0

    def is_sync_due(
        self,
        now_ts: Optional[float] = None,
        interval_seconds: int = CA_FUEL_SYNC_INTERVAL_SECONDS,
    ) -> bool:
        """Return True if never synced or if at least interval_seconds elapsed since last sync."""
        ts_now = time.time() if now_ts is None else float(now_ts)
        last_ts = self.get_last_sync_ts()
        if last_ts <= 0.0:
            return True
        return (ts_now - last_ts) >= float(interval_seconds)


def _summarize_records_counts(records_by_icao: Dict[str, Dict[str, Any]]) -> Dict[str, int]:
    fresh = sum(1 for r in records_by_icao.values() if r.get("freshness") == "fresh")
    aging = sum(1 for r in records_by_icao.values() if r.get("freshness") == "aging")
    hist = sum(1 for r in records_by_icao.values() if r.get("freshness") == "historical")
    return {
        "total_airports": len(records_by_icao),
        "active_airports": fresh + aging,
        "fresh_airports": fresh,
        "aging_airports": aging,
        "historical_only_airports": hist,
    }


def _read_100ll_html_iso8859_1(resp) -> str:
    """Read bounded HTTP response bytes, decompress gzip if needed, and decode as iso-8859-1."""
    raw_bytes = _read_response_bounded(resp, max_bytes=CA_100LL_MAX_RESPONSE_BYTES)
    if not raw_bytes:
        return ""
    headers = getattr(resp, "headers", None)
    encoding = ""
    if headers is not None:
        try:
            encoding = (headers.get("Content-Encoding") or "").lower()
        except Exception:
            encoding = ""
    if "gzip" in encoding or raw_bytes[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz:
            decompressed = gz.read(MAX_DECOMPRESSED_TEXT_BYTES + 1)
            if len(decompressed) > MAX_DECOMPRESSED_TEXT_BYTES:
                raise ValueError("Decompressed 100ll.ca response exceeds maximum allowed size.")
            raw_bytes = decompressed
    return raw_bytes.decode("iso-8859-1", errors="replace")


def sync_canada_fuel_feed(
    db_path: Optional[str] = None,
    force: bool = False,
    allow_network: bool = True,
) -> Dict[str, Any]:
    """
    Synchronize Canadian fuel prices from 100ll.ca into SQLite (at most once per 24h
    unless force=True). Strictly skips outbound network under pytest or allow_network=False.
    """
    eff_db = os.path.abspath(db_path or get_default_db_path())
    store = CanadaFuelStore(eff_db)

    if os.environ.get("PYTEST_CURRENT_TEST") or not allow_network:
        existing = store.get_all_records()
        counts = _summarize_records_counts(existing)
        usd_cad = get_usd_cad_rate(eff_db, allow_network=False)
        return {
            "synced": False,
            "reason": "network_disabled",
            **counts,
            "usd_cad": round(float(usd_cad), 4),
        }

    now_ts = time.time()
    if not force and not store.is_sync_due(now_ts=now_ts):
        existing = store.get_all_records()
        counts = _summarize_records_counts(existing)
        usd_cad = get_usd_cad_rate(eff_db, allow_network=False)
        return {
            "synced": False,
            "reason": "not_due",
            **counts,
            "usd_cad": round(float(usd_cad), 4),
        }

    req = urllib.request.Request(
        CA_100LL_URL,
        headers={
            "User-Agent": CA_100LL_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Encoding": "gzip, identity",
        },
    )
    with _urlopen_with_ssl_fallback(
        req,
        timeout=15,
        allowed_hosts=CA_100LL_ALLOWED_HOSTS,
    ) as resp:
        html_text = _read_100ll_html_iso8859_1(resp)

    usd_cad = get_usd_cad_rate(eff_db, allow_network=allow_network)
    records = parse_100ll_ca_html(html_text, usd_cad=usd_cad)
    if records:
        store.save_parsed_records(records, fetched_at=now_ts, replace_all=True)

    counts = _summarize_records_counts(records)
    return {
        "synced": bool(records),
        **counts,
        "usd_cad": round(float(usd_cad), 4),
    }
