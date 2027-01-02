"""Offline test suite for Phase F3 (v4.11.0):
- NA + Alaska high-latitude TerrainGrid AFDEM001 round-trip & Canadian mountain pass routing
- Canadian Class F Airspace OpenAir parser (DP/DC/DB, CYR/CYD/CYA) & SUAIndex merging
- Official CBSA + US CBP + eCFR Customs AOE parsers, lookup helpers & core.py integration
- Cross-border route customs_status, CANPASS handling, suggested_aoe_stops, & require_customs_aoe enforcement
- Admin FBO Console & Admin Insights v4.11.0 version display
"""

from __future__ import annotations

import array
import json
import os
from typing import Any, Dict, List

import pytest

from aerofuel.ca_airspace import (
    CA_SUA_FILENAME,
    parse_openair_class_f,
    sync_canada_airspace,
)
from aerofuel.customs_aoe import (
    CBP_FACT_SHEETS_URL,
    CBSA_TRC_PHONE,
    CUSTOMS_AOE_FILENAME,
    compact_customs_badge,
    get_customs_aoe,
    is_valid_border_aoe,
    load_customs_aoe_map,
    parse_cbp_ga_airports_html,
    parse_cbsa_offices_json,
    parse_ecfr_122_section_xml,
    sync_customs_aoe,
)
from aerofuel.faa_sua import (
    SUA_FILENAME,
    SUAIndex,
    clear_sua_cache,
    load_sua_index,
    route_leg_around_suas,
)
from aerofuel.local_router import (
    clear_route_plan_cache,
    compute_local_route,
    plan_optimal_fuel_route,
)
from aerofuel.terrain import (
    NA_TERRAIN_GRID_FILE,
    TERRAIN_FILENAME,
    TerrainGrid,
    clear_terrain_cache,
    load_terrain_grid,
    route_leg_around_terrain_and_suas,
    save_terrain_grid,
)


def _make_airport(
    icao: str,
    lat: float,
    lon: float,
    *,
    country: str = "US",
    price: float | None = 6.25,
    name: str | None = None,
    customs_aoe: Dict[str, Any] | None = None,
    runway_ft: int = 5000,
) -> Dict[str, Any]:
    apt: Dict[str, Any] = {
        "icao": icao,
        "faa": icao[1:] if (country == "US" and icao.startswith("K") and len(icao) == 4) else icao,
        "name": name or f"{icao} Airport",
        "city": "Test City",
        "state": "BC" if country == "CA" else "WA",
        "country": country,
        "lat": lat,
        "lon": lon,
        "facility_type": "public",
        "runways": [{"length": runway_ft, "surface": "Asphalt", "lighted": True}],
        "fbos": [],
        "best_price": None,
        "primary_fuel": None,
        "fuels_available": [],
        "no_fuel_reported": False,
        "faa_reports_fuel": price is not None,
    }
    if price is not None:
        apt["fbos"] = [
            {
                "name": f"{icao} Aviation",
                "quote_date": "2026-12-20",
                "fuels": {
                    "100LL_SS": {
                        "type": "100LL",
                        "service": "Self-Serve",
                        "price": price,
                        "label": "100LL (Self-Serve)",
                    }
                },
            }
        ]
        apt["best_price"] = price
        apt["primary_fuel"] = "100LL"
        apt["fuels_available"] = ["100LL"]
        apt["last_updated"] = "Today"
    if customs_aoe is not None:
        apt["customs_aoe"] = customs_aoe
    return apt


# ============================================================================
# 1. NA + Alaska High-Latitude TerrainGrid & Canadian Mountain Pass Routing
# ============================================================================

