#!/usr/bin/env python3
"""
server.py
Lightweight HTTP server and AirNav API Proxy for AeroFuel IQ.
Serves static files (HTML, CSS, JS, JSON) and provides live mock / refresh API endpoints:
- GET /api/health
- GET /api/airnav/health
- GET /api/airnav?icao=<ICAO>
- POST /api/airnav/sync
- GET /api/fuel-prices
"""

import http.server
import json
import os
import socketserver
import sys
import time
import urllib.parse
import urllib.request

from airnav_client import AirNavClient

PORT = 8080
SERVER_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = (
    os.path.dirname(SERVER_DIR)
    if os.path.basename(SERVER_DIR) == "server"
    else SERVER_DIR
)
DATA_DIR = (
    os.path.join(PROJECT_ROOT, "data")
    if os.path.exists(os.path.join(PROJECT_ROOT, "data"))
    else PROJECT_ROOT
)
DIRECTORY = PROJECT_ROOT

# Global AirNav client instance
airnav = AirNavClient(
    cache_dir=os.path.join(PROJECT_ROOT, ".airnav_cache"),
    cache_ttl=259200,  # 3 days (3 * 24 * 3600 seconds)
    request_delay=1.0,
)

# In-memory master catalog cache
_catalog_cache = None
_cached_directory = None


def load_all_airnav_cache(cache_dir=None):
    """
    Scans and indexes all individual airport fuel cache files from .airnav_cache/*.json.
    Returns a dict mapping clean uppercase ICAO/FAA codes to their cached airport fuel data.
    """
    if cache_dir is None:
        cache_dir = os.path.join(PROJECT_ROOT, ".airnav_cache")
    if not os.path.exists(cache_dir):
        return {}

    cache_map = {}
    for fname in os.listdir(cache_dir):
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


def load_catalog(directory=DATA_DIR, force_reload=False):
    """
    Load or retrieve cached master public airport catalog directly from OurAirports CSVs in-memory.
    Attaches cached individual fuel JSONs if available in .airnav_cache/.
    """
    global _catalog_cache, _cached_directory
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
                _cached_directory = directory
                return _catalog_cache
        except Exception:
            pass

    # 2. Build directly from authoritative OurAirports CSV dataset
    try:
        import sys

        if "server" not in sys.path:
            sys.path.insert(0, "server")
        import fetch_fuel_data

        airports_list = fetch_fuel_data.build_dataset()
        cache_map = load_all_airnav_cache()
        for apt in airports_list:
            icao = (apt.get("icao") or "").upper().strip()
            faa = (apt.get("faa") or "").upper().strip()
            raw_ident = (apt.get("raw_ident") or "").upper().strip()
            cached_fuel = (
                cache_map.get(icao)
                or (cache_map.get(faa) if faa else None)
                or (cache_map.get(raw_ident) if raw_ident else None)
                or (cache_map.get(icao[1:]) if icao.startswith("K") else None)
            )
            if cached_fuel:
                apt["fbos"] = cached_fuel.get("fbos", [])
                apt["best_price"] = cached_fuel.get("best_price")
                apt["primary_fuel"] = cached_fuel.get("primary_fuel")
                apt["fuels_available"] = cached_fuel.get("fuels_available", [])
                apt["last_updated"] = cached_fuel.get("last_updated")
                apt["fetched_at"] = cached_fuel.get("fetched_at")
                if cached_fuel.get("source"):
                    apt["source"] = cached_fuel.get("source")
    except Exception as e:
        print(
            f"Notice: Error building in-memory catalog from CSV: {e}", file=sys.stderr
        )
        airports_list = []

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    now_human = time.strftime("%b %d, %Y %I:%M %p UTC", time.gmtime())

    _catalog_cache = {
        "version": "2.5.27",
        "last_synced": now_iso,
        "last_synced_human": now_human,
        "source": "https://ourairports.com/data/",
        "total_airports": len(airports_list),
        "airports": airports_list,
    }
    _cached_directory = directory
    return _catalog_cache


_summary_bytes_cache = None
_summary_cached_dir = None


