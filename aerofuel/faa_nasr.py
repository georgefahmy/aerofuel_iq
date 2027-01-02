#!/usr/bin/env python3
"""
faa_nasr.py
Authoritative FAA 28-Day NASR Subscription CSV ingester and overlay for AvGas Map.
Downloads and parses APT_BASE.csv, APT_RWY.csv, APT_RMK.csv, and FRQ.csv from nfdc.faa.gov
so tower status (VFR Sectional ATCT), runways, elevations, facility classification,
published fuel grades/remarks, and civil VHF radio frequencies are sourced directly
from the FAA active AIRAC cycle.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

try:
    from .airnav_client import (
        DEFAULT_USER_AGENT,
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
        validate_allowed_https_url,
    )
    from .build_airport_database import DATA_DIR, normalize_surface, _HELIPAD_ID_RE
except ImportError:
    from airnav_client import (
        DEFAULT_USER_AGENT,
        _read_response_bounded,
        _urlopen_with_ssl_fallback,
        validate_allowed_https_url,
    )
    from build_airport_database import DATA_DIR, normalize_surface, _HELIPAD_ID_RE

NASR_LANDING_URL = (
    "https://www.faa.gov/air_traffic/flight_info/aeronav/aero_data/NASR_Subscription/"
)
FAA_USER_AGENT = "AvGas-Map/3.3"
ALLOWED_FAA_HOSTS = frozenset({"nfdc.faa.gov", "www.faa.gov"})
MAX_NASR_HTML_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_NASR_DOWNLOAD_BYTES = 150 * 1024 * 1024  # 150 MB per ZIP
MAX_NASR_UNCOMPRESSED_BYTES = 500 * 1024 * 1024  # 500 MB total uncompressed extraction cap

DEFAULT_FAA_NASR_AUTO_SYNC = (
    os.environ.get("FAA_NASR_AUTO_SYNC", "1").lower() not in ("0", "false", "no")
)
DEFAULT_FAA_NASR_CHECK_INTERVAL_SECONDS = int(
    os.environ.get("FAA_NASR_CHECK_INTERVAL_SECONDS", "86400")
)  # 24 hours

NON_CONUS_STATES = {"AK", "HI", "PR", "VI", "GU", "AS", "MP", "UM"}

_NOISE_FREQ_KEYWORDS = (
    "EMERG",
    "PMSV",
    "COMD",
    "PTD",
    "ARNG",
    "ANG ",
    "OPS",
    "SFA",
    "RCAG",
    "UHF",
)


def get_nasr_dir(data_dir: Optional[str] = None) -> str:
    """Return local storage directory for FAA NASR CSV files."""
    resolved = data_dir or DATA_DIR
    return os.path.join(resolved, "faa_nasr")


def _parse_float_safe(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return float(s)
    except (ValueError, TypeError):
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)", s)
        if m:
            try:
                return float(m.group(1))
            except (ValueError, TypeError):
                return None
    return None


_FACILITY_SUFFIXES = (
    "airport",
    "airfield",
    "airpark",
    "field",
    "strip",
    "base",
    "afb",
    "nas",
    "mcas",
    "ranch",
    "landing",
    "seaplane base",
    "spb",
    "heliport",
)

_FAA_ABBREV_MAP = {
    "MUNI": "Municipal",
    "RGNL": "Regional",
    "INTL": "International",
    "FLD": "Field",
    "MEML": "Memorial",
    "CO": "County",
    "AFB": "AFB",
    "USFS": "USFS",
    "SPB": "Seaplane Base",
    "ARPT": "Airport",
    "NOLF": "NOLF",
    "AAF": "AAF",
    "NAS": "NAS",
    "MCAS": "MCAS",
    "USCG": "USCG",
}


def _format_faa_airport_name(raw_name: str, site_type: str = "A") -> str:
    """Convert ALL-CAPS FAA ARPT_NAME to readable Title Case with aviation abbreviations."""
    raw = (raw_name or "").strip()
    if not raw:
        return "Airport"
    tokens = raw.split()
    out = []
    for tok in tokens:
        up = tok.upper()
        if up in _FAA_ABBREV_MAP:
            out.append(_FAA_ABBREV_MAP[up])
        elif "/" in tok:
            parts = []
            for p in tok.split("/"):
                pu = p.upper()
                parts.append(_FAA_ABBREV_MAP.get(pu, p.title()))
            out.append("/".join(parts))
        else:
            out.append(tok.title())
    formatted = " ".join(out)
    lower = formatted.lower()
    if not any(lower.endswith(sfx) or f" {sfx}" in lower for sfx in _FACILITY_SUFFIXES):
        formatted += " Seaplane Base" if site_type == "C" else " Airport"
    return formatted


CANONICAL_FAA_FUEL_ORDER: Tuple[str, ...] = (
    "100LL",
    "94UL",
    "100UL",
    "Mogas",
    "Jet-A",
    "Jet-B",
)

_FAA_FUEL_CODE_MAP: Dict[str, str] = {
    "100LL": "100LL",
    "100": "100LL",
    "80": "100LL",
    "115": "100LL",
    "UL94": "94UL",
    "94UL": "94UL",
    "UL100": "100UL",
    "100UL": "100UL",
    "G100UL": "100UL",
    "MOGAS": "Mogas",
    "AUTOGAS": "Mogas",
    "A": "Jet-A",
    "A+": "Jet-A",
    "A++": "Jet-A",
    "A++10": "Jet-A",
    "A1": "Jet-A",
    "A1+": "Jet-A",
    "A1++": "Jet-A",
    "J": "Jet-A",
    "J4": "Jet-A",
    "J5": "Jet-A",
    "J8": "Jet-A",
    "B": "Jet-B",
    "B+": "Jet-B",
}

FUEL_REMARK_KEYWORDS: Tuple[str, ...] = (
    "FUEL",
    "100LL",
    "AVGAS",
    "JET",
    "SELF-SERVE",
    "SELF SERVE",
    "CARDLOCK",
    "CARD LOCK",
    "FBO",
)

MAX_FUEL_REMARKS_PER_AIRPORT = 2
MAX_FUEL_REMARKS_TOTAL_CHARS = 220

_FUEL_REMARK_RE = re.compile(
    r"(?:\bFBO\b|\b100LL\b|\bAVGAS\b|\bJET(?:[-\s]?[AB1+]+)?\b|\bSELF[-\s]SERVE\b|\bCARD\s?LOCK\b|\b(?:RE)?FUEL\w*)",
    re.IGNORECASE,
)


def normalize_faa_fuel_types(raw_fuel_str: str) -> List[str]:
    """
    Normalize FAA APT_BASE.csv FUEL_TYPES codes into deduplicated canonical fuel grades:
      100LL, 100 -> 100LL
      UL94, 94UL -> 94UL
      UL100, 100UL, G100UL -> 100UL
      MOGAS -> Mogas
      A, A1, A1+, A+ (and military/additive jet codes) -> Jet-A
      B -> Jet-B
    Returned in canonical order: ["100LL", "94UL", "100UL", "Mogas", "Jet-A", "Jet-B"].
    """
    raw = (raw_fuel_str or "").strip().upper()
    if not raw:
        return []
    found: set[str] = set()
    for part in re.split(r"[,\s;/]+", raw):
        p = part.strip()
        if not p:
            continue
        mapped = _FAA_FUEL_CODE_MAP.get(p)
        if mapped:
            found.add(mapped)
        elif "100LL" in p:
            found.add("100LL")
        elif "MOGAS" in p:
            found.add("Mogas")
        elif "94UL" in p or "UL94" in p:
            found.add("94UL")
        elif "100UL" in p or "UL100" in p:
            found.add("100UL")
    return [grade for grade in CANONICAL_FAA_FUEL_ORDER if grade in found]


def _parse_faa_fuel_types(raw_fuel: str) -> List[str]:
    """Backward-compatible alias for normalize_faa_fuel_types()."""
    return normalize_faa_fuel_types(raw_fuel)


def _truncate_remark(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    if max_len <= 1:
        return text[:max_len]
    cut = text[: max_len - 1].rstrip()
    if " " in cut and len(cut) > 20:
        word_cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
        if len(word_cut) >= max_len // 2:
            cut = word_cut
    return cut + "…"


def parse_apt_rmk_fuel_remarks(
    apt_rmk_path: str,
) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
    """
    Parse FAA NASR APT_RMK.csv (when present) for concise fuel/FBO remarks.
    Filters rows matching FUEL_REMARK_KEYWORDS and retains at most 2 concise remarks
    (<= 220 chars total) per airport keyed by SITE_NO and ARPT_ID.
    """
    remarks_by_site: Dict[str, List[str]] = {}
    remarks_by_ident: Dict[str, List[str]] = {}
    if not apt_rmk_path or not os.path.isfile(apt_rmk_path):
        return remarks_by_site, remarks_by_ident

    seen_by_site: Dict[str, set[str]] = {}
    seen_by_ident: Dict[str, set[str]] = {}

    def _append_remark(
        buckets: Dict[str, List[str]],
        seen_map: Dict[str, set[str]],
        key: str,
        remark_text: str,
    ) -> None:
        if not key:
            return
        bucket = buckets.setdefault(key, [])
        if len(bucket) >= MAX_FUEL_REMARKS_PER_AIRPORT:
            return
        seen = seen_map.setdefault(key, set())
        norm_key = remark_text.lower()
        if norm_key in seen:
            return
        used_chars = sum(len(item) for item in bucket)
        remaining = MAX_FUEL_REMARKS_TOTAL_CHARS - used_chars
        if remaining < 20:
            return
        concise = _truncate_remark(remark_text, remaining)
        if not concise:
            return
        seen.add(norm_key)
        seen.add(concise.lower())
        bucket.append(concise)

    try:
        with open(apt_rmk_path, "r", encoding="utf-8-sig", errors="ignore") as f:
            reader = csv.DictReader(f)
            for row in reader:
                site_type = (row.get("SITE_TYPE_CODE") or "").strip().upper()
                if site_type == "H":
                    continue
                raw_rmk = (
                    row.get("REMARK")
                    or row.get("RMK_TEXT")
                    or row.get("REMARK_TEXT")
                    or ""
                )
                cleaned = re.sub(r"\s+", " ", str(raw_rmk)).strip()
                if not cleaned:
                    continue
                if not _FUEL_REMARK_RE.search(cleaned):
                    continue
                site_no = (row.get("SITE_NO") or "").strip()
                arpt_id = (row.get("ARPT_ID") or "").strip().upper()
                if site_no:
                    _append_remark(remarks_by_site, seen_by_site, site_no, cleaned)
                if arpt_id:
                    _append_remark(remarks_by_ident, seen_by_ident, arpt_id, cleaned)
    except OSError:
        return {}, {}

    return remarks_by_site, remarks_by_ident


def _parse_int_round(val: Any) -> Optional[int]:
    num = _parse_float_safe(val)
    if num is None:
        return None
    return int(round(num))


def _fallback_nasr_cycle(now: datetime) -> Tuple[str, Dict[str, str]]:
    """Compute the active 28-day AIRAC cycle date and direct nfdc.faa.gov ZIP URLs."""
    from datetime import timedelta

    anchor = datetime(2026, 11, 26, tzinfo=timezone.utc)
    days_diff = (now.replace(hour=0, minute=0, second=0, microsecond=0) - anchor).days
    step = days_diff // 28
    cycle_dt = anchor + timedelta(days=step * 28)
    cycle_iso = cycle_dt.strftime("%Y-%m-%d")
    zip_prefix = cycle_dt.strftime("%d_%b_%Y")
    return cycle_iso, {
        "APT": f"https://nfdc.faa.gov/webContent/28DaySub/extra/{zip_prefix}_APT_CSV.zip",
        "FRQ": f"https://nfdc.faa.gov/webContent/28DaySub/extra/{zip_prefix}_FRQ_CSV.zip",
    }


def _validate_faa_url(url: str) -> str:
    """Allowlist only https://nfdc.faa.gov and https://www.faa.gov."""
    return validate_allowed_https_url(url, ALLOWED_FAA_HOSTS)


