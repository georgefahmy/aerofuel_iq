"""
Comprehensive security regression test suite for AvGas Map hardening.
Covers fail-closed admin gates, header/session admin auth, public payload minimization,
CSRF protection, trusted proxy IP resolution & log sanitization, confirm-price validation,
upstream route gating & local route rate limits, auth/OTP/session revocation hardening,
HTTP security headers & CSP, upstream TLS/SSRF/size bounds & FBO sanitization/atomic tokens,
and frontend/template/infra security hygiene.
"""

from __future__ import annotations

import glob
import io
import json
import os
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import urllib.error
import urllib.request

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from app import app as flask_app


class _FakeHTTPResponse:
    """Minimal urllib response double for offline security tests."""

    def __init__(self, body: bytes, headers=None, url: str = "https://www.airnav.com/airport/KSQL"):
        self._buf = io.BytesIO(body)
        self.headers = headers or {}
        self._url = url
        self.closed = False

    def read(self, size: int = -1):
        return self._buf.read(size)

    def geturl(self):
        return self._url

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _make_isolated_env(tmp_path, monkeypatch, *, airnav_seed=None, auth_kwargs=None):
    """Create a completely isolated SQLite + catalog + log environment on tmp_path."""
    import admin_insights
    from aerofuel import core, routes
    from aerofuel.airnav_client import AirNavClient
    from aerofuel.airnav_guard import AirNavGuard
    from aerofuel.auth import AuthStore
    from aerofuel.cache_warmer import AirNavCacheWarmer
    from aerofuel.fbo_directory import FBODirectoryStore
    from aerofuel.feedback import FeedbackStore
    from aerofuel.pilot_reports import PilotReportStore
    from aerofuel.price_intelligence import PriceIntelligenceStore

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "airports_catalog.json").write_text(
        json.dumps({
            "schema_version": "3.7.0",
            "total_airports": 3,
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
                    "runway_length_ft": 2621,
                    "runways": [{"id": "12/30", "length": 2621, "surface": "Asphalt"}],
                    "fbos": [],
                },
                {
                    "icao": "KPAO",
                    "faa": "PAO",
                    "name": "Palo Alto Airport",
                    "city": "Palo Alto",
                    "state": "CA",
                    "country": "US",
                    "lat": 37.4611,
                    "lon": -122.1150,
                    "elevation_ft": 7,
                    "runway_length_ft": 2443,
                    "runways": [{"id": "13/31", "length": 2443, "surface": "Asphalt"}],
                    "fbos": [],
                },
                {
                    "icao": "KDEN",
                    "faa": "DEN",
                    "name": "Denver International Airport",
                    "city": "Denver",
                    "state": "CO",
                    "country": "US",
                    "lat": 39.8561,
                    "lon": -104.6737,
                    "elevation_ft": 5434,
                    "runway_length_ft": 16000,
                    "runways": [{"id": "16R/34L", "length": 16000, "surface": "Concrete"}],
                    "fbos": [],
                },
            ],
        }),
        encoding="utf-8",
    )

    from app import scanner_shield
    scanner_shield.reset()
    routes._LOCAL_ROUTE_IP_BUCKETS.clear()
    routes._DETAIL_IP_BUCKETS.clear()
    routes._ADMIN_AUTH_FAIL_BUCKETS.clear()
    routes._PREFS_USER_BUCKETS.clear()
    routes._FBO_UPDATE_IP_BUCKETS.clear()

    db_path = str(data_dir / "aerofuel.db")
    log_path = str(data_dir / "aerofuel.log")

    from aerofuel.fbo_comments import FBOCommentStore

    guard = AirNavGuard(db_path=db_path, jitter_max=0.0, min_request_delay=0.0)
    airnav_c = AirNavClient(
        db_path=db_path,
        cache_ttl=259200,
        negative_cache_ttl=604800,
        refresh_cooldown=21600,
        request_delay=0.0,
        guard=guard,
    )
    auth = AuthStore(db_path, **(auth_kwargs or {"email_window_limit": 20, "ip_hourly_limit": 100}))
    fbo_dir = FBODirectoryStore(db_path)
    fbo_comm = FBOCommentStore(db_path)
    fb_store = FeedbackStore(db_path)
    pilot_rep = PilotReportStore(db_path)
    price_in = PriceIntelligenceStore(db_path)
    warmer = AirNavCacheWarmer(
        airnav_client=airnav_c,
        data_dir=str(data_dir),
        enabled=True,
        interval_seconds=600,
        stale_threshold_seconds=3600,
    )

    if airnav_seed:
        for icao, payload in airnav_seed.items():
            airnav_c.save_to_cache(icao, payload)

    for mod in (core, routes, admin_insights):
        if hasattr(mod, "auth_store"):
            monkeypatch.setattr(mod, "auth_store", auth)
        if hasattr(mod, "airnav"):
            monkeypatch.setattr(mod, "airnav", airnav_c)
        if hasattr(mod, "fbo_directory"):
            monkeypatch.setattr(mod, "fbo_directory", fbo_dir)
        if hasattr(mod, "fbo_comments"):
            monkeypatch.setattr(mod, "fbo_comments", fbo_comm)
        if hasattr(mod, "feedback_store"):
            monkeypatch.setattr(mod, "feedback_store", fb_store)
        if hasattr(mod, "pilot_reports"):
            monkeypatch.setattr(mod, "pilot_reports", pilot_rep)
        if hasattr(mod, "price_intel"):
            monkeypatch.setattr(mod, "price_intel", price_in)
        if hasattr(mod, "cache_warmer"):
            monkeypatch.setattr(mod, "cache_warmer", warmer)
        if hasattr(mod, "DB_PATH"):
            monkeypatch.setattr(mod, "DB_PATH", db_path)
        if hasattr(mod, "DATA_DIR"):
            monkeypatch.setattr(mod, "DATA_DIR", str(data_dir))

    monkeypatch.setattr(core, "_catalog_cache", None, raising=False)
    monkeypatch.setattr(core, "_cached_directory", None, raising=False)
    monkeypatch.setattr(core, "_summary_bytes_cache", None, raising=False)
    monkeypatch.setattr(core, "_summary_gzip_cache", None, raising=False)
    monkeypatch.setattr(core, "_summary_etag_cache", None, raising=False)
    monkeypatch.setattr(core, "_summary_dirty", True, raising=False)

    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASSWORD", raising=False)
    monkeypatch.delenv("PORTAL_PROXY_SECRET", raising=False)
    monkeypatch.delenv("AEROFUEL_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("AEROFUEL_DEV_LOG_CODES", raising=False)
    monkeypatch.delenv("TURNSTILE_SITE_KEY", raising=False)
    monkeypatch.delenv("TURNSTILE_SECRET", raising=False)
    monkeypatch.delenv("TURNSTILE_HOSTNAMES", raising=False)
    monkeypatch.delenv("TURNSTILE_REQUIRED", raising=False)

    monkeypatch.setitem(flask_app.config, "TESTING", True)
    monkeypatch.setitem(flask_app.config, "AEROFUEL_LOG_FILE", log_path)
    monkeypatch.setitem(flask_app.config, "SESSION_COOKIE_SECURE", False)
    monkeypatch.setattr(flask_app, "secret_key", "security-hardening-test-secret")

    return {
        "data_dir": data_dir,
        "db_path": db_path,
        "log_path": log_path,
        "auth": auth,
        "airnav": airnav_c,
        "guard": guard,
        "fbo_dir": fbo_dir,
        "pilot_reports": pilot_rep,
        "price_intel": price_in,
        "warmer": warmer,
    }


def _register_and_verify_user(client, log_path: str, email: str, password: str = "StrongPass123!"):
    """Helper to register and verify a pilot account via dev log OTP."""
    r_reg = client.post("/api/auth/register", json={"email": email, "password": password})
    assert r_reg.status_code == 200
    log_text = open(log_path, "r", encoding="utf-8").read()
    escaped = re.escape(email.lower())
    matches = re.findall(rf"DEV_VERIFY_CODE \| [^|\n]+ \| email={escaped} \| code=(\d{{6}})", log_text)
    assert matches, f"No DEV_VERIFY_CODE found for {email} in log"
    r_ver = client.post("/api/auth/verify-code", json={"email": email, "code": matches[-1]})
    assert r_ver.status_code == 200
    return r_ver.get_json()


@pytest.fixture
def app():
    flask_app.config["TESTING"] = True
    return flask_app


@pytest.fixture
def client(app):
    return app.test_client()


class TestAdminGatesAndAuthMechanisms:
    """Fail-closed admin gates, HTTP method restrictions, and query-param token rejection."""

    def test_sync_and_maintenance_endpoints_fail_closed_without_secrets(self, app, client, tmp_path, monkeypatch):
        """All maintenance/sync endpoints return 403 even when no admin secrets are configured."""
        _make_isolated_env(tmp_path, monkeypatch)
        with app.app_context():
            assert client.post("/api/airnav/sync", json={"icaos": ["KSQL"]}).status_code == 403
            assert client.post("/api/airnav/warmer/run").status_code == 403
            assert client.post("/api/faa-nasr/sync").status_code == 403
            assert client.post("/api/ourairports/sync").status_code == 403
            assert client.get("/api/fuel-prices").status_code == 404
            assert client.get("/admin/fbos").status_code == 403
            assert client.get("/api/admin/fbos").status_code == 403
            assert client.get("/api/admin/views").status_code == 403

    def test_ourairports_sync_rejects_get_with_405(self, app, client, tmp_path, monkeypatch):
        """GET /api/ourairports/sync is disallowed (POST-only -> 405)."""
        _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "sync-token")
        with app.app_context():
            r_pub = client.get("/api/ourairports/sync")
            assert r_pub.status_code == 405
            r_adm = client.get("/api/ourairports/sync", headers={"X-Admin-Token": "sync-token"})
            assert r_adm.status_code == 405

    def test_airnav_sync_caps_icaos_array_at_100(self, app, client, tmp_path, monkeypatch):
        """POST /api/airnav/sync rejects payloads with >100 ICAO entries."""
        _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "sync-token")
        with app.app_context():
            res = client.post(
                "/api/airnav/sync",
                json={"icaos": [f"K{i:03d}" for i in range(101)]},
                headers={"X-Admin-Token": "sync-token"},
            )
            assert res.status_code == 400
            assert "100" in res.get_json()["message"]

    def test_query_token_rejected_header_and_session_accepted(self, app, client, tmp_path, monkeypatch):
        """?token= query param is rejected on /admin/fbos and /api/admin/*; header/Bearer/session work."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "strict-header-secret")

        with app.app_context():
            # Query-string token must be rejected everywhere
            assert client.get("/admin/fbos?token=strict-header-secret").status_code == 403
            assert client.get("/api/admin/fbos?token=strict-header-secret").status_code == 403
            assert client.get("/api/admin/views?token=strict-header-secret").status_code == 403

            # X-Admin-Token header accepted
            assert client.get("/admin/fbos", headers={"X-Admin-Token": "strict-header-secret"}).status_code == 200
            assert client.get("/api/admin/fbos", headers={"X-Admin-Token": "strict-header-secret"}).status_code == 200

            # Authorization: Bearer header accepted
            assert client.get(
                "/api/admin/fbos",
                headers={"Authorization": "Bearer strict-header-secret"},
            ).status_code == 200

            # Verified admin session cookie accepted
            monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "geofahm@gmail.com")
            _register_and_verify_user(client, env["log_path"], "geofahm@gmail.com")
            assert client.get("/admin/fbos").status_code == 200
            assert client.get("/api/admin/fbos").status_code == 200
            assert client.get("/api/admin/views").status_code == 200


class TestPublicPayloadMinimization:
    """Verify public endpoints expose minimal non-sensitive fields and admins get full telemetry."""

    def test_airnav_health_and_ourairports_status_public_vs_admin(self, app, client, tmp_path, monkeypatch):
        """Public health/status responses omit internal telemetry; admins receive full details."""
        _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "telemetry-secret")
        admin_hdrs = {"X-Auth-Proxy-Secret": "telemetry-secret", "X-Auth-User-Role": "admin"}

        with app.app_context():
            # /api/airnav/health is admin-only (403 for anonymous visitors; full details for admins)
            pub_health = client.get("/api/airnav/health")
            assert pub_health.status_code == 403
            pub_h = pub_health.get_json()
            for sensitive in ("warmer", "service", "guard", "pilot_reports", "price_intelligence", "auth"):
                assert sensitive not in pub_h

            # /api/admin/airports/<icao>/refresh is also admin-only
            pub_ref = client.post("/api/admin/airports/KSQL/refresh", headers={"X-Requested-With": "XMLHttpRequest"})
            assert pub_ref.status_code == 403

            adm_health = client.get("/api/airnav/health", headers=admin_hdrs)
            assert adm_health.status_code == 200
            adm_h = adm_health.get_json()
            for expected in ("service", "guard", "pilot_reports", "price_intelligence", "auth", "cached_airports"):
                assert expected in adm_h

            # /api/ourairports/status public vs admin
            pub_status = client.get("/api/ourairports/status")
            assert pub_status.status_code == 200
            pub_s = pub_status.get_json()
            assert set(pub_s.keys()) == {
                "status",
                "nasr_effective_date",
                "total_airports",
            }
            for hidden in ("airports_csv_mtime", "service", "source_url", "nasr_active", "nasr_check_interval_hours"):
                assert hidden not in pub_s

            adm_status = client.get("/api/ourairports/status", headers=admin_hdrs)
            assert adm_status.status_code == 200
            adm_s = adm_status.get_json()
            assert "service" in adm_s
            assert "source_url" in adm_s
            assert "nasr_active" in adm_s
            assert "nasr_check_interval_hours" in adm_s

    def test_fuel_prices_reload_flag_and_auth_me_minimization(self, app, client, tmp_path, monkeypatch):
        """Verify /api/fuel-prices 404, GET /api/airports?reload=1 ignored (use POST reload), /api/auth/me omits smtp_configured for non-admins."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "min-admin-token")
        monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "admin.me@flyrv.org")
        admin_hdrs = {"X-Admin-Token": "min-admin-token"}

        with app.app_context():
            assert client.get("/api/fuel-prices").status_code == 404
            assert client.get("/api/fuel-prices", headers=admin_hdrs).status_code == 404

            r_base = client.get("/api/airports")
            etag = r_base.headers["ETag"]
            # GET ?reload=1 must NOT bypass ETag/304 or switch Cache-Control to no-store (even for admin)
            r_pub_reload = client.get("/api/airports?reload=1")
            assert r_pub_reload.status_code == 200
            assert "public, max-age=60" in r_pub_reload.headers.get("Cache-Control", "")
            assert client.get("/api/airports?reload=1", headers={"If-None-Match": etag}).status_code == 304
            assert client.get(
                "/api/airports?reload=1",
                headers={"If-None-Match": etag, **admin_hdrs},
            ).status_code == 304

            # Admin reload happens strictly via POST /api/admin/airports/reload
            assert client.post("/api/admin/airports/reload").status_code == 403
            r_adm_reload = client.post("/api/admin/airports/reload", headers=admin_hdrs)
            assert r_adm_reload.status_code == 200
            assert r_adm_reload.headers.get("Cache-Control") == "no-store, private"
            assert r_adm_reload.get_json()["reloaded"] is True

            # /api/auth/me omits smtp_configured when unauthenticated or regular pilot, includes only for admin
            me_anon = client.get("/api/auth/me").get_json()
            assert me_anon["authenticated"] is False
            assert "smtp_configured" not in me_anon

            _register_and_verify_user(client, env["log_path"], "pilot.me@flyrv.org")
            me_pilot = client.get("/api/auth/me").get_json()
            assert me_pilot["authenticated"] is True
            assert "smtp_configured" not in me_pilot

            client.post("/api/auth/logout")
            _register_and_verify_user(client, env["log_path"], "admin.me@flyrv.org")
            me_admin = client.get("/api/auth/me").get_json()
            assert me_admin["authenticated"] is True
            assert me_admin["user"]["is_admin"] is True
            assert "smtp_configured" in me_admin