class TestNorthAmericaTerrainGrid:
    def test_na_afdem001_roundtrip_high_latitude_and_fallback(self, tmp_path):
        clear_terrain_cache()

        # Small synthetic grid covering 50..72°N, -172..-110°E (Alaska + Yukon + BC/AB Rockies)
        rows, cols = 44, 124  # 0.5 deg cells
        min_lat, max_lat = 50.0, 72.0
        min_lon, max_lon = -172.0, -110.0
        data = array.array("H", [1200] * (rows * cols))

        def _set_cell(lat: float, lon: float, elev_ft: int) -> None:
            r = int((lat - min_lat) / ((max_lat - min_lat) / rows))
            c = int((lon - min_lon) / ((max_lon - min_lon) / cols))
            data[r * cols + c] = elev_ft

        # Stamp Alaska high-latitude peaks (60°N & 70°N, -150°W) and Canadian Rockies
        _set_cell(60.25, -150.25, 9800)
        _set_cell(70.25, -150.25, 4200)
        _set_cell(63.25, -151.25, 20310)  # Denali area

        na_grid = TerrainGrid(rows, cols, min_lat, max_lat, min_lon, max_lon, data)
        na_path = tmp_path / NA_TERRAIN_GRID_FILE
        us_path = tmp_path / TERRAIN_FILENAME

        # Save fallback CONUS grid first, verify fallback loads when NA grid is absent
        us_data = array.array("H", [500] * (10 * 10))
        us_grid = TerrainGrid(10, 10, 24.0, 50.0, -125.0, -66.0, us_data)
        save_terrain_grid(us_grid, str(us_path))

        loaded_us = load_terrain_grid(directory=str(tmp_path), force_reload=True)
        assert loaded_us is not None
        assert loaded_us.max_lat == pytest.approx(50.0)
        assert loaded_us.sample_point_ft(60.25, -150.25) is None

        # Now write NA+AK grid -> load_terrain_grid must prefer na_terrain_grid.bin.gz
        written_bytes = save_terrain_grid(na_grid, str(na_path))
        assert written_bytes > 32
        loaded_na = load_terrain_grid(directory=str(tmp_path), force_reload=True)
        assert loaded_na is not None
        assert loaded_na.max_lat == pytest.approx(72.0)
        assert loaded_na.min_lon == pytest.approx(-172.0)
        assert loaded_na.sample_point_ft(60.25, -150.25) == 9800
        assert loaded_na.sample_point_ft(70.25, -150.25) == 4200
        assert loaded_na.sample_point_ft(63.25, -151.25) == 20310

    def test_canadian_rockies_high_latitude_pass_routing(self):
        # Synthetic high-latitude Canadian ridge at lon=-117°W, lat=51..54°N (14,000 ft wall)
        # with a clean 3,500 ft valley pass around lat=51.4°N
        rows, cols = 120, 180  # 30 cells/deg over lat 50..54, lon -120..-114
        min_lat, max_lat = 50.0, 54.0
        min_lon, max_lon = -120.0, -114.0
        data = array.array("H", [3000] * (rows * cols))

        lat_step = (max_lat - min_lat) / rows
        lon_step = (max_lon - min_lon) / cols
        for r in range(rows):
            lat = min_lat + (r + 0.5) * lat_step
            for c in range(cols):
                lon = min_lon + (c + 0.5) * lon_step
                if -117.35 <= lon <= -116.65:
                    # Leave a pass open between 51.15°N and 51.55°N
                    if not (51.15 <= lat <= 51.55):
                        data[r * cols + c] = 14000

        grid = TerrainGrid(rows, cols, min_lat, max_lat, min_lon, max_lon, data)
        # Fly west-to-east across the ridge at 52.3°N with 10,000 ft ceiling (max terrain 9,000 ft)
        res = route_leg_around_terrain_and_suas(
            52.3,
            -119.0,
            52.3,
            -115.0,
            terrain_grid=grid,
            max_allowed_terrain_ft=9000,
            suas=[],
            terrain_buffer_ft=1000,
        )
        assert res["terrain_rerouted"] is True
        assert res["terrain_impassable"] is False
        assert res["max_terrain_ft"] is not None and res["max_terrain_ft"] <= 9000
        assert res["direct_max_terrain_ft"] == 14000
        assert len(res["dogleg_waypoints"]) >= 1
        # Verify the routed path dips south through the valley pass
        assert any(pt[0] < 51.7 for pt in res["path_coords"])


# ============================================================================
# 2. Canadian Class F Airspace Parser & Merged SUAIndex
# ============================================================================

