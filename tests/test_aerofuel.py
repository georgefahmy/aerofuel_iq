"""
Automated test suite for standalone AvGas Map service.
Covers dashboard UI, REST APIs, Admin Insights v1, sync authorization,
mobile/Duo responsive layout, JS syntax, and AirNav HTML parsing.
"""

import json
import os
import re
import shutil
import sqlite3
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
    """Tests for standalone AvGas Map radar dashboard and API endpoints."""

    def test_health_endpoint(self, app, client):
        """Verify /api/health returns 200 with service status, version, and airport counts."""
        with app.app_context():
            response = client.get("/api/health")
            assert response.status_code == 200
            assert response.headers.get("Cache-Control") == "no-store"
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "ok"
            assert data["service"] == "AvGas Map"
            assert data["version"] == "4.12.0"
            assert data["total_airports"] > 4000
            assert data["cached_airports"] >= 3000

    def test_root_dashboard_route(self, app, client):
        """Verify / returns 200, renders standalone v4.0.0 dashboard without tracker links."""
        with app.app_context():
            response = client.get("/")
            assert response.status_code == 200
            html = response.data.decode("utf-8")
            assert "AvGas Map" in html
            assert "viewport-fit=cover" in html
            assert 'rel="preload" href="/api/airports" as="fetch" crossorigin="anonymous"' in html
            assert 'rel="manifest" href="/manifest.webmanifest?v=4.12.0"' in html
            assert "/static/icons/apple-touch-icon.png?v=4.12.0" in html
            assert "/static/css/style.css?v=4.12.0" in html
            assert "/static/js/duo_init.js?v=4.12.0" in html
            assert "/static/js/app.js?v=4.12.0" in html
            assert "/static/js/duo_layout.js?v=4.12.0" in html
            assert 'id="whatif-banner"' in html
            assert 'id="btn-whatif-reset"' in html
            assert 'id="btn-whatif-exit"' in html
            assert 'id="mobile-menu-whatif"' in html
            assert 'id="task-rail"' in html
            assert 'id="airport-inspector"' in html
            assert "N890GF Tracker" not in html
            assert "tools_nav_bar" not in html

    def test_legacy_aliases_removed(self, app, client):
        """Verify retired legacy URL aliases return 404."""
        with app.app_context():
            assert client.get("/fuel_map").status_code == 404
            assert client.get("/api/auth/status").status_code == 404
            assert client.get("/api/airnav/route?origin=KSQL&destination=KDEN").status_code == 404
            assert client.get("/api/fuel-prices").status_code == 404
            assert client.get("/api/airports/KSQL").status_code == 404

    def test_web_app_manifest_and_icons(self, app, client):
        """Verify /manifest.webmanifest and all declared Chrome/PWA PNG icons serve cleanly."""
        with app.app_context():
            resp = client.get("/manifest.webmanifest")
            assert resp.status_code == 200
            assert "manifest+json" in (resp.headers.get("Content-Type") or "").lower()
            manifest = json.loads(resp.data.decode("utf-8"))
            assert manifest["name"] == "AvGas Map"
            assert manifest["start_url"] == "/"
            assert manifest["scope"] == "/"
            assert manifest["display"] == "standalone"
            icons = manifest.get("icons", [])
            assert len(icons) >= 4
            purposes = {ic.get("purpose") for ic in icons}
            sizes = {ic.get("sizes") for ic in icons}
            assert {"any", "maskable"}.issubset(purposes)
            assert {"192x192", "512x512"}.issubset(sizes)
            for ic in icons:
                r_ic = client.get(ic["src"])
                assert r_ic.status_code == 200
                assert "image/png" in (r_ic.headers.get("Content-Type") or "").lower()
                assert r_ic.data[:8] == b"\x89PNG\r\n\x1a\n"

    def test_feedback_submission_validation_honeypot_rate_limit_and_admin_view(self, app, client, tmp_path, monkeypatch):
        """POST /api/feedback validates, ignores honeypots, enforces hourly IP rate limit, and appears in Admin Insights."""
        import admin_insights
        from aerofuel import core, routes
        from aerofuel.feedback import FeedbackStore

        fb_db = str(tmp_path / "feedback_test.db")
        fb_store = FeedbackStore(fb_db, ip_hourly_limit=2)
        for mod in (core, routes, admin_insights):
            monkeypatch.setattr(mod, "feedback_store", fb_store)
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "fb-admin-secret")

        with app.app_context():
            hdrs = {"Content-Type": "application/json", "X-Requested-With": "XMLHttpRequest"}

            # Too-short message rejected
            r_short = client.post("/api/feedback", data=json.dumps({"category": "bug", "message": "hi"}), headers=hdrs)
            assert r_short.status_code == 400

            # Invalid email rejected
            r_bad_email = client.post(
                "/api/feedback",
                data=json.dumps({"category": "feature", "message": "Please add density altitude", "contact_email": "not-an-email"}),
                headers=hdrs,
            )
            assert r_bad_email.status_code == 400

            # Honeypot silently succeeds without storing
            r_bot = client.post(
                "/api/feedback",
                data=json.dumps({"category": "general", "message": "Buy cheap watches now!", "website": "http://spam.invalid"}),
                headers=hdrs,
            )
            assert r_bot.status_code == 200
            assert fb_store.count_feedback() == 0

            # Valid feedback stored cleanly
            r_ok1 = client.post(
                "/api/feedback",
                data=json.dumps({
                    "category": "data",
                    "airport_icao": "ksql",
                    "message": "Runway 30 lighting note needs updating.",
                    "contact_email": "pilot@flyrv.org",
                }),
                headers=hdrs,
            )
            assert r_ok1.status_code == 201
            assert r_ok1.get_json()["status"] == "ok"

            # Second submission succeeds; third hits per-IP hourly limit (429)
            r_ok2 = client.post(
                "/api/feedback",
                data=json.dumps({"category": "feature", "message": "Love the 90-day trend tooltip!"}),
                headers=hdrs,
            )
            assert r_ok2.status_code == 201

            r_rl = client.post(
                "/api/feedback",
                data=json.dumps({"category": "general", "message": "Third submission in the same hour."}),
                headers=hdrs,
            )
            assert r_rl.status_code == 429
            assert int(r_rl.headers.get("Retry-After", "0")) > 0

            # Admin Insights lists both feedback rows cleanly
            admin_hdrs = {"X-Auth-Proxy-Secret": "fb-admin-secret", "X-Auth-User-Role": "admin"}
            r_views = client.get("/api/admin/views", headers=admin_hdrs)
            assert r_views.status_code == 200
            assert any(v["id"] == "feedback" for v in r_views.get_json()["views"])

            r_fb_view = client.get("/api/admin/views/feedback", headers=admin_hdrs)
            assert r_fb_view.status_code == 200
            rows = r_fb_view.get_json()["rows"]
            assert len(rows) == 2
            assert any(row["airport"] == "KSQL" and row["contact"] == "pilot@flyrv.org" for row in rows)

    def test_static_us_state_borders_geojson(self, app, client):
        """Verify local US interior state borders GeoJSON is served cleanly as JSON for zoomed-out map overlay."""
        with app.app_context():
            response = client.get("/static/data/us-state-borders.json")
            assert response.status_code == 200
            assert "json" in (response.headers.get("Content-Type") or "").lower()
            data = json.loads(response.data.decode("utf-8"))
            assert data["type"] == "Feature"
            geom = data["geometry"]
            assert geom["type"] == "MultiLineString"
            coords = geom["coordinates"]
            assert len(coords) >= 100
            assert all(len(line) >= 2 for line in coords)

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

    def test_api_airports_private_index(self, app, client):
        """Verify GET /api/airports/private-index returns 200 with airports list."""
        with app.app_context():
            response = client.get("/api/airports/private-index")
            assert response.status_code == 200
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "ok"
            assert isinstance(data["airports"], list)
            assert data["count"] == len(data["airports"])

    def test_api_airports_private_fueled(self, app, client):
        """Verify GET /api/airports/private-fueled returns compact list of fueled private airports."""
        with app.app_context():
            response = client.get("/api/airports/private-fueled")
            assert response.status_code == 200
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "ok"
            assert isinstance(data["private_fueled_airports"], list)
            assert data["count"] == len(data["private_fueled_airports"])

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

    def test_api_airnav_health(self, app, client, monkeypatch):
        """Verify /api/airnav/health is admin-only (403 for public) and returns full telemetry to admins."""
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "health-admin-secret")
        with app.app_context():
            response = client.get("/api/airnav/health")
            assert response.status_code == 403
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "error"
            assert "warmer" not in data
            assert "service" not in data

            admin_res = client.get(
                "/api/airnav/health",
                headers={"X-Auth-Proxy-Secret": "health-admin-secret", "X-Auth-User-Role": "admin"},
            )
            assert admin_res.status_code == 200
            admin_data = json.loads(admin_res.data.decode("utf-8"))
            assert admin_data["status"] == "ok"
            assert "AvGas Map Live Fuel Proxy" in admin_data["service"]

    def test_api_ourairports_status(self, app, client):
        """Verify /api/ourairports/status returns dataset metadata and timestamps."""
        with app.app_context():
            response = client.get("/api/ourairports/status")
            assert response.status_code == 200
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "ok"
            assert data["total_airports"] > 0

    def test_api_fuel_prices_removed(self, app, client, monkeypatch):
        """Verify retired /api/fuel-prices legacy endpoint returns 404 even for admins."""
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "catalog-admin-secret")
        with app.app_context():
            assert client.get("/api/fuel-prices").status_code == 404
            assert client.get(
                "/api/fuel-prices",
                headers={"X-Auth-Proxy-Secret": "catalog-admin-secret", "X-Auth-User-Role": "admin"},
            ).status_code == 404

    def test_api_airnav_lookup_cached(self, app, client, monkeypatch):
        """Verify /api/airnav?icao=KSQL is admin-only (403 public, 200 admin with cached data)."""
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
        admin_hdrs = {"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"}
        with app.app_context():
            pub_resp = client.get("/api/airnav?icao=KSQL")
            assert pub_resp.status_code == 403

            response = client.get("/api/airnav?icao=KSQL", headers=admin_hdrs)
            assert response.status_code == 200
            data = json.loads(response.data.decode("utf-8"))
            assert data["status"] == "ok"
            assert data["icao"] == "KSQL"
            assert "target" in data
            assert len(data["airports"]) > 0

    def test_api_airnav_missing_icao(self, app, client, monkeypatch):
        """Verify /api/airnav is 403 public and 400 for admin without icao."""
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
        admin_hdrs = {"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"}
        with app.app_context():
            assert client.get("/api/airnav").status_code == 403
            response = client.get("/api/airnav", headers=admin_hdrs)
            assert response.status_code == 400

    def test_api_route_plan_missing_params_and_legacy_alias_404(self, app, client):
        """Verify /api/route/plan without destination returns 400 and legacy /api/airnav/route is 404."""
        with app.app_context():
            assert client.get("/api/route/plan?origin=KSQL").status_code == 400
            assert client.get("/api/airnav/route?origin=KSQL").status_code == 404

    def test_api_airnav_sync_invalid_payload(self, app, client, monkeypatch):
        """Verify /api/airnav/sync fails closed with 403 when no admin credentials are configured."""
        monkeypatch.delenv("PORTAL_PROXY_SECRET", raising=False)
        monkeypatch.delenv("AEROFUEL_ADMIN_TOKEN", raising=False)
        with app.app_context():
            response = client.post("/api/airnav/sync", json={})
            assert response.status_code == 403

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
            assert view_ids == {
                "access",
                "errors",
                "auth",
                "users",
                "fbos",
                "feedback",
                "airports",
                "traffic",
                "ips",
                "status",
            }
            users_meta = next(v for v in views if v["id"] == "users")
            assert users_meta["detail_view"] == "user_detail"
            assert users_meta["detail_key"] == "email"

            res_status = client.get("/api/admin/views/status", headers=headers)
            assert res_status.status_code == 200
            status_data = res_status.get_json()
            assert status_data["type"] == "report"
            assert status_data["title"] == "AvGas Map — Dataset & Cache"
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
            # (4 seed lines + 1 ADMIN_AUTH_FAILED audit line + 1 [ACCESS] 403 line = 6)
            log_lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(log_lines) == 6
            assert any("ADMIN_AUTH_FAILED" in ln for ln in log_lines)
            assert not any("/api/admin/" in ln and "| 200" in ln for ln in log_lines)

    def test_admin_insights_user_detail_and_traffic_views(self, app, client, monkeypatch, tmp_path):
        """Verify clickable Users detail modal (user_detail) and Traffic & Load report view."""
        from datetime import datetime, timedelta, timezone
        import admin_insights
        from aerofuel.auth import AuthStore
        from aerofuel.fbo_comments import FBOCommentStore
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "portal-secret-456")
        db_path = str(tmp_path / "admin_detail.db")
        auth = AuthStore(db_path=db_path)
        pr_store = PilotReportStore(db_path=db_path)
        pi_store = PriceIntelligenceStore(db_path=db_path)
        fc_store = FBOCommentStore(db_path=db_path)

        # Register + verify a pilot, save preferences, and create report/confirm/comment activity
        reg = auth.register_with_password(
            "rv7pilot@flyrv.org",
            "PilotPass123",
            ip="198.51.100.77",
        )
        ok_v, _msg_v, verified_user = auth.verify_code("rv7pilot@flyrv.org", reg["code"], ip="198.51.100.77")
        assert ok_v and verified_user
        uid = verified_user["id"]
        ok_p, _msg_p, _u = auth.update_user_preferences(
            uid,
            ip="198.51.100.77",
            preferences={
                "home_airport": "S39",
                "priority_fuel": "100LL",
                "service_type": "self",
                "min_runway": "3000",
                "default_radius": 75,
                "aircraft": {"tas": 175, "gph": 10.0, "usableGal": 67, "reserveMin": 45, "buyGal": 30, "opCostPerHr": 0},
            },
        )
        assert ok_p
        pr_store.submit_report(
            icao="KSQL",
            fuel_type="100LL",
            service_type="Self-Serve",
            price=6.45,
            fbo_name="Rabbit Aviation",
            notes="Self-serve working",
            user_id=uid,
            reporter_email="rv7pilot@flyrv.org",
            ip="198.51.100.77",
        )
        pi_store.confirm_price(
            icao="KPAO",
            fuel_type="100LL",
            service_type="Self-Serve",
            price=7.10,
            user_id=uid,
            confirmer_email="rv7pilot@flyrv.org",
            ip="198.51.100.77",
        )
        fc_store.add_comment(
            icao="KSQL",
            fbo_name="Rabbit Aviation",
            comment="Great crew car and quick fuel.",
            user_id=uid,
            user_email="rv7pilot@flyrv.org",
            ip="198.51.100.77",
        )

        now_utc = datetime.now(timezone.utc)
        ts_recent = (now_utc - timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M:%S UTC")
        ts_hour = (now_utc - timedelta(minutes=35)).strftime("%Y-%m-%d %H:%M:%S UTC")
        ts_day = (now_utc - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S UTC")
        log_file = tmp_path / "aerofuel.log"
        log_file.write_text(
            "\n".join(
                [
                    f"{ts_day} | [ACCESS] | ip=203.0.113.5 | GET / | 200",
                    f"{ts_day} | [ACCESS] | ip=203.0.113.5 | GET /api/airport/KSQL | 200",
                    f"{ts_day} | [SCANNER_BLOCK] | ip=203.0.113.99 | banned=900s | trigger=GET /.env | strikes=12",
                    f"{ts_hour} | [ACCESS] | ip=198.51.100.77 | GET / | 200",
                    f"{ts_hour} | [ACCESS] | ip=198.51.100.77 | GET /api/airports/KSQL/history?days=90&fuel_type=all | 200",
                    f"{ts_recent} | [ACCESS] | ip=198.51.100.77 | PATCH /api/account/preferences | 200",
                    f"{ts_recent} | [AUTH] | PREFERENCES_UPDATED | ip=198.51.100.77 | user=rv7pilot@flyrv.org | home=S39",
                    f"{ts_recent} | [ACCESS] | ip=198.51.100.77 | GET /api/airport/ZZZZ | 404",
                    f"{ts_recent} | [ACCESS] | ip=198.51.100.770 | GET /should-not-match-prefix-ip | 200",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        app.config["AEROFUEL_LOG_FILE"] = str(log_file)
        monkeypatch.setattr(admin_insights, "auth_store", auth)
        monkeypatch.setattr(admin_insights, "DB_PATH", db_path)

        headers = {
            "X-Auth-Proxy-Secret": "portal-secret-456",
            "X-Auth-User-Role": "admin",
        }
        with app.app_context():
            # Users table exposes detail_view/detail_key and Home column
            r_users = client.get("/api/admin/views/users", headers=headers)
            assert r_users.status_code == 200
            users_data = r_users.get_json()
            assert users_data["detail_view"] == "user_detail"
            assert users_data["detail_key"] == "email"
            row = next(r for r in users_data["rows"] if r["email"] == "rv7pilot@flyrv.org")
            assert row["home"] == "S39"

            # Unauthorized and unknown target checks
            assert client.get("/api/admin/views/user_detail?target=rv7pilot@flyrv.org").status_code == 403
            assert client.get("/api/admin/views/user_detail?target=nobody@flyrv.org", headers=headers).status_code == 404
            assert client.get("/api/admin/views/user_detail", headers=headers).status_code == 404

            # User detail report payload matches n890gf-home modal contract
            r_detail = client.get("/api/admin/views/user_detail?target=rv7pilot@flyrv.org", headers=headers)
            assert r_detail.status_code == 200
            detail = r_detail.get_json()
            assert detail["type"] == "report"
            assert detail["title"] == "Pilot: rv7pilot@flyrv.org"
            sec_by_prefix = {s["title"].split(" (")[0]: s for s in detail["sections"]}
            assert "Profile" in sec_by_prefix
            assert "Saved Preferences & Aircraft" in sec_by_prefix
            assert "Price Reports" in sec_by_prefix
            assert "Price Confirmations" in sec_by_prefix
            assert "FBO Comments" in sec_by_prefix
            assert "Auth & Account Events" in sec_by_prefix
            assert "Recent Activity Logs" in sec_by_prefix

            profile_kv = {i["label"]: i["value"] for i in sec_by_prefix["Profile"]["items"]}
            assert profile_kv["Home Airport"] == "S39"
            assert profile_kv["Last IP"] == "198.51.100.77"
            assert "1 report(s)" in profile_kv["Contributions"]
            assert "1 confirm(s)" in profile_kv["Contributions"]
            assert "1 comment(s)" in profile_kv["Contributions"]

            prefs_kv = {i["label"]: i["value"] for i in sec_by_prefix["Saved Preferences & Aircraft"]["items"]}
            assert "175 kt" in prefs_kv["Aircraft Performance"]
            assert "75 NM" == prefs_kv["Scan Radius"]

            assert len(sec_by_prefix["Price Reports"]["rows"]) == 1
            assert sec_by_prefix["Price Reports"]["rows"][0]["icao"] == "KSQL"
            assert len(sec_by_prefix["Price Confirmations"]["rows"]) == 1
            assert sec_by_prefix["Price Confirmations"]["rows"][0]["icao"] == "KPAO"
            assert len(sec_by_prefix["FBO Comments"]["rows"]) == 1
            assert "crew car" in sec_by_prefix["FBO Comments"]["rows"][0]["comment"]
            assert len(sec_by_prefix["Auth & Account Events"]["rows"]) >= 2

            log_sec = sec_by_prefix["Recent Activity Logs"]
            assert log_sec["type"] == "logs"
            assert any("PREFERENCES_UPDATED" in ln for ln in log_sec["lines"])
            assert any("/api/airports/KSQL/history" in ln for ln in log_sec["lines"])
            # Exact IP matching must not leak 198.51.100.770
            assert not any("should-not-match-prefix-ip" in ln for ln in log_sec["lines"])

            # Traffic & Load view
            assert client.get("/api/admin/views/traffic").status_code == 403
            r_traffic = client.get("/api/admin/views/traffic", headers=headers)
            assert r_traffic.status_code == 200
            traffic = r_traffic.get_json()
            assert traffic["type"] == "report"
            assert traffic["title"] == "AvGas Map — Traffic & System Load"
            t_secs = {s["title"].split(" —")[0]: s for s in traffic["sections"]}
            assert "Traffic Overview" in t_secs
            assert "System & Capacity Health" in t_secs
            assert "Hourly Traffic" in t_secs
            assert "Daily Traffic" in t_secs
            assert "Top Endpoints" in t_secs
            assert "Top IPs" in t_secs

            ov_kv = {i["label"]: i["value"] for i in t_secs["Traffic Overview"]["items"]}
            # 3 seeded recent + 4 logged 403/404 admin probes above = 7 in 15m, 9 in 1h, 11 in 24h/7d
            assert ov_kv["Requests (15m / 1h / 24h / 7d)"] == "7 / 9 / 11 / 11"
            assert "1 ban(s) in 24h" in ov_kv["Scanner Shield"]
            assert ov_kv["Page Loads GET / (1h / 24h / 7d)"] == "1 / 2 / 2"

            ep_names = {r["endpoint"] for r in t_secs["Top Endpoints"]["rows"]}
            assert "GET /api/airport/<ICAO>" in ep_names
            assert "GET /api/airports/<ICAO>/history" in ep_names
            assert "GET /" in ep_names

            sys_labels = {i["label"] for i in t_secs["System & Capacity Health"]["items"]}
            assert any("CPU" in lbl for lbl in sys_labels)
            assert "Data Storage (SSD)" in sys_labels
            assert "DB / Access Log Size" in sys_labels

    def test_route_airports_remain_when_radar_disabled_in_app_js(self, app, client):
        """Verify app.js renders active route stops independently of the optional Scan Ring."""
        with app.app_context():
            response = client.get("/static/js/app.js")
            assert response.status_code == 200
            content = response.data.decode("utf-8")
            assert "function getRouteStopMap()" in content
            assert "STATE.activeRoute && Array.isArray(STATE.activeRoute.stops)" in content
            assert "function updateVisiblePillMarkers()" in content
            assert "function redrawAirportCanvas()" in content
            assert "fleet_summary.json" not in content

    def test_radar_power_hotkey_and_tooltip_in_app_js(self, app, client):
        """Verify app.js contains keyboard shortcut (R) to toggle optional Scan Ring."""
        with app.app_context():
            response = client.get("/static/js/app.js")
            assert response.status_code == 200
            content = response.data.decode("utf-8")
            assert "else if (k === 'r')" in content
            assert "document.getElementById('btn-ring-toggle')?.click();" in content
            assert "function updateRingVisuals()" in content
            assert "STATE.ringEnabled" in content

    def test_radar_power_button_tooltip_in_template(self, app, client):
        """Verify index.html renders optional Scan Ring toggle button with shortcut R in title attribute."""
        with app.app_context():
            response = client.get("/")
            assert response.status_code == 200
            html = response.data.decode("utf-8")
            assert 'id="btn-ring-toggle"' in html
            assert "Toggle Optional Range / Scan Ring (R)" in html

    def test_hover_power_button_in_template_and_app_js(self, app, client):
        """Verify index.html and app.js provide lightweight non-intrusive hover tooltip instead of hijacking panels."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            assert 'id="map-hover-tooltip"' in html
            assert 'class="map-hover-tooltip"' in html

            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "function showHoverTooltipForAirport(" in js
            assert "function hideHoverTooltip(" in js
            assert "map-hover-tooltip" in js

    def test_radar_off_collapses_sidebar_in_app_js(self, app, client):
        """Verify app.js supports collapsing and expanding the unified left task rail."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            assert 'id="task-rail"' in html
            assert 'id="btn-rail-collapse"' in html
            assert 'id="btn-rail-expand"' in html

            response = client.get("/static/js/app.js")
            assert response.status_code == 200
            content = response.data.decode("utf-8")
            assert "function setRailCollapsed(collapsed)" in content
            assert "setRailCollapsed(!STATE.railCollapsed)" in content

    def test_collapsed_sidebar_zoom_controls_not_overlapping_in_css(self, app, client):
        """Verify style.css shifts top-right and bottom-right map controls cleanly when Airport Inspector is open."""
        with app.app_context():
            response = client.get("/static/css/style.css")
            assert response.status_code == 200
            css = response.data.decode("utf-8")
            assert "body.inspector-open .leaflet-top.leaflet-right" in css
            assert "body.inspector-open .leaflet-bottom.leaflet-right" in css
            assert "right: 414px !important;" in css

    def test_legend_secondary_descriptors_removed_and_styles(self, app, client):
        """Verify secondary descriptors are removed from fuel price tiers and compact 3-tier legend is styled."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            for descriptor in ["Best Value", "Above Avg", "On-Demand"]:
                assert descriptor not in html
            assert 'class="legend-tier-sub"' not in html
            assert 'id="fuel-legend-hud"' in html
            assert 'class="legend-inline-dots"' in html

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert "#fuel-legend-hud" in css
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
        """Verify Scan Ring visuals, 60 FPS render cache, and viewport pill collision updates in app.js."""
        with app.app_context():
            response = client.get("/static/js/app.js")
            assert response.status_code == 200
            content = response.data.decode("utf-8")
            assert "radiusCircle._renderer._update()" in content
            assert "function rebuildRenderCache()" in content
            assert "function updateRingVisuals()" in content
            assert "STATE.circleCenter.lat" in content
            assert "STATE.circleCenter.lng" in content

    def test_mobile_fuel_map_interface_elements(self, app, client):
        """Verify v4.0.0 mobile navigation dock, bottom sheets, Duo side-rail, and backdrop in templates, CSS, and JS."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            assert 'id="mobile-action-bar"' in html
            assert 'id="mobile-btn-nearby"' in html
            assert 'id="mobile-btn-route"' in html
            assert 'id="mobile-btn-filters"' in html
            assert 'id="mobile-btn-ring"' in html
            assert 'id="mobile-btn-legend"' in html
            assert 'id="mobile-btn-menu"' in html
            assert 'id="route-airplane-select"' in html
            assert 'id="route-max-leg-hrs"' in html
            assert 'id="route-cruise-alt"' in html
            assert 'id="route-max-ceiling"' in html
            assert 'id="route-avoid-restricted"' in html
            assert 'id="route-avoid-moa"' in html
            assert 'id="route-avoid-terrain"' in html
            assert 'id="route-terrain-mtn"' in html
            assert 'id="airplane-editor-dialog"' in html
            assert 'id="ac-cruise-alt"' in html
            assert 'id="ac-max-ceiling"' in html
            assert 'id="chk-export-include-doglegs"' in html
            assert 'id="mobile-drawer-backdrop"' in html
            assert 'class="mobile-sheet-header"' in html
            assert 'id="task-rail"' in html
            assert 'id="airport-inspector"' in html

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
            assert "html.duo-side-rail-right #task-rail" in css
            assert "html.duo-side-rail-right #airport-inspector" in css

            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "setupMobileInterface" in js
            assert "closeAllDrawers" in js
            assert "openDrawer" in js
            assert "mobile-airports-badge" in js
            assert "syncNavPlacement" in js

    def test_mobile_scale_toggle_and_collapsible_scale(self, app, client):
        """Verify the scale is collapsible, has toggle control button, and starts collapsed on mobile."""
        with app.app_context():
            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "AeroScaleControl" in js
            assert "ScaleToggle" in js
            assert "leaflet-control-scale-toggle" in js
            assert "leaflet-control-scale-btn" in js
            assert "aeroScaleControl.collapse()" in js

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert ".leaflet-control-scale-toggle" in css
            assert ".scale-collapsed" in css
            assert ".aero-scale-close-btn" in css

    def test_mobile_map_controls_positioning(self, app, client):
        """Verify map controls have desktop Inspector clearance and responsive mobile breakpoints."""
        with app.app_context():
            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert "@media (min-width: 861px)" in css
            assert "@media (max-width: 860px)" in css
            assert "body.inspector-open .leaflet-top.leaflet-right" in css
            assert "right: 414px !important;" in css

    def test_selected_airport_hud_when_radar_off(self, app, client):
        """Verify v4.0.0 single right slide-over Airport Inspector works independently of Scan Ring state."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            assert 'id="airport-inspector"' in html
            assert 'id="inspector-content"' in html

            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "function inspectAirport(" in js
            assert "function renderInspector(" in js
            assert "function closeInspector(" in js
            assert "STATE.selectedAirport" in js
            assert "inspector-open" in js

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert "#airport-inspector" in css
            assert "#airport-inspector.open" in css

    def test_js_syntax_validation(self):
        """Verify static/js/app.js and static/js/duo_layout.js pass node -c syntax checks."""
        node_bin = shutil.which("node")
        if node_bin:
            for rel_path in ("static/js/app.js", "static/js/duo_layout.js"):
                abs_path = os.path.join(PROJECT_ROOT, rel_path)
                res = subprocess.run([node_bin, "-c", abs_path], capture_output=True, text=True)
                assert res.returncode == 0, f"JavaScript syntax error in {rel_path}: {res.stderr}"

    def test_mobile_airport_hud_and_popup_centered(self, app, client):
        """Verify Airport Inspector and Task Rail render as clean bottom sheets on mobile."""
        with app.app_context():
            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert "#airport-inspector.open" in css
            assert "#task-rail.mobile-open" in css
            assert "border-radius: 20px 20px 0 0;" in css
            assert "#fuel-legend-hud.mobile-open" in css

    def test_fuel_checker_trip_burn_and_cost_logic(self, app, client):
        """Verify unified aircraft profile, round-trip fuel burn math, effective $/gal, and net savings."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            assert 'id="ac-gallons"' in html
            assert 'id="ac-gph"' in html
            assert 'id="ac-tas"' in html
            assert 'id="ac-usable"' in html
            assert 'id="ac-reserve"' in html
            assert 'id="ac-op-cost"' in html
            assert 'id="nearby-sort-select"' in html
            assert 'id="btn-map-eff-toggle"' in html
            assert "Home Base / Origin" in html

            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "function calculateTripFuelCost(" in js
            assert "AEROFUEL_AIRCRAFT_V4" in js
            assert "rtBurnGal" in js
            assert "usedToReturnGal" in js
            assert "effPricePerGal" in js
            assert "netSavings" in js
            assert "computeSafeLegNm" in js

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert ".airplane-dialog" in css
            assert ".airplane-form-grid" in css

    def test_map_drag_stability_and_hud_glitch_prevention(self, app, client):
        """Verify map drag handlers suppress hover tooltips during pan/zoom/drag."""
        with app.app_context():
            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "isMapDragging" in js
            assert "map.on('dragstart movestart zoomstart'" in js
            assert "map.on('dragend moveend zoomend'" in js
            assert "hideHoverTooltip()" in js
            assert "isMapDragging || isHandleDragging" in js

    def test_origin_extension_button_hitbox_and_stacking(self, app, client):
        """Verify Home Base / Origin selection and map controls prevent click propagation cleanly."""
        with app.app_context():
            res_html = client.get("/")
            assert res_html.status_code == 200
            html = res_html.data.decode("utf-8")
            assert 'id="origin-airport-input"' in html
            assert 'id="btn-clear-origin"' in html

            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "function setOriginAirport(" in js
            assert "function clearOriginAirport(" in js
            assert "function updateOriginVectorLine(" in js
            assert "L.DomEvent.disableClickPropagation" in js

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
        """Verify touch-friendly hit radius, Airport Inspector, and Home Base toggling."""
        with app.app_context():
            res_js = client.get("/static/js/app.js")
            assert res_js.status_code == 200
            js = res_js.data.decode("utf-8")
            assert "isTouchDevice()" in js
            assert "inspectAirport(clickedApt)" in js
            assert "function setOriginAirport(" in js
            assert "function clearOriginAirport(" in js
            assert "isAirportCurrentOrigin(" in js

            res_css = client.get("/static/css/style.css")
            assert res_css.status_code == 200
            css = res_css.data.decode("utf-8")
            assert "#airport-inspector" in css
            assert ".inspector-content" in css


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
        from aerofuel import core, routes
        import admin_insights
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard

        db_path = str(tmp_path / "aerofuel.db")
        guard = AirNavGuard(db_path=db_path, jitter_max=0.0, **guard_kwargs)
        test_client = AirNavClient(
            db_path=db_path,
            cache_ttl=259200,
            negative_cache_ttl=604800,
            refresh_cooldown=21600,
            request_delay=guard.min_request_delay,
            guard=guard,
        )
        monkeypatch.setattr(core, "airnav", test_client)
        monkeypatch.setattr(routes, "airnav", test_client)
        monkeypatch.setattr(admin_insights, "airnav", test_client)
        monkeypatch.setattr(core, "DB_PATH", db_path)
        monkeypatch.setattr(admin_insights, "DB_PATH", db_path)
        return test_client, guard, db_path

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
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
        admin_hdrs = {"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"}

        with app.app_context():
            assert client.get("/api/airnav?icao=KSQL").status_code == 403
            res = client.get("/api/airnav?icao=KSQL", headers=admin_hdrs)
            assert res.status_code == 200
            data = res.get_json()
            assert data["status"] == "ok"
            assert data["from_cache"] is True
            assert data["target"]["icao"] == "KSQL"
            assert data["count"] >= 1
            assert len(calls) == 0

    def test_unknown_airport_rejected_without_upstream_call(self, app, client, tmp_path, monkeypatch):
        """Unknown or bogus airport codes must return 404 (admin) / 403 (public) with 0 AirNav requests."""
        import urllib.request

        self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: calls.append(a))
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
        admin_hdrs = {"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"}

        with app.app_context():
            assert client.get("/api/airnav?icao=FAKE9").status_code == 403
            res = client.get("/api/airnav?icao=FAKE9", headers=admin_hdrs)
            assert res.status_code == 404
            res_bad = client.get("/api/airnav?icao=../../etc", headers=admin_hdrs)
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
            # Public /api/airnav is disabled under the warmer-only AirNav policy (0 upstream calls, generic 403)
            res_pub = client.get("/api/airnav?icao=KSQL&refresh=1")
            assert res_pub.status_code == 403
            pub_data = res_pub.get_json()
            assert "live_refresh_disabled" not in pub_data
            assert len(calls) == 0

            admin_hdrs = {"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"}
            # Admin GET /api/airnav?refresh=1 is read-only cached lookup (0 upstream calls; prevents GET CSRF)
            res_admin_get = client.get("/api/airnav?icao=KSQL&refresh=1", headers=admin_hdrs)
            assert res_admin_get.status_code == 200
            assert res_admin_get.get_json()["from_cache"] is True
            assert len(calls) == 0

            # Live refresh is exclusively via POST /api/admin/airports/<icao>/refresh
            res_admin = client.post("/api/admin/airports/KSQL/refresh", headers=admin_hdrs)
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

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
        admin_hdrs = {"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"}

        with app.app_context():
            # Public callers are blocked from /api/airnav completely (0 upstream calls)
            res_pub = client.get("/api/airnav?icao=KPAO")
            assert res_pub.status_code == 403
            assert len(calls) == 0

            # Admin POST refresh fetches local.html once and caches it
            res = client.post("/api/admin/airports/KPAO/refresh", headers=admin_hdrs)
            assert res.status_code == 200
            data = res.get_json()
            assert data["from_cache"] is False
            assert data["target"]["best_price"] == 6.89
            assert len(calls) == 1

            # Second admin GET call is served from cache with 0 upstream calls
            res2 = client.get("/api/airnav?icao=KPAO", headers=admin_hdrs)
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

    def test_fetch_local_includes_negative_target_when_only_nearby_have_fuel(self, tmp_path, monkeypatch):
        """Regional local.html lookup returns target negative record at index 0 when nearby airports have fuel but target does not."""
        import gzip
        import urllib.request

        test_airnav, _guard, _ = self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        local_html = """
        <html><body>
        <h2>Fuel prices within 45 miles of KAVX</h2>
        <table>
          <tr><th>Airport</th><th>Brand</th><th>100LL</th></tr>
          <tr><td><a href="/airport/KTOA">KTOA</a> Torrance, CA</td><td></td><td></td></tr>
          <tr><td><a href="/airport/KTOA/fbo">South Bay Aviation</a></td><td>Avfuel</td><td>SS $6.59</td></tr>
        </table>
        </body></html>
        """.encode("utf-8")
        gz_body = gzip.compress(local_html)

        def fake_urlopen(req, *a, **kw):
            return _FakeResponse(gz_body, headers={"Content-Encoding": "gzip"})

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        monkeypatch.setattr(
            test_airnav,
            "get_airport_fuel",
            lambda ident, force_refresh=False: {
                "icao": ident,
                "fbos": [],
                "best_price": None,
                "no_fuel_reported": True,
            },
        )

        parsed = test_airnav.fetch_local_fuel_prices("KAVX")
        assert parsed is not None
        assert parsed["target"]["icao"] == "KAVX"
        assert parsed["target"]["no_fuel_reported"] is True
        assert parsed["airports"][0]["icao"] == "KAVX"
        assert parsed["airports"][0]["no_fuel_reported"] is True
        assert len(parsed["airports"]) == 2
        assert parsed["count"] == 2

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
        # Expire the saved cache timestamp in SQLite
        test_airnav.set_cache_timestamp("KSQL", 1000.0)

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

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
        admin_hdrs = {"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"}

        with app.app_context():
            # Admin explicit POST refresh triggers live fetch -> 1 upstream call trips circuit & returns stale KSQL
            res_stale = client.post("/api/admin/airports/KSQL/refresh", headers=admin_hdrs)
            assert res_stale.status_code == 200
            stale_json = res_stale.get_json()
            assert stale_json["stale_fallback"] is True
            assert stale_json["target"]["best_price"] == 6.10
            assert len(calls) == 1

            is_open, retry_after, reason = guard.check_circuit()
            assert is_open is True
            assert retry_after >= 120
            assert "429" in reason

            # Subsequent admin uncached refresh must fail fast with 503 + Retry-After and 0 upstream calls
            res_uncached = client.post("/api/admin/airports/KHAF/refresh", headers=admin_hdrs)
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

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
        admin_hdrs = {"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"}

        with app.app_context():
            headers = {"CF-Connecting-IP": "203.0.113.55"}
            # Public requests to /api/airnav are blocked with 403 (0 upstream calls)
            assert client.get("/api/airnav?icao=KPAO", headers=headers).status_code == 403

            # Verify guard per-IP limit directly
            ok1, _ = guard.check_and_consume_ip_budget("203.0.113.55", "airport")
            ok2, _ = guard.check_and_consume_ip_budget("203.0.113.55", "airport")
            ok3, retry_after = guard.check_and_consume_ip_budget("203.0.113.55", "airport")
            assert ok1 is True and ok2 is True
            assert ok3 is False and retry_after >= 1

            # Cached airport still succeeds from cache for admin (and public reads via /api/airport/KSQL)
            res_cached = client.get("/api/airnav?icao=KSQL", headers={**headers, **admin_hdrs})
            assert res_cached.status_code == 200
            assert res_cached.get_json()["from_cache"] is True
            assert client.get("/api/airport/KSQL", headers=headers).status_code == 200

            # Verify global per-minute budget directly
            guard_min_test = guard
            guard_min_test.global_max_per_minute = 2
            guard_min_test.acquire_upstream_slot("airport", "KPAO")
            guard_min_test.acquire_upstream_slot("airport", "KRHV")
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
        """AirNav route scraper is deleted; route planning runs 100% locally with 0 outbound HTTP calls and returns 410 on source=airnav."""
        import importlib
        import urllib.request

        self._make_isolated_airnav(tmp_path, monkeypatch, min_request_delay=0.0)
        calls = []

        def fail_urlopen(*a, **kw):
            calls.append(a)
            raise AssertionError("Route planning must not make outbound HTTP calls")

        monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "route-admin-secret")
        admin_hdrs = {"X-Auth-Proxy-Secret": "route-admin-secret", "X-Auth-User-Role": "admin"}

        # Deleted scraper module must not exist
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module("aerofuel.airnav_route")

        with app.app_context():
            # Legacy /api/airnav/route alias is removed (404); unknown airport on /api/route/plan is 404 with 0 upstream calls
            assert client.get("/api/airnav/route?origin=FAKE1&destination=KDEN").status_code == 404
            assert client.get("/api/route/plan?origin=FAKE1&destination=KDEN").status_code == 404
            assert len(calls) == 0

            # source=airnav returns 410 Gone for both public and admin callers on /api/route/plan
            r_unauth = client.get("/api/route/plan?origin=KSQL&destination=KDEN&range=400&source=airnav")
            assert r_unauth.status_code == 410
            r_admin = client.get(
                "/api/route/plan?origin=KSQL&destination=KDEN&range=400&source=airnav",
                headers=admin_hdrs,
            )
            assert r_admin.status_code == 410
            r_post = client.post(
                "/api/route/plan",
                json={"origin": "KSQL", "destination": "KDEN", "source": "airnav"},
                headers=admin_hdrs,
            )
            assert r_post.status_code == 410
            assert len(calls) == 0

            # Standard local route planning succeeds with local_v2 and 0 upstream calls
            r0 = client.get("/api/route/plan?origin=KSQL&destination=KDEN&range=400&selected=0")
            assert r0.status_code == 200
            d0 = r0.get_json()
            assert d0["engine"] == "local_v2"
            assert d0["from_cache"] is True
            assert len(calls) == 0

    def test_sync_clamps_delay_and_batch_size(self, app, client, tmp_path, monkeypatch):
        """POST /api/airnav/sync enforces minimum delay >= 1.5s and batch limit <= 25."""
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "sync-admin-secret")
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
                headers={"X-Auth-Proxy-Secret": "sync-admin-secret", "X-Auth-User-Role": "admin"},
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

            pub_health = client.get("/api/airnav/health")
            assert pub_health.status_code == 403
            assert pub_health.headers.get("X-Robots-Tag") == "noindex, nofollow"
            assert "guard" not in pub_health.get_json()
            assert "warmer" not in pub_health.get_json()

            health = client.get(
                "/api/airnav/health",
                headers={"X-Auth-Proxy-Secret": "portal-secret-123", "X-Auth-User-Role": "admin"},
            )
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
            assert any(s["title"] == "Background Cache Warmer" for s in sections)
            assert any(s["title"] == "Pilot Price Reports" for s in sections)


class TestLocalRouterPilotReportsAndWarmer:
    """Offline tests for 100% local routing, crowdsourced pilot price reports, and cache warmer."""

    @staticmethod
    def _setup_isolated_env(tmp_path, monkeypatch, **guard_kwargs):
        from aerofuel import core, routes
        import admin_insights
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.auth import AuthStore
        from aerofuel.cache_warmer import AirNavCacheWarmer
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        db_path = str(tmp_path / "aerofuel.db")
        guard = AirNavGuard(db_path=db_path, jitter_max=0.0, **guard_kwargs)
        test_client = AirNavClient(
            db_path=db_path,
            cache_ttl=259200,
            negative_cache_ttl=604800,
            refresh_cooldown=21600,
            request_delay=guard.min_request_delay,
            guard=guard,
        )
        store = PilotReportStore(db_path)
        intel = PriceIntelligenceStore(db_path)
        auth = AuthStore(db_path)
        warmer = AirNavCacheWarmer(
            airnav_client=test_client,
            data_dir=core.DATA_DIR,
            enabled=True,
            interval_seconds=60,
            stale_threshold_seconds=3600,
        )

        monkeypatch.setattr(core, "airnav", test_client)
        monkeypatch.setattr(routes, "airnav", test_client)
        monkeypatch.setattr(admin_insights, "airnav", test_client)
        monkeypatch.setattr(core, "pilot_reports", store)
        monkeypatch.setattr(routes, "pilot_reports", store)
        monkeypatch.setattr(admin_insights, "pilot_reports", store)
        monkeypatch.setattr(core, "price_intel", intel)
        monkeypatch.setattr(routes, "price_intel", intel)
        monkeypatch.setattr(admin_insights, "price_intel", intel)
        monkeypatch.setattr(core, "auth_store", auth)
        monkeypatch.setattr(routes, "auth_store", auth)
        monkeypatch.setattr(admin_insights, "auth_store", auth)
        monkeypatch.setattr(core, "cache_warmer", warmer)
        monkeypatch.setattr(routes, "cache_warmer", warmer)
        monkeypatch.setattr(admin_insights, "cache_warmer", warmer)
        monkeypatch.setattr(core, "DB_PATH", db_path)
        monkeypatch.setattr(admin_insights, "DB_PATH", db_path)
        return test_client, guard, store, warmer

    def test_local_route_engine_multistop_direct_and_filters(self, app, client, tmp_path, monkeypatch):
        """Local fuel-route engine computes cross-country, direct, and filtered routes with 0 AirNav calls."""
        import urllib.request

        self._setup_isolated_env(tmp_path, monkeypatch, min_request_delay=0.0)
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: calls.append(a))

        with app.app_context():
            # Multi-stop KSQL -> KDEN with 400nm range
            r0 = client.get("/api/route/plan?origin=KSQL&destination=KDEN&range=400&speed=140&gph=8.5&selected=0")
            assert r0.status_code == 200
            d0 = r0.get_json()
            assert d0["status"] == "ok"
            assert d0["engine"] == "local_v2"
            assert d0["from_cache"] is True
            assert len(d0["stops"]) >= 3
            assert d0["stops"][0]["airport_code"] == "KSQL"
            assert d0["stops"][-1]["airport_code"] == "KDEN"
            assert all(s["lat"] is not None and s["lon"] is not None for s in d0["stops"])
            assert d0["stops"][0]["distance_to_next"] is not None
            assert d0["stops"][0]["heading_to_next"] is not None
            assert d0["est_fuel_cost"] > 0
            assert len(d0["routes"]) >= 1

            if len(d0["routes"]) > 1:
                r1 = client.get("/api/route/plan?origin=KSQL&destination=KDEN&range=400&speed=140&gph=8.5&selected=1")
                assert r1.status_code == 200
                assert r1.get_json()["selected_route_idx"] == 1

            # Short direct trip KSQL -> KMOD
            r_short = client.get("/api/route/plan?origin=KSQL&destination=KMOD&range=400")
            assert r_short.status_code == 200
            assert r_short.get_json()["engine"] == "local_v2"

            # Filter constraints: min_runway=5000 & service=self
            r_filt = client.get("/api/route/plan?origin=KSQL&destination=KDEN&range=400&service=self&min_runway=5000")
            assert r_filt.status_code == 200
            filt_data = r_filt.get_json()
            for mid_stop in filt_data["stops"][1:-1]:
                assert mid_stop["longest_runway_ft"] >= 5000

            # Fuel grade filter: 94UL
            r_94 = client.get("/api/route/plan?origin=KSQL&destination=KDEN&range=600&fuel_type=94UL")
            assert r_94.status_code in (200, 404)

            # Unreachable ultra-short range (50nm over ocean/Sierra gap) returns 404 cleanly
            r_unreach = client.get("/api/route/plan?origin=KSQL&destination=KDEN&range=50")
            assert r_unreach.status_code == 404
            assert r_unreach.get_json()["engine"] == "local_v2"

            assert len(calls) == 0

    def test_pilot_price_reports_lifecycle_limits_and_idempotency(self, app, client, tmp_path, monkeypatch):
        """Pilot reports require verified login, validate, rate-limit, merge idempotently, and keep email private."""
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "pilot-admin-secret")
        monkeypatch.delenv("SMTP_USER", raising=False)
        monkeypatch.delenv("SMTP_PASSWORD", raising=False)
        from aerofuel import routes
        from aerofuel.pilot_reports import merge_pilot_reports_into_airport

        self._setup_isolated_env(tmp_path, monkeypatch, min_request_delay=0.0)
        monkeypatch.setattr(routes, "evaluate_airnav_baseline", lambda *a, **k: None)
        captured_codes = []
        orig_register = routes.auth_store.register_with_password

        def spy_register(raw_email, raw_password, ip="unknown"):
            res = orig_register(raw_email, raw_password, ip=ip)
            captured_codes.append((res["email"], res["code"]))
            return res

        monkeypatch.setattr(routes.auth_store, "register_with_password", spy_register)

        with app.app_context():
            # Unauthenticated POST /report-price is rejected with 401 auth_required
            unauth_res = client.post(
                "/api/airports/KSQL/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 5.42},
                headers={"CF-Connecting-IP": "198.51.100.10"},
            )
            assert unauth_res.status_code == 401
            assert unauth_res.get_json()["auth_required"] is True

            # Register pilot account and verify email via OTP to sign in
            req_res = client.post(
                "/api/auth/register",
                json={"email": "Pilot@Rv7Flyer.org", "password": "StrongPassword123!"},
                headers={"CF-Connecting-IP": "198.51.100.10"},
            )
            assert req_res.status_code == 200
            assert "code" not in req_res.get_json()
            assert len(captured_codes) == 1
            ver_res = client.post(
                "/api/auth/verify-code",
                json={"email": "pilot@rv7flyer.org", "code": captured_codes[0][1]},
                headers={"CF-Connecting-IP": "198.51.100.10"},
            )
            assert ver_res.status_code == 200
            assert ver_res.get_json()["authenticated"] is True

            res_post = client.post(
                "/api/airports/KSQL/report-price",
                json={
                    "fuel_type": "100LL",
                    "service_type": "Self-Serve",
                    "price": 5.42,
                    "fbo_name": "San Carlos Pump",
                    "notes": "Verified at pump",
                },
                headers={"CF-Connecting-IP": "198.51.100.10"},
            )
            assert res_post.status_code == 201
            body = res_post.get_json()
            assert body["status"] == "ok"
            assert body["quarantined"] is True
            assert "reporter_email" not in body["report"]
            rep_id = body["report"]["id"]
            # Reporter sees their own pending quote immediately
            assert body["airport"]["best_price"] == 5.42
            assert any(f.get("pilot_reported") for f in body["airport"]["fbos"])

            # Admin confirms the pending report so it promotes live publicly
            admin_hdrs = {"X-Auth-Proxy-Secret": "pilot-admin-secret", "X-Auth-User-Role": "admin"}
            conf_res = client.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={},
                headers=admin_hdrs,
            )
            assert conf_res.status_code == 200
            assert conf_res.get_json()["promoted"] is True

            # GET /api/airport/KSQL & /api/airports/KSQL/reports reflect it immediately and never leak email
            apt_res = client.get("/api/airport/KSQL").get_json()["airport"]
            assert apt_res["best_price"] == 5.42
            assert apt_res["has_pilot_reports"] is True
            reps_res = client.get("/api/airports/KSQL/reports").get_json()
            assert len(reps_res["reports"]) == 1
            assert "reporter_email" not in reps_res["reports"][0]

            # Idempotency: merging twice must not duplicate pilot_reported FBO cards
            once = merge_pilot_reports_into_airport(apt_res, reps_res["reports"])
            twice = merge_pilot_reports_into_airport(once, reps_res["reports"])
            assert sum(1 for f in twice["fbos"] if f.get("pilot_reported")) == 1

            # Validation rejects out-of-bounds price, invalid fuel, honeypot, and unknown airport
            assert client.post("/api/airports/KSQL/report-price", json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 0.50}).status_code == 400
            assert client.post("/api/airports/KSQL/report-price", json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 99.00}).status_code == 400
            assert client.post("/api/airports/KSQL/report-price", json={"fuel_type": "DIESEL", "service_type": "Self-Serve", "price": 5.50}).status_code == 400
            assert client.post("/api/airports/KSQL/report-price", json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 5.50, "website": "http://spam.example"}).status_code == 400
            assert client.post("/api/airports/FAKE9/report-price", json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 5.50}).status_code == 404

            # Duplicate cooldown from same IP for same airport+fuel+service returns 429
            dup_res = client.post(
                "/api/airports/KSQL/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 5.45},
                headers={"CF-Connecting-IP": "198.51.100.10"},
            )
            assert dup_res.status_code == 429
            assert int(dup_res.headers.get("Retry-After", "0")) >= 1

            # Unauthorized DELETE returns 403
            assert client.delete(f"/api/admin/pilot-reports/{rep_id}").status_code == 403

            # Authorized admin DELETE removes report and restores catalog airport
            del_res = client.delete(
                f"/api/admin/pilot-reports/{rep_id}",
                headers={"X-Auth-Proxy-Secret": "pilot-admin-secret", "X-Auth-User-Role": "admin"},
            )
            assert del_res.status_code == 200
            assert del_res.get_json()["airport"]["has_pilot_reports"] is False

    def test_cache_warmer_demand_grid_and_guard_respect(self, app, client, tmp_path, monkeypatch):
        """Cache warmer prioritizes demand queue, skips when circuit open or budget >=70%, and updates metrics."""
        import urllib.request

        test_airnav, guard, _store, warmer = self._setup_isolated_env(
            tmp_path, monkeypatch, min_request_delay=0.0, global_max_per_hour=10
        )

        calls = []

        def fake_urlopen(req, *a, **kw):
            calls.append(req.full_url)
            return _FakeResponse(
                b"<html><body><h2>Fuel prices within 45 miles of KTCY</h2>"
                b"<table><tr><th>Airport</th><th>Brand</th><th>100LL</th></tr>"
                b"<tr><td><a href='/airport/KTCY'>KTCY</a> Tracy, CA</td><td></td><td></td></tr>"
                b"<tr><td><a href='/airport/KTCY/fbo'>Tracy Fuel</a></td><td>Avfuel</td><td>SS $5.85</td></tr>"
                b"</table></body></html>"
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        warmer.enqueue_demand("KTCY")
        status_before = warmer.get_status()
        assert status_before["queue_depth"] == 1
        assert status_before["grid_hubs_count"] > 50

        res = warmer.run_once(force=True)
        assert res["ran"] is True
        assert res["tier"] == "demand_queue"
        assert res["target_icao"] == "KTCY"
        assert len(calls) == 1
        from aerofuel.cache_warmer import DEFAULT_WARMER_INTERVAL_SECONDS, AirNavCacheWarmer

        assert DEFAULT_WARMER_INTERVAL_SECONDS == 600
        default_warmer = AirNavCacheWarmer(airnav_client=test_airnav, data_dir=warmer.data_dir)
        assert default_warmer.interval_seconds == 600

        status_after = warmer.get_status()
        assert status_after["queue_depth"] == 0
        assert status_after["runs_total"] == 1
        assert status_after["interval_seconds"] == warmer.interval_seconds
        assert status_after["jitter_ratio"] == 0.35
        assert status_after["next_run_at"] is not None

        # Non-forced run respects jittered warmer_next_run_at gate
        res_early = warmer.run_once(force=False)
        assert res_early["ran"] is False
        assert res_early["reason"] == "interval_not_elapsed"

        # Delay generator produces non-constant values within jitter bounds
        delays = [warmer._compute_next_delay_seconds() for _ in range(25)]
        assert len(set(delays)) > 5
        assert all(d >= warmer.interval_seconds * 0.65 - 0.01 for d in delays)

        # Tier 2: stale home airport selected cleanly when queue is empty
        nxt, tier = warmer.pick_next_target()
        assert nxt in warmer.home_airports
        assert tier == "home_region"

        # Circuit breaker open -> warmer skips without calling AirNav
        guard.record_upstream_result("local_fuel", "KSQL", 429, False, retry_after=120)
        res_circ = warmer.run_once(force=True)
        assert res_circ["ran"] is False
        assert res_circ["reason"] == "circuit_open"
        assert len(calls) == 1

        # Reset circuit, fill hourly outbound budget >= 70% (7 of 10) -> warmer skips for headroom
        guard.record_upstream_result("local_fuel", "KSQL", 200, True)
        for i in range(7):
            guard.record_upstream_result("airport", f"K{i:03d}", 200, True)
        res_budget = warmer.run_once(force=True)
        assert res_budget["ran"] is False
        assert res_budget["reason"] == "budget_headroom"

        # Verify /api/airnav/health exposes warmer & pilot_reports to admins
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "warmer-admin-secret")
        with app.app_context():
            health = client.get(
                "/api/airnav/health",
                headers={"X-Auth-Proxy-Secret": "warmer-admin-secret", "X-Auth-User-Role": "admin"},
            ).get_json()
            assert "warmer" in health
            assert "pilot_reports" in health
            assert health["warmer"]["grid_hubs_count"] > 50

    def test_frontend_contains_local_route_and_pilot_report_ui(self, app, client):
        """Verify template, JS, and CSS expose global min-runway selector, route planner controls, and pilot report form."""
        with app.app_context():
            html = client.get("/").data.decode("utf-8")
            assert 'id="min-runway-select"' in html
            assert 'id="route-dest-mode"' in html
            assert 'id="route-headwind-kts"' in html
            assert 'id="btn-plan-route"' in html

            js = client.get("/static/js/app.js").data.decode("utf-8")
            assert "btn-toggle-report-price" in js
            assert "pilot-report-form" in js
            assert "/report-price" in js
            assert "pilot-reported-badge" in js
            assert "route-alt-chip" in js
            assert "min-runway-select" in js
            assert "/api/route/plan" in js

            css = client.get("/static/css/style.css").data.decode("utf-8")
            assert ".pilot-reported-badge" in css
            assert ".pilot-report-panel" in css
            assert ".route-alt" in css

    def test_sqlite_migration_and_single_db_storage(self, tmp_path):
        """Legacy .airnav_cache JSONs migrate cleanly into unified aerofuel.db without creating JSONs."""
        import time
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.db import migrate_legacy_files_to_db
        from aerofuel.pilot_reports import PilotReportStore

        data_dir = tmp_path / "data"
        legacy_cache = data_dir / ".airnav_cache"
        legacy_route = data_dir / ".airnav_route_cache"
        legacy_cache.mkdir(parents=True)
        legacy_route.mkdir(parents=True)

        (legacy_cache / "KSQL.json").write_text(
            json.dumps({
                "_cached_at": time.time(),
                "icao": "KSQL",
                "data": {
                    "icao": "KSQL",
                    "faa": "SQL",
                    "best_price": 6.45,
                    "primary_fuel": "100LL",
                    "fbos": [{"name": "Test FBO", "fuels": {"100LL_SS": {"price": 6.45, "type": "100LL", "service": "Self-Serve"}}}],
                },
            }),
            encoding="utf-8",
        )
        (legacy_route / "plan_KSQL_KDEN_400.json").write_text(
            json.dumps({"_cached_at": time.time(), "data": [{"idx": 0, "url": "https://www.airnav.com/cgi-bin/fuelplan?r=0", "route": "KSQL KDEN", "distance": "900 nm", "longest_leg": "900 nm", "savings": 0.0}]}),
            encoding="utf-8",
        )

        db_path = str(data_dir / "aerofuel.db")
        summary = migrate_legacy_files_to_db(db_path, str(data_dir))
        assert summary["skipped"] is False
        assert summary["airports_migrated"] == 1
        assert summary["routes_migrated"] == 1

        client = AirNavClient(db_path=db_path)
        assert client.count_cached_airports() == 1
        loaded = client.load_all_cached_airports()
        assert loaded["KSQL"]["best_price"] == 6.45
        assert loaded["SQL"]["best_price"] == 6.45

        # Saving another airport stores strictly in SQLite without creating new JSON files
        client.save_to_cache("KPAO", {"icao": "KPAO", "faa": "PAO", "best_price": 6.95, "fbos": []})
        assert client.count_cached_airports() == 2
        assert not (legacy_cache / "KPAO.json").exists()

        store = PilotReportStore(db_path)
        rep = store.submit_report("KPAO", "100LL", "Self-Serve", 6.80, ip="198.51.100.77")
        assert rep["price"] == 6.80
        assert rep["status"] == "quarantined"
        assert len(store.get_active_reports_for_icao("KPAO")) == 0
        store.corroborate_report(rep["id"], confirmer_user_id=2, confirmer_email="p2@flyer.org", ip="198.51.100.78")
        assert len(store.get_active_reports_for_icao("KPAO")) == 1

    def test_100ll_prioritized_over_cheaper_ul(self):
        """100LL is prioritized ahead of cheaper unleaded fuel in default All Avgas mode."""
        from aerofuel.core import compute_best_piston_price
        from aerofuel.pilot_reports import merge_pilot_reports_into_airport
        from aerofuel.local_router import _best_matching_fuel_price, compute_local_route

        kwvi = {
            "icao": "KWVI",
            "faa": "WVI",
            "lat": 36.9357,
            "lon": -121.7897,
            "runway_length_ft": 4501,
            "fbos": [
                {
                    "name": "Watsonville Municipal",
                    "fuels": {
                        "100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.75, "label": "100LL Avgas (Self-Serve)"},
                        "100UL_FS": {"type": "100UL", "service": "Full-Serve", "price": 5.50, "label": "100UL Unleaded (Full-Serve)"},
                    },
                }
            ],
        }
        krhv = {
            "icao": "KRHV",
            "faa": "RHV",
            "lat": 37.3329,
            "lon": -121.8197,
            "runway_length_ft": 3101,
            "fbos": [
                {
                    "name": "Reid-Hillview",
                    "fuels": {
                        "100UL_FS": {"type": "100UL", "service": "Full-Serve", "price": 6.99, "label": "100UL Unleaded (Full-Serve)"},
                        "94UL_SS": {"type": "94UL", "service": "Self-Serve", "price": 8.30, "label": "94UL Unleaded (Self-Serve)"},
                    },
                }
            ],
        }

        # 1. Airport best_price & pilot report merging choose 100LL over cheaper 100UL, falling back to UL
        assert compute_best_piston_price(kwvi["fbos"]) == 6.75
        assert compute_best_piston_price(krhv["fbos"]) == 6.99
        merged_kwvi = merge_pilot_reports_into_airport(kwvi, [])
        assert merged_kwvi["best_price"] == 6.75
        merged_krhv = merge_pilot_reports_into_airport(krhv, [])
        assert merged_krhv["best_price"] == 6.99

        # 2. Local router price matching chooses 100LL in 'all' mode, 100UL when explicitly filtered
        p_all, lbl_all, _ = _best_matching_fuel_price(kwvi, fuel_type="all")
        assert p_all == 6.75
        assert "100LL" in lbl_all

        p_ul, lbl_ul, _ = _best_matching_fuel_price(kwvi, fuel_type="100UL")
        assert p_ul == 5.50
        assert "100UL" in lbl_ul

        p_fb, lbl_fb, _ = _best_matching_fuel_price(krhv, fuel_type="all")
        assert p_fb == 6.99
        assert "100UL" in lbl_fb

        # 3. Local router prefers a 100LL stop over a cheaper 100UL-only stop unless fuel_type='100UL'
        origin_apt = {"icao": "KORG", "faa": "ORG", "lat": 37.0, "lon": -122.0, "runway_length_ft": 4000, "fbos": []}
        dest_apt = {"icao": "KDST", "faa": "DST", "lat": 37.0, "lon": -116.0, "runway_length_ft": 4000, "fbos": []}
        catalog = [
            origin_apt,
            {
                "icao": "KULL",
                "faa": "ULL",
                "lat": 37.0,
                "lon": -119.0,
                "runway_length_ft": 4000,
                "fbos": [{"name": "UL Stop", "fuels": {"100UL_SS": {"type": "100UL", "service": "Self-Serve", "price": 5.25, "label": "100UL Unleaded (Self-Serve)"}}}],
            },
            {
                "icao": "KAVG",
                "faa": "AVG",
                "lat": 37.05,
                "lon": -118.95,
                "runway_length_ft": 4000,
                "fbos": [{"name": "100LL Stop", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.50, "label": "100LL Avgas (Self-Serve)"}}}],
            },
            dest_apt,
        ]

        res_all = compute_local_route(origin_apt, dest_apt, catalog, range_nm=220, fuel_type="all")
        assert res_all["success"] is True
        assert "KAVG" in res_all["routes"][0]["route"]
        assert "KULL" not in res_all["routes"][0]["route"]

        res_ul = compute_local_route(origin_apt, dest_apt, catalog, range_nm=220, fuel_type="100UL")
        assert res_ul["success"] is True
        assert "KULL" in res_ul["routes"][0]["route"]

    def test_price_intelligence_history_and_confirmations(self, app, client, tmp_path, monkeypatch):
        """Price history seeding/trends and 1-click pilot confirmations work cleanly end-to-end."""
        import time
        from aerofuel import core
        from aerofuel.price_intelligence import PriceIntelligenceStore

        test_airnav, _guard, _store, _warmer = self._setup_isolated_env(
            tmp_path, monkeypatch, min_request_delay=0.0
        )
        intel = core.price_intel
        assert isinstance(intel, PriceIntelligenceStore)

        now = time.time()
        # 1. Saving cache entries logs baseline snapshot, and seed_history_from_cache backfills safely
        test_airnav.save_to_cache(
            "KSQL",
            {
                "icao": "KSQL",
                "faa": "SQL",
                "best_price": 7.10,
                "primary_fuel": "100LL",
                "last_updated": time.strftime("%Y-%m-%d", time.gmtime(now - 20 * 86400)),
                "fbos": [
                    {
                        "name": "SC Avgas",
                        "fuels": {
                            "100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.10},
                            "100UL_FS": {"type": "100UL", "service": "Full-Serve", "price": 5.50},
                            "JET_A": {"type": "Jet-A", "service": "Full-Serve", "price": 6.25},
                        },
                    }
                ],
            },
        )
        # Backdate first snapshot and add multi-day trend points (falling price)
        intel.record_point("KSQL", "100LL", "Self-Serve", 7.40, source="airnav", recorded_at=now - 15 * 86400)
        intel.record_point("KSQL", "100LL", "Self-Serve", 7.20, source="airnav", recorded_at=now - 5 * 86400)
        intel.record_point("KSQL", "100LL", "Self-Serve", 6.80, source="pilot", recorded_at=now - 1 * 86400)

        # Duplicate point on same day+source updates cleanly instead of creating duplicates
        intel.record_point("KSQL", "100LL", "Self-Serve", 6.75, source="pilot", recorded_at=now - 1 * 86400)

        hist = intel.get_airport_history("KSQL", fuel_type="all", days=90)
        assert hist["fuel_type"] == "100LL"
        assert hist["current_price"] == 6.75
        assert hist["trend"] == "down"
        assert hist["delta_vs_30d"] < 0
        assert hist["sample_count"] >= 3
        assert hist["available_fuels"] == ["100LL", "100UL", "Jet-A"]
        assert hist["series"]["100UL"]["current_price"] == 5.50
        assert hist["series"]["Jet-A"]["current_price"] == 6.25

        # Non-100LL airport falls back to 100UL cleanly in 'all' history mode
        intel.record_point("KRHV", "100UL", "Full-Serve", 6.99, source="airnav", recorded_at=now - 2 * 86400)
        rhv_hist = intel.get_airport_history("KRHV", fuel_type="all", days=90)
        assert rhv_hist["fuel_type"] == "100UL"
        assert rhv_hist["current_price"] == 6.99

        with app.app_context():
            # 2. History HTTP endpoint (200 for known airport, 404 for unknown)
            r_hist = client.get("/api/airports/KSQL/history?days=90&fuel_type=all")
            assert r_hist.status_code == 200
            d_hist = r_hist.get_json()
            assert d_hist["status"] == "ok"
            assert d_hist["icao"] == "KSQL"
            assert d_hist["available_fuels"] == ["100LL", "100UL", "Jet-A"]
            assert d_hist["series"]["Jet-A"]["current_price"] == 6.25
            assert len(d_hist["points"]) >= 3
            assert client.get("/api/airports/ZZZZ/history").status_code == 404

            # 3. 1-Click Confirm Price endpoint validates against active published quote (7.10)
            r_mismatch = client.post(
                "/api/airports/KSQL/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.75},
                headers={"CF-Connecting-IP": "198.51.100.54"},
            )
            assert r_mismatch.status_code == 400

            r_conf = client.post(
                "/api/airports/KSQL/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 7.10},
                headers={"CF-Connecting-IP": "198.51.100.55"},
            )
            assert r_conf.status_code == 201
            d_conf = r_conf.get_json()
            assert d_conf["status"] == "ok"
            assert d_conf["confirmation"]["confirm_count"] == 1
            assert d_conf["airport"]["confirm_count"] == 1
            assert d_conf["airport"]["last_confirmed_at"] is not None

            # Subsequent confirmation from another pilot increments count
            r_conf2 = client.post(
                "/api/airports/KSQL/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 7.10},
                headers={"CF-Connecting-IP": "198.51.100.56"},
            )
            assert r_conf2.status_code == 201
            assert r_conf2.get_json()["confirmation"]["confirm_count"] == 2

            # Duplicate confirmation from same IP within 24h returns 429 with Retry-After
            r_dup = client.post(
                "/api/airports/KSQL/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 7.10},
                headers={"CF-Connecting-IP": "198.51.100.55"},
            )
            assert r_dup.status_code == 429
            assert int(r_dup.headers.get("Retry-After", "0")) >= 60

            # Honeypot and unknown airport validation
            assert client.post("/api/airports/KSQL/confirm-price", json={"price": 7.10, "website": "http://bot.example"}).status_code == 400
            assert client.post("/api/airports/ZZZZ/confirm-price", json={"price": 7.10}).status_code == 404

            # GET /api/airport/KSQL surfaces confirmation fields
            apt_json = client.get("/api/airport/KSQL").get_json()["airport"]
            assert apt_json["confirm_count"] == 2
            assert apt_json["last_confirmed_at"] is not None

            # GET /api/airnav/health reports price_intelligence telemetry to admins
            monkeypatch.setenv("PORTAL_PROXY_SECRET", "intel-admin-secret")
            health_json = client.get(
                "/api/airnav/health",
                headers={"X-Auth-Proxy-Secret": "intel-admin-secret", "X-Auth-User-Role": "admin"},
            ).get_json()
            assert "price_intelligence" in health_json
            assert health_json["price_intelligence"]["active_confirmations"] == 2
            assert health_json["price_intelligence"]["history_points"] >= 4

    def test_catalog_data_quality_and_surface_normalization(self):
        """Catalog excludes bad VHF freqs, false towers, helipads, and fabricated defaults."""
        from aerofuel.build_airport_database import normalize_surface
        from aerofuel.fetch_fuel_data import build_dataset

        # Surface normalization covers common DAFIF/OurAirports abbreviations cleanly
        assert normalize_surface("Con") == "Concrete"
        assert normalize_surface("Grs") == "Grass"
        assert normalize_surface("Gre") == "Grass"
        assert normalize_surface("Pem") == "Paved"
        assert normalize_surface("Wat") == "Water"
        assert normalize_surface("Gravel-G") == "Gravel"
        assert normalize_surface("CONC-ASPH") == "Concrete/Asphalt"

        dataset = build_dataset()
        by_icao = {a["icao"]: a for a in dataset}

        # Non-towered medium airports remain Non-Towered under FAA NASR, while KMER (Castle) is ATCT Towered!
        for code in ("KMCC", "KMCE", "KABR", "KACV"):
            assert by_icao[code]["tower"] is False
        assert by_icao["KMER"]["tower"] is True
        assert by_icao["KMER"]["tower_freq"] == 118.175
        assert by_icao["KMER"]["ground_freq"] == 133.575
        assert by_icao["KMER"]["weather_freq"] == 124.475

        # Towered airports report tower=True and authoritative FAA VHF frequencies
        assert by_icao["KSQL"]["tower"] is True
        assert by_icao["KSQL"]["tower_freq"] == 119.0
        assert by_icao["KSQL"]["ground_freq"] == 118.025
        assert by_icao["KSJC"]["tower"] is True

        # Facility classification tags military and seaplane bases
        assert by_icao["KSUU"]["facility_type"] == "military"
        assert by_icao["KSUU"]["tower"] is True
        assert by_icao["13Z"]["facility_type"] == "seaplane"
        assert by_icao["13Z"]["elevation_ft"] == 0
        assert by_icao["13Z"]["ctaf_freq"] == 122.9
        assert by_icao["KSQL"]["facility_type"] == "public"

        # No frequencies outside 108.0-137.0 MHz anywhere in catalog or summary fields
        freq_fields = (
            "tower_freq", "ctaf_freq", "unicom_freq", "weather_freq",
            "approach_freq", "departure_freq", "ground_freq", "clearance_freq",
        )
        for apt in dataset:
            for f in apt["frequencies"]:
                assert 108.0 <= f["frequency_mhz"] <= 137.0
            for fld in freq_fields:
                if apt.get(fld) is not None:
                    assert 108.0 <= apt[fld] <= 137.0

        # San Carlos, San Jose, Palo Alto must not carry truncated 33.82 NORCAL APP freq
        assert by_icao["KSQL"]["approach_freq"] != 33.82
        assert by_icao["KSJC"]["approach_freq"] != 33.82
        assert by_icao["KPAO"]["approach_freq"] != 33.82

        # Columbia (O22) & Islesboro (57B) exclude helipads / 40ft exit pads
        o22_rwys = {r["id"] for r in by_icao["O22"]["runways"]}
        assert "H1/H1" not in o22_rwys
        assert "H2/H2" not in o22_rwys
        assert all(r["length"] == 0 or r["length"] >= 300 for r in by_icao["57B"]["runways"])

        # FAA NASR fills missing OurAirports runways (e.g. 1BT has real 14/32), and no fake 09/27 fallback exists
        assert by_icao["1BT"]["runways"][0]["id"] == "14/32"
        assert all(
            a["runways"] != [{"id": "09/27", "length": 3500, "surface": "Paved"}]
            for a in dataset
        )

    def test_airnav_parser_rejects_bogus_prices_and_empty_fbos(self, tmp_path):
        """Parser must not treat '24-hour' or 'SAF 1' as fuel prices or keep empty heading FBOs."""
        from aerofuel.airnav_client import AirNavClient, parse_price_val

        assert parse_price_val("$6.25") == 6.25
        assert parse_price_val("$16.50") == 16.50
        assert parse_price_val("$1.00") is None
        assert parse_price_val("$24.00") is None
        assert parse_price_val("$32.00") is None

        client = AirNavClient(db_path=str(tmp_path / "parser_test.db"))
        bogus_html = """
        <html><head><title>AirNav: KXYZ - Test Field</title></head><body>
        <h3>FBO, Fuel Providers, and Aircraft Ground Support</h3>
        <a href="/airport/KXYZ/flight_club">Non-Fuel Flight Club</a>
        <p>100LL Self-Serve available 24 hours with credit card. SAF 1 blend info.</p>
        <table>
          <tr><th>Fuel</th><th>Self Serve</th></tr>
          <tr><td>100LL</td><td>$6.49</td></tr>
        </table>
        </body></html>
        """
        parsed = client.parse_airport_fuel(bogus_html, icao="KXYZ")
        assert len(parsed["fbos"]) == 1
        assert parsed["best_price"] == 6.49
        assert "100LL_SS" in parsed["fbos"][0]["fuels"]
        assert "SAF" not in parsed["fbos"][0]["fuels"]
        assert parsed["fbos"][0]["name"] != "FBO, Fuel Providers, and Aircraft Ground Support"

    def test_sqlite_sanitizer_cleans_corrupt_cache_and_history(self, tmp_path):
        """sanitize_cached_fuel_data cleans bogus prices, empty FBOs, bad dates, and history."""
        import time
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.db import connect_db, sanitize_cached_fuel_data

        db_path = str(tmp_path / "sanitize_test.db")
        client = AirNavClient(db_path=db_path)

        # 1. Airport with ONLY bogus $24.00 price should be removed so it re-fetches cleanly
        client.save_to_cache(
            "18V",
            {
                "icao": "18V",
                "faa": "18V",
                "best_price": 24.0,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
                "fbos": [
                    {
                        "name": "Airport Fuel Facility",
                        "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 24.0}},
                    }
                ],
            },
        )

        # 2. Airport with good 100LL + bogus $1.00 SAF + empty flight school + bad quote_date '18/36'
        client.save_to_cache(
            "KLXT",
            {
                "icao": "KLXT",
                "faa": "LXT",
                "best_price": 6.29,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL", "SAF"],
                "fbos": [
                    {
                        "name": "Summit Aero",
                        "quote_date": "18/36",
                        "notes": "Avfuel • Quote: 18/36",
                        "fuels": {
                            "100LL_FS": {"type": "100LL", "service": "Full-Serve", "price": 6.29},
                            "SAF": {"type": "SAF", "service": "Full-Serve", "price": 1.0},
                        },
                    },
                    {"name": "FBO, Fuel Providers, and Aircraft Ground Support", "fuels": {}},
                ],
            },
        )

        # Inject corrupt price_history rows directly
        conn = connect_db(db_path)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO price_history (icao, fuel_type, service_type, price, source, recorded_day, recorded_at) "
                "VALUES ('KLXT', 'SAF', 'Full-Serve', 1.0, 'airnav', '2026-08-23', ?)",
                (time.time(),),
            )
        finally:
            conn.close()

        stats = sanitize_cached_fuel_data(db_path, force=True)
        assert stats["skipped"] is False
        assert stats["rows_deleted"] == 1
        assert stats["rows_updated"] == 1
        assert stats["history_deleted"] >= 1

        # 18V should be deleted from airnav_cache
        assert client.get_cache_entry("18V") is None

        # KLXT retains valid FBO/100LL, drops $1.00 SAF, drops empty FBO, clears quote_date '18/36'
        lxt = client.get_cache_entry("KLXT")["data"]
        assert len(lxt["fbos"]) == 1
        assert lxt["fbos"][0]["name"] == "Summit Aero"
        assert lxt["fbos"][0]["quote_date"] is None
        assert "100LL_FS" in lxt["fbos"][0]["fuels"]
        assert "SAF" not in lxt["fbos"][0]["fuels"]
        assert lxt["best_price"] == 6.29
        assert lxt["fuels_available"] == ["100LL"]

        # Second run is a clean idempotent skip
        stats2 = sanitize_cached_fuel_data(db_path)
        assert stats2["skipped"] is True

    def test_frontend_anchored_radar_recenter_on_airport_select(self, app, client):
        """Airport clicks inspect without teleporting Scan Ring; explicit snap-to-Home recenters; facility badges present."""
        js_path = os.path.join(PROJECT_ROOT, "static", "js", "app.js")
        with open(js_path, "r", encoding="utf-8") as f:
            js_src = f.read()
        assert "function inspectAirport(" in js_src
        assert "btn-snap-origin" in js_src
        assert "facility-badge is-military" in js_src
        assert "facility-badge is-seaplane" in js_src

    def test_faa_nasr_synthetic_overlay_parsing(self, tmp_path):
        """FAA NASR parser extracts ATCT tower, elevation, seaplane/military type, and civil VHF only."""
        from aerofuel.faa_nasr import load_faa_nasr_overlay

        nasr_dir = tmp_path / "faa_nasr"
        nasr_dir.mkdir(parents=True)

        (nasr_dir / ".nasr_meta.json").write_text(
            json.dumps({"effective_date": "2026-11-26"}), encoding="utf-8"
        )
        (nasr_dir / "APT_BASE.csv").write_text(
            "SITE_NO,SITE_TYPE_CODE,STATE_CODE,ARPT_ID,ICAO_ID,ARPT_STATUS,TWR_TYPE_CODE,OWNERSHIP_TYPE_CODE,ELEV,EFF_DATE\n"
            "01886.3,A,CA,MER,KMER,O,ATCT,PU,190.4,2026/11/26\n"
            "50455.6,C,AK,13Z,,O,NON-ATCT,PU,0,2026/11/26\n"
            "99999.1,H,CA,99H,,O,NON-ATCT,PR,50,2026/11/26\n",
            encoding="utf-8",
        )
        (nasr_dir / "APT_RWY.csv").write_text(
            "SITE_NO,SITE_TYPE_CODE,ARPT_ID,RWY_ID,RWY_LEN,RWY_WIDTH,SURFACE_TYPE_CODE,RWY_LGT_CODE\n"
            "01886.3,A,MER,13/31,11802,150,ASPH-CONC,HIGH\n"
            "01886.3,A,MER,H1,60,60,CONC,NONE\n"
            "50455.6,C,13Z,E/W,10000,2000,WAT,NONE\n",
            encoding="utf-8",
        )
        (nasr_dir / "FRQ.csv").write_text(
            "FACILITY,FAC_NAME,FACILITY_TYPE,SERVICED_FACILITY,SERVICED_FAC_NAME,TOWER_OR_COMM_CALL,PRIMARY_APPROACH_RADIO_CALL,FREQ,SECTORIZATION,FREQ_USE\n"
            "MER,CASTLE,ATCT,MER,CASTLE,CASTLE,,118.175,,LCL/P\n"
            "MER,CASTLE,ATCT,MER,CASTLE,CASTLE,,235.775,,LCL/P\n"
            "MER,CASTLE,ATCT,MER,CASTLE,CASTLE,,133.575,,GND/P\n"
            "13Z,LORING,NON-ATCT,13Z,LORING,LORING,,122.9,,CTAF\n",
            encoding="utf-8",
        )

        ov = load_faa_nasr_overlay(str(tmp_path))
        assert ov is not None
        assert ov["effective_date"] == "2026-11-26"
        assert ov["by_ident"]["KMER"]["tower"] is True
        assert ov["by_ident"]["KMER"]["elevation_ft"] == 190
        assert ov["by_ident"]["13Z"]["facility_type"] == "seaplane"
        assert "99H" not in ov["by_ident"]  # Heliport excluded
        assert len(ov["runways_by_site"]["01886.3"]) == 1  # H1 excluded
        assert ov["runways_by_site"]["01886.3"][0]["surface"] == "Asphalt/Concrete"
        assert ov["runways_by_site"]["50455.6"][0]["surface"] == "Water"
        mer_freqs = [f["frequency_mhz"] for f in ov["freqs_by_ident"]["KMER"]]
        assert mer_freqs == [133.575, 118.175] or set(mer_freqs) == {118.175, 133.575}
        assert 235.775 not in mer_freqs  # UHF filtered out

    def test_frontend_stale_quote_visual_indicator(self, app, client):
        """Outdated (>30d) quotes drop tier color coding, render dashed indicators, expose Fresh <=30d filter, and appear in legend."""
        with app.app_context():
            html = client.get("/").data.decode("utf-8")
            assert 'id="legend-count-stale"' in html
            assert "legend-dot-stale" in html
            assert 'data-tier="stale"' in html
            assert 'id="btn-fresh-toggle"' in html
            assert 'id="route-fresh-only"' in html

            css = client.get("/static/css/style.css").data.decode("utf-8")
            assert ".tier-stale" in css
            assert ".radar-airport-card.tier-stale" in css
            assert ".legend-color-dot.legend-dot-stale" in css

            js = client.get("/static/js/app.js").data.decode("utf-8")
            assert "const STALE_QUOTE_DAYS = 30;" in js
            assert "function isAirportQuoteStale(" in js
            assert "isStale" in js

    def test_faa_nasr_complete_public_airport_map(self):
        """All operational FAA public airports & seaplanes are included and closed/private strips are pruned."""
        from aerofuel.fetch_fuel_data import build_dataset, validate_dataset

        dataset = build_dataset()
        assert len(dataset) >= 5100
        assert validate_dataset(dataset) == []

        by_code = {}
        for apt in dataset:
            by_code[apt["icao"]] = apt
            if apt.get("faa"):
                by_code.setdefault(apt["faa"], apt)

        # Previously missing FAA public airports must be present with full specs
        for missing_id in ("O61", "08A", "FA1", "L80"):
            assert missing_id in by_code
            assert by_code[missing_id]["lat"] is not None
            assert by_code[missing_id]["lon"] is not None
            assert by_code[missing_id]["name"]

        assert by_code["O61"]["faa_reports_fuel"] is True
        assert "100LL" in by_code["O61"]["faa_fuel_types"]
        assert len(by_code["O61"]["runways"]) >= 1

        # Closed/private OurAirports artifacts pruned via FAA NASR
        for dropped_id in ("20R", "3A7", "9F1", "CSR", "HWI"):
            assert dropped_id not in by_code

    def test_warmer_no_fuel_flag_and_nearby_fallback(self, tmp_path, monkeypatch):
        """Warmer flags confirmed no-fuel airports, picks nearby alternatives, and clears flags on report."""
        import urllib.request
        from aerofuel import core

        test_airnav, _guard, store, warmer = self._setup_isolated_env(
            tmp_path, monkeypatch, min_request_delay=0.0, global_max_per_hour=50
        )
        warmer.home_airports = ()

        # Synthetic 2-airport spatial cell (<20 miles apart) + mock load_catalog
        synthetic_airports = [
            {
                "icao": "KNOF",
                "faa": "NOF",
                "name": "No Fuel Hub",
                "lat": 37.50,
                "lon": -122.25,
                "facility_type": "public",
                "faa_reports_fuel": True,
                "fbos": [],
                "best_price": None,
            },
            {
                "icao": "KALT",
                "faa": "ALT",
                "name": "Nearby Fuel Airport",
                "lat": 37.65,
                "lon": -122.15,
                "facility_type": "public",
                "faa_reports_fuel": True,
                "fbos": [],
                "best_price": None,
            },
        ]
        monkeypatch.setattr(core, "load_catalog", lambda directory=None, force_reload=False: {"airports": synthetic_airports})
        monkeypatch.setattr(core, "load_private_catalog", lambda directory=None, force_reload=False: {"airports": []})
        monkeypatch.setattr(
            core,
            "find_catalog_airport",
            lambda code, directory=None: next(
                (a for a in synthetic_airports if a["icao"] == code or a["faa"] == code), None
            ),
        )

        # Ensure first pick in cell prefers KALT vs KNOF deterministically -> KALT < KNOF alphabetically,
        # so flag KALT first via negative save_to_cache or make KNOF fail and verify fallback to KALT.
        # Put KALT in negative cache? Even better: name them KAAA (fails) and KBBB (succeeds)!
        synthetic_airports[0]["icao"] = "KAAA"
        synthetic_airports[0]["faa"] = "AAA"
        synthetic_airports[1]["icao"] = "KBBB"
        synthetic_airports[1]["faa"] = "BBB"

        first_target, first_tier = warmer.pick_next_target()
        assert first_tier == "nationwide_grid"
        assert first_target == "KAAA"

        # AirNav returns NO fuel for KAAA (empty local table -> single 404/no fuel)
        def fake_urlopen_nofuel(req, *a, **kw):
            return _FakeResponse(b"<html><body>No fuel data available at this airport</body></html>")

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_nofuel)
        res1 = warmer.run_once(force=True)
        assert res1["ran"] is True
        assert res1["target_icao"] == "KAAA"

        # KAAA must now be persistently flagged no-fuel
        assert "KAAA" in warmer.get_flagged_no_fuel_icaos()
        assert warmer.get_status()["flagged_no_fuel_count"] >= 1

        # Enqueueing KAAA on demand queue is automatically skipped/pruned while flagged
        warmer.enqueue_demand("KAAA")
        next_target, next_tier = warmer.pick_next_target()
        assert next_tier == "nationwide_grid"
        assert next_target == "KBBB"  # Automatically falls back to nearby unflagged KBBB in cell!

        # Mock KBBB returning fuel -> clears/stays clear and marks cell fresh
        def fake_urlopen_fuel(req, *a, **kw):
            return _FakeResponse(
                b"<html><body><h2>Fuel prices within 45 miles of KBBB</h2>"
                b"<table><tr><th>Airport</th><th>Brand</th><th>100LL</th></tr>"
                b"<tr><td><a href='/airport/KBBB'>KBBB</a> Nearby, CA</td><td></td><td></td></tr>"
                b"<tr><td><a href='/airport/KBBB/fbo'>Valley Fuel</a></td><td>Avfuel</td><td>SS $6.15</td></tr>"
                b"</table></body></html>"
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen_fuel)
        res2 = warmer.run_once(force=True)
        assert res2["ran"] is True
        assert res2["target_icao"] == "KBBB"
        assert "KBBB" not in warmer.get_flagged_no_fuel_icaos()

        # Cell is now fresh via KBBB -> all_fresh
        done_target, done_tier = warmer.pick_next_target()
        assert done_target is None
        assert done_tier == "all_fresh"

        # Submitting a single unconfirmed Pilot Price Report keeps KAAA flagged no-fuel until confirmed by a 2nd pilot
        rep = store.submit_report("KAAA", "100LL", "Self-Serve", 6.45, ip="198.51.100.88")
        assert rep["status"] == "quarantined"
        assert "KAAA" in warmer.get_flagged_no_fuel_icaos()
        store.corroborate_report(rep["id"], confirmer_user_id=2, confirmer_email="p2@flyer.org", ip="198.51.100.89")
        assert "KAAA" not in warmer.get_flagged_no_fuel_icaos()

    def test_unsearched_airport_audit_and_retirement(self, tmp_path, monkeypatch):
        """Warmer steadily audits unsearched airports (FAA-fuel first, then no-fuel) and permanently retires no-fuel fields."""
        import urllib.request
        from aerofuel import core
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.cache_warmer import AirNavCacheWarmer

        db_path = str(tmp_path / "audit_warmer.db")
        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        client_an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
        warmer = AirNavCacheWarmer(
            airnav_client=client_an,
            data_dir=str(tmp_path),
            enabled=True,
            interval_seconds=600,
            stale_threshold_seconds=3600,
            home_airports=(),
            unsearched_every_n=2,
        )

        # Three airports in the SAME 55-mi spatial cell:
        #   KHUB  -> already has fresh fuel in airnav_cache (so the spatial cell is fresh!)
        #   KFAA  -> unsearched, FAA reports fuel (priority 0)
        #   KNFL  -> unsearched, FAA reports NO fuel (priority 1)
        synthetic_airports = [
            {"icao": "KHUB", "faa": "HUB", "lat": 37.50, "lon": -122.25, "faa_reports_fuel": True, "fbos": [{"name": "Hub FBO"}], "best_price": 6.20},
            {"icao": "KFAA", "faa": "FAA", "lat": 37.52, "lon": -122.20, "faa_reports_fuel": True, "fbos": [], "best_price": None},
            {"icao": "KNFL", "faa": "NFL", "lat": 37.54, "lon": -122.15, "faa_reports_fuel": False, "fbos": [], "best_price": None},
        ]
        client_an.save_to_cache("KHUB", {
            "icao": "KHUB", "faa": "HUB", "best_price": 6.20,
            "fbos": [{"name": "Hub FBO", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.20}}}],
        })

        monkeypatch.setattr(core, "load_catalog", lambda directory=None, force_reload=False: {"airports": synthetic_airports})
        monkeypatch.setattr(core, "load_private_catalog", lambda directory=None, force_reload=False: {"airports": []})
        monkeypatch.setattr(
            core,
            "find_catalog_airport",
            lambda code, directory=None: next(
                (a for a in synthetic_airports if a["icao"] == code or a["faa"] == code), None
            ),
        )

        def fake_update_stored(records, directory=None):
            updated = []
            for rec in records:
                ident = (rec.get("icao") or "").upper()
                for a in synthetic_airports:
                    if a["icao"] == ident:
                        if rec.get("fbos"):
                            a["fbos"] = rec["fbos"]
                            a["best_price"] = rec.get("best_price")
                            a["no_fuel_reported"] = False
                        elif rec.get("no_fuel_reported"):
                            a["no_fuel_reported"] = True
                        updated.append(ident)
            return updated

        monkeypatch.setattr(core, "update_stored_fuel_data", fake_update_stored)

        class _FakeResp:
            def __init__(self, body: bytes, url: str = "https://www.airnav.com/fuel/local.html"):
                self._body = body
                self._pos = 0
                self._url = url
                self.headers = {}
            def read(self, n: int = -1):
                if n is None or n < 0:
                    chunk = self._body[self._pos:]
                    self._pos = len(self._body)
                    return chunk
                chunk = self._body[self._pos:self._pos + n]
                self._pos += len(chunk)
                return chunk
            def geturl(self):
                return self._url
            def close(self):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        # Initially only KFAA (FAA-fuel) is queued as unsearched; KNFL (FAA no-fuel) is pre-emptively skipped
        st0 = warmer.get_status()
        assert st0["unsearched_remaining"] == 1
        assert st0["unsearched_faa_fuel"] == 1
        assert st0["unsearched_faa_no_fuel"] == 0
        assert st0["faa_no_fuel_preempted"] == 1

        # Step 1: Must pick KFAA (FAA-fuel bucket)
        t1, tier1 = warmer.pick_next_target()
        assert (t1, tier1) == ("KFAA", "unsearched_audit")

        def fake_open_kfaa(req, *a, **kw):
            return _FakeResp(
                b"<html><body><h2>Fuel prices within 45 miles of KFAA</h2>"
                b"<table><tr><th>Airport</th><th>Brand</th><th>100LL</th></tr>"
                b"<tr><td><a href='/airport/KFAA'>KFAA</a> Nearby, CA</td><td></td><td></td></tr>"
                b"<tr><td><a href='/airport/KFAA/fbo'>Sky Fuel</a></td><td>Phillips 66</td><td>SS $5.95</td></tr>"
                b"</table></body></html>"
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_open_kfaa)
        res1 = warmer.run_once(force=True)
        assert res1["ran"] is True
        assert res1["tier"] == "unsearched_audit"
        assert res1["target_icao"] == "KFAA"
        assert res1["target_has_fuel"] is True
        assert "KFAA" not in warmer.get_flagged_no_fuel_icaos()

        # Step 2: KNFL (FAA no-fuel) is pre-emptively skipped -> 0 unsearched remain -> all_fresh
        t2, tier2 = warmer.pick_next_target()
        assert (t2, tier2) == (None, "all_fresh")
        st_end = warmer.get_status()
        assert st_end["unsearched_remaining"] == 0
        assert st_end["unsearched_checked_total"] == 1
        assert st_end["faa_no_fuel_preempted"] == 1
        assert st_end["unsearched_found_fuel_total"] == 1
        assert st_end["unsearched_confirmed_no_fuel_total"] == 0
        assert st_end["flagged_no_fuel_count"] == 0

    def test_faa_nasr_periodic_refresh_and_admin_sync(self, app, client, tmp_path, monkeypatch):
        """FAA NASR auto-refresh checks periodically, avoids redundant downloads when current, and reloads on new cycle."""
        import io
        import time
        import zipfile
        from aerofuel import core, faa_nasr

        nasr_dir = tmp_path / "faa_nasr"
        nasr_dir.mkdir(parents=True)
        for fn in ("APT_BASE.csv", "APT_RWY.csv", "FRQ.csv"):
            (nasr_dir / fn).write_text("HEADER\n", encoding="utf-8")
        (nasr_dir / ".nasr_meta.json").write_text(
            json.dumps({
                "effective_date": "2026-11-26",
                "synced_at_human": "Nov 26, 2026 08:00 AM UTC",
                "last_checked_at": time.time(),
            }),
            encoding="utf-8",
        )

        # 1. Recent check within interval skips network call
        res_skip = faa_nasr.refresh_faa_nasr_if_due(str(tmp_path), check_interval_seconds=86400)
        assert res_skip["checked"] is False
        assert res_skip["reason"] == "check_interval_not_elapsed"

        # 2. Expired check with SAME cycle updates last_checked_at without downloading ZIPs
        (nasr_dir / ".nasr_meta.json").write_text(
            json.dumps({
                "effective_date": "2026-11-26",
                "synced_at_human": "Nov 26, 2026 08:00 AM UTC",
                "last_checked_at": time.time() - 90000,
            }),
            encoding="utf-8",
        )
        sync_calls = []
        monkeypatch.setattr(
            faa_nasr,
            "discover_active_nasr_cycle",
            lambda today=None: ("2026-11-26", {"APT": "https://example.test/apt.zip", "FRQ": "https://example.test/frq.zip"}),
        )
        monkeypatch.setattr(
            faa_nasr,
            "sync_faa_nasr_data",
            lambda data_dir=None: sync_calls.append(data_dir) or {"effective_date": "2026-12-24"},
        )
        res_curr = faa_nasr.refresh_faa_nasr_if_due(str(tmp_path), check_interval_seconds=86400)
        assert res_curr["checked"] is True
        assert res_curr["updated"] is False
        assert res_curr["reason"] == "already_current"
        assert len(sync_calls) == 0

        # 3. Newer cycle discovered -> triggers sync + warmer catalog reload
        _test_airnav, _guard, _store, warmer = self._setup_isolated_env(
            tmp_path, monkeypatch, min_request_delay=0.0
        )
        warmer.data_dir = str(tmp_path)
        warmer.faa_nasr_check_interval_seconds = 60

        def make_zip_bytes(files):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                for name, body in files.items():
                    zf.writestr(name, body)
            return buf.getvalue()

        # Test warmer.maybe_refresh_faa_nasr updating catalog when cycle advances
        monkeypatch.setattr(
            "aerofuel.cache_warmer.refresh_faa_nasr_if_due",
            lambda data_dir=None, check_interval_seconds=None, force=False: {
                "checked": True,
                "updated": True,
                "previous_cycle": "2026-11-26",
                "effective_date": "2026-12-24",
                "synced_at_human": "Dec 24, 2026 08:00 AM UTC",
            },
        )
        reload_calls = []
        monkeypatch.setattr(core, "load_catalog", lambda directory=None, force_reload=False: reload_calls.append(("catalog", force_reload)) or {"airports": []})
        monkeypatch.setattr(core, "get_summary_catalog_bytes", lambda directory=None, force_reload=False: reload_calls.append(("summary", force_reload)) or b"{}")

        res_upd = warmer.maybe_refresh_faa_nasr(force=False)
        assert res_upd["updated"] is True
        assert res_upd["effective_date"] == "2026-12-24"
        assert ("catalog", True) in reload_calls
        assert ("summary", True) in reload_calls
        assert warmer.get_status()["faa_nasr"]["last_status"] == "updated (2026-12-24)"

        # 4. POST /api/faa-nasr/sync requires admin when secret is configured
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
        with app.app_context():
            assert client.post("/api/faa-nasr/sync").status_code == 403
            r_ok = client.post(
                "/api/faa-nasr/sync",
                headers={"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"},
            )
            assert r_ok.status_code == 200
            assert r_ok.get_json()["effective_date"] == "2026-12-24"

    def test_settings_modal_cleaned_up(self, app, client):
        """Settings modal omits legacy simulation/OurAirports/manual-import cards and shows FAA NASR & fuel feed status."""
        js_path = os.path.join(PROJECT_ROOT, "static", "js", "app.js")
        with open(js_path, "r", encoding="utf-8") as f:
            js_src = f.read()

        for removed_token in (
            "btn-sim-spot",
            "btn-sync-ourairports",
            "btn-sync-airnav",
            "btn-sync-feed",
            "fuel-file-input",
            "Simulate Real-Time Spot Price Update",
        ):
            assert removed_token not in js_src

        assert "FAA 28-Day NASR Directory" in js_src
        assert "Automated Fuel Feed &amp; Pilot Reports" in js_src
        assert "btn-export-csv" in js_src
        assert "btn-export-json" in js_src


