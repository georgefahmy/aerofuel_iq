#!/usr/bin/env python3
"""Offline test suite for Phase F4.3 (v4.12.0):
- normalize_via_waypoints() validation (airport & custom lat/lon, max 8 cap, bounds/sanitization)
- Segmented corridor routing in compute_local_route() (straight vs. bent route, corridor discovery,
  custom_via turning waypoints in leg_geometry & turning_waypoints, multi-waypoint ordering, empty parity)
- POST /api/route/plan integration with via_waypoints (200 valid, 400 invalid/over-limit, LRU cache separation)
- FBODirectoryStore.seed_canadian_fbo_contacts() (26 verified CA FBOs, idempotency, edit preservation, zero emails)
- Frontend HTML smoke check (v4.12.0 assets, #route-waypoints-box/#route-waypoint-input/#route-waypoints-chips, strict CSP)
"""

from __future__ import annotations

import math
import os
import re
import sqlite3
import sys
from typing import Any, Dict, List, Tuple

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from aerofuel.fbo_directory import (
    VERIFIED_CA_FBO_SEEDS,
    FBODirectoryStore,
    seed_canadian_fbo_contacts,
)
from aerofuel.local_router import (
    MAX_VIA_WAYPOINTS,
    clear_route_plan_cache,
    compute_local_route,
    normalize_via_waypoints,
)


