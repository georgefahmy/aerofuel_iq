"""
Comprehensive test suite for AvGas Map v4.0.0 Local Optimal Fuel & Tankering Router (local_v2).

Covers:
- Coast-to-coast routes on synthetic and real catalog fixtures (KSQL->KBOS, KSQL->KMIA,
  KSQL->KDEN, KSQL->KSAN) with 0 outbound HTTP calls guaranteed.
- Exact Pareto Tankering DP behavior: tanker_full, min_buy, direct-vs-stop savings under
  top_off_at_dest and min_reserve, pin_stops, avoid_stops, headwind physics, and time_value_per_hr.
- Safety & freshness filters: military/seaplane exclusion, paved_only, lighted_only,
  min_runway_ft, max_price_age_days hard filter, and default soft staleness penalty.
- REST API contract on POST /api/route/plan, GET /api/route/plan, and GET /api/airnav/route:
  corridor_geometry.ribbon_polygon, fuel_windows, corridor_candidates, legacy compatibility
  fields, 410 Gone on source=airnav, and per-IP sliding-window rate limiting.
"""

from __future__ import annotations

import math
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from app import app as flask_app
from aerofuel.core import find_catalog_airport, load_catalog
from aerofuel.local_router import compute_local_route


@pytest.fixture(autouse=True)
def _forbid_outbound_http(monkeypatch):
    """Guarantee every test in this module performs zero outbound HTTP calls."""

    def _fail_urlopen(*args, **kwargs):
        raise AssertionError(f"Unexpected outbound HTTP call via urlopen: args={args!r}")

    monkeypatch.setattr(urllib.request, "urlopen", _fail_urlopen)


@pytest.fixture(scope="module")
def real_catalog_airports() -> List[Dict[str, Any]]:
    """Load the authentic local US airport catalog + cached prices once per module."""
    cat = load_catalog()
    assert cat and len(cat.get("airports", [])) > 4000
    return cat["airports"]


@pytest.fixture
def app():
    flask_app.config["TESTING"] = True
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


