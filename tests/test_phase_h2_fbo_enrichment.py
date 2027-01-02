#!/usr/bin/env python3
"""Offline test suite for Phase H2 (v4.14.0) — FBO Enrichment & Published Fuel Grades:
1. FAA NASR normalize_faa_fuel_types() & APT_RMK.csv fuel remark parsing
2. AirNav parse_airport_fuel() preservation of unpriced real FBOs in known_fbos
3. core.py bridging /admin/fbos directory entries + faa_fuel_types + faa_fuel_remarks
   into get_airport_details() / /api/airport/KBDN and compact summary JSON
4. OpenStreetMap FBO enrichment (parse_overpass_fbo_elements, seed_osm_fbo_matches,
   offline network guard, target airport selection)
5. Frontend HTML/JS/CSS/SW smoke checks for v4.14.0, .report-fbo-quickpicks,
   quick-pick wiring, .faa-fuel-remarks-note, and strict CSP
"""

from __future__ import annotations

import csv
import json
import os
import re
import smtplib
import sqlite3
import sys
from typing import Any, Dict, List

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from aerofuel.fbo_directory import FBODirectoryStore
from aerofuel.osm_fbo_enrich import (
    GENERIC_FBO_NAMES,
    OSM_FBO_MAX_DIST_NM,
    OVERPASS_ALLOWED_HOSTS,
    OVERPASS_API_URL,
    fetch_osm_fbos_for_airports,
    parse_overpass_fbo_elements,
    seed_osm_fbo_matches,
    select_target_airports_for_osm_enrichment,
)


# ============================================================================
# 1. FAA NASR Fuel Grade Normalization & APT_RMK.csv Fuel Remark Parsing
# ============================================================================


