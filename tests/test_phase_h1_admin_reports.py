#!/usr/bin/env python3
"""Offline test suite for Phase H1 (v4.13.0):
- PilotReportStore.update_report(), list_reports(), get_report_by_id(), and remove_report() (active & quarantined)
- FeedbackStore status lifecycle (default 'new', update_feedback_status, count_feedback_by_status, delete_feedback)
- Flask API integration for /api/admin/reports, /api/admin/feedback, save_fbo_to_directory -> fbo_directory,
  strict 401/403 access control for anonymous & non-admin signed-in users, and /api/airport/<icao> report_id & pending_reports
- Admin Console (/admin/fbos) tabs, #edit-report-modal, v4.13.0 badge, strict CSP (zero inline JS/handlers),
  and static/js/app.js smoke checks (btn-cancel-report-price, data-profile-tab="admin").
"""

from __future__ import annotations

import os
import re
import sys
from typing import Any, Dict

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from aerofuel.feedback import FeedbackStore
from aerofuel.fx import cad_per_litre_to_usd_per_gal
from aerofuel.pilot_reports import PilotReportStore


# ============================================================================
# 1. PilotReportStore Unit Tests (update_report, list_reports, remove_report)
# ============================================================================


class TestPilotReportStoreAdminOps:
    def test_update_report_edits_fields_currency_and_promotes_quarantined(self, tmp_path):
        db_path = str(tmp_path / "pilot_reports_h1.db")
        store = PilotReportStore(db_path)

        # Non-admin submission is quarantined by default
        rep = store.submit_report(
            icao="KBDN",
            fuel_type="100LL",
            service_type="Self-Serve",
            price=6.45,
            fbo_name="Self-Serve Island",
            notes="Pump 1",
            ip="198.51.100.11",
            is_admin=False,
            user_id=101,
            reporter_email="pilot@avgas-pilot.org",
        )
        assert rep["status"] == "quarantined"
        assert rep["fbo_name"] == "Self-Serve Island"
        rep_id = rep["id"]

        # Edit FBO name, fuel grade, service type, USD/gal price, notes, and promote to active
        updated = store.update_report(
            rep_id,
            fbo_name="<b>Skyservice</b>",
            fuel_type="94UL",
            service_type="Full-Serve",
            price=6.89,
            currency="USD",
            unit="gal",
            notes="Verified at counter <i>today</i>",
            status="active",
        )
        assert updated is not None
        assert updated["id"] == rep_id
        assert updated["icao"] == "KBDN"
        assert updated["fbo_name"] == "Skyservice"
        assert updated["fuel_type"] == "94UL"
        assert updated["service_type"] == "Full-Serve"
        assert updated["price"] == pytest.approx(6.89, abs=0.01)
        assert updated["native_currency"] == "USD"
        assert updated["native_unit"] == "gal"
        assert updated["notes"] == "Verified at counter today"
        assert updated["status"] == "active"
        assert not updated.get("quarantine_reason")

        # Update price in CAD/L -> converts cleanly to canonical USD/gal & records native CAD/L fields
        cad_l_price = 2.25
        fx_rate = 1.38
        expected_usd = round(cad_per_litre_to_usd_per_gal(cad_l_price, fx_rate), 2)
        updated_ca = store.update_report(
            rep_id,
            price=cad_l_price,
            currency="CAD",
            unit="L",
            usd_cad=fx_rate,
        )
        assert updated_ca is not None
        assert updated_ca["price"] == pytest.approx(expected_usd, abs=0.01)
        assert updated_ca["native_price"] == pytest.approx(cad_l_price, abs=0.005)
        assert updated_ca["native_currency"] == "CAD"
        assert updated_ca["native_unit"] == "L"
        assert updated_ca["fx_usd_cad"] == pytest.approx(fx_rate, abs=0.001)

        # Verify persistence via get_report_by_id & list_reports
        fetched = store.get_report_by_id(rep_id)
        assert fetched is not None
        assert fetched["fbo_name"] == "Skyservice"
        assert fetched["status"] == "active"
        assert store.get_report_by_id(999999) is None

        # Nonexistent ID returns None
        assert store.update_report(999999, fbo_name="Ghost FBO") is None

    def test_update_report_rejects_invalid_inputs(self, tmp_path):
        db_path = str(tmp_path / "pilot_reports_invalid.db")
        store = PilotReportStore(db_path)

        rep = store.submit_report(
            icao="KSQL",
            fuel_type="100LL",
            service_type="Self-Serve",
            price=6.50,
            fbo_name="Rabbit Aviation",
            ip="198.51.100.12",
            is_admin=True,
        )
        rep_id = rep["id"]

        # Out-of-bounds USD/gal prices
        for bad_price in (0.10, 99.0):
            with pytest.raises(ValueError):
                store.update_report(rep_id, price=bad_price, currency="USD", unit="gal")

        # Out-of-bounds CAD/L prices
        for bad_cad in (0.10, 99.0):
            with pytest.raises(ValueError):
                store.update_report(rep_id, price=bad_cad, currency="CAD", unit="L")

        # Invalid fuel grade
        with pytest.raises(ValueError):
            store.update_report(rep_id, fuel_type="Diesel-X")

        # Invalid status
        with pytest.raises(ValueError):
            store.update_report(rep_id, status="approved_magic")

        # Original row unchanged after rejected updates
        unchanged = store.get_report_by_id(rep_id)
        assert unchanged is not None
        assert unchanged["price"] == pytest.approx(6.50, abs=0.01)
        assert unchanged["fuel_type"] == "100LL"
        assert unchanged["status"] == "active"

    def test_list_reports_filtering_counts_and_remove_active_and_quarantined(self, tmp_path):
        db_path = str(tmp_path / "pilot_reports_list_remove.db")
        store = PilotReportStore(db_path)

        rep_active = store.submit_report(
            icao="KBDN",
            fuel_type="100LL",
            service_type="Self-Serve",
            price=6.15,
            fbo_name="Bend Self-Serve",
            ip="198.51.100.21",
            is_admin=True,
            reporter_email="admin@avgas-pilot.org",
        )
        rep_quar = store.submit_report(
            icao="KSQL",
            fuel_type="94UL",
            service_type="Full-Serve",
            price=7.25,
            fbo_name="Bay Ramp",
            ip="198.51.100.22",
            is_admin=False,
            user_id=202,
            reporter_email="member@avgas-pilot.org",
        )
        assert rep_active["status"] == "active"
        assert rep_quar["status"] == "quarantined"

        all_reps, counts = store.list_reports(status="all")
        assert len(all_reps) == 2
        assert counts["all"] == 2
        assert counts["active"] == 1
        assert counts["quarantined"] == 1

        only_active, _ = store.list_reports(status="active")
        assert [r["id"] for r in only_active] == [rep_active["id"]]

        only_quar, _ = store.list_reports(status="quarantined")
        assert [r["id"] for r in only_quar] == [rep_quar["id"]]

        by_icao, _ = store.list_reports(status="all", icao="KBDN")
        assert [r["id"] for r in by_icao] == [rep_active["id"]]

        # remove_report removes BOTH active AND quarantined reports cleanly
        assert store.remove_report(rep_active["id"]) == "KBDN"
        assert store.remove_report(rep_quar["id"]) == "KSQL"
        assert store.remove_report(rep_quar["id"]) is None

        remaining, rem_counts = store.list_reports(status="all")
        assert remaining == []
        assert rem_counts["all"] == 0
        assert rem_counts["active"] == 0
        assert rem_counts["quarantined"] == 0


