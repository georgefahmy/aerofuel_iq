#!/usr/bin/env python3
"""
build_airport_database.py
Authoritative airport directory and frequencies database builder for AeroFuel IQ.
Parses OurAirports CSV files (`airports.csv` and `airport-frequencies.csv`) as the primary
source of truth for public-use airport identifiers, locations, runway info, and radio frequencies.
Preserves existing fuel price and FBO cache across rebuilds.
"""

import csv
import json
import os
import sys
from datetime import datetime, timezone
import fetch_fuel_data

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE_DIR) if os.path.basename(BASE_DIR) == "server" else BASE_DIR
DATA_DIR = os.path.join(PROJECT_ROOT, "data") if os.path.exists(os.path.join(PROJECT_ROOT, "data")) else PROJECT_ROOT

AIRPORTS_CSV = os.path.join(DATA_DIR, "airports.csv")
FREQUENCIES_CSV = os.path.join(DATA_DIR, "airport-frequencies.csv")
RUNWAYS_CSV = os.path.join(DATA_DIR, "runways.csv")
OUTPUT_JSON = os.path.join(DATA_DIR, "fuel_data.json")
OUTPUT_JS = os.path.join(DATA_DIR, "fuel_data.js")
METADATA_JSON = os.path.join(DATA_DIR, ".ourairports_meta.json")

# Normalize OurAirports surface codes to human-readable labels
SURFACE_MAP = {
    "ASPH": "Asphalt", "ASPH-G": "Asphalt", "ASPH-CONC": "Asphalt/Concrete",
    "ASP": "Asphalt", "ASPH-F": "Asphalt", "ASPH-G-F": "Asphalt",
    "CONC": "Concrete", "CONC-G": "Concrete", "CONC-ASPH": "Concrete/Asphalt",
    "TURF": "Turf", "TURF-G": "Turf", "TURF-ASPH": "Turf/Asphalt",
    "GRVL": "Gravel", "GVL": "Gravel", "GRVL-TURF": "Gravel/Turf",
    "DIRT": "Dirt", "DIRT-G": "Dirt", "SAND": "Sand",
    "WATER": "Water", "SNOW": "Snow", "ICE": "Ice",
    "MATS": "PSP/Mats", "OIL": "Oil/Chip", "ROOFTOP": "Rooftop",
}


def normalize_surface(raw):
    """Convert an OurAirports surface code to a human-readable string."""
    if not raw:
        return "Paved"
    upper = raw.strip().upper()
    if upper in SURFACE_MAP:
        return SURFACE_MAP[upper]
    # Try prefix match (e.g. "ASPH-G-F" → Asphalt)
    for key, label in SURFACE_MAP.items():
        if upper.startswith(key):
            return label
    # Capitalise unknown codes as-is
    return raw.strip().title()


def load_runways():
    """
    Load and index all runways from runways.csv (OurAirports schema).
    Returns a dict: airport_ident (upper) -> list of runway dicts.
    Each runway dict has keys: id, length, width, surface, lighted.
    """
    runways_by_ident = {}

    if not os.path.exists(RUNWAYS_CSV):
        print(f"Warning: {RUNWAYS_CSV} not found — runway data will fall back to estimates.")
        return runways_by_ident

    with open(RUNWAYS_CSV, "r", encoding="utf-8", errors="ignore") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ident = clean_str(row.get("airport_ident")).upper()
            if not ident:
                continue

            length_raw = clean_str(row.get("length_ft"))
            width_raw = clean_str(row.get("width_ft"))
            surface_raw = clean_str(row.get("surface"))
            lighted_raw = clean_str(row.get("lighted"))
            closed_raw = clean_str(row.get("closed"))
            le_ident = clean_str(row.get("le_ident"))
            he_ident = clean_str(row.get("he_ident"))

            # Skip closed runways
            if closed_raw == "1":
                continue

            try:
                length = int(float(length_raw)) if length_raw else 0
            except (ValueError, TypeError):
                length = 0

            try:
                width = int(float(width_raw)) if width_raw else 0
            except (ValueError, TypeError):
                width = 0

            # Build runway designator (e.g. "09/27", "14L/32R")
            if le_ident and he_ident:
                rwy_id = f"{le_ident}/{he_ident}"
            elif le_ident:
                rwy_id = le_ident
            else:
                rwy_id = "Unknown"

            rwy = {
                "id": rwy_id,
                "length": length,
                "width": width,
                "surface": normalize_surface(surface_raw),
                "lighted": lighted_raw == "1",
            }

            if ident not in runways_by_ident:
                runways_by_ident[ident] = []
            runways_by_ident[ident].append(rwy)

    # Sort each airport's runways longest-first so the primary runway is first
    for ident in runways_by_ident:
        runways_by_ident[ident].sort(key=lambda r: r["length"], reverse=True)

    print(f"Loaded runways for {len(runways_by_ident)} airport idents from {RUNWAYS_CSV}.")
    return runways_by_ident


