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
    auth = AuthStore(db_path, **(auth_kwargs or {"email_window_limit": 20, "ip_hourly_limit": 100}))
    fbo_dir = FBODirectoryStore(db_path)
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
            assert client.get("/api/fuel-prices").status_code == 403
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
                "nasr_check_interval_hours",
            }
            for hidden in ("airports_csv_mtime", "service", "source_url", "nasr_active"):
                assert hidden not in pub_s

            adm_status = client.get("/api/ourairports/status", headers=admin_hdrs)
            assert adm_status.status_code == 200
            adm_s = adm_status.get_json()
            assert "service" in adm_s
            assert "source_url" in adm_s
            assert "nasr_active" in adm_s

    def test_fuel_prices_reload_flag_and_auth_me_minimization(self, app, client, tmp_path, monkeypatch):
        """Verify /api/fuel-prices 403 public, /api/airports?reload=1 ignored public, /api/auth/me omits smtp_configured."""
        env = _make_isolated_env(tmp_path, monkeypatch)
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "min-admin-token")
        admin_hdrs = {"X-Admin-Token": "min-admin-token"}

        with app.app_context():
            assert client.get("/api/fuel-prices").status_code == 403
            assert client.get("/api/fuel-prices", headers=admin_hdrs).status_code == 200

            r_base = client.get("/api/airports")
            etag = r_base.headers["ETag"]
            # Public ?reload=1 must NOT bypass ETag/304 or switch Cache-Control to no-store
            r_pub_reload = client.get("/api/airports?reload=1")
            assert r_pub_reload.status_code == 200
            assert "public, max-age=60" in r_pub_reload.headers.get("Cache-Control", "")
            assert client.get("/api/airports?reload=1", headers={"If-None-Match": etag}).status_code == 304

            # Admin ?reload=1 bypasses 304 and sets no-store
            r_adm_reload = client.get(
                "/api/airports?reload=1",
                headers={"If-None-Match": etag, **admin_hdrs},
            )
            assert r_adm_reload.status_code == 200
            assert r_adm_reload.headers.get("Cache-Control") == "no-store"

            # /api/auth/me omits smtp_configured when unauthenticated, includes when authenticated
            me_anon = client.get("/api/auth/me").get_json()
            assert me_anon["authenticated"] is False
            assert "smtp_configured" not in me_anon

            _register_and_verify_user(client, env["log_path"], "pilot.me@flyrv.org")
            me_auth = client.get("/api/auth/me").get_json()
            assert me_auth["authenticated"] is True
            assert "smtp_configured" in me_auth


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
            # AirNav fuel routing is retired everywhere (410 Gone) for both public and admin callers
            r_unauth = client.get("/api/airnav/route?origin=KSQL&destination=KDEN&range=400&source=airnav")
            assert r_unauth.status_code == 410
            r_plan_get = client.get("/api/route/plan?origin=KSQL&destination=KDEN&source=airnav")
            assert r_plan_get.status_code == 410
            r_plan_post = client.post(
                "/api/route/plan",
                json={"origin": "KSQL", "destination": "KDEN", "source": "airnav"},
                headers={"X-Admin-Token": "route-admin-secret"},
            )
            assert r_plan_post.status_code == 410
            assert len(calls) == 0

            # Local router sliding-window per-IP throttle applies across /api/airnav/route and /api/route/plan
            routes._LOCAL_ROUTE_IP_BUCKETS.clear()
            monkeypatch.setattr(routes, "_LOCAL_ROUTE_IP_LIMIT", 2)
            monkeypatch.setattr(routes, "_LOCAL_ROUTE_WINDOW_SECONDS", 60)
            hdrs = {"CF-Connecting-IP": "198.51.100.200"}
            # First two attempts consume budget (regardless of 200/404 route result)
            r1 = client.get("/api/airnav/route?origin=KSQL&destination=KPAO&range=400", headers=hdrs)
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
            # Register -> verify account
            _register_and_verify_user(client, env["log_path"], email, password="InitialPass1!")
            assert client.post("/api/auth/logout").status_code == 200

            # Issue a RESET code via forgot-password
            r_fg = client.post("/api/auth/forgot-password", json={"email": email})
            assert r_fg.status_code == 200
            log_text = open(env["log_path"], "r", encoding="utf-8").read()
            reset_code = re.findall(rf"DEV_RESET_CODE \| [^|\n]+ \| email={re.escape(email)} \| code=(\d{{6}})", log_text)[-1]

            # Attempting to use reset_code on /api/auth/verify-code MUST fail
            r_cross1 = client.post("/api/auth/verify-code", json={"email": email, "code": reset_code})
            assert r_cross1.status_code == 400

            # Issue a VERIFY code via request-code
            r_rc = client.post("/api/auth/request-code", json={"email": email})
            assert r_rc.status_code == 200
            log_text2 = open(env["log_path"], "r", encoding="utf-8").read()
            verify_code = re.findall(rf"DEV_CODE_CODE \| [^|\n]+ \| email={re.escape(email)} \| code=(\d{{6}})", log_text2)[-1]

            # Attempting to use verify_code on /api/auth/reset-password MUST fail
            r_cross2 = client.post(
                "/api/auth/reset-password",
                json={"email": email, "code": verify_code, "password": "NewPassword99!"},
            )
            assert r_cross2.status_code == 400

            # Using reset_code on /api/auth/reset-password succeeds
            r_ok = client.post(
                "/api/auth/reset-password",
                json={"email": email, "code": reset_code, "password": "NewPassword99!"},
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
            r_dev = client.post("/api/auth/request-code", json={"email": "dev.pilot@flyrv.org"}, headers=hdrs)
            assert r_dev.status_code == 200
            assert r_dev.get_json()["dev_log_only"] is True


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
            assert "script-src 'self' https://unpkg.com" in csp
            assert "object-src 'none'" in csp
            assert "frame-ancestors 'none'" in csp
            img_src_dir = next(
                (part.strip() for part in csp.split(";") if part.strip().startswith("img-src ")),
                "",
            )
            assert "https://unpkg.com" in img_src_dir
            script_src_dir = next(
                (part.strip() for part in csp.split(";") if part.strip().startswith("script-src ")),
                "",
            )
            assert "'unsafe-inline'" not in script_src_dir

            # Sensitive routes: no-referrer & Cache-Control: no-store, private
            r_admin = client.get("/admin/fbos", headers=admin_hdrs)
            assert r_admin.status_code == 200
            assert r_admin.headers.get("Referrer-Policy") == "no-referrer"
            assert r_admin.headers.get("Cache-Control") == "no-store, private"
            assert r_admin.headers.get("Pragma") == "no-cache"
            assert "script-src 'self' https://unpkg.com" in (r_admin.headers.get("Content-Security-Policy") or "")

            r_fbo = client.get(f"/fbo/update/{tok}")
            assert r_fbo.status_code == 200
            assert r_fbo.headers.get("Referrer-Policy") == "no-referrer"
            assert r_fbo.headers.get("Cache-Control") == "no-store, private"
            assert "script-src 'self' https://unpkg.com" in (r_fbo.headers.get("Content-Security-Policy") or "")

            r_me = client.get("/api/auth/me")
            assert r_me.headers.get("Cache-Control") == "no-store, private"
            assert r_me.headers.get("X-Robots-Tag") == "noindex, nofollow"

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
        """GET /robots.txt disallows /api/, /admin/, /fbo/, blocks AI scrapers, and is cacheable."""
        resp = client.get("/robots.txt")
        assert resp.status_code == 200
        assert "text/plain" in (resp.headers.get("Content-Type") or "")
        assert "max-age=86400" in (resp.headers.get("Cache-Control") or "")
        body = resp.data.decode("utf-8")
        assert "User-agent: GPTBot" in body
        assert "User-agent: ClaudeBot" in body
        assert "User-agent: CCBot" in body
        assert "Disallow: /api/" in body
        assert "Disallow: /admin/" in body
        assert "Disallow: /fbo/" in body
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