class TestCSRFProtection:
    """Verify same-origin CSRF enforcement on mutating endpoints."""

    def test_cross_site_sec_fetch_site_and_origin_referer_rejected(self, app, client, tmp_path, monkeypatch):
        """Cross-site Sec-Fetch-Site, mismatched Origin, and mismatched Referer return 403."""
        env = _make_isolated_env(
            tmp_path,
            monkeypatch,
            airnav_seed={
                "KSQL": {
                    "icao": "KSQL",
                    "faa": "SQL",
                    "best_price": 6.50,
                    "primary_fuel": "100LL",
                    "fbos": [{"name": "SC Fuel", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.50}}}],
                }
            },
        )
        with app.app_context():
            _register_and_verify_user(client, env["log_path"], "csrf.pilot@flyrv.org")

            # Cross-site Sec-Fetch-Site blocked on mutating routes
            r1 = client.post(
                "/api/auth/logout",
                headers={"Sec-Fetch-Site": "cross-site"},
            )
            assert r1.status_code == 403

            r2 = client.patch(
                "/api/account/preferences",
                json={"priority_fuel": "94UL"},
                headers={"Sec-Fetch-Site": "same-site"},
            )
            assert r2.status_code == 403

            # Mismatched Origin blocked
            r3 = client.post(
                "/api/airports/KSQL/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.50},
                headers={"Origin": "https://evil.attacker.invalid"},
            )
            assert r3.status_code == 403

            # Mismatched Referer blocked
            r4 = client.patch(
                "/api/account/preferences",
                json={"priority_fuel": "94UL"},
                headers={"Referer": "https://evil.attacker.invalid/csrf.html"},
            )
            assert r4.status_code == 403

            # Same-origin Origin + Sec-Fetch-Site allowed
            r_ok = client.patch(
                "/api/account/preferences",
                json={"priority_fuel": "94UL"},
                headers={"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"},
            )
            assert r_ok.status_code == 200

    def test_csrf_requires_json_or_xrw_when_testing_false_and_allows_machine_auth(self, app, client, tmp_path, monkeypatch):
        """Outside TESTING, bare form POST without browser headers or X-Requested-With is blocked; machine auth works."""
        _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "machine-secret")
        monkeypatch.setitem(app.config, "TESTING", False)

        with app.app_context():
            # Bare form POST without Origin/Referer/Sec-Fetch-Site/X-Requested-With -> 403
            r_bare = client.post("/api/auth/logout", data={"x": "1"})
            assert r_bare.status_code == 403

            # Adding X-Requested-With header passes CSRF guard
            r_xrw = client.post(
                "/api/auth/logout",
                data={"x": "1"},
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert r_xrw.status_code == 200

            # Machine admin header auth bypasses browser CSRF even with cross-site header
            r_mach = client.post(
                "/api/admin/fbos",
                json={"icao": "KSQL", "name": "Machine FBO"},
                headers={"X-Admin-Token": "machine-secret", "Origin": "https://ci.internal.local"},
            )
            assert r_mach.status_code == 201


class TestTrustedProxyIPAndLogHardening:
    """Trusted proxy IP resolution, X-Forwarded-For spoof protection, and access log sanitization."""

    def test_spoofed_cf_connecting_ip_ignored_from_untrusted_peer(self, app, client, tmp_path, monkeypatch):
        """Untrusted REMOTE_ADDR cannot spoof CF-Connecting-IP even if X-Forwarded-For is set to 127.0.0.1."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        with app.app_context():
            # Untrusted direct TCP peer 203.0.113.5 tries to spoof CF-Connecting-IP and X-Forwarded-For
            res_untrusted = client.get(
                "/api/airport/KSQL",
                environ_base={"REMOTE_ADDR": "203.0.113.5"},
                headers={
                    "CF-Connecting-IP": "198.51.100.99",
                    "X-Forwarded-For": "127.0.0.1",
                },
            )
            assert res_untrusted.status_code == 200

            # Trusted peer 127.0.0.1 forwarding CF-Connecting-IP IS respected
            res_trusted = client.get(
                "/api/airport/KSQL",
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
                headers={"CF-Connecting-IP": "198.51.100.77"},
            )
            assert res_trusted.status_code == 200

            # Invalid CF-Connecting-IP from trusted peer falls back safely to 127.0.0.1
            res_invalid_cf = client.get(
                "/api/airport/KSQL",
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
                headers={"CF-Connecting-IP": "not-an-ip-address"},
            )
            assert res_invalid_cf.status_code == 200

        log_lines = open(env["log_path"], "r", encoding="utf-8").read().splitlines()
        assert any("ip=203.0.113.5 |" in ln for ln in log_lines)
        assert not any("ip=198.51.100.99 |" in ln for ln in log_lines)
        assert any("ip=198.51.100.77 |" in ln for ln in log_lines)
        assert any("ip=127.0.0.1 |" in ln for ln in log_lines)

    def test_access_log_redacts_sensitive_query_params_and_sanitizes_delimiters(self, app, client, tmp_path, monkeypatch):
        """Access logs redact token/code/password/secret/key query params and strip CR/LF/pipe delimiters."""
        from app import _sanitize_log_field

        env = _make_isolated_env(tmp_path, monkeypatch)
        assert "\r" not in _sanitize_log_field("foo\r\nbar|baz")
        assert "\n" not in _sanitize_log_field("foo\r\nbar|baz")
        assert "|" not in _sanitize_log_field("foo\r\nbar|baz")

        with app.app_context():
            client.get(
                "/api/airport/KSQL?token=supersecret&code=123456&password=pw1&secret=s1&key=k1&safe=ok",
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )
            client.get(
                "/api/airport/KSQL|FAKE|200",
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )

        log_text = open(env["log_path"], "r", encoding="utf-8").read()
        for leaked in ("supersecret", "123456", "pw1", "s1", "k1"):
            assert leaked not in log_text
        assert "token=REDACTED" in log_text
        assert "code=REDACTED" in log_text
        assert "password=REDACTED" in log_text
        assert "secret=REDACTED" in log_text
        assert "key=REDACTED" in log_text
        assert "safe=ok" in log_text

        # Pipe injection in path must not create extra pipe-delimited columns
        lines = [ln for ln in log_text.splitlines() if "FAKE" in ln]
        assert len(lines) == 1
        assert lines[0].count("|") == 4


class TestConfirmPriceAndUpstreamRouteGates:
    """Active published price verification on confirm-price and /api/airnav/route hardening."""

    def test_confirm_price_rejects_spoofed_and_accepts_active_published_price(self, app, client, tmp_path, monkeypatch):
        """confirm-price rejects mismatched or unpriced quotes with 400 and accepts matching published quotes."""
        _make_isolated_env(
            tmp_path,
            monkeypatch,
            airnav_seed={
                "KSQL": {
                    "icao": "KSQL",
                    "faa": "SQL",
                    "best_price": 7.10,
                    "primary_fuel": "100LL",
                    "fbos": [
                        {
                            "name": "SC Avgas",
                            "fuels": {
                                "100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.10},
                            },
                        }
                    ],
                }
            },
        )
        with app.app_context():
            # Airport with no active fuel quotes -> 400
            r_no_quote = client.post(
                "/api/airports/KPAO/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.50},
            )
            assert r_no_quote.status_code == 400

            # Spoofed/mismatched price -> 400
            r_spoof = client.post(
                "/api/airports/KSQL/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 3.50},
            )
            assert r_spoof.status_code == 400

            # Active published price -> 201
            r_ok = client.post(
                "/api/airports/KSQL/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 7.10},
                headers={"CF-Connecting-IP": "198.51.100.12"},
            )
            assert r_ok.status_code == 201
            assert r_ok.get_json()["confirmation"]["confirm_count"] == 1

    def test_route_source_airnav_gone_and_local_route_rate_limits(self, app, client, tmp_path, monkeypatch):
        """source=airnav returns 410 Gone (even for admins) with 0 upstream calls; local router enforces per-IP limit."""
        from aerofuel import routes

        _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "route-admin-secret")
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: calls.append(a))

        with app.app_context():
            # Legacy /api/airnav/route alias is removed (404); source=airnav returns 410 Gone on /api/route/plan
            assert client.get("/api/airnav/route?origin=KSQL&destination=KDEN&range=400&source=airnav").status_code == 404
            r_plan_get = client.get("/api/route/plan?origin=KSQL&destination=KDEN&source=airnav")
            assert r_plan_get.status_code == 410
            r_plan_post = client.post(
                "/api/route/plan",
                json={"origin": "KSQL", "destination": "KDEN", "source": "airnav"},
                headers={"X-Admin-Token": "route-admin-secret"},
            )
            assert r_plan_post.status_code == 410
            assert len(calls) == 0

            # Local router sliding-window per-IP throttle applies across GET and POST /api/route/plan
            routes._LOCAL_ROUTE_IP_BUCKETS.clear()
            monkeypatch.setattr(routes, "_LOCAL_ROUTE_IP_LIMIT", 2)
            monkeypatch.setattr(routes, "_LOCAL_ROUTE_WINDOW_SECONDS", 60)
            hdrs = {"CF-Connecting-IP": "198.51.100.200"}
            # First two attempts consume budget (regardless of 200/404 route result)
            r1 = client.get("/api/route/plan?origin=KSQL&destination=KPAO&range=400", headers=hdrs)
            r2 = client.post("/api/route/plan", json={"origin": "KSQL", "destination": "KPAO", "range": 400}, headers=hdrs)
            assert r1.status_code == 200
            assert r2.status_code == 200
            r3 = client.get("/api/route/plan?origin=KSQL&destination=KPAO&range=400", headers=hdrs)
            assert r3.status_code == 429
            assert int(r3.headers.get("Retry-After", "0")) >= 1
            routes._LOCAL_ROUTE_IP_BUCKETS.clear()


class TestAuthSecurityHardening:
    """OTP purpose isolation, forgot-password non-enumeration, session_version revocation, lockout, password max-len, dev-OTP fail-closed."""

    def test_otp_purpose_isolation_verify_vs_reset(self, app, client, tmp_path, monkeypatch):
        """Verify OTP cannot be used for password reset, and reset OTP cannot be used for verify-code."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        email = "purpose.pilot@flyrv.org"
        with app.app_context():
            # Register account (unverified) -> receives VERIFY code
            r_reg = client.post("/api/auth/register", json={"email": email, "password": "InitialPass1!"})
            assert r_reg.status_code == 200
            log_text = open(env["log_path"], "r", encoding="utf-8").read()
            verify_code = re.findall(rf"DEV_VERIFY_CODE \| [^|\n]+ \| email={re.escape(email)} \| code=(\d{{6}})", log_text)[-1]

            # Attempting to use verify_code on /api/auth/reset-password MUST fail
            r_cross_verify_as_reset = client.post(
                "/api/auth/reset-password",
                json={"email": email, "code": verify_code, "password": "NewPassword99!"},
            )
            assert r_cross_verify_as_reset.status_code == 400

            # Issue a RESET code via forgot-password while still unverified
            r_fg = client.post("/api/auth/forgot-password", json={"email": email})
            assert r_fg.status_code == 200
            log_text2 = open(env["log_path"], "r", encoding="utf-8").read()
            reset_code = re.findall(rf"DEV_RESET_CODE \| [^|\n]+ \| email={re.escape(email)} \| code=(\d{{6}})", log_text2)[-1]

            # Attempting to use reset_code on /api/auth/verify-code MUST fail
            r_cross_reset_as_verify = client.post("/api/auth/verify-code", json={"email": email, "code": reset_code})
            assert r_cross_reset_as_verify.status_code == 400

            # Using verify_code on /api/auth/verify-code succeeds
            r_ver_ok = client.post("/api/auth/verify-code", json={"email": email, "code": verify_code})
            assert r_ver_ok.status_code == 200
            assert client.post("/api/auth/logout").status_code == 200

            # Issue a fresh RESET code for the now-verified account
            r_fg2 = client.post("/api/auth/forgot-password", json={"email": email})
            assert r_fg2.status_code == 200
            log_text3 = open(env["log_path"], "r", encoding="utf-8").read()
            reset_code2 = re.findall(rf"DEV_RESET_CODE \| [^|\n]+ \| email={re.escape(email)} \| code=(\d{{6}})", log_text3)[-1]

            # Reset code still cannot be used on /api/auth/verify-code
            assert client.post("/api/auth/verify-code", json={"email": email, "code": reset_code2}).status_code == 400

            # Using reset_code2 on /api/auth/reset-password succeeds
            r_ok = client.post(
                "/api/auth/reset-password",
                json={"email": email, "code": reset_code2, "password": "NewPassword99!"},
            )
            assert r_ok.status_code == 200

    def test_forgot_password_generic_200_for_unknown_email(self, app, client, tmp_path, monkeypatch):
        """POST /api/auth/forgot-password returns generic 200 for unknown emails to prevent enumeration."""
        _make_isolated_env(tmp_path, monkeypatch)
        with app.app_context():
            res = client.post("/api/auth/forgot-password", json={"email": "doesnotexist@flyrv.org"})
            assert res.status_code == 200
            data = res.get_json()
            assert data["status"] == "ok"
            assert "If an account exists" in data["message"]

    def test_session_version_revocation_on_logout_password_change_and_reset(self, app, tmp_path, monkeypatch):
        """Session cookies are revoked server-side on logout, password change, and password reset (including admin_insights)."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "geofahm@gmail.com")
        admin_email = "geofahm@gmail.com"

        with app.app_context():
            client_a = app.test_client()
            client_b = app.test_client()

            # Verify admin on client_a and log in on client_b too
            _register_and_verify_user(client_a, env["log_path"], admin_email, password="AdminPass1!")
            r_b_login = client_b.post("/api/auth/login", json={"email": admin_email, "password": "AdminPass1!"})
            assert r_b_login.status_code == 200
            assert client_a.get("/api/admin/views").status_code == 200
            assert client_b.get("/api/admin/views").status_code == 200

            # 1. Password change on client_a revokes client_b (both _get_current_user & admin_insights), keeps client_a alive
            r_chg = client_a.post(
                "/api/account/password",
                json={"currentPassword": "AdminPass1!", "newPassword": "AdminPass2!"},
            )
            assert r_chg.status_code == 200
            assert client_a.get("/api/auth/me").get_json()["authenticated"] is True
            assert client_a.get("/api/admin/views").status_code == 200

            # client_b's stale cookie is now revoked on admin_insights AND /api/auth/me
            assert client_b.get("/api/admin/views").status_code == 403
            assert client_b.get("/api/auth/me").get_json()["authenticated"] is False

            # 2. Re-login client_b, then logout client_a -> bumps session_version and revokes client_b too
            assert client_b.post("/api/auth/login", json={"email": admin_email, "password": "AdminPass2!"}).status_code == 200
            assert client_b.get("/api/admin/views").status_code == 200
            assert client_a.post("/api/auth/logout").status_code == 200

            assert client_b.get("/api/admin/views").status_code == 403
            assert client_b.get("/api/account/profile").status_code == 401

            # 3. Login client_b, then reset password from client_a -> revokes client_b
            assert client_b.post("/api/auth/login", json={"email": admin_email, "password": "AdminPass2!"}).status_code == 200
            assert client_b.get("/api/auth/me").get_json()["authenticated"] is True

            assert client_a.post("/api/auth/forgot-password", json={"email": admin_email}).status_code == 200
            log_txt = open(env["log_path"], "r", encoding="utf-8").read()
            reset_code = re.findall(rf"DEV_RESET_CODE \| [^|\n]+ \| email={re.escape(admin_email)} \| code=(\d{{6}})", log_txt)[-1]
            assert client_a.post(
                "/api/auth/reset-password",
                json={"email": admin_email, "code": reset_code, "password": "AdminPass3!"},
            ).status_code == 200

            assert client_b.get("/api/auth/me").get_json()["authenticated"] is False
            assert client_b.get("/api/admin/views").status_code == 403

    def test_per_email_login_lockout_across_rotating_ips(self, app, client, tmp_path, monkeypatch):
        """Per-email login lockout triggers 429 + Retry-After even when attacker rotates source IPs."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        email = "lockout.pilot@flyrv.org"
        with app.app_context():
            _register_and_verify_user(client, env["log_path"], email, password="CorrectPass1!")
            assert client.post("/api/auth/logout").status_code == 200

            for i in range(10):
                res = client.post(
                    "/api/auth/login",
                    json={"email": email, "password": "WrongPassword9!"},
                    headers={"CF-Connecting-IP": f"198.51.100.{i + 1}"},
                )
                assert res.status_code == 401

            # 11th attempt from yet another IP hits per-email lockout (429)
            r_locked = client.post(
                "/api/auth/login",
                json={"email": email, "password": "CorrectPass1!"},
                headers={"CF-Connecting-IP": "198.51.100.99"},
            )
            assert r_locked.status_code == 429
            assert int(r_locked.headers.get("Retry-After", "0")) >= 1

    def test_password_max_length_guard_skips_scrypt_hashing(self, app, client, tmp_path, monkeypatch):
        """Oversized passwords (>128 chars) are rejected before invoking check_password_hash."""
        import aerofuel.auth as auth_mod

        env = _make_isolated_env(tmp_path, monkeypatch)
        email = "maxlen.pilot@flyrv.org"
        with app.app_context():
            _register_and_verify_user(client, env["log_path"], email, password="ValidPass123!")

            hash_calls = []
            orig_check = auth_mod.check_password_hash

            def spy_check(pwhash, pw):
                hash_calls.append(len(pw))
                return orig_check(pwhash, pw)

            monkeypatch.setattr(auth_mod, "check_password_hash", spy_check)

            oversized = "A" * 500
            # change_password with oversized currentPassword
            r_chg = client.post(
                "/api/account/password",
                json={"currentPassword": oversized, "newPassword": "AnotherValid1!"},
            )
            assert r_chg.status_code == 401

            # delete_account with oversized currentPassword
            r_del = client.delete(
                "/api/account",
                json={"confirm": "DELETE", "currentPassword": oversized},
            )
            assert r_del.status_code == 401

            # login with oversized password
            client.post("/api/auth/logout")
            r_login = client.post("/api/auth/login", json={"email": email, "password": oversized})
            assert r_login.status_code == 401

            # check_password_hash must never have been called with the oversized password
            assert hash_calls == []

    def test_dev_otp_logging_fails_closed_outside_testing_debug_and_dev_flag(self, app, client, tmp_path, monkeypatch):
        """Without SMTP and without TESTING/DEBUG/AEROFUEL_DEV_LOG_CODES=1, OTP endpoints fail closed with 503."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setitem(app.config, "TESTING", False)
        monkeypatch.setattr(app, "debug", False)
        monkeypatch.delenv("AEROFUEL_DEV_LOG_CODES", raising=False)

        with app.app_context():
            hdrs = {"X-Requested-With": "XMLHttpRequest"}
            r_req = client.post("/api/auth/request-code", json={"email": "prod.pilot@flyrv.org"}, headers=hdrs)
            assert r_req.status_code == 503
            r_reg = client.post(
                "/api/auth/register",
                json={"email": "prod2.pilot@flyrv.org", "password": "ValidPassword1!"},
                headers=hdrs,
            )
            assert r_reg.status_code == 503
            r_fg = client.post("/api/auth/forgot-password", json={"email": "prod.pilot@flyrv.org"}, headers=hdrs)
            assert r_fg.status_code == 503

            # No plaintext DEV_*_CODE written to log
            if os.path.exists(env["log_path"]):
                log_text = open(env["log_path"], "r", encoding="utf-8").read()
                assert "DEV_CODE_CODE" not in log_text
                assert "DEV_VERIFY_CODE" not in log_text
                assert "DEV_RESET_CODE" not in log_text

            # Explicitly setting AEROFUEL_DEV_LOG_CODES=1 enables local dev OTP logging
            monkeypatch.setenv("AEROFUEL_DEV_LOG_CODES", "1")
            r_dev = client.post(
                "/api/auth/register",
                json={"email": "dev.pilot@flyrv.org", "password": "ValidPassword1!"},
                headers=hdrs,
            )
            assert r_dev.status_code == 200
            assert r_dev.get_json()["dev_log_only"] is True
            assert "DEV_VERIFY_CODE" in open(env["log_path"], "r", encoding="utf-8").read()


class TestHTTPSecurityHeadersAndLimits:
    """HTTP security headers, CSP, Referrer-Policy, Cache-Control, /favicon.ico, and MAX_CONTENT_LENGTH."""

    def test_security_headers_csp_referrer_cache_control_and_favicon(self, app, client, tmp_path, monkeypatch):
        """Verify all security headers across public, HTML, admin, and tokenized FBO routes plus /favicon.ico."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "hdr-admin-token")
        admin_hdrs = {"X-Admin-Token": "hdr-admin-token"}

        fbo = env["fbo_dir"].upsert_fbo(icao="KSQL", name="Header Test FBO", email="hdr@ksql.org")
        tok = env["fbo_dir"].create_update_token(fbo["id"])["token"]

        with app.app_context():
            # Main dashboard HTML
            r_home = client.get("/")
            assert r_home.status_code == 200
            assert r_home.headers.get("X-Content-Type-Options") == "nosniff"
            assert r_home.headers.get("X-Frame-Options") == "DENY"
            assert r_home.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
            perm_policy = r_home.headers.get("Permissions-Policy") or ""
            assert "camera=()" in perm_policy
            assert "microphone=()" in perm_policy
            assert "geolocation=(self)" in perm_policy
            assert "payment=()" in perm_policy
            assert "usb=()" in perm_policy

            csp = r_home.headers.get("Content-Security-Policy") or ""
            assert "default-src 'self'" in csp
            assert "unpkg.com" not in csp
            assert "script-src 'self' https://challenges.cloudflare.com" in csp
            assert "frame-src https://challenges.cloudflare.com" in csp
            assert "object-src 'none'" in csp
            assert "frame-ancestors 'none'" in csp
            assert r_home.headers.get("Cross-Origin-Opener-Policy") == "same-origin"
            script_src_dir = next(
                (part.strip() for part in csp.split(";") if part.strip().startswith("script-src ")),
                "",
            )
            assert "'unsafe-inline'" not in script_src_dir
            assert "https://challenges.cloudflare.com" in script_src_dir
            frame_src_dir = next(
                (part.strip() for part in csp.split(";") if part.strip().startswith("frame-src ")),
                "",
            )
            assert frame_src_dir == "frame-src https://challenges.cloudflare.com"

            # Sensitive routes: no-referrer, strict CSP, noindex, geolocation=(), & Cache-Control: no-store, private
            r_admin = client.get("/admin/fbos", headers=admin_hdrs)
            assert r_admin.status_code == 200
            assert r_admin.headers.get("Referrer-Policy") == "no-referrer"
            assert r_admin.headers.get("Cache-Control") == "no-store, private"
            assert r_admin.headers.get("Pragma") == "no-cache"
            assert r_admin.headers.get("X-Robots-Tag") == "noindex, nofollow"
            assert r_admin.headers.get("Cross-Origin-Opener-Policy") == "same-origin"
            assert "geolocation=()" in (r_admin.headers.get("Permissions-Policy") or "")
            assert "geolocation=(self)" not in (r_admin.headers.get("Permissions-Policy") or "")
            admin_csp = r_admin.headers.get("Content-Security-Policy") or ""
            assert "script-src 'self';" in admin_csp
            assert "unpkg.com" not in admin_csp
            assert "challenges.cloudflare.com" not in admin_csp

            r_fbo = client.get(f"/fbo/update/{tok}")
            assert r_fbo.status_code == 200
            assert r_fbo.headers.get("Referrer-Policy") == "no-referrer"
            assert r_fbo.headers.get("Cache-Control") == "no-store, private"
            assert r_fbo.headers.get("X-Robots-Tag") == "noindex, nofollow"
            assert r_fbo.headers.get("Cross-Origin-Opener-Policy") == "same-origin"
            assert "geolocation=()" in (r_fbo.headers.get("Permissions-Policy") or "")
            fbo_csp = r_fbo.headers.get("Content-Security-Policy") or ""
            assert "script-src 'self';" in fbo_csp
            assert "unpkg.com" not in fbo_csp

            r_me = client.get("/api/auth/me")
            assert r_me.headers.get("Cache-Control") == "no-store, private"
            assert r_me.headers.get("X-Robots-Tag") == "noindex, nofollow"
            assert r_me.headers.get("Content-Security-Policy") == "default-src 'none'; frame-ancestors 'none'"

            # Direct static admin script is blocked (404)
            r_static_adm = client.get("/static/js/admin_fbos.js")
            assert r_static_adm.status_code == 404
            assert r_static_adm.headers.get("Cache-Control") == "no-store"

            r_admin_api = client.get("/api/admin/fbos", headers=admin_hdrs)
            assert r_admin_api.headers.get("Cache-Control") == "no-store, private"

            # HSTS emitted when SESSION_COOKIE_SECURE is enabled
            monkeypatch.setitem(app.config, "SESSION_COOKIE_SECURE", True)
            r_hsts = client.get("/api/health")
            assert "max-age=31536000" in (r_hsts.headers.get("Strict-Transport-Security") or "")

            # GET /favicon.ico serves our real icon without polluting access log
            r_fav = client.get("/favicon.ico")
            assert r_fav.status_code == 200
            assert "icon" in (r_fav.headers.get("Content-Type") or "").lower()
            assert len(r_fav.data) > 100
            if os.path.exists(env["log_path"]):
                assert "/favicon.ico" not in open(env["log_path"], "r", encoding="utf-8").read()

            # GET /manifest.webmanifest serves cleanly without polluting access log
            r_man = client.get("/manifest.webmanifest")
            assert r_man.status_code == 200
            assert "manifest+json" in (r_man.headers.get("Content-Type") or "").lower()
            if os.path.exists(env["log_path"]):
                assert "/manifest.webmanifest" not in open(env["log_path"], "r", encoding="utf-8").read()

    def test_max_content_length_returns_413(self, app, client, tmp_path, monkeypatch):
        """Request bodies exceeding MAX_CONTENT_LENGTH (256 KB) are rejected with 413."""
        _make_isolated_env(tmp_path, monkeypatch)
        assert app.config["MAX_CONTENT_LENGTH"] == 256 * 1024
        with app.app_context():
            oversized_body = "x" * (256 * 1024 + 1024)
            res = client.post(
                "/api/auth/request-code",
                data=json.dumps({"email": "a@b.org", "pad": oversized_body}),
                content_type="application/json",
            )
            assert res.status_code == 413


class TestUpstreamAndFBOHardening:
    """TLS fail-closed, SSRF host allowlisting, bounded downloads, FBO sanitization, atomic tokens, and outreach base_url."""

    def test_urlopen_tls_fails_closed_without_unverified_retry(self, monkeypatch):
        """_urlopen_with_ssl_fallback fails closed on SSL errors (1 call only, no silent unverified fallback) and loads CA certs."""
        from aerofuel.airnav_client import _get_ssl_context, _urlopen_with_ssl_fallback

        monkeypatch.delenv("AIRNAV_SSL_VERIFY", raising=False)
        ctx = _get_ssl_context(verify=True)
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is True
        assert ctx.cert_store_stats().get("x509_ca", 0) > 0

        calls = []

        def fake_urlopen(req, timeout=15, context=None):
            calls.append((req, context))
            raise urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed"))

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(urllib.error.URLError):
            _urlopen_with_ssl_fallback("https://www.airnav.com/airport/KSQL", timeout=5)

        assert len(calls) == 1
        assert calls[0][1] is not None
        assert calls[0][1].verify_mode == ssl.CERT_REQUIRED

    def test_validate_allowed_https_url_and_redirect_and_size_caps(self, tmp_path, monkeypatch):
        """validate_allowed_https_url, _AllowlistedRedirectHandler, _read_response_bounded, and download_file_atomic enforce strict bounds."""
        from aerofuel.airnav_client import (
            _AllowlistedRedirectHandler,
            _read_response_bounded,
            validate_allowed_https_url,
        )
        from aerofuel.fetch_fuel_data import ALLOWED_OURAIRPORTS_HOSTS, download_file_atomic

        allowed = ("www.airnav.com",)
        assert validate_allowed_https_url("https://www.airnav.com/airport/KSQL", allowed).startswith("https://www.airnav.com/")

        bad_urls = [
            "",
            "http://www.airnav.com/airport/KSQL",
            "file:///etc/passwd",
            "ftp://www.airnav.com/file",
            "https://evil.example/airport/KSQL",
            "https://www.airnav.com.evil.example/airport/KSQL",
            "https://user:pass@www.airnav.com/airport/KSQL",
            "https://www.airnav.com:8443/airport/KSQL",
            "https://www.airnav.com/airport/KSQL\r\nX-Injected: 1",
        ]
        for bad in bad_urls:
            with pytest.raises(ValueError):
                validate_allowed_https_url(bad, allowed)

        # Redirect handler blocks off-host and HTTP downgrade redirects
        redir = _AllowlistedRedirectHandler(allowed)
        req = urllib.request.Request("https://www.airnav.com/cgi-bin/fuelplan")
        with pytest.raises(ValueError):
            redir.redirect_request(req, None, 302, "Found", {}, "https://evil.example/steal")
        with pytest.raises(ValueError):
            redir.redirect_request(req, None, 302, "Found", {}, "http://www.airnav.com/downgrade")

        # Bounded reader rejects Content-Length > max_bytes and streamed > max_bytes
        with pytest.raises(ValueError):
            _read_response_bounded(_FakeHTTPResponse(b"small", headers={"Content-Length": "9999"}), max_bytes=100)
        with pytest.raises(ValueError):
            _read_response_bounded(_FakeHTTPResponse(b"A" * 200), max_bytes=100)
        assert _read_response_bounded(_FakeHTTPResponse(b"ok"), max_bytes=100) == b"ok"

        # download_file_atomic rejects disallowed host and oversized stream cleanly with no leftover file
        dest = tmp_path / "airports.csv"
        with pytest.raises(ValueError):
            download_file_atomic(
                "https://evil.example/airports.csv",
                str(dest),
                allowed_hosts=ALLOWED_OURAIRPORTS_HOSTS,
            )
        assert not dest.exists()

        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, *a, **kw: _FakeHTTPResponse(b"X" * 2048, url="https://davidmegginson.github.io/ourairports-data/airports.csv"),
        )
        with pytest.raises(ValueError):
            download_file_atomic(
                "https://davidmegginson.github.io/ourairports-data/airports.csv",
                str(dest),
                max_bytes=512,
                allowed_hosts=ALLOWED_OURAIRPORTS_HOSTS,
            )
        assert not dest.exists()

    def test_fbo_sanitization_website_validation_atomic_token_410_and_outreach_base_url(
        self, app, client, tmp_path, monkeypatch
    ):
        """FBO website rejects javascript:/data:, HTML tags are stripped, atomic token race returns 410, outreach rejects bad base_url."""
        from aerofuel.fbo_directory import _assert_no_header_crlf, sanitize_website

        env = _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "fbo-sec-token")
        admin_hdrs = {"X-Admin-Token": "fbo-sec-token"}

        # Strict website validation & CRLF header checks
        for bad_site in ("javascript:alert(1)", "data:text/html,<script>alert(1)</script>", "ftp://example.org"):
            with pytest.raises(ValueError):
                sanitize_website(bad_site, strict=True)
            assert sanitize_website(bad_site, strict=False) == ""

        with pytest.raises(ValueError):
            _assert_no_header_crlf("ok@example.org\r\nBcc: evil@attacker.org", "To")

        with app.app_context():
            # POST /api/admin/fbos rejects javascript: and data: websites with 400
            for bad_site in ("javascript:alert(1)", "data:text/html,hi"):
                r_bad = client.post(
                    "/api/admin/fbos",
                    headers=admin_hdrs,
                    json={"icao": "KSQL", "name": "Bad Site FBO", "website": bad_site},
                )
                assert r_bad.status_code == 400

            # HTML tags stripped on name, contact_name, brand, notes
            r_clean = client.post(
                "/api/admin/fbos",
                headers=admin_hdrs,
                json={
                    "icao": "KSQL",
                    "name": "<img src=x onerror=alert(1)>Wings Fuel",
                    "contact_name": "<b>Alex</b>",
                    "brand": "<script>x</script>Avfuel",
                    "notes": "<i>Open 24/7</i> <svg onload=alert(1)>",
                    "email": "ops@wingsfuel.org",
                    "website": "https://wingsfuel.org/rates",
                },
            )
            assert r_clean.status_code == 201
            fbo = r_clean.get_json()["fbo"]
            assert "<" not in fbo["name"] and ">" not in fbo["name"]
            assert "Wings Fuel" in fbo["name"]
            assert fbo["contact_name"] == "Alex"
            assert "<" not in fbo["brand"] and ">" not in fbo["brand"]
            assert "<" not in fbo["notes"] and ">" not in fbo["notes"]
            assert fbo["website"] == "https://wingsfuel.org/rates"

            # Outreach rejects untrusted base_url origins
            for bad_base in (
                "https://phishing.evil.example",
                "http://avgas-map.com",
                "https://user:pass@avgas-map.com",
                "javascript:alert(1)",
            ):
                r_out_bad = client.post(
                    f"/api/admin/fbos/{fbo['id']}/outreach",
                    headers=admin_hdrs,
                    json={"send": False, "include_update_link": True, "base_url": bad_base},
                )
                assert r_out_bad.status_code == 400

            # Canonical public URL and localhost are accepted
            r_out_ok = client.post(
                f"/api/admin/fbos/{fbo['id']}/outreach",
                headers=admin_hdrs,
                json={"send": False, "include_update_link": True, "base_url": "https://avgas-map.com"},
            )
            assert r_out_ok.status_code == 200
            assert r_out_ok.get_json()["update_url"].startswith("https://avgas-map.com/fbo/update/")

            r_out_local = client.post(
                f"/api/admin/fbos/{fbo['id']}/outreach",
                headers=admin_hdrs,
                json={"send": False, "include_update_link": True, "base_url": "http://127.0.0.1:5009"},
            )
            assert r_out_local.status_code == 200
            assert r_out_local.get_json()["update_url"].startswith("http://127.0.0.1:5009/fbo/update/")

            # Atomic single-use FBO token: direct consume_update_token() succeeds once, then False
            tok1 = env["fbo_dir"].create_update_token(fbo["id"])["token"]
            assert env["fbo_dir"].consume_update_token(tok1) is True
            assert env["fbo_dir"].consume_update_token(tok1) is False

            # Simulated TOCTOU race on POST /fbo/update/<token> returns 410 Gone and does not apply prices
            tok2 = env["fbo_dir"].create_update_token(fbo["id"])["token"]
            orig_resolve = env["fbo_dir"].resolve_update_token

            def racing_resolve(raw_tok):
                res = orig_resolve(raw_tok)
                # Another concurrent request wins the atomic UPDATE between resolve and consume
                env["fbo_dir"].consume_update_token(raw_tok)
                return res

            monkeypatch.setattr(env["fbo_dir"], "resolve_update_token", racing_resolve)
            r_race = client.post(
                f"/fbo/update/{tok2}",
                json={"prices": [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 5.55}]},
            )
            assert r_race.status_code == 410
            assert env["fbo_dir"].get_fbo(fbo["id"])["best_price"] is None

            # >20 price entries rejected with 400 without consuming token
            monkeypatch.setattr(env["fbo_dir"], "resolve_update_token", orig_resolve)
            tok3 = env["fbo_dir"].create_update_token(fbo["id"])["token"]
            too_many = [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.25}] * 21
            assert client.post(f"/fbo/update/{tok3}", json={"prices": too_many}).status_code == 400
            assert env["fbo_dir"].resolve_update_token(tok3) is not None


