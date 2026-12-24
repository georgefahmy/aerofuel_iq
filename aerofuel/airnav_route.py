import hashlib
import html
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

try:
    import airportsdata
except ImportError:
    airportsdata = None

try:
    from .airnav_client import (
        DEFAULT_USER_AGENT,
        _read_http_text,
        _urlopen_with_ssl_fallback,
        clean_text,
        parse_price_val,
        validate_allowed_https_url,
    )
    from .airnav_guard import (
        AirNavGuard,
        AirNavGuardBlocked,
        DEFAULT_ROUTE_CACHE_TTL,
        parse_retry_after,
    )
    from .db import connect_db, get_default_db_path, init_cache_tables, write_tx
except ImportError:
    from airnav_client import (
        DEFAULT_USER_AGENT,
        _read_http_text,
        _urlopen_with_ssl_fallback,
        clean_text,
        parse_price_val,
        validate_allowed_https_url,
    )
    from airnav_guard import (
        AirNavGuard,
        AirNavGuardBlocked,
        DEFAULT_ROUTE_CACHE_TTL,
        parse_retry_after,
    )
    from db import connect_db, get_default_db_path, init_cache_tables, write_tx

BASE_URL = "https://www.airnav.com/cgi-bin/"
ALLOWED_AIRNAV_HOSTS = frozenset({"www.airnav.com"})


def _validate_airnav_url(url: str) -> str:
    """Allowlist only https://www.airnav.com (exact host and https scheme)."""
    return validate_allowed_https_url(url, ALLOWED_AIRNAV_HOSTS)
HEADERS = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Encoding": "gzip",
}

# Cache for loaded airportsdata databases
_ICAO_DB = None
_LID_DB = None
_LOCAL_AIRPORTS_CACHE = None


def _load_local_airports():
    """Load airports from in-memory catalog / airports.csv for fast coordinate resolution."""
    global _LOCAL_AIRPORTS_CACHE
    if _LOCAL_AIRPORTS_CACHE is not None:
        return _LOCAL_AIRPORTS_CACHE

    _LOCAL_AIRPORTS_CACHE = {}
    try:
        try:
            from .core import load_catalog
        except ImportError:
            try:
                from core import load_catalog
            except ImportError:
                from server import load_catalog
        catalog = load_catalog()
        for apt in catalog.get("airports", []):
            icao = (apt.get("icao") or "").upper().strip()
            faa = (apt.get("faa") or "").upper().strip()
            lat = apt.get("lat")
            lon = apt.get("lon")
            if lat is not None and lon is not None:
                coords = (float(lat), float(lon), apt.get("name") or "", apt.get("city") or "", apt.get("state") or "")
                if icao:
                    _LOCAL_AIRPORTS_CACHE[icao] = coords
                if faa and faa != icao:
                    _LOCAL_AIRPORTS_CACHE[faa] = coords
    except Exception:
        pass

    return _LOCAL_AIRPORTS_CACHE


def _extract_lat_lon(text: str):
    """
    Extract decimal lat/lon from AirNav page text.
    Returns (lat, lon) or (None, None)
    """
    match = re.search(
        r"(\d{1,3}-\d{2}-\d{2}(?:\.\d+)?[NS]).*?(\d{1,3}-\d{2}-\d{2}(?:\.\d+)?[EW])",
        text,
        re.DOTALL,
    )
    if not match:
        # Try alternate format: 37-04.895N 121-35.808W
        match2 = re.search(
            r"(\d{1,3}-\d{2}(?:\.\d+)?[NS]).*?(\d{1,3}-\d{2}(?:\.\d+)?[EW])",
            text,
            re.DOTALL,
        )
        if not match2:
            return None, None

        def dm_to_dd(dm):
            dm = dm.strip()
            direction = dm[-1]
            parts = dm[:-1].split("-")
            if len(parts) != 2:
                return None
            dd = float(parts[0]) + float(parts[1]) / 60
            if direction in ["S", "W"]:
                dd *= -1
            return dd

        return dm_to_dd(match2.group(1)), dm_to_dd(match2.group(2))

    def dms_to_dd(dms):
        dms = dms.strip()
        direction = dms[-1]
        parts = dms[:-1].split("-")
        if len(parts) != 3:
            return None
        dd = float(parts[0]) + float(parts[1]) / 60 + float(parts[2]) / 3600
        if direction in ["S", "W"]:
            dd *= -1
        return dd

    lat = dms_to_dd(match.group(1))
    lon = dms_to_dd(match.group(2))
    return lat, lon