def _make_airport(
    icao: str,
    lat: float,
    lon: float,
    *,
    price: float = 6.50,
    country: str = "US",
    name: str | None = None,
    runway_ft: int = 5000,
) -> Dict[str, Any]:
    return {
        "icao": icao,
        "faa": icao[1:] if (country == "US" and icao.startswith("K") and len(icao) == 4) else icao,
        "name": name or f"{icao} Municipal Airport",
        "city": "Testville",
        "state": "NV" if country == "US" else "BC",
        "country": country,
        "lat": lat,
        "lon": lon,
        "facility_type": "public",
        "runways": [{"length": runway_ft, "surface": "Asphalt", "lighted": True}],
        "fbos": [
            {
                "name": f"{icao} Fuel Co",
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
        ],
        "best_price": price,
        "primary_fuel": "100LL",
        "fuels_available": ["100LL"],
        "last_updated": "Today",
        "no_fuel_reported": False,
        "faa_reports_fuel": True,
    }


def _build_corridor_catalog() -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Synthetic eastbound corridor along 38.0N (~284 NM straight):
    - KAAA (38.0, -122.0) -> KBBB (38.0, -116.0)
    - KSTR (38.0, -119.0): cheap stop on straight line ($5.85)
    - KBEN (38.75, -120.5): very cheap stop ($4.75) ~45 NM north of straight line,
      sitting ~4.5 NM off the bent segment KAAA -> W1(39.35, -119.0).
    - KWPX (39.35, -119.0): airport located at the northern bend for airport-kind via tests.
    """
    kaaa = _make_airport("KAAA", 38.0, -122.0, price=7.60, name="Alpha Origin")
    kbbb = _make_airport("KBBB", 38.0, -116.0, price=7.60, name="Bravo Destination")
    kstr = _make_airport("KSTR", 38.0, -119.0, price=5.85, name="Straight Corridor Field")
    kben = _make_airport("KBEN", 38.75, -120.5, price=4.75, name="Bent Corridor Field")
    kwpx = _make_airport("KWPX", 39.35, -119.0, price=7.50, name="North Bend Airport")
    catalog = [kaaa, kbbb, kstr, kben, kwpx]
    by_icao = {a["icao"]: a for a in catalog}
    return by_icao, catalog


# ============================================================================
# 1. normalize_via_waypoints() Validation
# ============================================================================

class TestNormalizeViaWaypoints:
    def test_airport_and_custom_waypoints_sanitized_and_classified(self):
        raw = [
            {"lat": 39.3512345, "lon": -119.0123456, "label": "<b>North</b> Bend\nPass"},
            {"lat": 40.1, "lon": -118.2, "icao": " kevw "},
            {"lat": 37.5, "lon": -121.0},  # default label -> WPT3
            {"lat": 41.0, "lon": -117.0, "label": "A" * 40, "icao": "BAD-ICAO!"},
        ]
        norm = normalize_via_waypoints(raw)
        assert len(norm) == 4

        assert norm[0] == {
            "lat": 39.35123,
            "lon": -119.01235,
            "label": "North Bend Pass",
            "icao": None,
            "kind": "custom",
        }
        assert norm[1] == {
            "lat": 40.1,
            "lon": -118.2,
            "label": "KEVW",
            "icao": "KEVW",
            "kind": "airport",
        }
        assert norm[2]["label"] == "WPT3"
        assert norm[2]["kind"] == "custom"
        assert norm[2]["icao"] is None

        # Invalid ICAO ignored (falls back to custom) & label truncated to <= 24 chars
        assert norm[3]["icao"] is None
        assert norm[3]["kind"] == "custom"
        assert len(norm[3]["label"]) == 24

    def test_out_of_bounds_malformed_and_max_8_cap(self):
        # Non-sequence inputs return empty list safely
        assert normalize_via_waypoints(None) == []
        assert normalize_via_waypoints("not-a-list") == []
        assert normalize_via_waypoints({"lat": 38.0, "lon": -120.0}) == []

        # Out-of-bounds, NaN/Inf, booleans, missing fields rejected cleanly
        invalid_entries = [
            {"lat": 95.0, "lon": -120.0},
            {"lat": -90.1, "lon": -120.0},
            {"lat": 38.0, "lon": 200.0},
            {"lat": 38.0, "lon": -180.5},
            {"lat": float("nan"), "lon": -120.0},
            {"lat": 38.0, "lon": float("inf")},
            {"lat": True, "lon": -120.0},
            {"lat": "bad", "lon": -120.0},
            {"lat": 38.0},
            "not-a-dict",
        ]
        assert normalize_via_waypoints(invalid_entries) == []

        # Max 8 cap enforced even when > 8 valid waypoints provided
        twelve = [{"lat": 35.0 + i * 0.5, "lon": -120.0 + i * 0.5} for i in range(12)]
        capped = normalize_via_waypoints(twelve)
        assert MAX_VIA_WAYPOINTS == 8
        assert len(capped) == 8
        assert [w["label"] for w in capped] == [f"WPT{i}" for i in range(1, 9)]


# ============================================================================
# 2. Segmented Corridor Routing in compute_local_route()
# ============================================================================

class TestSegmentedCorridorRouting:
    def test_straight_vs_bent_route_distance_burn_corridor_discovery_and_turning_waypoints(self):
        clear_route_plan_cache()
        by_icao, catalog = _build_corridor_catalog()

        # Straight-line route (corridor_nm=25 excludes KBEN which is ~45 NM north of 38N)
        straight = compute_local_route(
            origin_apt=by_icao["KAAA"],
            dest_apt=by_icao["KBBB"],
            catalog_airports=catalog,
            usable_gal=50,
            reserve_min=45,
            tas_kts=150,
            gph=10.0,
            corridor_nm=25,
            avoid_terrain=False,
            sua_airspaces=[],
        )
        assert straight["success"] is True
        assert straight["via_waypoints"] == []

        straight_direct = next(r for r in straight["routes"] if r["route"] == "KAAA KBBB")
        # Straight route corridor should NOT discover KBEN (~45 NM off straight track)
        straight_all_routes = [r["route"] for r in straight["routes"]]
        assert not any("KBEN" in rt for rt in straight_all_routes)

        # Bent route via custom waypoint ~81 NM north of straight track
        custom_via = [{"lat": 39.35, "lon": -119.0, "label": "NORTHBEND"}]
        bent = compute_local_route(
            origin_apt=by_icao["KAAA"],
            dest_apt=by_icao["KBBB"],
            catalog_airports=catalog,
            usable_gal=50,
            reserve_min=45,
            tas_kts=150,
            gph=10.0,
            corridor_nm=25,
            avoid_terrain=False,
            sua_airspaces=[],
            via_waypoints=custom_via,
        )
        assert bent["success"] is True
        assert len(bent["via_waypoints"]) == 1
        assert bent["via_waypoints"][0]["label"] == "NORTHBEND"
        assert bent["via_waypoints"][0]["kind"] == "custom"

        # Every returned route option echoes via_waypoints
        for opt in bent["routes"]:
            assert len(opt["via_waypoints"]) == 1
            assert opt["via_waypoints"][0]["label"] == "NORTHBEND"

        # Bent direct route has strictly greater total distance & fuel burn than straight direct
        bent_direct = next(r for r in bent["routes"] if r["route"] == "KAAA KBBB")
        assert bent_direct["total_nm"] > straight_direct["total_nm"] + 30
        assert bent_direct["total_burn_gal"] > straight_direct["total_burn_gal"] + 2.0

        # Bent route discovers KBEN ($4.75) along the bent corridor!
        bent_all_routes = [r["route"] for r in bent["routes"]]
        assert any("KBEN" in rt for rt in bent_all_routes), f"Expected KBEN in {bent_all_routes}"

        # Verify custom_via turning waypoint preserved in turning_waypoints & leg_geometry
        direct_leg = bent_direct["legs"][0]
        via_turns = [wp for wp in direct_leg["turning_waypoints"] if wp.get("kind") == "custom_via"]
        assert len(via_turns) == 1
        assert via_turns[0]["label"] == "NORTHBEND"
        assert via_turns[0]["via_index"] == 0
        assert via_turns[0]["lat"] == pytest.approx(39.35, abs=1e-4)
        assert via_turns[0]["lon"] == pytest.approx(-119.0, abs=1e-4)

        geom = direct_leg["leg_geometry"]
        assert len(geom) >= 3
        assert any(
            math.isclose(pt[0], 39.35, abs_tol=1e-3) and math.isclose(pt[1], -119.0, abs_tol=1e-3)
            for pt in geom
        )

    def test_multi_waypoint_ordering_preserved_in_exact_order(self):
        clear_route_plan_cache()
        by_icao, catalog = _build_corridor_catalog()

        # Zig-zag shaped path: W1 north-west, W2 south-east
        w1 = {"lat": 39.10, "lon": -120.50, "label": "W1_NORTH"}
        w2 = {"lat": 37.10, "lon": -117.50, "label": "W2_SOUTH"}
        res = compute_local_route(
            origin_apt=by_icao["KAAA"],
            dest_apt=by_icao["KBBB"],
            catalog_airports=catalog,
            usable_gal=60,
            reserve_min=45,
            tas_kts=150,
            gph=10.0,
            corridor_nm=25,
            avoid_terrain=False,
            sua_airspaces=[],
            via_waypoints=[w1, w2],
        )
        assert res["success"] is True
        assert [w["label"] for w in res["via_waypoints"]] == ["W1_NORTH", "W2_SOUTH"]

        # Check across every route option that custom_via turning waypoints appear in exact [0, 1] order
        for opt in res["routes"]:
            assert [w["label"] for w in opt["via_waypoints"]] == ["W1_NORTH", "W2_SOUTH"]
            ordered_vias = []
            stitched_geom = []
            for lg in opt["legs"]:
                for wp in lg["turning_waypoints"]:
                    if wp.get("kind") == "custom_via":
                        ordered_vias.append(wp)
                stitched_geom.extend(lg["leg_geometry"])

            assert [w["via_index"] for w in ordered_vias] == [0, 1]
            assert [w["label"] for w in ordered_vias] == ["W1_NORTH", "W2_SOUTH"]

            # Verify geometry visits W1 strictly before W2
            idx_w1 = next(
                i for i, pt in enumerate(stitched_geom)
                if math.isclose(pt[0], 39.10, abs_tol=1e-3) and math.isclose(pt[1], -120.50, abs_tol=1e-3)
            )
            idx_w2 = next(
                i for i, pt in enumerate(stitched_geom)
                if math.isclose(pt[0], 37.10, abs_tol=1e-3) and math.isclose(pt[1], -117.50, abs_tol=1e-3)
            )
            assert idx_w1 < idx_w2

    def test_empty_via_waypoints_matches_default_straight_route_100_percent(self):
        clear_route_plan_cache()
        by_icao, catalog = _build_corridor_catalog()

        kwargs = dict(
            origin_apt=by_icao["KAAA"],
            dest_apt=by_icao["KBBB"],
            catalog_airports=catalog,
            usable_gal=50,
            reserve_min=45,
            tas_kts=150,
            gph=10.0,
            corridor_nm=30,
            avoid_terrain=False,
            sua_airspaces=[],
        )
        res_none = compute_local_route(**kwargs)
        clear_route_plan_cache()
        res_empty = compute_local_route(**kwargs, via_waypoints=[])

        assert res_empty == res_none


# ============================================================================
# 3. POST /api/route/plan Integration & LRU Cache Key Separation
# ============================================================================

class TestRoutePlanApiViaWaypoints:
    def test_post_route_plan_valid_invalid_and_lru_cache_separation(self, monkeypatch):
        import aerofuel.local_router as lr_mod
        import aerofuel.routes as routes_mod
        from app import app as flask_app

        by_icao, catalog = _build_corridor_catalog()
        clear_route_plan_cache()
        routes_mod._LOCAL_ROUTE_IP_BUCKETS.clear()

        monkeypatch.setattr(routes_mod, "find_catalog_airport", lambda code, **kw: by_icao.get((code or "").upper()))
        monkeypatch.setattr(routes_mod, "load_catalog", lambda **kw: {"airports": catalog})
        monkeypatch.setattr("aerofuel.local_router.load_sua_data", lambda **kw: {"airspaces": []})

        uncached_calls = []
        orig_uncached = lr_mod._compute_local_route_uncached

        def _spy_uncached(*args, **kwargs):
            uncached_calls.append(kwargs.get("via_waypoints"))
            return orig_uncached(*args, **kwargs)

        monkeypatch.setattr(lr_mod, "_compute_local_route_uncached", _spy_uncached)

        flask_app.config["TESTING"] = True
        with flask_app.test_client() as client:
            # 1. Valid custom lat/lon + airport via_waypoints -> HTTP 200 with shaped route
            r_valid = client.post(
                "/api/route/plan",
                json={
                    "origin": "KAAA",
                    "destination": "KBBB",
                    "usable_gal": 55,
                    "tas_kts": 150,
                    "gph": 10.0,
                    "corridor_nm": 25,
                    "avoid_terrain": False,
                    "via_waypoints": [
                        {"lat": 39.10, "lon": -120.50, "label": "RIDGELINE"},
                        {"lat": 39.35, "lon": -119.00, "icao": "KWPX"},
                    ],
                },
            )
            assert r_valid.status_code == 200, r_valid.get_json()
            body_valid = r_valid.get_json()
            assert body_valid["success"] is True
            assert len(body_valid["via_waypoints"]) == 2
            assert body_valid["via_waypoints"][0]["kind"] == "custom"
            assert body_valid["via_waypoints"][0]["label"] == "RIDGELINE"
            assert body_valid["via_waypoints"][1]["kind"] == "airport"
            assert body_valid["via_waypoints"][1]["icao"] == "KWPX"
            assert len(body_valid["routes"]) >= 1
            for opt in body_valid["routes"]:
                assert len(opt["via_waypoints"]) == 2

            # 2. Invalid coordinates (lat=95, lon=200) -> HTTP 400
            r_bad_lat = client.post(
                "/api/route/plan",
                json={
                    "origin": "KAAA",
                    "destination": "KBBB",
                    "via_waypoints": [{"lat": 95, "lon": -120.0}],
                },
            )
            assert r_bad_lat.status_code == 400

            r_bad_lon = client.post(
                "/api/route/plan",
                json={
                    "origin": "KAAA",
                    "destination": "KBBB",
                    "via_waypoints": [{"lat": 38.0, "lon": 200}],
                },
            )
            assert r_bad_lon.status_code == 400

            # 3. > 8 waypoints -> HTTP 400
            nine_wps = [{"lat": 38.0 + i * 0.1, "lon": -121.0 + i * 0.4} for i in range(9)]
            r_too_many = client.post(
                "/api/route/plan",
                json={
                    "origin": "KAAA",
                    "destination": "KBBB",
                    "via_waypoints": nine_wps,
                },
            )
            assert r_too_many.status_code == 400

            # 4. Route LRU cache key separates identical Origin/Dest with different via_waypoints
            clear_route_plan_cache()
            uncached_calls.clear()

            base_payload = {
                "origin": "KAAA",
                "destination": "KBBB",
                "usable_gal": 55,
                "tas_kts": 150,
                "gph": 10.0,
                "corridor_nm": 25,
                "avoid_terrain": False,
            }

            r_straight = client.post("/api/route/plan", json=base_payload)
            assert r_straight.status_code == 200
            d_straight = r_straight.get_json()
            assert d_straight["via_waypoints"] == []

            r_bend_a = client.post(
                "/api/route/plan",
                json={**base_payload, "via_waypoints": [{"lat": 39.35, "lon": -119.0, "label": "BEND_A"}]},
            )
            assert r_bend_a.status_code == 200
            d_bend_a = r_bend_a.get_json()
            assert d_bend_a["via_waypoints"][0]["label"] == "BEND_A"

            r_bend_b = client.post(
                "/api/route/plan",
                json={**base_payload, "via_waypoints": [{"lat": 36.20, "lon": -119.0, "label": "BEND_B"}]},
            )
            assert r_bend_b.status_code == 200
            d_bend_b = r_bend_b.get_json()
            assert d_bend_b["via_waypoints"][0]["label"] == "BEND_B"

            # All 3 distinct via_waypoints configurations computed independently (3 cache misses)
            assert len(uncached_calls) == 3

            # Verify bent routes strictly longer than straight route (no cache collision!)
            nm_straight = next(r["total_nm"] for r in d_straight["routes"] if r["route"] == "KAAA KBBB")
            nm_bend_a = next(r["total_nm"] for r in d_bend_a["routes"] if r["route"] == "KAAA KBBB")
            nm_bend_b = next(r["total_nm"] for r in d_bend_b["routes"] if r["route"] == "KAAA KBBB")
            assert nm_bend_a > nm_straight + 30
            assert nm_bend_b > nm_bend_a + 15

            # Re-requesting BEND_A hits the LRU cache (still 3 uncached calls!)
            r_bend_a_cached = client.post(
                "/api/route/plan",
                json={**base_payload, "via_waypoints": [{"lat": 39.35, "lon": -119.0, "label": "BEND_A"}]},
            )
            assert r_bend_a_cached.status_code == 200
            assert len(uncached_calls) == 3
            assert r_bend_a_cached.get_json()["via_waypoints"][0]["label"] == "BEND_A"


# ============================================================================
# 4. FBODirectoryStore.seed_canadian_fbo_contacts()
# ============================================================================

class TestSeedCanadianFboContacts:
    def test_seeds_all_26_verified_contacts_idempotently_and_preserves_edits(self, tmp_path, monkeypatch):
        import smtplib

        def _forbid_smtp(*_args, **_kwargs):
            raise AssertionError("seed_canadian_fbo_contacts must NEVER send outreach emails")

        monkeypatch.setattr(smtplib, "SMTP", _forbid_smtp)

        db_path = str(tmp_path / "ca_fbo_seed_test.db")
        store = FBODirectoryStore(db_path=db_path)

        assert len(VERIFIED_CA_FBO_SEEDS) == 26

        # First run seeds all 26 Canadian FBO contacts
        res1 = store.seed_canadian_fbo_contacts()
        assert res1["total_seeds"] == 26
        assert res1["inserted"] == 26
        assert res1["updated"] == 0
        assert res1["skipped"] == 0
        assert res1["total_fbos"] == 26

        # Inspect DB rows directly to verify source="ca_fbo_seed" and zero outreach records
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT * FROM fbos WHERE status = 'active'").fetchall()
            assert len(rows) == 26
            icaos = {r["icao"] for r in rows}
            expected_icaos = {s["icao"] for s in VERIFIED_CA_FBO_SEEDS}
            assert icaos == expected_icaos
            assert all(r["source"] == "ca_fbo_seed" for r in rows)
            assert all(bool(r["email"]) and "@" in r["email"] for r in rows)
            assert all(bool(r["website"]) for r in rows)

            outreach_count = conn.execute("SELECT COUNT(*) FROM fbo_outreach_log").fetchone()[0]
            assert outreach_count == 0
        finally:
            conn.close()

        # Manually edit email & phone on one seeded Canadian FBO (CYKF)
        cykf = store.get_fbos_for_icao("CYKF")[0]
        edited = store.update_fbo(
            cykf["id"],
            email="custom-ops@wwfc.ca",
            phone="519-555-0199",
        )
        assert edited is not None
        assert edited["email"] == "custom-ops@wwfc.ca"
        assert edited["phone"] == "519-555-0199"

        # Re-running is 100% idempotent: zero duplicates, preserves manually edited email/phone, zero emails
        res2 = seed_canadian_fbo_contacts(db_path=db_path)
        assert res2["total_seeds"] == 26
        assert res2["inserted"] == 0
        assert res2["updated"] == 0
        assert res2["skipped"] == 26
        assert res2["total_fbos"] == 26

        cykf_after = store.get_fbos_for_icao("CYKF")
        assert len(cykf_after) == 1
        assert cykf_after[0]["email"] == "custom-ops@wwfc.ca"
        assert cykf_after[0]["phone"] == "519-555-0199"

        conn2 = sqlite3.connect(db_path)
        try:
            assert conn2.execute("SELECT COUNT(*) FROM fbos").fetchone()[0] == 26
            assert conn2.execute("SELECT COUNT(*) FROM fbo_outreach_log").fetchone()[0] == 0
        finally:
            conn2.close()


# ============================================================================
# 5. Frontend HTML Smoke Check (v4.12.0 & Strict CSP)
# ============================================================================

class TestPhaseF4FrontendSmoke:
    def test_index_serves_v4_12_0_assets_waypoints_dom_and_strict_csp(self):
        from app import app as flask_app

        flask_app.config["TESTING"] = True
        with flask_app.test_client() as client:
            resp = client.get("/")
            assert resp.status_code == 200
            html = resp.get_data(as_text=True)

            # v4.14.2 versioned static assets
            assert "/manifest.webmanifest?v=4.14.2" in html
            assert "/static/css/style.css?v=4.14.2" in html
            assert "/static/js/duo_init.js?v=4.14.2" in html
            assert "/static/js/app.js?v=4.14.2" in html
            assert "/static/js/duo_layout.js?v=4.14.2" in html
            assert "og-card.png?v=4.14.2" in html

            # Phase F4.3 Custom Via Waypoints DOM controls
            assert 'id="route-waypoints-box"' in html
            assert 'id="route-waypoint-input"' in html
            assert 'id="route-waypoints-chips"' in html
            assert 'id="btn-clear-route-waypoints"' in html
            assert 'id="btn-add-route-waypoint"' in html

            # Strict CSP: zero inline JS event handlers and zero inline <script> blocks
            inline_handlers = re.findall(
                r"\bon(?:click|change|input|submit|load|error|focus|blur|keydown|keyup|mouseover|mouseout|mousedown|mouseup)\s*=",
                html,
                flags=re.IGNORECASE,
            )
            assert inline_handlers == []
            inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html, flags=re.IGNORECASE)
            assert inline_scripts == []