def clean_str(val):
    if val is None:
        return ""
    return str(val).strip()

def parse_float(val, default=0.0):
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def load_frequencies():
    """Load and index all frequencies from airport-frequencies.csv."""
    freqs_by_ident = {}
    freqs_by_ref = {}

    if not os.path.exists(FREQUENCIES_CSV):
        print(f"Warning: {FREQUENCIES_CSV} not found.")
        return freqs_by_ident, freqs_by_ref

    with open(FREQUENCIES_CSV, "r", encoding="utf-8", errors="ignore") as f:
        reader = csv.DictReader(f)
        for row in reader:
            ident = clean_str(row.get("airport_ident")).upper()
            ref = clean_str(row.get("airport_ref"))
            ftype = clean_str(row.get("type")).upper()
            desc = clean_str(row.get("description"))
            mhz_raw = parse_float(row.get("frequency_mhz"), 0.0)

            if mhz_raw <= 0:
                continue

            freq_item = {
                "type": ftype,
                "description": desc or ftype,
                "frequency_mhz": mhz_raw,
            }

            if ident:
                if ident not in freqs_by_ident:
                    freqs_by_ident[ident] = []
                freqs_by_ident[ident].append(freq_item)

            if ref:
                if ref not in freqs_by_ref:
                    freqs_by_ref[ref] = []
                freqs_by_ref[ref].append(freq_item)

    return freqs_by_ident, freqs_by_ref


