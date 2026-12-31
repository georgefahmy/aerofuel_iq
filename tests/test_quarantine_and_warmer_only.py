#!/usr/bin/env python3
"""
Tests for AvGas Map v4.1.0:
  1. Warmer-only AirNav policy (zero user-triggered live AirNav calls)
  2. Pilot price-report quarantine against recent/reliable AirNav quotes
  3. Personal display overlay for the reporting user vs unchanged public baseline
  4. Peer confirmation, self-confirm rejection, and matching-report consensus promotion
  5. Automatic quarantine reconciliation when the background warmer updates AirNav data
"""

import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app
from aerofuel import core, routes
from aerofuel.pilot_reports import evaluate_airnav_baseline, should_quarantine_price


def _register_and_login(client, email, password="StrongPassword123!", ip="198.51.100.10"):
    """Helper to register, verify via test code, and log in a pilot user."""
    headers = {"CF-Connecting-IP": ip, "X-Requested-With": "XMLHttpRequest"}
    r_reg = client.post(
        "/api/auth/register",
        json={"email": email, "password": password},
        headers=headers,
    )
    assert r_reg.status_code in (200, 201), r_reg.get_json()
    # Read the latest 6-digit verification code directly from auth store test DB
    code = r_reg.get_json().get("dev_code")
    if not code:
        # Fallback: issue a fresh code via store directly for hermetic verification
        issued = core.auth_store.create_verification_code(email, ip=ip, require_existing=False, purpose="verify")
        code = issued["code"]
    r_ver = client.post(
        "/api/auth/verify-code",
        json={"email": email, "code": code},
        headers=headers,
    )
    assert r_ver.status_code == 200, r_ver.get_json()
    return r_ver.get_json()["user"]