class TestFrontendTemplateAndInfraHygiene:
    """Static security checks across templates/*.html, static/js/*.js, and container/dependency config."""

    def test_templates_have_zero_inline_scripts_or_event_handlers(self):
        """All templates/*.html must have zero inline <script> blocks and zero inline on*= event handlers."""
        template_paths = sorted(glob.glob(os.path.join(PROJECT_ROOT, "templates", "*.html")))
        assert len(template_paths) >= 3

        for path in template_paths:
            html = open(path, "r", encoding="utf-8").read()
            rel = os.path.relpath(path, PROJECT_ROOT)

            scripts = re.findall(r"<script\b[^>]*>.*?</script>", html, flags=re.IGNORECASE | re.DOTALL)
            for tag in scripts:
                open_tag = tag.split(">", 1)[0]
                body = re.sub(r"^<script\b[^>]*>|</script>$", "", tag, flags=re.IGNORECASE | re.DOTALL).strip()
                assert re.search(r"\bsrc\s*=", open_tag, flags=re.IGNORECASE), f"Inline <script> without src in {rel}"
                assert body == "", f"Non-empty <script> body in {rel}"

            inline_handlers = re.findall(r"\bon[a-z]+\s*=", html, flags=re.IGNORECASE)
            assert inline_handlers == [], f"Inline event handlers in {rel}: {inline_handlers}"

            # Any target="_blank" link in templates must include noreferrer
            for anchor in re.findall(r"<a\b[^>]*target\s*=\s*['\"]_blank['\"][^>]*>", html, flags=re.IGNORECASE):
                assert "noreferrer" in anchor.lower(), f"target=_blank missing noreferrer in {rel}: {anchor}"

    def test_static_js_hygiene_and_syntax(self):
        """All static/js/*.js files pass syntax checks and omit ?token= and /api/airports?t=."""
        js_paths = sorted(glob.glob(os.path.join(PROJECT_ROOT, "static", "js", "*.js")))
        assert len(js_paths) >= 5
        node_bin = shutil.which("node")

        for path in js_paths:
            rel = os.path.relpath(path, PROJECT_ROOT)
            src = open(path, "r", encoding="utf-8").read()
            assert "?token=" not in src, f"Query-string ?token= found in {rel}"
            assert "/api/airports?t=" not in src, f"Cache-buster ?t= found in {rel}"
            if node_bin:
                res = subprocess.run([node_bin, "--check", path], capture_output=True, text=True)
                assert res.returncode == 0, f"JS syntax error in {rel}: {res.stderr}"

        app_js = open(os.path.join(PROJECT_ROOT, "static", "js", "app.js"), "r", encoding="utf-8").read()
        assert "function escHtml(" in app_js
        assert "function csvSafeCell(" in app_js
        assert "X-Requested-With" in app_js

    def test_container_and_dependency_hardening_invariants(self):
        """Dockerfile runs non-root with exec gunicorn, docker-compose hardens runtime, requirements.txt omits pytest."""
        dockerfile = open(os.path.join(PROJECT_ROOT, "Dockerfile"), "r", encoding="utf-8").read()
        assert "USER appuser" in dockerfile
        assert "exec gunicorn" in dockerfile

        compose = open(os.path.join(PROJECT_ROOT, "docker-compose.yml"), "r", encoding="utf-8").read()
        assert "cap_drop" in compose
        assert "no-new-privileges:true" in compose
        assert "read_only: true" in compose

        reqs = open(os.path.join(PROJECT_ROOT, "requirements.txt"), "r", encoding="utf-8").read()
        assert "pytest" not in reqs.lower()


