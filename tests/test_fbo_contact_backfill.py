#!/usr/bin/env python3
"""
Phase 0 (v4.1.8) tests — FBO Contact Audit & Safe Backfill Warmer:
  1. AirNav _parse_single_fbo_block hardening (ASRI freq, entity-encoded mailto, multi-FBO isolation)
  2. FBODirectoryStore contact_checked_at migration, backfill prioritization, retirement, & public contacts
  3. Public contact merge across catalog / /api/airport/<icao> / /api/airnav without ever leaking email
  4. AirNavCacheWarmer interleaved fbo_contact_backfill tier & zero re-query after retirement
  5. Admin Insights Dataset & Cache backfill progress metrics
"""

import os
import sqlite3
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import admin_insights
from app import app
from aerofuel import core, routes
from aerofuel.airnav_client import AirNavClient
from aerofuel.airnav_guard import AirNavGuard
from aerofuel.cache_warmer import AirNavCacheWarmer
from aerofuel.fbo_directory import FBODirectoryStore


class TestAirNavFBOContactParserHardening:
    def test_asri_frequency_and_entity_encoded_mailto(self):
        client = AirNavClient()
        block_html = """
        <tr valign="top">
          <td><a href="/airport/KCPR/AERO_CENTERS">Aero Centers Casper</a></td>
          <td>
            307-233-8420<br>
            ASRI 128.85<br>
            <a href="mailto:cpr&#64;aerocenters&#46;com?subject=Fuel">email</a><br>
            <a href="https://www.airnav.com/airport/KCPR">AirNav</a>
            <a href="https://aerocenters.example.com/casper">web site</a>
          </td>
          <td>
            <table>
              <tr><td>100LL</td></tr>
              <tr><td>$6.85</td></tr>
            </table>
          </td>
        </tr>
        """
        fbo = client._parse_single_fbo_block(block_html, "KCPR")
        assert fbo["name"] == "Aero Centers Casper"
        assert fbo["phone"] == "307-233-8420"
        assert fbo["unicom_freq"] == "128.85"
        assert fbo["email"] == "cpr@aerocenters.com"
        assert fbo["website"] == "https://aerocenters.example.com/casper"
        assert fbo["fuels"]

    def test_multi_fbo_and_trailing_footer_isolation(self):
        """Contacts from sibling FBOs or trailing page sections must never bleed across FBOs."""
        client = AirNavClient()
        page_html = """
        <html>
        <head><title>AirNav: KPAO - Palo Alto Airport</title></head>
        <body>
        <h1>Palo Alto Airport</h1>
        <table>
          <tr valign="top">
            <td><a href="/airport/KPAO/ROSSI">Rossi Aircraft</a></td>
            <td>650-493-4321<br>ASRI 123.05</td>
            <td>
              <table>
                <tr><th>100LL</th></tr>
                <tr><td>SS $7.45</td></tr>
              </table>
            </td>
          </tr>
          <tr valign="top">
            <td><a href="/airport/KPAO/OTHER_FBO">West Valley Fuel</a></td>
            <td>
              650-555-8888<br>
              <a href="mailto:ops&#x40;westvalley.example.org">email</a><br>
              <a href="https://westvalley.example.org">web site</a>
            </td>
            <td>
              <table>
                <tr><th>100LL</th></tr>
                <tr><td>FS $8.10</td></tr>
              </table>
            </td>
          </tr>
        </table>
        <h3>Other Aviation Businesses</h3>
        <p>Trailing Avionics Shop: 650-999-0000 <a href="mailto:footer@trailing.example.net">email</a>
        <a href="https://trailing.example.net">site</a></p>
        <footer><a href="mailto:webmaster@airnav.com">Contact AirNav</a></footer>
        </body>
        </html>
        """
        parsed = client.parse_airport_fuel(page_html, icao="KPAO")
        assert parsed is not None
        assert len(parsed["fbos"]) == 2

        rossi = parsed["fbos"][0]
        assert rossi["name"] == "Rossi Aircraft"
        assert rossi["phone"] == "650-493-4321"
        assert rossi["unicom_freq"] == "123.05"
        # Rossi has NO email or website on AirNav -> must NOT pick up West Valley's or footer's
        assert rossi["email"] == ""
        assert rossi["website"] == ""

        west = parsed["fbos"][1]
        assert west["name"] == "West Valley Fuel"
        assert west["phone"] == "650-555-8888"
        assert west["email"] == "ops@westvalley.example.org"
        assert west["website"] == "https://westvalley.example.org"

    def test_last_fbo_without_email_does_not_bleed_footer_contacts(self):
        client = AirNavClient()
        page_html = """
        <html><body>
        <table>
          <tr>
            <td><a href="/airport/KPAO/ROSSI">Rossi Aircraft</a></td>
            <td>650-493-4321</td>
            <td><table><tr><td>100LL Self-Serve</td><td>$7.45</td></tr></table></td>
          </tr>
        </table>
        <h3>Airport Manager</h3>
        <p>City Office 650-329-2444 <a href="mailto:airport@city.example.gov">email</a>
        <a href="https://city.example.gov/airport">website</a></p>
        </body></html>
        """
        parsed = client.parse_airport_fuel(page_html, icao="KPAO")
        assert len(parsed["fbos"]) == 1
        rossi = parsed["fbos"][0]
        assert rossi["phone"] == "650-493-4321"
        assert rossi["email"] == ""
        assert rossi["website"] == ""