def _seed_airnav_quote(icao, price, quote_date, fetched_at_offset_sec=0):
    now = time.time() - fetched_at_offset_sec
    fetched_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    rec = {
        "icao": icao,
        "best_price": price,
        "primary_fuel": "100LL",
        "fuels_available": ["100LL"],
        "last_updated": quote_date,
        "fetched_at": fetched_iso,
        "no_fuel_reported": False,
        "fbos": [
            {
                "name": "Test FBO",
                "brand": "AVFUEL",
                "phone": "650-555-0100",
                "quote_date": quote_date,
                "fuels": {
                    "100LL_SS": {
                        "price": price,
                        "type": "100LL",
                        "service": "Self-Serve",
                        "label": "100LL Avgas (Self-Serve)",
                    }
                },
            }
        ],
    }
    core.airnav.save_to_cache(icao, rec)
    return rec


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Isolate SQLite auth/pilot/airnav/price stores into a temp DB per test."""
    from aerofuel.airnav_client import AirNavClient
    from aerofuel.auth import AuthStore
    from aerofuel.cache_warmer import AirNavCacheWarmer
    from aerofuel.pilot_reports import PilotReportStore
    from aerofuel.price_intelligence import PriceIntelligenceStore

    db_file = str(tmp_path / "test_v41.db")
    monkeypatch.setenv("AEROFUEL_ADMIN_EMAILS", "admin@rv7flyer.org")
    t_airnav = AirNavClient(db_path=db_file, request_delay=0.0)
    t_pilot = PilotReportStore(db_path=db_file, ip_hourly_limit=50, dup_cooldown_seconds=0)
    t_auth = AuthStore(db_path=db_file)
    t_intel = PriceIntelligenceStore(db_path=db_file)
    t_warmer = AirNavCacheWarmer(airnav_client=t_airnav, data_dir=core.DATA_DIR, enabled=False)

    for mod in (core, routes):
        if hasattr(mod, "airnav"):
            monkeypatch.setattr(mod, "airnav", t_airnav)
        if hasattr(mod, "pilot_reports"):
            monkeypatch.setattr(mod, "pilot_reports", t_pilot)
        if hasattr(mod, "auth_store"):
            monkeypatch.setattr(mod, "auth_store", t_auth)
        if hasattr(mod, "price_intel"):
            monkeypatch.setattr(mod, "price_intel", t_intel)
        if hasattr(mod, "cache_warmer"):
            monkeypatch.setattr(mod, "cache_warmer", t_warmer)

    # Clear SMTP env so verification codes work hermetically in testing mode
    monkeypatch.delenv("SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASS", raising=False)
    monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "test-admin-secret-410")

    # Reset catalog in-memory cache cleanly after test
    orig_cat = core._catalog_cache
    orig_raw = core._summary_bytes_cache
    orig_gz = core._summary_gzip_cache
    orig_etag = core._summary_etag_cache
    orig_dirty = core._summary_dirty
    app.config["TESTING"] = True
    try:
        yield {
            "airnav": t_airnav,
            "pilot": t_pilot,
            "auth": t_auth,
            "intel": t_intel,
            "warmer": t_warmer,
        }
    finally:
        core._catalog_cache = orig_cat
        core._summary_bytes_cache = orig_raw
        core._summary_gzip_cache = orig_gz
        core._summary_etag_cache = orig_etag
        core._summary_dirty = orig_dirty


class TestWarmerOnlyAirNavPolicy:
    def test_public_users_cannot_trigger_live_airnav_calls(self, isolated_env, monkeypatch):
        airnav_calls = []

        def _fail_live(*args, **kwargs):
            airnav_calls.append((args, kwargs))
            raise AssertionError("Public request must NEVER call fetch_local_fuel_prices!")

        drain_calls = []
        monkeypatch.setattr(isolated_env["airnav"], "fetch_local_fuel_prices", _fail_live)
        monkeypatch.setattr(isolated_env["warmer"], "trigger_demand_drain", lambda: drain_calls.append(1))

        with app.test_client() as client:
            pub_hdrs = {"CF-Connecting-IP": "198.51.100.11"}

            # 1. All /api/airnav* and admin refresh endpoints reject public callers with 403
            r_ref = client.get("/api/airnav?icao=KSQL&refresh=1", headers=pub_hdrs)
            assert r_ref.status_code == 403
            assert r_ref.get_json()["live_refresh_disabled"] is True

            r_uncached = client.get("/api/airnav?icao=KSQL", headers=pub_hdrs)
            assert r_uncached.status_code == 403

            r_path = client.get("/api/airnav/KSQL", headers=pub_hdrs)
            assert r_path.status_code == 403

            r_health = client.get("/api/airnav/health", headers=pub_hdrs)
            assert r_health.status_code == 403

            r_adm_ref = client.post(
                "/api/admin/airports/KSQL/refresh",
                headers={**pub_hdrs, "X-Requested-With": "XMLHttpRequest"},
            )
            assert r_adm_ref.status_code == 403

            # Public calls must NEVER enqueue into warmer_queue
            assert isolated_env["warmer"]._pick_next_demand_target() is None

            # 2. Public airport reads strictly serve local SQLite database with 0 AirNav calls
            today_iso = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 5 * 86400))
            _seed_airnav_quote("KSQL", 7.10, today_iso, fetched_at_offset_sec=5 * 86400)
            isolated_env["airnav"].set_cache_timestamp("KSQL", time.time() - 5 * 86400)

            r_apt = client.get("/api/airport/KSQL", headers=pub_hdrs)
            assert r_apt.status_code == 200
            assert r_apt.get_json()["airport"]["best_price"] == 7.10
            assert isolated_env["warmer"]._pick_next_demand_target() is None

        assert airnav_calls == []
        assert drain_calls == []


class TestPriceReportQuarantineAndConsensus:
    def test_quarantine_personal_view_and_peer_confirmation_promotion(self, isolated_env):
        # Seed a recent (2-day-old) reliable AirNav quote at KSQL ($7.10)
        recent_date = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 2 * 86400))
        _seed_airnav_quote("KSQL", 7.10, recent_date)

        # Pilot A signs in and reports a different price ($7.85 — higher than AirNav!)
        client_a = app.test_client()
        client_b = app.test_client()
        client_anon = app.test_client()
        if True:
            _register_and_login(client_a, "pilot_a@rv7flyer.org", ip="198.51.100.21")
            _register_and_login(client_b, "pilot_b@rv7flyer.org", ip="198.51.100.22")

            r_sub = client_a.post(
                "/api/airports/KSQL/report-price",
                json={
                    "fuel_type": "100LL",
                    "service_type": "Self-Serve",
                    "price": 7.85,
                    "fbo_name": "Self-Serve Island",
                    "notes": "Just topped off",
                },
                headers={"CF-Connecting-IP": "198.51.100.21", "X-Requested-With": "XMLHttpRequest"},
            )
            assert r_sub.status_code == 201, r_sub.get_json()
            d_sub = r_sub.get_json()
            assert d_sub["quarantined"] is True
            assert d_sub["report"]["status"] == "quarantined"
            assert d_sub["report"]["baseline_price"] == 7.10
            # Reporter immediately sees their own reported price ($7.85, even though higher than $7.10!)
            assert d_sub["airport"]["best_price"] == 7.85
            assert d_sub["airport"]["has_personal_quarantined"] is True
            rep_id = d_sub["report"]["id"]

            # Pilot A's /api/auth/me returns their personal quarantined report for map overlay
            r_me = client_a.get("/api/auth/me")
            q_list = r_me.get_json().get("quarantined_reports", [])
            assert len(q_list) == 1
            assert q_list[0]["icao"] == "KSQL"
            assert q_list[0]["price"] == 7.85

            # Pilot A's /api/airport/KSQL continues showing $7.85 for Pilot A
            r_apt_a = client_a.get("/api/airport/KSQL").get_json()
            assert r_apt_a["airport"]["best_price"] == 7.85
            assert r_apt_a["pending_reports"][0]["is_mine"] is True
            assert r_apt_a["pending_reports"][0]["can_confirm"] is False

            # Anonymous visitor STILL sees AirNav's $7.10 (NOT poisoned!), plus sanitized pending report
            r_apt_anon = client_anon.get("/api/airport/KSQL").get_json()
            assert r_apt_anon["airport"]["best_price"] == 7.10
            assert len(r_apt_anon["pending_reports"]) == 1
            assert r_apt_anon["pending_reports"][0]["price"] == 7.85
            assert "reporter_email" not in r_apt_anon["pending_reports"][0]

            # Anonymous cannot confirm a quarantined price update (requires verified account)
            r_anon_conf = client_anon.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.23", "X-Requested-With": "XMLHttpRequest"},
            )
            assert r_anon_conf.status_code == 401

            # Pilot A CANNOT self-confirm their own quarantined report
            r_self = client_a.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.21", "X-Requested-With": "XMLHttpRequest"},
            )
            assert r_self.status_code == 400

            # Pilot B confirms Pilot A's pending report -> promoted to active for everyone!
            r_conf_b = client_b.post(
                f"/api/airports/KSQL/quarantined-reports/{rep_id}/confirm",
                json={},
                headers={"CF-Connecting-IP": "198.51.100.22", "X-Requested-With": "XMLHttpRequest"},
            )
            assert r_conf_b.status_code == 200, r_conf_b.get_json()
            d_cb = r_conf_b.get_json()
            assert d_cb["promoted"] is True
            assert d_cb["report"]["status"] == "active"
            assert d_cb["pending_reports"] == []

            # Now anonymous visitor sees the promoted pilot report ($7.85) in FBO list!
            r_apt_after = client_anon.get("/api/airport/KSQL").get_json()
            assert any(
                fbo.get("pilot_reported") and any(f.get("price") == 7.85 for f in (fbo.get("fuels") or {}).values())
                for fbo in r_apt_after["airport"].get("fbos", [])
            )

    def test_matching_second_pilot_report_auto_promotes_quarantine(self, isolated_env):
        recent_date = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 1 * 86400))
        _seed_airnav_quote("KPAO", 7.60, recent_date)

        client_a = app.test_client()
        client_b = app.test_client()
        if True:
            _register_and_login(client_a, "p1@rv7flyer.org", ip="198.51.100.31")
            _register_and_login(client_b, "p2@rv7flyer.org", ip="198.51.100.32")

            r1 = client_a.post(
                "/api/airports/KPAO/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.95},
                headers={"CF-Connecting-IP": "198.51.100.31", "X-Requested-With": "XMLHttpRequest"},
            )
            assert r1.status_code == 201
            assert r1.get_json()["quarantined"] is True

            # Pilot B independently submits $6.98 (within $0.05) -> auto-promotes!
            r2 = client_b.post(
                "/api/airports/KPAO/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.98},
                headers={"CF-Connecting-IP": "198.51.100.32", "X-Requested-With": "XMLHttpRequest"},
            )
            assert r2.status_code == 201
            d2 = r2.get_json()
            assert d2["quarantined"] is False
            assert d2["promoted_by_consensus"] is True
            assert d2["report"]["status"] == "active"

    def test_stale_airnav_quote_also_quarantines_until_second_pilot_confirms(self, isolated_env):
        # All non-admin single-pilot reports require a 2nd pilot confirmation, even against stale quotes
        stale_date = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 45 * 86400))
        _seed_airnav_quote("KSQL", 7.10, stale_date)

        with app.test_client() as client_a:
            _register_and_login(client_a, "stale_ok@rv7flyer.org", ip="198.51.100.41")
            r = client_a.post(
                "/api/airports/KSQL/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.45},
                headers={"CF-Connecting-IP": "198.51.100.41", "X-Requested-With": "XMLHttpRequest"},
            )
            assert r.status_code == 201
            assert r.get_json()["quarantined"] is True
            assert r.get_json()["report"]["status"] == "quarantined"

    def test_warmer_feed_update_reconciles_quarantined_reports(self, isolated_env):
        recent_date = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 2 * 86400))
        _seed_airnav_quote("KSQL", 7.10, recent_date)

        with app.test_client() as client_a:
            user_a = _register_and_login(client_a, "feed_sync@rv7flyer.org", ip="198.51.100.51")
            r = client_a.post(
                "/api/airports/KSQL/report-price",
                json={"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.55},
                headers={"CF-Connecting-IP": "198.51.100.51", "X-Requested-With": "XMLHttpRequest"},
            )
            assert r.status_code == 201
            assert r.get_json()["quarantined"] is True

            # Background warmer updates KSQL to $6.55 -> quarantined report marked confirmed_by_feed!
            today_date = time.strftime("%Y-%m-%d", time.gmtime(time.time()))
            updated_feed = _seed_airnav_quote("KSQL", 6.55, today_date)
            res = isolated_env["pilot"].reconcile_quarantined_with_feed("KSQL", updated_feed)
            assert res["confirmed_by_feed"] == 1
            assert isolated_env["pilot"].get_user_quarantined_reports(user_a["id"]) == []