def _download_to_temp_file(
    response,
    dest_dir: str,
    max_bytes: int = MAX_NASR_DOWNLOAD_BYTES,
    prefix: str = ".nasr_dl_",
    chunk_size: int = 65536,
) -> Tuple[str, int]:
    """Stream an HTTP response to a temp file in dest_dir while enforcing max_bytes."""
    headers = getattr(response, "headers", None)
    if headers is not None:
        try:
            cl = headers.get("Content-Length")
            if cl is not None and int(str(cl).strip()) > max_bytes:
                raise ValueError(f"FAA NASR download exceeds max allowed size ({max_bytes} bytes).")
        except ValueError as ve:
            if "max allowed size" in str(ve):
                raise
        except Exception:
            pass

    os.makedirs(dest_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=prefix, suffix=".tmp", dir=dest_dir)
    total = 0
    try:
        with os.fdopen(fd, "wb") as f_out:
            while True:
                try:
                    chunk = response.read(chunk_size)
                except TypeError:
                    chunk = response.read()
                    if chunk:
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(
                                f"FAA NASR download exceeds max allowed size ({max_bytes} bytes)."
                            )
                        f_out.write(chunk)
                    break
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(
                        f"FAA NASR download exceeds max allowed size ({max_bytes} bytes)."
                    )
                f_out.write(chunk)
        return tmp_path, total
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _extract_zip_member_atomic(
    zf: zipfile.ZipFile,
    member_path: str,
    dest_path: str,
    remaining_bytes: int,
    chunk_size: int = 65536,
) -> int:
    """
    Extract a single ZIP member atomically via temp file + os.replace(), enforcing
    a strict cap on actual decompressed bytes written.
    """
    info = zf.getinfo(member_path)
    if info.file_size > remaining_bytes:
        raise ValueError(
            f"FAA NASR archive member {member_path} exceeds uncompressed size cap."
        )

    parent = os.path.dirname(dest_path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".nasr_", suffix=".tmp", dir=parent)
    written = 0
    try:
        with zf.open(info, "r") as src, os.fdopen(fd, "wb") as dst:
            while True:
                chunk = src.read(chunk_size)
                if not chunk:
                    break
                written += len(chunk)
                if written > remaining_bytes:
                    raise ValueError(
                        f"FAA NASR archive member {member_path} exceeded uncompressed size cap during extraction."
                    )
                dst.write(chunk)
        os.replace(tmp_path, dest_path)
        return written
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def discover_active_nasr_cycle(today: Optional[datetime] = None) -> Tuple[str, Dict[str, str]]:
    """
    Resolve the active FAA 28-day NASR cycle date and ZIP URLs for APT and FRQ CSVs.
    Returns (cycle_date_str, {"APT": apt_zip_url, "FRQ": frq_zip_url}).
    """
    now = today or datetime.now(timezone.utc)
    today_str = now.strftime("%Y-%m-%d")

    headers = {"User-Agent": FAA_USER_AGENT}
    try:
        req = urllib.request.Request(_validate_faa_url(NASR_LANDING_URL), headers=headers)
        with _urlopen_with_ssl_fallback(req, timeout=20, allowed_hosts=ALLOWED_FAA_HOSTS) as resp:
            landing_html = _read_response_bounded(resp, MAX_NASR_HTML_BYTES).decode(
                "utf-8", errors="ignore"
            )

        cycle_dates = sorted(
            set(re.findall(r"NASR_Subscription/(\d{4}-\d{2}-\d{2})", landing_html)),
            reverse=True,
        )
        if not cycle_dates:
            raise RuntimeError("No 28-Day NASR cycle dates found")

        # Prefer the most recent cycle already in effect (<= today), else fallback to earliest
        active_cycle = next((c for c in cycle_dates if c <= today_str), cycle_dates[-1])

        cycle_url = _validate_faa_url(f"{NASR_LANDING_URL}{active_cycle}")
        req_cycle = urllib.request.Request(cycle_url, headers=headers)
        with _urlopen_with_ssl_fallback(req_cycle, timeout=20, allowed_hosts=ALLOWED_FAA_HOSTS) as resp:
            cycle_html = _read_response_bounded(resp, MAX_NASR_HTML_BYTES).decode(
                "utf-8", errors="ignore"
            )

        apt_url = None
        for cand in re.findall(r'href=["\']([^"\']*?_APT_CSV\.zip)["\']', cycle_html, re.IGNORECASE):
            resolved = urllib.parse.urljoin(cycle_url, cand.strip())
            try:
                apt_url = _validate_faa_url(resolved)
                break
            except ValueError:
                logger.warning("Skipping disallowed FAA APT href: %r", cand[:200])

        frq_url = None
        for cand in re.findall(r'href=["\']([^"\']*?_FRQ_CSV\.zip)["\']', cycle_html, re.IGNORECASE):
            resolved = urllib.parse.urljoin(cycle_url, cand.strip())
            try:
                frq_url = _validate_faa_url(resolved)
                break
            except ValueError:
                logger.warning("Skipping disallowed FAA FRQ href: %r", cand[:200])

        if not apt_url or not frq_url:
            raise RuntimeError(f"Allowlisted APT/FRQ CSV ZIP links missing for {active_cycle}")

        return active_cycle, {
            "APT": apt_url,
            "FRQ": frq_url,
        }
    except Exception:
        return _fallback_nasr_cycle(now)