class TestFBODirectoryContactBackfillAndPublicMerge:
    def test_idempotent_contact_checked_at_migration_and_retirement(self, tmp_path):
        db_file = str(tmp_path / "legacy_fbo.db")
        # Create an older schema missing contact_checked_at
        conn = sqlite3.connect(db_file)
        conn.execute(
            "CREATE TABLE fbos ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "icao TEXT NOT NULL, name TEXT NOT NULL, name_key TEXT NOT NULL, "
            "brand TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '', "
            "email TEXT NOT NULL DEFAULT '', website TEXT NOT NULL DEFAULT '', "
            "unicom_freq TEXT NOT NULL DEFAULT '', contact_name TEXT NOT NULL DEFAULT '', "
            "notes TEXT NOT NULL DEFAULT '', fuels_json TEXT NOT NULL DEFAULT '{}', "
            "last_price_updated_at REAL, last_price_updated_iso TEXT NOT NULL DEFAULT '', "
            "last_price_source TEXT NOT NULL DEFAULT 'feed', "
            "last_contacted_at REAL, last_contacted_iso TEXT NOT NULL DEFAULT '', "
            "contact_count INTEGER NOT NULL DEFAULT 0, opt_out INTEGER NOT NULL DEFAULT 0, "
            "status TEXT NOT NULL DEFAULT 'active', "
            "created_at REAL NOT NULL, created_iso TEXT NOT NULL, "
            "updated_at REAL NOT NULL, updated_iso TEXT NOT NULL, "
            "UNIQUE(icao, name_key))"
        )
        conn.commit()
        conn.close()

        store = FBODirectoryStore(db_file)
        # Re-initializing must also be idempotent
        store = FBODirectoryStore(db_file)

        # Seed three airports:
        #   KPAO: priced, missing phone & email (highest priority)
        #   KSQL: unpriced, missing phone & email (lower priority)
        #   KCPR: priced, already has BOTH phone & email (should not need backfill)
        store.sync_from_airport_record(
            "KPAO",
            {
                "fbos": [
                    {
                        "name": "Rossi Aircraft",
                        "phone": "N/A",
                        "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.45}},
                    }
                ]
            },
        )
        store.upsert_fbo("KSQL", "Empty Prices FBO", phone="", email="")
        store.sync_from_airport_record(
            "KCPR",
            {
                "fbos": [
                    {
                        "name": "Aero Centers",
                        "phone": "307-233-8420",
                        "email": "cpr@aerocenters.com",
                        "website": "https://aerocenters.example.com",
                        "unicom_freq": "128.85",
                        "fuels": {"100LL_FS": {"type": "100LL", "service": "Full-Serve", "price": 6.85}},
                    }
                ]
            },
        )

        queue = store.get_airports_needing_contact_backfill(limit=10)
        assert queue == ["KPAO", "KSQL"]
        assert "KCPR" not in queue

        # Public contacts helper MUST include phone/website/unicom_freq and NEVER include email
        kcpr_pub = store.get_public_contacts_for_icao("KCPR")
        assert "aero centers" in kcpr_pub
        assert kcpr_pub["aero centers"]["phone"] == "307-233-8420"
        assert kcpr_pub["aero centers"]["website"] == "https://aerocenters.example.com"
        assert kcpr_pub["aero centers"]["unicom_freq"] == "128.85"
        assert "email" not in kcpr_pub["aero centers"]

        # Retiring KPAO even with empty phone/email removes it permanently from backfill queue
        updated_rows = store.mark_airport_contacts_checked("KPAO")
        assert updated_rows == 1
        assert store.get_airports_needing_contact_backfill(limit=10) == ["KSQL"]

        bf_stats = store.get_contact_backfill_stats()
        assert bf_stats["airports_needing_backfill"] == 1
        assert bf_stats["airports_checked"] == 1
        assert bf_stats["fbos_with_phone"] == 1
        assert bf_stats["fbos_with_email"] == 1
        assert bf_stats["fbos_total"] == 3

    def test_public_airport_endpoint_merges_contacts_and_never_leaks_email(self, tmp_path, monkeypatch):
        """
        Even after a local.html sweep writes phone='N/A' into airnav_cache (or if airnav_cache
        holds an email from a single-airport scrape), /api/airport/<icao> must return stored
        phone/website/unicom_freq and NEVER leak email.
        """
        db_file = str(tmp_path / "public_merge.db")
        t_airnav = AirNavClient(db_path=db_file, request_delay=0.0)
        t_fbo = FBODirectoryStore(db_file)
        t_warmer = AirNavCacheWarmer(airnav_client=t_airnav, data_dir=core.DATA_DIR, enabled=False, fbo_directory=t_fbo)

        for mod in (core, routes, admin_insights):
            if hasattr(mod, "airnav"):
                monkeypatch.setattr(mod, "airnav", t_airnav)
            if hasattr(mod, "fbo_directory"):
                monkeypatch.setattr(mod, "fbo_directory", t_fbo)
            if hasattr(mod, "cache_warmer"):
                monkeypatch.setattr(mod, "cache_warmer", t_warmer)

        # 1. Seed full contact details in fbo_directory (as if single-airport scrape ran earlier)
        t_fbo.sync_from_airport_record(
            "KPAO",
            {
                "fbos": [
                    {
                        "name": "Rossi Aircraft",
                        "phone": "650-493-4321",
                        "email": "private-ops@rossiaircraft.org",
                        "website": "https://rossiaircraft.org",
                        "unicom_freq": "123.05",
                        "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.45}},
                    }
                ]
            },
        )

        # 2. Simulate subsequent local.html sweep overwriting airnav_cache with phone='N/A'
        #    plus a second FBO whose raw cache entry happens to contain an email field
        t_airnav.save_to_cache(
            "KPAO",
            {
                "icao": "KPAO",
                "faa": "PAO",
                "best_price": 7.39,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
                "last_updated": "2026-12-30",
                "fetched_at": "2026-12-30T20:00:00Z",
                "fbos": [
                    {
                        "name": "Rossi Aircraft",
                        "phone": "N/A",
                        "email": "cached-secret@rossiaircraft.org",
                        "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.39}},
                    }
                ],
            },
        )

        orig_cat = core._catalog_cache
        orig_dir = core._cached_directory
        orig_idx = core._catalog_ident_index
        orig_raw = core._summary_bytes_cache
        orig_gz = core._summary_gzip_cache
        orig_etag = core._summary_etag_cache
        orig_dirty = core._summary_dirty
        try:
            core._catalog_cache = None
            core._catalog_ident_index = {}
            app.config["TESTING"] = True
            with app.test_client() as client:
                r_apt = client.get("/api/airport/KPAO")
                assert r_apt.status_code == 200
                data = r_apt.get_json()
                fbos = data["airport"]["fbos"]
                assert len(fbos) >= 1
                rossi = next(f for f in fbos if "rossi" in f["name"].lower())
                assert rossi["phone"] == "650-493-4321"
                assert rossi["website"] == "https://rossiaircraft.org"
                assert rossi["unicom_freq"] == "123.05"
                assert "email" not in rossi
                assert "private-ops@" not in r_apt.get_data(as_text=True)
                assert "cached-secret@" not in r_apt.get_data(as_text=True)

                # Verify /api/airnav is admin-only (403 public) and admin response still strips email
                r_an_pub = client.get("/api/airnav?icao=KPAO")
                assert r_an_pub.status_code == 403
                assert "private-ops@" not in r_an_pub.get_data(as_text=True)

                monkeypatch.setenv("PORTAL_PROXY_SECRET", "fbo-test-admin")
                r_an = client.get(
                    "/api/airnav?icao=KPAO",
                    headers={"X-Auth-Proxy-Secret": "fbo-test-admin", "X-Auth-User-Role": "admin"},
                )
                assert r_an.status_code == 200
                an_text = r_an.get_data(as_text=True)
                assert "private-ops@" not in an_text
                assert "cached-secret@" not in an_text
                an_rossi = next(f for f in r_an.get_json()["target"]["fbos"] if "rossi" in f["name"].lower())
                assert an_rossi["phone"] == "650-493-4321"
                assert "email" not in an_rossi
        finally:
            core._catalog_cache = orig_cat
            core._cached_directory = orig_dir
            core._catalog_ident_index = orig_idx
            core._summary_bytes_cache = orig_raw
            core._summary_gzip_cache = orig_gz
            core._summary_etag_cache = orig_etag
            core._summary_dirty = orig_dirty