class TestCanadianClassFAirspaceAndSUAIndex:
    def test_parse_openair_class_f_dp_dc_db_and_altitudes(self):
        sample_openair = """
* Sample NAV CANADA DAH OpenAir snippet
AC C
AN CYYJ CONTROL ZONE (BC)
AL SFC
AH 2500MSL
V X=48:38:49 N 123:25:33 W
DC 5

AC F
AN CYR514 WHISTLER RESTRICTED (BC)
AL SFC
AH FL180
DP 50:00:00 N 123:10:00 W
DP 50:20:00 N 123:10:00 W
DP 50:20:00 N 122:40:00 W
DP 50:00:00 N 122:40:00 W

AC F
AN CYD102 SUFFIELD DANGER (AB)
AL 2000MSL
AH 12000MSL
V X=50:20:00 N 111:00:00 W
DC 10

AC F
AN CYA125 PETAWAWA ADVISORY (ON)
AL 1500AGL
AH UNL
V D=+
V X=45:55:00 N 077:18:00 W
DB 46:05:00 N 077:18:00 W, 45:55:00 N 077:03:00 W
DP 45:45:00 N 077:18:00 W
DP 45:55:00 N 077:33:00 W
"""
        parsed = parse_openair_class_f(sample_openair)
        # Class C must be ignored; all 3 Class F blocks (CYR, CYD, CYA) parsed
        assert len(parsed) == 3
        by_type = {item["type_code"]: item for item in parsed}
        assert set(by_type.keys()) == {"CYR", "CYD", "CYA"}

        cyr = by_type["CYR"]
        assert cyr["country"] == "CA"
        assert cyr["state"] == "BC"
        assert cyr["lower_ft"] == 0
        assert cyr["upper_ft"] == 18000
        assert cyr["lower_is_agl"] is False
        assert len(cyr["rings"]) == 1
        assert cyr["rings"][0][0] == cyr["rings"][0][-1]  # closed ring

        cyd = by_type["CYD"]
        assert cyd["country"] == "CA"
        assert cyd["state"] == "AB"
        assert cyd["lower_ft"] == 2000
        assert cyd["upper_ft"] == 12000
        assert len(cyd["rings"][0]) >= 12  # discretized circle ring

        cya = by_type["CYA"]
        assert cya["country"] == "CA"
        assert cya["state"] == "ON"
        assert cya["lower_ft"] == 1500
        assert cya["lower_is_agl"] is True
        assert cya["upper_ft"] == 60000
        assert len(cya["rings"][0]) >= 8  # DB arc discretized into multiple vertices

        # Offline guard check
        skip_res = sync_canada_airspace(allow_network=False)
        assert skip_res["updated"] is False
        assert skip_res["reason"] in ("network_disabled", "pytest_skipped", "already_current")

    def test_sua_index_merges_us_and_ca_and_filters_cyr_cyd_cya(self, tmp_path):
        clear_sua_cache()

        us_payload = {
            "effective_date": "2026-12-01",
            "fetched_at": "2026-12-01T00:00:00Z",
            "count": 2,
            "airspaces": [
                {
                    "name": "R-6701 WHIDBEY",
                    "type_code": "R",
                    "lower_ft": 0,
                    "upper_ft": 10000,
                    "lower_is_agl": False,
                    "bbox": [48.1, -122.9, 48.3, -122.5],
                    "rings": [[[48.1, -122.9], [48.3, -122.9], [48.3, -122.5], [48.1, -122.5], [48.1, -122.9]]],
                },
                {
                    "name": "OLYMPIC MOA",
                    "type_code": "MOA",
                    "lower_ft": 3000,
                    "upper_ft": 17999,
                    "lower_is_agl": False,
                    "bbox": [47.5, -124.5, 48.0, -123.5],
                    "rings": [[[47.5, -124.5], [48.0, -124.5], [48.0, -123.5], [47.5, -123.5], [47.5, -124.5]]],
                },
            ],
        }
        ca_payload = {
            "generated_at": "2026-12-01T00:00:00Z",
            "source": "NAV CANADA DAH",
            "count": 3,
            "airspaces": [
                {
                    "name": "CYR107 NANOOS",
                    "type_code": "CYR",
                    "country": "CA",
                    "state": "BC",
                    "lower_ft": 0,
                    "upper_ft": 12000,
                    "lower_is_agl": False,
                    "bbox": [49.2, -124.1, 49.4, -123.7],
                    "rings": [[[49.2, -124.1], [49.4, -124.1], [49.4, -123.7], [49.2, -123.7], [49.2, -124.1]]],
                },
                {
                    "name": "CYD109 STRAIT",
                    "type_code": "CYD",
                    "country": "CA",
                    "state": "BC",
                    "lower_ft": 0,
                    "upper_ft": 8000,
                    "lower_is_agl": False,
                    "bbox": [49.5, -124.5, 49.7, -124.1],
                    "rings": [[[49.5, -124.5], [49.7, -124.5], [49.7, -124.1], [49.5, -124.1], [49.5, -124.5]]],
                },
                {
                    "name": "CYA126 FRASER",
                    "type_code": "CYA",
                    "country": "CA",
                    "state": "BC",
                    "lower_ft": 1000,
                    "upper_ft": 9000,
                    "lower_is_agl": False,
                    "bbox": [49.0, -122.4, 49.2, -122.0],
                    "rings": [[[49.0, -122.4], [49.2, -122.4], [49.2, -122.0], [49.0, -122.0], [49.0, -122.4]]],
                },
            ],
        }

        (tmp_path / SUA_FILENAME).write_text(json.dumps(us_payload), encoding="utf-8")
        (tmp_path / CA_SUA_FILENAME).write_text(json.dumps(ca_payload), encoding="utf-8")

        idx = load_sua_index(directory=str(tmp_path), force_reload=True)
        assert isinstance(idx, SUAIndex)
        assert idx.us_count == 2
        assert idx.ca_count == 3
        assert len(idx) == 5

        restricted_only = idx.filter_for_flight(avoid_restricted=True, avoid_moa=False, cruise_alt_ft=5500)
        restricted_names = {s["name"] for s in restricted_only}
        assert {"R-6701 WHIDBEY", "CYR107 NANOOS", "CYD109 STRAIT"} == restricted_names

        moa_only = idx.filter_for_flight(avoid_restricted=False, avoid_moa=True, cruise_alt_ft=5500)
        moa_names = {s["name"] for s in moa_only}
        assert {"OLYMPIC MOA", "CYA126 FRASER"} == moa_names

        # Leg crossing CYR107 must reroute and report CA country metadata
        leg_res = route_leg_around_suas(
            49.3,
            -124.6,
            49.3,
            -123.2,
            restricted_only,
        )
        assert leg_res["rerouted"] is True
        assert "CYR107 NANOOS" in leg_res["avoided_names"]
        assert any(
            a["name"] == "CYR107 NANOOS" and a["country"] == "CA"
            for a in leg_res.get("avoided_airspaces", [])
        )