def _iso_days_ago(days: int) -> str:
    dt = datetime.now(timezone.utc) - timedelta(days=days)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_airport(
    icao: str,
    lat: float,
    lon: float,
    price: Optional[float] = 6.00,
    *,
    fuel_type: str = "100LL",
    service: str = "Self-Serve",
    runway_ft: int = 5000,
    surface: str = "Asphalt",
    lighted: bool = True,
    facility_type: str = "public",
    age_days: int = 2,
    faa_reports_fuel: bool = True,
    extra_runways: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Build a synthetic airport dict matching the catalog schema."""
    updated_iso = _iso_days_ago(age_days)
    fbos: List[Dict[str, Any]] = []
    if price is not None:
        svc_suffix = "SS" if service == "Self-Serve" else "FS"
        fbos.append({
            "name": f"{icao} Fuel Co",
            "quote_date": updated_iso[:10],
            "fuels": {
                f"{fuel_type}_{svc_suffix}": {
                    "type": fuel_type,
                    "service": service,
                    "price": float(price),
                    "label": f"{fuel_type} ({service})",
                }
            },
        })
    runways = [{"id": "09/27", "length": runway_ft, "surface": surface, "lighted": lighted}]
    if extra_runways:
        runways.extend(extra_runways)
    return {
        "icao": icao,
        "faa": icao[1:] if len(icao) == 4 and icao.startswith("K") else icao,
        "name": f"{icao} Regional Airport",
        "city": f"City {icao}",
        "state": "CA",
        "country": "US",
        "lat": lat,
        "lon": lon,
        "elevation_ft": 500,
        "facility_type": facility_type,
        "faa_reports_fuel": faa_reports_fuel,
        "runway_length_ft": max(r["length"] for r in runways),
        "runways": runways,
        "fbos": fbos,
        "best_price": float(price) if price is not None else None,
        "primary_fuel": fuel_type if price is not None else None,
        "fuels_available": [fuel_type] if price is not None else [],
        "last_updated": updated_iso,
        "fetched_at": updated_iso,
        "source": "Synthetic Test",
    }


def _find_in_list(airports: List[Dict[str, Any]], icao: str) -> Dict[str, Any]:
    target = icao.upper()
    for apt in airports:
        if (apt.get("icao") or "").upper() == target:
            return apt
    raise KeyError(f"Airport {icao} not found in catalog fixture")


class TestCoastToCoastAndRealCatalogRoutes:
    """Coast-to-coast synthetic & real catalog routing with zero outbound HTTP calls."""

    def test_synthetic_coast_to_coast_2300nm_multi_stop(self):
        """Synthetic ~2,300 NM great-circle corridor across 8 stepping stones succeeds cleanly with optimal tankering."""
        # Interpolate stepping stones along the true great circle from (37.5, -122.2) to (42.3, -71.0) (~2,340 NM)
        from aerofuel.local_router import _ecef_to_latlon, _latlon_to_ecef

        o_vec = _latlon_to_ecef(37.5, -122.2)
        d_vec = _latlon_to_ecef(42.3, -71.0)
        dot = max(-1.0, min(1.0, o_vec[0] * d_vec[0] + o_vec[1] * d_vec[1] + o_vec[2] * d_vec[2]))
        omega = math.acos(dot)
        sin_omega = math.sin(omega)

        def _gc_point(frac: float):
            a = math.sin((1.0 - frac) * omega) / sin_omega
            b = math.sin(frac * omega) / sin_omega
            return _ecef_to_latlon(
                a * o_vec[0] + b * d_vec[0],
                a * o_vec[1] + b * d_vec[1],
                a * o_vec[2] + b * d_vec[2],
            )

        prices = [7.20, 5.10, 7.80, 4.90, 7.50, 5.20, 8.10, 4.80, 9.50]
        n_pts = len(prices)
        airports = []
        for i in range(n_pts):
            lat_i, lon_i = _gc_point(i / (n_pts - 1))
            airports.append(_make_airport(f"KC{i:02d}", lat=lat_i, lon=lon_i, price=prices[i]))
        # Add parallel slightly offset corridor options so alternates are generated too
        for i in range(1, n_pts - 1):
            lat_i, lon_i = _gc_point(i / (n_pts - 1))
            airports.append(
                _make_airport(f"KP{i:02d}", lat=lat_i + 0.35, lon=lon_i, price=prices[i] + 0.45)
            )

        res = compute_local_route(
            origin_apt=airports[0],
            dest_apt=airports[n_pts - 1],
            catalog_airports=airports,
            usable_gal=42.0,
            reserve_min=45.0,
            tas_kts=155.0,
            gph=9.0,
            dest_fuel_mode="top_off_at_dest",
        )

        assert res["success"] is True
        assert res["engine"] == "local_v2"
        assert res["from_cache"] is True
        assert res["stops"][0]["airport_code"] == "KC00"
        assert res["stops"][-1]["airport_code"] == "KC08"
        assert len(res["stops"]) >= 5  # ~2340 NM / ~570 NM safe leg requires >= 4 intermediate stops
        assert res["mission"]["direct_nm"] > 2200
        assert len(res["routes"]) >= 2

        # Every leg must stay within safe_leg_nm and arrive with >= reserve_gal
        reserve_gal = res["mission"]["reserve_gal"]
        safe_leg_nm = res["mission"]["safe_leg_nm"]
        for stop in res["stops"][1:]:
            assert stop["arrival_fuel_gal"] >= reserve_gal - 0.2
        for stop in res["stops"][:-1]:
            assert stop["distance_to_next_nm"] <= safe_leg_nm + 2

        # Last cheap stop before $9.50 destination must tanker full
        assert res["stops"][-2]["airport_code"] == "KC07"
        assert res["stops"][-2]["fuel_action"] == "tanker_full"

    @pytest.mark.parametrize(
        "origin_icao,dest_icao,min_direct_nm,expect_direct_feasible",
        [
            ("KSQL", "KBOS", 2200, False),
            ("KSQL", "KMIA", 2100, False),
            ("KSQL", "KDEN", 750, False),
            ("KSQL", "KSAN", 340, True),
        ],
    )
    def test_real_catalog_coast_to_coast_and_regional_routes(
        self,
        real_catalog_airports,
        origin_icao,
        dest_icao,
        min_direct_nm,
        expect_direct_feasible,
    ):
        """Real catalog KSQL->KBOS, KSQL->KMIA, KSQL->KDEN, and KSQL->KSAN succeed offline."""
        origin = _find_in_list(real_catalog_airports, origin_icao)
        dest = _find_in_list(real_catalog_airports, dest_icao)

        res = compute_local_route(
            origin_apt=origin,
            dest_apt=dest,
            catalog_airports=real_catalog_airports,
            usable_gal=42.0,
            reserve_min=45.0,
            tas_kts=155.0,
            gph=9.0,
            dest_fuel_mode="top_off_at_dest",
        )

        assert res["success"] is True, f"{origin_icao}->{dest_icao} failed: {res.get('error')}"
        assert res["engine"] == "local_v2"
        assert res["origin"] == origin_icao
        assert res["destination"] == dest_icao
        assert res["mission"]["direct_nm"] >= min_direct_nm
        assert res["stops"][0]["airport_code"] == origin_icao
        assert res["stops"][-1]["airport_code"] == dest_icao
        assert res["est_fuel_cost"] > 0
        assert len(res["routes"]) >= 2

        # Corridor geometry & candidates populated
        geom = res["corridor_geometry"]
        poly = geom["ribbon_polygon"]
        assert len(poly) >= 20
        assert poly[0] == poly[-1]  # closed polygon
        assert len(geom["fuel_windows"]) >= 1
        assert len(res["corridor_candidates"]) >= 1

        # Fuel reserve invariant holds at every stop
        reserve_gal = res["mission"]["reserve_gal"]
        for s in res["stops"][1:]:
            assert s["arrival_fuel_gal"] >= reserve_gal - 0.2

        tags = {r["tag"] for r in res["routes"]}
        if expect_direct_feasible:
            assert "direct" in tags or res["routes"][0]["stops_count"] == 0
        else:
            assert len(res["stops"]) >= 3
            assert res["routes"][0]["savings_vs_fastest"] >= 0.0


class TestExactParetoTankeringDP:
    """Exact Pareto Tankering DP semantics: tanker_full, min_buy, direct savings, pin/avoid, wind & time value."""

    def test_cheap_intermediate_plus_expensive_dest_triggers_tanker_full(self):
        """Cheap intermediate stop before expensive destination with top_off_at_dest triggers tanker_full."""
        # ~320 NM per leg at lat 38N (6.8 deg lon ~= 321 NM), direct = 642 NM > 576 NM safe leg
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=7.50)
        mid = _make_airport("KMID", lat=38.0, lon=-113.2, price=4.50)
        dest = _make_airport("KDST", lat=38.0, lon=-106.4, price=9.80)

        res = compute_local_route(
            origin_apt=orig,
            dest_apt=dest,
            catalog_airports=[orig, mid, dest],
            usable_gal=42.0,
            reserve_min=45.0,
            start_gal=42.0,
            tas_kts=155.0,
            gph=9.0,
            dest_fuel_mode="top_off_at_dest",
        )

        assert res["success"] is True
        assert [s["airport_code"] for s in res["stops"]] == ["KORG", "KMID", "KDST"]
        mid_stop = res["stops"][1]
        dest_stop = res["stops"][2]
        assert mid_stop["fuel_action"] == "tanker_full"
        assert mid_stop["departure_fuel_gal"] == pytest.approx(42.0, abs=0.2)
        assert mid_stop["buy_gal"] == pytest.approx(42.0 - mid_stop["arrival_fuel_gal"], abs=0.2)
        # Destination arrives with excess tankered fuel and tops off less than full tank
        assert dest_stop["arrival_fuel_gal"] > res["mission"]["reserve_gal"] + 10.0
        assert dest_stop["fuel_action"] == "top_off"

    def test_expensive_intermediate_plus_cheap_next_stop_triggers_min_buy(self):
        """Expensive intermediate stop before a cheap next stop triggers min_buy (arrive with reserve)."""
        # 3 legs of ~320 NM each (direct ~960 NM)
        # KORG ($7.00, full 42g) -> KEXP ($9.50) -> KCHP ($4.20) -> KDST ($9.00)
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=7.00)
        exp_mid = _make_airport("KEXP", lat=38.0, lon=-113.2, price=9.50)
        chp_mid = _make_airport("KCHP", lat=38.0, lon=-106.4, price=4.20)
        dest = _make_airport("KDST", lat=38.0, lon=-99.6, price=9.00)

        res = compute_local_route(
            origin_apt=orig,
            dest_apt=dest,
            catalog_airports=[orig, exp_mid, chp_mid, dest],
            usable_gal=42.0,
            reserve_min=45.0,
            start_gal=42.0,
            tas_kts=155.0,
            gph=9.0,
            dest_fuel_mode="top_off_at_dest",
        )

        assert res["success"] is True
        assert [s["airport_code"] for s in res["stops"]] == ["KORG", "KEXP", "KCHP", "KDST"]

        exp_stop = res["stops"][1]
        chp_stop = res["stops"][2]
        reserve_gal = res["mission"]["reserve_gal"]

        # At expensive KEXP: buy only minimum required to land at cheap KCHP with reserve
        assert exp_stop["fuel_action"] == "min_buy"
        assert exp_stop["departure_fuel_gal"] < 42.0 - 5.0
        assert chp_stop["arrival_fuel_gal"] == pytest.approx(reserve_gal, abs=0.25)

        # At cheap KCHP: tanker full before expensive KDST
        assert chp_stop["fuel_action"] == "tanker_full"
        assert chp_stop["departure_fuel_gal"] == pytest.approx(42.0, abs=0.2)

    def test_ksql_to_ksan_direct_always_returned_and_savings_vs_direct_accurate(self, real_catalog_airports):
        """KSQL->KSAN (within direct range) always returns direct and computes accurate savings_vs_direct."""
        ksql = _find_in_list(real_catalog_airports, "KSQL")
        ksan = _find_in_list(real_catalog_airports, "KSAN")

        for dest_mode in ("top_off_at_dest", "min_reserve"):
            res = compute_local_route(
                origin_apt=ksql,
                dest_apt=ksan,
                catalog_airports=real_catalog_airports,
                usable_gal=42.0,
                reserve_min=45.0,
                tas_kts=155.0,
                gph=9.0,
                dest_fuel_mode=dest_mode,
            )
            assert res["success"] is True
            direct_routes = [r for r in res["routes"] if r["stops_count"] == 0]
            assert len(direct_routes) == 1, f"Direct option missing for dest_fuel_mode={dest_mode}"
            direct_r = direct_routes[0]
            assert direct_r["route"] == "KSQL KSAN"
            assert direct_r["savings_vs_direct"] == 0.0

            direct_cost = direct_r["total_fuel_cost"]
            for r in res["routes"]:
                expected_sav = round(direct_cost - r["total_fuel_cost"], 2)
                assert r["savings_vs_direct"] == pytest.approx(expected_sav, abs=0.02)

            if dest_mode == "top_off_at_dest":
                # Stopping at a cheap SoCal field before expensive KSAN saves money when topping off
                assert res["routes"][0]["savings_vs_direct"] > 0.0
            else:
                # In min_reserve mode with full origin tanks, direct is competitive or cheapest
                assert res["routes"][0]["total_fuel_cost"] <= direct_cost + 0.01

    def test_pin_stops_forces_stop_and_avoid_stops_excludes_stop(self):
        """pin_stops forces a specific stop into the itinerary; avoid_stops excludes a stop."""
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=7.20)
        cheap_mid = _make_airport("KCHP", lat=38.0, lon=-113.2, price=4.80)
        alt_mid = _make_airport("KALT", lat=38.3, lon=-113.2, price=6.20)
        dest = _make_airport("KDST", lat=38.0, lon=-106.4, price=9.00)
        catalog = [orig, cheap_mid, alt_mid, dest]

        # Baseline chooses cheapest KCHP
        base = compute_local_route(orig, dest, catalog, usable_gal=42.0, tas_kts=155.0, gph=9.0)
        assert base["success"] is True
        assert [s["airport_code"] for s in base["stops"]] == ["KORG", "KCHP", "KDST"]

        # pin_stops=["KALT"] forces KALT into the itinerary even though KCHP is cheaper
        pinned = compute_local_route(
            orig, dest, catalog, usable_gal=42.0, tas_kts=155.0, gph=9.0, pin_stops=["KALT"]
        )
        assert pinned["success"] is True
        pinned_codes = [s["airport_code"] for s in pinned["stops"]]
        assert "KALT" in pinned_codes
        assert any(s["airport_code"] == "KALT" and s["is_pinned"] is True for s in pinned["stops"])
        assert pinned["mission"]["pin_stops"] == ["KALT"]

        # avoid_stops=["KCHP"] excludes KCHP from ALL returned routes
        avoided = compute_local_route(
            orig, dest, catalog, usable_gal=42.0, tas_kts=155.0, gph=9.0, avoid_stops=["KCHP"]
        )
        assert avoided["success"] is True
        assert avoided["mission"]["avoid_stops"] == ["KCHP"]
        for r in avoided["routes"]:
            assert "KCHP" not in r["route"].split()
        assert [s["airport_code"] for s in avoided["stops"]] == ["KORG", "KALT", "KDST"]

    def test_headwind_reduces_safe_leg_and_increases_burn(self):
        """Positive headwind reduces safe_leg_nm and gs_kts, and increases leg_burn_gal."""
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=6.50)
        dest = _make_airport("KDST", lat=38.0, lon=-114.0, price=6.50)  # ~284 NM
        catalog = [orig, dest]

        calm = compute_local_route(
            orig, dest, catalog, usable_gal=42.0, tas_kts=155.0, gph=9.0, headwind_kts=0.0
        )
        windy = compute_local_route(
            orig, dest, catalog, usable_gal=42.0, tas_kts=155.0, gph=9.0, headwind_kts=35.0
        )

        assert calm["success"] is True and windy["success"] is True
        assert windy["mission"]["gs_kts"] == 120
        assert calm["mission"]["gs_kts"] == 155
        assert windy["mission"]["safe_leg_nm"] < calm["mission"]["safe_leg_nm"]
        assert windy["stops"][0]["leg_burn_gal"] > calm["stops"][0]["leg_burn_gal"]
        assert windy["routes"][0]["total_burn_gal"] > calm["routes"][0]["total_burn_gal"]

    def test_time_value_per_hr_discourages_marginal_fuel_stops(self):
        """High time_value_per_hr prefers nonstop direct over a marginal fuel-saving detour stop."""
        # ~320 NM direct (well within safe leg). Enroute stop near destination (~270 NM from origin)
        # is $1.80/gal cheaper than destination -> saves ~$20 net fuel when topping off at $0/hr,
        # but $75 time penalty (30 min @ $150/hr) outweighs fuel savings -> flies direct nonstop.
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=7.00)
        marginal = _make_airport("KMRG", lat=38.02, lon=-114.3, price=5.60)
        dest = _make_airport("KDST", lat=38.0, lon=-113.2, price=7.80)
        catalog = [orig, marginal, dest]

        free_time = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="top_off_at_dest",
            stop_overhead_min=30.0,
            time_value_per_hr=0.0,
        )
        valued_time = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="top_off_at_dest",
            stop_overhead_min=30.0,
            time_value_per_hr=150.0,
        )

        assert free_time["success"] is True and valued_time["success"] is True
        # At $0/hr, solver stops at KMRG to save fuel
        assert [s["airport_code"] for s in free_time["stops"]] == ["KORG", "KMRG", "KDST"]
        assert free_time["routes"][0]["savings_vs_direct"] > 10.0
        # At $150/hr, $75 stop time penalty outweighs ~$20 fuel savings -> flies direct nonstop
        assert [s["airport_code"] for s in valued_time["stops"]] == ["KORG", "KDST"]


class TestSafetyAndFreshnessFilters:
    """Safety filters (military/seaplane, paved, lighted, min_runway) and quote freshness."""

    def test_military_and_seaplane_excluded_by_default(self):
        """Military bases and seaplane bases are excluded by default even with rock-bottom fuel prices."""
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=7.50)
        mil = _make_airport("KMIL", lat=38.0, lon=-113.2, price=2.00, facility_type="military")
        sea = _make_airport("KSEA", lat=38.05, lon=-113.2, price=2.10, facility_type="seaplane")
        pub = _make_airport("KPUB", lat=38.1, lon=-113.2, price=6.20, facility_type="public")
        dest = _make_airport("KDST", lat=38.0, lon=-106.4, price=9.00)
        catalog = [orig, mil, sea, pub, dest]

        default_res = compute_local_route(orig, dest, catalog, usable_gal=42.0, tas_kts=155.0, gph=9.0)
        assert default_res["success"] is True
        assert [s["airport_code"] for s in default_res["stops"]] == ["KORG", "KPUB", "KDST"]
        for r in default_res["routes"]:
            assert "KMIL" not in r["route"]
            assert "KSEA" not in r["route"]

        # Explicit opt-in allows them
        opt_in = compute_local_route(
            orig, dest, catalog, usable_gal=42.0, tas_kts=155.0, gph=9.0, exclude_military_seaplane=False
        )
        assert opt_in["success"] is True
        assert opt_in["stops"][1]["airport_code"] == "KMIL"

    def test_paved_only_lighted_only_and_min_runway_enforced(self):
        """paved_only excludes grass/turf; lighted_only excludes unlighted; min_runway_ft enforces runway length."""
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=7.50)
        grass = _make_airport("KGRS", lat=38.0, lon=-113.2, price=4.00, surface="Turf", runway_ft=5000, lighted=True)
        unlit = _make_airport("KUNL", lat=38.05, lon=-113.2, price=4.50, surface="Asphalt", runway_ft=5000, lighted=False)
        short = _make_airport("KSHR", lat=38.1, lon=-113.2, price=5.00, surface="Asphalt", runway_ft=2400, lighted=True)
        long_ok = _make_airport("KLNG", lat=38.15, lon=-113.2, price=6.10, surface="Asphalt", runway_ft=6000, lighted=True)
        dest = _make_airport("KDST", lat=38.0, lon=-106.4, price=9.00)
        catalog = [orig, grass, unlit, short, long_ok, dest]

        # 1. paved_only=True excludes grass (KGRS), picks cheapest paved (KUNL)
        r_paved = compute_local_route(
            orig, dest, catalog, usable_gal=42.0, paved_only=True, lighted_only=False, min_runway_ft=0
        )
        assert r_paved["success"] is True
        assert r_paved["stops"][1]["airport_code"] == "KUNL"
        assert all("KGRS" not in r["route"] for r in r_paved["routes"])

        # 2. paved_only=False allows grass (KGRS)
        r_unpaved = compute_local_route(
            orig, dest, catalog, usable_gal=42.0, paved_only=False, lighted_only=False, min_runway_ft=0
        )
        assert r_unpaved["success"] is True
        assert r_unpaved["stops"][1]["airport_code"] == "KGRS"

        # 3. paved_only=True + lighted_only=True excludes KGRS and KUNL, picks KSHR
        r_lit = compute_local_route(
            orig, dest, catalog, usable_gal=42.0, paved_only=True, lighted_only=True, min_runway_ft=0
        )
        assert r_lit["success"] is True
        assert r_lit["stops"][1]["airport_code"] == "KSHR"
        assert all("KUNL" not in r["route"] for r in r_lit["routes"])

        # 4. paved_only=True + lighted_only=True + min_runway_ft=4000 picks KLNG
        r_rwy = compute_local_route(
            orig, dest, catalog, usable_gal=42.0, paved_only=True, lighted_only=True, min_runway_ft=4000
        )
        assert r_rwy["success"] is True
        assert r_rwy["stops"][1]["airport_code"] == "KLNG"
        assert r_rwy["stops"][1]["longest_runway_ft"] >= 4000
        assert all("KSHR" not in r["route"] for r in r_rwy["routes"])

    def test_max_price_age_hard_filter_and_soft_staleness_penalty(self):
        """max_price_age_days=30 hard-excludes stale quotes; default soft penalty prefers fresh over multi-month-old quotes."""
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=7.50, age_days=1)
        # 400-day-old zombie quote gets +$1.25/gal soft solver penalty -> $5.40 + $1.25 = $6.65 effective
        stale_mid = _make_airport("KSTL", lat=38.0, lon=-113.2, price=5.40, age_days=400)
        # Fresh 3-day-old quote gets $0.00 penalty -> $5.95 effective (beats $6.65)
        fresh_mid = _make_airport("KFRS", lat=38.05, lon=-113.2, price=5.95, age_days=3)
        dest = _make_airport("KDST", lat=38.0, lon=-106.4, price=9.00, age_days=1)
        catalog = [orig, stale_mid, fresh_mid, dest]

        # 1. Default soft staleness penalty chooses fresh KFRS over multi-month-old KSTL
        soft_res = compute_local_route(
            orig, dest, catalog, usable_gal=42.0, tas_kts=155.0, gph=9.0, max_price_age_days=None
        )
        assert soft_res["success"] is True
        assert soft_res["stops"][1]["airport_code"] == "KFRS"
        assert soft_res["stops"][1]["price_num"] == 5.95
        assert soft_res["stops"][1]["price_freshness"] == "fresh"

        # 2. Hard filter max_price_age_days=30 completely excludes even a $2.00 zombie quote
        ultra_stale = _make_airport("KZMB", lat=38.0, lon=-113.2, price=2.00, age_days=90)
        hard_res = compute_local_route(
            orig, dest, [orig, ultra_stale, fresh_mid, dest],
            usable_gal=42.0, tas_kts=155.0, gph=9.0, max_price_age_days=30,
        )
        assert hard_res["success"] is True
        assert hard_res["stops"][1]["airport_code"] == "KFRS"
        assert all("KZMB" not in r["route"] for r in hard_res["routes"])
        assert all(c["icao"] != "KZMB" for c in hard_res["corridor_candidates"])


class TestRoutePlanAPI:
    """API tests for POST /api/route/plan, GET /api/route/plan, and GET /api/airnav/route."""

    def test_post_and_get_route_plan_and_legacy_alias(self, app, client):
        """POST /api/route/plan, GET /api/route/plan, and GET /api/airnav/route return full v2 + legacy schema."""
        from aerofuel import routes

        routes._LOCAL_ROUTE_IP_BUCKETS.clear()

        with app.app_context():
            # 1. POST /api/route/plan with full v2 JSON mission payload
            r_post = client.post(
                "/api/route/plan",
                json={
                    "origin": "KSQL",
                    "destination": "KDEN",
                    "usable_gal": 42,
                    "reserve_min": 45,
                    "tas_kts": 155,
                    "gph": 9.0,
                    "headwind_kts": 10,
                    "dest_fuel_mode": "top_off_at_dest",
                    "paved_only": True,
                    "max_price_age_days": 90,
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert r_post.status_code == 200
            d_post = r_post.get_json()
            assert d_post["status"] == "ok"
            assert d_post["success"] is True
            assert d_post["engine"] == "local_v2"
            assert d_post["origin"] == "KSQL"
            assert d_post["destination"] == "KDEN"
            assert d_post["mission"]["headwind_kts"] == 10
            assert d_post["mission"]["max_price_age_days"] == 90

            # Corridor geometry & windows
            geom = d_post["corridor_geometry"]
            assert isinstance(geom["ribbon_polygon"], list) and len(geom["ribbon_polygon"]) >= 20
            assert geom["ribbon_polygon"][0] == geom["ribbon_polygon"][-1]
            assert isinstance(geom["centerline"], list) and len(geom["centerline"]) >= 10
            assert isinstance(geom["fuel_windows"], list) and len(geom["fuel_windows"]) >= 1
            win0 = geom["fuel_windows"][0]
            assert "min_nm" in win0 and "max_nm" in win0 and len(win0["arc_points"]) >= 2

            # Corridor alternate candidates
            cands = d_post["corridor_candidates"]
            assert isinstance(cands, list) and len(cands) >= 1
            for cand in cands[:5]:
                assert "icao" in cand
                assert "delta_cost_usd" in cand
                assert "swap_stop_idx" in cand
                assert cand["price_num"] is not None

            # Legacy compatibility fields preserved
            for legacy_key in (
                "route_string",
                "total_distance",
                "longest_leg",
                "savings",
                "est_fuel_cost",
                "est_fuel_gal",
                "range_nm",
                "speed_kts",
                "gph",
            ):
                assert legacy_key in d_post, f"Missing legacy field: {legacy_key}"
            assert d_post["total_distance"].endswith(" nm")
            assert d_post["longest_leg"].endswith(" nm")
            assert d_post["est_fuel_cost"] > 0

            # 2. GET /api/route/plan with query params (including pin/avoid comma lists)
            r_get = client.get(
                "/api/route/plan?origin=KSQL&destination=KSAN&usable_gal=42&tas_kts=155&gph=9.0&dest_fuel_mode=min_reserve"
            )
            assert r_get.status_code == 200
            d_get = r_get.get_json()
            assert d_get["engine"] == "local_v2"
            assert d_get["mission"]["dest_fuel_mode"] == "min_reserve"
            assert any(rt["stops_count"] == 0 for rt in d_get["routes"])

            # 3. Retired legacy GET /api/airnav/route alias returns 404
            r_alias = client.get("/api/airnav/route?origin=KSQL&destination=KDEN&range=450&speed=150&gph=9.0")
            assert r_alias.status_code == 404

        routes._LOCAL_ROUTE_IP_BUCKETS.clear()

    def test_source_airnav_returns_410_gone_on_all_route_endpoints(self, app, client, monkeypatch):
        """source=airnav returns 410 Gone on POST /api/route/plan and GET /api/route/plan; legacy alias is 404."""
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "v4-route-admin")
        admin_hdrs = {"X-Admin-Token": "v4-route-admin"}

        with app.app_context():
            assert client.get("/api/airnav/route?origin=KSQL&destination=KDEN&source=airnav").status_code == 404

            r2 = client.get("/api/route/plan?origin=KSQL&destination=KDEN&source=airnav", headers=admin_hdrs)
            assert r2.status_code == 410
            assert r2.get_json()["success"] is False
            assert "retired" in r2.get_json()["message"].lower()

            r3 = client.post(
                "/api/route/plan",
                json={"origin": "KSQL", "destination": "KDEN", "source": "airnav"},
                headers=admin_hdrs,
            )
            assert r3.status_code == 410

    def test_per_ip_rate_limiting_on_route_plan(self, app, client, monkeypatch):
        """Per-IP sliding-window throttle returns 429 + Retry-After when exceeded, isolating distinct IPs."""
        from aerofuel import routes

        routes._LOCAL_ROUTE_IP_BUCKETS.clear()
        monkeypatch.setattr(routes, "_LOCAL_ROUTE_IP_LIMIT", 3)
        monkeypatch.setattr(routes, "_LOCAL_ROUTE_WINDOW_SECONDS", 60)

        ip_a = {"CF-Connecting-IP": "198.51.100.41"}
        ip_b = {"CF-Connecting-IP": "198.51.100.42"}

        try:
            with app.app_context():
                # 3 requests from IP A succeed across POST and GET
                assert client.post(
                    "/api/route/plan",
                    json={"origin": "KSQL", "destination": "KSAN"},
                    headers=ip_a,
                ).status_code == 200
                assert client.get(
                    "/api/route/plan?origin=KSQL&destination=KSAN",
                    headers=ip_a,
                ).status_code == 200
                assert client.post(
                    "/api/route/plan",
                    json={"origin": "KSQL", "destination": "KSAN"},
                    headers=ip_a,
                ).status_code == 200

                # 4th request from IP A is throttled with 429 + Retry-After
                r_lim = client.post(
                    "/api/route/plan",
                    json={"origin": "KSQL", "destination": "KSAN"},
                    headers=ip_a,
                )
                assert r_lim.status_code == 429
                body = r_lim.get_json()
                assert body["rate_limited"] is True
                assert int(r_lim.headers.get("Retry-After", "0")) >= 1

                # Distinct IP B still has its full independent budget
                r_other = client.get("/api/route/plan?origin=KSQL&destination=KSAN", headers=ip_b)
                assert r_other.status_code == 200
        finally:
            routes._LOCAL_ROUTE_IP_BUCKETS.clear()


class TestAirborneMaxLegEndurance:
    """Phase B (v4.4.0) tests for airborne max_leg_hours enforcement, wind physics, cache separation, and API."""

    def test_direct_flight_within_fuel_forced_to_one_stop_by_max_leg_hours(self):
        """A ~400 NM flight that fits ~500+ NM fuel range is forced to 1-stop when max_leg_hours=2.0 (310 NM @ 155 kt)."""
        from aerofuel.local_router import clear_route_plan_cache

        clear_route_plan_cache()
        # At lat 38N, 1 deg lon ~= 47.28 NM -> 8.46 deg ~= 400 NM; midpoint at 4.23 deg ~= 200 NM each leg
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=6.50)
        mid = _make_airport("KMID", lat=38.0, lon=-115.77, price=6.50)
        dest = _make_airport("KDST", lat=38.0, lon=-111.54, price=6.50)
        catalog = [orig, mid, dest]

        # Baseline without max_leg_hours: ~400 NM fits well within ~576 NM fuel range -> nonstop direct
        unlimited = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            max_leg_hours=None,
        )
        assert unlimited["success"] is True
        assert unlimited["aircraft"]["max_leg_hours"] is None
        assert unlimited["aircraft"]["max_leg_nm_endurance"] is None
        assert unlimited["aircraft"]["endurance_limited"] is False
        assert any(r["stops_count"] == 0 for r in unlimited["routes"])
        assert unlimited["routes"][0]["stops_count"] == 0
        assert unlimited["routes"][0]["endurance_limited"] is False
        assert len(unlimited["routes"][0]["legs"]) == 1
        assert unlimited["routes"][0]["legs"][0]["flight_time_hr"] > 2.4
        assert "h" in unlimited["routes"][0]["legs"][0]["flight_time_label"]

        # With max_leg_hours=2.0 (155 kt -> 310 NM max leg < ~400 NM direct < ~576 NM fuel range)
        capped = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            max_leg_hours=2.0,
        )
        assert capped["success"] is True
        assert capped["aircraft"]["max_leg_hours"] == 2.0
        assert capped["aircraft"]["max_leg_nm_endurance"] == pytest.approx(310.0, abs=0.1)
        assert capped["aircraft"]["endurance_limited"] is True
        assert capped["mission"]["endurance_limited"] is True
        assert capped["mission"]["safe_leg_nm"] == 310

        # Nonstop direct MUST NOT appear in any route option
        assert all(r["stops_count"] >= 1 for r in capped["routes"])
        best = capped["routes"][0]
        assert best["route"] == "KORG KMID KDST"
        assert best["max_leg_hours"] == 2.0
        assert best["endurance_limited"] is True
        assert best["longest_leg_hours"] <= 2.0
        assert len(best["legs"]) == 2
        for leg in best["legs"]:
            assert leg["flight_time_hr"] <= 2.0
            assert leg["flight_time_label"]
            assert isinstance(leg["endurance_capped"], bool)

        # Stops metadata also exposes flight time fields
        assert capped["stops"][0]["flight_time_hr"] <= 2.0
        assert capped["stops"][0]["flight_time_label"]
        assert capped["stops"][-1]["flight_time_hr"] is None

    def test_headwind_reduces_endurance_leg_nm_by_groundspeed(self):
        """Headwind (35 kt) drops GS from 155 kt to 120 kt, capping 2.0 hr endurance at 240 NM vs 310 NM calm."""
        from aerofuel.local_router import clear_route_plan_cache

        clear_route_plan_cache()
        # ~280 NM direct (5.92 deg lon at lat 38N): fits 2.0 hr @ 155 kt (310 NM), exceeds 2.0 hr @ 120 kt (240 NM)
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=6.20)
        mid = _make_airport("KMID", lat=38.0, lon=-117.04, price=6.20)
        dest = _make_airport("KDST", lat=38.0, lon=-114.08, price=6.20)
        catalog = [orig, mid, dest]

        calm = compute_local_route(
            orig, dest, catalog,
            usable_gal=50.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            headwind_kts=0.0, dest_fuel_mode="min_reserve", max_leg_hours=2.0,
        )
        assert calm["success"] is True
        assert calm["aircraft"]["max_leg_nm_endurance"] == pytest.approx(310.0, abs=0.1)
        assert calm["routes"][0]["stops_count"] == 0
        assert calm["routes"][0]["legs"][0]["endurance_capped"] is True  # ~1.81h >= 1.80h (90% of 2.0h)

        windy = compute_local_route(
            orig, dest, catalog,
            usable_gal=50.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            headwind_kts=35.0, dest_fuel_mode="min_reserve", max_leg_hours=2.0,
        )
        assert windy["success"] is True
        assert windy["mission"]["gs_kts"] == 120
        assert windy["aircraft"]["max_leg_nm_endurance"] == pytest.approx(240.0, abs=0.1)
        assert windy["aircraft"]["endurance_limited"] is True
        # Forced to stop at KMID because 280 NM > 240 NM endurance limit at 120 kt GS
        assert all(r["stops_count"] >= 1 for r in windy["routes"])
        assert windy["routes"][0]["route"] == "KORG KMID KDST"
        assert windy["routes"][0]["longest_leg_hours"] <= 2.0
        assert all(lg["distance_nm"] <= 240 for lg in windy["routes"][0]["legs"])

    def test_route_cache_key_separates_max_leg_hours_values(self):
        """Calling compute_local_route with max_leg_hours=None vs max_leg_hours=2.0 hits distinct cache keys."""
        from aerofuel.local_router import clear_route_plan_cache

        clear_route_plan_cache()
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=6.50)
        mid = _make_airport("KMID", lat=38.0, lon=-115.77, price=6.50)
        dest = _make_airport("KDST", lat=38.0, lon=-111.54, price=6.50)
        catalog = [orig, mid, dest]

        res_none = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve", max_leg_hours=None,
        )
        res_2h = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve", max_leg_hours=2.0,
        )
        res_none_again = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve", max_leg_hours=None,
        )

        assert res_none["routes"][0]["stops_count"] == 0
        assert res_2h["routes"][0]["stops_count"] == 1
        assert res_2h["aircraft"]["max_leg_hours"] == 2.0
        assert res_none_again["routes"][0]["stops_count"] == 0
        assert res_none_again["aircraft"]["max_leg_hours"] is None

    def test_api_route_plan_with_max_leg_hours_and_wide_usable_gal(self, app, client):
        """POST and GET /api/route/plan honor max_leg_hours, max_endurance_hours, and 8-600 gal usable_gal."""
        from aerofuel import routes
        from aerofuel.local_router import clear_route_plan_cache

        routes._LOCAL_ROUTE_IP_BUCKETS.clear()
        clear_route_plan_cache()

        with app.app_context():
            # KSQL -> KSAN is ~390 NM: fits fuel on 550 gal turboprop, but max_leg_hours=1.5 @ 155 kt (~232 NM) forces a stop
            r_post = client.post(
                "/api/route/plan",
                json={
                    "origin": "KSQL",
                    "destination": "KSAN",
                    "usable_gal": 550,
                    "start_gal": 550,
                    "tas_kts": 155,
                    "gph": 9.0,
                    "dest_fuel_mode": "min_reserve",
                    "max_leg_hours": 1.5,
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert r_post.status_code == 200, r_post.get_json()
            d = r_post.get_json()
            assert d["success"] is True
            assert d["aircraft"]["usable_gal"] == 550.0
            assert d["aircraft"]["max_leg_hours"] == 1.5
            assert d["aircraft"]["endurance_limited"] is True
            assert all(rt["stops_count"] >= 1 for rt in d["routes"])
            assert d["routes"][0]["longest_leg_hours"] <= 1.5
            assert d["routes"][0]["endurance_limited"] is True
            assert all(lg["flight_time_hr"] <= 1.5 for lg in d["routes"][0]["legs"])

            # GET alias max_endurance_hours also works
            r_get = client.get(
                "/api/route/plan?origin=KSQL&destination=KSAN&usable_gal=42&tas_kts=155&gph=9.0&max_endurance_hours=1.75"
            )
            assert r_get.status_code == 200
            dg = r_get.get_json()
            assert dg["aircraft"]["max_leg_hours"] == 1.75
            assert all(rt["longest_leg_hours"] <= 1.75 for rt in dg["routes"])

        routes._LOCAL_ROUTE_IP_BUCKETS.clear()


class TestPrivateAirportRoutingGuardrails:
    """Phase C (v4.5.0) tests for private airparks as origin/dest while never auto-picking private fuel stops."""

    def test_private_origin_dest_succeeds_and_never_auto_picks_private_fuel_stop(self):
        """compute_local_route allows private origin/dest, never auto-picks cheap private intermediate unless pinned."""
        from aerofuel.local_router import clear_route_plan_cache

        clear_route_plan_cache()
        # ~640 NM total (~320 NM per leg at lat 38N -> requires 1 intermediate stop for 42 gal RV-7)
        pr_orig = _make_airport(
            "CA99", lat=38.0, lon=-120.0, price=None, facility_type="private", faa_reports_fuel=False
        )
        pr_orig["is_private"] = True
        pr_orig["facility_use_code"] = "PR"

        pr_cheap_mid = _make_airport(
            "PRCH", lat=38.0, lon=-113.2, price=2.00, facility_type="private", faa_reports_fuel=True
        )
        pr_cheap_mid["is_private"] = True
        pr_cheap_mid["facility_use_code"] = "PR"

        pub_mid = _make_airport(
            "KPUB", lat=38.05, lon=-113.2, price=6.40, facility_type="public", faa_reports_fuel=True
        )
        pub_mid["is_private"] = False

        pr_dest = _make_airport(
            "OR88", lat=38.0, lon=-106.4, price=None, facility_type="private", faa_reports_fuel=False
        )
        pr_dest["is_private"] = True
        pr_dest["facility_use_code"] = "PR"

        catalog = [pr_orig, pr_cheap_mid, pub_mid, pr_dest]

        # 1. Default routing: private origin & destination work; ultra-cheap private intermediate is NEVER auto-picked
        res = compute_local_route(
            origin_apt=pr_orig,
            dest_apt=pr_dest,
            catalog_airports=catalog,
            usable_gal=42.0,
            reserve_min=45.0,
            start_gal=42.0,
            tas_kts=155.0,
            gph=9.0,
            dest_fuel_mode="min_reserve",
        )
        assert res["success"] is True, res.get("error")
        assert [s["airport_code"] for s in res["stops"]] == ["CA99", "KPUB", "OR88"]
        for rt in res["routes"]:
            assert "PRCH" not in rt["route"].split()
        assert all(c["icao"] != "PRCH" for c in res.get("corridor_candidates", []))

        # 2. Explicitly pinning the private stop allows it when the pilot requests it
        pinned = compute_local_route(
            origin_apt=pr_orig,
            dest_apt=pr_dest,
            catalog_airports=catalog,
            usable_gal=42.0,
            reserve_min=45.0,
            start_gal=42.0,
            tas_kts=155.0,
            gph=9.0,
            dest_fuel_mode="min_reserve",
            pin_stops=["PRCH"],
        )
        assert pinned["success"] is True, pinned.get("error")
        assert "PRCH" in [s["airport_code"] for s in pinned["stops"]]

    def test_api_route_plan_with_private_origin_and_destination_and_pinned_stop(self, app, client, tmp_path, monkeypatch):
        """POST /api/route/plan routes between private airparks via public fuel stops only (unless explicitly pinned)."""
        from aerofuel import core, fetch_fuel_data, routes
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.fbo_comments import FBOCommentStore
        from aerofuel.fbo_directory import FBODirectoryStore
        from aerofuel.local_router import clear_route_plan_cache
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        data_dir = tmp_path / "data"
        nasr_dir = data_dir / "faa_nasr"
        nasr_dir.mkdir(parents=True, exist_ok=True)
        db_path = str(data_dir / "aerofuel.db")

        (nasr_dir / "APT_BASE.csv").write_text(
            "SITE_NO,SITE_TYPE_CODE,ARPT_STATUS,ARPT_ID,ICAO_ID,STATE_CODE,COUNTRY_CODE,"
            "OWNERSHIP_TYPE_CODE,FACILITY_USE_CODE,TWR_TYPE_CODE,ELEV,EFF_DATE,LAT_DECIMAL,"
            "LONG_DECIMAL,FUEL_TYPES,ARPT_NAME,CITY,CTAF_FREQ,UNICOM_FREQ\n"
            "00001.*A,A,O,CA99,,CA,US,PR,PR,,1200,2026/11/26,38.0000,-120.0000,,SIERRA AIRPARK,PLACERVILLE,122.9,\n"
            "00002.*A,A,O,PRCH,,NV,US,PR,PR,,4100,2026/11/26,38.0000,-113.2000,100LL,CHEAP PRIVATE STRIP,ELY,122.9,\n"
            "00003.*A,A,O,OR88,,CO,US,PR,PR,,5200,2026/11/26,38.0000,-106.4000,,ALPINE AIRPARK,ASPEN,122.9,\n",
            encoding="utf-8",
        )
        (nasr_dir / "APT_RWY.csv").write_text(
            "SITE_NO,SITE_TYPE_CODE,ARPT_ID,RWY_ID,RWY_LEN,RWY_WIDTH,SURFACE_TYPE_CODE,RWY_LGT_CODE\n"
            "00001.*A,A,CA99,09/27,4200,60,ASPH,MED\n"
            "00002.*A,A,PRCH,18/36,4800,75,ASPH,MED\n"
            "00003.*A,A,OR88,09/27,4500,60,ASPH,MED\n",
            encoding="utf-8",
        )

        pub_mid = _make_airport("KPUB", lat=38.05, lon=-113.2, price=6.35, facility_type="public", faa_reports_fuel=True)
        monkeypatch.setattr(fetch_fuel_data, "build_dataset", lambda: [dict(pub_mid)])

        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
        an.save_to_cache("KPUB", {
            "icao": "KPUB",
            "faa": "PUB",
            "best_price": 6.35,
            "primary_fuel": "100LL",
            "last_updated": _iso_days_ago(1),
            "fbos": [{"name": "Public Jet Center", "quote_date": _iso_days_ago(1)[:10], "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.35}}}],
        })
        an.save_to_cache("PRCH", {
            "icao": "PRCH",
            "faa": "PRCH",
            "best_price": 2.10,
            "primary_fuel": "100LL",
            "last_updated": _iso_days_ago(1),
            "fbos": [{"name": "Private Co-Op", "quote_date": _iso_days_ago(1)[:10], "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 2.10}}}],
        })

        orig_state = (
            core._catalog_cache,
            core._cached_directory,
            core._catalog_ident_index,
            getattr(core, "_private_catalog_cache", None),
            getattr(core, "_private_catalog_dir", None),
            getattr(core, "_private_ident_index", {}),
            core._summary_bytes_cache,
            core._summary_gzip_cache,
            core._summary_etag_cache,
            core._summary_cached_dir,
            core._summary_dirty,
        )
        try:
            for mod in (core, routes):
                if hasattr(mod, "DATA_DIR"):
                    monkeypatch.setattr(mod, "DATA_DIR", str(data_dir))
                if hasattr(mod, "airnav"):
                    monkeypatch.setattr(mod, "airnav", an)
                if hasattr(mod, "fbo_directory"):
                    monkeypatch.setattr(mod, "fbo_directory", FBODirectoryStore(db_path))
                if hasattr(mod, "fbo_comments"):
                    monkeypatch.setattr(mod, "fbo_comments", FBOCommentStore(db_path))
                if hasattr(mod, "pilot_reports"):
                    monkeypatch.setattr(mod, "pilot_reports", PilotReportStore(db_path))
                if hasattr(mod, "price_intel"):
                    monkeypatch.setattr(mod, "price_intel", PriceIntelligenceStore(db_path))

            core._catalog_cache = None
            core._cached_directory = None
            core._catalog_ident_index = {}
            if hasattr(core, "_private_catalog_cache"):
                core._private_catalog_cache = None
            if hasattr(core, "_private_catalog_dir"):
                core._private_catalog_dir = None
            if hasattr(core, "_private_ident_index"):
                core._private_ident_index = {}
            core._summary_bytes_cache = None
            core._summary_gzip_cache = None
            core._summary_etag_cache = None
            core._summary_cached_dir = None
            core._summary_dirty = True
            routes._LOCAL_ROUTE_IP_BUCKETS.clear()
            clear_route_plan_cache()

            with app.app_context():
                # 1. Private Origin -> Private Destination via public stop only
                r_plan = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "CA99",
                        "destination": "OR88",
                        "usable_gal": 42,
                        "start_gal": 42,
                        "tas_kts": 155,
                        "gph": 9.0,
                        "dest_fuel_mode": "min_reserve",
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_plan.status_code == 200, r_plan.get_json()
                d = r_plan.get_json()
                assert d["success"] is True
                assert [s["airport_code"] for s in d["stops"]] == ["CA99", "KPUB", "OR88"]
                assert all("PRCH" not in rt["route"].split() for rt in d["routes"])

                # 2. Explicitly pinning private PRCH includes it in route
                r_pin = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "CA99",
                        "destination": "OR88",
                        "usable_gal": 42,
                        "start_gal": 42,
                        "tas_kts": 155,
                        "gph": 9.0,
                        "dest_fuel_mode": "min_reserve",
                        "pin_stops": ["PRCH"],
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_pin.status_code == 200, r_pin.get_json()
                dp = r_pin.get_json()
                assert dp["success"] is True
                assert "PRCH" in [s["airport_code"] for s in dp["stops"]]
        finally:
            (
                core._catalog_cache,
                core._cached_directory,
                core._catalog_ident_index,
                priv_cache,
                priv_dir,
                priv_idx,
                core._summary_bytes_cache,
                core._summary_gzip_cache,
                core._summary_etag_cache,
                core._summary_cached_dir,
                core._summary_dirty,
            ) = orig_state
            if hasattr(core, "_private_catalog_cache"):
                core._private_catalog_cache = priv_cache
            if hasattr(core, "_private_catalog_dir"):
                core._private_catalog_dir = priv_dir
            if hasattr(core, "_private_ident_index"):
                core._private_ident_index = priv_idx
            routes._LOCAL_ROUTE_IP_BUCKETS.clear()
            clear_route_plan_cache()