class TestWarmerInterleavedFBOContactBackfill:
    def test_interleaved_backfill_enriches_and_retires_without_requery(self, tmp_path, monkeypatch):
        db_path = str(tmp_path / "warmer_backfill.db")
        guard = AirNavGuard(db_path=db_path, min_request_delay=0.0, jitter_max=0.0)
        client_an = AirNavClient(db_path=db_path, request_delay=0.0, guard=guard)
        fbo_dir = FBODirectoryStore(db_path)

        warmer = AirNavCacheWarmer(
            airnav_client=client_an,
            data_dir=str(tmp_path),
            enabled=True,
            interval_seconds=600,
            stale_threshold_seconds=3600,
            home_airports=(),
            unsearched_every_n=0,
            fbo_directory=fbo_dir,
            fbo_backfill_every_n=3,
        )

        # Synthetic catalog with fresh KPAO & KSQL (both have FBOs missing contacts from local.html)
        synthetic_airports = [
            {"icao": "KPAO", "faa": "PAO", "lat": 37.46, "lon": -122.11, "faa_reports_fuel": True, "fbos": [{"name": "Rossi Aircraft", "phone": "N/A"}], "best_price": 7.45},
            {"icao": "KSQL", "faa": "SQL", "lat": 37.51, "lon": -122.25, "faa_reports_fuel": True, "fbos": [{"name": "No Contact FBO", "phone": "N/A"}], "best_price": 7.20},
        ]
        for apt in synthetic_airports:
            client_an.save_to_cache(apt["icao"], {
                "icao": apt["icao"],
                "faa": apt["faa"],
                "best_price": apt["best_price"],
                "fbos": [{
                    "name": apt["fbos"][0]["name"],
                    "phone": "N/A",
                    "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": apt["best_price"]}},
                }],
            })
            fbo_dir.sync_from_airport_record(
                apt["icao"],
                {
                    "fbos": [{
                        "name": apt["fbos"][0]["name"],
                        "phone": "N/A",
                        "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": apt["best_price"]}},
                    }]
                },
                record_ts=time.time() + (100 if apt["icao"] == "KPAO" else 0),
            )

        # Set warmer_runs=3 so the modulo check triggers fbo_contact_backfill on the next pick
        with guard._write_tx() as conn:
            guard._set_kv(conn, "warmer_runs", "3")

        monkeypatch.setattr(core, "load_catalog", lambda directory=None, force_reload=False: {"airports": synthetic_airports})
        monkeypatch.setattr(core, "update_stored_fuel_data", lambda recs, directory=None, sync_fbo_directory=True: [r["icao"] for r in recs])

        single_calls = []

        def fake_get_airport_fuel(icao, force_refresh=False):
            single_calls.append((icao, force_refresh))
            if icao == "KPAO":
                return {
                    "icao": "KPAO",
                    "best_price": 7.40,
                    "primary_fuel": "100LL",
                    "fuels_available": ["100LL"],
                    "fbos": [
                        {
                            "name": "Rossi Aircraft",
                            "phone": "650-493-4321",
                            "email": "fuel@rossiaircraft.org",
                            "website": "https://rossiaircraft.org",
                            "unicom_freq": "123.05",
                            "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.40}},
                        }
                    ],
                }
            # KSQL genuinely publishes NO phone or email on AirNav -> must still be retired!
            return {
                "icao": "KSQL",
                "best_price": 7.20,
                "primary_fuel": "100LL",
                "fuels_available": ["100LL"],
                "fbos": [
                    {
                        "name": "No Contact FBO",
                        "phone": "N/A",
                        "email": "",
                        "website": "",
                        "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.20}},
                    }
                ],
            }

        monkeypatch.setattr(client_an, "get_airport_fuel", fake_get_airport_fuel)

        # Tick 1 (runs=3, 3 % 3 == 0): picks KPAO via interleaved fbo_contact_backfill
        t1, tier1 = warmer.pick_next_target()
        assert (t1, tier1) == ("KPAO", "fbo_contact_backfill")

        res1 = warmer.run_once(force=True)
        assert res1["ran"] is True
        assert res1["tier"] == "fbo_contact_backfill"
        assert res1["target_icao"] == "KPAO"
        assert res1["enriched"] is True
        assert single_calls == [("KPAO", True)]

        kpao_fbos = fbo_dir.get_fbos_for_icao("KPAO")
        assert kpao_fbos[0]["phone"] == "650-493-4321"
        assert kpao_fbos[0]["email"] == "fuel@rossiaircraft.org"
        assert kpao_fbos[0]["contact_checked_at"] is not None

        # Tick 2: spatial cell is fresh so fallback picks remaining KSQL -> checked & retired even with no contacts
        t2, tier2 = warmer.pick_next_target()
        assert (t2, tier2) == ("KSQL", "fbo_contact_backfill")
        res2 = warmer.run_once(force=True)
        assert res2["ran"] is True
        assert res2["tier"] == "fbo_contact_backfill"
        assert res2["target_icao"] == "KSQL"
        assert res2["enriched"] is False

        # Tick 3: both KPAO and KSQL are retired -> zero re-queries, returns all_fresh!
        t3, tier3 = warmer.pick_next_target()
        assert (t3, tier3) == (None, "all_fresh")
        assert len(single_calls) == 2

        st = warmer.get_status()
        assert st["fbo_backfill_every_n"] == 3
        assert st["fbo_backfill_remaining"] == 0
        assert st["fbo_backfill_airports_checked"] == 2
        assert st["fbo_backfill_checked_total"] == 2
        assert st["fbo_backfill_enriched_total"] == 1

    def test_admin_insights_status_exposes_contact_backfill_metrics(self, tmp_path, monkeypatch):
        db_file = str(tmp_path / "admin_bf.db")
        t_airnav = AirNavClient(db_path=db_file, request_delay=0.0)
        t_fbo = FBODirectoryStore(db_file)
        t_warmer = AirNavCacheWarmer(airnav_client=t_airnav, data_dir=core.DATA_DIR, enabled=False, fbo_directory=t_fbo)
        t_fbo.sync_from_airport_record(
            "KPAO",
            {"fbos": [{"name": "Rossi Aircraft", "phone": "N/A", "fuels": {"100LL_SS": {"type": "100LL", "service": "Self-Serve", "price": 7.45}}}]},
        )

        monkeypatch.setattr(admin_insights, "airnav", t_airnav)
        monkeypatch.setattr(admin_insights, "fbo_directory", t_fbo)
        monkeypatch.setattr(admin_insights, "cache_warmer", t_warmer)
        monkeypatch.setenv("PORTAL_PROXY_SECRET", "test-portal-secret-418")

        app.config["TESTING"] = True
        with app.test_client() as client:
            resp = client.get(
                "/api/admin/views/status",
                headers={
                    "X-Auth-Proxy-Secret": "test-portal-secret-418",
                    "X-Auth-User-Role": "admin",
                },
            )
            assert resp.status_code == 200
            report = resp.get_json()
            fbo_section = next(s for s in report["sections"] if s["title"] == "FBO Directory")
            labels = {item["label"]: item["value"] for item in fbo_section["items"]}
            assert "Contact Backfill Remaining / Checked" in labels
            assert "1 remaining" in labels["Contact Backfill Remaining / Checked"]
            assert "0 checked" in labels["Contact Backfill Remaining / Checked"]