# ============================================================================
# 2. FeedbackStore Unit Tests (status lifecycle, counts, delete)
# ============================================================================


class TestFeedbackStoreAdminOps:
    def test_feedback_status_defaults_updates_counts_and_delete(self, tmp_path):
        db_path = str(tmp_path / "feedback_h1.db")
        store = FeedbackStore(db_path, ip_hourly_limit=10)

        fb1 = store.submit_feedback(
            category="data",
            message="KBDN self-serve pump is actually operated by Skyservice now.",
            contact_email="flyer1@avgas-pilot.org",
            airport_icao="KBDN",
            ip="203.0.113.10",
        )
        fb2 = store.submit_feedback(
            category="feature",
            message="Please add a quick cancel button to the fuel price form.",
            contact_email="flyer2@avgas-pilot.org",
            ip="203.0.113.11",
        )
        fb3 = store.submit_feedback(
            category="bug",
            message="Map pin label slightly clipped on smaller mobile displays.",
            ip="203.0.113.12",
        )

        # Default status is "new"
        items = store.list_feedback()
        assert len(items) == 3
        assert all(it["status"] == "new" for it in items)

        counts0 = store.count_feedback_by_status()
        assert counts0 == {
            "total": 3,
            "new": 3,
            "reviewed": 0,
            "resolved": 0,
            "dismissed": 0,
        }

        # Valid status transitions: reviewed, resolved, dismissed
        up1 = store.update_feedback_status(fb1["id"], "reviewed")
        assert up1 is not None and up1["status"] == "reviewed"

        up2 = store.update_feedback_status(fb2["id"], "resolved")
        assert up2 is not None and up2["status"] == "resolved"

        up3 = store.update_feedback_status(fb3["id"], "dismissed")
        assert up3 is not None and up3["status"] == "dismissed"

        counts1 = store.count_feedback_by_status()
        assert counts1 == {
            "total": 3,
            "new": 0,
            "reviewed": 1,
            "resolved": 1,
            "dismissed": 1,
        }

        # Status filtering in list_feedback
        resolved_only = store.list_feedback(status="resolved")
        assert [it["id"] for it in resolved_only] == [fb2["id"]]

        # Invalid status rejected with ValueError
        with pytest.raises(ValueError):
            store.update_feedback_status(fb1["id"], "archived_invalid")

        # Missing feedback ID returns None on update and False on delete
        assert store.update_feedback_status(999999, "resolved") is None
        assert store.delete_feedback(999999) is False

        # Delete existing feedback item cleanly
        assert store.delete_feedback(fb3["id"]) is True
        assert store.delete_feedback(fb3["id"]) is False
        counts2 = store.count_feedback_by_status()
        assert counts2["total"] == 2
        assert counts2["dismissed"] == 0


