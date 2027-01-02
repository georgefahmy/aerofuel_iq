#!/usr/bin/env python3
"""
Phase 1 (v4.2.0) tests — Growth, Sharing, Offline PWA Polish & Set-and-Forget Operations:
  1A. Open Graph & Twitter Card meta tags, 1200x630 og-card.png, /sitemap.xml, & robots.txt Sitemap
  1B. Offline PWA Service Worker (/sw.js headers, scope, precache, stale-while-revalidate, network-only paths)
  1C. One-Tap GPS Locate Me control & Permissions-Policy geolocation=(self)
  1D. Automated daily online SQLite backup script (WAL-safe backup, PRAGMA quick_check, gzip, mirror, pruning)
  1E. Proactive circuit-breaker & FAA NASR admin alert emails with 12-hour cooldown throttling
"""

import gzip
import os
import sqlite3
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app
from aerofuel.airnav_client import AirNavClient
from aerofuel.airnav_guard import AirNavGuard
from aerofuel.cache_warmer import AirNavCacheWarmer

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestOpenGraphAndSitemap:
    def test_og_meta_tags_and_card_dimensions(self):
        og_path = os.path.join(PROJECT_ROOT, "static", "icons", "og-card.png")
        assert os.path.isfile(og_path)
        with open(og_path, "rb") as fh:
            hdr = fh.read(24)
        assert hdr[:8] == b"\x89PNG\r\n\x1a\n"
        width, height = struct.unpack(">II", hdr[16:24])
        assert (width, height) == (1200, 630)

        app.config["TESTING"] = True
        with app.test_client() as client:
            r = client.get("/")
            assert r.status_code == 200
            html = r.get_data(as_text=True)
            assert '<link rel="canonical" href="https://avgas-map.com/">' in html
            assert 'property="og:title"' in html
            assert 'property="og:description"' in html
            assert 'property="og:image" content="https://avgas-map.com/static/icons/og-card.png?v=4.14.0"' in html
            assert "tanker" not in html.lower()
            assert 'property="og:url" content="https://avgas-map.com/"' in html
            assert 'property="og:type" content="website"' in html
            assert 'name="twitter:card" content="summary_large_image"' in html

    def test_sitemap_xml_and_robots_reference(self):
        app.config["TESTING"] = True
        with app.test_client() as client:
            r_sm = client.get("/sitemap.xml")
            assert r_sm.status_code == 200
            assert "application/xml" in (r_sm.headers.get("Content-Type") or "")
            assert "max-age=86400" in (r_sm.headers.get("Cache-Control") or "")
            root = ET.fromstring(r_sm.data)
            locs = [el.text for el in root.iter() if el.tag.endswith("loc")]
            assert "https://avgas-map.com/" in locs

            r_rob = client.get("/robots.txt")
            assert r_rob.status_code == 200
            assert "Sitemap: https://avgas-map.com/sitemap.xml" in r_rob.get_data(as_text=True)


class TestServiceWorkerAndLocateMe:
    def test_sw_route_headers_and_caching_rules(self):
        app.config["TESTING"] = True
        with app.test_client() as client:
            r_sw = client.get("/sw.js")
            assert r_sw.status_code == 200
            assert "javascript" in (r_sw.headers.get("Content-Type") or "").lower()
            assert r_sw.headers.get("Service-Worker-Allowed") == "/"
            assert r_sw.headers.get("Cache-Control") == "no-cache"

            sw_js = r_sw.get_data(as_text=True)
            assert "4.14.0" in sw_js
            assert "/api/airports" in sw_js
            for sensitive in ("/api/auth/", "/api/account", "/api/admin/", "/api/feedback"):
                assert sensitive in sw_js
            assert "req.method !== 'GET'" in sw_js

            # Verify index.html includes location helper modal backdrop
            r_home = client.get("/")
            assert 'id="location-help-modal-backdrop"' in r_home.get_data(as_text=True)

            # Verify app.js registers /sw.js, wires Locate Me GPS button, two-pass fallback, and helper modal
            r_app_js = client.get("/static/js/app.js")
            assert r_app_js.status_code == 200
            app_js = r_app_js.get_data(as_text=True)
            assert "navigator.serviceWorker.register('/sw.js'" in app_js
            assert "btn-locate-me" in app_js
            assert "navigator.geolocation.getCurrentPosition" in app_js
            assert "openLocationHelpModal" in app_js
            assert "enableHighAccuracy: true" in app_js
            assert "enableHighAccuracy: false" in app_js
            assert "watchGeolocationPermission" in app_js
            assert "AEROFUEL_MAP_VIEW_V1" in app_js
            assert "loadSavedMapView" in app_js
            assert "saveMapViewState" in app_js
            assert "TANKER FULL" not in app_js
            assert "Optimal tankering" not in app_js
            assert "Tankering Planner" not in app_js
            assert "Tankering Router" not in app_js

    def test_permissions_policy_allows_same_origin_geolocation_only(self):
        app.config["TESTING"] = True
        with app.test_client() as client:
            r = client.get("/")
            assert r.status_code == 200
            pp = r.headers.get("Permissions-Policy") or ""
            assert "geolocation=(self)" in pp
            assert "camera=()" in pp
            assert "microphone=()" in pp
            assert "payment=()" in pp
            assert "usb=()" in pp