def resolve_airport_coords(code_or_url: str):
    """
    Resolve airport lat/lon using local DB first, then airportsdata (ICAO + LID),
    and finally fallback to AirNav scraping if needed.
    """
    global _ICAO_DB, _LID_DB
    if not code_or_url:
        return None, None

    code = code_or_url.rstrip("/").split("/")[-1].upper().strip()
    # 1. Check local airports cache
    local_db = _load_local_airports()
    if code in local_db:
        return local_db[code][0], local_db[code][1]
    if len(code) == 4 and code.startswith("K") and code[1:] in local_db:
        return local_db[code[1:]][0], local_db[code[1:]][1]
    if len(code) == 3 and ("K" + code) in local_db:
        return local_db["K" + code][0], local_db["K" + code][1]

    # 2. Check airportsdata library if available
    if airportsdata:
        try:
            if _ICAO_DB is None:
                _ICAO_DB = airportsdata.load("ICAO")
            if _LID_DB is None:
                _LID_DB = airportsdata.load("LID")

            data = _ICAO_DB.get(code) or _LID_DB.get(code)
            if not data and len(code) == 3:
                data = _ICAO_DB.get("K" + code)
            elif not data and len(code) == 4 and code.startswith("K"):
                data = _LID_DB.get(code[1:])

            if data and isinstance(data, dict):
                lat = data.get("lat")
                lon = data.get("lon")
                if lat is not None and lon is not None:
                    return float(lat), float(lon)
        except Exception:
            pass

    # 3. Never scrape AirNav live just for coordinate resolution
    return None, None


def _get_default_guard() -> AirNavGuard:
    try:
        from .core import airnav
        return airnav.guard
    except Exception:
        try:
            from core import airnav
            return airnav.guard
        except Exception:
            return AirNavGuard(get_default_db_path())


def _resolve_route_db_path(guard: AirNavGuard = None, db_path: str = None, cache_dir: str = None) -> str:
    if db_path:
        return os.path.abspath(db_path)
    if guard is not None and getattr(guard, "db_path", None):
        return os.path.abspath(guard.db_path)
    if cache_dir:
        return os.path.join(os.path.abspath(cache_dir), "aerofuel.db")
    try:
        from .core import airnav
        if getattr(airnav, "db_path", None):
            return os.path.abspath(airnav.db_path)
    except Exception:
        pass
    return get_default_db_path()


def _sanitize_key(val: str) -> str:
    return re.sub(r"[^A-Z0-9_]", "", (val or "").upper())


