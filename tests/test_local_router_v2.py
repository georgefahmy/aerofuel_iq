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
    country: str = "US",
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
        "state": "BC" if country == "CA" else "CA",
        "country": country,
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


def _make_sua_box(
    name: str,
    type_code: str,
    min_lat: float,
    min_lon: float,
    max_lat: float,
    max_lon: float,
    *,
    lower_ft: int = 0,
    upper_ft: int = 18000,
    lower_is_agl: bool = False,
    altitude_label: Optional[str] = None,
    state: str = "NV",
) -> Dict[str, Any]:
    """Construct a synthetic FAA SUA polygon record matching faa_sua.json schema."""
    ring = [
        [min_lat, min_lon],
        [min_lat, max_lon],
        [max_lat, max_lon],
        [max_lat, min_lon],
        [min_lat, min_lon],
    ]
    if altitude_label is None:
        lo_str = "SFC" if lower_ft == 0 else f"{lower_ft:,}' {'AGL' if lower_is_agl else 'MSL'}"
        hi_str = "UNL" if upper_ft >= 60000 else f"{upper_ft:,}' MSL"
        altitude_label = f"{lo_str} – {hi_str}"
    return {
        "name": name,
        "type_code": type_code,
        "lower_ft": lower_ft,
        "upper_ft": upper_ft,
        "lower_is_agl": lower_is_agl,
        "altitude_label": altitude_label,
        "state": state,
        "times_of_use": "CONT",
        "bbox": [min_lat, min_lon, max_lat, max_lon],
        "rings": [ring],
    }