class TestRobotsAndScannerShield:
    """Verify robots.txt policy and automated scanner probe throttling / log suppression."""

    def test_robots_txt_blocks_ai_scrapers_and_internal_paths(self, app, client):
        """GET /robots.txt disallows /api/, avoids leaking /admin/ or /fbo/, blocks AI scrapers, and is cacheable."""
        resp = client.get("/robots.txt")
        assert resp.status_code == 200
        assert "text/plain" in (resp.headers.get("Content-Type") or "")
        assert "max-age=86400" in (resp.headers.get("Cache-Control") or "")
        body = resp.data.decode("utf-8")
        assert "User-agent: GPTBot" in body
        assert "User-agent: ClaudeBot" in body
        assert "User-agent: CCBot" in body
        assert "Disallow: /api/" in body
        assert "Disallow: /admin/" not in body
        assert "Disallow: /fbo/" not in body
        assert "Allow: /" in body

    def test_scanner_shield_bans_recon_burst_and_suppresses_repeat_log_spam(self, app, client, tmp_path, monkeypatch):
        """External IP probing recon paths gets banned with 429 on 4th hit and stops spamming aerofuel.log."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        scanner_headers = {"CF-Connecting-IP": "34.40.36.121"}
        probes = [
            "/openapi.json",
            "/firebase-config.json",
            "/.vite/manifest.json",
            "/env.json",
            "/swagger.json",
            "/package.json",
            "/settings.json",
        ]
        statuses = [
            client.get(p, headers=scanner_headers, environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code
            for p in probes
        ]
        assert statuses[:3] == [404, 404, 404]
        assert statuses[3:] == [429, 429, 429, 429]

        # Banned IP is also blocked from normal endpoints with Retry-After until ban expires
        r_blocked = client.get("/api/airports", headers=scanner_headers, environ_base={"REMOTE_ADDR": "127.0.0.1"})
        assert r_blocked.status_code == 429
        assert int(r_blocked.headers.get("Retry-After", "0")) > 0

        # Another legitimate external IP is completely unaffected
        r_other = client.get(
            "/api/airports",
            headers={"CF-Connecting-IP": "198.51.100.42"},
            environ_base={"REMOTE_ADDR": "127.0.0.1"},
        )
        assert r_other.status_code == 200

        # Log file contains exactly one [SCANNER_BLOCK] entry and does NOT log the suppressed post-ban requests
        log_lines = open(env["log_path"], "r", encoding="utf-8").read().splitlines()
        block_lines = [ln for ln in log_lines if "[SCANNER_BLOCK]" in ln and "ip=34.40.36.121" in ln]
        assert len(block_lines) == 1
        assert not any("/swagger.json" in ln for ln in log_lines)
        assert not any("/package.json" in ln for ln in log_lines)
        assert not any("/settings.json" in ln for ln in log_lines)

    def test_scanner_shield_never_bans_loopback(self, app, client, tmp_path, monkeypatch):
        """Loopback requests (127.0.0.1) are exempt from scanner bans so local tools/tests never self-lock."""
        _make_isolated_env(tmp_path, monkeypatch)
        for p in ("/openapi.json", "/firebase-config.json", "/env.json", "/swagger.json", "/package.json"):
            r = client.get(p, environ_base={"REMOTE_ADDR": "127.0.0.1"})
            assert r.status_code == 404
        assert client.get("/api/airports", environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code == 200


class TestPhase1SecurityAuditRegressions:
    """Phase 1 security audit regression suite covering H1, H2, M1, M2, and M3."""

    def test_h1_cross_airport_corroboration_mismatch_sybil_blocks_honeypot_and_rate_limit(
        self, app, tmp_path, monkeypatch
    ):
        """H1: Atomic expected_icao zero-write check, IPv6 /64 + same-IP + Gmail alias Sybil blocks, honeypot, and 429 limit."""
        import sqlite3
        from aerofuel import core, routes
        from aerofuel.pilot_reports import PilotReportStore

        env = _make_isolated_env(tmp_path, monkeypatch)
        # Tight corroboration rate limit to exercise 429 path cleanly
        tight_pr = PilotReportStore(
            env["db_path"],
            ip_hourly_limit=50,
            dup_cooldown_seconds=0,
            corrob_ip_hourly_limit=2,
            corrob_user_hourly_limit=10,
        )
        monkeypatch.setattr(core, "pilot_reports", tight_pr)
        monkeypatch.setattr(routes, "pilot_reports", tight_pr)
        monkeypatch.setattr(routes, "evaluate_airnav_baseline", lambda *a, **k: None)

        with app.app_context():
            c_a = app.test_client()
            c_b = app.test_client()
            c_alias = app.test_client()
            c_googlemail = app.test_client()
            c_legit = app.test_client()

            _register_and_verify_user(c_a, env["log_path"], "rv7.pilot@gmail.com")
            _register_and_verify_user(c_b, env["log_path"], "second.pilot@flyrv.org")
            _register_and_verify_user(c_alias, env["log_path"], "rv7pilot+alt@gmail.com")
            _register_and_verify_user(c_googlemail, env["log_path"], "r.v.7.p.i.l.o.t+tag@googlemail.com")
            _register_and_verify_user(c_legit, env["log_path"], "independent.cfi@flyrv.org")

            # Pilot A submits quarantined report on KSQL from IPv6 /64 host ::1
            r_sub = c_a.post(
                "/api/airports/KSQL/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 5.89, "fbo_name": "SC Pump"},
                headers={"CF-Connecting-IP": "2001:db8:abcd:0012::1"},
            )
            assert r_sub.status_code == 201
            assert r_sub.get_json()["quarantined"] is True
            rep_id = r_sub.get_json()["report"]["id"]

            def _db_state(rid: int):
                conn = sqlite3.connect(env["db_path"])
                try:
                    st = conn.execute("SELECT status FROM pilot_reports WHERE id = ?", (rid,)).fetchone()[0]
                    cnt = conn.execute(
                        "SELECT COUNT(*) FROM pilot_report_corroborations WHERE report_id = ?", (rid,)
                    ).fetchone()[0]
                    return st, int(cnt)
                finally:
                    conn.close()

            # 1. Cross-airport (KPAO vs KSQL report_id) mismatch rejects atomically with ZERO DB writes
            r_wrong_apt = c_b.post(
                f"/api/airports/KPAO/quarantined-reports/{rep_id}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.51"},
            )
            assert r_wrong_apt.status_code == 400
            assert _db_state(rep_id) == ("quarantined", 0)

            # 2. Honeypot fields (website / _hp) rejected with 400 and zero DB writes
            assert c_b.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={"website": "https://spam.invalid"},
                headers={"CF-Connecting-IP": "198.51.100.52"},
            ).status_code == 400
            assert c_b.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={"_hp": "bot"},
                headers={"CF-Connecting-IP": "198.51.100.52"},
            ).status_code == 400
            assert _db_state(rep_id) == ("quarantined", 0)

            # 3. IPv6 /64 host-bit rotation from a second account rejected as same-IP self-corroboration
            r_ipv6_same_net = c_b.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={},
                headers={"CF-Connecting-IP": "2001:db8:abcd:0012::9999"},
            )
            assert r_ipv6_same_net.status_code == 400
            assert _db_state(rep_id) == ("quarantined", 0)

            # 4. Gmail +alias and dot-variant / googlemail.com accounts rejected even from distinct IPs
            r_alias = c_alias.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.61"},
            )
            assert r_alias.status_code == 400
            r_gm = c_googlemail.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.62"},
            )
            assert r_gm.status_code == 400
            assert _db_state(rep_id) == ("quarantined", 0)

            # 5. Same IPv4 address two-account self-corroboration also rejected
            r_sub2 = c_a.post(
                "/api/airports/KPAO/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.11, "fbo_name": "PAO Pump"},
                headers={"CF-Connecting-IP": "198.51.100.70"},
            )
            assert r_sub2.status_code == 201
            rep_id2 = r_sub2.get_json()["report"]["id"]
            r_ipv4_same = c_b.post(
                f"/api/airports/KPAO/quarantined-reports/{rep_id2}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.70"},
            )
            assert r_ipv4_same.status_code == 400
            assert _db_state(rep_id2) == ("quarantined", 0)

            # 6. Legitimate independent pilot on distinct IP succeeds; 3rd corroboration hits 429 + Retry-After
            r_sub3 = c_a.post(
                "/api/airports/KDEN/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 5.95, "fbo_name": "DEN Pump"},
                headers={"CF-Connecting-IP": "198.51.100.71"},
            )
            assert r_sub3.status_code == 201
            rep_id3 = r_sub3.get_json()["report"]["id"]

            r_ok1 = c_legit.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.80"},
            )
            assert r_ok1.status_code == 200
            assert r_ok1.get_json()["promoted"] is True

            r_ok2 = c_legit.post(
                f"/api/airports/KPAO/quarantined-reports/{rep_id2}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.80"},
            )
            assert r_ok2.status_code == 200
            assert r_ok2.get_json()["promoted"] is True

            r_rl = c_legit.post(
                f"/api/airports/KDEN/quarantined-reports/{rep_id3}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.80"},
            )
            assert r_rl.status_code == 429
            assert r_rl.get_json()["rate_limited"] is True
            assert int(r_rl.headers.get("Retry-After", "0")) >= 1

    def test_h2_kdf_outside_write_tx_skipped_on_invalid_or_limited_and_hmac_otps(
        self, app, client, tmp_path, monkeypatch
    ):
        """H2: KDF never runs inside BEGIN IMMEDIATE, skipped on rate-limited/invalid-OTP calls, and OTPs use hmac-sha256."""
        import sqlite3
        from contextlib import contextmanager
        import aerofuel.auth as auth_mod

        env = _make_isolated_env(
            tmp_path,
            monkeypatch,
            auth_kwargs={"email_window_limit": 2, "ip_hourly_limit": 100},
        )
        auth = env["auth"]

        tx_depth = {"n": 0}
        kdf_stats = {"gen": 0, "check": 0, "inside_tx": 0}

        orig_write_tx = auth._write_tx

        @contextmanager
        def spy_write_tx():
            tx_depth["n"] += 1
            try:
                with orig_write_tx() as conn:
                    yield conn
            finally:
                tx_depth["n"] -= 1

        orig_gen = auth_mod.generate_password_hash
        orig_chk = auth_mod.check_password_hash

        def spy_gen(*args, **kwargs):
            kdf_stats["gen"] += 1
            if tx_depth["n"] > 0:
                kdf_stats["inside_tx"] += 1
            return orig_gen(*args, **kwargs)

        def spy_chk(*args, **kwargs):
            kdf_stats["check"] += 1
            if tx_depth["n"] > 0:
                kdf_stats["inside_tx"] += 1
            return orig_chk(*args, **kwargs)

        monkeypatch.setattr(auth, "_write_tx", spy_write_tx)
        monkeypatch.setattr(auth_mod, "generate_password_hash", spy_gen)
        monkeypatch.setattr(auth_mod, "check_password_hash", spy_chk)

        with app.app_context():
            # 1. Rate-limited /api/auth/register MUST NOT invoke generate_password_hash
            email_rl = "kdf.limit@flyrv.org"
            assert client.post("/api/auth/register", json={"email": email_rl, "password": "StrongPass1!"}).status_code == 200
            assert client.post("/api/auth/register", json={"email": email_rl, "password": "StrongPass1!"}).status_code == 200
            gen_before = kdf_stats["gen"]
            r_rl = client.post("/api/auth/register", json={"email": email_rl, "password": "StrongPass1!"})
            assert r_rl.status_code == 429
            assert kdf_stats["gen"] == gen_before

            # 2. Verify user, then confirm invalid-OTP /api/auth/reset-password MUST NOT invoke generate_password_hash
            email_main = "kdf.main@flyrv.org"
            _register_and_verify_user(client, env["log_path"], email_main, password="StrongPass1!")
            assert client.post("/api/auth/logout").status_code == 200

            # Already-verified register attempt returns 409 without invoking generate_password_hash
            gen_before_dup = kdf_stats["gen"]
            assert client.post("/api/auth/register", json={"email": email_main, "password": "AnotherPass2!"}).status_code == 409
            assert kdf_stats["gen"] == gen_before_dup

            # Request reset code, then submit invalid OTP -> 400 and ZERO generate_password_hash calls
            assert client.post("/api/auth/forgot-password", json={"email": email_main}).status_code == 200
            log_txt = open(env["log_path"], "r", encoding="utf-8").read()
            reset_code = re.findall(
                rf"DEV_RESET_CODE \| [^|\n]+ \| email={re.escape(email_main)} \| code=(\d{{6}})", log_txt
            )[-1]
            wrong_code = "000000" if reset_code != "000000" else "999999"

            gen_before_bad_otp = kdf_stats["gen"]
            r_bad_reset = client.post(
                "/api/auth/reset-password",
                json={"email": email_main, "code": wrong_code, "password": "NewStrongPass2!"},
            )
            assert r_bad_reset.status_code == 400
            assert kdf_stats["gen"] == gen_before_bad_otp

            # Valid reset succeeds, login + password change + delete all run KDF outside BEGIN IMMEDIATE
            r_ok_reset = client.post(
                "/api/auth/reset-password",
                json={"email": email_main, "code": reset_code, "password": "NewStrongPass2!"},
            )
            assert r_ok_reset.status_code == 200
            assert client.post("/api/auth/logout").status_code == 200
            assert client.post("/api/auth/login", json={"email": email_main, "password": "NewStrongPass2!"}).status_code == 200
            assert client.post(
                "/api/account/password",
                json={"currentPassword": "NewStrongPass2!", "newPassword": "ChangedPass3!"},
            ).status_code == 200
            # Check stored OTP hashes before account deletion (which removes that user's OTP rows)
            conn = sqlite3.connect(env["db_path"])
            try:
                otp_hashes = [r[0] for r in conn.execute("SELECT code_hash FROM email_verification_codes").fetchall()]
                pw_hashes = [r[0] for r in conn.execute("SELECT password_hash FROM users WHERE password_hash != ''").fetchall()]
            finally:
                conn.close()
            assert len(otp_hashes) >= 4
            assert all(h.startswith("hmac-sha256:") for h in otp_hashes)
            assert not any(h.startswith("scrypt:") for h in otp_hashes)
            assert len(pw_hashes) >= 2
            assert all(h.startswith("scrypt:16384:8:1$") for h in pw_hashes)

            assert client.delete(
                "/api/account",
                json={"confirm": "DELETE", "currentPassword": "ChangedPass3!"},
            ).status_code == 200

            assert kdf_stats["gen"] > 0
            assert kdf_stats["check"] > 0
            assert kdf_stats["inside_tx"] == 0

    def test_m1_no_private_fbo_email_airnav_labels_or_outreach_metadata_in_public_and_self_service_responses(
        self, app, tmp_path, monkeypatch
    ):
        """M1: report-price, quarantined confirm, and /fbo/update/<token> never leak FBO emails, AirNav labels, or admin outreach fields."""
        import sqlite3
        from aerofuel import routes

        env = _make_isolated_env(tmp_path, monkeypatch)

        # Simulate legacy cached AirNav row containing private FBO email and raw 'AirNav' source/notes
        legacy_cached = {
            "icao": "KSQL",
            "faa": "SQL",
            "best_price": 7.25,
            "primary_fuel": "100LL",
            "source": "AirNav",
            "last_updated": "2026-12-30",
            "fetched_at": "2026-12-30T12:00:00Z",
            "fbos": [
                {
                    "name": "Rabbit Aviation AirNav",
                    "email": "legacy.secret@ksql.org",
                    "phone": "650-555-0101",
                    "notes": "AirNav reported full service",
                    "fuels": {
                        "100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.25},
                    },
                }
            ],
        }
        env["airnav"].save_to_cache("KSQL", legacy_cached)
        # Overwrite stored data_json directly in SQLite to simulate a legacy pre-hardening cached row with email
        conn = sqlite3.connect(env["db_path"])
        try:
            conn.execute(
                "UPDATE airnav_cache SET data_json = ? WHERE icao = ?",
                (json.dumps(legacy_cached), "KSQL"),
            )
            conn.commit()
        finally:
            conn.close()

        # Also seed FBO directory with private outreach metadata + a sibling FBO
        fbo_main = env["fbo_dir"].upsert_fbo(
            icao="KSQL",
            name="Rabbit Aviation",
            email="ops.private@ksql.org",
            contact_name="Private Manager",
            phone="650-555-0101",
            opt_out=True,
        )
        env["fbo_dir"].upsert_fbo(
            icao="KSQL",
            name="Sibling Aviation",
            email="sibling.secret@ksql.org",
            contact_name="Sibling Contact",
        )
        conn = sqlite3.connect(env["db_path"])
        try:
            conn.execute(
                "UPDATE fbos SET contact_count = 7, last_contacted_iso = '2026-12-01T00:00:00Z' WHERE id = ?",
                (fbo_main["id"],),
            )
            conn.commit()
        finally:
            conn.close()

        tok = env["fbo_dir"].create_update_token(fbo_main["id"])["token"]
        monkeypatch.setattr(routes, "evaluate_airnav_baseline", lambda *a, **k: None)

        with app.app_context():
            c1 = app.test_client()
            c2 = app.test_client()
            _register_and_verify_user(c1, env["log_path"], "m1.reporter@flyrv.org")
            _register_and_verify_user(c2, env["log_path"], "m1.confirmer@flyrv.org")

            # 1. Quarantined POST /api/airports/KSQL/report-price
            r_rep = c1.post(
                "/api/airports/KSQL/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.49, "fbo_name": "Rabbit Aviation"},
                headers={"CF-Connecting-IP": "198.51.100.91"},
            )
            assert r_rep.status_code == 201
            rep_body_txt = r_rep.get_data(as_text=True)
            for forbidden in ("legacy.secret@ksql.org", "ops.private@ksql.org", "sibling.secret@ksql.org", "AirNav"):
                assert forbidden not in rep_body_txt
            for fbo_item in r_rep.get_json()["airport"].get("fbos") or []:
                assert "email" not in {k.lower() for k in fbo_item.keys()}

            rep_id = r_rep.get_json()["report"]["id"]

            # 2. Confirm quarantined report -> promoted response also strips private emails and raw AirNav labels
            r_conf = c2.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.92"},
            )
            assert r_conf.status_code == 200
            conf_body_txt = r_conf.get_data(as_text=True)
            for forbidden in ("legacy.secret@ksql.org", "ops.private@ksql.org", "sibling.secret@ksql.org", "AirNav"):
                assert forbidden not in conf_body_txt
            for fbo_item in r_conf.get_json()["airport"].get("fbos") or []:
                assert "email" not in {k.lower() for k in fbo_item.keys()}

            # 3. POST /fbo/update/<token> returns ONLY minimal safe confirmation fields
            r_upd = c1.post(
                f"/fbo/update/{tok}",
                json={"prices": [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.35}]},
            )
            assert r_upd.status_code == 200
            upd_json = r_upd.get_json()
            assert upd_json["status"] == "ok"
            assert upd_json["fbo"]["id"] == fbo_main["id"]
            assert upd_json["fbo"]["icao"] == "KSQL"
            assert upd_json["fbo"]["name"] == "Rabbit Aviation"
            assert upd_json["fbo"]["best_price"] == 6.35
            assert "airport" not in upd_json
            for leaked_key in (
                "email",
                "contact_name",
                "contact_count",
                "last_contacted_iso",
                "last_contacted_at",
                "opt_out",
                "contact_checked_at",
                "contact_source",
            ):
                assert leaked_key not in upd_json["fbo"]
            upd_txt = r_upd.get_data(as_text=True)
            for forbidden in (
                "ops.private@ksql.org",
                "sibling.secret@ksql.org",
                "legacy.secret@ksql.org",
                "Private Manager",
                "Sibling Contact",
                "AirNav",
            ):
                assert forbidden not in upd_txt

    def test_m2_fbo_token_redacted_in_app_logs_gunicorn_logger_and_dockerfile(
        self, app, client, tmp_path, monkeypatch
    ):
        """M2: Raw /fbo/update/<token> never hits aerofuel.log or Gunicorn atoms; Dockerfile enables RedactingGunicornLogger."""
        from datetime import timedelta
        from types import SimpleNamespace
        from app import _redact_request_path
        from aerofuel.gunicorn_logger import RedactingGunicornLogger
        from gunicorn.config import Config

        env = _make_isolated_env(tmp_path, monkeypatch)
        fbo = env["fbo_dir"].upsert_fbo(icao="KSQL", name="Redaction FBO", email="red@ksql.org")
        raw_tok = env["fbo_dir"].create_update_token(fbo["id"])["token"]

        # 1. Pure path redaction checks
        assert _redact_request_path(f"/fbo/update/{raw_tok}") == "/fbo/update/[REDACTED]"
        assert _redact_request_path(f"/FBO/UPDATE/{raw_tok}/") == "/FBO/UPDATE/[REDACTED]/"
        assert _redact_request_path(f"/fbo/update//{raw_tok}") == "/fbo/update//[REDACTED]"
        assert _redact_request_path("/api/airport/KSQL") == "/api/airport/KSQL"
        assert _redact_request_path("/fbo/update/") == "/fbo/update/"

        # 2. Live GET & POST /fbo/update/<raw_tok> write [REDACTED] and NEVER raw_tok to aerofuel.log
        with app.app_context():
            assert client.get(f"/fbo/update/{raw_tok}").status_code == 200
            assert client.post(
                f"/fbo/update/{raw_tok}",
                json={"prices": [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.40}]},
            ).status_code == 200

        log_text = open(env["log_path"], "r", encoding="utf-8").read()
        assert raw_tok not in log_text
        assert "/fbo/update/[REDACTED]" in log_text

        # 3. RedactingGunicornLogger.atoms() redacts token path + sensitive query params + Referer
        g_logger = RedactingGunicornLogger(Config())
        environ = {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": f"/fbo/update/{raw_tok}",
            "QUERY_STRING": "token=tokSecret1&code=654321&secret=secVal2&password=pwVal3&key=keyVal4&safe=ok",
            "RAW_URI": f"/fbo/update/{raw_tok}?token=tokSecret1&code=654321&secret=secVal2&password=pwVal3&key=keyVal4&safe=ok",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_REFERER": f"https://avgas-map.com/fbo/update/{raw_tok}?token=refSecret5&safe=ok",
            "HTTP_USER_AGENT": "pytest-agent",
        }
        atoms = g_logger.atoms(
            SimpleNamespace(status="200 OK", headers=[], sent=128),
            SimpleNamespace(headers=[("Referer", environ["HTTP_REFERER"])]),
            environ,
            timedelta(milliseconds=5),
        )
        for key in ("U", "r", "q", "f", "{referer}i"):
            val = str(atoms.get(key, ""))
            for secret in (raw_tok, "tokSecret1", "654321", "secVal2", "pwVal3", "keyVal4", "refSecret5"):
                assert secret not in val, f"Secret {secret!r} leaked in Gunicorn atom {key!r}: {val!r}"
        assert "/fbo/update/[REDACTED]" in atoms["U"]
        assert "/fbo/update/[REDACTED]" in atoms["r"]
        assert "safe=ok" in atoms["q"]
        assert "REDACTED" in atoms["q"]

        # 4. Dockerfile configures --logger-class aerofuel.gunicorn_logger.RedactingGunicornLogger
        dockerfile = open(os.path.join(PROJECT_ROOT, "Dockerfile"), "r", encoding="utf-8").read()
        assert "--logger-class aerofuel.gunicorn_logger.RedactingGunicornLogger" in dockerfile

    def test_m3_request_code_no_user_creation_blocks_verified_and_admin_allows_unverified_once(
        self, app, tmp_path, monkeypatch
    ):
        """M3: /api/auth/request-code returns generic 200, never creates users, blocks verified/admin bypass, allows unverified resend once."""
        import sqlite3

        env = _make_isolated_env(tmp_path, monkeypatch)

        def _counts(email: str):
            conn = sqlite3.connect(env["db_path"])
            try:
                u = conn.execute("SELECT COUNT(*) FROM users WHERE email = ?", (email,)).fetchone()[0]
                c = conn.execute(
                    "SELECT COUNT(*) FROM email_verification_codes WHERE email = ?", (email,)
                ).fetchone()[0]
                return int(u), int(c)
            finally:
                conn.close()

        with app.app_context():
            c_anon = app.test_client()
            c_user = app.test_client()
            c_admin = app.test_client()

            # 1. Unknown email: generic 200, ZERO rows in users, ZERO verification codes issued
            r_unk = c_anon.post("/api/auth/request-code", json={"email": "never.registered@flyrv.org"})
            assert r_unk.status_code == 200
            assert r_unk.get_json()["status"] == "ok"
            assert "If an unverified account exists" in r_unk.get_json()["message"]
            assert _counts("never.registered@flyrv.org") == (0, 0)

            # 2. Unverified registered user CAN resend via request-code and verify ONCE
            u_email = "unverified.pilot@flyrv.org"
            assert c_user.post("/api/auth/register", json={"email": u_email, "password": "StrongPass1!"}).status_code == 200
            assert _counts(u_email) == (1, 1)

            r_resend = c_user.post("/api/auth/request-code", json={"email": u_email})
            assert r_resend.status_code == 200
            assert _counts(u_email) == (1, 2)

            log_txt = open(env["log_path"], "r", encoding="utf-8").read()
            resent_code = re.findall(
                rf"DEV_CODE_CODE \| [^|\n]+ \| email={re.escape(u_email)} \| code=(\d{{6}})", log_txt
            )[-1]
            r_ver = c_user.post("/api/auth/verify-code", json={"email": u_email, "code": resent_code})
            assert r_ver.status_code == 200
            assert r_ver.get_json()["authenticated"] is True
            assert c_user.post("/api/auth/logout").status_code == 200

            # Once verified, /api/auth/request-code returns generic 200 and issues ZERO new codes
            r_after = c_user.post("/api/auth/request-code", json={"email": u_email})
            assert r_after.status_code == 200
            assert "If an unverified account exists" in r_after.get_json()["message"]
            assert _counts(u_email) == (1, 2)

            # Even if a stray unused verify OTP exists for a verified user, verify-code MUST refuse login
            from aerofuel.auth import _hash_otp_code

            stray_code = "424242"
            conn = sqlite3.connect(env["db_path"])
            try:
                conn.execute(
                    "INSERT INTO email_verification_codes (email, code_hash, purpose, created_at, expires_at, attempts, used, ip_address) "
                    "VALUES (?, ?, 'verify', ?, ?, 0, 0, '127.0.0.1')",
                    (u_email, _hash_otp_code(stray_code, db_path=env["db_path"]), 1893456000.0, 2000000000.0),
                )
                conn.commit()
            finally:
                conn.close()
            r_bypass_user = c_user.post("/api/auth/verify-code", json={"email": u_email, "code": stray_code})
            assert r_bypass_user.status_code == 400
            assert c_user.get("/api/auth/me").get_json()["authenticated"] is False

            # 3. Unverified admin email can register -> resend -> verify ONCE, then is blocked from OTP login forever
            monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "geofahm@gmail.com")
            adm_email = "geofahm@gmail.com"
            assert c_admin.post("/api/auth/register", json={"email": adm_email, "password": "AdminStrong1!"}).status_code == 200
            assert c_admin.post("/api/auth/request-code", json={"email": adm_email}).status_code == 200
            assert _counts(adm_email) == (1, 2)
            log_txt2 = open(env["log_path"], "r", encoding="utf-8").read()
            adm_code = re.findall(
                rf"DEV_CODE_CODE \| [^|\n]+ \| email={re.escape(adm_email)} \| code=(\d{{6}})", log_txt2
            )[-1]
            r_adm_ver = c_admin.post("/api/auth/verify-code", json={"email": adm_email, "code": adm_code})
            assert r_adm_ver.status_code == 200
            assert r_adm_ver.get_json()["user"]["is_admin"] is True
            assert c_admin.post("/api/auth/logout").status_code == 200

            # Post-verification admin request-code issues ZERO new codes
            assert c_admin.post("/api/auth/request-code", json={"email": adm_email}).status_code == 200
            assert _counts(adm_email) == (1, 2)

            # Stray verify OTP cannot log into verified admin account
            conn = sqlite3.connect(env["db_path"])
            try:
                conn.execute(
                    "INSERT INTO email_verification_codes (email, code_hash, purpose, created_at, expires_at, attempts, used, ip_address) "
                    "VALUES (?, ?, 'verify', ?, ?, 0, 0, '127.0.0.1')",
                    (adm_email, _hash_otp_code("737373", db_path=env["db_path"]), 1893456000.0, 2000000000.0),
                )
                conn.commit()
            finally:
                conn.close()
            r_bypass_adm = c_admin.post("/api/auth/verify-code", json={"email": adm_email, "code": "737373"})
            assert r_bypass_adm.status_code == 400
            assert c_admin.get("/api/auth/me").get_json()["authenticated"] is False


class TestCloudflareTurnstileHardening:
    """Fail-closed Cloudflare Turnstile verification unit tests and 4 protected endpoint checks."""

    def _make_siteverify_response(self, payload_obj, status: int = 200):
        raw = json.dumps(payload_obj).encode("utf-8") if isinstance(payload_obj, (dict, list)) else payload_obj

        class _TurnstileHTTPResp(_FakeHTTPResponse):
            def __init__(self, body_bytes: bytes, status_code: int):
                super().__init__(body_bytes, url="https://challenges.cloudflare.com/turnstile/v0/siteverify")
                self.status = status_code

            def getcode(self):
                return self.status

        return _TurnstileHTTPResp(raw, status)

    def test_turnstile_unit_fail_closed_and_valid_verification(self, monkeypatch, caplog):
        """verify_turnstile_token fails closed on every error/mismatch condition and succeeds only on strict match."""
        import logging
        import urllib.parse
        from aerofuel.turnstile import (
            get_turnstile_hostnames,
            get_turnstile_site_key,
            is_turnstile_enabled,
            verify_turnstile_token,
        )

        # Disabled when env vars are unset
        for var in ("TURNSTILE_SITE_KEY", "TURNSTILE_SECRET", "TURNSTILE_HOSTNAMES", "TURNSTILE_REQUIRED"):
            monkeypatch.delenv(var, raising=False)
        assert is_turnstile_enabled() is False
        assert get_turnstile_site_key() == ""
        assert get_turnstile_hostnames() == set()
        assert verify_turnstile_token(None, "register") == (True, "disabled")

        # Enabled via TURNSTILE_REQUIRED=true with missing secret -> fail closed without network call
        monkeypatch.setenv("TURNSTILE_REQUIRED", "true")
        monkeypatch.setenv("TURNSTILE_HOSTNAMES", "avgas-map.com, www.avgas-map.com")
        calls = []
        monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: calls.append((a, kw)))
        assert is_turnstile_enabled() is True
        ok, reason = verify_turnstile_token("tok_abc", "register")
        assert ok is False and reason == "missing_secret"
        assert calls == []

        # Missing TURNSTILE_HOSTNAMES -> fail closed without network call
        monkeypatch.setenv("TURNSTILE_SECRET", "super-secret-turnstile-key-do-not-log")
        monkeypatch.delenv("TURNSTILE_HOSTNAMES", raising=False)
        ok, reason = verify_turnstile_token("tok_abc", "register")
        assert ok is False and reason == "missing_hostnames"
        assert calls == []

        # Configure full production env
        monkeypatch.setenv("TURNSTILE_SITE_KEY", "0x4AAAAAAA_test_sitekey")
        monkeypatch.setenv("TURNSTILE_HOSTNAMES", " AvGas-Map.com , www.avgas-map.com ")
        assert get_turnstile_site_key() == "0x4AAAAAAA_test_sitekey"
        assert get_turnstile_hostnames() == {"avgas-map.com", "www.avgas-map.com"}

        # Missing / empty / non-string / oversized (>2048) tokens -> fail closed with ZERO outbound calls
        for bad_tok in (None, "", "   ", 12345, ["tok"], "T" * 2049):
            ok, reason = verify_turnstile_token(bad_tok, "register")
            assert ok is False
        assert calls == []

        # Network error -> fail closed (siteverify_error) and never logs secret or raw token
        raw_tok = "raw-turnstile-token-secret-value-999"
        with caplog.at_level(logging.WARNING, logger="aerofuel.turnstile"):
            def _raise_net(*a, **kw):
                raise urllib.error.URLError("timed out")

            monkeypatch.setattr(urllib.request, "urlopen", _raise_net)
            ok, reason = verify_turnstile_token(raw_tok, "register", remote_ip="198.51.100.10")
            assert ok is False and reason == "siteverify_error"

            # Non-200 HTTP status -> fail closed
            monkeypatch.setattr(
                urllib.request,
                "urlopen",
                lambda *a, **kw: self._make_siteverify_response({"success": True}, status=502),
            )
            ok, reason = verify_turnstile_token(raw_tok, "register")
            assert ok is False and reason == "siteverify_error"

            # Malformed JSON -> fail closed
            monkeypatch.setattr(
                urllib.request,
                "urlopen",
                lambda *a, **kw: self._make_siteverify_response(b"{not-valid-json", status=200),
            )
            ok, reason = verify_turnstile_token(raw_tok, "register")
            assert ok is False and reason == "siteverify_error"

            # success: False -> fail closed
            monkeypatch.setattr(
                urllib.request,
                "urlopen",
                lambda *a, **kw: self._make_siteverify_response(
                    {"success": False, "error-codes": ["invalid-input-response"]}
                ),
            )
            ok, reason = verify_turnstile_token(raw_tok, "register")
            assert ok is False and reason == "verification_failed"

            # Replay rejection (timeout-or-duplicate) -> fail closed
            monkeypatch.setattr(
                urllib.request,
                "urlopen",
                lambda *a, **kw: self._make_siteverify_response(
                    {"success": False, "error-codes": ["timeout-or-duplicate"]}
                ),
            )
            ok, reason = verify_turnstile_token(raw_tok, "register")
            assert ok is False and reason == "timeout_or_duplicate"

            # Wrong action -> fail closed even if success=True and hostname valid
            monkeypatch.setattr(
                urllib.request,
                "urlopen",
                lambda *a, **kw: self._make_siteverify_response(
                    {"success": True, "action": "feedback", "hostname": "avgas-map.com"}
                ),
            )
            ok, reason = verify_turnstile_token(raw_tok, "register")
            assert ok is False and reason == "action_mismatch"

            # Wrong hostname -> fail closed even if success=True and action valid
            monkeypatch.setattr(
                urllib.request,
                "urlopen",
                lambda *a, **kw: self._make_siteverify_response(
                    {"success": True, "action": "register", "hostname": "evil.example.com"}
                ),
            )
            ok, reason = verify_turnstile_token(raw_tok, "register")
            assert ok is False and reason == "hostname_mismatch"

        # Secret and raw token MUST NEVER appear in logs
        assert "super-secret-turnstile-key-do-not-log" not in caplog.text
        assert raw_tok not in caplog.text

        # Valid verification + form encoding + remoteip forwarding (and omitting "unknown")
        seen_requests = []

        def _ok_urlopen(req, timeout=10.0, context=None):
            seen_requests.append((req, timeout, context))
            return self._make_siteverify_response(
                {"success": True, "action": "register", "hostname": "WWW.AVGAS-MAP.COM"}
            )

        monkeypatch.setattr(urllib.request, "urlopen", _ok_urlopen)
        ok, reason = verify_turnstile_token("  valid_tok_123  ", "register", remote_ip="198.51.100.44")
        assert ok is True and reason == "ok"
        req0, timeout0, ctx0 = seen_requests[-1]
        assert req0.full_url == "https://challenges.cloudflare.com/turnstile/v0/siteverify"
        assert req0.get_method() == "POST"
        assert timeout0 == 10.0
        assert ctx0 is not None and ctx0.verify_mode == ssl.CERT_REQUIRED
        parsed_body = urllib.parse.parse_qs(req0.data.decode("utf-8"))
        assert parsed_body == {
            "secret": ["super-secret-turnstile-key-do-not-log"],
            "response": ["valid_tok_123"],
            "remoteip": ["198.51.100.44"],
        }

        # remote_ip="unknown" is omitted from form body
        ok2, _ = verify_turnstile_token("valid_tok_456", "register", remote_ip="unknown")
        assert ok2 is True
        parsed_body2 = urllib.parse.parse_qs(seen_requests[-1][0].data.decode("utf-8"))
        assert "remoteip" not in parsed_body2

    def test_protected_routes_enforce_exact_turnstile_actions_and_cf_ip_before_side_effects(
        self, app, client, tmp_path, monkeypatch
    ):
        """All 4 public write/SMTP routes enforce Turnstile BEFORE DB/rate-limit/KDF/SMTP and forward CF-Connecting-IP."""
        import sqlite3
        import urllib.parse
        from flask import template_rendered
        import aerofuel.auth as auth_mod

        env = _make_isolated_env(
            tmp_path,
            monkeypatch,
            airnav_seed={
                "KSQL": {
                    "icao": "KSQL",
                    "faa": "SQL",
                    "best_price": 6.85,
                    "primary_fuel": "100LL",
                    "fbos": [
                        {
                            "name": "SC Pump",
                            "fuels": {
                                "100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.85},
                            },
                        }
                    ],
                }
            },
        )
        monkeypatch.setenv("TURNSTILE_SITE_KEY", "0x4AAAAAAA_route_sitekey")
        monkeypatch.setenv("TURNSTILE_SECRET", "route-turnstile-secret-xyz")
        monkeypatch.setenv("TURNSTILE_HOSTNAMES", "avgas-map.com,www.avgas-map.com")

        # Verify index route passes turnstile_site_key into render_template("index.html", ...)
        recorded_ctx = {}

        def _capture_template(sender, template, context, **extra):
            if template.name == "index.html":
                recorded_ctx.update(context)

        template_rendered.connect(_capture_template, app)
        try:
            with app.app_context():
                r_idx = client.get("/")
                assert r_idx.status_code == 200
            assert recorded_ctx.get("turnstile_site_key") == "0x4AAAAAAA_route_sitekey"
        finally:
            template_rendered.disconnect(_capture_template, app)

        # Track outbound siteverify calls and KDF invocations
        siteverify_calls = []
        used_tokens = set()
        kdf_calls = []
        orig_gen = auth_mod.generate_password_hash

        def spy_gen(*a, **kw):
            kdf_calls.append(1)
            return orig_gen(*a, **kw)

        monkeypatch.setattr(auth_mod, "generate_password_hash", spy_gen)

        def fake_siteverify(req, timeout=10.0, context=None):
            parsed = urllib.parse.parse_qs(req.data.decode("utf-8"))
            tok = (parsed.get("response") or [""])[0]
            rem_ip = (parsed.get("remoteip") or [None])[0]
            siteverify_calls.append({"token": tok, "remoteip": rem_ip})
            if tok in used_tokens:
                return self._make_siteverify_response(
                    {"success": False, "error-codes": ["timeout-or-duplicate"]}
                )
            if tok.startswith("ok:"):
                used_tokens.add(tok)
                action_name = tok.split(":")[1]
                return self._make_siteverify_response(
                    {"success": True, "action": action_name, "hostname": "avgas-map.com"}
                )
            return self._make_siteverify_response(
                {"success": False, "error-codes": ["invalid-input-response"]}
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_siteverify)

        cf_hdrs = {"CF-Connecting-IP": "198.51.100.210"}
        peer_env = {"REMOTE_ADDR": "127.0.0.1"}

        with app.app_context():
            # 1. POST /api/auth/register -> expected_action="register"
            r_reg_missing = client.post(
                "/api/auth/register",
                json={"email": "ts.pilot@flyrv.org", "password": "StrongPass123!"},
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_reg_missing.status_code == 403
            assert r_reg_missing.get_json()["code"] == "turnstile_failed"
            assert kdf_calls == []  # KDF must NOT run on Turnstile failure

            # Wrong action token rejected (e.g. feedback token replayed onto register)
            r_reg_wrong_act = client.post(
                "/api/auth/register",
                json={
                    "email": "ts.pilot@flyrv.org",
                    "password": "StrongPass123!",
                    "cf-turnstile-response": "ok:feedback:wrong1",
                },
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_reg_wrong_act.status_code == 403
            assert r_reg_wrong_act.get_json()["code"] == "turnstile_failed"
            assert kdf_calls == []

            # No user row created yet
            conn = sqlite3.connect(env["db_path"])
            try:
                assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
            finally:
                conn.close()

            # Valid register token succeeds and forwards CF-Connecting-IP
            r_reg_ok = client.post(
                "/api/auth/register",
                json={
                    "email": "ts.pilot@flyrv.org",
                    "password": "StrongPass123!",
                    "cf-turnstile-response": "ok:register:valid1",
                },
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_reg_ok.status_code == 200
            assert siteverify_calls[-1]["remoteip"] == "198.51.100.210"

            # Replaying the exact same register token is rejected with 403
            r_reg_replay = client.post(
                "/api/auth/register",
                json={
                    "email": "ts.pilot2@flyrv.org",
                    "password": "StrongPass123!",
                    "cf-turnstile-response": "ok:register:valid1",
                },
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_reg_replay.status_code == 403
            assert r_reg_replay.get_json()["code"] == "turnstile_failed"

            # 2. POST /api/auth/forgot-password -> expected_action="forgot_password"
            r_fg_missing = client.post(
                "/api/auth/forgot-password",
                json={"email": "ts.pilot@flyrv.org"},
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_fg_missing.status_code == 403
            assert r_fg_missing.get_json()["code"] == "turnstile_failed"

            r_fg_wrong = client.post(
                "/api/auth/forgot-password",
                json={"email": "ts.pilot@flyrv.org", "cf-turnstile-response": "ok:register:wrong2"},
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_fg_wrong.status_code == 403

            r_fg_ok = client.post(
                "/api/auth/forgot-password",
                json={"email": "ts.pilot@flyrv.org", "cf-turnstile-response": "ok:forgot_password:valid2"},
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_fg_ok.status_code == 200
            assert siteverify_calls[-1]["remoteip"] == "198.51.100.210"

            # 3. POST /api/feedback -> expected_action="feedback"
            r_fb_missing = client.post(
                "/api/feedback",
                json={"category": "bug", "message": "Map zoom feedback test message."},
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_fb_missing.status_code == 403
            assert r_fb_missing.get_json()["code"] == "turnstile_failed"

            r_fb_wrong = client.post(
                "/api/feedback",
                json={
                    "category": "bug",
                    "message": "Map zoom feedback test message.",
                    "cf_turnstile_response": "ok:confirm_price:wrong3",
                },
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_fb_wrong.status_code == 403

            r_fb_ok = client.post(
                "/api/feedback",
                json={
                    "category": "bug",
                    "message": "Map zoom feedback test message.",
                    "cf_turnstile_response": "ok:feedback:valid3",
                },
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_fb_ok.status_code == 201
            assert siteverify_calls[-1]["remoteip"] == "198.51.100.210"

            # 4. POST /api/airports/<icao>/confirm-price -> expected_action="confirm_price"
            r_cf_missing = client.post(
                "/api/airports/KSQL/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.85},
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_cf_missing.status_code == 403
            assert r_cf_missing.get_json()["code"] == "turnstile_failed"

            r_cf_wrong = client.post(
                "/api/airports/KSQL/confirm-price",
                json={
                    "fuel_type": "100LL",
                    "service_type": "Self-Serve",
                    "price": 6.85,
                    "cf-turnstile-response": "ok:feedback:wrong4",
                },
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_cf_wrong.status_code == 403

            r_cf_ok = client.post(
                "/api/airports/KSQL/confirm-price",
                json={
                    "fuel_type": "100LL",
                    "service_type": "Self-Serve",
                    "price": 6.85,
                    "cf-turnstile-response": "ok:confirm_price:valid4",
                },
                headers=cf_hdrs,
                environ_base=peer_env,
            )
            assert r_cf_ok.status_code == 201
            assert r_cf_ok.get_json()["confirmation"]["confirm_count"] == 1
            assert siteverify_calls[-1]["remoteip"] == "198.51.100.210"


class TestPhase2SecurityHardening:
    """Phase 2 hardening regressions: IPv6 /64 normalization, SQLite SMTP budget, feedback dedup/queue,
    debounced summary rebuilds, route LRU + bounded IP buckets, SQLite ScannerShield, detail caching/RL,
    and Turnstile missing_token diagnostics.
    """

    def test_ipv6_slash64_normalization_across_all_rate_limiters(self, app, client, tmp_path, monkeypatch):
        """IPv6 hosts in the same /64 share rate-limit buckets across db, ScannerShield, stores, and /api/route/plan."""
        import sqlite3
        from app import _ScannerShield
        from aerofuel import routes
        from aerofuel.auth import AuthRateLimitError, AuthStore
        from aerofuel.db import rate_limit_ip_key
        from aerofuel.fbo_comments import FBOCommentRateLimitError, FBOCommentStore
        from aerofuel.feedback import FeedbackRateLimitError, FeedbackStore
        from aerofuel.price_intelligence import PriceConfirmationRateLimitError, PriceIntelligenceStore

        # 1. db.rate_limit_ip_key normalization matrix
        assert rate_limit_ip_key("198.51.100.7") == "198.51.100.7"
        assert rate_limit_ip_key("198.51.100.7:54321") == "198.51.100.7"
        assert rate_limit_ip_key("::ffff:198.51.100.7") == "198.51.100.7"
        assert rate_limit_ip_key("2001:db8:abcd:1234::1") == "2001:db8:abcd:1234::/64"
        assert rate_limit_ip_key("2001:db8:abcd:1234:ffff:eeee:dddd:9") == "2001:db8:abcd:1234::/64"
        assert rate_limit_ip_key("[2001:db8:abcd:1234::5]:443") == "2001:db8:abcd:1234::/64"
        assert rate_limit_ip_key("fe80::1%en0") == "fe80::/64"
        assert rate_limit_ip_key("") == "unknown"
        assert rate_limit_ip_key("not-a-valid-ip") == "unknown"

        # 2. _ScannerShield shares strikes/bans across same IPv6 /64
        shield = _ScannerShield(window_seconds=60.0, ban_threshold=2, ban_seconds=300.0, db_path=None)
        banned1, _, _ = shield.record_strike("2001:db8:11:22::1", weight=1)
        banned2, _, _ = shield.record_strike("2001:db8:11:22::beef", weight=1)
        assert banned1 is False
        assert banned2 is True
        assert shield.is_banned("2001:db8:11:22::9999") is True
        assert shield.is_banned("2001:db8:11:23::1") is False

        # 3. AuthStore enforces ip_hourly_limit per IPv6 /64 while keeping raw last_ip
        auth_db = str(tmp_path / "auth_v6.db")
        auth = AuthStore(auth_db, email_window_limit=10, ip_hourly_limit=2)
        auth.register_with_password("v6a@flyrv.org", "StrongPass123!", ip="2001:db8:33:44::1")
        auth.register_with_password("v6b@flyrv.org", "StrongPass123!", ip="2001:db8:33:44::2")
        with pytest.raises(AuthRateLimitError):
            auth.register_with_password("v6c@flyrv.org", "StrongPass123!", ip="2001:db8:33:44::3")
        conn = sqlite3.connect(auth_db)
        try:
            raw_ips = {r[0] for r in conn.execute("SELECT last_ip FROM users").fetchall()}
        finally:
            conn.close()
        assert raw_ips == {"2001:db8:33:44::1", "2001:db8:33:44::2"}

        # 4. FeedbackStore enforces ip_hourly_limit per IPv6 /64
        fb_store = FeedbackStore(str(tmp_path / "fb_v6.db"), ip_hourly_limit=2)
        fb_store.submit_feedback(category="bug", message="First unique IPv6 report.", ip="2001:db8:55:66::1")
        fb_store.submit_feedback(category="bug", message="Second unique IPv6 report.", ip="2001:db8:55:66::2")
        with pytest.raises(FeedbackRateLimitError):
            fb_store.submit_feedback(category="bug", message="Third unique IPv6 report.", ip="2001:db8:55:66::3")

        # 5. FBOCommentStore enforces hourly_limit per IPv6 /64 across distinct users
        comm_store = FBOCommentStore(str(tmp_path / "comm_v6.db"), hourly_limit=2, dup_cooldown_seconds=0)
        comm_store.add_comment("KSQL", "SC Fuel", "Clean lounge.", user_id=1, user_email="a@rv.org", ip="2001:db8:77:88::1")
        comm_store.add_comment("KSQL", "SC Fuel", "Fast pump.", user_id=2, user_email="b@rv.org", ip="2001:db8:77:88::2")
        with pytest.raises(FBOCommentRateLimitError):
            comm_store.add_comment("KSQL", "SC Fuel", "Nice crew car.", user_id=3, user_email="c@rv.org", ip="2001:db8:77:88::3")

        # 6. PriceIntelligenceStore enforces per_ip_daily_limit per IPv6 /64
        pi_store = PriceIntelligenceStore(
            str(tmp_path / "pi_v6.db"),
            per_airport_cooldown_seconds=0,
            per_ip_daily_limit=2,
        )
        pi_store.confirm_price("KSQL", "100LL", "Self-Serve", 6.50, ip="2001:db8:99:aa::1")
        pi_store.confirm_price("KPAO", "100LL", "Self-Serve", 6.90, ip="2001:db8:99:aa::2")
        with pytest.raises(PriceConfirmationRateLimitError):
            pi_store.confirm_price("KDEN", "100LL", "Self-Serve", 7.10, ip="2001:db8:99:aa::3")

        # 7. /api/route/plan shares local route limiter across same IPv6 /64
        _make_isolated_env(tmp_path / "route_v6", monkeypatch)
        routes._LOCAL_ROUTE_IP_BUCKETS.clear()
        monkeypatch.setattr(routes, "_LOCAL_ROUTE_IP_LIMIT", 2)
        monkeypatch.setattr(routes, "_LOCAL_ROUTE_WINDOW_SECONDS", 60)
        with app.app_context():
            r1 = client.get(
                "/api/route/plan?origin=KSQL&destination=KPAO&range=400",
                headers={"CF-Connecting-IP": "2001:db8:bb:cc::1"},
            )
            r2 = client.get(
                "/api/route/plan?origin=KSQL&destination=KPAO&range=400",
                headers={"CF-Connecting-IP": "2001:db8:bb:cc::2"},
            )
            r3 = client.get(
                "/api/route/plan?origin=KSQL&destination=KPAO&range=400",
                headers={"CF-Connecting-IP": "2001:db8:bb:cc::3"},
            )
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert r3.status_code == 429
            assert int(r3.headers.get("Retry-After", "0")) >= 1
        routes._LOCAL_ROUTE_IP_BUCKETS.clear()

    def test_global_sqlite_smtp_budget_gates_auth_and_feedback_before_smtp(
        self, app, client, tmp_path, monkeypatch
    ):
        """reserve_smtp_slot enforces hourly/daily/global caps and gates auth/feedback before smtplib.SMTP."""
        import smtplib
        import sqlite3
        from aerofuel.auth import send_password_reset_email, send_verification_email
        from aerofuel.db import reserve_smtp_slot
        from aerofuel.feedback import send_feedback_notification_email

        # 1. Unit tests on reserve_smtp_slot: hourly, daily, global caps & no-insert on reject
        budget_db = str(tmp_path / "smtp_budget.db")
        ok1, _ = reserve_smtp_slot(budget_db, "auth", "a@rv.org", hourly_limit=2, daily_limit=5, global_daily_limit=3)
        ok2, _ = reserve_smtp_slot(budget_db, "auth", "b@rv.org", hourly_limit=2, daily_limit=5, global_daily_limit=3)
        ok3, msg3 = reserve_smtp_slot(budget_db, "auth", "c@rv.org", hourly_limit=2, daily_limit=5, global_daily_limit=3)
        assert ok1 is True and ok2 is True
        assert ok3 is False and "capacity" in msg3.lower()

        # Global daily cap (3) allows 1 feedback slot, then blocks 2nd feedback slot
        ok4, _ = reserve_smtp_slot(budget_db, "feedback", "admin@rv.org", hourly_limit=5, daily_limit=5, global_daily_limit=3)
        ok5, msg5 = reserve_smtp_slot(budget_db, "feedback", "admin@rv.org", hourly_limit=5, daily_limit=5, global_daily_limit=3)
        assert ok4 is True
        assert ok5 is False and "capacity" in msg5.lower()

        conn = sqlite3.connect(budget_db)
        try:
            row_count = conn.execute("SELECT COUNT(*) FROM smtp_outbound_log").fetchone()[0]
        finally:
            conn.close()
        assert row_count == 3  # Rejected calls must not insert rows

        # 2. Auth + Feedback + /api/auth/register gate BEFORE opening smtplib.SMTP
        env = _make_isolated_env(tmp_path / "smtp_route", monkeypatch)
        monkeypatch.setenv("SMTP_USER", "noreply@avgas-map.com")
        monkeypatch.setenv("SMTP_PASSWORD", "fake-app-password")
        monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "owner@avgas-map.com")
        monkeypatch.setenv("AEROFUEL_SMTP_AUTH_HOURLY_LIMIT", "1")
        monkeypatch.setenv("AEROFUEL_SMTP_FEEDBACK_HOURLY_LIMIT", "1")
        monkeypatch.setenv("AEROFUEL_SMTP_GLOBAL_DAILY_LIMIT", "2")

        smtp_connections = []

        class _SpySMTP:
            def __init__(self, host, port, timeout=15):
                smtp_connections.append((host, port))

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def ehlo(self):
                pass

            def starttls(self, context=None):
                pass

            def login(self, user, pw):
                pass

            def send_message(self, msg):
                pass

        monkeypatch.setattr(smtplib, "SMTP", _SpySMTP)

        # /api/auth/register uses auth_store.db_path -> consumes 1st (and only) auth hourly slot
        with app.app_context():
            r_reg1 = client.post(
                "/api/auth/register",
                json={"email": "smtp1@flyrv.org", "password": "StrongPass123!"},
            )
            assert r_reg1.status_code == 200
            assert len(smtp_connections) == 1

            # Second registration exceeds auth hourly limit -> returns 503 WITHOUT opening smtplib.SMTP
            r_reg2 = client.post(
                "/api/auth/register",
                json={"email": "smtp2@flyrv.org", "password": "StrongPass123!"},
            )
            assert r_reg2.status_code == 503
            assert len(smtp_connections) == 1

        # Direct auth helpers also stay gated before smtplib.SMTP
        ok_v, _ = send_verification_email("smtp3@flyrv.org", "111222", db_path=env["db_path"])
        ok_r, _ = send_password_reset_email("smtp3@flyrv.org", "333444", db_path=env["db_path"])
        assert ok_v is False and ok_r is False
        assert len(smtp_connections) == 1

        # Feedback email consumes 2nd global slot (1st feedback slot), then 2nd feedback email is blocked before SMTP
        entry = {"id": 1, "category": "bug", "airport_icao": "KSQL", "message": "Test feedback email.", "contact_email": ""}
        ok_fb1, _ = send_feedback_notification_email(entry, db_path=env["db_path"])
        ok_fb2, _ = send_feedback_notification_email(entry, db_path=env["db_path"])
        assert ok_fb1 is True
        assert ok_fb2 is False
        assert len(smtp_connections) == 2

    def test_feedback_content_hash_dedup_and_bounded_mail_queue(self, tmp_path, monkeypatch):
        """FeedbackStore deduplicates identical content per IP /64 and globally (>3/hr) and uses a bounded mail queue."""
        import queue
        import smtplib
        import aerofuel.feedback as fb_mod
        from aerofuel.feedback import FeedbackRateLimitError, FeedbackStore

        db_path = str(tmp_path / "fb_dedup.db")
        store = FeedbackStore(db_path, ip_hourly_limit=20, global_dup_hourly_limit=3)

        # Same content (ignoring case/whitespace) from same IPv6 /64 is rejected within 1h
        store.submit_feedback(category="bug", airport_icao="KSQL", message="Fuel pump card reader broken!", ip="2001:db8:aa:1::1")
        with pytest.raises(FeedbackRateLimitError):
            store.submit_feedback(
                category="bug",
                airport_icao="KSQL",
                message="  fuel   pump CARD reader broken!  ",
                ip="2001:db8:aa:1::ffff",
            )

        # Same content from distinct IPs succeeds up to global cap (3 total), then 4th is rejected
        store.submit_feedback(category="bug", airport_icao="KSQL", message="Fuel pump card reader broken!", ip="198.51.100.2")
        store.submit_feedback(category="bug", airport_icao="KSQL", message="Fuel pump card reader broken!", ip="198.51.100.3")
        with pytest.raises(FeedbackRateLimitError):
            store.submit_feedback(category="bug", airport_icao="KSQL", message="Fuel pump card reader broken!", ip="198.51.100.4")

        # Bounded mail queue (maxsize == 32): drops gracefully when full without spawning threads or raising
        assert fb_mod._FEEDBACK_MAIL_QUEUE.maxsize == 32
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        monkeypatch.setenv("SMTP_USER", "noreply@avgas-map.com")
        monkeypatch.setenv("SMTP_PASSWORD", "fake-pass")
        monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "owner@avgas-map.com")
        monkeypatch.setenv("AEROFUEL_SMTP_FEEDBACK_HOURLY_LIMIT", "0")

        tiny_q = queue.Queue(maxsize=1)
        tiny_q.put_nowait((store, {"id": 999, "message": "already queued"}))
        monkeypatch.setattr(fb_mod, "_FEEDBACK_MAIL_QUEUE", tiny_q)
        worker_starts = []
        monkeypatch.setattr(fb_mod, "_ensure_feedback_mail_worker", lambda: worker_starts.append(1))
        entry = store.submit_feedback(category="feature", message="Unique suggestion stored in SQLite.", ip="198.51.100.50")
        store.notify_async(entry)  # Must drop gracefully when queue is full
        assert tiny_q.qsize() == 1
        assert store.count_feedback() >= 4  # Feedback persisted in SQLite regardless

        # When queue has capacity and SMTP budget is 0, worker drains cleanly without calling smtplib.SMTP
        smtp_hits = []
        monkeypatch.setattr(smtplib, "SMTP", lambda *a, **kw: smtp_hits.append(a))
        ok_proc, reason_proc = fb_mod._process_feedback_mail_item(store, entry)
        assert ok_proc is False
        assert "capacity" in reason_proc.lower()
        assert smtp_hits == []

    def test_debounced_summary_rebuild_coalescing_and_inflight_nonblocking(self, tmp_path, monkeypatch):
        """schedule_summary_rebuild coalesces bursts onto one timer and never blocks callers while a build is in flight."""
        import threading
        import time
        from aerofuel import core

        build_started = threading.Event()
        allow_first_finish = threading.Event()
        build_calls = []

        def fake_build(directory=core.DATA_DIR, force_catalog_reload=False):
            call_num = len(build_calls) + 1
            build_calls.append((directory, force_catalog_reload))
            if call_num == 1:
                build_started.set()
                allow_first_finish.wait(timeout=3.0)
            return b"{}", b"", '"etag"'

        core.cancel_pending_summary_rebuild()
        monkeypatch.setattr(core, "_build_and_persist_summary_bundle", fake_build)
        try:
            # 1. Rapid burst of 10 calls with 50ms debounce coalesces into a single build
            first_started = core.schedule_summary_rebuild(directory=str(tmp_path), debounce_seconds=0.05)
            coalesced = [
                core.schedule_summary_rebuild(directory=str(tmp_path), debounce_seconds=0.05)
                for _ in range(9)
            ]
            assert first_started is True
            assert all(c is False for c in coalesced)
            assert build_started.wait(timeout=2.0), "Debounced summary rebuild never started"
            assert len(build_calls) == 1

            # 2. Calls arriving while build #1 is in flight return immediately (non-blocking) and queue 1 follow-up
            t0 = time.monotonic()
            r_in1 = core.schedule_summary_rebuild(
                directory=str(tmp_path), force_catalog_reload=True, debounce_seconds=0.02
            )
            r_in2 = core.schedule_summary_rebuild(
                directory=str(tmp_path), force_catalog_reload=False, debounce_seconds=0.02
            )
            elapsed = time.monotonic() - t0
            assert elapsed < 0.25, f"schedule_summary_rebuild blocked caller for {elapsed:.3f}s"
            assert r_in1 is False and r_in2 is False

            allow_first_finish.set()
            deadline = time.monotonic() + 2.0
            while len(build_calls) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.08)
            assert len(build_calls) == 2
            assert build_calls[1][1] is True  # Merged force_catalog_reload=True preserved
        finally:
            allow_first_finish.set()
            core.cancel_pending_summary_rebuild()

    def test_route_lru_cache_invalidation_headers_and_bounded_ip_buckets(self, app, client, tmp_path, monkeypatch):
        """compute_local_route caches/invalidates cleanly, GET /api/route/plan sets Cache-Control, and buckets cap at 4096."""
        from collections import OrderedDict
        from aerofuel import local_router, routes

        local_router.clear_route_plan_cache()
        origin = {
            "icao": "KSQL", "faa": "SQL", "name": "San Carlos", "lat": 37.5119, "lon": -122.2495,
            "runways": [{"length": 2621, "surface": "Asphalt", "lighted": True}],
            "best_price": 7.50,
            "fbos": [{"name": "SC Fuel", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.50}}}],
        }
        dest = {
            "icao": "KPAO", "faa": "PAO", "name": "Palo Alto", "lat": 37.4611, "lon": -122.1150,
            "runways": [{"length": 2443, "surface": "Asphalt", "lighted": True}],
            "best_price": 7.10,
            "fbos": [{"name": "PAO Fuel", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.10}}}],
        }
        catalog_list = [origin, dest]

        uncached_calls = []
        orig_uncached = local_router._compute_local_route_uncached

        def spy_uncached(*a, **kw):
            uncached_calls.append(1)
            return orig_uncached(*a, **kw)

        monkeypatch.setattr(local_router, "_compute_local_route_uncached", spy_uncached)

        # Cache miss -> hit -> deep-copy isolation -> in-place price update invalidates
        res1 = local_router.compute_local_route(origin, dest, catalog_list, range_nm=400.0)
        res2 = local_router.compute_local_route(origin, dest, catalog_list, range_nm=400.0)
        assert res1["success"] is True and res2["success"] is True
        assert len(uncached_calls) == 1
        res1["mutated_sentinel"] = True
        res3 = local_router.compute_local_route(origin, dest, catalog_list, range_nm=400.0)
        assert "mutated_sentinel" not in res3
        assert len(uncached_calls) == 1

        # In-place fuel price change invalidates cache automatically
        dest["best_price"] = 6.20
        dest["fbos"][0]["fuels"]["100LL_SS"]["price"] = 6.20
        res4 = local_router.compute_local_route(origin, dest, catalog_list, range_nm=400.0)
        assert res4["success"] is True
        assert len(uncached_calls) == 2
        local_router.clear_route_plan_cache()

        # GET /api/route/plan sets Cache-Control: public, max-age=60 (POST does not)
        _make_isolated_env(tmp_path / "route_hdrs", monkeypatch)
        with app.app_context():
            r_get = client.get("/api/route/plan?origin=KSQL&destination=KPAO&range=400")
            assert r_get.status_code == 200
            assert r_get.headers.get("Cache-Control") == "public, max-age=60"
            r_post = client.post("/api/route/plan", json={"origin": "KSQL", "destination": "KPAO", "range": 400})
            assert r_post.status_code == 200
            assert r_post.headers.get("Cache-Control") != "public, max-age=60"

        # _LOCAL_ROUTE_IP_BUCKETS is a hard-capped OrderedDict (default 4096) with O(1) LRU eviction
        assert isinstance(routes._LOCAL_ROUTE_IP_BUCKETS, OrderedDict)
        assert routes._LOCAL_ROUTE_IP_MAX_KEYS == 4096
        routes._LOCAL_ROUTE_IP_BUCKETS.clear()
        monkeypatch.setattr(routes, "_LOCAL_ROUTE_IP_MAX_KEYS", 3)
        monkeypatch.setattr(routes, "_LOCAL_ROUTE_IP_LIMIT", 10)
        assert routes._check_local_route_rate_limit("198.51.100.1")[0] is True
        assert routes._check_local_route_rate_limit("198.51.100.2")[0] is True
        assert routes._check_local_route_rate_limit("198.51.100.3")[0] is True
        # Touch .1 so .2 becomes least-recently-used
        assert routes._check_local_route_rate_limit("198.51.100.1")[0] is True
        assert routes._check_local_route_rate_limit("198.51.100.4")[0] is True
        assert len(routes._LOCAL_ROUTE_IP_BUCKETS) == 3
        assert "198.51.100.2" not in routes._LOCAL_ROUTE_IP_BUCKETS
        assert set(routes._LOCAL_ROUTE_IP_BUCKETS.keys()) == {"198.51.100.1", "198.51.100.3", "198.51.100.4"}
        routes._LOCAL_ROUTE_IP_BUCKETS.clear()

    def test_sqlite_scanner_shield_persists_strikes_and_bans_across_instances(self, tmp_path):
        """Separate _ScannerShield instances sharing a SQLite DB share strikes and active bans."""
        from app import _ScannerShield

        shield_db = str(tmp_path / "scanner_shared.db")
        worker_a = _ScannerShield(window_seconds=60.0, ban_threshold=3, ban_seconds=300.0, db_path=shield_db)
        worker_b = _ScannerShield(window_seconds=60.0, ban_threshold=3, ban_seconds=300.0, db_path=shield_db)
        worker_c = _ScannerShield(window_seconds=60.0, ban_threshold=3, ban_seconds=300.0, db_path=shield_db)

        # Strikes accumulate across worker_a and worker_b on the same IPv6 /64
        banned_a, strikes_a, _ = worker_a.record_strike("2001:db8:feed:1::1", weight=2)
        assert banned_a is False and strikes_a == 2
        assert worker_b.is_banned("2001:db8:feed:1::2") is False
        banned_b, strikes_b, retry_b = worker_b.record_strike("2001:db8:feed:1::2", weight=1)
        assert banned_b is True and strikes_b >= 3 and retry_b > 0

        # Fresh worker_c immediately sees the persisted ban
        assert worker_c.is_banned("2001:db8:feed:1::999") is True
        assert worker_c.get_ban_remaining("2001:db8:feed:1::999") > 0

        # Reset clears both memory and SQLite state across workers
        worker_a.reset()
        assert worker_c.is_banned("2001:db8:feed:1::999") is False

    def test_airport_detail_and_history_cache_headers_and_rate_limit(self, app, client, tmp_path, monkeypatch):
        """GET /api/airport/<icao> & /history emit public Cache-Control anon, private no-store authed, and enforce 429."""
        from aerofuel import routes

        env = _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_DETAIL_RATE_LIMIT_PER_MIN", "3")
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "detail-admin-tok")
        routes._DETAIL_IP_BUCKETS.clear()

        with app.app_context():
            # 1. Anonymous 200 responses emit public Cache-Control
            r_apt_anon = client.get("/api/airport/KSQL")
            assert r_apt_anon.status_code == 200
            assert r_apt_anon.headers.get("Cache-Control") == "public, max-age=60, stale-while-revalidate=30"

            r_hist_anon = client.get("/api/airports/KSQL/history")
            assert r_hist_anon.status_code == 200
            assert r_hist_anon.headers.get("Cache-Control") == "public, max-age=60, stale-while-revalidate=30"

            # Loopback bursts remain exempt from detail rate limit (5 > limit 3)
            for _ in range(5):
                assert client.get("/api/airport/KSQL").status_code == 200

            # 2. External IPv6 /64 hits detail rate limit across detail + history endpoints -> 429 + Retry-After
            assert client.get("/api/airport/KSQL", headers={"CF-Connecting-IP": "2001:db8:44:55::1"}).status_code == 200
            assert client.get("/api/airports/KSQL/history", headers={"CF-Connecting-IP": "2001:db8:44:55::2"}).status_code == 200
            assert client.get("/api/airport/KPAO", headers={"CF-Connecting-IP": "2001:db8:44:55::3"}).status_code == 200
            r_429_apt = client.get("/api/airport/KSQL", headers={"CF-Connecting-IP": "2001:db8:44:55::4"})
            assert r_429_apt.status_code == 429
            assert int(r_429_apt.headers.get("Retry-After", "0")) >= 1
            r_429_hist = client.get("/api/airports/KSQL/history", headers={"CF-Connecting-IP": "2001:db8:44:55::5"})
            assert r_429_hist.status_code == 429
            assert int(r_429_hist.headers.get("Retry-After", "0")) >= 1

            # Admin requests remain exempt even from rate-limited IP
            assert client.get(
                "/api/airport/KSQL",
                headers={"CF-Connecting-IP": "2001:db8:44:55::6", "X-Admin-Token": "detail-admin-tok"},
            ).status_code == 200

            # 3. Signed-in pilot receives Cache-Control: private, no-store on both detail & history
            _register_and_verify_user(client, env["log_path"], "cache.pilot@flyrv.org")
            r_apt_auth = client.get("/api/airport/KSQL")
            assert r_apt_auth.status_code == 200
            assert r_apt_auth.headers.get("Cache-Control") == "private, no-store"

            r_hist_auth = client.get("/api/airports/KSQL/history")
            assert r_hist_auth.status_code == 200
            assert r_hist_auth.headers.get("Cache-Control") == "private, no-store"

        routes._DETAIL_IP_BUCKETS.clear()

    def test_turnstile_missing_token_refresh_message_and_reason_audit_logging(
        self, app, client, tmp_path, monkeypatch
    ):
        """Missing Turnstile token returns stale-tab refresh message and logs reason= across all 4 gated routes."""
        env = _make_isolated_env(
            tmp_path,
            monkeypatch,
            airnav_seed={
                "KSQL": {
                    "icao": "KSQL",
                    "faa": "SQL",
                    "best_price": 6.85,
                    "primary_fuel": "100LL",
                    "fbos": [{"name": "SC Pump", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.85}}}],
                }
            },
        )
        monkeypatch.setenv("TURNSTILE_SITE_KEY", "0x4AAAAAAA_diag_key")
        monkeypatch.setenv("TURNSTILE_SECRET", "diag-secret-xyz")
        monkeypatch.setenv("TURNSTILE_HOSTNAMES", "avgas-map.com")

        # Mock siteverify for action_mismatch check on a non-missing token
        def fake_wrong_action(req, timeout=10.0, context=None):
            raw = json.dumps({"success": True, "action": "other_action", "hostname": "avgas-map.com"}).encode("utf-8")

            class _Resp(_FakeHTTPResponse):
                status = 200

            return _Resp(raw, url="https://challenges.cloudflare.com/turnstile/v0/siteverify")

        monkeypatch.setattr(urllib.request, "urlopen", fake_wrong_action)

        hdrs = {"CF-Connecting-IP": "198.51.100.222"}
        with app.app_context():
            # Missing token on all 4 Turnstile-gated routes -> 403 + refresh-the-page message + reason=missing_token
            r_reg = client.post("/api/auth/register", json={"email": "m@rv.org", "password": "StrongPass123!"}, headers=hdrs)
            r_fg = client.post("/api/auth/forgot-password", json={"email": "m@rv.org"}, headers=hdrs)
            r_fb = client.post("/api/feedback", json={"category": "bug", "message": "Missing token feedback test."}, headers=hdrs)
            r_cf = client.post(
                "/api/airports/KSQL/confirm-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.85},
                headers=hdrs,
            )
            for resp in (r_reg, r_fg, r_fb, r_cf):
                assert resp.status_code == 403
                body = resp.get_json()
                assert body["code"] == "turnstile_failed"
                assert "refresh the page" in body["message"].lower()

            # Non-missing failing token (action_mismatch) -> standard message + reason=action_mismatch in log
            r_bad_act = client.post(
                "/api/feedback",
                json={"category": "bug", "message": "Wrong action test.", "cf-turnstile-response": "tok_wrong_act"},
                headers=hdrs,
            )
            assert r_bad_act.status_code == 403
            assert "complete the check" in r_bad_act.get_json()["message"].lower()

        log_text = open(env["log_path"], "r", encoding="utf-8").read()
        assert "REGISTER_TURNSTILE_FAILED | ip=198.51.100.222 | reason=missing_token" in log_text
        assert "RESET_TURNSTILE_FAILED | ip=198.51.100.222 | reason=missing_token" in log_text
        assert "TURNSTILE_FAILED | ip=198.51.100.222 | reason=missing_token" in log_text
        assert "TURNSTILE_FAILED | ip=198.51.100.222 | icao=KSQL | reason=missing_token" in log_text
        assert "TURNSTILE_FAILED | ip=198.51.100.222 | reason=action_mismatch" in log_text


class TestPhase3SecurityHardening:
    """Comprehensive Phase 3 security hardening regression tests (M4, M8-M13, L1-L14, I1)."""

    def test_m4_eliminate_get_admin_csrf_reload_and_airnav_refresh(self, app, client, tmp_path, monkeypatch):
        """M4: GET ?reload=1 and GET /api/airnav?refresh=1 never mutate or live-fetch; POST admin endpoints do."""
        env = _make_isolated_env(
            tmp_path,
            monkeypatch,
            airnav_seed={
                "KSQL": {
                    "icao": "KSQL",
                    "faa": "SQL",
                    "best_price": 6.50,
                    "primary_fuel": "100LL",
                    "fbos": [{"name": "Cached FBO", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.50}}}],
                }
            },
        )
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "p3-m4-token")
        admin_hdrs = {"X-Admin-Token": "p3-m4-token"}

        live_calls = []

        def fake_fetch(*args, **kwargs):
            live_calls.append((args, kwargs))
            return {
                "airports": [
                    {
                        "icao": "KSQL",
                        "faa": "SQL",
                        "best_price": 6.20,
                        "primary_fuel": "100LL",
                        "fbos": [{"name": "Fresh FBO", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.20}}}],
                    }
                ],
                "target": {
                    "icao": "KSQL",
                    "faa": "SQL",
                    "best_price": 6.20,
                    "primary_fuel": "100LL",
                    "fbos": [{"name": "Fresh FBO", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.20}}}],
                },
                "from_cache": False,
                "fallback": False,
            }

        monkeypatch.setattr(env["airnav"], "fetch_local_fuel_prices", fake_fetch)

        with app.app_context():
            etag = client.get("/api/airports").headers["ETag"]
            # GET /api/airports?reload=1 returns 304 even with admin token
            assert client.get("/api/airports?reload=1", headers={"If-None-Match": etag, **admin_hdrs}).status_code == 304
            # POST /api/admin/airports/reload blocked for non-admin, succeeds for admin
            assert client.post("/api/admin/airports/reload").status_code == 403
            r_reload = client.post("/api/admin/airports/reload", headers=admin_hdrs)
            assert r_reload.status_code == 200
            assert r_reload.get_json()["reloaded"] is True
            assert r_reload.headers.get("Cache-Control") == "no-store, private"

            # GET /api/airnav?refresh=1 returns cached entry with 0 live fetches
            r_get = client.get("/api/airnav?icao=KSQL&refresh=1", headers=admin_hdrs)
            assert r_get.status_code == 200
            assert r_get.get_json()["from_cache"] is True
            assert len(live_calls) == 0

            # GET /api/airnav on uncached airport returns 404 with 0 live fetches
            r_miss = client.get("/api/airnav?icao=KPAO", headers=admin_hdrs)
            assert r_miss.status_code == 404
            assert len(live_calls) == 0

            # POST /api/admin/airports/KSQL/refresh triggers live fetch
            r_post = client.post("/api/admin/airports/KSQL/refresh", headers=admin_hdrs)
            assert r_post.status_code == 200
            assert r_post.get_json()["from_cache"] is False
            assert len(live_calls) == 1

    def test_m8_m9_proxy_fix_ignores_x_forwarded_host_and_replaceable_trusted_proxies(
        self, app, client, tmp_path, monkeypatch
    ):
        """M8 & M9: X-Forwarded-Host is ignored (x_host=0); AEROFUEL_TRUSTED_PROXIES replaces defaults; CF toggle works."""
        from aerofuel import routes

        _make_isolated_env(tmp_path, monkeypatch)

        # M8: X-Forwarded-Host must NOT poison request.host / CSRF host check
        with app.app_context():
            r_ok = client.post(
                "/api/feedback",
                json={"category": "bug", "message": "Checking host header integrity."},
                headers={
                    "Host": "avgas-map.com",
                    "X-Forwarded-Host": "evil.attacker.invalid",
                    "Origin": "https://avgas-map.com",
                },
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )
            assert r_ok.status_code == 201

            r_evil = client.post(
                "/api/feedback",
                json={"category": "bug", "message": "Spoofed forwarded host origin."},
                headers={
                    "Host": "avgas-map.com",
                    "X-Forwarded-Host": "evil.attacker.invalid",
                    "Origin": "https://evil.attacker.invalid",
                },
                environ_base={"REMOTE_ADDR": "127.0.0.1"},
            )
            assert r_evil.status_code == 403

        # M9: Explicit AEROFUEL_TRUSTED_PROXIES replaces _DEFAULT_TRUSTED_PROXY_NETS
        monkeypatch.setenv("AEROFUEL_TRUSTED_PROXIES", "10.99.0.0/24")
        assert routes._is_trusted_proxy("10.99.0.5") is True
        assert routes._is_trusted_proxy("127.0.0.1") is False
        assert routes._is_trusted_proxy("172.17.0.2") is False

        with app.test_request_context(
            "/api/health",
            headers={"CF-Connecting-IP": "198.51.100.7"},
            environ_base={"REMOTE_ADDR": "127.0.0.1", "aerofuel.peer_addr": "127.0.0.1"},
        ):
            # 127.0.0.1 is no longer trusted, so CF-Connecting-IP is ignored
            assert routes._get_client_ip() == "127.0.0.1"

        # AEROFUEL_TRUST_CF_HEADER=0 ignores CF-Connecting-IP even from trusted proxy
        monkeypatch.setenv("AEROFUEL_TRUST_CF_HEADER", "0")
        with app.test_request_context(
            "/api/health",
            headers={"CF-Connecting-IP": "198.51.100.7"},
            environ_base={"REMOTE_ADDR": "10.99.0.5", "aerofuel.peer_addr": "10.99.0.5"},
        ):
            assert routes._get_client_ip() == "10.99.0.5"

    def test_m10_l6_l8_l9_self_hosted_leaflet_admin_asset_gating_and_headers(
        self, app, client, tmp_path, monkeypatch
    ):
        """M10/L6/L8/L9: No unpkg.com; /static/js/admin_fbos.js 404; /admin/assets/admin_fbos.js gated; strict headers."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "asset-admin-tok")
        admin_hdrs = {"X-Admin-Token": "asset-admin-tok"}

        fbo = env["fbo_dir"].upsert_fbo(icao="KSQL", name="Header FBO", email="h@fbo.org")
        tok = env["fbo_dir"].create_update_token(fbo["id"])["token"]

        with app.app_context():
            r_root = client.get("/")
            assert r_root.status_code == 200
            html = r_root.get_data(as_text=True)
            assert "unpkg.com" not in html
            assert "/static/vendor/leaflet/leaflet.css?v=1.9.4" in html
            assert "/static/vendor/leaflet/leaflet.js?v=1.9.4" in html
            assert "unpkg.com" not in (r_root.headers.get("Content-Security-Policy") or "")
            assert r_root.headers.get("Cross-Origin-Opener-Policy") == "same-origin"

            # Direct /static/js/admin_fbos.js blocked with 404 even for admins
            r_direct = client.get("/static/js/admin_fbos.js", headers=admin_hdrs)
            assert r_direct.status_code == 404
            assert r_direct.headers.get("Cache-Control") == "no-store"

            # /admin/assets/admin_fbos.js returns 403 anon, 200 admin with JS mimetype & no-store
            assert client.get("/admin/assets/admin_fbos.js").status_code == 403
            r_gated = client.get("/admin/assets/admin_fbos.js", headers=admin_hdrs)
            assert r_gated.status_code == 200
            assert "javascript" in (r_gated.headers.get("Content-Type") or "").lower()
            assert r_gated.headers.get("Cache-Control") == "no-store, private"

            # /admin/fbos & /fbo/update/<tok>: X-Robots-Tag, Permissions-Policy geolocation=(), strict CSP
            for path, hdrs in (("/admin/fbos", admin_hdrs), (f"/fbo/update/{tok}", {})):
                resp = client.get(path, headers=hdrs)
                assert resp.status_code == 200
                assert resp.headers.get("X-Robots-Tag") == "noindex, nofollow"
                assert "geolocation=()" in (resp.headers.get("Permissions-Policy") or "")
                assert "geolocation=(self)" not in (resp.headers.get("Permissions-Policy") or "")
                assert "script-src 'self';" in (resp.headers.get("Content-Security-Policy") or "")
                assert '<meta name="robots" content="noindex, nofollow"' in resp.get_data(as_text=True)

            # API CSP is default-src 'none'; frame-ancestors 'none'
            r_api = client.get("/api/health")
            assert r_api.headers.get("Content-Security-Policy") == "default-src 'none'; frame-ancestors 'none'"

    def test_m11_fail_closed_default_admins_and_permanent_demotion(self, tmp_path, monkeypatch):
        """M11: DEFAULT_ADMIN_EMAILS is empty; set_user_role(..., 'user') revokes admin permanently."""
        from aerofuel.auth import AuthStore, DEFAULT_ADMIN_EMAILS

        assert DEFAULT_ADMIN_EMAILS == ""
        monkeypatch.delenv("AEROFUEL_ADMIN_EMAILS", raising=False)

        db_path = str(tmp_path / "m11.db")
        store = AuthStore(db_path)
        issued = store.register_with_password("geofahm@gmail.com", "StrongPass1!", ip="198.51.100.1")
        ok, _, user = store.verify_code("geofahm@gmail.com", issued["code"], ip="198.51.100.1")
        assert ok is True
        assert user["is_admin"] is False
        assert user["role"] == "user"

        # Now configure env admin, register new admin, verify, then demote -> stays demoted across login/reset
        monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "boss@flyrv.org")
        issued2 = store.register_with_password("boss@flyrv.org", "StrongPass1!", ip="198.51.100.2")
        ok2, _, u2 = store.verify_code("boss@flyrv.org", issued2["code"], ip="198.51.100.2")
        assert ok2 is True and u2["is_admin"] is True

        ok_dem, _ = store.set_user_role("boss@flyrv.org", "user", actor="system")
        assert ok_dem is True
        assert store.get_user_by_email("boss@flyrv.org")["is_admin"] is False

        ok_login, _, u_login, _ = store.login_with_password("boss@flyrv.org", "StrongPass1!", ip="198.51.100.2")
        assert ok_login is True
        assert u_login["is_admin"] is False
        assert u_login["role"] == "user"

    def test_m12_forgot_password_enumeration_rate_limit_and_user_sensitive_cap(
        self, app, client, tmp_path, monkeypatch
    ):
        """M12: /forgot-password returns generic 200 & rate-limits unknown/disabled emails; change_password/delete_account cap per user_id."""
        from aerofuel.auth import AUTH_ACCOUNT_SENSITIVE_USER_LIMIT

        env = _make_isolated_env(
            tmp_path,
            monkeypatch,
            auth_kwargs={"email_window_limit": 3, "ip_hourly_limit": 20},
        )
        with app.app_context():
            # Create and disable an account
            _register_and_verify_user(client, env["log_path"], "disabled.p3@flyrv.org", password="Password123!")
            client.post("/api/auth/logout")
            conn = sqlite3.connect(env["db_path"])
            try:
                conn.execute("UPDATE users SET status = 'disabled' WHERE email = 'disabled.p3@flyrv.org'")
                conn.commit()
            finally:
                conn.close()

            hdr_unknown = {"CF-Connecting-IP": "198.51.100.61"}
            hdr_disabled = {"CF-Connecting-IP": "198.51.100.62"}

            # Both disabled and unknown return identical generic 200 and hit 429 on repeated calls
            r_dis = client.post("/api/auth/forgot-password", json={"email": "disabled.p3@flyrv.org"}, headers=hdr_disabled)
            r_unk = client.post("/api/auth/forgot-password", json={"email": "ghost.p3@flyrv.org"}, headers=hdr_unknown)
            assert r_dis.status_code == 200 and r_unk.status_code == 200
            assert r_dis.get_json()["message"] == r_unk.get_json()["message"]

            got_429_dis = any(
                client.post("/api/auth/forgot-password", json={"email": "disabled.p3@flyrv.org"}, headers=hdr_disabled).status_code == 429
                for _ in range(12)
            )
            got_429_unk = any(
                client.post("/api/auth/forgot-password", json={"email": "ghost.p3@flyrv.org"}, headers=hdr_unknown).status_code == 429
                for _ in range(12)
            )
            assert got_429_dis is True
            assert got_429_unk is True

            # Per-user_id failure cap on change_password & delete_account even across rotated IPs
            _register_and_verify_user(client, env["log_path"], "cap.p3@flyrv.org", password="RightPassword1!")
            pw_statuses = []
            for idx in range(AUTH_ACCOUNT_SENSITIVE_USER_LIMIT + 2):
                r = client.post(
                    "/api/account/password",
                    json={"currentPassword": "WrongPassword9!", "newPassword": "NewPassword9!"},
                    headers={"CF-Connecting-IP": f"198.51.100.{100 + idx}"},
                )
                pw_statuses.append(r.status_code)
            assert 429 in pw_statuses

            del_statuses = []
            for idx in range(AUTH_ACCOUNT_SENSITIVE_USER_LIMIT + 2):
                r_del_cap = client.delete(
                    "/api/account",
                    json={"confirm": "DELETE", "currentPassword": "WrongPassword9!"},
                    headers={"CF-Connecting-IP": f"198.51.100.{200 + idx}"},
                )
                del_statuses.append(r_del_cap.status_code)
            assert 429 in del_statuses

    def test_m13_account_delete_pii_scrub_keyed_ip_hmac_feedback_ip_and_pruning(
        self, app, client, tmp_path, monkeypatch
    ):
        """M13: DELETE /api/account wipes PII across tables & logs; hmac_ip_hash is keyed; feedback.ip==''; pruning cleans expired rows."""
        from aerofuel.db import hmac_ip_hash, prune_expired_pii_and_tokens

        env = _make_isolated_env(
            tmp_path,
            monkeypatch,
            airnav_seed={
                "KSQL": {
                    "icao": "KSQL",
                    "faa": "SQL",
                    "best_price": 7.10,
                    "primary_fuel": "100LL",
                    "fbos": [{"name": "SC FBO", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.10}}}],
                }
            },
        )
        # Keyed HMAC IP hash depends on secret key
        monkeypatch.setenv("AEROFUEL_SECRET_KEY", "secret-key-alpha")
        h1 = hmac_ip_hash("feedback", "203.0.113.55", db_path=env["db_path"])
        monkeypatch.setenv("AEROFUEL_SECRET_KEY", "secret-key-beta")
        h2 = hmac_ip_hash("feedback", "203.0.113.55", db_path=env["db_path"])
        assert len(h1) == 24 and h1 != h2

        with app.app_context():
            victim_email = "scrub.me@flyrv.org"
            victim_ip = "198.51.100.88"
            c_victim = app.test_client()
            c_other = app.test_client()
            _register_and_verify_user(c_other, env["log_path"], "reporter.p3@flyrv.org", password="Password123!")
            _register_and_verify_user(c_victim, env["log_path"], victim_email, password="Password123!")
            victim_uid = env["auth"].get_user_by_email(victim_email)["id"]

            # Submit feedback as victim -> pilot_feedback.ip must be "" while ip_hash is populated
            r_fb = c_victim.post(
                "/api/feedback",
                json={"category": "general", "message": "Testing PII minimization on feedback."},
                headers={"CF-Connecting-IP": victim_ip},
            )
            assert r_fb.status_code == 201
            conn = sqlite3.connect(env["db_path"])
            try:
                fb_row = conn.execute(
                    "SELECT user_id, contact_email, ip, ip_hash FROM pilot_feedback WHERE id = ?",
                    (r_fb.get_json()["id"],),
                ).fetchone()
                assert fb_row[0] == victim_uid
                assert fb_row[1] == victim_email
                assert fb_row[2] == ""
                assert len(fb_row[3]) == 24
            finally:
                conn.close()

            # Submit a quarantined report from other pilot and corroborate as victim
            r_rep = c_other.post(
                "/api/airports/KSQL/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 7.75},
                headers={"CF-Connecting-IP": "198.51.100.89"},
            )
            assert r_rep.status_code == 201
            rep_id = r_rep.get_json()["report"]["id"]
            r_corr = c_victim.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={},
                headers={"CF-Connecting-IP": victim_ip},
            )
            assert r_corr.status_code == 200

            # Delete victim account -> wipes pilot_feedback, pilot_report_corroborations, auth_events, and logs zero email/IP
            r_del = c_victim.delete(
                "/api/account",
                json={"confirm": "DELETE", "currentPassword": "Password123!"},
                headers={"CF-Connecting-IP": victim_ip},
            )
            assert r_del.status_code == 200

            conn = sqlite3.connect(env["db_path"])
            try:
                assert conn.execute("SELECT user_id, contact_email, ip FROM pilot_feedback").fetchone() == (None, "", "")
                assert conn.execute(
                    "SELECT confirmer_user_id, confirmer_email FROM pilot_report_corroborations WHERE report_id = ?",
                    (rep_id,),
                ).fetchone() == (None, "")
                # Zero rows in auth_events retain victim email or user_id
                assert conn.execute(
                    "SELECT COUNT(*) FROM auth_events WHERE email = ? OR user_id = ?",
                    (victim_email, victim_uid),
                ).fetchone()[0] == 0
                del_ev = conn.execute(
                    "SELECT email, user_id, ip_address, detail FROM auth_events WHERE event_type = 'ACCOUNT_DELETED' ORDER BY id DESC LIMIT 1"
                ).fetchone()
                assert del_ev == ("", None, "", f"deleted_user_id={victim_uid}")
            finally:
                conn.close()

            log_lines = open(env["log_path"], "r", encoding="utf-8").read().splitlines()
            del_lines = [ln for ln in log_lines if "ACCOUNT_DELETED" in ln]
            assert del_lines
            assert victim_email not in del_lines[-1]
            assert victim_ip not in del_lines[-1]
            assert f"user_id={victim_uid}" in del_lines[-1]

        # Test prune_expired_pii_and_tokens() on aged rows
        now = 2_000_000_000.0
        fbo_rec = env["fbo_dir"].upsert_fbo(icao="KSQL", name="Prune FBO")
        conn = sqlite3.connect(env["db_path"])
        try:
            conn.execute(
                "INSERT INTO email_verification_codes (email, code_hash, purpose, created_at, expires_at, attempts, used, ip_address) "
                "VALUES ('old@flyrv.org', 'h', 'verify', ?, ?, 0, 0, '1.1.1.1')",
                (now - 200000, now - 100000),
            )
            conn.execute(
                "INSERT INTO users (email, email_verified, created_at, created_iso, status, role) "
                "VALUES ('stale_unverified@flyrv.org', 0, ?, '2020-01-01T00:00:00Z', 'active', 'user')",
                (now - 10 * 86400,),
            )
            conn.execute(
                "INSERT INTO auth_events (event_type, email, user_id, ip_address, detail, created_at, created_iso) "
                "VALUES ('LOGIN_FAILED', 'ancient@flyrv.org', NULL, '1.2.3.4', '', ?, '2020-01-01T00:00:00Z')",
                (now - 120 * 86400,),
            )
            conn.execute(
                "INSERT INTO fbo_update_tokens (token_hash, fbo_id, created_at, expires_at, used_at) "
                "VALUES ('expiredhash123', ?, ?, ?, NULL)",
                (fbo_rec["id"], now - 20 * 86400, now - 10 * 86400),
            )
            conn.commit()
        finally:
            conn.close()

        pruned = prune_expired_pii_and_tokens(env["db_path"], now=now)
        assert pruned["email_verification_codes"] >= 1
        assert pruned["fbo_update_tokens"] >= 1
        assert pruned["unverified_users"] >= 1
        assert pruned["auth_events"] >= 1

    def test_l1_l2_l3_l4_l5_l10_l11_l12_l14_i1_hardening_regressions(
        self, app, client, tmp_path, monkeypatch
    ):
        """Verify L1 cookie default, L2 CSRF, L3 JSON body/errors, L4 demand queue, L5 scanner/admin throttle, L10-L14, I1."""
        import app as app_mod
        import admin_insights
        from aerofuel import routes
        from aerofuel.auth import sanitize_audit_value
        from aerofuel.fbo_comments import FBOCommentStore

        env = _make_isolated_env(
            tmp_path,
            monkeypatch,
            airnav_seed={
                "KSQL": {
                    "icao": "KSQL",
                    "faa": "SQL",
                    "best_price": 6.80,
                    "primary_fuel": "100LL",
                    "fetched_at": "2026-12-15T18:42:11Z",
                    "fbos": [{"name": "Known SQL FBO", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 6.80}}}],
                }
            },
        )
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "p3-admin-tok")
        admin_hdrs = {"X-Admin-Token": "p3-admin-tok"}

        # L1: _resolve_session_cookie_secure defaults True in production
        class _ProdFlaskStub:
            debug = False
            testing = False

        monkeypatch.delenv("AEROFUEL_COOKIE_SECURE", raising=False)
        monkeypatch.delenv("FLASK_DEBUG", raising=False)
        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        saved_pytest = sys.modules.pop("pytest", None)
        try:
            assert app_mod._resolve_session_cookie_secure(_ProdFlaskStub()) is True
        finally:
            if saved_pytest is not None:
                sys.modules["pytest"] = saved_pytest

        with app.app_context():
            # L2: CSRF covers /api/feedback & /api/route/plan and requires https Origin when request.is_secure
            assert client.post(
                "/api/feedback",
                json={"category": "bug", "message": "Cross-site attempt."},
                headers={"Sec-Fetch-Site": "cross-site"},
            ).status_code == 403
            assert client.post(
                "/api/route/plan",
                json={"origin": "KSQL", "destination": "KPAO"},
                headers={"Sec-Fetch-Site": "cross-site"},
            ).status_code == 403
            assert client.post(
                "/api/feedback",
                json={"category": "bug", "message": "HTTP origin on HTTPS request."},
                headers={"Host": "avgas-map.com", "Origin": "http://avgas-map.com"},
                base_url="https://avgas-map.com",
            ).status_code == 403

            # L3: Non-dict JSON body [1] returns 400 (never 500) + API 403/404 return JSON
            for path in ("/api/auth/login", "/api/feedback", "/api/route/plan"):
                r_arr = client.post(path, data="[1]", content_type="application/json")
                assert r_arr.status_code == 400
                assert r_arr.get_json()["status"] == "error"

            r_404 = client.get("/api/nonexistent-phase3-endpoint")
            assert r_404.status_code == 404
            assert r_404.is_json and r_404.get_json()["status"] == "error"

            r_403_ins = client.get("/api/admin/views")
            assert r_403_ins.status_code == 403
            assert r_403_ins.is_json and r_403_ins.get_json()["status"] == "error"

            # L4: Quarantined pilot report does NOT enqueue demand
            c_pilot = app.test_client()
            _register_and_verify_user(c_pilot, env["log_path"], "p3.pilot@flyrv.org", password="Password123!")
            r_q = c_pilot.post(
                "/api/airports/KPAO/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.99},
                headers={"CF-Connecting-IP": "198.51.100.120"},
            )
            assert r_q.status_code == 201
            assert r_q.get_json()["quarantined"] is True
            assert env["warmer"]._pick_next_demand_target() is None

            # L5: Regular signed-in pilot does NOT bypass _ScannerShield
            app_mod.scanner_shield.reset()
            pilot_ip_hdr = {"CF-Connecting-IP": "198.51.100.121"}
            probe_statuses = [
                c_pilot.get(p, headers=pilot_ip_hdr, environ_base={"REMOTE_ADDR": "127.0.0.1"}).status_code
                for p in ("/openapi.json", "/firebase-config.json", "/.vite/manifest.json", "/env.json")
            ]
            assert probe_statuses[:3] == [404, 404, 404]
            assert probe_statuses[3] == 429
            app_mod.scanner_shield.reset()

            # L5: Admin auth failure audit log + throttle (429 + Retry-After)
            routes._ADMIN_AUTH_FAIL_BUCKETS.clear()
            monkeypatch.setattr(routes, "_ADMIN_AUTH_FAIL_LIMIT", 3)
            bf_hdr = {"CF-Connecting-IP": "198.51.100.122"}
            assert client.get("/api/admin/fbos", headers=bf_hdr).status_code == 403
            assert client.get("/api/admin/fbos", headers=bf_hdr).status_code == 403
            r_bf3 = client.get("/api/admin/fbos", headers=bf_hdr)
            assert r_bf3.status_code == 429
            assert int(r_bf3.headers.get("Retry-After", "0")) >= 1
            log_after_bf = open(env["log_path"], "r", encoding="utf-8").read()
            assert "ADMIN_AUTH_FAILED" in log_after_bf
            routes._ADMIN_AUTH_FAIL_BUCKETS.clear()

            # L10: Pipe/newline stripped by sanitize_audit_value
            assert "|" not in sanitize_audit_value("foo|bar\nbaz\rqux")

            # L11: FBOCommentStore & route reject bogus fbo_name when airport has known FBOs
            r_bad_fbo = c_pilot.post(
                "/api/airports/KSQL/fbo-comments",
                json={"fbo_name": "Totally Made Up FBO", "comment": "Bogus FBO should fail."},
                headers={"CF-Connecting-IP": "198.51.100.123"},
            )
            assert r_bad_fbo.status_code == 400
            r_good_fbo = c_pilot.post(
                "/api/airports/KSQL/fbo-comments",
                json={"fbo_name": "Known SQL FBO", "comment": "Great self-serve pump."},
                headers={"CF-Connecting-IP": "198.51.100.123"},
            )
            assert r_good_fbo.status_code == 201

            comm_direct = FBOCommentStore(str(tmp_path / "l11_unit.db"))
            with pytest.raises(ValueError):
                comm_direct.add_comment("KSQL", "Fake FBO", "Hello world", allowed_fbo_names=["Known SQL FBO"])

            # L12: Rate limits on /api/account/preferences & /fbo/update/<token>
            routes._PREFS_USER_BUCKETS.clear()
            routes._FBO_UPDATE_IP_BUCKETS.clear()
            monkeypatch.setattr(routes, "_PREFS_LIMIT_PER_MIN", 2)
            monkeypatch.setattr(routes, "_FBO_UPDATE_LIMIT_PER_MIN", 2)
            assert c_pilot.patch("/api/account/preferences", json={"priority_fuel": "100LL"}).status_code == 200
            assert c_pilot.patch("/api/account/preferences", json={"priority_fuel": "94UL"}).status_code == 200
            r_pref_rl = c_pilot.patch("/api/account/preferences", json={"priority_fuel": "100LL"})
            assert r_pref_rl.status_code == 429 and int(r_pref_rl.headers.get("Retry-After", "0")) >= 1

            fbo_rl_hdr = {"CF-Connecting-IP": "198.51.100.124"}
            assert client.get("/fbo/update/nonexistent-tok", headers=fbo_rl_hdr).status_code == 404
            assert client.get("/fbo/update/nonexistent-tok", headers=fbo_rl_hdr).status_code == 404
            r_fbo_rl = client.get("/fbo/update/nonexistent-tok", headers=fbo_rl_hdr)
            assert r_fbo_rl.status_code == 429 and int(r_fbo_rl.headers.get("Retry-After", "0")) >= 1
            routes._PREFS_USER_BUCKETS.clear()
            routes._FBO_UPDATE_IP_BUCKETS.clear()

            # L14: /api/health minimal for public external visitor (CF-Connecting-IP) vs full for loopback/admin
            r_h_pub = client.get("/api/health", headers={"CF-Connecting-IP": "198.51.100.125"})
            assert r_h_pub.status_code == 200
            assert r_h_pub.get_json() == {"status": "ok"}

            r_h_loop = client.get("/api/health")
            assert r_h_loop.status_code == 200
            h_loop = r_h_loop.get_json()
            assert h_loop["status"] == "ok" and "version" in h_loop and "total_airports" in h_loop

            r_h_adm = client.get("/api/health", headers={"CF-Connecting-IP": "198.51.100.125", **admin_hdrs})
            assert r_h_adm.status_code == 200
            assert "version" in r_h_adm.get_json()

            # L14: Public GET /api/airport/<icao> coarsens fetched_at to YYYY-MM-DD
            r_apt = client.get("/api/airport/KSQL")
            assert r_apt.status_code == 200
            fetched_at = r_apt.get_json()["airport"].get("fetched_at")
            assert fetched_at == "2026-12-15"

        # I1: Admin Insights _AUDIT_LOG_RE matches [SCANNER_BLOCK] and [FBO_ADMIN]
        m_scan = admin_insights._AUDIT_LOG_RE.search(
            "2026-12-15 10:00:00 UTC | [SCANNER_BLOCK] | ip=1.2.3.4 | path=/env.json"
        )
        m_fbo = admin_insights._AUDIT_LOG_RE.search(
            "2026-12-15 10:01:00 UTC | [FBO_ADMIN] | UPSERT | ip=1.2.3.4 | id=1 | icao=KSQL"
        )
        assert m_scan is not None and m_scan.group(1) == "SCANNER_BLOCK"
        assert m_fbo is not None and m_fbo.group(1) == "FBO_ADMIN"

    def test_admin_insights_access_logs_annotate_logged_in_and_ip_associated_users(
        self, app, client, tmp_path, monkeypatch
    ):
        """Admin Insights access/errors/ips views annotate IPs associated with active users, keep raw log clean, and clear after account delete."""
        import admin_insights
        import app as app_mod

        env = _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setattr(admin_insights, "auth_store", env["auth"])
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "portal-secret-annotate")
        portal_hdrs = {"X-Auth-Proxy-Secret": "portal-secret-annotate", "X-Auth-User-Role": "admin"}
        app_mod._LAST_SEEN_USER_IP.clear()

        with app.app_context():
            c_user = app.test_client()
            user_email = "pilot.logs@flyrv.org"
            home_ip = "47.32.160.147"
            roam_ip = "198.51.100.77"
            _register_and_verify_user(
                c_user,
                env["log_path"],
                user_email,
                password="StrongPassword123!",
            )
            # Log in from home_ip so home_ip is recorded in auth_events + users.last_ip
            assert c_user.post(
                "/api/auth/login",
                json={"email": user_email, "password": "StrongPassword123!"},
                headers={"CF-Connecting-IP": home_ip},
            ).status_code == 200

            # Visit while logged in from a roamed IP -> touch_user_ip updates users.last_ip
            assert c_user.get("/api/airport/KSQL", headers={"CF-Connecting-IP": roam_ip}).status_code == 200
            # Anonymous visit from original home IP -> still associated via auth_events
            assert client.get("/api/airport/KSQL", headers={"CF-Connecting-IP": home_ip}).status_code == 200

            # Raw aerofuel.log stays clean (no duplicated email on [ACCESS] lines)
            raw_lines = [ln for ln in open(env["log_path"], encoding="utf-8").read().splitlines() if "[ACCESS]" in ln]
            assert raw_lines and all(user_email not in ln for ln in raw_lines)

            # Admin Insights /access annotates both IPs and supports searching by email
            r_acc = client.get(f"/api/admin/views/access?q={user_email}", headers=portal_hdrs)
            assert r_acc.status_code == 200
            acc_lines = r_acc.get_json()["lines"]
            assert any(f"ip={home_ip} ({user_email})" in ln for ln in acc_lines)
            assert any(f"ip={roam_ip} ({user_email})" in ln for ln in acc_lines)

            # Admin Insights /ips includes user column
            r_ips = client.get("/api/admin/views/ips", headers=portal_hdrs)
            assert r_ips.status_code == 200
            rows_by_ip = {row["ip"]: row for row in r_ips.get_json()["rows"]}
            assert rows_by_ip[home_ip]["user"] == user_email
            assert rows_by_ip[roam_ip]["user"] == user_email

            # Deleting the user immediately removes IP annotations from Admin Insights views
            r_del = c_user.delete(
                "/api/account",
                json={"confirm": "DELETE", "currentPassword": "StrongPassword123!"},
                headers={"CF-Connecting-IP": roam_ip},
            )
            assert r_del.status_code == 200
            r_acc_after = client.get(f"/api/admin/views/access?q={user_email}", headers=portal_hdrs)
            assert r_acc_after.status_code == 200
            assert not any(f"({user_email})" in ln for ln in r_acc_after.get_json()["lines"])
            r_ips_after = client.get("/api/admin/views/ips", headers=portal_hdrs)
            rows_after = {row["ip"]: row for row in r_ips_after.get_json()["rows"]}
            assert rows_after[home_ip]["user"] == "-"
            assert rows_after[roam_ip]["user"] == "-"