class TestPilotEmailAuthenticationAndAudit:
    """Tests for passwordless email-OTP authentication, open confirm-price, audit logging, and Admin Insights."""

    @staticmethod
    def _setup_auth_env(tmp_path, app, monkeypatch, **auth_kwargs):
        from aerofuel import core, routes
        import admin_insights
        from aerofuel.auth import AuthStore

        db_path = str(tmp_path / "aerofuel.db")
        log_path = str(tmp_path / "aerofuel.log")
        auth = AuthStore(db_path, **auth_kwargs)

        monkeypatch.setattr(core, "auth_store", auth)
        monkeypatch.setattr(routes, "auth_store", auth)
        monkeypatch.setattr(admin_insights, "auth_store", auth)
        monkeypatch.setattr(core, "DB_PATH", db_path)
        monkeypatch.setattr(admin_insights, "DB_PATH", db_path)
        app.config["AEROFUEL_LOG_FILE"] = log_path
        app.secret_key = "test-secret-key-aerofuel"
        return auth, db_path, log_path

    def test_email_validation_and_disposable_domain_blocking(self, app, client, tmp_path, monkeypatch):
        """Invalid syntax and disposable/fake email domains are rejected with 400."""
        self._setup_auth_env(tmp_path, app, monkeypatch)

        with app.app_context():
            for bad_email in ("", "not-an-email", "a..b@gmail.com", "foo@mailinator.com", "user@yopmail.com", "test@example.com"):
                res = client.post("/api/auth/request-code", json={"email": bad_email})
                assert res.status_code == 400, f"Expected 400 for {bad_email!r}"

            # Honeypot field rejects bot request
            assert client.post(
                "/api/auth/request-code",
                json={"email": "pilot@realdomain.org", "website": "https://bot.invalid"},
            ).status_code == 400

    def test_otp_verification_lifecycle_lockout_expiry_and_open_confirm(self, app, client, tmp_path, monkeypatch):
        """Full OTP flow, brute-force lockout, expiry, single-use, logout, audit logs, and open confirm-price."""
        import re
        import smtplib
        from aerofuel import core, routes
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "auth-admin-secret")
        auth, db_path, log_path = self._setup_auth_env(
            tmp_path,
            app,
            monkeypatch,
            email_window_limit=10,
            ip_hourly_limit=50,
        )
        an_client = AirNavClient(db_path=db_path)
        an_client.save_to_cache(
            "KSQL",
            {
                "icao": "KSQL",
                "faa": "SQL",
                "best_price": 6.45,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
                "fbos": [{"name": "SC Avgas", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.45}}}],
            },
        )
        store = PilotReportStore(db_path)
        intel = PriceIntelligenceStore(db_path)
        monkeypatch.setattr(core, "airnav", an_client)
        monkeypatch.setattr(routes, "airnav", an_client)
        monkeypatch.setattr(core, "pilot_reports", store)
        monkeypatch.setattr(routes, "pilot_reports", store)
        monkeypatch.setattr(core, "price_intel", intel)
        monkeypatch.setattr(routes, "price_intel", intel)

        # 1. Confirm-price MUST still work for non-logged-in anonymous users
        with app.app_context():
            res_conf = client.post(
                "/api/airports/KSQL/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.45},
                headers={"CF-Connecting-IP": "198.51.100.40"},
            )
            assert res_conf.status_code == 201
            assert res_conf.get_json()["status"] == "ok"

            # 2. SMTP delivery path test (mocked SMTP) + never leak code in JSON
            monkeypatch.setenv("SMTP_USER", "noreply@n890gf.com")
            monkeypatch.setenv("SMTP_PASSWORD", "app-pass")
            sent_messages = []

            class _FakeSMTP:
                def __init__(self, host, port, timeout=10):
                    self.host = host
                    self.port = port

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def starttls(self, context=None):
                    pass

                def login(self, user, pw):
                    pass

                def send_message(self, msg):
                    sent_messages.append(msg)

            monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)

            r_req = client.post(
                "/api/auth/register",
                json={"email": "cfi@bayareaflight.org", "password": "StrongPassword123!"},
                headers={"CF-Connecting-IP": "198.51.100.41"},
            )
            assert r_req.status_code == 200
            req_json = r_req.get_json()
            assert req_json["delivered"] is True
            assert req_json["dev_log_only"] is False
            assert "code" not in req_json
            assert len(sent_messages) == 1
            # Extract 6-digit code from subject
            subj = sent_messages[0]["Subject"]
            code_match = re.search(r"(\d{6})", subj)
            assert code_match is not None
            issued_code = code_match.group(1)

            # Wrong codes decrement remaining attempts and lock after 5 tries
            wrong_code = "000000" if issued_code != "000000" else "999999"
            for attempt in range(4):
                r_bad = client.post(
                    "/api/auth/verify-code",
                    json={"email": "cfi@bayareaflight.org", "code": wrong_code},
                    headers={"CF-Connecting-IP": "198.51.100.41"},
                )
                assert r_bad.status_code == 400
                assert "Incorrect verification code" in r_bad.get_json()["message"]

            r_lock = client.post(
                "/api/auth/verify-code",
                json={"email": "cfi@bayareaflight.org", "code": wrong_code},
                headers={"CF-Connecting-IP": "198.51.100.41"},
            )
            assert r_lock.status_code == 400
            assert "Too many incorrect attempts" in r_lock.get_json()["message"]

            # Even the previously valid code is now locked/invalidated
            assert client.post(
                "/api/auth/verify-code",
                json={"email": "cfi@bayareaflight.org", "code": issued_code},
            ).status_code == 400

            # Expired code is rejected
            exp_issued = auth.register_with_password(
                "expired@bayareaflight.org",
                "StrongPassword123!",
                ip="198.51.100.41",
            )
            conn = auth._connect()
            try:
                conn.execute(
                    "UPDATE email_verification_codes SET expires_at = expires_at - 3600 WHERE email = ?",
                    ("expired@bayareaflight.org",),
                )
                conn.commit()
            finally:
                conn.close()
            r_exp = client.post(
                "/api/auth/verify-code",
                json={"email": "expired@bayareaflight.org", "code": exp_issued["code"]},
            )
            assert r_exp.status_code == 400
            assert "expired" in r_exp.get_json()["message"].lower()

            # Valid verification creates session and allows /report-price
            r_req2 = client.post(
                "/api/auth/request-code",
                json={"email": "cfi@bayareaflight.org"},
                headers={"CF-Connecting-IP": "198.51.100.41"},
            )
            assert r_req2.status_code == 200
            issued_code2 = re.search(r"(\d{6})", sent_messages[-1]["Subject"]).group(1)
            r_ok = client.post(
                "/api/auth/verify-code",
                json={"email": "cfi@bayareaflight.org", "code": issued_code2},
                headers={"CF-Connecting-IP": "198.51.100.41"},
            )
            assert r_ok.status_code == 200
            assert r_ok.get_json()["authenticated"] is True
            assert client.get("/api/auth/me").get_json()["authenticated"] is True

            # Single-use: reusing the same code fails
            assert client.post(
                "/api/auth/verify-code",
                json={"email": "cfi@bayareaflight.org", "code": issued_code2},
            ).status_code == 400

            # Signed-in pilot submits price report -> logged & attributed
            r_rep = client.post(
                "/api/airports/KSQL/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.12, "fbo_name": "Club Pump"},
                headers={"CF-Connecting-IP": "198.51.100.41"},
            )
            assert r_rep.status_code == 201
            assert auth.get_user_by_email("cfi@bayareaflight.org")["report_count"] == 1

            # Admin Insights views expose auth & price logs + verified users table
            admin_hdrs = {"X-Auth-Proxy-Secret": "auth-admin-secret", "X-Auth-User-Role": "admin"}
            views = [v["id"] for v in client.get("/api/admin/views", headers=admin_hdrs).get_json()["views"]]
            assert "auth" in views
            assert "users" in views

            users_tbl = client.get("/api/admin/views/users", headers=admin_hdrs).get_json()
            assert any(r["email"] == "cfi@bayareaflight.org" and r["verified"] == "Yes" and r["reports"] == 1 for r in users_tbl["rows"])

            auth_logs = client.get("/api/admin/views/auth", headers=admin_hdrs).get_json()["lines"]
            assert any("[AUTH]" in line and "LOGIN_VERIFIED" in line for line in auth_logs)
            assert any("[PRICE_UPDATE]" in line and "cfi@bayareaflight.org" in line for line in auth_logs)
            assert any("[PRICE_CONFIRM]" in line for line in auth_logs)

            # Logout clears session & subsequent report-price is blocked (401)
            assert client.post("/api/auth/logout").status_code == 200
            assert client.get("/api/auth/me").get_json()["authenticated"] is False
            r_blocked = client.post(
                "/api/airports/KSQL/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.15},
            )
            assert r_blocked.status_code == 401

    def test_auth_request_rate_limit_and_frontend_ui(self, app, client, tmp_path, monkeypatch):
        """Rate limits per-email verification requests cleanly and exposes Sign In UI controls."""
        self._setup_auth_env(tmp_path, app, monkeypatch, email_window_limit=2, ip_hourly_limit=20)
        monkeypatch.delenv("SMTP_USER", raising=False)
        monkeypatch.delenv("SMTP_PASSWORD", raising=False)

        with app.app_context():
            assert client.post("/api/auth/request-code", json={"email": "pilot@flyrv.org"}).status_code == 200
            assert client.post("/api/auth/request-code", json={"email": "pilot@flyrv.org"}).status_code == 200
            r_rl = client.post("/api/auth/request-code", json={"email": "pilot@flyrv.org"})
            assert r_rl.status_code == 429
            assert int(r_rl.headers.get("Retry-After", "0")) >= 1

            html = client.get("/").data.decode("utf-8")
            assert 'id="btn-auth-account"' in html
            assert 'id="auth-modal-backdrop"' in html

            js = client.get("/static/js/app.js").data.decode("utf-8")
            assert "openAuthModal" in js
            assert "/api/auth/request-code" in js
            assert "/api/auth/verify-code" in js
            assert "auth_required" in js

    def test_send_verification_email_defaults_to_gmail_from_header(self, monkeypatch):
        """send_verification_email uses smtp.gmail.com:587 and formats From header cleanly."""
        import smtplib
        from aerofuel.auth import send_verification_email

        monkeypatch.setenv("SMTP_USER", "vans.rv7.pilot@gmail.com")
        monkeypatch.setenv("SMTP_PASSWORD", "app-secret-not-real")
        monkeypatch.delenv("SMTP_FROM", raising=False)
        monkeypatch.delenv("SMTP_HOST", raising=False)
        monkeypatch.delenv("SMTP_PORT", raising=False)

        captured = {}

        class _FakeSMTP:
            def __init__(self, host, port, timeout=10):
                captured["host"] = host
                captured["port"] = port

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def starttls(self, context=None):
                captured["tls"] = True

            def login(self, user, pw):
                captured["login_user"] = user

            def send_message(self, msg):
                captured["from"] = msg["From"]
                captured["to"] = msg["To"]
                captured["subject"] = msg["Subject"]

        monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
        ok, _msg = send_verification_email("pilot@flyrv.org", "654321", ttl_minutes=15)
        assert ok is True
        assert captured["host"] == "smtp.gmail.com"
        assert captured["port"] == 587
        assert captured["tls"] is True
        assert captured["login_user"] == "vans.rv7.pilot@gmail.com"
        assert captured["from"] == "AvGas Map <vans.rv7.pilot@gmail.com>"
        assert captured["to"] == "pilot@flyrv.org"
        assert "654321" in captured["subject"]

    def test_password_registration_verification_reset_profile_and_delete(self, app, client, tmp_path, monkeypatch):
        """Full email+password flow: register, verify email, sign in, reset password, view profile activity, edit password, and delete profile."""
        from aerofuel import core, routes
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        store, db_path, log_path = self._setup_auth_env(tmp_path, app, monkeypatch, email_window_limit=10, ip_hourly_limit=30)
        an_client = AirNavClient(db_path=db_path)
        an_client.save_to_cache(
            "KPAO",
            {
                "icao": "KPAO",
                "faa": "PAO",
                "best_price": 6.95,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
                "fbos": [{"name": "PAO Fuel", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.95}}}],
            },
        )
        pr_store = PilotReportStore(db_path)
        pi_store = PriceIntelligenceStore(db_path)
        monkeypatch.setattr(core, "airnav", an_client)
        monkeypatch.setattr(routes, "airnav", an_client)
        monkeypatch.setattr(core, "pilot_reports", pr_store)
        monkeypatch.setattr(routes, "pilot_reports", pr_store)
        monkeypatch.setattr(core, "price_intel", pi_store)
        monkeypatch.setattr(routes, "price_intel", pi_store)
        monkeypatch.delenv("SMTP_USER", raising=False)
        monkeypatch.delenv("SMTP_PASSWORD", raising=False)

        with app.app_context():
            # Weak password rejected
            r_weak = client.post(
                "/api/auth/register",
                json={"email": "rv7pilot@flyrv.org", "password": "short"},
            )
            assert r_weak.status_code == 400

            # Valid registration creates unverified account and sends 6-digit verification code
            r_reg = client.post(
                "/api/auth/register",
                json={"email": "rv7pilot@flyrv.org", "password": "Avgas100LL!"},
            )
            assert r_reg.status_code == 200
            assert r_reg.get_json()["verification_required"] is True

            # Unverified login returns 403 verification_required even with correct password
            r_unver = client.post(
                "/api/auth/login",
                json={"email": "rv7pilot@flyrv.org", "password": "Avgas100LL!"},
            )
            assert r_unver.status_code == 403
            assert r_unver.get_json()["verification_required"] is True

            # Extract 6-digit code from audit log and verify email
            log_text = open(log_path, "r", encoding="utf-8").read()
            m = re.findall(r"DEV_VERIFY_CODE \| ip=[^|]+ \| email=rv7pilot@flyrv\.org \| code=(\d{6})", log_text)
            assert m
            r_verify = client.post(
                "/api/auth/verify-code",
                json={"email": "rv7pilot@flyrv.org", "code": m[-1]},
            )
            assert r_verify.status_code == 200
            user_data = r_verify.get_json()["user"]
            assert user_data["has_password"] is True
            uid = user_data["id"]

            # Duplicate registration for verified account is rejected with 409
            r_dup = client.post(
                "/api/auth/register",
                json={"email": "rv7pilot@flyrv.org", "password": "AnotherPassword1"},
            )
            assert r_dup.status_code == 409

            # Wrong password fails with 401; correct password signs in after logout
            assert client.post("/api/auth/logout").status_code == 200
            r_bad_pw = client.post(
                "/api/auth/login",
                json={"email": "rv7pilot@flyrv.org", "password": "WrongPassword9"},
            )
            assert r_bad_pw.status_code == 401
            r_login = client.post(
                "/api/auth/login",
                json={"email": "rv7pilot@flyrv.org", "password": "Avgas100LL!"},
            )
            assert r_login.status_code == 200
            assert r_login.get_json()["authenticated"] is True

            # Submit a price report and confirm a price while signed in
            r_rep = client.post(
                "/api/airports/KSQL/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.45, "fbo_name": "San Carlos"},
            )
            assert r_rep.status_code == 201
            r_conf = client.post(
                "/api/airports/KPAO/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.95},
            )
            assert r_conf.status_code == 201

            # Profile returns both reported and confirmed airport activity
            r_prof = client.get("/api/account/profile")
            assert r_prof.status_code == 200
            prof_json = r_prof.get_json()
            assert prof_json["activity"]["reports_total"] == 1
            assert prof_json["activity"]["confirmations_total"] == 1
            assert prof_json["activity"]["unique_airports_count"] == 2
            assert prof_json["activity"]["reports"][0]["icao"] == "KSQL"
            assert prof_json["activity"]["confirmations"][0]["icao"] == "KPAO"

            # Change password inside profile
            r_pw_bad = client.post(
                "/api/account/password",
                json={"currentPassword": "WrongPassword9", "newPassword": "NewPass2026!"},
            )
            assert r_pw_bad.status_code == 401
            r_pw_ok = client.post(
                "/api/account/password",
                json={"currentPassword": "Avgas100LL!", "newPassword": "NewPass2026!"},
            )
            assert r_pw_ok.status_code == 200

            # Logout -> Forgot password -> Reset password via email code
            assert client.post("/api/auth/logout").status_code == 200
            r_forgot = client.post("/api/auth/forgot-password", json={"email": "rv7pilot@flyrv.org"})
            assert r_forgot.status_code == 200
            log_text_2 = open(log_path, "r", encoding="utf-8").read()
            m_reset = re.findall(r"DEV_RESET_CODE \| ip=[^|]+ \| email=rv7pilot@flyrv\.org \| code=(\d{6})", log_text_2)
            assert m_reset
            r_reset = client.post(
                "/api/auth/reset-password",
                json={"email": "rv7pilot@flyrv.org", "code": m_reset[-1], "password": "ResetFlyer99"},
            )
            assert r_reset.status_code == 200
            assert client.get("/api/auth/me").get_json()["authenticated"] is True

            # Delete profile validation & permanent deletion with anonymization
            r_del_noconf = client.delete(
                "/api/account",
                json={"confirm": "nope", "currentPassword": "ResetFlyer99"},
            )
            assert r_del_noconf.status_code == 400
            r_del_badpw = client.delete(
                "/api/account",
                json={"confirm": "DELETE", "currentPassword": "WrongPassword1"},
            )
            assert r_del_badpw.status_code == 401
            r_del_ok = client.delete(
                "/api/account",
                json={"confirm": "DELETE", "currentPassword": "ResetFlyer99"},
            )
            assert r_del_ok.status_code == 200
            assert r_del_ok.get_json()["authenticated"] is False
            assert client.get("/api/auth/me").get_json()["authenticated"] is False
            assert store.get_user_by_id(uid) is None

            # Verify community price data stays present but email/user_id are anonymized
            conn = sqlite3.connect(str(db_path))
            try:
                pr_row = conn.execute("SELECT icao, reporter_user_id, reporter_email FROM pilot_reports").fetchone()
                pc_row = conn.execute("SELECT icao, confirmer_user_id, confirmer_email FROM price_confirmations").fetchone()
                assert pr_row == ("KSQL", None, "")
                assert pc_row == ("KPAO", None, "")
            finally:
                conn.close()

            # Check frontend JS exposes full password & profile routes cleanly
            js = client.get("/static/js/app.js").data.decode("utf-8")
            assert "/api/auth/register" in js
            assert "/api/auth/login" in js
            assert "/api/auth/forgot-password" in js
            assert "/api/auth/reset-password" in js
            assert "/api/account/profile" in js
            assert "/api/account/password" in js