class TestAirspaceSUARouting:
    """Phase D1 (v4.6.0) tests for FAA SUA altitude parsing, 3D filtering, dogleg rerouting, and /api/route/plan."""

    def test_parse_sua_altitude_ft_and_filter_suas_for_flight(self):
        """Unit test parse_sua_altitude_ft() and 3D altitude/type filtering in filter_suas_for_flight()."""
        from aerofuel.faa_sua import filter_suas_for_flight, parse_sua_altitude_ft

        def _unpack_alt(val):
            if isinstance(val, tuple):
                return val[0], bool(val[1])
            return val, None

        sfc_ft, _ = _unpack_alt(parse_sua_altitude_ft("SFC", None, None))
        assert sfc_ft == 0
        zero_ft, _ = _unpack_alt(parse_sua_altitude_ft(0, "FT", "MSL"))
        assert zero_ft == 0
        msl_ft, msl_agl = _unpack_alt(parse_sua_altitude_ft("8500", "FT", "MSL"))
        assert msl_ft == 8500
        if msl_agl is not None:
            assert msl_agl is False
        fl_uom_ft, _ = _unpack_alt(parse_sua_altitude_ft("180", "FL", "STD"))
        assert fl_uom_ft == 18000
        fl_str_ft, _ = _unpack_alt(parse_sua_altitude_ft("FL180", None, None))
        assert fl_str_ft == 18000
        unl_ft, _ = _unpack_alt(parse_sua_altitude_ft("UNL", None, None))
        assert unl_ft == 60000
        agl_ft, is_agl = _unpack_alt(parse_sua_altitude_ft("500", "FT", "AGL"))
        assert agl_ft == 500
        if is_agl is not None:
            assert is_agl is True

        sua_low_r = _make_sua_box("R-LOW", "R", 37.5, -118.5, 38.5, -117.5, lower_ft=0, upper_ft=18000)
        sua_mid_r = _make_sua_box("R-MID", "R", 37.5, -118.5, 38.5, -117.5, lower_ft=14000, upper_ft=24000)
        sua_high_r = _make_sua_box("R-HIGH", "R", 37.5, -118.5, 38.5, -117.5, lower_ft=18000, upper_ft=60000)
        sua_agl_r = _make_sua_box(
            "R-AGL", "R", 37.5, -118.5, 38.5, -117.5, lower_ft=500, upper_ft=12000, lower_is_agl=True
        )
        sua_p = _make_sua_box("P-40", "P", 37.5, -118.5, 38.5, -117.5, lower_ft=0, upper_ft=5000)
        sua_moa = _make_sua_box("MOA-1", "MOA", 37.5, -118.5, 38.5, -117.5, lower_ft=1000, upper_ft=17999)
        all_suas = [sua_low_r, sua_mid_r, sua_high_r, sua_agl_r, sua_p, sua_moa]

        # 1. cruise_alt_ft=8500, avoid_restricted=True, avoid_moa=False:
        #    skips 14000-24000 (floor > 9500), skips 18000-60000, skips P-40 (ceiling 5000 < 7500), skips MOA-1;
        #    includes 0-18000 and 500 AGL-12000.
        f_8500 = filter_suas_for_flight(all_suas, avoid_restricted=True, avoid_moa=False, cruise_alt_ft=8500)
        names_8500 = {s["name"] for s in f_8500}
        assert "R-LOW" in names_8500
        assert "R-AGL" in names_8500
        assert "R-MID" not in names_8500
        assert "R-HIGH" not in names_8500
        assert "P-40" not in names_8500
        assert "MOA-1" not in names_8500

        # 2. cruise_alt_ft=None: conservative GA default includes lower_ft < 18000, skips >= 18000
        f_auto = filter_suas_for_flight(all_suas, avoid_restricted=True, avoid_moa=False, cruise_alt_ft=None)
        names_auto = {s["name"] for s in f_auto}
        assert {"R-LOW", "R-MID", "R-AGL", "P-40"} == names_auto
        assert "R-HIGH" not in names_auto
        assert "MOA-1" not in names_auto

        # 3. avoid_moa=True includes MOA-1 as well
        f_moa = filter_suas_for_flight(all_suas, avoid_restricted=True, avoid_moa=True, cruise_alt_ft=8500)
        names_moa = {s["name"] for s in f_moa}
        assert "MOA-1" in names_moa
        assert "R-LOW" in names_moa
        assert "R-MID" not in names_moa

        # 4. avoid_restricted=False, avoid_moa=True includes only MOA-1
        f_moa_only = filter_suas_for_flight(all_suas, avoid_restricted=False, avoid_moa=True, cruise_alt_ft=8500)
        assert [s["name"] for s in f_moa_only] == ["MOA-1"]

        # 5. Both False -> empty
        assert filter_suas_for_flight(all_suas, avoid_restricted=False, avoid_moa=False, cruise_alt_ft=8500) == []

    def test_route_leg_around_suas_avoids_blocking_square_cleanly(self):
        """route_leg_around_suas() doglegs cleanly around a synthetic R-9999 square without intersecting its interior."""
        from aerofuel.faa_sua import point_in_ring, route_leg_around_suas, segment_intersects_ring
        from aerofuel.local_router import _ecef_to_latlon, _latlon_to_ecef, _vec_dist_nm

        # ~200 NM east-west leg at 38.0N (-120.0 -> -115.77)
        lat1, lon1 = 38.0, -120.0
        lat2, lon2 = 38.0, -115.77
        direct_nm = _vec_dist_nm(*_latlon_to_ecef(lat1, lon1), *_latlon_to_ecef(lat2, lon2))
        assert 195.0 <= direct_nm <= 205.0

        # Square Restricted polygon R-9999 directly across the leg midpoint (~30 NM x 30 NM)
        r9999 = _make_sua_box("R-9999", "R", 37.75, -118.20, 38.25, -117.57, lower_ft=0, upper_ft=18000)
        ring = r9999["rings"][0]
        assert segment_intersects_ring(lat1, lon1, lat2, lon2, ring) is True

        res = route_leg_around_suas(lat1, lon1, lat2, lon2, [r9999], buffer_nm=2.0)
        assert res["rerouted"] is True
        assert len(res["dogleg_waypoints"]) >= 1
        assert res["distance_nm"] > direct_nm
        assert res["detour_nm"] > 0.0
        assert res["avoided_names"] == ["R-9999"]

        path = res["path_coords"]
        assert len(path) >= 3
        assert path[0][0] == pytest.approx(lat1, abs=1e-4)
        assert path[0][1] == pytest.approx(lon1, abs=1e-4)
        assert path[-1][0] == pytest.approx(lat2, abs=1e-4)
        assert path[-1][1] == pytest.approx(lon2, abs=1e-4)

        # Verify NO vertex lies inside and NO segment of path_coords intersects the polygon interior
        for pt in path:
            assert point_in_ring(pt[0], pt[1], ring) is False, f"Waypoint {pt} lies inside R-9999"
        for i in range(len(path) - 1):
            p_a, p_b = path[i], path[i + 1]
            assert segment_intersects_ring(p_a[0], p_a[1], p_b[0], p_b[1], ring) is False, (
                f"Segment {p_a} -> {p_b} intersects R-9999 interior"
            )

    def test_compute_local_route_with_synthetic_suas_toggles_altitude_and_cache(self):
        """Full compute_local_route() test with synthetic [R-9999, MOA-1]: toggles, 3D altitude, and LRU cache separation."""
        from aerofuel.faa_sua import segment_intersects_ring
        from aerofuel.local_router import clear_route_plan_cache

        clear_route_plan_cache()
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=6.50)
        dest = _make_airport("KDST", lat=38.0, lon=-115.77, price=6.50)
        catalog = [orig, dest]

        # Two separated polygons directly on the 200 NM leg: R-9999 west, MOA-1 east
        r9999 = _make_sua_box("R-9999", "R", 37.75, -118.70, 38.25, -118.10, lower_ft=0, upper_ft=18000)
        moa1 = _make_sua_box("MOA-1", "MOA", 37.75, -117.30, 38.25, -116.70, lower_ft=0, upper_ft=18000)
        suas = [r9999, moa1]

        # 1. avoid_restricted=False, avoid_moa=False -> direct baseline (no detour)
        direct_res = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            avoid_restricted=False,
            avoid_moa=False,
            sua_airspaces=suas,
        )
        assert direct_res["success"] is True
        assert direct_res["avoid_restricted"] is False
        assert direct_res["avoid_moa"] is False
        assert direct_res["airspace_rerouted"] is False
        assert direct_res["airspace_avoided_names"] == []
        direct_rt = direct_res["routes"][0]
        direct_leg = direct_rt["legs"][0]
        assert direct_leg["dogleg_waypoints"] == []
        direct_total_nm = direct_rt["total_nm"]
        direct_leg_nm = direct_leg["distance_nm"]
        direct_flight_hr = direct_leg["flight_time_hr"]

        # 2. avoid_restricted=True, avoid_moa=False -> avoids R-9999 only, updates distances/time/doglegs
        r_only = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            avoid_restricted=True,
            avoid_moa=False,
            sua_airspaces=suas,
        )
        assert r_only["success"] is True
        assert r_only["avoid_restricted"] is True
        assert r_only["avoid_moa"] is False
        assert r_only["airspace_rerouted"] is True
        assert "R-9999" in r_only["airspace_avoided_names"]
        assert "MOA-1" not in r_only["airspace_avoided_names"]
        assert len(r_only["corridor_suas"]) >= 1
        assert any(s["name"] == "R-9999" and s["avoided_by_route"] is True for s in r_only["corridor_suas"])

        r_only_rt = r_only["routes"][0]
        r_only_leg = r_only_rt["legs"][0]
        assert r_only_rt["airspace_rerouted"] is True
        assert r_only_leg["airspace_rerouted"] is True
        assert len(r_only_leg["dogleg_waypoints"]) >= 1
        assert r_only_rt["total_nm"] > direct_total_nm
        assert r_only_leg["distance_nm"] > direct_leg_nm
        assert r_only_leg["flight_time_hr"] > direct_flight_hr
        for i in range(len(r_only_leg["path_coords"]) - 1):
            p_a, p_b = r_only_leg["path_coords"][i], r_only_leg["path_coords"][i + 1]
            assert segment_intersects_ring(p_a[0], p_a[1], p_b[0], p_b[1], r9999["rings"][0]) is False

        # 3. Verify LRU cache key separation: repeat avoid_restricted=False still returns un-rerouted direct
        direct_again = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            avoid_restricted=False,
            avoid_moa=False,
            sua_airspaces=suas,
        )
        assert direct_again["airspace_rerouted"] is False
        assert direct_again["routes"][0]["total_nm"] == direct_total_nm

        # 4. avoid_restricted=True, avoid_moa=True -> avoids BOTH R-9999 and MOA-1
        both_res = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            avoid_restricted=True,
            avoid_moa=True,
            sua_airspaces=suas,
        )
        assert both_res["success"] is True
        assert both_res["avoid_moa"] is True
        assert both_res["airspace_rerouted"] is True
        assert "R-9999" in both_res["airspace_avoided_names"]
        assert "MOA-1" in both_res["airspace_avoided_names"]
        both_path = both_res["routes"][0]["legs"][0]["path_coords"]
        for i in range(len(both_path) - 1):
            p_a, p_b = both_path[i], both_path[i + 1]
            assert segment_intersects_ring(p_a[0], p_a[1], p_b[0], p_b[1], r9999["rings"][0]) is False
            assert segment_intersects_ring(p_a[0], p_a[1], p_b[0], p_b[1], moa1["rings"][0]) is False

        # 5. 3D altitude check: cruise_alt_ft=8500 flies cleanly underneath R-9999 with floor 14,000'
        clear_route_plan_cache()
        r_high_floor = _make_sua_box(
            "R-9999", "R", 37.75, -118.70, 38.25, -118.10, lower_ft=14000, upper_ft=24000
        )
        under_res = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            avoid_restricted=True,
            avoid_moa=False,
            avoid_terrain=False,
            cruise_alt_ft=8500,
            sua_airspaces=[r_high_floor],
        )
        assert under_res["success"] is True
        assert under_res["cruise_alt_ft"] == 8500
        assert under_res["airspace_rerouted"] is False
        assert under_res["airspace_avoided_names"] == []
        assert under_res["routes"][0]["legs"][0]["dogleg_waypoints"] == []
        assert under_res["routes"][0]["total_nm"] == direct_total_nm

        # Climbing into its altitude band (15,500') triggers avoidance (and tests cruise_alt_ft cache separation!)
        inside_alt_res = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            avoid_restricted=True,
            avoid_moa=False,
            cruise_alt_ft=15500,
            sua_airspaces=[r_high_floor],
        )
        assert inside_alt_res["success"] is True
        assert inside_alt_res["cruise_alt_ft"] == 15500
        assert inside_alt_res["airspace_rerouted"] is True
        assert "R-9999" in inside_alt_res["airspace_avoided_names"]
        clear_route_plan_cache()

    def test_api_route_plan_honors_sua_parameters_post_and_get(self, app, client, monkeypatch):
        """POST and GET /api/route/plan honor avoid_restricted, avoid_moa, and cruise_alt_ft and return them in JSON."""
        from aerofuel import faa_sua, local_router, routes
        from aerofuel.local_router import clear_route_plan_cache

        # Place synthetic R-TEST and MOA-TEST right across the KSQL (37.51,-122.25) -> KSAN (32.73,-117.19) track
        r_mid = _make_sua_box("R-TEST1", "R", 34.85, -120.00, 35.40, -119.45, lower_ft=0, upper_ft=18000)
        moa_mid = _make_sua_box("MOA-TEST1", "MOA", 33.75, -118.85, 34.25, -118.30, lower_ft=0, upper_ft=18000)
        fake_sua_data = {"airspaces": [r_mid, moa_mid]}

        monkeypatch.setattr(faa_sua, "load_sua_data", lambda *a, **kw: fake_sua_data)
        if hasattr(local_router, "load_sua_data"):
            monkeypatch.setattr(local_router, "load_sua_data", lambda *a, **kw: fake_sua_data)
        # Hermetic 2-airport catalog so live DB fuel prices never divert KSQL->KSAN away from the synthetic SUA
        ksql_fix = {"icao": "KSQL", "faa": "SQL", "name": "San Carlos", "state": "CA", "country": "US", "lat": 37.5119, "lon": -122.2495, "best_price": 7.50, "fbos": [{"name": "SQL", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.50}}}], "runways": [{"length_ft": 2600, "surface": "ASPH", "lighted": True}]}
        ksan_fix = {"icao": "KSAN", "faa": "SAN", "name": "San Diego Intl", "state": "CA", "country": "US", "lat": 32.7336, "lon": -117.1897, "best_price": 8.00, "fbos": [{"name": "SAN", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 8.00}}}], "runways": [{"length_ft": 9400, "surface": "ASPH", "lighted": True}]}
        _fix_map = {"KSQL": ksql_fix, "KSAN": ksan_fix}
        monkeypatch.setattr(routes, "load_catalog", lambda *a, **kw: {"airports": [ksql_fix, ksan_fix]})
        monkeypatch.setattr(routes, "find_catalog_airport", lambda code, **kw: _fix_map.get((code or "").upper()))

        routes._LOCAL_ROUTE_IP_BUCKETS.clear()
        clear_route_plan_cache()
        try:
            with app.app_context():
                # 1. POST with avoid_restricted=True, avoid_moa=False, cruise_alt_ft=8500
                r_post = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "KSQL",
                        "destination": "KSAN",
                        "usable_gal": 42,
                        "tas_kts": 155,
                        "gph": 9.0,
                        "dest_fuel_mode": "min_reserve",
                        "avoid_restricted": True,
                        "avoid_moa": False,
                        "cruise_alt_ft": 8500,
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_post.status_code == 200, r_post.get_json()
                dp = r_post.get_json()
                assert dp["success"] is True
                assert dp["avoid_restricted"] is True
                assert dp["avoid_moa"] is False
                assert dp["cruise_alt_ft"] == 8500
                assert dp["airspace_rerouted"] is True
                assert "R-TEST1" in dp["airspace_avoided_names"]
                assert "MOA-TEST1" not in dp["airspace_avoided_names"]
                assert len(dp["corridor_suas"]) >= 1

                # 2. POST with avoid_restricted=False disables restricted rerouting
                r_post_off = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "KSQL",
                        "destination": "KSAN",
                        "usable_gal": 42,
                        "tas_kts": 155,
                        "gph": 9.0,
                        "dest_fuel_mode": "min_reserve",
                        "avoid_restricted": False,
                        "avoid_moa": False,
                        "cruise_alt_ft": 8500,
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_post_off.status_code == 200
                dp_off = r_post_off.get_json()
                assert dp_off["avoid_restricted"] is False
                assert dp_off["avoid_moa"] is False
                assert dp_off["cruise_alt_ft"] == 8500
                assert dp_off["airspace_rerouted"] is False

                # 3. GET with avoid_restricted=1&avoid_moa=1&cruise_alt_ft=10500
                r_get = client.get(
                    "/api/route/plan?origin=KSQL&destination=KSAN&usable_gal=42&tas_kts=155&gph=9.0"
                    "&dest_fuel_mode=min_reserve&avoid_restricted=1&avoid_moa=1&cruise_alt_ft=10500"
                )
                assert r_get.status_code == 200, r_get.get_json()
                dg = r_get.get_json()
                assert dg["avoid_restricted"] is True
                assert dg["avoid_moa"] is True
                assert dg["cruise_alt_ft"] == 10500
                assert dg["airspace_rerouted"] is True
                assert "R-TEST1" in dg["airspace_avoided_names"]

                # 4. GET cruise_alt alias works too
                r_alias = client.get(
                    "/api/route/plan?origin=KSQL&destination=KSAN&dest_fuel_mode=min_reserve&cruise_alt=7500"
                )
                assert r_alias.status_code == 200
                assert r_alias.get_json()["cruise_alt_ft"] == 7500
        finally:
            routes._LOCAL_ROUTE_IP_BUCKETS.clear()
            clear_route_plan_cache()