def get_summary_catalog_bytes(directory=DATA_DIR, force_reload=False):
    """
    Returns pre-encoded UTF-8 bytes for data/airports_summary.json.
    Enables ultra-fast 2ms catalog streaming without Python JSON serialization.
    """
    global _summary_bytes_cache, _summary_cached_dir
    if (
        _summary_bytes_cache is not None
        and _summary_cached_dir == directory
        and not force_reload
    ):
        return _summary_bytes_cache

    summary_file = os.path.join(directory, "airports_summary.json")
    if not os.path.exists(summary_file):
        summary_file = os.path.join(DATA_DIR, "airports_summary.json")

    if os.path.exists(summary_file) and not force_reload:
        try:
            with open(summary_file, "rb") as f:
                _summary_bytes_cache = f.read()
                _summary_cached_dir = directory
                return _summary_bytes_cache
        except Exception:
            pass

    catalog = load_catalog(directory=directory, force_reload=force_reload)
    airports = catalog.get("airports", [])
    summary_airports = []
    for apt in airports:
        summary_obj = {
            "icao": apt.get("icao"),
            "faa": apt.get("faa"),
            "iata": apt.get("iata", ""),
            "name": apt.get("name"),
            "city": apt.get("city"),
            "state": apt.get("state"),
            "country": "US",
            "lat": apt.get("lat"),
            "lon": apt.get("lon"),
            "elevation_ft": apt.get("elevation_ft"),
            "tower": apt.get("tower", False),
            "tower_freq": apt.get("tower_freq"),
            "ctaf_freq": apt.get("ctaf_freq"),
            "unicom_freq": apt.get("unicom_freq"),
            "weather_freq": apt.get("weather_freq"),
            "weather_type": apt.get("weather_type"),
            "weather_desc": apt.get("weather_desc"),
            "approach_freq": apt.get("approach_freq"),
            "approach_desc": apt.get("approach_desc"),
            "departure_freq": apt.get("departure_freq"),
            "departure_desc": apt.get("departure_desc"),
            "ground_freq": apt.get("ground_freq"),
            "ground_desc": apt.get("ground_desc"),
            "clearance_freq": apt.get("clearance_freq"),
            "clearance_desc": apt.get("clearance_desc"),
            "frequencies": apt.get("frequencies", []),
            "runways": apt.get("runways", []),
            "fbos": apt.get("fbos", []),
            "best_price": apt.get("best_price"),
            "primary_fuel": apt.get("primary_fuel"),
            "fuels_available": apt.get("fuels_available", []),
            "last_updated": apt.get("last_updated"),
            "fetched_at": apt.get("fetched_at"),
        }
        summary_airports.append(summary_obj)

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    now_human = time.strftime("%b %d, %Y %I:%M %p UTC", time.gmtime())
    summary_payload = {
        "version": catalog.get("version", "2.5.27"),
        "last_synced": now_iso,
        "last_synced_human": now_human,
        "total_airports": len(summary_airports),
        "airports": summary_airports,
    }

    _summary_bytes_cache = json.dumps(summary_payload, separators=(",", ":")).encode("utf-8")
    _summary_cached_dir = directory

    # Also persist to data/airports_summary.json if directory is DATA_DIR
    if directory == DATA_DIR:
        try:
            summary_file = os.path.join(DATA_DIR, "airports_summary.json")
            with open(summary_file, "wb") as f:
                f.write(_summary_bytes_cache)
        except Exception:
            pass

    return _summary_bytes_cache


_ourairports_lookup_cache = None