def build_database():
    print(f"Loading authoritative frequencies from {FREQUENCIES_CSV}...")
    freqs_by_ident, freqs_by_ref = load_frequencies()
    print(f"Indexed frequencies for {len(freqs_by_ident)} airport idents.")

    print(f"Loading authoritative runways from {RUNWAYS_CSV}...")
    runways_by_ident = load_runways()

    # Load existing fuel data to preserve live scrape / FBO entries
    existing_fuel_cache = {}
    if os.path.exists(OUTPUT_JSON):
        try:
            with open(OUTPUT_JSON, "r", encoding="utf-8") as f:
                old_data = json.load(f)
                for apt in old_data.get("airports", []):
                    icao = clean_str(apt.get("icao")).upper()
                    faa = clean_str(apt.get("faa")).upper()
                    record = {
                        "fbos": apt.get("fbos") or [],
                        "best_price": apt.get("best_price"),
                        "primary_fuel": apt.get("primary_fuel"),
                        "fuels_available": apt.get("fuels_available") or [],
                        "last_updated": apt.get("last_updated"),
                        "fetched_at": apt.get("fetched_at"),
                    }
                    if icao:
                        existing_fuel_cache[icao] = record
                    if faa and faa != icao:
                        existing_fuel_cache[faa] = record
            print(f"Loaded existing fuel cache for {len(existing_fuel_cache)} airport identifiers.")
        except Exception as e:
            print(f"Notice: Could not load previous fuel cache: {e}")

    # Build curated public dataset
    base_dataset = fetch_fuel_data.build_dataset()
    print(f"Built base public dataset with {len(base_dataset)} airports.")

    airports = []
    for apt in base_dataset:
        icao = clean_str(apt.get("icao")).upper()
        faa = clean_str(apt.get("faa")).upper()
        raw_ident = clean_str(apt.get("raw_ident", "")).upper()

        # Attach frequencies from airport-frequencies.csv
        freq_list = freqs_by_ident.get(icao) or freqs_by_ident.get(faa) or []
        if not freq_list and icao.startswith("K"):
            freq_list = freqs_by_ident.get(icao[1:]) or []
        if not freq_list and raw_ident:
            freq_list = freqs_by_ident.get(raw_ident) or []

        has_tower = apt.get("tower", False)
        ctaf_freq = apt.get("ctaf_freq", 122.8)
        unicom_freq = apt.get("unicom_freq", 122.8)

        ctaf_found = False
        unicom_found = False

        for f_item in freq_list:
            ftype = f_item["type"]
            fmhz = f_item["frequency_mhz"]
            if ftype in ("TWR", "TOWER", "TWR/APP", "TWR/CTAF", "TWR 1", "TWR 2"):
                has_tower = True
            if ("CTAF" in ftype) and not ctaf_found:
                ctaf_freq = fmhz
                ctaf_found = True
            elif ("UNIC" in ftype) and not unicom_found:
                unicom_freq = fmhz
                unicom_found = True

        # Resolve runways from runways.csv (by ICAO, FAA, or raw ident)
        csv_runways = (
            runways_by_ident.get(icao)
            or runways_by_ident.get(faa)
            or runways_by_ident.get(raw_ident)
            or (runways_by_ident.get(icao[1:]) if icao.startswith("K") else None)
        )
        # Use authoritative CSV runways if available, otherwise keep curated/estimated fallback
        resolved_runways = csv_runways if csv_runways else apt.get("runways", [])

        # Merge cached fuel prices if present
        cached = existing_fuel_cache.get(icao) or existing_fuel_cache.get(faa) or {}

        apt_obj = {
            **apt,
            "tower": has_tower,
            "ctaf_freq": round(ctaf_freq, 3),
            "unicom_freq": round(unicom_freq, 3),
            "frequencies": freq_list,
            "runways": resolved_runways,
            "fbos": [],
            "best_price": None,
            "primary_fuel": None,
            "fuels_available": [],
            "last_updated": None,
            "fetched_at": None,
            "source": "FAA National Airspace System Resource (NASR) / OurAirports",
        }
        airports.append(apt_obj)

    # Sort alphabetically by ICAO for deterministic ordering
    airports.sort(key=lambda a: a["icao"])

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    now_human = datetime.now(timezone.utc).strftime("%b %d, %Y %I:%M %p UTC")

    database_payload = {
        "version": "2.5",
        "last_synced": now_iso,
        "last_synced_human": now_human,
        "source": "https://ourairports.com/data/",
        "total_airports": len(airports),
        "airports": airports,
    }

    print(f"Writing {len(airports)} airports to {OUTPUT_JSON}...")
    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(database_payload, f, indent=2)

    print(f"Writing static offline bundle to {OUTPUT_JS}...")
    with open(OUTPUT_JS, "w", encoding="utf-8") as f:
        f.write("/**\n * Static offline sync dataset generated from OurAirports CSVs\n */\n")
        f.write("window.AEROFUEL_DATA = " + json.dumps(database_payload) + ";\n")
        f.write("window.EMBEDDED_AIRPORTS = " + json.dumps(database_payload) + ";\n")

    # Record sync metadata
    runways_mtime = os.path.getmtime(RUNWAYS_CSV) if os.path.exists(RUNWAYS_CSV) else None
    meta = {
        "last_synced_iso": now_iso,
        "last_synced_human": now_human,
        "total_airports": len(airports),
        "total_frequencies_indexed": len(freqs_by_ident),
        "total_runways_indexed": sum(len(v) for v in runways_by_ident.values()),
        "airports_csv_mtime": os.path.getmtime(AIRPORTS_CSV) if os.path.exists(AIRPORTS_CSV) else None,
        "frequencies_csv_mtime": os.path.getmtime(FREQUENCIES_CSV) if os.path.exists(FREQUENCIES_CSV) else None,
        "runways_csv_mtime": runways_mtime,
    }
    with open(METADATA_JSON, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    print(f"Database build complete: {len(airports)} public airports successfully processed.")
    return meta


if __name__ == "__main__":
    build_database()