def _make_synthetic_mountain_grid(
    *,
    rows: int = 120,
    cols: int = 180,
    min_lat: float = 34.0,
    max_lat: float = 38.0,
    min_lon: float = -122.0,
    max_lon: float = -116.0,
    base_ft: int = 1000,
    wall_ft: int = 12500,
    wall_lon_min: float = -119.3,
    wall_lon_max: float = -118.7,
    wall_lat_min: float = 34.0,
    wall_lat_max: float = 38.0,
    pass_lat_min: Optional[float] = 34.5,
    pass_lat_max: Optional[float] = 35.1,
    pass_ft: int = 6500,
):
    """Build a fast synthetic in-memory TerrainGrid using south-to-north row indexing (r=0 at min_lat)."""
    from array import array
    from aerofuel.terrain import TerrainGrid

    data = array("H", [base_ft]) * (rows * cols)
    lat_step = (max_lat - min_lat) / float(rows)
    lon_step = (max_lon - min_lon) / float(cols)
    for r in range(rows):
        lat = min_lat + (r + 0.5) * lat_step
        if not (wall_lat_min <= lat <= wall_lat_max):
            continue
        in_pass = (
            pass_lat_min is not None
            and pass_lat_max is not None
            and (pass_lat_min <= lat <= pass_lat_max)
        )
        elev = pass_ft if in_pass else wall_ft
        row_offset = r * cols
        for c in range(cols):
            lon = min_lon + (c + 0.5) * lon_step
            if wall_lon_min <= lon <= wall_lon_max:
                data[row_offset + c] = elev
    return TerrainGrid(rows, cols, min_lat, max_lat, min_lon, max_lon, data)


