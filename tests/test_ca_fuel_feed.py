#!/usr/bin/env python3
"""
Phase F2 (v4.10.0) offline unit & integration tests for the Canadian Fuel Engine:
  1. 100ll.ca GasTableData HTML parser (iso-8859-1 accents, multi-FBO [Bracket] names,
     PR=FR exclusion, 100LL Member vs Public separation, discontinued-fuel tooltip
     exclusion, callout/Prist/SS/FS tooltip parsing, CAD/L -> USD/gal + native fields).
  2. Strict staleness bucketing (<=90d fresh, 91-365d aging, >365d quarantined as
     historical_fuel_note with best_price=None and fbos=[]).
  3. CanadaFuelStore SQLite persistence & 24-hour sync interval gating.
  4. 6-tier Canadian fuel precedence in aerofuel/core.py.
  5. FBO Direct Update Portal (GET & POST /fbo/update/<token>) with native CAD/L,
     strict CSP verification, and out-of-range rejection.
  6. Admin-only POST /api/admin/canada-fuel/sync authorization & cache invalidation.
"""

from __future__ import annotations

import os
import re
import sys
import time
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import app as flask_app
import aerofuel.core as core
import aerofuel.routes as routes
from aerofuel.airnav_client import AirNavClient
from aerofuel.ca_fuel_feed import (
    CA_AIRNAV_HUB_ALLOWLIST,
    CA_FUEL_SYNC_INTERVAL_SECONDS,
    CanadaFuelStore,
    parse_100ll_ca_html,
    sync_canada_fuel_feed,
)
from aerofuel.fbo_directory import FBODirectoryStore, validate_price_submission
from aerofuel.fx import FXStore, cad_per_litre_to_usd_per_gal
from aerofuel.pilot_reports import PilotReportStore
from aerofuel.price_intelligence import PriceIntelligenceStore


def _build_sample_100ll_html_bytes() -> bytes:
    """Build realistic iso-8859-1 encoded 100ll.ca GasTableData HTML."""
    html = """<!DOCTYPE html>
<html>
<head><meta charset="iso-8859-1"><title>100ll.ca</title></head>
<body>
<table id="GasTableData">
  <thead>
    <tr>
      <th>ICAO</th><th>Airport</th><th>PR</th>
      <th>100LL Member</th><th>100LL Public</th>
      <th>Jet-A</th><th>MoGas</th><th>Latest Update</th><th>Notes</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td><a href="/airport/CYYJ">CYYJ</a></td>
      <td>Victoria Intl [Victoria Flying Club]</td>
      <td>BC</td>
      <td title="Club members only">$2.35</td>
      <td title="Self-Serve cardlock 24/7">$2.52</td>
      <td title="Truck full-serve; Prist included; $50 callout after hours">$1.95</td>
      <td></td>
      <td>2026-04-10</td>
      <td></td>
    </tr>
    <tr>
      <td><a href="/airport/CYYJ">CYYJ</a></td>
      <td>Victoria Intl [Shell AeroCentre]</td>
      <td>BC</td>
      <td></td>
      <td title="Full serve truck">$2.89</td>
      <td title="Prist available">$2.10</td>
      <td></td>
      <td>2026-04-12</td>
      <td></td>
    </tr>
    <tr>
      <td>CZBB</td>
      <td>Boundary Bay [Pacific Flying Club]</td>
      <td>BC</td>
      <td title="Members only">$2.20</td>
      <td></td>
      <td></td>
      <td></td>
      <td>2026-04-15</td>
      <td></td>
    </tr>
    <tr>
      <td>CYHU</td>
      <td>Montr\u00e9al/St-Hubert [A\u00e9ro Service]</td>
      <td>QC</td>
      <td></td>
      <td title="100LL stopped permanently in 2025">$2.40</td>
      <td title="Full-serve truck; Prist">$1.88</td>
      <td></td>
      <td>2026-04-08</td>
      <td></td>
    </tr>
    <tr>
      <td>CYFB</td>
      <td>Iqaluit [Arctic Drums]</td>
      <td>NU</td>
      <td></td>
      <td>$11.50</td>
      <td></td>
      <td></td>
      <td>2026-04-01</td>
      <td></td>
    </tr>
    <tr>
      <td>LFVP</td>
      <td>Saint-Pierre [St-Pierre Aviation]</td>
      <td>FR</td>
      <td></td>
      <td>$2.80</td>
      <td>$2.20</td>
      <td></td>
      <td>2026-04-10</td>
      <td></td>
    </tr>
    <tr>
      <td>CYKA</td>
      <td>Kamloops Airport</td>
      <td>BC</td>
      <td></td>
      <td>$2.48</td>
      <td></td>
      <td>$2.15</td>
      <td>2026-04-05</td>
      <td></td>
    </tr>
  </tbody>
</table>
</body>
</html>
"""
    return html.encode("iso-8859-1")