class TestFaaNasrFuelTypesAndRemarks:
    def test_normalize_faa_fuel_types_canonical_order_and_blanks(self):
        from aerofuel.faa_nasr import normalize_faa_fuel_types

        assert normalize_faa_fuel_types("100LL,A") == ["100LL", "Jet-A"]
        assert normalize_faa_fuel_types("100,MOGAS,UL94,A1+") == [
            "100LL",
            "94UL",
            "Mogas",
            "Jet-A",
        ]
        assert normalize_faa_fuel_types("B,100UL,94UL,A+,100LL,100,A1") == [
            "100LL",
            "94UL",
            "100UL",
            "Jet-A",
            "Jet-B",
        ]
        assert normalize_faa_fuel_types("UL100, MOGAS, A") == [
            "100UL",
            "Mogas",
            "Jet-A",
        ]
        assert normalize_faa_fuel_types("") == []
        assert normalize_faa_fuel_types("   ") == []
        assert normalize_faa_fuel_types(None) == []

    def test_apt_rmk_csv_extracts_fuel_remarks_and_excludes_noise(self, tmp_path):
        from aerofuel.faa_nasr import load_faa_nasr_overlay

        nasr_dir = tmp_path / "faa_nasr"
        nasr_dir.mkdir(parents=True, exist_ok=True)

        apt_base_path = nasr_dir / "APT_BASE.csv"
        with open(apt_base_path, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=[
                    "EFF_DATE",
                    "SITE_NO",
                    "SITE_TYPE_CODE",
                    "STATE_CODE",
                    "ARPT_ID",
                    "ICAO_ID",
                    "CITY",
                    "COUNTRY_CODE",
                    "ARPT_NAME",
                    "OWNERSHIP_TYPE_CODE",
                    "FACILITY_USE_CODE",
                    "LAT_DECIMAL",
                    "LONG_DECIMAL",
                    "ELEV",
                    "ARPT_STATUS",
                    "FUEL_TYPES",
                    "TWR_TYPE_CODE",
                    "CTAF_FREQ",
                    "UNICOM_FREQ",
                ],
            )
            writer.writeheader()
            writer.writerow(
                {
                    "EFF_DATE": "2026/12/24",
                    "SITE_NO": "19125.",
                    "SITE_TYPE_CODE": "A",
                    "STATE_CODE": "OR",
                    "ARPT_ID": "BDN",
                    "ICAO_ID": "KBDN",
                    "CITY": "BEND",
                    "COUNTRY_CODE": "US",
                    "ARPT_NAME": "BEND MUNI",
                    "OWNERSHIP_TYPE_CODE": "PU",
                    "FACILITY_USE_CODE": "PU",
                    "LAT_DECIMAL": "44.0946",
                    "LONG_DECIMAL": "-121.2002",
                    "ELEV": "3460",
                    "ARPT_STATUS": "O",
                    "FUEL_TYPES": "100LL,A",
                    "TWR_TYPE_CODE": "NON-ATCT",
                    "CTAF_FREQ": "123.0",
                    "UNICOM_FREQ": "123.0",
                }
            )
            writer.writerow(
                {
                    "EFF_DATE": "2026/12/24",
                    "SITE_NO": "19999.",
                    "SITE_TYPE_CODE": "A",
                    "STATE_CODE": "OR",
                    "ARPT_ID": "S39",
                    "ICAO_ID": "",
                    "CITY": "PRINEVILLE",
                    "COUNTRY_CODE": "US",
                    "ARPT_NAME": "PRINEVILLE",
                    "OWNERSHIP_TYPE_CODE": "PU",
                    "FACILITY_USE_CODE": "PU",
                    "LAT_DECIMAL": "44.2870",
                    "LONG_DECIMAL": "-120.9037",
                    "ELEV": "3251",
                    "ARPT_STATUS": "O",
                    "FUEL_TYPES": "",
                    "TWR_TYPE_CODE": "NON-ATCT",
                    "CTAF_FREQ": "122.8",
                    "UNICOM_FREQ": "122.8",
                }
            )

        # First verify graceful optional behavior when APT_RMK.csv is absent
        overlay_no_rmk = load_faa_nasr_overlay(data_dir=str(tmp_path))
        assert overlay_no_rmk is not None
        kbdn_no_rmk = overlay_no_rmk["by_ident"]["KBDN"]
        assert kbdn_no_rmk["faa_fuel_types"] == ["100LL", "Jet-A"]
        assert kbdn_no_rmk["faa_reports_fuel"] is True
        assert not kbdn_no_rmk.get("faa_fuel_remarks")

        # Now add APT_RMK.csv with fuel/FBO remarks + non-fuel noise remarks
        apt_rmk_path = nasr_dir / "APT_RMK.csv"
        with open(apt_rmk_path, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=[
                    "EFF_DATE",
                    "SITE_NO",
                    "SITE_TYPE_CODE",
                    "STATE_CODE",
                    "ARPT_ID",
                    "CITY",
                    "COUNTRY_CODE",
                    "LEGACY_ELEMENT_NUMBER",
                    "TAB_NAME",
                    "REF_COL_NAME",
                    "ELEMENT",
                    "REMARK",
                ],
            )
            writer.writeheader()
            # Relevant fuel/FBO remarks
            writer.writerow(
                {
                    "EFF_DATE": "2026/12/24",
                    "SITE_NO": "19125.",
                    "SITE_TYPE_CODE": "A",
                    "STATE_CODE": "OR",
                    "ARPT_ID": "BDN",
                    "CITY": "BEND",
                    "COUNTRY_CODE": "US",
                    "LEGACY_ELEMENT_NUMBER": "A70",
                    "TAB_NAME": "AIRPORT",
                    "REF_COL_NAME": "FUEL_TYPES",
                    "ELEMENT": "A70",
                    "REMARK": "CALL FBO AT (541) 388-0019 FOR AFTER HOURS FUEL.",
                }
            )
            writer.writerow(
                {
                    "EFF_DATE": "2026/12/24",
                    "SITE_NO": "19125.",
                    "SITE_TYPE_CODE": "A",
                    "STATE_CODE": "OR",
                    "ARPT_ID": "BDN",
                    "CITY": "BEND",
                    "COUNTRY_CODE": "US",
                    "LEGACY_ELEMENT_NUMBER": "A70",
                    "TAB_NAME": "AIRPORT",
                    "REF_COL_NAME": "FUEL_TYPES",
                    "ELEMENT": "A70",
                    "REMARK": "24 HR SELF-SERVE 100LL CARDLOCK AVBL.",
                }
            )
            writer.writerow(
                {
                    "EFF_DATE": "2026/12/24",
                    "SITE_NO": "19125.",
                    "SITE_TYPE_CODE": "A",
                    "STATE_CODE": "OR",
                    "ARPT_ID": "BDN",
                    "CITY": "BEND",
                    "COUNTRY_CODE": "US",
                    "LEGACY_ELEMENT_NUMBER": "A70",
                    "TAB_NAME": "AIRPORT",
                    "REF_COL_NAME": "FUEL_TYPES",
                    "ELEMENT": "A70",
                    "REMARK": "JET-A TRUCK SERVICE 0700-1900 DAILY.",
                }
            )
            # Non-fuel noise remarks (must be excluded)
            writer.writerow(
                {
                    "EFF_DATE": "2026/12/24",
                    "SITE_NO": "19125.",
                    "SITE_TYPE_CODE": "A",
                    "STATE_CODE": "OR",
                    "ARPT_ID": "BDN",
                    "CITY": "BEND",
                    "COUNTRY_CODE": "US",
                    "LEGACY_ELEMENT_NUMBER": "A110",
                    "TAB_NAME": "AIRPORT",
                    "REF_COL_NAME": "GENERAL_REMARK",
                    "ELEMENT": "A110",
                    "REMARK": "DEER AND ELK ON AND INVOF ARPT.",
                }
            )
            writer.writerow(
                {
                    "EFF_DATE": "2026/12/24",
                    "SITE_NO": "19125.",
                    "SITE_TYPE_CODE": "A",
                    "STATE_CODE": "OR",
                    "ARPT_ID": "BDN",
                    "CITY": "BEND",
                    "COUNTRY_CODE": "US",
                    "LEGACY_ELEMENT_NUMBER": "A110",
                    "TAB_NAME": "AIRPORT",
                    "REF_COL_NAME": "GENERAL_REMARK",
                    "ELEMENT": "A110",
                    "REMARK": "NOISE ABATEMENT PROCEDURES IN EFFECT FOR RWY 16.",
                }
            )
            writer.writerow(
                {
                    "EFF_DATE": "2026/12/24",
                    "SITE_NO": "19999.",
                    "SITE_TYPE_CODE": "A",
                    "STATE_CODE": "OR",
                    "ARPT_ID": "S39",
                    "CITY": "PRINEVILLE",
                    "COUNTRY_CODE": "US",
                    "LEGACY_ELEMENT_NUMBER": "A110",
                    "TAB_NAME": "AIRPORT",
                    "REF_COL_NAME": "GENERAL_REMARK",
                    "ELEMENT": "A110",
                    "REMARK": "GLIDER ACTIVITY WEEKENDS.",
                }
            )

        overlay = load_faa_nasr_overlay(data_dir=str(tmp_path))
        assert overlay is not None
        kbdn = overlay["by_ident"]["KBDN"]
        assert kbdn["faa_fuel_types"] == ["100LL", "Jet-A"]

        remarks = kbdn.get("faa_fuel_remarks") or []
        assert len(remarks) >= 1
        assert len(remarks) <= 2
        assert any("CALL FBO AT (541) 388-0019" in r for r in remarks)
        joined_upper = " ".join(remarks).upper()
        assert "DEER" not in joined_upper
        assert "NOISE ABATEMENT" not in joined_upper
        assert sum(len(r) for r in remarks) <= 225

        # Airport with only non-fuel remark gets no faa_fuel_remarks
        s39 = overlay["by_ident"]["S39"]
        assert not s39.get("faa_fuel_remarks")