# ============================================================================
# 3. Flask API Integration Tests (Auth, Admin Reports/Feedback, Airport API)
# ============================================================================


def _setup_isolated_h1_env(tmp_path, monkeypatch):
    """Wire isolated SQLite stores and single synthetic KBDN airport into Flask routes/core."""
    from aerofuel import core, fetch_fuel_data, routes
    from aerofuel.airnav_client import AirNavClient
    from aerofuel.airnav_guard import AirNavGuard
    from aerofuel.auth import AuthStore
    from aerofuel.cache_warmer import AirNavCacheWarmer
    from aerofuel.fbo_comments import FBOCommentStore
    from aerofuel.fbo_directory import FBODirectoryStore
    from aerofuel.fx import FXStore
    from aerofuel.price_intelligence import PriceIntelligenceStore

    data_dir = tmp_path / "h1_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = str(data_dir / "aerofuel.db")

    monkeypatch.setattr(
        fetch_fuel_data,
        "build_dataset",
        lambda: [
            {
                "icao": "KBDN",
                "faa": "BDN",
                "name": "Bend Municipal Airport",
                "city": "Bend",
                "state": "OR",
                "country": "US",
                "lat": 44.0946,
                "lon": -121.2002,
                "facility_type": "public",
                "is_private": False,
                "faa_reports_fuel": True,
                "no_fuel_reported": False,
                "runway_length_ft": 5200,
                "runways": [{"id": "16/34", "length": 5200, "surface": "Asphalt", "lighted": True}],
                "fbos": [],
            }
        ],
    )

    guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
    an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
    auth = AuthStore(db_path)
    pilots = PilotReportStore(db_path)
    fb_store = FeedbackStore(db_path, ip_hourly_limit=20)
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
        if hasattr(mod, "feedback_store"):
            monkeypatch.setattr(mod, "feedback_store", fb_store)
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

    def restore():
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

    return {
        "auth": auth,
        "pilots": pilots,
        "feedback": fb_store,
        "fbo_dir": fbo_dir,
        "restore": restore,
    }


def _register_and_verify_pilot(client, auth_store, email: str, ip: str) -> Dict[str, str]:
    hdrs = {"CF-Connecting-IP": ip, "X-Requested-With": "XMLHttpRequest"}
    r_reg = client.post(
        "/api/auth/register",
        json={"email": email, "password": "StrongPassword123!"},
        headers=hdrs,
    )
    assert r_reg.status_code in (200, 201)
    vcode = auth_store.create_verification_code(email, ip=ip, purpose="verify")["code"]
    r_ver = client.post(
        "/api/auth/verify-code",
        json={"email": email, "code": vcode},
        headers=hdrs,
    )
    assert r_ver.status_code == 200
    return hdrs


