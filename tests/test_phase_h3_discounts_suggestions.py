#!/usr/bin/env python3
"""Offline test suite for Phase H3 (v4.15.0) — Fuel Brands, Manual Fuel Discounts &
Community FBO Suggestions:
1. TestFuelProgramsAndDirectory: derive_programs_from_brand(), normalize_fuel_programs(),
   fbos.programs_json persistence & auto-derivation, /api/airports & /api/airport/<ICAO>
   exposing brand & programs without leaking email.
2. TestDiscountPreferencesValidation: auth.py fuel_discounts & airport_discounts
   (flat $/gal & pct %, bare-number coercion, bounds enforcement, max 25 airports,
   persistence via /api/account/preferences).
3. TestRouterManualDiscounts: local_router.py compute_local_route() & POST /api/route/plan
   with program_discounts & airport_discounts, precedence (What-If > Per-Airport > Best Program),
   multi-FBO cheapest-net selection, stop discount annotations, and LRU cache isolation.
4. TestCommunityFboSuggestionsWorkflow: POST /api/airports/<icao>/suggest-fbo auth/verified
   enforcement (401/403), valid submit (201), admin GET /api/admin/fbo-suggestions,
   POST .../approve (creates FBO with source="pilot_suggestion", refreshes airport known_fbos
   & programs, returns updated counts), POST .../reject, and strict non-admin 403 enforcement.
5. TestPhaseH3FrontendSmoke: v4.15.0 assets, /sw.js, strict CSP (zero inline JS/handlers in
   index.html, admin_fbos.html, fbo_update.html), discount UI hooks, + Suggest FBO hooks,
   FBO portal program checkboxes, and Suggestions admin UI hooks.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from typing import Any, Dict, List

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


# ============================================================================
# Shared Isolated Test Environment Helper (100% Offline, Zero Network)
# ============================================================================


def _build_synthetic_h3_airports() -> List[Dict[str, Any]]:
    """Synthetic 3-airport corridor (KSQL -> KMID -> KDEN) plus unpriced KBDN."""
    return [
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
            "faa_fuel_types": ["100LL", "Jet-A"],
            "no_fuel_reported": False,
            "runway_length_ft": 2621,
            "runways": [{"id": "12/30", "length": 2621, "surface": "Asphalt", "lighted": True}],
            "fbos": [],
        },
        {
            "icao": "KMID",
            "faa": "MID",
            "name": "Midway Regional Airport",
            "city": "Midway",
            "state": "NV",
            "country": "US",
            "lat": 39.0000,
            "lon": -114.5000,
            "facility_type": "public",
            "is_private": False,
            "faa_reports_fuel": True,
            "faa_fuel_types": ["100LL", "Jet-A"],
            "no_fuel_reported": False,
            "runway_length_ft": 6000,
            "runways": [{"id": "18/36", "length": 6000, "surface": "Asphalt", "lighted": True}],
            "fbos": [],
        },
        {
            "icao": "KDEN",
            "faa": "DEN",
            "name": "Denver Test Airport",
            "city": "Denver",
            "state": "CO",
            "country": "US",
            "lat": 39.8561,
            "lon": -104.6737,
            "facility_type": "public",
            "is_private": False,
            "faa_reports_fuel": True,
            "faa_fuel_types": ["100LL", "Jet-A"],
            "no_fuel_reported": False,
            "runway_length_ft": 10000,
            "runways": [{"id": "16/34", "length": 10000, "surface": "Asphalt", "lighted": True}],
            "fbos": [],
        },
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
            "no_fuel_reported": False,
            "runway_length_ft": 5200,
            "runways": [{"id": "16/34", "length": 5200, "surface": "Asphalt", "lighted": True}],
            "fbos": [],
        },
    ]


def _setup_isolated_h3_env(tmp_path, monkeypatch):
    """Wire isolated SQLite stores and synthetic airports into core & routes."""
    from aerofuel import core, fetch_fuel_data, routes
    from aerofuel.airnav_client import AirNavClient
    from aerofuel.airnav_guard import AirNavGuard
    from aerofuel.auth import AuthStore
    from aerofuel.ca_fuel_feed import CanadaFuelStore
    from aerofuel.cache_warmer import AirNavCacheWarmer
    from aerofuel.fbo_comments import FBOCommentStore
    from aerofuel.fbo_directory import FBODirectoryStore
    from aerofuel.feedback import FeedbackStore
    from aerofuel.fx import FXStore
    from aerofuel.local_router import clear_route_plan_cache
    from aerofuel.pilot_reports import PilotReportStore
    from aerofuel.price_intelligence import PriceIntelligenceStore

    data_dir = tmp_path / "h3_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = str(data_dir / "aerofuel.db")

    monkeypatch.setattr(fetch_fuel_data, "build_dataset", _build_synthetic_h3_airports)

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

    # Seed priced AirNav cache for KSQL, KMID (multi-FBO), and KDEN; KBDN remains unpriced
    an.save_to_cache(
        "KSQL",
        {
            "icao": "KSQL",
            "faa": "SQL",
            "best_price": 7.00,
            "primary_fuel": "100LL",
            "fuels_available": ["100LL"],
            "fbos": [
                {
                    "name": "Rabbit Aviation",
                    "brand": "Phillips 66",
                    "phone": "650-555-0100",
                    "fuels": {
                        "100LL_SS": {
                            "type": "100LL",
                            "service": "Self-Serve",
                            "label": "100LL Avgas (Self-Serve)",
                            "price": 7.00,
                        }
                    },
                }
            ],
        },
    )
    an.save_to_cache(
        "KMID",
        {
            "icao": "KMID",
            "faa": "MID",
            "best_price": 6.00,
            "primary_fuel": "100LL",
            "fuels_available": ["100LL"],
            "fbos": [
                {
                    "name": "Midway Independent Pump",
                    "brand": "Independent",
                    "phone": "775-555-0111",
                    "fuels": {
                        "100LL_SS": {
                            "type": "100LL",
                            "service": "Self-Serve",
                            "label": "100LL Avgas (Self-Serve)",
                            "price": 6.00,
                        }
                    },
                },
                {
                    "name": "Midway Avfuel Jet Center",
                    "brand": "Avfuel",
                    "phone": "775-555-0122",
                    "fuels": {
                        "100LL_FS": {
                            "type": "100LL",
                            "service": "Full-Serve",
                            "label": "100LL Avgas (Full-Serve)",
                            "price": 6.20,
                        }
                    },
                },
            ],
        },
    )
    an.save_to_cache(
        "KDEN",
        {
            "icao": "KDEN",
            "faa": "DEN",
            "best_price": 7.50,
            "primary_fuel": "100LL",
            "fuels_available": ["100LL"],
            "fbos": [
                {
                    "name": "Denver Titan Aviation",
                    "brand": "Titan",
                    "phone": "303-555-0144",
                    "fuels": {
                        "100LL_FS": {
                            "type": "100LL",
                            "service": "Full-Serve",
                            "label": "100LL Avgas (Full-Serve)",
                            "price": 7.50,
                        }
                    },
                }
            ],
        },
    )

    # Seed directory FBO with brand + explicit programs + private email (must NEVER leak!)
    fbo_dir.upsert_fbo(
        icao="KSQL",
        name="Rabbit Aviation",
        brand="Phillips 66",
        programs=["phillips66", "caa"],
        phone="650-555-0100",
        email="private-ops@rabbit-fbo.aero",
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
    clear_route_plan_cache()

    def restore():
        clear_route_plan_cache()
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
        "auth": auth,
        "fbo_dir": fbo_dir,
        "airnav": an,
        "pilots": pilots,
        "restore": restore,
    }


def _register_pilot(client, auth_store, email: str, ip: str, *, verify: bool = True) -> Dict[str, str]:
    hdrs = {"CF-Connecting-IP": ip, "X-Requested-With": "XMLHttpRequest"}
    r_reg = client.post(
        "/api/auth/register",
        json={"email": email, "password": "StrongPassword123!"},
        headers=hdrs,
    )
    assert r_reg.status_code in (200, 201), r_reg.get_data(as_text=True)
    if verify:
        vcode = auth_store.create_verification_code(email, ip=ip, purpose="verify")["code"]
        r_ver = client.post(
            "/api/auth/verify-code",
            json={"email": email, "code": vcode},
            headers=hdrs,
        )
        assert r_ver.status_code == 200, r_ver.get_data(as_text=True)
    return hdrs


# ============================================================================
# 1. Fuel Programs Normalization & FBO Directory Persistence / Public Exposure
# ============================================================================


class TestFuelProgramsAndDirectory:
    def test_derive_programs_from_brand_and_normalize_fuel_programs(self):
        from aerofuel.fbo_directory import (
            CANONICAL_FUEL_PROGRAMS,
            FUEL_PROGRAM_LABELS,
            derive_programs_from_brand,
            normalize_fuel_programs,
        )

        assert CANONICAL_FUEL_PROGRAMS == (
            "avfuel",
            "titan",
            "phillips66",
            "worldfuel",
            "aeg",
            "shell",
            "caa",
        )
        assert FUEL_PROGRAM_LABELS["avfuel"] == "Avfuel"
        assert FUEL_PROGRAM_LABELS["phillips66"] == "Phillips 66"
        assert FUEL_PROGRAM_LABELS["caa"] == "CAA Preferred"

        # Case-insensitive brand derivation
        assert derive_programs_from_brand("Avfuel") == ["avfuel"]
        assert derive_programs_from_brand("AVFUEL") == ["avfuel"]
        assert derive_programs_from_brand("Titan Aviation Fuels") == ["titan"]
        assert derive_programs_from_brand("Phillips 66") == ["phillips66"]
        assert derive_programs_from_brand("phillips66") == ["phillips66"]
        assert derive_programs_from_brand("World Fuel Services") == ["worldfuel"]
        assert derive_programs_from_brand("Ascent") == ["worldfuel"]
        assert derive_programs_from_brand("AEG Fuels") == ["aeg"]
        assert derive_programs_from_brand("Shell Aviation") == ["shell"]
        assert derive_programs_from_brand("CAA Preferred") == ["caa"]
        assert derive_programs_from_brand("Independent") == []
        assert derive_programs_from_brand("") == []

        # normalize_fuel_programs handles list, set, comma-string, JSON-string, canonical order + brand merge
        assert normalize_fuel_programs(["caa", "Avfuel", "unknown_prog", "avfuel"]) == [
            "avfuel",
            "caa",
        ]
        assert normalize_fuel_programs("Shell, Phillips 66, titan") == [
            "titan",
            "phillips66",
            "shell",
        ]
        assert normalize_fuel_programs('["aeg", "worldfuel"]', brand="Avfuel") == [
            "avfuel",
            "worldfuel",
            "aeg",
        ]
        assert normalize_fuel_programs(None, brand="Phillips 66") == ["phillips66"]

    def test_fbo_directory_programs_json_persistence_and_auto_derivation(self, tmp_path):
        from aerofuel.fbo_directory import FBODirectoryStore

        db_path = str(tmp_path / "fbo_programs.db")
        store = FBODirectoryStore(db_path)

        # Verify programs_json column exists in SQLite schema
        conn = sqlite3.connect(db_path)
        try:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(fbos)").fetchall()}
            assert "programs_json" in cols
        finally:
            conn.close()

        # Upsert with brand only -> auto-derives programs
        fbo = store.upsert_fbo(
            icao="KSQL",
            name="West Bay Jet",
            brand="Avfuel",
            email="secret@westbayjet.aero",
            phone="650-555-0199",
        )
        assert fbo["programs"] == ["avfuel"]

        # Update with explicit programs -> persisted & returned in canonical order
        updated = store.update_fbo(fbo["id"], programs=["caa", "avfuel", "worldfuel"])
        assert updated is not None
        assert updated["programs"] == ["avfuel", "worldfuel", "caa"]

        fetched = store.get_fbo(fbo["id"])
        assert fetched is not None
        assert fetched["programs"] == ["avfuel", "worldfuel", "caa"]

        # Public helpers expose brand & programs but NEVER email
        pub_map = store.get_public_contacts_for_icao("KSQL")
        assert pub_map
        entry = next(iter(pub_map.values()))
        assert entry["programs"] == ["avfuel", "worldfuel", "caa"]
        assert "email" not in entry

    def test_public_airports_and_airport_details_expose_brand_and_programs_without_email(
        self, tmp_path, monkeypatch
    ):
        from aerofuel import core
        from app import app as flask_app

        assert core.CATALOG_SCHEMA_VERSION == "3.10.0"

        env = _setup_isolated_h3_env(tmp_path, monkeypatch)
        try:
            flask_app.config["TESTING"] = True
            with flask_app.test_client() as client:
                # 1. GET /api/airport/KSQL -> Rabbit Aviation exposes brand + merged directory programs (phillips66, caa)
                r_detail = client.get("/api/airport/KSQL")
                assert r_detail.status_code == 200
                raw_detail = r_detail.get_data(as_text=True)
                assert "private-ops@rabbit-fbo.aero" not in raw_detail
                payload = r_detail.get_json()
                apt = payload.get("airport") or payload
                rabbit = next(f for f in apt["fbos"] if f["name"] == "Rabbit Aviation")
                assert rabbit.get("brand") == "Phillips 66"
                assert "phillips66" in (rabbit.get("programs") or [])
                assert "caa" in (rabbit.get("programs") or [])
                assert "email" not in rabbit

                # 2. GET /api/airports summary -> exposes compact brand & programs on FBOs, zero emails
                r_sum = client.get("/api/airports")
                assert r_sum.status_code == 200
                raw_sum = r_sum.get_data(as_text=True)
                assert "private-ops@rabbit-fbo.aero" not in raw_sum
                by_icao = {a["icao"]: a for a in r_sum.get_json()["airports"]}

                ksql_fbos = by_icao["KSQL"]["fbos"]
                assert ksql_fbos[0].get("brand") == "Phillips 66"
                assert "phillips66" in (ksql_fbos[0].get("programs") or [])
                assert "caa" in (ksql_fbos[0].get("programs") or [])

                kmid_fbos = by_icao["KMID"]["fbos"]
                avf = next(f for f in kmid_fbos if f["name"] == "Midway Avfuel Jet Center")
                assert avf.get("brand") == "Avfuel"
                assert avf.get("programs") == ["avfuel"]
                ind = next(f for f in kmid_fbos if f["name"] == "Midway Independent Pump")
                assert not ind.get("programs")
        finally:
            env["restore"]()


# ============================================================================
# 2. Personal Fuel Discount Preferences Validation & API Persistence
# ============================================================================


class TestDiscountPreferencesValidation:
    def test_auth_discount_rule_normalization_bounds_and_max_25_airports(self):
        from aerofuel.auth import (
            default_user_preferences,
            normalize_airport_discounts,
            normalize_discount_rule,
            normalize_fuel_discounts,
            validate_and_merge_preferences,
        )

        # Default preferences include empty discount maps
        defaults = default_user_preferences()
        assert defaults["fuel_discounts"] == {}
        assert defaults["airport_discounts"] == {}

        # Flat, pct, bare-number coercion, and clear/zero behavior
        assert normalize_discount_rule({"type": "flat", "value": 0.354}) == {
            "type": "flat",
            "value": 0.35,
        }
        assert normalize_discount_rule({"type": "pct", "value": 5.26}) == {
            "type": "pct",
            "value": 5.3,
        }
        assert normalize_discount_rule(0.25) == {"type": "flat", "value": 0.25}
        assert normalize_discount_rule(0) is None
        assert normalize_discount_rule(None) is None
        assert normalize_discount_rule("") is None

        # Bounds enforcement via strict validate_and_merge_preferences
        ok, msg, merged = validate_and_merge_preferences(
            defaults,
            {
                "fuel_discounts": {
                    "avfuel": {"type": "flat", "value": 0.30},
                    "phillips66": {"type": "pct", "value": 5.0},
                    "titan": 0.15,
                },
                "airport_discounts": {
                    "ksql": {"type": "flat", "value": 0.40},
                    "e16": {"type": "pct", "value": 4.5},
                },
            },
        )
        assert ok, msg
        assert merged is not None
        assert merged["fuel_discounts"] == {
            "avfuel": {"type": "flat", "value": 0.30},
            "titan": {"type": "flat", "value": 0.15},
            "phillips66": {"type": "pct", "value": 5.0},
        }
        assert merged["airport_discounts"] == {
            "KSQL": {"type": "flat", "value": 0.40},
            "E16": {"type": "pct", "value": 4.5},
        }

        # Omitting discount keys preserves existing saved discounts
        ok_keep, _, merged_keep = validate_and_merge_preferences(
            merged, {"min_runway": 3000}
        )
        assert ok_keep and merged_keep is not None
        assert merged_keep["fuel_discounts"] == merged["fuel_discounts"]
        assert merged_keep["airport_discounts"] == merged["airport_discounts"]

        # camelCase aliases work cleanly
        ok_camel, _, merged_camel = validate_and_merge_preferences(
            defaults,
            {
                "fuelDiscounts": {"shell": {"type": "flat", "value": 0.20}},
                "airportDiscounts": {"KBDN": {"type": "pct", "value": 3.0}},
            },
        )
        assert ok_camel and merged_camel is not None
        assert merged_camel["fuel_discounts"] == {"shell": {"type": "flat", "value": 0.20}}
        assert merged_camel["airport_discounts"] == {"KBDN": {"type": "pct", "value": 3.0}}

        # Invalid flat (> $5.00), invalid pct (> 50% or < 0.5%), unknown program rejected
        bad_payloads = [
            {"fuel_discounts": {"avfuel": {"type": "flat", "value": 5.50}}},
            {"fuel_discounts": {"avfuel": {"type": "flat", "value": -0.20}}},
            {"fuel_discounts": {"avfuel": {"type": "pct", "value": 60.0}}},
            {"fuel_discounts": {"avfuel": {"type": "pct", "value": 0.1}}},
            {"fuel_discounts": {"not_a_brand": {"type": "flat", "value": 0.25}}},
            {"airport_discounts": {"INVALID_LONG_CODE": {"type": "flat", "value": 0.25}}},
        ]
        for bad in bad_payloads:
            ok_bad, _err, _res = validate_and_merge_preferences(defaults, bad)
            assert ok_bad is False, f"Expected validation failure for {bad}"

        # Max 25 airports cap enforced
        too_many_airports = {f"K{i:03d}": {"type": "flat", "value": 0.25} for i in range(26)}
        ok_26, _err_26, _ = validate_and_merge_preferences(
            defaults, {"airport_discounts": too_many_airports}
        )
        assert ok_26 is False

        # Direct normalizer helpers cap & sanitize cleanly
        norm_airports = normalize_airport_discounts(too_many_airports)
        assert len(norm_airports) <= 25
        assert normalize_fuel_discounts({"Avfuel": 0.20, "bogus": 0.50}) == {
            "avfuel": {"type": "flat", "value": 0.20}
        }

    def test_discount_preferences_persist_via_account_api(self, tmp_path, monkeypatch):
        from app import app as flask_app

        env = _setup_isolated_h3_env(tmp_path, monkeypatch)
        try:
            flask_app.config["TESTING"] = True
            with flask_app.test_client() as client:
                hdrs = _register_pilot(
                    client, env["auth"], "discounts.pilot@avgas-pilot.org", "198.51.100.61"
                )

                # Save fuel_discounts and airport_discounts via PATCH /api/account/preferences
                r_save = client.patch(
                    "/api/account/preferences",
                    json={
                        "fuel_discounts": {
                            "avfuel": {"type": "flat", "value": 0.35},
                            "phillips66": {"type": "pct", "value": 4.0},
                        },
                        "airport_discounts": {
                            "KSQL": {"type": "flat", "value": 0.50},
                        },
                    },
                    headers=hdrs,
                )
                assert r_save.status_code == 200, r_save.get_data(as_text=True)
                saved_prefs = r_save.get_json()["user"]["preferences"]
                assert saved_prefs["fuel_discounts"]["avfuel"] == {"type": "flat", "value": 0.35}
                assert saved_prefs["fuel_discounts"]["phillips66"] == {"type": "pct", "value": 4.0}
                assert saved_prefs["airport_discounts"]["KSQL"] == {"type": "flat", "value": 0.50}

                # Read back via GET /api/account/profile (and /api/account/preferences if GET supported)
                r_prof = client.get("/api/account/profile", headers=hdrs)
                assert r_prof.status_code == 200
                prof_prefs = r_prof.get_json()["user"]["preferences"]
                assert prof_prefs["fuel_discounts"] == saved_prefs["fuel_discounts"]
                assert prof_prefs["airport_discounts"] == saved_prefs["airport_discounts"]
        finally:
            env["restore"]()


# ============================================================================
# 3. Local Router & /api/route/plan Manual Discounts + Precedence + Cache Isolation
# ============================================================================


class TestRouterManualDiscounts:
    def _route_catalog(self) -> List[Dict[str, Any]]:
        """Direct in-memory 3-airport corridor for deterministic router unit tests."""
        return [
            {
                "icao": "KSQL",
                "faa": "SQL",
                "name": "San Carlos Airport",
                "city": "San Carlos",
                "state": "CA",
                "country": "US",
                "lat": 37.5119,
                "lon": -122.2495,
                "runway_length_ft": 2621,
                "runways": [{"id": "12/30", "length": 2621, "surface": "Asphalt", "lighted": True}],
                "best_price": 7.00,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
                "fbos": [
                    {
                        "name": "Rabbit Aviation",
                        "brand": "Phillips 66",
                        "programs": ["phillips66"],
                        "fuels": {
                            "100LL_SS": {
                                "type": "100LL",
                                "service": "Self-Serve",
                                "price": 7.00,
                            }
                        },
                    }
                ],
            },
            {
                "icao": "KMID",
                "faa": "MID",
                "name": "Midway Regional Airport",
                "city": "Midway",
                "state": "NV",
                "country": "US",
                "lat": 39.0000,
                "lon": -114.5000,
                "runway_length_ft": 6000,
                "runways": [{"id": "18/36", "length": 6000, "surface": "Asphalt", "lighted": True}],
                "best_price": 6.00,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
                "fbos": [
                    {
                        "name": "Midway Independent Pump",
                        "brand": "Independent",
                        "programs": [],
                        "fuels": {
                            "100LL_SS": {
                                "type": "100LL",
                                "service": "Self-Serve",
                                "price": 6.00,
                            }
                        },
                    },
                    {
                        "name": "Midway Avfuel Jet Center",
                        "brand": "Avfuel",
                        "programs": ["avfuel"],
                        "fuels": {
                            "100LL_FS": {
                                "type": "100LL",
                                "service": "Full-Serve",
                                "price": 6.20,
                            }
                        },
                    },
                ],
            },
            {
                "icao": "KDEN",
                "faa": "DEN",
                "name": "Denver Test Airport",
                "city": "Denver",
                "state": "CO",
                "country": "US",
                "lat": 39.8561,
                "lon": -104.6737,
                "runway_length_ft": 10000,
                "runways": [{"id": "16/34", "length": 10000, "surface": "Asphalt", "lighted": True}],
                "best_price": 7.50,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
                "fbos": [
                    {
                        "name": "Denver Titan Aviation",
                        "brand": "Titan",
                        "programs": ["titan"],
                        "fuels": {
                            "100LL_FS": {
                                "type": "100LL",
                                "service": "Full-Serve",
                                "price": 7.50,
                            }
                        },
                    }
                ],
            },
        ]

    def _find_stop(self, route_res: Dict[str, Any], icao: str) -> Dict[str, Any]:
        for s in route_res.get("stops") or []:
            code = str(s.get("airport_code") or s.get("icao") or "").upper()
            if code == icao.upper():
                return s
        raise AssertionError(f"Stop {icao} not found in stops: {route_res.get('stops')}")

    def test_program_airport_discounts_multi_fbo_precedence_and_cache_isolation(self):
        from aerofuel.local_router import clear_route_plan_cache, compute_local_route

        clear_route_plan_cache()
        catalog = self._route_catalog()
        origin, mid, dest = catalog[0], catalog[1], catalog[2]

        base_kwargs = dict(
            origin_apt=origin,
            dest_apt=dest,
            catalog_airports=catalog,
            fuel_type="100LL",
            service_type="any",
            usable_gal=55.0,
            start_gal=55.0,
            gph=10.0,
            tas_kts=140.0,
            reserve_min=45.0,
            avoid_terrain=False,
            avoid_restricted=False,
        )

        # 1. Program discount (flat $0.50 off Avfuel) -> at KMID, Avfuel FBO ($6.20 - $0.50 = $5.70)
        #    beats Independent FBO ($6.00)! And pct discount (10% off Titan) discounts KDEN ($7.50 -> $6.75).
        res_prog = compute_local_route(
            **base_kwargs,
            program_discounts={
                "avfuel": {"type": "flat", "value": 0.50},
                "titan": {"type": "pct", "value": 10.0},
            },
        )
        assert res_prog["success"] is True
        assert res_prog.get("discounts_active") is True

        kmid_stop = self._find_stop(res_prog, "KMID")
        assert kmid_stop["price_num"] == pytest.approx(5.70, abs=0.01)
        assert kmid_stop["retail_price"] == pytest.approx(6.20, abs=0.01)
        assert kmid_stop["discount_applied"] == pytest.approx(0.50, abs=0.01)
        assert kmid_stop["discount_scope"] == "program"
        assert "Avfuel" in (kmid_stop.get("discount_label") or "")

        kden_stop = self._find_stop(res_prog, "KDEN")
        assert kden_stop["price_num"] == pytest.approx(6.75, abs=0.01)
        assert kden_stop["retail_price"] == pytest.approx(7.50, abs=0.01)
        assert kden_stop["discount_applied"] == pytest.approx(0.75, abs=0.01)
        assert kden_stop["discount_scope"] == "program"
        assert "Titan" in (kden_stop.get("discount_label") or "")

        # 2. LRU Cache Isolation: immediate un-discounted call MUST get retail $6.00 at KMID & $7.50 at KDEN!
        res_clean = compute_local_route(**base_kwargs)
        assert res_clean["success"] is True
        assert not res_clean.get("discounts_active")
        kmid_clean = self._find_stop(res_clean, "KMID")
        assert kmid_clean["price_num"] == pytest.approx(6.00, abs=0.01)
        assert not kmid_clean.get("discount_applied")
        kden_clean = self._find_stop(res_clean, "KDEN")
        assert kden_clean["price_num"] == pytest.approx(7.50, abs=0.01)
        assert not kden_clean.get("discount_applied")

        # 3. Precedence: Per-Airport beats Global Program (NO double-stacking!)
        #    KMID lowest retail is $6.00; Per-Airport $0.40 off -> $5.60 (airport scope, NOT stacked with Avfuel)
        res_apt = compute_local_route(
            **base_kwargs,
            program_discounts={"avfuel": {"type": "flat", "value": 0.50}},
            airport_discounts={"KMID": {"type": "flat", "value": 0.40}},
        )
        assert res_apt["success"] is True
        kmid_apt = self._find_stop(res_apt, "KMID")
        assert kmid_apt["price_num"] == pytest.approx(5.60, abs=0.01)
        assert kmid_apt["retail_price"] == pytest.approx(6.00, abs=0.01)
        assert kmid_apt["discount_applied"] == pytest.approx(0.40, abs=0.01)
        assert kmid_apt["discount_scope"] == "airport"
        assert "Airport" in (kmid_apt.get("discount_label") or "")

        # 4. Precedence: What-If Override beats BOTH Per-Airport & Global Program!
        res_whatif = compute_local_route(
            **base_kwargs,
            price_overrides={"KMID": 4.99},
            program_discounts={"avfuel": {"type": "flat", "value": 0.50}},
            airport_discounts={"KMID": {"type": "flat", "value": 0.40}},
        )
        assert res_whatif["success"] is True
        kmid_wi = self._find_stop(res_whatif, "KMID")
        assert kmid_wi["price_num"] == pytest.approx(4.99, abs=0.01)
        assert not kmid_wi.get("discount_applied")

        # 5. Program fuel_type scoping: Jet-A-only Avfuel discount must NOT apply to 100LL,
        #    while a 100LL-scoped Avfuel discount DOES apply to 100LL!
        res_jeta_only = compute_local_route(
            **base_kwargs,
            program_discounts={"avfuel": {"type": "flat", "value": 1.00, "fuel_type": "Jet-A"}},
        )
        assert res_jeta_only["success"] is True
        kmid_jeta_only = self._find_stop(res_jeta_only, "KMID")
        assert kmid_jeta_only["price_num"] == pytest.approx(6.00, abs=0.01)
        assert not kmid_jeta_only.get("discount_applied")

        res_100ll_only = compute_local_route(
            **base_kwargs,
            program_discounts={"avfuel": {"type": "flat", "value": 0.50, "fuel_type": "100LL"}},
        )
        assert res_100ll_only["success"] is True
        kmid_100ll_only = self._find_stop(res_100ll_only, "KMID")
        assert kmid_100ll_only["price_num"] == pytest.approx(5.70, abs=0.01)
        assert kmid_100ll_only["discount_applied"] == pytest.approx(0.50, abs=0.01)

    def test_route_plan_api_endpoint_applies_discounts_and_isolates_cache(
        self, tmp_path, monkeypatch
    ):
        from app import app as flask_app

        env = _setup_isolated_h3_env(tmp_path, monkeypatch)
        try:
            flask_app.config["TESTING"] = True
            with flask_app.test_client() as client:
                common_body = {
                    "origin": "KSQL",
                    "destination": "KDEN",
                    "fuel_type": "100LL",
                    "service_type": "any",
                    "usable_gal": 55,
                    "start_gal": 55,
                    "gph": 10,
                    "tas_kts": 140,
                    "reserve_min": 45,
                    "avoid_terrain": False,
                    "avoid_restricted": False,
                }

                # Discounted POST /api/route/plan
                r_disc = client.post(
                    "/api/route/plan",
                    json={
                        **common_body,
                        "program_discounts": {"avfuel": {"type": "flat", "value": 0.50}},
                        "airport_discounts": {"KDEN": {"type": "pct", "value": 10.0}},
                    },
                )
                assert r_disc.status_code == 200, r_disc.get_data(as_text=True)
                d_disc = r_disc.get_json()
                assert d_disc["success"] is True
                assert d_disc.get("discounts_active") is True
                kmid = self._find_stop(d_disc, "KMID")
                assert kmid["price_num"] == pytest.approx(5.70, abs=0.01)
                assert kmid["discount_scope"] == "program"
                kden = self._find_stop(d_disc, "KDEN")
                assert kden["price_num"] == pytest.approx(6.75, abs=0.01)
                assert kden["discount_scope"] == "airport"

                # Subsequent non-discounted caller MUST NOT receive cached discounted route!
                r_plain = client.post("/api/route/plan", json=common_body)
                assert r_plain.status_code == 200
                d_plain = r_plain.get_json()
                assert d_plain["success"] is True
                assert not d_plain.get("discounts_active")
                assert self._find_stop(d_plain, "KMID")["price_num"] == pytest.approx(6.00, abs=0.01)
                assert self._find_stop(d_plain, "KDEN")["price_num"] == pytest.approx(7.50, abs=0.01)
        finally:
            env["restore"]()


# ============================================================================
# 4. Community FBO Suggestions End-to-End Workflow & Strict Admin Security
# ============================================================================


class TestCommunityFboSuggestionsWorkflow:
    def test_suggest_fbo_auth_guards_approve_refreshes_catalog_and_reject_workflow(
        self, tmp_path, monkeypatch
    ):
        from app import app as flask_app

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "h3-test-admin-secret")
        admin_hdrs = {
            "X-Auth-Proxy-Secret": "h3-test-admin-secret",
            "X-Auth-User-Role": "admin",
            "X-Requested-With": "XMLHttpRequest",
        }
        anon_hdrs = {"X-Requested-With": "XMLHttpRequest"}

        env = _setup_isolated_h3_env(tmp_path, monkeypatch)
        try:
            flask_app.config["TESTING"] = True
            with flask_app.app_context():
                c_anon = flask_app.test_client()
                c_unverified = flask_app.test_client()
                c_verified = flask_app.test_client()
                c_admin = flask_app.test_client()

                unver_hdrs = _register_pilot(
                    c_unverified,
                    env["auth"],
                    "unverified.pilot@avgas-pilot.org",
                    "198.51.100.71",
                    verify=False,
                )
                ver_hdrs = _register_pilot(
                    c_verified,
                    env["auth"],
                    "verified.pilot@avgas-pilot.org",
                    "198.51.100.72",
                    verify=True,
                )

                payload_valid = {
                    "name": "Cascade Aero Bend",
                    "brand": "Avfuel",
                    "programs": ["avfuel", "caa"],
                    "phone": "541-555-0192",
                    "website": "https://cascadeaero.avgas-pilot.org",
                    "notes": "24/7 cardlock & crew car available",
                }

                # 1. Anonymous submit -> 401
                r_anon = c_anon.post(
                    "/api/airports/KBDN/suggest-fbo",
                    json=payload_valid,
                    headers=anon_hdrs,
                )
                assert r_anon.status_code == 401

                # 2. Unverified email pilot -> rejected (401 at session guard, and 403 at explicit verified guard)
                unver_user = env["auth"].get_user_by_email("unverified.pilot@avgas-pilot.org")
                assert unver_user is not None
                with c_unverified.session_transaction() as sess:
                    sess["user_id"] = int(unver_user["id"])
                    sess["session_version"] = int(unver_user.get("session_version", 1))
                r_unver = c_unverified.post(
                    "/api/airports/KBDN/suggest-fbo",
                    json=payload_valid,
                    headers=unver_hdrs,
                )
                assert r_unver.status_code in (401, 403)
                from aerofuel import routes as _routes_mod
                with monkeypatch.context() as mp:
                    mp.setattr(
                        _routes_mod,
                        "_get_current_user",
                        lambda: {"id": int(unver_user["id"]), "email": unver_user["email"], "email_verified": False},
                    )
                    r_unver_explicit = c_unverified.post(
                        "/api/airports/KBDN/suggest-fbo",
                        json=payload_valid,
                        headers=unver_hdrs,
                    )
                    assert r_unver_explicit.status_code == 403

                # 3. Unknown airport -> 404
                r_404 = c_verified.post(
                    "/api/airports/ZZZZ/suggest-fbo",
                    json=payload_valid,
                    headers=ver_hdrs,
                )
                assert r_404.status_code == 404

                # 4. Verified pilot submits valid FBO suggestion -> 201
                r_ok = c_verified.post(
                    "/api/airports/KBDN/suggest-fbo",
                    json=payload_valid,
                    headers=ver_hdrs,
                )
                assert r_ok.status_code == 201, r_ok.get_data(as_text=True)
                assert "no-store" in (r_ok.headers.get("Cache-Control") or "").lower()
                s1 = r_ok.get_json()["suggestion"]
                assert s1["icao"] == "KBDN"
                assert s1["name"] == "Cascade Aero Bend"
                assert s1["brand"] == "Avfuel"
                assert s1["programs"] == ["avfuel", "caa"]
                assert s1["status"] == "pending"

                # Second suggestion to test rejection path
                r_ok2 = c_verified.post(
                    "/api/airports/KBDN/suggest-fbo",
                    json={"name": "Bogus Ramp Tent", "notes": "Not a real FBO"},
                    headers=ver_hdrs,
                )
                assert r_ok2.status_code == 201
                s2 = r_ok2.get_json()["suggestion"]

                # 5. Strict non-admin 401/403 enforcement on ALL admin suggestion endpoints
                for cli, h in ((c_anon, anon_hdrs), (c_verified, ver_hdrs)):
                    assert cli.get("/api/admin/fbo-suggestions", headers=h).status_code in (401, 403)
                    assert cli.post(
                        f"/api/admin/fbo-suggestions/{s1['id']}/approve",
                        json={},
                        headers=h,
                    ).status_code in (401, 403)
                    assert cli.post(
                        f"/api/admin/fbo-suggestions/{s2['id']}/reject",
                        json={},
                        headers=h,
                    ).status_code in (401, 403)

                # 6. Admin GET /api/admin/fbo-suggestions
                r_list = c_admin.get("/api/admin/fbo-suggestions?status=pending", headers=admin_hdrs)
                assert r_list.status_code == 200
                assert "no-store" in (r_list.headers.get("Cache-Control") or "").lower()
                d_list = r_list.get_json()
                assert d_list["status"] == "ok"
                assert d_list["counts"]["pending"] == 2
                assert d_list["counts"]["total"] == 2
                assert {x["id"] for x in d_list["suggestions"]} == {s1["id"], s2["id"]}

                # 7. Admin POST /api/admin/fbo-suggestions/<id>/approve
                r_app = c_admin.post(
                    f"/api/admin/fbo-suggestions/{s1['id']}/approve",
                    json={},
                    headers=admin_hdrs,
                )
                assert r_app.status_code == 200, r_app.get_data(as_text=True)
                d_app = r_app.get_json()
                assert d_app["status"] == "ok"
                assert d_app["suggestion"]["status"] == "approved"
                assert d_app["fbo"]["name"] == "Cascade Aero Bend"
                assert d_app["fbo"]["source"] == "pilot_suggestion"
                assert d_app["fbo"]["programs"] == ["avfuel", "caa"]
                assert d_app["counts"]["pending"] == 1
                assert d_app["counts"]["approved"] == 1

                # Verify FBO exists in fbo_directory with source="pilot_suggestion"
                kbdn_dir = env["fbo_dir"].get_fbos_for_icao("KBDN")
                assert any(
                    f["name"] == "Cascade Aero Bend" and f["source"] == "pilot_suggestion"
                    for f in kbdn_dir
                )

                # Verify live /api/airport/KBDN immediately shows Cascade Aero Bend in known_fbos with programs!
                r_kbdn = c_anon.get("/api/airport/KBDN")
                assert r_kbdn.status_code == 200
                apt_kbdn = r_kbdn.get_json().get("airport") or r_kbdn.get_json()
                known = apt_kbdn.get("known_fbos") or []
                hit = next((k for k in known if k.get("name") == "Cascade Aero Bend"), None)
                assert hit is not None, f"Expected Cascade Aero Bend in known_fbos, got: {known}"
                assert hit.get("programs") == ["avfuel", "caa"]
                assert "email" not in hit

                # 8. Admin POST /api/admin/fbo-suggestions/<id>/reject
                r_rej = c_admin.post(
                    f"/api/admin/fbo-suggestions/{s2['id']}/reject",
                    json={},
                    headers=admin_hdrs,
                )
                assert r_rej.status_code == 200
                d_rej = r_rej.get_json()
                assert d_rej["status"] == "ok"
                assert d_rej["suggestion"]["status"] == "rejected"
                assert d_rej["counts"]["pending"] == 0
                assert d_rej["counts"]["approved"] == 1
                assert d_rej["counts"]["rejected"] == 1

                # Rejected suggestion must NOT be added to fbo_directory
                assert all(
                    f["name"] != "Bogus Ramp Tent"
                    for f in env["fbo_dir"].get_fbos_for_icao("KBDN")
                )
        finally:
            env["restore"]()


# ============================================================================
# 5. Frontend & Console Smoke Tests (v4.15.0, Strict CSP & Phase H3 Hooks)
# ============================================================================


class TestPhaseH3FrontendSmoke:
    _INLINE_HANDLER_RE = re.compile(
        r"\bon(?:click|change|input|submit|load|error|focus|blur|keydown|keyup|mouseover|mouseout|mousedown|mouseup)\s*=",
        flags=re.IGNORECASE,
    )
    _INLINE_SCRIPT_RE = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>", flags=re.IGNORECASE)

    def _assert_strict_csp(self, html: str, label: str) -> None:
        assert self._INLINE_HANDLER_RE.findall(html) == [], f"Inline JS handler in {label}"
        assert self._INLINE_SCRIPT_RE.findall(html) == [], f"Inline <script> in {label}"

    def test_v4_15_0_assets_strict_csp_and_phase_h3_ui_hooks(self, tmp_path, monkeypatch):
        from app import app as flask_app

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "h3-smoke-admin-secret")
        admin_hdrs = {
            "X-Auth-Proxy-Secret": "h3-smoke-admin-secret",
            "X-Auth-User-Role": "admin",
        }

        env = _setup_isolated_h3_env(tmp_path, monkeypatch)
        try:
            fbo = env["fbo_dir"].get_fbos_for_icao("KSQL")[0]
            tok_info = env["fbo_dir"].create_update_token(fbo["id"])
            tok = tok_info["token"] if isinstance(tok_info, dict) else tok_info

            flask_app.config["TESTING"] = True
            with flask_app.test_client() as client:
                # 1. Main app index.html -> v4.15.0 assets & strict CSP
                r_index = client.get("/")
                assert r_index.status_code == 200
                index_html = r_index.get_data(as_text=True)
                assert "/manifest.webmanifest?v=4.15.0" in index_html
                assert "/static/css/style.css?v=4.15.0" in index_html
                assert "/static/js/duo_init.js?v=4.15.0" in index_html
                assert "/static/js/app.js?v=4.15.0" in index_html
                assert "/static/js/duo_layout.js?v=4.15.0" in index_html
                assert "og-card.png?v=4.15.0" in index_html
                self._assert_strict_csp(index_html, "index.html")

                # 2. Service worker -> v4.15.0
                r_sw = client.get("/sw.js")
                assert r_sw.status_code == 200
                assert "4.15.0" in r_sw.get_data(as_text=True)

                # 3. Full-screen Admin Console -> v4.15.0, Suggestions tab, strict CSP
                r_admin = client.get("/admin/fbos", headers=admin_hdrs)
                assert r_admin.status_code == 200
                admin_html = r_admin.get_data(as_text=True)
                assert '<span class="version-pill">v4.15.0</span>' in admin_html
                assert "/admin/assets/admin_fbos.js?v=4.15.0" in admin_html
                assert 'data-tab="suggestions"' in admin_html
                assert 'id="tab-count-suggestions"' in admin_html
                assert 'id="panel-suggestions"' in admin_html
                assert "🏢 Suggestions" in admin_html
                self._assert_strict_csp(admin_html, "admin_fbos.html")

                # 4. FBO Self-Service Portal -> v4.15.0, 7 program checkboxes pre-checked, strict CSP
                r_portal = client.get(f"/fbo/update/{tok}")
                assert r_portal.status_code == 200
                portal_html = r_portal.get_data(as_text=True)
                assert "/static/js/fbo_update.js?v=4.15.0" in portal_html
                assert "Fuel Brand / Programs Accepted" in portal_html
                for prog_key in ("avfuel", "titan", "phillips66", "worldfuel", "aeg", "shell", "caa"):
                    assert f'value="{prog_key}"' in portal_html
                # KSQL Rabbit Aviation has phillips66 & caa pre-checked
                assert 'value="phillips66" checked' in portal_html
                assert 'value="caa" checked' in portal_html
                self._assert_strict_csp(portal_html, "fbo_update.html")

            # 5. Static JS/CSS hooks for Phase H3 (Admin Console, FBO Portal, Main App)
            admin_js = open(
                os.path.join(PROJECT_ROOT, "static", "js", "admin_fbos.js"),
                "r",
                encoding="utf-8",
            ).read()
            assert "/api/admin/fbo-suggestions" in admin_js
            assert "ed-program-cb" in admin_js
            assert "tab-count-suggestions" in admin_js

            portal_js = open(
                os.path.join(PROJECT_ROOT, "static", "js", "fbo_update.js"),
                "r",
                encoding="utf-8",
            ).read()
            assert "fbo-program-checkbox" in portal_js
            assert "programs" in portal_js

            app_js = open(
                os.path.join(PROJECT_ROOT, "static", "js", "app.js"),
                "r",
                encoding="utf-8",
            ).read()
            assert "FUEL_PROGRAMS" in app_js
            assert "computePersonalDiscountForFbo" in app_js
            assert "AEROFUEL_FUEL_DISCOUNTS_V1" in app_js
            assert "program_discounts" in app_js
            assert "airport_discounts" in app_js
            assert "suggest-fbo" in app_js
            assert "/api/admin/fbo-suggestions" in app_js

            style_css = open(
                os.path.join(PROJECT_ROOT, "static", "css", "style.css"),
                "r",
                encoding="utf-8",
            ).read()
            assert ".fbo-program-chip" in style_css
            assert ".discount-applied-badge" in style_css
            assert ".retail-strike-price" in style_css
            assert ".suggest-fbo-panel" in style_css
            assert ".admin-suggestion-card" in style_css
        finally:
            env["restore"]()