# ============================================================================
# 3. CBSA + US CBP + eCFR Customs AOE Parsers, Helpers & core.py Integration
# ============================================================================

class TestCustomsAOEEngine:
    def test_parse_cbsa_offices_json_slash_split_canpass_and_seaplane(self):
        sample_cbsa = {
            "services": {
                "1": {"code": "AOE", "name": "Airport of Entry"},
                "2": {"code": "AOE/15", "name": "Airport of Entry/15"},
                "3": {"code": "AOE/CAN", "name": "CANPASS Private Aircraft"},
                "4": {"code": "AOE/15/SEAPL", "name": "Seaplane AOE/15"},
                "5": {"code": "NEXUS/AIR", "name": "NEXUS Air"},
                "6": {"code": "AOE/CARGO", "name": "Cargo Only"},
                "7": {"code": "AOE/M", "name": "Military AOE"},
            },
            "offices": [
                {
                    "name": "Victoria International Airport",
                    "code": "CYYJ/CAP5",
                    "province": "BC",
                    "services": ["2", "4", "5"],
                    "hours": "07:00-23:00 daily",
                },
                {
                    "name": "Billy Bishop Toronto City Airport",
                    "code": "CYTZ/CPZ9",
                    "province": "ON",
                    "services": ["2", "4"],
                    "hours": "08:00-22:00 daily",
                },
                {
                    "name": "Vancouver International Airport",
                    "code": "CYVR",
                    "province": "BC",
                    "services": ["1", "5", "6"],
                    "hours": "24 hours",
                },
                {
                    "name": "Boundary Bay Airport",
                    "code": "CZBB",
                    "province": "BC",
                    "services": ["3"],
                    "hours": "08:00-18:00",
                },
                {
                    "name": "CFB Trenton Military",
                    "code": "CYTR",
                    "province": "ON",
                    "services": ["7", "6"],
                },
            ],
        }

        parsed = parse_cbsa_offices_json(sample_cbsa)
        assert "CYYJ" in parsed and "CAP5" in parsed
        assert "CYTZ" in parsed and "CPZ9" in parsed
        assert "CYVR" in parsed and "CZBB" in parsed
        assert "CYTR" not in parsed  # Military/Cargo-only excluded from GA passenger AOE

        assert parsed["CYYJ"]["aoe_label"] == "CBSA AOE/15"
        assert parsed["CYYJ"]["seaplane_only"] is False
        assert parsed["CYYJ"]["canpass_only"] is False
        assert parsed["CYYJ"]["phone"] == CBSA_TRC_PHONE
        assert parsed["CYYJ"]["hours_summary"] == "07:00-23:00 daily"

        assert parsed["CAP5"]["seaplane_only"] is True
        assert parsed["CAP5"]["aoe_label"] == "CBSA Seaplane AOE/15"
        assert parsed["CPZ9"]["seaplane_only"] is True

        assert parsed["CYVR"]["aoe_label"] == "CBSA AOE"
        assert parsed["CYVR"]["intl_aoe"] is True
        assert parsed["CYVR"]["nexus_air"] is True

        assert parsed["CZBB"]["canpass_only"] is True
        assert parsed["CZBB"]["aoe_label"] == "CANPASS Only"

    def test_parse_ecfr_xml_and_cbp_ga_html_kp_stripping(self):
        intl_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <DIV8 N="122.13"><TABLE><ROW><ENT>Location</ENT><ENT>Name</ENT></ROW>
        <ROW><ENT>Bellingham, WA</ENT><ENT>Bellingham International Airport (KBLI)</ENT></ROW>
        <ROW><ENT>Friday Harbor, WA</ENT><ENT>Friday Harbor Airport (KFHR)</ENT></ROW>
        </TABLE></DIV8>"""
        user_fee_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <DIV8 N="122.15"><TABLE><ROW><ENT>Location</ENT><ENT>Name</ENT></ROW>
        <ROW><ENT>Farmingdale, NY</ENT><ENT>Republic Airport (KFRG)</ENT></ROW>
        </TABLE></DIV8>"""

        intl_codes = parse_ecfr_122_section_xml(intl_xml)
        uf_codes = parse_ecfr_122_section_xml(user_fee_xml)
        assert "KBLI" in intl_codes
        assert "KFRG" in uf_codes

        cbp_html = """
        <table>
          <tr><th>Airport Code</th><th>Description</th><th>City</th><th>State</th><th>USDA Preclear</th></tr>
          <tr><td>KBLI</td><td>Bellingham International Airport</td><td>Bellingham</td><td>WA</td><td>Yes</td></tr>
          <tr><td>KFRG</td><td>Republic Airport</td><td>Farmingdale</td><td>NY</td><td>No</td></tr>
          <tr><td>K59B</td><td>Moosehead Regional</td><td>Greenville</td><td>ME</td><td>No</td></tr>
          <tr><td>K0S9</td><td>Jefferson County International</td><td>Port Townsend</td><td>WA</td><td>No</td></tr>
        </table>
        """

        # With known_idents -> strips K59B -> 59B, K0S9 -> 0S9
        parsed_known = parse_cbp_ga_airports_html(
            cbp_html,
            known_idents={"KBLI", "KFRG", "59B", "0S9"},
            intl_aoe_codes=intl_codes,
            user_fee_codes=uf_codes,
        )
        assert "59B" in parsed_known and "K59B" not in parsed_known
        assert "0S9" in parsed_known and "K0S9" not in parsed_known
        assert parsed_known["KBLI"]["aoe_label"] == "US CBP AOE"
        assert parsed_known["KBLI"]["intl_aoe"] is True
        assert parsed_known["KBLI"]["user_fee"] is False
        assert parsed_known["KBLI"]["usda_preclear_eligible"] is True
        assert parsed_known["KBLI"]["fact_sheet_url"] == CBP_FACT_SHEETS_URL

        assert parsed_known["KFRG"]["aoe_label"] == "US CBP User Fee AOE"
        assert parsed_known["KFRG"]["user_fee"] is True
        assert parsed_known["59B"]["aoe_label"] == "US CBP GA Customs"
        assert parsed_known["59B"]["code"] == "59B"

        # Without known_idents -> emits canonical stripped + raw alias for synthetic K/P LIDs
        parsed_no_known = parse_cbp_ga_airports_html(cbp_html)
        assert "59B" in parsed_no_known and "K59B" in parsed_no_known
        assert "0S9" in parsed_no_known and "K0S9" in parsed_no_known

        # Offline guard check
        skip_res = sync_customs_aoe(allow_network=False)
        assert skip_res["status"] == "skipped"

    def test_lookup_helpers_and_core_summary_integration(self, tmp_path):
        import aerofuel.core as core_mod

        assert core_mod.CATALOG_SCHEMA_VERSION == "3.10.0"

        aoe_doc = {
            "version": "1.0",
            "generated_at": "2026-12-20T00:00:00Z",
            "airports": {
                "CYYJ": {
                    "code": "CYYJ",
                    "agency": "CBSA",
                    "country": "CA",
                    "label": "CBSA AOE/15",
                    "aoe_label": "CBSA AOE/15",
                    "canpass_only": False,
                    "seaplane_only": False,
                    "user_fee": False,
                    "phone": CBSA_TRC_PHONE,
                },
                "CZBB": {
                    "code": "CZBB",
                    "agency": "CBSA",
                    "country": "CA",
                    "label": "CANPASS Only",
                    "aoe_label": "CANPASS Only",
                    "canpass_only": True,
                    "seaplane_only": False,
                    "user_fee": False,
                    "phone": CBSA_TRC_PHONE,
                },
                "CAP5": {
                    "code": "CAP5",
                    "agency": "CBSA",
                    "country": "CA",
                    "label": "CBSA Seaplane AOE/15",
                    "aoe_label": "CBSA Seaplane AOE/15",
                    "canpass_only": False,
                    "seaplane_only": True,
                    "user_fee": False,
                    "phone": CBSA_TRC_PHONE,
                },
                "KBLI": {
                    "code": "KBLI",
                    "agency": "CBP",
                    "country": "US",
                    "label": "US CBP User Fee AOE",
                    "aoe_label": "US CBP User Fee AOE",
                    "canpass_only": False,
                    "seaplane_only": False,
                    "user_fee": True,
                    "fact_sheet_url": CBP_FACT_SHEETS_URL,
                },
            },
        }
        (tmp_path / CUSTOMS_AOE_FILENAME).write_text(json.dumps(aoe_doc), encoding="utf-8")

        loaded = load_customs_aoe_map(directory=str(tmp_path), force_reload=True)
        assert set(loaded.keys()) == {"CYYJ", "CZBB", "CAP5", "KBLI"}

        assert get_customs_aoe("BLI", directory=str(tmp_path))["code"] == "KBLI"

        # is_valid_border_aoe semantics
        ok, rec = is_valid_border_aoe("CYYJ", "CA", has_canpass=False, directory=str(tmp_path))
        assert ok is True and rec["label"] == "CBSA AOE/15"

        ok_can_no, _ = is_valid_border_aoe("CZBB", "CA", has_canpass=False, directory=str(tmp_path))
        ok_can_yes, _ = is_valid_border_aoe("CZBB", "CA", has_canpass=True, directory=str(tmp_path))
        assert ok_can_no is False
        assert ok_can_yes is True

        ok_sea, _ = is_valid_border_aoe("CAP5", "CA", has_canpass=True, directory=str(tmp_path))
        assert ok_sea is False  # Seaplane-only rejected for landplanes

        ok_wrong_country, _ = is_valid_border_aoe("CYYJ", "US", has_canpass=True, directory=str(tmp_path))
        assert ok_wrong_country is False

        # compact_customs_badge omits False booleans
        badge_cyyj = compact_customs_badge(loaded["CYYJ"])
        assert badge_cyyj == {"agency": "CBSA", "label": "CBSA AOE/15"}
        badge_czbb = compact_customs_badge(loaded["CZBB"])
        assert badge_czbb == {"agency": "CBSA", "label": "CANPASS Only", "canpass_only": True}
        badge_kbli = compact_customs_badge(loaded["KBLI"])
        assert badge_kbli == {"agency": "CBP", "label": "US CBP User Fee AOE", "user_fee": True}
        assert compact_customs_badge(None) is None

        # Verify core.py load_catalog + summary bundle zero-bloat attachment
        fuel_fixture = {
            "version": core_mod.CATALOG_SCHEMA_VERSION,
            "airports": [
                _make_airport("KBLI", 48.7927, -122.5375, country="US", price=6.10),
                _make_airport("KPAE", 47.9063, -122.2815, country="US", price=6.50),
                _make_airport("CYYJ", 48.6469, -123.4258, country="CA", price=6.80),
            ],
        }
        (tmp_path / "fuel_data.json").write_text(json.dumps(fuel_fixture), encoding="utf-8")

        cat = core_mod.load_catalog(directory=str(tmp_path), force_reload=True)
        by_icao = {a["icao"]: a for a in cat["airports"]}
        assert by_icao["KBLI"]["customs_aoe"]["fact_sheet_url"] == CBP_FACT_SHEETS_URL
        assert by_icao["CYYJ"]["customs_aoe"]["phone"] == CBSA_TRC_PHONE
        assert "customs_aoe" not in by_icao["KPAE"]

        raw_bytes, _gz, _etag = core_mod._build_and_persist_summary_bundle(
            directory=str(tmp_path), force_catalog_reload=False
        )
        summary = json.loads(raw_bytes.decode("utf-8"))
        s_by_icao = {a["icao"]: a for a in summary["airports"]}
        assert s_by_icao["CYYJ"]["customs_aoe"] == {"agency": "CBSA", "label": "CBSA AOE/15"}
        assert s_by_icao["KBLI"]["customs_aoe"] == {
            "agency": "CBP",
            "label": "US CBP User Fee AOE",
            "user_fee": True,
        }
        assert "customs_aoe" not in s_by_icao["KPAE"]