class TestPhase4InfraHardening:
    """Phase 4 regression tests: container isolation, log safety, umask 077, encrypted backups, and supply-chain locks."""

    def test_dockerfile_compose_and_requirements_lock_hardening(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        dockerfile = open(os.path.join(repo_root, "Dockerfile"), encoding="utf-8").read()
        compose = open(os.path.join(repo_root, "docker-compose.yml"), encoding="utf-8").read()
        lock_text = open(os.path.join(repo_root, "requirements.lock"), encoding="utf-8").read()

        # Dockerfile pins digest, uses --require-hashes on requirements.lock, and sets umask 077
        assert re.search(r"FROM\s+python:3\.12-slim@sha256:[0-9a-f]{64}", dockerfile)
        assert "--require-hashes -r requirements.lock" in dockerfile
        assert "umask 077" in dockerfile

        # requirements.lock pins hashes for every non-comment package line
        pkg_lines = [
            ln.strip()
            for ln in lock_text.splitlines()
            if ln.strip() and not ln.strip().startswith("#") and not ln.strip().startswith("--hash=")
        ]
        assert len(pkg_lines) >= 10
        assert all("==" in ln for ln in pkg_lines)
        assert lock_text.count("--hash=sha256:") >= len(pkg_lines)

        # docker-compose.yml isolates avgas-warmer from .env secrets, uses warmer.log, mode=ro healthcheck, logging & cpus
        assert "avgas-warmer:" in compose
        warmer_section = compose.split("avgas-warmer:", 1)[1]
        assert "env_file:" not in warmer_section
        assert "AEROFUEL_LOG_FILE=/app/data/warmer.log" in warmer_section
        assert "file:/app/data/aerofuel.db?mode=ro" in warmer_section
        assert "umask 077" in warmer_section
        assert compose.count("max-size:") == 2
        assert compose.count("max-file:") == 2
        assert compose.count("cpus:") == 2

    def test_warmer_worker_load_local_env_excludes_secrets(self, tmp_path, monkeypatch):
        import warmer_worker

        fake_script = tmp_path / "warmer_worker.py"
        fake_script.write_text("# stub\n", encoding="utf-8")
        (tmp_path / ".env").write_text(
            "AEROFUEL_SECRET_KEY=supersecret\n"
            "SMTP_PASSWORD=gmailpass\n"
            "TURNSTILE_SECRET=cfsecret\n"
            "AIRNAV_WARMER_INTERVAL_SECONDS=900\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(warmer_worker, "__file__", str(fake_script))
        for k in ("AEROFUEL_SECRET_KEY", "SMTP_PASSWORD", "TURNSTILE_SECRET", "AIRNAV_WARMER_INTERVAL_SECONDS"):
            monkeypatch.delenv(k, raising=False)
        warmer_worker._load_local_env()
        assert os.environ.get("AIRNAV_WARMER_INTERVAL_SECONDS") == "900"
        assert "AEROFUEL_SECRET_KEY" not in os.environ
        assert "SMTP_PASSWORD" not in os.environ
        assert "TURNSTILE_SECRET" not in os.environ

    def test_locked_rotating_file_logger_handles_rollover_and_0600_perms(self, tmp_path):
        from aerofuel.auth import _LockedRotatingFileHandler, get_rotating_file_logger

        log_path = str(tmp_path / "multi_proc_test.log")
        logger = get_rotating_file_logger(log_path, max_bytes=256, backup_count=2)
        assert any(isinstance(h, _LockedRotatingFileHandler) for h in logger.handlers)
        for i in range(25):
            logger.info("2026-12-31 00:00:00 UTC | [ACCESS] | ip=1.2.3.4 | GET /api/airport/KSQL | 200 | #%02d", i)
        assert os.path.isfile(log_path)
        assert os.path.isfile(f"{log_path}.1")
        mode = os.stat(log_path).st_mode & 0o777
        assert mode == 0o600

    def test_backup_db_script_encrypts_mirror_with_openssl_cert(self, tmp_path):
        import gzip
        import shutil
        import subprocess

        if not shutil.which("openssl"):
            pytest.skip("openssl not installed")

        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        script_path = os.path.join(repo_root, "deploy", "backup-db.sh")
        db_file = tmp_path / "aerofuel.db"
        conn = sqlite3.connect(str(db_file))
        conn.execute("CREATE TABLE t (k TEXT)")
        conn.execute("INSERT INTO t VALUES ('hello-phase4')")
        conn.commit()
        conn.close()

        key_file = tmp_path / "priv.key"
        cert_file = tmp_path / "pub.crt"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key_file), "-out", str(cert_file),
                "-days", "1", "-subj", "/CN=TestBackup",
            ],
            check=True,
            capture_output=True,
        )

        ssd_dir = tmp_path / "ssd_backups"
        usb_dir = tmp_path / "usb_backups"
        env = os.environ.copy()
        env.update(
            {
                "AEROFUEL_DB_PATH": str(db_file),
                "AEROFUEL_BACKUP_DIR": str(ssd_dir),
                "AEROFUEL_MIRROR_BACKUP_DIR": str(usb_dir),
                "AEROFUEL_BACKUP_CERT": str(cert_file),
                "AEROFUEL_BACKUP_REQUIRE_MOUNTPOINTS": "0",
            }
        )
        res = subprocess.run(["bash", script_path], env=env, check=True, capture_output=True, text=True)
        assert "OpenSSL-encrypted backup" in res.stdout

        ssd_files = list(ssd_dir.glob("aerofuel-*.db.gz"))
        usb_files = list(usb_dir.glob("aerofuel-*.db.gz.p7m"))
        assert len(ssd_files) == 1
        assert len(usb_files) == 1
        assert (os.stat(ssd_files[0]).st_mode & 0o777) == 0o600
        # Encrypted USB copy must NOT be plaintext gzip
        assert usb_files[0].read_bytes()[:2] != b"\x1f\x8b"

        # Decrypt USB copy with private key and verify SQLite contents
        dec_gz = tmp_path / "restored.db.gz"
        subprocess.run(
            [
                "openssl", "cms", "-decrypt", "-inform", "DER",
                "-in", str(usb_files[0]), "-inkey", str(key_file), "-out", str(dec_gz),
            ],
            check=True,
            capture_output=True,
        )
        dec_db = tmp_path / "restored.db"
        dec_db.write_bytes(gzip.decompress(dec_gz.read_bytes()))
        rconn = sqlite3.connect(str(dec_db))
        try:
            assert rconn.execute("SELECT k FROM t").fetchall() == [("hello-phase4",)]
        finally:
            rconn.close()