# ============================================================================
# 2. AirNav Unpriced FBO Preservation in known_fbos
# ============================================================================


class TestAirNavUnpricedFboPreservation:
    def test_parse_airport_fuel_preserves_unpriced_real_fbos_in_known_fbos(self, tmp_path):
        from aerofuel.airnav_client import AirNavClient

        client = AirNavClient(db_path=str(tmp_path / "airnav_h2.db"))
        unpriced_html = """
        <html>
        <head><title>AirNav: KBDN - Bend Municipal Airport</title></head>
        <body>
          <h1>Bend Municipal Airport</h1>
          <h3>FBO, Fuel Providers, and Aircraft Ground Support</h3>
          <table>
            <tr>
              <td>
                <a href="/airport/KBDN/skyservice_bend">Skyservice Bend</a><br>
                Phone: 541-388-0019<br>
                UNICOM 123.0
              </td>
              <td>
                <table>
                  <tr><th>100LL</th><th>Jet A</th></tr>
                  <tr><td>---</td><td>---</td></tr>
                </table>
              </td>
            </tr>
            <tr>
              <td>
                <a href="/airport/KBDN/cascade_flight_services">Cascade Flight Services</a><br>
                Tel: (541) 555-0199
              </td>
              <td>Fuel prices not reported</td>
            </tr>
          </table>
        </body>
        </html>
        """

        parsed = client.parse_airport_fuel(unpriced_html, icao="KBDN")
        assert parsed is not None
        assert parsed["icao"] == "KBDN"
        assert parsed["fbos"] == []
        assert parsed["best_price"] is None

        known = parsed.get("known_fbos") or []
        names = [kf["name"] for kf in known]
        assert "Skyservice Bend" in names
        assert "Cascade Flight Services" in names
        assert "Airport Fuel Facility" not in names
        assert "Airport Fuel Island" not in names
        assert "FBO, Fuel Providers, and Aircraft Ground Support" not in names

        by_name = {kf["name"]: kf for kf in known}
        assert "541-388-0019" in (by_name["Skyservice Bend"].get("phone") or "")
        assert "541" in (by_name["Cascade Flight Services"].get("phone") or "")
        assert "555-0199" in (by_name["Cascade Flight Services"].get("phone") or "")
        assert isinstance(by_name["Skyservice Bend"].get("fuel_types"), list)


# ============================================================================
# 3. core.py Directory -> known_fbos Bridge & Zero-Bloat Summary JSON
# ============================================================================


