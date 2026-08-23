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
OUTPUT_JSON = os.path.join(DATA_DIR, "fuel_data.json")
OUTPUT_JS = os.path.join(DATA_DIR, "fuel_data.js")
METADATA_JSON = os.path.join(DATA_DIR, ".ourairports_meta.json")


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

        # Attach frequencies from airport-frequencies.csv
        freq_list = freqs_by_ident.get(icao) or freqs_by_ident.get(faa) or []
        if not freq_list and icao.startswith("K"):
            freq_list = freqs_by_ident.get(icao[1:]) or []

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

        # Merge cached fuel prices if present
        cached = existing_fuel_cache.get(icao) or existing_fuel_cache.get(faa) or {}
        fbos = cached.get("fbos") or apt.get("fbos") or []
        best_price = cached.get("best_price") if cached.get("best_price") is not None else apt.get("best_price")
        primary_fuel = cached.get("primary_fuel") or apt.get("primary_fuel")
        fuels_available = cached.get("fuels_available") or apt.get("fuels_available") or []
        last_updated = cached.get("last_updated") or apt.get("last_updated")
        fetched_at = cached.get("fetched_at") or apt.get("fetched_at")

        apt_obj = {
            **apt,
            "tower": has_tower,
            "ctaf_freq": round(ctaf_freq, 3),
            "unicom_freq": round(unicom_freq, 3),
            "frequencies": freq_list,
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
    meta = {
        "last_synced_iso": now_iso,
        "last_synced_human": now_human,
        "total_airports": len(airports),
        "total_frequencies_indexed": len(freqs_by_ident),
        "airports_csv_mtime": os.path.getmtime(AIRPORTS_CSV) if os.path.exists(AIRPORTS_CSV) else None,
        "frequencies_csv_mtime": os.path.getmtime(FREQUENCIES_CSV) if os.path.exists(FREQUENCIES_CSV) else None,
    }
    with open(METADATA_JSON, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    print(f"Database build complete: {len(airports)} public airports successfully processed.")
    return meta


if __name__ == "__main__":
    build_database()