class TestOnlineSQLiteBackupScript:
    def test_backup_db_script_wal_snapshot_quick_check_mirror_and_prune(self, tmp_path):
        db_path = tmp_path / "aerofuel.db"
        ssd_dir = tmp_path / "ssd_backups"
        mirror_dir = tmp_path / "fahmycloud_backups"

        # Seed a real WAL-mode SQLite DB with uncommitted WAL activity
        conn = sqlite3.connect(str(db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE kv_state (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO kv_state (key, value) VALUES ('phase1_marker', 'ok_420')")
        conn.commit()
        # Keep WAL reader open while backup runs to simulate live Flask/Gunicorn traffic
        reader = sqlite3.connect(str(db_path))
        reader.execute("SELECT COUNT(*) FROM kv_state").fetchall()

        # Plant stale backups (>14 days old) in both SSD and mirror dirs to verify pruning
        ssd_dir.mkdir(parents=True, exist_ok=True)
        mirror_dir.mkdir(parents=True, exist_ok=True)
        old_ssd = ssd_dir / "aerofuel-20200101-000000Z.db.gz"
        old_mirror = mirror_dir / "aerofuel-20200101-000000Z.db.gz"
        old_ts = time.time() - 30 * 86400
        for p in (old_ssd, old_mirror):
            p.write_bytes(b"stale")
            os.utime(p, (old_ts, old_ts))

        script_path = os.path.join(PROJECT_ROOT, "deploy", "backup-db.sh")
        env = dict(os.environ)
        env.update({
            "AEROFUEL_DB_PATH": str(db_path),
            "AEROFUEL_BACKUP_DIR": str(ssd_dir),
            "AEROFUEL_MIRROR_BACKUP_DIR": str(mirror_dir),
            "AEROFUEL_BACKUP_RETENTION_DAYS": "14",
            "AEROFUEL_BACKUP_REQUIRE_MOUNTPOINTS": "0",
            "AEROFUEL_PYTHON_BIN": sys.executable,
        })
        try:
            proc = subprocess.run(
                ["bash", script_path],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        finally:
            reader.close()
            conn.close()

        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
        assert not old_ssd.exists()
        assert not old_mirror.exists()

        ssd_files = list(ssd_dir.glob("aerofuel-*.db.gz"))
        mirror_files = list(mirror_dir.glob("aerofuel-*.db.gz"))
        assert len(ssd_files) == 1
        assert len(mirror_files) == 1
        assert ssd_files[0].name == mirror_files[0].name

        # Decompress both snapshots and verify PRAGMA quick_check + row integrity
        for gz_path in (ssd_files[0], mirror_files[0]):
            restored = tmp_path / f"restored_{gz_path.parent.name}.db"
            with gzip.open(gz_path, "rb") as gzf:
                restored.write_bytes(gzf.read())
            rconn = sqlite3.connect(str(restored))
            try:
                assert rconn.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                row = rconn.execute(
                    "SELECT value FROM kv_state WHERE key = 'phase1_marker'"
                ).fetchone()
                assert row == ("ok_420",)
            finally:
                rconn.close()


class TestProactiveHealthAlerts:
    def test_circuit_breaker_alert_threshold_and_12h_cooldown(self, tmp_path, monkeypatch):
        db_path = str(tmp_path / "alerts.db")
        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        client_an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
        warmer = AirNavCacheWarmer(
            airnav_client=client_an,
            data_dir=str(tmp_path),
            enabled=True,
            home_airports=(),
            circuit_alert_after_seconds=7200,      # 2 hours
            health_alert_cooldown_seconds=43200,   # 12 hours
        )

        monkeypatch.setenv("SMTP_USER", "alerts@avgas-map.com")
        monkeypatch.setenv("SMTP_PASSWORD", "test-app-password")
        monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "owner@rv7flyer.org")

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

            def login(self, user, pwd):
                pass

            def send_message(self, msg):
                sent_messages.append(msg)

        import smtplib
        monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)

        t0 = 1_750_000_000.0
        # 1. Circuit opens at t0 -> records open_since, does NOT alert yet
        r1 = warmer._track_circuit_breaker_health(True, reason="HTTP 429", retry_after=900, now=t0)
        assert r1["open"] is True
        assert r1["alerted"] is False
        assert len(sent_messages) == 0

        # 2. Still open at t0 + 1h -> below 2h threshold, still no alert
        r2 = warmer._track_circuit_breaker_health(True, reason="HTTP 429", retry_after=900, now=t0 + 3600)
        assert r2["alerted"] is False
        assert len(sent_messages) == 0

        # 3. Still open at t0 + 2h + 5s -> triggers alert email!
        r3 = warmer._track_circuit_breaker_health(True, reason="HTTP 429", retry_after=900, now=t0 + 7205)
        assert r3["alerted"] is True
        assert len(sent_messages) == 1
        assert sent_messages[0]["To"] == "owner@rv7flyer.org"
        assert "circuit breaker open" in sent_messages[0]["Subject"].lower()

        # 4. Still open 1 hour later -> suppressed by 12-hour cooldown!
        r4 = warmer._track_circuit_breaker_health(True, reason="HTTP 429", retry_after=900, now=t0 + 10805)
        assert r4["alerted"] is False
        assert r4["alert"]["reason"] == "cooldown"
        assert len(sent_messages) == 1

        # 5. After 12-hour cooldown elapses -> sends a follow-up alert
        r5 = warmer._track_circuit_breaker_health(True, reason="HTTP 429", retry_after=900, now=t0 + 7205 + 43205)
        assert r5["alerted"] is True
        assert len(sent_messages) == 2

        # 6. Circuit closes -> clears warmer_circuit_open_since
        r6 = warmer._track_circuit_breaker_health(False, now=t0 + 7205 + 43500)
        assert r6["open"] is False
        st = warmer.get_status()
        assert st["circuit_open_since"] is None
        assert st["last_alert_kind"] == "circuit_breaker_open"

    def test_repeated_faa_nasr_failures_trigger_alert_and_reset_on_success(self, tmp_path, monkeypatch):
        import aerofuel.cache_warmer as cw_mod

        db_path = str(tmp_path / "nasr_alerts.db")
        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        client_an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
        warmer = AirNavCacheWarmer(
            airnav_client=client_an,
            data_dir=str(tmp_path),
            enabled=True,
            home_airports=(),
            nasr_alert_failure_threshold=3,
            health_alert_cooldown_seconds=43200,
        )

        alerts_sent = []
        monkeypatch.setattr(
            warmer,
            "_send_admin_health_alert",
            lambda kind, summary, detail="", now=None: (
                alerts_sent.append((kind, summary, detail)) or {"sent": True}
            ),
        )

        def fail_nasr(*args, **kwargs):
            raise RuntimeError("FAA CDN timeout")

        monkeypatch.setattr(cw_mod, "refresh_faa_nasr_if_due", fail_nasr)

        # Failures 1 and 2: below threshold
        warmer.maybe_refresh_faa_nasr(force=True)
        warmer.maybe_refresh_faa_nasr(force=True)
        assert len(alerts_sent) == 0

        # Failure 3: reaches threshold -> sends alert!
        warmer.maybe_refresh_faa_nasr(force=True)
        assert len(alerts_sent) == 1
        assert alerts_sent[0][0] == "faa_nasr_sync_failed"

        # Next check succeeds -> resets consecutive failure counter
        monkeypatch.setattr(
            cw_mod,
            "refresh_faa_nasr_if_due",
            lambda *a, **kw: {"checked": True, "updated": False, "effective_date": "2026-12-31"},
        )
        warmer.maybe_refresh_faa_nasr(force=True)
        conn = guard._connect()
        try:
            assert guard._get_kv(conn, "faa_nasr_consecutive_failures", "") == "0"
        finally:
            conn.close()


class TestExpandedAccountPreferences:
    def test_expanded_preferences_save_partial_merge_and_validation(self, tmp_path, monkeypatch):
        from aerofuel import core, routes
        from aerofuel.auth import AuthStore

        db_file = str(tmp_path / "prefs_test.db")
        t_auth = AuthStore(db_file)
        monkeypatch.setattr(core, "auth_store", t_auth)
        monkeypatch.setattr(routes, "auth_store", t_auth)
        routes._PREFS_USER_BUCKETS.clear()
        monkeypatch.delenv("SMTP_USER", raising=False)
        monkeypatch.delenv("SMTP_PASSWORD", raising=False)

        headers = {"CF-Connecting-IP": "198.51.100.77", "X-Requested-With": "XMLHttpRequest"}
        app.config["TESTING"] = True
        with app.test_client() as client:
            # Register & verify a pilot account
            r_reg = client.post(
                "/api/auth/register",
                json={"email": "rv7prefs@flyer.org", "password": "StrongPassword123!"},
                headers=headers,
            )
            assert r_reg.status_code in (200, 201)
            issued = t_auth.create_verification_code("rv7prefs@flyer.org", ip="198.51.100.77", purpose="verify")
            r_ver = client.post(
                "/api/auth/verify-code",
                json={"email": "rv7prefs@flyer.org", "code": issued["code"]},
                headers=headers,
            )
            assert r_ver.status_code == 200

            # 1. Save full expanded preferences (3-letter 'SQL' canonicalizes to 'KSQL')
            r_save = client.patch(
                "/api/account/preferences",
                json={
                    "home_airport": "sql",
                    "priority_fuel": "94UL",
                    "service_type": "self",
                    "min_runway": "3000",
                    "distance_unit": "mi",
                    "default_radius": 75,
                    "nearby_sort": "net_savings",
                    "fresh_only": True,
                    "show_eff_price_on_map": True,
                    "aircraft": {
                        "tas": 165,
                        "gph": 8.5,
                        "usableGal": 42,
                        "reserveMin": 45,
                        "buyGal": 28,
                        "opCostPerHr": 40,
                    },
                },
                headers=headers,
            )
            assert r_save.status_code == 200, r_save.get_json()
            u = r_save.get_json()["user"]
            assert u["priority_fuel"] == "94UL"
            prefs = u["preferences"]
            assert prefs["home_airport"] == "KSQL"
            assert prefs["service_type"] == "self"
            assert prefs["min_runway"] == "3000"
            assert prefs["distance_unit"] == "mi"
            assert prefs["default_radius"] == 75
            assert prefs["nearby_sort"] == "net_savings"
            assert prefs["fresh_only"] is True
            assert prefs["show_eff_price_on_map"] is True
            assert prefs["price_display"] == "usd_gal"
            assert prefs["aircraft"]["tas"] == 165

            # 2. Switch price_display to cad_l -> persists across /api/auth/me; invalid value rejected (400)
            r_cad = client.patch(
                "/api/account/preferences",
                json={"price_display": "cad_l"},
                headers=headers,
            )
            assert r_cad.status_code == 200, r_cad.get_json()
            assert r_cad.get_json()["user"]["preferences"]["price_display"] == "cad_l"

            r_me = client.get("/api/auth/me", headers=headers)
            assert r_me.status_code == 200
            assert r_me.get_json()["user"]["preferences"]["price_display"] == "cad_l"

            r_bad_pd = client.patch(
                "/api/account/preferences",
                json={"price_display": "eur_l"},
                headers=headers,
            )
            assert r_bad_pd.status_code == 400

            r_usd = client.patch(
                "/api/account/preferences",
                json={"price_display": "usd_gal"},
                headers=headers,
            )
            assert r_usd.status_code == 200
            assert r_usd.get_json()["user"]["preferences"]["price_display"] == "usd_gal"
            assert prefs["aircraft"]["gph"] == 8.5
            assert prefs["aircraft"]["buyGal"] == 28
            assert prefs["aircraft"]["opCostPerHr"] == 40

            # 2. Partial update (only priority_fuel) preserves all other stored preferences
            r_part = client.patch(
                "/api/account/preferences",
                json={"priority_fuel": "100LL"},
                headers=headers,
            )
            assert r_part.status_code == 200
            p2 = r_part.get_json()["user"]["preferences"]
            assert p2["priority_fuel"] == "100LL"
            assert p2["home_airport"] == "KSQL"
            assert p2["service_type"] == "self"
            assert p2["min_runway"] == "3000"
            assert p2["aircraft"]["tas"] == 165

            # 3. GET /api/auth/me returns persisted preferences for cross-device sync
            r_me = client.get("/api/auth/me")
            assert r_me.status_code == 200
            me_prefs = r_me.get_json()["user"]["preferences"]
            assert me_prefs["home_airport"] == "KSQL"
            assert me_prefs["min_runway"] == "3000"

            # 4. Invalid inputs rejected with 400
            assert client.patch("/api/account/preferences", json={"home_airport": "ZZZZ"}, headers=headers).status_code == 400
            assert client.patch("/api/account/preferences", json={"service_type": "invalid"}, headers=headers).status_code == 400
            assert client.patch("/api/account/preferences", json={"min_runway": "99999"}, headers=headers).status_code == 400
            assert client.patch("/api/account/preferences", json={"aircraft": {"tas": 9999}}, headers=headers).status_code == 400


class TestDedicatedWarmerAndAdminLockdown:
    def test_dedicated_worker_heartbeat_reported_when_web_warmer_disabled(self, tmp_path):
        """When web container sets AIRNAV_WARMER_ENABLED=0, a fresh worker heartbeat reports running=True & mode=dedicated_worker."""
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.cache_warmer import AirNavCacheWarmer

        db_path = str(tmp_path / "heartbeat_test.db")
        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)

        # Simulate web container (enabled=False) and separate avgas-warmer container (enabled=True)
        web_warmer = AirNavCacheWarmer(airnav_client=an, data_dir=str(tmp_path), enabled=False)
        worker_warmer = AirNavCacheWarmer(airnav_client=an, data_dir=str(tmp_path), enabled=True)

        # Before worker starts -> stopped
        st0 = web_warmer.get_status()
        assert st0["running"] is False
        assert st0["mode"] == "stopped"
        assert st0["enabled"] is False

        # Worker writes heartbeat -> web container sees dedicated_worker running
        worker_warmer.record_worker_heartbeat("dedicated_worker")
        st1 = web_warmer.get_status()
        assert st1["running"] is True
        assert st1["mode"] == "dedicated_worker"
        assert st1["enabled"] is True
        assert st1["worker_heartbeat_at"] is not None

        # Backdate heartbeat past 180s stale threshold -> drops back to stopped
        with guard._write_tx() as conn:
            guard._set_kv(conn, "warmer_worker_heartbeat_at", str(time.time() - 600.0))
        st2 = web_warmer.get_status()
        assert st2["running"] is False
        assert st2["mode"] == "stopped"

    def test_cross_process_sqlite_update_refreshes_summary_bundle(self, tmp_path, monkeypatch):
        """get_summary_catalog_bundle detects newer SQLite airnav_cache writes from avgas-warmer."""
        import json
        from aerofuel import core, fetch_fuel_data
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.fbo_directory import FBODirectoryStore
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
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
                    "fbos": [],
                }
            ],
        )
        db_path = str(data_dir / "aerofuel.db")
        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
        an.save_to_cache("KSQL", {
            "icao": "KSQL",
            "faa": "SQL",
            "best_price": 6.50,
            "primary_fuel": "100LL",
            "fbos": [{"name": "SC Fuel", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.50}}}],
        })

        orig_state = (
            core._catalog_cache,
            core._cached_directory,
            core._catalog_ident_index,
            core._summary_bytes_cache,
            core._summary_gzip_cache,
            core._summary_etag_cache,
            core._summary_cached_dir,
            core._summary_dirty,
            core._summary_built_at_cache_ts,
            core._summary_freshness_checked_at,
        )
        try:
            monkeypatch.setattr(core, "DATA_DIR", str(data_dir))
            monkeypatch.setattr(core, "airnav", an)
            monkeypatch.setattr(core, "fbo_directory", FBODirectoryStore(db_path))
            monkeypatch.setattr(core, "pilot_reports", PilotReportStore(db_path))
            monkeypatch.setattr(core, "price_intel", PriceIntelligenceStore(db_path))
            core._catalog_cache = None
            core._cached_directory = None
            core._catalog_ident_index = {}
            core._summary_bytes_cache = None
            core._summary_gzip_cache = None
            core._summary_etag_cache = None
            core._summary_cached_dir = None
            core._summary_dirty = True

            raw1, _, etag1 = core.get_summary_catalog_bundle(directory=str(data_dir), force_reload=False, allow_stale=False)
            assert json.loads(raw1)["airports"][0]["best_price"] == 6.50

            # Simulate separate avgas-warmer process writing a newer price to SQLite without calling invalidate_summary_cache
            an.save_to_cache("KSQL", {
                "icao": "KSQL",
                "faa": "SQL",
                "best_price": 6.25,
                "primary_fuel": "100LL",
                "fbos": [{"name": "SC Fuel", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.25}}}],
            })
            an.set_cache_timestamp("KSQL", core._summary_built_at_cache_ts + 60.0)
            # Advance poll window so freshness check runs immediately
            core._summary_freshness_checked_at = 0.0

            raw2, _, etag2 = core.get_summary_catalog_bundle(directory=str(data_dir), force_reload=False, allow_stale=False)
            assert etag2 != etag1
            assert json.loads(raw2)["airports"][0]["best_price"] == 6.25
        finally:
            (
                core._catalog_cache,
                core._cached_directory,
                core._catalog_ident_index,
                core._summary_bytes_cache,
                core._summary_gzip_cache,
                core._summary_etag_cache,
                core._summary_cached_dir,
                core._summary_dirty,
                core._summary_built_at_cache_ts,
                core._summary_freshness_checked_at,
            ) = orig_state

    def test_docker_compose_isolates_portless_avgas_warmer(self):
        """docker-compose.yml runs web container with AIRNAV_WARMER_ENABLED=0 and separate portless avgas-warmer."""
        compose = open(os.path.join(PROJECT_ROOT, "docker-compose.yml"), "r", encoding="utf-8").read()
        assert "AIRNAV_WARMER_ENABLED=0" in compose
        assert "avgas-warmer:" in compose
        assert "warmer_worker.py" in compose
        # Ensure avgas-warmer has no ports block (only aerofuel-iq exposes a port)
        warmer_section = compose.split("avgas-warmer:", 1)[1]
        assert "ports:" not in warmer_section
        assert "./data:/app/data" in warmer_section

    def test_legal_privacy_and_terms_modal_present_and_clean(self):
        """Index template and client JS ship Privacy Policy & Terms & Conditions native dialog inside Account modals."""
        app.config["TESTING"] = True
        with app.test_client() as client:
            r = client.get("/")
            assert r.status_code == 200
            html = r.get_data(as_text=True)
            assert '<dialog id="legal-modal-dialog" class="legal-dialog" closedby="any" aria-labelledby="legal-modal-title">' in html
            assert '<dialog id="report-submitted-dialog" class="legal-dialog report-notice-dialog" closedby="any" aria-labelledby="report-notice-title">' in html
            assert "Unsearched" not in html
            assert client.get("/apple-touch-icon.png").status_code == 200
            assert client.get("/apple-touch-icon-precomposed.png").status_code == 200
            for icon_path in (
                "/apple-touch-icon-120x120.png",
                "/apple-touch-icon-120x120-precomposed.png",
                "/apple-touch-icon-152x152.png",
                "/apple-touch-icon-152x152-precomposed.png",
                "/apple-touch-icon-167x167.png",
                "/apple-touch-icon-167x167-precomposed.png",
                "/apple-touch-icon-180x180.png",
                "/apple-touch-icon-180x180-precomposed.png",
            ):
                assert client.get(icon_path).status_code == 200
            sec_resp = client.get("/.well-known/security.txt")
            assert sec_resp.status_code == 200
            sec_body = sec_resp.get_data(as_text=True)
            assert "Contact: https://avgas-map.com/" in sec_body
            assert "@" not in sec_body
            sec_redir = client.get("/security.txt")
            assert sec_redir.status_code == 301
            assert sec_redir.headers.get("Location") == "/.well-known/security.txt"
            for meta_404 in ("/ads.txt", "/humans.txt", "/.well-known/ucp"):
                assert client.get(meta_404).status_code == 404
            assert ">Unknown " in html

        js = open(os.path.join(PROJECT_ROOT, "static", "js", "app.js"), "r", encoding="utf-8").read()
        assert "function openLegalModal(" in js
        assert "function openReportSubmittedModal(" in js
        assert "function getAnyFuelSummary(" in js
        assert "No Avgas Reported" in js
        assert "function renderPrivacyPolicyMarkup()" in js
        assert "function renderTermsMarkup()" in js
        assert 'data-open-legal="privacy"' in js
        assert 'data-open-legal="terms"' in js
        assert "14 CFR" in js
        assert "91.103" in js
        assert "Pilot Profile" in js and "Delete" in js
        assert "never transmitted to or stored on our servers" in js
        # Verify zero prohibited terminology in legal markup functions
        legal_slice = js[js.index("function renderPrivacyPolicyMarkup()"):js.index("// --- Help, Keyboard Shortcuts")]
        lower_slice = legal_slice.lower()
        assert "airnav" not in lower_slice
        assert "warmer" not in lower_slice
        assert "tanker" not in lower_slice

    def test_faa_no_fuel_preempted_and_pilot_report_quarantined_until_confirmed(self, tmp_path, monkeypatch):
        """Uncached FAA no-fuel airports default to no_fuel_reported=True; a single pilot report is quarantined (public still sees No Fuel) until a 2nd pilot confirms, while warmer is queued."""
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
        db_path = str(data_dir / "aerofuel.db")

        monkeypatch.setattr(
            fetch_fuel_data,
            "build_dataset",
            lambda: [
                {
                    "icao": "KNOF",
                    "faa": "NOF",
                    "name": "Rural Turf Strip",
                    "city": "Smalltown",
                    "state": "CA",
                    "country": "US",
                    "lat": 37.50,
                    "lon": -121.50,
                    "faa_reports_fuel": False,
                    "fbos": [],
                }
            ],
        )

        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
        auth = AuthStore(db_path)
        fbo_dir = FBODirectoryStore(db_path)
        fbo_comm = FBOCommentStore(db_path)
        pilots = PilotReportStore(db_path)
        intel = PriceIntelligenceStore(db_path)
        warmer = AirNavCacheWarmer(airnav_client=an, data_dir=str(data_dir), enabled=False)

        orig_state = (
            core._catalog_cache,
            core._cached_directory,
            core._catalog_ident_index,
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
            core._summary_bytes_cache = None
            core._summary_gzip_cache = None
            core._summary_etag_cache = None
            core._summary_cached_dir = None
            core._summary_dirty = True

            app.config["TESTING"] = True
            headers_a = {"CF-Connecting-IP": "198.51.100.88", "X-Requested-With": "XMLHttpRequest"}
            headers_b = {"CF-Connecting-IP": "198.51.100.89", "X-Requested-With": "XMLHttpRequest"}
            client_a = app.test_client()
            client_b = app.test_client()
            client_anon = app.test_client()

            # 1. Pre-emptively marked No Fuel before any pilot report
            r_pre = client_anon.get("/api/airport/KNOF")
            assert r_pre.status_code == 200
            apt_pre = r_pre.get_json()["airport"]
            assert apt_pre["no_fuel_reported"] is True
            assert apt_pre.get("best_price") is None
            assert warmer._pick_next_demand_target() is None

            # 2. Pilot A reports $6.45/gal on No Fuel airport -> QUARANTINED for safety + queued in warmer
            client_a.post(
                "/api/auth/register",
                json={"email": "discoverer@flyer.org", "password": "StrongPassword123!"},
                headers=headers_a,
            )
            issued_a = auth.create_verification_code("discoverer@flyer.org", ip="198.51.100.88", purpose="verify")
            assert client_a.post(
                "/api/auth/verify-code",
                json={"email": "discoverer@flyer.org", "code": issued_a["code"]},
                headers=headers_a,
            ).status_code == 200

            r_rep = client_a.post(
                "/api/airports/KNOF/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.45, "fbo_name": "County Pump"},
                headers=headers_a,
            )
            assert r_rep.status_code == 201, r_rep.get_json()
            rep_data = r_rep.get_json()
            assert rep_data["quarantined"] is True
            assert "No Fuel" in rep_data["message"]
            report_id = rep_data["report"]["id"]

            # Public anonymous visitors STILL see No Fuel (never misled into landing for unverified fuel!)
            # Per L4, quarantined reports do NOT enqueue demand until promoted to active.
            apt_pub = client_anon.get("/api/airport/KNOF").get_json()["airport"]
            assert apt_pub["no_fuel_reported"] is True
            assert apt_pub.get("best_price") is None
            assert warmer._pick_next_demand_target() is None

            # 3. Pilot B confirms the quarantined report -> PROMOTED live for everyone!
            client_b.post(
                "/api/auth/register",
                json={"email": "corroborator@flyer.org", "password": "StrongPassword123!"},
                headers=headers_b,
            )
            issued_b = auth.create_verification_code("corroborator@flyer.org", ip="198.51.100.89", purpose="verify")
            assert client_b.post(
                "/api/auth/verify-code",
                json={"email": "corroborator@flyer.org", "code": issued_b["code"]},
                headers=headers_b,
            ).status_code == 200

            r_conf = client_b.post(
                f"/api/airports/KNOF/quarantined-reports/{report_id}/confirm",
                json={},
                headers=headers_b,
            )
            assert r_conf.status_code == 200
            assert r_conf.get_json()["promoted"] is True
            assert warmer._pick_next_demand_target() == "KNOF"

            # Now public visitors see the verified $6.45 price and no_fuel_reported=False
            apt_after = client_anon.get("/api/airport/KNOF").get_json()["airport"]
            assert apt_after["no_fuel_reported"] is False
            assert apt_after["best_price"] == 6.45
        finally:
            (
                core._catalog_cache,
                core._cached_directory,
                core._catalog_ident_index,
                core._summary_bytes_cache,
                core._summary_gzip_cache,
                core._summary_etag_cache,
                core._summary_cached_dir,
                core._summary_dirty,
            ) = orig_state

    def test_fbo_comments_auth_privacy_delete_and_account_anonymization(self, tmp_path, monkeypatch):
        """Logged-in verified users can post/delete per-FBO comments; emails never leak; account delete anonymizes."""
        from aerofuel import core, routes
        from aerofuel.auth import AuthStore
        from aerofuel.fbo_comments import FBOCommentStore
        from aerofuel.fbo_directory import FBODirectoryStore

        db_path = str(tmp_path / "fbo_comments_test.db")
        auth = AuthStore(db_path)
        comm = FBOCommentStore(db_path, hourly_limit=10, dup_cooldown_seconds=0)
        fbo_dir = FBODirectoryStore(db_path)
        fbo_dir.upsert_fbo(icao="KSQL", name="San Carlos Flight Center")
        for mod in (core, routes):
            if hasattr(mod, "auth_store"):
                monkeypatch.setattr(mod, "auth_store", auth)
            if hasattr(mod, "fbo_comments"):
                monkeypatch.setattr(mod, "fbo_comments", comm)
            if hasattr(mod, "fbo_directory"):
                monkeypatch.setattr(mod, "fbo_directory", fbo_dir)
        monkeypatch.delenv("SMTP_USER", raising=False)
        monkeypatch.delenv("SMTP_PASSWORD", raising=False)
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "comm-admin-secret")

        app.config["TESTING"] = True
        hdr_a = {"CF-Connecting-IP": "198.51.100.91", "X-Requested-With": "XMLHttpRequest"}
        hdr_b = {"CF-Connecting-IP": "198.51.100.92", "X-Requested-With": "XMLHttpRequest"}
        hdr_adm = {"X-Auth-Proxy-Secret": "comm-admin-secret", "X-Auth-User-Role": "admin", "X-Requested-With": "XMLHttpRequest"}

        c_anon = app.test_client()
        c_a = app.test_client()
        c_b = app.test_client()

        # 1. Anonymous cannot post (401)
        r_anon_post = c_anon.post(
            "/api/airports/KSQL/fbo-comments",
            json={"fbo_name": "San Carlos Flight Center", "comment": "Great self-serve pump!"},
            headers=hdr_a,
        )
        assert r_anon_post.status_code == 401
        assert r_anon_post.get_json()["auth_required"] is True

        # 2. Register & verify Pilot A and Pilot B
        for client_x, email_x, hdr_x in (
            (c_a, "pilot.alpha@flyrv.org", hdr_a),
            (c_b, "pilot.bravo@flyrv.org", hdr_b),
        ):
            client_x.post("/api/auth/register", json={"email": email_x, "password": "StrongPassword123!"}, headers=hdr_x)
            code = auth.create_verification_code(email_x, ip=hdr_x["CF-Connecting-IP"], purpose="verify")["code"]
            assert client_x.post("/api/auth/verify-code", json={"email": email_x, "code": code}, headers=hdr_x).status_code == 200

        # 3. Pilot A posts 2 comments (HTML tags stripped; honeypot rejected; short text rejected)
        assert c_a.post(
            "/api/airports/KSQL/fbo-comments",
            json={"fbo_name": "San Carlos Flight Center", "comment": "ok"},
            headers=hdr_a,
        ).status_code == 400
        assert c_a.post(
            "/api/airports/KSQL/fbo-comments",
            json={"fbo_name": "San Carlos Flight Center", "comment": "Bot spam", "website": "http://spam"},
            headers=hdr_a,
        ).status_code == 400

        r_c1 = c_a.post(
            "/api/airports/KSQL/fbo-comments",
            json={"fbo_name": "San Carlos Flight Center", "comment": "<b>Self-serve</b> card reader works great; crew car available."},
            headers=hdr_a,
        )
        assert r_c1.status_code == 201
        c1 = r_c1.get_json()["comment"]
        assert c1["comment"] == "Self-serve card reader works great; crew car available."
        assert c1["is_mine"] is True
        assert c1["can_delete"] is True
        assert "pilot.alpha" not in r_c1.get_data(as_text=True)

        r_c2 = c_a.post(
            "/api/airports/KSQL/fbo-comments",
            json={"fbo_name": "San Carlos Flight Center", "comment": "No ramp fee with 10 gal purchase."},
            headers=hdr_a,
        )
        assert r_c2.status_code == 201
        c2_id = r_c2.get_json()["comment"]["id"]

        # 4. Anonymous & Pilot B can read comments without seeing Pilot A's email; Pilot B cannot delete Pilot A's comment
        r_pub = c_anon.get("/api/airports/KSQL/fbo-comments")
        assert r_pub.status_code == 200
        assert "pilot.alpha" not in r_pub.get_data(as_text=True)
        pub_list = r_pub.get_json()["comments_by_fbo"]["san carlos flight center"]
        assert len(pub_list) == 2
        assert all(item["is_mine"] is False and item["can_delete"] is False for item in pub_list)

        # Also included in GET /api/airport/KSQL
        r_apt = c_anon.get("/api/airport/KSQL")
        assert r_apt.status_code == 200
        assert len(r_apt.get_json()["fbo_comments"]["san carlos flight center"]) == 2

        assert c_b.delete(f"/api/airports/KSQL/fbo-comments/{c1['id']}", headers=hdr_b).status_code == 403

        # 5. Pilot A can see their comments in /api/account/profile and delete their own second comment; Admin can delete any comment
        prof_a = c_a.get("/api/account/profile").get_json()["activity"]
        assert prof_a["comments_total"] == 2
        assert len(prof_a["comments"]) == 2
        assert prof_a["comments"][0]["icao"] == "KSQL"
        assert c_a.delete(f"/api/airports/KSQL/fbo-comments/{c2_id}", headers=hdr_a).status_code == 200
        assert len(c_anon.get("/api/airports/KSQL/fbo-comments").get_json()["comments_by_fbo"]["san carlos flight center"]) == 1

        # 6. Deleting Pilot A's account anonymizes remaining comment instead of leaving PII
        r_del_acc = c_a.delete(
            "/api/account",
            json={"confirm": "DELETE", "currentPassword": "StrongPassword123!"},
            headers=hdr_a,
        )
        assert r_del_acc.status_code == 200
        import sqlite3
        conn = sqlite3.connect(db_path)
        row = conn.execute("SELECT user_id, user_email, status FROM fbo_comments WHERE id = ?", (c1["id"],)).fetchone()
        conn.close()
        assert row == (None, "", "active")

        # Admin moderation delete works cleanly
        assert c_anon.delete(f"/api/airports/KSQL/fbo-comments/{c1['id']}", headers=hdr_adm).status_code == 200
        assert c_anon.get("/api/airports/KSQL/fbo-comments").get_json()["total"] == 0

    def test_confirmation_resets_and_allows_reconfirm_when_price_changes(self, tmp_path, monkeypatch):
        """When an airport's fuel price changes (e.g. $7.21 -> $7.01), old confirmation clears and the same pilot can immediately confirm the new price."""
        from aerofuel import core, fetch_fuel_data, routes
        from aerofuel.airnav_client import AirNavClient
        from aerofuel.airnav_guard import AirNavGuard
        from aerofuel.fbo_comments import FBOCommentStore
        from aerofuel.fbo_directory import FBODirectoryStore
        from aerofuel.pilot_reports import PilotReportStore
        from aerofuel.price_intelligence import PriceIntelligenceStore

        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = str(data_dir / "aerofuel.db")

        monkeypatch.setattr(
            fetch_fuel_data,
            "build_dataset",
            lambda: [
                {
                    "icao": "KCVH",
                    "faa": "CVH",
                    "name": "Hollister Municipal Airport",
                    "city": "Hollister",
                    "state": "CA",
                    "country": "US",
                    "lat": 36.8933,
                    "lon": -121.4103,
                    "faa_reports_fuel": True,
                    "fbos": [],
                }
            ],
        )

        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
        fbo_dir = FBODirectoryStore(db_path)
        fbo_comm = FBOCommentStore(db_path)
        pilots = PilotReportStore(db_path)
        intel = PriceIntelligenceStore(db_path)

        an.save_to_cache("KCVH", {
            "icao": "KCVH",
            "faa": "CVH",
            "best_price": 7.21,
            "primary_fuel": "100LL",
            "last_updated": "2026-12-20",
            "fbos": [{
                "name": "Hollister Self Serve",
                "quote_date": "20-Dec",
                "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.21}},
            }],
        })

        orig_state = (
            core._catalog_cache,
            core._cached_directory,
            core._catalog_ident_index,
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
                    monkeypatch.setattr(mod, "fbo_directory", fbo_dir)
                if hasattr(mod, "fbo_comments"):
                    monkeypatch.setattr(mod, "fbo_comments", fbo_comm)
                if hasattr(mod, "pilot_reports"):
                    monkeypatch.setattr(mod, "pilot_reports", pilots)
                if hasattr(mod, "price_intel"):
                    monkeypatch.setattr(mod, "price_intel", intel)

            core._catalog_cache = None
            core._cached_directory = None
            core._catalog_ident_index = {}
            core._summary_bytes_cache = None
            core._summary_gzip_cache = None
            core._summary_etag_cache = None
            core._summary_cached_dir = None
            core._summary_dirty = True

            app.config["TESTING"] = True
            hdr = {"CF-Connecting-IP": "198.51.100.77", "X-Requested-With": "XMLHttpRequest"}
            with app.test_client() as client:
                # 1. Pilot confirms $7.21 -> confirmed_count=1, duplicate at same price ($7.21) rate-limited (429)
                r1 = client.post(
                    "/api/airports/KCVH/confirm-price",
                    json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 7.21},
                    headers=hdr,
                )
                assert r1.status_code == 201
                assert r1.get_json()["airport"]["confirm_count"] == 1
                assert r1.get_json()["airport"]["last_confirmed_at"] is not None

                r_dup = client.post(
                    "/api/airports/KCVH/confirm-price",
                    json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 7.21},
                    headers=hdr,
                )
                assert r_dup.status_code == 429

                # 2. Feed syncs new price $7.01 -> stale $7.21 confirmation immediately clears!
                core.update_stored_fuel_data([{
                    "icao": "KCVH",
                    "faa": "CVH",
                    "best_price": 7.01,
                    "primary_fuel": "100LL",
                    "last_updated": "2026-12-30",
                    "fbos": [{
                        "name": "Hollister Self Serve",
                        "quote_date": "30-Dec",
                        "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.01}},
                    }],
                }], directory=str(data_dir))

                apt_changed = client.get("/api/airport/KCVH").get_json()["airport"]
                assert apt_changed["best_price"] == 7.01
                assert apt_changed["confirm_count"] == 0
                assert apt_changed["last_confirmed_at"] is None

                hist_changed = client.get("/api/airports/KCVH/history").get_json()
                assert hist_changed["confirmations"]["confirm_count"] == 0
                assert hist_changed["confirmations"]["last_confirmed_at"] is None

                # 3. Same pilot/IP can IMMEDIATELY confirm the new $7.01 price (not blocked by old $7.21 cooldown!)
                r2 = client.post(
                    "/api/airports/KCVH/confirm-price",
                    json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 7.01},
                    headers=hdr,
                )
                assert r2.status_code == 201
                # Count only reflects confirmations for $7.01 (1, not 2!)
                assert r2.get_json()["confirmation"]["confirm_count"] == 1
                assert r2.get_json()["confirmation"]["confirmed_price"] == 7.01
                assert r2.get_json()["airport"]["confirm_count"] == 1
                assert r2.get_json()["airport"]["last_confirmed_at"] is not None
        finally:
            (
                core._catalog_cache,
                core._cached_directory,
                core._catalog_ident_index,
                core._summary_bytes_cache,
                core._summary_gzip_cache,
                core._summary_etag_cache,
                core._summary_cached_dir,
                core._summary_dirty,
            ) = orig_state