class TestParse100llCaHtml:
    """Offline unit tests for parse_100ll_ca_html()."""

    def test_parse_iso8859_multi_fbo_member_discontinued_and_fr_exclusion(self):
        html_text = _build_sample_100ll_html_bytes().decode("iso-8859-1")
        parsed = parse_100ll_ca_html(html_text, usd_cad=1.38, now_date=date(2026, 4, 20))

        # Non-Canadian PR=FR (LFVP) strictly excluded
        assert "LFVP" not in parsed
        # Member-only row (CZBB) never creates public retail 100LL
        assert "CZBB" not in parsed
        # Arctic $11.50/L drum outlier excluded from normal retail pricing
        assert "CYFB" not in parsed

        # CYYJ groups both FBOs cleanly
        assert "CYYJ" in parsed
        cyyj = parsed["CYYJ"]
        assert cyyj["country"] == "CA"
        assert cyyj["freshness"] == "fresh"
        assert cyyj["tax_included"] is True
        assert cyyj["source"] == "100ll.ca"
        assert cyyj["source_url"] == "https://100ll.ca/airport/CYYJ"
        assert len(cyyj["fbos"]) == 2

        by_name = {f["name"]: f for f in cyyj["fbos"]}
        assert "Victoria Flying Club" in by_name
        assert "Shell AeroCentre" in by_name

        vfc = by_name["Victoria Flying Club"]
        # 100LL Public (2.52 CAD/L) used; 100LL Member (2.35 CAD/L) kept ONLY in notes
        expected_100ll_usd = round(cad_per_litre_to_usd_per_gal(2.52, 1.38), 2)
        assert cyyj["best_price"] == expected_100ll_usd
        assert "100LL_SS" in vfc["fuels"]
        f_100ll = vfc["fuels"]["100LL_SS"]
        assert f_100ll["price"] == expected_100ll_usd
        assert f_100ll["service"] == "Self-Serve"
        assert f_100ll["native_price"] == 2.52
        assert f_100ll["native_currency"] == "CAD"
        assert f_100ll["native_unit"] == "L"
        assert f_100ll["tax_included"] is True
        assert f_100ll["fx_usd_cad"] == 1.38
        assert f_100ll["source"] == "100ll.ca"
        assert "Member rate: CA$2.35/L" in vfc["notes"]
        assert "Prist" in vfc["notes"]
        assert "callout" in vfc["notes"].lower()

        # Jet-A tooltip indicates Full-Serve truck
        assert "JET_A" in vfc["fuels"]
        assert vfc["fuels"]["JET_A"]["service"] == "Full-Serve"

        # Shell AeroCentre inferred as Full-Serve
        shell = by_name["Shell AeroCentre"]
        assert "100LL_FS" in shell["fuels"]
        assert shell["fuels"]["100LL_FS"]["service"] == "Full-Serve"
        assert shell["fuels"]["100LL_FS"]["native_price"] == 2.89

        # CYHU decodes iso-8859-1 accented characters and drops discontinued 100LL
        assert "CYHU" in parsed
        cyhu = parsed["CYHU"]
        assert cyhu["fbos"][0]["name"] == "A\u00e9ro Service"
        assert "100LL_SS" not in cyhu["fbos"][0]["fuels"]
        assert "100LL_FS" not in cyhu["fbos"][0]["fuels"]
        assert "JET_A" in cyhu["fbos"][0]["fuels"]

        # CYKA falls back to "Local Fuel" when no [Bracket] FBO name is present
        assert "CYKA" in parsed
        cyka = parsed["CYKA"]
        assert cyka["fbos"][0]["name"] == "Local Fuel"
        assert "100LL_SS" in cyka["fbos"][0]["fuels"]
        assert "MOGAS_SS" in cyka["fbos"][0]["fuels"]
        assert cyka["primary_fuel"] == "100LL"

    def test_strict_staleness_bucketing_and_historical_quarantine(self):
        html = """<table id="GasTableData"><tbody>
          <tr><td>CYYJ</td><td>Victoria [Fresh FBO]</td><td>BC</td><td></td><td>2.40</td><td></td><td></td><td>2026-03-01</td><td></td></tr>
          <tr><td>CYTZ</td><td>Toronto Billy Bishop [Aging FBO]</td><td>ON</td><td></td><td>2.60</td><td></td><td></td><td>2025-11-01</td><td></td></tr>
          <tr><td>CYUL</td><td>Montreal [Ancient FBO]</td><td>QC</td><td></td><td>2.30</td><td></td><td></td><td>2019-01-22</td><td></td></tr>
          <tr><td>CYEG</td><td>Edmonton [Fresh Pump]</td><td>AB</td><td></td><td>2.55</td><td></td><td></td><td>2026-04-01</td><td></td></tr>
          <tr><td>CYEG</td><td>Edmonton [Old 2019 Pump]</td><td>AB</td><td></td><td>1.80</td><td></td><td></td><td>2019-05-10</td><td></td></tr>
        </tbody></table>"""
        parsed = parse_100ll_ca_html(html, usd_cad=1.38, now_date=date(2026, 4, 20))

        # <= 90 days -> fresh
        assert parsed["CYYJ"]["freshness"] == "fresh"
        assert parsed["CYYJ"]["best_price"] == round(cad_per_litre_to_usd_per_gal(2.40, 1.38), 2)
        assert len(parsed["CYYJ"]["fbos"]) == 1

        # 91..365 days -> aging
        assert parsed["CYTZ"]["freshness"] == "aging"
        assert parsed["CYTZ"]["best_price"] == round(cad_per_litre_to_usd_per_gal(2.60, 1.38), 2)
        assert len(parsed["CYTZ"]["fbos"]) == 1

        # > 365 days -> strictly quarantined as historical reference ONLY
        cyul = parsed["CYUL"]
        assert cyul["freshness"] == "historical"
        assert cyul["fbos"] == []
        assert cyul["best_price"] is None
        assert cyul["fuels_available"] == []
        assert cyul["historical_fuel_note"] == "CA$2.30/L (2019-01-22)"
        assert cyul["historical_updated"] == "2019-01-22"
        assert len(cyul["historical_fbos"]) == 1

        # Mixed airport: 2019 cheap quote never lowers active best_price
        cyeg = parsed["CYEG"]
        assert cyeg["freshness"] == "fresh"
        assert len(cyeg["fbos"]) == 1
        assert cyeg["fbos"][0]["name"] == "Fresh Pump"
        assert cyeg["best_price"] == round(cad_per_litre_to_usd_per_gal(2.55, 1.38), 2)
        assert len(cyeg["historical_fbos"]) == 1