class TestPhaseH1AdminApiIntegration:
    def test_anonymous_and_non_admin_denied_on_all_admin_report_and_feedback_endpoints(
        self, tmp_path, monkeypatch
    ):
        from app import app as flask_app

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "h1-test-admin-secret")
        env = _setup_isolated_h1_env(tmp_path, monkeypatch)
        try:
            rep = env["pilots"].submit_report(
                icao="KBDN",
                fuel_type="100LL",
                service_type="Self-Serve",
                price=6.30,
                fbo_name="Self-Serve Island",
                ip="198.51.100.31",
                is_admin=False,
                user_id=501,
                reporter_email="pilot1@avgas-pilot.org",
            )
            fb = env["feedback"].submit_feedback(
                category="general",
                message="Great radar map for cross-country planning!",
                contact_email="pilot1@avgas-pilot.org",
                airport_icao="KBDN",
                ip="198.51.100.31",
            )

            flask_app.config["TESTING"] = True
            with flask_app.app_context():
                c_anon = flask_app.test_client()
                c_member = flask_app.test_client()
                member_hdrs = _register_and_verify_pilot(
                    c_member, env["auth"], "regular.pilot@avgas-pilot.org", "198.51.100.32"
                )
                anon_hdrs = {"X-Requested-With": "XMLHttpRequest"}

                endpoints = [
                    ("GET", "/api/admin/reports", None),
                    ("PATCH", f"/api/admin/reports/{rep['id']}", {"status": "active"}),
                    ("DELETE", f"/api/admin/reports/{rep['id']}", None),
                    ("GET", "/api/admin/feedback", None),
                    ("PATCH", f"/api/admin/feedback/{fb['id']}", {"status": "resolved"}),
                    ("DELETE", f"/api/admin/feedback/{fb['id']}", None),
                ]

                for client, hdrs in ((c_anon, anon_hdrs), (c_member, member_hdrs)):
                    for method, path, payload in endpoints:
                        resp = client.open(path, method=method, json=payload, headers=hdrs)
                        assert resp.status_code in (401, 403), (
                            f"Expected 401/403 for {method} {path}, got {resp.status_code}"
                        )
        finally:
            env["restore"]()

    def test_admin_reports_crud_save_fbo_to_directory_and_airport_exposure(
        self, tmp_path, monkeypatch
    ):
        from app import app as flask_app

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "h1-test-admin-secret")
        admin_hdrs = {
            "X-Auth-Proxy-Secret": "h1-test-admin-secret",
            "X-Auth-User-Role": "admin",
            "X-Requested-With": "XMLHttpRequest",
        }
        env = _setup_isolated_h1_env(tmp_path, monkeypatch)
        try:
            # Seed one quarantined report and one active report on KBDN
            rep_q = env["pilots"].submit_report(
                icao="KBDN",
                fuel_type="100LL",
                service_type="Self-Serve",
                price=6.40,
                fbo_name="Self-Serve Island",
                notes="East ramp island",
                ip="198.51.100.41",
                is_admin=False,
                user_id=701,
                reporter_email="secret.reporter@avgas-pilot.org",
            )
            rep_a = env["pilots"].submit_report(
                icao="KBDN",
                fuel_type="Jet-A",
                service_type="Full-Serve",
                price=5.95,
                fbo_name="Bend Jet Ramp",
                notes="Truck callout",
                ip="198.51.100.42",
                is_admin=True,
                reporter_email="ops.admin@avgas-pilot.org",
            )
            assert rep_q["status"] == "quarantined"
            assert rep_a["status"] == "active"

            flask_app.config["TESTING"] = True
            with flask_app.app_context():
                c_admin = flask_app.test_client()
                c_anon = flask_app.test_client()

                # 1. GET /api/airport/KBDN as admin -> exposes report_id on pilot-reported fuel
                #    AND includes ALL quarantined pending_reports for KBDN
                r_apt_admin = c_admin.get("/api/airport/KBDN", headers=admin_hdrs)
                assert r_apt_admin.status_code == 200
                apt_admin = r_apt_admin.get_json()
                assert apt_admin is not None
                apt_obj = apt_admin.get("airport") or apt_admin

                pilot_fuel_entries = [
                    fobj
                    for fbo in (apt_obj.get("fbos") or [])
                    for fobj in (fbo.get("fuels") or {}).values()
                    if isinstance(fobj, dict) and fobj.get("pilot_reported")
                ]
                assert pilot_fuel_entries, "Expected pilot-reported fuel entry on KBDN"
                assert any(f.get("report_id") == rep_a["id"] for f in pilot_fuel_entries)

                pending_ids = [p["id"] for p in (apt_admin.get("pending_reports") or [])]
                assert rep_q["id"] in pending_ids

                # Verify public /api/airport/KBDN never leaks reporter emails
                r_apt_pub = c_anon.get("/api/airport/KBDN")
                assert r_apt_pub.status_code == 200
                pub_body = r_apt_pub.get_data(as_text=True)
                assert "secret.reporter@avgas-pilot.org" not in pub_body
                assert "ops.admin@avgas-pilot.org" not in pub_body

                # 2. Admin GET /api/admin/reports
                r_list = c_admin.get("/api/admin/reports?status=all&q=KBDN", headers=admin_hdrs)
                assert r_list.status_code == 200
                assert "no-store" in (r_list.headers.get("Cache-Control") or "").lower()
                list_data = r_list.get_json()
                assert list_data["status"] == "ok"
                assert list_data["counts"]["all"] == 2
                assert list_data["counts"]["quarantined"] == 1
                assert list_data["counts"]["active"] == 1

                # 3. Admin PATCH /api/admin/reports/<id> with save_fbo_to_directory=True
                r_patch = c_admin.patch(
                    f"/api/admin/reports/{rep_q['id']}",
                    json={
                        "fbo_name": "Skyservice",
                        "fuel_type": "100LL",
                        "service_type": "Self-Serve",
                        "price": 6.55,
                        "currency": "USD",
                        "unit": "gal",
                        "notes": "Confirmed Skyservice pump",
                        "status": "active",
                        "save_fbo_to_directory": True,
                    },
                    headers=admin_hdrs,
                )
                assert r_patch.status_code == 200
                patch_data = r_patch.get_json()
                assert patch_data["status"] == "ok"
                assert patch_data["report"]["fbo_name"] == "Skyservice"
                assert patch_data["report"]["status"] == "active"
                assert patch_data["report"]["price"] == pytest.approx(6.55, abs=0.01)

                # Verify "Skyservice" is persisted in fbo_directory for KBDN!
                kbdn_fbos = env["fbo_dir"].list_fbos(icao="KBDN")["fbos"]
                assert any(
                    f["icao"] == "KBDN" and f["name"] == "Skyservice"
                    for f in kbdn_fbos
                ), f"Expected Skyservice in fbo_directory for KBDN, got: {kbdn_fbos}"

                # 4. Admin DELETE /api/admin/reports/<id>
                r_del = c_admin.delete(
                    f"/api/admin/reports/{rep_q['id']}",
                    headers=admin_hdrs,
                )
                assert r_del.status_code == 200
                del_data = r_del.get_json()
                assert del_data["status"] == "ok"
                assert del_data["deleted"] is True
                assert del_data["icao"] == "KBDN"
                after_del = env["pilots"].get_report_by_id(rep_q["id"])
                assert after_del is None or after_del.get("status") == "removed"
                rem_reps, rem_counts = env["pilots"].list_reports(status="all")
                assert rem_counts["all"] == 1
                assert all(r["id"] != rep_q["id"] for r in rem_reps)
        finally:
            env["restore"]()

    def test_admin_feedback_list_update_and_delete(self, tmp_path, monkeypatch):
        from app import app as flask_app

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "h1-test-admin-secret")
        admin_hdrs = {
            "X-Auth-Proxy-Secret": "h1-test-admin-secret",
            "X-Auth-User-Role": "admin",
            "X-Requested-With": "XMLHttpRequest",
        }
        env = _setup_isolated_h1_env(tmp_path, monkeypatch)
        try:
            fb = env["feedback"].submit_feedback(
                category="data",
                message="FBO name at KBDN should be Skyservice.",
                contact_email="bend.pilot@avgas-pilot.org",
                airport_icao="KBDN",
                ip="198.51.100.55",
            )

            flask_app.config["TESTING"] = True
            with flask_app.app_context():
                c_admin = flask_app.test_client()

                # GET /api/admin/feedback
                r_get = c_admin.get("/api/admin/feedback", headers=admin_hdrs)
                assert r_get.status_code == 200
                assert "no-store" in (r_get.headers.get("Cache-Control") or "").lower()
                d_get = r_get.get_json()
                assert d_get["status"] == "ok"
                assert d_get["counts"]["total"] == 1
                assert d_get["counts"]["new"] == 1
                assert d_get["feedback"][0]["id"] == fb["id"]
                assert d_get["feedback"][0]["status"] == "new"

                # PATCH /api/admin/feedback/<id> -> resolved
                r_patch = c_admin.patch(
                    f"/api/admin/feedback/{fb['id']}",
                    json={"status": "resolved"},
                    headers=admin_hdrs,
                )
                assert r_patch.status_code == 200
                d_patch = r_patch.get_json()
                assert d_patch["status"] == "ok"
                assert d_patch["feedback"]["status"] == "resolved"

                # Invalid status -> 400
                r_bad = c_admin.patch(
                    f"/api/admin/feedback/{fb['id']}",
                    json={"status": "bogus"},
                    headers=admin_hdrs,
                )
                assert r_bad.status_code == 400

                # DELETE /api/admin/feedback/<id>
                r_del = c_admin.delete(
                    f"/api/admin/feedback/{fb['id']}",
                    headers=admin_hdrs,
                )
                assert r_del.status_code == 200
                d_del = r_del.get_json()
                assert d_del["status"] == "ok"
                assert d_del["deleted"] is True

                r_after = c_admin.get("/api/admin/feedback", headers=admin_hdrs)
                assert r_after.status_code == 200
                assert r_after.get_json()["counts"]["total"] == 0
        finally:
            env["restore"]()