def _setup_isolated_h2_env(tmp_path, monkeypatch):
    """Wire isolated SQLite stores with synthetic KBDN (unpriced) and KSQL (priced)."""
    from aerofuel import core, fetch_fuel_data, routes
    from aerofuel.airnav_client import AirNavClient
    from aerofuel.airnav_guard import AirNavGuard
    from aerofuel.auth import AuthStore
    from aerofuel.ca_fuel_feed import CanadaFuelStore
    from aerofuel.cache_warmer import AirNavCacheWarmer
    from aerofuel.fbo_comments import FBOCommentStore
    from aerofuel.feedback import FeedbackStore
    from aerofuel.fx import FXStore
    from aerofuel.pilot_reports import PilotReportStore
    from aerofuel.price_intelligence import PriceIntelligenceStore

    data_dir = tmp_path / "h2_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = str(data_dir / "aerofuel.db")

    monkeypatch.setattr(
        fetch_fuel_data,
        "build_dataset",
        lambda: [
            {
                "icao": "KBDN",
                "faa": "BDN",
                "name": "Bend Municipal Airport",
                "city": "Bend",
                "state": "OR",
                "country": "US",
                "lat": 44.0946,
                "lon": -121.2002,
                "facility_type": "public",
                "is_private": False,
                "faa_reports_fuel": True,
                "faa_fuel_types": ["100LL", "Jet-A"],
                "faa_fuel_remarks": ["CALL FBO AT (541) 388-0019"],
                "no_fuel_reported": False,
                "runway_length_ft": 5200,
                "runways": [
                    {"id": "16/34", "length": 5200, "surface": "Asphalt", "lighted": True}
                ],
                "fbos": [],
            },
            {
                "icao": "KSQL",
                "faa": "SQL",
                "name": "San Carlos Airport",
                "city": "San Carlos",
                "state": "CA",
                "country": "US",
                "lat": 37.5119,
                "lon": -122.2495,
                "facility_type": "public",
                "is_private": False,
                "faa_reports_fuel": True,
                "faa_fuel_types": ["100LL", "94UL", "Jet-A"],
                "faa_fuel_remarks": ["24 HR SELF-SERVE 100LL AVBL."],
                "no_fuel_reported": False,
                "runway_length_ft": 2621,
                "runways": [
                    {"id": "12/30", "length": 2621, "surface": "Asphalt", "lighted": True}
                ],
                "fbos": [],
            },
        ],
    )

    guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
    an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
    auth = AuthStore(db_path)
    pilots = PilotReportStore(db_path)
    fb_store = FeedbackStore(db_path, ip_hourly_limit=20)
    intel = PriceIntelligenceStore(db_path)
    fbo_dir = FBODirectoryStore(db_path)
    fbo_comm = FBOCommentStore(db_path)
    ca_store = CanadaFuelStore(db_path)
    warmer = AirNavCacheWarmer(
        airnav_client=an, data_dir=str(data_dir), enabled=False, home_airports=()
    )
    fx_store = FXStore(db_path)
    fx_store.save_rate("FXUSDCAD", 1.38, as_of="2026-12-30", source="bank_of_canada")

    # Seed priced AirNav cache for KSQL only (KBDN stays unpriced)
    an.save_to_cache(
        "KSQL",
        {
            "icao": "KSQL",
            "faa": "SQL",
            "best_price": 6.45,
            "primary_fuel": "100LL",
            "fuels_available": ["100LL"],
            "fbos": [
                {
                    "name": "Rabbit Aviation",
                    "phone": "650-555-0100",
                    "fuels": {
                        "100LL_SS": {
                            "type": "100LL",
                            "service": "Self-Serve",
                            "label": "100LL Avgas (Self-Serve)",
                            "price": 6.45,
                        }
                    },
                }
            ],
        },
    )

    # Seed Skyservice in /admin/fbos directory for KBDN + an extra unpriced FBO on KSQL
    fbo_dir.upsert_fbo(
        icao="KBDN",
        name="Skyservice",
        phone="541-388-0019",
        email="private-ops@skyservice-fbo.aero",
        notes="Full-service ramp & cardlock",
    )
    fbo_dir.upsert_fbo(
        icao="KSQL",
        name="San Carlos Jet Center",
        phone="650-555-0199",
    )

    orig_state = (
        core._catalog_cache,
        core._cached_directory,
        core._catalog_ident_index,
        core._private_catalog_cache,
        core._private_catalog_dir,
        core._private_ident_index,
        core._summary_bytes_cache,
        core._summary_gzip_cache,
        core._summary_etag_cache,
        core._summary_cached_dir,
        core._summary_dirty,
    )

    for mod in (core, routes):
        if hasattr(mod, "DATA_DIR"):
            monkeypatch.setattr(mod, "DATA_DIR", str(data_dir))
        if hasattr(mod, "DB_PATH"):
            monkeypatch.setattr(mod, "DB_PATH", db_path)
        if hasattr(mod, "airnav"):
            monkeypatch.setattr(mod, "airnav", an)
        if hasattr(mod, "auth_store"):
            monkeypatch.setattr(mod, "auth_store", auth)
        if hasattr(mod, "pilot_reports"):
            monkeypatch.setattr(mod, "pilot_reports", pilots)
        if hasattr(mod, "feedback_store"):
            monkeypatch.setattr(mod, "feedback_store", fb_store)
        if hasattr(mod, "price_intel"):
            monkeypatch.setattr(mod, "price_intel", intel)
        if hasattr(mod, "fbo_directory"):
            monkeypatch.setattr(mod, "fbo_directory", fbo_dir)
        if hasattr(mod, "fbo_comments"):
            monkeypatch.setattr(mod, "fbo_comments", fbo_comm)
        if hasattr(mod, "ca_fuel_store"):
            monkeypatch.setattr(mod, "ca_fuel_store", ca_store)
        if hasattr(mod, "cache_warmer"):
            monkeypatch.setattr(mod, "cache_warmer", warmer)

    core._catalog_cache = None
    core._cached_directory = None
    core._catalog_ident_index = {}
    core._private_catalog_cache = None
    core._private_catalog_dir = None
    core._private_ident_index = {}
    core._summary_bytes_cache = None
    core._summary_gzip_cache = None
    core._summary_etag_cache = None
    core._summary_cached_dir = None
    core._summary_dirty = True

    def restore():
        (
            core._catalog_cache,
            core._cached_directory,
            core._catalog_ident_index,
            core._private_catalog_cache,
            core._private_catalog_dir,
            core._private_ident_index,
            core._summary_bytes_cache,
            core._summary_gzip_cache,
            core._summary_etag_cache,
            core._summary_cached_dir,
            core._summary_dirty,
        ) = orig_state

    return {
        "data_dir": str(data_dir),
        "db_path": db_path,
        "fbo_dir": fbo_dir,
        "pilots": pilots,
        "airnav": an,
        "restore": restore,
    }