class TestAirNavConcurrencyAndHardening:
    """Tests for fail-fast queue bounds, concurrent reservations, stale-while-revalidate, singleflight & cache headers."""

    def test_fail_fast_pacing_queue_rejects_excessive_wait(self, tmp_path):
        """acquire_upstream_slot raises AirNavBudgetExceededError(queue_busy) immediately if wait exceeds max_queue_wait."""
        import time
        from aerofuel.airnav_guard import AirNavBudgetExceededError, AirNavGuard

        guard = AirNavGuard(
            db_path=str(tmp_path / "aerofuel.db"),
            min_request_delay=3.0,
            jitter_max=0.0,
            max_queue_wait=4.0,
            global_max_per_minute=20,
            global_max_per_hour=100,
        )

        # First call runs immediately (planned_wait = 0 <= 4.0)
        w1 = guard.acquire_upstream_slot("local_fuel", "KSQL")
        assert w1 == 0.0

        # Second call waits ~3.0s (still <= 4.0s threshold) — check planned failure at +6s via fast direct clock/3rd call
        # With max_queue_wait=2.5s override, second slot (~3.0s ahead) must fail fast without sleeping
        t0 = time.monotonic()
        with pytest.raises(AirNavBudgetExceededError) as exc_info:
            guard.acquire_upstream_slot("local_fuel", "KPAO", max_queue_wait=2.5)
        elapsed = time.monotonic() - t0
        assert exc_info.value.code == "queue_busy"
        assert exc_info.value.retry_after >= 2
        assert elapsed < 0.5
        # Rejected call must not consume a reservation
        metrics = guard.get_metrics()
        assert metrics["inflight_reservations"] == 1
        assert metrics["budget_rejects"] == 1

    def test_exact_per_minute_budget_under_concurrency(self, tmp_path):
        """Parallel threads behind a barrier cannot exceed global_max_per_minute due to outbound reservations."""
        import threading
        from aerofuel.airnav_guard import AirNavBudgetExceededError, AirNavGuard

        guard = AirNavGuard(
            db_path=str(tmp_path / "aerofuel.db"),
            min_request_delay=0.0,
            jitter_max=0.0,
            max_queue_wait=4.0,
            global_max_per_minute=5,
            global_max_per_hour=100,
        )

        n_threads = 20
        barrier = threading.Barrier(n_threads)
        successes = []
        rejections = []
        other_errors = []
        res_lock = threading.Lock()

        def worker(idx: int):
            barrier.wait()
            try:
                guard.acquire_upstream_slot("airport", f"K{idx:03d}")
                with res_lock:
                    successes.append(idx)
            except AirNavBudgetExceededError as err:
                with res_lock:
                    rejections.append(err.code)
            except Exception as exc:
                with res_lock:
                    other_errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not other_errors
        assert len(successes) == 5
        assert len(rejections) == 15
        assert all(c == "global_budget" for c in rejections)
        assert guard.get_metrics()["inflight_reservations"] == 5

        # Recording those 5 completed requests releases reservations cleanly without double-counting
        for idx in successes:
            guard.record_upstream_result("airport", f"K{idx:03d}", 200, True)

        metrics = guard.get_metrics()
        assert metrics["inflight_reservations"] == 0
        assert metrics["outbound_1m"] == 5
        with pytest.raises(AirNavBudgetExceededError):
            guard.acquire_upstream_slot("airport", "KEXTRA")

    def test_stale_while_revalidate_and_demand_drain(self, app, client, tmp_path, monkeypatch):
        """Expired cache serves stale immediately with 0 AirNav calls, queues demand, and drains asynchronously."""
        import urllib.request
        from aerofuel import core, routes
        from aerofuel.cache_warmer import AirNavCacheWarmer

        test_airnav, guard, _db_path = TestAirNavAntiSpamGuardrails._make_isolated_airnav(
            tmp_path,
            monkeypatch,
            min_request_delay=0.0,
            global_max_per_minute=15,
            global_max_per_hour=100,
        )
        warmer = AirNavCacheWarmer(
            test_airnav,
            data_dir=str(tmp_path),
            enabled=True,
            interval_seconds=600,
            jitter_ratio=0.0,
        )
        monkeypatch.setattr(core, "cache_warmer", warmer)
        monkeypatch.setattr(routes, "cache_warmer", warmer)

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
        test_airnav.set_cache_timestamp("KSQL", 1000.0)

        calls = []

        def fake_local(req, *a, **kw):
            calls.append(req.full_url)
            return _FakeResponse(
                b"<html><body><h2>Fuel prices within 45 miles of KSQL</h2>"
                b"<table><tr><th>Airport</th><th>Brand</th><th>100LL</th></tr>"
                b"<tr><td><a href='/airport/KSQL'>KSQL</a></td><td>Self Serve</td><td>SS $6.88</td></tr>"
                b"</table></body></html>"
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_local)

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
        admin_hdrs = {"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"}

        with app.app_context():
            # Public caller is rejected with 403 and does NOT enqueue into warmer_queue
            assert client.get("/api/airnav?icao=KSQL").status_code == 403
            assert warmer._pick_next_demand_target() is None

            # Admin SWR lookup serves stale immediately and enqueues background refresh
            res = client.get("/api/airnav?icao=KSQL", headers=admin_hdrs)
            assert res.status_code == 200
            data = res.get_json()
            assert data["status"] == "ok"
            assert data["from_cache"] is True
            assert data["stale_fallback"] is True
            assert data["queued_refresh"] is True
            assert data["target"]["best_price"] == 6.10
            # Zero upstream HTTP requests during SWR response
            assert len(calls) == 0

            # Demand queue recorded KSQL; demand drain refreshes it with 1 AirNav call and clears queue
            assert warmer._pick_next_demand_target() == "KSQL"
            drain_res = warmer.run_demand_drain_once()
            assert drain_res["ran"] is True
            assert drain_res["tier"] == "demand_drain"
            assert drain_res["target_icao"] == "KSQL"
            assert len(calls) == 1
            assert test_airnav.get_from_cache("KSQL")["best_price"] == 6.88
            assert warmer._pick_next_demand_target() is None

    def test_concurrent_force_refresh_singleflight_reuses_leader_result(self, tmp_path, monkeypatch):
        """Concurrent force_refresh=True callers share singleflight and waiters reuse the fresh leader cache (<30s)."""
        import threading
        import time
        import urllib.request

        test_airnav, _guard, _ = TestAirNavAntiSpamGuardrails._make_isolated_airnav(
            tmp_path, monkeypatch, min_request_delay=0.0
        )
        calls = []
        call_lock = threading.Lock()

        local_html = (
            b"<html><body><h2>Fuel prices within 45 miles of KPAO</h2>"
            b"<table><tr><th>Airport</th><th>Brand</th><th>100LL</th></tr>"
            b"<tr><td><a href='/airport/KPAO'>KPAO</a></td><td>Rossi</td><td>SS $6.95</td></tr>"
            b"</table></body></html>"
        )

        def slow_local(req, *a, **kw):
            with call_lock:
                calls.append(req.full_url)
            time.sleep(0.25)
            return _FakeResponse(local_html)

        monkeypatch.setattr(urllib.request, "urlopen", slow_local)

        barrier = threading.Barrier(4)
        results = []
        errors = []
        res_lock = threading.Lock()

        def worker():
            barrier.wait()
            try:
                res = test_airnav.fetch_local_fuel_prices("KPAO", force_refresh=True, use_cache=True)
                with res_lock:
                    results.append(res)
            except Exception as exc:
                with res_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        assert len(results) == 4
        assert len(calls) == 1
        assert sum(1 for r in results if not r.get("from_cache")) == 1
        assert sum(1 for r in results if r.get("from_cache")) == 3
        assert all(r["target"]["best_price"] == 6.95 for r in results)

    def test_fetch_local_skips_single_fallback_when_faa_no_fuel(self, tmp_path, monkeypatch):
        """When local.html omits target and faa_reports_fuel=False, negative-cache directly without get_airport_fuel()."""
        import urllib.request

        test_airnav, _guard, _ = TestAirNavAntiSpamGuardrails._make_isolated_airnav(
            tmp_path, monkeypatch, min_request_delay=0.0
        )
        local_html = (
            b"<html><body><h2>Fuel prices within 45 miles</h2>"
            b"<table><tr><th>Airport</th><th>Brand</th><th>100LL</th></tr>"
            b"<tr><td><a href='/airport/KTOA'>KTOA</a> Torrance</td><td></td><td></td></tr>"
            b"<tr><td><a href='/airport/KTOA/fbo'>South Bay</a></td><td>Avfuel</td><td>SS $6.59</td></tr>"
            b"</table></body></html>"
        )
        monkeypatch.setattr(urllib.request, "urlopen", lambda req, *a, **kw: _FakeResponse(local_html))

        single_calls = []

        def fake_single(ident, force_refresh=False):
            single_calls.append(ident)
            return {"icao": ident, "fbos": [], "best_price": None, "no_fuel_reported": True}

        monkeypatch.setattr(test_airnav, "get_airport_fuel", fake_single)

        # Case 1: faa_reports_fuel=False -> skip single-airport HTTP fallback completely
        res_skip = test_airnav.fetch_local_fuel_prices("0O9", faa_reports_fuel=False)
        assert res_skip is not None
        assert single_calls == []
        assert res_skip["target"]["icao"] == "0O9"
        assert res_skip["target"]["no_fuel_reported"] is True
        assert test_airnav.get_cache_entry("0O9")["is_negative"] is True

        # Case 2: faa_reports_fuel=True -> keep single-airport fallback check
        res_keep = test_airnav.fetch_local_fuel_prices("KPAO", force_refresh=True, faa_reports_fuel=True)
        assert res_keep is not None
        assert single_calls == ["KPAO"]

    def test_http_cache_headers_gunicorn_threads_and_ui_messages(self, app, client, monkeypatch):
        """Verify /api/airports Cache-Control (admin-gated reload), Dockerfile threads=8, and JS queue/SWR messages."""
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "cache-admin-token")
        with app.app_context():
            r_airports = client.get("/api/airports")
            assert r_airports.status_code == 200
            assert r_airports.headers.get("Cache-Control") == "public, max-age=60, stale-while-revalidate=300"

            r_reload_pub = client.get("/api/airports?reload=1")
            assert r_reload_pub.status_code == 200
            assert r_reload_pub.headers.get("Cache-Control") == "public, max-age=60, stale-while-revalidate=300"

            # GET ?reload=1 is ignored even for admins (prevents GET admin CSRF); use POST /api/admin/airports/reload
            r_reload_admin_get = client.get("/api/airports?reload=1", headers={"X-Admin-Token": "cache-admin-token"})
            assert r_reload_admin_get.status_code == 200
            assert r_reload_admin_get.headers.get("Cache-Control") == "public, max-age=60, stale-while-revalidate=300"

            r_reload_admin = client.post(
                "/api/admin/airports/reload",
                headers={"X-Admin-Token": "cache-admin-token"},
            )
            assert r_reload_admin.status_code == 200
            assert r_reload_admin.headers.get("Cache-Control") == "no-store, private"

            js = client.get("/static/js/app.js").data.decode("utf-8")
            assert "cooldown_active" in js
            assert "res.status === 429" in js

        with open(os.path.join(PROJECT_ROOT, "Dockerfile"), "r", encoding="utf-8") as df:
            dockerfile_src = df.read()
        assert "--threads 8" in dockerfile_src
        assert "-w 2" in dockerfile_src

    def test_popup_centering_helpers_and_scroll_cap(self, app, client):
        """Single right slide-over Airport Inspector replaces Leaflet popups with scrollable content."""
        with app.app_context():
            js = client.get("/static/js/app.js").data.decode("utf-8")
            assert "function inspectAirport(" in js
            assert "function renderInspector(" in js
            assert "function closeInspector(" in js

            css = client.get("/static/css/style.css").data.decode("utf-8")
            assert ".inspector-content" in css
            assert "overflow-y: auto" in css

    def test_no_user_visible_airnav_mentions_except_link(self, app, client):
        """HTML, SW, public APIs, and client JS omit all 'AirNav'/'warmer' mentions except the single external airport link."""
        with app.app_context():
            html = client.get("/").data.decode("utf-8")
            assert "airnav" not in html.lower()
            assert "warmer" not in html.lower()

            sw_js = client.get("/sw.js").data.decode("utf-8")
            assert "airnav" not in sw_js.lower()
            assert "warmer" not in sw_js.lower()

            health_txt = client.get("/api/health").data.decode("utf-8")
            assert "airnav" not in health_txt.lower()
            assert "warmer" not in health_txt.lower()

            apt_txt = client.get("/api/airport/KSQL").data.decode("utf-8")
            assert "airnav" not in apt_txt.lower()
            assert "warmer" not in apt_txt.lower()

            hist_txt = client.get("/api/airports/KSQL/history").data.decode("utf-8")
            assert "airnav" not in hist_txt.lower()
            assert "warmer" not in hist_txt.lower()

            js = client.get("/static/js/app.js").data.decode("utf-8")
            assert 'href="https://www.airnav.com/airport/${encodedIcaoUrl}"' in js
            assert "🌐 AirNav</a>" in js
            assert "warmer" not in js.lower()

            for lineno, line in enumerate(js.splitlines(), start=1):
                if "https://www.airnav.com/airport/" in line:
                    continue
                assert "airnav" not in line.lower(), f"Unexpected AirNav mention in app.js:{lineno}: {line}"