# ============================================================================
# 4. Frontend & Admin Console Smoke Tests (v4.13.0 & Strict CSP)
# ============================================================================


class TestPhaseH1FrontendAndConsoleSmoke:
    def test_admin_console_has_reports_feedback_tabs_version_and_strict_csp(self, monkeypatch):
        from app import app as flask_app

        monkeypatch.setenv("PORTAL_PROXY_SECRET", "h1-console-smoke-secret")
        admin_hdrs = {
            "X-Auth-Proxy-Secret": "h1-console-smoke-secret",
            "X-Auth-User-Role": "admin",
        }

        flask_app.config["TESTING"] = True
        with flask_app.test_client() as client:
            resp = client.get("/admin/fbos", headers=admin_hdrs)
            assert resp.status_code == 200
            html = resp.get_data(as_text=True)

            # Version badge
            assert '<span class="version-pill">v4.14.1</span>' in html
            assert "/admin/assets/admin_fbos.js?v=4.14.1" in html

            # Top console tabs & panels
            assert 'data-tab="fbos"' in html
            assert 'data-tab="reports"' in html
            assert 'data-tab="feedback"' in html
            assert "Pilot Reports" in html
            assert "Pilot Feedback" in html
            assert 'id="panel-reports"' in html
            assert 'id="panel-feedback"' in html
            assert 'id="edit-report-modal"' in html
            assert 'id="rep-edit-save-fbo"' in html
            assert "Save FBO name to directory" in html

            # Strict CSP: ZERO inline JS event handlers and ZERO inline <script> blocks
            inline_handlers = re.findall(
                r"\bon(?:click|change|input|submit|load|error|focus|blur|keydown|keyup|mouseover|mouseout|mousedown|mouseup)\s*=",
                html,
                flags=re.IGNORECASE,
            )
            assert inline_handlers == []
            inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html, flags=re.IGNORECASE)
            assert inline_scripts == []

    def test_app_js_contains_cancel_report_button_and_admin_profile_tab(self):
        app_js_path = os.path.join(PROJECT_ROOT, "static", "js", "app.js")
        with open(app_js_path, "r", encoding="utf-8") as fh:
            app_js = fh.read()

        assert "btn-cancel-report-price" in app_js
        assert 'data-profile-tab="admin"' in app_js