class TestTerrainMountainRouting:
    """Phase D2 (v4.7.0) tests for offline terrain elevation grid, mountain-pass rerouting, ceiling overrides, combined SUA+terrain routing, and /api/route/plan."""

    def test_mountain_wall_reroutes_through_southern_pass(self):
        """At cruise_alt_ft=10000 and terrain_buffer_ft=1000 (max_allowed=9000), leg & route reroute through the 6,500 ft southern pass."""
        from aerofuel.local_router import clear_route_plan_cache
        from aerofuel.terrain import route_leg_around_terrain_and_suas

        clear_route_plan_cache()
        grid = _make_synthetic_mountain_grid()
        orig = _make_airport("KORG", lat=35.9, lon=-120.8, price=6.50)
        dest = _make_airport("KDST", lat=35.9, lon=-117.2, price=6.50)
        catalog = [orig, dest]

        # 1. Direct leg pathfinder check
        direct_check = route_leg_around_terrain_and_suas(
            orig["lat"], orig["lon"], dest["lat"], dest["lon"],
            terrain_grid=grid,
            max_allowed_terrain_ft=None,
            suas=[],
            terrain_buffer_ft=1000,
        )
        assert direct_check["terrain_rerouted"] is False
        assert direct_check["direct_max_terrain_ft"] >= 12000

        rerouted_leg = route_leg_around_terrain_and_suas(
            orig["lat"], orig["lon"], dest["lat"], dest["lon"],
            terrain_grid=grid,
            max_allowed_terrain_ft=9000,
            suas=[],
            terrain_buffer_ft=1000,
        )
        assert rerouted_leg["rerouted"] is True
        assert rerouted_leg["terrain_rerouted"] is True
        assert rerouted_leg["terrain_impassable"] is False
        assert rerouted_leg["max_terrain_ft"] is not None
        assert rerouted_leg["max_terrain_ft"] <= 9000
        assert len(rerouted_leg["dogleg_waypoints"]) >= 1
        assert rerouted_leg["distance_nm"] > direct_check["distance_nm"]
        assert rerouted_leg["detour_nm"] > 0.0
        assert any(34.3 <= pt[0] <= 35.3 for pt in rerouted_leg["path_coords"])

        # 2. Full compute_local_route() check vs avoid_terrain=False direct baseline
        direct_res = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            cruise_alt_ft=10000,
            avoid_terrain=False,
            terrain_buffer_ft=1000,
            terrain_grid=grid,
            sua_airspaces=[],
        )
        assert direct_res["success"] is True

        pass_res = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            cruise_alt_ft=10000,
            avoid_terrain=True,
            terrain_buffer_ft=1000,
            terrain_grid=grid,
            sua_airspaces=[],
        )
        assert pass_res["success"] is True
        assert pass_res["terrain_rerouted"] is True
        assert pass_res["terrain_impassable"] is False
        assert pass_res["max_terrain_ft"] <= 9000

        rt = pass_res["routes"][0]
        leg = rt["legs"][0]
        assert rt["terrain_rerouted"] is True
        assert rt["terrain_impassable"] is False
        assert leg["terrain_rerouted"] is True
        assert leg["terrain_impassable"] is False
        assert leg["max_terrain_ft"] <= 9000
        assert leg["terrain_clearance_ft"] >= 1000
        assert len(leg["dogleg_waypoints"]) >= 1
        assert rt["total_nm"] > direct_res["routes"][0]["total_nm"]
        assert leg["flight_time_hr"] > direct_res["routes"][0]["legs"][0]["flight_time_hr"]
        assert rt["total_burn_gal"] > direct_res["routes"][0]["total_burn_gal"]
        clear_route_plan_cache()

    def test_max_ceiling_ft_flies_straight_over_ridge(self):
        """With max_ceiling_ft=14500 and cruise_alt_ft=10000, router flies straight over the 12,500 ft ridge."""
        from aerofuel.local_router import clear_route_plan_cache

        clear_route_plan_cache()
        grid = _make_synthetic_mountain_grid()
        orig = _make_airport("KORG", lat=35.9, lon=-120.8, price=6.50)
        dest = _make_airport("KDST", lat=35.9, lon=-117.2, price=6.50)

        res = compute_local_route(
            orig, dest, [orig, dest],
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            cruise_alt_ft=10000,
            max_ceiling_ft=14500,
            avoid_terrain=True,
            terrain_buffer_ft=1000,
            terrain_grid=grid,
            sua_airspaces=[],
        )
        assert res["success"] is True
        assert res["max_ceiling_ft"] == 14500
        assert res["eff_alt_cap_ft"] == 14500
        assert res["terrain_rerouted"] is False
        assert res["terrain_impassable"] is False
        assert res["max_terrain_ft"] >= 12000

        leg = res["routes"][0]["legs"][0]
        assert leg["terrain_rerouted"] is False
        assert leg["max_terrain_ft"] >= 12000
        assert leg["terrain_clearance_ft"] >= 1000
        assert leg["dogleg_waypoints"] == []
        clear_route_plan_cache()

    def test_avoid_terrain_false_flies_direct_and_separates_lru_cache(self):
        """avoid_terrain=False flies direct regardless of cruise_alt_ft=10000 and keeps LRU cache keys distinct."""
        from aerofuel.local_router import clear_route_plan_cache

        clear_route_plan_cache()
        grid = _make_synthetic_mountain_grid()
        orig = _make_airport("KORG", lat=35.9, lon=-120.8, price=6.50)
        dest = _make_airport("KDST", lat=35.9, lon=-117.2, price=6.50)
        catalog = [orig, dest]

        res_avoid = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            cruise_alt_ft=10000,
            avoid_terrain=True,
            terrain_buffer_ft=1000,
            terrain_grid=grid,
            sua_airspaces=[],
        )
        assert res_avoid["success"] is True
        assert res_avoid["avoid_terrain"] is True
        assert res_avoid["terrain_rerouted"] is True

        res_direct = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            cruise_alt_ft=10000,
            avoid_terrain=False,
            terrain_buffer_ft=1000,
            terrain_grid=grid,
            sua_airspaces=[],
        )
        assert res_direct["success"] is True
        assert res_direct["avoid_terrain"] is False
        assert res_direct["terrain_rerouted"] is False
        assert res_direct["max_terrain_ft"] >= 12000
        assert res_direct["routes"][0]["legs"][0]["dogleg_waypoints"] == []
        assert res_direct["routes"][0]["total_nm"] < res_avoid["routes"][0]["total_nm"]

        # Calling avoid_terrain=True again must hit its own cached rerouted result (not the direct one)
        res_avoid_again = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            cruise_alt_ft=10000,
            avoid_terrain=True,
            terrain_buffer_ft=1000,
            terrain_grid=grid,
            sua_airspaces=[],
        )
        assert res_avoid_again["avoid_terrain"] is True
        assert res_avoid_again["terrain_rerouted"] is True
        assert res_avoid_again["routes"][0]["total_nm"] == res_avoid["routes"][0]["total_nm"]
        clear_route_plan_cache()

    def test_walled_in_ridge_returns_terrain_impassable_without_crashing(self):
        """When max_allowed=6000 is below all passes: (1) routes through the lowest 6,500 ft pass with min_required_alt_ft=8500, and (2) with no pass at all returns terrain_impassable=True with min_required_alt_ft >= 14000."""
        from aerofuel.local_router import clear_route_plan_cache
        from aerofuel.terrain import route_leg_around_terrain_and_suas

        clear_route_plan_cache()
        # Case 1: Wall is 12,500 ft and southern pass is 6,500 ft -> below max_allowed=6000, so
        # router flags terrain_impassable=True AND reroutes through the 6,500 ft lowest pass (needs 8,500 ft)
        grid = _make_synthetic_mountain_grid()
        orig = _make_airport("KORG", lat=35.9, lon=-120.8, price=6.50)
        dest = _make_airport("KDST", lat=35.9, lon=-117.2, price=6.50)

        leg_pass = route_leg_around_terrain_and_suas(
            orig["lat"], orig["lon"], dest["lat"], dest["lon"],
            terrain_grid=grid,
            max_allowed_terrain_ft=6000,
            suas=[],
            terrain_buffer_ft=2000,
        )
        assert leg_pass["terrain_impassable"] is True
        assert leg_pass["terrain_rerouted"] is True
        assert leg_pass["max_terrain_ft"] <= 7000
        assert leg_pass["min_required_alt_ft"] == 8500
        assert len(leg_pass["dogleg_waypoints"]) >= 1

        res_pass = compute_local_route(
            orig, dest, [orig, dest],
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            cruise_alt_ft=8000,
            avoid_terrain=True,
            terrain_buffer_ft=2000,
            terrain_grid=grid,
            sua_airspaces=[],
        )
        assert res_pass["success"] is True
        assert res_pass["terrain_impassable"] is True
        assert res_pass["terrain_rerouted"] is True
        assert res_pass["min_required_alt_ft"] == 8500

        # Case 2: Solid wall across full grid with NO pass -> terrain_impassable=True, min_required_alt_ft >= 14000
        solid_grid = _make_synthetic_mountain_grid(
            wall_lat_min=34.0,
            wall_lat_max=38.0,
            pass_lat_min=None,
            pass_lat_max=None,
        )
        leg_solid = route_leg_around_terrain_and_suas(
            orig["lat"], orig["lon"], dest["lat"], dest["lon"],
            terrain_grid=solid_grid,
            max_allowed_terrain_ft=6000,
            suas=[],
            terrain_buffer_ft=2000,
        )
        assert leg_solid["terrain_impassable"] is True
        assert leg_solid["terrain_rerouted"] is False
        assert leg_solid["min_required_alt_ft"] is not None
        assert leg_solid["min_required_alt_ft"] >= 14000

        clear_route_plan_cache()
        res_solid = compute_local_route(
            orig, dest, [orig, dest],
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            cruise_alt_ft=8000,
            avoid_terrain=True,
            terrain_buffer_ft=2000,
            terrain_grid=solid_grid,
            sua_airspaces=[],
        )
        assert res_solid["success"] is True
        assert res_solid["terrain_impassable"] is True
        assert res_solid["min_required_alt_ft"] >= 14000
        clear_route_plan_cache()

    def test_combined_terrain_and_sua_threads_clean_corridor(self):
        """Mountain wall blocks north while Restricted R-9999 blocks center/south except a clean corridor -> path clears BOTH."""
        from aerofuel.faa_sua import point_in_ring, segment_intersects_ring
        from aerofuel.local_router import clear_route_plan_cache
        from aerofuel.terrain import route_leg_around_terrain_and_suas

        clear_route_plan_cache()
        # Mountain wall (12,500 ft) blocks north & direct 36.0N track down to 35.45N
        grid = _make_synthetic_mountain_grid(
            wall_lon_min=-119.8,
            wall_lon_max=-119.2,
            wall_lat_min=35.45,
            wall_lat_max=38.0,
            pass_lat_min=None,
            pass_lat_max=None,
        )
        # Restricted R-9999 blocks direct 36.0N & upper-south down to 35.20N, leaving clean corridor 34.4..35.1N
        r9999 = _make_sua_box("R-9999", "R", 35.20, -118.80, 36.25, -118.20, lower_ft=0, upper_ft=18000)
        ring = r9999["rings"][0]

        orig = _make_airport("KORG", lat=36.0, lon=-120.8, price=6.50)
        dest = _make_airport("KDST", lat=36.0, lon=-117.2, price=6.50)

        leg_res = route_leg_around_terrain_and_suas(
            orig["lat"], orig["lon"], dest["lat"], dest["lon"],
            terrain_grid=grid,
            max_allowed_terrain_ft=9000,
            suas=[r9999],
            buffer_nm=2.0,
            terrain_buffer_ft=1000,
        )
        assert leg_res["rerouted"] is True
        assert leg_res["terrain_impassable"] is False
        assert leg_res["max_terrain_ft"] <= 9000
        assert len(leg_res["dogleg_waypoints"]) >= 1
        for pt in leg_res["path_coords"]:
            assert point_in_ring(pt[0], pt[1], ring) is False
        for i in range(len(leg_res["path_coords"]) - 1):
            p_a, p_b = leg_res["path_coords"][i], leg_res["path_coords"][i + 1]
            assert segment_intersects_ring(p_a[0], p_a[1], p_b[0], p_b[1], ring) is False

        res = compute_local_route(
            orig, dest, [orig, dest],
            usable_gal=42.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="min_reserve",
            cruise_alt_ft=10000,
            avoid_terrain=True,
            terrain_buffer_ft=1000,
            avoid_restricted=True,
            avoid_moa=False,
            terrain_grid=grid,
            sua_airspaces=[r9999],
        )
        assert res["success"] is True
        assert res["terrain_impassable"] is False
        assert res["max_terrain_ft"] <= 9000
        path = res["routes"][0]["legs"][0]["path_coords"]
        assert len(path) >= 3
        for pt in path:
            assert point_in_ring(pt[0], pt[1], ring) is False
        for i in range(len(path) - 1):
            p_a, p_b = path[i], path[i + 1]
            assert segment_intersects_ring(p_a[0], p_a[1], p_b[0], p_b[1], ring) is False
        sampled = grid.sample_path_terrain(path)
        assert sampled["max_terrain_ft"] <= 9000
        clear_route_plan_cache()

    def test_api_route_plan_honors_terrain_parameters_post_and_get(self, app, client, monkeypatch):
        """POST and GET /api/route/plan honor avoid_terrain, max_ceiling_ft, terrain_buffer_ft and return them in JSON."""
        from aerofuel import faa_sua, local_router, routes, terrain
        from aerofuel.local_router import clear_route_plan_cache

        # Cover KSQL (37.51, -122.25) -> KSAN (32.73, -117.19) with a 12,500 ft ridge right across track midpoint (35.12, -119.72)
        grid = _make_synthetic_mountain_grid(
            rows=180,
            cols=210,
            min_lat=32.0,
            max_lat=38.0,
            min_lon=-123.0,
            max_lon=-116.0,
            wall_lon_min=-120.3,
            wall_lon_max=-119.1,
            wall_lat_min=34.8,
            wall_lat_max=35.4,
            pass_lat_min=None,
            pass_lat_max=None,
        )
        empty_suas = {"airspaces": []}

        monkeypatch.setattr(terrain, "load_terrain_grid", lambda *a, **kw: grid)
        if hasattr(local_router, "load_terrain_grid"):
            monkeypatch.setattr(local_router, "load_terrain_grid", lambda *a, **kw: grid)
        monkeypatch.setattr(faa_sua, "load_sua_data", lambda *a, **kw: empty_suas)
        if hasattr(local_router, "load_sua_data"):
            monkeypatch.setattr(local_router, "load_sua_data", lambda *a, **kw: empty_suas)
        # Hermetic 2-airport catalog so live DB fuel prices never divert KSQL->KSAN away from the synthetic ridge
        ksql_fix = {"icao": "KSQL", "faa": "SQL", "name": "San Carlos", "state": "CA", "country": "US", "lat": 37.5119, "lon": -122.2495, "best_price": 7.50, "fbos": [{"name": "SQL", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.50}}}], "runways": [{"length_ft": 2600, "surface": "ASPH", "lighted": True}]}
        ksan_fix = {"icao": "KSAN", "faa": "SAN", "name": "San Diego Intl", "state": "CA", "country": "US", "lat": 32.7336, "lon": -117.1897, "best_price": 8.00, "fbos": [{"name": "SAN", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 8.00}}}], "runways": [{"length_ft": 9400, "surface": "ASPH", "lighted": True}]}
        _fix_map = {"KSQL": ksql_fix, "KSAN": ksan_fix}
        monkeypatch.setattr(routes, "load_catalog", lambda *a, **kw: {"airports": [ksql_fix, ksan_fix]})
        monkeypatch.setattr(routes, "find_catalog_airport", lambda code, **kw: _fix_map.get((code or "").upper()))

        routes._LOCAL_ROUTE_IP_BUCKETS.clear()
        clear_route_plan_cache()
        try:
            with app.app_context():
                # 1. POST with avoid_terrain=True, max_ceiling_ft=11000, terrain_buffer_ft=2000 (max_allowed=9000)
                r_post = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "KSQL",
                        "destination": "KSAN",
                        "usable_gal": 42,
                        "tas_kts": 155,
                        "gph": 9.0,
                        "dest_fuel_mode": "min_reserve",
                        "cruise_alt_ft": 10000,
                        "max_ceiling_ft": 11000,
                        "avoid_terrain": True,
                        "terrain_buffer_ft": 2000,
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_post.status_code == 200, r_post.get_json()
                dp = r_post.get_json()
                assert dp["success"] is True
                assert dp["avoid_terrain"] is True
                assert dp["max_ceiling_ft"] == 11000
                assert dp["terrain_buffer_ft"] == 2000
                assert dp["eff_alt_cap_ft"] == 11000
                assert dp["terrain_rerouted"] is True
                assert dp["max_terrain_ft"] <= 9000

                # 2. POST with avoid_terrain=False flies direct over ridge
                r_post_off = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "KSQL",
                        "destination": "KSAN",
                        "usable_gal": 42,
                        "tas_kts": 155,
                        "gph": 9.0,
                        "dest_fuel_mode": "min_reserve",
                        "cruise_alt_ft": 10000,
                        "avoid_terrain": False,
                        "terrain_buffer_ft": 1000,
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_post_off.status_code == 200
                dp_off = r_post_off.get_json()
                assert dp_off["avoid_terrain"] is False
                assert dp_off["terrain_rerouted"] is False
                assert dp_off["max_terrain_ft"] >= 12000

                # 3. GET with avoid_terrain=1, max_ceiling_ft=14500, terrain_buffer_ft=1500 clears ridge directly
                r_get = client.get(
                    "/api/route/plan?origin=KSQL&destination=KSAN&usable_gal=42&tas_kts=155&gph=9.0"
                    "&dest_fuel_mode=min_reserve&cruise_alt_ft=10000&avoid_terrain=1"
                    "&max_ceiling_ft=14500&terrain_buffer_ft=1500"
                )
                assert r_get.status_code == 200, r_get.get_json()
                dg = r_get.get_json()
                assert dg["avoid_terrain"] is True
                assert dg["max_ceiling_ft"] == 14500
                assert dg["terrain_buffer_ft"] == 1500
                assert dg["terrain_rerouted"] is False
                assert dg["max_terrain_ft"] >= 12000

                # 4. GET aliases max_ceiling & terrain_buffer work too
                r_alias = client.get(
                    "/api/route/plan?origin=KSQL&destination=KSAN&dest_fuel_mode=min_reserve"
                    "&max_ceiling=13500&terrain_buffer=2000"
                )
                assert r_alias.status_code == 200
                da = r_alias.get_json()
                assert da["max_ceiling_ft"] == 13500
                assert da["terrain_buffer_ft"] == 2000
        finally:
            routes._LOCAL_ROUTE_IP_BUCKETS.clear()
            clear_route_plan_cache()