class TestFBODirectoryOutreachAndDirectUpdates:
    """Tests for SQLite FBO contact directory, strict-admin console/API, outreach emails, token portal & CLI."""

    @staticmethod
    def _setup_fbo_env(tmp_path, app, monkeypatch):
        from aerofuel import core, routes
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.fbo_directory import FBODirectoryStore
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore
        import admin_insights

        db_path = str(tmp_path / "aerofuel.db")
        guard = AirNavGuard(db_path=db_path, jitter_max=0.0)
        an = AirNavClient(db_path=db_path, guard=guard)
        fbo_dir = FBODirectoryStore(db_path)
        pi_store = PriceIntelligenceStore(db_path)
        pr_store = PilotReportStore(db_path)

        monkeypatch.setattr(core, "airnav", an)
        monkeypatch.setattr(routes, "airnav", an)
        monkeypatch.setattr(admin_insights, "airnav", an)
        monkeypatch.setattr(core, "fbo_directory", fbo_dir)
        monkeypatch.setattr(routes, "fbo_directory", fbo_dir)
        monkeypatch.setattr(admin_insights, "fbo_directory", fbo_dir)
        monkeypatch.setattr(core, "price_intel", pi_store)
        monkeypatch.setattr(routes, "price_intel", pi_store)
        monkeypatch.setattr(admin_insights, "price_intel", pi_store)
        monkeypatch.setattr(core, "pilot_reports", pr_store)
        monkeypatch.setattr(routes, "pilot_reports", pr_store)
        monkeypatch.setattr(admin_insights, "pilot_reports", pr_store)
        monkeypatch.setattr(core, "DB_PATH", db_path)
        monkeypatch.setattr(admin_insights, "DB_PATH", db_path)
        app.config["AEROFUEL_LOG_FILE"] = str(tmp_path / "aerofuel.log")
        return an, fbo_dir, pi_store

    def test_fbo_block_parsing_backfill_and_contact_preservation(self, tmp_path, app, monkeypatch):
        """Parser extracts FBO contacts cleanly; backfill/sync preserve admin-curated email & opt-out."""
        an, fbo_dir, _pi = self._setup_fbo_env(tmp_path, app, monkeypatch)

        fbo_html = """
        <div>
          <a href="/airport/KSQL/rabbit">Rabbit Aviation Services</a>
          <p>Phone: (650) 555-0142 • UNICOM: 122.95</p>
          <a href="mailto:FuelDesk@RabbitAviation.com">Email</a>
          <a href="https://rabbitaviation.example.org/fuel">Website</a>
          <table><tr><td>100LL Self Service</td><td>$6.45</td></tr></table>
        </div>
        """
        parsed_fbo = an._parse_single_fbo_block(fbo_html, "KSQL")
        assert parsed_fbo["name"] == "Rabbit Aviation Services"
        assert parsed_fbo["phone"] == "(650) 555-0142"
        assert parsed_fbo["email"] == "fueldesk@rabbitaviation.com"
        assert parsed_fbo["website"] == "https://rabbitaviation.example.org/fuel"
        assert parsed_fbo["unicom_freq"] == "122.95"

        an.save_to_cache(
            "KSQL",
            {
                "icao": "KSQL",
                "faa": "SQL",
                "fbos": [parsed_fbo],
                "best_price": 6.45,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
            },
        )
        bf = fbo_dir.backfill_from_airnav_cache()
        assert bf["airports_scanned"] == 1
        assert bf["fbos_synced"] == 1
        assert bf["total_fbos"] == 1

        fbos = fbo_dir.get_fbos_for_icao("KSQL")
        assert len(fbos) == 1
        fid = fbos[0]["id"]
        fbo_dir.update_fbo(fid, email="ops@rabbitaviation.org", contact_name="Jane Doe", opt_out=True)

        # Subsequent feed sync must NOT wipe admin-edited email, contact_name, or opt_out
        fbo_dir.sync_from_airport_record(
            "KSQL",
            {
                "icao": "KSQL",
                "fbos": [
                    {
                        "name": "Rabbit Aviation Services",
                        "phone": "(650) 555-0142",
                        "email": "fueldesk@rabbitaviation.com",
                        "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.55}},
                    }
                ],
            },
            source="feed",
        )
        refreshed = fbo_dir.get_fbo(fid)
        assert refreshed["email"] == "ops@rabbitaviation.org"
        assert refreshed["contact_name"] == "Jane Doe"
        assert refreshed["opt_out"] is True
        assert refreshed["best_price"] == 6.55

    def test_admin_console_direct_price_outreach_and_token_portal(self, app, client, tmp_path, monkeypatch):
        """Strict admin endpoints, outreach dry-run/SMTP/cooldown, tokenized FBO portal, and Admin Insights work end-to-end."""
        import smtplib

        an, fbo_dir, pi_store = self._setup_fbo_env(tmp_path, app, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "fbo-admin-secret")
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "portal-secret")
        admin_hdrs = {"X-Admin-Token": "fbo-admin-secret"}
        portal_hdrs = {"X-Auth-Proxy-Secret": "portal-secret", "X-Auth-User-Role": "admin"}

        with app.app_context():
            # Main dashboard keeps admin/FBO URLs strictly out-of-band
            home_html = client.get("/").data.decode("utf-8")
            assert "/admin/fbos" not in home_html
            assert "/fbo/update/" not in home_html

            # Strict gating on /admin/fbos and APIs (?token= query param rejected; header accepted)
            assert client.get("/admin/fbos").status_code == 403
            assert client.get("/api/admin/fbos").status_code == 403
            assert client.get("/admin/fbos?token=fbo-admin-secret").status_code == 403
            assert client.get("/admin/fbos", headers=admin_hdrs).status_code == 200

            # Admin creates an FBO contact for KPAO
            r_add = client.post(
                "/api/admin/fbos",
                headers=admin_hdrs,
                json={
                    "icao": "KPAO",
                    "name": "Palo Alto Fuel Center",
                    "email": "manager@paofuel.org",
                    "phone": "(650) 555-0199",
                    "contact_name": "Alex",
                    "brand": "Avfuel",
                },
            )
            assert r_add.status_code == 201
            fbo_id = r_add.get_json()["fbo"]["id"]

            # Direct admin price update writes to fbos, cache, price history, and /api/airport/KPAO
            r_pr = client.post(
                f"/api/admin/fbos/{fbo_id}/prices",
                headers=admin_hdrs,
                json={
                    "prices": [
                        {"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.29},
                        {"fuel_type": "Jet-A", "service_type": "Full-Serve", "price": 7.49},
                    ],
                    "notes": "Confirmed by phone with Alex",
                },
            )
            assert r_pr.status_code == 200
            assert r_pr.get_json()["fbo"]["best_price"] == 6.29
            assert r_pr.get_json()["fbo"]["last_price_source"] == "admin_direct"
            assert an.get_from_cache("KPAO")["best_price"] == 6.29
            apt_api = client.get("/api/airport/KPAO").get_json()["airport"]
            assert apt_api["best_price"] == 6.29
            hist = pi_store.get_airport_history("KPAO")
            assert len(hist["series"]) >= 1

            # Outreach dry-run preview contains zero 'AirNav' mentions
            r_prev = client.post(
                f"/api/admin/fbos/{fbo_id}/outreach",
                headers=admin_hdrs,
                json={"send": False, "include_update_link": True, "custom_note": "Checking weekend rate"},
            )
            assert r_prev.status_code == 200
            prev = r_prev.get_json()
            assert prev["dry_run"] is True
            assert "airnav" not in prev["subject"].lower()
            assert "airnav" not in prev["text_body"].lower()
            assert "/fbo/update/" in prev["update_url"]

            # Mocked SMTP outreach send creates real single-use update link and enforces cooldown
            monkeypatch.setenv("SMTP_USER", "vans.rv7.pilot@gmail.com")
            monkeypatch.setenv("SMTP_PASSWORD", "test-app-pass")
            sent_emails = []

            class _FakeSMTP:
                def __init__(self, host, port, timeout=12):
                    pass

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def starttls(self, context=None):
                    pass

                def login(self, u, p):
                    pass

                def send_message(self, msg):
                    sent_emails.append(msg)

            monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)

            r_send = client.post(
                f"/api/admin/fbos/{fbo_id}/outreach",
                headers=admin_hdrs,
                json={"send": True, "include_update_link": True, "base_url": "https://avgas-map.com"},
            )
            assert r_send.status_code == 200
            send_json = r_send.get_json()
            assert send_json["sent"] is True
            assert len(sent_emails) == 1
            tok = send_json["update_url"].split("/fbo/update/")[-1]

            # 14-day cooldown blocks immediate second email unless force=True
            r_cool = client.post(
                f"/api/admin/fbos/{fbo_id}/outreach",
                headers=admin_hdrs,
                json={"send": True},
            )
            assert r_cool.status_code == 400
            assert "cooldown" in r_cool.get_json()["message"].lower()

            # Opt-out blocks outreach cleanly
            client.patch(f"/api/admin/fbos/{fbo_id}", headers=admin_hdrs, json={"opt_out": True})
            r_opt = client.post(
                f"/api/admin/fbos/{fbo_id}/outreach",
                headers=admin_hdrs,
                json={"send": True},
            )
            assert r_opt.status_code == 400
            assert "opted out" in r_opt.get_json()["message"].lower()

            # Tokenized FBO self-service update GET & single-use POST
            r_tok_get = client.get(f"/fbo/update/{tok}")
            assert r_tok_get.status_code == 200
            assert "Palo Alto Fuel Center" in r_tok_get.data.decode("utf-8")

            r_tok_post = client.post(
                f"/fbo/update/{tok}",
                json={
                    "prices": [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.18}],
                    "notes": "Weekend special",
                },
            )
            assert r_tok_post.status_code == 200
            assert r_tok_post.get_json()["fbo"]["best_price"] == 6.18
            assert r_tok_post.get_json()["fbo"]["last_price_source"] == "fbo_direct"
            assert client.get("/api/airport/KPAO").get_json()["airport"]["best_price"] == 6.18

            # Consumed token cannot be reused; invalid token returns 404
            assert client.post(f"/fbo/update/{tok}", json={"prices": [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 5.99}]}).status_code == 404
            assert client.get("/fbo/update/bogus-invalid-token").status_code == 404

            # Admin Insights includes 'fbos' table view and 'FBO Directory' status section
            views = client.get("/api/admin/views", headers=portal_hdrs).get_json()["views"]
            assert any(v["id"] == "fbos" for v in views)
            fbo_tbl = client.get("/api/admin/views/fbos", headers=portal_hdrs).get_json()
            assert fbo_tbl["type"] == "table"
            assert any(r["icao"] == "KPAO" and r["best_price"] == "$6.18" for r in fbo_tbl["rows"])
            st_sections = client.get("/api/admin/views/status", headers=portal_hdrs).get_json()["sections"]
            assert any(s["title"] == "FBO Directory" for s in st_sections)

            # Outreach log records both sent email and price updates
            r_log = client.get(f"/api/admin/fbos/{fbo_id}/outreach-log", headers=admin_hdrs)
            assert r_log.status_code == 200
            statuses = [row["status"] for row in r_log.get_json()["log"]]
            assert "sent" in statuses
            assert "price_updated" in statuses

    def test_fbo_admin_cli_workflow(self, tmp_path, monkeypatch, capsys):
        """fbo_admin.py CLI supports add, list, edit, update-price, contact (dry-run), stats & log."""
        import fbo_admin
        from aerofuel import core

        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True)
        monkeypatch.setattr(core, "DATA_DIR", str(data_dir))
        monkeypatch.setattr(core, "DB_PATH", str(data_dir / "aerofuel.db"))

        # Isolate core stores cleanly onto tmp_path data_dir
        from aerofuel.fbo_directory import FBODirectoryStore
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.price_intelligence import PriceIntelligenceStore

        dbp = str(data_dir / "aerofuel.db")
        monkeypatch.setattr(core, "fbo_directory", FBODirectoryStore(dbp))
        monkeypatch.setattr(core, "airnav", AirNavClient(db_path=dbp))
        monkeypatch.setattr(core, "price_intel", PriceIntelligenceStore(dbp))

        assert fbo_admin.main(["--json", "add", "--icao", "KHAF", "--name", "Half Moon Bay Fuel", "--email", "fuel@khaf.org"]) == 0
        added = json.loads(capsys.readouterr().out)
        fid = added["id"]

        assert fbo_admin.main(["--json", "edit", "--id", str(fid), "--phone", "(650) 555-0111"]) == 0
        edited = json.loads(capsys.readouterr().out)
        assert edited["phone"] == "(650) 555-0111"

        assert fbo_admin.main(["--json", "update-price", "--id", str(fid), "--fuel", "100LL", "--service", "Self-Serve", "--price", "6.85"]) == 0
        updated = json.loads(capsys.readouterr().out)
        assert updated["best_price"] == 6.85

        assert fbo_admin.main(["--json", "contact", "--id", str(fid), "--with-link"]) == 0
        contact_out = json.loads(capsys.readouterr().out)
        assert contact_out[0]["dry_run"] is True
        assert contact_out[0]["recipient"] == "fuel@khaf.org"

        assert fbo_admin.main(["--json", "stats"]) == 0
        st = json.loads(capsys.readouterr().out)
        assert st["total_fbos"] >= 1