class TestCanadaFuelStore:
    """Offline tests for CanadaFuelStore SQLite persistence and 24h sync interval."""

    def test_persistence_and_24h_sync_interval(self, tmp_path):
        db_path = str(tmp_path / "ca_fuel_test.db")
        store = CanadaFuelStore(db_path)

        assert store.get_last_sync_ts() == 0.0
        assert store.is_sync_due() is True

        html_text = _build_sample_100ll_html_bytes().decode("iso-8859-1")
        parsed = parse_100ll_ca_html(html_text, usd_cad=1.38, now_date=date(2026, 4, 20))
        t0 = 1_750_000_000.0
        saved = store.save_parsed_records(parsed, fetched_at=t0, replace_all=True)
        assert saved == len(parsed)
        assert abs(store.get_last_sync_ts() - t0) < 0.01

        # Interval gating: not due before 24h, due at/after 24h
        assert store.is_sync_due(now_ts=t0 + 3600.0) is False
        assert store.is_sync_due(now_ts=t0 + CA_FUEL_SYNC_INTERVAL_SECONDS - 10.0) is False
        assert store.is_sync_due(now_ts=t0 + CA_FUEL_SYNC_INTERVAL_SECONDS + 1.0) is True

        all_recs = store.get_all_records()
        assert "CYYJ" in all_recs
        rec = store.get_record("cyyj")
        assert rec is not None
        assert rec["freshness"] == "fresh"
        assert rec["tax_included"] is True
        assert rec["best_price"] == parsed["CYYJ"]["best_price"]

    def test_sync_canada_fuel_feed_skips_network_offline(self, tmp_path, monkeypatch):
        db_path = str(tmp_path / "ca_fuel_offline.db")

        def _forbid_network(*_args, **_kwargs):
            raise AssertionError("Outbound network call must never occur in offline tests")

        monkeypatch.setattr("urllib.request.urlopen", _forbid_network)
        res = sync_canada_fuel_feed(db_path=db_path, force=True, allow_network=False)
        assert res["synced"] is False
        assert res["reason"] == "network_disabled"
        assert res["total_airports"] == 0