# ============================================================================
# 4. Cross-Border Route customs_status & require_customs_aoe Enforcement
# ============================================================================

class TestCrossBorderCustomsRouting:
    def _build_pnw_catalog(self) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
        aoe_map = {
            "KBLI": {
                "code": "KBLI",
                "agency": "CBP",
                "country": "US",
                "label": "US CBP AOE",
                "aoe_label": "US CBP AOE",
                "canpass_only": False,
                "seaplane_only": False,
                "user_fee": False,
            },
            "CYYJ": {
                "code": "CYYJ",
                "agency": "CBSA",
                "country": "CA",
                "label": "CBSA AOE/15",
                "aoe_label": "CBSA AOE/15",
                "canpass_only": False,
                "seaplane_only": False,
                "user_fee": False,
            },
            "CYVR": {
                "code": "CYVR",
                "agency": "CBSA",
                "country": "CA",
                "label": "CBSA AOE",
                "aoe_label": "CBSA AOE",
                "canpass_only": False,
                "seaplane_only": False,
                "user_fee": False,
            },
            "CZBB": {
                "code": "CZBB",
                "agency": "CBSA",
                "country": "CA",
                "label": "CANPASS Only",
                "aoe_label": "CANPASS Only",
                "canpass_only": True,
                "seaplane_only": False,
                "user_fee": False,
            },
        }
        ksea = _make_airport("KSEA", 47.4490, -122.3093, country="US", price=6.80, name="Seattle-Tacoma Intl")
        kbli = _make_airport("KBLI", 48.7927, -122.5375, country="US", price=5.95, name="Bellingham Intl")
        cyyj = _make_airport("CYYJ", 48.6469, -123.4258, country="CA", price=None, name="Victoria Intl")  # unpriced customs AOE!
        cyvr = _make_airport("CYVR", 49.1939, -123.1844, country="CA", price=7.40, name="Vancouver Intl")
        czbb = _make_airport("CZBB", 49.0779, -123.0070, country="CA", price=6.40, name="Boundary Bay")
        cycd = _make_airport("CYCD", 49.0523, -123.8702, country="CA", price=6.20, name="Nanaimo Airport")
        catalog = [ksea, kbli, cyyj, cyvr, czbb, cycd]
        by_icao = {a["icao"]: a for a in catalog}
        return by_icao, aoe_map, catalog

    def test_compliant_direct_aoe_vs_non_aoe_warning_and_suggestions(self):
        clear_route_plan_cache()
        by_icao, aoe_map, catalog = self._build_pnw_catalog()

        # 1. Direct US -> CA AOE (KSEA -> CYYJ): compliant!
        res_ok = plan_optimal_fuel_route(
            origin_apt=by_icao["KSEA"],
            dest_apt=by_icao["CYYJ"],
            catalog_airports=catalog,
            range_nm=400,
            avoid_terrain=False,
            sua_airspaces=[],
            customs_aoe_map=aoe_map,
        )
        assert res_ok["success"] is True
        assert res_ok["cross_border"] is True
        cs_ok = res_ok["routes"][0]["customs_status"]
        assert cs_ok["border_crossed"] is True
        assert cs_ok["origin_country"] == "US"
        assert cs_ok["entry_country"] == "CA"
        assert cs_ok["entry_icao"] == "CYYJ"
        assert cs_ok["entry_is_aoe"] is True
        assert cs_ok["entry_aoe_label"] == "CBSA AOE/15"
        assert cs_ok["compliant"] is True
        assert cs_ok["suggested_aoe_stops"] == []

        # 2. Direct US -> CA non-AOE (KSEA -> CYCD) with require_customs_aoe=False:
        #    non-compliant warning + suggested_aoe_stops populated!
        res_warn = compute_local_route(
            origin_apt=by_icao["KSEA"],
            dest_apt=by_icao["CYCD"],
            catalog_airports=catalog,
            range_nm=400,
            avoid_terrain=False,
            sua_airspaces=[],
            require_customs_aoe=False,
            has_canpass=False,
            customs_aoe_map=aoe_map,
        )
        assert res_warn["success"] is True
        direct_opt = next(r for r in res_warn["routes"] if r["route"] == "KSEA CYCD")
        cs_warn = direct_opt["customs_status"]
        assert cs_warn["entry_icao"] == "CYCD"
        assert cs_warn["entry_is_aoe"] is False
        assert cs_warn["compliant"] is False
        assert 1 <= len(cs_warn["suggested_aoe_stops"]) <= 3
        sugg_icaos = [s["icao"] for s in cs_warn["suggested_aoe_stops"]]
        assert "CYYJ" in sugg_icaos
        # CZBB is CANPASS-only and has_canpass=False, so must NOT be suggested
        assert "CZBB" not in sugg_icaos

    def test_canpass_only_and_require_customs_aoe_enforcement(self):
        clear_route_plan_cache()
        by_icao, aoe_map, catalog = self._build_pnw_catalog()

        # 1. CANPASS-only destination (KSEA -> CZBB):
        #    non-compliant without CANPASS, compliant WITH CANPASS (and cache key isolates both!)
        res_no_can = compute_local_route(
            origin_apt=by_icao["KSEA"],
            dest_apt=by_icao["CZBB"],
            catalog_airports=catalog,
            range_nm=400,
            avoid_terrain=False,
            sua_airspaces=[],
            has_canpass=False,
            customs_aoe_map=aoe_map,
        )
        direct_no = next(r for r in res_no_can["routes"] if r["route"] == "KSEA CZBB")
        assert direct_no["customs_status"]["entry_canpass_only"] is True
        assert direct_no["customs_status"]["compliant"] is False
        assert len(direct_no["customs_status"]["suggested_aoe_stops"]) >= 1

        res_yes_can = compute_local_route(
            origin_apt=by_icao["KSEA"],
            dest_apt=by_icao["CZBB"],
            catalog_airports=catalog,
            range_nm=400,
            avoid_terrain=False,
            sua_airspaces=[],
            has_canpass=True,
            customs_aoe_map=aoe_map,
        )
        direct_yes = next(r for r in res_yes_can["routes"] if r["route"] == "KSEA CZBB")
        assert direct_yes["customs_status"]["entry_canpass_only"] is True
        assert direct_yes["customs_status"]["has_canpass"] is True
        assert direct_yes["customs_status"]["compliant"] is True
        assert direct_yes["customs_status"]["suggested_aoe_stops"] == []

        # 2. require_customs_aoe=True on KSEA -> CYCD (non-AOE dest):
        #    must force first Canadian landing at a qualifying AOE (CYYJ or CYVR, never CZBB or direct CYCD)!
        res_enforced = compute_local_route(
            origin_apt=by_icao["KSEA"],
            dest_apt=by_icao["CYCD"],
            catalog_airports=catalog,
            range_nm=400,
            avoid_terrain=False,
            sua_airspaces=[],
            require_customs_aoe=True,
            has_canpass=False,
            customs_aoe_map=aoe_map,
        )
        assert res_enforced["success"] is True
        assert res_enforced["require_customs_aoe"] is True
        assert res_enforced["mission"]["require_customs_aoe"] is True
        for opt in res_enforced["routes"]:
            assert opt["route"] != "KSEA CYCD"
            cs = opt["customs_status"]
            assert cs["compliant"] is True
            assert cs["entry_is_aoe"] is True
            assert cs["entry_icao"] in ("CYYJ", "CYVR")
            assert cs["suggested_aoe_stops"] == []

    def test_route_plan_api_passes_require_customs_aoe_and_has_canpass(self, monkeypatch):
        import aerofuel.routes as routes_mod
        from app import app as flask_app

        by_icao, aoe_map, catalog = self._build_pnw_catalog()
        clear_route_plan_cache()

        monkeypatch.setattr(routes_mod, "find_catalog_airport", lambda code, **kw: by_icao.get(code.upper()))
        monkeypatch.setattr(routes_mod, "load_catalog", lambda **kw: {"airports": catalog})
        monkeypatch.setattr("aerofuel.local_router.load_customs_aoe_map", lambda **kw: aoe_map)

        flask_app.config["TESTING"] = True
        with flask_app.test_client() as client:
            r_get = client.get(
                "/api/route/plan?origin=KSEA&destination=CYCD&range=400&avoid_terrain=0&require_customs_aoe=1"
            )
            assert r_get.status_code == 200
            data = r_get.get_json()
            assert data["cross_border"] is True
            assert data["require_customs_aoe"] is True
            assert data["customs_status"]["compliant"] is True
            assert data["customs_status"]["entry_icao"] in ("CYYJ", "CYVR")

            r_post = client.post(
                "/api/route/plan",
                json={
                    "origin": "KSEA",
                    "destination": "CZBB",
                    "range": 400,
                    "avoid_terrain": False,
                    "has_canpass": True,
                },
            )
            assert r_post.status_code == 200
            data_post = r_post.get_json()
            assert data_post["has_canpass"] is True
            assert data_post["customs_status"]["compliant"] is True