def _atomic_write_bytes(dest_path: str, payload: bytes) -> None:
    parent = os.path.dirname(dest_path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".nasr_", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        os.replace(tmp_path, dest_path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def sync_faa_nasr_data(data_dir: Optional[str] = None) -> Dict[str, Any]:
    """
    Downloads the active FAA 28-Day NASR APT and FRQ CSV bundles and extracts
    APT_BASE.csv, APT_RWY.csv, APT_RMK.csv (when present), and FRQ.csv into <data_dir>/faa_nasr/.
    """
    nasr_dir = get_nasr_dir(data_dir)
    os.makedirs(nasr_dir, exist_ok=True)

    cycle_date, urls = discover_active_nasr_cycle()
    headers = {"User-Agent": FAA_USER_AGENT}

    extracted_sizes: Dict[str, int] = {}
    total_uncompressed = 0
    targets = {
        _validate_faa_url(urls["APT"]): (
            ("APT_BASE.csv", "APT_RWY.csv"),
            ("APT_RMK.csv",),
        ),
        _validate_faa_url(urls["FRQ"]): (
            ("FRQ.csv",),
            (),
        ),
    }

    for zip_url, (required_members, optional_members) in targets.items():
        req = urllib.request.Request(zip_url, headers=headers)
        tmp_zip_path = None
        try:
            with _urlopen_with_ssl_fallback(req, timeout=60, allowed_hosts=ALLOWED_FAA_HOSTS) as resp:
                tmp_zip_path, _zip_size = _download_to_temp_file(
                    resp,
                    nasr_dir,
                    max_bytes=MAX_NASR_DOWNLOAD_BYTES,
                    prefix=".nasr_zip_",
                )
            with zipfile.ZipFile(tmp_zip_path, "r") as zf:
                available = {os.path.basename(n).upper(): n for n in zf.namelist()}
                for target_name in required_members:
                    member_key = target_name.upper()
                    if member_key not in available:
                        raise RuntimeError(f"{target_name} missing from FAA NASR archive {zip_url}")
                    remaining = MAX_NASR_UNCOMPRESSED_BYTES - total_uncompressed
                    if remaining <= 0:
                        raise ValueError("FAA NASR uncompressed extraction byte cap exceeded.")
                    written = _extract_zip_member_atomic(
                        zf,
                        available[member_key],
                        os.path.join(nasr_dir, target_name),
                        remaining_bytes=remaining,
                    )
                    total_uncompressed += written
                    extracted_sizes[target_name] = written
                for target_name in optional_members:
                    member_key = target_name.upper()
                    if member_key not in available:
                        continue
                    remaining = MAX_NASR_UNCOMPRESSED_BYTES - total_uncompressed
                    if remaining <= 0:
                        raise ValueError("FAA NASR uncompressed extraction byte cap exceeded.")
                    written = _extract_zip_member_atomic(
                        zf,
                        available[member_key],
                        os.path.join(nasr_dir, target_name),
                        remaining_bytes=remaining,
                    )
                    total_uncompressed += written
                    extracted_sizes[target_name] = written
        finally:
            if tmp_zip_path:
                try:
                    os.unlink(tmp_zip_path)
                except OSError:
                    pass

    now_dt = datetime.now(timezone.utc)
    now_ts = time.time()
    meta = {
        "effective_date": cycle_date,
        "synced_at_iso": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "synced_at_human": now_dt.strftime("%b %d, %Y %I:%M %p UTC"),
        "last_checked_at": now_ts,
        "last_checked_iso": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "apt_zip_url": urls["APT"],
        "frq_zip_url": urls["FRQ"],
        "files": extracted_sizes,
    }
    _atomic_write_bytes(
        os.path.join(nasr_dir, ".nasr_meta.json"),
        json.dumps(meta, indent=2).encode("utf-8"),
    )
    return meta


def get_local_nasr_meta(data_dir: Optional[str] = None) -> Dict[str, Any]:
    """Read cached FAA NASR metadata from <data_dir>/faa_nasr/.nasr_meta.json."""
    meta_path = os.path.join(get_nasr_dir(data_dir), ".nasr_meta.json")
    if not os.path.isfile(meta_path):
        return {}
    try:
        with open(meta_path, "r", encoding="utf-8") as mf:
            data = json.load(mf)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def refresh_faa_nasr_if_due(
    data_dir: Optional[str] = None,
    check_interval_seconds: Optional[int] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Check if a newer FAA 28-Day NASR AIRAC cycle is active and sync CSVs if needed.
    Skips network work when auto-sync is disabled or check_interval_seconds has not elapsed.
    """
    nasr_dir = get_nasr_dir(data_dir)
    meta = get_local_nasr_meta(data_dir)
    all_present = all(
        os.path.isfile(os.path.join(nasr_dir, fname))
        for fname in ("APT_BASE.csv", "APT_RWY.csv", "FRQ.csv")
    )
    interval = (
        DEFAULT_FAA_NASR_CHECK_INTERVAL_SECONDS
        if check_interval_seconds is None
        else max(60, int(check_interval_seconds))
    )
    now_ts = time.time()

    if not force:
        if not DEFAULT_FAA_NASR_AUTO_SYNC:
            return {
                "checked": False,
                "updated": False,
                "reason": "disabled",
                "effective_date": meta.get("effective_date"),
            }
        last_checked = float(meta.get("last_checked_at") or 0.0)
        if all_present and last_checked > 0 and (now_ts - last_checked) < interval:
            return {
                "checked": False,
                "updated": False,
                "reason": "check_interval_not_elapsed",
                "effective_date": meta.get("effective_date"),
            }

    active_cycle, _urls = discover_active_nasr_cycle()
    if not force and all_present and meta.get("effective_date") == active_cycle:
        now_dt = datetime.now(timezone.utc)
        updated_meta = dict(meta)
        updated_meta["last_checked_at"] = now_ts
        updated_meta["last_checked_iso"] = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        _atomic_write_bytes(
            os.path.join(nasr_dir, ".nasr_meta.json"),
            json.dumps(updated_meta, indent=2).encode("utf-8"),
        )
        return {
            "checked": True,
            "updated": False,
            "reason": "already_current",
            "effective_date": active_cycle,
            "synced_at_human": updated_meta.get("synced_at_human"),
        }

    new_meta = sync_faa_nasr_data(data_dir)
    return {
        "checked": True,
        "updated": True,
        "previous_cycle": meta.get("effective_date"),
        "effective_date": new_meta.get("effective_date"),
        "synced_at_human": new_meta.get("synced_at_human"),
        "files": new_meta.get("files", {}),
    }


def _map_nasr_frequency(row: Dict[str, str]) -> Optional[Tuple[int, Dict[str, Any]]]:
    """
    Convert an FAA FRQ.csv row into (priority_rank, freq_dict) for civil VHF (108-137 MHz).
    Returns None for military/non-civil UHF, noise uses, or invalid frequencies.
    """
    mhz = _parse_float_safe(row.get("FREQ"))
    if mhz is None or not (108.0 <= mhz <= 137.0):
        return None

    use = (row.get("FREQ_USE") or "").strip().upper()
    fac_type = (row.get("FACILITY_TYPE") or "").strip().upper()
    sector = (row.get("SECTORIZATION") or "").strip()
    is_radar_use = ("APCH" in use or "DEP" in use or "CLASS" in use or "TRSA" in use)
    if is_radar_use:
        call_sign = (
            row.get("PRIMARY_APPROACH_RADIO_CALL")
            or row.get("SERVICED_FAC_NAME")
            or row.get("FAC_NAME")
            or ""
        ).strip()
    else:
        call_sign = (
            row.get("TOWER_OR_COMM_CALL")
            or row.get("SERVICED_FAC_NAME")
            or row.get("FAC_NAME")
            or ""
        ).strip()

    if any(kw in use for kw in _NOISE_FREQ_KEYWORDS):
        return None
    if fac_type == "RCAG" and "APCH" not in use and "DEP" not in use:
        return None

    is_primary = ("/P" in use) or ("IC" in use) or ("CLASS" in use) or ("TRSA" in use)
    is_secondary = ("/S" in use)
    priority = 0 if is_primary else (2 if is_secondary else 1)

    norm_type: Optional[str] = None
    label_hint = ""

    if fac_type == "ASOS_AWOS" or "ASOS" in use or "AWOS" in use:
        norm_type = "ASOS" if "ASOS" in use else "AWOS"
        label_hint = norm_type
    elif "ATIS" in use:
        norm_type = "ATIS"
        label_hint = "D-ATIS" if "D-ATIS" in use else "ATIS"
    elif "LCL" in use:
        norm_type = "TWR"
        label_hint = "TWR"
    elif "GND" in use:
        norm_type = "GND"
        label_hint = "GND"
    elif "CD/" in use or use == "CD":
        norm_type = "CLD"
        label_hint = "CLNC DEL"
    elif use == "CTAF":
        norm_type = "CTAF"
        label_hint = "CTAF"
    elif use == "UNICOM":
        norm_type = "UNIC"
        label_hint = "UNICOM"
    elif ("APCH" in use and "DEP" in use) or "CLASS B" in use or "CLASS C" in use or "TRSA" in use:
        norm_type = "A/D"
        label_hint = "APP/DEP"
    elif "APCH" in use:
        norm_type = "APP"
        label_hint = "APP"
    elif "DEP" in use:
        norm_type = "DEP"
        label_hint = "DEP"
    else:
        return None

    desc_parts = []
    if call_sign:
        desc_parts.append(call_sign.title() if call_sign.isupper() else call_sign)
    if label_hint and (not desc_parts or label_hint not in desc_parts[0].upper()):
        desc_parts.append(label_hint)
    if sector:
        desc_parts.append(f"({sector})")

    freq_item = {
        "type": norm_type,
        "description": " ".join(desc_parts) or norm_type,
        "frequency_mhz": round(mhz, 3),
    }
    return priority, freq_item


def load_faa_nasr_overlay(data_dir: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Loads authoritative airport, runway, and VHF frequency overlays from
    <data_dir>/faa_nasr/{APT_BASE.csv, APT_RWY.csv, FRQ.csv}.
    Returns None if APT_BASE.csv is not present.
    """
    nasr_dir = get_nasr_dir(data_dir)
    apt_base_path = os.path.join(nasr_dir, "APT_BASE.csv")
    if not os.path.isfile(apt_base_path):
        return None

    apt_rwy_path = os.path.join(nasr_dir, "APT_RWY.csv")
    apt_rmk_path = os.path.join(nasr_dir, "APT_RMK.csv")
    frq_path = os.path.join(nasr_dir, "FRQ.csv")
    meta_path = os.path.join(nasr_dir, ".nasr_meta.json")

    remarks_by_site, remarks_by_ident = parse_apt_rmk_fuel_remarks(apt_rmk_path)

    effective_date = None
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, "r", encoding="utf-8") as mf:
                effective_date = json.load(mf).get("effective_date")
        except Exception:
            effective_date = None

    by_ident: Dict[str, Dict[str, Any]] = {}
    site_to_idents: Dict[str, List[str]] = {}
    public_airports: List[Dict[str, Any]] = []
    private_airports: List[Dict[str, Any]] = []
    seen_public_icaos = set()
    seen_private_icaos = set()
    closed_idents = set()
    open_idents = set()
    private_nonmil_idents = set()

    with open(apt_base_path, "r", encoding="utf-8-sig", errors="ignore") as f:
        reader = csv.DictReader(f)
        for row in reader:
            site_type = (row.get("SITE_TYPE_CODE") or "").strip().upper()
            # Keep fixed-wing airports (A), seaplane bases (C/S), balloon/glider (G/B); skip heliports (H)
            if site_type == "H":
                continue

            status = (row.get("ARPT_STATUS") or "").strip().upper()
            arpt_id = (row.get("ARPT_ID") or "").strip().upper()
            icao_id = (row.get("ICAO_ID") or "").strip().upper()
            state = (row.get("STATE_CODE") or "").strip().upper()
            country = (row.get("COUNTRY_CODE") or "").strip().upper()

            if status in ("CP", "CI"):
                for k in (icao_id, arpt_id):
                    if k:
                        closed_idents.add(k)
                continue

            ownership = (row.get("OWNERSHIP_TYPE_CODE") or "").strip().upper()
            use_code = (row.get("FACILITY_USE_CODE") or "").strip().upper()

            if status == "O":
                for k in (icao_id, arpt_id):
                    if k:
                        open_idents.add(k)
                if use_code == "PR" and ownership not in ("MA", "MN", "MR", "CG"):
                    for k in (icao_id, arpt_id):
                        if k:
                            private_nonmil_idents.add(k)

            site_no = (row.get("SITE_NO") or "").strip()
            twr_code = (row.get("TWR_TYPE_CODE") or "").strip().upper()
            elev_val = _parse_int_round(row.get("ELEV"))
            eff_date_row = (row.get("EFF_DATE") or "").strip()
            if not effective_date and eff_date_row:
                effective_date = eff_date_row.replace("/", "-")

            lat_val = _parse_float_safe(row.get("LAT_DECIMAL"))
            lon_val = _parse_float_safe(row.get("LONG_DECIMAL"))
            raw_fuel_types = (row.get("FUEL_TYPES") or "").strip()
            faa_fuel_types = normalize_faa_fuel_types(raw_fuel_types)
            faa_fuel_remarks = list(
                (remarks_by_site.get(site_no) if site_no else None)
                or (remarks_by_ident.get(arpt_id) if arpt_id else None)
                or (remarks_by_ident.get(icao_id) if icao_id else None)
                or []
            )

            if site_type == "C":
                fac_class = "seaplane"
            elif ownership in ("MA", "MN", "MR", "CG"):
                fac_class = "military"
            else:
                fac_class = "public"

            if icao_id:
                canonical_icao = icao_id
            elif len(arpt_id) == 3 and arpt_id.isalpha() and state not in NON_CONUS_STATES:
                canonical_icao = "K" + arpt_id
            else:
                canonical_icao = arpt_id

            formatted_name = _format_faa_airport_name(row.get("ARPT_NAME") or arpt_id, site_type)
            raw_city = (row.get("CITY") or "").strip()
            formatted_city = raw_city.title() if raw_city else formatted_name

            rec = {
                "site_no": site_no,
                "arpt_id": arpt_id,
                "icao_id": icao_id,
                "icao": canonical_icao,
                "name": formatted_name,
                "city": formatted_city,
                "state": state,
                "country": country,
                "lat": round(lat_val, 4) if lat_val is not None else None,
                "lon": round(lon_val, 4) if lon_val is not None else None,
                "site_type_code": site_type,
                "facility_use_code": use_code,
                "tower": twr_code.startswith("ATCT"),
                "twr_type_code": twr_code,
                "elevation_ft": elev_val,
                "facility_type": fac_class,
                "ownership": ownership,
                "arpt_status": status,
                "faa_fuel_types": faa_fuel_types,
                "faa_fuel_remarks": faa_fuel_remarks,
                "faa_reports_fuel": bool(raw_fuel_types),
                "ctaf_base": _parse_float_safe(row.get("CTAF_FREQ")),
                "unicom_base": _parse_float_safe(row.get("UNICOM_FREQ")),
            }

            keys: List[str] = []
            if icao_id:
                keys.append(icao_id)
            if arpt_id:
                keys.append(arpt_id)
                if len(arpt_id) == 3 and arpt_id.isalpha() and state not in NON_CONUS_STATES:
                    keys.append("K" + arpt_id)

            is_open = status == "O"
            for k in keys:
                existing = by_ident.get(k)
                if existing is None or (is_open and existing.get("arpt_status") != "O"):
                    by_ident[k] = rec
            if site_no:
                site_to_idents[site_no] = keys

            if (
                status == "O"
                and country == "US"
                and bool(state)
                and site_type in ("A", "C")
                and use_code == "PU"
                and canonical_icao
                and lat_val is not None
                and lon_val is not None
                and canonical_icao not in seen_public_icaos
            ):
                seen_public_icaos.add(canonical_icao)
                public_airports.append(rec)
            elif (
                status == "O"
                and country == "US"
                and bool(state)
                and site_type == "A"
                and use_code == "PR"
                and ownership not in ("MA", "MN", "MR", "CG")
                and canonical_icao
                and lat_val is not None
                and lon_val is not None
                and canonical_icao not in seen_public_icaos
                and canonical_icao not in seen_private_icaos
            ):
                seen_private_icaos.add(canonical_icao)
                priv_rec = dict(rec)
                priv_rec["facility_type"] = "private"
                priv_rec["is_private"] = True
                private_airports.append(priv_rec)

    if seen_public_icaos and private_airports:
        private_airports = [p for p in private_airports if p.get("icao") not in seen_public_icaos]

    closed_idents = closed_idents - open_idents

    runways_by_site: Dict[str, List[Dict[str, Any]]] = {}
    runways_by_ident: Dict[str, List[Dict[str, Any]]] = {}
    if os.path.isfile(apt_rwy_path):
        with open(apt_rwy_path, "r", encoding="utf-8-sig", errors="ignore") as f:
            reader = csv.DictReader(f)
            for row in reader:
                site_type = (row.get("SITE_TYPE_CODE") or "").strip().upper()
                if site_type == "H":
                    continue
                rwy_id = (row.get("RWY_ID") or "").strip()
                if not rwy_id or _HELIPAD_ID_RE.match(rwy_id):
                    continue
                length = _parse_int_round(row.get("RWY_LEN")) or 0
                width = _parse_int_round(row.get("RWY_WIDTH")) or 0
                if 0 < length < 300:
                    continue
                surf = normalize_surface((row.get("SURFACE_TYPE_CODE") or "").strip())
                lgt_code = (row.get("RWY_LGT_CODE") or "").strip().upper()
                lighted = bool(lgt_code and lgt_code != "NONE")

                rwy_obj = {
                    "id": rwy_id,
                    "length": length,
                    "width": width,
                    "surface": surf,
                    "lighted": lighted,
                }
                site_no = (row.get("SITE_NO") or "").strip()
                arpt_id = (row.get("ARPT_ID") or "").strip().upper()
                if site_no:
                    runways_by_site.setdefault(site_no, []).append(rwy_obj)
                if arpt_id:
                    runways_by_ident.setdefault(arpt_id, []).append(rwy_obj)

        for rlist in runways_by_site.values():
            rlist.sort(key=lambda r: r["length"], reverse=True)
        for rlist in runways_by_ident.values():
            rlist.sort(key=lambda r: r["length"], reverse=True)

    for prec in private_airports:
        s_no = prec.get("site_no") or ""
        a_id = prec.get("arpt_id") or ""
        prec["runways"] = list(
            (runways_by_site.get(s_no) if s_no else None)
            or (runways_by_ident.get(a_id) if a_id else None)
            or []
        )

    raw_freqs_by_ident: Dict[str, List[Tuple[int, Dict[str, Any]]]] = {}
    seen_freq_keys: Dict[str, set] = {}
    if os.path.isfile(frq_path):
        with open(frq_path, "r", encoding="utf-8-sig", errors="ignore") as f:
            reader = csv.DictReader(f)
            for row in reader:
                mapped = _map_nasr_frequency(row)
                if not mapped:
                    continue
                prio, freq_item = mapped
                serviced = (row.get("SERVICED_FACILITY") or "").strip().upper()
                if not serviced:
                    continue
                dedup_sig = (freq_item["type"], freq_item["frequency_mhz"])
                seen = seen_freq_keys.setdefault(serviced, set())
                if dedup_sig in seen:
                    continue
                seen.add(dedup_sig)
                raw_freqs_by_ident.setdefault(serviced, []).append((prio, freq_item))

    freqs_by_ident: Dict[str, List[Dict[str, Any]]] = {}
    for ident_key, items in raw_freqs_by_ident.items():
        items.sort(key=lambda pair: (pair[0], pair[1]["type"], pair[1]["frequency_mhz"]))
        ordered = [pair[1] for pair in items]
        freqs_by_ident[ident_key] = ordered
        nasr_rec = by_ident.get(ident_key)
        if nasr_rec:
            if nasr_rec.get("icao_id") and nasr_rec["icao_id"] not in freqs_by_ident:
                freqs_by_ident[nasr_rec["icao_id"]] = ordered

    return {
        "effective_date": effective_date or "2026",
        "by_ident": by_ident,
        "public_airports": public_airports,
        "private_airports": private_airports,
        "closed_idents": closed_idents,
        "private_nonmil_idents": private_nonmil_idents,
        "runways_by_site": runways_by_site,
        "runways_by_ident": runways_by_ident,
        "freqs_by_ident": freqs_by_ident,
        "remarks_by_site": remarks_by_site,
        "remarks_by_ident": remarks_by_ident,
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="FAA 28-Day NASR CSV Ingester")
    parser.add_argument("--sync", action="store_true", help="Download active FAA NASR APT/FRQ CSVs")
    args = parser.parse_args()
    if args.sync:
        meta = sync_faa_nasr_data()
        print(f"Synced FAA NASR effective {meta['effective_date']}: {meta['files']}")
    else:
        overlay = load_faa_nasr_overlay()
        if overlay is None:
            print("No local FAA NASR CSVs found. Run with --sync.")
        else:
            print(
                f"Loaded FAA NASR {overlay['effective_date']}: "
                f"{len(overlay['by_ident'])} idents, "
                f"{len(overlay['freqs_by_ident'])} freq sets"
            )