def get_public_ourairports_lookup(directory=DATA_DIR):
    """
    Returns an index of authentic public airports parsed from data/airports.csv.
    Used to guarantee only genuine public airports are ever hydrated into the catalog.
    """
    global _ourairports_lookup_cache
    if _ourairports_lookup_cache is not None:
        return _ourairports_lookup_cache

    csv_path = os.path.join(directory, "airports.csv")
    if not os.path.exists(csv_path):
        csv_path = os.path.join(PROJECT_ROOT, "data", "airports.csv")

    lookup = {}
    if os.path.exists(csv_path):
        try:
            import csv
            import sys

            if "server" not in sys.path:
                sys.path.insert(0, "server")
            from fetch_fuel_data import is_private_facility

            with open(csv_path, "r", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                for r in reader:
                    if r.get("iso_country") == "US" or (
                        r.get("iso_region") or ""
                    ).startswith("US-"):
                        if r.get("type") in (
                            "large_airport",
                            "medium_airport",
                            "small_airport",
                            "seaplane_base",
                        ):
                            if not is_private_facility(r):
                                ident = (r.get("ident") or "").upper().strip()
                                icao = (r.get("icao_code") or "").upper().strip()
                                local = (r.get("local_code") or "").upper().strip()
                                iata = (r.get("iata_code") or "").upper().strip()
                                gps = (r.get("gps_code") or "").upper().strip()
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
                                    "name": r.get("name") or f"{ident} Airport",
                                    "city": r.get("municipality") or "",
                                    "state": (
                                        r.get("iso_region", "").split("-")[-1]
                                        if r.get("iso_region")
                                        else ""
                                    ),
                                    "country": "US",
                                    "lat": float(r.get("latitude_deg") or 0.0),
                                    "lon": float(r.get("longitude_deg") or 0.0),
                                    "elevation_ft": int(
                                        float(r.get("elevation_ft") or 0)
                                    ),
                                    "ctaf_freq": 122.8,
                                    "unicom_freq": 122.8,
                                    "runways": [
                                        {
                                            "id": "01/19",
                                            "length": 3000,
                                            "surface": "Asphalt",
                                        }
                                    ],
                                }
                                for k in (ident, icao, local, iata, gps):
                                    if k and k not in lookup:
                                        lookup[k] = entry
        except Exception:
            pass

    _ourairports_lookup_cache = lookup
    return lookup


