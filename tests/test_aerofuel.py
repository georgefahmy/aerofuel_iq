"""
Automated test suite for standalone AeroFuel IQ service.
Covers dashboard UI, REST APIs, Admin Insights v1, sync authorization,
mobile/Duo responsive layout, JS syntax, and AirNav HTML parsing.
"""

import json
import os
import shutil
import subprocess
import sys

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from app import app as flask_app


@pytest.fixture
def app():
    flask_app.config["TESTING"] = True
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


class TestAeroFuelStandalone:
    """Tests for standalone AeroFuel IQ radar dashboard and API endpoints."""

    def test_health_endpoint(self, app, client):
        """Verify /api/health returns 200 with service status, version, and airport counts."""
        with app.app_context():
            response = client.get("/api/health")
            assert response.status_code == 200
            assert response.headers.get("Cache-Control") == "no-store"
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "ok"
            assert data["service"] == "AeroFuel IQ"
            assert data["total_airports"] > 4000
            assert data["cached_airports"] >= 3000

    def test_root_dashboard_route(self, app, client):
        """Verify / returns 200, renders standalone dashboard without tracker links."""
        with app.app_context():
            response = client.get("/")
            assert response.status_code == 200
            html = response.data.decode("utf-8")
            assert "AeroFuel IQ" in html
            assert "viewport-fit=cover" in html
            assert "/static/css/style.css" in html
            assert "/static/js/app.js" in html
            assert "/static/js/duo_layout.js" in html
            assert "N890GF Tracker" not in html
            assert "tools_nav_bar" not in html

    def test_legacy_fuel_map_redirect(self, app, client):
        """Verify legacy /fuel_map path redirects to /."""
        with app.app_context():
            response = client.get("/fuel_map")
            assert response.status_code == 302
            assert response.headers["Location"].endswith("/")

    def test_api_airports_summary(self, app, client):
        """Verify /api/airports returns valid summary JSON with airport records."""
        with app.app_context():
            response = client.get("/api/airports")
            assert response.status_code == 200
            data = json.loads(response.data.decode("utf-8"))
            assert "airports" in data
            assert data["total_airports"] > 0
            assert len(data["airports"]) > 0
            first_apt = data["airports"][0]
            assert "icao" in first_apt
            assert "lat" in first_apt
            assert "lon" in first_apt

    def test_api_single_airport_lookup(self, app, client):
        """Verify /api/airport/<icao> returns detailed info for an authentic airport."""
        with app.app_context():
            response = client.get("/api/airport/KSQL")
            assert response.status_code == 200
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "ok"
            assert data["airport"]["icao"] == "KSQL"
            assert "San Carlos" in data["airport"]["name"] or data["airport"]["city"] == "San Carlos"

    def test_api_single_airport_not_found(self, app, client):
        """Verify /api/airport/<invalid> returns 404 error."""
        with app.app_context():
            response = client.get("/api/airport/ZZZZNOTREAL")
            assert response.status_code == 404
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "error"

    def test_api_airnav_health(self, app, client):
        """Verify /api/airnav/health returns 200 with service details."""
        with app.app_context():
            response = client.get("/api/airnav/health")
            assert response.status_code == 200
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "ok"
            assert "AeroFuel AirNav Live Proxy" in data["service"]

    def test_api_ourairports_status(self, app, client):
        """Verify /api/ourairports/status returns dataset metadata and timestamps."""
        with app.app_context():
            response = client.get("/api/ourairports/status")
            assert response.status_code == 200
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "ok"
            assert data["total_airports"] > 0

    def test_api_fuel_prices_catalog(self, app, client):
        """Verify /api/fuel-prices returns the master catalog."""
        with app.app_context():
            response = client.get("/api/fuel-prices")
            assert response.status_code == 200
            data = json.loads(response.data.decode("utf-8"))
            assert "airports" in data
            assert data["total_airports"] > 0

    def test_api_airnav_lookup_cached(self, app, client):
        """Verify /api/airnav?icao=KSQL returns cached radar and FBO details."""
        with app.app_context():
            response = client.get("/api/airnav?icao=KSQL")
            assert response.status_code == 200
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "ok"
            assert data["icao"] == "KSQL"
            assert "target" in data
            assert len(data["airports"]) > 0

    def test_api_airnav_missing_icao(self, app, client):
        """Verify /api/airnav without icao returns 400."""
        with app.app_context():
            response = client.get("/api/airnav")
            assert response.status_code == 400

    def test_api_airnav_route_missing_params(self, app, client):
        """Verify /api/airnav/route without origin/destination returns 400."""
        with app.app_context():
            response = client.get("/api/airnav/route?origin=KSQL")
            assert response.status_code == 400

    def test_api_airnav_sync_invalid_payload(self, app, client, monkeypatch):
        """Verify /api/airnav/sync with invalid payload returns 400 when no secret is set."""
        monkeypatch.delenv("PORTAL_PROXY_SECRET", raising=False)
        monkeypatch.delenv("AEROFUEL_ADMIN_TOKEN", raising=False)
        with app.app_context():
            response = client.post("/api/airnav/sync", json={})
            assert response.status_code == 400

    def test_api_airnav_sync_requires_admin_when_secret_configured(self, app, client, monkeypatch):
        """Verify /api/airnav/sync rejects unauthorized requests when PORTAL_PROXY_SECRET is set."""
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "super-secret-value")
        with app.app_context():
            res_unauth = client.post("/api/airnav/sync", json={"icaos": ["KSQL"]})
            assert res_unauth.status_code == 403

            res_wrong_role = client.post(
                "/api/airnav/sync",
                json={},
                headers={"X-Auth-Proxy-Secret": "super-secret-value", "X-Auth-User-Role": "user"},
            )
            assert res_wrong_role.status_code == 403

            res_auth = client.post(
                "/api/airnav/sync",
                json={},
                headers={"X-Auth-Proxy-Secret": "super-secret-value", "X-Auth-User-Role": "admin"},
            )
            assert res_auth.status_code == 400

    def test_admin_insights_endpoints(self, app, client, monkeypatch, tmp_path):
        """Verify /api/admin/views enforces proxy secret, exposes all 5 views, and skips self-logging."""
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "portal-secret-123")
        log_file = tmp_path / "aerofuel.log"
        log_file.write_text(
            "\n".join(
                [
                    "2026-12-12 10:00:00 UTC | [ACCESS] | ip=1.2.3.4 | GET /api/airport/KSQL | 200",
                    "2026-12-12 10:01:00 UTC | 1.2.3.4 | GET /api/airnav?icao=KSQL | 200",
                    "2026-12-12 10:02:00 UTC | [ACCESS] | ip=5.6.7.8 | GET /api/airnav/route?origin=KSQL&destination=KDEN | 200",
                    "2026-12-12 10:03:00 UTC | [ACCESS] | ip=5.6.7.8 | GET /api/airport/ZZZZ | 404",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        app.config["AEROFUEL_LOG_FILE"] = str(log_file)

        with app.app_context():
            assert client.get("/api/admin/views").status_code == 403
            headers = {
                "X-Auth-Proxy-Secret": "portal-secret-123",
                "X-Auth-User-Role": "admin",
            }
            res_views = client.get("/api/admin/views", headers=headers)
            assert res_views.status_code == 200
            views = res_views.get_json()["views"]
            view_ids = {v["id"] for v in views}
            assert view_ids == {"access", "errors", "airports", "ips", "status"}

            res_status = client.get("/api/admin/views/status", headers=headers)
            assert res_status.status_code == 200
            status_data = res_status.get_json()
            assert status_data["type"] == "report"
            assert status_data["title"] == "AeroFuel IQ — Dataset & Cache"
            assert len(status_data["sections"]) >= 1
            assert status_data["sections"][0]["type"] == "kv"

            res_access = client.get("/api/admin/views/access?q=KSQL", headers=headers)
            assert res_access.status_code == 200
            access_data = res_access.get_json()
            assert access_data["type"] == "logs"
            assert access_data["total"] == 3

            res_errors = client.get("/api/admin/views/errors", headers=headers)
            assert res_errors.status_code == 200
            errors_data = res_errors.get_json()
            assert errors_data["type"] == "logs"
            # Includes the 404 sample line plus the unauthorized 403 /api/admin/views attempt above
            assert errors_data["total"] == 2
            assert any("404" in ln for ln in errors_data["lines"])
            assert any("403" in ln for ln in errors_data["lines"])

            res_airports = client.get("/api/admin/views/airports", headers=headers)
            assert res_airports.status_code == 200
            airports_data = res_airports.get_json()
            assert airports_data["type"] == "table"
            hits_by_icao = {r["icao"]: r["hits"] for r in airports_data["rows"]}
            assert hits_by_icao["KSQL"] == 3
            assert hits_by_icao["KDEN"] == 1

            res_ips = client.get("/api/admin/views/ips", headers=headers)
            assert res_ips.status_code == 200
            ips_data = res_ips.get_json()
            assert ips_data["type"] == "table"
            stats_by_ip = {r["ip"]: r for r in ips_data["rows"]}
            assert stats_by_ip["1.2.3.4"]["requests"] == 2
            assert stats_by_ip["1.2.3.4"]["errors"] == 0
            assert stats_by_ip["5.6.7.8"]["requests"] == 2
            assert stats_by_ip["5.6.7.8"]["errors"] == 1

            # Successful /api/admin/views* calls must not append lines to aerofuel.log
            log_lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(log_lines) == 5
            assert not any("/api/admin/" in ln and "| 200" in ln for ln in log_lines)

    def test_route_airports_remain_when_radar_disabled_in_app_js(self, app, client):
        """Verify app.js contains logic ensuring route airports remain displayed when radar is turned off."""
        with app.app_context():
            response = client.get("/static/js/app.js")
            assert response.status_code == 200
            content = response.data.decode("utf-8")
            assert "Persistent markers (Origin, Destination, and active Route Stops)" in content
            assert "STATE.activeRoute && STATE.activeRoute.stops" in content
            assert "isRouteWaypoint" in content
            assert "!isOrigin && !isDest && !isPopupOpen && !isRouteWaypoint" in content
            assert "fleet_summary.json" not in content

    def test_radar_power_hotkey_and_tooltip_in_app_js(self, app, client):
        """Verify app.js contains keyboard shortcut (R) to toggle radar and updates tooltips."""
        with app.app_context():
            response = client.get("/static/js/app.js")
            assert response.status_code == 200
            content = response.data.decode("utf-8")
            assert "KeyR" in content
            assert "setRadarEnabled(!STATE.radarEnabled)" in content
            assert "Turn Radar OFF (Shortcut: R)" in content
            assert "Turn Radar ON (Shortcut: R)" in content

    def test_radar_power_button_tooltip_in_template(self, app, client):
        """Verify index.html renders radar button with shortcut R in title attribute."""
        with app.app_context():
            response = client.get("/")
            assert response.status_code == 200
            html = response.data.decode("utf-8")
            assert 'id="btn-radar-power"' in html
            assert "Toggle Search Radius Radar (Shortcut: R)" in html

    def test_hover_power_button_in_template_and_app_js(self, app, client):
        """Verify index.html renders hover toggle button and app.js exports hover functions."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            assert 'id="btn-hover-power"' in html
            assert "Toggle Dynamic Airport Hover in Info Panel (Shortcut: H)" in html

            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "setHoverInfoEnabled" in js
            assert "hoverInfoEnabled" in js
            assert "KeyH" in js
            assert "btn-hover-power" in js

    def test_radar_off_collapses_sidebar_in_app_js(self, app, client):
        """Verify app.js automatically collapses radar airports sidebar when radar is turned off."""
        with app.app_context():
            response = client.get("/static/js/app.js")
            assert response.status_code == 200
            content = response.data.decode("utf-8")
            assert "function setRadarSidebarCollapsed(collapsed)" in content
            assert "setRadarSidebarCollapsed: setRadarSidebarCollapsed" in content
            assert "setRadarSidebarCollapsed(true)" in content

    def test_collapsed_sidebar_zoom_controls_not_overlapping_in_css(self, app, client):
        """Verify style.css sets top: 72px for zoom/layer controls when sidebar is collapsed to avoid overlap."""
        with app.app_context():
            response = client.get("/static/css/style.css")
            assert response.status_code == 200
            css = response.data.decode("utf-8")
            assert "body.sidebar-minimized .leaflet-top.leaflet-right" in css
            assert "top: 72px !important;" in css
            assert "right: 16px !important;" in css

    def test_legend_secondary_descriptors_removed_and_styles(self, app, client):
        """Verify secondary descriptors are removed from fuel price tiers and styles prevent cutoff."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            for descriptor in ["Best Value", "Above Avg", "On-Demand"]:
                assert descriptor not in html
            assert 'class="legend-tier-sub"' not in html

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert "width: 250px;" in css
            assert "flex-shrink: 0;" in css

    def test_radar_zoom_vector_renderer_and_prefer_canvas_in_app_js(self, app, client):
        """Verify app.js uses preferCanvas: false and animated zoom to prevent canvas distortion."""
        with app.app_context():
            response = client.get("/static/js/app.js")
            assert response.status_code == 200
            content = response.data.decode("utf-8")
            assert "preferCanvas: false" in content
            assert "zoomAnimation: true" in content
            assert "zoomSnap: 0" in content
            assert "smoothWheelZoom: true" in content

    def test_radar_zoom_stability_and_no_corrupted_zoom_hooks_in_app_js(self, app, client):
        """Verify app.js does not hook intermediate zoom event listeners that corrupt coordinate projections."""
        with app.app_context():
            response = client.get("/static/js/app.js")
            assert response.status_code == 200
            content = response.data.decode("utf-8")
            assert "function syncCircleToCursor()" not in content
            assert "syncCircleToCursor" not in content

    def test_radar_zoom_renderer_update_and_scope_in_app_js(self, app, client):
        """Verify radiusCircle._renderer._update() is invoked on zoomend/moveend and centerLat is properly scoped."""
        with app.app_context():
            response = client.get("/static/js/app.js")
            assert response.status_code == 200
            content = response.data.decode("utf-8")
            assert "radiusCircle._renderer._update()" in content
            func_idx = content.find("function recalculateRadiusAirports()")
            assert func_idx != -1
            body_snippet = content[func_idx:func_idx + 350]
            assert "const centerLat = STATE.circleCenter.lat;" in body_snippet
            assert "const centerLon = STATE.circleCenter.lng;" in body_snippet

    def test_mobile_fuel_map_interface_elements(self, app, client):
        """Verify mobile navigation bar, drawer architecture, and backdrop are present in templates, CSS, and JS."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            assert 'id="mobile-action-bar"' in html
            assert 'id="mobile-btn-radar"' in html
            assert 'id="mobile-btn-controls"' in html
            assert 'id="mobile-btn-filters"' in html
            assert 'id="mobile-btn-airports"' in html
            assert 'id="mobile-btn-legend"' in html
            assert 'id="mobile-drawer-backdrop"' in html
            assert 'class="mobile-sheet-header"' in html
            assert "syncNavControlsPlacement" in html or "mobile-drawer" in html

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert "#mobile-action-bar" in css
            assert ".mobile-drawer-backdrop" in css
            assert ".mobile-open" in css
            assert "@media (max-width: 860px)" in css
            assert "#top-nav .nav-controls" in css
            assert "display: none !important;" in css
            assert ".nav-controls.mobile-drawer" in css
            assert "duo-side-rail-right" in css
            assert "duo-side-rail-left" in css
            assert "html.duo-side-rail-right .modal-backdrop" in css
            assert "html.duo-side-rail-right #radar-sidebar" in css

            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "setupMobileInterface" in js
            assert "closeAllDrawers" in js
            assert "toggleDrawer" in js
            assert "mobile-airports-badge" in js
            assert "syncNavControlsPlacement" in js

    def test_mobile_scale_toggle_and_collapsible_scale(self, app, client):
        """Verify the scale is collapsible, has toggle control button, and starts collapsed on mobile."""
        with app.app_context():
            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "AeroScaleControl" in js
            assert "ScaleToggleControl" in js
            assert "leaflet-control-scale-toggle" in js
            assert "leaflet-control-scale-btn" in js
            assert "isCollapsed" in js
            assert "aeroScaleControl.collapse()" in js

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert ".leaflet-control-scale-toggle" in css
            assert ".scale-collapsed" in css
            assert ".aero-scale-close-btn" in css
            assert "has-active-airport-hud" in css

    def test_mobile_map_controls_positioning(self, app, client):
        """Verify map controls on mobile are indented from left edge and desktop offsets are scoped."""
        with app.app_context():
            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert "@media (min-width: 861px)" in css
            assert "right: 368px !important;" in css
            assert "left: 16px !important;" in css
            assert "right: auto !important;" in css

    def test_selected_airport_hud_when_radar_off(self, app, client):
        """Verify airport selection HUD works when radar is off and shows airport specs and rates."""
        with app.app_context():
            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "showSelectedAirportHUD" in js
            assert "STATE.selectedAirport" in js
            assert "btn-fly-selected" in js
            assert "btn-details-selected" in js
            assert "btn-close-selected" in js
            assert "has-active-airport-hud" in js
            assert "showSelectedAirportHUD(STATE.selectedAirport)" in js
            assert "showSelectedAirportHUD(hoveredApt)" in js
            assert "scheduleRadarOffHoverFade" in js
            assert "cancelRadarOffHoverFade" in js
            assert "5000" in js
            assert "fade-out" in js

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert "#best-deal-hud.fade-out" in css
            assert "transition: opacity 0.5s ease" in css

    def test_js_syntax_validation(self):
        """Verify static/js/app.js and static/js/duo_layout.js pass node -c syntax checks."""
        node_bin = shutil.which("node")
        if node_bin:
            for rel_path in ("static/js/app.js", "static/js/duo_layout.js"):
                abs_path = os.path.join(PROJECT_ROOT, rel_path)
                res = subprocess.run([node_bin, "-c", abs_path], capture_output=True, text=True)
                assert res.returncode == 0, f"JavaScript syntax error in {rel_path}: {res.stderr}"

    def test_mobile_airport_hud_and_popup_centered(self, app, client):
        """Verify the airport HUD and popup cards are horizontally centered on mobile."""
        with app.app_context():
            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert "left: 50% !important;" in css
            assert "transform: translateX(-50%) !important;" in css
            assert "max-width: calc(100vw - 24px) !important;" in css

    def test_fuel_checker_trip_burn_and_cost_logic(self, app, client):
        """Verify fuel map contains starting airport flight parameters, cost sorting, and burn logic."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            assert "input-gallons" in html
            assert "input-fuel-flow" in html
            assert "input-speed" in html
            assert "chk-sort-by-total-cost" in html
            assert "Starting Airport" in html

            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "calculateTripFuelCost" in js
            assert "flightGallons" in js
            assert "flightGph" in js
            assert "flightSpeed" in js
            assert "sortByTripCost" in js
            assert "FLIGHT_PARAMS_STORAGE_KEY" in js
            assert "usedToReturnGal" in js
            assert "card-trip-cost" in js
            assert "shouldSortByTripCost" in js
            assert "inRadiusList.find(a => a.hasFuel)" in js
            assert "Best Flight Deal" in js
            assert "Lowest In Radius" in js
            assert "badge-origin-extension" in js

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert ".origin-flight-params" in css
            assert ".flight-params-grid" in css
            assert ".card-trip-cost" in css
            assert ".card-burn-detail" in css
            assert ".badge-origin-extension" in css

    def test_map_drag_stability_and_hud_glitch_prevention(self, app, client):
        """Verify map drag handlers prevent radar crosshairs and detail HUD glitching during pan."""
        with app.app_context():
            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "isMapDragging" in js
            assert "map.on('dragstart'" in js
            assert "map.on('dragend'" in js
            assert "window.addEventListener('mouseup'" in js
            assert "if (isMapDragging || (e.buttons !== undefined && e.buttons > 0))" in js
            assert "if (isMapDragging) return;" in js

    def test_origin_extension_button_hitbox_and_stacking(self, app, client):
        """Verify origin button is not blocked by sibling marker elements or container pseudo-elements."""
        with app.app_context():
            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert ".badge-origin-extension *" in css
            assert "pointer-events: none !important;" in css
            assert "z-index: 100 !important;" in css

            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "bindOriginExtensionBtn" in js
            assert "getBoundingClientRect" in js
            assert "disableClickPropagation" in js
            assert "_lastRenderedHtml" in js

    def test_quote_date_validation_rejects_runways_and_hours(self):
        """Verify AirNavClient._is_valid_date_str correctly rejects runways, operating hours, and fuels."""
        from aerofuel.airnav_client import AirNavClient

        assert AirNavClient._is_valid_date_str("18/36") is False
        assert AirNavClient._is_valid_date_str("11/29") is False
        assert AirNavClient._is_valid_date_str("09/27") is False
        assert AirNavClient._is_valid_date_str("04/22") is False

        assert AirNavClient._is_valid_date_str("24/7") is False
        assert AirNavClient._is_valid_date_str("24/7/365") is False

        assert AirNavClient._is_valid_date_str("jet-a") is False
        assert AirNavClient._is_valid_date_str("100-ll") is False
        assert AirNavClient._is_valid_date_str("saf") is False

        assert AirNavClient._is_valid_date_str("") is False
        assert AirNavClient._is_valid_date_str(None) is False
        assert AirNavClient._is_valid_date_str("invalid") is False

        assert AirNavClient._is_valid_date_str("23-Aug") is True
        assert AirNavClient._is_valid_date_str("07-Oct-2026") is True
        assert AirNavClient._is_valid_date_str("01-Jul-2025") is True
        assert AirNavClient._is_valid_date_str("10/07/2026") is True
        assert AirNavClient._is_valid_date_str("8/23/26") is True
        assert AirNavClient._is_valid_date_str("2026-08-23") is True

    def test_fbo_parsing_does_not_extract_runway_as_quote_date(self):
        """Verify _parse_single_fbo_block does not mistake runway numbers or 24/7 for quote dates."""
        from aerofuel.airnav_client import AirNavClient
        client = AirNavClient()

        block_html = """
        <a href="/airport/KLXT/summit">Summit Aero</a>
        <div>Guaranteed Price</div>
        <div>Runway 18/36 asphalt in excellent condition. 24/7 self-serve available.</div>
        <table>
            <tr><td>100LL (Full service)</td><td>$8.63</td></tr>
        </table>
        """
        fbo = client._parse_single_fbo_block(block_html, "KLXT")
        assert fbo["quote_date"] is None
        assert "Quote: 18/36" not in fbo["notes"]
        assert "Quote: 24/7" not in fbo["notes"]

    def test_frontend_js_quote_date_validation(self, app, client):
        """Verify app.js includes isValidQuoteDate and cleanFboNotes to prevent displaying runway quote dates."""
        with app.app_context():
            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "function isValidQuoteDate(str)" in js
            assert "function cleanFboNotes(notes)" in js
            assert "isValidQuoteDate(quoteDate)" in js

    def test_map_origin_touch_and_hud_toggle(self, app, client):
        """Verify origin selection/clearing supports direct touch taps and bottom HUD toggles."""
        with app.app_context():
            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "function toggleOriginForAirport(apt)" in js
            assert "btn-origin-selected" in js
            assert "btn-origin-lowest" in js
            assert "touchend" in js

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert ".airport-marker-container.is-selected .badge-origin-extension" in css
            assert ".btn-hud-origin" in css


class _FakeResponse:
    """Minimal urllib response double for offline AirNav tests."""

    def __init__(self, body_bytes: bytes, headers=None):
        self._body = body_bytes
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class TestAirNavAntiSpamGuardrails:
    """Offline tests verifying AirNav cache-first serving, guardrails, and route caching."""

    @staticmethod
    def _make_isolated_airnav(tmp_path, monkeypatch, **guard_kwargs):
        from aerofuel import airnav_route, core, routes
        import admin_insights
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard

        cache_dir = str(tmp_path / "airnav_cache")
        route_cache_dir = str(tmp_path / "route_cache")
        guard_db = str(tmp_path / "guard.db")
        os.makedirs(cache_dir, exist_ok=True)
        os.makedirs(route_cache_dir, exist_ok=True)

        guard = AirNavGuard(db_path=guard_db, jitter_max=0.0, **guard_kwargs)
        test_client = AirNavClient(
            cache_dir=cache_dir,
            cache_ttl=259200,
            negative_cache_ttl=604800,
            refresh_cooldown=21600,
            request_delay=guard.min_request_delay,
            guard=guard,
        )
        monkeypatch.setattr(core, "airnav", test_client)
        monkeypatch.setattr(routes, "airnav", test_client)
        monkeypatch.setattr(admin_insights, "airnav", test_client)
        monkeypatch.setattr(airnav_route, "_default_route_cache_dir", lambda: route_cache_dir)
        return test_client, guard, route_cache_dir

    def test_cache_hit_makes_zero_upstream_calls(self, app, client, tmp_path, monkeypatch):
        """Cached airport lookup on /api/airnav must make 0 AirNav HTTP requests."""
        import urllib.request

        test_airnav, _guard, _ = self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        test_airnav.save_to_cache(
            "KSQL",
            {
                "icao": "KSQL",
                "faa": "SQL",
                "name": "San Carlos Airport",
                "fbos": [{"name": "Test FBO", "fuels": {"100LL_SS": {"price": 6.49, "type": "100LL", "service": "Self-Serve"}}}],
                "best_price": 6.49,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
            },
        )

        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: calls.append(a))

        with app.app_context():
            res = client.get("/api/airnav?icao=KSQL")
            assert res.status_code == 200
            data = res.get_json()
            assert data["status"] == "ok"
            assert data["from_cache"] is True
            assert data["target"]["icao"] == "KSQL"
            assert data["count"] >= 1
            assert len(calls) == 0

    def test_unknown_airport_rejected_without_upstream_call(self, app, client, tmp_path, monkeypatch):
        """Unknown or bogus airport codes must return 404 with 0 AirNav requests."""
        import urllib.request

        self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: calls.append(a))

        with app.app_context():
            res = client.get("/api/airnav?icao=FAKE9")
            assert res.status_code == 404
            res_bad = client.get("/api/airnav?icao=../../etc")
            assert res_bad.status_code == 404
            assert len(calls) == 0

    def test_public_refresh_cooldown_and_admin_bypass(self, app, client, tmp_path, monkeypatch):
        """Public ?refresh=1 respects 6h cooldown; admin headers bypass cooldown."""
        import urllib.request

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
        test_airnav, _guard, _ = self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        test_airnav.save_to_cache(
            "KSQL",
            {
                "icao": "KSQL",
                "faa": "SQL",
                "name": "San Carlos Airport",
                "fbos": [{"name": "Cached FBO", "fuels": {"100LL_SS": {"price": 6.50, "type": "100LL", "service": "Self-Serve"}}}],
                "best_price": 6.50,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
            },
        )

        local_html = b"""
        <html><body>
        <h2>Fuel prices within 45 miles of KSQL</h2>
        <table>
          <tr><th>Airport</th><th>Brand</th><th>100LL</th></tr>
          <tr><td><a href="/airport/KSQL">KSQL</a> San Carlos, CA</td><td></td><td></td></tr>
          <tr><td><a href="/airport/KSQL/fly">Fly FBO</a></td><td>Shell</td><td>SS $6.25</td></tr>
        </table>
        </body></html>
        """
        calls = []

        def fake_urlopen(req, *a, **kw):
            calls.append(req.full_url)
            return _FakeResponse(local_html)

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with app.app_context():
            res_pub = client.get("/api/airnav?icao=KSQL&refresh=1")
            assert res_pub.status_code == 200
            pub_data = res_pub.get_json()
            assert pub_data["from_cache"] is True
            assert pub_data["refresh_cooldown_seconds"] > 0
            assert len(calls) == 0

            res_admin = client.get(
                "/api/airnav?icao=KSQL&refresh=1",
                headers={"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"},
            )
            assert res_admin.status_code == 200
            admin_data = res_admin.get_json()
            assert admin_data["from_cache"] is False
            assert admin_data["target"]["best_price"] == 6.25
            assert len(calls) == 1

    def test_negative_caching_for_404_and_empty_fbos(self, tmp_path, monkeypatch):
        """404 / no-fuel airports are negative-cached so repeat calls hit cache."""
        import io
        import urllib.error
        import urllib.request

        test_airnav, _guard, _ = self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        calls = []

        def fake_urlopen_404(req, *a, **kw):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 404, "Not Found", hdrs={}, fp=io.BytesIO(b""))

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_404)

        first = test_airnav.get_airport_fuel("E16")
        assert first["no_fuel_reported"] is True
        assert first["fbos"] == []
        assert len(calls) == 1

        second = test_airnav.get_airport_fuel("E16")
        assert second["from_cache"] is True
        assert second["no_fuel_reported"] is True
        assert len(calls) == 1

    def test_regional_miss_preserves_fetched_at_and_avoids_duplicate_fetch(self, app, client, tmp_path, monkeypatch):
        """Uncached /api/airnav fetches local.html once and preserves fetched_at in update_stored_fuel_data."""
        import gzip
        import urllib.request
        from aerofuel.core import update_stored_fuel_data

        test_airnav, _guard, _ = self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        local_html = """
        <html><body>
        <h2>Fuel prices within 45 miles of KPAO</h2>
        <table>
          <tr><th>Airport</th><th>Brand</th><th>100LL</th></tr>
          <tr><td><a href="/airport/KPAO">KPAO</a> Palo Alto, CA</td><td></td><td></td></tr>
          <tr><td><a href="/airport/KPAO/ross">Ross FBO</a></td><td>Avfuel</td><td>SS $6.89</td></tr>
        </table>
        </body></html>
        """.encode("utf-8")
        gz_body = gzip.compress(local_html)
        calls = []

        def fake_urlopen(req, *a, **kw):
            calls.append(req.full_url)
            return _FakeResponse(gz_body, headers={"Content-Encoding": "gzip"})

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with app.app_context():
            res = client.get("/api/airnav?icao=KPAO")
            assert res.status_code == 200
            data = res.get_json()
            assert data["from_cache"] is False
            assert data["target"]["best_price"] == 6.89
            assert len(calls) == 1

            # Second call is served from cache with 0 upstream calls
            res2 = client.get("/api/airnav?icao=KPAO")
            assert res2.status_code == 200
            assert res2.get_json()["from_cache"] is True
            assert len(calls) == 1

            # Verify update_stored_fuel_data preserves explicit fetched_at & last_updated
            update_stored_fuel_data(
                {
                    "icao": "KPAO",
                    "fbos": [{"name": "Ross FBO", "fuels": {"100LL_SS": {"price": 6.79, "type": "100LL", "service": "Self-Serve"}}}],
                    "best_price": 6.79,
                    "fetched_at": "2026-12-12T12:00:00Z",
                    "last_updated": "2026-12-12",
                }
            )
            cached = test_airnav.get_from_cache("KPAO")
            assert cached["fetched_at"] == "2026-12-12T12:00:00Z"
            assert cached["last_updated"] == "2026-12-12"

    def test_circuit_breaker_on_429_stops_retries_and_serves_stale(self, app, client, tmp_path, monkeypatch):
        """HTTP 429 trips circuit breaker immediately without GET fallback and serves stale cache."""
        import io
        import urllib.error
        import urllib.request

        test_airnav, guard, _ = self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        # Seed an expired cache entry for KSQL
        test_airnav.save_to_cache(
            "KSQL",
            {
                "icao": "KSQL",
                "faa": "SQL",
                "fbos": [{"name": "Old FBO", "fuels": {"100LL_SS": {"price": 6.10, "type": "100LL", "service": "Self-Serve"}}}],
                "best_price": 6.10,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
            },
        )
        # Expire the saved file timestamp
        cache_path = test_airnav._get_cache_path("KSQL")
        with open(cache_path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
        obj["_cached_at"] = 1000.0
        with open(cache_path, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        test_airnav._memory_cache.clear()

        calls = []

        def fake_urlopen_429(req, *a, **kw):
            calls.append(req.full_url)
            raise urllib.error.HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                hdrs={"Retry-After": "120"},
                fp=io.BytesIO(b"rate limited"),
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_429)

        with app.app_context():
            # Should make ONLY 1 upstream call (no POST->GET retry!), trip circuit, and return stale KSQL
            res_stale = client.get("/api/airnav?icao=KSQL")
            assert res_stale.status_code == 200
            stale_json = res_stale.get_json()
            assert stale_json["stale_fallback"] is True
            assert stale_json["target"]["best_price"] == 6.10
            assert len(calls) == 1

            is_open, retry_after, reason = guard.check_circuit()
            assert is_open is True
            assert retry_after >= 120
            assert "429" in reason

            # Subsequent uncached airport must fail fast with 503 + Retry-After and 0 upstream calls
            res_uncached = client.get("/api/airnav?icao=KHAF")
            assert res_uncached.status_code == 503
            assert int(res_uncached.headers.get("Retry-After", "0")) >= 1
            assert len(calls) == 1

    def test_global_budget_and_ip_rate_limit(self, app, client, tmp_path, monkeypatch):
        """Per-IP limit blocks excessive uncached requests while cache hits remain unrestricted."""
        import urllib.request

        test_airnav, guard, _ = self._make_isolated_airnav(
            tmp_path,
            monkeypatch,
            min_request_delay=0.0,
            ip_live_limit=2,
            global_max_per_minute=10,
        )
        test_airnav.save_to_cache(
            "KSQL",
            {
                "icao": "KSQL",
                "faa": "SQL",
                "fbos": [{"name": "Cached", "fuels": {"100LL_SS": {"price": 6.40, "type": "100LL", "service": "Self-Serve"}}}],
                "best_price": 6.40,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
            },
        )

        def fake_local(req, *a, **kw):
            return _FakeResponse(b"<html><body><h2>Fuel prices within 45 miles of KPAO</h2><table><tr><th>Airport</th><th>100LL</th></tr><tr><td><a href='/airport/KPAO'>KPAO</a></td><td>SS $6.99</td></tr></table></body></html>")

        monkeypatch.setattr(urllib.request, "urlopen", fake_local)

        with app.app_context():
            headers = {"CF-Connecting-IP": "203.0.113.55"}
            assert client.get("/api/airnav?icao=KPAO", headers=headers).status_code == 200
            assert client.get("/api/airnav?icao=KRHV", headers=headers).status_code == 200
            # 3rd uncached airport from same IP hits per-IP rate limit (429)
            res_blocked = client.get("/api/airnav?icao=KHAF", headers=headers)
            assert res_blocked.status_code == 429
            assert int(res_blocked.headers.get("Retry-After", "0")) >= 1

            # Cached airport still succeeds from cache even when IP live budget is exhausted
            res_cached = client.get("/api/airnav?icao=KSQL", headers=headers)
            assert res_cached.status_code == 200
            assert res_cached.get_json()["from_cache"] is True

            # Verify global per-minute budget directly
            guard_min_test = guard
            guard_min_test.global_max_per_minute = 2
            from aerofuel.airnav_guard import AirNavBudgetExceededError
            with pytest.raises(AirNavBudgetExceededError):
                guard_min_test.acquire_upstream_slot("airport", "KTCY")

    def test_singleflight_coalesces_concurrent_requests(self, tmp_path, monkeypatch):
        """Concurrent threads requesting the same uncached airport issue only 1 upstream HTTP call."""
        import threading
        import time
        import urllib.request

        test_airnav, _guard, _ = self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        calls = []
        lock = threading.Lock()

        html_body = b"""
        <html><body><h1>Oakdale Airport</h1>
        <a href="/airport/O27/fbo">Oakdale Fuel</a>
        <table><tr><td>100LL Self Service</td><td>$5.55</td></tr></table>
        </body></html>
        """

        def slow_urlopen(req, *a, **kw):
            with lock:
                calls.append(req.full_url)
            time.sleep(0.25)
            return _FakeResponse(html_body)

        monkeypatch.setattr(urllib.request, "urlopen", slow_urlopen)

        results = []
        errors = []

        def worker():
            try:
                results.append(test_airnav.get_airport_fuel("O27"))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert len(results) == 4
        assert len(calls) == 1
        assert all(r["best_price"] == 5.55 for r in results)

    def test_route_caching_validation_and_no_coord_scraping(self, app, client, tmp_path, monkeypatch):
        """Route planning validates airports, caches fuelplan/details, and never scrapes coords."""
        import urllib.request
        from aerofuel.airnav_route import resolve_airport_coords

        self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        calls = []

        plan_html = b"""
        <html><body><pre>
ROUTE                          DIST      LONGEST LEG   SAVINGS
----------------------------------------------------------------
<a href="fuelplan?r=route0">KSQL KMOD KDEN</a>  920 nm [0%]  350 nm        $12.50
<a href="fuelplan?r=route1">KSQL KRNO KDEN</a>  940 nm [+2%] 380 nm        $8.10
        </pre></body></html>
        """
        detail0_html = b"""
        <html><body><center><table>
          <tr><th>Stop</th><th>Info</th></tr>
          <tr><td><a href="/airport/KSQL">KSQL</a>|$6.50</td><td>San Carlos, CA|San Carlos</td></tr>
          <tr><td>350 nm</td><td>060 deg</td></tr>
          <tr><td><a href="/airport/KDEN">KDEN</a>|$6.10</td><td>Denver, CO|Denver</td></tr>
        </table></center></body></html>
        """
        detail1_html = b"""
        <html><body><center><table>
          <tr><th>Stop</th><th>Info</th></tr>
          <tr><td><a href="/airport/KSQL">KSQL</a>|$6.50</td><td>San Carlos, CA|San Carlos</td></tr>
          <tr><td>380 nm</td><td>055 deg</td></tr>
          <tr><td><a href="/airport/KRNO">KRNO</a>|$5.95</td><td>Reno, NV|Reno</td></tr>
        </table></center></body></html>
        """

        def fake_urlopen(req, *a, **kw):
            calls.append(req.full_url)
            if "r=route0" in req.full_url:
                return _FakeResponse(detail0_html)
            if "r=route1" in req.full_url:
                return _FakeResponse(detail1_html)
            return _FakeResponse(plan_html)

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with app.app_context():
            # Unknown airport rejected with 0 upstream calls
            assert client.get("/api/airnav/route?origin=FAKE1&destination=KDEN").status_code == 404
            assert len(calls) == 0

            # resolve_airport_coords never calls urlopen even for unknown code
            assert resolve_airport_coords("ZZZZ9") == (None, None)
            assert len(calls) == 0

            # First route request: 1 fuelplan POST + 1 detail GET = 2 calls
            r0 = client.get("/api/airnav/route?origin=KSQL&destination=KDEN&range=400&selected=0")
            assert r0.status_code == 200
            assert r0.get_json()["from_cache"] is False
            assert len(calls) == 2

            # Repeat same route: 0 upstream calls
            r0_again = client.get("/api/airnav/route?origin=KSQL&destination=KDEN&range=400&selected=0")
            assert r0_again.status_code == 200
            assert r0_again.get_json()["from_cache"] is True
            assert len(calls) == 2

            # Switch to selected=1: reuses cached fuelplan, fetches only detail1 = +1 call (total 3)
            r1 = client.get("/api/airnav/route?origin=KSQL&destination=KDEN&range=400&selected=1")
            assert r1.status_code == 200
            assert len(calls) == 3

    def test_sync_clamps_delay_and_batch_size(self, app, client, tmp_path, monkeypatch):
        """POST /api/airnav/sync enforces minimum delay >= 1.5s and batch limit <= 25."""
        monkeypatch.delenv("PORTAL_PROXY_SECRET", raising=False)
        monkeypatch.delenv("AEROFUEL_ADMIN_TOKEN", raising=False)
        test_airnav, _guard, _ = self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)

        captured = {}

        def fake_batch(icaos, delay=None, force_refresh=False):
            captured["icaos"] = icaos
            captured["delay"] = delay
            return {}

        monkeypatch.setattr(test_airnav, "batch_get_fuel", fake_batch)

        with app.app_context():
            res = client.post(
                "/api/airnav/sync",
                json={"icaos": ["KSQL", "FAKE9", "KPAO"], "delay": 0.1},
            )
            assert res.status_code == 200
            body = res.get_json()
            assert body["delay_seconds"] >= 1.5
            assert captured["delay"] >= 1.5
            assert captured["icaos"] == ["KSQL", "KPAO"]

    def test_robots_txt_and_headers_and_telemetry(self, app, client, tmp_path, monkeypatch):
        """Verify /robots.txt, X-Robots-Tag on /api/*, /api/airnav/health guard metrics, and Admin status."""
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "portal-secret-123")
        self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=2.0)

        with app.app_context():
            robots = client.get("/robots.txt")
            assert robots.status_code == 200
            robots_txt = robots.data.decode("utf-8")
            assert "Disallow: /api/" in robots_txt

            health = client.get("/api/airnav/health")
            assert health.status_code == 200
            assert health.headers.get("X-Robots-Tag") == "noindex, nofollow"
            health_json = health.get_json()
            assert "guard" in health_json
            assert health_json["guard"]["global_max_per_minute"] == 15
            assert health_json["guard"]["global_max_per_hour"] == 250

            admin_status = client.get(
                "/api/admin/views/status",
                headers={"X-Auth-Proxy-Secret": "portal-secret-123", "X-Auth-User-Role": "admin"},
            )
            assert admin_status.status_code == 200
            sections = admin_status.get_json()["sections"]
            assert any(s["title"] == "AirNav Traffic & Guardrails" for s in sections)