class TestCanadianFuelPrecedence:
    """Verify exact 6-tier Canadian fuel precedence in aerofuel/core.py."""

    @staticmethod
    def _base_ca_apt(icao: str) -> dict:
        return {
            "icao": icao,
            "faa": icao,
            "name": f"Test {icao}",
            "country": "CA",
            "state": "BC",
            "fbos": [],
            "best_price": None,
            "fuels_available": [],
        }

    @staticmethod
    def _ca_100ll_record(icao: str, price_usd: float, freshness: str) -> dict:
        if freshness == "historical":
            return {
                "icao": icao,
                "freshness": "historical",
                "ca_freshness": "historical",
                "fbos": [],
                "best_price": None,
                "fuels_available": [],
                "historical_fuel_note": "CA$2.30/L (2019-01-22)",
                "historical_updated": "2019-01-22",
            }
        return {
            "icao": icao,
            "freshness": freshness,
            "ca_freshness": freshness,
            "source": "100ll.ca",
            "source_url": f"https://100ll.ca/airport/{icao}",
            "tax_included": True,
            "best_price": price_usd,
            "primary_fuel": "100LL",
            "fuels_available": ["100LL"],
            "last_updated": "2026-04-10" if freshness == "fresh" else "2025-10-01",
            "fbos": [{
                "name": "Local Canadian FBO",
                "quote_date": "2026-04-10" if freshness == "fresh" else "2025-10-01",
                "source": "100ll.ca",
                "source_url": f"https://100ll.ca/airport/{icao}",
                "tax_included": True,
                "fuels": {
                    "100LL_SS": {
                        "type": "100LL",
                        "service": "Self-Serve",
                        "label": "100LL Avgas (Self-Serve)",
                        "price": price_usd,
                        "native_price": 2.50,
                        "native_currency": "CAD",
                        "native_unit": "L",
                        "tax_included": True,
                    }
                },
            }],
        }

    @staticmethod
    def _airnav_cache_rec(icao: str, price_usd: float, source: str = "AirNav Local Fuel Feed") -> dict:
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        today_iso = time.strftime("%Y-%m-%d", time.gmtime())
        return {
            "icao": icao,
            "source": source,
            "fetched_at": now_iso,
            "last_updated": today_iso,
            "best_price": price_usd,
            "primary_fuel": "100LL",
            "fuels_available": ["100LL"],
            "fbos": [{
                "name": "Hub Direct FBO",
                "quote_date": today_iso,
                "fuels": {
                    "100LL_SS": {
                        "type": "100LL",
                        "service": "Self-Serve",
                        "label": "100LL Avgas (Self-Serve)",
                        "price": price_usd,
                    }
                },
            }],
        }

    def test_precedence_tiers_1_through_6(self):
        assert "CZBB" in CA_AIRNAV_HUB_ALLOWLIST
        assert "CYYJ" not in CA_AIRNAV_HUB_ALLOWLIST

        pilot_rep = [{
            "id": 1,
            "icao": "CZBB",
            "fbo_name": "Pilot Pump",
            "fuel_type": "100LL",
            "service_type": "Self-Serve",
            "price": 6.80,
            "native_price": 2.48,
            "native_currency": "CAD",
            "native_unit": "L",
            "fx_usd_cad": 1.38,
            "notes": "",
            "reported_at": time.time(),
            "reported_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "status": "active",
        }]

        # Tier 1: Direct FBO Update beats Pilot Report + Fresh 100ll.ca
        direct_cache = self._airnav_cache_rec("CZBB", 6.40, source="Direct FBO Update")
        fresh_ca = self._ca_100ll_record("CZBB", 7.10, "fresh")
        apt_t1 = core._apply_canadian_fuel_precedence(
            self._base_ca_apt("CZBB"), "CZBB", direct_cache, fresh_ca, pilot_rep, core.DATA_DIR, {}
        )
        assert apt_t1["best_price"] == 6.40
        assert apt_t1["source"] == "Direct FBO Update"

        # Tier 2: Pilot Report beats Fresh 100ll.ca & AirNav Hub
        airnav_hub = self._airnav_cache_rec("CZBB", 7.50, source="AirNav Local Fuel Feed")
        apt_t2 = core._apply_canadian_fuel_precedence(
            self._base_ca_apt("CZBB"), "CZBB", airnav_hub, fresh_ca, pilot_rep, core.DATA_DIR, {}
        )
        assert apt_t2["best_price"] == 6.80
        assert apt_t2["source"] == "Pilot Reported"

        # Tier 3: Fresh 100ll.ca (<=90d) beats AirNav Hub (sanitized to Live Fuel Feed publicly)
        apt_t3 = core._apply_canadian_fuel_precedence(
            self._base_ca_apt("CZBB"), "CZBB", airnav_hub, fresh_ca, [], core.DATA_DIR, {}
        )
        assert apt_t3["best_price"] == 7.10
        assert apt_t3["source"] == "Live Fuel Feed"
        assert "100ll.ca" not in str(apt_t3)
        assert apt_t3["ca_freshness"] == "fresh"

        # Tier 4: Selective AirNav Hub (CZBB) beats Aging 100ll.ca (91-365d)
        aging_ca = self._ca_100ll_record("CZBB", 7.25, "aging")
        apt_t4 = core._apply_canadian_fuel_precedence(
            self._base_ca_apt("CZBB"), "CZBB", airnav_hub, aging_ca, [], core.DATA_DIR, {}
        )
        assert apt_t4["best_price"] == 7.50

        # Non-allowlist airport (CYYJ) does NOT use AirNav Hub over Aging 100ll.ca
        cyyj_airnav = self._airnav_cache_rec("CYYJ", 7.50, source="AirNav Local Fuel Feed")
        cyyj_aging = self._ca_100ll_record("CYYJ", 7.25, "aging")
        apt_t5 = core._apply_canadian_fuel_precedence(
            self._base_ca_apt("CYYJ"), "CYYJ", cyyj_airnav, cyyj_aging, [], core.DATA_DIR, {}
        )
        assert apt_t5["best_price"] == 7.25
        assert apt_t5["ca_freshness"] == "aging"

        # Tier 6: Historical >365d NEVER sets best_price or fbos; attaches historical_fuel_note
        cyyj_hist = self._ca_100ll_record("CYYJ", 0.0, "historical")
        apt_t6 = core._apply_canadian_fuel_precedence(
            self._base_ca_apt("CYYJ"), "CYYJ", None, cyyj_hist, [], core.DATA_DIR, {}
        )
        assert apt_t6["best_price"] is None
        assert apt_t6["fbos"] == []
        assert apt_t6["historical_fuel_note"] == "CA$2.30/L (2019-01-22)"
        assert apt_t6["historical_updated"] == "2019-01-22"

        # sanitize_public_source normalizes upstream source names to Live Fuel Feed
        assert core.sanitize_public_source("100ll.ca (incl. local taxes)") == "Live Fuel Feed"