class TestCoreKnownFbosDirectoryBridge:
    def test_directory_fbo_and_faa_fuel_types_bridged_on_details_api_and_summary(
        self, tmp_path, monkeypatch
    ):
        from aerofuel import core
        from app import app as flask_app

        assert core.CATALOG_SCHEMA_VERSION == "3.10.0"

        env = _setup_isolated_h2_env(tmp_path, monkeypatch)
        try:
            # 1. Direct core.get_airport_details("KBDN") includes Skyservice + faa_fuel_types + remarks
            details = core.get_airport_details("KBDN", directory=env["data_dir"])
            assert details is not None
            assert details["icao"] == "KBDN"
            assert details.get("best_price") is None
            assert details.get("faa_fuel_types") == ["100LL", "Jet-A"]
            assert details.get("faa_fuel_remarks") == ["CALL FBO AT (541) 388-0019"]

            known = details.get("known_fbos") or []
            sky = next((k for k in known if k.get("name") == "Skyservice"), None)
            assert sky is not None, f"Expected Skyservice in known_fbos, got: {known}"
            assert sky.get("phone") == "541-388-0019"
            assert sky.get("fuel_types") == ["100LL", "Jet-A"]

            # 2. HTTP GET /api/airport/KBDN exposes known_fbos, faa_fuel_types, faa_fuel_remarks
            #    and never leaks private FBO email addresses
            flask_app.config["TESTING"] = True
            with flask_app.test_client() as client:
                r_kbdn = client.get("/api/airport/KBDN")
                assert r_kbdn.status_code == 200
                assert "private-ops@skyservice-fbo.aero" not in r_kbdn.get_data(as_text=True)
                payload = r_kbdn.get_json()
                apt = payload.get("airport") or payload
                assert apt["icao"] == "KBDN"
                assert apt.get("faa_fuel_types") == ["100LL", "Jet-A"]
                assert apt.get("faa_fuel_remarks") == ["CALL FBO AT (541) 388-0019"]
                assert any(
                    k.get("name") == "Skyservice" for k in (apt.get("known_fbos") or [])
                )

                # 3. Summary JSON (/api/airports) includes compact known_fbos & faa_fuel_types
                #    ONLY for unpriced airports (KBDN), without bloating priced airports (KSQL)!
                r_sum = client.get("/api/airports")
                assert r_sum.status_code == 200
                assert "private-ops@skyservice-fbo.aero" not in r_sum.get_data(as_text=True)
                s_data = r_sum.get_json()
                s_by_icao = {a["icao"]: a for a in s_data["airports"]}

                s_kbdn = s_by_icao["KBDN"]
                assert s_kbdn.get("best_price") is None
                assert s_kbdn.get("faa_fuel_types") == ["100LL", "Jet-A"]
                assert any(
                    k.get("name") == "Skyservice"
                    for k in (s_kbdn.get("known_fbos") or [])
                )

                s_ksql = s_by_icao["KSQL"]
                assert s_ksql.get("best_price") == 6.45
                assert not s_ksql.get("known_fbos")
                assert not s_ksql.get("faa_fuel_types")

            # 4. Even when a pilot reports a generic pump on KBDN, get_airport_details still
            #    preserves Skyservice in known_fbos so Report Price quick-pick chips can offer it!
            env["pilots"].submit_report(
                icao="KBDN",
                fuel_type="100LL",
                service_type="Self-Serve",
                price=6.35,
                fbo_name="Self-Serve Island",
                ip="198.51.100.77",
                is_admin=True,
            )
            details_after = core.get_airport_details("KBDN", directory=env["data_dir"])
            assert details_after is not None
            assert details_after.get("best_price") == 6.35
            known_after = details_after.get("known_fbos") or []
            assert any(k.get("name") == "Skyservice" for k in known_after)
            # Active priced FBO name must NOT be duplicated in known_fbos
            assert all(k.get("name") != "Self-Serve Island" for k in known_after)
        finally:
            env["restore"]()