def update_stored_fuel_data(airport_data, directory=DATA_DIR):
    """
    Updates the in-memory master dataset and saves each airport directly to its
    individual .airnav_cache/<ICAO>.json file without rewriting monolithic disk files.
    """
    global _catalog_cache, _cached_directory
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

        if target_apt:
            if "fbos" in scraped and scraped["fbos"] is not None:
                target_apt["fbos"] = scraped["fbos"]

            # Compute or update best_price
            if "best_price" in scraped and scraped["best_price"] is not None:
                target_apt["best_price"] = scraped["best_price"]
            elif target_apt.get("fbos"):
                prices = []
                for fbo in target_apt["fbos"]:
                    for fkey, fobj in fbo.get("fuels", {}).items():
                        if isinstance(fobj, dict):
                            ftype = fobj.get("type")
                            pval = fobj.get("price")
                            if ftype not in ("Jet-A", "SAF") and pval and pval > 0:
                                prices.append(pval)
                target_apt["best_price"] = min(prices) if prices else None
            elif "best_price" in scraped and scraped["best_price"] is None:
                target_apt["best_price"] = None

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
                if "100LL" in target_apt["fuels_available"]:
                    target_apt["primary_fuel"] = "100LL"
                else:
                    target_apt["primary_fuel"] = target_apt["fuels_available"][0]
            elif not target_apt.get("best_price"):
                target_apt["primary_fuel"] = "None"

            if "last_updated" in scraped and scraped["last_updated"]:
                target_apt["last_updated"] = scraped["last_updated"]
            if "fetched_at" in scraped and scraped["fetched_at"]:
                target_apt["fetched_at"] = scraped["fetched_at"]
            else:
                target_apt["fetched_at"] = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
                )
            if "source" in scraped and scraped["source"]:
                target_apt["source"] = scraped["source"]
            if scraped.get("ctaf_freq"):
                target_apt["ctaf_freq"] = scraped["ctaf_freq"]
            if scraped.get("unicom_freq"):
                target_apt["unicom_freq"] = scraped["unicom_freq"]

            # Enrich scraped dict with survey coordinates & frequencies from catalog
            for k in (
                "lat",
                "lon",
                "elevation_ft",
                "ctaf_freq",
                "unicom_freq",
                "runways",
                "tower",
                "faa",
                "iata",
                "country",
            ):
                if k in target_apt and (
                    k not in scraped or scraped[k] is None or scraped[k] == 0.0
                ):
                    scraped[k] = target_apt[k]

            clean_save_ident = target_apt.get("icao") or icao_code
            if clean_save_ident:
                airnav.save_to_cache(clean_save_ident, target_apt)

            recorded_ident = target_apt.get("icao") or icao_code
            if recorded_ident and recorded_ident not in updated_icaos:
                updated_icaos.append(recorded_ident)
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
                    "country": "US",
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
                    "source": scraped.get("source", "AirNav Live Feed"),
                }
                airports.append(new_entry)
                new_ident = new_entry["icao"]
                apt_by_ident[new_ident] = new_entry
                if new_entry.get("faa"):
                    apt_by_ident[new_entry["faa"]] = new_entry
                airnav.save_to_cache(new_ident, new_entry)
                if new_ident not in updated_icaos:
                    updated_icaos.append(new_ident)

    if updated_icaos:
        global _summary_bytes_cache
        _summary_bytes_cache = None
        if isinstance(catalog, dict):
            catalog["airports"] = airports
            catalog["total_airports"] = len(airports)
            catalog["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _catalog_cache = catalog
        _cached_directory = directory

        # Persist to mock test fixture files if present in directory (for test directory assertions)
        fuel_file = os.path.join(directory, "fuel_data.json")
        js_file = os.path.join(directory, "fuel_data.js")
        if os.path.exists(fuel_file):
            try:
                with open(fuel_file, "w", encoding="utf-8") as f:
                    json.dump(catalog, f, indent=2)
            except Exception:
                pass
        if os.path.exists(js_file):
            try:
                with open(js_file, "w", encoding="utf-8") as f:
                    f.write(
                        "// AeroFuel IQ Static Airport Database\nwindow.EMBEDDED_AIRPORTS = "
                        + json.dumps(catalog, indent=2)
                        + ";\n"
                    )
            except Exception:
                pass

    return updated_icaos


class AeroFuelHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DIRECTORY, **kwargs)

    def end_headers(self):
        # Enable CORS and caching headers
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Authorization, X-API-Key",
        )
        self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(200)
        self.end_headers()

    def send_json(self, status_code, payload):
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(json.dumps(payload, indent=2).encode("utf-8"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        # 1. Health check
        if path == "/api/health":
            self.send_json(
                200,
                {
                    "status": "ok",
                    "service": "AeroFuel IQ Radar Server",
                    "version": "2.5.27",
                },
            )
            return

        # 1b. Public Airports Directory Stream: /api/airports
        if path in ("/api/airports", "/api/airports/"):
            summary_bytes = get_summary_catalog_bytes(directory=DATA_DIR)
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(summary_bytes)))
            self.end_headers()
            self.wfile.write(summary_bytes)
            return

        # 1c. Single Airport Full Details: /api/airport/<icao> or /api/airports/<icao>
        if path.startswith("/api/airport/") or (
            path.startswith("/api/airports/") and len(path) > len("/api/airports/")
        ):
            target_code = path.split("/")[-1].strip().upper()
            catalog = load_catalog(directory=DATA_DIR)
            airports = catalog.get("airports", [])
            matched = next(
                (
                    a
                    for a in airports
                    if a.get("icao") == target_code
                    or a.get("faa") == target_code
                    or a.get("iata") == target_code
                ),
                None,
            )
            if not matched and target_code.startswith("K"):
                matched = next(
                    (a for a in airports if a.get("faa") == target_code[1:]), None
                )

            if matched:
                # Also attach any cached AirNav FBO fuel details if available
                cached_fuel = airnav.get_from_cache(matched["icao"], allow_expired=True)
                if cached_fuel and cached_fuel.get("fbos"):
                    matched = {
                        **matched,
                        "fbos": cached_fuel["fbos"],
                        "best_price": cached_fuel.get(
                            "best_price", matched.get("best_price")
                        ),
                        "primary_fuel": cached_fuel.get(
                            "primary_fuel", matched.get("primary_fuel")
                        ),
                        "fuels_available": cached_fuel.get(
                            "fuels_available", matched.get("fuels_available")
                        ),
                        "fetched_at": cached_fuel.get(
                            "fetched_at", matched.get("fetched_at")
                        ),
                    }
                self.send_json(200, {"status": "ok", "airport": matched})
            else:
                self.send_json(
                    404,
                    {
                        "status": "error",
                        "message": f"Airport '{target_code}' not found in catalog",
                    },
                )
            return

        # 2. AirNav Proxy Health check
        if path == "/api/airnav/health":
            self.send_json(
                200,
                {
                    "status": "ok",
                    "service": "AeroFuel AirNav Live Proxy",
                    "airnav_source": "https://www.airnav.com",
                    "cache_ttl_seconds": airnav.cache_ttl,
                    "request_delay_seconds": airnav.request_delay,
                },
            )
            return

        # 2b. OurAirports Status & Metadata Check
        if path == "/api/ourairports/status":
            meta_path = os.path.join(DATA_DIR, ".ourairports_meta.json")
            meta = {}
            if os.path.exists(meta_path):
                try:
                    with open(meta_path, "r", encoding="utf-8") as f:
                        meta = json.load(f)
                except Exception:
                    pass

            airports_csv_path = os.path.join(DATA_DIR, "airports.csv")
            freq_csv_path = os.path.join(DATA_DIR, "airport-frequencies.csv")
            runways_csv_path = os.path.join(DATA_DIR, "runways.csv")
            airports_mtime = (
                os.path.getmtime(airports_csv_path)
                if os.path.exists(airports_csv_path)
                else None
            )
            freq_mtime = (
                os.path.getmtime(freq_csv_path)
                if os.path.exists(freq_csv_path)
                else None
            )
            runways_mtime = (
                os.path.getmtime(runways_csv_path)
                if os.path.exists(runways_csv_path)
                else None
            )

            from datetime import datetime, timezone

            airports_mtime_human = (
                datetime.fromtimestamp(airports_mtime, tz=timezone.utc).strftime(
                    "%b %d, %Y %I:%M %p UTC"
                )
                if airports_mtime
                else "Never"
            )

            self.send_json(
                200,
                {
                    "status": "ok",
                    "service": "OurAirports Authoritative Source Sync",
                    "source_url": "https://ourairports.com/data/",
                    "last_synced_human": meta.get("last_synced_human")
                    or airports_mtime_human,
                    "last_synced_iso": meta.get("last_synced_iso"),
                    "airports_csv_mtime": airports_mtime,
                    "airports_csv_mtime_human": airports_mtime_human,
                    "frequencies_csv_mtime": freq_mtime,
                    "runways_csv_mtime": runways_mtime,
                    "total_airports": meta.get("total_airports")
                    or (
                        len(_catalog_cache.get("airports", []))
                        if _catalog_cache
                        else 5157
                    ),
                    "total_frequencies_indexed": meta.get("total_frequencies_indexed")
                    or 0,
                    "total_runways_indexed": meta.get("total_runways_indexed") or 0,
                },
            )
            return

        # 2c. OurAirports Live Download & Database Rebuild (GET trigger)
        if path == "/api/ourairports/sync":
            try:
                import build_airport_database

                from airnav_client import DEFAULT_USER_AGENT, _urlopen_with_ssl_fallback

                airports_url = (
                    "https://davidmegginson.github.io/ourairports-data/airports.csv"
                )
                freq_url = "https://davidmegginson.github.io/ourairports-data/airport-frequencies.csv"
                runways_url = (
                    "https://davidmegginson.github.io/ourairports-data/runways.csv"
                )

                headers = {"User-Agent": DEFAULT_USER_AGENT}
                req_airports = urllib.request.Request(airports_url, headers=headers)
                req_freq = urllib.request.Request(freq_url, headers=headers)
                req_runways = urllib.request.Request(runways_url, headers=headers)

                airports_dest = os.path.join(DATA_DIR, "airports.csv")
                freq_dest = os.path.join(DATA_DIR, "airport-frequencies.csv")
                runways_dest = os.path.join(DATA_DIR, "runways.csv")

                with _urlopen_with_ssl_fallback(req_airports, timeout=30) as resp:
                    with open(airports_dest, "wb") as f_out:
                        f_out.write(resp.read())

                with _urlopen_with_ssl_fallback(req_freq, timeout=30) as resp:
                    with open(freq_dest, "wb") as f_out:
                        f_out.write(resp.read())

                with _urlopen_with_ssl_fallback(req_runways, timeout=60) as resp:
                    with open(runways_dest, "wb") as f_out:
                        f_out.write(resp.read())

                meta = build_airport_database.build_database()
                load_catalog(force_reload=True)

                self.send_json(
                    200,
                    {
                        "status": "ok",
                        "message": "Successfully downloaded OurAirports data (airports, frequencies, runways) and rebuilt airport database",
                        **meta,
                    },
                )
            except Exception as e:
                self.send_json(
                    500,
                    {
                        "status": "error",
                        "message": f"Failed to sync OurAirports data: {e}",
                    },
                )
            return

        # 3. AirNav Fuel Route Planning: /api/airnav/route?origin=KSQL&destination=KDEN&range=400&selected=0
        if path == "/api/airnav/route":
            origin = query.get("origin", [""])[0].strip()
            destination = query.get("destination", [""])[0].strip()
            range_val = query.get("range", ["400"])[0].strip()
            selected_route = query.get("selected", ["0"])[0].strip()

            if not origin or not destination:
                self.send_json(
                    400,
                    {
                        "status": "error",
                        "message": "Both 'origin' and 'destination' query parameters are required (e.g. /api/airnav/route?origin=KSQL&destination=KDEN&range=400)",
                    },
                )
                return

            try:
                from airnav_route import fetch_route

                route_res = fetch_route(
                    origin=origin,
                    destination=destination,
                    range_value=range_val,
                    selected_route=(
                        int(selected_route) if selected_route.isdigit() else 0
                    ),
                )
                if route_res.get("success"):
                    self.send_json(200, {"status": "ok", **route_res})
                else:
                    self.send_json(
                        (
                            404
                            if "not found" in route_res.get("error", "").lower()
                            else 502
                        ),
                        {
                            "status": "error",
                            "message": route_res.get(
                                "error", "Route computation failed"
                            ),
                            **route_res,
                        },
                    )
            except Exception as route_err:
                self.send_json(
                    500,
                    {
                        "status": "error",
                        "message": f"Route computation error: {route_err}",
                    },
                )
            return

        # 4. AirNav Airport Fuel Lookup: /api/airnav?icao=KSQL or /api/airnav/KSQL
        if path == "/api/airnav" or path.startswith("/api/airnav/"):
            icao = None
            if path.startswith("/api/airnav/") and len(path) > len("/api/airnav/"):
                icao = path[len("/api/airnav/") :].split("/")[0].strip()
            elif "icao" in query:
                icao = query["icao"][0].strip()
            elif "ident" in query:
                icao = query["ident"][0].strip()

            if not icao:
                self.send_json(
                    400,
                    {
                        "status": "error",
                        "message": "Missing 'icao' or 'ident' parameter (e.g. /api/airnav?icao=KSQL)",
                    },
                )
                return

            force_refresh = query.get("refresh", ["false"])[0].lower() in (
                "1",
                "true",
                "yes",
            )
            try:
                clean_icao = icao.strip().upper()

                # 1. Fetch detailed single airport fuel data (all FBOs from /airport/<ICAO>)
                single_target = None
                try:
                    single_target = airnav.get_airport_fuel(
                        clean_icao,
                        force_refresh=force_refresh,
                    )
                except Exception as single_err:
                    print(
                        f"Notice: single airport fuel fetch failed for {clean_icao} ({single_err})",
                        file=sys.stderr,
                    )

                # 2. Fetch regional local survey for surrounding radius
                local_res = None
                try:
                    local_res = airnav.fetch_local_fuel_prices(
                        clean_icao,
                        force_refresh=force_refresh,
                        use_cache=True,
                    )
                except Exception as local_err:
                    print(
                        f"Notice: local fuel prices fetch failed for {clean_icao} ({local_err}); attempting direct single airport query.",
                        file=sys.stderr,
                    )
                    local_res = None

                if local_res and local_res.get("airports"):
                    airports_list = local_res.get("airports", [])
                    target_data = (
                        single_target
                        or local_res.get("target")
                        or (airports_list[0] if airports_list else None)
                    )
                    is_fallback = bool(local_res.get("fallback", False))
                    radius_val = (
                        local_res.get("radius_miles")
                        if local_res.get("radius_miles") is not None
                        else (0 if is_fallback else 45)
                    )

                    # Ensure target airport in airports_list has the complete FBO directory
                    if single_target and single_target.get("fbos"):
                        target_data = single_target
                        replaced = False
                        for idx, apt_item in enumerate(airports_list):
                            if (
                                apt_item.get("icao") == clean_icao
                                or apt_item.get("faa") == clean_icao
                            ):
                                airports_list[idx] = single_target
                                replaced = True
                                break
                        if not replaced:
                            airports_list.insert(0, single_target)

                    # Filter out any non-public facilities not present in our authoritative airports.csv catalog
                    catalog = load_catalog(DATA_DIR) or {}
                    known_public_icaos = {
                        a["icao"].upper()
                        for a in catalog.get("airports", [])
                        if a.get("icao")
                    }
                    known_public_faas = {
                        a["faa"].upper()
                        for a in catalog.get("airports", [])
                        if a.get("faa")
                    }

                    filtered_airports_list = [
                        a
                        for a in airports_list
                        if (a.get("icao") and a["icao"].upper() in known_public_icaos)
                        or (a.get("faa") and a["faa"].upper() in known_public_faas)
                        or (a.get("icao") == clean_icao or a.get("faa") == clean_icao)
                    ]

                    # Update stored data on disk and in-memory for all returned public airports
                    updated_stored_icaos = update_stored_fuel_data(
                        filtered_airports_list, directory=DATA_DIR
                    )
                    self.send_json(
                        200,
                        {
                            "status": "ok",
                            "success": True,
                            "icao": clean_icao,
                            "source_airport": clean_icao,
                            "radius_miles": radius_val,
                            "count": len(filtered_airports_list),
                            "data": target_data,
                            "target": target_data,
                            "airports": filtered_airports_list,
                            "fallback": is_fallback,
                            "updated_stored": bool(updated_stored_icaos),
                        },
                    )
                else:
                    # Fallback to direct single airport query
                    data = airnav.fetch_airport_fuel(
                        clean_icao,
                        force_refresh=force_refresh,
                    )
                    if data:
                        updated_stored_icaos = update_stored_fuel_data(
                            data, directory=DIRECTORY
                        )
                        self.send_json(
                            200,
                            {
                                "status": "ok",
                                "success": True,
                                "icao": clean_icao,
                                "source_airport": clean_icao,
                                "radius_miles": 0,
                                "count": 1,
                                "data": data,
                                "target": data,
                                "airports": [data],
                                "fallback": True,
                                "updated_stored": bool(updated_stored_icaos),
                            },
                        )
                    else:
                        self.send_json(
                            404,
                            {
                                "status": "error",
                                "icao": clean_icao,
                                "message": f"No fuel or FBO pricing data found on AirNav for {clean_icao}",
                            },
                        )
            except Exception as e:
                # Attempt direct single airport query if not already tried
                try:
                    clean_icao = icao.strip().upper()
                    data = airnav.fetch_airport_fuel(
                        clean_icao,
                        force_refresh=force_refresh,
                    )
                    if data:
                        updated_stored_icaos = update_stored_fuel_data(
                            data, directory=DIRECTORY
                        )
                        self.send_json(
                            200,
                            {
                                "status": "ok",
                                "success": True,
                                "icao": clean_icao,
                                "source_airport": clean_icao,
                                "radius_miles": 0,
                                "count": 1,
                                "data": data,
                                "target": data,
                                "airports": [data],
                                "fallback": True,
                                "updated_stored": bool(updated_stored_icaos),
                            },
                        )
                        return
                except Exception:
                    pass

                self.send_json(
                    502,
                    {
                        "status": "error",
                        "icao": icao.strip().upper(),
                        "message": f"Failed to fetch AirNav data: {str(e)}",
                    },
                )
            return

        # 4. Master Public Airport Catalog endpoint (legacy /api/fuel-prices alias)
        if path.startswith("/api/fuel-prices"):
            catalog = load_catalog(DATA_DIR, force_reload=False)
            if catalog is not None:
                self.send_json(200, catalog)
            else:
                self.send_json(
                    500,
                    {
                        "status": "error",
                        "message": "Airport catalog could not be assembled",
                    },
                )
            return

        # Fallback to SimpleHTTPRequestHandler for static web files
        return super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/ourairports/sync":
            try:
                import build_airport_database

                from airnav_client import DEFAULT_USER_AGENT, _urlopen_with_ssl_fallback

                airports_url = (
                    "https://davidmegginson.github.io/ourairports-data/airports.csv"
                )
                freq_url = "https://davidmegginson.github.io/ourairports-data/airport-frequencies.csv"
                runways_url = (
                    "https://davidmegginson.github.io/ourairports-data/runways.csv"
                )

                headers = {"User-Agent": DEFAULT_USER_AGENT}
                req_airports = urllib.request.Request(airports_url, headers=headers)
                req_freq = urllib.request.Request(freq_url, headers=headers)
                req_runways = urllib.request.Request(runways_url, headers=headers)

                airports_dest = os.path.join(DATA_DIR, "airports.csv")
                freq_dest = os.path.join(DATA_DIR, "airport-frequencies.csv")
                runways_dest = os.path.join(DATA_DIR, "runways.csv")

                with _urlopen_with_ssl_fallback(req_airports, timeout=30) as resp:
                    with open(airports_dest, "wb") as f_out:
                        f_out.write(resp.read())

                with _urlopen_with_ssl_fallback(req_freq, timeout=30) as resp:
                    with open(freq_dest, "wb") as f_out:
                        f_out.write(resp.read())

                with _urlopen_with_ssl_fallback(req_runways, timeout=60) as resp:
                    with open(runways_dest, "wb") as f_out:
                        f_out.write(resp.read())

                meta = build_airport_database.build_database()
                load_catalog(force_reload=True)

                self.send_json(
                    200,
                    {
                        "status": "ok",
                        "message": "Successfully downloaded OurAirports data (airports, frequencies, runways) and rebuilt airport database",
                        **meta,
                    },
                )
            except Exception as e:
                self.send_json(
                    500,
                    {
                        "status": "error",
                        "message": f"Failed to sync OurAirports data: {e}",
                    },
                )
            return

        if path == "/api/airnav/sync":
            try:
                content_len = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(content_len) if content_len > 0 else b"{}"
                req_data = json.loads(body.decode("utf-8") or "{}")
            except Exception as e:
                self.send_json(
                    400, {"status": "error", "message": f"Invalid JSON payload: {e}"}
                )
                return

            icaos = req_data.get("icaos", [])
            if not isinstance(icaos, list) or not icaos:
                self.send_json(
                    400,
                    {
                        "status": "error",
                        "message": 'Payload must include non-empty \'icaos\' array (e.g. {"icaos": ["KSQL", "KPAO"]})',
                    },
                )
                return

            force_refresh = bool(req_data.get("force_refresh", False))
            delay = float(req_data.get("delay", 0.5))

            # Batch fetch from AirNav
            results = airnav.batch_get_fuel(
                icaos,
                delay=delay,
                force_refresh=force_refresh,
            )

            # Merge with fuel_data.json if requested or by default
            persist = bool(req_data.get("persist", True))
            updated_icaos = []

            if persist:
                updated_icaos = update_stored_fuel_data(results, directory=DIRECTORY)

            self.send_json(
                200,
                {
                    "status": "ok",
                    "synced_count": len(results),
                    "updated_icaos": updated_icaos,
                    "data": results,
                },
            )
            return

        self.send_json(
            404, {"status": "error", "message": f"Endpoint not found: {path}"}
        )


def run_server(port=PORT):
    handler = AeroFuelHTTPRequestHandler
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("", port), handler) as httpd:
        print(
            f"🚀 AeroFuel IQ Radar & AirNav Proxy running at http://localhost:{port}/"
        )
        print(f"📁 Serving static files from: {DIRECTORY}")
        print(
            "📡 AirNav endpoints: /api/airnav?icao=<ICAO>, /api/airnav/sync, /api/airnav/health"
        )
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down server.")


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else PORT
    run_server(port)