# ============================================================================
# 5. Admin Panel App Version Display (v4.12.1)
# ============================================================================

class TestAdminPanelVersionDisplay:
    def test_admin_fbos_and_admin_insights_display_current_version(self, monkeypatch):
        from app import app as flask_app

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "f3-test-portal-secret")
        admin_headers = {
            "X-Auth-Proxy-Secret": "f3-test-portal-secret",
            "X-Auth-User-Role": "admin",
        }

        flask_app.config["TESTING"] = True
        with flask_app.test_client() as client:
            # 1. Admin FBO Console renders crisp v4.15.0 badge beside console heading
            r_fbos = client.get("/admin/fbos", headers=admin_headers)
            assert r_fbos.status_code == 200
            html = r_fbos.get_data(as_text=True)
            assert '<span class="version-pill">v4.15.0</span>' in html
            assert "FBO Directory &amp; Outreach Console" in html

            # 2. Admin Insights status report exposes app_version == "4.15.0" + top status row "v4.15.0"
            r_status = client.get("/api/admin/views/status", headers=admin_headers)
            assert r_status.status_code == 200
            report = r_status.get_json()
            assert report["app_version"] == "4.15.0"
            top_items = report["sections"][0]["items"]
            assert top_items[0] == {"label": "App Version", "value": "v4.15.0"}