# ============================================================================
# 4. OpenStreetMap FBO Enrichment (Offline Parser, Seeding & Network Guard)
# ============================================================================


class TestOsmFboEnrichment:
    def test_parse_overpass_fbo_elements_matches_nodes_ways_rejects_far_and_generic(self):
        assert OVERPASS_API_URL == "https://overpass-api.de/api/interpreter"
        assert "overpass-api.de" in OVERPASS_ALLOWED_HOSTS
        assert "overpass.kumi.systems" in OVERPASS_ALLOWED_HOSTS
        assert OSM_FBO_MAX_DIST_NM == 1.5
        assert {"airport", "fbo", "fuel", "self-serve", "100ll", "jet-a"}.issubset(
            GENERIC_FBO_NAMES
        )

        target_airports = [
            {"icao": "KBDN", "lat": 44.0946, "lon": -121.2002},
            {"icao": "CYKA", "lat": 50.7022, "lon": -120.4444},
        ]

        overpass_json = {
            "elements": [
                # 1. Valid node within 0.3 NM of KBDN
                {
                    "type": "node",
                    "id": 1001,
                    "lat": 44.0970,
                    "lon": -121.1990,
                    "tags": {
                        "aeroway": "fbo",
                        "name": "Skyservice Bend",
                        "phone": "+1 541-388-0019",
                        "website": "https://skyservice.example.com/bend",
                        "email": "bend@skyservice.example.com",
                    },
                },
                # 2. Duplicate way for same FBO at KBDN (slightly closer, no email -> merges cleanly)
                {
                    "type": "way",
                    "id": 2002,
                    "center": {"lat": 44.0952, "lon": -121.2000},
                    "tags": {
                        "aeroway": "fbo",
                        "name": "Skyservice Bend",
                        "contact:phone": "+1 541-388-0019",
                    },
                },
                # 3. Valid way within 0.5 NM of CYKA (uses operator fallback + aeroway=fuel)
                {
                    "type": "way",
                    "id": 2003,
                    "center": {"lat": 50.7040, "lon": -120.4410},
                    "tags": {
                        "aeroway": "fuel",
                        "operator": "Kamloops Aero Fuel Services",
                        "contact:phone": "250-555-0188",
                        "contact:website": "https://kamloopsaero.example.ca",
                    },
                },
                # 4. Distant FBO (> 1.5 NM away — ~6 NM north of KBDN) -> MUST BE REJECTED
                {
                    "type": "node",
                    "id": 1004,
                    "lat": 44.1950,
                    "lon": -121.2002,
                    "tags": {
                        "aeroway": "fbo",
                        "name": "Faraway Aviation",
                    },
                },
                # 5. Generic names at KBDN -> MUST BE REJECTED
                {
                    "type": "node",
                    "id": 1005,
                    "lat": 44.0948,
                    "lon": -121.2001,
                    "tags": {"aeroway": "fbo", "name": "Self-Serve"},
                },
                {
                    "type": "node",
                    "id": 1006,
                    "lat": 44.0949,
                    "lon": -121.2001,
                    "tags": {"aeroway": "fbo", "name": "100LL"},
                },
                {
                    "type": "node",
                    "id": 1007,
                    "lat": 44.0947,
                    "lon": -121.2001,
                    "tags": {"aeroway": "fbo", "name": "AB"},  # len < 3
                },
                # 6. Non-aviation element at airport -> MUST BE REJECTED
                {
                    "type": "node",
                    "id": 1008,
                    "lat": 44.0946,
                    "lon": -121.2002,
                    "tags": {"amenity": "restaurant", "name": "Runway Cafe"},
                },
            ]
        }

        matches = parse_overpass_fbo_elements(overpass_json, target_airports)
        assert len(matches) == 2

        by_icao = {m["icao"]: m for m in matches}
        assert set(by_icao.keys()) == {"KBDN", "CYKA"}

        kbdn_m = by_icao["KBDN"]
        assert kbdn_m["name"] == "Skyservice Bend"
        assert kbdn_m["phone"] == "+1 541-388-0019"
        assert kbdn_m["website"] == "https://skyservice.example.com/bend"
        assert kbdn_m["email"] == "bend@skyservice.example.com"
        assert kbdn_m["dist_nm"] <= 1.5
        assert kbdn_m["osm_id"] == "way/2002"
        assert kbdn_m["source"] == "osm_fbo_seed"

        cyka_m = by_icao["CYKA"]
        assert cyka_m["name"] == "Kamloops Aero Fuel Services"
        assert cyka_m["phone"] == "250-555-0188"
        assert cyka_m["website"] == "https://kamloopsaero.example.ca"
        assert cyka_m["email"] == ""
        assert cyka_m["dist_nm"] <= 1.5
        assert cyka_m["osm_id"] == "way/2003"
        assert cyka_m["source"] == "osm_fbo_seed"

    def test_seed_osm_fbo_matches_is_idempotent_non_destructive_and_never_emails(
        self, tmp_path, monkeypatch
    ):
        def _forbid_smtp(*_args, **_kwargs):
            raise AssertionError("seed_osm_fbo_matches must NEVER send emails")

        monkeypatch.setattr(smtplib, "SMTP", _forbid_smtp)

        db_path = str(tmp_path / "osm_seed_test.db")
        matches = [
            {
                "icao": "KBDN",
                "name": "Skyservice Bend",
                "phone": "541-388-0019",
                "website": "https://skyservice.example.com",
                "email": "osm@skyservice-fbo.aero",
                "dist_nm": 0.12,
                "osm_id": "node/1001",
                "source": "osm_fbo_seed",
            },
            {
                "icao": "CYKA",
                "name": "Kamloops Aero Fuel Services",
                "phone": "250-555-0188",
                "website": "",
                "email": "",
                "dist_nm": 0.25,
                "osm_id": "way/2003",
                "source": "osm_fbo_seed",
            },
        ]

        # First seed inserts both rows with source='osm_fbo_seed'
        res1 = seed_osm_fbo_matches(matches, db_path=db_path)
        assert res1["total_matches"] == 2
        assert res1["inserted"] == 2
        assert res1["updated"] == 0
        assert res1["skipped"] == 0
        assert res1["total_fbos"] == 2

        store = FBODirectoryStore(db_path)
        kbdn_rows = store.get_fbos_for_icao("KBDN")
        assert len(kbdn_rows) == 1
        assert kbdn_rows[0]["source"] == "osm_fbo_seed"

        # Admin edits email, phone, and website on Skyservice Bend
        store.update_fbo(
            kbdn_rows[0]["id"],
            email="verified-manager@skyservice-fbo.aero",
            phone="541-388-9999",
            website="https://verified.skyservice.example.com",
        )

        # Second seed with different OSM contacts MUST NOT overwrite existing non-empty fields,
        # while filling blank website on CYKA cleanly!
        matches_v2 = [
            {
                "icao": "KBDN",
                "name": "Skyservice Bend",
                "phone": "541-000-0000",
                "website": "https://stale-osm.example.com",
                "email": "stale-osm@skyservice-fbo.aero",
                "dist_nm": 0.12,
                "osm_id": "node/1001",
                "source": "osm_fbo_seed",
            },
            {
                "icao": "CYKA",
                "name": "Kamloops Aero Fuel Services",
                "phone": "250-999-9999",  # existing non-empty phone must be preserved
                "website": "https://kamloopsaero.example.ca",  # previously empty -> filled
                "email": "",
                "dist_nm": 0.25,
                "osm_id": "way/2003",
                "source": "osm_fbo_seed",
            },
        ]
        res2 = seed_osm_fbo_matches(matches_v2, db_path=db_path)
        assert res2["inserted"] == 0
        assert res2["updated"] == 1
        assert res2["skipped"] == 1
        assert res2["total_fbos"] == 2

        kbdn_after = store.get_fbos_for_icao("KBDN")[0]
        assert kbdn_after["email"] == "verified-manager@skyservice-fbo.aero"
        assert kbdn_after["phone"] == "541-388-9999"
        assert kbdn_after["website"] == "https://verified.skyservice.example.com"

        cyka_after = store.get_fbos_for_icao("CYKA")[0]
        assert cyka_after["phone"] == "250-555-0188"
        assert cyka_after["website"] == "https://kamloopsaero.example.ca"

        # Third identical seed is 100% idempotent (0 inserted, 0 updated, 2 skipped)
        res3 = seed_osm_fbo_matches(matches_v2, db_path=db_path)
        assert res3["inserted"] == 0
        assert res3["updated"] == 0
        assert res3["skipped"] == 2

        # Zero outreach emails logged
        conn = sqlite3.connect(db_path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM fbo_outreach_log").fetchone()[0] == 0
        finally:
            conn.close()

    def test_fetch_osm_fbos_skips_network_under_pytest_and_select_targets(self, monkeypatch):
        def _forbid_network(*_args, **_kwargs):
            raise AssertionError("Outbound network call must never occur during offline tests")

        monkeypatch.setattr("urllib.request.urlopen", _forbid_network)

        sample_airports = [
            {"icao": "KBDN", "country": "US", "faa_reports_fuel": True, "fbos": [], "lat": 44.09, "lon": -121.20},
            {"icao": "KNOF", "country": "US", "faa_reports_fuel": False, "fbos": [], "lat": 44.10, "lon": -121.30},
            {"icao": "KSQL", "country": "US", "faa_reports_fuel": True, "fbos": [{"name": "Rabbit"}], "lat": 37.51, "lon": -122.25},
            {"icao": "CYKA", "country": "CA", "no_fuel_reported": False, "fbos": [], "lat": 50.70, "lon": -120.44},
            {"icao": "CYXX", "country": "CA", "no_fuel_reported": False, "fbos": [{"name": "Abbotsford"}], "lat": 49.02, "lon": -122.36},
        ]

        targets = select_target_airports_for_osm_enrichment(sample_airports, limit=10)
        assert [t["icao"] for t in targets] == ["KBDN", "CYKA"]

        assert fetch_osm_fbos_for_airports(targets, allow_network=True) == []
        assert fetch_osm_fbos_for_airports(targets, allow_network=False) == []


# ============================================================================
# 5. Frontend HTML / JS / CSS / SW Smoke Check (v4.14.0 & Strict CSP)
# ============================================================================


class TestPhaseH2FrontendSmoke:
    def test_v4_14_0_assets_quickpicks_faa_remarks_and_strict_csp(self):
        from app import app as flask_app

        flask_app.config["TESTING"] = True
        with flask_app.test_client() as client:
            resp = client.get("/")
            assert resp.status_code == 200
            html = resp.get_data(as_text=True)

            assert "/manifest.webmanifest?v=4.15.0" in html
            assert "/static/css/style.css?v=4.15.0" in html
            assert "/static/js/duo_init.js?v=4.15.0" in html
            assert "/static/js/app.js?v=4.15.0" in html
            assert "/static/js/duo_layout.js?v=4.15.0" in html
            assert "og-card.png?v=4.15.0" in html

            # Strict CSP: zero inline JS event handlers and zero inline <script> blocks
            inline_handlers = re.findall(
                r"\bon(?:click|change|input|submit|load|error|focus|blur|keydown|keyup|mouseover|mouseout|mousedown|mouseup)\s*=",
                html,
                flags=re.IGNORECASE,
            )
            assert inline_handlers == []
            inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html, flags=re.IGNORECASE)
            assert inline_scripts == []

            r_sw = client.get("/sw.js")
            assert r_sw.status_code == 200
            assert "4.15.0" in r_sw.get_data(as_text=True)
            assert "Network-first with offline cache fallback" in r_sw.get_data(as_text=True)

        app_js = open(os.path.join(PROJECT_ROOT, "static", "js", "app.js"), "r", encoding="utf-8").read()
        assert "report-fbo-quickpicks" in app_js
        assert "report-fbo-chip" in app_js
        assert "data-pick-fbo" in app_js
        assert "faa-fuel-remarks-note" in app_js
        assert "faa_fuel_types" in app_js
        assert "Price Unknown" in app_js

        style_css = open(os.path.join(PROJECT_ROOT, "static", "css", "style.css"), "r", encoding="utf-8").read()
        assert ".report-fbo-quickpicks" in style_css
        assert ".report-fbo-chip" in style_css
        assert ".faa-fuel-remarks-note" in style_css
        assert "prevBestPrice" in app_js

    def test_cross_worker_summary_freshness_detects_pilot_reports_and_peer_disk_write(
        self, tmp_path, monkeypatch
    ):
        """v4.14.2: Pilot reports advance freshness ts and peer-worker disk summary writes reload cleanly."""
        import time as _time
        from aerofuel import core

        env = _setup_isolated_h2_env(tmp_path, monkeypatch)
        try:
            # Build initial summary (KBDN has no best_price yet)
            raw1, _gz1, etag1 = core.get_summary_catalog_bundle(
                directory=env["data_dir"], force_reload=True, allow_stale=False
            )
            by_i1 = {a["icao"]: a for a in json.loads(raw1.decode("utf-8"))["airports"]}
            assert by_i1["KBDN"].get("best_price") is None
            ts_before = core._get_latest_fuel_cache_timestamp(env["data_dir"])

            # Pilot report on KBDN advances _get_latest_fuel_cache_timestamp()
            _time.sleep(0.02)
            env["pilots"].submit_report(
                icao="KBDN",
                fuel_type="100LL",
                service_type="Self-Serve",
                price=6.55,
                fbo_name="Skyservice Bend",
                ip="198.51.100.88",
                is_admin=True,
            )
            ts_after = core._get_latest_fuel_cache_timestamp(env["data_dir"])
            assert ts_after > ts_before

            # Simulate a peer Gunicorn worker writing a fresher airports_summary.json to disk
            summary_file = os.path.join(env["data_dir"], "airports_summary.json")
            peer_payload = json.loads(raw1.decode("utf-8"))
            for a in peer_payload["airports"]:
                if a["icao"] == "KBDN":
                    a["best_price"] = 6.55
                    a["has_pilot_reports"] = True
            peer_bytes = json.dumps(peer_payload, separators=(",", ":")).encode("utf-8")
            with open(summary_file, "wb") as fh:
                fh.write(peer_bytes)
            future_mtime = os.path.getmtime(summary_file) + 5.0
            os.utime(summary_file, (future_mtime, future_mtime))

            # Force cross-process poll window open -> worker immediately reloads peer file from disk
            monkeypatch.setattr(core, "_summary_freshness_checked_at", 0.0)
            raw2, _gz2, etag2 = core.get_summary_catalog_bundle(
                directory=env["data_dir"], force_reload=False, allow_stale=True
            )
            assert etag2 != etag1
            by_i2 = {a["icao"]: a for a in json.loads(raw2.decode("utf-8"))["airports"]}
            assert by_i2["KBDN"]["best_price"] == 6.55
            assert by_i2["KBDN"]["has_pilot_reports"] is True
        finally:
            env["restore"]()