class TestAdminUserAccess:
    """Tests for email-based full admin role promotion, session-based admin gating, and UI hints."""

    @staticmethod
    def _setup_full_isolated_env(tmp_path, app, monkeypatch):
        from aerofuel import core, routes
        import admin_insights
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.auth import AuthStore
        from aerofuel.fbo_directory import FBODirectoryStore
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "airports_catalog.json").write_text(
            json.dumps({
                "schema_version": "3.3.0",
                "total_airports": 1,
                "airports": [
                    {
                        "icao": "KSQL",
                        "faa": "SQL",
                        "name": "San Carlos Airport",
                        "city": "San Carlos",
                        "state": "CA",
                        "country": "US",
                        "lat": 37.5119,
                        "lon": -122.2495,
                        "elevation_ft": 5,
                        "fbos": [],
                    }
                ],
            }),
            encoding="utf-8",
        )
        db_path = str(data_dir / "aerofuel.db")
        log_path = str(data_dir / "aerofuel.log")

        guard = AirNavGuard(db_path=db_path, jitter_max=0.0, min_request_delay=0.0)
        airnav_c = AirNavClient(
            db_path=db_path,
            cache_ttl=259200,
            negative_cache_ttl=604800,
            refresh_cooldown=21600,
            request_delay=0.0,
            guard=guard,
        )
        auth = AuthStore(db_path, email_window_limit=20, ip_hourly_limit=100)
        fbo_dir = FBODirectoryStore(db_path)
        pilot_rep = PilotReportStore(db_path)
        price_in = PriceIntelligenceStore(db_path)

        for mod in (core, routes, admin_insights):
            if hasattr(mod, "auth_store"):
                monkeypatch.setattr(mod, "auth_store", auth)
            if hasattr(mod, "airnav"):
                monkeypatch.setattr(mod, "airnav", airnav_c)
            if hasattr(mod, "fbo_directory"):
                monkeypatch.setattr(mod, "fbo_directory", fbo_dir)
            if hasattr(mod, "pilot_reports"):
                monkeypatch.setattr(mod, "pilot_reports", pilot_rep)
            if hasattr(mod, "price_intel"):
                monkeypatch.setattr(mod, "price_intel", price_in)
            if hasattr(mod, "DB_PATH"):
                monkeypatch.setattr(mod, "DB_PATH", db_path)
            if hasattr(mod, "DATA_DIR"):
                monkeypatch.setattr(mod, "DATA_DIR", str(data_dir))

        monkeypatch.setattr(core, "_catalog_cache", None, raising=False)
        monkeypatch.setattr(core, "_cached_directory", None, raising=False)
        app.config["AEROFUEL_LOG_FILE"] = log_path
        app.secret_key = "test-admin-secret-key"
        return auth, airnav_c, fbo_dir, pilot_rep, db_path

    def test_geofahm_full_admin_session_and_non_admin_isolation(self, app, client, tmp_path, monkeypatch):
        """Verified geofahm@gmail.com has full admin access; unverified or regular pilots are blocked."""
        import urllib.request

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "portal-secret")
        monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "geofahm@gmail.com")
        monkeypatch.delenv("SMTP_USER", raising=False)
        monkeypatch.delenv("SMTP_PASSWORD", raising=False)
        auth, airnav_c, _fbo_dir, pilot_rep, _db_path = self._setup_full_isolated_env(
            tmp_path, app, monkeypatch
        )

        # Register geofahm@gmail.com (unverified initially -> must NOT be admin yet)
        res_reg = client.post(
            "/api/auth/register",
            json={"email": "geofahm@gmail.com", "password": "Password123"},
        )
        assert res_reg.status_code == 200
        unverified_user = auth.get_user_by_email("geofahm@gmail.com")
        assert unverified_user is not None
        assert unverified_user["email_verified"] is False
        assert unverified_user["is_admin"] is False
        assert unverified_user["role"] == "user"

        # Verify email OTP from log and establish session for geofahm@gmail.com
        log_text = open(app.config["AEROFUEL_LOG_FILE"], "r", encoding="utf-8").read()
        otp_match = re.findall(r"DEV_VERIFY_CODE \| .*email=geofahm@gmail\.com \| code=(\d{6})", log_text)
        assert otp_match
        res_verify = client.post(
            "/api/auth/verify-code",
            json={"email": "geofahm@gmail.com", "code": otp_match[-1]},
        )
        assert res_verify.status_code == 200
        verify_data = res_verify.get_json()
        assert verify_data["user"]["is_admin"] is True
        assert verify_data["user"]["role"] == "admin"

        # /api/auth/me exposes admin flags
        me_data = client.get("/api/auth/me").get_json()
        assert me_data["authenticated"] is True
        assert me_data["user"]["email"] == "geofahm@gmail.com"
        assert me_data["user"]["is_admin"] is True
        assert me_data["user"]["role"] == "admin"

        # Full admin access via session cookie (no X-Admin-Token or proxy headers)
        assert client.get("/admin/fbos").status_code == 200
        assert client.get("/api/admin/fbos").status_code == 200
        r_fbo_post = client.post(
            "/api/admin/fbos",
            json={"icao": "KSQL", "name": "Admin Session FBO", "email": "fbo@ksql.org"},
        )
        assert r_fbo_post.status_code == 201
        assert client.get("/api/admin/views").status_code == 200
        users_view = client.get("/api/admin/views/users")
        assert users_view.status_code == 200
        assert any(
            row["email"] == "geofahm@gmail.com" and row["role"] == "Admin"
            for row in users_view.get_json()["rows"]
        )

        # Admin DELETE on pilot reports works via session
        rep = pilot_rep.submit_report(
            icao="KSQL", fuel_type="100LL", service_type="Self-Serve", price=6.25, ip="1.2.3.4", is_admin=True
        )
        assert client.delete(f"/api/admin/pilot-reports/{rep['id']}").status_code == 200

        # Admin ?refresh=1 bypasses the 6h public cooldown
        airnav_c.save_to_cache(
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
          <tr><td><a href="/airport/KSQL/fly">Fresh FBO</a></td><td>Shell</td><td>SS $6.10</td></tr>
        </table>
        </body></html>
        """
        calls = []

        def fake_urlopen(req, *a, **kw):
            calls.append(req.full_url)
            return _FakeResponse(local_html)

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        # GET /api/airnav?refresh=1 is strictly read-only cache lookup (0 upstream calls)
        r_ref = client.get("/api/airnav?icao=KSQL&refresh=1")
        assert r_ref.status_code == 200
        assert r_ref.get_json()["from_cache"] is True
        assert len(calls) == 0

        # Neutral admin POST refresh endpoint triggers live fetch for verified admin session
        r_adm_ref = client.post(
            "/api/admin/airports/KSQL/refresh",
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert r_adm_ref.status_code == 200
        assert r_adm_ref.get_json()["from_cache"] is False
        assert r_adm_ref.get_json()["target"]["best_price"] == 6.10
        assert len(calls) == 1

        # Logout and verify regular verified pilot is NOT an admin
        assert client.post("/api/auth/logout").status_code == 200
        assert client.post(
            "/api/auth/register",
            json={"email": "regularpilot@gmail.com", "password": "Password123"},
        ).status_code == 200
        log_text_2 = open(app.config["AEROFUEL_LOG_FILE"], "r", encoding="utf-8").read()
        reg_otp = re.findall(r"DEV_VERIFY_CODE \| .*email=regularpilot@gmail\.com \| code=(\d{6})", log_text_2)
        assert reg_otp
        r_reg_ver = client.post(
            "/api/auth/verify-code",
            json={"email": "regularpilot@gmail.com", "code": reg_otp[-1]},
        )
        assert r_reg_ver.status_code == 200
        assert r_reg_ver.get_json()["user"]["is_admin"] is False
        assert r_reg_ver.get_json()["user"]["role"] == "user"

        assert client.get("/admin/fbos").status_code == 403
        assert client.get("/api/admin/fbos").status_code == 403
        assert client.get("/api/admin/views").status_code == 403
        assert client.get("/api/airnav?icao=KSQL").status_code == 403
        assert client.post(
            "/api/admin/airports/KSQL/refresh",
            headers={"X-Requested-With": "XMLHttpRequest"},
        ).status_code == 403
        rep2 = pilot_rep.submit_report(
            icao="KSQL", fuel_type="100LL", service_type="Self-Serve", price=6.30, ip="1.2.3.5", is_admin=True
        )
        assert client.delete(f"/api/admin/pilot-reports/{rep2['id']}").status_code == 403

        # Re-login as geofahm@gmail.com with password -> keeps admin session
        assert client.post("/api/auth/logout").status_code == 200
        r_login = client.post(
            "/api/auth/login",
            json={"email": "geofahm@gmail.com", "password": "Password123"},
        )
        assert r_login.status_code == 200
        assert r_login.get_json()["user"]["is_admin"] is True
        assert client.get("/admin/fbos").status_code == 200

    def test_auth_store_migrates_legacy_users_and_set_user_role(self, tmp_path, monkeypatch):
        """AuthStore migrates missing role column, promotes verified configured admin, and supports set_user_role."""
        from aerofuel.auth import AuthStore

        monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "geofahm@gmail.com")

        db_path = str(tmp_path / "legacy_auth.db")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "email TEXT UNIQUE NOT NULL, "
            "email_verified INTEGER NOT NULL DEFAULT 0, "
            "created_at REAL NOT NULL, "
            "created_iso TEXT NOT NULL, "
            "verified_at REAL, "
            "verified_iso TEXT, "
            "last_login_at REAL, "
            "last_login_iso TEXT, "
            "last_ip TEXT NOT NULL DEFAULT '', "
            "report_count INTEGER NOT NULL DEFAULT 0, "
            "status TEXT NOT NULL DEFAULT 'active', "
            "password_hash TEXT NOT NULL DEFAULT '')"
        )
        conn.execute(
            "INSERT INTO users (email, email_verified, created_at, created_iso, status) "
            "VALUES ('geofahm@gmail.com', 1, 1000.0, '2026-01-01T00:00:00Z', 'active')"
        )
        conn.execute(
            "INSERT INTO users (email, email_verified, created_at, created_iso, status) "
            "VALUES ('pilot2@gmail.com', 1, 1000.0, '2026-01-01T00:00:00Z', 'active')"
        )
        conn.commit()
        conn.close()

        store = AuthStore(db_path)
        geo = store.get_user_by_email("geofahm@gmail.com")
        p2 = store.get_user_by_email("pilot2@gmail.com")
        assert geo is not None and geo["role"] == "admin" and geo["is_admin"] is True
        assert p2 is not None and p2["role"] == "user" and p2["is_admin"] is False

        ok_prom, _ = store.set_user_role("pilot2@gmail.com", "admin", actor="geofahm@gmail.com")
        assert ok_prom is True
        assert store.get_user_by_email("pilot2@gmail.com")["is_admin"] is True

        ok_dem, _ = store.set_user_role("pilot2@gmail.com", "user", actor="geofahm@gmail.com")
        assert ok_dem is True
        assert store.get_user_by_email("pilot2@gmail.com")["is_admin"] is False


class TestConfirmedPublishedDatePriority:
    """Tests ensuring direct user price confirmations update published dates with AirNav quotes as fallback."""

    def test_confirmation_updates_last_updated_while_preserving_airnav_quote_fallback(
        self, app, client, tmp_path, monkeypatch
    ):
        """Confirming an older AirNav quote updates last_updated/last_confirmed_at while keeping cached FBO quote_date."""
        import time as _time
        from aerofuel import core, routes
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "airports_catalog.json").write_text(
            json.dumps({
                "schema_version": "3.3.0",
                "total_airports": 1,
                "airports": [
                    {
                        "icao": "KWMC",
                        "faa": "WMC",
                        "name": "Winnemucca Municipal Airport",
                        "city": "Winnemucca",
                        "state": "NV",
                        "country": "US",
                        "lat": 40.8966,
                        "lon": -117.806,
                        "elevation_ft": 4308,
                        "fbos": [],
                    }
                ],
            }),
            encoding="utf-8",
        )
        db_path = str(data_dir / "aerofuel.db")
        guard = AirNavGuard(db_path=db_path, jitter_max=0.0, min_request_delay=0.0)
        an = AirNavClient(db_path=db_path, cache_ttl=259200, request_delay=0.0, guard=guard)
        pi = PriceIntelligenceStore(db_path=db_path, confirm_ttl_days=14)
        pr = PilotReportStore(db_path=db_path)

        an.save_to_cache(
            "KWMC",
            {
                "icao": "KWMC",
                "faa": "WMC",
                "name": "Winnemucca Municipal Airport",
                "fbos": [
                    {
                        "name": "Winnemucca Air Service",
                        "brand": "AVFUEL",
                        "phone": "N/A",
                        "quote_date": "19-Oct",
                        "notes": "AVFUEL • Quote: 19-Oct",
                        "fuels": {
                            "100LL_SS": {"price": 6.85, "type": "100LL", "service": "Self-Serve"}
                        },
                    }
                ],
                "best_price": 6.85,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
                "last_updated": "2025-10-19",
                "fetched_at": "2025-10-19T12:00:00Z",
            },
        )

        for mod in (core, routes):
            monkeypatch.setattr(mod, "airnav", an)
            monkeypatch.setattr(mod, "price_intel", pi)
            monkeypatch.setattr(mod, "pilot_reports", pr)
            monkeypatch.setattr(mod, "DATA_DIR", str(data_dir))
        monkeypatch.setattr(core, "DB_PATH", db_path)
        monkeypatch.setattr(core, "_catalog_cache", None, raising=False)
        monkeypatch.setattr(core, "_cached_directory", None, raising=False)
        monkeypatch.setattr(core, "_summary_bytes_cache", None, raising=False)
        monkeypatch.setattr(core, "_summary_dirty", True, raising=False)

        with app.app_context():
            # Before any confirmation -> AirNav fallback date/quote intact
            pre_apt = client.get("/api/airport/KWMC").get_json()["airport"]
            assert pre_apt["confirm_count"] == 0
            assert pre_apt["last_confirmed_at"] is None
            assert pre_apt["last_updated"] == "2025-10-19"
            assert pre_apt["fbos"][0]["quote_date"] == "19-Oct"

            # Pilot confirms price -> today's UTC date promotes last_updated + surfaces last_confirmed_at everywhere
            today_utc = _time.strftime("%Y-%m-%d", _time.gmtime())
            r_conf = client.post(
                "/api/airports/KWMC/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.85},
                headers={"CF-Connecting-IP": "198.51.100.77"},
            )
            assert r_conf.status_code == 201
            conf_json = r_conf.get_json()
            assert conf_json["airport"]["confirm_count"] == 1
            assert conf_json["airport"]["last_confirmed_at"] is not None
            assert conf_json["airport"]["last_updated"] == today_utc
            # Underlying AirNav quote_date remains intact as fallback in SQLite cache
            cached_raw = an.get_from_cache("KWMC", allow_expired=True)
            assert cached_raw["fbos"][0]["quote_date"] == "19-Oct"

            # /api/airport/KWMC, /api/airports, and /api/airnav?icao=KWMC all surface updated confirmation fields
            apt_after = client.get("/api/airport/KWMC").get_json()["airport"]
            assert apt_after["last_updated"] == today_utc
            assert apt_after["last_confirmed_at"] is not None

            airports_payload = json.loads(client.get("/api/airports").data.decode("utf-8"))
            wmc_summary = next(a for a in airports_payload["airports"] if a["icao"] == "KWMC")
            assert wmc_summary["last_updated"] == today_utc
            assert wmc_summary["last_confirmed_at"] is not None
            assert wmc_summary["confirm_count"] == 1

            monkeypatch.setenv("PORTAL_PROXY_SECRET", "admin-secret")
            admin_hdrs = {"X-Auth-Proxy-Secret": "admin-secret", "X-Auth-User-Role": "admin"}
            assert client.get("/api/airnav?icao=KWMC").status_code == 403
            airnav_res = client.get("/api/airnav?icao=KWMC", headers=admin_hdrs).get_json()
            assert airnav_res["target"]["last_updated"] == today_utc
            assert airnav_res["target"]["last_confirmed_at"] is not None

    def test_confirmation_timestamp_preserved_past_active_badge_ttl(self, tmp_path):
        """Confirmations >14d old expire the active badge count (0) while keeping last_confirmed_at."""
        import time as _time
        from aerofuel.price_intelligence import PriceIntelligenceStore

        db_path = str(tmp_path / "ttl_test.db")
        pi = PriceIntelligenceStore(db_path=db_path, confirm_ttl_days=14)
        pi.confirm_price("KWMC", "100LL", "Self-Serve", 6.85, ip="198.51.100.88")

        # Age confirmation to 20 days ago (> 14-day confirm_ttl_seconds)
        twenty_days_ago = _time.time() - (20 * 86400)
        old_iso = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(twenty_days_ago))
        conn = sqlite3.connect(db_path)
        conn.execute(
            "UPDATE price_confirmations SET confirmed_at = ?, confirmed_iso = ? WHERE icao = 'KWMC'",
            (twenty_days_ago, old_iso),
        )
        conn.commit()
        conn.close()

        summary = pi.get_confirmation_summary("KWMC")
        assert summary["confirm_count"] == 0
        assert summary["last_confirmed_at"] == old_iso

        all_summaries = pi.get_all_confirmation_summaries()
        assert "KWMC" in all_summaries
        assert all_summaries["KWMC"]["confirm_count"] == 0
        assert all_summaries["KWMC"]["last_confirmed_at"] == old_iso

    def test_frontend_date_priority_helpers_present(self):
        """app.js prioritizes direct confirmations/reports over AirNav quote fallback cleanly."""
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        js = open(os.path.join(root_dir, "static", "js", "app.js"), "r", encoding="utf-8").read()
        assert "function formatShortDate(dateOrIso)" in js
        assert "function formatFboNotesForDisplay(fbo, dateInfo)" in js
        assert "usedConfirmation" in js
        assert "Confirmed: ${dateInfo.dateStr}" in js


class TestUserPriorityFuelPreference:
    """Tests for user profile priority fuel persistence, migration default, API validation, and UI wiring."""

    def test_priority_fuel_default_migration_and_api_lifecycle(self, app, client, tmp_path, monkeypatch):
        """Legacy/new users default to 100LL and can persist priority_fuel via PATCH /api/account/preferences."""
        from aerofuel import core, routes
        from aerofuel.auth import AuthStore

        db_path = str(tmp_path / "pref_auth.db")
        # Simulate legacy users table without priority_fuel column
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "email TEXT UNIQUE NOT NULL, "
            "email_verified INTEGER NOT NULL DEFAULT 0, "
            "created_at REAL NOT NULL, "
            "created_iso TEXT NOT NULL, "
            "verified_at REAL, "
            "verified_iso TEXT, "
            "last_login_at REAL, "
            "last_login_iso TEXT, "
            "last_ip TEXT NOT NULL DEFAULT '', "
            "report_count INTEGER NOT NULL DEFAULT 0, "
            "status TEXT NOT NULL DEFAULT 'active', "
            "password_hash TEXT NOT NULL DEFAULT '', "
            "role TEXT NOT NULL DEFAULT 'user')"
        )
        conn.execute(
            "INSERT INTO users (email, email_verified, created_at, created_iso, status, role) "
            "VALUES ('pilotpref@gmail.com', 1, 1000.0, '2026-01-01T00:00:00Z', 'active', 'user')"
        )
        conn.commit()
        conn.close()

        auth = AuthStore(db_path, email_window_limit=20, ip_hourly_limit=100)
        monkeypatch.setattr(core, "auth_store", auth)
        monkeypatch.setattr(routes, "auth_store", auth)
        monkeypatch.delenv("SMTP_USER", raising=False)
        monkeypatch.delenv("SMTP_PASSWORD", raising=False)
        app.config["AEROFUEL_LOG_FILE"] = str(tmp_path / "aerofuel.log")
        app.secret_key = "test-pref-secret"

        migrated = auth.get_user_by_email("pilotpref@gmail.com")
        assert migrated is not None
        assert migrated["priority_fuel"] == "100LL"

        # Signed-out PATCH is rejected with 401
        r_anon = client.patch("/api/account/preferences", json={"priority_fuel": "94UL"})
        assert r_anon.status_code == 401

        # Legacy passwordless verified user sets a password via forgot-password + reset-password & establishes session
        assert client.post("/api/auth/forgot-password", json={"email": "pilotpref@gmail.com"}).status_code == 200
        log_txt = open(app.config["AEROFUEL_LOG_FILE"], "r", encoding="utf-8").read()
        code = re.findall(r"DEV_RESET_CODE \| .*email=pilotpref@gmail\.com \| code=(\d{6})", log_txt)[-1]
        r_ver = client.post(
            "/api/auth/reset-password",
            json={"email": "pilotpref@gmail.com", "code": code, "password": "StrongPassword123!"},
        )
        assert r_ver.status_code == 200
        assert r_ver.get_json()["user"]["priority_fuel"] == "100LL"

        # Invalid grade rejected with 400
        assert client.patch("/api/account/preferences", json={"priority_fuel": "RocketFuel"}).status_code == 400

        # Valid grades & aliases persist across /api/auth/me and /api/account/profile
        for raw_val, expected in (
            ("ul94", "94UL"),
            ("100UL", "100UL"),
            ("100R", "100R"),
            ("Mogas", "Mogas"),
            ("Jet-A", "Jet-A"),
            ("SAF", "SAF"),
            ("none", "none"),
        ):
            r_upd = client.patch("/api/account/preferences", json={"priority_fuel": raw_val})
            assert r_upd.status_code == 200
            assert r_upd.get_json()["user"]["priority_fuel"] == expected

        me_data = client.get("/api/auth/me").get_json()
        assert me_data["user"]["priority_fuel"] == "none"
        prof_data = client.get("/api/account/profile").get_json()
        assert prof_data["user"]["priority_fuel"] == "none"

        # Audit log records PREFERENCES_UPDATED
        assert "PREFERENCES_UPDATED" in open(app.config["AEROFUEL_LOG_FILE"], "r", encoding="utf-8").read()

    def test_frontend_priority_fuel_profile_ui_present(self):
        """app.js & index.html expose profile priority fuel helpers, preferences UI, and turbine filter options."""
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        js = open(os.path.join(root_dir, "static", "js", "app.js"), "r", encoding="utf-8").read()
        html = open(os.path.join(root_dir, "templates", "index.html"), "r", encoding="utf-8").read()

        assert "function getActivePriorityFuel()" in js
        assert "function applyPriorityFuelSetting(" in js
        assert "profile-priority-fuel" in js
        assert "/api/account/preferences" in js
        assert '<option value="Jet-A">' in html
        assert '<option value="SAF">' in html


class TestHoverGuardAndAirportsOptimization:
    """Tests for strict Dynamic Airport Hover disabling and /api/airports gzip/ETag/lean payload."""

    def test_hover_disabled_guards_and_css_present(self):
        """app.js and style.css guard hover tooltips on touch/drag and never hijack panels on hover."""
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        js = open(os.path.join(root_dir, "static", "js", "app.js"), "r", encoding="utf-8").read()
        css = open(os.path.join(root_dir, "static", "css", "style.css"), "r", encoding="utf-8").read()

        # Hover tooltip exits early on touch or active drag/handle drag
        hover_block = js.split("function showHoverTooltipForAirport(apt) {", 1)[1].split("const tip =", 1)[0]
        assert "isTouchDevice() || isMapDragging || isHandleDragging" in hover_block

        # Drag/zoom/inspect immediately hide the hover tooltip
        assert "hideHoverTooltip();" in js

        # Tooltip never intercepts pointer events
        tip_idx = css.find(".map-hover-tooltip {")
        assert tip_idx != -1
        assert "pointer-events: none;" in css[tip_idx : tip_idx + 250]

    def test_api_airports_lean_payload_gzip_and_etag_304(self, app, client, tmp_path, monkeypatch):
        """GET /api/airports serves lean JSON without detail bloat, pre-gzipped bytes, and 304 on ETag match."""
        import gzip
        from aerofuel import core, routes
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / "airports_catalog.json").write_text(
            json.dumps({
                "schema_version": "3.4.0",
                "total_airports": 1,
                "airports": [
                    {
                        "icao": "KSQL",
                        "faa": "SQL",
                        "iata": "",
                        "name": "San Carlos Airport",
                        "city": "San Carlos",
                        "state": "CA",
                        "country": "US",
                        "lat": 37.5119,
                        "lon": -122.2495,
                        "elevation_ft": 5,
                        "facility_type": "public",
                        "faa_reports_fuel": True,
                        "tower": True,
                        "ctaf_freq": 119.0,
                        "approach_freq": 133.95,
                        "approach_desc": "Norcal APP",
                        "frequencies": [{"type": "TWR", "mhz": 119.0, "description": "Tower"}],
                        "runways": [{"id": "12/30", "length": 2621, "surface": "Asphalt"}],
                        "fbos": [],
                    }
                ],
            }),
            encoding="utf-8",
        )
        db_path = str(data_dir / "aerofuel.db")
        guard = AirNavGuard(db_path=db_path, jitter_max=0.0, min_request_delay=0.0)
        an = AirNavClient(db_path=db_path, cache_ttl=259200, request_delay=0.0, guard=guard)
        an.save_to_cache(
            "KSQL",
            {
                "icao": "KSQL",
                "faa": "SQL",
                "name": "San Carlos Airport",
                "fbos": [
                    {
                        "name": "Rabbit Aviation Services",
                        "phone": "N/A",
                        "quote_date": "13-Dec",
                        "fuels": {
                            "100LL_SS": {
                                "price": 6.45,
                                "type": "100LL",
                                "service": "Self-Serve",
                                "label": "100LL Avgas (Self-Serve)",
                            }
                        },
                    }
                ],
                "best_price": 6.45,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
            },
        )
        for mod in (core, routes):
            monkeypatch.setattr(mod, "airnav", an)
            monkeypatch.setattr(mod, "price_intel", PriceIntelligenceStore(db_path=db_path))
            monkeypatch.setattr(mod, "pilot_reports", PilotReportStore(db_path=db_path))
            monkeypatch.setattr(mod, "DATA_DIR", str(data_dir))
        monkeypatch.setattr(core, "DB_PATH", db_path)
        monkeypatch.setattr(core, "_catalog_cache", None, raising=False)
        monkeypatch.setattr(core, "_cached_directory", None, raising=False)
        monkeypatch.setattr(core, "_summary_bytes_cache", None, raising=False)
        monkeypatch.setattr(core, "_summary_gzip_cache", None, raising=False)
        monkeypatch.setattr(core, "_summary_etag_cache", None, raising=False)
        monkeypatch.setattr(core, "_summary_dirty", True, raising=False)

        with app.app_context():
            # 1. Plain request: lean JSON, ETag, Vary, Cache-Control
            r_raw = client.get("/api/airports", headers={"Accept-Encoding": "identity"})
            assert r_raw.status_code == 200
            assert "Content-Encoding" not in r_raw.headers
            etag = r_raw.headers.get("ETag")
            assert etag and etag.startswith('"')
            assert "Accept-Encoding" in r_raw.headers.get("Vary", "")
            assert "public, max-age=60" in r_raw.headers.get("Cache-Control", "")

            raw_json = json.loads(r_raw.data.decode("utf-8"))
            apt_sum = next(a for a in raw_json["airports"] if a["icao"] == "KSQL")
            assert apt_sum["icao"] == "KSQL"
            assert len(apt_sum.get("runways", [])) >= 1
            assert "frequencies" not in apt_sum
            assert "approach_desc" not in apt_sum
            assert apt_sum.get("country") == "US"
            assert "facility_type" not in apt_sum  # omitted default 'public'
            assert "phone" not in apt_sum["fbos"][0]  # omitted 'N/A'
            assert "label" not in apt_sum["fbos"][0]["fuels"]["100LL_SS"]

            # 2. Gzipped request: pre-compressed bytes smaller & identical JSON payload
            r_gz = client.get("/api/airports", headers={"Accept-Encoding": "gzip, deflate, br"})
            assert r_gz.status_code == 200
            assert r_gz.headers.get("Content-Encoding") == "gzip"
            assert r_gz.headers.get("ETag") == etag
            assert len(r_gz.data) < len(r_raw.data)
            decompressed = json.loads(gzip.decompress(r_gz.data).decode("utf-8"))
            assert decompressed == raw_json

            # 3. Conditional request with matching ETag returns 304 Not Modified
            r_304 = client.get("/api/airports", headers={"If-None-Match": etag})
            assert r_304.status_code == 304
            assert r_304.data == b""
            assert r_304.headers.get("ETag") == etag

            # 4. GET ?reload=1 is ignored for both public and admin (still 304); POST /api/admin/airports/reload reloads
            r_reload_pub = client.get("/api/airports?reload=1", headers={"If-None-Match": etag})
            assert r_reload_pub.status_code == 304

            monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "etag-admin-secret")
            r_reload_get = client.get(
                "/api/airports?reload=1",
                headers={"If-None-Match": etag, "X-Admin-Token": "etag-admin-secret"},
            )
            assert r_reload_get.status_code == 304

            r_reload = client.post(
                "/api/admin/airports/reload",
                headers={"X-Admin-Token": "etag-admin-secret"},
            )
            assert r_reload.status_code == 200
            assert r_reload.headers.get("Cache-Control") == "no-store, private"

            # 5. Full detail endpoint still serves frequencies & runways for modal hydration
            r_detail = client.get("/api/airport/KSQL")
            assert r_detail.status_code == 200
            detail_apt = r_detail.get_json()["airport"]
            assert len(detail_apt.get("frequencies", [])) >= 1
            assert detail_apt.get("approach_desc") is not None


class TestUnifiedUIHotkeys:
    """Tests ensuring v4.0.0 preserves keyboard shortcuts via clean '?' Shortcuts Modal without inline kbd clutter."""

    def test_all_ui_buttons_have_hotkeys_and_kbd_badges(self):
        """templates/index.html, app.js, and style.css expose '?' Shortcuts Modal and core keydown handlers."""
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        html = open(os.path.join(root_dir, "templates", "index.html"), "r", encoding="utf-8").read()
        js = open(os.path.join(root_dir, "static", "js", "app.js"), "r", encoding="utf-8").read()
        css = open(os.path.join(root_dir, "static", "css", "style.css"), "r", encoding="utf-8").read()

        # Inline <kbd class="ui-kbd"> clutter removed from top nav in v4.0.0; shortcuts live in '?' modal
        assert '<kbd class="ui-kbd">' not in html
        assert 'id="btn-shortcuts-help"' in html
        assert 'id="shortcuts-modal-backdrop"' in html
        assert ".shortcuts-grid" in css

        # Global keydown handlers in static/js/app.js
        assert "function openShortcutsModal(" in js
        for js_token in (
            "e.key === '/'",
            "e.key === '?'",
            "k === 'r'",
            "k === 'u'",
            "k === 'l'",
            "k === 't'",
            "k === 'w'",
            "k === 'm'",
            "k === 'b'",
            "k === 'p'",
            "k === 'x'",
        ):
            assert js_token in js, f"Missing JS hotkey: {js_token}"


class TestSummaryStaleWhileRevalidate:
    """Verify non-blocking stale-while-revalidate summary rebuild and pre-gzipped .gz sidecar reuse."""

    def test_allow_stale_serves_cached_bundle_and_schedules_background_rebuild(self, monkeypatch):
        from aerofuel import core as core_mod

        orig_raw = core_mod._summary_bytes_cache
        orig_gz = core_mod._summary_gzip_cache
        orig_etag = core_mod._summary_etag_cache
        orig_dir = core_mod._summary_cached_dir
        orig_dirty = core_mod._summary_dirty

        scheduled = []
        monkeypatch.setattr(
            core_mod,
            "schedule_summary_rebuild",
            lambda directory=core_mod.DATA_DIR, force_catalog_reload=False: scheduled.append(
                (directory, force_catalog_reload)
            ) or True,
        )

        try:
            raw_seed = b'{"version":"3.5.0","total_airports":1,"airports":[{"icao":"KSQL"}]}'
            core_mod._store_summary_bundle(raw_seed, core_mod.DATA_DIR)
            core_mod._summary_dirty = True

            raw_out, gz_out, etag_out = core_mod.get_summary_catalog_bundle(
                directory=core_mod.DATA_DIR,
                force_reload=False,
                allow_stale=True,
            )
            assert raw_out == raw_seed
            assert gz_out.startswith(b"\x1f\x8b")
            assert etag_out.startswith('"')
            assert len(scheduled) == 1
            assert scheduled[0] == (core_mod.DATA_DIR, False)
        finally:
            core_mod._summary_bytes_cache = orig_raw
            core_mod._summary_gzip_cache = orig_gz
            core_mod._summary_etag_cache = orig_etag
            core_mod._summary_cached_dir = orig_dir
            core_mod._summary_dirty = orig_dirty


    def test_disk_gz_sidecar_reused_without_recompressing(self, tmp_path, monkeypatch):
        import gzip as gzip_mod
        from aerofuel import core as core_mod

        orig_raw = core_mod._summary_bytes_cache
        orig_gz = core_mod._summary_gzip_cache
        orig_etag = core_mod._summary_etag_cache
        orig_dir = core_mod._summary_cached_dir
        orig_dirty = core_mod._summary_dirty

        raw_payload = (
            f'{{"version":"{core_mod.CATALOG_SCHEMA_VERSION}","total_airports":1,"airports":[{{"icao":"KSQL"}}]}}'
        ).encode("utf-8")
        gz_payload = gzip_mod.compress(raw_payload, compresslevel=6)
        summary_path = tmp_path / "airports_summary.json"
        summary_path.write_bytes(raw_payload)
        (tmp_path / "airports_summary.json.gz").write_bytes(gz_payload)

        def _fail_compress(*args, **kwargs):
            raise AssertionError("gzip.compress should not be called when fresh .gz sidecar exists")

        monkeypatch.setattr(core_mod.gzip, "compress", _fail_compress)

        try:
            core_mod._summary_bytes_cache = None
            core_mod._summary_gzip_cache = None
            core_mod._summary_etag_cache = None
            core_mod._summary_cached_dir = None
            core_mod._summary_dirty = False

            raw_out, gz_out, _etag = core_mod.get_summary_catalog_bundle(
                directory=str(tmp_path),
                force_reload=False,
                allow_stale=True,
            )
            assert raw_out == raw_payload
            assert gz_out == gz_payload
        finally:
            core_mod._summary_bytes_cache = orig_raw
            core_mod._summary_gzip_cache = orig_gz
            core_mod._summary_etag_cache = orig_etag
            core_mod._summary_cached_dir = orig_dir
            core_mod._summary_dirty = orig_dirty


class TestMultiAirplanePreferences:
    """Phase A (v4.4.0), D1 (v4.6.0) & D2 (v4.7.0) tests for multi-airplane profiles, cruiseAltFt, maxCeilingFt, normalization, limits, and legacy aircraft sync."""

    def test_validate_and_merge_multi_airplane_profiles_and_normalization(self):
        from aerofuel.auth import (
            DEFAULT_AIRCRAFT_PREFS,
            default_user_preferences,
            validate_and_merge_preferences,
        )

        base = default_user_preferences()
        assert base["airplanes"] == []
        assert base["default_airplane_id"] == ""
        assert base["active_airplane_id"] == ""
        assert DEFAULT_AIRCRAFT_PREFS["maxLegHrs"] is None
        assert DEFAULT_AIRCRAFT_PREFS["cruiseAltFt"] is None
        assert DEFAULT_AIRCRAFT_PREFS["maxCeilingFt"] is None
        assert DEFAULT_AIRCRAFT_PREFS["pavedOnly"] is True
        assert DEFAULT_AIRCRAFT_PREFS["fuelType"] == "all"

        ok, msg, merged = validate_and_merge_preferences(
            base,
            {
                "airplanes": [
                    {
                        "id": "rv7-n890gf",
                        "name": "RV-7 (N890GF)\x00\n",
                        "fuelType": "ul94",
                        "tas": 160,
                        "gph": 8.64,
                        "usableGal": 42,
                        "reserveMin": 45,
                        "maxLegHrs": 3.256,
                        "cruiseAltFt": 8500,
                        "maxCeilingFt": 12500,
                        "buyGal": 30,
                        "opCostPerHr": 45,
                        "pavedOnly": True,
                    },
                    {
                        "id": "pc12_fleet",
                        "name": "Turboprop Cruiser",
                        "fuelType": "jeta",
                        "tas": 265,
                        "gph": 52.0,
                        "usableGal": 402,
                        "reserveMin": 60,
                        "maxLegHrs": "",
                        "cruiseAltFt": "",
                        "maxCeilingFt": "",
                        "buyGal": 200,
                        "opCostPerHr": 550,
                        "pavedOnly": False,
                    },
                    {
                        "id": "rotax-cub",
                        "name": "Backcountry Cub",
                        "fuelType": "mogas",
                        "tas": 105,
                        "gph": 4.8,
                        "usableGal": 24,
                        "reserveMin": 30,
                        "maxLegHrs": 0,
                        "cruiseAltFt": 0,
                        "maxCeilingFt": 0,
                        "buyGal": 18,
                        "opCostPerHr": 15,
                        "pavedOnly": False,
                    },
                ],
                "defaultAirplaneId": "rv7-n890gf",
                "activeAirplaneId": "pc12_fleet",
            },
        )
        assert ok is True, msg
        assert merged is not None
        assert len(merged["airplanes"]) == 3
        p0, p1, p2 = merged["airplanes"]
        assert p0["name"] == "RV-7 (N890GF)"
        assert p0["fuelType"] == "94UL"
        assert p0["gph"] == 8.6
        assert p0["maxLegHrs"] == 3.26
        assert p0["cruiseAltFt"] == 8500
        assert p0["maxCeilingFt"] == 12500
        assert p1["fuelType"] == "Jet-A"
        assert p1["usableGal"] == 402
        assert p1["maxLegHrs"] is None
        assert p1["cruiseAltFt"] is None
        assert p1["maxCeilingFt"] is None
        assert p1["pavedOnly"] is False
        assert p2["fuelType"] == "Mogas"
        assert p2["maxLegHrs"] is None
        assert p2["cruiseAltFt"] is None
        assert p2["maxCeilingFt"] is None
        assert merged["default_airplane_id"] == "rv7-n890gf"
        assert merged["active_airplane_id"] == "pc12_fleet"

        # Legacy `aircraft` dict automatically synced from active airplane when not explicitly sent
        assert merged["aircraft"]["tas"] == 265
        assert merged["aircraft"]["gph"] == 52.0
        assert merged["aircraft"]["usableGal"] == 402
        assert merged["aircraft"]["fuelType"] == "Jet-A"
        assert merged["aircraft"]["pavedOnly"] is False
        assert merged["aircraft"]["maxLegHrs"] is None
        assert merged["aircraft"]["cruiseAltFt"] is None
        assert merged["aircraft"]["maxCeilingFt"] is None

        # Partial update of unrelated field preserves airplanes & active/default ids
        ok2, _msg2, merged2 = validate_and_merge_preferences(merged, {"default_radius": 80})
        assert ok2 is True and merged2 is not None
        assert len(merged2["airplanes"]) == 3
        assert merged2["airplanes"][0]["cruiseAltFt"] == 8500
        assert merged2["airplanes"][0]["maxCeilingFt"] == 12500
        assert merged2["default_airplane_id"] == "rv7-n890gf"
        assert merged2["active_airplane_id"] == "pc12_fleet"
        assert merged2["default_radius"] == 80

        # Lenient mode auto-generates ids and falls back to first plane on invalid default/active id
        ok_len, _msg_len, merged_len = validate_and_merge_preferences(
            base,
            {
                "airplanes": [{"id": "bad id!", "name": "My Plane", "fuelType": "g100ul"}],
                "default_airplane_id": "nonexistent",
                "active_airplane_id": "also-missing",
            },
            lenient=True,
        )
        assert ok_len is True and merged_len is not None
        assert merged_len["airplanes"][0]["id"] == "plane-1"
        assert merged_len["airplanes"][0]["fuelType"] == "100UL"
        assert merged_len["airplanes"][0]["maxCeilingFt"] is None
        assert merged_len["default_airplane_id"] == "plane-1"
        assert merged_len["active_airplane_id"] == "plane-1"

    def test_multi_airplane_preferences_api_crud_validation_and_legacy_compat(
        self, app, client, tmp_path, monkeypatch
    ):
        from aerofuel import core, routes
        from aerofuel.auth import AuthStore

        db_path = str(tmp_path / "multi_plane_auth.db")
        t_auth = AuthStore(db_path, email_window_limit=20, ip_hourly_limit=100)
        monkeypatch.setattr(core, "auth_store", t_auth)
        monkeypatch.setattr(routes, "auth_store", t_auth)
        monkeypatch.delenv("SMTP_USER", raising=False)
        monkeypatch.delenv("SMTP_PASSWORD", raising=False)

        headers = {"CF-Connecting-IP": "198.51.100.78", "X-Requested-With": "XMLHttpRequest"}
        with app.app_context():
            assert client.post(
                "/api/auth/register",
                json={"email": "fleetpilot@flyer.org", "password": "StrongPassword123!"},
                headers=headers,
            ).status_code in (200, 201)
            code = t_auth.create_verification_code("fleetpilot@flyer.org", ip="198.51.100.78", purpose="verify")["code"]
            assert client.post(
                "/api/auth/verify-code",
                json={"email": "fleetpilot@flyer.org", "code": code},
                headers=headers,
            ).status_code == 200

            # 1. Valid multi-airplane save via PATCH /api/account/preferences (including cruiseAltFt & maxCeilingFt)
            r_save = client.patch(
                "/api/account/preferences",
                json={
                    "airplanes": [
                        {
                            "id": "plane-rv7",
                            "name": "RV-7",
                            "fuelType": "100ll",
                            "tas": 155,
                            "gph": 8.5,
                            "usableGal": 42,
                            "reserveMin": 45,
                            "maxLegHrs": 2.75,
                            "cruiseAltFt": 8500,
                            "maxCeilingFt": 12500,
                            "buyGal": 30,
                            "opCostPerHr": 0,
                            "pavedOnly": True,
                        },
                        {
                            "id": "plane-sr22",
                            "name": "Cirrus SR22",
                            "fuelType": "100UL",
                            "tas": 175,
                            "gph": 14.5,
                            "usableGal": 92,
                            "reserveMin": 45,
                            "maxLegHrs": 3.5,
                            "cruiseAltFt": "",
                            "maxCeilingFt": "",
                            "buyGal": 50,
                            "opCostPerHr": 85,
                            "pavedOnly": True,
                        },
                    ],
                    "default_airplane_id": "plane-rv7",
                    "active_airplane_id": "plane-sr22",
                },
                headers=headers,
            )
            assert r_save.status_code == 200, r_save.get_json()
            prefs = r_save.get_json()["user"]["preferences"]
            assert len(prefs["airplanes"]) == 2
            assert prefs["airplanes"][0]["fuelType"] == "100LL"
            assert prefs["airplanes"][0]["maxLegHrs"] == 2.75
            assert prefs["airplanes"][0]["cruiseAltFt"] == 8500
            assert prefs["airplanes"][0]["maxCeilingFt"] == 12500
            assert prefs["airplanes"][1]["cruiseAltFt"] is None
            assert prefs["airplanes"][1]["maxCeilingFt"] is None
            assert prefs["default_airplane_id"] == "plane-rv7"
            assert prefs["active_airplane_id"] == "plane-sr22"
            # Legacy aircraft dict mirrors active airplane
            assert prefs["aircraft"]["tas"] == 175
            assert prefs["aircraft"]["maxLegHrs"] == 3.5
            assert prefs["aircraft"]["cruiseAltFt"] is None
            assert prefs["aircraft"]["maxCeilingFt"] is None
            assert prefs["aircraft"]["fuelType"] == "100UL"

            # Persisted across /api/auth/me
            me_prefs = client.get("/api/auth/me").get_json()["user"]["preferences"]
            assert len(me_prefs["airplanes"]) == 2
            assert me_prefs["airplanes"][0]["cruiseAltFt"] == 8500
            assert me_prefs["airplanes"][0]["maxCeilingFt"] == 12500
            assert me_prefs["airplanes"][1]["cruiseAltFt"] is None
            assert me_prefs["airplanes"][1]["maxCeilingFt"] is None
            assert me_prefs["active_airplane_id"] == "plane-sr22"

            # 2. Invalid payloads rejected with 400
            # > 15 airplanes
            too_many = [
                {"id": f"p-{i}", "name": f"Plane {i}", "fuelType": "100LL", "tas": 140, "gph": 9.0, "usableGal": 42}
                for i in range(16)
            ]
            assert client.patch("/api/account/preferences", json={"airplanes": too_many}, headers=headers).status_code == 400
            # Non-list airplanes
            assert client.patch("/api/account/preferences", json={"airplanes": {"id": "p1"}}, headers=headers).status_code == 400
            # Duplicate airplane ids
            assert client.patch(
                "/api/account/preferences",
                json={"airplanes": [{"id": "dup", "name": "A"}, {"id": "dup", "name": "B"}]},
                headers=headers,
            ).status_code == 400
            # Invalid maxLegHrs (<0.5 or >24)
            assert client.patch(
                "/api/account/preferences",
                json={"airplanes": [{"id": "p1", "name": "A", "maxLegHrs": 0.25}]},
                headers=headers,
            ).status_code == 400
            assert client.patch(
                "/api/account/preferences",
                json={"airplanes": [{"id": "p1", "name": "A", "maxLegHrs": 30}]},
                headers=headers,
            ).status_code == 400
            # Invalid cruiseAltFt (<1000 or >45000)
            assert client.patch(
                "/api/account/preferences",
                json={"airplanes": [{"id": "p1", "name": "A", "cruiseAltFt": 500}]},
                headers=headers,
            ).status_code == 400
            assert client.patch(
                "/api/account/preferences",
                json={"airplanes": [{"id": "p1", "name": "A", "cruiseAltFt": 50000}]},
                headers=headers,
            ).status_code == 400
            assert client.patch(
                "/api/account/preferences",
                json={"aircraft": {"cruiseAltFt": 999}},
                headers=headers,
            ).status_code == 400
            assert client.patch(
                "/api/account/preferences",
                json={"aircraft": {"cruiseAltFt": 46000}},
                headers=headers,
            ).status_code == 400
            # Invalid maxCeilingFt (<2000 or >45000)
            assert client.patch(
                "/api/account/preferences",
                json={"airplanes": [{"id": "p1", "name": "A", "maxCeilingFt": 1500}]},
                headers=headers,
            ).status_code == 400
            assert client.patch(
                "/api/account/preferences",
                json={"airplanes": [{"id": "p1", "name": "A", "maxCeilingFt": 50000}]},
                headers=headers,
            ).status_code == 400
            assert client.patch(
                "/api/account/preferences",
                json={"aircraft": {"maxCeilingFt": 1999}},
                headers=headers,
            ).status_code == 400
            assert client.patch(
                "/api/account/preferences",
                json={"aircraft": {"maxCeilingFt": 46000}},
                headers=headers,
            ).status_code == 400
            # Invalid default_airplane_id
            assert client.patch(
                "/api/account/preferences",
                json={"default_airplane_id": "unknown-id"},
                headers=headers,
            ).status_code == 400
            # Invalid fuelType
            assert client.patch(
                "/api/account/preferences",
                json={"airplanes": [{"id": "p1", "name": "A", "fuelType": "RocketFuel"}]},
                headers=headers,
            ).status_code == 400

            # 3. Legacy `aircraft`-only update remains backwards-compatible and accepts new fields (incl. cruiseAltFt & maxCeilingFt)
            r_leg = client.patch(
                "/api/account/preferences",
                json={
                    "aircraft": {
                        "tas": 150,
                        "gph": 8.0,
                        "usableGal": 50,
                        "reserveMin": 45,
                        "maxLegHrs": 2.5,
                        "cruiseAltFt": 8500,
                        "maxCeilingFt": 12500,
                        "pavedOnly": False,
                        "fuelType": "saf",
                    }
                },
                headers=headers,
            )
            assert r_leg.status_code == 200
            leg_ac = r_leg.get_json()["user"]["preferences"]["aircraft"]
            assert leg_ac["tas"] == 150
            assert leg_ac["usableGal"] == 50
            assert leg_ac["maxLegHrs"] == 2.5
            assert leg_ac["cruiseAltFt"] == 8500
            assert leg_ac["maxCeilingFt"] == 12500
            assert leg_ac["pavedOnly"] is False
            assert leg_ac["fuelType"] == "SAF"

            # Blank or 0 clears cruiseAltFt and maxCeilingFt back to None
            r_clr = client.patch(
                "/api/account/preferences",
                json={"aircraft": {"cruiseAltFt": 0, "maxCeilingFt": 0}},
                headers=headers,
            )
            assert r_clr.status_code == 200
            clr_ac = r_clr.get_json()["user"]["preferences"]["aircraft"]
            assert clr_ac["cruiseAltFt"] is None
            assert clr_ac["maxCeilingFt"] is None

            r_clr_blank = client.patch(
                "/api/account/preferences",
                json={"aircraft": {"maxCeilingFt": ""}},
                headers=headers,
            )
            assert r_clr_blank.status_code == 200
            assert r_clr_blank.get_json()["user"]["preferences"]["aircraft"]["maxCeilingFt"] is None


class TestPrivateAirportsAndAirparks:
    """Phase C (v4.5.0) tests for FAA NASR private airparks, search, demand warming, crowdsourced fuel, and warmer rotation."""

    @staticmethod
    def _seed_nasr_fixture(data_dir):
        """Write synthetic FAA NASR APT_BASE.csv + APT_RWY.csv with public, private fueled, private non-fuel, military, heliport, and closed entries."""
        nasr_dir = data_dir / "faa_nasr"
        nasr_dir.mkdir(parents=True, exist_ok=True)
        (nasr_dir / "APT_BASE.csv").write_text(
            "SITE_NO,SITE_TYPE_CODE,ARPT_STATUS,ARPT_ID,ICAO_ID,STATE_CODE,COUNTRY_CODE,"
            "OWNERSHIP_TYPE_CODE,FACILITY_USE_CODE,TWR_TYPE_CODE,ELEV,EFF_DATE,LAT_DECIMAL,"
            "LONG_DECIMAL,FUEL_TYPES,ARPT_NAME,CITY,CTAF_FREQ,UNICOM_FREQ\n"
            "00001.*A,A,O,SQL,KSQL,CA,US,PU,PU,ATCT,5,2026/11/26,37.5119,-122.2495,100LL A,SAN CARLOS,SAN CARLOS,119.0,122.95\n"
            "00002.*A,A,O,CA99,,CA,US,PR,PR,,1280,2026/11/26,38.6836,-120.9869,100LL,SIERRA SKY AIRPARK,CAMERON PARK,122.9,122.8\n"
            "00003.*A,A,O,88CA,,CA,US,PR,PR,,850,2026/11/26,37.8200,-121.2500,,OAK CREEK RANCH,TRACY,122.9,\n"
            "00004.*A,A,O,MIL1,,CA,US,MA,PR,,150,2026/11/26,37.4100,-122.0500,A,MILITARY PRIVATE STRIP,MOFFETT,,\n"
            "00005.*H,H,O,HP99,,CA,US,PR,PR,,200,2026/11/26,37.5000,-122.2000,,PRIVATE HELIPAD,REDWOOD CITY,,\n"
            "00006.*A,A,CP,CL99,,CA,US,PR,PR,,400,2026/11/26,37.6000,-122.1000,100LL,CLOSED PRIVATE STRIP,HAYWARD,,\n",
            encoding="utf-8",
        )
        (nasr_dir / "APT_RWY.csv").write_text(
            "SITE_NO,SITE_TYPE_CODE,ARPT_ID,RWY_ID,RWY_LEN,RWY_WIDTH,SURFACE_TYPE_CODE,RWY_LGT_CODE\n"
            "00001.*A,A,SQL,12/30,2621,75,ASPH,MED\n"
            "00002.*A,A,CA99,13/31,4051,50,ASPH,MED\n"
            "00003.*A,A,88CA,09/27,2800,40,TURF,NONE\n",
            encoding="utf-8",
        )

    @staticmethod
    def _setup_isolated_env(tmp_path, monkeypatch):
        """Create an isolated data dir + SQLite stores and return (ctx_dict, restore_fn)."""
        from aerofuel import core, fetch_fuel_data, routes
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.auth import AuthStore
        from aerofuel.cache_warmer import AirNavCacheWarmer
        from aerofuel.fbo_comments import FBOCommentStore
        from aerofuel.fbo_directory import FBODirectoryStore
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        TestPrivateAirportsAndAirparks._seed_nasr_fixture(data_dir)
        db_path = str(data_dir / "aerofuel.db")

        monkeypatch.setattr(
            fetch_fuel_data,
            "build_dataset",
            lambda: [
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
                    "faa_reports_fuel": True,
                    "runways": [{"id": "12/30", "length": 2621, "width": 75, "surface": "Asphalt", "lighted": True}],
                    "fbos": [],
                }
            ],
        )

        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
        auth = AuthStore(db_path, email_window_limit=20, ip_hourly_limit=100)
        fbo_dir = FBODirectoryStore(db_path)
        fbo_comm = FBOCommentStore(db_path)
        pilots = PilotReportStore(db_path)
        intel = PriceIntelligenceStore(db_path)
        warmer = AirNavCacheWarmer(
            airnav_client=an,
            data_dir=str(data_dir),
            enabled=False,
            home_airports=(),
            unsearched_every_n=0,
            fbo_backfill_every_n=0,
            private_fuel_every_n=5,
        )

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

        for mod in (core, routes):
            if hasattr(mod, "DATA_DIR"):
                monkeypatch.setattr(mod, "DATA_DIR", str(data_dir))
            if hasattr(mod, "airnav"):
                monkeypatch.setattr(mod, "airnav", an)
            if hasattr(mod, "auth_store"):
                monkeypatch.setattr(mod, "auth_store", auth)
            if hasattr(mod, "fbo_directory"):
                monkeypatch.setattr(mod, "fbo_directory", fbo_dir)
            if hasattr(mod, "fbo_comments"):
                monkeypatch.setattr(mod, "fbo_comments", fbo_comm)
            if hasattr(mod, "pilot_reports"):
                monkeypatch.setattr(mod, "pilot_reports", pilots)
            if hasattr(mod, "price_intel"):
                monkeypatch.setattr(mod, "price_intel", intel)
            if hasattr(mod, "cache_warmer"):
                monkeypatch.setattr(mod, "cache_warmer", warmer)
        monkeypatch.delenv("SMTP_USER", raising=False)
        monkeypatch.delenv("SMTP_PASSWORD", raising=False)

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

        def _restore():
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

        return {
            "data_dir": data_dir,
            "db_path": db_path,
            "guard": guard,
            "airnav": an,
            "auth": auth,
            "pilot_reports": pilots,
            "price_intel": intel,
            "warmer": warmer,
        }, _restore

    def test_faa_nasr_overlay_extracts_private_airports_runways_and_fuel_flags(self, tmp_path):
        """load_faa_nasr_overlay() returns private_airports with is_private=True, facility_type='private', runways, and faa_reports_fuel."""
        from aerofuel.faa_nasr import load_faa_nasr_overlay

        data_dir = tmp_path / "data"
        self._seed_nasr_fixture(data_dir)

        overlay = load_faa_nasr_overlay(str(data_dir))
        assert overlay is not None
        priv_list = overlay.get("private_airports")
        assert isinstance(priv_list, list)

        priv_by_icao = {p["icao"]: p for p in priv_list}
        assert set(priv_by_icao.keys()) == {"CA99", "88CA"}
        # Public, military, heliport, and closed entries must be excluded
        for excluded in ("KSQL", "MIL1", "HP99", "CL99"):
            assert excluded not in priv_by_icao

        ca99 = priv_by_icao["CA99"]
        assert ca99["is_private"] is True
        assert ca99["facility_type"] == "private"
        assert ca99["faa_reports_fuel"] is True
        assert "100LL" in ca99["faa_fuel_types"]

        ranch = priv_by_icao["88CA"]
        assert ranch["is_private"] is True
        assert ranch["facility_type"] == "private"
        assert ranch["faa_reports_fuel"] is False

        # Runways indexed cleanly for private airparks
        rwys_ca99 = overlay["runways_by_ident"].get("CA99") or overlay["runways_by_site"].get(ca99["site_no"])
        assert rwys_ca99 and rwys_ca99[0]["length"] == 4051
        rwys_88ca = overlay["runways_by_ident"].get("88CA") or overlay["runways_by_site"].get(ranch["site_no"])
        assert rwys_88ca and rwys_88ca[0]["length"] == 2800

    def test_public_catalog_unchanged_search_and_private_home_base(self, app, tmp_path, monkeypatch):
        """GET /api/airports stays public-only by default; /api/airports/search finds private airparks; home_airport accepts private codes."""
        env, restore = self._setup_isolated_env(tmp_path, monkeypatch)
        try:
            with app.app_context():
                client = app.test_client()

                # 1. Default GET /api/airports is strictly public-only
                r_pub = client.get("/api/airports")
                assert r_pub.status_code == 200
                pub_data = r_pub.get_json()
                assert "private_fueled_airports" not in pub_data
                pub_icaos = {a["icao"] for a in pub_data["airports"]}
                assert "KSQL" in pub_icaos
                assert "CA99" not in pub_icaos
                assert "88CA" not in pub_icaos

                # 2. Empty search returns empty list cleanly
                r_empty = client.get("/api/airports/search?q=")
                assert r_empty.status_code == 200
                assert r_empty.get_json()["results"] == []

                # 3. Search with include_private=1 (default) returns private airpark with is_private=True
                r_code = client.get("/api/airports/search?q=CA99&include_private=1")
                assert r_code.status_code == 200
                assert "max-age=60" in (r_code.headers.get("Cache-Control") or "")
                res_code = r_code.get_json()
                assert res_code["status"] == "ok"
                assert res_code["query"] == "CA99"
                assert len(res_code["results"]) == 1
                item = res_code["results"][0]
                assert item["icao"] == "CA99"
                assert item["is_private"] is True
                assert item["facility_type"] == "private"
                assert item["faa_reports_fuel"] is True
                assert item["longest_runway_ft"] == 4051
                assert item["paved"] is True

                # Name substring search also finds private airpark
                r_name = client.get("/api/airports/search?q=Sierra")
                assert r_name.status_code == 200
                assert any(x["icao"] == "CA99" and x["is_private"] is True for x in r_name.get_json()["results"])

                # Search with include_private=0 excludes private airparks
                r_no_priv = client.get("/api/airports/search?q=CA99&include_private=0")
                assert r_no_priv.status_code == 200
                assert r_no_priv.get_json()["results"] == []

                # 4. Private airpark can be saved as Home Airport in /api/account/preferences
                hdrs = {"CF-Connecting-IP": "198.51.100.51", "X-Requested-With": "XMLHttpRequest"}
                client.post(
                    "/api/auth/register",
                    json={"email": "airpark.owner@flyer.org", "password": "StrongPassword123!"},
                    headers=hdrs,
                )
                code = env["auth"].create_verification_code("airpark.owner@flyer.org", ip="198.51.100.51", purpose="verify")["code"]
                assert client.post(
                    "/api/auth/verify-code",
                    json={"email": "airpark.owner@flyer.org", "code": code},
                    headers=hdrs,
                ).status_code == 200

                r_pref = client.patch(
                    "/api/account/preferences",
                    json={"home_airport": "ca99"},
                    headers=hdrs,
                )
                assert r_pref.status_code == 200, r_pref.get_json()
                assert r_pref.get_json()["user"]["preferences"]["home_airport"] == "CA99"
        finally:
            restore()

    def test_single_private_airport_endpoint_enqueues_demand_warming(self, app, tmp_path, monkeypatch):
        """GET /api/airport/<PR_CODE> returns private airport details and enqueues demand warming."""
        env, restore = self._setup_isolated_env(tmp_path, monkeypatch)
        try:
            warmer = env["warmer"]
            assert warmer._pick_next_demand_target() is None

            with app.app_context():
                client = app.test_client()
                r = client.get("/api/airport/CA99")
                assert r.status_code == 200, r.get_json()
                apt = r.get_json()["airport"]
                assert apt["icao"] == "CA99"
                assert apt["is_private"] is True
                assert apt["facility_type"] == "private"
                assert apt["faa_reports_fuel"] is True
                assert any(rwy["length"] == 4051 for rwy in apt.get("runways", []))

                # Demand warming was automatically enqueued without blocking the response
                assert warmer._pick_next_demand_target() == "CA99"
        finally:
            restore()

    def test_crowdsourced_private_fuel_default_fbo_promotion_overlay_and_warmer_preservation(
        self, app, tmp_path, monkeypatch
    ):
        """FBO-less private airport report defaults to 'Airpark / Self-Serve', promotes on 2nd pilot confirmation, appears in include_private_fueled=1, and survives empty AirNav warmer sweep."""
        env, restore = self._setup_isolated_env(tmp_path, monkeypatch)
        try:
            auth = env["auth"]
            warmer = env["warmer"]
            an = env["airnav"]

            with app.app_context():
                hdr_a = {"CF-Connecting-IP": "198.51.100.61", "X-Requested-With": "XMLHttpRequest"}
                hdr_b = {"CF-Connecting-IP": "198.51.100.62", "X-Requested-With": "XMLHttpRequest"}
                c_a = app.test_client()
                c_b = app.test_client()
                c_anon = app.test_client()

                for cli, email, hdr in (
                    (c_a, "resident.one@airpark.org", hdr_a),
                    (c_b, "resident.two@airpark.org", hdr_b),
                ):
                    cli.post("/api/auth/register", json={"email": email, "password": "StrongPassword123!"}, headers=hdr)
                    vcode = auth.create_verification_code(email, ip=hdr["CF-Connecting-IP"], purpose="verify")["code"]
                    assert cli.post("/api/auth/verify-code", json={"email": email, "code": vcode}, headers=hdr).status_code == 200

                # 1. Pilot A reports fuel on FBO-less private airport 88CA with blank fbo_name -> defaults to "Airpark / Self-Serve"
                r_rep = c_a.post(
                    "/api/airports/88CA/report-price",
                    json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.15, "fbo_name": ""},
                    headers=hdr_a,
                )
                assert r_rep.status_code == 201, r_rep.get_json()
                rep_data = r_rep.get_json()
                assert rep_data["report"]["fbo_name"] == "Airpark / Self-Serve"
                assert rep_data["quarantined"] is True
                report_id = rep_data["report"]["id"]

                # While quarantined, NOT exposed in include_private_fueled=1
                r_pre_pf = c_anon.get("/api/airports?include_private_fueled=1")
                assert r_pre_pf.status_code == 200
                assert all(a["icao"] != "88CA" for a in r_pre_pf.get_json().get("private_fueled_airports", []))

                # 2. Pilot B confirms the quarantined report -> promoted live!
                r_conf = c_b.post(
                    f"/api/airports/88CA/quarantined-reports/{report_id}/confirm",
                    json={},
                    headers=hdr_b,
                )
                assert r_conf.status_code == 200, r_conf.get_json()
                conf_data = r_conf.get_json()
                assert conf_data["promoted"] is True
                assert conf_data["airport"]["best_price"] == 6.15
                assert conf_data["airport"]["fbos"][0]["name"] == "Airpark / Self-Serve"

                # 3. Appears in GET /api/airports?include_private_fueled=1, while default GET /api/airports stays public-only
                r_pub_plain = c_anon.get("/api/airports")
                assert r_pub_plain.status_code == 200
                assert "private_fueled_airports" not in r_pub_plain.get_json()
                assert all(a["icao"] != "88CA" for a in r_pub_plain.get_json()["airports"])

                r_pf = c_anon.get("/api/airports?include_private_fueled=1")
                assert r_pf.status_code == 200
                pf_list = r_pf.get_json().get("private_fueled_airports", [])
                pf_88 = next((a for a in pf_list if a["icao"] == "88CA"), None)
                assert pf_88 is not None
                assert pf_88["is_private"] is True
                assert pf_88["best_price"] == 6.15
                assert pf_88["has_pilot_reports"] is True

                # 4. Warmer receives empty AirNav result for 88CA -> MUST preserve crowdsourced pilot fuel and NOT flag no-fuel!
                monkeypatch.setattr(
                    an,
                    "fetch_local_fuel_prices",
                    lambda icao, **kwargs: {"airports": [], "from_cache": False},
                )
                warmer._warm_target("88CA", tier="demand_queue", update_schedule=False)
                assert "88CA" not in warmer.get_flagged_no_fuel_icaos()

                apt_after_warm = c_anon.get("/api/airport/88CA").get_json()["airport"]
                assert apt_after_warm["best_price"] == 6.15
                assert apt_after_warm.get("no_fuel_reported") is not True
                assert any(f.get("name") == "Airpark / Self-Serve" for f in apt_after_warm.get("fbos", []))

                r_pf_after = c_anon.get("/api/airports?include_private_fueled=1").get_json()
                assert any(a["icao"] == "88CA" and a["best_price"] == 6.15 for a in r_pf_after["private_fueled_airports"])

                # 5. Pilot-supplied custom club/co-op FBO name on another private airport is preserved verbatim
                r_custom = c_a.post(
                    "/api/airports/CA99/report-price",
                    json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 5.89, "fbo_name": "Sierra Aero Co-Op"},
                    headers=hdr_a,
                )
                assert r_custom.status_code == 201, r_custom.get_json()
                assert r_custom.get_json()["report"]["fbo_name"] == "Sierra Aero Co-Op"
        finally:
            restore()

    def test_warmer_private_fuel_rotation_does_not_starve_public_cells(self, tmp_path, monkeypatch):
        """AirNavCacheWarmer picks FAA-fuel private airparks every Nth run and on fallback without starving public spatial cells."""
        env, restore = self._setup_isolated_env(tmp_path, monkeypatch)
        try:
            guard = env["guard"]
            an = env["airnav"]
            warmer = env["warmer"]

            # 1. With stale public KSQL and runs_total=1 (not divisible by 5): picks public nationwide_grid!
            with guard._write_tx() as conn:
                guard._set_kv(conn, "warmer_runs", "1")
            target1, tier1 = warmer.pick_next_target()
            assert target1 == "KSQL"
            assert tier1 == "nationwide_grid"

            # 2. On runs_total=5 (divisible by private_fuel_every_n=5): interleaves FAA-fuel private CA99 (never non-fuel 88CA)
            with guard._write_tx() as conn:
                guard._set_kv(conn, "warmer_runs", "5")
            target5, tier5 = warmer.pick_next_target()
            assert target5 == "CA99"
            assert tier5 == "private_fuel_audit"

            # 3. Once public KSQL is fresh and runs_total=2: fallback still warms FAA-fuel private CA99 (not 88CA)
            an.save_to_cache("KSQL", {
                "icao": "KSQL",
                "faa": "SQL",
                "best_price": 6.95,
                "primary_fuel": "100LL",
                "fbos": [{"name": "SC Fuel", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.95}}}],
            })
            with guard._write_tx() as conn:
                guard._set_kv(conn, "warmer_runs", "2")
            target_fb, tier_fb = warmer.pick_next_target()
            assert target_fb == "CA99"
            assert tier_fb == "private_fuel_audit"
        finally:
            restore()


class TestCanadaExpansionPhaseF1:
    """Phase F1 (v4.9.0) tests for FX engine, Canadian airports, CAD/L pilot reports, and FBO CAD/L updates."""

    def test_fx_conversion_roundtrip_and_api_fx(self, app, client, tmp_path):
        """Verify CAD/L <-> USD/gal conversion round-trip, FXStore SQLite persistence, and GET /api/fx."""
        from aerofuel.fx import (
            DEFAULT_USD_CAD_RATE,
            FXStore,
            LITRES_PER_US_GAL,
            cad_per_litre_to_usd_per_gal,
            usd_per_gal_to_cad_per_litre,
        )

        # Pure conversion round-trip
        usd_gal = cad_per_litre_to_usd_per_gal(2.45, 1.38)
        assert abs(usd_gal - round((2.45 * LITRES_PER_US_GAL) / 1.38, 4)) < 1e-6
        back_cad_l = usd_per_gal_to_cad_per_litre(usd_gal, 1.38)
        assert abs(back_cad_l - 2.45) <= 0.002

        # FXStore persistence
        fx_db = str(tmp_path / "fx_test.db")
        store = FXStore(fx_db)
        fallback_snap = store.get_snapshot(allow_network=False)
        assert fallback_snap["usd_cad"] == DEFAULT_USD_CAD_RATE
        assert fallback_snap["litres_per_us_gal"] == LITRES_PER_US_GAL

        store.save_rate("FXUSDCAD", 1.4025, as_of="2026-12-30", source="bank_of_canada")
        store.clear_memory_cache()
        persisted_snap = store.get_snapshot(allow_network=False)
        assert persisted_snap["usd_cad"] == 1.4025
        assert persisted_snap["as_of"] == "2026-12-30"
        assert persisted_snap["source"] == "bank_of_canada"

        # GET /api/fx endpoint
        with app.app_context():
            resp = client.get("/api/fx")
            assert resp.status_code == 200
            assert "max-age=3600" in (resp.headers.get("Cache-Control") or "")
            data = resp.get_json()
            assert data["status"] == "ok"
            assert 0.80 <= float(data["usd_cad"]) <= 2.50
            assert abs(float(data["litres_per_us_gal"]) - LITRES_PER_US_GAL) < 1e-6

    def test_canadian_public_airports_catalog_lookup_and_search(self, app, client, monkeypatch):
        """Verify Canadian public airports (CYYJ, CYVR, CYTZ) exist in catalog, /api/airport/CYYJ skips AirNav demand warming, and /api/airports/search returns country='CA'."""
        from aerofuel import core, routes

        enqueued = []
        monkeypatch.setattr(routes.cache_warmer, "enqueue_demand", lambda icao: enqueued.append(icao))

        with app.app_context():
            for code in ("CYYJ", "CYVR", "CYTZ"):
                apt = core.find_catalog_airport(code, include_private=True)
                assert apt is not None, f"Expected Canadian airport {code} in catalog"
                assert apt.get("country") == "CA"

            r_apt = client.get("/api/airport/CYYJ")
            assert r_apt.status_code == 200, r_apt.get_json()
            apt_data = r_apt.get_json()["airport"]
            assert apt_data["icao"] == "CYYJ"
            assert apt_data["country"] == "CA"
            assert enqueued == []

            r_search = client.get("/api/airports/search?q=CYYJ")
            assert r_search.status_code == 200
            results = r_search.get_json()["results"]
            cyyj_res = next((r for r in results if r.get("icao") == "CYYJ"), None)
            assert cyyj_res is not None
            assert cyyj_res["country"] == "CA"

    def test_canadian_cad_l_pilot_report_submission_promotion_and_validation(self, app, tmp_path, monkeypatch):
        """Verify CAD/L pilot report on FBO-less Canadian airport converts to USD/gal, preserves native CAD/L fields, defaults FBO name, and rejects out-of-range CAD/L."""
        from aerofuel import core, fetch_fuel_data, routes
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.auth import AuthStore
        from aerofuel.cache_warmer import AirNavCacheWarmer
        from aerofuel.fbo_comments import FBOCommentStore
        from aerofuel.fbo_directory import FBODirectoryStore
        from aerofuel.fx import FXStore, cad_per_litre_to_usd_per_gal
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        data_dir = tmp_path / "ca_data"
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = str(data_dir / "aerofuel.db")

        monkeypatch.setattr(
            fetch_fuel_data,
            "build_dataset",
            lambda: [
                {
                    "icao": "CYYJ",
                    "faa": "CYYJ",
                    "name": "Victoria International Airport",
                    "city": "Victoria",
                    "state": "BC",
                    "country": "CA",
                    "lat": 48.6469,
                    "lon": -123.4258,
                    "facility_type": "public",
                    "is_private": False,
                    "faa_reports_fuel": False,
                    "no_fuel_reported": False,
                    "runway_length_ft": 6999,
                    "runways": [{"id": "09/27", "length": 6999, "surface": "Asphalt", "lighted": True}],
                    "fbos": [],
                }
            ],
        )

        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
        auth = AuthStore(db_path)
        pilots = PilotReportStore(db_path)
        intel = PriceIntelligenceStore(db_path)
        fbo_dir = FBODirectoryStore(db_path)
        fbo_comm = FBOCommentStore(db_path)
        warmer = AirNavCacheWarmer(airnav_client=an, data_dir=str(data_dir), enabled=True, home_airports=())
        fx_store = FXStore(db_path)
        fx_store.save_rate("FXUSDCAD", 1.38, as_of="2026-12-30", source="bank_of_canada")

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
        try:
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
                if hasattr(mod, "price_intel"):
                    monkeypatch.setattr(mod, "price_intel", intel)
                if hasattr(mod, "fbo_directory"):
                    monkeypatch.setattr(mod, "fbo_directory", fbo_dir)
                if hasattr(mod, "fbo_comments"):
                    monkeypatch.setattr(mod, "fbo_comments", fbo_comm)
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

            with app.app_context():
                hdr_a = {"CF-Connecting-IP": "198.51.100.81", "X-Requested-With": "XMLHttpRequest"}
                hdr_b = {"CF-Connecting-IP": "198.51.100.82", "X-Requested-With": "XMLHttpRequest"}
                c_a = app.test_client()
                c_b = app.test_client()
                c_anon = app.test_client()

                for cli, email, hdr in (
                    (c_a, "canuck.one@flybc.ca", hdr_a),
                    (c_b, "canuck.two@flybc.ca", hdr_b),
                ):
                    cli.post("/api/auth/register", json={"email": email, "password": "StrongPassword123!"}, headers=hdr)
                    vcode = auth.create_verification_code(email, ip=hdr["CF-Connecting-IP"], purpose="verify")["code"]
                    assert cli.post("/api/auth/verify-code", json={"email": email, "code": vcode}, headers=hdr).status_code == 200

                # Out-of-range CAD/L rejected with 400
                r_low = c_a.post(
                    "/api/airports/CYYJ/report-price",
                    json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 0.10, "currency": "CAD", "unit": "L"},
                    headers=hdr_a,
                )
                assert r_low.status_code == 400

                r_high = c_a.post(
                    "/api/airports/CYYJ/report-price",
                    json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 9.99, "currency": "CAD", "unit": "L"},
                    headers=hdr_a,
                )
                assert r_high.status_code == 400

                # Valid CAD/L report (2.45 CAD/L -> ~6.72 USD/gal @ 1.38)
                expected_usd = round(cad_per_litre_to_usd_per_gal(2.45, 1.38), 2)
                r_ok = c_a.post(
                    "/api/airports/CYYJ/report-price",
                    json={
                        "fuel_type": "100LL",
                        "service_type": "Self-Serve",
                        "price": 2.45,
                        "currency": "CAD",
                        "unit": "L",
                        "fbo_name": "",
                    },
                    headers=hdr_a,
                )
                assert r_ok.status_code == 201, r_ok.get_json()
                rep_json = r_ok.get_json()
                rep = rep_json["report"]
                assert rep["price"] == expected_usd
                assert rep["native_price"] == 2.45
                assert rep["native_currency"] == "CAD"
                assert rep["native_unit"] == "L"
                assert rep["fx_usd_cad"] == 1.38
                assert rep["fbo_name"] == "Local Fuel / Self-Serve"

                # Reporter's personalized airport view preserves native CAD/L on fuel dict
                fuel_obj = rep_json["airport"]["fbos"][0]["fuels"]["100LL_SS"]
                assert fuel_obj["price"] == expected_usd
                assert fuel_obj["native_price"] == 2.45
                assert fuel_obj["native_currency"] == "CAD"
                assert fuel_obj["native_unit"] == "L"

                # Second pilot confirms -> promoted live without enqueueing US AirNav demand warming
                r_conf = c_b.post(
                    f"/api/airports/CYYJ/quarantined-reports/{rep['id']}/confirm",
                    json={},
                    headers=hdr_b,
                )
                assert r_conf.status_code == 200, r_conf.get_json()
                assert r_conf.get_json()["promoted"] is True
                assert warmer._pick_next_demand_target() is None

                # Public GET /api/airport/CYYJ returns canonical USD/gal + preserved native CAD/L metadata
                r_pub = c_anon.get("/api/airport/CYYJ")
                assert r_pub.status_code == 200
                pub_apt = r_pub.get_json()["airport"]
                assert pub_apt["country"] == "CA"
                assert pub_apt["best_price"] == expected_usd
                pub_fuel = pub_apt["fbos"][0]["fuels"]["100LL_SS"]
                assert pub_fuel["native_price"] == 2.45
                assert pub_fuel["native_currency"] == "CAD"
                assert pub_fuel["native_unit"] == "L"
                assert pub_fuel["fx_usd_cad"] == 1.38

                # Tokenized FBO Direct Update Portal also accepts CAD/L seamlessly
                fbo_rec = fbo_dir.upsert_fbo(icao="CYYJ", name="Victoria Flying Club", email="fuel@vfc.ca")
                tok_info = fbo_dir.create_update_token(fbo_rec["id"])
                tok = tok_info["token"]

                # Out-of-range CAD/L rejected without consuming token
                r_fbo_bad = c_anon.post(
                    f"/fbo/update/{tok}",
                    json={"prices": [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 9.99, "currency": "CAD", "unit": "L"}]},
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_fbo_bad.status_code == 400

                r_fbo_ok = c_anon.post(
                    f"/fbo/update/{tok}",
                    json={
                        "currency": "CAD",
                        "unit": "L",
                        "prices": [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 2.50}],
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_fbo_ok.status_code == 200, r_fbo_ok.get_json()
                expected_fbo_usd = round(cad_per_litre_to_usd_per_gal(2.50, 1.38), 2)
                assert r_fbo_ok.get_json()["fbo"]["best_price"] == expected_fbo_usd
        finally:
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