def _read_route_cache_entry(db_path: str, cache_key: str, ttl: int, allow_expired: bool = False):
    init_cache_tables(db_path)
    conn = connect_db(db_path)
    try:
        row = conn.execute(
            "SELECT cached_at, data_json FROM route_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    try:
        cached_at = float(row[0] or 0)
        if allow_expired or (time.time() - cached_at < ttl):
            return json.loads(row[1])
    except Exception:
        pass
    return None


def _write_route_cache_entry(db_path: str, cache_key: str, kind: str, data) -> None:
    init_cache_tables(db_path)
    now = time.time()
    prune_before = now - 7 * 86400
    payload_json = json.dumps(data, separators=(",", ":"))
    with write_tx(db_path) as conn:
        conn.execute(
            "INSERT INTO route_cache(cache_key, kind, cached_at, data_json) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(cache_key) DO UPDATE SET "
            "kind = excluded.kind, cached_at = excluded.cached_at, data_json = excluded.data_json",
            (cache_key, kind, now, payload_json),
        )
        conn.execute("DELETE FROM route_cache WHERE cached_at < ?", (prune_before,))


def is_route_cached(
    origin: str,
    destination: str,
    range_value: str = "400",
    selected_route: int = 0,
    cache_dir: str = None,
    cache_ttl: int = None,
    db_path: str = None,
) -> bool:
    """Return True if both the fuelplan summary and selected route detail are fresh in SQLite cache."""
    clean_origin = (origin or "").upper().strip()
    clean_dest = (destination or "").upper().strip()
    if not clean_origin or not clean_dest:
        return False

    resolved_db = _resolve_route_db_path(db_path=db_path, cache_dir=cache_dir)
    ttl = DEFAULT_ROUTE_CACHE_TTL if cache_ttl is None else int(cache_ttl)
    plan_key = f"plan_{_sanitize_key(clean_origin)}_{_sanitize_key(clean_dest)}_{_sanitize_key(str(range_value))}"

    parsed_routes = _read_route_cache_entry(resolved_db, plan_key, ttl, allow_expired=False)
    if not parsed_routes:
        return False

    selected_idx = max(0, min(int(selected_route), len(parsed_routes) - 1))
    target_route = parsed_routes[selected_idx]
    detail_hash = hashlib.sha256(target_route["url"].encode("utf-8")).hexdigest()[:16]
    detail_key = f"detail_{detail_hash}"
    return _read_route_cache_entry(resolved_db, detail_key, ttl, allow_expired=False) is not None


def _parse_fuelplan_routes(html_content: str):
    soup = BeautifulSoup(html_content, "html.parser")
    pre_tag = soup.find("pre")
    if not pre_tag:
        err_match = soup.find(string=re.compile(r"error|invalid|unknown", re.IGNORECASE))
        err_msg = clean_text(str(err_match)) if err_match else "No routes found for specified airports."
        return None, err_msg

    pre_text = pre_tag.decode_contents()
    pattern = re.compile(
        r'<a href="([^"]+)">([^<]+)</a>\s+(\d+(?:\s*(?:nm|mi))?(?:\s+\[[+-]?\d+%\])?)\s+(.+?)\s+\$?([ -]?\d+(?:\.\d+)?)'
    )
    parsed_routes = []

    for line in pre_text.split("\n"):
        if not line.strip() or "ROUTE" in line or "---" in line:
            continue

        match = pattern.search(line)
        if match:
            url_part = html.unescape(match.group(1).strip())
            full_url = urllib.parse.urljoin(BASE_URL, url_part)
            try:
                full_url = _validate_airnav_url(full_url)
            except ValueError:
                logger.warning("Rejected disallowed AirNav fuelplan href: %r", url_part[:200])
                continue
            savings_val = 0.0
            try:
                savings_val = float(match.group(5).strip())
            except Exception:
                pass

            dist_raw = clean_text(match.group(3))
            pct_match = re.search(r'(\d+)\s*(\[[+-]?\d+%\])', dist_raw)
            if pct_match:
                dist_formatted = f"{pct_match.group(1)} nm {pct_match.group(2)}"
            elif dist_raw and "nm" not in dist_raw.lower() and "mi" not in dist_raw.lower():
                dist_formatted = f"{dist_raw} nm"
            else:
                dist_formatted = dist_raw

            longest_leg_str = match.group(4).strip()
            if longest_leg_str and "nm" not in longest_leg_str.lower() and "mi" not in longest_leg_str.lower() and longest_leg_str.isdigit():
                longest_leg_formatted = f"{longest_leg_str} nm"
            else:
                longest_leg_formatted = longest_leg_str

            parsed_routes.append({
                "idx": len(parsed_routes),
                "url": full_url,
                "route": match.group(2).strip(),
                "distance": dist_formatted,
                "longest_leg": longest_leg_formatted,
                "savings": savings_val,
            })

    if not parsed_routes:
        return None, "No optimized fuel routes found between specified airports."
    return parsed_routes, None


def _parse_route_detail_stops(route_detail_html: str):
    route_soup = BeautifulSoup(route_detail_html, "html.parser")
    rows = []
    if route_soup.center and route_soup.center.table:
        rows = route_soup.center.table.find_all("tr")[1:]
    else:
        table = route_soup.find("table")
        if table:
            rows = table.find_all("tr")[1:]

    stops = []
    for i in range(0, len(rows), 2):
        airport_tds = rows[i].find_all("td")
        if not airport_tds or len(airport_tds) < 2:
            continue

        a_tag = airport_tds[0].find("a")
        airport_url = None
        if a_tag and a_tag.has_attr("href"):
            cand_url = urllib.parse.urljoin("https://www.airnav.com/", str(a_tag["href"]).strip())
            try:
                airport_url = _validate_airnav_url(cand_url)
            except ValueError:
                airport_url = None

        code_price_raw = airport_tds[0].get_text(separator="|", strip=True).split("|")
        airport_code = clean_text(code_price_raw[0]) if len(code_price_raw) > 0 else ""
        price_str = clean_text(code_price_raw[1]) if len(code_price_raw) > 1 else ""
        price_num = parse_price_val(price_str)

        loc_name_raw = airport_tds[1].get_text(separator="|", strip=True).split("|")
        location = clean_text(loc_name_raw[0]) if len(loc_name_raw) > 0 else ""
        airport_name = clean_text(loc_name_raw[1]) if len(loc_name_raw) > 1 else ""

        distance = None
        heading = None
        if i + 1 < len(rows):
            leg_tds = rows[i + 1].find_all("td")
            if len(leg_tds) >= 2:
                distance = clean_text(leg_tds[0].get_text(strip=True))
                heading = clean_text(leg_tds[1].get_text(separator=" ", strip=True))

        lat, lon = resolve_airport_coords(airport_code)

        stops.append(
            {
                "stop_index": len(stops),
                "airport_code": airport_code,
                "airport_url": airport_url,
                "price": price_str,
                "price_num": price_num,
                "location": location,
                "airport_name": airport_name,
                "distance_to_next": distance,
                "heading_to_next": heading,
                "lat": lat,
                "lon": lon,
            }
        )
    return stops


def fetch_route(
    origin: str,
    destination: str,
    range_value: str = "400",
    selected_route: int = 0,
    guard: AirNavGuard = None,
    cache_dir: str = None,
    cache_ttl: int = None,
    db_path: str = None,
):
    """
    Compute an optimized multi-stop fuel route between origin and destination
    using AirNav's Fuel Plan calculator, with 24h SQLite caching, singleflight
    coalescing, and global rate-limit guardrails.
    """
    origin = (origin or "").upper().strip()
    destination = (destination or "").upper().strip()

    if not origin or not destination:
        return {
            "success": False,
            "error": "Origin and destination airport codes are required.",
            "routes": [],
            "stops": [],
            "route_string": "",
        }

    active_guard = guard or _get_default_guard()
    resolved_db = _resolve_route_db_path(guard=active_guard, db_path=db_path, cache_dir=cache_dir)
    ttl = DEFAULT_ROUTE_CACHE_TTL if cache_ttl is None else int(cache_ttl)
    plan_ident = f"{_sanitize_key(origin)}_{_sanitize_key(destination)}_{_sanitize_key(str(range_value))}"
    plan_key = f"plan_{plan_ident}"

    plan_from_cache = False
    detail_from_cache = False
    stale_used = False

    # Step A: Fetch or load cached fuelplan summary
    parsed_routes = _read_route_cache_entry(resolved_db, plan_key, ttl, allow_expired=False)
    if parsed_routes:
        plan_from_cache = True
    else:
        with active_guard.singleflight(f"route_plan:{plan_ident}") as (_is_leader, waited):
            if waited:
                parsed_routes = _read_route_cache_entry(resolved_db, plan_key, ttl, allow_expired=False)
                if parsed_routes:
                    plan_from_cache = True

            if not parsed_routes:
                plan_url = BASE_URL + "fuelplan"
                payload = {
                    "origin": origin,
                    "destination": destination,
                    "aptsel": "a-u-0----1-A",
                    "method": "cheap",
                    "range": str(range_value),
                    "rangeunits": "nm",
                    "speed": "160",
                    "speedunits": "kt",
                    "fuelburn": "10",
                    "cheapstrategy": "safe",
                    "nroutes": "10",
                }

                try:
                    active_guard.acquire_upstream_slot("route_plan", plan_ident)
                    encoded_data = urllib.parse.urlencode(payload).encode("utf-8")
                    req = urllib.request.Request(
                        plan_url,
                        data=encoded_data,
                        headers={**HEADERS, "Content-Type": "application/x-www-form-urlencoded"},
                        method="POST",
                    )
                    with _urlopen_with_ssl_fallback(req, timeout=15, allowed_hosts=ALLOWED_AIRNAV_HOSTS) as resp:
                        html_content = _read_http_text(resp)
                        active_guard.record_upstream_result("route_plan", plan_ident, 200, True)
                    parsed_routes, err_msg = _parse_fuelplan_routes(html_content)
                    if not parsed_routes:
                        return {
                            "success": False,
                            "error": err_msg or "No routes found for specified airports.",
                            "routes": [],
                            "stops": [],
                            "route_string": "",
                        }
                    _write_route_cache_entry(resolved_db, plan_key, "plan", parsed_routes)
                except AirNavGuardBlocked as blk:
                    stale_plan = _read_route_cache_entry(resolved_db, plan_key, ttl, allow_expired=True)
                    if stale_plan:
                        active_guard.record_stale_fallback()
                        parsed_routes = stale_plan
                        plan_from_cache = True
                        stale_used = True
                    else:
                        return {
                            "success": False,
                            "error": str(blk),
                            "rate_limited": True,
                            "retry_after": blk.retry_after,
                            "routes": [],
                            "stops": [],
                            "route_string": "",
                        }
                except urllib.error.HTTPError as http_err:
                    ra = parse_retry_after(http_err.headers.get("Retry-After") if getattr(http_err, "headers", None) else None)
                    active_guard.record_upstream_result("route_plan", plan_ident, http_err.code, False, retry_after=ra, error_msg=str(http_err))
                    stale_plan = _read_route_cache_entry(resolved_db, plan_key, ttl, allow_expired=True)
                    if stale_plan:
                        active_guard.record_stale_fallback()
                        parsed_routes = stale_plan
                        plan_from_cache = True
                        stale_used = True
                    else:
                        return {
                            "success": False,
                            "error": f"AirNav fuel planner returned HTTP {http_err.code}",
                            "rate_limited": http_err.code in (429, 403),
                            "retry_after": ra,
                            "routes": [],
                            "stops": [],
                            "route_string": "",
                        }
                except Exception as e:
                    logger.warning("AirNav fuelplan upstream request failed (%s -> %s): %s", origin, destination, e)
                    active_guard.record_upstream_result("route_plan", plan_ident, None, False, error_msg=type(e).__name__)
                    stale_plan = _read_route_cache_entry(resolved_db, plan_key, ttl, allow_expired=True)
                    if stale_plan:
                        active_guard.record_stale_fallback()
                        parsed_routes = stale_plan
                        plan_from_cache = True
                        stale_used = True
                    else:
                        return {
                            "success": False,
                            "error": "Failed to connect to upstream fuel planner.",
                            "routes": [],
                            "stops": [],
                            "route_string": "",
                        }

    selected_idx = max(0, min(int(selected_route), len(parsed_routes) - 1))
    target_route = parsed_routes[selected_idx]
    detail_hash = hashlib.sha256(target_route["url"].encode("utf-8")).hexdigest()[:16]
    detail_key = f"detail_{detail_hash}"

    # Step B: Fetch or load cached route stop details
    stops = _read_route_cache_entry(resolved_db, detail_key, ttl, allow_expired=False)
    if stops is not None:
        detail_from_cache = True
    else:
        with active_guard.singleflight(f"route_detail:{detail_hash}") as (_is_leader, waited):
            if waited:
                stops = _read_route_cache_entry(resolved_db, detail_key, ttl, allow_expired=False)
                if stops is not None:
                    detail_from_cache = True

            if stops is None:
                try:
                    validated_route_url = _validate_airnav_url(target_route["url"])
                    active_guard.acquire_upstream_slot("route_detail", detail_hash)
                    req_route = urllib.request.Request(validated_route_url, headers=HEADERS)
                    with _urlopen_with_ssl_fallback(req_route, timeout=15, allowed_hosts=ALLOWED_AIRNAV_HOSTS) as resp:
                        route_detail_html = _read_http_text(resp)
                        active_guard.record_upstream_result("route_detail", detail_hash, 200, True)
                    stops = _parse_route_detail_stops(route_detail_html)
                    if stops:
                        _write_route_cache_entry(resolved_db, detail_key, "detail", stops)
                except AirNavGuardBlocked as blk:
                    stale_stops = _read_route_cache_entry(resolved_db, detail_key, ttl, allow_expired=True)
                    if stale_stops is not None:
                        active_guard.record_stale_fallback()
                        stops = stale_stops
                        detail_from_cache = True
                        stale_used = True
                    else:
                        return {
                            "success": False,
                            "error": str(blk),
                            "rate_limited": True,
                            "retry_after": blk.retry_after,
                            "routes": parsed_routes,
                            "stops": [],
                            "route_string": target_route["route"],
                        }
                except urllib.error.HTTPError as http_err:
                    ra = parse_retry_after(http_err.headers.get("Retry-After") if getattr(http_err, "headers", None) else None)
                    active_guard.record_upstream_result("route_detail", detail_hash, http_err.code, False, retry_after=ra, error_msg=str(http_err))
                    stale_stops = _read_route_cache_entry(resolved_db, detail_key, ttl, allow_expired=True)
                    if stale_stops is not None:
                        active_guard.record_stale_fallback()
                        stops = stale_stops
                        detail_from_cache = True
                        stale_used = True
                    else:
                        return {
                            "success": False,
                            "error": f"Failed to fetch route details (HTTP {http_err.code})",
                            "rate_limited": http_err.code in (429, 403),
                            "retry_after": ra,
                            "routes": parsed_routes,
                            "stops": [],
                            "route_string": target_route["route"],
                        }
                except Exception as e:
                    logger.warning("AirNav route detail upstream request failed (%s -> %s): %s", origin, destination, e)
                    active_guard.record_upstream_result("route_detail", detail_hash, None, False, error_msg=type(e).__name__)
                    stale_stops = _read_route_cache_entry(resolved_db, detail_key, ttl, allow_expired=True)
                    if stale_stops is not None:
                        active_guard.record_stale_fallback()
                        stops = stale_stops
                        detail_from_cache = True
                        stale_used = True
                    else:
                        return {
                            "success": False,
                            "error": "Failed to fetch route details from upstream.",
                            "routes": parsed_routes,
                            "stops": [],
                            "route_string": target_route["route"],
                        }

    if plan_from_cache and detail_from_cache and not stale_used:
        active_guard.record_cache_hit()

    route_string = " ".join(f"{val['airport_code']}" for val in stops) if stops else target_route["route"]

    return {
        "success": len(stops) > 0,
        "origin": origin,
        "destination": destination,
        "range_nm": int(range_value) if str(range_value).isdigit() else range_value,
        "selected_route_idx": selected_idx,
        "route_string": route_string,
        "total_distance": target_route["distance"],
        "longest_leg": target_route["longest_leg"],
        "savings": target_route["savings"],
        "routes": parsed_routes,
        "stops": stops,
        "from_cache": bool(plan_from_cache and detail_from_cache),
        "stale_fallback": bool(stale_used),
    }


if __name__ == "__main__":
    result = fetch_route("KSQL", "KDEN", "400", 0)
    print(json.dumps(result, indent=2))