class TestWhatIfPriceOverrides:
    """Phase E (v4.8.0) tests for What-If temporary price_overrides, break-even pricing, cache/mutation safety, and API validation."""

    def test_price_overrides_shift_optimal_stop_and_compute_breakeven(self):
        """Temporary price_overrides shifts optimal fuel stop to overridden airport and exposes price_simulated & breakeven_price."""
        from aerofuel.local_router import clear_route_plan_cache

        clear_route_plan_cache()
        # ~320 NM per leg at lat 38N -> requires 1 intermediate stop (direct ~642 NM > safe leg ~576 NM)
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=7.40)
        cheap_mid = _make_airport("KCHP", lat=38.0, lon=-113.2, price=4.80)
        alt_mid = _make_airport("KALT", lat=38.2, lon=-113.2, price=6.40)
        dest = _make_airport("KDST", lat=38.0, lon=-106.4, price=9.20)
        catalog = [orig, cheap_mid, alt_mid, dest]

        # 1. Baseline without overrides chooses KCHP ($4.80)
        base = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="top_off_at_dest",
        )
        assert base["success"] is True
        assert base["what_if_active"] is False
        assert base["price_overrides"] == {}
        assert [s["airport_code"] for s in base["stops"]] == ["KORG", "KCHP", "KDST"]
        assert all(s["price_simulated"] is False for s in base["stops"])

        cand_alt = next((c for c in base["corridor_candidates"] if c["icao"] == "KALT"), None)
        assert cand_alt is not None
        assert cand_alt["price_simulated"] is False
        assert cand_alt["breakeven_price"] is not None
        assert cand_alt["breakeven_price"] < cand_alt["price_num"]

        # 2. Override KALT down to $4.10 -> optimal fuel stop shifts from KCHP to KALT
        sim = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="top_off_at_dest",
            price_overrides={"kalt": 4.10},
        )
        assert sim["success"] is True
        assert sim["what_if_active"] is True
        assert sim["price_overrides"] == {"KALT": 4.10}
        assert [s["airport_code"] for s in sim["stops"]] == ["KORG", "KALT", "KDST"]

        stop_by_code = {s["airport_code"]: s for s in sim["stops"]}
        assert stop_by_code["KALT"]["price_simulated"] is True
        assert stop_by_code["KALT"]["price_num"] == 4.10
        assert stop_by_code["KORG"]["price_simulated"] is False
        assert stop_by_code["KDST"]["price_simulated"] is False

        cand_chp = next((c for c in sim["corridor_candidates"] if c["icao"] == "KCHP"), None)
        assert cand_chp is not None
        assert cand_chp["price_simulated"] is False
        assert cand_chp["breakeven_price"] is not None
        assert 0.0 < cand_chp["breakeven_price"] < cand_chp["price_num"]

    def test_price_overrides_zero_mutation_and_zero_cache_pollution(self):
        """What-If overrides never mutate catalog/origin/dest dicts and completely bypass _ROUTE_CACHE."""
        import copy
        from aerofuel.local_router import _ROUTE_CACHE, clear_route_plan_cache

        clear_route_plan_cache()
        orig = _make_airport("KORG", lat=38.0, lon=-120.0, price=7.40)
        cheap_mid = _make_airport("KCHP", lat=38.0, lon=-113.2, price=5.10)
        alt_mid = _make_airport("KALT", lat=38.15, lon=-113.2, price=6.60)
        dest = _make_airport("KDST", lat=38.0, lon=-106.4, price=9.20)
        catalog = [orig, cheap_mid, alt_mid, dest]

        orig_snap = copy.deepcopy(orig)
        dest_snap = copy.deepcopy(dest)
        catalog_snap = copy.deepcopy(catalog)

        # 1. Calling with price_overrides on an EMPTY cache must leave _ROUTE_CACHE empty
        sim1 = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="top_off_at_dest",
            price_overrides={"KALT": 3.95, "KORG": 5.50, "KDST": 6.25},
        )
        assert sim1["success"] is True
        assert sim1["what_if_active"] is True
        assert [s["airport_code"] for s in sim1["stops"]] == ["KORG", "KALT", "KDST"]
        assert sim1["stops"][0]["price_num"] == 5.50
        assert sim1["stops"][1]["price_num"] == 3.95
        assert sim1["stops"][2]["price_num"] == 6.25
        assert len(_ROUTE_CACHE) == 0

        # Zero mutation of original dicts
        assert orig == orig_snap
        assert dest == dest_snap
        assert catalog == catalog_snap
        assert all("price_simulated" not in a for a in catalog)

        # 2. Normal call populates cache with real unsimulated prices
        normal1 = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="top_off_at_dest",
        )
        assert normal1["success"] is True
        assert normal1["what_if_active"] is False
        assert normal1["price_overrides"] == {}
        assert [s["airport_code"] for s in normal1["stops"]] == ["KORG", "KCHP", "KDST"]
        assert normal1["stops"][1]["price_num"] == 5.10
        assert all(s["price_simulated"] is False for s in normal1["stops"])
        cache_len_before = len(_ROUTE_CACHE)
        assert cache_len_before == 1

        # 3. Another What-If call bypasses the populated cache (does not read stale real result or overwrite cache)
        sim2 = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="top_off_at_dest",
            price_overrides={"KALT": 3.80},
        )
        assert sim2["success"] is True
        assert sim2["what_if_active"] is True
        assert sim2["stops"][1]["airport_code"] == "KALT"
        assert sim2["stops"][1]["price_num"] == 3.80
        assert sim2["stops"][1]["price_simulated"] is True
        assert len(_ROUTE_CACHE) == cache_len_before

        # 4. Subsequent normal call still returns real prices & what_if_active=False
        normal2 = compute_local_route(
            orig, dest, catalog,
            usable_gal=42.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="top_off_at_dest",
        )
        assert normal2["success"] is True
        assert normal2["what_if_active"] is False
        assert normal2["price_overrides"] == {}
        assert [s["airport_code"] for s in normal2["stops"]] == ["KORG", "KCHP", "KDST"]
        assert normal2["stops"][1]["price_num"] == 5.10
        assert orig == orig_snap and dest == dest_snap and catalog == catalog_snap

    def test_api_route_plan_price_overrides_validation_and_execution(self, app, client, tmp_path, monkeypatch):
        """POST /api/route/plan requires a registered pilot session for price_overrides (401 anon), accepts valid overrides when signed in (200), and rejects invalid payloads (400)."""
        from aerofuel import routes
        from aerofuel.auth import AuthStore
        from aerofuel.local_router import clear_route_plan_cache

        routes._LOCAL_ROUTE_IP_BUCKETS.clear()
        clear_route_plan_cache()
        hdrs = {"X-Requested-With": "XMLHttpRequest"}
        temp_auth = AuthStore(db_path=str(tmp_path / "whatif_auth.db"))
        monkeypatch.setattr(routes, "auth_store", temp_auth)

        try:
            with app.app_context():
                # 0. Unauthenticated caller sending price_overrides is rejected with 401 auth_required
                r_anon_ov = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "KSQL",
                        "destination": "KDEN",
                        "usable_gal": 42,
                        "tas_kts": 155,
                        "gph": 9.0,
                        "price_overrides": {"KSQL": 4.25},
                    },
                    headers=hdrs,
                )
                assert r_anon_ov.status_code == 401, r_anon_ov.get_json()
                d_anon_ov = r_anon_ov.get_json()
                assert d_anon_ov["success"] is False
                assert d_anon_ov["code"] == "auth_required"

                # Anonymous caller WITHOUT price_overrides still works normally (200)
                r_anon_norm = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "KSQL",
                        "destination": "KDEN",
                        "usable_gal": 42,
                        "tas_kts": 155,
                        "gph": 9.0,
                    },
                    headers=hdrs,
                )
                assert r_anon_norm.status_code == 200
                assert r_anon_norm.get_json()["what_if_active"] is False

                # Sign in a registered + verified pilot
                reg = temp_auth.register_with_password("whatif.pilot@gmail.com", "SafePass123!", ip="127.0.0.1")
                ok_v, _msg_v, user = temp_auth.verify_code("whatif.pilot@gmail.com", reg["code"], ip="127.0.0.1")
                assert ok_v and user is not None
                r_login = client.post(
                    "/api/auth/login",
                    json={"email": "whatif.pilot@gmail.com", "password": "SafePass123!"},
                    headers=hdrs,
                )
                assert r_login.status_code == 200, r_login.get_json()

                # 1. Valid price_overrides succeeds (200) with what_if_active=True and no-store header
                r_ok = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "KSQL",
                        "destination": "KDEN",
                        "usable_gal": 42,
                        "tas_kts": 155,
                        "gph": 9.0,
                        "price_overrides": {"ksql": 4.25, "KDEN": 5.50},
                    },
                    headers=hdrs,
                )
                assert r_ok.status_code == 200, r_ok.get_json()
                assert r_ok.headers.get("Cache-Control") == "no-store"
                d_ok = r_ok.get_json()
                assert d_ok["success"] is True
                assert d_ok["what_if_active"] is True
                assert d_ok["price_overrides"] == {"KSQL": 4.25, "KDEN": 5.5}
                assert d_ok["stops"][0]["price_simulated"] is True
                assert d_ok["stops"][-1]["price_simulated"] is True
                assert any("breakeven_price" in c and "price_simulated" in c for c in d_ok["corridor_candidates"])

                # Subsequent normal call returns real prices (what_if_active=False)
                r_norm = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "KSQL",
                        "destination": "KDEN",
                        "usable_gal": 42,
                        "tas_kts": 155,
                        "gph": 9.0,
                    },
                    headers=hdrs,
                )
                assert r_norm.status_code == 200
                d_norm = r_norm.get_json()
                assert d_norm["what_if_active"] is False
                assert d_norm["price_overrides"] == {}
                assert all(s["price_simulated"] is False for s in d_norm["stops"])

                # 2. Invalid negative price (-1) -> 400
                r_neg = client.post(
                    "/api/route/plan",
                    json={"origin": "KSQL", "destination": "KSAN", "price_overrides": {"KSQL": -1}},
                    headers=hdrs,
                )
                assert r_neg.status_code == 400

                # 3. Invalid excessive price (99.99) -> 400
                r_hi = client.post(
                    "/api/route/plan",
                    json={"origin": "KSQL", "destination": "KSAN", "price_overrides": {"KSQL": 99.99}},
                    headers=hdrs,
                )
                assert r_hi.status_code == 400

                # 4. Invalid boolean / non-numeric price -> 400
                r_bool = client.post(
                    "/api/route/plan",
                    json={"origin": "KSQL", "destination": "KSAN", "price_overrides": {"KSQL": True}},
                    headers=hdrs,
                )
                assert r_bool.status_code == 400

                # 5. Invalid ICAO code -> 400
                r_icao = client.post(
                    "/api/route/plan",
                    json={"origin": "KSQL", "destination": "KSAN", "price_overrides": {"BAD CODE!": 5.50}},
                    headers=hdrs,
                )
                assert r_icao.status_code == 400

                # 6. Non-dict price_overrides -> 400
                r_list = client.post(
                    "/api/route/plan",
                    json={"origin": "KSQL", "destination": "KSAN", "price_overrides": ["KSQL"]},
                    headers=hdrs,
                )
                assert r_list.status_code == 400

                # 7. > 15 overrides -> 400
                too_many = {f"K{i:03d}": 5.25 for i in range(16)}
                r_many = client.post(
                    "/api/route/plan",
                    json={"origin": "KSQL", "destination": "KSAN", "price_overrides": too_many},
                    headers=hdrs,
                )
                assert r_many.status_code == 400
                assert "15" in r_many.get_json()["message"]
        finally:
            routes._LOCAL_ROUTE_IP_BUCKETS.clear()
            clear_route_plan_cache()

    def test_uncapped_jet_fuel_burn_and_tank_capacity(self, app, client, tmp_path):
        """Jet aircraft profiles and route planning accept uncapped GPH, usable fuel, buy gallons, and operating $/hr."""
        from aerofuel import routes
        from aerofuel.auth import AuthStore
        from aerofuel.local_router import clear_route_plan_cache

        routes._LOCAL_ROUTE_IP_BUCKETS.clear()
        clear_route_plan_cache()

        # 1. AuthStore preferences accept jet-scale numbers (>120 GPH, >600 gal usable, >300 buy, >1000 $/hr, >450 kts)
        temp_auth = AuthStore(db_path=str(tmp_path / "jet_auth.db"))
        reg = temp_auth.register_with_password("jet.pilot@gmail.com", "SafePass123!", ip="127.0.0.1")
        ok_v, _msg, user = temp_auth.verify_code("jet.pilot@gmail.com", reg["code"], ip="127.0.0.1")
        assert ok_v and user is not None

        ok_p, msg_p, saved_user = temp_auth.update_user_preferences(
            user["id"],
            preferences={
                "airplanes": [{
                    "id": "g550",
                    "name": "Gulfstream G550",
                    "fuelType": "Jet-A",
                    "tas": 510,
                    "gph": 480.5,
                    "usableGal": 6100,
                    "reserveMin": 45,
                    "buyGal": 1500,
                    "opCostPerHr": 4200,
                    "pavedOnly": True,
                }],
                "active_airplane_id": "g550",
                "default_airplane_id": "g550",
            },
        )
        assert ok_p, msg_p
        plane = saved_user["preferences"]["airplanes"][0]
        assert plane["gph"] == 480.5
        assert plane["usableGal"] == 6100
        assert plane["tas"] == 510
        assert plane["buyGal"] == 1500
        assert plane["opCostPerHr"] == 4200

        # 2. POST /api/route/plan honors high jet GPH & usable_gal without clamping to 120 GPH / 600 gal
        try:
            with app.app_context():
                r_jet = client.post(
                    "/api/route/plan",
                    json={
                        "origin": "KSQL",
                        "destination": "KDEN",
                        "tas_kts": 510,
                        "gph": 480.5,
                        "usable_gal": 2400,
                        "start_gal": 2400,
                        "reserve_min": 45,
                        "fuel_type": "Jet-A",
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_jet.status_code == 200, r_jet.get_json()
                d_jet = r_jet.get_json()
                assert d_jet["success"] is True
                assert d_jet["aircraft"]["gph"] == 480.5
                assert d_jet["aircraft"]["usable_gal"] == 2400.0
                assert d_jet["aircraft"]["tas_kts"] == 510.0
        finally:
            routes._LOCAL_ROUTE_IP_BUCKETS.clear()
            clear_route_plan_cache()


class TestCrossBorderCanadaRouting:
    """Phase F1 (v4.9.0) tests for cross-border US <-> Canada route metadata, stops, and multi-stop corridor routing."""

    def test_cross_border_flag_and_countries_us_to_ca_and_domestic(self):
        """US -> CA sets cross_border=True and countries=['CA','US']; US -> US and CA -> CA set cross_border=False."""
        from aerofuel.local_router import clear_route_plan_cache

        clear_route_plan_cache()
        ksql = _make_airport("KSQL", lat=37.5119, lon=-122.2495, price=7.40, country="US")
        keug = _make_airport("KEUG", lat=44.1246, lon=-123.2120, price=5.40, country="US")
        kpae = _make_airport("KPAE", lat=47.9063, lon=-122.2816, price=6.10, country="US")
        cyyj = _make_airport("CYYJ", lat=48.6469, lon=-123.4258, price=6.72, country="CA", faa_reports_fuel=False)
        cyvr = _make_airport("CYVR", lat=49.1939, lon=-123.1844, price=6.95, country="CA", faa_reports_fuel=False)
        cylw = _make_airport("CYLW", lat=49.9561, lon=-119.3778, price=None, country="CA", faa_reports_fuel=False)
        cyyc = _make_airport("CYYC", lat=51.1139, lon=-114.0203, price=6.60, country="CA", faa_reports_fuel=False)
        catalog = [ksql, keug, kpae, cyyj, cyvr, cylw, cyyc]

        # 1. Cross-border multi-stop US -> CA (KSQL -> CYYJ, ~675 NM, stops at cheap US corridor stop)
        res_xb = compute_local_route(
            ksql, cyyj, catalog,
            usable_gal=42.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="top_off_at_dest",
            avoid_terrain=False, sua_airspaces=[],
        )
        assert res_xb["success"] is True
        assert res_xb["cross_border"] is True
        assert res_xb["countries"] == ["CA", "US"]
        assert res_xb["origin_country"] == "US"
        assert res_xb["destination_country"] == "CA"
        assert res_xb["stops"][0]["country"] == "US"
        assert res_xb["stops"][-1]["country"] == "CA"
        assert all(s.get("country") in ("US", "CA") for s in res_xb["stops"])
        assert res_xb["routes"][0]["cross_border"] is True
        assert res_xb["routes"][0]["countries"] == ["CA", "US"]

        # 2. Domestic US -> US (KSQL -> KPAE)
        res_us = compute_local_route(
            ksql, kpae, catalog,
            usable_gal=42.0, reserve_min=45.0, tas_kts=155.0, gph=9.0,
            dest_fuel_mode="top_off_at_dest",
            avoid_terrain=False, sua_airspaces=[],
        )
        assert res_us["success"] is True
        assert res_us["cross_border"] is False
        assert res_us["countries"] == ["US"]
        assert res_us["origin_country"] == "US"
        assert res_us["destination_country"] == "US"
        assert all(s["country"] == "US" for s in res_us["stops"])

        # 3. Domestic CA -> CA (CYVR -> CYYC with short range requiring unpriced Canadian bridge stop CYLW)
        res_ca = compute_local_route(
            cyvr, cyyc, catalog,
            usable_gal=26.0, reserve_min=45.0, tas_kts=120.0, gph=8.5,
            dest_fuel_mode="top_off_at_dest",
            avoid_terrain=False, sua_airspaces=[],
        )
        assert res_ca["success"] is True
        assert res_ca["cross_border"] is False
        assert res_ca["countries"] == ["CA"]
        assert res_ca["origin_country"] == "CA"
        assert res_ca["destination_country"] == "CA"
        assert any(s["airport_code"] == "CYLW" and s["country"] == "CA" for s in res_ca["stops"])
        clear_route_plan_cache()

    def test_no_fuel_destination_and_origin_never_estimate_price_or_top_off(self):
        """When destination or origin has no_fuel_reported=True (e.g. A34 Dayton Valley),
        router must never invent ~$6.99 Est. Price, fake SS badge, or plan a Top-Off purchase there."""
        from aerofuel.local_router import clear_route_plan_cache, compute_local_route

        clear_route_plan_cache()
        e16 = {
            "icao": "E16",
            "faa": "E16",
            "name": "San Martin Airport",
            "city": "San Martin",
            "state": "CA",
            "country": "US",
            "lat": 37.0816,
            "lon": -121.5969,
            "best_price": 8.99,
            "no_fuel_reported": False,
            "faa_reports_fuel": True,
            "fbos": [{"name": "County SS", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 8.99}}}],
            "runways": [{"length_ft": 3095, "surface": "ASPH", "lighted": True}],
        }
        a34 = {
            "icao": "A34",
            "faa": "A34",
            "name": "Dayton Valley Airpark",
            "city": "Dayton",
            "state": "NV",
            "country": "US",
            "lat": 39.2392,
            "lon": -119.5514,
            "best_price": None,
            "no_fuel_reported": True,
            "faa_reports_fuel": False,
            "fbos": [],
            "runways": [{"length_ft": 5343, "surface": "ASPH", "lighted": False}],
        }
        kmev = {
            "icao": "KMEV",
            "faa": "MEV",
            "name": "Minden-Tahoe Airport",
            "city": "Minden",
            "state": "NV",
            "country": "US",
            "lat": 39.0005,
            "lon": -119.7511,
            "best_price": 7.25,
            "no_fuel_reported": False,
            "faa_reports_fuel": True,
            "fbos": [{"name": "Minden FBO", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.25}}}],
            "runways": [{"length_ft": 7400, "surface": "ASPH", "lighted": True}],
        }
        catalog = [e16, kmev, a34]

        # 1. Destination A34 has no fuel — even with dest_fuel_mode='top_off_at_dest'
        res_dest = compute_local_route(
            e16, a34, catalog,
            usable_gal=40.0, start_gal=40.0, reserve_min=45.0, tas_kts=155.0, gph=8.5,
            dest_fuel_mode="top_off_at_dest",
            avoid_terrain=False, sua_airspaces=[],
        )
        assert res_dest["success"] is True
        dest_stop = res_dest["stops"][-1]
        assert dest_stop["airport_code"] == "A34"
        assert dest_stop["no_fuel_reported"] is True
        assert dest_stop["price_estimated"] is False
        assert dest_stop["price"] == ""
        assert dest_stop["price_num"] is None
        assert dest_stop["service"] == ""
        assert dest_stop["buy_gal"] == 0.0
        assert dest_stop["stop_cost_usd"] == 0.0
        assert dest_stop["fuel_action"] == "arrive"

        # 2. Origin A34 has no fuel — must never plan an origin fuel purchase even if start_gal < usable_gal
        res_orig = compute_local_route(
            a34, e16, catalog,
            usable_gal=40.0, start_gal=30.0, reserve_min=45.0, tas_kts=155.0, gph=8.5,
            can_fuel_at_origin=True,
            dest_fuel_mode="top_off_at_dest",
            avoid_terrain=False, sua_airspaces=[],
        )
        assert res_orig["success"] is True
        orig_stop = res_orig["stops"][0]
        assert orig_stop["airport_code"] == "A34"
        assert orig_stop["no_fuel_reported"] is True
        assert orig_stop["price_estimated"] is False
        assert orig_stop["price"] == ""
        assert orig_stop["service"] == ""
        assert orig_stop["buy_gal"] == 0.0
        assert orig_stop["departure_fuel_gal"] == 30.0
        clear_route_plan_cache()