class TestFboPortalCadAndAdminSync:
    """Offline integration tests for CAD/L FBO Direct Update Portal & admin sync endpoint."""

    def test_fbo_directory_native_cad_and_unchanged_usd(self, tmp_path):
        db_path = str(tmp_path / "fbo_cad_unit.db")
        fx_store = FXStore(db_path)
        fx_store.save_rate("FXUSDCAD", 1.38, as_of="2026-04-20", source="bank_of_canada")
        store = FBODirectoryStore(db_path)
        fbo = store.upsert_fbo(icao="CYYJ", name="Victoria Flying Club", email="fuel@vfc.ca")

        # Out-of-range CAD/L rejected
        with pytest.raises(ValueError):
            validate_price_submission({"fuel_type": "100LL", "price": 0.10, "currency": "CAD", "unit": "L"}, db_path=db_path)
        with pytest.raises(ValueError):
            validate_price_submission({"fuel_type": "100LL", "price": 9.99, "currency": "CAD", "unit": "L"}, db_path=db_path)

        # Valid CAD/L converts and preserves native metadata
        updated, parsed = store.record_direct_prices(
            fbo["id"],
            [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 2.45}],
            currency="CAD",
            unit="L",
            tax_included=True,
            source="fbo_direct",
        )
        expected_usd = round(cad_per_litre_to_usd_per_gal(2.45, 1.38), 2)
        fuel = updated["fuels"]["100LL_SS"]
        assert fuel["price"] == expected_usd
        assert fuel["native_price"] == 2.45
        assert fuel["native_currency"] == "CAD"
        assert fuel["native_unit"] == "L"
        assert fuel["tax_included"] is True
        assert fuel["fx_usd_cad"] == 1.38
        assert parsed["100LL_SS"]["native_price"] == 2.45

        # Standard USD/gal behavior remains 100% unchanged
        us_fbo = store.upsert_fbo(icao="KSQL", name="San Carlos Fuel", email="fuel@ksql.example")
        us_updated, _ = store.record_direct_prices(
            us_fbo["id"],
            [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 6.25}],
            source="fbo_direct",
        )
        us_fuel = us_updated["fuels"]["100LL_SS"]
        assert us_fuel == {
            "type": "100LL",
            "service": "Self-Serve",
            "label": "100LL Avgas (Self-Serve)",
            "price": 6.25,
        }

    def test_fbo_portal_get_post_cad_l_and_csp(self, tmp_path, monkeypatch):
        db_path = str(tmp_path / "fbo_portal.db")
        fx_store = FXStore(db_path)
        fx_store.save_rate("FXUSDCAD", 1.38, as_of="2026-04-20", source="bank_of_canada")

        fbo_dir = FBODirectoryStore(db_path)
        airnav_cli = AirNavClient(cache_dir=str(tmp_path), db_path=db_path)
        pr_store = PilotReportStore(db_path=db_path)
        pi_store = PriceIntelligenceStore(db_path=db_path)

        monkeypatch.setattr(core, "DB_PATH", db_path)
        monkeypatch.setattr(routes, "DB_PATH", db_path)
        monkeypatch.setattr(core, "fbo_directory", fbo_dir)
        monkeypatch.setattr(routes, "fbo_directory", fbo_dir)
        monkeypatch.setattr(core, "airnav", airnav_cli)
        monkeypatch.setattr(routes, "airnav", airnav_cli)
        monkeypatch.setattr(core, "pilot_reports", pr_store)
        monkeypatch.setattr(routes, "pilot_reports", pr_store)
        monkeypatch.setattr(core, "price_intel", pi_store)
        monkeypatch.setattr(routes, "price_intel", pi_store)
        monkeypatch.setattr(core.cache_warmer, "clear_no_fuel_flag", lambda _icao: None)

        ca_apt = {
            "icao": "CYYJ",
            "faa": "CYYJ",
            "name": "Victoria International Airport",
            "city": "Victoria",
            "state": "BC",
            "country": "CA",
            "lat": 48.6469,
            "lon": -123.4258,
            "fbos": [],
            "best_price": None,
        }
        czbb_apt = {
            "icao": "CZBB",
            "faa": "CZBB",
            "name": "Boundary Bay Airport",
            "city": "Delta",
            "state": "BC",
            "country": "CA",
            "lat": 49.0739,
            "lon": -123.0075,
            "fbos": [],
            "best_price": None,
        }
        us_apt = {
            "icao": "KSQL",
            "faa": "SQL",
            "name": "San Carlos Airport",
            "city": "San Carlos",
            "state": "CA",
            "country": "US",
            "lat": 37.5119,
            "lon": -122.2495,
            "fbos": [],
            "best_price": None,
        }

        def _fake_find_airport(code: str, directory=None, include_private: bool = False):
            u = (code or "").upper().strip()
            if u == "CYYJ":
                return dict(ca_apt)
            if u == "CZBB":
                return dict(czbb_apt)
            if u in ("KSQL", "SQL"):
                return dict(us_apt)
            return None

        monkeypatch.setattr(routes, "find_catalog_airport", _fake_find_airport)
        monkeypatch.setattr(core, "find_catalog_airport", _fake_find_airport)
        monkeypatch.setattr(core, "update_stored_fuel_data", lambda *a, **kw: ["CYYJ"])
        monkeypatch.setattr(
            core,
            "apply_pilot_reports_to_catalog",
            lambda icao, directory=None: czbb_apt if icao == "CZBB" else ca_apt,
        )

        fbo_ca = fbo_dir.upsert_fbo(icao="CYYJ", name="Victoria Flying Club", email="fuel@vfc.ca")
        tok_ca = fbo_dir.create_update_token(fbo_ca["id"])["token"]
        fbo_czbb = fbo_dir.upsert_fbo(icao="CZBB", name="Boundary Bay Aviation", email="fuel@czbb.ca")
        tok_czbb = fbo_dir.create_update_token(fbo_czbb["id"])["token"]
        fbo_us = fbo_dir.upsert_fbo(icao="KSQL", name="San Carlos Fuel", email="fuel@ksql.example")
        tok_us = fbo_dir.create_update_token(fbo_us["id"])["token"]

        flask_app.config["TESTING"] = True
        with flask_app.test_client() as client:
            # GET Canadian FBO portal page -> defaults to CA$/L & strict CSP
            r_get = client.get(f"/fbo/update/{tok_ca}")
            assert r_get.status_code == 200
            html = r_get.get_data(as_text=True)
            assert 'data-country="CA"' in html
            assert 'data-usd-cad="1.3800"' in html
            assert "CA$/L" in html
            assert "US$/gal" in html
            assert 'min="0.50"' in html
            assert 'max="6.00"' in html
            assert 'id="p-tax-included" type="checkbox" checked' in html
            assert "/static/js/fbo_update.js?v=4.14.0" in html
            # Strict CSP: zero inline JS handlers or inline <script> bodies
            assert not re.search(r"\bon(?:click|change|input|submit|load)\s*=", html, flags=re.IGNORECASE)
            inline_scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>", html, flags=re.IGNORECASE)
            assert inline_scripts == []

            # GET US FBO portal page -> defaults to US$/gal
            r_get_us = client.get(f"/fbo/update/{tok_us}")
            assert r_get_us.status_code == 200
            html_us = r_get_us.get_data(as_text=True)
            assert 'data-country="US"' in html_us
            assert 'min="2.00"' in html_us
            assert 'max="20.00"' in html_us

            # Out-of-range CAD/L rejected without consuming single-use token
            for bad_price in (0.10, 9.99):
                r_bad = client.post(
                    f"/fbo/update/{tok_ca}",
                    json={
                        "currency": "CAD",
                        "unit": "L",
                        "tax_included": True,
                        "prices": [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": bad_price}],
                    },
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                assert r_bad.status_code == 400

            # Valid CAD/L submission succeeds & preserves native metadata
            r_ok = client.post(
                f"/fbo/update/{tok_ca}",
                json={
                    "currency": "CAD",
                    "unit": "L",
                    "tax_included": True,
                    "prices": [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 2.45}],
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert r_ok.status_code == 200, r_ok.get_json()
            data = r_ok.get_json()
            expected_usd = round(cad_per_litre_to_usd_per_gal(2.45, 1.38), 2)
            assert data["fbo"]["best_price"] == expected_usd
            f_stored = data["fbo"]["fuels"]["100LL_SS"]
            assert f_stored["price"] == expected_usd
            assert f_stored["native_price"] == 2.45
            assert f_stored["native_currency"] == "CAD"
            assert f_stored["native_unit"] == "L"
            assert f_stored["tax_included"] is True
            assert f_stored["fx_usd_cad"] == 1.38

            # Token is consumed (replay rejected with 404)
            r_replay = client.post(
                f"/fbo/update/{tok_ca}",
                json={
                    "currency": "CAD",
                    "unit": "L",
                    "prices": [{"fuel_type": "100LL", "service_type": "Self-Serve", "price": 2.50}],
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert r_replay.status_code == 404

            # Per-item CAD/L & tax_included also supported cleanly on CZBB
            r_czbb = client.post(
                f"/fbo/update/{tok_czbb}",
                json={
                    "prices": [{
                        "fuel_type": "100LL",
                        "service_type": "Full-Serve",
                        "price": 2.65,
                        "currency": "CAD",
                        "unit": "L",
                        "tax_included": False,
                    }],
                },
                headers={"X-Requested-With": "XMLHttpRequest"},
            )
            assert r_czbb.status_code == 200, r_czbb.get_json()
            czbb_fuel = r_czbb.get_json()["fbo"]["fuels"]["100LL_FS"]
            assert czbb_fuel["price"] == round(cad_per_litre_to_usd_per_gal(2.65, 1.38), 2)
            assert czbb_fuel["native_price"] == 2.65
            assert czbb_fuel["native_currency"] == "CAD"
            assert czbb_fuel["native_unit"] == "L"
            assert czbb_fuel["tax_included"] is False

    def test_admin_canada_fuel_sync_requires_admin(self, monkeypatch):
        monkeypatch.setenv("AEROFUEL_ADMIN_TOKEN", "test-ca-sync-secret-token")
        flask_app.config["TESTING"] = True

        calls = []

        def _fake_sync(db_path=None, force=False, allow_network=True):
            calls.append({"db_path": db_path, "force": force, "allow_network": allow_network})
            return {
                "synced": False,
                "reason": "network_disabled",
                "total_airports": 12,
                "active_airports": 8,
                "fresh_airports": 5,
                "aging_airports": 3,
                "historical_only_airports": 4,
                "usd_cad": 1.38,
            }

        invalidated = []
        monkeypatch.setattr(routes, "sync_canada_fuel_feed", _fake_sync)
        monkeypatch.setattr(
            routes,
            "invalidate_summary_cache",
            lambda directory=None, force_catalog_reload=True: invalidated.append((directory, force_catalog_reload)),
        )

        with flask_app.test_client() as client:
            # Anonymous caller rejected with 403
            r_anon = client.post("/api/admin/canada-fuel/sync")
            assert r_anon.status_code in (401, 403)
            assert calls == []

            # Wrong admin token rejected with 403
            r_bad = client.post(
                "/api/admin/canada-fuel/sync",
                headers={"X-Admin-Token": "wrong-token"},
            )
            assert r_bad.status_code in (401, 403)
            assert calls == []

            # Authenticated non-admin pilot user rejected with 403
            monkeypatch.setattr(
                routes,
                "_get_current_user",
                lambda: {"id": 99, "email": "pilot@example.com", "is_admin": False},
            )
            r_non_admin = client.post("/api/admin/canada-fuel/sync")
            assert r_non_admin.status_code in (401, 403)
            assert calls == []

            # Verified admin succeeds, triggers force=True & allow_network=False under testing, invalidates cache
            r_admin = client.post(
                "/api/admin/canada-fuel/sync",
                headers={"X-Admin-Token": "test-ca-sync-secret-token"},
            )
            assert r_admin.status_code == 200, r_admin.get_json()
            body = r_admin.get_json()
            assert body["status"] == "ok"
            assert body["active_airports"] == 8
            assert r_admin.headers.get("Cache-Control") == "no-store, private"
            assert len(calls) == 1
            assert calls[0]["force"] is True
            assert calls[0]["allow_network"] is False
            assert len(invalidated) == 1
