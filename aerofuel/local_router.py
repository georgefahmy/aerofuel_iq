#!/usr/bin/env python3
"""
local_router.py
100% local multi-stop aviation fuel route optimizer for AeroFuel IQ.
Computes cheapest and shortest cross-country fuel routes using cached
OurAirports + AirNav + pilot-reported data with zero upstream AirNav calls.
"""

from __future__ import annotations

import heapq
import math
import statistics
from typing import Any, Dict, List, Optional, Tuple

PISTON_FUELS = ("100LL", "94UL", "100UL", "100R", "Mogas")
_CARDINALS = (
    "N", "NNE", "NE", "ENE",
    "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW",
    "W", "WNW", "NW", "NNW",
)


def _haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in nautical miles."""
    r_nm = 3440.065
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2.0) ** 2
    return 2.0 * r_nm * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> int:
    """Initial true bearing in whole degrees [0, 359]."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_lam = math.radians(lon2 - lon1)
    y = math.sin(d_lam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(d_lam)
    bearing = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    return int(round(bearing)) % 360


def _cardinal_dir(deg: int) -> str:
    idx = int((deg + 11.25) // 22.5) % 16
    return _CARDINALS[idx]


def _longest_runway_ft(apt: Dict[str, Any]) -> int:
    best = 0
    for rwy in apt.get("runways") or []:
        if isinstance(rwy, dict):
            try:
                length = int(float(rwy.get("length") or 0))
                if length > best:
                    best = length
            except (TypeError, ValueError):
                continue
    return best


def _normalize_service_filter(service_type: str) -> str:
    s = (service_type or "any").strip().lower()
    if s in ("self", "ss", "self-serve", "self_serve"):
        return "Self-Serve"
    if s in ("full", "fs", "full-serve", "full_serve"):
        return "Full-Serve"
    return "any"


def _normalize_fuel_filter(fuel_type: str) -> str:
    f = (fuel_type or "all").strip()
    if not f or f.lower() == "all":
        return "all"
    fl = f.lower()
    mapping = {
        "100ll": "100LL",
        "94ul": "94UL",
        "ul94": "94UL",
        "100ul": "100UL",
        "g100ul": "100UL",
        "100r": "100R",
        "mogas": "Mogas",
        "jet-a": "Jet-A",
        "jeta": "Jet-A",
        "saf": "SAF",
    }
    return mapping.get(fl, f)


def _best_matching_fuel_price(
    apt: Dict[str, Any],
    fuel_type: str = "all",
    service_type: str = "any",
) -> Tuple[Optional[float], Optional[str], Optional[str]]:
    """
    Find the lowest price at an airport matching fuel_type and service_type.
    Returns (price, fuel_label, source_label).
    """
    req_fuel = _normalize_fuel_filter(fuel_type)
    req_service = _normalize_service_filter(service_type)

    best_ll_price: Optional[float] = None
    best_ll_label: Optional[str] = None
    best_ll_source: Optional[str] = None
    best_price: Optional[float] = None
    best_label: Optional[str] = None
    best_source: Optional[str] = None

    for fbo in apt.get("fbos") or []:
        if not isinstance(fbo, dict):
            continue
        is_pilot = bool(fbo.get("pilot_reported"))
        for _key, f_obj in (fbo.get("fuels") or {}).items():
            if not isinstance(f_obj, dict):
                continue
            pval = f_obj.get("price")
            if pval is None:
                continue
            try:
                pnum = float(pval)
            except (TypeError, ValueError):
                continue
            if pnum <= 0:
                continue

            ftype = f_obj.get("type") or ""
            fsvc = f_obj.get("service") or "Self-Serve"

            if req_fuel == "all":
                if ftype not in PISTON_FUELS:
                    continue
            elif ftype.lower() != req_fuel.lower():
                continue

            if req_service != "any" and fsvc != req_service:
                continue

            rounded = round(pnum, 2)
            label = f_obj.get("label") or f"{ftype} ({fsvc})"
            source = "Pilot Reported" if (is_pilot or f_obj.get("pilot_reported")) else (apt.get("source") or "AirNav Cache")

            if req_fuel == "all" and ftype.upper() == "100LL":
                if best_ll_price is None or pnum < best_ll_price:
                    best_ll_price = rounded
                    best_ll_label = label
                    best_ll_source = source
            elif best_price is None or pnum < best_price:
                best_price = rounded
                best_label = label
                best_source = source

    if req_fuel == "all" and best_ll_price is not None:
        return best_ll_price, best_ll_label, best_ll_source

    if best_price is not None:
        return best_price, best_label, best_source

    fallback_price = apt.get("best_price")
    if fallback_price is not None and req_fuel in ("all", "100LL") and req_service == "any":
        try:
            pnum = round(float(fallback_price), 2)
            if pnum > 0:
                return pnum, apt.get("primary_fuel") or "100LL", apt.get("source") or "AirNav Cache"
        except (TypeError, ValueError):
            pass

    return None, None, None


def _dijkstra_path(
    nodes: List[Dict[str, Any]],
    dist_matrix: List[List[float]],
    dist_to_dest: List[float],
    range_nm: float,
    speed_kts: float,
    gph: float,
    eff_prices: List[float],
    node_penalties: List[float],
    mode: str = "cost",
) -> Optional[List[int]]:
    """
    Find optimal node index path from 0 (origin) to len(nodes)-1 (dest).
    mode='cost' optimizes total fuel cost; mode='distance' minimizes distance + stop penalty.
    """
    n = len(nodes)
    dest_idx = n - 1
    inf = float("inf")
    best_cost = [inf] * n
    prev = [-1] * n
    best_cost[0] = 0.0
    pq: List[Tuple[float, int]] = [(0.0, 0)]

    while pq:
        cur_w, u = heapq.heappop(pq)
        if cur_w > best_cost[u]:
            continue
        if u == dest_idx:
            break

        u_to_dest = dist_to_dest[u]
        u_price = eff_prices[u] * node_penalties[u]

        for v in range(1, n):
            if v == u:
                continue
            leg_nm = dist_matrix[u][v]
            if leg_nm <= 0.0 or leg_nm > range_nm:
                continue
            if v != dest_idx and dist_to_dest[v] >= u_to_dest:
                continue

            if mode == "distance":
                edge_w = leg_nm + (12.0 if v != dest_idx else 0.0)
            else:
                leg_gal = (leg_nm / speed_kts) * gph
                stop_overhead_gal = 1.5 if u != 0 else 0.0
                edge_w = (leg_gal + stop_overhead_gal) * u_price

            cand_w = cur_w + edge_w
            if cand_w < best_cost[v]:
                best_cost[v] = cand_w
                prev[v] = u
                heapq.heappush(pq, (cand_w, v))

    if prev[dest_idx] == -1:
        return None

    path = []
    cur = dest_idx
    while cur != -1:
        path.append(cur)
        cur = prev[cur]
    path.reverse()
    return path


def _score_path(
    path: List[int],
    dist_matrix: List[List[float]],
    speed_kts: float,
    gph: float,
    eff_prices: List[float],
) -> Dict[str, Any]:
    total_nm = 0.0
    max_leg_nm = 0.0
    est_fuel_cost = 0.0
    est_fuel_gal = 0.0

    for idx in range(len(path) - 1):
        u = path[idx]
        v = path[idx + 1]
        leg_nm = dist_matrix[u][v]
        total_nm += leg_nm
        if leg_nm > max_leg_nm:
            max_leg_nm = leg_nm

        leg_gal = (leg_nm / speed_kts) * gph
        stop_overhead_gal = 1.5 if u != 0 else 0.0
        est_fuel_gal += leg_gal + stop_overhead_gal
        est_fuel_cost += (leg_gal + stop_overhead_gal) * eff_prices[u]

    return {
        "path": path,
        "total_nm": total_nm,
        "max_leg_nm": max_leg_nm,
        "est_fuel_cost": round(est_fuel_cost, 2),
        "est_fuel_gal": round(est_fuel_gal, 1),
    }


def compute_local_route(
    origin_apt: Dict[str, Any],
    dest_apt: Dict[str, Any],
    catalog_airports: List[Dict[str, Any]],
    range_nm: float = 400.0,
    speed_kts: float = 135.0,
    gph: float = 8.0,
    fuel_type: str = "all",
    service_type: str = "any",
    min_runway_ft: int = 0,
    selected_route: int = 0,
    max_routes: int = 5,
) -> Dict[str, Any]:
    """
    Compute optimal and alternative fuel routes purely from local catalog & cached data.
    """
    origin_icao = (origin_apt.get("icao") or "").upper().strip()
    dest_icao = (dest_apt.get("icao") or "").upper().strip()
    range_nm = max(50.0, min(float(range_nm or 400.0), 3000.0))
    speed_kts = max(40.0, min(float(speed_kts or 135.0), 400.0))
    gph = max(2.0, min(float(gph or 8.0), 100.0))
    min_runway_ft = max(0, int(min_runway_ft or 0))
    req_fuel = _normalize_fuel_filter(fuel_type)
    req_service = _normalize_service_filter(service_type)

    if origin_icao == dest_icao:
        return {
            "success": False,
            "error": "Origin and destination airports must be different.",
            "engine": "local",
            "routes": [],
            "stops": [],
            "route_string": "",
        }

    o_lat, o_lon = origin_apt.get("lat"), origin_apt.get("lon")
    d_lat, d_lon = dest_apt.get("lat"), dest_apt.get("lon")
    if o_lat is None or o_lon is None or d_lat is None or d_lon is None:
        return {
            "success": False,
            "error": "Origin or destination airport is missing coordinates.",
            "engine": "local",
            "routes": [],
            "stops": [],
            "route_string": "",
        }

    direct_nm = _haversine_nm(float(o_lat), float(o_lon), float(d_lat), float(d_lon))
    corridor_limit = max(direct_nm * 1.32, direct_nm + 90.0)

    candidates: List[Tuple[float, float, float, Dict[str, Any], float, Optional[str], Optional[str], bool]] = []
    for apt in catalog_airports:
        icao = (apt.get("icao") or "").upper().strip()
        if not icao or icao in (origin_icao, dest_icao):
            continue
        lat, lon = apt.get("lat"), apt.get("lon")
        if lat is None or lon is None:
            continue
        if min_runway_ft > 0 and _longest_runway_ft(apt) < min_runway_ft:
            continue

        price, flabel, fsource = _best_matching_fuel_price(apt, fuel_type=req_fuel, service_type=req_service)
        if price is None:
            continue

        d_orig = _haversine_nm(float(o_lat), float(o_lon), float(lat), float(lon))
        d_dest = _haversine_nm(float(lat), float(lon), float(d_lat), float(d_lon))
        if d_orig <= 10.0 or d_dest <= 10.0:
            continue
        if (d_orig + d_dest) > corridor_limit:
            continue

        is_100ll = bool(flabel and flabel.upper().startswith("100LL"))
        candidates.append((price, d_orig, d_dest, apt, price, flabel, fsource, is_100ll))

    # Spatially bucket candidates if large corridor so cross-country trips remain <30ms
    if len(candidates) > 180:
        buckets: Dict[int, List[Tuple[float, float, float, Dict[str, Any], float, Optional[str], Optional[str], bool]]] = {}
        for item in candidates:
            slice_idx = int(item[1] // 55.0)
            buckets.setdefault(slice_idx, []).append(item)
        pruned = []
        slice_sort_key = (lambda x: (0 if x[7] else 1, x[0], x[1] + x[2])) if req_fuel == "all" else (lambda x: (x[0], x[1] + x[2]))
        for slice_idx in sorted(buckets.keys()):
            slice_items = sorted(buckets[slice_idx], key=slice_sort_key)
            pruned.extend(slice_items[:18])
        if len(pruned) > 200:
            pruned.sort(key=(lambda x: (0 if x[7] else 1, x[0])) if req_fuel == "all" else (lambda x: x[0]))
            pruned = pruned[:200]
        candidates = pruned

    origin_price, origin_label, origin_source = _best_matching_fuel_price(origin_apt, fuel_type=req_fuel, service_type=req_service)
    dest_price, dest_label, dest_source = _best_matching_fuel_price(dest_apt, fuel_type=req_fuel, service_type=req_service)

    known_prices = [c[4] for c in candidates]
    if origin_price is not None:
        known_prices.append(origin_price)
    if dest_price is not None:
        known_prices.append(dest_price)
    baseline_price = round(statistics.median(known_prices), 2) if known_prices else 6.50

    nodes: List[Dict[str, Any]] = [origin_apt] + [c[3] for c in candidates] + [dest_apt]
    node_prices: List[Optional[float]] = [origin_price] + [c[4] for c in candidates] + [dest_price]
    node_sources: List[Optional[str]] = [origin_source] + [c[6] for c in candidates] + [dest_source]
    node_is_100ll: List[bool] = [False] + [c[7] for c in candidates] + [False]
    eff_prices: List[float] = [p if p is not None else baseline_price for p in node_prices]

    n = len(nodes)
    dist_matrix: List[List[float]] = [[0.0] * n for _ in range(n)]
    for i in range(n):
        lat_i, lon_i = float(nodes[i]["lat"]), float(nodes[i]["lon"])
        for j in range(i + 1, n):
            d = _haversine_nm(lat_i, lon_i, float(nodes[j]["lat"]), float(nodes[j]["lon"]))
            dist_matrix[i][j] = d
            dist_matrix[j][i] = d

    dest_idx = n - 1
    dist_to_dest = [dist_matrix[i][dest_idx] for i in range(n)]

    raw_paths: Dict[Tuple[str, ...], Dict[str, Any]] = {}

    def _register(path: Optional[List[int]]) -> None:
        if not path or len(path) < 2:
            return
        key = tuple((nodes[idx].get("icao") or "").upper() for idx in path)
        if key not in raw_paths:
            raw_paths[key] = _score_path(path, dist_matrix, speed_kts, gph, eff_prices)

    # 1. Optimal fuel-cost path (penalizing UL-only stops in default 'all' mode so 100LL wins unless unreachable)
    base_penalties = [1.0] * n
    if req_fuel == "all":
        for idx in range(1, n - 1):
            if not node_is_100ll[idx]:
                base_penalties[idx] = 3.0
    penalties = list(base_penalties)
    p_cost = _dijkstra_path(nodes, dist_matrix, dist_to_dest, range_nm, speed_kts, gph, eff_prices, penalties, mode="cost")
    _register(p_cost)

    # 2. Direct path if within aircraft range
    if direct_nm <= range_nm:
        _register([0, dest_idx])

    # 3. Shortest-distance path
    p_dist = _dijkstra_path(nodes, dist_matrix, dist_to_dest, range_nm, speed_kts, gph, eff_prices, penalties, mode="distance")
    _register(p_dist)

    # 4. Diverse alternative cheap paths by penalizing previously selected intermediate stops
    attempts = 0
    while len(raw_paths) < max_routes and attempts < max_routes * 3:
        attempts += 1
        changed = False
        for scored in list(raw_paths.values()):
            for mid_idx in scored["path"][1:-1]:
                if penalties[mid_idx] < 2.5:
                    penalties[mid_idx] *= 1.22
                    changed = True
        if not changed:
            break
        alt_path = _dijkstra_path(nodes, dist_matrix, dist_to_dest, range_nm, speed_kts, gph, eff_prices, penalties, mode="cost")
        before = len(raw_paths)
        _register(alt_path)
        if len(raw_paths) == before:
            # Penalize all intermediate nodes in last attempt a bit more aggressively
            if alt_path:
                for mid_idx in alt_path[1:-1]:
                    penalties[mid_idx] *= 1.35

    if not raw_paths:
        return {
            "success": False,
            "error": f"No reachable fuel route found within {int(round(range_nm))} nm range with current filters.",
            "engine": "local",
            "routes": [],
            "stops": [],
            "route_string": "",
        }

    def _route_sort_key(r: Dict[str, Any]) -> Tuple[int, float, float]:
        if req_fuel == "all":
            non_100ll_mids = sum(1 for mid_idx in r["path"][1:-1] if not node_is_100ll[mid_idx])
            return (non_100ll_mids, r["est_fuel_cost"], r["total_nm"])
        return (0, r["est_fuel_cost"], r["total_nm"])

    sorted_routes = sorted(raw_paths.values(), key=_route_sort_key)[:max_routes]

    if len(sorted_routes) > 1:
        baseline_cost = max(r["est_fuel_cost"] for r in sorted_routes)
    else:
        baseline_cost = ((direct_nm / speed_kts) * gph) * max(baseline_price, origin_price or 0.0)

    formatted_routes = []
    for idx, r in enumerate(sorted_routes):
        codes = [(nodes[nid].get("icao") or "").upper() for nid in r["path"]]
        savings = max(0.0, round(baseline_cost - r["est_fuel_cost"], 2))
        r["savings"] = savings
        formatted_routes.append({
            "idx": idx,
            "url": None,
            "route": " ".join(codes),
            "distance": f"{int(round(r['total_nm']))} nm",
            "longest_leg": f"{int(round(r['max_leg_nm']))} nm",
            "savings": savings,
            "est_fuel_cost": r["est_fuel_cost"],
            "est_fuel_gal": r["est_fuel_gal"],
        })

    sel_idx = max(0, min(int(selected_route or 0), len(sorted_routes) - 1))
    chosen = sorted_routes[sel_idx]
    chosen_meta = formatted_routes[sel_idx]

    stops = []
    chosen_path = chosen["path"]
    for stop_i, nid in enumerate(chosen_path):
        apt = nodes[nid]
        icao = (apt.get("icao") or "").upper()
        p_val = node_prices[nid]
        price_str = f"${p_val:.2f}" if p_val is not None else ""
        city = apt.get("city") or ""
        state = apt.get("state") or ""
        location = f"{city}, {state}".strip(", ")

        dist_next = None
        heading_next = None
        if stop_i + 1 < len(chosen_path):
            next_nid = chosen_path[stop_i + 1]
            leg_nm = dist_matrix[nid][next_nid]
            deg = _initial_bearing_deg(
                float(apt["lat"]), float(apt["lon"]),
                float(nodes[next_nid]["lat"]), float(nodes[next_nid]["lon"]),
            )
            dist_next = f"{int(round(leg_nm))} nm"
            heading_next = f"{deg:03d}° {_cardinal_dir(deg)}"

        stops.append({
            "stop_index": stop_i,
            "airport_code": icao,
            "airport_url": f"https://www.airnav.com/airport/{icao}",
            "price": price_str,
            "price_num": p_val,
            "location": location,
            "airport_name": apt.get("name") or f"{icao} Airport",
            "distance_to_next": dist_next,
            "heading_to_next": heading_next,
            "lat": apt.get("lat"),
            "lon": apt.get("lon"),
            "fuel_source": node_sources[nid] or "AirNav Cache",
            "longest_runway_ft": _longest_runway_ft(apt),
        })

    return {
        "success": True,
        "engine": "local",
        "from_cache": True,
        "origin": origin_icao,
        "destination": dest_icao,
        "range_nm": int(round(range_nm)),
        "speed_kts": int(round(speed_kts)),
        "gph": round(gph, 1),
        "fuel_type": req_fuel,
        "service_type": service_type,
        "min_runway_ft": min_runway_ft,
        "selected_route_idx": sel_idx,
        "route_string": chosen_meta["route"],
        "total_distance": chosen_meta["distance"],
        "longest_leg": chosen_meta["longest_leg"],
        "savings": chosen_meta["savings"],
        "est_fuel_cost": chosen_meta["est_fuel_cost"],
        "est_fuel_gal": chosen_meta["est_fuel_gal"],
        "routes": formatted_routes,
        "stops": stops,
    }
